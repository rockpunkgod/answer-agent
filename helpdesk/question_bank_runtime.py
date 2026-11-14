"""One optional upload loop over existing reviewed tasks and audit records."""
import json
from hashlib import sha256
from pathlib import Path
from threading import Event, Lock, Thread
from .question_bank import QuestionBank, REPOSITORY
from .storage import Store, encode, now

SETTING = 'question_bank_enabled'
EVENT = 'QUESTION_BANK_UPLOADED'


class QuestionBankRuntime:
    def __init__(self, database, config=None, *, bank=None):
        self.database = database
        self.bank = bank
        self.configured = bool(config)
        self.config_sha256 = sha256(Path(config).read_bytes()).hexdigest() if config else None
        if config:
            data = json.loads(Path(config).read_text(encoding='utf-8'))
            if set(data) != {'repository', 'approved_roots'} or data['repository'] != REPOSITORY:
                raise ValueError('题库仅支持已授权的远端仓库与本地批准目录')
            roots = data['approved_roots']
            if not isinstance(roots, list) or not roots or any(not Path(p).resolve(strict=True).is_dir() for p in roots):
                raise ValueError('题库批准目录无效')
            self.bank = bank or QuestionBank(roots)
        self.lock = Lock()
        self.wake = Event()
        self.stop = Event()
        self.pause_requested = Event()
        self.thread = None
        self.state = 'IDLE' if self.configured else 'NOT_CONFIGURED'
        self.last_result = None
        self.error_type = None

    def enabled(self, store):
        row = store.one('SELECT value FROM settings WHERE key=?', (SETTING,))
        return self.configured and bool(row and row[0] == 'true')

    def snapshot(self, store):
        with self.lock:
            return {'configured': self.configured, 'enabled': self.enabled(store), 'state': self.state,
                    'configuration_sha256': self.config_sha256,
                    'repository': REPOSITORY, 'last_result': self.last_result, 'error_type': self.error_type}

    def control(self, store, enabled):
        if enabled and not self.configured:
            raise ValueError('尚未配置题库批准目录')
        with store.transaction():
            store.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                          (SETTING, 'true' if enabled else 'false'))
        self.wake.set()

    def tick(self, store):
        if not self.enabled(store):
            return
        if not store.one("SELECT name FROM sqlite_master WHERE name='operator_tasks'"):
            return
        # No callbacks, LLM, or ACK dependency. At most one item per iteration.
        row = store.one('''SELECT t.id FROM operator_tasks t WHERE t.label='SOURCE_MESSAGE'
            AND NOT EXISTS(SELECT 1 FROM audit a WHERE a.event=? AND json_extract(a.details,'$.task_id')=t.id)
            ORDER BY t.reviewed_at LIMIT 1''', (EVENT,))
        if not row:
            return
        from .source_question_tasks import validate_reviewed_source_task
        task = validate_reviewed_source_task(store, row[0])
        payload = json.loads(task[2]['payload'])
        with self.lock:
            self.state = 'UPLOADING'
        result = self.bank.upload(payload)
        with store.transaction():
            store.execute('INSERT INTO audit(event,details,created_at) VALUES(?,?,?)',
                          (EVENT, encode({'task_id': row[0], **result}), now()))
        with self.lock:
            self.state, self.last_result, self.error_type = result['state'], result, None

    def start(self):
        if not self.configured:
            return
        self.thread = Thread(target=self._run, name='question-bank-upload', daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stop.is_set():
            self.wake.clear()
            if self.pause_requested.is_set():
                self.wake.wait()
                continue
            store = Store(self.database)
            try:
                if self.enabled(store):
                    self.tick(store)
            except Exception as error:
                # Fail once then wait for an explicit retry; never tight-loop network errors.
                self.control(store, False)
                with self.lock:
                    self.state, self.error_type = 'NEEDS_REVIEW', type(error).__name__
            finally:
                store.close()
            self.wake.wait(15)

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread:
            self.thread.join(1)
