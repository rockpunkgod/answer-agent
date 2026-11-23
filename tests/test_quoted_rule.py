import json
import unittest
from unittest.mock import Mock

from helpdesk.autopilot.brain import DeepSeek
from helpdesk.autopilot.config import load
from helpdesk.autopilot.quote_context import bind_quoted_rules, resolve_quotes
from helpdesk.autopilot.segments import followup_summary


class QuotedRuleTests(unittest.TestCase):
    def setUp(self):
        self.settings = load()
        self.question = dict(id=19, student='同学', group_name='test', history=[], image_catalog=[],
                             parts=[dict(id=273, kind='text', text='老师作文重写该怎么做？'),
                                    dict(id=278, kind='text', text='助教(助教):\n第6空 trade their surplus items...\n'
                                                                 '那像which后面跟的从句也要有谓语是么')])
        store = Mock()
        store.all.return_value = []
        resolve_quotes(store, self.settings, self.question, self.question['parts'])

    def test_both_questions_survive_even_when_classifier_asks_only_for_old_blank(self):
        model = DeepSeek(self.settings)
        model._chat = Mock(return_value=json.dumps(dict(needs_answer=True, type='其他英语问题', scope='specific',
                    tasks=[dict(type='语法填空', material='第6空', targets='6', images=[])])))
        tasks = model.classify(self.question)['tasks']
        self.assertEqual(['作文其他', '其他英语问题'], [t['type'] for t in tasks])
        self.assertEqual(tasks, bind_quoted_rules(self.question, tasks))
        prompts = [model.conversation(self.question, t['type'], t['targets'], task=t, part=(i, 2))[-1]['content']
                   for i, t in enumerate(tasks, 1)]
        self.assertIn('作文重写', prompts[0])
        self.assertNotIn('which', prompts[0])
        self.assertIn('which', prompts[1])
        self.assertNotIn('作文重写', prompts[1])
        self.assertTrue(all('第6空' not in p for p in prompts))
        self.assertEqual('无', followup_summary(self.question, tasks[1], '', '6 for'))

    def test_concrete_quote_and_other_students_questions_remain_intact(self):
        tasks = [dict(type='语法填空', targets='6', images=[])]
        for words in ('第6空是不是也要有谓语？', '这里的which从句也要有谓语吗？', '为什么填which？'):
            self.question['parts'][1]['student_text'] = words
            self.assertIs(tasks, bind_quoted_rules(self.question, tasks))

    def test_local_model_can_preserve_a_concrete_quote_and_its_separate_writing_request(self):
        self.question['parts'][1]['student_text'] = '这里为什么选which？'
        self.question['reading'] = dict(part_roles={'273': 'writing', '278': 'other'})
        old = dict(type='语法填空', targets='6', images=[])
        result = bind_quoted_rules(self.question, [old])
        self.assertEqual(['作文其他', '语法填空'], [t['type'] for t in result])
        self.assertEqual(result[-1], old)
