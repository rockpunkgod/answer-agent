"""Read cursor framework: where did we stop reading a group, from several kinds of evidence.

Design and rollout: docs/read-cursor.md. The default shadow mode records
differences while the legacy reader still owns ingestion. Read-cursor evidence
is independent of the send journal: only verified delivery appends to the
ledger; matching a read boundary can never acknowledge or resubmit a send.
"""
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import re
import stat
from tempfile import SpooledTemporaryFile
import time
from typing import Optional

from .common import ViewportInterrupted, _row
from .store import event_timestamp

log = logging.getLogger('autopilot')

PARSER_VERSION = 4          # bump with every vision.parse_chat change that alters fingerprints


# ---- comparison helpers (standalone so replay needs no window) ---------------------------------
def text_key(text):
    from . import vision
    return vision.text_key(text or '')


def similar(a, b):
    from . import vision
    return vision.similar(a, b)


def hamming(a, b):
    from . import vision
    return vision.hamming(a, b)


_LOOKALIKE = str.maketrans({'l': 'i', '1': 'i', '|': 'i', '!': 'i', '0': 'o'})


def plain(fingerprint):
    return (fingerprint or '').translate(_LOOKALIKE)


# ---- clocks ------------------------------------------------------------------------------------------
_RELATIVE = re.compile(r'^(今天|昨天|前天|星期[一二三四五六日天])?(\d{1,2})[:：](\d{2})$')
_DATED = re.compile(r'^(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日\s*(\d{1,2})[:：](\d{2})$')


def clock_time(label, observed_at):
    """A centred WeCom time label as an absolute local datetime (minute precision), or None.

    Handles "21:57", "昨天0:34", "星期二 9:05", "11月10日 23:15", "2025年12月30日 10:00".
    """
    text = re.sub(r'\s+', '', label or '')
    try:
        seen = datetime.fromisoformat(observed_at) if isinstance(observed_at, str) else observed_at
    except (TypeError, ValueError):
        return None
    if not seen:
        return None
    hit = _DATED.match(text)
    if hit:
        year = int(hit.group(1)) if hit.group(1) else (seen.year if int(hit.group(2)) <= seen.month else seen.year - 1)
        try:
            return datetime(year, int(hit.group(2)), int(hit.group(3)), int(hit.group(4)), int(hit.group(5)), tzinfo=seen.tzinfo)
        except ValueError:
            return None
    hit = _RELATIVE.match(text)
    if not hit:
        return None
    day, hour, minute = hit.groups()
    if int(hour) >= 24 or int(minute) >= 60:
        return None
    base = seen.date()
    if day and day.startswith('星期'):
        base -= timedelta(days=(base.weekday() - '一二三四五六日'.index(day[-1].replace('天', '日'))) % 7)
    else:
        base -= timedelta(days={'昨天': 1, '前天': 2}.get(day, 0))
    stamp = datetime(base.year, base.month, base.day, int(hour), int(minute), tzinfo=seen.tzinfo)
    if not day and seen.tzinfo and stamp > seen + timedelta(minutes=5):
        stamp -= timedelta(days=1)      # a bare clock is never in the future (captured before midnight)
    return stamp


# ---- observations and state -----------------------------------------------------------------------
@dataclass
class Observation:
    side: str                       # left / right / center
    kind: str                       # text / image / record / other
    sender: str = ''
    fingerprint: str = ''           # vision fingerprint (text_key for text, dhash for images)
    text: str = ''                  # OCR text (centre labels keep it: they carry clocks)
    clock: Optional[str] = None     # ISO minute of the nearest time label above (for non-centre rows)
    y: int = 0
    cut: bool = False
    page: int = 0                   # 0 = the latest screen, 1 = one page up, ...
    ledger_id: Optional[int] = None
    parser_version: int = PARSER_VERSION

    @classmethod
    def from_message(cls, message, page=0):
        return cls(side=message.side, kind=message.kind, sender=message.sender or '',
                   fingerprint=message.fingerprint or '', text=message.text or '',
                   y=int(message.box[1]) if getattr(message, 'box', None) else 0,
                   cut=bool(getattr(message, 'cut', False)), page=page)

    @classmethod
    def from_row(cls, row):
        """A stored `messages` row (or a read_boundary tail entry)."""
        return cls(side=row.get('side') or '', kind=row.get('kind') or '', sender=row.get('sender') or '',
                   fingerprint=row.get('fingerprint') or '', text=row.get('text') or '',
                   clock=row.get('clock'), parser_version=int(row.get('parser_version') or 1))

    def to_dict(self):
        return asdict(self)


def annotate_clocks(observations, observed_at):
    """Give every non-centre observation the time of the nearest label above it."""
    current = None
    for o in observations:
        if o.side == 'center':
            stamp = datetime.fromisoformat(o.clock) if o.clock else clock_time(o.text, observed_at)
            if stamp:
                current = o.clock = stamp.isoformat(timespec='minutes')
        else:
            o.clock = o.clock or current
    return observations


def observations_from_messages(messages, observed_at, page=0):
    return annotate_clocks([Observation.from_message(m, page) for m in messages], observed_at)


@dataclass
class CursorState:
    """What we keep about the read boundary (replaces kv read_boundary:{group})."""
    observations: list = field(default_factory=list)   # oldest -> newest, the last K before the boundary
    boundary_time: Optional[str] = None                 # ISO minute of the last read message, from labels
    last_ledger_id: Optional[int] = None
    saved_at: Optional[str] = None
    version: int = 1
    parser_version: int = PARSER_VERSION

    @classmethod
    def captured(cls, messages, observed_at, ledger):
        observations = observations_from_messages(messages, observed_at)
        last = next((o for o in reversed(observations) if o.side != 'center'), None)
        ledger_id = None
        if last and last.side == 'right' and last.kind == 'text':
            matches = [entry for entry in ledger if ledger_covers(last, entry)]
            if len(matches) == 1:
                last.ledger_id = ledger_id = matches[0]['id']
        clock = next((o.clock for o in reversed(observations) if o.clock), None)
        return cls(observations=observations[-32:], boundary_time=clock, last_ledger_id=ledger_id,
                   saved_at=observed_at)

    def to_dict(self):
        return dict(asdict(self), observations=[o.to_dict() if isinstance(o, Observation) else o for o in self.observations])

    @classmethod
    def from_dict(cls, value):
        value = dict(value or {})
        value['observations'] = [o if isinstance(o, Observation) else Observation(**o) for o in value.get('observations') or []]
        return cls(**{k: v for k, v in value.items() if k in cls.__dataclass_fields__})

    @classmethod
    def from_legacy(cls, saved, tail):
        """Build from today's data: kv read_boundary (newest-first screen tail) and DB tail rows (newest first)."""
        if saved and saved.get('cursor_state'):
            return cls.from_dict(saved['cursor_state'])
        rows = list(reversed((saved or {}).get('tail') or [])) or list(reversed(tail or []))[-32:]
        observations = [Observation.from_row(r) for r in rows]
        seen = (rows[-1].get('seen_at') if rows else None) or (tail[0].get('seen_at') if tail else None)
        annotate_clocks(observations, seen)
        clocks = [o.clock for o in observations if o.clock]
        return cls(observations=observations, boundary_time=clocks[-1] if clocks else None, saved_at=seen)


# ---- the send ledger ---------------------------------------------------------------------------------
class SendLedger:
    """Recent receipts for the cursor, with evicted answer receipts retained by question."""
    CAP = 300

    def __init__(self, store):
        self.store = store

    def append(self, group, text, *, question_id=None, index=None, kind='answer'):
        key = f'send_ledger:{group}'
        entries = self.store.get(key) or []
        if question_id is not None:
            for entry in reversed(entries):
                if (entry['question_id'], entry['kind'], entry['index'], entry['text']) == (question_id, kind, index, text):
                    return entry['id']
        next_id = (entries[-1]['id'] + 1) if entries else 1
        entries.append(dict(id=next_id, at=datetime.now().astimezone().isoformat(timespec='seconds'),
                            question_id=question_id, index=index, kind=kind, text=text))
        # All callers append inside the delivery transaction. Preserve the exact
        # version and time before trimming the small window used by the reader.
        for old in entries[:-self.CAP]:
            if old.get('kind') == 'answer' and type(old.get('question_id')) is int:
                archive_key = f'sent_answer_receipts:{group}:{old["question_id"]}'
                archive = self.store.get(archive_key) or []
                archive.append(old)
                self.store.put(archive_key, archive)
        self.store.put(key, entries[-self.CAP:])
        return next_id

    def recent(self, group, n=60):
        return (self.store.get(f'send_ledger:{group}') or [])[-n:]

    def answers_before(self, group, until, *, question_ids=None, through_question=None):
        """Confirmed answer text available when the student wrote, including older revisions."""
        if not until:
            return []
        cutoff = event_timestamp(until)
        if cutoff is None:
            return []
        if question_ids is not None and not question_ids:
            return []
        query = ("SELECT a.value FROM questions q JOIN kv a ON a.key='sent_answer_receipts:' || "
                 "q.group_name || ':' || q.id WHERE q.group_name=?")
        args = [group]
        if question_ids is not None:
            query += ' AND q.id IN (' + ','.join('?' for _ in question_ids) + ')'
            args.extend(question_ids)
        if through_question is not None:
            query += ' AND q.id<=?'
            args.append(through_question)
        # Read both sides of a rollover in a single SQLite snapshot.
        query += ' UNION ALL SELECT value FROM kv WHERE key=?'
        args.append(f'send_ledger:{group}')
        result = []
        entries = (entry for row in self.store.all(query, args) for entry in json.loads(row['value']))
        for e in entries:
            if (isinstance(e, dict) and e.get('kind') == 'answer' and type(e.get('question_id')) is int
                    and isinstance(e.get('text'), str) and isinstance(e.get('at'), str)):
                sent = event_timestamp(e['at'])
                if (sent is not None and sent <= cutoff
                        and (question_ids is None or e['question_id'] in question_ids)
                        and (through_question is None or e['question_id'] <= through_question)):
                    result.append(e)
        return sorted(result, key=lambda e: e.get('id', 0))


# ---- decisions ------------------------------------------------------------------------------------------
@dataclass
class Candidate:
    boundary: int            # index in the view of the last already-read observation (-1 = all new)
    score: float
    signal: str              # ledger / sequence / clock
    detail: dict = field(default_factory=dict)


@dataclass
class Decision:
    kind: str                # ledger / sequence / clock / stale / first_read / page_more / abort
    boundary: Optional[int] = None
    confidence: float = 0.0
    reason: str = ''
    candidates: list = field(default_factory=list)
    vetoes: list = field(default_factory=list)

    def new(self, view):
        # Paging, abstention and first-read fallback grant no unread suffix.
        return [] if self.boundary is None else view[self.boundary + 1:]

    def to_dict(self):
        return dict(asdict(self), candidates=[asdict(c) for c in self.candidates])


def quote_variant(a, b, *, long_need=0.8, short_need=0.88):
    """The same text bubble captured once with its quote bar and once as plain text.

    A quoted reply is stored as "<reply>|<first 20 of the quote>" (text keys are
    alphanumeric, so "|" only separates). When a later capture misses the bar, the
    whole bubble reads as one text that holds the quote head and ends with the reply.
    11-26 #186: the record no longer matched the screen and 2群 lost its read
    position for four minutes.
    """
    if not a or not b or (a.count('|') == 1) == (b.count('|') == 1):
        return False
    quoted, whole = (a, b) if '|' in a else (b, a)
    reply, _, head = quoted.partition('|')
    reply, head, whole = plain(reply), plain(head), plain(whole)
    start = whole.find(head) if len(head) >= 6 else -1
    if len(reply) < 2 or start < 0 or start + len(head) > len(whole) - len(reply):
        return False
    tail = whole[-len(reply):]
    need = long_need if len(reply) >= 30 else short_need
    return tail == reply or (len(reply) >= 6 and similar(tail, reply) >= need)


def same(a, b, *, long_need=0.8, short_need=0.88):
    """Baseline comparison of two observations (mirrors reader._same)."""
    if a.kind != b.kind or a.side != b.side:
        return False
    if a.side == 'left' and a.sender and b.sender and a.sender != b.sender and similar(a.sender, b.sender) < 0.8:
        return False
    if a.kind == 'image':
        return bool(a.fingerprint and b.fingerprint) and hamming(a.fingerprint, b.fingerprint) <= 40
    x, y = plain(a.fingerprint), plain(b.fingerprint)
    if not x or not y:
        return False
    need = long_need if min(len(x), len(y)) >= 30 else short_need
    return (x == y or (min(len(x), len(y)) >= 6 and similar(x, y) >= need)
            or quote_variant(a.fingerprint, b.fingerprint, long_need=long_need, short_need=short_need))


def covers(bubble_text, sent_text):
    """Does a bubble show (nearly all of) a message we sent? Same bar as delivery._receipt_match."""
    actual, expected = text_key(bubble_text), text_key(sent_text)
    if not actual or not expected:
        return False
    if actual == expected:
        return True
    coverage = min(len(actual), len(expected)) / max(len(actual), len(expected))
    return len(expected) >= 20 and coverage >= 0.92 and similar(actual, expected) >= 0.9


def ledger_covers(bubble, entry):
    body = entry['text']
    if entry.get('kind') == 'ack':
        # Shared unaddressed ACKs do not identify a particular conversation turn.
        return body.lstrip().startswith(('@', '＠')) and text_key(bubble.text or bubble.fingerprint) == text_key(body)
    return covers(bubble.text or bubble.fingerprint, body)


def ack_name_variant(first, second, sender, ack_text):
    """A dropped letter in the addressed receipt. Callers also verify the minute and preceding question."""
    ack = text_key(ack_text)
    if not ack or not first.endswith(ack) or not second.endswith(ack):
        return False
    short, full = sorted((first[:-len(ack)], second[:-len(ack)]), key=len)
    if len(short) < 2 or len(full) != len(short) + 1 or full != text_key(sender):
        return False
    return any(full[:i] + full[i+1:] == short for i in range(len(full)))


class Locator:
    """Score the signals, apply vetoes, decide. Baselines; tune with tools/cursor_replay.py."""
    accept = 0.8
    ambiguity_gap = 0.1
    deep_pages = 15
    anchor_date_veto = '候选位于过早日期'
    following_date_veto = '边界之后出现更早的日期'

    def __init__(self, ack_text='收到'):
        self.ack_text = ack_text

    def locate(self, view, state, ledger=(), *, bottom_confirmed=True, now=None, stale_hours=3.0):
        now = now or datetime.now().astimezone()
        if not bottom_confirmed:
            return Decision('abort', reason='视口未确认在最底部，本次不读')
        candidates = self.match_ledger(view, state, ledger) + self.match_sequence(view, state) + self.match_clock(view, state, now)
        vetoes = []
        kept = []
        for c in candidates:
            why = self.veto(view, c, state, now)
            if why:
                vetoes.append(dict(signal=c.signal, boundary=c.boundary, why=why))
            else:
                kept.append(c)
        kept.sort(key=lambda c: -c.score)
        if kept:
            best = kept[0]
            rival = next((c for c in kept[1:] if c.boundary != best.boundary), None)
            if rival and best.score - rival.score < self.ambiguity_gap:
                vetoes.append(dict(signal=best.signal, boundary=best.boundary, why=f'与候选 {rival.boundary} 分数接近，含糊'))
                kept = []
            elif best.score >= self.accept:
                return Decision(best.signal, best.boundary, best.score, '高置信', candidates, vetoes)
        if self.stale(state, now, stale_hours):
            return Decision('stale', None, 0.0, f'边界早于 {stale_hours:g} 小时，按首次读取规则', candidates, vetoes)
        clock = next((c for c in kept if c.signal == 'clock'), None)
        if clock and state.boundary_time and not self.stale_clock(state, now, stale_hours):
            return Decision('clock', clock.boundary, clock.score, '只有时间标签粗边界', candidates, vetoes)
        if max((o.page for o in view), default=0) < self.deep_pages:
            return Decision('page_more', None, 0.0, '证据不足，往上再翻一屏', candidates, vetoes)
        return Decision('first_read', None, 0.0, '翻页后仍无可靠边界，按首次读取规则', candidates, vetoes)

    # -- signals -------------------------------------------------------------------------------------------
    def match_ledger(self, view, state, ledger):
        # A later send can have unread student bubbles *before* it. Only a send
        # corresponding to the last processed bubble is a read boundary.
        last = next((o for o in reversed(state.observations) if o.side != 'center'), None)
        if not last or last.side != 'right' or last.kind != 'text':
            return []
        entries = [e for e in ledger if ledger_covers(last, e)]
        if len(entries) != 1:
            return []
        entry = entries[0]
        if state.last_ledger_id is not None and entry['id'] != state.last_ledger_id:
            return []
        if state.saved_at and datetime.fromisoformat(entry['at']) > datetime.fromisoformat(state.saved_at):
            return []
        floor = state.boundary_time or state.saved_at
        if floor and datetime.fromisoformat(entry['at']) < datetime.fromisoformat(floor) - timedelta(days=1):
            return []
        matches = [i for i, o in enumerate(view) if o.side == 'right' and o.kind == 'text'
                   and not o.cut and ledger_covers(o, entry)]
        if len(matches) != 1:
            return []
        return [Candidate(matches[0], 0.95, 'ledger', dict(ledger_id=entry['id']))]

    def match_sequence(self, view, state):
        stored = [o for o in state.observations if o.side != 'center']
        if not stored:
            return []
        current = [(i, o) for i, o in enumerate(view) if o.side != 'center' and not o.cut]
        out = []
        for end, (index, o) in enumerate(current):
            if not same(o, stored[-1]):
                last = stored[-1]
                if not (o.side == last.side == 'right' and o.kind == last.kind == 'text'
                        and o.clock and o.clock == last.clock and end and len(stored) >= 2
                        and stored[-2].side == 'left' and stored[-2].kind == 'text'
                        and len(stored[-2].fingerprint) >= 15 and same(current[end-1][1], stored[-2])
                        and ack_name_variant(o.fingerprint, last.fingerprint, stored[-2].sender, self.ack_text)):
                    continue
            run = 1
            while run <= end and run < len(stored) and same(current[end - run][1], stored[-1 - run]):
                run += 1
            long_text = o.kind == 'text' and len(o.fingerprint) >= 15
            if run < 2 and not long_text:
                continue
            clock_match = o.clock and o.clock == stored[-1].clock
            score = min(0.92, 0.57 + 0.12 * run + (0.1 if long_text else 0)
                        + (0.06 if len(o.fingerprint) >= 30 and long_text else 0)
                        + (0.08 if clock_match else 0)) - 0.02 * o.page
            out.append(Candidate(index, round(score, 3), 'sequence', dict(run=run, page=o.page)))
        return out

    @staticmethod
    def stale_clock(state, now, hours):
        return hours > 0 and now - datetime.fromisoformat(state.boundary_time) > timedelta(hours=hours)

    def match_clock(self, view, state, now):
        if not state.boundary_time:
            return []
        boundary = datetime.fromisoformat(state.boundary_time)
        previous = None
        for index, o in enumerate(view):
            if o.side != 'center':
                continue
            stamp = datetime.fromisoformat(o.clock) if o.clock else clock_time(o.text, now)
            if stamp is None:
                continue
            if stamp > boundary:
                # A screen starting after the boundary can hide earlier unread
                # pages. A label in the same minute cannot order its bubbles.
                if previous is not None and previous < boundary:
                    return [Candidate(index - 1, 0.6, 'clock', dict(minute=stamp.isoformat()))]
                if previous == boundary:
                    return [Candidate(index - 1, 0.6, 'clock', dict(ambiguous_minute=True))]
                return []
            previous = stamp
        return []

    # -- checks ---------------------------------------------------------------------------------------------
    def veto(self, view, candidate, state, now):
        """Reasons a candidate cannot be the boundary (None = allowed)."""
        if candidate.detail.get('ambiguous_minute'):
            return 'ambiguous_minute'
        floor = None
        try:
            floor = (datetime.fromisoformat(state.boundary_time or state.saved_at) - timedelta(days=2)) if (state.boundary_time or state.saved_at) else None
        except ValueError:
            pass
        if floor:
            at_anchor = view[candidate.boundary].clock if candidate.boundary >= 0 else None
            if at_anchor and datetime.fromisoformat(at_anchor) < floor:
                return self.anchor_date_veto
            for o in view[candidate.boundary + 1:]:
                if o.side == 'center':
                    stamp = datetime.fromisoformat(o.clock) if o.clock else clock_time(o.text, now)
                    if stamp and stamp < floor:
                        return self.following_date_veto
        if candidate.signal == 'sequence' and candidate.detail.get('page', 0) > self.deep_pages:
            return f'只有序列证据却在第 {candidate.detail["page"]} 屏'
        return None

    @staticmethod
    def stale(state, now, hours):
        try:
            return bool(state.saved_at) and hours > 0 and now - datetime.fromisoformat(state.saved_at) > timedelta(hours=hours)
        except ValueError:
            return False


# ---- viewport control (interface; implement over wecom.WeComWindow) ----------------------------------------
def content_shift(old_image, old_layout, new_image, new_layout, *, min_overlap=0.15):
    """How many px the chat content moved down from `old` to `new` (scrolling up shows older rows on top).

    Returns the shift; -1 when no shift lines the two screens up (the wheel went
    past a whole screen, or the content was replaced); None when it cannot be
    told (a changed layout, a nearly blank screen, or several equally good
    shifts on repetitive content). Scrolling is an exact translation, so the
    overlap of a real page matches almost pixel for pixel.
    """
    import numpy as np
    from PIL import Image
    if old_layout.chat != new_layout.chat:
        return None

    def rows(image, box):
        crop = image.crop(box).convert('L')
        return np.asarray(crop.resize((64, crop.height), Image.BOX), dtype=np.float32)

    a, b = rows(old_image, old_layout.chat), rows(new_image, new_layout.chat)
    h = a.shape[0]
    shortest = max(8, int(h * min_overlap))
    drawn = a.std(axis=1) > 2
    if drawn.sum() < 10:
        return None
    errors = np.full(h, np.inf, dtype=np.float32)
    for s in range(0, h - shortest):
        weight = drawn[:h - s]
        if weight.sum() < max(6, shortest // 10):
            continue
        errors[s] = np.abs(a[:h - s][weight] - b[s:][weight]).mean()
    best = int(errors.argmin())
    if not np.isfinite(errors[best]):
        return None
    if errors[best] > 6:
        return -1
    others = errors.copy()
    others[max(0, best - 6):best + 7] = np.inf
    if errors[best] > 1.5 or others.min() < errors[best] * 2 + 1:
        return None
    return best


@dataclass
class BottomEvidence:
    confirmed: bool            # all checks below agree we show the newest message
    stable: bool               # unchanged pixels or a stationary verified message sequence
    jump_button: bool          # “回到最新位置 / N条新消息” floating button visible (bad)
    gap_px: Optional[int]      # last bubble bottom to composer top
    rounds: int


class Viewport:
    """Main conversation only. The forwarded-record popup has its own scrollbar."""

    def __init__(self, agent, group):
        self.agent = agent
        self.group = group
        self.last_verified = None

    def capture(self):
        from . import vision
        frame, layout = self.agent.capture()
        title = vision.read_title(frame.image, layout)
        if not self.agent.title_matches(title, self.group):
            self.agent._shadow_bottom = None
            self.record_failure('group_changed')
            # Say what the window showed instead (11-19 18:42-18:44: 测试 was open
            # before each failure and the reason could not be told afterwards).
            raise ViewportInterrupted(f'GROUP_CHANGED_WHILE_READING:{(title or "（标题未识别）")[:24]}')
        cached = getattr(self.agent, '_shadow_bottom', None)
        if cached and cached[0] != self._bottom_key(frame, layout):
            self.agent._shadow_bottom = None
        self.last_verified = frame, layout
        return frame, layout

    def _bottom_key(self, frame, layout):
        from . import vision
        handle = getattr(frame, 'handle', None)
        if not handle:
            return None
        return (self.group, handle, frame.image.size, layout.chat, layout.composer,
                layout.background, vision.chat_signature(frame.image, layout))

    def _bottom_signals(self, frame, layout, *, cache=False):
        from . import vision
        key = self._bottom_key(frame, layout) if cache else None
        cached = getattr(self.agent, '_shadow_bottom', None)
        if key is not None and cached and cached[0] == key:
            return cached[1]
        signals = {}
        rows = vision.parse_chat(frame.image, layout, viewport_signals=signals)
        last = next((m for m in reversed(rows) if m.side != 'center' and m.kind != 'name'), None)
        # In tuned-scale px: the 10-60 px bottom margin grows with display scaling.
        result = signals['jump'], round((layout.composer[1] - last.box[3]) / vision.layout_unit(layout)) if last else None
        if key is not None:
            self.agent._shadow_bottom = (key, result)
        return result

    def record_failure(self, reason, bottom=None):
        from . import vision
        try:
            frames, view = [], []
            if self.last_verified:
                frame, layout = self.last_verified
                frames.append(frame.image.crop(layout.chat))
                view = observations_from_messages(vision.parse_chat(frame.image, layout),
                                                  datetime.now().astimezone().isoformat())
            with closing(CaseRecorder(self.agent.settings.data_dir)) as cases:
                cases.record(self.group, reason, frames=frames, view=view,
                             saved=self.agent.store.get(f'read_boundary:{self.group}'),
                             decision=dict(outcome='abort', ack_text=self.agent.settings.ack_text,
                                           bottom=vars(bottom) if bottom else dict(confirmed=False)))
        except Exception as error:
            log.warning('cursor viewport case unavailable (%s)', type(error).__name__)

    def scroll(self, frame, layout, notches):
        x0, y0, x1, y1 = layout.chat
        return self.agent.window.scroll(frame, ((x0 + x1) // 2, (y0 + y1) // 2), notches) is not False

    @staticmethod
    def _messages(frame, layout):
        from . import vision
        return [m for m in vision.parse_chat(frame.image, layout) if not m.cut and m.kind != 'name']

    def _overlap(self, older, newer, *, stationary=False, allow_media_change=False):
        """A distinctive ordered suffix/prefix, not just two similar looking pages."""
        for size in range(min(len(older), len(newer)), 0, -1):
            if stationary and (size != len(older) or size != len(newer)):
                continue
            left, right = older[-size:], newer[:size]
            shift = right[0].box[1] - left[0].box[1]
            if stationary and min(abs(shift), abs(right[-1].box[3] - left[-1].box[3])) > 4:
                continue
            landmarks = set()
            distinctive = False
            for a, b in zip(left, right):
                same = self.agent._same(a, _row(b))
                if allow_media_change:
                    # One translation of the overlap, plus any height gained or
                    # lost by loading photos. Changes inside those bubbles are
                    # neutral; they cannot alone establish the page identity.
                    if abs(b.box[1] - a.box[1] - shift) > 4 or abs(b.box[0] - a.box[0]) > 4:
                        break
                    if a.kind == b.kind == 'image' and (a.side, a.sender) == (b.side, b.sender):
                        shift += (b.box[3] - b.box[1]) - (a.box[3] - a.box[1])
                        if not same:
                            continue
                    elif abs(b.box[3] - a.box[3] - shift) > 4:
                        break
                if not same:
                    break
                if a.side != 'center' and not distinctive and a.fingerprint:
                    if (sum(self.agent._same(m, _row(a)) for m in older) == 1 and
                            sum(self.agent._same(m, _row(b)) for m in newer) == 1):
                        landmarks.add((a.side, a.sender, a.kind, a.fingerprint))
                        distinctive = (len(landmarks) >= 2 or a.kind == 'text' and len(a.fingerprint) >= 8
                                       or a.kind == 'image' and len(set(a.fingerprint)) > 1)
            else:
                if distinctive:
                    return size
        return 0

    def continuous(self, old, current, *, allow_append=True):
        from . import vision
        frame, layout = old
        check, view = current
        if layout.chat != view.chat:
            return False
        if vision.chat_signature(frame.image, layout) == vision.chat_signature(check.image, view):
            return True
        before, after = self._messages(*old), self._messages(*current)
        if self._overlap(before, after, stationary=True, allow_media_change=True):
            return True
        if allow_append:
            overlap = self._overlap(before, after, allow_media_change=True)
            return 0 < overlap < len(after)
        return False

    def verify_view(self, frame, layout):
        current = self.capture()  # every mode checks the live title
        if self.agent.settings.read_cursor_mode == 'active' and not self.continuous((frame, layout), current):
            self.record_failure('viewport_changed')
            raise ViewportInterrupted('CHAT_MOVED_WHILE_READING')
        return current

    def to_latest(self, *, for_delivery=False):
        from . import vision
        mode = self.agent.settings.read_cursor_mode
        frame, layout = self.capture()
        rounds = 0
        timeouts = 0
        for _attempt in range(3 if mode == 'active' else 1):
            for _ in range(25):
                self.agent.heartbeat()
                prior = frame, layout
                sent = self.scroll(frame, layout, -60)
                timeouts = 0 if sent else timeouts + 1
                rounds += 1
                time.sleep(0.35)
                frame, layout = self.capture()
                same_window = getattr(frame, 'handle', None) == getattr(prior[0], 'handle', None)
                identical = (same_window and layout.chat == prior[1].chat and
                             vision.chat_signature(frame.image, layout) == vision.chat_signature(prior[0].image, prior[1]))
                stable = identical
                if same_window and not stable and (mode == 'active' or for_delivery):
                    stable = self.continuous(prior, (frame, layout), allow_append=False)
                if timeouts >= 2 and mode == 'active':
                    raise ViewportInterrupted('CHAT_SCROLL_UNAVAILABLE')
                if stable and sent or timeouts >= 2:
                    break
            jump, gap = False, None
            if stable and (mode != 'legacy' or for_delivery and not identical):
                try:
                    jump, gap = self._bottom_signals(frame, layout, cache=sent and mode == 'shadow' and not for_delivery)
                except Exception as error:
                    log.warning('cursor bottom evidence unavailable (%s)', type(error).__name__)
            evidence = BottomEvidence(sent and stable and not jump and gap is not None and 10 <= gap <= 60,
                                      stable and sent, jump, gap, rounds)
            if for_delivery and not identical and not evidence.confirmed:
                raise ViewportInterrupted('发送回读未确认最新位置，稍后重查')
            if evidence.confirmed or mode != 'active':
                return frame, layout, evidence
        self.record_failure('bottom_unconfirmed', evidence)
        raise ViewportInterrupted('最新位置未确认，保留已读位置等待重试')

    PAGE_NOTCHES = 5      # wheel notches per page where paging was tuned
    DEFAULT_NOTCH_PX = 108    # measured at 125 % (5 notches = 525-545 px); until this group's is learned

    def notch_px(self, layout):
        from . import vision
        known = getattr(self.agent, '_notch_px', {}).get(self.group)
        return known or self.DEFAULT_NOTCH_PX * vision.layout_unit(layout)

    @staticmethod
    def bottom_margin(layout):
        return max(20, int((layout.chat[3] - layout.chat[1]) * 0.06))

    @staticmethod
    def top_cut(messages, layout):
        """The topmost bubble when its top is hidden above the chat area and its bottom is visible."""
        first = next((m for m in messages if m.box), None)
        if first and first.box[1] <= layout.chat[1] + 2 and first.box[3] < layout.chat[3] - 3:
            return first
        return None

    def reveal_room(self, message, layout):
        """px the content may move down while this bubble's bottom stays in view."""
        return layout.chat[3] - self.bottom_margin(layout) - message.box[3]

    def is_tall(self, message, layout):
        """No page step can show it whole: a bubble taller than the chat area (read with read_tall)."""
        return self.reveal_room(message, layout) < self.notch_px(layout)

    def page_notches(self, layout):
        """Notches for the next page up: PAGE_NOTCHES unless that leaves under 20 % overlap.

        The px a notch scrolls is measured from earlier pages of this group
        (content_shift). In a short chat area five notches can scroll past a
        whole screen, and the messages in between were never seen.
        """
        per_notch = getattr(self.agent, '_notch_px', {}).get(self.group)
        height = layout.chat[3] - layout.chat[1]
        if not per_notch or per_notch * self.PAGE_NOTCHES <= height * 0.8:
            return self.PAGE_NOTCHES
        return max(1, min(self.PAGE_NOTCHES, int(height * 0.6 / per_notch)))

    def _learn_shift(self, old, new, notches):
        """Record px per notch from a confident measurement; None when there is no visible overlap."""
        shift = content_shift(old[0].image, old[1], new[0].image, new[1])
        if shift and shift > 0:
            self._note_notch(shift / notches)
        elif shift == -1:
            self._note_notch((old[1].chat[3] - old[1].chat[1]) / notches, measured=False)
        return shift

    def _note_notch(self, px, measured=True):
        """Keep this group's px per notch.

        A visible shift is an exact measurement. No overlap at all (-1) only
        says "past a whole screen, so a notch is at least height / notches" when
        the content stayed the same; a message landing or older history loading
        also leaves no overlap. 11-21 22:10 in 1群 two such pages turned the
        real 108 px into 413 px, and since the value only ever grew: every page
        up was one notch, every cut bubble at the top counted as taller than the
        chat area, and the read position was not found in 15 pages, so new
        messages went unread for 20 minutes. Now that guess counts only while
        nothing has been measured, and a measurement replaces it.
        """
        known = getattr(self.agent, '_notch_px', None)
        if known is None:
            known = self.agent._notch_px = {}
        exact = getattr(self.agent, '_notch_measured', None)
        if exact is None:
            exact = self.agent._notch_measured = {}
        if measured:
            exact[self.group] = max(exact.get(self.group, 0), px)
            known[self.group] = exact[self.group]
        elif self.group not in exact:
            known[self.group] = max(known.get(self.group, 0), px)

    def page_up(self, frame, layout):
        from . import vision
        old = frame, layout
        frame, layout = self.verify_view(frame, layout)
        base = frame, layout
        previous = vision.chat_signature(frame.image, layout)
        active = self.agent.settings.read_cursor_mode == 'active'
        notches = self.page_notches(layout)
        # A bubble cut at the top must be whole on the next page: keep its
        # bottom in view. A step past a whole screen minus overlap dropped
        # every message taller than the overlap that straddled two pages.
        cut = self.top_cut(vision.parse_chat(old[0].image, old[1]), old[1])
        room = None
        if cut is not None and not self.is_tall(cut, old[1]):
            room = self.reveal_room(cut, old[1])
            notches = max(1, min(notches, int(room // self.notch_px(layout))))
        sent = self.scroll(frame, layout, notches)
        unsettled = None
        for wait in (0, 0.8, 1.5):
            if wait:
                time.sleep(wait)
            frame, layout = self.capture()
            if vision.chat_signature(frame.image, layout) == previous:
                continue
            if not active:
                return self._close_gap(base, (frame, layout), notches, room)
            if self.continuous(old, (frame, layout), allow_append=False):
                continue  # animation or lazy loading, not an older page
            if self.continuous(old, (frame, layout)):
                unsettled = 'CHAT_PAGE_NOT_SETTLED'
                continue
            older, newer = self._messages(frame, layout), self._messages(*old)
            overlap = self._overlap(older, newer)
            if overlap and (len(older) > overlap or older[-overlap].box[1] > newer[0].box[1] + 4):
                return frame, layout
            # The first frame after a wheel may still be loading. Use the
            # existing bounded wait before deciding this really was a gap.
            # Learn the notch size so the retry pages in smaller steps.
            self._learn_shift(base, (frame, layout), notches)
            unsettled = 'CHAT_PAGE_DISCONTINUITY'
        if unsettled:
            self.record_failure('viewport_changed')
            raise ViewportInterrupted(unsettled)
        if active and not sent:
            raise ViewportInterrupted('CHAT_SCROLL_UNAVAILABLE')
        return None

    def _close_gap(self, base, page, notches, room=None):
        """The new page, or one scrolled back down when the wheel went too far.

        Too far: past a whole screen (no overlap), or past `room`, which would
        push the bottom of the bubble cut at the top out of view again.
        """
        shift = self._learn_shift(base, page, notches)
        if shift == -1 and notches > 1:
            back = notches - max(1, notches // 2)
        elif room is not None and shift and shift > room + 4:
            back = min(notches - 1, -(-(shift - room) // max(1, int(self.notch_px(page[1])))))
        else:
            return page
        if back <= 0:
            return page
        frame, layout = page
        self.scroll(frame, layout, -back)
        time.sleep(0.4)
        frame, layout = self.capture()
        if self._learn_shift(base, (frame, layout), notches - back) == -1:
            log.warning('cursor page still without visible overlap after %d of %d notches', notches - back, notches)
        return frame, layout

    # ---- bubbles taller than the chat area ------------------------------------------------------------
    def read_tall(self, frame, layout, message, *, max_steps=40):
        """Full text of a text bubble taller than the chat area, from which only its bottom part shows.

        Scrolls up in overlapping steps; content_shift gives each step's exact
        offset, so every OCR line inside the bubble is placed at its position
        in the original screen. Stops when the bubble's top (and the sender's
        name above it) is visible, then scrolls back and checks the original
        screen is shown again. Returns a complete text Message, or None when
        it cannot be read reliably (then the bubble is left out as before).
        """
        from . import vision
        original = frame, layout
        x0, x1 = message.box[0] - 4, message.box[2] + 4
        found = []          # (y in the original screen, step, x, text)
        total, offset, done, sender = 0, 0, False, message.sender
        current = original

        def collect(view, offset, step, top):
            fr, ly = view
            crop_height = ly.chat[3] - ly.chat[1]
            bottom = message.box[3] + offset
            for box, text, score in vision._frame_ocr(fr.image, ly.chat):
                if score < 0.3 or box[1] <= 1 or box[3] >= crop_height - 2:
                    continue    # a line cut by the edge of the chat area
                y, cx = box[1] + ly.chat[1], (box[0] + box[2]) / 2 + ly.chat[0]
                if x0 <= cx <= x1 and y >= top - 3 and box[3] + ly.chat[1] <= bottom + 3:
                    found.append((y - offset, step, box[0], text))

        collect(current, 0, 0, layout.chat[1])
        try:
            for step in range(1, max_steps + 1):
                self.agent.heartbeat()
                fr, ly = current
                height = ly.chat[3] - ly.chat[1]
                notches = max(1, int(height * 0.6 // self.notch_px(ly)))
                self.scroll(fr, ly, notches)
                total += notches
                time.sleep(0.4)
                moved = None
                for _ in range(3):
                    view = self.capture()
                    moved = content_shift(fr.image, ly, view[0].image, view[1])
                    if moved and moved > 0:
                        break
                    time.sleep(0.6)     # still loading older messages
                if not moved or moved <= 0:
                    log.warning('cursor tall bubble: step %d not measurable (%s)', step, moved)
                    return None
                self._note_notch(moved / notches)
                offset += moved
                current = view
                parts = [m for m in vision.parse_chat(view[0].image, view[1])
                         if m.side == message.side and m.box and m.box[0] <= x1 and m.box[2] >= x0
                         and m.box[1] <= min(view[1].chat[3], message.box[3] + offset) - 5 <= m.box[3] + 3]
                if not parts:
                    return None
                part = parts[-1]
                top_visible = part.box[1] > view[1].chat[1] + 2
                collect(view, offset, step, part.box[1] if top_visible else view[1].chat[1])
                if top_visible:
                    if part.sender or message.side != 'left' or done:
                        sender = part.sender or sender
                        break
                    done = True     # one more step brings the name row above it into view
            else:
                return None
        finally:
            self._return_to(original, total)
        text = self._join_found(found)
        if not text:
            return None
        return vision.Message(side=message.side, sender=sender, kind='text', text=text, box=message.box,
                              fingerprint=vision.text_key(text), extra=dict(tall=True))

    @staticmethod
    def _join_found(found):
        """One line per row position; of the steps that saw a line, keep the longest reading."""
        lines, cluster = [], []
        for item in sorted(found):
            if cluster and item[0] - cluster[0][0] > 6:
                lines.append(cluster)
                cluster = []
            cluster.append(item)
        if cluster:
            lines.append(cluster)
        out = []
        for cluster in lines:
            by_step = {}
            for y, step, x, text in cluster:
                by_step.setdefault(step, []).append((x, text))
            readings = [' '.join(t for _, t in sorted(parts)) for parts in by_step.values()]
            out.append(max(readings, key=len))
        return '\n'.join(out).strip()

    def _return_to(self, original, notches):
        """Scroll back down by `notches` and make sure the original screen is shown again."""
        from . import vision
        from .common import ViewportInterrupted
        fr, ly = original
        if notches:
            self.scroll(fr, ly, -notches)
            time.sleep(0.4)
        for _ in range(4):
            view = self.capture()
            if vision.chat_signature(view[0].image, view[1]) == vision.chat_signature(fr.image, ly):
                return view
            below = content_shift(view[0].image, view[1], fr.image, ly)     # we are below by this
            above = content_shift(fr.image, ly, view[0].image, view[1])     # we are above by this
            if above == 0 or below == 0:
                return view
            if above and above > 0:
                self.scroll(view[0], view[1], -max(1, round(above / self.notch_px(ly))))
            elif below and below > 0:
                self.scroll(view[0], view[1], max(1, round(below / self.notch_px(ly))))
            else:
                break
            time.sleep(0.4)
        self.record_failure('tall_restore')
        raise ViewportInterrupted('TALL_BUBBLE_RESTORE')

    def restore(self):
        # Compatibility modes historically returned the best available latest
        # frame after the bounded scroll. Receipt callers check their own proof.
        return self.to_latest()


# ---- failure cases ------------------------------------------------------------------------------------------
class CaseRecorder:
    """Save the scene of a locating failure for replay (data_dir/cursor-cases; contains student chats)."""

    MAX_BYTES = 256 * 1024 * 1024
    SHADOW_REPORTS_PER_HOUR = 3

    @classmethod
    def claim_shadow_report(cls, store, group):
        key = f'cursor_shadow_reports:{group}'
        now = time.time()
        with store.tx():
            recent = [stamp for stamp in store.get(key, []) if stamp > now - 3600]
            if len(recent) >= cls.SHADOW_REPORTS_PER_HOUR:
                return False
            store.put(key, recent + [now])
            return True

    def __init__(self, data_dir, keep_days=14):
        self.root = Path(data_dir) / 'cursor-cases'
        # A migrated archive can be a Windows junction. Leave it available for
        # replay, but never prune through it. Capture new cases beside it.
        if os.path.lexists(self.root) and self._linked(self.root):
            self.root = Path(data_dir) / 'cursor-cases-local'
        self.keep_days = keep_days
        # Long searches can cover 120 photo-heavy screens. Overflow stays in
        # the local data directory and the temporary file closes on every exit.
        self._buffer = SpooledTemporaryFile(max_size=8 * 1024 * 1024, dir=data_dir)
        self._page_ranges = []
        self.message_pages = {}

    def close(self):
        try:
            self._buffer.close()
        except OSError as error:
            log.warning('cursor case buffer cleanup failed (%s)', type(error).__name__)

    def pages(self):
        for entry in self._page_ranges:
            if entry is None:
                yield None
            else:
                start, size = entry
                self._buffer.seek(start)
                yield self._buffer.read(size)

    def remember_page(self, page, image, chat_box, messages):
        """Buffer the chat rectangle of a title-verified lookback page."""
        try:
            self.message_pages.update((id(message), page) for message in messages)
            with BytesIO() as png:
                image.crop(chat_box).save(png, format='PNG', compress_level=1)
                start = self._buffer.tell()
                if start + png.tell() > self.MAX_BYTES:
                    self._page_ranges.append(None)
                    return
                size = self._buffer.write(png.getbuffer())
            self._page_ranges.append((start, size))
        except Exception as error:
            # Keep the page numbers aligned even if one capture is unavailable.
            self._page_ranges.append(None)
            log.warning('cursor case frame unavailable (%s)', type(error).__name__)

    def record(self, group, kind, *, frames=(), view=(), pages=(), tail=(), saved=None, state=None, ledger=(),
               decision=None, note=''):
        try:
            stamp = datetime.now().strftime('%Y%m%d-%H%M%S-%f')
            safe = re.sub(r'[\\/:*?"<>|]+', '_', group)
            folder = self.root / f'{stamp}-{safe}-{kind}'
            case = dict(group=group, kind=kind, at=datetime.now().astimezone().isoformat(timespec='seconds'),
                        note=note, parser_version=PARSER_VERSION,
                        view=[o.to_dict() if isinstance(o, Observation) else o for o in view],
                        pages=list(pages), tail=[dict(r) for r in tail][:200], saved=saved,
                        state=state.to_dict() if isinstance(state, CursorState) else state,
                        ledger=list(ledger)[-60:], decision=decision.to_dict() if isinstance(decision, Decision) else decision,
                        expected=None)   # labelled independently after capture
            if folder.parent != self.root or not re.fullmatch(r'[a-z_]+', kind) or not self._safe_root():
                return None
            # Stage compressed bytes outside the retained directory. Measure the
            # whole case before evicting anything or publishing a partial case.
            with SpooledTemporaryFile(max_size=8 * 1024 * 1024, dir=self.root.parent) as staged:
                ranges = []
                for n, image in enumerate(frames):
                    if image is None:
                        continue
                    offset = staged.tell()
                    if isinstance(image, bytes):
                        staged.write(image)
                    else:
                        image.save(staged, format='PNG')
                    if staged.tell() > self.MAX_BYTES:
                        return None
                    ranges.append((n, offset, staged.tell() - offset))
                case['frame_files'] = {f'{n:02d}.png': size for n, _, size in ranges}
                payload = json.dumps(case, ensure_ascii=False, indent=1, default=str).encode('utf-8')
                if not self.prune(staged.tell() + len(payload)):
                    return None
                folder.mkdir()
                (folder / 'frames').mkdir()
                manifest = folder / 'case.tmp'
                manifest.write_bytes(payload)
                for n, offset, size in ranges:
                    staged.seek(offset)
                    with (folder / 'frames' / f'{n:02d}.png').open('xb') as target:
                        target.write(staged.read(size))
                manifest.replace(folder / 'case.json')
            return folder
        except Exception as error:      # recording must never break reading
            log.warning('cursor case not recorded (%s)', type(error).__name__)
            return None

    @staticmethod
    def _linked(path):
        info = path.lstat()
        return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0)
                                                   & stat.FILE_ATTRIBUTE_REPARSE_POINT)

    def _safe_root(self):
        if any(self._linked(parent) for parent in self.root.parents):
            return False
        self.root.mkdir(exist_ok=True)
        return not self._linked(self.root) and self.root.is_dir()

    def _owned_files(self, folder):
        if (self._linked(folder) or not folder.is_dir()
                or not re.fullmatch(r'\d{8}-\d{6}-\d{6}-.+-[a-z_]+', folder.name)):
            return None
        frames, manifest = folder / 'frames', folder / 'case.json'
        if not manifest.exists():
            manifest = folder / 'case.tmp'
        if (set(folder.iterdir()) != {frames, manifest} or self._linked(frames) or not frames.is_dir()
                or self._linked(manifest) or not manifest.is_file()):
            return None
        # Recognize a writer manifest before removing even a directory
        # whose name matches our timestamp convention. Preserve foreign files.
        try:
            case = json.loads(manifest.read_text(encoding='utf-8'))
            safe = re.sub(r'[\\/:*?"<>|]+', '_', case['group'])
            if folder.name[23:] != f"{safe}-{case['kind']}" or 'parser_version' not in case:
                return None
        except (ValueError, KeyError, TypeError, OSError):
            return None
        files = list(frames.iterdir())
        if any(self._linked(f) or not f.is_file() or not re.fullmatch(r'\d{2,}\.png', f.name) for f in files):
            return None
        inventory = case.get('frame_files')
        if inventory is not None:
            if any(inventory.get(f.name) != f.stat().st_size for f in files):
                return None
        elif any(int(f.stem) >= max(1, len(case.get('pages', []))) for f in files):
            # Older writers indexed frames by captured page, starting at zero.
            return None
        return [*files, manifest]

    def prune(self, reserve=0):
        if reserve > self.MAX_BYTES or not self._safe_root():
            return False
        # Count unrecognized files toward the budget without traversing links
        # or ever removing them. No recursive removal of directories.
        total = 0
        pending = [self.root]
        while pending:
            for path in pending.pop().iterdir():
                if self._linked(path):
                    continue
                if path.is_dir():
                    pending.append(path)
                else:
                    total += path.stat().st_size
        cutoff = time.time() - self.keep_days * 86400
        for folder in sorted(self.root.iterdir(), key=lambda path: path.name):
            if self._linked(folder):
                continue
            if total + reserve <= self.MAX_BYTES and folder.stat().st_mtime >= cutoff:
                continue
            files = self._owned_files(folder)
            if files is None:
                continue
            for path in files:
                size = path.stat().st_size
                path.unlink()
                total -= size
            (folder / 'frames').rmdir()
            folder.rmdir()
        return total + reserve <= self.MAX_BYTES

    @staticmethod
    def load(folder):
        return json.loads((Path(folder) / 'case.json').read_text(encoding='utf-8'))
