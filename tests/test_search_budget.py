import json
import tempfile
import threading
import time
import unittest
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from helpdesk.autopilot import search, zyb_search


class KeywordBudgetTests(unittest.TestCase):
    def test_revision_changes_on_new_input_not_transient_status(self):
        payload = dict(parts=[dict(id=12, kind='text', text='讲第一题', role='student')],
                       image_catalog=[dict(id=9, kind='image', image_number=1, image_path='known.jpg')])
        first = search.keyword_budget_revision(payload, {1})
        payload['status'] = 'ANSWERING'
        payload['parts'][0]['seen_at'] = 'later'
        self.assertEqual(search.keyword_budget_revision(payload, {1}), first)
        payload['parts'].append(dict(id=13, kind='text', text='第二题也讲一下', role='student'))
        self.assertNotEqual(search.keyword_budget_revision(payload, {1}), first)

    def test_one_budget_including_restarted_call(self):
        state = {}
        def save(value):
            state.update(json.loads(json.dumps(value)))
        clock = [100.0]
        with patch.object(search.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(search.time, 'time', side_effect=lambda: 5000+clock[0]):
            budget = search.KeywordBudget(save=save)
            with budget.image(1) as deadline:
                self.assertEqual(deadline, 122)
                clock[0] = 110
            with budget.image(2) as deadline:
                self.assertEqual(deadline, 132)
                clock[0] = 120
            with budget.image(1) as deadline:
                self.assertEqual(deadline, 132)
                clock[0] = 130
            restored = search.KeywordBudget(state, save)
            with restored.image(2) as deadline:
                self.assertEqual(deadline, 142)
                clock[0] = 140
            with restored.image(3) as deadline:
                self.assertEqual(deadline, 160)
            clock[0] = 160
            with restored.image(4) as deadline:
                self.assertLessEqual(deadline, clock[0])
            with restored.image(1) as deadline:
                self.assertLessEqual(deadline, clock[0])

    def test_running_operation_never_holds_answer_past_deadline(self):
        release = threading.Event()
        try:
            started = time.monotonic()
            with self.assertRaises(TimeoutError):
                search._bounded_keyword_call(started+.05, lambda: release.wait(5))
            self.assertLess(time.monotonic()-started, 1)
            with self.assertRaises(TimeoutError):
                search._bounded_keyword_call(started, lambda: self.fail('expired work started'))
        finally:
            release.set()

    def test_both_keyword_lookups_and_fresh_transcription_share_deadline(self):
        from helpdesk.autopilot import keyword_search
        deadline = time.monotonic()+2
        record = dict(image_sha256='digest')
        with patch.object(search, 'read_print', side_effect=[dict(status='NOT_CACHED'), dict(text='secondary')]) as read, \
                patch.object(keyword_search, 'lookup', side_effect=[dict(status='NO_KEYWORDS'), dict(status='UNCONFIRMED')]) as lookup:
            search._keyword_reference(SimpleNamespace(print_reader='joint'),
                                      [dict(type='阅读理解', images=[1])], Path('known.jpg'), 'raw', 1, record, {}, deadline=deadline)
        self.assertEqual(lookup.call_count, 2)
        self.assertTrue(all(call.kwargs['deadline'] == deadline for call in lookup.call_args_list))
        self.assertEqual(read.call_args.kwargs['deadline'], deadline)
        self.assertEqual(record['keyword_search']['status'], 'UNCONFIRMED')
        with patch.object(keyword_search, 'lookup') as lookup, patch.object(search, 'read_print') as read:
            search._keyword_reference(SimpleNamespace(print_reader='joint'),
                                      [dict(type='阅读理解', images=[1])], Path('known.jpg'), 'raw', 1, record, {}, deadline=time.monotonic()-1)
        lookup.assert_not_called()
        read.assert_not_called()
        self.assertEqual(record['keyword_search']['status'], 'BUDGET_EXPIRED')


class TransportTests(unittest.TestCase):
    def envelope(self, msg):
        return json.dumps(dict(error='upstream_error', message=msg), ensure_ascii=False).encode()

    def test_error_envelope_is_classified_without_retaining_message(self):
        self.assertEqual(zyb_search._http_error(502, self.envelope('HTTP 403: b\'private\'')), 'ZYB_UPSTREAM_HTTP_403')
        self.assertEqual(zyb_search._http_error(502, self.envelope('HTTP 429: b\'private\'')), 'ZYB_UPSTREAM_HTTP_429')
        self.assertEqual(zyb_search._http_error(502, self.envelope('网络请求失败：private')), 'ZYB_UPSTREAM_NETWORK_FAILURE')
        self.assertEqual(zyb_search._http_error(502, self.envelope('Other message HTTP 429: private')), 'ZYB_HTTP_502')
        self.assertEqual(zyb_search._http_error(500, self.envelope('HTTP 429: private')), 'ZYB_HTTP_500')
        self.assertEqual(zyb_search._http_error(502, b'not json'), 'ZYB_HTTP_502')

    def test_post_429_cools_down_without_fake_upstream_retry_header(self):
        config = zyb_search.ZybConfig(enabled=True, allow_image_upload=True)
        response = Mock(status=502)
        response.read.return_value = self.envelope('HTTP 429: b\'private\'')
        response.getheader.return_value = '99999'  # not forwarded from upstream
        conn = Mock()
        conn.getresponse.return_value = response
        clock = [100.0]
        with patch.object(zyb_search, '_rate_until', 0), \
                patch.object(zyb_search.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(zyb_search.http.client, 'HTTPConnection', return_value=conn) as factory:
            with self.assertRaisesRegex(zyb_search.ZybUnavailable, '^ZYB_UPSTREAM_HTTP_429$'):
                zyb_search._post_search(config, b'photo')
            self.assertEqual(zyb_search._rate_until, 100+zyb_search.RATE_LIMIT_COOLDOWN)
            response.getheader.assert_not_called()
            with self.assertRaisesRegex(zyb_search.ZybUnavailable, '^ZYB_RATE_LIMIT_WAIT$'):
                zyb_search._post_search(config, b'photo')
            factory.assert_called_once()
            clock[0] = zyb_search._rate_until
            response.status = 429
            response.getheader.return_value = '17'
            with self.assertRaisesRegex(zyb_search.ZybUnavailable, '^ZYB_HTTP_429$'):
                zyb_search._post_search(config, b'photo')
            self.assertEqual(zyb_search._rate_until, clock[0]+17)

    def test_unknown_does_not_reset_known_degradation_time(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            photo = root/'known.jpg'
            photo.write_bytes(b'known')
            digest = sha256(photo.read_bytes()).hexdigest()
            settings = SimpleNamespace(data_dir=root, db_path=root/'history.db')
            config = zyb_search.ZybConfig(enabled=True, allow_image_upload=True)
            search.remember_known_good(settings, photo, digest, 'known text')
            state = search._load_check(root)
            state.update(verdict='degraded', since=1, checked_at=1)
            search._save_check(root, state)
            with patch.object(search, 'search_originals', return_value=dict(images=[dict(status='UNAVAILABLE', error='ZYB_UPSTREAM_HTTP_429')])):
                result = search.search_check(settings, config)
                self.assertEqual(result['verdict'], 'unknown')
                self.assertEqual(result['since'], 1)
            state = search._load_check(root)
            state['checked_at'] = 1
            search._save_check(root, state)
            with patch.object(search, 'search_originals', return_value=dict(images=[dict(status='NO_MATCH')])), \
                    patch.object(search, '_known_good_from_history', return_value=None), patch.object(search.time, 'sleep'):
                self.assertEqual(search.search_check(settings, config)['since'], 1)
            search.remember_known_good(settings, photo, digest, 'known text', live_run=200)
            self.assertIsNone(search._load_check(root)['since'])
