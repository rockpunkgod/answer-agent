"""Check location and attribution claims in a reading explanation against its own worksheet."""
import re
from statistics import median

from .segments import task_pages
from .reading_source_claims import repair_source_claims


PARAGRAPH = re.compile(r'(?<!倒数)第([一二三四五六七八九]|[1-9])(?:自然)?段(?:开头|段首|第一句)?[写说是有，：: ]')
QUOTATION = re.compile(r"[A-Za-z]+(?:[-'’][A-Za-z]+)*(?:[ ,.'’\-]+[A-Za-z]+){3,}")
QUESTION = re.compile(r'(?m)^\s*(?:[A-D]\s*)?\d{1,3}\s*[.．、)]\s*(?:What|Why|Which|How|Who|According|In\b)\b', re.I)
TERM = re.compile(r'''(?:word|phrase)\s+["“‘'*]([A-Za-z][A-Za-z -]{1,45})["”’'*]\s+in\s+paragraph\s+([1-9])\b''', re.I)
CLAIMED_SPEAKER = re.compile(r'(?<![A-Za-z])([A-Z][a-z]{2,}(?:[ -][A-Z][a-z]{2,})?)\s*(?:谈的是|指出|表示|解释说|写道|说过|曾说|说[，：:“])')
ATTRIBUTION = re.compile(r'\b([A-Z][a-z]{2,}(?: [A-Z][a-z]{2,})?)\s*(?:,\s*however,\s*)?\b(said|says|argues|notes|explains|points out)\b')
WORD_PARAGRAPH = re.compile(r'(?<![A-Za-z])([A-Za-z][A-Za-z-]{3,})\s*(?:只|仅)?(?:抓住了|抓了|出现在|来自|只在|对应)'
                            r'(?:的|于)?(首段|第一段|尾段|末段|最后一段)')
REPEATED_WORD = re.compile(r'(?<![A-Za-z])([A-Za-z][A-Za-z-]{3,})\s*在(首段|第一段|尾段|末段|最后一段)'
                           r'(?:和|与)[^，。；？！\n]{1,150}?(?:跨段重复|反复出现|都出现)(?:出现|了)?')
PRINTED_LOCATION = re.compile(
    r'(?P<opening>(?:(?:全文|文章|原文|首段|第一段)(?:的)?开头(?:的)?(?:第?一句)?|开头(?:的)?第?一句|(?:首段|第一段)(?:的)?第一句))'
    r'|(?P<para>第(?:[一二三四五六七八九]|[1-9])(?:自然)?段|首段|尾段|末段|最后一段)(?:的(?:原文|原句))?'
)
INTRODUCE_QUOTE = re.compile(r'\s*(?:原文)?(?:写的是|写道|写着|提到|引用了|是|为|有|说)?\s*[，：:,]?\s*[“"‘「]?\s*')
NEXT_SENTENCE = re.compile(r'(?:紧接着(?:的)?(?:一|下(?:一)?)句|紧接着下文(?:的)?一句)')
MIXED_CLAIM = re.compile(r'(首段|第一段|尾段|末段|最后一段)(?:写道|说|提到)([\u4e00-\u9fff]{1,16})'
                         r'([A-Za-z]{3,}(?:\s+[A-Za-z]{2,}){1,4})(?=[，。；、\u4e00-\u9fff])')


def _disputed(body, start, end):
    before = body[max(0, start-24):start]
    after = body[end:end+24]
    return (re.search(r'(?:并非|不是|并不是|不在|是不是|是否|难道|误称|误以为|如果|假设|假如)\s*[“"‘]?\s*$', before)
            or re.match(r'''\s*[”"’']?\s*[，,]?\s*(?:这(?:个|种)?(?:说法|判断|定位|表述))?(?:不对|有误|不成立|(?:并)?不准确|是错的|错了)''', after))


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


def _printed_location_notes(paragraphs, body):
    from .semantic_review import supporting_quote
    notes = []
    for location in PRINTED_LOCATION.finditer(body):
        # A question, negation, or a Chinese paraphrase is not a direct attribution.
        tail = body[location.end():location.end()+220]
        quote = QUOTATION.match(tail, INTRODUCE_QUOTE.match(tail).end())
        if not quote or _disputed(body, location.start(), location.end()+quote.end()):
            continue
        phrase = ' '.join(quote[0].split()[:12]).strip(' ,.')
        para = location['para'] or '首段'
        if para in ('尾段', '末段', '最后一段'):
            target = len(paragraphs)
        elif para == '首段':
            target = 1
        else:
            n = para[1]
            target = int(n) if n.isdigit() else '一二三四五六七八九'.index(n) + 1
        if target > len(paragraphs) or '[…]' in paragraphs[target-1]:
            continue
        actual = [i for i, p in enumerate(paragraphs, 1) if supporting_quote({'passage': p}, phrase)]
        if not actual:
            # A photo fold may hide the end of a quote. Locate only a substantial
            # visible prefix ending precisely at the fold, never infer a missing word.
            words = _words(phrase)
            for count in range(len(words)-1, 5, -1):
                if not any(_words(part)[-count:] == words[:count] for p in paragraphs for part in p.split('[…]')[:-1]):
                    continue
                phrase = ' '.join(words[:count])
                actual = [i for i, p in enumerate(paragraphs, 1) if supporting_quote({'passage': p}, phrase)]
                break
        if len(actual) == 1 and target != actual[0]:
            correction = f'这段引文在第{actual[0]}段'
            if location['opening']:
                opening = ' '.join(paragraphs[0].split()[:9]).strip(',.')
                correction += f'，首段开头为“{opening}…”'
            notes.append(f'讲解把“{phrase}”标作{location[0]}。同图核读原文表明{correction}')
    return notes


def _consecutive_quote_notes(paragraphs, body):
    from .semantic_review import supporting_quote
    notes = []
    for marker in NEXT_SENTENCE.finditer(body):
        preceding = re.split(r'[。！？\n]', body[max(0, marker.start()-240):marker.start()])[-1]
        previous = list(QUOTATION.finditer(preceding))
        following = body[marker.end():marker.end()+180]
        next_quote = QUOTATION.match(following, INTRODUCE_QUOTE.match(following).end())
        if not previous or not next_quote or _disputed(body, marker.start(), marker.end()+next_quote.end()):
            continue
        locations = []
        for quote in (previous[-1][0], next_quote[0]):
            hits = [(i, literal) for i, p in enumerate(paragraphs) if (literal := supporting_quote({'passage': p}, quote))]
            if len(hits) == 1 and paragraphs[hits[0][0]].count(hits[0][1]) == 1:
                locations.append(hits[0])
        if len(locations) != 2 or locations[0][0] >= locations[1][0]:
            continue
        (i, first), (j, second) = locations
        intervening = ' '.join([paragraphs[i].split(first)[1], *paragraphs[i+1:j], paragraphs[j].split(second)[0]])
        sentences = re.split(r'''[.?!][”"’']*\s+(?=[A-Z“"])''', intervening.strip())
        if '[…]' in intervening or len(sentences) < 3 or not any(len(_words(s)) >= 5 for s in sentences[1:-1]):
            continue
        witness = sentences[1].strip()
        notes.append(f'讲解说“{second}”紧接“{first}”。原卷两处分别在第{i+1}、{j+1}段，中间还有“{witness}”')
    return notes


def verified_notes(payload, task, body):
    """Only exact, independently transcribed print can contradict a location claim."""
    from .common import question_numbers
    from .fact_review import printed_facts
    from .semantic_review import reading_transcript, review_kind
    if review_kind(task) != '阅读理解' or not body:
        return []
    body = re.sub(r"(?<=[a-zA-Z'’])\r?\n(?=[a-zA-Z])", ' ', body)
    selected = set(task.get('images') or [])
    photos = [p for p in payload.get('image_catalog') or [] if p.get('image_number') in selected]
    numbers = {str(n) for n in question_numbers(str(task.get('targets') or ''))}
    sheet = reading_transcript(photos, numbers)
    if not sheet or not sheet['paragraphs']:
        return []
    paragraphs = sheet['paragraphs']
    notes = printed_facts(paragraphs, body) + _printed_location_notes(paragraphs, body) + _consecutive_quote_notes(paragraphs, body)
    for match in [*WORD_PARAGRAPH.finditer(body), *REPEATED_WORD.finditer(body)]:
        if _disputed(body, match.start(), match.end()):
            continue
        if match.re is REPEATED_WORD:
            before = re.split(r'[。！？\n]', body[:match.start()])[-1]
            after = re.split(r'[，。；！\n]', body[match.end():], maxsplit=1)[0]
            if re.search(r'假如|如果|假设|是否|是不是|上次(?:我)?说|曾说|误以为|不能说|并非|不是说', before) or re.search(r'[？?]|不成立|不准确|不对', after):
                continue
        word, claimed = match.groups()
        target = 1 if claimed in ('首段', '第一段') else len(paragraphs)
        actual = [i for i, para in enumerate(paragraphs, 1) if word.lower() in _words(para)]
        if actual and target not in actual and '[…]' not in paragraphs[target-1]:
            numbers = '、'.join(str(n) for n in actual)
            notes.append(f'讲解把“{word}”指为{claimed}用词。同图核读原文见第{numbers}段，需核对段落依据')
    from .printed_relations import restore
    notes.extend(restore(body, task, sheet)[1])
    return list(dict.fromkeys(notes))


def claim_notes(payload, task, body):
    """Also report uncertain references as advisory, without overriding a correct answer."""
    from .semantic_review import review_kind
    if review_kind(task) != '阅读理解' or not body:
        return []
    pages = list(dict.fromkeys(task_pages(payload, task)))
    selected = set(task.get('images') or [])
    from .search import task_references
    references = [r['text'] for r in task_references(payload, task) if r.get('image') in selected and r.get('text')]
    notes = verified_notes(payload, task, body) + mixed_claims(payload, task, body) + _paragraph_notes(body, pages, references) + _speaker_notes(body, pages)
    return list(dict.fromkeys(notes))


def mixed_claims(payload, task, body):
    """A paraphrase containing an English phrase from another paragraph merits review."""
    from .semantic_review import reading_transcript, review_kind
    matches = list(MIXED_CLAIM.finditer(body))
    if not matches or review_kind(task) != '阅读理解':
        return []
    selected = set(task.get('images') or [])
    sheet = reading_transcript([p for p in payload.get('image_catalog') or [] if p.get('image_number') in selected])
    if not sheet:
        return []
    paragraphs = sheet['paragraphs']
    notes = []
    for match in matches:
        where, bridge, phrase = match.groups()
        if re.search(r'选项|对应|换词|换成|相当于|概括|意思是', bridge) or _disputed(body, match.start(), match.end()):
            continue
        target = 1 if where in ('首段', '第一段') else len(paragraphs)
        actual = [str(i) for i, p in enumerate(paragraphs, 1) if re.search(r'\b' + re.escape(phrase) + r'\b', p, re.I)]
        if actual and str(target) not in actual and '[…]' not in paragraphs[target-1]:
            notes.append(f'讲解把“{phrase}”放在{where}的叙述中。同卷该表达在第{"、".join(actual)}段，请区分本段事实和其他段的措辞。')
    return notes
