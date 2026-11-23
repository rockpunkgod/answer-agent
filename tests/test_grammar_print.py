import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from helpdesk.autopilot.blank_evidence import grammar_answer_conflicts, grammar_blank_evidence
from helpdesk.autopilot.config import load
from helpdesk.autopilot.pipeline import PipelineMixin


class GrammarPrint(unittest.TestCase):
    def test_unseen_photo_and_full_collocation(self):
        page = dict(image_number=1, text='The crowd has plenty 62 ____ (cheer) about.')
        anchors = grammar_blank_evidence([page], [], [1], [62])
        self.assertIn('62', grammar_answer_conflicts('第62空填 to cheer about。', '62 to cheer', anchors))
        self.assertFalse(grammar_answer_conflicts('第62空填 to cheer。完整搭配是 to cheer about。', '62 to cheer', anchors))
        self.assertFalse(grammar_answer_conflicts('第62空不要填 to cheer about。', '62 to cheer', anchors))

    def archive(self, qid, ids, numbers, material):
        path = load().db_path
        if not path.is_file():
            self.skipTest('No local archive')
        db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
        self.addCleanup(db.close)
        catalog = []
        for i, mid in enumerate(ids, 1):
            row = db.execute('select image_path,text from messages where id=?', (mid,)).fetchone()
            if not row or not row[0] or not Path(row[0]).is_file():
                self.skipTest('Original photo unavailable')
            catalog.append(dict(image_path=row[0], text=row[1], image_number=i))
        evidence = grammar_blank_evidence(catalog, [], list(range(1, len(ids)+1)), numbers, material)
        return evidence, db.execute('select answer,summary from questions where id=?', (qid,)).fetchone()

    def test_sent_answers_against_originals(self):
        for qid, ids, numbers, material in [(11, [92, 94], ['58', '63', '65'], '秦腔'),
                                            (16, [228], ['62'], '刮痧'), (18, [267], ['62', '64'], '贵州')]:
            with self.subTest(qid=qid):
                evidence, (body, summary) = self.archive(qid, ids, numbers, material)
                self.assertEqual(set(grammar_answer_conflicts(body, summary, evidence)), set(numbers))
        other, _ = self.archive(11, [92, 94], ['63', '65'], 'The ink brush, or maobi')
        self.assertFalse(any(item.get('verified') for item in other.values()))
        basketball, _ = self.archive(18, [267], ['62', '64'], '贵州')
        self.assertEqual(set(grammar_answer_conflicts('', '62 cheers，64 ourselves', basketball)), {'62', '64'})
        self.assertFalse(grammar_answer_conflicts('', '62 to cheer，64 ours', basketball))

    def test_numbering_restarts_on_a_single_new_page(self):
        page = dict(image_number=1, text='（五）第一篇语法填空\nWild horses race near 62 ____ (sleep) animals in the desert.\n'
                    '（六）第二篇语法填空\nTwo musicians stand near 62 ____ (play) children in the garden.')
        chosen = grammar_blank_evidence([page], [], [1], ['62'], 'Two musicians')
        self.assertEqual(chosen['62']['hint'], 'play')
        self.assertEqual(grammar_blank_evidence([page], [], [1], ['62'], '语法填空'), {})

    def test_retry_needs_both_fills_and_the_printed_boundary(self):
        anchors, _ = self.archive(18, [267], ['62', '64'], '贵州')
        student_body = '第62空填 to cheer about。\n再答64。这一空所在的整句没有识别出来，请补拍。'
        summary = '62 to cheer about，64 待定'
        service = SimpleNamespace(store=Mock(), brain=Mock())
        task = dict(type='语法填空', targets='62,64')
        def review():
            return PipelineMixin._check_grammar_print(service, 18, {'group_name': '测试'}, {}, task,
                                                      1, 1, student_body, summary, anchors, ['64'])
        service.brain.answer.return_value = student_body + '\n【汇总】' + summary
        pending_body, pending_summary = review()
        self.assertEqual(pending_summary, '62 to cheer，64 ours')
        self.assertNotIn('补拍', pending_body)
        self.assertIn('横线后已经印有 about', pending_body)
        self.assertIn('our culture', pending_body)
        self.assertNotIn('_grammar_pending', task)
        corrected = '第62空填 to cheer。cheer about 是完整搭配，about 已印。\n第64空填 ours，指代 our culture。'
        service.brain.answer.return_value = corrected + '\n【汇总】62 to cheer，64 ours'
        self.assertEqual(review(), (corrected, '62 to cheer，64 ours'))
        self.assertIn('bring Chinese culture', service.brain.answer.call_args.kwargs['task']['recovered']['64']['sentence'])
        service.brain.answer.return_value = student_body + '\n【汇总】' + summary
        previous = '第60空填 where，这里修饰地点。\n第61空按原图复核仍看不清。\n' + student_body
        body, result = PipelineMixin._check_grammar_print(service, 18, {'group_name': '测试'}, {},
                                                          dict(type='语法填空', targets='60-64'), 1, 1, previous,
                                                          '60 where，61 待定，' + summary, anchors, ['64'])
        self.assertIn('第60空填 where，这里修饰地点。', body)
        self.assertIn('第61空按原图复核仍看不清。', body)
        self.assertEqual(result, '60 where，61 待定，62 to cheer，64 ours')
        self.assertEqual(service.brain.answer.call_args.args[2], '62、64')

    def test_failed_rewrite_completes_only_exact_reviewed_questions(self):
        from helpdesk.autopilot.segments import summary_items
        for qid, ids, name, expected in [
            (11, [92, 94], '秦腔', {'58': 'was added', '63': 'into', '65': 'whereas'}),
            (16, [228], '刮痧', {'62': 'which'}),
            (18, [267], '贵州', {'62': 'to cheer', '64': 'ours'})]:
            with self.subTest(question=qid):
                anchors, (old, _) = self.archive(qid, ids, list(expected), name)
                service = SimpleNamespace(store=Mock(), brain=Mock())
                service.brain.answer.side_effect = OSError('offline')
                task = dict(type='语法填空', targets='、'.join(expected))
                summary = '，'.join(n + ' 待定' for n in expected)
                body, result = PipelineMixin._check_grammar_print(service, qid, {'group_name': '测试'}, {}, task,
                                                                  1, 1, old, summary, anchors, list(expected))
                self.assertEqual({n: w for n, _, w in summary_items(result)}, expected)
                self.assertNotIn('补拍', body)
                self.assertFalse(grammar_answer_conflicts(body, result, anchors))
                if qid == 11:
                    self.assertIn('可行示例', result)
                    self.assertIn('没有给出唯一标准连词', body)
                self.assertNotIn('_grammar_pending', task)
                self.assertEqual(service.brain.answer.call_count, 1)
