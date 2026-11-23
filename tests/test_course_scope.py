import unittest

from helpdesk.autopilot import course_review, semantic_review


class CourseScopeTests(unittest.TestCase):
    def test_noun_modifier_explanation_preserves_completion_and_qualified_claims(self):
        old = ('名词前的修饰位置要的是形容词。它的形容词形式是 engineering，工程实践就是 engineering practices。'
               '但这里空后已经有 practices 这个中心词了，空只负责修饰，所以取的是它的形容词用法，填 engineering。')
        fixed = course_review.repair_grammar_scope(old)
        self.assertIn('既可以是形容词，也可以是名词', fixed)
        self.assertIn('名词 engineering 修饰 practices', fixed)
        self.assertNotIn('它的形容词', fixed)
        self.assertTrue(fixed.endswith('填 engineering。'))
        self.assertEqual(course_review.repair_grammar_scope(fixed), fixed)
        for text in ('不能说名词前只能用形容词。', '这一空用形容词作定语。', '名词前一定是形容词，这个说法不对。'):
            self.assertEqual(course_review.repair_grammar_scope(text), text)
        efficiency = 'they are much efficiently，系动词后面直接跟副词，这个结构立不住。此处填 more efficient。'
        self.assertIn('不能说明这些系统本身效率更高', course_review.repair_grammar_scope(efficiency))
        self.assertEqual(course_review.repair_grammar_scope('He is here 可以说明位置。'), 'He is here 可以说明位置。')

    def test_grammar_keeps_the_natural_answer_without_disallowing_agentless_passives(self):
        task = {'type': '语法填空'}
        self.assertTrue(course_review.check(task, '这里没有施动者，讲的又是开放这件事，用被动就把意思讲偏了。', '', None))
        self.assertFalse(course_review.check(task, '本题用 will open 很自然。被动句可以不写施动者。', '', None))

    def test_narrative_title_and_expository_title_have_distinct_scopes(self):
        task = {'type': '阅读理解', 'reading_genre': '记叙文'}
        self.assertTrue(course_review.check(task, '标题题是全文主旨任务，我用三化法走一遍。', '', None))
        self.assertTrue(course_review.check(task, '三化法不是给标题题准备的，刚才的做法作废。', '', None))
        for correct in ('刚才我用三化法讲这篇记叙文，用错了。', '如果是论述结构清楚的说明文，我用三化法走一遍。'):
            self.assertFalse(course_review.check(task, correct, '', None))
        self.assertFalse(course_review.check(dict(task, reading_genre='说明文'), '我用三化法走一遍。', '', None))

    def test_only_adjudicate_requested_questions(self):
        task = {'type': '阅读理解', 'targets': '31', 'quoted_reading': 135}
        summary = '28 C People walk less；29 A Keep their cities livable；31 A Why the Rush?'
        self.assertEqual(semantic_review.review_summary(task, summary), '31 A Why the Rush')
        self.assertEqual(semantic_review.review_summary(dict(task, targets='全部'), summary), summary)
