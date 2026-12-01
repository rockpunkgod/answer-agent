"""Resume the actual old plans through the answer worker on a disposable in-memory copy."""
import json
import sqlite3
import unittest
from unittest.mock import Mock

from helpdesk.autopilot.config import load
from helpdesk.autopilot.pipeline import PipelineMixin
from helpdesk.autopilot.gap_review import prepare
from test_quote_context import QueryStore


class GenerationReached(Exception):
    pass


class LegacyPlanReplay(unittest.TestCase):
    def setUp(self):
        settings = load()
        if not settings.db_path.is_file():
            self.skipTest('Local archive unavailable')
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        source = sqlite3.connect(settings.db_path.as_uri() + '?mode=ro', uri=True)
        try:
            source.backup(self.db)
        finally:
            source.close()
        self.worker = PipelineMixin()
        self.worker.settings = settings
        settings.u2_enabled = settings.zyb_enabled = settings.semantic_review_enabled = False
        self.store = self.worker.store = QueryStore(self.db)
        self.store.run = self.db.execute
        self.store.event = Mock()
        self.store.activity = Mock()
        self.worker.brain = Mock()

    def load_job(self, qid):
        self.db.execute("UPDATE questions SET status='ANSWERING' WHERE id=?", (qid,))
        row = self.store.one('SELECT * FROM questions WHERE id=?', (qid,))
        if not row:
            self.skipTest('Original exchange unavailable')
        return row, self.worker.question_payload(row)

    def test_saved_writing_photo_slots_survive_context_reassignment(self):
        _, first = self.load_job(124)
        _, second = self.load_job(125)
        slots = lambda q: {p['image_number']:p['id'] for p in q['image_catalog']}
        self.assertEqual(slots(first), {3:1840})
        self.assertEqual(slots(second), {1:1840, 2:1846, 3:1847})
        self.db.execute("UPDATE messages SET sender='Other' WHERE id=1847")
        self.assertEqual(slots(self.load_job(125)[1]), {1:1840, 2:1846})

    def test_original_multitype_plans_and_restart(self):
        expect = {
            10: [('语法填空', '57,60,62,63', [92,94]), ('语法填空','57,63,64',[94]),
                 ('语法填空','56,57,59,64',[94]), ('语法填空','58,60,64,65',[95])],
            11: [('语法填空','全部可见题',v) for v in ([92,94],[94],[94],[95])],
            16: [('阅读理解','27',[225]), ('阅读理解','31',[224]), ('七选五','36-40',[227]),
                 ('完形填空','43',[229]), ('语法填空','62',[228])],
            18: [('七选五','39,40',[264,266,267]), ('完形填空','44,53,55',[267]), ('语法填空','62,64',[267])]
        }
        self.store.activity.side_effect = GenerationReached
        for qid, expected in expect.items():
            with self.subTest(qid=qid):
                row, payload = self.load_job(qid)
                with self.assertRaises(GenerationReached):
                    self.worker._answer_by_plan(qid, row, payload)
                new_row, reloaded = self.load_job(qid)
                catalog = json.loads(new_row['context_plan'])['catalog_ids']
                tasks = json.loads(new_row['plan'])
                self.assertEqual([(t['type'], t['targets'], [catalog[i-1] for i in t['images']]) for t in tasks], expected)
                for t in tasks:
                    if t['type'] == '七选五':
                        self.assertTrue(prepare(reloaded, t, set())[1])
                with self.assertRaises(GenerationReached):
                    self.worker._answer_by_plan(qid, new_row, reloaded)
                self.assertEqual(self.load_job(qid)[0]['plan'], new_row['plan'])

    def test_empty_plan_crop_through_actual_final_body(self):
        row, payload = self.load_job(2)
        old = row['answer'] + '\n【汇总】' + row['summary']
        self.worker.brain.answer.return_value = old
        self.worker.brain.human_sentence.side_effect = lambda sentence: sentence
        body, summary = self.worker._answer_by_plan(2, row, payload)
        self.assertIn('12 D supported', summary)
        self.assertIn('14 B medicine', summary)
        self.assertIn('supported', body)
        task = self.worker.brain.answer.call_args_list[0].kwargs['task']
        photos = {p['image_number']: p['id'] for p in payload['image_catalog']}
        self.assertEqual([photos[n] for n in task['images']], [2,6])

    def test_unwitnessed_numbers_reenter_intake(self):
        row, payload = self.load_job(16)
        row['plan'] = json.dumps([dict(type='阅读理解', targets='99', images=[2])])
        self.assertEqual(self.worker._answer_by_plan(16, row, payload), (None, None))
        self.assertEqual(self.store.one('SELECT status,plan FROM questions WHERE id=16', ()),
                         dict(status='READY', plan=None))
        self.worker.brain.answer.assert_not_called()
