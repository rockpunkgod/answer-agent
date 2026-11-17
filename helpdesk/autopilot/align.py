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
            index.append(position)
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
        return dict(text=candidate.get('text') or '', reordered=False, located=0,
                    note='没能在学生原图里定位到原题的题目，按原题文字和顺序使用')
    located.sort(key=lambda item: item['position'])
    boundaries = [item['position'] for item in located] + [len(key)]
    changes = []
    if [item['order'] for item in located] != sorted(item['order'] for item in located):
        changes.append('题目顺序')
    blocks = []
    for slot, item in enumerate(located):
        question = item['question']
        options = []
        for label, text in (question.get('options') or {}).items():
            position = _locate(text, key, item['position'], min(boundaries[slot + 1] + 40, len(key)))
            letter = None
            if position is not None:
                raw_position = index[position] if position < len(index) else len(raw)
                letter = _before(raw, raw_position, r'([A-G])', 6)
            options.append(dict(label=label, text=text, position=position, letter=letter))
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
    return dict(text=text, note=note, reordered=bool(changes), located=len(located))
