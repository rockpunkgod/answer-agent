"""Bounded browser preparation recovery and one teaching-check revision.

Keeps old frozen input, drafts and attempts. Only the existing task's current
run pointer moves; the original Workflow handles generation and Outbox.
"""
from hashlib import sha256
import json

from .storage import encode,now

DRAFT_REVIEW_PREPARED='EGO_CAPTURED_DRAFT_REVIEW_PREPARED'
DRAFT_REUSED='EGO_TEACH_REUSED_FROM_REJECTED'


def validate_quality_preparation_recovery(store,snapshot):
    from pathlib import Path
    from .wecom_native_history import checked_file
    link=snapshot['ego_quality_preparation_recovery']
    parent=store.one('SELECT * FROM runs WHERE id=?',(link['parent_run_id'],))
    if (not parent or parent['state']!='CANCELLED' or parent['error']!='EGO_UNSUBMITTED_QUALITY_REPLACED'
            or sha256(parent['input_json'].encode()).hexdigest()!=link['parent_input_sha256']):
        raise ValueError('EGO_QUALITY_RECOVERY_PARENT_CHANGED')
    original=json.loads(parent['input_json'])
    if original.get('ego_quality_preparation_recovery') or link['maximum_recoveries']!=1:
        raise ValueError('EGO_QUALITY_RECOVERY_BUDGET_EXHAUSTED')
    expected=dict(original,run_id=snapshot['run_id'],ego_browser=snapshot['ego_browser'],ego_quality_preparation_recovery=link)
    if snapshot.get('teaching_source_check')!=original.get('teaching_source_check'):
        rebound=dict(original['teaching_source_check'],binding=dict(original['teaching_source_check']['binding'],run_id=snapshot['run_id']))
        sources=store.all("SELECT details FROM audit WHERE run_id=? AND event='TEACHING_SOURCE_CHECKED'",(snapshot['run_id'],))
        if len(sources)!=1 or json.loads(sources[0][0])!=rebound or snapshot['teaching_source_check']!=rebound:
            raise ValueError('EGO_QUALITY_RECOVERY_SOURCE_CHECK_CHANGED')
        expected['teaching_source_check']=rebound
    if expected!=snapshot:raise ValueError('EGO_QUALITY_RECOVERY_SOURCE_CHANGED')
    root=Path(snapshot['session_store_path']).resolve().parent.parent
    proof=json.loads(checked_file(link['proof_path'],link['proof_sha256'],root).read_text(encoding='utf8'))
    state=json.loads(checked_file(proof['original_state_path'],proof['original_state_sha256'],root).read_text(encoding='utf8'))
    if (state not in ({'phase':'PREPARING','fingerprint':proof['fingerprint']},
                     {'phase':'PREPARING','fingerprint':proof['fingerprint'],'blocked_reason':'EGO_LOGIN_REQUIRED'})
            or proof['observation']['original_space_absent'] is not True
            or proof['observation']['space_id']!=snapshot['ego_browser']['space_id']
            or proof['observation']['logged_in'] is not True or proof['observation']['editor_empty'] is not True
            or proof['observation']['answers']!=0):raise ValueError('EGO_QUALITY_RECOVERY_PROOF_CHANGED')
    return original


def replace_unsubmitted_quality(store,run_id,*,space_id,page='p1'):
    """Restore a lost browser after a proven login-before-submit quality stop."""
    from pathlib import Path
    from .automatic_preparation import _source_review
    from .ego_browser import EgoDeepSeek
    from .ego_generation import EgoDeepSeekGenerator
    from .locking import resource_lock
    from .operator_tasks import _NestedStore
    from .workflow import Workflow
    from .lesson_quality import STARTED
    with resource_lock(str(Path(store.path).resolve())+'.reviewed-question-executor.lock'):
        task=store.one('SELECT * FROM operator_tasks WHERE run_id=?',(run_id,))
        if not task:raise ValueError('CURRENT_QUALITY_TASK_REQUIRED')
        task,snapshot,_=_source_review(store,task['id'],allow_ego=True)
        if snapshot.get('ego_quality_preparation_recovery') or store.one('SELECT 1 FROM outbox WHERE run_id=?',(run_id,)):
            raise ValueError('QUALITY_PREPARATION_RECOVERY_NOT_ALLOWED')
        prepared,body,_=captured_draft_review(store,snapshot)
        rows=store.all('SELECT details FROM audit WHERE run_id=? AND event=?',(run_id,STARTED))
        if len(rows)!=1:raise ValueError('QUALITY_FROZEN_REQUEST_REQUIRED')
        started=json.loads(rows[0][0]);request=started['request']
        if started.get('recovered_draft')!=prepared or started['draft_sha256']!=sha256(body.encode()).hexdigest():
            raise ValueError('QUALITY_FROZEN_DRAFT_CHANGED')
        browser=EgoDeepSeek(request['space_id'],snapshot['ego_browser']['evidence_dir'],page=page,
            allowed_files=[item['path'] for item in request['files']])
        proof=browser.prepare_unsubmitted_resume(run_id+'-quality',request,replacement_space=space_id)
        if not isinstance(proof,dict):raise ValueError('QUALITY_PROVEN_UNSUBMITTED_PREPARATION_REQUIRED')
        directory=Path(snapshot['ego_browser']['evidence_dir']);path=directory/(run_id+'-quality-recovery.json')
        if path.exists():raise ValueError('QUALITY_RECOVERY_ALREADY_PREPARED')
        path.write_text(encode(proof),encoding='utf8')
        generator=EgoDeepSeekGenerator(space_id,directory,page=page,policy=snapshot['ego_policy'])
        with store.transaction():
            store.execute("UPDATE runs SET state='CANCELLED',error='EGO_UNSUBMITTED_QUALITY_REPLACED',completed_at=? WHERE id=?",(now(),run_id))
            child=Workflow(_NestedStore(store),generation_adapter=generator,teaching_manifest=task['manifest_path']).start(task['turn_id'])
            child_source=json.loads(store.one('SELECT input_json FROM runs WHERE id=?',(child,))[0])['teaching_source_check']
            fresh=dict(snapshot,run_id=child,teaching_source_check=child_source,ego_browser=generator.browser_binding(),ego_quality_preparation_recovery=dict(
                parent_run_id=run_id,parent_input_sha256=sha256(encode(snapshot).encode()).hexdigest(),
                proof_path=str(path),proof_sha256=sha256(path.read_bytes()).hexdigest(),maximum_recoveries=1))
            validate_quality_preparation_recovery(store,fresh)
            store.execute('UPDATE runs SET input_json=? WHERE id=?',(encode(fresh),child))
            store.execute('UPDATE operator_tasks SET run_id=? WHERE id=?',(child,task['id']))
            context,_,_=captured_draft_context(store,fresh)
            details=dict(**context,binding={key:fresh[key] for key in
                ('run_id','case_id','question_id','question_version','context_revision','session_id','binding_id')},
                frozen_input_sha256=sha256(encode(fresh).encode()).hexdigest(),browser=dict(space_id=space_id,page=page),maximum_reviews=1)
            store.execute('INSERT INTO audit(run_id,event,details,created_at) VALUES(?,?,?,?)',(child,DRAFT_REVIEW_PREPARED,encode(details),now()))
            store.execute("UPDATE reviewed_question_queue SET run_id=?,phase='READY_FOR_GENERATION',last_error=NULL,updated_at=? WHERE task_id=?",(child,now(),task['id']))
            store.execute('INSERT INTO audit(run_id,event,details,created_at) VALUES(?,?,?,?)',
                (run_id,'EGO_QUALITY_PREPARATION_RECOVERY_PREPARED',encode(dict(run_id=child,old_attempts_preserved=True,submission_performed=False)),now()))
        return dict(run_id=child,task_id=task['id'],state='READY_FOR_GENERATION',submission_performed=False)


def captured_draft_context(store,snapshot):
    """Reconstruct data for the one missing quality stage, never an answer."""
    from pathlib import Path
    from .ego_generation import _capture_record
    from .question_matching import frozen_receipt
    from .lesson_quality import ADVISORY
    origin=revision_source(store,snapshot)
    rows=store.all("SELECT details FROM audit WHERE run_id=? AND event='TEACHING_DRAFT_CHECKED'",(origin['run_id'],))
    flags=json.loads(rows[0][0])['output']['automatic_flags']
    if not flags or any(flag.get('code') not in ADVISORY for flag in flags):
        raise ValueError('ONLY_ADVISORY_REJECTED_CAPTURE_CAN_BE_REVIEWED')
    answer=store.one('SELECT a.text FROM answers a JOIN answer_evidence e ON e.answer_id=a.id WHERE e.run_id=?',(origin['run_id'],))
    body=answer[0];proof=_capture_record(store,origin,body)
    files=[]
    for item in [*snapshot['attachments'],*snapshot['teaching_skills']]:
        path=Path(item['path']).resolve(strict=True)
        if sha256(path.read_bytes()).hexdigest()!=item['sha256']:
            raise ValueError('EGO_RECOVERY_CONTEXT_FILE_CHANGED')
        entry=dict(path=str(path),name=path.name,sha256=item['sha256'])
        if entry not in files:files.append(entry)
    return dict(source_run_id=origin['run_id'],source_capture_sha256=proof['sha256'],
        source_capture_path=proof['evidence_path'],draft_sha256=sha256(body.encode()).hexdigest(),
        context=dict(student_question=snapshot['student_question'],student_material=snapshot.get('student_material'),
            student_words=snapshot.get('student_words'),checked=frozen_receipt(origin)['checked']),files=files),body,proof


def captured_draft_review(store,snapshot):
    rows=store.all('SELECT details FROM audit WHERE run_id=? AND event=?',(snapshot['run_id'],DRAFT_REVIEW_PREPARED))
    if not rows:return None
    if len(rows)!=1:raise ValueError('EGO_DRAFT_REVIEW_HISTORY_CHANGED')
    saved=json.loads(rows[0][0]);context,body,proof=captured_draft_context(store,snapshot)
    expected=dict(**context,binding={key:snapshot[key] for key in
        ('run_id','case_id','question_id','question_version','context_revision','session_id','binding_id')},
        frozen_input_sha256=sha256(encode(snapshot).encode()).hexdigest(),browser=saved['browser'],maximum_reviews=1)
    if expected!=saved:raise ValueError('EGO_DRAFT_REVIEW_CONTEXT_CHANGED')
    return saved,body,proof


def prepare_captured_draft_review(store,run_id,*,space_id,page='p1'):
    """Prepare review of an existing draft; never generate or submit.

    A queued revision must have stopped before its durable external-call
    marker. Submitted/unknown calls and missing captures do not qualify.
    """
    from pathlib import Path
    from .automatic_preparation import _source_review
    from .ego_generation import EgoDeepSeekGenerator
    from .locking import resource_lock
    from .lesson_quality import enabled
    from .reviewed_question_queue import get
    with resource_lock(str(Path(store.path).resolve())+'.reviewed-question-executor.lock'):
        task=store.one('SELECT id FROM operator_tasks WHERE run_id=?',(run_id,))
        if not task:raise ValueError('EGO_CURRENT_REVIEWED_TASK_REQUIRED')
        task,snapshot,_=_source_review(store,task[0],allow_ego=True)
        prior=captured_draft_review(store,snapshot)
        if prior:
            if prior[0]['browser']!=dict(space_id=space_id,page=page):raise ValueError('EGO_FROZEN_BROWSER_CHANGED')
            return dict(state='READY_FOR_GENERATION',run_id=run_id,task_id=task['id'],submission_performed=False)
        stop=store.one("SELECT value FROM settings WHERE key='stop_requested'")
        if stop and stop[0]=='true':raise ValueError('STOPPED')
        directory=Path(snapshot['ego_browser']['evidence_dir']);queue=get(store,task['id'])
        if (not enabled(store) or queue['phase']!='EXECUTION_UNCERTAIN' or not snapshot.get('ego_revision')
                or store.one("SELECT 1 FROM audit WHERE run_id=? AND event='ANSWER_CALL_STARTED'",(run_id,))
                or list(directory.glob(run_id+'*.state.json')) or list(directory.glob(run_id+'*.answer.json'))
                or store.one('SELECT 1 FROM outbox WHERE run_id=?',(run_id,))):
            raise ValueError('ONLY_NEVER_CALLED_REVISION_CAN_REUSE_CAPTURE')
        EgoDeepSeekGenerator(space_id,directory,page=page,policy=snapshot['ego_policy'])
        context,body,_=captured_draft_context(store,snapshot)
        details=dict(**context,binding={key:snapshot[key] for key in
            ('run_id','case_id','question_id','question_version','context_revision','session_id','binding_id')},
            frozen_input_sha256=sha256(encode(snapshot).encode()).hexdigest(),browser=dict(space_id=space_id,page=page),maximum_reviews=1)
        with store.transaction():
            store.execute('INSERT INTO audit(run_id,event,details,created_at) VALUES(?,?,?,?)',(run_id,DRAFT_REVIEW_PREPARED,encode(details),now()))
            store.execute("UPDATE reviewed_question_queue SET phase='READY_FOR_GENERATION',last_error=NULL,updated_at=? WHERE task_id=?",(now(),task['id']))
        return dict(state='READY_FOR_GENERATION',run_id=run_id,task_id=task['id'],submission_performed=False,draft_characters=len(body))


def _observe_browser_replacement(root, original_space_id, space_id, page):
    from pathlib import Path
    import subprocess
    from uuid import uuid4
    from .ego_browser import ego_executable
    observed_path = root/('replacement-observed-'+uuid4().hex+'.json')
    script = observed_path.with_suffix('.mjs')
    worker = Path(__file__).with_name('ego_deepseek.mjs').resolve()
    request = dict(original_space_id=original_space_id,space_id=space_id,page=page,output_path=str(observed_path))
    script.write_text('const {observeReplacement}=await import('+json.dumps(worker.as_uri())+');\n'
        +'await observeReplacement('+json.dumps(request)+');\n',encoding='utf8')
    result = subprocess.run([str(ego_executable()),'nodejs','-e',"await import('"+script.as_uri()+"')"],
        capture_output=True,timeout=30,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    script.with_suffix('.stdout').write_bytes(result.stdout);script.with_suffix('.stderr').write_bytes(result.stderr)
    if result.returncode: raise ValueError('EGO_REPLACEMENT_OBSERVATION_FAILED')
    return json.loads(observed_path.read_text(encoding='utf8'))


def validate_browser_recovery(store, snapshot):
    """A transport repair cannot waive a submitted request or change its source."""
    from pathlib import Path
    link = snapshot['ego_browser_recovery']
    parent = store.one('SELECT * FROM runs WHERE id=?', (link['parent_run_id'],))
    if (not parent or parent['state'] != 'CANCELLED'
            or parent['error'] != 'EGO_PREPARATION_ONLY_REPLACED'
            or sha256(parent['input_json'].encode()).hexdigest() != link['parent_input_sha256']):
        raise ValueError('EGO_BROWSER_RECOVERY_PARENT_CHANGED')
    original = json.loads(parent['input_json'])
    if original.get('ego_browser_recovery') or link.get('maximum_recoveries') != 1:
        raise ValueError('EGO_BROWSER_RECOVERY_BUDGET_EXHAUSTED')
    keys = ('session_id','binding_id','case_id','question_id','question_version','context_revision',
            'turn_id','student_question','student_material','student_words','attachments','teaching_skills',
            'ego_policy','source_clarity_review','operator_test','ego_request_url')
    if any(encode(original.get(k)) != encode(snapshot.get(k)) for k in keys):
        raise ValueError('EGO_BROWSER_RECOVERY_SOURCE_CHANGED')
    path = Path(link['proof_path']).resolve(strict=True)
    root = Path(snapshot['ego_browser']['evidence_dir']).resolve(strict=True)
    raw = path.read_bytes()
    if path.parent != root or sha256(raw).hexdigest() != link['proof_sha256']:
        raise ValueError('EGO_BROWSER_RECOVERY_PROOF_CHANGED')
    proof = json.loads(raw)
    request = proof['request']
    fingerprint = sha256(json.dumps(request,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    observed = proof['observation']
    if (proof['state'] != {'phase':'PREPARING','fingerprint':fingerprint}
            or request['space_id'] != original['ego_browser']['space_id']
            or observed['original_space_id'] != request['space_id']
            or observed['original_space_absent'] is not True
            or observed['space_id'] != snapshot['ego_browser']['space_id']
            or observed['page'] != snapshot['ego_browser']['page']
            or observed['input_performed'] is not False or observed['send_performed'] is not False
            or observed['url'] != 'https://chat.deepseek.com/'
            or observed['observed'] != {'editors':1,'editor_text':'','answers':0}):
        raise ValueError('EGO_BROWSER_RECOVERY_PROOF_CHANGED')
    return proof


def prepare_unsubmitted_browser_recovery(store, run_id, *, space_id, page='p1'):
    """Prepare one replacement run for an intact PREPARING first MATCH only.

    Does not generate, submit, send, clear UNKNOWN or delete old attempts.
    Missing journals, any intent/capture, existing chats and repeat repairs are
    deliberately excluded. The real observer verifies the old space is absent.
    """
    from datetime import datetime,timezone
    from pathlib import Path
    from .automatic_preparation import _source_review
    from .ego_browser import page_control_directory
    from .ego_generation import EgoDeepSeekGenerator
    from .locking import resource_lock
    from .operator_tasks import _NestedStore
    from .question_matching import ego_request,validate_input
    from .workflow import Workflow
    from .reviewed_question_queue import get
    with resource_lock(str(Path(store.path).resolve())+'.reviewed-question-executor.lock'):
        stop=store.one("SELECT value FROM settings WHERE key='stop_requested'")
        if stop and stop[0]=='true':raise ValueError('STOPPED')
        task = store.one('SELECT * FROM operator_tasks WHERE run_id=?', (run_id,))
        if not task: raise ValueError('EGO_CURRENT_REVIEWED_TASK_REQUIRED')
        task,snapshot,_ = _source_review(store,task['id'],allow_ego=True)
        queue = get(store,task['id'])
        if (queue['phase'] != 'EXECUTION_UNCERTAIN' or snapshot.get('ego_browser_recovery')
                or snapshot.get('ego_revision') or snapshot.get('ego_material_reuse')
                or snapshot.get('question_match_result') or snapshot.get('ego_policy') != 'MATCH_THEN_TEACH'
                or snapshot['ego_request_url'] != 'https://chat.deepseek.com/'
                or store.one('SELECT 1 FROM deepseek_chats WHERE session_id=?',(snapshot['session_id'],))
                or store.one('SELECT 1 FROM outbox WHERE run_id=?',(run_id,))):
            raise ValueError('EGO_UNSUBMITTED_FIRST_MATCH_REQUIRED')
        old = snapshot['ego_browser'];root = Path(old['evidence_dir']).resolve(strict=True)
        generator = EgoDeepSeekGenerator(space_id,root,page=page,policy=snapshot['ego_policy'])
        if space_id == old['space_id']: raise ValueError('EGO_REPLACEMENT_SPACE_REQUIRED')
        state_path = root/(run_id+'-match.state.json')
        physical = page_control_directory()
        with resource_lock(physical/f"space-{old['space_id']}-{old['page']}.lock"), \
                resource_lock(physical/f'space-{space_id}-{page}.lock'), \
                resource_lock(root/(run_id+'-match.lock')):
            raw = state_path.read_bytes()  # Absence is NOT proof of non-submission.
            state = json.loads(raw);request = ego_request(snapshot)
            fingerprint = sha256(json.dumps(request,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
            if (state != {'phase':'PREPARING','fingerprint':fingerprint}
                    or list(root.glob(run_id+'*.answer.json'))
                    or any(p != state_path for p in root.glob(run_id+'*.state.json'))):
                raise ValueError('EGO_INTENT_OR_CAPTURE_CANNOT_BE_REPLAYED')
            validate_input(store,snapshot)
            starts = store.all("SELECT details FROM audit WHERE run_id=? AND event='QUESTION_MATCH_ATTEMPT_STARTED'",(run_id,))
            if len(starts)!=1 or json.loads(starts[0][0]).get('request')!=request:
                raise ValueError('MATCH_NATIVE_REQUEST_CHANGED')
            observed = _observe_browser_replacement(root,old['space_id'],space_id,page)
            if not 0 <= (datetime.now(timezone.utc)-datetime.fromisoformat(observed['observed_at'])).total_seconds() <= 10:
                raise ValueError('EGO_REPLACEMENT_OBSERVATION_STALE')
            if state_path.read_bytes()!=raw: raise ValueError('EGO_ORIGINAL_JOURNAL_CHANGED')
            proof = encode(dict(request=request,state=state,observation=observed))
            digest = sha256(proof.encode()).hexdigest();proof_path = root/('unsubmitted-match-'+digest+'.json')
            proof_path.write_text(proof,encoding='utf8')
            with store.transaction():
                original = store.one('SELECT * FROM runs WHERE id=?',(run_id,))
                if original['state']!='RUNNING' or json.loads(original['input_json'])!=snapshot:
                    raise ValueError('EGO_ORIGINAL_RUN_CHANGED')
                store.execute("UPDATE runs SET state='CANCELLED',error='EGO_PREPARATION_ONLY_REPLACED',completed_at=? WHERE id=?",(now(),run_id))
                child = Workflow(_NestedStore(store),generation_adapter=generator,teaching_manifest=task['manifest_path']).start(task['turn_id'])
                fresh = json.loads(store.one('SELECT input_json FROM runs WHERE id=?',(child,))[0])
                if 'operator_test' in snapshot:fresh['operator_test']=snapshot['operator_test']
                fresh['ego_browser_recovery'] = dict(parent_run_id=run_id,parent_input_sha256=sha256(original['input_json'].encode()).hexdigest(),
                    proof_path=str(proof_path),proof_sha256=digest,maximum_recoveries=1)
                validate_browser_recovery(store,fresh)
                store.execute('UPDATE runs SET input_json=? WHERE id=?',(encode(fresh),child))
                store.execute('UPDATE operator_tasks SET run_id=? WHERE id=?',(child,task['id']))
                store.execute("UPDATE reviewed_question_queue SET run_id=?,phase='READY_FOR_MATCHING',last_error=NULL,updated_at=? WHERE task_id=?",(child,now(),task['id']))
                store.execute('INSERT INTO audit(run_id,event,details,created_at) VALUES(?,?,?,?)',
                    (run_id,'EGO_UNSUBMITTED_BROWSER_RECOVERY_PREPARED',encode(dict(run_id=child,task_id=task['id'],
                        **fresh['ego_browser_recovery'],original_browser=old,replacement_browser=generator.browser_binding(),
                        old_attempts_preserved=True,submission_performed=False)),now()))
            return dict(state='READY_FOR_MATCHING',run_id=child,task_id=task['id'],submission_performed=False,old_attempts_preserved=True)


def revision_source(store,snapshot):
    from .ego_generation import _capture_record
    link=snapshot['ego_revision']
    parent=store.one('SELECT * FROM runs WHERE id=?',(link['parent_run_id'],))
    if not parent or parent['state']!='REJECTED' or parent['error']!='ANSWER_DRAFT_CHECK_REQUIRES_REVIEW':
        raise ValueError('EGO_REVISION_REJECTED_PARENT_REQUIRED')
    original=json.loads(parent['input_json'])
    if original.get('ego_revision'):
        raise ValueError('EGO_REVISION_BUDGET_EXHAUSTED')
    keys=('session_id','binding_id','case_id','question_id','question_version','context_revision',
          'turn_id','student_question','student_material','student_words','attachments','teaching_skills','ego_policy')
    if any(encode(original.get(k))!=encode(snapshot.get(k)) for k in keys):
        raise ValueError('EGO_REVISION_SOURCE_CHANGED')
    answer=store.one('SELECT a.* FROM answers a JOIN answer_evidence e ON e.answer_id=a.id WHERE e.run_id=?',
                     (parent['id'],))
    if not answer or answer['state']!='REJECTED' or sha256(answer['text'].encode()).hexdigest()!=link['draft_sha256']:
        raise ValueError('EGO_REVISION_DRAFT_CHANGED')
    proof=_capture_record(store,original,answer['text'])
    if proof['sha256']!=link['capture_sha256'] or proof['session_url']!=snapshot['ego_request_url']:
        raise ValueError('EGO_REVISION_SESSION_CHANGED')
    rows=store.all("SELECT details FROM audit WHERE run_id=? AND event='TEACHING_DRAFT_CHECKED'",(parent['id'],))
    if len(rows)!=1 or sha256(rows[0][0].encode()).hexdigest()!=link['check_sha256']:
        raise ValueError('EGO_REVISION_CHECK_CHANGED')
    if revision_prompt(json.loads(rows[0][0]))!=link['prompt']:
        raise ValueError('EGO_REVISION_PROMPT_CHANGED')
    return original


def revision_prompt(check):
    flags=check.get('output',{}).get('automatic_flags')
    if check.get('status')!='REVIEW_REQUIRED' or not isinstance(flags,list) or not 0<len(flags)<=20:
        raise ValueError('EGO_REVISION_CHECK_FLAGS_REQUIRED')
    lines=['请按本会话已上传的教学原文修订上一份讲解。以下为检查器原文，请逐项对照学生原图处理；不确定的不要编造。',
           '请重新给出本题完整的自然讲解，不输出检查报告，不声称学生已收到旧稿。',
           '涉及空前、空后等位置时，把实际逐字英文短引文放在中文双引号“……”内；不能只给没有引号的英文或中文位置复述。']
    for flag in flags:
        if not all(isinstance(flag.get(k),str) and 0<len(flag[k])<=4000 for k in ('message','excerpt')):
            raise ValueError('EGO_REVISION_CHECK_FLAGS_REQUIRED')
        lines.extend(['检查提示：'+flag['message'],'原稿片段：'+flag['excerpt']])
    return '\n'.join(lines)


def prepare_revision(store,parent_run_id,*,space_id=None,page=None):
    from .automatic_preparation import _source_review
    from .ego_generation import EgoDeepSeekGenerator
    from .workflow import Workflow
    with store.transaction():
        prior=store.all("SELECT details FROM audit WHERE run_id=? AND event='EGO_REVISION_PREPARED'",(parent_run_id,))
        if prior:
            if len(prior)!=1:raise ValueError('EGO_REVISION_HISTORY_CHANGED')
            child=json.loads(prior[0][0])['run_id']
            row=store.one('SELECT input_json FROM runs WHERE id=?',(child,))
            if not row:raise ValueError('EGO_REVISION_HISTORY_CHANGED')
            snapshot=json.loads(row[0])
            if ((space_id is not None and snapshot['ego_browser']['space_id']!=space_id)
                    or (page is not None and snapshot['ego_browser']['page']!=page)):
                raise ValueError('EGO_FROZEN_BROWSER_CHANGED')
            revision_source(store,snapshot)
            return child
        parent=store.one('SELECT * FROM runs WHERE id=?',(parent_run_id,))
        if not parent or parent['state']!='REJECTED' or parent['error']!='ANSWER_DRAFT_CHECK_REQUIRES_REVIEW':
            raise ValueError('EGO_REVISION_REJECTED_PARENT_REQUIRED')
        original=json.loads(parent['input_json'])
        if original.get('ego_revision'):raise ValueError('EGO_REVISION_BUDGET_EXHAUSTED')
        task=store.one('SELECT * FROM operator_tasks WHERE run_id=?',(parent_run_id,))
        if not task:raise ValueError('EGO_REVIEWED_SOURCE_REQUIRED')
        _source_review(store,task['id'],allow_ego=True,allow_rejected=True)
        checks=store.all("SELECT details FROM audit WHERE run_id=? AND event='TEACHING_DRAFT_CHECKED'",(parent_run_id,))
        if len(checks)!=1:raise ValueError('EGO_REVISION_CHECK_FLAGS_REQUIRED')
        check=json.loads(checks[0][0]);prompt=revision_prompt(check)
        browser=original['ego_browser']
        generator=EgoDeepSeekGenerator(space_id if space_id is not None else browser['space_id'],
            browser['evidence_dir'],page=page if page is not None else browser['page'],
            policy=original.get('ego_policy','DIRECT_ORIGINAL'))
        # Nested transaction support is already used by OperatorTasks.freeze.
        from .operator_tasks import _NestedStore
        workflow=Workflow(_NestedStore(store),generation_adapter=generator,teaching_manifest=task['manifest_path'])
        child=workflow.start(parent['turn_id'])
        snapshot=json.loads(store.one('SELECT input_json FROM runs WHERE id=?',(child,))[0])
        if 'operator_test' in original:snapshot['operator_test']=original['operator_test']
        capture=json.loads(store.one("SELECT details FROM audit WHERE run_id=? AND event='EGO_TEACH_CAPTURED'",(parent_run_id,))[0])
        snapshot['ego_revision']={'parent_run_id':parent_run_id,'draft_sha256':check['draft_sha256'],
            'capture_sha256':capture['sha256'],'check_sha256':sha256(checks[0][0].encode()).hexdigest(),'prompt':prompt}
        revision_source(store,snapshot)
        store.execute('UPDATE runs SET input_json=? WHERE id=?',(encode(snapshot),child))
        store.execute('UPDATE operator_tasks SET run_id=? WHERE id=?',(child,task['id']))
        store.execute('INSERT INTO audit(run_id,event,details,created_at) VALUES(?,?,?,?)',
            (parent_run_id,'EGO_REVISION_PREPARED',encode({'run_id':child,'maximum_revisions':1,
                'original_browser':browser,'revision_browser':generator.browser_binding()}),now()))
        return child
