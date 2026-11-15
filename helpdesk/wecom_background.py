"""Exact-window Win32 capture and local OCR shared by the WeCom collector.

PrintWindow is deliberately isolated in a bounded child process: a hung client
must not hold the sender or its desktop lock. There is no screen-grab fallback,
window activation, clipboard access, or synthetic message metadata here.
"""
import ctypes
from ctypes import wintypes as w
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from uuid import uuid4
import time

from .wecom_native import NativeWeComTransport


def capture_window(root, handle=None, *, popup=False):
    """Child-process implementation; captures only the current verified HWND."""
    from PIL import Image
    root = Path(root).resolve()
    native = NativeWeComTransport({}, root, guard=lambda: None)
    before = native.focus_window()
    pointer = native.pointer()
    clipboard = native.user.GetClipboardSequenceNumber()
    main = native.main_window()
    target = main
    if popup:
        if type(handle) is not int or handle == main['handle']:
            raise ValueError('EXPLICIT_WECOM_POPUP_HANDLE_REQUIRED')
        target = native.focus_window(handle)
        class_name = ctypes.create_unicode_buffer(128)
        native.user.GetClassNameW(handle, class_name, 128)
        if (target['process_id'] != main['process_id'] or target['title']
                or class_name.value != 'WXworkWindow' or not native.user.IsWindowVisible(handle)
                or not 80 <= target['width'] <= 640 or not 80 <= target['height'] <= 640):
            raise ValueError('ACTUAL_WECOM_SMALL_POPUP_REQUIRED')
    elif handle is not None and target['handle'] != handle:
        raise ValueError('WECOM_WINDOW_CHANGED')
    handle = target['handle']
    if native.user.IsIconic(handle):
        raise ValueError('WECOM_WINDOW_MINIMIZED')
    width, height = target['width'], target['height']
    if not 100 <= width <= 8192 or not 100 <= height <= 8192 or width * height > 20_000_000:
        raise ValueError('WECOM_CAPTURE_GEOMETRY_INVALID')
    user = native.user
    gdi = ctypes.WinDLL('gdi32', use_last_error=True)
    user.GetWindowDC.argtypes = [w.HWND]; user.GetWindowDC.restype = w.HDC
    user.ReleaseDC.argtypes = [w.HWND, w.HDC]
    user.PrintWindow.argtypes = [w.HWND, w.HDC, w.UINT]
    gdi.CreateCompatibleDC.argtypes = [w.HDC]; gdi.CreateCompatibleDC.restype = w.HDC
    gdi.CreateCompatibleBitmap.argtypes = [w.HDC, ctypes.c_int, ctypes.c_int]
    gdi.CreateCompatibleBitmap.restype = w.HBITMAP
    gdi.SelectObject.argtypes = [w.HDC, w.HANDLE]; gdi.SelectObject.restype = w.HANDLE
    gdi.DeleteObject.argtypes = [w.HANDLE]; gdi.DeleteDC.argtypes = [w.HDC]
    gdi.GetDIBits.argtypes = [w.HDC, w.HBITMAP, w.UINT, w.UINT, ctypes.c_void_p, ctypes.c_void_p, w.UINT]
    dc = memory = bitmap = previous = None
    try:
        with native._physical_coordinates():
            dc = user.GetWindowDC(handle)
            if not dc: raise ValueError('WECOM_CAPTURE_DC_UNAVAILABLE')
            memory = gdi.CreateCompatibleDC(dc)
            bitmap = gdi.CreateCompatibleBitmap(dc, width, height)
            if not memory or not bitmap: raise ValueError('WECOM_CAPTURE_ALLOCATION_FAILED')
            previous = gdi.SelectObject(memory, bitmap)
            if not previous or previous == ctypes.c_void_p(-1).value:
                raise ValueError('WECOM_CAPTURE_ALLOCATION_FAILED')
            # DWM flush is only a rendering barrier, never identity evidence.
            ctypes.WinDLL('dwmapi').DwmFlush()
            if not user.PrintWindow(handle, memory, 2):
                raise ValueError('WECOM_PRINTWINDOW_FAILED')
            class Header(ctypes.Structure):
                _fields_ = [('size', w.DWORD), ('width', w.LONG), ('height', w.LONG),
                            ('planes', w.WORD), ('bits', w.WORD), ('compression', w.DWORD),
                            ('image_size', w.DWORD), ('x', w.LONG), ('y', w.LONG),
                            ('used', w.DWORD), ('important', w.DWORD)]
            info = Header(); info.size = ctypes.sizeof(Header)
            info.width = width; info.height = -height; info.planes = 1; info.bits = 32
            data = ctypes.create_string_buffer(width * height * 4)
            # A DIB source must be deselected before GetDIBits.
            gdi.SelectObject(memory, previous); previous = None
            if gdi.GetDIBits(memory, bitmap, 0, height, data, ctypes.byref(info), 0) != height:
                raise ValueError('WECOM_CAPTURE_PIXELS_UNAVAILABLE')
            image = Image.frombytes('RGB', (width, height), data.raw, 'raw', 'BGRX')
    finally:
        if previous and memory: gdi.SelectObject(memory, previous)
        if bitmap: gdi.DeleteObject(bitmap)
        if memory: gdi.DeleteDC(memory)
        if dc: user.ReleaseDC(handle, dc)
    if native.focus_window(handle) != target or native.main_window() != main:
        raise ValueError('WECOM_WINDOW_CHANGED_DURING_CAPTURE')
    unchanged = dict(foreground=native.focus_window() == before,
                     pointer=native.pointer() == pointer,
                     clipboard=native.user.GetClipboardSequenceNumber() == clipboard)
    if all(high - low < 3 for low, high in image.getextrema()):
        raise ValueError('WECOM_CAPTURE_BLANK')
    directory = root / 'data/private/wecom-background'
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (uuid4().hex + '.png'); image.save(path)
    from .storage import now
    result = dict(status='WINDOW_CAPTURED', backend='WIN32_PRINTWINDOW', window=target,
                  path=str(path), sha256=sha256(path.read_bytes()).hexdigest(),
                  observed_at=now(), unchanged=unchanged, input_performed=False)
    if popup:
        result.update(scope='WECOM_PROCESS_POPUP_OBSERVATION', main_window=main)
    path.with_suffix('.json').write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')
    return result


def capture(root, handle=None, *, timeout=12, popup=False):
    root = Path(root).resolve()
    arguments = [sys.executable, '-X', 'utf8', '-B', '-m', 'tools.wecom_background',
                 '_capture', '--workspace', str(root)]
    if handle is not None: arguments.extend(['--handle', str(handle)])
    if popup: arguments.append('--popup')
    try:
        child = subprocess.run(arguments, cwd=root, capture_output=True, text=True,
                               encoding='utf-8', timeout=timeout,
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except subprocess.TimeoutExpired:
        raise ValueError('WECOM_CAPTURE_TIMEOUT') from None
    value = json.loads(child.stdout)
    if child.returncode or value.get('status') != 'WINDOW_CAPTURED':
        raise ValueError(value.get('reason', 'WECOM_CAPTURE_FAILED'))
    path = Path(value['path']).resolve(strict=True)
    if not path.is_relative_to(root / 'data/private/wecom-background') or sha256(path.read_bytes()).hexdigest() != value['sha256']:
        raise ValueError('WECOM_CAPTURE_EVIDENCE_CHANGED')
    return value


class LocalOCR:
    """Lazy singleton per runtime; never loads a model on every idle poll."""
    def __init__(self):
        self.engine = None

    def _load(self):
        if self.engine is None:
            from rapidocr import RapidOCR
            self.engine = RapidOCR(params={'EngineConfig.onnxruntime.intra_op_num_threads': 2,
                                          'EngineConfig.onnxruntime.inter_op_num_threads': 1})
        return self.engine

    def read(self, path):
        self._load()
        output = self.engine(str(path))
        result = zip(output.boxes, output.txts, output.scores) if output.boxes is not None else []
        return [dict(box=box, text=text, confidence=float(confidence))
                for raw, text, confidence in result for box in [raw.tolist()]]

    def read_lines(self,path):
        """Read every printed row of a plain editor/bubble without downscaling.

        Pixel rows locate complete lines, never expected words. Direct native
        line recognition avoids shrinking a wide short editor below legibility.
        This is not used for source photos or arbitrary document layouts.
        """
        from PIL import Image
        import numpy as np
        self._load()
        with Image.open(path) as image:rgb=np.asarray(image.convert('RGB'))
        background=np.median(rgb.reshape(-1,3),axis=0)
        # The approved light client prints dark text on white/blue. Rounded
        # bubble corners expose a brighter chat background, not extra text.
        mask=np.max(background-rgb.astype(float),axis=2)>35
        # One-pixel edges/caret alone cannot create a printed text row.
        mask[:1,:]=False;mask[-1:,:]=False;mask[:,:1]=False;mask[:,-1:]=False
        ys=np.flatnonzero(mask.sum(axis=1)>=3)
        groups=[]
        for y in ys:
            if not groups or y-groups[-1][-1]>3:groups.append([])
            groups[-1].append(int(y))
        refined=[]
        for group in groups:
            if group[-1]-group[0]<=30:
                refined.append(group);continue
            # Latin descenders and the next Chinese row can leave only two
            # blank pixel rows. The three-row tolerance above then merges
            # several full lines into one recognition crop. Split an oversized
            # group, at actual blank rows, into complete plausible text rows.
            separate=[]
            for y in group:
                if not separate or y-separate[-1][-1]>2:separate.append([])
                separate[-1].append(y)
            if len(separate)<2 or any(not 8<=row[-1]-row[0]<=30 for row in separate):
                return self.read(path)
            refined.extend(separate)
        groups=refined
        boxes=[];pixels=[];clipped=[]
        for group in groups:
            top=max(0,group[0]-2);bottom=min(rgb.shape[0],group[-1]+3)
            xs=np.flatnonzero(mask[top:bottom].any(axis=0))
            if not len(xs):continue
            left=max(0,int(xs[0])-3);right=min(rgb.shape[1],int(xs[-1])+4)
            if right-left<3:continue
            boxes.append([[left,top],[right,top],[right,bottom],[left,bottom]])
            pixels.append(rgb[top:bottom,left:right,::-1].copy())
            clipped.append(group[0]<=2 or group[-1]>=rgb.shape[0]-3)
        if not pixels:return []
        output=self.engine.recognize_txt(pixels)
        if len(output.txts)!=len(boxes):raise ValueError('COMPLETE_NATIVE_LINE_RECOGNITION_REQUIRED')
        result=[]
        for box,text,score,edge,pixel in zip(boxes,output.txts,output.scores,clipped,pixels):
            partial_edge=pixel.shape[0]<14 and (box[0][1]<6 or box[2][1]>rgb.shape[0]-10)
            item=dict(box=box,text=text,confidence=float(score),clipped=edge or partial_edge or not text and pixel.shape[0]<8)
            if text and score<.99 and not edge:
                # A wide neighboring row changes recognizer batch padding and
                # can lower a short line's score. Re-read its original pixels
                # alone before considering any image resampling.
                alone=self.engine.recognize_txt([pixel])
                if len(alone.txts)==1 and alone.scores[0]>item['confidence']:
                    if item['confidence']>=.98 and alone.txts[0]!=item['text']:
                        item.setdefault('ocr_alternatives',[]).append(dict(text=alone.txts[0],confidence=float(alone.scores[0]),batch_size=1))
                    else:
                        item.update(batch_text=text,batch_confidence=float(score),recognition_batch_size=1,
                            text=alone.txts[0],confidence=float(alone.scores[0]))
                if item['confidence']>=.99:
                    result.append(item);continue
                # Resample only this complete actual row, never expected words.
                rgb_line=Image.fromarray(pixel[:,:,::-1])
                enlarged=rgb_line.resize((rgb_line.width*2,rgb_line.height*2),Image.Resampling.LANCZOS)
                again=self.engine.recognize_txt([np.asarray(enlarged)[:,:,::-1].copy()])
                if len(again.txts)==1 and again.scores[0]>item['confidence']:
                    # Keep a usable original reading when hypotheses disagree;
                    # a higher neural score alone cannot change printed glyphs.
                    if item['confidence']>=.98 and again.txts[0]!=item['text']:
                        item.setdefault('ocr_alternatives',[]).append(dict(text=again.txts[0],confidence=float(again.scores[0]),scale=2))
                    else:
                        item.update(native_text=item['text'],native_confidence=item['confidence'],
                            text=again.txts[0],confidence=float(again.scores[0]),recognition_scale=2)
            if not item['clipped'] and item['confidence']<.99:
                from .native_text_spans import read_spans
                spans=read_spans(self,pixel)
                if spans and spans['confidence']>=.98 and spans['minimum_span_confidence']>=.95:
                    # CTC word coordinates can assign a trailing Chinese full
                    # stop to an English crop; that recognizer then drops it.
                    # A usable whole-row reading must not lose its printed
                    # punctuation merely because the split score is higher.
                    punctuation=lambda text:''.join(c for c in text if c in '，。；：？！、')
                    if item['confidence']>=.98 and punctuation(item['text'])!=punctuation(spans['text']):
                        item.setdefault('ocr_alternatives',[]).append(dict(**spans,method='BILINGUAL_SPANS'))
                    else:
                        item.update(native_text=item['text'],native_confidence=item['confidence'],**spans)
            result.append(item)
        return result


def restore_bound_background(root,recipe):
    """Legacy entry: fit this runtime recipe to pixels, never show/move a window."""
    before=dict(recipe['window']);frame=bound_background_frame(root,recipe)
    return recipe.get('background_layout_proof') if frame['window']!=before else None


def bound_background_frame(root,recipe,*,frame=None):
    """Read the existing HWND and locate a resized history pane in real pixels.

    Current client support keeps the verified height and left-hand identities.
    Only horizontal pane movement is derived from its uniquely matching header.
    No identity pin, source timestamp, authorization or persisted recipe changes.
    """
    from copy import deepcopy
    from PIL import Image
    import cv2
    import numpy as np
    frame=frame or capture(root,recipe['window']['handle'])
    expected=recipe['window'];actual=frame['window'];bounds=recipe.get('display_bounds')
    if (any(actual.get(k)!=expected.get(k) for k in ('handle','process_id','process','title'))
            or actual['height']!=expected['height'] or not bounds
            or not bounds[0]<=actual['left']<bounds[2] or not bounds[1]<=actual['top']<bounds[3]):
        raise ValueError('BACKGROUND_LAYOUT_REQUIRES_REBIND')
    original=recipe.get('background_layout_original') or deepcopy({key:recipe[key] for key in
        ('window','history_viewport','chat_viewport','outgoing_viewport','outgoing_right','editor_box',
         'compose_point','send_point') if key in recipe})
    reference=recipe.get('identity_reference') or {}
    path=Path(reference.get('path','')).resolve(strict=True)
    if (not path.is_relative_to(Path(root).resolve()/'data/private')
            or sha256(path.read_bytes()).hexdigest()!=reference.get('sha256')):
        raise ValueError('BACKGROUND_LAYOUT_REFERENCE_CHANGED')
    left=(original['history_viewport'][0] if 'history_viewport' in original else original['outgoing_viewport'][2]+14)
    anchor=[left+16,115,left+406,195]
    def locate(old,current):
        template=np.asarray(old.crop(anchor).convert('RGB'))
        pixels=np.asarray(current.convert('RGB'));strip=pixels[anchor[1]:anchor[3]]
        if strip.shape[1]<template.shape[1]:return [],pixels
        result=cv2.matchTemplate(strip,template,cv2.TM_SQDIFF_NORMED)
        candidates=np.flatnonzero(result[0]<=.00025)
        matches=[int(x) for x in candidates if np.abs(strip[:,x:x+template.shape[1]].astype('int16')-
            template.astype('int16')).max()<=40]
        return matches,pixels
    with Image.open(path) as old,Image.open(frame['path']) as current:
        if not identity_matches(current,recipe,'account'):raise ValueError('WECOM_BOUND_ACCOUNT_CHANGED')
        matches,pixels=locate(old,current)
    if not matches:
        # This client closes its history pane (and shrinks its width) on a
        # conversation switch. Open only the uniquely matched original
        # history toolbar icon, after the FULL target header has been proved.
        # No top-toolbar assistant, guessed coordinates, or global shortcut.
        with Image.open(path) as old,Image.open(frame['path']) as current:
            if not identity_matches(current,recipe,'header'):raise ValueError('BACKGROUND_TARGET_HEADER_NOT_CONFIRMED')
            patch=np.asarray(old.convert('RGB'))[1110:1145,885:920]
            strip=np.asarray(current.convert('RGB'))[1110:1145,380:1400]
            result=cv2.matchTemplate(strip,patch,cv2.TM_SQDIFF_NORMED)
            ys,xs=np.where(result<.00001)
            if len(xs)!=1:raise ValueError('BACKGROUND_HISTORY_BUTTON_NOT_UNIQUE')
            point=[380+int(xs[0])+17,1127]
        control=DirectedWindow(root,frame,guard=lambda:None)
        from .native_group_setup import _click
        try:_click(control,frame,point)
        except ValueError as error:
            # Opening the verified pane changes this client's width. It is
            # navigation only; validate the resulting real HWND and full pins
            # below instead of treating that expected resize as a send result.
            if str(error)!='WECOM_WINDOW_CHANGED':raise
        time.sleep(.2)
        if control.native.focus_window()['process']=='WXWork':raise ValueError('WECOM_BECAME_FOREGROUND')
        frame=capture(root,recipe['window']['handle']);actual=frame['window']
        if (any(actual.get(k)!=expected.get(k) for k in ('handle','process_id','process','title','height'))
                or not bounds[0]<=actual['left']<bounds[2] or not bounds[1]<=actual['top']<bounds[3]):
            raise ValueError('BACKGROUND_LAYOUT_REQUIRES_REBIND')
        with Image.open(path) as old,Image.open(frame['path']) as current:
            if not all(identity_matches(current,recipe,k) for k in ('account','header')):
                raise ValueError('BACKGROUND_TARGET_HEADER_NOT_CONFIRMED')
            matches,pixels=locate(old,current)
    if len(matches)!=1:raise ValueError('BACKGROUND_LAYOUT_ANCHOR_NOT_UNIQUE')
    if frame['window']==recipe['window'] and matches[0]==anchor[0]:return frame
    with Image.open(path) as old:
        delta=matches[0]-anchor[0]
        proof=dict(reference=reference,reference_box=anchor,matched_box=[anchor[0]+delta,anchor[1],anchor[2]+delta,anchor[3]],
            frame=frame,horizontal_translation=delta,method='UNIQUE_OBSERVED_HISTORY_PANE_HEADER',
            window_move_performed=False,foreground_activation_requested=False)
    recipe.update(deepcopy(original))
    if 'history_viewport' in recipe:
        recipe['history_viewport'][0]+=delta;recipe['history_viewport'][2]+=delta
    for key in ('chat_viewport','outgoing_viewport','editor_box'):
        if key in recipe:recipe[key][2]+=delta
    if 'outgoing_right' in recipe:recipe['outgoing_right']+=delta
    if 'send_point' in recipe:recipe['send_point'][0]+=delta
    for key in ('history_viewport','chat_viewport','outgoing_viewport','editor_box'):
        if key in recipe:
            x1,y1,x2,y2=recipe[key]
            if not 0<=x1<x2<=pixels.shape[1] or not 0<=y1<y2<=pixels.shape[0]:
                raise ValueError('BACKGROUND_LAYOUT_REGIONS_OUTSIDE_CAPTURE')
    recipe.update(window=actual,background_layout_original=original,background_layout_proof=proof)
    return frame


def identity_matches(image,recipe,field):
    from .mcp_test_delivery import pixel_hash
    if pixel_hash(image,recipe[field+'_box'])==recipe[field+'_hash']:return True
    reference=recipe.get('identity_reference')
    if not reference:return False
    from PIL import Image,ImageChops
    path=Path(reference['path']).resolve(strict=True)
    if sha256(path.read_bytes()).hexdigest()!=reference['sha256']:return False
    with Image.open(path) as old:
        if pixel_hash(old,recipe[field+'_box'])!=recipe[field+'_hash']:return False
        diff=ImageChops.difference(old.crop(recipe[field+'_box']).convert('RGB'),image.crop(recipe[field+'_box']).convert('RGB'))
        if all(high<=1 for low,high in diff.getextrema()):return True
        # A client restart can repaint identical glyphs with different light
        # antialias shades. Retain the exact dark-stroke mask: changing even
        # one letter/digit pixel still fails. The avatar permits only the
        # measured three-level color-rounding variation, never a new portrait.
        if field=='account':return all(high<=3 for low,high in diff.getextrema())
        if field!='header' or any(high>40 for low,high in diff.getextrema()):return False
        import numpy as np
        before=np.asarray(old.crop(recipe[field+'_box']).convert('RGB')).mean(axis=2)<128
        current=np.asarray(image.crop(recipe[field+'_box']).convert('RGB')).mean(axis=2)<128
        return bool(before.any() and np.array_equal(before,current))


def select_bound_conversation(root,recipe,ocr):
    """Select a unique, actually visible trusted sidebar name without focus."""
    from PIL import Image
    frame=capture(root,recipe['window']['handle'])
    actual=frame['window'];expected=recipe['window'];bounds=recipe.get('display_bounds')
    if (any(actual.get(k)!=expected.get(k) for k in ('handle','process_id','process','title','height'))
            or not bounds or not bounds[0]<=actual['left']<bounds[2] or not bounds[1]<=actual['top']<bounds[3]):
        raise ValueError('WECOM_BOUND_WINDOW_CHANGED')
    def target_frame(observed):
        if recipe.get('background_restore') is True:return bound_background_frame(root,recipe,frame=observed)
        if observed['window']!=recipe['window']:raise ValueError('WECOM_BOUND_WINDOW_CHANGED')
        return observed
    with Image.open(frame['path']) as image:
        if not identity_matches(image,recipe,'account'):raise ValueError('WECOM_BOUND_ACCOUNT_CHANGED')
        if identity_matches(image,recipe,'header'):return target_frame(frame)
        view=recipe['sidebar_viewport'];matches=[]
        def candidate(label):
            from .native_group_setup import canonical
            import re
            label=''.join(label.split())
            if label in {recipe['target_name'],recipe['target_name']+'外部',*recipe.get('sidebar_aliases',[])}:return True
            # A class label only locates sidebar candidates; the complete pinned
            # header below establishes the destination. Emoji OCR must not make
            # the two 27S rows unnavigable or weaken their final identities.
            cohort=re.match(r'[0-9]{2}[A-Za-z]',label)
            wanted=re.match(r'[0-9]{2}[A-Za-z]',recipe['target_name'])
            if cohort and wanted and cohort[0]==wanted[0]:return True
            prefix=re.split(r'[.·…]',canonical(label).replace('外部',''))[0]
            # A visible abbreviated title only locates a navigation candidate.
            # The complete pinned header/account below remain mandatory.
            return len(prefix)>=6 and canonical(recipe['target_name']).startswith(prefix)
        for top in range(view[1],view[3],180):
            lower=max(view[1],top-20);bottom=min(view[3],top+200)
            tile=Path(frame['path']).with_suffix('.sidebar-'+str(top)+'.png')
            image.crop((view[0],lower,view[2],bottom)).resize(((view[2]-view[0])*3,(bottom-lower)*3)).save(tile)
            for word in ocr.read(tile):
                label=''.join(word['text'].split())
                if not candidate(label):continue
                y=sum(p[1] for p in word['box'])/len(word['box'])/3+lower
                x=sum(p[0] for p in word['box'])/len(word['box'])/3+view[0]
                if top<=y<min(top+180,view[3]):matches.append((x,y))
        if not matches:
            for word in ocr.read(frame['path']):
                x,y=[sum(p[k] for p in word['box'])/len(word['box']) for k in (0,1)]
                if view[0]<x<view[2] and view[1]<y<view[3] and candidate(word['text']):matches.append((x,y))
    if not 1<=len(matches)<=3:raise ValueError('TRUSTED_SIDEBAR_GROUP_NOT_UNIQUE_OR_VISIBLE')
    # Truncated 27S titles can share one visible prefix. Only the complete
    # pinned title below establishes a target; candidate navigation sends no
    # content and never treats a truncated sidebar label as a binding.
    for x,y in matches:
        controller=DirectedWindow(root,frame,guard=lambda:None)
        from .native_group_setup import _click
        try:_click(controller,frame,[round(x),round(y)])
        except ValueError as error:
            if str(error)!='WECOM_WINDOW_CHANGED':raise
        if controller.native.focus_window()['process']=='WXWork':raise ValueError('WECOM_BECAME_FOREGROUND')
        for attempt in range(4):
            after=capture(root,recipe['window']['handle'])
            with Image.open(after['path']) as image:
                if not identity_matches(image,recipe,'account'):raise ValueError('BACKGROUND_TARGET_ACCOUNT_CHANGED')
                if identity_matches(image,recipe,'header'):return target_frame(after)
            if attempt<3:time.sleep(.3)
        frame=after
    raise ValueError('BACKGROUND_TARGET_HEADER_NOT_CONFIRMED')


def refresh_bound_history(root,recipe,ocr):
    """Reopen this actual bound room's history; the open pane is a snapshot."""
    from PIL import Image
    import cv2,numpy as np
    root=Path(root).resolve();before=select_bound_conversation(root,recipe,ocr)
    reference=recipe['identity_reference'];path=Path(reference['path'])
    if sha256(path.read_bytes()).hexdigest()!=reference['sha256']:
        raise ValueError('BACKGROUND_LAYOUT_REFERENCE_CHANGED')
    original=recipe.get('background_layout_original') or recipe
    old_left=original['history_viewport'][0];left=recipe['history_viewport'][0]
    with Image.open(path) as saved,Image.open(before['path']) as current:
        patch=np.asarray(saved.convert('RGB'))[117:145,old_left+408:old_left+435]
        strip=np.asarray(current.convert('RGB'))[117:145,left:current.getbbox()[2]-1]
        values=cv2.matchTemplate(strip,patch,cv2.TM_SQDIFF_NORMED);ys,xs=np.where(values<.00001)
        if len(xs)!=1:raise ValueError('ORIGINAL_HISTORY_CLOSE_ICON_NOT_UNIQUE')
        point=[left+int(xs[0])+13,131]
    controller=DirectedWindow(root,before,guard=lambda:None)
    from .native_group_setup import _click
    try:_click(controller,before,point)
    except ValueError as error:
        if str(error)!='WECOM_WINDOW_CHANGED':raise
    time.sleep(.2);closed=capture(root,recipe['window']['handle'])
    with Image.open(closed['path']) as image:
        if not all(identity_matches(image,recipe,k) for k in ('account','header')):
            raise ValueError('BACKGROUND_TARGET_HEADER_NOT_CONFIRMED')
    after=select_bound_conversation(root,recipe,ocr)
    evidence=dict(before=before,closed=closed,after=after,target_key=recipe['group_key'],
        close_point=point,method='REOPEN_ORIGINAL_BOUND_HISTORY_QUERY',send_performed=False,
        foreground_activation_requested=False,clipboard_accessed=False)
    proof=Path(after['path']).with_suffix('.history-refresh.json')
    proof.write_text(json.dumps(evidence,ensure_ascii=False,indent=2),encoding='utf8')
    return dict(path=str(proof),sha256=sha256(proof.read_bytes()).hexdigest())


class DirectedWindow:
    """Bounded window messages. No global key, cursor, clipboard or activation API."""
    def __init__(self, root, evidence, *, guard):
        self.native = NativeWeComTransport({}, root, guard=guard)
        self.guard = guard
        self.target = evidence['window']
        self.root = Path(root).resolve()
        if self.native.main_window() != self.target:
            raise ValueError('WECOM_WINDOW_CHANGED')
        self.user = self.native.user
        self.user.SendMessageTimeoutW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM,
            w.UINT, w.UINT, ctypes.POINTER(ctypes.c_size_t)]
        self.user.SendMessageTimeoutW.restype = w.LPARAM
        foreground = self.native.focus_window()
        if foreground['process'] == 'WXWork':
            raise ValueError('WECOM_IN_USE_BY_OPERATOR')
        self.foreground = (foreground['handle'], foreground['process_id'])
        self.pointer = self.native.pointer()
        self.clipboard = self.user.GetClipboardSequenceNumber()

    def check(self):
        self.guard()
        self.native._check_modifiers()
        self.native._interactive_desktop()
        current = self.native.focus_window()
        # The operator may keep using unrelated applications. These directed
        # messages never read their keyboard, pointer or clipboard as input.
        if current['process'] == 'WXWork':
            raise ValueError('WECOM_BECAME_FOREGROUND')
        if self.native.main_window() != self.target:
            raise ValueError('WECOM_WINDOW_CHANGED')

    def _message(self, message, wp, lp):
        self.check()
        result = ctypes.c_size_t()
        if not self.user.SendMessageTimeoutW(self.target['handle'], message, wp, lp, 0x22, 500, ctypes.byref(result)):
            raise ValueError('WINDOW_MESSAGE_RESULT_UNKNOWN')
        self.check()

    def click(self, point):
        x, y = point
        if (any(type(v) is not int for v in point) or not 0 <= x < min(self.target['width'], 32768)
                or not 0 <= y < min(self.target['height'], 32768)):
            raise ValueError('POINT_OUTSIDE_WECOM_WINDOW')
        lp = (y << 16) | x
        self.check()
        # Qt must consume a queued gesture, as in the reference collector.
        # Synchronous SendMessage may update hover/focus without its normal
        # input-queue handling. Always release a queued button-down, including
        # when a later observation detects foreground activation.
        self.user.PostMessageW.argtypes=[w.HWND,w.UINT,w.WPARAM,w.LPARAM]
        self.user.PostMessageW.restype=w.BOOL
        if not self.user.PostMessageW(self.target['handle'],0x200,0,lp):
            raise ValueError('BACKGROUND_MOUSE_MESSAGE_NOT_QUEUED')
        time.sleep(.01)
        self.check()
        if not self.user.PostMessageW(self.target['handle'],0x201,1,lp):
            raise ValueError('BACKGROUND_MOUSE_MESSAGE_NOT_QUEUED')
        try:time.sleep(.02)
        finally:
            if not self.user.PostMessageW(self.target['handle'],0x202,0,lp):
                raise ValueError('BACKGROUND_MOUSE_RELEASE_NOT_QUEUED')
        time.sleep(.06)
        self.check()

    def type_text(self, text):
        # No Enter or shortcuts; submission has a separate guarded send control.
        if not isinstance(text, str) or not text or len(text) > 6000 or any(c in text for c in ('\x00', '\r', '\n', '\t')):
            raise ValueError('BOUNDED_SINGLE_LINE_TEXT_REQUIRED')
        self.user.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
        self.user.PostMessageW.restype = w.BOOL
        data = text.encode('utf-16-le')
        for offset in range(0, len(data), 2):
            self.check()
            # Let the client's normal input queue consume WM_CHAR, as for
            # background mouse gestures. A queued character is only draft
            # preparation; the sender still reads the complete real editor
            # before recording submission intent or clicking Send.
            if not self.user.PostMessageW(self.target['handle'], 0x102,
                    int.from_bytes(data[offset:offset+2], 'little'), 1):
                raise ValueError('BACKGROUND_TEXT_MESSAGE_NOT_QUEUED')
            if offset % 64 == 62:
                time.sleep(.01)
        time.sleep(.06)
        self.check()

    def scroll(self, point, steps):
        if (not isinstance(point,list) or len(point)!=2 or any(type(v) is not int for v in point)
                or type(steps) is not int or not -1<=steps<=1 or steps==0
                or not 0<=point[0]<self.target['width'] or not 0<=point[1]<self.target['height']):
            raise ValueError('BOUNDED_NATIVE_SCROLL_POINT_REQUIRED')
        self.check()
        position=w.POINT(*point)
        self.user.ClientToScreen.argtypes=[w.HWND,ctypes.POINTER(w.POINT)]
        self.user.ClientToScreen.restype=w.BOOL
        with self.native._physical_coordinates():
            if not self.user.ClientToScreen(self.target['handle'],ctypes.byref(position)):
                raise ValueError('NATIVE_SCROLL_COORDINATES_UNAVAILABLE')
            if not -32768<=position.x<32768 or not -32768<=position.y<32768:
                raise ValueError('NATIVE_SCROLL_COORDINATES_OUTSIDE_LIMIT')
            self._message(0x20A,((120*steps)&0xffff)<<16,((position.y&0xffff)<<16)|(position.x&0xffff))
        time.sleep(.2)
        self.check()


class DirectedPopup(DirectedWindow):
    """Only mouse selection in an actually captured same-process small popup."""
    def __init__(self, root, evidence, *, guard):
        if evidence.get('scope') != 'WECOM_PROCESS_POPUP_OBSERVATION':
            raise ValueError('ACTUAL_WECOM_POPUP_CAPTURE_REQUIRED')
        super().__init__(root, dict(evidence, window=evidence['main_window']), guard=guard)
        self.main = self.target
        self.target = evidence['window']
        if self.target['process_id'] != self.main['process_id']:
            raise ValueError('WECOM_POPUP_PROCESS_CHANGED')
        self.check()

    def check(self):
        self.guard()
        self.native._check_modifiers()
        if self.native.focus_window()['process'] == 'WXWork':
            raise ValueError('WECOM_BECAME_FOREGROUND')
        if self.native.main_window() != self.main or self.native.focus_window(self.target['handle']) != self.target:
            raise ValueError('WECOM_WINDOW_CHANGED')

    def _message(self, message, wp, lp):
        if message not in (0x200, 0x201, 0x202, 0x203):
            raise ValueError('POPUP_MOUSE_SELECTION_ONLY')
        # Qt popup selection must pass through its message loop. A synchronous
        # SendMessage can update hover while leaving the date unselected.
        self.check()
        self.user.PostMessageW.argtypes=[w.HWND,w.UINT,w.WPARAM,w.LPARAM]
        self.user.PostMessageW.restype=w.BOOL
        if not self.user.PostMessageW(self.target['handle'],message,wp,lp):
            raise ValueError('POPUP_MOUSE_MESSAGE_NOT_QUEUED')
        time.sleep(.02)

    def type_text(self, text):
        raise ValueError('POPUP_MOUSE_SELECTION_ONLY')
