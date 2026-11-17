"""Main loop. The UI thread owns WeCom; a small pool runs model calls."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
import logging
import threading
import time
from zoneinfo import ZoneInfo

from . import vision
from .brain import OBJECTIVE, DeepSeek, ModelError
from .images import read_picture
from .segments import check_summary, segments, split_summary
from .store import Store, now_iso
from .wecom import WeComUnavailable, WeComWindow

log = logging.getLogger('autopilot')

OPEN = ('COLLECTING', 'READY', 'CLASSIFYING', 'ANSWERING', 'ANSWERED', 'SENDING')


class NavigationError(RuntimeError):
    pass


def in_duty(settings, moment=None):
    spec = (settings.duty_hours or '').strip()
    if not spec:
        return True
    try:
        start, end = [datetime.strptime(p.strip(), '%H:%M').time() for p in spec.split('-')]
        current = (moment or datetime.now(ZoneInfo(settings.duty_timezone))).time()
    except (ValueError, KeyError):
        return True
    return start <= current < end if start < end else (current >= start or current < end)


class Agent:
    def __init__(self, settings, *, window=None, brain=None, store=None):
        self.settings = settings
        self.store = store or Store(settings.db_path)
        self.window = window or WeComWindow()
        self.brain = brain or DeepSeek(settings)
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix='model')
        self.inflight = set()
        self.inflight_lock = threading.Lock()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.current_group = None
        self._last_view = {}
        self.store.ensure_groups(settings.groups, settings.initially_enabled)
        self._config_stamp = self._stamp()
        # A crash mid-model-call leaves stale in-progress states; reset them.
        self.store.run("UPDATE questions SET status='READY' WHERE status IN ('CLASSIFYING')")
        self.store.run("UPDATE questions SET status='CLASSIFIED' WHERE status IN ('ANSWERING')")

    # ------------------------------------------------------------------
    def paused(self):
        return bool(self.store.get('paused', False))

    def enabled_groups(self):
        moment = time.time()
        names = set(self.settings.groups)
        return [g for g in self.store.groups() if g['enabled'] and g['retry_at'] <= moment and g['name'] in names]

    def heartbeat(self):
        try:
            self.settings.heartbeat_path.write_text(now_iso(), encoding='utf-8')
        except OSError:
            pass

    def run_forever(self):
        self.store.event('INFO', '工作进程已启动')
        log.info('autopilot started')
        while not self.stop.is_set():
            self.heartbeat()
            try:
                self.tick()
            except Exception as error:
                log.exception('tick failed')
                self.store.event('ERROR', f'本轮处理出错，5 秒后继续：{error!r}')
                time.sleep(5)
            wait = self.settings.poll_seconds
            if not self.paused() and self.store.one("SELECT id FROM questions WHERE status='SENDING' LIMIT 1"):
                wait = min(wait, max(0.2, self.settings.segment_interval_seconds))
            self.wake.wait(wait)
            self.wake.clear()

    def _stamp(self):
        from .config import config_path
        try:
            return config_path(self.settings.data_dir).stat().st_mtime
        except OSError:
            return None

    def reload_settings(self):
        stamp = self._stamp()
        if stamp == self._config_stamp:
            return
        from .config import load
        self._config_stamp = stamp
        settings = load(self.settings.data_dir)
        self.settings = settings
        self.brain.settings = settings
        if hasattr(self.brain, '_skill_cache'):
            self.brain._skill_cache.clear()
        self.store.ensure_groups(settings.groups, settings.initially_enabled)
        log.info('settings reloaded')

    def tick(self):
        self.reload_settings()
        if self.paused() or not in_duty(self.settings):
            return
        groups = self.enabled_groups()
        if not groups:
            return
        # Collect additions before sending; outbound fairness is handled by the
        # persistent global queue, not by draining whichever group is open.
        pending = {r['group_name'] for r in self.store.all(
            "SELECT DISTINCT group_name FROM questions WHERE status IN ('ANSWERED','SENDING','NEEDS_CONTEXT') "
            "OR (ack_state='DUE' AND status IN ('CLASSIFIED','ANSWERING','ANSWERED'))")}
        groups.sort(key=lambda g: (g['name'] not in pending, g['name'] != self.current_group))
        for group in groups:
            if self.stop.is_set() or self.paused():
                return
            self.heartbeat()
            self.store.activity('window', f'读取 {group["name"]} 的新消息', group['name'])
            try:
                self.visit(group['name'])
            except (WeComUnavailable, NavigationError, ValueError, OSError) as error:
                self._group_failed(group, error)
            else:
                self.store.run("UPDATE groups SET last_ok_at=?, last_error=NULL, error_count=0, retry_at=0 WHERE name=?",
                               (now_iso(), group['name']))
        self.schedule_model_work()
        from .delivery_queue import next_job
        enabled = {g['name']: g for g in self.enabled_groups()}
        job = next_job(self.store, self.settings, enabled)
        if job and not self.stop.is_set() and not self.paused():
            self.store.activity('window', f'发送：{job["group"]} #{job["row"]["id"]} {job["row"]["student"]} 的'
                                + ('“收到”' if job['kind'] == 'ack' else f'回答第 {(job["row"]["sent_segments"] or 0) + 1} 段'),
                                job['group'], job['row']['id'])
            try:
                self.send_due(job['group'], job=job)
            except (WeComUnavailable, NavigationError, ValueError, OSError) as error:
                self._group_failed(enabled[job['group']], error)
            # Other groups may already be ready. Wake promptly, but retain the
            # configured per-group paragraph interval in the persistent queue.
            if next_job(self.store, self.settings, {g['name'] for g in self.enabled_groups()}):
                self.wake.set()
        self.store.activity('window', '本轮完成，等待下一轮')

    def _group_failed(self, group, error):
        count = group['error_count'] + 1
        delay = min(300, 10 * 2 ** min(count - 1, 5))
        self.store.run('UPDATE groups SET last_error=?, error_count=?, retry_at=? WHERE name=?',
                       (str(error)[:300], count, time.time() + delay, group['name']))
        self.store.event('WARN', f'{group["name"]}：{error}，{delay} 秒后重试', group=group['name'])
        log.warning('%s failed: %s', group['name'], error)
        if isinstance(error, WeComUnavailable):
            self.window.handle = None

    # ---- navigation ------------------------------------------------------
    def capture(self):
        frame = self.window.capture()
        layout = vision.detect_layout(frame.image)
        return frame, layout

    def title_matches(self, title, name):
        a, b = vision.norm_name(title), vision.norm_name(name)
        if not a or not b:
            return False
        if a == b:
            return True
        # OCR may drop or misread a character; accept only if clearly closest.
        others = [vision.norm_name(g) for g in self.settings.groups if vision.norm_name(g) != b]
        score = vision.similar(a, b)
        return score >= 0.85 and all(vision.similar(a, o) < score - 0.05 for o in others)

    def open_group(self, name):
        frame, layout = self.capture()
        if self.title_matches(vision.read_title(frame.image, layout), name):
            self.current_group = name
            return frame, layout
        target = vision.norm_name(name)
        entries = vision.sidebar_entries(frame.image, layout)
        merged = []
        for text, point, origin in sorted(entries, key=lambda e: (e[2][1] // 10, e[2][0])):
            if merged and abs(origin[1] - merged[-1][2][1]) <= 6 and origin[0] - merged[-1][3] < 60:
                merged[-1] = (merged[-1][0] + text, merged[-1][1], merged[-1][2], origin[0] + 40)
            else:
                merged.append((text, point, origin, origin[0] + 40))
        options = []
        for text, point, origin, _ in merged:
            key = vision.norm_name(text.replace('...', '').replace('…', ''))
            if len(key) >= 2 and (target.startswith(key) or key == target):
                options.append((-len(key), point))
        for _, point in sorted(options)[:4]:
            self.window.click(frame, point)
            time.sleep(0.6)
            frame, layout = self.capture()
            if self.title_matches(vision.read_title(frame.image, layout), name):
                self.current_group = name
                return frame, layout
        # Fall back to the search box: type the name and open the top result.
        self.window.click(frame, vision.search_box_point(frame.image, layout))
        self.window.type_text(name)
        time.sleep(1.2)
        self.window.key('enter')
        time.sleep(1.0)
        frame, layout = self.capture()
        if self.title_matches(vision.read_title(frame.image, layout), name):
            self.current_group = name
            return frame, layout
        self.window.key('escape')
        self.current_group = None
        raise NavigationError(f'GROUP_NOT_FOUND:{name}')

    # ---- reading ---------------------------------------------------------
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
        key = vision.norm_name(sender)
        best = max(known, key=lambda k: vision.similar(vision.norm_name(k), key), default=None)
        if best and vision.similar(vision.norm_name(best), key) >= (0.5 if uncertain else 0.6) and \
                abs(len(best) - len(sender)) <= (1 if uncertain else 0):
            return best
        if not uncertain:
            self.remember_sender(group, sender)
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
        return a == b or (min(len(a), len(b)) >= 6 and vision.similar(a, b) >= 0.88)

    def read_view(self, group, frame, layout):
        """New messages since the last visit, scrolling back if needed."""
        visible = [m for m in vision.parse_chat(frame.image, layout) if not m.cut]
        record = self.store.one('SELECT initialized,error_count FROM groups WHERE name=?', (group,))
        tail = self.store.all("SELECT * FROM messages WHERE group_name=? AND role<>'context' ORDER BY id DESC LIMIT ?",
                              (group, 600))
        if not record['initialized'] or not any(row['side'] != 'center' for row in tail):
            # Nothing recorded yet (e.g. one long reply filled the view): keep the
            # first-read rule so old student messages are not mistaken for new ones.
            return visible, True
        anchor = self._anchor(visible, tail)
        pages = 0
        scrolled = False
        # Retry farther back after a failed sync, without treating that failure
        # as a first visit. Keep the durable message boundary until recovered.
        page_limit = min(60, 10 + 10 * int(record.get('error_count') or 0))
        try:
            while anchor is None and visible and pages < page_limit:
                # More than a screen arrived since the last visit: page back.
                self.heartbeat()
                self.store.activity('window', f'{group}：没找到上次读到的位置，往回翻第 {pages + 1} 页（最多 {page_limit} 页）', group)
                x0, y0, x1, y1 = layout.chat
                self.window.scroll(frame, ((x0 + x1) // 2, (y0 + y1) // 2), 5)
                scrolled = True
                pages += 1
                frame, layout = self.capture()
                older = [m for m in vision.parse_chat(frame.image, layout) if not m.cut]
                if not older:
                    break
                joined = self._join(older, visible)
                if len(joined) == len(visible) and all(
                        self._same(a, _row(b)) for a, b in zip(joined, visible)):
                    break
                visible = joined
                anchor = self._anchor(visible, tail)
        finally:
            # A capture/OCR failure must not leave the next visit at an old page.
            if scrolled:
                x0, y0, x1, y1 = layout.chat
                self.window.scroll(frame, ((x0 + x1) // 2, (y0 + y1) // 2), -max(60, pages * 5 + 10))
        if anchor is None:
            # An initialized group already has a durable read boundary. Falling
            # back to first-read here re-enqueued whole old conversations.
            # Raise before ingest/_last_view so the normal group retry can read
            # the same pixels again and continue looking farther back.
            if int(record.get('error_count') or 0) >= 3:
                # Searched at growing depth three times. A recalled message or a
                # duplicated record can make the boundary unfindable; staying
                # deaf forever is worse than the first-read rule, which only
                # takes student messages after the last teacher reply.
                self.store.event('WARN', f'{group}：连续多次没找到已读位置（最后一次查了 {pages} 页），'
                                         '改按首次读取规则继续：只处理最后一次老师回复之后的学生消息', group=group)
                return visible, True
            raise NavigationError(f'正在重新定位已读消息（已查找 {pages} 页），保留原读取位置并自动重试')
        return visible[anchor + 1:], False

    def _join(self, older, newer):
        """Concatenate two overlapping pages, keeping repeated content (re-sent photos)."""
        for k in range(min(len(older), len(newer)), 0, -1):
            if all(self._same(older[len(older) - k + t], _row(newer[t])) for t in range(k)):
                return older + newer[k:]
        return older + newer

    def _anchor(self, visible, tail):
        """Locate the end of the recorded sequence, not its last text bubble.

        A matching text followed by recorded photos advances over those photos
        as one sequence. Photos/short replies alone are not content dedup keys.
        Centered clock/recall UI can appear or disappear between captures, so it
        corroborates context but never becomes the required read boundary.
        """
        stored = [row for row in reversed(tail) if row['side'] != 'center']
        current = [(i, message) for i, message in enumerate(visible) if message.side != 'center']
        if not stored or not current:
            return None

        def search(stored):
            candidates = []
            for end, (_, message) in enumerate(current):
                if not self._same(message, stored[-1]):
                    continue
                run = 1
                while run <= end and run < len(stored) and self._same(current[end - run][1], stored[-1 - run]):
                    run += 1
                has_text = any(row['kind'] == 'text' for row in stored[-run:])
                long_text = (message.kind == 'text' and len(message.fingerprint or '') >= 15
                             and sum(self._same(message, row) for row in stored) == 1)
                first_content = len(stored) == 1 and end == 0 and message.fingerprint == stored[-1]['fingerprint']
                # A multi-photo run is useful when its leading text is above the
                # viewport; a lone matching photo is deliberately insufficient.
                if long_text or run >= 2 or first_content:
                    candidates.append((run, has_text, -end, current[end][0]))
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
        anchor = max(candidates)[3]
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
        return anchor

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
                for message in vision.parse_chat(frame.image, layout):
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

    def visit(self, group):
        frame, layout = self.open_group(group)
        if not self.title_matches(vision.read_title(frame.image, layout), group):
            raise NavigationError('GROUP_CHANGED_WHILE_READING')
        # Unchanged chat pixels mean nothing new: skip the OCR pass.
        signature = vision.digest(frame.image.crop(layout.chat).convert('L').resize((128, 128)).tobytes().hex())
        group_state = self.store.one('SELECT initialized FROM groups WHERE name=?', (group,))
        if self._last_view.get(group) == signature and group_state and group_state['initialized']:
            return
        new, first = self.read_view(group, frame, layout)
        self.ingest(group, new, first)
        self._last_view[group] = signature
        for row in self.store.all("SELECT * FROM questions WHERE group_name=? AND status='NEEDS_CONTEXT' ORDER BY id", (group,)):
            self.fill_context(group, row)
            self._last_view.pop(group, None)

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
        if first:
            for index, message in enumerate(new):
                if message.side == 'right' or (message.side == 'left' and self.is_staff(message.sender)):
                    last_reply = index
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
                if role == 'student' and first and any(self._same(message, earlier) for earlier in self.store.all(
                        "SELECT kind, side, sender, fingerprint FROM messages WHERE group_name=? AND role='student' "
                        "AND question_id IS NOT NULL ORDER BY id DESC LIMIT 300", (group,))):
                    # A fallback first read can show messages already recorded;
                    # keep them out of the questions instead of re-asking them.
                    role = 'old'
            image_path = None
            text = message.text
            question_id = None
            if role == 'student':
                if message.kind == 'image':
                    text, image_path = read_picture(message.thumb, self.settings.wecom_cache_root,
                                                    self.settings.image_lookback_hours)
                question_id = self._attach(group, sender, message.kind, text)
            elif role in ('human', 'staff') and message.kind == 'text':
                self._human_reply(group, message.text)
            quote = message.extra.get('quote')
            cursor = self.store.run('INSERT INTO messages(group_name,side,sender,kind,fingerprint,text,image_path,role,question_id,seen_at,quote) '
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
            self.store.event('INFO', f'{group}：首次读取，记录了当前画面的 {len(new)} 条消息', group=group)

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
        if row['status'] != 'COLLECTING':
            self.store.run("UPDATE questions SET status='COLLECTING', kind=NULL, targets=NULL, reason=NULL, answer=NULL, plan=NULL, "
                           "summary=NULL, check_note=NULL, search_result=NULL, intent_result=NULL, context_plan=NULL, "
                           "sent_segments=0, context_searched=0, attempts=0, "
                           "next_try_at=0, last_error=NULL WHERE id=?", (row['id'],))
            self.store.event('INFO', f'{group}：{student} 又补充了消息，并进同一道题重新作答', row['id'], group)
        self.store.run('UPDATE questions SET updated_at=? WHERE id=?', (moment, row['id']))
        return row['id']

    def _human_reply(self, group, text):
        key = vision.norm_name(text)
        for row in self.store.all("SELECT id, student FROM questions WHERE group_name=? AND status IN "
                                  "('COLLECTING','READY','CLASSIFIED')", (group,)):
            if vision.norm_name(row['student']) and vision.norm_name(row['student']) in key:
                self.store.run("UPDATE questions SET status='HUMAN' WHERE id=?", (row['id'],))
                self.store.event('INFO', f'{group}：{row["student"]} 的问题已有老师回复，跳过', row['id'], group)

    # ---- model work --------------------------------------------------------
    def _resolve_quotes(self, row, parts):
        """Turn each quoted reply into plain words the models can follow.

        WeCom shows only the start of the quoted message. Find the full message:
        one of our answers (by a long shared stretch of text) or an earlier
        student message (by sender and text). The part's text becomes the
        student's reply plus the full quoted content; the quoted question's id
        is returned so its whole exchange joins the conversation.
        """
        linked = []
        for part in parts:
            try:
                quote = json.loads(part.get('quote') or 'null')
            except ValueError:
                quote = None
            if not quote:
                continue
            shown = vision.text_key(quote.get('text') or '').rstrip('.')
            full, source, qid = quote.get('text') or '', '', None
            best = 0
            for answered in self.store.all("SELECT id, answer FROM questions WHERE group_name=? AND answer IS NOT NULL "
                                           "AND id<? ORDER BY id DESC LIMIT 200", (row['group_name'], row['id'])):
                run = vision.shared_run(shown[:60], vision.text_key(answered['answer']))
                if run > best and run >= min(12, max(4, len(shown) - 2)):
                    best, qid, source = run, answered['id'], 'answer'
                    # The quoted paragraph = the paragraph of that answer containing it.
                    for paragraph in segments(answered['answer'], 100000):
                        if vision.shared_run(shown[:40], vision.text_key(paragraph)) >= min(12, max(4, len(shown) - 2)):
                            full = paragraph
                            break
            if not qid and shown:
                sender = quote.get('sender') or ''
                for earlier in self.store.all("SELECT question_id, sender, text FROM messages WHERE group_name=? AND side='left' "
                                              "AND kind='text' AND id<? ORDER BY id DESC LIMIT 300", (row['group_name'], part['id'])):
                    if vision.shared_run(shown[:40], vision.text_key(earlier['text'] or '')) >= min(10, max(4, len(shown) - 2)) \
                            and (not sender or vision.similar(vision.norm_name(sender), vision.norm_name(earlier['sender'] or '')) >= 0.6):
                        full, source, qid = earlier['text'], 'message', earlier['question_id']
                        break
            who = quote.get('sender') or '某人'
            what = '老师之前的讲解' if source == 'answer' else f'{who} 之前的消息'
            part['text'] = (f'{part.get("text") or ""}\n（这条是引用回复：学生引用了{what}，被引用的原文是：「{full[:2000]}」。'
                            '学生这次的话针对的就是这段内容。）')
            part['quoted'] = dict(sender=who, text=full, source=source or 'unresolved', question_id=qid)
            if qid:
                linked.append(qid)
        return linked

    def question_payload(self, row):
        parts = self.store.all("SELECT id, question_id, kind, text, role, image_path, quote FROM messages WHERE question_id=? "
                               "ORDER BY (role='context') DESC, id", (row['id'],))
        quoted_ids = self._resolve_quotes(row, parts)
        # The student's last exchanges in this group, in full: a follow-up such
        # as "那41题呢" only makes sense with the earlier photos and answer.
        since = (datetime.now().astimezone() - timedelta(hours=24)).isoformat(timespec='seconds')
        history = self.store.all("SELECT id, answer, summary, kind, targets, plan, context_plan, status, created_at FROM questions WHERE group_name=? "
                                 "AND student=? AND id<? "
                                 "AND created_at>=? ORDER BY id DESC LIMIT 50",
                                 (row['group_name'], row['student'], row['id'], since))
        # A quoted exchange joins the conversation even if it is older than 24 h
        # or was another student's question.
        have = {item['id'] for item in history}
        for qid in quoted_ids:
            if qid not in have and qid != row['id']:
                extra = self.store.one("SELECT id, answer, summary, kind, targets, plan, context_plan, status, created_at "
                                       "FROM questions WHERE id=?", (qid,))
                if extra:
                    history.append(extra)
        history.sort(key=lambda item: item['id'], reverse=True)
        items = []
        for item in reversed(history):
            asked = self.store.all('SELECT id, question_id, kind, text, image_path FROM messages WHERE question_id=? ORDER BY id', (item['id'],))
            items.append(dict(id=item['id'], parts=asked, answer=item['answer'] or '', summary=item['summary'] or '',
                              kind=item['kind'] or '', targets=item['targets'] or '', status=item['status'],
                              at=item['created_at'] or '', plan=item['plan'] or '', context_plan=item['context_plan'] or ''))
        pictures = [p for turn in items for p in turn['parts'] if p['kind'] == 'image']
        pictures += [p for p in parts if p['kind'] == 'image']
        context = {}
        try:
            context = json.loads(row.get('context_plan') or '{}')
        except (TypeError, ValueError):
            pass
        # Keep the exact image numbering from planning during retries/restarts.
        if context.get('catalog_ids'):
            known = {p['id']: p for p in pictures}
            pictures = []
            for mid in context['catalog_ids']:
                part = known.get(mid) or self.store.one(
                    "SELECT m.id,m.question_id,m.kind,m.text,m.image_path FROM messages m JOIN questions q ON q.id=m.question_id "
                    "WHERE m.id=? AND q.group_name=? AND q.student=? AND q.id<=? AND m.kind='image'",
                    (mid, row['group_name'], row['student'], row['id']))
                if part:
                    pictures.append(part)
        for number, part in enumerate(pictures, 1):
            part['image_number'] = number
        return dict(id=row['id'], student=row['student'], parts=parts, history=items,
                    image_catalog=pictures, context_plan=context)

    def schedule_model_work(self):
        settle = time.time() - self.settings.settle_seconds
        self.store.run("UPDATE questions SET status='READY' WHERE status='COLLECTING' AND updated_at<=?", (settle,))
        moment = time.time()
        for row in self.store.all("SELECT * FROM questions WHERE status IN ('READY','CLASSIFIED') AND next_try_at<=? "
                                  "ORDER BY id", (moment,)):
            # One conversation per student: a follow-up waits for the earlier
            # answer, so it can continue from it instead of starting over.
            if self.store.one("SELECT 1 FROM questions WHERE group_name=? AND student=? AND id<? AND status IN "
                              "('READY','CLASSIFYING','NEEDS_CONTEXT','CLASSIFIED','ANSWERING') LIMIT 1",
                              (row['group_name'], row['student'], row['id'])):
                continue
            with self.inflight_lock:
                if row['id'] in self.inflight:
                    continue
                self.inflight.add(row['id'])
            self.pool.submit(self._model_job, row['id'])

    def _model_job(self, question_id):
        try:
            row = self.store.one('SELECT * FROM questions WHERE id=?', (question_id,))
            if not row or row['status'] not in ('READY', 'CLASSIFIED'):
                return
            payload = self.question_payload(row)
            # Every write below is conditional on the status it expects: if the
            # student added messages meanwhile, the question went back to
            # COLLECTING and this (now stale) result is simply dropped.
            if row['status'] == 'READY':
                if not self.store.run("UPDATE questions SET status='CLASSIFYING' WHERE id=? AND status='READY'",
                                      (question_id,)).rowcount:
                    return
                if self.settings.local_intent_enabled:
                    from .local_intent import classify
                    self.store.activity(f'model:{question_id}', f'本地模型判断消息意图（{self.settings.local_model}）', row['group_name'], question_id)
                    started = time.time()
                    try:
                        previous = json.loads(row.get('intent_result') or '{}')
                        intent = classify(payload, self.settings, previous)
                    except Exception as error:
                        if not self.settings.local_model_fallback:
                            raise
                        intent = dict(action='PLAN', fallback=True, error=str(error), model=self.settings.local_model)
                        self.store.event('WARN', f'题目 #{question_id}：本地意图判断不可用，按设置交 DeepSeek 判断（{error}）', question_id)
                    if not self.store.run("UPDATE questions SET intent_result=? WHERE id=? AND status='CLASSIFYING' AND updated_at=?",
                                          (json.dumps(intent, ensure_ascii=False), question_id, row['updated_at'])).rowcount:
                        return
                    payload['intent'] = intent
                    self.store.event('INFO', f'本地意图判断：{intent.get("label") or intent.get("action")}'
                                     f'（{round(time.time() - started)} 秒' + ('，已改交 DeepSeek' if intent.get('fallback') else '') + '）',
                                     question_id, row['group_name'])
                    if intent['action'] == 'IGNORE':
                        self.store.run("UPDATE questions SET status='IGNORED',reason=? WHERE id=? AND status='CLASSIFYING' AND updated_at=?",
                                       (intent['label'], question_id, row['updated_at']))
                        return
                self.store.activity(f'model:{question_id}', f'DeepSeek 判断题型、拆讲解任务（{self.settings.classify_model}）', row['group_name'], question_id)
                started = time.time()
                verdict = self.brain.classify(payload)
                if not verdict['needs_answer']:
                    self.store.event('INFO', f'DeepSeek 判断不需要讲解：{verdict.get("reason") or ""}', question_id, row['group_name'])
                    self.store.run("UPDATE questions SET status='IGNORED', reason=? WHERE id=? AND status='CLASSIFYING'",
                                   (verdict['reason'], question_id))
                    return
                ack = 'DUE' if self.settings.ack_text else 'SKIPPED'
                tasks = verdict.get('tasks') or []
                context = verdict.get('context_plan') or {}
                context['catalog_ids'] = [p['id'] for p in payload['image_catalog']]
                payload['context_plan'] = context
                if not self.store.run("UPDATE questions SET status='CLASSIFIED', kind=?, targets=?, reason=?, plan=?, "
                                      "context_plan=?, "
                                      "ack_state=CASE WHEN ack_state IN ('SENT','FAILED') THEN ack_state ELSE ? END "
                                      "WHERE id=? AND status='CLASSIFYING'",
                                      (verdict['type'], verdict['targets'], verdict['reason'],
                                       json.dumps(tasks, ensure_ascii=False), json.dumps(context, ensure_ascii=False), ack, question_id)).rowcount:
                    return
                plan = '；'.join(f'{t["type"]} {t["targets"]}' for t in tasks)
                self.store.event('INFO', f'{row["group_name"]}：{row["student"]} 问的是{verdict["type"]}（{verdict["targets"]}）'
                                 + (f'，拆成 {len(tasks)} 个讲解任务：{plan}' if len(tasks) > 1 else '')
                                 + f'（{round(time.time() - started)} 秒）', question_id, row['group_name'])
                if verdict.get('context_missing') and not row['context_searched']:
                    # The window thread scrolls back for the student's earlier
                    # photos, then hands the question back here to answer.
                    self.store.run("UPDATE questions SET status='NEEDS_CONTEXT' WHERE id=? AND status='CLASSIFIED'",
                                   (question_id,))
                    self.store.event('INFO', f'{row["group_name"]}：{row["student"]} 的问题缺少题面，往前翻聊天记录补语境', question_id, row['group_name'])
                    self.wake.set()
                    return
                self.wake.set()
                row = self.store.one('SELECT * FROM questions WHERE id=?', (question_id,))
            if not self.store.run("UPDATE questions SET status='ANSWERING' WHERE id=? AND status='CLASSIFIED'",
                                  (question_id,)).rowcount:
                return
            started = time.time()
            body, summary = self._answer_by_plan(question_id, row, payload)
            if body is None:
                return   # reset while answering: the student added more
            checks = payload.get('_task_checks') or []
            if checks:
                consistent = all(c['note'].startswith(('一致', '无题号答案')) for c in checks)
                note = ('一致（逐篇核对）：' if consistent else '需核对（逐篇）：') + '；'.join(
                    f'{c["material"]}：{c["note"]}' for c in checks)
            else:
                note = check_summary(body, summary)
            if not self.store.run("UPDATE questions SET status='ANSWERED', answer=?, summary=?, check_note=?, sent_segments=0, "
                                  "last_error=NULL WHERE id=? AND status='ANSWERING'",
                                  (body, summary, note, question_id)).rowcount:
                return   # the student added more while we were writing: it will be answered as a whole
            parts = len(segments(body, self.settings.max_message_chars))
            self.store.event('INFO', f'{row["group_name"]}：{row["student"]} 的回答已生成（{len(body)} 字，{parts} 段，'
                                     f'用时 {round(time.time() - started)} 秒；核对：{note}）', question_id, row['group_name'])
            self.wake.set()
        except Exception as error:
            self._retry_later(question_id, error)
        finally:
            self.store.activity_done(f'model:{question_id}')
            with self.inflight_lock:
                self.inflight.discard(question_id)

    def _answer_by_plan(self, question_id, row, payload):
        """Answer task by task (one passage / question type each), then join.

        Each task uses its own skill and keeps its own closing summary, which is
        held back; the joined summaries form the check item.
        """
        try:
            tasks = json.loads(row['plan']) if row['plan'] else []
        except ValueError:
            tasks = []
        kind, targets = row['kind'] or '其他英语问题', row['targets'] or '全部'
        if len(tasks) <= 1:
            # One task: keep the type decided on the whole material.
            task = dict(tasks[0], type=kind) if tasks else dict(type=kind, targets=targets, images=[], focus='')
            tasks = [task]
        bodies, summaries = [], []
        payload['_task_checks'] = []
        if self.settings.zyb_enabled and any(t['type'] in OBJECTIVE for t in tasks):
            from .search import enrich
            wanted = {i for t in tasks if t['type'] in OBJECTIVE for i in t.get('images', [])}
            context_plan = payload.get('context_plan') or {}
            if context_plan.get('scope') in ('all_batch', 'remaining_batch'):
                wanted.update(p['image_number'] for p in payload.get('image_catalog', [])
                              if p.get('question_id') in context_plan.get('source_question_ids', []))
            self.store.activity(f'model:{question_id}', f'作业帮搜原题（{len(wanted) or "全部"} 张图），搜不到就去手写', row['group_name'], question_id)
            payload, result = enrich(payload, self.settings, self.brain, picture_numbers=wanted)
            if not self.store.run("UPDATE questions SET search_result=? WHERE id=? AND status='ANSWERING'",
                                  (json.dumps(result, ensure_ascii=False), question_id)).rowcount:
                return None, None
            self.store.event('INFO', f'{row["group_name"]}：作业帮搜题 {result["note"]}', question_id, row['group_name'])
            if payload.get('cleaned_images') and context_plan.get('scope') in ('all_batch', 'remaining_batch'):
                # Erasure may recover a passage absent from the original OCR.
                # Revisit the complete batch before generating any answers.
                verdict = self.brain.classify(payload)
                if verdict.get('tasks'):
                    tasks = verdict['tasks']
                    payload['context_plan'] = dict(verdict['context_plan'],
                                                   catalog_ids=context_plan.get('catalog_ids', []))
                    if not self.store.run("UPDATE questions SET plan=?, context_plan=? WHERE id=? AND status='ANSWERING' AND updated_at=?",
                                          (json.dumps(tasks, ensure_ascii=False), json.dumps(payload['context_plan'], ensure_ascii=False),
                                           question_id, row['updated_at'])).rowcount:
                        return None, None
        for index, task in enumerate(tasks, 1):
            current = self.store.one('SELECT status FROM questions WHERE id=?', (question_id,))
            if not current or current['status'] != 'ANSWERING':
                return None, None
            self.store.activity(f'model:{question_id}', f'DeepSeek 作答：任务 {index}/{len(tasks)}，{task["type"]} 第 {task["targets"]} 题'
                                f'（{self.settings.answer_model}）', row['group_name'], question_id)
            task_started = time.time()
            text = self.brain.answer(payload, task['type'], task['targets'], task=task, part=(index, len(tasks)))
            self.store.event('INFO', f'任务 {index}/{len(tasks)} 作答完成：{task["type"]} 第 {task["targets"]} 题'
                                     f'（{round(time.time() - task_started)} 秒）', question_id, row['group_name'])
            body, summary = split_summary(text)
            payload['_task_checks'].append(dict(material=task.get('material') or f'任务{index}',
                                                note=check_summary(body, summary)))
            if body:
                bodies.append(body)
            if summary:
                material = task.get('material')
                summaries.append(f'【{material}】{summary}' if material and len(tasks) > 1 and summary.strip(' 。.') not in ('无', '無') else summary)
            current = self.store.one('SELECT status FROM questions WHERE id=?', (question_id,))
            if not current or current['status'] != 'ANSWERING':
                return None, None
        real = [s for s in summaries if s.strip(' 。.') not in ('无', '無')]
        summary = '；'.join(real) if real else ('无' if summaries else '')
        return '\n\n'.join(bodies), summary

    def _retry_later(self, question_id, error):
        row = self.store.one('SELECT * FROM questions WHERE id=?', (question_id,))
        if not row:
            return
        attempts = row['attempts'] + 1
        back = {'CLASSIFYING': 'READY', 'ANSWERING': 'CLASSIFIED'}.get(row['status'], row['status'])
        permanent = isinstance(error, ModelError) and str(error) in ('DEEPSEEK_API_KEY_MISSING', 'HTTP_401', 'HTTP_402')
        delay = 120 if permanent else min(1800, 30 * 2 ** min(attempts, 6))
        status = 'FAILED' if attempts >= self.settings.max_attempts and not permanent else back
        self.store.run('UPDATE questions SET status=?, attempts=?, next_try_at=?, last_error=? WHERE id=?',
                       (status, attempts if not permanent else row['attempts'], time.time() + delay, str(error)[:300], question_id))
        self.store.event('WARN', f'题目 #{question_id}：{error}，{delay} 秒后重试', question_id)
        log.warning('question %s failed: %r', question_id, error)

    # ---- sending -------------------------------------------------------------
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
        parts = segments(row['answer'] or '', self.settings.max_message_chars) if kind == 'answer' else []
        if kind == 'answer' and done >= len(parts):
            self._mark_sent(row)
            yielded(self.store, group)
            return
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
        deadline = time.time() + seconds
        while True:
            frame, layout = self.capture()
            draft, send_point = vision.composer_state(frame.image, layout)
            if bool(draft) == want_text or time.time() >= deadline:
                return frame, layout, draft, send_point
            time.sleep(0.5)

    def send_text(self, group, body):
        body = body[: self.settings.max_message_chars]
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


_LOOKALIKE = str.maketrans({'l': 'i', '1': 'i', '|': 'i', '!': 'i', '0': 'o'})


def _plain(fingerprint):
    return (fingerprint or '').translate(_LOOKALIKE)


def _row(message):
    return dict(kind=message.kind, side=message.side, sender=message.sender, fingerprint=message.fingerprint)
