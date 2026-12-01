import unittest
from unittest.mock import patch

from helpdesk.autopilot.photo_requests import respect_numbered_questions


class NumberedQuestions(unittest.TestCase):
    def test_inventoried_neighbor_does_not_replace_the_requested_number(self):
        first = dict(type='阅读理解', targets='24,26,27', images=[7], focus='学生把24说成22')
        second = dict(type='阅读理解', targets='34', images=[8, 9], focus='34为什么不选C')
        page = dict(image_number=7, question_id=234)
        q = dict(parts=[dict(kind='text', text='22题为什么不选B，26为什么不选D，27为什么不选B，34的为什么不选C')],
                 image_catalog=[page])
        with patch('helpdesk.autopilot.checked_papers.inventoried_reading_numbers', return_value={24,25,26,27}):
            result = respect_numbered_questions(q, [first, second])
            self.assertEqual(result[0]['targets'], '22,26,27')
            self.assertEqual(result[0]['unlocated_requests'], [22])
            self.assertNotIn('24', result[0]['focus'])
            self.assertEqual(result[1], second)
            self.assertEqual(respect_numbered_questions(q, result), result)
            q['image_catalog'].append(dict(image_number=10, question_id=234, text='22. What is the main reason?'))
            result = respect_numbered_questions(q,[first,second])
            self.assertEqual(result[0]['images'], [7,10])
            self.assertNotIn('unlocated_requests', result[0])

