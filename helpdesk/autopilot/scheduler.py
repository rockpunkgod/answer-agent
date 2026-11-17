"""Window scheduler: the WeCom window can do only one thing at a time.

Model calls run in parallel in the pool; everything that touches the window
goes through here, one short task per turn, most urgent first:

  1. a group read that is seriously overdue (sending must not starve reading)
  2. a due send: one 收到 or one paragraph
  3. filling in missing context for a question (scroll back)
  4. a routine group read, the group that is due earliest

Failures stay where they happen: a read failure delays that group's reading,
a send failure delays that question. A send whose outcome stays unknown for
SEND_HOLD_SECONDS is held for a person to confirm in the workbench.
"""
import logging
import time

from .common import NavigationError, in_duty
from .store import now_iso
from .wecom import WeComUnavailable

log = logging.getLogger('autopilot')

SEND_HOLD_SECONDS = 600
CONTEXT_ATTEMPTS = 2


def send_retry_key(question_id):
    return f'delivery_retry:{question_id}'


def send_hold_key(question_id):
    return f'delivery_hold:{question_id}'


class SchedulerMixin:
    # ---- loop ----------------------------------------------------------------
    def run_forever(self):
        self.store.event('INFO', '工作进程已启动')
        log.info('autopilot started')
        self._next_read = {}
        while not self.stop.is_set():
            self.heartbeat()
            try:
                self.reload_settings()
                if self.paused() or not in_duty(self.settings):
                    self.store.activity('window', '已暂停' if self.paused() else '非值守时段，等待值守开始')
                    self.wake.wait(self.settings.poll_seconds)
                    self.wake.clear()
                    continue
                self.schedule_model_work()
                task = self.next_window_task()
                if task:
                    self.run_window_task(task)
                    continue
                self.store.activity('window', '空闲，等待下一件到期的事')
                self.wake.wait(self.seconds_until_next_task())
                self.wake.clear()
            except Exception as error:
                log.exception('window turn failed')
                self.store.event('ERROR', f'窗口任务出错，5 秒后继续：{error!r}')
                time.sleep(5)

    # ---- choosing --------------------------------------------------------------
    def readable_groups(self):
        """Enabled groups whose reading is not backing off after a failure."""
        return self.enabled_groups()

    def sendable_groups(self):
        """Enabled groups, regardless of read failures: sending is independent."""
        names = set(self.settings.groups)
        return {g['name'] for g in self.store.groups() if g['enabled'] and g['name'] in names}

    def next_window_task(self):
        from .delivery_queue import next_job
        now = time.time()
        poll = max(1.0, float(self.settings.poll_seconds))
        reads = []
        for group in self.readable_groups():
            due = self._next_read.get(group['name'], 0)
            if due <= now:
                reads.append((due, group['name'] != self.current_group, group['name']))
        reads.sort()
        if reads and now - reads[0][0] > 2 * poll and reads[0][0] > 0:
            return dict(kind='read', group=reads[0][2])
        job = next_job(self.store, self.settings, self.sendable_groups())
        if job:
            return dict(kind='send', group=job['group'], job=job)
        context = self.store.one("SELECT * FROM questions WHERE status='NEEDS_CONTEXT' ORDER BY id LIMIT 1")
        if context and context['group_name'] in self.sendable_groups():
            return dict(kind='context', group=context['group_name'], row=context)
        if reads:
            return dict(kind='read', group=reads[0][2])
        return None

    def seconds_until_next_task(self):
        from .delivery_queue import next_due
        now = time.time()
        times = [self._next_read.get(g['name'], 0) for g in self.readable_groups()]
        times += [g['retry_at'] for g in self.store.groups() if g['enabled'] and g['retry_at'] > now]
        due = next_due(self.store, self.settings, self.sendable_groups())
        if due:
            times.append(due)
        upcoming = [t - now for t in times if t]
        return max(0.5, min([self.settings.poll_seconds] + upcoming))

    # ---- running ---------------------------------------------------------------
    def run_window_task(self, task):
        kind, group = task['kind'], task['group']
        if kind == 'read':
            self.store.activity('window', f'读取 {group} 的新消息', group)
            try:
                self.visit(group)
            except (WeComUnavailable, NavigationError, ValueError, OSError) as error:
                self._group_failed(group, error)
                return
            self.store.run("UPDATE groups SET last_ok_at=?, last_error=NULL, error_count=0, retry_at=0 WHERE name=?",
                           (now_iso(), group))
            self._next_read[group] = time.time() + self.settings.poll_seconds
        elif kind == 'send':
            job = task['job']
            row = job['row']
            self.store.activity('window', f'发送：{group} #{row["id"]} {row["student"]} 的'
                                + ('“收到”' if job['kind'] == 'ack' else f'回答第 {(row["sent_segments"] or 0) + 1} 段'),
                                group, row['id'])
            try:
                self.send_due(group, job=job)
            except (WeComUnavailable, NavigationError, ValueError, OSError) as error:
                self._send_failed(row, error)
            else:
                self.store.run('DELETE FROM kv WHERE key=?', (send_retry_key(row['id']),))
        elif kind == 'context':
            row = task['row']
            try:
                self.fill_context(group, row)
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
            self._last_view.pop(group, None)   # the next read must look at the chat again

    # ---- failures stay local ----------------------------------------------------
    def _group_failed(self, group, error):
        """A read failure: back off this group's reading only."""
        name = group if isinstance(group, str) else group['name']
        record = self.store.one('SELECT error_count FROM groups WHERE name=?', (name,)) or {'error_count': 0}
        count = (record['error_count'] or 0) + 1
        delay = min(300, 10 * 2 ** min(count - 1, 5))
        self.store.run('UPDATE groups SET last_error=?, error_count=?, retry_at=? WHERE name=?',
                       (str(error)[:300], count, time.time() + delay, name))
        self._next_read[name] = time.time() + delay
        self.store.event('WARN', f'{name}：{error}，{delay} 秒后再读', group=name)
        log.warning('%s read failed: %s', name, error)
        if isinstance(error, WeComUnavailable):
            self.window.handle = None

    def _send_failed(self, row, error):
        """A send failure: back off this question only; hold it if the outcome stays unknown."""
        key = send_retry_key(row['id'])
        state = self.store.get(key) or {}
        now = time.time()
        attempts = int(state.get('attempts', 0)) + 1
        first = state.get('first_at', now)
        delay = min(300, 10 * 2 ** min(attempts - 1, 5))
        self.store.put(key, dict(attempts=attempts, first_at=first, retry_at=now + delay, error=str(error)[:300]))
        group = row['group_name']
        uncertain = '待恢复' in str(error) or '暂不重发' in str(error)
        if uncertain and now - first >= SEND_HOLD_SECONDS:
            self.store.put(send_hold_key(row['id']), dict(since=now, error=str(error)[:300]))
            self.store.event('WARN', f'{group}：#{row["id"]} 有一段发送结果 {round((now - first) / 60)} 分钟仍无法确认，'
                                     '已暂停这道题，请在工作台确认“已发出”或“补发”', row['id'], group)
        else:
            self.store.event('WARN', f'{group}：#{row["id"]} 发送出错：{error}，{delay} 秒后重试这道题（群照常读取）',
                             row['id'], group)
        log.warning('send for question %s failed: %s', row['id'], error)
        if isinstance(error, WeComUnavailable):
            self.window.handle = None
