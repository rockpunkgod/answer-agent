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


class QuoteCaptures(unittest.TestCase):
    # 11-26 #186: stored with a (misread) quote, then read as one bubble.
    STORED = ('中说了呀forhistwoentires那可是在这个地方他只给了一个人的和三个人的同时在18秒的这个是免费的'
              '那么可是一个人是5个我认为两个就是10个我不理解为什么选a我可能也不太懂吧|龙坚英语答疑助教晨晨老师第一篇的这个23')
    SCREEN = ('龙坚英语答疑助教晨晨老师第一篇的这个23题这道题在题目当中说了呀forhistwoentires那可是在这个地方他只给了一个人'
              '的和三个人的同时在18秒的这个是免费的那么可是一个人是5个我认为两个就是10个我不理解为什么选a我可能也不太懂吧')

    def test_bubble_read_with_and_without_its_quote_bar_is_one_message(self):
        from helpdesk.autopilot.cursor import quote_variant
        self.assertTrue(quote_variant(self.STORED, self.SCREEN))
        self.assertTrue(quote_variant(self.SCREEN, self.STORED))
        # A real quote of our explanation (#182), the bar missed on a later capture.
        stored = '老师这个57题正确答案就是or|[学生E]同学先看第57题空在agas'
        screen = '龙坚英语答疑助教晨晨老师[学生E]同学先看第57题空在agas和asolid之间往前是a老师这个57题正确答案就是or'
        self.assertTrue(quote_variant(stored, screen))

    def test_other_messages_do_not_match(self):
        from helpdesk.autopilot.cursor import quote_variant
        stored = '老师这个57题正确答案就是or|[学生E]同学先看第57题空在agas'
        # Same reply to a different quote, or the same quote with a different reply.
        self.assertFalse(quote_variant(stored, '龙坚英语答疑助教晨晨老师[学生E]同学先看第18题空在along老师这个57题正确答案就是or'))
        self.assertFalse(quote_variant(stored, '龙坚英语答疑助教晨晨老师[学生E]同学先看第57题空在agas和asolid之间老师那58题呢'))
        # Both captures saw the bar, or neither did: the ordinary comparison decides.
        self.assertFalse(quote_variant(stored, stored))
        self.assertFalse(quote_variant(self.SCREEN, self.SCREEN))

    def test_reader_compares_both_captures_as_the_same_row(self):
        from types import SimpleNamespace
        from helpdesk.autopilot.cursor import Observation, same
        from helpdesk.autopilot.reader import ReaderMixin
        message = SimpleNamespace(kind='text', side='left', sender='Echo', sender_cut=False, fingerprint=self.SCREEN)
        row = dict(kind='text', side='left', sender='Echo', fingerprint=self.STORED)
        self.assertTrue(ReaderMixin._same(None, message, row))
        self.assertTrue(same(Observation('left', 'text', 'Echo', self.SCREEN), Observation('left', 'text', 'Echo', self.STORED)))


if __name__ == '__main__':
    unittest.main()
