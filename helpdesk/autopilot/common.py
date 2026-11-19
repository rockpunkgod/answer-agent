"""Small helpers shared by the reader, pipeline, delivery and scheduler."""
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
