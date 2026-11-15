"""Anonymous journal/schema tests. No desktop, real model or credentials."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image
from helpdesk import luna_navigation as navigation


class LunaNavigationTests(unittest.TestCase):
    def test_personal_window_panel_capture_is_bounded_and_hash_checked(self):
        from hashlib import sha256
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);(root/'data/private/windows-mcp').mkdir(parents=True)
            archive=root/'data/private/personal-wechat-read-native';archive.mkdir()
            picture=archive/'panel.png';Image.new('RGB',(300,200),'white').save(picture)
            record=archive/'panel.json'
            value=dict(capture_scope='VERIFIED_PERSONAL_MESSAGE_PANEL',chat_verified=True,window={'process':'Weixin'},
                path=str(picture),sha256=sha256(picture.read_bytes()).hexdigest(),screen_box=[3000,1000,3300,1200])
            record.write_text(json.dumps(value),encoding='utf-8')
            with patch.object(navigation,'ROOT',root):
                self.assertEqual(navigation._source(record,0)[1:],(300,200,(3000,1000,3300,1200)))
                picture.write_bytes(b'changed')
                with self.assertRaises(ValueError):navigation._source(record,0)
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.archive = self.root / 'data/private/windows-mcp'
        self.archive.mkdir(parents=True)
        (self.root / 'data/private/windows-native-demo').mkdir()
        self.image = self.archive / 'fixture-1.png'
        Image.new('RGB', (1920, 1080), 'white').save(self.image)
        self.record = self.archive / 'fixture.json'
        self.attempt = self.archive / ('attempt-' + 'a' * 32 + '.json')
        self.source = {'tool': 'Screenshot', 'is_error': False, 'attempt_id': 'a' * 32, 'content': [
            {'type': 'text', 'text': 'Selected Displays: 1\nScreenshot Region: (0,-1440,2560,0)\n1:DISPLAY2 (0,-1440,2560,0)'},
            {'type': 'image', 'path': str(self.image)}]}
        self.journal = {'tool': 'Screenshot', 'status': 'TOOL_RETURNED', 'attempt_id': 'a' * 32,
            'result_path': str(self.record), 'started_at': datetime.now(timezone.utc).isoformat()}
        self.record.write_text(json.dumps(self.source), encoding='utf-8')
        self.attempt.write_text(json.dumps(self.journal), encoding='utf-8')
        self.root_patch = patch.object(navigation, 'ROOT', self.root)
        self.executable_patch = patch.object(navigation.shutil, 'which', return_value='fixture-codex.exe')
        self.root_patch.start(); self.executable_patch.start()

    def tearDown(self):
        self.executable_patch.stop(); self.root_patch.stop(); self.temporary.cleanup()

    def runner(self, value, *, item_type='agent_message'):
        return Mock(return_value=SimpleNamespace(returncode=0, stderr='private diagnostics',
            stdout='\n'.join(json.dumps(event) for event in (
                {'type': 'item.completed', 'item': {'type': item_type, 'text': value}},
                {'type': 'turn.completed'}))))

    def suggest(self, runner, **kwargs):
        return navigation.suggest(self.record, 'Locate the WeCom title bar only.',
            ['ACTIVATE_WECOM', 'STOP'], runner=runner, **kwargs)

    def display_record(self, index, bounds, image_size, *, device='DISPLAY9'):
        region = ','.join(map(str, bounds))
        self.source['content'][0]['text'] = (f'Selected Displays: {index}\n'
            f'Screenshot Region: ({region})\n{index}:{device} ({region})')
        self.record.write_text(json.dumps(self.source), encoding='utf-8')
        Image.new('RGB', image_size, 'white').save(self.image)

    def test_configured_display_uses_current_bounds_not_device_number_or_old_layout(self):
        for index, bounds, size, point, expected in (
                (0, (0, 0, 2560, 1600), (1280, 800), (640, 400), [1280, 800]),
                (1, (-1920, 0, 0, 1080), (960, 540), (10, 20), [-1900, 40]),
                (2, (2560, -1080, 4480, 0), (1920, 1080), (1919, 1079), [4479, -1])):
            with self.subTest(index=index):
                self.display_record(index, bounds, size)
                runner = self.runner(json.dumps({'action': 'ACTIVATE_WECOM',
                    'image_x': point[0], 'image_y': point[1]}))
                result = self.suggest(runner, display_index=index)
                self.assertEqual(result['loc'], expected)
                self.assertEqual(result['display_index'], index)
                self.assertEqual(result['display_region'], list(bounds))
                runner.assert_called_once()

    def test_personal_test_capture_requires_its_own_backend_and_journal(self):
        archive=self.root/'data/private/personal-wechat-test-native';archive.mkdir()
        image=archive/'frame.png';Image.new('RGB',(1920,1080),'white').save(image)
        record=archive/'frame.json';attempt=archive/('attempt-'+'a'*32+'.json')
        value=dict(self.source,backend='PERSONAL_WECHAT_TEST_NATIVE')
        value['content']=[self.source['content'][0],{'type':'image','path':str(image)}]
        journal=dict(self.journal,backend='PERSONAL_WECHAT_TEST_NATIVE',result_path=str(record))
        record.write_text(json.dumps(value),encoding='utf-8');attempt.write_text(json.dumps(journal),encoding='utf-8')
        runner=self.runner('{"action":"PERSONAL_WECHAT_SEARCH","image_x":100,"image_y":50}')
        result=navigation.suggest(record,'Locate only the personal WeChat search field.',
                                  ['PERSONAL_WECHAT_SEARCH','STOP'],runner=runner,display_index=1)
        self.assertEqual(result['action'],'PERSONAL_WECHAT_SEARCH')
        value['backend']='WECOM_NATIVE';record.write_text(json.dumps(value),encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'NATIVE_SCREENSHOT_REQUIRED'):
            navigation.suggest(record,'search',['PERSONAL_WECHAT_SEARCH','STOP'],runner=runner,display_index=1)
        self.assertEqual(runner.call_count,1)

    def test_same_display_moved_between_observations_uses_new_origin(self):
        runner = self.runner('{"action":"ACTIVATE_WECOM","image_x":900,"image_y":30}')
        first = self.suggest(runner)
        self.display_record(1, (2560, 0, 5120, 1440), (1920, 1080))
        second = self.suggest(runner)
        self.assertEqual(first['loc'], [1200, -1400])
        self.assertEqual(second['loc'], [3760, 40])

    def test_native_device_prefix_and_crlf_metadata(self):
        self.display_record(0, (0, 0, 2560, 1600), (1280, 800), device=r'\\.\DISPLAY1')
        self.source['content'][0]['text'] = self.source['content'][0]['text'].replace('\n', '\r\n')
        self.record.write_text(json.dumps(self.source), encoding='utf-8')
        result = self.suggest(self.runner(
            '{"action":"ACTIVATE_WECOM","image_x":1,"image_y":1}'), display_index=0)
        self.assertEqual(result['loc'], [2, 2])

    def test_native_wecom_source_requires_its_own_backend_and_journal(self):
        archive=self.root/'data/private/wecom-native';archive.mkdir()
        image=archive/'fixture.png';image.write_bytes(self.image.read_bytes())
        self.record=archive/'fixture.json';self.attempt=archive/('attempt-'+'a'*32+'.json')
        self.source.update(backend='WECOM_NATIVE')
        self.source['content'][1]['path']=str(image)
        self.journal.update(backend='WECOM_NATIVE',result_path=str(self.record))
        self.record.write_text(json.dumps(self.source),encoding='utf-8')
        self.attempt.write_text(json.dumps(self.journal),encoding='utf-8')
        runner=self.runner('{"action":"STOP","image_x":0,"image_y":0}')
        self.assertEqual(self.suggest(runner)['action'],'STOP')
        self.journal.pop('backend')
        self.attempt.write_text(json.dumps(self.journal),encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'LUNA_NATIVE_JOURNAL_REQUIRED'):
            self.suggest(runner)

    def test_upscaled_bitmap_last_pixel_stays_inside_display(self):
        self.display_record(0, (-640, -360, 0, 0), (1920, 1080))
        result = self.suggest(self.runner(
            '{"action":"ACTIVATE_WECOM","image_x":1919,"image_y":1079}'), display_index=0)
        self.assertEqual(result['loc'], [-1, -1])

    def test_display_scope_conflicts_stop_before_model(self):
        text = self.source['content'][0]['text']
        for changed in (
                text.replace('Selected Displays: 1', 'Selected Displays: 0'),
                text.replace('Selected Displays: 1', 'Selected Displays: 0, 1'),
                text + '\nScreenshot Region: (0,-1440,2560,0)',
                text.replace('1:DISPLAY2 (0,-1440,2560,0)', '1:DISPLAY2 (0,0,2560,1440)'),
                text.replace('1:DISPLAY2', '0:DISPLAY2'),
                text + '\n1:DISPLAY2 (0,-1440,2560,0)',
                text.replace('(0,-1440,2560,0)', '(0,0,0,1440)')):
            with self.subTest(text=changed):
                self.source['content'][0]['text'] = changed
                self.record.write_text(json.dumps(self.source), encoding='utf-8')
                runner = self.runner('{}')
                with self.assertRaises(ValueError):
                    self.suggest(runner)
                runner.assert_not_called()

    def test_invalid_configured_display_stops_before_model(self):
        for index in (None, True, -1, '0', [0, 1]):
            with self.subTest(index=index):
                runner = self.runner('{}')
                with self.assertRaises(ValueError):
                    self.suggest(runner, display_index=index)
                runner.assert_not_called()

    def test_distorted_capture_stops_before_model(self):
        self.display_record(0, (0, 0, 2560, 1600), (1920, 1080))
        runner = self.runner('{}')
        with self.assertRaisesRegex(ValueError, 'GEOMETRY'):
            self.suggest(runner, display_index=0)
        runner.assert_not_called()

    def test_one_schema_only_luna_request_maps_screen2_without_executing_a_tool(self):
        runner = self.runner(json.dumps({'action': 'ACTIVATE_WECOM', 'image_x': 900, 'image_y': 30}))
        result = self.suggest(runner)
        self.assertEqual(result['loc'], [1200, -1400])
        self.assertEqual(result['source_record'], str(self.record.resolve()))
        self.assertEqual(runner.call_count, 1)
        args, kwargs = runner.call_args
        command = args[0]
        self.assertEqual(command[command.index('--model') + 1], 'gpt-6-luna')
        self.assertIn('model_reasoning_effort="low"', command)
        for feature in navigation._DISABLED:
            self.assertIn(feature, command)
        self.assertIn('--ignore-user-config', command)
        self.assertIn('--ephemeral', command)
        self.assertFalse(kwargs['shell'])
        self.assertEqual(command[command.index('--image') + 1], str(self.image))
        self.assertIn('Never answer or judge an English question', kwargs['input'])

    def test_stop_has_no_action_coordinates(self):
        self.assertIsNone(self.suggest(self.runner('{"action":"STOP","image_x":0,"image_y":0}'))['loc'])

    def test_usage_comes_from_cli_completion_without_an_extra_call(self):
        runner=self.runner('{"action":"STOP","image_x":0,"image_y":0}')
        events=[json.loads(line) for line in runner.return_value.stdout.splitlines()]
        events[-1]['usage']={'input_tokens':120,'cached_input_tokens':80,'output_tokens':9}
        runner.return_value.stdout='\n'.join(json.dumps(e) for e in events)
        result=self.suggest(runner)
        self.assertEqual(result['call_usage'],{'source':'codex_cli_turn_completed',
            'model':navigation.MODEL,'reasoning_effort':'low',
            'input_tokens':120,'cached_input_tokens':80,'output_tokens':9})
        self.assertNotIn('amount_cny',result['call_usage'])
        runner.assert_called_once()

    def test_missing_or_invalid_usage_is_never_invented_as_zero(self):
        for usage in (None,{}, {'input_tokens':True,'cached_input_tokens':0,'output_tokens':1},
                      {'input_tokens':10,'cached_input_tokens':11,'output_tokens':1}):
            runner=self.runner('{"action":"STOP","image_x":0,"image_y":0}')
            events=[json.loads(line) for line in runner.return_value.stdout.splitlines()]
            events[-1]['usage']=usage
            runner.return_value.stdout='\n'.join(json.dumps(e) for e in events)
            self.assertNotIn('call_usage',self.suggest(runner))
            runner.assert_called_once()

    def test_wecom_probe_controls_remain_scoped_coordinate_suggestions(self):
        for action in ('WECOM_COMPOSER','WECOM_SEND','WECOM_RECEIPT','WECOM_COPY_MENU'):
            with self.subTest(action=action):
                runner=self.runner(json.dumps({'action':action,'image_x':900,'image_y':600}))
                result=navigation.suggest(self.record,'Locate one approved test-contact control only.',
                    [action,'STOP'],runner=runner,display_index=1)
                self.assertEqual(result['loc'],[1200,-640])
                self.assertEqual(result['action'],action)
                self.assertEqual(set(result),{'action','loc','source_record','display_index','display_region'})
        with self.assertRaises(RuntimeError):
            navigation.suggest(self.record,'Composer only.', ['WECOM_COMPOSER','STOP'],
                runner=self.runner('{"action":"WECOM_SEND","image_x":10,"image_y":10}'),display_index=1)

    def test_extra_authority_duplicate_keys_and_bad_coordinates_are_rejected(self):
        invalid = (
            '{"action":"ACTIVATE_WECOM","image_x":true,"image_y":1}',
            '{"action":"ACTIVATE_WECOM","image_x":-1,"image_y":1}',
            '{"action":"ACTIVATE_WECOM","image_x":1920,"image_y":1}',
            '{"action":"SEND","image_x":1,"image_y":1}',
            '{"action":"ACTIVATE_WECOM","image_x":1,"image_y":1,"recipient":"someone"}',
            '{"action":"ACTIVATE_WECOM","image_x":1,"image_y":1,"confidence":1}',
            '{"action":"ACTIVATE_WECOM","action":"STOP","image_x":1,"image_y":1}',
        )
        for output in invalid:
            runner = self.runner(output)
            with self.subTest(output=output), self.assertRaises(RuntimeError):
                self.suggest(runner)
            self.assertEqual(runner.call_count, 1)

    def test_tool_output_timeout_and_secrets_never_replay_or_leak(self):
        for runner in (self.runner('{}', item_type='command_execution'),
                       Mock(side_effect=subprocess.TimeoutExpired('private-key', 50)),
                       Mock(return_value=SimpleNamespace(returncode=1, stdout='private-key', stderr='private-key'))):
            with self.subTest(runner=runner), self.assertRaises(RuntimeError) as error:
                self.suggest(runner)
            self.assertNotIn('private-key', str(error.exception))
            self.assertEqual(runner.call_count, 1)

    def test_unapproved_or_old_or_multiscreen_input_never_reaches_the_model(self):
        runner = self.runner('{}')
        for change in ('old', 'multiple', 'outside'):
            source, journal = dict(self.source), dict(self.journal)
            if change == 'old':
                journal['started_at'] = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
            elif change == 'multiple':
                source['content'] = self.source['content'] + [self.source['content'][1]]
            else:
                other = self.root / 'outside.png'
                other.write_bytes(self.image.read_bytes())
                source['content'] = [self.source['content'][0], {'type': 'image', 'path': str(other)}]
            self.record.write_text(json.dumps(source), encoding='utf-8')
            self.attempt.write_text(json.dumps(journal), encoding='utf-8')
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.suggest(runner)
        runner.assert_not_called()


if __name__ == '__main__':
    unittest.main()
