"""Authored fixtures using the observed nested mainPageInfo layout."""
from copy import deepcopy
import unittest
from helpdesk.zyb_question_parser import question_candidates, validate_candidates
from helpdesk.zyb_search import _question_texts


def fixture(content):
    return {'mainPageInfo': [[{
        'queryInfo': {'vipInfo': {'vipVideo': {'question': 'A promotional string is not a question.'}}},
        'tidInfo': {'question': {'content': content, 'picList': []},
                    'answer': [{'content': 'SECRET_REFERENCE_ANSWER'}],
                    'analysis': {'content': 'SECRET_REFERENCE_ANALYSIS'}}}]]}


class QuestionProjectionTests(unittest.TestCase):
    def test_long_material_and_short_options_are_preserved_without_solutions(self):
        passage = 'A self-authored long passage about a reader visiting a library. ' * 45
        result = question_candidates(fixture('<p>'+passage+'</p><p>12. Where did the reader go?</p>'
            '<p>A. Home B. School C. Library D. Park</p>'))
        self.assertEqual(len(result), 1)
        self.assertGreater(len(result[0]['text']), 1600)
        self.assertEqual(result[0]['passage'], passage.strip())
        self.assertEqual(result[0]['questions'][0]['number'], '12')
        self.assertEqual(result[0]['questions'][0]['options']['C'], 'Library')
        self.assertTrue(result[0]['text_structure_complete'])
        self.assertNotIn('SECRET_REFERENCE', str(result))
        self.assertNotIn('promotional', str(result))
        validate_candidates(result)
        self.assertEqual(_question_texts(fixture('<p>'+passage+'</p>'))[0], passage[:1600])

    def test_cloze_blanks_and_reference_letter_order_are_not_rewritten(self):
        result = question_candidates(fixture('<p>The reader ____ the book and ____ home.</p>'
            '<table><tr><td>1.</td><td>A. took</td><td>B. read</td><td>C. saw</td><td>D. lost</td></tr>'
            '<tr><td>2.</td><td>A. school</td><td>B. went</td><td>C. stayed</td><td>D. slept</td></tr></table>'))
        self.assertTrue(result[0]['text_structure_complete'])
        self.assertEqual([q['number'] for q in result[0]['questions']], ['1', '2'])
        self.assertEqual(result[0]['questions'][0]['options']['A'], 'took')
        self.assertEqual(result[0]['blank_count'], 2)
        validate_candidates(result)

    def test_missing_options_images_and_changed_fields_remain_unverified(self):
        data = fixture('<p>Some material.</p><p>3. Why?</p><p>A. One B. Two C. Three</p>')
        self.assertFalse(question_candidates(data)[0]['text_structure_complete'])
        data = fixture('<p>A ____.</p><p>1. A. One B. Two C. Three D. Four</p><img src="https://example.invalid/diagram">')
        result = question_candidates(data)
        self.assertFalse(result[0]['text_structure_complete'])
        validate_candidates(result)
        changed = deepcopy(result)
        changed[0]['questions'][0]['options']['A'] = 'A different option'
        with self.assertRaisesRegex(ValueError, 'STRUCTURE_CHANGED'):
            validate_candidates(changed)

    def test_duplicate_pages_and_vip_advertisements_do_not_fill_candidate_slots(self):
        data = fixture('<p>A reader ____.</p><p>1. A. read B. wrote C. heard D. slept</p>')
        data['mainPageInfo'] *= 5
        self.assertEqual(len(question_candidates(data)), 1)
        data['mainPageInfo'][0][0]['tidInfo']['question']['content'] = ''
        self.assertEqual(_question_texts(data), [])

    def test_css_blanks_and_unnumbered_options_do_not_invent_printed_numbers(self):
        content = ('<p>A reader <span class="tkspec-embed-text tkspec-fill-blank-underline">'
            '<span contenteditable="false">&nbsp;&nbsp;</span></span> a book.</p>'
            '<br/><span>A.read</span><br/><span>B.wrote</span><br/><span>C.saw</span><br/><span>D.slept</span>')
        result = question_candidates(fixture(content))
        self.assertEqual(result[0]['blank_count'], 1)
        self.assertEqual(result[0]['questions'][0]['number'], None)
        self.assertEqual(result[0]['questions'][0]['source_ordinal'], 1)
        self.assertIn('printed_question_numbers', result[0]['missing_fields'])
        self.assertFalse(result[0]['text_structure_complete'])
        validate_candidates(result)


if __name__ == '__main__':
    unittest.main()
