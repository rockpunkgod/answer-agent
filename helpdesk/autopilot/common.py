"""Small helpers shared by the reader, pipeline, delivery and scheduler."""
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

OPEN = ('COLLECTING', 'READY', 'CLASSIFYING', 'ANSWERING', 'ANSWERED', 'SENDING')


class NavigationError(RuntimeError):
    pass


class ViewportInterrupted(NavigationError):
    """Retry the window operation without widening the cursor search."""


def group_on(settings, group):
    """Whether a group is worked on now: its switch, or in test mode only the test group."""
    if getattr(settings, 'test_mode', False):
        return group['name'] == (getattr(settings, 'test_group', '') or '测试')
    return bool(group['enabled'])


def in_duty(settings, moment=None):
    if getattr(settings, 'test_mode', False):
        return True     # test mode: all day, only the test group (group_on)
    spec = (settings.duty_hours or '').strip()
    if not spec:
        return True
    try:
        start, end = [datetime.strptime(p.strip(), '%H:%M').time() for p in spec.split('-')]
        zone = ZoneInfo(settings.duty_timezone)
        current = moment or datetime.now(zone)
        if current.tzinfo is not None:
            current = current.astimezone(zone)
    except (ValueError, KeyError):
        return True
    try:
        weekend_start = datetime.strptime(settings.weekend_duty_start, '%H:%M').time() if settings.weekend_duty_start else start
    except (TypeError, ValueError):
        weekend_start = start
    local_time = current.replace(tzinfo=None)
    # Midnight belongs to the shift that opened the previous calendar day.
    for day in (current.date(), current.date() - timedelta(days=1)):
        opens = weekend_start if day.weekday() >= 5 else start
        begin = datetime.combine(day, opens)
        end_day = day + timedelta(days=1) if opens >= end else day
        if begin <= local_time < datetime.combine(end_day, end):
            return True
    return False


_LOOKALIKE = str.maketrans({'l': 'i', '1': 'i', '|': 'i', '!': 'i', '0': 'o'})


def _plain(fingerprint):
    return (fingerprint or '').translate(_LOOKALIKE)


def _row(message):
    return dict(kind=message.kind, side=message.side, sender=message.sender, fingerprint=message.fingerprint)


_ACK_FILLER = re.compile(r'老师|同学|您|你|呀|啊|啦|呢|哒|哈+|~|～')
_ACK_WORDS = re.compile(r'(?:嗯+|恩+|哦+|噢+|喔+|好+|好滴|好嘞|好吧|行|可以|收到|明白|懂|知道|了解|谢+|感谢|多谢|辛苦'
                        r'|ok(?:ay)?|ok+|嗯呢|是的?|对|thanks?|thankyou|thx|了|的)+')


def bare_ack(text):
    """A student's 嗯嗯 / 好的 / 谢谢老师 / 懂了 on its own: nothing to answer.

    Decided here, not by the local model: with the conversation around it the
    model took a 嗯嗯 sent while our answer was going out for a follow-up
    question and it got its own 收到 (11-19 #41). Anything else (a question
    mark, 不懂, a number, any other word) is not a bare acknowledgement.
    """
    text = text or ''
    if re.search(r'[?？吗不没]', text):
        return False
    rest = re.sub(r'[@＠]\S+', '', text).replace('[表情]', '好').lower()    # 👌 / 👍 alone
    rest = re.sub(r'[\W_]+', '', rest)      # spaces, punctuation, emoji
    rest = _ACK_FILLER.sub('', rest)
    return bool(rest) and bool(_ACK_WORDS.fullmatch(rest))


_CN = {'一': 1, '二': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9}


def _cn(text):
    """三十四 -> 34, 十二 -> 12, 七 -> 7."""
    if '十' not in text:
        return _CN.get(text)
    tens, _, ones = text.partition('十')
    return (_CN.get(tens, 1) if tens else 1) * 10 + (_CN.get(ones, 0) if ones else 0)


def question_numbers(text):
    """Question numbers a student names: 36, 第41题, 27题、31题, 36-40, 第三十四题 (not 25000, 10/21, 15分)."""
    out = set()
    for a, b in re.findall(r'(?<![\d./:：])(\d{1,3})(?:\s*[-~—–到至]\s*(\d{1,3}))?(?![\d./:：%"”″]|\s*[分道篇处张页点年月日人秒])', text or ''):
        a, b = int(a), int(b or a)
        out.update(range(a, b + 1) if 0 <= b - a <= 20 else (a,))
    for m in re.finditer(r'第([一二三四五六七八九十]{1,4})\s*[题空]', text or ''):
        value = _cn(m.group(1))
        if value:
            out.add(value)
    return out


_QUOTED = re.compile(r'^\s*([^\s()（）:：]{1,30})[(（]\1[)）]\s*[:：]')


def quoted_text(text):
    """A message that is someone else's words pasted or quoted inline: "晨晨老师(晨晨老师): @千遇同学，先看第6空…".

    Its numbers and requests are not the student's (11-19 #19 planned "第6空"
    from a teacher's reply the student had quoted).
    """
    return bool(_QUOTED.match(text or ''))


def settled_numbers(text):
    """Numbers the student says need no explaining: "57和61，我看完答案就明白了"."""
    out = set()
    for sentence in re.split(r'[。！!？?；;\n]', text or ''):
        if re.search(r'明白了|懂了|会了|不用讲|不用看|没问题了', sentence) and not re.search(r'为什么|为啥|怎么|吗|不懂|没懂', sentence):
            out |= question_numbers(sentence)
    return out


def late_questions(store, settings, now=None):
    """Questions past their deadline: 收到 later than ack_deadline_minutes, or not answered within answer_deadline_minutes.

    Counted from the student's first message (questions.created_at). A question
    still being collected is not late for 收到 yet (the student is still sending).
    """
    import time as _time
    now = now or _time.time()
    out = []
    for row in store.all("SELECT id, group_name, student, status, ack_state, created_at FROM questions WHERE status IN "
                         "('COLLECTING','READY','CLASSIFYING','NEEDS_CONTEXT','CLASSIFIED','ANSWERING','ANSWERED','SENDING')"):
        try:
            start = datetime.fromisoformat(row['created_at']).timestamp()
        except (TypeError, ValueError):
            continue
        # Regenerated or reclassified from the workbench: the clock restarts then.
        age = now - max(start, store.get(f'deadline_from:{row["id"]}') or 0)
        if age > settings.answer_deadline_minutes * 60:
            out.append(dict(row, kind='answer', minutes=int(age // 60)))
        elif (age > settings.ack_deadline_minutes * 60 and row['status'] != 'COLLECTING'
              and row['ack_state'] in ('PENDING', 'DUE')):
            out.append(dict(row, kind='ack', minutes=int(age // 60)))
    return out
