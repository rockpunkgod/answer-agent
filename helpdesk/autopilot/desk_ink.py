"""Separate a photographed pen from actual writing next to a printed choice."""

import re
from functools import lru_cache

import cv2
import numpy as np
from PIL import Image

from .bottom_ink import _letter
from .vision import ocr


def _barrel(mask, boxes):
    """A long solid barrel and its separate end share an axis on the same background."""
    if len(boxes) != 2:
        return False
    shapes = []
    for x, y, r, b in boxes:
        ys, xs = np.nonzero(mask[y:b, x:r])
        points = np.column_stack((xs + x, ys + y)).astype('float32')
        center, size, angle = cv2.minAreaRect(points)
        shapes.append((max(size), min(size), np.array(center), angle if size[0] >= size[1] else angle + 90, len(points)))
    (length, width, center, angle, area), (tip, _, end, _, _) = sorted(shapes, key=lambda s: -s[0])
    if width <= 0 or length < 6 * width or length < min(mask.shape) / 10 or area < .5 * length * width or tip > 2 * width:
        return False
    radians = np.deg2rad(angle)
    axis = np.array([np.cos(radians), np.sin(radians)])
    delta = end - center
    return (length / 2 < abs(delta @ axis) < 2 * length
            and abs(delta @ np.array([-axis[1], axis[0]])) <= width)


def _desk_background(paper, boxes, shape):
    # Smoothed paper excludes printed words. Both ends of the object must be in
    # one dark exterior region; a shadow or a long mark on light paper is insufficient.
    gray = cv2.cvtColor(paper, cv2.COLOR_RGB2GRAY)
    _, dark = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    _, labels = cv2.connectedComponents(dark)
    h, w = shape
    centers = [labels[(y+b)*gray.shape[0]//(2*h), (x+r)*gray.shape[1]//(2*w)] for x,y,r,b in boxes]
    region = centers[0]
    if not region or region != centers[1]:
        return None
    sides = [labels[0], labels[-1], labels[:,0], labels[:,-1]]
    return dark if sum(np.any(side == region) for side in sides) >= 2 else None


def recover(image, mask, colour):
    """Return corrected ink and its observed reading when the original candidates were a desk pen."""
    from .grading import _ink, red_marks
    if colour != '红':
        return mask, None
    boxes = red_marks(mask)
    if not _barrel(mask, boxes):
        return mask, None
    rgb = np.asarray(image)
    small = cv2.resize(rgb, (max(1,image.width//8),max(1,image.height//8)), interpolation=cv2.INTER_AREA)
    paper = cv2.medianBlur(small, 9)
    dark = _desk_background(paper, boxes, mask.shape)
    if dark is None:
        return mask, None
    corrected = mask.copy()
    for x,y,r,b in boxes:
        corrected[y:b,x:r] = False
    # Recover red against the local paper white. Use the existing ink detector
    # and confine new marks to the paper next to the start of a printed option row.
    shade = cv2.resize(paper, image.size)
    ratio = rgb.astype('float32') / np.maximum(shade, 1)
    channels = 255 * ratio / np.maximum(ratio.max(axis=2, keepdims=True), 1e-5)
    red, green, blue = channels.transpose(2, 0, 1)
    local = _ink(red - np.maximum(green, blue), red-green > 1.3*np.abs(green-blue))
    local &= cv2.resize(dark, image.size, interpolation=cv2.INTER_NEAREST) == 0
    reads = ocr(image, upright=True)
    starts = [rect for rect,text,_ in reads if re.match(r'^A[.．、]\s*[A-Za-z]', text)]
    stems = [(rect, text) for rect,text,_ in reads if '?' in text and re.search(r'\b(what|why|which|who|how|when|where)\b',text,re.I)]
    observations = []
    for box in red_marks(local):
        x,y,r,b = box
        cx,cy = (x+r)/2,(y+b)/2
        owners = []
        for left,top,right,bottom in starts:
            h = bottom-top
            if not (left-h <= cx <= left+h/4 and top <= cy <= bottom+h/2 and r-x <= 2*h and b-y <= 2*h):
                continue
            above = [(rect,text) for rect,text in stems if abs(rect[0]-left) < h and rect[1] < top
                     and top - 2*h <= rect[3] <= bottom]
            if len(above) == 1:
                owners.append(above[0][1])
        if len(owners) != 1:
            continue
        isolated = Image.fromarray((~local[y:b,x:r]).astype('uint8')*255)
        letter = _letter(isolated)
        if letter:
            corrected[y:b,x:r] |= local[y:b,x:r]
            observations.append(dict(box=box, letter=letter, stem=owners[0]))
    return corrected, dict(excluded=boxes, observations=observations, boxes=red_marks(corrected))


@lru_cache(maxsize=64)
def from_original(path, key):
    from .grading import _upright, _detect_mark_ink
    image = _upright(path)
    mask,colour,_ = _detect_mark_ink(image)
    return recover(image, mask, colour)[1]


def reconcile(result, page, info, *, legacy=False):
    """Remove old barrel claims and attach a photographed letter to its verified printed stem."""
    from .checked_papers import checked_stem
    if not result or not info:
        return
    groups = result.get('materials') or []
    if legacy:
        for material in groups:
            for row in material.get('items', []):
                if row.get('ids') or row.get('correction') or row.get('mark') in ('错','对'):
                    row.update(mark='看不清', correction='', ids=[], evidence='旧彩笔候选位于试卷外，保留原选。')
        result['note'] = '已从原图排除桌上笔杆，卷上彩笔按题干归属。'
    result.update(desk_ink=info, red_marks=len(info['boxes']))
    for group in groups:
        for row in group.get('items', []):
            if row.get('photographed_title') and row['photographed_title'] != group.get('material'):
                row.pop('photographed_title', None)
                row.pop('photographed_stem', None)
                row.update(mark='看不清', correction='', ids=[], evidence='该彩笔已按印刷题干归到对应篇目。')
    for observed in info['observations']:
        location = checked_stem(page, observed['stem'])
        if not location:
            continue
        n, title = location
        ids = [i for i,box in enumerate(info['boxes'],1) if tuple(box)==tuple(observed['box'])]
        if not ids:
            continue
        # The facing page can also have a question 2. Keep its own readings and
        # put the positive observation under the printed passage that contains the stem.
        owner = next((m for m in groups if m.get('type') == '阅读理解' and m.get('material') == title), None)
        if owner is None:
            owner = dict(type='阅读理解', material=title, items=[], photographed_rows_only=True)
            groups.append(owner)
        existing = [i for i in owner['items'] if str(i.get('number')) == n]
        if len(existing) > 1:
            continue
        if existing:
            row = existing[0]
        else:
            row = dict(number=n, before='', after='', hint='')
            owner['items'].append(row)
        for group in groups:
            for other in group.get('items', []):
                claimed = set(other.get('ids') or ())
                if other is not row and claimed and claimed.issubset(ids):
                    other.update(mark='看不清', correction='', ids=[],
                                 evidence=f'此处彩笔已从原图定位到第{n}题。')
        row.update(student='?', original_uncertain=True, mark='看不清', correction=observed['letter'], ids=ids,
                   photographed_stem=observed['stem'], photographed_title=title,
                   evidence='已从题干旁的独立彩笔笔画读出字母，黑笔与印刷题号重叠。')
        row.pop('correction_unclear',None)
    result['materials'] = groups

