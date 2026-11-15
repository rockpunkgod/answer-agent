"""Anonymous collector/business SQLite only; no real accounts or sending."""
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import subprocess
import sys

from helpdesk.collector_dispatch import CollectorDispatcher
from helpdesk.collector_storage import CollectorStore
from helpdesk.domain import Intent, Option, Question
from helpdesk.message_sources import MessageBatch, SyncMode
from helpdesk.performance import PerformanceLedger
from helpdesk.personal_wechat_source import PersonalWeChatSource
from helpdesk.service import Helpdesk
from helpdesk.source_question_tasks import SourceQuestionTasks
from helpdesk.storage import Store
from helpdesk.test_routing import PersonalWeChatTestRecipient
from tests.test_personal_wechat_source import Reader


class PersonalTestAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.raw = CollectorStore(self.root / 'raw.db')
        self.business = Store(self.root / 'business.db'); self.addCleanup(self.business.close)
        source = PersonalWeChatSource(Reader(), account_id='wxid_self',
            rooms={'100@chatroom':'测试','200@chatroom':'English B','300@chatroom':'English C'},
            room_id='100@chatroom', test_room_ids=['100@chatroom'])
        self.message = source.fetch_page(None, SyncMode.BACKFILL, 10).messages[0]
        self.recipient = PersonalWeChatTestRecipient('wxid_self', '100@chatroom',
            'Anonymous explicit test authorization', datetime.now(timezone.utc))
        Helpdesk(self.business).bind(self.message.room_id, self.message.sender_id, 'Anonymous student', verified=True)
        self.dispatcher = CollectorDispatcher(self.raw, self.business)

    def persist(self, message=None, mode=SyncMode.LIVE):
        message = message or self.message
        self.raw.persist_batch('anonymous-test-source', mode, MessageBatch((message,), 'cursor'), None)
        self.dispatcher.drain()

    def admit(self, recipient=None):
        self.dispatcher.bind_same_name_wecom(self.message.message_id,target_group_name='测试',
            reviewer='Anonymous operator',evidence='User explicitly maps same-name WeCom group')
        return self.dispatcher.admit_personal_test(self.message.message_id, recipient or self.recipient,
            reviewer='Anonymous operator', evidence='Explicitly selected original test message')

    def resolve(self, task_id):
        dispatcher = CollectorDispatcher(self.raw, self.business, processing_mode='CASE_RESOLUTION')
        question = Question('1', 'Why did John go home?', 'Why did John go home?',
            tuple(Option.confirmed(label, word, i, 'Anonymous source fixture')
                  for i, (label, word) in enumerate(zip('ABCD', ('A visit','A holiday','His mother','A job')))),
            'Anonymous source fixture')
        incoming = dispatcher.received_incoming(task_id, intent=Intent.NEW, verified_question=question,
            raw_material='John went home to look after his mother.',
            verified_material='John went home to look after his mother.')
        return dispatcher.resolve(task_id, incoming, reviewer='Anonymous resolver',
            rationale='Explicit fixture relation, not actual LLM judgment', confidence=1)

    def test_held_live_message_reuses_original_task_and_independent_ack(self):
        self.persist()
        previous = dict(self.business.one('SELECT * FROM collector_answer_tasks'))
        self.assertEqual(previous['state'], 'ACK_HELD')
        task_id = self.admit()
        self.assertEqual(task_id, previous['id'])
        row = self.business.one('SELECT * FROM collector_answer_tasks')
        self.assertEqual(row['state'], 'ACK_QUEUED')
        receipt = self.business.one('SELECT * FROM messages')
        self.assertEqual(receipt['source'], 'collector:personal_wechat_local')
        self.assertEqual(receipt['source_sent_at'], self.message.sent_at_local)
        self.assertEqual(receipt['observed_at'], self.message.ingested_at)
        proof = json.loads(receipt['source_time_evidence'])
        self.assertEqual(proof['source'], 'operator_verified_original')
        self.assertEqual(proof['evidence']['actual_source'], 'personal_wechat_local')
        self.assertEqual(self.business.one('SELECT body,state FROM outbox')[:], ('收到','PENDING'))
        with self.raw.connect() as db:
            self.assertEqual(db.execute('SELECT auto_reply_allowed FROM events').fetchone()[0], 0)

    def test_repeated_admission_and_restarted_dispatcher_do_not_duplicate(self):
        self.persist(); task_id = self.admit()
        self.dispatcher = CollectorDispatcher(self.raw, self.business)
        self.assertEqual(self.admit(), task_id)
        for table in ('collector_answer_tasks', 'messages', 'outbox'):
            self.assertEqual(self.business.one('SELECT count(*) FROM '+table)[0], 1)
        self.assertEqual(self.business.one('SELECT count(*) FROM audit WHERE event=?',
            (CollectorDispatcher.PERSONAL_TEST_ADMISSION,))[0], 1)

    def test_resolver_and_original_source_draft_reuse_persisted_admission(self):
        self.persist(); task_id = self.admit(); outcome = self.resolve(task_id)
        draft = SourceQuestionTasks(self.business).create_from_received(self.raw, task_id,
            question_type='阅读理解', resolver_evidence='Anonymous resolver evidence')
        self.assertEqual(draft['label'], 'SOURCE_MESSAGE')
        self.assertEqual(self.business.one('SELECT count(*) FROM messages')[0], 1)
        self.assertEqual(self.business.one('SELECT count(*) FROM outbox')[0], 1)
        # The ACK is pending, never a fabricated actual delivery or performance.
        with self.assertRaisesRegex(ValueError, 'excluded from formal performance'):
            PerformanceLedger(self.business).create_unit(outcome.message_id, '阅读理解',
                scope_key='anonymous material', grouping_reason='fixture', question_id=outcome.question_id)
        self.assertEqual(self.business.one('SELECT count(*) FROM performance_units')[0], 0)

    def test_history_never_becomes_live_and_missing_message_stops(self):
        self.persist(mode=SyncMode.BACKFILL)
        with self.assertRaisesRegex(ValueError, 'ORIGINAL_LIVE_EVENT'):
            self.admit()
        self.assertEqual(self.business.one('SELECT count(*) FROM messages')[0], 0)
        self.assertEqual(self.business.one('SELECT count(*) FROM outbox')[0], 0)

    def test_wrong_room_account_and_non_test_source_do_not_create_permits(self):
        self.persist()
        for recipient in (replace(self.recipient, account_id='other'), replace(self.recipient, room_id='200@chatroom')):
            with self.assertRaisesRegex(ValueError, 'VERIFIED_STUDENT_SOURCE'):
                self.admit(recipient)
        self.assertEqual(self.business.one('SELECT count(*) FROM outbox')[0], 0)
        self.assertEqual(self.business.one('SELECT count(*) FROM audit WHERE event=?',
            (CollectorDispatcher.PERSONAL_TEST_ADMISSION,))[0], 0)

    def test_source_change_after_admission_stops_resolution(self):
        self.persist(); task_id = self.admit()
        with self.raw.connect() as db:
            db.execute("UPDATE messages SET normalized_text='changed question' WHERE message_id=?", (self.message.message_id,))
        with self.assertRaisesRegex(ValueError, 'ADMISSION_CHANGED'):
            self.resolve(task_id)
        self.assertEqual(self.business.one('SELECT count(*) FROM turns')[0], 0)

    def test_self_or_teacher_message_is_not_admitted(self):
        self.persist(replace(self.message, raw_payload={**self.message.raw_payload, 'is_self':True}))
        with self.assertRaisesRegex(ValueError, 'SAME_NAME_WECOM_ROUTE_REQUIRED'):
            self.admit()
        self.assertEqual(self.business.one('SELECT count(*) FROM outbox')[0], 0)

    def test_teacher_and_missing_binding_are_not_admitted(self):
        self.persist()
        self.dispatcher = CollectorDispatcher(self.raw, self.business, teacher_sender_ids=[self.message.sender_id])
        with self.assertRaisesRegex(ValueError, 'VERIFIED_STUDENT_SOURCE'):
            self.admit()
        self.dispatcher = CollectorDispatcher(self.raw, self.business)
        with self.business.transaction():
            self.business.execute('UPDATE bindings SET verified=0')
        with self.assertRaisesRegex(ValueError, 'WECOM_BINDING_REQUIRES_REVIEW'):
            self.admit()
        self.assertEqual(self.business.one('SELECT count(*) FROM outbox')[0], 0)

    def test_non_test_group_with_same_payload_never_qualifies(self):
        self.persist(replace(self.message, room_name='English A'))
        with self.assertRaisesRegex(ValueError, 'SAME_NAME_WECOM_ROUTE_REQUIRED'):
            self.admit()
        self.assertEqual(self.business.one('SELECT count(*) FROM messages')[0], 0)

    def test_admission_and_ack_intent_commit_together_or_roll_back(self):
        self.persist()
        with patch.object(Helpdesk, '_outbox', side_effect=RuntimeError('Anonymous storage failure')):
            with self.assertRaisesRegex(RuntimeError, 'storage failure'):
                self.admit()
        self.assertEqual(self.business.one('SELECT count(*) FROM messages')[0], 0)
        self.assertEqual(self.business.one('SELECT count(*) FROM audit WHERE event=?',
            (CollectorDispatcher.PERSONAL_TEST_ADMISSION,))[0], 0)
        self.assertEqual(self.business.one('SELECT state FROM collector_answer_tasks')[0], 'ACK_HELD')
        self.admit()
        self.assertEqual(self.business.one('SELECT count(*) FROM outbox')[0], 1)

    def test_fresh_process_recovers_admission_without_requeuing_ack(self):
        self.persist(); task_id = self.admit(); self.resolve(task_id)
        script = '''
import sys
from helpdesk.collector_dispatch import CollectorDispatcher
from helpdesk.collector_storage import CollectorStore
from helpdesk.storage import Store
with_store = Store(sys.argv[2])
try:
    receipt = CollectorDispatcher.read_verified_received(CollectorStore(sys.argv[1]), with_store, sys.argv[3])
    assert receipt['source']['source_type'] == 'personal_wechat_local'
    assert with_store.one('SELECT count(*) FROM messages')[0] == 1
    assert with_store.one('SELECT count(*) FROM outbox')[0] == 1
    assert with_store.one('SELECT state FROM outbox')[0] == 'PENDING'
    assert with_store.one('SELECT count(*) FROM performance_units')[0] == 0
    print('ANONYMOUS_SOURCE_RECOVERED_NO_SEND')
finally:
    with_store.close()
'''
        result = subprocess.run([sys.executable, '-X', 'utf8', '-B', '-c', script,
            str(self.raw.path), str(self.business.path), task_id], cwd=Path(__file__).resolve().parents[1],
            capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'ANONYMOUS_SOURCE_RECOVERED_NO_SEND')

    def test_only_same_name_wecom_routing_is_allowed_and_raw_scope_is_unchanged(self):
        self.persist()
        original=dict(self.raw.get_message(self.message.message_id))
        with self.assertRaisesRegex(ValueError,'SAME_NAME_WECOM_ROUTE'):
            self.dispatcher.bind_same_name_wecom(self.message.message_id,target_group_name='other group',
                reviewer='fixture',evidence='fixture')
        task_id=self.admit()
        receipt=self.business.one('SELECT business_message_id FROM collector_answer_tasks WHERE id=?',(task_id,))
        binding=self.business.one('SELECT b.* FROM bindings b JOIN messages m ON m.binding_id=b.id WHERE m.id=?',(receipt[0],))
        self.assertTrue(binding['group_key'].startswith('name-group:'))
        self.assertEqual(binding['student_key'],self.message.sender_id)
        self.assertEqual(dict(self.raw.get_message(self.message.message_id)),original)
        self.assertEqual(self.admit(),task_id)
        self.assertEqual(self.business.one('SELECT count(*) FROM audit WHERE event=?',
            (CollectorDispatcher.WECOM_SOURCE_BINDING,))[0],1)

    def test_original_ack_validator_and_native_wecom_guard_share_mapped_source(self):
        from helpdesk.delivery import BoundMessage, PreflightFailure
        from helpdesk.delivery_tasks import collector_ack_validator
        from helpdesk.native_group_ack import NativeGroupAckDesktop
        from tests.test_native_group_ack import config
        self.persist(); self.admit()
        row=self.business.one('SELECT * FROM outbox')
        binding=self.business.one('SELECT * FROM bindings WHERE id=?',(row['binding_id'],))
        validate=collector_ack_validator(self.raw,ack_room_names=['测试'])
        self.assertTrue(validate(self.business,row))
        reviewed=config()
        group=reviewed['groups'][0]
        group.update(group_key=binding['group_key'],header_name='测试',student_keys=[self.message.sender_id])
        group['pin'].update(target_key=binding['group_key'],display_name='测试')
        self.business.execute('UPDATE outbox SET simulated=0 WHERE id=?',(row['id'],))
        desktop=NativeGroupAckDesktop(reviewed,self.root,self.business,validate)
        bound=BoundMessage(row['id'],binding['id'],binding['group_key'],self.message.sender_id,'收到')
        with patch('helpdesk.wecom_native.NativeWeComTransport',side_effect=AssertionError('No real desktop')):
            self.assertEqual(desktop.authorize(bound)['header_name'],'测试')
            with self.assertRaises(PreflightFailure):
                desktop.authorize(replace(bound,group_key=self.message.room_id))
        self.assertIsNone(desktop.transport)
        self.assertEqual(self.business.one('SELECT state FROM outbox')[0],'PENDING')
        self.assertEqual(self.business.one('SELECT count(*) FROM delivery_checks')[0],0)
        self.assertEqual(self.business.one('SELECT count(*) FROM performance_units')[0],0)

    def test_route_replay_checks_current_binding_without_repairing_or_requeuing_it(self):
        self.persist(); self.admit()
        binding=self.business.one('SELECT * FROM bindings')
        for update, values in (
                ('UPDATE bindings SET verified=? WHERE id=?',(0,binding['id'])),
                ('UPDATE bindings SET group_key=? WHERE id=?',('another-target',binding['id'])),
                ('UPDATE bindings SET student_key=? WHERE id=?',('another-student',binding['id']))):
            with self.subTest(update=update):
                self.business.execute(update,values)
                writes=self.business.connection.total_changes
                with self.assertRaisesRegex(ValueError,'WECOM_BINDING_REQUIRES_REVIEW'):
                    self.admit()
                self.assertEqual(self.business.connection.total_changes,writes)
                self.assertEqual(self.business.one('SELECT count(*) FROM outbox')[0],1)
                self.business.execute('UPDATE bindings SET verified=1,group_key=?,student_key=? WHERE id=?',
                    (binding['group_key'],binding['student_key'],binding['id']))

    def test_route_replay_rejects_changed_account_evidence(self):
        self.persist(); self.admit()
        row=self.business.one('SELECT rowid AS audit_rowid,details FROM audit WHERE event=?',
            (CollectorDispatcher.WECOM_SOURCE_BINDING,))
        details=json.loads(row['details']); details['source_account_id']='another-account'
        self.business.execute('UPDATE audit SET details=? WHERE rowid=?',(json.dumps(details),row['audit_rowid']))
        writes=self.business.connection.total_changes
        with self.assertRaisesRegex(ValueError,'SAME_NAME_WECOM_ROUTE_CHANGED_OR_AMBIGUOUS'):
            self.admit()
        self.assertEqual(self.business.connection.total_changes,writes)
        self.assertEqual(self.business.one('SELECT count(*) FROM outbox')[0],1)

    def test_ack_source_recheck_rejects_lost_same_name_route_before_native_input(self):
        from helpdesk.delivery import BoundMessage
        from helpdesk.delivery_tasks import collector_ack_validator
        from helpdesk.native_group_ack import NativeGroupAckDesktop
        from tests.test_native_group_ack import config
        self.persist(); self.admit()
        row=self.business.one('SELECT * FROM outbox')
        binding=self.business.one('SELECT * FROM bindings WHERE id=?',(row['binding_id'],))
        reviewed=config(); group=reviewed['groups'][0]
        group.update(group_key=binding['group_key'],header_name='测试',student_keys=[self.message.sender_id])
        group['pin'].update(target_key=binding['group_key'],display_name='测试')
        self.business.execute('UPDATE outbox SET simulated=0 WHERE id=?',(row['id'],))
        # Corrupt only the anonymous fixture to simulate a lost route after enqueue.
        self.business.execute('DELETE FROM audit WHERE event=?',(CollectorDispatcher.WECOM_SOURCE_BINDING,))
        desktop=NativeGroupAckDesktop(reviewed,self.root,self.business,collector_ack_validator(self.raw))
        bound=BoundMessage(row['id'],binding['id'],binding['group_key'],self.message.sender_id,'收到')
        with patch('helpdesk.wecom_native.NativeWeComTransport',side_effect=AssertionError('No real desktop')):
            with self.assertRaisesRegex(ValueError,'Original verified student source required'):
                desktop.authorize(bound)
        self.assertIsNone(desktop.transport)
        self.assertEqual(self.business.one('SELECT state FROM outbox')[0],'PENDING')
        self.assertEqual(self.business.one('SELECT count(*) FROM delivery_checks')[0],0)

    def test_confirmed_test_semantics_can_create_source_draft_without_formal_unit(self):
        from helpdesk.semantic_decisions import SharedSemanticDecisions
        self.persist();task_id=self.admit();self.resolve(task_id)
        shared=SharedSemanticDecisions(self.business,self.raw)
        decision=shared.confirm(task_id,question_type='阅读理解',actor='anonymous resolver',
            evidence='Anonymous verified question and type; test only')
        tasks=SourceQuestionTasks(self.business)
        draft=tasks.create_from_semantic(self.raw,decision)
        self.assertEqual(draft['label'],'SOURCE_MESSAGE')
        self.assertEqual(tasks.create_from_semantic(self.raw,decision)['id'],draft['id'])
        reviewed=tasks.review(draft['id'],expected_revision=draft['revision'],
            reviewer='anonymous clarity fixture',source_evidence='Synthetic clarity check; no real model')
        self.assertEqual(reviewed['label'],'SOURCE_MESSAGE')
        self.assertEqual(shared.answer_input(decision)['statistics_scope'],'TEST_ONLY')
        with self.assertRaisesRegex(ValueError,'TEST_SOURCE_EXCLUDED'):
            shared.counting_unit(decision)
        self.assertEqual(self.business.one('SELECT count(*) FROM performance_units')[0],0)
        self.assertEqual(self.business.one('SELECT count(*) FROM performance_links')[0],0)
        self.assertEqual(self.business.one('SELECT count(*) FROM delivery_checks')[0],0)
        self.assertEqual(self.business.one('SELECT count(*) FROM outbox')[0],1)

    def test_confirmed_personal_test_enters_existing_auto_queue_and_waits_original_ack(self):
        from contextlib import ExitStack
        from hashlib import sha256
        from helpdesk.semantic_decisions import SharedSemanticDecisions
        from helpdesk.storage import now
        from helpdesk.workflow import Workflow
        self.persist();task_id=self.admit();self.resolve(task_id)
        shared=SharedSemanticDecisions(self.business,self.raw)
        decision=shared.confirm(task_id,question_type='阅读理解',actor='anonymous fixture',
            evidence='Synthetic type/association decision; no real LLM')
        course=self.root/'fixture-course.md';course.write_text('# Anonymous course fixture',encoding='utf-8')
        manifest_path=self.root/'fixture-manifest.json';manifest_path.write_text('{}',encoding='utf-8')
        manifest=dict(question_type='阅读理解',answer_generation_allowed_by_course=True,
            workflow_teaching_paths=[str(course)],files=[dict(snapshot_path=str(course),
            snapshot_sha256=sha256(course.read_bytes()).hexdigest())],reviewed_policy_id='anonymous-fixture')
        flow=Workflow(self.business);flow.set_require_ack_before_generation(True)
        with ExitStack() as mocks:
            for name in ('helpdesk.operator_tasks.verify_bundle','helpdesk.workflow.verify_bundle',
                         'helpdesk.automatic_preparation.verify_bundle','helpdesk.teaching_bundle.verify_bundle'):
                mocks.enter_context(patch(name,return_value=manifest))
            tasks=SourceQuestionTasks(self.business)
            admitted=tasks.admit_confirmed_semantic(self.raw,decision,manifest_path,ego_space=7)
            self.assertEqual(admitted['auto_queue']['phase'],'WAITING_ACK')
            self.assertIsNone(admitted['run_id'])
            self.assertEqual(tasks.admit_confirmed_semantic(self.raw,decision,manifest_path,ego_space=7)['id'],admitted['id'])
            from helpdesk.automatic_answer_runtime import AutomaticAnswerRuntime
            runtime=AutomaticAnswerRuntime(self.business.path,
                {'enabled':True,'backend':'ego_lite','space_id':7,'ego_policy':'MATCH_THEN_TEACH',
                 'admit_confirmed_sources':True},manifest=manifest_path,
                collector_config={'collector':{'database':self.raw.path}})
            with patch.object(runtime,'_execute_ready',side_effect=AssertionError('No ACK; no browser')):
                self.assertEqual(runtime.tick()['state'],'IDLE')
                self.assertEqual(runtime.snapshot()['last_source_admission']['phase'],'WAITING_ACK')
                self.assertEqual(runtime.tick()['state'],'IDLE')
            self.assertEqual(self.business.one("SELECT count(*) FROM audit WHERE event='SOURCE_AUTO_ADMITTED'")[0],1)
            # Synthetic receipt in temporary SQLite, never a real send claim.
            ack=self.business.one("SELECT * FROM outbox WHERE purpose='ACK'")
            binding=self.business.one('SELECT * FROM bindings WHERE id=?',(ack['binding_id'],))
            self.business.execute('UPDATE outbox SET simulated=0 WHERE id=?',(ack['id'],))
            flow._record_check(ack,dict(confirmed=True,simulated=False,confirmed_at=now(),
                body_hash=sha256(ack['body'].encode()).hexdigest(),outbox_id=ack['id'],binding_id=binding['id'],
                group_key=binding['group_key'],student_key=binding['student_key'],
                verification_method='ANONYMOUS_FIXTURE'),simulated=False)
            ready=tasks.admit_confirmed_semantic(self.raw,decision,manifest_path,ego_space=7)
            self.assertEqual(ready['auto_queue']['phase'],'WAITING_DESKTOP_EXECUTOR')
            self.assertIsNotNone(ready['run_id'])
            snapshot=json.loads(self.business.one('SELECT input_json FROM runs WHERE id=?',(ready['run_id'],))[0])
            self.assertFalse(snapshot['source_clarity_review']['formal_statistics_eligible'])
            self.assertIsNone(snapshot['source_clarity_review']['counting_unit_id'])
        self.assertEqual(self.business.one('SELECT count(*) FROM operator_tasks')[0],1)
        self.assertEqual(self.business.one('SELECT count(*) FROM performance_units')[0],0)
        self.assertEqual(self.business.one('SELECT count(*) FROM delivery_checks')[0],1)

    def test_personal_test_followup_reuses_semantic_question_without_formal_counting_unit(self):
        from helpdesk.semantic_decisions import SharedSemanticDecisions
        self.persist();task_id=self.admit();original=self.resolve(task_id)
        shared=SharedSemanticDecisions(self.business,self.raw)
        decision=shared.confirm(task_id,question_type='阅读理解',actor='anonymous fixture',evidence='Original test question')
        first=shared.answer_input(decision)
        from tests.test_personal_wechat_source import row
        reader=Reader();reader.value['rows']=[row(local_id=2,seq=11,text='为什么不选B？',timestamp=1792509003)]
        source=PersonalWeChatSource(reader,account_id='wxid_self',
            rooms={'100@chatroom':'测试','200@chatroom':'English B','300@chatroom':'English C'},
            room_id='100@chatroom',test_room_ids=['100@chatroom'])
        later=source.fetch_page(None,SyncMode.BACKFILL,10).messages[0]
        self.raw.persist_batch('anonymous-followup-source',SyncMode.LIVE,MessageBatch((later,),'next'),None)
        self.dispatcher.drain()
        follow_task=self.dispatcher.admit_personal_test(later.message_id,self.recipient,
            reviewer='anonymous fixture',evidence='Explicit anonymous test followup')
        resolver=CollectorDispatcher(self.raw,self.business,processing_mode='CASE_RESOLUTION')
        incoming=resolver.received_incoming(follow_task,intent=Intent.FOLLOWUP,question_id=original.question_id)
        resolver.resolve(follow_task,incoming,reviewer='anonymous fixture',rationale='Same confirmed question',confidence=1)
        follow=shared.confirm(follow_task,question_type='阅读理解',actor='anonymous fixture',evidence='Verified test followup')
        self.assertEqual(shared.answer_input(follow)['question_id'],first['question_id'])
        self.assertEqual(shared.answer_input(follow)['statistics_scope'],'TEST_ONLY')
        draft=SourceQuestionTasks(self.business).create_from_semantic(self.raw,follow)
        self.assertEqual(draft['label'],'SOURCE_MESSAGE')
        self.assertEqual(self.business.one('SELECT count(*) FROM performance_units')[0],0)


if __name__ == '__main__':
    unittest.main()
