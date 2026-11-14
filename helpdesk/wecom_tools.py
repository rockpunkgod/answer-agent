"""Narrow WeCom business operations over the existing guarded desktop and ledger.

Selectors/points are local reviewed recipes, never MCP arguments. This module
does not infer a recipient, approve an answer, or enable an Outbox policy.
"""
from contextlib import closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import time
from uuid import uuid4

from .locking import resource_lock
from .mcp_test_delivery import MCPTestAnswerDesktop, verify_frame, pixel_hash, same_clipboard_body, matches_identity_region
from .mcp_window_probe import FOREGROUND_COMMAND, parse_foreground
from .storage import Store, now, encode
from .workflow import Workflow
from .delivery import PreflightFailure

from .runtime_paths import workspace_root
ROOT = workspace_root()
CONTROLS = {
    'chat_search': ('open_chat', 'Edit', 'ValuePattern'),
    'chat_result': ('open_chat', 'ListItem', 'SelectionItemPattern'),
    'chat_header': ('get_chat_state', 'Text', 'TextPattern'),
    'message_list': ('get_messages', 'List', 'ItemContainerPattern'),
    'incoming_image': ('open_image', 'Image', 'InvokePattern'),
    'image_save': ('download_attachment', 'Button', 'InvokePattern'),
    'file_name': ('download_attachment', 'Edit', 'ValuePattern'),
    'file_save': ('download_attachment', 'Button', 'InvokePattern'),
    'reply_editor': ('prepare_reply', 'Edit', 'ValuePattern'),
    'send_button': ('send_reply', 'Button', 'InvokePattern'),
    'outgoing_bubble': ('send_reply', 'Text', 'TextPattern'),
    'copy_menu': ('get_messages/send_reply', 'MenuItem', 'InvokePattern'),
}


def classify_names(group_name, student_name, *, ambiguous_names=()):
    """Local business grouping, explicitly not a platform account identifier."""
    if (any(not isinstance(v,str) or not v.strip() or any(c in v for c in '\r\n\x00')
            for v in (group_name,student_name))
            or not isinstance(ambiguous_names,(list,tuple))
            or any(not isinstance(v,str) or not v.strip() for v in ambiguous_names)):
        raise ValueError('GROUP_AND_STUDENT_NAMES_REQUIRED')
    group,student=group_name.strip(),student_name.strip()
    ambiguous=student in {v.strip() for v in ambiguous_names}
    return {'method':'GROUP_AND_DISPLAY_NAME','status':'NAME_REQUIRES_REVIEW' if ambiguous else 'CLASSIFIED_BY_NAME',
            'group_name':group_name,'student_display_name':student_name,
            'group_key':'name-group:'+sha256(encode([group]).encode()).hexdigest(),
            'student_key':None if ambiguous else 'name-student:'+sha256(encode([group,student]).encode()).hexdigest(),
            'platform_identity_verified':False,'name_changes_auto_merged':False}


def probe_controls(root=ROOT):
    result = subprocess.run(['powershell.exe','-NoProfile','-File',str(root/'tools/probe_wecom_controls.ps1')],
        capture_output=True, timeout=20, shell=False,
        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    if result.returncode:
        raise ValueError('UIA_PROBE_FAILED')
    value = json.loads(result.stdout.decode('utf-8-sig'))
    if value.get('status') not in ('OK','UNAVAILABLE'):
        raise ValueError('UIA_PROBE_INVALID')
    return value


def control_inventory(probe):
    nodes = probe.get('controls', [])
    # A type alone never becomes a usable selector. Report evidence, not a
    # guessed AutomationId or automatic permission to invoke a discovered node.
    return {'status':probe['status'], 'window':probe.get('window'),
        'truncated':probe.get('truncated',False), 'uia_node_count':len(nodes),
        'controls':[{'control':key,'operation':spec[0],'expected_type':spec[1],
                     'required_pattern':spec[2], 'status':'NOT_REVIEWED' if any(
                         n.get('control_type')==spec[1] for n in nodes) else 'NOT_EXPOSED',
                     'selector':None} for key,spec in CONTROLS.items()]}


class PinnedDesktop(MCPTestAnswerDesktop):
    def _call(self, tool, **arguments):
        if tool == 'Screenshot':
            arguments={'display':[self.pin['display_index']],**arguments}
        result=super()._call(tool,**arguments)
        if getattr(self.transport,'native_backend',False) and tool in ('Click','Shortcut'):
            # Win32 dispatch returns before WeCom renders or updates clipboard.
            # No additional input gesture is sent during this bounded settle.
            time.sleep(.2 if tool=='Click' else .05)
        return result

    def preflight(self,message):
        super().preflight(message)
        if getattr(self.transport,'native_backend',False):
            required=('send_point','receipt_point','receipt_box','copy_menu_point','copy_menu_box','copy_menu_hash')
            if (self.pin.get('observation_mode')!='fixed_foreground_probe'
                    or not self.pin.get('copy_menu_verified') or any(not self.pin.get(k) for k in required)):
                raise PreflightFailure('NATIVE_SEND_CONTROLS_NOT_REVIEWED')
            self._send_receipt_baseline=self._receipt_hash()

    def _receipt_hash(self):
        from PIL import Image
        path=next(c['path'] for c in self.last_record['content'] if c.get('type')=='image')
        with Image.open(path) as image:
            return pixel_hash(image,self.pin['receipt_box'])

    def reconcile(self,message):
        if getattr(self.transport,'native_backend',False) and not getattr(self,'_historical_readback',False):
            # Copying an older identical 收到 does not prove this submission.
            # A restart without the pre-send frame requires manual reconciliation.
            try:
                self._frame(message)
                baseline=getattr(self,'_send_receipt_baseline',None)
                if baseline is None or baseline==self._receipt_hash():
                    raise ValueError('NEW_RECEIPT_NOT_OBSERVED')
            except Exception:
                return {'confirmed':False,'simulated':False,'reason':'NEW_RECEIPT_NOT_OBSERVED',
                        'source_student_delivered':False}
        return super().reconcile(message)


class WeComTools:
    def __init__(self, database, *, session=None, root=ROOT, transport_factory=None,
                 probe=probe_controls, allow_input=False, allow_send=False,
                 background_read=False, background_observer=None, desktop_lock_owned=False):
        self.root=Path(root).resolve()
        self.database=Path(database).resolve(strict=True)
        self.session=session or {}
        self.probe=probe
        self.allow_input=allow_input
        self.allow_send=allow_send
        self.desktop_lock_owned=desktop_lock_owned
        if type(background_read) is not bool or background_read and (allow_input or allow_send):
            raise ValueError('BACKGROUND_READ_CANNOT_ENABLE_INPUT_OR_SEND')
        self.background_read=background_read
        self.background_observer=background_observer
        self.read_only_group=self.session.get('scope')=='REVIEWED_GROUP_READ_ONLY'
        if self.session.get('scope') not in (None,'REVIEWED_GROUP_READ_ONLY'):
            raise ValueError('UNKNOWN_SESSION_SCOPE')
        names=self.session.get('allowed_group_names')
        if self.read_only_group and (allow_send or not isinstance(names,list)
                or not names or any(not isinstance(name,str) or not name.strip() for name in names)
                or len(set(names))!=len(names)
                or not isinstance(self.session.get('reviewer'),str) or not self.session['reviewer'].strip()
                or self.session.get('reviewed') is not True
                or not self.session.get('display_name')
                or self.session.get('display_name') not in names):
            raise ValueError('REVIEWED_READ_ONLY_GROUP_REQUIRED')
        self.backend=self.session.get('backend','NATIVE')
        if self.backend not in ('NATIVE','WINDOWS_MCP'):
            raise ValueError('UNKNOWN_WECOM_BACKEND')
        if session and (session.get('platform')!='wecom' or (not self.read_only_group and session.get('display_name')!='[测试账号A]')
                        or not session.get('target_key') or not isinstance(session.get('pin'),dict)):
            raise ValueError('REVIEWED_TEST_CONTACT_SESSION_REQUIRED')
        if transport_factory is None:
            if self.backend=='NATIVE':
                from .wecom_native import NativeWeComTransport
                transport_factory=lambda: NativeWeComTransport(self._pin(),self.root,guard=self._require_input)
            else:
                from .mcp_transport import MCPProcess
                transport_factory=lambda: MCPProcess(root=self.root,bound_input_process='WXWork')
        self.transport_factory=transport_factory
        self.lock=self.root/'data/windows-interactive-desktop.lock'

    def _audit(self, action, status, *, controls=(), outbox=None, evidence=None):
        with closing(Store(self.database)) as db, db.transaction():
            Workflow(db)._event('WECOM_CONTROL_OPERATION',outbox=outbox,
                details={'action':action,'status':status,'controls':list(controls),
                         'backend':self.backend,'evidence':evidence or {},
                         'target_key':self.session.get('target_key'),'at':now()})

    def _pin(self, *, require_fresh=True):
        if not self.session:
            raise ValueError('SESSION_NOT_CONFIGURED')
        pin=dict(self.session['pin'])
        if (pin.get('target_key')!=self.session['target_key']
                or (pin.get('platform'),pin.get('display_name'))!=('wecom',self.session['display_name'])
                or type(pin.get('display_index')) is not int
                or (require_fresh and time.time()>pin.get('expires_at',0))):
            raise ValueError('SESSION_PIN_EXPIRED_OR_CHANGED')
        return pin

    @contextmanager
    def _desktop(self):
        pin=self._pin()
        with resource_lock(self.lock,reentrant=self.desktop_lock_owned), self.transport_factory() as transport:
            yield PinnedDesktop(transport,pin,self.root),pin

    def _frame(self, desktop, pin):
        before=desktop._call('PowerShell',command=FOREGROUND_COMMAND,timeout=10)
        native=parse_foreground(before)
        record=desktop._call('Screenshot')
        if native!=parse_foreground(desktop._call('PowerShell',command=FOREGROUND_COMMAND,timeout=10)):
            raise ValueError('WINDOW_CHANGED_DURING_OBSERVATION')
        frame=verify_frame(record,pin,foreground=native)
        return record,frame

    def inspect_controls(self):
        if self.background_read:
            return self.observe_background()
        result=control_inventory(self.probe(self.root))
        self._audit('inspect_controls',result['status'],controls=CONTROLS,
                    evidence={'uia_node_count':result['uia_node_count'],'window':result['window']})
        return result

    def _background_observer(self):
        if self.background_observer is None:
            from .agent_desktop import AgentDesktopObserver
            self.background_observer=AgentDesktopObserver(self.root)
        return self.background_observer

    def observe_background(self):
        """Read window/control evidence without a chat/send claim or activation."""
        handle=self._pin(require_fresh=False)['window_geometry_handle'][2] if self.session else None
        result=self._background_observer().observe(window_handle=handle)
        self._audit('observe_background',result['status'],evidence={k:result.get(k) for k in
            ('reason','evidence','foreground_unchanged','uia_node_count','ref_count')})
        return result

    def _background_chat_state(self):
        from io import BytesIO
        from PIL import Image
        from .wecom_native import NativeWeComTransport
        pin=self._pin()
        observed=self._background_observer().observe(window_handle=pin['window_geometry_handle'][2],capture=True)
        if observed['status']!='BACKGROUND_WINDOW_OBSERVED':
            return observed
        # Query this HWND; this is deliberately not a foreground-window proof.
        native=NativeWeComTransport({},self.root,guard=lambda:None).focus_window(pin['window_geometry_handle'][2])
        if (native['process']!='WXWork' or native['process_id']!=observed['window']['pid']
                or [native['width'],native['height'],native['handle']]!=pin['window_geometry_handle']):
            raise ValueError('BACKGROUND_WINDOW_IDENTITY_OR_GEOMETRY_CHANGED')
        bounds=pin.get('display_bounds');size=pin.get('image_size')
        if (not isinstance(bounds,list) or len(bounds)!=4 or bounds[2]<=bounds[0] or bounds[3]<=bounds[1]
                or not isinstance(size,list) or len(size)!=2 or any(type(v) is not int or v<=0 for v in size)
                or size[0]*size[1]>32_000_000):
            raise ValueError('BACKGROUND_FRAME_GEOMETRY_INVALID')
        sx,sy=size[0]/(bounds[2]-bounds[0]),size[1]/(bounds[3]-bounds[1])
        left,top=round((native['left']-bounds[0])*sx),round((native['top']-bounds[1])*sy)
        width,height=round(native['width']*sx),round(native['height']*sy)
        for field in ('header_box','avatar_box','editor_box'):
            box=pin[field]
            if not(left<=box[0]<box[2]<=left+width and top<=box[1]<box[3]<=top+height):
                raise ValueError('BACKGROUND_PIN_OUTSIDE_CAPTURED_WINDOW')
        capture=observed['capture'];source=Path(capture['path']).resolve(strict=True)
        if not source.is_relative_to(self.root/'data/private/agent-desktop'):
            raise ValueError('BACKGROUND_CAPTURE_OUTSIDE_APPROVED_DIRECTORY')
        captured_bytes=source.read_bytes()
        if sha256(captured_bytes).hexdigest()!=capture['sha256']:
            raise ValueError('BACKGROUND_CAPTURE_CHANGED')
        output=self.root/'data/private/agent-desktop/latest-pinned-window.png'
        with Image.open(BytesIO(captured_bytes)) as image:
            if image.size!=(native['width'],native['height']):
                raise ValueError('BACKGROUND_CAPTURE_SIZE_CHANGED')
            canvas=Image.new('RGB',tuple(size))
            canvas.paste(image.convert('RGB').resize((width,height),Image.Resampling.LANCZOS),(left,top))
            canvas.save(output)
        record={'tool':'Screenshot','is_error':False,'backend':'AGENT_DESKTOP',
            'scope':'EXACT_WINDOW_BACKGROUND','content':[{'type':'image','path':str(output)}]}
        # Reuse pixel/window checks, with explicitly scoped target metadata.
        frame=verify_frame(record,pin,foreground=native)
        result={'status':'VERIFIED_CURRENT_CHAT','chat_id':self.session['target_key'],
            'display_name':self.session['display_name'],'editor_blank':frame['editor_blank'],
            'verification':'exact-window background capture + reviewed header/avatar/window',
            'focus_policy':'BACKGROUND_READ','foreground_unchanged':observed['foreground_unchanged'],
            'activation_performed':False,'input_performed':False,'backend':'AGENT_DESKTOP',
            'permanent_platform_identity':False,'evidence':observed['evidence']}
        self._audit('get_chat_state',result['status'],evidence={'backend':'AGENT_DESKTOP','frame_sha256':frame['sha256']})
        return result

    def get_chat_state(self):
        if self.background_read:
            return self._background_chat_state()
        with self._desktop() as (desktop,pin):
            _,frame=self._frame(desktop,pin)
        result={'status':'VERIFIED_CURRENT_CHAT','chat_id':self.session['target_key'],
                'display_name':self.session['display_name'],'editor_blank':frame['editor_blank'],
                'verification':'native WXWork identity + reviewed header/avatar/window frame',
                'permanent_platform_identity':False}
        self._audit('get_chat_state',result['status'],controls=['chat_header'],evidence={'frame_sha256':frame['sha256']})
        return result

    def list_chats(self):
        state=self.get_chat_state()
        if state['status']!='VERIFIED_CURRENT_CHAT':return state
        return {'status':'OK','scope':'CURRENT_APPROVED_CHAT_ONLY',
                'chats':[{'chat_id':state['chat_id'],'display_name':state['display_name']}],
                'complete_chat_list':False}

    def activate_window(self):
        """Activate the bound WXWork main window; never validate or renew a chat."""
        if self.backend!='NATIVE':
            raise ValueError('NATIVE_WINDOW_ACTIVATION_REQUIRED')
        self._require_input()
        pin=self._pin(require_fresh=False)
        from .wecom_native import NativeWeComTransport
        with resource_lock(self.lock), NativeWeComTransport(pin,self.root,guard=self._require_input) as transport:
            result=transport.activate()
        self._audit('activate_window',result['status'])
        return {**result,'chat_verified':False,'session_renewed':False,'automatic_retry':False}

    def open_chat(self, chat_id):
        if chat_id!=self.session.get('target_key'):
            raise ValueError('CHAT_OUTSIDE_ALLOWLIST')
        # No guessing/searching another conversation from a name-only match.
        try:
            state=self.get_chat_state()
        except (ValueError,PreflightFailure) as exc:
            if self.background_read or str(exc) not in ('WECOM_NOT_FOREGROUND','FOREGROUND_PROBE_FAILED') or self.backend!='NATIVE':raise
            self._require_input()
            with resource_lock(self.lock),self.transport_factory() as transport:
                transport.activate()
            state=self.get_chat_state()
        if state['status']!='VERIFIED_CURRENT_CHAT':return state
        self._audit('open_chat','ALREADY_OPEN',controls=['chat_header'])
        return {**state,'status':'ALREADY_OPEN','navigation_performed':False}

    def _message(self, message_id):
        matches=[m for m in self.session.get('messages',[]) if m.get('id')==message_id]
        if len(matches)!=1:
            raise ValueError('MESSAGE_RECIPE_NOT_UNIQUE')
        return matches[0]

    def search_chat(self,chat_id):
        """Search only the session-bound contact, using reviewed local controls."""
        if chat_id!=self.session.get('target_key'):
            raise ValueError('CHAT_OUTSIDE_ALLOWLIST')
        search=self.session.get('search') or {}
        if self.backend!='NATIVE' or search.get('reviewed') is not True or not search.get('result'):
            raise ValueError('SEARCH_CONTROLS_NOT_REVIEWED')
        self._require_input()
        with self._desktop() as (desktop,pin):
            bounds=pin.get('display_bounds')
            if not bounds or len(bounds)!=4 or bounds[2]<=bounds[0] or bounds[3]<=bounds[1]:
                raise ValueError('SEARCH_DISPLAY_BOUNDS_REQUIRED')
            for spec,box in ((search['editor'],search['editor'].get('input_box')),
                             (search['result'],search['result']['region_box'])):
                if not box or len(box)!=4:raise ValueError('SEARCH_CONTROL_BOUNDS_REQUIRED')
                x=(spec['point'][0]-bounds[0])*pin['image_size'][0]/(bounds[2]-bounds[0])
                y=(spec['point'][1]-bounds[1])*pin['image_size'][1]/(bounds[3]-bounds[1])
                if not (box[0]<=x<box[2] and box[1]<=y<box[3]):
                    raise ValueError('SEARCH_POINT_OUTSIDE_CONTROL')
            def window_frame():
                before=parse_foreground(desktop._call('PowerShell',command=FOREGROUND_COMMAND,timeout=10))
                if before.get('process')!='WXWork' or [before['width'],before['height'],before['handle']]!=pin['window_geometry_handle']:
                    raise ValueError('SEARCH_MAIN_WINDOW_CHANGED')
                record=desktop._call('Screenshot')
                if before!=parse_foreground(desktop._call('PowerShell',command=FOREGROUND_COMMAND,timeout=10)):
                    raise ValueError('WINDOW_CHANGED_DURING_OBSERVATION')
                return record
            try:
                record=window_frame()
            except ValueError as exc:
                if str(exc)!='WECOM_NOT_FOREGROUND':raise
                desktop.transport.activate()
                time.sleep(.2)
                record=window_frame()
            try:
                self._checked_region(record,search['editor'])
            except ValueError:
                variants=[search[k] for k in ('query_region_hash','closed_region_hash') if search.get(k)]
                for digest in variants:
                    try:
                        self._checked_region(record,{**search['editor'],'region_hash':digest})
                        break
                    except ValueError:
                        continue
                else:
                    raise ValueError('SEARCH_CONTROL_LAYOUT_CHANGED')
            query=search.get('query_text',self.session['display_name'])
            if not isinstance(query,str) or not query.strip() or len(query)>100:raise ValueError('REVIEWED_SEARCH_QUERY_REQUIRED')
            desktop._call('Click',loc=search['editor']['point'])
            desktop._call('Clipboard',mode='set',text=query)
            desktop._call('Shortcut',shortcut='ctrl+a');desktop._call('Shortcut',shortcut='ctrl+v')
            desktop._call('Shortcut',shortcut='ctrl+a')
            desktop._call('Clipboard',mode='set',text='wecom-search-verification-'+uuid4().hex)
            desktop._call('Shortcut',shortcut='ctrl+c')
            time.sleep(.1)
            if not same_clipboard_body(desktop._clipboard_text(),query):
                raise ValueError('SEARCH_QUERY_READBACK_MISMATCH')
            desktop._call('Shortcut',shortcut='right')
            time.sleep(.5)
            record=window_frame();self._checked_region(record,search['result'])
            if search['result'].get('owned_popup') is True:
                native=desktop.transport
                from ctypes import wintypes as wt
                point=search['result']['point']
                with native._physical_coordinates():
                    hit=native.user.WindowFromPoint(wt.POINT(*point))
                    handle=int(native.user.GetAncestor(hit,2) or 0)
                    current=native.foreground()
                    if handle!=current['handle']:
                        popup=native.foreground(handle)
                        if int(native.user.GetWindow(handle,4) or 0)!=current['handle'] or popup['process']!='WXWork':
                            raise ValueError('SEARCH_POPUP_OWNER_UNVERIFIED')
                        native.pin['reviewed_popup']={'reviewed_at':time.time(),'window':popup,'owner_handle':current['handle']}
            desktop._call('Click',loc=search['result']['point'])
            time.sleep(.3)
            _,frame=self._frame(desktop,pin)
        self._audit('search_chat','OPENED_VERIFIED',controls=['chat_search','chat_result','chat_header'],
                    evidence={'frame_sha256':frame['sha256']})
        return {'status':'OPENED_VERIFIED','chat_id':chat_id,'navigation_performed':True,'sent':False}

    def _require_input(self):
        if not self.allow_input:
            raise ValueError('INPUT_DISABLED')
        with closing(Store(self.database)) as db:
            if Workflow(db)._stopped():
                raise ValueError('STOPPED')

    def _checked_region(self,record,recipe):
        from PIL import Image
        path=next(c['path'] for c in record['content'] if c.get('type')=='image')
        with Image.open(path) as image:
            hashes=[recipe['region_hash']]
            # WeCom leaves copied text selected. Only an explicitly reviewed
            # alternate frame for the same exact text may be accepted.
            if recipe.get('selected_region_hash'):
                if not re.fullmatch(r'[0-9a-f]{64}',recipe.get('text_sha256','')):
                    raise ValueError('EXACT_TEXT_HASH_REQUIRED_FOR_SELECTION_VARIANT')
                hashes.append(recipe['selected_region_hash'])
            matched=matches_identity_region(image,{'control_box':recipe['region_box'],
                'control_hash':recipe['region_hash'],'identity_reference':recipe.get('identity_reference')},'control')
            if pixel_hash(image,recipe['region_box']) not in hashes and not matched:
                raise ValueError('MESSAGE_LAYOUT_CHANGED_RECAPTURE_REQUIRED')

    def _copy_point(self,record,recipe,pin):
        try:
            if recipe.get('ocr_only') is True:
                raise ValueError('EXPLICIT_LOCAL_COPY_OCR')
            self._checked_region(record,recipe)
            return recipe['point']
        except ValueError:
            # Explicit local opt-in, limited to a reviewed menu search region.
            # OCR cannot authorize a send or widen a target/window whitelist.
            if not recipe.get('ocr_search_box'):raise
            if record.get('backend')!='WECOM_NATIVE':
                raise ValueError('COPY_OCR_NATIVE_CAPTURE_REQUIRED')
            from .wecom_control_ocr import locate_copy
            path=self.root/'data/private/wecom-native'/(record['attempt_id']+'.json')
            suggestion=locate_copy(path,recipe['ocr_search_box'],display_index=pin['display_index'])
            return suggestion['loc']

    def _message_frame(self,desktop,pin,recipe):
        record,_=self._frame(desktop,pin)
        try:
            self._checked_region(record,recipe)
        except ValueError as exc:
            menu=recipe.get('copy_menu',{})
            if str(exc)!='MESSAGE_LAYOUT_CHANGED_RECAPTURE_REQUIRED' or not menu.get('ocr_search_box'):
                raise
            # An interrupted read may leave its own reviewed context menu over
            # the message. Confirm that menu before one Escape; never blindly
            # dismiss a dialog or retry changed message content.
            self._copy_point(record,menu,pin)
            desktop._call('Shortcut',shortcut='escape')
            record,_=self._frame(desktop,pin)
            self._checked_region(record,recipe)
            self._audit('get_messages','DISMISSED_CONFIRMED_COPY_MENU',controls=['copy_menu'])
        return record

    def get_messages(self, chat_id):
        if chat_id!=self.session.get('target_key'):
            raise ValueError('CHAT_OUTSIDE_ALLOWLIST')
        recipes=[m for m in self.session.get('messages',[]) if m.get('kind')=='text']
        if not recipes:
            raise ValueError('MESSAGE_CONTROLS_NOT_EXPOSED_NO_REVIEWED_FALLBACK')
        self._require_input()
        messages=[]
        with self._desktop() as (desktop,pin):
            for original_recipe in recipes:
                recipe=dict(original_recipe)
                record=self._message_frame(desktop,pin,recipe)
                classification=None
                sender=recipe.get('sender_name')
                if sender is not None:
                    if not isinstance(sender,dict) or sender.get('reviewed') is not True:
                        raise ValueError('SENDER_NAME_NOT_REVIEWED')
                    classification=classify_names(self.session['display_name'],sender.get('display_name'),
                        ambiguous_names=self.session.get('ambiguous_sender_names',()))
                    box=sender.get('region_box');body=recipe['region_box']
                    if (not isinstance(box,list) or len(box)!=4 or any(type(v) is not int for v in box)
                            or not 0<=box[0]<box[2]<=pin['image_size'][0]
                            or not 0<=box[1]<box[3]<=pin['image_size'][1]
                            or box[2]-box[0]>512 or box[3]-box[1]>48
                            or box[0]<body[0]-16 or box[2]>body[2]+256
                            or box[1]<body[1]-48 or box[3]>body[1]):
                        raise ValueError('SENDER_NAME_REGION_NOT_MESSAGE_HEADER')
                    self._checked_region(record,sender)
                    classification['evidence']={'frame_attempt_id':record.get('attempt_id'),
                        'region_box':box,'region_hash':sender['region_hash'],
                        'verification':sender.get('verification','REVIEWED_ADJACENT_NAME_REGION')}
                time_evidence=None
                if recipe.get('time_hover',{}).get('reviewed') is True:
                    record,recipe,time_evidence=self._hover_time(desktop,pin,record,recipe)
                nonce='wecom-read-pending-'+str(time.time_ns())
                desktop._call('Clipboard',mode='set',text=nonce)
                desktop._call('Click',loc=recipe['point'],button='right')
                # Native mouse dispatch precedes menu rendering; one bounded
                # settle period, never a repeated click or message submission.
                time.sleep(.2)
                menu=desktop._call('Screenshot')
                copy_point=self._copy_point(menu,recipe['copy_menu'],pin)
                current,_=self._frame(desktop,pin)
                from PIL import Image
                scope=recipe['copy_menu'].get('ocr_search_box',recipe['copy_menu']['region_box'])
                image_path=next(c['path'] for c in menu['content'] if c.get('type')=='image')
                with Image.open(image_path) as image:
                    menu_hash=pixel_hash(image,scope)
                self._checked_region(current,{'region_box':scope,'region_hash':menu_hash})
                desktop._call('Click',loc=copy_point)
                time.sleep(.15)
                result=desktop._call('Clipboard',mode='get')
                values=[c.get('text','') for c in result.get('content',[]) if c.get('type')=='text']
                if len(values)!=1 or not values[0].startswith('Clipboard content:\n'):
                    raise ValueError('MESSAGE_CLIPBOARD_UNCONFIRMED')
                text=values[0].removeprefix('Clipboard content:\n')
                if not text.strip() or text==nonce or (recipe.get('text_sha256') and sha256(text.encode()).hexdigest()!=recipe['text_sha256']):
                    raise ValueError('COPIED_MESSAGE_CHANGED')
                messages.append({'id':recipe['id'],'text':text,'platform_message_id':None,
                    'source_sent_at':None,'time_status':'REQUIRES_ORIGINAL_TIME_EVIDENCE',
                    'observed_at':now(),'evidence_attempt':result.get('attempt_id')})
                if time_evidence:
                    messages[-1]['source_time_evidence']=time_evidence
                    messages[-1]['time_status']=time_evidence.get('time_status','REQUIRES_ORIGINAL_TIME_EVIDENCE')
                if classification:
                    messages[-1]['name_classification']=classification
        self._audit('get_messages','VISIBLE_RECORDS_READ',controls=['message_list','copy_menu'],
                    evidence={'count':len(messages)})
        return {'status':'OK','messages':messages,'scope':'REVIEWED_VISIBLE_RECORDS_ONLY',
                'continuous_listener':False,'complete_history':False}

    def _hover_time(self,desktop,pin,record,recipe):
        from PIL import Image
        config=recipe['time_hover'];blank=config['blank'];bounds=pin['display_bounds']
        body=recipe['region_box']
        anchor=config.get('message_box')
        crop=config.get('label_box',[body[0]-6,body[1]-23,body[0]+344,body[1]+9])
        if 'label_box' in config and (not isinstance(anchor,list) or len(anchor)!=4
                or any(type(v) is not int for v in anchor) or anchor!=body
                or not isinstance(crop,list) or len(crop)!=4
                or any(type(v) is not int for v in crop)
                or not 0<=crop[0]<crop[2]<=pin['image_size'][0]
                or not 0<=crop[1]<crop[3]<=pin['image_size'][1]
                or crop[2]-crop[0]>512 or crop[3]-crop[1]>128
                or crop[0]<body[0]-128 or crop[2]>body[2]+128
                or crop[1]<body[1]-128 or crop[3]>body[1]+9):
            raise ValueError('TIME_LABEL_REGION_INVALID')
        # Reuse the reviewed message-copy point inside the body. Its leftmost
        # pixels can be a bubble tail and need not trigger a timestamp tooltip.
        point=recipe.get('point',[
            bounds[0]+int((body[0]+body[2])*(bounds[2]-bounds[0])/(2*pin['image_size'][0])),
            bounds[1]+int((body[1]+body[3])*(bounds[3]-bounds[1])/(2*pin['image_size'][1]))])
        if (not isinstance(point,list) or len(point)!=2 or any(type(v) is not int for v in point)
                or not body[0]<=(point[0]-bounds[0])*pin['image_size'][0]/(bounds[2]-bounds[0])<body[2]
                or not body[1]<=(point[1]-bounds[1])*pin['image_size'][1]/(bounds[3]-bounds[1])<body[3]):
            raise ValueError('TIME_HOVER_POINT_OUTSIDE_MESSAGE')
        x=(blank['point'][0]-bounds[0])*pin['image_size'][0]/(bounds[2]-bounds[0])
        y=(blank['point'][1]-bounds[1])*pin['image_size'][1]/(bounds[3]-bounds[1])
        box=blank['region_box']
        if not box[0]<=x<box[2] or not box[1]<=y<box[3]:raise ValueError('TIME_CLEAR_POINT_OUTSIDE_REGION')
        self._checked_region(record,blank)
        desktop._call('Click',loc=blank['point'])
        record,_=self._frame(desktop,pin)
        path=next(c['path'] for c in record['content'] if c.get('type')=='image')
        with Image.open(path) as image:
            recipe={**recipe,'region_hash':pixel_hash(image,recipe['region_box'])}
        desktop._call('Move',loc=point);time.sleep(1.2)
        record,_=self._frame(desktop,pin)
        if record.get('backend')=='WECOM_NATIVE':
            if 'pointer_before' not in record or 'pointer_after' not in record:
                raise ValueError('TIME_HOVER_POINTER_EVIDENCE_MISSING')
            if record['pointer_before']!=point or record['pointer_after']!=point:
                raise ValueError('TIME_HOVER_POINTER_MOVED')
        # The timestamp's shadow can change the bubble's upper edge. At this
        # point no text has been accepted yet: bind the upcoming clipboard read
        # to the current, uniquely located bubble rather than its pre-hover paint.
        path=next(c['path'] for c in record['content'] if c.get('type')=='image')
        from .wecom_visible import incoming_bubbles
        with Image.open(path) as image:
            boxes=incoming_bubbles(image,self.session.get('incoming_discovery',{}))
            if boxes.count(body)!=1:raise ValueError('TIME_MESSAGE_GEOMETRY_CHANGED')
            recipe={**recipe,'region_hash':pixel_hash(image,body)}
        from .wecom_control_ocr import read_time_label
        try:
            evidence=read_time_label(self.root/'data/private/wecom-native'/(record['attempt_id']+'.json'),
                                     crop,display_index=pin['display_index'])
        except ValueError as exc:
            evidence={'time_status':'REQUIRES_ORIGINAL_TIME_EVIDENCE','reason':str(exc),
                      'source_sent_at':None,'formal_statistics_eligible':False,
                      'source_record':str(self.root/'data/private/wecom-native'/(record['attempt_id']+'.json')),
                      'label_box':crop,'requested_hover_point':point}
        current,_=self._frame(desktop,pin);self._checked_region(current,recipe)
        return current,recipe,evidence

    def history_page(self, chat_id):
        """One reviewed native upward scroll; never claims a history import."""
        if chat_id!=self.session.get('target_key'):
            raise ValueError('CHAT_OUTSIDE_ALLOWLIST')
        if self.backend!='NATIVE':
            raise ValueError('HISTORY_NATIVE_BACKEND_REQUIRED')
        recipe=self.session.get('history') or {}
        if recipe.get('reviewed') is not True:
            raise ValueError('HISTORY_CONTROLS_NOT_REVIEWED')
        self._require_input()
        with self._desktop() as (desktop,pin):
            bounds=pin.get('display_bounds');point=recipe.get('point');box=recipe.get('region_box')
            if (not isinstance(bounds,list) or len(bounds)!=4 or not isinstance(point,list) or len(point)!=2
                    or not isinstance(box,list) or len(box)!=4 or bounds[2]<=bounds[0] or bounds[3]<=bounds[1]):
                raise ValueError('HISTORY_VIEWPORT_REQUIRED')
            x=(point[0]-bounds[0])*pin['image_size'][0]/(bounds[2]-bounds[0])
            y=(point[1]-bounds[1])*pin['image_size'][1]/(bounds[3]-bounds[1])
            if not (box[0]<=x<box[2] and box[1]<=y<box[3]):
                raise ValueError('HISTORY_POINT_OUTSIDE_VIEWPORT')
            before,_=self._frame(desktop,pin)
            # A reviewed viewport snapshot anchors the initial action. A second
            # page needs a fresh review if the material changed; no blind loop.
            self._checked_region(before,recipe)
            result=desktop._call('Scroll',loc=recipe['point'],direction='up')
            time.sleep(.3)
            after,_=self._frame(desktop,pin)
            from PIL import Image
            def viewport(record):
                path=next(c['path'] for c in record['content'] if c.get('type')=='image')
                with Image.open(path) as image:return pixel_hash(image,recipe['region_box'])
            changed=viewport(before)!=viewport(after)
        status='HISTORY_VIEW_CHANGED' if changed else 'HISTORY_VIEW_UNCHANGED'
        self._audit('history_page',status,controls=['message_list'],evidence={
            'attempt_id':result.get('attempt_id'),'before_attempt':before.get('attempt_id'),
            'after_attempt':after.get('attempt_id'),'messages_imported':0})
        return {'status':status,'messages_imported':0,'complete_history':False,
                'history_exhausted':False,'automatic_retry':False}

    def scan_messages(self,chat_id):
        """Locate visible incoming text candidates, then copy actual text."""
        if chat_id!=self.session.get('target_key'):
            raise ValueError('CHAT_OUTSIDE_ALLOWLIST')
        config=self.session.get('incoming_discovery') or {}
        if self.backend!='NATIVE' or config.get('reviewed') is not True:
            raise ValueError('INCOMING_DISCOVERY_NOT_REVIEWED')
        if type(config.get('match_sender_templates',False)) is not bool:
            raise ValueError('SENDER_TEMPLATE_POLICY_INVALID')
        menu_box=config.get('copy_menu_search_box')
        if (not isinstance(menu_box,list) or len(menu_box)!=4 or any(type(v) is not int for v in menu_box)
                or not 0<=menu_box[0]<menu_box[2] or not 0<=menu_box[1]<menu_box[3]
                or menu_box[2]-menu_box[0]>512 or menu_box[3]-menu_box[1]>256):
            raise ValueError('INCOMING_COPY_MENU_NOT_REVIEWED')
        offset=config.get('copy_menu_offset_box')
        if offset is not None and (not isinstance(offset,list) or len(offset)!=4
                or any(type(v) is not int or abs(v)>512 for v in offset)
                or not 0<offset[2]-offset[0]<=512 or not 0<offset[3]-offset[1]<=256):
            raise ValueError('INCOMING_COPY_MENU_OFFSET_INVALID')
        self._require_input()
        from PIL import Image
        from .wecom_visible import incoming_bubbles,match_sender_template
        with self._desktop() as (desktop,pin):
            record,_=self._frame(desktop,pin)
            clear=config.get('clear_selection')
            if clear is not None:
                if not isinstance(clear,dict) or clear.get('reviewed') is not True:
                    raise ValueError('INCOMING_SELECTION_CLEAR_NOT_REVIEWED')
                box=clear.get('region_box');point=clear.get('point');bounds=pin['display_bounds']
                if (not isinstance(box,list) or len(box)!=4 or any(type(v) is not int for v in box)
                        or not 0<=box[0]<box[2]<=pin['image_size'][0]
                        or not 0<=box[1]<box[3]<=pin['image_size'][1]
                        or box[2]-box[0]>128 or box[3]-box[1]>128
                        or not isinstance(point,list) or len(point)!=2 or any(type(v) is not int for v in point)):
                    raise ValueError('INCOMING_SELECTION_CLEAR_REGION_INVALID')
                x=(point[0]-bounds[0])*pin['image_size'][0]/(bounds[2]-bounds[0])
                y=(point[1]-bounds[1])*pin['image_size'][1]/(bounds[3]-bounds[1])
                if not box[0]<=x<box[2] or not box[1]<=y<box[3] or box[3]>pin['editor_box'][1]:
                    raise ValueError('INCOMING_SELECTION_CLEAR_POINT_INVALID')
                self._checked_region(record,clear)
                before=record.get('attempt_id')
                desktop._call('Click',loc=point)
                record,_=self._frame(desktop,pin)
                self._audit('scan_messages','SELECTION_CLEARED',controls=['message_list'],
                    evidence={'before_frame':before,'after_frame':record.get('attempt_id')})
            path=next(c['path'] for c in record['content'] if c.get('type')=='image')
            with Image.open(path) as image:
                boxes=incoming_bubbles(image,config)
                recipes=[]
                bounds=pin['display_bounds'];width,height=pin['image_size']
                for box in boxes:
                    copy_box=menu_box
                    if offset is not None:
                        cx,cy=(box[0]+box[2])//2,(box[1]+box[3])//2
                        copy_box=[v+(cx if i%2==0 else cy) for i,v in enumerate(offset)]
                        if not 0<=copy_box[0]<copy_box[2]<=width or not 0<=copy_box[1]<copy_box[3]<=height:
                            raise ValueError('INCOMING_COPY_MENU_OUTSIDE_DISPLAY')
                    digest=pixel_hash(image,box)
                    recipes.append({'id':'visible-region:'+digest,'kind':'text',
                        'region_box':box,'region_hash':digest,
                        'point':[bounds[0]+int((box[0]+box[2])*(bounds[2]-bounds[0])/(2*width)),
                                 bounds[1]+int((box[1]+box[3])*(bounds[3]-bounds[1])/(2*height))],
                        'copy_menu':{'ocr_only':True,'region_box':copy_box,
                                     'ocr_search_box':copy_box}})
                    if config.get('time_hover',{}).get('reviewed') is True:
                        recipes[-1]['time_hover']=config['time_hover']
                    named=[m['sender_name'] for m in self.session.get('messages',[])
                           if m.get('kind')=='text' and m.get('region_box')==box and m.get('sender_name')]
                    if len(named)>1 and config.get('match_sender_templates') is not True:
                        raise ValueError('AMBIGUOUS_SENDER_NAME_RECIPE')
                    if config.get('match_sender_templates') is True:
                        templates=[m for m in self.session.get('messages',[])
                                   if m.get('kind')=='text' and m.get('sender_name') is not None]
                        matched=match_sender_template(image,box,templates)
                        if matched:recipes[-1]['sender_name']=matched
                    elif named:
                        recipes[-1]['sender_name']=dict(named[0])
        if not recipes:
            return {'status':'NO_VISIBLE_TEXT_CANDIDATES','messages':[],
                    'scope':'REVIEWED_VISIBLE_INCOMING_LANE_ONLY','chat_empty':None,'chat_empty_verified':False,
                    'continuous_listener':False,'automatic_ack_eligible':False}
        reader=WeComTools(self.database,root=self.root,session={**self.session,'messages':recipes},
            transport_factory=self.transport_factory,allow_input=self.allow_input,allow_send=False)
        result=reader.get_messages(chat_id)
        for message in result['messages']:
            message['visible_locator']=message['id']
            # This key deduplicates observations, not two identical messages.
            message['id']='visible-text:'+sha256(encode([chat_id,message['text']]).encode()).hexdigest()
        return {**result,'scope':'DISCOVERED_VISIBLE_INCOMING_TEXT_ONLY',
                'platform_identity_verified':False,'automatic_ack_eligible':False}

    def _track_visible_view(self,db,chat_id,result,policy,started_at,reset):
        from .wecom_visible import advance_visible_view
        key='wecom_visible_boundary:'+sha256(encode([self.session['platform'],chat_id]).encode()).hexdigest()
        old=db.one('SELECT value FROM settings WHERE key=?',(key,))
        try:previous=json.loads(old[0]) if old else None
        except (ValueError,TypeError):previous={'version':0}
        scope=sha256(encode([chat_id,self.session['display_name'],result.get('scope'),
            self.session['pin']['window_geometry_handle'],self.session['pin']['image_size'],
            self.session.get('incoming_discovery',{}).get('viewport'),
            [m.get('id') for m in self.session.get('messages',[])]
                if result.get('scope')=='REVIEWED_VISIBLE_RECORDS_ONLY' else [],
            policy['max_gap_seconds']]).encode()).hexdigest()
        fingerprints=[]
        for message in result['messages']:
            classified=message.get('name_classification') or {}
            if classified.get('status')!='CLASSIFIED_BY_NAME' or not classified.get('student_key'):
                if isinstance(previous,dict) and previous.get('version')==1:
                    db.execute('UPDATE settings SET value=? WHERE key=?',
                        (encode({**previous,'review_required':True,'reason':'NAME_CLASSIFICATION_REQUIRED'}),key))
                return {'status':'VIEW_REQUIRES_REVIEW','reason':'NAME_CLASSIFICATION_REQUIRED',
                        'candidate_indices':[],'new_message_verified':False,'automatic_ack_eligible':False}
            fingerprints.append(sha256(encode([classified['group_key'],classified['student_key'],message['text'],
                (message.get('source_time_evidence') or {}).get('normalized_original_time_label')]).encode()).hexdigest())
        if not fingerprints:
            return {'status':'VIEW_REQUIRES_REVIEW','reason':'NO_VISIBLE_ANCHOR',
                    'candidate_indices':[],'new_message_verified':False,'automatic_ack_eligible':False}
        state,boundary=advance_visible_view(previous,fingerprints,scope_key=scope,
            started_at=started_at,completed_at=now(),max_gap_seconds=policy['max_gap_seconds'],reset=reset)
        if state is not None:
            db.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                       (key,encode(state)))
        if reset:
            Workflow(db)._event('WECOM_VISIBLE_BASELINE_RESET',details={'chat_id':chat_id,
                'previous_state_sha256':sha256(old[0].encode()).hexdigest() if old else None,
                'current_records_are_history':True,'automatic_ack_eligible':False})
        return {**boundary,'candidate_count':len(boundary['candidate_indices'])}

    def poll_messages(self, chat_id, *, reset_baseline=False):
        """Persist reviewed observations, not verified new platform messages.

        Distinct displayed time labels keep distinct text observations.
        This remains auxiliary identity and must never trigger automatic ACKs.
        """
        policy=self.session.get('arrival_tracking') or {}
        if not isinstance(policy,dict):raise ValueError('VISIBLE_TRACKING_CONFIG_INVALID')
        enabled=policy.get('enabled') is True
        if enabled:
            gap=policy.get('max_gap_seconds',300)
            if (policy.get('reviewed') is not True or not isinstance(policy.get('reviewer'),str)
                    or not policy['reviewer'].strip() or type(gap) is not int or not 1<=gap<=900):
                raise ValueError('VISIBLE_TRACKING_CONFIG_INVALID')
            policy={**policy,'max_gap_seconds':gap}
        if type(reset_baseline) is not bool:raise ValueError('VISIBLE_TRACKING_CONFIG_INVALID')
        if reset_baseline and not enabled:raise ValueError('VISIBLE_TRACKING_NOT_ENABLED')
        started_at=now()
        result=(self.scan_messages(chat_id) if self.session.get('incoming_discovery',{}).get('reviewed') is True
                else self.get_messages(chat_id))
        if result.get('status')!='OK':
            return result
        fresh=[];new_time_evidence=0;confirmed_times=[]
        from .wecom_visible import time_label_identity
        with closing(Store(self.database)) as db, db.transaction():
            for message in result['messages']:
                identity=[chat_id,message['id'],message['text']]
                if message.get('name_classification'):
                    classification=message['name_classification']
                    identity.extend([classification['group_key'],classification['student_display_name'].strip()])
                base=sha256(encode(identity).encode()).hexdigest()
                key=base
                evidence=message.get('source_time_evidence') or {}
                label=evidence.get('normalized_original_time_label')
                hint=time_label_identity(label)
                if hint is not None:
                    previous=db.all("SELECT details FROM audit WHERE event='WECOM_VISIBLE_TIME_OBSERVATION' "
                        "AND (json_extract(details,'$.text_observation_key')=? "
                        "OR json_extract(details,'$.observation_key')=?)",(base,base))
                    known=[]
                    for row in previous:
                        old=json.loads(row['details']);old_hint=time_label_identity(old.get('normalized_original_time_label'))
                        if old_hint is not None:known.append((old['observation_key'],old_hint))
                    if any(old_hint[1:]==hint[1:] and old_hint[0]!=hint[0]
                           and (old_hint[0] is None or hint[0] is None) for _,old_hint in known):
                        raise ValueError('VISIBLE_OCCURRENCE_YEAR_UNCONFIRMED')
                    matches={old_key for old_key,old_hint in known if old_hint==hint}
                    if len(matches)>1:raise ValueError('VISIBLE_OCCURRENCE_AMBIGUOUS')
                    if matches:key=next(iter(matches))
                    elif known:key=sha256(encode([base,hint]).encode()).hexdigest()
                exists=db.one("SELECT 1 FROM audit WHERE event='WECOM_VISIBLE_OBSERVATION' "
                              "AND json_extract(details,'$.observation_key')=? LIMIT 1",(key,))
                if hint is not None and not db.one("SELECT 1 FROM audit WHERE event='WECOM_VISIBLE_TIME_OBSERVATION' "
                        "AND json_extract(details,'$.observation_key')=? "
                        "AND json_extract(details,'$.normalized_original_time_label')=? LIMIT 1",(key,label)):
                    Workflow(db)._event('WECOM_VISIBLE_TIME_OBSERVATION',details={**evidence,
                        'observation_key':key,'text_observation_key':base,
                        'source_sent_at':None,'formal_statistics_eligible':False})
                    new_time_evidence+=1
                confirmation=None if self.read_only_group else self._confirmed_observation_time(db,key,chat_id,message)
                if confirmation:
                    confirmed_times.append(confirmation)
                if exists:
                    continue
                Workflow(db)._event('WECOM_VISIBLE_OBSERVATION',details={
                    'observation_key':key,'text_observation_key':base,'chat_id':chat_id,'message':message,
                    'platform_identity_verified':False,'automatic_ack_eligible':False})
                fresh.append(message)
            boundary=self._track_visible_view(db,chat_id,result,policy,started_at,reset_baseline) if enabled else None
        status='OBSERVATIONS_SAVED' if fresh else 'NO_NEW_OBSERVATIONS'
        if boundary and boundary['status']=='VIEW_REQUIRES_REVIEW':status='VISIBLE_BOUNDARY_REQUIRES_REVIEW'
        return {**result,'status':status,
                'messages':fresh,'new_observation_count':len(fresh),
                'new_time_evidence_count':new_time_evidence,
                'confirmed_observation_times':confirmed_times,
                'automatic_ack_eligible':False,'platform_identity_verified':False,
                **({'visible_boundary':boundary} if boundary else {})}

    @staticmethod
    def _confirmed_observation_time(db,key,chat_id,message):
        """Read scoped human evidence; never promote a test into trusted ingress."""
        from datetime import datetime
        from .wecom_visible import time_label_identity
        rows=db.all("SELECT id,details FROM audit WHERE event='WECOM_VISIBLE_TIME_OPERATOR_CONFIRMED' "
                    "AND json_extract(details,'$.observation_key')=?",(key,))
        accepted=[]
        for row in rows:
            proof=json.loads(row['details'])
            if (proof.get('scope')!='this_observation_only'
                    or proof.get('verification_method')!='human_confirmation'
                    or proof.get('formal_statistics_eligible') is not False):
                continue
            original=db.one("SELECT details FROM audit WHERE id=? AND event='WECOM_VISIBLE_TIME_OBSERVATION'",
                            (proof.get('original_time_audit_id'),))
            observed=db.one("SELECT details FROM audit WHERE id=? AND event='WECOM_VISIBLE_OBSERVATION'",
                            (proof.get('original_text_audit_id'),))
            linked=db.one("SELECT source,raw_text FROM messages WHERE id=?",(proof.get('message_id'),))
            if not original or not observed or not linked or linked['source']!='OPERATOR_TEST':
                continue
            original=json.loads(original['details']);observed=json.loads(observed['details'])
            if (original.get('observation_key')!=key or observed.get('observation_key')!=key
                    or observed.get('chat_id')!=chat_id
                    or observed.get('message',{}).get('text')!=message['text']
                    or linked['raw_text']!=message['text']):
                continue
            label=time_label_identity(original.get('normalized_original_time_label'))
            current=time_label_identity((message.get('source_time_evidence') or {}).get(
                'normalized_original_time_label'))
            # Identical wording without a current clock can be another occurrence.
            # A prior operator confirmation is not a default timestamp for text.
            if current is None or label is None or current!=label:
                continue
            try:
                stamp=datetime.fromisoformat(proof['confirmed_source_sent_at'])
            except (KeyError,TypeError,ValueError):
                continue
            actual=(stamp.year,stamp.month,stamp.day,stamp.hour,stamp.minute,stamp.second)
            if (stamp.utcoffset() is None or stamp.utcoffset().total_seconds()!=28800
                    or label is None or label[1:]!=actual[1:]
                    or (label[0] is not None and label[0]!=actual[0])):
                continue
            accepted.append({'observation_key':key,'message_id':proof['message_id'],
                'source_sent_at':stamp.isoformat(),'confirmation_audit_id':row['id'],
                'time_status':'OPERATOR_CONFIRMED_TEST_ONLY','formal_statistics_eligible':False})
        if len({p['source_sent_at'] for p in accepted})>1:
            raise ValueError('VISIBLE_TIME_CONFIRMATION_CONFLICT')
        return accepted[-1] if accepted else None

    def open_image(self,message_id):
        recipe=self._message(message_id)
        if recipe.get('kind')!='image':
            raise ValueError('REVIEWED_IMAGE_REQUIRED')
        self._require_input()
        with self._desktop() as (desktop,pin):
            record,_=self._frame(desktop,pin);self._checked_region(record,recipe)
            result=desktop._call('Click',loc=recipe['point'],clicks=2)
        self._audit('open_image','INVOKED_UNVERIFIED',controls=['incoming_image'],
                    evidence={'attempt_id':result.get('attempt_id')})
        return {'status':'INVOKED_UNVERIFIED','message_id':message_id,'image_content_verified':False}

    @staticmethod
    def _reply_bound(db,row):
        # A test copy retains its original task identity; only the existing
        # validated test mapping may resolve its authorized contact destination.
        if row['purpose']=='TEST_ANSWER':
            from .test_answer_queue import validate_test_copy
            return validate_test_copy(db,row)
        return Workflow(db)._bound(row)

    def _bound_reply(self,db,desktop,pin,outbox_id):
        if Workflow(db)._stopped():
            raise ValueError('STOPPED')
        row=db.one('SELECT * FROM outbox WHERE id=?',(outbox_id,))
        if not row or row['purpose'] not in ('TEST_ANSWER','PROGRESS'):
            raise ValueError('AUTHORIZED_TEST_OUTBOX_REQUIRED')
        bound=self._reply_bound(db,row)
        if (bound.group_key,bound.student_key)!=('wecom',self.session['target_key']):
            raise ValueError('OUTBOX_TARGET_MISMATCH')
        if db.one("SELECT 1 FROM outbox WHERE binding_id=? AND state IN ('SENDING','SEND_UNKNOWN')",(row['binding_id'],)):
            raise ValueError('PRIOR_SEND_REQUIRES_RECONCILIATION')
        desktop.pin.update(outbox_id=outbox_id,binding_id=bound.binding_id,body_hash=bound.body_hash)
        Workflow(db,desktop=desktop)._validate(row)
        return row,bound

    def prepare_reply(self,outbox_id):
        if self.read_only_group:
            raise ValueError('READ_ONLY_GROUP_SESSION')
        if not self.allow_input:
            raise ValueError('INPUT_DISABLED')
        with self._desktop() as (desktop,pin), closing(Store(self.database)) as db:
            row,bound=self._bound_reply(db,desktop,pin,outbox_id)
            if row['state']!='PENDING':
                raise ValueError('ONLY_PENDING_REPLY_CAN_BE_PREPARED')
            _,frame=self._frame(desktop,pin)
            if not frame['editor_blank']:
                raise ValueError('EXISTING_DRAFT_REQUIRES_RECONCILIATION')
            # Persist possible draft effects before the first input.
            self._audit('prepare_reply','PREPARING',controls=['reply_editor'],outbox=outbox_id,
                        evidence={'body_hash':bound.body_hash})
            desktop._call('Click',loc=pin['compose_point'])
            desktop._call('Clipboard',mode='set',text=bound.body)
            desktop._call('Shortcut',shortcut='ctrl+v')
            desktop._call('Shortcut',shortcut='ctrl+a');desktop._call('Shortcut',shortcut='ctrl+c')
            if not same_clipboard_body(desktop._clipboard_text(),bound.body):
                raise ValueError('PREPARED_DRAFT_READBACK_MISMATCH')
            desktop._call('Shortcut',shortcut='right');self._frame(desktop,pin)
            self._audit('prepare_reply','PREPARED_VERIFIED',controls=['reply_editor'],outbox=outbox_id,
                        evidence={'body_hash':bound.body_hash,'question_version':row['question_version']})
        return {'status':'PREPARED_VERIFIED','outbox_id':outbox_id,'sent':False}

    def send_reply(self,outbox_id):
        if self.read_only_group:
            raise ValueError('READ_ONLY_GROUP_SESSION')
        if not self.allow_send or not self.allow_input:
            raise ValueError('SEND_DISABLED')
        pin=self._pin()
        # Workflow owns the same desktop mutex for the entire send/reconcile.
        with closing(Store(self.database)) as db:
            row=db.one('SELECT * FROM outbox WHERE id=?',(outbox_id,))
            if not row:raise ValueError('UNKNOWN_OUTBOX')
            bound=self._reply_bound(db,row)
            if row['purpose'] not in ('TEST_ANSWER','PROGRESS') or (bound.group_key,bound.student_key)!=('wecom',self.session['target_key']):
                raise ValueError('OUTBOX_TARGET_MISMATCH')
            if row['state']!='PENDING':
                return {'status':row['state'],'resubmitted':False,'outbox_id':outbox_id}
            events=db.all("SELECT details FROM audit WHERE event='WECOM_CONTROL_OPERATION' AND outbox_id=? ORDER BY id",(outbox_id,))
            prepared=[json.loads(r[0]) for r in events if json.loads(r[0]).get('action')=='prepare_reply']
            if not prepared or prepared[-1]['status']!='PREPARED_VERIFIED':
                raise ValueError('VERIFIED_PREPARED_REPLY_REQUIRED')
            if prepared[-1]['evidence']['body_hash']!=sha256(row['body'].encode()).hexdigest():
                raise ValueError('PREPARED_REPLY_CHANGED')
            with self.transport_factory() as transport:
                desktop=PinnedDesktop(transport,pin,self.root,resume_existing_draft=True)
                self._bound_reply(db,desktop,pin,outbox_id)
                state=Workflow(db,desktop=desktop).dispatch(outbox_id)
        self._audit('send_reply',state,controls=['reply_editor','send_button','outgoing_bubble','copy_menu'],outbox=outbox_id)
        return {'status':state,'outbox_id':outbox_id,'verified_delivery':state=='SENT_UI_CONFIRMED'}

    def verify_reply(self,outbox_id):
        """Read a previously verified receipt, never reconcile an unknown send.

        A historical same-body bubble is insufficient to prove a new submission.
        This command cannot change Outbox, completion or performance state.
        """
        if self.read_only_group:
            raise ValueError('READ_ONLY_GROUP_SESSION')
        self._require_input()
        with self._desktop() as (desktop,pin),closing(Store(self.database)) as db:
            row,bound=self._bound_reply(db,desktop,pin,outbox_id)
            if row['state']!='SENT_UI_CONFIRMED':
                raise ValueError('VERIFIED_HISTORICAL_REPLY_REQUIRED')
            if (not pin.get('copy_menu_verified') or
                    any(not pin.get(k) for k in ('receipt_point','copy_menu_point','copy_menu_box','copy_menu_hash'))):
                raise ValueError('RECEIPT_CONTROLS_NOT_REVIEWED')
            desktop._historical_readback=True
            result=desktop.reconcile(bound)
            status='HISTORICAL_TEXT_VERIFIED' if result.get('confirmed') else 'HISTORICAL_TEXT_UNCONFIRMED'
            directory=self.root/'data/private/wecom-native-receipts'
            directory.mkdir(parents=True,exist_ok=True)
            path=directory/(uuid4().hex+'.json')
            raw=encode({'outbox_id':outbox_id,'new_delivery':False,'result':result}).encode('utf-8')
            with path.open('xb') as output:output.write(raw)
            proof={'path':str(path),'sha256':sha256(raw).hexdigest()}
            self._audit('verify_reply',status,controls=['outgoing_bubble','copy_menu'],outbox=outbox_id,
                        evidence={'body_hash':bound.body_hash,'new_delivery':False,'proof':proof})
            return {'status':status,'outbox_id':outbox_id,'new_delivery':False,'outbox_changed':False,
                    'server_receipt':False,'recipient_read':False,'evidence':proof}

    def save_open_image(self,message_id):
        """Save the currently reviewed native preview through its real dialog."""
        recipe=self._message(message_id)
        save=recipe.get('save_preview') or {}
        if self.backend!='NATIVE' or recipe.get('kind')!='image' or save.get('reviewed') is not True:
            raise ValueError('IMAGE_SAVE_CONTROLS_NOT_REVIEWED')
        self._require_input()
        directory=self.database.parent/'attachments'
        if directory.resolve(strict=True)!=directory or not directory.is_dir():
            raise ValueError('ATTACHMENT_DIRECTORY_REDIRECTED')
        if not directory.is_relative_to(self.root/'data/private'):
            raise ValueError('SAVE_PATH_OUTSIDE_PRIVATE_ROOT')
        destination=directory/('native-'+uuid4().hex+'.jpg')
        # The business tool receives no filename, window handle or coordinates.
        with self._desktop() as (desktop,pin):
            transport=desktop.transport
            current=transport.foreground()
            if current['process']!='WXWork' or [current['width'],current['height'],current['handle']]!=save['window_geometry_handle']:
                raise ValueError('IMAGE_PREVIEW_WINDOW_CHANGED')
            transport.last_native=current
            record=desktop._call('Screenshot')
            self._checked_region(record,save['source_region'])
            self._checked_region(record,save['save_button'])
            self._audit('save_open_image','SAVE_INTENT',controls=['image_save','file_name','file_save'],
                        evidence={'message_id':message_id,'destination':str(destination)})
            desktop._call('Click',loc=save['save_button']['point'])
            result=subprocess.run(['powershell.exe','-NoProfile','-File',str(self.root/'tools/wecom_save_image.ps1'),
                '-MainHandle',str(pin['window_geometry_handle'][2]),'-PreviewHandle',str(current['handle']),
                '-Destination',str(destination)],capture_output=True,timeout=20,shell=False,
                creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            if result.returncode or not destination.is_file():
                raise ValueError('IMAGE_SAVE_RESULT_UNCONFIRMED')
            from PIL import Image
            with Image.open(destination) as image:image.verify()
            digest=sha256(destination.read_bytes()).hexdigest()
            if recipe.get('attachment_sha256') and digest!=recipe['attachment_sha256']:
                raise ValueError('SAVED_ORIGINAL_HASH_MISMATCH')
        self._audit('save_open_image','ORIGINAL_SAVED',controls=['image_save','file_name','file_save'],
                    evidence={'message_id':message_id,'path':str(destination),'sha256':digest})
        return {'status':'ORIGINAL_SAVED','message_id':message_id,'path':str(destination),
                'sha256':digest,'new_download_performed':True,'automatic_retry':False}

    def download_attachment(self,message_id):
        # Only already saved originals are returned. A native Save As recipe
        # will be added after that dialog's current UIA/fallback is reviewed.
        recipe=self._message(message_id)
        configured=self.database.parent/'attachments'
        allowed=configured.resolve(strict=True)
        if configured!=allowed:
            raise ValueError('ATTACHMENT_DIRECTORY_REDIRECTED')
        path=(allowed/recipe.get('attachment_name','')).resolve(strict=True)
        if not path.is_file() or not path.is_relative_to(allowed) or sha256(path.read_bytes()).hexdigest()!=recipe.get('attachment_sha256'):
            raise ValueError('VERIFIED_ORIGINAL_ATTACHMENT_UNAVAILABLE')
        self._audit('download_attachment','EXISTING_ORIGINAL_VERIFIED',controls=['image_save','file_name','file_save'])
        return {'status':'EXISTING_ORIGINAL_VERIFIED','message_id':message_id,'path':str(path),
                'sha256':recipe['attachment_sha256'],'new_download_performed':False}

    def call(self,operation,**arguments):
        try:
            if self.background_read and operation not in ('inspect_controls','observe_background','get_chat_state','list_chats','open_chat'):
                return {'status':'FOCUS_REQUIRED','reason':'OPERATION_REQUIRES_FOCUS_LEASE',
                        'focus_policy':'FOCUS_REQUIRED','automatic_retry':False}
            if operation not in {'inspect_controls','get_chat_state','list_chats','activate_window','open_chat','get_messages',
                                 'open_image','prepare_reply','send_reply','verify_reply','download_attachment','poll_messages','history_page','save_open_image','search_chat','scan_messages','observe_background'}:
                raise ValueError('OPERATION_OUTSIDE_ALLOWLIST')
            return getattr(self,operation)(**arguments)
        except Exception as exc:
            reason=str(exc) if isinstance(exc,(ValueError,PreflightFailure)) and re.fullmatch(r'[A-Z0-9_]+',str(exc)) else 'OPERATION_UNCONFIRMED'
            self._audit(operation,'UNAVAILABLE',evidence={'reason':reason})
            return {'status':'UNAVAILABLE','reason':reason,'operation':operation,'automatic_retry':False}
