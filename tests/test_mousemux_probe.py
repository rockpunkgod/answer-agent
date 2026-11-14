"""Anonymous MCP responses only. No real MouseMux installation or input."""
from io import BytesIO
import json
from urllib.error import URLError
from unittest import TestCase
from unittest.mock import Mock
from helpdesk.mousemux_probe import MouseMuxProbe


class Response(BytesIO):
    def __init__(self,body,*,sse=False):
        if sse:raw=('event: message\ndata: '+json.dumps(body)+'\n\n').encode()
        else:raw=json.dumps(body).encode()
        super().__init__(raw);self.status=200
        self.headers={'Content-Type':'text/event-stream' if sse else 'application/json','Mcp-Session-Id':'fixture-session'}


class MouseMuxProbeTests(TestCase):
    def make(self,*,sse=False):
        opener=Mock()
        opener.open.side_effect=[
            Response(dict(jsonrpc='2.0',id=1,result=dict(protocolVersion='2025-03-26',
                serverInfo=dict(name='MouseMux Input Mapper',version='fixture'),capabilities={'tools':{}})),sse=sse),
            Response({}),Response(dict(jsonrpc='2.0',id=2,result={'tools':[
                dict(name='fixture_status',inputSchema={'type':'object'})]}),sse=sse)]
        return MouseMuxProbe(opener=opener),opener

    def test_json_discovery_never_arms_calls_tools_or_enables_production(self):
        probe,opener=self.make();result=probe.inspect()
        self.assertEqual(result['status'],'MCP_DISCOVERED_READ_ONLY')
        for key in ('production_enabled','armed_by_probe','input_performed','focus_isolation_verified','desktop_boundary_verified'):
            self.assertFalse(result[key])
        calls=[json.loads(c.args[0].data) for c in opener.open.call_args_list]
        self.assertEqual([c['method'] for c in calls],['initialize','notifications/initialized','tools/list'])
        self.assertEqual(opener.open.call_args_list[-1].args[0].get_header('Mcp-session-id'),'fixture-session')
        with self.assertRaisesRegex(ValueError,'READ_ONLY'):probe._post('tools/call',{'name':'arm'})

    def test_sse_is_read_until_actual_matching_response_without_a_second_request(self):
        probe,opener=self.make(sse=True)
        self.assertEqual(probe.inspect()['tool_names'],['fixture_status'])
        self.assertEqual(opener.open.call_count,3)

    def test_remote_proxy_credentials_and_alternate_ports_are_rejected(self):
        for url in ('https://example.org/mcp','http://localhost:41760/mcp','http://127.0.0.1:80/mcp',
                    'http://name:secret@127.0.0.1:41760/mcp','http://127.0.0.1:41760/mcp?token=secret'):
            with self.subTest(url=url),self.assertRaises(ValueError):MouseMuxProbe(url)

    def test_unavailable_or_timeout_never_retries_or_falls_back_to_system_input(self):
        for error in (URLError('fixture only'),TimeoutError()):
            probe,opener=self.make();opener.open.side_effect=error
            self.assertEqual(probe.inspect()['reason'],'MOUSEMUX_NOT_REACHABLE')
            opener.open.assert_called_once()

    def test_foreign_service_and_invalid_response_fail_before_tool_discovery(self):
        for body in (dict(jsonrpc='2.0',id=1,result=dict(protocolVersion='2025-03-26',
                         serverInfo={'name':'foreign server'},capabilities={'tools':{}})),
                     dict(jsonrpc='2.0',id=99,result={}),dict(jsonrpc='2.0',id=1,error={'message':'fixture'})):
            probe,opener=self.make();opener.open.side_effect=[Response(body)]
            self.assertEqual(probe.inspect()['status'],'UNAVAILABLE');opener.open.assert_called_once()
