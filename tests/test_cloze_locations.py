import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from helpdesk.autopilot import cloze_locations as loc
from helpdesk.autopilot.config import load


class ClozeLocations(unittest.TestCase):
    def test_actual_delivered_paragraphs(self):
        path = load().db_path
        if not path.is_file():
            self.skipTest('Original archive unavailable')
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            q = db.execute('select plan,context_plan,group_name,sent_segments from questions where id=142').fetchone()
            if not q:
                self.skipTest('Original work order unavailable')
            task = next(t for t in json.loads(q[0]) if t['type'] == '完形填空')
            ids = json.loads(q[1])['catalog_ids']
            photos = []
            for n in task['images']:
                row = db.execute('select image_path from messages where id=?', (ids[n-1],)).fetchone()
                if not row or not Path(row[0]).is_file():
                    self.skipTest('Original paper unavailable')
                photos.append(dict(image_number=n, image_path=row[0]))
            entries = json.loads(db.execute('select value from kv where key=?', ('send_ledger:' + q[2],)).fetchone()[0])
        records = sorted((e for e in entries if e['kind'] == 'answer' and e['question_id'] == 142), key=lambda e: e['index'])
        if len(records) < q[3]:
            # The group's send ledger keeps the latest 300 receipts; later sends push #142 out.
            self.skipTest(f'#142 send ledger holds {len(records)} of {q[3]} delivered paragraphs')
        sent = [e['text'] for e in records]
        payload = dict(image_catalog=photos)
        fixed, changed = loc.repair_sentence_locations(payload, task, '\r\n\r\n'.join(sent))
        self.assertEqual(changed, [43, 46, 49])
        repaired = fixed.split('\r\n\r\n')
        self.assertEqual([i for i, p in enumerate(sent, 1) if p != repaired[i-1]], [13, 15, 17])
        self.assertIn('本句开头是 the last thing she saw', repaired[12])
        self.assertIn('同一句的前半句写她向站务员求助', repaired[14])
        self.assertIn('红笔标的是 A', repaired[15])
        self.assertIn('本句主干是 It turned out', repaired[16])
        self.assertIn('下一句 Instead of being a threat', repaired[16])
        self.assertNotIn('再下一句', repaired[16])
        self.assertEqual(loc.repair_sentence_locations(payload, task, fixed), (fixed, []))
        self.assertEqual(loc.repair_sentence_locations(dict(image_catalog=photos[1:]), task, sent[16]), (sent[16], []))

    def test_genuine_neighbour_reported_errors_and_uncertain_positions(self):
        for n, text in [
            (49, '49空，下一句 Instead of being a threat，写他帮了女孩。'),
            (49, '49空，学生问：“下一句 It turned out that the man had witnessed the incident and stepped in to help，是吗？”'),
            (49, '49空，如果下一句 It turned out that the man had witnessed the incident and stepped in to help，就得重新判断。'),
            (49, '49空，下一句 It turned out that the man had witnessed the incident and stepped in to help，这种判断不对。'),
            (49, '49空，再下一句 Instead of being a threat。'),
            (43, '43空，前面是 The last thing she saw，后面是 her small fists against the glass。'),
            (46, '46空，学生说前一句她向站务员求助，这个定位有误。'),
        ]:
            with self.subTest(text=text):
                self.assertEqual(loc._repair_paragraph(text, n, loc.SQUIER), text)
        ambiguous = '49空，下一句 It turned out that the man had witnessed the incident and stepped in to help。'
        self.assertEqual(loc._repair_paragraph(ambiguous, 49, loc.SQUIER * 2), ambiguous)
        with patch.object(loc, '_selected_pages', return_value={loc.SQUIER_PASSAGE, next(iter(loc.SQUIER_OPTIONS)), 'other'}):
            task = dict(type='完形填空', images=[1, 2, 3], targets='49')
            self.assertEqual(loc.repair_sentence_locations({}, task, ambiguous), (ambiguous, []))
        with patch.object(loc, '_selected_pages', return_value={loc.SQUIER_PASSAGE, *loc.SQUIER_OPTIONS}):
            repeated = ambiguous + '\n\n' + ambiguous
            self.assertEqual(loc.repair_sentence_locations({}, task, repeated), (repeated, []))
