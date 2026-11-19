"""Offline adaptability check of the screen reader on real WeCom captures (docs/adaptability.md).

  python -X utf8 -B tools/layout_probe.py --capture <file.png>   save the current WeCom window (screenshot only)
  python -X utf8 -B tools/layout_probe.py <file.png> ...           check saved captures

The checks live in helpdesk/autopilot/layout_check.py; the settings page runs
the same ones on a live capture ("检查窗口适配"). Output is structure only.
Captures contain student chats: keep them outside the repository and delete
them afterwards. Exit code 1 when any check fails.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import Image  # noqa: E402
from helpdesk.autopilot.layout_check import check_image  # noqa: E402


def main(args):
    if args[:1] == ['--capture']:
        from helpdesk.autopilot.wecom import WeComWindow
        frame = WeComWindow().capture()
        frame.image.save(args[1])
        print('saved', args[1], frame.image.size)
        return 0
    failed = 0
    for path in args:
        result = check_image(Image.open(path))
        print(f'{Path(path).name}: {tuple(result["size"])}, chat {result["chat"]}, '
              f'{result["messages"]} complete messages ({result["others"]} from others)')
        for c in result['checks']:
            print(f'  {c["label"]:12} {"ok  " if c["ok"] else "FAIL"} {c["detail"]}')
        for note in result['notes']:
            print('  note:', note)
        failed += not result['ok']
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
