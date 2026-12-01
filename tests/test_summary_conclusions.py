import unittest

from helpdesk.autopilot.segments import check_summary


class SummaryConclusionTests(unittest.TestCase):
    def test_interview_comparison_and_grammar_category(self):
        self.assertIn('相符', check_summary('第2空，其他几项，都不如B professionally。', '2 B professionally'))
        self.assertIn('第2题', check_summary('第2空，不能说其他几项，都不如B professionally。', '2 B professionally'))
        self.assertIn('相符', check_summary('第1空填定冠词 The。第3空用副词 constantly，不能只填 constant。',
                                          '1 The，3 constantly'))
        self.assertIn('第3题', check_summary('第3空不能用副词 constantly。', '3 constantly'))

    def test_reading_answers_from_135_and_136(self):
        body = ('31选B。28题问第一段指出什么现象。孩子不能walk safely就是walk less，所以C人们走路少开车多。'
                '29题问记者想做什么。decent place to live就是livable，所以A保持城市宜居。'
                '30题问可以推断出什么。运动广泛却没能阻止城市按汽车需求改造，说明效果有限，B。')
        self.assertEqual(check_summary(body, '28 C People walk less and drive more，29 A Keep their cities livable，30 B，31 B'),
                         '讲解与汇总相符：28C，29A，30B，31B')
        body = '所以第27题选B。接下来看D篇，也就是理查德·西尔斯这篇的第35题。\n这两层在原文里都能找到正面支持，所以A成立。'
        self.assertEqual(check_summary(body, '27 B The road to a favored name；35 A Enthusiastic and devoted'), '讲解与汇总相符：27B，35A')

    def test_other_question_never_confirms_a_letter_or_word(self):
        body = '第28题不能选A。第29题选A。31定B。'
        self.assertIn('第28题', check_summary(body, '28 A，29 A，31 B'))
        self.assertIn('第28题', check_summary('第29题选A。', '28 A'))
        self.assertIn('第1题', check_summary('第1空先看提示词。第2空应填reader。', '1 reader，2 reader'))
        self.assertIn('第30题', check_summary('31应该选A，不是B。', '28 C，29 A，30 B，31 A'))

    def test_rejected_uncertain_or_only_mentioned_choices_do_not_confirm(self):
        for claim in ['选A或B。', '如果选A，这句讲不通。', '不要选A。', '选A，错了。', '选A吗？',
                      '所以A和B都应排除。', 'A. Apple  B. Banana。', '一度以为应该选A，其实这样不对。']:
            with self.subTest(claim=claim):
                self.assertIn('第1题', check_summary('第1题，' + claim, '1 A'))
        self.assertIn('第1题', check_summary('第1题不能选A，因为原文是apple。', '1 A apple'))
        self.assertIn('正文选B，汇总选A', check_summary('第1题不能选A，这里要选B。', '1 A'))
        self.assertIn('正文选B，汇总选A', check_summary('第1题选B。A说的就是apple。', '1 A apple'))

    def test_options_and_subsections_with_repeated_numbers(self):
        body = '第3题选A。巩固第3题，B不成立，选C。'
        self.assertEqual(check_summary(body, '3 A，巩固3 C'), '讲解与汇总相符：3A，巩固3C')
        self.assertIn('汇总选A', check_summary(body, '3 A，巩固3 A'))
        self.assertIn('第3题', check_summary('第3题选A。', '【甲篇】3 A；【乙篇】3 A'))
        self.assertEqual(check_summary('第3题选A。接下来讲乙篇，第3题选B。', '【甲篇】3 A；【乙篇】3 B'),
                         '讲解与汇总相符：3A，3B')

    def test_single_item_and_open_question(self):
        self.assertEqual(check_summary('这题答案是D。', '69 D'), '讲解与汇总相符：69D')
        self.assertEqual(check_summary('用一般将来时，will open。', '3 will open'), '讲解与汇总相符：3 will open')
        self.assertEqual(check_summary('整句译文。', '无'), '无题号答案（写作或方法类）')

    def test_conclusions_are_bound_to_the_number_the_teacher_assigns(self):
        body = '第38题和前面比较。所以 E 归 37，C 归 38。第31题落D。'
        self.assertEqual(check_summary(body, '37 E，38 C，31 D'), '讲解与汇总相符：37E，38C，31D')
        self.assertIn('正文选C，汇总选E', check_summary(body, '37 E，38 E，31 D'))
        self.assertIn('第38题', check_summary('第38题，不能说这项正确。E 归 37。', '38 E'))
        self.assertIn('第31题', check_summary('第31题落D吗？', '31 D'))

    def test_grammar_alternatives_across_two_papers(self):
        body = '第59空，that 和 which 都成立。接着看楚天协作体这份卷子，第59空填 starting。'
        summary = '【湖丽衢一模】59 that/which；【楚天协作体期中】59 starting'
        self.assertIn('相符', check_summary(body, summary))
        for change in ['that 可以', 'that 和 which 都不成立', '不能说 that 和 which 都成立', 'that 成立，不能填 which']:
            with self.subTest(change=change):
                self.assertIn('没有对应结论', check_summary(body.replace('that 和 which 都成立', change), summary))
        self.assertIn('没有对应结论', check_summary(body, summary.replace('湖丽衢一模', '楚天协作体月考')))


if __name__ == '__main__':
    unittest.main()
