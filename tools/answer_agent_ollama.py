"""Start the reused Ollama service or invoke a fixed original pipeline request."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from uuid import uuid4

from helpdesk.ollama_dispatcher import CONFIG, OllamaConfig, dispatch, ensure_service, service_status
from helpdesk.runtime_paths import workspace_root
from tools.answer_agent_stage import STAGES,ACTIONS


def load_stage_product(root,path):
    from hashlib import sha256
    from helpdesk.ollama_dispatcher import validate_request
    root=Path(root).resolve(strict=True);path=Path(path).resolve(strict=True)
    if not path.is_relative_to(root/'data/private/stage-handoffs') or path.stat().st_size>12000:
        raise ValueError('PRIVATE_STAGE_PRODUCT_REQUIRED')
    raw=path.read_bytes();digest=sha256(raw).hexdigest()
    if not path.name.endswith('-'+digest+'.json'):raise ValueError('HANDOFF_PRODUCT_CHANGED')
    product=json.loads(raw);stage=product['stage'];request=validate_request(dict(action='status',stage=stage,task_id=product['task_id']))
    instruction=(root/'skills'/STAGES[stage]/'SKILL.md').resolve(strict=True)
    if (Path(product['instruction_md']).resolve(strict=True)!=instruction
            or sha256(instruction.read_bytes()).hexdigest()!=product['instruction_sha256']):
        raise ValueError('HANDOFF_INSTRUCTION_CHANGED_EXPORT_AGAIN')
    guide=instruction.read_text(encoding='utf8');conditions=instruction.parent/'references/conditions.md'
    if conditions.is_file():guide+='\n'+conditions.read_text(encoding='utf8')
    context=guide+'\n上一产物：\n'+raw.decode('utf8')
    estimated=sum(1.4 if ord(char)>127 else .35 for char in context)+500
    if len(context)>8500 or estimated>3600:raise ValueError('HANDOFF_CONTEXT_TOO_LARGE')
    return request,context,dict(product_path=str(path),product_sha256=digest,
        instruction_md=str(instruction),instruction_sha256=product['instruction_sha256'],context_chars=len(context))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('start','status','run'))
    parser.add_argument('action', nargs='?', choices=ACTIONS)
    parser.add_argument('--stage', choices=STAGES)
    parser.add_argument('--task-id')
    parser.add_argument('--request', type=Path)
    parser.add_argument('--product',type=Path,help='Read only this stage MD and a verified previous handoff product in a fresh local-model context')
    args = parser.parse_args()
    if args.operation != 'run' and (args.action or args.stage or args.task_id or args.request or args.product):
        parser.error('Only run accepts an original stage request')
    if args.request and (args.action or args.stage or args.task_id):
        parser.error('Use either JSON request or direct arguments')
    if args.product and (args.action or args.stage or args.task_id or args.request):
        parser.error('A stage product supplies the original stage and task ID')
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
            context=None;product_evidence=None
            if args.product:
                request,context,product_evidence=load_stage_product(root,args.product)
            elif args.request:
                if args.request.stat().st_size > 4096:
                    raise ValueError('REQUEST_TOO_LARGE')
                request = json.loads(args.request.read_text(encoding='utf-8-sig'))
            else:
                request = {'action':args.action or 'status'}
                if args.stage: request['stage'] = args.stage
                if args.task_id: request['task_id'] = args.task_id
            result = dispatch(root, config, request,stage_context=context) if context else dispatch(root,config,request)
            if product_evidence:result['stage_product']=product_evidence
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
        from helpdesk.error_catalog import describe
        print(json.dumps({'state':'ACTION_NOT_COMPLETED','reason':reason,'diagnostic':describe(reason,'runtime'),'automatic_retry':False}))
        raise SystemExit(2)


if __name__ == '__main__': main()
