"""Exercise both service supervisors against the same frozen real orders and a process-only worker."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import ctypes
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
from unittest.mock import patch

from record_contract import ROOT, config, copy_database, digest, service


def original(verb):
    from helpdesk.autopilot import __main__ as cli, keeper, notify, remote
    home = Path(os.environ["ANSWER_AUTOPILOT_HOME"])
    if not (home / "service-shadow-only").is_file():
        raise RuntimeError("reference service requires its isolated fixture marker")
    with ExitStack() as stack:
        stack.enter_context(patch.object(service, "service_command", return_value=[sys.executable, __file__, "reference-service"]))
        stack.enter_context(patch.object(service, "worker_command", return_value=[os.environ["AUTOPILOT_SHADOW_EXE"], "run"]))
        stack.enter_context(patch.object(remote,"ThreadingHTTPServer",side_effect=lambda address,handler:ThreadingHTTPServer(("127.0.0.1",address[1]),handler)))
        for thread in (keeper.Keeper, notify.Notifier):
            stack.enter_context(patch.object(thread, "start", return_value=None))
        return cli.main(["service"] if verb=="service" else ["open", "--background"])


def http(port, path, body=None, timeout=8):
    if port == 8770:
        raise ValueError("production port refused")
    with closing(HTTPConnection("127.0.0.1", port, timeout)) as conn:
        raw = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        conn.request("GET" if raw is None else "POST", path, body=raw, headers={"Content-Type":"application/json"})
        response = conn.getresponse()
        data = json.load(response)
        if response.status != 200:
            raise RuntimeError(f"{path} returned {response.status}")
        return data


def wait(predicate, label, timeout=35):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        try:
            result = predicate()
        except (OSError, FileNotFoundError, ValueError):
            result = None
        if result:
            return result
        time.sleep(.12)
    raise TimeoutError(label)


def living(pid):
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32",use_last_error=True)
    kernel.OpenProcess.argtypes=(wintypes.DWORD,wintypes.BOOL,wintypes.DWORD)
    kernel.OpenProcess.restype=wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes=(wintypes.HANDLE,wintypes.DWORD)
    kernel.CloseHandle.argtypes=(wintypes.HANDLE,)
    handle=kernel.OpenProcess(0x00100000, False, pid)
    if not handle:
        return False
    try:
        return kernel.WaitForSingleObject(handle,0)==258
    finally:
        kernel.CloseHandle(handle)


def phone(home,local,q):
    with socket.socket() as s:
        s.bind(("127.0.0.1",0))
        p=s.getsockname()[1]
    assert p not in (8770,local)
    http(local,"/api/settings",{"changes":{"remote_enabled":True,"remote_port":p}})
    def call(method,path,body=None,cookie=None,origin=None):
        headers={"Content-Type":"application/json"}
        if cookie: headers["Cookie"]=cookie
        if origin: headers["Origin"]=origin
        with closing(HTTPConnection("127.0.0.1",p,2)) as c:
            c.request(method,path,body=None if body is None else json.dumps(body).encode(),headers=headers)
            r=c.getresponse();raw=r.read()
            return r.status,dict((k.lower(),v) for k,v in r.getheaders()),raw
    def stat(method,path,body=None,cookie=None,origin=None):
        code,_,data=call(method,path,body,cookie,origin)
        return [code,json.loads(data)]
    wait(lambda:call("GET","/pair")[0]==200,"isolated phone port")
    public=[(path,sha256(call("GET",path)[2]).hexdigest()) for path in ("/pair","/manifest.webmanifest","/apple-touch-icon.png","/icon-192.png","/icon-512.png")]
    code,headers,data=call("GET","/")
    assert(code,headers.get("location"),data)==(302,"/pair",b"")
    checks=[stat("GET","/api/remote/state"),stat("OPTIONS","/"),stat("POST","/api/service/stop",{})]
    code=http(local,"/api/remote/pair-code",{})["code"]
    checks.append(stat("POST","/pair",{"name":"影子设备","code":"9999999"}))
    status,head,b=call("POST","/pair",{"name":"影子设备","code":code})
    assert status==200 and json.loads(b)=={"ok":True}
    token,attrs=head["set-cookie"].split(";",1)
    assert attrs==" Max-Age=31536000; Path=/; HttpOnly; SameSite=Strict"
    with closing(sqlite3.connect(home/"autopilot.db")) as db:
        devices=json.loads(db.execute("SELECT value FROM kv WHERE key='remote:devices'").fetchone()[0])
        key=sha256(token.removeprefix("ap_device=").encode()).hexdigest()
        device=devices[key]
        assert len(device["id"])==8 and device["name"]=="影子设备"
    checks.extend([stat("POST","/pair",{"code":code}),stat("GET","/api/remote/state",cookie=token,origin="http://wrong.invalid"),
                   stat("POST","/api/remote/pair-code",{},token),stat("POST","/api/settings",{"changes":{"remote_enabled":False}},token)])
    c,_,data=call("GET",f"/api/question?id={q}",cookie=token)
    assert c==200
    checks.append([c,digest(json.loads(data))])
    http(local,"/api/remote/forget",{"id":device["id"]})
    checks.append(stat("GET","/api/remote/state",cookie=token))
    assert [item[0] for item in checks]==[401,403,403,400,400,403,403,400,200,401]
    http(local,"/api/settings",{"changes":{"remote_enabled":False}})
    def closed():
        try:call("GET","/pair");return False
        except OSError:return True
    wait(closed,"phone port closed")
    return {"public":public,"checks":checks}

def single(engine, root, frozen, config_file, exe, stub_port, q):
    home = root / engine
    home.mkdir()
    (home / "service-shadow-only").touch()
    shutil.copyfile(frozen, home/"autopilot.db")
    with socket.socket() as s:
        s.bind(("127.0.0.1",0))
        port = s.getsockname()[1]
    if port==8770:
        raise ValueError("production port refused")
    settings = dict(config_file, web_port=port, remote_enabled=False, keep_services=False,
                    mail_notice_enabled=False, zyb_enabled=False, local_intent_enabled=False,semantic_review_enabled=False,
                    local_model_url=f"http://127.0.0.1:{stub_port}",local_model="shadow-catalogue")
    (home/"config.json").write_text(json.dumps(settings,ensure_ascii=False),encoding="utf-8")
    env = dict(os.environ,ANSWER_AUTOPILOT_HOME=str(home),AUTOPILOT_SHADOW_EXE=str(exe),
               PYTHONDONTWRITEBYTECODE="1",PYTHONIOENCODING="utf-8",NO_PROXY="*",DEEPSEEK_API_KEY="",UNISOUND_API_KEY="")
    def command(kind, verb):
        return [str(exe),verb] if kind=="rust" else [sys.executable,__file__,"reference-"+verb]
    def start(kind, verb):
        return subprocess.run(command(kind,verb),stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
            env=env,cwd=ROOT,timeout=22,check=True,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    def worker(excluding=()):
        try: value=int((home/"test-worker.pid").read_text())
        except (ValueError,FileNotFoundError): return None
        return value if value not in excluding and living(value) else None
    def overview():
        return http(port,"/api/overview")
    def stable_count(n):
        sv = overview()["service"]
        return sv["worker_alive"] and sv["worker_restarts"]==n
    with closing(sqlite3.connect(frozen)) as db:
        earliest=db.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0]
    evidence={}
    try:
        start(engine,"open")
        service_pid=wait(lambda:overview()["service"]["pid"],"open --background")
        child1=wait(worker,"worker started")
        evidence["started"]=bool(living(service_pid) and service_pid!=child1 and stable_count(0))
        for name in ("rust","python"):
            start(name,"service")
            evidence["duplicate-"+name]=(service_pid==overview()["service"]["pid"] and worker()==child1)
        start(engine,"open")
        evidence["reopen"]=service_pid==overview()["service"]["pid"] and worker()==child1
        evidence["question"]=digest(http(port,f"/api/question?id={q}"))
        evidence["local-model-catalogue"]=http(port,"/api/test/local-model",{})
        http(port,"/api/settings",{"changes":{"max_message_chars":199}})
        with ThreadPoolExecutor(max_workers=8) as pool:
            limits=list(pool.map(lambda _:http(port,"/api/settings")["max_message_chars"],range(12)))
        evidence["settings-hot-reload"]=limits
        evidence["phone"]=phone(home,port,q)
        evidence["restart-request"]=http(port,"/api/service/restart-worker",{})
        child2=wait(lambda:worker((child1,)),"requested restart")
        evidence["restarted"]=wait(lambda:not living(child1) and stable_count(1),"restarted old worker gone")
        (home/"test-worker-exit").touch()
        child3=wait(lambda:worker((child1,child2)),"automatic restart after crash")
        evidence["recovered"]=wait(lambda:not living(child2) and stable_count(2),"crash logged")
        evidence["stop"]=http(port,"/api/service/stop",{})
        wait(lambda:not living(service_pid) and not living(child3),"both stopped")
        with closing(sqlite3.connect(home/"autopilot.db")) as db:
            evidence["events"]=db.execute("SELECT level,text FROM events WHERE id>? ORDER BY id",(earliest,)).fetchall()
        evidence["events"]=[(level,("手机访问已打开" if txt.startswith("手机访问已打开：") else txt)) for level,txt in evidence["events"]]
        assert evidence["events"][-1]==("INFO","后台服务已停止"),evidence["events"]
        assert any(text=="工作进程意外退出（退出码 7），已自动重启" for _,text in evidence["events"])
        assert all(evidence[k] is True for k in ("started","duplicate-rust","duplicate-python","reopen","restarted","recovered"))
        assert evidence["local-model-catalogue"]=={"ok":True,"models":["shadow-catalogue"],"message":"本地模型已就绪"}
        return evidence
    finally:
        try:
            http(port,"/api/service/stop",{},2)
            wait(lambda:not living(service_pid),"cleanup",10)
        except (OSError,NameError,TimeoutError):
            pass


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("executable",type=Path)
    parser.add_argument("--history-db",required=True,type=Path)
    parser.add_argument("--rounds",type=int,default=3)
    opts=parser.parse_args()
    source=opts.history_db.resolve()
    if not source.is_file():raise FileNotFoundError(source)
    class Models(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path!="/api/tags":return self.send_error(404)
            body=b'{"models":[{"name":"shadow-catalogue"}]}'
            self.send_response(200);self.send_header("Content-Length",str(len(body)));self.end_headers();self.wfile.write(body)
        def log_message(self,*args):pass
    config_file=json.loads((source.parent/"config.json").read_text(encoding="utf-8"))
    with TemporaryDirectory() as temp,ThreadingHTTPServer(("127.0.0.1",0),Models) as stub:
        Thread(target=stub.serve_forever,daemon=True).start()
        frozen=Path(temp)/"snapshot.db"
        copy_database(source,frozen)
        with closing(sqlite3.connect(frozen)) as db:
            q=db.execute("SELECT MAX(id) FROM questions").fetchone()[0]
        outputs=[]
        for index in range(opts.rounds):
            base=Path(temp)/str(index)
            base.mkdir()
            with ThreadPoolExecutor(2) as pool:
                futures=[pool.submit(single,kind,base,frozen,config_file,opts.executable.resolve(),stub.server_port,q)
                         for kind in ("python","rust")]
                a,b=[f.result() for f in futures]
            if a!=b:
                raise AssertionError([k for k in a if a[k]!=b.get(k)])
            outputs.append(digest(a))
        stub.shutdown()
    if len(set(outputs))!=1:raise AssertionError("service outcomes changed across rounds")
    print(json.dumps({"rounds":len(outputs),"question":q,"process_comparisons":len(a),"service_result_sha256":outputs[0]}))


if __name__=="__main__":
    if len(sys.argv)==2 and sys.argv[1] in ("reference-service","reference-open"):
        sys.exit(original(sys.argv[1].removeprefix("reference-")))
    main()
