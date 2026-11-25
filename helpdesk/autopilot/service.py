"""Background service: keeps the worker alive and serves the desktop UI + API.

The UI stays available while the worker restarts. Everything the UI changes
goes to config.json or the SQLite store; the worker picks it up on its next
tick, so no restart is needed for any setting.
"""
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlparse

from . import config
from .store import Store, now_iso

log = logging.getLogger('autopilot')

STATUS_TEXT = {
    'COLLECTING': '收集中', 'READY': '待分析', 'CLASSIFYING': '分析中', 'NEEDS_CONTEXT': '补语境中', 'CLASSIFIED': '待作答',
    'ANSWERING': '作答中', 'ANSWERED': '待发送', 'SENDING': '发送中', 'SENT': '已发送',
    'IGNORED': '非问题', 'SKIPPED': '已跳过', 'HUMAN': '人工已答', 'FAILED': '失败',
}


def worker_command():
    if getattr(sys, 'frozen', False):
        return [sys.executable, 'run']
    python = sys.executable
    if python.lower().endswith('pythonw.exe'):
        console = Path(python).with_name('python.exe')
        python = str(console) if console.is_file() else python
    return [python, '-X', 'utf8', '-B', '-m', 'helpdesk.autopilot', 'run', '--quiet']


def service_command():
    if getattr(sys, 'frozen', False):
        return [sys.executable, 'service']
    python = sys.executable
    windowless = Path(python).with_name('pythonw.exe')
    return [str(windowless) if windowless.is_file() else python, '-X', 'utf8', '-B', '-m', 'helpdesk.autopilot', 'service']


def project_root():
    return Path(__file__).resolve().parents[2]


class Supervisor(threading.Thread):
    def __init__(self, settings):
        super().__init__(name='supervisor', daemon=True)
        self.settings = settings
        self.child = None
        self.restarts = 0
        self.started_at = None
        self.stopping = threading.Event()
        self.restart_requested = threading.Event()
        self.store = None       # set by serve(): unexpected exits go to the activity log as 报错

    def _error(self, text):
        if self.store is not None:
            try:
                self.store.event('ERROR', text)
            except Exception as error:
                log.warning('service: cannot log event: %s', error)

    def run(self):
        backoff = 5
        while not self.stopping.is_set():
            self.started_at = time.time()
            env = dict(os.environ, **{config.HOME_ENV: str(self.settings.data_dir)})
            cwd = None if getattr(sys, 'frozen', False) else str(project_root())
            log.info('service: starting worker')
            try:
                self.child = subprocess.Popen(worker_command(), cwd=cwd, env=env,
                                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            except OSError as error:
                log.error('service: cannot start worker: %s', error)
                self._error(f'工作进程启动失败，30 秒后再试：{error}')
                self.stopping.wait(30)
                continue
            trouble = None
            while self.child.poll() is None and not self.stopping.is_set():
                if self.restart_requested.wait(5):
                    self.restart_requested.clear()
                    log.info('service: worker restart requested')
                    self._kill()
                    backoff = 0
                    trouble = False                 # asked for in the workbench
                    break
                try:
                    age = time.time() - self.settings.heartbeat_path.stat().st_mtime
                except OSError:
                    age = time.time() - self.started_at
                if time.time() - self.started_at > 120 and age > 600:
                    log.error('service: worker heartbeat stale (%ds), restarting', age)
                    self._kill()
                    trouble = f'工作进程 {round(age / 60)} 分钟没有心跳（卡住了），已强制重启'
                    break
            if self.stopping.is_set():
                self._kill()
                return
            self.restarts += 1
            log.warning('service: worker exited with %s', self.child.returncode)
            if trouble is None:
                trouble = f'工作进程意外退出（退出码 {self.child.returncode}），已自动重启'
            if trouble:
                self._error(trouble)
            if backoff:
                backoff = 5 if time.time() - self.started_at > 600 else min(300, backoff * 2)
            self.stopping.wait(backoff)
            backoff = backoff or 5

    def _kill(self):
        if self.child and self.child.poll() is None:
            self.child.kill()
            try:
                self.child.wait(20)
            except subprocess.TimeoutExpired:
                pass

    def alive(self):
        return bool(self.child and self.child.poll() is None)


# ---- system helpers -----------------------------------------------------------
def _shortcut(path_expr, target, arguments, workdir, remove=False):
    script = ('$p = ' + path_expr + ';' +
              ('if (Test-Path -LiteralPath $p) { Remove-Item -LiteralPath $p }' if remove else
               '$s = (New-Object -ComObject WScript.Shell).CreateShortcut($p);'
               '$s.TargetPath = $env:AP_TARGET; $s.Arguments = $env:AP_ARGS; '
               '$s.WorkingDirectory = $env:AP_DIR; $s.Save()') + '; Write-Output $p')
    env = dict(os.environ, AP_TARGET=target, AP_ARGS=arguments, AP_DIR=workdir)
    result = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', script], env=env,
                            capture_output=True, text=True, timeout=30,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or 'shortcut failed')
    return result.stdout.strip()


def launch_target(background):
    if getattr(sys, 'frozen', False):
        return sys.executable, '--background' if background else '', str(Path(sys.executable).parent)
    command = service_command() if background else [service_command()[0], '-X', 'utf8', '-B', '-m', 'helpdesk.autopilot', 'open']
    return command[0], ' '.join(command[1:]), str(project_root())


STARTUP_LNK = "Join-Path ([Environment]::GetFolderPath('Startup')) 'Answer Autopilot.lnk'"
DESKTOP_LNK = "Join-Path ([Environment]::GetFolderPath('Desktop')) 'Answer Autopilot.lnk'"


def startup_enabled():
    folder = Path(os.environ.get('APPDATA', '')) / 'Microsoft/Windows/Start Menu/Programs/Startup'
    return (folder / 'Answer Autopilot.lnk').is_file()


# ---- API ------------------------------------------------------------------------
class Api:
    def __init__(self, settings, supervisor, server_holder):
        self.settings = settings
        self.supervisor = supervisor
        self.server_holder = server_holder
        self._settings_lock = threading.Lock()
        self.store = Store(settings.db_path)
        self.store.ensure_groups(settings.groups, settings.initially_enabled)
        self.started_at = now_iso()
        from .remote import Screen
        self.screen = Screen()

    def reload(self):
        self.settings = config.load(self.settings.data_dir)
        self.supervisor.settings = self.settings
        self.store.ensure_groups(self.settings.groups, self.settings.initially_enabled)

    # -- reads
    def _read_up_to(self, group):
        saved = self.store.get(f'read_boundary:{group}') or {}
        latest = self.store.one("SELECT MAX(id) AS id FROM messages WHERE group_name=? "
                                "AND role NOT IN ('context','record','recalled')", (group,))
        cursor_row = None
        if saved.get('last_id') == (latest['id'] or 0):
            cursor_row = next((r for r in saved.get('tail', []) if r['side'] != 'center'), None)
        last = cursor_row
        excerpt = saved.get('preview') if cursor_row else None
        if excerpt is None:
            # During interrupted ingestion the database can be ahead. For older
            # cursors only reuse a stored excerpt if the bubble itself matches.
            stored = self.store.one("SELECT side,sender,kind,fingerprint,text,seen_at FROM messages WHERE group_name=? "
                                    "AND side<>'center' AND role NOT IN ('context','record','recalled') ORDER BY id DESC LIMIT 1", (group,))
            last = cursor_row or stored
            if not last:
                return None
            matches = stored and all(last.get(k) == stored[k] for k in ('side', 'sender', 'kind', 'fingerprint'))
            excerpt = (stored['text'] or '')[:40] if matches else '[未保存摘录]'
        return dict(who='本账号' if last['side'] == 'right' else last.get('sender') or '?',
                    what='[图片]' if last['kind'] == 'image' else excerpt, at=last.get('seen_at'))

    def overview(self, query):
        from .remote import holding as remote_holding
        store, settings = self.store, self.settings
        try:
            heartbeat_age = round(time.time() - settings.heartbeat_path.stat().st_mtime)
        except OSError:
            heartbeat_age = None
        today = datetime.now().astimezone().date().isoformat()
        rows = store.all("SELECT status, created_at FROM questions WHERE status!='IGNORED'")
        todays = [r for r in rows if (r['created_at'] or '').startswith(today)]
        from .agent import in_duty
        names = set(settings.groups)
        groups = [g for g in store.groups() if g['name'] in names]
        from .common import group_on
        for g in groups:
            g['active'] = group_on(settings, g)
            g['calibrating'] = bool(store.get(f"calibrate:{g['name']}"))
            g['viewport_retries'] = store.get(f"viewport_retries:{g['name']}", 0)
            g['read_up_to'] = self._read_up_to(g['name'])
            g['retry_in'] = max(0, round((g.get('retry_at') or 0) - time.time()))
        from .delivery_queue import jobs, KEY
        ready = jobs(store, settings, {g['name'] for g in groups if g['active']}, summary_only=True)
        order = list(dict.fromkeys(store.get(KEY, {}).get('order', []) + list(ready)))
        delivery = [dict(group=g, question_id=ready[g]['row']['id'],
                         kind=ready[g]['kind'], sent_segments=ready[g]['row']['sent_segments'])
                    for g in order if g in ready]
        for g in groups:
            g['open'] = store.one("SELECT COUNT(*) n FROM questions WHERE group_name=? AND status IN "
                                  "('COLLECTING','READY','CLASSIFYING','NEEDS_CONTEXT','CLASSIFIED','ANSWERING','ANSWERED','SENDING')",
                                  (g['name'],))['n']
        activities = self.activities()
        scheduler = self.store.get('scheduler')
        held = [int(r['key'].split(':')[1]) for r in store.all("SELECT key FROM kv WHERE key LIKE 'delivery_hold:%'")]
        from .common import late_questions
        late = [dict(id=r['id'], group=r['group_name'], student=r['student'], kind=r['kind'], minutes=r['minutes'],
                     status=r['status']) for r in late_questions(store, settings)]
        return dict(
            service=dict(pid=os.getpid(), started_at=self.started_at, worker_alive=self.supervisor.alive(),
                         worker_restarts=self.supervisor.restarts, heartbeat_age=heartbeat_age),
            paused=bool(store.get('paused', False)),
            remote=(remote_holding(store) or {}).get('name'),
            duty=dict(hours=settings.duty_hours, weekend_start=settings.weekend_duty_start,
                      timezone=settings.duty_timezone, active=in_duty(settings)),
            test_mode=dict(on=settings.test_mode, group=settings.test_group) if settings.test_mode else None,
            writing_vision=store.get('writing_vision_status') if settings.writing_vision else None,
            key_configured=bool(settings.deepseek_key()),
            archive_needs_directory=settings.archive_enabled and settings.archive_directory is None,
            stats=dict(today=len(todays), today_sent=sum(r['status'] == 'SENT' for r in todays),
                       open=sum(r['status'] in STATUS_TEXT and r['status'] not in
                                ('SENT', 'IGNORED', 'SKIPPED', 'HUMAN', 'FAILED') for r in rows),
                       failed=sum(r['status'] == 'FAILED' for r in rows), total=len(rows)),
            groups=groups,
            delivery_queue=delivery,
            activities=activities,
            scheduler=scheduler,
            held=held,
            late=late,
            deadlines=dict(ack=settings.ack_deadline_minutes, answer=settings.answer_deadline_minutes),
            architecture=self.architecture(groups, activities, scheduler, held, delivery),
            events=store.all('SELECT * FROM events ORDER BY id DESC LIMIT 12'),
            status_text=STATUS_TEXT)

    def _health(self):
        """Local model and search service reachability, refreshed in the background at most once a minute."""
        cache = getattr(self, '_health_cache', None)
        if (cache is None or time.time() - cache['at'] > 60) and not getattr(self, '_health_busy', False):
            self._health_busy = True

            def run():
                try:
                    from . import local_intent, search
                    self._health_cache = dict(
                        at=time.time(),
                        local=local_intent.health(self.settings) if self.settings.local_intent_enabled or self.settings.semantic_review_enabled else None,
                        zyb=search.health(self.settings.data_dir) if self.settings.zyb_enabled else None)
                except Exception as error:     # never break the overview
                    log.warning('health check failed: %s', error)
                finally:
                    self._health_busy = False
            threading.Thread(target=run, daemon=True).start()
        return cache or {}

    def architecture(self, groups, activities, scheduler, held, delivery):
        """The processing chain as the overview draws it, each step with its live state.

        state: active (working now) / ok / idle / warn / bad / off. Counts are
        questions waiting at or inside that step right now.
        """
        s, store = self.settings, self.store
        from .agent import in_duty
        from .grading import credentials as u2_key
        from .youdao import credentials as youdao_key
        counts = {r['status']: r['n'] for r in store.all('SELECT status, COUNT(*) n FROM questions GROUP BY status')}
        ack_due = store.one("SELECT COUNT(*) n FROM questions WHERE ack_state='DUE' AND status NOT IN "
                            "('SENT','IGNORED','SKIPPED','HUMAN','FAILED')")['n']
        health = self._health()
        models = [a for a in activities if a['slot'] == 'model']
        window = next((a for a in activities if a['slot'] == 'window'), None)
        running = next((t for t in (scheduler or {}).get('tasks', []) if t.get('state') == 'RUNNING'), None)
        key = bool(s.deepseek_key())
        duty = in_duty(s)

        def doing(*words):
            return [dict(what=a['what'], question_id=a.get('question_id'), seconds=a['seconds'])
                    for a in models if any(w in a['what'] for w in words)]

        today = datetime.now().astimezone().date().isoformat()
        labels = {}
        for r in store.all("SELECT intent_result FROM questions WHERE created_at LIKE ? AND intent_result IS NOT NULL", (today + '%',)):
            try:
                label = json.loads(r['intent_result']).get('label')
            except (TypeError, ValueError):
                continue
            if label:
                labels[label] = labels.get(label, 0) + 1

        enabled = [g for g in groups if g.get('active', g['enabled'])]
        broken = [g['name'] for g in enabled if g.get('last_error')]
        reading = bool(window and (window['what'].startswith('读取') or '查找' in window['what'] or '往前翻' in window['what']
                                   or '往上翻屏' in window['what'] or '转发的聊天记录' in window['what']))
        sending = bool(window and window['what'].startswith('发送'))
        local = health.get('local')
        zyb = health.get('zyb')
        writing = store.get('writing_vision_status') if s.writing_vision else None
        last_archive = store.get('archive:last_run') or {}
        from . import usage
        spent = usage.summary(s)      # what the paid services did in the last 24 hours

        def node(id, title, sub, state, *, count=None, lines=(), now=()):
            return dict(id=id, title=title, sub=sub, state='active' if now and state not in ('bad', 'off') else state,
                        count=count, lines=[l for l in lines if l], now=list(now))

        nodes = [
            node('read', '企业微信读取', '后台截图 + 本地 OCR；未读角标唤醒，定时兜底',
                 'bad' if broken else 'off' if not enabled else 'ok' if duty else 'idle',
                 lines=[(f'测试模式：全天只读「{s.test_group}」' if s.test_mode else f'{len(enabled)}/{len(groups)} 个群开启')
                        + ('' if duty else '，非值守时段不收新题'),
                        ('读取出错：' + '、'.join(broken)) if broken else ''],
                 now=[dict(what=window['what'], seconds=window['seconds'])] if reading else ()),
            node('collect', '归题', f'学生停发 {int(s.settle_seconds)} 秒算发完；嗯嗯、好的这类回应不开新题',
                 'ok', count=counts.get('COLLECTING', 0),
                 lines=[f'收集中 {counts.get("COLLECTING", 0)} 道' if counts.get('COLLECTING') else '']),
            node('intent', f'本地意图（{s.local_model}）', '是不是提问；新题、追问、补充、异议……',
                 'off' if not s.local_intent_enabled else
                 ('warn' if s.local_model_fallback else 'bad') if local and not local.get('ok') else 'ok',
                 count=counts.get('READY', 0),
                 lines=[('本地模型未连接，' + ('暂由 DeepSeek 代判' if s.local_model_fallback else '题目会停住'))
                        if s.local_intent_enabled and local and not local.get('ok') else '',
                        ('今日：' + '、'.join(f'{k} {v}' for k, v in sorted(labels.items(), key=lambda kv: -kv[1]))) if labels else '',
                        f'等待判断 {counts["READY"]} 道' if counts.get('READY') else ''],
                 now=doing('本地模型判断')),
            node('u2', f'U2-Flash 看图判对错（{s.u2_model}）', '客观题照片上哪些题错了；学生点了题号就不看',
                 'off' if not s.u2_enabled else 'bad' if not u2_key(s) else 'ok',
                 lines=['没有配置 U2-Flash Key' if s.u2_enabled and not u2_key(s) else '',
                        usage.describe(spent, 'u2', label='调用')],
                 now=doing('U2-Flash 看图判对错')),
            node('plan', f'DeepSeek 判题型、拆任务（{s.classify_model}）', '题型、讲哪几题；整卷题号按试卷编号核对',
                 'bad' if not key else 'ok', count=counts.get('NEEDS_CONTEXT', 0),
                 lines=['没有配置 DeepSeek Key' if not key else '',
                        f'往前翻找题面 {counts["NEEDS_CONTEXT"]} 道' if counts.get('NEEDS_CONTEXT') else '',
                        usage.describe(spent, 'deepseek', only={'classify'})],
                 now=doing('判断题型')),
            node('search', '作业帮找原题 · 有道去手写', '原题帮 DeepSeek 看清题面、作答后核对答案',
                 'off' if not s.zyb_enabled and not s.youdao_erase_enabled else
                 'warn' if s.zyb_enabled and zyb and not zyb.get('ok') else 'ok',
                 lines=[('作业帮：' + (zyb.get('message') if zyb else '检查中')) if s.zyb_enabled else '作业帮搜题已关闭',
                        '有道去手写：' + ('已开启' if s.youdao_erase_enabled and all(youdao_key(s)) else
                                     '缺 Key' if s.youdao_erase_enabled else '已关闭'),
                        '印刷文字：' + {'local': '本机视觉模型（失败时用有道）', 'assisted': '有道保留题面，本机补查原卷',
                                    'joint': 'U2 + 本机核对阅读原卷，有道兜底'}.get(s.print_reader, '有道去手写'),
                        '本地原卷库：' + {'off': '已关闭', 'shadow': '并跑记录', 'supplement': '补充原卷'}.get(s.paper_bank_mode, s.paper_bank_mode),
                        usage.describe(spent, 'youdao', label='去手写')],
                 now=doing('作业帮')),
            node('answer', f'DeepSeek 作答（{s.answer_model}）', '按任务逐个讲；作文看原图，看不清的空让 U2 复核',
                 'bad' if not key else 'warn' if writing and writing.get('available') is False else 'ok',
                 count=counts.get('CLASSIFIED', 0) + counts.get('ANSWERING', 0),
                 lines=[f'作答中 {counts["ANSWERING"]} 道' if counts.get('ANSWERING') else '',
                        f'等待作答 {counts["CLASSIFIED"]} 道' if counts.get('CLASSIFIED') else '',
                        ('原文复核：本地模型未连接' if local and not local.get('ok') else '阅读、七选五与完形开启原文复核') if s.semantic_review_enabled else '',
                        '作文模型未通过看图自检，作文按文字作答' if writing and writing.get('available') is False else '',
                        usage.describe(spent, 'deepseek', besides={'classify'})],
                 now=doing('DeepSeek 作答', '看图复核', '本地模型对照原文')),
            node('send', '发送', f'先回“收到”，{int(s.answer_delay_seconds)} 秒后逐段发；每段发后回读确认',
                 'bad' if held else 'ok', count=ack_due + counts.get('ANSWERED', 0) + counts.get('SENDING', 0),
                 lines=[f'待回“收到” {ack_due} 道' if ack_due else '',
                        f'待发讲解 {counts["ANSWERED"]} 道' if counts.get('ANSWERED') else '',
                        f'发送中 {counts["SENDING"]} 道' if counts.get('SENDING') else '',
                        f'{len(held)} 道发送结果无法确认，等人工处理：#' + '、#'.join(map(str, held)) if held else '',
                        f'队列 {len(delivery)} 条到期' if delivery else ''],
                 now=[dict(what=window['what'], seconds=window['seconds'])] if sending else ()),
            node('archive', '非值守归档', '已答的题写成 Markdown，痛点汇总',
                 'off' if not s.archive_enabled else 'bad' if last_archive.get('error') else 'ok',
                 lines=[('上次：' + str(last_archive.get('at') or '')[:16].replace('T', ' ')
                         + ('，出错' if last_archive.get('error') else '')) if s.archive_enabled and last_archive else ''],
                 now=[dict(what=a['what'], seconds=a['seconds']) for a in activities if a['what'].startswith('整理归档')]),
        ]
        return dict(nodes=nodes,
                    window=dict(what=window['what'] if window else '', seconds=window['seconds'] if window else 0,
                                task=running.get('name') if running else None),
                    duty=duty, paused=bool(store.get('paused', False)))

    def questions(self, query):
        fields = ('q.id, q.created_at, q.group_name, q.student, q.kind, q.targets, q.status, q.last_error'
                  if query.get('view') == 'summary' else 'q.*')
        # Only 80 characters are displayed. Read at most 80 nonempty excerpts in
        # message order, even for a forwarded record with a long transcript.
        sql = f"""SELECT {fields},
            COALESCE((SELECT substr(group_concat(excerpt, ' '), 1, 80) FROM
                        (SELECT substr(text, 1, 80) AS excerpt FROM messages
                         WHERE question_id=q.id AND kind='text' AND text<>''
                         ORDER BY id LIMIT 80)),
                     (SELECT '[图片] ' || substr(COALESCE(text, ''), 1, 40) FROM messages
                      WHERE question_id=q.id ORDER BY id LIMIT 1), '') AS preview,
            (SELECT COUNT(*) FROM messages WHERE question_id=q.id AND kind='image') AS images
            FROM questions q WHERE 1=1"""
        args = []
        if query.get('status'):
            statuses = query['status'].split(',')
            sql += f' AND status IN ({",".join("?" * len(statuses))})'
            args += statuses
        if query.get('group'):
            sql += ' AND group_name=?'
            args.append(query['group'])
        needle = (query.get('q') or '').strip()
        if needle:
            sql += (" AND (instr(q.student, ?) OR instr(q.answer, ?) OR instr(preview, ?) OR EXISTS "
                    "(SELECT 1 FROM messages WHERE question_id=q.id AND instr(text, ?)))")
            args.extend([needle] * 4)
        sql += ' ORDER BY q.id DESC LIMIT ?'
        args.append(int(query.get('limit') or 200))
        return dict(items=self.store.all(sql, args), status_text=STATUS_TEXT)

    def question(self, query):
        qid = int(query['id'])
        row = self.store.one('SELECT * FROM questions WHERE id=?', (qid,))
        if not row:
            raise KeyError('question not found')
        parts = self.store.all('SELECT id, kind, text, image_path, seen_at, quote FROM messages WHERE question_id=? ORDER BY id', (qid,))
        for part in parts:
            part['has_original'] = bool(part['image_path'] and Path(part['image_path']).is_file())
            part['has_thumb'] = (self.settings.thumbs_dir / f'{part["id"]}.png').is_file()
            part.pop('image_path')
        history = self.store.all("SELECT id, status, created_at, kind FROM questions WHERE group_name=? AND student=? "
                                 "AND id<>? ORDER BY id DESC LIMIT 10", (row['group_name'], row['student'], qid))
        from .segments import answer_messages
        pieces = answer_messages(row, self.settings.max_message_chars)
        send_after = None
        if row['ack_at'] and row['status'] in ('CLASSIFIED', 'ANSWERING', 'ANSWERED'):
            send_after = datetime.fromtimestamp(row['ack_at'] + self.settings.answer_delay_seconds).astimezone().isoformat(timespec='seconds')
        from .brain import TYPES
        from datetime import timedelta
        since = (datetime.now().astimezone() - timedelta(hours=24)).isoformat(timespec='seconds')
        thread = []
        for item in self.store.all("SELECT id, status, kind, answer, created_at FROM questions WHERE group_name=? "
                                   "AND student=? AND id<? AND created_at>=? ORDER BY id DESC LIMIT 6",
                                   (row['group_name'], row['student'], qid, since)):
            asked = self.store.all('SELECT kind, text FROM messages WHERE question_id=? ORDER BY id', (item['id'],))
            words = ' '.join(p['text'] or '' for p in asked if p['kind'] == 'text').strip()
            images = sum(p['kind'] == 'image' for p in asked)
            thread.insert(0, dict(id=item['id'], status=item['status'], kind=item['kind'], at=item['created_at'],
                                  asked=((f'[图片×{images}] ' if images else '') + words)[:240],
                                  answer=(item['answer'] or '')[:360]))
        try:
            plan = json.loads(row['plan']) if row.get('plan') else []
        except ValueError:
            plan = []
        timeline = self.store.all('SELECT at, level, text FROM events WHERE question_id=? ORDER BY id', (qid,))
        delivery = dict(hold=self.store.get(f'delivery_hold:{qid}'), retry=self.store.get(f'delivery_retry:{qid}'),
                        pending=self.store.get(f'delivery_pending:{qid}'))
        return dict(question=row, parts=parts, history=history, thread=thread, plan=plan, segments=pieces, send_after=send_after,
                    timeline=timeline, delivery=delivery,
                    types=TYPES, status_text=STATUS_TEXT)

    def image(self, query):
        row = self.store.one('SELECT image_path FROM messages WHERE id=?', (int(query['id']),))
        if query.get('variant') != 'thumb' and row and row['image_path'] and Path(row['image_path']).is_file():
            path = Path(row['image_path'])
        else:
            path = self.settings.thumbs_dir / f'{int(query["id"])}.png'
        data = path.read_bytes()
        kind = 'image/png' if data[:4] == b'\x89PNG' else 'image/jpeg' if data[:2] == b'\xff\xd8' else \
            (mimetypes.guess_type(path.name)[0] or 'application/octet-stream')
        return kind, data

    def settings_view(self, query):
        value = self.settings.public()
        key = self.settings.deepseek_key()
        from .youdao import credential_status
        value['youdao_credentials'] = credential_status(self.settings)
        from .grading import credential_status as u2_status
        value.update(u2_status(self.settings))
        from .brave_search import read_key
        value['brave_search_configured'] = bool(read_key(self.settings))
        value.update(archive_last_run=self.store.get('archive:last_run'), archive_last_id=self.store.get('archive:last_id', 0))
        from .notify import categories as mail_categories, password as mail_password, server as mail_server
        host, port = mail_server(self.settings)
        value.update(mail_configured=bool(mail_password(self.settings)), mail_error=self.store.get('mail_notice:error'),
                     mail_server=f'{host}:{port}' if host else '', mail_categories=mail_categories())
        from .remote import devices_view, lan_addresses
        value.update(remote_devices=devices_view(self.store), remote_addresses=lan_addresses())
        from .brain import answer_spec, default_answer_spec
        value.update(answer_spec_effective=answer_spec(self.settings), answer_spec_default=default_answer_spec(),
                     answer_spec_custom=bool((self.settings.answer_spec or '').strip()))
        value.update(key_configured=bool(key), key_hint=('…' + key[-4:]) if len(key) > 8 else '',
                     autostart=startup_enabled(), frozen=bool(getattr(sys, 'frozen', False)),
                     log_path=str(self.settings.log_path), executable=sys.executable)
        return value

    def activities(self):
        """What the background is doing right now: the window thread and each model job."""
        now = time.time()
        result = []
        for row in self.store.all("SELECT key, value FROM kv WHERE key LIKE 'activity:%'"):
            try:
                value = json.loads(row['value'])
            except ValueError:
                continue
            value['slot'] = 'window' if row['key'] == 'activity:window' else 'model'
            value['seconds'] = round(now - (value.get('since') or now))
            result.append(value)
        if not self.supervisor.alive():
            result.insert(0, dict(slot='window', what='工作进程未运行（正在重启）', seconds=0))
        result.sort(key=lambda a: (a['slot'] != 'window', -a['seconds']))
        return result

    def events(self, query):
        sql = 'SELECT * FROM events WHERE 1=1'
        args = []
        if query.get('level'):
            sql += ' AND level=?'
            args.append(query['level'])
        if query.get('group'):
            sql += ' AND (group_name=? OR text LIKE ?)'
            args += [query['group'], query['group'] + '%']
        if query.get('question'):
            sql += ' AND question_id=?'
            args.append(int(query['question']))
        sql += ' ORDER BY id DESC LIMIT ?'
        args.append(int(query.get('limit') or 300))
        return dict(items=self.store.all(sql, args))

    def log_tail(self, query):
        lines = int(query.get('lines') or 400)
        try:
            with open(self.settings.log_path, 'rb') as stream:
                stream.seek(0, 2)
                size = stream.tell()
                stream.seek(max(0, size - 400_000))
                text = stream.read().decode('utf-8', 'replace')
        except OSError:
            text = ''
        return dict(text='\n'.join(text.splitlines()[-lines:]))

    # -- writes
    def save_settings(self, body):
        changes = body.get('changes') or {}
        if any(k.startswith('remote_') for k in changes):
            self._local_only(body)      # a phone cannot open or move its own way in
        with self._settings_lock:
            config.save(self.settings, changes)
            self.reload()
        self.store.event('INFO', '设置已更新：' + '、'.join(changes))
        return self.settings_view({})

    def set_key(self, body):
        key = (body.get('key') or '').strip()
        if key:
            self.settings.key_path.write_text(key, encoding='utf-8')
            self.store.event('INFO', 'DeepSeek Key 已保存')
        elif self.settings.key_path.exists():
            self.settings.key_path.unlink()
            self.store.event('INFO', 'DeepSeek Key 已清除')
        # Questions waiting only for the key can go right away.
        self.store.run("UPDATE questions SET next_try_at=0 WHERE last_error LIKE '%KEY_MISSING%' OR last_error LIKE '%HTTP_401%'")
        return self.settings_view({})

    def test_deepseek(self, body):
        from .brain import DeepSeek
        started = time.time()
        try:
            brain = DeepSeek(self.settings)
            reply = brain.ping()
            if self.settings.writing_vision:
                from .writing_units import model, probe_vision
                try:
                    capable = probe_vision(brain)
                except (OSError, RuntimeError, ValueError, KeyError, IndexError):
                    capable = False
                self.store.put('writing_vision_status', dict(model=model(self.settings), available=capable))
                reply += ' · ' + ('作文原图可读' if capable else '作文使用文字识别')
            return dict(ok=True, seconds=round(time.time() - started, 1), reply=reply[:60],
                        writing=capable if self.settings.writing_vision else None)
        except Exception as error:
            return dict(ok=False, seconds=round(time.time() - started, 1), error=str(error))

    def test_wecom(self, body):
        from . import vision
        from .wecom import WeComWindow
        try:
            frame = WeComWindow().capture()
            layout = vision.detect_layout(frame.image)
            messages = vision.parse_chat(frame.image, layout)
            return dict(ok=True, title=vision.read_title(frame.image, layout), size=list(frame.size),
                        messages=[dict(side=m.side, kind=m.kind, sender=m.sender, text=m.text[:80]) for m in messages[-8:]])
        except Exception as error:
            return dict(ok=False, error=str(error))

    def test_layout(self, body):
        """Adaptability self-check on a live capture: other scales and window heights (layout_check)."""
        from .layout_check import check_image
        from .wecom import WeComWindow
        started = time.time()
        try:
            result = check_image(WeComWindow().capture().image)
            return dict(result, seconds=round(time.time() - started, 1))
        except Exception as error:
            return dict(ok=False, error=str(error), seconds=round(time.time() - started, 1))

    def test_zyb(self, body):
        from .search import health
        return health(self.settings.data_dir)

    def test_local_model(self, body):
        from .local_intent import health
        return health(self.settings)

    def balances(self, query):
        from .balance import snapshot
        return snapshot(self.settings, self.store)

    def refresh_balances(self, body):
        from .balance import snapshot
        return snapshot(self.settings, self.store, refresh=True)

    def set_youdao_key(self, body):
        path = self.settings.data_dir / 'youdao.key'
        if body.get('clear') is True:
            path.unlink(missing_ok=True)
            self.store.event('INFO', '有道应用凭证已清除')
        else:
            app_key = str(body.get('app_key') or '').strip()
            app_secret = str(body.get('app_secret') or '').strip()
            if not app_key or not app_secret:
                raise ValueError('请同时填写应用 ID 和应用密钥')
            temporary = path.with_suffix('.key.tmp')
            temporary.write_bytes(json.dumps(dict(app_key=app_key, app_secret=app_secret)).encode('utf-8'))
            os.replace(temporary, path)
            self.store.event('INFO', '有道应用凭证已保存')
        return self.settings_view({})

    def set_brave_key(self, body):
        from .brave_search import save_key
        self._local_only(body)
        key = body.get('key')
        if not isinstance(key, str):
            raise ValueError('请填写 Brave Search Key')
        save_key(self.settings, key.strip())
        return dict(brave_search_configured=bool(key.strip()))

    def set_u2_key(self, body):
        path = self.settings.data_dir / 'u2.key'
        key = str(body.get('key') or '').strip()
        if key:
            temporary = path.with_suffix('.key.tmp')
            temporary.write_bytes(key.encode('utf-8'))
            os.replace(temporary, path)
            self.store.event('INFO', 'U2-Flash Key 已保存')
        else:
            path.unlink(missing_ok=True)
            self.store.event('INFO', 'U2-Flash Key 已清除')
        return self.settings_view({})

    def set_mail_key(self, body):
        from .notify import save_password
        if save_password(self.settings, str(body.get('key') or '')):
            self.store.event('INFO', '发信邮箱的授权码已保存')
        else:
            self.store.event('INFO', '发信邮箱的授权码已清除')
        self.store.run("DELETE FROM kv WHERE key='mail_notice:error'")
        return self.settings_view({})

    def test_mail(self, body):
        from .notify import test
        return test(self.settings)

    # -- phone access (remote.py); '_device' is set by the HTTP handler: this computer or a paired phone
    def _local_only(self, body):
        if (body.get('_device') or {}).get('id') != 'local':
            raise ValueError('这个操作只能在电脑上做')

    def remote_state(self, query):
        from . import remote
        who = query.get('_device') or {}
        holder = remote.holding(self.store)
        return dict(holder=holder and dict(name=holder['name'], mine=holder['device'] == who.get('id'),
                                           idle_left=max(0, round(remote.IDLE_SECONDS - (time.time() - holder['input'])))),
                    yielded=remote.program_yielded(self.store),
                    window=(self.store.get('activity:window') or {}).get('what', ''))

    def remote_take(self, body):
        from . import remote
        remote.take(self.store, body['_device'])
        return self.remote_state(dict(_device=body['_device']))

    def remote_release(self, body):
        from . import remote
        remote.release(self.store, body['_device'])
        return self.remote_state(dict(_device=body['_device']))

    def remote_heartbeat(self, body):
        from . import remote
        remote.touch(self.store, body['_device'])
        return self.remote_state(dict(_device=body['_device']))

    def remote_input(self, body):
        from . import remote
        if not remote.touch(self.store, body['_device'], typed=True):
            raise ValueError('还没有接管窗口，或接管已到期')
        if not remote.program_yielded(self.store):
            raise ValueError('程序正在用窗口，做完手上这一步就让出来，请稍等几秒')
        self.screen.act(body)
        return dict(ok=True)

    def remote_pair_code(self, body):
        self._local_only(body)
        from . import remote
        return remote.new_code(self.store)

    def remote_forget(self, body):
        self._local_only(body)
        from . import remote
        remote.forget(self.store, str(body.get('id') or ''))
        return self.settings_view({})

    def preview_mail(self, body):
        """The alert mail the latest WARN / ERROR would produce; nothing is sent."""
        from .notify import classify, compose
        row = self.store.one("SELECT id, at, level, text, question_id FROM events WHERE level IN ('WARN','ERROR') "
                             "AND text NOT LIKE '提醒邮件%' ORDER BY id DESC LIMIT 1")
        if row is None:
            return dict(subject='', body='还没有警告或报错。')
        category = classify(row['level'], row['text'])
        number = row['question_id'] or (lambda m: int(m[1]) if m else None)(re.search(r'#(\d+)', row['text'] or ''))
        subject, text = compose(self.settings, self.store, [dict(
            event=row['id'], at=row['at'], level=category['level'] or row['level'], raw_level=row['level'],
            label=category['label'], question=number, queued=time.time())])
        return dict(subject=subject, body=text)

    def run_archive(self, body):
        """Start the off-duty archive now (in the background); progress shows in the settings page."""
        from . import archive
        from .brain import DeepSeek
        if self.settings.archive_directory is None:
            raise ValueError('请先填写归档仓库目录并保存设置')

        def job():
            try:
                result = archive.run(self.settings, self.store, DeepSeek(self.settings), manual=True)
                self.store.event('INFO', f'手动整理：归档 {result["count"]} 道题'
                                 + ('，已推送' if result.get('pushed') else '，已提交到本地仓库' if result.get('committed') else '')
                                 + (f'；推送失败：{result["error"]}' if result.get('error') else ''))
            except Exception as error:
                self.store.event('WARN', f'手动整理失败：{error}')
        threading.Thread(target=job, name='archive', daemon=True).start()
        return dict(started=True)

    def test_u2(self, body):
        from .grading import ping
        started = time.time()
        try:
            reply = ping(self.settings)
            return dict(ok=True, seconds=round(time.time() - started, 1), reply=reply[:60])
        except Exception as error:
            return dict(ok=False, seconds=round(time.time() - started, 1), error=str(error))

    def pause(self, body):
        self.store.put('paused', bool(body.get('paused')))
        self.store.event('INFO', '已暂停全部' if body.get('paused') else '已恢复运行')
        return self.overview({})

    def group_toggle(self, body):
        self.store.set_enabled(body['name'], bool(body['enabled']))
        self.store.event('INFO', f'{body["name"]} 已{"开启" if body["enabled"] else "关闭"}')
        return self.overview({})

    def group_add(self, body):
        name = (body.get('name') or '').strip()
        if not name:
            raise ValueError('群名称不能为空')
        with self._settings_lock:
            if name not in self.settings.groups:
                config.save(self.settings, {'groups': self.settings.groups + [name]})
                self.reload()
        self.store.event('INFO', f'已添加群 {name}')
        return self.overview({})

    def group_remove(self, body):
        name = body['name']
        with self._settings_lock:
            config.save(self.settings, {'groups': [g for g in self.settings.groups if g != name]})
            self.reload()
            self.store.run('UPDATE groups SET enabled=0 WHERE name=?', (name,))
        self.store.event('INFO', f'已移除群 {name}')
        return self.overview({})

    def group_reset(self, body):
        """Calibrate the read position (the old "重新读取" re-applied first-read rules, which could
        take student messages after the last teacher reply for new questions)."""
        name = body['name']
        if name not in self.settings.groups:
            raise ValueError('没有这个群')
        skip = bool(body.get('skip_open'))
        self.store.put(f'calibrate:{name}', dict(at=time.time(), skip_open=skip))
        self.store.event('INFO', f'{name}：已请求校准已读位置，下一次读取时把当前最新画面都算已读'
                         + ('，并跳过这个群未发完的题' if skip else ''), group=name)
        return self.overview({})

    def question_action(self, body):
        qid, action = int(body['id']), body['action']
        row = self.store.one('SELECT * FROM questions WHERE id=?', (qid,))
        if not row:
            raise KeyError('question not found')
        if action == 'disclose_pending_reference':
            from .photo_makeup import disclose_pending_reference
            return disclose_pending_reference(self.store, qid, self.settings.max_message_chars)
        if action == 'check_photo_coverage':
            from .photo_makeup import queue_missing_photos
            new = queue_missing_photos(self.store, qid)
            return dict(id=qid, supplement=new)
        if action == 'retry':
            with self.store.tx() as db:
                db.execute("UPDATE questions SET status=CASE WHEN answer IS NOT NULL THEN 'ANSWERED' WHEN kind IS NOT NULL "
                           "THEN 'CLASSIFIED' ELSE 'READY' END, attempts=0, next_try_at=0, last_error=NULL, updated_at=? WHERE id=?",
                           (time.time(), qid))
                retry = self.store.get(f'delivery_retry:{qid}')
                if retry:
                    self.store.put(f'delivery_retry:{qid}', dict(retry, retry_at=0))
        elif action in ('regenerate', 'reclassify'):
            if action == 'regenerate':
                self.store.run("UPDATE questions SET status=CASE WHEN kind IS NOT NULL THEN 'CLASSIFIED' ELSE 'READY' END, "
                               "answer=NULL, answer_messages=NULL, summary=NULL, check_note=NULL, sent_segments=0, "
                               "send_started_at=NULL, attempts=0, next_try_at=0, last_error=NULL, updated_at=? WHERE id=?",
                               (time.time(), qid))
            else:
                self.store.run("UPDATE questions SET status='READY', kind=NULL, targets=NULL, reason=NULL, answer=NULL, "
                               "answer_messages=NULL, plan=NULL, summary=NULL, check_note=NULL, search_result=NULL, "
                               "intent_result=NULL, context_plan=NULL, grading=NULL, sent_segments=0, send_started_at=NULL, "
                               "attempts=0, next_try_at=0, last_error=NULL, updated_at=? WHERE id=?", (time.time(), qid))
            # A new answer starts from its first paragraph: the old one's send progress
            # would have it skip or "recover" paragraphs it never sent (11-20 #56).
            for key in (f'delivery_confirmed:{qid}', f'delivery_retry:{qid}', f'delivery_pending:{qid}', f'late:{qid}'):
                self.store.run('DELETE FROM kv WHERE key=?', (key,))
            # Deadlines count from now: asked again from the workbench, not late (11-21 #67 "已等 1056 分钟").
            self.store.put(f'deadline_from:{qid}', time.time())
        elif action == 'set_kind':
            from .brain import TYPES
            if body.get('kind') not in TYPES:
                raise ValueError('未知的题型')
            self.store.run("UPDATE questions SET status='CLASSIFIED', kind=?, targets=COALESCE(targets,'全部'), answer=NULL, plan=NULL, "
                           "context_plan=json_set(CASE WHEN json_valid(context_plan) AND json_type(context_plan)='object' THEN context_plan ELSE '{}' END,'$.manual_kind',?), "
                           "summary=NULL, check_note=NULL, sent_segments=0, attempts=0, next_try_at=0, last_error=NULL "
                           ", updated_at=? WHERE id=?", (body['kind'], body['kind'], time.time(), qid))
        elif action == 'answer_anyway':
            self.store.run("UPDATE questions SET status='CLASSIFIED', kind=COALESCE(kind,'其他英语问题'), "
                           "targets=COALESCE(targets,'全部'), attempts=0, next_try_at=0, last_error=NULL, updated_at=? WHERE id=?",
                           (time.time(), qid))
        elif action == 'save_answer':
            text = (body.get('answer') or '').strip()
            if not text:
                raise ValueError('回答不能为空')
            from .segments import answer_messages, check_summary, freeze_messages, split_summary, writing_blocks
            body, summary = split_summary(text)
            with self.store.tx() as db:
                row = self.store.one('SELECT * FROM questions WHERE id=?', (qid,))
                summary = summary or row['summary'] or ''
                pending = self.store.get(f'delivery_pending:{qid}') or {}
                sent = int(row['sent_segments'] or 0)
                if row['status'] in ('ANSWERED', 'SENDING') and (sent or pending.get('kind') == 'answer'):
                    if pending and (pending.get('phase') != 'prepared' or pending.get('index') != sent):
                        raise ValueError('当前段正在等待回读，确认后可以修改后续段落')
                    prefix = (self.settings.reply_prefix or '').format(name=row['student'])
                    limit = self.settings.max_message_chars
                    parts = freeze_messages(writing_blocks(body), prefix, limit)
                    previous = answer_messages(row, limit)
                    keep = sent + int(bool(pending))
                    if (len(parts) < keep or parts[:keep] != previous[:keep]
                            or (pending and parts[sent] != pending['text'])):
                        raise ValueError('已发送或正在输入的段落须保留原文，可以修改后续段落')
                    db.execute('UPDATE questions SET answer=?, answer_messages=?, summary=?, check_note=?, '
                               'updated_at=? WHERE id=?', (body, json.dumps(parts, ensure_ascii=False), summary,
                                                         check_summary(body, summary), time.time(), qid))
                else:
                    db.execute("UPDATE questions SET answer=?, answer_messages=NULL, summary=?, check_note=?, sent_segments=0, "
                               "status='ANSWERED', updated_at=?, send_started_at=NULL, sent_at=NULL, next_try_at=0, "
                               "last_error=NULL, attempts=0 WHERE id=?", (body, summary, check_summary(body, summary), time.time(), qid))
                    if pending.get('kind') != 'ack':
                        self._clear_delivery(qid)
                    db.execute('DELETE FROM kv WHERE key=?', (f'delivery_confirmed:{qid}',))
        elif action == 'skip':
            self.store.run("UPDATE questions SET status='SKIPPED' WHERE id=?", (qid,))
        elif action == 'mark_sent':
            self.store.run("UPDATE questions SET status='SENT', sent_at=? WHERE id=?", (now_iso(), qid))
            self._clear_delivery(qid)
        elif action == 'mark_human':
            # A teacher answered by hand (e.g. earlier, while the program was not reading):
            # keep what was really delivered and what the teacher said, for the archive.
            if row['status'] == 'SENDING':
                raise ValueError('这道题正在发送，等这一段发完或发送暂停后再标记')
            text = (body.get('text') or '').strip()
            sent = int(row['sent_segments'] or 0)
            delivered = ''
            if sent and row['answer_messages']:
                try:
                    delivered = '\n\n'.join(json.loads(row['answer_messages'])[:sent])
                except ValueError:
                    delivered = ''
            answer = (f'{delivered}\n\n【老师人工回复】\n{text}' if delivered else text) if text else (delivered or None)
            self.store.run("UPDATE questions SET status='HUMAN', answer=?, summary='（老师人工回复）', last_error=NULL "
                           "WHERE id=?", (answer, qid))
            self._clear_delivery(qid)
            self.store.event('INFO', f'#{qid} 已标记为老师人工回复' + ('，回复原文已记录' if text else ''), qid, row['group_name'])
        elif action in ('confirm_segment', 'resend_segment'):
            with self.store.tx():
                hold = self.store.get(f'delivery_hold:{qid}')
                if not hold or ('hold_since' in body and body['hold_since'] != hold['since']):
                    return self.question({'id': qid})
                row = self.store.one('SELECT * FROM questions WHERE id=?', (qid,))
                pending = self.store.get(f'delivery_pending:{qid}') or {}
                done = row['sent_segments'] or 0
                if action == 'confirm_segment':
                    from .delivery_queue import yielded
                    from .segments import answer_messages
                    if pending.get('kind') == 'ack' or (row['ack_state'] == 'DUE' and not pending):
                        self.store.run("UPDATE questions SET ack_state='SENT', ack_at=? WHERE id=?", (time.time(), qid))
                    else:
                        done += 1
                        self.store.run('UPDATE questions SET sent_segments=? WHERE id=?', (done, qid))
                        from .writing_units import confirm_units
                        confirm_units(self.store, row, done)
                        if done >= len(answer_messages(row, self.settings.max_message_chars)):
                            self.store.run("UPDATE questions SET status='SENT', sent_at=? WHERE id=?", (now_iso(), qid))
                            if row.get('plan'):
                                self.store.put(f'photo_coverage:{qid}', True)
                        yielded(self.store, row['group_name'], self.settings.segment_interval_seconds)
                    if pending.get('text'):
                        # The teacher saw it in the chat: it is ours from now on
                        # (not taken for a manual reply, and a readback boundary).
                        from .cursor import SendLedger
                        SendLedger(self.store).append(row['group_name'], pending['text'], question_id=qid,
                                                      index=pending.get('index', 0), kind=pending.get('kind') or 'answer')
                self.store.put(f'delivery_confirmed:{qid}', done)
                self._clear_delivery(qid)
        else:
            raise ValueError('unknown action')
        self.store.event('INFO', f'题目 #{qid}：{action}')
        return self.question({'id': qid})

    def _clear_delivery(self, qid):
        for key in (f'delivery_pending:{qid}', f'delivery_hold:{qid}', f'delivery_retry:{qid}'):
            self.store.run('DELETE FROM kv WHERE key=?', (key,))

    def autostart(self, body):
        target, arguments, workdir = launch_target(background=True)
        if body.get('enabled'):
            _shortcut(STARTUP_LNK, target, arguments, workdir)
        else:
            _shortcut(STARTUP_LNK, target, arguments, workdir, remove=True)
        return self.settings_view({})

    def desktop_shortcut(self, body):
        target, arguments, workdir = launch_target(background=False)
        return dict(path=_shortcut(DESKTOP_LNK, target, arguments, workdir))

    def open_path(self, body):
        what = body.get('what')
        path = self.settings.data_dir if what == 'data' else self.settings.log_path
        os.startfile(str(path))
        return dict(ok=True)

    def restart_worker(self, body):
        self.supervisor.restart_requested.set()
        return dict(ok=True)

    def stop_service(self, body):
        def later():
            time.sleep(0.5)
            self.supervisor.stopping.set()
            self.supervisor._kill()
            self.server_holder[0].shutdown()
        threading.Thread(target=later, daemon=True).start()
        return dict(ok=True)


GET_ROUTES = {'/api/overview': 'overview', '/api/questions': 'questions', '/api/question': 'question',
              '/api/settings': 'settings_view', '/api/events': 'events', '/api/log': 'log_tail',
              '/api/balances': 'balances', '/api/remote/state': 'remote_state'}
LOCAL_DEVICE = dict(id='local', name='这台电脑')
POST_ROUTES = {'/api/settings': 'save_settings', '/api/key': 'set_key', '/api/test/deepseek': 'test_deepseek',
               '/api/test/zyb': 'test_zyb',
               '/api/test/local-model': 'test_local_model',
               '/api/youdao-key': 'set_youdao_key',
               '/api/brave-key': 'set_brave_key', '/api/u2-key': 'set_u2_key', '/api/test/u2': 'test_u2', '/api/archive/run': 'run_archive',
               '/api/mail-key': 'set_mail_key', '/api/test/mail': 'test_mail', '/api/mail/preview': 'preview_mail',
               '/api/remote/take': 'remote_take', '/api/remote/release': 'remote_release',
               '/api/remote/heartbeat': 'remote_heartbeat', '/api/remote/input': 'remote_input',
               '/api/remote/pair-code': 'remote_pair_code', '/api/remote/forget': 'remote_forget',
               '/api/balances/refresh': 'refresh_balances',
               '/api/test/wecom': 'test_wecom', '/api/test/layout': 'test_layout',
               '/api/pause': 'pause', '/api/group/toggle': 'group_toggle',
               '/api/group/add': 'group_add', '/api/group/remove': 'group_remove', '/api/group/reset': 'group_reset', '/api/group/calibrate': 'group_reset',
               '/api/question/action': 'question_action', '/api/system/autostart': 'autostart',
               '/api/system/shortcut': 'desktop_shortcut', '/api/system/open': 'open_path',
               '/api/service/restart-worker': 'restart_worker', '/api/service/stop': 'stop_service'}


def make_handler(api):
    from .balance import U2_SYNC_ORIGIN, U2_SYNC_PATH, YOUDAO_SYNC_PATH, receive_u2_quota, receive_youdao_balance
    ui = config.bundle_dir() / 'ui'
    balance_receivers = {U2_SYNC_PATH: receive_u2_quota, YOUDAO_SYNC_PATH: receive_youdao_balance}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _local_request(self, extension=False):
            # Browsers supply Host and an Origin on writes. Local CLI clients
            # need no Origin, but must address this same loopback listener.
            port = self.server.server_port
            suffix = '' if port == 80 else f':{port}'
            hosts = {name + suffix for name in ('127.0.0.1', 'localhost')}
            authorities = self.headers.get_all('Host', [])
            origins = self.headers.get_all('Origin', [])
            if extension:
                return len(authorities) == 1 and authorities[0].lower() in hosts and origins == [U2_SYNC_ORIGIN]
            return (len(authorities) == 1 and authorities[0].lower() in hosts
                    and (not origins or origins == ['http://' + authorities[0].lower()])
                    and self.headers.get('Sec-Fetch-Site') != 'cross-site')

        def _send(self, code, data, kind='application/json; charset=utf-8'):
            if isinstance(data, (dict, list)):
                data = json.dumps(data, ensure_ascii=False, default=str)
            if isinstance(data, str):
                data = data.encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Frame-Options', 'DENY')
            self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
            if self.path in balance_receivers and self._local_request(extension=True):
                self.send_header('Access-Control-Allow-Origin', U2_SYNC_ORIGIN)
                self.send_header('Access-Control-Allow-Methods', 'POST')
                self.send_header('Access-Control-Allow-Headers', 'Content-Type')
                if self.headers.get('Access-Control-Request-Private-Network') == 'true':
                    self.send_header('Access-Control-Allow-Private-Network', 'true')
            self.end_headers()
            self.wfile.write(data)

        def _who(self):
            return LOCAL_DEVICE

        def do_GET(self):
            if not self._local_request():
                return self._send(403, {'error': 'local requests only'})
            url = urlparse(self.path)
            query = {k: v[-1] for k, v in parse_qs(url.query).items()}
            query['_device'] = self._who()
            try:
                if url.path == '/api/image':
                    kind, data = api.image(query)
                    return self._send(200, data, kind)
                if url.path == '/api/remote/frame':
                    data, size = api.screen.capture(query.get('w'))
                    return self._send(200, data, 'image/jpeg')
                if url.path in GET_ROUTES:
                    return self._send(200, getattr(api, GET_ROUTES[url.path])(query))
                name = 'index.html' if url.path in ('/', '') else url.path.lstrip('/')
                path = (ui / name).resolve()
                if path.is_file() and path.is_relative_to(ui.resolve()):
                    kind = mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
                    if kind.startswith('text/') or kind.endswith('javascript'):
                        kind += '; charset=utf-8'
                    return self._send(200, path.read_bytes(), kind)
                self._send(404, {'error': 'not found'})
            except (KeyError, ValueError, OSError, RuntimeError) as error:   # RuntimeError: WeCom window not available
                self._send(400, {'error': str(error)})
            except Exception as error:
                log.exception('GET %s failed', self.path)
                self._send(500, {'error': str(error)})

        def do_OPTIONS(self):
            if self.path in balance_receivers and self._local_request(extension=True):
                return self._send(204, b'')
            return self._send(403, {'error': 'local requests only'})

        def do_POST(self):
            if self.path in balance_receivers:
                if not self._local_request() and not self._local_request(extension=True):
                    return self._send(403, {'error': 'Local requests or balance sync extension only'})
                try:
                    length = int(self.headers.get('Content-Length') or 0)
                    if not 0 < length <= 65536:
                        raise ValueError('无效的余额数据大小')
                    body = json.loads(self.rfile.read(length))
                    if not isinstance(body, dict):
                        raise ValueError('无效的余额数据')
                    balance_receivers[self.path](api.settings, api.store, body)
                    return self._send(204, b'')
                except (ValueError, OSError) as error:
                    return self._send(400, {'error': str(error)})
            if not self._local_request():
                return self._send(403, {'error': 'local requests only'})
            url = urlparse(self.path)
            try:
                length = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(length) or b'{}')
                if not isinstance(body, dict):
                    raise ValueError('请求内容不对')
                body['_device'] = self._who()
                if url.path not in POST_ROUTES:
                    return self._send(404, {'error': 'not found'})
                self._send(200, getattr(api, POST_ROUTES[url.path])(body))
            except (KeyError, ValueError, RuntimeError, OSError) as error:
                self._send(400, {'error': str(error)})
            except Exception as error:
                log.exception('POST %s failed', self.path)
                self._send(500, {'error': str(error)})

    return Handler


# Over the LAN a paired phone may do what the workbench does, except change keys,
# open files on this computer, stop the program or let more devices in.
LAN_BLOCKED = {'/api/key', '/api/brave-key', '/api/u2-key', '/api/youdao-key', '/api/mail-key', '/api/system/open', '/api/system/shortcut',
               '/api/system/autostart', '/api/service/stop', '/api/remote/pair-code', '/api/remote/forget'}
LAN_PUBLIC = {'/pair', '/manifest.webmanifest', '/icon-192.png', '/icon-512.png', '/apple-touch-icon.png'}
COOKIE = 'ap_device'


def make_lan_handler(api):
    """The workbench for paired phones: the same pages and API, a device token instead of loopback."""
    from http.cookies import SimpleCookie
    from . import remote
    ui = config.bundle_dir() / 'ui'

    class LanHandler(make_handler(api)):
        def _token(self):
            cookie = SimpleCookie()
            try:
                cookie.load(self.headers.get('Cookie') or '')
            except Exception:
                return None
            return cookie[COOKIE].value if COOKIE in cookie else None

        def _who(self):
            return remote.device(api.store, self._token())

        def _local_request(self, extension=False):
            if extension:
                return False
            host = (self.headers.get('Host') or '').lower()
            origins = self.headers.get_all('Origin', [])
            return (self._who() is not None and (not origins or origins == ['http://' + host])
                    and self.headers.get('Sec-Fetch-Site') != 'cross-site')

        def _redirect(self, where):
            self.send_response(302)
            self.send_header('Location', where)
            self.send_header('Content-Length', '0')
            self.end_headers()

        def do_GET(self):
            path = urlparse(self.path).path
            if path in LAN_PUBLIC:
                name = 'pair.html' if path == '/pair' else path.lstrip('/')
                kind = mimetypes.guess_type(name)[0] or ('application/manifest+json' if name.endswith('webmanifest')
                                                         else 'application/octet-stream')
                if kind.startswith('text/'):
                    kind += '; charset=utf-8'
                return self._send(200, (ui / name).read_bytes(), kind)
            if self._who() is None:
                if path.startswith('/api/'):
                    return self._send(401, {'error': '这台设备还没配对'})
                return self._redirect('/pair')
            return super().do_GET()

        def do_POST(self):
            path = urlparse(self.path).path
            if path == '/pair':
                try:
                    length = int(self.headers.get('Content-Length') or 0)
                    body = json.loads(self.rfile.read(min(length, 4096)) or b'{}')
                    token = remote.pair(api.store, body.get('code'), body.get('name'))
                except (ValueError, TypeError) as error:
                    return self._send(400, {'error': str(error)})
                self.send_response(200)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Set-Cookie', f'{COOKIE}={token}; Max-Age=31536000; Path=/; HttpOnly; SameSite=Strict')
                self.send_header('Content-Length', '11')
                self.end_headers()
                return self.wfile.write(b'{"ok":true}')
            if path in LAN_BLOCKED:
                return self._send(403, {'error': '这个操作只能在电脑上做'})
            return super().do_POST()

        def do_OPTIONS(self):
            return self._send(403, {'error': 'not allowed'})

    return LanHandler


def serve(settings):
    supervisor = Supervisor(settings)
    holder = [None]
    api = Api(settings, supervisor, holder)
    server = None
    for _ in range(30):
        try:
            server = ThreadingHTTPServer(('127.0.0.1', settings.web_port), make_handler(api))
            break
        except OSError:
            time.sleep(2)
    if server is None:
        log.error('service: port %s busy, giving up', settings.web_port)
        return 1
    holder[0] = server
    supervisor.store = api.store
    supervisor.start()
    from .notify import Notifier
    Notifier(api, supervisor.stopping).start()
    from .keeper import Keeper
    Keeper(api, supervisor.stopping).start()
    from .remote import Listener
    Listener(api, supervisor.stopping, make_lan_handler(api)).start()
    log.info('service: UI on http://127.0.0.1:%s/', settings.web_port)
    api.store.event('INFO', '后台服务已启动')
    try:
        server.serve_forever()
    finally:
        supervisor.stopping.set()
        supervisor._kill()
        api.store.event('INFO', '后台服务已停止')
    return 0
