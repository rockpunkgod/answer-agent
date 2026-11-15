"""Authored choice orders only; no real model or student delivery."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from helpdesk.source_order_correction import applicable, correct_once, validate_correction
from helpdesk.storage import Store


def source():
    return dict(request_id='fixture-intake', state='CLEAR', intent='NEW', question_type='阅读理解',
        question_id=None, case_id=None, question_version=None, context_revision=None,
        basis='Authored fixture', passage='A reader bought a book.', number='1',
        stem='What did the reader buy?', options=dict(A='A book',B='A toy',C='A map',D='A pen'),
        single_question=True, unclear_fields=[])


class SourceOrderCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.store=Store(self.root/'fixture.db');self.addCleanup(self.store.close)
        self.original=source();self.corrected=deepcopy(self.original)
        self.corrected.update(number='21',options=dict(A='A toy',B='A book',C='A map',D='A pen'))
        self.url='https://chat.deepseek.com/a/chat/s/fixture-order'

    def test_number_and_choice_bijection_are_the_only_permitted_changes(self):
        validate_correction(self.original,self.corrected)
        for changes in ({'intent':'FOLLOWUP'}, {'passage':'A reader did not buy a book.'},
                        {'stem':'What did the reader NOT buy?'}, {'options':dict(A='A toy',B='A boat',C='A map',D='A pen')},
                        {'state':'REVIEW'}, {'question_id':'invented'}):
            with self.subTest(changes=changes),self.assertRaises(ValueError):
                validate_correction(self.original,{**self.corrected,**changes})

    def test_whole_material_cannot_drop_duplicate_or_mix_questions(self):
        one={k:self.original[k] for k in ('number','stem','options','unclear_fields')}
        two={**one,'number':'2','stem':'What did the reader see?'}
        original={**self.original,'question_scope':'WHOLE_MATERIAL','questions':[one,two]}
        corrected=deepcopy(original)
        corrected['questions'][0].update(number='21',options=self.corrected['options'])
        corrected['questions'][1]['number']='22'
        validate_correction(original,corrected)
        for rows in (corrected['questions'][:1], [corrected['questions'][0]]*2):
            with self.assertRaisesRegex(ValueError,'SUBSTANTIVE'):
                validate_correction(original,{**corrected,'questions':rows})

    def test_no_second_call_for_no_hit_or_bound_ordinary_followup(self):
        hint=dict(status='QUESTION_HINTS',images=[dict(question_hints=['Authored hint only'])])
        self.assertTrue(applicable(hint,self.original))
        self.assertFalse(applicable(dict(status='NO_MATCH',images=[]),self.original))
        self.assertFalse(applicable(hint,{**self.original,'intent':'FOLLOWUP'}))

    def test_one_saved_request_reused_after_restart_and_unknown_recovery_is_read_only(self):
        class Browser:
            def __init__(self,outer):self.outer=outer;self.calls=[];self.external_requests=0
            def submit(self,request_id,url,prompt,*,attachments,capture_only):
                self.calls.append((request_id,url,attachments,capture_only))
                p=self.outer.root/(request_id+'.answer.json')
                if p.exists():return json.loads(p.read_text())
                self.external_requests+=1
                result=dict(text=json.dumps(self.outer.corrected),session_url=url)
                p.write_text(json.dumps(result),encoding='utf8')
                return result
        browser=Browser(self)
        def run():return correct_once(self.store,browser,'fixture',self.original,session_url=self.url,
            directory=self.root,input_sha256='authored-fingerprint',require_running=lambda:None)
        self.assertEqual(run(),self.corrected)
        self.store.close();self.store=Store(self.root/'fixture.db');self.addCleanup(self.store.close)
        self.assertEqual(run(),self.corrected)
        self.assertEqual(browser.external_requests,1)
        self.assertEqual(self.store.one("SELECT count(*) FROM audit WHERE event='SOURCE_ORDER_CORRECTION_CONFIRMED'")[0],1)
        (self.root/'fixture-intake-order.state.json').write_text('{"phase":"SUBMITTED"}')
        run();self.assertTrue(browser.calls[-1][3])
        with self.assertRaisesRegex(ValueError,'INPUT_CHANGED'):
            correct_once(self.store,browser,'fixture',{**self.original,'number':'2'},session_url=self.url,
                directory=self.root,input_sha256='different-source',require_running=lambda:None)
        self.assertEqual(browser.external_requests,1)


if __name__=='__main__':unittest.main()
