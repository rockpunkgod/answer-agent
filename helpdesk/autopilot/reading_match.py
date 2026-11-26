"""Confirm a returned reading paper from the existing U2 grade and local print transcript."""
import re

from .align import align
from .vision import shared_run, text_key


def reading_pages(tasks):
    """Only photos assigned explicitly to a single reading task."""
    owners = {}
    for task in tasks or ():
        if not task.get('images'):
            return set()
        for number in set(task['images']):
            owners.setdefault(number, []).append(task.get('type'))
    return {number for number, kinds in owners.items() if kinds == ['阅读理解']}


def verified_page_text(photo, tasks):
    """A complete independently transcribed single-page reading, bound to this exact photo."""
    from .semantic_review import reading_transcript
    from .common import question_numbers
    number = photo.get('image_number')
    owners = [task for task in tasks if not task.get('images') or number in task['images']]
    if len(owners) != 1 or owners[0].get('images') != [number] or owners[0].get('type') != '阅读理解':
        return ''
    sheet = reading_transcript([photo])
    if not sheet or sheet.get('partial') or not sheet.get('paragraphs') or not sheet.get('questions'):
        return ''
    target = owners[0].get('targets') or ''
    wanted = {str(n) for n in question_numbers(target)}
    if not wanted or not wanted <= sheet['questions'].keys():
        return ''
    sections = list(sheet['paragraphs'])
    for n, item in sheet['questions'].items():
        options = item.get('options') or {}
        if not item.get('stem') or set(options) != set('ABCD') or not all(options.values()):
            return ''
        sections.append(f'{n}. {item["stem"]}')
        sections.extend(f'{k}. {options[k]}' for k in 'ABCD')
    text = '\n'.join(sections)
    return '' if re.search(r'…|\.\.\.|\[\?\]', text) else text


def plausible(candidate, raw):
    questions = candidate.get('questions') or []
    return (candidate.get('text_structure_complete') and len(questions) >= 2
            and all(q.get('number') and q.get('stem') and set(q.get('options') or {}) == set('ABCD') for q in questions)
            and shared_run(text_key(raw), text_key(candidate.get('passage'))) >= 30)


def stem_numbers(grade, candidate):
    """Tie numbered U2 snippets to distinct candidate stems."""
    materials = grade.get('materials') or []
    if grade.get('status') != 'GRADED' or len(materials) != 1 or materials[0].get('type') != '阅读理解':
        return {}
    stems = {str(q['number']): text_key(q['stem']) for q in candidate['questions']}
    numbers = {}
    for item in materials[0].get('items') or ():
        number = str(item.get('number') or '')
        snippet = text_key(item.get('after'))
        # The recorded words immediately after the printed number must start exactly one stem.
        if len(snippet) < 12 or not number.isdecimal():
            return {}
        matches = [key for key, stem in stems.items() if stem.startswith(snippet)]
        if len(matches) != 1 or matches[0] in numbers or number in numbers.values():
            return {}
        numbers[matches[0]] = number
    return numbers if len(numbers) >= 2 else {}


def confirmed_print(candidate, numbers, transcript, raw):
    """Require the full printed rows, their labels, and a verbatim passage on this photo."""
    from .semantic_review import NUMBER, _reading_page
    def brackets(page):
        return re.sub(r'(?<!\w)\[([A-D])\](?=\s)', r'\1.', page)

    page = brackets(transcript)
    if shared_run(text_key(page), text_key(candidate['passage'])) < 150:
        return ''
    rows = list(_reading_page(page))
    questions = candidate['questions']
    if len(rows) != len(questions) or len(NUMBER.findall(page)) != len(rows):
        return ''
    printed = dict(rows)
    anchors = align(candidate, page)['anchors']
    raw_anchors = align(candidate, brackets(raw))['anchors']
    for q in questions:
        key = str(q['number'])
        anchor = anchors.get(key, {})
        number = anchor.get('number')
        labels = anchor.get('labels', {})
        row = printed.get(number)
        if (not row or numbers.get(key, number) != number or set(labels.values()) != set('ABCD')
                or text_key(row['stem']) != text_key(q['stem'])
                or any(text_key(row['options'][labels[k]]) != text_key(v) for k, v in q['options'].items())):
            return ''
        original = raw_anchors.get(key)
        if original and (original['number'] != number or any(
                labels[k] != v for k, v in original['labels'].items())):
            return ''
    return page
