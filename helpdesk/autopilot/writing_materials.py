"""Bind writing requirements and drafts to source messages before composing a reply."""
import re
from difflib import SequenceMatcher


def shared_sections(text):
    first = re.search(r'第\s*[一1]\s*节', text)
    second = re.search(r'第\s*[二2]\s*节', text)
    if not first or not second or first.start() >= second.start():
        return {}
    if not re.search(r'假[定设如]|应用文|投稿|写一封|征文|你校|发言稿', text[first.start():second.start()]):
        return {}
    if not re.search(r'续\s*写|所给.{0,8}段落开头', text[second.start():]):
        return {}
    return {'应用文': (first.start(), second.start()), '读后续写': (second.start(), len(text))}


def sources(question):
    return {p['id']: p for p in [
        *(p for h in question.get('history', []) for p in h.get('parts', [])),
        *question.get('parts', []), *question.get('image_catalog', [])
    ] if p.get('id') is not None}


def resembles_draft(text, prompt, kind):
    words = re.findall(r'[a-z]+', text.lower())
    question_words = re.findall(r'[a-z]+', prompt.lower())
    if len(words) < 30 or re.search(r'阅读下面|假[定设]你|按.{0,4}要求|续写.{0,5}段落', text):
        return False
    if ' '.join(words) in ' '.join(question_words):
        return False
    if kind == '应用文':
        return bool(re.search(r'\bDear\b', text, re.I) and re.search(r'\b(?:yours|sincerely|best regards)\b', text, re.I))
    # Continuations reuse words from the supplied story or paragraph starters.
    return kind == '读后续写' and SequenceMatcher(None, words, question_words, autojunk=False).find_longest_match().size >= 4


def bind_writing_tasks(question, tasks, scope, source_ids, writing_types):
    writing = [t for t in tasks if t['type'] in writing_types]
    if not writing:
        return
    current = question.get('id')
    if current is None or not any(p.get('id') is not None for p in question['parts']):
        for task in writing:
            task.pop('writing_sources', None)
        return
    linked = {p['quoted']['question_id'] for p in question['parts'] if (p.get('quoted') or {}).get('question_id')}
    words = '\n'.join(p.get('text') or '' for p in question['parts'] if p['kind'] == 'text')
    if not linked and scope != 'new' and (question.get('intent', {}).get('category') in (2, 3, 4, 5, 6)
                                          or re.search(r'上次|刚才|前面那|之前那|接着|这篇再', words)):
        linked.update(source_ids)
    available = {mid: p for mid, p in sources(question).items() if p.get('question_id') in linked | {current}}
    # A current message may also contain both the prompt and a student's text.
    pages = {mid: sections for mid, p in available.items()
             if (sections := shared_sections(p.get('text') or ''))}
    for task in writing:
        if 'writing_history' in task:
            continue  # already bound before full-batch coverage added a task
        kind = task['type']
        numbers = set(task['images'])
        bindings = []
        def add(role, mid, bounds):
            entry = dict(role=role, id=mid, span=list(bounds))
            if entry not in bindings:
                bindings.append(entry)
        specified = task.pop('writing_sources', [])
        for item in specified if isinstance(specified, list) else []:
            if not isinstance(item, dict) or type(item.get('id')) is not int or item['id'] not in available:
                continue
            mid, role = item['id'], item.get('role')
            if role not in ('prompt', 'draft', 'request'):
                continue
            text = available[mid].get('text') or ''
            bounds = (0, len(text))
            start, end = item.get('start'), item.get('end')
            if start or end:
                if not isinstance(start, str) or not isinstance(end, str) or not start or not end:
                    continue
                left, right = text.find(start), text.rfind(end)
                if left < 0 or right < left or text.count(start) != 1 or text.count(end) != 1:
                    continue
                bounds = (left, right + len(end))
            if role == 'draft' and mid in pages and not (start and end):
                continue
            if mid in pages and kind in pages[mid] and role in ('prompt', 'draft'):
                lo, hi = pages[mid][kind]
                bounds = max(lo, bounds[0]), min(hi, bounds[1])
            if text[slice(*bounds)].strip():
                add(role, mid, bounds)
        ambiguous = {b['id'] for b in bindings for other in bindings
                     if b['id'] == other['id'] and {b['role'], other['role']} == {'prompt', 'draft'}
                     and max(b['span'][0], other['span'][0]) < min(b['span'][1], other['span'][1])}
        bindings[:] = [b for b in bindings if b['id'] not in ambiguous]
        for mid in ambiguous:
            add('material', mid, pages.get(mid, {}).get(kind, (0, len(available[mid].get('text') or ''))))
        # Some planners list only the student's page under images. Recover
        # a uniquely associated two-section prompt for each corresponding task.
        related = [mid for mid in pages if available[mid].get('question_id') == current]
        if not related:
            related = [mid for mid in pages if available[mid].get('question_id') in linked]
        if (len(related) == 1 and kind in pages[related[0]] and related[0] not in ambiguous
                and not any(b['id'] == related[0] for b in bindings)):
            add('prompt', related[0], pages[related[0]][kind])
        prompt = '\n'.join(available[b['id']]['text'][slice(*b['span'])] for b in bindings if b['role'] == 'prompt')
        for mid, p in available.items():
            if p.get('image_number') not in numbers or any(b['id'] == mid for b in bindings):
                continue
            text = p.get('text') or ''
            role = 'draft' if prompt and resembles_draft(text, prompt, kind) else 'material'
            add(role, mid, (0, len(text)))
        task['writing_sources'] = bindings
        task['images'] = sorted({available[b['id']]['image_number'] for b in bindings if available[b['id']].get('image_number')})
        task['writing_history'] = sorted(linked)
    # Include the current request, but keep materials assigned to another
    # task out of its sibling's writer input.
    assigned = {b['id'] for t in writing for b in t['writing_sources']}
    for task in writing:
        for p in question['parts']:
            if p.get('id') in available and p['id'] not in assigned and (
                    p['kind'] == 'text' or len(tasks) == 1):
                task['writing_sources'].append(dict(role='material', id=p['id'], span=[0, len(p.get('text') or '')]))
                if available[p['id']].get('image_number') and available[p['id']]['image_number'] not in task['images']:
                    task['images'].append(available[p['id']]['image_number'])


def writing_turn(question, task):
    parts = sources(question)
    labels = {'prompt': '本题写作要求和题面', 'draft': '学生习作', 'request': '本次提问', 'material': '本任务待辨认材料'}
    lines = [f'学生：{question["student"]}']
    for b in task['writing_sources']:
        source = parts.get(b['id'])
        if source:
            start, end = b['span']
            text = (source.get('text') or '')[start:end]
            if b['role'] in ('draft', 'material') and source.get('essay'):
                # A handwritten draft read verbatim from the photo (U2-Flash), with
                # the teacher's marks; local OCR of handwriting garbles the words.
                from .grading import essay_text
                text = '（看图逐字转写，保留学生原有的拼写和语法错误）\n' + essay_text(source['essay'])
            lines.append(f'【{labels[b["role"]]}】\n' + (text or '（未识别出文字）'))
    lines.append('批改前分清题面要求与学生习作；印刷题面、开头提示及参考文字不能当作学生写的。'
                 '待辨认材料仅按原文证据归属。仍缺题面时明确说明能核对的范围，不虚构题目或据此评判切题程度。')
    return '\n\n'.join(lines)
