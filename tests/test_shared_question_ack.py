"""Anonymous SQLite sources and synthetic receipts, never a real desktop."""
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from helpdesk.collector_dispatch import CollectorDispatcher, shared_ack, SHARED_ACK
from helpdesk.domain import Intent
from helpdesk.message_sla import message_sla
from helpdesk.workflow import Workflow
from tests import test_collector_integration as fixtures


class SharedQuestionAckTests(unittest.TestCase):
    def setUp(self):
        self.f=fixtures.CollectorIntegrationTests()
        self.f.setUp(); self.addCleanup(self.f.tearDown)
        self.db=self.f.business
        _, task=self.f.ingest('first')
        self.first=self.f.resolve(task,self.f.decision())
        self.primary=self.db.one("SELECT * FROM outbox WHERE message_id=? AND purpose='ACK'",(self.first.message_id,))

    def follow(self, source='follow', intent=Intent.FOLLOWUP, **fields):
        _,task=self.f.ingest(source,'2026-09-30T23:00:00+08:00',text='为什么不选B？')
        decision=replace(self.f.decision(intent,
            **({'question_id':self.first.question_id} if intent!=Intent.NEW else {})),**fields)
        return task,self.f.resolve(task,decision)

    def receipt(self, *, simulated=False, sent='2026-09-30T23:06:00+08:00'):
        proof=dict(confirmed=True,simulated=simulated,confirmed_at=sent,
            body_hash=sha256('收到'.encode()).hexdigest(),outbox_id=self.primary['id'],
            binding_id=self.f.binding,group_key='room',student_key='student')
        self.db.execute('UPDATE outbox SET simulated=? WHERE id=?',(int(simulated),self.primary['id']))
        Workflow(self.db)._record_check(self.primary,proof,simulated=simulated)

    def test_confirmed_same_question_shares_one_pending_ack_and_preserves_raw_facts(self):
        task,follow=self.follow()
        own=self.db.one("SELECT * FROM outbox WHERE message_id=? AND purpose='ACK'",(follow.message_id,))
        self.assertEqual((own['state'],own['last_error']),('CANCELLED','SHARED_QUESTION_ACK'))
        self.assertEqual(shared_ack(self.db,follow.message_id)['id'],self.primary['id'])
        self.assertEqual(self.db.one("SELECT count(*) FROM outbox WHERE state='PENDING' AND purpose='ACK'")[0],1)
        self.assertEqual(self.db.one('SELECT count(*) FROM messages')[0],2)
        self.assertEqual(self.db.one('SELECT count(*) FROM delivery_checks')[0],0)
        self.assertEqual(self.db.one('SELECT count(*) FROM performance_units')[0],0)
        self.f.resolve(task,self.f.decision(Intent.FOLLOWUP,question_id=self.first.question_id))
        self.assertEqual(self.db.one('SELECT count(*) FROM audit WHERE event=?',(SHARED_ACK,))[0],1)

    def test_shared_ack_gate_and_sla_require_original_actual_receipt(self):
        _,follow=self.follow()
        flow=Workflow(self.db); flow.set_require_ack_before_generation(True)
        with self.assertRaisesRegex(ValueError,'ACK_REQUIRED'):
            flow._require_confirmed_ack(follow.turn_id,require_real=True)
        self.receipt()
        flow._require_confirmed_ack(follow.turn_id,require_real=True)
        metric=next(m for m in message_sla(self.db,as_of='2026-09-30T23:10:00+08:00') if m['message_id']==follow.message_id)
        self.assertEqual(metric['ack_seconds'],360)
        self.assertEqual(metric['ack_sla_status'],'MET')
        self.assertEqual(self.db.one('SELECT count(*) FROM delivery_checks')[0],1)

    def test_unknown_root_never_becomes_second_send_or_confirmed_ack(self):
        _,follow=self.follow()
        self.db.execute("UPDATE outbox SET state='SEND_UNKNOWN' WHERE id=?",(self.primary['id'],))
        flow=Workflow(self.db); flow.set_require_ack_before_generation(True)
        with self.assertRaisesRegex(ValueError,'ACK_REQUIRED'):
            flow._require_confirmed_ack(follow.turn_id,require_real=True)
        metric=next(m for m in message_sla(self.db,as_of='2026-09-30T23:20:00+08:00') if m['message_id']==follow.message_id)
        self.assertEqual(metric['ack_status'],'SEND_UNKNOWN')
        self.assertEqual(metric['ack_sla_status'],'OVERDUE_UNVERIFIED')
        self.assertEqual(self.db.one("SELECT count(*) FROM outbox WHERE state='PENDING'")[0],0)

    def test_new_question_or_already_attempted_root_never_coalesces(self):
        _,other=self.follow('independent',Intent.NEW)
        self.assertIsNone(shared_ack(self.db,other.message_id))
        self.db.execute("UPDATE outbox SET state='SENDING' WHERE id=?",(self.primary['id'],))
        _,follow=self.follow()
        self.assertIsNone(shared_ack(self.db,follow.message_id))
        self.assertEqual(self.db.one("SELECT state FROM outbox WHERE message_id=? AND purpose='ACK'",(follow.message_id,))[0],'PENDING')

    def test_later_source_change_invalidates_shared_ack(self):
        _,follow=self.follow()
        self.receipt()
        with self.f.collector.connect() as c:
            c.execute("UPDATE messages SET raw_content='changed fixture' WHERE source_message_id='follow'")
        with self.assertRaises(ValueError):
            shared_ack(self.db,follow.message_id)
        flow=Workflow(self.db); flow.set_require_ack_before_generation(True)
        with self.assertRaises(ValueError):
            flow._require_confirmed_ack(follow.turn_id,require_real=True)

    def test_simulated_or_before_question_receipt_never_passes_real_gate(self):
        _,follow=self.follow()
        flow=Workflow(self.db); flow.set_require_ack_before_generation(True)
        self.receipt(simulated=True)
        with self.assertRaisesRegex(ValueError,'ACK_REQUIRED'):
            flow._require_confirmed_ack(follow.turn_id,require_real=True)
        self.receipt(sent='2026-09-30T22:59:00+08:00')
        with self.assertRaisesRegex(ValueError,'ACK_REQUIRED'):
            flow._require_confirmed_ack(follow.turn_id,require_real=True)

    def test_supplement_and_later_followup_share_root_without_receipt_chain(self):
        _,supplement=self.follow('supplement',Intent.SUPPLEMENT,
            verified_question=self.f.decision().verified_question)
        _,follow=self.follow()
        self.assertEqual(shared_ack(self.db,supplement.message_id)['id'],self.primary['id'])
        self.assertEqual(shared_ack(self.db,follow.message_id)['id'],self.primary['id'])
        self.assertEqual(self.db.one('SELECT count(*) FROM messages')[0],3)
        self.assertEqual(self.db.one("SELECT count(*) FROM outbox WHERE state='PENDING' AND purpose='ACK'")[0],1)

    def test_fresh_process_reads_same_shared_receipt_without_new_messages_or_sends(self):
        _,follow=self.follow(); self.receipt()
        script='''
import sys
from helpdesk.storage import Store
from helpdesk.collector_dispatch import shared_ack
from helpdesk.message_sla import message_sla
s=Store(sys.argv[1])
try:
    counts=lambda: tuple(s.one('SELECT count(*) FROM '+t)[0] for t in ('messages','outbox','audit','delivery_checks','performance_units'))
    before=counts()
    assert shared_ack(s,sys.argv[2])['id']==sys.argv[3]
    first=message_sla(s,as_of='2026-09-30T23:10:00+08:00')
    assert first==message_sla(s,as_of='2026-09-30T23:10:00+08:00')
    assert next(r for r in first if r['message_id']==sys.argv[2])['ack_seconds']==360
    assert counts()==before
    print('SHARED_ACK_RECOVERED_NO_SEND')
finally:
    s.close()
'''
        result=subprocess.run([sys.executable,'-X','utf8','-B','-c',script,self.db.path,follow.message_id,self.primary['id']],
            cwd=Path(__file__).resolve().parents[1],capture_output=True,text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(result.stdout.strip(),'SHARED_ACK_RECOVERED_NO_SEND')

    def test_restart_after_resolution_before_group_commit_recovers_original_pending_ack(self):
        _,task=self.f.ingest('interrupted','2026-09-30T23:00:00+08:00',text='为什么不选B？')
        decision=self.f.decision(Intent.FOLLOWUP,question_id=self.first.question_id)
        execute=self.db.execute
        def fail_group_commit(sql,parameters=()):
            if sql.startswith('INSERT INTO audit(outbox_id,event,details,created_at)') and parameters[1]==SHARED_ACK:
                raise RuntimeError('Anonymous crash before ACK grouping commit')
            return execute(sql,parameters)
        with patch.object(self.db,'execute',side_effect=fail_group_commit):
            with self.assertRaisesRegex(RuntimeError,'before ACK grouping commit'):
                self.f.resolve(task,decision)
        original=self.db.one('SELECT * FROM collector_answer_tasks WHERE id=?',(task['id'],))
        self.assertEqual(original['state'],'RESOLVED')
        self.assertEqual(self.db.one("SELECT count(*) FROM outbox WHERE purpose='ACK' AND state='PENDING'")[0],2)
        self.assertEqual(self.db.one('SELECT count(*) FROM audit WHERE event=?',(SHARED_ACK,))[0],0)
        script='''
import sys,json
from helpdesk.storage import Store
from helpdesk.collector_storage import CollectorStore
from helpdesk.collector_dispatch import CollectorDispatcher,shared_ack
from helpdesk.service import Incoming
s=Store(sys.argv[1])
try:
    c=CollectorStore(sys.argv[2])
    task=s.one('SELECT * FROM collector_answer_tasks WHERE id=?',(sys.argv[3],))
    decision=Incoming(**json.loads(task['decision_json'])['decision'])
    dispatcher=CollectorDispatcher(c,s,processing_mode='CASE_RESOLUTION')
    outcome=dispatcher.resolve(task['id'],decision,reviewer='anonymous restart',rationale='restore original decision',confidence=1)
    assert outcome.message_id==task['business_message_id']
    assert shared_ack(s,outcome.message_id)['id']==sys.argv[4]
    assert s.one('SELECT count(*) FROM messages')[0]==2
    assert s.one('SELECT count(*) FROM outbox')[0]==2
    assert s.one('SELECT count(*) FROM delivery_checks')[0]==0
    print('INTERRUPTED_ACK_GROUP_RECOVERED_NO_SEND')
finally:
    s.close()
'''
        process=subprocess.run([sys.executable,'-X','utf8','-B','-c',script,self.db.path,
            str(self.f.collector.path),task['id'],self.primary['id']],
            cwd=Path(__file__).resolve().parents[1],capture_output=True,text=True,timeout=15)
        self.assertEqual(process.returncode,0,process.stderr)
        self.assertEqual(process.stdout.strip(),'INTERRUPTED_ACK_GROUP_RECOVERED_NO_SEND')
        self.f.dispatch=CollectorDispatcher(self.f.collector,self.db,processing_mode='CASE_RESOLUTION')
        recovered=self.f.resolve(task,decision)
        self.assertEqual(recovered.message_id,original['business_message_id'])
        self.assertEqual(shared_ack(self.db,recovered.message_id)['id'],self.primary['id'])
        self.assertEqual(self.db.one('SELECT count(*) FROM messages')[0],2)
        self.assertEqual(self.db.one('SELECT count(*) FROM outbox')[0],2)
        self.assertEqual(self.db.one('SELECT count(*) FROM delivery_checks')[0],0)
