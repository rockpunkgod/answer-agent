"""Personal-WeChat navigation over the existing Win32 transport; never sends."""
from .wecom_native import NativeWeComTransport,show_wecom_window
import ctypes
from ctypes import wintypes as w
from hashlib import sha256
from pathlib import Path
import json
import re
import time
from uuid import uuid4
from .locking import resource_lock
from .mcp_test_delivery import pixel_hash


class PersonalWeChatReadTransport(NativeWeComTransport):
    process_name='Weixin'
    window_titles=('微信','Weixin')
    backend_name='PERSONAL_WECHAT_READ_NATIVE'
    private_subdirectory='personal-wechat-read-native'

    def main_window(self):
        visible=[];hidden=[]
        @ctypes.WINFUNCTYPE(w.BOOL,w.HWND,w.LPARAM)
        def visit(handle,unused):
            title=ctypes.create_unicode_buffer(256)
            self.user.GetWindowTextW(handle,title,len(title))
            if title.value not in self.window_titles or self.user.GetWindow(handle,4):return True
            try:
                window=self.focus_window(handle)
                if window['process']!=self.process_name:return True
                if self.user.IsWindowVisible(handle) or self.user.IsIconic(handle):visible.append(window)
                elif window['width']>=600 and window['height']>=400:hidden.append(window)
            except (ValueError,OSError):pass
            return True
        if not self.user.EnumWindows(visit,0):raise ValueError('PERSONAL_WECHAT_WINDOW_UNAVAILABLE')
        # Current Weixin also owns small hidden same-title Qt helper windows.
        # Prefer its unique visible main window; never activate a helper window.
        candidates=visible or hidden
        if len(candidates)!=1:
            raise ValueError('PERSONAL_WECHAT_WINDOW_NOT_UNIQUE' if candidates else 'PERSONAL_WECHAT_WINDOW_UNAVAILABLE')
        return candidates[0]

    def _call_physical(self,tool,arguments):
        if tool not in ('PowerShell','Screenshot'):
            raise ValueError('PERSONAL_READ_TRANSPORT_HAS_NO_INPUT_OR_SEND')
        return super()._call_physical(tool,arguments)


def show_personal_window(workspace,*,transport_factory=None):
    result=show_wecom_window(workspace,transport_factory=transport_factory or PersonalWeChatReadTransport)
    return {**result,'platform':'personal_wechat_local','account_verified':False}


class _SearchOnlyTransport(PersonalWeChatReadTransport):
    """Internal search lease; no Enter, composer, arbitrary text or send tools."""
    def __init__(self,*args,query,points,**kwargs):
        super().__init__(*args,**kwargs)
        self.query=query;self.points=points;self.scroll_point=None;self.image_point=None

    def _call_physical(self,tool,arguments):
        allowed=(tool in ('PowerShell','Screenshot')
            or tool=='Click' and set(arguments)=={'loc'} and arguments['loc'] in self.points
            or tool=='Click' and set(arguments)=={'loc','clicks'} and arguments['clicks']==2
                and getattr(self,'image_point',None) is not None and arguments['loc']==self.image_point
            or tool=='Scroll' and set(arguments)=={'loc','direction'} and arguments['direction']=='up'
                and arguments['loc']==self.scroll_point and self.scroll_point is not None
            or tool=='Shortcut' and set(arguments)=={'shortcut'}
                and arguments['shortcut'] in ('ctrl+a','ctrl+v','ctrl+c','right','backspace')
            or tool=='Clipboard' and (arguments=={'mode':'get'}
                or arguments.get('mode')=='set' and (arguments.get('text')==self.query
                    or re.fullmatch('personal-search-[0-9a-f]{32}',arguments.get('text','')))))
        if not allowed:raise ValueError('PERSONAL_NAVIGATION_ACTION_NOT_ALLOWED')
        return NativeWeComTransport._call_physical(self,tool,arguments)


def _box(value,size):
    if (not isinstance(value,list) or len(value)!=4 or any(type(v) is not int for v in value)
            or not 0<=value[0]<value[2]<=size[0] or not 0<=value[1]<value[3]<=size[1]):
        raise ValueError('REVIEWED_PERSONAL_CONTROL_BOUNDS_REQUIRED')
    return value


def _control(spec,size):
    bounds=_box(spec.get('box'),size);marker=_box(spec.get('marker_box',bounds),size)
    point=spec.get('point')
    if (not isinstance(point,list) or len(point)!=2 or any(type(v) is not int for v in point)
            or not bounds[0]<=point[0]<bounds[2] or not bounds[1]<=point[1]<bounds[3]
            or not re.fullmatch('[0-9a-f]{64}',spec.get('marker_hash',''))):
        raise ValueError('REVIEWED_PERSONAL_CONTROL_REQUIRED')
    return marker,point


def open_personal_chat(workspace,source_config,navigation_config,group_name,*,search_only=False,inspect_chat=False,scroll_up=0,image_key=None,save_image=False,transport_factory=None):
    """Search an authorized group, then select only a reviewed unique result."""
    root=Path(workspace).resolve();source_path=Path(source_config).resolve(strict=True)
    nav_path=Path(navigation_config).resolve(strict=True)
    if not all(path.is_relative_to(root/'data/private') for path in (source_path,nav_path)):
        raise ValueError('PRIVATE_PERSONAL_NAVIGATION_CONFIG_REQUIRED')
    source_bytes=source_path.read_bytes();nav_bytes=nav_path.read_bytes()
    source=json.loads(source_bytes.decode('utf-8-sig'));nav=json.loads(nav_bytes.decode('utf-8-sig'))
    rooms=source.get('rooms',{})
    if (source.get('groups_reviewed') is not True or not isinstance(rooms,dict)
            or list(rooms.values()).count(group_name)!=1):raise ValueError('PERSONAL_GROUP_OUTSIDE_AUTHORIZATION')
    if (nav.get('reviewed') is not True or not isinstance(nav.get('reviewer'),str)
            or not nav['reviewer'].strip() or nav.get('platform')!='personal_wechat_read'):
        raise ValueError('REVIEWED_PERSONAL_NAVIGATION_CONFIG_REQUIRED')
    size=nav.get('window_size')
    if not isinstance(size,list) or len(size)!=2 or any(type(v) is not int or v<=0 for v in size):
        raise ValueError('REVIEWED_PERSONAL_WINDOW_SIZE_REQUIRED')
    if type(scroll_up) is not int or not 0<=scroll_up<=4:raise ValueError('PERSONAL_HISTORY_SCROLL_LIMIT')
    if image_key is not None and (not isinstance(image_key,str) or not re.fullmatch('[A-Za-z0-9_-]{1,80}',image_key)
            or search_only or inspect_chat or scroll_up):raise ValueError('PERSONAL_IMAGE_ACTION_INVALID')
    if type(save_image) is not bool or save_image and image_key is None:raise ValueError('PERSONAL_IMAGE_SAVE_REQUIRES_SOURCE')
    search=nav.get('search',{});marker,search_point=_control(search,size)
    group=nav.get('groups',{}).get(group_name,{})
    query=group.get('query_text',group_name)
    if (not isinstance(query,str) or not query.strip() or len(query)>100
            or any(c in query for c in '\r\n\0')):raise ValueError('REVIEWED_PERSONAL_QUERY_REQUIRED')
    # Search-only is the initial calibration step; selection always needs a pin.
    result_spec=group.get('result')
    if not search_only and not result_spec:raise ValueError('PERSONAL_GROUP_RESULT_NOT_REVIEWED')
    result_marker,result_point=_control(result_spec,size) if result_spec else (None,None)
    header_box=_box(group.get('header_box',nav.get('header_box')),size)
    if header_box[3]>220:raise ValueError('PERSONAL_HEADER_REGION_TOO_LARGE')
    folder=root/'data/private/personal-wechat-read-native';folder.mkdir(parents=True,exist_ok=True)
    evidence={'group_name':group_name,'platform':'personal_wechat_local','sent':False,'chat_verified':False}
    def guard():
        if source_path.read_bytes()!=source_bytes or nav_path.read_bytes()!=nav_bytes:
            raise ValueError('PERSONAL_NAVIGATION_CONFIG_CHANGED')
    factory=transport_factory or _SearchOnlyTransport
    with resource_lock(root/'data/windows-interactive-desktop.lock'),factory({},root,guard=guard,
            query=query,points=[]) as native,native._physical_coordinates():
        window=native.main_window();native.pin={'window_geometry_handle':[window['width'],window['height'],window['handle']]}
        native.activate();window=native.focus_window()
        if [window['width'],window['height']]!=size:raise ValueError('PERSONAL_NAVIGATION_LAYOUT_CHANGED')
        evidence['window']=window
        def point(relative):return [window['left']+relative[0],window['top']+relative[1]]
        native.points=[point(search_point)]+([point(result_point)] if result_point else [])
        def capture(box,name):
            from PIL import ImageGrab
            guard()
            if native.focus_window()!=window:raise ValueError('PERSONAL_NAVIGATION_FOREGROUND_CHANGED')
            region=[window['left']+box[0],window['top']+box[1],window['left']+box[2],window['top']+box[3]]
            image=ImageGrab.grab(bbox=tuple(region),all_screens=True)
            if native.focus_window()!=window:raise ValueError('PERSONAL_NAVIGATION_FOREGROUND_CHANGED')
            path=folder/(name+'-'+uuid4().hex+'.png');image.save(path)
            evidence[name]={'path':str(path),'sha256':sha256(path.read_bytes()).hexdigest(),'window_box':box}
            return image
        def inspect_verified():
            if image_key is not None:
                spec=group.get('images',{}).get(image_key)
                if not spec:raise ValueError('PERSONAL_IMAGE_NOT_REVIEWED')
                marker,at=_control(spec,size);panel=_box(nav.get('chat_capture_box'),size)
                # A reviewed picture must be in the history area, above composer.
                history=_box(nav.get('history',{}).get('view_box'),size)
                if (not history[0]<=at[0]<history[2] or not history[1]<=at[1]<history[3]
                        or not panel[0]<=marker[0]<marker[2]<=panel[2]
                        or not panel[1]<=marker[1]<marker[3]<=history[3]):
                    raise ValueError('PERSONAL_IMAGE_OUTSIDE_MESSAGE_HISTORY')
                checked=capture(marker,'image_before')
                if pixel_hash(checked,[0,0,checked.width,checked.height])!=spec['marker_hash']:
                    raise ValueError('PERSONAL_IMAGE_LOCATION_CHANGED')
                native.image_point=point(at)
                pid=w.DWORD();native.user.GetWindowThreadProcessId(window['handle'],ctypes.byref(pid))
                native.call('Click',{'loc':native.image_point,'clicks':2});time.sleep(.4)
                viewer=native.foreground();viewer_pid=w.DWORD()
                native.user.GetWindowThreadProcessId(viewer['handle'],ctypes.byref(viewer_pid))
                if viewer['handle']==window['handle'] or viewer['process']!='Weixin' or not pid.value or pid.value!=viewer_pid.value:
                    raise ValueError('PERSONAL_IMAGE_VIEWER_NOT_VERIFIED')
                from PIL import ImageGrab
                image=ImageGrab.grab(bbox=(viewer['left'],viewer['top'],viewer['left']+viewer['width'],viewer['top']+viewer['height']),all_screens=True)
                if native.foreground()!=viewer:raise ValueError('PERSONAL_NAVIGATION_FOREGROUND_CHANGED')
                path=folder/('image_viewer-'+uuid4().hex+'.png');image.save(path)
                evidence.update(image_key=image_key,media_original_verified=False,
                    image_viewer={'window':viewer,'path':str(path),'sha256':sha256(path.read_bytes()).hexdigest()})
                if save_image:
                    from .personal_media import save_viewer_image
                    evidence['saved_image']=save_viewer_image(native,source,group_name,spec,
                        nav.get('viewer',{}),window,viewer,image,evidence,root)
            elif scroll_up:
                history=nav.get('history',{});bounds=_box(history.get('view_box'),size);at=history.get('point')
                if (not isinstance(at,list) or len(at)!=2 or any(type(v) is not int for v in at)
                        or not bounds[0]<=at[0]<bounds[2] or not bounds[1]<=at[1]<bounds[3]):
                    raise ValueError('PERSONAL_HISTORY_SCROLL_POINT_NOT_REVIEWED')
                native.scroll_point=point(at)
                for _ in range(scroll_up):
                    native.call('Scroll',{'loc':native.scroll_point,'direction':'up'});time.sleep(.2)
                    checked=capture(header_box,'history_header')
                    if pixel_hash(checked,[0,0,checked.width,checked.height])!=group['header_hash']:
                        raise ValueError('PERSONAL_HISTORY_CHAT_CHANGED')
                capture(bounds,'history_view')
            elif inspect_chat:capture(_box(nav.get('chat_capture_box'),size),'chat_panel')
        header=capture(header_box,'header_before')
        if group.get('header_hash') and pixel_hash(header,[0,0,header.width,header.height])==group['header_hash']:
            inspect_verified()
            return dict(evidence,status='IMAGE_OPEN_ACTION_COMPLETED' if image_key else 'HISTORY_VIEW_CAPTURED' if scroll_up else 'ALREADY_OPEN_VERIFIED',
                        chat_verified=True,input_performed=bool(scroll_up or image_key))
        marker_image=capture(marker,'search_control')
        if pixel_hash(marker_image,[0,0,marker_image.width,marker_image.height])!=search['marker_hash']:
            raise ValueError('PERSONAL_SEARCH_CONTROL_CHANGED')
        # All keyboard operations are bound to this reviewed global search point.
        native.call('Click',{'loc':point(search_point)});time.sleep(.15)
        native.call('Shortcut',{'shortcut':'ctrl+a'})
        native.call('Clipboard',{'mode':'set','text':query})
        native.call('Shortcut',{'shortcut':'ctrl+v'});time.sleep(.2)
        native.call('Shortcut',{'shortcut':'ctrl+a'})
        native.call('Clipboard',{'mode':'set','text':'personal-search-'+uuid4().hex})
        native.call('Shortcut',{'shortcut':'ctrl+c'});time.sleep(.15)
        if native._clipboard('get')!=query:raise ValueError('PERSONAL_SEARCH_QUERY_NOT_VERIFIED')
        native.call('Shortcut',{'shortcut':'right'});time.sleep(.4)
        if search_only:
            capture(_box(nav.get('result_capture_box'),size),'search_results')
            return dict(evidence,status='SEARCH_RESULTS_REQUIRE_REVIEW',input_performed=True)
        candidate=capture(result_marker,'reviewed_result')
        if pixel_hash(candidate,[0,0,candidate.width,candidate.height])!=result_spec['marker_hash']:
            raise ValueError('PERSONAL_GROUP_SEARCH_RESULT_CHANGED')
        at=point(result_point);hit=native.user.WindowFromPoint(w.POINT(*at))
        handle=int(native.user.GetAncestor(hit,2) or 0)
        if handle!=window['handle']:
            popup=native.foreground(handle)
            if popup['process']!='Weixin' or int(native.user.GetWindow(handle,4) or 0)!=window['handle']:
                raise ValueError('PERSONAL_SEARCH_POPUP_NOT_OWNED')
            native.pin['reviewed_popup']={'window':popup,'owner_handle':window['handle'],'reviewed_at':time.time()}
        native.call('Click',{'loc':at});time.sleep(.4)
        header=capture(header_box,'header_after')
        verified=bool(group.get('header_hash') and pixel_hash(header,[0,0,header.width,header.height])==group['header_hash'])
        if verified:inspect_verified()
        return dict(evidence,status='OPENED_VERIFIED' if verified else 'HEADER_REVIEW_REQUIRED',
                    chat_verified=verified,input_performed=True)
