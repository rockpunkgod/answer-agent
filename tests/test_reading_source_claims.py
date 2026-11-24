import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helpdesk.autopilot import reading_claims, semantic_review


class ReadingSourceClaimTests(unittest.TestCase):
    def paper(self, opening):
        sheet = next(s for s in semantic_review._reading_sheets() if s['paragraphs'][0].startswith(opening))
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'photo'
        path.write_bytes(opening.encode())
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.enterContext(patch.object(semantic_review, '_reading_sheets', return_value=[dict(sheet, photos=[digest])]))
        return dict(image_catalog=[dict(image_number=1, image_path=str(path))])

    def test_reached_peak_and_often_fell_short(self):
        payload = self.paper('Scientists are advancing')
        task = dict(type='阅读理解', images=[1], targets='32')
        repair = lambda body: reading_claims.repair_source_claims(payload, task, body)
        incorrect = 'BCI 离 74% 这个最高准确率还差得远。'
        result, notes = repair(incorrect)
        self.assertTrue(notes)
        self.assertIn('曾达到 74%', result)
        self.assertIn('常常', result)
        for valid in [result, 'BCI 的准确率曾达 74%，但并不稳定。', 'BCI 常常离 74% 这个最高准确率还差得远。',
                      '如果' + incorrect, '学生问：“' + incorrect + '”', incorrect[:-1] + '吗？',
                      '旧系统离 74% 这个最高准确率还差得远。', '看第三段。系统把传感器植入运动皮层。',
                      '第四段更进一层。脑信号有重叠，系统靠概率计算加以区分。']:
            self.assertEqual(repair(valid), (valid, []))
        self.assertEqual(reading_claims.repair_source_claims(payload, dict(task, images=[2]), incorrect), (incorrect, []))

    def test_separate_walking_from_road_investment_in_method_or_reading(self):
        payload = self.paper('While safety improvements')
        task = dict(type='阅读理解', images=[1], targets='28,29,30')
        mixed = '28题问第一段。第一段说道路投资帮我们rush through，我们却没算真实成本，行人 mobility 在下降，父母把孩子塞进车里。'
        other = '29题讲 Jane Jacobs 的原句 a decent place to live, and not just rush through。'
        result, notes = reading_claims.repair_source_claims(payload, task, mixed + '\n\n' + other)
        self.assertTrue(notes)
        self.assertIn('首段写的是行人 mobility 在下降', result)
        self.assertIn('末段才', result)
        self.assertEqual(result.split('\n\n')[1], other)
        expression = 'A的rush在首段和Jane Jacobs那句a decent place to live, and not just rush through里跨段重复。'
        method = dict(task, type='客观题方法', material='C篇', targets='全部')
        revised, _ = reading_claims.repair_source_claims(payload, method, expression)
        self.assertEqual(revised, expression.replace('rush在首段', 'rush 在末段'))
        for valid in [other, revised, '学生说：“' + expression + '”', '假如' + mixed.split('。', 1)[1],
                      '首段写步行的人少了，末段写快速通行的代价。', 'BCI 离 74% 这个最高准确率还差得远。']:
            self.assertEqual(reading_claims.repair_source_claims(payload, task, valid), (valid, []))

    def test_ineffective_campaigns_do_not_establish_government_opposition(self):
        payload = self.paper('While safety improvements')
        task = dict(type='阅读理解', images=[1], targets='28,29,30')
        incorrect = 'C说赢得政府支持，与后文城市仍被重设计相矛盾'
        body = '30题问澳大利亚的运动。' + incorrect + '；D换了对象。30选B。'
        revised, notes = reading_claims.repair_source_claims(payload, task, body)
        self.assertEqual(len(notes), 1)
        self.assertIn('没有交代政府的态度', revised)
        self.assertTrue(revised.endswith('D换了对象。30选B。'))
        for valid in [revised, '30题的C说赢得政府支持，原文没有交代政府的态度。', '29题。' + incorrect,
                      '30题。学生问：“' + incorrect + '吗？”', '30题。不能说' + incorrect]:
            self.assertEqual(reading_claims.repair_source_claims(payload, task, valid), (valid, []))
