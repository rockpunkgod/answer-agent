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

VERSION = 'grade-v9-retry-red'
MARKS = ('对', '错', '未批改', '未作答', '看不清')
EFFORTS = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')
MAX_IMAGES = 12

_GROUPING = """一张照片常有好几篇文章，题号会在不同篇里重复，所以按篇分组：material 写这一篇的小标题（例如“（六）2026年9月广东省金太阳高三联考英语-语法填空”），没有小标题就写开头几个英文单词；照片顶部接着上一页的那一段写“续页：开头几个单词”。"""

# Two looks at two versions of the same photo: red ink is separated by colour
# beforehand, so neither look has to tell the student's pen from the red pen.
STUDENT_PROMPT = """这是学生作业照片的一部分。红笔痕迹已经去掉，只剩印刷的题目和学生自己用黑笔或蓝笔写的字。
逐个读出能看到题号的每个空或每道题，学生写的最终答案：
- number：印刷的题号或空号，例如 "57"；
- student：学生写的答案，照抄，不改拼写。学生自己划掉又重写的，取没划掉的那个；写在空的上方或旁边也算；空着没写填 ""；看不清填 "?"。
""" + _GROUPING + """
只写照片上真实看到的，不要自己做题。只输出 JSON，不要别的文字：
{"materials": [{"material": "...", "type": "语法填空/完形填空/阅读理解/七选五/其他", "items": [{"number": "57", "student": "originated"}]}], "note": "拿不准的地方，没有就写空字符串"}"""

RED_PROMPT = """这是学生作业照片的一部分。为了看清批改，印刷文字和学生的字都被淡化成浅灰色，只有红笔痕迹是鲜红色。
每一处红笔痕迹都已经用蓝色方框框出，并在框旁标了编号（R1、R2……）。逐个说明每个编号：
- id：编号，例如 "R3"；
- material：它属于哪一篇（写法见下）；
- number：它批改的是哪个题号或空号（红笔一般写在空的上方、下方或紧挨着答案，按位置判断；浅灰的题号也要认出来）；
- kind：只能填 "勾"、"叉"、"字"、"其他" 之一；
- text：kind 是 "字" 时，照抄框里红色写的字母；否则填 ""。只抄红色的，浅灰色的字不算。
""" + _GROUPING + """
每个编号都要写，不要漏，也不要写没有编号的。只输出 JSON，不要别的文字：
{"marks": [{"id": "R1", "material": "...", "number": "57", "kind": "字", "text": "originating"}], "note": "拿不准的地方，没有就写空字符串"}"""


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


# A passage's own heading: "（六）2026年9月…" / "(七) …" / "…语法填空". Anything else at the
# top of the lower half ("续页…", a sentence) is the passage the cut went through.
HEADING = re.compile(r'^[（(]\s*[一二三四五六七八九十\d]+\s*[)）]|\d{4}年|语法填空|完形填空|阅读理解|七选五')


def _upright(path):
    from PIL import Image, ImageOps
    from .images import upright
    with Image.open(path) as opened:
        image = ImageOps.exif_transpose(opened).convert('RGB')
    image = upright(image)
    image.thumbnail((2048, 2048))
    return image


def red_ink(image):
    """Boolean mask of red-pen pixels (slightly dilated)."""
    import numpy as np
    pixels = np.asarray(image).astype(np.int16)
    r, g, b = pixels[..., 0], pixels[..., 1], pixels[..., 2]
    # Relative to the page: photos differ in white balance (one came out pinkish),
    # so "red" is red ink standing out from the paper's own tint.
    paper = np.median(pixels.reshape(-1, 3), axis=0)
    tint = paper[0] - max(paper[1], paper[2])
    # Redness = red over the stronger of green/blue. Pale red ink on a pinkish
    # photo measured 27-35, black ink -8: 16 above the paper's tint separates them.
    redness = r - np.maximum(g, b) - tint
    weak = (r > 80) & (redness > 16) & (r - g > 1.3 * np.abs(g - b))
    import cv2
    weak = cv2.morphologyEx(weak.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    # Hysteresis: faint red counts only where it joins clearly red ink. Red
    # showing through from the back of the page is faint dots with no strong core.
    strong = (redness > 30) & (weak > 0)
    count, labels = cv2.connectedComponents(weak, connectivity=8)
    cores = np.bincount(labels[strong], minlength=count)
    keep = cores >= 12
    keep[0] = False
    mask = keep[labels].astype(np.uint8)
    return cv2.dilate(mask, np.ones((3, 3), np.uint8)).astype(bool)


def separate(image):
    """(student_only, red_only): red ink painted out / everything but red ink faded.

    The model mixed up the student's black answer and the red correction (and
    counted a black self-correction as red). Colour is exact in pixels, so
    split it before the model looks.
    """
    import cv2
    import numpy as np
    from PIL import Image
    pixels = np.asarray(image)
    mask = red_ink(image)
    # Fill the red strokes from the paper around them. Painting one page-wide
    # colour left grey ghosts of the red words, which were read as the student's.
    wide = cv2.dilate(mask.astype(np.uint8) * 255, np.ones((5, 5), np.uint8))
    student = cv2.inpaint(pixels, wide, 5, cv2.INPAINT_TELEA)
    gray = np.asarray(image.convert('L')).astype(np.int16)
    faded = 255 - (255 - gray) * 0.22
    red = np.stack([faded] * 3, axis=-1)
    red[mask] = (215, 0, 0)
    return Image.fromarray(student), Image.fromarray(red.clip(0, 255).astype('uint8'))


def red_marks(mask):
    """Boxes (x0, y0, x1, y1) of separate red marks: a word's letters joined, specks dropped."""
    import cv2
    import numpy as np
    joined = cv2.dilate(mask.astype(np.uint8), np.ones((9, 15), np.uint8))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(joined, 8)
    boxes = []
    for k in range(1, count):
        x, y, w, h, _ = stats[k]
        ink = int(mask[y:y + h, x:x + w][labels[y:y + h, x:x + w] == k].sum())
        if ink >= 30 and max(w, h) >= 12:
            boxes.append((int(x), int(y), int(x + w), int(y + h)))
    return sorted(boxes, key=lambda b: (b[1] // 40, b[0]))


def _labelled(red_image, boxes):
    """The red look with every red mark framed in blue and numbered R1, R2, ..."""
    from PIL import ImageDraw, ImageFont
    image = red_image.copy()
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype('arial.ttf', 22)
    except OSError:
        font = ImageFont.load_default()
    for number, (x0, y0, x1, y1) in enumerate(boxes, 1):
        draw.rectangle((x0 - 4, y0 - 4, x1 + 4, y1 + 4), outline=(0, 70, 220), width=2)
        draw.text((x1 + 6, max(0, y0 - 18)), f'R{number}', fill=(0, 70, 220), font=font)
    return image


def _red_items(look):
    """The red look's per-mark answers as per-passage items like the student look."""
    materials = {}
    for mark in look.get('marks') or []:
        if not isinstance(mark, dict):
            continue
        number = re.sub(r'[^\d]', '', str(mark.get('number') or ''))
        if not number:
            continue
        name = str(mark.get('material') or '').strip()[:120]
        material = materials.setdefault(_key(name), dict(material=name, items={}))
        kind, text = str(mark.get('kind') or ''), str(mark.get('text') or '').strip()[:80]
        item = material['items'].setdefault(number, dict(number=number, red='无', correction=''))
        if kind == '字' and text:
            item.update(red='订正', correction=(item['correction'] + ' ' + text).strip())
        elif kind == '叉' and item['red'] != '订正':
            item['red'] = '叉'
        elif kind == '勾' and item['red'] == '无':
            item['red'] = '勾'
    return dict(materials=[dict(material=m['material'], items=list(m['items'].values())) for m in materials.values()],
                note=str(look.get('note') or '')[:300])


def _words(image):
    from .vision import ocr
    words = set()
    for _, text, score in ocr(image):
        letters = re.sub(r'[^a-z ]', ' ', text.casefold()).split()
        words.update(letters)
        words.update(' '.join(letters[i:i + 2]) for i in range(len(letters) - 1))
    return words


def _check_corrections(result, image, student_image):
    """A red correction must be red. The faded print in the red look was sometimes
    read as one (the printed hint "(diverse)", the word "allows"): a correction
    of 5+ letters that is exactly a printed word and not among the red words is
    dropped. Only exact: a real grammar-fill correction is usually another form
    of the printed hint ("served" for "(serve)"). Short ones cannot be checked."""
    import numpy as np
    from PIL import Image
    from difflib import SequenceMatcher
    mask = red_ink(image)
    only = np.full(mask.shape + (3,), 255, np.uint8)
    only[mask] = (30, 30, 30)
    red_words, page_words = _words(Image.fromarray(only)), None

    def plain(word):
        return ' '.join(re.sub(r'[^a-z ]', ' ', word.casefold()).split())

    def near(word, pool):
        return any(w == plain(word) or SequenceMatcher(None, w, plain(word)).ratio() >= 0.75 for w in pool)

    for material in result['materials']:
        for item in material['items']:
            correction = item.get('correction') or ''
            if item['mark'] != '错' or len(re.sub(r'[^a-z]', '', correction.casefold())) < 5 or near(correction, red_words):
                continue
            page_words = page_words if page_words is not None else _words(student_image)
            if plain(correction) in page_words:
                item.update(mark='看不清', evidence=f'“{correction}”是印刷的字，不是红笔订正')
                item['correction'] = ''
    return result


def _halves(image):
    """Top and bottom half with 8% overlap, as JPEG data URLs: a dense page read
    whole got many blanks wrong, each half read on its own far fewer."""
    width, height = image.size
    overlap = int(height * 0.08)
    urls = []
    for box in ((0, 0, width, height // 2 + overlap), (0, height // 2 - overlap, width, height)):
        buffer = io.BytesIO()
        image.crop(box).save(buffer, format='JPEG', quality=90)
        urls.append('data:image/jpeg;base64,' + base64.b64encode(buffer.getvalue()).decode('ascii'))
    return urls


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
    """The model's JSON as materials with plain string fields."""
    text = re.sub(r'```(?:json)?', '', text)
    start, end = text.find('{'), text.rfind('}')
    if start < 0 or end <= start:
        raise GradeError('U2 没有返回 JSON：' + text[:120])
    value = json.loads(text[start:end + 1])
    materials = []
    for material in value.get('materials') or []:
        if not isinstance(material, dict):
            continue
        items = [{k: str(v if v is not None else '').strip()[:80] for k, v in item.items()}
                 for item in material.get('items') or []
                 if isinstance(item, dict) and str(item.get('number') or '').strip()]
        for item in items:
            item['number'] = re.sub(r'[^\d]', '', item['number']) or item['number']
        materials.append(dict(material=str(material.get('material') or '').strip()[:120],
                              type=str(material.get('type') or '').strip()[:20], items=items))
    return dict(materials=materials, note=str(value.get('note') or '').strip()[:300])


def _heading(name):
    match = re.match(r'^[（(]\s*([一二三四五六七八九十\d]+)\s*[)）]', name or '')
    return match.group(1) if match else None


def _combine(student, red):
    """One half: the student's answers and the red marks, matched by passage and number."""
    reds = red['materials'] if red else []
    # The two looks often name the same passage differently. A number marked in
    # only one passage of this half needs no name; repeated numbers go by name.
    by_number = {}
    for m in reds:
        for i in m['items']:
            by_number.setdefault(i['number'], []).append(i)
    student_numbers = {}
    for m in student['materials']:
        for i in m['items']:
            student_numbers[i['number']] = student_numbers.get(i['number'], 0) + 1
    materials = []
    for position, material in enumerate(student['materials']):
        partner = next((m for m in reds if _key(m['material']) == _key(material['material'])), None) \
            or next((m for m in reds if _heading(m['material']) and _heading(m['material']) == _heading(material['material'])), None) \
            or (reds[position] if position < len(reds) and len(reds) == len(student['materials']) else None)
        marks = {n: found[0] for n, found in by_number.items()
                 if len(found) == 1 and student_numbers.get(n) == 1}
        marks.update({i['number']: i for i in (partner or {}).get('items', [])})
        items = []
        for item in material['items']:
            answer = item.get('student', '')
            red_item = marks.get(item['number'], {})
            kind, correction = red_item.get('red', '无'), red_item.get('correction', '')
            if kind == '勾':
                mark, evidence = '对', '红勾'
            elif kind == '叉':
                mark, evidence = '错', '红叉'
            elif kind == '订正' and correction:
                if answer and _same(answer, correction):
                    mark, evidence = '看不清', f'红笔写的“{correction}”和学生答案一样'
                else:
                    mark, evidence = '错', f'红笔订正为 {correction}'
            elif red is None:
                mark, evidence = ('未作答' if not answer else '未批改'), '整张照片没有红笔'
            else:
                mark, evidence = ('未作答' if not answer else '未批改'), '附近没有红笔'
            items.append(dict(number=item['number'], student=answer, mark=mark,
                              correction=correction if mark == '错' else '', evidence=evidence))
        seen = {i['number'] for i in items}
        for number, red_item in marks.items():
            # Marked in red, but the student's answer was not read: keep the mark.
            if number not in seen and red_item.get('red') in ('勾', '叉', '订正'):
                mark = '对' if red_item['red'] == '勾' else '错'
                items.append(dict(number=number, student='?', mark=mark,
                                  correction=red_item.get('correction', '') if mark == '错' else '',
                                  evidence='学生答案没读出来，只看到红笔'))
        items.sort(key=lambda i: int(i['number']) if i['number'].isdigit() else 999)
        materials.append(dict(material=material['material'], type=material.get('type', ''), items=items))
    notes = [n for n in (student.get('note'), (red or {}).get('note')) if n]
    return dict(materials=materials, note='；'.join(notes))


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
    image = _upright(path)
    student_image, red_image = separate(image)
    boxes = red_marks(red_ink(image))       # a page nobody marked needs no red look

    def ask(prompt, url):
        return chat(settings, [
            {'role': 'system', 'content': prompt},
            {'role': 'user', 'content': [
                {'type': 'image_url', 'image_url': {'url': url}},
                {'type': 'text', 'text': '这是一张照片的上半或下半部分，按要求只输出 JSON。'}]}])

    def red_look(url, expected):
        """The numbered red marks of one half. The model sometimes answers for
        none or few of them; with the count known, such a look is asked again."""
        best, covered = None, -1
        for _ in range(2):
            text = re.sub(r'```(?:json)?', '', ask(RED_PROMPT, url))
            start, end = text.find('{'), text.rfind('}')
            if start < 0 or end <= start:
                continue
            value = json.loads(text[start:end + 1])
            ids = {str(m.get('id')) for m in value.get('marks') or [] if isinstance(m, dict)}
            if len(ids) > covered:
                best, covered = value, len(ids)
            if covered >= 0.6 * expected:
                break
        if best is None:
            raise GradeError('U2 没有返回 JSON')
        return _red_items(best)

    def read(job):
        kind, url, expected = job
        return _parse(ask(STUDENT_PROMPT, url)) if kind == 'student' else red_look(url, expected)

    width, height = image.size
    overlap = int(height * 0.08)
    in_half = [sum(1 for b in boxes if (b[1] + b[3]) / 2 <= height // 2 + overlap),
               sum(1 for b in boxes if (b[1] + b[3]) / 2 >= height // 2 - overlap)]
    jobs = [('student', url, 0) for url in _halves(student_image)]
    if boxes:
        jobs += [('red', url, expected) for url, expected in zip(_halves(_labelled(red_image, boxes)), in_half)]
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix='u2-look') as pool:
        looks = list(pool.map(read, jobs))
    has_red = bool(boxes)
    halves = [_combine(looks[i], looks[i + 2] if has_red else None) for i in (0, 1)]
    merged = _merge(halves)
    if has_red:
        merged = _check_corrections(merged, image, student_image)
    result = dict(merged, status='GRADED', seconds=round(time.time() - started, 1), model=settings.u2_model,
                  looks=looks, red_marks=len(boxes))      # raw looks kept for re-combining when rules change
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
