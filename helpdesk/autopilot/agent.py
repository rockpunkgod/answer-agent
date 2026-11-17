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
            self.wake.wait(self.settings.poll_seconds)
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
        # Visit groups with something to send first, then the rest round-robin.
        pending = {r['group_name'] for r in self.store.all(
            "SELECT DISTINCT group_name FROM questions WHERE status IN ('ANSWERED','SENDING','NEEDS_CONTEXT') "
            "OR (ack_state='DUE' AND status IN ('CLASSIFIED','ANSWERING','ANSWERED'))")}
        groups.sort(key=lambda g: (g['name'] not in pending, g['name'] != self.current_group))
        for group in groups:
            if self.stop.is_set() or self.paused():
                return
            self.heartbeat()
            try:
                self.visit(group['name'])
            except (WeComUnavailable, NavigationError, ValueError, OSError) as error:
                self._group_failed(group, error)
            else:
                self.store.run("UPDATE groups SET last_ok_at=?, last_error=NULL, error_count=0, retry_at=0 WHERE name=?",
                               (now_iso(), group['name']))
        self.schedule_model_work()

    def _group_failed(self, group, error):
        count = group['error_count'] + 1
        delay = min(300, 10 * 2 ** min(count - 1, 5))
        self.store.run('UPDATE groups SET last_error=?, error_count=?, retry_at=? WHERE name=?',
                       (str(error)[:300], count, time.time() + delay, group['name']))
        self.store.event('WARN', f'{group["name"]}：{error}，{delay} 秒后重试')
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
        if message.kind == 'image':
            return vision.hamming(message.fingerprint, row['fingerprint']) <= 40
        a, b = message.fingerprint, row['fingerprint'] or ''
        return a == b or (min(len(a), len(b)) >= 6 and vision.similar(a, b) >= 0.88)

    def read_view(self, group, frame, layout):
        """New messages since the last visit, scrolling back if needed."""
        visible = [m for m in vision.parse_chat(frame.image, layout) if not m.cut]
        record = self.store.one('SELECT initialized FROM groups WHERE name=?', (group,))
        tail = self.store.all("SELECT * FROM messages WHERE group_name=? AND role<>'context' ORDER BY id DESC LIMIT ?",
                              (group, len(visible) + 30))
        if not record['initialized'] or not tail:
            # Nothing recorded yet (e.g. one long reply filled the view): keep the
            # first-read rule so old student messages are not mistaken for new ones.
            return visible, True
        anchor = self._anchor(visible, tail)
        pages = 0
        scrolled = False
        while anchor is None and visible and pages < 10:
            # More than a screen arrived since the last visit: page back.
            x0, y0, x1, y1 = layout.chat
            self.window.scroll(frame, ((x0 + x1) // 2, (y0 + y1) // 2), 5)
            scrolled = True
            pages += 1
            frame, layout = self.capture()
            older = [m for m in vision.parse_chat(frame.image, layout) if not m.cut]
            if not older:
                break
            visible = self._join(older, visible)
            anchor = self._anchor(visible, tail)
        if scrolled:
            x0, y0, x1, y1 = layout.chat
            self.window.scroll(frame, ((x0 + x1) // 2, (y0 + y1) // 2), -60)
        if anchor is None:
            # Could not find where we left off: the first-read rule is the safe
            # fallback (only student messages after the last reply count).
            return visible, True
        return visible[anchor + 1:], False

    def _join(self, older, newer):
        """Concatenate two overlapping pages, keeping repeated content (re-sent photos)."""
        for k in range(min(len(older), len(newer)), 0, -1):
            if all(self._same(older[len(older) - k + t], _row(newer[t])) for t in range(k)):
                return older + newer[k:]
        return older + newer

    def _anchor(self, visible, tail):
        """Position in `visible` of the newest message already recorded.

        Only text anchors: students re-send the same photos, so a matching photo
        says nothing about what is new. A short or repeated text (an identical
        “收到”) must also line up with the message recorded just before it.
        """
        stored = list(reversed(tail))
        last = len(stored) - 1
        for back in range(min(4, len(stored))):
            i = last - back
            row = stored[i]
            if row['kind'] != 'text':
                continue
            for j in range(len(visible) - 1, -1, -1):
                if not self._same(visible[j], row):
                    continue
                run = 1
                while j - run >= 0 and i - run >= 0 and self._same(visible[j - run], stored[i - run]):
                    run += 1
                if run >= 2 or j == 0 or len(row['fingerprint'] or '') >= 15:
                    return j
        return None

    def fill_context(self, group, row):
        """Scroll back for the student's earlier photos and words, attach them, answer.

        If nothing turns up the question is answered anyway; the answer spec
        then has DeepSeek ask the student to send the question again.
        """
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
        self.store.run("UPDATE questions SET status='CLASSIFIED', context_searched=1 WHERE id=?", (row['id'],))
        if found:
            self.store.event('INFO', f'{group}：往前为 {student} 找到 {images} 张图片、{len(found) - images} 条文字，补进题面')
        else:
            self.store.event('WARN', f'{group}：往前没找到 {student} 这道题的题面，将请学生补发')
        self.wake.set()

    def visit(self, group):
        frame, layout = self.open_group(group)
        self.send_due(group, frame, layout)
        frame, layout = self.capture()
        if not self.title_matches(vision.read_title(frame.image, layout), group):
            raise NavigationError('GROUP_CHANGED_WHILE_READING')
        # Unchanged chat pixels mean nothing new: skip the OCR pass.
        signature = vision.digest(frame.image.crop(layout.chat).convert('L').resize((128, 128)).tobytes().hex())
        if self._last_view.get(group) == signature:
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
            cursor = self.store.run('INSERT INTO messages(group_name,side,sender,kind,fingerprint,text,image_path,role,question_id,seen_at) '
                                    'VALUES(?,?,?,?,?,?,?,?,?,?)',
                                    (group, message.side, sender, message.kind, message.fingerprint, text, image_path, role,
                                     question_id, now_iso()))
            if message.kind == 'image' and message.thumb is not None and role == 'student':
                try:
                    message.thumb.save(self.settings.thumbs_dir / f'{cursor.lastrowid}.png')
                except OSError:
                    pass
        if first:
            self.store.run('UPDATE groups SET initialized=1 WHERE name=?', (group,))
            self.store.event('INFO', f'{group}：首次读取，记录了当前画面的 {len(new)} 条消息')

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
            self.store.event('INFO', f'{group}：{student} 发来新消息')
            return cur.lastrowid
        if row['status'] != 'COLLECTING':
            self.store.run("UPDATE questions SET status='COLLECTING', kind=NULL, targets=NULL, reason=NULL, answer=NULL, plan=NULL, "
                           "summary=NULL, check_note=NULL, search_result=NULL, sent_segments=0, context_searched=0, attempts=0, "
                           "next_try_at=0, last_error=NULL WHERE id=?", (row['id'],))
            self.store.event('INFO', f'{group}：{student} 又补充了消息，并进同一道题重新作答')
        self.store.run('UPDATE questions SET updated_at=? WHERE id=?', (moment, row['id']))
        return row['id']

    def _human_reply(self, group, text):
        key = vision.norm_name(text)
        for row in self.store.all("SELECT id, student FROM questions WHERE group_name=? AND status IN "
                                  "('COLLECTING','READY','CLASSIFIED')", (group,)):
            if vision.norm_name(row['student']) and vision.norm_name(row['student']) in key:
                self.store.run("UPDATE questions SET status='HUMAN' WHERE id=?", (row['id'],))
                self.store.event('INFO', f'{group}：{row["student"]} 的问题已有老师回复，跳过')

    # ---- model work --------------------------------------------------------
    def question_payload(self, row):
        parts = self.store.all("SELECT kind, text, role, image_path FROM messages WHERE question_id=? ORDER BY (role='context') DESC, id",
                               (row['id'],))
        # The student's last exchanges in this group, in full: a follow-up such
        # as "那41题呢" only makes sense with the earlier photos and answer.
        since = (datetime.now().astimezone() - timedelta(hours=24)).isoformat(timespec='seconds')
        history = self.store.all("SELECT id, answer, summary, kind, created_at FROM questions WHERE group_name=? "
                                 "AND student=? AND status IN ('SENT','HUMAN','ANSWERED','SENDING') AND id<? "
                                 "AND created_at>=? ORDER BY id DESC LIMIT 6",
                                 (row['group_name'], row['student'], row['id'], since))
        items = []
        for item in reversed(history):
            asked = self.store.all('SELECT kind, text, image_path FROM messages WHERE question_id=? ORDER BY id', (item['id'],))
            items.append(dict(parts=asked, answer=item['answer'] or '', summary=item['summary'] or '',
                              kind=item['kind'] or '', at=item['created_at'] or ''))
        return dict(student=row['student'], parts=parts, history=items)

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
                verdict = self.brain.classify(payload)
                if not verdict['needs_answer']:
                    self.store.run("UPDATE questions SET status='IGNORED', reason=? WHERE id=? AND status='CLASSIFYING'",
                                   (verdict['reason'], question_id))
                    return
                ack = 'DUE' if self.settings.ack_text else 'SKIPPED'
                tasks = verdict.get('tasks') or []
                if not self.store.run("UPDATE questions SET status='CLASSIFIED', kind=?, targets=?, reason=?, plan=?, "
                                      "ack_state=CASE WHEN ack_state IN ('SENT','FAILED') THEN ack_state ELSE ? END "
                                      "WHERE id=? AND status='CLASSIFYING'",
                                      (verdict['type'], verdict['targets'], verdict['reason'],
                                       json.dumps(tasks, ensure_ascii=False), ack, question_id)).rowcount:
                    return
                plan = '；'.join(f'{t["type"]} {t["targets"]}' for t in tasks)
                self.store.event('INFO', f'{row["group_name"]}：{row["student"]} 问的是{verdict["type"]}（{verdict["targets"]}）'
                                 + (f'，拆成 {len(tasks)} 个讲解任务：{plan}' if len(tasks) > 1 else ''))
                if verdict.get('context_missing') and not row['context_searched']:
                    # The window thread scrolls back for the student's earlier
                    # photos, then hands the question back here to answer.
                    self.store.run("UPDATE questions SET status='NEEDS_CONTEXT' WHERE id=? AND status='CLASSIFIED'",
                                   (question_id,))
                    self.store.event('INFO', f'{row["group_name"]}：{row["student"]} 的问题缺少题面，往前翻聊天记录补语境')
                    self.wake.set()
                    return
                self.wake.set()
                row = self.store.one('SELECT * FROM questions WHERE id=?', (question_id,))
            if not self.store.run("UPDATE questions SET status='ANSWERING' WHERE id=? AND status='CLASSIFIED'",
                                  (question_id,)).rowcount:
                return
            body, summary = self._answer_by_plan(question_id, row, payload)
            if body is None:
                return   # reset while answering: the student added more
            note = check_summary(body, summary)
            if not self.store.run("UPDATE questions SET status='ANSWERED', answer=?, summary=?, check_note=?, sent_segments=0, "
                                  "last_error=NULL WHERE id=? AND status='ANSWERING'",
                                  (body, summary, note, question_id)).rowcount:
                return   # the student added more while we were writing: it will be answered as a whole
            parts = len(segments(body, self.settings.max_message_chars))
            self.store.event('INFO', f'{row["group_name"]}：{row["student"]} 的回答已生成（{len(body)} 字，{parts} 段；核对：{note}）')
            self.wake.set()
        except Exception as error:
            self._retry_later(question_id, error)
        finally:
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
        if self.settings.zyb_enabled and any(t['type'] in OBJECTIVE for t in tasks):
            from .search import enrich
            payload, result = enrich(payload, self.settings, self.brain)
            if not self.store.run("UPDATE questions SET search_result=? WHERE id=? AND status='ANSWERING'",
                                  (json.dumps(result, ensure_ascii=False), question_id)).rowcount:
                return None, None
            self.store.event('INFO', f'{row["group_name"]}：作业帮搜题 {result["note"]}')
        for index, task in enumerate(tasks, 1):
            current = self.store.one('SELECT status FROM questions WHERE id=?', (question_id,))
            if not current or current['status'] != 'ANSWERING':
                return None, None
            text = self.brain.answer(payload, task['type'], task['targets'], task=task, part=(index, len(tasks)))
            body, summary = split_summary(text)
            if body:
                bodies.append(body)
            if summary:
                summaries.append(summary)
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
        self.store.event('WARN', f'题目 #{question_id}：{error}，{delay} 秒后重试')
        log.warning('question %s failed: %r', question_id, error)

    # ---- sending -------------------------------------------------------------
    def send_due(self, group, frame, layout):
        for row in self.store.all("SELECT * FROM questions WHERE group_name=? AND ack_state='DUE' "
                                  "AND status IN ('CLASSIFIED','NEEDS_CONTEXT','ANSWERING','ANSWERED') ORDER BY id", (group,)):
            try:
                frame, layout = self.send_text(group, self._prefixed(row, self.settings.ack_text))
                self.store.run("UPDATE questions SET ack_state='SENT', ack_at=? WHERE id=?", (time.time(), row['id']))
            except (ValueError, OSError) as error:
                # The acknowledgement is a courtesy; never let it hold up the answer.
                # (Window/navigation failures still propagate and retry the group.)
                self.store.run("UPDATE questions SET ack_state='FAILED' WHERE id=?", (row['id'],))
                self.store.event('WARN', f'给 {row["student"]} 回“收到”失败：{error}')
        for row in self.store.all("SELECT * FROM questions WHERE group_name=? AND status IN ('ANSWERED','SENDING') "
                                  "ORDER BY id", (group,)):
            if row['status'] == 'ANSWERED' and row['ack_state'] == 'DUE':
                continue   # “收到” goes out first
            if row['status'] == 'ANSWERED' and row['ack_at'] and \
                    time.time() < row['ack_at'] + self.settings.answer_delay_seconds:
                continue   # still inside the pause after “收到”
            parts = segments(row['answer'], self.settings.max_message_chars) or [row['answer']]
            done = row['sent_segments'] or 0
            if row['status'] == 'SENDING' and done < len(parts) and self._already_sent(group, parts[done]):
                # Interrupted right after a send click: that paragraph is already in the chat.
                done += 1
                self.store.run('UPDATE questions SET sent_segments=? WHERE id=?', (done, row['id']))
            self.store.run("UPDATE questions SET status='SENDING', send_started_at=COALESCE(send_started_at, ?) WHERE id=?",
                           (now_iso(), row['id']))
            for index in range(done, len(parts)):
                text = self._prefixed(row, parts[index]) if index == 0 else parts[index]
                frame, layout = self.send_text(group, text)
                self.store.run('UPDATE questions SET sent_segments=? WHERE id=?', (index + 1, row['id']))
                if index + 1 < len(parts):
                    time.sleep(self.settings.segment_interval_seconds)
            self._mark_sent(row)

    def _prefixed(self, row, body):
        prefix = (self.settings.reply_prefix or '').format(name=row['student'])
        return prefix + body

    def _mark_sent(self, row):
        self.store.run("UPDATE questions SET status='SENT', sent_at=?, ack_state=CASE WHEN ack_state='DUE' "
                       "THEN 'SKIPPED' ELSE ack_state END WHERE id=?", (now_iso(), row['id']))
        self.store.event('INFO', f'{row["group_name"]}：已把回答发给 {row["student"]}')

    def _already_sent(self, group, body):
        """After an interrupted send: is the body (or a visible slice of it) in the chat?"""
        frame, layout = self.open_group(group)
        key = vision.text_key(body)
        for message in vision.parse_chat(frame.image, layout):
            if message.side == 'right' and self.is_ours(message.fingerprint, [key]):
                return True
        return False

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


def _row(message):
    return dict(kind=message.kind, side=message.side, fingerprint=message.fingerprint)
