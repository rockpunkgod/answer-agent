"""Timestamp boundaries for read-only uncertain-ACK recovery; no client sends."""
import unittest
from pathlib import Path
import tempfile
from unittest.mock import Mock
from helpdesk.storage import Store
from helpdesk.workflow import Workflow
from helpdesk.wecom_history_receipt import HistoryAckReceipt
from helpdesk.wecom_history_receipt import timestamp_in_attempt


class HistoryTimestampTests(unittest.TestCase):
    def test_native_second_intersects_real_submission_interval(self):
        self.assertEqual(timestamp_in_attempt('11/14 14:16:00',
            '2026-11-14T05:15:59.900+00:00', '2026-11-14T05:16:00.400+00:00', 'Asia/Tokyo'),
            '2026-11-14T14:16:00+09:00')

    def test_second_precision_is_not_claimed_as_millisecond_precision(self):
        self.assertEqual(timestamp_in_attempt('11/14 14:16:00',
            '2026-11-14T05:16:00.200+00:00', '2026-11-14T05:16:00.400+00:00', 'Asia/Tokyo'),
            '2026-11-14T14:16:00+09:00')

    def test_old_same_text_cannot_confirm_a_new_attempt(self):
        with self.assertRaisesRegex(ValueError, 'HISTORY_TIME_OUTSIDE'):
            timestamp_in_attempt('11/13 14:16:00', '2026-11-14T05:15:59+00:00',
                                 '2026-11-14T05:16:01+00:00', 'Asia/Tokyo')

    def test_long_unknown_window_cannot_choose_any_same_day_message(self):
        with self.assertRaisesRegex(ValueError, 'BOUNDED_SUBMISSION'):
            timestamp_in_attempt('11/14 14:16:00', '2026-11-14T05:00:00+00:00',
                                 '2026-11-14T06:00:00+00:00', 'Asia/Tokyo')

    def test_missing_seconds_and_missing_timezone_do_not_pass(self):
        for label, start in [('11/14 14:16', '2026-11-14T05:15:59+00:00'),
                             ('11/14 14:16:00', '2026-11-14T05:15:59')]:
            with self.subTest(label=label, start=start), self.assertRaises(ValueError):
                timestamp_in_attempt(label, start, '2026-11-14T05:16:01+00:00', 'Asia/Tokyo')


class HistoryAuthorityTests(unittest.TestCase):
    def test_observer_is_not_a_real_sender(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(str(Path(directory)/'fixture.db'))
            try:
                observer = HistoryAckReceipt(directory, store, {})
                self.assertFalse(hasattr(observer, 'send'))
                with self.assertRaisesRegex(ValueError, 'cannot enable a real desktop sender'):
                    Workflow(store, desktop=observer)
            finally:
                store.close()

    def test_unknown_inspection_rejects_a_callable_that_just_claims_success(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(str(Path(directory)/'fixture.db'))
            try:
                with self.assertRaisesRegex(ValueError, 'TRUSTED_READ_ONLY_ACK_OBSERVER'):
                    Workflow(store).inspect_history_ack('fixture', Mock())
            finally:
                store.close()

    def test_original_pending_message_cannot_be_marked_sent_by_history(self):
        store = Mock()
        store.one.return_value = dict(state='PENDING', purpose='ACK', simulated=0, body='收到')
        observer = HistoryAckReceipt('.', store, dict(unknown_outbox_id='fixture',target_name='测试'))
        with self.assertRaisesRegex(ValueError, 'ORIGINAL_UNCERTAIN_ACK_ONLY'):
            observer.reconcile(Mock(outbox_id='fixture'))
        store.execute.assert_not_called()


if __name__ == '__main__':
    unittest.main()
