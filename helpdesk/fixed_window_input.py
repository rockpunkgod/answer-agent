"""Experimental fixed-window messages. No system mouse, keys or clipboard writes.

This first capability is deliberately limited to our anonymous probe's native
Edit control. A Qt/WeCom composer is not assumed to support the same protocol.
"""
import ctypes
from ctypes import wintypes as w
import json
from pathlib import Path
import time

from .locking import resource_lock
from .wecom_native import NativeWeComTransport


class NativeWindowMessages:
    def __init__(self,workspace):
        self.native=NativeWeComTransport({},workspace,guard=lambda:None)
        self.user=self.native.user
        self.user.GetClassNameW.argtypes=[w.HWND,w.LPWSTR,ctypes.c_int]
        self.user.SendMessageTimeoutW.argtypes=[w.HWND,w.UINT,w.WPARAM,w.LPARAM,w.UINT,w.UINT,ctypes.POINTER(ctypes.c_size_t)]
        self.user.SendMessageTimeoutW.restype=w.LPARAM
        self.user.SetWindowPos.argtypes=[w.HWND,w.HWND,ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_int,w.UINT]
        self.user.GetClipboardSequenceNumber.restype=w.DWORD

    def interaction(self):
        with self.native._physical_coordinates():
            p=w.POINT()
            if not self.user.GetCursorPos(ctypes.byref(p)):raise ValueError('INPUT_STATE_UNAVAILABLE')
            return dict(foreground=int(self.user.GetForegroundWindow() or 0),pointer=[p.x,p.y],
                        clipboard_sequence=int(self.user.GetClipboardSequenceNumber()),
                        pressed=[key for key in (1,2,4,0x10,0x11,0x12,0x5b,0x5c)
                                 if self.user.GetAsyncKeyState(key)&0x8000])

    def window(self,handle):
        with self.native._physical_coordinates():
            frame=self.native.focus_window(handle)
            kind=ctypes.create_unicode_buffer(256)
            self.user.GetClassNameW(handle,kind,len(kind))
            return dict(frame,control_class=kind.value,root_handle=int(self.user.GetAncestor(handle,2) or 0))

    def _message(self,handle,message,wp,lp):
        answer=ctypes.c_size_t()
        if not self.user.SendMessageTimeoutW(handle,message,wp,lp,2,500,ctypes.byref(answer)):
            raise TimeoutError('WINDOW_MESSAGE_RESULT_UNKNOWN')
        return answer.value

    def text(self,handle):
        value=ctypes.create_unicode_buffer(512)
        self._message(handle,0xD,len(value),ctypes.cast(value,ctypes.c_void_p).value)  # WM_GETTEXT
        return value.value

    def replace_text(self,handle,text):
        value=ctypes.create_unicode_buffer(text)
        self._message(handle,0xC,0,ctypes.cast(value,ctypes.c_void_p).value)  # WM_SETTEXT

    def move_overlay(self,handle,x,y):
        with self.native._physical_coordinates():
            if not self.user.SetWindowPos(handle,None,x,y,0,0,0x1|0x4|0x10):
                raise ValueError('VIRTUAL_CURSOR_MOVE_REFUSED')

    def qt_composer_click(self,handle,point):
        packed=point[0]|point[1]<<16
        self._message(handle,0x200,0,packed)  # WM_MOUSEMOVE, not the system pointer
        self._message(handle,0x201,1,packed)
        self._message(handle,0x202,0,packed)

    def qt_characters(self,handle,text):
        # WM_CHAR uses UTF-16 code units. Controls/Enter are forbidden by caller.
        units=text.encode('utf-16-le')
        for index in range(0,len(units),2):
            self._message(handle,0x102,int.from_bytes(units[index:index+2],'little'),1)


class FixedWindowInput:
    def __init__(self,workspace,pin,*,driver=None):
        self.root=Path(workspace).resolve();self.pin=pin
        self.driver=driver if driver is not None else NativeWindowMessages(self.root)
        self.lock=self.root/'data/windows-interactive-desktop.lock'

    def _check(self):
        p=self.pin
        if (p.get('purpose')!='ANONYMOUS_INPUT_PROBE' or not isinstance(p.get('token'),str)
                or len(p['token'])!=32 or any(c not in '0123456789abcdef' for c in p['token'])
                or p.get('display_bounds')!=[2560,886,5120,2486]):
            raise ValueError('REVIEWED_ANONYMOUS_PROBE_REQUIRED')
        main=self.driver.window(p['window_handle']);edit=self.driver.window(p['edit_handle'])
        if (main['process_id']!=p['pid'] or main['title']!='Answer Agent input probe '+p['token']
                or edit['process_id']!=p['pid'] or edit['root_handle']!=p['window_handle']
                or not edit['control_class'].startswith('WindowsForms10.EDIT.')):
            raise ValueError('FIXED_WINDOW_IDENTITY_CHANGED')
        for frame in (main,edit):
            if not (2560<=frame['left']<frame['left']+frame['width']<=5120
                    and 886<=frame['top']<frame['top']+frame['height']<=2486):
                raise ValueError('FIXED_WINDOW_OUTSIDE_APPROVED_DISPLAY')
        return main,edit

    def status(self):
        main,edit=self._check()
        return dict(status='ANONYMOUS_PROBE_VERIFIED',window_handle=main['handle'],edit_handle=edit['handle'],
                    production_enabled=False,qt_compatibility='UNVERIFIED',modifier_virtualization=False,
                    input_method='NATIVE_EDIT_WINDOW_MESSAGE')

    def replace_text(self,text):
        if not isinstance(text,str) or not 0<len(text)<=128 or any(c in text for c in ('\0','\r','\n')):
            raise ValueError('BOUNDED_PROBE_TEXT_REQUIRED')
        with resource_lock(self.lock,timeout=.05):
            self._check();before=self.driver.interaction()
            # Exactly one write. A timeout or uncertain result is never replayed.
            self.driver.replace_text(self.pin['edit_handle'],text)
            self._check();actual=self.driver.text(self.pin['edit_handle']);after=self.driver.interaction()
            return dict(status='VERIFIED' if actual==text and before==after else 'UNVERIFIED',
                        text_readback=actual,foreground_unchanged=before['foreground']==after['foreground'],
                        system_pointer_unchanged=before['pointer']==after['pointer'],
                        clipboard_unchanged=before['clipboard_sequence']==after['clipboard_sequence'],
                        production_enabled=False,real_sending=False,modifiers_virtualized=False)

    def move_cursor(self,x,y):
        if type(x) is not int or type(y) is not int:raise ValueError('INTEGER_POINT_REQUIRED')
        with resource_lock(self.lock,timeout=.05):
            self._check();cursor=self.driver.window(self.pin['cursor_handle'])
            if (cursor['process_id']!=self.pin['pid'] or cursor['title']!='Answer Agent cursor '+self.pin['token']
                    or not (2560<=x and 886<=y and x+cursor['width']<=5120 and y+cursor['height']<=2486)):
                raise ValueError('VIRTUAL_CURSOR_OUTSIDE_APPROVED_DISPLAY')
            before=self.driver.interaction();self.driver.move_overlay(cursor['handle'],x,y)
            moved=self.driver.window(cursor['handle']);after=self.driver.interaction()
            return dict(status='VERIFIED' if [moved['left'],moved['top']]==[x,y] and before==after else 'UNVERIFIED',
                        system_input_unchanged=before==after,production_enabled=False,real_sending=False)


class AnonymousQtInput:
    """Bounded feasibility probe, never a production WeCom transport."""
    def __init__(self,workspace,pin,*,driver=None):
        self.root=Path(workspace).resolve();self.pin=pin
        self.driver=driver if driver is not None else NativeWindowMessages(self.root)

    def _check(self):
        p=self.pin;token=p.get('token','')
        if (p.get('purpose')!='ANONYMOUS_QT_INPUT_PROBE' or not isinstance(token,str)
                or len(token)!=32 or any(c not in '0123456789abcdef' for c in token)
                or p.get('display_bounds')!=[2560,886,5120,2486]):
            raise ValueError('REVIEWED_ANONYMOUS_QT_PROBE_REQUIRED')
        frame=self.driver.window(p['window_handle'])
        if (frame['process_id']!=p['pid'] or frame['title']!='Answer Agent Qt input probe '+token
                or not frame['control_class'].startswith('Qt') or frame['control_class']!=p['control_class']
                or [frame[k] for k in ('left','top','width','height')]!=p['window_geometry']):
            raise ValueError('FIXED_QT_WINDOW_CHANGED')
        if not (2560<=frame['left']<frame['left']+frame['width']<=5120
                and 886<=frame['top']<frame['top']+frame['height']<=2486):
            raise ValueError('FIXED_WINDOW_OUTSIDE_APPROVED_DISPLAY')
        point=p.get('composer_point')
        if (not isinstance(point,list) or len(point)!=2 or any(type(c)is not int for c in point)
                or not 0<point[0]<frame['width'] or not 0<point[1]<frame['height']):
            raise ValueError('ANONYMOUS_QT_COMPOSER_POINT_INVALID')
        path=(self.root/'data/private'/p['readback']).resolve(strict=True)
        if not path.is_relative_to((self.root/'data/private').resolve(strict=True)):
            raise ValueError('ANONYMOUS_QT_READBACK_OUTSIDE_APPROVED_ROOT')
        data=json.loads(path.read_text(encoding='utf-8'))
        if any(data.get(k)!=p[k] for k in ('purpose','token','pid')):
            raise ValueError('ANONYMOUS_QT_READBACK_IDENTITY_CHANGED')
        return data

    def type_text(self,text):
        if (not isinstance(text,str) or not 0<len(text)<=32
                or any(ord(c)<32 or 0x7f<=ord(c)<=0x9f or 0xd800<=ord(c)<=0xdfff for c in text)):
            raise ValueError('BOUNDED_PRINTABLE_QT_PROBE_TEXT_REQUIRED')
        with resource_lock(self.root/'data/windows-interactive-desktop.lock',timeout=.05):
            initial=self._check()
            if initial['text']:raise ValueError('ANONYMOUS_QT_PROBE_ALREADY_HAS_TEXT')
            before=self.driver.interaction()
            if before.get('pressed'):raise ValueError('QT_PROBE_PHYSICAL_BUTTON_OR_MODIFIER_HELD')
            self.driver.qt_composer_click(self.pin['window_handle'],self.pin['composer_point'])
            if self.driver.interaction()!=before:
                raise ValueError('QT_COMPOSER_CHANGED_SYSTEM_INPUT_STOPPED')
            self._check()
            self.driver.qt_characters(self.pin['window_handle'],text)
            # Qt may queue widget delivery after the native message returned.
            # Wait only for readback; never replay the character messages.
            deadline=time.monotonic()+.75
            actual=self._check();after=self.driver.interaction()
            while actual['text']!=text and before==after and time.monotonic()<deadline:
                time.sleep(.02);actual=self._check();after=self.driver.interaction()
            return dict(status='VERIFIED' if actual['text']==text and before==after else 'UNVERIFIED',
                        text_readback=actual['text'],qt_version=actual.get('qt_version'),
                        qt_focus_object=actual.get('qt_focus_object'),
                        foreground_unchanged=before['foreground']==after['foreground'],
                        system_pointer_unchanged=before['pointer']==after['pointer'],
                        clipboard_unchanged=before['clipboard_sequence']==after['clipboard_sequence'],
                        scope='REAL_ANONYMOUS_QT_HOST',wecom_compatibility='UNVERIFIED',
                        production_enabled=False,real_sending=False,modifiers_virtualized=False)
