"""Bind explicit questions to the photos the student just sent in this work order."""
from collections import defaultdict
from difflib import SequenceMatcher
import json
import re

from .common import question_numbers, quoted_text, settled_numbers


_STEM = re.compile(r"(?<!\d)(\d{1,2})[.．、]\s*((?:Wh(?:at|en|ere|ich|ose|o|y)|How|According|Based|In which|The underlined)\b[^?\n]{3,165})", re.I)
_ROW = re.compile(r"(?<!\d)(\d{1,2})[.．、]\s*A\s*[.．、, ]\s*([^\n]{2,165})")
_LIST = re.compile(r"\s*\d{1,2}(?:\s*[,，、；;]\s*\d{1,2})+\s*[。.]?\s*")
_NAMED = re.compile(r"(?:第\s*(\d{1,2})\s*(?:个(?:题)?|小?题|空)|(?<!\d)(\d{1,2})\s*(?:小?题|个题|个[，,、。？?]|空))")
_STOP = {'what','which','when','about','from','this','that','author','paragraph','does','have','they',
         'these','following','text','question','article','according','main','idea','world','solution',
         'exists','problem','their','this','materials','would','people','could','should'}


def _terms(text):
    return {x.lower() for x in re.findall(r'[A-Za-z]{4,}', text or '')} - _STOP


def _printed(photo):
    text = photo.get('text') or ''
    found = defaultdict(list)
    for m in _STEM.finditer(text):
        stem = m[2].replace('/', ' ').strip()
        tail = text[m.end():m.end()+100]
        if tail.startswith('\n'):
            continuation = re.match(r'\n([^\n?]{1,70})\?', tail)
            if continuation and not re.match(r'[A-D][.．、]|\d+[.．、]', continuation[1].strip()):
                stem += ' ' + continuation[1].strip()
        if len(stem.split()) >= 3:
            found[int(m[1])].append(('阅读理解', stem))
    rows = list(_ROW.finditer(text))
    table = len({m[1] for m in rows}) >= 5
    for m in rows:
        bank = m[2]
        if (table or re.search(r'(?<![A-Za-z])B[.．、]', bank)) and re.search(r'(?<![A-Za-z])(?:C|D)[.．、]', bank):
            found[int(m[1])].append(('完形填空', bank))
    return found


def _requests(parts, by_id):
    group = []
    for part in sorted((p for p in parts if p.get('role') in ('student', None)), key=lambda p: p['id']):
        if part.get('kind') == 'image':
            photo = by_id.get(part['id'])
            if photo:
                group.append(photo)
            continue
        if part.get('kind') != 'text':
            continue
        words = part.get('student_text', part.get('text')) or ''
        photos, group = group, []
        if quoted_text(words):
            continue
        explicit = question_numbers(words) if _LIST.fullmatch(words) else {
            int(a or b) for a,b in _NAMED.findall(words)}
        explicit -= settled_numbers(words)
        if explicit:
            # Text the student explicitly wrote still counts when replying to
            # a photo. A quotation of someone's words has its own binding.
            quote = part.get('quoted') or part.get('quote') or {}
            if isinstance(quote, str):
                try:
                    quote = json.loads(quote)
                except ValueError:
                    quote = {'text': quote}
            if isinstance(quote, dict) and (quote.get('text') or quote.get('question_id')):
                photos = []
            yield part['id'], words, explicit, photos


def _same_print(a, b):
    a, b = (re.sub(r'[^a-z0-9]', '', t.lower()) for t in (a, b))
    return a == b or (min(len(a), len(b)) >= 16 and SequenceMatcher(None, a, b).ratio() >= .92)


def _source(number, group, observations):
    hits = [(p, kind, anchor) for p in group for kind,anchor in observations[p['image_number']].get(number, ())]
    if not hits or len({k for _,k,_ in hits}) != 1:
        return None
    first, kind, anchor = hits[0]
    if any(not _same_print(anchor, text) for _,_,text in hits[1:]):
        return None
    witnesses = {p['image_number'] for p,_,_ in hits}
    images = set(witnesses)
    words = _terms(anchor)
    first_text = first.get('text') or ''
    address = re.search(fr'(?<!\d){number}[.．、]', first_text)
    around = first_text[max(0, address.start()-900):address.end()+160] if address else ''
    related = {w for w in _terms(around) if len(w) >= 5}
    for p in group:
        idx = p['image_number']
        if idx >= min(witnesses):
            continue
        text = p.get('text') or ''
        seen = _terms(text)
        if kind == '阅读理解' and (len(words & seen) >= min(2, max(1, len(words)))
                               or len(related & seen) >= 5 or (words & seen and len(related & seen) >= 2)):
            images.add(idx)
        elif kind == '完形填空' and re.search(r'从每题所给|四个选项中选出', text) and re.search(fr'(?<!\d){number}(?!\d)', text):
            images.add(idx)
    if kind == '完形填空':
        pages = [p for p in group if p['image_number'] in images]
        prose = next((line.strip() for p in pages for line in (p.get('text') or '').splitlines()
                      if len(re.findall(r'\b[a-z]+\b', line, re.I)) >= 8 and not _ROW.search(line)), '')
        title = prose[:115] or '完形填空选项表'
    else:
        title = anchor[:115]
    return kind, title, sorted(images), witnesses


def _companion_pages(stem, witnesses, batches, by_image):
    """A different upload of the same spread can include the opening of the passage."""
    titles = [s for s in re.findall(r'["“]([^"”\n]{10,80})["”]', stem)
              if len(s.split()) >= 3 and len(re.findall(r'\b[A-Z][a-z]+', s)) >= 2]
    if not titles:
        return []

    def words(text):
        return re.findall(r'[a-z]+', text.lower())

    sources = [words(by_image[i].get('text') or '') for i in witnesses]
    found = []
    for _, _, _, group in batches:
        candidates = []
        for pic in group:
            if pic['image_number'] in witnesses:
                continue
            lines = (pic.get('text') or '').splitlines()
            for i, line in enumerate(lines):
                # Match a title in the article itself; a second copy of the question is insufficient.
                if '?' in line or re.search(r'(?:^|\s)(?:\d{1,2}|[A-D])[.．、]', line):
                    continue
                if any(' '.join(words(title)) in ' '.join(words(line)) for title in titles):
                    excerpt = ' '.join(lines[max(0, i-5):i+3])
                    if len(words(excerpt)) >= 20:
                        candidates.append(pic['image_number'])
                    break
        if not candidates:
            continue
        # Require a separate photograph from this upload to overlap the task's
        # printed page. A shared poem title in two independent papers is insufficient.
        for other in group:
            if other['image_number'] in candidates:
                continue
            if other['image_number'] in witnesses:
                found.extend(candidates)
                break
            printed = words(other.get('text') or '')
            if any(sum(b.size for b in SequenceMatcher(None, text, printed, autojunk=False).get_matching_blocks()
                       if b.size >= 8) >= 24 for text in sources):
                found.extend(candidates)
                break
    return sorted(set(found))


def bind_photo_requests(question, tasks, *, missing=None):
    """Reconcile (photo, printed question) pairs; repeated numbers are distinct requests."""
    catalog = {p['id']: p for p in question.get('image_catalog') or [] if p.get('id') and p.get('image_number')}
    requests = list(_requests(question.get('parts') or [], catalog))
    if sum(bool(group) for _,_,_,group in requests) < 2:
        return tasks
    out = [dict(t) for t in tasks]
    by_number = defaultdict(list)
    uncertain = set()
    covered = defaultdict(set)
    added = {}
    sources = defaultdict(set)
    order = {}
    indexed = {p['image_number']: _printed(p) for p in catalog.values()}
    by_image = {p['image_number']: p for p in catalog.values()}
    for message_id, words, numbers, group in requests:
        if not group:
            uncertain.update(numbers)
            continue
        for n in sorted(numbers):
            located = _source(n, group, indexed)
            if not located:
                uncertain.add(n)
                continue
            kind, label, photos, witnesses = located
            by_number[n].append((kind, witnesses))
            homes = [t for t in out if t.get('type') == kind and set(t['images']) & witnesses
                     and (n in question_numbers(t['targets']) or '全部' in t['targets'])]
            home = max(homes, key=lambda t: (len(witnesses & set(t['images'])) / max(1, len(t['images'])),
                                              len(_terms(t.get('material') or '') & _terms(label))), default=None)
            if home is None:
                home = added.get((kind, tuple(sorted(witnesses))))
            if home is None:
                # A resent picture can occur under another catalogue number.
                anchors = indexed[min(witnesses)][n]
                home = next((t for t in out if t.get('type') == kind and n in question_numbers(t['targets'])
                             and any(k == typ and _same_print(a, text) for pic in t['images']
                                     for k,a in indexed.get(pic, {}).get(n, ()) for typ,text in anchors)), None)
            if home is None:
                focus = '' if _LIST.fullmatch(words) else words.strip()[:300]
                home = dict(type=kind, material=label, targets=str(n), images=photos, focus=focus)
                out.append(home)
                added[kind, tuple(sorted(witnesses))] = home
            else:
                previous = question_numbers(home['targets'])
                if previous:
                    home['targets'] = ','.join(map(str, sorted(previous | {n})))
            if kind == '阅读理解':
                earlier = _companion_pages(label, witnesses, requests, by_image)
                if earlier:
                    home['images'] = earlier + [i for i in home['images'] if i not in earlier]
            covered[id(home)].add(n)
            sources[id(home)].add(message_id)
            order.setdefault(id(home), message_id)
    # Remove an inherited number only when every explicit request for it was
    # bound elsewhere and the old selected photos differ. An open-ended request
    # or another unresolved mention of the number may still require both.
    broad = any(re.search(r'所有|全部|整篇|整套|错题|做错的|标记的', p.get('student_text', p.get('text')) or '')
                for p in question.get('parts') or [] if p.get('kind') == 'text')
    if missing is not None:
        for t in sorted(added.values(), key=lambda t: order[id(t)]):
            missing.append(dict(t, request_ids=sorted(sources[id(t)])))
    if broad or (question.get('reading') or {}).get('find_wrong'):
        return out
    result = []
    current_ids = {p['image_number']: mid for mid,p in catalog.items() if p.get('question_id') == question.get('id')}
    for t in out:
        numbers = question_numbers(t['targets'])
        remove = {n for n in numbers if n in by_number and n not in uncertain and n not in covered[id(t)]
                  and t['type'] in ('阅读理解', '完形填空') and t['images']
                  and not any(set(t['images']) & witnesses for k,witnesses in by_number[n] if k == t['type'])}
        if remove and not numbers - remove:
            continue
        position = order.get(id(t), max((current_ids.get(i, 0) for i in t['images']), default=0))
        if remove:
            t = dict(t, targets=','.join(map(str, sorted(numbers - remove))))
        result.append((position,t))
    if added:
        result.sort(key=lambda pair: pair[0])
    return [task for _, task in result] or tasks
