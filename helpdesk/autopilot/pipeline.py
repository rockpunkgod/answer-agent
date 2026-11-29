"""Model pipeline: intent -> type and plan -> search / handwriting -> answer by task -> summary check."""
import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta

from . import writing_units as essays
from . import usage
from .brain import OBJECTIVE, WRITING, ModelError
from .common import OPEN, NavigationError, _plain, _row, bare_ack, in_duty, question_numbers, quoted_text
from .images import read_picture
from .quote_context import resolve_quotes
from .segments import (ESSAY_END, ESSAY_START, check_summary, freeze_messages, missing_targets,
                       segments, split_summary, split_unclear, unclear_request, writing_blocks)
from .store import event_timestamp, now_iso
from .wecom import WeComUnavailable

log = logging.getLogger('autopilot')

# Verdicts asked when an answer conflicts with a key (_check_key). One
# deepseek-v4-pro verdict was right 85 % / 50 % / 95 % on the three #95 trial items;
# a majority of three lifts the items a single vote mostly gets right.
VERDICT_VOTES = 3


def settled_by_two(first, second, ours, same):
    """Two votes that agree on every item already form the majority of three."""
    if not (isinstance(first, dict) and first and isinstance(second, dict) and second):
        return False
    return all(n in first and n in second and same(first[n][0], second[n][0]) for n in ours)


class PipelineMixin:
    def _resolve_quotes(self, row, parts):
        return resolve_quotes(self.store, self.settings, row, parts)

    def question_payload(self, row):
        parts = self.store.all("SELECT id, question_id, kind, text, role, image_path, quote, seen_at FROM messages WHERE question_id=? "
                               "ORDER BY (role='context') DESC, id", (row['id'],))
        makeup = self.store.get(f'photo_sources:{row["id"]}')
        new_input = bool(parts)
        if makeup:
            from .photo_makeup import source_parts
            parts = source_parts(self.store, makeup['source'], set(makeup['images'] + makeup['words'])) + parts
        quoted_ids = self._resolve_quotes(row, parts)
        # The student's last exchanges in this group, in full: a follow-up such
        # as "那41题呢" only makes sense with the earlier photos and answer.
        stamp = event_timestamp(row.get('created_at'))
        asked_at = datetime.fromtimestamp(stamp).astimezone() if stamp is not None else datetime.now().astimezone()
        since = (asked_at - timedelta(hours=24)).isoformat(timespec='seconds')
        history = self.store.all("SELECT id, answer, summary, kind, targets, plan, context_plan, status, created_at, sent_at FROM questions WHERE group_name=? "
                                 "AND student=? AND id<? "
                                 "AND created_at>=? ORDER BY id DESC LIMIT 50",
                                 (row['group_name'], row['student'], row['id'], since))
        # A quoted exchange joins the conversation even if it is older than 24 h
        # or was another student's question.
        have = {item['id'] for item in history}
        own_ids = have | {row['id']}
        for qid in quoted_ids:
            if qid not in have and qid != row['id']:
                extra = self.store.one("SELECT id, answer, summary, kind, targets, plan, context_plan, status, created_at, sent_at "
                                       "FROM questions WHERE id=?", (qid,))
                if extra:
                    history.append(extra)
                    have.add(qid)
        history.sort(key=lambda item: item['id'], reverse=True)
        if makeup and not new_input:
            history = []   # Each missing paper has its own question; earlier answers used other papers.
        items = []
        from .cursor import SendLedger
        ledger = SendLedger(self.store)
        confirmed = {}
        cutoff = next((p['seen_at'] for p in parts if p.get('role') != 'context' and p.get('seen_at')), None)
        for entry in ledger.answers_before(row['group_name'], cutoff, question_ids={item['id'] for item in history}):
            confirmed.setdefault(entry['question_id'], []).append(entry['text'])
        cutoff_stamp = event_timestamp(cutoff)
        for item in reversed(history):
            asked = self.store.all('SELECT id, question_id, kind, text, image_path FROM messages WHERE question_id=? ORDER BY id', (item['id'],))
            source = self.store.get(f'photo_sources:{item["id"]}') if not asked else None
            if source:
                from .photo_makeup import source_parts
                asked = source_parts(self.store, source['source'], set(source['words']))
            sent = event_timestamp(item['sent_at'])
            partial = (item['status'] not in ('SENT', 'HUMAN') or item['id'] in quoted_ids
                       or (item['status'] == 'SENT' and (sent is None or cutoff_stamp is None or sent > cutoff_stamp)))
            delivered = confirmed.get(item['id'], []) if partial else []
            # A specifically quoted older receipt can have aged out of the group's ledger.
            if not delivered and partial:
                delivered = [p['quoted']['text'] for p in parts if (p.get('quoted') or {}).get('source') == 'answer'
                             and p['quoted']['question_id'] == item['id']]
            items.append(dict(id=item['id'], parts=asked, partial=partial, delivered=bool(delivered),
                              answer='\n\n'.join(delivered) if partial else item['answer'] or '',
                              summary='' if partial else item['summary'] or '',
                              kind=item['kind'] or '', targets=item['targets'] or '', status=item['status'],
                              at=item['created_at'] or '', plan=item['plan'] or '', context_plan=item['context_plan'] or ''))
        pictures = [p for turn in items for p in turn['parts'] if p['kind'] == 'image']
        pictures += [p for p in parts if p['kind'] == 'image']
        context = {}
        try:
            context = json.loads(row.get('context_plan') or '{}')
        except (TypeError, ValueError):
            pass
        # Keep the exact image numbering from planning during retries/restarts.
        saved_numbers = {mid: n for n, mid in enumerate(context.get('catalog_ids') or [], 1)}
        if saved_numbers:
            known = {p['id']: p for p in pictures}
            pictures = []
            for mid in context['catalog_ids']:
                part = known.get(mid) or self.store.one(
                    "SELECT m.id,m.question_id,m.kind,m.text,m.image_path FROM messages m JOIN questions q ON q.id=m.question_id "
                    "WHERE m.id=? AND q.group_name=? AND q.student=? AND m.kind='image' AND "
                    "(q.id<=? OR (m.role='context' AND m.side='left' AND m.sender=? AND m.group_name=? "
                    "AND julianday(m.seen_at)<=julianday(?)))",
                    (mid, row['group_name'], row['student'], row['id'], row['student'], row['group_name'], row['created_at']))
                if part:
                    pictures.append(part)
        if makeup:
            context.setdefault('photo_makeup_of', makeup['source'])
            if not context.get('catalog_ids'):
                images = {p['id']:p for p in pictures}
                pictures = [images[mid] for mid in makeup['images'] if mid in images]
                pictures.extend(p for p in parts if p['kind'] == 'image' and p['question_id'] == row['id'])
        for number, part in enumerate(pictures, 1):
            part['image_number'] = saved_numbers.get(part['id'], number)
        from .photo_fragments import restore_crops
        if any(p.get('question_id') in own_ids and not p.get('image_path') for p in pictures):
            restore_crops(pictures, own_ids, self.settings.thumbs_dir)
        from .checked_papers import restore_option_labels
        for part in pictures:
            part['text'] = restore_option_labels(part)
        try:
            grading = json.loads(row.get('grading') or '{}')
        except (TypeError, ValueError):
            grading = {}
        if isinstance(grading, dict) and grading.get('images'):
            from .checked_papers import restore_grading
            grading = restore_grading(grading, pictures)
        payload = dict(id=row['id'], student=row['student'], parts=parts, history=items,
                       image_catalog=pictures, context_plan=context, grading=grading)
        if row.get('status') in ('CLASSIFIED', 'ANSWERING', 'ANSWERED', 'SENDING', 'SENT'):
            try:
                intent = json.loads(row.get('intent_result') or '{}')
            except (TypeError, ValueError):
                intent = {}
            if isinstance(intent, dict) and isinstance(intent.get('reading'), dict):
                payload.update(intent=intent, reading=intent['reading'])
        from .writing_followup import attach_unchecked
        attach_unchecked(self.store, row, payload)
        return payload

    def schedule_model_work(self):
        settle = time.time() - self.settings.settle_seconds
        self.store.run("UPDATE questions SET status='READY' WHERE status='COLLECTING' AND updated_at<=?", (settle,))
        pending = self.store.one("SELECT key FROM kv WHERE key GLOB 'photo_coverage:[0-9]*' ORDER BY rowid LIMIT 1")
        if pending:
            from .photo_makeup import queue_missing_photos
            qid = int(pending['key'].split(':')[1])
            try:
                queue_missing_photos(self.store, qid)
            except (TypeError, ValueError, KeyError) as error:
                self.store.event('WARN', f'旧工单的照片目录无法复核：{type(error).__name__}', qid)
            self.store.run('DELETE FROM kv WHERE key=?', (pending['key'],))
        for r in self.store.all("SELECT key FROM kv WHERE key LIKE 'review:%'"):
            with self.inflight_lock:
                if r['key'] in self.inflight:
                    continue
                self.inflight.add(r['key'])
            self.pool.submit(self._review_job, int(r['key'].split(':')[1]))
        moment = time.time()
        # A follow-up waits for this student's earlier answer. Only the ID is
        # needed until a worker actually takes the question.
        for row in self.store.all(
                "SELECT q.id FROM questions q WHERE q.status IN ('READY','CLASSIFIED') AND q.next_try_at<=? "
                "AND NOT EXISTS (SELECT 1 FROM questions earlier WHERE earlier.group_name=q.group_name "
                "AND earlier.student=q.student AND earlier.id<q.id AND earlier.status IN "
                "('READY','CLASSIFYING','NEEDS_CONTEXT','CLASSIFIED','ANSWERING')) ORDER BY q.id", (moment,)):
            with self.inflight_lock:
                if row['id'] in self.inflight:
                    continue
                self.inflight.add(row['id'])
            self.pool.submit(self._model_job, row['id'])

    def _review_job(self, question_id):
        """A few words that arrived after the question was taken in: do they add anything? The local model decides.

        11-19 the reader decided by a word list: "好的" kept the answer, any other
        word threw the finished answer away and started over. The answer waits
        (delivery_queue) until this is decided.
        """
        key = f'review:{question_id}'
        reviewable = ('READY', 'CLASSIFYING', 'NEEDS_CONTEXT', 'CLASSIFIED', 'ANSWERING', 'ANSWERED')
        try:
            with self.store.tx():
                texts = self.store.get(key) or []
                row = self.store.one('SELECT status, updated_at FROM questions WHERE id=?', (question_id,))
                if not texts or not row or row['status'] not in reviewable:
                    self.store.run('DELETE FROM kv WHERE key=?', (key,))
                    return
            from .local_intent import read_request
            try:
                reading = read_request(dict(parts=[dict(kind='text', text=t, role='student') for t in texts]), self.settings)
            except Exception:
                reading = None
            ack_only = reading['ack_only'] if reading else all(bare_ack(t) for t in texts)
            with self.store.tx():
                # Another text may have arrived while the model was reading. Leave
                # that batch intact. A teacher may also have answered or skipped it.
                if self.store.get(key) != texts:
                    return
                current = self.store.one('SELECT id, status, updated_at, student, group_name FROM questions WHERE id=?',
                                         (question_id,))
                if current and current['status'] in reviewable and current['updated_at'] == row['updated_at']:
                    if ack_only:
                        said = '、'.join(t[:16] for t in texts)
                        how = '本地模型' if reading else '规则'
                        self.store.event('INFO', f'{current["group_name"]}：{current["student"]} 又回了“{said}”，'
                                         f'{how}判断只是回应，这道题照常', question_id, current['group_name'])
                    else:
                        self._recollect(current, time.time())
                self.store.run('DELETE FROM kv WHERE key=?', (key,))
        finally:
            with self.inflight_lock:
                self.inflight.discard(key)
            self.wake.set()

    def _model_job(self, question_id):
        with usage.question(question_id):
            self._process_model_job(question_id)

    def _process_model_job(self, question_id):
        row, phase = None, None
        try:
            row = self.store.one('SELECT * FROM questions WHERE id=?', (question_id,))
            if not row or row['status'] not in ('READY', 'CLASSIFIED'):
                return
            phase = row['status']
            if row['status'] == 'READY':
                self._resolve_documents(row)
            payload = self.question_payload(row)
            writing_recheck_photos = payload.get('writing_recheck_photos')
            student_added = writing_recheck_photos is not None and any(p.get('question_id') == row['id'] for p in payload['parts'])
            if writing_recheck_photos == [] and not student_added:
                self.store.run("UPDATE questions SET status='IGNORED',reason=? WHERE id=? AND status=? AND updated_at=?",
                               ('原工单中的待补查作文照片已撤回或不再归属于该学生',question_id,row['status'],row['updated_at']))
                return
            if (row['status'] == 'CLASSIFIED' and writing_recheck_photos is not None and
                    payload['context_plan'].get('writing_recheck_photos') != writing_recheck_photos):
                self.store.run("UPDATE questions SET status='READY',plan=NULL,context_plan=NULL WHERE id=? "
                               "AND status='CLASSIFIED' AND updated_at=?", (question_id,row['updated_at']))
                return
            # Every write below is conditional on the status it expects: if the
            # student added messages meanwhile, the question went back to
            # COLLECTING and this (now stale) result is simply dropped.
            from .choice_location import decision as locate_choice
            choice = locate_choice(payload)
            if choice and choice.get('reply'):
                context = dict(catalog_ids=[p['id'] for p in payload['image_catalog']],
                               choice_location=choice['state'])
                updated = self.store.run(
                    "UPDATE questions SET status='ANSWERED', kind='确认题号', targets='', plan='[]', context_plan=?, "
                    "answer=?, answer_messages=NULL, summary='', reason='学生点问选项，需明确题号', "
                    "check_note='已按本次照片询问题号', last_error=NULL, "
                    "ack_state=CASE WHEN ack_state IN ('SENT','FAILED') THEN ack_state ELSE 'SKIPPED' END "
                    "WHERE id=? AND status=? AND updated_at IS ?",
                    (json.dumps(context, ensure_ascii=False), choice['reply'], question_id, row['status'], row['updated_at']))
                if updated.rowcount:
                    self.store.event('INFO', '照片和提问未能唯一确定题号，已安排向学生确认。', question_id, row['group_name'])
                    self.wake.set()
                return
            if choice and row['status'] == 'READY':
                task = choice['task']
                context = dict(scope='specific', catalog_ids=[p['id'] for p in payload['image_catalog']],
                               source_question_ids=sorted({p['question_id'] for p in payload['image_catalog']
                                                           if p['image_number'] in task['images']}), coverage=[])
                if not self.store.run(
                    "UPDATE questions SET status='CLASSIFIED', kind=?, targets=?, plan=?, context_plan=?, "
                    "reason='学生点问的选项已对上题面', last_error=NULL, "
                    "ack_state=CASE WHEN ack_state IN ('SENT','FAILED') THEN ack_state ELSE ? END "
                    "WHERE id=? AND status='READY' AND updated_at IS ?",
                    (task['type'], task['targets'], json.dumps([task], ensure_ascii=False),
                     json.dumps(context, ensure_ascii=False), 'DUE' if self.settings.ack_text else 'SKIPPED',
                     question_id, row['updated_at'])).rowcount:
                    return
                row = dict(row, status='CLASSIFIED', kind=task['type'], targets=task['targets'],
                           plan=json.dumps([task], ensure_ascii=False))
                payload['context_plan'] = context
                self.wake.set()
            if row['status'] == 'READY':
                if not self.store.run("UPDATE questions SET status='CLASSIFYING' WHERE id=? AND status='READY' AND updated_at IS ?",
                                      (question_id, row['updated_at'])).rowcount:
                    return
                phase = 'CLASSIFYING'
                own = [p for p in payload['parts'] if p.get('role') != 'context']
                # What the student means is the local model's call (user, 11-19); the
                # word rule below only stands in when the local model is off or down.
                if self._read_words(question_id, row, payload):
                    return                            # "对的" merged into the question we asked about
                reading = payload.get('reading')
                words_only = own and all(p['kind'] == 'text' for p in own)
                if words_only and (reading['ack_only'] if reading else all(bare_ack(p.get('text')) for p in own)):
                    # 嗯嗯 / 好的 / 谢谢老师 alone, often a reaction to the answer
                    # going out: no 收到, no answer (11-19 #41).
                    intent = dict(category=7, label='致谢或结束', model=self.settings.local_model if reading else 'rule',
                                  action='IGNORE', reading=reading)
                    self.store.run("UPDATE questions SET status='IGNORED', reason=?, intent_result=? "
                                   "WHERE id=? AND status='CLASSIFYING' AND updated_at=?",
                                   ('致谢或结束', json.dumps(intent, ensure_ascii=False), question_id, row['updated_at']))
                    self.store.event('INFO', f'{row["group_name"]}：{row["student"]} 只回了“'
                                     + '、'.join((p.get('text') or '')[:12] for p in own) + '”，不是提问，不回复',
                                     question_id, row['group_name'])
                    return
                if self.settings.local_intent_enabled:
                    from .local_intent import classify
                    self.store.activity(f'model:{question_id}', f'本地模型判断消息意图（{self.settings.local_model}）', row['group_name'], question_id)
                    started = time.time()
                    try:
                        previous = json.loads(row.get('intent_result') or '{}')
                        intent = classify(payload, self.settings, previous)
                    except Exception as error:
                        if not self.settings.local_model_fallback:
                            raise
                        intent = dict(action='PLAN', fallback=True, error=str(error), model=self.settings.local_model)
                        self.store.event('WARN', f'题目 #{question_id}：本地意图判断不可用，按设置交 DeepSeek 判断（{error}）', question_id)
                    if payload.get('reading'):
                        intent = dict(intent, reading=payload['reading'])
                    if not self.store.run("UPDATE questions SET intent_result=? WHERE id=? AND status='CLASSIFYING' AND updated_at=?",
                                          (json.dumps(intent, ensure_ascii=False), question_id, row['updated_at'])).rowcount:
                        return
                    payload['intent'] = intent
                    self.store.event('INFO', f'本地意图判断：{intent.get("label") or intent.get("action")}'
                                     f'（{round(time.time() - started)} 秒' + ('，已改交 DeepSeek' if intent.get('fallback') else '') + '）',
                                     question_id, row['group_name'])
                    if intent['action'] == 'IGNORE' and not self.store.get(f'supplement_of:{question_id}'):
                        self.store.run("UPDATE questions SET status='IGNORED',reason=? WHERE id=? AND status='CLASSIFYING' AND updated_at=?",
                                       (intent['label'], question_id, row['updated_at']))
                        return
                    payload['marking_check'] = self._marking_check(row, payload)
                    if self.settings.ack_text and intent.get('category') in range(1, 7) and not payload['marking_check']:
                        # It is a question: say 收到 now. Looking at the photos and
                        # planning take minutes and fit in the wait before the answer.
                        self.store.run("UPDATE questions SET ack_state='DUE' WHERE id=? AND status='CLASSIFYING' "
                                       "AND ack_state NOT IN ('SENT','FAILED','DUE')", (question_id,))
                        self.wake.set()
                pending_units = essays.pending_from_history(self.store, row, payload)
                pictures = essays.current_photos(payload)
                grade_payload = payload
                def objective_photo(p):
                    text = p.get('text') or ''
                    return not essays.WRITING_HINT.search(text) or essays.OBJECTIVE_HINT.search(text)
                if pending_units or essays.writing_intent(payload):
                    mixed = essays.OBJECTIVE_HINT.search(essays.words(payload))
                    grade_payload = dict(payload, image_catalog=[p for p in pictures if mixed and objective_photo(p)])
                elif any(not objective_photo(p) for p in payload['image_catalog']):
                    grade_payload = dict(payload, image_catalog=[p for p in payload['image_catalog'] if objective_photo(p)])
                asked = ' '.join(p.get('text') or '' for p in payload.get('parts', []) if p.get('kind') == 'text' and not quoted_text(p.get('text')))
                # U2-Flash only finds which items are wrong (user, 11-19): when the
                # student already names the numbers there is nothing for it to find.
                # "讲讲36" names a number too (11-19 #39 slipped past the old pattern).
                named = question_numbers(asked)
                reading, resend = payload.get('reading'), payload.get('resend')
                if payload.get('marking_check'):
                    # No coloured pen on the photos: U2 tells pencil/black marking from none.
                    grade_payload = dict(grade_payload, image_catalog=[p for p in payload['image_catalog']
                                                                       if p.get('question_id') == question_id])
                    skip_u2 = False
                elif resend:
                    skip_u2 = True       # the clearer photo of the items left open: those are the items
                elif reading:
                    # The local model read whether the student also wants the wrong
                    # ones found ("这几道错的都帮我看看，尤其第5题").
                    skip_u2 = bool(reading['explain']) and not reading['find_wrong']
                else:
                    skip_u2 = bool(named)
                if skip_u2 and not payload.get('marking_check'):
                    # Named items still need the marking pen when the paper carries one: the
                    # corrections are the key the answer is checked against (_check_key). 11-26
                    # #186 asked "why D" for 28 and 31; with U2 skipped and Zuoyebang degraded,
                    # nothing held the answer to the red D's and both went out as C.
                    marked = self._marked_photos(question_id, grade_payload['image_catalog'])
                    grade_payload = dict(grade_payload, image_catalog=marked)
                    if marked:
                        self.store.event('INFO', f'学生点了题号，照片上有批改笔迹，仍看图读订正（{len(marked)} 张）',
                                         question_id, row['group_name'])
                u2_ran = False
                if self.settings.u2_enabled and grade_payload['image_catalog']:
                    # Which answers on the photos are marked wrong: the plan
                    # explains those when the student just asks "why wrong".
                    from .grading import grade
                    self.store.activity(f'model:{question_id}', f'U2-Flash 看图判对错（{self.settings.u2_model}）',
                                        row['group_name'], question_id)
                    started = time.time()
                    budget_end = self._grading_deadline(row)
                    grading = grade(grade_payload, self.settings, retry_deadline=budget_end)
                    if grading.get('retry_budget_expired'):
                        self.store.event('WARN', '看图判对错重试时段已过，沿用成功图片和本轮可取的缓存继续作答',
                                         question_id, row['group_name'])
                    delay = grading.get('retry_seconds')
                    # U2 only finds which numbers are wrong; it must not hold the
                    # answer past its deadline. 11-19 #35/#37 waited 40-50 min on
                    # doubling U2 retries before planning started.
                    if delay and time.time() + delay > budget_end:
                        self.store.event('WARN', f'看图判对错再等 {delay} 秒会超出答题时限，未看成的图不再等，先按现有结果作答',
                                         question_id, row['group_name'])
                        delay = None
                        grading = dict(grading, retry_seconds=None)
                    if delay:
                        # Save both the image checkpoints and the release time before giving up this worker slot.
                        updated = self.store.run(
                            "UPDATE questions SET grading=?, status='READY', next_try_at=?, last_error=? "
                            "WHERE id=? AND status='CLASSIFYING' AND updated_at=?",
                            (json.dumps(grading, ensure_ascii=False), time.time() + delay, 'U2_RETRY_PENDING',
                             question_id, row['updated_at']))
                        if updated.rowcount:
                            self.store.event('WARN', f'部分图片尚未识别，{delay} 秒后继续', question_id, row['group_name'])
                        return
                    if not self.store.run("UPDATE questions SET grading=?, last_error=CASE WHEN last_error='U2_RETRY_PENDING' "
                                          "THEN NULL ELSE last_error END WHERE id=? AND status='CLASSIFYING' AND updated_at=?",
                                          (json.dumps(grading, ensure_ascii=False), question_id, row['updated_at'])).rowcount:
                        return
                    payload['grading'] = grading
                    u2_ran = True
                    # NO_IMAGE: none of the photos belongs to this question (a follow-up
                    # quoting no photo, 11-21 #76) - nothing to look at, not a doubt.
                    self.store.event('INFO' if grading['status'] in ('GRADED', 'NO_IMAGE') else 'WARN',
                                     f'看图判对错（U2-Flash）：{grading["note"]}（{round(time.time() - started)} 秒）',
                                     question_id, row['group_name'])
                    for photo in grading.get('images', []):
                        for warning in photo.get('mark_warnings', []):
                            self.store.event('WARN', f'图片 {photo.get("image")} 的批改标记：{warning}',
                                             question_id, row['group_name'])
                if payload.get('marking_check'):
                    if u2_ran and self._settle_marking(question_id, row, payload['grading']):
                        return
                    if self.settings.ack_text:
                        # Marked in colour after all, or U2 could not tell: answer as usual.
                        self.store.run("UPDATE questions SET ack_state='DUE' WHERE id=? AND status='CLASSIFYING' "
                                       "AND ack_state NOT IN ('SENT','FAILED','DUE')", (question_id,))
                        self.wake.set()
                self.store.activity(f'model:{question_id}', f'DeepSeek 判断题型、拆讲解任务（{self.settings.classify_model}）', row['group_name'], question_id)
                started = time.time()
                verdict = self.brain.classify(payload)
                if not verdict['needs_answer'] and not pending_units and not self.store.get(f'supplement_of:{question_id}'):
                    self.store.event('INFO', f'DeepSeek 判断不需要讲解：{verdict.get("reason") or ""}', question_id, row['group_name'])
                    self.store.run("UPDATE questions SET status='IGNORED', reason=? WHERE id=? AND status='CLASSIFYING'",
                                   (verdict['reason'], question_id))
                    return
                ack = 'DUE' if self.settings.ack_text else 'SKIPPED'
                tasks = verdict.get('tasks') or []
                if payload.get('intent'):
                    from .local_intent import recheck as recheck_intent
                    corrected = recheck_intent(payload['intent'], tasks, payload.get('history') or [])
                    if corrected is not payload['intent']:
                        payload['intent'] = corrected
                        self.store.run('UPDATE questions SET intent_result=? WHERE id=?',
                                       (json.dumps(corrected, ensure_ascii=False), question_id))
                        self.store.event('INFO', f'意图更正：{corrected["corrected_from"]} → 新题（讲的内容和此前问过的不是一类）',
                                         question_id, row['group_name'])
                context = verdict.get('context_plan') or {}
                units, missing, unread = [], [], False
                # A make-up of essay photos the first plan could not look at (`_auto_make_up`):
                # nobody asked, so only what the student wrote gets marked.
                make_up = bool(self.store.get(f'supplement_of:{question_id}')) and not student_added
                asked_writing = not make_up and bool(pending_units or essays.writing_intent(payload) or verdict['type'] in WRITING
                                                     or any(t['type'] in WRITING for t in tasks))
                # Coverage: a photo sent this time that no task looks at and that reads like
                # writing is an essay too, asked about or not (11-21 #79: "还有这个七选五" with
                # the 续写 prompt and draft attached; the 续写 was never marked).
                covered = set() if make_up else {n for t in tasks for n in (t.get('images') or [])}
                stray = [p for p in pictures if p['image_number'] not in covered
                         and essays.WRITING_HINT.search(p.get('text') or '')]
                study_only = not make_up and not pending_units and essays.material_study_request(payload)
                wants_writing = (asked_writing or bool(stray)) and not study_only
                if self.settings.writing_vision and wants_writing and (pictures or pending_units or context.get('source_question_ids')) and self.writing_capable():
                    available = [p for p in pictures if essays.source_photo(p) and (asked_writing or p in stray)]
                    if not available and not pending_units and not pictures and context.get('source_question_ids'):
                        linked = {p['quoted']['question_id'] for p in payload['parts'] if (p.get('quoted') or {}).get('question_id')}
                        if re.search(r'刚才|刚刚|上次|上一|那几篇|那篇|刚发|前面|另一篇', essays.words(payload)):
                            linked.update(context['source_question_ids'])
                        owned = {r['id'] for r in self.store.all(
                            'SELECT id FROM questions WHERE group_name=? AND student=? AND id<?',
                            (row['group_name'], row['student'], question_id))}
                        available = [p for p in payload['image_catalog'] if p.get('question_id') in linked & owned
                                     and essays.source_photo(p)]
                    if pending_units:
                        units = pending_units
                        essays.rebind(self.store, row, payload, units)
                    elif available:
                        try:
                            units = essays.inventory(self.brain, available, essays.words(payload))
                        except (OSError, ValueError, KeyError, TypeError, AttributeError, ModelError) as exc:
                            unread = True
                            if asked_writing:
                                context['writing_inventory_fallback_ids'] = [p['id'] for p in available]
                            if not asked_writing and not make_up:
                                # Unattended in place of the old "补答漏掉的作文" button: these
                                # photos get looked at again once this answer is out.
                                context['writing_unchecked'] = [p['id'] for p in available]
                            action = '按这篇作文已配对的照片和文字批改' if asked_writing else '保留文字识别'
                            self.store.event('WARN', f'作文原图清点未完成，{action}（{type(exc).__name__}）'
                                             + ('；学生没提的这几张作文照片，答完后自动再清点一次'
                                                if context.get('writing_unchecked') else ''),
                                             question_id, row['group_name'])
                        if not asked_writing:
                            # Not asked for: only what the student wrote, no advice on a printed prompt alone.
                            units = [u for u in units if u['draft']]
                            if units:
                                self.store.event('INFO', f'{row["group_name"]}：这次的照片里还有'
                                                 + '、'.join(f'{u["kind"]}（{u.get("label")}）' for u in units)
                                                 + f'，学生没提，没有别的任务看这几张图（图{"、".join(str(p["image_number"]) for p in stray)}），一并批改',
                                                 question_id, row['group_name'])
                        mids = {p['image_number']:p['id'] for p in available}
                        for unit in units:
                            for field in ('prompt','draft'):
                                unit['source_' + field] = [[mids[n], where] for n, where in unit[field]]
                        # A prompt sent after its essay (or an essay after its prompt) is paired
                        # with the earlier half instead of asking for it again (11-20 #57).
                        paired = essays.pair_across(self.store, row, payload, units, self.settings)
                        if paired != units:
                            units = paired
                            essays.rebind(self.store, row, payload, units)
                            for u in units:
                                if u.get('paired_from', {}).get('photo'):
                                    self.store.event('INFO', f'{row["group_name"]}：{u["kind"]}（{u.get("label")}）的题面在 '
                                                             f'#{u["paired_from"]["question"]} 发过的照片里（消息 {u["paired_from"]["photo"]}），'
                                                             '配上一起批改，不请学生补发', question_id, row['group_name'])
                                elif u.get('paired_from'):
                                    self.store.event('INFO', f'{row["group_name"]}：这次发来的内容和 #{u["paired_from"]["question"]} 的'
                                                             f'{u["kind"]}（{u.get("label")}）是同一篇，合在一起重新批改', question_id,
                                                     row['group_name'])
                    missing = [str(p['image_number']) for p in (pictures if asked_writing else stray) if not essays.source_photo(p)]
                    if missing and not pending_units:
                        self.store.event('WARN', '作文原图未取全，先用现有材料继续批改，不要求学生重拍',
                                         question_id, row['group_name'])
                if self.settings.writing_vision and pictures and not pending_units and not study_only:
                    from .writing_followup import complete_delivered
                    repaired = complete_delivered(self.store, row, pictures, units, self.settings)
                    if repaired != units and self.writing_capable():
                        units = repaired
                        essays.rebind(self.store, row, payload, units)
                        self.store.event('INFO', '新找到的作文材料补齐了已发讲解中的缺口，接着实际送达内容和老师补充续答',
                                         question_id, row['group_name'])
                typed_draft = len(re.findall(r"[A-Za-z]+", essays.words(payload))) >= 25
                if units:
                    units = essays.continuation_versions(units, payload['image_catalog'], essays.words(payload))
                    units = essays.attach_planning_notes(units, payload['image_catalog'], essays.words(payload))
                if units and (any(u['draft'] for u in units) or not typed_draft):
                    planned = essays.units_to_tasks(units, essays.words(payload), question_id)
                    other = [t for t in tasks if t['type'] not in WRITING]
                    kept = essays.supplementary_tasks(payload, other, units)
                    if len(kept) != len(other):
                        self.store.event('INFO', '已发作文补齐原题，本次只续答学生所问的内容', question_id, row['group_name'])
                    tasks = kept + planned
                    context['writing_units'] = units
                    if tasks:
                        verdict['type'] = tasks[0]['type']
                    verdict['context_missing'] = False
                    count = sum(bool(u['draft']) for u in units)
                    count_word = re.search(r'(\d+|[一二两三四五六七八九十])篇', essays.words(payload))
                    requested = (int(count_word[1]) if count_word and count_word[1].isdigit()
                                 else '零一二三四五六七八九十'.find(count_word[1].replace('两','二')) if count_word else None)
                    if not pending_units and ((requested is not None and requested != count)
                                              or ('这几篇' in essays.words(payload) and count < 2)):
                        self.store.event('WARN', f'提问篇数和原图清点不一致，本次找到 {count} 篇'
                                         + (f'（图片 {"、".join(missing)} 没拿到原图，没有清点）' if missing else ''),
                                         question_id, row['group_name'])
                    wants_more = (requested is not None and requested > count) or ('这几篇' in essays.words(payload) and count < 2)
                    if asked_writing and not missing and not unread and (not tasks or wants_more):
                        note = essays.missing_draft_request(units, essays.words(payload))
                        if note:
                            context['writing_missing'] = note
                    self.store.event('INFO', f'清点作文：{len(pictures)} 张图，{count} 篇习作', question_id, row['group_name'])
                if make_up:
                    drafts = [u for u in units if u['draft']]
                    if not drafts:
                        # Nothing the student wrote (a printed prompt only), or still not readable: say nothing.
                        level = 'WARN' if unread or not all(essays.source_photo(p) for p in pictures) else 'INFO'
                        self.store.run("UPDATE questions SET status='IGNORED', reason=? WHERE id=? AND status='CLASSIFYING'",
                                       ('补查作文：没有要批改的习作', question_id))
                        self.store.event(level, f'{row["group_name"]}：补查 #{self.store.get(f"supplement_of:{question_id}")} '
                                                '漏看的作文照片，没有清点出学生写的习作，不发', question_id, row['group_name'])
                        return
                    tasks = [t for t in tasks if t['type'] in WRITING and t.get('unit')] or tasks
                    # Split off from an answered question whose essay photos the plan could not look at.
                    for index, t in enumerate(tasks):
                        t['focus'] = (('（补答：这几张是学生上一条消息里一起发来的作文，上次只讲了别的、漏了。'
                                       '开头先说一句“刚才漏看了这篇，现在补上”，再正常批改。）') if index == 0 else
                                      '（补答的另一篇：开头直接说接着讲哪一篇，不要再说“漏看了”。）') + (t.get('focus') or '')
                delivered = self.store.get(f'delivered_before:{question_id}')
                if delivered:
                    # The answer was stopped mid-way because the student filled in what was missing.
                    for t in tasks:
                        t['focus'] = ('（学生在讲解发送途中补发了之前缺的内容。下面这些已经发给学生了，不要重复：开头先说一句'
                                      '“收到你补发的了，接着讲”，再讲之前没法讲、现在补全的部分；已经讲过的最多一句带过。'
                                      '已发出的讲解：' + delivered[-3000:] + '）') + (t.get('focus') or '')
                if verdict.get('context_missing') and row['context_searched']:
                    context['question_text_missing'] = True      # searched back, still missing: the answer asks for it
                context['catalog_ids'] = [p['id'] for p in payload['image_catalog']]
                if writing_recheck_photos is not None:
                    context['writing_recheck_photos'] = writing_recheck_photos
                payload['context_plan'] = context
                if not self.store.run("UPDATE questions SET status='CLASSIFIED', kind=?, targets=?, reason=?, plan=?, "
                                      "context_plan=?, "
                                      "ack_state=CASE WHEN ack_state IN ('SENT','FAILED') THEN ack_state ELSE ? END "
                                      "WHERE id=? AND status='CLASSIFYING' AND updated_at=?",
                                      (verdict['type'], verdict['targets'], verdict['reason'],
                                       json.dumps(tasks, ensure_ascii=False), json.dumps(context, ensure_ascii=False), ack, question_id, row['updated_at'])).rowcount:
                    return
                phase = 'CLASSIFIED'
                plan = '；'.join(f'{t["type"]} {t["targets"]}' for t in tasks)
                self.store.event('INFO', f'{row["group_name"]}：{row["student"]} 问的是{verdict["type"]}（{verdict["targets"]}）'
                                 + (f'，拆成 {len(tasks)} 个讲解任务：{plan}' if len(tasks) > 1 else '')
                                 + f'（{round(time.time() - started)} 秒）', question_id, row['group_name'])
                if verdict.get('context_missing') and not row['context_searched']:
                    # The window thread scrolls back for the student's earlier
                    # photos, then hands the question back here to answer.
                    self.store.run("UPDATE questions SET status='NEEDS_CONTEXT' WHERE id=? AND status='CLASSIFIED'",
                                   (question_id,))
                    self.store.event('INFO', f'{row["group_name"]}：{row["student"]} 的问题缺少题面，往前翻聊天记录补语境', question_id, row['group_name'])
                    self.wake.set()
                    return
                self.wake.set()
                row = self.store.one("SELECT * FROM questions WHERE id=? AND status='CLASSIFIED' AND updated_at IS ?",
                                     (question_id, row['updated_at']))
                if not row:
                    return
            if not self.store.run("UPDATE questions SET status='ANSWERING' WHERE id=? AND status='CLASSIFIED' AND updated_at IS ?",
                                  (question_id, row['updated_at'])).rowcount:
                return
            phase = 'ANSWERING'
            started = time.time()
            body, summary = self._answer_by_plan(question_id, row, payload)
            if body is None:
                return   # reset while answering: the student added more
            checks = payload.get('_task_checks') or []
            if checks:
                needs_review = any(c['review'] for c in checks)
                note = ('需核对（逐篇）：' if needs_review else '讲解核对（逐篇）：') + '；'.join(
                    f'{c["material"]}：{c["note"]}' for c in checks)
            else:
                note = check_summary(body, summary)
                needs_review = not note.startswith(('讲解与汇总相符', '无题号答案'))
            frozen = payload.get('_answer_messages')
            if not self.store.run("UPDATE questions SET status='ANSWERED', answer=?, answer_messages=?, summary=?, check_note=?, sent_segments=0, "
                                  "context_plan=?, last_error=NULL WHERE id=? AND status='ANSWERING' AND updated_at=?",
                                  (body, json.dumps(frozen, ensure_ascii=False) if frozen else None, summary, note,
                                   json.dumps(payload['context_plan'], ensure_ascii=False), question_id, row['updated_at'])).rowcount:
                return   # the student added more while we were writing: it will be answered as a whole
            parts = len(frozen or segments(body, self.settings.max_message_chars))
            self.store.event('WARN' if needs_review else 'INFO', f'{row["group_name"]}：{row["student"]} 的回答已生成（{len(body)} 字，{parts} 段，'
                                     f'用时 {round(time.time() - started)} 秒；核对：{note}）', question_id, row['group_name'])
            self.wake.set()
        except Exception as error:
            if row and phase:
                self._retry_later(row, phase, error)
            else:
                log.exception('Could not read question %s', question_id)
        finally:
            self.store.activity_done(f'model:{question_id}')
            with self.inflight_lock:
                self.inflight.discard(question_id)

    def _answer_by_plan(self, question_id, row, payload):
        """Answer task by task (one passage / question type each), then join.

        Each task uses its own skill and keeps its own closing summary, which is
        held back; the joined summaries form the check item.
        """
        try:
            tasks = json.loads(row['plan']) if row['plan'] else []
        except ValueError:
            tasks = []
        kind, targets = row['kind'] or '其他英语问题', row['targets'] or '全部'
        context = payload.get('context_plan') or {}
        if ('catalog_ids' not in context and not context.get('manual_kind') and payload.get('image_catalog')
                and (any(t.get('images') for t in tasks) or (not tasks and kind in OBJECTIVE))):
            from .legacy_plan import restore_tasks
            from .photo_requests import followup_batch
            restored = restore_tasks(payload, tasks or [dict(type=kind, targets=targets, images=[], focus='')])
            if not restored:
                # The old numbers cannot uniquely identify this student's paper.
                # Re-enter ordinary intake (including follow-up and writing planning)
                # once. Its saved catalogue makes the result stable on restart.
                self.store.run("UPDATE questions SET status='READY', plan=NULL, next_try_at=0 "
                               "WHERE id=? AND status='ANSWERING' AND updated_at IS ?",
                               (question_id, row['updated_at']))
                return None, None
            tasks = restored
            kind = tasks[0]['type']
            numbers = sorted({n for t in tasks for n in question_numbers(t.get('targets') or '')})
            targets = ','.join(map(str, numbers)) if numbers else targets
            used = {i for t in tasks for i in t['images']}
            photos = payload['image_catalog']
            context = dict(context, catalog_ids=[p['id'] for p in photos],
                           scope='all_batch' if followup_batch(payload) else context.get('scope', 'specific'),
                           source_question_ids=sorted({p['question_id'] for p in photos if p['image_number'] in used}))
            if not self.store.run("UPDATE questions SET plan=?, context_plan=?, kind=?, targets=? "
                                  "WHERE id=? AND status='ANSWERING' AND updated_at IS ?",
                                  (json.dumps(tasks, ensure_ascii=False), json.dumps(context, ensure_ascii=False),
                                   kind, targets, question_id, row['updated_at'])).rowcount:
                return None, None
            payload['context_plan'] = context
            self.store.event('INFO', '旧照片计划已按原消息和印刷题面重新定位', question_id, row['group_name'])
        from .printed_choices import bind_gap_options
        expanded = [bind_gap_options(payload, t) for t in tasks]
        if expanded != tasks:
            if not self.store.run("UPDATE questions SET plan=? WHERE id=? AND status='ANSWERING' AND updated_at IS ?",
                                  (json.dumps(expanded, ensure_ascii=False), question_id, row['updated_at'])).rowcount:
                return None, None
            tasks = expanded
        if any((t.get('unit') or {}).get('paired_from', {}).get('delivered') for t in tasks):
            from .writing_followup import already_repaired, refresh_delivered
            explicit_repeat = re.search(r'(?:重新|再帮我|再给我|再)(?:批改|批|改|评)', essays.words(payload))
            covered = set() if explicit_repeat else already_repaired(self.store, row, [t.get('unit') or {} for t in tasks])
            if covered:
                for i in covered:
                    old = tasks[i]['unit']
                    for u in payload['context_plan'].get('writing_units', []):
                        if (u.get('origin'),u.get('unit')) == (old.get('origin'),old.get('unit')):
                            u['status'] = 'already_reviewed'
                tasks = [t for i,t in enumerate(tasks) if i not in covered]
                if not tasks:
                    self.store.run("UPDATE questions SET status='IGNORED',reason=? WHERE id=? AND status='ANSWERING'",
                                   ('同一篇的补充批改已经安排或送达', question_id))
                    return None, None
                kind, targets = tasks[0]['type'], tasks[0]['targets']
            for t in tasks:
                refresh_delivered(self.store, row, t.get('unit'))
        missing_draft_note = ''
        if context.get('writing_missing') and not str(context['writing_missing']).startswith('请补发图片'):
            # Re-evaluate older plans too. A missing cache file or a count alone is not a missing manuscript.
            if all(essays.source_photo(p) for p in essays.current_photos(payload)):
                missing_draft_note = essays.missing_draft_request(context.get('writing_units') or [], essays.words(payload))
        if not tasks and missing_draft_note:
            return missing_draft_note, ''
        if len(tasks) <= 1 and not any(t.get('unit') for t in tasks):
            # One task: keep the type decided on the whole material.
            task = dict(tasks[0], type=kind) if tasks else dict(type=kind, targets=targets, images=[], focus='')
            tasks = [task]
        from .brain import bind_quoted_reading
        from .quote_context import bind_quoted_rules
        tasks = [bind_quoted_reading(payload, task) for task in bind_quoted_rules(payload, tasks)]
        if context.get('scope') in ('specific', 'new') and not context.get('manual_kind') and not payload.get('resend'):
            from .photo_requests import named_only_numbers, restrict_named_tasks, respect_numbered_questions
            tasks = restrict_named_tasks(tasks, named_only_numbers(payload))
            tasks = respect_numbered_questions(payload, tasks)
        if len(tasks) == 1 and payload['context_plan'].get('manual_kind') == kind:
            tasks[0]['type'] = kind
        if any(t['type'] in WRITING and not t.get('unit') and 'writing_sources' not in t for t in tasks):
            # A classified, as-yet unwritten job can resume from an older plan.
            from .writing_materials import bind_writing_tasks
            context = payload.get('context_plan') or {}
            bind_writing_tasks(payload, tasks, context.get('scope', 'specific'),
                               context.get('source_question_ids', []), WRITING)
        bodies, summaries, unclear_parts, blocks = [], [], [], []
        payload['_task_checks'] = []
        # Essays too (user, 11-19): the prompt photos of each essay unit are searched,
        # so DeepSeek sees the clean original prompt; drafts are handwriting, not searched.
        essay_prompts = {int(p[0]) for t in tasks if t.get('unit') for p in t['unit'].get('prompt') or []
                         if isinstance(p, (list, tuple)) and p and str(p[0]).isdigit()}
        from .semantic_review import review_kind
        objective_tasks = [t for t in tasks if t['type'] in OBJECTIVE or (t.get('images') and review_kind(t) in OBJECTIVE)]
        if self.settings.zyb_enabled and (objective_tasks or essay_prompts):
            from .search import enrich, KeywordBudget, keyword_budget_revision
            wanted = {i for t in objective_tasks for i in t.get('images', [])} | essay_prompts
            context_plan = payload.get('context_plan') or {}
            if context_plan.get('scope') in ('all_batch', 'remaining_batch'):
                wanted.update(p['image_number'] for p in payload.get('image_catalog', [])
                              if p.get('question_id') in context_plan.get('source_question_ids', []))
            self.store.activity(f'model:{question_id}', f'作业帮搜原题（{len(wanted) or "全部"} 张图），搜不到就去手写', row['group_name'], question_id)
            budget = None
            if getattr(self.settings, 'keyword_search_enabled', False):
                budget_key = f'keyword_budget:{question_id}'
                revision = keyword_budget_revision(payload, wanted)
                saved = self.store.get(budget_key) or {}
                if saved.get('revision') != revision:
                    saved = {}
                budget = KeywordBudget(saved, lambda state: self.store.put(budget_key, dict(state, revision=revision)))
            enriched, result = enrich(payload, self.settings, self.brain, picture_numbers=wanted, tasks=tasks,
                                      keyword_budget=budget)
            payload.update(enriched)  # the caller persists this batch's checks and exact delivery messages
            payload['search_result'] = result
            if not self.store.run("UPDATE questions SET search_result=? WHERE id=? AND status='ANSWERING'",
                                  (json.dumps(result, ensure_ascii=False), question_id)).rowcount:
                return None, None
            # A search that the service could not do is a doubt to look at, not routine (11-21 #79/#82: HTTP 502 for an hour).
            # So is one whose results proved to be noise (11-24 evening: unrelated items for every photo, health "ok").
            self.store.event('WARN' if '搜题服务不可用' in result['note'] or '搜题结果不可信' in result['note'] else 'INFO',
                             f'{row["group_name"]}：作业帮搜题 {result["note"]}', question_id, row['group_name'])
            new_material = any(not img.get('matched_blank_hints') for img in payload.get('cleaned_images') or [])
            if not context_plan.get('writing_units') and new_material and context_plan.get('scope') in ('all_batch', 'remaining_batch'):
                # Erasure may recover a passage absent from the original OCR.
                # Revisit the complete batch before generating any answers.
                verdict = self.brain.classify(payload)
                if verdict.get('tasks'):
                    tasks = verdict['tasks']
                    payload['context_plan'] = dict(verdict['context_plan'],
                                                   catalog_ids=context_plan.get('catalog_ids', []))
                    if not self.store.run("UPDATE questions SET plan=?, context_plan=? WHERE id=? AND status='ANSWERING' AND updated_at=?",
                                          (json.dumps(tasks, ensure_ascii=False), json.dumps(payload['context_plan'], ensure_ascii=False),
                                           question_id, row['updated_at'])).rowcount:
                        return None, None
        from .choice_visual import scope_reading_pages
        for task in tasks:
            scope_reading_pages(payload.get('image_catalog') or [], task)
        from .search import bind_task_evidence
        bind_task_evidence(payload, tasks)
        sheet_note = essays.separate_prompt_sheet(payload, tasks)
        for index, task in enumerate(tasks, 1):
            task['_multipart'] = len(tasks) > 1
            current = self.store.one('SELECT status FROM questions WHERE id=?', (question_id,))
            if not current or current['status'] != 'ANSWERING':
                return None, None
            self.store.activity(f'model:{question_id}', f'DeepSeek 作答：任务 {index}/{len(tasks)}，{task["type"]} 第 {task["targets"]} 题'
                                f'（{self.settings.answer_model}）', row['group_name'], question_id)
            task_started = time.time()
            from . import semantic_review
            gap_facts, entire_gap = {}, False
            if task['type'] == '七选五':
                from . import gap_review
                numbers = {str(n) for n in question_numbers(re.split(r'[（(]', task['targets'], maxsplit=1)[0])}
                task['_gap_print'], gap_facts = gap_review.prepare(payload, task, numbers)
                entire_gap = bool(gap_facts) and (set(gap_facts) == numbers or (task['targets'] in ('全部', '全篇', '整篇') and len(gap_facts) == 5))
                if task['_gap_print']:
                    task['_semantic_items'] = task['_gap_print']
            if self.settings.semantic_review_enabled and task['type'] in semantic_review.KINDS:
                try:
                    scope = re.split(r'[（(]', task['targets'], maxsplit=1)[0]
                    numbered = question_numbers(scope)
                    wanted = {str(n) for n in (numbered or range(1, 100))}
                    if not entire_gap:
                        task['_semantic_items'] = semantic_review.material_items(payload, task, wanted)
                    task['_semantic_tried'] = wanted
                except (ValueError, OSError, RuntimeError, TypeError, KeyError) as error:
                    log.warning('读取语义复核题面：%s', type(error).__name__)
            from .choice_visual import notes as choice_notes, original_pages_available
            def visual_warning(message):
                self.store.event('WARN', message, question_id, row['group_name'])
            pages = {}
            direct = task['type'] == '阅读理解' and original_pages_available(
                self.settings, self.store.get('writing_vision_status'))
            task['_choice_visual'] = choice_notes(payload, task, self.settings, visual_warning,
                                                  original_pages=pages if direct else None)
            if direct:
                located = task.get('_semantic_items') or {}
                target = re.split(r'[（(]', task['targets'], maxsplit=1)[0]
                unlocated_numbers = sorted(n for n in question_numbers(target) if str(n) not in located)
                if unlocated_numbers:
                    task['_reading_figures'] = pages
                    pages = {p['image_number']: sorted(set(unlocated_numbers) | set(pages.get(p['image_number'], [])))
                             for p in payload.get('image_catalog') or []
                             if p.get('image_number') in (task.get('images') or []) and p.get('image_path')}
            if task['type'] == '七选五':
                located = task.get('_semantic_items') or {}
                unlocated_numbers = sorted(int(n) for n in numbers - located.keys())
                if (unlocated_numbers or (not numbers and len(located) != 5)) and not entire_gap:
                    selected = [p for p in payload.get('image_catalog') or []
                                if p.get('image_number') in (task.get('images') or [])]
                    if original_pages_available(self.settings, self.store.get('writing_vision_status')):
                        pages = {p['image_number']: unlocated_numbers for p in selected if p.get('image_path')}
                    if self.settings.semantic_review_enabled and selected:
                        from .gap_local import printed_notes
                        try:
                            task['_gap_witness'] = printed_notes(self.settings, selected, unlocated_numbers, self._grading_deadline(row))
                        except (OSError, ValueError, KeyError, RuntimeError) as error:
                            visual_warning(f'七选五本机补读未完成（{type(error).__name__}），继续用现有卷面材料作答。')
            if pages:
                task['_choice_pages'] = pages
            try:
                text = self.brain.answer(payload, task['type'], task['targets'], task=task, part=(index, len(tasks)))
                if task.pop('_choice_image_fallback', False):
                    visual_warning('本次题目配图未能直接送出，已改用原卷文字和可用的读图记录作答。')
                if not text.strip():
                    raise ModelError('EMPTY_COMPLETION')
            except (ModelError, OSError, ValueError) as exc:
                if not task.get('unit'):
                    raise
                self.store.event('ERROR', f'作文单元 {task["unit"]["unit"]} 仍待答（{type(exc).__name__}）',
                                 question_id, row['group_name'])
                payload['_task_checks'].append(dict(material=task.get('material') or '作文', note='该篇仍待答', review=True))
                continue
            self.store.event('INFO', f'任务 {index}/{len(tasks)} 作答完成：{task["type"]} 第 {task["targets"]} 题'
                                     f'（{round(time.time() - task_started)} 秒）', question_id, row['group_name'])
            text, unclear = split_unclear(text)
            known_unclear = []
            if gap_facts:
                unclear = [n for n in unclear if n not in gap_facts]
            if unclear and task.get('checked_section'):
                from .checked_papers import material_items
                printed_items = material_items(payload, task, set(unclear))
                unclear = [n for n in unclear if n not in printed_items]
            if task['type'] == '语法填空' and unclear:
                from .blank_evidence import grammar_blank_evidence
                printed = grammar_blank_evidence(payload.get('image_catalog'), payload.get('cleaned_images'),
                                                 task.get('images'), unclear, task.get('material') or text)
                known_unclear = [n for n in unclear if printed.get(n, {}).get('verified')]
                unclear = [n for n in unclear if n not in known_unclear]
            if unclear:
                text, unclear, reasons = self._settle_unclear(question_id, row, payload, task, index, len(tasks), text, unclear)
                if unclear:
                    unclear_parts.append((task.get('material') if len(tasks) > 1 else '', unclear, reasons,
                                          '空' if task['type'] == '语法填空' else '题'))
            body, summary = split_summary(text)
            if task['type'] not in WRITING:
                from .checked_papers import repair_printed_draft
                from .segments import followup_summary
                summary = followup_summary(payload, task, body, summary)
                repaired = repair_printed_draft(payload, task, body, summary)
                if repaired != (body, summary):
                    body, summary = repaired
                    self.store.event('INFO', f'{task["type"]}已按本卷原句和选项修正讲解，继续核对', question_id, row['group_name'])
                if gap_facts and not numbers and not entire_gap:
                    from .segments import scoped_choices
                    named = {n for n, _, _ in scoped_choices(summary)}
                    gap_facts = {n: pair for n, pair in gap_facts.items() if n in named}
                anchors = {}
                if task['type'] == '语法填空':
                    from .blank_evidence import grammar_blank_evidence, grammar_quote_conflicts
                    from .segments import summary_items
                    numbers = question_numbers(re.split(r'[（(]', task['targets'], maxsplit=1)[0])
                    numbers.update(int(n) for n, _, _ in summary_items(summary))
                    numbers.update(int(n) for n in known_unclear)
                    anchors = grammar_blank_evidence(payload['image_catalog'], payload.get('cleaned_images'),
                                                     task.get('images'), numbers, task.get('material') or body)
                    misplaced = grammar_quote_conflicts(body, anchors)
                    if misplaced:
                        detail = '；'.join(misplaced.values())
                        self.store.event('WARN', f'识别缺口：{detail}', question_id, row['group_name'])
                        task['paper_review'] = detail + '，请重新按本空定位；仍无法确认的写待定。'
                        for n in misplaced:
                            (task.get('recovered') or {}).pop(n, None)
                        revised, hidden, why = self._settle_unclear(question_id, row, payload, task, index, len(tasks), text, list(misplaced))
                        if hidden:
                            unclear_parts.append((task.get('material') if len(tasks) > 1 else '', hidden, why, '空'))
                        if not set(misplaced).intersection(task.get('recovered') or {}):
                            revised = self.brain.answer(payload, task['type'], task['targets'], part=(index, len(tasks)), task=task)
                        rb, rs = split_summary(split_unclear(revised)[0])
                        if rb and rs and not (set(missing_targets(task['targets'], rs)) - set(missing_targets(task['targets'], summary))):
                            body, summary = rb, rs
                from .checked_papers import reading_events, repair_reading_events
                events = reading_events(payload, task)
                if events:
                    repaired, closing, settled = repair_reading_events(body, summary, events, single=len(question_numbers(task['targets'])) == 1)
                    if (repaired, closing) != (body, summary):
                        body, summary = repaired, closing
                        self.store.event('WARN', '答案核对：按本卷题干的事件顺序修正阅读讲解或汇总，第' +
                                         '、'.join(events) + '题；已区分手写订正和原文依据', question_id, row['group_name'])
                    if events.keys() - settled:
                        self.store.event('WARN', '答案核对：第' + '、'.join(events.keys() - settled) +
                                         '题未能分离并核实正文结论，保留独立复核', question_id, row['group_name'])
                again = None if entire_gap else self._check_options(question_id, row, payload, task, index, len(tasks),
                                                                    semantic_review.review_summary(task, summary), body=body)
                if again and again.strip():
                    text, _ = split_unclear(again)
                    body, summary = split_summary(text)
                checked, disputes, unchecked = {}, {}, []
                semantic_error = ''
                target_summary = semantic_review.review_summary(task, summary)
                if not entire_gap and self.settings.semantic_review_enabled and task['type'] in semantic_review.KINDS:
                    try:
                        self.store.activity(f'model:{question_id}', '本地模型对照原文独立复核' + task['type'], row['group_name'], question_id)
                        checked, disputes, unchecked = semantic_review.check(payload, task, target_summary, self.settings)
                        semantic_error = task.get('_semantic_error', '')
                    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
                        semantic_error = '原文语义未核对：' + type(error).__name__
                stable = {n: v for n, v in disputes.items() if v['confirmed']}
                if task['type'] == '阅读理解':
                    task['_independent_reading'] = {n: v['letter'] for n, v in {**checked, **stable}.items()}
                again = None if entire_gap else self._check_key(question_id, row, payload, task, index, len(tasks), target_summary, stable, body=body)
                if again and again.strip():
                    text, _ = split_unclear(again)
                    body, summary = split_summary(text)
                if task['type'] == '完形填空':
                    from .cloze_reference import repair_consultation_location, repair_mixed_review, reviewed_items
                    printed = reviewed_items(payload, task)
                    repaired = repair_mixed_review(body, summary, printed)
                    if repaired:
                        body, summary, changed = repaired
                        self.store.event('WARN', '完形原卷复核：已单独修正第' + '、'.join(map(str, sorted(changed))) +
                                         '空的讲解及汇总', question_id, row['group_name'])
                    located = repair_consultation_location(body, printed)
                    if located != body:
                        body = located
                        self.store.event('WARN', '完形引文定位：已对照本卷，把重新腾出看诊时间的例子定位到前文',
                                         question_id, row['group_name'])
                reading_task = task['type'] in ('阅读理解', '客观题方法')
                if reading_task:
                    body, summary = self._repair_reading_sources(question_id, row, payload, task, body, summary)
                    reviewed_reading = (body, summary)
                course_note = ''
                if self.settings.semantic_review_enabled:
                    from .course_review import explanation_issue, verified_issue
                    from .search import summary_answers
                    try:
                        course_note = explanation_issue(payload, task, body, self.settings)
                        if course_note:
                            self.store.event('WARN', course_note, question_id, row['group_name'])
                            revised = self.brain.answer(payload, task['type'], task['targets'], part=(index, len(tasks)),
                                                        task=dict(task, paper_review=course_note))
                            rb, rs = split_summary(split_unclear(revised)[0])
                            rs = followup_summary(payload, task, rb, rs)
                            old, new = summary_answers(summary), summary_answers(rs)
                            if rb and all(new.get(n) == answer for n, answer in old.items()) and not explanation_issue(payload, task, rb, self.settings):
                                body, summary, course_note = rb, rs, ''
                    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
                        course_note = course_note or '讲解适用范围未核对：' + type(error).__name__
                    if course_note and verified_issue(payload, task, body):
                        raise ModelError('讲解重写后仍未消除已证实的错误，保留工单重试：' + course_note)
                if task['type'] == '语法填空' and anchors:
                    body, summary = self._check_grammar_print(question_id, row, payload, task, index, len(tasks),
                                                              body, summary, anchors, known_unclear)
            elif task['type'] == '应用文':
                again = self._check_genre(question_id, row, payload, task, index, len(tasks), body)
                if again == '' and task.get('unit'):
                    payload['_task_checks'].append(dict(material=task.get('material') or '作文', note='称呼与题面冲突，该篇仍待答', review=True))
                    continue
                if again and again.strip():
                    text, _ = split_unclear(again)
                    body, summary = split_summary(text)
            elif task['type'] == '作文其他':
                from .course_review import repair_writing_advice
                body, note = repair_writing_advice(payload, task, body)
                if note:
                    self.store.event('WARN', f'写作建议已按学生实际提供的材料修订：{note}', question_id, row['group_name'])
            if task['type'] not in WRITING:
                from .segments import humanize, machine_sentences
                flagged = len(machine_sentences(body))
                body = humanize(body, self.brain.human_sentence)
                if gap_facts:
                    body, summary = gap_review.checked_draft(self, question_id, row, payload, task, index, len(tasks),
                                                             body, summary, gap_facts)
                if task['type'] in ('阅读理解', '七选五') or (task['type'] == '客观题方法' and events):
                    from .checked_papers import finish_answer
                    checked_body, checked_summary = finish_answer(payload, task, body, summary)
                    if (checked_body, checked_summary) != (body, summary):
                        self.store.event('WARN', f'答案核对：{task["material"]}（{task["targets"]}）讲解或汇总已按原卷修订',
                                         question_id, row['group_name'])
                        body, summary = checked_body, checked_summary
                if reading_task and (body, summary) != reviewed_reading:
                    # Course or wording revisions can supply a different draft.
                    body, summary = self._repair_reading_sources(question_id, row, payload, task, body, summary)
                if task['type'] == '语法填空':
                    from .course_review import repair_grammar_scope
                    corrected = repair_grammar_scope(body)
                    if corrected != body:
                        self.store.event('WARN', '已将定语或表语的词性结论限定到本句的用法', question_id, row['group_name'])
                        body = corrected
                if task['type'] == '完形填空':
                    from .cloze_explanation import repair_explanation
                    from .cloze_locations import repair_sentence_locations
                    from .cloze_reference import repair_yosemite_quotes, source_disclosure
                    body, omara_note = repair_explanation(payload, task, body)
                    body, locations = repair_sentence_locations(payload, task, body)
                    body, yosemite = repair_yosemite_quotes(payload, task, body)
                    if omara_note or locations or yosemite:
                        detail = omara_note or ('第' + '、'.join(map(str, locations or yosemite)) + '空的句子或引文已按原卷修正')
                        self.store.event('WARN', '答案核对：' + detail, question_id, row['group_name'])
                    body, source_note = source_disclosure(payload, task, body)
                    if source_note:
                        self.store.event('INFO', source_note, question_id, row['group_name'])
                if flagged:
                    self.store.event('INFO', f'讲解里有 {flagged} 句提到识别或程序，已改成老师口吻（改不好的保留原句）',
                                     question_id, row['group_name'])
                body = self._explain_paper_conflicts(body, summary, task)
                final_body, final_summary = repair_printed_draft(payload, task, body, summary)
                if (body, summary) != (final_body, final_summary):
                    self.store.event('INFO', f'{task["type"]}讲解和汇总已按本卷题干、选项与原句修正', question_id, row['group_name'])
                    body, summary = final_body, final_summary
            if payload.get('image_catalog'):
                from .segments import without_retake_requests
                cleaned = without_retake_requests(body)
                if cleaned != body.strip():
                    self.store.event('INFO', '讲解中直接要补拍的话已移除，按本题原图复核结果回复',
                                     question_id, row['group_name'])
                    body = cleaned
                    if not body and not unclear and not missing_draft_note:
                        body = '这道题我还不能确定答案。'
            if task['type'] in WRITING:
                from .writing_materials import correct_spelling_claim
                from .writing_units import clarify_score_range
                scored_body = clarify_score_range(task['type'], body)
                if scored_body != body:
                    self.store.event('INFO', '作文估分跨两个档次，已按本题型的分档标明区间',
                                     question_id, row['group_name'])
                    body = scored_body
                spelling = correct_spelling_claim(body)
                if spelling != body:
                    self.store.event('INFO', '作文讲解把规范拼写变体判为错拼，已纠正', question_id, row['group_name'])
                    body = spelling
                prefix = (self.settings.reply_prefix or '').format(name=row['student'])
                writing_start = len(freeze_messages(blocks, prefix, self.settings.max_message_chars)) if task.get('unit') else 0
                task_blocks = writing_blocks(body)
                if ESSAY_START in body or ESSAY_END in body:
                    body = '\n\n'.join(value for _, value in task_blocks)
                from .segments import humanize
                task_blocks = [(essay, value if essay else humanize(value)) for essay, value in task_blocks]
                blocks.extend(task_blocks)
            else:
                summary = followup_summary(payload, task, body, summary)
                blocks.extend((False, p) for p in segments(body, self.settings.max_message_chars))
            note = check_summary(body, summary, writing=task['type'] in WRITING)
            review = not note.startswith(('讲解与汇总相符', '无题号答案'))
            if task['type'] not in WRITING:
                gaps = missing_targets(task['targets'], summary)
                issues = self._option_issues(payload, task, summary, body)
                details = [self._option_reason(issue) for issue in issues]
                if gap_facts:
                    note += '；按校对原卷复核空号、选项及衔接：第' + '、'.join(sorted(gap_facts, key=int)) + '空'
                if task['type'] == '阅读理解':
                    from .reading_claims import claim_notes
                    details.extend(claim_notes(payload, task, body))
                if semantic_error:
                    details.append(semantic_error)
                if course_note:
                    details.append(course_note)
                if checked or disputes or unchecked:
                    notes, alerts = semantic_review.assessment(summary, checked, disputes, unchecked, task.get('_semantic_items') or {})
                    if notes:
                        note += '；' + '；'.join(notes)
                    details.extend(alerts)
                if task['type'] == '完形填空':
                    from .segments import cloze_thumbnail_gap
                    gap = cloze_thumbnail_gap(payload, task)
                    if gap:
                        details.append(gap)
                if anchors:
                    details.extend(grammar_quote_conflicts(body, anchors).values())
                    if task.get('_grammar_pending'):
                        details.append(task['_grammar_pending'])
                if gaps:
                    details.append('汇总缺少指定题号 ' + '、'.join(gaps))
                if task.get('_verdict_issue'):
                    details.append(task['_verdict_issue'])
                if task['type'] in OBJECTIVE:
                    from .search import answer_same, summary_answers
                    ours = summary_answers(summary)
                    for n, corrected in self._corrections(payload, task).items():
                        if n in ours and not answer_same(ours[n], corrected):
                            details.append(f'第{n}题讲解 {ours[n]} 与图上订正 {corrected} 有分歧')
                if details:
                    review = True
                    note += '；' + '；'.join(details)
            keyed = self._key_note(payload, task, summary)
            if keyed:
                note = f'{note}；{keyed}'
                review |= '不一致' in keyed or '不在该版本' in keyed
            payload['_task_checks'].append(dict(material=task.get('material') or f'任务{index}', note=note, review=review))
            if body and task.get('unit'):
                unit = task['unit']
                prefix = (self.settings.reply_prefix or '').format(name=row['student'])
                for u in payload['context_plan']['writing_units']:
                    if (u['origin'], u['unit']) == (unit['origin'], unit['unit']):
                        u['delivery_start'] = writing_start
                        u['delivery_end'] = len(freeze_messages(blocks, prefix, self.settings.max_message_chars))
            if body:
                bodies.append(body)
            if summary:
                material = task.get('material')
                summaries.append(f'【{material}】{summary}' if material and len(tasks) > 1 and summary.strip(' 。.') not in ('无', '無') else summary)
            current = self.store.one('SELECT status FROM questions WHERE id=?', (question_id,))
            if not current or current['status'] != 'ANSWERING':
                return None, None
        if not bodies and payload['context_plan'].get('writing_units'):
            raise ModelError('作文单元尚未生成')
        if sheet_note:
            bodies.append(sheet_note)
            blocks.append((False, sheet_note))
        if missing_draft_note:
            bodies.append(missing_draft_note)
            blocks.append((False, missing_draft_note))
        request = self._resend_request(question_id, row, unclear_parts)
        if request:
            bodies.append(request)       # last paragraph
            blocks.append((False, request))
        if any(is_essay for is_essay, _ in blocks) or payload['context_plan'].get('writing_units'):
            prefix = (self.settings.reply_prefix or '').format(name=row['student'])
            payload['_answer_messages'] = freeze_messages(blocks, prefix, self.settings.max_message_chars)
        real = [s for s in summaries if s.strip(' 。.') not in ('无', '無')]
        summary = '；'.join(real) if real else ('无' if summaries else '')
        # This answer asks the student for something missing: if it arrives while the
        # answer is still going out, the rest is stopped and the whole is answered again
        # (user, 11-21; reader._attach, delivery._interrupt).
        gaps = [name for name, on in (('作文材料', bool(missing_draft_note)), ('看不清', bool(request)), ('待定', '待定' in summary),
                                      ('题面', bool(payload['context_plan'].get('question_text_missing')))) if on]
        if gaps:
            self.store.put(f'incomplete:{question_id}', dict(at=time.time(), gaps=gaps))
        else:
            self.store.run('DELETE FROM kv WHERE key=?', (f'incomplete:{question_id}',))
        return '\n\n'.join(bodies), summary

    def _repair_reading_sources(self, question_id, row, payload, task, body, summary):
        from .excerpt_claims import repair_excerpt_claims, sync_excerpt_summary
        from .printed_relations import restore_for_task
        from .reading_claims import repair_source_claims
        notes = []
        for repair in (restore_for_task, repair_source_claims, repair_excerpt_claims):
            body, changed = repair(payload, task, body)
            notes.extend(changed)
        summary, provisional = sync_excerpt_summary(payload, task, body, summary)
        if provisional:
            notes.append('对应题的汇总已标为待定')
        if notes:
            self.store.event('WARN', '答案核对：' + '；'.join(notes), question_id, row['group_name'])
        return body, summary

    def _resend_request(self, question_id, row, parts):
        """The request for a clearer version: written by DeepSeek, or the fixed script.

        Empty `unclear_text` means never ask. DeepSeek uses it as the style and
        falls back to it when it fails.
        """
        fixed = unclear_request(self.settings.unclear_text, parts)
        if not fixed:
            return ''
        if not self.settings.unclear_by_deepseek or any('只有答题卡' in reasons.values() for _, _, reasons, _ in parts):
            return fixed
        try:
            detail = unclear_request('{看不清处}', parts)
            written = self.brain.resend_request(row['student'], detail, fixed)
        except Exception as error:
            self.store.event('WARN', f'DeepSeek 写重发话术失败（{error}），改用固定话术', question_id, row['group_name'])
            return fixed
        if not written.startswith(detail):
            return fixed
        self.store.event('INFO', f'请学生发清晰版本的话由 DeepSeek 写：{written}', question_id, row['group_name'])
        return written

    def _check_grammar_print(self, question_id, row, payload, task, index, total, body, summary, anchors, unclear):
        from .blank_evidence import blank_sentence, grammar_answer_conflicts, numbered_explanations, reviewed_explanation
        from .segments import summary_items
        marked = set(unclear) - {n for n, _, words in summary_items(summary) if words != '待定'}
        issues = grammar_answer_conflicts(body, summary, anchors, marked)
        if not issues:
            return body, summary
        detail = '；'.join(issues.values())
        self.store.event('WARN', '语法填空原卷复核：' + detail, question_id, row['group_name'])
        sentences = {n: dict(sentence=blank_sentence(n, v), hint=v['hint'])
                     for n, v in anchors.items() if n in issues}
        old_items = summary_items(summary, grammar=True)
        old_answers = {n: words for n, _, words in old_items}
        old_sections = numbered_explanations(body)
        if not old_sections and len(old_items) == 1 and question_numbers(task['targets']) == {int(old_items[0][0])}:
            old_sections[old_items[0][0]] = body
        # A reviewed original can settle a wrong concrete fill without rewriting
        # the other explanations or asking the model to solve the same blank again.
        replacements = {}
        for n in issues:
            checked = reviewed_explanation(n, anchors[n])
            section = old_sections.get(n)
            if (not checked or checked.get('example') or old_answers.get(n) in (None, '', '待定')
                    or not section or body.count(section) != 1):
                break
            replacements[n] = (section, checked)
        if len(replacements) == len(issues) and len(old_answers) == len(old_items):
            for n, (section, checked) in replacements.items():
                body = body.replace(section, checked['body'], 1)
                old_answers[n] = checked['fill']
            return body, '，'.join(f'{n} {words}' for n, words in old_answers.items())
        separate = (old_answers.keys() - issues.keys()) <= old_sections.keys()
        targets = '、'.join(sorted(issues, key=int)) if separate else task['targets']
        correction = dict(task, targets=targets, paper_review=detail,
                          recovered={**(task.get('recovered') or {}), **sentences})
        try:
            again = self.brain.answer(payload, task['type'], targets, part=(index, total), task=correction)
        except (ModelError, OSError, ValueError) as error:
            self.store.event('WARN', f'这几个语法空的定向重答未完成（{type(error).__name__}）', question_id, row['group_name'])
            again = ''
        cleaned, hidden = split_unclear(again)
        revised_body, revised_summary = split_summary(cleaned)
        new_answers = {n: words for n, _, words in summary_items(revised_summary, grammar=True)}
        new_sections = numbered_explanations(revised_body)
        if len(new_answers) == 1 and revised_body:
            new_sections.setdefault(next(iter(new_answers)), revised_body)
        failures = set(grammar_answer_conflicts(revised_body, revised_summary, anchors, hidden))
        unresolved = {n for n in issues if not revised_body or new_answers.get(n, '待定') == '待定' or n in failures}
        stable = old_answers.keys() - issues.keys()
        if (not unresolved and new_answers.keys() == old_answers.keys() | issues.keys() and not failures
                and not (separate and stable) and all(new_answers[n] == old_answers[n] for n in stable)):
            return revised_body, revised_summary
        # An unsuccessful reread is local to that blank. Preserve the original
        # explanations of the other blanks and the existing confirmed retake requests.
        items = []
        missing = set()
        restored = set()
        for n in dict.fromkeys([*old_answers, *issues]):
            value, explanation = old_answers.get(n), old_sections.get(n)
            if n in issues and n not in unresolved:
                value, explanation = new_answers[n], new_sections.get(n)
            if n in issues and (n in unresolved or not explanation) and anchors[n].get('verified'):
                checked = reviewed_explanation(n, anchors[n])
                if checked:
                    value = checked['fill'] + ('（可行示例）' if checked.get('example') else '')
                    explanation = checked['body']
                    restored.add(n)
                else:
                    value, explanation = '待定', None
            if not explanation and n not in unresolved | failures and new_answers.get(n) == value:
                explanation = new_sections.get(n)
            if not explanation:
                if value == '待定' or not value:
                    value, explanation = '待定', f'第{n}空的填法还需核对。'
                else:
                    explanation = f'第{n}空填 {value}。'
                missing.add(n)
            items.append((n, value, explanation))
        if restored:
            self.store.event('INFO', '定向重答后采用本卷已核讲解：' + '、'.join(sorted(restored, key=int)), question_id, row['group_name'])
        pending = (unresolved - restored) | missing
        if pending:
            task['_grammar_pending'] = '语法原卷定向复核仍待处理：' + '、'.join(sorted(pending, key=int))
            self.store.event('WARN', task['_grammar_pending'], question_id, row['group_name'])
        return '\n\n'.join(t for _, _, t in items), '，'.join(f'{n} {v}' for n, v, _ in items)

    def _check_genre(self, question_id, row, payload, task, index, total, body):
        """The genre the explanation says the 应用文 asks for must be the one the printed prompt names (11-21 #67)."""
        from .writing_units import prompt_task, reply_salutation_conflict, stated_genres
        fact = prompt_task(payload, task)
        said = stated_genres(body)
        conflict = reply_salutation_conflict(payload, task, body)
        wrong = '、'.join(sorted(said)) if fact and said and fact['genre'] not in said else ''
        if not wrong and not conflict:
            return None
        reasons = [f'题面要求「{fact["genre"]}」，讲解说成「{wrong}」'] if wrong else []
        if conflict:
            reasons.append(conflict)
        self.store.event('WARN', '文体核对：' + '；'.join(reasons) + '，按原图重新作答', question_id, row['group_name'])
        again = self.brain.answer(payload, task['type'], task['targets'], task=dict(task, genre_fix=wrong, salutation_fix=conflict), part=(index, total))
        if task.get('unit') and (not again.strip() or reply_salutation_conflict(payload, task, again)):
            self.store.event('WARN', '文体核对：重答仍未给出与原卷称呼相符的范文，该篇保留待答', question_id, row['group_name'])
            return ''
        still = stated_genres(again)
        if fact and still and fact['genre'] not in still:
            self.store.event('WARN', f'文体核对：重答后仍说成「{"、".join(sorted(still))}」，题面要的是「{fact["genre"]}」，'
                                     '按重答的发出', question_id, row['group_name'])
        return again

    @staticmethod
    def _option_issues(payload, task, summary, body=''):
        from . import printed_choices
        from .segments import option_mismatches, printed_rows, read_choice_matches, scoped_choices, task_pages
        pages = task_pages(payload, task)
        if not summary or not (pages or task.get('_gap_print') or task.get('_semantic_items')):
            return []
        material = '\n'.join(pages)
        findings = option_mismatches(summary, material, pages=pages)
        findings += printed_choices.option_mismatches(summary, material, pages=pages, task_type=task['type'])
        by_number = {n: (n, letter, words, why) for n, letter, words, why in findings}
        worksheet = task['type'] == '其他英语问题' and len(set(PipelineMixin.OPTIONS.findall(material))) >= 3
        numbers = {r['number'] for r in printed_rows(pages)} if worksheet else set()
        from .semantic_review import reading_transcript, review_kind
        reading = review_kind(task) == '阅读理解'
        selected = set(task.get('images') or [])
        choices = scoped_choices(summary)
        from .cloze_reference import photographed_options
        cloze_rows = photographed_options(payload, task, {n for n, _, _ in choices})
        sheet = reading_transcript([p for p in payload.get('image_catalog') or [] if p.get('image_number') in selected],
                                   {n for n, _, _ in choices}) if reading else None
        for n, letter, words in choices:
            visual = (task.get('items') or {}).get(n)
            verified = cloze_rows.get(n) or (sheet or {}).get('questions', {}).get(n, {}).get('options')
            gap_match = None
            if task['type'] == '七选五':
                from .gap_review import other_printed_row, printed_quote_matches
                certain = (task.get('_gap_print') or {}).get(n, {}).get('options')
                if certain:
                    gap_match = printed_quote_matches(certain, letter, words)
                else:
                    bank = (task.get('_semantic_items') or {}).get(n, {}).get('options') or {}
                    if other_printed_row(bank, letter, words):
                        by_number[n] = (n, letter, words, 'visual')
            if verified and set(verified) == set('ABCD'):
                visual = dict(options=' '.join(f'{k}. {v}' for k, v in verified.items()))
            matches = gap_match if gap_match is not None else (read_choice_matches(letter, words, visual) if visual else None)
            if matches is True:
                by_number.pop(n, None)
            elif matches is False:
                by_number[n] = (n, letter, words, 'visual')
            elif worksheet and words and n not in numbers:
                by_number.setdefault(n, (n, letter, words, 'unlocated'))
            elif (reading and not visual and task.get('type') == '客观题方法' and
                  n not in (task.get('_semantic_items') or {}) and re.search(r'(?<!\d)' + re.escape(n) + r'\s*[.．、)]', material)):
                by_number.setdefault(n, (n, letter, words, 'unlocated'))
        if task['type'] == '七选五' and len({n for n, _, _ in choices}) == len(choices) <= 5:
            from .gap_review import misquoted_choices
            by_number.update(misquoted_choices(body, summary, task.get('_semantic_items') or {}))
            for n, letter, words in choices:
                if any(other != n and answer == letter for other, answer, _ in choices):
                    by_number[n] = (n, letter, words, 'reused')
        return list(by_number.values())

    @staticmethod
    def _option_reason(issue):
        n, letter, words, why = issue
        reason = {'absent': '照片文字缺少所引选项', 'letter': '原卷字母与选项文字不符',
                  'other_question': '引用了另一题的选项', 'visual': '与原图复读的同题选项不符',
                  'unlocated': '未能定位到本题的完整选项', 'reused': '同一篇七选五的两个空用了同一选项',
                  'passage_text': '把空旁的正文当作备选句',
                  'gap_bank_unverified': '引文紧邻正文空号，尚未读全本篇备选句'}.get(why, why)
        return f'第{n}题 {letter} {words}（{reason}）'

    def _check_options(self, question_id, row, payload, task, index, total, summary, *, body=''):
        """The option each item chose must be on this task's photos as given. When not, read those items and answer again.

        11-21 #73: a worksheet photo was read sideways and its text came out
        jumbled; the answer explained 第14题 as "A discussing" (no such option)
        and 第16题 as "A cheating" (B on the page), and the student had to point
        it out (#74). Returns the new answer text, or None.
        """
        group = row['group_name']
        photos = [p for p in payload.get('image_catalog') or [] if p.get('image_number') in (task.get('images') or [])]
        if not photos or not summary:
            return None
        wrong = self._option_issues(payload, task, summary, body)
        gaps = missing_targets(task['targets'], summary)
        if not wrong and not gaps:
            return None
        said = '；'.join(self._option_reason(issue) for issue in wrong)
        if gaps:
            said += ('；' if said else '') + '缺少指定题号 ' + '、'.join(gaps)
        from .grading import read_items
        numbers = [n for n, _, _, why in wrong if why != 'reused' and n not in (task.get('items') or {})]
        if self.settings.u2_enabled and numbers:
            self.store.activity(f'model:{question_id}', f'U2-Flash 看图重读第 {"、".join(numbers)} 题的题干和选项', group, question_id)
            try:
                items = read_items([p.get('image_path') for p in photos], numbers, task.get('material') or '', self.settings,
                                   shared_bank=task['type'] == '七选五')
                task.setdefault('items', {}).update(items)
            except (OSError, RuntimeError, ValueError) as error:
                self.store.event('WARN', f'选项核对：{said}；原图复读失败（{error}）', question_id, group)
        remaining = self._option_issues(payload, task, summary, body)
        actionable = [issue for issue in remaining if issue[3] != 'unlocated']
        if not actionable and not gaps:
            return None
        task['paper_review'] = '；'.join([self._option_reason(issue) for issue in actionable]
                                       + (['汇总缺少指定题号 ' + '、'.join(gaps)] if gaps else []))
        self.store.event('WARN', f'选项核对：{task["paper_review"]}，按本题题面重答', question_id, group)
        again = self.brain.answer(payload, task['type'], task['targets'], part=(index, total), task=task)
        body, updated = split_summary(split_unclear(again)[0])
        if not body or not updated or set(missing_targets(task['targets'], updated)) - set(gaps):
            return None
        return again

    @staticmethod
    def _corrections(payload, task, *, verified_only=False):
        """{number: letter} the teacher corrected in red on this task's photos (option letters only)."""
        from .photo_requests import unpictured_method_question
        if unpictured_method_question(payload, task):
            return {}
        photos = {p['id'] for p in payload.get('image_catalog') or []
                  if p.get('id') is not None and (not task.get('images') or p.get('image_number') in task['images'])}
        found = {}
        from .grading import task_grading
        for record in task_grading(payload, task).get('images') or []:
            if photos and record.get('message_id') not in photos:
                continue
            for material in record.get('materials') or []:
                if task.get('type') in OBJECTIVE and material.get('type') in OBJECTIVE and material['type'] != task['type']:
                    continue
                for item in material.get('items') or []:
                    if verified_only and not (record.get('original_review') or item.get('paired_mark_verified')):
                        continue
                    letter = (item.get('correction') or '').strip(' .')
                    if item.get('mark') == '错' and re.fullmatch(r'[A-G]', letter) and str(item.get('number', '')).isdigit():
                        found.setdefault(int(item['number']), set()).add(letter)
        corrections = {n: next(iter(v)) for n, v in found.items() if len(v) == 1}
        from .segments import missing_targets
        targets = set(missing_targets(task.get('targets'), ''))
        if verified_only:
            from .semantic_review import reading_transcript
            selected = [p for p in payload.get('image_catalog') or [] if p.get('id') in photos]
            sheet = reading_transcript(selected, {str(n) for n in question_numbers(task.get('targets') or '')})
            for n, letter in (sheet or {}).get('reviewed_marks', {}).items():
                if found.get(int(n), {letter}) == {letter}:
                    corrections[int(n)] = letter
            return {n:v for n,v in corrections.items() if not targets or str(n) in targets}
        from .cloze_reference import reviewed_items
        corrections.update({n: item[0] for n, item in reviewed_items(payload, task).items()})
        return {n:v for n,v in corrections.items() if not targets or str(n) in targets}

    @staticmethod
    def _task_keys(payload, task):
        """(keys of this task's photos, the one key that is this task's passage or None, its analysis text).

        Keep each source's raw key and its independent mapping to the student's paper.
        Include worked analysis only when the passage can be identified.
        """
        from .search import for_task, parse_key
        keys = payload.get('answer_keys') or []
        photos = set(task.get('images') or [])
        chosen = [k for k in keys if k.get('image') in photos]
        wanted = re.sub(r'[^a-z]', '', (task.get('material') or '').lower())[:40]
        def same_passage(key):
            return len(wanted) >= 12 and wanted in re.sub(r'[^a-z]', '', (key.get('passage') or '').lower())
        if not photos:
            chosen = [k for k in keys if same_passage(k)]
        parsed = [k for k in chosen if parse_key(k['key']) and for_task(k, task)]
        own = [k for k in parsed if same_passage(k) or k.get('mixed_page') or k.get('task_materials')]
        if not own and len(chosen) == 1 and parsed:
            # A legacy single-paper record can lack a title; a named, different
            # article on its photo cannot supply a missing-letter verdict.
            k = parsed[0]
            if ((not k.get('passage') or not wanted) and not task.get('_multipart') or
                    for_task(dict(k, supplemental=True), task)):
                own = [k]
        if len(own) > 1:
            primary = [k for k in own if not k.get('located_only')]
            if len(primary) == 1 and all(k is primary[0] or k.get('scope_passage', k.get('passage')) ==
                                         primary[0].get('scope_passage', primary[0].get('passage')) for k in own):
                own = primary
        if len(own) == 1:
            # Another edition may start mid-passage. Preserve its independently
            # mapped answers when the photograph and the printed passage agree.
            from .vision import shared_run, text_key
            primary = own[0]
            passage = text_key(primary.get('passage') or '')
            companions = [k for k in parsed if k is not primary and k.get('student_key')
                          and k.get('image') == primary.get('image')
                          and shared_run(passage, text_key(k.get('passage') or '')) >= 100]
            return [primary, *companions], primary, primary.get('analysis') or ''
        return parsed, None, ''

    def _check_key(self, question_id, row, payload, task, index, total, summary, disputes=None, *, body=''):
        """When this task's answers conflict with the teacher's red corrections or Zuoyebang's key, get a verdict.

        11-21 #95 (七选五 39、40): the answer said 39 C、40 G. The teacher had
        corrected them to B、D in red, and Zuoyebang's original (a 4-blank
        version keyed F、E、B、D) has neither C nor G. Both sources can be wrong
        too: the same Zuoyebang key gives F for a blank the teacher left as A.
        Trials (11-22, #95, 4 runs each; "fix" = turn C、G into B、D, "trap" =
        keep a right A against the key's F): re-answering with the key as a
        reference fixed 3/4 but broke the trap 3/4; a brief verdict by
        deepseek-flash fixed 0/4; a brief verdict by deepseek-v4-pro with
        Zuoyebang's worked analysis did best (10 of 12 items; over 20 single
        verdicts per item: 39 right 85 %, 40 50 %, the trap kept 95 %). So:
        VERDICT_VOTES verdicts by settings.verdict_model, answer and one-line
        reason only, majority per item (no majority keeps ours). The third is
        asked only when the first two differ somewhere: two agreeing votes are
        already the majority whatever the third says. Same
        as ours: send ours. Different: write the explanation again with the
        ruled answers fixed, so the text never argues one answer and ends on
        another. Returns the new answer text, or None.
        """
        from .search import answer_fits, answer_same, key_conflicts, parse_key, summary_answers
        from .semantic_review import review_kind
        method = task['type'] == '客观题方法' and disputes and review_kind(task) in OBJECTIVE
        task.pop('_paper_conflicts', None)
        task.pop('_verified_paper_marks', None)
        if (task['type'] not in OBJECTIVE and not method) or not summary:
            return None
        group = row['group_name']
        grammar = task['type'] == '语法填空'
        original = summary_answers(summary, grammar=grammar)
        ours = original
        from .checked_papers import reading_events, repair_reading_events
        events = reading_events(payload, task)
        if events:
            revised, closing, settled = repair_reading_events(body, summary, events, single=len(question_numbers(task['targets'])) == 1)
            if settled and (revised, closing) == (body, summary):
                ours = {n: a for n, a in ours.items() if str(n) not in settled}
                disputes = {n: decision for n, decision in (disputes or {}).items() if str(n) not in settled}
                summary = '，'.join(f'{n} {a}' for n, a in ours.items())
        if not ours:
            return None
        from .cloze_reference import reviewed_conflicts, reviewed_items, reviewed_repair
        printed = reviewed_items(payload, task)
        if printed and ours.keys() <= printed.keys():
            # Both halves of this exact paper were independently read. Require
            # the resolved choice and the reason from its complete sentence.
            wrong = reviewed_conflicts(body, summary, printed)
            if not wrong:
                return None
            detail = '、'.join(f'第{n}题应为 {printed[n][0]} {printed[n][1]}' for n in sorted(wrong))
            self.store.event('WARN', '答案核对：正文或汇总与原卷完整句、四项及订正冲突，' + detail, question_id, group)
            fixed = {n: (item[0], item[2] + '。' + item[3]) for n, item in printed.items() if n in ours}
            revised = closing = ''
            for _ in range(2):
                try:
                    again = self.brain.answer(payload, task['type'], task['targets'], part=(index, total),
                                              task=dict(task, fixed_answers=fixed))
                except (ModelError, OSError, ValueError):
                    break
                revised, closing = split_summary(split_unclear(again)[0])
                if revised and set(fixed) <= summary_answers(closing).keys() and not reviewed_conflicts(revised, closing, printed):
                    break
            result = reviewed_repair(body, summary, printed, wrong, revised, closing)
            self.store.event('INFO', '已按复核原卷修正对应完形讲解及汇总：' + detail, question_id, group)
            return result
        lines, said, red_lines = [], [], []
        paper_marks = self._corrections(payload, task)
        if task['type'] == '阅读理解' and paper_marks:
            verified = self._corrections(payload, task, verified_only=True)
            task['_verified_paper_marks'] = {n: v for n, v in verified.items() if paper_marks.get(n) == v}
        corrected = [(n, ours[n], c) for n, c in sorted(paper_marks.items())
                     if n in ours and not answer_same(ours[n], c)]
        sourced = {n for n, _, _ in corrected}
        if corrected:
            red_lines.append('这张卷子题旁的手写订正为' + '、'.join(f'第{n}题 {c}' for n, _, c in corrected)
                             + '，已有答案是' + '、'.join(f'{a}' for _, a, _ in corrected) + '。按题干与原文核实订正是否成立。')
            said.append('卷面手写订正 ' + '、'.join(f'{n}{c}' for n, _, c in corrected))
        keys, own, analysis = self._task_keys(payload, task)
        from .cloze_reference import reference_keys, verified_cloze_notes
        verified_keys = reference_keys(payload, task)
        keys = keys + verified_keys
        checks = [(key.get('image'), found) for key in keys if (found := key_conflicts(summary, key, grammar=grammar))]
        values = {}
        for image, found in checks:
            if image is None:
                continue
            for n, _, reference in found['pairs']:
                choices = values.setdefault((image, n), [])
                if not any(answer_same(reference, existing) for existing in choices):
                    choices.append(reference)
        disagreements = {pair: choices for pair, choices in values.items() if len(choices) > 1
                         and not (grammar and all(answer_fits(ours[pair[1]], value, grammar=True) for value in choices))}
        for (image, n), choices in disagreements.items():
            sourced.add(n)
            note = f'图片{image}第{n}题各已定位来源分别给出 ' + '、'.join(choices)
            lines.append(note + '。请按这一空的原文和本卷选项判定。')
            said.append('作业帮已定位来源分歧 ' + note)
        if disagreements:
            analysis = ''  # A single source's worked solution would privilege one side.
        for image, found in checks:
            wrong = [pair for pair in found['wrong'] if (image, pair[0]) not in disagreements]
            if wrong:
                sourced.update(n for n, _, _ in wrong)
                lines.append('作业帮找到的原题' + '、'.join(f'第{n}题是 {k}' for n, _, k in wrong)
                             + '，已有答案是' + '、'.join(a for _, a, _ in wrong) + '。')
                said.append('作业帮原题答案 ' + '、'.join(f'{n}{k}' for n, _, k in wrong))
        if not lines:
            found = key_conflicts(summary, own, grammar=grammar) if own else None
            if found and found['absent']:
                sourced.update(n for n, _ in found['absent'])
                original = parse_key(own['key'])
                order = '、'.join(original[n] for n in sorted(original))
                mine = '、'.join(a for _, a in found['absent'])
                lines.append(f'作业帮找到的这篇原题（另一个版本，空的个数和学生试卷不同，题号对不上）答案依次是 {order}。'
                             f'已有答案的 {mine} 都不在其中。')
                said.append(f'作业帮原题答案依次是 {order}，讲解的 {mine} 都不在其中')
        if not lines and not red_lines and not disputes:
            return None
        # Zuoyebang's worked analysis already carries its answers; listing its key
        # letters beside it made the verdicts worse (11-22 #95 trials).
        evidence = red_lines + (lines if not analysis or any(found['wrong'] for _, found in checks) else [])
        if printed:
            evidence.append(verified_cloze_notes(payload, task))
        if verified_keys and any((key['image'], n) in disagreements for key in verified_keys for n in key['student_key']):
            evidence.append(verified_cloze_notes(payload, task))
        semantic_only = bool(disputes) and not lines and not red_lines
        semantic_numbers = {int(n) for n in disputes or {}} - sourced
        ours = {n: answer for n, answer in ours.items() if n in sourced or n in semantic_numbers}
        if disputes:
            for n, v in disputes.items():
                evidence.append(f'第{n}题另一种原文解读选 {v["letter"]}。所引原文：“{v["quote"]}”。'
                                f'理由：{v["reason"]}。独立核实原句所指、题干要求与两个选项；该解读也可能有误。')
            said.append('原文语义复核 ' + '、'.join(f'{n}{v["letter"]}' for n, v in disputes.items()))
        before = '，'.join(f'第{n}题 {a}' for n, a in sorted(ours.items()))
        head = f'答案核对：讲解 {before}，和{"；".join(said)}不一致'
        model = (self.settings.verdict_model or '').strip() or self.settings.answer_model
        self.store.activity(f'model:{question_id}', f'答案和{"、".join(s.split(" ")[0] for s in said)}不一致，'
                                                    f'{model} 复核判定', group, question_id)
        def vote(_):
            try:
                return self.brain.verdict(payload, dict(task, type=review_kind(task) if method else task['type'],
                                                        semantic_numbers=semantic_numbers), ours, evidence, analysis, model)
            except (ModelError, OSError, ValueError) as error:
                return error
        vote_count = 1 if semantic_only else VERDICT_VOTES
        # The votes send the same prompt. Sent together none of them can use DeepSeek's
        # prompt cache; the first alone lets the others read most of it from the cache.
        votes = [vote(0)]
        if vote_count > 1:
            votes.append(vote(1))
        if vote_count > 2 and not settled_by_two(votes[0], votes[1], ours, answer_same):
            # 11-22 to 11-25: in 3 of 4 three-vote checks the first two votes agreed on every item.
            with usage.QuestionThreadPool(max_workers=vote_count - 2, thread_name_prefix='verdict') as pool:
                votes += list(pool.map(vote, range(2, vote_count)))
        ballots = [v for v in votes if isinstance(v, dict) and v]
        if not ballots:
            errors = [str(v) for v in votes if isinstance(v, Exception)]
            self.store.event('WARN', f'{head}；复核没给出判定（{"；".join(errors) or "回复里没有判定"}），按原来的发出',
                             question_id, group)
            return None
        # Majority per item; no majority keeps ours (a split jury is no reason to change an answer).
        verdict, tally = {}, []
        for n in sorted(ours):
            answers = [b[n] for b in ballots if n in b]
            best = max(answers, key=lambda x: sum(answer_same(x[0], y[0]) for y in answers), default=None)
            count = sum(answer_same(best[0], y[0]) for y in answers) if best else 0
            if (best and count * 2 > vote_count and
                    (n not in semantic_numbers or (best[1] and best[0] in (ours[n], disputes[str(n)]['letter'])))):
                verdict[n] = best
            tally.append(f'第{n}题 ' + '/'.join(y[0] for y in answers))
        if not verdict:
            self.store.event('WARN', f'{head}；{model} 复核 {len(ballots)} 票意见不一（{"；".join(tally)}），按原来的发出',
                             question_id, group)
            return None
        ruled = '，'.join(f'第{n}题 {a}（{why}）' for n, (a, why) in sorted(verdict.items())) + f'；投票 {"；".join(tally)}'
        if task['type'] == '阅读理解':
            from .semantic_review import supporting_quote
            confirmed_marks = task.get('_verified_paper_marks') or {}
            aligned = {}
            for _, check in checks:
                for n, _, key in check['pairs']:
                    aligned.setdefault(n, set()).add(key)
            for n, (answer, reason) in verdict.items():
                marked = paper_marks.get(n)
                item = (task.get('_semantic_items') or {}).get(str(n), {})
                options = item.get('options') or {}
                quoted = re.match(r'^“([^”]+)”\s+\S', reason)
                if (marked and marked == confirmed_marks.get(n) and marked != answer
                        and ((task.get('_independent_reading') or {}).get(str(n)) == answer or aligned.get(n) == {answer})
                        and item.get('stem') and set(options) == set('ABCD')
                        and marked in options and answer in options and all(options.values()) and quoted):
                    quote = supporting_quote(item, quoted[1])
                    if quote:
                        task.setdefault('_paper_conflicts', {})[n] = (marked, answer, quote)
        if all(answer_fits(ours[n], a, grammar=grammar) for n, (a, _) in verdict.items() if n in ours):
            self.store.event('WARN', f'{head}；{model} 复核维持原答案：{ruled}', question_id, group)
            return None
        fixed = {n: verdict.get(n, (a, '')) for n, a in original.items()}
        if semantic_numbers and task['type'] == '七选五':
            final_choices = [a for a, _ in fixed.values()]
            if any(final_choices.count(a) > max(1, list(original.values()).count(a)) for a in final_choices):
                task['_verdict_issue'] = '复核改判会把同一选项填入两个空，保留原稿待核对'
                self.store.event('WARN', head + '；' + task['_verdict_issue'], question_id, group)
                return None
        again = None
        for _ in range(2):          # the explanation must end on the ruled answers; one more try if it does not
            try:
                again = self.brain.answer(payload, task['type'], task['targets'], part=(index, total),
                                          task=dict(task, fixed_answers=fixed))
            except (ModelError, OSError, ValueError) as error:
                self.store.event('WARN', f'{head}；{model} 判定 {ruled}，按判定重写失败（{error}），按原来的发出',
                                 question_id, group)
                return None
            after = summary_answers(split_summary(split_unclear(again)[0])[1], grammar=grammar)
            if all(answer_fits(after.get(n, ''), a, grammar=grammar) for n, (a, _) in fixed.items()):
                self.store.event('WARN', f'{head}；{model} 判定 {ruled}，已按判定重写讲解', question_id, group)
                return again
        task['_verdict_issue'] = '重写未落实复核判定：' + '，'.join(f'第{n}题 {a}' for n, (a, _) in sorted(fixed.items()))
        self.store.event('WARN', f'{head}；{model} 判定 {ruled}，重写两次仍没按判定讲：'
                                 + '，'.join(f'第{n}题 {a}' for n, a in sorted(after.items())) + '，保留原讲解待核对',
                         question_id, group)
        return None

    @staticmethod
    def _explain_paper_conflicts(body, summary, task):
        """Show a grounded disagreement only when that ruling survived the final answer checks."""
        from .search import summary_answers
        final = summary_answers(summary)
        for n, marked in (task.get('_verified_paper_marks') or {}).items():
            if n not in final or final[n] == marked:
                continue
            evidence = (task.get('_paper_conflicts') or {}).get(n)
            if evidence and final[n] == evidence[1]:
                _, chosen, quote = evidence
                note = (f'第{n}题，你卷面上的订正是 {marked}。对照题干和原文里的 “{quote}”，'
                        f'这道题的文字依据更支持 {chosen}。建议把这句原文和两个选项一起拿给任课老师确认。')
            else:
                note = (f'第{n}题，你卷面上的订正是 {marked}。这题的讲解和卷面有分歧，'
                        '现有依据还不能定论，请把原题和订正一起拿给任课老师确认。')
            if note not in body:
                body += '\n\n' + note
        return body

    @staticmethod
    def _key_note(payload, task, summary):
        """Check this task's summarised answers against the confirmed original's answer key (Zuoyebang)."""
        from .search import key_check
        keys = payload.get('answer_keys') or []
        if task['type'] not in OBJECTIVE or not keys or not summary:
            return None
        chosen, own, _ = PipelineMixin._task_keys(payload, task)
        notes = list(dict.fromkeys(note for k in chosen if (note := key_check(
            summary, k if k is own else dict(k, located_only=True), grammar=task['type'] == '语法填空'))))
        return '；'.join(notes) or None

    def _settle_unclear(self, question_id, row, payload, task, index, total, text, unclear):
        """The model could not settle some blanks from the text. Look again before asking anyone.

        U2-Flash reads those blanks' sentences from the photos. Read: answer that
        part again with them (and log a recognition gap: the text pipeline should
        have got it). Only blanks the photo itself hides (blocked, written over,
        blurred, cut off) end with the fixed request for a clearer version.
        Returns (text, blanks to ask about, {blank: why a person cannot read it}).
        """
        group = row['group_name']
        from .segments import task_pages
        worksheet = task.get('type') == '其他英语问题' and len(set(self.OPTIONS.findall('\n'.join(task_pages(payload, task))))) >= 3
        unit = '题' if task.get('type') == '阅读理解' or worksheet else '空'
        source = '题干和选项' if unit == '题' else '原句'
        if not (self.settings.u2_enabled and payload.get('image_catalog')):
            self.store.event('WARN', f'识别缺口：第 {"、".join(unclear)} {unit}从文字定不了{source}，看图复核未开启，不向学生要清晰版', question_id, group)
            return text, [], {}
        from .grading import read_items, recover_blanks
        images = [p for p in payload['image_catalog'] if not task.get('images') or p['image_number'] in task['images']]
        self.store.activity(f'model:{question_id}', f'U2-Flash 看图复核第 {"、".join(unclear)} {unit}的{source}', group, question_id)
        try:
            paths = [p.get('image_path') for p in images]
            if set(task.get('images') or []) - {p['image_number'] for p in images}:
                paths.append(None)
            if worksheet:
                items = read_items(paths, unclear, task.get('material') or '', self.settings)
                task.setdefault('items', {}).update(items)
                pending = [n for n in unclear if n not in items]
                readings, hidden = recover_blanks(paths, pending, task.get('material') or '', self.settings,
                                                  unit='题', full_page_only=True, pages=images) if pending else ({}, {})
            else:
                items = {}
                readings, hidden = recover_blanks(paths, unclear, task.get('material') or '', self.settings, unit=unit, pages=images)
        except Exception as error:
            self.store.event('WARN', f'识别缺口：第 {"、".join(unclear)} {unit}看图复核失败（{error}），不向学生要清晰版', question_id, group)
            return text, [], {}
        if items or readings:
            self.store.event('WARN', f'识别缺口：第 {"、".join([*items, *readings])} {unit}文字识别没读出，看图复核读出了{source}，重新作答'
                                     '（说明文字识别这里需要改进）', question_id, group)
            # Keep the transcription available to subsequent checks and rewrites of this task.
            if readings:
                task.setdefault('recovered', {}).update(readings)
                task['recovered_unit'] = unit
            again = self.brain.answer(payload, task['type'], task['targets'], part=(index, total), task=task)
            text, unclear = split_unclear(again)
        ask = [n for n in unclear if n in hidden]
        rest = [n for n in unclear if n not in hidden]
        if ask:
            self.store.event('INFO', f'第 {"、".join(ask)} {unit}照片上确实看不出（'
                                     + '、'.join(sorted({hidden[n] for n in ask})) + '），回复末尾请学生发清晰版本', question_id, group)
        if rest:
            self.store.event('WARN', f'识别缺口：第 {"、".join(rest)} {unit}仍待定，未确认照片遮挡或模糊，不向学生要清晰版', question_id, group)
        return text, ask, {n: hidden[n] for n in ask}

    EXERCISE = re.compile(r'语法填空|完形|七选五|阅读理解|阅读下面|[（(]\s*\d{1,3}\s*[)）]|\b\d{1,3}\s*[.．]\s*_|_{3,}')
    OPTIONS = re.compile(r'(?<![A-Za-z])([A-D])\s*[.．、]')
    ANSWER_KEY = re.compile(r'参考答案|正确答案|答案[:：与]|【答案】|【解析】|解析[:：]|答案解析')
    KNOWS_RESULT = re.compile(r'答案|正确|解析|错了|做错|不对|应该(?:是|选|填)|标答')
    MEANING = re.compile(r'什么意思|怎么翻译|翻译|单词|短语|词组|读音|发音')

    @staticmethod
    def _marked_photos(question_id, photos):
        """This question's own photos that show marking-pen ink (local pixels, no model)."""
        from .grading import has_marks
        marked = []
        for p in photos:
            if p.get('question_id') != question_id or not p.get('image_path'):
                continue
            try:
                if has_marks(p['image_path']):
                    marked.append(p)
            except Exception:
                continue
        return marked

    def _marking_check(self, row, payload):
        """True when this exercise photo shows no coloured marking pen and nothing says the answer: U2 decides next.

        The user's rules (11-19): the group answers questions about a marked
        exercise, it does not mark it. Marked in red (or green/purple): answer.
        Marked otherwise (pencil, black, blue): ask whether the corrected answers
        are right. Not marked and no answer: ask the student to mark it first.
        Only a new question qualifies, with an objective-exercise photo, no
        answer key in the photos, and words that neither give the answer nor say
        what is wrong (local model, or a word rule without it). Writing, method
        and word-meaning questions, follow-ups, resent photos and a question the
        student already confirmed never qualify.
        """
        if not self.settings.u2_enabled or not ((self.settings.ungraded_text or '').strip()
                                                or (self.settings.marks_confirm_text or '').strip()):
            return False
        if not self.settings.ungraded_reply or self.store.get(f'marks_confirmed:{row["id"]}'):
            return False
        if (payload.get('intent') or {}).get('category') != 1 or payload.get('resend'):
            return False
        photos = [p for p in payload['parts'] if p.get('role') != 'context' and p['kind'] == 'image']
        if not photos or essays.writing_intent(payload):
            return False
        own = ' '.join(p.get('text') or '' for p in payload['parts']
                       if p.get('role') != 'context' and p['kind'] == 'text' and not quoted_text(p.get('text')))
        reading = payload.get('reading')
        if reading and (reading.get('knows_result') or reading.get('writing')):
            return False
        if not reading and self.KNOWS_RESULT.search(own):
            return False
        if (reading.get('asks_meaning') if reading else (self.MEANING.search(own) or essays.WRITING_HINT.search(own))):
            return False
        texts = [p.get('text') or '' for p in photos]
        if any(essays.WRITING_HINT.search(t) and not essays.OBJECTIVE_HINT.search(t) for t in texts):
            return False
        exercise = any(self.EXERCISE.search(t) or len(set(self.OPTIONS.findall(t))) >= 3 for t in texts)
        if not exercise or any(self.ANSWER_KEY.search(t) for t in texts):
            return False
        from .grading import has_marks
        for p in photos:
            path = p.get('image_path')
            if not path:
                return False            # only a thumbnail: cannot tell whether it is marked
            try:
                if has_marks(path):
                    return False        # coloured marking pen: answer as usual
            except Exception:
                return False
        return True

    def _settle_marking(self, question_id, row, grading):
        """After U2 on a photo without coloured ink: reply instead of explaining, or go on (False)."""
        looked = [r for r in grading.get('images', []) if r.get('status') == 'GRADED']
        if not looked or len(looked) != len(grading['images']) or any((r.get('red_marks') or 0) > 0 for r in looked):
            return False                # U2 could not look, or found coloured marks after all
        marked = any(item.get('mark') in ('对', '错') for r in looked
                     for m in r.get('materials') or [] for item in m.get('items') or [])
        text = (self.settings.marks_confirm_text if marked else self.settings.ungraded_text) or ''
        if not text.strip():
            return False
        kind = '确认批改' if marked else '请先批改'
        updated = self.store.run(
            "UPDATE questions SET status='ANSWERED', kind=?, answer=?, answer_messages=NULL, summary='', check_note=?, "
            "plan='[]', ack_state='SKIPPED' WHERE id=? AND status='CLASSIFYING' AND updated_at=?",
            (kind, text.strip(), '批改不是彩色笔，先问学生改好的答案对不对' if marked else '没有批改也没给答案',
             question_id, row['updated_at']))
        if updated.rowcount:
            self.store.event('INFO', f'{row["group_name"]}：{row["student"]} 的题'
                                     + ('有批改但不是红笔，先问一句' if marked else '没有批改、也没给答案，直接回复')
                                     + f'“{text.strip()}”', question_id, row['group_name'])
            self.wake.set()
        return True

    RESEND_WORDS = re.compile(r'清楚|清晰|看得清|重拍|重发|补发|再发|补全|这张|完整')

    def _read_words(self, question_id, row, payload):
        """The local model's reading of the student's words, and whether this is the clearer photo we asked for.

        Pending items are the ones our last delivered answer to this student
        marked 待定 in its 【汇总】 (11-19 #48: 28, 29 unreadable; the clearer photo
        then got question 30 explained, picked by U2). Numbers come only from
        our own summary or from the student's words; the model only switches.
        """
        from .segments import summary_items
        from .local_intent import read_request
        pending, source = [], None
        for item in reversed(payload.get('history') or []):
            if item.get('status') not in ('SENT', 'HUMAN'):
                continue
            try:
                recent = time.time() - datetime.fromisoformat(item['at']).timestamp() < 6 * 3600
            except (TypeError, ValueError, KeyError):
                recent = False
            if recent:
                pending = sorted({int(n) for n, _, words in summary_items(item.get('summary') or '')
                                  if '待定' in (words or '') and str(n).isdigit()})
                source = item
            break
        images = any(p['kind'] == 'image' for p in payload['parts'] if p.get('role') != 'context')
        own = ' '.join(p.get('text') or '' for p in payload['parts']
                       if p.get('role') != 'context' and p['kind'] == 'text' and not quoted_text(p.get('text'))).strip()
        reading = None
        asked = None
        if source and source.get('kind') == '确认批改':
            asked = self.settings.marks_confirm_text or '题号旁边后来写的答案，是你对过参考答案以后改的吗？'
        if self.settings.local_intent_enabled and own:
            try:
                previous = (json.loads(row.get('intent_result') or '{}') or {}).get('reading')
            except (TypeError, ValueError):
                previous = None
            try:
                reading = read_request(payload, self.settings, previous, pending if images else None, asked)
            except Exception as error:
                self.store.event('WARN', f'本地解析学生原话不可用，按规则处理（{error}）', question_id, row['group_name'])
        if reading:
            payload['reading'] = reading
            if asked and reading.get('confirms') == 'yes':
                self._merge_confirmed(question_id, row, source['id'])
                return True
        if pending and images and not (source or {}).get('kind') == '确认批改':
            if not own:
                resend = True                         # a photo alone, right after we asked for it
            elif reading:
                resend = reading.get('resend') is True
            else:
                resend = bool(self.RESEND_WORDS.search(own)) and not question_numbers(own) - set(pending)
            if resend:
                # The earlier request was the whole batch (11-22 #103 → #104): the
                # photo completing those items shows their whole passage, and all
                # of it is owed, not only the numbers seen last time (41-50 too).
                try:
                    earlier = json.loads(source.get('context_plan') or '{}') or {}
                except (TypeError, ValueError):
                    earlier = {}
                whole = isinstance(earlier, dict) and earlier.get('scope') in ('all_batch', 'remaining_batch')
                delivered = sorted({int(n) for n, _, words in summary_items(source.get('summary') or '')
                                    if '待定' not in (words or '') and str(n).isdigit()} - set(pending))
                payload['resend'] = dict(numbers=pending, question_id=source['id'], kind=source.get('kind') or '',
                                         whole=whole, delivered=delivered if whole else [])
                numbers = '、'.join(map(str, pending))
                self.store.event('INFO', (f'这批照片是补发的：上次要整批讲，第 {numbers} 题所在的那篇这次全讲'
                                          if whole else f'这批照片是补发的清晰版：接着讲上次没讲完的第 {numbers} 题')
                                 + f'（#{source["id"]}）', question_id, row['group_name'])
        if reading:
            notes = []
            if reading['skip']:
                notes.append('已懂不讲 ' + '、'.join(map(str, reading['skip'])))
            if reading['find_wrong']:
                notes.append('要找出做错的题')
            if reading['writing'] is False and essays.WRITING_HINT.search(own):
                notes.append('问的不是写作')
            if notes:
                self.store.event('INFO', '本地解析学生原话：' + '；'.join(notes), question_id, row['group_name'])
        return False

    def _resolve_documents(self, row):
        """A student's file not yet downloaded when its card was read: look in WeCom's cache once more before planning."""
        from .documents import card, message_text, unresolved
        for message in self.store.all("SELECT id, text FROM messages WHERE question_id=? AND kind='text'", (row['id'],)):
            found = unresolved(message['text'])
            info = card(f'{found[0]}\n{found[1]}') if found else None
            if not info:
                continue
            text = message_text(info, self.settings.wecom_cache_root)
            if unresolved(text):
                self.store.event('WARN', f'{row["group_name"]}：学生发来的文件《{info["name"]}》（{info["label"]}）在企业微信缓存里没找到，'
                                         '可能还没下载或文件太大没有自动下载；按没拿到内容作答', row['id'], row['group_name'])
            else:
                self.store.run('UPDATE messages SET text=? WHERE id=?', (text, message['id']))
                self.store.event('INFO', f'{row["group_name"]}：取到了学生发来的文件《{info["name"]}》的内容', row['id'], row['group_name'])

    def _auto_make_up(self, row):
        """Once an answer is out, the essay photos its plan could not look at get their own question.

        Unattended, in place of the workbench button "补答漏掉的作文" (user, 11-22):
        the plan records them (`writing_unchecked`) when the essay inventory fails on
        photos nobody asked about. A new question references those original messages,
        already acknowledged (no second 收到), which marks only what the student
        wrote and opens with "刚才漏看了这篇". Nothing goes out if there is no draft.
        """
        if self.store.get(f'supplement_of:{row["id"]}'):
            return                                   # a make-up is not made up again
        try:
            context = json.loads(row.get('context_plan') or '{}') or {}
        except (TypeError, ValueError):
            return
        from .writing_followup import queue_known_repair, queue_unchecked
        repair = queue_known_repair(self.store, row, context, self.settings)
        if repair:
            self.store.event('INFO', f'已从学生原材料核实 #{row["id"]} 的作文缺口，新建 #{repair} 接续已发内容',
                             repair, row['group_name'])
            self.wake.set()
        if not context.get('writing_unchecked'):
            return
        acked = row.get('ack_at') or time.time() - self.settings.answer_delay_seconds
        queued = queue_unchecked(self.store, row, context['writing_unchecked'], acked)
        if not queued:
            return
        new, photos = queued
        self.store.event('INFO', f'{row["group_name"]}：#{new} 引用 #{row["id"]} 的 {len(photos)} 张原图补查作文，'
                                 '有学生习作才补批', new, row['group_name'])
        self.wake.set()

    def _merge_confirmed(self, question_id, row, earlier):
        """The student confirmed their pencil corrections: answer the earlier question now, with these words."""
        with self.store.tx() as db:
            db.execute('UPDATE messages SET question_id=? WHERE question_id=?', (earlier, question_id))
            db.execute("UPDATE questions SET status='IGNORED', reason=? WHERE id=?", (f'并入 #{earlier}', question_id))
            for key in (f'delivery_confirmed:{earlier}', f'delivery_pending:{earlier}', f'delivery_retry:{earlier}'):
                db.execute('DELETE FROM kv WHERE key=?', (key,))
            db.execute("UPDATE questions SET status='READY', kind=NULL, targets=NULL, reason=NULL, answer=NULL, plan=NULL, "
                       "summary=NULL, check_note=NULL, answer_messages=NULL, sent_segments=0, sent_at=NULL, "
                       "send_started_at=NULL, ack_state='PENDING', ack_at=NULL, attempts=0, next_try_at=0, last_error=NULL, "
                       "intent_result=NULL, updated_at=? WHERE id=?", (time.time(), earlier))
        self.store.put(f'marks_confirmed:{earlier}', True)
        self.store.event('INFO', f'{row["group_name"]}：{row["student"]} 确认改好的答案是对的，接着讲 #{earlier}',
                         earlier, row['group_name'])
        self.wake.set()

    @staticmethod
    def _created_ts(row):
        try:
            return datetime.fromisoformat(row['created_at']).timestamp()
        except (TypeError, ValueError):
            return time.time()

    def _grading_deadline(self, row):
        start = self.store.get(f'deadline_from:{row["id"]}') or self._created_ts(row)
        return start + self.settings.answer_deadline_minutes * 60 * 0.2

    def _retry_later(self, row, phase, error):
        question_id = row['id']
        attempts = row['attempts'] + 1
        back = {'CLASSIFYING': 'READY', 'ANSWERING': 'CLASSIFIED'}.get(phase, phase)
        permanent = isinstance(error, ModelError) and str(error) in ('DEEPSEEK_API_KEY_MISSING', 'HTTP_401', 'HTTP_402')
        # Unattended, with an answer deadline: retry every 2 minutes at most (the
        # doubling went to 16 min, so #35 restarted long after the network was
        # back), and give up only once the question is past its deadline.
        delay = 120 if permanent else min(120, 30 * 2 ** min(attempts, 6))
        since = self.store.get(f'deadline_from:{question_id}') or self._created_ts(row)
        overdue = time.time() - since > self.settings.answer_deadline_minutes * 60
        status = 'FAILED' if attempts >= self.settings.max_attempts and overdue and not permanent else back
        if not self.store.run('UPDATE questions SET status=?, attempts=?, next_try_at=?, last_error=? '
                              'WHERE id=? AND status=? AND updated_at IS ? AND attempts=?',
                              (status, attempts if not permanent else row['attempts'], time.time() + delay,
                               str(error)[:300], question_id, phase, row['updated_at'], row['attempts'])).rowcount:
            return
        if status == 'FAILED':
            self.store.event('ERROR', f'题目 #{question_id}：重试 {attempts} 次、超过答题时限仍没答出，已标记失败（{error}）', question_id)
        else:
            self.store.event('WARN', f'题目 #{question_id}：{error}，{delay} 秒后重试', question_id)
        log.warning('question %s failed: %r', question_id, error)
