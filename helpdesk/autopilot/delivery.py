"""Sending: one 收到 or paragraph per turn, read-back receipts, recovery after an interruption."""
import json
import logging
import threading
import time
from datetime import datetime, timedelta

from . import vision
from .brain import OBJECTIVE, ModelError
from .common import OPEN, NavigationError, _plain, _row, in_duty
from .images import read_picture
from .segments import answer_messages, freeze_messages
from .store import now_iso
from .wecom import WeComUnavailable

log = logging.getLogger('autopilot')


class DeliveryMixin:
    def send_due(self, group, frame=None, layout=None, *, job=None):
        """One ACK or paragraph per turn; persisted facts survive a restart."""
        from .delivery_queue import jobs, yielded, pending_key, confirmed_key
        job = job or jobs(self.store, self.settings, {group}).get(group)
        if not job or self.stop.is_set() or self.paused():
            return
        # Planning/collection may have changed while other groups were read.
        row = self.store.one('SELECT * FROM questions WHERE id=?', (job['row']['id'],))
        fresh = jobs(self.store, self.settings, {group}).get(group)
        if not row or not fresh or fresh['row']['id'] != row['id'] or fresh['kind'] != job['kind']:
            return
        key = pending_key(row['id'])
        pending = self.store.get(key)
        kind = job['kind']
        done = row['sent_segments'] or 0
        parts = answer_messages(row, self.settings.max_message_chars) if kind == 'answer' else []
        freeze = kind == 'answer' and row['status'] == 'ANSWERED' and done == 0 and not pending and not row.get('answer_messages')
        if freeze:
            parts = freeze_messages([(False, part) for part in parts], self._prefixed(row, ''), self.settings.max_message_chars)
        if pending and (pending.get('kind') != kind or pending.get('index') != done):
            raise NavigationError('发送记录与当前游标不一致，保留记录待核对')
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
                # Across a restart the draft may have changed hands. The original
                # click cannot be repeated merely because OCR didn't find it.
                raise NavigationError('发送结果待恢复：缺少目标群新增气泡，保留当前段等待回读')
        elif not pending and kind == 'answer' and row['status'] == 'SENDING' and self.store.get(confirmed_key(row['id'])) != done:
            # One-time recovery for an in-flight paragraph from an older build.
            prior = self.store.one("SELECT MAX(id) AS id FROM messages WHERE question_id=? AND group_name=? AND role='student'",
                                   (row['id'], group))
            tail = self.store.all("SELECT side,kind,sender,fingerprint FROM messages WHERE group_name=? AND id<=? "
                                  "AND side IN ('left','right') AND role NOT IN ('context','record') ORDER BY id DESC LIMIT 4",
                                  (group, prior['id']))
            repeated = any(vision.text_key(text) == vision.text_key(p) for p in parts[:done])
            found = not repeated and self._recover_delivery(group, text, dict(version=2, tail=tail[::-1]))
            if not found:
                raise NavigationError('旧版发送结果待恢复：未找到完整回执，保留当前段，暂不重发')
        if not found:
            before = self._delivery_receipts(group, text)
            intent = dict(kind=kind, index=done, text=text, before=before, phase='prepared', at=time.time())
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
                intent['phase'] = 'submitting'
                self.store.put(key, intent)
            # On failure leave the intent intact and let normal group backoff
            # retry after readback, including an uncertain ACK click.
            try:
                self.send_text(group, text, submitting, before)
                if self._recover_delivery(group, text, before) is not True:
                    raise NavigationError('已提交，等待目标群新气泡回读')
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
            if kind == 'ack':
                db.execute("UPDATE questions SET ack_state='SENT', ack_at=? WHERE id=?", (time.time(), row['id']))
            else:
                db.execute('UPDATE questions SET sent_segments=? WHERE id=?', (done + 1, row['id']))
                db.execute('INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                           (confirmed_key(row['id']), json.dumps(done + 1)))
            db.execute('DELETE FROM kv WHERE key=?', (key,))
        self.store.event('INFO', '已发出“收到”' if kind == 'ack' else f'已发出第 {done + 1}/{len(parts)} 段', row['id'], group)
        if kind == 'answer' and done + 1 == len(parts):
            self._mark_sent(row)
        yielded(self.store, group, self.settings.segment_interval_seconds if kind == 'answer' else 0)

    def _delivery_receipts(self, group, body):
        """Persist a chronological boundary, not counts of similar ACK bubbles."""
        frame, layout = self._latest_delivery_view(group)
        messages = [m for m in vision.parse_chat(frame.image, layout) if not m.cut and m.side != 'center']
        return dict(version=3, tail=[_row(m) for m in messages[-4:]])

    def _latest_delivery_view(self, group):
        frame, layout = self.open_group(group)
        for step in (-6, -60, -60, -60):
            prior = vision.chat_signature(frame.image, layout)
            x0, y0, x1, y1 = layout.chat
            self.window.scroll(frame, ((x0 + x1) // 2, (y0 + y1) // 2), step)
            frame, layout = self.capture()
            self._check_delivery_group(group, frame, layout)
            if vision.chat_signature(frame.image, layout) == prior:
                return frame, layout
        raise NavigationError('尚未定位到最新消息，稍后重新核对发送边界')

    @staticmethod
    def _receipt_match(message, body):
        """Require almost the whole outgoing text, never a common 12-char run."""
        if message.side != 'right' or message.kind == 'image':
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
        if not isinstance(before, dict) or before.get('version') not in (2, 3):
            return None
        tail = before.get('tail') or []
        if not tail or (before['version'] == 2 and len(tail) == 1 and
                        (tail[0]['kind'] == 'image' or len(tail[0].get('fingerprint') or '') < 80)):
            return None
        frame, layout = self._latest_delivery_view(group)
        visible, pages, scrolled, incomplete = [], 0, False, False
        try:
            for page in range(11):
                self.heartbeat()
                self._check_delivery_group(group, frame, layout)
                parsed = vision.parse_chat(frame.image, layout)
                incomplete = incomplete or any(m.cut and m.side == 'right' for m in parsed)
                older = [m for m in parsed if not m.cut and m.side != 'center']
                visible = self._join(older, visible) if visible else older
                ends = [start + len(tail) for start in range(len(visible) - len(tail) + 1)
                        if all(self._same(visible[start + i], prior) for i, prior in enumerate(tail))]
                if len(ends) == 1:
                    if any(self._receipt_match(m, body) for m in visible[ends[0]:]):
                        return True
                    return None if incomplete or any(m.side == 'right' for m in visible[ends[0]:]) else False
                if page == 10:
                    break
                x0, y0, x1, y1 = layout.chat
                self.window.scroll(frame, ((x0+x1)//2, (y0+y1)//2), 5)
                pages += 1
                scrolled = True
                frame, layout = self.capture()
            return None
        finally:
            if scrolled and self.title_matches(vision.read_title(frame.image, layout), group):
                x0, y0, x1, y1 = layout.chat
                self.window.scroll(frame, ((x0+x1)//2, (y0+y1)//2), -max(60, pages*5+10))
                self._last_view.pop(group, None)

    def _prefixed(self, row, body):
        prefix = (self.settings.reply_prefix or '').format(name=row['student'])
        return prefix + body

    def _mark_sent(self, row):
        self.store.run("UPDATE questions SET status='SENT', sent_at=?, ack_state=CASE WHEN ack_state='DUE' "
                       "THEN 'SKIPPED' ELSE ack_state END WHERE id=?", (now_iso(), row['id']))
        self.store.event('INFO', f'{row["group_name"]}：已把回答发给 {row["student"]}', row['id'], row['group_name'])

    def _check_delivery_group(self, group, frame, layout):
        if not self.title_matches(vision.read_title(frame.image, layout), group):
            raise NavigationError('GROUP_CHANGED_DURING_DELIVERY')

    def _wait_composer(self, group, want_text, seconds):
        """Poll the input box until it shows text (want_text) or is empty, or time runs out."""
        deadline = time.monotonic() + seconds
        first = True
        while True:
            frame, layout = self.capture()
            self._check_delivery_group(group, frame, layout)
            draft, send_point = vision.composer_state(frame.image, layout)
            if bool(draft) == want_text or (not first and time.monotonic() >= deadline):
                return frame, layout, draft, send_point
            first = False
            time.sleep(0.5)

    def send_text(self, group, body, submitting, before):
        frame, layout = self.open_group(group)
        draft, _ = vision.composer_state(frame.image, layout)
        if draft:
            frame, layout = self._clear_composer(group, frame, layout, len(body))
        self.window.click(frame, vision.editor_point(layout))
        self.window.type_text(body)
        # WeCom consumes the posted characters in order; a long answer takes
        # a few seconds to render. The send click queues behind them anyway.
        frame, layout, draft, send_point = self._wait_composer(group, True, 3 + len(body) / 150)
        if not draft:
            raise ValueError('TYPED_TEXT_NOT_VISIBLE')
        submitting()
        self.window.click(frame, send_point)
        frame, layout, draft, send_point = self._wait_composer(group, False, 4 + len(body) / 300)
        if draft:
            if self._recover_delivery(group, body, before) is not False:
                return  # caller reconciles the original click
            frame, layout = self.capture()
            self._check_delivery_group(group, frame, layout)
            draft, _ = vision.composer_state(frame.image, layout)
            if not draft or ''.join(draft.split()) != ''.join(body.split()):
                raise NavigationError('发送后草稿与本段不符，等待回读')
            self.window.click(frame, vision.editor_point(layout))
            self.window.key('enter')
            frame, layout, draft, _ = self._wait_composer(group, False, 6)
            if draft:
                raise ValueError('MESSAGE_STILL_IN_COMPOSER')
        return frame, layout

    def _clear_composer(self, group, frame, layout, expected):
        """Empty the input box: caret to the very end, then more backspaces than it can hold."""
        count = max(expected, 300) + 300
        for _ in range(4):
            self.window.click(frame, vision.editor_point(layout))
            self.window.key('down', times=400)
            self.window.key('end')
            self.window.key('back', times=count)
            frame, layout, draft, _ = self._wait_composer(group, False, 2 + count / 400)
            if not draft:
                return frame, layout
            count *= 2
        raise ValueError('COMPOSER_NOT_CLEARED')
