"""Read cursor framework: where did we stop reading a group, from several kinds of evidence.

Design and rollout: docs/read-cursor.md. NOT wired into production yet.

The current reader (reader.read_view / _sequence_anchor) finds the boundary from
one kind of evidence only: a run of stored message fingerprints found again on
screen. It drifts whenever that run cannot be found as it was stored (OCR of
the same bubble differs, the view is not at the bottom, an old look-alike run
deep in history, a parser change, the window taken over). This module splits
the cursor into independent signals that are scored and can veto each other:

  ledger    our own confirmed messages, whose full text we know (strongest)
  sequence  stored observations found again in order (today's method)
  clock     centred time labels as absolute minutes (coarse, monotone)
  veto      dates that cannot follow the boundary, ambiguous best/second-best,
            deep matches backed by sequence evidence only

Everything here has a working baseline so tools/cursor_replay.py runs end to end;
each function is meant to be refined. Integration snippets:

  # 1. record failures (reader.read_view, at the three fallback exits)
  from .cursor import CaseRecorder, observations_from_messages
  CaseRecorder(self.settings.data_dir).record(group, 'anchor_not_found', frames=[frame.image],
      view=observations_from_messages(visible, now_iso()), tail=tail, saved=saved,
      ledger=SendLedger(self.store).recent(group), note=f'pages={pages}')

  # 2. the send ledger (delivery.send_due, inside the confirming transaction)
  from .cursor import SendLedger
  SendLedger(self.store).append(group, text, question_id=row['id'], index=done, kind=kind)

  # 3. shadow run (reader.read_view, after the existing locate)
  decision = Locator().locate(observations_from_messages(visible, now_iso()),
                              CursorState.from_legacy(saved, tail), SendLedger(self.store).recent(group))
  if decision.boundary != anchor: record a case (kind='shadow_disagrees')
"""
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
import json
import logging
from pathlib import Path
import re
import shutil
import time
from typing import Optional, Protocol

log = logging.getLogger('autopilot')

PARSER_VERSION = 2          # bump with every vision.parse_chat change that alters fingerprints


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
            stamp = clock_time(o.text, observed_at)
            if stamp:
                current = stamp.isoformat(timespec='minutes')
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
        rows = list(reversed((saved or {}).get('tail') or [])) or list(reversed(tail or []))[-32:]
        observations = [Observation.from_row(r) for r in rows]
        seen = (tail[0].get('seen_at') if tail else None) or (saved or {}).get('saved_at')
        annotate_clocks(observations, seen)
        clocks = [o.clock for o in observations if o.clock]
        return cls(observations=observations, boundary_time=clocks[-1] if clocks else None, saved_at=seen)


# ---- the send ledger ---------------------------------------------------------------------------------
class SendLedger:
    """This account's confirmed messages, full text. kv 'send_ledger:{group}', newest last, capped."""
    CAP = 300

    def __init__(self, store):
        self.store = store

    def append(self, group, text, *, question_id=None, index=None, kind='answer'):
        key = f'send_ledger:{group}'
        entries = self.store.get(key) or []
        next_id = (entries[-1]['id'] + 1) if entries else 1
        entries.append(dict(id=next_id, at=datetime.now().astimezone().isoformat(timespec='seconds'),
                            question_id=question_id, index=index, kind=kind, text=text))
        self.store.put(key, entries[-self.CAP:])
        return next_id

    def recent(self, group, n=60):
        return (self.store.get(f'send_ledger:{group}') or [])[-n:]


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
        return view if self.boundary is None else view[self.boundary + 1:]

    def to_dict(self):
        return dict(asdict(self), candidates=[asdict(c) for c in self.candidates])


def same(a, b, *, long_need=0.8, short_need=0.88):
    """Baseline comparison of two observations (mirrors reader._same)."""
    if a.kind != b.kind or a.side != b.side:
        return False
    if a.side == 'left' and a.sender and b.sender and a.sender != b.sender and similar(a.sender, b.sender) < 0.8:
        return False
    if a.kind == 'image':
        return bool(a.fingerprint and b.fingerprint) and hamming(a.fingerprint, b.fingerprint) <= 40
    x, y = plain(a.fingerprint), plain(b.fingerprint)
    need = long_need if min(len(x), len(y)) >= 30 else short_need
    return x == y or (min(len(x), len(y)) >= 6 and similar(x, y) >= need)


def covers(bubble_text, sent_text):
    """Does a bubble show (nearly all of) a message we sent? Same bar as delivery._receipt_match."""
    actual, expected = text_key(bubble_text), text_key(sent_text)
    if not actual or not expected:
        return False
    if actual == expected:
        return True
    coverage = min(len(actual), len(expected)) / max(len(actual), len(expected))
    return len(expected) >= 20 and coverage >= 0.85 and similar(actual, expected) >= 0.9


class Locator:
    """Score the signals, apply vetoes, decide. Baselines; tune with tools/cursor_replay.py."""
    accept = 0.8
    ambiguity_gap = 0.1
    deep_pages = 15

    def locate(self, view, state, ledger=(), *, bottom_confirmed=True, now=None, stale_hours=3.0):
        now = now or datetime.now().astimezone()
        if not bottom_confirmed:
            return Decision('abort', reason='视口未确认在最底部，本次不读')
        candidates = self.match_ledger(view, ledger) + self.match_sequence(view, state) + self.match_clock(view, state)
        vetoes = []
        kept = []
        for c in candidates:
            why = self.veto(view, c, state)
            if why:
                vetoes.append(dict(signal=c.signal, boundary=c.boundary, why=why))
            else:
                kept.append(c)
        kept.sort(key=lambda c: -c.score)
        if kept:
            best = kept[0]
            rival = next((c for c in kept[1:] if c.boundary != best.boundary), None)
            if rival and best.score - rival.score < self.ambiguity_gap and best.signal == rival.signal:
                vetoes.append(dict(signal=best.signal, boundary=best.boundary, why=f'与候选 {rival.boundary} 分数接近，含糊'))
            elif best.score >= self.accept or best.signal == 'ledger':
                return Decision(best.signal, best.boundary, best.score, '高置信', candidates, vetoes)
        if self.stale(state, now, stale_hours):
            return Decision('stale', None, 0.0, f'边界早于 {stale_hours:g} 小时，按首次读取规则', candidates, vetoes)
        clock = next((c for c in kept if c.signal == 'clock'), None)
        if clock:
            return Decision('clock', clock.boundary, clock.score, '只有时间标签粗边界', candidates, vetoes)
        if max((o.page for o in view), default=0) < self.deep_pages:
            return Decision('page_more', None, 0.0, '证据不足，往上再翻一屏', candidates, vetoes)
        return Decision('first_read', None, 0.0, '翻页后仍无可靠边界，按首次读取规则', candidates, vetoes)

    # -- signals -------------------------------------------------------------------------------------------
    def match_ledger(self, view, ledger):
        """The lowest right-side bubble that shows a message we sent: everything below is new."""
        for index in range(len(view) - 1, -1, -1):
            o = view[index]
            if o.side != 'right' or o.kind != 'text' or o.cut:
                continue
            for entry in reversed(list(ledger)):
                if covers(o.text or o.fingerprint, entry['text']):
                    o.ledger_id = entry['id']
                    return [Candidate(index, 0.95, 'ledger', dict(ledger_id=entry['id'], at=entry.get('at')))]
        return []

    def match_sequence(self, view, state):
        stored = [o for o in state.observations if o.side != 'center']
        if not stored:
            return []
        current = [(i, o) for i, o in enumerate(view) if o.side != 'center' and not o.cut]
        out = []
        for end, (index, o) in enumerate(current):
            if not same(o, stored[-1]):
                continue
            run = 1
            while run <= end and run < len(stored) and same(current[end - run][1], stored[-1 - run]):
                run += 1
            long_text = o.kind == 'text' and len(o.fingerprint) >= 15
            if run < 2 and not long_text:
                continue
            score = min(0.9, 0.55 + 0.12 * run + (0.1 if long_text else 0)) - 0.02 * o.page
            out.append(Candidate(index, round(score, 3), 'sequence', dict(run=run, page=o.page)))
        return out

    def match_clock(self, view, state):
        if not state.boundary_time:
            return []
        for index, o in enumerate(view):
            if o.side == 'center':
                stamp = clock_time(o.text, state.saved_at or datetime.now().astimezone().isoformat())
                if stamp and stamp.isoformat(timespec='minutes') > state.boundary_time:
                    return [Candidate(index - 1, 0.6, 'clock', dict(label=o.text, after=state.boundary_time))]
        return []

    # -- checks ---------------------------------------------------------------------------------------------
    def veto(self, view, candidate, state):
        """Reasons a candidate cannot be the boundary (None = allowed)."""
        floor = None
        try:
            floor = (datetime.fromisoformat(state.saved_at) - timedelta(days=2)) if state.saved_at else None
        except ValueError:
            pass
        if floor:
            for o in view[candidate.boundary + 1:]:
                if o.side == 'center':
                    stamp = clock_time(o.text, state.saved_at)
                    if stamp and stamp < floor:
                        return f'边界之后出现更早的日期“{o.text}”'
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
@dataclass
class BottomEvidence:
    confirmed: bool            # all checks below agree we show the newest message
    stable: bool               # two consecutive captures identical after scrolling down
    jump_button: bool          # “回到最新位置 / N条新消息” floating button visible (bad)
    gap_px: Optional[int]      # last bubble bottom to composer top
    rounds: int


class Viewport(Protocol):
    def to_latest(self) -> BottomEvidence: ...
    def page_up(self, notches: int = 5): ...
    def restore(self) -> BottomEvidence: ...


# ---- failure cases ------------------------------------------------------------------------------------------
class CaseRecorder:
    """Save the scene of a locating failure for replay (data_dir/cursor-cases; contains student chats)."""

    def __init__(self, data_dir, keep_days=14):
        self.root = Path(data_dir) / 'cursor-cases'
        self.keep_days = keep_days

    def record(self, group, kind, *, frames=(), view=(), tail=(), saved=None, state=None, ledger=(),
               decision=None, note=''):
        try:
            stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
            safe = re.sub(r'[\\/:*?"<>|]+', '_', group)
            folder = self.root / f'{stamp}-{safe}-{kind}'
            (folder / 'frames').mkdir(parents=True, exist_ok=True)
            for n, image in enumerate(frames):
                image.save(folder / 'frames' / f'{n:02d}.png')
            case = dict(group=group, kind=kind, at=datetime.now().astimezone().isoformat(timespec='seconds'),
                        note=note, parser_version=PARSER_VERSION,
                        view=[o.to_dict() if isinstance(o, Observation) else o for o in view],
                        tail=[dict(r) for r in tail][:200], saved=saved,
                        state=state.to_dict() if isinstance(state, CursorState) else state,
                        ledger=list(ledger)[-60:], decision=decision.to_dict() if isinstance(decision, Decision) else decision,
                        expected=None)   # label later: {"boundary_fingerprint": "..."} or {"no_new": true}
            (folder / 'case.json').write_text(json.dumps(case, ensure_ascii=False, indent=1, default=str), encoding='utf-8')
            self.prune()
            return folder
        except Exception as error:      # recording must never break reading
            log.warning('cursor case not recorded: %s', error)
            return None

    def prune(self):
        cutoff = time.time() - self.keep_days * 86400
        for folder in self.root.glob('*') if self.root.exists() else []:
            if folder.is_dir() and folder.stat().st_mtime < cutoff:
                shutil.rmtree(folder, ignore_errors=True)

    @staticmethod
    def load(folder):
        return json.loads((Path(folder) / 'case.json').read_text(encoding='utf-8'))
