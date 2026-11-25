"""The same photographed Antarctica reading was searched in #61 and graded in #69."""
import json
from pathlib import Path
import sqlite3
import unittest

from helpdesk.autopilot.config import load
from helpdesk.autopilot.print_text import read_print
from helpdesk.autopilot.reading_match import confirmed_print, plausible, reading_pages, stem_numbers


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
