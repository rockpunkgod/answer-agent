"""Read-only MouseMux Input Mapper MCP discovery; never arms or injects input.

The optional backend stays outside production until actual app compatibility and
the user's second-desktop boundary have been verified. No extra dependency.
"""
import json
import re
from urllib.error import HTTPError,URLError
from urllib.parse import urlsplit
from urllib.request import Request,build_opener,ProxyHandler,HTTPRedirectHandler

DEFAULT_URL='http://127.0.0.1:41760/mcp'
LIMIT=512_000


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        raise ValueError('MOUSEMUX_REDIRECT_REFUSED')


class MouseMuxProbe:
    """Only initialize, initialized and tools/list; no generic tools/call API."""
    def __init__(self,url=DEFAULT_URL,*,opener=None,timeout=2):
        parsed=urlsplit(url)
        if (parsed.scheme!='http' or parsed.hostname!='127.0.0.1' or parsed.port!=41760
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in ('','/','/mcp')):
            raise ValueError('MOUSEMUX_LOCAL_ENDPOINT_REQUIRED')
        self.url=url;self.opener=opener or build_opener(ProxyHandler({}),NoRedirect())
        self.timeout=min(5,max(.1,timeout));self.session=None;self.version='2025-03-26'

    def _post(self,method,params=None,request_id=None):
        if method not in ('initialize','notifications/initialized','tools/list'):
            raise ValueError('MOUSEMUX_PROBE_READ_ONLY')
        body={'jsonrpc':'2.0','method':method}
        if request_id is not None:body['id']=request_id
        if params is not None:body['params']=params
        headers={'Content-Type':'application/json','Accept':'application/json, text/event-stream',
                 'MCP-Protocol-Version':self.version}
        if self.session:headers['Mcp-Session-Id']=self.session
        request=Request(self.url,data=json.dumps(body).encode(),headers=headers,method='POST')
        with self.opener.open(request,timeout=self.timeout) as response:
            session=response.headers.get('Mcp-Session-Id')
            if session:
                if not re.fullmatch(r'[\x21-\x7e]{1,256}',session):raise ValueError('MOUSEMUX_INVALID_SESSION')
                if self.session and session!=self.session:raise ValueError('MOUSEMUX_SESSION_CHANGED')
                self.session=session
            if request_id is None:
                if response.status not in (200,202,204):raise ValueError('MOUSEMUX_INITIALIZATION_INCOMPLETE')
                return None
            if response.headers.get('Content-Type','').split(';')[0]=='text/event-stream':
                payload=[];size=0
                while size<=LIMIT:
                    line=response.readline(LIMIT-size+1)
                    if not line:break
                    size+=len(line)
                    if size>LIMIT:raise ValueError('MOUSEMUX_RESPONSE_TOO_LARGE')
                    line=line.decode('utf-8').rstrip('\r\n')
                    if line.startswith('data:'):payload.append(line[5:].lstrip(' '))
                    elif not line and payload:
                        message=json.loads('\n'.join(payload));payload=[]
                        if isinstance(message,dict) and message.get('id')==request_id:return self._result(message,request_id)
                raise ValueError('MOUSEMUX_RESPONSE_INCOMPLETE')
            raw=response.read(LIMIT+1)
            if len(raw)>LIMIT:raise ValueError('MOUSEMUX_RESPONSE_TOO_LARGE')
            return self._result(json.loads(raw),request_id)

    @staticmethod
    def _result(message,request_id):
        if (not isinstance(message,dict) or message.get('jsonrpc')!='2.0' or message.get('id')!=request_id
                or 'error' in message or not isinstance(message.get('result'),dict)):
            raise ValueError('MOUSEMUX_PROTOCOL_RESPONSE_INVALID')
        return message['result']

    def inspect(self):
        base=dict(production_enabled=False,armed_by_probe=False,input_performed=False,
                  desktop_boundary_verified=False,focus_isolation_verified=False)
        try:
            result=self._post('initialize',dict(protocolVersion=self.version,capabilities={},
                clientInfo=dict(name='answer-agent-mousemux-readonly',version='1')),1)
            server=result.get('serverInfo',{})
            if (not re.search('mousemux|input.?mapper',str(server.get('name','')),re.I)
                    or not isinstance(result.get('capabilities',{}).get('tools'),dict)):
                raise ValueError('MOUSEMUX_SERVER_IDENTITY_NOT_VERIFIED')
            version=result.get('protocolVersion')
            if not isinstance(version,str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',version):
                raise ValueError('MOUSEMUX_PROTOCOL_VERSION_INVALID')
            self.version=version
            self._post('notifications/initialized')
            listing=self._post('tools/list',{},2)
            tools=listing.get('tools')
            if (not isinstance(tools,list) or len(tools)>200 or listing.get('nextCursor')
                    or any(not isinstance(t,dict) or not re.fullmatch(r'[\w.:-]{1,128}',t.get('name',''))
                           or not isinstance(t.get('inputSchema'),dict) for t in tools)
                    or len({t['name'] for t in tools})!=len(tools)):
                raise ValueError('MOUSEMUX_TOOL_LIST_INCOMPLETE')
            return dict(status='MCP_DISCOVERED_READ_ONLY',server_version=server.get('version'),
                        tool_names=[t['name'] for t in tools],**base)
        except HTTPError as error:
            return dict(status='UNAVAILABLE',reason='MOUSEMUX_HTTP_'+str(error.code),**base)
        except (URLError,TimeoutError,OSError):
            return dict(status='UNAVAILABLE',reason='MOUSEMUX_NOT_REACHABLE',**base)
        except (ValueError,TypeError,KeyError) as error:
            reason=str(error)
            if not re.fullmatch(r'MOUSEMUX_[A-Z0-9_]+',reason):reason='MOUSEMUX_PROTOCOL_RESPONSE_INVALID'
            return dict(status='UNAVAILABLE',reason=reason,**base)
