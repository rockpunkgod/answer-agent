"""Manual foreground entry: no real desktop activation, typing or sending."""
from contextlib import closing, redirect_stdout, redirect_stderr
from io import StringIO
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import Mock, patch
from helpdesk.wecom_native import NativeWeComTransport, show_wecom_window
from helpdesk.demo_server import DemoHTTPServer
from helpdesk.workbench_client import WorkbenchClient
from helpdesk.storage import Store
from helpdesk.workflow import Workflow
from tools.wecom_cli import main


class ManualForegroundTests(unittest.TestCase):
    def test_reuses_native_activation_and_never_claims_chat_or_send(self):
        with tempfile.TemporaryDirectory() as root:
            native=Mock()
            native.main_window.return_value={'width':1200,'height':800,'handle':123}
            native.activate.return_value={'status':'WINDOW_ACTIVATED_CHAT_NOT_YET_VERIFIED'}
            factory=Mock()
            factory.return_value.__enter__=Mock(return_value=native)
            factory.return_value.__exit__=Mock(return_value=False)
            result=show_wecom_window(root,transport_factory=factory)
            self.assertEqual(native.pin['window_geometry_handle'],[1200,800,123])
            self.assertEqual([call[0] for call in native.method_calls],['main_window','activate'])
            self.assertFalse(result['chat_verified'])
            self.assertFalse(result['send_enabled'])
            self.assertFalse(result['automatic_retry'])

    def test_ambiguous_current_windows_stop_before_activation(self):
        native=NativeWeComTransport.__new__(NativeWeComTransport)
        native.user=Mock()
        native.user.GetWindow.return_value=0
        def text(handle,buffer,size):buffer.value='企业微信'
        native.user.GetWindowTextW.side_effect=text
        native.user.EnumWindows.side_effect=lambda callback,unused: (callback(1,0),callback(2,0),1)[-1]
        native.focus_window=Mock(side_effect=lambda handle:{'process':'WXWork','handle':handle})
        with self.assertRaisesRegex(ValueError,'NOT_UNIQUE'):
            native.main_window()
        native.user.SetForegroundWindow.assert_not_called()
        native.user.ShowWindow.assert_not_called()
        native.focus_window.return_value={'process':'other'}
        native.focus_window.side_effect=None
        with self.assertRaisesRegex(ValueError,'UNAVAILABLE'):
            native.main_window()

    def test_cli_foreground_needs_no_business_database_and_cannot_enable_send(self):
        with patch('helpdesk.wecom_native.show_wecom_window') as show:
            show.return_value={'status':'WINDOW_ACTIVATED_CHAT_NOT_YET_VERIFIED','chat_verified':False}
            with redirect_stdout(StringIO()) as output:
                code=main(['show-window'])
            self.assertEqual(code,0)
            self.assertFalse(json.loads(output.getvalue())['chat_verified'])
            show.assert_called_once()
            show.reset_mock()
            for args in (['--enable-send','show-window'],['--background-read','show-window']):
                with redirect_stderr(StringIO()),self.assertRaises(SystemExit):main(args)
            show.assert_not_called()
            show.side_effect=ValueError('WECOM_ACTIVATION_UNCONFIRMED')
            with redirect_stdout(StringIO()):self.assertEqual(main(['show-window']),2)
            show.assert_called_once()

    def test_http_focus_only_on_manual_action_and_does_not_resume_or_send(self):
        with tempfile.TemporaryDirectory() as folder:
            db=Path(folder)/'business.db'
            server=DemoHTTPServer(('127.0.0.1',0),db,processing_mode='ACK_ONLY')
            thread=Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                client=WorkbenchClient(f'http://127.0.0.1:{server.server_port}')
                with patch('helpdesk.wecom_native.show_wecom_window',return_value={
                    'status':'WINDOW_ACTIVATED_CHAT_NOT_YET_VERIFIED','chat_verified':False}) as show:
                    client.state();client.state()
                    client.control('paused',True)
                    show.assert_not_called()
                    response=client.control('show_wecom')
                    self.assertFalse(response['result']['chat_verified'])
                    show.assert_called_once()
                    with closing(Store(db)) as store:
                        self.assertTrue(Workflow(store)._stopped())
                        self.assertEqual(store.one('SELECT COUNT(*) FROM outbox')[0],0)
                    with self.assertRaises(ValueError):client.control('show_wecom',True)
                    self.assertEqual(show.call_count,1)
                    client.token='wrong'
                    with self.assertRaises(ValueError):client.control('show_wecom')
                    self.assertEqual(show.call_count,1)
            finally:
                server.shutdown();server.server_close();thread.join(2)
