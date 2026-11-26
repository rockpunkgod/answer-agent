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

    def test_quoted_method_keeps_one_course_task_in_fresh_and_stored_plans(self):
        words = '老师，是不是我三化法用的有问题呀？三化法咋用啊？'
        part = dict(id=3135, kind='text', text=words, student_text=words,
                    quoted=dict(text='按三化法搭框架', source='answer'))
        reading = dict(explain=[], skip=[], find_wrong=False, writing=False, part_roles={'3135': 'general_rule'})
        question = dict(self.question, parts=[part], reading=reading)
        method = dict(type='客观题方法', material='三化法（阅读框架搭建方法）', targets='全部',
                      focus='三化法用得是否合适，具体怎么用', images=[])
        duplicate = dict(type='其他英语问题', material=words, focus=words, targets='全部',
                         images=[], quoted_rule=3135)
        model = DeepSeek(self.settings)
        model._chat = Mock(return_value=json.dumps(dict(needs_answer=True, type='客观题方法',
                                                        scope='new', tasks=[method])))
        tasks = model.classify(question)['tasks']
        self.assertEqual([t['type'] for t in tasks], ['客观题方法'])
        self.assertEqual(bind_quoted_rules(question, [method, duplicate]), [method])
        self.assertEqual(bind_quoted_rules(question, [method]), [method])
        prompt = model.conversation(question, tasks[0]['type'], tasks[0]['targets'], task=tasks[0])[-1]['content']
        self.assertIn('三化法', prompt)
        self.assertNotIn('解释这条一般语法规则', prompt)
        part['student_text'] = '我三化法用错了吗？具体怎么用啊？'
        self.assertEqual(bind_quoted_rules(question, [method, duplicate]), [method])

    def test_distinct_rule_and_method_can_share_a_message_or_a_batch(self):
        method = dict(type='客观题方法', material='三化法', targets='全部', focus='', images=[])
        def reply(mid, text):
            return dict(id=mid, kind='text', text=text, student_text=text, quoted=dict(text='上次的讲解'))
        cases = [[reply(1, '三化法咋用？which从句也要有谓语吗？')],
                 [reply(1, '三化法咋用？'), reply(2, 'which从句也要有谓语吗？')]]
        for parts in cases:
            q = dict(self.question, parts=parts, reading=dict(part_roles={str(p['id']): 'general_rule' for p in parts}))
            tasks = bind_quoted_rules(q, [method])
            self.assertEqual([t['type'] for t in tasks], ['客观题方法', '其他英语问题'])
            self.assertEqual(tasks[1]['quoted_rule'], parts[-1]['id'])
