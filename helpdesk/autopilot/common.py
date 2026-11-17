"""Small helpers shared by the reader, pipeline, delivery and scheduler."""
from datetime import datetime
from zoneinfo import ZoneInfo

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


_LOOKALIKE = str.maketrans({'l': 'i', '1': 'i', '|': 'i', '!': 'i', '0': 'o'})


def _plain(fingerprint):
    return (fingerprint or '').translate(_LOOKALIKE)


def _row(message):
    return dict(kind=message.kind, side=message.side, sender=message.sender, fingerprint=message.fingerprint)
