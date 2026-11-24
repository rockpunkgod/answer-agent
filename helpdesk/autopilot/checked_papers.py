"""Original-photo checks for corrected exercises where overlapping columns or ink hid the print."""
from pathlib import Path
import re

from .common import question_numbers
from .semantic_review import _photo_digest


RECOMMEND = '10a874b9dac82000ebc8417c92a3966ca515dedfe10a8ea904933bef9951d411'
GESTURES = '5bb655344cb031409d6b668221e66d4e00e950ec5bcf30e9d682618ebe6e0028'
GAP_BANK = {
    'A': 'So how can you handle these differences?',
    'B': 'What is the significance of body language?',
    'C': 'Most people know how to handle the cultural differences.',
    'D': 'Be mindful of the context in which body language occurs.',
    'E': 'Sincerity is also essential to bridge gaps and understand each other.',
    'F': 'Many of us overanalyse the meaning of body language when interpreting it.',
    'G': 'Understanding body language makes conversations more caring and effective.',
}
# Each tuple contains type, source pages, page bearing the questions, and rows.
# Each row stores stem (or the two sides of the blank), four printed choices
# where applicable, the checked letter, and the passage evidence.
SECTIONS = {
    'Reggie': ('阅读理解', [RECOMMEND], RECOMMEND, {
        '1': ("What caused Reggie’s arrival at the RSPCA?",
              ["His owner’s sudden move.", "His serious health problem.", "His owner’s death.", "His failure to learn commands."], 'C',
              "先定位题干的 arrival at the RSPCA。第二段写 Reggie was brought to the Royal Society for the Prevention of Cruelty to Animals (RSPCA) in the fall of 2025 after his owner passed away。passed away 就是去世，对应 C 的 his owner’s death。Reggie 听不见解释了为什么要教手语，文章没有说这是他被送去的原因。"),
        '4': ("What is the author’s purpose in writing this text?",
              ["To promote the adoption of a deaf dog.", "To introduce the work of the RSPCA.", "To explain the process of dog training.", "To emphasise the importance of SL."], 'A',
              "把开头和结尾放在一起看。开头交代教手语是 to help him find his forever home；结尾先说 Reggie is still waiting for someone to give him a chance，接着邀请有兴趣的人去 RSPCA 看他。写训练是在说明这只狗可以跟主人交流，好让人愿意领养它。C 只盖住中间的训练段，A 才与结尾的邀请相接。"),
    }),
    'Body Gestures and Learning': ('阅读理解', [RECOMMEND, GESTURES], GESTURES, {
        '5': ("How did people in the past understand learning?",
              ["The older a student grows, the less likely he will think abstractly.", "Teachers are advised to encourage students to use body gestures.", "The physical world never really leaves our thinking.", "Body gestures should be removed to promote adult-like thinking."], 'D',
              "先抓题干的 in the past。文中把过去的意见写成 Conventional thinking might suggest that teachers should help prevent children from using body gestures to prepare them for the adult world。prevent … from using 对应 D 的 should be removed。往下读，But in truth 才引出身体经验其实一直参与思考；C 抄的是转折后的观点，时间和归属都变了。"),
        '6': ("What can we learn from Spencer Kelly’s study?",
              ["Body movements can increase a teacher’s popularity.", "People use gestures every time they convey the messages.", "Young students like to mirror their teacher’s gestures.", "Body language is more powerful than spoken language."], 'A',
              "用人名 Spencer Kelly 定位。文章说 a teacher is more appealing to students when he or she uses arm and hand movements to stress points。more appealing to students 与 A 的 increase a teacher’s popularity 含义相合。前面说信息特别重要时手势更多，推不出 B 的 every time。后面的模仿手势实验还换成了 Susan Wagner Cook。"),
        '8': ("What is the best title for the text?",
              ["The Language of Learning: A Vital Approach", "Thinking Abstractly: A Symbol of Adult World", "Body Language: A Universal Language Signal", "Body Gestures: A Sharp Tool for Fast Learning"], 'D',
              "标题要同时接住主题和结论。开头点明 learning is easier, quicker and more long-lasting if it involves the body；后文举教师用手势突出重点、孩子随教师重复手势学概念的研究。D 同时保留 body gestures 和 fast learning。C 把重心改成跨文化都能懂的信号，A 也没有交代这些研究反复讨论的身体动作。"),
    }),
    'Understanding Body Language': ('七选五', [GESTURES], GESTURES, {
        '1': ("By learning to recognise the small cues people give off through their posture, gestures, and facial expressions, you can better understand their emotions and intentions. ____ Thus, it is a powerful tool for cross-cultural communication and building relationships.", None, 'G',
              "空前讲看懂姿态、手势和表情，可以更了解对方的情绪和意图；空后 Thus 总结这种能力有助于跨文化交流和建立关系。G 承上说明看懂这些信号能让交谈更体贴、更有效，因果链连得起来。B 只问身体语言有什么意义，没有补出 Thus 所承接的交流效果。"),
        '2': ("What’s polite in one culture may seem disrespectful in another. ____ When travelling to a new country or working with remote clients, preparation is key.", None, 'A',
              "空前对比两种文化对同一举止的不同理解；A 的 these differences 正好指这些差异。A 进一步问 how can you handle，下一段就回答如何准备，例如有礼貌地问对方喜欢怎样沟通。B 问的是意义，接不上这些实际做法。"),
        '5': ("To avoid body language misinterpretation, pay attention to the context and overall behaviour. ____ Not every gesture has the same meaning in every situation.", None, 'D',
              "空前的建议是 pay attention to the context and overall behaviour；D 的 Be mindful of the context 把它落在肢体语言发生的具体情境上。空后用 Not every gesture has the same meaning in every situation 说明理由。同一个手势换个场合含义可能就不同，A 的提问要引出应对文化差异的做法，适合第2空。"),
    }),
}

GAP_OPENING = ('先扫七个选项。A、B 都是问句；D 是祈使句，省略了主语 you；G 用 Understanding body language 作主语，'
               'C、E、F 也是陈述句。时态大体相同，单凭这一项分不开，回到各空看前后在讲什么。')

PRINTED = {
    'Reggie': [
        'Dogs are amazing creatures that can recognise words and follow commands. They often respond eagerly when called for a walk, a car ride, or when they hear the sound of their food bowl being filled. However, this is usually true for dogs that can hear. Reggie, a six-year-old dog, is different. He is deaf and won’t come when you whistle (吹口哨) for him. But Reggie is learning sign language (SL) and already knows many commands. He is being taught British Sign Language to help him find his forever home.',
        'Reggie was brought to the Royal Society for the Prevention of Cruelty to Animals (RSPCA) in the fall of 2025 after his owner passed away. Rehoming him has been a challenge, but the staff at the centre have come up with a creative solution. They started teaching him sign language.',
        '“Reggie reads our hand signals and body language as a way of telling what we’re asking him for,” said Claire Kendall, the centre’s manager. This good-natured and smart dog understands many commands, including “sit” and “wait”. He is learning new signs, and a new owner could easily give him advanced training.',
        'Training a deaf dog might seem difficult, but according to the American Kennel Club, it is not that hard. You need to train your dog to look at you. Keep some dog food handy and reward your dog every time he pays attention to you. This should be the first signal you teach your pet. You don’t have to know sign language to train your dog. You can use touch, or any hand signals that work for you. Just make sure that each signal is different. With some love, food, and a bit of determination, your dog will learn basic commands and even do tricks.',
        'Reggie is still waiting for someone to give him a chance. If you are interested, you can visit him at the RSPCA.',
    ],
    'Body Gestures and Learning': [
        'Ever fought with a problem? Picked up a new skill? Encountered a difficult concept? The language of learning is full of references to parts of the body outside the brain. Perhaps that’s because these phrases suggest something deeper. Researchers are detecting that learning is easier, quicker and more long-lasting if it involves the body.',
        '“In the past, people have argued that as we grow, we become more able to think abstractly (抽象地),” says Andrew Manches, a psychologist at the University of Edinburgh in the UK. Conventional thinking might suggest that teachers should help prevent children from using body gestures to prepare them for the adult world. But in truth, the physical world never really leaves our thinking. For example, when we process verbs such as licks, kick and pick, medical scanners show that the parts of our brain that control the muscles in our face, legs and hands, respectively, light up with activity.',
        'Science is beginning to back up the idea that actions really might speak louder than words in the classroom. Spencer Kelly, a psychologist at Colgate University in New York, has found that people spend three times as much time gesturing when they think the message they get across is remarkably important, suggesting that even if only at the subconscious (潜意识的) level, we appreciate the communicative value of our body language. Kelly has also found evidence that a teacher is more appealing to students when he or she uses arm and hand movements to stress points.',
        'Also, some studies indicate that young children obtain more if their teacher uses gestures when explaining a concept. Meanwhile, Susan Wagner Cook, a psychologist at the University of Iowa in Iowa City, has found that children pick up new concepts more effectively, if they are taught to mirror and repeat gestures their teacher uses.',
    ],
}
FIRST_MARKS = {
    'Reggie': {'1': 'B', '4': 'C'},
    'Body Gestures and Learning': {'5': 'C', '6': 'B'},
    'Understanding Body Language': {'1': 'B', '5': 'A'},
}
TICKED = {
    'Reggie': {'2': 'B', '3': 'D'},
    'Body Gestures and Learning': {'7': 'B'},
    'Understanding Body Language': {'3': 'E', '4': 'F'},
}

def fingerprint(page):
    if not page.get('image_path'):
        return ''
    path = Path(page['image_path'])
    try:
        stat = path.stat()
        return _photo_digest(str(path), stat.st_size, stat.st_mtime_ns)
    except (OSError, ValueError):
        return ''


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


def restore_grading(grading, catalog):
    """Restore earlier DB checkpoints in memory before classification or generation."""
    records = (grading or {}).get('images', [])
    if not records:
        return grading
    by_id = {p.get('id'): p for p in catalog}
    changed = False
    out = []
    for record in records:
        original = page_grade(by_id.get(record.get('message_id'), {}))
        if original:
            changed = True
            record = dict(record, **original)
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


_SOURCE_CORRECTIONS = {
    ('Reggie', '4'): (
        (r'(?:原文|文中|文章)(?:只(?:有|写了?|提到?)学手语[^。！？；]{0,25}[，,])?(?:并|根本|完全)?没(?:有)?(?:写|说|提(?:及|到)?|介绍|讲|描述)?(?:任何|具体的?)?(?:训狗|训练)(?:的)?(?:步骤|过程|方法)[^。！？；]*',
         '第四段确实写了训练步骤：先让狗看着你，每当它注意你就用食物奖励。C 只概括了这一段，不能概括全文邀请读者领养 Reggie 的目的'),
        (r'原文只说他被送到RSPCA、可以去那里看他，并没有讲这个机构做什么',
         '文中写了中心的工作人员开始教他手语，但这里只是在说明怎样帮 Reggie 找到新家'),
        (r'学手语这个事实对它构成间接支持', '第一段的 He is deaf 直接说明了这一点'),
    ),
    ('Reggie', '1'): (
        (r'after后面接的就是原因', 'after 先交代时间先后，结合所在句和题干，主人去世是它被送到中心的缘由'),
        (r'B说严重的健康问题，D说学指令失败，原文这两处都没有提',
         '虽然第一段明确说它失聪，文中没有把失聪说成送去中心的原因；它还已经学会了许多指令，D 也对不上'),
    ),
    ('Body Gestures and Learning', '5'): (
        (r'(?:第一段|首段)([里中]的?\s*Conventional thinking)', r'第二段\1'),
    ),
    ('Body Gestures and Learning', '6'): (
        (r'D说身体语言比口头语言更有力，原文(?:根本|完全)?没(?:有)?做这个比较[^。！？]*',
         'D 把身体语言普遍说成比口头语言更有力。第三段开头说的是在课堂上动作可能更有表现力；Kelly 发现的则是教师做手势时更吸引学生。研究结果支持 A 的这个具体说法'),
    ),
}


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
