from contextlib import redirect_stdout,redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock,patch
import json
from helpdesk.personal_wechat_navigation import PersonalWeChatReadTransport,show_personal_window,open_personal_chat,_SearchOnlyTransport
from tools.personal_wechat_cli import main


class PersonalNavigationTests(TestCase):
    def test_restore_reuses_existing_lock_and_identity_activation_without_claiming_chat(self):
        with TemporaryDirectory() as folder:
            native=Mock();native.main_window.return_value={'width':1000,'height':800,'handle':42}
            native.activate.return_value={'status':'WINDOW_ACTIVATED_CHAT_NOT_YET_VERIFIED'}
            factory=Mock();factory.return_value.__enter__=Mock(return_value=native)
            factory.return_value.__exit__=Mock(return_value=False)
            result=show_personal_window(folder,transport_factory=factory)
            self.assertEqual([call[0] for call in native.method_calls],['main_window','activate'])
            self.assertFalse(result['send_enabled']);self.assertFalse(result['chat_verified'])
            self.assertFalse(result['account_verified'])
            self.assertFalse(any(Path(folder).glob('*.db')))

    def test_read_transport_cannot_input_clipboard_or_send(self):
        native=PersonalWeChatReadTransport.__new__(PersonalWeChatReadTransport)
        for tool in ('Click','Type','Shortcut','Clipboard','Scroll','Move'):
            with self.subTest(tool=tool),self.assertRaisesRegex(ValueError,'NO_INPUT_OR_SEND'):
                native._call_physical(tool,{})
        self.assertEqual(native.process_name,'Weixin')

    def test_hidden_same_title_helpers_do_not_make_visible_main_ambiguous(self):
        native=PersonalWeChatReadTransport.__new__(PersonalWeChatReadTransport);native.user=Mock()
        native.user.GetWindow.return_value=0
        native.user.GetWindowTextW.side_effect=lambda handle,buffer,size:setattr(buffer,'value','Weixin')
        native.user.IsWindowVisible.side_effect=lambda handle:handle==1
        native.user.IsIconic.return_value=False
        windows={1:dict(process='Weixin',handle=1,width=897,height=649),
                 2:dict(process='Weixin',handle=2,width=440,height=556),
                 3:dict(process='Weixin',handle=3,width=174,height=198)}
        native.focus_window=Mock(side_effect=lambda handle:windows[handle])
        native.user.EnumWindows.side_effect=lambda callback,unused:(callback(1,0),callback(2,0),callback(3,0),1)[-1]
        self.assertEqual(native.main_window()['handle'],1)
        native.user.IsWindowVisible.return_value=True;native.user.IsWindowVisible.side_effect=None
        with self.assertRaisesRegex(ValueError,'NOT_UNIQUE'):native.main_window()

    def test_cli_accepts_only_window_restore(self):
        with patch('helpdesk.personal_wechat_navigation.show_personal_window',return_value={'sent':False}) as show:
            with redirect_stdout(StringIO()) as output:self.assertEqual(main(['show-window']),0)
            self.assertFalse(json.loads(output.getvalue())['sent'])
            for args in (['send'],['show-window','--enable-send']):
                with redirect_stderr(StringIO()),self.assertRaises(SystemExit):main(args)
            self.assertEqual(show.call_count,1)

    def test_navigation_cannot_type_send_or_select_unreviewed_positions(self):
        native=_SearchOnlyTransport.__new__(_SearchOnlyTransport);native.query='English答疑1群';native.points=[[10,20]]
        for tool,args in (('Type',{'text':'收到'}),('Shortcut',{'shortcut':'enter'}),
                          ('Shortcut',{'shortcut':'ctrl+enter'}),('Click',{'loc':[50,50]}),
                          ('Click',{'loc':[10,20],'clicks':2}),
                          ('Clipboard',{'mode':'set','text':'任意回复'})):
            with self.subTest(tool=tool,args=args),self.assertRaisesRegex(ValueError,'ACTION_NOT_ALLOWED'):
                native._call_physical(tool,args)

    def test_picture_double_click_is_only_for_one_reviewed_picture_point(self):
        from helpdesk.wecom_native import NativeWeComTransport
        native=_SearchOnlyTransport.__new__(_SearchOnlyTransport)
        native.query='群';native.points=[];native.image_point=[200,300]
        with patch.object(NativeWeComTransport,'_call_physical',return_value={}) as action:
            native._call_physical('Click',{'loc':[200,300],'clicks':2})
            action.assert_called_once()
        with self.assertRaises(ValueError):native._call_physical('Click',{'loc':[200,301],'clicks':2})

    def test_non_authorized_name_stops_before_opening_desktop(self):
        with TemporaryDirectory() as folder:
            root=Path(folder);private=root/'data/private';private.mkdir(parents=True)
            source=private/'source.json';source.write_text(json.dumps({'groups_reviewed':True,
                'rooms':{'room@chatroom':'English答疑1群'}}),encoding='utf-8')
            nav=private/'nav.json';nav.write_text('{}',encoding='utf-8');factory=Mock()
            with self.assertRaisesRegex(ValueError,'OUTSIDE_AUTHORIZATION'):
                open_personal_chat(root,source,nav,'其他群',search_only=True,transport_factory=factory)
            factory.assert_not_called()
