import re
import unittest
from unittest.mock import patch

from helpdesk.autopilot.course_review import _local_fact_note, repair_writing_advice, writing_advice_note
from helpdesk.autopilot.fact_review import printed_facts
from helpdesk.autopilot.semantic_review import _reading_sheets


class PaperFactReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sheets = _reading_sheets()
        cls.bci = next(s['paragraphs'] for s in sheets if s['paragraphs'][0].startswith('Scientists are advancing'))
        cls.books = next(s['paragraphs'] for s in sheets if 'LitBox' in ' '.join(s['paragraphs']))
        cls.crops = next(s['paragraphs'] for s in sheets if 'garden crops' in ' '.join(s['paragraphs']))
        cls.road = next(s['paragraphs'] for s in sheets if s['paragraphs'][0].startswith('While safety'))

    def test_paragraph_attributions_without_an_english_quote(self):
        for paper, claim, good in [
            (self.bci, '具体怎么工作，看第二段。系统把传感器植入运动皮层。', '第三段'),
            (self.bci, '第三段就讲了系统利用概率计算区分两类信号，识别了125,000个词。', '第四段'),
            (self.books, '题目限定第四段。这一段说销售支持了她，读者选小社书的比例接近大社。', '第三段'),
            (self.road, '第一段说修路让人快速通过，却没算真实成本。', '第五段'),
            (self.crops, '现代耕作方式有问题这句话在第三段确实成立。', '第四段'),
        ]:
            with self.subTest(claim=claim):
                self.assertTrue(printed_facts(paper, claim))
                self.assertFalse(printed_facts(paper, re.sub(r'第[一二三四五六七]段', good, claim)))
        self.assertFalse(printed_facts(self.bci, '第二段讲本次系统的不同。第三、四段提到了运动皮层和概率计算。'))
        self.assertFalse(printed_facts(self.crops, '尾段倡议保护农田。再化简中间各段首句，问题出在现代耕作方式。'))

    def test_risk_is_neither_absence_nor_observed_behavior(self):
        self.assertTrue(printed_facts(self.bci, '文章既没谈存储，也没谈用户授权。'))
        self.assertTrue(printed_facts(self.bci, '设备一定会保存私人想法。'))
        self.assertFalse(printed_facts(self.bci, '文章提到记录私人想法的风险，没有说一定会保存私人想法。'))

    def test_other_study_does_not_become_this_one(self):
        self.assertTrue(printed_facts(self.bci, '文章末尾提到系统是针对单人定制的。'))
        self.assertFalse(printed_facts(self.bci, '另一项研究的系统是针对单人定制的。'))
        self.assertFalse(printed_facts(self.bci, '文中未说明本系统是针对单人定制的。'))

    def test_relative_location_needs_two_independent_anchors(self):
        before = 'Montgomery谈的是防病能力，而前一段刚说完问题在于现代耕作。'
        self.assertTrue(printed_facts(self.crops, before))
        self.assertFalse(printed_facts(self.crops, before.replace('前一段','后一段')))

    def test_reviewer_cannot_turn_a_denied_cure_into_a_claim_of_cure(self):
        from types import SimpleNamespace
        line = '原文没有说这种方法可以治愈瘫痪。'
        fact = dict(issue='subject', paragraph=1, source='the imagined speech of four paralyzed volunteers', claim=line, reason='患者属于实验对象')
        block = dict(text='\n'.join(self.bci), questions={}, verified_paragraphs=True)
        with patch('helpdesk.autopilot.paper_context.reading_passages', return_value=[block]), patch('helpdesk.autopilot.course_review._read_fact', return_value=fact) as judge:
            self.assertEqual(_local_fact_note({},dict(type='阅读理解'),line,SimpleNamespace(local_model_url='',local_model='',local_model_timeout=1)), '')
            self.assertEqual(judge.call_count,1)

    def test_unsampled_writing_advice(self):
        task = dict(type='作文其他',focus='作文怎么练')
        issue = '这些问题都能靠先把简单句写对彻底解决。练上两周，你会明显感觉句子稳了。'
        self.assertTrue(writing_advice_note({}, task, issue))
        self.assertFalse(writing_advice_note({}, task, '先写三句，逐句核对主语和谓语，再记录哪类错重复出现。'))
        self.assertFalse(writing_advice_note({}, dict(task, writing_sources=[dict(role='draft',id=2)]), issue))
        self.assertFalse(writing_advice_note({'parts':[dict(kind='text',text='我写的是 He go yesterday. 怎么改')]}, task, issue))
        old = '按富兰克林法对照原文。\n\n一句只放一个动作，错误率立刻往下掉。\n\n练上两周，你会明显感觉句子稳了。'
        revised, note = repair_writing_advice({},task,old)
        self.assertTrue(note)
        self.assertTrue(revised.startswith('按富兰克林法对照原文。\n\n'))
        self.assertEqual(len(revised.split('\n\n')), 3)
        self.assertEqual(repair_writing_advice({},task,revised), (revised, ''))


if __name__ == '__main__':
    unittest.main()
