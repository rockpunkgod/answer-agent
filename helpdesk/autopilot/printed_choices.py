"""Local checks for an option quotation against the student's printed choices."""
import re
from difflib import SequenceMatcher


LABEL = re.compile(r'(?<![A-Za-z])([A-G])[.．、]\s*')
WORD = re.compile(r"[a-z]+", re.I | re.ASCII)
GAP = re.compile(r'(?<![\w.])\d{1,2}(?=\s|_)\s*(?:_{1,12}\s*)?')


def _tokens(text):
    return WORD.findall(text.lower())


def _prefix(quote, printed):
    """Compare the first quoted words, tolerating single long-word OCR typos."""
    return bool(quote) and len(printed) >= len(quote) and all(
        x == y or min(len(x), len(y)) >= 5 and SequenceMatcher(None, x, y).ratio() >= .84
        for x, y in zip(quote, printed))


def _contains(quote, printed):
    return any(_prefix(quote, printed[i:i+len(quote)]) for i in range(len(printed)-len(quote)+1))


def _banks(page):
    labels = list(LABEL.finditer(page))
    for i, first in enumerate(labels):
        group = labels[i:i + 7]
        if ''.join(m[1] for m in group) != 'ABCDEFG':
            continue
        choices = {}
        for j, marker in enumerate(group):
            end = labels[i+j+1].start() if i+j+1 < len(labels) else len(page)
            chunk = page[marker.end():end]
            # Do not absorb the next exercise or the rest of the worksheet into G.
            sentence = re.split(r'(?<=[.!?。])\s|\n\s*第[一二三四五六七八九]|\n\s*\d+[.、]', chunk, 1)[0]
            sentence = ' '.join(sentence.split()).strip()
            if not 3 <= len(_tokens(sentence)) <= 50 or re.search(r'[\u4e00-\u9fff]', sentence):
                break
            choices[marker[1]] = sentence
        if len(choices) == 7:
            yield choices, page[:first.start()]


def _bank_rows(pages):
    return [row for page in pages for row in _banks(page)]


def split_gap_options(first, following):
    """Join a sentence bank ending at a page footer to its explicitly labeled continuation."""
    headings = list(re.finditer(r'七选五|选项中有两项为多余选项|第二节\s*[（(]\s*共\s*5\s*小题', first))
    if not headings:
        return {}
    section = first[headings[-1].end():]
    beginnings = list(re.finditer(r'(?m)^\s*A[.．、]\s*(?=[A-Z])', section))
    if not beginnings:
        return {}
    foot = re.split(r'\n[ \t]*(?:【|第\s*\d+\s*页|[-—]\s*\d+\s*[-—])', section[beginnings[-1].start():], maxsplit=1)[0]
    top = re.split(r'(?:第[一二三四五六七八九]+(?:部分|节)|阅读下面|读下而)', following.lstrip(), maxsplit=1)[0]
    left, right = list(LABEL.finditer(foot)), list(LABEL.finditer(top))
    prefix = ''.join(m[1] for m in left)
    tail = ''.join(m[1] for m in right)
    rest = 'ABCDEFG'[len(prefix):]
    if (not prefix or not 'ABCDEFG'.startswith(prefix) or not rest or not tail
            or top[:right[0].start()].strip() or tail[0] != rest[0]
            or sorted(tail) != list(rest)):
        return {}
    options = {}
    for text, markers in ((foot, left), (top, right)):
        for i, label in enumerate(markers):
            end = markers[i+1].start() if i+1 < len(markers) else len(text)
            choice = ' '.join(text[label.end():end].split())
            if not re.fullmatch(r'[A-Z][^\u4e00-\u9fff]*[.!?][”’"]?', choice):
                return {}
            options[label[1]] = choice
    return {k: options[k] for k in 'ABCDEFG'}


def bind_gap_options(question, task):
    if task.get('type') != '七选五':
        return task
    by_number = {p.get('image_number'): p for p in question.get('image_catalog', [])}
    selected = task.get('images') or []
    for n in selected:
        if type(n) != int or n+1 in selected:
            continue
        page, following = by_number.get(n, {}), by_number.get(n+1, {})
        if (page.get('question_id') is not None and page['question_id'] == following.get('question_id')
                and split_gap_options(page.get('text') or '', following.get('text') or '')):
            return dict(task, images=list(dict.fromkeys([*selected, n+1])))
    return task


def gap_choice_evidence(pages):
    """Print one unambiguous A–G bank for the first answer prompt, in source order."""
    pages = tuple(pages)
    rows = _bank_rows(pages)
    if not rows:
        return ''
    first = rows[0][0]
    # A single printed row per option gives us both boundaries even if OCR omitted its full stop.
    if any(not re.search(r'[.!?][\"”’]?$', v) for v in first.values()):
        line_bank = r'\r?\n'.join(r'[ \t]*' + k + r'[.．、][ \t]*' + re.escape(v) + r'[ \t]*' for k, v in first.items())
        if not any(re.search(r'(?m)^' + line_bank + r'$', page) for page in pages):
            return ''
    if any(not v[0].isupper()
           or re.search(r'(?<=[A-Za-z])\d|(?<=\d)[A-Za-z]|\s\d{1,2}\s|[a-z][.][A-Za-z]', v)
           for v in first.values()):
        return ''
    if any(any(_tokens(bank[k]) != _tokens(first[k]) for k in first) for bank, _ in rows[1:]):
        return ''
    return '\n'.join(f'{k}. {value}' for k, value in first.items())


def _reading_conflict(quote, letter, pages):
    """An unlabeled first choice immediately followed by explicit B/C/D rows (#48)."""
    # Multiple editions / OCR versions can share an option sentence. An actual
    # observation of the claimed label takes precedence over an inferred slot.
    if any(m[1] == letter and _prefix(quote, _tokens(page[m.end():m.end()+130]))
           for page in pages for m in LABEL.finditer(page)):
        return False
    for page in pages:
        lines = page.splitlines()
        for i, line in enumerate(lines[:-3]):
            if not _prefix(quote, _tokens(line)):
                continue
            options = {}
            for expected, row in zip('BCD', lines[i+1:i+4]):
                markers = list(LABEL.finditer(row))
                if len(markers) != 1 or markers[0][1] != expected:
                    break
                options[expected] = _tokens(row[markers[0].end():])
            if len(options) == 3 and letter in options and len(options[letter]) >= 3:
                if not _prefix(quote[:3], options[letter]):
                    return True
    return False


def option_mismatches(summary, material, *, pages=(), task_type=''):
    """Return (number, letter, quoted text, reason) when the print contradicts the quote.

    A–G options form a shared bank. A sentence from the passage may be on the
    page verbatim without being a selectable answer. For noisy, incomplete OCR,
    only flag a quote actually attached to a printed blank for visual review.
    """
    from .segments import summary_items
    pages = list(dict.fromkeys(p for p in (pages or [material]) if p))
    banks = _bank_rows(pages) if task_type == '七选五' else []
    issues = []
    for number, letter, content in summary_items(summary):
        quote = _tokens(content)
        if not letter or len(quote) < 3:
            continue
        if task_type == '七选五':
            if any(_contains(quote, _tokens(bank[letter])) for bank, _ in banks):
                continue
            if banks:
                if all(any(_prefix(quote, _tokens(v)) for k, v in bank.items() if k != letter)
                       for bank, _ in banks):
                    reason = 'letter'
                elif len(quote) >= 4 and all(_contains(quote, _tokens(text)) for _, text in banks):
                    reason = 'passage_text'
                else:
                    continue
            elif len(quote) >= 4 and any(_prefix(quote, _tokens(page[m.end():m.end()+100]))
                                         for page in pages for m in GAP.finditer(page)):
                reason = 'gap_bank_unverified'
            else:
                continue
        elif task_type == '阅读理解' and len(quote) >= 4 and _reading_conflict(quote, letter, pages):
            reason = 'letter'
        else:
            continue
        issues.append((number, letter, content, reason))
    return issues
