"""Window scheduler, modelled on a FreeRTOS-style kernel.

The WeCom window is the one resource that cannot be shared, like a single CPU.
Model calls run in parallel in the pool; everything that touches the window is
a task in this kernel:

  * a read task per group      periodic (delay-until), priority 1;
                               woken early by an "interrupt", priority 3
  * a send task per group      event-driven: ready when a 收到/paragraph is due, priority 3
  * one context task           ready when a question needs its material, priority 2

Each task is READY, BLOCKED (until a time or an event) or SUSPENDED (group off,
or only held sends left). Every turn the highest-priority READY task runs to
completion (cooperative: a window gesture cannot be pre-empted halfway);
equal priorities take turns, least recently run first. Aging: a task READY
for AGING_SECONDS without running is raised to priority 3, so a long answer
(and the re-reads its own paragraphs trigger) cannot starve other groups.

The tick hook is the interrupt source: every SCAN_SECONDS one capture checks
the conversation list for red unread badges and whether the open chat has
changed, and wakes the matching read task at once. Periodic reads remain the
safety net. When nothing is READY the loop sleeps until the earliest wake time
or the next scan; model results wake it through self.wake (a task notification).

Failures stay where they happen: a read failure delays that group's reading,
a send failure delays that question. A send whose outcome stays unknown is
settled by the delivery code itself (confirmed, sent again, or for a 收到 given
up), never left for a person: the program runs unattended.
"""
import logging
import time

from . import vision
from .common import NavigationError, ViewportInterrupted, group_on, in_duty, late_questions
from .store import now_iso
from .wecom import WeComUnavailable

log = logging.getLogger('autopilot')

CONTEXT_ATTEMPTS = 2
SCAN_SECONDS = 4
AGING_SECONDS = 30     # a task READY this long without running is raised to the top priority
OWN_SEND_SECONDS = 10  # a change in the open chat this soon after our send is our own message
PRIORITY = dict(send=3, interrupt=3, context=2, read=1)


def send_retry_key(question_id):
    return f'delivery_retry:{question_id}'


def send_hold_key(question_id):
    return f'delivery_hold:{question_id}'


class Task:
    def __init__(self, name, kind, group=None):
        self.name, self.kind, self.group = name, kind, group
        self.state, self.priority = 'BLOCKED', PRIORITY.get(kind, 1)
        self.wake_at = 0.0          # BLOCKED until (0 = until an event)
        self.release = 0.0          # periodic reads: next release time (delay-until)
        self.poll_offset = 0.0      # this group's slot within the polling period
        self.last_run = 0.0
        self.runs = 0
        self.notified = ''          # why an interrupt woke it
        self.notified_at = 0.0
        self.urgent = False         # interrupt from outside (badge, new message) vs. our own send
        self.ready_since = 0.0      # for aging
        self.note = ''
        self.payload = None

    def snapshot(self, now):
        return dict(name=self.name, kind=self.kind, group=self.group, state=self.state, priority=self.priority,
                    wait=max(0, round(self.wake_at - now)) if self.state == 'BLOCKED' and self.wake_at else None,
                    last_run=self.last_run, runs=self.runs, note=self.note)


class SchedulerMixin:
    # ---- kernel loop ---------------------------------------------------------
    def run_forever(self):
        self.store.event('INFO', '工作进程已启动')
        if self.settings.writing_vision:
            self.pool.submit(self.writing_capable)
        log.info('autopilot started')
        self._tasks = {}
        self._last_scan = 0.0
        # Holds from older builds waited for a person; delivery now settles them itself.
        held = [r['key'] for r in self.store.all("SELECT key FROM kv WHERE key LIKE 'delivery_hold:%'")]
        if held:
            self.store.run("DELETE FROM kv WHERE key LIKE 'delivery_hold:%'")
            self.store.event('INFO', '解除旧版本留下的发送暂停：#' + '、#'.join(k.split(':')[1] for k in held)
                             + '，由程序自己核对后续发')
        while not self.stop.is_set():
            self.heartbeat()
            try:
                self.reload_settings()
                # Duty hours bound intake only: outside them no new messages are
                # read, but every question already taken in is finished first.
                self.off_duty = not in_duty(self.settings)
                paused = self.paused()
                if paused or (self.off_duty and not self.open_work() and not self.calibrations()):
                    self.store.activity('window', paused or '非值守时段，手上的题已全部答完，等待值守开始')
                    if not paused:
                        self.maybe_archive()
                    # Frontend changes come from a separate process and cannot set self.wake.
                    self.wake.wait(min(SCAN_SECONDS, max(1.0, self.settings.poll_seconds)))
                    self.wake.clear()
                    continue
                if not (self.settings.duty_hours or '').strip():
                    self._idle_archive()
                self.kernel_turn()
            except Exception as error:
                log.exception('window turn failed')
                self.store.event('ERROR', f'窗口任务出错，5 秒后继续：{error!r}')
                time.sleep(5)

    def kernel_turn(self):
        """One scheduling decision: run the best READY task, or sleep until something wakes."""
        if not hasattr(self, '_tasks'):
            self._tasks, self._last_scan = {}, 0.0
        self.schedule_model_work()
        self.watch_deadlines()
        self.tick_hook()
        self.update_tasks()
        task = self.pick_task()
        self.publish_tasks(task)
        if task:
            self.run_task(task)
            return task
        self.store.activity('window', '空闲，等待下一件到期的事或新消息')
        self.wake.wait(self.idle_seconds())
        self.wake.clear()
        return None

    # ---- interrupt source ------------------------------------------------------
    def tick_hook(self):
        """One cheap capture: unread badges and a changed open chat wake read tasks."""
        now = time.time()
        if now - self._last_scan < SCAN_SECONDS:
            return
        self._last_scan = now
        try:
            frame = self.window.capture()
            layout = vision.detect_layout(frame.image)
        except Exception:
            return
        enabled = self.sendable_groups()
        try:
            for group, count in vision.badge_counts(frame.image, layout, enabled).items():
                if count:
                    self.note_unread(group, count)
                self.notify(group, f'侧栏出现未读角标（{count} 条）' if count else '侧栏出现未读角标')
        except Exception as error:
            log.debug('badge scan failed: %s', error)
        current = self.current_group
        if current in enabled and current in self._last_view:
            signature = vision.chat_signature(frame.image, layout)
            if signature != self._last_view[current]:
                if now - getattr(self, '_sent_at', {}).get(current, 0) < OWN_SEND_SECONDS:
                    self.notify(current, '刚发出的消息落到了群里，读回记录', urgent=False)
                else:
                    self.notify(current, '当前打开的群画面有变化')

    def note_unread(self, group, count):
        """Keep WeCom's unread count for the next read of this group (reader.visit uses it).

        The same badge is seen on every scan until the chat is opened: keep the
        largest. A badge seen again after a read opened the chat but did not take
        its messages in counts new messages on top of those.
        """
        key = f'unread:{group}'
        entry = self.store.get(key) or {}
        before = int(entry.get('count') or 0)
        total = before + count if entry.get('opened') else max(before, count)
        if total != before or entry.get('opened'):
            # Keep a pill count the reader saved (reader.visit, 'above').
            self.store.put(key, dict(entry, count=total, opened=False, at=time.time()))

    def _idle_archive(self):
        """All-day duty has no off-duty stretch: archive when nothing is open (checked every 10 min)."""
        if time.time() - getattr(self, '_idle_checked', 0) < 600:
            return
        self._idle_checked = time.time()
        if not self.open_work():
            self.maybe_archive()

    def maybe_archive(self):
        """Once per off-duty stretch (here: not in the last 11 h), archive in the model pool."""
        if not self.settings.archive_enabled or self.settings.archive_directory is None:
            return
        if getattr(self, '_archiving', None) and not self._archiving.done():
            return
        last = self.store.get('archive:last_run') or {}
        try:
            from datetime import datetime
            age = time.time() - datetime.fromisoformat(last['at']).timestamp() if last.get('at') else 1e9
        except ValueError:
            age = 1e9
        if age < 11 * 3600:
            return
        from . import archive

        def job():
            try:
                result = archive.run(self.settings, self.store, self.brain)
                self.store.event('INFO', f'非值守整理：归档 {result["count"]} 道题'
                                 + ('，已推送' if result.get('pushed') else '，已提交到本地仓库' if result.get('committed') else '')
                                 + (f'；推送失败：{result["error"]}' if result.get('error') else ''))
            except Exception as error:
                self.store.event('WARN', f'非值守整理失败：{error}')
        self._archiving = self.pool.submit(job)

    def watch_deadlines(self):
        """Log once per question when it misses the 收到 or answer deadline (unattended: someone reads it later)."""
        now = time.time()
        if now - getattr(self, '_deadline_checked', 0) < 30:
            return
        self._deadline_checked = now
        for late in late_questions(self.store, self.settings, now):
            key = f'late:{late["id"]}'
            seen = self.store.get(key) or {}
            if late['kind'] in seen:
                continue
            limit = self.settings.answer_deadline_minutes if late['kind'] == 'answer' else self.settings.ack_deadline_minutes
            what = '还没答完' if late['kind'] == 'answer' else '还没回“收到”'
            # Past the answer deadline the student has waited too long: 报错. A late 收到 is a 警告.
            self.store.event('ERROR' if late['kind'] == 'answer' else 'WARN',
                             f'{late["group_name"]}：#{late["id"]} {late["student"]} 已等 {late["minutes"]} 分钟{what}'
                                     f'（时限 {limit:g} 分钟），当前在“{late["status"]}”', late['id'], late['group_name'])
            self.store.put(key, dict(seen, **{late['kind']: now}))

    def calibrations(self):
        """Groups with a read-position reset requested in the workbench (done at their next read)."""
        return {r['key'].split(':', 1)[1] for r in self.store.all("SELECT key FROM kv WHERE key LIKE 'calibrate:%'")}

    def open_work(self):
        """Questions taken in but not finished (in enabled groups)."""
        enabled = self.sendable_groups()
        return any(row['group_name'] in enabled for row in self.store.all(
            "SELECT DISTINCT group_name FROM questions WHERE status IN "
            "('COLLECTING','READY','CLASSIFYING','NEEDS_CONTEXT','CLASSIFIED','ANSWERING','ANSWERED','SENDING')"))

    def notify(self, group, why, urgent=True):
        """Task notification: make a group's read task READY now."""
        task = self._tasks.get('read:' + group)
        if task and (not task.notified or (urgent and not task.urgent)):
            task.notified, task.urgent = why, urgent
            task.notified_at = time.monotonic()
            self.wake.set()

    # ---- task table --------------------------------------------------------------
    def readable_groups(self):
        """Enabled groups whose reading is not backing off after a failure."""
        return self.enabled_groups()

    def sendable_groups(self):
        """Enabled groups, regardless of read failures: sending is independent."""
        names = set(self.settings.groups)
        return {g['name'] for g in self.store.groups() if group_on(self.settings, g) and g['name'] in names}

    def update_tasks(self):
        from .delivery_queue import schedule
        now = time.time()
        poll = max(1.0, float(self.settings.poll_seconds))
        names = set(self.settings.groups)
        groups = {g['name']: g for g in self.store.groups() if g['name'] in names}
        enabled = {name for name, group in groups.items() if group_on(self.settings, group)}
        offsets = {name: index * poll / len(enabled) for index, name in enumerate(sorted(enabled))}
        ready, due_by_group = schedule(self.store, self.settings, enabled, now, summary_only=True)
        calibrating = self.calibrations()
        for name in list(self._tasks):
            if self._tasks[name].group and self._tasks[name].kind != 'context' and self._tasks[name].group not in groups:
                del self._tasks[name]
        for name, group in groups.items():
            read = self._tasks.setdefault('read:' + name, Task('read:' + name, 'read', name))
            send = self._tasks.setdefault('send:' + name, Task('send:' + name, 'send', name))
            if name not in enabled:
                read.release = 0.0
                for task in (read, send):
                    task.state, task.note, task.notified, task.payload = (
                        'SUSPENDED', '测试模式：只开测试群' if group['enabled'] else '群已关闭', '', None)
                continue
            # Read task: periodic release, early on an interrupt, never during read backoff.
            read.poll_offset = offsets[name]
            if name in calibrating:
                read.state, read.wake_at, read.priority = 'READY', now, PRIORITY['interrupt']
                read.note = '人工校准已读位置：当前画面都算已读'
            elif getattr(self, 'off_duty', False):
                read.state, read.wake_at, read.notified, read.urgent = 'SUSPENDED', 0, '', False
                read.note = '非值守时段：不收新题，先把手上的题答完'
            else:
                if not read.release:
                    read.release = now
                else:
                    read.release = min(read.release, now + poll)
                backoff = group['retry_at'] if group['retry_at'] > now else 0
                due = backoff or (now if read.notified else read.release)
                read.state, read.wake_at = ('READY', now) if due <= now else ('BLOCKED', due)
                if backoff:
                    read.priority, read.note = PRIORITY['read'], '读取失败，退避中'
                elif read.notified and read.urgent:
                    read.priority, read.note = PRIORITY['interrupt'], read.notified
                else:
                    read.priority, read.note = PRIORITY['read'], read.notified or '定时读取'
            # Send task: ready exactly when the delivery queue has something due.
            job = ready.get(name)
            if job:
                row = job['row']
                send.state, send.wake_at, send.payload = 'READY', now, job
                send.note = f'#{row["id"]} {row["student"]} 的' + ('“收到”' if job['kind'] == 'ack'
                                                                   else f'第 {(row["sent_segments"] or 0) + 1} 段')
                continue
            send.payload = None
            due = due_by_group.get(name)
            if due:
                send.state, send.wake_at, send.note = 'BLOCKED', due, '等段间隔、“收到”后的等待或重试'
            else:
                send.state, send.wake_at, send.note = 'BLOCKED', 0, '没有待发内容'
        context = self._tasks.setdefault('context', Task('context', 'context'))
        context.priority = PRIORITY['context']  # aging applies to the current wait only
        row = next((r for r in self.store.all("SELECT * FROM questions WHERE status='NEEDS_CONTEXT' ORDER BY id")
                    if r['group_name'] in groups and group_on(self.settings, groups[r['group_name']])), None)
        if row:
            context.group, context.payload = row['group_name'], row
            context.state, context.wake_at, context.note = 'READY', now, f'#{row["id"]} {row["student"]} 缺题面'
        else:
            context.group, context.payload = None, None
            context.state, context.wake_at, context.note = 'BLOCKED', 0, '没有缺题面的题'

    def pick_task(self):
        now = time.time()
        ready = []
        for task in self._tasks.values():
            if task.state != 'READY':
                task.ready_since = 0.0
                continue
            task.ready_since = task.ready_since or now
            waited = now - task.ready_since
            if waited > AGING_SECONDS and task.priority < PRIORITY['send']:
                # Aging: nothing waits behind higher priorities for long.
                task.priority = PRIORITY['send']
                task.note = f'{task.note}（已等 {round(waited)} 秒，提升优先级）'
            ready.append(task)
        if not ready:
            return None
        # Highest priority first; equal priorities take turns (least recently run).
        return min(ready, key=lambda t: (-t.priority, t.last_run, t.name))

    def idle_seconds(self):
        now = time.time()
        times = [t.wake_at for t in self._tasks.values() if t.state == 'BLOCKED' and t.wake_at > now]
        times.append(self._last_scan + SCAN_SECONDS)
        return max(0.3, min(t - now for t in times))

    def publish_tasks(self, running):
        now = time.time()
        table = [t.snapshot(now) for t in self._tasks.values()]
        for row in table:
            if running and row['name'] == running.name:
                row['state'] = 'RUNNING'
        order = dict(RUNNING=0, READY=1, BLOCKED=2, SUSPENDED=3)
        table.sort(key=lambda r: (order.get(r['state'], 9), -r['priority'], r['name']))
        self.store.put('scheduler', dict(at=now, scan_seconds=SCAN_SECONDS, tasks=table))

    def run_task(self, task):
        poll = max(1.0, float(self.settings.poll_seconds))
        task.last_run, task.runs, task.ready_since = time.time(), task.runs + 1, 0.0
        if task.kind == 'read':
            why, task.notified, task.urgent = task.notified, '', False
            if why:
                delay = time.monotonic() - task.notified_at
                self.store.event('INFO', f'{task.group}：{why}，开始读取（从检测到调度 {delay:.2f} 秒）', group=task.group)
            if self.run_window_task(dict(kind='read', group=task.group)):
                # Start with an immediate read. Thereafter distribute periodic reads
                # across the period, even if every group was first released together.
                now = time.time()
                if task.release <= now:
                    task.release = now + (poll - (now - task.poll_offset) % poll)
        elif task.kind == 'send':
            ready = [t.group for t in self._tasks.values() if t.kind == 'send' and t.state == 'READY']
            if len(ready) > 1:
                self.store.event('INFO', f'同时有 {len(ready)} 个群待发（{"、".join(ready)}），本轮发送到 {task.group}',
                                 group=task.group)
            if self.run_window_task(dict(kind='send', group=task.group, job=task.payload)):
                if not hasattr(self, '_sent_at'):
                    self._sent_at = {}
                self._sent_at[task.group] = time.time()
        elif task.kind == 'context':
            self.run_window_task(dict(kind='context', group=task.group, row=task.payload))

    # ---- running ---------------------------------------------------------------
    def run_window_task(self, task):
        """Run one window task; returns True when it succeeded."""
        kind, group = task['kind'], task['group']
        if kind == 'read':
            self.store.activity('window', f'读取 {group} 的新消息', group)
            try:
                self.visit(group)
            except ViewportInterrupted as error:
                key = f'viewport_retries:{group}'
                attempts = self.store.get(key, 0) + 1
                delay = min(300, 10 * 2 ** min(attempts - 1, 5))
                self.store.put(key, attempts)
                self.store.run('UPDATE groups SET last_error=?, retry_at=? WHERE name=?',
                               (str(error), time.time() + delay, group))
                if attempts == 3:
                    self.store.event('WARN', f'连续三次未能确认视口，保留原读位：{error}', group=group)
                return False
            except (WeComUnavailable, NavigationError, ValueError, OSError) as error:
                self.store.run('DELETE FROM kv WHERE key=?', (f'viewport_retries:{group}',))
                self._group_failed(group, error)
                return False
            self.store.run("UPDATE groups SET last_ok_at=?, last_error=NULL, error_count=0, retry_at=0 WHERE name=?",
                           (now_iso(), group))
            self.store.run('DELETE FROM kv WHERE key=?', (f'viewport_retries:{group}',))
            return True
        if kind == 'send':
            job = task['job']
            row = job['row']
            self.store.activity('window', f'发送：{group} #{row["id"]} {row["student"]} 的'
                                + ('“收到”' if job['kind'] == 'ack' else f'回答第 {(row["sent_segments"] or 0) + 1} 段'),
                                group, row['id'])
            try:
                self.send_due(group, job=job)
            except (WeComUnavailable, NavigationError, ValueError, OSError) as error:
                self._send_failed(row, error)
                return False
            self.store.run('DELETE FROM kv WHERE key=?', (send_retry_key(row['id']),))
            return True
        if kind == 'context':
            row = task['row']
            try:
                self.fill_context(group, row)
                return True
            except (WeComUnavailable, NavigationError, ValueError, OSError) as error:
                attempts = int(self.store.get(f'context_attempts:{row["id"]}', 0)) + 1
                self.store.put(f'context_attempts:{row["id"]}', attempts)
                self.store.event('WARN', f'{group}：往前找题面失败（第 {attempts} 次）：{error}', row['id'], group)
                if attempts >= CONTEXT_ATTEMPTS:
                    # Answer anyway: the answer spec then asks the student to resend the question.
                    self.store.run("UPDATE questions SET status='READY', context_searched=1 WHERE id=? AND status='NEEDS_CONTEXT'",
                                   (row['id'],))
                if isinstance(error, WeComUnavailable):
                    self.window.handle = None
                return False
            finally:
                self._last_view.pop(group, None)   # the next read must look at the chat again
        return False

    # ---- failures stay local ----------------------------------------------------
    def _group_failed(self, group, error):
        """A read failure: back off this group's reading only."""
        name = group if isinstance(group, str) else group['name']
        record = self.store.one('SELECT error_count FROM groups WHERE name=?', (name,)) or {'error_count': 0}
        count = (record['error_count'] or 0) + 1
        delay = min(300, 10 * 2 ** min(count - 1, 5))
        self.store.run('UPDATE groups SET last_error=?, error_count=?, retry_at=? WHERE name=?',
                       (str(error)[:300], count, time.time() + delay, name))
        reason = str(error)
        if reason.startswith('GROUP_NOT_FOUND'):
            shown = reason.partition('（')[2].rstrip('）')
            reason = '在企业微信中找不到这个群' + (f'（{shown}）' if shown else '') + '，请核对配置群名和当前会话名称'
        self.store.event('WARN', f'{name}：{reason}，{delay} 秒后再读', group=name)
        log.warning('%s read failed: %s', name, error)
        if isinstance(error, WeComUnavailable):
            self.window.handle = None

    def _send_failed(self, row, error):
        """A send failure: back off this question only (an unknown outcome is settled by delivery)."""
        key = send_retry_key(row['id'])
        state = self.store.get(key) or {}
        now = time.time()
        first = state.get('first_at', now)
        if str(error).startswith('GROUP_CHANGED'):
            # Someone switched the WeCom conversation (11-19 19:40: to a colleague's
            # chat): nothing is wrong with this send. Reopen the group shortly
            # instead of growing the backoff to 5 minutes.
            attempts, delay = int(state.get('attempts', 0)), 10
        else:
            attempts = int(state.get('attempts', 0)) + 1
            delay = min(300, 10 * 2 ** min(attempts - 1, 5))
        self.store.put(key, dict(attempts=attempts, first_at=first, retry_at=now + delay, error=str(error)[:300]))
        group = row['group_name']
        self.store.event('WARN', f'{group}：#{row["id"]} 发送出错：{error}，{delay} 秒后重试这道题（群照常读取）',
                         row['id'], group)
        log.warning('send for question %s failed: %s', row['id'], error)
        if isinstance(error, WeComUnavailable):
            self.window.handle = None
