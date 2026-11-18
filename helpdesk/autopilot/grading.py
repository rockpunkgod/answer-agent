"""U2-Flash (Unisound) reads the marking on the student's photos.

Local OCR turns a photo into text but cannot tell red ink from black, so the
plan never knew which questions the student got wrong unless the student
listed them ("老师能看这几道题的错因吗" got one blank explained). U2-Flash-1118
takes images natively: for each photo it reports, per passage, every visible
question number with the student's answer, the marking (对/错/未批改/未作答/
看不清) and any red correction. The plan then targets the wrong ones, and each
answer starts from what the student actually wrote.

API: OpenAI-compatible https://maas-api.unisound.com/v1/chat/completions,
model u2-flash, Bearer key (u2.key in the data dir, or UNISOUND_API_KEY).
Results are cached per image content, so follow-ups and regenerations are free.
A failure never stops a question: it is planned from the OCR text as before.
"""
import base64
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import io
import json
import logging
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.request

log = logging.getLogger('autopilot')

VERSION = 'grade-v2-halves'
MARKS = ('对', '错', '未批改', '未作答', '看不清')
EFFORTS = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')
MAX_IMAGES = 12

PROMPT = """你在帮高考英语老师看学生拍来的作业或试卷照片。照片上有印刷的题目、学生用黑笔或蓝笔写的答案，可能还有红笔批改：对勾、叉、圈，或在旁边写出正确答案。
逐题读出照片上能看到的每一道题（填空题的空号，或选择题的题号）：
- number：印刷的题号或空号，例如 "57"；
- student：学生自己写的答案，照抄，不改拼写；被红笔划掉的原答案也照抄；空着没写就填 ""，看不清就填 "?"；
- mark：只能填 "对"、"错"、"未批改"、"未作答"、"看不清" 之一。红勾是对；红叉、红笔划掉、红笔在旁边写了另一个答案是错；这道题附近没有任何红笔痕迹是未批改；
- correction：红笔写出的正确答案，没有就填 ""；
- evidence：一句话说明依据，例如 "红笔改为 originating"、"红勾"。
一张照片常有好几篇文章，题号会在不同篇里重复，所以按篇分组：material 写这一篇的小标题（例如“（六）2026年9月广东省金太阳高三联考英语-语法填空”），没有小标题就写开头几个英文单词；照片顶部接着上一页的那一段写“续页：开头几个单词”。
只写照片上真实看到的。不要自己做题，不要替学生判对错：没有红笔痕迹的题一律是“未批改”。
只输出 JSON，不要别的文字：
{"materials": [{"material": "...", "type": "语法填空/完形填空/阅读理解/七选五/其他", "items": [{"number": "57", "student": "originated", "mark": "错", "correction": "originating", "evidence": "红笔改为 originating"}]}], "note": "看不清或拿不准的地方，没有就写空字符串"}"""


class GradeError(RuntimeError):
    pass


def credentials(settings):
    try:
        key = (settings.data_dir / 'u2.key').read_text(encoding='utf-8').strip()
    except OSError:
        key = ''
    return key or os.environ.get('UNISOUND_API_KEY', '').strip()


def credential_status(settings):
    key = credentials(settings)
    return dict(u2_configured=bool(key), u2_key_hint=('…' + key[-4:]) if len(key) > 8 else '')


def chat(settings, messages, *, timeout=None, effort=None, attempts=3):
    key = credentials(settings)
    if not key:
        raise GradeError('U2_API_KEY_MISSING')
    # Streamed: a long non-streamed reasoning call gets its connection dropped
    # (RemoteDisconnected after a minute or two); a stream keeps it alive.
    body = dict(model=settings.u2_model, messages=messages, stream=True)
    effort = effort or settings.u2_reasoning_effort
    if effort:
        body['reasoning_effort'] = effort
    data = json.dumps(body, ensure_ascii=False).encode('utf-8')
    url = settings.u2_base_url.rstrip('/') + '/chat/completions'
    last = None
    for attempt in range(attempts):
        request = urllib.request.Request(url, data=data, method='POST', headers={
            'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key})
        try:
            deadline = time.time() + (timeout or settings.u2_timeout_seconds)
            pieces = []
            # The reasoning phase sends nothing for minutes: only the total deadline counts.
            with urllib.request.urlopen(request, timeout=timeout or settings.u2_timeout_seconds) as response:
                for line in response:
                    line = line.decode('utf-8', 'replace').strip()
                    if not line.startswith('data:'):
                        continue
                    event = line[5:].strip()
                    if event == '[DONE]':
                        break
                    for choice in json.loads(event).get('choices') or []:
                        pieces.append((choice.get('delta') or {}).get('content') or '')
                    if time.time() > deadline:
                        raise TimeoutError('U2 超过等待时间')
            content = ''.join(pieces)
            if content.strip():
                return content
            last = 'EMPTY_COMPLETION'
        except urllib.error.HTTPError as error:
            detail = error.read()[:300].decode('utf-8', 'replace').strip()
            last = f'HTTP_{error.code}' + (f' {detail}' if detail else '')
            if error.code in (400, 401, 402, 403, 404, 422):
                raise GradeError(last) from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError, IndexError) as error:
            last = type(error).__name__
        log.warning('U2 %s attempt %d failed: %s', settings.u2_model, attempt + 1, last)
        if attempt + 1 < attempts:
            time.sleep(3 * (attempt + 1))
    raise GradeError(last or 'U2_FAILED')


def ping(settings):
    return chat(settings, [{'role': 'user', 'content': '回复：ok'}], timeout=60, effort='none', attempts=1)


def _tiles(path):
    """The photo upright, cut into a top and a bottom half that overlap, as JPEG data URLs.

    On a dense exam page the whole photo got many blanks misread (the red
    correction taken for the student's answer); each half read separately
    came back right almost everywhere.
    """
    from PIL import Image, ImageOps
    from .images import upright
    with Image.open(path) as opened:
        image = ImageOps.exif_transpose(opened).convert('RGB')
    image = upright(image)
    image.thumbnail((2048, 2048))
    width, height = image.size
    overlap = int(height * 0.08)
    urls = []
    for box in ((0, 0, width, height // 2 + overlap), (0, height // 2 - overlap, width, height)):
        buffer = io.BytesIO()
        image.crop(box).save(buffer, format='JPEG', quality=90)
        urls.append('data:image/jpeg;base64,' + base64.b64encode(buffer.getvalue()).decode('ascii'))
    return urls


# A passage's own heading: "（六）2026年9月…" / "(七) …" / "…语法填空". Anything else at the
# top of the lower half ("续页…", a sentence) is the passage the cut went through.
HEADING = re.compile(r'^[（(]\s*[一二三四五六七八九十\d]+\s*[)）]|\d{4}年|语法填空|完形填空|阅读理解|七选五')


def _key(name):
    return re.sub(r'\W', '', name.casefold())


def _merge(halves):
    """Join the two halves: a passage cut in the middle continues; overlap duplicates go."""
    materials, notes = [], []
    for index, half in enumerate(halves):
        if half.get('note'):
            notes.append(half['note'])
        for position, material in enumerate(half['materials']):
            same = next((m for m in materials if _key(m['material']) == _key(material['material'])), None)
            if same is None and index and position == 0 and materials and not HEADING.search(material['material']):
                same = materials[-1]          # the passage the cut went through
            if same is None:
                materials.append(dict(material, items=list(material['items'])))
                continue
            for item in material['items']:
                old = next((i for i in same['items'] if i['number'] == item['number']), None)
                if old is None:
                    same['items'].append(item)
                elif old['mark'] in ('看不清', '未批改') and item['mark'] in ('对', '错'):
                    same['items'][same['items'].index(old)] = item
    return dict(materials=materials, note='；'.join(notes)[:300])


def _same(a, b):
    return re.sub(r'[^a-z]', '', a.casefold()) == re.sub(r'[^a-z]', '', b.casefold())


def _parse(text):
    text = re.sub(r'```(?:json)?', '', text)
    start, end = text.find('{'), text.rfind('}')
    if start < 0 or end <= start:
        raise GradeError('U2 没有返回 JSON：' + text[:120])
    value = json.loads(text[start:end + 1])
    materials = []
    for material in value.get('materials') or []:
        if not isinstance(material, dict):
            continue
        items = []
        for item in material.get('items') or []:
            if not isinstance(item, dict) or not str(item.get('number') or '').strip():
                continue
            mark = str(item.get('mark') or '').strip()
            student = str(item.get('student') or '').strip()[:80]
            correction = str(item.get('correction') or '').strip()[:80]
            evidence = str(item.get('evidence') or '').strip()[:120]
            if mark == '错' and correction and _same(correction, student):
                # "wrong, corrected to the same word" is a misread, not a fact.
                mark, evidence = '看不清', (evidence + '；订正和原答案读成一样，可能看错').lstrip('；')
            items.append(dict(number=str(item['number']).strip()[:12], student=student,
                              mark=mark if mark in MARKS else '看不清', correction=correction, evidence=evidence))
        materials.append(dict(material=str(material.get('material') or '').strip()[:120],
                              type=str(material.get('type') or '').strip()[:20], items=items))
    return dict(materials=materials, note=str(value.get('note') or '').strip()[:300])


def grade_picture(path, settings):
    """One photo -> its marking, cached by image content and model."""
    raw = Path(path).read_bytes()
    digest = sha256(f'{VERSION}:{settings.u2_model}:{sha256(raw).hexdigest()}'.encode()).hexdigest()
    directory = settings.data_dir / 'u2-grade'
    directory.mkdir(parents=True, exist_ok=True)
    cached = directory / (digest + '.json')
    if cached.is_file():
        try:
            return dict(json.loads(cached.read_text(encoding='utf-8')), reused=True)
        except ValueError:
            pass
    started = time.time()

    def read(url):
        return _parse(chat(settings, [
            {'role': 'system', 'content': PROMPT},
            {'role': 'user', 'content': [
                {'type': 'image_url', 'image_url': {'url': url}},
                {'type': 'text', 'text': '这是一张照片的上半或下半部分。读出上面每道题学生的作答和批改情况，只输出 JSON。'}]}]))

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix='u2-half') as pool:
        halves = list(pool.map(read, _tiles(path)))
    result = dict(_merge(halves), status='GRADED', seconds=round(time.time() - started, 1), model=settings.u2_model)
    temporary = cached.with_suffix('.tmp')
    temporary.write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')
    temporary.replace(cached)
    return dict(result, reused=False)


def grade(payload, settings):
    """Grade the photos in the student's image catalogue: this batch first, then the newest earlier ones."""
    result = dict(status='DISABLED', note='未开启', images=[])
    if not settings.u2_enabled:
        return result
    catalog = payload.get('image_catalog') or []
    if not catalog:
        return dict(result, status='NO_IMAGE', note='没有图片')
    if not credentials(settings):
        return dict(result, status='MISSING_KEY', note='没有配置 U2-Flash Key，已跳过看图判对错')
    current = [p for p in catalog if p.get('question_id') == payload.get('id')]
    earlier = [p for p in reversed(catalog) if p.get('question_id') != payload.get('id')]
    pictures = (current + earlier)[:MAX_IMAGES]

    def one(part):
        record = dict(image=part['image_number'], message_id=part['id'], question_id=part.get('question_id'),
                      status='NO_ORIGINAL', materials=[], note='')
        path = part.get('image_path')
        if not path or not Path(path).is_file():
            record['error'] = '只有聊天缩略图，看不清字'
            return record
        try:
            record.update(grade_picture(path, settings))
        except Exception as error:
            record.update(status='FAILED', error=str(error)[:300] or type(error).__name__)
        return record

    with ThreadPoolExecutor(max_workers=4, thread_name_prefix='u2') as pool:
        records = list(pool.map(one, pictures))
    records.sort(key=lambda r: r['image'])
    graded = [r for r in records if r['status'] == 'GRADED']
    result.update(images=records, status='GRADED' if graded else 'FAILED')
    result['note'] = headline(result)
    return result


def wrong_items(grading):
    return [(r['image'], m['material'], item) for r in grading.get('images', []) if r.get('status') == 'GRADED'
            for m in r.get('materials', []) for item in m.get('items', []) if item['mark'] == '错']


def headline(grading):
    records = grading.get('images', [])
    graded = [r for r in records if r.get('status') == 'GRADED']
    if not records:
        return grading.get('note') or '没有图片'
    if not graded:
        return f'{len(records)} 张图都没能看图判对错：' + '；'.join(
            f'图{r["image"]} {r.get("error") or r["status"]}' for r in records)[:200]
    wrong = wrong_items(grading)
    marked = sum(1 for r in graded for m in r['materials'] for item in m['items'] if item['mark'] in ('对', '错'))
    text = f'看了 {len(graded)}/{len(records)} 张图，'
    if wrong:
        by_image = {}
        for image, _, item in wrong:
            by_image.setdefault(image, []).append(item['number'])
        text += f'找到 {len(wrong)} 处错题：' + '；'.join(f'图{i} {"、".join(n)}' for i, n in sorted(by_image.items()))
    elif marked:
        text += f'批改过的 {marked} 题都是对的'
    else:
        text += '照片上没有批改痕迹'
    skipped = [r for r in records if r.get('status') != 'GRADED']
    if skipped:
        text += '；' + '、'.join(f'图{r["image"]}' for r in skipped) + ' 没看成（' + (skipped[0].get('error') or skipped[0]['status']) + '）'
    return text


def describe(grading, catalog, images=None):
    """Plain lines for the models: per photo and passage, the wrong ones in full, the rest by mark."""
    number_of = {p['id']: p['image_number'] for p in catalog or []}
    lines = []
    for record in grading.get('images', []):
        image = number_of.get(record.get('message_id'), record.get('image'))
        if images and image not in images:
            continue
        if record.get('status') != 'GRADED':
            lines.append(f'图片{image}：没能看图判对错（{record.get("error") or record.get("status")}）')
            continue
        if not record.get('materials'):
            lines.append(f'图片{image}：没有读到题目')
        for material in record.get('materials', []):
            marks = {}
            for item in material['items']:
                marks.setdefault(item['mark'], []).append(item)
            parts = []
            if marks.get('错'):
                parts.append('错：' + '；'.join(
                    f'{i["number"]} 学生写“{i["student"] or "空"}”' + (f'，红笔订正为“{i["correction"]}”' if i['correction'] else '')
                    for i in marks['错']))
            for mark in ('对', '未批改', '未作答', '看不清'):
                if marks.get(mark):
                    parts.append(f'{mark}：' + '、'.join(
                        i['number'] + (f'（{i["student"]}）' if i['student'] and mark in ('对', '未批改') else '')
                        for i in marks[mark]))
            lines.append(f'图片{image}《{material["material"] or "未命名材料"}》' + ('；'.join(parts) or '没有读到题号'))
        if record.get('note'):
            lines.append(f'  （图片{image}备注：{record["note"]}）')
    return '\n'.join(lines)
