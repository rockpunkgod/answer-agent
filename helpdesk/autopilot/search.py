"""Optional original-question search; candidate text is checked before teaching."""
from hashlib import sha256
import json
from pathlib import Path
import urllib.request

from .zyb_search import ZybConfig, search_originals
from .youdao import erase


def health():
    try:
        with urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3) as response:
            value = json.load(response)
        ok = value == {'status': 'ok', 'protocolVersion': '14.53.0'}
        return dict(ok=ok, message='搜题服务连接正常' if ok else '8080 端口的服务版本不匹配')
    except (OSError, ValueError) as error:
        return dict(ok=False, message='搜题服务未连接，请启动本机作业帮搜题服务', error=type(error).__name__)


def enrich(question, settings, brain, picture_numbers=None):
    result = dict(status='DISABLED', note='未开启', images=[])
    if not settings.zyb_enabled:
        return question, result
    parts = question['parts']
    source = '本次题图'
    if not any(p['kind'] == 'image' for p in parts):
        for turn in reversed(question.get('history') or []):
            if any(p['kind'] == 'image' for p in turn.get('parts', [])):
                parts = turn['parts']
                source = '此前对话题图'
                break
    pictures = [p for p in parts if p['kind'] == 'image']
    if 'image_catalog' in question:
        pictures = [p for p in question['image_catalog']
                    if picture_numbers is None or p['image_number'] in picture_numbers]
        source = '图片目录'
    if not pictures:
        result.update(status='NO_IMAGE', note='没有题图，按学生文字继续')
        return question, result
    config = ZybConfig(enabled=True, allow_image_upload=True,
                       timeout_seconds=settings.zyb_timeout_seconds, max_images=1)
    cache = settings.data_dir / 'zyb-search'
    available = health()
    references, cleaned_images = [], []
    # Process separately to preserve each original's image number and journal.
    for number, part in enumerate(pictures, 1):
        number = part.get('image_number', number)
        record = dict(image=number, source=source, status='NO_ORIGINAL', candidates=[], matches=[])
        result['images'].append(record)
        path = Path(part['image_path']) if part.get('image_path') else None
        if not path or not path.is_file():
            continue
        try:
            digest = sha256(path.read_bytes()).hexdigest()
            record['image_sha256'] = digest
            cache_key = sha256(('zyb:14.53.0:' + digest).encode()).hexdigest()
            if not available['ok'] and not (cache / (cache_key + '.response.json')).is_file():
                record.update(status='UNAVAILABLE', error=available['message'])
                continue
            response = search_originals({'attachments': [{'path': str(path), 'sha256': digest}]},
                                        config=config, cache_directory=cache)
            record.update(status=response['status'], image_sha256=digest)
            if not response['images']:
                continue
            detail = response['images'][0]
            record['error'] = detail.get('error', '')
            candidates = detail.get('question_candidates') or []
            record['candidates'] = candidates
            if not candidates:
                continue
            matches = brain.match_original(part.get('text') or '', candidates)
            record['matches'] = matches
            from .align import align
            for match in matches:
                candidate = next(c for c in candidates if c['hint_id'] == match['candidate_id'])
                # The original is the clean text; the student's paper (local OCR)
                # decides numbers and the order of questions and options.
                aligned = align(candidate, part.get('text') or '')
                record.setdefault('alignment', []).append(aligned['note'])
                references.append(dict(source=source, image=number, text=aligned['text'], mapping=aligned['note'],
                                       reason=match['reason'], reordered=aligned['reordered']))
            record['status'] = 'MATCHED' if matches else 'UNCONFIRMED'
        except Exception as error:
            record.update(status='UNAVAILABLE', error=str(error) or type(error).__name__)
        finally:
            # Every unsuccessful search (including early continues above) gets
            # the same fallback. Keep originals and derivatives distinguishable.
            if record['status'] != 'MATCHED':
                try:
                    cleaned = erase(path, settings)
                except Exception as error:
                    cleaned = dict(status='UNAVAILABLE', error=str(error) or type(error).__name__)
                record['handwriting_erase'] = cleaned
                if cleaned.get('status') == 'CLEANED' and cleaned.get('text'):
                    cleaned_images.append(dict(image=number, original_text=part.get('text') or '',
                                               **{key: cleaned[key] for key in (
                                                   'text', 'processed_path', 'original_sha256',
                                                   'processed_sha256', 'print_preservation_verified')}))
    result.update(status='MATCHED' if references else 'STUDENT_ONLY',
                  note=f'已核对 {len(references)} 个原题候选' if references else '没有可确认的原题，按学生原图继续')
    if cleaned_images:
        result['note'] += f'；另有 {len(cleaned_images)} 张图片已去手写并重新识别，原图保留'
        if not references:
            result['status'] = 'CLEANED'
    return dict(question, references=references, cleaned_images=cleaned_images), result
