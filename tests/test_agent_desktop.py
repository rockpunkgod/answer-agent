"""Anonymous subprocess/UI fixtures only; no real desktop or model calls."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from PIL import Image, ImageDraw

from helpdesk.agent_desktop import AgentDesktopObserver
from helpdesk.unread_wakeup import UnreadWakeMonitor
from tests.test_unread_wakeup import reviewed


class BackgroundObservationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.binary=self.root/'agent-desktop.exe'
        self.binary.write_bytes(b'anonymous executable fixture')
        Path(str(self.binary)+'.sha256').write_text(sha256(self.binary.read_bytes()).hexdigest())
        self.window={'id':'w-1','pid':42,'process_instance':'anonymous-process-generation',
            'app_name':'WXWork.exe','title':'企业微信','bounds':{'x':0,'y':0,'width':200,'height':100},
            'minimized':False,'visible':True}
        self.windows=[self.window];self.after=None;self.calls=[];self.complete=True;self.error=None
        self.marker=Mock(return_value={'handle':99,'pid':9})
        self.observer=AgentDesktopObserver(self.root,executable=self.binary,runner=self.run_process,foreground=self.marker)

    def run_process(self,argv,**kwargs):
        self.calls.append((argv,kwargs));command=argv[1]
        if self.error is not None:raise self.error
        if command=='list-windows':
            count=sum(call[0][1]=='list-windows' for call in self.calls)
            data=self.after if self.after is not None and count>1 else self.windows
        elif command=='snapshot':
            data={'app':'WXWork.exe','window':{'id':'w-1'},'complete':self.complete,'ref_count':1,
                  'tree':{'role':'window','children':[{'role':'text','name':'anonymous heading'}]}}
        elif command=='screenshot':
            target=Path(argv[-1]);image=Image.new('RGB',(200,100),'white')
            ImageDraw.Draw(image).rectangle([12,12,25,25],fill=(240,40,50));image.save(target)
            data={'path':str(target),'format':'png','width':200,'height':100,'scale_factor':1}
        else:self.fail('Unexpected action: '+command)
        value={'version':'2.6','ok':True,'command':command,'data':deepcopy(data)}
        return SimpleNamespace(returncode=0,stdout=json.dumps(value).encode(),stderr=b'')

    def test_headless_snapshot_is_bound_to_one_window_and_rechecked(self):
        result=self.observer.observe()
        self.assertEqual(result['status'],'BACKGROUND_WINDOW_OBSERVED')
        self.assertTrue(result['foreground_unchanged'])
        self.assertFalse(result['activation_performed']);self.assertFalse(result['chat_verified'])
        self.assertEqual([call[0][1] for call in self.calls],['list-windows','snapshot','list-windows'])
        for argv,options in self.calls:
            self.assertNotIn('--headed',argv);self.assertFalse(options['shell'])
            self.assertTrue(Path(options['env']['AGENT_DESKTOP_HOME']).is_relative_to(self.root/'data/private'))

    def test_minimized_app_never_restores_or_reports_no_new_messages(self):
        self.window['minimized']=True
        result=self.observer.observe(capture=True)
        self.assertEqual(result['status'],'FOCUS_REQUIRED')
        self.assertEqual(result['reason'],'WINDOW_MINIMIZED')
        self.assertTrue(result['foreground_unchanged']);self.assertFalse(result['messages_collected'])
        self.assertEqual(len(self.calls),1)

    def test_ambiguous_windows_stop_and_explicit_handle_remains_scoped(self):
        self.windows.append({**self.window,'id':'w-2'})
        self.assertEqual(self.observer.observe()['reason'],'WINDOW_AMBIGUOUS')
        self.calls.clear()
        self.assertEqual(self.observer.observe(window_handle=1)['window']['id'],'w-1')
        self.assertEqual(self.observer.observe(window_handle=3)['reason'],'WINDOW_NOT_FOUND')

    def test_process_reuse_or_window_move_invalidates_capture(self):
        for change in ({'process_instance':'restarted'},{'bounds':{'x':10,'y':0,'width':200,'height':100}}):
            self.calls.clear();self.after=[{**self.window,**change}]
            result=self.observer.observe(capture=True)
            self.assertEqual(result['status'],'UNAVAILABLE')
            self.assertEqual(result['reason'],'AGENT_DESKTOP_WINDOW_CHANGED')
            self.assertNotIn('capture',result)

    def test_foreground_change_overrides_early_return_and_success(self):
        for minimized in (True,False):
            self.window['minimized']=minimized
            self.marker.side_effect=[{'handle':99,'pid':9},{'handle':100,'pid':9}]
            result=self.observer.observe()
            self.assertEqual(result['status'],'FOCUS_CHANGED')
            self.assertFalse(result['foreground_unchanged']);self.assertFalse(result['chat_verified'])
            self.assertNotIn('capture',result)

    def test_partial_tree_and_timeouts_are_unavailable_not_empty_success(self):
        self.complete=False
        self.assertEqual(self.observer.observe()['reason'],'ACCESSIBILITY_TREE_INCOMPLETE')
        self.error=subprocess.TimeoutExpired('anonymous',12)
        self.assertEqual(self.observer.observe()['reason'],'AGENT_DESKTOP_TIMEOUT')

    def test_tampered_binary_and_forbidden_actions_never_execute(self):
        for command,args in (('set-value',[]),('press',[]),('snapshot',['--headed'])):
            with self.assertRaisesRegex(ValueError,'OBSERVATION_ONLY'):
                self.observer._run(command,args)
        self.assertEqual(self.calls,[])
        self.binary.write_bytes(b'changed')
        self.assertEqual(self.observer.observe()['reason'],'AGENT_DESKTOP_BINARY_HASH_MISMATCH')
        self.assertEqual(self.calls,[])

    def test_polling_reuses_two_cache_files_instead_of_archiving_every_cycle(self):
        for _ in range(4):
            result=self.observer.observe(capture=True)
            self.assertEqual(result['status'],'BACKGROUND_WINDOW_OBSERVED')
            self.assertEqual(result['evidence_scope'],'LATEST_DIAGNOSTIC_ONLY')
            self.assertEqual(sha256(Path(result['capture']['path']).read_bytes()).hexdigest(),result['capture']['sha256'])
        self.assertEqual(len(list(self.observer.directory.glob('*.png'))),1)
        self.assertEqual(len(list(self.observer.directory.glob('*.json'))),1)

    def test_existing_unread_loop_uses_headless_capture_and_only_wakes_collector(self):
        wake=Mock();monitor=UnreadWakeMonitor({**reviewed(),'backend':'AGENT_DESKTOP'},wake,root=self.root)
        monitor.background_observer=self.observer
        monitor.sample_once();monitor.sample_once()
        self.assertEqual(wake.call_count,1)
        self.assertFalse(monitor.snapshot()['can_send'])
        self.assertFalse(monitor.snapshot()['message_source_verified'])
        self.assertNotIn('snapshot',[call[0][1] for call in self.calls])
        self.assertTrue(all(call[0][1] in ('list-windows','screenshot') for call in self.calls))
        self.window['minimized']=True;monitor.sample_once()
        self.assertEqual(monitor.snapshot()['state'],'UNAVAILABLE')
        self.assertIsNone(monitor.snapshot()['unread_hint'])
        self.assertEqual(wake.call_count,1)


if __name__=='__main__':unittest.main()
