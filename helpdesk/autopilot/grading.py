"""U2-Flash (Unisound) reads the marking on the student's photos.

Local OCR turns a photo into text but cannot tell red ink from black, so the
plan never knew which questions the student got wrong unless the student
listed them ("老师能看这几道题的错因吗" got one blank explained). U2-Flash-1118
takes images natively: for each photo it reports, per passage, every visible
question number with the student's answer, the marking (对/错/未批改/未作答/
看不清) and any red correction. The plan then targets the wrong ones, and each
answer starts from what the student actually wrote.

API: OpenAI-compatible https://maas-api.unisound.com/v1/chat/completions,
model u2-flash, Bearer key (u2.key in the data dir, or UNISOUND_API_KEY).
Results are cached per image content, so follow-ups and regenerations are free.
A failure never stops a question: it is planned from the OCR text as before.
"""
import base64
from functools import lru_cache, partial
from .usage import QuestionThreadPool
from hashlib import sha256
from http.client import HTTPException
import io
import json
import logging
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from threading import Lock
import time
import urllib.error
import urllib.request
from weakref import WeakValueDictionary
from .model_transport import open_completion

log = logging.getLogger('autopilot')

VERSION = 'grade-v27-printed-blank-crops'
MARK_GEOMETRY_VERSION = 3     # local evidence only; keep the paid per-photo reads
MARGIN_INK_VERSION = 2
MARKS = ('对', '错', '未批改', '未作答', '看不清')
EFFORTS = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')
MAX_IMAGES = 12
_cache_locks = WeakValueDictionary()
_cache_locks_guard = Lock()

_GROUPING = """一张照片常有多篇，左右栏可能是不同的篇或题型，题号也可能重复。先在同一栏对上题干、空号和选项再按篇分组。material 写小标题（例如“（六）2026年9月广东省金太阳高三联考英语-语法填空”），没有小标题就写开头几个英文单词；照片顶部接着上一页的那一段写“续页：开头几个单词”。"""

# Two looks at two versions of the same photo: red ink is separated by colour
# beforehand, so neither look has to tell the student's pen from the red pen.
STUDENT_PROMPT = """这是学生作业照片的一部分。已去掉一种批改笔颜色，其他颜色仍可能是学生答题或后来订正。
逐个读出能看到题号的每个空或每道题：
- number：印刷的题号或空号，例如 "57"；
- student：学生写的最终答案，照抄，不改拼写。学生自己划掉又重写的，取没划掉的那个；写在空的上方或旁边也算；空着没写填 ""；看不清填 "?"；
- 只有蓝字作答，照常读。原位黑字和另添的蓝字不同时，不凭笔色把蓝字定成学生原选。能定位原选就只记原选，分不清作者和先后在 student 填 "?"，在 note 记下篇名和题号。
- hint：空后面括号里印刷的提示词（例如 "(reach)" 填 "reach"），没有就填 ""；学生的字压在提示词上时，认印刷的那个；
- before：空前面紧挨着的 3 到 6 个印刷单词；after：空后面紧挨着的 3 到 6 个印刷单词（不含提示词）。只抄印刷的字，不抄学生写的。
""" + _GROUPING + """
只写照片上真实看到的，不要自己做题。只输出 JSON，不要别的文字：
{"materials": [{"material": "...", "type": "语法填空/完形填空/阅读理解/七选五/其他", "items": [{"number": "59", "student": "has reached", "hint": "reach", "before": "size of China's bakery and pastry industry", "after": "285.3 billion RMB, making it"}]}], "note": "拿不准的地方，没有就写空字符串"}"""

RED_PROMPT = """这是学生作业照片的一部分。为了看清批改，印刷文字和学生的字都被淡化成浅灰色，只有红笔痕迹是鲜红色。
每一处红笔痕迹都已经用蓝色方框框出，并在框旁标了编号（R1、R2……）。逐个说明每个编号：
- id：编号，例如 "R3"；
- material：它属于哪一篇（写法见下）；
- number：它批改的是哪个题号或空号（红笔一般写在空的上方、下方或紧挨着答案，按位置判断；浅灰的题号也要认出来）。印刷页眉、题材栏、装饰、背景物品的编号写“其他”，number 留空；
- 正文词语旁的中文释义、注音和读书笔记标“其他”，number 留空。不能从正文的行号或旁栏题序推算题号。
- kind：只能填 "勾"、"叉"、"字"、"其他" 之一；
- text：kind 是 "字" 时，照抄框里红色写的字母；否则填 ""。只抄红色的，浅灰色的字不算。
""" + _GROUPING + """
每个编号都要写，不要漏，也不要写没有编号的。只输出 JSON，不要别的文字：
{"marks": [{"id": "R1", "material": "...", "number": "57", "kind": "字", "text": "originating"}], "note": "拿不准的地方，没有就写空字符串"}"""


class GradeError(RuntimeError):
    pass


class RetryableGradeError(GradeError):
    pass


def credentials(settings):
    try:
        key = (settings.data_dir / 'u2.key').read_text(encoding='utf-8').strip()
    except OSError:
        key = ''
    return key or os.environ.get('UNISOUND_API_KEY', '').strip()


def credential_status(settings):
    key = credentials(settings)
    return dict(u2_configured=bool(key), u2_key_hint=('…' + key[-4:]) if len(key) > 8 else '')


def chat(settings, messages, *, timeout=None, effort=None, attempts=3):
    key = credentials(settings)
    if not key:
        raise GradeError('U2_API_KEY_MISSING')
    # Streamed: a long non-streamed reasoning call gets its connection dropped
    # (RemoteDisconnected after a minute or two); a stream keeps it alive.
    body = dict(model=settings.u2_model, messages=messages, stream=True)
    effort = effort or settings.u2_reasoning_effort
    if effort:
        body['reasoning_effort'] = effort
    data = json.dumps(body, ensure_ascii=False).encode('utf-8')
    url = settings.u2_base_url.rstrip('/') + '/chat/completions'
    last = None
    for attempt in range(attempts):
        request = urllib.request.Request(url, data=data, method='POST', headers={
            'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key})
        try:
            deadline = time.time() + (timeout or settings.u2_timeout_seconds)
            pieces = []
            complete = False
            truncated = False
            # The reasoning phase sends nothing for minutes: only the total deadline counts.
            with open_completion(request, timeout or settings.u2_timeout_seconds, settings) as response:
                for line in response:
                    if time.time() > deadline:
                        raise TimeoutError('U2 超过等待时间')
                    line = line.decode('utf-8', 'replace').strip()
                    if not line.startswith('data:'):
                        continue
                    event = line[5:].strip()
                    if event == '[DONE]':
                        complete = True
                        break
                    for choice in json.loads(event).get('choices') or []:
                        pieces.append((choice.get('delta') or {}).get('content') or '')
                        if choice.get('finish_reason') == 'stop':
                            complete = True
                        elif choice.get('finish_reason'):
                            truncated = True
            content = ''.join(pieces)
            if complete and not truncated and content.strip():
                return content
            last = 'EMPTY_COMPLETION' if complete and not truncated else 'U2_INCOMPLETE_STREAM'
        except urllib.error.HTTPError as error:
            last = f'HTTP_{error.code}'
            if error.code < 500 and error.code not in (408, 425, 429):
                raise GradeError(last) from None
        except (urllib.error.URLError, HTTPException, OSError, ValueError, AttributeError, TypeError, KeyError, IndexError) as error:
            last = type(error).__name__
        log.warning('U2 %s attempt %d failed: %s', settings.u2_model, attempt + 1, last)
        if attempt + 1 < attempts:
            time.sleep(3 * (attempt + 1))
    raise RetryableGradeError(last or 'U2_FAILED')


def ping(settings):
    return chat(settings, [{'role': 'user', 'content': '回复：ok'}], timeout=60, effort='none', attempts=1)


def _counted(call):
    """Count each successful U2 call by what asked for it (the workbench shows the last 24 hours)."""
    def counted(settings, messages, **options):
        reply = call(settings, messages, **options)
        from . import usage
        usage.record(settings, 'u2', usage.caller(), settings.u2_model)
        return reply
    return counted


chat = _counted(chat)


# A passage's own heading: "（六）2026年9月…" / "(七) …" / "…语法填空". Anything else at the
# top of the lower half ("续页…", a sentence) is the passage the cut went through.
HEADING = re.compile(r'^[（(]\s*[一二三四五六七八九十\d]+\s*[)）]|\d{4}年|语法填空|完形填空|阅读理解|七选五')


def _upright(path):
    from PIL import Image, ImageOps
    from .images import upright
    with Image.open(path) as opened:
        image = ImageOps.exif_transpose(opened).convert('RGB')
    image = upright(image)
    image.thumbnail((2048, 2048))
    return image


def _ink(score, extra):
    """Hysteresis mask: faint ink (score > 16) only where it joins clear ink (> 30).

    Ink showing through from the back of the page is faint dots with no strong core.
    """
    import cv2
    import numpy as np
    weak = (score > 16) & extra
    weak = cv2.morphologyEx(weak.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    strong = (score > 30) & (weak > 0)
    count, labels = cv2.connectedComponents(weak, connectivity=8)
    cores = np.bincount(labels[strong], minlength=count)
    keep = cores >= 12
    keep[0] = False
    return cv2.dilate(keep[labels].astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool)


def mark_ink(image):
    """Return the marking pen's mask and colour."""
    from .desk_ink import recover
    mask, colour, _ = _detect_mark_ink(image)
    return recover(image, mask, colour)[0], colour


def _detect_mark_ink(image):
    """Return the mask, colour and whether sparse red strokes needed local colour recovery.
    Scores are relative to the paper's own tint, as photos differ in white
    balance: pale red ink on a pinkish photo measured 27-35, black ink -8.
    Blue is not taken as a pen (many students write in blue), only blue
    corrections beside a black or pencil answer (`_blue_corrections`).
    """
    import numpy as np
    pixels = np.asarray(image).astype(np.int16)
    r, g, b = pixels[..., 0], pixels[..., 1], pixels[..., 2]
    pr, pg, pb = np.median(pixels.reshape(-1, 3), axis=0)
    candidates = {
        '红': (r - np.maximum(g, b) - (pr - max(pg, pb)), (r > 80) & (r - g > 1.3 * np.abs(g - b))),
        '绿': (g - np.maximum(r, b) - (pg - max(pr, pb)), g > 70),
        '紫': (np.minimum(r, b) - g - (min(pr, pb) - pg), (b > 0.7 * r) & (r > 0.6 * b)),
    }
    best, colour = None, ''
    red = None
    for name, (score, extra) in candidates.items():
        mask = _ink(score, extra)
        if name == '红':
            red = mask
        if mask.mean() > 0.0002 and (best is None or mask.sum() > best.sum() * (1.0 if name == '红' else 2.0)):
            best, colour = mask, name
    if colour in ('绿', '紫') and red.any():
        # Printed coloured headings can cover far more pixels than a pale pen.
        # Prefer red when there is physical evidence beside a handwritten answer.
        if _beside_handwriting(image, candidates['红'][0], red, max_height_ratio=2.5) is not None:
            return red, '红', False
    if best is None:
        blue = _blue_corrections(image, pixels)
        if blue is not None:
            return blue, '蓝', False
        if red.any() and red_marks(red):
            recovered = _sparse_red(image, red, *candidates['红'])
            if recovered is not None:
                return recovered, '红', True
    return (best if best is not None else np.zeros(pixels.shape[:2], bool)), colour, False


def _sparse_red(image, seed, score, extra):
    """Recover faint strokes only if original red ink is corroborated beside handwriting."""
    import cv2
    import numpy as np
    rgb = np.asarray(image)
    small = cv2.resize(rgb, (max(1, image.width // 8), max(1, image.height // 8)), interpolation=cv2.INTER_AREA)
    paper = cv2.resize(cv2.medianBlur(small, 9), image.size)
    # Compare ink to nearby paper in linear light to remove the shadow and colour cast.
    srgb = np.arange(256, dtype=np.float32) / 255
    linear = np.where(srgb <= .04045, srgb / 12.92, ((srgb + .055) / 1.055) ** 2.4)
    ratio = linear[rgb] / np.maximum(linear[paper], 1e-6)
    channels = (255 * ratio / np.maximum(ratio.max(axis=2, keepdims=True), 1e-6)).astype(np.int16)
    r, g, b = channels.transpose(2, 0, 1)
    tint = r - np.maximum(g, b)
    # Each recovered stroke still needs weak red pixels in the original photograph.
    weak = cv2.dilate(((score > 16) & extra).astype(np.uint8), np.ones((3, 3), np.uint8))
    mask = _ink(tint, (weak > 0) & (r > 80) & (r - g > 1.3 * np.abs(g - b)))
    confirmed = _beside_handwriting(image, tint, mask, max_height_ratio=2.5)
    return mask if confirmed is not None and (confirmed & seed).any() else None


def _blue_corrections(image, pixels):
    """Blue marks that correct a black or pencil answer: the mask of those marks, or None.

    Blue is mostly the student's own pen, so a blue mark counts only when it
    sits on the page right beside a handwritten letter of about its size in a
    neutral ink (11-22 #108: 69 answered A, B in black, corrected to D in blue;
    "请批改后再来" went out). Over the 163 stored photos this kept #108's D only:
    blue cloth and desks, students' blue notes and blue answers all drop out.
    """
    import numpy as np
    r, g, b = pixels[..., 0], pixels[..., 1], pixels[..., 2]
    pr, pg, pb = np.median(pixels.reshape(-1, 3), axis=0)
    tint = b - np.maximum(r, g) - (pb - max(pr, pg))
    return _beside_handwriting(image, tint, _ink(tint, b > 60))


def _beside_handwriting(image, tint, mask, max_height_ratio=1.7):
    import cv2
    import numpy as np
    boxes = red_marks(mask)
    if not boxes:
        return None
    gray = np.asarray(image.convert('L')).astype(np.int16)
    paper = float(np.median(gray))
    near_ink = cv2.dilate((tint > 8).astype(np.uint8), np.ones((5, 5), np.uint8)).astype(bool)
    dark = ((gray < 110) & ~near_ink).astype(np.uint8)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(dark, 8)
    heights = stats[1:, cv2.CC_STAT_HEIGHT]
    printed = heights[(heights >= 6) & (heights <= 60)]
    glyph = float(np.median(printed)) if len(printed) else 20.0
    tint_sums = np.bincount(labels.ravel(), weights=tint.ravel(), minlength=count)
    letters = [(x, y, w, h) for k, (x, y, w, h, _) in enumerate(stats[1:], 1)
               if h >= 2.2 * glyph and 0.8 * glyph <= w <= 12 * glyph and tint_sums[k] < 6 * stats[k, cv2.CC_STAT_AREA]]
    keep = np.zeros(mask.shape, bool)
    for x0, y0, x1, y1 in boxes:
        ring = gray[max(0, y0 - 25):y1 + 25, max(0, x0 - 25):x1 + 25]
        if np.median(ring) < 0.85 * paper:
            continue                     # not on the page: cloth, a desk, a shadow
        h = y1 - y0
        if any(min(y1, y + hh) - max(y0, y) >= 0.5 * min(h, hh) and max(x - x1, x0 - (x + w), 0) <= 2.5 * max(h, hh)
               and 0.6 <= h / hh <= max_height_ratio for x, y, w, hh in letters):
            keep[y0:y1, x0:x1] |= mask[y0:y1, x0:x1]
    return keep if keep.any() else None


def has_marks(path, side=1600):
    """Whether a photo carries marking-pen ink (red, else green or purple): a few separate marks, not specks.

    Local pixels only, no model. Printed red titles also count, which only
    keeps the "please mark it first" reply from firing (the safe side).
    """
    mask, colour, _ = _photo_ink(path, side)
    if colour == '红':
        from .desk_ink import _barrel, from_original
        if _barrel(mask, red_marks(mask)):
            info = from_original(str(path), sha256(Path(path).read_bytes()).hexdigest())
            if info:
                return bool(info['boxes'])
    if red_marks(mask):
        return True
    if colour == '红' and any(edge.any() for edge in (mask[0],mask[-1],mask[:,0],mask[:,-1])):
        from .bottom_ink import from_original
        return bool(from_original(str(path),sha256(Path(path).read_bytes()).hexdigest()))
    return False


def _photo_ink(path, side):
    from PIL import Image
    with Image.open(path) as opened:
        image = opened.convert('RGB')
    image.thumbnail((side, side))
    return _detect_mark_ink(image)


@lru_cache(maxsize=256)
def _recovered_on_original(path, source_key):
    # The key includes the file content, so replacing an image at the same path is safe.
    return _photo_ink(path, 1600)[2]


def _can_reuse_grade(prior, path, key):
    if not isinstance(prior, dict) or prior.get('status') != 'GRADED' or not isinstance(prior.get('materials'), list):
        return False
    return (prior.get('red_marks') != 0 or prior.get('sparse_red_checked')
            or not _recovered_on_original(str(path), key))


@lru_cache(maxsize=128)
def _missed_frame_on_original(path, source_key):
    from .reading_ink import detached_marks, reading_frame_marks
    from PIL import Image, ImageOps
    with Image.open(path) as opened:
        image = ImageOps.exif_transpose(opened).convert('RGB')
    image.thumbnail((2048, 2048))
    mask, colour = mark_ink(image)
    # A border must enclose genuine separate colour components even before orienting the text.
    if colour != '红' or not detached_marks(mask):
        return False
    image = _upright(path)
    mask, colour = mark_ink(image)
    return bool(reading_frame_marks(image, mask, colour, red_marks(mask)))


def _needs_frame_read(prior, path, key):
    from .reading_ink import unread_reading
    return unread_reading(prior) and _missed_frame_on_original(str(path), key)


def _pending_frame_read(prior):
    warning = '题区另有彩笔，旧看图只读到了页眉。保留已读题面，题内批改留待复核。'
    return dict(prior, reused=True, mark_warnings=list(dict.fromkeys([*(prior.get('mark_warnings') or []), warning])))


def red_ink(image):
    """Boolean mask of the marking pen's pixels (red, or green/purple; slightly dilated)."""
    return mark_ink(image)[0]


def separate(image, mask=None):
    """(student_only, red_only): red ink painted out / everything but red ink faded.

    The model mixed up the student's black answer and the red correction (and
    counted a black self-correction as red). Colour is exact in pixels, so
    split it before the model looks.
    """
    import cv2
    import numpy as np
    from PIL import Image
    pixels = np.asarray(image)
    if mask is None:
        mask = red_ink(image)
    # Fill the red strokes from the paper around them. Painting one page-wide
    # colour left grey ghosts of the red words, which were read as the student's.
    wide = cv2.dilate(mask.astype(np.uint8) * 255, np.ones((5, 5), np.uint8))
    student = cv2.inpaint(pixels, wide, 5, cv2.INPAINT_TELEA)
    gray = np.asarray(image.convert('L')).astype(np.int16)
    faded = 255 - (255 - gray) * 0.22
    red = np.stack([faded] * 3, axis=-1)
    red[mask] = (215, 0, 0)
    return Image.fromarray(student), Image.fromarray(red.clip(0, 255).astype('uint8'))


def red_marks(mask):
    """Boxes (x0, y0, x1, y1) of separate red marks: a word's letters joined, specks dropped.

    Red that reaches the edge of the photo is not marking on the paper but
    something lying in the picture, and so is red touching it: 11-22 #98 a red
    pen at the top right became two "marks", one was put on 37 and 37 was
    reported wrong. Marking sits inside the page's margin.
    """
    import cv2
    import numpy as np
    height, width = mask.shape[:2]
    joined = cv2.dilate(mask.astype(np.uint8), np.ones((9, 15), np.uint8))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(joined, 8)
    boxes = []
    for k in range(1, count):
        x, y, w, h, _ = stats[k]
        ink = int(mask[y:y + h, x:x + w][labels[y:y + h, x:x + w] == k].sum())
        if ink >= 30 and max(w, h) >= 12:
            boxes.append((int(x), int(y), int(x + w), int(y + h)))
    outside = [b for b in boxes if b[0] <= 0 or b[1] <= 0 or b[2] >= width or b[3] >= height]
    while True:
        near = [b for b in boxes if b not in outside and any(
            b[0] <= o[2] + 4 and o[0] <= b[2] + 4 and b[1] <= o[3] + 4 and o[1] <= b[3] + 4 for o in outside)]
        if not near:
            break
        outside += near
    boxes = [b for b in boxes if b not in outside]
    return sorted(boxes, key=lambda b: (b[1] // 40, b[0]))


def _labelled(red_image, boxes):
    """The red look with every red mark framed in blue and numbered R1, R2, ..."""
    from PIL import ImageDraw, ImageFont
    image = red_image.copy()
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype('arial.ttf', 22)
    except OSError:
        font = ImageFont.load_default()
    for number, (x0, y0, x1, y1) in enumerate(boxes, 1):
        draw.rectangle((x0 - 4, y0 - 4, x1 + 4, y1 + 4), outline=(0, 70, 220), width=2)
        draw.text((x1 + 6, max(0, y0 - 18)), f'R{number}', fill=(0, 70, 220), font=font)
    return image


def _red_items(look):
    """The red look's per-mark answers as per-passage items like the student look."""
    materials = {}
    for mark in look.get('marks') or []:
        if not isinstance(mark, dict):
            continue
        number = re.sub(r'[^\d]', '', str(mark.get('number') or ''))
        if not number:
            continue
        name = str(mark.get('material') or '').strip()[:120]
        material = materials.setdefault(_key(name), dict(material=name, items={}))
        kind, text = str(mark.get('kind') or ''), str(mark.get('text') or '').strip()[:80]
        item = material['items'].setdefault(number, dict(number=number, red='无', correction='', ids=[]))
        if kind == '归属不明':
            if item['red'] == '无':
                item['red'] = '归属不明'
            continue
        mark_id = re.sub(r'[^\d]', '', str(mark.get('id') or ''))
        if mark_id:
            item['ids'].append(int(mark_id))
        if kind == '字' and text:
            item.update(red='订正', correction=(item['correction'] + ' ' + text).strip())
        elif kind == '叉' and item['red'] != '订正':
            item['red'] = '叉'
        elif kind == '勾' and item['red'] in ('无', '归属不明'):
            item['red'] = '勾'
    return dict(materials=[dict(material=m['material'], items=list(m['items'].values())) for m in materials.values()],
                note=str(look.get('note') or '')[:300])


def _visible_marks(marks, visible_ids):
    result = []
    for mark in marks:
        if not isinstance(mark, dict):
            continue
        match = re.fullmatch(r'[Rr]?\s*(\d+)', str(mark.get('id') or '').strip())
        number = re.sub(r'[^\d]', '', str(mark.get('number') or ''))
        if match and number and int(match[1]) in visible_ids:
            result.append(dict(mark, id=f'R{int(match[1])}', number=number))
    return result


def _resolve_mark_numbers(looks, students, reads):
    """Resolve disputed mark IDs using the mark close-up and the passage's printed hint."""
    def passage(name):
        return _heading(name) or _key(name)

    hints = {}
    for half in students:
        for material in half['materials']:
            for item in material['items']:
                hint = _letters(item.get('hint') or '')
                if len(hint) >= 4:
                    hints.setdefault((passage(material['material']), item['number']), set()).add(hint)
    by_id = {}
    for look in looks:
        for mark in look['marks']:
            key = int(mark['id'][1:])
            by_id.setdefault(key, []).append(mark)
    for key, marks in by_id.items():
        numbers = {str(m.get('number') or '').strip() for m in marks} - {''}
        if len(numbers) < 2:
            continue
        kind, word = reads.get(key, ('', ''))
        word = _letters(word) if kind == '字' else ''
        matches = {m['number'] for m in marks if any(word.startswith(hint) for hint in
                   hints.get((passage(str(m.get('material') or '')), m['number']), ()))}
        for mark in marks:
            if len(matches) != 1:
                mark.update(kind='归属不明', text='')
            elif mark['number'] not in matches:
                mark['number'] = ''   # this occurrence was assigned to the wrong blank


def _words(image):
    from .vision import ocr
    words = set()
    for _, text, score in ocr(image):
        letters = re.sub(r'[^a-z ]', ' ', text.casefold()).split()
        words.update(letters)
        words.update(' '.join(letters[i:i + 2]) for i in range(len(letters) - 1))
    return words


def _check_corrections(result, mask, student_image):
    """A red correction must be red. The faded print in the red look was sometimes
    read as one (the printed hint "(diverse)", the word "allows"): a correction
    of 5+ letters that is exactly a printed word and not among the red words is
    dropped. Only exact: a real grammar-fill correction is usually another form
    of the printed hint ("served" for "(serve)"). Short ones cannot be checked."""
    import numpy as np
    from PIL import Image
    from difflib import SequenceMatcher
    red_words = page_words = None

    def plain(word):
        return ' '.join(re.sub(r'[^a-z ]', ' ', word.casefold()).split())

    def near(word, pool):
        return any(w == plain(word) or SequenceMatcher(None, w, plain(word)).ratio() >= 0.75 for w in pool)

    for material in result['materials']:
        for item in material['items']:
            correction = item.get('correction') or ''
            if (item['mark'] == '错' and material.get('type') in ('完形填空', '阅读理解', '七选五')
                    and re.search(r'[\u3400-\u9fff]', correction)):
                item.update(mark='看不清', correction='', evidence='未读到本题的手写订正选项')
                continue
            if item['mark'] != '错' or len(re.sub(r'[^a-z]', '', correction.casefold())) < 5:
                continue
            if red_words is None:
                only = np.full(mask.shape + (3,), 255, np.uint8)
                only[mask] = (30, 30, 30)
                red_words = _words(Image.fromarray(only))
            if near(correction, red_words):
                continue
            page_words = page_words if page_words is not None else _words(student_image)
            if plain(correction) in page_words:
                item.update(mark='看不清', evidence=f'“{correction}”是印刷的字，不是红笔订正')
                item['correction'] = ''
    return result


PLAIN_PROMPT = """这是学生作业照片的一部分，照片上没有红笔，可能是用铅笔、黑笔或蓝笔批改的，也可能没有批改。
逐个列出能看到题号的每个空或每道题旁边的批改符号：
- number：印刷的题号或空号；
- mark：只能填 "勾"、"叉"、"无"。只认明显的对勾和叉；学生自己划掉重写的字、圈画、下划线都不算批改，填 "无"。
""" + _GROUPING + """
只输出 JSON，不要别的文字：
{"materials": [{"material": "...", "items": [{"number": "57", "mark": "勾"}]}], "note": ""}"""

RECOVER_PROMPT = """这是学生作业照片的一部分。找到{material}第 {numbers} {unit}（题号是印刷的）。对每一{unit}：
- sentence：照抄{where}，空的位置写 ____，学生手写的字不要抄进去；
- 必须能定位题号和同一行真正的填空。number_visible 写是否直接看清印刷空号。若只靠前后印刷空号定位，写 neighbor_before 和 neighbor_after 两个亲眼看见的相邻空号；它们必须恰好只夹这一个空。不能为了填满所问题号，把别处正常印刷的动词改写成空；
- hint：空后面括号里印刷的提示词，没有就填 ""；
- readable：判断标准只有一个——一个人仔细看这张照片，能不能看清这一处的印刷字。能看清就填 true，并且必须把整句照抄出来；人眼也看不清才填 false；
- reason：readable 为 false 时写原因，例如被手或纸挡住、被学生的字或涂改液盖住、拍糊了、没拍进照片；readable 为 true 时填 ""。
这张图里没有这个空就不要写它。只输出 JSON：{{"blanks": [{{"number": "题号", "number_visible": true, "neighbor_before": "", "neighbor_after": "", "sentence": "...", "hint": "", "readable": true, "reason": ""}}]}}"""


READING_RECOVER_PROMPT = """找到{material}第 {numbers} 题，按印刷题号逐题抄录。sentence 写完整题干（含画线词）和各个选项的字母、原文。阅读选择题通常没有填空横线，照原文抄；不要做题或抄学生笔迹。
只返回照片里能指认印刷题号的题。number_visible 表示是否亲眼看见了该印刷题号。读清题干和选项写 readable=true；看到了印刷题号，但原照片上题干或选项被挡住、模糊或没拍全，写 false，reason 指明缺哪一处。若连印刷题号都没看见，跳过，不猜它在图外的位置。
只输出 JSON：{{"blanks":[{{"number":"题号","number_visible":true,"sentence":"题干及选项","readable":true,"reason":""}}]}}"""


def recover_blanks(paths, numbers, material, settings, unit='空', *, full_page_only=False, pages=()):
    """A second, visual read of blanks the text could not settle.

    Returns ({number: dict(sentence, hint)}, {number: reason}): sentences read
    from the photos, and blanks the photo itself hides (the only case where the
    student is asked for a clearer version).
    """
    from .blank_evidence import answer_grid_numbers
    from .checked_papers import unreadable_print
    readings, hidden, readable_on_page = {}, {}, set()
    wanted = [str(n) for n in numbers]
    reading = unit == '题'
    prompt = READING_RECOVER_PROMPT if reading else RECOVER_PROMPT
    def look(url, requested, full_page=False, review=False):
        instruction = prompt.format(material=f'《{material}》这一篇的' if material else '', numbers='、'.join(requested),
                                    unit=unit, where='这个空所在的整句印刷文字')
        instruction += ('\n只抄有印刷题号及实际印刷内容的题，不要根据答题栏手写词、常识或熟悉的原题补字。'
                        '选项到纸边或画面边缘被截断，就算能猜出结尾也要写 false。'
                        '只有手写答案的横排答题格里没有原题句子，不能给出 sentence。')
        direction = ('这是学生发来的完整原图。只判断印刷内容，忽略学生选择或订正的笔迹。'
                     '原图上确实看不清印刷字、且能指出位置时，才写 readable=false，另给出 location 和 cause。'
                     'location 写题干、题干开头、题干末尾、某个选项（例如 D选项末尾）、空前的词、空后的词、'
                     '括号里的提示词或空所在的原句。cause 只填 模糊、遮挡、反光 或 没拍全。'
                     '若清楚看到本题在答题卡上只有答题横线，没有印刷题干，cause 单独填 只有答题卡。'
                     '页上没找到题、原因不确定或看不清的只是手写字时，不填这两个字段。'
                     if full_page else '按要求只输出 JSON。')
        if review:
            instruction += ('\n请独立复查这些题。把字和照片边缘、笔迹或水印的交界看仔细：透过水印、笔画仍能读出的，'
                            '照抄可见原文。确有印刷文字缺失才给出具体位置和原因，不能凭上一道题或没看到手写答案推断。')
        text = chat(settings, [
            {'role': 'system', 'content': instruction},
            {'role': 'user', 'content': [{'type': 'image_url', 'image_url': {'url': url}},
                                         {'type': 'text', 'text': direction}]}])
        return _json(text).get('blanks') or []

    def collect(blanks, requested, blocked=None):
        for blank in blanks if isinstance(blanks, list) else []:
            if not isinstance(blank, dict):
                continue
            number = re.sub(r'\D', '', str(blank.get('number') or ''))
            if number not in requested:
                continue
            bracketed = (not reading and str(blank.get('neighbor_before', '')).strip() == str(int(number) - 1)
                         and str(blank.get('neighbor_after', '')).strip() == str(int(number) + 1))
            if blank.get('number_visible') is not True and not bracketed:
                continue
            sentence = str(blank.get('sentence') or '').strip()
            readable = blank.get('readable') is True
            if blocked is not None and readable:
                readable_on_page.add(number)
            if readable and sentence and (reading or ('____' in sentence and re.search(r'[A-Za-z]{2,}', sentence))):
                readings.setdefault(number, dict(sentence=sentence if reading else sentence[:400],
                                                 hint=str(blank.get('hint') or '').strip()[:40]))
            elif blocked is not None and blank.get('readable') is False:
                location = str(blank.get('location') or '').replace(' ', '')
                if re.fullmatch(r'题干(?:开头|末尾)?|[A-G]选项(?:开头|末尾)?|空[前后]的词|括号里的提示词|空所在的原句', location):
                    if blank.get('cause') == '只有答题卡':
                        blocked[number] = '只有答题卡'
                        continue
                    cause = {'模糊':'有点糊', '遮挡':'被挡住了', '反光':'那儿反光，看不清字', '没拍全':'没拍全'}.get(str(blank.get('cause')))
                    if cause:
                        blocked[number] = location + cause

    thumbs = settings.thumbs_dir.resolve()
    files = list(dict.fromkeys(path for path in paths if path and Path(path).is_file()
                               and not Path(path).resolve().is_relative_to(thumbs)))
    all_originals = bool(files) and all(path in files for path in paths)
    by_path = {str(p.get('image_path')): p for p in pages}
    requested_by_file = {}
    checked = {}
    for path in files:
        page = by_path.get(str(path), {'image_path': str(path)})
        grid = set()
        if not reading:
            for kind in ('单词拼写', '语法填空'):
                grid.update(str(n) for n in answer_grid_numbers(page, kind)[0])
        known = {n: '只有答题卡' for n in wanted if n in grid}
        known.update({n: why for n, why in unreadable_print(page, unit).items() if n in wanted})
        checked[path] = known
        requested_by_file[path] = [n for n in wanted if n not in known]
    with QuestionThreadPool(max_workers=4, thread_name_prefix='u2-recover') as pool:
        if not full_page_only and not reading:
            crops = [(url, requested) for path, requested in requested_by_file.items() if requested
                     for url in _halves(_upright(path))]
            for (_, requested), blanks in zip(crops, pool.map(lambda pair: look(*pair), crops)):
                collect(blanks, requested)
        missing = [n for n in wanted if n not in readings]
        if missing:
            # A stem and its options can straddle the two detailed crops.
            def read_page(path, requested, review=False):
                if not requested:
                    return []
                try:
                    return look(_original_url(path), requested, full_page=True, review=review)
                except (GradeError, ValueError, OSError) as error:
                    log.warning('U2 full-page reading recovery: %s', type(error).__name__)
                    return None
            full_requests = [[n for n in missing if n in requested_by_file[path]] for path in files]
            candidates = {}
            for path, requested, blanks in zip(files, full_requests, pool.map(read_page, files, full_requests)):
                if blanks is None:
                    all_originals = False
                else:
                    candidates[path] = {}
                    collect(blanks, requested, candidates[path])
            if all_originals:
                observations = [*checked.values(), *candidates.values()]
                locations = {n: {page[n] for page in observations if n in page} - {'只有答题卡'} for n in missing}
                for page in checked.values():
                    for n, spot in page.items():
                        if n in locations and (not locations[n] or locations[n] == {spot}):
                            hidden[n] = spot
                for path, first in candidates.items():
                    pending = [n for n, spot in first.items() if n not in readings and n not in readable_on_page
                               and (not locations[n] or locations[n] == {spot})]
                    if not pending:
                        continue
                    second = {}
                    collect(read_page(path, pending, review=True), pending, second)
                    for n in pending:
                        if first[n] == second.get(n):
                            hidden[n] = first[n]
    for number in readings.keys() | readable_on_page:
        hidden.pop(number, None)
    return readings, hidden if all_originals else {}


def _original_url(path):
    """Keep the original pixels for deciding whether a student needs to retake a photo."""
    from PIL import Image, ImageOps
    with Image.open(path) as photo:
        mime = Image.MIME.get(photo.format)
        if mime in ('image/jpeg', 'image/png', 'image/webp'):
            data = Path(path).read_bytes()
        else:
            buffer = io.BytesIO()
            ImageOps.exif_transpose(photo).convert('RGB').save(buffer, format='PNG')
            mime, data = 'image/png', buffer.getvalue()
    return f'data:{mime};base64,' + base64.b64encode(data).decode('ascii')


ITEMS_PROMPT = """这是学生作业照片的一部分。找到{material}第 {numbers} 题（题号是印刷的）。对每一题：
- stem：照抄印刷的题干，空的位置写 ____，学生手写的字和勾画不要抄进去；
- options：照抄印刷的全部选项，每个选项写成 "A. ..." 这样的一行，字母和内容都照印刷的抄。若是七选五，照抄本篇公用的 A–G 备选句。带“巩固”等标题的题号必须同时对上练习标题，输出时保留题号前的标题（例如“巩固3”）。同页主练习的第3题不能代替它；
- readable：一个人仔细看这张照片，能不能看清这道题的印刷字。能看清就填 true，并且必须把题干和选项照抄出来；人眼也看不清才填 false。
这张图里没有这道题就不要写它，不要做题。只输出 JSON：{{"items": [{{"number": "14", "stem": "...", "options": "A. ...\\nB. ...", "readable": true}}]}}"""


def read_items(paths, numbers, material, settings, *, shared_bank=False):
    """The printed stem and options of these numbered items, read from the photos: {number: dict(stem, options)}.

    Used when the option an answer chose is not on the page as given (the photo
    text was jumbled): the answer is written again from what U2 copies here.
    """
    wanted = list(dict.fromkeys(str(n) for n in numbers))
    found, disputed = {}, set()

    def look(url, requested):
        text = chat(settings, [
            {'role': 'system', 'content': ITEMS_PROMPT.format(
                material=f'《{material}》这一份的' if material else '', numbers='、'.join(requested))},
            {'role': 'user', 'content': [{'type': 'image_url', 'image_url': {'url': url}},
                                         {'type': 'text', 'text': '按要求只输出 JSON。'}]}])
        return _json(text).get('items') or []

    def collect(items, requested):
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            number = re.sub(r'[\s第题]|练习', '', str(item.get('number') or ''))
            stem = str(item.get('stem') or '').strip()
            options = str(item.get('options') or '').strip()
            labels = re.findall(r'(?<![A-Za-z])([A-G])\s*[.．、]', options)
            valid_orders = ('ABCDEFG',) if shared_bank else ('ABCD', 'ABCDEFG')
            if (number not in requested or number in disputed or not stem or ''.join(labels) not in valid_orders
                    or item.get('readable') in (False, 'false', 'False', 0)):
                continue
            old = found.get(number)
            if old and re.findall('[a-z]+', old['options'].lower()) != re.findall('[a-z]+', options.lower()):
                disputed.add(number)
                found.pop(number)
            else:
                found[number] = dict(stem=stem, options=options)

    files = list(dict.fromkeys(path for path in paths if path and Path(path).is_file()))
    urls = [url for path in files for url in _halves(_upright(path))]
    with QuestionThreadPool(max_workers=4, thread_name_prefix='u2-items') as pool:
        for items in pool.map(lambda url: look(url, wanted), urls):
            collect(items, wanted)
        missing = [n for n in wanted if n not in found]
        if missing:
            disputed.clear()  # Full pages include the heading and rows cut by a crop.
            for items in pool.map(lambda path: look(_url(_upright(path)), missing), files):
                collect(items, missing)
    return found


MARK_PROMPT = """这是一张作业照片上一个候选批改记号的特写。只看{pen}手写笔迹：它是对勾、叉、一条划掉学生答案的线，还是写的字母或单词？彩色印刷、底纹、页眉、正文里的划重点及背景物品都填“其他”。
不要猜它批改的是哪道题，也不要自己做题。只输出 JSON：{"kind": "勾/叉/划线/字/其他", "text": "kind 是字时照抄写的字母，否则空字符串"}"""

HAND_PROMPT = """这是一张作业照片的局部特写，彩色的批改笔迹已经擦掉，原来批改的位置画了蓝框。
照抄蓝框旁边学生自己手写的那个英文答案（写在横线上或横线上方的那一处），一个字母一个字母照抄：不要补全、不要纠正拼写、不要替学生做题。
学生自己划掉的写进 crossed，没划掉的写进 answer；看不清写 "?"。只输出 JSON：{"answer": "...", "crossed": "..."}"""


def _url(image, scale=1.0):
    if scale != 1.0:
        image = image.resize((max(1, int(image.width * scale)), max(1, int(image.height * scale))))
    buffer = io.BytesIO()
    image.save(buffer, format='JPEG', quality=92)
    return 'data:image/jpeg;base64,' + base64.b64encode(buffer.getvalue()).decode('ascii')


def _mark_prompt(colour):
    # The close-up looks at the pen that was separated: a blue correction is not "彩色（红、绿、紫）".
    return MARK_PROMPT.replace('{pen}', f'{colour}色' if colour else '彩色')


def _read_marks(image, boxes, ask, colour='', *, stem_context=None, separated=None):
    """Every numbered mark read on its own close-up: {id: (kind, text)}.

    On a pale photo the look over half a page misread the marks themselves
    ("Indonesian" for a red "into", a small tick as a cross) while placing
    them on the right blanks; one mark at a time is read reliably.
    """
    width, height = image.size

    def one(mark_id):
        x0, y0, x1, y1 = boxes[mark_id - 1]
        area = (max(0, x0 - 10), max(0, y0 - 10), min(width, x1 + 10), min(height, y1 + 10))
        crop = image.crop(area)
        prompt = _mark_prompt(colour)
        if stem_context and mark_id in stem_context and separated is not None:
            from PIL import Image
            pair = Image.new('RGB', (crop.width * 2 + 8, crop.height), 'white')
            pair.paste(crop, (0, 0))
            pair.paste(separated.crop(area), (crop.width + 8, 0))
            crop = pair
            prompt += ('\n左右是同一处笔迹：左边原色，右边只突出彩笔。若一笔划过黑色原选，旁边另写了彩色字母，'
                       '记录另写的字母。只有划线或勾就记录相应符号，不把相交的笔画猜成字母。')
        try:
            value = _json(ask(prompt, _url(crop, max(1.0, 160 / max(1, min(crop.size))))))
        except Exception as error:
            log.warning('U2 mark close-up failed: %s', error)
            return mark_id, None
        kind, text = str(value.get('kind') or ''), str(value.get('text') or '').strip()[:80]
        if kind == '字' and text.strip(' .') in ('v', 'V', '√', 'J', '✓', 'L'):
            kind, text = '勾', ''        # a tick read as a letter
        elif kind == '字' and re.fullmatch(r'[A-G]', text.strip(' .')):
            text = text.strip(' .')      # an option letter: the correction of a choice item (11-22 #98: G, B)
        elif kind == '字' and len(_letters(text)) == 1 and _letters(text) not in ('a', 'i'):
            kind, text = '其他', ''      # a stray fragment read as one letter ("e")
        return mark_id, (kind, text)

    with QuestionThreadPool(max_workers=8, thread_name_prefix='u2-mark') as pool:
        return {k: v for k, v in pool.map(one, range(1, len(boxes) + 1)) if v}


def _apply_marks(look, reads):
    """Put each close-up reading in place of what the half-page look said about that mark."""
    for material in look.get('materials', []):
        for item in material.get('items', []):
            kinds = [reads[i] for i in item.get('ids', []) if i in reads]
            if not kinds:
                continue
            words = [text for kind, text in kinds if kind == '字' and text]
            if any(kind == '勾' for kind, _ in kinds) and not any(kind == '叉' for kind, _ in kinds):
                # A tick decides: a stray neighbouring mark must not make it wrong.
                item.update(red='勾', correction='')
            elif words:
                item.update(red='订正', correction=' '.join(words))
            elif any(kind in ('叉', '划线') for kind, _ in kinds):
                item.update(red='叉', correction='')
            else:
                item.update(red='无', correction='')
    return look


def _closeups(result, image, student_image, boxes, ask, reads=None, colour=''):
    """Settle the blanks left 看不清 with two close-ups each.

    看不清 means the red word read the same as the student's answer: either the
    look copied the faint grey word as the red one (it was a tick), or it wrote
    the right answer in as the student's (the model knows grammar). A close-up
    of the mark alone says tick or word; a close-up of the student's writing
    beside it, with almost no sentence around, gets read letter by letter.
    """
    from PIL import ImageDraw
    todo = [i for m in result['materials'] for i in m['items']
            if i['mark'] == '看不清' and i.get('ids') and not i.get('original_uncertain')]
    if not todo:
        return result
    width, height = image.size

    def mark_of(mark_id):
        x0, y0, x1, y1 = boxes[mark_id - 1]
        crop = image.crop((max(0, x0 - 10), max(0, y0 - 10), min(width, x1 + 10), min(height, y1 + 10)))
        value = _json(ask(_mark_prompt(colour), _url(crop, max(1.0, 160 / max(1, min(crop.size))))))
        return str(value.get('kind') or ''), str(value.get('text') or '').strip()[:80]

    def hand_of(mark_id):
        x0, y0, x1, y1 = boxes[mark_id - 1]
        area = (max(0, x0 - 260), max(0, y0 - 70), min(width, x1 + 160), min(height, y1 + 70))
        crop = student_image.crop(area)
        ImageDraw.Draw(crop).rectangle((x0 - area[0] - 4, y0 - area[1] - 4, x1 - area[0] + 4, y1 - area[1] + 4),
                                       outline=(0, 70, 220), width=3)
        value = _json(ask(HAND_PROMPT, _url(crop, 2.0)))
        return str(value.get('answer') or '').strip()[:80]

    def settle(item):
        try:
            kinds = [(reads or {}).get(i) or mark_of(i) for i in item['ids'] if 1 <= i <= len(boxes)]
        except Exception as error:
            log.warning('U2 close-up failed: %s', error)
            return
        words = [text for kind, text in kinds if kind == '字' and text]
        if words:
            correction = ' '.join(words)
            try:
                answer = hand_of(item['ids'][0])
            except Exception:
                answer = '?'
            if answer and answer != '?' and not _same(answer, correction):
                item.update(mark='错', student=answer, correction=correction, evidence=f'特写：红笔写 {correction}')
            else:
                item.update(mark='错', student='?', correction=correction,
                            evidence=f'特写：红笔写 {correction}，学生原答案没看清')
        elif any(kind in ('叉', '划线') for kind, _ in kinds):
            item.update(mark='错', correction='', evidence='特写：红叉或红线划掉')
        elif kinds and all(kind == '勾' for kind, _ in kinds):
            item.update(mark='对', correction='', evidence='特写：红勾')

    with QuestionThreadPool(max_workers=6, thread_name_prefix='u2-close') as pool:
        list(pool.map(settle, todo))
    return result


def _json(text):
    text = re.sub(r'```(?:json)?', '', text)
    start = text.find('{')
    if start < 0 or text.lstrip().startswith('['):
        raise RetryableGradeError('U2_INVALID_JSON')
    try:
        decoder = json.JSONDecoder()
        payload = text[start:]
        value, end = decoder.raw_decode(payload)
        tail = payload[end:].lstrip()
        # Some successful replies repeat the object. A truncated repeat is still an incomplete response.
        while tail.startswith('{'):
            repeated, end = decoder.raw_decode(tail)
            if repeated != value:
                raise ValueError('conflicting JSON objects')
            tail = tail[end:].lstrip()
        if tail.startswith(('[', ']', '}', ',')):
            raise ValueError('unexpected trailing JSON')
    except ValueError:
        raise RetryableGradeError('U2_INVALID_JSON') from None
    return value


def _halves(image):
    """Top and bottom half with 8% overlap, as JPEG data URLs: a dense page read
    whole got many blanks wrong, each half read on its own far fewer."""
    width, height = image.size
    overlap = int(height * 0.08)
    urls = []
    for box in ((0, 0, width, height // 2 + overlap), (0, height // 2 - overlap, width, height)):
        buffer = io.BytesIO()
        image.crop(box).save(buffer, format='JPEG', quality=90)
        urls.append('data:image/jpeg;base64,' + base64.b64encode(buffer.getvalue()).decode('ascii'))
    return urls


def _key(name):
    return re.sub(r'\W', '', name.casefold())


def _merge(halves):
    """Join the two halves: a passage cut in the middle continues; overlap duplicates go."""
    materials, notes = [], []
    for index, half in enumerate(halves):
        if half.get('note'):
            notes.append(half['note'])
        for position, material in enumerate(half['materials']):
            same = next((m for m in materials if m.get('type') == material.get('type')
                         and _key(m['material']) == _key(material['material'])), None)
            if same is None and index and position == 0 and materials and not HEADING.search(material['material']):
                # A horizontal cut through two columns need not resume the last
                # article above it. Reading rows cannot extend a 5-gap exercise.
                prior_type = materials[-1].get('type')
                this_type = material.get('type')
                if not (prior_type != this_type and {prior_type, this_type} <= {'阅读理解', '七选五', '完形填空', '语法填空'}):
                    same = materials[-1]
            if same is None:
                materials.append(dict(material, items=list(material['items'])))
                continue
            for item in material['items']:
                old = next((i for i in same['items'] if i['number'] == item['number']), None)
                if old is None:
                    same['items'].append(item)
                    continue
                # One clear reading can fill a blank. Two conflicting positive readings cannot.
                rank = {'错': 2, '对': 2, '看不清': 1}
                better, other = (item, old) if rank.get(item['mark'], 0) > rank.get(old['mark'], 0) else (old, item)
                objective = material.get('type') in ('阅读理解', '七选五', '完形填空')
                choices = {i['student'] for i in (old, item) if i.get('student') in tuple('ABCDEFG')}
                if better.get('original_uncertain') or other.get('original_uncertain') or objective and len(choices) > 1:
                    better = dict(better, student='?', original_uncertain=True, paired_mark_verified=False)
                elif better['student'] in ('', '?') and other['student'] not in ('', '?'):
                    better = dict(better, student=other['student'])
                if objective and {old['mark'], item['mark']} == {'对', '错'}:
                    better = dict(better, mark='看不清', correction='', ids=[], paired_mark_verified=False,
                                  evidence='上下两次读到的批改符号不一致')
                elif objective and old['mark'] == item['mark'] == '错':
                    corrections = {i['correction'] for i in (old, item) if i.get('correction') in tuple('ABCDEFG')}
                    same_ink = bool(old.get('ids')) and set(old['ids']) == set(item.get('ids') or [])
                    if len(corrections) == 1 and same_ink and not (old.get('correction_unclear') or item.get('correction_unclear')):
                        better = dict(better, correction=next(iter(corrections)))
                    elif corrections and old.get('correction') != item.get('correction'):
                        better = dict(better, correction='', ids=[], paired_mark_verified=False, correction_unclear=True,
                                      evidence='两次均读为错，订正字母未能辨清')
                better = dict(better, **{k: better.get(k) or other.get(k, '') for k in ('hint', 'before', 'after')})
                same['items'][same['items'].index(old)] = better
    merged = dict(materials=materials, note='；'.join(notes)[:300])
    warnings = list(dict.fromkeys(w for half in halves for w in half.get('mark_warnings') or []))
    if warnings:
        merged['mark_warnings'] = warnings
    return merged


def _same(a, b):
    return re.sub(r'[^a-z]', '', a.casefold()) == re.sub(r'[^a-z]', '', b.casefold())


def _parse(text):
    """The model's JSON as materials with plain string fields."""
    value = _json(text)
    if not isinstance(value.get('materials'), list):
        raise RetryableGradeError('U2_INVALID_MATERIALS')
    materials = []
    for material in value['materials']:
        if not isinstance(material, dict) or not isinstance(material.get('items'), list):
            raise RetryableGradeError('U2_INVALID_MATERIALS')
        if any(not isinstance(item, dict) or not str(item.get('number') or '').strip()
               for item in material['items']):
            raise RetryableGradeError('U2_INVALID_ITEMS')
        items = [{k: str(v if v is not None else '').strip()[:80] for k, v in item.items()}
                 for item in material['items']]
        for item in items:
            item['number'] = re.sub(r'[^\d]', '', item['number']) or item['number']
        materials.append(dict(material=str(material.get('material') or '').strip()[:120],
                              type=str(material.get('type') or '').strip()[:20], items=items))
    return dict(materials=materials, note=str(value.get('note') or '').strip()[:300])


def _heading(name):
    match = re.match(r'^[（(]\s*([一二三四五六七八九十\d]+)\s*[)）]', name or '')
    return match.group(1) if match else None


def _plain_marks(look):
    """The no-colour fallback look as red-look items: ticks and crosses only."""
    return dict(materials=[dict(material=m['material'], items=[
        dict(number=i['number'], red=i.get('mark') if i.get('mark') in ('勾', '叉') else '无', correction='', ids=[])
        for i in m['items']]) for m in look['materials']], note=look.get('note', ''))


def _passage_partners(students, reds):
    """Pair a marking passage at most once, even if the two looks visit columns in a different order."""
    if len(students) == len(reds) == 1:
        return {0: 0}
    labels = [_key(m.get('material') or '') for m in reds]
    names = [_key(m.get('material') or '') for m in students]
    student_rows = [{i['number'] for i in m['items'] if i['number'].isdigit() and
                     (i.get('before') or i.get('after') or i.get('hint'))} for m in students]
    red_rows = [{i['number'] for i in m['items'] if i['number'].isdigit()} for m in reds]
    def evidence(i, j):
        a, b = names[i], labels[j]
        if a and a == b:
            return 4
        if min(len(a), len(b)) >= 12 and (a in b or b in a):
            return 3
        heading = _heading(students[i].get('material'))
        if heading and heading == _heading(reds[j].get('material')):
            return 2
        if len(students) != len(reds):
            return 0    # a marking group may span several articles; match only independently numbered rows
        shared = student_rows[i] & red_rows[j]
        if any(sum(n in ns for ns in student_rows) == sum(n in ns for ns in red_rows) == 1 for n in shared):
            return 1
        return 0
    partners, taken = {}, set()
    for strength in (4, 3, 2, 1):
        possible = {i: [j for j in range(len(reds)) if j not in taken and evidence(i, j) == strength]
                    for i in range(len(students)) if i not in partners}
        for i, candidates in possible.items():
            if len(candidates) == 1 and sum(candidates[0] in matches for matches in possible.values()) == 1:
                partners[i] = candidates[0]
                taken.add(candidates[0])
    if len(students) == len(reds) and len(partners) == len(students) - 1:
        i = next(k for k in range(len(students)) if k not in partners)
        j = next(k for k in range(len(reds)) if k not in taken)
        # Early saved looks predate before/after fields. Two independently
        # read numbers still identify the last remaining continuation.
        printed = {row['number'] for row in students[i]['items'] if row['number'].isdigit()}
        if student_rows[i] & red_rows[j] or len(printed & red_rows[j]) >= 2:
            partners[i] = j     # remaining pair agrees on an independently read printed item
    return partners


def _passage_gloss(item, note):
    correction = item.get('correction') or ''
    if item.get('red') != '订正' or not re.fullmatch(r'[（(]?[\u3400-\u9fff]{1,8}[）)]?', correction):
        return False
    for clause in re.split(r'[。；;\n]', note or ''):
        ids = set(re.findall(r'\bR(\d+)\b', clause, re.ASCII))
        if (ids & {str(n) for n in item.get('ids') or []} and re.search(r'正文|行间|夹行|词义|释义|译注', clause)
                and re.search(r'推断|推测|猜测|未见题号|未看到题号', clause)):
            return True
    return False


def _mixed_originals(student):
    """A saved student look may explicitly report taking a later blue choice over a black one."""
    note = student.get('note') or ''
    out = set()
    for clause in re.split(r'[；;。\n]', note):
        if not (re.search(r'黑蓝|蓝黑|黑笔.{0,10}蓝笔|蓝笔.{0,10}黑笔', clause)
                and re.search(r'(?:取|以)蓝(?:色|笔).{0,5}(?:最终|为准)|(?:原选|原答案|先后|作者).{0,5}(?:无法确定|分不清)', clause)):
            continue
        m = re.search(r'第?\s*(\d+(?:\s*[、,，和及]\s*\d+)*)\s*[题空]', clause)
        if not m:
            continue
        numbers = set(re.findall(r'\d+', m[1]))
        homes = [i for i, mat in enumerate(student['materials']) if numbers <=
                 {p['number'] for p in mat['items'] if p.get('before') or p.get('after') or p.get('hint')}]
        if len(homes) == 1:
            out.update((homes[0], n) for n in numbers)
    return out


def _combine(student, red, pen='红笔'):
    """One half: the student's answers and the red marks, matched by passage and number."""
    reds = red['materials'] if red else []
    # The two looks often name the same passage differently. A number marked in
    # only one passage of this half needs no name; repeated numbers go by name.
    by_number = {}
    for m in reds:
        for i in m['items']:
            by_number.setdefault(i['number'], []).append(i)
    student_numbers = {}
    for m in student['materials']:
        for i in m['items']:
            student_numbers[i['number']] = student_numbers.get(i['number'], 0) + 1
    materials, warnings = [], []
    partners = _passage_partners(student['materials'], reds)
    mixed = _mixed_originals(student)
    owners = {id(item): j for j, m in enumerate(reds) for item in m['items']}
    taken = set(partners.values())
    for position, material in enumerate(student['materials']):
        partner = reds[partners[position]] if position in partners else None
        marks = {n: found[0] for n, found in by_number.items() if len(found) == 1 and student_numbers.get(n) == 1
                 and (owners[id(found[0])] not in taken or owners[id(found[0])] == partners.get(position))}
        marks.update({i['number']: i for i in (partner or {}).get('items', [])})
        items = []
        for item in material['items']:
            uncertain = (position, item['number']) in mixed
            answer = '?' if uncertain else item.get('student', '')
            if uncertain:
                warnings.append(f'{material["material"]}第{item["number"]}题有黑蓝两种手写，原批改记录不能确定学生原选')
            red_item = marks.get(item['number'], {})
            kind, correction = red_item.get('red', '无'), red_item.get('correction', '')
            if kind == '勾':
                mark, evidence = '对', f'{pen}打勾'
            elif kind == '叉':
                mark, evidence = '错', f'{pen}打叉'
            elif kind == '订正' and correction:
                if answer and _same(answer, correction):
                    mark, evidence = '看不清', f'{pen}写的“{correction}”和学生答案一样'
                else:
                    mark, evidence = '错', f'{pen}订正为 {correction}'
            elif kind == '归属不明':
                mark, evidence = '看不清', '这处批改记号对应的题号未能确认'
            elif red is None:
                mark, evidence = ('未作答' if not answer else '未批改'), '整张照片没有批改痕迹'
            else:
                mark, evidence = ('未作答' if not answer else '未批改'), f'附近没有{pen}批改'
            if uncertain and (kind in ('无', '归属不明') or (kind == '订正' and material.get('type') in
                    ('阅读理解', '完形填空', '七选五') and not re.fullmatch('[A-G]', correction))):
                mark, correction, evidence = '看不清', '', '同一位置有黑蓝两种手写，原选和订正尚未区分'
            items.append(dict(number=item['number'], student=answer, mark=mark,
                              correction=correction if mark == '错' else '', evidence=evidence,
                              ids=red_item.get('ids', []),
                              **({'original_uncertain': True} if uncertain else {}),
                              **{k: item.get(k, '') for k in ('hint', 'before', 'after')}))
        # Numeric overlap establishes the common rows. It cannot bind other
        # rows of a multi-passage red look that the student view never located.
        keep_orphans = partner and (len(reds) == len(student['materials']) or
                                    _key(partner['material']) == _key(material['material']))
        for red_item in partner['items'] if keep_orphans else []:
            number = red_item['number']
            # Marked in red, but no passage of this half has the student's answer: keep the mark.
            if number not in student_numbers and red_item.get('red') in ('勾', '叉', '订正'):
                if _passage_gloss(red_item, (red or {}).get('note')):
                    warnings.append(f'正文夹行注释「{red_item["correction"]}」没有印刷题号对应，未计为第{number}题订正')
                    continue
                mark = '对' if red_item['red'] == '勾' else '错'
                items.append(dict(number=number, student='?', mark=mark,
                                  correction=red_item.get('correction', '') if mark == '错' else '',
                                  evidence='学生答案没读出来，只看到红笔', ids=red_item.get('ids', [])))
        items.sort(key=lambda i: int(i['number']) if i['number'].isdigit() else 999)
        materials.append(dict(material=material['material'], type=material.get('type', ''), items=items))
    notes = [n for n in (student.get('note'), (red or {}).get('note')) if n]
    result = dict(materials=materials, note='；'.join(notes))
    if warnings:
        result['mark_warnings'] = warnings
    return result


def _grade_key(path, settings):
    raw = Path(path).read_bytes()
    return sha256(f'{VERSION}:{settings.u2_model}:{sha256(raw).hexdigest()}'.encode()).hexdigest()


def grade_picture(path, settings, *, digest=None, cached_only=False, retry_deadline=None, margin_deadline=None):
    """One photo -> its marking, cached by image content and model."""
    from .checked_papers import page_grade, reviewed_ink
    original = page_grade({'image_path': path})
    if original:
        return original
    digest = digest or _grade_key(path, settings)
    directory = settings.data_dir / 'u2-grade'
    cached = directory / (digest + '.json')
    with _cache_locks_guard:
        lock = _cache_locks.setdefault(cached, Lock())
    with lock:
        record = _grade_cached_picture(path, settings, cached, cached_only=cached_only, retry_deadline=retry_deadline)
        from .bottom_ink import restore
        changed = restore(record,path,digest)
        if record:
            changed |= _review_stacked(record, path, digest, settings, not cached_only, margin_deadline if margin_deadline is not None else retry_deadline)
        if record is not None and record.get('margin_ink_checked') != MARGIN_INK_VERSION:
            _review_margin(record,path,digest,settings,allow_model=not cached_only,
                           deadline=margin_deadline if margin_deadline is not None else retry_deadline)
            changed |= record.get('margin_ink_checked') == MARGIN_INK_VERSION
        changed |= _review_desk(record, path, digest)
        if changed:
            _save_cache(cached, record)
        return reviewed_ink(record, {'image_path': path})


def _review_stacked(record, path, key, settings, allow_model, deadline):
    from .stacked_margin import review
    try:
        return review(record, path, key, settings, allow_model=allow_model, deadline=deadline)
    except (GradeError, OSError, ValueError, RuntimeError) as exc:
        log.warning('跨题行的红笔复读未完成，保留原图和看图记录：%s', type(exc).__name__)
        return False


def _review_margin(record, path, key, settings, **options):
    from .margin_ink import review
    try:
        review(record,path,key,settings,**options)
    except (OSError,ValueError,RuntimeError) as exc:
        log.warning('卷面笔迹复核未完成，保留已有材料：%s', type(exc).__name__)
        note = '卷面笔迹复核未完成，保留已有材料。'
        record['mark_warnings'] = list(dict.fromkeys([*(record.get('mark_warnings') or []),note]))


def _review_desk(record, path, key):
    from .desk_ink import from_original, reconcile
    if not record or record.get('desk_ink_checked') == 2:
        return False
    info = record.get('desk_ink')
    if not info and record.get('red_marks') != 2:
        return False
    try:
        info = info or from_original(str(path), key)
        reconcile(record, {'image_path': path}, info, legacy='desk_ink' not in record)
    except (OSError, ValueError, RuntimeError) as exc:
        log.warning('纸外笔杆复核暂未完成，保留卷面材料：%s', type(exc).__name__)
        return False
    record['desk_ink_checked'] = 2
    return True


def _verify_saved_marks(path, prior):
    checked = prior.get('mark_geometry_checked')
    if checked == MARK_GEOMETRY_VERSION or not prior.get('red_marks'):
        return False
    items = (i for m in prior.get('materials', []) if m.get('type') in ('阅读理解', '其他')
             for i in m.get('items', []) if i.get('ids'))
    from .mark_geometry import annotation_candidates, independent_ticks, stem_letter_rows, verify
    if not (checked != 2 and any(not checked or (len(i['ids']) >= 2 and not i.get('correction')) for i in items)
            or stem_letter_rows(prior.get('materials', [])) or independent_ticks(prior)
            or annotation_candidates(prior.get('materials', []))):
        return False
    try:
        image = _upright(path)
        mask, colour = mark_ink(image)
        boxes = red_marks(mask)
        if prior.get('reading_frame_added'):
            from .reading_ink import reading_frame_marks
            boxes.extend(reading_frame_marks(image, mask, colour, boxes))
        boxes.extend(prior.get('bottom_ink_boxes') or [])
        verify(prior, image, mask, colour, boxes)
    except (OSError, ValueError, RuntimeError) as error:
        log.warning('Could not verify cached marking geometry: %s', error)
        return False
    prior['mark_geometry_checked'] = MARK_GEOMETRY_VERSION
    return True


def _grade_cached_picture(path, settings, cached, *, cached_only=False, retry_deadline=None):
    try:
        prior = json.loads(cached.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        prior = None
    refresh = False
    if _can_reuse_grade(prior, path, cached.stem):
        refresh = _needs_frame_read(prior, path, cached.stem)
        if not refresh:
            if _verify_saved_marks(path, prior):
                _save_cache(cached, prior)
            return dict(prior, reused=True)
    # Check after acquiring the image lock. Another worker can finish this
    # exact photo, or use up the remaining retry window while we wait.
    if cached_only or retry_deadline is not None and time.time() >= retry_deadline:
        return _pending_frame_read(prior) if refresh else None
    started = time.time()
    image = _upright(path)
    if refresh:
        from .reading_ink import framed_rows
        mask, colour = mark_ink(image)
        boxes = red_marks(mask)
        frame = framed_rows(image, mask, colour, boxes)
        if frame:
            _read_page_frame(prior, image, mask, frame, boxes, settings, retry_deadline)
            _save_cache(cached, prior)
            return dict(prior, reused=False)
    from . import cloze_table
    try:
        result = cloze_table.read(image, settings)
    except (GradeError, ValueError) as error:
        log.warning('U2 option table: %s; using page grading', type(error).__name__)
        result = None
    if result is None:
        try:
            result = _grade_page(image, settings)
        except (GradeError, OSError, ValueError):
            if refresh:
                return _pending_frame_read(prior)
            raise
    return _cache_grade(cached, result, started, settings)


def _ask_grade(settings, prompt, url, effort=None, **options):
    return chat(settings, [
        {'role': 'system', 'content': prompt},
        {'role': 'user', 'content': [
            {'type': 'image_url', 'image_url': {'url': url}},
            {'type': 'text', 'text': '按要求只输出 JSON。'}]}], effort=effort, **options)


def _read_page_frame(result, image, mask, frame, boxes, settings, deadline=None):
    from .reading_ink import read_framed_rows
    def ask(prompt, url):
        timeout = settings.u2_timeout_seconds
        if deadline is not None:
            timeout = min(timeout, deadline - time.time())
            if timeout <= 0:
                raise RetryableGradeError('U2_RETRY_WINDOW_EXPIRED')
        return _ask_grade(settings, prompt, url, effort='low', timeout=timeout, attempts=1)
    read_framed_rows(result, image, mask, frame, len(boxes) + 1, ask)
    extra = [b for n in sorted(frame) for b in frame[n]['boxes']]
    boxes.extend(extra)
    result.update(reading_frame_checked=True, reading_frame_added=len(extra), red_marks=len(boxes))


def _grade_page(image, settings):
    from .reading_ink import framed_rows, printed_mark_context
    from . import bottom_ink
    from .desk_ink import recover
    mask, colour, _ = _detect_mark_ink(image)
    mask, desk = recover(image, mask, colour)
    boxes = red_marks(mask)
    frame = framed_rows(image, mask, colour, boxes)
    bottom = bottom_ink.find(image, mask, colour)
    first_bottom_id = len(boxes) + 1
    if bottom and not frame:
        boxes.extend(bottom['boxes'])
    student_image, red_image = separate(image, mask)
    stem_context = printed_mark_context(image, boxes)

    ask = partial(_ask_grade, settings)

    def red_look(url, visible_ids):
        """The numbered red marks of one half. The model sometimes answers for
        none or few of them; with the count known, such a look is asked again."""
        if not visible_ids:
            return {'marks': []}
        best, covered = None, -1
        prompt = RED_PROMPT
        nearby = [f'R{i}：{stem_context[i]}' for i in sorted(visible_ids) if i in stem_context]
        if nearby:
            prompt += ('\n以下为各框旁从原色图读到的题干。用题干和原图核实归属，缺失的数字不可自行补号。\n'
                       + '\n'.join(nearby))
        for _ in range(2):
            value = _json(ask(prompt, url))
            if not isinstance(value.get('marks'), list):
                raise RetryableGradeError('U2_INVALID_MARKS')
            value['marks'] = _visible_marks(value.get('marks') or [], visible_ids)
            ids = {m['id'] for m in value['marks']}
            if len(ids) > covered:
                best, covered = value, len(ids)
            if covered >= 0.6 * len(visible_ids):
                break
        if best is None:
            raise RetryableGradeError('U2_INVALID_MARKS')
        return best

    def read(job):
        kind, url, expected = job
        if kind == 'student':
            return _parse(ask(STUDENT_PROMPT, url))
        if kind == 'plain':
            return _plain_marks(_parse(ask(PLAIN_PROMPT, url)))
        return red_look(url, expected)

    width, height = image.size
    overlap = int(height * 0.08)
    in_half = [{i for i, b in enumerate(boxes, 1) if b[1] < height // 2 + overlap},
               {i for i, b in enumerate(boxes, 1) if b[3] >= height // 2 - overlap}]
    jobs = [('student', url, 0) for url in _halves(student_image)]
    if boxes:
        jobs += [('red', url, expected) for url, expected in zip(_halves(_labelled(red_image, boxes)), in_half)]
    else:
        # No coloured pen: pencil or black/blue marks, if any. Ticks and crosses only.
        jobs += [('plain', url, 0) for url in _halves(image)]
    with QuestionThreadPool(max_workers=5, thread_name_prefix='u2-look') as pool:
        reading = pool.submit(_read_marks, image, boxes, ask, colour,
                              stem_context=stem_context, separated=red_image) if boxes else None
        looks = list(pool.map(read, jobs))
        reads = reading.result() if reading else {}
    if boxes:
        if frame:
            visible_numbers = {str(i['number']) for look in looks[:2] for m in look['materials'] for i in m['items']}
            for look in looks[2:]:
                look['marks'] = [m for m in look['marks'] if str(m.get('number')) in visible_numbers]
        _resolve_mark_numbers(looks[2:], looks[:2], reads)
        looks[2:] = [_apply_marks(_red_items(look), reads) for look in looks[2:]]
    has_red = bool(boxes)
    pen = f'{colour}笔' if has_red else '铅笔或黑笔'
    halves = [_combine(looks[i], looks[i + 2], pen) for i in (0, 1)]
    merged = _merge(halves)
    if has_red:
        merged = _closeups(merged, image, student_image, boxes, ask, reads, colour)
        merged = _check_corrections(merged, mask, student_image)
    result = dict(merged, looks=looks, red_marks=len(boxes), reading_frame_checked=True)
    if desk:
        result['desk_ink'] = desk
    if frame:
        _read_page_frame(result, image, mask, frame, boxes, settings)
        first_bottom_id = len(boxes) + 1
    try:
        from .mark_geometry import verify
        verify(result, image, mask, colour, boxes)
    except (OSError, ValueError, RuntimeError) as error:
        log.warning('Could not verify marking geometry: %s', error)
    else:
        result['mark_geometry_checked'] = MARK_GEOMETRY_VERSION
    bottom_ink.apply(result,bottom,first_bottom_id)
    return result


def _cache_grade(cached, result, started, settings):
    result.update(status='GRADED', seconds=round(time.time() - started, 1), model=settings.u2_model,
                  sparse_red_checked=True)
    _save_cache(cached, result)
    return dict(result, reused=False)


def _save_cache(cached, result):
    temporary = None
    try:
        cached.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=cached.parent, suffix='.tmp', mode='w', encoding='utf-8', delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(result, stream, ensure_ascii=False)
        temporary.replace(cached)
        temporary = None
    except OSError as error:
        log.warning('U2 grading cache write failed: %s', type(error).__name__)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                log.warning('U2 grading cache temporary file could not be removed')


def grade(payload, settings, *, retry_deadline=None):
    """Grade the photos in the student's image catalogue: this batch first, then the newest earlier ones."""
    result = dict(status='DISABLED', note='未开启', images=[])
    if not settings.u2_enabled:
        return result
    catalog = payload.get('image_catalog') or []
    if not catalog:
        return dict(result, status='NO_IMAGE', note='没有图片')
    current = [p for p in catalog if p.get('question_id') == payload.get('id')]
    earlier = [p for p in reversed(catalog) if p.get('question_id') != payload.get('id')]
    linked = {(p.get('quoted') or {}).get('question_id') for p in payload.get('parts', [])} - {None}
    if linked or (payload.get('intent') or {}).get('category') == 1:
        earlier = [p for p in earlier if p.get('question_id') in linked]
    pictures = (current + earlier)[:MAX_IMAGES]
    if not pictures:
        return dict(result, status='NO_IMAGE', note='本题没有关联图片')
    has_key = bool(credentials(settings))
    previous = {r['message_id']: r for r in (payload.get('grading') or {}).get('images', [])
                if r.get('message_id') is not None}
    limit = max(1, settings.max_attempts)

    def one(part):
        record = dict(image=part['image_number'], message_id=part['id'], question_id=part.get('question_id'),
                      status='NO_ORIGINAL', materials=[], note='')
        path = part.get('image_path')
        if not path or not Path(path).is_file():
            record['error'] = '只有聊天缩略图，看不清字'
            return record
        try:
            key = _grade_key(path, settings)
            record['source_key'] = key
            prior = previous.get(part['id'], {})
            if prior.get('source_key') != key:
                prior = {}
            reusable = _can_reuse_grade(prior, path, key)
            refresh = reusable and _needs_frame_read(prior, path, key)
            if refresh and (not has_key or retry_deadline is not None and time.time() >= retry_deadline):
                return dict(_pending_frame_read(prior), image=record['image'])
            if reusable and not refresh:
                from .checked_papers import page_grade, reviewed_ink
                original = page_grade(part)
                if original:
                    return dict(prior, **original, image=record['image'], reused=True)
                _verify_saved_marks(path, prior)
                _review_stacked(prior, path, key, settings, has_key, retry_deadline)
                from .bottom_ink import restore
                restore(prior,path,key)
                _review_margin(prior,path,key,settings,allow_model=has_key,deadline=retry_deadline)
                _review_desk(prior, path, key)
                return dict(reviewed_ink(prior, part), image=record['image'], reused=True)
            failed = prior.get('status') == 'FAILED'
            terminal = failed and not prior.get('retryable')
            record['attempt'] = prior.get('attempt', 0) + 1
            try:
                page = grade_picture(path, settings, digest=key, cached_only=terminal or not has_key,
                                     retry_deadline=retry_deadline if failed or refresh else None,
                                     margin_deadline=retry_deadline)
            except (GradeError, OSError, ValueError):
                if refresh:
                    return dict(_pending_frame_read(prior), image=record['image'])
                raise
            if page is None:
                if refresh:
                    return dict(_pending_frame_read(prior), image=record['image'])
                if failed:
                    saved = dict(prior, image=record['image'])
                    if not terminal and retry_deadline is not None and time.time() >= retry_deadline:
                        saved['retry_budget_expired'] = True
                    return saved
                return dict(record, status='MISSING_KEY', attempt=0, error='U2_API_KEY_MISSING')
            if page.get('reused'):
                record['attempt'] -= 1
            record.update(page)
        except RetryableGradeError as error:
            exhausted = record['attempt'] >= limit
            record.update(status='FAILED', error=str(error), retryable=not exhausted, retry_exhausted=exhausted)
        except Exception as error:
            record.update(status='FAILED', error=str(error) if isinstance(error, GradeError) else type(error).__name__,
                          retryable=False)
        return record

    with QuestionThreadPool(max_workers=4, thread_name_prefix='u2') as pool:
        records = list(pool.map(one, pictures))
    from .cloze_context import checked_marks
    records = [checked_marks(record, part) for record, part in zip(records, pictures)]
    records.sort(key=lambda r: r['image'])
    graded = [r for r in records if r['status'] == 'GRADED']
    status = 'PARTIAL' if graded else 'FAILED'
    if len(graded) == len(records):
        status = 'GRADED'
    result.update(images=records, status=status)
    if any(r.get('retry_budget_expired') for r in records):
        result['retry_budget_expired'] = True
    if not has_key and not graded:
        return dict(result, status='MISSING_KEY', note='没有配置 U2-Flash Key，已保留各图已有记录')
    pending = [r['attempt'] for r in records if has_key and r.get('retryable') and not r.get('retry_budget_expired')]
    if pending:
        result['retry_seconds'] = min(1800, 30 * 2 ** min(max(pending), 6))
    result['note'] = headline(result)
    return result


def _own_materials(photo, materials, task, kind):
    """Keep grading evidence for this passage on a photo carrying several exercises of one type."""
    from .common import question_numbers
    from .paper_marks import marked_materials
    photographed = [m for m in materials if m.get('photographed_rows_only')]
    if photographed:
        whole = str(task.get('targets') or '').strip() in ('全部', '全篇')
        wanted = {str(n) for n in question_numbers(str(task.get('targets') or ''))}
        title = (task.get('material') or '').casefold()
        kept = _own_materials(photo, [m for m in materials if not m.get('photographed_rows_only')], task, kind)
        for material in photographed:
            if material.get('type') == kind and material['material'].casefold() in title:
                rows = [i for i in material['items'] if whole or str(i['number']) in wanted]
                if rows:
                    kept = [*kept, dict(material, items=rows)]
        return kept
    siblings = [m for m in materials if m.get('type') == kind]
    if len(siblings) < 2:
        return materials
    name = (task.get('material') or '').casefold()
    name_key = _key(name)
    wanted = {str(n) for n in question_numbers(str(task.get('targets') or ''))}
    counts = {}
    for row in siblings:
        for n in {str(i.get('number') or '') for i in row.get('items') or []}:
            counts[n] = counts.get(n, 0) + 1
    def numbered(row):
        return any(str(i.get('number')) in wanted for i in row.get('items') or [])
    def named(row):
        key = _key(row.get('material') or '')
        return key and (key == name_key or min(len(key), len(name_key)) >= 12 and (name_key in key or key in name_key))
    # A reviewed page can use the newspaper edition as its printed heading
    # while the task names the article topic. Both labels must identify one passage.
    verified = [m for m in marked_materials(photo) if m['type'] == kind and any(
        alias.casefold() in name for alias in m['aliases'])]
    witness = verified[0] if len(verified) == 1 else None
    matches = [m for m in siblings if named(m) or witness and any(
        alias.casefold() in (m.get('material') or '').casefold() for alias in witness['aliases'])]
    if len(matches) == 1:
        home = matches[0]
        # Sometimes the grading model splits an opening from the printed questions
        # (#136). A separately numbered task still needs the one row on that photo.
        missing = wanted - {str(i.get('number')) for i in home.get('items') or []}
        whole = not wanted and str(task.get('targets') or '').strip() in ('全部', '全篇')
        out = [dict(home, verified_wrong=[str(i['number']) for i in witness['items']]) if witness else home]
        for m in siblings:
            if m is home or witness or not (missing or whole):
                continue
            title = m.get('material') or ''
            is_page_label = not title or title == kind or re.search(r'试卷|问卷|第\s*\d+\s*页|^page\s*\d+', title, re.I)
            from .checked_papers import _whole_ink_owner
            items = []
            for item in m.get('items') or []:
                n = str(item.get('number'))
                if counts.get(n) != 1 or not (whole or n in missing):
                    continue
                title = item.get('photographed_title')
                if (title and title.casefold() in name or is_page_label and n in missing or kind == '阅读理解' and item.get('bottom_pair_verified')
                        and _whole_ink_owner(name, photo, m, n)):
                    items.append(item)
            if items:
                out.append(dict(m, items=items))
        return out
    candidates = [m for m in siblings if numbered(m)]
    if wanted and len(candidates) == 1:
        home = candidates[0]
        return [dict(home, items=[i for i in home['items'] if str(i.get('number')) in wanted])]
    if not wanted or not candidates:
        return materials
    # A repeated blank number alone does not identify a passage. Supply only
    # the requested rows that actually have one location across its siblings.
    out = []
    for m in candidates:
        items = [i for i in m.get('items') or [] if str(i.get('number')) in wanted and counts[str(i['number'])] == 1]
        if items:
            out.append(dict(m, items=items))
    return out


def task_grading(question, task, kind=None):
    grading = question.get('grading') or {}
    if not task or not task.get('images') or not question.get('image_catalog'):
        return grading
    kind = kind or task.get('type')
    if kind not in ('阅读理解', '完形填空', '语法填空', '七选五'):
        return grading
    selected = set(task['images'])
    pages = [p for p in question['image_catalog'] if p.get('image_number') in selected]
    catalog = {p['id']: p for p in pages if p.get('id') is not None}
    by_index = {p['image_number']: p for p in pages}
    name = _key(task.get('material') or '')
    def page_for(record):
        mid = record.get('message_id')
        return catalog.get(mid) if mid is not None else by_index.get(record.get('image'))
    # A checked photo can supply a passage opening while all its numbered
    # questions occur on the next page. Its neighbour's marks are unrelated.
    checked_name = name and any(
        r.get('original_review') and page_for(r) and any(_key(m.get('material') or '') == name
        and m.get('type') == kind for m in r.get('materials') or []) for r in grading.get('images') or [])
    records = []
    for r in grading.get('images') or []:
        page = page_for(r)
        if not page:
            continue
        materials = r.get('materials') or []
        if checked_name and r.get('original_review'):
            scoped = [m for m in materials if m.get('type') == kind and _key(m.get('material') or '') == name]
        else:
            scoped = _own_materials(page, materials, task, kind)
        records.append(dict(r, materials=scoped))
    return dict(grading, images=records)


def wrong_numbers(grading, catalog, images=None, exclude_types=(), *, targets=None):
    """Per photo and passage, only the numbers marked wrong: what DeepSeek is told to explain.

    The user's division of work (11-19): U2-Flash finds which items the student
    got wrong and lists their numbers; DeepSeek gets just those numbers, not the
    whole marking record (students' answers, ticks, corrections).
    """
    number_of = {p['id']: p['image_number'] for p in catalog or []}
    lines = []
    for record in grading.get('images', []):
        image = number_of.get(record.get('message_id'), record.get('image'))
        if (images and image not in images) or record.get('status') != 'GRADED':
            continue
        for material in record.get('materials', []):
            if material.get('type') in exclude_types:
                continue
            wrong = material.get('verified_wrong')
            if wrong is None:
                wrong = [str(i['number']) for i in material.get('items', []) if i.get('mark') == '错']
            if targets is not None:
                wrong = [str(n) for n in wrong if str(n) in targets]
            if wrong:
                lines.append(f'图片{image}《{material.get("material") or "未命名材料"}》'
                             f'（{material.get("type") or "题型未知"}）：{"、".join(wrong)}')
    return '\n'.join(lines)


def wrong_items(grading):
    return [(r['image'], m['material'], item) for r in grading.get('images', []) if r.get('status') == 'GRADED'
            for m in r.get('materials', []) for item in m.get('items', []) if item['mark'] == '错']


def headline(grading):
    records = grading.get('images', [])
    graded = [r for r in records if r.get('status') == 'GRADED']
    if not records:
        return grading.get('note') or '没有图片'
    if not graded:
        return f'{len(records)} 张图都没能看图判对错：' + '；'.join(
            f'图{r["image"]} {r.get("error") or r["status"]}' for r in records)[:200]
    wrong = wrong_items(grading)
    marked = sum(1 for r in graded for m in r['materials'] for item in m['items'] if item['mark'] in ('对', '错'))
    text = f'看了 {len(graded)}/{len(records)} 张图，'
    if wrong:
        by_image = {}
        for image, _, item in wrong:
            by_image.setdefault(image, []).append(item['number'])
        text += f'找到 {len(wrong)} 处错题：' + '；'.join(f'图{i} {"、".join(n)}' for i, n in sorted(by_image.items()))
    elif marked:
        text += f'批改过的 {marked} 题都是对的'
    else:
        text += '已读图片中没有确认出批改记号'
    skipped = [r for r in records if r.get('status') != 'GRADED']
    if skipped:
        text += '；' + '、'.join(f'图{r["image"]}' for r in skipped) + ' 没看成（' + (skipped[0].get('error') or skipped[0]['status']) + '）'
    return text


def _letters(text):
    return re.sub(r'[^a-z]', '', (text or '').casefold())


def _found(words, page):
    """Do these printed words occur in the page's OCR text (allowing OCR slips)?"""
    from difflib import SequenceMatcher
    key = _letters(words)
    if len(key) < 8:
        return False
    match = SequenceMatcher(None, key, page, autojunk=False).find_longest_match(0, len(key), 0, len(page))
    return match.size >= 0.7 * len(key)


def _anchored(number, before, after, raw):
    """Is the blank where the printed number is? Its 'before' words must end right
    in front of the number in the OCR, or its 'after' words follow shortly after.

    A word the student circled ("allows") was once taken for the blank itself;
    the words around it exist on the page, but not next to the number.
    """
    tail, head = _letters(before)[-8:], _letters(after)[:8]
    matches = [m for m in re.finditer(rf'(?<!\d){re.escape(number)}(?!\d)', raw or '')
               if not re.match(r'[\s.．,_]{0,4}\d{2}', raw[m.end():m.end() + 7])]   # "63. 62. 00": OCR noise
    if not matches:
        return None          # the OCR lost the number (circled, written over): cannot judge
    for match in matches:
        ahead = _letters(raw[max(0, match.start() - 80):match.start()])[-18:]
        behind = _letters(raw[match.end():match.end() + 120])[:45]
        if (len(tail) >= 5 and tail in ahead) or (len(head) >= 5 and head in behind):
            return True
    return False


def blank_map(grading, catalog, cleaned=None, images=None, types=None):
    """Where each blank sits: printed words before/after it and its hint, per photo and passage.

    With handwriting mixed into the OCR, answers had slid onto the neighbouring
    blank and a hint covered by the student's writing was lost. The words are
    checked against the photo's OCR (original or erased); unchecked ones are flagged.
    """
    number_of = {p['id']: p['image_number'] for p in catalog or []}
    texts = {p['image_number']: [p.get('text') or ''] for p in catalog or []}
    for c in cleaned or []:
        texts.setdefault(c['image'], []).append(c.get('text') or '')
    lines = []
    for record in grading.get('images', []):
        image = number_of.get(record.get('message_id'), record.get('image'))
        if (images and image not in images) or record.get('status') != 'GRADED':
            continue
        raws = texts.get(image, [])
        page = _letters(' '.join(raws))
        for material in record.get('materials', []):
            if types and material.get('type') and material['type'] not in types:
                continue    # e.g. a reading passage on the same photo: its questions have no blanks
            entries = []
            for i in material.get('items', []):
                if i.get('options') and i['mark'] == '错':
                    entries.append(f'{i["number"]} 本行选项：{i["options"]}')
                    if i.get('located') and i.get('before') and i.get('after'):
                        entries.append(f'{i["number"]} 原图印刷空号：…{i["before"]} ____ {i["after"]}…')
                        continue
                if not (i.get('before') or i.get('after') or i.get('hint')):
                    continue
                found = any(_found(part, page) for part in (i.get('before'), i.get('after')) if part)
                verdicts = [_anchored(i['number'], i.get('before', ''), i.get('after', ''), raw) for raw in raws]
                placed = any(v is True for v in verdicts) or all(v is None for v in verdicts)
                if not placed:
                    continue      # in the wrong place: misleading even with a warning, so left out
                flag = '' if found else '（这几个词没在识别文字里找到，仅供参考）'
                if material.get('type') == '阅读理解':
                    # No blank in a reading question: the printed words around its number.
                    entries.append(f'{i["number"]}：…{i.get("before", "")} … {i.get("after", "")}…' + flag)
                    continue
                entries.append(f'{i["number"]}：…{i.get("before", "")} ____' + (f' ({i["hint"]})' if i.get('hint') else '')
                               + f' {i.get("after", "")}…' + flag)
            if entries:
                lines.append(f'图片{image}《{material.get("material") or "未命名材料"}》\n' + '\n'.join(entries))
    return '\n'.join(lines)


def describe(grading, catalog, images=None):
    """Plain lines for the models: per photo and passage, the wrong ones in full, the rest by mark."""
    number_of = {p['id']: p['image_number'] for p in catalog or []}
    lines = []
    for record in grading.get('images', []):
        image = number_of.get(record.get('message_id'), record.get('image'))
        if images and image not in images:
            continue
        if record.get('status') != 'GRADED':
            lines.append(f'图片{image}：没能看图判对错（{record.get("error") or record.get("status")}）')
            continue
        if not record.get('materials'):
            lines.append(f'图片{image}：没有读到题目')
        for material in record.get('materials', []):
            marks = {}
            for item in material['items']:
                marks.setdefault(item['mark'], []).append(item)
            parts = []
            if marks.get('错'):
                parts.append('错：' + '；'.join(
                    f'{i["number"]} 学生写“{i["student"] or "空"}”' + (f'，红笔订正为“{i["correction"]}”' if i['correction'] else '')
                    for i in marks['错']))
            for mark in ('对', '未批改', '未作答', '看不清'):
                if marks.get(mark):
                    parts.append(f'{mark}：' + '、'.join(
                        i['number'] + (f'（{i["student"]}）' if i['student'] and mark in ('对', '未批改') else '')
                        for i in marks[mark]))
            lines.append(f'图片{image}《{material["material"] or "未命名材料"}》' + ('；'.join(parts) or '没有读到题号'))
        if record.get('note'):
            lines.append(f'  （图片{image}备注：{record["note"]}）')
    return '\n'.join(lines)
