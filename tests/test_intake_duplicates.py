import tempfile
import unittest
from pathlib import Path

from helpdesk.autopilot.brain import DeepSeek
from helpdesk.autopilot.search import _whole_draft_pages


class IntakeDuplicateTests(unittest.TestCase):
    def test_same_original_and_reading_keep_each_message_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b, c = (Path(tmp) / name for name in ('a', 'b', 'c'))
            a.write_bytes(b'original')
            b.write_bytes(a.read_bytes())
            c.write_bytes(b'other ink')
            words = 'Each printed choice has the same words on both copies. ' * 3
            pages = [dict(id=100+n, question_id=n, image_number=n, image_path=str(p), text=t)
                     for n, (p, t) in enumerate([(a, words), (b, words), (c, words), (b, words+'!'),
                                                   (b, words), (b, ''), (Path(tmp)/'missing', words)], 1)]
            pages[4]['crop_source_id'] = 101
            material = DeepSeek.material(dict(parts=[], image_catalog=pages))
            self.assertEqual(material.count('【重发同一原图'), 1)
            self.assertIn('图片2，发题批次ID 2，消息ID 102\n【重发同一原图：识别全文见上方图片1', material)
            self.assertEqual(material.count(words), 5)
            self.assertIn('原图局部像素吻合', material)
            self.assertIn('本图文字未能识别', material)

    def test_only_whole_drafts_with_separate_prompts_can_skip_erasure(self):
        q = dict(context_plan=dict(scope='all_batch', writing_units=[{}]))
        essay = dict(images=[1, 2, 3, 4], unit=dict(prompt=[[1, '中部']], draft=[[2, '整页'], [3, '上半'], [4, '整页（答题框内）']]))
        self.assertEqual(_whole_draft_pages(q, [essay]), {2, 4})
        self.assertEqual(_whole_draft_pages(q, [essay, dict(images=[2])]), {4})
        self.assertEqual(_whole_draft_pages(q, [essay, dict(images=[4], unit=dict(prompt=[[4, '下半']]))]), {2})
        self.assertEqual(_whole_draft_pages(q, [essay, dict(images=[2], unit=dict(draft=[[2, '整页']]))]), {4})
        self.assertFalse(_whole_draft_pages(q, [essay, dict(images=[])]))
        self.assertFalse(_whole_draft_pages(q, [dict(images=[1, 2], unit=dict(prompt=[[1]], draft=[[2, '整页']]))]))
        self.assertFalse(_whole_draft_pages(dict(context_plan=dict(scope='specific')), [essay]))
