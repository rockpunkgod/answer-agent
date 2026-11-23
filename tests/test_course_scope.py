import unittest

from helpdesk.autopilot import course_review, semantic_review


class CourseScopeTests(unittest.TestCase):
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
