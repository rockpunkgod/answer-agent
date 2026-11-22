"""Fair group delivery order; questions remain the only source of outbound work."""
import json
import time

KEY = 'delivery_queue_v1'


def schedule(store, settings, enabled, moment=None, *, summary_only=False):
    """Choose the next operation and earliest send time for each enabled group."""
    if not enabled:
        return {}, {}
    moment = time.time() if moment is None else moment
    group_delays = store.get(KEY, {}).get('not_before', {})
    marks = ','.join('?' for _ in enabled)
    fields = 'q.id, q.group_name, q.student, q.status, q.ack_state, q.ack_at, q.sent_segments' if summary_only else 'q.*'
    rows = store.all(
        f"SELECT {fields}, review.value AS review_json, retry.value AS retry_json FROM questions q "
        "LEFT JOIN kv review ON review.key = 'review:' || q.id "
        "LEFT JOIN kv retry ON retry.key = 'delivery_retry:' || q.id "
        f"WHERE q.group_name IN ({marks}) AND (q.status IN ('ANSWERED','SENDING') OR "
        "(q.ack_state='DUE' AND q.status IN ('READY','CLASSIFYING','CLASSIFIED','NEEDS_CONTEXT','ANSWERING'))) "
        "ORDER BY (q.status='SENDING') DESC, q.id", tuple(enabled))
    ready, due_by_group = {}, {}
    for row in rows:
        group = row['group_name']
        review = row.pop('review_json')
        retry = row.pop('retry_json')
        if review and json.loads(review):
            continue
        kind = 'ack' if row['ack_state'] == 'DUE' and row['status'] != 'SENDING' else 'answer'
        due = group_delays.get(group, 0)
        if retry:
            due = max(due, (json.loads(retry) or {}).get('retry_at', 0))
        if kind == 'answer' and row['status'] == 'ANSWERED' and row['ack_at']:
            due = max(due, row['ack_at'] + settings.answer_delay_seconds)
        due_by_group[group] = min(due_by_group.get(group, due), due)
        if due <= moment and group not in ready:
            ready[group] = dict(kind=kind, row=row)
    return ready, due_by_group


def jobs(store, settings, enabled, moment=None, *, summary_only=False):
    return schedule(store, settings, enabled, moment, summary_only=summary_only)[0]


def next_job(store, settings, enabled, moment=None):
    ready = jobs(store, settings, enabled, moment)
    state = store.get(KEY, {})
    # Keep queued groups even while they are waiting for their next segment;
    # ready groups bypass sleeping/disabled groups without losing FIFO order.
    outstanding = {r['group_name'] for r in store.all(
        "SELECT DISTINCT group_name FROM questions WHERE status IN ('ANSWERED','SENDING') "
        "OR (ack_state='DUE' AND status IN ('READY','CLASSIFYING','CLASSIFIED','NEEDS_CONTEXT','ANSWERING'))")}
    order = [g for g in dict.fromkeys(state.get('order', [])) if g in outstanding]
    order.extend(g for g in ready if g not in order)
    state['order'] = order
    store.put(KEY, state)
    return next((dict(ready[g], group=g) for g in order if g in ready), None)


def next_due(store, settings, enabled):
    """Earliest time something becomes sendable (group interval, ack delay or retry)."""
    _, due = schedule(store, settings, enabled, summary_only=True)
    return min(due.values(), default=None)


def yielded(store, group, interval=0):
    state = store.get(KEY, {})
    state['order'] = [g for g in state.get('order', []) if g != group] + [group]
    state.setdefault('not_before', {})[group] = time.time() + interval
    store.put(KEY, state)


def pending_key(question_id):
    return f'delivery_pending:{question_id}'


def confirmed_key(question_id):
    return f'delivery_confirmed:{question_id}'
