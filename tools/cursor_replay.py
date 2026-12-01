"""Replay recorded read-cursor cases against cursor.Locator (docs/read-cursor.md §5).

  python -X utf8 tools/cursor_replay.py                 all cases in <data dir>/cursor-cases
  python -X utf8 tools/cursor_replay.py <case dir> ...  selected cases
  python -X utf8 tools/cursor_replay.py --from-db 群名   smoke check: can the saved screen tail be
                                                          located against the database tail?

Label the first unread bubble from the saved screens, independently of either locator:
  {"first_unread_index": 7, "first_unread_fingerprint": "..."} (zero-based index in view),
  {"no_new": true} or {"refuse": true} for a scene without a trustworthy boundary.
A legacy boundary_fingerprint is usable only if it occurs exactly once.
Run this with PowerShell (not the Claude Bash sandbox) so the real data directory is used.
"""
from contextlib import closing
from datetime import datetime
import json
import sqlite3
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from helpdesk.autopilot.config import load  # noqa: E402
from helpdesk.autopilot.cursor import CaseRecorder, CursorState, Locator, Observation, annotate_clocks  # noqa: E402


def judge(case, decision, view):
    expected = case.get('expected')
    if not expected:
        return 'unlabelled'
    if expected.get('refuse') is True:
        return 'correct-refusal' if decision.boundary is None else 'WRONG-ADVANCE'
    if expected.get('no_new') is True:
        first = len(view)
    elif 'first_unread_index' in expected:
        first = expected['first_unread_index']
        if (type(first) is not int or not 0 <= first < len(view) or view[first].side == 'center'
                or not expected.get('first_unread_fingerprint')
                or view[first].fingerprint != expected['first_unread_fingerprint']):
            return 'invalid-label'
    else:
        want = expected.get('boundary_fingerprint')
        matches = [i for i, o in enumerate(view) if want and o.fingerprint == want]
        if len(matches) != 1:
            return 'invalid-label'
        first = next((i for i in range(matches[0] + 1, len(view)) if view[i].side != 'center'), len(view))
    if decision.boundary is None:
        return 'refused'
    actual = next((i for i in range(decision.boundary + 1, len(view)) if view[i].side != 'center'), len(view))
    if actual == first:
        return 'correct'
    return 'WRONG-ADVANCE' if actual < first else 'missed-new'


def replay(folder, locator=None, *, fallback_ack='收到'):
    case = CaseRecorder.load(folder)
    view = [Observation(**o) for o in case.get('view') or []]
    state = CursorState.from_dict(case['state']) if case.get('state') else CursorState.from_legacy(case.get('saved'), case.get('tail'))
    trace = case.get('decision') or {}
    if locator is None:
        locator = Locator(trace.get('ack_text', fallback_ack))
    captured = datetime.fromisoformat(trace.get('observed_at') or case['at'])
    bottom = trace.get('bottom')
    def locate(rows):
        return locator.locate(rows, state, case.get('ledger') or [],
                              bottom_confirmed=bool(bottom and bottom['confirmed']), now=captured,
                              stale_hours=trace.get('stale_hours', 3.0))

    pages = case.get('pages') or []
    current = []
    decision = None
    for page in pages[:1 + locator.deep_pages]:
        current = [Observation(**row) for row in page['rows']] + current[page['overlap']:]
        for o in current:
            if o.side != 'center':
                o.clock = None
        annotate_clocks(current, captured)
        decision = locate(current)
        if decision.kind != 'page_more':
            break
    if decision is None:
        current = view
        decision = locate(view)
    if decision.boundary is not None:
        decision.boundary += len(view) - len(current)
    elif decision.kind in ('first_read', 'stale') or (decision.kind == 'page_more' and
            (trace.get('exhausted') or len(pages) > locator.deep_pages)):
        decision.kind = 'first_read'
        decision.boundary = trace.get('fallback_boundary')

    if not case.get('expected'):
        verdict = 'unlabelled'
    elif bottom is None or (decision.kind == 'first_read' and decision.boundary is None):
        verdict = 'missing-evidence'
    elif decision.kind == 'page_more':
        verdict = 'needs-more-pages'
    else:
        verdict = judge(case, decision, view)
    return case, view, decision, verdict


def from_db(group):
    settings = load()
    uri = settings.db_path.resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        def value(key, default):
            row = db.execute('SELECT value FROM kv WHERE key=?', (key,)).fetchone()
            return json.loads(row['value']) if row else default
        saved = value(f'read_boundary:{group}', {})
        ledger = value(f'send_ledger:{group}', [])[-60:]
        tail = [dict(row) for row in db.execute(
            "SELECT id,side,kind,sender,fingerprint,text,seen_at FROM messages WHERE group_name=? "
            "AND role NOT IN ('context','record') ORDER BY id DESC LIMIT 600", (group,))]
    view = [Observation.from_row(r) for r in reversed(saved.get('tail') or [])]
    state = CursorState.from_legacy({}, tail)
    decision = Locator(settings.ack_text).locate(view, state, ledger)
    print(f'{group}: saved screen tail {len(view)} rows vs DB tail {len(tail)} rows')
    print(f'  decision {decision.kind} boundary={decision.boundary} confidence={decision.confidence} ({decision.reason})')
    for c in decision.candidates:
        print(f'  candidate {c.signal:8} boundary={c.boundary} score={c.score} {c.detail}')
    for v in decision.vetoes:
        print(f'  veto {v}')


def main(args):
    if args[:1] == ['--from-db']:
        for group in args[1:]:
            from_db(group)
        return
    settings = load()
    folders = [Path(a) for a in args]
    if not folders:
        folders = sorted(folder for name in ('cursor-cases', 'cursor-cases-local')
                         for folder in (settings.data_dir / name).glob('*'))
    tally = dict.fromkeys(('correct', 'correct-refusal', 'WRONG-ADVANCE', 'missed-new', 'refused',
                           'invalid-label', 'unlabelled', 'missing-evidence', 'needs-more-pages'), 0)
    expected_counts = {'locate': 0, 'refuse': 0}
    for folder in folders:
        if not (folder / 'case.json').is_file():
            continue
        case, view, decision, verdict = replay(folder, fallback_ack=settings.ack_text)
        tally[verdict] = tally.get(verdict, 0) + 1
        if verdict not in ('unlabelled', 'invalid-label', 'missing-evidence', 'needs-more-pages'):
            expected_counts['refuse' if case['expected'].get('refuse') is True else 'locate'] += 1
        print(f'{folder.name}: {decision.kind:10} boundary={decision.boundary} conf={decision.confidence:.2f} '
              f'-> {verdict}  ({decision.reason})')
        for v in decision.vetoes:
            print(f'    veto {v}')
    assessed = sum(expected_counts.values())
    print('summary:', tally, '| assessed:', assessed, 'of', sum(tally.values()), '| expected:', expected_counts)


if __name__ == '__main__':
    main(sys.argv[1:])
