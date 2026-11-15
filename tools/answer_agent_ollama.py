"""Start the reused Ollama service or invoke a fixed original pipeline request."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from uuid import uuid4

from helpdesk.ollama_dispatcher import CONFIG, OllamaConfig, dispatch, ensure_service, service_status
from helpdesk.runtime_paths import workspace_root
from tools.answer_agent_stage import STAGES


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('start','status','run'))
    parser.add_argument('action', nargs='?', choices=('status','handoff','collect','resume','connect-groups','start-configured','inspect-send'))
    parser.add_argument('--stage', choices=STAGES)
    parser.add_argument('--task-id')
    parser.add_argument('--request', type=Path)
    args = parser.parse_args()
    if args.operation != 'run' and (args.action or args.stage or args.task_id or args.request):
        parser.error('Only run accepts an original stage request')
    if args.request and (args.action or args.stage or args.task_id):
        parser.error('Use either JSON request or direct arguments')
    try:
        root = workspace_root()
        if not (root/CONFIG).is_file() and args.operation != 'run':
            print(json.dumps({'state':'NOT_CONFIGURED','provider':'ollama'}))
            return
        config = OllamaConfig.load(root)
        if args.operation == 'start':
            result = ensure_service(root, config)
        elif args.operation == 'status':
            result = service_status(config)
        else:
            if args.request:
                if args.request.stat().st_size > 4096:
                    raise ValueError('REQUEST_TOO_LARGE')
                request = json.loads(args.request.read_text(encoding='utf-8-sig'))
            else:
                request = {'action':args.action or 'status'}
                if args.stage: request['stage'] = args.stage
                if args.task_id: request['task_id'] = args.task_id
            result = dispatch(root, config, request)
            directory = root/'data/private/production/local-dispatch'
            directory.mkdir(parents=True, exist_ok=True)
            evidence = directory/(uuid4().hex+'.local.json')
            evidence.write_text(json.dumps({'captured_at':datetime.now(timezone.utc).isoformat(),
                **result}, ensure_ascii=False, indent=2), encoding='utf8')
            result['evidence'] = str(evidence)
        print(json.dumps(result, ensure_ascii=False))
        if result.get('result',{}).get('state')=='ACTION_NOT_COMPLETED':raise SystemExit(2)
    except (OSError, ValueError) as error:
        reason = str(error)
        if not re.fullmatch(r'[A-Z][A-Z0-9_]{1,100}', reason): reason = type(error).__name__
        print(json.dumps({'state':'ACTION_NOT_COMPLETED','reason':reason,'automatic_retry':False}))
        raise SystemExit(2)


if __name__ == '__main__': main()
