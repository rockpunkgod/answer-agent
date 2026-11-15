"""Anonymous persistence and simulated UI protocol tests; no real messages."""
from datetime import timedelta
import json
import unittest
from unittest.mock import patch

from helpdesk.delivery import MockDesktop, RetryablePreflightFailure, SimulatedCrash
from helpdesk.delivery_batches import (split_text, read_plan, progress, validate_complete,
    PLAN_EVENT, PART_METHOD, COMPLETE_METHOD)
from helpdesk.domain import Intent
from helpdesk.performance import PerformanceLedger
from helpdesk.performance_reports import PerformanceReports
from helpdesk.service import Helpdesk, Incoming
from helpdesk.storage import Store, encode
from helpdesk.workflow import DemoGenerationAdapter, Workflow
from tests import test_delivery_tasks as task_fixtures
from tests import test_mcp_group_delivery as native_fixtures


class LongFixture(DemoGenerationAdapter):
    def generate(self, snapshot):
        result = super().generate(snapshot)
        result['text'] += '\n' + ('这是匿名流程测试原文🙂，不是教学答案。\r\n' * 230)
        return result


class BatchTests(unittest.TestCase):
    def test_two_minute_part_wait_survives_scheduler_restart_without_delaying_ack(self):
        from datetime import datetime
        from helpdesk.delivery_tasks import AutomaticDelivery
        engine=AutomaticDelivery(self.db,self.fx.desktop,clock=lambda:self.fx.date,part_interval_seconds=120)
        self.assertEqual(engine.tick()['state'],'PART_DELIVERED')
        receipt=progress(self.db,self.row())['verified'][1]
        self.fx.date=datetime.fromisoformat(receipt['confirmed_at'])
        count=len(self.fx.desktop.receipts())
        self.assertEqual(engine.tick()['state'],'IDLE')
        restarted=AutomaticDelivery(self.db,self.fx.desktop,clock=lambda:self.fx.date,part_interval_seconds=120)
        self.fx.date+=timedelta(seconds=119)
        self.assertEqual(restarted.tick()['state'],'IDLE');self.assertEqual(len(self.fx.desktop.receipts()),count)
        self.fx.question('second-question-during-part-wait')
        self.assertEqual(restarted.tick()['kind'],'ACK')
        self.fx.date+=timedelta(seconds=1)
        self.assertEqual(restarted.tick()['part_number'],2)

    def setUp(self):
        self.fx = task_fixtures.DeliveryTaskTests()
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        self.db = self.fx.db
        self.original = self.fx.question()
        self.assertEqual(self.fx.engine.tick()['kind'], 'ACK')
        self.flow = Workflow(self.db, desktop=self.fx.desktop, generation_adapter=LongFixture())
        self.generated = self.flow.generate(self.original.turn_id)
        self.oid = self.generated['outbox_id']
        self.flow.approve(self.oid)
        self.body = self.row()['body']

    def row(self):
        return self.db.one('SELECT * FROM outbox WHERE id=?', (self.oid,))

    def native_preparation_exception(self):
        from hashlib import sha256
        from pathlib import Path
        from PIL import Image
        from unittest.mock import Mock
        from helpdesk.native_group_delivery import NativeGroupDelivery
        from helpdesk.delivery_batches import ensure_plan,start_part,record_part,part_bound
        from tests.test_native_group_delivery import full_config
        config=full_config();binding=self.db.one('SELECT * FROM bindings WHERE id=?',(self.fx.binding,))
        group=config['groups'][0];group['group_key']=binding['group_key'];group['student_keys']=[binding['student_key']]
        group['window_recipe']['target_key']=group['group_key']
        native=NativeGroupDelivery(config,self.fx.root,self.db,lambda store,row:True)
        flow=Workflow(self.db,desktop=native)
        self.db.execute('UPDATE outbox SET simulated=0 WHERE id=?',(self.oid,))
        row=self.row()
        with self.db.transaction():
            ensure_plan(flow,row);start_part(flow,row)
            self.fx.engine._event(row,'TASK_SEND_STARTED',{'attempt':1,'part_number':1})
            record_part(flow,row,{'confirmed':False,'simulated':False,'reason':'SEND_EXCEPTION'},False)
        row=self.row();bound=part_bound(self.db,row,flow._bound(row),reconcile=True)
        image=self.fx.root/'data/private/anonymous.png';image.parent.mkdir(parents=True,exist_ok=True)
        Image.new('RGB',(20,20),'white').save(image)
        frame=dict(path=str(image),sha256=sha256(image.read_bytes()).hexdigest(),window={'anonymous':True},outgoing=['one','two'])
        after=dict(frame,editor_text=bound.body,editor_confidence=.999,editor_scroll_readback=[frame])
        record=dict(state='DRAFT_REVIEWED',submission_attempted=False,before=dict(frame,editor_text=''),
            draft_review=dict(prefix_characters=len(bound.body),remaining_characters=0,frame=after),
            **{k:getattr(bound,k) for k in ('outbox_id','binding_id','group_key','student_key','body_hash')})
        native._save(native._path(bound),record,exclusive=True)
        conversation=Mock();conversation.observe.return_value=after;conversation.read_editor_all.return_value=after
        native._conversation=Mock(return_value=conversation)
        return native,flow,bound,record

    def test_explicit_negative_readback_preserves_unknown_history_without_claiming_delivery(self):
        native,flow,bound,record=self.native_preparation_exception()
        with patch('helpdesk.native_group_delivery.DirectedWindow',side_effect=AssertionError('no typing or send')):
            result=flow.resolve_native_unsubmitted(self.oid,actor='synthetic unit test')
        self.assertEqual(result['state'],'FAILED');self.assertTrue(result['non_submission_verified'])
        self.assertFalse(result['send_performed']);self.assertFalse(result['automatic_retry_allowed'])
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM delivery_checks WHERE status='PART_SEND_UNKNOWN'")[0],1)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM performance_units')[0],0)
        self.assertIsNone(progress(self.db,self.row())['unknown'])
        self.assertEqual(self.fx.engine._retry(self.row())[0],0)
        # A later real attempt may replace the live journal; its frozen negative
        # evidence remains separate and does not turn into a delivery receipt.
        native._save(native._path(bound),dict(record,state='SUBMISSION_UNCONFIRMED',submission_attempted=True))
        self.assertIsNone(progress(self.db,self.row())['unknown'])

    def test_negative_readback_refuses_a_real_submission_intent(self):
        native,flow,bound,record=self.native_preparation_exception()
        native._save(native._path(bound),dict(record,state='SUBMISSION_UNCONFIRMED',submission_attempted=True))
        with self.assertRaisesRegex(ValueError,'NO_SUBMISSION_INTENT'):
            flow.resolve_native_unsubmitted(self.oid,actor='synthetic unit test')
        self.assertEqual(self.row()['state'],'SEND_UNKNOWN')
        self.assertEqual(progress(self.db,self.row())['unknown'],1)

    def test_a_negative_flag_cannot_clear_an_unknown_part(self):
        native,flow,bound,record=self.native_preparation_exception()
        prior=json.loads(self.db.one("SELECT evidence FROM delivery_checks WHERE status='PART_SEND_UNKNOWN'")[0])
        prior['receipt']={'non_submission_verified':True,'confirmed':False}
        from helpdesk.domain import new_id
        from helpdesk.storage import now
        self.db.execute('INSERT INTO delivery_checks VALUES(?,?,?,?,?)',
            (new_id(),self.oid,'PART_NOT_SUBMITTED_CONFIRMED',encode(prior),now()))
        with self.assertRaisesRegex(ValueError,'NON_SUBMISSION_PROOF_INVALID'):progress(self.db,self.row())

    def restart(self, desktop=None):
        path = self.db.path
        self.db.close()
        self.db = self.fx.db = Store(path)
        self.fx.app = Helpdesk(self.db)
        self.fx.engine = self.fx.make_engine(desktop)
        self.flow = self.fx.engine.flow

    def test_lossless_unicode_line_breaks_and_size(self):
        body = ('题目🙂 A. first\r\nB. second。\r\n' * 90) + '原文结束。'
        parts = split_text(body, 128)
        self.assertEqual(''.join(parts), body)
        self.assertEqual(parts, split_text(body, 128))
        self.assertTrue(all(len(p.encode('utf-16-le')) <= 256 for p in parts))
        self.assertTrue(all(p.strip() for p in parts))
        self.assertFalse(any(a.endswith('\r') and b.startswith('\n') for a, b in zip(parts, parts[1:])))

    def test_sentence_parts_keep_closing_quotes_and_preserve_every_character(self):
        first='“'+'甲'*100+'。”\r\n'
        second='乙'*110+'。\n'
        final='丙'*30+'。'
        self.assertEqual(split_text(first+second+final,128,hard_limit=6000),[first,second,final])

    def test_a_complete_long_sentence_can_exceed_preferred_size_but_never_the_hard_cap(self):
        body='这是一个完整的句子，'+'甲'*320+'。'
        self.assertEqual(split_text(body,128,hard_limit=6000),[body])
        with self.assertRaisesRegex(ValueError,'SENTENCE_EXCEEDS_TRANSPORT_LIMIT'):
            split_text(body,128,hard_limit=256)

    def test_english_abbreviations_options_decimals_and_ellipsis_do_not_split_a_sentence(self):
        body='Dr. Smith chose A. example, e.g. 3.14, in the U.S.A. ... '+('and a word '*20)+'at the end.'
        self.assertGreater(len(body),128)
        self.assertEqual(split_text(body,128,hard_limit=6000),[body])
        first='This is one complete sentence with '+('a word '*12)+'a period. '
        second='This is another complete sentence with '+('a word '*12)+'its own period.'
        self.assertEqual(split_text(first+second,128,hard_limit=6000),[first,second])

    def test_new_plan_preserves_native_hard_cap_and_sentence_boundaries(self):
        from helpdesk.delivery_batches import FORMATTER,ensure_plan
        self.fx.desktop.text_part_limit=128
        self.fx.desktop.text_part_hard_limit=6000
        plan=ensure_plan(self.flow,self.row())
        self.assertEqual(plan['formatter'],FORMATTER)
        self.assertEqual((plan['preferred_utf16_units'],plan['max_utf16_units']),(128,6000))
        chunks=[self.body[part['start']:part['end']] for part in plan['parts']]
        self.assertEqual(''.join(chunks),self.body)
        self.assertTrue(all(chunk.rstrip().endswith(('。','.','”','’','"',"'")) for chunk in chunks[:-1]))

    def test_first_mention_is_bound_and_hashed_without_changing_teaching_text(self):
        from helpdesk.delivery_batches import ensure_plan,part_bound,digest
        self.fx.desktop.mention_first_part=True
        self.fx.desktop.text_part_limit=128
        self.fx.desktop.text_part_hard_limit=6000
        plan=ensure_plan(self.flow,self.row())
        original=self.row()['body']
        first=part_bound(self.db,self.row(),self.flow._bound(self.row()))
        self.assertEqual(first.body,'@'+plan['first_mention']['display_name']+' '+original[:plan['parts'][0]['end']])
        self.assertEqual(first.body_hash,plan['parts'][0]['body_hash'])
        self.assertEqual(plan['parts'][1]['body_hash'],digest(original[plan['parts'][1]['start']:plan['parts'][1]['end']]))
        self.assertEqual(read_plan(self.db,self.row()),plan)
        self.assertEqual(self.row()['body'],original)

    def test_frozen_sentence_plan_does_not_gain_a_mention_on_resume(self):
        from helpdesk.delivery_batches import _plan,SENTENCE_FORMATTER,ensure_plan
        plan=_plan(self.row(),128,formatter=SENTENCE_FORMATTER,hard_limit=6000)
        self.flow._event(PLAN_EVENT,outbox=self.oid,run=self.row()['run_id'],details=plan)
        self.fx.desktop.mention_first_part=True
        self.assertEqual(read_plan(self.db,self.row()),plan)
        self.assertEqual(ensure_plan(self.flow,self.row()),plan)

    def test_legacy_frozen_offsets_are_read_without_replanning_or_modifying_the_audit(self):
        from helpdesk.delivery_batches import SCOPE,LEGACY_FORMATTER,digest,ensure_plan
        body='甲'*149+'。'+'乙'*149+'。'+'丙'*149+'。'
        self.db.execute('UPDATE outbox SET body=? WHERE id=?',(body,self.oid))
        self.db.execute('UPDATE answers SET text=? WHERE id=?',(body,self.row()['answer_id']))
        row=self.row();parts=[]
        for number,start in enumerate(range(0,len(body),128),1):
            end=min(start+128,len(body))
            parts.append(dict(number=number,start=start,end=end,body_hash=digest(body[start:end]),
                transport_id=self.oid+':part:'+str(number)))
        plan=dict(scope={key:row[key] for key in SCOPE},formatter=LEGACY_FORMATTER,
            max_utf16_units=128,body_hash=digest(body),parts=parts)
        self.flow._event(PLAN_EVENT,outbox=self.oid,run=row['run_id'],details=plan)
        self.assertEqual(read_plan(self.db,row),plan)
        self.assertEqual(ensure_plan(self.flow,row),plan)
        self.assertEqual(plan['parts'][0]['end'],128)
        self.assertFalse(body[:128].endswith('。'))
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM audit WHERE event=? AND outbox_id=?',(PLAN_EVENT,self.oid))[0],1)

    def test_one_batch_order_restart_ack_priority_and_only_final_completion(self):
        self.restart()
        self.assertEqual(self.fx.engine.tick()['state'], 'PART_DELIVERED')
        plan = read_plan(self.db, self.row())
        self.assertGreaterEqual(len(plan['parts']), 3)
        self.assertEqual(self.row()['state'], 'PENDING')
        self.assertIsNone(self.row()['sent_at'])
        self.assertNotEqual(self.db.one('SELECT status FROM questions WHERE id=?', (self.original.question_id,))[0], 'WAITING_FOLLOWUP')
        self.restart()
        self.fx.question('another-student-question')
        self.assertEqual(self.fx.engine.tick()['kind'], 'ACK')
        states = []
        for _ in range(len(plan['parts']) - 1):
            result = self.fx.engine.tick()
            states.append(result['state'])
            self.assertEqual(result['attempt'], 1)
        self.assertEqual(states[-1], 'SENT_UI_CONFIRMED')
        self.assertTrue(all(s == 'PART_DELIVERED' for s in states[:-1]))
        self.assertEqual(self.fx.engine.tick()['state'], 'IDLE')
        receipts = [x for x in self.fx.desktop.receipts() if x['outbox_id'].startswith(self.oid)]
        self.assertEqual(''.join(x['body'] for x in receipts), self.body)
        self.assertEqual(len(receipts), len(plan['parts']))
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM audit WHERE event=? AND outbox_id=?', (PLAN_EVENT, self.oid))[0], 1)
        self.assertEqual(self.flow.generate(self.original.turn_id)['outbox_id'], self.oid)
        proof = json.loads(self.db.one('SELECT evidence FROM delivery_checks WHERE outbox_id=? ORDER BY rowid DESC', (self.oid,))[0])
        validate_complete(self.db, self.row(), proof)
        self.assertEqual(proof['verification_method'], COMPLETE_METHOD)
        self.assertIsNone(proof['platform_message_id'])
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM performance_units')[0], 0)

    def test_second_part_unknown_survives_restart_and_readonly_reconciliation(self):
        self.fx.engine.tick()
        self.fx.desktop.fault = 'after_send'
        with self.assertRaises(SimulatedCrash):
            self.fx.engine.tick()
        self.assertEqual(self.row()['state'], 'SENDING')
        self.restart()
        self.assertEqual(self.fx.engine.tick()['state'], 'NEEDS_ATTENTION')
        self.assertEqual(progress(self.db, self.row())['unknown'], 2)
        before = len(self.fx.desktop.receipts())
        self.assertEqual(self.fx.engine.tick()['state'], 'NEEDS_ATTENTION')
        self.assertEqual(len(self.fx.desktop.receipts()), before)
        self.assertEqual(self.flow.inspect_unknown(self.oid), 'PART_DELIVERED')
        self.assertEqual(len(self.fx.desktop.receipts()), before)
        self.fx.desktop.fault = None
        self.assertEqual(self.fx.engine.tick()['part_number'], 3)
        self.assertEqual(len([r for r in self.fx.desktop.receipts() if r['outbox_id'].endswith(':part:1')]), 1)

    def test_retry_budget_is_per_part_and_safe_preflight_does_not_repeat_previous(self):
        self.fx.engine.tick()
        with patch.object(self.fx.desktop, 'preflight', side_effect=RetryablePreflightFailure('WINDOW_UNAVAILABLE')):
            failure = self.fx.engine.tick()
        self.assertEqual((failure['part_number'], failure['attempt'], failure['retry_scheduled']), (2, 1, True))
        self.assertEqual(self.fx.engine.tick()['state'], 'IDLE')
        self.restart()
        self.fx.date += timedelta(seconds=5)
        result = self.fx.engine.tick()
        self.assertEqual((result['part_number'], result['attempt']), (2, 2))
        self.assertEqual(len([r for r in self.fx.desktop.receipts() if r['outbox_id'].endswith(':part:1')]), 1)

    def test_followup_keeps_only_the_part_actually_delivered_and_stops_old_batch(self):
        self.fx.engine.tick()
        actual = self.fx.desktop.receipts()[-1]['body']
        follow = self.fx.app.ingest(Incoming(self.fx.binding, '为什么这样判断？', Intent.FOLLOWUP,
                                            quote_message_id=self.original.message_id))
        context = self.fx.app.context(follow.turn_id)
        self.assertEqual(context['previous_sent_answer'], actual)
        self.assertEqual(context['sent_history'][0]['delivery_method'], PART_METHOD)
        self.assertEqual(context['sent_history'][0]['part_number'], 1)
        self.assertNotEqual(context['previous_sent_answer'], self.body)
        self.assertEqual(self.row()['state'], 'STALE')
        self.assertEqual(self.flow.dispatch(self.oid), 'STALE')
        self.assertEqual(len(self.fx.desktop.receipts()), 2)

    def test_correction_during_part_side_effect_preserves_fact_and_stops_remaining(self):
        send = self.fx.desktop.send
        def correct_after_send(message):
            receipt = send(message)
            self.fx.app.correct_material(self.db.one('SELECT material_id FROM questions WHERE id=?', (self.original.question_id,))[0],
                self.original.message_id, 'Corrected original material', 'Corrected original material')
            return receipt
        with patch.object(self.fx.desktop, 'send', side_effect=correct_after_send):
            self.assertEqual(self.fx.engine.tick()['state'], 'STALE')
        self.assertEqual(len(progress(self.db, self.row())['verified']), 1)
        self.assertEqual(self.fx.engine.tick()['state'], 'IDLE')
        self.assertEqual(len(self.fx.desktop.receipts()), 2)

    def test_stop_tamper_and_out_of_order_receipts_fail_closed(self):
        self.fx.engine.tick()
        self.flow.set_stop(True)
        self.assertEqual(self.fx.engine.tick()['state'], 'STOPPED')
        self.flow.set_stop(False)
        proof_row = self.db.one("SELECT * FROM delivery_checks WHERE outbox_id=? AND status='PART_UI_CONFIRMED'", (self.oid,))
        proof = json.loads(proof_row['evidence'])
        proof['part_number'] = 2
        self.db.execute('UPDATE delivery_checks SET evidence=? WHERE id=?', (encode(proof), proof_row['id']))
        with self.assertRaisesRegex(ValueError, 'ORDER_OR_PLAN'):
            progress(self.db, self.row())
        self.assertEqual(self.flow.dispatch(self.oid), 'STALE')
        self.assertEqual(len(self.fx.desktop.receipts()), 2)

    def test_snapshot_reports_parts_without_claiming_answer_completed(self):
        self.fx.engine.tick()
        item = next(x for x in self.fx.engine.snapshot()['answer_tasks'] if x['task_id'] == self.oid)
        self.assertEqual(item['state'], 'PENDING')
        self.assertEqual(item['delivery_batch']['verified_parts'], 1)
        self.assertEqual(item['delivery_batch']['current_part'], 2)
        self.assertFalse(item['delivery_batch']['complete'])

    def test_receipt_for_another_part_is_unknown_even_with_same_body(self):
        send = self.fx.desktop.send
        def incorrect_receipt(message):
            result = send(message)
            result['outbox_id'] = 'different-answer-or-part'
            return result
        with patch.object(self.fx.desktop, 'send', side_effect=incorrect_receipt):
            self.assertEqual(self.fx.engine.tick()['state'], 'SEND_UNKNOWN')
        self.assertEqual(self.fx.engine.tick()['state'], 'NEEDS_ATTENTION')
        self.assertEqual(progress(self.db, self.row())['verified'], {})

    def test_frozen_plan_change_blocks_next_part_without_reformatting(self):
        self.fx.engine.tick()
        audit = self.db.one('SELECT id,details FROM audit WHERE event=? AND outbox_id=?', (PLAN_EVENT, self.oid))
        plan = json.loads(audit['details'])
        plan['parts'][1]['end'] -= 1
        self.db.execute('UPDATE audit SET details=? WHERE id=?', (encode(plan), audit['id']))
        self.assertEqual(self.flow.dispatch(self.oid), 'STALE')
        self.assertEqual(len(self.fx.desktop.receipts()), 2)

    def test_equal_receipt_times_keep_numeric_part_order_in_followup(self):
        with patch('helpdesk.delivery_batches.DEFAULT_LIMIT', 128), patch(
                'helpdesk.delivery.now', return_value='2026-10-03T09:00:00+00:00'):
            for _ in range(11):
                self.fx.engine.tick()
        follow = self.fx.app.ingest(Incoming(self.fx.binding, 'Synthetic followup', Intent.FOLLOWUP,
                                            quote_message_id=self.original.message_id))
        history = self.fx.app.context(follow.turn_id)['sent_history']
        self.assertEqual([item['part_number'] for item in history], list(range(1, 12)))

    def test_equal_times_merge_old_partial_and_new_complete_in_delivery_order(self):
        with patch('helpdesk.delivery.now', return_value='2026-10-03T09:00:00+00:00'):
            self.fx.engine.tick()
            # Receipts are sorted by time; the synthetic date can predate the ACK.
            part_id = read_plan(self.db, self.row())['parts'][0]['transport_id']
            receipts = [r for r in self.fx.desktop.receipts() if r['outbox_id'] == part_id]
            self.assertEqual(len(receipts), 1)
            old_part = receipts[0]['body']
            follow = self.fx.app.ingest(Incoming(self.fx.binding, 'Synthetic next question', Intent.FOLLOWUP,
                                                quote_message_id=self.original.message_id))
            flow = Workflow(self.db, desktop=self.fx.desktop)
            oid = flow.generate(follow.turn_id)['outbox_id']
            flow.approve(oid)
            result = self.fx.engine.tick()
            if result['kind'] == 'ACK':
                result = self.fx.engine.tick()
            self.assertEqual((result['task_id'], result['state']), (oid, 'SENT_UI_CONFIRMED'))
        last = self.fx.app.ingest(Incoming(self.fx.binding, 'Synthetic last question', Intent.FOLLOWUP,
                                          quote_message_id=self.original.message_id))
        context = self.fx.app.context(last.turn_id)
        self.assertEqual(context['sent_history'][0]['body'], old_part)
        self.assertEqual(context['sent_history'][-1]['outbox_id'], oid)
        self.assertEqual(context['previous_sent_answer'], self.db.one('SELECT body FROM outbox WHERE id=?', (oid,))[0])


class NativeBatchIntegrationTests(unittest.TestCase):
    """Production adapter with synthetic UIA/clipboard; all accounts are fixtures."""
    def setUp(self):
        self.fx = native_fixtures.SourceDeliveryIntegrationTests()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.db, self.oid = self.fx.db, self.fx.row['id']
        # Smaller deterministic transport limit exposes multiple parts using
        # the existing synthetic answer, without modifying any recorded answer.
        self.limit = patch('helpdesk.delivery_batches.DEFAULT_LIMIT', 256)
        self.limit.start()
        self.addCleanup(self.limit.stop)

    def test_verified_batch_projects_back_to_original_card_and_queue_only_after_completion(self):
        from helpdesk.manual_delivery import completion_for_turn
        from helpdesk.reviewed_question_queue import get
        task_id=self.fx.fx.fx.task['id'];turn_id=self.fx.row['turn_id']
        self.assertIsNone(completion_for_turn(self.db,turn_id))
        self.assertFalse(get(self.db,task_id)['student_delivered'])
        self.assertEqual(self.fx.engine.tick()['state'],'PART_DELIVERED')
        total=len(read_plan(self.db,self.fx.row)['parts'])
        self.assertIsNone(completion_for_turn(self.db,turn_id))
        self.assertFalse(get(self.db,task_id)['student_delivered'])
        for _ in range(total-1):self.fx.engine.tick()
        before={name:self.db.one('SELECT COUNT(*) FROM '+name)[0] for name in
                ('outbox','delivery_checks','audit','performance_events')}
        for _ in range(2):
            queue=get(self.db,task_id)
            self.assertTrue(queue['student_delivered'])
            self.assertEqual(queue['phase'],'DONE')
            self.assertEqual(queue['delivery_status'],'VERIFIED_COMPLETE')
            self.assertEqual(queue['actual_delivery']['outbox_id'],self.oid)
            card=self.fx.fx.fx.tasks.get_task(task_id)
            self.assertEqual(card['actual_delivery']['outbox_id'],self.oid)
            self.assertFalse(card['actual_delivery']['stale'])
        self.assertEqual(before,{name:self.db.one('SELECT COUNT(*) FROM '+name)[0] for name in before})
        self.assertIsNone(completion_for_turn(self.db,turn_id,outbox_id='different-task'))

    def test_unknown_or_missing_part_evidence_never_projects_completion(self):
        from helpdesk.manual_delivery import completion_for_turn
        from helpdesk.reviewed_question_queue import get
        self.fx.native.hide_new=True
        self.assertEqual(self.fx.engine.tick()['state'],'SEND_UNKNOWN')
        self.assertIsNone(completion_for_turn(self.db,self.fx.row['turn_id']))
        self.assertFalse(get(self.db,self.fx.fx.fx.task['id'])['student_delivered'])
        self.assertNotEqual(get(self.db,self.fx.fx.fx.task['id'])['phase'],'DONE')
        # Even a corrupted flag cannot replace the required per-part evidence.
        self.db.execute("UPDATE outbox SET state='SENT_UI_CONFIRMED' WHERE id=?",(self.oid,))
        self.assertIsNone(completion_for_turn(self.db,self.fx.row['turn_id']))

    def test_post_delivery_context_correction_preserves_fact_but_marks_it_stale(self):
        from helpdesk.manual_delivery import completion_for_turn
        from helpdesk.reviewed_question_queue import get
        self.fx.engine.tick()
        total=len(read_plan(self.db,self.fx.row)['parts'])
        for _ in range(total-1):self.fx.engine.tick()
        task_id=self.fx.fx.fx.task['id']
        question=self.db.one('SELECT * FROM questions WHERE id=?',(self.fx.fx.fx.outcome.question_id,))
        Helpdesk(self.db).correct_material(question['material_id'],self.fx.row['message_id'],
            'Anonymous corrected passage','Anonymous corrected passage')
        actual=completion_for_turn(self.db,self.fx.row['turn_id'])
        self.assertTrue(actual['stale'])
        self.assertEqual(actual['outbox_id'],self.oid)
        queue=get(self.db,task_id)
        self.assertTrue(queue['student_delivered'])
        self.assertEqual(queue['delivery_status'],'DELIVERED_STALE')
        self.assertEqual(queue['phase'],'NEEDS_ATTENTION')

    def test_completed_delivery_survives_restart_and_repeated_advance_without_callbacks(self):
        from unittest.mock import Mock
        from helpdesk.reviewed_question_queue import get,advance
        from helpdesk.automatic_answer_runtime import AutomaticAnswerRuntime
        self.fx.engine.tick()
        total=len(read_plan(self.db,self.fx.row)['parts'])
        for _ in range(total-1):self.fx.engine.tick()
        task_id=self.fx.fx.fx.task['id']
        before={name:self.db.one('SELECT COUNT(*) FROM '+name)[0] for name in
                ('outbox','delivery_checks','audit','performance_events','reviewed_question_attempts')}
        forbidden=Mock(side_effect=AssertionError('Completed task must not execute again'))
        # Reopen the same persisted database; no reset or recreated task.
        restarted=Store(self.db.path)
        try:
            self.assertEqual(get(restarted,task_id)['phase'],'DONE')
            for _ in range(2):
                result=advance(restarted,task_id,executor='LUNA',session_creator=forbidden,
                               preparer=forbidden,generator=forbidden,matcher=forbidden)
                self.assertEqual(result['phase'],'DONE')
            runtime=AutomaticAnswerRuntime(self.db.path)
            runtime.require_running=forbidden
            self.assertEqual(runtime._execute_ready(restarted,{'task_id':task_id})['phase'],'DONE')
            forbidden.assert_not_called()
            self.assertEqual(before,{name:restarted.one('SELECT COUNT(*) FROM '+name)[0] for name in before})
        finally:restarted.close()
        import subprocess
        import sys
        child_script='''import json,sys
from helpdesk.storage import Store
from helpdesk.reviewed_question_queue import get,advance
def forbidden(**kwargs):raise AssertionError('Completed delivery replayed')
store=Store(sys.argv[1])
try:
    before=get(store,sys.argv[2])
    after=advance(store,sys.argv[2],executor='LUNA',session_creator=forbidden,
                  preparer=forbidden,generator=forbidden,matcher=forbidden)
    print(json.dumps({'before':before['phase'],'after':after['phase'],
                      'delivered':after['student_delivered']}))
finally:store.close()
'''
        child=subprocess.run([sys.executable,'-X','utf8','-B','-c',child_script,str(self.db.path),task_id],
                             capture_output=True,text=True,encoding='utf-8',timeout=20)
        self.assertEqual(child.returncode,0,child.stderr)
        self.assertEqual(json.loads(child.stdout),{'before':'DONE','after':'DONE','delivered':True})
        self.assertEqual(before,{name:self.db.one('SELECT COUNT(*) FROM '+name)[0] for name in before})

    def test_lost_part_receipt_removes_completion_projection_without_replaying_send(self):
        from helpdesk.manual_delivery import completion_for_turn
        self.fx.engine.tick()
        total=len(read_plan(self.db,self.fx.row)['parts'])
        for _ in range(total-1):self.fx.engine.tick()
        self.assertIsNotNone(completion_for_turn(self.db,self.fx.row['turn_id']))
        submitted=self.fx.native.submissions
        self.db.execute("DELETE FROM delivery_checks WHERE outbox_id=? AND status='PART_UI_CONFIRMED' AND json_extract(evidence,'$.part_number')=2",(self.oid,))
        self.assertIsNone(completion_for_turn(self.db,self.fx.row['turn_id']))
        self.assertEqual(self.fx.native.submissions,submitted)

    def test_completed_delivery_never_overrides_changed_source_validation(self):
        from helpdesk.reviewed_question_queue import get
        self.fx.engine.tick()
        total=len(read_plan(self.db,self.fx.row)['parts'])
        for _ in range(total-1):self.fx.engine.tick()
        task_id=self.fx.fx.fx.task['id']
        self.assertEqual(get(self.db,task_id)['phase'],'DONE')
        source=self.fx.fx.fx.raw
        with source.connect() as connection:
            connection.execute('UPDATE messages SET raw_content=? WHERE message_id=?',
                               ('Changed anonymous source evidence',self.fx.fx.fx.message.message_id))
        value=get(self.db,task_id)
        self.assertTrue(value['student_delivered'])  # Actual historical delivery is not erased.
        self.assertEqual(value['phase'],'NEEDS_ATTENTION')
        self.assertEqual(value['last_error'],'GENERATED_OUTBOX_INVALID')

    def test_partial_not_counted_then_complete_counts_one_night_piece(self):
        self.assertEqual(self.fx.engine.tick()['state'], 'PART_DELIVERED')
        total = len(read_plan(self.db, self.fx.row)['parts'])
        self.assertGreater(total, 3)
        unit = lambda: self.db.one('SELECT * FROM performance_units WHERE id=?', (self.fx.fx.unit_id,))
        self.assertEqual(unit()['confirmed_quantity'], 0)
        self.assertFalse(PerformanceLedger(self.db).delivery_eligibility(unit(), outbox_id=self.oid)['eligible'])
        for number in range(2, total + 1):
            result = self.fx.engine.tick()
            self.assertEqual(result['part_number'], number)
            self.assertEqual(result['state'], 'SENT_UI_CONFIRMED' if number == total else 'PART_DELIVERED')
        self.assertEqual((unit()['completion_outbox_id'], unit()['category'], unit()['confirmed_quantity']), (self.oid, 'NIGHT', 1))
        self.assertEqual(unit()['question_time'], '2026-09-30T23:10:00+08:00')
        self.assertEqual(''.join(self.fx.native.messages[2:]), self.fx.row['body'])
        self.assertEqual(self.fx.native.submissions, total + 1)
        reports = PerformanceReports(self.db, PerformanceLedger(self.db))
        self.assertEqual(reports.build('2026-09-30')['summary']['night_articles'], 1)
        before = self.db.one('SELECT COUNT(*) FROM performance_events')[0]
        self.assertEqual(reports.build('2026-09-30'), reports.build('2026-09-30'))
        self.assertEqual(self.fx.engine.tick()['state'], 'IDLE')
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM performance_events')[0], before)
        self.db.execute("DELETE FROM delivery_checks WHERE outbox_id=? AND status='PART_UI_CONFIRMED' AND json_extract(evidence,'$.part_number')=2", (self.oid,))
        self.assertEqual(reports.build('2026-09-30')['summary']['night_articles'], 0)
        with self.assertRaisesRegex(ValueError, 'DELIVERY_PART'):
            Helpdesk(self.db).context(self.fx.row['turn_id'])

    def test_unknown_second_part_uses_original_journal_and_never_repeats(self):
        self.fx.engine.tick()
        self.fx.native.timeout_after_enter = True
        self.assertEqual(self.fx.engine.tick()['state'], 'SEND_UNKNOWN')
        self.assertEqual(self.fx.engine.tick()['state'], 'NEEDS_ATTENTION')
        before = self.fx.native.submissions
        self.fx.native.timeout_after_enter = False
        self.assertEqual(self.fx.engine.flow.inspect_unknown(self.oid), 'PART_DELIVERED')
        self.assertEqual(self.fx.native.submissions, before)
        self.assertEqual(self.db.one('SELECT confirmed_quantity FROM performance_units WHERE id=?', (self.fx.fx.unit_id,))[0], 0)
        self.assertEqual(self.fx.engine.tick()['part_number'], 3)

    def test_changed_group_blocks_next_part_and_preserves_confirmed_part(self):
        self.fx.engine.tick()
        self.fx.native.header = 'Other English group'
        self.assertEqual(self.fx.engine.tick()['state'], 'FAILED')
        self.assertEqual(self.fx.native.submissions, 2)
        self.assertEqual(len(progress(self.db, self.fx.row)['verified']), 1)

    def test_last_part_recovery_updates_same_performance_unit_without_resend(self):
        self.fx.engine.tick()
        total = len(read_plan(self.db, self.fx.row)['parts'])
        for _ in range(total - 2):
            self.fx.engine.tick()
        send = self.fx.desktop.send
        def crash_after_verified_ui(message):
            send(message)
            raise SimulatedCrash('Synthetic loss before SQLite confirmation')
        with patch.object(self.fx.desktop, 'send', side_effect=crash_after_verified_ui):
            with self.assertRaises(SimulatedCrash):
                self.fx.engine.tick()
        before = self.fx.native.submissions
        recovered = self.fx.engine.flow.recover()
        self.assertEqual(recovered, [{'outbox_id': self.oid, 'state': 'SENT_UI_CONFIRMED'}])
        self.assertEqual(self.fx.native.submissions, before)
        self.assertEqual(self.db.one('SELECT confirmed_quantity FROM performance_units WHERE id=?', (self.fx.fx.unit_id,))[0], 1)
        self.assertEqual(self.fx.engine.flow.recover(), [])


if __name__ == '__main__':
    unittest.main()
