import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from helpdesk.autopilot.pipeline import PipelineMixin, VERDICT_VOTES


class AlignedSources(unittest.TestCase):
    def check(self, keys, ours='D', votes=None):
        pipeline = PipelineMixin()
        pipeline.store = Mock()
        pipeline.settings = SimpleNamespace(verdict_model='test', answer_model='test')
        pipeline.brain = Mock()
        pipeline.brain.verdict.return_value = {46: (ours, 'printed wording')}
        if votes:
            pipeline.brain.verdict.side_effect = [{46: (v, 'printed wording')} for v in votes]
        task = dict(type='完形填空', material='one exercise', targets='46', images=[1, 2])
        pipeline._check_key(1, {'group_name': 'test'}, {'answer_keys': keys}, task, 1, 1, '46 ' + ours)
        return pipeline

    @staticmethod
    def key(image, letter, mapped=True):
        return dict(image=image, key='6.' + letter, student_key={46: letter} if mapped else {})

    def test_disagreement_includes_agreeing_source_and_workbench_record(self):
        pipeline = self.check([self.key(1, 'D'), self.key(1, 'A'), self.key(1, 'D')])
        # The first two votes agree: they are the majority, the third is not asked.
        self.assertEqual(2, pipeline.brain.verdict.call_count)
        for call in pipeline.brain.verdict.call_args_list:
            self.assertIn('分别给出 D、A', '\n'.join(call.args[3]))
        self.assertIn('分别给出 D、A', pipeline.store.event.call_args.args[1])
        pipeline.brain.answer.assert_not_called()

    def test_verified_passage_against_marked_paper_is_explained_for_the_final_choice(self):
        pipeline = PipelineMixin()
        pipeline.store = Mock()
        pipeline.settings = SimpleNamespace(verdict_model='test', answer_model='test')
        pipeline.brain = Mock()
        pipeline._corrections = Mock(return_value={28:'D', 31:'D'})
        passage = 'A thick skin is coated in a waxy substance that limits water loss.'
        options = dict(A='soil', B='roots', C='skin', D='leaves')
        item = dict(stem='Which is similar in function?', options=options, passage=passage)
        task = dict(type='阅读理解', material='Cacti', targets='28,31', images=[3,4],
                    _semantic_items={'28':item}, _independent_reading={'28':'C'})
        pipeline.brain.verdict.return_value = {28:('C','“a waxy substance that limits water loss” 保水作用相同。')}
        pipeline._check_key(186, {'group_name':'test'}, {}, task, 1, 1, '28 C，31 D')
        body = pipeline._explain_paper_conflicts('第28题选C。第31题选D。','28 C，31 D',task)
        self.assertIn('订正是 D',body)
        self.assertIn('更支持 C',body)
        self.assertEqual(body.count('任课老师'),1)
        self.assertEqual(pipeline._explain_paper_conflicts(body,'28 C，31 D',task),body)
        self.assertNotIn('任课老师',pipeline._explain_paper_conflicts('第28题选D。','28 D',task))
        pipeline.brain.verdict.return_value = {28:('C','“this quotation appears on another page” 理由。')}
        pipeline._check_key(186, {'group_name':'test'}, {}, task, 1, 1, '28 C，31 D')
        self.assertNotIn('_paper_conflicts',task)
        self.assertIn('还不能定论',pipeline._explain_paper_conflicts('第28题选C。','28 C',task))
        pipeline._corrections.side_effect = lambda p,t,verified_only=False: {} if verified_only else {28:'D'}
        pipeline.brain.verdict.return_value = {28:('C','“a waxy substance that limits water loss” 保水作用相同。')}
        pipeline._check_key(186, {'group_name':'test'}, {}, task, 1, 1, '28 C，31 D')
        self.assertNotIn('_paper_conflicts',task)

    def test_split_first_votes_ask_the_third(self):
        # #142 item 46 went A/D/D: the third vote decided.
        pipeline = self.check([self.key(1, 'D'), self.key(1, 'A'), self.key(1, 'D')], votes=['A', 'D', 'D'])
        self.assertEqual(VERDICT_VOTES, pipeline.brain.verdict.call_count)
        self.assertIn('第46题 A/D/D', pipeline.store.event.call_args_list[-1].args[1])

    def test_unmapped_neighbor_and_duplicate_do_not_trigger_disagreement(self):
        for keys in ([self.key(1, 'D'), self.key(1, 'A', mapped=False)],
                     [self.key(1, 'D'), self.key(1, 'D')]):
            self.check(keys).brain.verdict.assert_not_called()
        for keys in ([self.key(1, 'D'), self.key(2, 'A')],
                     [self.key(1, 'A'), self.key(1, 'D', mapped=False)]):
            pipeline = self.check(keys)
            self.assertNotIn('分别给出', '\n'.join(pipeline.brain.verdict.call_args.args[3]))

    def test_grammar_alternatives_are_checked_as_whole_fills(self):
        from helpdesk.autopilot.search import key_conflicts
        key = dict(image=1, key='59.that/which', student_key={59: 'that/which'})
        for accepted in ('that', 'which', 'which / that', 'that 或 which'):
            self.assertFalse(key_conflicts('59 '+accepted, key, grammar=True)['wrong'])
        for wrong in ('and', 'that/what', 'that or what', 'that 或 what', 'that which'):
            self.assertTrue(key_conflicts('59 '+wrong, key, grammar=True)['wrong'])
        self.assertTrue(key_conflicts('59 carry', dict(key='59.carry/carry out',
                        student_key={59: 'carry/carry out'}), grammar=True)['wrong'])

        pipeline = PipelineMixin()
        pipeline.store = Mock()
        pipeline.settings = SimpleNamespace(verdict_model='test', answer_model='test')
        pipeline.brain = Mock()
        task = dict(type='语法填空', targets='59', images=[1])
        payload = dict(answer_keys=[key])
        self.assertIsNone(pipeline._check_key(168, {'group_name': 'test'}, payload, task, 1, 3, '59 that'))
        pipeline.brain.verdict.assert_not_called()
        pipeline.brain.verdict.return_value = {59: ('that/which', '定语从句缺主语')}
        text = '第59空填 that，指代 foods。\n\n【汇总】59 that'
        pipeline.brain.answer.return_value = text
        self.assertEqual(pipeline._check_key(168, {'group_name': 'test'}, payload, task, 1, 3, '59 and'), text)
        self.assertEqual(pipeline.brain.answer.call_count, 1)
        self.assertNotIn('不一致', pipeline._key_note(payload, task, '59 that'))

    def test_other_article_cannot_dispute_two_gap_answers_on_same_photo(self):
        task = dict(type='七选五', images=[1], targets='36,37', material='Carbon removal and climate change')
        reading = dict(image=1, key='1.C；2.D', student_key={}, passage='Museum volunteers display restored maps.')
        gap = dict(image=1, key='1.E；2.G', student_key={36: 'E', 37: 'G'},
                   passage=task['material'], located_only=True, supplemental=True, mixed_page=True, paper_kind='七选五')
        pipeline = PipelineMixin()
        pipeline.store = Mock()
        pipeline.brain = Mock()
        for keys in ([reading, gap], [gap, reading]):
            payload = dict(answer_keys=keys)
            chosen, own, _ = pipeline._task_keys(payload, task)
            self.assertEqual(chosen, [gap])
            self.assertIs(own, gap)
            self.assertIsNone(pipeline._check_key(1, {'group_name': 'test'}, payload, task, 1, 2, '36 E，37 G'))
            pipeline.brain.verdict.assert_not_called()
            pipeline.brain.answer.assert_not_called()
