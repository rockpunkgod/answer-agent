"""Gmail notice when the program takes a question.

Only the signal goes out: which group, the question number and the times.
No student name, no message text, no photos. Runs in the service process,
reads the database every few seconds, and never holds up the answering.
"""
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr
import json
import logging
import os
import re
import smtplib
import ssl
import threading
import time

log = logging.getLogger('autopilot')

HOST, PORT = 'smtp.gmail.com', 465
ADDRESS = re.compile(r'^[^@\s,，;；]+@[^@\s,，;；]+\.[^@\s,，;；]+$')
# Taken = the program decided it is a question (收到 due or sent) or has planned it.
TAKEN = ("status != 'IGNORED' AND (ack_state IN ('DUE','SENT') OR status IN "
         "('CLASSIFIED','NEEDS_CONTEXT','ANSWERING','ANSWERED','SENDING','SENT'))")
GIVE_UP_AFTER = 8


def password(settings):
    try:
        return (settings.data_dir / 'gmail.key').read_text(encoding='utf-8').strip()
    except OSError:
        return ''


def save_password(settings, value):
    path = settings.data_dir / 'gmail.key'
    value = re.sub(r'\s+', '', value or '')   # Google shows app passwords as "abcd efgh ijkl mnop"
    if not value:
        path.unlink(missing_ok=True)
        return False
    temporary = path.with_suffix('.key.tmp')
    temporary.write_bytes(value.encode('utf-8'))
    os.replace(temporary, path)
    return True


def recipients(settings):
    listed = [a.strip() for a in re.split(r'[,，;；\s]+', settings.gmail_notice_to or '') if a.strip()]
    return listed or [settings.gmail_address.strip()]


def ready(settings):
    return bool(settings.gmail_address.strip() and password(settings))


def explain(error):
    if isinstance(error, smtplib.SMTPAuthenticationError):
        return 'Gmail 拒绝登录：请确认填的是 16 位“应用专用密码”（不是 Gmail 登录密码），且这个账号已开两步验证'
    if isinstance(error, (TimeoutError, OSError)) and not isinstance(error, smtplib.SMTPException):
        return f'连不上 Gmail 发信服务器（{type(error).__name__}）'
    return f'{type(error).__name__}: {error}'[:300]


def send(settings, mails):
    """mails: [(subject, body)]. One connection for all of them."""
    sender = settings.gmail_address.strip()
    with smtplib.SMTP_SSL(HOST, PORT, timeout=30, context=ssl.create_default_context()) as smtp:
        smtp.login(sender, password(settings))
        for subject, body in mails:
            message = EmailMessage()
            message['From'] = formataddr(('Answer Autopilot', sender))
            message['To'] = ', '.join(recipients(settings))
            message['Subject'] = subject
            message.set_content(body)
            smtp.send_message(message)


def _clock(value):
    try:
        moment = datetime.fromisoformat(value) if isinstance(value, str) else datetime.fromtimestamp(value)
        return moment.astimezone().strftime('%H:%M')
    except (TypeError, ValueError, OSError):
        return ''


def notice(settings, row, taken_at):
    first = _clock(row['created_at'])
    subject = f'收题 #{row["id"]} · {row["group_name"]}'
    body = (f'{row["group_name"]} 收到一道新题：#{row["id"]}。\n'
            + (f'学生第一条消息 {first}，' if first else '') + f'程序 {_clock(taken_at)} 收题。\n'
            f'工作台：http://127.0.0.1:{settings.web_port}/#/questions\n')
    return subject, body


def test(settings):
    if not settings.gmail_address.strip():
        raise ValueError('请先填写发信的 Gmail 地址并保存设置')
    if not password(settings):
        raise ValueError('请先保存 Gmail 应用专用密码')
    started = time.time()
    try:
        send(settings, [('Answer Autopilot 测试邮件',
                         '这是收题通知的测试邮件。开启“收题后发 Gmail”后，每收下一道题会发一封，'
                         '只写群名、题号和时间。\n')])
    except Exception as error:
        return dict(ok=False, error=explain(error), seconds=round(time.time() - started, 1))
    return dict(ok=True, to=recipients(settings), seconds=round(time.time() - started, 1))


class Notifier(threading.Thread):
    """Polls for newly taken questions and mails one notice per question."""

    def __init__(self, api, stopping, every=10):
        super().__init__(name='gmail-notice', daemon=True)
        self.api, self.stopping, self.every = api, stopping, every

    def run(self):
        while not self.stopping.wait(self.every):
            try:
                self.tick()
            except Exception as error:       # a mail problem never stops the service
                log.warning('gmail notice: %s', error)

    def tick(self, now=None):
        settings, store = self.api.settings, self.api.store
        now = now or time.time()
        if not (settings.gmail_notice_enabled and ready(settings)):
            # Off: no backlog piles up. Turning it on starts from the next question.
            store.run("DELETE FROM kv WHERE key='gmail_notice:from'")
            return 0
        start = store.get('gmail_notice:from')
        if start is None:
            store.put('gmail_notice:from', store.one('SELECT MAX(id) n FROM questions')['n'] or 0)
            return 0
        rows = store.all(f"SELECT q.id, q.group_name, q.created_at, k.value FROM questions q "
                         f"LEFT JOIN kv k ON k.key='gmail_notice:' || q.id "
                         f"WHERE q.id>? AND q.updated_at>? AND {TAKEN} ORDER BY q.id", (start, now - 86400))
        due = []
        for row in rows:
            state = json.loads(row['value']) if row['value'] else {}
            if not (state.get('sent') or state.get('gave_up')) and state.get('next', 0) <= now:
                due.append((row, state))
        if not due:
            return 0
        try:
            send(settings, [notice(settings, row, now) for row, _ in due])
        except Exception as error:
            reason = explain(error)
            if store.get('gmail_notice:error') != reason:
                store.put('gmail_notice:error', reason)
                store.event('WARN', f'收题邮件没发出去，稍后重试：{reason}')
            for row, state in due:
                tries = state.get('tries', 0) + 1
                if tries >= GIVE_UP_AFTER:
                    store.put(f'gmail_notice:{row["id"]}', dict(gave_up=now, error=reason))
                    store.event('WARN', f'题目 #{row["id"]} 的收题邮件重试 {tries} 次仍未发出，不再发', row['id'],
                                row['group_name'])
                else:
                    store.put(f'gmail_notice:{row["id"]}', dict(tries=tries, next=now + min(600, 30 * 2 ** (tries - 1)),
                                                                error=reason))
            return 0
        if store.get('gmail_notice:error'):
            store.run("DELETE FROM kv WHERE key='gmail_notice:error'")
            store.event('INFO', '收题邮件恢复正常')
        for row, _ in due:
            store.put(f'gmail_notice:{row["id"]}', dict(sent=now))
            store.event('INFO', '已发收题邮件（Gmail）', row['id'], row['group_name'])
        return len(due)
