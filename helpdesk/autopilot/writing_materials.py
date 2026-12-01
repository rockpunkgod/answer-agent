"""Bind writing requirements and drafts to source messages before composing a reply."""
import logging
import re
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path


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


def interleaved_sections(raw):
    spans = shared_sections(raw)
    if not spans:
        return False
    application = raw[slice(*spans['应用文'])]
    # Several Chinese instructions have trailing English prose on the very same
    # lines. Bilingual titles and a lone English example don't trigger this.
    return len(re.findall(r'[\u4e00-\u9fff][^\n]{0,12}?\s+(?:[A-Za-z’\'-]+[ ,]+){3}[A-Za-z]+', application)) >= 2


def column_sections(photo):
    """Reread only mixed writing worksheets whose stored OCR interleaved the columns."""
    path = photo.get('image_path')
    if not path or not interleaved_sections(photo.get('text') or ''):
        return {}
    try:
        stat = Path(path).stat()
        return _column_sections(str(path), stat.st_size, stat.st_mtime_ns)
    except Exception as exc:
        logging.getLogger('autopilot').warning('作文题面分栏复读失败，沿用原图（%s）', type(exc).__name__)
        return {}


@lru_cache(maxsize=8)
def _column_sections(path, size, mtime):
    from . import images
    page = images._load(path)
    page.thumbnail((2200, 2200))

    def read(page):
        rows = [r for r in images.ocr(page, upright=True) if r[2] >= .7]
        heads = [next((b for b, t, _ in rows if re.match(pattern, t.strip())), None)
                 for pattern in (r'第\s*[一1]\s*节', r'第\s*[二2]\s*节')]
        first, second = heads
        if not first or not second or first[1] >= second[1]:
            return {}
        # The two section headings anchor the left column. A narrow gutter on
        # a photographed page may be less than a letter high (#126).
        rightmost = max(first[2], second[2])
        candidates = range(max(rightmost + 1, page.width // 3), 2 * page.width // 3)
        if not candidates:
            return {}
        def crossing(x):
            return sum(b[0] < x < b[2] for b, _, _ in rows)
        split = min(candidates, key=lambda x: (crossing(x), abs(x - page.width / 2)))
        if crossing(split) > 1:
            return {}
        left = [r for r in rows if (r[0][0] + r[0][2]) / 2 < split]
        right = [r for r in rows if (r[0][0] + r[0][2]) / 2 >= split]
        if sum(b[1] < second[1] and len(re.findall('[A-Za-z]+', t)) >= 4 for b,t,_ in right) < 4:
            return {}
        left_text = '\n'.join(images._lines(left))
        right_text = '\n'.join(images._lines(right))
        spans = shared_sections(left_text)
        if not spans or not re.search(r'续写词数|续写.{0,5}150|Paragraph\s*1', right_text, re.I):
            return {}
        return {'应用文': left_text[slice(*spans['应用文'])],
                '读后续写': left_text[slice(*spans['读后续写'])] + '\n' + right_text}

    result = read(page)
    if result:
        return result
    return read(images.upright(page))


def writing_guidance(kind, has_draft=True, draft_text=''):
    notes = []
    if has_draft:
        notes.append('区分拼写错误、英语的规范拼写变体和表达偏好；建议另一种写法时说明原因。')
        notes.append('原卷有阅卷分数时先看原图，写清卷面分和你按课程给的估分。卷面没写扣分原因，就只讲能从正文核实的问题。')
        if re.search(r'\barch(?:ae|e)ologists?\b', draft_text, re.I):
            notes.append('原稿涉及的 archeologist 和 archaeologist 都是有效拼写，不能把两者的差异列为错拼。')
    if kind == '读后续写':
        notes.append('对照原文和两段首句，分别查明叙述者身份、各人物行动、已发生的事、最后的提议或待解决问题。'
                     '引用对应原文和学生原句核对人物与先后次序，范文一并改正已证实的偏差。'
                     '缺原文时只处理可核实的语言，不强加新的冲突，也不判断主线或完整分数。')
    if kind == '作文其他' and not has_draft:
        notes.append('学生未提供具体习作时，根据其自述给出可执行的练习和自查方法。'
                     '把可能的错误原因写成可自行核查的例子，不据此诊断学生，更不保证单种练习能消除所有语法错误。')
    return ''.join(notes)


def correct_spelling_claim(body):
    """Only correct an explicit false spelling verdict between these two accepted variants."""
    def correct(match):
        original, suggested = match.group('old', 'new')
        if original.lower().replace('ae', 'e') != suggested.lower().replace('ae', 'e') or original.lower() == suggested.lower():
            return match[0]
        return f'{original} 和 {suggested} 都是可用拼写'
    return re.sub(r'(?:拼写\s*)?\b(?P<old>arch(?:ae|e)ologists?)\b\s*(?:拼写错误[，,：:]?\s*)?'
                  r'(?:应为|应改为|拼错了[，,]?\s*应写作|正确拼写是)\s*\b(?P<new>arch(?:ae|e)ologists?)\b',
                  correct, body, flags=re.I)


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
    grammar_requests = {t['quoted_rule'] for t in tasks if t.get('quoted_rule')}
    roles = (question.get('reading') or {}).get('part_roles') or {}
    if 'writing' in roles.values() and any(t['type'] not in writing_types for t in tasks):
        grammar_requests.update(p['id'] for p in question['parts'] if p.get('quoted') and
                                roles.get(str(p['id'])) in ('general_rule', 'other'))
    if grammar_requests:
        question = dict(question, parts=[p for p in question['parts'] if p.get('id') not in grammar_requests])
    current = question.get('id')
    if current is None or not any(p.get('id') is not None for p in question['parts']):
        for task in writing:
            task.pop('writing_sources', None)
        return
    linked = {p['quoted']['question_id'] for p in question['parts'] if (p.get('quoted') or {}).get('question_id')}
    from .writing_units import request_parts
    requests = request_parts(question)
    request_ids = {p.get('id') for p in requests}
    words = '\n'.join(p.get('student_text', p.get('text')) or '' for p in requests)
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
            if role == 'request' and available[mid].get('role') == 'context' and mid not in request_ids:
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
            if p['kind'] == 'text' and p.get('role') == 'context' and p.get('id') not in request_ids:
                continue
            if p.get('id') in available and p['id'] not in assigned and (
                    p['kind'] == 'text' or len(tasks) == 1):
                task['writing_sources'].append(dict(role='material', id=p['id'], span=[0, len(p.get('text') or '')]))
                if available[p['id']].get('image_number') and available[p['id']]['image_number'] not in task['images']:
                    task['images'].append(available[p['id']]['image_number'])


TEXT_ONLY_ORIGIN = '\n这篇只有识别文字可用。只讲能核实的内容，无法确认是印刷还是手写的句子不要据此判重、扣分或纠错。'


def fallback_photos(question, task, text, side):
    """Carry only this task's bound sources when the writing inventory could not finish."""
    from .writing_units import encode_image
    allowed = set((question.get('context_plan') or {}).get('writing_inventory_fallback_ids') or [])
    bound = allowed.intersection(source['id'] for source in task['writing_sources'])
    parts = [{'type': 'text', 'text': text}]
    for photo in question['image_catalog']:
        if photo['id'] not in bound or photo['image_number'] not in task['images']:
            continue
        try:
            picture = encode_image(photo['image_path'], side)
        except (OSError, TypeError, ValueError) as exc:
            logging.getLogger('autopilot').warning('作文图 %s 未能随原文附上（%s）', photo['image_number'], type(exc).__name__)
            continue
        parts.extend([{'type': 'text', 'text': f"图{photo['image_number']}"}, picture])
    if len(parts) == 1:
        return text + TEXT_ONLY_ORIGIN
    parts.append({'type': 'text', 'text': '仅批改本任务对应的区域。按字形核对题纸与答题纸。同行的印刷引句和学生手写接句要分开，'
                  '认准手写起笔处再批改。题纸上的笔记和答题纸的定稿分别看；无法确认的归属不用于判重或扣分。'})
    return parts


def writing_turn(question, task):
    parts = sources(question)
    labels = {'prompt': '本题写作要求和题面', 'draft': '学生习作', 'request': '本次提问', 'material': '本任务待辨认材料'}
    lines = [f'学生：{question["student"]}']
    drafts = []
    for b in task['writing_sources']:
        source = parts.get(b['id'])
        if source:
            start, end = b['span']
            text = (source.get('text') or '')[start:end]
            if b['role'] == 'prompt':
                section = column_sections(source).get(task['type'])
                if section:
                    text = section
                elif interleaved_sections(source.get('text') or ''):
                    text = '本页两栏识别成了同一行，分节片段可能夹入别题或缺原文。仅据能辨明的部分作答。\n' + text
            if b['role'] == 'draft':
                drafts.append(text)
            lines.append(f'【{labels[b["role"]]}】\n' + (text or '（未识别出文字）'))
    from .writing_units import material_study_request, NAMED_GENRE, words
    if material_study_request(question):
        lines.append('学生问怎样从这些素材中选取、积累表达。用这几页中可辨认的例句，示范如何选一句、'
                     '换个场景用出来并检查。页边练习只在学生点名询问时讲。')
        return '\n\n'.join(lines)
    lines.append('批改前分清题面要求与学生习作；印刷题面、开头提示及参考文字不能当作学生写的。'
                 '待辨认材料仅按原文证据归属。仍缺题面时明确说明能核对的范围，不虚构题目或据此评判切题程度。')
    guidance = writing_guidance(task.get('type'), bool(drafts), '\n'.join(drafts))
    if task.get('type') == '作文其他' and not drafts:
        if not NAMED_GENRE.search(words(question)):
            guidance += '学生未指定体裁，先给各类作文都能练的步骤。应用文和续写有不同要求，用到各自方法时说明适用体裁。'
    return '\n\n'.join(s for s in [*lines, guidance] if s)
