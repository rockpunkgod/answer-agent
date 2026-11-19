"""Offline adaptability check of the screen reader on real WeCom captures (docs/adaptability.md).

  python -X utf8 -B tools/layout_probe.py --capture <file.png>   save the current WeCom window (screenshot only)
  python -X utf8 -B tools/layout_probe.py <file.png> ...           check saved captures

Each capture is re-checked as if shown at other display scales (resampled
0.8x-2x) and in shorter windows (chat area cut to 75/50/35 %, newest messages
kept), plus the page-scroll overlap estimator on simulated scrolls. Output is
structure only (side, kind, counts), never message text. Captures contain
student chats: keep them outside the repository and delete them afterwards.
Exit code 1 when any check fails.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import Image  # noqa: E402
from helpdesk.autopilot import vision  # noqa: E402
from helpdesk.autopilot.cursor import content_shift  # noqa: E402

SCALES = (0.8, 1.25, 1.5, 2.0)
HEIGHTS = (0.75, 0.5, 0.35)


def parse(image):
    layout = vision.detect_layout(image)
    return layout, [m for m in vision.parse_chat(image, layout) if not m.cut]


def same(a, b):
    if (a.side, a.kind, bool(a.sender)) != (b.side, b.kind, bool(b.sender)):
        return False
    if a.kind == 'image':
        return vision.hamming(a.fingerprint, b.fingerprint) <= 40
    x, y = vision.text_key(a.text), vision.text_key(b.text)
    return x == y or (min(len(x), len(y)) >= 6 and vision.similar(x, y) >= 0.8)


def shorter(image, layout, fraction):
    x0, y0, x1, y1 = layout.chat
    keep = int((y1 - y0) * fraction)
    out = Image.new('RGB', (image.width, y0 + image.height - (y1 - keep)))
    out.paste(image.crop((0, 0, image.width, y0)), (0, 0))
    out.paste(image.crop((0, y1 - keep, image.width, image.height)), (0, y0))
    return out


def check(path):
    image = Image.open(path).convert('RGB')
    layout, base = parse(image)
    top = layout.chat[1]
    print(f'{Path(path).name}: {image.size}, chat top {top}, {len(base)} complete messages '
          f'({sum(m.side == "left" for m in base)} from others)')
    failures = 0

    def report(label, other_layout, messages, factor=1.0, *, suffix=False):
        nonlocal failures
        moved = abs(other_layout.chat[1] / factor - top) > 3
        pairs = list(zip(reversed(base), reversed(messages)))
        wrong = sum(not same(a, b) for a, b in pairs)
        missing = 0 if suffix else len(base) - len(messages)
        ok = not moved and not wrong and missing <= 0
        failures += not ok
        print(f'  {label:12} chat top {other_layout.chat[1] / factor:6.1f}  compared {len(pairs)}  '
              f'differ {wrong}  missing {max(0, missing)}  {"ok" if ok else "FAIL"}')

    for s in SCALES:
        scaled = image.resize((round(image.width * s), round(image.height * s)), Image.LANCZOS)
        other, messages = parse(scaled)
        report(f'scale {s}', other, messages, s)
    for f in HEIGHTS:
        other, messages = parse(shorter(image, layout, f))
        report(f'height {f}', other, messages, suffix=True)

    # Simulated wheel scrolls inside this capture: exact shift, or "no overlap".
    x0, y0, x1, y1 = layout.chat
    kind = type(layout)
    wrong = total = 0
    for height in (250, 400, 600):
        for shift in (40, 120, int(height * 0.5), height + 30):
            if y0 + shift + height > y1:
                continue
            views = []
            for start in (y0 + shift, y0):
                canvas = Image.new('RGB', (image.width, y0 + height + 10), layout.background)
                canvas.paste(image.crop((0, start, image.width, start + height)), (0, y0))
                views.append((canvas, kind((x0, y0, x1, y0 + height), layout.header, layout.sidebar,
                                           layout.composer, layout.background)))
            got = content_shift(views[0][0], views[0][1], views[1][0], views[1][1])
            expect = shift if shift < height * 0.85 else -1
            total += 1
            wrong += got not in (expect, None)
    failures += bool(wrong)
    print(f'  scroll shift  {total - wrong}/{total} measured correctly or left undecided  {"ok" if not wrong else "FAIL"}')
    return failures


def main(args):
    if args[:1] == ['--capture']:
        from helpdesk.autopilot.wecom import WeComWindow
        frame = WeComWindow().capture()
        frame.image.save(args[1])
        print('saved', args[1], frame.image.size)
        return 0
    failures = sum(check(path) for path in args)
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
