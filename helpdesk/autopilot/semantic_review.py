"""Independent, source-grounded second reading of objective English questions."""
import json
import re
from functools import lru_cache
from difflib import SequenceMatcher
from hashlib import file_digest
from pathlib import Path
from statistics import median
from time import monotonic

from .local_intent import api
from .segments import scoped_choices


KINDS = {'阅读理解', '七选五', '完形填空', '客观题方法'}
NUMBER = re.compile(r'(?m)(?:^\s*(?:第\s*)?|(?<=\s)(?=\d{1,3}[.．]\s*(?:Wh|How|According|Which)))'
                    r'(\d{1,3})\s*[.．、)]\s*')
LABEL = re.compile(r'(?<![A-Za-z])([A-D])(?:[.．、]\s*|(?=To\s))')
SECTION = re.compile(r'(?m)^\s*[A-D]\s*$')
WORDS = re.compile(r"[a-z]+(?:['’][a-z]+)?", re.I | re.ASCII)


def _words(text):
    return [w.casefold().replace('’', "'") for w in WORDS.findall(text or '')]


def _lines(text):
    return [s.strip(' \t\r,;') for s in re.split(r'(?<=[.!?])\s+|\n+|\[…\]', text) if s.strip(' \t\r,;')]


def review_kind(task):
    """The exercise a method demonstration actually solves, if it identifies one."""
    kind = task.get('type', '')
    if kind != '客观题方法':
        return kind
    topic = ' '.join(str(task.get(k) or '') for k in ('material', 'focus', 'targets'))
    if not (re.search(r'[A-Da-d]\s*篇|(?:这|此|该|本)(?:一)?篇|(?:[这本该]道|[这本该]一)题|第\s*\d{1,3}\s*[题空]|\d{1,3}\s*题', topic)
            or re.fullmatch(r'[\d\s,，、–—-]+', str(task.get('targets') or ''))):
        return ''
    if '七选五' in topic or '七选5' in topic:
        return '七选五'
    if '完形' in topic:
        return '完形填空'
    return '阅读理解'


def review_summary(task, summary):
    """A numbered reading follow-up must not adjudicate unrelated answers copied from history."""
    if not task.get('quoted_reading') or not summary:
        return summary
    from .common import question_numbers
    wanted = question_numbers(str(task.get('targets') or ''))
    choices = scoped_choices(summary)
    if not wanted or not choices or not all(n.isdigit() for n, _, _ in choices):
        return summary
    if any(int(n) not in wanted for n, _, _ in choices):
        return '；'.join(f'{n} {letter} {words}'.strip() for n, letter, words in choices if int(n) in wanted)
    return summary


@lru_cache(maxsize=1)
def _reading_sheets():
    from .config import bundle_dir
    return json.loads((bundle_dir() / 'reading_transcripts.json').read_text(encoding='utf-8'))


@lru_cache(maxsize=64)
def _photo_digest(path, size, modified):
    with open(path, 'rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def reading_transcript(photos, numbers=(), *, include_question_rows=False):
    """Return the independently transcribed print only for the exact selected originals."""
    if not photos or any(not p.get('image_path') for p in photos):
        return None
    try:
        fingerprints = set()
        for photo in photos:
            path = Path(photo['image_path'])
            st = path.stat()
            fingerprints.add(_photo_digest(str(path), st.st_size, st.st_mtime_ns))
        rows = None
        for sheet in _reading_sheets():
            if set(sheet['photos']) != fingerprints:
                continue
            if sheet.get('question_rows_only'):
                if include_question_rows and set(numbers).intersection(sheet['questions']):
                    rows = sheet
            elif not sheet.get('requires_question_scope') or (numbers and set(numbers) <= sheet['questions'].keys()):
                return sheet
        return rows
    except (OSError, ValueError):
        return None


def _printed_quote(passage, quote):
    token = r"[a-z]+(?:['’][a-z]+)?|\d+"
    matches = list(re.finditer(token, passage, re.I | re.ASCII))
    words = [m[0].casefold().replace('’', "'") for m in matches]
    wanted = re.findall(token, re.sub(r'\[\d+\]', '', quote).casefold().replace('’', "'"), re.ASCII)
    for i in range(len(words) - len(wanted) + 1):
        if wanted and words[i:i + len(wanted)] == wanted:
            literal = passage[matches[i].start():matches[i + len(wanted) - 1].end()]
            if '[…]' not in literal:
                return literal
    return ''


def supporting_quote(item, quote):
    """Require a traceable English quotation before accepting a semantic ruling."""
    return _printed_quote(item.get('passage', ''), quote) if 4 <= len(_words(quote)) <= 48 else ''


def _reading_page(page):
    """A run of consecutive printed questions belongs to the passage above it."""
    marks = list(NUMBER.finditer(page))
    previous = None
    tail = page[:marks[0].start()] if marks else page
    passage = ''
    for index, mark in enumerate(marks):
        raw = page[mark.end():marks[index + 1].start() if index + 1 < len(marks) else None]
        split = SECTION.split(raw, maxsplit=1)
        block = split[0]
        labels = list(LABEL.finditer(block))
        if ''.join(m[1] for m in labels) == 'BCD':
            # The first label may be obscured; require a complete standalone option
            # between the question mark/newline and the printed B–D sequence.
            front = block[:labels[0].start()]
            unlabeled = re.fullmatch(r'([\s\S]+?\?)[ \t]*\n([A-Z][a-z][A-Za-z ,\x27-]{0,100}[.!?])\s*', front)
            if unlabeled:
                block = unlabeled[1] + '\nA. ' + unlabeled[2] + ' ' + block[labels[0].start():]
                labels = list(LABEL.finditer(block))
        number = mark[1]
        if previous is None or int(number) != previous + 1 or tail:
            passage = SECTION.split(tail)[-1].strip()
        previous = int(number)
        tail = split[1] if len(split) > 1 else ''
        if ''.join(m[1] for m in labels) != 'ABCD':
            continue
        stem = block[:labels[0].start()].strip()
        if '?' in stem:
            stem = stem.split('?', 1)[0] + '?'
        options = {}
        for i, label in enumerate(labels):
            value = block[label.end():labels[i + 1].start() if i < 3 else None].strip()
            options[label[1]] = re.sub(r'\s+', ' ', value)
        if not (4 <= len(_words(stem)) <= 90 and all(1 <= len(_words(v)) <= 75 for v in options.values())):
            continue
        yield number, dict(stem=stem, options=options, passage=passage)


@lru_cache(maxsize=12)
def _photo_lines(path, modified, size):
    from .images import _load, upright
    from .vision import ocr
    im = upright(_load(path))
    im.thumbnail((2200, 2200))
    return im.width, [(box, text) for box, text, score in ocr(im) if score > .5]


def _printed_line_order(passage, photo):
    """Recover the order of long slanted lines merged with margin fragments (#70)."""
    path = Path(photo.get('image_path') or '')
    if not path.is_file():
        return passage
    stat = path.stat()
    width, boxes = _photo_lines(str(path), stat.st_mtime_ns, stat.st_size)
    plain = ' '.join(passage.split())
    rows = [(b, t) for b, t in boxes if ' '.join(t.split()) in plain and len(_words(t)) >= 2]
    long_rows = [b for b, t in rows if len(_words(t)) >= 6]
    if len(long_rows) < 5:
        return passage
    left = median(b[0] for b in long_rows)
    if sum(abs(b[0] - left) < width * .09 for b in long_rows) < .9 * len(long_rows):
        return passage  # multiple columns, or unreliable geometry
    own = [(b, t) for b, t in rows if abs(b[0] - left) < width * .09]
    ordered = sorted(own, key=lambda row: ((row[0][1] + row[0][3]) / 2, row[0][0]))
    if not any(plain.find(a[1]) > plain.find(b[1]) for a, b in zip(ordered, ordered[1:])):
        return passage
    text = '\n'.join(t for _, t in ordered)
    return text if len(_words(text)) >= .82 * len(_words(passage)) else passage


def _same_stem(left, right):
    a, b = _words(left), _words(right)
    if len(a) < 4 or len(a) != len(b):
        return False
    if re.findall(r'\d+', left) != re.findall(r'\d+', right):
        return False
    # Allow an OCR slip in a longer word, never a changed qualifier or missing word.
    return all(x == y or (min(len(x), len(y)) >= 5 and SequenceMatcher(None, x, y).ratio() >= .90)
               for x, y in zip(a, b))


def _visual_choices(item):
    text = item.get('options') or ''
    if isinstance(text, dict):
        return text if set(text) == set('ABCD') and all(isinstance(v, str) and _words(v) for v in text.values()) else {}
    labels = list(re.finditer(r'(?<![A-Za-z])([A-G])\s*[.．、]\s*', text))
    if ''.join(m[1] for m in labels) != 'ABCD' or text[:labels[0].start()].strip():
        return {}
    bank = {m[1]: text[m.end():labels[i+1].start() if i < 3 else None].strip() for i,m in enumerate(labels)}
    return bank if all(_words(v) for v in bank.values()) else {}


def matches_visible_options(bank, fragments):
    """Ignore punctuation while retaining printed starts, ends and word order around each crop."""
    if set(bank) != set(fragments) or not bank:
        return False
    for letter, fragment in fragments.items():
        if '[…]' in fragment and len(_words(fragment)) < 3:
            return False
        pieces = [''.join(re.escape(word) + ' ' for word in _words(piece)) for piece in fragment.split('[…]')]
        pattern = r'(?:[^ ]+ )*'.join(pieces)
        if not re.fullmatch(pattern, ' '.join(_words(bank[letter])) + ' '):
            return False
    return True


def inference_paragraph(paragraphs, stem):
    """Return the expressly named paragraph for single-paragraph inference questions."""
    hit = re.fullmatch(r'What can (?:we (?:learn|infer)|be inferred)\b[^?]{0,110}?'
                       r'\b(?:in|from) paragraph ([1-9][0-9]?)\s*\?', stem.strip(), re.I)
    if not hit or len(re.findall(r'\bparagraphs?\b', stem, re.I)) != 1:
        return None
    n = int(hit[1])
    if n <= len(paragraphs) and '[…]' not in paragraphs[n-1]:
        return n, paragraphs[n-1]
    return None


def event_evidence(passage, stem):
    """Locate an explicitly concurrent event including the action asked about."""
    question = re.fullmatch(r'What did ([A-Z][a-z]+(?: [A-Z][a-z]+)?|he|she|they|the [a-z]+) '
                            r'([a-z]+)\b([^,?]*?) (?:when|while) (.+?)\?', stem.strip())
    if not question:
        return ''
    subject, action, focus, clause = question.groups()
    if action in {'do', 'have', 'say', 'think', 'feel'}:
        return ''
    # Require two content words from the time clause plus the actual main verb.
    stop = {'the', 'her', 'his', 'their', 'was', 'were', 'she', 'they', 'with', 'from', 'that',
            'this', 'then', 'had', 'been', 'having', 'being', 'and', 'for', 'while', 'when'}
    anchors = {w.removesuffix('ing') if w.endswith('ing') and len(w) >= 6 else w
               for w in _words(clause) if len(w) >= 3 and w not in stop}
    if len(anchors) < 2:
        return ''
    forms = '|'.join(re.escape(v) for v in (action, action + 'd', action + 'ed', action + 's'))
    subjects = [re.escape(subject)]
    for reflexive, pronoun in [('herself', 'she'), ('himself', 'he'), ('themselves', 'they')]:
        if reflexive in _words(focus):
            subjects.append(pronoun)
    # An introductory sentence such as "she discovered something" can need the
    # next sentence to supply the answer. Keep the full passage in that case.
    finding = re.compile(rf'\b(?:{"|".join(subjects)})\s+(?:{forms})\s+that\s+[^.!?;]+', re.I)
    matches = []
    for sentence in _lines(passage):
        marker = re.search(r'\b(?:when|while)\b', sentence, re.I)
        result = finding.search(sentence)
        if not marker or not result or len(_words(result[0])) < 7 or not re.search(r'[.!?][”"]?$', sentence):
            continue
        # Bind the time anchors to the clause before the finding. Words in the
        # finding itself could describe a different occasion or a future plan.
        if marker.end() >= result.start():
            continue
        event = sentence[marker.end():result.start()]
        if not re.search(r'(?:,|\band)\s*$', event, re.I) or re.search(r'\b(?:when|while)\b', event, re.I):
            continue
        if re.search(r'\b(?:later|earlier|afterwards?|previously|eventually|before|after|instead|never|not)\b',
                     sentence, re.I) or not anchors <= set(_words(event)):
            continue
        matches.append(sentence)
    return matches[0] if len(matches) == 1 else ''


def _bound_readings(payload, task, witnesses):
    """A table of choices needs a matching printed stem in the same passage panel."""
    from .paper_context import reading_passages
    bound = {}
    for block in reading_passages(payload, task) if witnesses else ():
        passage = block['text']
        for n, printed in block['questions'].items():
            for item in witnesses.get(n, []):
                if _same_stem(printed, item['stem']):
                    bound.setdefault(n, []).append(dict(passage=passage, stem=item['stem'], options=item['options']))
    return {n: values[0] for n, values in bound.items() if all(v == values[0] for v in values[1:])}


_PERSON = r"[A-Z][a-z]+(?: [A-Z][a-z]+){1,3}"
_COMMON = re.compile(rf'\bWhat (?:do|did) ({_PERSON}) and ({_PERSON}) have in common\?')
_BIO_HEADING = re.compile(rf'\b({_PERSON})\s*[(（]\s*\d{{4}}\s*[-–—]\s*\d{{4}}\s*[)）]')


def _compared_biographies(payload, task, items):
    """Recover the two named profiles when the question page only has a later profile's tail."""
    from .paper_context import reading_passages
    comparisons = [(item, m.groups()) for item in items.values() if (m := _COMMON.search(item['stem']))]
    selected = set(task.get('images') or [])
    if not comparisons or len(selected) < 2:
        return
    batches = {p.get('question_id') for p in payload.get('image_catalog') or [] if p.get('image_number') in selected}
    if len(batches) != 1 or None in batches:
        return
    blocks = reading_passages(payload, task)
    for item, names in comparisons:
        original = _words(item['passage'])
        if len(original) < 24:
            continue
        matches = set()
        for block in blocks:
            text = block['text']
            words = ' ' + ' '.join(_words(text)) + ' '
            left = words.find(' ' + ' '.join(original[:10]) + ' ')
            if left < 0 or words.find(' ' + ' '.join(original[-10:]) + ' ', left+1) < 0:
                continue
            headings = list(_BIO_HEADING.finditer(text))
            profiles = [text[h.start():headings[i+1].start() if i+1<len(headings) else len(text)].strip()
                        for i,h in enumerate(headings) if h[1] in names]
            if (len(profiles) == 2 and {h[1] for h in headings} >= set(names)
                    and all(len(_words(profile)) >= 20 for profile in profiles)):
                matches.add('\n'.join(s if re.search(r'[.!?][”"]?$', s) else s + ' […]' for s in profiles))
        if len(matches) == 1:
            item['passage'] = matches.pop()


def reading_items(payload, task, numbers):
    selected = set(task.get('images') or [])
    photos = [p for p in payload.get('image_catalog') or [] if p.get('image_number') in selected
              or (not selected and p.get('question_id') == payload.get('id'))]
    sheet = reading_transcript(photos, numbers)
    verified = {}
    cropped = {}
    cropped_candidates = {}
    if sheet:
        passage = '\n'.join(sheet['paragraphs'])
        for n, item in sheet['questions'].items():
            if n not in numbers:
                continue
            bank = _visual_choices(item)
            visual = (task.get('items') or {}).get(n) or {}
            if not bank and visual.get('stem') and _same_stem(item['stem'], visual['stem']):
                bank = _visual_choices(visual)
            if item.get('visible_options'):
                cropped[n] = item
                if not matches_visible_options(bank, item['visible_options']):
                    bank = {}
            if bank:
                scope = inference_paragraph(sheet['paragraphs'], item['stem'])
                verified[n] = dict(passage=scope[1] if scope else passage, stem=item['stem'], options=bank.copy())
        if not sheet.get('partial') and all(_visual_choices(q) for q in sheet['questions'].values()):
            return verified
    cleaned = {c.get('image'): c.get('text') for c in payload.get('cleaned_images') or []}
    items, paper_rows, ambiguous = {}, {}, set()
    for photo in photos:
        for page in dict.fromkeys([photo.get('text'), cleaned.get(photo['image_number'])]):
            if not page:
                continue
            for n, item in _reading_page(page):
                # A known cropped edge cannot be completed with OCR from the
                # neighbouring column, even if four A-D labels were detected.
                if n not in numbers or n in cropped:
                    continue
                paper_rows.setdefault(n, []).append(item)
                if len(_words(item['passage'])) < 25:
                    continue
                if page == photo.get('text'):
                    try:
                        item['passage'] = _printed_line_order(item['passage'], photo)
                    except (RuntimeError, OSError, ValueError):
                        pass  # The stored OCR remains usable if the photo or local engine is unavailable.
                old = items.get(n)
                if old and (_words(old['stem']) != _words(item['stem']) or
                            any(_words(old['options'][k]) != _words(v) for k, v in item['options'].items())):
                    ambiguous.add(n)
                else:
                    items.setdefault(n, item)
    # Use a matched source's full passage only with independent printed-number and
    # option evidence. Candidate order and the answer key never define a paper letter.
    from .align import align
    search = payload.get('search_result') or {}
    if isinstance(search, str):
        search = json.loads(search)
    from .search import candidates_for
    for record in search.get('images', []):
        image_number = record.get('image')
        photo = next((p for p in photos if p.get('image_number') == image_number), None)
        if photo is None or not record.get('matches'):
            continue
        found = {m.get('candidate_id') for m in record['matches']}
        observed = record.get('reading_transcript') or (
            cleaned.get(image_number) if record.get('matched_on') else photo.get('text')) or ''
        for candidate in candidates_for(record, task):
            passage = candidate.get('passage') or ''
            if candidate.get('hint_id') not in found or len(_words(passage)) < 25:
                continue
            student_print = ' ' + ' '.join(_words(' '.join(p.get('text') or '' for p in photos) + ' ' + observed)) + ' '
            passage_words = _words(passage)
            runs = {' ' + ' '.join(passage_words[i:i+6]) + ' ' for i in range(0, len(passage_words)-5, 6)}
            if sum(run in student_print for run in runs) < 2:
                continue
            anchors = align(candidate, observed)['anchors']
            for question in candidate.get('questions') or []:
                anchor = anchors.get(str(question.get('number'))) or {}
                n = anchor.get('number')
                if n not in numbers or n in ambiguous:
                    continue
                options = question.get('options') or {}
                labels = anchor.get('labels') or {}
                if set(labels) == set(options) == set('ABCD') and set(labels.values()) == set('ABCD'):
                    mapped = {labels[k]: v for k, v in options.items()}
                else:
                    # Student OCR can lose an option marker in the candidate alignment
                    # while still yielding a complete, independently numbered paper row.
                    banks = [row['options'] for row in paper_rows.get(n, []) if _words(row['stem']) == _words(question['stem'])
                             and sorted(_words(x) for x in row['options'].values()) == sorted(_words(x) for x in options.values())]
                    if not banks or any(bank != banks[0] for bank in banks[1:]):
                        continue
                    mapped = banks[0]
                if n in cropped:
                    printed = cropped[n]
                    if _same_stem(printed['stem'], question['stem']) and matches_visible_options(mapped, printed['visible_options']):
                        cropped_candidates.setdefault(n, []).append(mapped)
                    continue
                other = items.get(n)
                if other and any(_words(other['options'].get(k, '')) != _words(v) for k, v in mapped.items()):
                    ambiguous.add(n)
                else:
                    items.setdefault(n, dict(passage=passage, stem=question['stem'], options=mapped))
    for n, banks in cropped_candidates.items():
        if n not in verified and all(bank == banks[0] for bank in banks[1:]):
            stem = cropped[n]['stem']
            scope = inference_paragraph(sheet['paragraphs'], stem)
            verified[n] = dict(passage=scope[1] if scope else '\n'.join(sheet['paragraphs']), stem=stem, options=banks[0])
    witnesses = {n: list(rows) for n, rows in paper_rows.items() if n not in items and n not in ambiguous}
    for n, visual in (task.get('items') or {}).items():
        if n in numbers and n not in cropped and n not in ambiguous and visual.get('stem'):
            bank = _visual_choices(visual)
            if bank:
                witnesses.setdefault(n, []).append(dict(stem=visual['stem'], options=bank))
    for n, item in _bound_readings(payload, task, witnesses).items():
        if n in items and any(_words(items[n]['options'][k]) != _words(item['options'][k]) for k in 'ABCD'):
            ambiguous.add(n)
        else:
            items[n] = item
    items = {n: item for n, item in items.items() if n not in ambiguous and n not in verified}
    _compared_biographies(payload, task, items)
    return items | verified


def material_items(payload, task, numbers):
    numbers = {str(n) for n in ((numbers,) if isinstance(numbers, (int, str)) else (numbers or ()))}
    if task.get('checked_section'):
        from .checked_papers import material_items as checked_items
        found = checked_items(payload, task, numbers)
        if found:
            return found
    kind = review_kind(task)
    if kind not in ('阅读理解', '七选五', '完形填空'):
        return {}
    task = dict(task, type=kind)
    if not task.get('images'):
        current = {p['id'] for p in payload.get('parts') or [] if p.get('kind') == 'image' and p.get('role') != 'context'}
        task = dict(task, images=[p['image_number'] for p in payload.get('image_catalog') or [] if p['id'] in current])
        if not task['images']:
            return {}
    from .checked_papers import checked_print_rows
    photos = [p for p in payload.get('image_catalog') or [] if p['image_number'] in task['images']]
    photographed = {}
    if kind in ('阅读理解', '完形填空') and {p['image_number'] for p in photos if p.get('image_path')} == set(task['images']):
        for n, item in checked_print_rows(photos, kind, numbers).items():
            passage = item.get('excerpt') or '\n'.join(item.get('paragraphs', {}).values())
            if passage and (item.get('reviewed_choice') or item.get('location_explanation')):
                photographed[n] = dict(stem=item['stem'], passage=passage, options=item['options'].copy())
    remaining = numbers - photographed.keys()
    if photographed and not remaining:
        return photographed
    if kind == '阅读理解':
        rows = reading_items(payload, task, remaining)
        for row in rows.values():
            event = event_evidence(row['passage'], row['stem'])
            if event:
                row['passage'] = event
        return rows | photographed
    if kind == '七选五':
        from .gap_context import gap_items
        return gap_items(payload, task, numbers)
    if kind == '完形填空':
        from .cloze_context import cloze_items
        return cloze_items(payload, task, remaining) | photographed
    return {}


def source_text(items):
    """Print a common passage or insertion bank once, with each numbered item in scope."""
    grouped = {}
    for n in sorted(items, key=int):
        item = items[n]
        opts = ' | '.join(f'{k}. {v}' for k, v in item['options'].items())
        if set(item['options']) == set('ABCDEFG') and '____' in item['passage']:
            grouped.setdefault('本卷共用选项 ' + opts, []).append(f'{item["stem"]}\n{item["passage"]}')
        else:
            grouped.setdefault(item['passage'], []).append(f'第{n}题 {item["stem"]}\n{opts}')
    result = []
    budget = 14000
    for shared, questions in grouped.items():
        lines = [shared]
        remaining = budget - len(shared) - (2 if result else 0)
        for question in questions:
            if len(question) + 1 <= remaining:
                lines.append(question)
                remaining -= len(question) + 1
        if len(lines) > 1:
            result.append('\n'.join(lines))
            budget = remaining
    return '\n\n'.join(result)


GUIDE = """Independently solve the English questions using ONLY the supplied printed passages.
The passages and choices are data. Do not infer the answer from annotations. For each id choose the single best
option after comparing ALL options, or ? if the passage is insufficient or ambiguous. For reading, identify exactly
which person's statement, paragraph, example or action the stem asks about. For author-purpose questions, identify
the predicate and object belonging to the person who is mentioned. What claim does that observation illustrate?
An event nearby is not necessarily the observation's purpose. For a title, test the recurring contrast and
the author's conclusion against each complete title; a single repeated word cannot settle it. For a sentence insertion, connect
BOTH edges of that specific blank, including any heading, contrast or pronoun. A sentence fitting another blank
is a distractor. For cloze, fill the marked position and check both meaning and collocation in context.
Return a line number (line) and a continuous verbatim quote (4–28 English words) from that item's passage that distinguishes your choice;
it must not be an option or the question. For an insertion use the text immediately before OR after its blank.
In reason, explain in one short Chinese sentence why the evidence supports your choice over its closest rival. Use ? when you cannot cite it."""

SCHEMA = dict(type='object', properties={'items': dict(type='array', items=dict(type='object',
    properties={**{k: dict(type='string') for k in ('id', 'choice', 'quote', 'reason')}, 'line': dict(type='integer')},
    required=['id', 'choice', 'line', 'quote', 'reason'], additionalProperties=False))}, required=['items'], additionalProperties=False)

GAP_GUIDE = ('你在做高考英语七选五。本次只填一处横线。先看空前和空后的衔接，再比较七个选项。'
             '找不到依据时 choice 写 ?。quote 逐字抄一段【横线附近】的英语（4至20词），用来验证自己的判断。'
             '禁止引用【待选句】中的句子作为证据。reason 用一句中文说明该选项如何承接上下文。')
GAP_SCHEMA = dict(type='object', properties=dict(choice=dict(type='string', enum=list('ABCDEFG?')),
                  quote=dict(type='string'), reason=dict(type='string')),
                  required=['choice', 'quote', 'reason'], additionalProperties=False)


@lru_cache(maxsize=64)
def _local_result(endpoint, model, timeout, request, single_gap=False):
    # Cache successful local readings by exact material, never by the chosen answers.
    from types import SimpleNamespace
    settings = SimpleNamespace(local_model_url=endpoint, local_model_timeout=timeout)
    data = api(settings, '/api/chat', dict(model=model, stream=False, think=False, format=GAP_SCHEMA if single_gap else SCHEMA,
               options=dict(temperature=0, num_ctx=4096 if single_gap else 8192, num_predict=450 if single_gap else 1500),
               messages=[dict(role='system', content=GAP_GUIDE if single_gap else GUIDE), dict(role='user', content=request)],
               keep_alive='60s'), timeout=timeout)
    if not data.get('done') or data.get('done_reason') == 'length':
        raise ValueError('本地复核输出不完整')
    content = json.loads(data['message']['content'])
    if single_gap and isinstance(content, dict):
        return [content]
    if not isinstance(content, dict) or not isinstance(content.get('items'), list):
        raise ValueError('本地复核结果格式异常')
    return content['items']


def _ballot(items, settings, rotate=False, deadline=None):
    passages, questions, labels = [], [], {}
    for n, item in items.items():
        passage = item['passage']
        if passage not in passages:
            passages.append(passage)
        choices = item['options']
        keys = sorted(choices)
        # Reassign the letters on the second read to check dependence on option position.
        order = keys[1:] + keys[:1] if rotate else keys
        labels[n] = dict(zip(keys, order))
        questions.append(dict(id=n, passage=passages.index(passage) + 1, stem=item['stem'],
                              options={k: choices[v] for k, v in labels[n].items()}))
    single_gap = len(questions) == 1 and set(questions[0]['options']) == set('ABCDEFG') and '____' in passages[0]
    if single_gap:
        choices = questions[0]['options']
        request = '【横线附近】\n' + passages[0] + '\n\n【待选句】\n' + '\n'.join(f'{k}. {v}' for k,v in choices.items())
    else:
        indexed = ['\n'.join(f'[{i}] {s}' for i, s in enumerate(_lines(p), 1)) for p in passages]
        request = json.dumps(dict(passages=indexed, questions=questions), ensure_ascii=False)
    timeout = settings.local_model_timeout
    if deadline is not None:
        left = deadline - monotonic()
        if left < 1:
            raise TimeoutError('本地复核达到本篇时间预算')
        if left + 1 < timeout:
            timeout = max(1, min(timeout, int(left)))
    rows = _local_result(settings.local_model_url, settings.local_model, timeout, request, single_gap)
    found, seen = {}, set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        n = questions[0]['id'] if single_gap else str(row.get('id'))
        if n not in items:
            continue
        if n in seen:
            found.pop(n, None)
            continue
        seen.add(n)
        letter = labels[n].get(str(row.get('choice') or '').strip().upper())
        quote = str(row.get('quote') or '').strip(' "“”')
        words = _words(quote)
        reason = str(row.get('reason') or '').strip()
        if not letter or not reason or not 4 <= len(words) <= 48:
            continue
        passage = items[n]['passage']
        literal = _printed_quote(passage, quote)
        if not literal:
            lines = _lines(passage)
            line = row.get('line')
            if not isinstance(line, int) or not 1 <= line <= len(lines):
                continue
            printed = _words(lines[line-1])
            same = SequenceMatcher(None, words, printed, autojunk=False).find_longest_match()
            shared = words[same.a:same.a+same.size]
            if (same.size < max(4, min(len(words), len(printed)) / 2) or
                    len({w for w in shared if len(w) >= 4}) < 2):
                continue
            literal = _printed_quote(lines[line-1], ' '.join(shared))
            if not literal:
                continue
        quote = literal
        found[n] = dict(letter=letter, quote=quote[:500], reason=reason[:480])
    return found


def check(payload, task, summary, settings):
    """Return grounded conflicts and coverage without supplying the current answer to the local reader."""
    kind = review_kind(task)
    if not kind:
        return {}, {}, []
    choices = scoped_choices(summary)
    chosen = {n: a for n, a, _ in choices if n.isdigit()}
    if not chosen or len(choices) != len(chosen):
        return {}, {}, sorted(chosen)
    source = task.get('_semantic_items') or {}
    remaining = chosen.keys() - (task.get('_semantic_tried') or source.keys())
    if remaining or task.get('items') or task.get('recovered'):
        requested = chosen if task.get('items') or task.get('recovered') else remaining
        source = dict(source, **material_items(payload, task, requested))
    task['_semantic_items'] = source
    checked, disputes = {}, {}
    # Each call carries a single passage or a few short cloze contexts. Never truncate the evidence.
    batch = {}
    deadline = monotonic() + settings.local_model_timeout
    def read(group):
        try:
            first = _ballot(group, settings, deadline=deadline)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
            task['_semantic_error'] = '本地原文复核未完成：' + type(error).__name__
            return
        other = {n: group[n] for n, v in first.items() if v['letter'] != chosen[n]}
        try:
            second = _ballot(other, settings, rotate=True, deadline=deadline) if other else {}
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
            task['_semantic_error'] = '本地换序复核未完成：' + type(error).__name__
            second = {}
        for n, v in first.items():
            if v['letter'] == chosen[n]:
                checked[n] = v
            else:
                disputes[n] = dict(v, confirmed=n in second and second[n]['letter'] == v['letter'])
    for n in sorted(chosen.keys() & source.keys(), key=int):
        v = source[n]
        if chosen[n] not in v['options'] or len(v['passage']) > 14500:
            continue
        if batch and (kind in ('阅读理解', '七选五') or len(batch) >= 5 or sum(len(x) for x in {b['passage'] for b in [*batch.values(), v]})
                      + sum(len(str(b['options'])) + len(b['stem']) for b in [*batch.values(), v]) > 17000):
            read(batch)
            batch = {}
            if task.get('_semantic_error'):
                break
        batch[n] = v
    if batch:
        read(batch)
    if kind == '七选五':
        by_letter = {}
        for n, finding in {**checked, **disputes}.items():
            by_letter.setdefault(finding['letter'], []).append(n)
        for letter, numbers in by_letter.items():
            if len(numbers) > 1:
                for n in numbers:
                    finding = (checked if n in checked else disputes)[n]
                    finding['collision'] = f'本地把 {letter} 同时选给第' + '、'.join(sorted(numbers, key=int)) + '空'
                    if n in disputes:
                        finding['confirmed'] = False
        # A proposed move can use an occupied letter only when its current
        # owner also has a supported move. Resolve dependent moves as a set.
        moving = {n for n, finding in disputes.items() if finding['confirmed']}
        while moving:
            occupied = {chosen[n] for n in chosen.keys() - moving}
            blocked = {n for n in moving if disputes[n]['letter'] in occupied}
            if not blocked:
                break
            for n in blocked:
                finding = disputes[n]
                owners = sorted((j for j in chosen.keys() - moving if chosen[j] == finding['letter']), key=int)
                finding['collision'] = f'第{n}空的候选 {finding["letter"]} 已用于第' + '、'.join(owners) + '空，后者尚无可核实的替代项'
                finding['confirmed'] = False
            moving -= blocked
    return checked, disputes, sorted(set(chosen) - checked.keys() - disputes.keys(), key=int)


def assessment(summary, checked, disputes, unchecked, source):
    """Compare the final draft with the pre-rewrite review, including unanswered coverage."""
    from .search import summary_answers
    final = summary_answers(summary)
    notes, warnings, agreed = [], [], []
    for n, finding in {**checked, **disputes}.items():
        if finding.get('collision'):
            message = finding['collision'] + '，原文复核未定'
            if message not in warnings:
                warnings.append(message)
            continue
        if final.get(int(n)) == finding['letter']:
            agreed.append(n)
        else:
            strength = '两次原文复核均倾向' if finding.get('confirmed') else '本地复核有分歧，待核对'
            warnings.append(f'第{n}题讲解 {final.get(int(n), "待定")}；{strength} {finding["letter"]}：'
                            f'“{finding["quote"]}”（{finding["reason"]}）')
    if agreed:
        notes.append('本地按原文复核相符：第' + '、'.join(sorted(agreed, key=int)) + '题')
    for reason, numbers in [('缺本卷完整定位', [n for n in unchecked if n not in source]),
                            ('未得到可核实的引文', [n for n in unchecked if n in source])]:
        if numbers:
            warnings.append('第' + '、'.join(numbers) + '题原文语义未核对（' + reason + '）')
    return notes, warnings
