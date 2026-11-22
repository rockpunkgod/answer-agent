"""Extract local grammar-blank evidence without using the proposed answer."""
import re
from collections import defaultdict

NUMBER = re.compile(r'(?<![A-Za-z0-9])(\d{1,3})(?![A-Za-z0-9])')
WORD = r"[A-Za-z]+(?:['’-][A-Za-z]+)*"
HINT = re.compile(r'^\s*[._．:：]*\s*[（(]\s*(' + WORD + r')\s*[)）]')
LEFT = re.compile(r'(' + WORD + r'(?:[ \t\n,]+' + WORD + r'){0,6})[ \t_]*$')
RIGHT = re.compile(r'^[ \t_]*(' + WORD + r'(?:[ \t\n,]+' + WORD + r'){0,6})')


def _page_evidence(text, wanted):
    marks = list(NUMBER.finditer(text))
    explicit = [bool(HINT.match(text[m.end():]) or re.search(r'_+\s*$', text[:m.start()])
                     or re.match(r'\s*_+', text[m.end():])) for m in marks]
    for i, mark in enumerate(marks):
        n = mark[1]
        if n not in wanted:
            continue
        start, end = mark.span()
        if not explicit[i]:
            # Plain digits can be a year, a quantity or an answer-list number.
            # Require an adjacent numbered blank with a printed hint/underline.
            neighbours = [j for j in (i - 1, i + 1) if 0 <= j < len(marks)]
            if not any(explicit[j] and int(marks[j][1]) - int(n) == j - i
                       and abs(marks[j].start() - start) <= 360 for j in neighbours):
                continue
        left_edge = max(0, start - 110, marks[i - 1].end() if i else 0)
        right_edge = min(len(text), end + 110, marks[i + 1].start() if i + 1 < len(marks) else len(text))
        left, right = text[left_edge:start], text[end:right_edge]
        hint = HINT.match(right)
        if hint:
            right = right[hint.end():]
        if re.match(r'^[.．、)）]\s*(?:What|How|Which|Why|When|Where)\b', right, re.I):
            continue
        before, after = LEFT.search(left), RIGHT.match(right)
        if not after or (not before and not re.search(r'[.!?。]\s*_*\s*$', left) and left.strip(' _\t\r\n')):
            continue
        before = ' '.join(before[1].split()) if before else ''
        after = ' '.join(after[1].split())
        if len(re.findall(WORD, before + ' ' + after)) < 4 or len(before + after) < 19:
            continue
        yield n, dict(before=before, after=after, hint=hint[1] if hint else '')


def _overlaps(a, b):
    """Require local agreement at both edges where both readings have words."""
    for side in ('before', 'after'):
        first, other = (re.findall(WORD, item[side].lower()) for item in (a, b))
        if bool(first) != bool(other):
            return False
        if side == 'before':
            first.reverse()
            other.reverse()
        common = min(3, len(first), len(other))
        if first[:common] != other[:common]:
            return False
    return not (a['hint'] and b['hint'] and a['hint'].lower() != b['hint'].lower())


def grammar_blank_evidence(catalog, cleaned, images, numbers):
    """Return the OCR text beside each uniquely located target on the selected photos.

    Treat the returned words as OCR, including any spelling slips. Missing keys
    mean the text could not independently locate a blank. Never interpolate
    numbers, fill in a word, or choose a reading by the model's proposed answer.
    """
    selected = set(images or ())
    if isinstance(numbers, (str, int)):
        numbers = [numbers]
    wanted = {str(n) for n in numbers or () if str(n).isdigit()}
    if not wanted or not selected:
        return {}
    hits = defaultdict(list)
    sources = [(p.get('image_number'), p.get('text')) for p in catalog or ()]
    sources.extend((p.get('image'), p.get('text')) for p in cleaned or ())
    for image, text in sources:
        if image not in selected or not text:
            continue
        for n, item in _page_evidence(text, wanted):
            hits[n].append(dict(item, image=image))
    return {n: items[-1] for n, items in hits.items()
            if all(_overlaps(item, other) for i, item in enumerate(items) for other in items[i + 1:])}

# A section must name its own blank before any quotation counts as a claim.
SECTION = re.compile(r'^[\s*#【（(]*(?:先看|再看|接着看|最后看|来看|回到)?\s*第?\s*'
                     r'(\d{1,3})(?=空|题|[、，。.,:：)）\s]|看|先|这里)')
QUOTE = re.compile(r'空([前后])(?:的(?:原文|原句|词组))?(?:是|为|紧跟着?的是|紧接着?的是)'
                   r'\s*[:：]?\s*["“‘「]?(' + WORD + r'(?:[ \t]+' + WORD + r'){0,15})')
COMMON = frozenset('that this these those have having been were will would could should must with '
                   'into onto from than their them they your there when which where what only more also'.split())


def _phrase_here(phrase, excerpt):
    """Find multiple distinctive words of a short quotation in their printed order."""
    def terms(s):
        return [w.lower() for w in re.findall(WORD, s) if len(w) >= 4 and w.lower() not in COMMON]

    def matches(a, b):
        short, long = sorted((a, b), key=len)
        return a == b or (len(short) >= 4 and long.startswith(short) and len(short) * 3 >= len(long) * 2)

    claim, printed = terms(phrase), terms(excerpt)
    if len(set(claim)) < 2 or len(printed) < 2:
        return False
    for pos, word in enumerate(printed):
        if not matches(claim[0], word):
            continue
        count, length, last = 1, len(word), pos
        for target in claim[1:]:
            hit = next((j for j in range(last + 1, min(last + 4, len(printed))) if matches(target, printed[j])), None)
            if hit is None:
                break
            count, length, last = count + 1, length + min(len(target), len(printed[hit])), hit
        if count >= 2 and count * 3 >= len(claim) * 2 and length >= 10:
            return True
    return False


def grammar_quote_conflicts(body, anchors):
    """Report explicit nearby-word claims found beside a different printed blank.

    Ordinary explanations, vocabulary examples and shared single words do not
    identify a blank. Neighbouring blanks can share the same short sentence.
    """
    found = {}
    for paragraph in (body or '').splitlines():
        heading = SECTION.match(paragraph)
        if not heading:
            continue
        n = heading[1]
        for match in QUOTE.finditer(paragraph):
            prefix = paragraph[heading.end():match.start()]
            mentioned = re.findall(r'第?\s*(\d{1,3})\s*[空题]', prefix)
            if mentioned and mentioned[-1] != n:
                continue
            if re.search(r'(?:误以为|误认为|错以为|假设|不能说|有人说)(?:这个|这道题的)?\s*$', prefix):
                continue
            side = 'before' if match[1] == '前' else 'after'
            quote = match[2]
            if _phrase_here(quote, (anchors.get(n) or {}).get(side, '')):
                continue
            others = [k for k, item in anchors.items() if str(k).isdigit() and abs(int(k) - int(n)) > 1
                      and _phrase_here(quote, item.get(side, ''))]
            if len(others) == 1:
                found[n] = (f'第{n}空的讲解把“{quote}”作为空{match[1]}原文；'
                            f'这段文字出现在第{others[0]}空附近，需按原图核对所问空号。')
                break
    return found
