"""Fair group delivery order; questions remain the only source of outbound work."""
import time

KEY = 'delivery_queue_v1'


def jobs(store, settings, enabled, moment=None):
    """Read-only selection of one eligible operation per enabled group."""
    moment = time.time() if moment is None else moment
    state = store.get(KEY, {})
    ready = {}
    for row in store.all("SELECT * FROM questions WHERE status IN "
                         "('CLASSIFIED','NEEDS_CONTEXT','ANSWERING','ANSWERED','SENDING') "
                         "ORDER BY (status='SENDING') DESC,id"):
        group = row['group_name']
        if group not in enabled or group in ready:
            continue
        due = state.get('not_before', {}).get(group, 0)
        if due > moment:
            continue
        if row['ack_state'] == 'DUE' and row['status'] != 'SENDING':
            ready[group] = dict(kind='ack', row=row)
        elif row['status'] in ('ANSWERED', 'SENDING'):
            if row['status'] == 'ANSWERED' and row['ack_at'] and moment < row['ack_at'] + settings.answer_delay_seconds:
                continue
            ready[group] = dict(kind='answer', row=row)
    return ready


def next_job(store, settings, enabled, moment=None):
    ready = jobs(store, settings, enabled, moment)
    state = store.get(KEY, {})
    # Keep queued groups even while they are waiting for their next segment;
    # ready groups bypass sleeping/disabled groups without losing FIFO order.
    outstanding = {r['group_name'] for r in store.all(
        "SELECT DISTINCT group_name FROM questions WHERE status IN ('ANSWERED','SENDING') "
        "OR (ack_state='DUE' AND status IN ('CLASSIFIED','NEEDS_CONTEXT','ANSWERING'))")}
    order = [g for g in dict.fromkeys(state.get('order', [])) if g in outstanding]
    order.extend(g for g in ready if g not in order)
    state['order'] = order
    store.put(KEY, state)
    return next((dict(ready[g], group=g) for g in order if g in ready), None)


def yielded(store, group, interval=0):
    state = store.get(KEY, {})
    state['order'] = [g for g in state.get('order', []) if g != group] + [group]
    state.setdefault('not_before', {})[group] = time.time() + interval
    store.put(KEY, state)


def pending_key(question_id):
    return f'delivery_pending:{question_id}'


def confirmed_key(question_id):
    return f'delivery_confirmed:{question_id}'
