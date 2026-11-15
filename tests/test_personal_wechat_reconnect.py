"""Restart recovery must preserve the approved account, not pick by process name."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from helpdesk.personal_wechat_replica import resolve_read_process


class Gone(Exception):pass
class Denied(Exception):pass


def process(pid, account='same', created=20):
    return SimpleNamespace(pid=pid, info={'name':'Weixin.exe'},
        name=Mock(return_value='Weixin.exe'), create_time=Mock(return_value=created),
        is_running=Mock(return_value=True))


class PersonalReconnectTests(unittest.TestCase):
    def setUp(self):
        self.config={'process_id':1,'process_create_time':10,'account_id':'same',
                     'rooms':{'one@chatroom':'English'},'collector_database':'existing.db'}
        self.api=SimpleNamespace(Process=Mock(side_effect=Gone),process_iter=Mock(return_value=[]),
                                 NoSuchProcess=Gone,AccessDenied=Denied)
        self.module=SimpleNamespace(extract_master_key_from_cfg=Mock())

    def test_restart_rebinds_only_same_account_and_keeps_original_configuration(self):
        before=deepcopy(self.config)
        matched,helper,other=process(2),process(3),process(4)
        self.api.process_iter.return_value=[matched,helper,other]
        self.module.extract_master_key_from_cfg.side_effect=lambda pid: {2:('secret',0,'same'),3:None,4:('secret',0,'other')}[pid]
        selected,created=resolve_read_process(self.module,self.config,process_api=self.api)
        self.assertIs(selected,matched)
        self.assertEqual(created,20)
        self.assertEqual(self.config,before)

    def test_live_session_account_change_stops_without_searching_other_accounts(self):
        self.api.Process.side_effect=None
        self.api.Process.return_value=process(1,created=10)
        self.module.extract_master_key_from_cfg.return_value=('secret',0,'other')
        with self.assertRaisesRegex(ValueError,'LIVE_ACCOUNT_NOT_VERIFIED'):
            resolve_read_process(self.module,self.config,process_api=self.api)
        self.api.process_iter.assert_not_called()

    def test_no_client_or_wrong_account_or_ambiguous_match_stops(self):
        for candidates,value,reason in (([],None,'NOT_RUNNING'),([process(2)],('secret',0,'other'),'ACCOUNT_NOT_VERIFIED'),
                                        ([process(2),process(3)],('secret',0,'same'),'NOT_UNIQUE')):
            with self.subTest(reason=reason):
                self.api.process_iter.return_value=candidates
                self.module.extract_master_key_from_cfg.return_value=value
                with self.assertRaisesRegex(ValueError,reason):
                    resolve_read_process(self.module,self.config,process_api=self.api)

    def test_candidate_restart_or_access_denied_is_not_a_verified_binding(self):
        candidate=process(2)
        candidate.create_time.side_effect=[20,21]
        self.api.process_iter.return_value=[candidate]
        self.module.extract_master_key_from_cfg.return_value=('secret',0,'same')
        with self.assertRaisesRegex(ValueError,'ACCOUNT_NOT_VERIFIED'):
            resolve_read_process(self.module,self.config,process_api=self.api)
        candidate.create_time.side_effect=Denied
        with self.assertRaises(ValueError):
            resolve_read_process(self.module,self.config,process_api=self.api)

    def test_healthy_pinned_process_does_not_scan(self):
        current=process(1,created=10)
        self.api.Process.side_effect=None;self.api.Process.return_value=current
        self.module.extract_master_key_from_cfg.return_value=('secret',0,'same')
        self.assertEqual(resolve_read_process(self.module,self.config,process_api=self.api),(current,10))
        self.api.process_iter.assert_not_called()
