"""Durability/authorization fixtures; these tests do not contact ZYB."""
from hashlib import sha256
from pathlib import Path
import tempfile
import unittest

from helpdesk.zyb_search import ZybConfig, search_originals
from helpdesk.zyb_search_journal import call_once


class SearchRecoveryTests(unittest.TestCase):
    def test_restart_reuses_the_original_real_response_contract_without_calling_again(self):
        with tempfile.TemporaryDirectory() as directory:
            image = b'fixture image'
            digest = sha256(image).hexdigest()
            response = dict(metadata=dict(imageSha256=digest, protocolVersion='14.53.0'),
                            summary=dict(matchCount=0), decoded={})
            first, proof = call_once(directory, image, lambda _: response)
            self.assertFalse(proof['reused'])
            second, recovered = call_once(directory, image, lambda _: self.fail('must not repeat POST'))
            self.assertEqual(first, second)
            self.assertTrue(recovered['reused'])

    def test_a_timed_out_post_keeps_its_unknown_intent_and_is_not_repeated(self):
        with tempfile.TemporaryDirectory() as directory:
            def timeout(_):
                raise TimeoutError('fixture timeout after request submission')
            with self.assertRaises(TimeoutError):
                call_once(directory, b'fixture image', timeout)
            with self.assertRaisesRegex(ValueError, 'UNCERTAIN_NO_REUPLOAD'):
                call_once(directory, b'fixture image', lambda _: self.fail('must not repeat POST'))

    def test_saved_response_hash_change_does_not_trigger_a_new_upload(self):
        with tempfile.TemporaryDirectory() as directory:
            image = b'fixture image'
            response = dict(metadata=dict(imageSha256=sha256(image).hexdigest(), protocolVersion='14.53.0'),
                            summary=dict(matchCount=0), decoded={})
            call_once(directory, image, lambda _: response)
            next(Path(directory).glob('*.response.json')).write_text('{}', encoding='utf8')
            with self.assertRaisesRegex(ValueError, 'SAVED_RESPONSE_CHANGED'):
                call_once(directory, image, lambda _: self.fail('must not repeat POST'))

    def test_test_only_authorization_rejects_other_photos_before_network(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'authored-fixture.png'
            path.write_bytes(b'fixture image')
            config = ZybConfig(enabled=True, allow_image_upload=True, authorized_image_sha256=['0'*64])
            with self.assertRaisesRegex(ValueError, 'OUTSIDE_AUTHORIZED_SCOPE'):
                search_originals(dict(attachments=[dict(path=str(path),sha256=sha256(path.read_bytes()).hexdigest())]),
                                 config=config, sender=lambda *_: self.fail('not authorized'))


if __name__ == '__main__':
    unittest.main()
