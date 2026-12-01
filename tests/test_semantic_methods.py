import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helpdesk.autopilot import reading_claims, semantic_review as review


class MethodReviewTests(unittest.TestCase):
    def setUp(self):
        self.task = dict(type='客观题方法', material='C篇', focus='这篇如何用三化法', images=[1], targets='全部')
        first = self.enterContext(tempfile.TemporaryDirectory())
        self.photo = Path(first) / 'paper.jpg'
        self.photo.write_bytes(b'independent original')
        self.payload = dict(image_catalog=[dict(id=1, image_number=1, image_path=str(self.photo), text='')])
        self.sheet = dict(review._reading_sheets()[0], photos=[hashlib.sha256(self.photo.read_bytes()).hexdigest()])
        self.enterContext(patch.object(review, '_reading_sheets', return_value=[self.sheet]))

    def test_checked_question_rows_are_scoped_to_the_photos_and_pre_answer_request(self):
        partial = dict(photos=self.sheet['photos'], paragraphs=[], question_rows_only=True,
                       questions={'32': {'stem': 'What can be learned?', 'options': {}}})
        photos = self.payload['image_catalog']
        with patch.object(review, '_reading_sheets', return_value=[partial]):
            self.assertIsNone(review.reading_transcript(photos, {'32'}))
            self.assertIsNone(review.reading_transcript(photos, {'26'}, include_question_rows=True))
            self.assertIsNone(review.reading_transcript(photos, include_question_rows=True))
            self.assertIs(partial, review.reading_transcript(photos, {'32', '35'}, include_question_rows=True))
            other = self.photo.with_name('other.jpg')
            other.write_bytes(b'other original')
            self.assertIsNone(review.reading_transcript(photos + [dict(image_path=str(other))], {'32'},
                                                        include_question_rows=True))
        with patch.object(review, '_reading_sheets', return_value=[partial, self.sheet]):
            self.assertIs(self.sheet, review.reading_transcript(photos, {'32'}, include_question_rows=True))

    def test_method_routes_preserve_the_concrete_exercise_type(self):
        self.assertEqual(review.review_kind(self.task), '阅读理解')
        self.assertEqual(review.review_kind(dict(self.task, material='七选五')), '七选五')
        self.assertEqual(review.review_kind(dict(self.task, material='完形填空')), '完形填空')
        theory = dict(self.task, focus='老师你说的对应词法是还原名词吗', material='对应词法')
        self.assertEqual(review.review_kind(theory), '')
        self.assertEqual(review.check(self.payload, theory, '36 A', None), ({}, {}, []))

    def test_known_ink_survives_missing_grading_and_respects_target(self):
        from helpdesk.autopilot import cloze_context
        page = {'image_number': 3}
        with patch.object(cloze_context, 'printed_page', return_value={'unclear_corrections': {'55': 'A'}}):
            self.assertIn('图3完形第55题：黑笔原选 A，红笔订正未能辨清', cloze_context.ink_notes([page], [55]))
            self.assertEqual(cloze_context.ink_notes([page], [54]), '')
        with patch.object(cloze_context, 'printed_page', return_value=None):
            self.assertEqual(cloze_context.ink_notes([page]), '')

    def test_printed_items_follow_question_numbers_across_input_orders(self):
        items = {n: dict(passage='Same passage', stem='Question '+n, options={'A':'First', 'B':'Second'})
                 for n in ('11', '9', '10')}
        text = review.source_text(items)
        self.assertEqual(text, review.source_text(dict(reversed(items.items()))))
        self.assertLess(text.index('第9题'), text.index('第10题'))
        self.assertLess(text.index('第10题'), text.index('第11题'))

    def test_photo_identity_and_question_scope(self):
        items = review.material_items(self.payload, self.task, {'31'})
        self.assertEqual(set(items), {'31'})
        self.assertEqual(set(items['31']), {'stem', 'options', 'passage'})
        self.assertEqual(items['31']['options']['A'], 'Why the Rush?')
        self.assertIn('not just rush through', items['31']['passage'])
        self.photo.write_bytes(b'changed question page')
        self.assertIsNone(review.reading_transcript(self.payload['image_catalog']))

    def test_visual_choices_bind_only_to_the_matching_printed_stem(self):
        q = self.sheet['questions']['31']
        photo = dict(text='\n'.join(self.sheet['paragraphs']), questions={'31': q['stem']}, image_number=1)
        with patch('helpdesk.autopilot.paper_context.reading_passages', return_value=[photo]):
            self.assertEqual(review._bound_readings(self.payload, self.task, {'31': [q]})['31']['options'], q['options'])
            other = dict(q, stem='Which of the titles is not suitable?')
            self.assertFalse(review._bound_readings(self.payload, self.task, {'31': [other]}))
            self.assertFalse(review._bound_readings(self.payload, self.task, {'30': [q]}))

    def test_when_question_retains_the_explicit_finding_from_that_event(self):
        stem = 'What did Lee discover about herself when helping her cousin?'
        event = 'When a cousin asked for help, she discovered that she could read the writing.'
        passage = event + ' She later realized this skill was in demand.'
        self.sheet.update(paragraphs=[passage], requires_question_scope=True)
        self.sheet['questions'] = {'25': dict(self.sheet['questions']['31'], stem=stem)}
        item = review.material_items(self.payload, self.task, {'25'})['25']
        self.assertEqual(item['passage'], event)
        self.assertIsNone(review.reading_transcript(self.payload['image_catalog'], {'28'}))
        self.assertIsNone(review.reading_transcript(self.payload['image_catalog']))
        for text, question in [(passage, stem.replace('when', 'after')),
                               (passage + ' ' + event, stem),
                               ('When a cousin asked for help, she discovered something. It was her skill.', stem),
                               ('When the job ended, she discovered that she could help a cousin read old writing.', stem),
                               ('When a cousin asked for help while a job ended, she discovered that she could read wills.', stem),
                               (event.replace('she discovered', 'she later discovered'), stem),
                               (event.replace('she discovered', 'her brother discovered'), stem)]:
            self.assertFalse(review.event_evidence(text, question))

    def test_paragraph_claim_requires_the_printed_word_in_a_different_paragraph(self):
        self.assertTrue(reading_claims.claim_notes(self.payload, self.task, 'A的rush只抓了首段快速通过这个局部词。'))
        self.assertFalse(reading_claims.claim_notes(self.payload, self.task, 'A的rush来自末段。'))
        self.assertFalse(reading_claims.claim_notes(self.payload, self.task, '讲解标题时比较 rush 和 next。'))

    def test_quotation_may_not_cross_obscured_print(self):
        item = {'passage': 'we rush […] but we fail to account for the true costs'}
        self.assertFalse(review.supporting_quote(item, 'we rush but we fail'))
        self.assertTrue(review.supporting_quote(item, 'fail to account for the true costs'))

    def test_opening_claim_requires_literal_words_in_another_verified_paragraph(self):
        self.sheet['paragraphs'] = ['My parents gave me the most popular girls’ name of my generation.',
                                    'My husband and I agreed on Lyla if we had a girl. Boys’ names were a struggle.']
        note = reading_claims.verified_notes(self.payload, self.task, "开头一句是a girl. Boys' names were a struggle，作者遇到难题。")
        self.assertEqual(len(note), 1)
        self.assertIn('第2段', note[0])
        self.assertIn('My parents gave me', note[0])
        for sentence in ['开头一句是 My parents gave me the most popular girls’ name。', '第二段写道“Boys’ names were a struggle”。',
                         '是不是开头一句是 Boys’ names were a struggle？', '“开头一句是 Boys’ names were a struggle”这个说法不对。',
                         '讲解时比较 a girl 和 a boy。']:
            self.assertFalse(reading_claims.verified_notes(self.payload, self.task, sentence))
        self.photo.write_bytes(b'different print')
        self.assertFalse(reading_claims.verified_notes(self.payload, self.task, "开头一句是Boys' names were a struggle"))

    def test_sequence_claim_needs_a_visible_intervening_sentence(self):
        self.sheet['paragraphs'] = ['My parents gave me a common name. So I was determined to choose something unique.',
                                    'I searched through four name books. Boys’ names were a struggle.']
        body = "文章第一句说My parents gave me a common name，紧接着一句Boys'\nnames were a struggle。"
        self.assertIn('第1、2段', reading_claims.verified_notes(self.payload, self.task, body)[0])
        self.sheet['paragraphs'] = ['My parents gave me a common name.', 'Boys’ names were a struggle.']
        self.assertFalse(reading_claims.verified_notes(self.payload, self.task, body))


if __name__ == '__main__':
    unittest.main()
