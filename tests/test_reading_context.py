"""Read-only regressions on the saved original reading photos; skip on a fresh installation."""
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from helpdesk.autopilot.brain import DeepSeek
from helpdesk.autopilot.config import load
from helpdesk.autopilot import paper_context


class PrintedReadingReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = load().db_path
        if not path.is_file():
            raise unittest.SkipTest('No local reading history')
        cls.db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
        cls.addClassCleanup(cls.db.close)

    def test_omitted_paragraph_and_numbered_stems_in_actual_requests(self):
        self.db.row_factory = sqlite3.Row
        self.addCleanup(setattr, self.db, 'row_factory', None)
        model = DeepSeek(load())
        for qid in (154, 155):
            row = self.db.execute('SELECT plan,context_plan,search_result FROM questions WHERE id=?', (qid,)).fetchone()
            if not row or not row['plan']:
                self.skipTest('Archived reading task is unavailable')
            context = json.loads(row['context_plan'])
            catalog = []
            for i, mid in enumerate(context['catalog_ids'], 1):
                part = self.db.execute('SELECT * FROM messages WHERE id=?', (mid,)).fetchone()
                catalog.append(dict(part, image_number=i))
            task = json.loads(row['plan'])[0]
            if any(not Path(catalog[i - 1]['image_path'] or '').is_file() for i in task['images']):
                self.skipTest('Original reading photo is unavailable')
            parts = [dict(p) for p in self.db.execute('SELECT * FROM messages WHERE question_id=? ORDER BY id', (qid,))]
            question = dict(id=qid, student='同学', history=[], parts=parts, image_catalog=catalog, context_plan=context)
            if qid == 155:
                with patch.object(model, '_chat', side_effect=StopIteration) as chat, self.assertRaises(StopIteration):
                    model.classify(question)
                evidence = chat.call_args.args[1][-1]['content']
                self.assertIn('14. What is paragraph 4 mainly about regarding the material?', evidence)
                self.assertIn('15. What can be a suitable title for the text?', evidence)
            question['cleaned_images'] = [dict(image=r['image'], text=r['handwriting_erase']['text'])
                                          for r in json.loads(row['search_result'])['images']
                                          if (r.get('handwriting_erase') or {}).get('text')]
            request = model.conversation(question, task['type'], task['targets'], task=task)[-1]['content']
            if qid == 154:
                self.assertIn('Attitude and results are inseparable', request)
                self.assertIn('if you think in negative terms, you will get negative', request)
                self.assertIn('if you think in positive terms, you will achieve positive results', request)
            else:
                self.assertIn('15. What can be a suitable title for the text?', request)

    def material(self, name, ids, targets):
        photos = []
        for i, mid in enumerate(ids, 1):
            saved = self.db.execute('SELECT image_path FROM messages WHERE id=?', (mid,)).fetchone()
            if not saved or not saved[0] or not Path(saved[0]).is_file():
                self.skipTest('Original photo is unavailable')
            photos.append(dict(image_number=i, image_path=saved[0]))
        task = dict(type='阅读理解', material=name, targets=targets, images=list(range(1, len(ids)+1)))
        return dict(image_catalog=photos), task

    def test_bci_studies_and_litbox_paragraphs(self):
        for ids, material, expected in [
            ((1886,1887), 'Scientists are advancing brain-computer interface', [(3, 'machine learning algorithms'), (4, 'probability calculations'),
                                      (6, 'logging'), (7, 'personalized to one individual')]),
            ((1927,1928), 'LitBox', [(2, 'fellow prize-winning authors'), (3, 'rates nearly equal'),
                             (4, 'Noticing passers-by'), (5, 'expand it across')]),
            ((1929,), 'Nutrient decline', [(3, 'preventing chronic'), (4, 'modern farming practices')]),
        ]:
            with self.subTest(material=material):
                payload, task = self.material(material, ids, '全部')
                blocks = paper_context.reading_passages(payload, task)
                self.assertTrue(blocks and blocks[0]['verified_paragraphs'])
                paragraphs = blocks[0]['text'].splitlines()
                for ordinal, evidence in expected:
                    self.assertIn(evidence, paragraphs[ordinal - 1])

    def test_split_articles_and_cross_page_watson(self):
        first, second, third = [], [], []
        for material, ids, targets, output in [
            ('Transcription Services / Linda Watson', [1976,1977], '24,25,26', first),
            ("Red squirrels' downhill movement", [1977,1983], '28,30', second),
            ('Nostalgia for 2016', [1983], '33,35', third),
        ]:
            payload, task = self.material(material, ids, targets)
            output.extend(paper_context.reading_passages(payload, task))
        self.assertIn('Linda Watson', first[0]['text'])
        self.assertIn('talent', first[0]['text'])
        self.assertIn('25', first[0]['questions'])
        self.assertNotIn('silver bullet', first[0]['text'])
        self.assertIn('silver bullet', second[0]['text'])
        self.assertNotIn('Watson', second[0]['text'])
        self.assertIn('nostalgia', third[0]['text'])
        self.assertNotIn('Food sources remain', third[0]['text'])

    def test_sparse_print_recovers_opening_without_transcript(self):
        payload, _ = self.material("Boys' names were a struggle", [2009], '27')
        path = Path(payload['image_catalog'][0]['image_path'])
        stat = path.stat()
        columns = paper_context._reading_photo(str(path), stat.st_mtime_ns, stat.st_size)
        self.assertEqual(len(columns), 1)
        paragraphs, stems = paper_context._reading_blocks(columns)[0]
        self.assertTrue(paragraphs[0].startswith('My parents gave me'))
        self.assertIn('One day, as I flipped', ' '.join(paragraphs))
        self.assertIn('27', stems)
