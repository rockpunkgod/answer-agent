import unittest

from helpdesk.autopilot.segments import check_summary


class SummaryConclusionTests(unittest.TestCase):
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


if __name__ == '__main__':
    unittest.main()
