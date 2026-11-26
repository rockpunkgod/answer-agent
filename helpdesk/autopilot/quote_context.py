"""Recover the source of a WeCom quote using only messages visible before the reply."""
import json
import re
from typing import NamedTuple

from . import vision
from .common import _QUOTED, question_numbers
from .cursor import SendLedger
from .segments import answer_messages
from .store import event_timestamp


class Source(NamedTuple):
    text: str
    role: str
    question_id: int


def _inline_reply(text):
    """Older WeCom OCR joined a truncated quoted preview and the student's next line."""
    header = _QUOTED.match(text or '')
    if not header:
        return None
    split = re.fullmatch(r'(.+(?:\.{3,}|…+|⋯+))[ \t]*\r?\n\s*(\S[\s\S]*)', text[header.end():].strip(), re.S)
    if split and re.match(r'老师|那|我|请问|还有|但是|可是|为什么|为啥|是不是|这个|这[道句题空]|好的|明白|谢谢', split[2]):
        return dict(sender=header[1], text=split[1]), split[2].strip()
    return None


_CONNECTIVE = re.compile(r'(?<![a-z])(?:which|who|whom|whose|that|what|where|when|whether|if)(?![a-z])', re.I)
_GRAMMAR_TERMS = re.compile(r'从句|谓语|主语|宾语|先行词')


def _covered_method_question(words, tasks):
    """A quoted reply can ask how to use the very method the classifier already scheduled."""
    if _CONNECTIVE.search(words) or _GRAMMAR_TERMS.search(words):
        return False
    clauses = [s.strip() for s in re.split(r'[？?！!。；;\n]+|(?:另外|顺便|还想问|还有个问题)', words) if s.strip()]
    how_to_use = r'(?:那|它|这个|具体|到底|究竟|应该|该|要)*(?:怎么|咋|如何)(?:使用|用)[呢呀啊吗嘛]?'
    for task in tasks:
        if task.get('type') != '客观题方法' or task.get('quoted_rule'):
            continue
        name = re.split(r'[（(：:]', task.get('material') or '', maxsplit=1)[0].strip(' 《》“”')
        if not name or not clauses or name not in clauses[0]:
            continue
        if all(name in clause or re.fullmatch(how_to_use, clause) for clause in clauses[1:]):
            return True
    return False


def bind_quoted_rules(question, tasks):
    """A self-contained rule question after a quoted exercise is independently answerable."""
    parts = [p for p in question['parts'] if p.get('role') != 'context']
    if (question.get('context_plan') or {}).get('manual_kind') or any(p['kind'] == 'image' for p in parts):
        return tasks
    own = ' '.join(p.get('student_text', p.get('text')) or '' for p in parts)
    reading = question.get('reading') or (question.get('intent') or {}).get('reading') or {}
    roles = reading.get('part_roles') or {}
    original = tasks
    for part in parts:
        words = part.get('student_text') or ''
        quote = part.get('quoted') or {}
        word = _CONNECTIVE.search(words)
        if not quote or question_numbers(words):
            continue
        role = roles.get(str(part['id']))
        saved_copy = any(t.get('quoted_rule') == part['id'] for t in tasks)
        if (role == 'general_rule' or saved_copy) and _covered_method_question(words, tasks):
            # The local reader can call a course-method question a general grammar rule (#192).
            # Older saved plans may already contain its generated copy.
            if saved_copy:
                tasks = [t for t in tasks if t.get('quoted_rule') != part['id']]
            continue
        if role is not None:
            if role != 'general_rule':
                continue
        elif (not word or re.search(r'这(?:一)?(?:空|题|句)|这里|为什么选|为什么填|为何选|那一空', words)
                or not _GRAMMAR_TERMS.search(words)
                or not re.search(r'都|一般|是不是|是否|一定|也要|也需|必须|需要|要有', words)):
            continue
        source_numbers = question_numbers(quote.get('text')) - question_numbers(own)
        kept = []
        for task in tasks:
            numbers = question_numbers(str(task.get('targets') or ''))
            topic = (task.get('material') or '') + (task.get('focus') or '')
            if task.get('quoted_rule') == part['id'] or (task['type'] in ('语法填空', '其他英语问题') and
                    ((numbers and numbers <= source_numbers) or
                     (not numbers and (topic == words or (word and word[0].lower() in topic.lower()
                                                        and _GRAMMAR_TERMS.search(topic)))))):
                continue
            kept.append(task)
        kept.append(dict(type='其他英语问题', material=words, focus=words, targets='全部',
                         images=[], quoted_rule=part['id']))
        tasks = kept
    if tasks is not original or (roles and any(p.get('quoted') for p in parts)):
        from .brain import WRITING, route
        for part in parts:
            if part['kind'] != 'text' or part.get('quoted'):
                continue
            words = part.get('text') or ''
            kind = route('其他英语问题', words)
            role = roles.get(str(part.get('id')))
            if role == 'writing' and kind not in WRITING:
                kind = '作文其他'
            if (role == 'writing' or (role is None and kind in WRITING and re.search(r'怎么|如何|请教|帮我|请问', words))):
                writing = [t for t in tasks if t['type'] in WRITING]
                if not writing:
                    if tasks is original:
                        tasks = list(tasks)
                    tasks.insert(0, dict(type=kind, material=words, focus=words, targets='全部', images=[]))
                elif (len(writing) == 1 and kind == '作文其他' and not writing[0].get('images')
                      and not question.get('history') and not question.get('image_catalog')):
                    writing[0].update(type=kind, material=words, focus=words)
    return tasks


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
    history = store.all("SELECT q.id,q.answer,q.answer_messages,q.sent_segments,q.sent_at,q.created_at,q.status,"
                        "p.value AS interrupted FROM questions q LEFT JOIN kv p ON p.key='delivered_before:' || q.id "
                        "WHERE q.group_name=? AND q.id<=? AND (p.key IS NOT NULL OR q.sent_segments>0) "
                        "ORDER BY q.id DESC LIMIT 200", (row['group_name'], row['id']))
    for old in history:
        sent = event_timestamp(old['sent_at'])
        finished = old['status'] == 'SENT' and cutoff is not None and sent is not None and sent <= cutoff
        if not finished and not bubbles:
            continue
        try:
            segments = answer_messages(old, limit)
            if not isinstance(segments, list):
                continue
            delivered = segments[:old['sent_segments']]
            # While regenerating, the confirmed old paragraphs live in KV. On
            # completion delivery prepends them to answer; the frozen list still
            # describes only the last revision. Isolate that prefix at the first
            # frozen paragraph (the outgoing first message may add an @name).
            prior = json.loads(old['interrupted']) if old['interrupted'] else ''
            if bubbles and not prior and old['status'] == 'SENT' and old['answer_messages'] and segments:
                paragraphs = (old['answer'] or '').split('\n\n')
                first = segments[0]
                for index, paragraph in enumerate(paragraphs):
                    if isinstance(first, str) and paragraph and (first == paragraph or first.endswith(' ' + paragraph)):
                        prior = '\n\n'.join(paragraphs[:index])
                        break
        except (TypeError, ValueError):
            continue
        created = event_timestamp(old['created_at'])
        if finished:
            available.update(Source(p, 'answer', old['id']) for p in delivered if isinstance(p, str))
        if created is None or not bubbles:
            continue
        earlier = prior.split('\n\n') if isinstance(prior, str) and prior else []
        for paragraph in earlier + delivered:
            if not isinstance(paragraph, str):
                continue
            item = Source(paragraph, 'answer', old['id'])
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
        receipts = {Source(e['text'], 'answer', e['question_id'])
                    for e in SendLedger(store).answers_before(group, as_of, through_question=row['id'])}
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
        own_words = part.get('text') or ''
        if quote is None:
            inline = _inline_reply(own_words)
            if inline:
                quote, own_words = inline
        if not isinstance(quote, dict) or not isinstance(quote.get('text'), str) or not isinstance(quote.get('sender'), str):
            continue
        sender = quote['sender']
        match = _source(store, settings, row, part, sender.strip(), vision.text_key(quote['text'])[:160])
        who = sender or '某人'
        text, role, qid = match if match else (quote['text'], 'unresolved', None)
        label = '老师之前的讲解' if role == 'answer' else f'{who} 之前的消息'
        part['student_text'] = own_words
        part['text'] = (f'{part["student_text"]}\n（这条是引用回复：学生引用了{label}，被引用的原文是：「{text[:2000]}」。'
                        '学生这次的话针对的就是这段内容。）')
        part['quoted'] = dict(sender=who, text=text, source=role, question_id=qid)
        if qid and qid != row['id']:
            linked.append(qid)
    return linked
