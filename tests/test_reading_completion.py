import json
import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from unittest.mock import Mock

from helpdesk.autopilot.config import load
from helpdesk.autopilot.pipeline import PipelineMixin


class ReadingDelivery(unittest.TestCase):
    def test_unlocated_reading_number_does_not_become_a_writing_request(self):
        # Order 239 has a real delivered reading draft. Reuse it at the generation
        # boundary to exercise the same completion path that failed in order 249.
        settings = load()
        if not settings.db_path.is_file():
            self.skipTest('No local writing and reading archive')
        with closing(sqlite3.connect(settings.db_path.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            saved = db.execute("SELECT * FROM questions WHERE id=239 AND kind='阅读理解' AND status='SENT'").fetchone()
            if not saved or saved['targets'] != '29' or not saved['answer']:
                self.skipTest('Archived reading order 239 unavailable')
            row = dict(saved)
            ids = json.loads(row['context_plan'])['catalog_ids']
            catalog = []
            for number, mid in enumerate(ids, 1):
                photo = db.execute('SELECT * FROM messages WHERE id=?', (mid,)).fetchone()
                if photo:
                    catalog.append(dict(photo, image_number=number))
        payload = dict(id=row['id'], student=row['student'], history=[], image_catalog=catalog,
                       parts=[p for p in catalog if p['question_id'] == row['id']],
                       context_plan={'catalog_ids':ids})
        service = PipelineMixin()
        service.settings = replace(settings, zyb_enabled=False, semantic_review_enabled=False, u2_enabled=False,
                                   writing_vision=True, deepseek_base_url='https://api.deepseek.com')
        service.store = Mock()
        service.store.one.return_value = {'status':'ANSWERING'}
        probe = dict(available=True, model=service.settings.answer_model, base_url=service.settings.deepseek_base_url)
        service.store.get.side_effect = lambda key, *args: probe if key == 'writing_vision_status' else None
        service.brain = Mock()
        pages = []
        def archived_draft(question, kind, targets, task, part):
            pages.append(task.get('_choice_pages'))
            return row['answer'] + '\n【汇总】' + row['summary']
        service.brain.answer.side_effect = archived_draft
        service.brain.human_sentence.side_effect = lambda sentence: sentence
        body, summary = service._answer_by_plan(row['id'], row, payload)
        self.assertTrue(any(29 in nums for selection in pages for nums in selection.values()))
        self.assertIn('29', body)
        self.assertIn('29', summary)
        self.assertFalse(any(call.args[0] == 'incomplete:239' for call in service.store.put.call_args_list))

