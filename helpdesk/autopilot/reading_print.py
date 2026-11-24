"""Recover English lines omitted by whole-page OCR on closely spaced or slanted print."""
from functools import lru_cache
import logging
from pathlib import Path
import re

from .images import _columns, _load, upright
from .vision import ocr, text_key

log = logging.getLogger('autopilot')
NUMBERED = re.compile(r'^\s*(\d{1,3})\s*[.．、)]\s*(?:[（(][^()（）\n]{1,12}[）)]\s*)?[A-Za-z]', re.M)


def _read(page):
    page.thumbnail((2200, 2200))
    rows = [r for r in ocr(page, upright=True, tight_lines=True) if r[2] >= 0.88]
    return _columns(rows, 0, page.width, 2)


@lru_cache(maxsize=64)
def _lines(path, size, modified, original):
    page = _load(path)
    lines = _read(page.copy())
    baseline = text_key(original)
    # Phone photos normally arrive upright. Two independently recognizable lines
    # establish the orientation without repeating the four rotation probes.
    if sum(len(key) >= 24 and key[:24] in baseline for key in map(text_key, lines)) >= 2:
        return lines
    return _read(upright(page))


def supplement(photos, wanted, cleaned=(), *, missing_stems_only=False):
    """Supply extra photographed lines with their image number; keep the original evidence."""
    def known(photo):
        return '\n'.join([photo.get('text') or '', *(c.get('text') or '' for c in cleaned
                           if c.get('image') == photo['image_number'])])

    if missing_stems_only:
        missing = wanted - {int(n) for p in photos for n in NUMBERED.findall(known(p))}
        if not missing:
            return ''
        # Look at pages bearing the choices first. Stop as soon as the named stems are back.
        candidates = []
        for photo in photos:
            source = known(photo)
            labels = re.findall(r'\b([A-D])[.．、]\s*[A-Za-z]', source)
            if len(set(labels)) >= 2 or not source.strip() or re.search(r'\b(?:what|why|which|how)\b[^\n]{4,120}\?', source, re.I):
                candidates.append((len(labels), photo))
        photos = [p for _, p in sorted(candidates, key=lambda item: item[0], reverse=True)]
    sections = []
    for photo in photos:
        if not photo.get('image_path'):
            continue
        path = Path(photo['image_path'])
        try:
            stat = path.stat()
            lines = _lines(path, stat.st_size, stat.st_mtime_ns, (photo.get('text') or '')[:4000])
        except Exception as exc:
            log.warning('Supplementary printed-line OCR unavailable: %s', type(exc).__name__)
            continue
        original = known(photo)
        baseline = text_key(original)
        numbers = {int(n) for n in NUMBERED.findall(original)}
        material = []
        last = -1
        for index, line in enumerate(lines):
            if len(re.findall(r"[A-Za-z]+", line)) < 4:
                continue
            key = text_key(line)
            stem = NUMBERED.match(line)
            new_stem = stem and int(stem[1]) in wanted - numbers
            # Do not repeat an existing line just for spacing, punctuation or a stray OCR letter.
            spans = [key[i:i + 12] for i in range(0, len(key) - 11, 4)]
            if not new_stem and (key in baseline or not spans or sum(s in baseline for s in spans) >= 0.7 * len(spans)):
                continue
            if material and index != last + 1:
                material.append('〔中间行见原图识别文字〕')
            material.append(line)
            last = index
        if material:
            excerpt = '\n'.join(material)
            if missing_stems_only:
                recovered = missing.intersection(int(n) for n in NUMBERED.findall(excerpt))
                if not recovered:
                    continue
                missing -= recovered
            sections.append(f'【图片{photo["image_number"]}同一原图逐行补读】\n' + excerpt)
            if missing_stems_only and not missing:
                break
    return '\n\n'.join(sections)
