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


def gap_items(payload, task, numbers):
    """Return {printed_number: {stem, passage, options}} only for a located five-blank exercise."""
    if (task or {}).get('type') != '七选五':
        return {}
    selected = set(task.get('images') or [])
    wanted = {str(n) for n in (numbers or [])}
    result = payload.get('search_result') or {}
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            result = {}
    proposals = []
    for photo in payload.get('image_catalog') or []:
        n = photo.get('image_number')
        if n not in selected:
            continue
        originals = [photo.get('text') or '']
        originals.extend(p['text'] for p in payload.get('cleaned_images') or [] if p.get('image') == n and p.get('text'))
        # Test one source per exercise. Do not concatenate similar photos from
        # different editions, or splice one version's option bank onto another.
        texts = list(originals)
        texts.extend(r['text'] for r in payload.get('references') or [] if r.get('image') == n and r.get('text'))
        texts.extend(c['text'] for im in result.get('images', []) if im.get('image') == n
                     for c in im.get('candidates') or [] if isinstance(c, dict) and c.get('text'))
        for text in dict.fromkeys(texts):
            bank = _bank(text)
            if not bank:
                continue
            source, options = bank
            items = _sections(source, local=text in originals)
            if not items or (text not in originals and (not _printed_bank(options, originals) or not _located(items, originals))):
                continue
            proposals.append((items, options))
    found = _agreed_items(proposals, wanted)
    if found:
        return found
    from .paper_context import gap_page
    originals = []
    for photo in payload.get('image_catalog') or []:
        if photo.get('image_number') not in selected:
            continue
        bank = _bank(gap_page(photo.get('image_path')))
        if bank:
            source, options = bank
            items = _sections(source, local=True)
            if items:
                originals.append((items, options))
    return _agreed_items(originals, wanted)
