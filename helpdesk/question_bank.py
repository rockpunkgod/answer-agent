"""Direct GitHub commits of question material; no checkout or local bank export."""
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler
from .workbench_client import NoRedirect

REPOSITORY = 'rockpunkgod/gaokao-english-question-repo'
FIELDS = ('question_type', 'passage', 'stem', 'number', 'options')


class BankError(RuntimeError):
    def __init__(self, status):
        self.status = status
        super().__init__(f'题库上传未确认（{status}）；原始记录保留')


def credential():
    token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
    if not token:
        env = dict(os.environ, GIT_TERMINAL_PROMPT='0', GCM_INTERACTIVE='never', GCM_GUI_PROMPT='false')
        try:
            result = subprocess.run(['git', '-c', 'credential.interactive=never', 'credential', 'fill'],
                input='protocol=https\nhost=github.com\n\n', text=True, capture_output=True,
                timeout=10, env=env, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if result.returncode == 0:
                token = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line).get('password')
        except (OSError, subprocess.TimeoutExpired):
            pass
    if not token or any(c in token for c in '\r\n\x00'):
        raise BankError('CREDENTIAL_UNAVAILABLE')
    return token


class GitHub:
    def __init__(self, token=None):
        self.token = token or credential()
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def __call__(self, method, path, payload=None):
        request = Request('https://api.github.com/repos/' + REPOSITORY + path,
            data=None if payload is None else json.dumps(payload).encode(), method=method,
            headers={'Authorization': 'Bearer ' + self.token, 'Accept': 'application/vnd.github+json',
                     'User-Agent': 'answer-agent-question-bank', 'Content-Type': 'application/json',
                     'X-GitHub-Api-Version': '2022-11-28'})
        try:
            with self.opener.open(request, timeout=30) as response:
                return json.loads(response.read(20_000_000))
        except HTTPError as error:
            raise BankError(error.code) from None
        except (OSError, ValueError):
            # A lost response may have committed: reconcile by hash on the next attempt.
            raise BankError('RESULT_UNKNOWN') from None


def pack_question(payload, approved_roots):
    try:
        roots = [Path(root).resolve(strict=True) for root in approved_roots]
    except OSError:
        raise ValueError('题图批准目录不可用') from None
    if not roots or any(not root.is_dir() for root in roots):
        raise ValueError('题图必须来自已批准目录')
    clean = {key: payload[key] for key in FIELDS if key in payload}
    if (any(not isinstance(value, str) or len(value) > 100000
            for key, value in clean.items() if key != 'options')
            or ('options' in clean and (not isinstance(clean['options'], dict)
                or any(key not in tuple('ABCDEFG') or not isinstance(value, str) or len(value) > 10000
                       for key, value in clean['options'].items())))):
        raise ValueError('只接受已核验题面和选项')
    files = {}
    images = []
    attachments = payload.get('attachments', [])
    if not isinstance(attachments, list) or len(attachments) > 20:
        raise ValueError('题图数量无效')
    for image in attachments:
        path = Path(image['path']).resolve(strict=True)
        if not path.is_file() or not any(path.is_relative_to(root) for root in roots):
            raise ValueError('题图超出已批准目录')
        if path.stat().st_size > 10_000_000:
            raise ValueError('单张题图超过10MB')
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest != image.get('sha256'):
            raise ValueError('题图内容已变化')
        extension = ('.jpg' if data.startswith(b'\xff\xd8\xff') else '.png'
                     if data.startswith(b'\x89PNG\r\n\x1a\n') else '.webp'
                     if data.startswith(b'RIFF') and data[8:12] == b'WEBP' else None)
        if not extension:
            raise ValueError('仅上传原题图片，不接受其他附件')
        name = digest + extension
        if name not in files:
            files[name] = data
            images.append({'file': name, 'sha256': digest})
    if not files and not (clean.get('passage') or clean.get('stem')):
        raise ValueError('尚无可上传题面')
    clean.update(schema_version=1, images=images, answer_status='NOT_INCLUDED')
    data = (json.dumps(clean, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode()
    digest = hashlib.sha256(data).hexdigest()
    return digest, {**files, 'question.json': data}


def git_blob(data):
    return hashlib.sha1(f'blob {len(data)}\0'.encode() + data).hexdigest()


class QuestionBank:
    def __init__(self, approved_roots, *, api=None):
        self.roots = approved_roots
        self.api = api  # Authentication is lazy: idle processing does no network work.

    def upload(self, payload):
        digest, files = pack_question(payload, self.roots)
        api = self.api or GitHub()
        folder = 'questions/' + digest
        branch = '/git/ref/heads/main'
        try:
            head = api('GET', branch)['object']['sha']
        except BankError as error:
            if error.status not in (404, 409):
                raise
            # Only initialize an actually empty repository; never replace a missing branch.
            try:
                refs = api('GET', '/git/matching-refs/heads/')
            except BankError as refs_error:
                if refs_error.status != 409:
                    raise
                refs = []  # GitHub reports 409 for a repository with no commits.
            if refs:
                raise BankError('MAIN_BRANCH_MISSING')
            readme = ('# 高考英语题库\n\n仅保存已确认的题面及题图，不包含学生身份、聊天记录和答疑草稿。\n'
                      'questions/ 按内容哈希去重；来源业务台账仍由 Answer Agent 管理。\n').encode()
            try:
                head = api('PUT', '/contents/README.md', {'message': 'Initialize question material repository',
                    'branch': 'main', 'content': base64.b64encode(readme).decode()})['commit']['sha']
            except BankError as init_error:
                if init_error.status not in (409, 422, 'RESULT_UNKNOWN'):
                    raise
                head = api('GET', branch)['object']['sha']
        # At most one retry for a concurrent fast-forward. Lost write responses are
        # reconciled with the remote tree before another commit is attempted.
        for attempt in range(2):
            tree_sha = api('GET', '/git/commits/' + head)['tree']['sha']
            try:
                entry = api('GET', '/contents/' + folder + '?ref=' + head)
            except BankError as error:
                if error.status != 404:
                    raise
                entry = []
            if entry:
                remote = {item['name']: item['sha'] for item in entry}
                if any(remote.get(name) != git_blob(data) for name, data in files.items()):
                    raise BankError('REMOTE_CONTENT_CONFLICT')
                return {'state': 'ALREADY_PRESENT', 'content_sha256': digest,
                        'commit': head, 'url': f'https://github.com/{REPOSITORY}/tree/{head}/{folder}'}
            entries = []
            for name, data in files.items():
                blob = api('POST', '/git/blobs', {'encoding': 'base64', 'content': base64.b64encode(data).decode()})
                if blob['sha'] != git_blob(data):
                    raise BankError('BLOB_HASH_MISMATCH')
                entries.append({'path': folder + '/' + name, 'mode': '100644', 'type': 'blob', 'sha': blob['sha']})
            tree = api('POST', '/git/trees', {'base_tree': tree_sha, 'tree': entries})
            commit = api('POST', '/git/commits', {'message': 'Add question material ' + digest[:12],
                          'tree': tree['sha'], 'parents': [head]})['sha']
            try:
                api('PATCH', '/git/refs/heads/main', {'sha': commit, 'force': False})
            except BankError as error:
                if error.status not in (409, 422, 'RESULT_UNKNOWN'):
                    raise
                head = api('GET', branch)['object']['sha']
                if attempt == 0:
                    continue
                raise
            # Independent readback of the committed directory, including every image hash.
            verified = api('GET', '/contents/' + folder + '?ref=' + commit)
            hashes = {item['name']: item['sha'] for item in verified}
            if any(hashes.get(name) != git_blob(data) for name, data in files.items()):
                raise BankError('READBACK_MISMATCH')
            return {'state': 'COMMITTED', 'content_sha256': digest, 'commit': commit,
                    'url': f'https://github.com/{REPOSITORY}/commit/{commit}'}
        raise BankError('RESULT_UNKNOWN')
