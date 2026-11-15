from contextlib import closing
from dataclasses import replace
from datetime import datetime,timezone,timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from helpdesk.collector_storage import CollectorStore
from helpdesk.collector_dispatch import CollectorDispatcher
from helpdesk.message_sources import NormalizedMessage,MessageBatch,SyncMode,normalize_sent_time
from helpdesk.personal_wechat_source import digest
from helpdesk.personal_automation import admit_pending
from helpdesk.storage import Store
from helpdesk.delivery_tasks import collector_ack_validator


class PersonalAutomationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.raw=CollectorStore(self.root/'raw.db')
        self.store=Store(self.root/'business.db');self.addCleanup(self.store.close)
        self.scope={'account_id':'account','rooms':{'room@chatroom':'English答疑1群'},
                    'activated_at':(datetime.now(timezone.utc)-timedelta(minutes=1)).isoformat(),
                    'reviewer':'test-local-operator','evidence':'synthetic explicit same-name routing authorization'}
        utc,local=normalize_sent_time(datetime.now(timezone.utc).isoformat())
        locator=['account','room@chatroom','message_0.db',1,3,1,'1']
        self.message=NormalizedMessage(source_type='personal_wechat_local',source_message_id='synthetic-question',
            message_id='personal-wechat-local:'+digest(locator),room_id='personal-wechat-room:'+digest(['account','room@chatroom']),
            room_name='English答疑1群',sender_id='personal-wechat-sender:'+digest(['account','student']),
            sender_display_name='学生甲',message_type='image',raw_content='[图片]',normalized_text='[图片]',
            sent_at_raw=utc,sent_at_utc=utc,sent_at_local=local,raw_payload={'account_id':'account',
                'room_username':'room@chatroom','sender_username':'student','identity_verified':True,
                'is_self':False,'production_use_allowed':False,'automatic_reply_allowed':False,'locator':locator})

    def save(self,message=None,mode=SyncMode.LIVE):
        self.raw.persist_batch('synthetic-personal',mode,MessageBatch((message or self.message,),'1'),None)

    def test_fresh_scope_creates_one_existing_ack_receipt_without_raw_flag_rewrite(self):
        self.save()
        first=admit_pending(self.store,self.raw.path,self.scope)
        second=admit_pending(self.store,self.raw.path,self.scope)
        self.assertEqual(first['queued'],1);self.assertEqual(second['queued'],0)
        outbox=self.store.one('SELECT * FROM outbox')
        self.assertEqual(outbox['body'],'收到');self.assertEqual(outbox['purpose'],'ACK')
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM outbox')[0],1)
        self.assertTrue(collector_ack_validator(self.raw)(self.store,outbox))
        saved=self.raw.get_message(self.message.message_id)
        self.assertFalse(json.loads(saved['raw_payload'])['production_use_allowed'])
        evidence=json.loads(self.store.one('SELECT source_time_evidence FROM messages')[0])
        self.assertFalse(evidence['evidence']['is_test_data'])

    def test_ack_admission_does_not_wait_for_original_image_reader(self):
        self.save()
        with patch('helpdesk.personal_media._read_original_archive',side_effect=AssertionError('ACK cannot wait for media')) as reader:
            result=admit_pending(self.store,self.raw.path,self.scope,replica_config='unused-by-ack')
        self.assertEqual(result['queued'],1);reader.assert_not_called()
        self.assertEqual(self.store.one('SELECT purpose,state FROM outbox')[0],'ACK')

    def test_old_or_backfill_source_never_creates_an_ack(self):
        utc,local=normalize_sent_time((datetime.now(timezone.utc)-timedelta(days=1)).isoformat())
        self.save(replace(self.message,sent_at_utc=utc,sent_at_local=local))
        self.assertEqual(admit_pending(self.store,self.raw.path,self.scope)['queued'],0)
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM outbox')[0],0)

    def test_prototype_still_cannot_reply_without_explicit_scope_admission(self):
        self.save()
        dispatcher=CollectorDispatcher(self.raw,self.store)
        dispatcher.enqueue(self.message,SyncMode.LIVE)
        self.assertEqual(self.store.one('SELECT reason FROM collector_answer_tasks')[0],'PERSONAL_WECHAT_READ_ONLY_PROTOTYPE')
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM outbox')[0],0)

    def test_original_changed_after_admission_blocks_sender(self):
        self.save();admit_pending(self.store,self.raw.path,self.scope)
        outbox=self.store.one('SELECT * FROM outbox')
        with self.raw.connect() as db:
            db.execute("UPDATE messages SET normalized_text='changed' WHERE message_id=?",(self.message.message_id,))
        with self.assertRaises(ValueError):collector_ack_validator(self.raw)(self.store,outbox)

    def test_external_teacher_account_is_not_bound_or_queued_even_without_teacher_display_name(self):
        message=replace(self.message,raw_payload={**self.message.raw_payload,'sender_username':'staff@openim'},
                        sender_display_name='张某')
        self.save(message)
        self.assertEqual(admit_pending(self.store,self.raw.path,self.scope)['queued'],0)
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM bindings')[0],0)
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM outbox')[0],0)

    def test_non_questions_do_not_starve_later_questions_in_subsequent_pages(self):
        chatter=tuple(replace(self.message,message_id='ignored-'+str(i),source_message_id='chatter-'+str(i),
            message_type='text',raw_content='谢谢',normalized_text='谢谢') for i in range(100))
        self.raw.persist_batch('synthetic-personal',SyncMode.LIVE,MessageBatch(chatter+(self.message,),'1'),None)
        self.assertEqual(admit_pending(self.store,self.raw.path,self.scope)['ignored'],100)
        self.assertEqual(admit_pending(self.store,self.raw.path,self.scope)['queued'],1)
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM outbox')[0],1)

    def test_numbered_explanations_and_followup_questions_are_detected_without_an_llm(self):
        for text in ('这个第57题有and，我不理解填非谓语有什么问题',
                     '然后61题的if怎么可能填得出来？',
                     '还有这个60题，我认为应该是介词后加which的情况',
                     '找到与主旨重合的点，这就叫闭环吗','还是不懂','没看懂，怎么定位？'):
            with self.subTest(text=text):
                message=replace(self.message,message_type='text',raw_content=text,normalized_text=text)
                self.assertTrue(CollectorDispatcher._question_request(message))
        for text in ('谢谢老师','这个是我的答案','56. Celebration\n57. was using','@老师','第60题已明白，谢谢'):
            with self.subTest(text=text):
                message=replace(self.message,message_type='text',raw_content=text,normalized_text=text)
                self.assertFalse(CollectorDispatcher._question_request(message))
