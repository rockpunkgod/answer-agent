"""Conflicting published cloze readings verified against the photographed paper."""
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


def reference_page(payload, task):
    """Identify both halves of the reviewed paper among this task's selected photos."""
    if task.get('type') != '完形填空' or 46 not in question_numbers(str(task.get('targets') or '')):
        return None
    selected = set(task.get('images') or [])
    if len(selected) not in (2, 3):
        return None
    photos = [p for p in payload.get('image_catalog') or [] if p.get('image_number') in selected]
    if len(photos) != len(selected):
        return None
    pages = {}
    try:
        for photo in photos:
            path = Path(photo.get('image_path') or '')
            stat = path.stat()
            digest = _photo_digest(str(path), stat.st_size, stat.st_mtime_ns)
            pages[digest] = photo['image_number']
    except (OSError, ValueError):
        return None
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
