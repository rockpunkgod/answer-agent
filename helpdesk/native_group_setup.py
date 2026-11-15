"""Bounded local-model setup for explicitly authorized native WeCom groups.

Only navigation and observed account/header/calendar evidence are collected.
No question interpretation, answer generation, clipboard access or send input.
The original Collector, workbench and Outbox continue to own the workflow.
"""
from copy import deepcopy
import ctypes
from ctypes import wintypes as w
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import time
import unicodedata
from uuid import uuid4
from zoneinfo import ZoneInfo

from .locking import resource_lock
from .storage import now


def canonical(text):
    return ''.join(c for c in unicodedata.normalize('NFKC',text) if
        not c.isspace() and unicodedata.category(c) not in ('So','Sk','Mn','Cf'))


def _json(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_suffix('.tmp');temp.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf8')
    temp.replace(path)


def _point(control,frame,xy):
    from PIL import Image
    rect=w.RECT();control.user.GetClientRect.argtypes=[w.HWND,ctypes.POINTER(w.RECT)]
    with Image.open(frame['path']) as image:extent=image.getbbox()
    if not hasattr(control,'main'):
        # The main client's posted mouse messages consume physical client
        # pixels. PrintWindow's painted extent can be system-DPI virtualized.
        # The calendar popup has a separate, verified recipient-coordinate
        # contract below; applying it to the main window misses its controls.
        with control.native._physical_coordinates():
            if not control.user.GetClientRect(frame['window']['handle'],ctypes.byref(rect)):
                raise ValueError('NATIVE_CLIENT_RECT_REQUIRED')
        return [round(xy[0]*rect.right/extent[2]),round(xy[1]*rect.bottom/extent[3])]
    previous=control.user.SetThreadDpiAwarenessContext(-1)
    if not previous:raise ValueError('DPI_CONTEXT_REQUIRED')
    try:
        if not control.user.GetClientRect(frame['window']['handle'],ctypes.byref(rect)):
            raise ValueError('NATIVE_CLIENT_RECT_REQUIRED')
        caller_dpi=control.user.GetDpiForSystem()
    finally:
        if not control.user.SetThreadDpiAwarenessContext(previous):raise ValueError('DPI_CONTEXT_RESTORE_UNCONFIRMED')
    control.user.GetDpiForWindow.argtypes=[w.HWND];control.user.GetDpiForWindow.restype=w.UINT
    target_dpi=control.user.GetDpiForWindow(frame['window']['handle'])
    width,height=rect.right*target_dpi/caller_dpi,rect.bottom*target_dpi/caller_dpi
    if max(abs(width-extent[2]),abs(height-extent[3]))>2:
        raise ValueError('BACKGROUND_BITMAP_AND_RECIPIENT_COORDINATES_DIFFER')
    return [round(xy[0]*width/extent[2]),round(xy[1]*height/extent[3])]


def _center(row):return [sum(p[k] for p in row['box'])/len(row['box']) for k in (0,1)]


def _click(control,frame,xy):
    with control.native._physical_coordinates():
        control.click(_point(control,frame,xy))


def calendar_focus_day(frame,rows,ocr=None):
    """Read the calendar's blue outline, excluding the number/hover fill."""
    from PIL import Image
    import numpy as np,cv2
    with Image.open(frame['path']) as image:rgb=np.asarray(image.convert('RGB'))
    blue=(rgb[:,:,0]<100)&(rgb[:,:,1]>80)&(rgb[:,:,1]<210)&(rgb[:,:,2]>210)
    contours,_=cv2.findContours(blue.astype('uint8'),cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
    circles=[]
    for contour in contours:
        x,y,width,height=cv2.boundingRect(contour);area=cv2.contourArea(contour);length=cv2.arcLength(contour,True)
        if y>70 and 24<=width<=40 and 24<=height<=40 and length and 4*3.14159265*area/length**2>.75:
            circles.append((x,y,width,height))
    if len(circles)!=1:raise ValueError('UNIQUE_NATIVE_CALENDAR_FOCUS_DAY_REQUIRED')
    x,y,width,height=circles[0];path=Path(frame['path']).with_suffix('.focus-number.png')
    with Image.open(frame['path']) as image:
        crop=image.crop((x+5,y+5,x+width-5,y+height-5));crop.resize((crop.width*4,crop.height*4)).save(path)
    if ocr is None:
        from .wecom_background import LocalOCR
        ocr=LocalOCR()
    numbers=[r for r in ocr.read(path) if re.fullmatch(r'\d{1,2}',r['text']) and r['confidence']>=.99]
    if len(numbers)!=1 or not 1<=int(numbers[0]['text'])<=31:raise ValueError('CLEAR_NATIVE_CALENDAR_FOCUS_NUMBER_REQUIRED')
    return int(numbers[0]['text'])


def _date_filter(root,recipe,ocr,requested):
    from PIL import Image
    from .wecom_background import capture,DirectedWindow,DirectedPopup
    from .wecom_native import NativeWeComTransport
    native=NativeWeComTransport({},root,guard=lambda:None)
    frame=capture(root,recipe['window']['handle']);rows=ocr.read(frame['path'])
    dates=[r for r in rows if r['text']=='日期' and min(p[0] for p in r['box'])>1660 and 250<min(p[1] for p in r['box'])<310]
    if len(dates)!=1:raise ValueError('VISIBLE_NATIVE_HISTORY_DATE_CONTROL_REQUIRED')
    control=DirectedWindow(root,frame,guard=lambda:None)
    choices=[]
    @ctypes.WINFUNCTYPE(w.BOOL,w.HWND,w.LPARAM)
    def visit(handle,_):
        pid=w.DWORD();native.user.GetWindowThreadProcessId(handle,ctypes.byref(pid))
        if pid.value==recipe['window']['process_id'] and native.user.IsWindowVisible(handle):
            cls=ctypes.create_unicode_buffer(128);native.user.GetClassNameW(handle,cls,128)
            if cls.value=='WXworkWindow':
                item=native.focus_window(handle)
                if 200<=item['width']<=400 and 200<=item['height']<=400:choices.append(item)
        return True
    native.user.EnumWindows(visit,0)
    if not choices:
        _click(control,frame,_center(dates[0]))
        # Queued mouse input returns before Qt creates the popup. Observe the
        # same request for a bounded interval, without clicking a second time.
        for _ in range(20):
            choices.clear();native.user.EnumWindows(visit,0)
            if choices:break
            time.sleep(.05)
    if len(choices)!=1:raise ValueError('ONE_NATIVE_CALENDAR_POPUP_REQUIRED')
    popup=choices[0]
    # The approved second-monitor rectangle contains this entire small popup.
    bounds=recipe['display_bounds'];left=bounds[2]-320;top=bounds[1]+360
    with native._physical_coordinates():native.user.SetWindowPos(popup['handle'],0,left,top,300,300,0x14)
    frames=[]
    for attempt in range(3):
        current=capture(root,popup['handle'],popup=True);frames.append(current);rows=ocr.read(current['path'])
        path=Path(current['path']).with_suffix('.month.png')
        with Image.open(current['path']) as image:image.crop((0,0,250,40)).resize((750,120)).save(path)
        months=[r for r in ocr.read(path) if re.fullmatch(r'\d{4}年\d{1,2}月',re.sub(r'\s+','',r['text'])) and r['confidence']>=.99]
        if len(months)!=1:raise ValueError('ACTUAL_NATIVE_CALENDAR_YEAR_REQUIRED')
        year,month=map(int,re.findall(r'\d+',months[0]['text']))
        delta=(requested.year-year)*12+requested.month-month
        if delta==0:break
        if abs(delta)>2:raise ValueError('NATIVE_CALENDAR_MONTH_OUTSIDE_BOUNDED_NAVIGATION')
        control=DirectedPopup(root,current,guard=lambda:None)
        _click(control,current,[216 if delta>0 else 32,22])
    else:raise ValueError('NATIVE_CALENDAR_MONTH_NOT_CONFIRMED')
    days=[r for r in rows if r['text']==str(requested.day) and r['confidence']>=.99 and min(p[1] for p in r['box'])>70]
    if len(days)!=1:raise ValueError('ONE_NATIVE_CALENDAR_DAY_REQUIRED')
    control=DirectedPopup(root,current,guard=lambda:None)
    try:_click(control,current,_center(days[0]))
    except ValueError as exc:
        if str(exc) not in ('WECOM_WINDOW_CHANGED','NATIVE_PROCESS_UNAVAILABLE'):raise
    for wait in range(10):
        if not native.user.IsWindowVisible(popup['handle']):break
        time.sleep(.1)
    else:
        # Some native calendars commit on activation rather than selection.
        # Double-click only the already OCR-verified target day in this popup.
        try:
            with control.native._physical_coordinates():
                x,y=_point(control,current,_center(days[0]));lp=(y<<16)|x
                control._message(0x203,1,lp);control._message(0x202,0,lp)
        except ValueError as exc:
            if str(exc) not in ('WECOM_WINDOW_CHANGED','NATIVE_PROCESS_UNAVAILABLE'):raise
        for wait in range(10):
            if not native.user.IsWindowVisible(popup['handle']):break
            time.sleep(.1)
    selection=None
    if native.user.IsWindowVisible(popup['handle']):
        current=capture(root,popup['handle'],popup=True);frames.append(current);rows=ocr.read(current['path'])
        if calendar_focus_day(current,rows,ocr)!=requested.day:raise ValueError('CALENDAR_SELECTED_DAY_NOT_CONFIRMED')
        number=Path(current['path']).with_suffix('.focus-number.png')
        selection=dict(day=requested.day,frame=current,number_path=str(number),number_sha256=sha256(number.read_bytes()).hexdigest())
        # This client keeps its date popup open after selecting a day. Dismiss
        # it only after reading the actual selection, without clicking another
        # conversation or sending an Enter to the chat editor.
        main=capture(root,recipe['window']['handle']);control=DirectedWindow(root,main,guard=lambda:None)
        _click(control,main,[1400,47])
        for wait in range(10):
            if not native.user.IsWindowVisible(popup['handle']):break
            time.sleep(.1)
        else:raise ValueError('NATIVE_CALENDAR_SELECTION_NOT_CONFIRMED')
    after=capture(root,recipe['window']['handle'])
    record=dict(requested_date=requested.isoformat(),ui_timezone=recipe['ui_timezone'],calendar_frames=frames,
        actual_month_ocr=months[0],actual_day_ocr=days[0],filtered_frame=after,
        input_method='DIRECTED_WECOM_WINDOW_MESSAGES',send_performed=False,verified_selection=selection)
    path=root/'data/private/production/group-bindings'/(uuid4().hex+'-calendar.json');_json(path,record)
    return dict(path=str(path),sha256=sha256(path.read_bytes()).hexdigest())


def stable_header_pin(recipe,ocr):
    """Keep the complete pinned title; member counts below it are not identity.

    Derive only from the original bound reference, never repin a live window.
    The original account, old title hash and exact authorized title must agree.
    """
    from PIL import Image
    from .mcp_test_delivery import pixel_hash
    from .wecom_background import identity_matches
    reference=recipe['identity_reference'];path=Path(reference['path'])
    if sha256(path.read_bytes()).hexdigest()!=reference['sha256']:
        raise ValueError('ORIGINAL_GROUP_HEADER_REFERENCE_CHANGED')
    box=[392,25,1250,65]
    with Image.open(path) as image:
        if (pixel_hash(image,recipe['header_box'])!=recipe['header_hash']
                or not identity_matches(image,recipe,'account')):
            raise ValueError('ORIGINAL_GROUP_HEADER_AND_ACCOUNT_REQUIRED')
        expected=canonical(recipe.get('header_name') or recipe['target_name'])
        verified=False;observations=[]
        for scale in (3,2,4):
            crop=path.with_suffix('.stable-title-'+str(scale)+'x.png')
            image.crop(box).resize((858*scale,40*scale)).save(crop)
            rows=ocr.read(crop);observations.append(dict(path=str(crop),rows=rows))
            if sum(r['confidence']>=.99 and canonical(r['text'])==expected for r in rows)==1:
                verified=True;break
        if not verified:
            # The detector's padding can extend a few pixels outside glyphs.
            # Reuse the same actual title-row range as original group binding.
            rows=[r for r in ocr.read(path) if 380<min(p[0] for p in r['box'])<box[2]
                and 20<min(p[1] for p in r['box'])<65]
            observations.append(dict(path=str(path),rows=rows))
            verified=sum(r['confidence']>=.99 and canonical(r['text'])==expected for r in rows)==1
        _json(path.with_suffix('.stable-title-proof.json'),dict(reference=reference,box=box,
            expected_title=expected,observations=observations,verified=verified))
        if not verified:raise ValueError('COMPLETE_ORIGINAL_AUTHORIZED_GROUP_TITLE_REQUIRED')
        return dict(header_box=box,header_hash=pixel_hash(image,box))


def repair_stable_headers(root,bound,ocr):
    repairs=[]
    for group in bound['groups']:
        source=group['source_recipe']
        # The existing two-member test binding retains its original wider,
        # stricter pin so frozen test source receipts remain valid.
        if source.get('test_only') is True:continue
        if source['header_box']==[392,25,1250,65]:continue
        pin=stable_header_pin(source,ocr)
        repairs.append(dict(group_key=group['group_key'],previous_box=source['header_box'],
            previous_hash=source['header_hash'],reference=source['identity_reference'],**pin))
        source.update(pin);group['window_recipe'].update(pin)
    if repairs:
        _json(Path(root)/'data/private/production'/('stable-header-repair-'+uuid4().hex+'.json'),
            dict(at=now(),repairs=repairs,live_repin_performed=False))
    return repairs


def bind_groups(root,authorization):
    from PIL import Image
    from .wecom_background import capture,LocalOCR,DirectedWindow,identity_matches,restore_bound_background
    from .mcp_test_delivery import pixel_hash
    from .wecom_tools import classify_names
    root=Path(root);template_path=root/authorization['template_recipe']
    if sha256(template_path.read_bytes()).hexdigest()!=authorization['template_sha256']:
        raise ValueError('AUTHORIZED_NATIVE_ACCOUNT_TEMPLATE_CHANGED')
    template=json.loads(template_path.read_text(encoding='utf-8-sig'));ocr=LocalOCR()
    delivery=json.loads((root/'data/private/production/delivery.local.json').read_text(encoding='utf8'))['desktop']['groups'][0]['window_recipe']
    expected={canonical(name):name for name in authorization['group_names']}
    if len(expected) not in (3,4) or len(expected)==4 and canonical('测试') not in expected:
        raise ValueError('THREE_EXPLICIT_DISTINCT_GROUPS_REQUIRED')
    groups={};requested=datetime.now(ZoneInfo(template['ui_timezone'])).date()
    with resource_lock(root/'data/windows-interactive-desktop.lock'):
        restore_bound_background(root,template)
        initial=capture(root,template['window']['handle'])
        with Image.open(initial['path']) as image:
            if not identity_matches(image,template,'account'):raise ValueError('AUTHORIZED_ACCOUNT_CHANGED')
        rows=ocr.read(initial['path'])
        candidates=[r for r in rows if 145<min(p[0] for p in r['box'])<175 and
            85<min(p[1] for p in r['box'])<400 and
            (re.match(r'^(?:27S|28E)',canonical(r['text'])) or
             canonical(r['text'])==canonical('测试') and canonical('测试') in expected)]
        candidates.sort(key=lambda r:min(p[1] for p in r['box']))
        if len(candidates)!=len(expected):raise ValueError('THREE_ACTUAL_GROUP_SIDEBAR_ROWS_REQUIRED')
        for row in candidates:
            prefix=re.split(r'[.·…]',canonical(row['text']).replace('外部',''))[0]
            intended=[name for key,name in expected.items() if key.startswith(prefix)]
            if len(intended)!=1:raise ValueError('SIDEBAR_TITLE_MUST_MATCH_ONE_COMPLETE_AUTHORIZED_GROUP')
            before=capture(root,template['window']['handle'])
            control=DirectedWindow(root,before,guard=lambda:None)
            with control.native._physical_coordinates():point=_point(control,before,_center(row))
            intent=dict(before=before,sidebar_row=row,client_point=point)
            _json(root/'data/private/production/group-bindings'/(uuid4().hex+'-navigation.json'),intent)
            _click(control,before,_center(row))
            for check in range(4):
                current=capture(root,template['window']['handle']);header_path=Path(current['path']).with_suffix('.group-header.png')
                with Image.open(current['path']) as image:
                    if not identity_matches(image,template,'account'):raise ValueError('AUTHORIZED_ACCOUNT_CHANGED')
                    image.crop((392,25,1250,65)).resize((2574,120)).save(header_path)
                zoom=ocr.read(header_path)
                original=[r for r in ocr.read(current['path']) if 380<min(p[0] for p in r['box']) and 20<min(p[1] for p in r['box'])<65]
                names={canonical(r['text']) for r in [*zoom,*original] if canonical(r['text']) in expected and r['confidence']>=.99}
                _json(header_path.with_suffix('.json'),dict(frame=current,zoom_rows=zoom,original_rows=original,
                    exact_authorized_matches=sorted(names),navigation=intent))
                if len(names)==1 and expected[next(iter(names))]==intended[0]:break
                if check<3:time.sleep(.3)
            if len(names)!=1:raise ValueError('FULL_AUTHORIZED_NATIVE_GROUP_HEADER_REQUIRED')
            name=expected[next(iter(names))]
            if name!=intended[0]:raise ValueError('SIDEBAR_AND_FULL_GROUP_HEADER_MISMATCH')
            if name in groups:raise ValueError('NATIVE_GROUP_BINDING_NOT_UNIQUE')
            source=deepcopy(template);source.update(header_name=name,target_name=name,
                header_box=[392,25,1250,65],
                group_key=classify_names(name,'__binding__')['group_key'],test_only=canonical(name)==canonical('测试'),
                receive_all_external_students=True,student_names=[],
                excluded_sender_names=authorization.get('excluded_sender_names',[]),
                sidebar_aliases=[''.join(row['text'].split())],receive_after=authorization['authorized_at'],
                selected_requests=[e for e in authorization.get('selected_requests',[]) if e['group_name']==name])
            source['calendar']=_date_filter(root,source,ocr,requested)
            current=capture(root,template['window']['handle'])
            with Image.open(current['path']) as image:
                source['header_hash']=pixel_hash(image,source['header_box'])
                source['account_hash']=pixel_hash(image,source['account_box'])
            source['identity_reference']=dict(path=current['path'],sha256=current['sha256'])
            target=deepcopy(delivery)
            for key in ('header_box','header_hash','account_hash','identity_reference','sidebar_aliases','account_binding_key'):
                target[key]=source[key]
            target.update(target_name=name,target_key=source['group_key'])
            groups[name]=dict(header_name=name,group_key=source['group_key'],source_recipe=source,
                window_recipe=target,student_keys=[],students_from_verified_source=True,
                active_after=authorization['authorized_at'])
    return [groups[name] for name in authorization['group_names']]


def restart_workbench(root,client):
    """Replace only the verified idle project server; no client/model is killed."""
    state=client.state()
    if (state.get('application')!='wecom-english-helpdesk' or state.get('active_job')
            or state.get('desktop_controls',{}).get('light_mode',{}).get('mode')!='LIGHT'
            or state.get('automatic_answer',{}).get('busy') or state.get('automatic_delivery',{}).get('paused') is not True):
        raise ValueError('IDLE_LIGHT_WORKBENCH_REQUIRED_FOR_GROUP_ACTIVATION')
    if state.get('collector',{}).get('control',{}).get('worker_alive'):
        # Older launchers started this native ACK_ONLY collector even in LIGHT.
        # It only reads/navigates and commits recoverable SQLite transactions;
        # delivery/model workers above remain paused. No external send is killed.
        import tomllib
        cfg=tomllib.loads((root/'data/private/production/collector.local.toml').read_text(encoding='utf8'))
        if (cfg['collector']['processing_mode']!='ACK_ONLY'
                or cfg['source']['factory']!='helpdesk.native_group_scope:create_group_source'):
            raise ValueError('ONLY_READ_ONLY_NATIVE_COLLECTOR_MAY_RESTART_IN_LIGHT')
    command="Get-NetTCPConnection -LocalPort 8768 -State Listen | Select-Object -First 1 -ExpandProperty OwningProcess | ForEach-Object { Get-CimInstance Win32_Process -Filter ('ProcessId=' + $_) } | Select-Object ProcessId,ExecutablePath,CommandLine | ConvertTo-Json -Compress"
    found=subprocess.run(['powershell.exe','-NoProfile','-Command',command],capture_output=True,timeout=15,
        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),check=True)
    process=json.loads(found.stdout.decode('utf-8-sig'))
    from .runtime_paths import script_python
    if (Path(process['ExecutablePath']).resolve()!=Path(script_python()).resolve()
            or not re.search(r' -m helpdesk\.demo_server --port 8768 --db data/native-demo\.db(?: |$)',process['CommandLine'])):
        raise ValueError('ORIGINAL_WORKBENCH_PROCESS_IDENTITY_REQUIRED')
    private=root/'data/private/production';_json(private/'group-restart-process.local.json',process)
    subprocess.run(['powershell.exe','-NoProfile','-Command',f"Stop-Process -Id {int(process['ProcessId'])} -ErrorAction Stop"],
        capture_output=True,timeout=10,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),check=True)
    # Detached Windows descendants may retain a PIPE handle after PowerShell
    # exits. A private log lets wait() finish without waiting for their lifetime.
    with (private/'group-startup.log').open('ab') as log:
        subprocess.run(['powershell.exe','-NoProfile','-ExecutionPolicy','Bypass','-WindowStyle','Hidden','-File',str(root/'Start-AnswerAgent.ps1'),'-Silent','-KeepPaused'],
            cwd=root,stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,
            timeout=60,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),check=True)


def restore_minimized_bound_client(root,bound):
    """Explicit startup/recovery only; restore the approved client behind apps."""
    from .wecom_native import NativeWeComTransport
    root=Path(root);native=NativeWeComTransport({},root,guard=lambda:None);actual=native.main_window()
    if not native.user.IsIconic(actual['handle']):return None
    from .native_group_scope import scope
    authorized,_=scope(root)
    if authorized!=bound or not all(all(g['source_recipe']['window'].get(k)==actual[k]
            for k in ('handle','process_id','process','title')) for g in bound['groups']):
        raise ValueError('WECOM_WINDOW_CHANGED')
    if native.focus_window()['process']=='WXWork':raise ValueError('WECOM_IN_USE_BY_OPERATOR')
    class Placement(ctypes.Structure):
        _fields_=[('length',w.UINT),('flags',w.UINT),('show',w.UINT),('min',w.POINT),('max',w.POINT),('normal',w.RECT)]
    placement=Placement();placement.length=ctypes.sizeof(placement)
    native.user.GetWindowPlacement.argtypes=[w.HWND,ctypes.POINTER(Placement)]
    with native._physical_coordinates():
        if not native.user.GetWindowPlacement(actual['handle'],ctypes.byref(placement)):raise ValueError('BACKGROUND_LAYOUT_REQUIRES_REBIND')
    rect=placement.normal;bounds=bound['groups'][0]['source_recipe']['display_bounds']
    if not (bounds[0]<=rect.left<rect.right<=bounds[2] and bounds[1]<=rect.top<rect.bottom<=bounds[3]):
        raise ValueError('BACKGROUND_LAYOUT_REQUIRES_REBIND')
    with resource_lock(root/'data/windows-interactive-desktop.lock'):
        native.user.ShowWindowAsync.argtypes=[w.HWND,ctypes.c_int]
        native.user.ShowWindowAsync(actual['handle'],4)  # SW_SHOWNOACTIVATE
        native.user.SetWindowPos.argtypes=[w.HWND,w.HWND,ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_int,w.UINT]
        for _ in range(40):
            if not native.user.IsIconic(actual['handle']):break
            time.sleep(.05)
        else:raise ValueError('WECOM_WINDOW_MINIMIZED')
        if native.focus_window()['process']=='WXWork':raise ValueError('WECOM_BECAME_FOREGROUND')
        if not native.user.SetWindowPos(actual['handle'],1,0,0,0,0,0x1|0x2|0x10|0x200):
            raise ValueError('BACKGROUND_LAYOUT_REQUIRES_REBIND')  # HWND_BOTTOM, keep bounds/focus
        after=native.main_window()
        if any(actual[k]!=after[k] for k in ('handle','process_id','process','title')):raise ValueError('WECOM_WINDOW_CHANGED')
    path=root/'data/private/production/group-bindings'/(uuid4().hex+'-background-restore.json')
    _json(path,dict(at=now(),before=actual,after=after,normal_bounds=[rect.left,rect.top,rect.right,rect.bottom],
        foreground_activation_requested=False,global_input_performed=False,send_performed=False))
    return dict(path=str(path),sha256=sha256(path.read_bytes()).hexdigest())


def refresh_client_binding(root,bound):
    """Reacquire a restarted client from the same account and full group pins.

    No saved message, identity hash, activation time or source cursor changes.
    Layout setup is separate: ordinary recovery never moves/shows the client.
    """
    from .wecom_native import NativeWeComTransport
    from .wecom_background import capture,identity_matches,select_bound_conversation,LocalOCR,bound_background_frame
    from .wecom_native_history import selected_calendar
    from .native_group_scope import scope
    from PIL import Image
    root=Path(root);native=NativeWeComTransport({},root,guard=lambda:None)
    actual=native.main_window();groups=bound['groups']
    if all(all(g[key]['window'].get(k)==actual[k] for k in ('handle','process_id'))
            for g in groups for key in ('source_recipe','window_recipe')):return None
    authorized,_=scope(root)
    if authorized!=bound:raise ValueError('NATIVE_GROUP_AUTHORIZATION_CHANGED')
    dates=[selected_calendar(root,g['source_recipe']) for g in groups]
    if len(set(dates))!=1:raise ValueError('ACTUAL_SELECTED_CALENDAR_DATE_REQUIRED')
    # Reusing old coordinates is allowed only for the exact established layout
    # on its approved display. A different layout needs observed recalibration.
    with resource_lock(root/'data/windows-interactive-desktop.lock'):
        if native.focus_window()['process']=='WXWork':raise ValueError('WECOM_IN_USE_BY_OPERATOR')
        initial=capture(root,actual['handle'])
        with Image.open(initial['path']) as image:
            if not all(identity_matches(image,g['source_recipe'],'account') for g in groups):
                raise ValueError('AUTHORIZED_NATIVE_ACCOUNT_CHANGED')
            matching=[g for g in groups if identity_matches(image,g['source_recipe'],'header')]
        # Only a NEW client generation may be placed once on its already
        # approved display. Normal collection/typing never shows or repositions
        # a window. No activation, z-order change, or operator draft mutation.
        approved=groups[0]['source_recipe']['window'];bounds=groups[0]['source_recipe']['display_bounds']
        if any(actual[k]!=approved[k] for k in ('left','top','height')):
            if not (bounds[0]<=approved['left']<approved['left']+approved['width']<=bounds[2]
                    and bounds[1]<=approved['top']<approved['top']+approved['height']<=bounds[3]):
                raise ValueError('BACKGROUND_LAYOUT_REQUIRES_REBIND')
            native.user.SetWindowPos.argtypes=[w.HWND,w.HWND,ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_int,w.UINT]
            with native._physical_coordinates():
                if not native.user.SetWindowPos(actual['handle'],None,approved['left'],approved['top'],
                        approved['width'],approved['height'],0x4|0x10|0x200):
                    raise ValueError('BACKGROUND_LAYOUT_REQUIRES_REBIND')
            if native.focus_window()['process']=='WXWork':raise ValueError('WECOM_BECAME_FOREGROUND')
        current=deepcopy((matching[0] if len(matching)==1 else groups[0])['source_recipe'])
        current['window'].update(handle=actual['handle'],process_id=actual['process_id'])
        prepared=select_bound_conversation(root,current,LocalOCR());actual=prepared['window']
        for group in groups:
            for key in ('source_recipe','window_recipe'):
                recipe=group[key];old=recipe['window'];bounds=recipe['display_bounds']
                if (any(actual[k]!=old[k] for k in ('process','title','left','top','width','height'))
                        or not bounds[0]<=actual['left']<actual['left']+actual['width']<=bounds[2]
                        or not bounds[1]<=actual['top']<actual['top']+actual['height']<=bounds[3]):
                    raise ValueError('BACKGROUND_LAYOUT_REQUIRES_REBIND')
        refreshed=deepcopy(bound);ocr=LocalOCR();frames=[]
        for group in refreshed['groups']:
            for key in ('source_recipe','window_recipe'):group[key]['window']=dict(actual)
            frame=select_bound_conversation(root,group['source_recipe'],ocr)
            frames.append(dict(group_key=group['group_key'],frame=frame))
        # The year must be observed again in this client generation. A native
        # calendar is a client-wide year/month witness, not a message clock.
        first=refreshed['groups'][0]['source_recipe']
        select_bound_conversation(root,first,ocr)
        calendar=_date_filter(root,first,ocr,dates[0])
        for group in refreshed['groups']:group['source_recipe']['calendar']=calendar
        if native.main_window()!=actual:raise ValueError('WECOM_WINDOW_CHANGED')
    directory=root/'data/private/production/group-bindings';identity=uuid4().hex
    old_path=directory/(identity+'-before-client-rebind.json');_json(old_path,bound)
    proof_path=directory/(identity+'-client-rebind.json')
    proof=dict(at=now(),previous_binding=dict(path=str(old_path),sha256=sha256(old_path.read_bytes()).hexdigest()),
        initial=initial,verified_groups=frames,actual_window=actual,calendar=calendar,
        original_identity_pins_preserved=True,source_cursors_changed=False,send_performed=False)
    _json(proof_path,proof)
    refreshed['client_rebind_evidence']=dict(path=str(proof_path),sha256=sha256(proof_path.read_bytes()).hexdigest())
    _json(root/'data/private/production/formal-groups.bound.json',refreshed)
    bound.clear();bound.update(refreshed)
    return bound['client_rebind_evidence']


def connect_groups(root,client):
    root=Path(root).resolve();private=root/'data/private/production';auth_path=private/'formal-groups.authorized.json'
    authorization=json.loads(auth_path.read_text(encoding='utf8'))
    if (authorization.get('format_version')!=1 or authorization.get('authorized_by')!='user'
            or authorization.get('receive_and_answer') is not True):raise ValueError('EXPLICIT_FORMAL_GROUP_AUTHORIZATION_REQUIRED')
    state=client.state()
    if state.get('desktop_controls',{}).get('light_mode',{}).get('mode')=='RUNNING':
        client.control('light_mode',True)
        for _ in range(120):
            state=client.state()
            if state.get('desktop_controls',{}).get('light_mode',{}).get('mode')=='LIGHT':break
            time.sleep(.25)
        else:raise ValueError('GROUP_SETUP_WAITS_FOR_ORIGINAL_WORKERS_TO_SETTLE')
    if state.get('desktop_controls',{}).get('light_mode',{}).get('mode')!='LIGHT':raise ValueError('GROUP_SETUP_REQUIRES_IDLE_LIGHT_MODE')
    if state.get('automatic_answer',{}).get('busy'):raise ValueError('GROUP_SETUP_WAITS_FOR_CURRENT_WEB_CAPTURE')
    bound_path=private/'formal-groups.bound.json';digest=sha256(auth_path.read_bytes()).hexdigest()
    if bound_path.is_file():
        bound=json.loads(bound_path.read_text(encoding='utf8'))
        if bound['authorization_sha256']!=digest:raise ValueError('EXISTING_FORMAL_SCOPE_MUST_NOT_BE_REPLACED')
        # Pair each saved reference frame with its own verified avatar hash.
        # The original account identity and its tight repaint guard still apply.
        from PIL import Image
        from .mcp_test_delivery import pixel_hash
        from .wecom_background import identity_matches
        template_path=root/authorization['template_recipe']
        if sha256(template_path.read_bytes()).hexdigest()!=authorization['template_sha256']:
            raise ValueError('AUTHORIZED_NATIVE_ACCOUNT_TEMPLATE_CHANGED')
        template=json.loads(template_path.read_text(encoding='utf-8-sig'));repairs=[]
        for group in bound['groups']:
            source=group['source_recipe'];reference=source['identity_reference'];path=Path(reference['path'])
            if sha256(path.read_bytes()).hexdigest()!=reference['sha256']:raise ValueError('NATIVE_BINDING_REFERENCE_CHANGED')
            with Image.open(path) as image:
                if not identity_matches(image,template,'account'):raise ValueError('AUTHORIZED_NATIVE_ACCOUNT_CHANGED')
                actual=pixel_hash(image,source['account_box'])
            if actual!=source['account_hash']:
                repairs.append(dict(group_key=group['group_key'],old_hash=source['account_hash'],actual_hash=actual,
                    reference=reference,original_account_verified=True))
                source['account_hash']=actual;group['window_recipe']['account_hash']=actual
        if repairs:
            _json(private/('identity-reference-repair-'+uuid4().hex+'.json'),dict(at=now(),repairs=repairs))
            _json(bound_path,bound)
        from .wecom_background import LocalOCR
        if repair_stable_headers(root,bound,LocalOCR()):_json(bound_path,bound)
        refresh_client_binding(root,bound)
    else:
        groups=bind_groups(root,authorization)
        bound=dict(format_version=1,authorization_path=str(auth_path),authorization_sha256=digest,groups=groups,bound_at=now())
        _json(bound_path,bound)
    backup=private/'group-activation-backup'
    for name in ('collector.local.toml','answer.local.json','delivery.local.json'):
        path=private/name
        if not (backup/name).exists():
            backup.mkdir(exist_ok=True);(backup/name).write_bytes(path.read_bytes())
    names=json.dumps(authorization['group_names'],ensure_ascii=False)
    collector=(private/'collector.local.toml').read_text(encoding='utf8')
    collector=collector.replace('name = "wecom-win32:test-group-native-history"','name = "wecom-win32:formal-answer-groups"')
    collector=collector.replace('factory = "helpdesk.wecom_native_history:create_native_history_source"','factory = "helpdesk.native_group_scope:create_group_source"')
    collector=re.sub(r'ack_room_names = \[[^\n]*\]','ack_room_names = '+names,collector)
    if 'lesson_check_policy =' not in collector:collector=collector.replace('[stage]\n','[stage]\nlesson_check_policy = "SOURCE_ANSWER_MODULE_V1"\n')
    # Publication stays on the original policy; source setup grants no transport capability.
    (private/'collector.local.toml').write_text(collector,encoding='utf8')
    answer=json.loads((private/'answer.local.json').read_text(encoding='utf8'));answer.pop('source_task_ids',None)
    answer['source_group_keys']=[g['group_key'] for g in bound['groups']]
    from .answer_teaching import build_answer_bundle
    from .teaching_bundle import verify_bundle
    import tomllib
    teaching_path=root/tomllib.loads(collector)['stage']['source_review_manifest']
    course=verify_bundle(teaching_path,for_generation=True)
    answer['teaching_manifests']={kind:str(build_answer_bundle(question_type=kind,request_kind='answer',
        repository=course['source_repository']['root'],output_root=private/'teaching',for_generation=True))
        for kind in ('阅读理解','完形填空','七选五')}
    _json(private/'answer.local.json',answer)
    delivery=json.loads((private/'delivery.local.json').read_text(encoding='utf8'))
    delivery['desktop']['groups']=[{k:g[k] for k in ('header_name','group_key','window_recipe','student_keys','students_from_verified_source','active_after')} for g in bound['groups']]
    delivery['desktop']['reviewer']='user:three-formal-groups'
    delivery['desktop']['verification_evidence']=str(bound_path)
    _json(private/'delivery.local.json',delivery)
    if authorization.get('use_current_deepseek_account') is True and not bound.get('deepseek_account_switch_completed'):
        # Release only a never-submitted page owner while all original workers
        # are stopped. Keep the full old request and marker as evidence.
        from .ego_browser import page_control_directory
        from .locking import resource_lock
        control=page_control_directory()/f"space-{answer['space_id']}-{answer.get('page','p1')}"
        with resource_lock(control.with_suffix('.lock')):
            for owner in control.parent.glob(control.name+'*.owner'):
                state_path=Path(owner.read_text(encoding='utf8'));raw=state_path.read_bytes();state=json.loads(raw)
                if state['phase'] not in ('PREPARING','CAPTURED'):
                    raise ValueError('OLD_ACCOUNT_SUBMITTED_REQUEST_REQUIRES_READ_ONLY_RECOVERY')
                archived=owner.with_name(owner.name+'.preserved-'+uuid4().hex)
                _json(private/('account-switch-'+uuid4().hex+'.json'),dict(state_path=str(state_path),
                    state_sha256=sha256(raw).hexdigest(),phase=state['phase'],owner=str(owner),archived_owner=str(archived),
                    authorization_sha256=digest,old_request_resubmitted=False,at=now()))
                owner.replace(archived)
        bound['deepseek_account_switch_completed']=True
        _json(bound_path,bound)
    restart_workbench(root,client)
    from tools.answer_agent_stage import execute
    started=execute('start-configured',root,client=client)
    return dict(state='FORMAL_GROUPS_CONNECTED',groups=authorization['group_names'],
        binding_evidence=str(bound_path),pipeline=started,delivered=False)
