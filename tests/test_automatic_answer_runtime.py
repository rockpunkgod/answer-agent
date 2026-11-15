"""Anonymous synthetic page/queue tests; no model, account or real desktop."""
from contextlib import nullcontext, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
from pathlib import Path
from threading import Event
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from PIL import Image
from helpdesk import luna_navigation
from helpdesk.automatic_answer_runtime import AutomaticAnswerRuntime, _AnswerConnection
from helpdesk.call_costs import task_cost
from helpdesk.locking import resource_lock
from helpdesk.mcp_transport import MCPProcess
from helpdesk.reviewed_question_queue import advance, enqueue, get
from helpdesk.session_isolation import claim_deepseek_chat
from helpdesk.storage import Store
from helpdesk.workflow import Workflow
from tests import test_question_matching as fixtures
from tests.test_mcp_preparation import URL


META = 'Selected Displays: 0\nScreenshot Region: (0,0,100,100)\n0:DISPLAY1 (0,0,100,100)\n'


class SyntheticDesktop(fixtures.TwoStageDesktop):
    simulated = True
    def __init__(self, root, snapshot, *, blank_new=False):
        super().__init__(snapshot)
        self.root = root
        self.url = 'https://chat.deepseek.com/a/chat/s/old-fixture'
        self.blank_new, self.moved = blank_new, False
        self.url_after_submit = None
        self.archive = root / 'data/private/windows-mcp'
        self.archive.mkdir(parents=True)
        self.screen = self.archive / 'SYNTHETIC-screen.png'
        Image.new('RGB', (100, 100), 'white').save(self.screen)

    def call(self, tool, args):
        if tool == 'Screenshot':
            self.calls.append((tool, args))
            identifier = uuid4().hex
            record = {'tool': tool, 'is_error': False, 'attempt_id': identifier,
                'content': [{'type': 'text', 'text': META}, {'type': 'image', 'path': str(self.screen)}]}
            path = self.archive / (identifier + '.json')
            path.write_text(json.dumps(record), encoding='utf-8')
            (self.archive / ('attempt-' + identifier + '.json')).write_text(json.dumps({
                'tool': tool, 'status': 'TOOL_RETURNED', 'attempt_id': identifier,
                'result_path': str(path), 'started_at': datetime.now(timezone.utc).isoformat()}), encoding='utf-8')
            return record
        if tool == 'Click' and not self.picker and args['loc'] in ([8, 9], [11, 12]):
            self.calls.append((tool, args))
            if args['loc'] == [11, 12]:
                self.url = 'https://chat.deepseek.com/' if self.blank_new else URL
            return {'is_error': False}
        result = super().call(tool, args)
        if tool == 'Shortcut' and args.get('shortcut') == 'enter' and self.url_after_submit:
            self.url = self.url_after_submit
        if tool == 'Snapshot':
            result['content'][0]['text'] = META + result['content'][0]['text'].replace(URL, self.url)
            if not self.picker:
                result['content'][0]['text'] += '\n    └── (11,12) 按钮 "开启新对话"\n'
                if self.submitted:
                    result['content'][0]['text'] += '\n    └── 组 "' + self.prompt + '"\n'
                if self.moved:
                    result['content'][0]['text'] = result['content'][0]['text'].replace('(11,12)', '(21,12)')
        return result


class FrozenBrowserDispatchTests(unittest.TestCase):
    def test_updated_default_space_does_not_redirect_frozen_requests(self):
        runtime=AutomaticAnswerRuntime.__new__(AutomaticAnswerRuntime)
        runtime.require_running=Mock();runtime.config={'space_id':12,'page':'p2'}
        snapshot={'run_id':'original-run','ego_browser':{'space_id':11,'page':'p1'}}
        runtime._matching_input=Mock(return_value=snapshot)
        task={'evidence_dir':'original-evidence'};store=Mock()
        with patch('helpdesk.ego_generation.run_existing') as generate:
            runtime._generate_ego(store=store,task=task,snapshot=snapshot,attempt_id='original')
            generate.assert_called_once_with(store,'original-run',11,'original-evidence',page='p1')
        with patch('helpdesk.ego_generation.EgoDeepSeekGenerator') as matcher:
            runtime._match_ego(store=store,task=task,snapshot=snapshot,attempt_id='original')
            matcher.assert_called_once_with(11,'original-evidence',page='p1',policy='MATCH_THEN_TEACH')


class CourseRouteTests(unittest.TestCase):
    def test_verified_nondefault_route_is_accepted_without_replacing_default(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            default, reading = root/'default.json', root/'reading.json'
            default.write_bytes(b'default'); reading.write_bytes(b'reading')
            runtime = AutomaticAnswerRuntime.__new__(AutomaticAnswerRuntime)
            runtime.manifest = default
            runtime.manifest_sha256 = sha256(default.read_bytes()).hexdigest()
            digest = sha256(reading.read_bytes()).hexdigest()
            runtime.route_manifest_sha256 = {reading.resolve(): digest}
            task = {'manifest_path': str(reading), 'manifest_sha256': digest}
            runtime._course(task)
            self.assertEqual(runtime.manifest, default)
            # Identical bytes at an unconfigured location do not grant a route.
            copied = root/'unconfigured.json'; copied.write_bytes(reading.read_bytes())
            with self.assertRaisesRegex(ValueError, 'MANIFEST_CHANGED'):
                runtime._course({**task, 'manifest_path': str(copied)})
            # Neither a changed task binding nor changed course bytes pass.
            with self.assertRaisesRegex(ValueError, 'MANIFEST_CHANGED'):
                runtime._course({**task, 'manifest_sha256': '0'*64})
            reading.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'MANIFEST_CHANGED'):
                runtime._course(task)


class AutomaticAnswerTests(unittest.TestCase):
    def setUp(self):
        fixtures.TwoStageIntegrationTests.setUp(self)
        self.desktop = SyntheticDesktop(self.base, self.snapshot)
        self.config = {'enabled': True, 'display_index': 0, 'new_chat_button': '开启新对话',
                       'preparation_controls': self.controls}
        self.navigator = Mock(side_effect=self.proposal)
        self.root_patch = patch.object(luna_navigation, 'ROOT', self.base)
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)
        self.queued = enqueue(self.db, self.task['id'], self.manifest)
        self.runtime = self.make_runtime()

    def proposal(self, record, instruction, actions, *, display_index):
        return {'action': actions[0], 'loc': [11, 12] if actions[0] == 'DEEPSEEK_NEW_CHAT' else [8, 9],
                'display_region': [0, 0, 100, 100], 'display_index': display_index}

    def make_runtime(self):
        runtime = AutomaticAnswerRuntime(self.db.path, self.config, manifest=self.manifest,
            reference_config=Path(__file__).resolve().parents[1] / 'config/reference-lookup.example.toml',
            transport_factory=lambda: nullcontext(self.desktop), navigator=self.navigator)
        runtime.workspace = self.base
        return runtime

    def clicks(self):
        return [args['loc'] for tool, args in self.desktop.calls if tool == 'Click']

    def test_idle_polling_never_opens_browser_or_invokes_navigation_model(self):
        empty=self.base/'idle-business.db';Store(empty).close()
        browser=Mock(side_effect=AssertionError('idle polling must not open a browser'))
        navigator=Mock(side_effect=AssertionError('idle polling must not invoke a model'))
        runtime=AutomaticAnswerRuntime(empty,self.config,manifest=self.manifest,
            reference_config=Path(__file__).resolve().parents[1]/'config/reference-lookup.example.toml',
            transport_factory=browser,navigator=navigator)
        for _ in range(10):self.assertEqual(runtime.tick()['state'],'IDLE')
        browser.assert_not_called();navigator.assert_not_called()

    def test_existing_queue_runs_two_stages_once_and_keeps_draft_undelivered(self):
        self.assertEqual(self.runtime.tick()['state'], 'READY_FOR_PREPARATION')
        self.assertEqual(self.runtime.tick()['state'], 'ATTACHMENTS_READY')
        self.assertEqual(self.runtime.tick()['state'], 'GENERATED')
        with patch('helpdesk.reviewed_question_queue._generated_outbox',side_effect=AssertionError('completed generation is not scheduled again')):
            self.assertEqual(self.runtime.tick()['state'], 'IDLE')
        self.assertEqual(self.navigator.call_count, 3)
        self.assertEqual(len(self.desktop.submission_uploads), 2)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM runs')[0], 1)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM outbox WHERE purpose='ANSWER'")[0], 1)
        self.assertEqual(self.db.one("SELECT state FROM outbox WHERE purpose='ANSWER'")[0], 'PENDING')
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM performance_units')[0], 0)
        self.assertEqual([a['state'] for a in get(self.db, self.task['id'])['attempts']], ['SUCCEEDED'] * 3)
        usage = task_cost(self.db, self.task['run_id'])
        self.assertEqual(usage['call_attempts']['SCHEDULER'], 3)
        self.assertEqual(usage['call_attempts']['DEEPSEEK_MATCH'], 1)
        self.assertEqual(usage['call_attempts']['DEEPSEEK_TEACH'], 1)
        self.assertTrue(usage['injected_evidence'])
        self.assertIsNone(usage['total_cny'])
        restarted = self.make_runtime()
        self.assertEqual(restarted.tick()['state'], 'IDLE')
        self.assertEqual(self.navigator.call_count, 3)

    def test_existing_owned_session_goes_directly_to_preparation(self):
        claim_deepseek_chat(self.snapshot, URL)
        self.desktop.url = URL
        self.assertEqual(self.runtime.tick()['state'], 'ATTACHMENTS_READY')
        self.assertNotIn([11, 12], self.clicks())
        self.assertEqual(self.navigator.call_args.args[2][0], 'DEEPSEEK_COMPOSER')

    def capture_before_finish(self):
        self.assertEqual(self.runtime.tick()['state'], 'READY_FOR_PREPARATION')
        self.assertEqual(self.runtime.tick()['state'], 'ATTACHMENTS_READY')
        with patch.object(Workflow, 'finish', side_effect=SystemExit('SYNTHETIC crash before run finish')):
            with self.assertRaises(SystemExit):
                self.runtime.tick()
        attempt = Path(self.task['evidence_dir']) / (self.task['run_id'] + '.json')
        self.assertEqual(json.loads(attempt.read_text(encoding='utf-8'))['status'], 'FINAL_OUTPUT_CAPTURED')
        self.assertEqual(self.db.one('SELECT state FROM runs')[0], 'RUNNING')
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM answers')[0], 0)
        self.assertEqual(get(self.db, self.task['id'])['attempts'][-1]['state'], 'STARTED')
        return attempt

    @contextmanager
    def first_teaching_output_invalid(self, on_invalid=None):
        original = self.desktop.call
        submitted = []
        def response(tool, arguments):
            observed = original(tool, arguments)
            if tool == 'Shortcut' and arguments.get('shortcut') == 'enter' and 'BEGIN_answer_run_' in self.desktop.prompt:
                submitted.append(self.desktop.prompt)
            if tool == 'Snapshot' and self.desktop.submitted and not self.desktop.picker and submitted:
                tree = observed['content'][0]['text']
                if len(submitted) == 1:
                    tree = tree.replace('SYNTHETIC ANSWER。选A。', '')
                    if on_invalid:
                        on_invalid()
                else:
                    token = re.search(r'BEGIN_([A-Za-z0-9_]+)', submitted[-1])[1]
                    base = 'answer_run_' + self.task['run_id']
                    tree = tree.replace('text "BEGIN_' + base + '"', 'text "BEGIN_' + token + '"')
                    tree = tree.replace('text "END_' + base + '"', 'text "END_' + token + '"')
                observed['content'][0]['text'] = tree
            return observed
        with patch.object(self.desktop, 'call', side_effect=response):
            yield submitted

    def test_completed_output_retry_recovers_same_run_and_keeps_call_history(self):
        with self.first_teaching_output_invalid() as submitted:
            capture_path = self.capture_before_finish()
        self.assertEqual(len(submitted), 2)
        calls, navigation = len(self.desktop.calls), self.navigator.call_count
        self.db.close()
        self.db = Store(self.base / 'business.db')
        self.addCleanup(self.db.close)
        from helpdesk.operator_tasks import OperatorTasks
        self.tasks = OperatorTasks(self.db)
        # Altering a failed attempt is also evidence corruption; the final
        # successful page cannot erase or replace the earlier call history.
        failed_path = Path(json.loads(capture_path.read_bytes())['failed_outputs'][0]['evidence'])
        saved_failure = failed_path.read_bytes()
        failed_path.write_bytes(saved_failure + b' ')
        self.assertEqual(advance(self.db, self.task['id'])['phase'], 'NEEDS_ATTENTION')
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM answers')[0], 0)
        failed_path.write_bytes(saved_failure)
        with patch('tools.run_prepared_deepseek.MCPProcess', side_effect=AssertionError('Recovery must not open desktop')):
            self.assertEqual(advance(self.db, self.task['id'])['phase'], 'GENERATED')
        self.assertEqual((len(self.desktop.calls), self.navigator.call_count), (calls, navigation))
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM runs')[0], 1)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM answers')[0], 1)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM outbox WHERE purpose='ANSWER'")[0], 1)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM delivery_checks')[0], 0)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM performance_units')[0], 0)
        usage = task_cost(self.db, self.task['run_id'])
        self.assertEqual((usage['call_attempts']['DEEPSEEK_MATCH'], usage['call_attempts']['DEEPSEEK_TEACH']), (1, 2))
        self.assertEqual(usage['retry_calls'], 1)
        self.assertIsNone(usage['total_cny'])
        self.assertEqual(len(self.desktop.uploaded), len(set(self.desktop.uploaded)))
        payload = self.tasks.get_draft(self.task['draft_id'])['payload'] | {'request_text': 'SYNTHETIC followup 为什么不选B？'}
        draft = self.tasks.create_draft(payload, parent_task_id=self.task['id'], intent='FOLLOWUP')
        follow = self.tasks.review(draft['id'], expected_revision=draft['revision'], reviewer='SYNTHETIC REVIEWER',
                                  source_evidence='SYNTHETIC followup; no real student or delivery')
        directory = self.base / follow['id']
        follow = self.tasks.freeze(follow['id'], teaching_manifest=self.manifest,
                                  preparation_path=directory / 'prepared.json', evidence_dir=directory / 'generation')
        lookup = Mock(side_effect=AssertionError('A retry must not force a new search on followup'))
        frozen = fixtures.matching.prepare_input(self.db, follow['run_id'], lookup)
        self.assertEqual(frozen['followup_reuse']['origin_run_id'], self.task['run_id'])
        self.assertEqual(frozen['session_id'], self.snapshot['session_id'])
        self.assertIsNone(frozen['previous_sent_answer'])
        lookup.run_for_question.assert_not_called()

    def test_student_correction_after_invalid_response_blocks_retry_and_keeps_history(self):
        from helpdesk.service import Helpdesk
        material = self.db.one('SELECT material_id FROM questions WHERE id=?', (self.task['question_id'],))[0]
        message = self.db.one('SELECT message_id FROM turns WHERE id=?', (self.task['turn_id'],))[0]
        def correct():
            Helpdesk(self.db).correct_material(material, message, 'SYNTHETIC corrected material',
                                               'SYNTHETIC corrected material')
        self.assertEqual(self.runtime.tick()['state'], 'READY_FOR_PREPARATION')
        self.assertEqual(self.runtime.tick()['state'], 'ATTACHMENTS_READY')
        with self.first_teaching_output_invalid(correct) as submitted:
            self.assertEqual(self.runtime.tick()['state'], 'NEEDS_ATTENTION')
        self.assertEqual(len(submitted), 1)
        self.assertEqual(self.db.one('SELECT state FROM runs WHERE id=?', (self.task['run_id'],))[0], 'STALE')
        self.assertTrue((Path(self.task['evidence_dir']) / (self.task['run_id'] + '.failed-1.json')).is_file())
        self.assertEqual(task_cost(self.db, self.task['run_id'])['call_attempts']['DEEPSEEK_TEACH'], 1)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM outbox WHERE purpose='ANSWER'")[0], 0)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM performance_units')[0], 0)

    def test_teaching_check_flags_do_not_trigger_automatic_regeneration(self):
        self.assertEqual(self.runtime.tick()['state'], 'READY_FOR_PREPARATION')
        self.assertEqual(self.runtime.tick()['state'], 'ATTACHMENTS_READY')
        with patch('helpdesk.lesson_checks.check_lesson', return_value={'status': 'REVIEW_REQUIRED',
              'exit_code':1,'output':{'automatic_flags':[{'code':'SYNTHETIC_CHECK_FLAG'}]},
              'source': 'SYNTHETIC teaching check flag, not an actual ANSWER result'}):
            self.assertEqual(self.runtime.tick()['state'], 'NEEDS_ATTENTION')
        run = self.db.one('SELECT state,error FROM runs WHERE id=?', (self.task['run_id'],))
        self.assertEqual((run['state'], run['error']), ('REJECTED', 'ANSWER_DRAFT_CHECK_REQUIRES_REVIEW'))
        self.assertEqual(task_cost(self.db, self.task['run_id'])['call_attempts']['DEEPSEEK_TEACH'], 1)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM outbox WHERE purpose='ANSWER'")[0], 0)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM performance_units')[0], 0)

    def test_captured_final_answer_recovers_after_restart_without_desktop_or_resubmit(self):
        self.capture_before_finish()
        calls, navigation = len(self.desktop.calls), self.navigator.call_count
        self.db.close()
        self.db = Store(self.base / 'business.db')
        self.addCleanup(self.db.close)
        restarted = self.make_runtime()
        with patch.object(restarted, '_connection', side_effect=AssertionError('Recovery must not open desktop')):
            self.assertEqual(restarted.tick()['state'], 'GENERATED')
            self.assertEqual(restarted.tick()['state'], 'IDLE')
        self.assertEqual((len(self.desktop.calls), self.navigator.call_count), (calls, navigation))
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM runs')[0], 1)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM answers')[0], 1)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM outbox WHERE purpose='ANSWER'")[0], 1)
        self.assertEqual(self.db.one("SELECT state FROM outbox WHERE purpose='ANSWER'")[0], 'PENDING')
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM delivery_checks')[0], 0)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM performance_units')[0], 0)
        self.assertEqual(get(self.db, self.task['id'])['attempts'][-1]['state'], 'RECOVERED_FROM_RUN')
        usage = task_cost(self.db, self.task['run_id'])
        self.assertEqual((usage['call_attempts']['DEEPSEEK_MATCH'], usage['call_attempts']['DEEPSEEK_TEACH']), (1, 1))
        self.assertEqual(usage['retry_calls'], 0)

    def test_captured_answer_requires_unchanged_confirmed_complete_evidence(self):
        from tools.run_prepared_deepseek import run_existing
        attempt_path = self.capture_before_finish()
        original = attempt_path.read_bytes()
        capture = json.loads(original)
        row = next(row for row in self.db.all("SELECT id,details FROM audit WHERE event='ANSWER_CALL_RESULT'")
                   if json.loads(row['details'])['call_id'] == capture['teaching_call_id'])
        factory = Mock(side_effect=AssertionError('Invalid capture must not open desktop'))
        calls, navigation = len(self.desktop.calls), self.navigator.call_count
        for case in ('changed_file', 'unconfirmed_call', 'truncated_page', 'inconsistent_result', 'paused'):
            with self.subTest(case=case):
                attempt_path.write_bytes(original)
                self.db.execute('UPDATE audit SET details=? WHERE id=?', (row['details'], row['id']))
                changed = json.loads(original)
                if case in ('changed_file', 'inconsistent_result'):
                    changed['result']['text'] = 'SYNTHETIC text absent from final page'
                if case == 'truncated_page':
                    changed['final_snapshot']['content'][0]['text'] += '\n[truncated: reached 500 elements]\n'
                if case in ('changed_file', 'inconsistent_result', 'truncated_page'):
                    attempt_path.write_text(json.dumps(changed), encoding='utf-8')
                confirmation = json.loads(row['details'])
                if case == 'unconfirmed_call':
                    confirmation['status'] = 'UNKNOWN'
                elif case in ('truncated_page', 'inconsistent_result'):
                    # Even a confirmed capture must pass the original page and
                    # result contract. This is fabricated evidence in a temp DB.
                    confirmation['evidence'] = 'sha256:' + sha256(attempt_path.read_bytes()).hexdigest()
                self.db.execute('UPDATE audit SET details=? WHERE id=?', (json.dumps(confirmation), row['id']))
                Workflow(self.db).set_stop(case == 'paused')
                with self.assertRaises(ValueError):
                    run_existing(self.db, self.task['run_id'], self.task['preparation_path'], self.manifest,
                                 evidence_dir=self.task['evidence_dir'], transport_factory=factory,
                                 recovery_only=True)
                factory.assert_not_called()
                self.assertEqual((len(self.desktop.calls), self.navigator.call_count), (calls, navigation))
                self.assertEqual(self.db.one('SELECT COUNT(*) FROM answers')[0], 0)
                self.assertEqual(self.db.one('SELECT COUNT(*) FROM delivery_checks')[0], 0)
                self.assertEqual(self.db.one('SELECT COUNT(*) FROM performance_units')[0], 0)
        attempt_path.write_bytes(original)
        self.db.execute('UPDATE audit SET details=? WHERE id=?', (row['details'], row['id']))
        Workflow(self.db).set_stop(False)
        self.assertEqual(advance(self.db, self.task['id'])['phase'], 'GENERATED')
        self.assertEqual((len(self.desktop.calls), self.navigator.call_count), (calls, navigation))

    def test_new_chat_url_with_previous_answer_is_not_claimed_or_prepared(self):
        original = self.desktop.call
        def previous_answer(tool, args):
            observed = original(tool, args)
            if tool == 'Snapshot' and self.desktop.url == URL and not self.desktop.picker:
                observed['content'][0]['text'] += ('\n    ├── text "SYNTHETIC another question answer"\n'
                    '    └── 按钮 "朗读"\n')
            return observed
        with patch.object(self.desktop, 'call', side_effect=previous_answer):
            self.assertEqual(self.runtime.tick()['state'], 'EXECUTION_UNCERTAIN')
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM deepseek_chats')[0], 0)
        self.assertEqual(self.desktop.uploaded, [])
        calls = len(self.desktop.calls)
        self.assertEqual(self.make_runtime().tick()['state'], 'IDLE')
        self.assertEqual(len(self.desktop.calls), calls)

    def test_layout_change_after_luna_stops_before_input_and_restart_does_not_replay(self):
        def move(*args, **kwargs):
            result = self.proposal(*args, **kwargs)
            self.desktop.moved = True
            return result
        self.navigator.side_effect = move
        self.assertEqual(self.runtime.tick()['state'], 'EXECUTION_UNCERTAIN')
        self.assertEqual(self.clicks(), [])
        self.assertEqual(self.make_runtime().tick()['state'], 'IDLE')
        self.assertEqual(self.navigator.call_count, 1)

    def test_blank_root_without_url_after_first_request_is_not_claimed_or_resubmitted(self):
        self.desktop.blank_new = True
        with patch('helpdesk.mcp_preparation.time.sleep'):
            self.assertEqual(self.runtime.tick()['state'], 'EXECUTION_UNCERTAIN')
        self.assertEqual(self.clicks().count([11, 12]), 1)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM deepseek_chats')[0], 0)
        self.assertEqual(len(self.desktop.submission_uploads), 1)
        self.assertFalse(any(name.endswith('.md') for name in self.desktop.uploaded))
        self.assertEqual(self.make_runtime().tick()['state'], 'IDLE')
        self.assertEqual(len(self.desktop.submission_uploads), 1)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM performance_units')[0], 0)

    def test_first_real_request_creates_owned_url_and_restart_does_not_repeat_matching(self):
        self.desktop.blank_new = True
        self.desktop.url_after_submit = URL
        self.assertEqual(self.runtime.tick()['state'], 'READY_FOR_PREPARATION')
        self.assertEqual(self.db.one('SELECT session_url FROM deepseek_chats')[0], URL)
        self.assertEqual(len(self.desktop.submission_uploads), 1)
        self.assertFalse(any(name.endswith('.md') for name in self.desktop.submission_uploads[0]))
        first = list(self.desktop.uploaded)
        self.assertEqual(self.make_runtime().tick()['state'], 'GENERATED')
        self.assertEqual(len(self.desktop.submission_uploads), 2)
        self.assertEqual(self.desktop.uploaded, first)
        self.assertEqual(self.clicks().count([11, 12]), 1)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM runs')[0], 1)
        self.assertEqual(self.db.one("SELECT state FROM outbox WHERE purpose='ANSWER'")[0], 'PENDING')
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM performance_units')[0], 0)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM delivery_checks')[0], 0)
        usage = task_cost(self.db, self.task['run_id'])
        self.assertEqual((usage['call_attempts']['DEEPSEEK_MATCH'], usage['call_attempts']['DEEPSEEK_TEACH']), (1, 1))
        self.assertEqual(usage['call_attempts']['SCHEDULER'], 3)
        self.assertEqual(usage['retry_calls'], 0)

    def test_first_root_submission_unknown_never_claims_chat_or_uploads_course(self):
        self.desktop.blank_new, self.desktop.unknown = True, True
        self.desktop.url_after_submit = URL
        self.assertEqual(self.runtime.tick()['state'], 'EXECUTION_UNCERTAIN')
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM deepseek_chats')[0], 0)
        self.assertEqual(len(self.desktop.submission_uploads), 1)
        self.assertFalse(any(name.endswith('.md') for name in self.desktop.uploaded))
        self.assertEqual(self.make_runtime().tick()['state'], 'IDLE')
        self.assertEqual(len(self.desktop.submission_uploads), 1)

    def test_blank_upload_requires_the_original_queue_creation_evidence(self):
        from helpdesk.mcp_preparation import DeepSeekSessionPreparer
        controls = dict(self.controls, display_index=0)
        with self.assertRaisesRegex(ValueError, 'NEW_CHAT_OBSERVATION_REQUIRED'):
            DeepSeekSessionPreparer(self.desktop, self.snapshot, None, self.path, controls,
                                    store_path=self.db.path)
        self.assertEqual(self.desktop.calls, [])

    def test_unconfigured_search_stops_before_navigation_or_new_chat_click(self):
        stored = json.loads(self.db.one('SELECT input_json FROM runs WHERE id=?', (self.task['run_id'],))[0])
        stored.pop('question_match_input')
        with self.db.transaction():
            self.db.execute('UPDATE runs SET input_json=? WHERE id=?', (json.dumps(stored), self.task['run_id']))
        self.assertEqual(self.runtime.tick()['state'], 'EXECUTION_UNCERTAIN')
        self.navigator.assert_not_called()
        self.assertEqual(self.clicks(), [])
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM deepseek_chats')[0], 0)

    def test_unrelated_url_without_original_submitted_prompt_is_not_claimed(self):
        self.desktop.blank_new, self.desktop.url_after_submit = True, URL
        original = self.desktop.call
        def unrelated(tool, args):
            result = original(tool, args)
            if tool == 'Snapshot' and self.desktop.submitted and not self.desktop.picker:
                result['content'][0]['text'] = result['content'][0]['text'].replace(self.desktop.prompt, 'SYNTHETIC other request')
            return result
        with patch.object(self.desktop, 'call', side_effect=unrelated):
            self.assertEqual(self.runtime.tick()['state'], 'EXECUTION_UNCERTAIN')
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM deepseek_chats')[0], 0)
        self.assertFalse(any(name.endswith('.md') for name in self.desktop.uploaded))
        self.assertEqual(len(self.desktop.submission_uploads), 1)

    def test_changed_new_chat_evidence_stops_resume_before_generation_or_new_input(self):
        self.desktop.blank_new, self.desktop.url_after_submit = True, URL
        self.assertEqual(self.runtime.tick()['state'], 'READY_FOR_PREPARATION')
        row = self.db.one("SELECT id,details FROM audit WHERE event='QUESTION_MATCH_CHAT_BOUND'")
        details = json.loads(row['details'])
        details['submitted_prompt_sha256'] = '0' * 64
        with self.db.transaction():
            self.db.execute('UPDATE audit SET details=? WHERE id=?', (json.dumps(details), row['id']))
        calls = len(self.desktop.calls)
        self.assertEqual(self.make_runtime().tick()['state'], 'NEEDS_ATTENTION')
        self.assertEqual(len(self.desktop.calls), calls)
        self.assertEqual(len(self.desktop.submission_uploads), 1)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM answers')[0], 0)

    def test_created_url_with_prompt_still_in_editor_is_not_claimed(self):
        self.desktop.blank_new, self.desktop.url_after_submit = True, URL
        original = self.desktop.call
        def unsubmitted(tool, args):
            result = original(tool, args)
            if tool == 'Snapshot' and self.desktop.submitted and not self.desktop.picker:
                tree = result['content'][0]['text']
                tree = tree.replace('\n    └── 组 "' + self.desktop.prompt + '"\n', '')
                result['content'][0]['text'] = tree.replace('编辑 "给 DeepSeek 发送消息"',
                    '编辑 "给 DeepSeek 发送消息" [value:"' + self.desktop.prompt + '"]')
            return result
        with patch.object(self.desktop, 'call', side_effect=unsubmitted):
            self.assertEqual(self.runtime.tick()['state'], 'EXECUTION_UNCERTAIN')
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM deepseek_chats')[0], 0)
        self.assertEqual(len(self.desktop.submission_uploads), 1)
        self.assertFalse(any(name.endswith('.md') for name in self.desktop.uploaded))
        calls = len(self.desktop.calls)
        self.assertEqual(self.make_runtime().tick()['state'], 'IDLE')
        self.assertEqual(len(self.desktop.calls), calls)

    def test_failed_binding_evidence_rolls_back_chat_ownership_and_never_replays(self):
        self.desktop.blank_new, self.desktop.url_after_submit = True, URL
        self.db.execute('''CREATE TRIGGER synthetic_binding_failure BEFORE INSERT ON audit
            WHEN NEW.event='QUESTION_MATCH_CHAT_BOUND'
            BEGIN SELECT RAISE(ABORT, 'SYNTHETIC binding write failure'); END''')
        self.assertEqual(self.runtime.tick()['state'], 'EXECUTION_UNCERTAIN')
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM deepseek_chats')[0], 0)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM audit WHERE event='QUESTION_MATCH_CHAT_BOUND'")[0], 0)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM audit WHERE event='QUESTION_MATCH_ATTEMPT_STARTED'")[0], 1)
        self.assertEqual(len(self.desktop.submission_uploads), 1)
        self.assertFalse(any(name.endswith('.md') for name in self.desktop.uploaded))
        calls = len(self.desktop.calls)
        self.assertEqual(self.make_runtime().tick()['state'], 'IDLE')
        self.assertEqual(len(self.desktop.calls), calls)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM performance_units')[0], 0)

    def test_owned_chat_without_binding_evidence_stops_before_resume_navigation(self):
        self.desktop.blank_new, self.desktop.url_after_submit = True, URL
        self.assertEqual(self.runtime.tick()['state'], 'READY_FOR_PREPARATION')
        self.db.execute("DELETE FROM audit WHERE event='QUESTION_MATCH_CHAT_BOUND'")
        calls = len(self.desktop.calls)
        self.assertEqual(self.make_runtime().tick()['state'], 'NEEDS_ATTENTION')
        self.assertEqual(len(self.desktop.calls), calls)
        self.assertEqual(self.navigator.call_count, 2)
        self.assertEqual(len(self.desktop.submission_uploads), 1)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM answers')[0], 0)

    def test_changed_binding_observation_with_unsent_prompt_stops_resume(self):
        self.desktop.blank_new, self.desktop.url_after_submit = True, URL
        self.assertEqual(self.runtime.tick()['state'], 'READY_FOR_PREPARATION')
        row = self.db.one("SELECT id,details FROM audit WHERE event='QUESTION_MATCH_CHAT_BOUND'")
        details = json.loads(row['details'])
        tree = details['observation']['content'][0]['text']
        details['observation']['content'][0]['text'] = tree.replace('编辑 "给 DeepSeek 发送消息"',
            '编辑 "给 DeepSeek 发送消息" [value:"' + details['submitted_prompt'] + '"]')
        self.db.execute('UPDATE audit SET details=? WHERE id=?', (json.dumps(details), row['id']))
        calls = len(self.desktop.calls)
        self.assertEqual(self.make_runtime().tick()['state'], 'NEEDS_ATTENTION')
        self.assertEqual(len(self.desktop.calls), calls)
        self.assertEqual(len(self.desktop.submission_uploads), 1)
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM answers')[0], 0)

    def test_wrong_foreground_does_not_call_luna(self):
        original = self.desktop.call
        def wrong(tool, args):
            result = original(tool, args)
            if tool == 'Snapshot':
                result['content'][0]['text'] = result['content'][0]['text'].replace('Microsoft Edge', 'Not Edge')
            return result
        with patch.object(self.desktop, 'call', side_effect=wrong):
            self.assertEqual(self.runtime.tick()['state'], 'WAITING_FOR_PAGE')
            self.assertEqual(self.make_runtime().tick()['state'], 'WAITING_FOR_PAGE')
            self.assertEqual(self.runtime.tick()['state'], 'NEEDS_ATTENTION')
            self.assertEqual(self.runtime.tick()['state'], 'IDLE')
        self.assertEqual(get(self.db, self.task['id'])['attempts'], [])
        self.navigator.assert_not_called()
        self.assertEqual(self.clicks(), [])

    def test_ambiguous_new_chat_button_stops_before_luna_or_input(self):
        original = self.desktop.call
        def ambiguous(tool, args):
            result = original(tool, args)
            if tool == 'Snapshot':
                result['content'][0]['text'] += '\n    └── (31,32) 按钮 "开启新对话"\n'
            return result
        with patch.object(self.desktop, 'call', side_effect=ambiguous):
            self.assertEqual(self.runtime.tick()['state'], 'EXECUTION_UNCERTAIN')
        self.navigator.assert_not_called()
        self.assertEqual(self.clicks(), [])

    def test_verification_prompt_pauses_all_dispatch_before_any_input(self):
        original = self.desktop.call
        def verification(tool, args):
            result = original(tool, args)
            if tool == 'Snapshot':
                result['content'][0]['text'] += '\n    └── (21,22) 编辑 "验证码"\n'
            return result
        with patch.object(self.desktop, 'call', side_effect=verification):
            self.assertEqual(self.runtime.tick()['state'], 'NEEDS_ATTENTION')
        self.assertTrue(Workflow(self.db)._stopped())
        self.assertTrue(self.runtime.pause_requested.is_set())
        self.assertEqual(get(self.db, self.task['id'])['attempts'], [])
        self.navigator.assert_not_called()
        self.assertEqual(self.clicks(), [])

    def test_luna_timeout_is_recorded_unknown_and_never_replayed(self):
        self.navigator.side_effect = TimeoutError('SYNTHETIC model response unavailable')
        self.assertEqual(self.runtime.tick()['state'], 'EXECUTION_UNCERTAIN')
        self.assertEqual(self.make_runtime().tick()['state'], 'IDLE')
        self.assertEqual(self.navigator.call_count, 1)
        self.assertEqual(self.clicks(), [])
        usage = task_cost(self.db, self.task['run_id'])
        self.assertEqual([call['status'] for call in usage['calls']], ['UNKNOWN'])
        self.assertIsNone(usage['total_cny'])

    def test_correction_after_luna_prevents_click_on_old_question(self):
        def correct(*args, **kwargs):
            proposal = self.proposal(*args, **kwargs)
            material = self.db.one('SELECT material_id FROM questions WHERE id=?', (self.task['question_id'],))[0]
            Workflow(self.db).app.correct_material(material, self.task['message_id'],
                                                   'SYNTHETIC correction', 'SYNTHETIC correction')
            return proposal
        self.navigator.side_effect = correct
        self.assertEqual(self.runtime.tick()['state'], 'NEEDS_ATTENTION')
        self.assertEqual(self.clicks(), [])
        self.assertEqual(self.db.one('SELECT COUNT(*) FROM deepseek_chats')[0], 0)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM outbox WHERE purpose='ANSWER'")[0], 0)

    def test_stop_is_observed_before_attempt_and_resume_does_not_reset_queue(self):
        Workflow(self.db).set_stop(True)
        with self.assertRaisesRegex(ValueError, 'PAUSED'):
            self.runtime.tick()
        self.assertEqual(get(self.db, self.task['id'])['attempts'], [])
        self.assertTrue(self.runtime.snapshot(self.db)['paused'])
        Workflow(self.db).set_stop(False)
        self.assertEqual(self.runtime.tick()['state'], 'READY_FOR_PREPARATION')
        self.runtime.control('pause')
        with self.assertRaisesRegex(ValueError, 'PAUSED'):
            self.runtime.tick()
        self.runtime.control('resume')
        self.assertEqual(len(get(self.db, self.task['id'])['attempts']), 1)

    def test_changed_startup_manifest_stops_before_native_connection(self):
        self.runtime.manifest_sha256 = '0' * 64
        self.assertEqual(self.runtime.tick()['state'], 'NEEDS_ATTENTION')
        self.assertEqual(get(self.db, self.task['id'])['attempts'], [])
        self.assertEqual(self.desktop.calls, [])
        self.navigator.assert_not_called()

    def test_native_timeout_retains_desktop_lock_and_blocks_other_tasks_until_child_exits(self):
        process = _AnswerConnection(self.runtime)
        child = Mock(poll=Mock(return_value=None))
        process._proc = child
        def uncertain(connection, tool, arguments, **kwargs):
            connection._pending = True
            raise TimeoutError('SYNTHETIC native pending')
        with patch.object(MCPProcess, 'call', uncertain):
            with self.assertRaises(TimeoutError):
                process.call('Click', {'loc': [8, 9]})
        self.assertIs(self.runtime.pending_process, process)
        self.assertTrue(self.runtime.snapshot(self.db)['native_call_pending'])
        self.assertTrue(Workflow(self.db)._stopped())
        with self.assertRaises(TimeoutError):
            with resource_lock(self.base / 'data/windows-interactive-desktop.lock', timeout=.01):
                self.fail('Pending native input lock was released')
        with self.assertRaisesRegex(ValueError, 'still pending'):
            self.runtime.control('resume')
        child.poll.return_value = 0
        self.runtime.control('resume')
        with resource_lock(self.base / 'data/windows-interactive-desktop.lock', timeout=.01):
            pass
        self.assertIsNone(self.runtime.pending_process)
        # Only the workbench's existing workflow resume clears the global pause.
        self.assertTrue(Workflow(self.db)._stopped())

    def test_generation_wait_does_not_occupy_background_ack_loop(self):
        from helpdesk.demo_server import DemoHTTPServer
        from helpdesk.delivery import MockDesktop
        from helpdesk.domain import Intent
        from helpdesk.service import Helpdesk, Incoming
        from tests.test_mcp_group_delivery import reviewed_config
        entered, release = Event(), Event()
        def slow(runtime):
            runtime.require_running()
            entered.set()
            release.wait(6)
            return {'state': 'SYNTHETIC_WAIT'}
        Workflow(self.db).set_stop(True)
        sender = MockDesktop(self.base / 'synthetic-sender.db')
        with patch.object(AutomaticAnswerRuntime, 'tick', slow):
            server = DemoHTTPServer(('127.0.0.1', 0), Path(self.db.path), processing_mode='ACK_ONLY',
                source_review_manifest=self.manifest, automatic_answer_config=self.config,
                automatic_answer_transport_factory=lambda: nullcontext(self.desktop),
                automatic_answer_navigator=self.navigator,
                automatic_delivery_config={'enabled': True, 'desktop': reviewed_config()},
                automatic_desktop_factory=lambda: sender)
            try:
                binding = Helpdesk(self.db).bind('anonymous-second-group', 'anonymous-second-student',
                                               '匿名测试学生', verified=True)
                incoming = Helpdesk(self.db).ingest(Incoming(binding, 'SYNTHETIC new question', Intent.NEW))
                Workflow(self.db).set_delivery_policy({'ACK': 'AUTO', 'ANSWER': 'MANUAL', 'CORRECTION': 'MANUAL'},
                                                      'SYNTHETIC background test')
                Workflow(self.db).set_stop(False)
                self.assertTrue(entered.wait(3))
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline and not sender.receipts():
                    time.sleep(.025)
                self.assertTrue(sender.receipts())
                self.assertFalse(release.is_set())
                self.assertTrue(server.answer_queue_thread.is_alive())
                self.assertTrue(server.reviewed_queue_thread.is_alive())
            finally:
                release.set()
                server.server_close()
            self.assertFalse(server.answer_queue_thread.is_alive())


class AutomaticAnswerConfigurationTests(unittest.TestCase):
    def test_invalid_retry_budget_rejected_without_creating_database(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'missing.db'
            for maximum in (0, 3, True, '2'):
                with self.subTest(maximum=maximum), self.assertRaisesRegex(ValueError, 'attempts'):
                    AutomaticAnswerRuntime(path, {'enabled': False, 'max_generation_attempts': maximum})
            self.assertFalse(path.exists())

    def test_disabled_runtime_never_creates_database_or_starts_connection(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'missing.db'
            factory = Mock()
            runtime = AutomaticAnswerRuntime(path, transport_factory=factory)
            self.assertEqual(runtime.tick(), {'state': 'DISABLED'})
            runtime.snapshot()
            factory.assert_not_called()
            self.assertFalse(path.exists())

    def test_wrong_mode_and_invalid_display_rejected_before_execution(self):
        for controls, display in (({'preparation_mode': 'FAST_UPLOAD_THEN_GENERATE'}, 0),
                                   ({'preparation_mode': 'VERIFY_THEN_TEACH'}, True)):
            with self.subTest(controls=controls, display=display), self.assertRaisesRegex(ValueError, 'VERIFY_THEN_TEACH'):
                AutomaticAnswerRuntime('missing.db', {'enabled': True, 'display_index': display,
                    'new_chat_button': '开启新对话', 'preparation_controls': controls})
