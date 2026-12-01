"""The same photographed Antarctica reading was searched in #61 and graded in #69."""
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from helpdesk.autopilot.config import load
from helpdesk.autopilot.print_text import read_print
from helpdesk.autopilot.reading_match import confirmed_print, plausible, reading_pages, stem_numbers, verified_page_text


class ReadingMatch(unittest.TestCase):
    def test_same_photo_must_support_every_number_and_option(self):
        settings = load()
        if not settings.db_path.is_file():
            self.skipTest('No local reading history')
        db = sqlite3.connect(settings.db_path.as_uri() + '?mode=ro', uri=True)
        self.addCleanup(db.close)
        page = db.execute('select image_path,text from messages where id=906').fetchone()
        grade = db.execute('select grading from questions where id=69').fetchone()
        search = db.execute('select search_result from questions where id=61').fetchone()
        if not page or not page[0] or not Path(page[0]).is_file() or not grade or not search:
            self.skipTest('No archived photo')
        local = read_print(page[0], settings, cached_only=True).get('text')
        if not local:
            self.skipTest('No local transcript')
        candidate = next(i for i in json.loads(search[0])['images'] if i['image'] == 3)['candidates'][0]
        observed = next(i for i in json.loads(grade[0])['images'] if i['message_id'] == 906)
        numbers = stem_numbers(observed, candidate)
        self.assertTrue(plausible(candidate, page[1]))
        self.assertEqual(numbers, {'1': '4', '2': '5', '3': '6'})
        self.assertTrue(confirmed_print(candidate, numbers, local, page[1]))
        self.assertFalse(confirmed_print(candidate, dict(numbers, **{'1': '8'}), local, page[1]))
        self.assertFalse(confirmed_print(candidate, numbers, local.replace('Its effects.', 'Its economic effects.'), page[1]))

    def test_shared_or_unscoped_tasks_do_not_replace_the_clean_image(self):
        reading = dict(type='阅读理解', images=[1, 2])
        self.assertEqual(reading_pages([reading, dict(type='语法填空', images=[2])]), {1})
        self.assertEqual(reading_pages([reading, dict(type='阅读理解', images=[])]), set())

    def test_exact_page_requires_all_asked_questions_and_complete_options(self):
        item = dict(stem='Which road?', options=dict(A='North', B='South', C='East', D='West'))
        sheet = dict(paragraphs=['There are four roads.'], questions={'24':item})
        task = dict(type='阅读理解', images=[1], targets='24')
        with patch('helpdesk.autopilot.semantic_review.reading_transcript', return_value=sheet):
            read = lambda tasks: verified_page_text(dict(image_number=1), tasks)
            self.assertIn('24. Which road?', read([task]))
            for request in ([dict(task, targets='24,25')], [dict(task, targets='全部')], [task, task]):
                self.assertFalse(read(request))
            item['options']['D'] = ''
            self.assertFalse(read([task]))

    def test_cached_fourth_label_requires_its_number_and_three_agreeing_labels(self):
        from helpdesk.autopilot import align
        def row(n, **labels):
            return {'anchors':{'1':{'number':n,'labels':labels}}}
        views = {'local':row('41', A='A',B='B',C='C',D='D'), 'raw':row('41', A='A',B='B'),
                 'clean':row('41', C='C'), 'other':row('42', C='C'), 'swapped':row('41', C='D')}
        with patch.object(align, 'align', side_effect=lambda _, value: views[value]):
            self.assertEqual(align.corroborated_choices({},'local',['raw','clean']), views['local']['anchors'])
            for second in ('raw','other','swapped','local'):
                self.assertFalse(align.corroborated_choices({},'local',['raw',second]))
