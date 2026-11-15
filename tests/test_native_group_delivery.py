"""Persistence and scope checks only; these are not real client acceptance."""
from copy import deepcopy
from dataclasses import replace
import unittest
from unittest.mock import Mock,patch
from hashlib import sha256
from pathlib import Path
import tempfile

from helpdesk.delivery import PreflightFailure,NotSubmitted
from helpdesk.native_group_delivery import NativeGroupDelivery
from helpdesk.wecom_window_delivery import WindowConversation,visual_text_matches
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

    def test_answer_parts_use_one_floor_while_literal_ack_retains_its_original_floor(self):
        self.assertEqual(self.desktop._ocr_floor(self.bound),.99)
        self.assertEqual(self.desktop._ocr_floor(replace(self.bound,body='首句框架一致，21题选 B taste。')),.98)

    def test_parent_and_body_are_not_fabricated(self):
        self.assertEqual(self.desktop.authorize(self.bound)['group_key'],'room')
        for bound in [replace(self.bound,body='other'),replace(self.bound,batch_outbox_id='missing-parent'),
                      replace(self.bound,binding_id='missing-binding')]:
            with self.assertRaises(PreflightFailure):self.desktop.authorize(bound)

    def test_typing_checks_live_authority_without_repeating_full_course_validation(self):
        from helpdesk.workflow import Workflow
        with patch.object(Workflow,'_validate',side_effect=AssertionError('full validation brackets input')):
            self.desktop._typing_guard(self.bound)
            with self.assertRaisesRegex(ValueError,'BINDING_CHANGED'):
                self.desktop._typing_guard(replace(self.bound,body='different'))
            self.store.execute("UPDATE settings SET value='true' WHERE key='stop_requested'")
            with self.assertRaisesRegex(ValueError,'STATE_OR_AUTHORITY_CHANGED'):
                self.desktop._typing_guard(self.bound)

    def test_native_observation_guard_keeps_live_binding_checks_without_reloading_course(self):
        self.desktop.guard=Mock(side_effect=AssertionError('full validation runs at phase boundaries'))
        conversation=self.desktop._conversation(self.bound)
        conversation.guard()
        self.desktop.guard.assert_not_called()
        self.desktop.native_pause_requested=lambda:True
        with self.assertRaisesRegex(ValueError,'STATE_OR_AUTHORITY_CHANGED'):conversation.guard()

    def test_restart_readback_uses_only_a_frozen_complete_presubmit_draft_with_unchanged_context(self):
        from PIL import Image
        from helpdesk.mcp_test_delivery import pixel_hash
        private=self.root/'data/private';private.mkdir(parents=True,exist_ok=True)
        path=private/'anonymous-frame.png';image=Image.new('RGB',(40,20),'white');image.save(path)
        frame=dict(path=str(path),sha256=sha256(path.read_bytes()).hexdigest(),outgoing=['old-anchor'])
        before=dict(frame,window={'handle':1})
        draft=dict(frame,window={'handle':2},editor_text=self.bound.body,editor_confidence=.999,
            observed_at='2026-01-01T01:00:00+00:00')
        recipe=dict(account_box=[0,0,10,10],header_box=[10,0,20,10],
            account_hash=pixel_hash(image,[0,0,10,10]),header_hash=pixel_hash(image,[10,0,20,10]))
        record=dict(before=before,draft=draft,submission_started_at='2026-01-01T01:00:01+00:00')
        self.assertIs(self.desktop._readback_baseline(self.bound,record,{'window':{'handle':2}},recipe),draft)
        for changed in (dict(draft,outgoing=['changed']),dict(draft,editor_text='wrong body'),
                        dict(draft,editor_confidence=.5),dict(draft,observed_at='2026-01-01T01:00:02+00:00')):
            self.assertIs(self.desktop._readback_baseline(self.bound,dict(record,draft=changed),{'window':{'handle':2}},recipe),before)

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

    def test_pre_input_repair_requires_original_failed_preflight_and_fresh_empty_editor(self):
        from helpdesk.workflow import Workflow
        self.store.execute("UPDATE outbox SET state='FAILED',last_error='GROUP_EDITOR_OCCUPIED' WHERE id=?",(self.bound.outbox_id,))
        flow=Workflow(self.store)
        flow._event('TASK_SEND_STARTED',outbox=self.bound.outbox_id,details={'part_number':1})
        flow._event('SEND_PREFLIGHT_FAILED',outbox=self.bound.outbox_id,
            details={'reason':'GROUP_EDITOR_OCCUPIED','submission_attempted':False})
        conversation=Mock();conversation.observe.return_value=dict(editor_text='other unfinished draft',editor_confidence=1,outgoing=['anchor'])
        self.desktop._conversation=Mock(return_value=conversation)
        with self.assertRaisesRegex(ValueError,'STILL_OCCUPIED'):
            self.desktop.review_unsubmitted_draft(self.bound,actor='fixture',evidence='preflight only')
        self.assertFalse(self.desktop._path(self.bound).exists())
        conversation.observe.return_value['editor_text']=''
        flow._event('SEND_STARTED',outbox=self.bound.outbox_id)
        with self.assertRaisesRegex(ValueError,'NOT_PROVEN'):
            self.desktop.review_unsubmitted_draft(self.bound,actor='fixture',evidence='later intent prevents recovery')
        self.store.execute("DELETE FROM audit WHERE outbox_id=? AND event='SEND_STARTED'",(self.bound.outbox_id,))
        with patch('helpdesk.native_group_delivery.DirectedWindow',side_effect=AssertionError('review cannot input')):
            result=self.desktop.review_unsubmitted_draft(self.bound,actor='fixture',evidence='preflight only')
        self.assertTrue(result['empty_editor_verified']);self.assertFalse(result['input_performed'])
        reviewed=self.desktop._reviewed_draft(self.bound)
        self.assertEqual(reviewed['draft_review']['prefix_characters'],0)
        self.assertEqual(reviewed['before']['editor_text'],'')
        self.store.execute("UPDATE outbox SET state='PENDING',last_error=NULL WHERE id=?",(self.bound.outbox_id,))
        conversation.recipe={'compose_point':[5,10],'send_point':[10,20]}
        conversation.observe.side_effect=[dict(editor_text='',editor_confidence=1,outgoing=['anchor']),
            dict(editor_text=self.bound.body,editor_confidence=.999,outgoing=['anchor'])]
        self.desktop.reconcile=Mock(return_value={'confirmed':False})
        with patch('helpdesk.native_group_delivery.DirectedWindow') as native,\
                patch('helpdesk.native_group_setup._point',side_effect=lambda control,frame,point:point):
            self.desktop.send(self.bound)
            native.return_value.type_text.assert_called_once_with(self.bound.body)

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

    def test_interrupted_input_appends_only_the_verified_prefix_tail(self):
        conversation=self.failed_record()
        partial=dict(editor_text='收',editor_confidence=.9999,outgoing=['anchor'],
            editor_ocr_rows=[dict(box=[[0,0],[10,0],[10,10],[0,10]])])
        conversation.observe.return_value=partial
        conversation.read_editor_all.return_value=partial
        self.desktop.review_unsubmitted_draft(self.bound,actor='fixture',evidence='Proven unsubmitted prefix')
        reviewed=self.desktop._reviewed_draft(self.bound)
        self.assertEqual(reviewed['draft_review']['prefix_characters'],1)
        self.store.execute("UPDATE outbox SET state='PENDING' WHERE id=?",(self.bound.outbox_id,))
        conversation.recipe={'editor_box':[20,100,190,150],'send_point':[10,20]}
        conversation.observe.side_effect=[partial,dict(partial,editor_text='收到')]
        self.desktop.reconcile=Mock(return_value={'confirmed':False})
        with patch('helpdesk.native_group_delivery.DirectedWindow') as native,\
                patch('helpdesk.native_group_setup._point',side_effect=lambda control,frame,point:point):
            self.desktop.send(self.bound)
            native.return_value.type_text.assert_called_once_with('到')

    def test_complete_reviewed_draft_still_requires_one_fresh_full_read_before_submit(self):
        conversation=self.failed_record()
        self.desktop.review_unsubmitted_draft(self.bound,actor='fixture',evidence='Complete original draft')
        record=self.desktop._reviewed_draft(self.bound)
        record['draft_review']['frame']['editor_scroll_readback']=[{'anonymous':True}]
        self.desktop._save(self.desktop._path(self.bound),record)
        self.store.execute("UPDATE outbox SET state='PENDING' WHERE id=?",(self.bound.outbox_id,))
        visible=dict(editor_text='收',editor_confidence=.9999,outgoing=['anchor'])
        conversation.observe.return_value=visible
        conversation.read_editor_all.return_value=dict(visible,editor_text='收到')
        conversation.recipe={'send_point':[10,20]};self.desktop.reconcile=Mock(return_value={'confirmed':False})
        with patch('helpdesk.native_group_delivery.DirectedWindow') as native,\
                patch('helpdesk.native_group_setup._point',side_effect=lambda control,frame,point:point):
            self.desktop.preflight(self.bound)
            conversation.read_editor_all.assert_not_called()
            self.desktop.send(self.bound)
            conversation.read_editor_all.assert_called_once()
            native.return_value.type_text.assert_not_called()
            native.return_value.click.assert_called_once_with([10,20])

    def test_a_flag_or_missing_receipt_cannot_enable_multiline(self):
        self.assertFalse(self.desktop._multiline_ready(self.desktop.config['groups'][0]))
        path=self.root/'data/private/production/native-multiline-capability.json'
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text('{"format_version":1,"verified":true,"outbox_id":"invented"}',encoding='utf8')
        self.assertFalse(self.desktop._multiline_ready(self.desktop.config['groups'][0]))

    def test_preparation_observation_failure_is_unsubmitted_and_never_clicks(self):
        conversation=self.failed_record();conversation.observe.side_effect=ValueError('NATIVE_EDITOR_NOT_CLEAR')
        with patch('helpdesk.native_group_delivery.DirectedWindow',side_effect=AssertionError('no gestures')):
            with self.assertRaisesRegex(NotSubmitted,'PRE_SUBMISSION_CHECK_FAILED'):
                self.desktop.send(self.bound)
        import json
        record=json.loads(self.desktop._path(self.bound).read_text(encoding='utf8'))
        self.assertFalse(record['submission_attempted'])
        self.assertEqual(record['pre_submission_observation_failure'],'NATIVE_EDITOR_NOT_CLEAR')

    def test_observation_failure_cannot_override_an_existing_submission_intent(self):
        conversation=self.failed_record();conversation.observe.side_effect=ValueError('NATIVE_EDITOR_NOT_CLEAR')
        import json
        path=self.desktop._path(self.bound);record=json.loads(path.read_text(encoding='utf8'))
        record.update(state='SUBMISSION_UNCONFIRMED',submission_attempted=True)
        self.desktop._save(path,record)
        with self.assertRaisesRegex(ValueError,'NATIVE_EDITOR_NOT_CLEAR'):self.desktop.send(self.bound)


class ReadbackTests(unittest.TestCase):
    def test_new_reply_uses_unique_incoming_pixels_when_old_own_bubbles_scroll_out(self):
        from PIL import Image,ImageDraw
        from helpdesk.receipt_diagnostics import evaluate
        import random
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);first=root/'before.png';second=root/'after.png'
            picture=Image.new('RGB',(300,800),'white');draw=ImageDraw.Draw(picture);rng=random.Random(81)
            draw.rectangle((180,10,280,50),fill='blue')
            for _ in range(2500):
                x=rng.randrange(15,130);y=rng.randrange(130,680)
                draw.rectangle((x,y,x+2,y+2),fill='black')
            picture.save(first)
            current=Image.new('RGB',picture.size,'white');current.paste(picture.crop((0,150,300,800)),(0,0))
            ImageDraw.Draw(current).rectangle((180,720,280,760),fill='blue');current.save(second)
            def frame(path,boxes):return dict(path=str(path),sha256=sha256(path.read_bytes()).hexdigest(),
                boxes=boxes,outgoing=[str(b) for b in boxes],window={'fixture':True},editor_text='')
            before=frame(first,[[180,10,280,50]]);after=frame(second,[[180,720,280,760]])
            conversation=WindowConversation(root,{'outgoing_viewport':[0,0,300,800]});conversation.read_old_context_text=False
            conversation.read_bubble=Mock(return_value=('actual new body',.999))
            self.assertTrue(evaluate(conversation,before,after,lambda text:True,.99)['confirmed'])
            conversation.read_bubble.assert_called_once_with(after)
            self.assertEqual(after['append_viewport_pixel_anchor']['shift'],150)
            inside=frame(second,[[180,600,280,640]])
            self.assertFalse(evaluate(conversation,before,inside,lambda text:True,.99)['confirmed'])
            ImageDraw.Draw(current).rectangle((15,250,130,400),fill='black');current.save(second)
            self.assertFalse(evaluate(conversation,before,frame(second,after['boxes']),lambda text:True,.99)['confirmed'])

    def test_single_pass_reads_only_new_body_and_uses_unique_frozen_context_pixels(self):
        from PIL import Image,ImageDraw
        from helpdesk.receipt_diagnostics import evaluate
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);first=root/'first.png';second=root/'second.png'
            picture=Image.new('RGB',(100,90),'white');draw=ImageDraw.Draw(picture)
            for top in (0,22):draw.rectangle((10,top+5,60,top+10),fill='black')
            picture.save(first);picture.save(second)
            def frame(path,boxes,outgoing):return dict(path=str(path),sha256=sha256(path.read_bytes()).hexdigest(),
                boxes=boxes,outgoing=outgoing,window={'fixture':True},editor_text='')
            boxes=[[0,0,80,20],[0,22,80,42]]
            before=frame(first,boxes,['old-A','old-B']);after=frame(second,boxes+[[0,44,80,64]],['redrawn-A','redrawn-B','new'])
            conversation=WindowConversation(root,{});conversation.read_old_context_text=False
            conversation.read_bubble=Mock(return_value=('actual new body',.999))
            result=evaluate(conversation,before,after,lambda text:text=='actual new body',.98)
            self.assertTrue(result['confirmed']);conversation.read_bubble.assert_called_once_with(after)
            self.assertEqual(len(after['append_pixel_anchors']),2)
            # A different actual old glyph cannot be hidden by the single read.
            draw.rectangle((40,12,45,16),fill='black');picture.save(second)
            changed=frame(second,after['boxes'],after['outgoing']);conversation.read_bubble.reset_mock()
            self.assertFalse(evaluate(conversation,before,changed,lambda text:True,.98)['confirmed'])
            conversation.read_bubble.assert_called_once_with(changed)

    def test_old_ocr_variation_requires_printed_pixels_and_two_other_clear_anchors(self):
        from PIL import Image,ImageDraw
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);first=root/'first.png';second=root/'second.png'
            picture=Image.new('RGB',(100,90),'white');draw=ImageDraw.Draw(picture)
            for top in (0,22,44):draw.rectangle((10,top+5,60,top+10),fill='black')
            picture.save(first);picture.save(second)
            boxes=[[0,0,80,20],[0,22,80,42],[0,44,80,64]]
            def frame(path,items):return dict(path=str(path),sha256=sha256(path.read_bytes()).hexdigest(),boxes=items,window={'fixture':True})
            before=frame(first,boxes);after=frame(second,boxes+[[0,66,80,86]])
            conversation=WindowConversation(root,{})
            conversation.read_bubble=Mock(side_effect=[('anchor A',.999),('anchor A',.999),
                ('anchor B',.999),('anchor B',.999),('一次',.986),('—次',.966),('new body',.999)])
            self.assertTrue(conversation.appended_with_ocr_anchors(before,after))
            self.assertTrue(after['append_ocr_anchors'][-1]['pixel_continuity_with_ocr_variation'])
            # An actual changed dark glyph cannot use OCR variation recovery.
            draw.rectangle((40,56,45,60),fill='black');picture.save(second)
            conversation.read_bubble=Mock(side_effect=[('anchor A',.999),('anchor A',.999),
                ('anchor B',.999),('anchor B',.999),('一次',.986),('—次',.966)])
            self.assertFalse(conversation.appended_with_ocr_anchors(before,frame(second,after['boxes'])))
            conversation.read_bubble=Mock(side_effect=[('anchor A',.999),('anchor A',.999),
                ('一次',.986),('—次',.966)])
            self.assertFalse(conversation.appended_with_ocr_anchors(frame(first,boxes[:2]),frame(first,boxes)))

    def test_context_reuses_same_capture_new_body_reading_and_its_already_checked_floor(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);first=root/'first.png';second=root/'second.png'
            Image.new('RGB',(30,40),'black').save(first);Image.new('RGB',(30,40),'black').save(second)
            def frame(path,boxes):return dict(path=str(path),sha256=sha256(path.read_bytes()).hexdigest(),boxes=boxes,window={'anonymous':True})
            before=frame(first,[[0,0,10,10],[0,12,10,22]])
            after=frame(second,[[0,0,10,10],[0,12,10,22],[0,24,10,34]])
            after['new_bubble_readback']=dict(text='short exact answer',confidence=.985,minimum_confidence=.98,
                frame_sha256=after['sha256'],box=after['boxes'][-1])
            conversation=WindowConversation(root,{})
            readings=[('anchor A',.999),('anchor A',.999),('anchor B',.999),('anchor B',.999)]
            conversation.read_bubble=Mock(side_effect=readings)
            self.assertTrue(conversation.appended_with_ocr_anchors(before,after))
            self.assertEqual(conversation.read_bubble.call_count,4)
            after['new_bubble_readback']['minimum_confidence']=.99
            conversation.read_bubble=Mock(side_effect=readings)
            self.assertFalse(conversation.appended_with_ocr_anchors(before,after))

    def test_clipped_top_piece_is_not_an_anchor_and_two_complete_old_bubbles_are_still_required(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);first=root/'first.png';second=root/'second.png'
            Image.new('RGB',(30,50),'black').save(first);Image.new('RGB',(30,50),'black').save(second)
            def frame(path,boxes):return dict(path=str(path),sha256=sha256(path.read_bytes()).hexdigest(),boxes=boxes,window={'anonymous':True})
            before=frame(first,[[0,0,10,10],[0,12,10,22],[0,24,10,34]])
            after=frame(second,[[0,0,10,6],[0,8,10,18],[0,20,10,30],[0,32,10,42]])
            conversation=WindowConversation(root,{'outgoing_viewport':[0,0,30,50]})
            conversation.read_bubble=Mock(side_effect=[('anchor A',.999),('anchor A',.999),('anchor B',.999),('anchor B',.999),('new body',.999)])
            self.assertTrue(conversation.appended_with_ocr_anchors(before,after))
            self.assertEqual(after['ignored_clipped_context_bubbles'],1)
            self.assertEqual([p['index'] for p in after['append_ocr_anchors']],[1,2])
            self.assertFalse(conversation.appended_with_ocr_anchors(before,frame(second,[[0,0,10,6],[0,8,10,18],[0,20,10,30]])))
            # A shorter bubble away from the viewport edge cannot be ignored.
            self.assertFalse(conversation.appended_with_ocr_anchors(before,frame(second,[[0,3,10,9],[0,11,10,21],[0,23,10,33],[0,35,10,45]])))

    def test_redraw_scroll_keeps_multiple_ordered_old_anchors_and_never_accepts_changed_text(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);first=root/'first.png';second=root/'second.png'
            Image.new('RGB',(30,30),'black').save(first);Image.new('RGB',(30,30),'black').save(second)
            boxes=[[0,0,10,10],[0,10,10,20],[0,20,10,30]]
            def frame(path):return dict(path=str(path),sha256=sha256(path.read_bytes()).hexdigest(),
                boxes=boxes,window={'anonymous':True})
            before,after=frame(first),frame(second);conversation=WindowConversation(root,{})
            long='原先的长正文'*20
            conversation.read_bubble=Mock(side_effect=[('old-anchor',.999),('old-anchor',.999),
                (long,.985),(long,.985),('new-body',.999)])
            self.assertTrue(conversation.appended_with_ocr_anchors(before,after))
            self.assertEqual(after['dropped_oldest_outgoing_bubbles'],1)
            self.assertEqual([p['before_index'] for p in after['append_ocr_anchors']],[1,2])
            conversation.read_bubble=Mock(side_effect=[('old-anchor',.999),('different',.999)])
            self.assertFalse(conversation.appended_with_ocr_anchors(before,frame(second)))

    def test_one_pixel_border_and_long_anchor_need_tight_pixels_and_matching_complete_text(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);first=root/'first.png';second=root/'second.png'
            Image.new('RGB',(30,40),'black').save(first);Image.new('RGB',(30,40),'black').save(second)
            def frame(path,boxes):return dict(path=str(path),sha256=sha256(path.read_bytes()).hexdigest(),boxes=boxes,window={'anonymous':True})
            before=frame(first,[[0,0,10,10],[0,12,10,22]])
            after=frame(second,[[0,0,10,11],[0,12,10,22],[0,24,10,34]])
            long='完整原有英文和中文正文'*10;conversation=WindowConversation(root,{})
            def observe(other=long,score=.977,new_score=.999):
                conversation.read_bubble=Mock(side_effect=[('old anchor',.999),('old anchor',.999),
                    (long,.989),(other,score),('new body',new_score)])
                return conversation.appended_with_ocr_anchors(before,dict(after))
            self.assertTrue(observe())
            self.assertFalse(observe(other=long+'changed'))
            self.assertFalse(observe(score=.969))
            self.assertFalse(observe(new_score=.977))
            # The lower old-anchor score cannot use the broader 32-channel
            # redraw tolerance: it requires the tighter <=16 pixel ceiling.
            Image.new('RGB',(30,40),(17,17,17)).save(second)
            after['sha256']=sha256(second.read_bytes()).hexdigest()
            self.assertFalse(observe())

    def test_short_row_is_reread_alone_without_long_row_padding_or_resampling(self):
        from PIL import Image,ImageDraw
        from types import SimpleNamespace
        from helpdesk.wecom_background import LocalOCR
        import numpy as np
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'anonymous-rows.png';picture=Image.new('RGB',(220,80),'white')
            draw=ImageDraw.Draw(picture);draw.rectangle((10,10,205,25),fill='black')
            draw.rectangle((10,45,55,60),fill='black');picture.save(path)
            engine=Mock();engine.recognize_txt.side_effect=[
                SimpleNamespace(txts=['anonymous long row','anonymous short row'],scores=[.999,.973]),
                SimpleNamespace(txts=['anonymous short row'],scores=[.991])]
            ocr=LocalOCR();ocr.engine=engine;rows=ocr.read_lines(path)
            self.assertEqual(rows[1]['confidence'],.991)
            self.assertEqual(rows[1]['batch_confidence'],.973)
            calls=engine.recognize_txt.call_args_list
            self.assertEqual(len(calls),2)
            self.assertTrue(np.array_equal(calls[0].args[0][1],calls[1].args[0][0]))

    def test_close_text_rows_are_separate_and_disagreeing_higher_score_does_not_replace_glyphs(self):
        from PIL import Image,ImageDraw
        from types import SimpleNamespace
        from helpdesk.wecom_background import LocalOCR
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'close-rows.png';picture=Image.new('RGB',(220,80),'white')
            draw=ImageDraw.Draw(picture);draw.rectangle((10,7,205,25),fill='black')
            draw.rectangle((10,28,180,44),fill='black');picture.save(path)
            engine=Mock();engine.recognize_txt.side_effect=[
                SimpleNamespace(txts=['一晚','second row'],scores=[.984,.999]),
                SimpleNamespace(txts=['—晚'],scores=[.999]),
                SimpleNamespace(txts=['—晚'],scores=[.997])]
            ocr=LocalOCR();ocr.engine=engine
            # No bilingual CTC coordinates are supplied by this Chinese-reread
            # fixture; that separate recognition path has its own coverage.
            with patch('helpdesk.native_text_spans.read_spans',return_value=None):
                rows=ocr.read_lines(path)
            self.assertEqual(len(rows),2)
            self.assertEqual(rows[0]['text'],'一晚');self.assertEqual(rows[0]['confidence'],.984)
            self.assertEqual([v['text'] for v in rows[0]['ocr_alternatives']],['—晚','—晚'])
            self.assertEqual(rows[1]['text'],'second row')

    def test_visual_wrapping_preserves_words_and_punctuation(self):
        self.assertTrue(visual_text_matches('同学，先看\n第22题。','同学，先看第22题。'))
        self.assertTrue(visual_text_matches('not\nable','not able'))
        self.assertTrue(visual_text_matches('B awkward更多','B awkward 更多'))
        self.assertFalse(visual_text_matches('Aodd','A odd'))
        self.assertTrue(visual_text_matches('Aodd','A odd',option_prefixes=('A odd',)))
        self.assertFalse(visual_text_matches('Apart','A part'))
        self.assertTrue(visual_text_matches('第一行\n第二行','第一行\n\n第二行\n'))
        self.assertTrue(visual_text_matches('turned26','turned 26'))
        self.assertTrue(visual_text_matches('at 26 years','at26 years'))
        self.assertFalse(visual_text_matches('turned27','turned 26'))
        self.assertFalse(visual_text_matches('1 000','1000'))
        for actual,expected in [('notable','not able'),('not able','notable'),
                                ('第23题。','第22题。'),('答案A','答案B'),('同学先看','同学，先看')]:
            self.assertFalse(visual_text_matches(actual,expected))

    def test_bilingual_crop_cannot_drop_usable_whole_row_punctuation(self):
        from PIL import Image,ImageDraw
        from types import SimpleNamespace
        from helpdesk.wecom_background import LocalOCR
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'row.png';picture=Image.new('RGB',(220,50),'white')
            ImageDraw.Draw(picture).rectangle((10,10,200,25),fill='black');picture.save(path)
            engine=Mock();engine.recognize_txt.return_value=SimpleNamespace(txts=['先看 B taste。'],scores=[.985])
            ocr=LocalOCR();ocr.engine=engine
            split=dict(text='先看 B taste',confidence=.998,minimum_span_confidence=.995,
                native_spans=[dict(text='先看',confidence=.999),dict(text='B taste',confidence=.995)])
            with patch('helpdesk.native_text_spans.read_spans',return_value=split):
                row=ocr.read_lines(path)[0]
            self.assertEqual(row['text'],'先看 B taste。')
            self.assertEqual(row['confidence'],.985)
            self.assertEqual(row['ocr_alternatives'][-1]['text'],'先看 B taste')

    def test_three_tightly_spaced_native_rows_are_split_before_photo_fallback(self):
        from PIL import Image,ImageDraw
        from types import SimpleNamespace
        from helpdesk.wecom_background import LocalOCR
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'three-rows.png';picture=Image.new('RGB',(220,86),'white');draw=ImageDraw.Draw(picture)
            for top in (7,28,49):draw.rectangle((5,top,150,top+18),fill='black')
            picture.save(path);ocr=LocalOCR();ocr.engine=Mock()
            ocr.engine.recognize_txt.return_value=SimpleNamespace(txts=['first row','second row','third row'],scores=[.999]*3)
            ocr.read=Mock(side_effect=AssertionError('native rows are not a photograph'))
            rows=ocr.read_lines(path)
            self.assertEqual([r['text'] for r in rows],['first row','second row','third row'])
            self.assertEqual(len(ocr.engine.recognize_txt.call_args.args[0]),3)

    def test_editor_readback_joins_only_unique_overlapping_actual_rows_and_restores_view(self):
        original=dict(editor_text='C\nD\nE',editor_confidence=.999,outgoing=['anchor'],path='bottom',sha256='b'*64)
        top=dict(original,editor_text='A\nB\nC',path='top',sha256='a'*64)
        conversation=WindowConversation('.',dict(editor_box=[0,0,200,80]))
        conversation.observe=Mock(side_effect=[original,top,top,original,original])
        with patch('helpdesk.wecom_window_delivery.DirectedWindow') as controller,\
                patch('helpdesk.native_group_setup._point',side_effect=lambda control,frame,point:point):
            result=conversation.read_editor_all(original)
        self.assertEqual(result['editor_text'],'A\nB\nC\nD\nE')
        self.assertEqual(result['editor_visible_text'],original['editor_text'])
        self.assertEqual([call.args[-1] for call in controller.return_value.scroll.call_args_list],[-1,1,1,-1,-1])
        conversation.observe=Mock(return_value=dict(top,editor_text='unrelated'))
        with patch('helpdesk.wecom_window_delivery.DirectedWindow'),\
                patch('helpdesk.native_group_setup._point',side_effect=lambda control,frame,point:point):
            with self.assertRaisesRegex(ValueError,'OVERLAP_NOT_UNIQUE'):conversation.read_editor_all(original)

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
                          [('anchor-one',.979),('anchor-one',.999)],
                          [('same',.999)]*5):
                conversation.read_bubble=Mock(side_effect=words)
                self.assertFalse(conversation.appended_with_ocr_anchors(old,new))
            Image.new('RGB',(30,30),'black').save(after)
            self.assertFalse(conversation.appended_with_ocr_anchors(old,new))
            new=frame(after,new['boxes'])
            self.assertFalse(conversation.appended_with_ocr_anchors(old,new))


if __name__ == '__main__':unittest.main()
