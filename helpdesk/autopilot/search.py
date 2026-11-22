"""Optional original-question search; candidate text is checked before teaching."""
from hashlib import sha256
import json
from pathlib import Path
import urllib.request

from .zyb_search import ZybConfig, search_originals
from .youdao import erase


def health():
    try:
        with urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3) as response:
            value = json.load(response)
        ok = value == {'status': 'ok', 'protocolVersion': '14.53.0'}
        return dict(ok=ok, message='搜题服务连接正常' if ok else '8080 端口的服务版本不匹配')
    except (OSError, ValueError) as error:
        return dict(ok=False, message='搜题服务未连接，请启动本机作业帮搜题服务', error=type(error).__name__)


def verbatim_matches(text, candidates, *, run=150, short_run=100, coverage=0.5):
    """Candidates whose original shares a long verbatim stretch with this photo's text.

    Printed passage text that agrees letter for letter over 150 characters (or
    100 and half the photo's text) is the same original; asking a model to
    confirm it again rejected every real match so far (the photo's OCR mixes in
    the student's handwriting, the model then judged it unconfirmable).
    Returns (matches, longest run seen) — matches in match_original's shape.
    """
    from difflib import SequenceMatcher
    from .vision import text_key
    key = text_key(text or '')
    best, out = 0, []
    if len(key) < 40:
        return out, best
    for c in candidates:
        other = text_key(c.get('text') or '')
        if not other:
            continue
        m = SequenceMatcher(None, key, other, autojunk=False)
        longest = m.find_longest_match(0, len(key), 0, len(other)).size
        covered = sum(b.size for b in m.get_matching_blocks() if b.size >= 8) / len(key)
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
    from .vision import text_key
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
            out.append(dict(candidate_id=c['hint_id'],
                            mapping=f'题干和选项逐字一致：{len(found)} 道题；原文连续 {longest} 字一致',
                            reason=f'照片上有候选原题的 {len(found)} 道题（题干和选项），原文也有连续 {longest} 字相同'))
    return out


def confirm(text, candidates):
    """(matches, longest run): the passage letter for letter, or else its questions (question_matches)."""
    matches, longest = verbatim_matches(text, candidates)
    if not matches:
        matches = question_matches(text, candidates, longest)
    return matches, longest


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


def answer_same(ours, theirs):
    """One summarised answer equals one key answer (a letter, or the same letters of a word)."""
    import re
    a, k = (re.sub(r'[^a-z]', '', (v or '').lower()) for v in (ours, theirs))
    return bool(a) and (a == k or (len(k) == 1 and a[:1] == k))


def summary_answers(summary):
    """{number: answer} of a closing summary; 待定 left out."""
    import re
    from .segments import summary_items
    agent = {}
    for number, letter, words in summary_items(summary or ''):
        digits = re.sub(r'\D', '', str(number))
        if digits and words != '待定' and (letter or words):
            agent[int(digits)] = (letter or words).strip()
    return agent


def key_conflicts(summary, key):
    """How the summarised answers stand against an answer key; None when there is nothing to compare.

    dict(aligned, agree, pairs=[(number, ours, theirs)], wrong=[...], absent=[(number, ours)]).
    The original's numbering often differs from the student's paper (#39: the
    key's 1 is the student's 36), so the numbering shift that agrees best is
    used, and trusted only when at least half the compared answers then agree.
    Choosing the shift by agreement cannot line up a key our answers do not
    agree with, so then `absent` lists the option letters that are no answer
    of the key at all (#95: a 4-blank version keyed F、E、B、D, ours C、G).
    """
    import re
    agent = summary_answers(summary)
    if not agent or not key:
        return None
    best = None
    for shift in {n - m for n in agent for m in key}:
        pairs = [(n, agent[n], key[n - shift]) for n in sorted(agent) if n - shift in key]
        agree = sum(answer_same(a, k) for _, a, k in pairs)
        if best is None or (agree, len(pairs)) > (best[0], len(best[1])):
            best = (agree, pairs)
    agree, pairs = best
    aligned = bool(pairs) and agree * 2 >= len(pairs) and not (len(pairs) > 1 and agree < 2)
    letters = {v.strip().upper() for v in key.values() if re.fullmatch(r'\s*[A-Ga-g]\s*', v or '')}
    absent = [] if aligned or len(letters) < max(2, len(key) // 2) else [
        (n, a) for n, a in sorted(agent.items()) if re.fullmatch(r'[A-G]', a[:1]) and a[:1] not in letters]
    wrong = [(n, a, k) for n, a, k in pairs if not answer_same(a, k)] if aligned else []
    return dict(aligned=aligned, agree=agree, pairs=pairs, wrong=wrong, absent=absent)


def key_check(summary, key):
    """Compare the summarised answers with an answer key: a note, or None when there is nothing to compare."""
    found = key_conflicts(summary, key)
    if found is None:
        return None
    if not found['aligned']:
        if found['absent']:
            return ('作业帮答案核对：题号对不上；' + '、'.join(f'第{n}题 {a}' for n, a in found['absent'])
                    + ' 不在原题答案里')
        return '作业帮答案核对：题号对不上，未核对'
    wrong = [f'第{n}题 讲解 {a}，作业帮 {k}' for n, a, k in found['wrong']]
    return f'作业帮答案核对：一致 {found["agree"]}/{len(found["pairs"])}' + ('；不一致：' + '；'.join(wrong) if wrong else '')


def enrich(question, settings, brain, picture_numbers=None):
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
    # Process separately to preserve each original's image number and journal.
    for number, part in enumerate(pictures, 1):
        number = part.get('image_number', number)
        record = dict(image=number, source=source, status='NO_ORIGINAL', candidates=[], matches=[])
        result['images'].append(record)
        path = Path(part['image_path']) if part.get('image_path') else None
        if not path or not path.is_file():
            continue
        try:
            digest = sha256(path.read_bytes()).hexdigest()
            record['image_sha256'] = digest
            cache_key = sha256(('zyb:14.53.0:' + digest).encode()).hexdigest()
            if not available['ok'] and not (cache / (cache_key + '.response.json')).is_file():
                record.update(status='UNAVAILABLE', error=available['message'])
                continue
            response = search_originals({'attachments': [{'path': str(path), 'sha256': digest}]},
                                        config=config, cache_directory=cache)
            if response.get('status') == 'UNAVAILABLE':
                # The service sometimes returns nothing for one call (seen on essay
                # prompt photos 520/542 on 11-19); the next call usually works.
                import time
                time.sleep(2)
                response = search_originals({'attachments': [{'path': str(path), 'sha256': digest}]},
                                            config=config, cache_directory=cache)
            record.update(status=response['status'], image_sha256=digest)
            if not response['images']:
                continue
            detail = response['images'][0]
            record['error'] = detail.get('error', '')
            candidates = detail.get('question_candidates') or []
            record['candidates'] = candidates
            keys = dict(detail.get('answer_keys') or {})
            analyses = dict(detail.get('answer_analyses') or {})
            if not candidates:
                continue
            raw = part.get('text') or ''
            # Same original = a long verbatim stretch. Asking DeepSeek on top was paid
            # for 20 photos on 11-18/19 and confirmed none, so it is not asked any more.
            matches, record['longest_run'] = confirm(raw, candidates)
            if not matches:
                # The photo's own OCR mixes in the student's handwriting. Erase it
                # now (the fallback below would anyway) and check the clean print.
                try:
                    cleaned = erase(path, settings)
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
                                                 config=config, cache_directory=cache)
                        more = (again['images'][0].get('question_candidates') or []) if again.get('images') else []
                        record['erased_search'] = dict(status=again.get('status'), candidates=len(more))
                        if again.get('images'):
                            keys.update(again['images'][0].get('answer_keys') or {})
                            analyses.update(again['images'][0].get('answer_analyses') or {})
                        if more:
                            candidates = candidates + more
                            record['candidates'] = candidates
                            matches, longest = confirm(cleaned['text'], more)
                            record['longest_run'] = max(record['longest_run'], longest)
                            record['matched_on'] = '去手写后重搜' if matches else ''
            record['matches'] = matches
            from .align import align
            for match in matches:
                candidate = next(c for c in candidates if c['hint_id'] == match['candidate_id'])
                # The original is the clean text; the student's paper (local OCR)
                # decides numbers and the order of questions and options.
                aligned = align(candidate, part.get('text') or '')
                record.setdefault('alignment', []).append(aligned['note'])
                references.append(dict(source=source, image=number, text=aligned['text'], mapping=aligned['note'],
                                       reason=match['reason'], reordered=aligned['reordered']))
                if keys.get(match['candidate_id']):
                    # Kept apart from `references` (which the answering model reads):
                    # only used to check the answers afterwards (key_check).
                    answer_keys.append(dict(image=number, key=keys[match['candidate_id']],
                                            passage=(candidate.get('passage') or candidate.get('text') or '')[:600],
                                            analysis=analyses.get(match['candidate_id'], '')))
                    record['answer_key'] = keys[match['candidate_id']]
            record['status'] = 'MATCHED' if matches else 'UNCONFIRMED'
        except Exception as error:
            record.update(status='UNAVAILABLE', error=str(error) or type(error).__name__)
        finally:
            # Every unsuccessful search (including early continues above) gets
            # the same fallback. Keep originals and derivatives distinguishable.
            if record['status'] != 'MATCHED':
                cleaned = record.get('handwriting_erase')
                if cleaned is None:
                    try:
                        cleaned = erase(path, settings)
                    except Exception as error:
                        cleaned = dict(status='UNAVAILABLE', error=str(error) or type(error).__name__)
                    record['handwriting_erase'] = cleaned
                if cleaned.get('status') == 'CLEANED' and cleaned.get('text'):
                    cleaned_images.append(dict(image=number, original_text=part.get('text') or '',
                                               **{key: cleaned[key] for key in (
                                                   'text', 'processed_path', 'original_sha256',
                                                   'processed_sha256', 'print_preservation_verified')}))
    searched = [r for r in result['images'] if r.get('candidates') is not None and r['status'] != 'NO_ORIGINAL']
    found = sum(len(r.get('candidates') or []) for r in result['images'])
    confirmed = sum(1 for r in result['images'] if r['status'] == 'MATCHED')
    longest = max((r.get('longest_run') or 0 for r in result['images']), default=0)
    unavailable = sum(1 for r in result['images'] if r['status'] == 'UNAVAILABLE')
    summary = (f'{len(searched)} 张图搜到 {found} 个候选，确认原题 {confirmed} 张（最长连续重合 {longest} 字）'
               + (f'，{unavailable} 张搜题服务不可用' if unavailable else ''))
    result.update(status='MATCHED' if references else 'STUDENT_ONLY',
                  note=(f'{summary}；已用原题补充题面' if references else f'{summary}；没有可确认的原题，按学生原图继续'))
    if cleaned_images:
        result['note'] += f'；另有 {len(cleaned_images)} 张图片已去手写并重新识别，原图保留'
        if not references:
            result['status'] = 'CLEANED'
    if answer_keys:
        result['note'] += f'；{len(answer_keys)} 张图带标准答案，作答后用来核对'
    return dict(question, references=references, cleaned_images=cleaned_images, answer_keys=answer_keys), result
