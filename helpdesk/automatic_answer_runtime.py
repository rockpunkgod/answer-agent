"""Opt-in local execution of the existing reviewed-question queue.

Luna locates controls; the existing page, preparation and generation contracts
decide which actions are allowed. This runtime never sends WeCom messages.
"""
from contextlib import closing, contextmanager
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re
from threading import Event, Lock
import time
from types import SimpleNamespace

from . import luna_navigation
from .call_costs import RunMeter
from .locking import resource_lock
from .mcp_page_contract import (DeepSeekPage, DeepSeekNewChatPage, PageUnconfirmed,
                                snapshot_text, require_complete_tree, require_blank_conversation)
from .mcp_transport import MCPProcess
from .storage import Store, encode, now


class _AnswerConnection(MCPProcess):
    def __init__(self, runtime):
        super().__init__(bound_input_process='msedge')
        self.runtime = runtime
        self.held_lock = None

    def call(self, tool, args, **kwargs):
        # Share the existing desktop lock with delivery, but release it between
        # observations while DeepSeek is generating. Never hold a DB transaction.
        guard = resource_lock(self.runtime.workspace / 'data/windows-interactive-desktop.lock')
        guard.__enter__()
        try:
            self.runtime.require_running()
            return super().call(tool, args, **kwargs)
        except BaseException:
            if self.uncertain:
                self.held_lock = guard
                guard = None
                self.runtime.quarantine(self)
            raise
        finally:
            if guard is not None:
                guard.__exit__(None, None, None)


class AutomaticAnswerRuntime:
    def __init__(self, database, config=None, *, manifest=None, reference_config=None,
                 transport_factory=None, navigator=None, collector_config=None):
        value = (json.loads(Path(config).read_text(encoding='utf-8'))
                 if isinstance(config, (str, Path)) else deepcopy(config))
        value = {'enabled': False} if value is None else value
        self.configuration_sha256=sha256(Path(config).read_bytes()).hexdigest() if isinstance(config,(str,Path)) else None
        if (not isinstance(value, dict) or type(value.get('enabled')) is not bool
                or set(value) - {'enabled', 'display_index', 'new_chat_button', 'preparation_controls', 'max_generation_attempts', 'backend', 'space_id', 'page', 'ego_policy', 'allow_disabled_search', 'admit_confirmed_sources','resolve_personal_sources','resolve_wecom_sources','default_whole_material','source_task_ids','source_group_keys','teaching_manifests'}
                or type(value.get('allow_disabled_search', False)) is not bool
                or type(value.get('admit_confirmed_sources',False)) is not bool
                or type(value.get('resolve_personal_sources',False)) is not bool
                or type(value.get('resolve_wecom_sources',False)) is not bool):
            raise ValueError('Explicit local automatic answer configuration required')
        if type(value.get('default_whole_material', False)) is not bool:
            raise ValueError('Explicit whole-material policy must be boolean')
        if 'source_task_ids' in value and (not isinstance(value['source_task_ids'],list) or not value['source_task_ids']
                or len(value['source_task_ids'])>100 or any(not isinstance(v,str) or not re.fullmatch('[a-f0-9]{64}',v) for v in value['source_task_ids'])):
            raise ValueError('Explicit existing source-task scope required')
        if 'source_group_keys' in value and (not isinstance(value['source_group_keys'],list) or not value['source_group_keys']
                or any(not isinstance(v,str) or not re.fullmatch('name-group:[a-f0-9]{64}',v) for v in value['source_group_keys'])):
            raise ValueError('Explicit verified native source-group scope required')
        self.backend = value.get('backend','windows_mcp')
        if self.backend not in ('windows_mcp','ego_lite'):
            raise ValueError('Unknown automatic answer backend')
        self.enabled = value['enabled']
        self.database = Path(database)
        from .runtime_paths import workspace_root
        self.workspace = workspace_root()
        self.manifest, self.reference_config = manifest, reference_config
        self.config = value
        self.collector_config=deepcopy(collector_config)
        manifests=value.get('teaching_manifests',{})
        if not isinstance(manifests,dict):raise ValueError('Verified teaching route map required')
        self.route_manifest_sha256 = {}
        for kind,path in manifests.items():
            from .teaching_bundle import verify_bundle
            if verify_bundle(path,for_generation=True)['question_type']!=kind:
                raise ValueError('Teaching route map type mismatch')
            self.route_manifest_sha256[Path(path).resolve(strict=True)] = sha256(Path(path).read_bytes()).hexdigest()
        self.last_admission=None
        self.last_understanding=None
        if (value.get('resolve_personal_sources') or value.get('resolve_wecom_sources')) and not value.get('admit_confirmed_sources'):
            raise ValueError('Source understanding requires the existing confirmed-source queue')
        if value.get('admit_confirmed_sources'):
            settings=(collector_config or {}).get('collector',{})
            if (not self.enabled or self.backend!='ego_lite' or value.get('ego_policy')!='MATCH_THEN_TEACH'
                    or not isinstance(settings.get('database'),(str,Path)) or not str(settings['database']).strip()):
                raise ValueError('Automatic source admission requires an existing collector and two-stage ego runtime')
            Path(settings['database']).resolve(strict=True)
        self.max_generation_attempts = value.get('max_generation_attempts', 2)
        if type(self.max_generation_attempts) is not int or not 1 <= self.max_generation_attempts <= 2:
            raise ValueError('Generation attempts must be 1 or 2')
        self.transport_factory, self.navigator = transport_factory, navigator
        if navigator is not None and transport_factory is None:
            raise ValueError('Injected navigation requires a simulated transport')
        self.simulation = bool(transport_factory or navigator)
        self.pause_requested, self.lock = Event(), Lock()
        self.pending_process = None
        self.current_transport = None
        self.last_result = None
        self.error_type = None
        self.reconcile_on_tick = True
        if self.enabled and self.backend == 'ego_lite':
            from .ego_generation import EgoDeepSeekGenerator
            EgoDeepSeekGenerator(value.get('space_id'), self.workspace/'data/private/ego-generation', page=value.get('page','p1'),
                                 policy=value.get('ego_policy','DIRECT_ORIGINAL'))
            if transport_factory is not None or navigator is not None:
                raise ValueError('ego runtime does not use the desktop transport')
        if self.enabled and self.backend == 'windows_mcp':
            controls = value.get('preparation_controls')
            if (type(value.get('display_index')) is not int or value['display_index'] < 0
                    or not isinstance(controls, dict)
                    or controls.get('preparation_mode') != 'VERIFY_THEN_TEACH'
                    or 'display_index' in controls):
                raise ValueError('Automatic answers require a display and VERIFY_THEN_TEACH controls')
            name = value.get('new_chat_button')
            if (not isinstance(name, str) or not name.strip() or len(name) > 100
                    or any(c in name for c in ('\r', '\n', '"', '\x00'))):
                raise ValueError('A reviewed literal new-chat button name is required')
        if self.enabled:
            from .teaching_bundle import verify_bundle
            self.question_type=verify_bundle(manifest, for_generation=True)['question_type']
            self.manifest_sha256 = sha256(Path(manifest).read_bytes()).hexdigest()

    def require_running(self):
        if self.pause_requested.is_set() or self.pending_process is not None:
            raise ValueError('AUTOMATIC_ANSWER_PAUSED')
        with closing(Store(self.database.resolve(strict=True))) as store:
            stop = store.one("SELECT value FROM settings WHERE key='stop_requested'")
        if stop and stop[0] == 'true':
            raise ValueError('AUTOMATIC_ANSWER_PAUSED')

    def quarantine(self, process):
        self.pending_process = process
        self.pause_requested.set()
        self.error_type = 'NATIVE_CALL_UNCERTAIN'
        with closing(Store(self.database.resolve(strict=True))) as store:
            from .workflow import Workflow
            Workflow(store).set_stop(True)

    def control(self, action):
        if action == 'pause':
            self.pause_requested.set()
        elif action == 'resume':
            if self.pending_process is not None:
                child = self.pending_process._proc
                if child is not None and child.poll() is None:
                    raise ValueError('Answer native call still pending; wait before resuming')
                if self.pending_process.held_lock is not None:
                    self.pending_process.held_lock.__exit__(None, None, None)
                    self.pending_process.held_lock = None
                self.pending_process = None
            self.pause_requested.clear()
            self.reconcile_on_tick = True
        else:
            raise ValueError('Use pause or resume')

    def snapshot(self, store=None):
        stop = store.one("SELECT value FROM settings WHERE key='stop_requested'") if store else None
        return {'enabled': self.enabled, 'backend':self.backend, 'simulation': self.simulation,
                'configuration_sha256':self.configuration_sha256,
                'paused': self.pause_requested.is_set() or bool(stop and stop[0] == 'true'),
                'busy': self.lock.locked(),
                'last_result': self.last_result, 'error_type': self.error_type,
                'last_source_admission':self.last_admission,
                'last_source_understanding':self.last_understanding,
                'native_call_pending': bool(self.pending_process and self.pending_process._proc
                    and self.pending_process._proc.poll() is None),
                'live_validation': 'NOT_VERIFIED'}

    @contextmanager
    def _connection(self):
        if self.current_transport is not None:
            yield self.current_transport
            return
        connection = self.transport_factory() if self.transport_factory else _AnswerConnection(self)
        with connection as transport:
            if self.simulation and (isinstance(transport, MCPProcess) or getattr(transport, 'simulated', None) is not True):
                raise ValueError('Injected automatic answer transport must be explicitly simulated')
            yield transport

    def _course(self, task):
        # Source admission already binds the question type to its verified
        # manifest. A configured reading/cloze route need not use the default
        # intake manifest, but its path and startup hash must remain unchanged.
        path = Path(task['manifest_path']).resolve(strict=True)
        expected = (self.manifest_sha256 if path == Path(self.manifest).resolve(strict=True)
                    else self.route_manifest_sha256.get(path))
        if (expected is None or task['manifest_sha256'] != expected
                or sha256(path.read_bytes()).hexdigest() != expected):
            raise ValueError('AUTOMATIC_ANSWER_MANIFEST_CHANGED')

    def _observe(self, transport):
        return transport.call('Snapshot', {'use_dom': True, 'use_vision': False,
                                          'display': [self.config['display_index']]})

    def _page(self, observed, *, expected_url=None):
        text = snapshot_text(observed)
        require_complete_tree(observed)
        tree = text.split('UI Tree:', 1)
        if len(tree) != 2:
            raise PageUnconfirmed('NO_ACTIVE_TREE')
        first = re.search(r'window "([^\n]+)"', tree[1])
        urls = re.findall(r'文档 .*?\[value:"(https://chat\.deepseek\.com/[^"\n]*)"\]', tree[1])
        if (not first or not re.search(r'Microsoft\u200b? Edge', first[1]) or len(urls) != 1):
            raise PageUnconfirmed('DEEPSEEK_PAGE_NOT_UNIQUE')
        controls = re.findall(r'(?:按钮|编辑) "([^"\n]+)"', tree[1])
        if any(name in ('登录', '登录 / 注册', '登录/注册', 'Sign in', 'Log in')
               or re.search(r'验证码|安全验证|captcha', name, re.I) for name in controls):
            raise PageUnconfirmed('LOGIN_OR_VERIFICATION_REQUIRED')
        # The root is not a chat identity. Only the same durable creation
        # attempt can upload and submit its first real MATCH on a blank root.
        url = urls[0]
        if url == 'https://chat.deepseek.com/' and expected_url in (None, url):
            page = None
            self._region(text)
            DeepSeekNewChatPage(url, self.config['display_index']).stage_action(observed, 'probe')
        else:
            page = DeepSeekPage(url, self.config['display_index'])
            page.inspect(observed)
            if expected_url is not None and url != expected_url:
                raise PageUnconfirmed('CONVERSATION_MISMATCH')
        editors = re.findall(r'\((-?\d+),(-?\d+)\) 编辑 "给 DeepSeek 发送消息"([^\n]*)', tree[1])
        if len(editors) != 1 or '[value:' in editors[0][2] or '正在思考' in tree[1]:
            raise PageUnconfirmed('EDITOR_NOT_EMPTY_OR_AMBIGUOUS')
        return page, url, tree[1]

    def _region(self, text):
        return DeepSeekPage.display_region(SimpleNamespace(display_index=self.config['display_index']), text)

    def _point(self, text, point):
        point = list(map(int, point))
        left, top, right, bottom = self._region(text)
        if not (left <= point[0] < right and top <= point[1] < bottom):
            raise PageUnconfirmed('ACTION_OUTSIDE_SELECTED_DISPLAY')
        return point

    def _locate_and_click(self, transport, store, snapshot, attempt_id, *, new_chat=False, expected_url=None):
        before = self._observe(transport)
        page, url, tree = self._page(before, expected_url=expected_url)
        name = self.config['new_chat_button'] if new_chat else '给 DeepSeek 发送消息'
        role = '按钮' if new_chat else '编辑'
        pattern = r'\((-?\d+),(-?\d+)\) ' + role + ' "' + re.escape(name) + '"[^\n]*'
        points = re.findall(pattern, tree)
        if len(points) != 1:
            raise PageUnconfirmed('DEEPSEEK_CONTROL_NOT_UNIQUE')
        point = self._point(snapshot_text(before), points[0])
        screenshot = transport.call('Screenshot', {'display': [self.config['display_index']]})
        attempt = screenshot.get('attempt_id', '')
        if not isinstance(attempt, str) or not re.fullmatch('[0-9a-f]{32}', attempt):
            raise ValueError('LUNA_NATIVE_JOURNAL_REQUIRED')
        archive = (self.workspace / 'data/private/windows-mcp').resolve(strict=True)
        journal = json.loads((archive / ('attempt-' + attempt + '.json')).read_text(encoding='utf-8'))
        record_path = Path(journal['result_path']).resolve(strict=True)
        if not record_path.is_relative_to(archive) or json.loads(record_path.read_text(encoding='utf-8')) != screenshot:
            raise ValueError('LUNA_NATIVE_JOURNAL_CHANGED')
        luna_navigation._source(record_path, self.config['display_index'])
        if self.navigator is None and not luna_navigation.shutil.which('codex'):
            raise RuntimeError('LUNA_CODEX_NOT_INSTALLED')
        action = 'DEEPSEEK_NEW_CHAT' if new_chat else 'DEEPSEEK_COMPOSER'
        meter = RunMeter(store.path, snapshot['run_id'], injected=self.simulation)
        navigation_key = attempt_id + ':' + action
        call = meter.start('SCHEDULER', luna_navigation.MODEL, navigation_key, navigation_key)
        try:
            proposal = (self.navigator or luna_navigation.suggest)(record_path,
                'Locate only the visible DeepSeek ' + role + ' named "' + name + '". '
                'Do not inspect or judge the English question.', [action, 'STOP'],
                display_index=self.config['display_index'])
        except BaseException:
            meter.finish(call, 'UNKNOWN', 'luna-navigation-result-unconfirmed')
            raise
        meter.finish(call, 'CONFIRMED', 'luna-navigation-structured-result')
        meter.close('SCHEDULER', 'reviewed-queue-navigation')
        self.require_running()
        after = self._observe(transport)
        current, current_url, tree = self._page(after, expected_url=None if page is None else url)
        new_points = re.findall(pattern, tree)
        if (current_url != url or len(new_points) != 1 or self._point(snapshot_text(after), new_points[0]) != point
                or list(self._region(snapshot_text(after))) != proposal.get('display_region')
                or proposal.get('action') != action or proposal.get('loc') is None
                or len(proposal['loc']) != 2 or any(type(p) is not int for p in proposal['loc'])
                or any(abs(a - b) > 32 for a, b in zip(proposal['loc'], point))):
            raise PageUnconfirmed('LUNA_CONTROL_OR_LAYOUT_UNCONFIRMED')
        # The model's position never becomes the actual input target.
        from .mcp_generation import PreparedDeepSeekGenerator
        PreparedDeepSeekGenerator(None, '', '', store_path=store.path)._verify_current_input(snapshot)
        result = transport.call('Click', {'loc': point})
        if result.get('is_error') is True:
            raise PageUnconfirmed('DEEPSEEK_CLICK_UNCONFIRMED')
        return current_url

    def _session(self, *, store, task, snapshot, attempt_id):
        self._course(task)
        from .session_isolation import claim_deepseek_chat
        claim_deepseek_chat(snapshot, None, store_path=store.path, reserve=False)
        snapshot = self._matching_input(store, snapshot)
        with self._connection() as transport:
            previous = self._locate_and_click(transport, store, snapshot, attempt_id, new_chat=True)
            for index in range(3):
                self.require_running()
                observed = self._observe(transport)
                _, url, tree = self._page(observed)
                require_blank_conversation(tree)
                if url == 'https://chat.deepseek.com/':
                    from .question_matching import _binding
                    with store.transaction():
                        store.execute('INSERT INTO audit(run_id,event,details,created_at) VALUES(?,?,?,?)',
                            (snapshot['run_id'], 'LUNA_NEW_CHAT_OBSERVED', encode({
                                'attempt_id': attempt_id, 'state': 'BLANK_AWAITING_FIRST_REQUEST',
                                'binding': _binding(snapshot), 'display_index': self.config['display_index'],
                                'observation': observed, 'simulation': self.simulation}), now()))
                    queue = store.one('SELECT candidate_path FROM reviewed_question_queue WHERE task_id=?', (task['id'],))
                    result = self._prepare(store=store, task=task, snapshot=snapshot, attempt_id=attempt_id,
                                           session_url=None, candidate_path=Path(queue[0]))
                    return result['session_url']
                if url != previous and url != 'https://chat.deepseek.com/':
                    DeepSeekPage(url, self.config['display_index']).stage_action(observed, 'probe')
                    if store.one('SELECT session_id FROM deepseek_chats WHERE session_url=?', (url,)):
                        raise PageUnconfirmed('NEW_CHAT_ALREADY_OWNED')
                    with store.transaction():
                        store.execute('INSERT INTO audit(run_id,event,details,created_at) VALUES(?,?,?,?)',
                            (snapshot['run_id'], 'LUNA_NEW_CHAT_OBSERVED',
                             encode({'attempt_id': attempt_id, 'session_url': url, 'observation': observed,
                                     'simulation': self.simulation}), now()))
                    return url
                if index < 2:
                    time.sleep(1)
        # No synthetic UUID or placeholder prompt to manufacture a URL.
        raise PageUnconfirmed('NEW_CHAT_EXACT_URL_UNCONFIRMED')

    def _matching_input(self, store, snapshot):
        from .question_matching import prepare_input
        from .reference_lookup import LookupConfig, ReferenceLookup
        lookup = None if snapshot.get('intent') == 'FOLLOWUP' else ReferenceLookup(LookupConfig.load(
            self.reference_config or self.workspace / 'config/reference-lookup.example.toml'))
        return prepare_input(store, snapshot['run_id'], lookup,
                             allow_disabled_search=self.config.get('allow_disabled_search', False))

    def _prepare(self, *, store, task, snapshot, attempt_id, session_url, candidate_path):
        self._course(task)
        from .mcp_preparation import DeepSeekSessionPreparer
        snapshot = self._matching_input(store, snapshot)
        controls = dict(self.config['preparation_controls'], display_index=self.config['display_index'])
        with self._connection() as transport:
            self._locate_and_click(transport, store, snapshot, attempt_id,
                                   expected_url=session_url or 'https://chat.deepseek.com/')
            return DeepSeekSessionPreparer(transport, snapshot, session_url, candidate_path,
                                           controls, store_path=store.path).run()

    def _generate(self, *, store, task, snapshot, attempt_id):
        self._course(task)
        from tools.run_prepared_deepseek import run_existing
        owned = store.one('SELECT session_url FROM deepseek_chats WHERE session_id=?', (snapshot['session_id'],))
        if owned is None:
            raise ValueError('QUEUE_CHAT_OWNERSHIP_MISSING')
        with self._connection() as transport:
            self._locate_and_click(transport, store, snapshot, attempt_id, expected_url=owned[0])
            # run_existing owns its context manager. Reuse the already guarded
            # connection without entering or closing its native process twice.
            from contextlib import nullcontext
            return run_existing(store, snapshot['run_id'], task['preparation_path'], task['manifest_path'],
                evidence_dir=task['evidence_dir'], transport_factory=lambda: nullcontext(transport),
                max_attempts=self.max_generation_attempts)

    def _generate_ego(self, *, store, task, snapshot, attempt_id):
        self.require_running()
        from .ego_generation import run_existing
        browser=snapshot['ego_browser']
        return run_existing(store,snapshot['run_id'],browser['space_id'],task['evidence_dir'],
                            page=browser['page'])

    def _match_ego(self, *, store, task, snapshot, attempt_id):
        self.require_running()
        from .ego_generation import EgoDeepSeekGenerator
        snapshot = self._matching_input(store, snapshot)
        browser=snapshot['ego_browser']
        return EgoDeepSeekGenerator(browser['space_id'], task['evidence_dir'],
            page=browser['page'], policy='MATCH_THEN_TEACH').match(snapshot)

    def _execute_ready(self, store, queued):
        from .reviewed_question_queue import advance, get, _phase
        task_id = queued['task_id']
        # Recover persisted facts and validate source BEFORE opening the desktop.
        queued = advance(store, task_id)
        if queued['phase']=='DONE':
            return queued
        if self.backend == 'ego_lite':
            if queued['phase'] in ('GENERATED','NEEDS_ATTENTION','EXECUTION_UNCERTAIN'):
                return queued
            row=store.one('SELECT input_json FROM runs WHERE id=?',(queued['run_id'],))
            frozen=json.loads(row[0])
            if (frozen.get('generation_adapter') != 'EGO_LITE_DEEPSEEK'
                    or frozen.get('ego_policy') != self.config.get('ego_policy','DIRECT_ORIGINAL')):
                _phase(store,task_id,'NEEDS_ATTENTION',reason='AUTOMATIC_ANSWER_BACKEND_CHANGED')
                return get(store,task_id)
            self.require_running()
            self._course(dict(store.one('SELECT * FROM operator_tasks WHERE id=?',(task_id,))))
            return advance(store,task_id,executor='LUNA',generator=self._generate_ego,matcher=self._match_ego)
        if queued['phase'] == 'READY_FOR_GENERATION':
            _phase(store,task_id,'NEEDS_ATTENTION',reason='AUTOMATIC_ANSWER_BACKEND_CHANGED')
            return get(store,task_id)
        stages = {'WAITING_DESKTOP_EXECUTOR': 'SESSION_CREATION', 'READY_FOR_PREPARATION': 'PREPARATION',
                  'ATTACHMENTS_READY': 'GENERATION'}
        stage = stages.get(queued['phase'])
        if stage is None:
            return queued
        task = dict(store.one('SELECT * FROM operator_tasks WHERE id=?', (task_id,)))
        try:
            self._course(task)
        except ValueError:
            _phase(store, task_id, 'NEEDS_ATTENTION', reason='AUTOMATIC_ANSWER_MANIFEST_CHANGED')
            return get(store, task_id)
        waits = [json.loads(row[0]) for row in store.all(
            "SELECT details FROM audit WHERE run_id=? AND event='ANSWER_PAGE_PREFLIGHT'", (queued['run_id'],))]
        failures = sum(item['stage'] == stage and item['state'] != 'READY' for item in waits)
        if failures >= 3:
            _phase(store, task_id, 'NEEDS_ATTENTION', reason='PAGE_WAIT_LIMIT_REACHED')
            return get(store, task_id)
        owned = store.one('SELECT c.session_url FROM deepseek_chats c JOIN runs r ON r.session_id=c.session_id WHERE r.id=?',
                          (queued['run_id'],))
        details = {'task_id': task_id, 'stage': stage, 'state': 'STARTED', 'simulation': self.simulation}
        with store.transaction():
            identifier = store.execute('INSERT INTO audit(run_id,event,details,created_at) VALUES(?,?,?,?)',
                (queued['run_id'], 'ANSWER_PAGE_PREFLIGHT', encode(details), now())).lastrowid
        try:
            with self._connection() as transport:
                self._page(self._observe(transport), expected_url=owned[0] if owned else None)
                details['state'] = 'READY'
                with store.transaction():
                    store.execute('UPDATE audit SET details=? WHERE id=?', (encode(details), identifier))
                self.current_transport = transport
                try:
                    return advance(store, task_id, executor='LUNA', session_creator=self._session,
                                   preparer=self._prepare, generator=self._generate)
                finally:
                    self.current_transport = None
        except Exception as exc:
            if details['state'] == 'READY':
                # Execution has its own durable attempt. Never downgrade its
                # uncertainty to a safely retryable preflight failure.
                raise
            details.update(state='UNAVAILABLE', error_type=type(exc).__name__)
            with store.transaction():
                store.execute('UPDATE audit SET details=? WHERE id=?', (encode(details), identifier))
            verification = isinstance(exc, PageUnconfirmed) and str(exc) == 'LOGIN_OR_VERIFICATION_REQUIRED'
            if verification:
                self.pause_requested.set()
                from .workflow import Workflow
                Workflow(store).set_stop(True)
            _phase(store, task_id, 'NEEDS_ATTENTION' if failures == 2 or self.pending_process or verification else 'WAITING_FOR_PAGE',
                   reason='LOGIN_OR_VERIFICATION_REQUIRED' if verification else
                          'PAGE_WAIT_LIMIT_REACHED' if failures == 2 else 'PAGE_NOT_READY')
            return get(store, task_id)

    def _admit_confirmed_sources(self,store):
        """Existing semantic decisions only; no inference, GUI or external calls."""
        if not self.config.get('admit_confirmed_sources'):return
        from .collector_storage import CollectorStore
        from .semantic_decisions import CONFIRMED
        from .source_question_tasks import SourceQuestionTasks
        settings=self.collector_config['collector']
        collector=CollectorStore.__new__(CollectorStore)
        collector.path=str(Path(settings['database']).resolve(strict=True))
        kinds=list(self.config.get('teaching_manifests') or {self.question_type:self.manifest})
        rows=store.all('''SELECT a.details FROM audit a WHERE a.event=?
            AND json_extract(a.details,'$.question_type') IN ('''+','.join('?' for _ in kinds)+''') AND NOT EXISTS (
              SELECT 1 FROM audit b WHERE b.event IN ('SOURCE_AUTO_ADMITTED','SOURCE_AUTO_ADMISSION_BLOCKED')
              AND json_extract(b.details,'$.decision_id')=json_extract(a.details,'$.decision_id'))
            ORDER BY a.rowid LIMIT 10''',(CONFIRMED,*kinds))
        for row in rows:
            self.require_running()
            decision=json.loads(row[0])
            if self.config.get('source_group_keys') is not None:
                from .native_group_scope import task_in_scope
                if not task_in_scope(store,self.config,decision.get('collector_task_id')):continue
            if self.config.get('source_task_ids') is not None:
                if decision.get('collector_task_id') not in self.config['source_task_ids']:continue
            try:
                task=SourceQuestionTasks(store).admit_confirmed_semantic(collector,decision['decision_id'],
                    self.config.get('teaching_manifests',{}).get(decision['question_type'],self.manifest),ego_space=self.config['space_id'],ego_page=self.config.get('page','p1'),
                    self_sender_ids=settings.get('self_sender_ids',()),
                    teacher_sender_ids=settings.get('teacher_sender_ids',()))
                result={'decision_id':decision['decision_id'],'task_id':task['id'],
                        'phase':task['auto_queue']['phase'],'human_review_performed':False}
                event='SOURCE_AUTO_ADMITTED'
            except (ValueError,OSError) as error:
                code=str(error)
                result={'decision_id':decision['decision_id'],'phase':'NEEDS_ATTENTION',
                        'error_type':type(error).__name__,'automatic_retry':False,
                        'reason':code if re.fullmatch(r'[A-Z][A-Z0-9_]{1,100}',code) else 'SOURCE_ADMISSION_CHECK_FAILED'}
                event='SOURCE_AUTO_ADMISSION_BLOCKED'
            with store.transaction():
                store.execute('INSERT INTO audit(event,details,created_at) VALUES(?,?,?)',
                              (event,encode(result),now()))
            self.last_admission=result

    def tick(self):
        if not self.enabled:
            return {'state': 'DISABLED'}
        if not self.lock.acquire(blocking=False):
            return {'state': 'EXECUTOR_BUSY'}
        try:
            self.require_running()
            from .reviewed_question_queue import list_queue, advance
            with closing(Store(self.database.resolve(strict=True))) as store:
                self._admit_confirmed_sources(store)
                eligible = {row[0] for row in store.all('SELECT id FROM operator_tasks WHERE label=?',
                    ('SOURCE_MESSAGE',))} if not self.simulation and store.one(
                        "SELECT name FROM sqlite_master WHERE name='operator_tasks'") else None
                if eligible is not None and self.config.get('source_task_ids') is not None:
                    from .source_question_tasks import draft_link
                    eligible={key for key in eligible if (link:=draft_link(store,
                        store.one('SELECT draft_id FROM operator_tasks WHERE id=?',(key,))[0]))
                        and link['collector_task_id'] in self.config['source_task_ids']}
                if eligible is not None and self.config.get('source_group_keys') is not None:
                    from .source_question_tasks import draft_link
                    from .native_group_scope import task_in_scope
                    eligible={key for key in eligible if (link:=draft_link(store,
                        store.one('SELECT draft_id FROM operator_tasks WHERE id=?',(key,))[0]))
                        and task_in_scope(store,self.config,link['collector_task_id'])}
                queues = list_queue(store,task_ids=eligible,include_completed=False)
                if self.backend=='ego_lite' and self.max_generation_attempts>=2:
                    from .reviewed_question_queue import prepare_queued_revision
                    for queued in queues:
                        if (eligible is not None and queued['task_id'] not in eligible) or queued['phase']!='NEEDS_ATTENTION':continue
                        rejected=store.one('SELECT state,error,input_json FROM runs WHERE id=?',(queued['run_id'],))
                        if (rejected and rejected['state']=='REJECTED' and rejected['error']=='ANSWER_DRAFT_CHECK_REQUIRES_REVIEW'
                                and not json.loads(rejected['input_json']).get('ego_revision')):
                            self.require_running()
                            prepare_queued_revision(store,queued['task_id'])
                    queues=list_queue(store,task_ids=eligible,include_completed=False)
                if self.backend == 'ego_lite' and self.reconcile_on_tick:
                    self.reconcile_on_tick = False
                    for queued in queues:
                        if queued['phase'] == 'EXECUTION_UNCERTAIN' and (eligible is None or queued['task_id'] in eligible):
                            recovered = advance(store, queued['task_id'])
                            if recovered['phase'] == 'GENERATED':
                                self.last_result = dict(task_id=queued['task_id'], state='GENERATED', reason=None)
                                self.error_type = None
                                return self.last_result
                    queues = list_queue(store,task_ids=eligible,include_completed=False)
                candidates = [q for q in queues if (eligible is None or q['task_id'] in eligible) and q['phase'] in (
                    'WAITING_DESKTOP_EXECUTOR', 'READY_FOR_PREPARATION', 'ATTACHMENTS_READY', 'WAITING_FOR_PAGE',
                    'SESSION_CREATION_STARTED', 'PREPARATION_STARTED', 'GENERATION_STARTED', 'READY_FOR_GENERATION',
                    'READY_FOR_MATCHING', 'MATCHING_STARTED')]
                if not candidates:
                    if self.config.get('resolve_personal_sources') or self.config.get('resolve_wecom_sources'):
                        from .personal_answer_intake import resolve_next
                        self.last_understanding=resolve_next(store,self.collector_config,self.config,
                            self.question_type,self.workspace,self.require_running) or self.last_understanding
                        self._admit_confirmed_sources(store)
                    return {'state': 'IDLE'}
                task_id = candidates[0]['task_id']
                # Production only executes tasks admitted from real source
                # review. Injected anonymous fixtures remain marked simulation.
                task = store.one('SELECT label FROM operator_tasks WHERE id=?', (task_id,))
                if not self.simulation and (task is None or task['label'] != 'SOURCE_MESSAGE'):
                    raise ValueError('AUTOMATIC_ANSWER_REQUIRES_SOURCE_MESSAGE')
                outcome = self._execute_ready(store, candidates[0])
                self.last_result = {'task_id': task_id, 'state': outcome['phase'], 'reason': outcome['last_error']}
                self.error_type = None if self.pending_process is None else 'NATIVE_CALL_UNCERTAIN'
                if (outcome.get('last_error') or '').endswith(':BrowserLoginRequired'):
                    self.pause_requested.set()
                    self.error_type='DEEPSEEK_LOGIN_REQUIRED'
                return self.last_result
        finally:
            self.lock.release()
