import json
import sqlite3
import unittest
from contextlib import closing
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

    def test_actual_sent_shuxin_and_badlands_explanations(self):
        from helpdesk.autopilot.blank_evidence import numbered_explanations
        for qid, mid, material, n, old, expected, trigger in [
            (133, 1991, 'Shuxin Town pet economy（宠物经济）', '59', 'that', 'where', '先看 59'),
            (122, 1775, 'Ⅳ.语法填空：Badlands National Park', '2', 'to live', 'to detect', '第2空括号给 live')]:
            with self.subTest(question=qid):
                anchors, _ = self.archive(qid, [mid], [n], material)
                with closing(sqlite3.connect(load().db_path.as_uri() + '?mode=ro', uri=True)) as db:
                    group = db.execute('select group_name from questions where id=?', (qid,)).fetchone()[0]
                    ledger = json.loads(db.execute('select value from kv where key=?', ('send_ledger:' + group,)).fetchone()[0])
                paragraphs = [x['text'] for x in ledger if x['kind'] == 'answer' and x['question_id'] == qid]
                start = next((i for i, p in enumerate(paragraphs) if trigger in p), None)
                if start is None:
                    # The group's send ledger keeps recent receipts only; later sends push this order out.
                    self.skipTest(f'#{qid} delivered paragraphs no longer in the send ledger')
                section = paragraphs[start:start + (2 if n == '59' else 1)]
                actual = '\n\n'.join(section)
                self.assertTrue(anchors[n]['verified'])
                self.assertEqual(numbered_explanations(actual)[n], actual)
                for fill in (old, expected):
                    self.assertIn(n, grammar_answer_conflicts(actual, n + ' ' + fill, anchors))
                self.assertIn(n, grammar_answer_conflicts(f'第{n}空填 {old}。', n + ' ' + expected, anchors))
                service = SimpleNamespace(store=Mock(), brain=Mock())
                service.brain.answer.side_effect = OSError('offline')
                task = dict(type='语法填空', targets=n)
                corrected, summary = PipelineMixin._check_grammar_print(service, qid, {'group_name': group}, {}, task,
                                                                       1, 1, actual, n + ' ' + old, anchors, [])
                self.assertEqual(summary, n + ' ' + expected)
                self.assertFalse(grammar_answer_conflicts(corrected, summary, anchors))
                self.assertIn(expected, corrected)
                self.assertFalse(task.get('_grammar_pending'))
                service.brain.answer.assert_not_called()
                if n == '2':
                    self.assertFalse(grammar_answer_conflicts('第2空如果括号给 live，才需要讨论它的形式。本卷给 detect，填 to detect。',
                                                              '2 to detect', anchors))
                else:
                    self.assertFalse(grammar_answer_conflicts('第59空不能说 where 只能用于具体地点。本句填 where。',
                                                              '59 where', anchors))
                other, _ = self.archive(qid, [mid], [n], 'unrelated passage on the same photo')
                self.assertFalse(other.get(n, {}).get('verified'))

    def test_where_is_not_inferred_from_the_noun_situation(self):
        page = dict(image_number=1, text='The staff described a challenging situation 59 ____ worried all the guests.')
        anchors = grammar_blank_evidence([page], [], [1], [59])
        self.assertIn('59', anchors)
        self.assertFalse(grammar_answer_conflicts('第59空填 that，在从句中作主语。', '59 that', anchors))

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
