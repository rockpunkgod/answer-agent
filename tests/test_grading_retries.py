import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from helpdesk.autopilot import grading
from helpdesk.autopilot.pipeline import PipelineMixin


class GradingRetries(unittest.TestCase):
    def test_different_complete_objects_require_another_read(self):
        first = '{"materials":[{"material":"first","items":[]}]}'
        second = '{"materials":[{"material":"second","items":[]}]}'
        self.assertEqual(grading._json(first + '\n' + first), json.loads(first))
        for extra in (second, first[:-1]):
            with self.subTest(extra=extra), self.assertRaises(grading.RetryableGradeError):
                grading._json(first + '\n' + extra)

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.settings = SimpleNamespace(data_dir=self.directory, u2_model='test', u2_enabled=True,
                                        max_attempts=6, answer_deadline_minutes=60)
        self.catalog = []
        self.saved = []

    def photo(self, number, status=None, **fields):
        path = self.directory / f'{number}.jpg'
        path.write_bytes(bytes([number]))
        key = grading._grade_key(path, self.settings)
        self.catalog.append(dict(id=number, question_id=1, image_number=number, image_path=str(path)))
        if status:
            self.saved.append(dict(message_id=number, image=99, status=status, source_key=key,
                                   attempt=1, materials=[], **fields))
        return self.directory / 'u2-grade' / (key + '.json')

    def grade(self, *, key=True, deadline=None):
        payload = dict(id=1, image_catalog=self.catalog, grading=dict(images=self.saved))
        with patch.object(grading, 'credentials', return_value=key):
            return grading.grade(payload, self.settings, retry_deadline=deadline)

    def test_terminal_failure_still_checks_the_matching_disk_cache(self):
        cached = self.photo(1, 'FAILED', retryable=False, error='HTTP_401')
        self.photo(2, 'FAILED', retryable=False, error='HTTP_401')
        cached.parent.mkdir()
        cached.write_text(json.dumps(dict(status='GRADED', materials=[dict(material='cached', items=[])])))
        with patch.object(grading, '_upright', side_effect=AssertionError('unexpected cloud read')):
            for key in (True, False):
                result = self.grade(key=key)
                one, two = result['images']
                self.assertEqual((result['status'], one['image'], one['status'], two['status']),
                                 ('PARTIAL', 1, 'GRADED', 'FAILED'))
                self.assertTrue(one['reused'])
                self.assertEqual(one['materials'][0]['material'], 'cached')
                self.assertEqual(two['attempt'], 1)

    def test_late_retry_keeps_success_and_allows_first_read_of_a_new_photo(self):
        self.photo(1, 'GRADED')
        self.photo(2, 'FAILED', retryable=True, error='U2_INVALID_JSON')
        self.photo(3)
        pipeline = PipelineMixin()
        pipeline.settings, pipeline.store = self.settings, Mock()
        row = dict(id=1, created_at='1970-01-01T00:00:01+00:00')
        pipeline.store.get.return_value = None
        self.assertEqual(pipeline._grading_deadline(row), 721)
        pipeline.store.get.return_value = 1000
        deadline = pipeline._grading_deadline(row)
        self.assertEqual(deadline, 1720)
        pipeline.store.get.assert_called_with('deadline_from:1')
        with patch.object(grading.time, 'time', return_value=deadline), \
                patch.object(grading, '_upright', return_value='fresh photo') as opened, \
                patch('helpdesk.autopilot.cloze_table.read', return_value=dict(materials=[])):
            result = self.grade(deadline=deadline)
        opened.assert_called_once_with(self.catalog[2]['image_path'])
        self.assertEqual(result['status'], 'PARTIAL')
        self.assertTrue(result['retry_budget_expired'])
        self.assertNotIn('retry_seconds', result)
        saved, late, fresh = result['images']
        self.assertEqual((saved['status'], saved['image'], saved['reused']), ('GRADED', 1, True))
        self.assertEqual((late['status'], late['error'], late['attempt']), ('FAILED', 'U2_INVALID_JSON', 1))
        self.assertEqual((fresh['status'], fresh['attempt']), ('GRADED', 1))
