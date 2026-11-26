"""Put a matched Zuoyebang original into the order of the student's paper.

The search result is the clean text; the student's photo (local OCR) decides
question numbers, question order and option letters. Every question and option
of the original is located in the OCR by fuzzy text matching, the printed
number / letter just before it is read off the OCR, and the original is
re-ordered and re-labelled accordingly.
"""
from difflib import SequenceMatcher
import re

LETTERS = 'ABCDEFG'


def _normalize(text):
    """Lower-case letters/digits only, with a map back to raw positions."""
    chars, index = [], []
    for position, char in enumerate(text or ''):
        lowered = char.casefold()
        if lowered.isascii() and lowered.isalnum():
            chars.append(lowered)
            index.extend([position] * len(lowered))
    return ''.join(chars), index


def _locate(probe, key, start=0, end=None):
    """Normalized start position of `probe` in key[start:end], or None."""
    wanted, _ = _normalize(probe)
    wanted = wanted[:80]
    if len(wanted) < 6:
        return None
    end = len(key) if end is None else end
    window = key[start:end]
    match = SequenceMatcher(None, window, wanted, autojunk=False).find_longest_match(0, len(window), 0, len(wanted))
    if match.size < max(6, int(min(len(wanted), 40) * 0.6)):
        return None
    return max(0, start + match.a - match.b)


def _before(raw, raw_position, pattern, reach):
    segment = raw[max(0, raw_position - reach):raw_position]
    found = re.search(pattern + r'\s*[\.．、:：)）]?\s*$', segment)
    return found.group(1) if found else None


def _printed_label(text, raw, key, index, start, end, pattern, minimum):
    """Read the printed label only when the entire text occurs once in this region."""
    wanted, _ = _normalize(text)
    if len(wanted) < minimum:
        return None
    position = key.find(wanted, start, end)
    if position < 0 or key.find(wanted, position + 1, end) >= 0:
        return None
    following = raw[index[position + len(wanted) - 1] + 1:]
    if re.match(r'[A-Za-z0-9]|[ \t]+[a-z]', following) and not re.match(r'(?:[A-G]|\d{1,3})[.．、:：)）]', following):
        return None
    return _before(raw, index[position], pattern, 16)


def blank_numbers(candidate, student_ocr):
    """Locate unnumbered source blanks using text on both sides of the printed paper number."""
    if candidate.get('questions'):
        return []
    passage = candidate.get('passage') or ''
    parts = re.split(r'_{2,}|[（(]\s*[)）]', passage)
    if len(parts) < 2:
        return []
    raw = student_ocr or ''
    photo, index = _normalize(raw)
    numbers = []
    for left, right in zip(parts, parts[1:]):
        before = _normalize(left)[0][-18:]
        # The word given in parentheses is often overwritten by handwriting.
        after = _normalize(re.sub(r'^\s*[(（][a-zA-Z -]+[)）]', '', right))[0][:14]
        number = None
        # A second column or a handwritten mark may split the left-hand phrase.
        # A surviving full word is usable when the longer right-hand phrase is unique too.
        word = re.search(r'([a-zA-Z]{8,})\s*$', left)
        probes = [before] if len(before) >= 12 else []
        if word and len(after) == 14 and photo.count(after) == 1:
            probes.append(word.group(1).lower())
        for before in probes:
            start = photo.find(before)
            if len(after) < 10 or start < 0 or photo.find(before, start + 1) >= 0:
                continue
            end = start + len(before)
            printed = re.match(r'[\s_.．:：（(]{0,12}(\d{1,3})(?!\d)', raw[index[end - 1] + 1:])
            if printed and after in photo[end:end + 80]:
                number = int(printed.group(1))
                break
        numbers.append(number)
    return [n if n is not None and numbers.count(n) == 1 else None for n in numbers]


def corroborated_choices(candidate, local_text, other_texts):
    """Verify a complete A–D row against its number and at least three independent label mappings."""
    if not local_text:
        return {}
    primary = [align(candidate, text)['anchors'] for text in dict.fromkeys(other_texts) if text and text != local_text]
    found = {}
    for source, row in align(candidate, local_text)['anchors'].items():
        labels = row['labels']
        if set(labels) != set('ABCD') or set(labels.values()) != set('ABCD'):
            continue
        others = [anchors[source] for anchors in primary if source in anchors]
        if any(r['number'] != row['number'] or any(labels.get(k) != v for k,v in r['labels'].items()) for r in others):
            continue
        if len({k for r in others for k in r['labels']}) >= 3:
            found[source] = row
    return found


def align(candidate, student_ocr):
    """dict(text, note, reordered, located) for one matched candidate."""
    raw = student_ocr or ''
    key, index = _normalize(raw)
    questions = candidate.get('questions') or []
    located = []
    for order, question in enumerate(questions):
        probe = question.get('stem') or ' '.join((question.get('options') or {}).values())
        position = _locate(probe, key)
        if position is None:
            continue
        raw_position = index[position] if position < len(index) else len(raw)
        number = _before(raw, raw_position, r'(\d{1,3})', 14) if question.get('stem') else None
        located.append(dict(question=question, order=order, position=position, number=number))
    if not located:
        return dict(text=candidate.get('text') or '', reordered=False, located=0, anchors={},
                    note='未能在学生照片定位这些题目。以下是资料版本的原文与顺序，题号、选项以学生原卷为准')
    located.sort(key=lambda item: item['position'])
    boundaries = [item['position'] for item in located] + [len(key)]
    changes = []
    if [item['order'] for item in located] != sorted(item['order'] for item in located):
        changes.append('题目顺序')
    blocks = []
    anchors = {}
    seen_original, seen_paper = set(), set()
    ambiguous_original, ambiguous_paper = set(), set()
    for slot, item in enumerate(located):
        question = item['question']
        options = []
        printed = _printed_label(question.get('stem'), raw, key, index, 0, len(key), r'(?<!\d)(\d{1,3})', 12)
        original = str(question.get('number') or '')
        labels = {}
        for label, text in (question.get('options') or {}).items():
            paper_label = _printed_label(text, raw, key, index, item['position'], boundaries[slot + 1],
                                         r'(?<![A-Za-z])([A-G])', 4)
            if paper_label:
                labels[label] = paper_label
            position = _locate(text, key, item['position'], min(boundaries[slot + 1] + 40, len(key)))
            letter = None
            if position is not None:
                raw_position = index[position] if position < len(index) else len(raw)
                letter = _before(raw, raw_position, r'([A-G])', 6)
            options.append(dict(label=label, text=text, position=position, letter=letter))
        if printed and original.isdigit():
            if original in seen_original:
                ambiguous_original.add(original)
            if printed in seen_paper:
                ambiguous_paper.add(printed)
            seen_original.add(original)
            seen_paper.add(printed)
            anchors[original] = dict(number=printed, labels={source: paper for source, paper in labels.items()
                                     if list(labels.values()).count(paper) == 1})
        known = [o for o in options if o['position'] is not None]
        if len(known) == len(options):
            options.sort(key=lambda o: o['position'])
        letters = [o['letter'] for o in options]
        if len(set(filter(None, letters))) != len(options) or None in letters:
            letters = list(LETTERS[:len(options)])          # fall back to position order
        if [o['label'] for o in options] != letters:
            changes.append(f'第{item["number"] or question.get("number") or slot + 1}题选项')
        number = item['number'] or question.get('number') or str(slot + 1)
        if item['number'] and question.get('number') and item['number'] != question['number']:
            changes.append(f'题号 {question["number"]}→{item["number"]}')
        lines = [f'{number}. {question.get("stem") or ""}'.rstrip()]
        lines += [f'{letter}. {o["text"]}' for letter, o in zip(letters, options)]
        mapping = '，'.join(f'{letter}=原{o["label"]}' for letter, o in zip(letters, options) if letter != o['label'])
        blocks.append(('\n'.join(lines), number, question.get('number'), mapping))
    missing = [q for q in questions if all(q is not item['question'] for item in located)]
    passage = candidate.get('passage') or ''
    text = '\n\n'.join(filter(None, [passage] + [b[0] for b in blocks]))
    if missing:
        text += '\n\n（以下题目在学生这张图片上没有找到，仅作参考）\n' + '\n'.join(
            f'原{q.get("number") or "?"}. {q.get("stem") or ""}' for q in missing)
    if changes:
        detail = '；'.join(f'学生{b[1]}题=原题{b[2] or "?"}' + (f'（{b[3]}）' if b[3] else '') for b in blocks)
        note = '原题顺序与学生试卷不同，已按学生试卷调整（' + '、'.join(dict.fromkeys(changes)) + '）：' + detail
    else:
        note = '原题顺序与学生试卷一致，按学生题号使用'
    anchors = {n: anchor for n, anchor in anchors.items()
               if n not in ambiguous_original and anchor['number'] not in ambiguous_paper}
    if any(len(anchors.get(str(q.get('number')), {}).get('labels', {})) != len(q.get('options') or {})
           for q in questions) or len(anchors) != len(questions):
        confirmed = '；'.join(f'原{n}题对应学生{a["number"]}题' for n, a in anchors.items())
        note = '题号或选项未全部定位。资料顺序供查找，未定位的字母须回学生题面核实。' + confirmed
    return dict(text=text, note=note, reordered=bool(changes), located=len(located), anchors=anchors)
