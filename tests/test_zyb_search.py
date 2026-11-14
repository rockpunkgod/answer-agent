"""Offline tests: no live Zuoyebang calls and no student images."""
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest

from helpdesk.zyb_search import ZybConfig, ZybUnavailable, _question_texts, search_originals


class ZybImageSearchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.image = self.directory / "self-authored-question.jpg"
        self.image.write_bytes(b"\xff\xd8\xff\x00SELF-AUTHORED-TEST-NOT-A-REAL-JPEG")
        self.digest = sha256(self.image.read_bytes()).hexdigest()
        self.snapshot = {"attachments": [{"path": str(self.image), "sha256": self.digest}]}
        self.config = ZybConfig(enabled=True, allow_image_upload=True)

    def response(self, data=None):
        return data or {
            "metadata": {"imageSha256": self.digest, "protocolVersion": "14.53.0"},
            "summary": {"matchCount": 2, "subject": "英语",
                        "answerTexts": ["DO NOT SEND THIS ANSWER"]},
            "decoded": {"mainPageInfo": [
                {"questionInfo": {
                    "questionContent": "<p>Why did the student return home?</p>",
                    "options": [{"text": "A. To help her mother"},
                                {"text": "B. To collect books"}],
                    "answer_list": [{"text": "DO NOT SEND THIS ANSWER"}],
                    "analysis": {"text": "DO NOT SEND THIS ANALYSIS"},
                }}
            ]},
            "rawResponse": {"sensitive": "DO NOT SEND THIS RAW RESPONSE"},
        }

    def test_extracts_question_only_never_answers_or_analysis(self):
        calls = []
        def sender(config, data):
            calls.append(data)
            return self.response()
        found = search_originals(self.snapshot, config=self.config, sender=sender)
        self.assertEqual(calls, [self.image.read_bytes()])
        self.assertEqual(found["status"], "QUESTION_HINTS")
        self.assertTrue(found["unverified_hints_only"])
        self.assertEqual(found["images"][0]["image_sha256"], self.digest)
        text = json.dumps(found, ensure_ascii=False)
        self.assertIn("Why did the student", text)
        self.assertNotIn("DO NOT SEND THIS ANSWER", text)
        self.assertNotIn("DO NOT SEND THIS ANALYSIS", text)
        self.assertNotIn("DO NOT SEND THIS RAW RESPONSE", text)

    def test_explicit_original_only_fallback_preserves_upload_allowlist(self):
        from dataclasses import replace
        from unittest.mock import Mock
        config=replace(self.config,authorized_image_sha256=('0'*64,))
        sender=Mock(side_effect=AssertionError('No unapproved upload'))
        with self.assertRaisesRegex(ValueError,'OUTSIDE_AUTHORIZED_SCOPE'):
            search_originals(self.snapshot,config=config,sender=sender)
        result=search_originals(self.snapshot,config=config,sender=sender,skip_unauthorized=True)
        self.assertEqual(result['status'],'UPLOAD_NOT_AUTHORIZED')
        self.assertFalse(result['attempted']);sender.assert_not_called()

    def test_no_match_is_not_a_verified_reference(self):
        response = self.response()
        response["summary"]["matchCount"] = 0
        found = search_originals(self.snapshot, config=self.config, sender=lambda *_: response)
        self.assertEqual(found["status"], "NO_MATCH")
        self.assertEqual(found["images"][0]["question_hints"], [])

    def test_ad_and_video_branches_cannot_become_fallback_question_hints(self):
        real = 'Why does the article describe VIP advertisements?'
        data = {'mainPageInfo': [{'questionInfo': {'questionContent': real},
            'adInfo': {'question': 'An advertising headline pretending to be a question'},
            'videoInfo': {'questionInfo': {'content': 'A video overlay pretending to be a question'}},
            'updateInfo': {'question': 'A client update announcement pretending to be a question'}}]}
        before = json.dumps(data, sort_keys=True)
        self.assertEqual(_question_texts(data), [real])
        self.assertEqual(json.dumps(data, sort_keys=True), before)

    def test_not_normalized_does_not_claim_complete_question(self):
        response = self.response()
        response["decoded"] = {"mainPageInfo": [{"answer_list": [{"text": "Only answer"}]}]}
        found = search_originals(self.snapshot, config=self.config, sender=lambda *_: response)
        self.assertEqual(found["status"], "MATCH_NO_TEXT")
        self.assertEqual(found["images"][0]["question_hints"], [])

    def test_unavailable_is_not_no_match(self):
        def failed(*_):
            raise ZybUnavailable("PROVIDER_DOWN")
        result = search_originals(self.snapshot, config=self.config, sender=failed)
        self.assertEqual(result["status"], "UNAVAILABLE")
        self.assertEqual(result["images"][0]["status"], "UNAVAILABLE")

    def test_response_for_different_image_is_rejected(self):
        response = self.response()
        response["metadata"]["imageSha256"] = "0" * 64
        found = search_originals(self.snapshot, config=self.config, sender=lambda *_: response)
        self.assertEqual(found["status"], "UNAVAILABLE")

    def test_original_image_changed_must_stop(self):
        self.image.write_bytes(b"not the reviewed original")
        with self.assertRaisesRegex(ValueError, "ZYB_ORIGINAL_IMAGE_CHANGED"):
            search_originals(self.snapshot, config=self.config, sender=lambda *_: self.response())

    def test_unauthorized_config_and_nonlocal_endpoints_rejected(self):
        with self.assertRaisesRegex(ValueError, "ZYB_IMAGE_UPLOAD_NOT_AUTHORIZED"):
            ZybConfig(enabled=True)
        for endpoint in ("https://127.0.0.1:8080/v1/search",
                         "http://localhost:8080/v1/search",
                         "http://example.com:8080/v1/search",
                         "http://127.0.0.1:8080/evil",
                         "http://127.0.0.1:8080/v1/search?url=evil"):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                ZybConfig(endpoint=endpoint)

    def test_disabled_does_not_use_any_network(self):
        result = search_originals(self.snapshot, config=ZybConfig(),
                                  sender=lambda *_: self.fail("must not call sender"))
        self.assertEqual(result["status"], "DISABLED")
        self.assertFalse(result["attempted"])

    def test_multiphoto_limit(self):
        self.config = ZybConfig(enabled=True, allow_image_upload=True, max_images=1)
        self.snapshot["attachments"].append(dict(self.snapshot["attachments"][0]))
        calls = []
        def sender(_, data):
            calls.append(data)
            return self.response()
        search_originals(self.snapshot, config=self.config, sender=sender)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
