"""Classify uncertainty causes without changing SEND_UNKNOWN or retry rights."""
import re

from .error_catalog import describe


def evaluate(conversation,before,after,matches,floor):
    text,confidence=conversation.read_bubble(after) if after['boxes'] else ('',0)
    checks=dict(own_bubble_present=bool(after['boxes']),editor_empty=not after['editor_text'],
        text_clear=confidence>=floor,body_matches=bool(text and matches(text)),unique_context=None)
    if all(checks[k] for k in ('own_bubble_present','editor_empty','text_clear','body_matches')):
        # Retain the actual complete new-bubble reading. Context verification
        # must use this same capture and caller's checked floor, rather than
        # silently imposing a second, length-dependent answer threshold.
        after['new_bubble_readback']=dict(text=text,confidence=confidence,minimum_confidence=floor,
            frame_sha256=after.get('sha256'),box=after['boxes'][-1])
        checks['unique_context']=bool(conversation.appended(before,after) or conversation.appended_with_ocr_anchors(before,after)
            or (getattr(conversation,'read_old_context_text',True) is False
                and conversation.appended_with_viewport_pixels(before,after)))
    ordered=(('own_bubble_present','READBACK_OWN_BUBBLE_MISSING'),('editor_empty','READBACK_EDITOR_NOT_EMPTY'),
        ('text_clear','READBACK_TEXT_UNCLEAR'),('body_matches','READBACK_BODY_MISMATCH'),
        ('unique_context','READBACK_CONTEXT_NOT_UNIQUE'))
    reasons=[reason for field,reason in ordered if checks[field] is False]
    if not reasons and any(value is not True for value in checks.values()):reasons=['READBACK_EVIDENCE_INCOMPLETE']
    return dict(confirmed=all(value is True for value in checks.values()),text=text,confidence=confidence,
        checks=checks,readback_reason=reasons[0] if reasons else None,failure_reasons=reasons)


def unconfirmed_exception(error,simulated,coarse='RECOVERY_CHECK_FAILED'):
    raw=str(error);safe=raw if re.fullmatch(r'[A-Z][A-Z0-9_]{1,159}',raw) else type(error).__name__
    target={'WECOM_BOUND_HEADER_CHANGED','WECOM_BOUND_ACCOUNT_CHANGED','ACTUAL_GROUP_SOURCE_REQUIRED',
        'FORMAL_NATIVE_GROUP_BINDING_CHANGED','ORIGINAL_BOUND_BACKGROUND_GROUP_TASK_REQUIRED','BACKGROUND_SEND_INTENT_CHANGED'}
    reason=('SEND_EXECUTION_INTERRUPTED' if coarse=='SEND_EXCEPTION' else
        'READBACK_TIMEOUT' if isinstance(error,TimeoutError) else
        'READBACK_TARGET_UNVERIFIED' if safe in target else 'READBACK_EXCEPTION')
    return dict(confirmed=False,simulated=simulated,reason=coarse,readback_reason=reason,
        source_error=safe,diagnostic=describe(reason,'delivery'))


def saved_reason(evidence):
    value=evidence
    for _ in range(4):
        if not isinstance(value,dict):break
        reason=value.get('readback_reason') or value.get('reason')
        if reason:return reason
        value=value.get('receipt')
    return 'READBACK_EVIDENCE_INCOMPLETE'
