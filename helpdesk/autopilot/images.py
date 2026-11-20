"""Full-resolution photos from the WeCom image cache, and their OCR text.

WeCom stores each received picture under <WXWork>/<account>/Cache/Image/<YYYY-MM>/
as a small preview, a full-size JPEG and a "(1)" PNG. The chat thumbnail is
matched against recent cache files by a small grey signature.
"""
import logging
import os
from pathlib import Path
import threading
import time

import numpy as np

from .vision import ocr

log = logging.getLogger('autopilot')
_signatures = {}
_lock = threading.Lock()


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
        matches.append((float(np.abs(signature - target).mean()), path, long_edge))
    if not matches:
        return None
    nearest = min(m[0] for m in matches)
    if nearest > 0.45:
        return None
    # WeCom keeps a tiny preview and the full photo under different names. All
    # copies of one picture match about equally well: take the largest one.
    same_picture = [m for m in matches if m[0] <= nearest + 0.12]
    best = max(same_picture, key=lambda m: (m[2], -m[0]))
    path = Path(best[1])
    stem = path.stem.split('(')[0]
    siblings = [p for p in path.parent.glob(stem + '*') if p.is_file() and p.stem.split('(')[0] == stem]
    # A matching stem alone does not identify a photo. Verify larger copies
    # with the same aspect and thumbnail evidence used for the initial match.
    edge = best[2]
    for sibling in siblings:
        if sibling == path:
            continue
        try:
            image = _load(sibling)
        except (OSError, ValueError):
            continue
        if (max(image.size) > edge and abs(image.width / image.height - aspect) <= 0.08 * aspect
                and np.abs(_signature(image) - target).mean() <= min(nearest + 0.12, 0.45)):
            path, edge = sibling, max(image.size)
    return str(path)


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
    """The photo turned so its printed text reads normally (best OCR of four turns)."""
    small = image.copy()
    small.thumbnail((1000, 1000))
    scores = {}
    for angle in (0, 90, 270, 180):
        rows = ocr(small.rotate(angle, expand=True))
        scores[angle] = sum(len(text) for _, text, score in rows if score > 0.8)
    return image.rotate(max(scores, key=scores.get), expand=True)


def photo_text(image, max_edge=2200):
    """OCR of a photographed page, trying the four orientations."""
    page = upright(image)
    if max(page.size) > max_edge:
        page.thumbnail((max_edge, max_edge))
    rows = [r for r in ocr(page) if r[2] > 0.5]
    rows.sort(key=lambda r: (r[0][1] + r[0][3]) / 2)
    lines = []
    for box, text, score in rows:
        middle = (box[1] + box[3]) / 2
        height = box[3] - box[1]
        if lines and abs(middle - lines[-1][0]) < height * 0.5:
            lines[-1][1].append((box[0], text))
        else:
            lines.append([middle, [(box[0], text)]])
    return '\n'.join(' '.join(t for _, t in sorted(parts)) for _, parts in lines)


def read_picture(thumb, cache_root, lookback_hours=72):
    """(text, source_path_or_None)."""
    path = None
    try:
        path = find_original(thumb, cache_root, lookback_hours)
    except Exception as error:
        log.warning('image cache lookup failed: %s', error)
    try:
        image = _load(path) if path else thumb.resize((thumb.width * 3, thumb.height * 3))
        return photo_text(image), path
    except Exception as error:
        log.warning('photo OCR failed: %s', error)
        return '', path
