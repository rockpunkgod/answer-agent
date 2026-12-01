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


def unpictured_method_question(question, task):
    if not task or task.get('images') or task.get('type') not in ('阅读理解', '客观题方法'):
        return False
    parts = question.get('parts') or []
    if any(p.get('kind') == 'image' or p.get('quoted') for p in parts if p.get('role') != 'context'):
        return False
    material = task.get('material') or ''
    return bool(re.search(r'(?:文章|题面|原文|选项)[与和及题面选项原文文章\s]*(?:未提供|未附|没发)', material)
                and re.search(r'主旨词|主题词|主旨题|解题方法', task.get('focus') or ''))


def followup_batch(question):
    """A request for 'the other blanks too' can refer to one unambiguous preceding photo batch."""
    parts = question.get('parts') or []
    if any(p.get('kind') == 'image' or p.get('quoted') or quoted_text(p.get('text') or '') for p in parts):
        return None
    words = ' '.join(p.get('student_text', p.get('text')) or '' for p in parts if p.get('role') == 'student')
    if (not re.search(r'(?:^|[，,。！？?])\s*(?:老师[，,\s]*)?(?:能不能|可以|能|麻烦|请)?'
                      r'(?:帮我|帮忙)?(?:把)?其[他它余]的?\s*(?:空|题)(?:目)?\s*(?:也|都|再)?\s*(?:看看|看一下|讲讲|讲一下|讲解)', words)
            or re.search(r'这篇|这道|这张|那篇|那张|第\s*[一二三四五六七八九\d]|只[讲看问]|除了', words)):
        return None
    photos = {p.get('question_id') for p in question.get('image_catalog') or []}
    previous = (question.get('history') or [])[-1:]
    if len(photos) == 1 and previous and previous[0].get('id') in photos:
        return previous[0]['id']
    return None


_NUMBER_REQUEST = re.compile(
    r'\s*(?:老师[，,\s]*)?(?:还有[，,\s]*)?(?:这篇(?P<kind>阅读理解|阅读|七选五|完形填空|语法填空)?[，,\s]*)?'
    r'(?:请|麻烦)?(?:讲讲|讲一下|讲解|讲|看一下)?\s*(?:我(?:做)?错的)?\s*'
    r'(?P<items>第?\s*\d{1,2}\s*[题空]?(?:\s*[.,，、．和]\s*第?\s*\d{1,2}\s*[题空]?)*)(?:[。！？?!])?\s*')


def numbered_photo_tasks(question, tasks, skip):
    """When each photo batch has one task and an explicit list, keep those exact assignments."""
    photos = {p.get('id'): p['image_number'] for p in question.get('image_catalog') or []
              if p.get('question_id') == question.get('id') and p.get('image_number')}
    assignments, batch = {}, set()
    for part in question.get('parts') or []:
        if part.get('role') == 'context':
            continue
        if part.get('role') not in ('student', None):
            return None
        if part.get('kind') == 'image' and part.get('id') in photos:
            batch.add(photos[part['id']])
            continue
        words = part.get('student_text', part.get('text')) or ''
        if not batch or part.get('kind') != 'text' or part.get('quoted') or part.get('quote') not in (None, '', '{}', {}):
            return None
        match = _NUMBER_REQUEST.fullmatch(words)
        if not match:
            return None
        if re.search(r'[.．]', match['items']) and (not re.search(r'错的|讲|[第题空]', words)
                                                   or re.fullmatch(r'\s*\d+[.．]\d+\s*', match['items'])):
            return None
        matches = [i for i, task in enumerate(tasks) if batch.intersection(task.get('images') or [])]
        if len(matches) != 1:
            return None
        i = matches[0]
        task = tasks[i]
        if i in assignments or set(task['images']) != batch or task['type'] not in ('阅读理解', '七选五', '完形填空', '语法填空'):
            return None
        if match['kind'] and not task['type'].startswith(match['kind']):
            return None
        numbers = {int(n) for n in re.findall(r'\d+', match['items'])}
        planned = question_numbers(task.get('targets') or '')
        if numbers & skip or not numbers <= planned:
            return None
        assignments[i] = task['targets'] if numbers == planned else ','.join(map(str, sorted(numbers)))
        batch = set()
    if batch or not tasks or len(assignments) != len(tasks):
        return None
    return [dict(task, targets=assignments[i]) for i, task in enumerate(tasks)]


def named_only_numbers(question):
    """Resolve a student's closing instruction to explain only the problems they asked about."""
    parts = [p.get('student_text', p.get('text')) or '' for p in question.get('parts') or []
             if p.get('kind') == 'text' and p.get('role') in ('student', None)
             and not p.get('quoted') and not quoted_text(p.get('text'))]
    # WeCom line-wraps the student's text inside words, including “只\n讲”.
    ending = re.sub(r'(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])', '', parts[-1]) if parts else ''
    if not re.search(r'(?:^|[，,。！？!?\n])\s*(?:只|仅)(?:讲|讲解|解释)(?:我)?'
                     r'(?:刚才|前面|上面)?(?:问|提)(?:过|到)?的(?:那几道|这几道)?(?:错)?题[。！!\s]*$', ending):
        return set()
    named = set((question.get('reading') or {}).get('explain') or [])
    return (named | question_numbers(' '.join(parts))) if named else set()


def restrict_named_tasks(tasks, named):
    """A saved broad grading plan can include marked rows outside the student's explicit scope."""
    if not named:
        return tasks
    result = []
    for task in tasks:
        targets = str(task.get('targets') or '')
        if re.fullmatch(r'\d+(?:\s*[,，、]\s*\d+)*', targets):
            planned = question_numbers(targets)
            keep = planned & named
            focus = question_numbers(task.get('focus') or '')
            if keep and keep < planned and keep <= focus and not (focus & (planned - keep)):
                task = dict(task, targets=','.join(map(str, sorted(keep))))
        result.append(task)
    return result


def respect_numbered_questions(question, tasks):
    """Keep the student's own number when a plan guesses an adjacent printed question."""
    parts = [p.get('student_text', p.get('text')) or '' for p in question.get('parts') or []
             if p.get('kind') == 'text' and p.get('role') in ('student', None)
             and not p.get('quoted') and not quoted_text(p.get('text') or '')]
    words = '，'.join(parts)
    contrast = re.compile(r'第?\s*(\d{1,2})\s*(?:题|空)?的?\s*为什么\s*(不选|选)\s*([A-D])', re.I)
    queries = {int(m[1]): m[0] for m in contrast.finditer(words)}
    exhaustively_named = queries and not re.sub(r'[，,、。！？?!\s]', '', contrast.sub('', words))
    correction = re.search(r'(?:需要讲的|要讲的|我问的|我想问的)是\s*第?(\d{1,2})题[，,\s]*不是\s*第?(\d{1,2})题', words)
    if not (exhaustively_named or correction):
        return tasks
    readings = [t for t in tasks if t.get('type') == '阅读理解']
    planned = set().union(*(question_numbers(t.get('targets') or '') for t in tasks))
    swap = None
    if correction:
        swap = (int(correction[2]), int(correction[1]))
    elif len(set(queries) - planned) == len(planned - set(queries)) == 1:
        swap = (next(iter(planned - set(queries))), next(iter(set(queries) - planned)))
    photos = {p['image_number']: p for p in question.get('image_catalog') or [] if p.get('image_number')}
    from .checked_papers import inventoried_reading_numbers
    out = []
    for task in tasks:
        if task not in readings:
            out.append(task)
            continue
        numbers = question_numbers(task.get('targets') or '')
        if swap and swap[0] in numbers and sum(swap[0] in question_numbers(t.get('targets') or '') for t in tasks) == 1:
            numbers = numbers - {swap[0]} | {swap[1]}
            task = dict(task, targets=','.join(map(str, sorted(numbers))), focus='；'.join(
                queries[n] for n in sorted(numbers) if n in queries) or words)
        selected = [photos[i] for i in task.get('images') or [] if i in photos]
        if len(selected) == 1 and (known := inventoried_reading_numbers(selected[0])):
            missing = (numbers & (set(queries) | ({int(correction[1])} if correction else set()))) - known
            if missing:
                # The other photos of this batch may already contain the requested question.
                siblings = [p for p in photos.values() if p.get('question_id') == selected[0].get('question_id') and p != selected[0]]
                for n in sorted(missing.copy()):
                    hits = [p['image_number'] for p in siblings if n in _printed(p)]
                    if hits:
                        missing.discard(n)
                        task = dict(task, images=sorted(set(task['images']) | set(hits)))
                if missing:
                    task = dict(task, unlocated_requests=sorted(missing), visible_reading_numbers=sorted(known))
        out.append(task)
    return out


def bind_marked_tasks(question, tasks, skip, *, whole_batch=None):
    """Keep the verified wrong items from each requested photo and passage in the plan."""
    reading = question.get('reading')
    words = ' '.join(p.get('student_text', p.get('text')) or '' for p in question.get('parts') or []
                     if p.get('kind') == 'text' and p.get('role') in ('student', None)
                     and not quoted_text(p.get('text')))
    requested = (reading.get('find_wrong') if reading is not None else
                 re.search(r'(?:这几道|这几题|这些|所有|全部|哪些)[^。！？?]{0,20}(?:错因|错的|做错|为什么错)', words)
                 and not re.search(r'(?:只讲|只看|只问|不用讲|不需要)', words))
    if whole_batch is None and (not requested or named_only_numbers(question)):
        return tasks
    if whole_batch is None and re.search(r'(?:只|仅)(?:想|要)?(?:看|讲|问)(?:一下)?\s*(?:第?\s*\d|这[一两几]?道|这一?题)', words):
        return tasks
    qid = whole_batch if whole_batch is not None else question.get('id')
    photos = {p['id']: p for p in question.get('image_catalog') or [] if p.get('question_id') == qid}
    planned = [dict(t) for t in tasks]
    from .paper_marks import marked_materials
    graded = {rec['message_id']: rec.get('materials') or [] for rec in
              (question.get('grading') or {}).get('images') or [] if rec.get('status') == 'GRADED'}
    seen, reviewed_titles = set(), {}
    for photo in photos.values():
        source = photos.get(photo.get('crop_source_id')) or photo
        if source['id'] in seen:
            continue
        seen.add(source['id'])
        equivalent = {p['image_number'] for p in photos.values() if p is photo or p is source or
                      source.get('image_path') and p.get('image_path') == source['image_path']}
        reviewed = marked_materials(source)
        if whole_batch is not None and not reviewed:
            continue
        materials = reviewed or graded.get(source['id']) or graded.get(photo['id']) or []
        for mat in materials:
            label = (mat.get('material') or '').strip()
            kind = mat.get('type')
            if not label or kind not in ('语法填空', '完形填空', '阅读理解', '七选五'):
                continue
            wrong = {int(i['number']) for i in mat.get('items') or []
                     if i.get('mark') == '错' and str(i.get('number') or '').isdigit()} - skip
            if not wrong:
                continue
            same_page = [t for t in planned if t.get('type') == kind and equivalent.intersection(t.get('images') or [])]
            def belongs(task, material):
                title = task.get('material') or ''
                return _same_label(title, material['material']) or any(alias.casefold() in title.casefold()
                               for alias in material.get('aliases') or [])
            named = [t for t in same_page if belongs(t, mat)]
            if reviewed and not named:
                # A separately confirmed continuation photo can add marks to a named passage.
                named = [t for t in planned if t.get('type') == kind and reviewed_titles.get(id(t)) == label]
            if len(named) == 1:
                task = named[0]
            elif len(materials) == 1 and len(same_page) == 1:
                task = same_page[0]
            elif same_page and any(not any(belongs(t, m) for m in materials if m.get('material')) for t in same_page):
                continue  # An existing task on this multi-article page has not been identified.
            elif named:
                continue
            else:
                task = dict(type=kind, material=label, targets='', images=[source['image_number']],
                            focus='学生请按本篇卷面标出的错题讲解错因。')
                planned.append(task)
            if reviewed:
                reviewed_titles[id(task)] = label
                if not (task.get('material') or '').strip():
                    task['material'] = label
                if source['image_number'] not in (task.get('images') or []):
                    task['images'] = sorted(set(task.get('images') or []) | {source['image_number']})
            targets = str(task.get('targets') or '')
            if whole_batch is not None:
                task['targets'] = '全部可见题'
                if task.get('focus') == '学生请按本篇卷面标出的错题讲解错因。':
                    task['focus'] = '学生请把同批的其他空也讲解。'
            elif not re.search(r'全部|整篇|所有', targets):
                task['targets'] = ','.join(map(str, sorted(question_numbers(targets) | wrong)))
    return planned


def _same_label(a, b):
    a, b = (re.sub(r'[^a-z0-9\u3400-\u9fff]', '', s.lower()) for s in (a, b))
    return bool(a and b) and (a == b or min(len(a), len(b)) >= 6 and (a in b or b in a))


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
