"""Opt-in image-first original-question hints from a local zyb-search-api process.

The provider wraps an unofficial Zuoyebang mobile protocol. This adapter speaks
ONLY to a loopback service. Its candidate snippets are unverified search hints:
they are never promoted into student facts, answer keys or delivery authority.
No upstream protocol/signing code is copied into Answer Agent.
"""
from dataclasses import dataclass
from hashlib import sha256
from html import unescape
from pathlib import Path
import http.client
import json
import os
import re
import threading
import time
import tomllib
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = ROOT / "data/private/zyb-search.local.toml"
MAX_IMAGE_BYTES = 12 * 1024 * 1024
MAX_RESPONSE_BYTES = 6 * 1024 * 1024
MAX_HINTS_PER_IMAGE = 6
MAX_HINT_LENGTH = 1600
MAX_ERROR_BYTES = 4096
RATE_LIMIT_COOLDOWN = 600  # local fallback policy, not an inferred Retry-After
_rate_lock = threading.Lock()
_rate_until = 0.0

# Extract likely QUESTION text, not the reference answers. Actual upstream
# mainPageInfo layouts are not a stable documented question-text schema.
_QUESTION_KEYS = {
    "question", "questiontext", "questioncontent", "questioninfo",
    "questionhtml", "questiondesc", "problem", "stem", "title",
    "titlecontent", "passage", "material", "article", "options",
    "optionlist", "choices", "option", "choice", "questionlist",
}
_LEAF_KEYS = _QUESTION_KEYS | {
    "text", "html", "value", "content", "body", "label", "description",
}
_SKIP_PARTS = (
    "answer", "analysis", "solution", "explain", "explanation",
    "correct", "knowledge", "solve", "reason", "hint", "score",
)
# Structural exclusions only: a real question may itself discuss adverts or
# VIP membership. Do not erase text by keyword or alter the upstream response.
_NON_QUESTION_BRANCHES = {
    'queryinfo', 'vipinfo', 'vipvideo', 'svipvideo', 'aiinfo', 'aiwriting',
    'autoinfo', 'adinfo', 'ads', 'advertisement', 'advertisements',
    'banner', 'banners', 'promotion', 'promotions', 'videoinfo',
    'videowindow', 'explainlabel', 'updateinfo', 'upgradeinfo',
}


class ZybUnavailable(RuntimeError):
    """A network/upstream response is unavailable, not a confirmed no-match."""


def _http_error(status, body):
    """Interpret only the local service's documented error envelope and fixed prefixes.

    The tail of its upstream message may contain response bodies or addresses;
    do not return, log, or incorporate it into an exception.
    """
    if status == 502 and len(body) <= MAX_ERROR_BYTES:
        try:
            detail = json.loads(body.decode('utf8'))
        except (ValueError, UnicodeError):
            detail = None
        if isinstance(detail, dict) and detail.get('error') == 'upstream_error':
            message = detail.get('message')
            if isinstance(message, str):
                code = re.match(r'^HTTP ([1-5][0-9]{2}): ', message)
                if code:
                    return f'ZYB_UPSTREAM_HTTP_{code[1]}'
                if message.startswith('网络请求失败：'):
                    return 'ZYB_UPSTREAM_NETWORK_FAILURE'
    return f'ZYB_HTTP_{status}'


def _retry_seconds(header):
    """A Retry-After value actually received from the local HTTP responder."""
    if header is None:
        return None
    from email.utils import parsedate_to_datetime
    try:
        if re.fullmatch(r'[0-9]+', header.strip()):
            from math import isfinite
            seconds = float(header.strip())
            return seconds if isfinite(seconds) else None
        return max(0, parsedate_to_datetime(header).timestamp()-time.time())
    except (ValueError, TypeError, OverflowError, AttributeError, OSError):
        return None


def _rate_limit(status, error, retry_header):
    global _rate_until
    if status != 429 and error != 'ZYB_UPSTREAM_HTTP_429':
        return
    # The current local service does not forward upstream Retry-After for 502.
    # Honor an actual directly visible 429 header; otherwise use local cooldown.
    seconds = _retry_seconds(retry_header) if status == 429 else None
    with _rate_lock:
        _rate_until = max(_rate_until, time.monotonic() + (RATE_LIMIT_COOLDOWN if seconds is None else seconds))


def _rate_waiting():
    with _rate_lock:
        return time.monotonic() < _rate_until


@dataclass(frozen=True)
class ZybConfig:
    enabled: bool = False
    allow_image_upload: bool = False
    endpoint: str = "http://127.0.0.1:8080/v1/search"
    timeout_seconds: float = 30
    max_images: int = 3
    authorized_image_sha256: tuple[str, ...] | None = None

    def __post_init__(self):
        if type(self.enabled) is not bool or type(self.allow_image_upload) is not bool:
            raise ValueError("ZYB_BOOLEAN_CONFIGURATION_REQUIRED")
        if self.enabled and not self.allow_image_upload:
            raise ValueError("ZYB_IMAGE_UPLOAD_NOT_AUTHORIZED")
        p = urlsplit(self.endpoint)
        if (p.scheme != "http" or p.hostname != "127.0.0.1"
                or p.username or p.password or p.query or p.fragment
                or p.path != "/v1/search" or not p.port or not (1 <= p.port <= 65535)):
            raise ValueError("ZYB_LOOPBACK_ENDPOINT_REQUIRED")
        if (type(self.timeout_seconds) not in (int, float)
                or not 1 <= self.timeout_seconds <= 120):
            raise ValueError("ZYB_TIMEOUT_OUT_OF_BOUNDS")
        if type(self.max_images) is not int or not 1 <= self.max_images <= 6:
            raise ValueError("ZYB_IMAGE_LIMIT_OUT_OF_BOUNDS")
        if self.authorized_image_sha256 is not None:
            values = self.authorized_image_sha256
            if (not isinstance(values, (list, tuple)) or not 1 <= len(values) <= 100
                    or any(not isinstance(v, str) or not re.fullmatch('[0-9a-f]{64}', v) for v in values)
                    or len(set(values)) != len(values)):
                raise ValueError('ZYB_IMAGE_AUTHORIZATION_SCOPE_INVALID')
            object.__setattr__(self, 'authorized_image_sha256', tuple(values))

    @classmethod
    def load(cls, path=None):
        chosen = path if path is not None else os.environ.get("ANSWER_AGENT_ZYB_CONFIG")
        source = Path(chosen) if chosen else DEFAULT_CONFIG
        if not source.exists():
            if chosen:
                raise ValueError("ZYB_CONFIG_NOT_FOUND")
            return cls()
        with source.open("rb") as stream:
            data = tomllib.load(stream)
        if not isinstance(data, dict) or set(data) != {"zyb"} or not isinstance(data["zyb"], dict):
            raise ValueError("ZYB_CONFIG_SCHEMA_INVALID")
        if set(data["zyb"]) - set(cls.__dataclass_fields__):
            raise ValueError("ZYB_UNKNOWN_CONFIG_FIELD")
        return cls(**data["zyb"])


def _key(value):
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def _question_texts(decoded):
    """Only inspect decoded mainPageInfo; never inspect rawResponse/answerTexts."""
    from .zyb_question_parser import question_candidates
    candidates = question_candidates(decoded)
    if candidates:
        # Compatibility previews only. Complete material/questions are retained
        # separately, without the old 1600-character rejection of real pages.
        return [item['text'][:MAX_HINT_LENGTH] for item in candidates]
    pages = decoded.get("mainPageInfo", []) if isinstance(decoded, dict) else []
    texts, seen = [], set()

    def put(value):
        if not isinstance(value, str):
            return
        clean = unescape(re.sub(r"<[^>]*>", " ", value))
        clean = re.sub(r"[\x00-\x1f]+", " ", clean)
        clean = " ".join(clean.split())
        if len(clean) < 8 or len(clean) > MAX_HINT_LENGTH:
            return
        if clean.casefold() not in seen and len(texts) < MAX_HINTS_PER_IMAGE:
            seen.add(clean.casefold())
            texts.append(clean)

    def walk(node, inside=False, depth=0):
        if depth > 12 or len(texts) >= MAX_HINTS_PER_IMAGE:
            return
        if isinstance(node, list):
            for element in node[:30]:
                walk(element, inside, depth + 1)
        elif isinstance(node, dict):
            for key, value in list(node.items())[:80]:
                name = _key(key)
                if name in _NON_QUESTION_BRANCHES:
                    continue
                if any(part in name for part in _SKIP_PARTS):
                    continue
                question_field = name in _QUESTION_KEYS and (inside or name not in {'title', 'titlecontent'})
                if isinstance(value, str) and (question_field or (inside and name in _LEAF_KEYS)):
                    put(value)
                elif isinstance(value, (dict, list)):
                    walk(value, inside or question_field, depth + 1)

    walk(pages)
    return texts


def _post_search(config, image):
    """No redirects/DNS/remote endpoints; bound both request and response."""
    if _rate_waiting():
        raise ZybUnavailable('ZYB_RATE_LIMIT_WAIT')
    port = urlsplit(config.endpoint).port
    boundary = "----answer-agent-zyb"
    payload = (
        ("--" + boundary + "\r\n"
         'Content-Disposition: form-data; name="image"; filename="question.jpg"\r\n'
         "Content-Type: application/octet-stream\r\n\r\n").encode("ascii")
        + image + ("\r\n--" + boundary + "--\r\n").encode("ascii")
    )
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=config.timeout_seconds)
    try:
        connection.request("POST", "/v1/search", body=payload, headers={
            "Content-Type": "multipart/form-data; boundary=" + boundary,
            "Content-Length": str(len(payload)),
        })
        response = connection.getresponse()
        if response.status != 200:
            body = response.read(MAX_ERROR_BYTES + 1)
            error = _http_error(response.status, body)
            _rate_limit(response.status, error, response.getheader('Retry-After') if response.status == 429 else None)
            raise ZybUnavailable(error)
        body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise ZybUnavailable("ZYB_RESPONSE_TOO_LARGE")
        result = json.loads(body.decode("utf-8"))
        if not isinstance(result, dict):
            raise ValueError()
        return result
    except (OSError, TimeoutError, UnicodeError, ValueError) as exc:
        raise ZybUnavailable("ZYB_RESPONSE_UNAVAILABLE") from exc
    finally:
        connection.close()


def fit_for_upload(image, long_edge=1600, limit=1_000_000):
    """Zuoyebang rejects big phone photos ("param invalid image oversize").

    Send a shrunk JPEG copy when needed; the original file is never changed.
    """
    if len(image) <= limit:
        return image
    from io import BytesIO
    from PIL import Image, ImageOps
    with Image.open(BytesIO(image)) as picture:
        picture = ImageOps.exif_transpose(picture).convert('RGB')
        picture.thumbnail((long_edge, long_edge))
        for quality in (85, 75, 65, 55):
            output = BytesIO()
            picture.save(output, 'JPEG', quality=quality, optimize=True)
            if output.tell() <= limit:
                break
        return output.getvalue()


def search_originals(snapshot, *, config=None, sender=None, skip_unauthorized=False, cache_directory=None,
                     cached_only=False):
    """Search each unchanged original photo once before the first DeepSeek MATCH.

    The caller freezes this bounded result into its original run. A failed
    provider is visibly unavailable; it never becomes a false "no results".
    """
    config = config or ZybConfig.load()
    base = {"provider": "zyb-search-api", "protocol": "14.53.0",
            "status": "DISABLED", "attempted": False, "images": [],
            "unverified_hints_only": True}
    if not config.enabled or (snapshot.get("simulated") is True and sender is None):
        return base
    attachments = snapshot.get("attachments", [])
    if not isinstance(attachments, list):
        raise ValueError("ZYB_ATTACHMENT_SCHEMA_INVALID")
    eligible = []
    for item in attachments:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            raise ValueError("ZYB_ATTACHMENT_SCHEMA_INVALID")
        path = Path(item["path"]).resolve(strict=True)
        if not path.is_file() or path.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
            continue
        size = path.stat().st_size
        if not 0 < size <= MAX_IMAGE_BYTES:
            continue
        original = path.read_bytes()
        if sha256(original).hexdigest() != item.get("sha256"):
            raise ValueError("ZYB_ORIGINAL_IMAGE_CHANGED")
        eligible.append((path, original, item["sha256"]))
        if len(eligible) >= config.max_images:
            break
    if not eligible:
        return {**base, "status": "NO_SUPPORTED_IMAGE"}
    if config.authorized_image_sha256 is not None and any(digest not in config.authorized_image_sha256 for _, _, digest in eligible):
        if skip_unauthorized:
            return {**base,'status':'UPLOAD_NOT_AUTHORIZED','attempted':False,'reason':'Reviewed test-image grant does not cover these images'}
        raise ValueError('ZYB_IMAGE_OUTSIDE_AUTHORIZED_SCOPE')
    result = {**base, "status": "NO_MATCH", "attempted": True}
    for path, image, digest in eligible:
        record = {"image_sha256": digest, "status": "UNAVAILABLE", "question_hints": []}
        try:
            upload = fit_for_upload(image)
            upload_digest = sha256(upload).hexdigest()
            if upload is not image:
                record['uploaded_copy'] = dict(sha256=upload_digest, bytes=len(upload))
            if sender is None or cached_only:
                from .zyb_search_journal import call_once
                cooling_down = not cached_only and _rate_waiting()
                try:
                    data, proof = call_once(cache_directory or ROOT/'data/private/zyb-search', upload,
                                            lambda content: _post_search(config, content), cached_only=cached_only or cooling_down)
                except ValueError as error:
                    if cooling_down and str(error) == 'ZYB_RESULT_NOT_CACHED':
                        raise ZybUnavailable('ZYB_RATE_LIMIT_WAIT') from None
                    raise
                record['persistent_search'] = proof
            else:
                data = sender(config, upload)
            metadata, summary = data["metadata"], data["summary"]
            if (metadata["imageSha256"] != upload_digest
                    or metadata["protocolVersion"] != "14.53.0"
                    or not isinstance(summary, dict)
                    or not isinstance(data.get("decoded"), dict)):
                raise ValueError("ZYB_RESPONSE_IMAGE_OR_PROTOCOL_MISMATCH")
            count = summary.get("matchCount")
            if type(count) is not int or count < 0:
                raise ValueError("ZYB_MATCH_COUNT_INVALID")
            snippets = _question_texts(data["decoded"]) if count else []
            from .zyb_question_parser import answer_analyses, answer_keys, question_candidates, validate_candidates
            full_questions = question_candidates(data['decoded']) if count else []
            validate_candidates(full_questions)
            record['answer_keys'] = answer_keys(data['decoded'], full_questions)
            record['answer_analyses'] = answer_analyses(data['decoded'], full_questions)
            record.update(
                status="QUESTION_HINTS" if snippets else ("MATCH_NO_TEXT" if count else "NO_MATCH"),
                match_count=count,
                subject=str(summary.get("subject") or "")[:40],
                question_hints=snippets,
                question_candidates=full_questions,
                response_sha256=sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest(),
            )
        except (ZybUnavailable, OSError, KeyError, TypeError, ValueError) as error:
            record["status"] = "UNAVAILABLE"
            record['error'] = str(error) or type(error).__name__
        result["images"].append(record)
    states = {r["status"] for r in result["images"]}
    result["status"] = ("QUESTION_HINTS" if "QUESTION_HINTS" in states
                        else "UNAVAILABLE" if "UNAVAILABLE" in states
                        else "MATCH_NO_TEXT" if "MATCH_NO_TEXT" in states else "NO_MATCH")
    return result
