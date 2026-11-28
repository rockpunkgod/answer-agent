import unittest
from unittest.mock import patch

from helpdesk.autopilot import writing_units as writing


class PromptSheetNotes(unittest.TestCase):
    # Title, regions and source page numbers recorded for order 240.
    title = 'Takeout Food at School: A Booming Issue'
    region = '上半（第一节印刷要求及答题框标题）'

    def setUp(self):
        self.notes = dict(kind='应用文', label='应用文·Takeout Food at School（关键词草稿）', status='pending',
                          prompt=[[5, self.region]], draft=[[5, '上半（第一节题面右侧与答题框内手写关键词）']])
        self.full = dict(kind='应用文', label='应用文·' + self.title, status='pending',
                         prompt=[[5, self.region], [7, '顶部（答题卷题头及标题）']], draft=[[7, '中部答题框（整篇手写作文）']])
        self.story = dict(kind='读后续写', label='Ella 与 Tom', status='pending',
                          prompt=[[5, '下半源文'], [6, '上半源文'], [8, '两段印刷开头']], draft=[[8, '手写两段']])
        self.pages = [dict(image_number=n, image_path=str(n), text=text) for n, text in
                      [(5, self.title), (6, 'the 76th minute'), (7, self.title + ' 11分'), (8, 'someone began to lave')]]
        self.units = [self.notes, self.full, self.story]

    def test_outline_is_bound_to_the_article_and_both_essays_reach_handoff(self):
        units = writing.attach_planning_notes(self.units, self.pages, '老师批改一下作文')
        tasks = writing.units_to_tasks(units, '老师批改一下作文', 240)
        self.assertEqual([(t['images'], t['unit']['draft']) for t in tasks],
                         [([5, 7], self.full['draft']), ([5, 6, 8], self.story['draft'])])
        with patch.object(writing, 'encode_image', side_effect=lambda p, _: ('photo', p)), \
             patch.object(writing, '_page_hint', side_effect=lambda p, _: p['text']), \
             patch.object(writing, 'prompt_task', return_value=None):
            parts = [writing.unit_content({'image_catalog': self.pages}, t, '', 1600) for t in tasks]
        self.assertIn('是本篇构思笔记', parts[0][-1]['text'])
        self.assertEqual([x for x in parts[1] if isinstance(x, tuple)], [('photo','5'), ('photo','6'), ('photo','8')])
        self.assertNotIn('began to lave', str(parts[1]))
        self.assertIn('卷面分', parts[1][-1]['text'])

    def test_separate_requests_real_manuscripts_and_ambiguous_ownership(self):
        for words in ('草稿和定稿都帮我改一下', '两份请分别改'):
            self.assertEqual(writing.attach_planning_notes(self.units, self.pages, words), self.units)
        self.assertEqual(writing.attach_planning_notes([self.notes], self.pages, '批改'), [self.notes])
        separate = dict(self.notes, label='应用文·另一篇投稿', draft=[[5, '整篇习作']])
        ambiguous = [self.notes, self.full, dict(self.full)]
        for units in ([separate, self.full], ambiguous):
            self.assertEqual(writing.attach_planning_notes(units, self.pages, '老师批改一下作文'), units)
        self.pages[2]['text'] = 'A Different Assignment'
        self.assertEqual(writing.attach_planning_notes(self.units, self.pages, '批改'), self.units)
