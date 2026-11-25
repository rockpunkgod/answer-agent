"""Settings stored as JSON in the autopilot home; edited from the UI, hot-reloaded."""
from dataclasses import dataclass, field, fields
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys

DEFAULT_SKILL_ROOT = r'E:\作业帮\.tools\ANSWER-acceptance-1c388a0'
HOME_ENV = 'ANSWER_AUTOPILOT_HOME'


def home():
    value = os.environ.get(HOME_ENV)
    if value:
        path = Path(value)
    else:
        base = os.environ.get('LOCALAPPDATA') or str(Path.home() / 'AppData/Local')
        path = Path(base) / 'AnswerAutopilot'
    path.mkdir(parents=True, exist_ok=True)
    return path


def bundle_dir():
    """Read-only resources: the package folder, or PyInstaller's extraction dir."""
    if getattr(sys, 'frozen', False):
        return Path(getattr(sys, '_MEIPASS', Path(sys.executable).parent)) / 'helpdesk' / 'autopilot'
    return Path(__file__).resolve().parent


def _default_cache_root():
    profile = Path(os.environ.get('USERPROFILE', str(Path.home())))
    for base in (profile / 'OneDrive/文档/WXWork', profile / 'Documents/WXWork', profile / 'OneDrive/Documents/WXWork'):
        if base.is_dir():
            return str(base)
    return ''


@dataclass
class Settings:
    data_dir: Path = None
    groups: list = field(default_factory=list)
    initially_enabled: dict = field(default_factory=dict)
    staff_names: list = field(default_factory=lambda: ['老师', '助教'])
    ack_text: str = '收到，老师马上看～'
    # Full-width ＠ addresses the student without opening WeCom's member
    # picker (an ASCII @ pops a list that would swallow the typed text).
    reply_prefix: str = '＠{name} '
    # Fixed script when some blank truly cannot be read; {空号} becomes e.g. 第63、64空. Empty = never ask.
    unclear_text: str = '{空号}看不清，重新拍一下'   # brief, as a teacher would say it (user, 11-19)
    unclear_by_deepseek: bool = False  # on: DeepSeek writes that request (unclear_text as the style); off = the fixed line
    poll_seconds: float = 15.0
    settle_seconds: float = 120.0    # student quiet this long = finished sending; then 收到 + answer
    duty_hours: str = ''              # e.g. "20:00-08:00"; empty = always on
    weekend_duty_start: str = ''      # Saturday/Sunday start; same end as duty_hours
    test_mode: bool = False           # all-day duty, only test_group (other groups keep their switches)
    ack_deadline_minutes: float = 15.0     # 收到 within this long of the student's first message
    ungraded_reply: bool = True            # an unmarked exercise with no answer gets ungraded_text instead of an explanation
    ungraded_text: str = '请批改后再来，本群是答疑群'
    marks_confirm_text: str = '你改好的答案是对的吗？'   # marked, but not with a coloured pen
    answer_deadline_minutes: float = 60.0  # the whole explanation sent within this long
    test_group: str = '测试'
    duty_timezone: str = 'Asia/Tokyo'
    deepseek_base_url: str = 'https://api.deepseek.com'
    model_proxy_port: int = 0
    classify_model: str = 'deepseek-chat'
    answer_model: str = 'deepseek-reasoner'
    # Rules when an objective answer conflicts with the teacher's red corrections
    # or Zuoyebang's key (pipeline._check_key). Empty: the answering model.
    verdict_model: str = 'deepseek-v4-pro'
    writing_vision: bool = True
    writing_vision_model: str = ''
    writing_image_side: int = 2048
    writing_inventory_max_tokens: int = 24000
    local_intent_enabled: bool = True
    semantic_review_enabled: bool = True
    local_model: str = 'qwen3.5:9b'
    local_model_url: str = 'http://127.0.0.1:11434'
    local_model_timeout: float = 90.0
    local_model_fallback: bool = True
    zyb_enabled: bool = False
    zyb_timeout_seconds: float = 60.0
    # keeper.py: start the search service / Ollama when they are not running, restart them when stuck.
    keep_services: bool = True
    zyb_service_command: str = ''        # empty = the Python that has zyb_search_api, windowless, port 8080
    local_model_start_command: str = ''  # empty = the way the running Ollama was started (e.g. its start script)
    youdao_erase_enabled: bool = True
    youdao_timeout_seconds: float = 30.0
    # 'assisted' keeps Youdao as the answer layer and adds local text for matching candidates.
    print_reader: str = 'youdao'
    keyword_search_enabled: bool = False
    searxng_url: str = ''
    # Local paper bank: off, record matches in shadow, or supplement the regular search.
    paper_bank_mode: str = 'shadow'
    # U2-Flash (Unisound) looks at the photos and reads which answers are marked right or wrong.
    u2_enabled: bool = True
    u2_base_url: str = 'https://maas-api.unisound.com/v1'
    u2_model: str = 'u2-flash'
    u2_reasoning_effort: str = 'high'
    u2_timeout_seconds: float = 300.0
    # Off-duty archive (archive.py): answered questions as Markdown in a git repo.
    archive_enabled: bool = False
    archive_repo_dir: str = ''         # local folder of the archive repository
    archive_remote: str = ''           # e.g. https://github.com/<you>/<private-repo>.git; empty = local only
    archive_push: bool = True
    archive_anonymize: bool = True     # student names -> stable alias
    archive_include_images: bool = False
    # Alert mail on 警告 / 报错 (notify.py): level, category, question number and time only.
    mail_notice_enabled: bool = False
    mail_min_level: str = 'WARN'       # WARN = 警告和报错; ERROR = 只发报错
    mail_address: str = ''             # sender; logs in with the authorization code / app password in mail.key
    mail_notice_to: str = ''           # recipients, comma separated; empty = the sender itself
    mail_smtp_host: str = ''           # empty = from the sender's domain (QQ, 163, 126, Gmail ...)
    mail_smtp_port: int = 0            # 0 = the provider's; 465 = SSL, other ports STARTTLS
    skill_root: str = DEFAULT_SKILL_ROOT
    wecom_cache_root: str = ''
    image_lookback_hours: float = 72.0
    history_recovery_pages: int = 120
    # Boundary older than this (off duty, group switched off): resync on screen instead of paging back. 0 = always page back.
    resync_after_hours: float = 3.0
    read_cursor_mode: str = 'shadow'
    max_message_chars: int = 1500     # longest single message; longer paragraphs split at sentence ends
    segment_interval_seconds: float = 2.0
    answer_delay_seconds: float = 300.0  # wait after “收到” before the answer goes out
    max_attempts: int = 6
    web_port: int = 8770
    # remote.py: the workbench and the WeCom window on a paired phone over the LAN.
    remote_enabled: bool = False
    remote_port: int = 8771
    answer_spec: str = ''   # DeepSeek answer-spec pack; empty = the bundled answer_spec.md
    self_display_name: str = '龙坚英语答疑助教晨晨老师'   # Full WeCom name shown on this account's quoted messages.

    @property
    def archive_directory(self):
        directory = (self.archive_repo_dir or '').strip()
        return Path(directory) if directory else None

    @property
    def db_path(self):
        return self.data_dir / 'autopilot.db'

    @property
    def log_path(self):
        return self.data_dir / 'autopilot.log'

    @property
    def heartbeat_path(self):
        return self.data_dir / 'heartbeat'

    @property
    def key_path(self):
        return self.data_dir / 'deepseek.key'

    @property
    def thumbs_dir(self):
        path = self.data_dir / 'thumbs'
        path.mkdir(exist_ok=True)
        return path

    def deepseek_key(self):
        try:
            text = self.key_path.read_text(encoding='utf-8').strip()
        except OSError:
            text = ''
        return text or os.environ.get('DEEPSEEK_API_KEY', '').strip()

    def public(self):
        value = {f.name: getattr(self, f.name) for f in fields(self) if f.name != 'data_dir'}
        value['data_dir'] = str(self.data_dir)
        return value


EDITABLE = {f.name: f.type for f in fields(Settings) if f.name not in ('data_dir', 'initially_enabled')}


def config_path(directory=None):
    return Path(directory or home()) / 'config.json'


def load(directory=None):
    directory = Path(directory or home())
    settings = Settings(data_dir=directory)
    path = config_path(directory)
    if path.is_file():
        try:
            values = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            values = {}
        for key, value in values.items():
            if key in EDITABLE or key == 'initially_enabled':
                if key == 'self_display_name':
                    value = coerce(key, value)
                if key in ('resync_after_hours', 'max_message_chars', 'paper_bank_mode', 'print_reader'):
                    # Older settings pages saved the recovery interval as text
                    # and accepted a message limit that could never be sent.
                    try:
                        value = coerce(key, value)
                    except (TypeError, ValueError):
                        continue
                setattr(settings, key, value)
    if not settings.wecom_cache_root:
        settings.wecom_cache_root = _default_cache_root()
    return settings


def searxng_endpoint(value):
    from urllib.parse import urlsplit
    url = str(value or '').strip().rstrip('/')
    if not url:
        return ''
    p = urlsplit(url)
    if (p.scheme not in ('http', 'https') or p.hostname not in ('127.0.0.1', 'localhost', '::1')
            or p.port == 0 or p.username or p.password or p.query or p.fragment or p.path not in ('', '/search')):
        raise ValueError('请填写本机 SearXNG 地址，例如 http://127.0.0.1:8888，或留空')
    return f'{p.scheme}://{p.netloc}/search'


def coerce(name, value):
    if name == 'searxng_url':
        return searxng_endpoint(value)
    kind = EDITABLE[name]
    if name == 'self_display_name':
        return value.strip() if isinstance(value, str) else ''
    if name == 'model_proxy_port':
        port = int(value or 0)
        if not 0 <= port <= 65535:
            raise ValueError('模型代理端口应在 0 到 65535 之间')
        return port
    if name == 'weekend_duty_start':
        value = str(value or '').strip()
        if not value:
            return ''
        try:
            return datetime.strptime(value, '%H:%M').strftime('%H:%M')
        except ValueError:
            raise ValueError('周末开始时间请填 00:00 至 23:59 之间的时刻') from None
    if name == 'writing_image_side':
        return max(512, min(2048, int(value)))
    if name == 'writing_inventory_max_tokens':
        return max(24000, min(32000, int(value)))
    if name in ('writing_vision', 'zyb_enabled', 'local_intent_enabled', 'semantic_review_enabled', 'local_model_fallback',
                'youdao_erase_enabled', 'keyword_search_enabled', 'u2_enabled',
                'archive_enabled', 'archive_push', 'archive_anonymize', 'archive_include_images', 'unclear_by_deepseek',
                'test_mode', 'ungraded_reply', 'mail_notice_enabled', 'keep_services', 'remote_enabled'):
        if not isinstance(value, bool):
            raise ValueError('开关必须为开启或关闭')
        return value
    if name in ('zyb_timeout_seconds', 'youdao_timeout_seconds'):
        return max(1.0, min(120.0, float(value)))
    if name == 'u2_timeout_seconds':
        return max(10.0, min(600.0, float(value)))
    if name == 'history_recovery_pages':
        return max(30, int(value))
    if name == 'print_reader':
        if value not in ('youdao', 'local', 'assisted', 'joint'):
            raise ValueError('印刷文字来源无效')
        return value
    if name == 'paper_bank_mode':
        if value == 'on':
            return 'supplement'
        if value not in ('off', 'shadow', 'supplement'):
            raise ValueError('原卷库模式无效')
        return value
    if name == 'read_cursor_mode':
        if value not in ('legacy', 'shadow', 'active'):
            raise ValueError('已读位置模式无效')
        return value
    if name == 'u2_reasoning_effort':
        from .grading import EFFORTS
        value = str(value).strip().lower()
        if value not in EFFORTS:
            raise ValueError('思考强度只能是 ' + ' / '.join(EFFORTS))
        return value
    if name == 'u2_base_url':
        value = str(value).strip().rstrip('/')
        if not value.startswith('https://'):
            raise ValueError('U2 API 地址必须以 https:// 开头')
        return value
    if name == 'remote_port':
        port = int(value)
        if not 1024 <= port <= 65535:
            raise ValueError('手机访问端口应在 1024 到 65535 之间')
        return port
    if name == 'mail_min_level':
        if value not in ('WARN', 'ERROR'):
            raise ValueError('提醒级别只能是“警告和报错”或“只发报错”')
        return value
    if name == 'mail_smtp_host':
        value = re.sub(r'^\w+://', '', str(value or '').strip()).strip('/')
        if value and not re.fullmatch(r'[A-Za-z0-9.-]+', value):
            raise ValueError('SMTP 服务器只填主机名，例如 smtp.qq.com')
        return value
    if name == 'mail_smtp_port':
        port = int(value or 0)
        if not 0 <= port <= 65535:
            raise ValueError('SMTP 端口应在 0 到 65535 之间（0 为自动）')
        return port
    if name in ('mail_address', 'mail_notice_to'):
        from .notify import ADDRESS
        listed = [a for a in re.split(r'[,，;；\s]+', str(value or '')) if a]
        if name == 'mail_address' and len(listed) > 1:
            raise ValueError('发信邮箱只填一个地址')
        bad = [a for a in listed if not ADDRESS.match(a)]
        if bad:
            raise ValueError('邮箱地址格式不对：' + '、'.join(bad))
        return ', '.join(listed)
    if name == 'local_model_timeout':
        return max(5.0, min(180.0, float(value)))
    if name == 'local_model_url':
        from .local_intent import validate_endpoint
        return validate_endpoint(str(value))
    if kind in ('list', list) or name in ('groups', 'staff_names'):
        if isinstance(value, str):
            value = [v.strip() for v in value.replace('，', ',').replace('\n', ',').split(',')]
        return [str(v).strip() for v in value if str(v).strip()]
    if name in ('poll_seconds', 'settle_seconds', 'image_lookback_hours', 'segment_interval_seconds',
                'answer_delay_seconds', 'resync_after_hours'):
        return max(0.0, float(value))
    if name in ('ack_deadline_minutes', 'answer_deadline_minutes'):
        return max(5.0, min(240.0, float(value)))
    if name == 'max_message_chars':
        limit = int(value)
        if limit < 1:
            raise ValueError('单条消息字数上限必须大于零')
        return limit
    if name in ('max_attempts', 'web_port'):
        return int(value)
    return str(value)


def save(settings, changes):
    """Apply UI changes and persist atomically."""
    updates = {name: coerce(name, value) for name, value in changes.items() if name in EDITABLE}
    values = {name: getattr(settings, name) for name in EDITABLE}
    values.update(updates)
    values['initially_enabled'] = settings.initially_enabled
    path = config_path(settings.data_dir)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(values, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)
    vars(settings).update(updates)
    return settings
