import json
from pathlib import Path
import sqlite3
import unittest

from helpdesk.autopilot.blank_evidence import spelling_blank_evidence, spelling_task
from helpdesk.autopilot.brain import DeepSeek
from helpdesk.autopilot.config import load
from helpdesk.autopilot.segments import check_summary


class SpellingForms(unittest.TestCase):
    def test_new_numbers_and_chinese_hints_on_a_new_paper(self):
        text = ("21. The nurse checked the label ___ (仔细) before opening the box.\n"
                "22. Their latest ___ (发现) has changed the team's plans.")
        task = dict(type='其他英语问题', material='单词拼写', targets='21-22', images=[1])
        photo = dict(id=1, kind='image', image_number=1, question_id=1, text=text)
        payload = dict(student='同学', parts=[photo], history=[], image_catalog=[photo])
        self.assertTrue(spelling_task(task))
        self.assertFalse(spelling_task(dict(task, type='应用文')))
        found = spelling_blank_evidence(payload, task)
        self.assertEqual(set(found), {'21', '22'})
        prompt = DeepSeek(load()).conversation(payload, task['type'], task['targets'], task=task)[-1]['content']
        self.assertIn('checked the label 〔第21空〕 before opening the box.（提示：仔细）', prompt)
        self.assertIn("Their latest 〔第22空〕 has changed the team's plans.（提示：发现）", prompt)
        payload['image_catalog'].append(dict(image_number=2, text='22. The missing ___ (包裹) was found.'))
        self.assertNotIn('22', spelling_blank_evidence(payload, dict(task, images=[1, 2])))

    def test_positive_word_formation_and_rejected_forms_stay_distinct(self):
        self.assertIn('相符', check_summary('第87题 objective 加 ly 变 objectively。\n第88题直接加 ed 成 disturbed。',
                                            '87 objectively，88 disturbed'))
        self.assertIn('没有对应结论', check_summary('第87题不能变成 objectively。', '87 objectively'))

    def test_test_group_150_verified_transcription_reaches_answer_request(self):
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
        photos = [dict(p, id=i, question_id=150, kind='image') for i, p in enumerate(catalog, 1)]
        question = dict(student='同学', parts=photos, image_catalog=photos, history=[])
        prompt = DeepSeek(cfg).conversation(question, task['type'], task['targets'], task=task)[-1]['content']
        self.assertIn('get us 〔第86空〕 to move forward', prompt)
        self.assertIn('〔第89空〕 who satisfy', prompt)
