"""Replay recorded read-cursor cases against cursor.Locator (docs/read-cursor.md §5).

  python -X utf8 tools/cursor_replay.py                 all cases in <data dir>/cursor-cases
  python -X utf8 tools/cursor_replay.py <case dir> ...  selected cases
  python -X utf8 tools/cursor_replay.py --from-db 群名   smoke check: can the saved screen tail be
                                                          located against the database tail?

A case is judged against its "expected" label when present:
  {"boundary_fingerprint": "<fingerprint of the last already-read message>"}  or  {"no_new": true}
Run this with PowerShell (not the Claude Bash sandbox) so the real data directory is used.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from helpdesk.autopilot.config import load  # noqa: E402
from helpdesk.autopilot.cursor import CaseRecorder, CursorState, Locator, Observation  # noqa: E402


def judge(case, decision, view):
    expected = case.get('expected')
    if not expected:
        return 'unlabelled'
    if expected.get('no_new'):
        new = decision.new(view) if decision.boundary is not None else None
        if new is None:
            return 'refused'
        return 'correct' if not [o for o in new if o.side != 'center'] else 'WRONG-ADVANCE'
    want = expected.get('boundary_fingerprint')
    if decision.boundary is None:
        return 'refused'
    truth = [i for i, o in enumerate(view) if o.fingerprint == want]
    if not truth:
        return 'label-not-in-view'
    if decision.boundary in truth:
        return 'correct'
    # Stopping before the true boundary takes old messages in as new (the harmful case);
    # stopping after it misses new messages.
    return 'WRONG-ADVANCE' if decision.boundary < truth[-1] else 'missed-new'


def replay(folder, locator):
    case = CaseRecorder.load(folder)
    view = [Observation(**o) for o in case.get('view') or []]
    state = CursorState.from_dict(case['state']) if case.get('state') else CursorState.from_legacy(case.get('saved'), case.get('tail'))
    decision = locator.locate(view, state, case.get('ledger') or [])
    return case, view, decision, judge(case, decision, view)


def from_db(group):
    from helpdesk.autopilot.store import Store
    settings = load()
    store = Store(settings.db_path)
    saved = store.get(f'read_boundary:{group}') or {}
    tail = store.all("SELECT id,side,kind,sender,fingerprint,text,seen_at FROM messages WHERE group_name=? "
                     "AND role NOT IN ('context','record') ORDER BY id DESC LIMIT 600", (group,))
    view = [Observation.from_row(r) for r in reversed(saved.get('tail') or [])]
    state = CursorState.from_legacy({}, tail)
    from helpdesk.autopilot.cursor import SendLedger
    decision = Locator().locate(view, state, SendLedger(store).recent(group))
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
    folders = [Path(a) for a in args] or sorted((settings.data_dir / 'cursor-cases').glob('*'))
    locator = Locator()
    tally = {}
    for folder in folders:
        if not (folder / 'case.json').is_file():
            continue
        case, view, decision, verdict = replay(folder, locator)
        tally[verdict] = tally.get(verdict, 0) + 1
        print(f'{folder.name}: {decision.kind:10} boundary={decision.boundary} conf={decision.confidence:.2f} '
              f'-> {verdict}  ({decision.reason})')
        for v in decision.vetoes:
            print(f'    veto {v}')
    print('summary:', tally or 'no cases', '| WRONG-ADVANCE must be 0')


if __name__ == '__main__':
    main(sys.argv[1:])
