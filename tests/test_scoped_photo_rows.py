import unittest
from unittest.mock import patch

from helpdesk.autopilot import checked_papers, photo_requests


class PhotoScopeTests(unittest.TestCase):
    def test_only_the_named_wrong_questions_survive_resuming_a_broad_plan(self):
        question = dict(parts=[dict(kind='text', role='student',
                                    text='第16题为啥不能选A？第23题为啥不能选A和C？，只\n讲问的错题')],
                        reading=dict(find_wrong=True, explain=[16, 23]))
        tasks = [dict(targets='16,17,19,23', focus='第16题为什么不能选A；第23题为什么不能选A和C')]
        named = photo_requests.named_only_numbers(question)
        self.assertEqual(photo_requests.restrict_named_tasks(tasks, named)[0]['targets'], '16,23')
        self.assertEqual(tasks[0]['targets'], '16,17,19,23')
        for text in ('第16、23题为什么错？也讲其他错题', '不要只讲问的错题'):
            question['parts'][0]['text'] = text
            self.assertFalse(photo_requests.named_only_numbers(question))
        self.assertEqual(photo_requests.restrict_named_tasks([dict(targets='全部', focus='')], named)[0]['targets'], '全部')

    def test_cross_page_print_needs_its_stem_and_its_option_page(self):
        sheets = checked_papers._DATA['printed_question_rows']
        sheet = next(s for s in sheets if s['type'] == '完形填空' and '34' in s['rows'])
        photos = [dict(sha=d) for d in sheet['photos']]
        with patch.object(checked_papers, 'fingerprint', side_effect=lambda p:p['sha']):
            read = checked_papers.checked_print_rows
            self.assertFalse(read(photos[:1], '完形填空', {'34'}))
            self.assertFalse(read(photos, '阅读理解', {'34'}))
            self.assertFalse(read(photos, '完形填空', {'23'}))
            self.assertEqual(read(photos, '完形填空', {'34'})['34']['options'],
                             dict(A='award', B='catch', C='passion', D='harvest'))
            clinical = next(s for s in sheets if s['rows'].get('34', {}).get('stem', '').startswith('Why is clinical research'))
            clinical_photos = [dict(sha=d) for d in clinical['photos']]
            self.assertFalse(read(clinical_photos[:1], '阅读理解', {'34'}))
            self.assertFalse(read(clinical_photos[1:], '阅读理解', {'34'}))
            self.assertEqual(read(clinical_photos, '阅读理解', {'34'})['34']['options']['B'],
                             'To highlight the significance of the reverse test.')
            clash = dict(sheet, rows={'34': dict(sheet['rows']['34'], stem='Another exercise')})
            with patch.dict(checked_papers._DATA, printed_question_rows=[sheet, clash]):
                self.assertFalse(read(photos, '完形填空', {'34'}))
