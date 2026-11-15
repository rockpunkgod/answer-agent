"""Small observation files for the existing local dispatcher, never job state."""
from datetime import datetime,timezone
import ctypes
import json
import os
from pathlib import Path
from uuid import uuid4


def write(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_name(path.name+'.'+uuid4().hex+'.tmp')
    temporary.write_text(json.dumps(value,ensure_ascii=False),encoding='utf8');os.replace(temporary,path)


def begin(root,model,request):
    path=Path(root)/'data/private/production/model-activity'/(uuid4().hex+'.json')
    value=dict(model=model,request=request,pid=os.getpid(),phase='MODEL',state='RUNNING',
        started_at=datetime.now(timezone.utc).isoformat())
    write(path,value);return path,value


def update(activity,**fields):
    path,value=activity;value.update(fields,updated_at=datetime.now(timezone.utc).isoformat());write(path,value)


def process_alive(pid):
    if os.name!='nt':return None
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.OpenProcess.argtypes=[ctypes.c_ulong,ctypes.c_int,ctypes.c_ulong];kernel.OpenProcess.restype=ctypes.c_void_p
    kernel.GetExitCodeProcess.argtypes=[ctypes.c_void_p,ctypes.POINTER(ctypes.c_ulong)]
    kernel.CloseHandle.argtypes=[ctypes.c_void_p]
    handle=kernel.OpenProcess(0x1000,False,int(pid))
    if not handle:return False if ctypes.get_last_error()==87 else None
    try:
        code=ctypes.c_ulong()
        return code.value==259 if kernel.GetExitCodeProcess(handle,ctypes.byref(code)) else None
    finally:kernel.CloseHandle(handle)


def snapshot(root):
    directory=Path(root)/'data/private/production/model-activity'
    items=[]
    for p in sorted(directory.glob('*.json'),key=lambda p:p.stat().st_mtime,reverse=True)[:12]:
        try:
            value=json.loads(p.read_text(encoding='utf8'))
            if value.get('state')=='RUNNING' and process_alive(value.get('pid',0)) is False:
                value=dict(value,state='INTERRUPTED',phase='RESULT_UNRECORDED')
            items.append({k:value.get(k) for k in ('model','request','phase','state','started_at','updated_at','reason','metrics','context_mode','context_chars','diagnostic')})
        except (OSError,ValueError,TypeError):continue
    active=next((r for r in items if r['state']=='RUNNING'),None)
    if active:return dict(active=active,latest=items[0],history=items[:8])
    if items:return dict(active=None,latest=items[0],history=items[:8])
    directory=Path(root)/'data/private/production/local-dispatch'
    for p in sorted(directory.glob('*.local.json'),key=lambda p:p.stat().st_mtime,reverse=True)[:3]:
        try:
            value=json.loads(p.read_text(encoding='utf8'))
            latest=dict(model=value.get('model'),request=value.get('request'),state='FAILED' if value.get('result',{}).get('state')=='ACTION_NOT_COMPLETED' else 'FINISHED',phase='TOOL',
                updated_at=value.get('captured_at'),metrics=value.get('metrics'))
            return dict(active=None,latest=latest,history=[latest])
        except (OSError,ValueError):continue
    return dict(active=None,latest=None,history=[])
