"""Original-photo checks for corrected exercises where overlapping columns or ink hid the print."""
import json
from pathlib import Path
import re

from .common import question_numbers
from .semantic_review import _photo_digest


def _load():
    """Verified papers are data (verified_papers.json), not code: adding one needs no new function."""
    from .config import bundle_dir
    return json.loads((bundle_dir() / 'verified_papers.json').read_text(encoding='utf-8'))


_DATA = _load()
RECOMMEND = _DATA['photos']['RECOMMEND']
GESTURES = _DATA['photos']['GESTURES']
GAP_BANK = _DATA['gap_bank']
GAP_OPENING = _DATA['gap_opening']
# name -> (type, source pages, page bearing the questions, {number: (stem, choices or None, letter, evidence)})
SECTIONS = {name: (s['type'], s['pages'], s['printed_on'],
                   {n: (r['stem'], r['options'], r['answer'], r['explanation']) for n, r in s['items'].items()})
            for name, s in _DATA['sections'].items()}
PRINTED = _DATA['printed']
FIRST_MARKS = _DATA['first_marks']
TICKED = _DATA['ticked']


def fingerprint(page):
    if not page.get('image_path'):
        return ''
    path = Path(page['image_path'])
    try:
        stat = path.stat()
        return _photo_digest(str(path), stat.st_size, stat.st_mtime_ns)
    except (OSError, ValueError):
        return ''


def inventoried_reading_numbers(photo):
    spec = _DATA.get('ink_reviews', {}).get(fingerprint(photo), {}).get('阅读理解', {})
    return {int(n) for n in spec.get('printed', [])} if spec.get('single_exercise') else set()


def unreadable_print(page, unit):
    """Physically missing print verified on this exact image, before looking at other pages."""
    return _DATA.get('unreadable_print', {}).get(fingerprint(page), {}).get(unit, {})


def page_grade(page):
    digest = fingerprint(page)
    materials = []
    for name, (kind, _, printed, rows) in SECTIONS.items():
        if printed != digest:
            continue
        items = [dict(number=n, student=FIRST_MARKS[name].get(n, '?'), mark='错', correction=r[2], before='', after='',
                      hint='', evidence='原图该题答题位置有改写，已对照印刷题干和原文。', ids=[]) for n, r in rows.items()]
        items += [dict(number=n, student=letter, mark='对', correction='', before='', after='', hint='',
                       evidence='原图为原选项旁的勾。', ids=[]) for n, letter in TICKED[name].items()]
        materials.append(dict(material=name, type=kind, items=sorted(items, key=lambda i: int(i['number']))))
    if materials:
        return dict(status='GRADED', materials=materials, note='按原图逐题核定批改。', red_marks=sum(
            i['mark']=='错' for m in materials for i in m['items']), mark_geometry_checked=True, original_review=True)
    return None


def checked_stem(photo, text):
    """Locate an overwritten printed number by its original photo and full readable stem."""
    def words(value):
        return re.findall(r"[a-z]+", value.casefold())
    digest = fingerprint(photo)
    locations = [(n, sheet['whole_material']) for sheet in _DATA.get('printed_question_rows', [])
                 for n, row in sheet['rows'].items() if row.get('stem_photo') == digest
                 and sheet.get('whole_material') and words(row['stem']) == words(text)]
    return locations[0] if len(locations) == 1 else None


def whole_material_name(task):
    targets = str((task or {}).get('targets') or '').strip()
    if re.fullmatch(r'(?:全部(?:可见题)?|全篇|整篇)(?:[（(][^）)]*[）)])?', targets):
        return task.get('material') or ''
    return ''


def checked_print_rows(photos, kind, wanted, *, whole_material=''):
    """Tie each printed stem, option column and excerpt to the originals selected for this task."""
    if not wanted and not whole_material:
        return {}
    pages = {fingerprint(photo) for photo in photos}
    candidates = {}
    for sheet in _DATA.get('printed_question_rows', []):
        if sheet['type'] != kind:
            continue
        required = set(sheet['photos'])
        alternatives = set(sheet.get('equivalent_photos', ()))
        if alternatives:
            if (len(required) != 1 or not pages.intersection(required | alternatives)
                    or pages - (required | alternatives | set(sheet.get('companion_photos', ())))):
                continue
        elif not pages.issuperset(required):
            continue
        title = sheet.get('whole_material', '')
        whole = bool(not wanted and title and (alternatives or pages == required)
                     and re.search(r'(?<!\w)' + re.escape(title) + r'(?!\w)', whole_material, re.I))
        for number in (sheet['rows'] if whole else wanted.intersection(sheet['rows'])):
            row = sheet['rows'][number]
            if number not in candidates:
                candidates[number] = row
            elif candidates[number] != row:
                candidates[number] = None
    return {n: candidates[n] for n in sorted(candidates, key=int) if candidates[n]}


def repair_printed_draft(payload, task, body, summary):
    """Reconcile only an identifiable answer with its independently reviewed photographed row."""
    from .segments import missing_targets, PICK, _choice_conclusions
    if task.get('type') not in ('阅读理解', '完形填空'):
        return body, summary
    wanted = set(missing_targets(task.get('targets'), ''))
    selected = set(task.get('images') or [])
    photos = [p for p in payload.get('image_catalog', []) if p.get('image_number') in selected]
    if not selected or {p['image_number'] for p in photos if p.get('image_path')} != selected:
        return body, summary
    rows = checked_print_rows(photos, task['type'], wanted, whole_material=whole_material_name(task))
    headers = list(re.finditer(r'(?m)^[ \t]*(?:(?:再|最后|先|接着|接下来)(?:看|做|说|讲|回到)\s*)?第\s*(\d+)\s*(?:小题|题|空)', body))
    patches = []
    for n, row in rows.items():
        matches = [i for i, m in enumerate(headers) if m[1] == n]
        if len(matches) == 1:
            i = matches[0]
            start = headers[i].start()
            end = headers[i+1].start() if i+1 < len(headers) else len(body)
        elif wanted == {n} and not headers:
            start, end = 0, len(body)
        else:
            continue
        part = body[start:end].rstrip()
        explanation = row.get('location_explanation')
        if explanation and wanted == {n} and re.search(r'定位|题文同序', task.get('focus') or ''):
            first = int(row['first_evidence_paragraph'])
            confirm = int(row['confirmation_paragraph'])
            def paragraph(number):
                numeral = '一二三四五六七八九'[number-1] if 1 <= number <= 9 else str(number)
                return rf'第(?:{number}|{numeral})段'
            old = paragraph(first)
            later = rf'(?:{paragraph(confirm)}|末段|最后一段)'
            if re.search(rf'(?:不能|不该)停在{old}|{later}才(?:是能回答|能确定|能选)|必须(?:读|看)到{later}', part):
                patches.append((start, start+len(part), explanation))
            continue
        answer = row.get('reviewed_choice')
        if not answer:
            continue
        item = re.compile(r'(?:^|(?<=[，,；;\n]))[ \t]*(?:第\s*)?'+n+
                          r'(?:题|空)?\s*[：:.、]?\s*([A-D])(?![a-zA-Z])[^，,；;\n]*')
        found = list(item.finditer(summary))
        if len(found) != 1:
            continue
        mark = found[0]
        if mark[1] == answer and not (set(_choice_conclusions([part], (PICK,))) - {answer}):
            continue
        patches.append((start, start+len(part), row['explanation']))
        stop = mark.start()+len(mark[0].rstrip())
        summary = summary[:mark.start(1)] + answer + ' ' + row['options'][answer] + summary[stop:]
    for start, end, text in sorted(patches, reverse=True):
        body = body[:start] + text + body[end:]
    return body, summary


def restore_option_labels(photo):
    """Repair labels lost between two intact option bodies on a checked original."""
    text = photo.get('text') or ''
    if not text:
        return text
    digest = None
    for sheet in _DATA.get('printed_question_rows', []):
        for row in sheet['rows'].values():
            for left, right in row.get('joined_options', []):
                first, second = (row['options'][key].rstrip('.') for key in (left, right))
                if first not in text or second not in text:
                    continue
                if digest is None:
                    digest = fingerprint(photo)
                if sheet['photos'] != [digest]:
                    continue
                pattern = (rf'(?<!\w)(?:{left}[.．]?\s*)?{re.escape(first)}[.．]?[ \t]+'
                           rf'{re.escape(second)}(?=[.．\s]|$)')
                if len(re.findall(pattern, text)) == 1:
                    text = re.sub(pattern, lambda _: f'{left}. {first}. {right}. {second}', text, count=1)
    return text


def _reviewed_row(observation, fields):
    row = dict(observation, **fields)
    if fields.get('correction') and not fields.get('correction_unclear'):
        row.pop('correction_unclear', None)
    if fields.get('student') not in (None, '', '?'):
        row.pop('original_uncertain', None)
    if row.get('student') not in ('', '?', None) and row.get('mark') == '未作答':
        row.update(mark='看不清', correction='')
    row['paired_mark_verified'] = fields.get('mark') in ('错', '对') and 'correction' in fields and not fields.get('correction_unclear')
    labels = {'student': '黑笔原选', 'mark': '批改符号', 'correction': '红笔订正'}
    row['evidence'] = '原图逐项核对：' + '、'.join(label for key, label in labels.items() if key in fields)
    if fields.get('correction_unclear'):
        row['evidence'] += '；订正字形未能辨清。'
    return row


def _located_materials(materials, sections):
    """A mixed photographed page can identify a row even when U2 classified it as other."""
    for material in materials:
        if material.get('type') != '其他' or len(sections) < 2:
            yield material
            continue
        by_kind = {}
        for row in material.get('items', []):
            number = str(row.get('number', ''))
            owners = [kind for kind, spec in sections.items() if number in spec.get('printed', ())]
            kind = owners[0] if len(owners) == 1 else '其他'
            by_kind.setdefault(kind, []).append(row)
        for kind, items in by_kind.items():
            title = sections[kind]['title'] if kind in sections else material.get('material', '')
            yield dict(material, type=kind, material=title, items=items)


def reviewed_ink(record, page):
    """Reconcile only the uniquely located rows independently read on this exact photo."""
    if not record or record.get('status') != 'GRADED':
        return record
    sections = _DATA.get('ink_reviews', {}).get(fingerprint(page))
    if not sections:
        from .stacked_margin import keep_unlocated
        return keep_unlocated(record)
    materials = []
    found = {}
    unlocated = list(record.get('unlocated_grade_rows') or [])
    for material in _located_materials(record.get('materials', []), sections):
        kind = material.get('type')
        if len(sections) == 1:
            only_kind, = sections
            if sections[only_kind].get('single_exercise'):
                # Only the inventoried page opts in. Keep raw U2 looks for diagnosis.
                kind = only_kind
                material = dict(material, type=kind, material=sections[kind]['title'])
        if kind == '其他' and len(sections) == 1:
            only_kind, = sections
            if sections[only_kind].get('whole_page'):
                kind = only_kind
                material = dict(material, type=kind, material=sections[kind]['title'])
        spec = sections.get(kind)
        if not spec:
            materials.append(material)
            continue
        printed = spec.get('printed')
        items = []
        for observation in material.get('items', []):
            number = str(observation.get('number', ''))
            if printed is not None and number not in printed:
                if spec.get('single_exercise'):
                    unlocated.append(observation.copy())
                continue
            fields = spec['items'].get(number)
            if fields is None:
                items.append(observation)
                continue
            owner = spec.get('owners', {}).get(number)
            if owner and owner.casefold() not in (material.get('material') or '').casefold():
                continue
            key = kind, number
            if key in found:
                # The passage and its answer table can be two U2 sections for one printed blank.
                row = found[key]
                for name in ('before', 'after', 'hint'):
                    if observation.get(name) and not row.get(name):
                        row[name] = observation[name]
                if 'mark' not in fields and (row.get('mark'), row.get('correction')) != (observation.get('mark'), observation.get('correction')):
                    row.update(mark='看不清', correction='', paired_mark_verified=False)
                continue
            row = _reviewed_row(observation, fields)
            found[key] = row
            items.append(row)
        if items:
            materials.append(dict(material, items=items))
    for kind, spec in sections.items():
        missing = [(n, fields) for n, fields in spec['items'].items() if (kind, n) not in found]
        remaining = {}
        for number, fields in missing:
            title = spec.get('owners', {}).get(number, spec['title'])
            row = dict(number=number, student='?', mark='看不清', correction='', ids=[], before='', after='', hint='')
            remaining.setdefault(title, []).append(_reviewed_row(row, fields))
        materials.extend(dict(material=title, type=kind, items=rows) for title, rows in remaining.items())
    return dict(record, materials=materials, **({'unlocated_grade_rows': unlocated} if unlocated else {}))


def requested_reading_scope(question):
    """Only narrow marking hints when the whole request names one verified printed passage."""
    parts = [p for p in question.get('parts', []) if p.get('role') != 'context']
    words = ''.join(p.get('student_text', p.get('text')) or '' for p in parts if p.get('kind') == 'text')
    request = re.fullmatch(r'(?:老师)?(?:请|麻烦)?(?:帮我)?(?:讲解?|分析|看)(?:一下|下|一讲)?(?:这篇)?(?:阅读)?([A-D])篇[吧吗嘛呀啊。？！!?]*',
                           re.sub(r'\s+', '', words), re.I)
    if not request:
        return None
    photos = [p for p in parts if p.get('kind') == 'image']
    if not photos:
        return None
    sections = [_DATA.get('ink_reviews', {}).get(fingerprint(p), {}).get('阅读理解', {}) for p in photos]
    first = sections[0]
    if first.get('passage_label') == request[1].upper() and all(s == first for s in sections):
        return first
    return None


def _whole_ink_owner(title, photo, material, number):
    """Locate a split U2 passage by its printed title cue and numbered stem on the actual page."""
    def words(text):
        return ' ' + ' '.join(re.findall(r'\w+',text.casefold())) + ' '
    needle = words(title)
    if not needle.strip():
        return False
    if needle in words(str(material.get('material') or '')):
        return True
    sections = re.split(r'^\s*(?:[A-D]|Passage\s+[A-Z0-9]+)\s*$',photo.get('text') or '',flags=re.M)
    stem = re.compile(rf'^\s*(?:[A-D]\s*[.．]?\s*)?{re.escape(number)}\s*[.．、]\s*(?:what|how|why|which|who|where|when|according)\b',
                      re.I | re.M)
    owners = [part[:match.start()] for part in sections if (match := stem.search(part))]
    return len(owners) == 1 and needle in words(owners[0])


def _reference_letters(search, photos, printed):
    """Read a provider key only when the stem and all four labeled options match the checked paper."""
    from .search import parse_key
    def words(text):
        return re.findall(r"[a-z0-9]+", str(text).casefold())
    pages = {fingerprint(p) for p in photos}
    letters = set()
    for record in (search or {}).get('images', []):
        if record.get('image_sha256') not in pages:
            continue
        candidates = {c.get('hint_id'): c for c in record.get('candidates') or []}
        for match in record.get('matches') or []:
            candidate = candidates.get(match.get('candidate_id')) or {}
            rows = [r for r in candidate.get('questions') or []
                    if isinstance(r.get('options'), dict) and words(r.get('stem')) == words(printed['stem'])
                    and all(words((r.get('options') or {}).get(k)) == words(v)
                            for k, v in printed['options'].items())]
            if len(rows) == 1 and str(rows[0].get('number', '')).isdigit():
                letter = parse_key(match.get('answer_key')).get(int(rows[0]['number']))
                if letter in ('A', 'B', 'C', 'D'):
                    letters.add(letter)
    return letters


def reviewed_ink_notes(photos, kind, numbers, *, whole_material='', grading=None, search=None):
    """Report observed ink and separately attributed answers for the selected printed questions."""
    notes = []
    for photo in photos:
        section = _DATA.get('ink_reviews', {}).get(fingerprint(photo), {}).get(kind, {})
        selected = numbers
        if not selected and whole_material and section:
            selected = []
            for n in section['items']:
                title = section.get('owners', {}).get(n, section['title'])
                label = section.get('passage_label')
                if (title and re.search(r'(?<![A-Za-z0-9])' + re.escape(title) + r'(?![A-Za-z0-9])', whole_material, re.I)
                        or label and re.search(r'(?<![A-Za-z])' + re.escape(label) + r'\s*篇', whole_material, re.I)):
                    selected.append(int(n))
        for number in sorted(selected, key=int):
            row = section.get('items', {}).get(str(number))
            if not row:
                continue
            facts = []
            if row.get('handwritten_suffix'):
                facts.append(f'黑笔在括号词旁补写 {row["handwritten_suffix"]}，合起来是 {row["student"]}')
            elif 'student' in row:
                label = '黑笔原填 ' if kind == '语法填空' else '黑笔原选 '
                facts.append(label + ('看不清' if row['student'] == '?' else row['student']))
            if 'mark' in row:
                facts.append('批改 ' + row['mark'])
            if row.get('correction_unclear'):
                facts.append('红笔订正未能辨清')
            elif row.get('correction'):
                facts.append('红笔订正 ' + row['correction'])
            notes.append(f'图{photo["image_number"]}{kind}第{number}题：' + '，'.join(facts) + '。')
            if kind == '阅读理解' and search and row.get('correction') in ('A', 'B', 'C', 'D'):
                target = str(number)
                printed = checked_print_rows(photos, kind, {target}).get(target)
                if printed:
                    letters = _reference_letters(search, photos, printed)
                    if letters - {row['correction']}:
                        notes.append(f'第{target}题卷面红笔为 {row["correction"]}；搜题同题干、同序选项的参考答案为 '
                                     + '、'.join(sorted(letters)) + '。两处有分歧，结合题干所问和指定段落辨析。')
            if row.get('confirmed_answer'):
                notes.append(f'第{number}题已确认的本卷答案为 {row["confirmed_answer"]}. {row["option_text"]} '
                             f'同篇原文依据：“{row["printed_evidence"]}”。')
    if kind == '阅读理解' and grading:
        requested = {str(n) for n in numbers}
        by_id = {p['id']: p for p in photos if p.get('id') is not None}
        located = {}
        for record in grading.get('images', []):
            photo = by_id.get(record.get('message_id'))
            if not photo or record.get('status') != 'GRADED':
                continue
            for material in record.get('materials', []):
                for row in material.get('items', []):
                    n = str(row.get('number') or '')
                    if n.isdigit():
                        located.setdefault(n, []).append((photo, material, row))
        for n, observations in located.items():
            for photo, material, row in observations:
                title = row.get('photographed_title')
                if title and row.get('correction') in ('A','B','C','D') and (
                        n in requested or whole_material and title.casefold() in whole_material.casefold()):
                    notes.append(f'图{photo["image_number"]}{kind}第{n}题：卷面另写红 {row["correction"]}，黑笔原选待核。')
            if len(observations) != 1:
                continue
            photo, material, row = observations[0]
            if n in requested and material.get('type') == kind and row.get('margin_letter') in ('A','B','C','D'):
                notes.append(f'图{photo["image_number"]}{kind}第{n}题：题旁红字 {row["margin_letter"]}，本图未见黑笔原选。')
                continue
            if n not in requested:
                # For a whole-passage question, bind the photographed mark to the named passage.
                if not row.get('bottom_pair_verified') or not _whole_ink_owner(whole_material,photo,material,n):
                    continue
            if material.get('type') not in ('其他', kind) or not (row.get('paired_mark_verified') or row.get('margin_letter_verified')):
                continue
            if n in _DATA.get('ink_reviews', {}).get(fingerprint(photo), {}).get(kind, {}).get('items', {}):
                continue
            letter = row.get('correction')
            if row.get('mark') != '错' or letter not in ('A','B','C','D') or row.get('correction_unclear'):
                continue
            original = row.get('student')
            black = (f'原选 {original}，' if row.get('margin_original_verified') and not row.get('original_uncertain')
                     and original in ('A','B','C','D') else '')
            notes.append(f'图{photo["image_number"]}{kind}第{n}题：{black}卷面订正 {letter}。')
    return '\n'.join(notes)


def restore_grading(grading, catalog):
    """Restore earlier DB checkpoints in memory before classification or generation."""
    records = (grading or {}).get('images', [])
    if not records:
        return grading
    by_id = {p.get('id'): p for p in catalog}
    changed = False
    out = []
    for record in records:
        page = by_id.get(record.get('message_id'), {})
        original = page_grade(page)
        if original:
            changed = True
            record = dict(record, **original)
        else:
            from .cloze_context import checked_marks
            if page.get('image_path') and record.get('source_key') and record.get('desk_ink_checked') != 2 and (
                    record.get('red_marks') == 2 or record.get('desk_ink')):
                from .grading import _review_desk
                from copy import deepcopy
                updated = deepcopy(record)
                if _review_desk(updated, page['image_path'], record['source_key']):
                    record = updated
                    changed = True
            checked = reviewed_ink(checked_marks(record, page), page)
            changed |= checked is not record
            record = checked
        out.append(record)
    if changed:
        from .grading import headline
        grading = dict(grading, images=out)
        grading['note'] = headline(grading)
    return grading


def photo_only_plan(question):
    own = [p for p in question.get('parts', []) if p.get('role') != 'context']
    if (not own or any(p.get('kind') != 'image' or p.get('quoted') for p in own)
            or question.get('resend') or (question.get('intent') or {}).get('category', 1) != 1):
        return None
    pages = [p for p in question.get('image_catalog', []) if p.get('question_id') == question.get('id')]
    if len(own) != 2 or len(pages) != 2 or not question.get('id'):
        return None
    indexed = {fingerprint(p): p['image_number'] for p in pages}
    if set(indexed) != {RECOMMEND, GESTURES} or set(p['id'] for p in pages) != set(p['id'] for p in own):
        return None
    tasks = [dict(type=kind, material=name, targets=','.join(rows), images=[indexed[d] for d in sources],
                  focus='按实际订正的空或题，结合本篇原文逐项讲解。', checked_section=name)
             for name, (kind,sources,_,rows) in SECTIONS.items()]
    return dict(needs_answer=True, type='阅读理解', targets='1,2,4,5,6,8', reason='按三篇原卷的实际订正逐篇讲解。',
                context_missing=False, tasks=tasks,
                context_plan=dict(scope='specific', source_question_ids=[question['id']], coverage=[]))


def _applicable(question, task):
    section = SECTIONS.get((task or {}).get('checked_section'))
    if not section or task.get('type') != section[0]:
        return {}
    pages = {p['image_number']: p for p in question.get('image_catalog', [])}
    selected = [pages.get(i, {}) for i in task.get('images', [])]
    if {fingerprint(p) for p in selected} != set(section[1]):
        return {}
    wanted = {str(n) for n in question_numbers(task.get('targets') or '')}
    return {n: row for n, row in section[3].items() if n in wanted} if wanted <= section[3].keys() else {}


def material_items(question, task, numbers):
    rows = _applicable(question, task)
    passage = '\n'.join(PRINTED.get((task or {}).get('checked_section'), ()))
    return {
        n: dict(passage=passage if choices else stem, stem=stem if choices else f'第{n}空', options=_options(row))
        for n, row in rows.items() if n in numbers for stem, choices, _, _ in (row,)
    }


def source_text(question, task):
    rows = _applicable(question, task)
    if not rows:
        return ''
    text = [f'【本篇印刷原文、题干和本卷选项：{task["material"]}】']
    text += [f'第{i}段 {p}' for i, p in enumerate(PRINTED.get(task['checked_section'], ()), 1)]
    if task['type'] == '七选五':
        text += [f'{letter}. {choice}' for letter, choice in GAP_BANK.items()]
    for n, (stem, choices, _, _) in rows.items():
        text.append(f'第{n}题：{stem}')
        if choices:
            text += [f'{c}. {words}' for c, words in zip('ABCD', choices)]
    return '\n'.join(text)


_HEADING = re.compile(
    r'(?:^|(?<=[\n。！？：]))[ \t]*(?:\*\*|【)?(?:再回到|回到|先说|再说|再看|先看|接着看|最后看)?'
    r'(?:第\s*(\d{1,3})\s*(?:小?题|空)|(\d{1,3})\s*(?:[.．、](?!\d)|题|空|(?=选|填)))'
)


def _options(row):
    return dict(zip('ABCD', row[1])) if row[1] else GAP_BANK


def _wrong_quote(text, row):
    # Accept abbreviated or paraphrased choices. Only an exact distinctive
    # quote from a competing option proves that the label was attached wrongly.
    def tokens(value):
        return re.findall(r'[a-z]+', value.lower())

    quote = tokens(text)
    if not quote:
        return False
    matching = {letter for letter, value in _options(row).items()
                if tokens(value)[:len(quote)] == quote}
    return len(matching) == 1 and row[2] not in matching and len(quote) >= 2


def _paragraph(n, row):
    _, choices, letter, why = row
    return f'第{n}{"题" if choices else "空"}选 {letter}。{_options(row)[letter]}\n\n{why}'


# Known wrong phrasings in earlier answers on these papers -> the checked wording (pattern, replacement).
_SOURCE_CORRECTIONS = {(name, n): tuple(tuple(pair) for pair in pairs)
                       for name, rows in _DATA['source_corrections'].items() for n, pairs in rows.items()}


def reading_events(question, task):
    """Use a reviewed reading only when its photos, options and event sequence all match."""
    from .semantic_review import event_evidence, reading_transcript, review_kind
    from .segments import missing_targets
    if review_kind(task) != '阅读理解':
        return {}
    wanted = set(missing_targets(task.get('targets'), ''))
    selected = set(task.get('images') or [])
    photos = [p for p in question.get('image_catalog') or [] if p.get('image_number') in selected]
    if {p['image_number'] for p in photos} != selected:
        return {}
    sheet = reading_transcript(photos, wanted) if wanted else None
    if not sheet:
        return {}
    passage = '\n'.join(sheet['paragraphs'])
    found = {}
    for n in wanted & sheet['questions'].keys():
        row = sheet['questions'][n]
        fact = row.get('reviewed_event')
        if not fact:
            continue
        event = event_evidence(passage, row['stem'])
        choices = row.get('options') or {}
        if (fact['finding'] in event and passage.find(fact['later']) >= passage.index(event) + len(event)
                and choices.get(fact['choice']) == fact['option'] and choices.get(fact['marked']) == fact['marked_option']):
            found[n] = fact
    return found


def repair_reading_events(body, summary, facts, *, single=False):
    """Amend the conflicting numbered interpretation, preserving neighbouring lessons verbatim."""
    from .segments import ACCEPTED, INFERRED, PICK, _choice_conclusions
    settled = set()
    for n, fact in facts.items():
        right = fact['choice']
        # Keep the whole printed option; summary_items intentionally truncates long English options.
        heading = r'(?:第\s*)?(\d{1,3})(?!\d)\s*(?:小?题)?\s*[是选填为：:.、]?\s*'
        marks = list(re.finditer(r'(?:^|(?<=[,，；;\n]))[ \t]*' + heading, summary))
        rows = [(m.end(), marks[i+1].start() if i+1 < len(marks) else len(summary))
                for i, m in enumerate(marks) if m[1] == n]
        if len(rows) != 1:
            continue
        start, end = rows[0]
        value = summary[start:end].rstrip(' \t\r\n,，；;')
        letter = re.match(r'([A-D])(?![A-Za-z])', value)
        if not letter:
            continue
        words = value[letter.end():].strip(' .．').casefold()
        bad_summary = letter[1] != right or (words and not fact['option'].casefold().startswith(words))
        headings = list(_HEADING.finditer(body))
        spans = [(m.start(), headings[i+1].start() if i+1 < len(headings) else len(body))
                 for i, m in enumerate(headings) if (m[1] or m[2]) == n]
        if not headings and single and not (set(re.findall(r'(?:第\s*)?(\d{1,3})\s*[题空]', body)) - {n}):
            spans = [(0, len(body))]
        if (len(spans) != 1 or
                (not single and {m[1] for m in marks} != {m[1] or m[2] for m in headings})):
            continue
        parts = [body[a:b] for a,b in spans]
        # Reporting a handwritten or student-supplied letter is not an endorsement.
        own = [re.sub(r'(?:你(?:提到|说|给出)的?|你们老师(?:说|给出)的?|题旁|手写|红笔|卷旁)[^。！？\n；;]{0,15}?'
                      r'(?:(?:正确)?答案[是为]|[写标]的?是?|选|为)\s*[A-D](?![A-Za-z])', '', p) for p in parts]
        claims = set(_choice_conclusions(own, (PICK, INFERRED, ACCEPTED)))
        wrong_claim = claims - {right}
        printed_key = any(re.search(r'(?:官方|印刷的?|书后)(?:的)?(?:标准)?答案(?:[是为]|选)\s*[A-D]', p) for p in own)
        if bad_summary:
            summary = summary[:start] + f'{right} {fact["option"]}' + summary[start+len(value):]
        supported = right in claims or any(re.search(re.escape(right) + r'\s*(?:项)?[^。！？\n]{0,12}对得上', p) for p in own)
        if wrong_claim or printed_key or (bad_summary and not supported):
            replacement = f'第{n}题按题干和原文选 {right}。' + fact['explanation']
            a, b = spans[0]
            end = a + len(body[a:b].rstrip())
            body = body[:a] + replacement + body[end:]
            settled.add(n)
        elif supported and any(fact['finding'].casefold() in p.casefold() for p in parts):
            settled.add(n)
    return body, summary, settled


def finish_answer(question, task, body, summary):
    """Correct a demonstrable conflict or missing item and retain other explanations."""
    events = reading_events(question, task)
    if events:
        body, summary, _ = repair_reading_events(body, summary, events, single=len(question_numbers(task['targets'])) == 1)
    rows = _applicable(question, task)
    if (task or {}).get('type') == '七选五':
        from .gap_review import repair_bank_grammar
        # Both routes require the original photos. Ordinary OCR may contain
        # a partial bank or splice the facing column into a candidate.
        banks = [item['options'] for item in (task.get('_gap_print') or {}).values()]
        if rows:
            body = repair_bank_grammar(body, GAP_BANK)
        elif banks and all(bank == banks[0] for bank in banks):
            body = repair_bank_grammar(body, banks[0])
    if not rows:
        return body, summary
    from .segments import _choice_conclusions, PICK, INFERRED, ACCEPTED, scoped_choices
    marks = list(_HEADING.finditer(body or ''))
    seen, replaced, chunks = set(), set(), []
    changed = False
    if marks:
        chunks.append(body[:marks[0].start()].rstrip())
    elif body:
        chunks.append(body)
    pieces = []
    for i, heading in enumerate(marks):
        n = heading[1] or heading[2]
        end = marks[i+1].start() if i+1 < len(marks) else len(body)
        fragment = body[heading.start():end].strip()
        pieces.append((n, heading, end, fragment))
    # A previous release appended its stock explanation when it failed to
    # recognise headings such as 先说第5题 and 再回到第2题. Keep the actual
    # reasoning and remove only the identifiable duplicate fallback.
    original = {n for n, _, _, fragment in pieces if n in rows and fragment != _paragraph(n, rows[n])}
    concluded = set()
    for n, heading, end, fragment in pieces:
        if n not in rows:
            # Here the plan is the exact, photo-only set of marked questions.
            continue
        if n in original and fragment == _paragraph(n, rows[n]):
            changed = True
            continue
        seen.add(n)
        row = rows[n]
        for pattern, correction in _SOURCE_CORRECTIONS.get((task['checked_section'], n), ()):
            fragment, count = re.subn(pattern, correction, fragment, flags=re.I)
            changed |= bool(count)
        letters = _choice_conclusions([fragment], (PICK, INFERRED, ACCEPTED))
        if not letters:
            label = re.match(r'^[\s】*：:，,]*([A-G])(?![a-zA-Z])', body[heading.end():end])
            letters = [label[1]] if label else []
        direct_quote = re.search(r'(?:选|填|答案是)\s*' + row[2] +
                                 r'(?![A-Za-z])[：:\s.。、“（(]+([A-Za-z][A-Za-z’\' —-]+)', fragment)
        incomplete = re.search(r'看不清|待定|需补[发拍]|请.{0,5}补[发拍]', fragment)
        if ((set(letters) - {row[2]}) or incomplete or
                (direct_quote and _wrong_quote(direct_quote[1], row))):
            if n not in replaced:
                chunks.append(_paragraph(n, row))
                replaced.add(n)
        else:
            if n not in concluded and not letters:
                # A cue such as “A说…同源替换对得上” can justify a choice
                # without ever naming it as the answer in the student text.
                claim = re.search(r'(?<![A-Za-z])' + row[2] +
                                  r'\s*(?:说|把|的|里|项)[^。！？\n]{0,200}(?:正好|对得上|对应|符合|接住|覆盖全文)', fragment)
                if claim:
                    fragment = fragment.rstrip() + f' 所以第{n}{"题" if row[1] else "空"}选 {row[2]}。'
                    changed = True
                    concluded.add(n)
            chunks.append(fragment)

    missing = rows.keys() - seen
    if missing:
        if task['type'] == '七选五' and not seen and not (body or '').strip():
            chunks.append(GAP_OPENING)
        chunks.extend(_paragraph(n, row) for n, row in rows.items() if n in missing)
    if changed or replaced or missing or any((h[1] or h[2]) not in rows for h in marks):
        body = '\n\n'.join(chunk for chunk in chunks if chunk)

    selected = scoped_choices(summary)
    if (len(selected) != len(rows) or {n for n, _, _ in selected} != rows.keys()
            or any(letter != rows[n][2] or _wrong_quote(text, rows[n]) for n, letter, text in selected)):
        summary = '，'.join(f'{n} {row[2]} {_options(row)[row[2]]}' for n, row in rows.items())
    return body, summary
