import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from helpdesk.autopilot import brave_search, keyword_search
from helpdesk.autopilot.service import LAN_BLOCKED


class BraveSearchTests(unittest.TestCase):
    def test_one_query_counts_all_hosts_before_source_verification(self):
        allowed = 'https://zy.21cnjy.com/123'
        rows = [dict(url=allowed), dict(url='https://other.example/1', description='not for storage'),
                dict(url='https://other.example/2'), dict(url=allowed)]
        body = io.BytesIO(json.dumps(dict(web=dict(results=rows))).encode())
        audit = {}
        with patch.object(brave_search, 'build_opener') as opener:
            opener.return_value.open.return_value = body
            matches = list(brave_search.candidates('test-secret', 'printed phrase', time.monotonic()+5,
                                                   keyword_search._allowed, audit))
        req = opener.return_value.open.call_args.args[0]
        self.assertEqual(req.get_header('X-subscription-token'), 'test-secret')
        self.assertNotIn('test-secret', req.full_url)
        self.assertEqual(matches, [allowed])
        self.assertEqual(audit['requests'], 1)
        self.assertEqual(audit['results'], 4)
        self.assertEqual(audit['allowed_results'], 2)
        self.assertEqual(audit['domains']['other.example'], {'total': 2, 'allowed': 0})
        for private in ('test-secret', allowed, 'not for storage'):
            self.assertNotIn(private, json.dumps(audit))

    def test_key_lifecycle_is_private(self):
        with tempfile.TemporaryDirectory() as folder:
            settings = SimpleNamespace(data_dir=Path(folder))
            brave_search.save_key(settings, 'test-key-at-least-sixteen')
            self.assertEqual(brave_search.read_key(settings), 'test-key-at-least-sixteen')
            with self.assertRaises(ValueError):
                brave_search.save_key(settings, 'bad\nkey')
            self.assertEqual(brave_search.read_key(settings), 'test-key-at-least-sixteen')
            brave_search.save_key(settings, '')
            self.assertFalse(brave_search.read_key(settings))
        self.assertIn('/api/brave-key', LAN_BLOCKED)
        self.assertIsNone(brave_search._NoRedirect().redirect_request(None, None, 302, '', {}, ''))

    def test_expired_or_unconfigured_search_makes_no_request(self):
        with patch.object(brave_search, 'build_opener') as opener:
            for key, deadline in [('', time.monotonic()+5), ('test-key', time.monotonic()-1)]:
                self.assertEqual(list(brave_search.candidates(key, 'phrase', deadline,
                                                             keyword_search._allowed, {})), [])
            opener.assert_not_called()

    def test_known_source_wins_before_paid_search(self):
        url = 'https://zy.21cnjy.com/123'
        hit = dict(source='公开同篇试题', text='verified')
        with (patch.object(keyword_search, '_question_catalog', return_value={}),
              patch.object(keyword_search, '_web_candidate', return_value=hit),
              patch.object(brave_search, 'build_opener') as opener):
            out = keyword_search._public('', 'printed phrase', '', [], '', time.monotonic()+5,
                                         source_urls=[url], brave_key='test-key')
        self.assertEqual(out['text'], 'verified')
        opener.assert_not_called()
