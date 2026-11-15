"""Synthetic preparation receipts only; no browser, upload or delivery."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from helpdesk.source_preparation_recovery import unsubmitted_failure


class SourcePreparationRecoveryTests(TestCase):
    def test_image_binding_does_not_silently_consume_an_unbound_text_request(self):
        from helpdesk.source_media_packet import validate_decision
        packet=dict(sources=[dict(collector_message_id='image-a',message_type='image'),
            dict(collector_message_id='image-b',message_type='image'),dict(collector_message_id='words',message_type='text')])
        value=dict(state='CLEAR',source_media_binding=dict(state='SAME_MATERIAL',
            source_message_ids=['image-a','image-b'],encoding_candidates_agree=True))
        with self.assertRaisesRegex(ValueError,'SOURCE_REQUEST_BINDING_REQUIRED'):validate_decision(packet,value)
        validate_decision(packet,value,allow_unbound_request=True)
        value['source_request_binding']=dict(state='SAME_REQUEST',source_message_ids=['other-student'])
        with self.assertRaisesRegex(ValueError,'SOURCE_REQUEST_BINDING_REQUIRED'):validate_decision(packet,value)
        value['source_request_binding']['source_message_ids']=['words'];validate_decision(packet,value)
        value['source_media_binding']['state']='DIFFERENT_MATERIAL'
        with self.assertRaisesRegex(ValueError,'MEDIA_RELATION'):validate_decision(packet,value,allow_unbound_request=True)

    def test_only_terminal_missing_space_before_page_access_can_be_superseded(self):
        with TemporaryDirectory() as temporary:
            directory=Path(temporary);state=directory/'source.state.json';script=directory/'round-fixture.mjs'
            error=script.with_suffix('.stderr');request=dict(fingerprint='fixture',space_id=6,capture_only=False)
            state.write_text(json.dumps(dict(fingerprint='fixture',phase='PREPARING')),encoding='utf8')
            script.write_text('await run('+json.dumps(request)+');\n',encoding='utf8')
            error.write_text("Error: task space not found: 6\nego's nodejs process exited with code 1.\n",encoding='utf8')
            original={p:p.read_bytes() for p in (state,script,error)}
            self.assertEqual(len(unsubmitted_failure(directory,[6],True,'EGO_NOT_CAPTURED_USE_READONLY_CAPTURE')),3)
            self.assertEqual({p:p.read_bytes() for p in original},original)
            for phase in ('SUBMISSION_INTENT','SUBMITTED','CAPTURED','UNKNOWN'):
                state.write_text(json.dumps(dict(fingerprint='fixture',phase=phase)),encoding='utf8')
                with self.subTest(phase=phase),self.assertRaisesRegex(ValueError,'NOT_PROVEN_UNSUBMITTED'):
                    unsubmitted_failure(directory,[6],True,'EGO_NOT_CAPTURED_USE_READONLY_CAPTURE')
            state.write_bytes(original[state])
            with self.assertRaisesRegex(ValueError,'NOT_PROVEN_UNSUBMITTED'):
                unsubmitted_failure(directory,[],True,'EGO_NOT_CAPTURED_USE_READONLY_CAPTURE')
            error.write_text('Error: upload timeout\nnodejs process exited with code 1',encoding='utf8')
            with self.assertRaisesRegex(ValueError,'NOT_PROVEN_UNSUBMITTED'):
                unsubmitted_failure(directory,[6],True,'EGO_NOT_CAPTURED_USE_READONLY_CAPTURE')

    def test_missing_files_alone_do_not_prove_a_started_request_unsubmitted(self):
        with TemporaryDirectory() as temporary:
            directory=Path(temporary)
            with self.assertRaisesRegex(ValueError,'NOT_PROVEN_UNSUBMITTED'):
                unsubmitted_failure(directory,[6],True,'UNKNOWN')
            self.assertEqual(unsubmitted_failure(directory,[6],True,'EGO_PAGE_HAS_UNRESOLVED_REQUEST'),[])
