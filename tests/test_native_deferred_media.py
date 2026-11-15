"""Anonymous receipt/duplicate guards. These are not real WeCom acceptance."""
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock,patch

from PIL import Image,ImageDraw

from helpdesk.wecom_native_history import NativeHistoryReader,validate_observation,history_time,scroll_overlap,verified_scroll,validate_native_header_pixels,NativeCursorNotVisible,image_box,thumbnail_pair
from helpdesk.native_group_scope import manual_reply_hold
from helpdesk.storage import Store
from helpdesk.service import Helpdesk,Incoming
from helpdesk.collector_storage import CollectorStore
from helpdesk.message_sources import NormalizedMessage,MessageBatch,SyncMode
from helpdesk import native_media


class DeferredSourceTests(unittest.TestCase):
    def test_simultaneous_thumbnail_shadow_calibration_keeps_content_and_all_thresholds(self):
        import random
        picture=Image.new('RGB',(140,300),'white');draw=ImageDraw.Draw(picture);rng=random.Random(13)
        for _ in range(800):
            x=rng.randrange(4,130);y=rng.randrange(4,290)
            draw.rectangle((x,y,x+3,y+2),fill='black')
        frame=Image.new('RGB',(350,330),'#f5f7fa');frame.paste(picture,(5,5));frame.paste(picture,(180,5))
        proof=thumbnail_pair(frame,[179,4,321,305],[5,5,145,305])
        self.assertIsNotNone(proof);self.assertEqual(proof['history_comparison_box'],[180,5,320,305])
        self.assertGreaterEqual(proof['correlation'],.93);self.assertLessEqual(proof['max_tile_error'],7)
        ImageDraw.Draw(frame).rectangle((190,80,300,180),fill='black')
        self.assertIsNone(thumbnail_pair(frame,[179,4,321,305],[5,5,145,305]))

    def test_white_paper_is_a_photo_and_plain_text_is_not(self):
        image=Image.new('RGB',(450,380),(245,247,250));draw=ImageDraw.Draw(image)
        draw.rounded_rectangle((3,7,142,306),radius=6,fill='white',outline='black')
        for y in range(20,290,13):draw.line((12,y,128,y),fill='black',width=1)
        self.assertEqual(image_box(image,0,0,450,380),[3,7,143,307])
        text=Image.new('RGB',(450,380),(245,247,250));draw=ImageDraw.Draw(text)
        for y in range(8,80,18):draw.text((4,y),'Please explain the marked answer.',fill='black')
        with self.assertRaisesRegex(ValueError,'ONE_NATIVE_IMAGE'):
            image_box(text,0,0,450,380)

    def test_native_header_requires_agreement_real_confidence_and_unchanged_source_pixels(self):
        from helpdesk.wecom_background import LocalOCR
        with TemporaryDirectory() as directory:
            root=Path(directory);private=root/'data/private';private.mkdir(parents=True)
            path=private/'native.png';image=Image.new('RGB',(100,50),'white');image.save(path)
            frame=dict(path=str(path),sha256=sha256(path.read_bytes()).hexdigest())
            reader=NativeHistoryReader.__new__(NativeHistoryReader);reader.root=root;reader.ocr=LocalOCR()
            expected='学生@微信11/1422:57:12';rows=[dict(text=expected,confidence=.999,box=[[0,0],[80,0],[80,20],[0,20]])]
            reader.ocr.read_lines=Mock(return_value=rows);box=[0,0,100,30]
            self.assertIsNone(reader._native_header_read(image,frame,box,0,expected,False))
            reader.ocr.read_lines.assert_not_called()
            read=reader._native_header_read(image,frame,box,0,expected,True)
            self.assertEqual(read[0]['confidence'],.999)
            proof=dict(header_ocr=read,header_box=box)
            validate_native_header_pixels(root,frame,proof)
            self.assertIsNone(reader._native_header_read(image,frame,box,1,'different',True))
            reader.ocr.read_lines.return_value=[dict(rows[0],confidence=.989)]
            self.assertIsNone(reader._native_header_read(image,frame,box,2,expected,True))
            Path(read[0]['native_header_pixels']['path']).write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError,'EVIDENCE_CHANGED'):validate_native_header_pixels(root,frame,proof)

    def test_changed_uncommitted_view_retries_once_from_the_identical_cursor(self):
        reader=NativeHistoryReader.__new__(NativeHistoryReader);result=dict(messages=[],last_position='original')
        reader._observe=Mock(side_effect=[ValueError('NATIVE_HISTORY_PAGE_CHANGED_BEFORE_SCROLL'),result])
        self.assertIs(reader.observe('original'),result)
        self.assertEqual([call.args for call in reader._observe.call_args_list],[('original',),('original',)])
        reader._observe=Mock(side_effect=ValueError('NATIVE_SOURCE_HEADER_CHANGED'))
        with self.assertRaisesRegex(ValueError,'HEADER_CHANGED'):reader.observe('original')
        self.assertEqual(reader._observe.call_count,1)

    def test_native_scroll_waits_for_actual_stable_pixels_and_rejects_continuous_change(self):
        with TemporaryDirectory() as directory:
            root=Path(directory);frames=[];window=dict(handle=1)
            for index,color in enumerate(('black','white','white','black')):
                path=root/f'{index}.png';Image.new('RGB',(100,500),color).save(path)
                frames.append(dict(path=str(path),window=window))
            reader=NativeHistoryReader.__new__(NativeHistoryReader);reader.root=root
            reader.recipe=dict(window=window,history_viewport=[0,0,100,500])
            with patch('helpdesk.wecom_native_history.capture',side_effect=frames[1:3]),patch('time.sleep'):
                self.assertEqual(reader._stable_history_capture(frames[0]),frames[2])
            with patch('helpdesk.wecom_native_history.capture',side_effect=[frames[1],frames[0]]*5) as captures,patch('time.sleep'):
                with self.assertRaisesRegex(ValueError,'SCROLL_NOT_STABLE'):reader._stable_history_capture(frames[0])
                self.assertEqual(captures.call_count,10)

    def test_long_image_keeps_every_actual_scroll_link_and_cached_frames_remain_hash_checked(self):
        import random
        with TemporaryDirectory() as directory:
            root=Path(directory);private=root/'data/private';private.mkdir(parents=True)
            picture=Image.new('RGB',(100,2000),'white');draw=ImageDraw.Draw(picture);rng=random.Random(93)
            for y in range(0,2000,13):
                for x in range(5,95,11):
                    if rng.randrange(2):draw.rectangle((x,y,x+6,y+6),fill='black')
            window=dict(handle=1);view=[0,0,100,989];frames=[];prior=None
            for index in range(15):
                path=private/f'frame-{index}.png';picture.crop((0,index*51,100,index*51+989)).save(path)
                frames.append(dict(path=str(path),sha256=sha256(path.read_bytes()).hexdigest(),window=window))
            for index in range(14):
                record=dict(direction=-1,prior_position_continuity=True,prior_native_position='original-committed',
                    history_viewport=view,before=frames[index],after=frames[index+1],prior_scroll_continuity=prior,
                    prior_cursor_headers=[dict(position='original-committed')] if index==0 else [])
                path=private/f'link-{index}.json';path.write_text(json.dumps(record),encoding='utf8')
                prior=dict(path=str(path),sha256=sha256(path.read_bytes()).hexdigest())
            recipe=dict(window=window,history_viewport=view)
            with patch('helpdesk.wecom_background.identity_matches',return_value=True):
                self.assertTrue(verified_scroll(root,prior,frames[-1],recipe,'original-committed'))
                self.assertTrue(verified_scroll(root,prior,frames[-1],recipe,'original-committed'))
                # Even after a cached success, an altered old frame cannot
                # become a new source-position proof through the cache.
                Image.new('RGB',(100,989),'white').save(frames[0]['path'])
                with self.assertRaisesRegex(ValueError,'EVIDENCE_CHANGED'):
                    verified_scroll(root,prior,frames[-1],recipe,'original-committed')

    def test_midnight_uses_the_actual_native_month_year_and_message_day(self):
        pin=date(2026,11,14)
        self.assertEqual(history_time('11/15 00:04:05',pin,'Asia/Tokyo',same_native_month=True),
            '2026-11-15T00:04:05+09:00')
        for label,continuous in [('11/15 00:04:05',False),('12/01 00:04:05',True)]:
            with self.assertRaises(ValueError):history_time(label,pin,'Asia/Tokyo',same_native_month=continuous)

    def test_single_digit_native_hours_keep_the_actual_date_separator(self):
        from helpdesk.wecom_native_history import split_native_header
        selected=date(2026,11,15)
        name,label=split_native_header('@微信 11/15 8:24:42')
        self.assertEqual(name,'@微信')
        self.assertEqual(history_time(label,selected,'Asia/Tokyo',same_native_month=True),'2026-11-15T08:24:42+09:00')
        self.assertEqual(history_time('11/11 1:24:42',selected,'Asia/Tokyo',same_native_month=True),'2026-11-11T01:24:42+09:00')
        with self.assertRaises(ValueError):history_time('11/111:24:42',selected,'Asia/Tokyo',same_native_month=True)

    def test_cursor_recovery_seeks_the_exact_committed_anchor_without_resetting_it(self):
        reader=NativeHistoryReader.__new__(NativeHistoryReader);reader.defer_media=True
        reader._cursor_seek={'committed':{}}
        missing=dict(messages=[],last_position='committed',position_continuity=False)
        recovered=dict(messages=[dict(position='later-real-header')],last_position='later-real-header')
        reader._observe_page=Mock(side_effect=[NativeCursorNotVisible(missing),recovered])
        reader._scroll_history=Mock(return_value=True)
        self.assertIs(reader.observe('committed'),recovered)
        self.assertEqual([call.args for call in reader._observe_page.call_args_list],[('committed',)]*2)
        reader._scroll_history.assert_called_once_with(missing,direction=1)

    def test_next_poll_reuses_only_a_validated_current_page_bridge(self):
        reader=NativeHistoryReader.__new__(NativeHistoryReader);reader.defer_media=True
        reader._last_scroll=dict(path='original-scroll-receipt',sha256='a'*64)
        missing=dict(messages=[],last_position='committed',position_continuity=False)
        recovered=dict(messages=[],last_position='committed',position_continuity=True)
        reader._observe_page=Mock(side_effect=[NativeCursorNotVisible(missing),recovered])
        reader._scroll_history=Mock(return_value=False)
        self.assertIs(reader.observe('committed'),recovered)
        reader._observe_page.assert_called_with('committed',continuity=reader._last_scroll)
        reader._scroll_history.assert_called_once_with(recovered)

    def test_restart_loads_only_the_same_recipe_and_committed_position_proof(self):
        with TemporaryDirectory() as directory:
            root=Path(directory);private=root/'data/private';private.mkdir(parents=True)
            recipe=dict(group_key='one',history_viewport=[0,0,100,500])
            source=private/'forward.json'
            record=dict(direction=-1,prior_position_continuity=True,prior_native_position='committed')
            source.write_text(json.dumps(record),encoding='utf8')
            proof=dict(path=str(source),sha256=sha256(source.read_bytes()).hexdigest())
            first=NativeHistoryReader(root,recipe);first._save_scroll_checkpoint(proof)
            second=NativeHistoryReader(root,recipe,defer_media=True)
            missing=dict(messages=[],last_position='committed',position_continuity=False)
            frame=private/'current.png';Image.new('RGB',(100,500),'white').save(frame)
            recovered=dict(messages=[],last_position='committed',position_continuity=True,
                evidence=dict(frame=dict(path=str(frame),sha256=sha256(frame.read_bytes()).hexdigest())))
            second._observe_page=Mock(side_effect=[NativeCursorNotVisible(missing),recovered])
            second._scroll_history=Mock(return_value=False)
            self.assertIs(second.observe('committed'),recovered)
            second._observe_page.assert_called_with('committed',continuity=proof)
            restoration=json.loads(frame.with_suffix('.restored-history-scroll.json').read_text(encoding='utf8'))
            self.assertEqual(restoration['position'],'committed')
            self.assertFalse(restoration['source_cursor_changed'])
            self.assertEqual(second._last_scroll,proof)
            self.assertIsNone(second._load_scroll_checkpoint('other-position'))
            changed=NativeHistoryReader(root,dict(recipe,group_key='other'))
            self.assertIsNone(changed._load_scroll_checkpoint('committed'))
            source.write_text('{}',encoding='utf8')
            self.assertIsNone(second._load_scroll_checkpoint('committed'))

    def test_restart_pointer_cannot_save_backward_or_unanchored_scroll_as_continuity(self):
        with TemporaryDirectory() as directory:
            root=Path(directory);private=root/'data/private';private.mkdir(parents=True)
            source=private/'scroll.json';reader=NativeHistoryReader(root,dict(group_key='one'))
            for direction,anchored in ((1,True),(-1,False)):
                source.write_text(json.dumps(dict(direction=direction,prior_position_continuity=anchored,
                    prior_native_position='committed')),encoding='utf8')
                reader._save_scroll_checkpoint(dict(path=str(source),sha256=sha256(source.read_bytes()).hexdigest()))
                self.assertFalse(reader._scroll_checkpoint.exists())

    def test_stale_bridge_still_requires_the_actual_committed_header(self):
        reader=NativeHistoryReader.__new__(NativeHistoryReader);reader.defer_media=True
        reader._cursor_seek={'committed':{}}
        reader._last_scroll=dict(path='stale-scroll-receipt',sha256='b'*64)
        missing=dict(messages=[],last_position='committed',position_continuity=False)
        recovered=dict(messages=[dict(position='next')],last_position='next')
        reader._observe_page=Mock(side_effect=[NativeCursorNotVisible(missing),
            ValueError('NATIVE_SCROLL_CURRENT_PAGE_CHANGED'),recovered])
        reader._scroll_history=Mock(return_value=True)
        self.assertIs(reader.observe('committed'),recovered)
        reader._scroll_history.assert_called_once_with(missing,direction=1)

    def test_page_overlap_requires_unique_shared_content(self):
        import random
        with TemporaryDirectory() as directory:
            root=Path(directory);page=Image.new('RGB',(500,1500),'white');draw=ImageDraw.Draw(page)
            rng=random.Random(17)
            for y in range(10,1480,20):
                for x in range(10,480,17):
                    if rng.randrange(3):draw.rectangle((x,y,x+rng.randrange(6,13),y+8),fill='black')
            first=root/'before.png';second=root/'after.png'
            page.crop((0,0,500,989)).save(first);page.crop((0,51,500,1040)).save(second)
            result=scroll_overlap(dict(path=str(first)),dict(path=str(second)),[0,0,500,989])
            self.assertEqual(result['shift'],51)
            Image.new('RGB',(500,989),'white').save(second)
            self.assertIsNone(scroll_overlap(dict(path=str(first)),dict(path=str(second)),[0,0,500,989]))

    def test_repeated_image_top_is_only_a_candidate_search_and_full_overlap_stays_unique(self):
        import random
        with TemporaryDirectory() as directory:
            root=Path(directory);page=Image.new('RGB',(500,1500),'white');draw=ImageDraw.Draw(page)
            for x in range(20,480,40):draw.rectangle((x,0,x+10,1499),fill='black')
            rng=random.Random(31)
            for y in range(700,1490,17):
                for x in range(12,480,19):
                    if rng.randrange(3):draw.rectangle((x,y,x+rng.randrange(5,14),y+9),fill='black')
            first=root/'before.png';second=root/'after.png'
            page.crop((0,0,500,989)).save(first);page.crop((0,51,500,1040)).save(second)
            result=scroll_overlap(dict(path=str(first)),dict(path=str(second)),[0,0,500,989])
            self.assertIsNotNone(result);self.assertLessEqual(abs(result['shift']-51),1)
            # Repetition across the whole overlap still supplies no source
            # position proof, regardless of high top-strip correlations.
            repeated=Image.new('RGB',(500,1040),'white');draw=ImageDraw.Draw(repeated)
            for x in range(20,480,40):draw.rectangle((x,0,x+10,1039),fill='black')
            repeated.crop((0,0,500,989)).save(first);repeated.crop((0,51,500,1040)).save(second)
            self.assertIsNone(scroll_overlap(dict(path=str(first)),dict(path=str(second)),[0,0,500,989]))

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
