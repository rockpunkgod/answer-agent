"""Reading WeCom: open a group, find where we left off, record new messages, gather them into questions."""
import json
import logging
import re
import threading
import time
from contextlib import closing
from itertools import chain
from datetime import datetime, timedelta

from . import vision
from .brain import OBJECTIVE, ModelError
from .common import OPEN, NavigationError, _plain, _row, in_duty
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

    def capture(self):
        frame = self.window.capture()
        layout = vision.detect_layout(frame.image)
        return frame, layout

    def title_matches(self, title, name):
        a, b = vision.norm_name(title), vision.norm_name(name)
        if not a or not b:
            return False
        # OCR normalization discards emoji and punctuation. It cannot distinguish
        # two configured titles with the same normalized name on its own.
        if any(g != name and vision.norm_name(g) == b for g in self.settings.groups):
            return title.strip() == name.strip()
        # Prefixes locate sidebar candidates; an extra or different word in the
        # opened title can identify a different, unconfigured conversation.
        return a == b

    def open_group(self, name):
        frame, layout = self.capture()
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
        raise NavigationError(f'GROUP_NOT_FOUND:{name}')

    def _list_matches(self, frame, layout, name):
        """Sidebar or search-result rows that can be this group, longest match first.

        Long names are cut ("27S💡English【答疑2…") and emoji split one name
        into several OCR boxes, so boxes on one row are joined and a row
        matches when it is a prefix of the group name.
        """
        target = vision.norm_name(name)
        merged = []
        for text, point, origin in sorted(vision.name_entries(frame.image, layout), key=lambda e: (e[2][1] // 10, e[2][0])):
            if merged and abs(origin[1] - merged[-1][2][1]) <= 6 and origin[0] - merged[-1][3] < 60:
                merged[-1] = (merged[-1][0] + text, merged[-1][1], merged[-1][2], origin[0] + 40)
            else:
                merged.append((text, point, origin, origin[0] + 40))
        options = []
        for text, point, origin, _ in merged:
            key = vision.norm_name(text.replace('...', '').replace('…', ''))
            if len(key) >= 2 and target.startswith(key):
                options.append((-len(key), point))
        return [point for _, point in sorted(options)]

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
        return a == b or (min(len(a), len(b)) >= 6 and vision.similar(a, b) >= need)

    def read_view(self, group, frame, layout, visible=None, signature=None):
        """New messages since the last visit, scrolling back if needed."""
        saved = self.store.get(f'read_boundary:{group}') or {}
        previous_cursor = saved.get('version', 1) < 2
        if visible is None:
            visible = [m for m in self._chat_messages(frame.image, layout, previous_cursor=previous_cursor) if not m.cut]
        latest_view = visible   # _join builds a separate sequence for searching history.
        record = self.store.one('SELECT initialized,error_count FROM groups WHERE name=?', (group,))
        tail = self.store.all("SELECT id,side,kind,sender,fingerprint,text,seen_at FROM messages "
                              "WHERE group_name=? AND role NOT IN ('context','record') ORDER BY id DESC LIMIT ?",
                              (group, 600))
        from .records import collapse_cards
        tail = collapse_cards(tail)       # cards stored split by older builds match the 'record' message
        # Only use a saved viewport when no later ingestion has advanced the database.
        # After an interrupted read the committed rows are the durable boundary.
        screen_tail = saved.get('tail') if saved.get('last_id') == (tail[0]['id'] if tail else 0) else None
        if screen_tail and signature and saved.get('signature') == signature:
            return [], False
        if not screen_tail and not any(row['side'] != 'center' for row in tail):
            # Nothing recorded yet (e.g. one long reply filled the view): keep the
            # first-read rule so old student messages are not mistaken for new ones.
            return visible, True

        def locate(messages):
            if screen_tail:
                boundary = self._anchor(messages, screen_tail, allow_single=False, contextual_only=True)
                if boundary is not None:
                    return boundary
                # After a resync, the on-screen boundary can be newer than the
                # last inserted row. Matching that older row would replay history.
                if saved.get('resynced'):
                    return None
            return self._anchor(messages, tail)

        anchor = locate(visible)
        if not record['initialized'] and anchor is None:
            return visible, True
        if anchor is None and tail and self._boundary_is_stale(tail):
            # The last recorded message is hours old (off duty, the group switched
            # off): paging back to it took minutes per group, often failed, and on
            # success would have taken a whole day of chat in as new questions.
            # Resync on this screen: only students after the last teacher reply.
            self.store.event('INFO', f'{group}：上次读到的位置已超过 {self.settings.resync_after_hours:g} 小时，'
                                     '不往回翻，按当前画面重新同步（只处理最后一次老师回复之后的学生消息）', group=group)
            return visible, True
        pages = 0
        failures = int(record.get('error_count') or 0)
        page_limit = (15, 30, self.settings.history_recovery_pages)[min(failures, 2)]
        if anchor is None:
            with closing(self._older_pages(group, frame, layout, page_limit)) as history:
                for pages, frame, layout in history:
                    self.store.activity('window', f'{group}：查找已读位置，第 {pages}/{page_limit} 屏', group)
                    older = [m for m in self._chat_messages(frame.image, layout, previous_cursor=previous_cursor) if not m.cut]
                    visible = self._join(older, visible)
                    anchor = locate(visible)
                    if anchor is not None:
                        break
        if anchor is not None and tail and self._impossible_date(visible, anchor, tail):
            # Matched far back in history: 74 screens up, 2群's boundary landed on
            # 11月10日 while the last record was from the 18th, and eight-day-old
            # messages went in as new questions. The real boundary was passed
            # unrecognised, so paging further cannot help: resync on the screen.
            self.store.event('WARN', f'{group}：往回翻找到的“已读位置”之后出现了更早日期的消息，判为错配，'
                                     '改按当前画面重新同步（只处理最后一次老师回复之后的学生消息）', group=group)
            return latest_view, True
        if anchor is None:
            stored = [r for r in reversed(tail) if r['side'] != 'center'][-3:]
            shown = [m for m in visible if m.side != 'center']
            log.warning('anchor not found after %d pages; stored tail %s; view top %s; view bottom %s', pages,
                        [(r['side'], r['kind']) for r in stored],
                        [(m.side, m.kind) for m in shown[:2]], [(m.side, m.kind) for m in shown[-3:]])
            # An initialized group already has a durable read boundary. Falling
            # back to first-read here re-enqueued whole old conversations.
            # Raise before ingest/_last_view so the normal group retry can read
            # the same pixels again and continue looking farther back.
            if int(record.get('error_count') or 0) >= 2:
                # Searched at growing depth twice already. A recalled message or a
                # duplicated record can make the boundary unfindable; staying
                # deaf forever is worse than the first-read rule, which only
                # takes student messages after the last teacher reply.
                self.store.event('WARN', f'{group}：连续多次没找到已读位置（最后一次查了 {pages} 页），'
                                         '改按首次读取规则继续：只处理最后一次老师回复之后的学生消息', group=group)
                return latest_view, True
            raise NavigationError(f'正在重新定位已读消息（已查找 {pages} 页），保留原读取位置并自动重试')
        if pages:
            self.store.event('INFO', f'{group}：向前回查 {pages} 屏找回已读位置，其后有 {len(visible)-anchor-1} 条记录',
                             group=group)
        return visible[anchor + 1:], False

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
        def pixels(frame, layout):
            return frame.image.crop(layout.chat).convert('L').resize((128, 128)).tobytes()

        previous = pixels(frame, layout)
        steps = 0
        same_group = True
        try:
            for step in range(1, limit + 1):
                self.heartbeat()
                x0, y0, x1, y1 = layout.chat
                self.window.scroll(frame, ((x0+x1)//2, (y0+y1)//2), 5)
                steps = step
                for wait in (0, 0.8, 1.5):
                    time.sleep(wait)
                    frame, layout = self.capture()
                    current = pixels(frame, layout)
                    if current != previous:
                        break
                else:
                    return
                same_group = self.title_matches(vision.read_title(frame.image, layout), group)
                if not same_group:
                    raise NavigationError('GROUP_CHANGED_WHILE_READING')
                previous = current
                yield step, frame, layout
        finally:
            if steps and same_group:
                x0, y0, x1, y1 = layout.chat
                self.window.scroll(frame, ((x0+x1)//2, (y0+y1)//2), -max(60, steps*5+10))

    def _join(self, older, newer):
        """Concatenate two overlapping pages, keeping repeated content (re-sent photos)."""
        for k in range(min(len(older), len(newer)), 0, -1):
            if all(self._same(older[len(older) - k + t], _row(newer[t])) for t in range(k)):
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
        last_content = next(i for i in range(len(history) - 1, -1, -1) if history[i]['side'] != 'center')
        last_clock = recorded.get(last_content)

        def search(stored):
            candidates = []
            for end, (index, message) in enumerate(current):
                if not self._same(message, stored[-1]):
                    continue
                clock = clocks.get(index)
                if last_clock and clock and clock != last_clock:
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
            return None
        # More surrounding context wins. On identical repeated sequences keep
        # the first occurrence: a genuine resend after it remains unread.
        best = max(candidates)
        anchor = best[-1]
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

    def fill_context(self, group, row):
        """Scroll back for the student's earlier photos and words, attach them, answer.

        If nothing turns up the question is answered anyway; the answer spec
        then has DeepSeek ask the student to send the question again.
        """
        self.store.activity('window', f'{group}：往前翻聊天记录，为 {row["student"]} 找题面', group, row['id'])
        frame, layout = self.open_group(group)
        student = row['student']
        x0, y0, x1, y1 = layout.chat
        point = ((x0 + x1) // 2, (y0 + y1) // 2)
        since = (datetime.now().astimezone() - timedelta(hours=24)).isoformat(timespec='seconds')
        known = self.store.all("SELECT m.kind, m.side, m.fingerprint FROM messages m JOIN questions q ON q.id=m.question_id "
                               "WHERE q.group_name=? AND q.student=? AND q.created_at>=?", (group, student, since))
        found = []
        pages_after_photo = None
        try:
            for _ in range(15):
                self.window.scroll(frame, point, 5)
                frame, layout = self.capture()
                for message in self._chat_messages(frame.image, layout):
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
        finally:
            self.window.scroll(frame, point, -200)
        images = 0
        for message in found:
            text, path = message.text, None
            if message.kind == 'image':
                images += 1
                text, path = read_picture(message.thumb, self.settings.wecom_cache_root, self.settings.image_lookback_hours)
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

    def _to_latest(self, frame, layout, rounds=25):
        """Scroll the chat down until the picture stops changing: the newest message.

        One fixed scroll was not enough after paging far back: WeCom loads
        history lazily, so the same notches down did not return to the end,
        and 2群 kept reading yesterday's page as if it were the latest
        (its boundary rebuilt at "昨天 0:34" and drifted on every read).
        """
        x0, y0, x1, y1 = layout.chat
        point = ((x0 + x1) // 2, (y0 + y1) // 2)
        before = vision.chat_signature(frame.image, layout)
        for _ in range(rounds):
            self.window.scroll(frame, point, -60)
            time.sleep(0.35)
            frame, layout = self.capture()
            after = vision.chat_signature(frame.image, layout)
            if after == before:
                break
            before = after
        return frame, layout

    def visit(self, group):
        frame, layout = self.open_group(group)
        if not self.title_matches(vision.read_title(frame.image, layout), group):
            raise NavigationError('GROUP_CHANGED_WHILE_READING')
        # Always read from the newest message. WeCom may reopen a chat where it
        # was left, or at the first unread; the boundary search only pages up.
        frame, layout = self._to_latest(frame, layout)
        # Unchanged chat pixels mean nothing new: skip the OCR pass.
        signature = vision.chat_signature(frame.image, layout)
        group_state = self.store.one('SELECT initialized FROM groups WHERE name=?', (group,))
        if self._last_view.get(group) != signature or not (group_state and group_state['initialized']):
            saved = self.store.get(f'read_boundary:{group}') or {}
            visible = [m for m in self._chat_messages(frame.image, layout, previous_cursor=saved.get('version', 1) < 2)
                       if not m.cut]
            observed_at = now_iso()
            new, first = self.read_view(group, frame, layout, visible, signature)
            replay_only = self.ingest(group, new, first)
            accepted = new if first else visible
            last = next((m for m in reversed(accepted) if m.side != 'center'), None)
            refresh_preview = saved.get('signature') == signature and 'preview' not in saved
            if last and (new or first or refresh_preview):
                latest = self.store.one("SELECT MAX(id) AS id FROM messages WHERE group_name=? AND role NOT IN ('context','record')", (group,))
                latest_id = latest['id'] or 0
                preview = (last.text or '')[:40]
                if new or first:
                    tail = [dict(_row(m), text=m.text if m.side == 'center' else '', seen_at=observed_at)
                            for m in reversed(accepted[-32:])]
                    self.store.put(f'read_boundary:{group}', dict(version=2, last_id=latest_id, tail=tail,
                                                                  signature=signature, resynced=replay_only, preview=preview))
                elif saved.get('last_id') == latest_id:
                    # An unchanged screen can supply the excerpt missing on older cursors.
                    previous = next((r for r in saved.get('tail', []) if r['side'] != 'center'), None)
                    if previous and all(previous.get(k) == v for k, v in _row(last).items()):
                        self.store.put(f'read_boundary:{group}', dict(saved, preview=preview))
            if not group_state['initialized'] and not first:
                self.store.run('UPDATE groups SET initialized=1 WHERE name=?', (group,))
            self._last_view[group] = signature
        self.fetch_originals(group)
        self.open_records(group)     # forwarded chat records: open and read them in full (records.py)

    def fetch_originals(self, group):
        """Recover a pending original from cache or open its bubble in recent history."""
        from PIL import Image
        from .images import find_original, photo_text, _load
        since = (datetime.now().astimezone() - timedelta(hours=2)).isoformat(timespec='seconds')
        rows = self.store.all(
            "SELECT m.id,m.fingerprint,m.kind,m.side,m.sender,COALESCE(CAST(k.value AS INTEGER),0) AS tries "
            "FROM messages m JOIN questions q ON q.id=m.question_id LEFT JOIN kv k ON k.key='original_tries:'||m.id "
            "WHERE m.group_name=? AND m.kind='image' AND m.role IN ('student','context') AND m.image_path IS NULL "
            "AND m.seen_at>=? AND q.status IN ('COLLECTING','READY') AND COALESCE(CAST(k.value AS INTEGER),0)<2 "
            "ORDER BY m.id LIMIT 4", (group, since))
        pending = {}

        def save(row_id, path):
            self.store.run('UPDATE messages SET image_path=?,text=? WHERE id=? AND image_path IS NULL',
                           (path, photo_text(_load(path)), row_id))
            self.store.event('INFO', f'{group}：已找回原图并重新识别', group=group)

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
                        raise NavigationError('GROUP_CHANGED_WHILE_READING')
                    if path:
                        save(mid, path)
                    else:
                        self.store.event('WARN', f'{group}：打开照片后仍没找到原图（第 {row["tries"]+1} 次）', group=group)
                    self.store.put(f'original_tries:{mid}', row['tries'] + 1)
                    del pending[mid]
                    if pending:
                        shown = self._chat_messages(frame.image, layout)
                if not pending:
                    break
        for mid, (row, _) in pending.items():
            self.store.put(f'original_tries:{mid}', row['tries'] + 1)
            self.store.event('WARN', f'{group}：最近聊天记录中未定位到照片（第 {row["tries"]+1} 次）', group=group)

    def _download_photo(self, frame, message, thumb):
        from .images import find_original
        from .wecom import close_window, preview_windows
        already = set(preview_windows())
        x0, y0, x1, y1 = message.box
        try:
            self.window.click(frame, ((x0+x1)//2,(y0+y1)//2), double=True)
            for _ in range(8):
                time.sleep(0.8)
                path = find_original(thumb, self.settings.wecom_cache_root, self.settings.image_lookback_hours)
                if path:
                    return path
        finally:
            for handle in preview_windows():
                if handle not in already:
                    close_window(handle)
            time.sleep(0.5)

    def our_bodies(self, group):
        rows = self.store.all("SELECT student, answer FROM questions WHERE group_name=? ORDER BY id DESC LIMIT 30", (group,))
        bodies = [vision.text_key(r['answer']) for r in rows if r['answer']]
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

    def ingest(self, group, new, first):
        bodies = self.our_bodies(group)
        # On the first visit only messages after the last staff/self reply are open.
        last_reply = -1
        replay_only = False
        if first:
            for index, message in enumerate(new):
                if message.side == 'right' or (message.side == 'left' and self.is_staff(message.sender)):
                    last_reply = index
            history = self.store.all("SELECT side,kind,sender,fingerprint,text,seen_at FROM messages WHERE group_name=? "
                                     "AND role NOT IN ('context','record') ORDER BY id DESC LIMIT 600", (group,))
            if history:
                # On a reread the old prefix is context, not a second copy of the
                # conversation. An exact dated bubble or ordered neighbours identify
                # an old boundary even when the latest saved bubble was recalled.
                ends = [i for i, row in enumerate(history) if row['side'] != 'center'][:12]
                for end in ends:
                    anchor = self._anchor(new, history[end:], allow_single=False, contextual_only=True)
                    if anchor is not None:
                        # A known boundary restores normal chronology. A teacher
                        # replying further down must not hide an intervening question.
                        last_reply = anchor
                        break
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
            elif message.side == 'center':
                role = 'system'
            elif not sender or self.is_staff(sender):
                role = 'staff'
            else:
                role = 'old' if index <= last_reply else 'student'
            image_path = None
            text = message.text
            question_id = None
            if role == 'student' and message.kind == 'image':
                text, image_path = read_picture(message.thumb, self.settings.wecom_cache_root,
                                                self.settings.image_lookback_hours)
            quote = message.extra.get('quote')
            with self.store.tx() as db:
                if role == 'student':
                    question_id = self._attach(group, sender, message.kind, text)
                elif role in ('human', 'staff') and message.kind == 'text':
                    self._human_reply(group, message.text)
                cursor = db.execute('INSERT INTO messages(group_name,side,sender,kind,fingerprint,text,image_path,role,question_id,seen_at,quote) '
                                    'VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                                    (group, message.side, sender, message.kind, message.fingerprint, text, image_path, role,
                                     question_id, now_iso(),
                                     json.dumps(dict(sender=quote['sender'], text=quote['text']), ensure_ascii=False) if quote else None))
            if message.kind == 'image' and message.thumb is not None and role == 'student':
                try:
                    message.thumb.save(self.settings.thumbs_dir / f'{cursor.lastrowid}.png')
                except OSError:
                    pass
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
        if row is None:
            cur = self.store.run('INSERT INTO questions(group_name,student,status,created_at,updated_at) VALUES(?,?,?,?,?)',
                                 (group, student, 'COLLECTING', now_iso(), moment))
            self.store.event('INFO', f'{group}：{student} 发来新消息', cur.lastrowid, group)
            return cur.lastrowid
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

    def _human_reply(self, group, text):
        key = vision.norm_name(text)
        for row in self.store.all("SELECT id, student FROM questions WHERE group_name=? AND status IN "
                                  "('COLLECTING','READY','CLASSIFIED')", (group,)):
            if vision.norm_name(row['student']) and vision.norm_name(row['student']) in key:
                self.store.run("UPDATE questions SET status='HUMAN' WHERE id=?", (row['id'],))
                self.store.event('INFO', f'{group}：{row["student"]} 的问题已有老师回复，跳过', row['id'], group)
