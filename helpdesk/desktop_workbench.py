"""Standard-library desktop controls over the existing local workbench."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
from pathlib import Path
from queue import Queue, Empty
import socket
import sqlite3
from threading import Thread
import tkinter as tk
from tkinter import ttk, messagebox
import tomllib
import webbrowser
from .workbench_client import WorkbenchClient

from .runtime_paths import workspace_root
ROOT = workspace_root()
LABELS = {'polling': '空闲轮询收题', 'ack': '自动回复“收到”（脚本）',
          'answer': '自动生成答疑稿', 'question_bank': '上传已确认题目到远端题库',
          'paused': '暂停发送与答疑'}
COLLECTOR_STATES={'IDLE':'未启动','STARTING':'正在连接并同步消息','RUNNING':'正在轮询收题',
                  'WAITING':'等待新消息','STOPPING':'正在停止','STOPPED':'已停止','BLOCKED':'采集暂停：需要处理',
                  'DEGRADED':'本轮采集失败'}
COLLECTOR_ERRORS={'WECHAT_NOT_RUNNING':'请先启动并登录个人微信。',
    'WECHAT_PROCESS_UNAVAILABLE':'当前微信进程无法读取，请确认微信已正常登录。',
    'WECHAT_ACCOUNT_NOT_VERIFIED':'未找到已授权的微信账号，请确认登录账号。',
    'LIVE_ACCOUNT_NOT_VERIFIED':'微信登录账号与授权账号不一致，采集已停止。',
    'WECHAT_PROCESS_NOT_UNIQUE':'发现多个可用微信会话，请先确认要采集的账号。',
    'MESSAGE_CURSOR_NEEDS_REVIEW':'消息记录发生变化，需要核对后继续，原游标已保留。',
    'COLLECTION_UNAVAILABLE':'采集超时或客户端暂不可读，请稍后重新开启。'}


def backup_before_start(database, collector_config=None):
    paths = {Path(database).resolve()}
    if collector_config:
        data = tomllib.loads(Path(collector_config).read_text(encoding='utf-8'))
        paths.update(Path(value).resolve() for key, value in data.get('collector', {}).items()
                     if key in ('database', 'business_database'))
    backups = []
    for path in paths:
        if not path.is_file():
            continue
        target = ROOT / 'data/private/backups' / (path.stem + '-' +
                 datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f') + '.db')
        target.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as source, closing(sqlite3.connect(target)) as dest:
            source.backup(dest)
        backups.append(target)
    return backups


def connect_or_start(args):
    client = WorkbenchClient(f'http://127.0.0.1:{args.port}')
    with socket.socket() as sock:
        occupied = sock.connect_ex(('127.0.0.1', args.port)) == 0
    if occupied:
        state = client.state()
        if 'desktop_controls' not in state:
            raise ValueError('现有后台尚不支持桌面开关，请停止旧后台后再打开')
        if args.source_review_manifest:
            raise ValueError('该端口已有后台，附加配置不会被悄悄替换；请先停止旧后台或换端口')
        for field,section in (('automatic_delivery_config','automatic_delivery'),('automatic_answer_config','automatic_answer')):
            config=getattr(args,field)
            if config and state.get(section,{}).get('configuration_sha256')!=hashlib.sha256(config.read_bytes()).hexdigest():
                raise ValueError('现有后台使用其他自动化配置，请先停止旧后台或换端口')
        if args.collector_config and (state.get('collector') or {}).get('configuration_sha256') != hashlib.sha256(args.collector_config.read_bytes()).hexdigest():
            raise ValueError('现有后台使用其他采集配置，请先停止旧后台或换端口')
        if args.question_bank_config and state['desktop_controls'].get('question_bank', {}).get('configuration_sha256') != hashlib.sha256(args.question_bank_config.read_bytes()).hexdigest():
            raise ValueError('现有后台使用其他题库配置，请先停止旧后台或换端口')
        return client, None
    backup_before_start(args.db, args.collector_config)
    from .demo_server import DemoHTTPServer
    server = DemoHTTPServer(('127.0.0.1', args.port), args.db, processing_mode='ACK_ONLY',
        collector_config=args.collector_config, source_review_manifest=args.source_review_manifest,
        automatic_delivery_config=args.automatic_delivery_config, automatic_answer_config=args.automatic_answer_config,
        question_bank_config=args.question_bank_config, performance_enabled=True)
    Thread(target=server.serve_forever, name='desktop-local-workbench', daemon=True).start()
    return client, server


class DesktopWorkbench:
    def __init__(self, root, client, *, owns_server=False):
        self.root, self.client = root, client
        self.requests, self.results = Queue(maxsize=1), Queue()
        self.pending, self.closed = False, False
        self.refresh_after = None
        root.title('Answer Agent · 答疑工作台')
        root.geometry('650x570')
        root.minsize(540, 460)
        frame = ttk.Frame(root, padding=20)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text='答疑工作台', font=('Microsoft YaHei UI', 18, 'bold')).pack(anchor='w')
        ttk.Label(frame, text='个人微信收题 → 企业微信回复 · 无新题不唤醒模型').pack(anchor='w', pady=(4, 12))
        self.status = tk.StringVar(value='正在读取后台状态…')
        ttk.Label(frame, textvariable=self.status, wraplength=570).pack(anchor='w', pady=5)
        self.light_var=tk.BooleanVar(value=False)
        self.light_check=ttk.Checkbutton(frame,text='轻量模式：暂停全部后台',variable=self.light_var,
            command=lambda:self.submit('light_mode',self.light_var.get()))
        self.light_check.pack(anchor='w',pady=(6,10))
        self.variables, self.checks = {}, {}
        for key, label in LABELS.items():
            variable = tk.BooleanVar(value=False)
            self.variables[key] = variable
            check = ttk.Checkbutton(frame, text=label, variable=variable,
                command=lambda key=key: self.submit(key, self.variables[key].get()))
            check.pack(anchor='w', pady=5)
            self.checks[key] = check
            check.state(['disabled'])
        buttons = ttk.Frame(frame)
        buttons.pack(fill='x', pady=12)
        self.show_wecom = ttk.Button(buttons, text='企业微信置前', command=lambda: self.submit('show_wecom'))
        self.show_wecom.pack(side='left', padx=(0,8))
        self.collect = ttk.Button(buttons, text='立即采集', command=lambda: self.submit('collect_once'))
        self.collect.pack(side='left')
        ttk.Button(buttons, text='查看答疑与日报', command=lambda: webbrowser.open(client.url)).pack(side='left', padx=8)
        ttk.Button(buttons, text='运行流程监视', command=lambda: webbrowser.open(client.url+'/monitor')).pack(side='left', padx=8)
        self.details = tk.StringVar(value='')
        ttk.Label(frame, textvariable=self.details, wraplength=570, justify='left').pack(anchor='w', pady=8)
        ttk.Label(frame, text=('关闭此窗口会停止本窗口启动的后台。' if owns_server else
                              '已连接现有后台，关闭窗口不会停止该后台。'), wraplength=570).pack(anchor='w', side='bottom')
        Thread(target=self._worker, name='desktop-controls-http', daemon=True).start()
        self.submit()
        root.after(150, self._poll)

    def submit(self, control=None, enabled=None):
        if self.pending:
            return
        self.pending = True
        if self.refresh_after:
            self.root.after_cancel(self.refresh_after)
            self.refresh_after = None
        for check in self.checks.values():
            check.state(['disabled'])
        self.collect.state(['disabled'])
        self.show_wecom.state(['disabled'])
        self.light_check.state(['disabled'])
        self.requests.put_nowait((control, enabled))

    def _worker(self):
        while True:
            item = self.requests.get()
            if item is None:
                return
            try:
                control, enabled = item
                result = self.client.control(control, enabled) if control else None
                self.results.put((self.client.state(), None, result))
            except (OSError, ValueError) as error:
                self.results.put((None, str(error), None))

    def _poll(self):
        if self.closed:
            return
        try:
            state, error, result = self.results.get_nowait()
        except Empty:
            pass
        else:
            self.pending = False
            if error:
                self.status.set('读取或操作未完成：' + error)
                # Unknown command results are never retried automatically.
            else:
                self.render(state, result)
            self.show_wecom.state(['!disabled'])
            self.refresh_after=self.root.after(3000, self.refresh)
        self.root.after(150, self._poll)

    def refresh(self):
        self.refresh_after=None
        if not self.closed and not self.pending:
            self.submit()

    def render(self, state, result=None):
        controls = state['desktop_controls']
        light=controls.get('light_mode',{'mode':'RUNNING','enabled':False})
        self.light_var.set(light['enabled'])
        self.light_check.state(['!disabled'])
        self.light_check.configure(text='恢复全部后台' if light['enabled'] else '轻量模式：暂停全部后台')
        for key, variable in self.variables.items():
            item = controls.get(key, {})
            variable.set(controls['paused'] if key == 'paused' else item.get('enabled', False))
            self.checks[key].state(['!disabled'] if not light['enabled'] and (key == 'paused' or item.get('configured')) else ['disabled'])
        self.collect.state(['!disabled'] if controls['polling']['configured'] and not light['enabled'] else ['disabled'])
        collector = state.get('collector') or {}
        progress = collector.get('control') or {}
        phase=progress.get('state','NOT_CONFIGURED')
        self.status.set('采集：'+COLLECTOR_STATES.get(phase,'未配置')
                        + (' · 发送与答疑已暂停' if controls['paused'] else ''))
        if light['enabled']:
            self.status.set('正在等待本轮操作安全结束…' if light['mode']=='PAUSING' else '轻量模式 · 仅工作台运行')
        if (result or {}).get('result',{}).get('status')=='WINDOW_ACTIVATED_CHAT_NOT_YET_VERIFIED':
            self.status.set('企业微信已置前；尚未核验具体会话，未输入或发送消息。')
        missing = [LABELS[key] for key in ('polling', 'ack', 'answer', 'question_bank')
                   if not controls.get(key, {}).get('configured')]
        bank = controls.get('question_bank', {})
        last=progress.get('last_result') or {}
        sync=last.get('sync') or {}
        summary=(f"最近采集：新增 {sync.get('inserted_count',0)} 条，重复 {sync.get('duplicate_count',0)} 条。\n" if last else
                 '首次同步可能需要一些时间，请等待本轮完成。\n' if phase=='STARTING' else '')
        error=COLLECTOR_ERRORS.get(progress.get('error_code'),'本轮采集失败，原记录和游标保留；请重新开启或查看详情。')
        delivery=state.get('automatic_delivery',{})
        answer=state.get('automatic_answer',{})
        last_send=delivery.get('last_result') or {}
        understanding=answer.get('last_source_understanding') or {}
        understanding_label={'WAITING_FOR_DESKTOP_IDLE':'等待电脑空闲后取图',
            'NEEDS_ATTENTION':'题目需要处理','CONFIRMED':'题面与归属已确认','PAUSED':'已暂停'}.get(
                understanding.get('state'),understanding.get('state',''))
        automation=('收到：'+('已暂停' if delivery.get('paused') else '已开启' if controls['ack'].get('enabled') else '已关闭')
            +(' · '+str(delivery['attention_ack_count'])+'条失败或发送结果待核验' if delivery.get('attention_ack_count')
              else ' · 最近任务 '+last_send.get('state','等待新提问'))+'\n'
            +'答疑：'+('已开启，稿件待审核' if controls['answer'].get('enabled') else '已关闭')
            + (' · '+understanding_label if understanding else '')+'\n')
        self.details.set(summary+'未配置：' + ('、'.join(missing) or '无') + '\n'
                         + automation
                         + '题库：' + bank.get('state', '未配置') + '\n'
                         + (error+'\n' if progress.get('error_type') else '')
                         + '正式答案的审核和发送仍使用原有门禁；打开窗口不会开启发送。')

    def close(self):
        self.closed = True
        if self.refresh_after:
            self.root.after_cancel(self.refresh_after)
            self.refresh_after=None
        try:
            self.requests.put_nowait(None)
        except Exception:
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8768)
    parser.add_argument('--db', type=Path, default=ROOT / 'data/native-demo.db')
    defaults={'collector-config': ROOT / 'data/private/replica-runtime/collector.local.toml',
              'automatic-delivery-config': ROOT / 'data/private/automatic-delivery.local.json',
              'automatic-answer-config': ROOT / 'data/private/automatic-answer.local.json',
              'question-bank-config': ROOT / 'data/private/question-bank.local.json'}
    for name in ('collector-config', 'source-review-manifest', 'automatic-delivery-config', 'automatic-answer-config', 'question-bank-config'):
        default=defaults.get(name)
        parser.add_argument('--' + name, type=Path, default=default if default and default.is_file() else None)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error('端口无效')
    root = tk.Tk()
    root.withdraw()
    server = None
    try:
        client, server = connect_or_start(args)
        app = DesktopWorkbench(root, client, owns_server=server is not None)
        def close():
            app.close()
            root.destroy()
        root.protocol('WM_DELETE_WINDOW', close)
        root.deiconify()
        root.mainloop()
    except Exception as error:
        messagebox.showerror('工作台未启动', str(error), parent=root)
        root.destroy()
    finally:
        if server:
            server.shutdown()
            server.server_close()


if __name__ == '__main__':
    main()
