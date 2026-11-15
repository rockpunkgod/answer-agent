"""Synthetic source/export evidence; never opens WeChat or sends a message."""
from dataclasses import replace
from hashlib import sha256
import json
from unittest import TestCase
from unittest.mock import Mock,patch
from pathlib import Path
from PIL import Image
from helpdesk.collector_dispatch import CollectorDispatcher
from helpdesk.personal_media import client_attachment,source_digest,save_viewer_image,acquire_source_image
from helpdesk.collector_storage import CollectorStore
from helpdesk.mcp_test_delivery import pixel_hash
from helpdesk.personal_automation import admit_pending
from tests.test_personal_automation import PersonalAutomationTests


class PersonalMediaTests(TestCase):
    def setUp(self):
        self.f=PersonalAutomationTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.private=self.f.root/'data/private/media';self.private.mkdir(parents=True)
        self.f.raw=CollectorStore(self.private/'raw.db')
        self.image=replace(self.f.message,media_id=self.f.message.message_id)
        self.f.save(self.image);admit_pending(self.f.store,self.f.raw.path,self.f.scope)
        self.source=dict(self.f.raw.get_message(self.image.message_id))
        folder=self.private/'attachments';folder.mkdir()
        self.file=folder/'synthetic.client.jpg';Image.new('RGB',(600,800),'white').save(self.file)
        digest=sha256(self.file.read_bytes()).hexdigest()
        self.proof=dict(message_id=self.image.message_id,source_sha256=source_digest(self.source),
            acquisition='CLIENT_SAVE_AS',original_archive_verified=False,sha256=digest)
        self.file.with_suffix('.source.json').write_text(json.dumps(self.proof),encoding='utf-8')
        with self.f.raw.connect() as db:
            db.execute("UPDATE message_media SET status='CLIENT_EXPORTED_IMAGE',local_path=?,hash=?,size=? WHERE message_id=?",
                (str(self.file),digest,self.file.stat().st_size,self.image.message_id))
        self.config=dict(account_id='account',groups_reviewed=True,rooms={'room@chatroom':'English答疑1群'},
            private_root=str(self.private),collector_database=str(self.f.raw.path))
        self.config_path=self.private/'source.json';self.config_path.write_text(json.dumps(self.config),encoding='utf-8')

    def test_media_binding_preserves_delivered_child_ack_and_rejects_unknown(self):
        from helpdesk import source_media_packet
        from helpdesk.storage import encode,now
        from uuid import uuid4
        extra=replace(self.image,message_id='second-image',source_message_id='second-image')
        from helpdesk.message_sources import MessageBatch,SyncMode
        cursor=self.f.raw.get_sync_state('synthetic-personal',SyncMode.LIVE)['cursor']
        self.f.raw.persist_batch('synthetic-personal',SyncMode.LIVE,MessageBatch((extra,),'2'),cursor)
        admit_pending(self.f.store,self.f.raw.path,self.f.scope)
        store=self.f.store;tasks=store.all('SELECT * FROM collector_answer_tasks ORDER BY rowid')
        root,child=tasks;acks=[store.one("SELECT * FROM outbox WHERE message_id=? AND purpose='ACK'",(t['business_message_id'],)) for t in tasks]
        store.execute("UPDATE collector_answer_tasks SET state='RESOLVED',decision_json='{}' WHERE id=?",(root['id'],))
        store.execute("UPDATE outbox SET state='SENT_UI_CONFIRMED',simulated=0 WHERE id=?",(acks[0]['id'],))
        packet=dict(root_task_id=root['id'],sources=[dict(collector_task_id=t['id'],collector_message_id=t['collector_message_id'],business_message_id=t['business_message_id']) for t in tasks])
        binding=dict(state='SAME_MATERIAL',source_message_ids=[t['collector_message_id'] for t in tasks],encoding_candidates_agree=True)
        value=dict(state='CLEAR',source_media_binding=binding)
        with patch('helpdesk.source_media_packet.verify'),patch('helpdesk.source_media_packet._capture_decision'):
            store.execute("UPDATE outbox SET state='SEND_UNKNOWN' WHERE id=?",(acks[1]['id'],))
            with self.assertRaisesRegex(ValueError,'CHILD_ACK'):
                source_media_packet.bind(store,self.f.raw,self.source,packet,value,{})
            self.assertEqual(store.one('SELECT state FROM collector_answer_tasks WHERE id=?',(child['id'],))[0],'ACK_QUEUED')
            store.execute("UPDATE outbox SET state='SENT_UI_CONFIRMED',simulated=0 WHERE id=?",(acks[1]['id'],))
            store.execute('INSERT INTO delivery_checks(id,outbox_id,status,evidence,created_at) VALUES(?,?,?,?,?)',
                (uuid4().hex,acks[1]['id'],'SENT_UI_CONFIRMED',encode(dict(confirmed=True,simulated=False)),now()))
            before=dict(store.one('SELECT * FROM outbox WHERE id=?',(acks[1]['id'],)))
            source_media_packet.bind(store,self.f.raw,self.source,packet,value,{})
            self.assertEqual(dict(store.one('SELECT * FROM outbox WHERE id=?',(acks[1]['id'],))),before)
            self.assertEqual(store.one('SELECT state FROM collector_answer_tasks WHERE id=?',(child['id'],))[0],'MEDIA_BOUND')
            self.assertIsNone(source_media_packet.shared_ack(store,child['business_message_id']))

    def test_export_enriches_receipt_without_changing_source_time_ack_or_raw_digest(self):
        store=self.f.store;raw=self.f.raw
        dispatcher=CollectorDispatcher(raw,store,processing_mode='CASE_RESOLUTION')
        task=store.one('SELECT * FROM collector_answer_tasks')
        original_message=dict(store.one('SELECT * FROM messages'));ack=dict(store.one('SELECT * FROM outbox'))
        dispatcher.refresh_received_media(task['id']);dispatcher.refresh_received_media(task['id'])
        message=store.one('SELECT * FROM messages')
        attachment=json.loads(message['attachments'])[0]
        self.assertEqual(attachment['path'],str(self.file))
        self.assertFalse(attachment['original_archive_verified'])
        self.assertIn('original tier unverified',attachment['provenance'])
        self.assertEqual(dict(raw.get_message(self.image.message_id)),self.source)
        self.assertEqual(message['source_sent_at'],original_message['source_sent_at'])
        self.assertEqual(dict(store.one('SELECT * FROM outbox')),ack)
        self.assertEqual(store.one("SELECT count(*) FROM audit WHERE event='PERSONAL_SOURCE_MEDIA_ATTACHED'")[0],1)
        self.assertEqual(store.one('SELECT count(*) FROM performance_units')[0],0)

    def test_completed_media_advances_the_old_wait_state_without_repeating_ack(self):
        store=self.f.store;task=store.one('SELECT * FROM collector_answer_tasks')
        before=dict(store.one('SELECT * FROM outbox'))
        store.execute("UPDATE collector_answer_tasks SET state='WAITING_MEDIA',reason='NATIVE_CACHE_NOT_READY' WHERE id=?",(task['id'],))
        dispatcher=CollectorDispatcher(self.f.raw,store,processing_mode='CASE_RESOLUTION')
        dispatcher.refresh_received_media(task['id']);dispatcher.refresh_received_media(task['id'])
        self.assertEqual(tuple(store.one('SELECT state,reason FROM collector_answer_tasks WHERE id=?',(task['id'],))),('ACK_QUEUED',None))
        self.assertEqual(dict(store.one('SELECT * FROM outbox')),before)
        self.assertEqual(store.one("SELECT count(*) FROM audit WHERE event='PERSONAL_SOURCE_MEDIA_READY'")[0],1)

    def test_changed_file_or_wrong_source_receipt_is_rejected(self):
        self.assertIsNotNone(client_attachment(self.f.raw,self.source))
        self.proof['message_id']='other-student-image'
        self.file.with_suffix('.source.json').write_text(json.dumps(self.proof),encoding='utf-8')
        with self.assertRaises(ValueError):client_attachment(self.f.raw,self.source)
        self.proof['message_id']=self.image.message_id
        self.file.with_suffix('.source.json').write_text(json.dumps(self.proof),encoding='utf-8')
        self.file.write_bytes(b'changed')
        with self.assertRaises(ValueError):client_attachment(self.f.raw,self.source)

    def test_active_desktop_defers_without_input_model_or_spending_an_attempt(self):
        with self.f.raw.connect() as db:db.execute("UPDATE message_media SET status='PENDING'")
        nav=self.f.root/'data/private/personal-wechat-navigation.local.json'
        nav.write_text(json.dumps({'groups':{'English答疑1群':{'reviewed':True}}}),encoding='utf-8')
        with patch('helpdesk.personal_media.desktop_idle_seconds',return_value=1), \
                patch('helpdesk.personal_media._read_original_archive',return_value=None), \
                patch('helpdesk.personal_wechat_navigation.open_personal_chat') as desktop:
            with self.assertRaisesRegex(ValueError,'FOCUS_REQUIRED'):
                acquire_source_image(self.f.root,{'source':{'replica_config':str(self.config_path)}},self.image.message_id,Mock())
            desktop.assert_not_called()
        with self.f.raw.connect() as db:self.assertEqual(db.execute('SELECT attempts FROM message_media').fetchone()[0],0)

    def _unknown_picture(self,*,interrupted):
        with self.f.raw.connect() as db:db.execute("UPDATE message_media SET status='PENDING'")
        nav=self.f.root/'data/private/personal-wechat-navigation.local.json'
        nav.write_text(json.dumps({'groups':{'English答疑1群':{'reviewed':True}},
            'history':{'view_box':[0,0,400,400]}}),encoding='utf-8')
        panel=self.private/'panel.png';Image.new('RGB',(400,400),'white').save(panel)
        observed={'chat_verified':True,'window':dict(left=100,top=100,width=800,height=800),
            'chat_panel':dict(path=str(panel),sha256=sha256(panel.read_bytes()).hexdigest(),window_box=[0,0,400,400])}
        with patch('helpdesk.personal_media.desktop_idle_seconds',side_effect=[20,0]) as idle, \
                patch('helpdesk.personal_media.desktop_input_tick',side_effect=[123,123,124] if interrupted else [123]*4), \
                patch('helpdesk.personal_media._read_original_archive',return_value=None), \
                patch('helpdesk.luna_navigation.suggest',return_value=dict(action='OPEN_ORIGINAL_IMAGE',loc=[300,300])) as model, \
                patch('helpdesk.personal_wechat_navigation.open_personal_chat',side_effect=[observed,{'saved_image':{'status':'CLIENT_IMAGE_SAVED'}}]) as desktop:
            if interrupted:
                with self.assertRaisesRegex(ValueError,'FOCUS_REQUIRED'):
                    acquire_source_image(self.f.root,{'source':{'replica_config':str(self.config_path)}},self.image.message_id,Mock())
                self.assertEqual(desktop.call_count,1)
            else:
                result=acquire_source_image(self.f.root,{'source':{'replica_config':str(self.config_path)}},self.image.message_id,Mock())
                self.assertEqual(result['status'],'CLIENT_IMAGE_SAVED')
                self.assertTrue(desktop.call_args.kwargs['save_image']);self.assertEqual(desktop.call_count,2)
            model.assert_called_once();idle.assert_called_once()

    def test_own_navigation_input_does_not_block_automatic_image_save(self):
        self._unknown_picture(interrupted=False)

    def test_new_user_input_after_location_model_stops_before_opening_or_saving(self):
        self._unknown_picture(interrupted=True)

    def _extra_message(self,words,sequence,*,image=False):
        from helpdesk.message_sources import MessageBatch,SyncMode
        from helpdesk.personal_wechat_source import digest
        locator=list(self.image.raw_payload['locator']);locator[3]=sequence;locator[5]=sequence;locator[6]=str(sequence)
        key='personal-wechat-local:'+digest(locator)
        message=replace(self.image,message_id=key,source_message_id=key,message_type='image' if image else 'text',
            media_id=key if image else None,normalized_text=words,raw_content=words,
            raw_payload={**self.image.raw_payload,'locator':locator})
        cursor=self.f.raw.get_sync_state('synthetic-personal',SyncMode.LIVE)['cursor']
        self.f.raw.persist_batch('synthetic-personal',SyncMode.LIVE,MessageBatch((message,),str(sequence)),cursor)
        return message

    def test_request_packet_pending_material_and_delivered_history_have_distinct_boundaries(self):
        from helpdesk.personal_answer_intake import request_context,verify_request_context
        from helpdesk.__main__ import demo_question
        from helpdesk.domain import Intent
        from helpdesk.workflow import Workflow
        from tests.test_personal_answer_intake import PersonalAnswerIntakeTests
        self._extra_message('第12题为什么不选B？',2)
        packet=request_context(self.f.raw,self.source)
        dispatcher=CollectorDispatcher(self.f.raw,self.f.store,processing_mode='CASE_RESOLUTION')
        original=self.f.store.one('SELECT id FROM collector_answer_tasks')[0]
        dispatcher.refresh_received_media(original)
        def resolve(task):
            return dispatcher.resolve(task,dispatcher.received_incoming(task,intent=Intent.NEW,verified_question=demo_question(),
                raw_material='Synthetic passage',verified_material='Synthetic passage'),reviewer='fixture',
                rationale='Anonymous, explicit new question',confidence=1)
        resolve(original)
        later=self._extra_message('[图片]',3,image=True)
        # Deterministic synthetic ingestion time; actual source timestamps remain untouched.
        with self.f.raw.connect() as db:
            db.execute("UPDATE messages SET ingested_at='2099-01-01T00:00:00+00:00' WHERE message_id=?",(later.message_id,))
        with self.assertRaisesRegex(ValueError,'NEW_MATERIAL_REQUIRES_REVIEW'):
            verify_request_context(self.f.raw,self.source,packet,business=self.f.store)
        admit_pending(self.f.store,self.f.raw.path,self.f.scope)
        admit_pending(self.f.store,self.f.raw.path,self.f.scope)
        later_task=self.f.store.one('SELECT id FROM collector_answer_tasks WHERE collector_message_id=?',(later.message_id,))[0]
        resolve(later_task)
        verify_request_context(self.f.raw,self.source,packet,business=self.f.store)
        correction=self._extra_message('更正，原题条件改为另一数值',4)
        with self.f.raw.connect() as db:
            db.execute("UPDATE messages SET ingested_at='2099-01-01T00:00:00+00:00' WHERE message_id=?",(correction.message_id,))
        with self.assertRaisesRegex(ValueError,'NEW_MATERIAL_REQUIRES_REVIEW'):
            verify_request_context(self.f.raw,self.source,packet,business=self.f.store)
        PersonalAnswerIntakeTests.synthetic_ack(Mock(store=self.f.store))
        turn=self.f.store.one('SELECT id FROM turns WHERE message_id=(SELECT business_message_id FROM collector_answer_tasks WHERE id=?)',(original,))[0]
        workflow=Workflow(self.f.store);run=workflow.start(turn)
        snapshot=json.loads(self.f.store.one('SELECT input_json FROM runs WHERE id=?',(run,))[0])
        output=workflow.generation_adapter.generate(snapshot)
        output['uploads_confirmed']=True  # Anonymous upload fixture, no external browser.
        generated=workflow.finish(run,output)
        self.assertEqual(generated['state'],'GENERATED',generated)
        # Anonymous fixture only: record an actual-delivery-shaped check via the existing method.
        ack=self.f.store.one('SELECT * FROM outbox WHERE id=?',(generated['outbox_id'],))
        binding=self.f.store.one('SELECT * FROM bindings WHERE id=?',(ack['binding_id'],))
        from helpdesk.storage import now
        from helpdesk.manual_delivery import ManualDeliveries
        with self.f.store.transaction():self.f.store.execute('UPDATE outbox SET simulated=0 WHERE id=?',(ack['id'],))
        partial=ManualDeliveries(self.f.store).register(ack['id'],question_version=ack['question_version'],
            context_revision=ack['context_revision'],reviewer='fixture',verification_evidence='Anonymous partial only',
            delivered_at=now(),content='Only part one of the synthetic explanation.',part_number=1,total_parts=2,_defer_counting=True)
        self.assertEqual(partial['state'],'PARTIAL_DELIVERY')
        with self.assertRaisesRegex(ValueError,'NEW_MATERIAL_REQUIRES_REVIEW'):
            verify_request_context(self.f.raw,self.source,packet,business=self.f.store)
        with self.f.store.transaction():
            Workflow(self.f.store)._record_check(ack,dict(confirmed=True,simulated=False,confirmed_at=now(),
                body_hash=sha256(ack['body'].encode()).hexdigest(),outbox_id=ack['id'],binding_id=binding['id'],
                group_key=binding['group_key'],student_key=binding['student_key'],verification_method='ANONYMOUS_FIXTURE'),simulated=False)
        verify_request_context(self.f.raw,self.source,packet,business=self.f.store)
        packet['messages'][0]['text']='tampered'
        with self.assertRaisesRegex(ValueError,'CONTEXT_CHANGED'):
            verify_request_context(self.f.raw,self.source,packet,business=self.f.store)

    def test_source_reader_failure_never_falls_back_to_an_unverified_account_gui(self):
        with self.f.raw.connect() as db:db.execute("UPDATE message_media SET status='PENDING'")
        python=self.private/'venv/Scripts/python.exe';python.parent.mkdir(parents=True);python.touch()
        with patch('helpdesk.personal_media.subprocess.run',return_value=Mock(returncode=2)), \
                patch('helpdesk.personal_wechat_navigation.open_personal_chat') as desktop:
            with self.assertRaisesRegex(ValueError,'SOURCE_READER_NOT_VERIFIED'):
                acquire_source_image(self.f.root,{'source':{'replica_config':str(self.config_path)}},self.image.message_id,Mock())
            desktop.assert_not_called()

    def test_saving_uses_one_client_button_and_preserves_raw_message_without_claiming_original(self):
        with self.f.raw.connect() as db:db.execute("UPDATE message_media SET status='PENDING'")
        image=Image.new('RGB',(200,100),'grey');box=[50,10,70,30]
        controls=dict(reviewed=True,window_size=[200,100],save=dict(box=box,marker_box=box,
            point=[60,20],marker_hash=pixel_hash(image,box)))
        native=Mock();viewer=dict(handle=2,left=100,top=100,width=200,height=100)
        evidence=dict(image_key=self.image.message_id.split(':')[1],image_viewer={'window':viewer},image_before={'sha256':'synthetic'})
        def save(args,**kwargs):
            dest=Path(args[args.index('-Destination')+1])
            self.assertEqual(dest.parent,self.private/'attachments')
            Image.new('RGB',(1000,1500),'white').save(dest)
            return Mock(returncode=0)
        with patch('helpdesk.personal_media.subprocess.run',side_effect=save) as helper:
            result=save_viewer_image(native,self.config,'English答疑1群',{},controls,{'handle':1},viewer,image,evidence,self.f.root)
            self.assertEqual(result['status'],'CLIENT_IMAGE_SAVED')
            self.assertFalse(result['original_archive_verified']);helper.assert_called_once()
            self.assertEqual(save_viewer_image(native,self.config,'English答疑1群',{},controls,
                {'handle':1},viewer,image,evidence,self.f.root)['status'],'CLIENT_IMAGE_ALREADY_SAVED')
            helper.assert_called_once()
        native.call.assert_called_once_with('Click',{'loc':[160,120]})
        self.assertEqual(dict(self.f.raw.get_message(self.image.message_id)),self.source)

    def test_zoom_control_cannot_be_used_as_proof_of_original_download(self):
        with self.f.raw.connect() as db:db.execute("UPDATE message_media SET status='PENDING'")
        image=Image.new('RGB',(200,100),'grey');box=[50,10,70,30]
        controls=dict(reviewed=True,window_size=[200,100],save=dict(box=box,point=[60,20],marker_hash=pixel_hash(image,box)),
            original={'label':'图片原始大小'})
        native=Mock();viewer=dict(handle=2,left=0,top=0,width=200,height=100)
        evidence=dict(image_key=self.image.message_id.split(':')[1],image_viewer={},image_before={})
        with self.assertRaisesRegex(ValueError,'ORIGINAL_DOWNLOAD_CONTROL_NOT_REVIEWED'):
            save_viewer_image(native,self.config,'English答疑1群',{},controls,{'handle':1},viewer,image,evidence,self.f.root)
        native.call.assert_not_called()

    def test_client_export_flows_through_existing_understanding_and_draft_queue(self):
        from contextlib import ExitStack
        from helpdesk.personal_answer_intake import resolve_next
        from helpdesk.source_question_tasks import SourceQuestionTasks
        from tests.test_personal_answer_intake import PersonalAnswerIntakeTests
        from helpdesk.message_sources import MessageBatch,SyncMode
        from helpdesk.personal_wechat_source import digest
        locator=list(self.image.raw_payload['locator']);locator[3]=2;locator[4]=1;locator[5]=2;locator[6]='2'
        text_id='personal-wechat-local:'+digest(locator)
        words='第28题为什么不选B？'
        comment=replace(self.image,message_id=text_id,source_message_id=text_id,message_type='text',media_id=None,
            normalized_text='student:\n'+words,raw_content='student:\n'+words,
            raw_payload={**self.image.raw_payload,'locator':locator})
        self.f.raw.persist_batch('synthetic-personal',SyncMode.LIVE,MessageBatch((comment,),'2'),'1')
        # Fixture-only receipt. No real account, browser call or delivery.
        holder=Mock(store=self.f.store);PersonalAnswerIntakeTests.synthetic_ack(holder)
        task=self.f.store.one('SELECT id FROM collector_answer_tasks')[0]
        response=dict(request_id=task+'-intake',state='CLEAR',basis='Synthetic clear fixture',
            intent='NEW',question_type='阅读理解',single_question=True,number='28',
            passage='John went home.',stem='Why did John go home?',options=dict(A='To look after his mother.',
            B='To travel.',C='To study.',D='To shop.'),unclear_fields=[])
        browser=Mock();browser.submit.return_value={'text':json.dumps(response)}
        config={'collector':{'database':str(self.f.raw.path)},'source':{'replica_config':str(self.config_path)}}
        from helpdesk.zyb_search import ZybConfig
        with patch('helpdesk.personal_wechat_navigation.open_personal_chat',side_effect=AssertionError('Cached export must not touch desktop')), \
                patch('helpdesk.student_intent.classify',return_value=dict(category=1,intent='NEW',input_sha256='synthetic-intent')), \
                patch('helpdesk.zyb_search.ZybConfig.load',return_value=ZybConfig()):
            decision=resolve_next(self.f.store,config,{'space_id':7},'阅读理解',self.f.root,lambda:None,
                browser_factory=Mock(return_value=browser))
        self.assertEqual(decision['state'],'CONFIRMED');browser.submit.assert_called_once()
        self.assertIn(words,browser.submit.call_args.args[2])
        course=self.f.root/'synthetic-course.md';course.write_text('# Course fixture',encoding='utf-8')
        manifest_path=self.f.root/'synthetic-manifest.json';manifest_path.write_text('{}',encoding='utf-8')
        manifest=dict(question_type='阅读理解',answer_generation_allowed_by_course=True,
            workflow_teaching_paths=[str(course)],files=[dict(snapshot_path=str(course),
            snapshot_sha256=sha256(course.read_bytes()).hexdigest())],reviewed_policy_id='synthetic-fixture')
        with ExitStack() as mocks:
            for name in ('helpdesk.operator_tasks.verify_bundle','helpdesk.workflow.verify_bundle',
                         'helpdesk.automatic_preparation.verify_bundle','helpdesk.teaching_bundle.verify_bundle'):
                mocks.enter_context(patch(name,return_value=manifest))
            admitted=SourceQuestionTasks(self.f.store).admit_confirmed_semantic(self.f.raw,decision['decision_id'],
                manifest_path,ego_space=7)
        self.assertEqual(admitted['auto_queue']['phase'],'WAITING_DESKTOP_EXECUTOR')
        snapshot=json.loads(self.f.store.one('SELECT input_json FROM runs WHERE id=?',(admitted['run_id'],))[0])
        self.assertEqual(snapshot['source_clarity_review']['student_request_context'][0]['text'],words)
        self.assertEqual(self.f.store.one("SELECT count(*) FROM outbox WHERE purpose!='ACK'")[0],0)
        self.assertEqual(self.f.store.one('SELECT confirmed_quantity FROM performance_units')[0],0)
        current=self.f.raw.get_message(self.image.message_id)
        self.assertEqual(source_digest(current),source_digest(self.source))
        self.assertEqual(current['sent_at_utc'],self.source['sent_at_utc'])
        self.assertIsNone(current['local_media_path'])
        with self.f.raw.connect() as db:
            db.execute("UPDATE messages SET normalized_text='changed' WHERE message_id=?",(text_id,))
        from helpdesk.source_question_tasks import validate_reviewed_source_task
        with self.assertRaisesRegex(ValueError,'SOURCE_REQUEST_CONTEXT_CHANGED'):
            validate_reviewed_source_task(self.f.store,admitted['id'])
