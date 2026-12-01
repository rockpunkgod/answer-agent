"""Evidence for completing a writing review when its missing page becomes available."""
import json
import re
import hashlib
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path

from .store import event_timestamp


def recent_questions(store, row):
    at = event_timestamp(row.get('created_at'))
    moment = datetime.fromtimestamp(at).astimezone() if at is not None else datetime.now().astimezone()
    since = (moment - timedelta(hours=24)).isoformat(timespec='seconds')
    return store.all('SELECT id,status,context_plan,sent_segments FROM questions WHERE group_name=? AND student=? '
                     'AND id<? AND created_at>=? ORDER BY id DESC', (row['group_name'], row['student'], row['id'], since))


def saved_units(record):
    try:
        return [u for u in json.loads(record['context_plan'] or '{}').get('writing_units', [])
                if isinstance(u, dict) and u.get('origin') == record['id']]
    except (AttributeError, TypeError, ValueError):
        return []


@lru_cache(maxsize=32)
def _digest(path, size, mtime):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def already_repaired(store, row, units, check_newer=False):
    """Find already queued or delivered corrections for exactly the same originals."""
    wanted = [(i,u) for i,u in enumerate(units) if (u.get('paired_from') or {}).get('delivered')]
    if not wanted:
        return set()
    history = store.all("SELECT id,status,context_plan,sent_segments FROM questions WHERE group_name=? AND student=? "
                        "AND id<>? AND id>=? AND status IN ('CLASSIFIED','ANSWERING','ANSWERED','SENDING','SENT','SKIPPED','HUMAN')",
                        (row['group_name'], row['student'], row['id'], min(u['paired_from']['question'] for _,u in wanted)))
    def same_pages(a, b):
        if len(a) != len(b) or not a:
            return False
        for (left,_), (right,_) in zip(a,b):
            if left == right:
                continue
            matches = store.all('SELECT m.image_path FROM messages m JOIN questions q ON q.id=m.question_id '
                                'WHERE m.id IN (?,?) AND q.group_name=? AND q.student=?',
                                (left, right, row['group_name'], row['student']))
            if len(matches) != 2 or not all(m.get('image_path') for m in matches):
                return False
            try:
                paths = [Path(m['image_path']) for m in matches]
                stats = [p.stat() for p in paths]
                if stats[0].st_size != stats[1].st_size or len({_digest(str(p), s.st_size, s.st_mtime_ns) for p,s in zip(paths,stats)}) != 1:
                    return False
            except OSError:
                return False
        return True
    covered = set()
    for record in history:
        for old in saved_units(record):
            prior = old.get('paired_from') or {}
            if not prior or not ((check_newer or record['id'] < row['id']) and record['status'] in ('CLASSIFIED','ANSWERING','ANSWERED','SENDING') and old.get('status') == 'pending'
                                 or old.get('delivery_end') and record['sent_segments'] >= old['delivery_end']):
                continue
            for i,u in wanted:
                source = u['paired_from']
                if (prior.get('question'), prior.get('unit')) == (source.get('question'), source.get('unit')) and all(
                    same_pages(old.get(k) or [], u.get(k) or []) for k in ('source_prompt','source_draft')):
                    covered.add(i)
    return covered


def english(text):
    return re.findall(r"[a-z]+", (text or '').lower())


def located_starter(prompt, draft):
    """A cropped printed starter copied at the draft opening, corroborated by the story's duration."""
    layout = re.search(r'按.{0,8}格式[^。\n]{0,24}作答[。.:：]?\s*\n', prompt or '')
    if not layout:
        return False
    start = english(prompt[layout.end():].partition('\n')[0])[:18]
    written = english(draft)
    match = SequenceMatcher(None, start, written[:24], autojunk=False).find_longest_match()
    if match.a > 1 or match.b > 5 or match.size < 8 or len(written) < 48:
        return False
    duration = r'\b(?:two|three|four|five|six|seven|eight|nine|ten|twelve|\d+)\s+(?:weeks|months|years)\b'
    original = set(re.findall(duration, prompt[:layout.start()].lower()))
    return bool(original.intersection(re.findall(duration, ' '.join(written[25:]))))


def application_topic(prompt, draft):
    """A distinctive English topic printed in quotes/parentheses recurs in the heading and body."""
    words = english(draft)
    excluded = {'english', 'school', 'high', 'middle', 'students', 'health', 'life', 'writing', 'dear',
                'sincerely', 'topic', 'subject', 'what', 'your', 'with'}
    for topic in re.finditer(r'[（(“"]\s*([A-Za-z][A-Za-z &’\'-]{4,72}?)\s*[）)”"]', prompt or ''):
        if not re.search(r'[\u4e00-\u9fff][“”‘’：:，,\s]{0,4}$', prompt[:topic.start()]):
            continue
        keys = english(topic[1])
        distinctive = [w for w in keys if len(w) >= 5 and w not in excluded]
        if len(keys) < 2 or not distinctive:
            continue
        for i in range(min(25, len(words) - len(keys) + 1)):
            if words[i:i+len(keys)] == keys and any(w in words[i+len(keys):] for w in distinctive):
                return True
    return False


def printed_title(prompt, draft):
    """Match a printed application heading to the heading above new student prose."""
    from .writing_materials import shared_sections
    spans = shared_sections(prompt)
    section = prompt[slice(*spans['应用文'])] if spans else prompt
    words = english(draft)
    if len(words) < 35 or len(set(words) - set(english(section))) < 10:
        return False
    for heading in re.finditer(r'\b[A-Z][a-z]+(?:[ \t]+(?:(?:of|to|a|and|for|in|the)\s+)?[A-Z][a-z]+){2,9}\b', section):
        titles = english(heading[0])
        if len(titles) < 4 or heading.start() > 0 and not re.search(r'[\n。；：]|专栏\s*$', section[:heading.start()].rstrip(' ')[-6:]):
            continue
        for i in range(min(20, len(words) - len(titles) + 1)):
            pairs = list(zip(titles, words[i:i+len(titles)]))
            differing = [(a,b) for a,b in pairs if a != b]
            if not differing or (len(differing) == 1 and min(map(len, differing[0])) >= 5 and
                                 SequenceMatcher(None, *differing[0]).ratio() >= .88):
                return True
    return False


def draft_page(kind, prompt, page, settings):
    from .writing_units import PROMPT_MARK, same_essay, source_photo
    text = page.get('text') or ''
    words = english(text)
    if not source_photo(page) or len(words) < 35 or any(mark.search(text) for mark in PROMPT_MARK.values()):
        return False
    if re.search(r'参考答案|参考范文|答案解析|参考例文|Possible [Vv]ersion|[Ss]ample [Aa]nswer', text):
        return False
    if kind == '应用文':
        if not (printed_title(prompt, text) or re.search(r'答题[卡区]|黑色字迹|应用文写作', text) or
                (re.search(r'\bDear\b', text) and re.search(r'\b(?:yours|sincerely)\b', text, re.I))):
            return False
    else:
        # Two distinct passage/starter quotations with substantial student writing
        # between them. A long straight copy from the printed story is not a draft.
        matches = [b for b in SequenceMatcher(None, words, english(prompt), autojunk=False).get_matching_blocks() if b.size >= 4]
        if len(set(words) - set(english(prompt))) < 10 or sum(b.size for b in matches) > .7 * len(words):
            return False
        if not any(b.a - (a.a + a.size) >= 10 for a, b in zip(matches, matches[1:])) and not located_starter(prompt, text):
            return False
    return same_essay(kind, prompt, text, settings) is True


def delivered_essay(store, row, unit):
    """Retrieve this essay's confirmed cursor range and teacher additions attributed to its question."""
    from .writing_units import words
    previous = store.one('SELECT id,status,plan,context_plan,answer,answer_messages,sent_segments FROM questions '
                         'WHERE id=? AND group_name=? AND student=?', (unit['origin'], row['group_name'], row['student']))
    if not previous or not previous['sent_segments']:
        return None
    try:
        plan = json.loads(previous['plan'] or '[]')
        frozen = json.loads(previous['answer_messages'] or '[]')
    except (TypeError, ValueError):
        return None
    if not isinstance(plan, list) or not isinstance(frozen, list) or not all(isinstance(s, str) for s in frozen):
        return None
    units = saved_units(previous)
    def same(part):
        return (part.get('origin'), part.get('unit')) == (unit.get('origin'), unit.get('unit'))
    index = next((i for i,t in enumerate(plan) if isinstance(t, dict) and same(t.get('unit') or {})), None)
    start, end = unit.get('delivery_start'), unit.get('delivery_end')
    if start is None and index == 0:
        start = 0
    if start is None and index is not None and index > 0:
        prior = plan[index-1].get('unit') or {}
        start = next((u.get('delivery_end') for u in units if u.get('unit') == prior.get('unit')
                      and u.get('origin') == prior.get('origin')), None)
    confirmed = frozen[:previous['sent_segments']]
    if type(start) is int and type(end) is int and 0 <= start < end and index is not None:
        sent = confirmed[start:end]
    else:
        # A request to send the missing manuscript can be the only delivered
        # message. It has no writing task or delivery_end in older records.
        missing = [u for u in units if u.get('source_prompt') and not u.get('source_draft')]
        sent = [s for s in confirmed if ('你写的那部分也发我一下' in s or
                re.search(r'请.{0,12}(?:补发|发来|发一下).{0,12}(?:习作|作文正文)', s))] if (
            len(missing) == 1 and same(missing[0])) else []
    if not sent:
        return None
    parts = store.all("SELECT id,kind,role,text FROM messages WHERE question_id=? AND side='left' "
                      "AND role IN ('student','context','record') ORDER BY id", (unit['origin'],))
    # _human_reply tags teacher additions only after assigning them to the
    # question. Never attribute neighbouring, unlinked group chat to this essay.
    additions = re.split(r'(?:^|\n)【老师(?:补充|人工回复)】', previous['answer'] or '')[1:]
    if len(units) > 1:
        additions = [s for s in additions if unit['kind'].replace('读后续写','续写') in s
                     and sum(u.get('kind') == unit['kind'] for u in units) == 1]
    return {'request': words(dict(parts=parts)), 'body': '\n\n'.join(sent),
            'teacher': '\n\n'.join(s.strip() for s in additions if s.strip())}


def refresh_delivered(store, row, unit):
    """Pick up a teacher's addition or newly confirmed segment since this repair was planned."""
    pair = (unit or {}).get('paired_from') or {}
    if not pair.get('delivered') or not pair.get('unit'):
        return
    earlier = store.one('SELECT id,context_plan FROM questions WHERE id=? AND group_name=? AND student=?',
                        (pair['question'], row['group_name'], row['student']))
    if earlier:
        old = next((u for u in saved_units(earlier) if u.get('unit') == pair['unit'] and u.get('kind') == unit.get('kind')), None)
        if old:
            actual = delivered_essay(store, row, old)
            if actual:
                pair['delivered'] = actual


def complete_delivered(store, row, pictures, units, settings, history=None):
    """Reconcile a prior explicit missing-material statement with a newly available original."""
    from .writing_units import PROMPT_MARK, same_essay, source_photo
    photos = [p for p in pictures if source_photo(p)]
    if not photos:
        return units
    history = recent_questions(store, row) if history is None else history
    old_units = [(r, u) for r in history for u in saved_units(r)]
    result = list(units)
    def ids(unit, field):
        return tuple(n for n,_ in unit.get(field) or [])
    def verified_text(refs):
        values = []
        for mid,_ in refs:
            part = store.one('SELECT m.text FROM messages m JOIN questions q ON q.id=m.question_id '
                             'WHERE m.id=? AND q.group_name=? AND q.student=? AND q.id<=?',
                             (mid, row['group_name'], row['student'], row['id']))
            if not part:
                return ''
            values.append(part.get('text') or '')
        return '\n'.join(values)
    proposals = {}
    for record, old in old_units:
        kind = old.get('kind')
        if kind not in PROMPT_MARK or not record['sent_segments'] or bool(old.get('source_prompt')) == bool(old.get('source_draft')):
            continue
        known, need = ('source_draft', 'source_prompt') if old.get('source_draft') else ('source_prompt', 'source_draft')
        delivered = delivered_essay(store, row, old)
        if not delivered or not re.search(r'(?:没|未|缺|无|补发|发来).{0,12}(?:原文|题面|原题|习作|作文正文)|'
                                          r'(?:原文|题面|习作).{0,6}(?:没发|未发|缺失|缺少)', delivered['body']):
            continue
        old_text = verified_text(old[known])
        if not old_text:
            continue
        eligible = []
        for page in photos:
            if page['id'] in ids(old, known):
                continue
            raw = page.get('text') or ''
            if need == 'source_prompt':
                match = PROMPT_MARK[kind].search(raw) and same_essay(kind, raw, old_text, settings)
            else:
                match = draft_page(kind, old_text, page, settings)
            if match:
                eligible.append(page)
        if len(eligible) != 1:
            continue
        page = eligible[0]
        key = (kind, need, page['id'])
        proposals.setdefault(key, {}).setdefault(ids(old, known), (record, old, known, delivered))
    for (kind, need, mid), possible in proposals.items():
        if len(possible) != 1:
            continue
        record, old, known, delivered = next(iter(possible.values()))
        page = next(p for p in photos if p['id'] == mid)
        supplied = [[page['id'], f'与上一轮{kind}对应的' + ('题面' if need == 'source_prompt' else '习作')]]
        # A repeated scan or retry must not schedule the same correction twice.
        if any(ids(u, known) == ids(old, known) and ids(u, need) == (page['id'],)
               and (r['status'] in ('CLASSIFIED','ANSWERING','ANSWERED','SENDING') or u.get('status') == 'answered')
               for r,u in old_units):
            continue
        prior = dict(question=record['id'], unit=old['unit'], delivered=delivered)
        compatible = [i for i,u in enumerate(result) if u.get('kind') == kind
                      and ids(u, need) == (page['id'],) and (not u.get(known) or ids(u, known) == ids(old, known))]
        if len(compatible) > 1:
            continue
        if compatible:
            i = compatible[0]
            existing = result[i]
            if (existing.get('paired_from') or {}).get('delivered'):
                continue
            candidate = dict(existing, **{known: old[known]})
        else:
            candidate = dict(kind=kind, label=old.get('label') or kind, prompt=[], draft=[], **{known: old[known], need:supplied})
        candidate.update(status='pending', paired_from=prior)
        if known == 'source_draft':
            candidate.update(first=old.get('first',''), last=old.get('last',''))
        if compatible:
            result[i] = candidate
        else:
            result.append(candidate)
    return result


def queue_known_repair(store, row, context, settings):
    """Queue a confirmed correction after sending, preserving ownership of all original message rows."""
    from .store import now_iso
    from .writing_units import rebind, units_to_tasks
    from time import time
    if not settings.writing_vision or not any(bool(u.get('source_prompt')) != bool(u.get('source_draft'))
                                              for u in context.get('writing_units', []) if isinstance(u, dict)):
        return None
    sent = store.one("SELECT * FROM questions WHERE id=? AND status='SENT'", (row['id'],))
    if not sent:
        return None
    # The before-send inventory normally finds the material first. This final
    # bounded check uses stored OCR only, with no network or model calls on the UI thread.
    at = event_timestamp(sent.get('created_at'))
    if at is None:
        return None
    since = (datetime.fromtimestamp(at).astimezone() - timedelta(hours=24)).isoformat(timespec='seconds')
    photos = store.all("SELECT m.id,m.question_id,m.text,m.image_path FROM messages m JOIN questions q ON q.id=m.question_id "
                       "WHERE q.group_name=? AND q.student=? AND q.id<=? AND q.created_at>=? "
                       "AND m.kind='image' ORDER BY m.id DESC LIMIT 24", (sent['group_name'], sent['student'], sent['id'], since))
    corrected = complete_delivered(store, sent, photos, [], None, history=[sent])
    if not corrected:
        return None
    key = f'writing_repair_after:{sent["id"]}'
    with store.tx() as db:
        if db.execute('SELECT 1 FROM kv WHERE key=?', (key,)).fetchone():
            return None
        covered = already_repaired(store, sent, corrected, check_newer=True)
        corrected = [u for i,u in enumerate(corrected) if i not in covered]
        if not corrected:
            return None
        new = db.execute("INSERT INTO questions(group_name,student,status,created_at,updated_at,ack_state,ack_at) "
                         "VALUES(?,?,'CLASSIFIED',?,?,'SENT',?)",
                         (sent['group_name'], sent['student'], now_iso(), time(), sent.get('ack_at') or time())).lastrowid
        child = dict(id=new, group_name=sent['group_name'], student=sent['student'])
        payload = dict(image_catalog=[])
        rebind(store, child, payload, corrected)
        tasks = units_to_tasks(corrected, '', new)
        plan = dict(writing_units=corrected, catalog_ids=[p['id'] for p in payload['image_catalog']],
                    source_question_ids=[sent['id']], scope='specific')
        db.execute('UPDATE questions SET kind=?,targets=?,reason=?,plan=?,context_plan=? WHERE id=?',
                   (tasks[0]['type'], '全文', '已发批改的缺口可由原图核实，续答', json.dumps(tasks, ensure_ascii=False),
                    json.dumps(plan, ensure_ascii=False), new))
        db.execute('INSERT INTO kv(key,value) VALUES(?,?)', (key, json.dumps(new)))
    return new


def queue_unchecked(store, row, wanted, acked):
    """Queue one re-inventory of the parent's own photos, recording immutable message references."""
    from .store import now_iso
    from time import time
    wanted = sorted({int(i) for i in wanted if str(i).isdigit()})
    if not wanted:
        return None
    key = f'writing_unchecked_job:{row["id"]}'
    with store.tx() as db:
        if db.execute('SELECT 1 FROM kv WHERE key=?', (key,)).fetchone():
            return None
        # Older releases kept only this reverse pointer and moved the photos to
        # the child. An existing child owns the recheck even on such databases.
        if db.execute("SELECT 1 FROM questions q JOIN kv k ON k.key='supplement_of:' || q.id "
                      "WHERE k.value=? AND q.group_name=? AND q.student=? LIMIT 1",
                      (json.dumps(row['id']), row['group_name'], row['student'])).fetchone():
            return None
        marks = ','.join('?' for _ in wanted)
        photos = [m[0] for m in db.execute(
            f"SELECT m.id FROM messages m JOIN questions q ON q.id=m.question_id WHERE m.id IN ({marks}) "
            "AND m.question_id=? AND q.group_name=? AND q.student=? AND q.status='SENT' AND m.kind='image' ORDER BY m.id",
            (*wanted, row['id'], row['group_name'], row['student']))]
        if not photos:
            return None
        new = db.execute("INSERT INTO questions(group_name,student,status,created_at,updated_at,ack_state,ack_at) "
                         "VALUES(?,?,'READY',?,?,'SENT',?)", (row['group_name'],row['student'],now_iso(),time(),acked)).lastrowid
        db.executemany('INSERT INTO kv(key,value) VALUES(?,?)', [
            (f'supplement_of:{new}', json.dumps(row['id'])), (key, json.dumps(dict(child=new, photos=photos)))])
    return new, photos


def attach_unchecked(store, row, payload):
    """Resolve the internal job's references again on restart, leaving the source question untouched."""
    origin = store.get(f'supplement_of:{row["id"]}')
    if type(origin) is not int or not 0 < origin < row['id']:
        return
    record = store.get(f'writing_unchecked_job:{origin}')
    if not isinstance(record, dict) or record.get('child') != row['id']:
        return  # A legacy child has real message rows of its own.
    wanted = [i for i in record.get('photos') or [] if type(i) is int]
    payload['writing_recheck_photos'] = []
    if not wanted:
        return
    marks = ','.join('?' for _ in wanted)
    sources = store.all(f"SELECT m.id,m.question_id,m.kind,m.text,m.role,m.image_path,m.seen_at FROM messages m "
                        f"JOIN questions q ON q.id=m.question_id WHERE m.id IN ({marks}) AND m.question_id=? "
                        "AND q.group_name=? AND q.student=? AND m.kind='image' ORDER BY m.id",
                        (*wanted, origin, row['group_name'], row['student']))
    catalog = payload['image_catalog']
    by_id = {p['id']:p for p in catalog}
    for source in sources:
        mid = source['id']
        if mid not in by_id:
            source['image_number'] = len(catalog) + 1
            catalog.append(source)
        else:
            source['image_number'] = by_id[mid]['image_number']
        payload['parts'].append(source)
        payload['writing_recheck_photos'].append(mid)
