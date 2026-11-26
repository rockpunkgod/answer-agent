import unittest

from helpdesk.autopilot.writing_units import continuation_versions


class ContinuationVersionTests(unittest.TestCase):
    def test_two_developed_paragraphs_and_a_prompt_page_excerpt(self):
        first = 'The children finally left the house together that morning.'
        second = 'By evening the letter had reached the other side.'
        short = {'kind': '读后续写', 'status': 'pending', 'prompt': [[1, 'top']],
                 'draft': [[1, 'bottom']], 'last': 'along the road'}
        full = dict(short, draft=[[2, 'whole']])
        pics = [dict(image_number=1, text=first + '\nThey hurried along the road\n' + second),
                dict(image_number=2, text=first + ' They ran through the streets to meet their friend.\n'
                     + second + ' She took her time to read it to everyone.')]
        for units in ([short, full], [full, short]):
            merged = continuation_versions(units, pics, '麻烦老师详细批改')
            self.assertEqual(len(merged), 1)
            self.assertEqual(merged[0]['draft'], [[2, 'whole']])
            self.assertEqual(merged[0]['prompt_excerpt'], short['draft'])
            self.assertEqual(merged[0]['paragraph_evidence']['second'], second)
        self.assertEqual(continuation_versions([short, full], pics, '两篇分别改'), [short, full])
        pics[1]['text'] = pics[1]['text'].partition(second)[0] + second
        self.assertEqual(continuation_versions([short, full], pics, '帮我批改'), [short, full])
