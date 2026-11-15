"""Local ego-lite bridge. Own receipts, never fabricated Windows-MCP evidence."""
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import subprocess
from uuid import uuid4

from .browser_adapter import BrowserPaused,BrowserLoginRequired
from .locking import resource_lock


def ego_executable():
    found = shutil.which('ego-browser')
    candidate = Path(found) if found else Path.home() / '.local/share/ego/active_version_dir/ego-browser.exe'
    if not candidate.is_file():
        raise BrowserPaused('EGO_NOT_INSTALLED')
    return candidate.resolve()


def page_control_directory():
    # Shared by different request/evidence directories in this local installation.
    return Path.home() / '.local/share/answer-agent/ego-controls'


class EgoDeepSeek:
    """Use one existing managed space/page; no account, profile or WeCom access.

    This is a browser primitive, like PlaywrightDeepSeek. Its captured reply is
    still subject to business version, ANSWER and delivery checks by the caller.
    """
    def __init__(self, space_id, evidence_dir, *, page='p1', allowed_files=(), executable=None, space_name=None):
        if type(space_id) is not int or space_id < 1 or not re.fullmatch(r'p[1-9][0-9]*', page):
            raise ValueError('An existing ego space and page are required')
        self.space_id, self.page = space_id, page
        if space_name is not None and (not isinstance(space_name,str) or not space_name.strip() or len(space_name)>200):
            raise ValueError('Invalid ego space identity')
        self.space_name=space_name
        self.directory = Path(evidence_dir).resolve()
        self.allowed_files = frozenset(Path(p).resolve(strict=True) for p in allowed_files)
        self.executable = Path(executable).resolve() if executable else ego_executable()

    def prepare_unsubmitted_resume(self,request_id,request,*,replacement_space=None):
        """Arm one proven login-before-upload recovery, without submitting."""
        fingerprint=sha256(json.dumps(request,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        state_path=self.directory/(request_id+'.state.json')
        permit=self.directory/(request_id+'.preparation-resume.json')
        if permit.is_file() and replacement_space is None:
            saved=json.loads(permit.read_text(encoding='utf8'))
            return saved.get('fingerprint')==fingerprint
        if not state_path.is_file():return False
        raw=state_path.read_bytes();state=json.loads(raw)
        if (state.get('phase')!='PREPARING' or state.get('fingerprint')!=fingerprint
                or set(state)-{'phase','fingerprint','blocked_reason'}
                or state.get('blocked_reason') not in (None,'EGO_LOGIN_REQUIRED')):return False
        physical=page_control_directory()/f'space-{self.space_id}-{self.page}'
        owner=physical.with_suffix('.owner')
        with resource_lock(physical.with_suffix('.lock'),timeout=5),resource_lock(self.directory/(request_id+'.lock'),timeout=5):
            if state_path.read_bytes()!=raw or not owner.is_file() or owner.read_text(encoding='utf8')!=str(state_path):return False
            failures=[]
            for script in self.directory.glob('round-*.mjs'):
                match=re.search(r'await run\((\{.*\})\);\s*$',script.read_text(encoding='utf8'),re.S)
                if not match:continue
                try:payload=json.loads(match[1])
                except ValueError:continue
                if payload.get('fingerprint')!=fingerprint or payload.get('state_path')!=str(state_path):continue
                if {key:payload.get(key) for key in request}!=request or payload.get('capture_only') is not False:return False
                error=script.with_suffix('.stderr')
                if not error.is_file():return False
                text=error.read_text(encoding='utf8')
                if (text.splitlines()[0] not in ('Error: LOGIN_OR_SESSION_MISMATCH','Error: EGO_LOGIN_REQUIRED')
                        or 'nodejs process exited with code 1' not in text):return False
                failures.append(dict(script_path=str(script),script_sha256=sha256(script.read_bytes()).hexdigest(),
                    error_path=str(error),error_sha256=sha256(error.read_bytes()).hexdigest()))
            if len(failures)!=1:return False
            for item in request['files']:
                if sha256(Path(item['path']).read_bytes()).hexdigest()!=item['sha256']:return False
            probe=self.directory/('resume-observe-'+uuid4().hex+'.mjs')
            observed=probe.with_suffix('.observed.json');worker=Path(__file__).with_name('ego_deepseek.mjs').resolve()
            probe.write_text('const {observePreparationResume}=await import('+json.dumps(worker.as_uri())+');\n'
                +'await observePreparationResume('+json.dumps(dict(space_id=replacement_space or self.space_id,page=self.page,
                    output_path=str(observed),**({'original_space_id':self.space_id} if replacement_space else {})))+');\n',encoding='utf8')
            result=subprocess.run([str(self.executable),'nodejs','-e',"await import('"+probe.as_uri()+"')"],
                capture_output=True,timeout=25,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            probe.with_suffix('.stdout').write_bytes(result.stdout);probe.with_suffix('.stderr').write_bytes(result.stderr)
            if result.returncode or not observed.is_file():return False
            proof=json.loads(observed.read_text(encoding='utf8'))
            if proof.get('logged_in') is not True or proof.get('editor_empty') is not True:return False
            frozen=self.directory/(request_id+'.preparation-original.json')
            if frozen.is_file():
                if frozen.read_bytes()!=raw:raise ValueError('ORIGINAL_PREPARATION_CHANGED')
            else:
                with frozen.open('xb') as stream:stream.write(raw)
            saved=dict(fingerprint=fingerprint,original_state_path=str(frozen),original_state_sha256=sha256(raw).hexdigest(),
                terminal_failure=failures[0],observation_path=str(observed),observation_sha256=sha256(observed.read_bytes()).hexdigest(),maximum_resumes=1)
            if replacement_space:
                if proof.get('original_space_absent') is not True or proof.get('answers')!=0:return False
                return dict(saved,request=request,observation=proof)
            with permit.open('x',encoding='utf8') as stream:json.dump(saved,stream,ensure_ascii=False)
            return True

    def _consume_preparation_resume(self,request_id,fingerprint,state_path):
        permit=self.directory/(request_id+'.preparation-resume.json')
        if not permit.is_file():return False
        proof=json.loads(permit.read_text(encoding='utf8'));raw=state_path.read_bytes()
        if (proof.get('fingerprint')!=fingerprint or proof.get('maximum_resumes')!=1
                or sha256(raw).hexdigest()!=proof['original_state_sha256']
                or Path(proof['original_state_path']).read_bytes()!=raw
                or sha256(Path(proof['observation_path']).read_bytes()).hexdigest()!=proof['observation_sha256']):return False
        for key in ('script','error'):
            if sha256(Path(proof['terminal_failure'][key+'_path']).read_bytes()).hexdigest()!=proof['terminal_failure'][key+'_sha256']:return False
        used=self.directory/(request_id+'.preparation-resume-used.json')
        try:
            with used.open('x',encoding='utf8') as stream:json.dump(dict(fingerprint=fingerprint,permit_sha256=sha256(permit.read_bytes()).hexdigest()),stream)
        except FileExistsError:return False
        return True

    def structured_text(self,request_id):
        """Read the same completed answer's renderer source; never resubmit it."""
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',request_id):raise ValueError('Invalid saved request')
        state_path=self.directory/(request_id+'.state.json');output_path=self.directory/(request_id+'.answer.json')
        state=json.loads(state_path.read_text(encoding='utf8'));raw=output_path.read_bytes()
        if state.get('phase')!='CAPTURED' or sha256(raw).hexdigest()!=state.get('output_sha256'):
            raise BrowserPaused('ORIGINAL_CAPTURE_CHANGED')
        saved=json.loads(raw)
        if isinstance(saved.get('raw_markdown'),str):return saved['raw_markdown']
        structured=self.directory/(request_id+'.markdown-source.json')
        physical=page_control_directory()/f'space-{self.space_id}-{self.page}'
        with resource_lock(physical.with_suffix('.lock'),timeout=5):
            if not structured.is_file():
                for owner in physical.parent.glob(physical.name+'*.owner'):
                    prior=Path(owner.read_text(encoding='utf8'))
                    if json.loads(prior.read_text(encoding='utf8')).get('phase')!='CAPTURED':
                        raise BrowserPaused('EGO_PAGE_HAS_UNRESOLVED_REQUEST')
                worker=Path(__file__).with_name('ego_deepseek.mjs').resolve()
                script=self.directory/('round-'+uuid4().hex+'.mjs')
                request=dict(state_path=str(state_path),output_path=str(output_path),structured_path=str(structured))
                script.write_text('const {captureStructuredSource}=await import('+json.dumps(worker.as_uri())+');\n'
                    +'await captureStructuredSource('+json.dumps(request)+');\n',encoding='utf8')
                result=subprocess.run([str(self.executable),'nodejs','-e',"await import('"+script.as_uri()+"')"],
                    capture_output=True,timeout=30,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                script.with_suffix('.stdout').write_bytes(result.stdout);script.with_suffix('.stderr').write_bytes(result.stderr)
                if result.returncode:raise BrowserPaused('STRUCTURED_SOURCE_NOT_CAPTURED')
            proof=json.loads(structured.read_text(encoding='utf8'))
            if (proof.get('original_capture_sha256')!=state['output_sha256']
                    or proof.get('request_fingerprint')!=state['fingerprint'] or proof.get('session_url')!=saved['session_url']
                    or proof.get('input_performed') is not False or not isinstance(proof.get('text'),str)
                    or sha256(proof['text'].encode()).hexdigest()!=proof.get('text_sha256')):
                raise BrowserPaused('STRUCTURED_SOURCE_CHANGED')
            return proof['text']

    def submit(self, request_id, session_url, prompt, *, attachments=(), response_token=None,
               capture_only=False, timeout_ms=180_000, new_session=False):
        if (not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', request_id)
                or not isinstance(session_url, str)
                or type(new_session) is not bool
                or not (session_url == 'https://chat.deepseek.com/' if new_session else
                        re.fullmatch(r'https://chat\.deepseek\.com/a/chat/s/[A-Za-z0-9-]+', session_url))
                or response_token is not None and (not isinstance(response_token, str)
                    or not re.fullmatch(r'[A-Za-z0-9_-]{1,120}', response_token))
                or not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 100_000
                or type(timeout_ms) is not int or not 100 <= timeout_ms <= 300_000):
            raise ValueError('Invalid bounded DeepSeek request')
        files = []
        for value in attachments:
            p = Path(value).resolve(strict=True)
            if p not in self.allowed_files or not p.is_file() or p.stat().st_size > 20_000_000:
                raise BrowserPaused('ATTACHMENT_NOT_ALLOWED')
            files.append({'path': str(p), 'name': p.name, 'sha256': sha256(p.read_bytes()).hexdigest()})
        if len({f['name'] for f in files}) != len(files):
            raise BrowserPaused('ATTACHMENT_NAME_COLLISION')
        request = {'space_id': self.space_id, 'page': self.page, 'session_url': session_url,
                   'prompt': prompt, 'files': files, 'response_token': response_token}
        if self.space_name is not None:
            request['space_name']=self.space_name
        if new_session:
            request['new_session'] = True
        fingerprint = sha256(json.dumps(request, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        self.directory.mkdir(parents=True, exist_ok=True)
        state_path = self.directory / (request_id + '.state.json')
        output_path = self.directory / (request_id + '.answer.json')
        physical_control = page_control_directory() / f'space-{self.space_id}-{self.page}'
        control=physical_control
        if self.space_name is not None:
            control=control.with_name(control.name+'-'+sha256(self.space_name.encode()).hexdigest()[:16])
        owner_path = control.with_suffix('.owner')
        # Names identify a recreated space, but every caller still serializes
        # the same numeric page, including legacy callers without a name.
        with resource_lock(physical_control.with_suffix('.lock'), timeout=5), \
                resource_lock(self.directory / (request_id + '.lock'), timeout=5):
            # Old marker protocol is recovery-only; never create a new marked request.
            if response_token is not None and not state_path.exists():
                raise BrowserPaused('LEGACY_PROTOCOL_RECOVERY_ONLY')
            if state_path.exists():
                state = json.loads(state_path.read_text(encoding='utf-8'))
                if state.get('fingerprint') != fingerprint:
                    raise BrowserPaused('REQUEST_CHANGED')
                if state.get('phase') == 'CAPTURED':
                    raw = output_path.read_bytes()
                    if sha256(raw).hexdigest() != state.get('output_sha256'):
                        raise BrowserPaused('CAPTURE_CHANGED')
                    if owner_path.exists() and owner_path.read_text(encoding='utf-8') == str(state_path):
                        owner_path.unlink()
                    return json.loads(raw)
            for peer in physical_control.parent.glob(physical_control.name+'*.owner'):
                if not re.fullmatch(re.escape(physical_control.name)+r'(?:-[0-9a-f]{16})?\.owner',peer.name):continue
                if peer==owner_path:continue
                prior=Path(peer.read_text(encoding='utf-8'))
                phase=json.loads(prior.read_text(encoding='utf-8')).get('phase')
                if phase=='CAPTURED':continue
                if self.space_name and peer==physical_control.with_suffix('.owner') and phase=='PREPARING':
                    continue  # No submission intent; preserve the legacy journal.
                raise BrowserPaused('EGO_LEGACY_OUTCOME_REQUIRES_REVIEW' if peer==physical_control.with_suffix('.owner')
                                    else 'EGO_PAGE_HAS_UNRESOLVED_REQUEST')
            if state_path.exists():
                if not capture_only:
                    if state.get('phase')!='PREPARING' or not self._consume_preparation_resume(request_id,fingerprint,state_path):
                        raise BrowserPaused('PRIOR_ATTEMPT_REQUIRES_READONLY_CAPTURE')
                elif state.get('phase') not in ('SUBMISSION_INTENT', 'SUBMITTED'):
                    raise BrowserPaused('PREPARATION_INCOMPLETE_MANUAL_CHECK')
            elif capture_only:
                raise BrowserPaused('NO_PRIOR_ATTEMPT')
            else:
                if owner_path.exists() and owner_path.read_text(encoding='utf-8') != str(state_path):
                    raise BrowserPaused('EGO_PAGE_HAS_UNRESOLVED_REQUEST')
                state_path.write_text(json.dumps({'fingerprint': fingerprint, 'phase': 'PREPARING'}), encoding='utf-8')
            if owner_path.exists() and owner_path.read_text(encoding='utf-8') != str(state_path):
                raise BrowserPaused('EGO_PAGE_HAS_UNRESOLVED_REQUEST')
            owner_path.write_text(str(state_path), encoding='utf-8')
            request.update(fingerprint=fingerprint, state_path=str(state_path), output_path=str(output_path),
                           capture_only=capture_only, timeout_ms=timeout_ms)
            worker = Path(__file__).with_name('ego_deepseek.mjs').resolve()
            script = self.directory / ('round-' + uuid4().hex + '.mjs')
            script.write_text('const { run } = await import(' + json.dumps(worker.as_uri()) + ');\n'
                              + 'await run(' + json.dumps(request, ensure_ascii=False) + ');\n', encoding='utf-8')
            try:
                completed = subprocess.run([str(self.executable), 'nodejs', '-e',
                    "await import('" + script.as_uri() + "')"], capture_output=True,
                    timeout=timeout_ms / 1000 + 120, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            except (OSError, subprocess.TimeoutExpired):
                raise BrowserPaused('EGO_OUTCOME_UNKNOWN_USE_READONLY_CAPTURE') from None
            # CLI output may include private URLs or page data: private files only.
            script.with_suffix('.stdout').write_bytes(completed.stdout)
            script.with_suffix('.stderr').write_bytes(completed.stderr)
            state = json.loads(state_path.read_text(encoding='utf-8'))
            if completed.returncode or state.get('phase') != 'CAPTURED':
                if state.get('blocked_reason')=='EGO_LOGIN_REQUIRED':
                    raise BrowserLoginRequired('EGO_LOGIN_REQUIRED')
                raise BrowserPaused('EGO_NOT_CAPTURED_USE_READONLY_CAPTURE')
            raw = output_path.read_bytes()
            if sha256(raw).hexdigest() != state.get('output_sha256'):
                raise BrowserPaused('CAPTURE_CHANGED')
            owner_path.unlink(missing_ok=True)
            return json.loads(raw)
