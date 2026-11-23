import json
import sqlite3
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from helpdesk.autopilot import gap_review, gap_transcripts
from helpdesk.autopilot.brain import DeepSeek, ModelError
from helpdesk.autopilot.common import question_numbers
from helpdesk.autopilot.config import load
from helpdesk.autopilot.pipeline import PipelineMixin


class GapReviewTests(unittest.TestCase):
    def test_choice_text_and_antecedent_are_separate_checks(self):
        sheet = next(s for s in gap_transcripts._sheets() if s.get('reviewed_reasoning', {}).get('40', [''])[0] == 'G')
        items = gap_transcripts.printed_items(sheet, {'40'})
        checked = gap_transcripts.checked_reasoning(sheet, items)
        closing = '40 G It is, in fact, the technically correct and etiquette-approved choice.'
        for wrong in ['第40空选G。G把礼物定性为礼节上正确的选择。', '第40空选G。It指的是带礼物。',
                      '第40空选G。G Gifts, in fact, are the technically correct and etiquette-approved choice.',
                      '第40空选E。']:
            self.assertIn('40', gap_review.conflicts(wrong, closing, items, checked))
        for right in ['第40空选G。It指按邀请不带礼物，后句补充也可以带小礼物。',
                      '第40空选G。G不是说送礼才符合礼仪，它指的是不带礼物。',
                      '第40空选G。G把礼物定性为礼节上正确的选择，这种理解不对。',
                      '第40空选G。若把G的It理解为送礼，But就转不起来。']:
            self.assertFalse(gap_review.conflicts(right, closing, items, checked))

    def test_different_photo_or_edition_cannot_inherit_the_review(self):
        sheet = next(s for s in gap_transcripts._sheets() if '36' in s.get('reviewed_reasoning', {}))
        items = gap_transcripts.printed_items(sheet, {'36'})
        self.assertEqual(set(items['36']), {'passage', 'stem', 'options'})
        self.assertEqual(set(gap_transcripts.checked_reasoning(sheet, items)), {'36'})
        altered = dict(sheet, blanks=dict(sheet['blanks'], **{'36': {'before':'Another location.', 'after':''}}))
        self.assertEqual(gap_transcripts.checked_reasoning(altered, items), {})
        altered = dict(sheet, options=dict(sheet['options'], A=sheet['options']['B'], B=sheet['options']['A']))
        self.assertEqual(gap_transcripts.checked_reasoning(altered, items), {})
        self.assertEqual(gap_review.prepare({'image_catalog': []}, dict(images=[2]), {'36'}), ({}, {}))
        self.assertEqual(gap_review.other_printed_row(sheet['options'], 'G', 'To practice writing'), 'C')
        self.assertFalse(gap_review.other_printed_row(sheet['options'], 'G', 'To'))
        self.assertTrue(gap_review.printed_quote_matches(sheet['options'], 'C', 'one must have something'))

    def archive(self, qid):
        settings = load()
        if not settings.db_path.is_file():
            self.skipTest('No local archive')
        db = sqlite3.connect(settings.db_path.as_uri() + '?mode=ro', uri=True)
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        row = db.execute('SELECT * FROM questions WHERE id=?', (qid,)).fetchone()
        if not row:
            self.skipTest('Archived work order unavailable')
        row = dict(row)
        task = next(t for t in json.loads(row['plan']) if t['type'] == '七选五')
        ids = {16:[227], 18:[264,266,267], 22:[324,325]}[qid]
        photos = []
        for index, mid in zip(task['images'], ids, strict=True):
            photo = db.execute('SELECT id,question_id,kind,role,text,image_path FROM messages WHERE id=?', (mid,)).fetchone()
            if not photo or photo['image_path'] and not Path(photo['image_path']).is_file():
                self.skipTest('Archived photo unavailable')
            photos.append(dict(photo, image_number=index))
        payload = dict(id=qid, parts=photos, image_catalog=photos, history=[], student='同学',
                       context_plan=dict(catalog_ids=[p['id'] for p in photos]))
        wanted = {str(n) for n in question_numbers(task['targets'])}
        items, facts = gap_review.prepare(payload, task, wanted)
        self.assertEqual(facts.keys(), wanted)
        return row, task, payload, items, facts

    def test_archived_errors_with_true_photos_and_normal_answer_entry(self):
        for qid in (16, 18, 22):
            with self.subTest(qid=qid):
                row, task, payload, items, facts = self.archive(qid)
                errors = gap_review.conflicts(row['answer'], row['summary'], items, facts)
                self.assertEqual(errors.keys(), facts.keys())
                if qid == 16:
                    self.assertIn('把 C 行的原文写成 G 行', errors['37'])
                if qid == 18:
                    self.assertIn('回指', errors['40'])
                if qid == 22:
                    self.assertIn('空后所引英文', errors['39'])
                    self.assertNotIn('汇总写', errors['39'])
                service = PipelineMixin()
                service.store = Mock()
                service.store.one.return_value = {'status':'ANSWERING'}
                service.settings = replace(load(), zyb_enabled=False, semantic_review_enabled=False, u2_enabled=False)
                model = DeepSeek(service.settings)
                service.brain = Mock()
                service.brain.human_sentence.side_effect = lambda sentence: sentence
                calls = []
                def answer(p, kind, targets, task, part):
                    prompt = model.conversation(p, kind, targets, task=task, part=part)[-1]['content']
                    calls.append(prompt)
                    if len(calls) == 2 and qid != 16:
                        raise ModelError('offline')
                    return row['answer'] + '\n【汇总】' + row['summary']
                service.brain.answer.side_effect = answer
                with patch.object(service, '_check_options', side_effect=AssertionError('extra option reread')), \
                     patch.object(service, '_check_key', side_effect=AssertionError('extra vote')):
                    body, closing = service._answer_by_plan(qid, dict(row, kind=task['type'], targets=task['targets'],
                                                                      plan=json.dumps([task])), payload)
                self.assertEqual(len(calls), 2)
                self.assertIn('按本卷题号定位的原文与竞争选项', calls[0])
                self.assertNotIn('【答案已核定】', calls[0])
                for n, item in items.items():
                    self.assertIn(item['passage'], calls[0])
                    self.assertIn(item['options'][facts[n][0]], body)
                self.assertIn('【答案已核定】', calls[1])
                self.assertEqual(gap_review.conflicts(body, closing, items, facts), {})
                if qid == 16:
                    self.assertIn('先看第27题', body)
                    self.assertIn('这空用瞻前顾后法', body)
                if qid == 18:
                    self.assertIn('items to fix正好接住修理这个动作', body)
                    self.assertIn('再答64', body)
                if qid == 22:
                    self.assertNotIn('showing you care', body)
                    self.assertIn('etiquette-approved', body)

    def test_only_the_failed_blank_is_replaced(self):
        row, task, payload, items, facts = self.archive(18)
        service = Mock()
        service.brain.answer.side_effect = OSError('offline')
        body = '第39空选D。保留学生这次问的感情表达解释。\n\n第40空选G。G把礼物定性为礼节上正确的选择。'
        closing = '39 D Gift-giving is a love language for a reason.，40 G It is'
        new, summary = gap_review.checked_draft(service, 18, row, payload, dict(task, _gap_print=items),
                                                1, 1, body, closing, facts)
        self.assertIn(body.split('\n')[0], new)
        self.assertIn('not bringing a gift', new)
        self.assertEqual(service.brain.answer.call_args.args[2], '40')
        self.assertFalse(gap_review.conflicts(new, summary, items, facts))
        together = '第39空选D，这个选项表达爱，第40空选F。'
        new, summary = gap_review.checked_draft(service, 18, row, payload, dict(task, _gap_print=items),
                                                1, 1, together, '39 D Gift-giving is，40 F People put', facts)
        self.assertIn('这个选项表达爱', new)
        self.assertNotIn('第40空选F', new)
        self.assertFalse(gap_review.conflicts(new, summary, items, facts))


if __name__ == '__main__':
    unittest.main()
