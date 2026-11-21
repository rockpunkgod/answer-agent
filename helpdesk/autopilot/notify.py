"""Mail notice when the program takes a question.

Only the signal goes out: which group, the question number and the times.
No student name, no message text, no photos. Runs in the service process,
reads the database every few seconds, and never holds up the answering.
Any mailbox that allows SMTP login with an authorization code / app password
works; common ones get their server from the address.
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

ADDRESS = re.compile(r'^[^@\s,，;；]+@[^@\s,，;；]+\.[^@\s,，;；]+$')
# Domain -> (SMTP server, port). 465 = SSL from the start; other ports use STARTTLS.
PRESETS = {
    'gmail.com': ('smtp.gmail.com', 465), 'googlemail.com': ('smtp.gmail.com', 465),
    'qq.com': ('smtp.qq.com', 465), 'foxmail.com': ('smtp.qq.com', 465), 'vip.qq.com': ('smtp.qq.com', 465),
    '163.com': ('smtp.163.com', 465), '126.com': ('smtp.126.com', 465), 'yeah.net': ('smtp.yeah.net', 465),
    '139.com': ('smtp.139.com', 465), 'sina.com': ('smtp.sina.com', 465), 'aliyun.com': ('smtp.aliyun.com', 465),
    'yahoo.com': ('smtp.mail.yahoo.com', 465), 'icloud.com': ('smtp.mail.me.com', 587), 'me.com': ('smtp.mail.me.com', 587),
    'outlook.com': ('smtp-mail.outlook.com', 587), 'hotmail.com': ('smtp-mail.outlook.com', 587),
    'live.com': ('smtp-mail.outlook.com', 587),
}
# How each provider calls the password used here.
CODE_NAMES = {'smtp.gmail.com': 'Gmail 的“应用专用密码”（需先开两步验证）',
              'smtp.qq.com': 'QQ 邮箱的“授权码”（设置 → 账号 → 开启 SMTP 服务后生成）',
              'smtp.163.com': '163 邮箱的“授权码”（设置 → POP3/SMTP/IMAP → 开启 SMTP 服务后生成）',
              'smtp.126.com': '126 邮箱的“授权码”（设置 → POP3/SMTP/IMAP → 开启 SMTP 服务后生成）'}
# Taken = the program decided it is a question (收到 due or sent) or has planned it.
TAKEN = ("status != 'IGNORED' AND (ack_state IN ('DUE','SENT') OR status IN "
         "('CLASSIFIED','NEEDS_CONTEXT','ANSWERING','ANSWERED','SENDING','SENT'))")
GIVE_UP_AFTER = 8


def password(settings):
    try:
        return (settings.data_dir / 'mail.key').read_text(encoding='utf-8').strip()
    except OSError:
        return ''


def save_password(settings, value):
    path = settings.data_dir / 'mail.key'
    value = re.sub(r'\s+', '', value or '')   # Google shows app passwords as "abcd efgh ijkl mnop"
    if not value:
        path.unlink(missing_ok=True)
        return False
    temporary = path.with_suffix('.key.tmp')
    temporary.write_bytes(value.encode('utf-8'))
    os.replace(temporary, path)
    return True


def server(settings):
    """(host, port) to send through, or (None, None) when it cannot be told from the address."""
    domain = settings.mail_address.strip().rpartition('@')[2].lower()
    preset = PRESETS.get(domain, (None, None))
    host = settings.mail_smtp_host.strip() or preset[0]
    port = settings.mail_smtp_port or (preset[1] if host == preset[0] else 465)
    return (host, port) if host else (None, None)


def recipients(settings):
    listed = [a.strip() for a in re.split(r'[,，;；\s]+', settings.mail_notice_to or '') if a.strip()]
    return listed or [settings.mail_address.strip()]


def ready(settings):
    return bool(settings.mail_address.strip() and password(settings) and server(settings)[0])


def explain(error, host=None):
    if isinstance(error, smtplib.SMTPAuthenticationError):
        return ('邮箱拒绝登录：请确认填的是' + CODE_NAMES.get(host, '邮箱的授权码或应用专用密码，并已在邮箱设置里开启 SMTP')
                + '，不是登录密码')
    if isinstance(error, smtplib.SMTPNotSupportedError):
        return f'{host} 不支持加密连接，没有发送；请换成 465 端口或这个邮箱给的加密端口'
    if isinstance(error, (TimeoutError, OSError)) and not isinstance(error, smtplib.SMTPException):
        return f'连不上发信服务器 {host}（{type(error).__name__}）'
    return f'{type(error).__name__}: {error}'[:300]


def send(settings, mails):
    """mails: [(subject, body)]. One connection for all of them."""
    sender = settings.mail_address.strip()
    host, port = server(settings)
    context = ssl.create_default_context()
    if port == 465:
        smtp = smtplib.SMTP_SSL(host, port, timeout=30, context=context)
    else:
        smtp = smtplib.SMTP(host, port, timeout=30)
    with smtp:
        if port != 465:
            smtp.starttls(context=context)   # the code never goes out unencrypted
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
    if not settings.mail_address.strip():
        raise ValueError('请先填写发信邮箱并保存设置')
    if not server(settings)[0]:
        raise ValueError('这个邮箱没有内置的发信服务器，请填写 SMTP 服务器并保存设置')
    if not password(settings):
        raise ValueError('请先保存授权码 / 应用专用密码')
    started = time.time()
    try:
        send(settings, [('Answer Autopilot 测试邮件',
                         '这是收题通知的测试邮件。开启“收题后发邮件”后，每收下一道题会发一封，'
                         '只写群名、题号和时间。\n')])
    except Exception as error:
        return dict(ok=False, error=explain(error, server(settings)[0]), seconds=round(time.time() - started, 1))
    return dict(ok=True, to=recipients(settings), seconds=round(time.time() - started, 1))


class Notifier(threading.Thread):
    """Polls for newly taken questions and mails one notice per question."""

    def __init__(self, api, stopping, every=10):
        super().__init__(name='mail-notice', daemon=True)
        self.api, self.stopping, self.every = api, stopping, every

    def run(self):
        while not self.stopping.wait(self.every):
            try:
                self.tick()
            except Exception as error:       # a mail problem never stops the service
                log.warning('mail notice: %s', error)

    def tick(self, now=None):
        settings, store = self.api.settings, self.api.store
        now = now or time.time()
        if not (settings.mail_notice_enabled and ready(settings)):
            # Off: no backlog piles up. Turning it on starts from the next question.
            store.run("DELETE FROM kv WHERE key='mail_notice:from'")
            return 0
        start = store.get('mail_notice:from')
        if start is None:
            store.put('mail_notice:from', store.one('SELECT MAX(id) n FROM questions')['n'] or 0)
            return 0
        rows = store.all(f"SELECT q.id, q.group_name, q.created_at, k.value FROM questions q "
                         f"LEFT JOIN kv k ON k.key='mail_notice:' || q.id "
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
            reason = explain(error, server(settings)[0])
            if store.get('mail_notice:error') != reason:
                store.put('mail_notice:error', reason)
                store.event('WARN', f'收题邮件没发出去，稍后重试：{reason}')
            for row, state in due:
                tries = state.get('tries', 0) + 1
                if tries >= GIVE_UP_AFTER:
                    store.put(f'mail_notice:{row["id"]}', dict(gave_up=now, error=reason))
                    store.event('WARN', f'题目 #{row["id"]} 的收题邮件重试 {tries} 次仍未发出，不再发', row['id'],
                                row['group_name'])
                else:
                    store.put(f'mail_notice:{row["id"]}', dict(tries=tries, next=now + min(600, 30 * 2 ** (tries - 1)),
                                                               error=reason))
            return 0
        if store.get('mail_notice:error'):
            store.run("DELETE FROM kv WHERE key='mail_notice:error'")
            store.event('INFO', '收题邮件恢复正常')
        for row, _ in due:
            store.put(f'mail_notice:{row["id"]}', dict(sent=now))
            store.event('INFO', '已发收题邮件', row['id'], row['group_name'])
        return len(due)
