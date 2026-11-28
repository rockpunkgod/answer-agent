"""Bind an insertion blank to its printed number, surrounding prose and shared A–G bank."""
import json
import re
from difflib import SequenceMatcher

from .printed_choices import LABEL, gap_choice_evidence


_WORD = re.compile(r"[a-z]+", re.I | re.ASCII)
_MARK = re.compile(r"(?<![\w./])([1-9]\d?)(?:[.．](?=\s)|(?=\s|[_＿])|(?=[A-G]\b))[ \t]*[_＿]*[ \t]*")
_SECTION = re.compile(r"七选五(?:阅读)?|选项中有两项为多余选项[。.]?")
_HEADER = re.compile(r"^(?:[A-Z][^.!?。]{2,65})[.]?$")


def _words(text):
    return ' '.join(_WORD.findall(re.sub(r'[（(][^()（）]*[\u4e00-\u9fff][^()（）]*[)）]', ' ', text).lower()))


def _bank(text):
    # A cleanly separated letter at the start of a printed row can lose its dot.
    tagged = re.sub(r'(?m)^([A-G]) (?=[A-Z][a-z])', r'\1. ', text)
    printed = gap_choice_evidence([tagged])
    if not printed:
        return None
    labels = list(LABEL.finditer(tagged))
    starts = [i for i in range(len(labels) - 6) if ''.join(m[1] for m in labels[i:i+7]) == 'ABCDEFG']
    if len(starts) != 1:
        return None
    i = starts[0]
    options = dict(line.split('. ', 1) for line in printed.splitlines())
    # gap_choice_evidence quotes the first sentence for checking a label. Here
    # every word matters: keep additional sentences within the same A–F option.
    for j, letter in enumerate('ABCDEF'):
        full = ' '.join(tagged[labels[i+j].end():labels[i+j+1].start()].split())
        if full != options[letter]:
            if re.search(r'[\u4e00-\u9fff]|\d\s*[_＿]|(?<!\w)_{2}', full) or len(full) > 450:
                return None
            options[letter] = full
    last = tagged[labels[i+6].end():].strip()
    # A following exercise can share the photo. A separate continuation of G
    # cannot safely be distinguished from it unless the next section is visible.
    last = re.split(r'\n\s*(?:第[一二三四五六七八九]|[ⅠⅡⅢⅣⅤⅥ]+[.．]|\d+[.、]\s)', last, 1)[0]
    last = ' '.join(last.split())
    if last != options['G']:
        if re.search(r'[\u4e00-\u9fff]', last) or not re.search(r'[.!?]$', last) or len(last) > 450:
            return None
        options['G'] = last
    return tagged[:labels[i].start()], options


def _sections(source, local=False):
    cut = list(_SECTION.finditer(source))
    passage = source[cut[-1].end():] if cut else source
    if local:
        # OCR of a printed blank can join its number to the rule or the next sentence (#241).
        passage = re.sub(r'[_＿]+(?=[1-9]\d?\b)', ' ', passage)
        passage = re.sub(r'(?m)^([1-9]\d?)(?=[A-Z][a-z])', r'\1 ', passage)
    marks = list(_MARK.finditer(passage))
    runs = []
    for i in range(len(marks) - 4):
        group = marks[i:i+5]
        first = int(group[0][1])
        if [int(m[1]) for m in group] == list(range(first, first+5)):
            runs.append(group)
    if local and not runs:
        # Marginal pencil marks can be read as unrelated digits ("3", between
        # printed 37 and 38). Require five unique, successive printed numbers in
        # reading order. A missing/duplicated number still disqualifies the run.
        sequence = [int(m[1]) for m in marks]
        for first in set(sequence):
            expected = range(first, first+5)
            if all(sequence.count(n) == 1 for n in expected):
                indexes = [sequence.index(n) for n in expected]
                if indexes == sorted(indexes):
                    runs.append([marks[i] for i in indexes])
    # A missing blank must never shift the remaining numbers, e.g. the
    # four-blank web variant of the five-blank street-names exercise.
    if len(runs) == 1:
        group = runs[0]
    elif local and len(marks) == 1 and re.fullmatch(r'[\s_A-G]*', passage[:marks[0].start()]):
        # On a continuation page the final printed blank can start at the top,
        # followed by a paragraph and the bank (#79, original photo 1271).
        group = marks
    else:
        return {}
    items = {}
    for j, m in enumerate(group):
        left = passage[group[j-1].end() if j else 0:m.start()].strip()
        right = passage[m.end():group[j+1].start() if j+1<len(group) else len(passage)].strip()
        if len(_words(left).split()) < 2:
            left = ''
        headings = [line.strip() for line in left.splitlines() if not local and _HEADER.fullmatch(line.strip())
                    and 2 <= len(_words(line).split()) <= 8 and not line.strip().endswith(('.', '!', '?'))]
        heading = headings[-1] if headings else ''
        if heading:
            left = left[left.rfind(heading):]
        before = re.split(r'(?<=[.!?])\s+(?=[A-Z])', ' '.join(left.split()))
        after = re.split(r'(?<=[.!?])\s+(?=[A-Z])', ' '.join(right.split()))
        items[m[1]] = (' '.join(before[-2:])[-400:], after[0][:400], heading)
    return items


def printed_gap_boundary(page, following=''):
    """Recognize a printed section heading, five consecutive blanks and their own A–G bank."""
    headers = list(_SECTION.finditer(page))
    if not headers:
        return None
    header = headers[-1]
    source = page[header.end():]
    candidates = [(source, False)]
    if following:
        footer = r'\n\s*[-—−]\s*(\d{1,3})\s*[-—−]\s*$'
        first, second = re.search(footer, source), re.search(footer, following)
        if (first and second and int(second[1]) == int(first[1])+1 and re.match(r'\s*[a-z]', following)
                and re.search(r'[a-zA-Z,]\s*$', source[:first.start()])):
            candidates.append((source[:first.start()] + '\n' + following, True))
    for text, across in candidates:
        if _SECTION.search(text):
            continue
        bank = _bank(text)
        if bank:
            blanks = _sections(bank[0], local=True)
            if len(blanks) == 5:
                return page[:header.start()], set(map(int, blanks)), across
    return None


def _printed_bank(options, pages):
    """All seven sentence starts must appear in the photographed order, with
    independent label and ending evidence. Do not borrow another edition's letters."""
    sequences = [_words(page) for page in pages]
    positions = [0] * len(pages)
    labels = 0
    for letter, sentence in options.items():
        tokens = _words(sentence).split()
        opening = ' '.join(tokens[:min(4, len(tokens))])
        hits, seen_letter = 0, False
        for i, source in enumerate(sequences):
            start = source.find(opening, positions[i])
            if start < 0:
                continue
            window = source[start:start + len(sentence) + 220].split()
            if tokens[-1] not in window:
                continue
            previous = source[:start].rstrip().split()[-1:]
            seen_letter |= previous == [letter.lower()]
            positions[i] = start + len(opening)
            hits += 1
        if not hits:
            return False
        labels += seen_letter
    return labels >= 5


def _located(items, pages):
    # A folded two-page workbook can interleave columns in OCR. Named section
    # headings in the same order provide independent anchors for its five blanks.
    def tokens(text):
        return ' '.join(x for x in _words(text).split() if x not in ('a','an','the'))
    heads = [tokens(h) for _, _, h in items.values() if h]
    heading_match = False
    for page in pages:
        pos = 0
        source = tokens(page)
        if len(set(heads)) < 4:
            break
        for head in heads:
            index = source.find(head, pos)
            if index < 0:
                break
            pos = index + len(head)
        else:
            heading_match = True
            break
    # Without section headings, require a printed number next to words from
    # the same side of every blank. Topic similarity alone cannot locate blanks.
    supported = 0
    for number, (left, right, _) in items.items():
        count = 2 if heading_match else 3
        before, after = _words(left).split()[-count:], _words(right).split()[:count]
        patterns = []
        if len(before) == count:
            patterns.append(r'\b' + r'\W+'.join(before) + r'\W*' + number + r'(?!\d)')
        if len(after) == count:
            patterns.append(r'(?<!\d)' + number + r'\s*[.．A-G_]*\s*' + r'\W+'.join(after) + r'\b')
        if patterns and any(re.search('|'.join(patterns), page, re.I) for page in pages):
            supported += 1
    return supported == len(items) or (heading_match and supported >= 1)


def _shared_edge(first, second, suffix=False):
    """Keep the common wording next to the blank when candidate transcriptions differ."""
    if first == second:
        return first
    parts = first.split()
    other = second.split()
    if suffix:
        parts.reverse()
        other.reverse()
    # One transcription can lose a short leading word, e.g. "To command
    # others' attention" / "Command others' attention". Quote their shared span
    # with an ellipsis; do not silently pick one version or reconstruct a word.
    matching = SequenceMatcher(None, [_words(w) for w in parts], [_words(w) for w in other],
                               autojunk=False).get_matching_blocks()
    match = max((m for m in matching if max(m.a, m.b) <= 1), key=lambda m: m.size, default=None)
    if not match:
        return ''
    kept = parts[match.a:match.a + match.size]
    if len(kept) < 3:
        return ''
    if match.a or match.b:
        kept.insert(0, '…')
    if match.a + match.size < len(parts) or match.b + match.size < len(other):
        kept.append('…')
    return ' '.join(reversed(kept) if suffix else kept)


def _agreed_items(proposals, wanted):
    if not proposals:
        return {}
    baseline, options = proposals[0]
    items = dict(baseline)
    for other, choices in proposals[1:]:
        if set(items) != set(other) or any(_words(v) != _words(choices[k]) for k,v in options.items()):
            return {}
        # An edition may shift an otherwise identical bank by one blank.
        for k, (left, right, head) in items.items():
            old = set(_words(left+' '+right).split())
            new = set(_words(other[k][0]+' '+other[k][1]).split())
            if len(old & new) < .70 * max(len(old), len(new)):
                return {}
            items[k] = (_shared_edge(left, other[k][0], True), _shared_edge(right, other[k][1]), head)
    return {k: dict(stem=f'第{k}空' + (f'（{h}）' if h else ''),
                    passage=(left + ' ____ ' + right).strip(), options=dict(options))
            for k,(left,right,h) in items.items() if (left or right) and (not wanted or k in wanted)}


_TOKEN = re.compile(r"[\u3400-\u9fff]|[^\W\d_\u3400-\u9fff]+|\d+")


def _bank_key(options):
    return tuple(tuple(_TOKEN.findall(options[k].casefold())) for k in 'ABCDEFG')


def _same_bank(printed, reference, witnesses):
    for actual, expected in zip(printed, reference):
        if actual == expected:
            continue
        # OCR can fuse two adjacent words. Accept the spacing only if a second
        # physical reading contains those words together with their neighbours.
        if len(actual) + 1 != len(expected):
            return False
        join = next((i for i in range(len(expected) - 1)
                     if actual == expected[:i] + (expected[i] + expected[i+1],) + expected[i+2:]), None)
        if join is None:
            return False
        starts = range(max(0, join-3), min(join, len(expected)-5) + 1)
        phrases = [' ' + ' '.join(expected[i:i+5]) + ' ' for i in starts]
        if not any(phrase in view for view in witnesses for phrase in phrases):
            return False
    return True


def _edge(printed, reference, before):
    """Quote only uninterrupted words shared immediately next to the printed number."""
    marks = list(_TOKEN.finditer(reference))
    if not marks:
        return ''
    words = [m[0].casefold() for m in marks]
    nearby = reversed(printed) if before else iter(printed)
    length = 0
    for actual, expected in zip(nearby, reversed(words) if before else words):
        if actual != expected or length == 28:
            break
        length += 1
    if length < 4 or (length < 8 and length != len(words)):
        return ''
    if length == len(words):
        return reference
    return '… ' + reference[marks[-length].start():] if before else reference[:marks[length-1].end()] + ' …'


def _column_items(column, references, wanted, witnesses=()):
    """On a cropped/partial page verify each number, both edges, and all seven options."""
    if not column:
        return {}
    passage, options = column
    tokens = _TOKEN.findall(passage.casefold())
    key = _bank_key(options)
    views = [' ' + ' '.join(_TOKEN.findall(text.casefold())) + ' ' for text in witnesses]
    found, ambiguous = {}, set()
    for other, blanks in references:
        if not _same_bank(key, _bank_key(other), views):
            continue
        for n, span in blanks.items():
            if (wanted and n not in wanted) or tokens.count(n) != 1:
                continue
            i = tokens.index(n)
            left = _edge(tokens[:i], span['before'], True)
            right = _edge(tokens[i+1:], span['after'], False)
            if not left or not right or (left.startswith('…') and right.endswith('…')):
                continue
            item = dict(stem=f'第{n}空', passage=left + ' ____ ' + right, options=other.copy())
            if n in found and found[n] != item:
                ambiguous.add(n)
            found[n] = item
    return {n: v for n, v in found.items() if n not in ambiguous}


def gap_items(payload, task, numbers):
    """Return {printed_number: {stem, passage, options}} only for a located five-blank exercise."""
    if (task or {}).get('type') != '七选五':
        return {}
    selected = set(task.get('images') or [])
    wanted = {str(n) for n in (numbers or [])}
    from .gap_transcripts import from_photos
    photos = [p for p in payload.get('image_catalog') or [] if p.get('image_number') in selected]
    prior = task.get('_gap_photo_print')
    if prior and set(prior[0]) == selected:
        reviewed = prior[1]
        if reviewed and wanted:
            reviewed = {n: v for n, v in reviewed.items() if n in wanted} or None
    else:
        reviewed = from_photos(photos, wanted) if photos and {p['image_number'] for p in photos} == selected else None
    if reviewed == {}:
        return {}
    if reviewed and ((wanted and wanted <= reviewed.keys()) or len(reviewed) == 5):
        return reviewed
    result = payload.get('search_result') or {}
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            result = {}
    from .search import candidates_for, task_references
    references = task_references(payload, task)
    proposals, reference_rows = [], {}
    for photo in photos:
        n = photo.get('image_number')
        originals = [photo.get('text') or '']
        originals.extend(p['text'] for p in payload.get('cleaned_images') or [] if p.get('image') == n and p.get('text'))
        # Test one source per exercise. Do not concatenate similar photos from
        # different editions, or splice one version's option bank onto another.
        texts = list(originals)
        texts.extend(r['text'] for r in references if r.get('image') == n and r.get('text'))
        texts.extend(c['text'] for im in result.get('images', []) if im.get('image') == n
                     for c in candidates_for(im, task) if isinstance(c, dict) and c.get('text'))
        for text in dict.fromkeys(texts):
            bank = _bank(text)
            if not bank:
                continue
            source, options = bank
            items = _sections(source, local=text in originals)
            if text not in originals and len(items) == 5:
                reference_rows.setdefault(n, []).append((options, {num: dict(before=l, after=r)
                                                        for num, (l, r, _) in items.items()}))
            if not items or (text not in originals and (not _printed_bank(options, originals) or not _located(items, originals))):
                continue
            proposals.append((items, options))
    found = _agreed_items(proposals, wanted)
    if found:
        return {**found, **(reviewed or {})}
    from .paper_context import gap_observations
    from .gap_transcripts import transcriptions
    originals, partial = [], {}
    for photo in photos:
        page, column = gap_observations(photo.get('image_path'))
        # With multiple photos, the same blank numbers may belong to different
        # exercises. A multi-page transcription requires the complete file match.
        if column and len(photos) == 1:
            references = [*reference_rows.get(photo['image_number'], []), *transcriptions()]
            views = [photo.get('text') or '']
            views.extend(c['text'] for c in payload.get('cleaned_images') or []
                         if c.get('image') == photo['image_number'] and c.get('text'))
            partial = _column_items(column, references, wanted, views)
        bank = _bank(page)
        if bank:
            source, options = bank
            items = _sections(source, local=True)
            if items:
                originals.append((items, options))
    return {**_agreed_items(originals, wanted), **partial, **(reviewed or {})}
