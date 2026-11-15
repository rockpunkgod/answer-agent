"""Model output is never authority to change a fixed operation or backend."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from helpdesk.ollama_dispatcher import CONFIG, OllamaConfig, dispatch, ensure_service, model_request


class OllamaDispatcherTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.path = self.root/CONFIG
        self.path.parent.mkdir(parents=True)
        self.value = {'provider':'ollama','endpoint':'http://127.0.0.1:11434','model':'qwen3:4b',
                      'decision_backend':'deepseek_web','teaching_backend':'existing_deepseek_web'}
        self.config = OllamaConfig('http://127.0.0.1:11434','qwen3:4b')

    def load(self):
        self.path.write_text(json.dumps(self.value), encoding='utf8')
        return OllamaConfig.load(self.root)

    @staticmethod
    def response(value, **extra):
        return {'done':True, 'done_reason':'stop', 'message':{'content':json.dumps(value)}, **extra}

    def test_remote_endpoint_and_cloud_model_are_rejected(self):
        for endpoint in ('https://example.com','http://127.0.0.1:11434/remote',
                         'http://user@127.0.0.1:11434','http://localhost:11434'):
            with self.subTest(endpoint=endpoint):
                self.value['endpoint'] = endpoint
                with self.assertRaises(ValueError): self.load()
        self.value['endpoint'] = self.config.endpoint
        self.value['model'] = 'qwen3:cloud'
        with self.assertRaises(ValueError): self.load()

    def test_decision_and_teaching_backends_cannot_be_moved_to_local_model(self):
        for name in ('decision_backend','teaching_backend'):
            original = self.value[name]
            self.value[name] = 'ollama'
            with self.assertRaises(ValueError): self.load()
            self.value[name] = original

    def test_resource_limits_cannot_keep_a_large_model_resident_indefinitely(self):
        for field, value in (('num_ctx',131072),('keep_alive',-1),('timeout',True)):
            self.value[field] = value
            with self.assertRaises(ValueError): self.load()
            del self.value[field]

    @patch('helpdesk.ollama_dispatcher.api')
    def test_exact_request_reaches_original_executor_once_without_student_data(self, api):
        request = {'action':'status','stage':'source-review','task_id':'existing-source-id'}
        api.return_value = self.response(request)
        execute = Mock(return_value={'state':'NEEDS_CONFIGURATION'})
        result = dispatch(self.root,self.config,request,executor=execute)
        execute.assert_called_once_with('status',self.root,'source-review','existing-source-id')
        self.assertEqual(result['decision_backend'],'deepseek_web')
        payload = api.call_args.args[2]
        self.assertFalse(payload['think'])
        self.assertEqual(payload['options']['num_predict'],256)
        self.assertEqual(json.loads(payload['messages'][1]['content']),request)
        self.assertIn('网页 DeepSeek',payload['messages'][0]['content'])

    @patch('helpdesk.ollama_dispatcher.api')
    def test_changed_action_or_task_can_never_execute(self, api):
        for returned in ({'action':'collect'}, {'action':'status','task_id':'invented-task'},
                         {'action':'send'}, {'action':'status','command':'delete records'}):
            api.return_value = self.response(returned)
            execute = Mock()
            with self.assertRaises(ValueError): dispatch(self.root,self.config,{'action':'status'},executor=execute)
            execute.assert_not_called()

    @patch('helpdesk.ollama_dispatcher.api')
    def test_incomplete_and_truncated_generation_are_not_commands(self, api):
        for values in ({'done':False}, {'done':True,'done_reason':'length'}):
            api.return_value = self.response({'action':'status'},**values)
            execute = Mock()
            with self.assertRaises(ValueError): dispatch(self.root,self.config,{'action':'status'},executor=execute)
            execute.assert_not_called()

    @patch('helpdesk.ollama_dispatcher.api', side_effect=TimeoutError)
    def test_timeout_does_not_execute_or_automatically_retry(self, api):
        execute = Mock()
        with self.assertRaises(TimeoutError): dispatch(self.root,self.config,{'action':'collect'},executor=execute)
        self.assertEqual(api.call_count,1)
        execute.assert_not_called()

    @patch('helpdesk.ollama_dispatcher.api')
    def test_unknown_send_is_only_inspected_with_same_existing_id(self, api):
        request = {'action':'inspect-send','stage':'delivery','task_id':'original-unknown'}
        api.return_value = self.response(request)
        execute = Mock(return_value={'state':'SEND_UNKNOWN'})
        dispatch(self.root,self.config,request,executor=execute)
        execute.assert_called_once_with('inspect-send',self.root,'delivery','original-unknown')

    @patch('helpdesk.ollama_dispatcher.api')
    def test_unsupported_request_is_rejected_before_model_call(self, api):
        for request in ({'action':'inspect-send'}, {'action':'send'},
                        {'action':'status','destination':'another-group'}):
            with self.assertRaises(ValueError): model_request(self.config,request)
        api.assert_not_called()

    @patch('helpdesk.ollama_dispatcher.subprocess.Popen')
    @patch('helpdesk.ollama_dispatcher.service_status',return_value={'state':'READY'})
    def test_running_shared_service_is_reused_without_new_process(self, status, popen):
        self.assertFalse(ensure_service(self.root,self.config)['started'])
        popen.assert_not_called()


if __name__ == '__main__': unittest.main()
