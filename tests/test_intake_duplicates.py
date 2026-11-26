import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helpdesk.autopilot.blank_evidence import answer_grid_note
from helpdesk.autopilot.brain import DeepSeek
from helpdesk.autopilot.search import _whole_draft_pages


class IntakeDuplicateTests(unittest.TestCase):
    def test_grid_keeps_only_readable_slots_in_requested_section(self):
        reading = ('请在答案区域内作答\n语法填空\n71. takes 72. have taken 73. visits 75. grew\n'
                   '单词拼写\n81. earth 82. again 83. created 84. What does the author say?\n')
        page = dict(image_number=3, text=reading)
        note = answer_grid_note([page], '语法填空', {72, 73, 74, 75}, {'72': dict(verified=True), '73': {}})
        self.assertIn('第72、73题', note)
        self.assertIn('已从题页逐字核到印刷原句的题号：72。', note)
        self.assertIn('仍需从其他题面材料核实原句的题号：73。', note)
        self.assertNotRegex(note, r'74|75|81|takes|taken')
        spelling = answer_grid_note([page], '单词拼写', set(), {})
        self.assertIn('第81、82、83题', spelling)
        self.assertNotIn('84', spelling)
        self.assertFalse(answer_grid_note([dict(page, text=reading.split('\n', 1)[1])], '单词拼写', set(), {}))
        self.assertFalse(answer_grid_note([page], '语法填空', {65}, {}))

    def test_audited_answer_sheet_knows_layout_without_reading_an_answer(self):
        page = dict(image_number=2, text='')
        digest = '91cc31c428b3bfa5e8cc519663c6a615cbe85b30a42266960d975302ee18087e'
        with patch('helpdesk.autopilot.checked_papers.fingerprint', return_value=digest):
            note = answer_grid_note([page], '单词拼写', {85, 86}, {'86': dict(verified=True)})
            self.assertIn('图片2（已核原图答题栏）第85、86题。', note)
            self.assertIn('已从题页逐字核到印刷原句的题号：86。', note)
            self.assertIn('仍需从其他题面材料核实原句的题号：85。', note)
            self.assertFalse(answer_grid_note([page], '语法填空', {85, 86}, {}))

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
