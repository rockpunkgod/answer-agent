"""Anonymous second-display input probe only; never a WeCom sender."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import time
from helpdesk.fixed_window_input import FixedWindowInput,AnonymousQtInput,NativeWindowMessages
from helpdesk.runtime_paths import workspace_root


def run_qt_probe(root,pin):
    """Single bounded launch/check/input/readback/close; no Agent branch decisions."""
    pin=pin.resolve();private=(root/'data/private').resolve(strict=True)
    if not pin.is_relative_to(private):raise ValueError('PROBE_PIN_OUTSIDE_APPROVED_ROOT')
    record=pin.with_suffix('.result.json');stderr=pin.with_suffix('.stderr.log')
    if any(path.exists() for path in (pin,record,stderr,pin.with_suffix('.state.json'))):
        raise ValueError('EXISTING_PROBE_EVIDENCE_MUST_NOT_BE_OVERWRITTEN')
    native=NativeWindowMessages(root);before=native.interaction()
    result=dict(status='UNAVAILABLE',scope='REAL_ANONYMOUS_QT_HOST',real_sending=False,
                production_enabled=False,wecom_compatibility='UNVERIFIED',input_attempted=False)
    process=None;target_pin=None
    try:
        if before.get('pressed'):raise ValueError('PHYSICAL_BUTTON_OR_MODIFIER_HELD')
        with stderr.open('x',encoding='utf-8') as errors:
            process=subprocess.Popen([sys.executable,'-X','utf8','-B','-m','tools.fixed_window_qt_probe',
                                      '--pin',str(pin)],cwd=root,stdout=subprocess.DEVNULL,stderr=errors,
                                     creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            deadline=time.monotonic()+10
            while not pin.exists() and process.poll() is None and time.monotonic()<deadline:time.sleep(.05)
            if not pin.exists():raise ValueError('QT_PROBE_HOST_NOT_READY')
            target_pin=json.loads(pin.read_text(encoding='utf-8'))
            if target_pin.get('pid')!=process.pid:raise ValueError('QT_PROBE_CHILD_IDENTITY_CHANGED')
            target=AnonymousQtInput(root,target_pin,driver=native);target._check()
            after=native.interaction()
            result.update(startup_foreground_unchanged=before['foreground']==after['foreground'],
                          startup_pointer_unchanged=before['pointer']==after['pointer'],
                          startup_clipboard_unchanged=before['clipboard_sequence']==after['clipboard_sequence'])
            if before!=after:raise ValueError('QT_PROBE_STARTUP_SYSTEM_INPUT_CHANGED')
            result['input_attempted']=True
            result.update(target.type_text('Qt隔离 test 123'))
    except (ValueError,TimeoutError,OSError) as error:
        result.update(status='UNAVAILABLE',reason=str(error),automatic_retry=False)
    finally:
        if process is not None and process.poll() is None:
            if target_pin is not None:
                try:
                    frame=native.window(target_pin['window_handle'])
                    if (frame['process_id']==process.pid and
                            frame['title']=='Answer Agent Qt input probe '+target_pin['token']):
                        native._message(target_pin['window_handle'],0x10,0,0)  # close only our child
                except (ValueError,TimeoutError,OSError):pass
            try:process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.terminate();process.wait(timeout=2)  # only our own anonymous child
        result['anonymous_host_closed']=process is None or process.poll() is not None
        record.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    return result


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('status','replace-text','move-cursor','qt-type','qt-run'))
    parser.add_argument('--pin',type=Path,required=True)
    parser.add_argument('--text')
    parser.add_argument('--x',type=int);parser.add_argument('--y',type=int)
    args=parser.parse_args(argv);root=workspace_root()
    try:
        if args.action=='qt-run':result=run_qt_probe(root,args.pin)
        else:
            pin=args.pin.resolve(strict=True)
            if not pin.is_relative_to((root/'data/private').resolve(strict=True)):
                raise ValueError('Probe pin must stay in data/private')
            factory=AnonymousQtInput if args.action=='qt-type' else FixedWindowInput
            target=factory(root,json.loads(pin.read_text(encoding='utf-8-sig')))
            if args.action=='status':result=target.status()
            elif args.action=='replace-text':result=target.replace_text(args.text)
            elif args.action=='move-cursor':result=target.move_cursor(args.x,args.y)
            else:result=target.type_text(args.text)
    except (ValueError,TimeoutError,OSError) as error:
        print(json.dumps(dict(status='UNAVAILABLE',reason=str(error),automatic_retry=False,real_sending=False)))
        return 2
    print(json.dumps(result,ensure_ascii=False))
    return 0 if result['status'] in ('VERIFIED','ANONYMOUS_PROBE_VERIFIED') else 2


if __name__=='__main__':raise SystemExit(main())
