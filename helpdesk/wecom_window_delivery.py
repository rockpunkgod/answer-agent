"""WeCom window-message delivery primitives for the existing durable Outbox.

The small operator probe uses Workflow's existing OPERATOR_AUTHORIZED PROGRESS
contract. It never qualifies as a student reply, answer, or performance unit.
"""
from hashlib import sha256
import json
from pathlib import Path
import re
import time

from .delivery import PreflightFailure, NotSubmitted
from .mcp_test_delivery import pixel_hash
from .storage import now
from .wecom_background import capture, DirectedWindow, LocalOCR


def visual_text_pattern(text):
    """Only OCR row breaks may stand for native wrapping or a source newline."""
    return r'(?:\n+| ?)'.join(re.escape(line.strip()) for line in text.strip().split('\n'))


def visual_text_matches(actual,expected,*,option_prefixes=()):
    # Keep words, punctuation, Latin letter word boundaries and original hashes.
    # Blank/trailing source rows are not visible glyphs in the native editor.
    def spacing(text):
        # Smart/straight apostrophes have the same visible word role. Retain
        # all word boundaries apart from OCR spaces inside that apostrophe.
        text=re.sub(r"(?<=[A-Za-z])\s*['’‘]\s*(?=[A-Za-z])","'",text)
        text=re.sub('[ \t]+',' ',text)
        # A letter/number transition already separates the two glyph classes;
        # native OCR inconsistently reads the visible gap in "turned 26".
        # Internal letter-letter and digit-digit gaps remain mandatory.
        text=re.sub(r'(?<=[A-Za-z]) (?=[0-9])|(?<=[0-9]) (?=[A-Za-z])','',text)
        text=re.sub(r'(?<![A-Za-z0-9]) | (?![A-Za-z0-9])','',text)
        for prefix in option_prefixes:
            # The optional label gap comes only from frozen source options.
            # Internal English word spaces remain mandatory.
            text=re.sub(r'(?<![A-Za-z0-9])'+re.escape(prefix),lambda _:prefix.replace(' ','',1),text)
        return text
    source='\n'.join(line.strip() for line in expected.split('\n')).strip()
    from .native_text_spans import BLANK
    if BLANK in actual:
        # Only measured connected underline strokes produce this OCR token.
        # A continuous line cannot establish the original underscore count.
        actual=actual.replace(BLANK,'_')
        source=re.sub(r'_{2,}','_',source)
    return bool(actual.strip() and re.fullmatch(visual_text_pattern(spacing(actual)),spacing(source)))


class WindowConversation:
    def __init__(self, root, recipe, *, guard=lambda: None, ocr=None):
        from copy import deepcopy
        self.root, self.recipe, self.guard = Path(root).resolve(), deepcopy(recipe), guard
        self.ocr = ocr or LocalOCR()

    def read_editor_all(self,record):
        """Recover wrapped editor rows from bounded actual overlapping views."""
        if not record['editor_text']:return record
        def rows(frame):
            actual=frame.get('editor_ocr_rows')
            if actual:
                complete=[r for r in actual if not r.get('clipped')]
                if not complete or min(r['confidence'] for r in complete)<.98:
                    raise ValueError('COMPLETE_EDITOR_ROWS_NOT_CLEAR')
                return [r['text'] for r in complete],min(r['confidence'] for r in complete)
            if frame['editor_confidence']<.98:raise ValueError('COMPLETE_EDITOR_ROWS_NOT_CLEAR')
            return frame['editor_text'].split('\n'),frame['editor_confidence']
        current=record;lines=list(rows(record)[0]);frames=[record]
        def same(first,second):
            # Overlap locates actual rows only. The final full-body comparison
            # separately verifies English word boundaries against the source.
            return [''.join(line.split()) for line in first]==[''.join(line.split()) for line in second]
        def scroll(frame,direction):
            from .native_group_setup import _point
            controller=DirectedWindow(self.root,frame,guard=getattr(self,'interaction_guard',self.guard))
            box=self.recipe['editor_box']
            with controller.native._physical_coordinates():
                point=_point(controller,frame,[(box[0]+box[2])//2,(box[1]+box[3])//2])
                controller.scroll(point,direction)
            observed=self.observe(stable_editor=True)
            if observed['outgoing']!=record['outgoing']:
                raise ValueError('EDITOR_SCROLL_CHANGED_CONVERSATION_CONTEXT')
            rows(observed)
            return observed
        # Read BOTH ends: a visible source prefix does not prove that a hidden
        # tail is absent. Always leave the viewport at the verified real end.
        for direction in (-1,1,-1):
            for _ in range(4):
                previous=current;current=scroll(current,direction);current_rows,_=rows(current)
                if same(current_rows,rows(previous)[0]):break
                frames.append(current)
                contained=[i for i in range(len(lines)-len(current_rows)+1)
                    if same(lines[i:i+len(current_rows)],current_rows)]
                if len(contained)==1:continue
                if contained:raise ValueError('EDITOR_PAGE_OVERLAP_NOT_UNIQUE')
                overlaps=[size for size in range(1,min(len(current_rows),len(lines))+1)
                    if (same(current_rows[-size:],lines[:size]) if direction==1 else same(lines[-size:],current_rows[:size]))]
                if len(overlaps)!=1:raise ValueError('EDITOR_PAGE_OVERLAP_NOT_UNIQUE')
                size=overlaps[0]
                lines=current_rows[:-size]+lines if direction==1 else lines+current_rows[size:]
            else:raise ValueError('BOUNDED_EDITOR_READBACK_LIMIT')
            edge_rows=current.get('editor_ocr_rows')
            if edge_rows:
                boundary=edge_rows[0] if direction==1 else edge_rows[-1]
                if boundary.get('clipped') or not boundary['text'] or boundary['confidence']<.98:
                    raise ValueError('ACTUAL_EDITOR_BOUNDARY_NOT_FULLY_VISIBLE')
        result=dict(current,editor_visible_text=current['editor_text'],editor_text='\n'.join(lines),
            editor_confidence=min(rows(f)[1] for f in frames),
            editor_scroll_readback=[{k:f[k] for k in ('path','sha256','editor_text','editor_confidence')} for f in frames])
        return result

    def observe(self,*,stable_editor=False):
        from PIL import Image, ImageOps
        from .wecom_visible import incoming_bubbles
        self.guard()
        if self.recipe.get('sidebar_viewport'):
            from .wecom_background import select_bound_conversation
            record=select_bound_conversation(self.root,self.recipe,self.ocr)
        elif self.recipe.get('background_restore') is True:
            from .wecom_background import bound_background_frame
            record=bound_background_frame(self.root,self.recipe)
        else:record = capture(self.root, self.recipe['window']['handle'])
        if stable_editor:
            # Native smooth scrolling can continue after WM_MOUSEWHEEL returns.
            # Wait for two actual editor frames, rather than OCR half a row.
            previous=record
            for _ in range(10):
                time.sleep(.12)
                current=capture(self.root,self.recipe['window']['handle'])
                with Image.open(previous['path']) as old,Image.open(current['path']) as new:
                    unchanged=pixel_hash(old,self.recipe['editor_box'])==pixel_hash(new,self.recipe['editor_box'])
                if unchanged:record=current;break
                previous=current
            else:raise ValueError('NATIVE_EDITOR_SCROLL_NOT_STABLE')
        if record['window'] != self.recipe['window']:
            raise PreflightFailure('WECOM_BOUND_WINDOW_CHANGED')
        with Image.open(record['path']) as image:
            for field in ('header', 'account'):
                from .wecom_background import identity_matches
                if not identity_matches(image,self.recipe,field):
                    raise PreflightFailure('WECOM_BOUND_' + field.upper() + '_CHANGED')
            view = self.recipe['outgoing_viewport']; width = image.width
            boxes = incoming_bubbles(ImageOps.mirror(image), dict(
                viewport=[width-view[2], view[1], width-view[0], view[3]],
                incoming_left=width-self.recipe['outgoing_right'],
                bubble_color=self.recipe['outgoing_color']))
            boxes = sorted(([width-b[2], b[1], width-b[0], b[3]] for b in boxes), key=lambda b: b[1])
            record['boxes'] = boxes
            record['outgoing'] = [sha256(json.dumps([b[2]-b[0], b[3]-b[1]]).encode() +
                                 image.crop(b).convert('RGB').tobytes()).hexdigest() for b in boxes]
            crop = Path(record['path']).with_suffix('.editor.png')
            image.crop(self.recipe['editor_box']).save(crop)
        words = self.ocr.read_lines(crop) if isinstance(self.ocr,LocalOCR) else []
        if words:
            record['editor_ocr_method']='COMPLETE_NATIVE_PIXEL_ROWS'
            record['editor_ocr_rows']=words
        else:words = self.ocr.read(crop)
        if not words:
            # A wide empty editor downscales two short Chinese characters below
            # the detector's useful size. Read the ENTIRE region in bounded
            # overlapping tiles, not just a selected expected-word patch.
            tiled=[]
            with Image.open(crop) as editor:
                for left in range(0,editor.width,400):
                    start=max(0,left-24);end=min(editor.width,left+424)
                    tile=crop.with_name(crop.stem+'-'+str(left)+'.png')
                    editor.crop((start,0,end,editor.height)).resize(((end-start)*3,editor.height*3)).save(tile)
                    for word in self.ocr.read(tile):
                        center=sum(p[0] for p in word['box'])/len(word['box'])/3+start
                        if left<=center<min(left+400,editor.width):
                            tiled.append((sum(p[1] for p in word['box'])/len(word['box']),center,word))
            words=[item[2] for item in sorted(tiled,key=lambda item:(round(item[0]/24),item[1]))]
            record['editor_ocr_method']='FULL_REGION_3X_TILES'
        record['editor_text'] = '\n'.join(line['text'] for line in words)
        record['editor_confidence'] = min((line['confidence'] for line in words), default=1.)
        return record

    def read_bubble(self, record, index=-1):
        from PIL import Image
        path = Path(record['path']).with_suffix('.bubble-'+str(index)+'.png')
        with Image.open(record['path']) as image:
            image.crop(record['boxes'][index]).save(path)
        with Image.open(path) as bubble:
            if bubble.width<=512 and bubble.height<=160:
                enlarged=path.with_suffix('.ocr.png')
                bubble.resize((bubble.width*3,bubble.height*3)).save(enlarged)
                path=enlarged
        words = self.ocr.read_lines(path) if isinstance(self.ocr,LocalOCR) else []
        if not words:words = self.ocr.read(path)
        return '\n'.join(line['text'] for line in words), min((line['confidence'] for line in words), default=0.)

    @staticmethod
    def appended(before, after):
        old, new = before['outgoing'], after['outgoing']
        if new[:-1] == old and len(new) == len(old) + 1:
            return True
        # A single automatic viewport scroll may remove old top bubbles. Keep
        # a nonempty unique unchanged suffix as an independent continuity anchor.
        anchor = new[:-1]
        return bool(anchor and len(anchor) < len(old) and old[-len(anchor):] == anchor
                    and sum(old[i:i+len(anchor)] == anchor for i in range(len(old)-len(anchor)+1)) == 1)

    def appended_with_ocr_anchors(self,before,after):
        """Strict redraw fallback: retained own-bubble suffix, pixels AND text.

        This is read-only. An unknown send is never retried to obtain proof.
        A clipped oldest bubble may leave; all remaining context must match.
        """
        from PIL import Image,ImageChops,ImageStat
        retained=len(after['boxes'])-1;ignored=0
        view=self.recipe.get('outgoing_viewport')
        if (view and 0<retained<=len(before['boxes'])
                and after['boxes'][0][1]<=view[1]+1):
            old=before['boxes'][len(before['boxes'])-retained];current=after['boxes'][0]
            if old[3]-old[1]>current[3]-current[1]+1:
                # Auto-scroll may leave a cropped piece of the oldest bubble
                # at the viewport edge. It is not a complete text anchor. The
                # remaining suffix still needs the same minimum number of
                # full old bubbles, exact text and tight pixels below.
                ignored=1;retained-=1
        if (before['window']!=after['window'] or not before['boxes']
                or retained>len(before['boxes']) or retained<min(2,len(before['boxes']))):return False
        dropped=len(before['boxes'])-retained
        for frame in (before,after):
            if sha256(Path(frame['path']).read_bytes()).hexdigest()!=frame['sha256']:return False
        proofs=[];read_old_text=getattr(self,'read_old_context_text',True)
        with Image.open(before['path']) as old,Image.open(after['path']) as new:
            for index,(a,b) in enumerate(zip(before['boxes'][dropped:],after['boxes'][ignored:ignored+retained])):
                if abs((a[2]-a[0])-(b[2]-b[0]))>1 or abs((a[3]-a[1])-(b[3]-b[1]))>1:return False
                first_image=old.crop(a).convert('RGB');second_image=new.crop(b).convert('RGB')
                # Rounded border coverage can gain one pixel during redraw.
                # Compare the shared printed interior; OCR still reads each
                # complete original bubble, including all its edge characters.
                width=min(first_image.width,second_image.width);height=min(first_image.height,second_image.height)
                if min(width,height)<5:return False
                # Native auto-scroll rounds old bubble baselines differently.
                # Register at most two pixels; all printed interior remains.
                candidates=[]
                for dx in range(-2,3):
                    for dy in range(-2,3):
                        diff=ImageChops.difference(first_image.crop((2,2,width-2,height-2)),
                            second_image.crop((2+dx,2+dy,width-2+dx,height-2+dy)))
                        maximum=max(high for low,high in diff.getextrema());mean=max(ImageStat.Stat(diff).mean)
                        # Actual retained bubbles changed antialias shades by
                        # up to 26/channel (mean 1.42), with the same full text.
                        # Keep the per-pixel ceiling and complete glyph OCR.
                        if maximum<=32 and mean<=2:candidates.append((mean,maximum,abs(dx)+abs(dy),dx,dy))
                if not candidates:return False
                mean,maximum,_,dx,dy=min(candidates)
                if not read_old_text:
                    # Normal production reads the new body once. Old context
                    # is compared with its actual frozen pixels, without OCR
                    # of every old bubble again before and after each send.
                    import numpy as np
                    original=np.asarray(first_image.crop((2,2,width-2,height-2))).astype(float)
                    ink=np.max(np.median(original.reshape(-1,3),axis=0)-original,axis=2)>64
                    if int(ink.sum())<20 or float(original.max()-original.min())<128:return False
                    proofs.append(dict(index=index+ignored,before_index=index+dropped,
                        maximum_channel_delta=maximum,maximum_mean_delta=mean,pixel_alignment=[dx,dy],
                        before_bubble_sha256=before['outgoing'][index+dropped],
                        after_bubble_sha256=after['outgoing'][index+ignored]))
                    continue
                first,c1=self.read_bubble(before,index+dropped);second,c2=self.read_bubble(after,index+ignored)
                confidence_ok=min(c1,c2)>=(.99 if first=='收到' else .98)
                # An old long anchor may receive a slightly lower OCR score
                # after scrolling. Only a substantially tighter pixel match,
                # one clear original read and identical complete glyph text
                # can establish continuity. New delivery text keeps its floor.
                tight_anchor=(len(first)>=80 and min(c1,c2)>=.97 and max(c1,c2)>=.98
                    and maximum<=16 and mean<=1.25)
                same_text=bool(first and ''.join(first.split())==''.join(second.split()))
                pixel_anchor=False
                if not same_text or not (confidence_ok or tight_anchor):
                    # A reread can confuse 一/— or a printed answer underline
                    # even though every old glyph remains in the same pixels.
                    # Only a much tighter full-interior match can bridge that
                    # OCR variation, alongside two other clear text anchors.
                    import numpy as np
                    original=np.asarray(first_image.crop((2,2,width-2,height-2))).astype(float)
                    ink=np.max(np.median(original.reshape(-1,3),axis=0)-original,axis=2)>64
                    pixel_anchor=(max(c1,c2)>=.98 and maximum<=16 and mean<=1.25
                        and int(ink.sum())>=20 and float(original.max()-original.min())>=128)
                    if not pixel_anchor:return False
                proofs.append(dict(index=index+ignored,before_index=index+dropped,before_text=first,after_text=second,
                    confidence=min(c1,c2),maximum_channel_delta=maximum,maximum_mean_delta=mean,
                    pixel_alignment=[dx,dy],ignored_edge_pixels=2,
                    one_pixel_border_difference=first_image.size!=second_image.size,
                    tight_pixel_continuity=tight_anchor and not confidence_ok,
                    pixel_continuity_with_ocr_variation=pixel_anchor))
        if not read_old_text:
            verified=after.get('new_bubble_readback')
            baseline=before['outgoing'][dropped:]
            if (not verified or verified.get('frame_sha256')!=after['sha256']
                    or verified.get('box')!=after['boxes'][-1]
                    or not verified.get('text') or verified['confidence']<verified['minimum_confidence']
                    or sum(before['outgoing'][i:i+len(baseline)]==baseline
                        for i in range(len(before['outgoing'])-len(baseline)+1))!=1):return False
            after['append_pixel_anchors']=proofs
            after['dropped_oldest_outgoing_bubbles']=dropped
            if ignored:after['ignored_clipped_context_bubbles']=ignored
            return True
        if (any(p['pixel_continuity_with_ocr_variation'] for p in proofs)
                and sum(not p['pixel_continuity_with_ocr_variation'] for p in proofs)<2):return False
        verified=after.get('new_bubble_readback')
        if (verified and isinstance(verified.get('frame_sha256'),str)
                and len(verified['frame_sha256'])==64 and verified['frame_sha256']==after['sha256']
                and verified.get('box')==after['boxes'][-1]):
            last,confidence=verified['text'],verified['confidence'];floor=verified['minimum_confidence']
        else:
            last,confidence=self.read_bubble(after,len(after['boxes'])-1)
            floor=.98 if len(last)>=80 else .99
        if not last or confidence<floor:return False
        baseline=[''.join(item['before_text'].split()) for item in proofs];current=baseline+[''.join(last.split())]
        # Repeated ACKs are valid within a unique ordered context. Reject a
        # repeated whole sequence, rather than rejecting any repeated word.
        if sum(current[i:i+len(baseline)]==baseline for i in range(len(current)-len(baseline)+1))!=1:return False
        after['append_ocr_anchors']=proofs
        after['dropped_oldest_outgoing_bubbles']=dropped
        if ignored:after['ignored_clipped_context_bubbles']=ignored
        return True

    def appended_with_viewport_pixels(self,before,after):
        """A short reply can scroll every old own bubble off the top.

        Retain the same single new-body read and verify a large unique overlap
        of the actual conversation, including incoming photos and questions.
        This only reconciles the original intent; it never submits anything.
        """
        from .wecom_native_history import scroll_overlap
        view=self.recipe.get('outgoing_viewport');verified=after.get('new_bubble_readback')
        if (getattr(self,'read_old_context_text',True) or not view or before['window']!=after['window']
                or not verified or not after['boxes'] or after.get('editor_text')
                or verified.get('frame_sha256')!=after['sha256'] or verified.get('box')!=after['boxes'][-1]
                or not verified.get('text') or verified['confidence']<verified['minimum_confidence']):return False
        for frame in (before,after):
            if sha256(Path(frame['path']).read_bytes()).hexdigest()!=frame['sha256']:return False
        overlap=scroll_overlap(before,after,view)
        if not overlap or overlap['overlap_rows']<500:return False
        shift=overlap['shift'];new_box=after['boxes'][-1]
        # The complete new own bubble must be below ALL retained old pixels.
        if new_box[1]<view[3]-2-shift:return False
        retained=[[b[0],b[1]-shift,b[2],b[3]-shift] for b in before['boxes']
            if b[1]-shift>view[1]+1]
        if len(retained)!=len(after['boxes'])-1:return False
        if any(max(abs(x-y) for x,y in zip(a,b))>2 for a,b in zip(retained,after['boxes'][:-1])):return False
        after['append_viewport_pixel_anchor']=dict(viewport=list(view),**overlap,
            before_sha256=before['sha256'],after_sha256=after['sha256'],
            new_bubble_below_retained_context=True)
        return True


class OperatorWindowProbe:
    simulated = False
    test_only = True
    def __init__(self, root, store, recipe, outbox_id):
        self.root, self.store, self.recipe = Path(root).resolve(), store, recipe
        self.outbox_id = outbox_id
        self.lock_path = str(self.root / 'data/windows-interactive-desktop.lock')
        self.path = self.root / 'data/private/wecom-background' / ('probe-' + outbox_id + '.json')
        self.conversation = WindowConversation(root, recipe, guard=self._guard)

    def _guard(self):
        row = self.store.one('SELECT * FROM outbox WHERE id=?', (self.outbox_id,))
        binding = self.store.one('SELECT * FROM bindings WHERE id=?', (row['binding_id'],)) if row else None
        if (not row or row['purpose'] != 'PROGRESS' or row['review_status'] != 'OPERATOR_AUTHORIZED'
                or row['simulated'] != 0 or row['answer_id'] or row['turn_id']
                or row['state'] not in ('PENDING', 'SENDING', 'SEND_UNKNOWN', 'SENT_UI_CONFIRMED')
                or not binding or not binding['verified']
                or (binding['group_key'], binding['student_key']) != ('OPERATOR_TEST_ONLY', self.recipe['target_key'])
                or self.recipe.get('authorized_test') is not True):
            raise PreflightFailure('AUTHORIZED_OPERATOR_PROBE_REQUIRED')

    def preflight(self, message):
        self._guard()
        if message.outbox_id != self.outbox_id or self.path.exists():
            raise PreflightFailure('EXISTING_PROBE_REQUIRES_READ_ONLY_RECONCILIATION')
        frame = self.conversation.observe()
        if frame['editor_text'] != message.body or frame['editor_confidence'] < .98:
            raise PreflightFailure('PROBE_DRAFT_READBACK_MISMATCH')

    def send(self, message):
        self._guard()
        before = self.conversation.observe()
        if before['editor_text'] != message.body or before['editor_confidence'] < .98:
            raise NotSubmitted('DRAFT_VERIFICATION_FAILED')
        record = dict(outbox_id=message.outbox_id, body_hash=message.body_hash, before=before,
                      state='SUBMISSION_INTENT', recipe=self.recipe, intent_at=now())
        # Persist exclusive intent before dispatch. Never replay this gesture.
        with self.path.open('x', encoding='utf-8') as file: json.dump(record, file, ensure_ascii=False)
        from .native_group_setup import _click
        _click(DirectedWindow(self.root,before,guard=self._guard),before,self.recipe['send_point'])
        return self.reconcile(message)

    def reconcile(self, message):
        try:
            self._guard()
            record = json.loads(self.path.read_text(encoding='utf-8'))
            if record['outbox_id'] != message.outbox_id or record['body_hash'] != message.body_hash:
                raise ValueError('PROBE_ATTEMPT_CHANGED')
            after = self.conversation.observe()
            text, confidence = self.conversation.read_bubble(after)
            confirmed = bool(not after['editor_text'] and (self.conversation.appended(record['before'], after)
                             or self.conversation.appended_with_ocr_anchors(record['before'],after))
                             and text == message.body and confidence >= .98)
            evidence = dict(confirmed=confirmed, simulated=False, body_hash=message.body_hash,
                            outbox_id=message.outbox_id, transport='WECOM_WINDOW_MESSAGES',
                            evidence=str(self.path), source_student_delivered=False,
                            formal_statistics_eligible=False, server_receipt=False,
                            verification='new outgoing bubble + exact local OCR text + empty composer',
                            text_confidence=confidence)
            if confirmed: evidence['confirmed_at'] = now()
            record.update(state='UI_CONFIRMED' if confirmed else 'SEND_UNKNOWN', after=after, receipt=evidence)
            self.path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
            return evidence
        except Exception:
            return dict(confirmed=False, simulated=False, reason='PROBE_READBACK_UNCONFIRMED',
                        source_student_delivered=False, formal_statistics_eligible=False)
