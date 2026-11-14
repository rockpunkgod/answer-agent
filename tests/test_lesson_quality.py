"""Anonymous evidence fixtures; these tests are not real browser acceptance."""
from hashlib import sha256
import json
import unittest

from helpdesk import lesson_quality as quality
from helpdesk.ego_capture_text import capture_proof
from helpdesk.lesson_checks import validate_task_checks
from helpdesk.storage import encode
from tests import test_lesson_checks as fixture


class QualityPolicyTests(unittest.TestCase):
    def setUp(self):
        self.fx=fixture.LessonCheckTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.db=self.fx.db
        self.run,self.snapshot=self.fx.start()
        self.body='合成测试讲解。选A。'
        self.directory=self.fx.base/'quality'
        self.directory.mkdir()
        self.snapshot['ego_browser']=dict(evidence_dir=str(self.directory),space_id=1,page='p1')
        self.db.execute("INSERT INTO settings(key,value) VALUES('lesson_check_policy',?)",(quality.POLICY,))
        self.check=dict(stage='DRAFT',binding=self.snapshot['teaching_source_check']['binding'],
            draft_sha256=sha256(self.body.encode()).hexdigest(),status='REVIEW_REQUIRED',exit_code=1,
            output=dict(automatic_flags=[dict(code='source_position_cue',message='quotation style')]))

    def proof(self,**changes):
        result=dict(source_aligned=True,answer_correct=True,module_consistent=True,issues=[],basis='Anonymous source and option agree.')
        result.update(changes)
        request=dict(space_id=1,page='p1',session_url='https://chat.deepseek.com/a/chat/s/anonymous',
            prompt='Anonymous quality fixture',files=[],response_token=None)
        capture=dict(adapter='EGO_LITE',complete=True,space_id=1,page='p1',session_url=request['session_url'],
            upload_manifest=[],completion_evidence='NEW_ASSISTANT_AND_READ_ALOUD_CONTROL',text=encode(result))
        path=self.directory/(self.run+'-quality.answer.json')
        path.write_text(encode(capture),encoding='utf8')
        digest=sha256(path.read_bytes()).hexdigest()
        path.with_name(self.run+'-quality.state.json').write_text(encode(dict(phase='CAPTURED',output_sha256=digest,
            fingerprint=sha256(json.dumps(request,sort_keys=True,ensure_ascii=False).encode()).hexdigest())),encoding='utf8')
        binding={k:self.snapshot[k] for k in ('run_id','case_id','question_id','question_version','context_revision','session_id','binding_id')}
        proof=dict(policy=quality.POLICY,binding=binding,draft_sha256=sha256(self.body.encode()).hexdigest(),
            request=request,capture_path=str(path.resolve()),capture_sha256=digest,result=result,source_proof=capture_proof(path))
        self.db.execute('INSERT INTO audit(run_id,event,details,created_at) VALUES(?,?,?,?)',
            (self.run,quality.RESULT,encode(proof),'2026-01-01T00:00:00+00:00'))
        return path

    def test_format_warning_requires_bound_review_and_survives_send_recheck(self):
        with self.assertRaisesRegex(ValueError,'QUALITY_REVIEW_REQUIRED'):
            quality.assess(self.db,self.snapshot,self.body,self.check)
        path=self.proof()
        receipt=quality.assess(self.db,self.snapshot,self.body,self.check)
        self.assertEqual(receipt['blocking_flags'],[])
        self.assertEqual(receipt['advisory_flags'],self.check['output']['automatic_flags'])
        for event,value in [('TEACHING_DRAFT_CHECKED',self.check),('TEACHING_DRAFT_POLICY_ASSESSED',receipt)]:
            self.db.execute('INSERT INTO audit(run_id,event,details,created_at) VALUES(?,?,?,?)',
                (self.run,event,encode(value),'2026-01-01T00:00:00+00:00'))
        self.assertEqual(validate_task_checks(self.db,self.snapshot,self.body),self.check)
        path.write_text('{}',encoding='utf8')
        with self.assertRaises(ValueError):
            validate_task_checks(self.db,self.snapshot,self.body)

    def test_substantive_and_unknown_flags_still_block_after_positive_review(self):
        self.proof()
        for code in ('source_quote_mismatch','module_scope','option_mismatch','unknown_checker_finding'):
            self.check['output']['automatic_flags']=[dict(code=code)]
            self.assertTrue(quality.assess(self.db,self.snapshot,self.body,self.check)['blocking_flags'])

    def test_negative_or_incomplete_model_review_cannot_clear_style_warning(self):
        self.proof(module_consistent=False,issues=['A method from another module.'])
        with self.assertRaisesRegex(ValueError,'QUALITY_REVIEW_NOT_VERIFIED'):
            quality.assess(self.db,self.snapshot,self.body,self.check)
        self.assertFalse(quality._pass(dict(source_aligned=True,answer_correct=True,module_consistent=True,issues=[])))

    def test_changed_body_or_question_version_or_checker_status_is_rejected(self):
        self.proof()
        with self.assertRaises(ValueError):quality.assess(self.db,self.snapshot,self.body+'changed',self.check)
        self.snapshot['question_version']='different'
        with self.assertRaises(ValueError):quality.assess(self.db,self.snapshot,self.body,self.check)
        self.check['exit_code']=0
        with self.assertRaisesRegex(ValueError,'TEACHING_CHECK_RESULT_CHANGED'):
            quality.assess(self.db,self.snapshot,self.body,self.check)


if __name__=='__main__':unittest.main()
