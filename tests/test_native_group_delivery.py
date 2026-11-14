"""Persistence and scope checks only; these are not real client acceptance."""
from copy import deepcopy
from dataclasses import replace
import unittest
from unittest.mock import Mock,patch
from hashlib import sha256
from pathlib import Path
import tempfile

from helpdesk.delivery import PreflightFailure
from helpdesk.native_group_delivery import NativeGroupDelivery
from helpdesk.wecom_window_delivery import WindowConversation
from tests import test_native_group_ack as ack_fixtures


def full_config():
    value = ack_fixtures.config()
    value.update(backend='NATIVE_GROUP', input_environment='WIN32_BACKGROUND')
    value['groups'][0]['window_recipe'] = dict(target_key='room',target_name=value['groups'][0]['header_name'],
        window={'process':'WXWork','left':100,'top':100,'width':200,'height':200},
        display_bounds=[0,0,800,600],header_box=[0,0,10,10],account_box=[10,0,20,10],
        header_hash='0'*64,account_hash='1'*64,editor_box=[20,100,190,150],
        outgoing_viewport=[0,20,200,100],compose_point=[40,120],send_point=[150,180])
    return value


class FullGroupTests(unittest.TestCase):
    def setUp(self):
        ack_fixtures.NativeAckTests.setUp(self)
        self.desktop = NativeGroupDelivery(full_config(), self.root, self.store, lambda db,row:True)
        self.desktop.guard = lambda message: None

    def test_background_windows_and_approved_display_are_mandatory(self):
        for field,value in [('input_environment','WSL2_PRIVATE_X11'), ('backend','NATIVE_ACK')]:
            bad=full_config();bad[field]=value
            with self.assertRaises(ValueError): NativeGroupDelivery.validate_config(bad)
        bad=full_config();bad['groups'][0]['window_recipe']['window']['left']=900
        with self.assertRaises(ValueError): NativeGroupDelivery.validate_config(bad)

    def test_parent_and_body_are_not_fabricated(self):
        self.assertEqual(self.desktop.authorize(self.bound)['group_key'],'room')
        for bound in [replace(self.bound,body='other'),replace(self.bound,batch_outbox_id='missing-parent'),
                      replace(self.bound,binding_id='missing-binding')]:
            with self.assertRaises(PreflightFailure):self.desktop.authorize(bound)

    def test_ack_only_adapter_remains_closed_to_answers(self):
        from helpdesk.native_group_ack import NativeGroupAckDesktop
        self.assertEqual(NativeGroupAckDesktop.allowed_purposes,('ACK',))

    def failed_record(self):
        self.store.execute("UPDATE outbox SET state='FAILED' WHERE id=?",(self.bound.outbox_id,))
        value=dict(state='DRAFT_REQUIRES_REVIEW',submission_attempted=False,
            before={'outgoing':['anchor']},**{key:getattr(self.bound,key) for key in
                ('outbox_id','binding_id','group_key','student_key','body_hash')})
        self.desktop._save(self.desktop._path(self.bound),value,exclusive=True)
        conversation=Mock()
        conversation.observe.return_value=dict(editor_text='收到',editor_confidence=.9999,
            outgoing=['anchor'])
        self.desktop._conversation=Mock(return_value=conversation)
        return conversation

    def test_explicit_unsubmitted_draft_review_never_inputs_and_unknown_is_refused(self):
        self.failed_record()
        with patch('helpdesk.native_group_delivery.DirectedWindow',side_effect=AssertionError('no input')):
            result=self.desktop.review_unsubmitted_draft(self.bound,actor='fixture',evidence='proven before submit')
        self.assertFalse(result['input_performed'])
        self.store.execute("UPDATE outbox SET state='SEND_UNKNOWN' WHERE id=?",(self.bound.outbox_id,))
        with self.assertRaises(ValueError):
            self.desktop.review_unsubmitted_draft(self.bound,actor='fixture',evidence='cannot authorize unknown retry')

    def test_reviewed_draft_reuse_does_not_type_again_and_clicks_submit_only_once(self):
        conversation=self.failed_record()
        self.desktop.review_unsubmitted_draft(self.bound,actor='fixture',evidence='original unsubmitted draft')
        self.store.execute("UPDATE outbox SET state='PENDING' WHERE id=?",(self.bound.outbox_id,))
        conversation.recipe={'send_point':[10,20]}
        self.desktop.reconcile=Mock(return_value={'confirmed':False})
        with patch('helpdesk.native_group_delivery.DirectedWindow') as native,\
                patch('helpdesk.native_group_setup._point',side_effect=lambda control,frame,point:point):
            self.desktop.send(self.bound)
            native.return_value.type_text.assert_not_called()
            native.return_value.click.assert_called_once_with([10,20])

    def test_a_flag_or_missing_receipt_cannot_enable_multiline(self):
        self.assertFalse(self.desktop._multiline_ready(self.desktop.config['groups'][0]))
        path=self.root/'data/private/production/native-multiline-capability.json'
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text('{"format_version":1,"verified":true,"outbox_id":"invented"}',encoding='utf8')
        self.assertFalse(self.desktop._multiline_ready(self.desktop.config['groups'][0]))


class ReadbackTests(unittest.TestCase):
    def test_scrolling_requires_unique_nonempty_continuity(self):
        def frame(items):return {'outgoing':items}
        self.assertTrue(WindowConversation.appended(frame(['a','b']),frame(['a','b','c'])))
        self.assertTrue(WindowConversation.appended(frame(['a','b']),frame(['b','c'])))
        self.assertFalse(WindowConversation.appended(frame(['a','b']),frame(['c'])))
        self.assertFalse(WindowConversation.appended(frame(['b','b']),frame(['b','c'])))
        self.assertFalse(WindowConversation.appended(frame(['a','b']),frame(['a','b'])))

    def test_redraw_fallback_requires_untampered_frames_exact_text_and_confidence(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);before=root/'before.png';after=root/'after.png'
            Image.new('RGB',(30,20),'white').save(before)
            Image.new('RGB',(30,30),'white').save(after)
            def frame(path,boxes):return dict(window={'fixture':1},path=str(path),
                sha256=sha256(path.read_bytes()).hexdigest(),boxes=boxes)
            old=frame(before,[[0,0,10,10],[0,10,10,20]])
            new=frame(after,[[0,0,10,10],[0,10,10,20],[0,20,10,30]])
            conversation=WindowConversation(root,{})
            conversation.read_bubble=Mock(side_effect=[('anchor-one',.999),('anchor-one',.999),
                                                       ('anchor-two',.999),('anchor-two',.999),('new-body',.999)])
            self.assertTrue(conversation.appended_with_ocr_anchors(old,new))
            for words in ([('anchor-one',.999),('different',.999)],
                          [('anchor-one',.98),('anchor-one',.999)],
                          [('same',.999)]*5):
                conversation.read_bubble=Mock(side_effect=words)
                self.assertFalse(conversation.appended_with_ocr_anchors(old,new))
            Image.new('RGB',(30,30),'black').save(after)
            self.assertFalse(conversation.appended_with_ocr_anchors(old,new))
            new=frame(after,new['boxes'])
            self.assertFalse(conversation.appended_with_ocr_anchors(old,new))


if __name__ == '__main__':unittest.main()
