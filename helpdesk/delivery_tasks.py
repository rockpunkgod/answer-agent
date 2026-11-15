"""Independent ACK/answer send tasks over the existing Outbox and audit records.

Outbox is the sole delivery ledger. Retry deadlines and attempts survive restart
in its existing audit stream; no second completion table or task framework.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from typing import ClassVar

from .delivery import RetryablePreflightFailure
from .locking import resource_lock
from .workflow import Workflow


@dataclass(frozen=True)
class AckTask:
    outbox_id: str
    message_id: str
    binding_id: str
    state: str
    kind: ClassVar[str] = 'ACK'


@dataclass(frozen=True)
class AnswerTask:
    outbox_id: str
    message_id: str
    binding_id: str
    state: str
    turn_id: str
    question_version: str
    context_revision: int
    kind: ClassVar[str] = 'ANSWER'


def task_for(row):
    common = [row[k] for k in ('id', 'message_id', 'binding_id', 'state')]
    if row['purpose'] == 'ACK':
        return AckTask(*common)
    if row['purpose'] in ('ANSWER', 'CORRECTION'):
        return AnswerTask(*common, *[row[k] for k in ('turn_id', 'question_version', 'context_revision')])
    raise ValueError('Only ACK and answer tasks are eligible')


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    initial_retry_seconds: int = 5
    max_retry_seconds: int = 60

    def __post_init__(self):
        if (type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 5
                or type(self.initial_retry_seconds) is not int or not 1 <= self.initial_retry_seconds <= 60
                or type(self.max_retry_seconds) is not int
                or not self.initial_retry_seconds <= self.max_retry_seconds <= 300):
            raise ValueError('Invalid bounded delivery retry policy')


class AutomaticDelivery:
    def __init__(self, store, desktop, *, policy=None, ack_source_validator=None,
                 pause_requested=lambda: False,
                 part_interval_seconds=0,
                 clock=lambda: datetime.now(timezone.utc)):
        if type(part_interval_seconds) is not int or not 0<=part_interval_seconds<=3600:
            raise ValueError('INVALID_ANSWER_PART_INTERVAL')
        self.store = store
        self.flow = Workflow(store, desktop=desktop)
        self.policy = policy or RetryPolicy()
        self.ack_source_validator = ack_source_validator
        self.clock = clock
        self.pause_requested = pause_requested
        self.part_interval_seconds=part_interval_seconds
        self.lock_path = store.path + '.automatic-delivery.lock'
        from .mcp_group_delivery import MCPGroupDesktop
        if isinstance(desktop, MCPGroupDesktop):
            desktop.guard = self._guard
            desktop.native_pause_requested = pause_requested

    def _guard(self, message):
        if self.pause_requested() or self.flow._stopped():
            raise ValueError('AUTOMATIC_DELIVERY_PAUSED')
        row = self.store.one('SELECT * FROM outbox WHERE id=?', (message.batch_outbox_id or message.outbox_id,))
        if not row or row['state'] not in ('PENDING', 'SENDING'):
            raise ValueError('AUTOMATIC_DELIVERY_STATE_CHANGED')
        if self.flow._delivery_mode(row) != 'AUTO':
            raise ValueError('AUTOMATIC_DELIVERY_POLICY_CHANGED')
        if self.flow._validate(row) != message:
            raise ValueError('AUTOMATIC_DELIVERY_BINDING_CHANGED')
        self._source(row)
        if row['purpose'] in ('ANSWER', 'CORRECTION'):
            self.flow._require_confirmed_ack(row['turn_id'], require_real=True)

    def _clock(self):
        value = self.clock()
        if not isinstance(value, datetime) or value.utcoffset() is None:
            raise ValueError('Delivery clock must be timezone-aware')
        return value

    def _event(self, row, event, details):
        self.flow._event(event, outbox=row['id'], run=row['run_id'], details=details)

    def _retry(self, row):
        from .delivery_batches import attempt_part
        part = attempt_part(self.store, row)
        attempts = self.store.one("""SELECT COUNT(*) FROM audit WHERE outbox_id=? AND event='TASK_SEND_STARTED'
            AND COALESCE(json_extract(details,'$.part_number'),1)=?""", (row['id'], part))[0]
        # Waiting for a busy resource never entered Workflow.dispatch. Retain
        # every event, but do not spend a bounded send attempt on that wait.
        # A real SEND_STARTED in the interval always prevents this exception.
        events=self.store.all('''SELECT rowid AS recorded_order,event,details FROM audit WHERE outbox_id=?
            AND event IN ('TASK_SEND_STARTED','TASK_SEND_RETRY_SCHEDULED','TASK_SEND_NEEDS_ATTENTION','SEND_STARTED',
                'SEND_PREFLIGHT_FAILED','TASK_SEND_PREFLIGHT_RETRY_AUTHORIZED') ORDER BY rowid''',(row['id'],))
        waiting=None;entered=False;excluded=set();preflight=None
        for event in events:
            data=json.loads(event['details'])
            if event['event']=='TASK_SEND_STARTED':
                waiting=event['recorded_order'] if data.get('part_number',1)==part else None;entered=False;preflight=None
            elif event['event']=='SEND_STARTED':entered=True
            elif (event['event']=='SEND_PREFLIGHT_FAILED' and waiting is not None and not entered
                    and data.get('submission_attempted') is False):preflight=data
            elif (event['event']=='TASK_SEND_PREFLIGHT_RETRY_AUTHORIZED' and row['purpose']!='ACK'
                    and waiting is not None and not entered and preflight
                    and data.get('submission_attempted') is False
                    and data.get('previous_reason')==preflight.get('reason')):
                # An explicitly repaired, proven pre-input wait did not type
                # or submit this part. Real input failures retain the budget;
                # send intent/unknown outcomes can never take this branch.
                excluded.add(waiting)
            elif (waiting is not None and not entered and data.get('part_number',1)==part
                    and data.get('reason')=='DESKTOP_BUSY' and data.get('submission_attempted') is False):
                excluded.add(waiting)
        attempts-=len(excluded)
        # A separately verified preparation-only exception is also not an
        # input/send attempt. Genuine intent or unknown outcomes never qualify.
        for resolved in self.store.all("SELECT details FROM audit WHERE outbox_id=? AND event='NATIVE_PREPARATION_ONLY_CONFIRMED'",(row['id'],)):
            data=json.loads(resolved[0])
            if data.get('part_number')!=part:continue
            from .native_group_delivery import NativeGroupDelivery
            if not NativeGroupDelivery.verify_unsubmitted(data.get('proof',{})):
                raise ValueError('NATIVE_NON_SUBMISSION_PROOF_INVALID')
            if data['task_start_id'] not in excluded:
                excluded.add(data['task_start_id']);attempts-=1
        latest = self.store.one("""SELECT event,details FROM audit WHERE outbox_id=? AND event LIKE 'TASK_SEND_%'
            AND COALESCE(json_extract(details,'$.part_number'),1)=? ORDER BY rowid DESC LIMIT 1""", (row['id'], part))
        value = json.loads(latest['details']) if latest else {}
        return attempts, latest['event'] if latest else None, value

    def snapshot(self):
        from .message_sla import message_sla
        sla={item['message_id']:item for item in message_sla(self.store,as_of=self._clock().isoformat())}
        result = {'ack_tasks': [], 'answer_tasks': [], 'simulation': self.flow.desktop.simulated,
                  'answer_review_required': self.flow._answer_review_required()}
        for row in self.store.all("""SELECT * FROM outbox WHERE purpose IN ('ACK','ANSWER','CORRECTION')
                ORDER BY CASE state WHEN 'SEND_UNKNOWN' THEN 0 WHEN 'SENDING' THEN 1 WHEN 'PENDING' THEN 2
                WHEN 'FAILED' THEN 3 ELSE 4 END,rowid DESC LIMIT 250"""):
            task = task_for(row)
            binding = self.store.one('SELECT group_key,display_name FROM bindings WHERE id=?', (task.binding_id,))
            attempts, event, metadata = self._retry(row)
            item = {'task_id': task.outbox_id, 'kind': task.kind, 'message_id': task.message_id,
                    'binding_id': task.binding_id, 'state': task.state, 'delivery_mode': self.flow._delivery_mode(row),
                    'attempts': attempts, 'next_attempt_at': metadata.get('next_attempt_at'),
                    'last_error': row['last_error'], 'retry_state': event,
                    'review_status': row['review_status'], 'content': row['body'],
                    'question_version': row['question_version'], 'context_revision': row['context_revision'],
                    'simulated': bool(row['simulated'])}
            item.update(group_key=binding['group_key'] if binding else None,
                        student_name=binding['display_name'] if binding else None)
            if task.kind=='ACK':
                metric=sla.get(task.message_id,{})
                item.update({key:metric.get(key) for key in ('source_sent_at','ack_deadline_at',
                    'ack_remaining_seconds','ack_sla_status','ack_shared_with_outbox_id')})
            from .delivery_batches import progress
            batch = progress(self.store, row)
            if batch:
                item['delivery_batch'] = {'total_parts': len(batch['plan']['parts']),
                    'verified_parts': len(batch['verified']), 'current_part': batch['next_part'],
                    'unknown_part': batch['unknown'], 'complete': batch['next_part'] is None}
                due=self._part_not_before(row,batch)
                item['next_part_not_before']=due.isoformat() if due else None
            result['ack_tasks' if task.kind == 'ACK' else 'answer_tasks'].append(item)
        return result

    def _source(self, row):
        if row['purpose'] != 'ACK':
            return
        if row['body'] != '收到':
            raise ValueError('ACK_BODY_CHANGED')
        if self.ack_source_validator is not None:
            actual = self.ack_source_validator(self.store, row)
        else:
            actual = False
        if self.flow.desktop.simulated is False:
            if actual is not True:
                raise ValueError('ACTUAL_ACK_SOURCE_REQUIRED')
            if row['simulated'] != 0:
                self.store.execute('UPDATE outbox SET simulated=0 WHERE id=?', (row['id'],))
                self._event(row, 'ACK_SOURCE_CONFIRMED_ACTUAL', {'source_message_id': row['message_id']})

    def _part_not_before(self,row,batch=None):
        if not self.part_interval_seconds or row['purpose']=='ACK':return None
        from .delivery_batches import progress
        batch=batch or progress(self.store,row)
        if not batch or not batch['next_part'] or batch['next_part']<=1:return None
        previous=batch['verified'][batch['next_part']-1]
        confirmed=datetime.fromisoformat(previous['confirmed_at'])
        # This is the original durable transport intent time, not a delivery
        # claim. Old receipts without it conservatively use confirmation time.
        submitted=datetime.fromisoformat(previous.get('submission_started_at') or previous['confirmed_at'])
        if submitted.utcoffset() is None or submitted>confirmed:submitted=confirmed
        return submitted+timedelta(seconds=self.part_interval_seconds)

    def _candidate(self):
        for row in self.store.all("""SELECT o.* FROM outbox o JOIN messages m ON m.id=o.message_id
                WHERE o.state IN ('PENDING','FAILED') AND o.purpose IN ('ACK','ANSWER','CORRECTION')
                ORDER BY CASE WHEN o.purpose='ACK' THEN 0 ELSE 1 END,
                CASE WHEN o.purpose='ACK' THEN COALESCE(julianday(m.source_sent_at),julianday(o.created_at))
                     ELSE julianday(o.created_at) END,o.created_at,o.rowid"""):
            if row['purpose'] not in getattr(self.flow.desktop, 'allowed_purposes', ('ACK', 'ANSWER', 'CORRECTION')):
                continue
            accepts = getattr(self.flow.desktop, 'accepts_task', None)
            if callable(accepts) and not accepts(row):
                continue
            if self.flow._delivery_mode(row) != 'AUTO':
                continue
            uncertain=self.store.all('''SELECT u.* FROM outbox u JOIN bindings ub ON ub.id=u.binding_id
                    JOIN bindings candidate ON candidate.id=? WHERE u.state IN ('SENDING','SEND_UNKNOWN')
                    AND ub.group_key=candidate.group_key''',(row['binding_id'],))
            # Keep every unknown untouched. A legacy task outside this sender's
            # current authorized scope must not block fresh authorized tasks;
            # active sends and in-scope uncertainty still block the whole room.
            if any(u['state']=='SENDING' or not callable(accepts) or accepts(u) for u in uncertain):
                continue
            if row['purpose'] != 'ACK' and self.flow._answer_review_required() and row['review_status'] != 'APPROVED':
                continue
            due=self._part_not_before(row)
            if due and self._clock()<due:continue
            attempts, event, metadata = self._retry(row)
            if attempts >= self.policy.max_attempts:
                continue
            if row['state'] == 'FAILED' and event != 'TASK_SEND_RETRY_SCHEDULED':
                continue
            if event == 'TASK_SEND_RETRY_SCHEDULED':
                due = datetime.fromisoformat(metadata['next_attempt_at'])
                if due.utcoffset() is None or self._clock() < due:
                    continue
            return row
        return None

    def _recover_interrupted(self):
        # Only our abandoned sends, never manual work or another active sender.
        rows = self.store.all("""SELECT * FROM outbox WHERE state='SENDING' AND id IN
                (SELECT outbox_id FROM audit WHERE event='TASK_SEND_STARTED')""")
        if not rows:
            return
        with resource_lock(self.flow.desktop.lock_path, timeout=.05):
            for row in rows:
                with self.store.transaction():
                    if self.store.one('SELECT state FROM outbox WHERE id=?', (row['id'],))[0] != 'SENDING':
                        continue
                    self.flow._record_check(row, {'confirmed': False, 'simulated': self.flow.desktop.simulated,
                                                   'reason': 'AUTOMATIC_SENDER_INTERRUPTED'})
                    self._event(row, 'TASK_SEND_NEEDS_ATTENTION', {'reason': 'SEND_UNKNOWN', 'automatic_retry_allowed': False})

    def repair_local_source_preflight(self,outbox_id,*,actor,evidence):
        """Revalidate an old-process SOURCE rebinding stop before any UI call."""
        if not actor.strip() or not evidence.strip():raise ValueError('REPAIR_EVIDENCE_REQUIRED')
        with resource_lock(self.lock_path,timeout=.05),self.store.transaction():
            row=self.store.one('SELECT * FROM outbox WHERE id=?',(outbox_id,))
            if (not row or row['state']!='STALE' or row['last_error']!='ANSWER_SOURCE_CHECK_MISSING_OR_STALE'
                    or row['purpose'] not in ('ANSWER','CORRECTION') or row['sent_at']
                    or self.flow._answer_review_required()):raise ValueError('LOCAL_SOURCE_PREFLIGHT_STOP_REQUIRED')
            run=self.store.one('SELECT state,input_json FROM runs WHERE id=?',(row['run_id'],))
            if (not run or run['state']!='GENERATED' or not json.loads(run['input_json']).get('ego_quality_preparation_recovery')
                    or not self.store.one("SELECT 1 FROM audit WHERE run_id=? AND event='TEACHING_LOCAL_CHECK_REPAIRED'",(row['run_id'],))
                    or self.store.one("SELECT 1 FROM audit WHERE outbox_id=? AND event IN ('SEND_STARTED','TASK_SEND_CONFIRMED','TASK_SEND_PART_CONFIRMED','TASK_SOURCE_CHECK_REPAIRED')",(outbox_id,))
                    or self.store.one('SELECT 1 FROM delivery_checks WHERE outbox_id=?',(outbox_id,))):
                raise ValueError('LOCAL_SOURCE_PREFLIGHT_NOT_PROVEN_UNSUBMITTED')
            stop=self.store.one("SELECT details FROM audit WHERE outbox_id=? AND event='TASK_SEND_NEEDS_ATTENTION' ORDER BY id DESC LIMIT 1",(outbox_id,))
            if not stop or json.loads(stop[0]).get('reason')!=row['last_error']:
                raise ValueError('LOCAL_SOURCE_PREFLIGHT_STOP_PROOF_REQUIRED')
            pending=dict(row,state='PENDING',review_status='NOT_REQUIRED',last_error=None)
            self._source(pending);self.flow._validate(pending,approval=False,transport=False)
            self.flow.desktop.authorize(self.flow._bound(pending))
            self._event(row,'TASK_SOURCE_CHECK_REPAIRED',dict(actor=actor,evidence=evidence,
                previous_reason=row['last_error'],submission_attempted=False,input_performed=False))
            self._event(row,'TASK_SEND_RETRY_SCHEDULED',dict(attempt=self._retry(row)[0],part_number=1,
                reason='REPAIRED_LOCAL_SOURCE_CHECK',submission_attempted=False,next_attempt_at=self._clock().isoformat()))
            self.store.execute("UPDATE outbox SET state='PENDING',review_status='NOT_REQUIRED',last_error=NULL WHERE id=?",(outbox_id,))
            return dict(state='RETRY_SCHEDULED',task_id=outbox_id,sent=False)

    def retry_preflight(self, outbox_id, *, actor, evidence):
        """Schedule a repaired ACK or a read-back original native answer draft."""
        if not all(isinstance(v,str) and v.strip() for v in (actor,evidence)):
            raise ValueError('ACK_RETRY_REPAIR_EVIDENCE_REQUIRED')
        with resource_lock(self.lock_path,timeout=.05),self.store.transaction():
            row=self.store.one('SELECT * FROM outbox WHERE id=?',(outbox_id,))
            if not row or row['purpose'] not in ('ACK','ANSWER','CORRECTION') or row['state']!='FAILED':
                raise ValueError('ACK_RETRY_REQUIRES_FAILED_UNSUBMITTED_ACK')
            if row['purpose']=='ACK' and row['body']!='收到':
                raise ValueError('ACK_RETRY_REQUIRES_FAILED_UNSUBMITTED_ACK')
            if row['purpose']!='ACK':
                from .native_group_delivery import NativeGroupDelivery
                from .delivery_batches import part_bound
                bound=part_bound(self.store,row,self.flow._bound(row))
                if not isinstance(self.flow.desktop,NativeGroupDelivery) or not self.flow.desktop._reviewed_draft(bound):
                    raise ValueError('READ_BACK_UNSUBMITTED_NATIVE_ANSWER_DRAFT_REQUIRED')
            accepts=getattr(self.flow.desktop,'accepts_task',None)
            if callable(accepts) and not accepts(row):raise ValueError('ACK_RETRY_TARGET_OUTSIDE_SCOPE')
            attempts,event,_=self._retry(row)
            from .delivery_batches import attempt_part
            current_part=attempt_part(self.store,row)
            start=self.store.one("SELECT id FROM audit WHERE outbox_id=? AND event='TASK_SEND_STARTED' ORDER BY id DESC LIMIT 1",(outbox_id,))
            failure=self.store.one("SELECT id,event,details FROM audit WHERE outbox_id=? AND event IN ('SEND_PREFLIGHT_FAILED','SEND_NOT_SUBMITTED') ORDER BY id DESC LIMIT 1",(outbox_id,))
            proof=json.loads(failure['details']) if failure else {}
            resource=self.store.one("SELECT details FROM audit WHERE outbox_id=? AND event='TASK_SEND_NEEDS_ATTENTION' ORDER BY id DESC LIMIT 1",(outbox_id,))
            resource=json.loads(resource[0]) if resource else {}
            resource_only=(row['purpose']!='ACK' and start and resource.get('reason')=='DESKTOP_BUSY'
                and resource.get('submission_attempted') is False and row['last_error']=='AUTOMATIC_SEND_RETRIES_EXHAUSTED'
                and not self.store.one("SELECT 1 FROM audit WHERE outbox_id=? AND event='SEND_STARTED' AND id>?",(outbox_id,start['id'])))
            if (not start or not failure or (not resource_only and failure['id']<=start['id']) or event!='TASK_SEND_NEEDS_ATTENTION'
                    or not 0<attempts<self.policy.max_attempts or proof.get('submission_attempted') is not False
                    or (not resource_only and proof.get('reason')!=row['last_error']) or row['sent_at']
                    or self.store.one("SELECT 1 FROM audit WHERE outbox_id=? AND (event='TASK_SEND_CONFIRMED' OR event='TASK_SEND_PART_CONFIRMED' AND COALESCE(json_extract(details,'$.part_number'),1)>=? OR event='SEND_STARTED' AND id>?)",(outbox_id,current_part,failure['id'] if failure else 0))
                    or self.store.one("SELECT 1 FROM delivery_checks WHERE outbox_id=? AND status IN ('SEND_UNKNOWN','SENT_UI_CONFIRMED')",(outbox_id,))):
                raise ValueError('ACK_RETRY_NOT_PROVEN_UNSUBMITTED_OR_LIMIT_REACHED')
            self._source(row)
            from .delivery_batches import attempt_part
            part_number=attempt_part(self.store,row)
            self._event(row,'TASK_SEND_PREFLIGHT_RETRY_AUTHORIZED',dict(actor=actor,evidence=evidence,
                previous_reason=row['last_error'],submission_attempted=False))
            self._event(row,'TASK_SEND_RETRY_SCHEDULED',dict(attempt=attempts,part_number=part_number,
                reason='REPAIRED_PREFLIGHT',submission_attempted=False,next_attempt_at=self._clock().isoformat(),
                resume_existing_draft=failure['event']=='SEND_NOT_SUBMITTED'))
            return {'state':'RETRY_SCHEDULED','task_id':outbox_id,'sent':False}

    def _finish_attempt(self, row, attempt, state, *, retryable=False, reason=None, part_number=1):
        resource_waits=0
        if reason=='DESKTOP_BUSY':
            resource_waits=1+self.store.one('''SELECT COUNT(*) FROM audit WHERE outbox_id=?
                AND event IN ('TASK_SEND_RETRY_SCHEDULED','TASK_SEND_NEEDS_ATTENTION')
                AND COALESCE(json_extract(details,'$.part_number'),1)=?
                AND json_extract(details,'$.reason')='DESKTOP_BUSY'
                AND json_extract(details,'$.submission_attempted')=0''',(row['id'],part_number))[0]
        schedule=retryable and (resource_waits<self.policy.max_attempts if reason=='DESKTOP_BUSY' else attempt<self.policy.max_attempts)
        with self.store.transaction():
            if schedule:
                seconds = min(self.policy.initial_retry_seconds * 2 ** (attempt - 1), self.policy.max_retry_seconds)
                self._event(row, 'TASK_SEND_RETRY_SCHEDULED', {
                    'attempt': attempt, 'part_number': part_number, 'reason': reason, 'submission_attempted': False,
                    'next_attempt_at': (self._clock() + timedelta(seconds=seconds)).isoformat()})
            else:
                if retryable and state == 'PENDING':
                    state = 'FAILED'
                    self.store.execute("UPDATE outbox SET state='FAILED',last_error='AUTOMATIC_SEND_RETRIES_EXHAUSTED' WHERE id=?", (row['id'],))
                event = ('TASK_SEND_CONFIRMED' if state == 'SENT_UI_CONFIRMED' else
                         'TASK_SEND_PART_CONFIRMED' if state == 'PART_DELIVERED' else 'TASK_SEND_NEEDS_ATTENTION')
                self._event(row, event, {'attempt': attempt, 'part_number': part_number, 'state': state, 'reason': reason,
                                        'automatic_retry_allowed': False,
                                        **({'submission_attempted':False,'resource_waits':resource_waits} if reason=='DESKTOP_BUSY' else {})})
                if retryable:
                    self.flow._human(row['message_id'], 'AUTOMATIC_SEND_RETRIES_EXHAUSTED:' + row['id'])
        return {'task_id': row['id'], 'kind': task_for(row).kind, 'state': state, 'attempt': attempt, 'part_number': part_number,
                'retry_scheduled': schedule}

    def tick(self):
        """Dispatch one due task; long teaching generation never owns this loop."""
        try:
            with resource_lock(self.lock_path, timeout=.05):
                if self.pause_requested() or self.flow._stopped():
                    return {'state': 'STOPPED'}
                self._recover_interrupted()
                unknowns = self.store.all("""SELECT * FROM outbox WHERE state='SEND_UNKNOWN'
                    AND id IN (SELECT outbox_id FROM audit WHERE event='TASK_SEND_STARTED')""")
                accepts=getattr(self.flow.desktop,'accepts_task',None)
                unknown=next((row for row in unknowns if not callable(accepts) or accepts(row)),None)
                row = self._candidate()
                if row is None:
                    if unknown:
                        return {'state': 'NEEDS_ATTENTION', 'task_id': unknown['id'], 'automatic_retry_allowed': False}
                    return {'state': 'IDLE'}
                try:
                    with self.store.transaction():
                        self._source(row)
                except (ValueError, OSError):
                    with self.store.transaction():
                        self.store.execute("UPDATE outbox SET state='FAILED',last_error='ACK_SOURCE_REQUIRES_REVIEW' WHERE id=?", (row['id'],))
                        self.flow._human(row['message_id'], 'ACK_SOURCE_REQUIRES_REVIEW')
                        self._event(row, 'TASK_SEND_NEEDS_ATTENTION', {'reason': 'ACK_SOURCE_REQUIRES_REVIEW'})
                    return {'state': 'FAILED', 'task_id': row['id'], 'kind': 'ACK'}
                previous_attempts,_,retry_metadata=self._retry(row)
                attempt = previous_attempts + 1
                from .delivery_batches import attempt_part
                part_number = attempt_part(self.store, row)
                with self.store.transaction():
                    if row['state'] == 'FAILED':
                        self.store.execute("UPDATE outbox SET state='PENDING',last_error=NULL WHERE id=?", (row['id'],))
                    self._event(row, 'TASK_SEND_STARTED', {'kind': task_for(row).kind, 'attempt': attempt, 'part_number': part_number})
                try:
                    self.flow.desktop.resume_existing_draft=retry_metadata.get('resume_existing_draft') is True
                    state = self.flow.dispatch(row['id'])
                except Exception as exc:
                    current = self.store.one('SELECT * FROM outbox WHERE id=?', (row['id'],))
                    if (isinstance(exc, TimeoutError) and str(exc) == 'Resource busy; bounded wait expired'
                            and current['state'] == 'PENDING'):
                        return self._finish_attempt(row, attempt, 'PENDING', retryable=True, reason='DESKTOP_BUSY', part_number=part_number)
                    with self.store.transaction():
                        if current['state'] == 'SENDING':
                            state = self.flow._record_check(current, {'confirmed': False,
                                'simulated': self.flow.desktop.simulated, 'reason': 'AUTOMATIC_DISPATCH_INTERRUPTED'})
                        elif current['state'] == 'PENDING':
                            state = 'FAILED'
                            self.store.execute("UPDATE outbox SET state='FAILED',last_error='AUTOMATIC_DISPATCH_FAILED' WHERE id=?", (row['id'],))
                            self.flow._human(row['message_id'], 'AUTOMATIC_DISPATCH_REQUIRES_REVIEW:' + row['id'])
                        else:
                            state = current['state']
                    return self._finish_attempt(current, attempt, state, reason='AUTOMATIC_DISPATCH_FAILED', part_number=part_number)
                current = self.store.one('SELECT * FROM outbox WHERE id=?', (row['id'],))
                proof = self.store.one("SELECT details FROM audit WHERE outbox_id=? AND event='SEND_PREFLIGHT_FAILED' ORDER BY rowid DESC LIMIT 1", (row['id'],))
                evidence = json.loads(proof[0]) if proof else {}
                retryable = (state == 'FAILED' and evidence.get('retryable') is True
                             and evidence.get('submission_attempted') is False
                             and current['last_error'] in RetryablePreflightFailure.CODES)
                return self._finish_attempt(current, attempt, state, retryable=retryable, reason=current['last_error'], part_number=part_number)
        except TimeoutError as exc:
            if str(exc) != 'Resource busy; bounded wait expired':
                raise
            return {'state': 'DISPATCHER_BUSY'}


def collector_ack_validator(collector, *, self_sender_ids=(), teacher_sender_ids=(), ack_room_names=None):
    """ACK admission is independent of question clarity and teaching readiness."""
    from .collector_dispatch import ack_room_scope
    allowed_names = ack_room_scope(ack_room_names)
    def validate(store, outbox):
        from .collector_dispatch import CollectorDispatcher
        reader = CollectorDispatcher.__new__(CollectorDispatcher)
        reader.collector, reader.business = collector, store
        reader.self_sender_ids, reader.teacher_sender_ids = frozenset(self_sender_ids), frozenset(teacher_sender_ids)
        task = store.one('SELECT * FROM collector_answer_tasks WHERE business_message_id=?', (outbox['message_id'],))
        receipt = store.one('SELECT * FROM messages WHERE id=?', (outbox['message_id'],))
        if (not task or task['mode'] != 'LIVE' or task['state'] not in ('ACK_QUEUED', 'RESOLVED')
                or not receipt or receipt['binding_id'] != outbox['binding_id'] or not receipt['source_sent_at']):
            raise ValueError('Verified LIVE original ACK receipt required')
        with collector.connect() as db:
            source = reader._checked_source(db, task, reader._receipt_transport(receipt), promotion=not task['incoming_json'])
        if allowed_names is not None and source["room_name"] not in allowed_names:
            raise ValueError("GROUP_OUTSIDE_ACK_SCOPE")
        raw = json.loads(source['raw_payload'])
        return not (isinstance(raw, dict) and (raw.get('simulated') is True or raw.get('fixture') is True))
    return validate
