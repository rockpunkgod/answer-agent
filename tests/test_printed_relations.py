import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path

from helpdesk.autopilot.config import load
from helpdesk.autopilot.cloze_reference import repair_yosemite_quotes, verified_cloze_notes
from helpdesk.autopilot.printed_relations import restore, restore_for_task
from helpdesk.autopilot.semantic_review import _reading_sheets


class PrintedRelations(unittest.TestCase):
    def setUp(self):
        self.sheet = next(s for s in _reading_sheets() if s['paragraphs'][0].startswith('Science serves'))
        self.task = dict(type='阅读理解', targets='2', images=[11, 12])

    def test_actual_quoted_passage_and_selected_option(self):
        path = load().db_path
        if not path.exists():
            self.skipTest('Local archive unavailable')
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            q = db.execute('select group_name from questions where id=120').fetchone()
            photos = db.execute('select image_path from messages where id in (1745,1746) order by id').fetchall()
            if not q or len(photos) != 2 or not all(Path(p[0]).is_file() for p in photos):
                self.skipTest('Original photos unavailable')
            records = json.loads(db.execute('select value from kv where key=?', ('send_ledger:' + q[0],)).fetchone()[0])
        body = '\n'.join(r['text'] for r in sorted(records, key=lambda r: r['index'])
                         if r['question_id'] == 120 and r['kind'] == 'answer')
        catalog = [dict(image_path=p[0], image_number=j) for j, p in enumerate(photos, 11)]
        fixed, issues = restore_for_task(dict(image_catalog=catalog), self.task, body)
        self.assertEqual(len(issues), 3)
        self.assertIn('we just need better facilities and experiments', fixed)
        self.assertIn('supercomputers or incredibly large telescopes', fixed)
        self.assertIn('More advanced facilities for experiments', fixed)
        self.assertIn('所以这题是 B。', fixed)
        self.assertEqual(restore(fixed, self.task, self.sheet), (fixed, []))
        self.assertEqual(restore_for_task(dict(image_catalog=catalog[:1]), self.task, body), (body, []))

    def test_other_questions_student_hypotheses_and_competing_print(self):
        claim = 'B 的 more advanced facilities and experiments'
        for body in ('学生问，' + claim + ' 是什么意思？', '如果' + claim + ' 成立，才会这样理解。',
                     claim + ' 并不是卷上的原话。', 'A 的 Broader science education 不符合题干。',
                     '原文接着说 Next-generation supercomputers or incredibly large telescopes are expensive。'):
            self.assertEqual(restore(body, self.task, self.sheet), (body, []))
        self.assertEqual(restore(claim, dict(targets='1,2'), self.sheet), (claim, []))
        mixed = dict(self.sheet, paragraphs=self.sheet['paragraphs'] * 2)
        phrase = '原文接着说 Next-generation supercomputers to upgrade large telescopes are expensive。'
        self.assertEqual(restore(phrase, self.task, mixed), (phrase, []))

    def test_car_and_repeated_line_in_archived_yosemite_explanation(self):
        path = load().db_path
        if not path.is_file():
            self.skipTest('Local archive unavailable')
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            row = db.execute('select plan, group_name from questions where id=122').fetchone()
            photos = db.execute('select image_path from messages where id in (1774,1775) order by id').fetchall()
            if not row or len(photos) != 2 or not all(Path(p[0]).is_file() for p in photos):
                self.skipTest('Original paper unavailable')
            records = json.loads(db.execute('select value from kv where key=?', ('send_ledger:' + row[1],)).fetchone()[0])
        task = next(t for t in json.loads(row[0]) if t['type'] == '完形填空')
        sent = [e['text'] for e in sorted(records, key=lambda e: e['index'])
                if e['kind'] == 'answer' and e['question_id'] == 122]
        self.assertTrue(sent)
        payload = dict(image_catalog=[dict(image_number=n, image_path=p[0]) for n, p in zip(task['images'], photos)])
        revised = [repair_yosemite_quotes(payload, task, paragraph) for paragraph in sent]
        self.assertEqual([n for _, changes in revised for n in changes], [2, 15])
        self.assertTrue(any('our car emerging from the tunnel' in p and 'I still remember our car _' in p for p,_ in revised))
        self.assertTrue(any('第一段已有同样的表达 I knew immediately' in p for p,_ in revised))
        self.assertIn('首段', verified_cloze_notes(payload, dict(task, targets='15')))
        for paragraph, _ in revised:
            self.assertEqual(repair_yosemite_quotes(payload, task, paragraph), (paragraph, []))
        for paragraph in ('第2空，学生问，our emerging from the tunnel 是原话吗？',
                          '第15空，之前误以为第二段有 I knew immediately I was somewhere special。'):
            self.assertEqual(repair_yosemite_quotes(payload, task, paragraph), (paragraph, []))
