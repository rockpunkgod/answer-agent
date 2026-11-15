"""Current read-personal/send-WeCom contract, checked before any UI calls."""
from datetime import datetime,timezone
import unittest
from unittest.mock import Mock
from helpdesk.test_routing import require_wecom_outbound,PersonalWeChatTestRecipient
from helpdesk.personal_wechat_test_delivery import PersonalWeChatTestDesktop
from helpdesk.test_answer_queue import queue_test_answer


class OutboundPlatformPolicyTests(unittest.TestCase):
    def test_personal_sender_constructors_stop_before_accessing_client_or_store(self):
        identity=Mock();native=Mock()
        with self.assertRaisesRegex(ValueError,'RECEIVE_ONLY_WECOM_SEND_REQUIRED'):
            PersonalWeChatTestDesktop(None,{},None,account_chat_validator=identity,native_factory=native)
        identity.assert_not_called();native.assert_not_called()

    def test_personal_test_copy_cannot_be_queued_but_scope_can_identify_received_messages(self):
        recipient=PersonalWeChatTestRecipient('account','test@chatroom','source scope',datetime.now(timezone.utc))
        store=Mock()
        with self.assertRaisesRegex(ValueError,'RECEIVE_ONLY_WECOM_SEND_REQUIRED'):
            queue_test_answer(store,'existing-answer',recipient)
        store.transaction.assert_not_called()
        require_wecom_outbound('wecom')

    def test_previously_constructed_personal_adapters_cannot_authorize_after_policy_change(self):
        for cls in (PersonalWeChatTestDesktop,):
            with self.subTest(adapter=cls.__name__),self.assertRaisesRegex(ValueError,'RECEIVE_ONLY_WECOM_SEND_REQUIRED'):
                cls.authorize(object.__new__(cls),None)


if __name__=='__main__':unittest.main()
