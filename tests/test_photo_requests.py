"""Replay the stored plan, messages and print of the multi-paper follow-up (no API calls)."""
import json
import sqlite3
import unittest
from unittest.mock import patch

from helpdesk.autopilot.brain import DeepSeek
from helpdesk.autopilot.common import question_numbers
from helpdesk.autopilot.config import load
from helpdesk.autopilot.photo_requests import bind_photo_requests


class PhotoRequestReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.settings = load()
        if not cls.settings.db_path.is_file():
            raise unittest.SkipTest('Recorded history is unavailable')
        cls.db = sqlite3.connect(cls.settings.db_path.as_uri() + '?mode=ro', uri=True)
        cls.db.row_factory = sqlite3.Row
        cls.addClassCleanup(cls.db.close)

    def case(self, number):
        row = self.db.execute('SELECT plan, context_plan FROM questions WHERE id=?', (number,)).fetchone()
        if not row or not row['plan'] or not row['context_plan']:
            self.skipTest('Recorded plan is unavailable')
        ids = json.loads(row['context_plan']).get('catalog_ids', [])
        images = []
        for i, mid in enumerate(ids, 1):
            photo = self.db.execute('SELECT id, kind, text, question_id FROM messages WHERE id=?', (mid,)).fetchone()
            images.append(dict(photo, image_number=i))
        parts = self.db.execute('SELECT id, kind, text, role, quote FROM messages WHERE question_id=? ORDER BY id',
                                (number,))
        return dict(id=number, image_catalog=images, parts=[dict(p) for p in parts]), json.loads(row['plan'])

    def test_student_followups_keep_separate_papers_at_classify(self):
        # Freeze the six material/number/photo assignments before the student
        # sent another correction. A production restart can replace the plan.
        rows = [
            ('阅读理解','Transcription Services / Linda Watson','24,25,26',[1976,1977]),
            ('阅读理解',"Red squirrels' downhill movement",'28,30,31',[1977,1983]),
            ('阅读理解','Nostalgia for 2016','33,35',[1983]),
            ('完形填空',"David O'Mara / photography and building sites",'41,43,44,46,49,51,52,54',[1994]),
            ('语法填空','Shuxin Town pet economy','59,61,64',[1990,1991,1992]),
            ('应用文','推荐中文课程','全文',[1992,1996,1997]),
        ]
        ids = [1976,1977,1978,1981,1982,1983,1984,1985,1986,1987,1988,1989,1990,1991,1992,1993,
               1994,1995,1996,1997,1998,2014,2015,2016,2017,2018,2020,2021,2029,2031,2032]
        placeholders = ','.join('?' for _ in ids)
        parts = [dict(p) for p in self.db.execute(
            f'SELECT id, kind, text, role, question_id, quote FROM messages WHERE id IN ({placeholders}) ORDER BY id', ids)]
        if len(parts) != len(ids) or 'cousin' not in ' '.join(p['text'] or '' for p in parts if p['kind'] == 'text'):
            self.skipTest('This is not the recorded multiple-paper exchange')
        photos = [dict(p, image_number=i) for i,p in enumerate((p for p in parts if p['kind'] == 'image'), 1)]
        numbers = {p['id']: p['image_number'] for p in photos}
        recorded = [dict(type=kind, material=title, targets=targets, images=[numbers[i] for i in sources])
                    for kind,title,targets,sources in rows]
        payload = dict(id=133, parts=parts, image_catalog=photos)
        model = DeepSeek(self.settings)
        classifier_output = json.dumps(dict(type='阅读理解', scope='specific', tasks=recorded), ensure_ascii=False)
        with patch.object(model, '_chat', return_value=classifier_output) as transport:
            tasks = model.classify(payload)['tasks']
        transport.assert_called_once()
        self.assertEqual(tasks, bind_photo_requests(payload, tasks))
        expected = {
            'watson': {25}, 'squirrel': {30}, '2016': {33}, 'squier': {41,43,44,46,49,51,52,54},
            "o'mara": {43,46,54}, 'yang': {24}, 'digital': {28,31}, 'nature poetry': {35},
            'early spring': {30}, 'band-aid': {26},
        }
        for words, numbers in expected.items():
            with self.subTest(material=words):
                matches = [t for t in tasks if words in t['material'].lower()]
                self.assertEqual(len(matches), 1)
                self.assertEqual(question_numbers(matches[0]['targets']), numbers)
        self.assertEqual(sum(t['type'] == '应用文' for t in tasks), 1)
        self.assertEqual([question_numbers(t['targets']) for t in tasks if t['type'] == '语法填空'], [{59,61,64}])

    def test_other_recorded_plans(self):
        for n in [128,129,130,135,136]:
            with self.subTest(question=n):
                payload, tasks = self.case(n)
                self.assertEqual(bind_photo_requests(payload,tasks), tasks)
