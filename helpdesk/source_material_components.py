"""Several printed questions from one real source, on the original case/material.

One original message and ACK remain authoritative. Additional questions have
their own immutable versions and turns, linked by audit to that same source.
No source identity, time, text, attachment or delivery state is synthesized.
"""
from hashlib import sha256
import json

from .domain import Intent, Question, new_id
from .storage import encode, now

EVENT = 'SOURCE_MATERIAL_COMPONENT_CREATED'


def validate_material_request(incoming):
    questions = (incoming.verified_question, *incoming.verified_questions)
    if (incoming.intent != Intent.NEW or incoming.question_id or incoming.case_id or incoming.material_id
            or not 2 <= len(questions) <= 40
            or not isinstance(incoming.verified_material, str) or not incoming.verified_material.strip()
            or any(not isinstance(q, Question) or not q.complete or not q.number.isdigit() for q in questions)
            or len({q.number for q in questions}) != len(questions)
            or len({q.source for q in questions}) != 1):
        raise ValueError('ONE_VERIFIED_MATERIAL_REQUEST_REQUIRED')


def append_components(desk, message_id, root_turn_id, questions):
    """Caller owns the original source-resolution transaction."""
    store = desk.db
    root = store.one('SELECT * FROM turns WHERE id=? AND message_id=?', (root_turn_id, message_id))
    original = store.one('SELECT * FROM questions WHERE id=?', (root['question_id'],))
    version = store.one('SELECT * FROM question_versions WHERE id=?', (root['question_version'],))
    for question in questions:
        question_id, turn_id = new_id(), new_id()
        store.execute("INSERT INTO questions(id,case_id,material_id,status) VALUES(?,?,?,'READY')",
                      (question_id, root['case_id'], original['material_id']))
        question_version = desk._version(question_id, question, message_id, version['material_version'])
        current = store.one('SELECT * FROM questions WHERE id=?', (question_id,))
        store.execute('INSERT INTO turn_source_components VALUES(?,?,?,?,?,?,?)',
            (turn_id, root_turn_id, message_id, question_id, question_version,
             version['material_version'], question.number))
        store.execute('INSERT INTO turns VALUES(?,?,?,?,?,?,?,?)', (turn_id, root['case_id'], question_id,
            message_id, question_version, current['context_revision'], Intent.SUBQUESTION, now()))
        details = dict(root_turn_id=root_turn_id, root_question_id=root['question_id'],
            source_message_id=message_id, case_id=root['case_id'], material_id=original['material_id'],
            material_version=version['material_version'], turn_id=turn_id, question_id=question_id,
            question_version=question_version, number=question.number,
            question_sha256=sha256(encode(question.to_dict()).encode()).hexdigest(),
            creates_student_message=False, creates_ack=False)
        desk._audit(EVENT, case=root['case_id'], question=question_id, turn=turn_id, details=details)


def read_components(store, root_turn_id):
    return [json.loads(row[0]) for row in store.all(
        "SELECT details FROM audit WHERE event=? AND json_extract(details,'$.root_turn_id')=? ORDER BY rowid",
        (EVENT, root_turn_id))]


def verified_component(store, origin, turn_id):
    """Bind one derived turn to the already verified original receipt."""
    matches = [item for item in read_components(store, origin['turn']['id']) if item['turn_id'] == turn_id]
    if len(matches) != 1:
        raise ValueError('EXACT_ORIGINAL_MATERIAL_COMPONENT_REQUIRED')
    record = matches[0]
    link = store.one('SELECT * FROM turn_source_components WHERE turn_id=?', (turn_id,))
    turn = store.one('SELECT * FROM turns WHERE id=?', (turn_id,))
    version = store.one('SELECT * FROM question_versions WHERE id=?', (record['question_version'],))
    question = store.one('SELECT * FROM questions WHERE id=?', (record['question_id'],))
    root_version = store.one('SELECT * FROM question_versions WHERE id=?', (origin['turn']['question_version'],))
    if (not link or not turn or not version or not question or not root_version
            or any(link[key] != record[alias] for key, alias in (
                ('root_turn_id', 'root_turn_id'), ('source_message_id', 'source_message_id'),
                ('question_id', 'question_id'), ('question_version', 'question_version'),
                ('material_version', 'material_version'), ('printed_number', 'number')))
            or turn['message_id'] != origin['message']['id'] or turn['case_id'] != origin['turn']['case_id']
            or turn['question_id'] != question['id'] or turn['question_version'] != version['id']
            or record['source_message_id'] != origin['message']['id']
            or record['case_id'] != origin['turn']['case_id'] or record['root_question_id'] != origin['turn']['question_id']
            or record['material_id'] != question['material_id']
            or record['material_version'] != version['material_version']
            or root_version['material_version'] != version['material_version']
            or sha256(encode(json.loads(version['payload'])).encode()).hexdigest() != record['question_sha256']
            or json.loads(version['payload'])['number'] != record['number']):
        raise ValueError('ORIGINAL_MATERIAL_COMPONENT_CHANGED')
    return dict(turn), record


def source_owns_turn(store, message, turn):
    if not message or not turn or turn['message_id'] != message['id'] or turn['case_id'] != message['case_id']:
        return False
    if message['question_id'] == turn['question_id']:
        return True
    link = store.one('SELECT root_turn_id FROM turn_source_components WHERE turn_id=?', (turn['id'],))
    root = store.one('SELECT * FROM turns WHERE id=?', (link[0],)) if link else None
    if not root or root['question_id'] != message['question_id']:
        return False
    try:
        verified, _ = verified_component(store, dict(message=dict(message), turn=dict(root)), turn['id'])
        return verified == dict(turn)
    except ValueError:
        return False


def completed_batch(store, turn_id):
    """All requested questions must have actual, current, complete receipts."""
    link = store.one('SELECT root_turn_id FROM turn_source_components WHERE turn_id=?', (turn_id,))
    root_id = link[0] if link else turn_id
    components = read_components(store, root_id)
    if not components:
        return None
    root = store.one('SELECT * FROM turns WHERE id=?', (root_id,))
    message = store.one('SELECT * FROM messages WHERE id=?', (root['message_id'],))
    origin = dict(message=dict(message), turn=dict(root))
    from .manual_delivery import completion_for_turn
    from .performance_rules import timestamp
    deliveries = []
    for current_id in [root_id, *[c['turn_id'] for c in components]]:
        if current_id != root_id:
            verified_component(store, origin, current_id)
        actual = completion_for_turn(store, current_id)
        if not actual or actual['stale']:
            return dict(completed=False, root_turn_id=root_id, question_count=len(components)+1)
        deliveries.append(actual)
    latest = max(deliveries, key=lambda d: timestamp(d['completed_at']))
    return dict(completed=True, root_turn_id=root_id, question_count=len(deliveries),
                latest_outbox_id=latest['outbox_id'], completed_at=latest['completed_at'])
