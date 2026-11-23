"""Recover the source of a WeCom quote using only messages visible before the reply."""
import json
import re
from typing import NamedTuple

from . import vision
from .cursor import SendLedger
from .segments import answer_messages
from .store import event_timestamp


class Source(NamedTuple):
    text: str
    role: str
    question_id: int


def _receipt_matches(excerpt, receipts):
    exact = {r for r in receipts if excerpt in vision.text_key(r.text)}
    if exact or len(excerpt) < 24:
        return exact
    # WeCom quotes start at the beginning of the bubble. One OCR omission in
    # the middle can split an otherwise exact, long prefix into two (#133).
    scores = {r: vision.similar(excerpt, vision.text_key(r.text)[:len(excerpt)]) for r in receipts}
    best = max(scores.values(), default=0)
    return {r for r, score in scores.items() if best >= .93 and best - score < .06}


def _observed_bubbles(store, group, part_id, excerpt, cutoff):
    if len(excerpt) < 24 or cutoff is None:
        return []
    bubbles = []
    for msg in store.all("SELECT seen_at,text FROM messages WHERE group_name=? AND side='right' AND role='self' "
                         "AND kind='text' AND id<? ORDER BY id DESC LIMIT 300", (group, part_id)):
        seen = event_timestamp(msg['seen_at'])
        text = msg['text']
        if seen is None or seen > cutoff or not isinstance(text, str) or excerpt not in vision.text_key(text):
            continue
        # Older unfrozen answers omit the WeCom @name added to the outgoing first paragraph.
        body = re.sub(r'^\s*[@＠][^\s，,]{1,32}?\s*(?=同学)', '', text)
        bubbles.append((vision.text_key(body), seen))
    return bubbles


def _archived_answers(store, row, cutoff, bubbles, limit):
    """Recover older finished answers and segments independently seen before completion."""
    available, witnessed = set(), set()
    history = store.all("SELECT id,answer,answer_messages,sent_segments,sent_at,created_at FROM questions "
                        "WHERE group_name=? AND status='SENT' AND sent_segments>0 AND answer IS NOT NULL "
                        "AND id<? ORDER BY id DESC LIMIT 200", (row['group_name'], row['id']))
    for old in history:
        sent = event_timestamp(old['sent_at'])
        finished = cutoff is not None and sent is not None and sent <= cutoff
        if not finished and not bubbles:
            continue
        try:
            segments = answer_messages(old, limit)
            if not isinstance(segments, list):
                continue
            delivered = segments[:old['sent_segments']]
        except (TypeError, ValueError):
            continue
        created = event_timestamp(old['created_at'])
        for paragraph in delivered:
            if not isinstance(paragraph, str):
                continue
            item = Source(paragraph, 'answer', old['id'])
            if finished:
                available.add(item)
            if created is None or not bubbles:
                continue
            key = vision.text_key(paragraph)
            if any(created <= seen and abs(len(key) - len(bubble)) <= max(3, len(key) * .12)
                   and vision.similar(key, bubble) >= .92 for bubble, seen in bubbles):
                witnessed.add(item)
    return available, witnessed


def _source(store, settings, row, part, sender, excerpt):
    if not sender or len(excerpt) < 4:
        return None
    group = row['group_name']
    candidates = {Source(m['text'] or '', 'message', m['question_id']) for m in store.all(
        "SELECT question_id,text FROM messages WHERE group_name=? AND sender=? AND side='left' AND role='student' "
        "AND kind='text' AND question_id IS NOT NULL AND id<? ORDER BY id DESC LIMIT 300", (group, sender, part['id']))}
    if vision.text_key(sender) == vision.text_key(getattr(settings, 'self_display_name', '')):
        as_of = part.get('seen_at') or row['created_at']
        receipts = {Source(e['text'], 'answer', e['question_id']) for e in SendLedger(store).answers_before(group, as_of)
                    if e['question_id'] <= row['id']}
        matches = _receipt_matches(excerpt, receipts)
        if matches:
            return matches.pop() if len(matches) == 1 else None
        cutoff = event_timestamp(as_of)
        bubbles = _observed_bubbles(store, group, part['id'], excerpt, cutoff)
        archived, witnessed = _archived_answers(store, row, cutoff, bubbles, settings.max_message_chars)
        if witnessed:
            return witnessed.pop() if len(witnessed) == 1 else None
        candidates.update(receipts, archived)
    scores = {c: vision.shared_run(excerpt, vision.text_key(c.text)) for c in candidates}
    best = max(scores.values(), default=0)
    winners = [c for c, score in scores.items() if score == best]
    if best >= max(4, len(excerpt) * .75) and len(winners) == 1:
        return winners[0]
    return None


def resolve_quotes(store, settings, row, parts):
    """Attach full source text to each reply and return the earlier questions it quotes."""
    linked = []
    for part in parts:
        try:
            quote = json.loads(part.get('quote') or 'null')
        except (TypeError, ValueError):
            continue
        if not isinstance(quote, dict) or not isinstance(quote.get('text'), str) or not isinstance(quote.get('sender'), str):
            continue
        sender = quote['sender']
        match = _source(store, settings, row, part, sender.strip(), vision.text_key(quote['text'])[:160])
        who = sender or '某人'
        text, role, qid = match if match else (quote['text'], 'unresolved', None)
        label = '老师之前的讲解' if role == 'answer' else f'{who} 之前的消息'
        part['student_text'] = part.get('text') or ''
        part['text'] = (f'{part["student_text"]}\n（这条是引用回复：学生引用了{label}，被引用的原文是：「{text[:2000]}」。'
                        '学生这次的话针对的就是这段内容。）')
        part['quoted'] = dict(sender=who, text=text, source=role, question_id=qid)
        if qid and qid != row['id']:
            linked.append(qid)
    return linked
