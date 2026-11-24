import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path

from helpdesk.autopilot.config import load
from helpdesk.autopilot.excerpt_claims import repair_excerpt_claims, sync_excerpt_summary


class ExcerptClaims(unittest.TestCase):
    def archived(self, qid, selection):
        path = load().db_path
        if not path.is_file():
            self.skipTest('Original archive unavailable')
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            row = db.execute('select plan,context_plan,group_name,summary from questions where id=?', (qid,)).fetchone()
            if not row:
                self.skipTest('Work order unavailable')
            task = next(t for t in json.loads(row[0]) if t['type'] == '阅读理解')
            photos = []
            for n in task['images']:
                mid = json.loads(row[1])['catalog_ids'][n-1]
                picture = db.execute('select image_path,text from messages where id=?', (mid,)).fetchone()
                if not picture or not Path(picture[0]).is_file():
                    self.skipTest('Original photo unavailable')
                photos.append(dict(image_path=picture[0], text=picture[1], image_number=n))
            entries = json.loads(db.execute('select value from kv where key=?', ('send_ledger:' + row[2],)).fetchone()[0])
        sent = sorted((e for e in entries if e.get('question_id') == qid and e.get('kind') == 'answer'), key=lambda e:e['index'])
        return dict(image_catalog=photos), task, '\n'.join(sent[i-1]['text'] for i in selection), row[3]

    def test_sent_paragraph_locations(self):
        for qid, lines, expected, kept in [(115, range(1, 8), ['第四段写 It feels', '第五段写咖啡馆'], '所以这题定 D'),
                                             (120, range(1, 8), ['第二段有一句 Breaking new ground'], '所以这题是 B')]:
            payload, task, text, _ = self.archived(qid, lines)
            new, notes = repair_excerpt_claims(payload, task, text)
            self.assertEqual(len(notes), len(expected))
            for phrase in [*expected, kept]:
                self.assertIn(phrase, new)
            self.assertEqual(repair_excerpt_claims(payload, task, new), (new, []))
            quoted = '学生问：“' + text.splitlines()[4 if qid == 115 else 0] + '”'
            self.assertEqual(repair_excerpt_claims(payload, task, quoted), (quoted, []))

    def test_missing_page_changes_only_named_or_numbered_candidate_rows(self):
        payload, task, body, summary = self.archived(122, range(8, 13))
        new, notes = repair_excerpt_claims(payload, task, body)
        self.assertEqual(len(notes), 2)
        self.assertEqual(new.count('暂作候选'), 2)
        self.assertIn('Matsumoto', new)
        self.assertEqual(repair_excerpt_claims(payload, task, new), (new, []))
        wanted = summary.replace('问 Mark Bowden 的那题 B He teaches people about body language', '问 Mark Bowden 的那题 待定'
                      ).replace('问 Joe Navarro 的书的那题 C Detect hidden emotions through body language', '问 Joe Navarro 的书的那题 待定')
        self.assertEqual(sync_excerpt_summary(payload, task, new, summary), (wanted, ['Bowden', 'Navarro']))
        self.assertEqual(sync_excerpt_summary(payload, task, new, wanted), (wanted, []))
        numeric = '1 D，2 B teaches people，3 C reads emotion，4 C scientists'
        self.assertEqual(sync_excerpt_summary(payload, task, new, numeric)[0], '1 D，2 待定，3 待定，4 C scientists')
        self.assertEqual(sync_excerpt_summary(payload, task, body, summary), (summary, []))
        self.assertEqual(repair_excerpt_claims(payload, dict(task, type='七选五'), body), (body, []))

    def test_direct_source_changes_the_evidence_not_the_answer(self):
        payload, task, body, summary = self.archived(122, range(8, 13))
        anchor = 'While the work of these experts attracts large audiences, many scientists are unsure whether their methods are reliable.'
        job = 'Mark Bowden teaches people to communicate through body language.'
        book = "Joe Navarro’s book helps readers detect hidden emotions through body language."
        for source, expected in [(job, ['Navarro']), (book, ['Bowden']), (job + ' ' + book, [])]:
            p = dict(payload, references=[dict(image=1, text=source + ' ' + anchor)])
            new, notes = repair_excerpt_claims(p, task, body)
            self.assertEqual(len(notes), 2)
            self.assertEqual(new.count('暂作候选'), len(expected))
            self.assertEqual(sync_excerpt_summary(p, task, new, summary)[1], expected)
            self.assertIn('Matsumoto', new)
        for rejected in [dict(image=2, text=job+' '+anchor), dict(image=1, text=job+' '+book),
                         dict(image=1, text=anchor+' What can we infer about Mark Bowden? B. '+job+' '+book),
                         dict(image=1, text='Mark Bowden says a friend teaches body language. '+anchor)]:
            self.assertEqual(repair_excerpt_claims(dict(payload, references=[rejected]), task, body)[0].count('暂作候选'), 2)
        record = dict(image=1, status='MATCHED', matches=[dict(candidate_id='verified')],
                      candidates=[dict(hint_id='verified', passage=job+' '+anchor), dict(hint_id='other', passage=book+' '+anchor)])
        from_cache = dict(payload, search_result=json.dumps(dict(images=[record])))
        checked = repair_excerpt_claims(from_cache, task, body)[0]
        self.assertEqual(sync_excerpt_summary(from_cache, task, checked, summary)[1], ['Navarro'])
