"""Resume an already frozen ego teaching run into the original draft/Outbox; never sends."""
import argparse
from contextlib import closing
import json
from pathlib import Path

from helpdesk.ego_generation import run_existing
from helpdesk.storage import Store


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database',type=Path,required=True)
    parser.add_argument('--run',required=True)
    parser.add_argument('--space',type=int,required=True)
    parser.add_argument('--page',default='p1')
    parser.add_argument('--evidence-dir',type=Path)
    parser.add_argument('--capture-only',action='store_true')
    parser.add_argument('--revise-rejected',action='store_true',help='Prepare at most one revision of a checker-rejected draft in its original session')
    parser.add_argument('--repair-unsubmitted-browser',action='store_true',help='Prepare one proven PREPARING first-match replacement only; never submits or generates')
    parser.add_argument('--review-captured-draft',action='store_true',help='Prepare the missing quality review of a captured advisory-only rejected draft; never submits or generates')
    parser.add_argument('--resume-local-check',action='store_true',help='Resume only a proven local SOURCE rebinding failure using retained captures; no browser call or send')
    parser.add_argument('--repair-unsubmitted-quality',action='store_true',help='Prepare one proven login-before-submit quality recovery in an observed replacement space; no model call or send')
    args=parser.parse_args()
    preparation=args.repair_unsubmitted_browser or args.review_captured_draft or args.resume_local_check or args.repair_unsubmitted_quality
    if sum((args.repair_unsubmitted_browser,args.review_captured_draft,args.resume_local_check,args.repair_unsubmitted_quality))>1:
        parser.error('Choose one preparation/recovery mode')
    if preparation and (args.capture_only or args.revise_rejected or args.repair_unsubmitted_browser and args.review_captured_draft):
        parser.error('Browser repair cannot be combined with generation/revision modes')
    if preparation and args.evidence_dir is not None:
        parser.error('Browser repair uses only the original frozen evidence directory')
    if not preparation and args.evidence_dir is None:
        parser.error('--evidence-dir is required for generation/capture')
    with closing(Store(args.database.resolve(strict=True))) as store:
        if args.repair_unsubmitted_quality:
            from helpdesk.ego_revision import replace_unsubmitted_quality
            print(json.dumps(replace_unsubmitted_quality(store,args.run,space_id=args.space,page=args.page),ensure_ascii=False));return
        if args.resume_local_check:
            from helpdesk.workflow import Workflow
            from helpdesk.reviewed_question_queue import advance
            result=Workflow(store).resume_captured_local_check(args.run)
            task=store.one('SELECT id FROM operator_tasks WHERE run_id=?',(args.run,))
            if task and result.get('outbox_id'):advance(store,task[0])
            print(json.dumps(result,ensure_ascii=False));return
        if args.review_captured_draft:
            from helpdesk.ego_revision import prepare_captured_draft_review
            print(json.dumps(prepare_captured_draft_review(store,args.run,space_id=args.space,page=args.page),ensure_ascii=False))
            return
        if args.repair_unsubmitted_browser:
            from helpdesk.ego_revision import prepare_unsubmitted_browser_recovery
            result=prepare_unsubmitted_browser_recovery(store,args.run,space_id=args.space,page=args.page)
            print(json.dumps(result,ensure_ascii=False))
            return
        if args.revise_rejected:
            from helpdesk.ego_revision import prepare_revision
            args.run=prepare_revision(store,args.run,space_id=args.space,page=args.page)
        result=run_existing(store,args.run,args.space,args.evidence_dir,page=args.page,capture_only=args.capture_only)
    print(json.dumps(result,ensure_ascii=False))


if __name__=='__main__':
    main()
