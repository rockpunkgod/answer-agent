import copy
import unittest
from unittest.mock import patch

from helpdesk.autopilot import checked_papers


class ReviewedInk(unittest.TestCase):
    def test_unifies_numbered_option_and_passage_without_changing_other_exercises(self):
        digest = 'fa661b06926d20b2a6dfd855999dd5bb99e73ff86bc4ecc7e4d91be3f6db20f4'
        grammar = dict(type='语法填空', items=[dict(number='56', student='word')])
        record = dict(status='GRADED', materials=[
            dict(type='完形填空', items=[dict(number='53', student='', mark='未作答', before='milestone now')]),
            dict(type='完形填空', items=[dict(number='53', student='C', mark='未批改', after='a record'),
                                     dict(number='56', student='D')]), grammar])
        original = copy.deepcopy(record)
        with patch.object(checked_papers, 'fingerprint', return_value=digest):
            fixed = checked_papers.reviewed_ink(record, {})
            self.assertEqual(fixed, checked_papers.reviewed_ink(fixed, {}))
        rows = [item for section in fixed['materials'] if section['type'] == '完形填空' for item in section['items']]
        self.assertEqual(sum(r['number'] == '53' for r in rows), 1)
        row = next(r for r in rows if r['number'] == '53')
        self.assertEqual([row[k] for k in ('student','mark','correction','before','after')], ['B','错','','milestone now','a record'])
        self.assertTrue(row['correction_unclear'])
        self.assertFalse(row['paired_mark_verified'])
        self.assertNotIn('56', [r['number'] for r in rows])
        self.assertIn(grammar, fixed['materials'])
        self.assertEqual(record, original)

    def test_note_keeps_the_reviewed_task_and_pen_colours_separate(self):
        photo = {'image_number': 44}
        digest = 'fa661b06926d20b2a6dfd855999dd5bb99e73ff86bc4ecc7e4d91be3f6db20f4'
        with patch.object(checked_papers, 'fingerprint', return_value=digest):
            note = checked_papers.reviewed_ink_notes([photo], '完形填空', {53})
            self.assertEqual(note, '图44完形填空第53题：黑笔原选 B，批改 错，红笔订正未能辨清。')
            self.assertEqual(checked_papers.reviewed_ink_notes([photo], '语法填空', {53}), '')

    def test_partial_review_does_not_validate_a_red_correction_or_a_different_photo(self):
        record = dict(status='GRADED', materials=[dict(type='阅读理解', items=[
            dict(number='32', student='?', mark='未作答', correction='')])])
        with patch.object(checked_papers, 'fingerprint', return_value='unreviewed'):
            self.assertIs(checked_papers.reviewed_ink(record, {}), record)
        with patch.object(checked_papers, 'fingerprint', return_value='1b8048910ef8f7a9f3b409f0f51ca9b07ec5c2c42f2c89d206eed98d04482cbc'):
            row = checked_papers.reviewed_ink(record, {})['materials'][0]['items'][0]
        self.assertEqual((row['student'],row['mark'],row['correction']), ('D','看不清',''))
        self.assertFalse(row['paired_mark_verified'])

