"""Dispatcher contract: read-only status and reuse of original controls."""
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock

from helpdesk.storage import Store
from tools.answer_agent_stage import execute, read_records, snapshot


class StageContractTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);(self.root/'data').mkdir()
        self.client=Mock()
        self.client.state.return_value={'desktop_controls':{'paused':True},'automatic_answer':{'enabled':False}}

    def test_status_does_not_create_database_or_make_controls(self):
        state=snapshot(self.root,'receive',client=self.client)
        self.assertEqual(state['state'],'NEEDS_CONFIGURATION')
        self.assertEqual(state['saved']['state'],'ORIGINAL_DATABASE_MISSING')
        self.assertFalse((self.root/'data/native-demo.db').exists())
        self.client.control.assert_not_called()

    def test_unconfigured_resume_cannot_enable_workers(self):
        state=execute('resume',self.root,client=self.client)
        self.assertEqual(len(state['missing_configuration']),3)
        self.client.control.assert_not_called()

    def test_configured_resume_only_restores_original_light_mode_switches(self):
        private=self.root/'data/private/production';private.mkdir(parents=True)
        for name in ('collector.local.toml','answer.local.json','delivery.local.json'):(private/name).write_text('authored fixture')
        execute('resume',self.root,client=self.client)
        self.client.control.assert_called_once_with('light_mode',False)

    def test_uncertain_send_inspection_never_requests_a_send_or_approval(self):
        execute('inspect-send',self.root,'delivery','authored-outbox',client=self.client)
        self.client._request.assert_called_once_with('/api/delivery/control',{'action':'inspect','outbox_id':'authored-outbox'},timeout=45)
        self.client.control.assert_not_called()

    def test_inspection_timeout_does_not_repeat_the_original_request(self):
        self.client._request.side_effect=TimeoutError('Synthetic observation timeout')
        with self.assertRaises(TimeoutError):execute('inspect-send',self.root,'delivery','authored-outbox',client=self.client)
        self.client._request.assert_called_once()
        self.client.control.assert_not_called()

    def test_status_omits_chat_bodies_and_preserves_unknown_records(self):
        path=self.root/'data/native-demo.db'
        from helpdesk.service import Helpdesk,Incoming
        from helpdesk.domain import Intent
        from helpdesk.__main__ import demo_question
        with closing(Store(path)) as store:
            desk=Helpdesk(store);binding=desk.bind('g','s','authored fixture',verified=True)
            result=desk.ingest(Incoming(binding,'PRIVATE_SENTINEL',Intent.NEW,
                verified_question=demo_question(),raw_material='Authored material',verified_material='Authored material'))
            store.execute("UPDATE outbox SET state='SEND_UNKNOWN' WHERE message_id=?",(result.message_id,))
        state=read_records(path,'ack')
        self.assertEqual(state['uncertain_send_count'],1)
        self.assertNotIn('PRIVATE_SENTINEL',json.dumps(state))
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT state,sent_at FROM outbox WHERE message_id=?",(result.message_id,)).fetchone(),('SEND_UNKNOWN',None))


if __name__=='__main__':unittest.main()
