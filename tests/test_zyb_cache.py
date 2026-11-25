from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from helpdesk.autopilot.zyb_search_journal import call_once


class CachedSearch(unittest.TestCase):
    def test_cache_only_miss_leaves_no_request_or_retry_timer(self):
        with TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ValueError, 'ZYB_RESULT_NOT_CACHED'):
                call_once(folder, b'uploaded bytes', self.fail, cached_only=True)
            self.assertFalse(list(Path(folder).glob('*.intent.json')))

    def test_cache_only_uses_the_original_response_and_checks_its_integrity(self):
        image = b'uploaded bytes'
        response = dict(metadata=dict(imageSha256=sha256(image).hexdigest(), protocolVersion='14.53.0'),
                        summary=dict(matchCount=0), decoded={})
        with TemporaryDirectory() as folder:
            call_once(folder, image, lambda _: response)
            found, proof = call_once(folder, image, self.fail, cached_only=True)
            self.assertEqual(found, response)
            self.assertTrue(proof['reused'])
            next(Path(folder).glob('*.response.json')).write_bytes(b'{}')
            with self.assertRaisesRegex(ValueError, 'ZYB_SAVED_RESPONSE_CHANGED'):
                call_once(folder, image, self.fail, cached_only=True)
