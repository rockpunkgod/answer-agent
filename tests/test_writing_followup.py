"""Replay the original writing material and receipt ranges without contacting a model."""
from contextlib import contextmanager
import json
import sqlite3
from types import SimpleNamespace
import unittest

from helpdesk.autopilot import writing_followup as repair, writing_units as writing
from helpdesk.autopilot.config import load


class Snapshot:
    def __init__(self, db):
        self.db = db
        db.row_factory = sqlite3.Row

    def all(self, sql, args=()):
        return [dict(r) for r in self.db.execute(sql, args)]

    def one(self, sql, args=()):
        row = self.db.execute(sql, args).fetchone()
        return dict(row) if row else None

    def get(self, key, default=None):
        entry = self.one('SELECT value FROM kv WHERE key=?',(key,))
        return json.loads(entry['value']) if entry else default

    @contextmanager
    def tx(self):
        with self.db:
            yield self.db


class Requests(unittest.TestCase):
    def test_counts_belong_to_current_writing_request(self):
        def text(value, role):
            return dict(kind='text', text=value, role=role)
        recovered = text('老师，这有两篇作文需要批改','context')
        stale = text('我上周那四篇作文还没有改过','context')
        photo = dict(kind='image', id=13, role='student')
        self.assertEqual(writing.words(dict(parts=[photo, stale, recovered])), recovered['text'])
        for own in ('这次只批一篇作文', '讲语法填空第61题'):
            self.assertEqual(writing.words(dict(parts=[photo, stale, recovered, text(own,'student')])), own)
        self.assertEqual(writing.words(dict(parts=[stale, recovered])), '')


class WritingHistory(unittest.TestCase):
    def setUp(self):
        path = load().db_path
        if not path.is_file():
            self.skipTest('No local question history')
        source = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        try:
            source.backup(db)
        finally:
            source.close()
        self.store = Snapshot(db)
        self.settings = SimpleNamespace(writing_vision=True)
        src = self.store.one('SELECT text FROM messages WHERE id=1847')
        if not src or 'Broken Hill' not in (src['text'] or ''):
            self.skipTest('Recorded writing case is unavailable')

    def question(self, qid):
        return self.store.one('SELECT * FROM questions WHERE id=?',(qid,))

    def photo(self, mid, n):
        p = self.store.one('SELECT * FROM messages WHERE id=?',(mid,))
        p['image_number'] = n
        if not writing.source_photo(p):
            self.skipTest('Original writing picture is unavailable')
        return p

    def test_delivered_slice_and_teacher_message(self):
        for qid, start, end in ((56,24,36), (124,0,9)):
            row = self.question(qid)
            u = next(u for u in repair.saved_units(row) if u['kind'] == '读后续写')
            frozen = json.loads(row['answer_messages'])
            for cursor in (start, min(start+2,end), end):
                self.store.db.execute('UPDATE questions SET sent_segments=? WHERE id=?',(cursor,qid))
                actual = repair.delivered_essay(self.store,row,u)
                self.assertEqual(actual['body'] if actual else '', '\n\n'.join(frozen[start:cursor]))
            if qid == 124:
                self.assertIn('重新帮你看一下',actual['teacher'])
                self.assertIn('这个读后续写也找不到脉络',actual['request'])

    def test_bidirectional_catalog_with_unrelated_task_and_wrong_essay(self):
        prompt = self.photo(1847,3)
        for kind, mid in [('应用文',1846),('读后续写',1840)]:
            draft = self.photo(mid,1)
            other = self.photo(814,2)
            self.assertTrue(repair.draft_page(kind,prompt['text'],draft,None))
            self.assertFalse(repair.draft_page(kind,prompt['text'],other,None))
            # Replay an older non-writing task that included this same student's
            # draft: remove the inventory, preserving its original photo and student.
            self.store.db.execute("UPDATE questions SET context_plan='{}' WHERE id IN (124,125)")
            target = self.question(126)
            unit = dict(kind=kind,label=kind,status='pending',source_prompt=[[1847,'题面']],source_draft=[],prompt=[[3,'题面']],draft=[])
            pay = dict(image_catalog=[draft,other,prompt],parts=[prompt])
            out = writing.pair_across(self.store,target,pay,[unit],None)[0]
            self.assertEqual(out['source_draft'][0][0],mid)
            elsewhere = dict(draft,question_id=987654321)
            out = writing.pair_across(self.store,target,dict(pay,image_catalog=[elsewhere,prompt]),[unit],None)[0]
            self.assertFalse(out['source_draft'])
            draft_unit = dict(unit,source_prompt=[],source_draft=[[mid,'习作']],prompt=[],draft=[[1,'习作']])
            self.assertEqual(writing.pair_across(self.store,target,pay,[draft_unit],None)[0]['source_prompt'][0][0],1847)

    def test_distinct_written_topics_and_cropped_paragraph_starters(self):
        for kind, pairs in [('应用文',[(908,909),(1642,1643),(1847,1846)]),
                            ('读后续写',[(849,814),(1272,1273),(1847,1840)])]:
            for prompt, correct in pairs:
                for _, draft in pairs:
                    with self.subTest(kind=kind,prompt=prompt,draft=draft):
                        matched = repair.draft_page(kind,self.photo(prompt,1)['text'],self.photo(draft,2),None)
                        self.assertEqual(matched,correct == draft)

    def test_followup_queue_is_idempotent_and_preserves_sources(self):
        row = self.question(124)
        prompt = self.photo(1847,1)
        # Reader recovery originally found this photo for #124; an operator then
        # moved it into #126. Restore only that earlier ownership in the copy.
        self.store.db.execute('UPDATE messages SET question_id=124 WHERE id=1847')
        ctx = json.loads(row['context_plan'])
        new = repair.queue_known_repair(self.store,row,ctx,self.settings)
        self.assertIsInstance(new,int)
        self.assertIsNone(repair.queue_known_repair(self.store,row,ctx,self.settings))
        follow = self.question(new)
        self.assertEqual((follow['status'],follow['ack_state']),('CLASSIFIED','SENT'))
        task, = json.loads(follow['plan'])
        self.assertEqual(task['type'],'读后续写')
        u = task['unit']
        self.assertIn('重新帮你看一下',u['paired_from']['delivered']['teacher'])
        self.assertEqual([u['source_prompt'][0][0],u['source_draft'][0][0]],[1847,1840])
        self.assertEqual(self.store.one('SELECT question_id FROM messages WHERE id=1847')['question_id'],124)
        # A normal later request can still take ownership if the earlier queue
        # was cancelled before the writing correction actually left.
        later = dict(row,id=new+1)
        self.assertEqual(repair.already_repaired(self.store,later,[u]), {0})
        self.store.db.execute("UPDATE questions SET status='SKIPPED',sent_segments=0 WHERE id=?", (new,))
        self.assertEqual(repair.already_repaired(self.store,later,[u]), set())

    def test_unchecked_photo_job_preserves_parent_and_survives_restart(self):
        from helpdesk.autopilot.pipeline import PipelineMixin
        parent = self.question(79)
        photos = [1272,1273]
        self.assertEqual(self.store.get('supplement_of:82'),79)
        # The existing legacy child remains usable and won't be queued twice.
        self.assertIsNone(repair.queue_unchecked(self.store,parent,photos,parent['ack_at']))
        worker = PipelineMixin()
        worker.store = self.store
        worker.settings = load()
        legacy = worker.question_payload(self.question(82))
        self.assertEqual([p['id'] for p in writing.current_photos(legacy)],photos)
        self.assertNotIn('writing_recheck_photos',legacy)
        # Rewind the archive copy to the original pre-move ownership.
        self.store.db.execute("DELETE FROM kv WHERE key='supplement_of:82'")
        self.store.db.execute('UPDATE messages SET question_id=79 WHERE id IN (1272,1273)')
        new, referenced = repair.queue_unchecked(self.store,parent,[*photos,1272,1840],parent['ack_at'])
        self.assertEqual(referenced,photos)
        self.assertIsNone(repair.queue_unchecked(self.store,parent,photos,parent['ack_at']))
        self.assertEqual(self.store.all('SELECT id FROM messages WHERE question_id=?',(new,)),[])
        self.assertEqual([r['question_id'] for r in self.store.all('SELECT question_id FROM messages WHERE id IN (1272,1273)')],[79,79])
        for _ in range(2):
            payload = worker.question_payload(self.question(new))
            self.assertEqual(payload['writing_recheck_photos'],photos)
            target = writing.current_photos(payload)
            self.assertEqual([p['id'] for p in target],photos)
            self.assertEqual([p['question_id'] for p in target],[79,79])
            self.assertEqual(len({p['id'] for p in payload['image_catalog']}),len(payload['image_catalog']))
            saved = dict(catalog_ids=[p['id'] for p in payload['image_catalog']],writing_recheck_photos=photos)
            self.store.db.execute("UPDATE questions SET status='CLASSIFIED',context_plan=? WHERE id=?", (json.dumps(saved),new))
        self.store.db.execute("UPDATE messages SET question_id=NULL,role='recalled' WHERE id=1272")
        self.assertEqual(worker.question_payload(self.question(new))['writing_recheck_photos'],[1273])
