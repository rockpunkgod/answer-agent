"""Bounded read-only capture/recognition of the actual WeCom main window."""
import argparse
import json
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('operation', choices=('capture', 'ocr', '_capture'))
    parser.add_argument('--workspace', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--handle', type=int)
    parser.add_argument('--popup', action='store_true', help='Read only a verified small same-process WeCom popup')
    args = parser.parse_args()
    try:
        if args.operation == '_capture':
            import ctypes
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        from helpdesk.wecom_background import capture, capture_window, LocalOCR
        value = (capture_window if args.operation == '_capture' else capture)(args.workspace, args.handle, popup=args.popup)
        if args.operation == 'ocr':
            words = LocalOCR().read(value['path'])
            evidence = Path(value['path']).with_suffix('.ocr.json')
            evidence.write_text(json.dumps(words, ensure_ascii=False), encoding='utf-8')
            value.update(ocr_evidence=str(evidence), lines=len(words))
        print(json.dumps(value, ensure_ascii=False))
    except Exception as error:
        reason = str(error)
        if not reason.isascii() or not reason.replace('_', '').isalnum(): reason = type(error).__name__
        print(json.dumps(dict(status='UNAVAILABLE', reason=reason, input_performed=False)))
        raise SystemExit(1)


if __name__ == '__main__':
    main()
