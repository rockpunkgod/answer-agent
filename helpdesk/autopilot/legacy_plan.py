"""Recover the meaning of pre-catalogue worksheet plans using the original message batch."""
import re
from collections import defaultdict

from .blank_evidence import grammar_blank_evidence, unique_reviewed_blank
from .common import question_numbers, quoted_text, settled_numbers
from .gap_transcripts import matched_sheet
from .photo_requests import bind_marked_tasks, followup_batch
from .photo_fragments import bind_cloze_pages
from .cloze_reference import reviewed_items


def _printed_stem(page, n):
    # Handwriting and the OCR of a circled number can lose the printed dot.
    match = re.search(rf'(?<!\d){n}(?!\d)\s*[.．)、]?\s*((?:What|Which|Why|How|Who|Where|When)\b'
                      r'[^?\n]{4,165}\?)', page.get('text') or '', re.I)
    return match[1] if match else ''


def _cloze_numbers(page):
    text = page.get('text') or ''
    # The original must show a vocabulary table (or the printed cloze
    # instruction), not merely repeated A/B labels in comprehension questions.
    short_rows = re.findall(r'(?<!\d)\d{1,2}\s*[.．、]?\s*A\s*[.．、]\s*[A-Za-z-]+'
                            r'(?: +[A-Za-z-]+){0,2}\s+B\s*[.．、]\s*[A-Za-z]', text)
    if len(short_rows) < 2 and not re.search(r'从每题所给|四个选项中选出', text):
        return set()
    rows = re.findall(r'(?<!\d)(\d{1,2})\s*[.．、]?\s*A\s*[.．、]\s*[a-zA-Z]', text)
    if len(set(rows)) < 3:
        return set()
    low, high = min(map(int, rows)), max(map(int, rows))
    return {n for n in range(low, high+1) if re.search(rf'(?<!\d){n}(?!\d)', text)}


def _explicit_grammar_followup(payload, task):
    wanted = question_numbers(str(task.get('targets') or ''))
    if task.get('type') != '语法填空' or task.get('material') or len(wanted) != 1:
        return None
    turns = [p for p in payload.get('parts') or [] if p.get('role') == 'student']
    words = ' '.join(p.get('student_text', p.get('text')) or '' for p in turns if p.get('kind') == 'text')
    if (question_numbers(words) != wanted or settled_numbers(words) or re.search(r'(?:另[一外]|换|别的|其他).{0,4}[篇张卷图]|第.{1,3}[张页]', words)
            or any(p.get('quoted') or quoted_text(p.get('text') or '') for p in turns)):
        return None
    catalog = payload.get('image_catalog') or []
    sources = {p.get('question_id') for p in catalog}
    if len(sources) != 1 or None in sources:
        return None
    if payload['id'] not in sources and not any(h.get('id') in sources and h.get('status') == 'SENT'
                                               for h in payload.get('history') or []):
        return None
    found = unique_reviewed_blank(catalog, next(iter(wanted)))
    if found:
        image, title = found
        old = task.get('images') or []
        if not old or (all(type(i) is int and 1 <= i <= len(catalog) for i in old)
                       and image in {catalog[i-1]['image_number'] for i in old}):
            return dict(task, images=[image], material=title)
    return None


def restore_tasks(payload, tasks):
    """Return independently identified task/photos or None to replan the original request."""
    if len(tasks) == 1:
        recovered = _explicit_grammar_followup(payload, tasks[0])
        if recovered:
            return [recovered]
    batch = followup_batch(payload)
    source = batch or payload['id']
    pages = [p for p in payload.get('image_catalog') or [] if p.get('question_id') == source]
    if not pages:
        return None  # A text-only follow-up can depend on an earlier quoted paper.
    local = {i: p for i, p in enumerate(pages, 1)}
    mapped = []
    for task in tasks:
        old = task.get('images') or []
        if not old and len(tasks) == 1 and task.get('type') == '完形填空':
            candidate = dict(task, images=[p['image_number'] for p in pages])
            bind_cloze_pages(payload, [candidate])
            requested = question_numbers(str(task.get('targets') or ''))
            if requested and requested <= set(reviewed_items(payload, candidate)):
                return [candidate]
        if not old or any(type(i) is not int or i not in local for i in old):
            return None
        mapped.append(dict(task, images=[local[i]['image_number'] for i in old]))
    words = ' '.join(p.get('student_text', p.get('text')) or '' for p in payload.get('parts') or []
                     if p.get('kind') == 'text' and p.get('role') != 'context')
    marked = bind_marked_tasks(payload, mapped, settled_numbers(words), whole_batch=batch)
    from .paper_marks import marked_materials
    titles = {mat['material'] for page in pages for mat in marked_materials(page)}
    if marked != mapped and all(t['type'] == '语法填空' and t.get('material') in titles for t in marked):
        return marked
    # Search all photos in the original upload: two reading stems grouped in an
    # old task can belong to two different pages, one of which that plan omitted.
    result = []
    for task, bound in zip(tasks, mapped):
        kind = task.get('type')
        wanted = question_numbers(str(task.get('targets') or ''))
        if not wanted:
            return None
        selected = [local[i] for i in task['images']]
        if kind == '七选五':
            sheet = matched_sheet(selected)
            if not sheet or not {str(n) for n in wanted} <= sheet['blanks'].keys():
                return None
            result.append(bound)
            continue
        groups = defaultdict(list)
        for n in sorted(wanted):
            found = {}
            for page in pages:
                if not page.get('image_path'):
                    continue
                i = page['image_number']
                stem = _printed_stem(page, n) if kind == '阅读理解' else ''
                if stem:
                    evidence = ('阅读理解', stem)
                elif kind == '完形填空' and n in _cloze_numbers(page):
                    evidence = ('完形填空', task.get('material') or '')
                elif kind in {'语法填空', '应用文'}:
                    # A grammar section can share a page with a writing prompt.
                    # Override the old writing label only for an explicitly asked
                    # numbered blank with independently verified print.
                    if kind == '应用文' and (n not in question_numbers(words) or re.search('作文|写作|写信', words)):
                        continue
                    entry = grammar_blank_evidence([page], [], [i], [n], task.get('material') or '').get(str(n))
                    if not entry or not entry.get('verified'):
                        continue
                    evidence = ('语法填空', task.get('material') or '')
                else:
                    continue
                # Identical reuploads reference the same saved original.
                found[page['image_path']] = (evidence, i)
            if len(found) != 1:
                return None
            (actual, material), i = next(iter(found.values()))
            groups[(actual, material, i)].append(n)
        for (actual, material, i), nums in groups.items():
            result.append(dict(task, type=actual, material=material, images=[i],
                               targets=','.join(str(n) for n in nums)))
    return result or None
