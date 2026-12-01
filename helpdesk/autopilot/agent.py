"""Composition root: wires the store, the WeCom window and the models together.

The work itself lives in four parts, combined into one Agent:

  scheduler.py  the window loop: one short window task per turn, most urgent first
  reader.py     reading groups, finding where we left off, gathering questions
  pipeline.py   model work in a thread pool: intent, type and plan, search, answer
  delivery.py   sending 收到 and answer paragraphs, read-back and recovery
"""
from concurrent.futures import ThreadPoolExecutor
import logging
import threading
import time

from .brain import DeepSeek
from .common import OPEN, NavigationError, _plain, _row, group_on, in_duty  # noqa: F401  (re-exported)
from .delivery import DeliveryMixin
from .pipeline import PipelineMixin
from .reader import ReaderMixin
from .records import RecordMixin
from .scheduler import SchedulerMixin
from .store import Store, now_iso
from .wecom import WeComWindow

log = logging.getLogger('autopilot')

# A passed essay-image probe is trusted this long across restarts. 11-23 to 11-26 every
# one of 36 worker starts asked DeepSeek again for the same model and endpoint.
VISION_PROBE_REUSE_SECONDS = 24 * 3600


class Agent(SchedulerMixin, ReaderMixin, RecordMixin, PipelineMixin, DeliveryMixin):
    def __init__(self, settings, *, window=None, brain=None, store=None):
        self.settings = settings
        self.store = store or Store(settings.db_path)
        self.window = window or WeComWindow()
        self.brain = brain or DeepSeek(settings)
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix='model')
        self.inflight = set()
        self.inflight_lock = threading.Lock()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.current_group = None
        self._last_view = {}
        self._writing_probe_lock = threading.Lock()
        self._writing_probe_key = None
        self._tasks = {}          # scheduler task table (see scheduler.py)
        self._last_scan = 0.0
        self.store.ensure_groups(settings.groups, settings.initially_enabled)
        self._config_stamp = self._stamp()
        # A crash mid-model-call leaves stale in-progress states; reset them.
        self.store.run("UPDATE questions SET status='READY' WHERE status IN ('CLASSIFYING')")
        self.store.run("UPDATE questions SET status='CLASSIFIED' WHERE status IN ('ANSWERING')")
        # Activities from a previous process are stale.
        self.store.run("DELETE FROM kv WHERE key LIKE 'activity:%'")

    def writing_capable(self):
        from .writing_units import model, probe_vision
        settings = self.settings
        identity = (model(settings), settings.deepseek_base_url, bool(settings.deepseek_key()))
        if not settings.writing_vision:
            return False
        with self._writing_probe_lock:
            if self._writing_probe_key != identity:
                saved = self.store.get('writing_vision_status') or {}
                # Only a pass is reused: a failed probe (often a network hiccup) is asked again.
                reuse = (identity[2] and saved.get('available') is True and saved.get('model') == identity[0]
                         and saved.get('base_url') == identity[1]
                         and 0 <= time.time() - (saved.get('checked_at') or 0) < VISION_PROBE_REUSE_SECONDS)
                if not reuse:
                    try:
                        ok = bool(identity[2] and probe_vision(DeepSeek(settings)))
                    except (OSError, RuntimeError, ValueError, IndexError, KeyError):
                        ok = False
                    self.store.put('writing_vision_status', dict(model=identity[0], base_url=identity[1],
                                                                 available=ok, checked_at=time.time()))
                    if not ok:
                        self.store.event('WARN', '作文模型未能读取合成图，作文暂用文字识别')
                self._writing_probe_key = identity
            return bool((self.store.get('writing_vision_status') or {}).get('available'))

    def paused(self):
        """Why the window work waits ('' = it does not): paused by hand, or a phone drives WeCom."""
        if self.store.get('paused', False):
            return '已暂停'
        from . import remote
        if remote.holding(self.store):
            return '手机正在操作企业微信窗口，程序暂停读取和发送'
        remote.lapse(self.store)
        return ''

    def enabled_groups(self):
        """Enabled groups that may be read now (not backing off after a read failure)."""
        import time
        moment = time.time()
        names = set(self.settings.groups)
        return [g for g in self.store.groups() if group_on(self.settings, g) and g['retry_at'] <= moment and g['name'] in names]

    def heartbeat(self):
        try:
            self.settings.heartbeat_path.write_text(now_iso(), encoding='utf-8')
        except OSError:
            pass

    def _stamp(self):
        from .config import config_path
        try:
            return config_path(self.settings.data_dir).stat().st_mtime
        except OSError:
            return None

    def reload_settings(self):
        stamp = self._stamp()
        if stamp == self._config_stamp:
            return
        from .config import load
        self._config_stamp = stamp
        settings = load(self.settings.data_dir)
        self.settings = settings
        self.brain.settings = settings
        if settings.writing_vision:
            self.pool.submit(self.writing_capable)
        if hasattr(self.brain, '_skill_cache'):
            self.brain._skill_cache.clear()
        self.store.ensure_groups(settings.groups, settings.initially_enabled)
        log.info('settings reloaded')
