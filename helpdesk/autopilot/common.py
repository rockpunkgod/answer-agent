"""Small helpers shared by the reader, pipeline, delivery and scheduler."""
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

OPEN = ('COLLECTING', 'READY', 'CLASSIFYING', 'ANSWERING', 'ANSWERED', 'SENDING')


class NavigationError(RuntimeError):
    pass


class ViewportInterrupted(NavigationError):
    """Retry the window operation without widening the cursor search."""


def in_duty(settings, moment=None):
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
    rest = re.sub(r'[@＠]\S+', '', text).lower()
    rest = re.sub(r'[\W_]+', '', rest)      # spaces, punctuation, emoji
    rest = _ACK_FILLER.sub('', rest)
    return bool(rest) and bool(_ACK_WORDS.fullmatch(rest))
