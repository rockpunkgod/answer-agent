"""Quote provenance and per-passage prompt isolation. The optional historical replay is read-only."""
import json
import sqlite3
import unittest
from types import SimpleNamespace

from helpdesk.autopilot.brain import DeepSeek, bind_quoted_reading
from helpdesk.autopilot.config import load
from helpdesk.autopilot.pipeline import PipelineMixin
from helpdesk.autopilot.quote_context import resolve_quotes


class QueryStore:
    def __init__(self, db):
        self.db = db
        db.row_factory = sqlite3.Row

    def all(self, query, args):
        return [dict(r) for r in self.db.execute(query, args)]

    def one(self, query, args):
        row = self.db.execute(query, args).fetchone()
        return dict(row) if row else None

    def get(self, key):
        row = self.db.execute('SELECT value FROM kv WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else None


class QuoteBoundaries(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE messages (id INTEGER, group_name TEXT, sender TEXT, side TEXT, role TEXT,
                                   kind TEXT, text TEXT, question_id INTEGER, seen_at TEXT);
            CREATE TABLE questions (id INTEGER, group_name TEXT, status TEXT, answer TEXT, answer_messages TEXT,
                                    sent_segments INTEGER, created_at TEXT, sent_at TEXT);
        """)
        self.store = QueryStore(self.db)
        self.settings = SimpleNamespace(self_display_name='本群陈老师', max_message_chars=480)
        self.now = '2026-11-23T20:00:00+09:00'
        self.earlier = '2026-11-23T19:00:00+09:00'
        self.later = '2026-11-23T21:00:00+09:00'
        self.row = dict(id=20, group_name='A', created_at=self.now)
        self.body = 'Only the final paragraph of the passage explains the difference between these two options.'

    def receipts(self, *entries, group='A'):
        self.db.execute('INSERT OR REPLACE INTO kv VALUES (?,?)', ('send_ledger:' + group, json.dumps(entries)))

    def receipt(self, qid, text, at):
        return dict(question_id=qid, text=text, kind='answer', at=at)

    def quote(self, text, sender='本群陈老师'):
        part = dict(id=60, text='这里为什么？', seen_at=self.now, quote=json.dumps(dict(sender=sender, text=text)))
        links = resolve_quotes(self.store, self.settings, self.row, [part])
        return links, part['quoted']

    def test_identity_group_time_and_same_question(self):
        self.receipts(self.receipt(12, self.body, self.later), self.receipt(22, self.body, self.earlier),
                      self.receipt(20, self.body, self.earlier), {'kind': 'answer', 'question_id': 9, 'text': self.body})
        self.receipts(self.receipt(11, self.body, self.earlier), group='B')
        # The OCR dropped one letter within a long prefix. A confirmed same-question
        # answer is usable, but can't add the question as its own history item.
        links, source = self.quote(self.body[:33] + self.body[34:70])
        self.assertEqual((links, source['question_id'], source['text']), ([], 20, self.body))
        self.assertEqual(self.quote(self.body, sender='另一位老师')[1]['source'], 'unresolved')
        self.receipts(self.receipt(12, self.body, self.later))
        self.assertEqual(self.quote(self.body)[1]['source'], 'unresolved')

    def test_ambiguity_and_invalid_quote(self):
        self.receipts(self.receipt(5, self.body, self.earlier), self.receipt(9, self.body, self.earlier))
        self.assertEqual(self.quote(self.body)[1]['source'], 'unresolved')
        self.assertEqual(self.quote(self.body[:32] + self.body[33:64])[1]['source'], 'unresolved')
        for raw in ('bad JSON', '[{}]', '42', '{"sender":[],"text":"some text"}'):
            parts = [dict(id=42, text='追问', quote=raw)]
            self.assertEqual(resolve_quotes(self.store, self.settings, self.row, parts), [])
            self.assertNotIn('quoted', parts[0])

    def test_old_right_side_bubble_and_epoch_completion(self):
        from datetime import datetime
        epoch = str(datetime.fromisoformat(self.later).timestamp())
        self.db.execute('INSERT INTO questions VALUES (7,?,?,?,?,?,?,?)',
                        ('A', 'SENT', self.body, json.dumps([self.body]), 1, self.earlier, epoch))
        self.db.execute("INSERT INTO questions VALUES (4,'A','SENT','unknown','broken',1,?,?)", (self.earlier, self.earlier))
        self.assertEqual(self.quote(self.body)[1]['source'], 'unresolved')
        self.db.execute("INSERT INTO messages VALUES (21,'A','','right','self','text',?,NULL,?)", (self.body, self.later))
        self.assertEqual(self.quote(self.body)[1]['source'], 'unresolved')
        self.db.execute('UPDATE messages SET seen_at=?', (self.earlier,))
        self.assertEqual(self.quote(self.body)[0], [7])
        self.db.execute("INSERT INTO questions SELECT 8,group_name,status,answer,answer_messages,sent_segments,created_at,sent_at "
                        "FROM questions WHERE id=7")
        self.assertEqual(self.quote(self.body)[1]['source'], 'unresolved')


class RecordedQuoteReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.settings = load()
        path = cls.settings.db_path
        if not path.is_file():
            raise unittest.SkipTest('No local question history')
        db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
        cls.addClassCleanup(db.close)
        cls.store = QueryStore(db)
        cls.pipeline = PipelineMixin()
        cls.pipeline.store = cls.store
        cls.pipeline.settings = cls.settings

    def payload(self, qid, message_id, snippet):
        msg = self.store.one('SELECT text, quote FROM messages WHERE id=? AND question_id=?', (message_id, qid))
        if not msg or snippet not in (msg['text'] or '') or not msg['quote']:
            self.skipTest('This saved exchange is unavailable')
        row = self.store.one('SELECT * FROM questions WHERE id=?', (qid,))
        return row, self.pipeline.question_payload(row)

    def test_sources_and_receipts(self):
        for qid, mid, original, snippet in [(26,416,23,'instead'), (71,1106,70,'27题'), (74,1152,73,'14题'),
                                            (133,2086,133,'25题'), (137,2038,136,'三化法'), (138,2051,135,'31选A')]:
            with self.subTest(question=qid):
                _, payload = self.payload(qid, mid, snippet)
                part = next(p for p in payload['parts'] if p['id'] == mid)
                self.assertEqual((part['quoted']['source'], part['quoted']['question_id']), ('answer', original))
                self.assertNotIn(qid, [h['id'] for h in payload['history']])

    def test_interrupted_answer_uses_the_version_visible_before_the_correction(self):
        from helpdesk.autopilot import vision
        _, payload = self.payload(133, 2086, '25题')
        old = self.store.one("SELECT text FROM messages WHERE id=2072 AND role='self'", ())
        reply = next(p['quoted'] for p in payload['parts'] if p['id'] == 2086)
        self.assertEqual((reply['source'], reply['question_id']), ('answer', 133))
        self.assertGreater(vision.similar(vision.text_key(reply['text']), vision.text_key(old['text'])), .98)

    def test_two_quotes_in_one_previous_question_stay_separate_in_model_input(self):
        row, payload = self.payload(71, 1106, '27题')
        self.assertEqual([h['id'] for h in payload['history']].count(70), 1)
        plans = json.loads(row['plan'])
        brain = DeepSeek(self.settings)
        for number, mid, other in [('27',1106,1107), ('35',1107,1106)]:
            with self.subTest(number=number):
                task = bind_quoted_reading(payload, next(t for t in plans if t['targets'] == number))
                self.assertEqual(task['quoted_messages'], [mid])
                # Isolate the conversation builder from the separate original-photo OCR regression.
                task['_reading_context'] = ''
                turns = brain.conversation(payload, task['type'], number, task=task, part=(1, 2))
                current = turns[-1]['content']
                prior = '\n'.join(t['content'] for t in turns if t['role'] == 'assistant')
                asked = {p['id']:p for p in payload['parts']}
                self.assertIn(asked[mid]['student_text'], current)
                self.assertIn(asked[mid]['quoted']['text'], prior)
                self.assertNotIn(asked[other]['student_text'], current)
                self.assertNotIn(asked[other]['quoted']['text'], current + prior)
