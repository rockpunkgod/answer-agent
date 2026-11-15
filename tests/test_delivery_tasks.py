"""Durable independent task scheduling with anonymous SQLite/mock delivery."""
from datetime import datetime, timedelta, timezone
import tempfile
from pathlib import Path
from contextlib import closing
from threading import Event, Thread
import unittest
from unittest.mock import patch

from helpdesk.__main__ import demo_question
from helpdesk.delivery import MockDesktop, NotSubmitted, RetryablePreflightFailure, SimulatedCrash
from helpdesk.delivery_tasks import AckTask, AnswerTask, AutomaticDelivery, RetryPolicy, task_for
from helpdesk.domain import Intent
from helpdesk.service import Helpdesk, Incoming
from helpdesk.storage import Store
from helpdesk.workflow import Workflow, DemoGenerationAdapter


class TransientDesktop(MockDesktop):
    def __init__(self, path, failures=1):
        super().__init__(path)
        self.failures = failures
        self.preflights = 0

    def preflight(self, message):
        self.preflights += 1
        if self.preflights <= self.failures:
            raise RetryablePreflightFailure('WINDOW_UNAVAILABLE')
        super().preflight(message)


class DeliveryTaskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Store(self.root / 'business.db')
        self.app = Helpdesk(self.db)
        self.binding = self.app.bind('anonymous-English', 'student-1', '匿名学生', verified=True)
        self.date = datetime(2026, 10, 2, 2, tzinfo=timezone.utc)
        self.desktop = MockDesktop(self.root / 'ui.db')
        self.flow = Workflow(self.db, desktop=self.desktop)
        self.flow.set_delivery_policy({'ACK': 'AUTO', 'ANSWER': 'AUTO', 'CORRECTION': 'AUTO'}, 'approved-auto')
        self.engine = self.make_engine()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def make_engine(self, desktop=None):
        return AutomaticDelivery(self.db, desktop or self.desktop, clock=lambda: self.date)

    def question(self, identity='message-1'):
        return self.app.ingest(Incoming(self.binding, '请讲这道题', Intent.NEW,
            platform_id=identity, verified_question=demo_question(), raw_material='Passage', verified_material='Passage'))

    def test_repaired_preflight_retry_keeps_history_and_never_retries_unknown(self):
        from helpdesk.delivery import PreflightFailure
        original=self.question()
        with patch.object(self.desktop,'preflight',side_effect=PreflightFailure('SEARCH_CONTROL_LAYOUT_CHANGED')):
            failed=self.engine.tick()
        self.assertEqual(failed['state'],'FAILED');outbox=failed['task_id']
        self.assertEqual(self.engine.retry_preflight(outbox,actor='fixture',evidence='Synthetic repaired control')['state'],'RETRY_SCHEDULED')
        self.assertEqual(self.db.one('SELECT state FROM outbox WHERE id=?',(outbox,))[0],'FAILED')
        self.assertEqual(self.db.one("SELECT count(*) FROM audit WHERE event='SEND_PREFLIGHT_FAILED'")[0],1)
        with self.assertRaises(ValueError):self.engine.retry_preflight(outbox,actor='fixture',evidence='Repeat')
        self.assertEqual(self.engine.tick()['state'],'SENT_UI_CONFIRMED')
        with self.assertRaises(ValueError):self.engine.retry_preflight(outbox,actor='fixture',evidence='Never resend')

    def test_preflight_retry_rejects_unknown_and_missing_repair_evidence(self):
        original=self.question();outbox=self.db.one("SELECT id FROM outbox WHERE purpose='ACK'")[0]
        for state in ('SEND_UNKNOWN','SENDING','SENT_UI_CONFIRMED','PENDING','FAILED'):
            self.db.execute('UPDATE outbox SET state=? WHERE id=?',(state,outbox))
            with self.assertRaises(ValueError):self.engine.retry_preflight(outbox,actor='fixture',evidence='No non-submission proof')
        with self.assertRaises(ValueError):self.engine.retry_preflight(outbox,actor='fixture',evidence='')

    def test_explicitly_repaired_pre_input_answer_wait_does_not_consume_an_input_attempt(self):
        original=self.question();self.engine.tick()
        outbox=self.flow.generate(original.turn_id)['outbox_id']
        row=self.db.one('SELECT * FROM outbox WHERE id=?',(outbox,))
        self.flow._event('TASK_SEND_STARTED',outbox=outbox,details={'part_number':1})
        self.flow._event('SEND_PREFLIGHT_FAILED',outbox=outbox,
            details={'reason':'GROUP_EDITOR_OCCUPIED','submission_attempted':False})
        self.assertEqual(self.engine._retry(row)[0],1)
        self.flow._event('TASK_SEND_PREFLIGHT_RETRY_AUTHORIZED',outbox=outbox,
            details={'previous_reason':'GROUP_EDITOR_OCCUPIED','submission_attempted':False})
        self.assertEqual(self.engine._retry(row)[0],0)
        self.flow._event('TASK_SEND_STARTED',outbox=outbox,details={'part_number':1})
        self.flow._event('SEND_STARTED',outbox=outbox)
        self.flow._event('SEND_PREFLIGHT_FAILED',outbox=outbox,
            details={'reason':'GROUP_EDITOR_OCCUPIED','submission_attempted':False})
        self.flow._event('TASK_SEND_PREFLIGHT_RETRY_AUTHORIZED',outbox=outbox,
            details={'previous_reason':'GROUP_EDITOR_OCCUPIED','submission_attempted':False})
        self.assertEqual(self.engine._retry(row)[0],1)

    def test_unknown_conversation_does_not_block_an_independent_authorized_group(self):
        first=self.question()
        unknown=self.db.one("SELECT id FROM outbox WHERE message_id=? AND purpose='ACK'",(first.message_id,))[0]
        uncertain=self.make_engine(MockDesktop(self.root/'uncertain.db',fault='unknown'))
        self.assertEqual(uncertain.tick()['state'],'SEND_UNKNOWN')
        # Same group remains blocked even for another student.
        same=self.app.bind('anonymous-English','student-2','匿名乙',verified=True)
        self.app.ingest(Incoming(same,'请问题目',platform_id='same-group'))
        self.assertEqual(self.engine.tick()['state'],'NEEDS_ATTENTION')
        other=self.app.bind('another-English','student-3','匿名丙',verified=True)
        message=self.app.ingest(Incoming(other,'请问题目',platform_id='other-group'))
        with patch.object(DemoGenerationAdapter,'generate',side_effect=AssertionError('ACK cannot call LLM')):
            sent=self.engine.tick()
        self.assertEqual(sent['state'],'SENT_UI_CONFIRMED')
        self.assertEqual(self.db.one('SELECT message_id FROM outbox WHERE id=?',(sent['task_id'],))[0],message.message_id)
        self.assertEqual(self.db.one('SELECT state FROM outbox WHERE id=?',(unknown,))[0],'SEND_UNKNOWN')

    def test_ack_is_independent_of_question_generation_and_answer_review(self):
        original = self.question()
        ack = self.db.one("SELECT * FROM outbox WHERE message_id=? AND purpose='ACK'", (original.message_id,))
        self.assertIsInstance(task_for(ack), AckTask)
        with patch.object(DemoGenerationAdapter,'generate',side_effect=AssertionError('ACK must not call a model')) as generate:
            first = self.engine.tick()
            generate.assert_not_called()
        self.assertEqual((first['kind'], first['state']), ('ACK', 'SENT_UI_CONFIRMED'))
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM runs')[0], 0)
        generated = self.flow.generate(original.turn_id)
        answer = self.db.one('SELECT * FROM outbox WHERE id=?', (generated['outbox_id'],))
        self.assertIsInstance(task_for(answer), AnswerTask)
        self.assertEqual(self.engine.tick()['state'], 'IDLE')
        self.flow.approve(answer['id'])
        self.assertEqual(self.engine.tick()['state'], 'SENT_UI_CONFIRMED')
        self.assertEqual(self.engine.tick()['state'], 'IDLE')
        self.assertEqual(len(self.desktop.receipts()), 2)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM performance_units')[0], 0)

    def test_older_original_question_ack_precedes_earlier_collected_question(self):
        first=self.question('collected-first')
        second=self.question('collected-second')
        with self.db.transaction():
            self.db.execute('UPDATE messages SET source_sent_at=? WHERE id=?',('2026-10-02T09:55:00+08:00',first.message_id))
            self.db.execute('UPDATE messages SET source_sent_at=? WHERE id=?',('2026-10-02T09:50:00+08:00',second.message_id))
        selected=self.engine._candidate()
        self.assertEqual(selected['message_id'],second.message_id)

    def test_safe_retry_deadline_and_budget_survive_restart(self):
        original = self.question()
        desktop = TransientDesktop(self.root / 'flaky.db', failures=2)
        engine = self.make_engine(desktop)
        first = engine.tick()
        self.assertEqual((first['state'], first['retry_scheduled'], first['attempt']), ('FAILED', True, 1))
        self.assertEqual(engine.tick()['state'], 'IDLE')
        self.db.close()
        self.db = Store(self.root / 'business.db')
        self.app = Helpdesk(self.db)
        engine = self.make_engine(desktop)
        self.assertEqual(engine.snapshot()['ack_tasks'][0]['attempts'], 1)
        self.date += timedelta(seconds=5)
        self.assertEqual(engine.tick()['attempt'], 2)
        self.date += timedelta(seconds=9)
        self.assertEqual(engine.tick()['state'], 'IDLE')
        self.date += timedelta(seconds=1)
        final = engine.tick()
        self.assertEqual((final['state'], final['attempt']), ('SENT_UI_CONFIRMED', 3))
        self.assertEqual(len(desktop.receipts()), 1)
        self.assertEqual(self.db.one("SELECT state FROM outbox WHERE message_id=? AND purpose='ACK'", (original.message_id,))[0], 'SENT_UI_CONFIRMED')

    def test_maximum_attempts_stop_and_leave_review_record(self):
        self.question()
        desktop = TransientDesktop(self.root / 'unavailable.db', failures=100)
        engine = self.make_engine(desktop)
        for seconds in (0, 5, 10):
            self.date += timedelta(seconds=seconds)
            result = engine.tick()
        self.assertFalse(result['retry_scheduled'])
        for _ in range(3):
            self.date += timedelta(minutes=5)
            self.assertEqual(engine.tick()['state'], 'IDLE')
        self.assertEqual(desktop.preflights, 3)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM human_tasks WHERE reason LIKE 'AUTOMATIC_SEND_RETRIES_EXHAUSTED:%'")[0], 1)

    def test_unknown_send_is_never_retried(self):
        self.question()
        desktop = MockDesktop(self.root / 'unknown.db', fault='unknown')
        engine = self.make_engine(desktop)
        self.assertEqual(engine.tick()['state'], 'SEND_UNKNOWN')
        for _ in range(5):
            self.date += timedelta(minutes=5)
            self.assertEqual(engine.tick()['state'], 'NEEDS_ATTENTION')
        self.assertEqual(len(desktop.receipts()), 1)

    def test_unrelated_unknown_remains_held_without_blocking_authorized_scope(self):
        old=self.question()
        desktop=MockDesktop(self.root/'scoped.db',fault='unknown')
        self.assertEqual(self.make_engine(desktop).tick()['state'],'SEND_UNKNOWN')
        old_ack=self.db.one("SELECT id FROM outbox WHERE message_id=? AND purpose='ACK'",(old.message_id,))[0]
        other=self.app.bind('another-authorized-English','student-2','匿名乙',verified=True)
        self.app.ingest(Incoming(other,'请讲这道题',Intent.NEW,platform_id='new-scope-question',
            verified_question=demo_question(),raw_material='Passage',verified_material='Passage'))
        desktop.fault=None
        desktop.accepts_task=lambda row:row['binding_id']==other
        self.assertEqual(self.make_engine(desktop).tick()['state'],'SENT_UI_CONFIRMED')
        self.assertEqual(self.db.one('SELECT state FROM outbox WHERE id=?',(old_ack,))[0],'SEND_UNKNOWN')
        self.assertEqual(len(desktop.receipts()),2)

    def test_same_room_legacy_unknown_outside_current_scope_is_retained_without_blocking(self):
        old=self.question();desktop=MockDesktop(self.root/'legacy-same-room.db',fault='unknown')
        self.assertEqual(self.make_engine(desktop).tick()['state'],'SEND_UNKNOWN')
        old_ack=self.db.one("SELECT id FROM outbox WHERE message_id=? AND purpose='ACK'",(old.message_id,))[0]
        current=self.app.bind('anonymous-English','fresh-student','新学生',verified=True)
        incoming=self.app.ingest(Incoming(current,'请讲这道题',Intent.NEW,platform_id='fresh-in-current-scope',
            verified_question=demo_question(),raw_material='Passage',verified_material='Passage'))
        desktop.fault=None;desktop.accepts_task=lambda row:row['binding_id']==current
        result=self.make_engine(desktop).tick()
        self.assertEqual(result['state'],'SENT_UI_CONFIRMED')
        self.assertEqual(self.db.one('SELECT message_id FROM outbox WHERE id=?',(result['task_id'],))[0],incoming.message_id)
        self.assertEqual(self.db.one('SELECT state FROM outbox WHERE id=?',(old_ack,))[0],'SEND_UNKNOWN')
        self.assertEqual(len(desktop.receipts()),2)

    def test_restart_after_actual_side_effect_marks_unknown_without_resending(self):
        self.question()
        desktop = MockDesktop(self.root / 'crashed.db', fault='after_send')
        with self.assertRaises(SimulatedCrash):
            self.make_engine(desktop).tick()
        self.assertEqual(self.db.one("SELECT state FROM outbox WHERE purpose='ACK'")[0], 'SENDING')
        desktop.fault = None
        self.assertEqual(self.make_engine(desktop).tick()['state'], 'NEEDS_ATTENTION')
        self.assertEqual(self.db.one("SELECT state FROM outbox WHERE purpose='ACK'")[0], 'SEND_UNKNOWN')
        self.assertEqual(len(desktop.receipts()), 1)

    def test_draft_failure_is_not_safe_retry_permission(self):
        self.question()

        class DraftDesktop(MockDesktop):
            def send(self, message):
                raise NotSubmitted('DRAFT_VERIFICATION_FAILED')

        engine = self.make_engine(DraftDesktop(self.root / 'draft.db'))
        result = engine.tick()
        self.assertEqual((result['state'], result['retry_scheduled']), ('FAILED', False))
        self.date += timedelta(minutes=5)
        self.assertEqual(engine.tick()['state'], 'IDLE')

    def test_manual_disabled_and_stop_policies_are_preserved(self):
        self.question()
        self.flow.set_delivery_policy({'ACK': 'MANUAL', 'ANSWER': 'AUTO'}, 'manual-ack')
        self.assertEqual(self.engine.tick()['state'], 'IDLE')
        self.flow.set_delivery_policy({'ACK': 'DISABLED'}, 'disabled')
        self.assertEqual(self.engine.tick()['state'], 'IDLE')
        self.flow.set_delivery_policy({'ACK': 'AUTO'}, 'automatic')
        self.flow.set_stop(True)
        self.assertEqual(self.engine.tick()['state'], 'STOPPED')
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM audit WHERE event='TASK_SEND_STARTED'")[0], 0)
        self.flow.set_stop(False)
        self.assertEqual(self.engine.tick()['state'], 'SENT_UI_CONFIRMED')

    def test_waiting_answer_retry_does_not_delay_new_ack(self):
        original = self.question()
        self.engine.tick()
        answer = self.flow.generate(original.turn_id)['outbox_id']
        self.flow.approve(answer)
        desktop = TransientDesktop(self.root / 'answer-retry.db')
        engine = self.make_engine(desktop)
        self.assertTrue(engine.tick()['retry_scheduled'])
        next_question = self.question('message-2')
        self.date += timedelta(seconds=5)
        result = engine.tick()
        self.assertEqual(result['kind'], 'ACK')
        ack = self.db.one("SELECT id FROM outbox WHERE message_id=? AND purpose='ACK'", (next_question.message_id,))[0]
        self.assertEqual(result['task_id'], ack)

    def test_invalid_retry_policy_is_rejected(self):
        for values in ({'max_attempts': True}, {'max_attempts': 0}, {'max_attempts': 6},
                       {'initial_retry_seconds': 0}, {'max_retry_seconds': 10000}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                RetryPolicy(**values)

    def test_waiting_generation_does_not_hold_ack_sender_or_message_database(self):
        original = self.question()
        self.engine.tick()
        entered, release = Event(), Event()
        errors = []

        class WaitingGenerator(DemoGenerationAdapter):
            def generate(self, snapshot):
                entered.set()
                if not release.wait(5):
                    raise RuntimeError('Synthetic bounded generator wait expired')
                return super().generate(snapshot)

        def generate():
            try:
                with closing(Store(self.db.path)) as store:
                    Workflow(store, generation_adapter=WaitingGenerator()).generate(original.turn_id)
            except BaseException as exc:
                errors.append(exc)
        worker = Thread(target=generate)
        worker.start()
        try:
            self.assertTrue(entered.wait(3))
            incoming = self.question('question-during-generation')
            result = self.engine.tick()
            self.assertEqual((result['kind'], result['state']), ('ACK', 'SENT_UI_CONFIRMED'))
            self.assertEqual(self.db.one('SELECT message_id FROM outbox WHERE id=?', (result['task_id'],))[0], incoming.message_id)
            self.assertFalse(release.is_set())
        finally:
            release.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])

    def test_unexpected_preflight_timeout_stops_without_blind_retries(self):
        self.question()
        class UnknownTimeout(MockDesktop):
            def preflight(self, message):
                raise TimeoutError('Synthetic non-lock timeout')
        desktop = UnknownTimeout(self.root / 'timeout.db')
        result = self.make_engine(desktop).tick()
        self.assertEqual(result['state'], 'FAILED')
        self.assertFalse(result['retry_scheduled'])
        self.date += timedelta(hours=1)
        self.assertEqual(self.make_engine(desktop).tick()['state'], 'IDLE')
        self.assertEqual(len(desktop.receipts()), 0)

    def test_desktop_busy_budget_exhaustion_is_visible_as_failed(self):
        self.question()
        with patch.object(self.engine.flow, 'dispatch', side_effect=TimeoutError('Resource busy; bounded wait expired')):
            for seconds in (0, 5, 10):
                self.date += timedelta(seconds=seconds)
                result = self.engine.tick()
        self.assertEqual(result['state'], 'FAILED')
        self.assertFalse(result['retry_scheduled'])
        self.assertEqual(self.db.one("SELECT last_error FROM outbox WHERE purpose='ACK'")[0], 'AUTOMATIC_SEND_RETRIES_EXHAUSTED')
        self.assertEqual(len(self.desktop.receipts()), 0)

    def test_proven_resource_wait_keeps_its_audit_without_spending_a_send_attempt(self):
        self.question()
        with patch.object(self.engine.flow,'dispatch',side_effect=TimeoutError('Resource busy; bounded wait expired')):
            waited=self.engine.tick()
        row=self.db.one('SELECT * FROM outbox WHERE id=?',(waited['task_id'],))
        self.assertEqual(self.engine._retry(row)[0],0)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM audit WHERE event='TASK_SEND_STARTED'")[0],1)
        self.date+=timedelta(seconds=5)
        sent=self.engine.tick()
        self.assertEqual(sent['state'],'SENT_UI_CONFIRMED')
        self.assertEqual(self.engine._retry(row)[0],1)

    def test_busy_metadata_cannot_discount_an_entered_dispatch(self):
        self.question();row=self.db.one("SELECT * FROM outbox WHERE purpose='ACK'")
        self.engine._event(row,'TASK_SEND_STARTED',{'attempt':1,'part_number':1})
        self.engine._event(row,'SEND_STARTED',{})
        self.engine._event(row,'TASK_SEND_RETRY_SCHEDULED',{'reason':'DESKTOP_BUSY','submission_attempted':False,'part_number':1})
        self.assertEqual(self.engine._retry(row)[0],1)

    def test_resource_wait_before_last_real_attempt_can_still_be_scheduled(self):
        self.question();row=self.db.one("SELECT * FROM outbox WHERE purpose='ACK'")
        for attempt in (1,2):
            self.engine._event(row,'TASK_SEND_STARTED',{'attempt':attempt,'part_number':1})
            self.engine._event(row,'SEND_STARTED',{})
        self.engine._event(row,'TASK_SEND_STARTED',{'attempt':3,'part_number':1})
        result=self.engine._finish_attempt(row,3,'PENDING',retryable=True,reason='DESKTOP_BUSY')
        self.assertTrue(result['retry_scheduled'])
        self.assertEqual(self.engine._retry(row)[0],2)


if __name__ == '__main__':
    unittest.main()
