"""Local geometric evidence for the colour marks beside printed reading questions."""
from collections import defaultdict
import re

import numpy as np

from .vision import ocr


_NUMBER = re.compile(r'^\s*[\(\[（]?\s*(\d{1,2})\s*[.．、)]\s*([A-Za-z].*)')
_QUESTION = re.compile(r'(?:what|how|why|which|who|where|according|when)\b', re.I)


def _locations(readings, width, wanted):
    """Use only one printed stem for an item, or a unique cropped digit between its two neighbours."""
    rows = []
    for box, text, score in readings:
        m = _NUMBER.match(text)
        if not m or score < .58:
            continue
        n, tail = int(m[1]), m[2].strip()
        if _QUESTION.match(tail) or (len(re.findall(r'[A-Za-z]+', tail)) >= 4 and
                                    not re.search(r'(?<![A-Za-z])[A-D][.．、]', tail)):
            rows.append((n, box, tail))
    out = {}
    for n in wanted:
        seen = [b for k,b,t in rows if n == k and _QUESTION.match(t)]
        if len(seen) == 1:
            out[n] = seen[0]
    for n in wanted - out.keys():
        if n < 10 or n-1 not in out or n+1 not in out:
            continue
        before, after = out[n-1], out[n+1]
        if abs(before[0]-after[0]) > width*.06:
            continue
        seen = [b for k,b,_ in rows if k == n % 10 and before[1] < b[1] < after[1]
                and abs(b[0]-before[0]) < .06*width]
        if len(seen) == 1:
            out[n] = seen[0]
    return out


def _shape(mask, box):
    """Return a tick's bend, a single rising stroke, or a solid flat colour patch."""
    x0, y0, x1, y1 = box
    ys, xs = np.where(mask[y0:y1, x0:x1])
    if len(xs) < 30:
        return '', None
    width = int(np.ptp(xs)) + 1
    height = int(np.ptp(ys)) + 1
    if width < 14 or height < 4:
        return '', None
    positions = np.linspace(xs.min(), xs.max(), 15)
    bands = [ys[np.abs(xs - x) <= max(1.5, width * .04)] for x in positions]
    if any(len(v) == 0 for v in bands):
        return '', None
    # An adjacent mark can touch the upper edge of the detection box; follow
    # the sustained stroke at the lower edge of the ink.
    curve = np.array([np.percentile(v, 75) for v in bands])
    if width >= height*2.4 and len(xs) >= .66*width*height and np.ptp(curve) <= .32*height:
        return 'patch', None
    spreads = [np.percentile(v, 90) - np.percentile(v, 10) for v in bands]
    if np.count_nonzero(np.array(spreads) > .34*height) > 4 or height < 11:
        return '', None
    bend = int(np.argmax(curve))
    if width > height*.9 and 2 <= bend <= 8:
        before, after = curve[:bend+1], curve[bend:]
        if (before[-1]-before[0] >= max(7,.17*height) and after[0]-after[-1] >= max(8,.22*height)
                and before[0] < before[1] and np.max(-np.diff(before)) < .13*height
                and np.max(np.diff(after)) < .10*height):
            return 'tick', (x0+positions[bend], y0+curve[bend])
    if width > height*1.1 and curve[0]-curve[-1] >= .68*height and np.max(np.diff(curve)) <= max(2., .09*height):
        return 'stroke', None
    return '', None


def _margin_cross(mask, x, y, height):
    """Two actual diagonals crossing inside their strokes, beside a printed number."""
    full_h, full_w = mask.shape
    left, right = max(0, int(x - .15 * full_w)), min(full_w, int(x + .012 * full_w))
    top, bottom = max(0, int(y - 1.8 * height)), min(full_h, int(y + 1.8 * height))
    crossing = _crossing(mask[top:bottom, left:right], height)
    return (left+crossing[0], top+crossing[1]) if crossing else False


def _crossing(part, height):
    import cv2
    if part.size == 0:
        return False
    scale = max(18, int(height * .7))
    lines = cv2.HoughLinesP(part.astype('uint8'), 1, np.pi / 180, max(13, scale // 2),
                            minLineLength=scale, maxLineGap=max(3, int(height * .15)))
    if lines is None:
        return False
    positive, negative = [], []
    for x0, y0, x1, y1 in lines[:, 0]:
        dx, dy = int(x1 - x0), int(y1 - y0)
        if dx and .45 <= abs(dy / dx) <= 6.0:
            slopes = positive if dy / dx > 0 else negative
            slopes.append((x0, y0, dx, dy))
    for ax, ay, dx, dy in positive:
        for bx, by, ex, ey in negative:
            det = dx * ey - dy * ex
            along = ((bx - ax) * ey - (by - ay) * ex) / det
            across = ((bx - ax) * dy - (by - ay) * dx) / det
            if .18 < along < .82 and .18 < across < .82:
                cx, cy = round(ax + along * dx), round(ay + along * dy)
                if part[max(0, cy-2):cy+3, max(0, cx-2):cx+3].any():
                    return cx, cy
    return False


def _option_under_tick(readings, mask, boxes, ids, anchor, below):
    opt = re.compile(r'^([A-D])[.．、]\s*\S')
    choices = {}
    for box, text, score in readings:
        label = opt.match(text.strip())
        if not label or score < .70 or box[1] < anchor[1] or box[3] > below:
            continue
        if label[1] in choices:
            return ''
        choices[label[1]] = box
    if set(choices) != set('ABCD'):
        return ''
    areas = {}
    for letter, (x, y, xe, ye) in choices.items():
        count = 0
        for k in ids:
            x0, y0, x1, y1 = boxes[k-1]
            left, right = max(x, x0), min(xe, x1)
            top, bottom = max(y, y0), min(ye, y1)
            if right > left and bottom > top:
                count += np.count_nonzero(mask[top:bottom, left:right])
        areas[letter] = count
    top, second = sorted(areas, key=areas.get, reverse=True)[:2]
    return top if areas[top] >= 20 and areas[top] >= 4 * max(areas[second], 1) else ''


def _single_choice(crop):
    from PIL import ImageOps
    padded = ImageOps.expand(crop, border=12, fill='white')
    rows = ocr(padded, upright=True)
    if len(rows) == 1 and rows[0][2] >= .95 and re.fullmatch('[A-D]', rows[0][1]):
        return rows[0][1]
    return ''


def _crossed_choice(image, mask, boxes, ids, anchor, below):
    """Read the crossed-out original and the separate correction in their own ink."""
    import cv2
    from PIL import Image
    from .grading import separate

    left, top, _, bottom = anchor
    margin = image.width * .12
    candidates = [boxes[i-1] for i in ids if isinstance(i, int) and 1 <= i <= len(boxes)
                  and left-margin < (boxes[i-1][0]+boxes[i-1][2])/2 < left
                  and boxes[i-1][3] < below]
    found = set()
    for x, y, r, b in candidates:
        w, h = r-x, b-y
        if not top <= (y+b)/2 <= bottom + .5*(bottom-top) or min(w,h) < 20:
            continue
        ink = mask[y:b, x:r]
        yy, xx = np.where(ink)
        if not len(xx) or not np.ptp(xx) or not np.ptp(yy):
            continue
        diagonal = .45 < h/w < 2.2 and np.corrcoef(xx, yy)[0,1] > .90
        if not diagonal and not _crossing(ink, h):
            continue
        area = (max(0, x-round(.35*w)), max(0, y-round(.25*h)),
                min(image.width, left+round(.15*w)), min(below, b+round(.25*h)))
        if area[2] <= area[0] or area[3] <= area[1]:
            continue
        student, _ = separate(image.crop(area), mask[area[1]:area[3], area[0]:area[2]])
        # The strike must actually touch dark writing inside the original glyph.
        gray = np.asarray(image.crop((x,y,r,b)).convert('L'))
        dark = (gray < np.median(gray)-45) & ~ink
        near = cv2.dilate(dark.astype('uint8'), np.ones((7,7), np.uint8))
        if np.count_nonzero((near & ink)[h//5:4*h//5, w//5:4*w//5]) < 10:
            continue
        original = _single_choice(student)
        if not original:
            continue
        for cx, cy, cr, cb in candidates:
            underneath = b <= cy < b+h and abs((cx+cr-x-r)/2) < w
            beside = 0 <= max(cx-r, x-cr) < w and min(b, cb)-max(y, cy) > .5*min(h, cb-cy)
            if not (underneath or beside) or not .45*h < cb-cy < 2*h:
                continue
            # Padded boxes can include a detached speck assigned its own mark ID.
            glyph = mask[cy:cb,cx:cr]
            _, labels, stats, _ = cv2.connectedComponentsWithStats(glyph.astype('uint8'), 8)
            if len(stats) < 2:
                continue
            largest = 1 + int(stats[1:,cv2.CC_STAT_AREA].argmax())
            if stats[largest,cv2.CC_STAT_AREA] >= .95 * glyph.sum():
                glyph = labels == largest
            letter = Image.fromarray((~glyph).astype('uint8') * 255)
            correction = _single_choice(letter)
            if correction and original != correction:
                found.add((original, correction))
    return found.pop() if len(found) == 1 else None


def verify(result, image, mask, colour, boxes):
    """Reconcile physical marks with a graded reading result, preserving unsupported/other pen types."""
    material_items = [i for m in result.get('materials', []) if m.get('type') in ('阅读理解','其他')
                      for i in m.get('items', []) if str(i.get('number','')).isdigit()]
    if (not boxes or not material_items or colour != '红' or result.get('red_marks') != len(boxes)
            or not any(i.get('ids') for i in material_items)):
        return result
    width,height = image.size
    shapes = {i: _shape(mask, b) for i,b in enumerate(boxes,1)}
    # A tick at a printed option can select a correction; only the repeated tick
    # pattern by the question numbers supports a verdict on the entire question.
    by_number = defaultdict(list)
    for item in material_items:
        by_number[int(item['number'])].append(item)
    items = {n: row[0] for n,row in by_number.items() if len(row)==1}
    if not any(shape in ('tick', 'patch') for shape, _ in shapes.values()) and not any(
            len(i.get('ids') or []) >= 2 and not i.get('correction') for i in items.values()):
        return result
    readings = ocr(image, upright=True)
    anchors = _locations(readings, width, set(items))
    ticks = defaultdict(list)
    for n,(x,y,xe,ye) in anchors.items():
        center = (y+ye)/2
        below = min((b[1] for k,b in anchors.items() if k > n and b[1] > center and abs(b[0]-x) <= width*.07),
                    default=center+.15*height)
        for i,(shape,point) in shapes.items():
            if shape != 'tick':
                continue
            bx,by=point
            if x-.13*width <= bx <= x+.035*width and center-.015*height <= by < min(below,center+.095*height):
                ticks[n].append(i)
    warnings = []
    for n,item in items.items():
        ids = item.get('ids') or []
        if (n in anchors and len(ids) >= 2 and not item.get('correction')
                and item.get('mark') in ('对','错','看不清') and not item.get('original_uncertain')):
            loc = anchors[n]
            below = min((b[1] for b in anchors.values() if b[1] > loc[3]
                         and abs(b[0]-loc[0]) < width*.07), default=height)
            # A mark assigned to more than one row cannot establish a correction.
            shared = {k for other in material_items if other is not item for k in other.get('ids') or []}
            paired = _crossed_choice(image, mask, boxes, [k for k in ids if k not in shared], loc, below)
            if paired and item.get('student') in ('', '?', paired[0]):
                original, correction = paired
                item.update(student=original, mark='错', correction=correction, paired_mark_verified=True,
                            evidence=f'题号旁的 {original} 被红笔划掉，旁边另写红笔 {correction}')
                warnings.append(f'第{n}题已按题号和两种笔迹核实原选及订正')
                continue
        if (n in anchors and item.get('mark') == '对' and re.fullmatch('[A-D]',item.get('student') or '') and ids
                and all(shapes.get(k, ('',))[0] == 'tick' for k in ids)):
            loc = anchors[n]
            below = min((b[1] for k,b in anchors.items() if k>n and b[1]>loc[3]),default=height)
            chosen = _option_under_tick(readings,mask,boxes,ids,loc,below)
            if chosen and chosen != item['student']:
                cross = _margin_cross(mask, loc[0], (loc[1] + loc[3]) / 2, loc[3] - loc[1])
                if cross:
                    cx, cy = cross
                    cross_ids = [k for k, (x0, y0, x1, y1) in enumerate(boxes, 1)
                                 if x0 <= cx < x1 and y0 <= cy < y1]
                    item.update(mark='错', correction=chosen, paired_mark_verified=True, ids=sorted(set(ids + cross_ids)),
                                evidence=f'题号旁有红叉，另在本题印刷{chosen}项处打勾')
                    warnings.append(f'第{n}题选项旁的勾原被当成整题正确；已核对学生作答和题旁红叉')
                else:
                    item.update(mark='看不清', correction='', evidence=f'红勾落在{chosen}项，与读到的学生选项不一致')
                    warnings.append(f'第{n}题红勾位于其他选项，本题对错待核')
                continue
        if item.get('mark') in ('错','对') and ids and all(shapes.get(k, ('',))[0] == 'patch' for k in ids):
            ref = anchors.get(n) or anchors.get(n+1)
            if ref and all(boxes[k-1][3] < min(.14*height,ref[1]-.22*height) for k in ids):
                item.update(mark='看不清', correction='', ids=[], student='?',
                            evidence='原编号色块位于试卷上沿，题旁批改与作答未核实')
                warnings.append(f'第{n}题原判记号是照片上沿色块，已撤销判定')
                continue
        if (len(ticks[n]) != 1 or item.get('correction') or
                not any(len(ticks.get(k, [])) == 1 for k in (n-1,n+1))):
            continue
        tick = ticks[n][0]
        if item.get('mark') == '错':
            # A genuine cross or a corrected letter outranks this cue. Only
            # a disconnected, distant rising stroke may lose to a local tick.
            if not ids or not all(shapes.get(k, ('',))[0] == 'stroke'
                                  and boxes[k-1][0] > anchors[n][0]+.06*width for k in ids):
                continue
            warnings.append(f'第{n}题原判叉来自远处单斜线，本题题号旁有与邻题同式的红勾')
        if item.get('mark') != '对':
            item.update(mark='对', correction='', ids=[tick], evidence='题号旁的红勾与邻题同式，已按原图位置核对')
    if warnings:
        result['mark_warnings'] = list(dict.fromkeys([*(result.get('mark_warnings') or []),*warnings]))
    return result
