"""Check location and attribution claims in a reading explanation against its own worksheet."""
import re
from statistics import median

from .segments import task_pages


PARAGRAPH = re.compile(r'(?<!倒数)第([一二三四五六七八九]|[1-9])(?:自然)?段(?:开头|段首|第一句)?[写说是有，：: ]')
QUOTATION = re.compile(r"[A-Za-z]+(?:[-'’][A-Za-z]+)*(?:[ ,.'’\-]+[A-Za-z]+){3,}")
QUESTION = re.compile(r'(?m)^\s*(?:[A-D]\s*)?\d{1,3}\s*[.．、)]\s*(?:What|Why|Which|How|Who|According|In\b)\b', re.I)
TERM = re.compile(r'''(?:word|phrase)\s+["“‘'*]([A-Za-z][A-Za-z -]{1,45})["”’'*]\s+in\s+paragraph\s+([1-9])\b''', re.I)
CLAIMED_SPEAKER = re.compile(r'(?<![A-Za-z])([A-Z][a-z]{2,}(?:[ -][A-Z][a-z]{2,})?)\s*(?:谈的是|指出|表示|解释说|写道|说过|曾说|说[，：:“])')
ATTRIBUTION = re.compile(r'\b([A-Z][a-z]{2,}(?: [A-Z][a-z]{2,})?)\s*(?:,\s*however,\s*)?\b(said|says|argues|notes|explains|points out)\b')


def _words(text):
    return re.findall('[a-z]+', text.casefold())


def _position(words, needle):
    if not needle:
        return None
    hits = [i for i, word in enumerate(words) if word == needle[0] and words[i:i+len(needle)] == needle]
    return hits[0] if len(hits) == 1 else None


def _paper_break(page, number, quote):
    """A printed question fixes its underlined term's paragraph even on a cropped page."""
    passage = QUESTION.split(page, maxsplit=1)[0]
    words = _words(passage)
    qpos = _position(words, quote)
    if qpos is None:
        return ''
    lines = passage.splitlines()
    widths = [len(line.strip()) for line in lines if len(line.strip()) > 30]
    if len(widths) < 4:
        return ''
    width = median(widths)
    # OCR wraps each physical line. A line break alone gives no paragraph number.
    # Report only a possible break after a distinctly shorter, completed sentence.
    boundaries = set()
    end = 0
    for i, line in enumerate(lines[:-1]):
        end += len(_words(line))
        if (re.search(r'''[.!?]["'’”]?$''', line.strip()) and len(line.strip()) < .78 * width
                and re.match(r'^\s*[A-Z][a-z]+\s', lines[i+1])):
            boundaries.add(end)
    for term, printed in TERM.findall(page):
        anchor = _position(words, _words(term))
        if printed == number and anchor is not None and any(min(anchor,qpos) < b <= max(anchor,qpos) for b in boundaries):
            return term
    return ''


def _reference_blocks(text):
    passage = QUESTION.split(text, maxsplit=1)[0]
    blocks = [line.strip() for line in passage.splitlines() if line.strip()]
    while blocks and not _words(blocks[0]):
        blocks.pop(0)  # Some matched papers retain a Chinese date header.
    if len(blocks) >= 3 and all(len(_words(b)) >= 12 for b in blocks):
        return blocks
    return []


def _paragraph_notes(body, pages, references):
    notes = []
    for match in PARAGRAPH.finditer(body):
        tail = re.split(r'[。？！\n]', body[match.end():match.end()+240], maxsplit=1)[0]
        quoted = QUOTATION.search(tail)
        if not quoted or quoted.start() > 18:
            continue
        n = match[1] if match[1].isdigit() else str('一二三四五六七八九'.index(match[1])+1)
        phrase = ' '.join(quoted[0].split()[:7]).strip(',.')
        quote = _words(phrase)
        terms = {term for page in pages if (term := _paper_break(page, n, quote))}
        if len(terms) == 1:
            term = next(iter(terms))
            notes.append(f'原卷题干把“{term}”定位在第{n}段。“{phrase}”与该词之间可能已经换段，讲解标注的段号需核实')
            continue
        found = set()
        for reference in references:
            for i, block in enumerate(_reference_blocks(reference), 1):
                if _position(_words(block), quote) is not None:
                    found.add(i)
        # One reference line can merge two paper paragraphs. A single-block
        # discrepancy alone would flag #120 even after its 3→2 correction.
        if (len(found) == 1 and abs(int(n) - next(iter(found))) >= 2
                and not any(_position(_words(p), quote) is not None for p in pages)):
            notes.append(f'同文资料含“{phrase}”，其分段与讲解所标第{n}段相差至少两段；本卷文字未定位到这句，需按原卷确认段号')
    return notes


def _direct_quote(passage, marker):
    before = re.search(r'''[“"]([^“”"\n]{15,340})[”"]\s*,?\s*$''', passage[:marker.start()])
    after = re.match(r'''\s*[:,]?\s*[“"]([^“”"\n]{15,340})[”"]''', passage[marker.end():])
    match = before or after
    return _words(match[1]) if match else []


def _speaker_notes(body, pages):
    notes = []
    for claim in CLAIMED_SPEAKER.finditer(body):
        name = claim[1].split()[-1]
        authors = set()
        assigned = set()
        following = re.split(r'[。！？\n]', body[claim.end():claim.end()+240], maxsplit=1)[0]
        quote = QUOTATION.search(following)
        probe = _words(quote[0])[:7] if quote and quote.start() < 8 else []
        for page in pages:
            # The question "what does X say?" is not a statement attributed to X.
            passage = re.split(r'(?i)\b(?:what (?:role|can we infer|does)|which of the following)\b', page, maxsplit=1)[0]
            for m in ATTRIBUTION.finditer(passage):
                if m[1] not in {'The', 'They', 'She', 'Who', 'Researchers', 'Scientists', 'Others', 'Some', 'He', 'It'}:
                    authors.add((m[1], m[2]))
                    if probe and _position(_direct_quote(passage, m), probe) is not None:
                        assigned.add(m[1])
        if len(assigned) == 1:
            printed = next(iter(assigned))
            if name.casefold() not in printed.casefold().split():
                notes.append(f'题图把“{" ".join(probe)}”这句署给 {printed}，讲解写作 {name}，需核对是否同一人')
            continue
        if len({a for a, _ in authors}) < 2 or any(name.casefold() in a.casefold().split() for a, _ in authors):
            continue
        cited = '、'.join(f'“{a} {v}”' for a,v in sorted(authors)[:3])
        notes.append(f'讲解将观点归于 {name}。题图可读文字中的署名有{cited}，现有片段无法核实这项归属')
    return notes


def claim_notes(payload, task, body):
    """Advisory claims only. Never infer a correct answer or a paragraph from an OCR line count."""
    if task.get('type') != '阅读理解' or not body:
        return []
    pages = list(dict.fromkeys(task_pages(payload, task)))
    selected = set(task.get('images') or [])
    references = [r['text'] for r in payload.get('references') or [] if r.get('image') in selected and r.get('text')]
    return list(dict.fromkeys(_paragraph_notes(body, pages, references) + _speaker_notes(body, pages)))
