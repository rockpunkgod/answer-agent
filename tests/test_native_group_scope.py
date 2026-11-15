"""Anonymous scope/cursor contracts; not real client acceptance."""
from pathlib import Path
from contextlib import nullcontext
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import unittest
from unittest.mock import Mock,patch

from helpdesk.native_group_scope import NativeGroupSource,scope
from helpdesk.native_group_setup import canonical,connect_groups,_point
from helpdesk.message_sources import MessageBatch,SyncMode
from helpdesk.ollama_dispatcher import validate_request,model_request,OllamaConfig


class GroupScopeTests(unittest.TestCase):
    def test_main_window_mouse_point_uses_physical_client_pixels(self):
        from PIL import Image
        with TemporaryDirectory() as directory:
            path=Path(directory)/'main.png'
            image=Image.new('RGB',(2560,1550));image.paste('white',(0,0,2133,1292));image.save(path)
            user=Mock()
            def client(handle,pointer):pointer._obj.right=2559;pointer._obj.bottom=1550;return True
            user.GetClientRect.side_effect=client
            control=SimpleNamespace(user=user,native=SimpleNamespace(_physical_coordinates=nullcontext))
            self.assertEqual(_point(control,dict(path=str(path),window={'handle':1}),[2051,47]),[2461,56])
            user.GetDpiForWindow.assert_not_called()

    def test_posted_popup_coordinates_use_recipient_dpi_and_reject_changed_bitmap(self):
        from PIL import Image
        with TemporaryDirectory() as directory:
            path=Path(directory)/'anonymous-calendar.png'
            image=Image.new('RGB',(300,300));image.paste('white',(0,0,250,250));image.save(path)
            user=Mock();user.SetThreadDpiAwarenessContext.return_value=1
            def client(handle,pointer):pointer._obj.right=200;pointer._obj.bottom=200;return True
            user.GetClientRect.side_effect=client;user.GetDpiForSystem.return_value=96;user.GetDpiForWindow.return_value=120
            control=SimpleNamespace(main={},user=user)
            self.assertEqual(_point(control,dict(path=str(path),window={'handle':1}),[221,129]),[221,129])
            user.SetThreadDpiAwarenessContext.assert_called_with(1)
            user.GetDpiForWindow.return_value=144
            with self.assertRaisesRegex(ValueError,'RECIPIENT_COORDINATES_DIFFER'):
                _point(control,dict(path=str(path),window={'handle':1}),[221,129])

    def test_exact_observed_titles_preserve_group_numbers_and_brackets(self):
        self.assertEqual(canonical('28E🍊English答疑3群'),'28EEnglish答疑3群')
        self.assertNotEqual(canonical('27S🌟English答疑1群'),canonical('27S💡English【答疑2群】'))

    def test_local_model_cannot_supply_groups_or_weaken_the_fixed_setup_request(self):
        request={'action':'connect-groups'}
        self.assertEqual(validate_request(request),request)
        with self.assertRaises(ValueError):validate_request(dict(request,group_name='unapproved'))
        response=dict(done=True,done_reason='stop',message={'content':json.dumps({'action':'start-configured'})})
        with patch('helpdesk.ollama_dispatcher.api',return_value=response):
            with self.assertRaisesRegex(ValueError,'FIXED_REQUEST_CHANGED'):
                model_request(OllamaConfig('http://127.0.0.1:11434','qwen3:4b'),request)

    def test_missing_authorization_does_not_touch_client_or_start_workers(self):
        with TemporaryDirectory() as directory:
            client=Mock()
            with self.assertRaises(FileNotFoundError):connect_groups(Path(directory),client)
            client.state.assert_not_called();client.control.assert_not_called()

    def test_three_rooms_retain_independent_cursors_across_source_restart(self):
        groups=[dict(group_key='g'+str(i),header_name='anonymous'+str(i)) for i in range(3)]
        with TemporaryDirectory() as directory:
            root=Path(directory);(root/'data/private/production/attachments').mkdir(parents=True)
            source=NativeGroupSource.__new__(NativeGroupSource);source.root=root;source.groups=groups
            source.first_poll=True;source.first_group=None
            source.health={'groups':{}};source.readers={g['group_key']:Mock() for g in groups}
            for index,g in enumerate(groups):source.readers[g['group_key']].observe.return_value={'messages':[],'last_position':'position'+str(index)}
            with patch('helpdesk.gui_message_source.GUIMessageSource') as adapter:
                adapter.side_effect=lambda provider,**kwargs:SimpleNamespace(fetch_page=lambda *args:MessageBatch((),provider()['last_position'],False))
                cursor=None
                for _ in range(3):cursor=source.fetch_page(cursor,SyncMode.LIVE,1000).next_cursor
                restored=json.loads(cursor)
                self.assertEqual(restored['positions'],{'g0':'position0','g1':'position1','g2':'position2'})
                self.assertEqual(restored['next_group'],0)
                source.fetch_page(cursor,SyncMode.LIVE,1000)
                source.readers['g0'].observe.assert_called_with('position0')
                source.first_poll=True;source.first_group='anonymous2'
                prioritized=source.fetch_page(cursor,SyncMode.LIVE,1000)
                source.readers['g2'].observe.assert_called_with('position2')
                self.assertEqual(json.loads(prioritized.next_cursor)['positions'],restored['positions'])


if __name__=='__main__':unittest.main()
