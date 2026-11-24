"""Optional original-question search; candidate text is checked before teaching."""
from hashlib import sha256
import json
from pathlib import Path
import re
import urllib.request

from .zyb_search import ZybConfig, search_originals
from .print_text import clean_print, read_print
from .cloze_reference import verified_cloze_notes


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
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return '\n[…]\n'.join(original[positions[a].start():positions[b - 1].end()] for a, b in merged)


def for_task(evidence, task, *, multipart=False):
    """On a mixed page, teach a supplementary passage only to the task that names it."""
    if not evidence.get('supplemental') or not task:
        return True
    from .paper_context import _reading_material_words
    from .semantic_review import review_kind
    material = task.get('material') or ''
    kind = evidence.get('paper_kind')
    if kind and kind != review_kind(task):
        return False
    if evidence.get('verified_title') and material:
        return evidence['verified_title'].casefold() in material.casefold()
    if kind and len(task.get('images') or []) == 1 and '全部可见' in str(task.get('targets') or ''):
        return True
    heading = _reading_material_words(re.split(r'[（(]', material, maxsplit=1)[0])
    named = heading if len(heading) >= 2 else _reading_material_words(material)
    if not (multipart or evidence.get('mixed_page') or len(named) >= 3):
        return True
    printed = _reading_material_words(evidence.get('text') or evidence.get('passage') or '')
    return bool(named) and len(named & printed) >= min(2, len(named))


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


def student_key(raw, anchors, blank_numbers=()):
    """Translate a source option through the question and option labels read from the paper."""
    result = {}
    original_key = parse_key(raw)
    numbers = sorted(original_key)
    if (numbers and len(numbers) == len(blank_numbers) and numbers[-1] - numbers[0] + 1 == len(numbers)
            and any(not _letter(v) for v in original_key.values())):
        return {n: _key_value(original_key[k]) for k, n in zip(numbers, blank_numbers) if n is not None}
    for original, answer in original_key.items():
        anchor = anchors.get(str(original)) or {}
        label = _letter(answer)
        if label and label in (anchor.get('labels') or {}):
            result[int(anchor['number'])] = anchor['labels'][label]
    return result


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
    """Only compare answers at independently located question/option positions.

    Older records contain just the original key. A letter missing from that
    version can still prompt a review, but agreement cannot establish alignment.
    """
    agent = summary_answers(summary)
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
    wrong = [(n, a, k) for n, a, k in pairs if not answer_same(a, k)]
    unverified = sorted(agent.keys() - paper.keys())
    letters = {_letter(v) for v in original.values()} - {''}
    absent = [(n, agent[n]) for n in unverified if _letter(agent[n]) and _letter(agent[n]) not in letters
              ] if not key.get('located_only') and len(letters) >= 2 and all(_letter(v) for v in original.values()) else []
    return dict(aligned=bool(pairs), agree=len(pairs) - len(wrong), pairs=pairs,
                wrong=wrong, absent=absent, unverified=unverified)


def key_check(summary, key):
    """Report the verified portion and explicitly identify questions without an anchor."""
    found = key_conflicts(summary, key)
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
    bank_mode = getattr(settings, 'paper_bank_mode', 'shadow')

    def use(record, number, observed, candidates, matches, keys, analyses, *, proof=None):
        """Keep the first confirmed references and extend their on-photo answer mappings."""
        from .align import align, blank_numbers
        from .vision import shared_run, text_key
        for match in matches:
            candidate = next(c for c in candidates if c['hint_id'] == match['candidate_id'])
            identity = candidate.get('text_sha256') or sha256(candidate['text'].encode()).hexdigest()
            passage = (candidate.get('passage') or candidate['text'])[:600]
            aligned = align(candidate, observed)
            verified_photo = match.get('exact_photo') and candidate.get('bank_source') == 'verified_papers.json'
            raw_key = keys.get(match['candidate_id']) or ''
            mapped = student_key(raw_key, aligned['anchors'], blank_numbers(candidate, observed)) if raw_key else {}
            supplemental = proof is not None
            scope = {}
            if supplemental:
                heading = re.match(r'\s*(七选五|完形填空|阅读理解|语法填空)', candidate['text'])
                kind = candidate.get('verified_kind') or (heading[1] if heading else '')
                if not kind and any(set(q.get('options') or {}) == set('ABCDEFG') for q in candidate.get('questions') or []):
                    kind = '七选五'
                scope = dict(supplemental=True, mixed_page=bool(passages), paper_kind=kind,
                             verified_title=candidate.get('verified_title') or '')
            if supplemental and identity in on_page:
                previous = on_page[identity]
                if previous:
                    for n, value in mapped.items():
                        previous['student_key'].setdefault(n, value)
                if previous or not mapped:
                    continue
            related = supplemental and any(shared_run(text_key(passage), text_key(p)) >= 100 for p in passages)
            if related:
                if not mapped:
                    continue
            else:
                reference = dict(source=source, image=number, text=aligned['text'], mapping=aligned['note'],
                                 reason=match['reason'], reordered=aligned['reordered'])
                if supplemental:
                    reference.update(scope)
                if supplemental and candidate.get('questions') and not verified_photo:
                    reference.update(text=printed_excerpt(candidate, proof),
                                     mapping='与这张学生卷逐段相符的印刷文字。省略处分段，题号、空号及选项以学生卷为准。',
                                     reordered=False)
                    if not reference['text'] and not mapped:
                        continue
                if reference['text']:
                    references.append(reference)
                passages.append(passage)
            record.setdefault('alignment', []).append(aligned['note'])
            record['matches'].append(match)
            on_page[identity] = None
            if raw_key:
                match.update(answer_key=raw_key, student_key=mapped)
                item = dict(image=number, key=raw_key, student_key=mapped, passage=passage,
                            analysis=analyses.get(match['candidate_id'], ''))
                if supplemental and not verified_photo:
                    item['located_only'] = True
                    if not related:
                        item.update(scope)
                on_page[identity] = item
                answer_keys.append(item)
                if not supplemental or not record.get('answer_key'):
                    record['answer_key'] = raw_key

    # Process separately to preserve each original's image number and journal.
    for number, part in enumerate(pictures, 1):
        number = part.get('image_number', number)
        record = dict(image=number, source=source, status='NO_ORIGINAL', candidates=[], matches=[])
        result['images'].append(record)
        path = Path(part['image_path']) if part.get('image_path') else None
        if not path or not path.is_file():
            continue
        raw = part.get('text') or ''
        bank, keys, analyses = None, {}, {}
        on_page, passages = {}, []
        try:
            digest = sha256(path.read_bytes()).hexdigest()
            record['image_sha256'] = digest
            if bank_mode != 'off':
                bank = _bank(settings, raw, digest, record)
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
            # Same original = a long verbatim stretch. Asking DeepSeek on top was paid
            # for 20 photos on 11-18/19 and confirmed none, so it is not asked any more.
            matches, record['longest_run'] = confirm(raw, candidates)
            if not matches:
                # The photo's own OCR mixes in the student's handwriting. Erase it
                # now (the fallback below would anyway) and check the clean print.
                try:
                    cleaned = clean_print(path, settings)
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
            observed = ((record.get('handwriting_erase') or {}).get('text') if record.get('matched_on') in ERASED else raw) or raw
            use(record, number, observed, candidates, matches, keys, analyses)
            record['status'] = 'MATCHED' if matches else 'UNCONFIRMED'
            if matches and bank_mode != 'off':
                _remember(settings, record, candidates, matches, keys, analyses)
        except Exception as error:
            record.update(status='UNAVAILABLE', error=str(error) or type(error).__name__)
        finally:
            # Every unsuccessful search (including early continues above) gets
            # the same fallback. Keep originals and derivatives distinguishable.
            cleaned = record.get('handwriting_erase')
            assisted = getattr(settings, 'print_reader', 'youdao') == 'assisted'
            numbered_hints = re.search(r'\d{1,3}[\s_.]*(?:[(（])\s*[A-Za-z]{2,}', (cleaned or {}).get('text') or '')
            if record['status'] != 'MATCHED' or (assisted and numbered_hints):
                if cleaned is None:
                    try:
                        cleaned = clean_print(path, settings)
                    except Exception as error:
                        cleaned = dict(status='UNAVAILABLE', error=str(error) or type(error).__name__)
                    record['handwriting_erase'] = cleaned
                if cleaned.get('status') == 'CLEANED' and cleaned.get('text'):
                    cleaned_images.append(dict(image=number, original_text=part.get('text') or '',
                                               **{key: cleaned[key] for key in (
                                                   'text', 'processed_path', 'original_sha256',
                                                   'processed_sha256', 'print_preservation_verified') if key in cleaned}))
                    if record['status'] == 'MATCHED':
                        cleaned_images[-1]['matched_blank_hints'] = True
            # A warm bank and a first encounter must use the same page evidence.
            linked = {m['candidate_id'] for m in bank['matches']} if bank and bank_mode in ('on', 'supplement') else set()
            bank_candidates = [c for c in bank['candidates'] if c['hint_id'] in linked] if linked else []
            printed = (cleaned or {}).get('text') or raw
            proof = [raw, printed]
            if assisted:
                matched_ids = {m['candidate_id'] for m in record['matches']}
                pending = [c for c in record['candidates'] if c['hint_id'] not in matched_ids]
                if pending or any(c.get('questions') and c.get('text_sha256') not in on_page for c in bank_candidates):
                    try:
                        local = read_print(path, settings)
                        transcript = local.get('text') or ''
                        proof.append(transcript)
                        extra, run = confirm(transcript, pending)
                        record['print_match'] = dict(status=local['status'], longest=run,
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
                    record['candidates'].extend(bank_candidates)
                    use(record, number, raw, bank_candidates, bank['matches'], bank['keys'], bank['analyses'], proof=proof)
                    if record['matches'] and record['status'] != 'MATCHED':
                        record.update(status='MATCHED', matched_on='本地原卷库')
                    from .paper_bank import link_photo
                    for match in bank['matches']:
                        if not match.get('exact_photo') and match in record['matches']:
                            link_photo(settings, digest, int(match['candidate_id'].split(':')[1]), '原卷库逐字确认')
                except Exception as error:
                    record['bank']['error'] = str(error) or type(error).__name__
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
