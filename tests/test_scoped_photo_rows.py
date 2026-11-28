import unittest
from unittest.mock import patch

from helpdesk.autopilot import checked_papers, cloze_context, gap_transcripts, photo_requests, printed_choices


class PhotoScopeTests(unittest.TestCase):
    def test_two_line_cloze_options_use_the_next_numbered_grid(self):
        rows = [([118,309,528,377], '53. A. angrily', .98), ([1056,317,1235,370], 'rapidly', 1),
                ([225,398,902,522], 'C. delicately轻柔', .85), ([1058,419,1346,471], 'confidently', 1),
                ([97,520,323,608], '54.A.', .93), ([970,525,1150,576], 'B. fail', .97),
                ([975,635,1280,685], 'D. hesitate', .99)]
        expected = dict(A='angrily', B='rapidly', C='delicately', D='confidently')
        self.assertEqual(cloze_context._paired_option_row(rows, 53), expected)
        self.assertFalse(cloze_context._paired_option_row(rows[:-1], 53))
        self.assertFalse(cloze_context._paired_option_row(rows + [rows[1]], 53))

    def test_adjacent_gap_continuation_keeps_each_printed_letter(self):
        sheet = next(s for s in gap_transcripts._sheets() if 'responsible class leader' in
                     s['blanks'].get('36', {}).get('before', ''))
        options = sheet['options']
        lines = lambda letters: '\n'.join(f'{k}. {options[k]}' for k in letters)
        first = '第二节（共5小题）\n' + lines('ABC') + '\n【第5页】'
        following = lines('DEGF') + '\n第一节（共15小题）\nA. Another exercise.'
        self.assertEqual(printed_choices.split_gap_options(first, following), options)
        task = dict(type='七选五', images=[3], targets='36,37')
        left = dict(question_id=217, image_number=3, text=first)
        right = dict(question_id=217, image_number=4, text=following)
        bind = lambda t, p: printed_choices.bind_gap_options(dict(image_catalog=[left, p]), t)
        self.assertEqual(bind(task, right)['images'], [3, 4])
        for p in (dict(right, question_id=218), dict(right, image_number=5),
                  dict(right, text=lines('DEG')), dict(right, text='第一节\n'+following)):
            self.assertEqual(bind(task, p), task)
        self.assertEqual(bind(dict(task, type='阅读理解'), right)['images'], [3])

    def test_mixed_ink_material_recovers_the_printed_exercise(self):
        items = [dict(number=n, student=v, mark='错', correction='')
                 for n, v in [('37', 'B'), ('39', 'restore'), ('89', '?')]]
        page = '67e4add8822a0d361a0c9b46fa6fcc4dc60723f306e6c38bc6ab9b44c63d23d9'
        record = dict(status='GRADED', materials=[dict(type='其他', material='识别记录', items=items)])
        with patch.object(checked_papers, 'fingerprint', return_value=page):
            result = checked_papers.reviewed_ink(record, {})
        rows = [(m['type'], r) for m in result['materials'] for r in m['items']]
        self.assertEqual([(k, r['student'], r['correction']) for k, r in rows if r['number']=='39'],
                         [('七选五', 'D', 'C')])
        self.assertIn(('其他', items[-1]), rows)
        self.assertEqual(items[1]['student'], 'restore')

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

    def test_interview_draft_keeps_adjacent_answers_and_requires_the_task_photos(self):
        sheet = next(s for s in checked_papers._DATA['printed_question_rows']
                     if s['rows'].get('6', {}).get('reviewed_choice') == 'D'
                     and s['rows']['6']['options']['D'] == 'underline')
        page = dict(image_number=1, image_path=sheet['equivalent_photos'][0])
        task = dict(type='完形填空', images=[1], targets='5,6,7,8')
        body = '第5空选 C。\n\n第6空选 C，hide her nervousness。\n\n第7空选 B，exciting。\n\n第8空选 C。'
        summary = '5 C experience，6 C hide，7 B exciting，8 C adjust'
        repair = checked_papers.repair_printed_draft
        with patch.object(checked_papers, 'fingerprint', side_effect=lambda p:p['image_path']):
            payload = dict(image_catalog=[page])
            new, closing = repair(payload, task, body, summary)
            self.assertEqual(closing, '5 C experience，6 D underline，7 D encouraging，8 C adjust')
            self.assertTrue(new.startswith('第5空选 C。\n\n') and new.endswith('\n\n第8空选 C。'))
            self.assertEqual(repair(payload, task, new, closing), (new, closing))
            for photos in ([page], [page, dict(image_number=2, image_path='unrelated')]):
                self.assertEqual(repair(dict(image_catalog=photos), dict(task, images=[1, 2]), body, summary),
                                 (body, summary))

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
