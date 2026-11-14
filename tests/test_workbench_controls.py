from contextlib import closing
from pathlib import Path
import tempfile
from threading import Thread, Event
import time
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace
from helpdesk.collector_supervisor import CollectorSupervisor
from helpdesk.demo_server import DemoHTTPServer
from helpdesk.storage import Store
from helpdesk.workbench_client import WorkbenchClient
from helpdesk.workbench_controls import apply_control, control_snapshot
from helpdesk.workflow import Workflow
from helpdesk.question_bank_runtime import QuestionBankRuntime


class WorkbenchControlsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / 'business.db'

    def test_one_shot_signal_reads_once_closes_and_does_not_enable_polling(self):
        source = Mock()
        calls = []
        config = {'collector': {'database': str(self.root / 'messages.db'),
                  'processing_mode': 'ACK_ONLY', 'trigger_mode': 'SIGNAL'}}
        supervisor = CollectorSupervisor(config, source_factory=lambda _: source,
            runner=lambda *args: calls.append(True) or {'sync': {'inserted_count': 0}, 'events_processed': 0})
        supervisor.collect_once()
        supervisor.thread.join(3)
        self.assertFalse(supervisor.thread.is_alive())
        self.assertEqual(calls, [True])
        self.assertEqual(supervisor.snapshot()['state'], 'STOPPED')
        source.close.assert_called_once()

    def test_failed_manual_collect_reports_failure_not_no_messages(self):
        config = {'collector': {'database': str(self.root / 'messages.db'), 'processing_mode': 'ACK_ONLY'}}
        supervisor = CollectorSupervisor(config, source_factory=lambda _: Mock(), runner=Mock(side_effect=OSError))
        supervisor.collect_once()
        supervisor.thread.join(3)
        status = supervisor.snapshot()
        self.assertEqual(status['health'], 'FAILED')
        self.assertIsNone(status['last_result'])

    def test_manual_collect_reuses_live_loop_instead_of_another_source(self):
        entered, release = Event(), Event()
        factory = Mock(return_value=Mock())
        def run(*args):
            entered.set()
            release.wait(3)
            return {'sync': {'inserted_count': 0}, 'events_processed': 0}
        config = {'collector': {'database': str(self.root / 'messages.db'),
                  'processing_mode': 'ACK_ONLY', 'poll_seconds': 3600}}
        supervisor = CollectorSupervisor(config, source_factory=factory, runner=run)
        supervisor.start()
        self.assertTrue(entered.wait(2))
        original = supervisor.thread
        for _ in range(5):
            supervisor.collect_once()
        self.assertIs(original, supervisor.thread)
        self.assertEqual(factory.call_count, 1)
        release.set()
        supervisor.stop(wait_seconds=3)

    def test_backup_keeps_original_and_restorable_records(self):
        import sqlite3
        from helpdesk.desktop_workbench import backup_before_start
        with closing(sqlite3.connect(self.db)) as con:
            con.execute('CREATE TABLE evidence(value TEXT)')
            con.execute("INSERT INTO evidence VALUES('preserved')")
            con.commit()
        with patch('helpdesk.desktop_workbench.ROOT', self.root):
            backups = backup_before_start(self.db)
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as con:
            self.assertEqual(con.execute('SELECT value FROM evidence').fetchone()[0], 'preserved')

    def test_http_client_controls_missing_config_csrf_and_no_implicit_start(self):
        server = DemoHTTPServer(('127.0.0.1', 0), self.db, processing_mode='ACK_ONLY')
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(3)))
        client = WorkbenchClient(f'http://127.0.0.1:{server.server_port}')
        controls = client.state()['desktop_controls']
        self.assertFalse(controls['polling']['enabled'])
        for control in ('ack', 'answer', 'question_bank'):
            with self.assertRaises(ValueError):
                client.control(control, True)
        client.control('paused', True)
        self.assertTrue(client.state()['desktop_controls']['paused'])
        client.control('answer', False)
        client.control('paused', False)
        self.assertTrue(server.automatic_answer.pause_requested.is_set())
        client.token = 'wrong'
        with self.assertRaises(ValueError):
            client.control('paused', True)
        for url in ('https://example.com', 'http://localhost:8768', 'http://user@127.0.0.1:8768',
                    'http://127.0.0.1:8768/redirect', 'http://127.0.0.1:8768?token=secret'):
            with self.assertRaises(ValueError):
                WorkbenchClient(url)

    def test_ack_switch_keeps_answer_policy_and_draft_pause_is_persistent(self):
        with closing(Store(self.db)) as store:
            Workflow(store).set_delivery_policy({'ACK': 'AUTO', 'ANSWER': 'MANUAL', 'CORRECTION': 'MANUAL'}, 'test')
            server = SimpleNamespace(collector_config=None, collector_supervisor=None,
                automatic_answer=Mock(enabled=True), automatic_delivery=Mock(enabled=True),
                question_bank=QuestionBankRuntime(self.db))
            apply_control(server, store, {'control': 'ack', 'enabled': False})
            policy, _ = Workflow(store)._delivery_policy_config()
            self.assertEqual(policy['ANSWER'], 'MANUAL')
            self.assertEqual(policy['ACK'], 'DISABLED')
            apply_control(server, store, {'control': 'answer', 'enabled': False})
        # A real server restart reads the existing setting, with no browser configured.
        server = DemoHTTPServer(('127.0.0.1', 0), self.db, processing_mode='ACK_ONLY')
        self.addCleanup(server.server_close)
        self.assertTrue(server.automatic_answer.pause_requested.is_set())
        with closing(Store(self.db)) as store:
            self.assertEqual(Workflow(store)._delivery_policy_config()[0]['ACK'], 'DISABLED')

    def test_command_response_loss_is_never_retried(self):
        opener = Mock()
        opener.open.side_effect = TimeoutError
        client = WorkbenchClient(opener=opener)
        client.token = 'known'
        with self.assertRaises(TimeoutError):
            client.control('collect_once')
        self.assertEqual(opener.open.call_count, 1)

    def test_native_window_constructs_and_reflects_missing_config(self):
        import tkinter as tk
        from helpdesk.desktop_workbench import DesktopWorkbench
        root = tk.Tk()
        root.withdraw()  # Widget validation without taking desktop focus.
        self.addCleanup(root.destroy)
        client = Mock(url='http://127.0.0.1:8768')
        app = DesktopWorkbench(root, client)
        self.addCleanup(app.close)
        state = {'desktop_controls': {'polling': {'configured': False}, 'ack': {'configured': False},
                 'answer': {'configured': False}, 'question_bank': {'configured': False}, 'paused': True}}
        app.render(state)
        self.assertTrue(app.variables['paused'].get())
        self.assertIn('disabled', app.checks['ack'].state())
        self.assertIn('disabled', app.collect.state())
        app.render({**state,'collector':{'control':{'state':'STARTING'}}})
        self.assertIn('正在连接',app.status.get())
        self.assertIn('首次同步',app.details.get())
        app.render({**state,'collector':{'control':{'state':'BLOCKED','error_type':'PersonalWeChatPollFailed',
                                                  'error_code':'WECHAT_NOT_RUNNING'}}})
        self.assertIn('请先启动并登录个人微信',app.details.get())
        root.update_idletasks()
