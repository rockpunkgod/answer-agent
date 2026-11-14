"""Anonymous original queue and synthetic observer; no real browser or sending."""
from hashlib import sha256
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from helpdesk.ego_revision import prepare_unsubmitted_browser_recovery,validate_browser_recovery
from helpdesk.question_matching import begin_ego_attempt,ego_request
from helpdesk.reviewed_question_queue import advance
from helpdesk.storage import encode,now
from tests import test_ego_two_stage_queue as queue_fixtures


class BrowserRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.fx=queue_fixtures.EgoTwoStageQueueTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.fx.admit();self.db=self.fx.db;self.task=self.fx.fx.fx.tasks.get_task(self.fx.fx.task['id'])
        self.parent=self.task['run_id']
        snapshot=json.loads(self.db.one('SELECT input_json FROM runs WHERE id=?',(self.parent,))[0])
        self.original=self.fx.runtime._matching_input(self.db,snapshot)
        self.root=Path(self.task['evidence_dir']);self.root.mkdir(parents=True,exist_ok=True)
        request=begin_ego_attempt(self.db,self.original,self.root/(self.parent+'-match.answer.json'))['request']
        self.state=self.root/(self.parent+'-match.state.json')
        self.state.write_text(encode(dict(phase='PREPARING',fingerprint=sha256(json.dumps(
            request,sort_keys=True,ensure_ascii=False).encode()).hexdigest())),encoding='utf8')
        self.db.execute("UPDATE reviewed_question_queue SET phase='EXECUTION_UNCERTAIN' WHERE task_id=?",(self.task['id'],))
        self.db.execute('INSERT INTO reviewed_question_attempts VALUES(?,?,?,?,?,?,?,?)',
            ('original-attempt',self.task['id'],'MATCHING','LUNA','UNCERTAIN',now(),now(),'anonymous pre-submit stop'))
        for target,value in [('helpdesk.ego_browser.page_control_directory',self.root/'controls'),
                             ('helpdesk.ego_browser.ego_executable',self.root/'anonymous-ego.exe')]:
            p=patch(target,return_value=value);p.start();self.addCleanup(p.stop)
        self.observed=dict(original_space_id=1,original_space_absent=True,space_id=8,page='p1',
            name='anonymous fixture',url='https://chat.deepseek.com/',observed_at=now(),
            observed=dict(editors=1,editor_text='',answers=0),input_performed=False,send_performed=False)
        p=patch('helpdesk.ego_revision._observe_browser_replacement',side_effect=lambda *args:self.observed)
        self.runner=p.start();self.addCleanup(p.stop)

    def repair(self):
        return prepare_unsubmitted_browser_recovery(self.db,self.parent,space_id=8)

    def test_repair_preserves_original_input_attempts_and_does_not_submit_or_count(self):
        old=self.db.one('SELECT input_json FROM runs WHERE id=?',(self.parent,))[0]
        outbox=self.db.one('SELECT COUNT(*) FROM outbox')[0];raw=self.state.read_bytes()
        result=self.repair();self.assertEqual(result['state'],'READY_FOR_MATCHING')
        self.assertFalse(result['submission_performed']);self.assertEqual(self.runner.call_count,1)
        parent=self.db.one('SELECT * FROM runs WHERE id=?',(self.parent,))
        self.assertEqual(parent['input_json'],old);self.assertEqual(parent['state'],'CANCELLED')
        child=json.loads(self.db.one('SELECT input_json FROM runs WHERE id=?',(result['run_id'],))[0])
        self.assertEqual(child['ego_browser']['space_id'],8);self.assertEqual(child['session_id'],self.original['session_id'])
        self.assertEqual(self.state.read_bytes(),raw);validate_browser_recovery(self.db,child)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM reviewed_question_attempts')[0],1)
        self.assertEqual(advance(self.db,self.task['id'])['phase'],'READY_FOR_MATCHING')
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM outbox')[0],outbox)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM performance_units')[0],0)
        self.assertEqual(self.fx.calls,[])
        with self.assertRaisesRegex(ValueError,'FIRST_MATCH_REQUIRED'):
            prepare_unsubmitted_browser_recovery(self.db,result['run_id'],space_id=9)

    def test_submitted_intent_captured_extra_fields_and_changed_fingerprint_cannot_repair(self):
        original=self.state.read_bytes()
        for change in ({'phase':'SUBMISSION_INTENT'},{'phase':'SUBMITTED'},{'phase':'CAPTURED'},
                       {'submission_attempted':True},{'fingerprint':'0'*64}):
            state=json.loads(original);state.update(change);self.state.write_text(encode(state),encoding='utf8')
            with self.subTest(change=change),self.assertRaisesRegex(ValueError,'CANNOT_BE_REPLAYED'):
                self.repair()
            self.assertEqual(self.db.one('SELECT state FROM runs WHERE id=?',(self.parent,))[0],'RUNNING')
        self.assertEqual(self.runner.call_count,0)

    def test_missing_journal_is_not_non_submission_evidence(self):
        self.state.unlink()
        with self.assertRaises(FileNotFoundError):self.repair()
        self.assertEqual(self.runner.call_count,0)

    def test_observer_failure_or_nonempty_or_wrong_space_rolls_back(self):
        for key,value in [('original_space_absent',False),('space_id',9),('send_performed',True),
                          ('observed',dict(editors=1,editor_text='occupied',answers=0))]:
            original=dict(self.observed);self.observed[key]=value
            with self.subTest(key=key),self.assertRaisesRegex(ValueError,'PROOF_CHANGED'):self.repair()
            self.observed=original
            self.assertEqual(self.db.one('SELECT COUNT(*) FROM runs')[0],1)
            self.assertEqual(self.db.one('SELECT state FROM runs')[0],'RUNNING')

    def test_source_change_and_pause_stop_without_replacement_run(self):
        self.db.execute("UPDATE settings SET value='true' WHERE key='stop_requested'")
        with self.assertRaisesRegex(ValueError,'STOPPED'):self.repair()
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM runs')[0],1)
        self.assertEqual(self.runner.call_count,0)
        self.db.execute("UPDATE settings SET value='false' WHERE key='stop_requested'")
        self.db.execute('UPDATE questions SET context_revision=context_revision+1')
        with self.assertRaises(ValueError):self.repair()
        self.assertEqual(self.runner.call_count,0)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM runs')[0],1)

    def test_frozen_proof_and_parent_input_are_revalidated(self):
        result=self.repair();child=json.loads(self.db.one('SELECT input_json FROM runs WHERE id=?',(result['run_id'],))[0])
        proof=Path(child['ego_browser_recovery']['proof_path']);raw=proof.read_bytes();proof.write_text('{}',encoding='utf8')
        with self.assertRaisesRegex(ValueError,'PROOF_CHANGED'):validate_browser_recovery(self.db,child)
        proof.write_bytes(raw)
        self.db.execute("UPDATE runs SET input_json='{}' WHERE id=?",(self.parent,))
        with self.assertRaisesRegex(ValueError,'PARENT_CHANGED'):validate_browser_recovery(self.db,child)


if __name__=='__main__':unittest.main()
