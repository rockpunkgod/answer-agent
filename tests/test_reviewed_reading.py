import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from helpdesk.autopilot import checked_papers, semantic_review
from helpdesk.autopilot.pipeline import PipelineMixin


class ReviewedReadingTests(unittest.TestCase):
    def setUp(self):
        sheet = next(s for s in semantic_review._reading_sheets() if s['questions'].get('25', {}).get('reviewed_event'))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        paths = [root / 'opening', root / 'questions']
        for p in paths:
            p.write_bytes(p.name.encode())
        hashes = [hashlib.sha256(p.read_bytes()).hexdigest() for p in paths]
        self.enterContext(patch.object(semantic_review, '_reading_sheets', return_value=[dict(sheet, photos=hashes)]))
        self.payload = {'image_catalog': [dict(image_number=i, image_path=str(p)) for i, p in enumerate(paths, 1)]}
        self.task = dict(type='阅读理解', material='Linda Watson', targets='24,25,26', images=[1, 2])
        self.facts = checked_papers.reading_events(self.payload, self.task)
        self.summary = '24 D，25 D Her awareness of a market need.，26 C'
        self.wrong = '24 题选 D。\n\n25 题答案是 D，不是 C。\n\n后面是我的理由。\n\n26 题选 C。'

    def test_scope_answer_attribution_and_unchanged_neighbours(self):
        fixed, summary, settled = checked_papers.repair_reading_events(self.wrong, self.summary, self.facts)
        self.assertEqual(settled, {'25'})
        self.assertEqual(summary, '24 D，25 C Her ability to interpret old handwriting.，26 C')
        self.assertTrue(fixed.startswith('24 题选 D。\n\n'))
        self.assertTrue(fixed.endswith('\n\n26 题选 C。'))
        self.assertIn('题旁手写的是 D', fixed)
        self.assertNotIn('后面是我的理由', fixed)
        self.assertEqual(checked_papers.repair_reading_events(fixed, summary, self.facts), (fixed, summary, {'25'}))
        reported = fixed.replace('题旁手写的是 D', '你说正确答案是 D')
        self.assertEqual(checked_papers.repair_reading_events(reported, summary, self.facts), (reported, summary, {'25'}))
        self.assertFalse(checked_papers.reading_events(self.payload, dict(self.task, images=[1])))
        self.assertFalse(checked_papers.reading_events(self.payload, dict(self.task, images=[1, 2, 99])))
        self.assertFalse(checked_papers.reading_events(self.payload, dict(self.task, targets='28')))

    def test_ambiguous_sections_keep_regular_review(self):
        for body, summary in [('这三题的讲解是……答案是 D。', self.summary),
                              (self.wrong + '\n\n25 题又选 D。', self.summary),
                              (self.wrong, self.summary.replace('25 D Her awareness of a market need.', '25 待定'))]:
            self.assertEqual(checked_papers.repair_reading_events(body, summary, self.facts), (body, summary, set()))

    def test_other_item_still_votes_and_rewrite_must_retain_settled_answer(self):
        fixed, summary, _ = checked_papers.repair_reading_events(self.wrong, self.summary, self.facts)
        p = PipelineMixin()
        p.settings = SimpleNamespace(verdict_model='fixture', answer_model='fixture')
        p.brain, p.store = Mock(), Mock()
        p._task_keys = Mock(return_value=([], None, ''))
        p._corrections = Mock(return_value={25: 'D'})
        p.brain.verdict.return_value = {24: ('D', 'first difficulty and second difficulty')}
        p.brain.answer.return_value = '24 题选 D。26 题选 C。\n【汇总】24 D，26 C'
        dispute = dict(letter='D', quote='poor handwriting', reason='two printed difficulties')
        result = p._check_key(1, {'group_name': 'test'}, self.payload, self.task, 1, 1,
                              summary.replace('24 D', '24 B'), {'24': dispute}, body=fixed)
        self.assertIsNone(result)
        self.assertEqual(p.brain.verdict.call_args.args[2], {24: 'B'})
        self.assertEqual(p.brain.answer.call_count, 2)
        self.assertEqual(p.brain.answer.call_args.kwargs['task']['fixed_answers'][25][0], 'C')
        self.assertIn('第25题 C', self.task['_verdict_issue'])
