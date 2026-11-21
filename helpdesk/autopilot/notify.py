"""Alert mail when the program is unsure (警告) or something failed (报错).

Every WARN / ERROR event is put in one of the categories below. The mail
carries only the level, the category's fixed label, the question number and
the time: no group, no student name, no message text, no photos. The same
category for the same question is mailed at most once an hour. Runs in the
service process, reads the database every few seconds, never holds anything up.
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

# (code, level, label, pattern on the event text). First match wins; the level
# here is what the mail says, whatever level the event was logged at.
# 报错 = it failed, or is stuck until a person looks; 警告 = the program was
# unsure or fell back to a second-best way and carried on by itself.
CATEGORIES = [
    ('mail', None, '提醒邮件自己没发出去（不发邮件）', r'提醒邮件'),
    ('failed', 'ERROR', '题目失败：重试用完、超过答题时限仍没答出', r'已标记失败'),
    ('answer_late', 'ERROR', '答完超时', r'还没答完（时限'),
    ('model_key', 'ERROR', 'DeepSeek 用不了：Key 缺失、无效或余额不足', r'DEEPSEEK_API_KEY_MISSING|HTTP_401|HTTP_402'),
    ('window_error', 'ERROR', '程序异常：窗口任务出错', r'窗口任务出错'),
    ('worker', 'ERROR', '工作进程意外退出或卡住，已自动重启', r'工作进程'),
    ('needs_person', 'ERROR', '需要人处理：要在工作台决定', r'请在工作台'),
    ('writing_unit', 'ERROR', '有一篇作文没答出', r'作文单元.*仍待答'),
    ('ack_late', 'WARN', '回“收到”超时', r'还没回“收到”（时限'),
    ('missed', 'WARN', '可能漏收：未读条数和读到的对不上', r'请留意是否漏收'),
    ('too_tall', 'WARN', '有一条消息太长没读全，先跳过了', r'没能读全'),
    ('cursor', 'WARN', '没找到已读位置，改按当前画面或首次读取规则继续', r'已读位置|未能确认视口|重新定位已读消息'),
    ('send_unsure', 'WARN', '发送结果不确定：可能重复或漏发一段', r'仍无法确认|两次核对都不在群里|逐字核对不上'),
    ('no_question_text', 'WARN', '题面不全：往前没找到题面', r'没找到.*题面|往前找题面失败'),
    ('reading_gap', 'WARN', '识别缺口：照片文字没读全或选项对不上', r'识别缺口|选项核对'),
    ('summary_check', 'WARN', '讲解和汇总对不上（不拦发送）', r'不拦发送'),
    ('vision', 'WARN', '看图没成功，改用文字识别', r'看图判对错|原图清点|作文模型未能读取'),
    ('fallback_model', 'WARN', '本地模型或话术生成不可用，已改用备用办法', r'本地意图判断不可用|本地解析学生原话不可用|写重发话术失败'),
    ('photo', 'WARN', '没找到照片原图', r'没找到原图|未定位到照片'),
    ('record', 'WARN', '转发的聊天记录没读出', r'聊天记录'),
    ('group_missing', 'WARN', '在企业微信里找不到群', r'GROUP_NOT_FOUND|找不到这个群'),
    ('send_retry', 'WARN', '发送出错，稍后重试', r'发送出错|回“收到”失败'),
    ('model_retry', 'WARN', '模型调用出错，稍后重试', r'^题目 #\d+：.*秒后重试'),
    ('read_retry', 'WARN', '读取出错，稍后重试', r'秒后再读|秒后重试'),
    ('archive', 'WARN', '整理归档失败', r'整理失败'),
]
OTHER = {'WARN': ('other_warn', 'WARN', '其他警告'), 'ERROR': ('other_error', 'ERROR', '其他报错')}
LEVEL_NAMES = {'WARN': '警告', 'ERROR': '报错'}
QUIET_SECONDS = 3600     # same category, same question: one mail an hour
SETTLE_SECONDS = 30      # wait this long so one incident goes out as one mail
GIVE_UP_AFTER = 8


def classify(level, text):
    """(code, level, label) for a WARN / ERROR event; level None = never mailed."""
    for code, mail_level, label, pattern in CATEGORIES:
        if re.search(pattern, text or ''):
            return code, mail_level, label
    return OTHER['ERROR' if level == 'ERROR' else 'WARN']


def categories():
    """For the settings page: what is mailed, at which level."""
    rows = [dict(level=LEVEL_NAMES[lv], label=label) for code, lv, label, _ in CATEGORIES if lv]
    return rows + [dict(level=LEVEL_NAMES[lv], label=label + '（没归进上面任何一类的）') for code, lv, label in OTHER.values()]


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


def send(settings, subject, body):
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
        message = EmailMessage()
        message['From'] = formataddr(('Answer Autopilot', sender))
        message['To'] = ', '.join(recipients(settings))
        message['Subject'] = subject
        message.set_content(body)
        smtp.send_message(message)


def _clock(value):
    try:
        return datetime.fromisoformat(value).astimezone().strftime('%Y-%m-%d %H:%M')
    except (TypeError, ValueError):
        return str(value or '')[:16]


def compose(items):
    """One mail for a batch of alerts: level, category, question number, time."""
    items = sorted(items, key=lambda i: (i['level'] != 'ERROR', i['at']))
    head = items[0]
    count = {lv: sum(i['level'] == lv for i in items) for lv in ('ERROR', 'WARN')}
    subject = (f'[{LEVEL_NAMES[head["level"]]}] {head["label"]}' + (f' #{head["question"]}' if head['question'] else '')
               + (f' 等 {len(items)} 条' if len(items) > 1 else ''))
    lines = [f'{LEVEL_NAMES[i["level"]]}  {_clock(i["at"])}  ' + (f'#{i["question"]}  ' if i['question'] else '') + i['label']
             for i in items]
    tally = '，'.join(f'{LEVEL_NAMES[lv]} {n} 条' for lv, n in count.items() if n)
    return subject, '\n'.join(lines) + f'\n\n共 {tally}。同一类问题、同一道题一小时内只提醒一次；按时间在运行日志里查详情。\n'


def test(settings):
    if not settings.mail_address.strip():
        raise ValueError('请先填写发信邮箱并保存设置')
    if not server(settings)[0]:
        raise ValueError('这个邮箱没有内置的发信服务器，请填写 SMTP 服务器并保存设置')
    if not password(settings):
        raise ValueError('请先保存授权码 / 应用专用密码')
    started = time.time()
    try:
        send(settings, 'Answer Autopilot 测试邮件',
             '这是提醒邮件的测试邮件。开启后，程序拿不准（警告）或出错（报错）时发邮件，'
             '只写级别、类别、题号和时间。\n')
    except Exception as error:
        return dict(ok=False, error=explain(error, server(settings)[0]), seconds=round(time.time() - started, 1))
    return dict(ok=True, to=recipients(settings), seconds=round(time.time() - started, 1))


class Notifier(threading.Thread):
    """Reads new WARN / ERROR events, classifies them and mails them in batches."""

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
            # Off: no backlog piles up. Turning it on starts from the next event.
            store.run("DELETE FROM kv WHERE key IN ('mail_notice:event','mail_notice:pending')")
            return 0
        cursor = store.get('mail_notice:event')
        if cursor is None:
            store.put('mail_notice:event', store.one('SELECT MAX(id) n FROM events')['n'] or 0)
            return 0
        rows = store.all("SELECT id, at, level, text, question_id FROM events WHERE id>? AND level IN ('WARN','ERROR') "
                         "ORDER BY id LIMIT 500", (cursor,))
        pending = store.get('mail_notice:pending') or dict(items=[], tries=0, next=0)
        quiet = store.get('mail_notice:quiet') or {}
        wanted = ('ERROR',) if settings.mail_min_level == 'ERROR' else ('ERROR', 'WARN')
        for row in rows:
            code, level, label = classify(row['level'], row['text'])
            if level not in wanted:
                continue
            number = row['question_id'] or (lambda m: int(m[1]) if m else None)(re.search(r'#(\d+)', row['text'] or ''))
            key = f'{code}:{number or ""}'
            if now - quiet.get(key, 0) < QUIET_SECONDS:
                continue
            quiet[key] = now
            pending['items'].append(dict(at=row['at'], level=level, label=label, question=number, queued=now))
        if rows:
            store.put('mail_notice:quiet', {k: v for k, v in quiet.items() if now - v < QUIET_SECONDS})
            store.put('mail_notice:event', rows[-1]['id'])
            store.put('mail_notice:pending', pending)
        items = pending['items']
        if not items or now - min(i['queued'] for i in items) < SETTLE_SECONDS or pending['next'] > now:
            return 0
        try:
            send(settings, *compose(items))
        except Exception as error:
            reason = explain(error, server(settings)[0])
            pending['tries'] += 1
            if store.get('mail_notice:error') != reason:
                store.put('mail_notice:error', reason)
                store.event('WARN', f'提醒邮件没发出去，稍后重试：{reason}')
            if pending['tries'] >= GIVE_UP_AFTER:
                store.event('WARN', f'提醒邮件重试 {pending["tries"]} 次仍未发出，这 {len(items)} 条不再发')
                pending = dict(items=[], tries=0, next=0)
            else:
                pending['next'] = now + min(600, 30 * 2 ** (pending['tries'] - 1))
            store.put('mail_notice:pending', pending)
            return 0
        if store.get('mail_notice:error'):
            store.run("DELETE FROM kv WHERE key='mail_notice:error'")
            store.event('INFO', '提醒邮件恢复正常')
        store.put('mail_notice:pending', dict(items=[], tries=0, next=0))
        log.info('mail notice: sent %d alerts', len(items))
        return len(items)
