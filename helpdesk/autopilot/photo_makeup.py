"""Recover explicitly requested questions omitted from a delivered multi-paper plan."""
import json
import time

from .photo_requests import bind_photo_requests
from .store import now_iso


def source_parts(store, question_id, ids):
    if not ids:
        return []
    return [p for p in store.all(
        "SELECT id,question_id,kind,text,role,image_path,quote,seen_at FROM messages "
        "WHERE question_id=? AND role='student' ORDER BY id", (question_id,)) if p['id'] in ids]


def queue_missing_photos(store, question_id):
    """Keep the original messages and receipts. One atomic claim covers retries and restarts."""
    with store.tx() as db:
        marker = f'photo_makeup_for:{question_id}'
        existing = store.get(marker)
        if existing:
            return existing
        row = store.one('SELECT * FROM questions WHERE id=?', (question_id,))
        if not row or row['status'] != 'SENT' or store.get(f'photo_sources:{question_id}'):
            return
        context = json.loads(row['context_plan'] or '{}') or {}
        frozen = json.loads(row['answer_messages'] or '[]')
        tasks = json.loads(row['plan'] or '[]')
        if not (tasks and frozen and len(frozen) == row['sent_segments'] and context.get('catalog_ids')):
            return
        if not all(isinstance(t, dict) and isinstance(t.get('images'), list) and
                   isinstance(t.get('targets'), str) for t in tasks):
            return
        parts = store.all("SELECT id,question_id,kind,text,role,quote FROM messages WHERE question_id=? "
                          "AND role='student' ORDER BY id", (question_id,))
        if sum(p['kind'] == 'image' for p in parts) < 2 or sum(p['kind'] == 'text' for p in parts) < 2:
            return
        ids = context['catalog_ids']
        own = {p['id']: p for p in parts if p['kind'] == 'image'}
        catalog = [dict(own[mid], image_number=i) for i,mid in enumerate(ids, 1) if mid in own]
        # A later answer on the same original photos may already cover the omission.
        original_number = {mid:i for i,mid in enumerate(ids, 1)}
        later = store.all("SELECT plan,context_plan,status FROM questions WHERE group_name=? AND student=? "
                          "AND id>? AND status IN ('SENT','HUMAN')", (row['group_name'], row['student'], question_id))
        for other in later:
            if other['status'] == 'HUMAN':
                store.event('WARN', '老师已经接手后续答疑，旧工单的照片补讲需结合人工回复核对', question_id, row['group_name'])
                return
            later_ids = (json.loads(other['context_plan'] or '{}') or {}).get('catalog_ids') or []
            for t in json.loads(other['plan'] or '[]'):
                numbers = [original_number[later_ids[i-1]] for i in t.get('images') or []
                           if isinstance(i,int) and 0 < i <= len(later_ids) and later_ids[i-1] in original_number]
                if numbers and isinstance(t.get('targets'), str):
                    tasks.append(dict(t, images=numbers))
        missing = []
        bind_photo_requests(dict(id=question_id, parts=parts, image_catalog=catalog), tasks, missing=missing)
        if not missing:
            return
        selected = list(dict.fromkeys(i for task in missing for i in task['images']))
        new_number = {old:new for new,old in enumerate(selected, 1)}
        for task in missing:
            task['images'] = [new_number[i] for i in task['images']]
        selected_ids = [ids[i-1] for i in selected]
        words = sorted({mid for t in missing for mid in t['request_ids']})
        linked = dict(photo_makeup_of=question_id, catalog_ids=selected_ids,
                      source_question_ids=[question_id], scope='specific')
        reason = f'补讲 #{question_id} 学生明确点名、原图题干可定位的 {len(missing)} 组题'
        now = time.time()
        new = db.execute("INSERT INTO questions(group_name,student,status,created_at,updated_at,kind,targets,"
                         "reason,ack_state,ack_at,context_searched,plan,context_plan) "
                         "VALUES(?,?,'CLASSIFIED',?,?,?,?,?,'SENT',?,1,?,?)",
                         (row['group_name'], row['student'], now_iso(), now, missing[0]['type'], missing[0]['targets'],
                          reason, row['ack_at'] or now, json.dumps(missing, ensure_ascii=False),
                          json.dumps(linked, ensure_ascii=False))).lastrowid
        store.put(marker, new)
        store.put(f'photo_sources:{new}', dict(source=question_id, images=selected_ids, words=words))
        store.event('INFO', f'{reason}，已安排 #{new}，沿用原题回执', new, row['group_name'])
        return new


def disclose_pending_reference(store, question_id, max_chars):
    """Update a frozen, unsent paragraph only when its verified worksheet supplies the attribution."""
    from .cloze_reference import source_disclosure_parts
    from .segments import segments
    with store.tx() as db:
        row = store.one('SELECT * FROM questions WHERE id=?', (question_id,))
        if not row or row['status'] not in ('ANSWERED', 'SENDING'):
            return dict(id=question_id, result='closed')
        if store.get(f'delivery_pending:{question_id}'):
            return dict(id=question_id, result='awaiting_readback')
        parts = json.loads(row['answer_messages'] or '[]')
        if not parts or not row['answer']:
            return dict(id=question_id, result='no_frozen_answer')
        ids = (json.loads(row['context_plan'] or '{}') or {}).get('catalog_ids') or []
        catalog = []
        for i, mid in enumerate(ids, 1):
            photo = store.one("SELECT m.id,m.image_path FROM messages m JOIN questions q ON q.id=m.question_id "
                              "WHERE m.id=? AND m.kind='image' AND q.group_name=? AND q.student=? AND q.id<=?",
                              (mid, row['group_name'], row['student'], question_id))
            if photo:
                catalog.append(dict(photo, image_number=i))
        payload = dict(id=question_id, image_catalog=catalog)
        for task in json.loads(row['plan'] or '[]'):
            updated, note = source_disclosure_parts(payload, task, parts)
            changed = [i for i,(a,b) in enumerate(zip(parts,updated)) if a != b]
            if not note or len(changed) != 1 or len(parts) != len(updated):
                continue
            i = changed[0]
            if i < row['sent_segments']:
                return dict(id=question_id, result='already_delivered', segment=i+1)
            original = parts[i]
            if not updated[i].startswith(original):
                return dict(id=question_id, result='ambiguous_paragraph')
            addition = updated[i][len(original):]
            raw = original
            if i == 0 and raw not in row['answer']:
                # The frozen first message includes the recipient prefix.
                first = row['answer'].split('\n\n', 1)[0]
                if first and original.endswith(first):
                    raw = first
            if row['answer'].count(raw) != 1:
                return dict(id=question_id, result='ambiguous_paragraph')
            body = row['answer'].replace(raw, raw + addition, 1)
            if len(updated[i]) > max_chars:
                updated[i:i+1] = [original, *segments(addition.strip(), max_chars)]
            db.execute('UPDATE questions SET answer=?,answer_messages=?,updated_at=? WHERE id=?',
                       (body, json.dumps(updated, ensure_ascii=False), time.time(), question_id))
            store.event('INFO', f'第{i+1}段发送前已补全：{note}', question_id, row['group_name'])
            return dict(id=question_id, result='updated', segment=i+1, sent=row['sent_segments'], total=len(updated))
        return dict(id=question_id, result='no_change')
