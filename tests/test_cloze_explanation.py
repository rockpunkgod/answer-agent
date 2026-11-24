import json
import sqlite3
import unittest
from pathlib import Path

from helpdesk.autopilot.cloze_explanation import repair_explanation, verified_explanation_notes
from helpdesk.autopilot.config import load


class OmaraExplanationReplay(unittest.TestCase):
    def setUp(self):
        database = load().db_path
        if not database.is_file():
            self.skipTest('No local archive')
        db = sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)
        self.addCleanup(db.close)
        photos = {}
        for mid in (1994, 1989):
            row = db.execute('SELECT image_path FROM messages WHERE id=?', (mid,)).fetchone()
            if not row or not row[0] or not Path(row[0]).is_file():
                self.skipTest('Original worksheet unavailable')
            photos[mid] = dict(image_number=mid, image_path=row[0])
        self.payload = dict(image_catalog=list(photos.values()))
        self.task = dict(type='完形填空', images=[1994], targets='41,43,44,46,49,51,52,54')
        row = db.execute("""SELECT value FROM kv WHERE key='send_ledger:' ||
                            (SELECT group_name FROM questions WHERE id=133)""").fetchone()
        if not row:
            self.skipTest('Sent receipts unavailable')
        self.receipts = {e['index']: e['text'] for e in json.loads(row[0])
                         if e.get('kind') == 'answer' and e.get('question_id') == 133 and 21 <= e['index'] <= 32}
        if len(self.receipts) != 12:
            self.skipTest('Recorded O’Mara answer no longer in send ledger')

    def test_checked_choice_words_survive_incomplete_ocr(self):
        from helpdesk.autopilot.pipeline import PipelineMixin
        payload = dict(self.payload, image_catalog=[dict(p, text='44. A. Then B. Thus C. Instead') for p in self.payload['image_catalog']])
        self.assertEqual(PipelineMixin._option_issues(payload, self.task, '44 D Yet，49 D froze'), [])
        self.assertTrue(PipelineMixin._option_issues(payload, self.task, '44 A Yet'))
        self.assertTrue(PipelineMixin._option_issues(payload, self.task, '49 B froze'))

    def test_actual_sent_reasons_and_original_choices(self):
        indices = sorted(self.receipts)
        original = '\n\n'.join(self.receipts[i] for i in indices)
        corrected, note = repair_explanation(self.payload, self.task, original)
        self.assertIn('49', note)
        self.assertEqual(repair_explanation(self.payload, self.task, corrected), (corrected, ''))
        fixed = dict(zip(indices, corrected.split('\n\n'), strict=True))
        changed = [i for i in indices if self.receipts[i] != fixed[i]]
        self.assertEqual(set(changed), {23, 25, 26, 27, 29, 30, 31, 32})
        self.assertIn('forgot 可以单独使用', fixed[29])
        self.assertIn('froze 就是愣在那儿', fixed[29])
        self.assertIn('lost 的宾语位置留空', fixed[32])
        self.assertIn('前文 Every day', fixed[32])
        self.assertIn('did 代替 grew', fixed[32])
        self.assertIn('所以选 love', fixed[32])
        for index in (21, 22, 24, 28):
            self.assertEqual(fixed[index], self.receipts[index])

    def test_another_paper_or_a_disputed_statement_is_untouched(self):
        body = self.receipts[29] + '\n\n' + self.receipts[32]
        for task in (dict(self.task, images=[1989]), dict(self.task, images=[1989, 1994]),
                     dict(self.task, type='语法填空'), dict(self.task, targets='41')):
            self.assertEqual(repair_explanation(self.payload, task, body), (body, ''))
        for text in ('不能说 forgot 后面必须带宾语。', '“forgot 后面没有宾语，句子不完整”，这个判断不准确。',
                     '你说，forgot 是及物动词所以不能单独用，对吗？', 'forgot 是及物动词所以不能单独用吗？',
                     'forget 在本句作及物动词时需带宾语。', '如果忘了某件事，forgot 后面可以有宾语。'):
            self.assertEqual(repair_explanation(self.payload, dict(self.task, targets='49'), text), (text, ''))
        outside = '第51空有个别的例子：forgot 后面必须带宾语。'
        body = '第49空，forgot 是及物动词所以不能单独用。' + outside
        fixed, note = repair_explanation(self.payload, self.task, body)
        self.assertIn('forgot 可以单独使用', fixed)
        self.assertTrue(fixed.endswith(outside))
        self.assertNotIn('51', note)

    def test_first_answer_evidence_has_its_own_paper_and_numbers(self):
        task = dict(self.task, targets='49,54')
        notes = verified_explanation_notes(self.payload, task)
        self.assertEqual(len(notes.splitlines()), 2)
        self.assertIn('He ___. This was photography!', notes)
        self.assertIn('did 承接 grew', notes)
        for other in (dict(task, images=[1989]), dict(task, targets='51'), dict(task, targets='')):
            self.assertNotIn('forgot', verified_explanation_notes(self.payload, other))
