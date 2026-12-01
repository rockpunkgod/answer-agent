"""Reading WeCom: open a group, find where we left off, record new messages, gather them into questions."""
import json
import logging
import re
import threading
import time
from contextlib import closing
from itertools import chain
from datetime import datetime, timedelta
from pathlib import Path

from . import vision
from .brain import OBJECTIVE, ModelError
from .common import OPEN, NavigationError, ViewportInterrupted, _plain, _row, bare_ack, in_duty
from .cursor import (PARSER_VERSION, CaseRecorder, CursorState, Locator, Observation, SendLedger, Viewport,
                     ack_name_variant, annotate_clocks, clock_time, observations_from_messages, quote_variant)
from .images import matches_cached_photo, read_picture
from .segments import check_summary, segments, split_summary
from .store import now_iso
from .wecom import WeComUnavailable

log = logging.getLogger('autopilot')


def _chat_minute(label, observed_at):
    """Absolute local minute of a WeCom clock as displayed at capture time."""
    match = re.fullmatch(r'(今天|昨天|前天|星期[一二三四五六日天])?(\d{1,2}):(\d{2})',
                         re.sub(r'\s+', '', label or '').replace('：', ':'))
    if not match or not observed_at:
        return None
    day, hour, minute = match.groups()
    if int(hour) >= 24 or int(minute) >= 60:
        return None
    try:
        date = datetime.fromisoformat(observed_at).date()
    except ValueError:
        return None
    if day and day.startswith('星期'):
        shift = (date.weekday() - '一二三四五六日'.index(day[-1].replace('天', '日'))) % 7
    else:
        shift = {'昨天': 1, '前天': 2}.get(day, 0)
    return date - timedelta(days=shift), int(hour), int(minute)


def _clock_edges(records):
    """Only the first actual bubble after a clock has this exact timestamp evidence."""
    stamp = None
    result = {}
    for i, (side, text, at) in enumerate(records):
        if side == 'center':
            stamp = _chat_minute(text, at)
        else:
            if stamp is not None:
                result[i] = stamp
            stamp = None
    return result


class ReaderMixin:
    def _chat_messages(self, image, layout, *, previous_cursor=False):
        return vision.parse_chat(image, layout, previous_cursor=previous_cursor, matches_photo=lambda thumb: matches_cached_photo(
            thumb, self.settings.wecom_cache_root, self.settings.image_lookback_hours))

    def _page_messages(self, group, frame, layout, *, previous_cursor=False):
        """The complete messages on this screen, with a bubble taller than the chat area read in full.

        A cut bubble used to be left out on every screen. One taller than the
        chat area is never whole on any screen, so a long student text in a
        small window was never taken in. When the topmost bubble is cut at the
        top and too tall to be shown whole by the next page, its full text comes
        from an earlier read (database or send ledger) or is read by scrolling
        (Viewport.read_tall). Shorter cut bubbles are made whole by the next
        page instead (Viewport.page_up keeps their bottom in view).
        """
        messages = self._chat_messages(frame.image, layout, previous_cursor=previous_cursor)
        complete = [m for m in messages if not m.cut]
        viewport = Viewport(self, group)
        cut = viewport.top_cut(messages, layout)
        if cut is None or cut.kind != 'text' or cut.side == 'center' or not viewport.is_tall(cut, layout):
            return complete
        whole = self._known_tall(group, cut)
        if whole is None:
            failed = self.__dict__.setdefault('_tall_failed', {})
            key = (group, vision.text_key(cut.text)[-40:])
            if failed.get(key, 0) >= 3:
                return complete     # warned once; a new screen of this group keeps being read
            self.store.activity('window', f'{group}：一条消息比聊天区还高，往上翻屏把它读全', group)
            whole = viewport.read_tall(frame, layout, cut)
            if whole is None:
                failed[key] = failed.get(key, 0) + 1
                if failed[key] == 3:
                    self.store.event('WARN', f'{group}：有一条比聊天区还高的消息三次都没能读全，先跳过；'
                                             '把企业微信窗口拉高后会重新读', group=group)
                return complete
            self.store.event('INFO', f'{group}：一条比聊天区还高的消息已翻屏读全（{len(whole.text)} 字）', group=group)
        return [whole] + complete

    def _known_tall(self, group, cut):
        """The full text of a tall bubble already read or sent, from its visible bottom part."""
        lines = (cut.text or '').split('\n')
        visible = vision.text_key('\n'.join(lines[1:] if len(lines) > 1 else lines)[2:])  # top line is cut through
        if len(visible) < 12:
            return None

        def covers(key):
            return bool(key) and (visible in key or vision.shared_run(visible, key) >= len(visible) * 0.85)

        for row in self.store.all("SELECT side,sender,fingerprint,text FROM messages WHERE group_name=? AND kind='text' "
                                  "AND side=? ORDER BY id DESC LIMIT 300", (group, cut.side)):
            if len(row['fingerprint'] or '') > len(visible) and covers(row['fingerprint']):
                return vision.Message(side=cut.side, sender=row['sender'] or cut.sender, kind='text', text=row['text'] or '',
                                      box=cut.box, fingerprint=row['fingerprint'], extra=dict(tall='known'))
        if cut.side == 'right':
            for entry in reversed(SendLedger(self.store).recent(group)):
                key = vision.text_key(entry['text'])
                if len(key) > len(visible) and covers(key):
                    return vision.Message(side='right', sender='', kind='text', text=entry['text'], box=cut.box,
                                          fingerprint=key, extra=dict(tall='ledger'))
        return None

    def capture(self):
        frame = self.window.capture()
        layout = vision.detect_layout(frame.image)
        return frame, layout

    def title_matches(self, title, name):
        # "测试外部" is 测试 with its 外部 tag (unless the group's own name ends that way).
        if not vision.TAG_SUFFIX.search(name or ''):
            title = vision.strip_tag(title)
        a, b = vision.norm_name(title), vision.norm_name(name)
        if not a or not b:
            return False
        # OCR normalization discards emoji and punctuation. It cannot distinguish
        # two configured titles with the same normalized name on its own.
        if any(g != name and vision.norm_name(g) == b for g in self.settings.groups):
            return title.strip() == name.strip()
        # Prefixes locate sidebar candidates; an extra or different word in the
        # opened title can identify a different, unconfigured conversation.
        # Up to two stray characters from an emoji ("💡" read as "5") are allowed;
        # a different character is not, and another configured group never matches.
        return a == b or (vision.name_matches(title, name)
                          and not any(g != name and vision.name_matches(title, g) for g in self.settings.groups))

    def open_group(self, name):
        frame = self.window.capture()
        try:
            layout = vision.detect_layout(frame.image)
        except ValueError as error:
            if str(error) != 'COMPOSER_NOT_FOUND':
                raise
            empty = vision.empty_chat(frame.image)
            if empty is None or name not in self.settings.groups:
                raise
            # The regular sidebar scan needs a composer. This may be our only
            # sight of the real unread badge before opening the conversation.
            count = vision.badge_counts(frame.image, empty, self.settings.groups).get(name)
            points = self._list_matches(frame, empty, name, unambiguous=True)
            if len(points) != 1:
                # Shared prefixes in the list (e.g. the two 27S groups) are not
                # a choice of recipient. Search only from the verified empty
                # message list and require the full name in the actual results.
                if re.search(r'[\x00-\x1f]', name):
                    raise NavigationError('会话名称无法确认')
                self.window.click(frame, empty.search)
                self.window.type_text(name)
                time.sleep(1.5)
                result = self.window.capture()
                if result.handle != frame.handle or result.size != frame.size:
                    raise ViewportInterrupted('查找群时企业微信窗口发生变化')
                from PIL import ImageChops
                x, h = empty.sidebar[2:]
                pane = (x + 4, h // 12, frame.size[0] - 4, h - h // 12)
                if ImageChops.difference(frame.image.crop(pane), result.image.crop(pane)).getbbox():
                    raise ViewportInterrupted('查找群时会话区域发生变化')
                sy = empty.search[1]
                typed = ''.join(text for _, text, _ in vision._frame_ocr(
                    result.image, (x // 5, max(0, sy - 22), x, min(h, sy + 23))))
                if vision.norm_name(name) not in vision.norm_name(typed) and not vision.name_matches(typed, name, prefix=True):
                    self.window.key('escape')
                    raise NavigationError('搜索框内没有确认目标群名')
                points = self._list_matches(result, empty, name, full=True)
                if len(points) != 1:
                    self.window.key('escape')    # close our search, leave the list available for the next group
                    raise NavigationError(f'空白会话列表中无法确认目标群：{name}')
                frame = result
            if count:
                key = f'unread:{name}'
                pending = self.store.get(key) or {}
                self.store.put(key, dict(pending, count=max(count, int(pending.get('count') or 0)), opened=True))
            self.window.click(frame, points[0])
            time.sleep(0.6)
            frame, layout = self.capture()  # the chosen conversation must now have a composer
            if not self.title_matches(vision.read_title(frame.image, layout), name):
                self.current_group = None
                raise ViewportInterrupted('打开空白会话页后目标群标题未确认')
            self.current_group = name
            return frame, layout
        if self.title_matches(vision.read_title(frame.image, layout), name):
            self.current_group = name
            return frame, layout
        for point in self._list_matches(frame, layout, name)[:4]:
            self.window.click(frame, point)
            time.sleep(0.6)
            frame, layout = self.capture()
            if self.title_matches(vision.read_title(frame.image, layout), name):
                self.current_group = name
                return frame, layout
        # Fall back to the search box: type the name and open the top result.
        self.window.click(frame, vision.search_box_point(frame.image, layout))
        self.window.type_text(name)
        time.sleep(1.5)
        # The top result can be a contact or a message hit with the same word
        # ("测试"); act only on a visible name match. Enter in an unverified
        # focus could submit the search text to a chat instead.
        frame, layout = self.capture()
        for point in self._list_matches(frame, layout, name)[:1]:   # a click closes the result list
            self.window.click(frame, point)
            time.sleep(1.0)
            frame, layout = self.capture()
            if self.title_matches(vision.read_title(frame.image, layout), name):
                self.current_group = name
                return frame, layout
        self.window.key('escape')
        self.current_group = None
        # Say what the title bar showed: "测试外部" failed for 20 minutes unexplained (11-20).
        shown = vision.read_title(frame.image, layout)
        raise NavigationError(f'GROUP_NOT_FOUND:{name}（标题读到“{(shown or "未识别")[:24]}”）')

    def _list_matches(self, frame, layout, name, *, unambiguous=False, full=False):
        """Sidebar or search-result rows that can be this group, longest match first.

        Long names are cut ("27S💡English【答疑2…") and emoji split one name
        into several OCR boxes, so boxes on one row are joined and a row
        matches when it is a prefix of the group name.
        """
        target = vision.norm_name(name)
        merged = []
        entries = vision.name_entries(frame.image, layout)
        if unambiguous or full:
            # OCR can read letters inside an avatar on the title line ("NE" next
            # to "测试"). Real list titles and previews start at the same column.
            width = layout.sidebar[2]
            positions = [(x, y) for _, _, (x, y) in entries if width * 0.25 < x < width * 0.65]
            anchors = [(len({y // 10 for x, y in positions if abs(x - left) <= 4}), left)
                       for left in {x for x, _ in positions}]
            if anchors:
                strength, column = max(anchors, key=lambda item: (item[0], -item[1]))
                if strength >= 3:
                    entries = [e for e in entries if e[2][0] >= column - 7]
        for text, point, origin in sorted(entries, key=lambda e: (e[2][1] // 10, e[2][0])):
            if merged and abs(origin[1] - merged[-1][2][1]) <= 6 and origin[0] - merged[-1][3] < 60:
                merged[-1] = (merged[-1][0] + text, merged[-1][1], merged[-1][2], origin[0] + 40)
            else:
                merged.append((text, point, origin, origin[0] + 40))
        options = []
        for text, point, origin, _ in merged:
            key = vision.norm_name(text.replace('...', '').replace('…', ''))
            if full and not self.title_matches(text, name):
                continue
            if unambiguous and any(g != name and vision.name_matches(key, g, prefix=True)
                                   for g in self.settings.groups):
                continue
            if len(key) >= 2 and (target.startswith(key) or vision.name_matches(key, name, prefix=True)):
                # Exact prefixes first; one with emoji strays after them (the title is checked after the click).
                options.append((0 if target.startswith(key) else 1, -len(key), point))
        return [point for _, _, point in sorted(options)]

    def is_staff(self, sender):
        return any(word and word in sender for word in self.settings.staff_names)

    def remember_sender(self, group, sender):
        known = self.store.get(f'senders:{group}', [])
        if sender and sender not in known:
            self.store.put(f'senders:{group}', (known + [sender])[-300:])

    def canonical_sender(self, group, sender, uncertain=False):
        """Map an OCR reading to a name already read cleanly in this group."""
        if not sender:
            return sender
        known = self.store.get(f'senders:{group}', [])
        # OCR drops a thin glyph: "一生平安" read as "生平安" (11-22 #106/#107, one
        # question split in two; the misreading had been taken as a student since
        # 11-17). A reading that is exactly one known name minus one character is it.
        fuller = [k for k in known if len(sender) >= 2 and len(k) == len(sender) + 1
                  and any(k[:i] + k[i + 1:] == sender for i in range(len(k)))]
        if len(fuller) == 1:
            return fuller[0]
        if sender in known:
            return sender
        if not uncertain:
            self.remember_sender(group, sender)
            return sender
        key = vision.norm_name(sender)
        ranked = sorted((vision.similar(vision.norm_name(k), key), k)
                        for k in known if abs(len(k) - len(sender)) <= 1)
        if ranked and ranked[-1][0] >= 0.5 and (len(ranked) == 1 or ranked[-1][0] > ranked[-2][0]):
            return ranked[-1][1]
        return sender

    def _same(self, message, row):
        if message.kind != row['kind'] or message.side != row['side']:
            return False
        # The same short question from two students is two different messages.
        sender = row.get('sender') or ''
        if message.side == 'left' and message.sender and sender and not message.sender_cut:
            a_name, b_name = vision.norm_name(message.sender), vision.norm_name(sender)
            if a_name != b_name and vision.similar(a_name, b_name) < 0.8:
                return False
        if message.kind == 'image':
            return vision.hamming(message.fingerprint, row['fingerprint']) <= 40
        # OCR swaps look-alike glyphs between captures (Izs^lvy / lzs^lvy);
        # in a short bubble one swap would otherwise break the match.
        a, b = _plain(message.fingerprint), _plain(row['fingerprint'] or '')
        # A long bubble OCRs with more slips between captures ("13分 Dear Jim long
        # sime" / "u Dear Jim long time"): 0.88 broke the boundary there.
        need = 0.8 if min(len(a), len(b)) >= 30 else 0.88
        return (a == b or (min(len(a), len(b)) >= 6 and vision.similar(a, b) >= need)
                or quote_variant(message.fingerprint, row['fingerprint'] or ''))

    def read_view(self, group, frame, layout, visible=None, signature=None, *, bottom=None, unread=None):
        """New messages since the last visit, scrolling back if needed.

        unread: WeCom's own count of unread messages here (sidebar badge), if known.
        """
        if self.settings.read_cursor_mode == 'active' and not (bottom and bottom.confirmed):
            raise ViewportInterrupted('最新位置未确认，保留已读位置')
        with closing(CaseRecorder(self.settings.data_dir)) as recorder:
            return self._read_view(group, frame, layout, visible, signature, recorder, bottom, unread)

    def _read_view(self, group, frame, layout, visible, signature, recorder, bottom, unread=None):
        saved = self.store.get(f'read_boundary:{group}') or {}
        version = saved.get('version', 1)
        previous_cursor = version if version < PARSER_VERSION else False
        if visible is None:
            visible = self._page_messages(group, frame, layout, previous_cursor=previous_cursor)
        latest_view = visible   # _join builds a separate sequence for searching history.
        record = self.store.one('SELECT initialized,error_count FROM groups WHERE name=?', (group,))
        tail = self.store.all("SELECT id,side,kind,sender,fingerprint,text,seen_at FROM messages "
                              "WHERE group_name=? AND role NOT IN ('context','record','recalled') ORDER BY id DESC LIMIT ?",
                              (group, 600))
        from .records import collapse_cards
        history_tail = tail
        tail = collapse_cards(tail)       # cards stored split by older builds match the 'record' message
        # Only use a saved viewport when no later ingestion has advanced the database.
        # After an interrupted read the committed rows are the durable boundary.
        screen_tail = saved.get('tail') if saved.get('last_id') == (tail[0]['id'] if tail else 0) else None
        if screen_tail and signature and saved.get('signature') == signature:
            return [], False

        latest_frame, latest_layout = frame, layout
        unread_pool = latest_view
        unread_gap = False
        previous_page = frame, layout, latest_view

        def observations():
            view = [Observation.from_message(m, recorder.message_pages.get(id(m), 0)) for m in visible]
            for item in view:
                if item.side == 'center':
                    stamp = clock_time(item.text, captured_at[item.page])
                    item.clock = stamp.isoformat(timespec='minutes') if stamp else None
            return annotate_clocks(view, observed_at)

        def record_case(kind, outcome):
            # Diagnose the legacy decision without changing it. The newest frame
            # follows _to_latest; its title may differ from the one at open_group.
            try:
                if not self.title_matches(vision.read_title(latest_frame.image, latest_layout), group):
                    return
                view = observations()
                last_old = self._first_read_boundary(latest_view, history_tail, observed_at)
                recorder.record(group, kind,
                                frames=chain((latest_frame.image.crop(latest_layout.chat),), recorder.pages()),
                                view=view, pages=[dict(rows=[o.to_dict() for o in observations_from_messages(latest_view, observed_at)],
                                                       overlap=0), *replay_pages],
                                saved=saved, tail=tail,
                                state=state, ledger=ledger,
                                decision=dict(outcome=outcome, anchor=anchor, pages=pages,
                                              bottom=vars(bottom) if bottom else None,
                                              stale_hours=self.settings.resync_after_hours, ack_text=self.settings.ack_text,
                                              exhausted=exhausted, observed_at=observed_at,
                                              fallback_boundary=len(visible) - len(latest_view) + last_old,
                                              candidate=decision.to_dict() if decision else None))
            except Exception as error:
                log.warning('cursor case unavailable (%s)', type(error).__name__)

        pages = 0
        anchor = None
        observed_at = now_iso()
        captured_at = [observed_at]
        state = CursorState.from_legacy(saved if screen_tail else {}, tail)
        ledger = SendLedger(self.store).recent(group)
        mode = self.settings.read_cursor_mode
        if mode == 'active' and previous_cursor and (saved or tail):
            # The old image parser could store several text rows for one photo.
            # Migrate once with its screen-to-bubble mapping before taking over.
            mode = 'shadow'
        active = mode == 'active'
        locator = Locator(self.settings.ack_text)
        decision = None
        reported = False
        date_veto = False
        replay_pages = []
        exhausted = False
        if not screen_tail and not any(row['side'] != 'center' for row in tail):
            # Nothing recorded yet (e.g. one long reply filled the view): keep the
            # first-read rule so old student messages are not mistaken for new ones.
            if record['initialized'] and (saved or tail):
                record_case('first_read', 'no_usable_tail')
            return self._fresh_view(group, frame, layout, visible, observed_at, burst=False, expected=unread,
                                    previous_cursor=previous_cursor), True

        def legacy_anchor(messages):
            if screen_tail:
                boundary = self._anchor(messages, screen_tail, allow_single=False, contextual_only=True)
                if boundary is not None:
                    return boundary
                # After a resync, the on-screen boundary can be newer than the
                # last inserted row. Matching that older row would replay history.
                if saved.get('resynced'):
                    return None
            return self._anchor(messages, tail)

        def shadow_report(outcome, detail):
            # The case and workbench entry share a durable rolling-hour budget.
            try:
                if recorder.claim_shadow_report(self.store, group):
                    if outcome is not None:
                        record_case('shadow_disagrees', outcome)
                    self.store.event('INFO', detail, group=group)
            except Exception as error:
                log.warning('cursor shadow report unavailable (%s)', type(error).__name__)

        failures = int(record.get('error_count') or 0)
        limit = locator.deep_pages if active else (15, 30, self.settings.history_recovery_pages)[min(failures, 2)]
        with closing(self._older_pages(group, frame, layout, limit)) as history:
            for pages, page_frame, page_layout in chain([(0, frame, layout)], history):
                if pages:
                    captured_at.append(now_iso())
                    self.store.activity('window', f'{group}：查找已读位置，第 {pages}/{limit} 屏', group)
                    older = self._page_messages(group, page_frame, page_layout, previous_cursor=previous_cursor)
                    recorder.remember_page(pages, page_frame.image, page_layout.chat, older)
                    if unread and not unread_gap and self._counted(unread_pool) < unread:
                        connected = self._fresh_join(group, previous_page, (page_frame, page_layout, older), unread_pool)
                        if connected is None:
                            unread_gap = True
                        else:
                            unread_pool = connected
                    from .cursor import content_shift
                    shift = content_shift(previous_page[0].image, previous_page[1], page_frame.image, page_layout)
                    previous_page = page_frame, page_layout, older
                    joined = self._join(older, visible, shift=shift)
                    if pages <= locator.deep_pages:
                        replay_pages.append(dict(rows=[o.to_dict() for o in observations_from_messages(older, captured_at[pages], pages)],
                                                 overlap=len(older) + len(visible) - len(joined)))
                    visible = joined

                anchor = legacy_anchor(visible) if not active else None
                false_match = anchor is not None and tail and self._impossible_date(visible, anchor, tail)
                if anchor is None and not record['initialized'] and not active:
                    return self._fresh_view(group, latest_frame, latest_layout, latest_view, observed_at, burst=False,
                                            expected=unread, previous_cursor=previous_cursor), True
                old_first = not active and (false_match or
                            (anchor is None and not pages and tail and self._boundary_is_stale(tail)))
                if mode != 'legacy' and not reported and pages <= locator.deep_pages:
                    try:
                        decision = locator.locate(observations(), state, ledger,
                                                  bottom_confirmed=bool(bottom and bottom.confirmed),
                                                  now=datetime.fromisoformat(observed_at),
                                                  stale_hours=self.settings.resync_after_hours)
                    except Exception as error:
                        if active:
                            raise
                        # Diagnostics cannot supersede the legacy decision.
                        reported = True
                        shadow_report(None, f'已读位置并跑不可用：{type(error).__name__}')
                    if active:
                        anchor = decision.boundary
                        date_veto |= any(v['why'] in (locator.anchor_date_veto, locator.following_date_veto)
                                         for v in decision.vetoes)
                        if decision.kind == 'stale':
                            record_case('stale', 'first_read_latest_view')
                            self.store.event('INFO', '已读位置超过重同步时限，按当前画面继续', group=group)
                            if unread_gap:
                                raise ViewportInterrupted(self.UNREAD_GAP)
                            return self._fresh_view(group, latest_frame, latest_layout, latest_view, observed_at,
                                                    extend=not pages, previous_cursor=previous_cursor, expected=unread,
                                                    pool=(unread_pool if unread else visible) if pages else None), True
                        if decision.kind == 'first_read':
                            break
                        if decision.kind == 'abort':
                            raise ViewportInterrupted('最新位置未确认，保留已读位置')
                    elif decision is not None and not reported:
                        old_kind = 'first_read' if old_first else ('matched' if anchor is not None else 'page_more')
                        new_kind = ('first_read' if decision.kind in ('first_read', 'stale') else
                                    ('matched' if decision.boundary is not None else decision.kind))
                        if old_kind != new_kind or (new_kind == 'matched' and anchor != decision.boundary):
                            shadow_report(old_kind, f'已读位置并跑分歧：原 {old_kind}，新 {decision.kind}，第 {pages} 屏')
                            reported = True

                if old_first:
                    kind = 'false_match' if false_match else 'stale'
                    record_case(kind, 'first_read_latest_view')
                    reason = '已读位置日期倒退' if false_match else '已读位置超过重同步时限'
                    self.store.event('WARN' if false_match else 'INFO', f'{reason}，按当前画面继续', group=group)
                    if false_match:
                        if unread_gap:
                            raise ViewportInterrupted(self.UNREAD_GAP)
                        return self._fresh_view(group, latest_frame, latest_layout, latest_view, observed_at,
                                                burst=False, previous_cursor=previous_cursor, expected=unread,
                                                pool=unread_pool if pages else None), True
                    return self._fresh_view(group, latest_frame, latest_layout, latest_view, observed_at,
                                            previous_cursor=previous_cursor, expected=unread), True
                if anchor is not None:
                    if pages or active:
                        source = decision.kind if active else '原序列'
                        self.store.event('INFO', f'已读位置：{source}，回查 {pages} 屏，其后 {len(visible)-anchor-1} 条',
                                         group=group)
                    return visible[anchor + 1:], False

        exhausted = True
        if mode == 'shadow' and not reported and failures < 2:
            shadow_report('retry', '已读位置并跑分歧：原算法稍后重试，新算法按首次读取继续')
        if active or failures >= 2:
            record_case('false_match' if date_veto else 'anchor_not_found', 'first_read_latest_view')
            reason = '已读位置候选日期倒退' if date_veto else '已读位置无法确认'
            self.store.event('WARN', f'{reason}，按首次读取规则继续（回查 {pages} 屏）', group=group)
            if unread_gap:
                raise ViewportInterrupted(self.UNREAD_GAP)
            return self._fresh_view(group, latest_frame, latest_layout, latest_view, observed_at, burst=False,
                                    expected=unread, pool=unread_pool), True
        record_case('anchor_not_found', 'retry')
        raise NavigationError(f'正在重新定位已读消息（已查找 {pages} 页），保留原读取位置并自动重试')

    DATE_LABEL = re.compile(r'(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日')

    def _impossible_date(self, visible, anchor, tail):
        """Does a date label after the matched boundary predate the boundary itself?

        Everything after the read boundary is newer than its last recorded
        message; a "11月10日" label there (more than two days before that record
        was seen) means the boundary matched an old look-alike stretch.
        """
        from datetime import date
        try:
            seen = datetime.fromisoformat(tail[0]['seen_at'])
        except (TypeError, ValueError, KeyError):
            return False
        floor = (seen - timedelta(days=2)).date()
        for message in visible[anchor + 1:]:
            if message.side != 'center':
                continue
            hit = self.DATE_LABEL.search(message.text or '')
            if not hit:
                continue
            month, day = int(hit.group(2)), int(hit.group(3))
            year = int(hit.group(1)) if hit.group(1) else (seen.year if month <= seen.month else seen.year - 1)
            try:
                if date(year, month, day) < floor:
                    return True
            except ValueError:
                continue
        return False

    STALE_PAGES = 6
    UNREAD_PAGES = 10
    UNREAD_GAP = '补读未读数时两屏之间未能连上，保留读位并缩小步幅重试'

    def _fresh_join(self, group, previous, current, rows):
        """Join consecutive physical screens for an unread count or a student's run."""
        from .cursor import content_shift
        frame, layout, newer = previous
        page, area, older = current
        shift = content_shift(frame.image, layout, page.image, area)
        if shift is not None and shift <= 0:
            return None
        if shift is None:
            # A uniform photo may have no unique pixel shift. A distinctive
            # repeated bubble sequence at the displaced position still connects it.
            overlap = Viewport(self, group)._overlap(older, newer)
            if not overlap or older[-overlap].box[1] <= newer[0].box[1] + 4:
                return None
            common = older[-overlap:]
            offset = common[0].box[1] - newer[0].box[1]
            if any(abs(a.box[1] - b.box[1] - offset) > 6 for a, b in zip(common, newer)):
                return None
            # A student can send exactly the same photo twice. If pixels do
            # not determine its position, a lone image cannot merge the copies.
            if len({(m.side, m.fingerprint) for m in common}) == 1 and common[0].kind == 'image':
                return None
        else:
            # The same picture or short text can have been sent twice. Keep
            # both copies unless the actual scroll put them at the same position.
            overlap = 0
            for size in range(min(len(older), len(newer)), 0, -1):
                if all(abs(a.box[1] - b.box[1] - shift) <= 6 and a.side == b.side and a.kind == b.kind
                       for a, b in zip(older[-size:], newer[:size])):
                    overlap = size
                    break
        self._merge_overlap_senders(older[-overlap:] if overlap else [], rows[:overlap], shift=shift)
        return older + rows[overlap:]

    @classmethod
    def _counted(cls, rows):
        """Messages WeCom's unread count covers: others' bubbles, and a recall notice for each recalled one."""
        def recalled_by_others(m):
            hit = m.side == 'center' and cls.RECALL.search(m.text or '')
            return bool(hit) and hit.group(1).strip() != '你'
        return sum(1 for m in rows if m.side == 'left' or recalled_by_others(m))

    def _fresh_view(self, group, frame, layout, view, observed_at, *, extend=True, previous_cursor=False,
                    burst=True, expected=None, pool=None):
        """With a read position too old to look for (or not found): the current screen plus what above it is new.

        Only the current screen used to be taken: the student's photos above it
        were lost, and the top one, its name row cut off, was taken for staff
        (11-20 测试 #56). Two ways to tell how far up is new:
        - burst: the time label that opens the current burst, when it is recent
          (within answer_deadline_minutes);
        - expected: WeCom's own unread count, read from the sidebar badge before
          the group was opened or from the "N条新消息" pill over the opened chat
          (vision.unread_above). That many of the newest messages from others are
          unread, so the program has not recorded them.
        The earlier of the two starts the view. With neither, the current screen,
        and when no reply is on it and its top is inside one student's run, that
        whole run (_run_top; 11-23 #124 had a photo cut at the top and one above
        it left out). `pool` is rows already joined from older pages (no paging).
        The first-read rule then still drops what a teacher's reply already answered.
        """
        from .cursor import clock_time
        try:
            now = datetime.fromisoformat(observed_at)
        except (TypeError, ValueError):
            now = datetime.now().astimezone()
        recent = timedelta(minutes=float(getattr(self.settings, 'answer_deadline_minutes', 60) or 60))

        def labels(rows):
            out = []
            for i, m in enumerate(rows):
                at = clock_time(m.text, now) if m.side == 'center' else None
                if at:
                    out.append((i, at))
            return out

        def replied(rows):
            return any(m.side == 'right' or (m.side == 'left' and self.is_staff(m.sender)) for m in rows)

        visible = list(pool if pool is not None else view)
        expected = int(expected or 0)

        def enough(rows, added=None):
            found_burst = not burst or bool(labels(added if added is not None else rows) or
                                            replied(added if added is not None else rows))
            return found_burst and self._counted(rows) >= expected

        def fresh_labels(rows):
            return [i for i, at in labels(rows) if -timedelta(minutes=5) <= now - at <= recent
                    and (last_read is None or i >= len(rows) - len(view) or at.timestamp() > last_read)]

        def student(m):
            return m.side == 'left' and bool(m.sender) and not self.is_staff(m.sender)

        # WeCom's unread count can already be satisfied by the full bubbles
        # below a partially visible student photo (#262). Keep the fragment as
        # a visual witness, never as a separate message with a guessed sender.
        clipped = None
        if view and student(view[0]) and view[0].kind == 'image' and (not expected or expected >= self._counted(view)):
            observed = self._chat_messages(frame.image, layout, previous_cursor=previous_cursor)
            edge = Viewport.top_cut(observed, layout)
            if edge and edge.cut and edge.side == 'left' and edge.kind == 'image' and edge.thumb is not None:
                clipped = edge.thumb

        def complete_edge(older):
            if clipped is None:
                return None
            from .photo_fragments import _score
            hits = [i for i, msg in enumerate(older) if msg.side == 'left' and msg.kind == 'image'
                    and msg.thumb is not None and not msg.cut and _score(clipped, msg.thumb)]
            if len(hits) != 1:
                return None
            i = hits[0]
            photo = older[i]
            following = older[i+1:]
            if len(following) > len(view) or not all(self._same(a, _row(b)) for a, b in zip(following, view)):
                return None
            return photo

        def same_student(photo):
            return photo is not None and student(photo) and self.canonical_sender(
                group, photo.sender, True) == self.canonical_sender(group, view[0].sender, True)

        recovered = None
        if pool is not None and clipped is not None:
            found = complete_edge(visible)
            if same_student(found):
                recovered = found
        seek_edge = clipped is not None and recovered is None
        last_read = None
        if burst and not expected and view and not replied(view):
            record = self.store.one('SELECT last_ok_at FROM groups WHERE name=?', (group,))
            from .store import event_timestamp
            last_read = event_timestamp((record or {}).get('last_ok_at'))

        def batch_start(rows):
            edge = max(0, len(rows) - len(view))
            if not burst or expected or not rows or replied(view):
                return edge, False
            first = edge
            while first < len(rows) and rows[first].side == 'center' and clock_time(rows[first].text, now):
                first += 1
            if first == len(rows) or not student(rows[first]):
                return edge, False
            top = self._run_top(group, rows, first)
            if last_read is None:
                return top, top == 0 and not fresh_labels(view)
            sender = rows[first].sender
            # Ordinary bubble wrapping cannot move a batch across a clock label.
            # An earlier label *after our last successful read*, with the same
            # uninterrupted sender on both sides, can prove those photos are new.
            # Only advance 'proven' once the earlier bubbles' own clock is visible.
            proven = top
            latest_clock = now.timestamp() + 300
            for i in range(top - 1, -1, -1):
                m = rows[i]
                if student(m) and m.sender == sender:
                    continue
                stamp = clock_time(m.text, now) if m.side == 'center' else None
                if stamp is None or not last_read < stamp.timestamp() <= latest_clock:
                    return proven, False
                latest_clock = stamp.timestamp()
                proven = i
            return proven, True

        satisfied = enough(visible)
        if extend and pool is None and (seek_edge or not satisfied or batch_start(visible)[1]):
            limit = (min(self.settings.history_recovery_pages, max(self.UNREAD_PAGES, expected * 2))
                     if expected else self.STALE_PAGES)
            previous = frame, layout, view
            with closing(self._older_pages(group, frame, layout, limit)) as history:
                for pages, page_frame, page_layout in history:
                    self.store.activity('window', f'{group}：补读这一批新消息的开头，第 {pages}/{limit} 屏', group)
                    older = self._page_messages(group, page_frame, page_layout, previous_cursor=previous_cursor)
                    matched = None
                    if seek_edge:
                        found = complete_edge(older)
                        if found is not None:
                            seek_edge = False
                            if same_student(found):
                                recovered = matched = found
                    connected = self._fresh_join(group, previous, (page_frame, page_layout, older), visible)
                    if connected is None and matched is not None and len(visible) == len(view):
                        # A crop-to-full match is itself an overlap. The later
                        # full bubbles in this older frame matched the latest view.
                        end = next(i for i, m in enumerate(older) if m is matched)
                        connected = older[:end+1] + visible
                    if connected is None:
                        if expected and self._counted(visible) < expected:
                            raise ViewportInterrupted(self.UNREAD_GAP)
                        if seek_edge:
                            failure = self.store.one('SELECT last_error FROM groups WHERE name=?', (group,))
                            if (failure or {}).get('last_error') != self.UNREAD_GAP:
                                raise ViewportInterrupted(self.UNREAD_GAP)
                            self.store.event('WARN', '缩小翻页步幅后仍未对上屏顶照片，先处理已核实的消息。', group=group)
                        self.store.event('INFO', '补读时两屏未能确认连续，保留已经连上的消息', group=group)
                        break
                    previous = page_frame, page_layout, older
                    visible = connected
                    satisfied = satisfied or enough(visible, older)
                    if satisfied and not seek_edge and not batch_start(visible)[1]:
                        break
        starts, why = [], []
        if recovered is not None:
            index = next((i for i, m in enumerate(visible) if m is recovered), None)
            if index is not None and not self.store.one(
                    "SELECT 1 FROM messages WHERE group_name=? AND sender=? AND side='left' AND kind='image' AND fingerprint=? LIMIT 1",
                    (group, self.canonical_sender(group, recovered.sender, True), recovered.fingerprint)):
                starts.append(index)
                why.append('在相邻两屏核实了屏顶露出的同学手稿')
        if burst:
            fresh = fresh_labels(visible)
            if fresh:
                starts.append(fresh[0])
                why.append(f'这一批消息的开头（{visible[fresh[0]].text}）')
        if expected:
            if self._counted(visible) < expected:
                self.store.event('WARN', f'{group}：企业微信显示 {expected} 条未读，补读范围内只找到 '
                                         f'{self._counted(visible)} 条，需核对是否漏收', group=group)
            n = 0
            for i in range(len(visible) - 1, -1, -1):
                n += self._counted([visible[i]])
                if n >= expected:
                    break
            starts.append(max(i, 0) if visible else 0)
            why.append(f'企业微信显示的 {expected} 条未读')
        if burst and not expected and not replied(view):
            # A recent label can itself be in the middle of the run (#124).
            top, _ = batch_start(visible)
            if top < len(visible) - len(view):
                starts.append(top)
                why.append('同一学生这一串消息的开头')
        if not starts:
            return list(view)
        start = min(starts)
        kept = visible[start:]
        if len(kept) > len(view):
            self.store.event('INFO', f'{group}：往上补读到{"、".join(why)}，比当前一屏多收 {len(kept) - len(view)} 条',
                             group=group)
        return kept

    def _run_top(self, group, rows, start):
        """Where the run of one student's bubbles that rows[start] belongs to begins.

        Walks up over the same sender's bubbles; a time label or notice, our or
        a teacher's reply, another sender or an unread name stops it.
        """
        if not 0 < start < len(rows):
            return start
        first = rows[start]
        if first.side != 'left' or not first.sender or self.is_staff(first.sender):
            return start
        sender = self.canonical_sender(group, first.sender, True)
        top = start
        while top > 0:
            above = rows[top - 1]
            if (above.side != 'left' or not above.sender or self.is_staff(above.sender)
                    or self.canonical_sender(group, above.sender, True) != sender):
                break
            top -= 1
        return top

    def _boundary_is_stale(self, tail):
        """Is the newest recorded message older than `resync_after_hours`?"""
        hours = float(getattr(self.settings, 'resync_after_hours', 0) or 0)
        if hours <= 0:
            return False
        try:
            seen = datetime.fromisoformat(tail[0]['seen_at'])
        except (TypeError, ValueError, KeyError):
            return False
        return datetime.now().astimezone() - seen > timedelta(hours=hours)

    def _older_pages(self, group, frame, layout, limit):
        """Yield older frames, including pages occupied entirely by a cut bubble."""
        viewport = Viewport(self, group)
        failure = self.store.one('SELECT last_error FROM groups WHERE name=?', (group,))
        if (failure or {}).get('last_error') == self.UNREAD_GAP:
            viewport.PAGE_NOTCHES = 1
        interrupted = False
        try:
            for step in range(1, limit + 1):
                self.heartbeat()
                page = viewport.page_up(frame, layout)
                if page is None:
                    break
                frame, layout = page
                yield step, frame, layout
        except NavigationError:
            interrupted = True
            raise
        finally:
            self._last_view.pop(group, None)
            if not interrupted:
                viewport.restore()

    @staticmethod
    def _translated_message(a, b, shift):
        return (shift is not None and shift >= 0 and len(a.box) == len(b.box) == 4
                and abs(a.box[1]-b.box[1]-shift) <= 6 and abs(a.box[3]-b.box[3]-shift) <= 6)

    @staticmethod
    def _merge_overlap_senders(older, newer, *, shift=None):
        """Keep a name read on either screen, only for a proven overlapping bubble.

        Different students can send the same photo; neighbouring names alone do
        not establish ownership. A translated pixel position or a distinctive
        multi-bubble overlap is required, and a clean conflicting name wins over
        no inference (leave both observations alone).
        """
        if not older or len(older) != len(newer):
            return
        # No pixel translation: only a distinctive exact sequence, not a lone
        # repeated photo or two copies of the same short text, is sufficient.
        landmarks = {(a.side, a.kind, a.fingerprint) for a, b in zip(older, newer)
                     if a.fingerprint and a.fingerprint == b.fingerprint}
        named_landmark = any(a.side == b.side == 'left' and a.sender and b.sender and
                             not a.sender_cut and not b.sender_cut and
                             vision.norm_name(a.sender) == vision.norm_name(b.sender) and
                             a.fingerprint == b.fingerprint for a, b in zip(older, newer))
        contextual = shift is None and len(landmarks) >= 2 and named_landmark
        for a, b in zip(older, newer):
            translated = ReaderMixin._translated_message(a, b, shift)
            if not (translated or contextual) or a.side != 'left' or b.side != 'left' or a.kind != b.kind:
                continue
            if not a.fingerprint or a.fingerprint != b.fingerprint:
                if not translated or a.kind != 'image' or a.thumb is None or b.thumb is None:
                    continue
                from .images import same_picture
                if not same_picture(a.thumb, b.thumb):
                    continue
            a_clean = bool(a.sender and not a.sender_cut)
            b_clean = bool(b.sender and not b.sender_cut)
            if a_clean == b_clean:
                continue
            known, missing = (a, b) if a_clean else (b, a)
            if missing.sender and vision.norm_name(missing.sender) not in vision.norm_name(known.sender):
                continue
            missing.sender, missing.sender_cut = known.sender, False
            missing.extra['sender_verified_overlap'] = True

    def _join(self, older, newer, *, shift=None):
        """Concatenate two overlapping pages, keeping repeated content (re-sent photos)."""
        def same(a, b):
            if self._same(a, _row(b)):
                return True
            # The photo can load at higher quality between the two captures.
            # Geometry plus independent image similarity proves this occurrence;
            # neither visual similarity nor an adjacent sender is enough alone.
            if not (self._translated_message(a, b, shift) and a.side == b.side and a.kind == b.kind == 'image'
                    and a.thumb is not None and b.thumb is not None):
                return False
            if a.sender and b.sender and not a.sender_cut and not b.sender_cut and \
                    vision.similar(vision.norm_name(a.sender), vision.norm_name(b.sender)) < .8:
                return False
            from .images import same_picture
            return same_picture(a.thumb, b.thumb)
        for k in range(min(len(older), len(newer)), 0, -1):
            if all(same(older[len(older) - k + t], newer[t]) for t in range(k)):
                self._merge_overlap_senders(older[-k:], newer[:k], shift=shift)
                return older + newer[k:]
        return older + newer

    def _anchor(self, visible, tail, observed_at=None, *, allow_single=True, contextual_only=False):
        options = dict(allow_single=allow_single, contextual_only=contextual_only)
        current = self._sequence_anchor(visible, tail, observed_at, **options)
        if not any('previous_observations' in m.extra for m in visible):
            return current[1] if current else None

        # Reconstruct the old reader's text observations in memory only. Map the
        # old boundary back to the actual bubbles before slicing the unread suffix.
        previous, owners = [], []
        for index, message in enumerate(visible):
            for observation in message.extra.get('previous_observations', [message]):
                previous.append(observation)
                owners.append(index)

        old = self._sequence_anchor(previous, tail, observed_at, **options)
        if old:
            mapped = owners[old[1]]
            if not current or (old[0], -mapped) > (current[0], -current[1]):
                return mapped
        return current[1] if current else None

    def _sequence_anchor(self, visible, tail, observed_at, *, allow_single, contextual_only):
        """Locate the end of the recorded sequence, not its last text bubble.

        A matching text followed by recorded photos advances over those photos
        as one sequence. Photos/short replies alone are not content dedup keys.
        An exact dated clock plus the same sender and bubble also identifies a
        short boundary. Labels can change from 23:38 to 昨天23:38 at midnight.
        """
        history = list(reversed(tail))
        stored = [row for row in history if row['side'] != 'center']
        current = [(i, message) for i, message in enumerate(visible) if message.side != 'center']
        if not stored or not current:
            return None
        observed_at = observed_at or now_iso()
        clocks = _clock_edges((m.side, m.text, observed_at) for m in visible)
        recorded = _clock_edges((r['side'], r.get('text'), r.get('seen_at')) for r in history)
        clock_of = {id(row): recorded.get(i) for i, row in enumerate(history)}

        def search(stored):
            last_clock = clock_of.get(id(stored[-1]))
            candidates = []
            for end, (index, message) in enumerate(current):
                clock = clocks.get(index)
                if last_clock and clock and clock != last_clock:
                    continue
                if not self._same(message, stored[-1]):
                    # #168: the same 19:06 receipt OCR'd as 叶知秋收到 and 一叶知秋收到.
                    # The preceding student's long question and the minute identify this occurrence.
                    last = stored[-1]
                    if not (message.side == last['side'] == 'right' and message.kind == last['kind'] == 'text'
                            and clock and clock == last_clock and end and len(stored) >= 2
                            and stored[-2]['side'] == 'left' and stored[-2]['kind'] == 'text'
                            and len(stored[-2]['fingerprint'] or '') >= 15 and self._same(current[end-1][1], stored[-2])
                            and ack_name_variant(message.fingerprint, last['fingerprint'], stored[-2].get('sender'),
                                                 self.settings.ack_text)):
                        continue
                timed = bool(last_clock and clock == last_clock and
                             _plain(message.fingerprint) == _plain(stored[-1]['fingerprint']) and
                             (message.side == 'right' or (message.sender and not message.sender_cut and
                              vision.norm_name(message.sender) == vision.norm_name(stored[-1].get('sender') or ''))))
                run = 1
                while run <= end and run < len(stored) and self._same(current[end - run][1], stored[-1 - run]):
                    run += 1
                # A crash can leave newer image rows committed after an older
                # text cursor. Use the observations before that transition to
                # distinguish a genuine repeat from its earlier occurrence.
                prior = end - run
                if prior >= 0 and run < len(stored) and 'previous_observations' in current[prior][1].extra:
                    observations = (reversed(m.extra.get('previous_observations', [m]))
                                    for _, m in reversed(current[:prior + 1]))
                    for old in chain.from_iterable(observations):
                        if run == len(stored) or not self._same(old, stored[-1 - run]):
                            break
                        run += 1
                has_text = any(row['kind'] == 'text' for row in stored[-run:])
                long_text = (message.kind == 'text' and len(message.fingerprint or '') >= 15
                             and sum(self._same(message, row) for row in stored) == 1)
                first_content = allow_single and len(stored) == 1 and end == 0 and message.fingerprint == stored[-1]['fingerprint']
                # A multi-photo run is useful when its leading text is above the
                # viewport; a lone matching photo is deliberately insufficient.
                sequence = run >= 2 and (not contextual_only or len({(r['side'], r['fingerprint'])
                                         for r in stored[-run:]}) >= 2)
                if timed or sequence or (not contextual_only and (long_text or first_content)):
                    candidates.append((timed, run, has_text, -end, index))
            return candidates

        candidates = search(stored)
        if not candidates:
            # An earlier build could record one message twice (the clock above it
            # turned into “昨天HH:MM” after midnight). Collapse such exact
            # back-to-back duplicates and try again.
            collapsed = []
            for row in stored:
                if collapsed and all(collapsed[-1].get(k) == row.get(k) for k in ('kind', 'side', 'sender', 'fingerprint')):
                    continue
                collapsed.append(row)
            if len(collapsed) < len(stored):
                candidates = search(collapsed)
        if not candidates:
            # A recalled message stays in the record but is gone from the chat
            # (only "X撤回了一条消息" is left). When the boundary was that message,
            # nothing matched and the search fell back to first-read rules.
            candidates = self._search_without_recalled(search, stored, visible)
        reloaded = []
        if not candidates:
            # A photo recorded before it had finished loading keeps a fingerprint
            # the chat never shows again (11-20 测试 #875: recorded at 20:19:42,
            # 94-100 bits from every photo on 15 pages later, where the same photo
            # differs by 0-6). Search without the newest one to three photo rows.
            for k in range(1, 4):
                if len(stored) <= k or any(r['kind'] != 'image' for r in stored[-k:]):
                    break
                found = search(stored[:-k])
                if found:
                    candidates, reloaded = found, stored[-k:]
                    break
        if not candidates:
            return None
        # More surrounding context wins. On identical repeated sequences keep
        # the first occurrence: a genuine resend after it remains unread.
        best = max(candidates)
        anchor = best[-1]
        if reloaded:
            # Those rows must be the next photos on screen, same side and sender:
            # they are the same messages, now loaded, not new ones. Anything else
            # is not explained: give up rather than guess.
            following = [i for i in range(anchor + 1, len(visible)) if visible[i].side != 'center'][:len(reloaded)]
            if len(following) < len(reloaded) or not all(
                    visible[i].kind == 'image' and visible[i].side == r['side'] and
                    (r['side'] == 'right' or vision.norm_name(visible[i].sender or '') == vision.norm_name(r.get('sender') or ''))
                    for i, r in zip(following, reloaded)):
                return None
            self.__dict__.setdefault('_reloaded_rows', []).extend(
                (r['id'], visible[i].fingerprint) for i, r in zip(following, reloaded) if r.get('id'))
            anchor = following[-1]
        # A clock/recall marker cannot establish the boundary, but if it still
        # follows that boundary it must not be inserted again on every visit.
        trailing = []
        for row in tail:
            if row['side'] != 'center':
                break
            trailing.append(row)
        for row in reversed(trailing):
            if anchor + 1 < len(visible) and self._same(visible[anchor + 1], row):
                anchor += 1
        return best[:3], anchor

    def _calibrate(self, group, visible, request):
        """Workbench reset: record the latest screen as already read (no questions), optionally skip open ones."""
        skipped = []
        with self.store.tx() as db:
            for m in visible:
                sender = self.canonical_sender(group, m.sender, m.sender_cut) if m.side == 'left' else ''
                quote = m.extra.get('quote')
                db.execute('INSERT INTO messages(group_name,side,sender,kind,fingerprint,text,image_path,role,question_id,seen_at,quote) '
                           'VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                           (group, m.side, sender, m.kind, m.fingerprint, m.text, None,
                            'system' if m.side == 'center' else 'old', None, now_iso(),
                            json.dumps(dict(sender=quote['sender'], text=quote['text']), ensure_ascii=False) if quote else None))
            if request.get('skip_open'):
                for q in db.execute("SELECT id FROM questions WHERE group_name=? AND status IN ('COLLECTING','READY','CLASSIFYING',"
                                    "'NEEDS_CONTEXT','CLASSIFIED','ANSWERING','ANSWERED','SENDING')", (group,)).fetchall():
                    skipped.append(q[0])
                    db.execute("UPDATE questions SET status='SKIPPED' WHERE id=?", (q[0],))
                    for key in (f'delivery_pending:{q[0]}', f'delivery_retry:{q[0]}', f'delivery_hold:{q[0]}'):
                        db.execute('DELETE FROM kv WHERE key=?', (key,))
            db.execute('DELETE FROM kv WHERE key=?', (f'calibrate:{group}',))
            db.execute('UPDATE groups SET initialized=1, error_count=0, retry_at=0, last_error=NULL WHERE name=?', (group,))
        self.store.event('INFO', f'{group}：已按人工要求校准已读位置，当前画面 {sum(m.side != "center" for m in visible)} 条消息都算已读，'
                                 '之后的新消息才收题' + (f'；已跳过未发完的题 #{"、#".join(map(str, skipped))}' if skipped else ''),
                         group=group)

    CONFIRMS = re.compile(r'对|是的|是滴|没错|正确|改好了|改对了|确认|^嗯+$|^ok$', re.I)
    DOUBTS = re.compile(r'不|还没|没改|没对|没有|吗|？|\?')

    RECALL = re.compile(r'^(?:来自微信的)?(.+?)撤回了一条消息')

    @classmethod
    def recall_notice(cls, text):
        """("right", "") for 你撤回了…, ("left", name) for 来自微信的X撤回了…, else None."""
        text = (text or '').strip()
        if '无法撤回' in text:
            return None
        match = cls.RECALL.match(text)
        if not match:
            return None
        who = match.group(1).strip()
        return ('right', '') if who == '你' else ('left', vision.norm_name(who))

    def _search_without_recalled(self, search, stored, visible, window=12):
        """Search again with stored rows left out that a visible recall notice can explain."""
        from itertools import combinations
        recalls = [n for n in (self.recall_notice(m.text) for m in visible if m.side == 'center') if n]
        if not recalls:
            return []

        def fits(row, notice):
            side, name = notice
            if row['side'] != side:
                return False
            return side == 'right' or vision.similar(vision.norm_name(row.get('sender') or ''), name) >= 0.8
        start = max(0, len(stored) - window)
        options = [k for k in range(start, len(stored)) if any(fits(stored[k], n) for n in recalls)]
        for count in range(1, min(len(recalls), 3) + 1):
            for drop in sorted(combinations(options, count), key=lambda c: sorted(c, reverse=True), reverse=True):
                rest = [row for k, row in enumerate(stored) if k not in drop]
                if not rest:
                    continue
                candidates = search(rest)
                if candidates:
                    self.__dict__.setdefault('_recalled_rows', []).extend(
                        stored[k]['id'] for k in drop if stored[k].get('id'))
                    return candidates
        return []

    def _mark_recalled(self, group, ids):
        """Rows the chat shows as recalled: out of the read record, and out of a question not yet sent."""
        for mid in dict.fromkeys(ids):
            row = self.store.one('SELECT id, role, sender, question_id FROM messages WHERE id=? AND group_name=?', (mid, group))
            if not row or row['role'] == 'recalled':
                continue
            self.store.run("UPDATE messages SET role='recalled', question_id=NULL WHERE id=?", (mid,))
            question = self.store.one('SELECT * FROM questions WHERE id=?', (row['question_id'],)) if row['question_id'] else None
            note = ''
            if question and question['status'] in self.HUMAN_TAKES_OVER[:7]:
                left = self.store.one('SELECT COUNT(*) n FROM messages WHERE question_id=?', (question['id'],))['n']
                if not left:
                    self.store.run("UPDATE questions SET status='IGNORED', reason='学生已撤回' WHERE id=?", (question['id'],))
                    note = f'，#{question["id"]} 只有这一条，已不作答'
                else:
                    self._recollect(question, time.time())
                    note = f'，已从 #{question["id"]} 里去掉，重新作答'
            self.store.event('INFO', f'{group}：{row["sender"] or "本账号"} 撤回了一条消息{note}', row['question_id'], group)

    def fill_context(self, group, row):
        """Scroll back for the student's earlier photos and words, attach them, answer.

        If nothing turns up the question is answered anyway; the answer spec
        then has DeepSeek ask the student to send the question again.
        """
        self.store.activity('window', f'{group}：往前翻聊天记录，为 {row["student"]} 找题面', group, row['id'])
        frame, layout = self.open_group(group)
        student = row['student']
        frame, layout, _ = Viewport(self, group).to_latest()
        since = (datetime.now().astimezone() - timedelta(hours=24)).isoformat(timespec='seconds')
        known = self.store.all("SELECT m.kind, m.side, m.fingerprint FROM messages m JOIN questions q ON q.id=m.question_id "
                               "WHERE q.group_name=? AND q.student=? AND q.created_at>=?", (group, student, since))
        found = []
        pages_after_photo = None
        with closing(self._older_pages(group, frame, layout, 15)) as history:
            for _, frame, layout in chain([(0, frame, layout)], history):
                for message in self._page_messages(group, frame, layout):
                    if message.cut or message.side != 'left' or message.kind not in ('image', 'text'):
                        continue
                    if self.canonical_sender(group, message.sender, message.sender_cut) != student:
                        continue
                    if any(self._same(message, k) for k in known) or any(self._same(message, _row(f)) for f in found):
                        continue
                    found.append(message)
                if any(f.kind == 'image' for f in found):
                    pages_after_photo = 0 if pages_after_photo is None else pages_after_photo + 1
                    if pages_after_photo >= 1:   # one more page picks up the rest of a photo set
                        break
        Viewport(self, group).capture()    # the search may finish without scrolling
        images = 0
        for message in found:
            text, path = message.text, None
            if message.kind == 'image':
                images += 1
                text, path = read_picture(message.thumb, self.settings.wecom_cache_root, self.settings.image_lookback_hours,
                                          retain=lambda source: self.retain_photo(group, source))
            elif message.extra.get('file'):
                from .documents import message_text
                text = message_text(message.extra['file'], self.settings.wecom_cache_root)
            cursor = self.store.run('INSERT INTO messages(group_name,side,sender,kind,fingerprint,text,image_path,role,question_id,seen_at) '
                                    'VALUES(?,?,?,?,?,?,?,?,?,?)', (group, 'left', student, message.kind, message.fingerprint,
                                                                    text, path, 'context', row['id'], now_iso()))
            if message.kind == 'image' and message.thumb is not None:
                try:
                    message.thumb.save(self.settings.thumbs_dir / f'{cursor.lastrowid}.png')
                except OSError:
                    pass
        self.store.run("UPDATE questions SET status='READY', context_searched=1, context_plan=NULL, plan=NULL WHERE id=?", (row['id'],))
        if found:
            self.store.event('INFO', f'{group}：往前为 {student} 找到 {images} 张图片、{len(found) - images} 条文字，补进题面', row['id'], group)
        else:
            self.store.event('WARN', f'{group}：往前没找到 {student} 这道题的题面，将请学生补发', row['id'], group)
        self.wake.set()

    def visit(self, group):
        # WeCom's own unread count from the sidebar badge (scheduler.tick_hook). Opening
        # the chat clears the badge, so it is kept until this read has been taken in.
        unread_key = f'unread:{group}'
        unread = self.store.get(unread_key) or {}
        if unread and not unread.get('opened'):
            self.store.put(unread_key, dict(unread, opened=True))
        frame, layout = self.open_group(group)
        unread = self.store.get(unread_key) or unread  # open_group may have found a badge on the empty list
        expected = int(unread.get('count') or 0) or None
        if not self.title_matches(vision.read_title(frame.image, layout), group):
            raise ViewportInterrupted('GROUP_CHANGED_WHILE_READING')
        # Always read from the newest message. WeCom may reopen a chat where it
        # was left, or at the first unread; the boundary search only pages up.
        viewport = Viewport(self, group)
        frame, layout, bottom = viewport.to_latest()
        # Unchanged chat pixels mean nothing new: skip the OCR pass.
        signature = vision.chat_signature(frame.image, layout)
        group_state = self.store.one('SELECT initialized FROM groups WHERE name=?', (group,))
        if (self._last_view.get(group) != signature or not (group_state and group_state['initialized'])
                or self.store.get(f'calibrate:{group}')):
            saved = self.store.get(f'read_boundary:{group}') or {}
            version = saved.get('version', 1)
            visible = self._page_messages(group, frame, layout, previous_cursor=version if version < PARSER_VERSION else False)
            # The "N条新消息" pill: the same WeCom count when the badge was not
            # caught (11-23 #124). Paging up clears it, so it is kept like the badge
            # until this read has been taken in. Only for how far up a resync reads:
            # the missed-messages warning stays with the badge.
            above = vision.unread_above(frame.image, layout)
            if above and above > int(unread.get('above') or 0):
                unread = dict(unread, above=above, opened=True)
                self.store.put(unread_key, unread)
            observed_at = now_iso()
            self._recalled_rows = []
            self._reloaded_rows = []
            calibrate = self.store.get(f'calibrate:{group}')
            if calibrate:
                # Manual reset from the workbench: everything on the latest screen
                # is already read; only later messages become questions.
                new, first, replay_only = visible, False, True
                self._calibrate(group, visible, calibrate)
            else:
                new, first = self.read_view(group, frame, layout, visible, signature, bottom=bottom,
                                            unread=max(expected or 0, int(unread.get('above') or 0)) or None)
                viewport.verify_view(frame, layout)
                if expected and not first and self._counted(new) < expected:
                    # A second opinion on the read position, reported, not acted on: taking
                    # older rows on a guess would answer recorded messages again.
                    self.store.event('WARN', f'{group}：企业微信角标显示 {expected} 条未读，按已读位置只读到 '
                                             f'{self._counted(new)} 条，请留意是否漏收', group=group)
                recovered = self._recover_unattributed_images(group, visible)
                if recovered:
                    new = [m for m in new if id(m) not in recovered]
                replay_only = self.ingest(group, new, first)
                if self._recalled_rows:
                    self._mark_recalled(group, self._recalled_rows)
                for mid, fingerprint in dict(self._reloaded_rows).items():
                    # The photo as it shows now that it has loaded, so the next read finds it.
                    self.store.run('UPDATE messages SET fingerprint=? WHERE id=? AND group_name=?', (fingerprint, mid, group))
                    self.store.event('INFO', f'{group}：一张图片记录时还没加载完，已按加载后的样子更新（消息 {mid}）', group=group)
            accepted = new if first else visible
            last = next((m for m in reversed(accepted) if m.side != 'center'), None)
            refresh_preview = saved.get('signature') == signature and 'preview' not in saved
            migrate = bool(saved and (not saved.get('cursor_state') or version < PARSER_VERSION))
            if last and (new or first or refresh_preview or migrate):
                latest = self.store.one("SELECT MAX(id) AS id FROM messages WHERE group_name=? AND role NOT IN ('context','record','recalled')", (group,))
                latest_id = latest['id'] or 0
                preview = (last.text or '')[:40]
                if new or first or migrate:
                    tail = [dict(_row(m), text=m.text if m.side == 'center' else '', seen_at=observed_at)
                            for m in reversed(accepted[-32:])]
                    cursor_state = CursorState.captured(accepted, observed_at, SendLedger(self.store).recent(group))
                    self.store.put(f'read_boundary:{group}', dict(version=PARSER_VERSION, last_id=latest_id, tail=tail,
                                                                  cursor_state=cursor_state.to_dict(),
                                                                  signature=signature, resynced=(replay_only if new or first else bool(saved.get('resynced'))),
                                                                  preview=preview))
                elif saved.get('last_id') == latest_id:
                    # An unchanged screen can supply the excerpt missing on older cursors.
                    previous = next((r for r in saved.get('tail', []) if r['side'] != 'center'), None)
                    if previous and all(previous.get(k) == v for k, v in _row(last).items()):
                        self.store.put(f'read_boundary:{group}', dict(saved, preview=preview))
            if not group_state['initialized'] and not first:
                self.store.run('UPDATE groups SET initialized=1 WHERE name=?', (group,))
            self._last_view[group] = signature
        if unread:
            # Taken in (or nothing changed on screen): the count has been used.
            self.store.run('DELETE FROM kv WHERE key=?', (unread_key,))
        self.fetch_originals(group)
        self.open_records(group)     # forwarded chat records: open and read them in full (records.py)

    def _recover_unattributed_images(self, group, visible):
        """A later normal read may prove the name of a previously retained photo.

        Compare two distinct exact neighbouring *messages* as occurrence
        witnesses as well as the photo pixels and the freshly read name. Never
        attach a photo merely because the nearby photos have the same sender.
        """
        rows = list(reversed(self.store.all("SELECT id,side,kind,sender,fingerprint,role,question_id FROM messages "
            "WHERE group_name=? AND side!='center' AND role NOT IN ('context','record','recalled') ORDER BY id DESC LIMIT 100", (group,))))
        unknown = [i for i,r in enumerate(rows) if r['role'] == 'unattributed' and r['kind'] == 'image']
        if not unknown:
            return set()
        from .images import _load, same_picture
        view = [m for m in visible if m.side != 'center']
        claimed = {}

        def anchor(message, row):
            return (message.side == row['side'] and message.kind == row['kind'] and
                    bool(message.fingerprint) and message.fingerprint == row['fingerprint'] and
                    (message.side != 'left' or (message.sender and row['sender'] and not message.sender_cut and
                     vision.norm_name(message.sender) == vision.norm_name(row['sender']))))

        for i in unknown:
            if not 0 < i < len(rows)-1:
                continue
            row, before, after = rows[i], rows[i-1], rows[i+1]
            if len({before['fingerprint'], row['fingerprint'], after['fingerprint']}) != 3:
                continue
            thumb = None
            matches = []
            for j in range(1, len(view)-1):
                m = view[j]
                if not (m.side == 'left' and m.kind == 'image' and m.sender and not m.sender_cut and
                        anchor(view[j-1], before) and anchor(view[j+1], after)):
                    continue
                if m.fingerprint != row['fingerprint']:
                    if thumb is None:
                        try:
                            thumb = _load(self.settings.thumbs_dir / f'{row["id"]}.png')
                        except (OSError, ValueError):
                            continue
                    if m.thumb is None or not same_picture(thumb, m.thumb):
                        continue
                matches.append(m)
            if len(matches) == 1:
                claimed.setdefault(id(matches[0]), []).append((row, before, after, matches[0]))
        recovered = set()
        for occurrence, proposals in claimed.items():
            if len(proposals) != 1:
                continue
            row, before, after, message = proposals[0]
            sender = self.canonical_sender(group, message.sender, False)
            staff = self.is_staff(sender)
            qids = {r['question_id'] for r in (before, after) if r['question_id'] and
                    vision.norm_name(r['sender']) == vision.norm_name(sender)}
            if not staff and len(qids) != 1:
                continue
            qid = None if staff else next(iter(qids))
            with self.store.tx() as db:
                question = dict(self.store.one('SELECT * FROM questions WHERE id=?', (qid,)) or {}) if qid else {}
                if not staff and (question.get('group_name') != group or question.get('student') != sender or
                        question.get('status') not in self.ACK_WAITING):
                    # Do not silently reopen a delivered/terminated question.
                    continue
                changed = db.execute("UPDATE messages SET sender=?,role=?,question_id=?,fingerprint=? WHERE id=? AND role='unattributed'",
                                     (sender,'staff' if staff else 'student',qid,message.fingerprint,row['id'])).rowcount
                if not changed:
                    continue
                if qid:
                    self._recollect(question, time.time())
            self.store.event('INFO', f'{group}：消息 {row["id"]} 已通过再次读取同一图片和发送者恢复归属', qid, group)
            recovered.add(occurrence)
        return recovered

    def retain_photo(self, group, source):
        from .images import retain_original
        try:
            return retain_original(source, self.settings.data_dir)
        except OSError as error:
            available = Path(source).is_file()
            action = '先使用当前文件' if available else '保留缩略图，继续找回原图'
            self.store.event('WARN', f'{group}：保存收到的图片时未能复制原文件，{action}（{error.strerror or type(error).__name__}）', group=group)
            return str(source) if available else None

    def fetch_originals(self, group):
        """Recover a pending original from cache or open its bubble in recent history."""
        from PIL import Image
        from .images import find_original, original_text
        since = (datetime.now().astimezone() - timedelta(hours=2)).isoformat(timespec='seconds')
        rows = self.store.all(
            "SELECT m.id,m.fingerprint,m.kind,m.side,m.sender,COALESCE(CAST(k.value AS INTEGER),0) AS tries "
            "FROM messages m JOIN questions q ON q.id=m.question_id LEFT JOIN kv k ON k.key='original_tries:'||m.id "
            "WHERE m.group_name=? AND m.kind='image' AND m.role IN ('student','context') AND m.image_path IS NULL "
            "AND m.seen_at>=? AND q.status IN ('COLLECTING','READY') AND COALESCE(CAST(k.value AS INTEGER),0)<2 "
            "ORDER BY m.id LIMIT 4", (group, since))
        pending = {}
        from .images import SMALL_EDGE, quality
        # Only WeCom's compressed copy (long edge under 1000 px) of a photo whose question is not
        # being answered yet: open it once, so WeCom fetches the sharper one (user, 11-21: "获取不到清晰原图").
        small = []
        for row in self.store.all(
            "SELECT m.id,m.fingerprint,m.kind,m.side,m.sender,m.image_path,0 AS tries, "
            "EXISTS(SELECT 1 FROM kv WHERE kv.key='original_upgrade:'||m.id) AS upgraded FROM messages m "
            "JOIN questions q ON q.id=m.question_id WHERE m.group_name=? AND m.kind='image' AND m.role IN ('student','context') "
            "AND m.image_path IS NOT NULL AND m.seen_at>=? AND q.status IN ('COLLECTING','READY') ORDER BY m.id", (group, since)):
            previous = Path(row['image_path'])
            if not previous.is_relative_to(self.settings.data_dir) and previous.is_file():
                kept = self.retain_photo(group, previous)
                if kept and kept != str(previous):
                    self.store.run('UPDATE messages SET image_path=? WHERE id=? AND image_path=?',
                                   (kept, row['id'], str(previous)))
            if not row['upgraded'] and len(small) < 4 and quality(row['image_path'])[0] < SMALL_EDGE:
                small.append(row)
        upgrading = set()

        def save(row_id, path):
            path = self.retain_photo(group, path)
            if not path:
                return
            self.store.run('UPDATE messages SET image_path=?,text=? WHERE id=? AND image_path IS NULL',
                           (path, original_text(path), row_id))
            self.store.event('INFO', f'{group}：已找回原图并重新识别', group=group)

        def upgrade(row, path):
            """Keep the sharper copy if this one is (bigger, or same size and less compressed)."""
            current = self.store.one('SELECT image_path FROM messages WHERE id=?', (row['id'],))
            before = quality(current['image_path'])
            if not path or 'photo-previews' in str(path) or quality(path) <= before:
                return False
            path = self.retain_photo(group, path)
            if not path:
                return False
            after = quality(path)
            if before == (0, 0) and after[0] < SMALL_EDGE:
                self.store.run("UPDATE messages SET image_path=?,text=COALESCE(NULLIF(text,''),?) WHERE id=?",
                               (path, original_text(path), row['id']))
                self.store.event('WARN', f'{group}：消息 {row["id"]} 的原图已失效，已保留原有识别文字及找回的小图', group=group)
                return False
            self.store.run('UPDATE messages SET image_path=?,text=? WHERE id=?', (path, original_text(path), row['id']))
            self.store.event('INFO', f'{group}：照片换成更清楚的一份（{before[0]} px、{before[1] // 1024} KB → '
                                     f'{after[0]} px、{after[1] // 1024} KB），重新识别', group=group)
            return True

        for row in small:
            mid = row['id']
            self.store.put(f'original_upgrade:{mid}', 1)          # once per photo
            thumb_path = self.settings.thumbs_dir / f'{mid}.png'
            if not thumb_path.is_file():
                continue
            with Image.open(thumb_path) as opened:
                thumb = opened.convert('RGB')
            if not upgrade(row, find_original(thumb, self.settings.wecom_cache_root, self.settings.image_lookback_hours)):
                pending[mid] = (row, thumb)
                upgrading.add(mid)

        for row in rows:
            mid = row['id']
            thumb_path = self.settings.thumbs_dir / f'{mid}.png'
            path, thumb = None, None
            if thumb_path.is_file():
                with Image.open(thumb_path) as opened:
                    thumb = opened.convert('RGB')
                path = find_original(thumb, self.settings.wecom_cache_root, self.settings.image_lookback_hours)
            if path:
                save(mid, path)
            else:
                pending[mid] = (row, thumb)
        if not pending:
            return
        frame, layout = self.open_group(group)
        self.store.activity('window', f'{group}：查找只有缩略图的照片，必要时往回翻聊天记录', group)
        frame, layout, _ = Viewport(self, group).to_latest()
        with closing(self._older_pages(group, frame, layout, 8)) as older:
            for _, frame, layout in chain([(0, frame, layout)], older):
                shown = self._chat_messages(frame.image, layout)
                # Recapture after closing a preview: a new chat bubble may have shifted the next target.
                for mid, (row, thumb) in list(pending.items()):
                    matches = [m for m in shown if not m.cut and self._same(m, row)]
                    if not matches:
                        continue
                    match = min(matches, key=lambda m: vision.hamming(m.fingerprint, row['fingerprint']))
                    path = self._download_photo(frame, match, thumb if thumb is not None else match.thumb)
                    frame, layout = self.capture()
                    if not self.title_matches(vision.read_title(frame.image, layout), group):
                        raise ViewportInterrupted('GROUP_CHANGED_WHILE_READING')
                    if mid in upgrading:
                        upgrade(row, path)     # no sharper copy: the compressed one is all WeCom has, keep it
                    elif path:
                        save(mid, path)
                    else:
                        self.store.event('WARN', f'{group}：打开照片后仍没找到原图（第 {row["tries"]+1} 次）', group=group)
                    if mid not in upgrading:
                        self.store.put(f'original_tries:{mid}', row['tries'] + 1)
                    del pending[mid]
                    if pending:
                        shown = self._chat_messages(frame.image, layout)
                if not pending:
                    break
        for mid, (row, _) in pending.items():
            if mid in upgrading:
                continue                # the compressed copy stays; nothing is missing
            self.store.put(f'original_tries:{mid}', row['tries'] + 1)
            self.store.event('WARN', f'{group}：最近聊天记录中未定位到照片（第 {row["tries"]+1} 次）', group=group)

    def _download_photo(self, frame, message, thumb):
        from .images import SMALL_EDGE, find_original, quality
        from .wecom import close_window, preview_windows
        already = set(preview_windows())
        best, best_quality = None, (0, 0)
        x0, y0, x1, y1 = message.box
        try:
            self.window.click(frame, ((x0+x1)//2,(y0+y1)//2), double=True)
            for _ in range(8):
                time.sleep(0.8)
                path = find_original(thumb, self.settings.wecom_cache_root, self.settings.image_lookback_hours)
                if path:
                    size = quality(path)
                    if size[0] >= SMALL_EDGE:
                        return path
                    if size > best_quality:
                        best, best_quality = path, size
            # No full-size file in WeCom's cache even with the photo open (11-20 #62: two pages
            # of an 应用文, never cached, so the essay was left out). The preview window
            # shows the photo clearly: keep that rendering, if it is this photo.
            for handle in preview_windows():
                if handle not in already:
                    path = self._save_preview(handle, thumb)
                    if path and quality(path) > best_quality:
                        return path
            return best
        finally:
            for handle in preview_windows():
                if handle not in already:
                    close_window(handle)
            time.sleep(0.5)

    def _save_preview(self, handle, thumb):
        """The photo as WeCom's preview window shows it, saved as its original; None unless it is this photo."""
        from hashlib import sha256
        from .images import preview_photo
        from .wecom import WeComWindow, WeComUnavailable as Unavailable

        class Preview(WeComWindow):
            def _handle(self):
                return handle
        try:
            shot = Preview().capture()
        except (Unavailable, OSError):
            return None
        photo = preview_photo(shot.image, thumb)
        if photo is None:
            return None
        directory = self.settings.data_dir / 'photo-previews'
        directory.mkdir(exist_ok=True)
        path = directory / (sha256(photo.tobytes()).hexdigest()[:24] + '.png')
        photo.save(path)
        return str(path)

    def our_bodies(self, group):
        """Texts this program actually sent here: a right-side bubble sharing a run with one is 'self'.

        Only delivered text counts (send ledger, sent segments, sent answers). The
        whole generated answer used to count, so a teacher pasting an unsent part
        by hand was taken for the program and the takeover went unnoticed.
        """
        rows = self.store.all("SELECT id, student, status, answer, answer_messages, sent_segments FROM questions "
                              "WHERE group_name=? ORDER BY id DESC LIMIT 30", (group,))
        bodies = [vision.text_key(e['text']) for e in SendLedger(self.store).recent(group, 300)]
        for r in rows:
            # The bubble being sent right now (submitted, not yet read back) is
            # ours too: it was taken for a teacher's manual reply (11-19 #40).
            pending = self.store.get(f'delivery_pending:{r["id"]}')
            if isinstance(pending, dict) and pending.get('text'):
                bodies.append(vision.text_key(pending['text']))
            sent = int(r['sent_segments'] or 0)
            answer = (r['answer'] or '').split('\n\n【老师')[0]
            if r['status'] == 'HUMAN' and not sent:
                continue        # a teacher's own words
            if r['answer_messages'] and r['status'] != 'SENT':
                try:
                    bodies.extend(vision.text_key(p) for p in json.loads(r['answer_messages'])[:sent])
                except ValueError:
                    pass
            elif answer and (r['status'] == 'SENT' or sent):
                bodies.append(vision.text_key(answer))
        # Acknowledgements exactly as sent (with the name prefix), so a short “收到” is still recognised.
        for student in {r['student'] for r in rows}:
            bodies.append(vision.text_key(self._prefixed({'student': student}, self.settings.ack_text or '')))
        bodies.append(vision.text_key(self.settings.ack_text))
        return [b for b in bodies if b]

    @staticmethod
    def is_ours(fingerprint, bodies):
        """A right-side bubble shares a long run of text with something we sent."""
        if not fingerprint:
            return False
        for body in bodies:
            if len(body) <= 8 and len(fingerprint) > len(body) + 10:
                continue   # a short “收到” only explains a short bubble
            need = max(2, min(12, len(body) - 1 if len(body) > 4 else len(body), max(2, len(fingerprint) - 2)))
            if vision.shared_run(fingerprint[:200], body) >= need:
                return True
        return False

    def _first_read_boundary(self, messages, history, observed_at=None):
        # Recovery and its offline evaluation must apply the same fallback.
        ends = [i for i, row in enumerate(history) if row['side'] != 'center'][:12]
        for end in ends:
            anchor = self._anchor(messages, history[end:], observed_at, allow_single=False, contextual_only=True)
            if anchor is not None:
                return anchor
        return max((i for i, message in enumerate(messages) if message.side == 'right' or
                    (message.side == 'left' and self.is_staff(message.sender))), default=-1)

    def ingest(self, group, new, first):
        bodies = self.our_bodies(group)
        # On the first visit only messages after the last staff/self reply are open.
        last_reply = -1
        replay_only = False
        if first:
            history = self.store.all("SELECT side,kind,sender,fingerprint,text,seen_at FROM messages WHERE group_name=? "
                                     "AND role NOT IN ('context','record','recalled') ORDER BY id DESC LIMIT 600", (group,))
            last_reply = self._first_read_boundary(new, history)
            if history:
                skipped = last_reply + 1
                new = new[skipped:]
                replay_only = not any(m.side != 'center' for m in new)
                last_reply = -1
                if skipped:
                    self.store.event('INFO', f'{group}：重新定位，跳过画面中 {skipped} 条历史记录', group=group)
        for message in new:
            if message.side == 'left' and message.sender and not message.sender_cut:
                self.canonical_sender(group, message.sender)
        for index, message in enumerate(new):
            sender = self.canonical_sender(group, message.sender, message.sender_cut) if message.side == 'left' else ''
            if message.side == 'right':
                role = 'self' if self.is_ours(message.fingerprint, bodies) else 'human'
                if role == 'self' and message.kind == 'text' and self._ack_copy(group, message.fingerprint):
                    # The teacher typed the very 收到 the program sends, before the
                    # program had sent its own: it went out twice (11-19 #51).
                    role = 'human'
            elif message.side == 'center':
                role = 'system'
            elif not sender and message.kind == 'image':
                role = 'unattributed'
            elif not sender or self.is_staff(sender):
                role = 'staff'
            else:
                role = 'old' if index <= last_reply else 'student'
            image_path = None
            text = message.text
            question_id = None
            if role in ('student', 'unattributed') and message.kind == 'image':
                text, image_path = read_picture(message.thumb, self.settings.wecom_cache_root,
                                                self.settings.image_lookback_hours,
                                                retain=lambda source: self.retain_photo(group, source))
            elif role == 'student' and message.extra.get('file'):
                # A Word / PDF / text file: its contents, as if typed (11-23 测试 英语.docx).
                from .documents import message_text
                text = message_text(message.extra['file'], self.settings.wecom_cache_root)
            quote = message.extra.get('quote')
            ack_only = None
            if role in ('human', 'staff') and message.kind == 'text' and getattr(self.settings, 'local_intent_enabled', False):
                # Whether a teacher's own reply only acknowledges is the local model's call.
                try:
                    from .local_intent import teacher_ack
                    ack_only = teacher_ack(message.text, self.settings)
                except Exception:
                    ack_only = None
            with self.store.tx() as db:
                if role == 'student':
                    question_id = self._attach(group, sender, message.kind, text)
                elif role in ('human', 'staff') and message.kind == 'text':
                    self._human_reply(group, message.text, quote, ack_only)
                cursor = db.execute('INSERT INTO messages(group_name,side,sender,kind,fingerprint,text,image_path,role,question_id,seen_at,quote) '
                                    'VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                                    (group, message.side, sender, message.kind, message.fingerprint, text, image_path, role,
                                     question_id, now_iso(),
                                     json.dumps(dict(sender=quote['sender'], text=quote['text']), ensure_ascii=False) if quote else None))
            if message.kind == 'image' and message.thumb is not None and role in ('student', 'unattributed'):
                try:
                    message.thumb.save(self.settings.thumbs_dir / f'{cursor.lastrowid}.png')
                except OSError:
                    pass
            if role == 'unattributed':
                self.store.event('WARN', f'{group}：消息 {cursor.lastrowid} 的发送者未识别，已保留内容待确认，未归为老师或学生', group=group)
        if first:
            self.store.run('UPDATE groups SET initialized=1 WHERE name=?', (group,))
            action = '重建已读位置' if history else '首次读取'
            self.store.event('INFO', f'{group}：{action}，新增 {len(new)} 条消息记录', group=group)
        return replay_only

    def _attach(self, group, student, kind, text):
        """Join a message to the student's unanswered question, or open a new one.

        Students often send a question in several pieces. Anything that arrives
        before the answer starts going out belongs to the same question: it is
        collected again and answered as a whole (no second “收到”).
        """
        moment = time.time()
        row = self.store.one("SELECT * FROM questions WHERE group_name=? AND student=? AND status IN "
                             "('COLLECTING','READY','CLASSIFYING','NEEDS_CONTEXT','CLASSIFIED','ANSWERING','ANSWERED') "
                             "ORDER BY id DESC LIMIT 1", (group, student))
        if row is None and kind == 'text':
            asked = self.store.one("SELECT * FROM questions WHERE group_name=? AND student=? ORDER BY id DESC LIMIT 1",
                                   (group, student))
            if (not getattr(self.settings, 'local_intent_enabled', False) and asked and asked['kind'] == '确认批改'
                    and asked['status'] == 'SENT' and self.CONFIRMS.search(text or '')
                    and not self.DOUBTS.search(text or '')):
                # "对的" to our "你改好的答案是对的吗": answer that question now, with its photos.
                self.store.put(f'marks_confirmed:{asked["id"]}', True)
                for key in (f'delivery_confirmed:{asked["id"]}', f'delivery_pending:{asked["id"]}', f'delivery_retry:{asked["id"]}'):
                    self.store.run('DELETE FROM kv WHERE key=?', (key,))
                self.store.run("UPDATE questions SET status='COLLECTING', kind=NULL, targets=NULL, reason=NULL, answer=NULL, "
                               "plan=NULL, summary=NULL, check_note=NULL, answer_messages=NULL, sent_segments=0, sent_at=NULL, "
                               "send_started_at=NULL, ack_state='PENDING', ack_at=NULL, attempts=0, next_try_at=0, "
                               "last_error=NULL, updated_at=? WHERE id=?", (moment, asked['id']))
                self.store.event('INFO', f'{group}：{student} 确认改好的答案是对的，接着讲这道题', asked['id'], group)
                return asked['id']
        if row is None and not (kind == 'text' and bare_ack(text)):
            # Our answer asked for something missing and is still going out: what the student
            # sends now completes it. Stop the rest and answer the whole again (user, 11-21).
            sending = self.store.one("SELECT * FROM questions WHERE group_name=? AND student=? AND status='SENDING' "
                                     "ORDER BY id DESC LIMIT 1", (group, student))
            if sending and self.store.get(f'incomplete:{sending["id"]}'):
                if not self.store.get(f'interrupt:{sending["id"]}'):
                    self.store.put(f'interrupt:{sending["id"]}', dict(at=moment))
                    self.store.event('INFO', f'{group}：{student} 在讲解发送途中补发了内容（这道题之前判定材料不全），'
                                             '停下还没发的段，合在一起重新作答', sending['id'], group)
                return sending['id']
        if row is None:
            cur = self.store.run('INSERT INTO questions(group_name,student,status,created_at,updated_at) VALUES(?,?,?,?,?)',
                                 (group, student, 'COLLECTING', now_iso(), moment))
            self.store.event('INFO', f'{group}：{student} 发来新消息', cur.lastrowid, group)
            return cur.lastrowid
        if kind == 'text' and row['status'] != 'COLLECTING' and getattr(self.settings, 'local_intent_enabled', False):
            # Whether a few words after the question was taken in add anything is
            # the local model's call (pipeline._review_job); the answer waits for it.
            self.store.put(f'review:{row["id"]}', (self.store.get(f'review:{row["id"]}') or []) + [text or ''])
            return row['id']
        if kind == 'text' and bare_ack(text):
            # Without the local model: 嗯嗯 / 好的 after our 收到 adds nothing.
            return row['id']
        self._recollect(row, moment)
        return row['id']

    def _recollect(self, row, moment):
        group, student = row['group_name'], row['student']
        if row['status'] != 'COLLECTING':
            self.store.run("UPDATE questions SET status='COLLECTING', kind=NULL, targets=NULL, reason=NULL, answer=NULL, plan=NULL, "
                           "summary=NULL, check_note=NULL, search_result=NULL, intent_result=NULL, context_plan=NULL, "
                           "sent_segments=0, context_searched=0, attempts=0, "
                           "next_try_at=0, last_error=NULL WHERE id=?", (row['id'],))
            self.store.event('INFO', f'{group}：{student} 又补充了消息，并进同一道题重新作答', row['id'], group)
        self.store.run('UPDATE questions SET updated_at=? WHERE id=?', (moment, row['id']))

    ACK_WAITING = ('COLLECTING', 'READY', 'CLASSIFYING', 'NEEDS_CONTEXT', 'CLASSIFIED', 'ANSWERING', 'ANSWERED')

    def _waiting_ack(self, group):
        """Open questions here whose 收到 the program has not sent, and is not sending right now."""
        rows = self.store.all("SELECT id, student FROM questions WHERE group_name=? AND status IN (%s) "
                              "AND ack_state IN ('PENDING','DUE') ORDER BY id DESC" % ','.join('?' * len(self.ACK_WAITING)),
                              (group, *self.ACK_WAITING))
        out = []
        for r in rows:
            pending = self.store.get(f'delivery_pending:{r["id"]}')
            if not (isinstance(pending, dict) and pending.get('kind') == 'ack'):
                out.append(r)
        return out

    def _ack_copy(self, group, fingerprint):
        """A 收到 on our side that the program did not send: the question it is for still waits for the program's own."""
        ack = self.settings.ack_text or ''
        return any(fingerprint in (vision.text_key(self._prefixed(r, ack)), vision.text_key(ack))
                   for r in self._waiting_ack(group))

    def _teacher_acked(self, group, text, quote=None):
        """A teacher's own 收到 / 稍等: that student's question gets no 收到 from the program (11-19 #51).

        The student quoted, or named at the start; with neither, the only question
        here still waiting for its 收到. The answer still goes out, counted from now.
        """
        rows = self._waiting_ack(group)
        who = vision.norm_name(quote['sender']) if quote and quote.get('sender') else ''
        head = vision.norm_name((text or '')[:24])
        named = [r for r in rows if vision.norm_name(r['student'])
                 and (vision.norm_name(r['student']) == who or vision.norm_name(r['student']) in head)]
        names_someone = bool(who) or bool(re.match(r'\s*[@＠]', text or ''))
        target = named[0] if named else (rows[0] if len(rows) == 1 and not names_someone else None)
        if target is None:
            return None
        self.store.run("UPDATE questions SET ack_state='SENT', ack_at=? WHERE id=? AND ack_state IN ('PENDING','DUE')",
                       (time.time(), target['id']))
        self.store.event('INFO', f'{group}：老师已经给 {target["student"]} 回了“收到”，程序不再重复回，讲解照常',
                         target['id'], group)
        return target['id']

    # Not delivered yet: a teacher's own reply takes these over (the program does not send).
    HUMAN_TAKES_OVER = ('COLLECTING', 'READY', 'CLASSIFYING', 'NEEDS_CONTEXT', 'CLASSIFIED',
                        'ANSWERING', 'ANSWERED', 'SKIPPED', 'FAILED')

    def _human_reply(self, group, text, quote=None, ack_only=None):
        """A reply typed by a teacher (this account by hand, or a staff account): which question it answers.

        The question of the quoted message; else the student named in the reply
        (at the start first): that student's latest question of the last 24 h;
        else, within 30 minutes, the question this teacher was just answering.
        An undelivered question becomes HUMAN with the reply as its answer, so the
        program does not send, and later turns and the archive see what was said.
        A question partly sent keeps going (noted for the teacher); a delivered one
        gets the reply appended as a teacher's addition. Only matched by student
        name before; skipped and failed questions were never recognised, and the
        reply text was not kept.
        """
        since = (datetime.now().astimezone() - timedelta(hours=24)).isoformat(timespec='seconds')
        rows = self.store.all("SELECT id, student, status, answer, answer_messages, sent_segments, summary FROM questions "
                              "WHERE group_name=? AND created_at>=? ORDER BY id DESC", (group, since))
        target = None

        def pick(candidates):
            # Newest undelivered first; else a delivered one gets the reply as an addition.
            # "Not a question" (a thank-you) is never the one a teacher answers.
            open_ = [r for r in candidates if r['status'] in self.HUMAN_TAKES_OVER + ('SENDING',)]
            done = [r for r in candidates if r['status'] in ('HUMAN', 'SENT')]
            return (open_ or done or [None])[0]

        rest = re.sub(r'^\s*(?:[@＠]\S+\s*)+', '', text or '').strip()
        if ack_only is True or len(vision.text_key(rest)) <= 2 or (
                ack_only is None and re.fullmatch(r'(?:收到|好的?|稍等(?:一下)?|马上|在的?|嗯+|ok|OK|好)(?:了|哈|啊|呀|哦|喔)*[!！。.~～]*', rest)):
            # An acknowledgement only (the local model's call; the word list without it):
            # the program still answers, but does not send a second 收到.
            self._teacher_acked(group, text, quote)
            return None
        if quote and quote.get('sender'):
            who = vision.norm_name(quote['sender'])
            said = vision.text_key(quote.get('text') or '')[:24]
            for m in self.store.all("SELECT question_id, text FROM messages WHERE group_name=? AND role='student' "
                                    "AND question_id IS NOT NULL ORDER BY id DESC LIMIT 200", (group,)):
                if said and said in vision.text_key(m['text'] or ''):
                    target = next((r for r in rows if r['id'] == m['question_id']), None)
                    break
            if target is None:
                target = pick([r for r in rows if vision.norm_name(r['student']) == who])
        if target is None:
            head, key = vision.norm_name((text or '')[:24]), vision.norm_name(text or '')
            named = [r for r in rows if vision.norm_name(r['student']) and vision.norm_name(r['student']) in head]
            named = named or [r for r in rows if vision.norm_name(r['student']) and vision.norm_name(r['student']) in key]
            target = pick(named)      # rows are newest first
        last = self.__dict__.setdefault('_human_last', {}).get(group)
        if target is None and last and time.time() - last[1] < 1800:
            target = next((r for r in rows if r['id'] == last[0]), None)
        if target is None:
            return None
        self._human_last[group] = (target['id'], time.time())
        status = target['status']
        if status == 'SENDING':
            self.store.event('ERROR', f'{group}：{target["student"]} 这道题正在发送，老师又人工回复了；'
                                     '剩下的段是否还要发，请在工作台决定', target['id'], group)
            return target['id']
        if status == 'HUMAN' or status == 'SENT':
            answer = (target['answer'] or '').rstrip()
            addition = text if status == 'HUMAN' else f'【老师补充】{text}'
            self.store.run('UPDATE questions SET answer=? WHERE id=?', (f'{answer}\n\n{addition}'.strip(), target['id']))
            return target['id']
        if status not in self.HUMAN_TAKES_OVER:
            return None
        sent = int(target['sent_segments'] or 0)
        delivered = ''
        if sent and target['answer_messages']:
            try:
                delivered = '\n\n'.join(json.loads(target['answer_messages'])[:sent])
            except ValueError:
                delivered = ''
        answer = f'{delivered}\n\n【老师人工回复】\n{text}' if delivered else text
        self.store.run("UPDATE questions SET status='HUMAN', answer=?, summary=? WHERE id=?",
                       (answer, '（老师人工回复）', target['id']))
        self.store.event('INFO', f'{group}：{target["student"]} 的问题老师已人工回复，程序不再发送，回复内容已记录',
                         target['id'], group)
        return target['id']
