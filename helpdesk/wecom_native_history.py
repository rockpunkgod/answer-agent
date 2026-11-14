"""Read native WeCom history fields and already-local images without activation.

Only explicitly selected native calendar dates supply a year. Message clocks
come from the adjacent history field; cache dates and capture clocks never do.
Names remain local display-name bindings, never claimed platform account IDs.
"""
from datetime import date, datetime
from hashlib import sha256
import json
from pathlib import Path
import re

from .message_sources import business_zone
from .mcp_test_delivery import pixel_hash
from .storage import encode, now
from .wecom_background import capture, LocalOCR


def checked_file(path, digest, root):
    path=Path(path).resolve(strict=True)
    if not path.is_relative_to(Path(root).resolve()/ 'data/private') or sha256(path.read_bytes()).hexdigest()!=digest:
        raise ValueError('NATIVE_SOURCE_EVIDENCE_CHANGED')
    return path


def selected_calendar(root, recipe):
    pin=recipe['calendar'];path=checked_file(pin['path'],pin['sha256'],root)
    value=json.loads(path.read_text(encoding='utf8'))
    selected=date.fromisoformat(value['requested_date'])
    month=value['actual_month_ocr'];day=value['actual_day_ocr']
    if (re.sub(r'\s+','',month['text'])!=f'{selected.year}年{selected.month}月'
            or day['text']!=str(selected.day) or min(month['confidence'],day['confidence'])<.99
            or value['ui_timezone']!=recipe['ui_timezone']):
        raise ValueError('ACTUAL_SELECTED_CALENDAR_DATE_REQUIRED')
    for frame in (*value['calendar_frames'],value['filtered_frame']):
        checked_file(frame['path'],frame['sha256'],root)
    if value.get('verified_selection'):
        actual=value['verified_selection']
        if actual['day']!=selected.day:raise ValueError('NATIVE_CALENDAR_SELECTED_DAY_CHANGED')
        checked_file(actual['frame']['path'],actual['frame']['sha256'],root)
        checked_file(actual['number_path'],actual['number_sha256'],root)
    if value['filtered_frame']['window']['process_id']!=recipe['window']['process_id']:
        raise ValueError('CALENDAR_CLIENT_PROCESS_CHANGED')
    return selected


def history_time(label, selected, timezone_name):
    text=re.sub(r'\s+','',label).replace('：',':')
    match=re.fullmatch(r'(\d{1,2})/(\d{1,2})(\d{2}):(\d{2}):(\d{2})',text)
    if not match or tuple(map(int,match.groups()[:2]))!=(selected.month,selected.day):
        raise ValueError('HISTORY_FIELD_OUTSIDE_SELECTED_NATIVE_DATE')
    return datetime(selected.year,selected.month,selected.day,*map(int,match.groups()[2:]),
                    tzinfo=business_zone(timezone_name)).isoformat()


def image_box(image, left, top, right, bottom):
    """A full connected native thumbnail, bounded by its two adjacent headers."""
    import cv2,numpy as np
    crop=np.asarray(image.crop((left,top,right,bottom)).convert('RGB'))
    background=np.median(crop[:, -4:, :].reshape(-1,3),axis=0)
    mask=(np.max(np.abs(crop.astype(float)-background),axis=2)>20).astype('uint8')
    count,_,stats,_=cv2.connectedComponentsWithStats(mask,8)
    choices=[]
    for x,y,width,height,area in stats[1:]:
        if width>=100 and height>=60 and area>width*height*.7 and y<25:
            choices.append([left+int(x),top+int(y),left+int(x+width),top+int(y+height)])
    if len(choices)!=1:raise ValueError('ONE_NATIVE_IMAGE_BELOW_ACTUAL_HEADER_REQUIRED')
    return choices[0]


def archive_pool(cache,result,position,output_root):
    """Preserve every ambiguous encoding; do not select or claim an original."""
    from .wecom_image_cache import _decode
    if result['status']!='AMBIGUOUS_CONTENT_VERSIONS' or not 2<=result['full_size_content_groups']<=4:
        raise ValueError('BOUNDED_UNRESOLVED_CACHE_VARIANTS_REQUIRED')
    folder=Path(output_root).resolve()/sha256(position.encode()).hexdigest();folder.mkdir(parents=True,exist_ok=True)
    files={}
    for item in result['matches']:
        if max(item['width'],item['height'])<1000 or item['sha256'] in files:continue
        raw,_,metadata=_decode(cache._path(item['relative_path']))
        if metadata['sha256']!=item['sha256']:raise ValueError('CACHE_VARIANT_CHANGED')
        path=folder/(item['sha256']+{'JPEG':'.jpg','PNG':'.png','WEBP':'.webp'}[metadata['format']])
        if path.exists():
            if sha256(path.read_bytes()).hexdigest()!=item['sha256']:raise ValueError('CACHE_ARCHIVE_CHANGED')
        else:
            with path.open('xb') as stream:stream.write(raw)
        files[item['sha256']]=dict(path=str(path),sha256=item['sha256'],
            provenance='UNRESOLVED_FULL_SIZE_CLIENT_CACHE_ENCODING; not verified sender-original bytes',
            original_archive_verified=False,source_position=position)
    ordered=[files[key] for key in sorted(files)]
    receipt=folder/'unresolved-cache-pool.json'
    record=dict(acquisition='LOCAL_CACHE_VISUAL_CANDIDATE_POOL',source_position=position,
        candidates=ordered,matching=result,original_archive_verified=False,
        original_encoding_unresolved=True,requires_print_content_agreement=True,acquired_at=now())
    if receipt.exists():
        saved=json.loads(receipt.read_text(encoding='utf8'))
        if saved['candidates']!=ordered:raise ValueError('ORIGINAL_CACHE_CANDIDATE_POOL_CHANGED')
    else:
        with receipt.open('x',encoding='utf8') as stream:json.dump(record,stream,ensure_ascii=False,indent=2)
    return ordered


def refine_thumbnail(cache,image,box):
    """Resolve one-pixel native shadows; retain the entire printed interior.

    This calibrates image edges only. Normal cache.match still applies all
    existing content/ambiguity thresholds to the resulting unchanged crop.
    """
    from itertools import product
    from .wecom_image_cache import _decode,_hash,similarity
    state=json.loads(cache.index_path.read_text(encoding='utf8'))
    approximate=image.crop(box).convert('RGB');target=int(_hash(approximate),16)
    candidates={}
    for key,metadata in state['files'].items():
        if abs((metadata['width']/metadata['height'])/(approximate.width/approximate.height)-1)>.025:continue
        if (target^int(metadata['dhash'],16)).bit_count()>28 or metadata['sha256'] in candidates:continue
        _,candidate,current=_decode(cache._path(key))
        if current['sha256']==metadata['sha256']:candidates[metadata['sha256']]=candidate
    if len(candidates)>20:raise ValueError('NATIVE_THUMBNAIL_EDGE_CALIBRATION_AMBIGUOUS')
    best=None
    for offset in product((-1,0,1),repeat=4):
        current=[v+d for v,d in zip(box,offset)]
        if current[0]<0 or current[1]<0 or current[2]>image.width or current[3]>image.height:continue
        bubble=image.crop(current).convert('RGB')
        for candidate in candidates.values():
            score=similarity(bubble,candidate)
            if not score or score['correlation']<.96 or score['mean_absolute_error']>6 or score['max_tile_error']>10:continue
            order=(score['correlation'],-score['mean_absolute_error'],-sum(abs(v) for v in offset))
            if best is None or order>best[0]:best=(order,current)
    return best[1] if best else box


class NativeHistoryReader:
    def __init__(self,root,recipe,*,ocr=None,defer_media=False):
        self.root=Path(root).resolve();self.recipe=recipe;self.ocr=ocr or LocalOCR()
        self.defer_media=defer_media

    def main_image(self,image,frame,cache,history_box,student):
        """Join two simultaneous native views, then keep strict cache matching.

        The history panel uses a different thumbnail renderer. A unique main
        bubble with its own actual sender header supplies the cache-comparison
        pixels; history still supplies the original second-precision clock.
        """
        from .wecom_image_cache import similarity,_hash
        rows=self.ocr.read(frame['path']);view=self.recipe['chat_viewport']
        names=[r for r in rows if re.sub(r'\s+','',r['text'])==student
            and r['confidence']>=.99 and view[0]<min(p[0] for p in r['box'])<view[0]+80
            and view[1]<min(p[1] for p in r['box'])<view[3]]
        names.sort(key=lambda r:min(p[1] for p in r['box']))
        history=image.crop(history_box).convert('RGB');matches=[]
        for index,row in enumerate(names):
            top=int(max(p[1] for p in row['box']))+2
            bottom=int(min(p[1] for p in names[index+1]['box']))-8 if index+1<len(names) else view[3]
            try:box=refine_thumbnail(cache,image,image_box(image,view[0],top,view[2],bottom))
            except ValueError:continue
            main=image.crop(box).convert('RGB');score=similarity(history,main)
            distance=(int(_hash(history),16)^int(_hash(main),16)).bit_count()
            # This only links two simultaneously visible client thumbnails.
            # Original cache.match thresholds remain unchanged below.
            if (not score or score['correlation']<.93 or score['mean_absolute_error']>4
                    or score['max_tile_error']>7 or distance>8):continue
            result=cache.match(frame['path'],box,frame_sha256=frame['sha256'])
            if result['status'] not in ('MATCHED_FULL_SIZE_CACHE','MATCHED_EQUIVALENT_CACHE_VARIANTS','AMBIGUOUS_CONTENT_VERSIONS'):continue
            result['native_dual_view_association']=dict(history_image_box=history_box,
                main_image_box=box,main_adjacent_sender=row,hash_distance=distance,**score)
            matches.append(result)
        if len(matches)!=1:raise ValueError('UNIQUE_NATIVE_SAME_SENDER_DUAL_VIEW_IMAGE_REQUIRED')
        return matches[0]

    def observe(self,after_position=None):
        observed=self._observe_page(after_position)
        if not self.defer_media or after_position is None or observed['messages']:return observed
        # Read every overlapping native page, rather than remaining forever on
        # a completed old viewport. The original cursor must stay visible.
        for _ in range(4):
            if not self._scroll_history(observed):return observed
            following=self._observe_page(observed['last_position'])
            following['paging_progress']=True
            if following['messages']:return following
            observed=following
        return observed

    def _scroll_history(self,observed):
        from PIL import Image
        from .locking import resource_lock
        from .wecom_background import DirectedWindow,select_bound_conversation,identity_matches
        recipe=self.recipe;before=observed['evidence']['frame'];view=recipe['history_viewport']
        def page(frame):
            with Image.open(frame['path']) as image:return pixel_hash(image,view)
        with resource_lock(self.root/'data/windows-interactive-desktop.lock'):
            current=select_bound_conversation(self.root,recipe,self.ocr)
            if page(current)!=page(before):raise ValueError('NATIVE_HISTORY_PAGE_CHANGED_BEFORE_SCROLL')
            controller=DirectedWindow(self.root,current,guard=lambda:None)
            # WM_MOUSEWHEEL is delivered to this bound window. It never moves
            # the host pointer or injects global keyboard/mouse input.
            from .native_group_delivery import NativeGroupDelivery
            with controller.native._physical_coordinates():
                point=NativeGroupDelivery._point(controller,current,
                    [(view[0]+view[2])//2,(view[1]+view[3])//2])
                controller.scroll(point,-1)
            after=capture(self.root,recipe['window']['handle'])
            with Image.open(after['path']) as image:
                if not all(identity_matches(image,recipe,key) for key in ('header','account')):
                    raise ValueError('NATIVE_HISTORY_IDENTITY_CHANGED_AFTER_SCROLL')
            changed=page(after)!=page(current)
            record=dict(before=current,after=after,history_viewport=view,client_point=point,changed=changed,
                system_input_injected=False,foreground_activation_requested=False,clipboard_accessed=False)
            Path(after['path']).with_suffix('.history-scroll.json').write_text(
                json.dumps(record,ensure_ascii=False,indent=2),encoding='utf8')
            return changed

    def _observe_page(self,after_position=None):
        from PIL import Image
        from .wecom_image_cache import WeComImageCache
        from .wecom_tools import classify_names
        from .wecom_native import NativeWeComTransport
        recipe=self.recipe;selected=selected_calendar(self.root,recipe)
        native=NativeWeComTransport({},self.root,guard=lambda:None)
        native._interactive_desktop()
        foreground=native.focus_window()
        from .locking import resource_lock
        with resource_lock(self.root/'data/windows-interactive-desktop.lock'):
            if recipe.get('background_restore') is True:
                from .wecom_background import restore_bound_background
                restore_bound_background(self.root,recipe)
            if recipe.get('sidebar_viewport'):
                from .wecom_background import select_bound_conversation
                frame=select_bound_conversation(self.root,recipe,self.ocr)
            else:frame=capture(self.root,recipe['window']['handle'])
        if frame['window']!=recipe['window']:raise ValueError('NATIVE_SOURCE_WINDOW_CHANGED')
        # PrintWindow is read-only and bound to this exact client. The user may
        # keep moving the pointer, copying text or switching other applications.
        # Stop only for actual WeCom use; preserve the true capture flags.
        if foreground['process']=='WXWork' or native.focus_window()['process']=='WXWork':
            raise ValueError('WECOM_IN_USE_BY_OPERATOR')
        with Image.open(frame['path']) as image:
            for name in ('header','account'):
                from .wecom_background import identity_matches
                if not identity_matches(image,recipe,name):
                    raise ValueError('NATIVE_SOURCE_'+name.upper()+'_CHANGED')
            view=recipe['history_viewport'];path=Path(frame['path']).with_suffix('.history-native.png')
            image.crop(view).save(path)
            rows=self.ocr.read(path)
            headers=[]
            pattern=re.compile(r'^(.+?)(\d{1,2}/\d{1,2}\s*\d{2}:\d{2}:\d{2})$')
            for row in rows:
                text=re.sub(r'\s+','',row['text']);match=pattern.fullmatch(text)
                if not match:continue
                y=int(min(p[1] for p in row['box']))+view[1]
                end=int(max(p[1] for p in row['box']))+view[1]+2
                headers.append(dict(name=match[1],label=match[2],y=y,end=end,ocr=row))
            headers.sort(key=lambda h:h['y']);messages=[];proofs={};occurrences=set();page_headers=[]
            cache=None;scanned_position=after_position
            anchored=after_position is None
            cache_ready=False
            for i,header in enumerate(headers):
                # Native history may retain neighboring dates after a calendar
                # jump. Only rows matching the actual selected date are read.
                try:sent=history_time(header['label'],selected,recipe['ui_timezone'])
                except ValueError:continue
                name=header['name']
                if recipe.get('receive_all_external_students'):
                    is_student=name.endswith('@微信') and name not in recipe.get('excluded_sender_names',[])
                else:is_student=name in recipe['student_names']
                name=name.removesuffix('@微信')
                classification=classify_names(recipe['header_name'],name)
                position=('wecom-history:' if is_student else 'wecom-page:')+sha256(encode([
                    recipe.get('account_binding_key',recipe['account_hash']),classification['group_key'],name,sent]).encode()).hexdigest()
                page_headers.append(dict(position=position,native_header=header['ocr']))
                if position in occurrences:raise ValueError('SAME_SECOND_NATIVE_OCCURRENCES_AMBIGUOUS')
                occurrences.add(position)
                if not anchored:
                    if position==after_position:anchored=True
                    continue
                if not is_student:
                    # A teacher header is only an opaque paging anchor. It is
                    # not a student, ACK, delivery time or performance record.
                    scanned_position=position
                    continue
                # Re-read small metadata separately at 4x; no thumbnail OCR is
                # used to manufacture student words or a timestamp.
                header_box=[view[0]+15,header['y']-2,view[2]-5,header['end']+2]
                agreeing_reads=False
                for scale in (4,2,3):
                    hp=Path(frame['path']).with_suffix('.header-'+str(i)+'-'+str(scale)+'x.png')
                    image.crop(header_box).resize(((header_box[2]-header_box[0])*scale,(header_box[3]-header_box[1])*scale)).save(hp)
                    exact=self.ocr.read(hp)
                    combined=''.join(re.sub(r'\s+','',r['text']) for r in exact)
                    agreeing_reads |= combined==header['name']+re.sub(r'\s+','',header['label'])
                    if (combined==header['name']+re.sub(r'\s+','',header['label'])
                            and min((r['confidence'] for r in exact),default=0)>=.99):break
                else:
                    # Enlargement can lower OCR confidence for rare names.
                    # An independent matching read plus the actual full-frame
                    # metadata at the unchanged .99 threshold is sufficient.
                    if agreeing_reads and header['ocr']['confidence']>=.99:exact=[header['ocr']]
                    else:raise ValueError('NATIVE_HISTORY_NAME_AND_SECOND_PRECISION_REQUIRED')
                if (recipe.get('receive_after') and datetime.fromisoformat(sent)<datetime.fromisoformat(recipe['receive_after'])
                        and not any(e['student_name']==name and e['sent_at']==sent for e in recipe.get('selected_requests',[]))):
                    scanned_position=position
                    continue  # A receive boundary, never a substituted message clock.
                bottom=headers[i+1]['y']-8 if i+1<len(headers) else view[3]-8
                try:detected_box=image_box(image,view[0]+15,header['end']+2,view[2]-8,bottom)
                except ValueError as error:
                    if str(error)!='ONE_NATIVE_IMAGE_BELOW_ACTUAL_HEADER_REQUIRED':raise
                    text_box=[view[0]+15,header['end']+2,view[2]-8,bottom]
                    tp=Path(frame['path']).with_suffix('.text-'+str(i)+'.png')
                    image.crop(text_box).resize(((text_box[2]-text_box[0])*3,(text_box[3]-text_box[1])*3)).save(tp)
                    text_rows=self.ocr.read(tp)
                    if not text_rows:continue
                    if min(r['confidence'] for r in text_rows)<.99:raise ValueError('NATIVE_TEXT_NOT_CLEAR')
                    text='\n'.join(r['text'] for r in text_rows)
                    messages.append(dict(position=position,text=text,sender_id=classification['student_key'],
                        sender_display_name=name,sent_at=sent,full_time_verified=True,sender_identity_verified=True,
                        consecutive_header_verified=True,platform_identity_verified=False,message_type='text',
                        is_self=False,sender_role='student',is_test_data=recipe.get('test_only') is True,
                        context={'native_source_position':position}))
                    proofs[position]=dict(header_box=header_box,header_ocr=exact,source_label=header['label'],
                        text_box=text_box,text_rows=text_rows,text_path=str(tp),text_sha256=sha256(tp.read_bytes()).hexdigest(),calendar_evidence=recipe['calendar'])
                    continue
                if self.defer_media:
                    if detected_box[3]>=bottom-2:
                        break  # A cropped image is not a complete comparison target.
                    # Persist actual source facts before slow/absent cache work.
                    # This is an image receipt, never an original-image claim.
                    messages.append(dict(position=position,text='[图片]',sender_id=classification['student_key'],
                        sender_display_name=name,sent_at=sent,full_time_verified=True,sender_identity_verified=True,
                        consecutive_header_verified=True,platform_identity_verified=False,message_type='image',
                        media_id=position,is_self=False,sender_role='student',is_test_data=recipe.get('test_only') is True,
                        context={'native_source_position':position}))
                    proofs[position]=dict(header_box=header_box,header_ocr=exact,source_label=header['label'],
                        image_box=detected_box,image_region=[view[0]+15,header['end']+2,view[2]-8,bottom],
                        media_state='WAITING_LOCAL_CACHE',calendar_evidence=recipe['calendar'])
                    continue
                if not cache_ready:
                    cache=WeComImageCache(recipe['cache_root'],recipe.get('cache_index',self.root/'data/private/production/cache-index'))
                    cache.refresh(month=selected.strftime('%Y-%m'));cache_ready=True
                box=refine_thumbnail(cache,image,detected_box)
                match=cache.match(frame['path'],box,frame_sha256=frame['sha256'])
                if match['status']=='NO_MATCH':match=self.main_image(image,frame,cache,box,header['name'])
                match_path=Path(frame['path']).with_suffix('.image-match-'+str(i)+'.json')
                match_path.write_text(json.dumps(dict(match,header=header,verified_header=exact),ensure_ascii=False,indent=2),encoding='utf8')
                if match['status'] not in ('MATCHED_FULL_SIZE_CACHE','MATCHED_EQUIVALENT_CACHE_VARIANTS','AMBIGUOUS_CONTENT_VERSIONS'):
                    raise ValueError('NATIVE_IMAGE_'+match['status']+':'+str(match_path))
                if match['status']=='AMBIGUOUS_CONTENT_VERSIONS':
                    attachments=archive_pool(cache,match,position,self.root/'data/private/production/attachments')
                else:
                    saved=cache.archive(match,observation_id=position,group_name=recipe['header_name'],
                        student_name=name,output_root=self.root/'data/private/production/attachments')
                    attachments=[dict(path=saved['path'],sha256=saved['sha256'],provenance=saved['provenance'],
                        original_archive_verified=False,source_position=position)]
                messages.append(dict(position=position,text='[图片]',sender_id=classification['student_key'],
                    sender_display_name=name,sent_at=sent,full_time_verified=True,sender_identity_verified=True,
                    consecutive_header_verified=True,platform_identity_verified=False,message_type='image',
                    media_id=position,is_self=False,sender_role='student',is_test_data=recipe.get('test_only') is True,
                    image_candidates=attachments,context={'native_source_position':position}))
                proofs[position]=dict(header_box=header_box,header_ocr=exact,source_label=header['label'],
                    image_box=box,image_match_status=match['status'],calendar_evidence=recipe['calendar'],
                    media_evidence_path=str(match_path),media_evidence_sha256=sha256(match_path.read_bytes()).hexdigest())
        if not anchored:raise ValueError('NATIVE_HISTORY_CURSOR_NOT_VISIBLE_NO_REWIND')
        return dict(provenance='wecom_win32',room_id=recipe['group_key'],room_name=recipe['header_name'],
            foreground=foreground['handle']==frame['window']['handle'],desktop_unlocked=True,position_continuity=True,
            last_position=messages[-1]['position'] if messages else scanned_position or 'EMPTY_SELECTED_DATE',messages=messages,
            evidence=dict(backend='WIN32_PRINTWINDOW_NATIVE_HISTORY',frame=frame,recipe=recipe,
                          selected_date=selected.isoformat(),message_proofs=proofs,page_cursor_headers=page_headers))


def validate_observation(observation,root):
    """Concrete native evidence boundary; no fabricated foreground/MCP claim."""
    from PIL import Image
    evidence=observation.get('evidence') or {};frame=evidence.get('frame') or {};recipe=evidence.get('recipe') or {}
    if (evidence.get('backend')!='WIN32_PRINTWINDOW_NATIVE_HISTORY' or frame.get('backend')!='WIN32_PRINTWINDOW'
            or frame.get('input_performed') is not False or frame.get('window')!=recipe.get('window')
            or observation.get('room_id')!=recipe.get('group_key') or observation.get('room_name')!=recipe.get('header_name')):
        raise ValueError('REAL_NATIVE_HISTORY_EVIDENCE_REQUIRED')
    path=checked_file(frame['path'],frame['sha256'],root);selected_calendar(root,recipe)
    with Image.open(path) as image:
        for key in ('header','account'):
            from .wecom_background import identity_matches
            if not identity_matches(image,recipe,key):raise ValueError('NATIVE_SOURCE_IDENTITY_CHANGED')
    for item in observation['messages']:
        proof=evidence['message_proofs'].get(item['position'])
        if not proof or history_time(proof['source_label'],date.fromisoformat(evidence['selected_date']),recipe['ui_timezone'])!=item['sent_at']:
            raise ValueError('NATIVE_ORIGINAL_TIMESTAMP_EVIDENCE_REQUIRED')
        actual=''.join(re.sub(r'\s+','',r['text']) for r in proof['header_ocr'])
        if (actual!=item['sender_display_name']+'@微信'+re.sub(r'\s+','',proof['source_label'])
                or min(r['confidence'] for r in proof['header_ocr'])<.99):
            raise ValueError('NATIVE_ORIGINAL_SENDER_EVIDENCE_REQUIRED')
        if item['message_type']=='text':
            checked_file(proof['text_path'],proof['text_sha256'],root)
            if (item['text']!='\n'.join(r['text'] for r in proof['text_rows'])
                    or min((r['confidence'] for r in proof['text_rows']),default=0)<.99):
                raise ValueError('NATIVE_ORIGINAL_TEXT_CHANGED')
            continue
        if proof.get('media_state')=='WAITING_LOCAL_CACHE':
            if (item.get('image_candidates') or item.get('local_media_path') or item.get('media_hash')
                    or item.get('media_id')!=item['position'] or item.get('text')!='[图片]'):
                raise ValueError('PENDING_NATIVE_IMAGE_CANNOT_CLAIM_READY_MEDIA')
            with Image.open(path) as image:
                if image_box(image,*proof['image_region'])!=proof['image_box']:
                    raise ValueError('NATIVE_IMAGE_BUBBLE_EVIDENCE_CHANGED')
            continue
        media=json.loads(checked_file(proof['media_evidence_path'],proof['media_evidence_sha256'],root).read_text(encoding='utf8'))
        hashes={v['sha256'] for v in media['matches'] if max(v['width'],v['height'])>=1000}
        if (media['frame']!=frame['path'] or media['frame_sha256']!=frame['sha256']
                or {v['sha256'] for v in item['image_candidates']}!=hashes
                or any(v.get('source_position')!=item['position'] or v.get('original_archive_verified') is not False for v in item['image_candidates'])):
            raise ValueError('NATIVE_IMAGE_SOURCE_CANDIDATES_CHANGED')


class NativeHistorySource:
    """Original Collector factory over the same background native reader."""
    def __init__(self,config):
        from .runtime_paths import workspace_root
        self.root=workspace_root();settings=config['source']
        self.recipe_path=Path(settings['recipe']).resolve(strict=True)
        if not self.recipe_path.is_relative_to(self.root/'data/private'):
            raise ValueError('PRIVATE_NATIVE_SOURCE_RECIPE_REQUIRED')
        self.recipe=json.loads(self.recipe_path.read_text(encoding='utf-8-sig'))
        self.reader=NativeHistoryReader(self.root,self.recipe)
        self.source_name=settings['name'];self.health={'state':'NOT_OBSERVED'}

    def fetch_page(self,cursor,mode,page_size):
        from .gui_message_source import GUIMessageSource
        observed=self.reader.observe(cursor);items=observed['messages']
        self.health=dict(state='OBSERVED',last_observed_at=now(),visible_messages=len(items),
            new_messages=len(observed['messages']),input_performed=False)
        source=GUIMessageSource(lambda **_:observed,expected_room_id=self.recipe['group_key'],
            group_display_name=self.recipe['header_name'],provenance='wecom_win32',
            attachment_root=self.root/'data/private/production/attachments')
        return source.fetch_page(cursor,mode,page_size)

    def health_snapshot(self):return dict(self.health)


def create_native_history_source(config):return NativeHistorySource(config)
