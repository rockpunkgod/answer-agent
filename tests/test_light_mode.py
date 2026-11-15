from contextlib import closing
from pathlib import Path
import tempfile
from threading import Event
import time
import unittest
from unittest.mock import patch,Mock
from helpdesk.demo_server import DemoHTTPServer
from helpdesk.storage import Store
from helpdesk.workbench_controls import apply_control
from helpdesk.workflow import Workflow


class LightModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'business.db'
        self.server=DemoHTTPServer(('127.0.0.1',0),self.path,processing_mode='ACK_ONLY')
        self.addCleanup(self.server.server_close)

    def wait_light(self):
        deadline=time.monotonic()+3
        while time.monotonic()<deadline:
            if self.server.light_mode.snapshot()['mode']=='LIGHT':return
            time.sleep(.01)
        self.fail('Light mode did not finish')

    def test_pause_and_resume_keep_individual_switches_and_stop_state(self):
        self.server.automatic_answer.control('pause')
        with closing(Store(self.path)) as store:
            Workflow(store).set_stop(True)
            with patch('helpdesk.light_mode.trim_memory',return_value=True) as trim:
                apply_control(self.server,store,{'control':'light_mode','enabled':True})
                self.wait_light()
                trim.assert_called_once()
            self.assertTrue(self.server.background_paused.is_set())
            self.assertTrue(self.server.question_bank.pause_requested.is_set())
            self.assertTrue(self.server.light_mode.snapshot()['memory_released'])
            with self.assertRaisesRegex(ValueError,'轻量模式'):
                apply_control(self.server,store,{'control':'collect_once'})
            apply_control(self.server,store,{'control':'light_mode','enabled':False})
            self.assertTrue(Workflow(store)._stopped())
            self.assertTrue(self.server.automatic_answer.pause_requested.is_set())
            self.assertFalse(self.server.background_paused.is_set())

    def test_inflight_operation_finishes_before_memory_trim_or_resume(self):
        self.server.automatic_answer.lock.acquire()
        try:
            with closing(Store(self.path)) as store,patch('helpdesk.light_mode.trim_memory',return_value=True) as trim:
                apply_control(self.server,store,{'control':'light_mode','enabled':True})
                self.assertEqual(self.server.light_mode.snapshot()['mode'],'PAUSING')
                trim.assert_not_called()
                with self.assertRaisesRegex(ValueError,'安全结束'):
                    apply_control(self.server,store,{'control':'light_mode','enabled':False})
                self.server.automatic_answer.lock.release()
                self.wait_light();trim.assert_called_once()
        finally:
            if self.server.automatic_answer.lock.locked():self.server.automatic_answer.lock.release()

    def test_light_mode_survives_restart_without_resuming_work(self):
        with closing(Store(self.path)) as store,patch('helpdesk.light_mode.trim_memory',return_value=True):
            apply_control(self.server,store,{'control':'light_mode','enabled':True})
            self.wait_light()
        second=DemoHTTPServer(('127.0.0.1',0),self.path,processing_mode='ACK_ONLY')
        self.addCleanup(second.server_close)
        self.assertEqual(second.light_mode.snapshot()['mode'],'LIGHT')
        self.assertTrue(second.background_paused.is_set())
        self.assertTrue(second.automatic_delivery.pause_requested.is_set())

    def test_manual_collection_is_not_restarted_as_continuous_polling(self):
        supervisor=Mock()
        supervisor.snapshot.return_value={'worker_alive':True,'one_shot':True}
        self.server.collector_supervisor=supervisor
        with closing(Store(self.path)) as store,patch('helpdesk.light_mode.trim_memory',return_value=True):
            apply_control(self.server,store,{'control':'light_mode','enabled':True})
            supervisor.snapshot.return_value={'worker_alive':False,'one_shot':True}
            self.wait_light()
            apply_control(self.server,store,{'control':'light_mode','enabled':False})
        supervisor.start.assert_not_called()
