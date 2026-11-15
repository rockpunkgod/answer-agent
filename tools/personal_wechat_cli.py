"""Personal WeChat window/navigation only; no message or delivery writes."""
import argparse
import json
import re
from pathlib import Path
from helpdesk.runtime_paths import workspace_root


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('show-window','search-chat','open-chat','inspect-chat','history-up','open-image','fetch-image'))
    parser.add_argument('--source-config',type=Path)
    parser.add_argument('--navigation-config',type=Path)
    parser.add_argument('--group-name')
    parser.add_argument('--pages',type=int,default=1)
    parser.add_argument('--image-key')
    args=parser.parse_args(argv)
    if bool(args.image_key)!=(args.action in ('open-image','fetch-image')):parser.error('打开题图需要已审核的image-key，其他操作不接受此参数')
    from helpdesk.personal_wechat_navigation import show_personal_window
    try:
        if args.action=='show-window':
            if any((args.source_config,args.navigation_config,args.group_name)):parser.error('窗口恢复不接受会话或配置参数')
            result=show_personal_window(workspace_root())
        else:
            if not all((args.source_config,args.navigation_config,args.group_name)):parser.error('切群需要来源、已审核控件配置及准确群名')
            from helpdesk.personal_wechat_navigation import open_personal_chat
            result=open_personal_chat(workspace_root(),args.source_config,args.navigation_config,args.group_name,
                                      search_only=args.action=='search-chat',inspect_chat=args.action=='inspect-chat',
                                      scroll_up=args.pages if args.action=='history-up' else 0,image_key=args.image_key,
                                      save_image=args.action=='fetch-image')
    except (ValueError,OSError) as error:
        code=str(error)
        if not re.fullmatch('[A-Z][A-Z0-9_]{1,100}',code):code='PERSONAL_WECHAT_WINDOW_UNAVAILABLE'
        print(json.dumps({'status':'UNAVAILABLE','reason':code,'sent':False,'automatic_retry':False}))
        return 2
    print(json.dumps(result,ensure_ascii=False))
    return 0


if __name__=='__main__':raise SystemExit(main())
