"""Sending: one 收到 or paragraph per turn, read-back receipts, recovery after an interruption."""
from contextlib import closing
from dataclasses import replace
from difflib import SequenceMatcher
from itertools import chain
import json
import logging
import threading
import time
import unicodedata
from datetime import datetime, timedelta

from . import vision
from .cursor import SendLedger, Viewport
from .brain import OBJECTIVE, ModelError
from .common import OPEN, NavigationError, _plain, _row, in_duty
from .images import read_picture
from .segments import answer_messages, freeze_messages
from .store import now_iso
from .wecom import WeComUnavailable

log = logging.getLogger('autopilot')


class Withdrawn(Exception):
    """The question was skipped (or taken over) while its text was being typed."""


STATUS_WORDS = {'SKIPPED': '跳过', 'IGNORED': '判为非问题', 'HUMAN': '标为人工已答', 'GONE': '删除', 'SENT': '标为已发'}


def _draft_key(text):
    """Soft line breaks and typography may differ between the editor and OCR."""
    table = str.maketrans({'“':'"', '”':'"', '‘':"'", '’':"'"})
    return ''.join(unicodedata.normalize('NFKC', text).translate(table).split())


def _one_stroke(text, index, observed):
    return (observed in ('—', '―') and text[index:index+1] == '一' and 0 < index < len(text)-1
            and '一' <= text[index-1] <= '鿿' and '一' <= text[index+1] <= '鿿')


def draft_match(body, visible, *, scrolled=False):
    """Match all of the visible evidence. Short ACKs and answer tokens need exact text."""
    target, seen = _draft_key(body), _draft_key(visible)
    if not seen or not target:
        return '', 0
    if target == seen:
        return 'full', 100
    tolerance = min(3, len(seen) // 65)
    tail = (scrolled and len(seen) >= 24 and len(set(seen)) >= 12
            and target.endswith(seen[-14:]) and target.count(seen[-24:]) == 1)
    offsets = [0]
    if tail:
        offsets.extend(i for i in range(len(target)-len(seen)-tolerance, len(target)-len(seen)+tolerance+1)
                       if i > 0 and target[i:i+12] == seen[:12])
    best = 0
    for i in offsets:
        sample = target[i:]
        if abs(len(sample) - len(seen)) > tolerance:
            continue
        matcher = SequenceMatcher(None, sample, seen, autojunk=False)
        similarity = round(100 * matcher.ratio())
        best = max(best, min(99, similarity))
        changes = []
        slashes = 0
        for tag, a, b, c, d in matcher.get_opcodes():
            if tag == 'equal':
                continue
            if b == a + 1 and _one_stroke(sample, a, seen[c:d]):
                slashes += 1  # observed in #142: 最后一句 -> 最后—句
            else:
                changes.append((sample[a:b], seen[c:d]))
        cost = slashes + sum(max(len(old), len(new)) for old, new in changes)
        # Never absorb a different option letter, English answer, number, or
        # polarity as OCR noise. A checked Chinese character may be missed by OCR.
        critical = any(ch.isascii() and not ch.isspace() or ch.isdigit() or ch in '不没无非未是否对错仅只≠'
                       for old, new in changes for ch in old + new)
        if cost <= tolerance and not critical and all(not (old and new) for old, new in changes):
            return ('suffix' if i else 'full'), similarity
    return '', best


def _draft_span(body, text):
    """Uniquely locate an entire visible editor page, keeping every visible answer token."""
    target, seen = _draft_key(body), _draft_key(text)
    if len(seen) < 14 or len(set(seen)) < 8:
        return None
    positions = []
    start = 0
    while (i := target.find(seen[:8], start)) >= 0:
        start = i + 1
        tolerance = min(3, len(seen) // 65)
        for end in range(i + len(seen) - tolerance, min(len(target), i + len(seen) + tolerance) + 1):
            if target[i:end].endswith(seen[-6:]) and draft_match(target[i:end], seen)[0] == 'full':
                positions.append((i, end))
    return positions[0] if len(positions) == 1 else None


def _exact_span(target, visible):
    seen = _draft_key(visible)
    if not seen or not any(ch.isalnum() for ch in seen):
        return None
    start = target.find(seen)
    if start < 0 or target.find(seen, start + 1) >= 0:
        return None
    return start, start + len(seen)


def _editor_span(target, frame, layout, state):
    """Read the same editor row boxes at other resolutions; only a unique, exact printed span can count."""
    seen = _draft_key(state.text)
    exact = _exact_span(target, seen)
    if exact or not seen or not state.rows:
        return exact
    from PIL import Image
    x, y, right, bottom = layout.composer
    crops = []
    for box, _, score in state.rows:
        if score >= .3:
            crops.append(frame.image.crop((max(x, x+box[0]-5), max(y, y+box[1]-4),
                                          min(right, x+box[2]+7), min(bottom, y+box[3]+5))))
    consistent = set()
    for scale, gray in ((1.5, False), (2, False), (1.5, True), (2, True)):
        chunks = []
        for crop in crops:
            pixels = crop.convert('L') if gray else crop
            resized = pixels.resize((round(crop.width*scale), round(crop.height*scale)),
                                    Image.Resampling.BICUBIC if gray else Image.Resampling.LANCZOS)
            chunks.append(vision._join_rows(vision.ocr(resized, upright=True)))
        reread = _draft_key(''.join(chunks))
        span = _exact_span(target, reread)
        if not span or len(seen) != len(reread):
            continue
        changed = [(i, a, b) for i, (a, b) in enumerate(zip(seen, reread)) if a != b]
        if changed and all(_one_stroke(reread, i, a) for i, a, _ in changed):
            return span
        # Other isolated Han glyph ambiguities need two different renderings to
        # agree verbatim. An English token, digit, answer letter or polarity
        # change in the initial observation conflicts with the candidate.
        protected = '零〇一二两三四五六七八九十百千万不没无非未是否对错正误仅只'
        if (len(seen) >= 24 and 0 < len(changed) <= 2 and all(
                '一' <= c <= '鿿' and c not in protected for _, a, b in changed for c in (a, b))):
            if span in consistent:
                return span
            consistent.add(span)
    return None


def _short_tail(body, state):
    if not state.at_top or not state.send or not 0 < len(_draft_key(state.text)) < 24:
        return None
    target = _draft_key(body)
    span = _exact_span(target, state.text)
    return span if span and span[0] > 0 and span[1] == len(target) else None


class DeliveryMixin:
    def send_due(self, group, frame=None, layout=None, *, job=None):
        """One ACK or paragraph per turn; persisted facts survive a restart."""
        from .delivery_queue import jobs, yielded, pending_key, confirmed_key
        if self.stop.is_set() or self.paused():
            return
        # Planning/collection may have changed while other groups were read.
        fresh = jobs(self.store, self.settings, {group}).get(group)
        if not fresh or (job and (fresh['row']['id'] != job['row']['id'] or fresh['kind'] != job['kind'])):
            return
        row = fresh['row']
        key = pending_key(row['id'])
        pending = self.store.get(key)
        kind = fresh['kind']
        done = row['sent_segments'] or 0
        parts = answer_messages(row, self.settings.max_message_chars) if kind == 'answer' else []
        freeze = kind == 'answer' and row['status'] == 'ANSWERED' and done == 0 and not pending and not row.get('answer_messages')
        if freeze:
            parts = freeze_messages([(False, part) for part in parts], self._prefixed(row, ''), self.settings.max_message_chars)
        if pending and (pending.get('kind') != kind or pending.get('index') != done):
            raise NavigationError('发送记录与当前游标不一致，保留记录待核对')
        if kind == 'answer' and not pending and row['status'] == 'SENDING' and self.store.get(f'interrupt:{row["id"]}'):
            # Between two paragraphs, nothing in flight: the student filled in what was missing.
            self._interrupt(row, parts, done)
            yielded(self.store, group)
            return
        if kind == 'answer' and done >= len(parts):
            if pending:
                raise NavigationError('待回读段超出当前段数，保留原发送记录')
            self._mark_sent(row)
            yielded(self.store, group)
            return
        if pending:
            text = pending['text']
        elif kind == 'answer' and (freeze or row.get('answer_messages')):
            text = parts[done]
        else:
            text = self._prefixed(row, self.settings.ack_text) if kind == 'ack' else (
                self._prefixed(row, parts[done]) if done == 0 else parts[done])
            text = text[:self.settings.max_message_chars]
        found = False
        if pending and pending.get('phase') != 'prepared':
            found = self._recover_delivery(group, text, pending.get('before'))
            if found is not True:
                # Unattended: settle it here (found in the chat, sent again, or for
                # a 收到 given up) instead of waiting for a person (11-19 #47).
                found = self._settle_unknown(row, group, kind, text, pending, found)
                if found is None:
                    return
        elif not pending and kind == 'answer' and row['status'] == 'SENDING' and self.store.get(confirmed_key(row['id'])) != done:
            # One-time recovery for an in-flight paragraph from an older build.
            prior = self.store.one("SELECT MAX(id) AS id FROM messages WHERE question_id=? AND group_name=? AND role='student'",
                                   (row['id'], group))
            tail = self.store.all("SELECT side,kind,sender,fingerprint FROM messages WHERE group_name=? AND id<=? "
                                  "AND side IN ('left','right') AND role NOT IN ('context','record','recalled') ORDER BY id DESC LIMIT 4",
                                  (group, prior['id']))
            repeated = any(vision.text_key(text) == vision.text_key(p) for p in parts[:done])
            found = not repeated and self._recover_delivery(group, text, dict(version=2, tail=tail[::-1]))
            if not found:
                found = self._find_sent(group, text)
            if found is None:
                started_at = self._started_at(row)
                if time.time() - started_at < self.DECIDE_SECONDS:
                    raise NavigationError('旧版发送结果待恢复：未找到完整回执，保留当前段，暂不重发')
                self.store.event('WARN', f'{group}：#{row["id"]} 第 {done + 1} 段 {round(self.DECIDE_SECONDS / 60)} 分钟仍无法确认，'
                                         '按未发出补发', row['id'], group)
                found = False
        if not found:
            started = time.monotonic()
            before = self._delivery_receipts(group, text)
            tail = before.get('tail') or []
            if (kind == 'ack' and tail and tail[-1]['side'] == 'right' and tail[-1]['kind'] == 'text'
                    and tail[-1].get('fingerprint') == vision.text_key(text)):
                # The newest bubble is already this 收到 (a teacher typed it by hand
                # just before): sending ours too made two (11-19 #51).
                with self.store.tx() as db:
                    db.execute("UPDATE questions SET ack_state='SENT', ack_at=? WHERE id=?", (time.time(), row['id']))
                    db.execute('DELETE FROM kv WHERE key IN (?,?)', (key, f'delivery_retry:{row["id"]}'))
                self.store.event('INFO', f'{group}：群里最新一条已经是给 {row["student"]} 的“收到”，不再重复发，讲解照常',
                                 row['id'], group)
                yielded(self.store, group)
                return
            bounded = time.monotonic()
            posted = bool(pending and pending.get('phase') == 'prepared' and pending.get('composer_posted'))
            intent = dict(kind=kind, index=done, text=text, before=before, phase='prepared',
                          composer_posted=posted, at=time.time())
            with self.store.tx():
                if kind == 'answer':
                    updated = self.store.run(
                        "UPDATE questions SET status='SENDING', send_started_at=COALESCE(send_started_at, ?), "
                        "answer_messages=COALESCE(?, answer_messages) WHERE id=? AND status=? AND updated_at=?",
                        (now_iso(), json.dumps(parts, ensure_ascii=False) if freeze else None,
                         row['id'], row['status'], row['updated_at']))
                    if not updated.rowcount:
                        return
                self.store.put(key, intent)

            def submitting():
                # Skipped in the workbench while this paragraph was being typed: do not
                # click 发送 (11-22 #109 was skipped at 20:07:29, its paragraph went out at 20:07:41).
                now = self.store.one('SELECT status FROM questions WHERE id=?', (row['id'],))
                status = now['status'] if now else 'GONE'
                if status in ('SKIPPED', 'IGNORED', 'HUMAN', 'GONE') or (kind == 'answer' and status != 'SENDING'):
                    raise Withdrawn(status)
                intent['phase'] = 'submitting'
                self.store.put(key, intent)
            def typed():
                intent['composer_posted'] = True
                self.store.put(key, intent)
            # On failure leave the intent intact and let normal group backoff
            # retry after readback, including an uncertain ACK click.
            try:
                self.send_text(group, text, submitting, before, posted=posted, typed=typed)
                submitted = time.monotonic()
                confirmed = self._recover_delivery(group, text, before)
                if confirmed is None:
                    confirmed = self._find_sent(group, text) or None
                # Where the time between paragraphs goes (11-19: 37-42 s apart with a 10 s interval).
                log.info('send #%s %s %d (%d chars): boundary %.1fs, typing and send %.1fs, readback %.1fs -> %s',
                         row['id'], kind, done, len(text), bounded - started, submitted - bounded,
                         time.monotonic() - submitted, confirmed)
                if confirmed is not True:
                    raise NavigationError('已提交，等待目标群新气泡回读')
            except Withdrawn as withdrawn:
                self.store.run('DELETE FROM kv WHERE key=?', (key,))
                self.store.event('INFO', f'{group}：#{row["id"]} 已{STATUS_WORDS.get(str(withdrawn), "改了状态")}，'
                                         f'{"“收到”" if kind == "ack" else f"第 {done + 1} 段"}已停止提交',
                                 row['id'], group)
                yielded(self.store, group)
                return
            except (ValueError, OSError) as error:
                if kind != 'ack' or intent['phase'] == 'submitting':
                    raise
                # Preserve the existing courtesy-ACK rule: a known input/send
                # failure does not prevent the explanation from proceeding.
                # Navigation/window failures still propagate with the intent.
                with self.store.tx() as db:
                    db.execute("UPDATE questions SET ack_state='FAILED' WHERE id=?", (row['id'],))
                    db.execute('DELETE FROM kv WHERE key=?', (key,))
                self.store.event('WARN', f'给 {row["student"]} 回“收到”失败：{error}', row['id'], group)
                yielded(self.store, group)
                return
        with self.store.tx() as db:
            if kind == 'answer' and not db.execute(
                    "SELECT 1 FROM questions WHERE id=? AND updated_at=? AND status IN ('ANSWERED','SENDING')",
                    (row['id'], row['updated_at'])).fetchone():
                # The old bubble was confirmed after the operator replaced or stopped its answer.
                SendLedger(self.store).append(group, text, question_id=row['id'], index=done, kind=kind)
                return
            db.execute('DELETE FROM kv WHERE key IN (?,?)', (f'delivery_retry:{row["id"]}', f'delivery_hold:{row["id"]}'))
            if kind == 'ack':
                db.execute("UPDATE questions SET ack_state='SENT', ack_at=? WHERE id=?", (time.time(), row['id']))
            else:
                db.execute('UPDATE questions SET sent_segments=? WHERE id=?', (done + 1, row['id']))
                from .writing_units import confirm_units
                confirm_units(self.store, row, done + 1)
                db.execute('INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                           (confirmed_key(row['id']), json.dumps(done + 1)))
            SendLedger(self.store).append(group, text, question_id=row['id'], index=done, kind=kind)
            db.execute('DELETE FROM kv WHERE key=?', (key,))
        self.store.event('INFO', '已发出“收到”' if kind == 'ack' else f'已发出第 {done + 1}/{len(parts)} 段', row['id'], group)
        if kind == 'answer' and done + 1 == len(parts):
            self._mark_sent(row)
        yielded(self.store, group, self.settings.segment_interval_seconds if kind == 'answer' else 0)

    def _delivery_receipts(self, group, body):
        """Persist a chronological boundary, not counts of similar ACK bubbles."""
        frame, layout = self._latest_delivery_view(group)
        messages = [m for m in self._chat_messages(frame.image, layout) if m.side != 'center']
        if messages and messages[-1].cut and not self._top_only(messages[-1], layout):
            raise NavigationError('发送前末条气泡底部未显示，稍后再读边界')
        entries = SendLedger(self.store).recent(group, 1) if any(m.cut for m in messages) else []
        confirmed = vision.text_key(entries[-1]['text']) if entries else ''
        tail = self._boundary_rows(messages, layout, confirmed)
        # If the entire viewport holds only the tail of a previously unseen
        # bubble, keep its observable end as a boundary (never as a receipt).
        edge = {}
        if not tail and messages and messages[-1].kind == 'text':
            m = messages[-1]
            suffix = vision.text_key(m.text)
            if len(suffix) >= 32:
                edge = dict(side=m.side, suffix=suffix[-96:])
        return dict(version=4, tail=[_row(m) for m in tail][-4:], observed_edge=edge, confirmed_edge=confirmed
                    if confirmed and any(m.cut and self._top_only(m, layout) and
                                         self._confirmed_edge(m, confirmed) for m in messages) else '')

    @staticmethod
    def _top_only(message, layout):
        return (len(message.box) == 4 and message.box[1] <= layout.chat[1] + 2
                and message.box[3] < layout.chat[3] - 3)

    @staticmethod
    def _confirmed_edge(message, confirmed):
        suffix = vision.text_key(message.text)
        return (message.side == 'right' and message.kind == 'text' and len(suffix) >= 32
                and confirmed.endswith(suffix))

    def _boundary_rows(self, messages, layout, confirmed):
        rows = []
        for message in messages:
            if message.side == 'center':
                continue
            if not message.cut:
                rows.append(message)
            elif (confirmed and self._top_only(message, layout)
                  and self._confirmed_edge(message, confirmed)):
                # Keep cut=True: this is evidence of the prior send only.
                rows.append(replace(message, fingerprint=confirmed))
        return rows

    def _latest_delivery_view(self, group):
        self.open_group(group)
        frame, layout, bottom = Viewport(self, group).to_latest(for_delivery=True)
        if not bottom.stable:
            raise NavigationError('尚未定位到最新消息，稍后重新核对发送边界')
        return frame, layout

    @staticmethod
    def _covered(part, whole):
        """Share of `part` found in order in `whole`; OCR slips cost a little each."""
        from difflib import SequenceMatcher
        if not part:
            return 0.0
        blocks = SequenceMatcher(None, part, whole, autojunk=False).get_matching_blocks()
        return sum(b.size for b in blocks if b.size >= 3) / len(part)

    @staticmethod
    def _receipt_match(message, body):
        """Require almost the whole outgoing text, never a common 12-char run."""
        if message.cut or message.side != 'right' or message.kind == 'image':
            return False
        actual, expected = vision.text_key(message.text), vision.text_key(body)
        if not actual or not expected:
            return False
        if actual == expected:
            return True
        coverage = min(len(actual), len(expected)) / max(len(actual), len(expected))
        return len(expected) >= 20 and coverage >= 0.92 and vision.similar(actual, expected) >= 0.95

    def _recover_delivery(self, group, body, before):
        """True=confirmed, False=boundary proves absent, None=still uncertain."""
        if not isinstance(before, dict) or before.get('version') not in (2, 3, 4):
            return None
        tail = before.get('tail') or []
        edge = before.get('observed_edge') or {}
        if (not tail and not edge) or (before['version'] == 2 and len(tail) == 1 and
                        (tail[0]['kind'] == 'image' or len(tail[0].get('fingerprint') or '') < 80)):
            return None
        frame, layout = self._latest_delivery_view(group)
        visible, incomplete = [], False
        head = None     # the page whose coordinates visible[0] is in, with its rows
        with closing(self._older_pages(group, frame, layout, 10)) as older_pages:
            for _, frame, layout in chain([(0, frame, layout)], older_pages):
                self.heartbeat()
                self._check_delivery_group(group, frame, layout)
                parsed = self._chat_messages(frame.image, layout)
                # A bubble cut only by the top edge shows whole (or cut) on the next
                # older page, so it cannot hide our receipt. Counting it kept the long
                # answer at the top of the screen from letting a 收到 be settled (11-19 #51).
                incomplete = incomplete or any(m.cut and m.side == 'right' and not self._top_only(m, layout)
                                               for m in parsed)
                older = self._boundary_rows(parsed, layout, before.get('confirmed_edge') or '')
                if edge:
                    # Only the newest verified page can prove a new bubble
                    # directly following the observed partial one.
                    hits = [i for i, m in enumerate(parsed) if m.kind == 'text' and m.side == edge['side']
                            and (not m.cut or self._top_only(m, layout))
                            and vision.text_key(m.text).endswith(edge['suffix'])]
                    if len(hits) == 1 and sum(self._receipt_match(m, body) for m in parsed[hits[0]+1:]) == 1:
                        return True
                    return None
                # One screen that shows the whole boundary and then our bubble is
                # proof on its own. After the student answers our 收到 (or sends a
                # long message), the boundary and the receipt move up to an older
                # page together, and joining pages used to stop there (11-19 #40).
                # The rows right before our bubble are the strongest part of the
                # boundary. When the whole boundary does not fit on one screen with
                # our bubble (four long paragraphs before a 501-character one,
                # 11-19 #47), its last rows do: the last two, one of them a photo
                # or longer text, seen once and followed by our bubble.
                for size in range(len(tail), 1, -1):
                    part = tail[-size:]
                    local = self._boundary_ends(older, part, before)
                    if (len(local) == 1 and self._distinctive_tail(part)
                            and sum(self._receipt_match(m, body) for m in older[local[0]:]) == 1):
                        return True
                if visible and before['version'] == 4:
                    overlap = Viewport(self, group)._overlap(older, visible, allow_media_change=True)
                    if overlap:
                        visible = older + visible[overlap:]
                        head = frame, layout, older
                    else:
                        # No whole bubble on both pages (a long reply or a tall
                        # bubble across the page edge, or only a short 收到 in
                        # common): place the pages by the exact scroll offset.
                        prefix = self._stitch(head, (frame, layout), older)
                        if prefix is None:
                            return None  # cannot order an apparent duplicate across a gap
                        visible = prefix + visible
                        if prefix:
                            head = frame, layout, older
                else:
                    visible = self._join(older, visible) if visible else older
                    if older:
                        head = frame, layout, older
                ends = self._boundary_ends(visible, tail, before)
                if len(ends) == 1:
                    receipts = sum(self._receipt_match(m, body) for m in visible[ends[0]:])
                    if receipts:
                        return True if receipts == 1 else None
                    if not all(self._same(m, r) for m, r in zip(visible[ends[0]-len(tail):ends[0]], tail)):
                        return None  # a changing thumbnail cannot prove non-submission
                    return None if incomplete or any(m.side == 'right' for m in visible[ends[0]:]) else False
        return None

    def _boundary_ends(self, rows, tail, before):
        """The index just after each place in `rows` where the pre-send boundary `tail` shows."""
        confirmed = before.get('confirmed_edge')

        def boundary_at(start):
            stable_text = False
            changed_media = False
            for message, prior in zip(rows[start:start + len(tail)], tail):
                if confirmed and prior.get('fingerprint') == confirmed:
                    # Similar essays often share openings and closings. A subsequent
                    # full essay must not masquerade as the ledger-backed boundary.
                    if message.side != 'right' or message.kind != 'text' or message.fingerprint != confirmed:
                        return False
                if self._same(message, prior):
                    stable_text |= (message.kind == 'text' and len(message.fingerprint) >= 8 and
                                    message.fingerprint == prior.get('fingerprint'))
                elif (before['version'] == 4 and message.kind == prior['kind'] == 'image'
                      and message.side == prior['side'] and message.sender == prior.get('sender')):
                    changed_media = True
                else:
                    return False
            return not changed_media or stable_text

        return [start + len(tail) for start in range(len(rows) - len(tail) + 1) if boundary_at(start)]

    @staticmethod
    def _distinctive_tail(tail):
        """A boundary an older stretch of chat does not repeat by chance: two rows, one a photo or longer text."""
        return len(tail) >= 2 and any(r['kind'] == 'image' or len(r.get('fingerprint') or '') >= 8 for r in tail)

    def _stitch(self, head, page, rows):
        """Rows of the older `page` above the first row of `head`, placed by the exact scroll offset.

        Used when no whole bubble shows on both pages. Scrolling is an exact
        translation (cursor.content_shift); None when the offset cannot be told
        or a bubble both pages show whole disagrees.
        """
        from .cursor import content_shift
        if head is None or not head[2]:
            return None
        if not rows:
            return []
        hframe, hlayout, hrows = head
        frame, layout = page
        shift = content_shift(hframe.image, hlayout, frame.image, layout)
        if not shift or shift < 0:
            return None
        for m in rows:
            twin = next((h for h in hrows if abs(h.box[1] - (m.box[1] - shift)) <= 4
                         and abs(h.box[0] - m.box[0]) <= 4), None)
            if twin is not None and (twin.kind != m.kind or m.kind != 'image' and not self._same(twin, _row(m))):
                return None
        return [m for m in rows if m.box[3] - shift <= hrows[0].box[1] + 4]

    # Unattended delivery: an unknown outcome is settled, never left for a person.
    DECIDE_SECONDS = 600    # still unknown this long after the click: decide
    ABSENT_SECONDS = 20     # "not there" seen twice this far apart: send it again

    @staticmethod
    def _started_at(row):
        try:
            return datetime.fromisoformat(row['send_started_at']).timestamp()
        except (TypeError, ValueError):
            return time.time()

    def _settle_unknown(self, row, group, kind, text, pending, found):
        """After a click whose result readback could not confirm: True (it is there), False (send again) or None (given up).

        Raises NavigationError to look again later while it is still too early to decide.
        - Our paragraph anywhere in the recent chat (a paragraph is never sent twice): there.
        - The last thing we delivered is visible and nothing after it carries this text,
          seen twice at least ABSENT_SECONDS apart: not sent, send it again.
        - Still unknown after DECIDE_SECONDS: a paragraph is sent again (a repeated
          paragraph is better than a student left without the rest); a 收到 is given
          up and the explanation goes ahead as for a failed 收到.
        """
        from .delivery_queue import pending_key
        key = pending_key(row['id'])
        seen = {}
        if found is None:
            found = self._find_sent(group, text, detail=seen)
        if found is not True and self._reader_recorded(group, text, pending.get('at')):
            # Check 2: the reader already recorded this bubble as ours after the click
            # (11-20 #56 paragraph 31: recorded 20:02:35, judged absent 20:03:23, sent again).
            found = True
        if found is True:
            return True
        now = time.time()
        if found is False:
            first = pending.get('absent_at')
            if first and now - first >= self.ABSENT_SECONDS:
                self.store.event('WARN', f'{group}：#{row["id"]} 这条（{text[:16]}…）两次核对都不在群里，按未发出处理',
                                 row['id'], group)
                self.store.run('DELETE FROM kv WHERE key=?', (key,))
                return False
            if not first:
                pending['absent_at'] = now
                self.store.put(key, pending)
            raise NavigationError('发送结果待恢复：群里还没看到这一条，稍后再核对一次，仍没有就重发')
        if now - (pending.get('at') or now) < self.DECIDE_SECONDS:
            raise NavigationError('发送结果待恢复：缺少目标群新增气泡，保留当前段等待回读')
        if kind == 'ack':
            with self.store.tx() as db:
                db.execute("UPDATE questions SET ack_state='FAILED' WHERE id=?", (row['id'],))
                db.execute('DELETE FROM kv WHERE key=?', (key,))
            self.store.event('WARN', f'{group}：给 {row["student"]} 的“收到” {round(self.DECIDE_SECONDS / 60)} 分钟仍无法确认，'
                                     '不再补发，讲解照常', row['id'], group)
            from .delivery_queue import yielded
            yielded(self.store, group)
            return None
        if seen.get('after_anchor') and not self._teacher_wrote_since(group, pending.get('at')):
            # Check 3: a bubble of ours sits right after the last paragraph we confirmed,
            # and no teacher typed anything here since the click: that bubble is this
            # paragraph (one paragraph at a time per group). Sending again after ten
            # minutes made #56 paragraph 29 appear twice (11-20 19:39 and 20:01).
            self.store.event('WARN', f'{group}：#{row["id"]} 第 {pending.get("index", 0) + 1} 段逐字核对不上，但上一段之后有一条'
                                     '本账号的消息、老师没有手动发过，按已发出处理，不重发', row['id'], group)
            return True
        self.store.event('WARN', f'{group}：#{row["id"]} 第 {pending.get("index", 0) + 1} 段 {round(self.DECIDE_SECONDS / 60)} 分钟'
                                 '仍无法确认是否发出，按未发出补发', row['id'], group)
        self.store.run('DELETE FROM kv WHERE key=?', (key,))
        return False

    def _since_click(self, at):
        return datetime.fromtimestamp(float(at) - 5).astimezone().isoformat(timespec='seconds')

    def _reader_recorded(self, group, body, at):
        """Did the reader, since the click (at, epoch seconds), record a bubble as ours that is this paragraph?

        The reader's own call (role 'self': it shares a run with what we sent or are
        sending), and of everything we sent here it is closest to this paragraph,
        so the previous paragraph read late does not count.
        """
        want = vision.text_key(body)
        if len(want) < 20 or not at:
            return False
        others = [vision.text_key(e['text']) for e in SendLedger(self.store).recent(group, 60)]
        others = [o for o in others if o and o != want]
        for r in self.store.all("SELECT fingerprint, text FROM messages WHERE group_name=? AND side='right' AND kind='text' "
                                "AND role='self' AND seen_at>=? ORDER BY id DESC LIMIT 40", (group, self._since_click(at))):
            got = vision.text_key(r['text'])
            mine = vision.shared_run(got, want)
            if self.is_ours(got, [want]) and all(mine > vision.shared_run(got, o) for o in others):
                return True
        return False

    def _teacher_wrote_since(self, group, at):
        """A teacher's own message (this account by hand) recorded here since the click."""
        if not at:
            return True
        return bool(self.store.one("SELECT 1 FROM messages WHERE group_name=? AND side='right' AND role='human' AND seen_at>=?",
                                   (group, self._since_click(at))))

    def _find_sent(self, group, body, pages=12, detail=None):
        """Look for our own paragraph anywhere in the recent chat, without the pre-send boundary.

        True: a bubble on our side carries this text (whole, or the visible part
        of one taller than the chat area). False: the last paragraph we delivered
        in this group is visible and nothing after it carries this text. None:
        cannot tell (short text such as 收到, a text delivered before, or neither seen).
        detail (a dict) gets after_anchor: the bubbles of ours seen after the last
        paragraph we confirmed, when that paragraph was found.
        """
        key = vision.text_key(body)
        if len(key) < 20:
            return None
        ledger = SendLedger(self.store).recent(group, 300)
        if any(vision.text_key(e['text']) == key for e in ledger):
            return None         # sent before: two copies cannot be told apart
        anchor = next((e['text'] for e in reversed(ledger) if len(vision.text_key(e['text'])) >= 20), None)

        covered = self._covered

        def ours(message, text):
            if message.side != 'right' or message.kind != 'text':
                return False
            visible = vision.text_key(message.text)
            if not message.cut:
                # Whole bubble: this text, or a bubble that holds all of it (the
                # text typed twice went out as one bubble, 11-19 #47 paragraph 10).
                wanted = vision.text_key(text)
                return self._receipt_match(message, text) or (len(wanted) >= 40 and covered(wanted, visible) >= 0.9)
            return len(visible) >= 60 and covered(visible, vision.text_key(text)) >= 0.85

        frame, layout = self._latest_delivery_view(group)
        unknown = False     # a bubble on our side, newer than the anchor, that is not clearly this text
        seen = set()
        with closing(self._older_pages(group, frame, layout, pages)) as older_pages:
            for _, frame, layout in chain([(0, frame, layout)], older_pages):
                self.heartbeat()
                self._check_delivery_group(group, frame, layout)
                for message in reversed(self._chat_messages(frame.image, layout)):
                    if ours(message, body):
                        return True
                    if anchor and not message.cut and ours(message, anchor):
                        # Everything after our last delivery was looked at. "Not sent" only
                        # when nothing of ours came after it: a bubble of ours whose OCR is
                        # short of this text was taken for absent and sent again (11-20 #56).
                        if detail is not None:
                            detail['after_anchor'] = sorted(seen)
                        return None if unknown else False
                    if message.side == 'right' and message.kind == 'text' and vision.text_key(message.text) not in seen:
                        seen.add(vision.text_key(message.text))
                        unknown = True
        return None

    def _prefixed(self, row, body):
        prefix = (self.settings.reply_prefix or '').format(name=row['student'])
        return prefix + body

    def _mark_sent(self, row):
        with self.store.tx() as db:
            if not db.execute("UPDATE questions SET status='SENT', sent_at=?, ack_state=CASE WHEN ack_state='DUE' "
                              "THEN 'SKIPPED' ELSE ack_state END WHERE id=? AND updated_at=? AND status IN ('ANSWERED','SENDING')",
                              (now_iso(), row['id'], row['updated_at'])).rowcount:
                return
            if row.get('plan'):
                self.store.put(f'photo_coverage:{row["id"]}', True)
        before = self.store.get(f'delivered_before:{row["id"]}')
        if before:
            # What went out before an interruption belongs to this answer too (history for follow-ups).
            self.store.run('UPDATE questions SET answer=? || char(10) || char(10) || COALESCE(answer, \'\') WHERE id=?',
                           (before, row['id']))
            self.store.run('DELETE FROM kv WHERE key=?', (f'delivered_before:{row["id"]}',))
        self.store.event('INFO', f'{row["group_name"]}：已把回答发给 {row["student"]}', row['id'], row['group_name'])
        make_up = getattr(self, '_auto_make_up', None)
        if make_up:
            try:
                make_up(row)
            except Exception:                 # the answer is out either way
                log.exception('auto make-up for #%s failed', row['id'])

    def _interrupt(self, row, parts, done):
        """Stop an answer that asked for missing material, now supplied: keep what went out, answer the whole again."""
        qid = row['id']
        delivered = '\n\n'.join(p for p in [self.store.get(f'delivered_before:{qid}') or ''] + list(parts[:done]) if p)
        if delivered:
            self.store.put(f'delivered_before:{qid}', delivered)
        with self.store.tx() as db:
            db.execute("UPDATE questions SET status='COLLECTING', kind=NULL, targets=NULL, reason=NULL, answer=NULL, "
                       "answer_messages=NULL, plan=NULL, summary=NULL, check_note=NULL, search_result=NULL, intent_result=NULL, "
                       "context_plan=NULL, grading=NULL, sent_segments=0, send_started_at=NULL, context_searched=0, attempts=0, "
                       "next_try_at=0, last_error=NULL, updated_at=? WHERE id=? AND status='SENDING'", (time.time(), qid))
            for key in ('interrupt', 'incomplete', 'delivery_confirmed', 'delivery_retry', 'delivery_pending', 'late'):
                db.execute('DELETE FROM kv WHERE key=?', (f'{key}:{qid}',))
        self.store.put(f'deadline_from:{qid}', time.time())
        self.store.event('INFO', f'{row["group_name"]}：已停下 #{qid} 还没发的 {len(parts) - done} 段（已发 {done} 段），'
                                 f'合上 {row["student"]} 补发的内容重新作答', qid, row['group_name'])

    def _check_delivery_group(self, group, frame, layout):
        title = vision.read_title(frame.image, layout)
        if not self.title_matches(title, group):
            raise NavigationError(f'GROUP_CHANGED_DURING_DELIVERY:{(title or "（标题未识别）")[:24]}')

    def _wait_composer(self, group, until, seconds):
        deadline = time.monotonic() + seconds
        while True:
            frame, layout = self.capture()
            self._check_delivery_group(group, frame, layout)
            state = vision.inspect_composer(frame.image, layout)
            if until(state) or time.monotonic() >= deadline:
                return frame, layout, state
            time.sleep(0.5)

    @staticmethod
    def _draft_error(code, stage, state, body):
        match, score = draft_match(body, state.text, scrolled=state.at_top)
        return NavigationError(f'{code} 阶段={stage} 识别行={len(state.rows)} 可见字数={len(state.text)} '
                               f'目标字数={len(body)} 匹配={match or "无"}/{score} 按钮={int(state.send is not None)}')

    def _scroll_editor_lines(self, frame, layout, pulses):
        """Use quarter-notch WM_MOUSEWHEEL in the verified editor; a whole notch skips several wrapped rows."""
        from ctypes import byref, c_size_t
        from .wecom import WM_MOUSEWHEEL, user, w
        x, y = vision.editor_point(layout)
        point = w.POINT(round(x * frame.scale_x), round(y * frame.scale_y))
        if not user.ClientToScreen(frame.handle, byref(point)):
            raise NavigationError('COMPOSER_SCROLL_UNAVAILABLE')
        position = ((point.y & 0xffff) << 16) | (point.x & 0xffff)
        delta = ((30 if pulses > 0 else -30) & 0xffff) << 16
        result = c_size_t()
        for _ in range(abs(pulses)):
            if not user.SendMessageTimeoutW(frame.handle, WM_MOUSEWHEEL, delta, position, 0x2, 1000, byref(result)):
                raise NavigationError('COMPOSER_SCROLL_UNAVAILABLE')
            time.sleep(.05)
        time.sleep(.18)

    def _resume_composer(self, group, body, frame, layout, state, *, full_coverage=False):
        """An earlier attempt posted this draft. Check ordered views to both scroll boundaries before reuse."""
        match, _ = draft_match(body, state.text, scrolled=state.at_top)
        target = _draft_key(body)
        short = _short_tail(body, state)
        if not state.send or not (match or short):
            raise self._draft_error('COMPOSER_DRAFT_PRESERVED', 'before', state, body)
        strict = full_coverage or bool(short)
        if strict:
            lowest = _exact_span(target, state.text)
            if not lowest or lowest[1] != len(target):
                raise self._draft_error('COMPOSER_DRAFT_PRESERVED', 'resume_tail', state, body)
        elif match == 'full':
            # A second copy can fill exactly one viewport, so check the top stop even for a full visible match.
            lowest = (0, len(_draft_key(body)))
        else:
            lowest = _draft_span(body, state.text)
        if lowest is None:
            raise self._draft_error('COMPOSER_DRAFT_PRESERVED', 'resume_tail', state, body)
        previous = lowest
        bottom_text = last_text = _draft_key(state.text)
        steps = 0
        unchanged = 0
        complete = False
        def read_after_scroll(direction):
            if strict:
                self._scroll_editor_lines(frame, layout, direction)
            elif self.window.scroll(frame, vision.editor_point(layout), direction) is False:
                raise NavigationError('COMPOSER_SCROLL_UNAVAILABLE')
            f, lay = self.capture()
            self._check_delivery_group(group, f, lay)
            return f, lay, vision.inspect_composer(f.image, lay)
        try:
            # A single notch can move several wrapped rows. Every visible view
            # must be a unique slice, in order; crossing into a second copy or
            # foreign prefix reverses that order or fails to locate a slice.
            limit = min(180, 10 + len(body) // 3) if strict else min(32, 4 + len(body) // 18)
            for _ in range(limit):
                steps += 1
                frame, layout, state = read_after_scroll(1)
                key = _draft_key(state.text)
                if not state.send:
                    break
                if key == last_text:
                    unchanged += 1
                    if strict and unchanged < 4:
                        continue
                    complete = previous[0] == 0
                    break
                unchanged = 0
                span = _editor_span(target, frame, layout, state) if strict else _draft_span(body, state.text)
                if (span is None or span[0] >= previous[0] or span[1] > previous[1]
                        or (strict and span[1] < previous[0])):
                    break
                previous, last_text = span, key
        finally:
            # Never scroll a different chat if the operator changed the active
            # conversation. Restore the same editor even after an unverified view.
            frame, layout = self.capture()
            self._check_delivery_group(group, frame, layout)
            frame, layout, state = read_after_scroll(-steps)
        end_match, _ = draft_match(body, state.text, scrolled=state.at_top)
        tail_restored = _draft_key(state.text) == bottom_text if strict else end_match
        if not complete or not state.send or not tail_restored:
            raise self._draft_error('COMPOSER_DRAFT_PRESERVED', 'resume_views', state, body)
        return frame, layout, state

    def send_text(self, group, body, submitting, before, *, posted=False, typed=None):
        frame, layout = self.open_group(group)
        self._check_delivery_group(group, frame, layout)
        state = vision.inspect_composer(frame.image, layout)
        def matches(s):
            return s.send and draft_match(body, s.text, scrolled=s.at_top)[0]
        if state.blank:
            self.window.click(frame, vision.editor_point(layout))
            # The fresh frame also detects a teacher starting a draft while we acquired focus.
            frame, layout = self.capture()
            self._check_delivery_group(group, frame, layout)
            state = vision.inspect_composer(frame.image, layout)
            if not state.blank:
                raise self._draft_error('COMPOSER_DRAFT_PRESERVED', 'focus', state, body)
            self.window.type_text(body)
            if typed:
                typed()
            # A very short final line is only permission to *inspect*. Never
            # submit it by itself, even just after our own typed-from-empty event.
            def ready(s):
                return matches(s) or (typed and _short_tail(body, s))
            frame, layout, state = self._wait_composer(group, ready, 3 + len(body) / 150)
            if not matches(state):
                if not typed or not _short_tail(body, state):
                    raise self._draft_error('TYPED_TEXT_NOT_VISIBLE', 'typed', state, body)
                frame, layout, state = self._resume_composer(group, body, frame, layout, state, full_coverage=True)
        elif not posted:
            # A delivery intent alone does not establish ownership. On retry
            # resume an already posted matching draft, never append blindly.
            raise self._draft_error('COMPOSER_DRAFT_PRESERVED', 'before', state, body)
        else:
            frame, layout, state = self._resume_composer(group, body, frame, layout, state)
        try:
            submitting()
        except Withdrawn:
            self._clear_owned_composer(group, body, posted=True)
            raise
        self.window.click(frame, state.send)
        frame, layout, state = self._wait_composer(group, lambda s: s.blank, 4 + len(body) / 300)
        if not state.blank:
            if self._recover_delivery(group, body, before) is not False:
                return  # caller reconciles the original click
            frame, layout = self.capture()
            self._check_delivery_group(group, frame, layout)
            state = vision.inspect_composer(frame.image, layout)
            if not state.send or _draft_key(state.text) != _draft_key(body):
                raise self._draft_error('COMPOSER_DRAFT_PRESERVED', 'after_click', state, body)
            self.window.click(frame, vision.editor_point(layout))
            frame, layout = self.capture()
            self._check_delivery_group(group, frame, layout)
            state = vision.inspect_composer(frame.image, layout)
            if not state.send or _draft_key(state.text) != _draft_key(body):
                raise self._draft_error('COMPOSER_DRAFT_PRESERVED', 'before_enter', state, body)
            self.window.key('enter')
            frame, layout, state = self._wait_composer(group, lambda s: s.blank, 6)
            if not state.blank:
                raise self._draft_error('MESSAGE_STILL_IN_COMPOSER', 'after_enter', state, body)
        return frame, layout

    def _clear_owned_composer(self, group, body, *, posted=False, still_owned=None):
        """Withdraw our proven complete draft, then confirm emptiness. Never clear an unowned remainder."""
        if not posted or (still_owned and not still_owned()):
            return False
        frame, layout = self.capture()
        self._check_delivery_group(group, frame, layout)
        state = vision.inspect_composer(frame.image, layout)
        if state.blank:
            return True
        try:
            frame, layout, state = self._resume_composer(group, body, frame, layout, state, full_coverage=True)
        except NavigationError:
            return False
        end = vision.draft_end(frame.image, layout)
        if not end or not state.rows:
            return False
        last = max(state.rows, key=lambda r: (r[0][1] // 8, r[0][2]))[0]
        if end[0] < layout.composer[0] + last[2]:
            return False  # Clicking the middle of the visible line cannot prove the caret is at the end.
        self.window.click(frame, end)
        after, bounds = self.capture()
        self._check_delivery_group(group, after, bounds)
        current = vision.inspect_composer(after.image, bounds)
        if not current.send or _draft_key(current.text) != _draft_key(state.text) or (still_owned and not still_owned()):
            return False
        self.window.key('back', times=len(body))
        _, _, final = self._wait_composer(group, lambda s: s.blank, 3 + len(body) / 250)
        return final.blank
