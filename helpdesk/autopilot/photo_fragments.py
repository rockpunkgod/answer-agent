"""Recover an already stored full photo for a uniquely matching partial WeCom thumbnail."""
from pathlib import Path
import re

import cv2
import numpy as np
from PIL import Image

from .images import _load, same_picture
from .common import question_numbers


def _score(fragment, photo):
    # WeCom renders the same thumbnail at different scales. A screen edge
    # can remove its top or bottom, but does not change its horizontal scale.
    width = fragment.width
    height = round(photo.height * width / photo.width)
    if min(fragment.size) < 40 or width < 80 or height < fragment.height + 12 or height > 3000:
        return 0.0
    page = np.asarray(photo.convert('L').resize((width, height), Image.Resampling.LANCZOS))
    crop = np.asarray(fragment.convert('L'))[4:-4, 4:-4]
    _, score, _, (x, y) = cv2.minMaxLoc(cv2.matchTemplate(page, crop, cv2.TM_CCOEFF_NORMED))
    if score < 0.90:
        return 0.0
    copy = page[y:y + crop.shape[0], x:x + crop.shape[1]]
    # Page margins, shadows and a shared form header are poor identifiers.
    # Require detail and pixel agreement across the width of the paper.
    for a, b in zip(np.array_split(crop, 3, axis=1), np.array_split(copy, 3, axis=1)):
        if a.std() < 9 or cv2.matchTemplate(a, b, cv2.TM_CCOEFF_NORMED)[0, 0] < 0.90:
            return 0.0
    return score


def restore_crops(pictures, own_ids, thumbs_dir):
    """Enrich this payload only; a match establishes the paper, not whether it was resent."""
    missing = [p for p in pictures if p.get('question_id') in own_ids and not p.get('image_path')]
    if not missing:
        return
    originals = [p for p in pictures if p.get('question_id') in own_ids and p.get('image_path')]
    for part in missing:
        try:
            with Image.open(thumbs_dir / f'{part["id"]}.png') as fragment:
                matches = {}
                for prior in originals:
                    if prior['question_id'] > part['question_id']:
                        continue
                    path = prior['image_path']
                    try:
                        with Image.open(thumbs_dir / f'{prior["id"]}.png') as preview:
                            score = _score(fragment, preview)
                            if (score and score > matches.get(path, (0,))[0] and Path(path).is_file()
                                    and same_picture(_load(path), preview)):
                                matches[path] = (score, prior)
                    except (OSError, ValueError, cv2.error):
                        continue
        except (OSError, ValueError, cv2.error):
            continue
        candidates = sorted(matches.values(), key=lambda hit: hit[0], reverse=True)
        if (not candidates or candidates[0][0] < 0.97 or
                len(candidates) > 1 and candidates[0][0] - candidates[1][0] < 0.05):
            continue
        source = candidates[0][1]
        part.update(image_path=source['image_path'], text=source.get('text') or part.get('text') or '',
                    crop_source_id=source['id'], crop_source_question=source['question_id'])


def bind_cloze_pages(question, tasks):
    """A crop matching an old options page can have its passage on the preceding photo."""
    catalog = question.get('image_catalog') or []
    for task in tasks:
        if task.get('type') != '完形填空':
            continue
        requested = question_numbers(str(task.get('targets') or ''))
        selected = set(task.get('images') or [])
        for crop in catalog:
            batch = crop.get('crop_source_question')
            if not batch or batch == question.get('id') or crop.get('image_number') not in selected:
                continue
            # The bottom of a passage photo sometimes includes the beginning of
            # its option table. Match that printed overlap and the queried blanks.
            start = set(re.findall(r'[a-z]{4,}', (crop.get('text') or '').lower())[:24])
            pages = []
            for p in catalog:
                if p.get('question_id') != batch or p.get('id', 0) >= crop['crop_source_id']:
                    continue
                text = p.get('text') or ''
                tail = set(re.findall(r'[a-z]{4,}', text.lower())[-24:])
                printed = {int(n) for n in re.findall(r'(?<![A-Za-z0-9])(\d{1,2})(?![A-Za-z0-9])', text)}
                if requested and requested <= printed and len(tail & start) >= 6:
                    pages.append(p['image_number'])
            if len(pages) == 1 and pages[0] not in task['images']:
                task['images'] = [pages[0], *task['images']]
