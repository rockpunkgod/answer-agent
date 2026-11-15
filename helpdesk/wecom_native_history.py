"""Read native WeCom history fields and already-local images without activation.

Only explicitly selected native calendar dates supply a year. Message clocks
come from the adjacent history field; cache dates and capture clocks never do.
Names remain local display-name bindings, never claimed platform account IDs.
"""
from datetime import date, datetime
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re

from .message_sources import business_zone
from .mcp_test_delivery import pixel_hash
from .storage import encode, now
from .wecom_background import capture, LocalOCR

MAX_SCROLL_PROOF_LINKS=64


def checked_file(path, digest, root):
    path=Path(path).resolve(strict=True)
    if not path.is_relative_to(Path(root).resolve()/ 'data/private') or sha256(path.read_bytes()).hexdigest()!=digest:
        raise ValueError('NATIVE_SOURCE_EVIDENCE_CHANGED')
    return path


def validate_native_header_pixels(root,frame,proof):
    """Bind a direct metadata read to its exact original capture pixels."""
    from PIL import Image
    pins=[row['native_header_pixels'] for row in proof['header_ocr'] if row.get('native_header_pixels')]
    for pin in pins:
        if pin['frame_sha256']!=frame['sha256'] or pin['box']!=proof['header_box']:
            raise ValueError('NATIVE_HEADER_PIXEL_BINDING_CHANGED')
        crop=checked_file(pin['path'],pin['sha256'],root)
        original=checked_file(frame['path'],frame['sha256'],root)
        with Image.open(original) as image,Image.open(crop) as actual:
            expected=image.crop(pin['box']).convert('RGB');actual=actual.convert('RGB')
            if expected.size!=actual.size or expected.tobytes()!=actual.tobytes():
                raise ValueError('NATIVE_HEADER_PIXELS_CHANGED')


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


def history_time(label, selected, timezone_name,*,same_native_month=False):
    text=label.strip().replace('：',':')
    exact=re.fullmatch(r'(\d{1,2})/(\d{1,2})\s+(\d{1,2}):(\d{2}):(\d{2})',text)
    candidates=[]
    if exact:candidates=[tuple(map(int,exact.groups()))]
    else:
        compact=re.fullmatch(r'(\d{1,2})/(\d{2,4}):(\d{2}):(\d{2})',re.sub(r'\s+','',text))
        if compact:
            digits=compact[2]
            candidates=[(int(compact[1]),int(digits[:n]),int(digits[n:]),int(compact[3]),int(compact[4]))
                for n in (1,2) if 1<=len(digits)-n<=2]
    valid=set()
    for month,day,hour,minute,second in candidates:
        if month!=selected.month or not same_native_month and day!=selected.day:continue
        try:valid.add(datetime(selected.year,month,day,hour,minute,second,tzinfo=business_zone(timezone_name)).isoformat())
        except ValueError:continue
    if len(valid)!=1:raise ValueError('HISTORY_FIELD_OUTSIDE_SELECTED_NATIVE_DATE')
    return valid.pop()


def split_native_header(text):
    # Preserve the client's date/clock separator: 11/11 1:24 and 11/1 11:24
    # become ambiguous if whitespace is discarded before reading the clock.
    text=text.strip().replace('：',':')
    match=re.fullmatch(r'(.+?)(\d{1,2}/\d{1,2}\s+\d{1,2}:\d{2}:\d{2})',text)
    if not match:match=re.fullmatch(r'(.+?)(\d{1,2}/\d{2,4}:\d{2}:\d{2})',re.sub(r'\s+','',text))
    return (re.sub(r'\s+','',match[1]),match[2]) if match else None


class NativeCursorNotVisible(ValueError):
    def __init__(self,observation):
        super().__init__('NATIVE_HISTORY_CURSOR_NOT_VISIBLE_NO_REWIND')
        self.observation=observation


def saved_cursor_locator(root,recipe,position,selected):
    """A frozen old header can locate a date, never admit a new message.

    The committed opaque position must still be found in the CURRENT native
    history before continuity is accepted. No cursor reset or clock synthesis.
    """
    from time import monotonic
    from PIL import Image
    from .wecom_background import identity_matches
    if not isinstance(position,str) or not position.startswith(('wecom-page:','wecom-history:')):return None
    deadline=monotonic()+5
    for path in (Path(root)/'data/private/wecom-background').glob('*.history-scroll.json'):
        if monotonic()>deadline:break
        try:
            raw=path.read_bytes()
            if position.encode() not in raw:continue
            value=json.loads(raw)
            headers=[h['native_header'] for h in value.get('prior_cursor_headers',[]) if h['position']==position]
            if len(headers)!=1:continue
            header=headers[0];parsed=split_native_header(header['text'])
            if not parsed:continue
            sent=history_time(parsed[1],selected,recipe['ui_timezone'],same_native_month=True)
            name=parsed[0].removesuffix('@微信')
            expected=position.split(':')[0]+':'+sha256(encode([
                recipe.get('account_binding_key',recipe['account_hash']),recipe['group_key'],name,sent]).encode()).hexdigest()
            if expected!=position:continue
            frame=value['before'];actual=checked_file(frame['path'],frame['sha256'],root)
            with Image.open(actual) as image:
                if not all(identity_matches(image,recipe,key) for key in ('account','header')):continue
            return dict(position=position,sent_at=sent,proof_path=str(path),proof_sha256=sha256(raw).hexdigest(),
                frame=frame,header=header,used_only_for_navigation=True)
        except (KeyError,ValueError,OSError,TypeError):continue
    return None


def history_content_hash(image,view):
    # Scrollbar fade/hover is not source progress. Keep the message interior.
    return pixel_hash(image,[view[0]+8,view[1],view[2]-14,view[3]-2])


def scroll_overlap(before,after,view):
    """Unique complete overlap of two actual forward-scrolled native pages."""
    paths=[Path(item['path']).resolve(strict=True) for item in (before,after)]
    hashes=[sha256(path.read_bytes()).hexdigest() for path in paths]
    if any(item.get('sha256',digest)!=digest for item,digest in zip((before,after),hashes)):
        raise ValueError('NATIVE_SCROLL_FRAME_CHANGED')
    result=_cached_scroll_overlap(str(paths[0]),hashes[0],str(paths[1]),hashes[1],tuple(view))
    return dict(result) if result is not None else None


@lru_cache(maxsize=256)
def _cached_scroll_overlap(first_path,first_sha256,second_path,second_sha256,view):
    """Cache only image comparison; callers still hash files and bind sources.

    No image bytes are retained, and every key includes both complete frame
    hashes and the viewport. Identity, calendar and original-position proofs
    are checked on each use by verified_scroll, outside this pure cache.
    """
    from io import BytesIO
    import cv2,numpy as np
    from PIL import Image
    from .wecom_image_cache import similarity
    first_bytes=Path(first_path).read_bytes();second_bytes=Path(second_path).read_bytes()
    if sha256(first_bytes).hexdigest()!=first_sha256 or sha256(second_bytes).hexdigest()!=second_sha256:
        raise ValueError('NATIVE_SCROLL_FRAME_CHANGED')
    box=[view[0]+8,view[1],view[2]-14,view[3]-2]
    with Image.open(BytesIO(first_bytes)) as first,Image.open(BytesIO(second_bytes)) as second:
        old=first.crop(box).convert('RGB');new=second.crop(box).convert('RGB')
        if old.size!=new.size or old.height<450:return None
        a=cv2.cvtColor(np.asarray(old),cv2.COLOR_RGB2GRAY)
        b=cv2.cvtColor(np.asarray(new),cv2.COLOR_RGB2GRAY)
        if float(b[:200].std())<8:return None
        values=cv2.matchTemplate(a[1:],b[:200],cv2.TM_CCOEFF_NORMED).reshape(-1)
        offsets=np.flatnonzero(values>=.90)+1
        # A large question image may repeat the same top texture hundreds of
        # times. This is only a coarse candidate search: uniqueness belongs to
        # the complete overlap below, not to the first 200 pixel rows. Keep a
        # bound on work while still checking the actual full viewport.
        if len(offsets)>1024:return None
        accepted=[]
        for offset in offsets:
            shift=int(offset);height=old.height-shift
            if height<250:continue
            score=similarity(old.crop((0,shift,old.width,old.height)),new.crop((0,0,new.width,height)))
            if score and score['correlation']>=.98 and score['mean_absolute_error']<=3 and score['max_tile_error']<=6:
                accepted.append(dict(shift=shift,overlap_rows=height,**score))
        if not accepted or max(v['shift'] for v in accepted)-min(v['shift'] for v in accepted)>2:return None
        return max(accepted,key=lambda v:(v['correlation'],-v['mean_absolute_error']))


def verified_scroll(root,proof,frame,recipe,position,depth=0):
    """A scroll bridge must chain back to the exact visible committed header."""
    from PIL import Image
    if depth>=MAX_SCROLL_PROOF_LINKS:raise ValueError('NATIVE_SCROLL_CONTINUITY_LIMIT')
    record=json.loads(checked_file(proof['path'],proof['sha256'],root).read_text(encoding='utf8'))
    if (record.get('direction')!=-1 or record.get('prior_position_continuity') is not True
            or record.get('prior_native_position')!=position or record['history_viewport']!=recipe['history_viewport']):
        raise ValueError('NATIVE_FORWARD_SCROLL_PROOF_REQUIRED')
    from .wecom_background import identity_matches
    for capture_frame in (record['before'],record['after']):
        path=checked_file(capture_frame['path'],capture_frame['sha256'],root)
        if capture_frame['window']!=recipe['window']:raise ValueError('NATIVE_SCROLL_WINDOW_CHANGED')
        with Image.open(path) as image:
            if not all(identity_matches(image,recipe,key) for key in ('header','account')):
                raise ValueError('NATIVE_SCROLL_IDENTITY_CHANGED')
    with Image.open(frame['path']) as current,Image.open(record['after']['path']) as actual:
        if history_content_hash(current,recipe['history_viewport'])!=history_content_hash(actual,recipe['history_viewport']):
            raise ValueError('NATIVE_SCROLL_CURRENT_PAGE_CHANGED')
    if scroll_overlap(record['before'],record['after'],recipe['history_viewport']) is None:
        raise ValueError('NATIVE_SCROLL_OVERLAP_NOT_UNIQUE')
    if record.get('prior_scroll_continuity'):
        verified_scroll(root,record['prior_scroll_continuity'],record['before'],recipe,position,depth+1)
    elif position not in {v['position'] for v in record.get('prior_cursor_headers',[])}:
        raise ValueError('ORIGINAL_NATIVE_CURSOR_ANCHOR_REQUIRED')
    return True


def image_box(image, left, top, right, bottom):
    """A full connected native thumbnail, bounded by its two adjacent headers."""
    import cv2,numpy as np
    crop=np.asarray(image.crop((left,top,right,bottom)).convert('RGB'))
    background=np.median(crop[:, -4:, :].reshape(-1,3),axis=0)
    # White paper differs from the light native history by only 8-10 levels.
    # A 20-level mask sees its border and print, but loses the connected page
    # interior and sends a real photo through the plain-text OCR branch.
    # Keep the existing size, fill, placement and uniqueness requirements.
    mask=(np.max(np.abs(crop.astype(float)-background),axis=2)>6).astype('uint8')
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


def thumbnail_pair(image,history_box,main_box):
    """Calibrate only one native shadow pixel between simultaneous views."""
    from itertools import product
    from .wecom_image_cache import similarity,_hash
    main=image.crop(main_box).convert('RGB');target=int(_hash(main),16);best=None
    for offsets in product((-1,0,1),repeat=4):
        box=[value+delta for value,delta in zip(history_box,offsets)]
        if not 0<=box[0]<box[2]<=image.width or not 0<=box[1]<box[3]<=image.height:continue
        history=image.crop(box).convert('RGB');score=similarity(history,main)
        distance=(int(_hash(history),16)^target).bit_count()
        if (not score or score['correlation']<.93 or score['mean_absolute_error']>4
                or score['max_tile_error']>7 or distance>8):continue
        order=(score['correlation'],-score['mean_absolute_error'],-sum(abs(v) for v in offsets))
        if best is None or order>best[0]:best=(order,dict(history_comparison_box=box,
            history_edge_offsets=list(offsets),hash_distance=distance,**score))
    return best[1] if best else None


class NativeHistoryReader:
    def __init__(self,root,recipe,*,ocr=None,defer_media=False):
        from copy import deepcopy
        self.root=Path(root).resolve();self.recipe=deepcopy(recipe);self.ocr=ocr or LocalOCR()
        self.defer_media=defer_media
        self._scroll_checkpoint=self.root/'data/private/wecom-background/history-progress'/(
            sha256(encode(recipe).encode()).hexdigest()+'.json')

    def _load_scroll_checkpoint(self,position):
        """Restore a proof pointer, never a cursor or an admission decision."""
        path=getattr(self,'_scroll_checkpoint',None)
        if not path or not path.is_file():return None
        try:
            value=json.loads(path.read_text(encoding='utf8'))
            if (set(value)!={'format_version','position','proof'} or value['format_version']!=1
                    or value['position']!=position or set(value['proof'])!={'path','sha256'}):return None
            checked_file(value['proof']['path'],value['proof']['sha256'],self.root)
            return value['proof']
        except (KeyError,ValueError,OSError,TypeError):return None

    def _save_scroll_checkpoint(self,proof):
        # A caller has already read the resulting page. Only a forward chain
        # from an actually anchored source can be a restart candidate; the
        # entire chain and current pixels are verified again before use.
        path=getattr(self,'_scroll_checkpoint',None)
        if not path or not proof:return
        record=json.loads(checked_file(proof['path'],proof['sha256'],self.root).read_text(encoding='utf8'))
        if record.get('direction')!=-1 or record.get('prior_position_continuity') is not True:return
        value=dict(format_version=1,position=record['prior_native_position'],proof=proof)
        path.parent.mkdir(parents=True,exist_ok=True)
        from uuid import uuid4
        temporary=path.with_name(path.stem+'-'+uuid4().hex+'.tmp')
        temporary.write_text(json.dumps(value,ensure_ascii=False),encoding='utf8')
        temporary.replace(path)

    def _record_restored_checkpoint(self,position,proof,observed):
        frame=observed['evidence']['frame']
        path=checked_file(frame['path'],frame['sha256'],self.root).with_suffix('.restored-history-scroll.json')
        record=dict(verification='COMPLETE_PERSISTED_SCROLL_CHAIN_AND_CURRENT_PIXELS',
            position=position,proof=proof,frame=frame,recipe_sha256=sha256(encode(self.recipe).encode()).hexdigest(),
            verified_at=now(),source_cursor_changed=False,external_messages_sent=False)
        with path.open('x',encoding='utf8') as stream:json.dump(record,stream,ensure_ascii=False,indent=2)

    def _native_header_read(self,image,frame,box,index,expected,agreeing_read):
        # Detector resizing can lower a tiny grey external-contact label's
        # score even though the printed name and clock are intact. The native
        # unscaled row is a separate recognition input, never expected words.
        if not agreeing_read or not isinstance(self.ocr,LocalOCR):return None
        path=Path(frame['path']).with_suffix(f'.header-{index}-native.png');image.crop(box).save(path)
        rows=self.ocr.read_lines(path)
        if (''.join(re.sub(r'\s+','',r['text']) for r in rows)!=expected
                or min((r['confidence'] for r in rows),default=0)<.99):return None
        pin=dict(path=str(path),sha256=sha256(path.read_bytes()).hexdigest(),box=box,frame_sha256=frame['sha256'])
        return [dict(row,native_header_pixels=pin) for row in rows]

    def main_image(self,image,frame,cache,history_box,student):
        """Join two simultaneous native views, then keep strict cache matching.

        The history panel uses a different thumbnail renderer. A unique main
        bubble with its own actual sender header supplies the cache-comparison
        pixels; history still supplies the original second-precision clock.
        """
        rows=self.ocr.read(frame['path']);view=self.recipe['chat_viewport']
        names=[r for r in rows if re.sub(r'\s+','',r['text'])==student
            and r['confidence']>=.99 and view[0]-2<=min(p[0] for p in r['box'])<view[0]+80
            and view[1]<min(p[1] for p in r['box'])<view[3]]
        names.sort(key=lambda r:min(p[1] for p in r['box']))
        matches=[]
        for index,row in enumerate(names):
            top=int(max(p[1] for p in row['box']))+2
            bottom=int(min(p[1] for p in names[index+1]['box']))-8 if index+1<len(names) else view[3]
            try:box=refine_thumbnail(cache,image,image_box(image,view[0],top,view[2],bottom))
            except ValueError:continue
            # This only links two simultaneously visible client thumbnails.
            # Original cache.match thresholds remain unchanged below.
            association=thumbnail_pair(image,history_box,box)
            if not association:continue
            result=cache.match(frame['path'],box,frame_sha256=frame['sha256'])
            if result['status'] not in ('MATCHED_FULL_SIZE_CACHE','MATCHED_EQUIVALENT_CACHE_VARIANTS','AMBIGUOUS_CONTENT_VERSIONS'):continue
            result['native_dual_view_association']=dict(history_image_box=history_box,
                main_image_box=box,main_adjacent_sender=row,**association)
            matches.append(result)
        if len(matches)!=1:raise ValueError('UNIQUE_NATIVE_SAME_SENDER_DUAL_VIEW_IMAGE_REQUIRED')
        return matches[0]

    def refresh_history(self):
        from .locking import resource_lock
        from .wecom_background import refresh_bound_history
        with resource_lock(self.root/'data/windows-interactive-desktop.lock'):
            self.history_refresh=refresh_bound_history(self.root,self.recipe,self.ocr)
        self._last_scroll=None;self._cursor_seek={}

    def observe(self,after_position=None):
        # Other authorized window work or a late image repaint can invalidate
        # an uncommitted view. Re-read once from the same committed position;
        # never continue scrolling from changed pixels or reset the cursor.
        for attempt in range(2):
            try:return self._observe(after_position)
            except ValueError as error:
                if attempt or str(error) not in ('NATIVE_HISTORY_PAGE_CHANGED_BEFORE_SCROLL','NATIVE_SCROLL_CURRENT_PAGE_CHANGED'):
                    raise

    def _observe(self,after_position=None):
        try:observed=self._observe_page(after_position)
        except NativeCursorNotVisible as missing:
            if not self.defer_media or after_position is None:raise
            # A prior bounded call may have advanced beyond the header without
            # reaching another complete message. Reuse only its validated
            # exact-page bridge, rather than rewinding the same pages forever.
            observed=None
            bridge=getattr(self,'_last_scroll',None)
            restored=not bridge
            if not bridge:bridge=self._load_scroll_checkpoint(after_position)
            if bridge:
                try:observed=self._observe_page(after_position,continuity=bridge)
                except (ValueError,OSError):pass
                else:
                    self._last_scroll=bridge
                    if restored:self._record_restored_checkpoint(after_position,bridge,observed)
            # Seek the exact original committed locator in actual older pages.
            # No cursor reset, admission before the anchor, or external submit.
            if observed is None:
                observed=missing.observation
                # A restarted history panel can open a week after its saved
                # teacher anchor. Navigate to that anchor's actual frozen date
                # rather than repeatedly paging only the newest messages.
                if not hasattr(self,'_cursor_seek'):self._cursor_seek={}
                seek=self._cursor_seek.get(after_position)
                if seek is None:
                    seek=saved_cursor_locator(self.root,self.recipe,after_position,
                        selected_calendar(self.root,self.recipe)) or {}
                    self._cursor_seek[after_position]=seek
                    if seek:
                        from .native_group_setup import _date_filter
                        from .wecom_background import select_bound_conversation
                        from .locking import resource_lock
                        with resource_lock(self.root/'data/windows-interactive-desktop.lock'):
                            select_bound_conversation(self.root,self.recipe,self.ocr)
                            self.recipe['calendar']=_date_filter(self.root,self.recipe,self.ocr,
                                datetime.fromisoformat(seek['sent_at']).date())
                        try:observed=self._observe_page(after_position)
                        except NativeCursorNotVisible as error:observed=error.observation
                        else:return observed
                direction=-1 if seek else 1
                for _ in range(12):
                    if seek:
                        labels=[]
                        for header in observed['evidence'].get('page_cursor_headers',[]):
                            match=re.search(r'(\d{1,2}/\d{1,2}\s*\d{2}:\d{2}:\d{2})$',header['native_header']['text'])
                            if match:
                                labels.append(history_time(match[1],selected_calendar(self.root,self.recipe),
                                    self.recipe['ui_timezone'],same_native_month=True))
                        if labels:
                            target=datetime.fromisoformat(seek['sent_at'])
                            actual=[datetime.fromisoformat(label) for label in labels]
                            if max(actual)<target:direction=-1
                            elif min(actual)>target:direction=1
                    if not self._scroll_history(observed,direction=direction):raise missing
                    try:observed=self._observe_page(after_position)
                    except NativeCursorNotVisible as error:observed=error.observation
                    else:break
                else:raise NativeCursorNotVisible(observed)
        if not self.defer_media or observed['messages']:return observed
        # Read every overlapping native page, rather than remaining forever on
        # a completed old viewport. The original cursor must stay visible.
        for _ in range(4):
            if not self._scroll_history(observed):return observed
            anchor=observed['last_position']
            try:following=self._observe_page(None if anchor=='EMPTY_SELECTED_DATE' else anchor)
            except NativeCursorNotVisible:
                following=self._observe_page(anchor,continuity=self._last_scroll)
            self._save_scroll_checkpoint(getattr(self,'_last_scroll',None))
            following['paging_progress']=True
            if following['messages']:return following
            observed=following
        return observed

    def _scroll_history(self,observed,*,direction=-1):
        from PIL import Image
        from .locking import resource_lock
        from .wecom_background import DirectedWindow,select_bound_conversation,identity_matches
        recipe=self.recipe;before=observed['evidence']['frame'];view=recipe['history_viewport']
        def page(frame):
            with Image.open(frame['path']) as image:return history_content_hash(image,view)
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
                # One notch moves only two text rows. This bounded page keeps
                # a large real overlap while making meaningful progress.
                for _ in range(6):controller.scroll(point,direction)
            after=self._stable_history_capture(capture(self.root,recipe['window']['handle']))
            with Image.open(after['path']) as image:
                if not all(identity_matches(image,recipe,key) for key in ('header','account')):
                    raise ValueError('NATIVE_HISTORY_IDENTITY_CHANGED_AFTER_SCROLL')
            changed=page(after)!=page(current)
            record=dict(before=current,after=after,history_viewport=view,client_point=point,direction=direction,changed=changed,
                prior_native_position=observed['last_position'],prior_position_continuity=observed['position_continuity'],
                prior_cursor_headers=observed['evidence'].get('page_cursor_headers',[]),
                prior_scroll_continuity=(None if observed['last_position'] in
                    {v['position'] for v in observed['evidence'].get('page_cursor_headers',[])}
                    else observed['evidence'].get('scroll_continuity')),
                system_input_injected=False,foreground_activation_requested=False,clipboard_accessed=False)
            receipt=Path(after['path']).with_suffix('.history-scroll.json')
            receipt.write_text(json.dumps(record,ensure_ascii=False,indent=2),encoding='utf8')
            if changed:self._last_scroll=dict(path=str(receipt),sha256=sha256(receipt.read_bytes()).hexdigest())
            return changed

    def _stable_history_capture(self,frame):
        """Wait for matching actual history pixels after native smooth scroll."""
        from PIL import Image
        import time
        previous=frame
        for _ in range(10):
            time.sleep(.12)
            current=capture(self.root,self.recipe['window']['handle'])
            if current['window']!=self.recipe['window']:raise ValueError('NATIVE_SOURCE_WINDOW_CHANGED')
            with Image.open(previous['path']) as old,Image.open(current['path']) as new:
                stable=history_content_hash(old,self.recipe['history_viewport'])==history_content_hash(new,self.recipe['history_viewport'])
            if stable:return current
            previous=current
        raise ValueError('NATIVE_HISTORY_SCROLL_NOT_STABLE')

    def _observe_page(self,after_position=None,*,continuity=None):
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
            if recipe.get('sidebar_viewport'):
                from .wecom_background import select_bound_conversation
                frame=select_bound_conversation(self.root,recipe,self.ocr)
            elif recipe.get('background_restore') is True:
                from .wecom_background import bound_background_frame
                frame=bound_background_frame(self.root,recipe)
            else:frame=capture(self.root,recipe['window']['handle'])
        frame=self._stable_history_capture(frame)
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
            for row in rows:
                parsed=split_native_header(row['text'])
                if not parsed:continue
                y=int(min(p[1] for p in row['box']))+view[1]
                end=int(max(p[1] for p in row['box']))+view[1]+2
                headers.append(dict(name=parsed[0],label=parsed[1],y=y,end=end,ocr=row))
            headers.sort(key=lambda h:h['y']);messages=[];proofs={};occurrences=set();page_headers=[]
            cache=None;scanned_position=after_position
            anchored=after_position is None
            if continuity:anchored=verified_scroll(self.root,continuity,frame,recipe,after_position)
            cache_ready=False
            for i,header in enumerate(headers):
                # Native history may retain neighboring dates after a calendar
                # jump. Continuous readers use that actual native month/year,
                # while every message still supplies its own real day/clock.
                try:sent=history_time(header['label'],selected,recipe['ui_timezone'],
                    same_native_month=recipe.get('continuous_native_month') is True)
                except ValueError:continue
                name=header['name']
                if recipe.get('receive_all_external_students'):
                    is_student=name.endswith('@微信') and name not in recipe.get('excluded_sender_names',[])
                else:is_student=name in recipe['student_names']
                name=name.removesuffix('@微信')
                # An external member can have an actually blank displayed
                # nickname. Preserve that source as unverified, without
                # inventing an identity or blocking later named students.
                classification=(classify_names(recipe['header_name'],name) if name.strip()
                    else dict(group_key=recipe['group_key'],student_key=None))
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
                if (recipe.get('receive_after') and datetime.fromisoformat(sent)<datetime.fromisoformat(recipe['receive_after'])
                        and not any(e['student_name']==name and e['sent_at']==sent for e in recipe.get('selected_requests',[]))):
                    # Outside the explicit live scope: retain the actual native
                    # header as a paging locator, not a verified student fact.
                    # Old nickname OCR must not block current authorized intake.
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
                    else:
                        exact=self._native_header_read(image,frame,header_box,i,
                            header['name']+re.sub(r'\s+','',header['label']),agreeing_reads)
                        if not exact:raise ValueError('NATIVE_HISTORY_NAME_AND_SECOND_PRECISION_REQUIRED')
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
                        sender_display_name=name,sent_at=sent,full_time_verified=True,sender_identity_verified=bool(name.strip()),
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
                        sender_display_name=name,sent_at=sent,full_time_verified=True,sender_identity_verified=bool(name.strip()),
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
                    sender_display_name=name,sent_at=sent,full_time_verified=True,sender_identity_verified=bool(name.strip()),
                    consecutive_header_verified=True,platform_identity_verified=False,message_type='image',
                    media_id=position,is_self=False,sender_role='student',is_test_data=recipe.get('test_only') is True,
                    image_candidates=attachments,context={'native_source_position':position}))
                proofs[position]=dict(header_box=header_box,header_ocr=exact,source_label=header['label'],
                    image_box=box,image_match_status=match['status'],calendar_evidence=recipe['calendar'],
                    media_evidence_path=str(match_path),media_evidence_sha256=sha256(match_path.read_bytes()).hexdigest())
        result=dict(provenance='wecom_win32',room_id=recipe['group_key'],room_name=recipe['header_name'],
            foreground=foreground['handle']==frame['window']['handle'],desktop_unlocked=True,position_continuity=anchored,
            last_position=messages[-1]['position'] if messages else scanned_position or 'EMPTY_SELECTED_DATE',messages=messages,
            evidence=dict(backend='WIN32_PRINTWINDOW_NATIVE_HISTORY',frame=frame,recipe=recipe,
                          selected_date=selected.isoformat(),message_proofs=proofs,page_cursor_headers=page_headers))
        if continuity:result['evidence']['scroll_continuity']=continuity
        if getattr(self,'history_refresh',None):result['evidence']['history_refresh']=self.history_refresh
        if not anchored:raise NativeCursorNotVisible(result)
        return result


def validate_observation(observation,root):
    """Concrete native evidence boundary; no fabricated foreground/MCP claim."""
    from PIL import Image
    evidence=observation.get('evidence') or {};frame=evidence.get('frame') or {};recipe=evidence.get('recipe') or {}
    if (evidence.get('backend')!='WIN32_PRINTWINDOW_NATIVE_HISTORY' or frame.get('backend')!='WIN32_PRINTWINDOW'
            or frame.get('input_performed') is not False or frame.get('window')!=recipe.get('window')
            or observation.get('room_id')!=recipe.get('group_key') or observation.get('room_name')!=recipe.get('header_name')):
        raise ValueError('REAL_NATIVE_HISTORY_EVIDENCE_REQUIRED')
    path=checked_file(frame['path'],frame['sha256'],root);selected_calendar(root,recipe)
    if evidence.get('scroll_continuity'):
        proof=evidence['scroll_continuity']
        record=json.loads(checked_file(proof['path'],proof['sha256'],root).read_text(encoding='utf8'))
        verified_scroll(root,proof,frame,recipe,record['prior_native_position'])
    with Image.open(path) as image:
        for key in ('header','account'):
            from .wecom_background import identity_matches
            if not identity_matches(image,recipe,key):raise ValueError('NATIVE_SOURCE_IDENTITY_CHANGED')
    for item in observation['messages']:
        proof=evidence['message_proofs'].get(item['position'])
        if not proof or history_time(proof['source_label'],date.fromisoformat(evidence['selected_date']),recipe['ui_timezone'],
                same_native_month=recipe.get('continuous_native_month') is True)!=item['sent_at']:
            raise ValueError('NATIVE_ORIGINAL_TIMESTAMP_EVIDENCE_REQUIRED')
        actual=''.join(re.sub(r'\s+','',r['text']) for r in proof['header_ocr'])
        if (actual!=item['sender_display_name']+'@微信'+re.sub(r'\s+','',proof['source_label'])
                or min(r['confidence'] for r in proof['header_ocr'])<.99):
            raise ValueError('NATIVE_ORIGINAL_SENDER_EVIDENCE_REQUIRED')
        validate_native_header_pixels(root,frame,proof)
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
