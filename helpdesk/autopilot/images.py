"""Full-resolution photos from the WeCom image cache, and their OCR text.

WeCom stores each received picture under <WXWork>/<account>/Cache/Image/<YYYY-MM>/
as a small preview, a full-size JPEG and a "(1)" PNG. The chat thumbnail is
matched against recent cache files by a small grey signature.
"""
from collections import OrderedDict
from concurrent.futures import Future
import hashlib
import io
import logging
import os
from pathlib import Path
import re
import tempfile
import threading
import time

import numpy as np

from .vision import ocr

log = logging.getLogger('autopilot')
_signatures = {}
_lock = threading.Lock()
_original_texts = OrderedDict()
_reading_originals = {}
_text_lock = threading.Lock()


def _signature(image, size=(24, 32)):
    gray = image.convert('L').resize(size)
    values = np.asarray(gray, dtype=np.float32)
    return (values - values.mean()) / (values.std() + 1e-3)


def _load(path):
    from PIL import Image, ImageOps
    with Image.open(path) as image:
        image = ImageOps.exif_transpose(image)
        return image.convert('RGB')


def cache_dirs(cache_root, lookback_hours=72):
    root = Path(cache_root) if cache_root else None
    if not root or not root.is_dir():
        return []
    now = time.time()
    first_month = time.strftime('%Y-%m', time.localtime(now - lookback_hours * 3600))
    last_month = time.strftime('%Y-%m', time.localtime(now))
    local = time.localtime(now)
    previous = f'{local.tm_year - (local.tm_mon == 1):04d}-{(local.tm_mon - 2) % 12 + 1:02d}'
    first_month = min(previous, first_month)  # recently downloaded files can live in last month's folder
    result = []
    for account in root.iterdir():
        images = account / 'Cache' / 'Image'
        try:
            result.extend(directory for directory in images.iterdir()
                          if first_month <= directory.name <= last_month and directory.is_dir())
        except OSError:
            continue
    return result


def candidates(cache_root, lookback_hours):
    cutoff = time.time() - lookback_hours * 3600
    files = []
    for directory in cache_dirs(cache_root, lookback_hours):
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        stat = entry.stat()
                    except OSError:
                        continue
                    if entry.is_file() and stat.st_mtime >= cutoff and stat.st_size > 2000:
                        files.append((entry.path, stat.st_mtime, stat.st_size))
        except OSError:
            continue
    return files



def _compressed_upgrade(thumb, best, matches, nearest):
    """Recognize a second, sharper cache family only after an exact preview hit.

    The 210 px preview is JPEG-compressed and may not preserve the same low
    resolution signature as its later original. Verify independently at a
    finer scale, in the same download interval; never loosen ordinary search.
    """
    if best[2] >= SMALL_EDGE or nearest > 0.12:
        return best
    path = Path(best[1])
    try:
        observed = _load(path)
        stamp = path.stat().st_mtime
    except (OSError, ValueError):
        return best
    target_fine = _signature(thumb, (80, 80))
    observed_fine = _signature(observed, (80, 80))
    # Two independent visual anchors: the displayed thumbnail and its known
    # cache preview. A near miss on coarse signature alone never upgrades.
    if float(np.abs(target_fine - observed_fine).mean()) > 0.16:
        return best
    aspect = thumb.width / max(1, thumb.height)
    families = {}
    for entry in matches:
        coarse, filename, edge, weight = entry
        if edge < SMALL_EDGE or coarse > min(0.30, nearest+0.25):
            continue
        candidate = Path(filename)
        try:
            if candidate.parent != path.parent or abs(candidate.stat().st_mtime-stamp) > 300:
                continue
            image = _load(candidate)
        except (OSError, ValueError):
            continue
        if abs(image.width / image.height - aspect) > 0.02 * aspect:
            continue
        fine = _signature(image, (80, 80))
        error = max(float(np.abs(fine-target_fine).mean()), float(np.abs(fine-observed_fine).mean()))
        if error > 0.30:
            continue
        family = candidate.stem.split('(')[0]
        prior = families.get(family)
        if prior is None or (edge, weight, -error) > (prior[1][2], prior[1][3], -prior[0]):
            families[family] = (error, entry)
    exact = sorted(families.values(), key=lambda item: item[0])
    # Similar unrelated documents sometimes share layout; leave the preview
    # untouched when more than one candidate family is comparably plausible.
    if not exact or (len(exact) > 1 and exact[1][0]-exact[0][0] < 0.04):
        return best
    return exact[0][1]


def find_original(thumb, cache_root, lookback_hours=72):
    """Best-matching cached file (largest resolution of that picture) or None."""
    target = _signature(thumb)
    aspect = thumb.width / max(1, thumb.height)
    matches = []
    for path, mtime, size in candidates(cache_root, lookback_hours):
        key = (path, mtime)
        with _lock:
            cached = _signatures.get(key)
        if cached is None:
            try:
                image = _load(path)
            except Exception:
                cached = (None, 0, 0)
            else:
                cached = (_signature(image), image.width / max(1, image.height), max(image.size))
            with _lock:
                _signatures[key] = cached
        signature, ratio, long_edge = cached
        if signature is None or abs(ratio - aspect) > 0.08 * aspect:
            continue
        matches.append((float(np.abs(signature - target).mean()), path, long_edge, size))
    if not matches:
        return None
    nearest = min(m[0] for m in matches)
    if nearest > 0.45:
        return None
    # WeCom keeps a tiny preview and the full photo under different names. All
    # copies of one picture match about equally well: take the largest one; at the
    # same size the bigger file is the less compressed copy (11-21: #67 used the
    # 106 KB copy of a photo also cached at 176 KB, same 529x800).
    same_picture = [m for m in matches if m[0] <= nearest + 0.12]
    best = max(same_picture, key=lambda m: (m[2], m[3], -m[0]))
    best = _compressed_upgrade(thumb, best, matches, nearest)
    path = Path(best[1])
    stem = path.stem.split('(')[0]
    siblings = [p for p in path.parent.glob(stem + '*') if p.is_file() and p.stem.split('(')[0] == stem]
    # A matching stem alone does not identify a photo. Verify larger copies
    # with the same aspect and thumbnail evidence used for the initial match.
    edge, weight = best[2], best[3]
    for sibling in siblings:
        if sibling == path:
            continue
        try:
            image = _load(sibling)
            heavier = sibling.stat().st_size
        except (OSError, ValueError):
            continue
        if ((max(image.size), heavier) > (edge, weight) and abs(image.width / image.height - aspect) <= 0.08 * aspect
                and np.abs(_signature(image) - target).mean() <= min(nearest + 0.12, 0.45)):
            path, edge, weight = sibling, max(image.size), heavier
    return str(path)


SMALL_EDGE = 1000      # a cached copy this small is WeCom's compressed one: open the photo for a sharper copy


def quality(path):
    """(long edge, file size) of a cached photo; bigger is clearer."""
    from PIL import Image
    try:
        with Image.open(path) as image:
            return max(image.size), os.path.getsize(path)
    except (OSError, ValueError):
        return 0, 0


def same_picture(image, thumb):
    """The rule find_original applies to a cached file: same proportions (8 %) and the same picture (signature)."""
    aspect = thumb.width / max(1, thumb.height)
    if abs(image.width / max(1, image.height) - aspect) > 0.08 * aspect:
        return False
    return float(np.abs(_signature(image) - _signature(thumb)).mean()) <= 0.45


def preview_photo(window, thumb):
    """The photo inside a WeCom image-preview window, cut from its background; None unless it is the thumbnail's picture.

    The preview shows the photo on a plain background with a few small controls.
    The photo is the largest region that differs from the background; it is
    kept only when same_picture() holds, as for a file found in the cache.
    """
    import cv2
    from PIL import Image
    pixels = np.asarray(window.convert('RGB')).astype(np.int16)
    h, w = pixels.shape[:2]
    border = np.concatenate([pixels[0], pixels[-1], pixels[:, 0], pixels[:, -1]])
    colours, counts = np.unique(border, axis=0, return_counts=True)
    background = colours[counts.argmax()]
    mask = (np.abs(pixels - background).max(axis=2) > 25).astype('uint8')
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((9, 9), 'uint8'))
    count, _, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    if count < 2:
        return None
    x, y, bw, bh, _ = max(stats[1:], key=lambda s: s[2] * s[3])
    if bw < 120 or bh < 60 or bw * bh < 0.04 * w * h:
        return None
    photo = Image.fromarray(pixels[y:y + bh, x:x + bw].astype('uint8'))
    return photo if same_picture(photo, thumb) else None


def matches_cached_photo(thumb, cache_root, lookback_hours):
    """Distinguish a pale rounded preview from a text bubble using its actual ink layout."""
    try:
        path = find_original(thumb, cache_root, lookback_hours)
        if path:
            original = _load(path)
            if abs(original.width / original.height / (thumb.width / thumb.height) - 1) <= 0.08:
                difference = np.abs(_signature(original, (80, 80)) - _signature(thumb, (80, 80)))
                return difference.mean() <= 0.30
    except (OSError, ValueError):
        pass
    return False


def upright(image):
    """The photo turned so its printed text reads normally (best OCR of four turns).

    Only text read along horizontal boxes counts, with the per-box flip turned
    off. RapidOCR turns tall boxes and flips upside-down ones before reading, so
    a page lying on its side read almost as well as the upright one (0° 1166
    characters, 270° 1141): 11-21 #73 a landscape worksheet was taken sideways,
    its lines came out as columns, and the answer explained an option the page
    does not have. On the side every box is tall; upside down, unflipped crops
    read as junk.
    """
    small = image.copy()
    small.thumbnail((1000, 1000))
    scores = {}
    for angle in (0, 90, 270, 180):
        rows = ocr(small.rotate(angle, expand=True), upright=True)
        scores[angle] = sum(len(text) for box, text, score in rows
                            if score > 0.8 and box[2] - box[0] >= box[3] - box[1])
    return image.rotate(max(scores, key=scores.get), expand=True)


def _gutter(rows, low, high):
    """x of the white strip between two printed columns within [low, high], or None.

    A printed line is a confident box no taller than a line and a half (tall
    boxes are handwriting). The strip is at least a text height wide, with a
    quarter of the printed text or more on each side, and almost no printed box
    crosses it: on a one-column page most lines run across the middle; on a
    photographed two-column page a curled edge or a box stretched by handwriting
    beside it still crosses now and then (11-21: one box of 90 on #73's page).
    """
    printed = [box for box, text, score in rows if score > 0.8]
    if len(printed) < 8:
        return None
    height = float(np.median([b[3] - b[1] for b in printed]))
    printed = [b for b in printed if b[3] - b[1] <= height * 1.5]
    total = sum(b[2] - b[0] for b in printed)
    allowed = max(2, round(len(printed) * 0.05))
    crossing = np.zeros(high + 2, dtype=int)
    for x0, _, x1, _ in printed:
        crossing[max(0, x0):min(high, x1) + 1] += 1
    strips = []
    x, end = int(low + (high - low) * 0.25), low + (high - low) * 0.75
    while x < end:
        if crossing[x] > allowed:
            x += 1
            continue
        start = x
        while x < end and crossing[x] <= allowed:
            x += 1
        middle = start + int(np.argmin(crossing[start:x]))
        left = sum(b[2] - b[0] for b in printed if (b[0] + b[2]) / 2 < middle)
        if x - start >= height and min(left, total - left) >= total * 0.25:
            strips.append((int(crossing[middle]), -(x - start), middle))
    for _, _, middle in sorted(strips):        # the cleanest strip first
        if not _option_row_split(rows, middle, height):
            return middle
    return None


OPTION_LABEL = re.compile(r'(?<![A-Za-z])([A-G])\s*[.．、]')


def _option_row_split(rows, gutter, height):
    """The strip runs through rows of options, not between two columns.

    A cloze option table ("17. A. strangers B. friends   C. artists D. neighbors")
    has a white strip down the middle too; cut there, 17's C and D went to the
    end of the page (11-21, 2群 photos 590 and 611). Such a right half starts
    with the letter after the last one of the left half on the same line.
    """
    left = _line_rows([r for r in rows if (r[0][0] + r[0][2]) / 2 < gutter])
    right = _line_rows([r for r in rows if (r[0][0] + r[0][2]) / 2 >= gutter])
    carried = 0
    for y, text in right:
        first = OPTION_LABEL.match(text.strip())
        beside = [t for yy, t in left if abs(yy - y) < height * 0.5]
        if not first or not beside:
            continue
        before = OPTION_LABEL.findall(beside[-1])
        if before and ord(first.group(1)) == ord(before[-1]) + 1:
            carried += 1
    return carried >= max(2, len(right) * 0.2)


def _line_rows(rows):
    """[(y, text)] of the lines in these boxes, top to bottom."""
    rows = sorted(rows, key=lambda r: (r[0][1] + r[0][3]) / 2)
    lines = []
    for box, text, score in rows:
        middle = (box[1] + box[3]) / 2
        height = box[3] - box[1]
        if lines and abs(middle - lines[-1][0]) < height * 0.5:
            lines[-1][1].append((box[0], text))
        else:
            lines.append([middle, [(box[0], text)]])
    return [(y, ' '.join(t for _, t in sorted(parts))) for y, parts in lines]


def _lines(rows):
    return [text for _, text in _line_rows(rows)]


def photo_text(image, max_edge=2200):
    """OCR of a photographed page, trying the four orientations.

    A page in columns is read column by column. Read across, line 8 of the left
    column and line 24 of the right came out as one sentence (11-21 #73, a
    worksheet with 7-14 on the left and 23-30 on the right; #72 was a photo of
    an open booklet with three).
    """
    page = upright(image)
    if max(page.size) > max_edge:
        page.thumbnail((max_edge, max_edge))
    rows = [r for r in ocr(page) if r[2] > 0.5]
    return '\n'.join(_columns(rows, 0, page.width, 2))


def _columns(rows, low, high, depth):
    """Lines of these boxes, column by column; a photo of an open booklet can show three."""
    gutter = _gutter(rows, low, high) if depth else None
    if gutter is None:
        return _lines(rows)
    left = [r for r in rows if (r[0][0] + r[0][2]) / 2 < gutter]
    right = [r for r in rows if (r[0][0] + r[0][2]) / 2 >= gutter]
    return _columns(left, low, gutter, depth - 1) + _columns(right, gutter, high, depth - 1)


def original_text(path):
    """Reuse OCR only for a byte-identical source, including reuploads under another name."""
    data = Path(path).read_bytes()
    key = hashlib.sha256(data).digest()
    with _text_lock:
        if key in _original_texts:
            _original_texts.move_to_end(key)
            return _original_texts[key]
        pending = _reading_originals.get(key)
        owner = pending is None
        if owner:
            pending = _reading_originals[key] = Future()
    if not owner:
        return pending.result()
    try:
        with _load(io.BytesIO(data)) as image:
            text = photo_text(image)
        with _text_lock:
            if text.strip():
                _original_texts[key] = text
                if len(_original_texts) > 64:
                    _original_texts.popitem(last=False)
        pending.set_result(text)
        return text
    except BaseException as error:
        pending.set_exception(error)
        raise
    finally:
        with _text_lock:
            del _reading_originals[key]


def retain_original(path, data_dir):
    """Publish the exact cache bytes before OCR, so later cache eviction cannot drop a page."""
    source = Path(path)
    directory = data_dir / 'originals'
    if source.parent in (directory, data_dir / 'photo-previews', data_dir / 'record-images'):
        return str(source)
    data = source.read_bytes()
    if not data:
        raise OSError('图片文件为空')
    directory.mkdir(exist_ok=True)
    target = directory / (hashlib.sha256(data).hexdigest() + source.suffix.lower())
    if target.is_file():
        return str(target)
    temp = tempfile.NamedTemporaryFile(dir=directory, suffix='.partial', delete=False)
    temporary = Path(temp.name)
    try:
        with temp:
            temp.write(data)
        try:
            os.replace(temporary, target)
        except OSError:
            if not target.is_file():
                raise
    finally:
        temporary.unlink(missing_ok=True)
    return str(target)


def read_picture(thumb, cache_root, lookback_hours=72, retain=None):
    """(text, source_path_or_None)."""
    path = None
    try:
        path = find_original(thumb, cache_root, lookback_hours)
    except Exception as error:
        log.warning('image cache lookup failed: %s', error)
    try:
        if path and retain:
            path = retain(path)
        if path:
            return original_text(path), path
        with thumb.resize((thumb.width * 3, thumb.height * 3)) as image:
            return photo_text(image), None
    except Exception as error:
        log.warning('photo OCR failed: %s', error)
        return '', path
