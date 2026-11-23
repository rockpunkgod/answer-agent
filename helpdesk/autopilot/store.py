"""SQLite state: group switches, seen messages, questions and an event log."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import math
import sqlite3
import threading


def event_timestamp(value):
    """Historical sent_at can be epoch seconds; newer delivery records use ISO with offset."""
    try:
        stamp = float(value)
    except (TypeError, ValueError):
        try:
            stamp = datetime.fromisoformat(value).timestamp()
        except (TypeError, ValueError, OSError, OverflowError):
            return None
    return stamp if math.isfinite(stamp) else None

SCHEMA = '''
CREATE TABLE IF NOT EXISTS groups(
  name TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0, initialized INTEGER NOT NULL DEFAULT 0,
  last_ok_at TEXT, last_error TEXT, error_count INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, group_name TEXT NOT NULL, side TEXT, sender TEXT, kind TEXT,
  fingerprint TEXT, text TEXT, image_path TEXT, role TEXT, question_id INTEGER, seen_at TEXT);
CREATE INDEX IF NOT EXISTS messages_group ON messages(group_name, id);
CREATE INDEX IF NOT EXISTS messages_question ON messages(question_id, id);
CREATE TABLE IF NOT EXISTS questions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, group_name TEXT NOT NULL, student TEXT NOT NULL,
  status TEXT NOT NULL, created_at TEXT, updated_at REAL, kind TEXT, targets TEXT, reason TEXT,
  answer TEXT, ack_state TEXT NOT NULL DEFAULT 'PENDING', attempts INTEGER NOT NULL DEFAULT 0,
  next_try_at REAL NOT NULL DEFAULT 0, last_error TEXT, sent_at TEXT, send_started_at TEXT,
  summary TEXT, check_note TEXT, sent_segments INTEGER NOT NULL DEFAULT 0, ack_at REAL,
  context_searched INTEGER NOT NULL DEFAULT 0, plan TEXT);
CREATE INDEX IF NOT EXISTS questions_status ON questions(status, group_name);
CREATE INDEX IF NOT EXISTS questions_student ON questions(group_name, student, id);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, level TEXT, text TEXT);
'''


def now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds')


class Store:
    def __init__(self, path):
        self.path = str(path)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(self.path, check_same_thread=False, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=NORMAL')
        self.db.executescript(SCHEMA)
        columns = {row[1] for row in self.db.execute('PRAGMA table_info(questions)')}
        for name, kind in (('summary', 'TEXT'), ('check_note', 'TEXT'), ('sent_segments', 'INTEGER NOT NULL DEFAULT 0'), ('ack_at', 'REAL'), ('context_searched', 'INTEGER NOT NULL DEFAULT 0'), ('plan', 'TEXT')):
            if name not in columns:
                self.db.execute(f'ALTER TABLE questions ADD COLUMN {name} {kind}')
        if 'search_result' not in columns:
            self.db.execute('ALTER TABLE questions ADD COLUMN search_result TEXT')
        for name in ('intent_result', 'context_plan', 'grading'):
            if name not in columns:
                self.db.execute(f'ALTER TABLE questions ADD COLUMN {name} TEXT')
        event_columns = {row[1] for row in self.db.execute('PRAGMA table_info(events)')}
        if 'question_id' not in event_columns:
            self.db.execute('ALTER TABLE events ADD COLUMN question_id INTEGER')
        if 'group_name' not in event_columns:
            self.db.execute('ALTER TABLE events ADD COLUMN group_name TEXT')
        self.db.execute('CREATE INDEX IF NOT EXISTS events_question ON events(question_id)')
        if 'quote' not in {row[1] for row in self.db.execute('PRAGMA table_info(messages)')}:
            self.db.execute('ALTER TABLE messages ADD COLUMN quote TEXT')   # JSON: quoted sender/text
        if 'answer_messages' not in columns:
            self.db.execute('ALTER TABLE questions ADD COLUMN answer_messages TEXT')

    @contextmanager
    def tx(self):
        with self._lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                yield self.db
            except BaseException:
                self.db.execute('ROLLBACK')
                raise
            else:
                self.db.execute('COMMIT')

    def all(self, sql, args=()):
        with self._lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        with self._lock:
            row = self.db.execute(sql, args).fetchone()
            return dict(row) if row is not None else None

    def run(self, sql, args=()):
        with self._lock:
            return self.db.execute(sql, args)

    # ---- key/value ----------------------------------------------------
    def get(self, key, default=None):
        row = self.one('SELECT value FROM kv WHERE key=?', (key,))
        return json.loads(row['value']) if row else default

    def put(self, key, value):
        self.run('INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                 (key, json.dumps(value, ensure_ascii=False)))

    # ---- events ---------------------------------------------------------
    def event(self, level, text, question_id=None, group=None):
        self.run('INSERT INTO events(at,level,text,question_id,group_name) VALUES(?,?,?,?,?)',
                 (now_iso(), level, text[:2000], question_id, group))
        self.run('DELETE FROM events WHERE id < (SELECT MAX(id) - 5000 FROM events)')

    # ---- live activity (shown as “后台正在做”) ------------------------------
    def activity(self, slot, what, group=None, question_id=None):
        import time as _time
        self.put('activity:' + slot, dict(what=what, group=group, question_id=question_id, since=_time.time()))

    def activity_done(self, slot):
        self.run('DELETE FROM kv WHERE key=?', ('activity:' + slot,))

    # ---- groups ---------------------------------------------------------
    def ensure_groups(self, names, initial):
        for name in names:
            self.run('INSERT OR IGNORE INTO groups(name,enabled) VALUES(?,?)', (name, 1 if initial.get(name) else 0))

    def set_enabled(self, name, enabled):
        cur = self.run('UPDATE groups SET enabled=?, error_count=0, retry_at=0 WHERE name=?', (1 if enabled else 0, name))
        if not cur.rowcount:
            self.run('INSERT INTO groups(name,enabled) VALUES(?,?)', (name, 1 if enabled else 0))

    def groups(self):
        return self.all('SELECT * FROM groups ORDER BY rowid')
