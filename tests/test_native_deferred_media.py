"""Anonymous receipt/duplicate guards. These are not real WeCom acceptance."""
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock,patch

from PIL import Image,ImageDraw

from helpdesk.wecom_native_history import NativeHistoryReader,validate_observation
from helpdesk.native_group_scope import manual_reply_hold
from helpdesk.storage import Store
from helpdesk.service import Helpdesk,Incoming
from helpdesk.collector_storage import CollectorStore
from helpdesk.message_sources import NormalizedMessage,MessageBatch,SyncMode
from helpdesk import native_media


class DeferredSourceTests(unittest.TestCase):
    def test_receiving_an_image_never_waits_for_cache_or_claims_an_original(self):
        with TemporaryDirectory() as directory:
            root=Path(directory);folder=root/'data/private';folder.mkdir(parents=True)
            path=folder/'anonymous.png';picture=Image.new('RGB',(800,600),'#eeeeee')
            ImageDraw.Draw(picture).rectangle((15,45,200,220),fill='#202020');picture.save(path)
            window=dict(handle=1,process_id=2,process='WXWork')
            frame=dict(path=str(path),sha256=sha256(path.read_bytes()).hexdigest(),window=window,
                backend='WIN32_PRINTWINDOW',input_performed=False)
            recipe=dict(window=window,history_viewport=[0,0,400,600],ui_timezone='Asia/Tokyo',
                student_names=['学生@微信'],header_name='匿名答疑群',group_key='anonymous',
                account_hash='a'*64,calendar={},cache_root='not-an-existing-cache')
            row=dict(text='学生@微信11/14 22:57:12',confidence=.9999,
                box=[[15,20],[350,20],[350,40],[15,40]])
            ocr=Mock();ocr.read.return_value=[row]
            native=Mock();native.focus_window.return_value=dict(process='unrelated',handle=5)
            with patch('helpdesk.wecom_native_history.selected_calendar',return_value=date(2026,11,14)),\
                    patch('helpdesk.wecom_native_history.capture',return_value=frame),\
                    patch('helpdesk.wecom_native.NativeWeComTransport',return_value=native),\
                    patch('helpdesk.wecom_background.identity_matches',return_value=True),\
                    patch('helpdesk.wecom_image_cache.WeComImageCache',side_effect=AssertionError('cache must not gate receive')):
                observed=NativeHistoryReader(root,recipe,ocr=ocr,defer_media=True).observe()
                self.assertEqual(len(observed['messages']),1)
                item=observed['messages'][0]
                self.assertEqual(item['sent_at'],'2026-11-14T22:57:12+09:00')
                self.assertEqual(item['message_type'],'image')
                self.assertNotIn('image_candidates',item)
                validate_observation(observed,root)
                item['image_candidates']=[dict(path='invented-original.jpg')]
                with self.assertRaisesRegex(ValueError,'CANNOT_CLAIM_READY_MEDIA'):
                    validate_observation(observed,root)

    def test_scrolling_keeps_the_original_cursor_and_stops_when_page_does_not_move(self):
        reader=NativeHistoryReader.__new__(NativeHistoryReader);reader.defer_media=True
        first=dict(messages=[],last_position='actual-old-header')
        second=dict(messages=[],last_position='actual-old-header')
        third=dict(messages=[dict(position='actual-next-header')],last_position='actual-next-header')
        reader._observe_page=Mock(side_effect=[first,second,third])
        reader._scroll_history=Mock(return_value=True)
        self.assertIs(reader.observe('actual-old-header'),third)
        self.assertEqual([call.args for call in reader._observe_page.call_args_list],
            [('actual-old-header',)]*3)
        reader._observe_page=Mock(return_value=first);reader._scroll_history=Mock(return_value=False)
        self.assertIs(reader.observe('actual-old-header'),first)
        reader._observe_page.assert_called_once_with('actual-old-header')


class ManualHoldTests(unittest.TestCase):
    def test_manual_ack_holds_only_its_original_student_time_and_purpose_without_marking_sent(self):
        with TemporaryDirectory() as directory:
            root=Path(directory);folder=root/'data/private/production';folder.mkdir(parents=True)
            evidence=folder/'anonymous-frame.png';evidence.write_bytes(b'anonymous actual-proof boundary test')
            store=Store(root/'business.db')
            try:
                binding=Helpdesk(store).bind('room','student','学生',verified=True)
                outcome=Helpdesk(store).ingest(Incoming(binding,'literal question',source_sent_at='2026-11-14T22:57:12+09:00',
                    source_time_evidence=dict(source='operator_verified_original',message_locator='anonymous-unit',
                        evidence={'unit_fixture':True})))
                ack=dict(store.one("SELECT * FROM outbox WHERE message_id=? AND purpose='ACK'",(outcome.message_id,)))
                claim=dict(group_key='room',student_name='学生',hold_from='2026-11-14T22:57:00+09:00',
                    hold_until='2026-11-14T22:58:00+09:00',hold_purposes=['ACK'],
                    evidence_path=str(evidence),evidence_sha256=sha256(evidence.read_bytes()).hexdigest())
                (folder/'manual-reply-holds.json').write_text(json.dumps(dict(format_version=1,
                    confirmed_by='user',claims=[claim])),encoding='utf8')
                self.assertEqual(manual_reply_hold(store,ack,root),claim)
                self.assertIsNone(manual_reply_hold(store,dict(ack,purpose='ANSWER'),root))
                self.assertEqual(store.one('SELECT state FROM outbox WHERE id=?',(ack['id'],))[0],'PENDING')
                evidence.write_bytes(b'changed')
                with self.assertRaisesRegex(ValueError,'EVIDENCE_CHANGED'):manual_reply_hold(store,ack,root)
            finally:store.close()


class LocalMediaTests(unittest.TestCase):
    def test_real_file_archive_is_idempotent_source_bound_and_rejects_changed_bytes(self):
        with TemporaryDirectory() as directory:
            root=Path(directory);private=root/'data/private';private.mkdir(parents=True)
            cache=private/'cache';month=cache/'2026-11';month.mkdir(parents=True)
            photo=Image.new('RGB',(700,1100),'white');draw=ImageDraw.Draw(photo)
            for y in range(20,1070,36):
                for x in range(15,680,27):
                    draw.rectangle((x,y,x+13+(y//36)%8,y+18),fill=('black' if (x+y)%5 else '#555555'))
            photo.save(month/'anonymous.png')
            frame_path=private/'source.png';frame=Image.new('RGB',(800,600),'#eeeeee')
            frame.paste(photo.resize((210,330)),(20,20));frame.save(frame_path)
            capture=dict(path=str(frame_path),sha256=sha256(frame_path.read_bytes()).hexdigest())
            item=dict(position='anonymous-position',sender_display_name='学生')
            evidence=dict(frame=capture,selected_date='2026-11-14',recipe=dict(cache_root=str(cache),
                cache_index=str(private/'index')),message_proofs={item['position']:dict(image_box=[20,20,230,350])})
            collector=CollectorStore(private/'collector.db')
            message=NormalizedMessage(source_type='windows_gui',room_id='room',sender_id='student',
                room_name='匿名群',sender_display_name='学生',message_type='image',media_id=item['position'],
                raw_content='[图片]',raw_payload=dict(observation=evidence,item=item))
            collector.persist_batch('anonymous',SyncMode.LIVE,MessageBatch((message,),'one',False),None)
            source_before=dict(collector.get_message(message.message_id))
            config=dict(collector=dict(database=str(collector.path)))
            with patch('helpdesk.native_media._source',return_value=(evidence,item)):
                files=native_media.acquire(root,config,message.message_id,lambda:None)
                self.assertEqual(len(files),1)
                self.assertFalse(files[0]['original_archive_verified'])
                self.assertEqual(dict(collector.get_message(message.message_id)),source_before)
                with patch('helpdesk.wecom_image_cache.WeComImageCache.refresh',side_effect=AssertionError('completed media must be reused')):
                    self.assertEqual(native_media.acquire(root,config,message.message_id,lambda:None),files)
                Path(files[0]['path']).write_bytes(b'changed image bytes')
                with self.assertRaisesRegex(ValueError,'ARCHIVE_CHANGED'):
                    native_media.attachments(root,collector,collector.get_message(message.message_id))


if __name__=='__main__':unittest.main()
