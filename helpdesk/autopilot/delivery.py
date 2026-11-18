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
from .segments import answer_messages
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
        if kind == 'answer' and done >= len(parts):
            self._mark_sent(row)
            yielded(self.store, group)
            return
        if kind == 'answer' and row.get('answer_messages'):
            text = parts[done]
        else:
            text = self._prefixed(row, self.settings.ack_text) if kind == 'ack' else (
                self._prefixed(row, parts[done]) if done == 0 else parts[done])
            text = text[:self.settings.max_message_chars]
        uncertain = pending and pending.get('kind') == kind and pending.get('index') == done and pending.get('text') == text
        found = False
        if uncertain:
            found = self._recover_delivery(group, text, pending.get('before'))
            if found is None:
                raise NavigationError('发送结果待恢复：尚未找回发送前的消息边界，保留当前段并自动回读，暂不重发')
        elif kind == 'answer' and row['status'] == 'SENDING' and self.store.get(confirmed_key(row['id'])) != done:
            # One-time recovery for an in-flight paragraph from an older build.
            found = self._already_sent(group, text)
            if not found:
                raise NavigationError('旧版发送结果待恢复：未找到完整回执，保留当前段，暂不重发')
        if not found:
            before = self._delivery_receipts(group, text)
            if kind == 'answer':
                if not self.store.run("UPDATE questions SET status='SENDING', send_started_at=COALESCE(send_started_at, ?) "
                                      "WHERE id=? AND status=? AND updated_at=?",
                                      (now_iso(), row['id'], row['status'], row['updated_at'])).rowcount:
                    return
            self.store.put(key, dict(kind=kind, index=done, text=text, before=before, at=time.time()))
            # On failure leave the intent intact and let normal group backoff
            # retry after readback, including an uncertain ACK click.
            try:
                self.send_text(group, text)
            except (ValueError, OSError) as error:
                if kind != 'ack':
                    raise
                # Preserve the existing courtesy-ACK rule: a known input/send
                # failure does not prevent the explanation from proceeding.
                # Navigation/window failures still propagate with the intent.
                recovered = self._recover_delivery(group, text, before)
                if recovered is None:
                    raise NavigationError('收到消息的发送结果待恢复，正在回读确认，暂不重发') from error
                if not recovered:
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
        frame, layout = self.open_group(group)
        messages = [m for m in vision.parse_chat(frame.image, layout) if not m.cut and m.side != 'center']
        return dict(version=2, tail=[_row(m) for m in messages[-4:]])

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
        if not isinstance(before, dict) or before.get('version') != 2:
            return None
        tail = before.get('tail') or []
        if not tail or (len(tail) == 1 and (tail[0]['kind'] == 'image' or len(tail[0].get('fingerprint') or '') < 80)):
            return None
        frame, layout = self.open_group(group)
        visible, pages, scrolled, incomplete = [], 0, False, False
        try:
            for page in range(11):
                self.heartbeat()
                parsed = vision.parse_chat(frame.image, layout)
                incomplete = incomplete or any(m.cut and m.side == 'right' for m in parsed)
                older = [m for m in parsed if not m.cut and m.side != 'center']
                visible = self._join(older, visible) if visible else older
                ends = [start + len(tail) for start in range(len(visible) - len(tail) + 1)
                        if all(self._same(visible[start + i], prior) for i, prior in enumerate(tail))]
                if len(ends) == 1:
                    if any(self._receipt_match(m, body) for m in visible[ends[0]:]):
                        return True
                    return None if incomplete else False
                if page == 10:
                    break
                x0, y0, x1, y1 = layout.chat
                self.window.scroll(frame, ((x0+x1)//2, (y0+y1)//2), 5)
                pages += 1
                scrolled = True
                frame, layout = self.capture()
            return None
        finally:
            if scrolled:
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

    def _already_sent(self, group, body):
        """Bounded legacy recovery; absence without a saved boundary is unknown."""
        frame, layout = self.open_group(group)
        pages = 0
        try:
            for page in range(11):
                self.heartbeat()
                if any(self._receipt_match(m, body) for m in vision.parse_chat(frame.image, layout)):
                    return True
                if page == 10:
                    break
                x0, y0, x1, y1 = layout.chat
                self.window.scroll(frame, ((x0+x1)//2, (y0+y1)//2), 5)
                pages += 1
                frame, layout = self.capture()
            return False
        finally:
            if pages:
                x0, y0, x1, y1 = layout.chat
                self.window.scroll(frame, ((x0+x1)//2, (y0+y1)//2), -max(60, pages*5+10))
                self._last_view.pop(group, None)

    def _wait_composer(self, want_text, seconds):
        """Poll the input box until it shows text (want_text) or is empty, or time runs out."""
        deadline = time.monotonic() + seconds
        first = True
        while True:
            frame, layout = self.capture()
            draft, send_point = vision.composer_state(frame.image, layout)
            if bool(draft) == want_text or (not first and time.monotonic() >= deadline):
                return frame, layout, draft, send_point
            first = False
            time.sleep(0.5)

    def send_text(self, group, body):
        frame, layout = self.open_group(group)
        draft, _ = vision.composer_state(frame.image, layout)
        if draft:
            frame, layout = self._clear_composer(frame, layout, len(body))
        self.window.click(frame, vision.editor_point(layout))
        self.window.type_text(body)
        # WeCom consumes the posted characters in order; a long answer takes
        # a few seconds to render. The send click queues behind them anyway.
        frame, layout, draft, send_point = self._wait_composer(True, 3 + len(body) / 150)
        if not draft:
            raise ValueError('TYPED_TEXT_NOT_VISIBLE')
        if not self.title_matches(vision.read_title(frame.image, layout), group):
            raise NavigationError('GROUP_CHANGED_BEFORE_SEND')
        self.window.click(frame, send_point)
        frame, layout, draft, send_point = self._wait_composer(False, 4 + len(body) / 300)
        if draft:
            # The click may have only focused the button; Enter sends in WeCom.
            self.window.click(frame, vision.editor_point(layout))
            self.window.key('enter')
            frame, layout, draft, _ = self._wait_composer(False, 6)
            if draft:
                raise ValueError('MESSAGE_STILL_IN_COMPOSER')
        return frame, layout

    def _clear_composer(self, frame, layout, expected):
        """Empty the input box: caret to the very end, then more backspaces than it can hold."""
        count = max(expected, 300) + 300
        for _ in range(4):
            self.window.click(frame, vision.editor_point(layout))
            self.window.key('down', times=400)
            self.window.key('end')
            self.window.key('back', times=count)
            frame, layout, draft, _ = self._wait_composer(False, 2 + count / 400)
            if not draft:
                return frame, layout
            count *= 2
        raise ValueError('COMPOSER_NOT_CLEARED')
