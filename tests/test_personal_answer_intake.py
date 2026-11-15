"""Anonymous source, synthetic delivery and simulated web responses only."""
from dataclasses import replace
import json
from unittest import TestCase
from unittest.mock import Mock,patch
from helpdesk.personal_answer_intake import resolve_next,decision_fields,DONE,HELD
from helpdesk.personal_automation import admit_pending
from helpdesk.semantic_decisions import CONFIRMED
from tests.test_personal_automation import PersonalAutomationTests


class PersonalAnswerIntakeTests(TestCase):
    def setUp(self):
        intent=patch('helpdesk.student_intent.classify',return_value=dict(category=1,intent='NEW',input_sha256='synthetic-intent'))
        self.intent=intent.start();self.addCleanup(intent.stop)
        from helpdesk.zyb_search import ZybConfig
        zyb = patch('helpdesk.zyb_search.ZybConfig.load', return_value=ZybConfig())
        zyb.start(); self.addCleanup(zyb.stop)
        fixture=PersonalAutomationTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        self.f=fixture;self.store=fixture.store
        fixture.save(replace(fixture.message,message_type='text',raw_content='请问这道阅读题怎么做？',
                             normalized_text='请问这道阅读题怎么做？'))
        admit_pending(self.store,fixture.raw.path,fixture.scope)
        self.task_id=self.store.one('SELECT id FROM collector_answer_tasks')[0]
        self.value=dict(request_id=self.task_id+'-intake',state='CLEAR',basis='synthetic original literal text',
            intent='NEW',question_type='阅读理解',question_id=None,case_id=None,single_question=True,
            number='28',passage='John went home to see his mother.',stem='Why did John go home?',
            options=dict(A='To look after his mother.',B='To travel.',C='To study.',D='To shop.'),unclear_fields=[])
        self.browser=Mock();self.browser.submit.return_value={'text':json.dumps(self.value)}
        self.factory=Mock(return_value=self.browser)

    def run_intake(self):
        return resolve_next(self.store,{'collector':{'database':str(self.f.raw.path)}},
            {'space_id':2},'阅读理解',self.f.root,lambda:None,browser_factory=self.factory)

    def synthetic_ack(self):
        # Fixture only. This is not a platform receipt or a real send test.
        from hashlib import sha256
        from helpdesk.storage import now
        from helpdesk.workflow import Workflow
        with self.store.transaction():
            for ack in self.store.all("SELECT * FROM outbox WHERE purpose='ACK' AND state!='SENT_UI_CONFIRMED'"):
                binding=self.store.one('SELECT * FROM bindings WHERE id=?',(ack['binding_id'],))
                self.store.execute('UPDATE outbox SET simulated=0 WHERE id=?',(ack['id'],))
                Workflow(self.store)._record_check(ack,dict(confirmed=True,simulated=False,confirmed_at=now(),
                    body_hash=sha256(ack['body'].encode()).hexdigest(),outbox_id=ack['id'],binding_id=binding['id'],
                    group_key=binding['group_key'],student_key=binding['student_key'],
                    verification_method='ANONYMOUS_FIXTURE'),simulated=False)

    def test_local_thanks_keeps_source_without_teaching_or_performance(self):
        self.synthetic_ack()
        self.intent.return_value=dict(category=7,intent='IRRELEVANT',input_sha256='synthetic-thanks')
        result=self.run_intake()
        self.assertEqual(result['state'],'IGNORED')
        self.assertEqual(self.store.one('SELECT status FROM messages')[0],'IGNORED')
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM turns')[0],0)
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM performance_units')[0],0)
        self.assertIsNone(self.run_intake())
        self.intent.assert_called_once()
        self.factory.assert_not_called()

    def test_no_model_before_actual_ack_state(self):
        self.assertIsNone(self.run_intake());self.factory.assert_not_called()

    def test_busy_desktop_media_wait_is_durable_without_model_or_repeated_audit(self):
        # Build a second fresh image fixture, with a synthetic actual-ACK check.
        from tests.test_personal_automation import PersonalAutomationTests
        fixture=PersonalAutomationTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        fixture.save();admit_pending(fixture.store,fixture.raw.path,fixture.scope)
        previous=self.store;self.store=fixture.store
        self.synthetic_ack();self.store=previous
        def tick():
            return resolve_next(fixture.store,{'collector':{'database':str(fixture.raw.path)}},
                {'space_id':2},'阅读理解',fixture.root,lambda:None,browser_factory=self.factory)
        with patch('helpdesk.personal_media.acquire_source_image',side_effect=ValueError('PERSONAL_IMAGE_FOCUS_REQUIRED')) as acquire, \
                patch('helpdesk.personal_media.desktop_idle_seconds',return_value=1):
            self.assertEqual(tick()['state'],'WAITING_FOR_DESKTOP_IDLE')
            self.assertIsNone(tick());acquire.assert_called_once()
        self.factory.assert_not_called()
        self.assertEqual(fixture.store.one('SELECT state FROM collector_answer_tasks')[0],'WAITING_MEDIA')
        self.assertEqual(fixture.store.one("SELECT count(*) FROM audit WHERE event='PERSONAL_SOURCE_WAITING_MEDIA'")[0],1)
        self.assertEqual(fixture.store.one('SELECT count(*) FROM human_tasks')[0],0)

    def test_resolves_existing_receipt_once_shared_by_answering_and_counting(self):
        self.synthetic_ack()
        result=self.run_intake();self.assertEqual(result['state'],'CONFIRMED')
        self.assertIsNone(self.run_intake());self.browser.submit.assert_called_once()
        self.assertEqual(self.store.one('SELECT state FROM collector_answer_tasks')[0],'RESOLVED')
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM audit WHERE event=?',(CONFIRMED,))[0],1)
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM audit WHERE event=?',(DONE,))[0],1)
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM outbox')[0],1)
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM performance_units')[0],0)

    def test_unknown_submission_is_not_automatically_repeated(self):
        self.synthetic_ack();self.browser.submit.side_effect=RuntimeError('synthetic uncertain submit')
        self.assertEqual(self.run_intake()['state'],'NEEDS_ATTENTION')
        self.assertIsNone(self.run_intake());self.browser.submit.assert_called_once()
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM questions')[0],0)
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM audit WHERE event=?',(HELD,))[0],1)

    def test_malformed_multiple_or_wrong_type_does_not_create_questions(self):
        for changes in ({'single_question':False},{'unclear_fields':['stem']},{'question_type':'写作'},
                        {'intent':'FOLLOWUP','question_id':'invented'},{'options':{'A':'Only one'}}):
            with self.subTest(changes=changes),self.assertRaises(ValueError):
                decision_fields({**self.value,**changes},self.value['request_id'],[],'阅读理解')

    def test_stale_or_other_student_reference_is_rejected(self):
        candidate=dict(question_id='real',case_id='case',question_version='v1',context_revision=2)
        follow={**self.value,'intent':'FOLLOWUP','question_id':'real','case_id':'case',
                'question_version':'v1','context_revision':2}
        self.assertEqual(decision_fields(follow,self.value['request_id'],[candidate],'阅读理解')['question_id'],'real')
        for changes,candidates in (({'context_revision':1},[candidate]),({},[])):
            with self.assertRaises(ValueError):decision_fields({**follow,**changes},self.value['request_id'],candidates,'阅读理解')

    def test_whole_material_preserves_each_printed_number_and_option_order(self):
        part={k:self.value[k] for k in ('number','stem','options','unclear_fields')}
        whole={**self.value,'question_scope':'WHOLE_MATERIAL','single_question':False,
               'visible_question_numbers':['28','29'],
               'questions':[part,{**part,'number':'29','options':dict(A='To travel.',B='To look after his mother.',C='To study.',D='To shop.')}]}
        fields=decision_fields(whole,self.value['request_id'],[],'阅读理解')
        self.assertEqual(fields['verified_question'].number,'28')
        self.assertEqual(fields['verified_questions'][0].number,'29')
        self.assertEqual(fields['verified_questions'][0].options[0].verified_text,'To travel.')
        for change in ({'number':'28'},{'passage':'A different article.'},{'intent':'FOLLOWUP'},
                       {'options':{'A':'One incomplete option'}}, {'unclear_fields':['option_C']}):
            changed={**whole,'questions':[part,{**whole['questions'][1],**change}]}
            with self.subTest(change=change),self.assertRaises(ValueError):
                decision_fields(changed,self.value['request_id'],[],'阅读理解')
        with self.assertRaisesRegex(ValueError,'PRINTED_QUESTION_MISSING'):
            decision_fields({**whole,'visible_question_numbers':['28','29','30']},self.value['request_id'],[],'阅读理解')

    def test_runtime_calls_first_understanding_and_admits_without_an_agent(self):
        from contextlib import ExitStack
        from hashlib import sha256
        from helpdesk.automatic_answer_runtime import AutomaticAnswerRuntime
        self.synthetic_ack()
        course=self.f.root/'synthetic-course.md';course.write_text('# Synthetic course',encoding='utf-8')
        manifest_path=self.f.root/'synthetic-manifest.json';manifest_path.write_text('{}',encoding='utf-8')
        manifest=dict(question_type='阅读理解',answer_generation_allowed_by_course=True,
            workflow_teaching_paths=[str(course)],files=[dict(snapshot_path=str(course),
            snapshot_sha256=sha256(course.read_bytes()).hexdigest())],reviewed_policy_id='anonymous-fixture')
        with ExitStack() as mocks:
            for name in ('helpdesk.operator_tasks.verify_bundle','helpdesk.workflow.verify_bundle',
                         'helpdesk.automatic_preparation.verify_bundle','helpdesk.teaching_bundle.verify_bundle'):
                mocks.enter_context(patch(name,return_value=manifest))
            mocks.enter_context(patch('helpdesk.runtime_paths.workspace_root',return_value=self.f.root))
            mocks.enter_context(patch('helpdesk.personal_answer_intake.EgoDeepSeek',self.factory))
            runtime=AutomaticAnswerRuntime(self.store.path,
                dict(enabled=True,backend='ego_lite',space_id=7,ego_policy='MATCH_THEN_TEACH',
                     admit_confirmed_sources=True,resolve_personal_sources=True),manifest=manifest_path,
                collector_config={'collector':{'database':str(self.f.raw.path)}})
            with patch.object(runtime,'_execute_ready',return_value=dict(phase='WAITING_DESKTOP_EXECUTOR',last_error=None)):
                runtime.tick();runtime.tick()
            self.assertEqual(runtime.last_understanding['route'],'DEEPSEEK_UNDERSTANDING')
            self.assertEqual(runtime.last_admission['phase'],'WAITING_DESKTOP_EXECUTOR')
        self.browser.submit.assert_called_once()
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM operator_tasks')[0],1)
        unit=self.store.one('SELECT status,confirmed_quantity FROM performance_units')
        self.assertEqual(tuple(unit),('PENDING',0))
        self.assertEqual(self.store.one("SELECT COUNT(*) FROM outbox WHERE purpose!='ACK'")[0],0)

    def test_personal_counting_requires_verified_shared_decision_and_stays_pending(self):
        from helpdesk.performance import PerformanceLedger
        from helpdesk.semantic_decisions import SharedSemanticDecisions
        self.synthetic_ack();result=self.run_intake()
        shared=SharedSemanticDecisions(self.store,self.f.raw);proof=shared.answer_input(result['decision_id'])
        ledger=PerformanceLedger(self.store)
        for fake in (None,proof,({'decision_id':result['decision_id']},result['decision_id'])):
            with self.subTest(fake=type(fake).__name__),self.assertRaises(ValueError):
                ledger.create_unit(proof['message_id'],'阅读理解',scope_key='fake',grouping_reason='Synthetic rejection',
                    question_id=proof['question_id'],material_id=proof['material_id'],verified_personal_source=fake)
        unit=shared.counting_unit(result['decision_id'])
        self.assertEqual(shared.counting_unit(result['decision_id']),unit)
        with self.assertRaises(ValueError):
            ledger.link_activity(unit,proof['message_id'],question_id=proof['question_id'],reason='No verified decision')
        with self.f.raw.connect() as raw:
            raw.execute("UPDATE messages SET normalized_text='changed' WHERE message_id=?",(self.f.message.message_id,))
        with self.assertRaises(ValueError):shared.counting_unit(result['decision_id'])
        self.assertEqual(self.store.one('SELECT confirmed_quantity FROM performance_units WHERE id=?',(unit,))[0],0)

    def test_local_followup_keeps_original_relation_and_performance_unit(self):
        from datetime import datetime,timezone
        from helpdesk.message_sources import normalize_sent_time,MessageBatch,SyncMode
        from helpdesk.personal_wechat_source import digest
        from helpdesk.semantic_decisions import SharedSemanticDecisions
        from helpdesk.workflow import Workflow
        self.synthetic_ack();first=self.run_intake()
        unit_id=SharedSemanticDecisions(self.store,self.f.raw).counting_unit(first['decision_id'])
        turn=self.store.one('SELECT id FROM turns')[0]
        generated=Workflow(self.store).generate(turn)
        self.assertEqual(generated['state'],'GENERATED')
        run=self.store.one('SELECT * FROM runs WHERE turn_id=?',(turn,))
        # Synthetic owned page fixture only; no account or platform send.
        with self.store.transaction():
            self.store.execute('INSERT INTO deepseek_chats VALUES(?,?,?,?)',
                ('https://chat.deepseek.com/a/chat/s/synthetic-owned',run['session_id'],run['id'],run['created_at']))
        utc,local=normalize_sent_time(datetime.now(timezone.utc).isoformat())
        locator=[*self.f.message.raw_payload['locator']];locator[3]=2;locator[5]=2;locator[6]='2'
        follow=replace(self.f.message,message_id='personal-wechat-local:'+digest(locator),source_message_id='synthetic-followup',
            message_type='text',raw_content='为什么不选B？',normalized_text='为什么不选B？',
            sent_at_raw=utc,sent_at_utc=utc,sent_at_local=local,
            raw_payload={**self.f.message.raw_payload,'locator':locator})
        self.f.raw.persist_batch('synthetic-personal',SyncMode.LIVE,MessageBatch((follow,),'2'),'1')
        admit_pending(self.store,self.f.raw.path,self.f.scope);self.synthetic_ack()
        self.intent.return_value=dict(category=2,intent='FOLLOWUP',input_sha256='synthetic-followup')
        original=self.store.one('SELECT * FROM questions')
        self.value.update(intent='UNKNOWN',question_id=original['id'],case_id=original['case_id'],question_version=original['current_version'],context_revision=original['context_revision'])
        current=self.store.one('SELECT id FROM collector_answer_tasks ORDER BY rowid DESC')[0]
        self.value['request_id']=current+'-intake'
        self.browser.submit.return_value={'text':json.dumps(self.value)}
        result=self.run_intake()
        self.assertEqual(result['route'],'DEEPSEEK_UNDERSTANDING')
        self.assertEqual(self.browser.submit.call_count,2)
        shared=SharedSemanticDecisions(self.store,self.f.raw)
        self.assertEqual(shared.counting_unit(result['decision_id']),unit_id)
        self.assertEqual(shared.counting_unit(result['decision_id']),unit_id)
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM performance_units')[0],1)
        self.assertEqual(self.store.one('SELECT confirmed_quantity FROM performance_units')[0],0)
