import base64
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from helpdesk.question_bank import QuestionBank, BankError, pack_question, git_blob


class Remote:
    def __init__(self):
        self.files, self.blobs, self.trees, self.commits = {}, {}, {}, {}
        self.head = None
        self.calls = []
        self.lost_response = False
        self.concurrent_update = False

    def __call__(self, method, path, data=None):
        self.calls.append((method, path, data))
        if path == '/git/ref/heads/main':
            if not self.head:
                raise BankError(409)
            return {'object': {'sha': self.head}}
        if path == '/git/matching-refs/heads/':
            raise BankError(409)
        if method == 'PUT':
            self.head = 'initial'
            self.trees['initial-tree'] = {'README.md': 'readme-blob'}
            self.commits['initial'] = 'initial-tree'
            return {'commit': {'sha': self.head}}
        if path.startswith('/git/commits/'):
            return {'tree': {'sha': self.commits[path.rsplit('/', 1)[1]]}}
        if path.startswith('/contents/'):
            folder, commit = path[len('/contents/'):].split('?ref=')
            tree = self.trees[self.commits[commit]]
            entries = [{'name': name.rsplit('/', 1)[1], 'sha': sha}
                       for name, sha in tree.items() if name.startswith(folder + '/')]
            if not entries:
                raise BankError(404)
            return entries
        if path == '/git/blobs':
            value = base64.b64decode(data['content'])
            sha = git_blob(value)
            self.blobs[sha] = value
            return {'sha': sha}
        if path == '/git/trees':
            key = 'tree-' + str(len(self.trees))
            tree = dict(self.trees[data['base_tree']])
            tree.update((item['path'], item['sha']) for item in data['tree'])
            self.trees[key] = tree
            return {'sha': key}
        if path == '/git/commits':
            key = 'commit-' + str(len(self.commits))
            self.commits[key] = data['tree']
            return {'sha': key}
        if path == '/git/refs/heads/main':
            assert data['force'] is False
            if self.concurrent_update:
                self.concurrent_update = False
                self.commits['other-writer'] = self.commits[self.head]
                self.head = 'other-writer'
                raise BankError(422)
            self.head = data['sha']
            if self.lost_response:
                self.lost_response = False
                raise BankError('RESULT_UNKNOWN')
            return {}
        raise AssertionError(path)


class QuestionBankTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.image = self.root / 'student-name-private.png'
        self.image.write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aXR8AAAAASUVORK5CYII='))
        self.payload = {'question_type': 'reading', 'passage': 'Anonymous exam passage.',
            'request_text': 'private student chat', 'sender_name': 'private student name',
            'attachments': [{'path': str(self.image), 'sha256': hashlib.sha256(self.image.read_bytes()).hexdigest(),
                             'provenance': 'private room and message identifiers'}]}

    def test_remote_only_atomic_commit_dedup_privacy_and_readback(self):
        api = Remote()
        bank = QuestionBank([self.root], api=api)
        before = set(self.root.iterdir())
        result = bank.upload(self.payload)
        self.assertEqual(result['state'], 'COMMITTED')
        self.assertEqual(set(self.root.iterdir()), before)
        files = api.trees[api.commits[api.head]]
        self.assertIn('README.md', files)
        exported = json.loads(next(v for v in api.blobs.values() if v.startswith(b'{')))
        self.assertNotIn('request_text', exported)
        self.assertNotIn('sender_name', exported)
        self.assertNotIn('private', json.dumps(exported))
        commits = len(api.commits)
        self.assertEqual(bank.upload(self.payload)['state'], 'ALREADY_PRESENT')
        self.assertEqual(len(api.commits), commits)
        self.assertTrue(any('?ref=commit-' in path for _, path, _ in api.calls))

    def test_changed_image_and_outside_root_stop_before_network(self):
        api = Remote()
        with self.assertRaises(ValueError):
            QuestionBank([self.root / 'missing'], api=api).upload(self.payload)
        self.image.write_bytes(b'changed')
        with self.assertRaises(ValueError):
            QuestionBank([self.root], api=api).upload(self.payload)
        self.assertEqual(api.calls, [])

    def test_unknown_write_response_reconciles_without_second_commit(self):
        api = Remote()
        api.lost_response = True
        result = QuestionBank([self.root], api=api).upload(self.payload)
        self.assertEqual(result['state'], 'ALREADY_PRESENT')
        self.assertEqual(sum(path == '/git/commits' for _, path, _ in api.calls), 1)

    def test_concurrent_writer_preserved_without_force(self):
        api = Remote()
        api.concurrent_update = True
        result = QuestionBank([self.root], api=api).upload(self.payload)
        self.assertEqual(result['state'], 'COMMITTED')
        writes = [data for _, path, data in api.calls if path == '/git/commits']
        self.assertEqual(writes[-1]['parents'], ['other-writer'])

    def test_content_change_changes_bank_identity(self):
        first, _ = pack_question(self.payload, [self.root])
        second, _ = pack_question({**self.payload, 'passage': 'Corrected passage.'}, [self.root])
        self.assertNotEqual(first, second)

    def test_missing_credential_does_not_prompt_or_print_secret(self):
        from helpdesk.question_bank import credential
        with patch.dict('os.environ', {}, clear=True), patch('helpdesk.question_bank.subprocess.run', side_effect=OSError):
            with self.assertRaisesRegex(BankError, 'CREDENTIAL_UNAVAILABLE'):
                credential()


class BankRuntimeTests(unittest.TestCase):
    def test_existing_reviewed_task_flows_to_existing_audit_once(self):
        from helpdesk.question_bank_runtime import QuestionBankRuntime, EVENT
        from helpdesk.question_bank import REPOSITORY
        from helpdesk.storage import Store
        from contextlib import closing
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = root / 'bank.local.json'
            config.write_text(json.dumps({'repository': REPOSITORY, 'approved_roots': [folder]}))
            bank = Mock()
            bank.upload.return_value = {'state': 'COMMITTED', 'commit': 'verified-test-commit', 'content_sha256': 'hash'}
            runtime = QuestionBankRuntime(root / 'business.db', config, bank=bank)
            with closing(Store(root / 'business.db')) as store:
                store.execute('CREATE TABLE operator_tasks(id TEXT, label TEXT, reviewed_at TEXT)')
                store.execute("INSERT INTO operator_tasks VALUES('source-task','SOURCE_MESSAGE','2026-11-06')")
                store.execute("INSERT INTO operator_tasks VALUES('test-task','OPERATOR_TEST','2026-11-06')")
                runtime.tick(store)
                bank.upload.assert_not_called()
                runtime.control(store, True)
                receipt = (None, None, {'payload': json.dumps({'passage': 'Verified material'})})
                with patch('helpdesk.source_question_tasks.validate_reviewed_source_task', return_value=receipt) as validate:
                    runtime.tick(store)
                    runtime.tick(store)
                    validate.assert_called_once_with(store, 'source-task')
                bank.upload.assert_called_once_with({'passage': 'Verified material'})
                self.assertEqual(store.one('SELECT COUNT(*) FROM audit WHERE event=?', (EVENT,))[0], 1)
                self.assertEqual(runtime.snapshot(store)['state'], 'COMMITTED')

    def test_upload_failure_pauses_without_success_receipt_or_automatic_retry(self):
        from helpdesk.question_bank_runtime import QuestionBankRuntime, EVENT
        from helpdesk.question_bank import REPOSITORY
        from helpdesk.storage import Store
        from contextlib import closing
        from unittest.mock import Mock
        import time
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = root / 'bank.local.json'
            config.write_text(json.dumps({'repository': REPOSITORY, 'approved_roots': [folder]}))
            runtime = QuestionBankRuntime(root / 'business.db', config, bank=Mock())
            with closing(Store(root / 'business.db')) as store:
                runtime.control(store, True)
            runtime.tick = Mock(side_effect=BankError('RESULT_UNKNOWN'))
            runtime.start()
            try:
                deadline = time.monotonic() + 3
                while runtime.state != 'NEEDS_REVIEW' and time.monotonic() < deadline:
                    time.sleep(.01)
                with closing(Store(root / 'business.db')) as store:
                    self.assertFalse(runtime.enabled(store))
                    self.assertEqual(store.one('SELECT COUNT(*) FROM audit WHERE event=?', (EVENT,))[0], 0)
                self.assertEqual(runtime.tick.call_count, 1)
            finally:
                runtime.close()
