import copy
import unittest
from unittest.mock import patch

from helpdesk.autopilot import checked_papers, grading


class ReviewedInk(unittest.TestCase):
    def test_whole_passage_names_and_printed_numbers_limit_verified_model_notes(self):
        photo = dict(image_number=2)
        digest = '16129de9ea798cc2d8fd95e18330d9a3aa7c001fe0406ac5974388b04dcfd001'
        with patch.object(checked_papers, 'fingerprint', return_value=digest):
            notes = checked_papers.reviewed_ink_notes
            self.assertIn('黑笔原选 C，批改 错，红笔订正 A', notes([photo], '阅读理解', [], whole_material='Food waste / wastED experiment'))
            self.assertFalse(notes([photo], '阅读理解', [], whole_material='unwasted food'))
            self.assertFalse(notes([photo], '七选五', [], whole_material='wastED experiment'))
            self.assertFalse(notes([photo], '阅读理解', {35}, whole_material='wastED experiment'))

    def test_overlapping_views_keep_agreement_and_withhold_only_disputed_marks(self):
        def half(student, mark, correction='', kind='阅读理解'):
            row = dict(number='32', student=student, mark=mark, correction=correction, ids=[1])
            return dict(materials=[dict(type=kind, material='wastED', items=[row])])
        def merged(*halves):
            return grading._merge(halves)['materials'][0]['items'][0]
        first, second = half('A', '对'), half('C', '错', 'A')
        for pair in ((first, second), (second, first)):
            row = merged(*pair)
            self.assertEqual((row['student'], row['mark'], row['correction'], row['ids']), ('?', '看不清', '', []))
        row = merged(half('C', '错', 'A'), half('C', '错', 'B'))
        self.assertEqual((row['student'], row['mark'], row['correction']), ('C', '错', ''))
        self.assertTrue(row['correction_unclear'])
        for pair in ((half('C', '错'), second), (second, half('C', '错'))):
            self.assertEqual(merged(*pair)['correction'], 'A')
        self.assertEqual(merged(half('?', '未批改'), half('C', '错', 'A'))['student'], 'C')
        other_kind = half('B', '对', kind='七选五')
        self.assertEqual(len(grading._merge([first, other_kind])['materials']), 2)

    def test_reviewed_number_is_restored_under_its_own_passage_in_any_order(self):
        page_sha = '6ba15f9a66b5121f14baa50f505e9ee7aa4a5fd3e4e566e0a841d41c07c86e86'
        wrong = dict(type='阅读理解', material='Another passage', items=[dict(number='27', before='wrong paragraph')])
        right = dict(type='阅读理解', material='When I asked Armstrong', items=[dict(number='27', before='Armstrong')])
        with patch.object(checked_papers, 'fingerprint', return_value=page_sha):
            for materials in ([wrong, right], [right, wrong], [wrong]):
                fixed = checked_papers.reviewed_ink(dict(status='GRADED', materials=materials), {})
                rows = [(m['material'], i) for m in fixed['materials'] for i in m['items'] if i['number'] == '27']
                self.assertEqual(len(rows), 1)
                title, row = rows[0]
                self.assertEqual((title, row['student'], row['mark']), ('When I asked Armstrong', 'A', '看不清'))
                self.assertNotEqual(row['before'], 'wrong paragraph')
                self.assertEqual(fixed, checked_papers.reviewed_ink(fixed, {}))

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

