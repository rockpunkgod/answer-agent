"""Manual WeCom foreground, collection and switches; no model or chat input."""
import argparse
import json
from helpdesk.workbench_client import WorkbenchClient


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('status', 'show-wecom', 'collect-now', 'polling', 'ack', 'answer', 'paused', 'question_bank','light-mode'))
    parser.add_argument('value', nargs='?', choices=('on', 'off'))
    parser.add_argument('--url', default='http://127.0.0.1:8768')
    parser.add_argument('--details',action='store_true',help='状态摘要，包含采集和自动化最近结果；不显示聊天正文')
    args = parser.parse_args()
    if args.action not in ('status', 'show-wecom', 'collect-now') and args.value is None:
        parser.error('开关需要 on 或 off')
    if args.details and args.action!='status':parser.error('--details仅用于读取状态')
    client = WorkbenchClient(args.url)
    try:
        if args.action=='status':
            state=client.state();result=state['desktop_controls']
            if args.details:
                result={'controls':result,'collector':(state.get('collector') or {}).get('control'),
                    **{section:{k:state.get(section,{}).get(k) for k in keys} for section,keys in (
                     ('automatic_delivery',('enabled','paused','last_result','error_type','real_confirmed_tasks','attention_ack_count','blocking_ack_tasks')),
                     ('automatic_answer',('enabled','paused','busy','last_result','error_type','last_source_understanding','last_source_admission'))) }}
        else:
            result=client.control({'collect-now':'collect_once','show-wecom':'show_wecom','light-mode':'light_mode'}.get(args.action,args.action),
                                  args.value == 'on' if args.value else None)
    except (OSError, ValueError) as error:
        parser.exit(2, f'操作未完成：{error}\n')
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
