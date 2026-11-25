import unittest

import numpy as np

from helpdesk.autopilot.vision import _quote

FILL = (237, 237, 237)
TOP = 500


def bubble():
    region = np.full((120, 400, 3), FILL, dtype=np.int16)
    region[6:48, 10] = 212          # the pale grey bar beside a quoted block
    return region


def row(y, text):
    return ((30, TOP + y, 380, TOP + y + 16), text, 0.95)


class QuoteBlock(unittest.TestCase):
    def test_quote_opens_with_the_quoted_sender(self):
        inside = [row(8, '龙坚英语答疑助教晨晨老师：'), row(28, '@[学生E]同学，先看第57题。'), row(70, '老师，这个57题正确答案就是or')]
        quote = _quote(bubble(), FILL, inside, TOP)
        self.assertEqual(quote['sender'], '龙坚英语答疑助教晨晨老师')
        self.assertEqual(quote['text'], '@[学生E]同学，先看第57题。')
        self.assertEqual(quote['reply'], '老师，这个57题正确答案就是or')

    def test_text_without_a_sender_line_is_the_students_own_message(self):
        # 11-26 #186: the first line of a long student message was taken for a quote.
        inside = [row(20, '@[已脱敏助教账号]第一篇的这个23题，这道题在题目当'),
                  row(70, '中说了呀，for his two entires，那可是在这个地方他只给了一个人')]
        self.assertIsNone(_quote(bubble(), FILL, inside, TOP))


if __name__ == '__main__':
    unittest.main()
