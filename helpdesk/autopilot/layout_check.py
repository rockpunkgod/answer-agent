"""Adaptability self-check of the screen reader on one capture (docs/adaptability.md §1).

The capture is re-read as if shown at other display scales (resampled) and in
shorter windows (chat area cut, newest messages kept), and the page-scroll
overlap estimator is run on simulated scrolls inside it. Results are structure
only (counts and positions), never message text. Used by the settings page
("检查窗口适配") and tools/layout_probe.py.
"""
from PIL import Image

from . import vision
from .cursor import Viewport, content_shift

SCALES = (0.8, 1.25, 1.5, 2.0)
HEIGHTS = (0.75, 0.5, 0.35)


def _parse(image):
    layout = vision.detect_layout(image)
    return layout, [m for m in vision.parse_chat(image, layout) if not m.cut]


def _same(a, b):
    if (a.side, a.kind, bool(a.sender)) != (b.side, b.kind, bool(b.sender)):
        return False
    if a.kind == 'image':
        return vision.hamming(a.fingerprint, b.fingerprint) <= 40
    x, y = vision.text_key(a.text), vision.text_key(b.text)
    return x == y or (min(len(x), len(y)) >= 6 and vision.similar(x, y) >= 0.8)


def _shorter(image, layout, fraction):
    x0, y0, x1, y1 = layout.chat
    keep = int((y1 - y0) * fraction)
    out = Image.new('RGB', (image.width, y0 + image.height - (y1 - keep)))
    out.paste(image.crop((0, 0, image.width, y0)), (0, 0))
    out.paste(image.crop((0, y1 - keep, image.width, image.height)), (0, y0))
    return out


def check_image(image):
    """dict(ok, chat=[x0,y0,x1,y1], messages, others, checks=[dict(label, ok, detail)], notes=[...])."""
    image = image.convert('RGB')
    layout, base = _parse(image)
    top = layout.chat[1]
    checks = []

    def compare(label, other_layout, messages, factor=1.0, suffix=False):
        moved = abs(other_layout.chat[1] / factor - top) > 3
        pairs = list(zip(reversed(base), reversed(messages)))
        wrong = sum(not _same(a, b) for a, b in pairs)
        missing = 0 if suffix else max(0, len(base) - len(messages))
        ok = not moved and not wrong and not missing
        detail = f'聊天区顶边 {other_layout.chat[1] / factor:.0f}，比对 {len(pairs)} 条，不一致 {wrong}，缺 {missing}'
        checks.append(dict(label=label, ok=ok, detail=detail))

    for s in SCALES:
        scaled = image.resize((round(image.width * s), round(image.height * s)), Image.LANCZOS)
        try:
            other, messages = _parse(scaled)
            compare(f'显示缩放 ×{s}', other, messages, s)
        except Exception as error:
            checks.append(dict(label=f'显示缩放 ×{s}', ok=False, detail=f'识别失败：{error}'))
    for f in HEIGHTS:
        try:
            other, messages = _parse(_shorter(image, layout, f))
            compare(f'窗口高度 {int(f * 100)}%', other, messages, suffix=True)
        except Exception as error:
            checks.append(dict(label=f'窗口高度 {int(f * 100)}%', ok=False, detail=f'识别失败：{error}'))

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
            total += 1
            wrong += got not in ((shift if shift < height * 0.85 else -1), None)
    checks.append(dict(label='翻页重叠测量', ok=not wrong, detail=f'{total - wrong}/{total} 次量对或不下结论'))

    height = y1 - y0
    notes = []
    per_notch = Viewport.DEFAULT_NOTCH_PX * vision.layout_unit(layout)
    if height < per_notch * Viewport.PAGE_NOTCHES / 0.8:
        notes.append(f'聊天区高 {height} px，翻页会自动减少每次滚动的格数（更慢，但不漏消息）')
    if height < per_notch * 1.5:
        notes.append(f'聊天区只有 {height} px，比两格滚轮还矮，建议把企业微信窗口拉高')
    return dict(ok=all(c['ok'] for c in checks), chat=list(layout.chat), size=list(image.size),
                messages=len(base), others=sum(m.side == 'left' for m in base), checks=checks, notes=notes)
