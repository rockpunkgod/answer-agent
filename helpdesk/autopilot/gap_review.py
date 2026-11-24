"""Check a numbered insertion against its own printed context and shared option bank."""
import re

from .gap_transcripts import checked_reasoning, matched_sheet, printed_items
from .segments import ITEM, PICK, _affirmed, _answer_sections, _choice_conclusions, scoped_choices, split_summary, split_unclear


def prepare(payload, task, wanted):
    selected = set(task.get('images') or ())
    photos = [p for p in payload.get('image_catalog') or () if p.get('image_number') in selected]
    if not selected or {p['image_number'] for p in photos} != selected:
        return {}, {}
    sheet = matched_sheet(photos)
    # Reuse the identity check in the subsequent OCR/semantic pass of this task.
    task['_gap_photo_print'] = (sorted(selected), printed_items(sheet, ()))
    items = printed_items(sheet, wanted) or {}
    return items, checked_reasoning(sheet, items)


def words(text):
    return re.findall(r'[a-z]+', text.lower())


def _contains(haystack, needle):
    return bool(needle) and any(haystack[i:i + len(needle)] == needle for i in range(len(haystack) - len(needle) + 1))


def printed_quote_matches(bank, letter, quote):
    tokens = words(quote)
    if tokens and letter in bank:
        return _contains(words(bank[letter]), tokens)
    return None


def other_printed_row(bank, letter, quote):
    tokens = words(quote)
    if set(bank) != set('ABCDEFG') or len(tokens) < 3 or _contains(words(bank[letter]), tokens):
        return ''
    matches = [k for k, v in bank.items() if _contains(words(v), tokens)]
    return matches[0] if len(matches) == 1 else ''


_ENGLISH = r"""[A-Za-z][A-Za-z’'“”" ,\-]*"""
_OPTION = re.compile(r'(?<![A-Za-z])([A-G])(?![A-Za-z])(?:项|选项)?\s*(?:的(?:原句|原文)?|(?:的)?(?:原句|原文)是)?\s*[.：:“「"]?\s*(' + _ENGLISH + ')')
_NEIGHBOUR = re.compile(r'(空[前后])(?:面|边)?(?:紧跟(?:着)?|(?:紧接(?:着)?的)?(?:这|一|那)?句(?:话)?是|是)\s*[：“「"]?\s*(' + _ENGLISH + ')')
_REVERSED_GIFT = re.compile(
    r'(?<![A-Za-z])(?:G(?:项|选项)?(?:的)?\s*|[Ii]t\s*|它)(?:把(?:送|带)?礼物(?:这件事)?(?:定性为|说成)|'
    r'(?:所指|指(?:代)?(?:的)?(?:是|前面的)?|回指(?:的是)?)(?:前文|前面|前句)?(?:的)?(?:送礼|带礼物|送礼物))'
    r'|(?<![A-Za-z])G(?:项|选项)?\s*(?:说|写的是)?\s*[“"]?Gifts\s*,?\s+in fact\s*,?\s+are\b', re.I)


def _asserts(part, match):
    left = re.split('[。！？；\n]', part[:match.start()])[-1]
    right = re.split('[。！？；\n]', part[match.end():])[0][:90]
    if re.search(r'(?:假设|假如|如果|若把|误以为|不要说|不能说)[^，,]{0,20}$', left):
        return False
    if re.search(r'(?:这种|这样的|这个)(?:解读|理解|说法|解释)(?:是|并)?(?:不对|错误|有误|不成立|不正确)', right):
        return False
    return _affirmed(part, match.start(), match.end())


_ONLY_PRONOUN = re.compile(r'(?<![A-Za-z])([A-G])(?:项|选项)?\s*(?:是)?(?:这?七个选项[里中]|所有选项[里中])?'
                           r'唯一(?:一个)?(?:以|用)(?:人称)?代词开头(?:的(?:选项)?|(?=[，。；！？：\s]|$))')
_WHAT_OF = re.compile(r'What (?:is|was) (the (?:significance|importance|meaning|purpose|role|function) of '
                      r'([a-z-]+(?: [a-z-]+){0,3}))\?', re.I)


def repair_bank_grammar(body, bank):
    """Only affirmative claims contradicted by the complete, photo-verified A–G bank."""
    if set(bank) != set('ABCDEFG') or not body:
        return body
    if _ONLY_PRONOUN.search(body):
        starts = {}
        for letter, choice in sorted(bank.items()):
            first = re.match(r'\s*(I|we|you|they|he|she|it)\b', choice, re.I)
            if first:
                starts[letter] = first[1]

        def correct_unique(match):
            letter = match[1]
            if letter not in starts or len(starts) < 2 or not _asserts(body, match):
                return match[0]
            shared = {}
            for k, word in starts.items():
                if k != letter:
                    shared.setdefault(word, []).append(k)
            others = '，'.join(f'{"、".join(labels)} 以 {word} 开头' for word, labels in shared.items())
            return f'{others}，{letter} 也以人称代词 {starts[letter]} 开头'

        body = _ONLY_PRONOUN.sub(correct_unique, body)

    if '主语' not in body:
        return body
    for letter, choice in bank.items():
        question = _WHAT_OF.fullmatch(choice.strip())
        if not question:
            continue
        phrase, complement = question.groups()
        claim = re.compile(r'(?<![A-Za-z])' + letter + r'(?:项|选项)?\s*(?:的\s*)?'
                           r'(?:(?P<explicit>主语(?:是|为))\s*)?' + re.escape(complement) + r'(?![a-zA-Z])', re.I)

        def correct_subject(match):
            before = re.split(r'[。；！？\n]', body[:match.start()])[-1]
            after = body[match.end():]
            grouped = ('主语' in before and re.match(r'\s*[，、,]\s*[A-G]\s*的', after))
            if not (grouped or match['explicit'] or re.match(r'\s*(?:是|作)(?:本句的?)?主语', after)):
                return match[0]
            if not _asserts(body, match):
                return match[0]
            return match[0][:-len(complement)] + phrase

        body = claim.sub(correct_subject, body)
    return body


def _print_conflicts(part, n, item, items, letter):
    bank = item['options']
    for match in _OPTION.finditer(part):
        other = other_printed_row(bank, match[1], match[2])
        if other and _asserts(part, match):
            yield f'把 {other} 行的原文写成 {match[1]} 行'
    sides = item['passage'].split('____')
    if len(sides) != 2:
        return
    for match in _NEIGHBOUR.finditer(part):
        index = 0 if match[1] == '空前' else 1
        quote, actual = words(match[2]), words(sides[index])
        if len(quote) < 6 or _contains(actual, quote) or not _asserts(part, match):
            continue
        # Only a located different blank, or the very same sentence opening with
        # divergent words, can contradict a claimed verbatim quote. An ordinary
        # paraphrase or a quote elsewhere in the paragraph need not match exactly.
        misplaced = any(_contains(words(side), quote) for j, v in items.items() if j != n
                        for side in v['passage'].split('____'))
        opening = actual[:4] == quote[:4] and actual[:min(len(quote), 9)] != quote[:9]
        if misplaced or (len(actual) >= 6 and opening):
            yield match[1] + '所引英文与本卷实际紧邻横线的句子不符'
    if ('not bringing a gift' in sides[0].lower() and bank[letter].startswith('It is, in fact, the technically correct')):
        for match in _REVERSED_GIFT.finditer(part):
            if _asserts(part, match):
                yield '把 It 回指的不带礼物解释成送礼，或改写了印刷主语'
                break


def misquoted_choices(body, summary, items):
    """A named option cites another row, or changes its subject while copying its distinctive closing words."""
    choices = {n: a for n, a, _ in scoped_choices(summary)}
    result = {}
    for n, parts in _answer_sections(body, choices.keys() & items.keys()).items():
        bank = items[n]['options']
        if set(bank) != set('ABCDEFG') or n not in choices:
            continue
        for part in parts:
            for m in _OPTION.finditer(part):
                if m[1] != choices[n] or not _asserts(part, m):
                    continue
                tokens, printed = words(m[2]), words(bank[m[1]])
                changed = (len(tokens) >= 7 and len(printed) >= 7 and printed[0] != tokens[0]
                           and printed[-5:] == tokens[-5:] and not _contains(printed, tokens))
                if changed or other_printed_row(bank, m[1], m[2]):
                    result[n] = (n, m[1], m[2].strip(), 'visual')
    return result


def conflicts(body, summary, items, reviewed):
    choices = scoped_choices(summary)
    sections = _answer_sections(body, set(reviewed))
    misquoted = misquoted_choices(body, summary, items)
    result = {}
    for n, (expected, reason) in reviewed.items():
        item = items[n]
        rows = [(letter, quote) for key, letter, quote in choices if key == n]
        errors = []
        if n in misquoted:
            errors.append('正文引用与所选字母的印刷原文不符')
        if not rows:
            errors.append('汇总缺这个空')
        for letter, quote in rows:
            if letter != expected:
                errors.append(f'汇总写 {letter}，本空应选 {expected}')
            if words(quote) and not _contains(words(item['options'][letter]), words(quote)):
                errors.append(f'{letter} 行没有所引的选项原文')
        parts = sections.get(n, [])
        explicit = set(_choice_conclusions(parts, (PICK,)))
        if explicit - {expected}:
            errors.append('正文定为 ' + '、'.join(sorted(explicit)))
        for part in parts:
            errors.extend(_print_conflicts(part, n, item, items, expected))
        if errors:
            result[n] = '、'.join(dict.fromkeys(errors)) + f'。{expected}. {item["options"][expected]} {reason}'
    return result


_HEADING = re.compile(r'(?:第\s*(\d{1,3})\s*(?:[空题]|(?=[、和与]\d))|(?:再看|先看|接着看|最后看|再答|^)(\d{1,3})\s*(?:[空题.。、：:]|先看|这里))')


def _owned_paragraphs(body, numbers):
    owner = None
    parts = []
    for p in re.split(r'\n+|(?<=[。！？，；,;])(?=\s*(?:再看|接着看|最后看)?第\s*\d+\s*[空题])', body.strip()):
        if not p.strip():
            continue
        lead = re.split(r'[。！？]', p.strip(), maxsplit=1)[0][:48]
        heading = _HEADING.search(lead)
        if re.search(r'(?:第\s*)?\d+\s*(?:到|至|[-—])\s*\d+\s*[空题]', lead):
            owner = None  # A shared introduction can contain the erroneous option table.
        elif heading:
            owner = heading[1] or heading[2]
        parts.append((owner, p))
    if len(numbers) == 1 and all(n is None or n in numbers for n, _ in parts):
        return [(next(iter(numbers)), p) for n, p in parts]
    return parts


def _corrected_summary(summary, fixes, items, reviewed):
    marks = list(ITEM.finditer(summary or ''))
    seen = set()
    rows = []
    for i, m in enumerate(marks):
        n = m[1]
        if n in fixes:
            if n in seen:
                continue
            letter = reviewed[n][0]
            rows.append(f'{n} {letter} {items[n]["options"][letter]}')
            seen.add(n)
        else:
            end = marks[i+1].start() if i+1 < len(marks) else len(summary)
            rows.append(summary[m.start():end].strip(' ，,；;'))
    for n in sorted(fixes - seen, key=int):
        letter = reviewed[n][0]
        rows.append(f'{n} {letter} {items[n]["options"][letter]}')
    return '，'.join(rows)


def _explanation(n, item, reasoning):
    letter, why = reasoning
    before, after = (s.strip() for s in item['passage'].split('____', 1))
    place = ('空前写的是 ' + before) if before else '这空在段首。'
    if after:
        place += ' 空后紧跟 ' + after
    return f'第{n}空选 {letter}。{place}\n\n{letter}. {item["options"][letter]} {why}'


def checked_draft(service, question_id, row, payload, task, index, total, body, summary, reviewed):
    from .brain import ModelError
    from .segments import followup_summary
    items = task['_gap_print']
    issues = conflicts(body, summary, items, reviewed)
    if not issues:
        return body, summary
    detail = '；'.join(f'第{n}空：{why}' for n, why in issues.items())
    service.store.event('WARN', '七选五原卷定位复核：' + detail, question_id, row['group_name'])
    targets = '、'.join(sorted(issues, key=int))
    revision = dict(task, paper_review=detail, targets=targets, _semantic_items={n: items[n] for n in issues},
                    fixed_answers={int(n): reviewed[n] for n in issues})
    try:
        output = service.brain.answer(payload, task['type'], targets, part=(index, total), task=revision)
    except (ModelError, OSError, ValueError) as error:
        service.store.event('WARN', f'七选五定向重答未完成（{type(error).__name__}）', question_id, row['group_name'])
        output = ''
    new_body, new_summary = split_summary(split_unclear(output)[0])
    new_summary = followup_summary(payload, revision, new_body, new_summary)
    still = conflicts(new_body, new_summary, items, {n: reviewed[n] for n in issues})
    known = set(issues)
    fresh = {}
    for n, p in _owned_paragraphs(new_body, known):
        if n in known and n not in still:
            fresh.setdefault(n, []).append(p)
    fixed = {n: '\n\n'.join(fresh[n]) if n in fresh else _explanation(n, items[n], reviewed[n]) for n in issues}
    original_numbers = {m[1] for m in ITEM.finditer(summary or '')}
    parts, done = [], set()
    for n, p in _owned_paragraphs(body, original_numbers or set(reviewed)):
        if n in fixed:
            if n not in done:
                parts.append(fixed[n])
                done.add(n)
        elif n or not re.search(r'(?<![A-Za-z])[A-G](?![A-Za-z])', p):
            parts.append(p)
    parts.extend(fixed[n] for n in sorted(known - done, key=int))
    restored = sorted(known - fresh.keys(), key=int)
    if restored:
        service.store.event('INFO', '定向重答后采用本卷已核讲解：第' + '、'.join(restored) + '空', question_id, row['group_name'])
    return '\n\n'.join(parts), _corrected_summary(summary, known, items, reviewed)
