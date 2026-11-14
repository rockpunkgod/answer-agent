"""Use verified renderer source for JSON; keep rendered teaching text intact."""
from hashlib import sha256
import json
from pathlib import Path


def structured_text(browser,request_id,capture):
    if isinstance(capture.get('raw_markdown'),str):return capture['raw_markdown']
    from .ego_browser import EgoDeepSeek
    if isinstance(browser,EgoDeepSeek):return browser.structured_text(request_id)
    return capture['text']


def capture_proof(path):
    path=Path(path);proof=dict(path=str(path.resolve()),sha256=sha256(path.read_bytes()).hexdigest())
    supplement=path.with_name(path.name.removesuffix('.answer.json')+'.markdown-source.json')
    if supplement.is_file():proof.update(markdown_path=str(supplement.resolve()),markdown_sha256=sha256(supplement.read_bytes()).hexdigest())
    return proof


def read_proof(proof):
    path=Path(proof['path']);raw=path.read_bytes()
    if sha256(raw).hexdigest()!=proof['sha256']:raise ValueError('MODEL_CAPTURE_CHANGED')
    captured=json.loads(raw)
    if 'markdown_path' in proof:
        data=Path(proof['markdown_path']).read_bytes();supplement=json.loads(data)
        if (sha256(data).hexdigest()!=proof['markdown_sha256'] or supplement['original_capture_sha256']!=proof['sha256']
                or sha256(supplement['text'].encode()).hexdigest()!=supplement['text_sha256']):
            raise ValueError('MODEL_RENDERER_SOURCE_CHANGED')
        return supplement['text']
    return captured.get('raw_markdown',captured['text'])
