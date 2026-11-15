"""Original SQLite/queue with synthetic webpage receipts; no live acceptance."""
from hashlib import sha256
import json
from pathlib import Path
from unittest.mock import patch
import unittest

from helpdesk.ego_generation import EgoDeepSeekGenerator,run_existing
from helpdesk.ego_revision import prepare_captured_draft_review,captured_draft_review,DRAFT_REUSED
from helpdesk.reviewed_question_queue import advance,prepare_queued_revision
from helpdesk.storage import encode,now
from helpdesk.workflow import Workflow
from tests import test_ego_two_stage_queue as fixtures


class CapturedDraftReviewTests(unittest.TestCase):
    def setUp(self):
        self.fx=fixtures.EgoTwoStageQueueTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.db=self.fx.db;self.fx.admit();self.fx.runtime.tick()
        task=self.fx.fx.fx.tasks.get_task(self.fx.fx.task['id']);self.parent=task['run_id']
        snapshot=json.loads(self.db.one('SELECT input_json FROM runs WHERE id=?',(self.parent,))[0])
        generator=EgoDeepSeekGenerator(1,task['evidence_dir'],policy='MATCH_THEN_TEACH')
        result=generator.generate(snapshot);self.body=result['text'];result['error']='ANSWER_DRAFT_CHECK_REQUIRES_REVIEW'
        self.assertEqual(Workflow(self.db).finish(self.parent,result)['state'],'REJECTED')
        check=dict(status='REVIEW_REQUIRED',exit_code=1,draft_sha256=sha256(self.body.encode()).hexdigest(),
            output=dict(automatic_flags=[dict(code='source_position_cue',message='Quote style fixture',excerpt=self.body)]))
        self.db.execute('INSERT INTO audit(run_id,event,details,created_at) VALUES(?,?,?,?)',
            (self.parent,'TEACHING_DRAFT_CHECKED',encode(check),now()))
        queue=prepare_queued_revision(self.db,task['id']);self.child=queue['run_id'];self.task_id=task['id']
        def pre_call_stop(**kwargs):raise ValueError('EGO_FROZEN_BROWSER_CHANGED')
        self.assertEqual(advance(self.db,self.task_id,executor='LUNA',generator=pre_call_stop)['phase'],'EXECUTION_UNCERTAIN')
        self.db.execute("INSERT INTO settings(key,value) VALUES('lesson_check_policy','SOURCE_ANSWER_MODULE_V1')")
        self.snapshot=json.loads(self.db.one('SELECT input_json FROM runs WHERE id=?',(self.child,))[0])
        self.root=Path(self.snapshot['ego_browser']['evidence_dir']);self.submissions=[];self.pass_quality=True;self.timeout_after_capture=False
        self.space_id=8;self.page='p1';self.space_name=None
        p=patch('helpdesk.ego_generation.EgoDeepSeek',return_value=self);p.start();self.addCleanup(p.stop)

    def submit(self,request_id,url,prompt,*,attachments,capture_only,new_session=False):
        path=self.root/(request_id+'.answer.json')
        if path.is_file():return json.loads(path.read_text('utf8'))
        self.submissions.append(dict(id=request_id,prompt=prompt,files=list(attachments),new_session=new_session))
        files=[dict(path=str(p),name=p.name,sha256=sha256(p.read_bytes()).hexdigest()) for p in attachments]
        request=dict(space_id=8,page='p1',session_url=url,prompt=prompt,files=files,response_token=None,new_session=True)
        quality=dict(source_aligned=self.pass_quality,answer_correct=True,module_consistent=True,
            issues=[] if self.pass_quality else ['Synthetic substantive source issue'],basis='Synthetic source evidence, not real acceptance')
        capture=dict(adapter='EGO_LITE',space_id=8,page='p1',session_url='https://chat.deepseek.com/a/chat/s/recovered-quality',
            complete=True,text=json.dumps(quality),raw_markdown=json.dumps(quality),upload_manifest=files,
            completion_evidence='NEW_ASSISTANT_AND_READ_ALOUD_CONTROL')
        raw=encode(capture).encode();path.write_bytes(raw)
        state=dict(phase='CAPTURED',fingerprint=sha256(json.dumps(request,sort_keys=True,ensure_ascii=False).encode()).hexdigest(),
            output_sha256=sha256(raw).hexdigest(),resolved_session_url=capture['session_url'])
        (self.root/(request_id+'.state.json')).write_text(encode(state),encoding='utf8')
        if self.timeout_after_capture:
            self.timeout_after_capture=False;raise TimeoutError('synthetic observation timeout after completion')
        return capture

    def prepare(self):return prepare_captured_draft_review(self.db,self.child,space_id=8)

    def finish(self):return run_existing(self.db,self.child,1,self.root)

    def test_only_quality_is_called_and_exact_old_answer_enters_original_outbox(self):
        old=self.db.one('SELECT input_json FROM runs WHERE id=?',(self.child,))[0]
        self.prepare();self.prepare();result=self.finish()
        self.assertEqual(result['state'],'GENERATED',result)
        self.assertEqual(len(self.submissions),1);self.assertTrue(self.submissions[0]['id'].endswith('-quality'))
        self.assertTrue(self.submissions[0]['new_session']);self.assertIn(self.body,self.submissions[0]['prompt'])
        self.assertEqual(self.submissions[0]['files'],[Path(i['path']) for i in captured_draft_review(self.db,self.snapshot)[0]['files']])
        answer=self.db.one("SELECT * FROM outbox WHERE purpose='ANSWER'");self.assertEqual(answer['body'],self.body)
        self.assertEqual(answer['state'],'PENDING');self.assertEqual(answer['run_id'],self.child)
        self.assertEqual(self.db.one('SELECT input_json FROM runs WHERE id=?',(self.child,))[0],old)
        self.assertEqual(self.db.one('SELECT state FROM runs WHERE id=?',(self.parent,))[0],'REJECTED')
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM audit WHERE run_id=? AND event='EGO_TEACH_CAPTURED'",(self.child,))[0],0)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM audit WHERE run_id=? AND event=?',(self.child,DRAFT_REUSED))[0],1)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM performance_units')[0],0)
        self.finish();self.assertEqual(len(self.submissions),1)

    def test_substantive_review_failure_never_creates_an_outbox(self):
        self.prepare();self.pass_quality=False
        result=self.finish();self.assertEqual(result['state'],'REJECTED')
        self.assertEqual(self.db.one('SELECT error FROM runs WHERE id=?',(self.child,))[0],'ANSWER_QUALITY_REQUIRES_REVIEW')
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM outbox WHERE purpose='ANSWER'")[0],0)

    def test_capture_only_never_starts_a_missing_quality_request(self):
        self.prepare()
        with self.assertRaisesRegex(ValueError,'PRIOR_SUBMITTED_REQUEST_REQUIRED'):
            run_existing(self.db,self.child,1,self.root,capture_only=True)
        self.assertEqual(self.submissions,[])
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM audit WHERE run_id=? AND event='ANSWER_CALL_STARTED'",(self.child,))[0],0)

    def test_prior_native_call_or_submission_journal_cannot_be_replayed(self):
        state=self.root/(self.child+'-teach.state.json');state.write_text('{"phase":"SUBMISSION_INTENT"}',encoding='utf8')
        with self.assertRaisesRegex(ValueError,'NEVER_CALLED'):self.prepare()
        state.unlink()
        from helpdesk.call_costs import start_call
        start_call(self.db,self.child,'DEEPSEEK_TEACH','EGO_LITE_DEEPSEEK',self.child+'-teach',self.child+'-teach')
        with self.assertRaisesRegex(ValueError,'NEVER_CALLED'):self.prepare()
        self.assertEqual(self.submissions,[])

    def test_capture_change_and_version_change_stop_before_model(self):
        self.prepare();capture=self.root/(self.parent+'-teach.answer.json');raw=capture.read_bytes();capture.write_text('{}',encoding='utf8')
        with self.assertRaises(ValueError):self.finish()
        capture.write_bytes(raw);self.db.execute('UPDATE questions SET context_revision=context_revision+1')
        with self.assertRaises(ValueError):self.finish()
        self.assertEqual(self.submissions,[])

    def test_unknown_quality_observation_recovers_same_capture_without_another_submit(self):
        self.prepare();self.timeout_after_capture=True
        with self.assertRaises(TimeoutError):self.finish()
        result=self.finish();self.assertEqual(result['state'],'GENERATED',result)
        self.assertEqual(len(self.submissions),1)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM audit WHERE run_id=? AND event='ANSWER_EGO_CALL_RECOVERED'",(self.child,))[0],1)

    def test_restart_after_capture_continues_original_queue_without_teach_submission(self):
        self.prepare()
        with patch('helpdesk.workflow.Workflow.finish',side_effect=SystemExit('synthetic restart')):
            with self.assertRaises(SystemExit):self.finish()
        result=advance(self.db,self.task_id)
        self.assertEqual(result['phase'],'GENERATED',result);self.assertEqual(len(self.submissions),1)


if __name__=='__main__':unittest.main()
