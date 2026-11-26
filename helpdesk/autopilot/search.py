"""Optional original-question search; candidate text is checked before teaching."""
from contextlib import contextmanager
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re
import threading
import time
import urllib.request

from .zyb_search import ZybConfig, search_originals, _post_search
from .print_text import clean_print, read_print
from .cloze_reference import verified_cloze_notes


def health(data_dir=None):
    """Whether the local service answers; with data_dir, also whether its last results could be trusted."""
    try:
        with urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3) as response:
            value = json.load(response)
        ok = value == {'status': 'ok', 'protocolVersion': '14.53.0'}
        if not ok:
            return dict(ok=False, message='8080 端口的服务版本不匹配')
    except (OSError, ValueError) as error:
        return dict(ok=False, message='搜题服务未连接，请启动本机作业帮搜题服务', error=type(error).__name__)
    state = _load_check(data_dir) if data_dir else {}
    if state.get('verdict') == 'degraded':
        since = time.strftime('%H:%M', time.localtime(state.get('since') or state['checked_at']))
        last = time.strftime('%H:%M', time.localtime(state['checked_at']))
        return dict(ok=False, degraded=True,
                    message=f'服务连着，但结果不可信：{since} 起，之前搜到过的原题也搜不到（最近一次复查 {last}，下次搜题时再查）')
    if state.get('verdict') == 'unknown' and state.get('reason'):
        last = time.strftime('%H:%M', time.localtime(state['checked_at']))
        since = state.get('since')
        prefix = (f'此前已从 {time.strftime("%H:%M", time.localtime(since))} 起判为不可信；' if since else '')
        return dict(ok=False, message=f'本机服务在线，{prefix}{last} 原题复查失败（{state["reason"]}）。搜题时按间隔复查。')
    return dict(ok=True, message='搜题服务连接正常')


# A degraded Zuoyebang answers every image with unrelated items (11-24 from about 19:55:
# primary-school questions even for #144's photo, which it had found at 13:00), while
# /healthz still says ok. A photo covered in handwriting gets the same kind of answer on a
# healthy day, so only searching a photo it found before tells the two apart.
CHECK_FILE = 'zyb-search-check.json'
CHECK_TRUSTED_SECONDS = 600     # a passed check vouches for unrelated results this long
CHECK_AGAIN_SECONDS = 600       # a failed check is repeated at most this often
_probe_lock = threading.Lock()
_state_lock = threading.Lock()


def _load_check(data_dir):
    try:
        return json.loads((Path(data_dir) / CHECK_FILE).read_text(encoding='utf8'))
    except (OSError, ValueError):
        return {}


def _save_check(data_dir, state):
    path = Path(data_dir) / CHECK_FILE
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(state, ensure_ascii=False), encoding='utf8')
    temporary.replace(path)


def remember_known_good(settings, path, digest, text, question=None, image=None, *, live_run=None):
    """The newest photo whose own OCR confirmed its original becomes the photo the check searches."""
    with _state_lock:
        state = _load_check(settings.data_dir)
        now = time.time()
        # A fresh search finding the same known original is a recovery probe in
        # its own right. Replaying a saved response says nothing about the upstream.
        if (live_run is not None and state.get('verdict') in ('unknown', 'degraded')
                and (state.get('reference') or {}).get('sha256') == digest):
            state.update(verdict='ok', reason=None, since=None, checked_at=now, longest=live_run)
            state['history'] = (state.get('history') or [])[-19:] + [
                dict(at=now, verdict='ok', photo=digest[:12], longest=live_run, source='live_original')]
        state['reference'] = dict(path=str(path), sha256=digest, text=text, question=question, image=image,
                                  found_at=now)
        _save_check(settings.data_dir, state)


def _known_good_from_history(settings, *, exclude='', allowed=None):
    """Before any photo has been remembered: the newest one in the records that matched on its own OCR."""
    import sqlite3
    db = sqlite3.connect(f'file:{settings.db_path}?mode=ro', uri=True)
    try:
        rows = db.execute("SELECT id, search_result FROM questions WHERE search_result LIKE '%\"MATCHED\"%' "
                          "ORDER BY id DESC LIMIT 50").fetchall()
        for question, raw in rows:
            for record in json.loads(raw or '{}').get('images') or []:
                if record.get('status') != 'MATCHED' or record.get('matched_on') or not record.get('matches'):
                    continue
                digest = record.get('image_sha256')
                if digest == exclude or (allowed is not None and digest not in allowed):
                    continue
                wanted = record['matches'][0].get('candidate_id')
                text = next((c.get('text') for c in record.get('candidates') or [] if c.get('hint_id') == wanted), '')
                if not text or not record.get('image_sha256'):
                    continue
                for (path,) in db.execute("SELECT image_path FROM messages WHERE question_id=? AND image_path IS NOT NULL "
                                          "ORDER BY id DESC", (question,)):
                    if path and Path(path).is_file() and sha256(Path(path).read_bytes()).hexdigest() == record['image_sha256']:
                        return dict(path=path, sha256=record['image_sha256'], text=text, question=question,
                                    image=record.get('image'), found_at=None)
    finally:
        db.close()
    return None


def search_check(settings, config):
    """Can Zuoyebang still find a photo it found before? verdict 'ok', 'degraded', or 'unknown'.

    Searched without the per-image cache, so the answer is today's. One check at a time; a
    recent verdict is reused, so a burst of unmatched photos costs one extra search (two while failing).
    Never raises: a check that cannot be made leaves the search handled as before ('unknown').
    """
    try:
        return _search_check(settings, config)
    except Exception as error:
        return dict(verdict='unknown', reason=str(error) or type(error).__name__)


def _search_check(settings, config):
    with _probe_lock:
        state = _load_check(settings.data_dir)
        age = time.time() - (state.get('checked_at') or 0)
        if state.get('verdict') == 'ok' and age < CHECK_TRUSTED_SECONDS or \
                state.get('verdict') in ('degraded', 'unknown') and age < CHECK_AGAIN_SECONDS:
            return dict(verdict=state['verdict'], checked_at=state['checked_at'],
                        reason=state.get('reason'), since=state.get('since'), reused=True)
        reference = state.get('reference')
        if not reference or not Path(reference['path']).is_file() or \
                sha256(Path(reference['path']).read_bytes()).hexdigest() != reference['sha256']:
            reference = _known_good_from_history(settings, allowed=config.authorized_image_sha256)
            if not reference:
                return dict(verdict='unknown', reason='没有之前确认过原题的照片可供复查')
        started = time.time()
        checked = []
        reason = None
        longest = 0
        matches = []
        for attempt in range(2):
            if attempt:
                # A removed or intermittently missing question alone cannot establish
                # an outage. Use the second existing probe for another known original.
                import sqlite3
                try:
                    alternate = _known_good_from_history(settings, exclude=reference['sha256'],
                                                         allowed=config.authorized_image_sha256)
                except (sqlite3.Error, OSError, ValueError):
                    alternate = None
                if alternate:
                    reference = alternate
                time.sleep(2)
            response = search_originals({'attachments': [{'path': reference['path'], 'sha256': reference['sha256']}]},
                                        config=config, sender=_post_search)
            detail = (response.get('images') or [{}])[0]
            if detail.get('status') in (None, 'UNAVAILABLE'):
                reason = detail.get('error') or 'ZYB_CHECK_UNAVAILABLE'
                checked.append(dict(photo=reference['sha256'][:12], error=reason))
                break
            matches, longest = confirm(reference['text'], detail.get('question_candidates') or [])
            checked.append(dict(photo=reference['sha256'][:12], longest=longest, matched=bool(matches)))
            if matches:
                break
        verdict = 'unknown' if reason else 'ok' if matches else 'degraded'
        now = time.time()
        with _state_lock:
            state = _load_check(settings.data_dir)
            if state.get('verdict') == 'ok' and (state.get('checked_at') or 0) > started:
                return dict(verdict='ok', checked_at=state['checked_at'], reused=True)
            if (matches or not state.get('reference')) and ((state.get('reference') or {}).get('found_at') or 0) <= started:
                state['reference'] = reference          # unless a newer photo was remembered during the search
            # An inconclusive transport failure cannot establish recovery.
            since = state.get('since') or (now if verdict == 'degraded' else None)
            state.update(verdict=verdict, checked_at=now, longest=longest, reason=reason,
                         since=None if verdict == 'ok' else since)
            state['history'] = (state.get('history') or [])[-19:] + [dict(at=now, verdict=verdict, longest=longest, probes=checked)]
            _save_check(settings.data_dir, state)
        return dict(verdict=verdict, reason=reason, checked_at=now, longest=longest, since=state['since'],
                    reference=reference['sha256'][:12], probes=checked, reused=False)


def _forget_search(cache, upload_sha256):
    """A degraded answer must not stand as this photo's search result: the next search asks again."""
    from .zyb_search_journal import forget
    try:
        forget(cache, upload_sha256)
    except Exception:
        pass               # best effort: at worst a later search reuses the noise, as before this check


@lru_cache(maxsize=128)
def _verbatim_score(photo, original, minimum):
    from difflib import SequenceMatcher
    match = SequenceMatcher(None, photo, original, autojunk=False)
    longest = match.find_longest_match().size
    # Neither acceptance rule can pass below this length. Coverage is only reported for matches.
    if longest < minimum:
        return longest, 0.0
    covered = sum(block.size for block in match.get_matching_blocks() if block.size >= 8)
    return longest, covered / len(photo)


def verbatim_matches(text, candidates, *, run=150, short_run=100, coverage=0.5):
    """Candidates whose original shares a long verbatim stretch with this photo's text.

    Printed passage text that agrees letter for letter over 150 characters (or
    100 and half the photo's text) is the same original; asking a model to
    confirm it again rejected every real match so far (the photo's OCR mixes in
    the student's handwriting, the model then judged it unconfirmable).
    Returns (matches, longest run seen) — matches in match_original's shape.
    """
    from .vision import text_key
    key = text_key(text or '')
    best, out = 0, []
    if len(key) < 40:
        return out, best
    for c in candidates:
        other = text_key(c.get('text') or '')
        if not other:
            continue
        longest, covered = _verbatim_score(key, other, min(run, short_run))
        best = max(best, longest)
        if longest >= run or (longest >= short_run and covered >= coverage):
            out.append(dict(candidate_id=c['hint_id'], mapping=f'原文逐字一致：连续 {longest} 字，覆盖照片文字 {covered:.0%}',
                            reason=f'照片文字与候选原文连续 {longest} 字完全相同'))
    return out, best


def _on_photo(piece, photo):
    """Share of `piece` found, in order, in the stretch of the photo where it fits best (OCR slips cost a little)."""
    from difflib import SequenceMatcher
    if len(piece) < 8:
        return 0.0
    m = SequenceMatcher(None, piece, photo, autojunk=False).find_longest_match(0, len(piece), 0, len(photo))
    if m.size < 6:
        return 0.0
    start = max(0, m.b - m.a - 8)
    window = photo[start:start + len(piece) + 16]
    blocks = SequenceMatcher(None, piece, window, autojunk=False).get_matching_blocks()
    return sum(b.size for b in blocks if b.size >= 4) / len(piece)


def question_matches(text, candidates, longest, *, passage_run=40, questions=2, options=2, share=0.85):
    """Candidates whose numbered questions are on the photo, stem and options letter for letter.

    A second check beside verbatim_matches, not a lower bar for it: the passage
    can be mostly hidden (11-20 #59: another sheet lay over it, 80 characters
    agreed in a row, short of 150) while the questions below it are in full view.
    Confirmed when at least `questions` of the candidate's questions show their
    stem and at least `options` of their options on the photo, and the passage
    itself still shares a verbatim stretch of `passage_run` characters.
    """
    from .vision import shared_run, text_key
    photo = text_key(text or '')
    out = []
    if len(photo) < 40 or longest < passage_run:
        return out
    for c in candidates:
        found = []
        for q in c.get('questions') or []:
            stem = text_key(q.get('stem') or '')
            if len(stem) < 15 or _on_photo(stem, photo) < share:
                continue
            seen = sum(_on_photo(text_key(v or ''), photo) >= share for v in (q.get('options') or {}).values())
            if seen >= options:
                found.append(q.get('number'))
        if len(found) >= questions:
            candidate_run = shared_run(photo, text_key(c.get('passage') or ''))
            if candidate_run < passage_run:
                continue
            out.append(dict(candidate_id=c['hint_id'],
                            mapping=f'题干和选项逐字一致：{len(found)} 道题；原文连续 {candidate_run} 字一致',
                            reason=f'照片上有候选原题的 {len(found)} 道题（题干和选项），原文也有连续 {candidate_run} 字相同'))
    return out


def confirm(text, candidates):
    """(matches, longest run): the passage letter for letter, or else its questions (question_matches)."""
    matches, longest = verbatim_matches(text, candidates)
    if not matches:
        matches = question_matches(text, candidates, longest)
    return matches, longest


def printed_excerpt(candidate, transcriptions):
    """Union source-word spans independently seen on the page, keeping their printed order."""
    from difflib import SequenceMatcher
    tokens = re.compile(r"[a-z]+(?:['’][a-z]+)*|\d+", re.I | re.ASCII)
    original = candidate.get('text') or ''
    positions = list(tokens.finditer(original))
    words = [m[0].casefold() for m in positions]
    spans = set()
    for transcript in dict.fromkeys(filter(None, transcriptions)):
        observed = [m[0].casefold() for m in tokens.finditer(transcript)]
        for start, _, length in SequenceMatcher(None, words, observed, autojunk=False).get_matching_blocks():
            if length >= 6 and sum(len(w) for w in words[start:start + length]) >= 30:
                spans.add((start, start + length))
    merged = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return '\n[…]\n'.join(original[positions[a].start():positions[b - 1].end()] for a, b in merged)


def for_task(evidence, task, *, multipart=False):
    """On a mixed page, teach a supplementary passage only to the task that names it."""
    materials = evidence.get('task_materials')
    if materials and (task or {}).get('material') not in materials:
        return False
    if not (evidence.get('supplemental') or evidence.get('mixed_page')):
        return True
    if not task:
        return False
    from .paper_context import _reading_material_words
    from .semantic_review import review_kind
    material = task.get('checked_section') or task.get('material') or ''
    kind = evidence.get('paper_kind')
    if kind and kind != review_kind(task):
        return False
    title = evidence.get('verified_title')
    mixed = evidence.get('mixed_page')
    heading = _reading_material_words(re.split(r'[（(]', material, maxsplit=1)[0])
    named = heading if len(heading) >= 2 else _reading_material_words(material)
    if title:
        title_words = _reading_material_words(title)
        if title.casefold() in material.casefold() or len(named & title_words) >= 2:
            return True
        return bool(not named and not mixed and kind and len(task.get('images') or []) == 1)
    if kind and (not mixed or evidence.get('unique_kind')) and len(task.get('images') or []) == 1 and '全部可见' in str(task.get('targets') or ''):
        return True
    if not (multipart or task.get('_multipart') or mixed or len(named) >= 2):
        return True
    printed = _reading_material_words(evidence.get('scope_passage') or evidence.get('passage') or evidence.get('text') or '')
    return len(named & printed) >= 2


def bind_task_evidence(payload, tasks):
    """A frozen plan can name two different exercises on a photo with just one provider original."""
    from .semantic_review import review_kind
    from .vision import text_key
    records = (payload.get('search_result') or {})
    if not isinstance(records, dict):
        records = {}
    by_source = {}
    for row in records.get('images') or []:
        for match in row.get('matches') or []:
            match.pop('task_materials', None)
            by_source.setdefault((row['image'], match.get('candidate_id')), []).append(match)
    for key in payload.get('answer_keys') or []:
        key.pop('task_materials', None)
        by_source.setdefault((key['image'], key.get('candidate_id')), []).append(key)
    for ref in payload.get('references') or []:
        if ref.get('keyword_verified'):
            continue
        ref.pop('task_materials', None)
        peers = [t for t in tasks if ref['image'] in (t.get('images') or [])]
        if ref.get('supplemental') or ref.get('mixed_page') or len({t.get('material') for t in peers}) < 2:
            continue
        if any(not t.get('material') for t in peers):
            continue
        passage = ref['text']
        printed = text_key(passage)
        continuation = bool(re.search(r'根据.{0,35}段落开头语.{0,15}续写', passage[:120]))
        matched = []
        for task in peers:
            title = re.split(r'[（(]|\.\.\.|…', task['material'], maxsplit=1)[0]
            phrase = text_key(' '.join(re.findall(r'[A-Za-z0-9]+', title)))
            quotes = re.findall(r'["“]([^"”]{8,100})["”]', title)
            quoted = any(len(text_key(q)) >= 12 and len(q.split()) >= 3 and text_key(q) in printed for q in quotes)
            if ((len(phrase) >= 12 and phrase in printed) or quoted or
                    (continuation and review_kind(task) == '读后续写')):
                matched.append(task['material'])
        if matched:
            ref['task_materials'] = matched
            if ref.get('candidate_id'):
                for item in by_source.get((ref['image'], ref['candidate_id']), []):
                    item['task_materials'] = matched


def task_references(payload, task):
    return [r for r in payload.get('references') or [] if for_task(r, task)]


def candidates_for(record, task=None):
    """Provider and bank candidates with their per-photo match scope, including older journals."""
    matches = {m.get('candidate_id'): m for m in record.get('matches') or []}
    for source in ('candidates', 'bank_candidates'):
        for candidate in record.get(source) or []:
            if not isinstance(candidate, dict):
                continue
            match = matches.get(candidate.get('hint_id'))
            bank_entry = source == 'bank_candidates' or (candidate.get('hint_id') or '').startswith('bank:')
            if task is not None and bank_entry:
                if not match:
                    continue
                if not match.get('supplemental') and not match.get('mixed_page'):
                    # 1.0.18 stored these in the provider list without match scope.
                    match = dict(candidate, supplemental=True, mixed_page=len(matches) > 1,
                                 paper_kind=candidate.get('verified_kind'))
            if task is not None and match and not for_task(match, task):
                continue
            yield candidate


def parse_key(raw):
    """An answer key as {original number: answer}: "1.has been credited；2.and", "41.B；42.C", "41-45BCDBC"."""
    import re
    text = re.sub(r'<[^>]+>', ' ', raw or '')
    key = {}
    for m in re.finditer(r'(\d{1,3})\s*[-~—–]\s*(\d{1,3})\s*[:：.．]?\s*([A-Ga-g]{2,})', text):
        a, b, letters = int(m.group(1)), int(m.group(2)), m.group(3).upper()
        if b - a + 1 == len(letters):
            key.update({a + i: ch for i, ch in enumerate(letters)})
    for m in re.finditer(r'(?<![\d\-–—~])(\d{1,3})\s*[.、．:：)）]\s*([^；;\n]+?)(?=\s*(?:[；;\n]|\s\d{1,3}\s*[.、．:：)）]|$))', text):
        number, value = int(m.group(1)), m.group(2).strip(' ,，。')
        if number not in key and value and len(value) <= 60:
            key[number] = value
    return key


def _key_value(raw):
    return re.sub(r'^\s*【答案】\s*', '', raw or '').strip()


def _letter(raw):
    value = _key_value(raw)
    return value.upper() if re.fullmatch(r'[A-Ga-g]', value) else ''


def answer_same(ours, theirs):
    """Compare complete answers, including word boundaries in grammar responses."""
    def words(raw):
        value = _key_value(raw).casefold().replace('’', "'")
        return re.findall(r"[a-z0-9]+(?:['-][a-z0-9]+)*", value)
    a, b = words(ours), words(theirs)
    return bool(a) and a == b


def answer_fits(ours, reference, *, grammar=False):
    """A grammar fill may use any explicitly listed word, but may not add a wrong alternative."""
    proposed, allowed = (_key_value(v).casefold().replace('／', '/').replace('’', "'") for v in (ours, reference))
    separator = r'/|或者|或|\s+or\s+'
    if not grammar or not (re.search(separator, proposed) or re.search(separator, allowed)):
        return answer_same(ours, reference)
    choices = {v.strip() for v in re.split(separator, proposed)}
    key = {v.strip() for v in re.split(separator, allowed)}
    # Only complete single-word alternatives. A phrase such as "his/her car"
    # has a shared suffix and cannot safely be split into two independent fills.
    if not all(re.fullmatch(r"[a-z]+(?:['-][a-z]+)*", v) and (len(v) > 1 or v in ('a', 'i')) for v in choices | key):
        return proposed == allowed
    return choices <= key


def _key_positions(raw, anchors, blank_numbers):
    """Translate a source option through the question and option labels read from the paper."""
    result = {}
    original_key = parse_key(raw)
    numbers = sorted(original_key)
    if (numbers and len(numbers) == len(blank_numbers) and numbers[-1] - numbers[0] + 1 == len(numbers)
            and any(not _letter(v) for v in original_key.values())):
        return {k: (n, _key_value(original_key[k])) for k, n in zip(numbers, blank_numbers) if n is not None}
    for original, answer in original_key.items():
        anchor = anchors.get(str(original)) or {}
        label = _letter(answer)
        if label and label in (anchor.get('labels') or {}):
            result[original] = (int(anchor['number']), anchor['labels'][label])
    return result


def student_key(raw, anchors, blank_numbers=()):
    return {n: value for n, value in _key_positions(raw, anchors, blank_numbers).values()}


def _merge_positions(item, positions, record, identity):
    sources = item['source_numbers']
    occupied = {n: source for source, n in sources.items()}
    for source, (n, value) in positions.items():
        if ((source in sources and sources[source] != n) or (n in occupied and occupied[n] != source)
                or (n in item['student_key'] and not answer_same(item['student_key'][n], value))):
            conflict = dict(paper=identity, original=source, proposed=n, retained=sources.get(source),
                            occupied_by=occupied.get(n), answer=value)
            notes = record.setdefault('mapping_conflicts', [])
            if conflict not in notes:
                notes.append(conflict)
            continue
        sources[source] = n
        occupied[n] = source
        item['student_key'][n] = value


def summary_answers(summary, *, grammar=False):
    """{number: answer} of a closing summary; 待定 left out."""
    import re
    from .segments import summary_items
    agent = {}
    for number, letter, words in summary_items(summary or '', grammar=grammar):
        digits = re.sub(r'\D', '', str(number))
        if digits and words != '待定' and (letter or words):
            agent[int(digits)] = (letter or words).strip()
    return agent


def key_conflicts(summary, key, *, grammar=False):
    """Only compare answers at independently located question/option positions.

    Older records contain just the original key. A letter missing from that
    version can still prompt a review, but agreement cannot establish alignment.
    """
    agent = summary_answers(summary, grammar=grammar)
    if not agent or not key:
        return None
    if 'key' in key:
        original = parse_key(key['key'])
        paper = {int(n): answer for n, answer in (key.get('student_key') or {}).items() if str(n).isdigit()}
    else:
        original, paper = key, {}
    if not original:
        return None
    pairs = [(n, agent[n], paper[n]) for n in sorted(agent.keys() & paper.keys())]
    wrong = [(n, a, k) for n, a, k in pairs if not answer_fits(a, k, grammar=grammar)]
    unverified = sorted(agent.keys() - paper.keys())
    letters = {_letter(v) for v in original.values()} - {''}
    absent = [(n, agent[n]) for n in unverified if _letter(agent[n]) and _letter(agent[n]) not in letters
              ] if not key.get('located_only') and len(letters) >= 2 and all(_letter(v) for v in original.values()) else []
    return dict(aligned=bool(pairs), agree=len(pairs) - len(wrong), pairs=pairs,
                wrong=wrong, absent=absent, unverified=unverified)


def key_check(summary, key, *, grammar=False):
    """Report the verified portion and explicitly identify questions without an anchor."""
    found = key_conflicts(summary, key, grammar=grammar)
    if found is None:
        return None
    details = []
    if found['pairs']:
        numbers = '、'.join(str(n) for n, _, _ in found['pairs'])
        details.append(f'已定位第{numbers}题，一致 {found["agree"]}/{len(found["pairs"])}')
    if found['wrong']:
        details.append('不一致：' + '；'.join(f'第{n}题 讲解 {a}，作业帮 {k}' for n, a, k in found['wrong']))
    if found['unverified']:
        numbers = '、'.join(str(n) for n in found['unverified'])
        details.append(f'第{numbers}题缺少题号或选项定位，未核对')
    if found['absent']:
        details.append('、'.join(f'第{n}题 {a}' for n, a in found['absent']) + ' 不在该版本原题答案里')
    return '作业帮答案核对：' + '；'.join(details)


ERASED = ('去手写后文字', '去手写后重搜')


def _bank(settings, text, digest, record):
    """Ask the local paper bank (paper_bank.find); its answer is recorded on the photo either way."""
    try:
        from .paper_bank import find
        found = find(settings, text, digest)
    except Exception as error:
        record['bank'] = dict(error=str(error) or type(error).__name__)
        return None
    record['bank'] = dict(matched=[m['candidate_id'] for m in found['matches']], longest=found['longest'],
                          levels={k: v for k, v in found['levels'].items() if k in {m['candidate_id'] for m in found['matches']}})
    return found


def _remember(settings, record, candidates, matches, keys, analyses, *, how=''):
    """Keep Zuoyebang originals confirmed on this photo in the paper bank (never fails the search)."""
    try:
        from .paper_bank import remember
        for match in matches:
            if not match['candidate_id'].startswith('bank:'):
                candidate = next(c for c in candidates if c['hint_id'] == match['candidate_id'])
                remember(settings, candidate, raw_key=keys.get(match['candidate_id']) or '',
                         analysis=analyses.get(match['candidate_id']) or '', photo_sha=record.get('image_sha256') or '',
                         how=how or record.get('matched_on') or '原图')
    except Exception as error:
        record['bank_saved'] = str(error) or type(error).__name__


def _same_passage(first, second):
    """Use the existing 100-character common-run threshold, over both complete normalized texts."""
    if first == second:
        return True
    short, long = sorted((first, second), key=len)
    if len(short) < 100:
        return False
    spans = {short[i:i + 100] for i in range(len(short) - 99)}
    return any(long[i:i + 100] in spans for i in range(len(long) - 99))


def _second_passage(candidate, confirmed, transcripts):
    """Require print from a different passage before occupying the shared local vision model."""
    from .vision import text_key
    passage = text_key(candidate.get('passage') or candidate.get('text') or '')
    if len(passage) < 40 or any(passage in prior for prior in confirmed):
        return False
    # Fixed windows avoid running a full sequence alignment for every rejected hit.
    chunks = {passage[i:i + 40] for i in range(len(passage) - 39)}
    for page in transcripts:
        observed = text_key(page)
        for i in range(len(observed) - 39):
            span = observed[i:i + 40]
            if span in chunks and all(span not in prior for prior in confirmed):
                return True
    return False


def _needs_local(pending, bank_candidates, bank_matches, passages, proof):
    """Spend a model read on an unresolved page or a second article with printed or photo-link evidence."""
    from .vision import text_key
    if passages:
        return any(_second_passage(c, passages, proof) for c in pending + bank_candidates)
    if not bank_candidates or not printed_excerpt(bank_candidates[0], proof):
        return True
    first = bank_candidates[0]
    first_passage = text_key(first.get('passage') or first['text'])
    linked = {m['candidate_id'] for m in bank_matches if m.get('exact_photo')}
    for candidate in bank_candidates[1:]:
        if candidate['hint_id'] in linked:
            passage = text_key(candidate.get('passage') or candidate['text'])
            if len(passage) >= 100 and not _same_passage(first_passage, passage):
                return True
    return any(_second_passage(c, [first_passage], proof) for c in pending + bank_candidates[1:])


def _joint_reading(path, settings, grade, candidates, raw, record):
    """Reuse the existing grade. A failed or inconclusive local read leaves normal search available."""
    from .reading_match import confirmed_print, plausible, stem_numbers
    if len(candidates) != 1 or record.get('error') or record.get('search_degraded'):
        return ''
    candidate = candidates[0]
    try:
        if not plausible(candidate, raw):
            return ''
        if not grade:
            from .grading import _grade_key
            saved = settings.data_dir / 'u2-grade' / (_grade_key(path, settings) + '.json')
            if not saved.is_file():
                return ''
            grade = json.loads(saved.read_text(encoding='utf-8'))
        numbers = stem_numbers(grade, candidate)
        if not numbers:
            return ''
        # An already-paid clean image is usable immediately, with no model wait.
        cached = clean_print(path, settings, cached_only=True)
        if cached.get('status') == 'CLEANED' and cached.get('text'):
            record['handwriting_erase'] = cached
            return ''
        local = read_print(path, settings)
        page = confirmed_print(candidate, numbers, local.get('text') or '', raw) if local.get('status') == 'CLEANED' else ''
        record['print_match'] = dict(status=local.get('status'), confirmed=bool(page), numbers=numbers)
        return page
    except Exception as error:
        record['print_match'] = dict(status='UNAVAILABLE', error=str(error) or type(error).__name__)
        return ''


class KeywordBudget:
    """One wall-clock budget; each photo also has a cumulative 22s allowance."""
    def __init__(self, saved=None, save=None):
        now, wall = time.monotonic(), time.time()
        self.saved = dict(saved or {})
        restore = lambda until: now + max(0, until-wall)
        self.deadline = restore(self.saved['deadline']) if self.saved.get('deadline') else None
        self.images = self.saved['images'] = {str(k): dict(v) for k, v in (self.saved.get('images') or {}).items()}
        # If interrupted in an earlier process/call, charge the elapsed part of
        # the outstanding image's reservation rather than giving it a new 22s.
        for image in self.images.values():
            if image.get('started_at') is not None:
                image['spent'] = min(22, image.get('spent', 0) + max(0, wall-image.pop('started_at')))
        self.save = save

    def _persist(self):
        if self.save is not None:
            self.save(self.saved)

    @contextmanager
    def image(self, number):
        now = time.monotonic()
        number = str(number)
        if self.deadline is None:
            self.deadline = now + 60
            self.saved['deadline'] = time.time() + 60
        image = self.images.setdefault(number, dict(spent=0))
        deadline = min(self.deadline, now + max(0, 22-image['spent']))
        image['started_at'] = time.time()
        self._persist()
        try:
            yield deadline
        finally:
            image['spent'] = min(22, image['spent'] + max(0, time.monotonic()-now))
            image.pop('started_at', None)
            self._persist()


def keyword_budget_revision(question, wanted):
    """Retry the same input with the same budget; a new student input starts fresh."""
    fields = ('id', 'question_id', 'kind', 'role', 'text', 'image_path', 'quote')
    parts = [tuple(p.get(field) for field in fields) for p in question.get('parts', ())]
    # The plan may have recovered a previously missing image. Use durable photo
    # IDs rather than a model-generated description or transient status/time.
    relevant = [tuple(p.get(field) for field in fields) for p in question.get('image_catalog', ())
                if not wanted or p.get('image_number') in wanted]
    return sha256(json.dumps([parts, relevant], ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


LOCAL_LOOKUP_SECONDS = 5  # cache, paper bank and in-order sources only; no network or paid reader


def _bounded_keyword_call(deadline, action):
    """Stop waiting at the deadline, even inside synchronous PDF rendering/OCR."""
    from queue import Queue, Empty
    if time.monotonic() >= deadline:
        raise TimeoutError('关键词补查时间预算已用完')
    outcome = Queue(maxsize=1)

    def run():
        try:
            outcome.put((True, action()))
        except Exception as error:
            outcome.put((False, error))

    threading.Thread(target=run, daemon=True, name='keyword-lookup').start()
    try:
        ok, value = outcome.get(timeout=max(0, deadline-time.monotonic()))
    except Empty:
        raise TimeoutError('关键词补查时间预算已用完') from None
    if time.monotonic() >= deadline:
        raise TimeoutError('关键词补查时间预算已用完')
    if not ok:
        raise value
    return value


def _keyword_reference(settings, tasks, path, raw, number, record, grade, source_parts=(), *, deadline=None, sources=(), local_only=False):
    """Attach a verified excerpt only to the exercise owning this photo."""
    page_tasks = [task for task in tasks if not task.get('images') or number in task['images']]
    if len(page_tasks) != 1:
        return None
    task = page_tasks[0]
    if number not in (task.get('images') or ()) or task.get('type') not in ('阅读理解', '完形填空', '七选五', '语法填空'):
        return None
    if deadline is None:
        deadline = time.monotonic() + 22
    # The budget bounds network waits. Saved results, the paper bank and sources
    # already verified in this order cost nothing, so a retried order whose
    # budget ran out earlier still gets the excerpts its first run verified.
    expired = time.monotonic() >= deadline
    if expired:
        local_only = True
        deadline = time.monotonic() + LOCAL_LOOKUP_SECONDS
    try:
        from .keyword_search import candidate_links, lookup
        secondary = (record.get('handwriting_erase') or {}).get('text') or ''
        if not secondary:
            secondary = _bounded_keyword_call(deadline, lambda: read_print(path, settings, cached_only=True)).get('text') or ''
        material = task.get('material') or ''
        links = candidate_links(source_parts)
        hit = _bounded_keyword_call(deadline, lambda: lookup(
            settings, raw, secondary, record['image_sha256'], material=material, source_urls=links, deadline=deadline, sources=sources, local_only=local_only))
        # Only the opt-in joint mode requests a fresh local transcription. No paid reader is invoked here.
        if not local_only and hit.get('status') == 'NO_KEYWORDS' and not secondary and settings.print_reader == 'joint':
            secondary = _bounded_keyword_call(deadline, lambda: read_print(path, settings, deadline=deadline)).get('text') or ''
            if secondary:
                hit = _bounded_keyword_call(deadline, lambda: lookup(
                    settings, raw, secondary, record['image_sha256'], material=material, source_urls=links, deadline=deadline, sources=sources, local_only=local_only))
        if expired and hit.get('status') != 'MATCHED':
            hit = dict(status='BUDGET_EXPIRED')
        record['keyword_search'] = hit
        if hit.get('status') == 'BUDGET_EXPIRED':
            record['keyword_budget_expired'] = True
        if hit.get('status') == 'MATCHED':
            materials = grade.get('materials') or []
            if hit.get('source_only') or len(materials) > 1 or (materials and materials[0].get('type') not in (None, '', task['type'])):
                # The page matched, but the cited paragraph could belong to the neighbouring exercise.
                record['keyword_search'] = dict(hit, source_only=True)
                return None
            return dict(source=hit['source'], image=number, text=hit['text'], task_materials=[task.get('material')], keyword_verified=True,
                        mapping='与本张题图逐字吻合的原文片段，省略处不连续；答案以当前题的印刷依据为准。')
    except TimeoutError:
        record['keyword_search'] = dict(status='BUDGET_EXPIRED')
        record['keyword_budget_expired'] = True
    except Exception as error:
        record['keyword_search'] = dict(status='UNAVAILABLE', error=str(error) or type(error).__name__)
    return None


def _reviewed_task_pages(question, tasks, *, semantic_print=False):
    """Only omit a new derivative if all owners can load independently checked original material."""
    from .common import question_numbers
    from .gap_review import prepare
    from .blank_evidence import grammar_blank_evidence, reviewed_explanation
    if ((question.get('context_plan') or {}).get('scope') in ('all_batch', 'remaining_batch')
            or (question.get('reading') or {}).get('find_wrong')):
        return set()
    catalog = question.get('image_catalog') or []
    supported, other, seen = set(), set(), set()
    for task in tasks:
        pages = set(task.get('images') or [])
        if not pages:
            return set()  # an unscoped task may need any page
        # One photograph can contain parts of two exercises with distinct provider references.
        other.update(seen & pages)
        seen.update(pages)
        target = (task.get('targets') or '').strip()
        numbered = re.fullmatch(r'[\d第题空小、，,；;和与及到至~—–\s-]+', target)
        numbers = {str(n) for n in question_numbers(target)} if numbered else set()
        if numbers and not set(re.findall(r'\d+', target)) <= numbers:
            numbers = set()  # reversed or unsupported range
        complete = False
        if task.get('checked_section') and numbers:
            from .checked_papers import material_items
            complete = material_items(question, task, numbers).keys() == numbers
        elif task.get('type') == '完形填空' and numbers:
            from .cloze_reference import reviewed_items
            complete = {str(n) for n in reviewed_items(question, task)} == numbers
            if not complete and semantic_print and len(pages) == 1:
                from .cloze_context import checked_items, printed_page
                photos = [p for p in catalog if p.get('image_number') in pages]
                sheet = printed_page(photos[0]) if len(photos) == 1 else None
                complete = bool(sheet and checked_items(sheet, numbers).keys() == numbers)
        elif task.get('type') == '阅读理解' and numbers and semantic_print:
            from .semantic_review import reading_transcript
            photos = [p for p in catalog if p.get('image_number') in pages]
            sheet = reading_transcript(photos, numbers) if len(photos) == len(pages) else None
            if sheet and not sheet.get('partial') and sheet.get('paragraphs'):
                rows = sheet['questions']
                complete = all(n in rows and rows[n].get('stem') and set(rows[n].get('options') or {}) == set('ABCD')
                               and all(rows[n]['options'].values()) for n in numbers)
                if complete:
                    lines = [*sheet['paragraphs'], *(s for n in numbers for s in (rows[n]['stem'], *rows[n]['options'].values()))]
                    complete = not any(re.search(r'…|\.\.\.|\[\?\]', line) for line in lines)
        elif task.get('type') == '七选五':
            items, reasons = prepare(question, dict(task), numbers)
            complete = bool(items and reasons.keys() == items.keys() and (
                numbers == reasons.keys() or (target in ('全部', '全篇', '整篇') and len(reasons) == 5)))
        elif task.get('type') == '语法填空' and numbers and len(pages) == 1:
            anchors = grammar_blank_evidence(catalog, [], pages, numbers, task.get('material', ''))
            complete = all(n in anchors and reviewed_explanation(n, anchors[n]) for n in numbers)
        (supported if complete else other).update(pages)
    return supported - other


def _whole_draft_pages(question, tasks):
    """Only complete, separately sourced essay drafts are redundant in a whole-batch print search."""
    plan = question.get('context_plan') or {}
    if not plan.get('writing_units') or plan.get('scope') not in ('all_batch', 'remaining_batch'):
        return set()
    drafts, needed = set(), set()
    for task in tasks:
        unit = task.get('unit') or {}
        if not task.get('images'):
            return set()  # An unscoped task can depend on any original.
        if not unit.get('prompt'):
            needed.update(task['images'])
            continue
        sources = [*unit['prompt'], *(unit.get('draft') or [])]
        if not all(isinstance(p, (list, tuple)) and len(p) == 2 and type(p[0]) is int for p in sources):
            return set()
        prompt = {n for n, _ in unit['prompt']}
        full = {n for n, region in unit.get('draft') or []
                if re.fullmatch(r'(?:正文)?整页(?:[（(]答题(?:区|框内)[）)])?', str(region))}
        # Reject mixed pages, including a photo used as the prompt for a different unit.
        needed.update(prompt | (set(task['images']) - full))
        drafts.update(full & set(task['images']))
    return drafts - needed


def _bank_covers_grammar_blank(question, tasks, page, bank):
    """An already matched original can supply this exact printed gap before a new erasure is purchased."""
    from .blank_evidence import grammar_blank_evidence, reference_blank
    if ((question.get('context_plan') or {}).get('scope') in ('all_batch', 'remaining_batch')
            or (question.get('reading') or {}).get('find_wrong') or any(not t.get('images') for t in tasks)):
        return False
    image = page.get('image_number')
    owners = [t for t in tasks if image in t['images']]
    if len(owners) != 1 or owners[0]['type'] != '语法填空' or owners[0]['images'] != [image]:
        return False
    task = owners[0]
    target = str(task.get('targets') or '').strip()
    if not re.fullmatch(r'[1-9]\d{0,2}', target):
        return False
    matched = {m['candidate_id'] for m in bank.get('matches') or []}
    passages = [c.get('passage') for c in bank.get('candidates') or [] if c.get('hint_id') in matched]
    if len(matched) != 1 or len(passages) != 1:
        return False
    anchor = grammar_blank_evidence([page], [], [image], [target], task.get('material') or '').get(target, {})
    return reference_blank(anchor, passages[0]) == 'same'


def enrich(question, settings, brain, picture_numbers=None, *, tasks=(), keyword_budget=None):
    if keyword_budget is None:
        keyword_budget = KeywordBudget()
    result = dict(status='DISABLED', note='未开启', images=[])
    if not settings.zyb_enabled:
        return question, result
    parts = question['parts']
    source = '本次题图'
    if not any(p['kind'] == 'image' for p in parts):
        for turn in reversed(question.get('history') or []):
            if any(p['kind'] == 'image' for p in turn.get('parts', [])):
                parts = turn['parts']
                source = '此前对话题图'
                break
    pictures = [p for p in parts if p['kind'] == 'image']
    if 'image_catalog' in question:
        pictures = [p for p in question['image_catalog']
                    if picture_numbers is None or p['image_number'] in picture_numbers]
        source = '图片目录'
    if not pictures:
        result.update(status='NO_IMAGE', note='没有题图，按学生文字继续')
        return question, result
    config = ZybConfig(enabled=True, allow_image_upload=True,
                       timeout_seconds=settings.zyb_timeout_seconds, max_images=1)
    cache = settings.data_dir / 'zyb-search'
    available = health()
    references, cleaned_images, answer_keys = [], [], []
    bank_mode = getattr(settings, 'paper_bank_mode', 'shadow')
    from .reading_match import reading_pages, verified_page_text
    joint_pages = reading_pages(tasks) if getattr(settings, 'print_reader', 'youdao') == 'joint' and settings.u2_enabled else set()
    reviewed_pages = (_reviewed_task_pages(question, tasks, semantic_print=getattr(settings, 'semantic_review_enabled', False))
                      if getattr(settings, 'print_reader', 'youdao') == 'joint' else set())
    draft_pages = _whole_draft_pages(question, tasks) if getattr(settings, 'print_reader', 'youdao') == 'joint' else set()
    keyword_enabled = getattr(settings, 'keyword_search_enabled', False)
    grades = {g['message_id']: g for g in (question.get('grading') or {}).get('images', [])
              if g.get('message_id') is not None} if joint_pages or keyword_enabled else {}

    def save_clean(number, raw, cleaned):
        fields = ('text', 'reader', 'processed_path', 'original_sha256', 'processed_sha256', 'print_preservation_verified')
        cleaned_images.append(dict(image=number, original_text=raw, **{k: cleaned[k] for k in fields if k in cleaned}))

    def use(record, number, observed, candidates, matches, keys, analyses, *, proof=None, anchor_text=None):
        """Keep the first confirmed references and extend their on-photo answer mappings."""
        from .align import align, blank_numbers
        from .vision import text_key
        for match in matches:
            candidate = next(c for c in candidates if c['hint_id'] == match['candidate_id'])
            identity = candidate.get('text_sha256') or sha256(candidate['text'].encode()).hexdigest()
            passage = candidate.get('passage') or candidate['text']
            aligned = align(candidate, observed)
            verified_photo = match.get('exact_photo') and candidate.get('bank_source') == 'verified_papers.json'
            raw_key = keys.get(match['candidate_id']) or ''
            positions = {}
            if raw_key:
                anchor_view = anchor_text or observed
                anchors = aligned['anchors'] if anchor_view == observed else align(candidate, anchor_view)['anchors']
                positions = _key_positions(raw_key, anchors, blank_numbers(candidate, anchor_view))
            supplemental = proof is not None
            heading = re.match(r'\s*(七选五|完形填空|阅读理解|语法填空)', candidate['text'])
            kind = candidate.get('verified_kind') or (heading[1] if heading else '')
            if not kind and any(set(q.get('options') or {}) == set('ABCDEFG') for q in candidate.get('questions') or []):
                kind = '七选五'
            scope = dict(paper_kind=kind, verified_title=candidate.get('verified_title') or '',
                         scope_passage=passage[:600])
            if supplemental:
                scope['supplemental'] = True
            if identity in on_page:
                previous = on_page[identity]
                if previous and positions:
                    # Only anchors belonging to this stored edition and answer can extend its key.
                    original, incoming = parse_key(previous['key']), parse_key(raw_key)
                    compatible = {k: v for k, v in positions.items() if k in original and answer_same(original[k], incoming[k])}
                    _merge_positions(previous, compatible, record, identity)
                if previous or not positions:
                    continue
            passage_key = text_key(passage)
            group = next((g for prior, g in passages.items() if _same_passage(passage_key, prior)), None)
            # Preserve the established choice of reference editions. Its short display extract is
            # independent from the complete articles used for local reads and mixed-page routing.
            head = text_key(scope['scope_passage'])
            known_head = any(_same_passage(head, prior) for prior in reference_heads)
            related = supplemental and known_head
            if related:
                if not positions:
                    if group is not None:
                        passages[passage_key] = group
                    continue
            else:
                reference = dict(source=source, image=number, candidate_id=match['candidate_id'], text=aligned['text'], mapping=aligned['note'],
                                 reason=match['reason'], reordered=aligned['reordered'])
                if supplemental and candidate.get('questions') and not verified_photo:
                    reference.update(text=printed_excerpt(candidate, proof),
                                     mapping='与这张学生卷逐段相符的印刷文字。省略处分段，题号、空号及选项以学生卷为准。',
                                     reordered=False)
                    if not reference['text'] and not positions:
                        continue
                if reference['text']:
                    references.append(reference)
                    scoped.append((reference, scope))
                    if verified_photo and match.get('verified_print') and (
                            reference['text'] == candidate['text'] or aligned.get('located') == len(candidate.get('questions') or [])):
                        full_print_refs.add(match['candidate_id'])
            if group is None:
                group = len(kinds)
            passages[passage_key] = group
            if not known_head:
                reference_heads.append(head)
            kinds.setdefault(group, set()).add(kind)
            scoped.append((match, scope))
            record.setdefault('alignment', []).append(aligned['note'])
            record['matches'].append(match)
            on_page[identity] = None
            if raw_key:
                item = dict(image=number, candidate_id=match['candidate_id'], key=raw_key, student_key={}, source_numbers={}, passage=passage[:600],
                            analysis=analyses.get(match['candidate_id'], ''))
                _merge_positions(item, positions, record, identity)
                match.update(answer_key=raw_key, student_key=item['student_key'])
                if supplemental and not verified_photo:
                    item['located_only'] = True
                scoped.append((item, scope))
                on_page[identity] = item
                answer_keys.append(item)
                if not supplemental or not record.get('answer_key'):
                    record['answer_key'] = raw_key

    def recover_clean_provider(record, number, cleaned, keys, analyses):
        candidates = record['candidates']
        matches, run = confirm(cleaned, candidates)
        record['longest_run'] = max(run, record.get('longest_run', 0))
        if matches:
            use(record, number, cleaned, candidates, matches, keys, analyses)
            record.update(status='MATCHED', matched_on='去手写后文字')
            if bank_mode != 'off':
                _remember(settings, record, candidates, matches, keys, analyses)

    # Process separately to preserve each original's image number and journal.
    for number, part in enumerate(pictures, 1):
        number = part.get('image_number', number)
        record = dict(image=number, source=source, status='NO_ORIGINAL', candidates=[], matches=[])
        def clean_page(path, *, cached_only=False):
            if number in draft_pages:
                record['whole_writing_draft'] = True
                return clean_print(path, settings, cached_only=True)
            bank_print = (not cached_only and bank and bank_mode in ('on', 'supplement') and not record.get('candidates')
                          and getattr(settings, 'print_reader', 'youdao') == 'joint'
                          and _bank_covers_grammar_blank(question, tasks, part, bank))
            if number in reviewed_pages or bank_print:
                # The answer builder loads the checked original for every requested item.
                # Still use a previously paid derivative, including its cached image-search results.
                cached = clean_print(path, settings, cached_only=True)
                if cached.get('status') != 'CLEANED':
                    record['reviewed_task_print'] = True
                return cached
            return clean_print(path, settings, cached_only=True) if cached_only else clean_print(path, settings)
        result['images'].append(record)
        path = Path(part['image_path']) if part.get('image_path') else None
        if not path or not path.is_file():
            continue
        raw = part.get('text') or ''
        bank, keys, analyses = None, {}, {}
        on_page, passages, reference_heads, scoped, kinds = {}, {}, [], [], {}
        full_print_refs = set()
        try:
            digest = sha256(path.read_bytes()).hexdigest()
            record['image_sha256'] = digest
            if bank_mode != 'off':
                bank = _bank(settings, raw, digest, record)
            # The journal identifies the actual uploaded bytes. A large original has a
            # different digest from its resized upload, including when the service is down.
            response = search_originals({'attachments': [{'path': str(path), 'sha256': digest}]},
                                        config=config, cache_directory=cache, cached_only=not available['ok'])
            if not available['ok'] and response.get('status') == 'UNAVAILABLE':
                detail = next(iter(response['images']), {})
                error = detail.get('error')
                record.update(status='UNAVAILABLE', error=available['message'] if error == 'ZYB_RESULT_NOT_CACHED'
                              else error or available['message'])
                continue
            record.update(status=response['status'], image_sha256=digest)
            if response.get('error'):
                record['error'] = response['error']
            if not response['images']:
                continue
            detail = response['images'][0]
            if detail.get('error'):
                record['error'] = detail['error']
            candidates = detail.get('question_candidates') or []
            record['candidates'] = candidates
            keys = dict(detail.get('answer_keys') or {})
            analyses = dict(detail.get('answer_analyses') or {})
            # Same original = a long verbatim stretch. Asking DeepSeek on top was paid
            # for 20 photos on 11-18/19 and confirmed none, so it is not asked any more.
            matches, record['longest_run'] = confirm(raw, candidates) if candidates else ([], 0)
            if available['ok'] and candidates and not matches and record['longest_run'] < 40 and not record.get('error'):
                # Nothing returned resembles the photo: usual for a page covered in handwriting,
                # but also what a degraded Zuoyebang returns. Ask whether search still works.
                # (A reported provider error is already handled as one; no candidates at all
                # is not this case.)
                check = search_check(settings, config)
                record['search_check'] = check
                if check['verdict'] == 'degraded':
                    # Degraded Zuoyebang flips between real results and noise within minutes
                    # (11-25 00:28-00:31: one photo came back as noise 3 times, then was found),
                    # so the next search may work. Flag this answer and go on as usual: the
                    # erased-print re-search below is that next search. A later search of this
                    # photo asks again instead of replaying this answer from the cache.
                    _forget_search(cache, (detail.get('uploaded_copy') or {}).get('sha256') or digest)
                    record['search_degraded'] = True
            if not candidates:
                continue
            can_supplement = ((bank_mode in ('on', 'supplement') and bank and bank['matches']) or
                              getattr(settings, 'print_reader', 'youdao') == 'assisted')
            if not matches and number in joint_pages:
                transcript = _joint_reading(path, settings, grades.get(part.get('id')), candidates, raw, record)
                if transcript:
                    matches, run = confirm(transcript, candidates)
                    if matches:
                        record.update(matched_on='U2 与本机核对原卷', reading_transcript=transcript,
                                      longest_run=max(record['longest_run'], run))
            if not matches and not (record.get('error') and can_supplement):
                # The photo's own OCR mixes in the student's handwriting. Erase it
                # now (the fallback below would anyway) and check the clean print.
                try:
                    cleaned = record.get('handwriting_erase') or clean_page(path)
                except Exception as error:
                    cleaned = dict(status='UNAVAILABLE', error=str(error) or type(error).__name__)
                record['handwriting_erase'] = cleaned
                if cleaned.get('status') == 'CLEANED' and cleaned.get('text'):
                    matches, longest = confirm(cleaned['text'], candidates)
                    record['longest_run'] = max(record['longest_run'], longest)
                    record['matched_on'] = '去手写后文字' if matches else ''
                    processed = Path(cleaned['processed_path']) if cleaned.get('processed_path') else None
                    if not matches and record['longest_run'] < 40 and processed and processed.is_file():
                        # Nothing returned resembles the photo (searching the photo with the
                        # student's handwriting on it brought back unrelated primary-school
                        # items). Search once more with the erased print: the point is to
                        # show DeepSeek what the original question looks like.
                        clean_digest = sha256(processed.read_bytes()).hexdigest()
                        again = search_originals({'attachments': [{'path': str(processed), 'sha256': clean_digest}]},
                                                 config=config, cache_directory=cache, cached_only=not available['ok'])
                        more = (again['images'][0].get('question_candidates') or []) if again.get('images') else []
                        record['erased_search'] = dict(status=again.get('status'), candidates=len(more))
                        if again.get('images'):
                            keys.update(again['images'][0].get('answer_keys') or {})
                            analyses.update(again['images'][0].get('answer_analyses') or {})
                        if more:
                            candidates = list({c['hint_id']: c for c in [*candidates, *more]}.values())
                            record['candidates'] = candidates
                            matches, longest = confirm(cleaned['text'], more)
                            record['longest_run'] = max(record['longest_run'], longest)
                            record['matched_on'] = '去手写后重搜' if matches else ''
                        if record.get('search_degraded') and not matches and again.get('images'):
                            # Searched while degraded and still nothing: do not replay this one either.
                            _forget_search(cache, (again['images'][0].get('uploaded_copy') or {}).get('sha256') or clean_digest)
            observed = record.get('reading_transcript') or (
                (record.get('handwriting_erase') or {}).get('text') if record.get('matched_on') in ERASED else raw) or raw
            use(record, number, observed, candidates, matches, keys, analyses)
            record['status'] = 'MATCHED' if matches else 'DEGRADED' if record.get('search_degraded') else 'UNCONFIRMED'
            if matches and not record.get('matched_on'):
                # Found on the photo's own OCR: the newest proof that search works, for search_check.
                found = next(c for c in candidates if c['hint_id'] == matches[0]['candidate_id'])
                try:
                    fresh = (detail.get('persistent_search') or {}).get('reused') is False
                    remember_known_good(settings, path, digest, found['text'], image=number,
                                        live_run=record['longest_run'] if fresh else None)
                except OSError:
                    pass
            if matches and bank_mode != 'off':
                _remember(settings, record, candidates, matches, keys, analyses)
        except Exception as error:
            record.update(status='UNAVAILABLE', error=str(error) or type(error).__name__)
        finally:
            # Every unsuccessful search (including early continues above) gets
            # the same fallback. Keep originals and derivatives distinguishable.
            linked = {m['candidate_id'] for m in bank['matches']} if bank and bank_mode in ('on', 'supplement') else set()
            bank_candidates = [c for c in bank['candidates'] if c['hint_id'] in linked] if linked else []
            bank_fallback = bool(bank_candidates and not record['matches'] and
                                 (record.get('error') or not record['candidates']))
            if bank_candidates:
                record['bank_candidates'] = bank_candidates
            cleaned = record.get('handwriting_erase')
            assisted = getattr(settings, 'print_reader', 'youdao') == 'assisted'
            recover_provider = cleaned is None and not record['matches'] and (bank_fallback or
                               bool(record.get('error') and assisted and record['candidates']))
            verified_full = {m['candidate_id'] for m in (bank or {}).get('matches', []) if m.get('verified_print')}
            deferred_clean = recover_provider and (not bank_fallback or bool(linked & verified_full))
            numbered_hints = re.search(r'\d{1,3}[\s_.]*(?:[(（])\s*[A-Za-z]{2,}', (cleaned or {}).get('text') or '')
            if record['status'] != 'MATCHED' or (assisted and numbered_hints):
                if cleaned is None:
                    try:
                        # The original-image search, including an erased-image retry when available,
                        # has already run. Here only a second text layer is needed.
                        printed_page = verified_page_text(part, tasks) if number in joint_pages else ''
                        if printed_page:
                            cleaned = dict(status='CLEANED', reader='verified_page', text=printed_page,
                                           original_sha256=record['image_sha256'], print_preservation_verified=True)
                        else:
                            cleaned = clean_page(path, cached_only=deferred_clean)
                    except Exception as error:
                        cleaned = dict(status='UNAVAILABLE', error=str(error) or type(error).__name__)
                    if not deferred_clean or cleaned.get('status') == 'CLEANED':
                        record['handwriting_erase'] = cleaned
                if cleaned.get('status') == 'CLEANED' and cleaned.get('text'):
                    save_clean(number, raw, cleaned)
                    if record['status'] == 'MATCHED':
                        cleaned_images[-1]['matched_blank_hints'] = True
            printed = (cleaned or {}).get('text') or raw
            proof = [raw, printed]
            has_clean = (cleaned or {}).get('status') == 'CLEANED' and bool(cleaned.get('text'))
            if recover_provider and has_clean and record['candidates']:
                recover_clean_provider(record, number, printed, keys, analyses)
            if assisted:
                matched_ids = {m['candidate_id'] for m in record['matches']}
                pending = [c for c in record['candidates'] if c['hint_id'] not in matched_ids]
                unseen_bank = [c for c in bank_candidates if c.get('questions') and c.get('text_sha256') not in on_page]
                if pending or unseen_bank:
                    # A cached transcript can still extend an excerpt on a known page.
                    # Reserve a fresh model read for an unresolved search or evidence of another article.
                    need_read = _needs_local(pending, unseen_bank if passages else bank_candidates,
                                             bank['matches'] if bank_candidates else [], passages, proof)
                    try:
                        local = read_print(path, settings) if need_read else read_print(path, settings, cached_only=True)
                        transcript = local.get('text') or ''
                        proof.append(transcript)
                        extra, run = confirm(transcript, pending)
                        record['print_match'] = dict(status=local['status'], cache_only=not need_read, longest=run,
                                                     matched=[m['candidate_id'] for m in extra])
                        use(record, number, printed, pending, extra, keys, analyses, proof=proof)
                        if extra and printed != raw:
                            use(record, number, raw, pending, extra, keys, analyses, proof=proof)
                        if record['matches'] and record['status'] != 'MATCHED':
                            record.update(status='MATCHED', matched_on='本机文字补查')
                        if extra and bank_mode != 'off':
                            _remember(settings, record, pending, [m for m in extra if m in record['matches']], keys, analyses,
                                      how='本机文字补查')
                    except Exception as error:
                        record['print_match'] = dict(status='UNAVAILABLE', error=str(error) or type(error).__name__)
            if bank_candidates:
                try:
                    use(record, number, raw, bank_candidates, bank['matches'], bank['keys'], bank['analyses'],
                        proof=proof, anchor_text=printed)
                    if printed != raw:
                        use(record, number, raw, bank_candidates, bank['matches'], bank['keys'], bank['analyses'], proof=proof)
                    if record['matches'] and record['status'] != 'MATCHED':
                        record.update(status='MATCHED', matched_on='本地原卷库')
                    from .paper_bank import link_photo
                    for match in bank['matches']:
                        if not match.get('exact_photo') and match in record['matches']:
                            link_photo(settings, digest, int(match['candidate_id'].split(':')[1]), '原卷库逐字确认')
                except Exception as error:
                    record['bank']['error'] = str(error) or type(error).__name__
            recovered = bool(full_print_refs) if bank_fallback else bool(record['matches'])
            if deferred_clean and not recovered and not has_clean:
                # The expected full print did not reach the request, or the local reader could not recover the page.
                try:
                    cleaned = clean_page(path)
                    record['handwriting_erase'] = cleaned
                    if cleaned.get('status') == 'CLEANED' and cleaned.get('text'):
                        save_clean(number, raw, cleaned)
                        recover_clean_provider(record, number, cleaned['text'], keys, analyses)
                        if bank_candidates:
                            use(record, number, cleaned['text'], bank_candidates, bank['matches'], bank['keys'], bank['analyses'],
                                proof=[*proof, cleaned['text']])
                            if record['matches'] and record['status'] != 'MATCHED':
                                record.update(status='MATCHED', matched_on='本地原卷库')
                except Exception as error:
                    record['handwriting_erase'] = dict(status='UNAVAILABLE', error=str(error) or type(error).__name__)
            if getattr(settings, 'print_reader', 'youdao') == 'joint' and any(on_page.values()):
                from .align import corroborated_choices
                by_id = {c['hint_id']: c for c in [*record['candidates'], *bank_candidates]}
                try:
                    local = read_print(path, settings, cached_only=True)
                except (OSError, ValueError) as error:
                    local = {}
                    record['local_alignment_error'] = type(error).__name__
                if local.get('status') == 'CLEANED':
                    for identity, item in on_page.items():
                        if not item or item['candidate_id'] not in by_id:
                            continue
                        candidate = by_id[item['candidate_id']]
                        anchors = corroborated_choices(candidate, local.get('text'), (raw, printed))
                        positions = _key_positions(item['key'], anchors, ())
                        _merge_positions(item, positions, record, identity)
            mixed = len(kinds) > 1
            for item, scope in scoped:
                if mixed or scope.get('supplemental'):
                    kind = scope['paper_kind']
                    unique = bool(kind and all('' not in group for group in kinds.values())
                                  and sum(kind in group for group in kinds.values()) == 1)
                    item.update(scope, mixed_page=mixed, unique_kind=unique)
            if record['status'] == 'MATCHED' and record.get('error'):
                record['provider_error'] = record.pop('error')
    # Collect all provider/bank-confirmed sources before supplementing any photo:
    # the student can submit pages in reverse order. No answer keys or analyses
    # are transferred through this route.
    if keyword_enabled:
        sources = []
        pending = []
        for part, record in zip(pictures, result['images']):
            matched = {m['candidate_id'] for m in record['matches']}
            for candidate in [*record.get('candidates', []), *record.get('bank_candidates', [])]:
                if candidate.get('hint_id') in matched and candidate.get('passage'):
                    sources.append(dict(passage=candidate['passage'], paper=candidate['hint_id']))
            if not record['matches'] and record.get('image_sha256') and part.get('text'):
                pending.append((part, record))
        # lookup already tries local evidence first. A solitary photo needs one pass.
        unresolved = pending if len(pending) == 1 else []
        for part, record in (pending if len(pending) > 1 else ()):
            number = record['image']
            with keyword_budget.image(number) as deadline:
                extra = _keyword_reference(settings, tasks, Path(part['image_path']), part['text'], number, record,
                                           grades.get(part.get('id')) or {}, question['parts'],
                                           deadline=deadline, sources=sources, local_only=True)
            hit = record.get('keyword_search') or {}
            if hit.get('status') == 'MATCHED':
                sources.append(hit)
            if extra:
                references.append(extra)
            else:
                unresolved.append((part, record))
        # A public source discovered for one photo may cover later photos. Try
        # those local sources first inside lookup, then the authorized existing
        # search path only if they do not identify the exercise.
        misses = []
        for part, record in unresolved:
            number = record['image']
            with keyword_budget.image(number) as deadline:
                extra = _keyword_reference(settings, tasks, Path(part['image_path']), part['text'], number, record,
                                           grades.get(part.get('id')) or {}, question['parts'],
                                           deadline=deadline, sources=sources)
            hit = record.get('keyword_search') or {}
            if hit.get('status') == 'MATCHED':
                sources.append(hit)
            if extra:
                references.append(extra)
            else:
                misses.append((part, record, len(sources)))
        # Only a source discovered after this attempt could change its result.
        for part, record, seen in misses:
            if seen == len(sources):
                continue
            number = record['image']
            previous = record.get('keyword_search')
            with keyword_budget.image(number) as deadline:
                extra = _keyword_reference(settings, tasks, Path(part['image_path']), part['text'], number, record,
                                           grades.get(part.get('id')) or {}, question['parts'],
                                           deadline=deadline, sources=sources[seen:], local_only=True)
            if extra:
                references.append(extra)
            elif previous and (record.get('keyword_search') or {}).get('status') != 'MATCHED':
                record['keyword_search'] = previous
    searched = [r for r in result['images'] if r.get('candidates') is not None and r['status'] != 'NO_ORIGINAL']
    found = sum(len(r.get('candidates') or []) for r in result['images'])
    confirmed = sum(1 for r in result['images'] if r['status'] == 'MATCHED')
    longest = max((r.get('longest_run') or 0 for r in result['images']), default=0)
    bank_hits = sum(len(r.get('bank_candidates') or []) for r in result['images'])
    unavailable = sum(1 for r in result['images'] if r['status'] == 'UNAVAILABLE')
    degraded = sum(1 for r in result['images'] if r['status'] == 'DEGRADED')
    summary = (f'{len(searched)} 张图搜到 {found} 个候选' + (f'，原卷库另有 {bank_hits} 个候选' if bank_hits else '')
               + f'，确认原题 {confirmed} 张（最长连续重合 {longest} 字）'
               + (f'，{unavailable} 张搜题服务不可用' if unavailable else '')
               + (f'，{degraded} 张搜题结果不可信（之前搜到过的原题复查也搜不到；已照常去手写重搜，仍没确认原题）' if degraded else ''))
    result.update(status='MATCHED' if confirmed else 'STUDENT_ONLY',
                  note=summary + ('；已用原题补充题面' if references else '；已确认原题，按学生原图作答' if confirmed else '；没有可确认的原题，按学生原图继续'))
    if cleaned_images:
        verified = sum(c.get('reader') == 'verified_page' for c in cleaned_images)
        if len(cleaned_images) > verified:
            result['note'] += f'；另有 {len(cleaned_images)-verified} 张图片已去手写并重新识别，原图保留'
        if verified:
            result['note'] += f'；{verified} 张原图已按照片指纹复用完整核对稿'
        if not confirmed:
            result['status'] = 'CLEANED'
    if answer_keys:
        result['note'] += f'；{len({k["image"] for k in answer_keys})} 张图带标准答案，作答后用来核对'
    keyword_hits = [r['keyword_search'] for r in result['images'] if (r.get('keyword_search') or {}).get('status') == 'MATCHED']
    if keyword_budget.deadline is not None:
        expired = sum(bool(r.get('keyword_budget_expired')) for r in result['images'])
        result['keyword_budget'] = dict(limit_seconds=60, image_limit_seconds=22,
                                        image_seconds={k: round(v['spent'], 3) for k, v in keyword_budget.images.items()},
                                        expired_images=expired)
        if expired:
            result['note'] += f'；{expired} 张图补搜时间预算已用完，按已取得的题面继续'
    if keyword_hits:
        used = sum(not hit.get('source_only') for hit in keyword_hits)
        result['note'] += f'；关键词补查确认 {len(keyword_hits)} 张图的来源，其中 {used} 张的原文用于本次答疑'
        if used:
            result['status'] = 'MATCHED'
    return dict(question, references=references, cleaned_images=cleaned_images, answer_keys=answer_keys), result
