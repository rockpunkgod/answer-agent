"""Align overlapping record viewports by their rendered pixels, independently of message content."""
import cv2
import numpy as np
from PIL import Image


def page_shift(previous, current, expected=None):
    """Downward advancement in pixels; None when a gap or periodic content makes it ambiguous."""
    if previous.size != current.size:
        return None
    width, height = current.size
    if width < 80 or height < 100:
        return None

    def sample(image):
        # Omit the frame and scrollbar. Keep rows at native resolution so a
        # measured displacement can be applied directly to the colour image.
        rgb = np.asarray(image.convert('RGB'))[:, 10:-12]
        return cv2.resize(rgb, (min(160, rgb.shape[1]), height), interpolation=cv2.INTER_AREA)

    old, new = sample(previous), sample(current)
    if np.array_equal(old, new) and (expected is None or expected == 0):
        return 0
    minimum = max(48, height // 5)
    pad = 5
    scores = cv2.matchTemplate(old[pad:], new[pad:minimum], cv2.TM_SQDIFF).ravel()
    hits = []
    for offset in np.flatnonzero(scores <= new[pad:minimum].size * 3.0):
        if expected is not None and abs(offset - expected) > max(2, abs(expected)*0.04):
            continue
        overlap = old[offset+pad:-pad]
        # Plain whitespace or just the straight sides of a tall white photo
        # cannot establish how far the document has moved.
        if np.count_nonzero(np.ptp(overlap, axis=0).max(axis=1) > 12) < 4:
            continue
        delta = np.abs(overlap.astype(np.int16) - new[pad:pad+len(overlap)])
        if delta.mean() <= 0.45 and np.max(delta.mean(axis=(1, 2))) <= 3:
            hits.append(int(offset))
            if len(hits) > 1:
                return None
    return hits[0] if hits else None


def assemble(pages):
    """Splice at interior seams, translating page-local OCR into document coordinates."""
    last_y, last, _ = pages[-1]
    image = Image.new('RGB', (last.width, last_y + last.height))
    rows = []
    start = 0
    for index, (offset, page, local_rows) in enumerate(pages):
        end = offset + page.height
        if index + 1 < len(pages):
            next_start = pages[index+1][0]
            middle = (end + next_start) // 2
            # Avoid cutting through an OCR box (its coordinates can vary a
            # few pixels between independent readings of the same line).
            covered = [(offset+r[0][1]-2, offset+r[0][3]+2) for r in local_rows]
            covered.extend((next_start+r[0][1]-2, next_start+r[0][3]+2) for r in pages[index+1][2])
            choices = range(max(next_start+6, middle-24), min(end-6, middle+25))
            end = max(start, min((y for y in choices if not any(lo <= y <= hi for lo,hi in covered)),
                                 key=lambda y: abs(y-middle), default=middle))
        image.paste(page.crop((0, start-offset, page.width, end-offset)), (0, start))
        for (x, top, right, bottom), text, score in local_rows:
            if start <= offset + (top+bottom)/2 < end:
                rows.append(((x, offset+top, right, offset+bottom), text, score))
        start = end
    return image, rows
