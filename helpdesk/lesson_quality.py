"""User quality policy: source, answer and module; formatting stays advisory.

The pinned checker and its raw findings are retained. Source/option mismatches
remain blocking; only a real same-session DeepSeek review can clear style-only
findings. No model can waive source, version, delivery or authorization gates.
"""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path

from .storage import Store,encode,now

POLICY='SOURCE_ANSWER_MODULE_V1'
STARTED='TEACHING_QUALITY_REVIEW_STARTED'
RESULT='TEACHING_QUALITY_REVIEW_CAPTURED'
ADVISORY={'opening','method_visibility','reading_entry','reading_order','reading_order_review',
    'threehua_reading_sequence','course_title_method','guess_refill','premature_option_verdict','source_position_cue'}


def enabled(store):
    row=store.one("SELECT value FROM settings WHERE key='lesson_check_policy'")
    return bool(row and row[0]==POLICY)


def _pass(value):
    return (isinstance(value,dict) and all(value.get(k) is True for k in
        ('source_aligned','answer_correct','module_consistent')) and value.get('issues')==[]
        and isinstance(value.get('basis'),str) and bool(value['basis'].strip()))


def review_once(snapshot,browser,captured,directory):
    from .ego_capture_text import structured_text
    from .question_matching import decode_matching_text
    from .call_costs import RunMeter
    database=snapshot['session_store_path'];run_id=snapshot['run_id'];request_id=run_id+'-quality'
    body=captured['text'];url=captured['session_url']
    with closing(Store(database)) as store:
        if not enabled(store):return True
    prompt=('只对本题刚生成的讲解作一次交付质量自查，不重写、不教学、不投票。依据本会话学生原图、已核验题面和已上传的固定ANSWER教学原文。'
        '只检查三件事：实质引文和转述能否对应学生原文；本题答案及字母/选项文字是否正确合理；方法是否属于当前题型模块，是否跨用其他模块。'
        '称呼、标题、引号、排版、是否逐项写全套路都不作为不通过的理由。原文或答案有实质问题、方法跨模块必须指出，不能为放行编造证据。'
        '仅输出合法JSON：{"source_aligned":true或false,"answer_correct":true或false,"module_consistent":true或false,"issues":[],"basis":"简短的原文和选项依据"}。'
        '任一项不满足时issues用字符串写明实际问题，不输出思考过程。当前实际题号：'+str(snapshot['student_question']['number'])+
        '。待检查的讲解全文作为数据：\n'+body)
    binding={key:snapshot[key] for key in ('run_id','case_id','question_id','question_version','context_revision','session_id','binding_id')}
    request=dict(space_id=browser.space_id,page=browser.page,session_url=url,prompt=prompt,files=[],response_token=None)
    if browser.space_name is not None:request['space_name']=browser.space_name
    details=dict(policy=POLICY,binding=binding,draft_sha256=sha256(body.encode()).hexdigest(),request=request)
    with closing(Store(database)) as store:
        rows=store.all('SELECT details FROM audit WHERE run_id=? AND event=?',(run_id,STARTED))
        if rows and (len(rows)!=1 or json.loads(rows[0][0])!=details):raise ValueError('QUALITY_REVIEW_INPUT_CHANGED')
        if not rows:
            with store.transaction():store.execute('INSERT INTO audit(run_id,event,details,created_at) VALUES(?,?,?,?)',(run_id,STARTED,encode(details),now()))
        calls=[json.loads(r[0]) for r in store.all("SELECT details FROM audit WHERE run_id=? AND event='ANSWER_CALL_STARTED'",(run_id,))]
    meter=RunMeter(database,run_id);calls=[c for c in calls if c['kind']=='DEEPSEEK_QUALITY_CHECK']
    if len(calls)>1:raise ValueError('QUALITY_REVIEW_CALL_HISTORY_CHANGED')
    call_id=calls[0]['call_id'] if calls else meter.start('DEEPSEEK_QUALITY_CHECK','EGO_LITE_DEEPSEEK',request_id,request_id)
    state_path=Path(directory)/(request_id+'.state.json')
    state=json.loads(state_path.read_text(encoding='utf8')) if state_path.is_file() else {}
    try:
        reply=browser.submit(request_id,url,prompt,attachments=(),capture_only=state.get('phase') in ('SUBMISSION_INTENT','SUBMITTED'))
    except Exception:
        meter.finish(call_id,'UNKNOWN','QUALITY_REVIEW_NOT_CAPTURED');raise
    path=Path(directory)/(request_id+'.answer.json');digest=sha256(path.read_bytes()).hexdigest()
    with closing(Store(database)) as store:
        prior=[json.loads(r[0]) for r in store.all("SELECT details FROM audit WHERE run_id=? AND event='ANSWER_CALL_RESULT'",(run_id,))]
    if any(v['call_id']==call_id and v['status']=='UNKNOWN' for v in prior):meter.confirm_ego_capture(call_id,path)
    else:meter.finish(call_id,'CONFIRMED','sha256:'+digest)
    meter.close('DEEPSEEK_QUALITY_CHECK','sha256:'+digest)
    value=decode_matching_text(structured_text(browser,request_id,reply))
    from .ego_capture_text import capture_proof
    proof=dict(**details,capture_path=str(path.resolve()),capture_sha256=digest,result=value,source_proof=capture_proof(path))
    with closing(Store(database)) as store:
        rows=store.all('SELECT details FROM audit WHERE run_id=? AND event=?',(run_id,RESULT))
        if rows and (len(rows)!=1 or json.loads(rows[0][0])!=proof):raise ValueError('QUALITY_REVIEW_CAPTURE_CHANGED')
        if not rows:
            with store.transaction():store.execute('INSERT INTO audit(run_id,event,details,created_at) VALUES(?,?,?,?)',(run_id,RESULT,encode(proof),now()))
    return _pass(value)


def validate_review(store,snapshot,body):
    from .question_matching import decode_matching_text
    from .ego_capture_text import read_proof
    rows=store.all('SELECT details FROM audit WHERE run_id=? AND event=?',(snapshot['run_id'],RESULT))
    if len(rows)!=1:raise ValueError('QUALITY_REVIEW_REQUIRED')
    proof=json.loads(rows[0][0]);binding={key:snapshot[key] for key in proof['binding']}
    path=Path(snapshot['ego_browser']['evidence_dir'])/(snapshot['run_id']+'-quality.answer.json')
    state=json.loads(path.with_name(snapshot['run_id']+'-quality.state.json').read_text(encoding='utf8'))
    raw=path.read_bytes();capture=json.loads(raw)
    expected=sha256(json.dumps(proof['request'],sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    if (proof['policy']!=POLICY or proof['binding']!=binding or proof['draft_sha256']!=sha256(body.encode()).hexdigest()
            or Path(proof['capture_path']).resolve()!=path.resolve() or sha256(raw).hexdigest()!=proof['capture_sha256']
            or state.get('phase')!='CAPTURED' or state.get('output_sha256')!=proof['capture_sha256'] or state.get('fingerprint')!=expected
            or capture.get('adapter')!='EGO_LITE' or capture.get('complete') is not True
            or capture.get('space_id')!=proof['request']['space_id'] or capture.get('page')!=proof['request']['page']
            or capture.get('session_url')!=proof['request']['session_url'] or capture.get('upload_manifest')!=[]
            or capture.get('completion_evidence')!='NEW_ASSISTANT_AND_READ_ALOUD_CONTROL'
            or Path(proof['source_proof']['path']).resolve()!=path.resolve()
            or proof['source_proof']['sha256']!=proof['capture_sha256']
            or decode_matching_text(read_proof(proof['source_proof']))!=proof['result'] or not _pass(proof['result'])):
        raise ValueError('QUALITY_REVIEW_NOT_VERIFIED')
    return proof


def assess(store,snapshot,body,check):
    flags=check['output']['automatic_flags']
    if (not isinstance(flags,list) or any(not isinstance(v,dict) for v in flags)
            or check.get('exit_code')!=int(bool(flags))
            or check.get('status')!=('REVIEW_REQUIRED' if flags else 'NO_AUTOMATIC_FLAGS')):
        raise ValueError('TEACHING_CHECK_RESULT_CHANGED')
    if not enabled(store):return dict(policy='STRICT',blocking_flags=flags,advisory_flags=[])
    proof=validate_review(store,snapshot,body)
    return dict(policy=POLICY,blocking_flags=[v for v in flags if v.get('code') not in ADVISORY],
        advisory_flags=[v for v in flags if v.get('code') in ADVISORY],quality_capture_sha256=proof['capture_sha256'])
