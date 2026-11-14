"""Guard/failure tests only; native proof is run separately on display two."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import Mock,patch
from helpdesk.fixed_window_input import FixedWindowInput,AnonymousQtInput
from tools.fixed_window_input import run_qt_probe


class Driver:
    def __init__(self,token):
        self.frames={1:dict(handle=1,process_id=9,title='Answer Agent input probe '+token,
            left=3200,top=1200,width=650,height=300,root_handle=1,control_class='form'),
            2:dict(handle=2,process_id=9,title='',left=3224,top=1285,width=580,height=32,
            root_handle=1,control_class='WindowsForms10.EDIT.test'),
            3:dict(handle=3,process_id=9,title='Answer Agent cursor '+token,left=3350,top=1330,
            width=24,height=32,root_handle=3,control_class='form')}
        self.system=dict(foreground=100,pointer=[10,10],clipboard_sequence=5)
        self.value='before';self.writes=0;self.timeout=False;self.changed_system=False;self.bad_readback=False
    def window(self,h):return dict(self.frames[h])
    def interaction(self):return deepcopy(self.system)
    def replace_text(self,h,text):
        self.writes+=1
        if self.timeout:raise TimeoutError('WINDOW_MESSAGE_RESULT_UNKNOWN')
        self.value=text
        if self.changed_system:self.system['foreground']=1
    def text(self,h):return 'wrong' if self.bad_readback else self.value
    def move_overlay(self,h,x,y):self.frames[h].update(left=x,top=y)


class FixedWindowTests(TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.pin=dict(purpose='ANONYMOUS_INPUT_PROBE',token='a'*32,pid=9,window_handle=1,
                      edit_handle=2,cursor_handle=3,display_bounds=[2560,886,5120,2486])
        self.driver=Driver(self.pin['token']);self.backend=FixedWindowInput(Path(self.tmp.name),self.pin,driver=self.driver)

    def test_exact_readback_preserves_system_state_without_claiming_qt_or_keyboard_virtualization(self):
        result=self.backend.replace_text('输入隔离 test 123')
        self.assertEqual(result['status'],'VERIFIED');self.assertEqual(self.driver.writes,1)
        self.assertTrue(result['foreground_unchanged']);self.assertTrue(result['system_pointer_unchanged'])
        self.assertTrue(result['clipboard_unchanged']);self.assertFalse(result['modifiers_virtualized'])
        self.assertEqual(self.backend.status()['qt_compatibility'],'UNVERIFIED')

    def test_identity_parent_class_and_screen_mismatch_stop_before_any_write(self):
        for handle,field,value in ((1,'process_id',10),(2,'root_handle',99),(2,'control_class','QtWindow'),(1,'left',10)):
            original=self.driver.frames[handle][field]
            self.driver.frames[handle][field]=value
            with self.subTest(field=field),self.assertRaises(ValueError):self.backend.replace_text('test')
            self.assertEqual(self.driver.writes,0);self.driver.frames[handle][field]=original

    def test_timeout_is_reported_without_a_second_write(self):
        self.driver.timeout=True
        with self.assertRaises(TimeoutError):self.backend.replace_text('test')
        self.assertEqual(self.driver.writes,1)

    def test_wrong_readback_and_changed_foreground_are_unverified(self):
        self.driver.bad_readback=True
        self.assertEqual(self.backend.replace_text('test')['status'],'UNVERIFIED')
        self.driver.bad_readback=False;self.driver.changed_system=True
        result=self.backend.replace_text('test2')
        self.assertEqual(result['status'],'UNVERIFIED');self.assertFalse(result['foreground_unchanged'])

    def test_virtual_cursor_does_not_move_the_system_cursor_and_cannot_escape_second_display(self):
        before=self.driver.interaction()
        self.assertEqual(self.backend.move_cursor(3500,1400)['status'],'VERIFIED')
        self.assertEqual(self.driver.interaction(),before)
        with self.assertRaises(ValueError):self.backend.move_cursor(0,0)
        self.assertEqual([self.driver.frames[3]['left'],self.driver.frames[3]['top']],[3500,1400])

    def test_probe_only_scope_and_control_characters_are_rejected(self):
        self.pin['purpose']='PRODUCTION'
        with self.assertRaises(ValueError):self.backend.replace_text('test')
        self.assertEqual(self.driver.writes,0)
        self.pin['purpose']='ANONYMOUS_INPUT_PROBE'
        for text in ('','a\nb','a\0b','a'*129):
            with self.assertRaises(ValueError):self.backend.replace_text(text)


class QtInputTests(TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);private=self.root/'data/private';private.mkdir(parents=True)
        self.pin=dict(purpose='ANONYMOUS_QT_INPUT_PROBE',token='b'*32,pid=9,window_handle=1,
                      display_bounds=[2560,886,5120,2486],window_geometry=[3200,1200,650,300],
                      control_class='Qt6110QWindowIcon',composer_point=[100,100],readback='probe.state.json')
        self.state={k:self.pin[k] for k in ('purpose','token','pid')};self.state.update(text='',qt_version='test')
        self.path=private/self.pin['readback'];self.publish()
        self.driver=Driver(self.pin['token']);self.clicks=0;self.chars=[]
        self.driver.frames[1].update(title='Answer Agent Qt input probe '+self.pin['token'],
                                     control_class=self.pin['control_class'])
        def click(h,point):
            self.clicks+=1
            if self.driver.changed_system:self.driver.system['foreground']=1
        def characters(h,text):
            self.chars.append(text);self.state['text']=text;self.publish()
        self.driver.qt_composer_click=click;self.driver.qt_characters=characters
        self.backend=AnonymousQtInput(self.root,self.pin,driver=self.driver)

    def publish(self):self.path.write_text(json.dumps(self.state),encoding='utf-8')

    def test_separate_host_readback_and_no_wecom_or_modifier_claim(self):
        result=self.backend.type_text('中文 abc')
        self.assertEqual(result['status'],'VERIFIED');self.assertEqual(self.chars,['中文 abc'])
        self.assertEqual(result['wecom_compatibility'],'UNVERIFIED')
        self.assertFalse(result['production_enabled']);self.assertFalse(result['modifiers_virtualized'])
        with self.assertRaisesRegex(ValueError,'ALREADY_HAS_TEXT'):self.backend.type_text('duplicate')
        self.assertEqual(self.clicks,1)

    def test_window_movement_and_replaced_readback_identity_block_input(self):
        self.driver.frames[1]['left']+=1
        with self.assertRaisesRegex(ValueError,'WINDOW_CHANGED'):self.backend.type_text('abc')
        self.driver.frames[1]['left']-=1;self.state['token']='c'*32;self.publish()
        with self.assertRaisesRegex(ValueError,'READBACK_IDENTITY'):self.backend.type_text('abc')
        self.assertEqual(self.clicks,0);self.assertEqual(self.chars,[])

    def test_focus_changed_by_virtual_click_stops_before_typing(self):
        self.driver.changed_system=True
        with self.assertRaisesRegex(ValueError,'SYSTEM_INPUT_STOPPED'):self.backend.type_text('abc')
        self.assertEqual(self.clicks,1);self.assertEqual(self.chars,[])

    def test_deferred_qt_readback_waits_without_replaying_input(self):
        def delayed(h,text):self.chars.append(text)
        self.driver.qt_characters=delayed
        def deliver(delay):self.state['text']='abc';self.publish()
        with patch('helpdesk.fixed_window_input.time.sleep',side_effect=deliver):
            result=self.backend.type_text('abc')
        self.assertEqual(result['status'],'VERIFIED');self.assertEqual(self.chars,['abc'])

    def test_held_modifier_unsafe_text_and_readback_path_are_rejected(self):
        self.driver.system['pressed']=[0x11]
        with self.assertRaisesRegex(ValueError,'MODIFIER_HELD'):self.backend.type_text('abc')
        self.driver.system['pressed']=[]
        for value in ('a\r','a\t','a\x7f','a'*33):
            with self.assertRaisesRegex(ValueError,'PRINTABLE'):self.backend.type_text(value)
        outside=self.root/'outside.json';outside.write_text(json.dumps(self.state))
        self.pin['readback']='../../outside.json'
        with self.assertRaisesRegex(ValueError,'OUTSIDE_APPROVED_ROOT'):self.backend.type_text('abc')
        self.assertEqual(self.clicks,0);self.assertEqual(self.chars,[])


class QtProbeLifecycleTests(TestCase):
    def test_startup_foreground_change_prevents_typing_and_closes_only_owned_child(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);private=root/'data/private';private.mkdir(parents=True)
            pin=private/'probe.json';token='d'*32
            driver=Mock()
            driver.interaction.side_effect=[dict(foreground=10,pointer=[1,2],clipboard_sequence=3),
                                            dict(foreground=20,pointer=[1,2],clipboard_sequence=3)]
            driver.window.return_value=dict(process_id=99,title='Answer Agent Qt input probe '+token)
            child=Mock(pid=99);child.poll.side_effect=[None,0]
            def spawn(*args,**kwargs):
                pin.write_text(json.dumps(dict(pid=99,window_handle=5,token=token)))
                return child
            target=Mock()
            with patch('tools.fixed_window_input.NativeWindowMessages',return_value=driver),\
                 patch('tools.fixed_window_input.subprocess.Popen',side_effect=spawn),\
                 patch('tools.fixed_window_input.AnonymousQtInput',return_value=target):
                result=run_qt_probe(root,pin)
            self.assertEqual(result['reason'],'QT_PROBE_STARTUP_SYSTEM_INPUT_CHANGED')
            self.assertFalse(result['input_attempted']);target.type_text.assert_not_called()
            driver._message.assert_called_once_with(5,0x10,0,0)
            self.assertTrue(result['anonymous_host_closed'])
            self.assertTrue(pin.with_suffix('.result.json').is_file())

    def test_probe_evidence_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);private=root/'data/private';private.mkdir(parents=True)
            pin=private/'probe.json';pin.write_text('old evidence')
            with patch('tools.fixed_window_input.subprocess.Popen') as spawn:
                with self.assertRaisesRegex(ValueError,'NOT_BE_OVERWRITTEN'):run_qt_probe(root,pin)
            spawn.assert_not_called();self.assertEqual(pin.read_text(),'old evidence')
