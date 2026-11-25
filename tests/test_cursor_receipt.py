"""Anonymized #168 screen fragment. The first OCR dropped 一 from the addressed receipt."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from helpdesk.autopilot import vision
from helpdesk.autopilot.cursor import CursorState, Locator, observations_from_messages
from helpdesk.autopilot.reader import ReaderMixin
from tools.cursor_replay import replay


CAPTURED = '2026-11-25T19:29:08+09:00'
STUDENT = '一片白云'
QUESTION = '老师，这一空能用 while，为什么不能用 unlike 来表示对比？'


def bubble(side, text, sender=''):
    return vision.Message(side, sender, 'text', text=text, fingerprint=vision.text_key(text))


class ReceiptCursorTests(unittest.TestCase):
    def scene(self, *, ack='收到', minute='19:06', question=QUESTION, recipient=STUDENT):
        previous = [bubble('left', QUESTION, STUDENT), bubble('center', '19:06'),
                    bubble('right', '@- -片白云' + ack)]
        tail = [dict(side=m.side, kind=m.kind, sender=m.sender, fingerprint=m.fingerprint, text=m.text,
                     seen_at='2026-11-25T19:08:38+09:00') for m in reversed(previous)]
        view = [bubble('left', question, STUDENT)] if question else []
        view += [bubble('center', minute), bubble('right', recipient + ack + ' @-'),
                 bubble('center', '19:19'), bubble('right', '同学，第59空没给提示词。')]
        return tail, view

    def test_168_corrected_recipient_leaves_following_message_unread(self):
        reader = ReaderMixin()
        reader.settings = SimpleNamespace(ack_text='收到')
        tail, view = self.scene()
        self.assertEqual(reader._anchor(view, tail, CAPTURED), 2)
        observations = observations_from_messages(view, CAPTURED)
        candidates = Locator().match_sequence(observations, CursorState.from_legacy({}, tail))
        self.assertEqual([candidate.boundary for candidate in candidates], [2])

    def test_168_receipt_cannot_bridge_a_different_minute_question_or_student(self):
        reader = ReaderMixin()
        reader.settings = SimpleNamespace(ack_text='收到')
        for change in (dict(minute='19:07'), dict(question=''), dict(question='老师，这里的时态应该怎么判断？'),
                       dict(recipient='小片白云')):
            with self.subTest(change=change):
                tail, view = self.scene(**change)
                self.assertIsNone(reader._anchor(view, tail, CAPTURED))
                observations = observations_from_messages(view, CAPTURED)
                self.assertEqual(Locator().match_sequence(observations, CursorState.from_legacy({}, tail)), [])

    def test_replay_uses_recorded_receipt_and_falls_back_for_older_cases(self):
        tail, view = self.scene(ack='看到了')
        case = dict(at=CAPTURED, tail=tail, view=[o.to_dict() for o in observations_from_messages(view, CAPTURED)],
                    decision=dict(bottom=dict(confirmed=True), ack_text='看到了'),
                    expected=dict(first_unread_index=4, first_unread_fingerprint=view[4].fingerprint))
        with patch('tools.cursor_replay.CaseRecorder.load', return_value=case):
            self.assertEqual(replay(None)[3], 'correct')
            del case['decision']['ack_text']
            self.assertEqual(replay(None, fallback_ack='看到了')[3], 'correct')
