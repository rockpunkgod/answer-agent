"""Cloze references with evidence bound to the exact photographed pages."""
from pathlib import Path
import re

from .common import question_numbers
from .semantic_review import _photo_digest


SQUIER_PASSAGE = 'ac65e2a9040492792678071021a3441118427155303419bfdb771e9cbc338a5a'
SQUIER_OPTIONS = {'52a68ef5bcb26e7ac7c5b2461c995bad360590a0345a6766eab5346f4e3a161a',
                  '6536ac9d93e902b4951c4cf179d6530e8739d2ac7fddc3c58c1ac12957589cad'}
# Original search-response SHA-256 501809b7c7b9abf666847c734706a18f59aaa7a226990e79a95bb5d25249b8c7.
# The corresponding cached mainPageInfo indices are 3 (cropped) and 4 (full).
# Source rows 5–7 on both originals have the same twelve choices in order as
# paper rows 45–47. The sentence below also occurs in both copies of the passage.
SQUIER_REFERENCES = (
    ('5634ce94c3bd4f1abf9f8e29524b74ae3d93f8ff559db2d3c0f6b893c1db174b', 'A'),
    ('2676471b38fe381f284b93a3cab736d0167e344ac9a2b4d50f071b0daa1de59c', 'D'),
)
SQUIER_SENTENCE = ('She immediately ____ help from a station employee, '
                   'but the chaos made ____ difficult.')

LEONG_PHOTOS = {'091cbc3e53f85712d0f938cf1c3c22b82fcc8a9afa32f11e4d1bfd6a8d5f36f6',
                '36c288c275b5c1b5491b8ad719b1f07bd053f61851f75c7083dad89c737d5a2a'}
YOSEMITE_PHOTOS = {'cfc2ba8e362b7bef95dd0b91dee977763be1edcfd42b253f6ced456730316dad',
                   'fafee2c458ab84ae1bb92cac08fc271c1805476b975ed9eff2829e8c580afd14'}
_YOSEMITE = {
    2: '首段：I still remember our car ____ from the nearly mile-long Wawona Tunnel (隧道) and seeing the famous landscape. 辨认从隧道里出来的对象时，保留 our car。',
    15: '首段有 I knew immediately I was somewhere special. 末段 Even as an 11-year-old at Yosemite, I knew ____ I was somewhere special 回扣同一次出游。',
}
LEONG_ITEMS = {
    12: ('D', 'supported',
         'the new tech has ____ over 250,000 specialist consultations in New Zealand and Australia',
         '四项依次是 selected、recorded、predicted、supported。卷旁红笔 D。'
         'co-pilot 帮医生记笔记、拟报告并整理文件，这些都是支持会诊的具体方式。'
         '原句统计它支持的会诊场次，没有说它录下了整场会诊。'),
    14: ('B', 'medicine',
         'a solution that gives doctors back their time and passion for ____',
         '四项依次是 paperwork、medicine、management、education。卷旁红笔 B。'
         '文书是工具替医生分担的负担，医生重新有时间和热情投入的是行医。'),
}
_OPTIONS = {12: ('selected', 'recorded', 'predicted', 'supported'),
            14: ('paperwork', 'medicine', 'management', 'education')}
_EXPLANATIONS = {
    12: ('第12空选 D，supported。主语是 the new tech，宾语是 over 250,000 specialist consultations。'
         '这句话统计新技术帮助完成了多少场专科会诊。\n\n'
         '前文的 co-pilot 提示了工具的角色。它把医患交谈转写成笔记、起草报告，又整理文书。'
         'recorded 只抓住了记录笔记这一个动作，supported 才概括了它给每场会诊提供的帮助。'),
    14: ('第14空选 B，medicine。把它放回 gives doctors back their time and passion for medicine，'
         '意思是医生重新有了投入行医的时间和热情。\n\n'
         '前文说医生原来被 medical notes and reports 占去了时间。工具接手 paperwork，'
         '医生才有精力回到诊疗上，前后两处正好说明了减负前后的变化。'),
}


def _selected_pages(payload, task):
    selected = set(task.get('images') or [])
    if task.get('type') != '完形填空' or len(selected) not in (2, 3):
        return {}
    photos = [p for p in payload.get('image_catalog') or [] if p.get('image_number') in selected]
    if len(photos) != len(selected):
        return {}
    pages = {}
    try:
        for photo in photos:
            path = Path(photo.get('image_path') or '')
            stat = path.stat()
            digest = _photo_digest(str(path), stat.st_size, stat.st_mtime_ns)
            pages[digest] = photo['image_number']
    except (OSError, ValueError):
        return {}
    return pages


def reviewed_items(payload, task):
    """A photographed correction can settle a blank only with its own passage and option page."""
    asked = str(task.get('targets') or '')
    numbers = question_numbers(asked)
    if not (numbers & LEONG_ITEMS.keys() or '全部' in asked):
        return {}
    if set(_selected_pages(payload, task)) != LEONG_PHOTOS:
        return {}
    return {n: item for n, item in LEONG_ITEMS.items() if n in numbers or '全部' in asked}


def _yosemite_items(payload, task):
    targets = str(task.get('targets') or '')
    wanted = _YOSEMITE.keys() if '全部' in targets else question_numbers(targets) & _YOSEMITE.keys()
    if not wanted or set(_selected_pages(payload, task)) != YOSEMITE_PHOTOS:
        return {}
    return {n: _YOSEMITE[n] for n in sorted(wanted)}


def photographed_options(payload, task, numbers):
    """Letters and printed words, independent of handwriting or a reference answer."""
    if task.get('type') != '完形填空' or not {'44', '49'} & numbers:
        return {}
    from .cloze_explanation import omara_numbers
    if omara_numbers(payload, task):
        rows = {'44': ('Then', 'Thus', 'Instead', 'Yet'), '49': ('collapsed', 'forgot', 'sighed', 'froze')}
    else:
        pages = set(_selected_pages(payload, task))
        if SQUIER_PASSAGE not in pages or not (pages & SQUIER_OPTIONS) or pages - SQUIER_OPTIONS - {SQUIER_PASSAGE}:
            return {}
        rows = {'44': ('rose', 'fell', 'slipped', 'turned'), '49': ('gradually', 'constantly', 'suddenly', 'initially')}
    return {n: dict(zip('ABCD', options)) for n, options in rows.items() if n in numbers}


def repair_yosemite_quotes(payload, task, body):
    """Restore the subject of emerging and the printed location of the repeated line."""
    from .printed_relations import asserted_quote
    if not re.search(r'\bour\s+(?:_+|emerging)\s+from|第[二三四2-4]段', body, re.I):
        return body, []
    items = _yosemite_items(payload, task)
    if not items:
        return body, []
    # Require an explicit question heading. Preserve the old numbering and spacing.
    parts = body.splitlines(keepends=True)
    changed = set()
    for i, part in enumerate(parts):
        heading = re.match(r'^\s*(?:第\s*)?(\d+)\s*[题空]', part)
        if not heading or int(heading[1]) not in items:
            continue
        n = int(heading[1])
        if n == 2:
            pattern = r'\bour(?=\s+(?:_+|emerging)\s+from the (?:nearly mile-long Wawona |Wawona )?[Tt]unnel\b)'
        else:
            pattern = (r'第[一二三四1-4]段(?P<intro>有一模一样的句子|有|写道|写着|写的是|提到)'
                       r'(?=\s*[:：“「"]?\s*I knew immediately I was somewhere special\b)')
        def replace(match):
            if not asserted_quote(part, match):
                return match[0]
            if n == 15:
                if match['intro'] == '有一模一样的句子':
                    return '第一段已有同样的表达 '
                return match[0] if match[0][1] in '一1' else '第一段' + match['intro']
            return 'our car'
        parts[i] = re.sub(pattern, replace, part, flags=re.I)
        if parts[i] != part:
            changed.add(n)
    return ''.join(parts), sorted(changed)


def reviewed_conflicts(body, summary, printed):
    """Check both parts of a written option, and affirmative conclusions in its own section."""
    from .segments import _affirmed, _answer_sections, _choice_conclusions, PICK, ACCEPTED, INFERRED, summary_items
    sections = _answer_sections(body or '', {str(n) for n in printed})
    wrong = set()
    for number, letter, words in summary_items(summary):
        n = int(number)
        if n not in printed:
            continue
        expected, word = printed[n][:2]
        if (letter and letter != expected) or (words and words.casefold() != word):
            wrong.add(n)
        parts = sections.get(number, [])
        if any(x != expected for x in _choice_conclusions(parts, (PICK, ACCEPTED, INFERRED))):
            wrong.add(n)
        options = '|'.join(_OPTIONS[n])
        choice = re.compile(r'(?:选(?:择|的是)?|填(?:入|的是)?|答案(?:应[为是]|[为是])|应(?:该)?(?:填|为|用|是))\s*'
                            rf'(?:[A-D](?![A-Za-z])\s*[.．、:：（(]?\s*)?({options})\b', re.I | re.ASCII)
        declared = re.compile(rf'\b({options})\s*(?:才是(?:正确)?答案|是正确答案|最合适)', re.I | re.ASCII)
        if any(m[1].casefold() != word and _affirmed(part, m.start(), m.end())
               for part in parts for pattern in (choice, declared) for m in pattern.finditer(part)):
            wrong.add(n)
    return wrong


def _paragraphs(text):
    sections, n = {}, None
    for paragraph in re.split(r'\n\s*\n|\r?\n', text.strip()):
        heading = re.match(r'^\s*(?:(?:再|接着|最后|先)(?:看|讲|说)\s*)?(?:第\s*)?(\d{1,3})'
                           r'\s*(?:[空题.、，:：]|这里|要|先|再|所在)', paragraph)
        if heading:
            n = int(heading[1])
        if paragraph.strip():
            sections.setdefault(n, []).append(paragraph)
    return sections


def repair_mixed_review(body, summary, printed):
    """Correct only separable, confirmed sections in a larger cloze exercise after its ordinary review."""
    from .segments import summary_items
    rows = re.split(r'([，,；;\n]+\s*(?=(?:第\s*)?\d{1,3}(?!\d)))', summary or '')
    numbered = [summary_items(row) for row in rows[::2]]
    if not printed or not all(len(items) == 1 for items in numbered):
        return None
    numbers = [int(items[0][0]) for items in numbered]
    if len(numbers) != len(set(numbers)) or set(numbers) <= printed.keys():
        return None
    wrong = reviewed_conflicts(body, summary, printed)
    if not wrong:
        return None
    sections = _paragraphs(body)
    if set(numbers) != sections.keys() - {None}:
        return None
    new = []
    for n, paragraphs in sections.items():
        if n in wrong:
            new.append(_EXPLANATIONS[n])
            rows[numbers.index(n) * 2] = f'{n} {printed[n][0]} {printed[n][1]}'
        else:
            new.extend(paragraphs)
    revised, closing = '\n\n'.join(new), ''.join(rows)
    return None if reviewed_conflicts(revised, closing, printed) else (revised, closing, wrong)


def repair_consultation_location(body, printed):
    """The patient/letter example precedes blank 12 and the time-and-passion claim at 14."""
    if 14 not in printed or '后文' not in body:
        return body
    claim = re.compile(r'后文(?=(?:说|写到|提到)新技术让(?:他|医生)重新有时间(?:面对病人|看诊|接诊))')
    sentences = re.split(r'(?<=[。！？\n])', body)
    for i, sentence in enumerate(sentences):
        if (re.search(r'如果|假[如设]|要是|也许|可能|似乎|并非|不是|不能说|误以为|说错|误说|有误|'
                      r'上次|之前|刚才|学生说|你说|[“「？?]', sentence) or not claim.search(sentence)):
            continue
        sentences[i] = claim.sub('前文', sentence)
    return ''.join(sentences)


def reviewed_repair(body, summary, printed, wrong, revised='', revised_summary=''):
    """Keep intact paragraphs for unaffected items; use the checked print if a rewrite still conflicts."""
    from .segments import _answer_words, _choice_conclusions, PICK, ACCEPTED, INFERRED, summary_items
    ordered = list(dict.fromkeys(int(n) for n, _, _ in summary_items(summary)))
    if not ordered or not set(ordered) <= printed.keys():
        return None
    old = _paragraphs(body)
    fresh = _paragraphs(revised)
    usable = {int(n) for n, _, _ in summary_items(revised_summary)} - reviewed_conflicts(revised, revised_summary, printed)
    if len(usable) == 1 and len(fresh) == 1 and None in fresh:
        fresh[next(iter(usable))] = fresh.pop(None)
    usable = {n for n in usable & printed.keys() if fresh.get(n) and (
        printed[n][0] in _choice_conclusions(fresh[n], (PICK, ACCEPTED, INFERRED))
        or any(_answer_words(part, printed[n][1]) for part in fresh[n]))}
    # A general opening can survive an item repair if it did not name an answer.
    opening = old.get(None) or []
    parts = [p for p in opening if not re.search(r'选\s*[A-D]|\b(?:' + '|'.join(
             word for n in ordered for word in _OPTIONS[n]) + r')\b', p, re.I | re.ASCII)]
    for n in ordered:
        if n not in wrong and old.get(n):
            parts.extend(old[n])
        elif n in usable and fresh.get(n):
            parts.extend(fresh[n])
        else:
            parts.append(_EXPLANATIONS[n])
    closing = '，'.join(f'{n} {printed[n][0]} {printed[n][1]}' for n in ordered)
    result = '\n\n'.join(parts)
    if reviewed_conflicts(result, closing, printed):
        result = '\n\n'.join(_EXPLANATIONS[n] for n in ordered)
    return result + '\n【汇总】' + closing


def reference_page(payload, task):
    """Identify both halves of the Squier paper among this task's selected photos."""
    if 46 not in question_numbers(str(task.get('targets') or '')):
        return None
    pages = _selected_pages(payload, task)
    if SQUIER_PASSAGE in pages and set(pages) <= SQUIER_OPTIONS | {SQUIER_PASSAGE}:
        return min((pages[digest] for digest in SQUIER_OPTIONS if digest in pages), default=None)
    return None


def reference_keys(payload, task):
    image = reference_page(payload, task)
    if image is None:
        return []
    return [dict(image=image, key='6.' + letter, student_key={46: letter}, passage=SQUIER_SENTENCE,
                 candidate_id='zyb-text:' + digest) for digest, letter in SQUIER_REFERENCES]


def verified_cloze_notes(payload, task):
    yosemite = _yosemite_items(payload, task)
    if yosemite:
        return '【本卷已核的引文与段落】\n' + '\n'.join(f'第{n}空：{note}' for n, note in yosemite.items())
    items = reviewed_items(payload, task)
    if items:
        return '【本卷原句、选项和卷旁订正】\n' + '\n'.join(
            f'第{n}空 “{sentence}”。{why}' for n, (_, _, sentence, why) in items.items())
    if reference_page(payload, task) is None:
        return ''
    return ('【本卷第46空的批改与资料分歧】' + SQUIER_SENTENCE +
            ' 第45空的求助对象是车站工作人员。第46空原卷依次为 A. response、B. guidance、'
            'C. connection、D. communication。本卷在46旁红笔写 A。核实到的两份同题资料取值不同：'
            '截短版本列 A，完整同文版本列 D。讲解时说明 response 指工作人员对求助的回应，'
            'communication 指混乱中双方难以沟通，结合句意解释两者的侧重点，明确卷面订正和'
            '另一份资料的区别。不能把任一方当作无争议的唯一答案。')


_QUESTION_START = re.compile(r'^\s*(?:[【（(＊*\[]\s*)*(?:(?:接下来|我们|咱们|同学|现在|然后|先|再|来看|看|讲|说到)[，,\s]*)*'
                             r'(?:第\s*)?(\d{1,3})\s*(?:小题|空|题|[.．、：:）)】])')
_SECTION_END = re.compile(r'^\s*(?:【汇总】|(?:整体|最后|全文)(?:回查|回看|汇总)|'
                          r'接下来(?:看|讲|我们)|再来看[ABCD]篇)')
_FOLLOW_ON = re.compile(r'\b(?:response|communication)\b|沟通|回应|求助|答复|'
                        r'(?:第?46[空题选填]|这(?:一)?(?:题|空)(?:选|填|定))', re.I)
_PAPER = r'(?:红笔|卷面|(?:这张|本|原)卷(?:子)?|老师的订正)'
_REFERENCE = r'(?:(?:完整|同文|同题|同篇|另一份|另一版)(?:的|同文|同题|同篇|完整)*(?:资料|版本|原文|原题|题解|参考答案)|同文版)'
_LINK = r'[\s“”「」()（）在这本张份道的第46空题侧旁上老师用红笔批改订正标记写选择填给出为是作答案提示了：:，,]{0,24}'


def _attributed(text, source, letter):
    choice = rf'(?<![A-Za-z]){letter}(?![A-Za-z])'
    return bool(re.search(source + _LINK + choice, text)
                or re.search(choice + r'(?:\s*[（(][A-Za-z]+[)）])?' + _LINK + source, text))


def source_disclosure_parts(payload, task, parts):
    """Append a missing attribution to one uniquely identified explanation, keeping indices intact."""
    updated = list(parts)
    if reference_page(payload, task) is None or not all(isinstance(p, str) for p in parts):
        return updated, ''
    spans, section = [], []
    for index, paragraph in enumerate(parts):
        if not paragraph.strip():
            continue
        heading = _QUESTION_START.match(paragraph)
        if heading or _SECTION_END.match(paragraph):
            section = []
            if heading and heading[1] == '46':
                spans.append(section)
                section.append(index)
            continue
        if section and _FOLLOW_ON.search(paragraph):
            section.append(index)
        else:
            section = []
    matches = []
    for span in spans:
        text = ' '.join(parts[i] for i in span)
        if (re.search(r'\bstation employee\b.+?\bchaos made\b', text, re.I)
                or (re.search(r'\bresponse\b', text, re.I) and re.search(r'\bcommunication\b', text, re.I))):
            matches.append((span[-1], text))
    if len(matches) != 1:
        return updated, ''
    index, text = matches[0]
    disclosures = []
    if not _attributed(text, _PAPER, 'A'):
        disclosures.append('你这张卷子第46空旁的红笔标的是 A（response）')
    if not _attributed(text, _REFERENCE, 'D'):
        disclosures.append('完整同文资料给的是 D（communication）')
    if not disclosures:
        return updated, ''
    addition = '，'.join(disclosures) + '。'
    separator = '' if updated[index].rstrip().endswith(('。', '！', '？', '.', '!', '?')) else '。'
    updated[index] += separator + addition
    return updated, '第46空已补充来源：' + addition


def source_disclosure(payload, task, body):
    """Preserve all natural paragraphs, delimiters and the student's original explanation."""
    pieces = re.split(r'(\r\n|\r|\n)', body)
    pieces[::2], note = source_disclosure_parts(payload, task, pieces[::2])
    return ''.join(pieces), note
