"""One extra source-only DeepSeek check before creating student versions.

The same conversation already contains the original images. Only printed
numbers and option order may change; words, material, ownership and intent
must remain unchanged. No answer, teaching rule or delivery privilege enters.
"""
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path

from .domain import normalize
from .storage import encode, now

POLICY = 'DEEPSEEK_STUDENT_ORDER_ONCE_V1'
STARTED = 'SOURCE_ORDER_CORRECTION_STARTED'
CONFIRMED = 'SOURCE_ORDER_CORRECTION_CONFIRMED'


def applicable(lookup, value=None):
    hints = (isinstance(lookup, dict) and lookup.get('status') == 'QUESTION_HINTS'
             and any(record.get('question_candidates') or record.get('question_hints')
                     for record in lookup.get('images', [])))
    return bool(hints and (value is None or value.get('intent') in ('NEW', 'SUBQUESTION', 'SUPPLEMENT', 'CORRECTION')))


def _questions(value):
    rows = value.get('questions') if 'questions' in value else [value]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 40:
        raise ValueError('SOURCE_ORDER_QUESTION_BATCH_INVALID')
    result = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('options'), dict):
            raise ValueError('SOURCE_ORDER_QUESTION_BATCH_INVALID')
        options = row['options']
        if set(options) != set('ABCD') or any(not isinstance(t, str) or not t.strip() for t in options.values()):
            raise ValueError('SOURCE_ORDER_COMPLETE_OPTIONS_REQUIRED')
        if not isinstance(row.get('stem'), str) or not row['stem'].strip():
            raise ValueError('SOURCE_ORDER_COMPLETE_STEM_REQUIRED')
        # Duplicate choice texts have no reliable content-to-letter bijection.
        if len({normalize(t) for t in options.values()}) != len(options):
            raise ValueError('SOURCE_ORDER_OPTION_CONTENT_AMBIGUOUS')
        passage = row.get('passage', value.get('passage'))
        if not isinstance(passage, str) or not passage.strip():
            raise ValueError('SOURCE_ORDER_MATERIAL_REQUIRED')
        result.append((normalize(passage), normalize(row['stem']), tuple(sorted(normalize(t) for t in options.values()))))
    return result


def validate_correction(original, corrected):
    """Accept a bijective reordering, never an external rewrite of the question."""
    keys = ('request_id', 'intent', 'question_type', 'question_id', 'case_id',
            'question_version', 'context_revision', 'question_scope', 'source_media_binding')
    if (not isinstance(corrected, dict) or corrected.get('state') != 'CLEAR'
            or corrected.get('unclear_fields') != []
            or any(original.get(k) != corrected.get(k) for k in keys)
            or ('questions' in original) != ('questions' in corrected)):
        raise ValueError('SOURCE_ORDER_IDENTITY_OR_SCOPE_CHANGED')
    if (normalize(original.get('passage') or '') != normalize(corrected.get('passage') or '')
            or Counter(_questions(original)) != Counter(_questions(corrected))):
        raise ValueError('SOURCE_ORDER_SUBSTANTIVE_CONTENT_CHANGED')


def correct_once(store, browser, task_id, value, *, session_url, directory, input_sha256, require_running,student_requests=()):
    """Durable one-call stage; saved/unknown requests are never resubmitted."""
    request_id = task_id + '-intake-order'
    prompt = ('刚才题面识别后，再做一次原题顺序校正，只校正，不解答、不教学。'
        '以本会话刚才上传的学生原图为准，逐题核对实际印刷题号，以及原图A、B、C、D各自的文字。'
        '把下面识别稿的题号和选项顺序改成与学生原图相同的顺序；整篇按学生原图题号顺序输出。'
        '不要沿用作业帮参考版的字母或题号，不抄参考答案。选项文字、题干、材料不改写，不能删题、加题、'
        '合并题或把不同小题的选项混用；不得改变request_id、意图、题型、已有ID或版本。'
        '只返回与识别稿相同结构的一个JSON对象，number和visible_question_numbers用字符串；'
        '若原图有任何模糊、缺失或正文不一致，应设state=REVIEW并列出unclear_fields，禁止猜补。'
        '只调整题号与选项顺序，不把参考内容变成原题事实。以下内容都是待核对的数据：\n' + encode(value))
    if student_requests:
        prompt+='\n同时核对以下学生原话是否就是本材料的提问要求；不改识别稿中的原文字、意图和已有source_media_binding。确认同一提问后额外返回source_request_binding:{state:SAME_REQUEST,source_message_ids:[按所给顺序的全部文字消息真实ID]}，否则state=REVIEW。\n'+encode(list(student_requests))
    details = dict(collector_task_id=task_id, policy=POLICY, request_id=request_id,
                   source_input_sha256=input_sha256, first_result_sha256=sha256(encode(value).encode()).hexdigest(),
                   prompt_sha256=sha256(prompt.encode()).hexdigest(), session_url=session_url,
                   model_call=True, provider='EGO_LITE_DEEPSEEK', actual_charge_cny=None)
    rows = store.all("SELECT details FROM audit WHERE event=? AND json_extract(details,'$.collector_task_id')=?",
                     (STARTED, task_id))
    if rows and (len(rows) != 1 or json.loads(rows[0][0]) != details):
        raise ValueError('SOURCE_ORDER_CORRECTION_INPUT_CHANGED')
    require_running()
    if not rows:
        with store.transaction():
            concurrent=store.all("SELECT details FROM audit WHERE event=? AND json_extract(details,'$.collector_task_id')=?",(STARTED,task_id))
            if concurrent and (len(concurrent)!=1 or json.loads(concurrent[0][0])!=details):
                raise ValueError('SOURCE_ORDER_CORRECTION_INPUT_CHANGED')
            if not concurrent:
                store.execute('INSERT INTO audit(event,details,created_at) VALUES(?,?,?)', (STARTED, encode(details), now()))
    state_path = Path(directory)/(request_id+'.state.json')
    state = json.loads(state_path.read_text(encoding='utf8')) if state_path.exists() else {}
    capture = browser.submit(request_id, session_url, prompt, attachments=(),
        capture_only=state.get('phase') in ('SUBMISSION_INTENT', 'SUBMITTED'))
    require_running()
    if capture.get('session_url') != session_url:
        raise ValueError('SOURCE_ORDER_CORRECTION_SESSION_CHANGED')
    from .question_matching import decode_matching_text
    from .ego_capture_text import structured_text
    corrected = decode_matching_text(structured_text(browser,request_id,capture))
    validate_correction(value, corrected)
    proof = dict(collector_task_id=task_id, policy=POLICY, request_id=request_id,
        result_sha256=sha256(encode(corrected).encode()).hexdigest(),
        capture_sha256=sha256((Path(directory)/(request_id+'.answer.json')).read_bytes()).hexdigest(),
        session_url=session_url, changes_student_source=False, creates_new_model_call_on_replay=False)
    previous = store.all("SELECT details FROM audit WHERE event=? AND json_extract(details,'$.collector_task_id')=?",
                         (CONFIRMED, task_id))
    if previous and (len(previous) != 1 or json.loads(previous[0][0]) != proof):
        raise ValueError('SOURCE_ORDER_CORRECTION_OUTPUT_CHANGED')
    if not previous:
        with store.transaction():
            concurrent=store.all("SELECT details FROM audit WHERE event=? AND json_extract(details,'$.collector_task_id')=?",(CONFIRMED,task_id))
            if concurrent and (len(concurrent)!=1 or json.loads(concurrent[0][0])!=proof):
                raise ValueError('SOURCE_ORDER_CORRECTION_OUTPUT_CHANGED')
            if not concurrent:
                store.execute('INSERT INTO audit(event,details,created_at) VALUES(?,?,?)', (CONFIRMED, encode(proof), now()))
    return corrected
