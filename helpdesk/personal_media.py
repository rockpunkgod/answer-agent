"""Export a verified source picture through the existing bounded Save As helper.

Raw messages stay immutable. A client export is labelled as such; neither a
zoom button nor a saved preview is proof of the sender's original camera file.
"""
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import ctypes
import os
from uuid import uuid4

from .collector_storage import CollectorStore
from .mcp_test_delivery import pixel_hash
from .personal_wechat_replica import verify_local_image,media_source_digest as source_digest
from .storage import encode,now


def desktop_input_tick():
    if os.name!='nt':return None
    from ctypes import wintypes as w
    class LastInput(ctypes.Structure):_fields_=[('size',w.UINT),('tick',w.DWORD)]
    value=LastInput();value.size=ctypes.sizeof(value)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(value)):return None
    return value.tick


def desktop_idle_seconds():
    tick=desktop_input_tick()
    if tick is None:return 0
    return ((ctypes.windll.kernel32.GetTickCount()-tick)&0xffffffff)/1000


def require_unchanged_input(tick):
    # Navigation itself updates Windows' input timer. Compare against the
    # post-navigation timer instead of treating our own input as user activity.
    if tick is None or desktop_input_tick()!=tick:
        raise ValueError('PERSONAL_IMAGE_FOCUS_REQUIRED')


def _read_original_archive(root,source,source_path,collector,row):
    """Local-only original read after ACK, without rewriting admitted raw facts."""
    private=Path(source['private_root']).resolve(strict=True)
    if (not private.is_relative_to(Path(root)/'data/private') or not source_path.is_relative_to(private)
            or Path(collector.path).parent!=private):raise ValueError('SHARED_COLLECTOR_DATABASE_MUST_MATCH')
    python=private/'venv/Scripts/python.exe'
    if not python.is_file():raise ValueError('PERSONAL_IMAGE_SOURCE_READER_NOT_CONFIGURED')
    try:
        result=subprocess.run([str(python),'-X','utf8','-B',str(Path(root)/'tools/personal_wechat_replica_cli.py'),
            'media','--config',str(source_path),'--message-id',row['message_id'],'--image-tier','original',
            '--preserve-raw-source'],capture_output=True,timeout=30,shell=False,
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    except (OSError,subprocess.TimeoutExpired):raise ValueError('PERSONAL_IMAGE_SOURCE_READER_UNAVAILABLE') from None
    if result.returncode:raise ValueError('PERSONAL_IMAGE_SOURCE_READER_NOT_VERIFIED')
    return client_attachment(collector,collector.get_message(row['message_id']))


def acquire_source_image(root,collector_config,message_id,require_running):
    """One bounded local GUI acquisition, after ACK; no agent orchestration."""
    from .personal_wechat_navigation import open_personal_chat
    source_path=Path(collector_config['source']['replica_config']).resolve(strict=True)
    if not source_path.is_relative_to(Path(root)/'data/private'):
        raise ValueError('PERSONAL_MEDIA_SOURCE_CONFIG_NOT_APPROVED')
    source=json.loads(source_path.read_text(encoding='utf-8-sig'))
    collector=CollectorStore.__new__(CollectorStore);collector.path=str(Path(source['collector_database']).resolve(strict=True))
    row=collector.get_message(message_id)
    if not row or row['message_type']!='image':return None
    check_source(source,row,row['room_name'])
    cached=client_attachment(collector,row)
    if cached:return cached
    if row['local_media_path'] and row['media_hash']:return None
    require_running()
    cached=_read_original_archive(root,source,source_path,collector,row)
    if cached:return cached
    nav_path=Path(root)/'data/private/personal-wechat-navigation.local.json'
    if not nav_path.is_file():raise ValueError('PERSONAL_IMAGE_NAVIGATION_NOT_CONFIGURED')
    nav_bytes=nav_path.read_bytes();config=json.loads(nav_bytes.decode('utf-8-sig'));group=config.get('groups',{}).get(row['room_name'])
    if not group:raise ValueError('PERSONAL_IMAGE_GROUP_NOT_CALIBRATED')
    if desktop_idle_seconds()<15:raise ValueError('PERSONAL_IMAGE_FOCUS_REQUIRED')
    with collector.connect() as db:
        db.execute('INSERT OR IGNORE INTO message_media(message_id,media_id,media_type) VALUES(?,?,?)',
            (message_id,row['media_id'] or message_id,'image'))
        attempts=db.execute('SELECT MAX(attempts) FROM message_media WHERE message_id=?',(message_id,)).fetchone()[0] or 0
        if attempts>=2:raise ValueError('PERSONAL_IMAGE_FETCH_ATTEMPTS_EXHAUSTED')
        db.execute('UPDATE message_media SET attempts=attempts+1 WHERE message_id=?',(message_id,))
    key=message_id.split(':')[1];navigation_tick=None
    require_running()
    if key not in group.get('images',{}):
        # Ambiguous batches remain for review. Do not choose the newest among
        # several different students' pictures or invent a source from pixels.
        with collector.connect() as db:
            images=db.execute('''SELECT message_id FROM messages WHERE room_id=? AND message_type='image'
                AND julianday(sent_at_utc)>=julianday(?)-15.0/1440 ORDER BY julianday(sent_at_utc) DESC LIMIT 2''',
                (row['room_id'],row['sent_at_utc'])).fetchall()
        if len(images)!=1 or images[0][0]!=message_id:raise ValueError('PERSONAL_IMAGE_LOCATION_REQUIRES_REVIEW')
        result=open_personal_chat(root,source_path,nav_path,row['room_name'],inspect_chat=True)
        if not result.get('chat_verified'):raise ValueError('PERSONAL_IMAGE_CHAT_NOT_VERIFIED')
        navigation_tick=desktop_input_tick()
        require_unchanged_input(navigation_tick)
        panel=result['chat_panel'];window=result['window'];box=panel['window_box']
        record=dict(capture_scope='VERIFIED_PERSONAL_MESSAGE_PANEL',chat_verified=True,window=window,
            path=panel['path'],sha256=panel['sha256'],screen_box=[window['left']+box[0],window['top']+box[1],
                window['left']+box[2],window['top']+box[3]])
        path=Path(panel['path']).parent/('image-location-'+uuid4().hex+'.json');path.write_text(encode(record),encoding='utf-8')
        from .luna_navigation import suggest
        suggestion=suggest(path,'Locate only the student image bubble sent by '+row['sender_display_name']+
            ' at '+row['sent_at_local']+' in this verified group. The database confirms one recent image only. '
            'Choose its picture center only if clearly identifiable; otherwise STOP. Never choose the composer or any send control.',
            ('OPEN_ORIGINAL_IMAGE','STOP'),display_index=0)
        require_running()
        require_unchanged_input(navigation_tick)
        if nav_path.read_bytes()!=nav_bytes:raise ValueError('PERSONAL_NAVIGATION_CONFIG_CHANGED')
        if suggestion['action']=='STOP':raise ValueError('PERSONAL_IMAGE_LOCATION_REQUIRES_REVIEW')
        x,y=suggestion['loc'][0]-window['left'],suggestion['loc'][1]-window['top']
        bounds=config['history']['view_box']
        if not bounds[0]+40<=x<bounds[2]-40 or not bounds[1]+40<=y<bounds[3]-40:
            raise ValueError('PERSONAL_IMAGE_LOCATION_OUTSIDE_HISTORY')
        from PIL import Image
        with Image.open(panel['path']) as image:
            marker=[x-32,y-32,x+32,y+32]
            local=[marker[0]-box[0],marker[1]-box[1],marker[2]-box[0],marker[3]-box[1]]
            digest=pixel_hash(image,local)
        group.setdefault('images',{})[key]=dict(box=marker,point=[x,y],marker_box=marker,marker_hash=digest,
            collector_message_id=message_id,location_evidence=str(path),location_usage=suggestion.get('call_usage'))
        nav_path.write_text(json.dumps(config,ensure_ascii=False,indent=2),encoding='utf-8')
    require_running()
    if navigation_tick is not None:require_unchanged_input(navigation_tick)
    elif desktop_idle_seconds()<15:raise ValueError('PERSONAL_IMAGE_FOCUS_REQUIRED')
    try:
        result=open_personal_chat(root,source_path,nav_path,row['room_name'],image_key=key,save_image=True)
    except ValueError as error:
        if str(error)=='PERSONAL_IMAGE_LOCATION_CHANGED':
            current=json.loads(nav_path.read_text(encoding='utf-8-sig'))
            if current==config:
                # Discard a volatile location, never original media or messages.
                current['groups'][row['room_name']].get('images',{}).pop(key,None)
                nav_path.write_text(json.dumps(current,ensure_ascii=False,indent=2),encoding='utf-8')
        raise
    return result.get('saved_image')


def check_source(source,row,group_name):
    from .personal_wechat_source import digest
    payload=json.loads(row['raw_payload']);locator=payload.get('locator')
    if (source.get('groups_reviewed') is not True or row['source_type']!='personal_wechat_local'
            or row['message_type']!='image' or row['room_name']!=group_name
            or payload.get('account_id')!=source['account_id'] or source['rooms'].get(payload.get('room_username'))!=group_name
            or payload.get('identity_verified') is not True or row['source_confidence']!='high'
            or row['time_confidence']!='high' or row['parse_status']!='parsed'
            or not isinstance(locator,list) or len(locator)!=7 or locator[:2]!=[source['account_id'],payload.get('room_username')]
            or row['message_id']!='personal-wechat-local:'+digest(locator)
            or row['sender_id']!='personal-wechat-sender:'+digest([source['account_id'],payload.get('sender_username')])):
        raise ValueError('PERSONAL_IMAGE_SOURCE_SCOPE_CHANGED')


def client_attachment(collector,row):
    """Only a complete source-bound export receipt can enrich an ACK receipt."""
    with collector.connect() as db:
        items=db.execute("SELECT * FROM message_media WHERE message_id=? AND status IN ('CLIENT_EXPORTED_IMAGE','READY','CACHED_ORIGINAL')",(row['message_id'],)).fetchall()
    if not items:return None
    root=(Path(collector.path).resolve().parent/'attachments').resolve(strict=True)
    if len(items)!=1:raise ValueError('PERSONAL_MEDIA_EXPORT_AMBIGUOUS')
    media=items[0];file=Path(media['local_path']).resolve(strict=True)
    if not file.is_relative_to(root):raise ValueError('PERSONAL_MEDIA_EXPORT_OUTSIDE_APPROVED_ROOT')
    receipt=file.with_suffix('.source.json')
    if media['status']!='CLIENT_EXPORTED_IMAGE' and not receipt.exists():return None
    if receipt.is_symlink():raise ValueError('PERSONAL_MEDIA_EXPORT_RECEIPT_REDIRECTED')
    proof=json.loads(receipt.read_text(encoding='utf-8'))
    original=media['status']!='CLIENT_EXPORTED_IMAGE'
    if (proof.get('message_id')!=row['message_id'] or proof.get('source_sha256')!=source_digest(row)
            or proof.get('acquisition')!=('LOCAL_ORIGINAL_ARCHIVE' if original else 'CLIENT_SAVE_AS')
            or proof.get('original_archive_verified') is not original
            or proof.get('sha256')!=media['hash'] or sha256(file.read_bytes()).hexdigest()!=media['hash']
            or file.stat().st_size!=media['size'] or not verify_local_image(file)):
        raise ValueError('PERSONAL_MEDIA_EXPORT_EVIDENCE_CHANGED')
    return dict(path=str(file),sha256=media['hash'],provenance='collector verified original archive' if original else 'verified client image export; original tier unverified',
                media_quality='REQUIRES_CLARITY_CHECK',original_archive_verified=original)


def save_viewer_image(native,source,group_name,spec,controls,main,viewer,image,evidence,root):
    from .personal_wechat_navigation import _control
    key=spec.get('collector_message_id') or 'personal-wechat-local:'+evidence['image_key']
    if not re.fullmatch('personal-wechat-local:[0-9a-f]{64}',key):raise ValueError('PERSONAL_IMAGE_SOURCE_REQUIRED')
    private=Path(source['private_root']).resolve(strict=True)
    if not private.is_relative_to(root/'data/private'):raise ValueError('PERSONAL_MEDIA_ROOT_NOT_APPROVED')
    collector=CollectorStore.__new__(CollectorStore);collector.path=str(Path(source['collector_database']).resolve(strict=True))
    if Path(collector.path).parent!=private:raise ValueError('PERSONAL_MEDIA_COLLECTOR_ROOT_MISMATCH')
    row=collector.get_message(key)
    if not row:raise ValueError('PERSONAL_IMAGE_SOURCE_REQUIRED')
    check_source(source,row,group_name)
    old=client_attachment(collector,row)
    if old:return dict(status='CLIENT_IMAGE_ALREADY_SAVED',message_id=key,**old)
    size=[viewer['width'],viewer['height']]
    if controls.get('reviewed') is not True or controls.get('window_size')!=size:
        raise ValueError('PERSONAL_IMAGE_VIEWER_CONTROLS_NOT_REVIEWED')
    marker,at=_control(controls.get('save',{}),size)
    if pixel_hash(image,marker)!=controls['save']['marker_hash']:
        raise ValueError('PERSONAL_IMAGE_SAVE_CONTROL_CHANGED')
    approved=private/'attachments';approved.mkdir(exist_ok=True)
    if approved.resolve(strict=True)!=approved:raise ValueError('PERSONAL_MEDIA_ROOT_REDIRECTED')
    target=approved/(key.split(':')[1]+'.client.jpg')
    if target.exists():raise ValueError('PERSONAL_IMAGE_PREVIOUS_SAVE_REQUIRES_REVIEW')
    before=source_digest(row)
    intent=target.with_suffix('.save-intent.json')
    intent.write_text(encode(dict(message_id=key,source_sha256=before,destination=str(target),
        started_at=now(),source_image=evidence['image_before'],viewer=evidence['image_viewer'],submission_is_local_save_only=True)),encoding='utf-8')
    native.last_native=viewer
    original_requested=False
    original=controls.get('original')
    if original:
        if original.get('label') not in ('查看原图','下载原图'):raise ValueError('PERSONAL_ORIGINAL_DOWNLOAD_CONTROL_NOT_REVIEWED')
        original_marker,original_at=_control(original,size)
        if pixel_hash(image,original_marker)!=original['marker_hash']:raise ValueError('PERSONAL_ORIGINAL_DOWNLOAD_CONTROL_CHANGED')
        original_point=[viewer['left']+original_at[0],viewer['top']+original_at[1]];native.points=[original_point]
        native.call('Click',{'loc':original_point});original_requested=True
        from PIL import ImageGrab
        if native.foreground()!=viewer:raise ValueError('PERSONAL_NAVIGATION_FOREGROUND_CHANGED')
        fresh=ImageGrab.grab(bbox=(viewer['left'],viewer['top'],viewer['left']+viewer['width'],viewer['top']+viewer['height']),all_screens=True)
        if native.foreground()!=viewer or pixel_hash(fresh,marker)!=controls['save']['marker_hash']:
            raise ValueError('PERSONAL_IMAGE_SAVE_CONTROL_CHANGED')
    point=[viewer['left']+at[0],viewer['top']+at[1]];native.points=[point]
    native.call('Click',{'loc':point})
    result=subprocess.run(['powershell.exe','-NoProfile','-File',str(root/'tools/wecom_save_image.ps1'),
        '-MainHandle',str(main['handle']),'-PreviewHandle',str(viewer['handle']),'-Destination',str(target),
        '-ClientName','Weixin'],capture_output=True,timeout=20,shell=False,
        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    if result.returncode or not target.is_file():raise ValueError('PERSONAL_IMAGE_SAVE_NOT_CONFIRMED')
    decoded=verify_local_image(target)
    if not decoded or target.stat().st_size>25_000_000:raise ValueError('PERSONAL_IMAGE_SAVE_NOT_DECODABLE')
    proof=dict(message_id=key,source_sha256=before,acquisition='CLIENT_SAVE_AS',original_archive_verified=False,
        path=str(target),sha256=sha256(target.read_bytes()).hexdigest(),size=target.stat().st_size,
        image=decoded,saved_at=now(),viewer=evidence['image_viewer'],source_image=evidence['image_before'],
        original_download_requested=original_requested)
    with collector.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        current=db.execute('SELECT * FROM messages WHERE message_id=?',(key,)).fetchone()
        if source_digest(current)!=before:raise ValueError('PERSONAL_IMAGE_SOURCE_CHANGED_DURING_SAVE')
        target.with_suffix('.source.json').write_text(encode(proof),encoding='utf-8')
        db.execute('INSERT OR IGNORE INTO message_media(message_id,media_id,media_type) VALUES(?,?,?)',
                   (key,row['media_id'] or key,'image'))
        db.execute("UPDATE message_media SET local_path=?,hash=?,size=?,downloaded_at=?,status='CLIENT_EXPORTED_IMAGE',last_error=NULL WHERE message_id=?",
                   (str(target),proof['sha256'],proof['size'],proof['saved_at'],key))
    return dict(status='CLIENT_IMAGE_SAVED',message_id=key,**client_attachment(collector,current))
