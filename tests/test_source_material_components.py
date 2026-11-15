"""Authored question batches; no real source, model or delivery is simulated as real."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
import sqlite3
from unittest.mock import patch

from helpdesk.domain import Intent, Option, Question
from helpdesk.service import Helpdesk, Incoming
from helpdesk.storage import Store
from helpdesk.source_material_components import read_components, verified_component


def question(number):
    return Question(str(number), 'A verified blank', 'A verified blank',
        tuple(Option.confirmed(label, word, i, 'authored source fixture')
              for i, (label, word) in enumerate(zip('ABCD', ['read', 'wrote', 'saw', 'heard']))),
        'authored source fixture')


class SourceMaterialBatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(str(Path(self.temp.name)/'fixture.db'))
        self.addCleanup(self.store.close)
        self.desk = Helpdesk(self.store)
        self.binding = self.desk.bind('fixture-group', 'fixture-student', 'authored fixture', verified=True)
        self.incoming = Incoming(self.binding, '[authored original image message]', Intent.NEW,
            source='mock', platform_id='one-authored-source', raw_material='A reader ____ a book.',
            verified_material='A reader ____ a book.', verified_question=question(21),
            verified_questions=tuple(question(i) for i in range(22, 36)))

    def test_one_source_one_ack_one_material_and_fifteen_versioned_questions(self):
        result = self.desk.ingest(self.incoming)
        self.assertEqual(result.status, 'LINKED')
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM messages')[0], 1)
        self.assertEqual(self.store.one("SELECT COUNT(*) FROM outbox WHERE purpose='ACK'")[0], 1)
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM materials')[0], 1)
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM questions')[0], 15)
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM turns')[0], 15)
        components = read_components(self.store, result.turn_id)
        self.assertEqual(len(components), 14)
        origin = dict(turn=dict(self.store.one('SELECT * FROM turns WHERE id=?', (result.turn_id,))),
                      message=dict(self.store.one('SELECT * FROM messages WHERE id=?', (result.message_id,))))
        for component in components:
            turn, proof = verified_component(self.store, origin, component['turn_id'])
            self.assertEqual(turn['message_id'], result.message_id)
            self.assertFalse(proof['creates_student_message'])
            self.assertEqual(self.desk.context(turn['id'])['student_words'], self.incoming.text)

    def test_repeated_actual_source_does_not_duplicate_components_or_ack(self):
        result = self.desk.ingest(self.incoming)
        repeated = self.desk.ingest(self.incoming)
        self.assertEqual(repeated.message_id, result.message_id)
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM questions')[0], 15)
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM outbox')[0], 1)

    def test_duplicate_printed_number_rolls_back_the_whole_source_transaction(self):
        with self.assertRaisesRegex(ValueError, 'VERIFIED_MATERIAL'):
            self.desk.ingest(replace(self.incoming, verified_questions=(question(21),)))
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM messages')[0], 0)
        self.assertEqual(self.store.one('SELECT COUNT(*) FROM outbox')[0], 0)

    def test_regenerated_option_ids_do_not_change_the_saved_business_decision(self):
        again = replace(self.incoming, verified_question=question(21),
                        verified_questions=tuple(question(i) for i in range(22, 36)))
        self.assertEqual(Helpdesk.received_decision_key(self.incoming), Helpdesk.received_decision_key(again))

    def test_unregistered_duplicate_turn_still_fails_the_original_source_guard(self):
        result = self.desk.ingest(self.incoming)
        turn = self.store.one('SELECT * FROM turns WHERE id=?', (result.turn_id,))
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'ONE_ROOT_OR_VERIFIED'):
            self.store.execute('INSERT INTO turns VALUES(?,?,?,?,?,?,?,?)',
                ('unregistered-second-root', *list(turn)[1:]))
        component = read_components(self.store, result.turn_id)[0]
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'PROVENANCE_IMMUTABLE'):
            self.store.execute('DELETE FROM turn_source_components WHERE turn_id=?', (component['turn_id'],))

    def test_batch_completion_waits_for_every_question_and_uses_last_actual_time(self):
        from helpdesk.source_material_components import completed_batch
        result=self.desk.ingest(replace(self.incoming,verified_questions=(question(22),question(23))))
        children=read_components(self.store,result.turn_id)
        ids=[result.turn_id,*[c['turn_id'] for c in children]]
        receipts={key:dict(outbox_id='authored-receipt-'+str(i),
            completed_at=f'2026-11-14T{[10,12,11][i]:02d}:00:00+09:00',stale=False)
            for i,key in enumerate(ids)}
        with patch('helpdesk.manual_delivery.completion_for_turn',side_effect=lambda db,key:receipts.get(key)):
            last=receipts.pop(ids[2])
            self.assertFalse(completed_batch(self.store,ids[1])['completed'])
            receipts[ids[2]]=last
            checked=completed_batch(self.store,ids[0])
            self.assertTrue(checked['completed'])
            self.assertEqual(checked['question_count'],3)
            self.assertEqual(checked['completed_at'],receipts[ids[1]]['completed_at'])
            self.assertEqual(checked['latest_outbox_id'],receipts[ids[1]]['outbox_id'])
            receipts[ids[2]]['stale']=True
            self.assertFalse(completed_batch(self.store,ids[0])['completed'])


class SourceComponentQueueTests(unittest.TestCase):
    def setUp(self):
        from tests import test_source_question_tasks as fixtures
        self.fixture = fixtures.SourceQuestionTasksTests('runTest')
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.extra = tuple(Question(str(n), 'Authored question', 'Authored question',
            tuple(Option.confirmed(k, k+' option', i, 'offline transcription fixture') for i, k in enumerate('ABCD')),
            'offline transcription fixture') for n in (13, 14))

    def test_all_questions_use_original_source_ack_queue_and_one_material_unit(self):
        from helpdesk.semantic_decisions import SharedSemanticDecisions
        from helpdesk.source_question_tasks import validate_reviewed_source_task
        f = self.fixture
        _, receipt, outcome = f.receive('whole-material-fixture', extra_questions=self.extra)
        shared = SharedSemanticDecisions(f.db, f.raw)
        decision = shared.confirm(receipt['id'], question_type='阅读理解', actor='fixture', evidence='authored fixture only')
        admitted = f.tasks.admit_confirmed_semantic(f.raw, decision, f.manifest_path, ego_space=1)
        children = admitted['material_components']
        self.assertEqual(len(children), 2)
        root_unit = shared.counting_unit(decision)
        for child in children:
            task, _, _, _, _, origin, marker = validate_reviewed_source_task(f.db, child['task_id'])
            self.assertEqual(task['message_id'], outcome.message_id)
            self.assertEqual(task['case_id'], outcome.case_id)
            self.assertEqual(task['turn_id'], origin['turn']['id'])
            self.assertEqual(shared.counting_unit(child['decision_id']), root_unit)
            self.assertEqual(marker['counting_unit_id'], root_unit)
            self.assertEqual(child['auto_queue']['phase'], 'WAITING_ACK')
        self.assertEqual(f.db.one("SELECT COUNT(*) FROM outbox WHERE message_id=? AND purpose='ACK'", (outcome.message_id,))[0], 1)
        count = f.db.one('SELECT COUNT(*) FROM operator_tasks')[0]
        again = f.tasks.admit_confirmed_semantic(f.raw, decision, f.manifest_path, ego_space=1)
        self.assertEqual([c['task_id'] for c in again['material_components']], [c['task_id'] for c in children])
        self.assertEqual(f.db.one('SELECT COUNT(*) FROM operator_tasks')[0], count)
        self.assertEqual(f.db.one('SELECT COUNT(*) FROM performance_links WHERE unit_id=?', (root_unit,))[0], 3)


if __name__ == '__main__':
    unittest.main()
