"""Conflicting published cloze readings verified against the photographed paper."""
from pathlib import Path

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
