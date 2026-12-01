"""Read the WeCom window from pixels: layout, title, sidebar, messages, composer.

Layout is re-detected on every frame (no calibrated coordinates), so window
moves, resizes and monitor changes are handled automatically.
"""
from dataclasses import dataclass, field
import hashlib
import logging
import re
import threading
import time
import unicodedata

import numpy as np

log = logging.getLogger('autopilot')

_ocr_lock = threading.Lock()
_engine = None
# OCR results by the exact pixels read. The engine is deterministic, and most
# reads repeat unchanged pixels: the title on every capture (1.7 s each), an
# empty input box while waiting for it, an unchanged chat between a send's
# readback and the next paragraph. 11-19: about 10 s of each 30 s paragraph
# send went to reading the same title again.
_ocr_cache = {}
_OCR_CACHE_SIZE = 256


def ocr(image, upright=False, *, tight_lines=False):
    """[(box[x0,y0,x1,y1], text, score)] for a PIL image.

    upright: skip the orientation step, which turns a lone "9" round into "6".
    """
    global _engine
    with _ocr_lock:
        if _engine is None:
            logging.getLogger('RapidOCR').setLevel(logging.ERROR)
            from rapidocr import RapidOCR
            _engine = RapidOCR(params={'EngineConfig.onnxruntime.intra_op_num_threads': 4,
                                       'EngineConfig.onnxruntime.inter_op_num_threads': 1,
                                       'Global.log_level': 'error'})
        pixels = np.asarray(image.convert('RGB'))
        key = (pixels.shape, hashlib.blake2b(pixels.tobytes(), digest_size=16).digest(), upright, tight_lines)
        hit = _ocr_cache.pop(key, None)
        if hit is not None:
            _ocr_cache[key] = hit                    # most recently used last
            return [(list(box), text, score) for box, text, score in hit]
        width = pixels.shape[1]
        pixels = _pad_narrow(pixels)
        options = {'use_cls': False} if upright else {}
        restore = {}
        if tight_lines:
            # RapidOCR retains its per-call detector settings. Restore them under the same
            # lock so a photographed exam cannot change recognition of a chat window.
            restore = dict(box_thresh=_engine.cfg.Det.box_thresh, unclip_ratio=_engine.cfg.Det.unclip_ratio,
                           use_cls=_engine.use_cls)
            options.update(box_thresh=0.25, unclip_ratio=0.45)
        try:
            output = _engine(pixels, **options)
        except Exception as error:
            # A transient failure: retry once here instead of failing the whole window task.
            logging.getLogger('autopilot').warning('OCR failed once (%s), retrying', type(error).__name__)
            time.sleep(1)
            output = _engine(pixels, **options)
        finally:
            if restore:
                _engine.update_params(**restore)
    rows = []
    if output.boxes is not None:
        for box, text, score in zip(output.boxes, output.txts, output.scores):
            xs = [min(p[0], width - 1) for p in box]
            ys = [p[1] for p in box]
            rows.append(([int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys))], str(text), float(score)))
    with _ocr_lock:
        _ocr_cache[key] = tuple((tuple(box), text, score) for box, text, score in rows)
        while len(_ocr_cache) > _OCR_CACHE_SIZE:
            _ocr_cache.pop(next(iter(_ocr_cache)))
    return rows


NARROW_RATIO = 8      # RapidOCR's own width_height_ratio, applied to the other side


def _pad_narrow(pixels):
    """A tall, narrow image widened on the right with its own edge colour.

    RapidOCR scales the detector input until the short side is 736 px, and pads
    only images that are too wide (width > 8 x height), never too tall. 11-21
    18:38: the WeCom window changed shape, the sidebar crop collapsed to a strip
    a few pixels wide, and that strip became a detector input of roughly
    736 x 200,000 px: the worker reached 32 GB, every OCR failed with "bad
    allocation" for 7 minutes, and the whole PC was short of memory. Padded to
    at most 8 x taller than wide, the input stays under 736 x 5,900 px; the
    padding is plain background, so no text is found in it.
    """
    height, width = pixels.shape[:2]
    if height <= NARROW_RATIO * width:
        return pixels
    edge = np.median(pixels[:, -1, :], axis=0).astype(np.uint8)
    pad = np.empty((height, -(-height // NARROW_RATIO) - width, 3), dtype=np.uint8)
    pad[:] = edge
    return np.ascontiguousarray(np.concatenate([pixels, pad], axis=1))


def norm_name(text):
    """Comparable group/person name: letters, digits and CJK only."""
    text = unicodedata.normalize('NFKC', text or '').lower()
    return ''.join(ch for ch in text if ch.isalnum() and (ch.isascii() or '一' <= ch <= '鿿'))


def similar(a, b):
    from difflib import SequenceMatcher
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def text_key(text):
    text = unicodedata.normalize('NFKC', text or '').lower()
    return ''.join(ch for ch in text if ch.isalnum())


def shared_run(a, b):
    """Length of the longest common substring of two text keys."""
    from difflib import SequenceMatcher
    if not a or not b:
        return 0
    return SequenceMatcher(None, a, b, autojunk=False).find_longest_match(0, len(a), 0, len(b)).size


def dhash(image, size=8):
    gray = np.asarray(image.convert('L').resize((size + 1, size)), dtype=np.int16)
    bits = (gray[:, 1:] > gray[:, :-1]).flatten()
    return ''.join('1' if b else '0' for b in bits)


def hamming(a, b):
    return sum(x != y for x, y in zip(a, b)) + abs(len(a) - len(b))


@dataclass
class Layout:
    chat: tuple          # x0, y0, x1, y1 of the message area
    header: tuple        # title strip above the chat area
    sidebar: tuple       # conversation list
    composer: tuple      # white input panel
    background: tuple


@dataclass
class EmptyChat:
    sidebar: tuple
    search: tuple


def empty_chat(image):
    """Identify the signed-in message list with only the pale WeCom mark in the conversation pane."""
    pixels = np.asarray(image.convert('RGB'), dtype=np.int16)
    h, w = pixels.shape[:2]
    bg = pixels[h // 4, w * 4 // 5]
    if min(bg) < 210:
        return None
    difference = np.abs(pixels - bg).max(axis=2)
    bands = np.vstack((difference[h // 10:h // 3], difference[2 * h // 3:9 * h // 10]))
    dividers = np.flatnonzero((bands[:, :w * 9 // 10] > 2).mean(axis=0) > 0.02)
    if not len(dividers):
        return None
    x = int(dividers[-1]) + 1
    if not w * 0.12 < x < w * 0.55:
        return None
    y0 = h // 12
    pane = difference[y0:h - y0, x + 3:w - 4]
    ys, xs = np.nonzero(pane > 8)
    if not len(xs) or pane.max() > 80:
        return None
    # Exclude a dialog, text, toolbar or QR code. The empty mark is centered,
    # low contrast, and occupies only a small part of an otherwise uniform pane.
    ph, pw = pane.shape
    if not (0.30 * pw < xs.min() < 0.49 * pw < xs.max() < 0.70 * pw
            and 0.30 * ph < ys.min() < 0.50 * ph < ys.max() < 0.70 * ph
            and 0.001 < len(xs) / pane.size < 0.04):
        return None
    labels = _frame_ocr(image, (0, 0, x, min(h // 2, 420)))
    messages = any(text.strip() == '消息' and score >= 0.7 and box[0] < x * 0.2
                   for box, text, score in labels)
    search = [box for box, text, score in labels if '搜索' in text and score >= 0.7
              and box[1] < min(75, h * 0.12) and box[0] > x * 0.2]
    if messages and len(search) == 1:
        a, b, c, d = search[0]
        return EmptyChat((0, 0, x, h), ((a + c) // 2, (b + d) // 2))
    return None


def _largest_white_bottom(pixels):
    import cv2
    h, w = pixels.shape[:2]
    white = (pixels.min(axis=2) >= 252).astype('uint8')
    white[: h // 2] = 0
    count, _, stats, _ = cv2.connectedComponentsWithStats(white, 4)
    best = None
    for x, y, bw, bh, area in stats[1:]:
        # A narrow window has a narrow input box (it spans the chat column only).
        if bw >= min(300, w * 0.22) and bh >= 60 and area >= bw * bh * 0.6:
            # The input box spans the chat column and sits at the bottom. A tall
            # white-background screenshot thumbnail just above it can have more
            # white area, so rank by reaching the bottom, then width, then area.
            rank = (y + bh >= h * 0.85, bw, area)
            if best is None or rank > best[5]:
                best = (x, y, bw, bh, area, rank)
    return best[:5] if best else None


def detect_layout(image):
    pixels = np.asarray(image.convert('RGB'))
    h, w = pixels.shape[:2]
    found = _largest_white_bottom(pixels)
    if not found:
        raise ValueError('COMPOSER_NOT_FOUND')
    x, y, bw, bh, _ = found
    composer = (int(x), int(y), int(x + bw), int(y + bh))
    center = (composer[0] + composer[2]) // 2
    column = pixels[:, center].astype(int)
    # The title bar never holds bubbles: its colour finds the header rule.
    header_colour = _mode(pixels[4:30, composer[0]:composer[2]])
    rule = _header_rule(pixels, composer, header_colour)
    if rule is None:
        top = 60
        for yy in range(40, min(max(220, int(h * 0.35)), composer[1])):
            if np.abs(column[yy] - np.array(header_colour)).max() > 8 and \
                    np.abs(pixels[yy, composer[0]:composer[2]].astype(int) - column[yy]).max(axis=1).mean() < 6:
                top = yy + 1
        rule = top
    chat = (composer[0] - 18, rule + 1, composer[2] + 18, composer[1] - 3)
    chat = (max(0, chat[0]), chat[1], min(w, chat[2]), chat[3])
    # Chat background: a wide grey bubble just above the input box once
    # passed for the background and merged the whole view into one block.
    # Take the candidate that actually separates messages (most blank rows).
    area = pixels[chat[1]:chat[3], chat[0] + 14:chat[2] - 14].astype(np.int16)
    candidates = {header_colour, _mode(area),
                  _mode(pixels[max(0, composer[1] - 120):composer[1] - 10, composer[0]:composer[2]])}
    background = max(candidates, key=lambda c: int((np.abs(area - np.array(c, dtype=np.int16)).max(axis=2) <= 10)
                                                    .all(axis=1).sum()))
    header = (chat[0], 0, chat[2], rule)
    sidebar = (0, 0, max(1, chat[0] - 2), h)
    return Layout(chat, header, sidebar, composer, background)


def _header_rule(pixels, composer, header_colour):
    """First chat row under the title bar, or None.

    The title bar ends at the first uniform row that is not header-coloured
    directly below a header-coloured row. A thin run is the separator line; a
    thick run is accepted only when the chat background differs from the header
    (then a bubble cannot sit directly under header colour). The previous rule
    took the last uniform non-header row within 220 px: a wide own bubble near
    the top passed, the chat area started inside the messages, and what was
    above was treated as title (seen at other window heights and scales).
    """
    h = pixels.shape[0]
    x0, x1 = composer[0], composer[2]
    mid = (x1 - x0) // 2
    limit = min(composer[1] - 1, max(220, int(h * 0.35)))
    header = np.array(header_colour)
    chat_colour = np.array(_mode(pixels[limit:composer[1], x0:x1])) if composer[1] - limit > 10 else header
    thin = max(3, h // 300)

    def uniform(y):
        row = pixels[y, x0:x1].astype(int)
        return np.abs(row - row[mid]).max(axis=1).mean() < 6

    def colour(y):
        return pixels[y, x0 + mid].astype(int)

    for y in range(41, limit):
        if not (uniform(y) and np.abs(colour(y) - header).max() > 8):
            continue
        if not (uniform(y - 1) and np.abs(colour(y - 1) - header).max() <= 8):
            continue
        run = 1
        while y + run < limit and uniform(y + run) and np.abs(colour(y + run) - colour(y)).max() <= 8:
            run += 1
        if run <= thin or np.abs(chat_colour - header).max() > 8:
            return y + 1 if run <= thin else y
    return None


def _mode(region):
    colours, counts = np.unique(region.reshape(-1, 3), axis=0, return_counts=True)
    return tuple(int(v) for v in colours[counts.argmax()])


def _frame_ocr(image, box, crop=None):
    """Share raw rows only within one immutable capture and one rectangle."""
    cache = getattr(image, '_autopilot_ocr', None)
    if cache is None:
        cache = image._autopilot_ocr = {}
    if box not in cache:
        cache[box] = ocr(image.crop(box) if crop is None else crop)
    return cache[box]


def read_title(image, layout):
    """The conversation title (largest text in the header strip)."""
    x0, y0, x1, y1 = layout.header
    width = x1 - x0
    box = (x0, y0, x0 + int(width * 0.8), y1)
    rows = [r for r in _frame_ocr(image, box) if r[2] > 0.3 and r[0][0] < width * 0.4]
    if not rows:
        return ''
    tallest = max(r[0][3] - r[0][1] for r in rows)
    titles = [r for r in rows if r[0][3] - r[0][1] >= tallest * 0.8]
    titles.sort(key=lambda r: r[0][1])
    # Emoji in a title split it into several boxes on one line: join them left to right.
    middle = (titles[0][0][1] + titles[0][0][3]) / 2
    line = [r for r in rows if abs((r[0][1] + r[0][3]) / 2 - middle) <= tallest * 0.5]
    line.sort(key=lambda r: r[0][0])
    # The 外部 / 内部 tag after the name is not part of it: as a box of its own, or
    # read together with the name ("测试外部").
    parts = [r[1] for i, r in enumerate(line) if not (i and TAG_ONLY.fullmatch(r[1]))]
    return strip_tag(''.join(parts))


def sidebar_entries(image, layout):
    """Conversation-name rows in the sidebar: [(text, center_point)]."""
    x0, y0, x1, y1 = layout.sidebar
    # Skip the narrow icon rail on the far left.
    left = max(0, int(x1 * 0.2))
    crop = image.crop((left, 70, x1, y1))
    entries = []
    for box, text, score in ocr(crop):
        if score < 0.4 or len(norm_name(text)) < 2:
            continue
        entries.append((text, (left + (box[0] + box[2]) // 2, 70 + (box[1] + box[3]) // 2), (left + box[0], 70 + box[1])))
    return entries


def unread_badges(image, layout):
    """Red unread badges in the conversation list: [(x, y)] centres, content pixels.

    A badge is a solid red disc or pill with a white count, sitting on the
    avatar's top-right corner. A false hit only makes a group be read early;
    a miss is covered by the periodic read.
    """
    return [(cx, cy) for cx, cy, _ in _badges(image, layout)]


def _badges(image, layout):
    """Unread badges as (cx, cy, (x0, y0, x1, y1)) in content pixels."""
    import cv2
    x1 = layout.sidebar[2]
    left = max(80, int(x1 * 0.22))           # skip the navigation rail (its own badges)
    region = np.asarray(image.crop((left, 70, x1, image.height)).convert('RGB')).astype(np.int16)
    r, g, b = region[:, :, 0], region[:, :, 1], region[:, :, 2]
    red = ((r > 200) & (g < 125) & (b < 125) & (r - g > 90)).astype('uint8')
    white = (r > 225) & (g > 225) & (b > 225)
    count, _, stats, _ = cv2.connectedComponentsWithStats(red, 8)
    found = []
    for x, y, w, h, area in stats[1:]:
        if not (10 <= h <= 28 and 10 <= w <= 44 and w >= h * 0.8):
            continue
        box_white = white[y:y + h, x:x + w].sum()
        # Solid red with a white digit inside; a red patch in a photo rarely is both.
        if area + box_white < w * h * 0.6 or (h >= 14 and box_white < 4):
            continue
        found.append((left + x + w // 2, 70 + y + h // 2, (left + x, 70 + y, left + x + w, 70 + y + h)))
    return found


def badge_number(image, box):
    """The count in a red unread badge: 7, 12, 99 for "99+" (a lower bound); None for a plain dot.

    The white digits are redrawn black on white, padded and enlarged: OCR
    finds nothing in an 18-pixel red disc as it is.
    """
    import cv2
    x0, y0, x1, y1 = box
    px = np.asarray(image.crop((x0, y0, x1, y1)).convert('RGB')).astype(np.float32)
    whiteness = np.clip((px.min(axis=2) - 110) / 130, 0, 1)
    # Only white inside the badge: the page shows through the rounded corners.
    count, labels, stats, _ = cv2.connectedComponentsWithStats((whiteness > 0.15).astype('uint8'), 8)
    h, w = whiteness.shape
    for i, (sx, sy, sw, sh, _) in enumerate(stats[1:], 1):
        if sx == 0 or sy == 0 or sx + sw >= w or sy + sh >= h:
            whiteness[labels == i] = 0
    if whiteness.sum() < 3:
        return None                      # a dot: muted chats show the count in the preview
    from PIL import Image as _Image
    glyph = _Image.fromarray((255 - whiteness * 255).astype('uint8'))
    side = max(glyph.width, glyph.height) + 16
    canvas = _Image.new('L', (side + glyph.width, side), 255)
    canvas.paste(glyph, (side // 2, (side - glyph.height) // 2))
    canvas = canvas.resize((canvas.width * 5, canvas.height * 5), _Image.BICUBIC).convert('RGB')
    text = ''.join(t for _, t, score in ocr(canvas, upright=True) if score > 0.5)
    text = text.replace('O', '0').replace('o', '0').replace('l', '1').replace('I', '1')
    if '+' in text:
        return 99       # "99+" (OCR turned it round once and read "+66")
    digits = re.search(r'\d{1,3}', text)
    if digits:
        return int(digits.group())
    # OCR finds nothing in a lone "1", the commonest count: one thin upright stroke.
    mask = (whiteness > 0.5).astype('uint8')
    count, _, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    strokes = [s for s in stats[1:] if s[4] >= 3]
    if len(strokes) == 1 and strokes[0][3] >= 6 and strokes[0][2] <= strokes[0][3] * 0.5:
        return 1
    return None


PREVIEW_COUNT = re.compile(r'[\[［【](\d{1,4})\s*条[\]］】]')


def badge_counts(image, layout, groups):
    """{group: unread count or None} for the configured groups whose sidebar row has a badge.

    The count is WeCom's own: the number in the badge, or for a muted chat
    (a plain dot) the "[3条]" at the start of the preview line. A truncated
    name that fits several groups wakes them all but gives none a count.
    """
    badges = _badges(image, layout)
    if not badges:
        return {}
    entries = sidebar_entries(image, layout)
    found = {}
    for bx, by, box in badges:
        row = [e for e in entries if by - 8 <= e[2][1] <= by + 30 and e[2][0] > bx - 10]
        row.sort(key=lambda e: (e[2][1] // 10, e[2][0]))
        if not row:
            continue
        line = row[0][2][1]
        # The name line also holds a 外部/内部 tag and a time; keep only the name.
        text = strip_tag(''.join(e[0] for e in row if abs(e[2][1] - line) <= 6 and not ROW_LABEL.fullmatch(e[0])))
        key = norm_name(text.replace('...', '').replace('…', ''))
        if len(key) < 2:
            continue
        # Truncated sidebar names may fit several groups; waking an extra one is cheap.
        hits = [g for g in groups if norm_name(g).startswith(key) or key.startswith(norm_name(g))
                or name_matches(key, g, prefix=True)]
        count = None
        if len(hits) == 1:
            count = badge_number(image, box)
            if count is None:
                below = [e for e in entries if line + 8 <= e[2][1] <= line + 45 and e[2][0] > bx - 10]
                preview = PREVIEW_COUNT.search(''.join(e[0] for e in sorted(below, key=lambda e: e[2][0])))
                count = int(preview.group(1)) if preview else None
        for g in hits:
            found.setdefault(g, count)
    return found


ROW_LABEL = re.compile(r'\s*(外部|内部|\d{1,2}[:：]\d{2}|昨天|前天|星期.|\d{1,2}/\d{1,2}|刚刚|\d+分钟前)\s*')


def _with_strays(read, target, extra, whole):
    """`read` is `target` (or, unless `whole`, its prefix) with up to `extra` stray characters inserted.

    An emoji in a group name is sometimes dropped by OCR and sometimes read as a
    letter or digit ("27S💡English【答疑2群】" read "27S5English【..." on 11-19 14:37,
    after which the group could not be found for a quarter of an hour).
    Substitutions are not allowed, so "答疑1群" never matches "答疑2群".
    """
    i = j = strays = 0
    while i < len(read):
        if j < len(target) and read[i] == target[j]:
            j += 1
        else:
            strays += 1
            if strays > extra:
                return False
        i += 1
    matched = len(read) - strays
    return matched >= 4 and (j == len(target) if whole else True)


def name_matches(read, target, *, prefix=False, extra=2):
    """Sidebar (prefix=True, possibly cut) or title reading of a configured name, tolerant of emoji strays."""
    read, target = norm_name(read), norm_name(target)
    if not read or not target:
        return False
    if (target.startswith(read) if prefix else read == target):
        return True
    return _with_strays(read, target, extra, whole=not prefix)


# OCR sometimes reads the tag together with the name: "测试外部" (11-19 19:56, the
# test group could then not be found and a paragraph could not be sent). The title
# bar carries the same tag (11-20 19:40: 测试 not found for 20 minutes). WeCom tags
# a chat 外部 / 内部 / 全员 / 部门; OCR also gives 外都 / 夕部 / 內部 for them.
TAG_WORDS = r'(?:外部|外都|夕部|内部|內部|全员|部门)'
TAG_SUFFIX = re.compile(r'(?<=\S)[\s|｜丨]*' + TAG_WORDS + r'\s*$')
TAG_ONLY = re.compile(r'\s*[|｜丨]?\s*' + TAG_WORDS + r'\s*')


def strip_tag(text):
    stripped = TAG_SUFFIX.sub('', text or '')
    return stripped if len(norm_name(stripped)) >= 2 else text


def name_entries(image, layout):
    """Sidebar entries without the 外部/内部 tag and the time that share a name's line."""
    return [(strip_tag(e[0]),) + tuple(e[1:]) for e in sidebar_entries(image, layout) if not ROW_LABEL.fullmatch(e[0])]


def badge_groups(image, layout, groups):
    """Configured groups whose sidebar row carries an unread badge."""
    return set(badge_counts(image, layout, groups))


def search_box_point(image, layout):
    x0, y0, x1, y1 = layout.sidebar
    crop = image.crop((0, 0, x1, 120))
    for box, text, score in ocr(crop):
        if '搜索' in text:
            return ((box[0] + box[2]) // 2, (box[1] + box[3]) // 2)
    return (int(x1 * 0.55), 46)


@dataclass
class Message:
    side: str            # 'left' (others), 'right' (this account), 'center' (system/time)
    sender: str
    kind: str            # 'text' | 'image' | 'name' | 'other'
    text: str = ''
    box: tuple = ()
    thumb: object = None
    fingerprint: str = ''
    cut: bool = False    # touches the top or bottom edge: may be incomplete
    sender_cut: bool = False  # sender read from a partly hidden name row
    extra: dict = field(default_factory=dict)


NAME_SUFFIX = re.compile(r'\s*[@＠].*$')
# Client chrome that is not message content: the floating jump button, unread
# counters, and voice bubbles (wave glyph + duration). Voice transcripts keep
# their text but lose the "转换完成" tag.
NOISE = re.compile('回到最新位置|\\d+\\s*条新消息|^\\s*[)）>]+\\s*$|^\\s*[)）]*\\s*\\d{1,3}\\s*["”″\'’]\\s*$')
# The "︿ N条新消息" pill WeCom puts at the top right of a chat opened with its
# first unread message above the screen. The arrow reads as any glyph ('へ6条新消息').
UNREAD_PILL = re.compile(r'^.{0,2}?(\d{1,4})\s*条新消息$')


def _top_pill(box, width, height):
    """Is this OCR box where the unread-above pill sits (top right of the chat area)?"""
    return box[1] < height * 0.15 and box[0] > width * 0.5


def _unread_pill_mask(rows, pixels, contrast):
    """The detached white unread button and its shadow, only when its shape and label agree."""
    import cv2
    h, w = contrast.shape
    for box, text, score in rows:
        if score < 0.4 or not UNREAD_PILL.fullmatch(text.strip()) or not _top_pill(box, w, h):
            continue
        x0, y0, x1, y1 = box
        pad = max(12, y1 - y0) * 2
        left, right = max(0, x0 - pad), min(w, x1 + pad)
        top, bottom = max(0, y0 - pad), min(h, y1 + pad)
        region = pixels[top:bottom, left:right]
        _, labels, stats, _ = cv2.connectedComponentsWithStats((contrast[top:bottom, left:right] > 3).astype('uint8'))
        for i, (x, y, bw, bh, area) in enumerate(stats[1:], 1):
            if not (0 < x and x + bw < right - left and 0 < y and y + bh < bottom - top
                    and x + left <= x0 + 2 and x + bw + left >= x1 - 2
                    and y + top <= y0 + 2 and y + bh + top >= y1 - 2
                    and bh <= (y1 - y0) * 3.2 and bw <= x1 - x0 + pad * 2 and area > bw * bh * 0.65):
                continue
            mask = labels == i
            colour = region[mask]
            if (colour.min(axis=1) >= 250).mean() > 0.35 and ((colour[:, 2] - colour[:, 0]) > 70).sum() >= 12:
                return (slice(top, bottom), slice(left, right)), mask
    return None


def unread_above(image, layout):
    """WeCom's own count of unread messages, from the pill over an opened chat; None without it.

    It is the sidebar badge's count, which opening the chat clears. 11-23 #124:
    the badge was not caught, the pill said 6 over a screen holding the end of
    a student's batch, and the photo cut at the top and the one above it were
    left out. Saved frames:
    '7条新消息', '8条新消息', 'へ6条新消息', all at y 26-52 of an 827 px chat area.
    Shares the frame's OCR with parse_chat (no second pass).
    """
    x0, y0, x1, y1 = layout.chat
    for box, text, _score in _frame_ocr(image, layout.chat):
        hit = UNREAD_PILL.match(text.strip())
        if hit and _top_pill(box, x1 - x0, y1 - y0):
            return int(hit.group(1))
    return None


def _bands(mask, gap=3):
    rows = np.flatnonzero(mask.any(axis=1))
    bands = []
    for y in rows:
        if bands and y - bands[-1][1] <= gap:
            bands[-1][1] = y
        else:
            bands.append([y, y])
    return bands


def _paper_tiles(image, pixels, contrast, matches_photo):
    """Find the visible rectangular edges of pale document thumbnails before line segmentation."""
    import cv2
    edges = (contrast > 1).astype('uint8')
    edges[:, :14] = 0
    edges[:, -14:] = 0
    contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    tiles = set()
    other_rectangles = set()
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if x >= pixels.shape[1] * 0.3 or w < 60 or h < 60:
            continue
        if cv2.contourArea(contour) < (w - 1) * (h - 1) * 0.95:
            continue
        tile = pixels[y:y + h, x:x + w]
        if (tile.max(axis=2) < 160).sum() < 30:
            continue
        if (tile.min(axis=2) >= 240).mean() < 0.5:
            if matches_photo:
                other_rectangles.add((x, y, x + w - 1, y + h - 1))
            continue
        # Native multiline text bubbles also have pale fills. A square page
        # outline is distinct; for rounded previews require a matching photo.
        rect = cv2.approxPolyDP(contour, 1.0, True).reshape(-1, 2)
        corners = ((x, y), (x + w - 1, y), (x, y + h - 1), (x + w - 1, y + h - 1))
        square = len(rect) == 4 and all(np.abs(rect - corner).max(axis=1).min() <= 1 for corner in corners)
        if square or (matches_photo and matches_photo(image.crop((x, y, x + w, y + h)))):
            tiles.add((x, y, x + w - 1, y + h - 1))
    return tiles, other_rectangles


def layout_unit(layout):
    """Display scale relative to where the pixel margins were tuned (title bar ending near y=100 at 125 %).

    Geometric, so the same window always gives the same value; never below 1.
    The message parser's own thresholds do not need it: scaled captures up to
    the equivalent of 250 % parse identically. Content-based estimates (OCR
    line height) varied from frame to frame and are not used.
    """
    return max(1.0, min(3.0, layout.chat[1] / 100))


def parse_chat(image, layout, *, matches_photo=None, previous_cursor=False, viewport_signals=None):
    """Messages visible in the chat area, oldest first."""
    x0, y0, x1, y1 = layout.chat
    crop = image.crop((x0, y0, x1, y1))
    pixels = np.asarray(crop.convert('RGB')).astype(np.int16)
    h, w = pixels.shape[:2]
    background = np.array(layout.background, dtype=np.int16)
    contrast = np.abs(pixels - background).max(axis=2)
    ink = contrast > 10
    paper, other_rectangles = _paper_tiles(crop, pixels, contrast, matches_photo)
    # Borders, shadows and the scrollbar sit in the outer 14 px; bubbles start ~16 px in.
    ink[:, :14] = False
    ink[:, w - 14:] = False
    # One immutable PrintWindow capture can serve bottom checks, reading and
    # delivery receipts. Reclassify photos with each caller's options, but do
    # not run the same chat rectangle through OCR twice.
    raw_rows = _frame_ocr(image, layout.chat, crop)
    if viewport_signals is not None:
        # The jump-to-latest button is at the bottom. The unread pill at the top
        # says nothing about the bottom (11-21 测试 '8条新消息' left it unconfirmed).
        viewport_signals['jump'] = any(re.fullmatch(r'回到最新位置|\d+\s*条新消息', r[1].strip())
                                       and not _top_pill(r[0], w, h) for r in raw_rows)
    rows = [r for r in raw_rows if not NOISE.search(r[1])]
    rows = [(box, text.replace('转换完成', '').strip(), score) for box, text, score in rows]
    rows = [r for r in rows if r[1]]
    pill = _unread_pill_mask(raw_rows, pixels, contrast)
    previous = None
    if previous_cursor == 1 and (paper or pill):
        previous = _read_bands(crop, layout, pixels, ink, rows, ())
    for left, top, right, bottom in paper:
        ink[top:bottom + 1, left:right + 1] = True
    if pill:
        if previous_cursor == 2:
            previous = _read_bands(crop, layout, pixels, ink, rows, paper)
        # Otherwise its ink connects a sender's name to a photo on the opposite
        # side of the screen. The single huge band used to become a staff text.
        area, mask = pill
        ink[area][mask] = False
    result = _read_bands(crop, layout, pixels, ink, rows, paper)
    # Dark phone bars around a photographed page can leave several OCR text
    # bands inside one image (#269). Verify the full outline against WeCom's
    # cache, before accepting those bands as the student's own message.
    recovered = set()
    for l, t, r, b in other_rectangles:
        if any(m.side == 'left' and m.kind == 'text' and 'file' not in m.extra
               and t + y0 <= (m.box[1] + m.box[3]) / 2 <= b + y0
               and l + x0 <= (m.box[0] + m.box[2]) / 2 <= r + x0 for m in result):
            if matches_photo(crop.crop((l, t, r + 1, b + 1))):
                recovered.add((l, t, r, b))
    if recovered:
        if previous_cursor and previous is None:
            previous = result
        for l, t, r, b in recovered:
            ink[t:b + 1, l:r + 1] = True
        if pill:
            ink[area][mask] = False
        result = _read_bands(crop, layout, pixels, ink, rows, paper | recovered)
    if previous is not None:
        # The old parser could split one page into text lines and even read a
        # line as the sender of the next bubble. Preserve its actual observations
        # for cursor lookup only, reusing the same OCR output and coordinates.
        for m in result:
            m.extra['previous_observations'] = [
                old for old in previous if not old.cut and m.box[1] <= (old.box[1] + old.box[3]) / 2 <= m.box[3]]
    return result


def _read_bands(crop, layout, pixels, ink, rows, paper):
    x0, y0, _, _ = layout.chat
    h, w = pixels.shape[:2]
    background = np.array(layout.background, dtype=np.int16)
    messages = []
    bands = _bands(ink)
    skip_until = -1
    for index, (top, bottom) in enumerate(bands):
        if bottom - top < 6 or index <= skip_until:
            continue
        record = _record_card(pixels, background, bands, index, rows, w)
        if record:
            # A forwarded chat record: one message, not a title plus preview lines
            # (on the left those short lines were taken for sender-name rows).
            last, left, right, text = record
            skip_until = last
            side = 'left' if left < w * 0.3 else 'right'
            messages.append(Message(side=side, sender='', kind='record', text=text,
                                    box=(left + x0, top + y0, right + x0, bands[last][1] + y0),
                                    cut=top <= 2 or bands[last][1] >= h - 3))
            continue
        cols = np.flatnonzero(ink[top:bottom + 1].any(axis=0))
        left, right = int(cols[0]), int(cols[-1])
        # An adjacent avatar may occupy the same scanlines. Keep it outside
        # the thumbnail used for the image fingerprint and cache lookup.
        tiles = [(l, r) for l, t, r, b in paper if t == top and b == bottom]
        if len(tiles) == 1:
            left, right = tiles[0]
        box = (left, top, right, bottom)
        inside = [r for r in rows if top - 3 <= (r[0][1] + r[0][3]) / 2 <= bottom + 3]
        inside.sort(key=lambda r: (r[0][1] // 8, r[0][0]))
        text = _join_rows(inside)
        height = bottom - top
        region = pixels[top:bottom + 1, left:right + 1]
        flat = np.abs(region - background).max(axis=2) <= 10
        if left > w * 0.3 and right < w * 0.7:
            side = 'center'
        elif (abs((left + right) / 2 - w / 2) <= w * 0.03 and left > w * 0.12 and right < w * 0.88
              and flat.mean() > 0.6):
            # A long system line ("XX邀请XX加入了群聊") in a narrow window is wider
            # than the middle 40 %. It is centred, with no bubble fill and no avatar.
            side = 'center'
        elif left > w * 0.3 or (right > w * 0.85 and left > w * 0.15):
            side = 'right'
        else:
            side = 'left'
        fill = region.reshape(-1, 3)
        colours, counts = np.unique(fill, axis=0, return_counts=True)
        dominant = counts.max() / max(1, fill.shape[0])
        main = colours[counts.argmax()]
        # A file card (name, size, type icon) is pale blue whoever sent it: its side is
        # where it sits (11-23 测试: a student's 英语.docx was read as our own message).
        from .documents import card, card_text
        document = card(text) if height <= 200 else None
        if dominant > 0.3 and int(main[2]) - int(main[0]) > 30 and not document:
            side = 'right'   # this account's own bubbles are blue
        message = Message(side=side, sender='', kind='other', text=text, box=(box[0] + x0, box[1] + y0, box[2] + x0, box[3] + y0),
                          # Partly outside the chat area, at the top or (while paging
                          # back) the bottom: a partial photo cannot be matched to
                          # its original and would be recorded twice.
                          cut=top <= 2 or bottom >= h - 3)
        if side == 'left' and height <= 30 and _is_name_row(region, inside):
            message.kind = 'name'
            message.sender = NAME_SUFFIX.sub('', text).strip()
            if not norm_name(message.sender):
                message.sender = _read_name_strip(crop, left, top, right, bottom)
        elif (side == 'left' and height <= 30 and not inside and left <= max(24, int(w*.08))
              and flat.mean() > .45 and _is_name_row_pixels(region)):
            # The full-window detector can miss a thin grey/green name strip.
            # Read its *own* pixels at a larger scale, never copy the sender of
            # a neighbouring student merely because their bubbles are adjacent.
            message.sender = _read_name_strip(crop, left, top, right, bottom)
            # Even if the second read fails, a new name strip is not evidence
            # that the previous author's name belongs to this next bubble.
            message.kind = 'name'
        elif box in paper or (height >= 60 and dominant < 0.35 and flat.mean() < 0.5):
            message.kind = 'image'
            message.thumb = crop.crop((left, top, right + 1, bottom + 1))
            message.text = ''
        elif document:
            # The type icon is not an emoji and OCR of it varies: keep what identifies the file.
            message.kind = 'text'
            message.text = text = card_text(document)
            message.extra['file'] = document
        grey_or_blue = int(main.max()) - int(main.min()) < 20 or int(main[2]) - int(main[0]) > 30
        if message.kind == 'other' and height <= 400 and dominant > 0.3 and grey_or_blue:
            # Only in a chat bubble (grey, or our blue): a sticker is a picture of its own.
            emoji = _emoji_boxes(region, main)
            if emoji:
                # 👌 in a bubble came out of OCR as "d" (11-20 2群 #55): an emoji is a
                # small bright colour glyph, the text is dark. Drop the OCR rows over
                # it and say what it is.
                marks = [((l + left, t + top, r + left, b + top), '[表情]', 1.0) for l, t, r, b in emoji]
                kept = [r for r in inside if not any(_covers(m[0], r[0]) for m in marks)]
                for i, (mb, label, score) in enumerate(marks):
                    # On the line of the text beside it, not a line of its own.
                    line = next((r[0] for r in kept if r[0][1] <= (mb[1] + mb[3]) / 2 <= r[0][3]), None)
                    if line:
                        marks[i] = ((mb[0], line[1], mb[2], line[3]), label, score)
                inside = sorted(kept + marks, key=lambda r: (r[0][1] // 8, r[0][0]))
                text = message.text = _join_rows(inside)
        if message.kind in ('image', 'name'):
            pass
        elif document:
            pass
        elif text:
            message.kind = 'text'
            quote = _quote(region, main, inside, top)
            if quote:
                # A quoted reply: the grey block at the top of the bubble is the
                # quoted message; only the black text below is the new message.
                message.extra['quote'] = quote
                message.text = quote['reply']
        messages.append(message)
    messages = _join_split_images(messages, crop, pixels, background, rows, x0, y0)
    # Attach senders: a name row labels the bubbles below it until the next.
    sender = ''
    sender_cut = False
    result = []
    for message in messages:
        if message.kind == 'name':
            sender, sender_cut = message.sender, message.cut
            continue
        if message.side == 'left':
            message.sender, message.sender_cut = sender, sender_cut
        elif message.side == 'center':
            sender = ''
        if message.kind == 'image':
            message.fingerprint = dhash(message.thumb, 16)
        else:
            message.fingerprint = text_key(message.text)
            quote = message.extra.get('quote')
            if quote:   # the same short reply to two different quotes is two messages
                message.fingerprint += '|' + text_key(quote['text'])[:20]
        if message.fingerprint:
            result.append(message)
    return result


def _quote(region, fill, inside, top):
    """Quoted message inside a bubble: a pale grey vertical bar near its left edge.

    Returns dict(sender, text, reply) or None. The quoted text is what WeCom
    shows (often truncated with “…”); it is resolved to the full message later.
    """
    height, width = region.shape[:2]
    if height < 40 or width < 60:
        return None
    diff = np.abs(region - np.array(fill, dtype=np.int16)).max(axis=2)
    bar = None
    for x in range(4, min(40, width - 4)):
        on = (diff[:, x] >= 12) & (diff[:, x] <= 40)
        best = start = run = 0
        for y, value in enumerate(on):
            run = run + 1 if value else 0
            if run > best:
                best, start = run, y - run + 1
        # Narrow: the columns just outside the bar stay plain bubble fill.
        if best >= 24 and not ((diff[start:start + best, max(0, x - 4)] >= 12).mean() > 0.5
                               and (diff[start:start + best, min(width - 1, x + 6)] >= 12).mean() > 0.5):
            bar = (start, start + best)
            break
    if not bar:
        return None
    y0, y1 = bar[0] + top - 4, bar[1] + top + 4
    quoted = [r for r in inside if y0 <= (r[0][1] + r[0][3]) / 2 <= y1]
    reply = [r for r in inside if (r[0][1] + r[0][3]) / 2 > y1]
    if not quoted or not reply:
        return None
    lines = _join_rows(quoted).split('\n')
    sender = ''
    if lines and re.search(r'[:：]\s*$', lines[0]):
        sender = re.sub(r'[:：]\s*$', '', lines.pop(0)).strip()
        sender = re.sub(r'\((.+)\)$', '', sender).strip() or sender     # “名字(名字):” → 名字
    if not sender:
        # WeCom always opens a quote with “名字：”. 24 of the 26 quotes recorded to
        # 11-26 did. The other two were the first line of the student's own text
        # (11-26 #186: “@…老师第一篇的这个23题，这道题在题目当” cut from “中说了呀…”,
        # and the next read saw one bubble, so the read position was lost) and “祈-”.
        return None
    return dict(sender=sender, text='\n'.join(lines).strip(), reply=_join_rows(reply))


RECORD_TITLE = re.compile(r'的聊天记录\s*$|^聊天记录\s*$')


def _record_card(pixels, background, bands, index, rows, width):
    """A forwarded-chat-record card starting at band `index`: (last band, left, right, text) or None.

    The card is a white box on the grey chat background: a "XX的聊天记录" title and
    a few grey preview lines ("张博栋: [图片]"). Its lines sit on pure white; a
    name row above a bubble sits on the chat background.
    """
    top, bottom = bands[index]
    inside = sorted((r for r in rows if top - 3 <= (r[0][1] + r[0][3]) / 2 <= bottom + 3), key=lambda r: r[0][0])
    title = ''.join(r[1] for r in inside).strip()
    if not inside or not RECORD_TITLE.search(title) or np.abs(background - 255).max() < 4:
        return None

    def on_white(t, b, x):
        y = (t + b) // 2
        probe = pixels[y, max(0, x - 6)]
        return int(probe.min()) >= 250

    left = int(min(r[0][0] for r in inside))
    if not on_white(top, bottom, left):
        return None
    right, lines, last = int(max(r[0][2] for r in inside)), [title], index
    for j in range(index + 1, len(bands)):
        t, b = bands[j]
        if t - bands[last][1] > 30 or not on_white(t, b, left):
            break
        line = [r for r in rows if t - 3 <= (r[0][1] + r[0][3]) / 2 <= b + 3]
        if line:
            lines.append(''.join(r[1] for r in sorted(line, key=lambda r: r[0][0])).strip())
            right = max(right, int(max(r[0][2] for r in line)))
        last = j
    return last, left, right, '\n'.join(lines)


def _is_name_row(region, inside):
    if not inside:
        return False
    return _is_name_row_pixels(region)


def _read_name_strip(crop, left, top, right, bottom):
    padded = crop.crop((max(0, left-4), max(0, top-3), min(crop.width, right+5), min(crop.height, bottom+4)))
    enlarged = padded.resize((padded.width*3, padded.height*3))
    try:
        recovered = sorted(ocr(enlarged, upright=True), key=lambda row: row[0][0])
    except Exception:
        return ''
    name = NAME_SUFFIX.sub('', ''.join(row[1] for row in recovered)).strip()
    return name if norm_name(name) else ''


def _is_name_row_pixels(region):
    dark = region[region.sum(axis=2) < 600]
    if len(dark) == 0:
        return False
    mean = dark.mean(axis=0)
    green = ((region[:, :, 1] - region[:, :, 0]) > 50).mean() > 0.02
    # Names are grey (~140) or carry the green "@微信" tag; bubbles are dark text on a fill.
    return bool(green or mean.mean() > 110)


def _join_split_images(messages, crop, pixels, background, rows, x0, y0):
    """One picture made of two stacked photos with a white strip between them, read as one image.

    The strip is only slightly lighter than the chat background, so the band
    splitter took it for the gap between two messages (11-20 #62: an 应用文 sent
    as one long picture became images 909 and 910, each a strip, and neither
    strip matched the whole picture in WeCom's cache). Two image bands in a row
    are one picture when they sit on the same side with the same left and right
    edges, and the rows between them are one flat colour that is not the chat
    background, with no text: two separate photos have the chat background
    between them, and a name row when they come from someone else.
    """
    out = []
    bg = np.array(background, dtype=np.int16)
    for m in messages:
        prev = out[-1] if out else None
        if (prev is not None and prev.kind == m.kind == 'image' and prev.side == m.side
                and abs(prev.box[0] - m.box[0]) <= 3 and abs(prev.box[2] - m.box[2]) <= 3 and m.box[1] > prev.box[3]):
            left, right = max(prev.box[0], m.box[0]) - x0, min(prev.box[2], m.box[2]) - x0
            top, bottom = prev.box[3] + 1 - y0, m.box[1] - 1 - y0
            gap = pixels[top:bottom + 1, left:right + 1].reshape(-1, 3) if bottom >= top else np.zeros((0, 3))
            words = [r for r in rows if top - 2 <= (r[0][1] + r[0][3]) / 2 <= bottom + 2 and r[0][2] >= left and r[0][0] <= right]
            if (len(gap) and bottom - top <= 200 and not words and float(gap.std(axis=0).max()) <= 2.5
                    and int(np.abs(np.median(gap, axis=0) - bg).max()) >= 5):
                box = (prev.box[0], prev.box[1], max(prev.box[2], m.box[2]), m.box[3])
                prev.box = box
                prev.cut = prev.cut or m.cut
                prev.thumb = crop.crop((box[0] - x0, box[1] - y0, box[2] - x0 + 1, box[3] - y0 + 1))
                continue
        out.append(m)
    return out


def _emoji_boxes(region, fill):
    """Emoji inside a text bubble: glyph-sized blobs of bright colour (text is dark grey or black).

    Boxes in region coordinates, left to right. Blue link text is thin and
    long, not a square blob; a photo never reaches here (it is an image).
    """
    import cv2
    px = region.astype(np.int16)
    base = np.maximum(np.array(fill, dtype=np.float32), 1)
    # Dark text anti-aliased on a blue bubble is a blend of the fill and black:
    # all three channels scaled alike. An emoji's colour is not.
    ratio = px / base
    spread = ratio.max(axis=2) - ratio.min(axis=2)
    away = np.abs(px - np.array(fill, dtype=np.int16)).max(axis=2)
    mask = ((spread > 0.4) & (away > 40) & (px.max(axis=2) > 90)).astype('uint8')
    if mask.sum() < 40:
        return []
    # ClearType colours the 1-2 px edges of black text (brown fringes on a blue
    # bubble); an emoji is a solid filled shape. Erode the strokes away, grow back.
    mask = cv2.erode(mask, np.ones((5, 5), 'uint8'))
    if not mask.any():
        return []
    mask = cv2.dilate(mask, np.ones((7, 7), 'uint8'))
    count, _, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    out = []
    for x, y, bw, bh, area in stats[1:]:
        if 12 <= bw <= 64 and 12 <= bh <= 64 and 0.6 <= bw / bh <= 1.7 and area >= bw * bh * 0.3:
            out.append((int(x), int(y), int(x + bw), int(y + bh)))
    return sorted(out)


def _covers(mark, box):
    """An OCR row whose middle lies on the emoji: it read the emoji, not text."""
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    return mark[0] - 4 <= cx <= mark[2] + 4 and mark[1] - 4 <= cy <= mark[3] + 4


def _join_rows(rows):
    lines = []
    for box, text, score in rows:
        if score < 0.3:
            continue
        if lines and abs(box[1] - lines[-1][0]) <= 8:
            lines[-1][1].append(text)
        else:
            lines.append([box[1], [text]])
    return '\n'.join(' '.join(parts) for _, parts in lines).strip()


@dataclass
class Composer:
    send: tuple | None
    enabled: bool
    blank: bool


def inspect_composer(image, layout):
    """Inspect the grey/active label at WeCom's bottom-right Send anchor without reading draft text."""
    x0, y0, x1, y1 = layout.composer
    scale = layout_unit(layout)
    cx, cy = x1 - round(40 * scale), y1 - round(22 * scale)
    half_w, half_h = round(32 * scale), round(12 * scale)
    if cx-half_w < x0 or cy-half_h < y0:
        return Composer(None, False, False)
    button = np.asarray(image.crop((cx-half_w, cy-half_h, cx+half_w, cy+half_h)).convert('RGB'))
    # The idle label is light grey on white; the enabled label is dark or blue.
    # Count actual label pixels so an all-white corner is not mistaken for a button.
    core = button.min(axis=2)
    if np.count_nonzero(core < 155) >= 5:
        return Composer((cx, cy), True, False)
    if np.count_nonzero(button.max(axis=2) < 235) >= 5:
        return Composer((cx, cy), False, True)
    return Composer(None, False, False)


def composer_state(image, layout):
    """Send-control state displayed by the manual layout probe."""
    return inspect_composer(image, layout)


def editor_point(layout):
    x0, y0, x1, y1 = layout.composer
    return (x0 + 40, y0 + max(60, (y1 - y0) // 2))


def digest(*parts):
    return hashlib.sha1('\x1f'.join(str(p) for p in parts).encode('utf-8')).hexdigest()


def chat_signature(image, layout):
    cached = getattr(image, '_autopilot_chat_hash', None)
    if cached is None or cached[0] != layout.chat:
        digest = hashlib.blake2b(image.crop(layout.chat).tobytes(), digest_size=16).hexdigest()
        cached = image._autopilot_chat_hash = (layout.chat, digest)
    return cached[1]
