import json
from pathlib import Path
import sqlite3
import unittest

from helpdesk.autopilot.blank_evidence import repair_spelling_forms, spelling_blank_evidence, spelling_task
from helpdesk.autopilot.config import load
from helpdesk.autopilot.segments import check_summary


class SpellingForms(unittest.TestCase):
    def test_new_numbers_and_chinese_hints_on_a_new_paper(self):
        text = ("21. A good tutor can get them ___ (激励) to practise daily.\n"
                "22. The ___ (申请人) who meet the requirements may register tomorrow.")
        task = dict(type='其他英语问题', material='单词拼写', targets='21-22', images=[1])
        payload = dict(image_catalog=[dict(image_number=1, text=text)], cleaned_images=[dict(image=1, text=text)])
        self.assertTrue(spelling_task(task))
        self.assertFalse(spelling_task(dict(task, type='应用文')))
        found = spelling_blank_evidence(payload, task)
        self.assertEqual(set(found), {'21', '22'})
        body = '第21题填 motivation。\n\n第22题填 applicant。'
        result, summary, changed = repair_spelling_forms(body, '21 motivation，22 applicant', found)
        self.assertEqual(changed, ['21', '22'])
        self.assertEqual(summary, '21 motivated，22 applicants')
        self.assertIn('get them motivated to practise daily', result)
        self.assertIn('谓语写的是 meet', result)
        for answer in ('inspired', 'motivated'):
            self.assertFalse(repair_spelling_forms(f'第21题填 {answer}。', f'21 {answer}', found)[2])
        self.assertFalse(repair_spelling_forms('第21题名词是 motivation，这里填 motivated。', '21 motivated', found)[2])
        self.assertEqual(repair_spelling_forms('第21题填 motivation。', '21 motivated', found)[2], ['21'])
        notes = []
        repair_spelling_forms('下面讲这两题。', '21 motivation，22 applicant', found, unresolved=notes)
        self.assertEqual(len(notes), 2)
        singular = dict(found['22'], after='who meets the requirements has registered.')
        self.assertFalse(repair_spelling_forms(body, '22 applicant', {'22': singular})[2])
        # Another worksheet with the same number or a lone OCR view cannot settle the form.
        payload['cleaned_images'] = []
        self.assertFalse(repair_spelling_forms(body, '22 applicant', spelling_blank_evidence(payload, task))[2])
        payload['image_catalog'].append(dict(image_number=2, text='22. The missing ___ (包裹) was found.'))
        self.assertNotIn('22', spelling_blank_evidence(payload, dict(task, images=[1, 2])))

    def test_positive_word_formation_and_rejected_forms_stay_distinct(self):
        self.assertIn('相符', check_summary('第87题 objective 加 ly 变 objectively。\n第88题直接加 ed 成 disturbed。',
                                            '87 objectively，88 disturbed'))
        self.assertIn('没有对应结论', check_summary('第87题不能变成 objectively。', '87 objectively'))

    def test_test_group_150_archived_explanations_against_the_original(self):
        cfg = load()
        if not cfg.db_path.is_file():
            self.skipTest('Local question archive unavailable')
        with sqlite3.connect(cfg.db_path.as_uri() + '?mode=ro', uri=True) as db:
            row = db.execute('select plan,answer,summary from questions where id=150').fetchone()
            photos = db.execute("select image_path,text from messages where question_id=150 and kind='image' order by id").fetchall()
        if not row or not row[1] or not photos or not Path(photos[0][0]).is_file():
            self.skipTest('Archived paper unavailable')
        task = next(t for t in json.loads(row[0]) if spelling_task(t))
        catalog = [dict(image_number=i, image_path=p, text=t) for i, (p, t) in enumerate(photos, 1)]
        anchors = spelling_blank_evidence(dict(image_catalog=catalog), task)
        self.assertEqual(set(anchors), set(map(str, range(86, 91))))
        self.assertTrue(all(a['verified'] for a in anchors.values()))
        sections = [p for p in row[1].split('\n\n') if p.startswith(tuple(f'第{n}题' for n in range(86, 91)))]
        body = '\n\n'.join(sections)
        summary = row[2].split('】')[-1]
        revised, fixed, changed = repair_spelling_forms(body, summary, anchors)
        self.assertEqual(changed, ['86', '89'])
        self.assertIn('86 motivated', fixed)
        self.assertIn('89 applicants', fixed)
        for n in (87, 88, 90):
            self.assertIn(next(s for s in sections if s.startswith(f'第{n}题')), revised)
        self.assertNotIn('没有对应结论', check_summary(revised, fixed))
        self.assertIn('81 待定', fixed)
