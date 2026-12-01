import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from helpdesk.autopilot import writing_units as writing


class SeparateWritingPrompts(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / 'picture'
        path.touch()
        self.units = [
            dict(kind='应用文', label='Greatness from the Ordinary', prompt=[[4, '左页下半']], draft=[]),
            dict(kind='读后续写', label='公开演讲恐惧', prompt=[[4, '右页']], draft=[]),
            dict(kind='作文其他', label='My Dream Career', prompt=[], draft=[[5, '整页']]),
            dict(kind='读后续写', label='友谊长椅', prompt=[], draft=[[6, '整页']]),
        ]
        for unit in self.units:
            unit['status'] = 'pending'
        self.pages = [dict(id=100+n, image_number=n, image_path=str(path), text='') for n in range(3, 7)]

    def plan(self, text):
        tasks = writing.units_to_tasks(self.units, text, 232)
        question = dict(parts=[dict(id=n, kind='image') for n in (104, 105, 106)] + [dict(kind='text',text=text)],
                        image_catalog=self.pages, context_plan={'writing_units':self.units})
        return question, tasks, writing.separate_prompt_sheet(question, tasks)

    def test_both_regions_delivered_with_one_copy_of_the_separate_page(self):
        question, tasks, note = self.plan('批改下这两篇作文')
        self.assertEqual([u['status'] for u in self.units[:2]], ['仅题面', '仅题面'])
        self.assertIn('第1张图里还有Greatness from the Ordinary、公开演讲恐惧', note)
        self.assertEqual(len(tasks), 2)
        with patch.object(writing, 'encode_image', return_value={'type':'image_url'}):
            parts = [writing.unit_content(question, task, '', 1600) for task in tasks]
        self.assertEqual([[p['type'] for p in part].count('image_url') for part in parts], [2, 1])
        self.assertTrue(all(not t['unit']['prompt'] for t in tasks))
        self.assertIn('左页下半：Greatness from the Ordinary；右页：公开演讲恐惧', str(parts[0]))
        self.assertNotIn('公开演讲恐惧', str(parts[1]))

    def test_explicit_scope_and_historical_pages(self):
        self.units[1]['prompt'][0][0] = 3
        question, tasks, note = self.plan('只改续写')
        self.assertEqual(self.units[0]['status'], 'skipped_by_student')
        self.assertEqual(len(tasks), 1)
        self.assertEqual(note, '')

    def test_prompt_guidance_is_still_a_separate_task(self):
        _, tasks, note = self.plan('给我说说这几篇怎么写')
        self.assertEqual(len(tasks), 4)
        self.assertEqual(note, '')

