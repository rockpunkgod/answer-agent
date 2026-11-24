"""Passage and blank positions of corrections independently read on original photos."""
from pathlib import Path

from .semantic_review import _photo_digest


# Store the positions of actual changes, excluding ticks and black student edits.
# The Qin opera passage continues at the top of the next page. Its 62 and 63
# each have a red insertion, even though the old grading record missed both.
_QIN = ('秦腔 Qinqiang Opera', '秦腔', 'Qinqiang', 'Qin Xiaoya', '虚拟戏曲', '广州市高三阶段练习',
        'interact with netizens', 'technology that is injected')
_PAGES = {
    '45b155584cb1b1aee9072c9acbf0a49d2a4dc039d2155f0091a939590cb54746': [(_QIN, (57, 60))],
    'b72056362cba1a85d11354ea05e73db325622da431300eaf4768d731421c836d': [
        (_QIN, (62, 63)),
        (('毛笔 The ink brush', '毛笔', 'ink brush', '书法', '金太阳'), (57, 63, 64)),
        (('中式糕点 Chinese pastries', '糕点', '中式甜点', 'Chinese pastries', '上进领航'), (56, 57, 59, 64)),
    ],
    '8eebab5f87324d9453ba531c014d3bbf6fc6f45af0fc2611d5889b4cee37d3d2': [
        (('广式点心 Dim sum', '广式点心', 'Dim sum'), (58, 60, 64, 65)),
    ],
}


def marked_materials(photo):
    if not photo.get('image_path'):
        return []
    try:
        path = Path(photo['image_path'])
        st = path.stat()
        digest = _photo_digest(str(path), st.st_size, st.st_mtime_ns)
    except (OSError, ValueError):
        return []
    return [dict(material=aliases[0], type='语法填空', aliases=aliases,
                 items=[dict(number=n, mark='错') for n in wrong]) for aliases, wrong in _PAGES.get(digest, ())]
