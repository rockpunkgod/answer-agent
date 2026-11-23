"""Reuse a checked transcription only when the selected exercise photos match."""
from functools import lru_cache
from hashlib import file_digest, sha256
import json
from pathlib import Path

from PIL import Image, ImageOps

from .config import bundle_dir, home


@lru_cache(maxsize=1)
def _sheets():
    return json.loads((bundle_dir() / 'gap_transcripts.json').read_text(encoding='utf-8'))


def transcriptions():
    """References for independently aligning a different photograph of the same exercise."""
    return ((s['options'], s['blanks']) for s in _sheets())


@lru_cache(maxsize=1)
def _pixel_index():
    return {(key.split(':')[0], key.split(':')[1]): digest
            for sheet in _sheets() for digest, key in sheet['pixels'].items()}


def _original_digest(stream):
    digest = file_digest(stream, 'sha256').hexdigest()
    if any(digest in sheet['photos'] for sheet in _sheets()):
        return digest
    # A lossless export or stripped metadata may change the file hash. Only an
    # identical displayed raster can stand in for the original (including orientation).
    stream.seek(0)
    with Image.open(stream) as im:
        w, h = im.size
        sizes = {f'{w}x{h}', f'{h}x{w}'}
        if not any(size in sizes for size, _ in _pixel_index()):
            return digest
        rgb = ImageOps.exif_transpose(im).convert('RGB')
        signature = (f'{rgb.width}x{rgb.height}', sha256(rgb.tobytes()).hexdigest())
    return _pixel_index().get(signature, digest)


def matched_sheet(photos):
    """Match the complete selected exercise, including optional thumbnail-only messages."""
    originals, thumbs = set(), set()
    try:
        for photo in photos:
            path = photo.get('image_path')
            if path:
                source, group = Path(path), originals
            elif isinstance(photo.get('id'), int):
                source, group = home() / 'thumbs' / f"{photo['id']}.png", thumbs
            else:
                return None
            with source.open('rb') as stream:
                group.add(_original_digest(stream) if path else file_digest(stream, 'sha256').hexdigest())
        sheets = _sheets()
    except (OSError, ValueError):
        return None
    # A thumbnail can accompany a complete pair of originals. It cannot take the
    # place of either page or introduce an unreviewed exercise with the same numbers.
    matches = [s for s in sheets if set(s['photos']) == originals
               and thumbs.issubset(s.get('optional_thumbs', ()))]
    if sum(set(s['photos']) <= originals for s in sheets) > 1:
        return {}  # Two complete exercises in one task: its repeated numbers are ambiguous.
    if len(matches) != 1:
        return None
    return matches[0]


def printed_items(sheet, wanted):
    if not sheet:
        return sheet
    return {n: dict(stem=f'第{n}空' + ('（' + span['position'] + '）' if span.get('position') else ''),
                    passage=(span['before'] + ' ____ ' + span['after']).strip(),
                    options=sheet['options'].copy())
            for n, span in sheet['blanks'].items() if not wanted or n in wanted} or None


def from_photos(photos, wanted):
    """None means ordinary OCR should handle this batch. Never use a saved path as identity."""
    return printed_items(matched_sheet(photos), wanted)


def checked_reasoning(sheet, items):
    """An independently verified printing can share reasoning only for identical numbered blanks and A–G."""
    result = {}
    for reference in _sheets() if sheet else ():
        if reference['options'] != sheet['options']:
            continue
        for n, (letter, why) in reference.get('reviewed_reasoning', {}).items():
            if n in items and sheet['blanks'][n] == reference['blanks'][n]:
                result[n] = (letter, why)
    return result
