"""Reviewed group search around the existing native ACK sender; no free targets."""
from copy import deepcopy
import ctypes
from ctypes import wintypes as w
from .delivery import PreflightFailure,RetryablePreflightFailure
from .native_group_ack import NativeGroupAckDesktop
from .wecom_native import NativeWeComTransport
from .wecom_tools import WeComTools
from .mcp_test_delivery import pixel_hash,matches_identity_region


def current_pin(transport,pin,origin):
    window=transport.main_window()
    if [window['width'],window['height']]!=pin['window_geometry_handle'][:2]:
        raise PreflightFailure('REVIEWED_WINDOW_SIZE_CHANGED')
    monitors=[]
    @ctypes.WINFUNCTYPE(w.BOOL,w.HANDLE,w.HDC,ctypes.POINTER(w.RECT),w.LPARAM)
    def visit(handle,dc,ptr,data):
        r=ptr.contents;monitors.append([r.left,r.top,r.right,r.bottom]);return True
    with transport._physical_coordinates():transport.user.EnumDisplayMonitors(None,None,visit,0)
    matched=[(i,b) for i,b in enumerate(monitors) if b[0]<=window['left'] and b[1]<=window['top']
             and window['left']+window['width']<=b[2] and window['top']+window['height']<=b[3]]
    if len(matched)!=1:raise PreflightFailure('CURRENT_WINDOW_DISPLAY_NOT_UNIQUE')
    index,bounds=matched[0];updated=deepcopy(pin)
    dx=window['left']-origin[0];dy=window['top']-origin[1]
    ix=dx+pin['display_bounds'][0]-bounds[0];iy=dy+pin['display_bounds'][1]-bounds[1]
    for key in ('header_box','avatar_box','editor_box','send_button_box','outgoing_viewport'):
        updated[key]=[value+(ix if i%2==0 else iy) for i,value in enumerate(pin[key])]
    for key in ('compose_point','send_point'):
        updated[key]=[pin[key][0]+dx,pin[key][1]+dy]
    updated['outgoing_right']=pin['outgoing_right']+ix
    updated.update(display_index=index,display_bounds=bounds,image_size=[bounds[2]-bounds[0],bounds[3]-bounds[1]],
                   window_geometry_handle=[window['width'],window['height'],window['handle']])
    return updated,window,(dx,dy,ix,iy)


class NavigatingNativeAck(NativeGroupAckDesktop):
    def preflight(self,message):
        self._guard(message)
        recipe=self.authorize(message)
        reviewed=recipe.get('navigation')
        if not isinstance(reviewed,dict) or reviewed.get('reviewed') is not True:
            raise PreflightFailure('REVIEWED_NATIVE_NAVIGATION_REQUIRED')
        with NativeWeComTransport(recipe['pin'],self.workspace,guard=lambda:self._guard(message)) as native:
            self.original_focus=native.focus_window()
            pin,window,delta=current_pin(native,recipe['pin'],reviewed['window_origin'])
            native.pin=pin;native.activate()
            self.release_target=native.focus_window()
            session=deepcopy(reviewed['session']);session['pin']=pin
            dx,dy,ix,iy=delta
            for name in ('editor','result'):
                control=session['search'][name]
                for field in ('region_box','input_box'):
                    if field in control:control[field]=[v+(ix if i%2==0 else iy) for i,v in enumerate(control[field])]
                control['point']=[control['point'][0]+dx,control['point'][1]+dy]
            self.search_editor=session['search']['editor']
            self.search_hashes={self.search_editor['region_hash']}
            self.search_hashes.update(session['search'][key] for key in ('query_region_hash','closed_region_hash')
                                      if session['search'].get(key))
            record=native.call('Screenshot',{})
            from PIL import Image
            with Image.open(next(x['path'] for x in record['content'] if x['type']=='image')) as image:
                if not matches_identity_region(image,pin,'avatar'):
                    raise PreflightFailure('REVIEWED_SENDER_ACCOUNT_AVATAR_CHANGED')
                already_open=matches_identity_region(image,pin,'header')
            if not already_open:
                service=WeComTools(self.store.path,session=session,root=self.workspace,allow_input=True,allow_send=False,
                                   desktop_lock_owned=True)
                # AutomaticDelivery already holds the cross-process desktop lock.
                # The same thread reuses the outer lease; other threads still block.
                result=service.call('search_chat',chat_id=session['target_key'])
                if result.get('status')!='OPENED_VERIFIED':
                    raise RetryablePreflightFailure('TARGET_GROUP_NOT_READY')
            # Move the caret out of the composer without changing any chat draft.
            # Only the reviewed global search field is cleared.
            current=native.call('Screenshot',{})
            with Image.open(next(x['path'] for x in current['content'] if x['type']=='image')) as image:
                if not self._search_matches(image):
                    raise PreflightFailure('SEARCH_CONTROL_LAYOUT_CHANGED')
            native.call('Click',{'loc':self.search_editor['point']})
            native.call('Shortcut',{'shortcut':'ctrl+a'})
            native.call('Shortcut',{'shortcut':'backspace'})
            recipe['pin']=pin
            for item in self.config['groups']:
                if item['group_key']==recipe['group_key']:item['pin']=pin
        return super().preflight(message)

    def _blur_editor(self,message):
        # Readback may only click this verified non-sending control, never type.
        observed=self._observe(message)
        editor=getattr(self,'search_editor',None)
        if not editor:
            reviewed=self.authorize(message).get('navigation') or {}
            if reviewed.get('reviewed') is True:
                editor=deepcopy(reviewed.get('session',{}).get('search',{}).get('editor'))
        if not editor:raise PreflightFailure('READBACK_SEARCH_CONTROL_NOT_REVIEWED')
        # The fresh frame already validates the window, group and account.
        # A click on this reviewed non-sending control only moves the caret;
        # focus-dependent search shading is not a recipient identity check.
        self._native_call(message,'Click',{'loc':editor['point']})

    def _search_matches(self,image):
        editor=self.search_editor
        return (pixel_hash(image,editor['region_box']) in self.search_hashes
            or matches_identity_region(image,{'control_box':editor['region_box'],
                'control_hash':editor['region_hash'],'identity_reference':editor.get('identity_reference')},'control'))

    def release_focus(self):
        if not hasattr(self,'original_focus') or not hasattr(self,'release_target'):return
        with NativeWeComTransport({},self.workspace,guard=lambda:None) as native:
            native.restore_focus(self.original_focus,self.release_target)
