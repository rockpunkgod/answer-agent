"""Recover English lines omitted by whole-page OCR on closely spaced or slanted print."""
from functools import lru_cache
from collections import Counter
import logging
from pathlib import Path
import re

from .images import _columns, _load, upright
from .vision import ocr, text_key

log = logging.getLogger('autopilot')
NUMBERED = re.compile(r'^\s*(\d{1,3})\s*[.．、)]\s*(?:[（(][^()（）\n]{1,12}[）)]\s*)?[A-Za-z]', re.M)


def anchored_options(photo, catalog, grading, wanted):
    """Bind unnumbered OCR stems to the photographed row. A repeat photo can supply a covered option."""
    records = [r for r in (grading or {}).get('images', []) if r.get('message_id') == photo.get('id')]
    materials = [m for r in records for m in r.get('materials', []) if m.get('type') == '阅读理解']
    if len(materials) != 1:
        return {}
    def tokens(s):
        return re.findall(r'[a-z0-9]+', s.lower())
    def bank(lines, index):
        result = {}
        for line in lines[index+1:]:
            matches = list(re.finditer(r'(?<![A-Za-z])([A-D])[.．、]\s*(?=[A-Za-z])', line))
            if not matches:
                break
            for i,m in enumerate(matches):
                if m[1] in result:
                    return {}
                result[m[1]] = line[m.end():matches[i+1].start() if i+1<len(matches) else len(line)].strip()
        return result
    def locate(lines, cue):
        return [i for i,line in enumerate(lines) if cue in ' '+' '.join(tokens(line))+' ']
    lines = (photo.get('text') or '').splitlines()
    output = {}
    rows = materials[0].get('items', [])
    counts = Counter(str(r.get('number') or '') for r in rows)
    for row in rows:
        n = str(row.get('number') or '')
        wording = tokens((row.get('before') or '')+' '+(row.get('after') or ''))
        if n not in wanted or counts[n] != 1 or len(wording)<4:
            continue
        cue = ' '+' '.join(wording)+' '
        hits = locate(lines,cue)
        if len(hits)!=1:
            continue
        i, = hits
        stem = re.sub(r'^\s*\d+[.．、]\s*','',lines[i]).strip()
        if len(tokens(stem)) > len(wording)+4:
            continue
        options = bank(lines,i)
        source = None
        if len(options)==3:
            alternatives = {}
            # The same student's rephotographed sheet must contain the same stem, the three
            # already labelled choices, and an independent passage line from the current page.
            for previous in catalog:
                if previous.get('question_id') == photo.get('question_id') or not previous.get('image_path'):
                    continue
                older = (previous.get('text') or '').splitlines()
                prior = locate(older,cue)
                if len(prior)!=1:
                    continue
                candidate = bank(older,prior[0])
                if set(candidate)!=set('ABCD') or any(tokens(candidate[k])!=tokens(v) for k,v in options.items()):
                    continue
                prior_text = ' '+' '.join(tokens(' '.join(older[:prior[0]])))+' '
                if not any(len(tokens(line))>=10 and ' '+' '.join(tokens(line)[:10])+' ' in prior_text for line in lines[:i]):
                    continue
                k, = set(candidate)-set(options)
                alternatives.setdefault(tuple(tokens(candidate[k])),(k,candidate[k],previous['image_number']))
            if len(alternatives)==1:
                k,v,source = next(iter(alternatives.values()))
                options[k]=v
        if set(options)==set('ABCD'):
            output[n]=dict(stem=stem,options=options,repeat_photo=source)
    return output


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
