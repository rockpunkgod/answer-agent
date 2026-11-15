"""Park application background work and trim reclaimable memory; no new service."""
from contextlib import closing
import gc
import json
import os
from threading import Lock, Thread
from .storage import Store, encode

KEY='desktop_light_mode'


def trim_memory():
    gc.collect()
    if os.name!='nt':return False
    import ctypes
    from ctypes import wintypes as w
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.GetCurrentProcess.restype=w.HANDLE
    psapi=ctypes.WinDLL('psapi',use_last_error=True)
    psapi.EmptyWorkingSet.argtypes=[w.HANDLE]
    return bool(psapi.EmptyWorkingSet(kernel.GetCurrentProcess()))


class LightMode:
    def __init__(self,server):
        self.server=server
        self.lock=Lock()
        self.mode='RUNNING'
        self.saved=None
        self.trimmed=False
        with closing(Store(server.db_path)) as store:
            row=store.one('SELECT value FROM settings WHERE key=?',(KEY,))
        if row:
            saved=json.loads(row[0])
            if (not isinstance(saved,dict) or set(saved)!={'polling','answer_paused','delivery_paused'}
                    or any(type(value) is not bool for value in saved.values())):
                raise ValueError('轻量模式恢复记录无效，请先核对原配置')
            self.saved=saved;self.mode='LIGHT'
            server.background_paused.set()
            server.automatic_answer.control('pause');server.automatic_delivery.pause_requested.set()
            server.question_bank.pause_requested.set()

    def snapshot(self):
        with self.lock:return {'mode':self.mode,'enabled':self.mode!='RUNNING','memory_released':self.trimmed}

    def control(self,store,enabled):
        with self.lock:
            if enabled and self.mode!='RUNNING':return {'state':self.mode}
            if not enabled and self.mode=='RUNNING':return {'state':self.mode}
            if not enabled and self.mode=='PAUSING':raise ValueError('正在等待本轮操作安全结束，请稍后恢复')
            server=self.server
            if enabled:
                snapshot=server.collector_supervisor.snapshot() if server.collector_supervisor else {}
                self.saved={'polling':bool(snapshot.get('worker_alive') and not snapshot.get('one_shot')),
                            'answer_paused':server.automatic_answer.pause_requested.is_set(),
                            'delivery_paused':server.automatic_delivery.pause_requested.is_set()}
                with store.transaction():
                    store.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(KEY,encode(self.saved)))
                self.mode='PAUSING'
                server.background_paused.set()
                server.automatic_answer.control('pause')
                server.automatic_delivery.pause_requested.set()
                server.question_bank.pause_requested.set()
                server.question_bank.wake.set()
                if server.collector_supervisor:server.collector_supervisor.stop(wait_seconds=0)
                Thread(target=self._settle,name='desktop-enter-light-mode',daemon=True).start()
            else:
                saved=self.saved or {}
                if not saved.get('answer_paused',True):server.automatic_answer.control('resume')
                if not saved.get('delivery_paused',True):server.automatic_delivery.pause_requested.clear()
                server.question_bank.pause_requested.clear();server.question_bank.wake.set()
                with store.transaction():store.execute('DELETE FROM settings WHERE key=?',(KEY,))
                self.mode='RUNNING';self.trimmed=False
                server.background_paused.clear()
                if saved.get('polling') and server.collector_supervisor:server.collector_supervisor.start()
            return {'state':self.mode}

    def _settle(self):
        server=self.server
        while not server.reviewed_queue_stop.wait(.2):
            collector=server.collector_supervisor
            busy=(collector and collector.snapshot()['worker_alive'] or server.automatic_answer.lock.locked()
                  or server.automatic_delivery.lock.locked() or server.question_bank.state=='UPLOADING')
            for runtime in (server.automatic_answer,server.automatic_delivery):
                pending=runtime.pending_process
                if pending and pending._proc and pending._proc.poll() is None:busy=True
            if not busy:
                trimmed=trim_memory()
                with self.lock:
                    self.trimmed=trimmed;self.mode='LIGHT'
                return
