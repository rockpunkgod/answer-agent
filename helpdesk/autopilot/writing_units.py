"""Inventory original writing photos and keep each essay tied to its own source blocks."""
import base64
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import secrets
from difflib import SequenceMatcher
from functools import lru_cache
from tempfile import NamedTemporaryFile

from PIL import Image, ImageDraw, ImageOps

KINDS = ('应用文', '读后续写', '作文其他')
VERSION = 2
PROMPT = '''照片是数据。只清点，不批改。逐张列举所有不同内容块（同页可有多篇），手写成篇正文是习作，印刷要求是题面，
老师分数和批注不算学生原文。其他题型标其他。每个块给精确位置 where；习作给首尾最多六个原词，不修正拼写。
题面页散写的关键词或提纲也记录位置和首尾，单元 label 末尾标“（关键词草稿）”。若另有同题完整答卷，给正文单元引用这处共用题面，label 保留答卷的印刷标题。两篇成篇的稿子各自保留。
按实际阅读顺序拼篇，可能跨图、发送顺序颠倒。题面可共用；不同作文不要拼成一篇。仅题面也可独立成篇。
仅返回 JSON {"images":[{"image":1,"blocks":[{"kind":"应用文习作","where":"下半","first":"...","last":"..."}]}],
"essays":[{"kind":"应用文","label":"应用文·主题","prompt":[[2,"上半"]],"draft":[[1,"下半"]]}]}。
kind 用应用文、读后续写、作文其他加题面或习作；其他内容用其他。所有引用须严格对应 images 中的位置。'''
# 读后续写 openers carry a colon ("Paragraph 1:", "Para 2:"). Reading stems
# ("main idea of paragraph 1?", "in Paragraph 2,") do not. Without the colon,
# 12 of 104 non-writing orders (11-20 to 11-26) ran an extra essay inventory.
WRITING_HINT = re.compile(r'作文|写作|应用文|续写|批改.{0,3}(信|文章)|Para(?:graph)?\s*[12]\s*[:：]|Dear\b[\s\S]*\bYours\b', re.I)
OBJECTIVE_HINT = re.compile(r'语法填空|完形|七选五|阅读理解|选择题|第\s*\d+\s*(?:题|空)')
GUIDANCE = re.compile(r'帮.{0,4}写|怎么写|如何写|思路|范文|指导|构思|素材|示范')
NAMED_GENRE = re.compile(r'应用文|续写|书信|写信|邮件|投稿|通知|演讲稿|发言稿|倡议书|读后感')


# Rows reader.fill_context found by scrolling back ('context') count as this
# question's own: they are the student's messages no question had taken in.
# They used to be left out here (11-23 #124: the 续写 passage, the second essay
# and "这有两篇作文需要批改" were found and attached, the inventory saw one photo,
# and the answer told the student the passage was never sent).


def request_parts(question):
    """An older message can supply an explicit same-batch request, not a count from idle chat."""
    texts = [p for p in question['parts'] if p['kind'] == 'text']
    fresh = [p for p in texts if p.get('role') != 'context']
    current = '\n'.join(p.get('student_text', p.get('text')) or '' for p in fresh)
    if re.search(r'(?:\d+|[一二两三四五六七八九十])篇|(?:只|仅)(?:看|讲|改|批|要)', current):
        return fresh
    if not any(p['kind'] == 'image' for p in question['parts']) or (OBJECTIVE_HINT.search(current) and not WRITING_HINT.search(current)):
        return fresh
    for p in texts:
        text = p.get('text') or ''
        if p.get('role') != 'context' or re.search(r'上次|上周|昨天|之前|下次|已经|改过|讲过', text):
            continue
        if re.search(r'(?:作文|习作|应用文|续写).{0,10}(?:需要|请|帮|麻烦).{0,6}(?:改|批|看|讲)|'
                     r'(?:请|帮|麻烦|老师).{0,12}(?:批改|改下|改改|看下|讲讲).{0,10}(?:作文|习作|应用文|续写)', text):
            fresh.append(p)
    return fresh


def words(question):
    return '\n'.join(p.get('student_text', p.get('text')) or '' for p in request_parts(question))


def current_photos(question):
    own_ids = {p['id'] for p in question['parts'] if p['kind'] == 'image'}
    return [p for p in question['image_catalog'] if p['id'] in own_ids]


def source_photo(part):
    return bool(part.get('image_path') and Path(part['image_path']).is_file())


def writing_intent(question):
    text = words(question)
    if OBJECTIVE_HINT.search(text) and not WRITING_HINT.search(text):
        return False
    if (question.get('reading') or {}).get('draft_language_review'):
        return True
    return bool(WRITING_HINT.search(words(question)) or any(
        WRITING_HINT.search(p.get('text') or '') for p in current_photos(question)))


def material_study_request(question):
    """The student asks how to select or learn expressions from a writing handout."""
    reading = question.get('reading') or (question.get('intent') or {}).get('reading') or {}
    if 'material_study_only' in reading:
        return reading['material_study_only'] is True
    text = words(question)
    if not re.search(r'素材|语料|好词|好句|词块|句型', text):
        return False
    if OBJECTIVE_HINT.search(text) or re.search(r'批改|打分|评分|评讲|润色|改写这|帮.{0,8}(?:改|写一篇)|'
                 r'我(?:自己)?写的|我的(?:文章|作文|续写|习作)|[这那]篇(?:文章|作文|续写|习作).{0,10}(?:看|改|写)|'
                 r'[这那](?:篇|封|段).{0,12}(?:看看|看下|看一下|对不对|怎么样|有没有)|'
                 r'帮.{0,5}(?:看看|看下|看一下).{0,10}(?:这篇|这封|这段|作文|习作)|'
                 r'给.{0,6}(?:范文|分数)', text):
        return False
    return bool(re.search(r'怎么|怎样|如何|哪些|哪[些句个]|最重要', text)
                and re.search(r'积累|挑选|筛选|摘抄|整理|记忆|背|怎么选|怎么记|最重要的部分', text))


def model(settings):
    return settings.writing_vision_model.strip() or settings.answer_model


def official(settings):
    return settings.deepseek_base_url.rstrip('/') in ('https://api.deepseek.com', 'https://api.deepseek.com/v1')


def image_part(image, side):
    image = ImageOps.exif_transpose(image).convert('RGB')
    image.thumbnail((side, side), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    image.save(out, 'JPEG', quality=88)
    data = base64.b64encode(out.getvalue()).decode('ascii')
    return {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,' + data}}


def encode_image(path, side):
    path = Path(path)
    stat = path.stat()
    url = _photo_url(str(path), stat.st_mtime_ns, stat.st_size, side)
    return {'type': 'image_url', 'image_url': {'url': url}}


@lru_cache(maxsize=8)
def _photo_url(path, modified_ns, size, side):
    from .images import upright
    with Image.open(path) as source:
        photo = ImageOps.exif_transpose(source).convert('RGB')
    # Phone photos may still be sideways after applying EXIF. Keep the same upright
    # pixels through inventory, marking and review, including when the path is reused.
    try:
        photo = upright(photo)
    except Exception as exc:
        logging.getLogger('autopilot').warning('作文照片本地转向失败，使用原图（%s）', type(exc).__name__)
    return image_part(photo, side)['image_url']['url']


_NAME = r"(?:[A-Z][a-zA-Z'’-]{1,20})"
_ADDRESSEE = re.compile(rf"(?i:Dear)\s+(?:(?:Mr|Ms|Mrs|Dr|Miss)\.?\s+)?({_NAME}(?:\s+{_NAME}){{0,2}})")


def _salutation_conflict(units, pictures):
    """A uniquely legible greeting on the same sheet contradicts the claimed opening."""
    by_number = {p['image_number']: p.get('text') or '' for p in pictures}
    for unit in units:
        first = _ADDRESSEE.match((unit.get('first') or '').strip())
        if unit.get('kind') != '应用文' or not unit.get('draft') or not first:
            continue
        number = unit['draft'][0][0]
        if sum(u['kind'] == '应用文' and any(n == number for n, _ in u['draft']) for u in units) != 1:
            continue
        greetings = set()
        for line in by_number.get(number, '').splitlines():
            match = _ADDRESSEE.fullmatch(line.strip(" \t,，.。:：!！"))
            if match:
                greetings.add(match[1])
        if len(greetings) != 1:
            continue
        observed = greetings.pop()
        # Allow omitted titles, partial names and minor OCR spelling differences.
        if any(SequenceMatcher(None, a.lower(), b.lower()).ratio() >= 0.6
               for a in observed.split() for b in first[1].split()):
            continue
        return f'图{number}中读到的称呼是 Dear {observed}，拟用的称呼是 {first[0]}。请重新读整页，逐篇对照图中的称呼、人物和首尾句。'
    return ''


def reply_salutation_conflict(question, task, body):
    """Check a model letter's standalone greeting when the page supplies that opening."""
    unit = (task or {}).get('unit') or {}
    if unit.get('kind') != '应用文' or not unit.get('draft'):
        return ''
    n = unit['draft'][0][0]
    photos = [p for p in question.get('image_catalog') or [] if p['image_number'] == n]
    if not photos or not re.search(r'开头[^\n。]{0,18}(?:给出|写好)', _writing_section(photos[0].get('text') or '')):
        return ''
    siblings = [u for u in (question.get('context_plan') or {}).get('writing_units', [])
                if u.get('unit') != unit.get('unit') or u.get('origin') != unit.get('origin')]
    lines = {line.strip(" \t,，.。:：!！") for line in (body or '').splitlines()}
    openings = [line for line in lines if _ADDRESSEE.fullmatch(line)]
    if len(openings) == 1:
        return _salutation_conflict([dict(unit, first=openings[0]), *siblings], photos)
    return ''


def _page_hint(picture, kind=None):
    from .writing_materials import column_sections, interleaved_sections
    text = (picture.get('text') or '').strip()
    section = column_sections(picture).get(kind) if kind in ('应用文', '读后续写') else ''
    if section:
        return '\n本页原图已按两栏阅读顺序重新识别，本题所在部分（识别可能有错，以原图为准）：\n' + section
    if kind in ('应用文', '读后续写') and interleaved_sections(text):
        return '\n本页的两栏文字被识别成同一行，须按原图所在栏核对题面、人物和事件顺序。'
    start = re.search(r'(?:第[一二三四五六1-6]+部分\s*)?写作\s*[（(]', text)
    if start:
        text = text[start.start():]
        second = re.search(r'第[二2]节', text)
        if second and kind in ('应用文', '读后续写'):
            text = text[:second.start()] if kind == '应用文' else text[second.start():]
    if not text:
        return ''
    excerpt = text if len(text) <= 1800 else text[:900] + '\n…\n' + text[-900:]
    return '\n本页本地文字识别片段（有错漏，仅用于定位题面、称呼和段落；学生原句以原图为准）：\n' + excerpt


def probe_vision(brain):
    if not official(brain.settings):
        return False
    codes = [secrets.token_hex(4).upper() for _ in range(2)]
    image = Image.new('RGB', (440, 140), 'white')
    draw = ImageDraw.Draw(image)
    for y, code in zip((20, 64), codes):
        draw.text((20, y), code, fill='black', font_size=28)
    content = [{'type': 'text', 'text': '逐行抄写图中的两行字符。'}, image_part(image, 512)]
    reply = brain._chat(model(brain.settings), [{'role': 'user', 'content': content}], timeout=90, attempts=1)
    return all(code in reply.upper() for code in codes)


def normalize(raw, numbers):
    """Resolve inventory references, requiring every observed draft block exactly once."""
    blocks, seen, used = {}, set(), set()
    for photo in raw['images']:
        n = photo['image']
        if type(n) is not int or n not in numbers or n in seen:
            raise ValueError('清点图号不符')
        seen.add(n)
        for block in photo['blocks']:
            role = block['kind'].replace('读后续写', '续写')
            if role == '其他':
                continue
            genre = next((k for k in KINDS if role in (k.replace('读后续写','续写')+'习作',
                                                        k.replace('读后续写','续写')+'题面')), '')
            where = block['where'].strip()
            key = (n, where, role[-2:], genre)
            if not genre or not where or key in blocks:
                raise ValueError('清点位置不明')
            if role.endswith('习作') and not all(isinstance(block.get(t), str) and block[t].strip() for t in ('first','last')):
                raise ValueError('习作缺少首尾')
            blocks[key] = block
    if seen != set(numbers):
        raise ValueError('清点缺图')
    units = []
    for essay in raw['essays']:
        genre = essay['kind']
        if genre == '续写':
            genre = '读后续写'
        if genre not in KINDS:
            raise ValueError('作文类型不明')
        unit = dict(kind=genre, label=essay.get('label') or genre, status='pending')
        for field, role in [('draft','习作'), ('prompt','题面')]:
            refs = essay.get(field, [])
            unit[field] = []
            for n, where in refs:
                key = (n, where, role, genre)
                if role == '题面' and key not in blocks:
                    shared = [k for k in blocks if k[:3] == (n, where, role)]
                    if len(shared) == 1:
                        key = shared[0]
                if type(n) is not int or key not in blocks or (role == '习作' and key in used):
                    raise ValueError('作文块归属不符')
                used.add(key)
                unit[field].append([n, where])
            if role == '习作' and refs:
                unit['first'] = blocks[(*refs[0], role, genre)]['first']
                unit['last'] = blocks[(*refs[-1], role, genre)]['last']
        if not unit['draft'] and not unit['prompt']:
            raise ValueError('作文内容为空')
        units.append(unit)
    if set(blocks) - used:
        raise ValueError('清点遗漏材料')
    return units


def inventory(brain, pictures, student_text):
    settings = brain.settings
    if not official(settings):
        raise ValueError('作文原图服务地址不符')
    # A later catalogue may number the same source photos differently.
    # Inventory only depends on the ordered originals. Selection belongs to the current request.
    numbers = {index: p['image_number'] for index, p in enumerate(pictures, 1)}
    pictures = [dict(p, image_number=i) for i, p in enumerate(pictures, 1)]
    ids = list(numbers)
    def validated(raw):
        units = normalize(raw, ids)
        conflict = _salutation_conflict(units, pictures)
        if conflict:
            raise ValueError(conflict)
        for unit in units:
            for field in ('prompt', 'draft'):
                unit[field] = [[numbers[n], where] for n, where in unit[field]]
        return units

    digest = hashlib.sha256(json.dumps([VERSION, 'deepseek-reasoner', settings.writing_image_side],
                                       ensure_ascii=False).encode())
    for p in pictures:
        with open(p['image_path'], 'rb') as stream:
            digest.update(hashlib.file_digest(stream, 'sha256').digest())
    folder = settings.data_dir / 'writing-inventory'
    cache = folder / (digest.hexdigest() + '.json')
    try:
        raw = json.loads(cache.read_text(encoding='utf8'))
        return validated(raw)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    chunks = []
    for start in range(0, len(pictures), 8):
        chunk = pictures[start:start+8]
        side = settings.writing_image_side
        conflict = ''
        for attempt, tokens in enumerate((settings.writing_inventory_max_tokens, 32000)):
            content = []
            for p in chunk:
                content.extend([{'type':'text','text':f"图{p['image_number']}" + _page_hint(p)},
                                encode_image(p['image_path'], side)])
            content.append({'type':'text', 'text': '清点所有照片，不按本次提问筛掉任何一篇。学生提问：' + student_text})
            if conflict:
                content.append({'type': 'text', 'text': conflict})
            try:
                raw = brain.inventory_writing(PROMPT, content, tokens)
                units = normalize(raw, [p['image_number'] for p in chunk])
                conflict = _salutation_conflict(units, chunk)
                if conflict:
                    raise ValueError(conflict)
                break
            except (ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:
                if attempt:
                    raise
                if 'HTTP_400' in str(exc):
                    side = min(side, 1600)
        chunks.append(raw)
    if len(chunks) > 1:
        images = [p for chunk in chunks for p in chunk['images']]
        content = json.dumps(chunks, ensure_ascii=False)
        raw = brain.inventory_writing(PROMPT + '现在只整合各批的作文分组。根据首尾和题面跨批接续，返回 essays。', content, 32000)
        raw = dict(images=images, essays=raw['essays'])
    else:
        raw = chunks[0]
    units = validated(raw)
    try:
        folder.mkdir(exist_ok=True)
        with NamedTemporaryFile(dir=folder, delete=False, mode='w', encoding='utf8') as temp:
            json.dump(raw, temp, ensure_ascii=False)
        os.replace(temp.name, cache)
    except OSError:
        pass  # cache availability does not determine the plan
    return units


def _completed_continuation(prompt, draft, short):
    from .writing_followup import english
    lines = [line.strip() for line in prompt.splitlines() if line.strip()]
    if len(lines) < 2:
        return None
    # On the prompt sheet the second printed starter is the final line, below the short draft.
    second = english(lines[-1])
    end = english(short.get('last') or '')[-3:]
    above = english(' '.join(lines[:-1]))
    written = english(draft)
    if len(second) < OPENER_WORDS or len(end) != 3 or above[-3:] != end:
        return None
    # Transcription can omit one word inside the copied starter. Both ends must still agree exactly.
    matches = []
    for index in range(len(written)):
        if written[index:index + 3] != second[:3]:
            continue
        for length in (len(second), len(second) - 1, len(second) + 1):
            span = written[index:index + length]
            if span[-3:] != second[-3:]:
                continue
            longest, shortest = sorted((span, second), key=len, reverse=True)
            if longest == shortest or (len(longest) == len(shortest) + 1 and any(
                    longest[:j] + longest[j + 1:] == shortest for j in range(3, len(longest) - 3))):
                matches.append((index, index + length))
    if len(matches) != 1:
        return None
    before, after = matches[0]
    first = SequenceMatcher(None, above, written[:18], autojunk=False).find_longest_match()
    if (first.size < OPENER_WORDS or first.b >= OPENER_WORDS
            or before - (first.b + first.size) < OPENER_WORDS or len(written) - after < OPENER_WORDS):
        return None
    return {'first': ' '.join(written[first.b:first.b + first.size]), 'second': lines[-1],
            'after_second': ' '.join(written[after:after + OPENER_WORDS])}


def continuation_versions(units, pictures, student_text):
    """Keep the prompt-page excerpt beside a separately photographed complete two-paragraph draft."""
    if re.search(r'分别|各自|各批|两[份篇版]|[两二2]篇|初稿|原稿|范文|範文|参考|对比|对照|第一张|第二张|图[一二12]', student_text):
        return units
    pages = {p['image_number']: p.get('text') or '' for p in pictures}
    groups = {}
    for u in units:
        if (u.get('kind') == '读后续写' and u.get('status') == 'pending' and not u.get('paired_from')
                and len(u.get('prompt') or []) == len(u.get('draft') or []) == 1):
            groups.setdefault(tuple(u['prompt'][0]), []).append(u)
    replacements, attachments = {}, set()
    for (prompt, _), pair in groups.items():
        if len(pair) != 2:
            continue
        excerpts = [u for u in pair if u['draft'][0][0] == prompt]
        if len(excerpts) != 1:
            continue
        short = excerpts[0]
        full = next(u for u in pair if u is not short)
        page = full['draft'][0][0]
        anchors = _completed_continuation(pages.get(prompt, ''), pages.get(page, ''), short)
        if anchors:
            replacements[id(full)] = dict(full, paragraph_evidence=anchors, prompt_excerpt=short['draft'],
                                          source_excerpt=short.get('source_draft', []))
            attachments.add(id(short))
    return [replacements.get(id(u), u) for u in units if id(u) not in attachments]


def attach_planning_notes(units, pictures, student_text):
    """Keep a prompt-page outline with the uniquely matching handwritten article (#240)."""
    if re.search(r'草稿|提纲|构思|关键词|初稿|分别|各自|对比|对照|第[一二三四1-4]张|图[一二三四1-4]', student_text):
        return units
    from .writing_followup import english
    pages = {p['image_number']: p.get('text') or '' for p in pictures}
    articles = [u for u in units if u.get('kind') == '应用文' and u.get('status') == 'pending'
                and not u.get('paired_from') and u.get('draft') and u.get('prompt')]
    notes_by_owner = {}
    attached = set()
    for short in articles:
        if len(short['draft']) != 1 or len(short['prompt']) != 1:
            continue
        paper, where = short['draft'][0]
        notes_region = re.search(r'(?:手写|零散|散列)关键词|构思笔记|写作提纲', where)
        notes_label = re.search(r'[（(](?:关键词草稿|构思笔记|写作提纲)[）)]$', short.get('label') or '')
        if paper != short['prompt'][0][0] or not (notes_region or notes_label):
            continue
        owners = []
        for full in articles:
            if short['prompt'][0] not in full['prompt'] or any(n == paper for n, _ in full['draft']):
                continue
            # A shared task sheet alone also occurs with two genuine submissions.
            # Require its printed article title on the manuscript and in the inventory.
            title = english(full.get('label'))
            if len(title) < 2:
                continue
            title_pages = {n for n in [paper, *(n for n, _ in full['draft'])]
                           if any(english(line) == title for line in pages.get(n, '').splitlines())}
            if paper in title_pages and len(title_pages) > 1:
                owners.append(full)
        if len(owners) == 1:
            notes_by_owner.setdefault(id(owners[0]), []).append(where)
            attached.add(id(short))
    return [dict(u, planning_notes=notes_by_owner[id(u)]) if id(u) in notes_by_owner else u
            for u in units if id(u) not in attached]


def missing_draft_request(units, words):
    """Ask for a manuscript only where the inventory actually found its matching prompt."""
    only = ONLY_WRITING_KIND.search(words)
    drafts_to_pair = {u['kind'] for u in units if u.get('draft') and not u.get('prompt')}
    titles = list(dict.fromkeys((u.get('label') or u['kind']) for u in units
                                if u.get('prompt') and not u.get('draft') and u['kind'] not in drafts_to_pair
                                and (not only or only[1] in u['kind'])))
    if not titles:
        return ''
    return '、'.join(titles) + '的题目我看到了。你写的那部分也发我一下，我对着你的原句给你改。'


ONLY_WRITING_KIND = re.compile(r'(?:只(?:想|需要)?(?:看|改|批|讲|要)?|仅(?:看|改)?)\s*(应用文|(?:读后)?续写)')


def units_to_tasks(units, text, origin):
    only = ONLY_WRITING_KIND.search(text)
    first = re.search(r'先(?:看|改|批|讲)?\s*(应用文|(?:读后)?续写)', text)
    order = sorted(units, key=lambda u: (not(first and first[1] in u['kind']), KINDS.index(u['kind'])))
    tasks = []
    for i, u in enumerate(order, 1):
        u.setdefault('unit', i)
        u.setdefault('origin', origin)
        if u['status'] != 'pending':
            continue
        if only and only[1] not in u['kind']:
            u['status'] = 'skipped_by_student'
            continue
        if not u['draft'] and not GUIDANCE.search(text):
            u['status'] = '仅题面'
            continue
        tasks.append(dict(type=u['kind'], targets='全文', material=u['label'], focus=text, unit=u,
                          images=list(dict.fromkeys(n for n, _ in u['prompt'] + u['draft']))))
    return tasks


def separate_prompt_sheet(question, tasks):
    """Bind unpaired regions of the current submission without treating them as grading criteria."""
    units = (question.get('context_plan') or {}).get('writing_units') or []
    loose = [u for u in units if u.get('prompt') and not u.get('draft')
             and u.get('status') in ('仅题面', 'skipped_by_student')]
    owner = next((t for t in tasks if (u := t.get('unit')) and u.get('draft') and not u.get('prompt')), None)
    if not loose or owner is None:
        return ''
    text = words(question)
    only = ONLY_WRITING_KIND.search(text)
    if GUIDANCE.search(text):
        return ''
    pages = {p['image_number']: i for i, p in enumerate(current_photos(question), 1)}
    by_page = {}
    for u in loose:
        if only and only[1] not in u['kind']:
            continue
        for page, region in u['prompt']:
            if page in pages:
                by_page.setdefault(page, []).append((u.get('label') or u['kind'], region))
    if not by_page:
        return ''
    owner['separate_prompt_regions'] = by_page
    clauses = []
    for page, regions in sorted(by_page.items(), key=lambda pair: pages[pair[0]]):
        titles = '、'.join(label for label, _ in regions)
        clauses.append(f'这次发来的第{pages[page]}张图里还有{titles}')
    return '；'.join(clauses) + '。这些题面暂时没有配到对应的手稿，我按各篇手稿上实际写的内容给你改了。'


# The genre an 应用文 prompt asks for, read off the printed task sentence (11-21 #67:
# the model reading the photos turned "请给他回复一封邮件" into a 投稿 for the school
# paper). The program reads the fact; the model writes the comments.
GENRES = (('书信 / 邮件', r'邮件|回信|书信|封.{0,4}信|\be-?mail\b|\bletter\b'),
          ('投稿 / 征文短文', r'投稿|征文|征稿|稿件|专栏|写一篇.{0,10}(?:短文|文章)'),
          ('发言稿 / 演讲稿', r'发言稿|演讲|致辞'),
          ('通知 / 海报 / 倡议书 / 启事', r'通知|海报|倡议书|告示|启事'),
          ('日记', r'日记'))
TASK_LINE = re.compile(r'[^。\n]*(?:请|假定你是|假如你是|假设你是)[^。\n]*')
# Where an answer says what the task asks for: “题目要的是……投稿”, “审文体：题目明确是投稿”.
GENRE_CLAIM = re.compile(r'(?:题目|题面|本题|这次任务|任务)[^。；\n]{0,10}?(?:要的是|要求|明确是|让你|要你|写的是|是)([^。；，,\n]{0,40})'
                         r'|按([^。；，,\n]{0,12}?)(?:的)?(?:要求|格式)')


def genres_in(text):
    return [name for name, pattern in GENRES if re.search(pattern, text or '', re.I)]


def _writing_section(text):
    """The 应用文 part of a page: from 写作 第一节 to 第二节 / 续写, else the whole text up to 续写."""
    start = re.search(r'写作', text)
    first = re.search(r'第一节', text[start.start():]) if start else None
    begin = start.start() + first.start() if first else 0
    end = re.search(r'第二节|续写', text[begin + 3:])
    return text[begin:begin + 3 + end.start()] if end else text[begin:]


def prompt_task(question, task):
    """The printed task sentence of an 应用文 prompt and the one genre it names, or None."""
    if (task or {}).get('type') != '应用文':
        return None
    unit = task.get('unit') or {}
    numbers = [int(p[0]) for p in unit.get('prompt') or [] if isinstance(p, (list, tuple)) and p and str(p[0]).isdigit()]
    numbers = numbers or list(task.get('images') or [])
    from .search import task_references
    texts = [(r['image'], r['text']) for r in task_references(question, task) if r.get('image') in numbers and r.get('text')]
    pics = {p['image_number']: p for p in question.get('image_catalog') or []}
    from .writing_materials import column_sections
    for n in numbers:
        page = pics.get(n) or {}
        application = column_sections(page).get('应用文')
        if application:
            application = re.sub(r'(?<=[\u4e00-\u9fff])\s*\n\s*(?=[\u4e00-\u9fff])', '', application)
        texts.append((n, application or page.get('text') or ''))
    for number, text in texts:
        lines = [line.strip() for line in TASK_LINE.findall(_writing_section(text)) if genres_in(line)]
        found = {g for line in lines for g in genres_in(line)}
        if len(found) == 1:
            return dict(genre=found.pop(), sentence='；'.join(lines[:2])[:200], image=number)
    # A Word file the student sent carries the task as text (11-23 测试 英语.docx: “请你写一篇短文投稿”).
    for part in question.get('parts') or []:
        named = re.match(r'（学生发来的文件《(.+?)》的全文）', part.get('text') or '')
        if not named:
            continue
        lines = [line.strip() for line in TASK_LINE.findall(_writing_section(part['text'])) if genres_in(line)]
        found = {g for line in lines for g in genres_in(line)}
        if len(found) == 1:
            return dict(genre=found.pop(), sentence='；'.join(lines[:2])[:200], image=None, source=f'学生发来的文件《{named[1]}》')
    return None


def stated_genres(answer):
    """Genres the answer says the task asks for."""
    return {g for m in GENRE_CLAIM.finditer(answer or '') for g in genres_in(m[1] or m[2])}


def clarify_score_range(kind, body):
    """Keep the teacher's estimate; name both course bands when that range crosses their boundary."""
    width = {'应用文': 3, '读后续写': 5}.get(kind)
    if not width:
        return body
    def clarify(match):
        lo, hi = int(match['lo']), int(match['hi'])
        if not (1 <= lo <= hi <= width * 5):
            return match[0]
        lower, upper = (lo - 1) // width, (hi - 1) // width
        names = '一二三四五'
        if upper != lower + 1 or match['band'] not in (names[lower], names[upper]):
            return match[0]
        return match['range'] + '，跨第' + names[lower] + '档和第' + names[upper] + '档'
    return re.sub(r'(?<![\d.])(?P<range>(?P<lo>\d{1,2})\s*(?:到|至|[-–—～~])\s*(?P<hi>\d{1,2})\s*分)'
                  r'(?:左右)?[，, ]*(?:属于|处于|落在|算是|是)第(?P<band>[一二三四五])档(?:偏[上下])?'
                  r'(?=[，。；,;.!！\s]|$)', clarify, body)


def genre_note(fact, wrong=None):
    if not fact:
        return ''
    where = f'图{fact["image"]} 印刷文字识别，可能有错字' if fact.get('image') else fact.get('source') or '学生发来的文字'
    note = (f'\n\n【题面里的写作任务（{where}）】{fact["sentence"]}\n'
            f'这篇要求的文体是「{fact["genre"]}」：审文体、评分和范文都按这个文体，不要换成别的文体。')
    if wrong:
        note += f'\n【文体核对】上一次讲解把文体说成了「{wrong}」，和题面不符。这次按「{fact["genre"]}」重讲。'
    return note


def unit_instructions(task, part):
    index, total = part
    return (f'学生本次提问：{task.get("focus") or ""}\n本次共 {total} 部分，现在只写第 {index} 部分。'
            + ('开头称呼同学。' if index == 1 else '开头点明接下来讲哪一篇。')
            + '完整范文用独立两行【范文开始】、【范文结束】包住全文；最后单列【汇总】。')


def unit_content(question, task, instructions, side):
    from .writing_materials import writing_guidance
    u = task['unit']
    pics = {p['image_number']: p for p in question['image_catalog']}
    # Previously saved pending plans can predate the source check. A wrong recipient
    # signals that the other essay on that same photo may have been misidentified too.
    page_units = [x for x in (question.get('context_plan') or {}).get('writing_units', [])
                  if any(n in task['images'] for n, _ in x.get('draft') or [])]
    conflict = _salutation_conflict(page_units or [u], pics.values())
    fields = ('prompt','draft') if conflict else ('label','prompt','draft','first','last')
    bounds = json.dumps({k:u.get(k) for k in fields}, ensure_ascii=False)
    if conflict:
        bounds += '\n本页旧清点与照片中的称呼有冲突。请按指定区域、实际文体和原文重新辨认并批改。'
    if task.get('salutation_fix'):
        bounds += '\n【原题称呼核对】' + task['salutation_fix']
    guidance = ('只评以下单元，图号、位置和首尾词限定范围，勿评同页其他习作。照抄原错；批注不是学生原文。'
                '只有题面时按要求指导。读不清的原词写 [?]。')
    if u.get('draft'):
        guidance += ('答题纸上先按字形逐段区分印刷引句和手写正文，一行内也可能换笔。'
                     '清点的首尾词只用来找位置。给定的标题、引句、续写两段首句照原图保留；'
                     '从每段手写起笔处评改。分别说明可见的首句和故事原文，缺完整要求时只评有依据的内容，不估总分。')
    draft_text = '\n'.join(pics[n].get('text') or '' for n, _ in u.get('draft') or [] if n in pics)
    note = writing_guidance(task.get('type'), bool(u.get('draft')), draft_text)
    if u.get('planning_notes'):
        note += ('\n题面上的' + '、'.join(u['planning_notes']) + '是本篇构思笔记。以习作区域的最终正文为准逐段批改，只给这篇一份反馈。')
    if evidence := u.get('paragraph_evidence'):
        page = u['draft'][0][0]
        note += (f'\n本次以图{page}的手写全文为一篇续写批改。题面页另附一段短稿，两张原图均随本任务提供。'
                 f'全文第一段开头可定位到“{evidence["first"]}”；第二段从“{evidence["second"]}”起，'
                 f'后面另有手写正文“{evidence["after_second"]}…”。两段合在一次批改中，逐段对照原图。')
    previous = (u.get('paired_from') or {}).get('delivered')
    if previous:
        note += ('\n本次补齐了上一轮批改所缺的材料。结合学生原话和实际已发段落续答；如先前误称学生没发原文或习作，'
                 '说明现在已找到并更正。重点解释补看原文后才能判断或需要改正的内容。已讲对的语言问题不重复。'
                 '\n【上次学生原话】\n' + previous['request'] + '\n【上次此篇已送达的讲解】\n' + previous['body'])
        if previous.get('teacher'):
            note += '\n【老师已人工补充给这位学生】\n' + previous['teacher'] + '\n接着老师已说明的内容作答，不再重复承诺或要求补发。'
    prompt_images = {int(p[0]) for p in u.get('prompt') or [] if isinstance(p, (list, tuple)) and p and str(p[0]).isdigit()}
    from .search import task_references
    originals = list({r['image']: r for r in reversed(task_references(question, task))
                      if r.get('image') in prompt_images and r.get('text')}.values())   # one per photo (the first found)
    if originals:
        # Found by Zuoyebang for this unit's prompt photo: the printed prompt in clean text.
        bounds += ('\n\n【作业帮找到的原题题面（印刷原文，只用来核对题目要求和原文；学生习作以照片为准）】\n'
                   + '\n\n'.join(f'图{r["image"]}：{r["text"]}' for r in originals))
    bounds += genre_note(prompt_task(question, task), task.get('genre_fix'))
    content = [{'type':'text', 'text':guidance}]
    manuscript_pages = {n for n, _ in u.get('draft') or []}
    for n in task['images']:
        # On a separate manuscript sheet, transcribed handwriting can invent a spelling error.
        # Keep the original pixels (including printed starters), and OCR for the source pages.
        page_prompts = [where for page, where in u.get('prompt') or [] if page == n]
        only_heading = all(re.search(r'题头|标题|段首|段落开头|印刷开头|两段开头', where)
                           and not re.search(r'原文|源文|要求|故事背景', where) for where in page_prompts)
        separate_manuscript = n in manuscript_pages and only_heading and (not prompt_images or bool(prompt_images - manuscript_pages))
        hint = ('\n习作原图，逐字核实最终保留的手写正文；难辨的字母不列为拼写错误。'
                if separate_manuscript else _page_hint(pics[n], task.get('type')))
        content.extend([{'type':'text','text':f'图{n}' + hint},
                        encode_image(pics[n]['image_path'], side)])
    for page, regions in task.get('separate_prompt_regions', {}).items():
        locations = '；'.join(f'{region}：{label}' for label, region in regions)
        caption = f'图{page}另有独立题面（{locations}）。这些区域与当前手稿尚未配对，勿据此判偏题、估分或编写范文。'
        content.append({'type':'text', 'text':caption})
        if page not in task['images']:
            try:
                content.append(encode_image(pics[page]['image_path'], side))
            except (OSError, ValueError, TypeError) as exc:
                logging.getLogger('autopilot').warning('独立作文题面图%s无法附原图，保留已清点的位置并继续批改手稿（%s）',
                                                       page, type(exc).__name__)
                content.append({'type':'text', 'text':'这张独立题面只附了清点记录。'})
    if task.get('separate_prompt_regions'):
        note += '本篇只评手稿中可见的内容。系统会另外说明独立题面的位置，无需请学生重拍这些题面。'
    content.append({'type':'text', 'text':'\n'.join(filter(None, (instructions, note, bounds)))})
    return content


def pending_from_history(store, row, question):
    from datetime import datetime, timedelta
    text = words(question)
    if any(source_photo(p) for p in current_photos(question)) or not re.search('续写|应用文|另一篇|作文', text):
        return []
    since = (datetime.now().astimezone() - timedelta(hours=24)).isoformat(timespec='seconds')
    prior = store.all("SELECT id, context_plan FROM questions WHERE group_name=? AND student=? AND id<? "
                      "AND status='SENT' AND created_at>=? ORDER BY id DESC",
                      (row['group_name'], row['student'], row['id'], since))
    for record in prior:
        ctx = json.loads(record['context_plan'] or '{}')
        originals = [u for u in ctx.get('writing_units', []) if u['origin'] == record['id']]
        if not originals:
            continue
        named = [kind for kind in KINDS if kind.replace('读后续写','续写') in text]
        units = [dict(u) for u in originals if u['status'] == 'pending' and (not named or u['kind'] in named)]
        for u in units:
            u.pop('delivery_end', None)
        return units
    return []


_COMMON = set('the and but she her his him they them their you your this that with from what when where then '
              'there here have has had was were will would could should said says yes not one two first last next '
              'monday tuesday wednesday thursday friday saturday sunday january february march april may june july '
              'august september october november december english chinese para paragraph dear yours sincerely mr mrs '
              'miss ms dad mum mom papa mama'.split())


def story_names(text):
    """Names in a story ("Lily", "Miracle"): capitalised in the text and never written in lower case.

    OCR breaks lines without punctuation, so "Help" or "Come" also start lines;
    those words occur in lower case elsewhere in the story and are left out.
    """
    lower = set(re.findall(r'(?<![A-Za-z])[a-z]{2,}(?![A-Za-z])', text or ''))
    seen = {}
    for word in re.findall(r'(?<![A-Za-z])([A-Z][a-z]{2,})(?![A-Za-z])', text or ''):
        key = word.lower()
        if key not in lower and key not in _COMMON:
            seen[key] = seen.get(key, 0) + 1
    # The story's people and pets recur; a word that only starts one sentence
    # ("Luckily", "After") does not, and an essay may use it too.
    return {k for k, n in seen.items() if n >= 2}


def _uses_names(names, text):
    """How many of the names the essay uses; handwriting OCR slips one letter ("Mirade" for Miracle)."""
    from difflib import SequenceMatcher
    tokens = set(re.findall(r'[a-z]{3,}', (text or '').lower()))
    return sum(1 for n in names if n in tokens or any(abs(len(t) - len(n)) <= 1 and
                                                      SequenceMatcher(None, n, t).ratio() >= 0.8 for t in tokens))


OPENER_WORDS = 7


def copied_runs(prompt_text, essay_text, size=OPENER_WORDS):
    """Separate runs of `size` words of the essay that stand word for word in the prompt.

    A 读后续写 prompt prints the openers of both paragraphs, and the student
    copies them in ("Her idea energized the whole class instantly." / "Holding
    the first "Dirt Diaries", Julia felt a deep sense of achievement."). Words
    only, so OCR's punctuation and line breaks do not matter.
    """
    prompt = f" {' '.join(re.findall(r'[a-z]+', (prompt_text or '').lower()))} "
    essay = re.findall(r'[a-z]+', (essay_text or '').lower())
    runs, i = 0, 0
    while i + size <= len(essay):
        if f" {' '.join(essay[i:i + size])} " in prompt:
            runs += 1
            i += size
        else:
            i += 1
    return runs


def same_essay(kind, prompt_text, essay_text, settings):
    """Was this essay written for this prompt? True, False, or None (cannot tell: not paired).

    Checks stacked (user, 11-20: add checks, do not loosen or tighten a match score):
    - the caller already requires the same kind, the same student, the last 24
      hours, and an earlier unit holding only the other half;
    - a 读后续写 continues its story, so an essay that uses none of the story's
      recurring names is not its continuation;
    - a 读后续写 that has both printed paragraph openers in it word for word
      (two separate runs of 7 words) was written for this prompt: settled without
      the local model. 11-23 #125: the prompt was a whole exam page, the model
      only sees its first 1500 characters (语法填空 and the 应用文 task, the openers
      came after 2400) and said no, so the 续写 was never marked;
    - otherwise the local model reads both and says whether the essay was written
      for the prompt (an 应用文 prompt is mostly Chinese: nothing simpler can tell).
    Without the local model nothing else is paired. Shared ordinary words do not
    count: two unrelated continuations shared 12 (back, door, found…).
    """
    if not (prompt_text or '').strip() or not (essay_text or '').strip():
        return None
    if kind == '读后续写':
        from .writing_followup import located_starter
        if located_starter(prompt_text, essay_text):
            return True
        names = story_names(prompt_text)
        if names and not _uses_names(names, essay_text):
            return False
        if copied_runs(prompt_text, essay_text) >= 2:
            return True
    if kind == '应用文':
        from .writing_followup import application_topic, printed_title
        from .writing_materials import shared_sections
        spans = shared_sections(prompt_text)
        section = prompt_text[slice(*spans[kind])] if kind in spans else prompt_text
        if application_topic(section, essay_text) or printed_title(section, essay_text):
            return True
    if settings is None or not getattr(settings, 'local_intent_enabled', False):
        return None
    try:
        from .local_intent import same_essay as ask
        return ask(prompt_text, essay_text, settings)
    except Exception:
        return None


# A page printing the task: 应用文 starts "假定你是…", a 续写 asks to continue from
# "所给段落开头语". The answer sheet a student writes on carries neither.
PROMPT_MARK = {'应用文': re.compile(r'假定你是|假设你是|假如你是'), '读后续写': re.compile(r'段落开头语|续写两段')}
CATALOG_PAGES = 8      # newest marked pages asked about, to bound the local model's time


def prompt_in_catalog(unit, catalog, essay_text, settings):
    """The newest photo of the last 24 hours that prints this essay's task and same_essay() confirms, or None."""
    mark = PROMPT_MARK.get(unit['kind'])
    own = {mid for mid, _ in unit.get('source_draft') or []}
    if mark is None or not essay_text.strip():
        return None
    pages = [p for p in reversed(catalog) if p.get('id') not in own and mark.search(p.get('text') or '')]
    matches = [p for p in pages[:CATALOG_PAGES] if source_photo(p) and same_essay(unit['kind'], p.get('text') or '', essay_text, settings)]
    return matches[0] if len(matches) == 1 else None


def pair_across(store, row, question, units, settings=None):
    """A prompt sent on its own goes with the essay sent earlier without one, and the other way round.

    11-20 #56/#57: the 读后续写 essay came in one batch, its story ("这是原题") in
    the next; the second was planned as a prompt with no essay and the student
    was asked to send the essay again. Here, for a unit with only one half: the
    same student's latest unit of the same kind from the last 24 hours that has
    only the other half and that same_essay() confirms. The paired unit is
    answered again here as a whole, with its prompt.
    Returns the units with the pairs filled in (source_* message IDs).

    An essay still without its prompt then looks through the student's photos of
    the last 24 hours (the image catalog) for a page printing that kind's task,
    with the same checks: the prompt may have come with a question that was not
    about writing (a 语法填空 on the same exam page) and is in no unit. Without
    this the answer tells the student the prompt was never sent (11-23 #124:
    "这次你只发了续写，没发阅读原文"; 11-20 #57: "请补发要批改的习作正文").
    """
    from .writing_followup import delivered_essay, draft_page, recent_questions, saved_units
    halves = [u for u in units if bool(u.get('source_prompt')) != bool(u.get('source_draft'))]
    if not halves:
        return units
    recent = recent_questions(store, row)
    owners = {row['id'], *(q['id'] for q in recent)}
    catalog = [p for p in question.get('image_catalog') or [] if p.get('question_id') in owners]
    earlier = [u for q in recent if q['status'] in ('SENT','SENDING','ANSWERED','HUMAN','SKIPPED') for u in saved_units(q)]

    def text_of(refs):
        ids = [mid for mid, _ in refs or []]
        if not ids:
            return ''
        rows = store.all('SELECT m.id,m.text FROM messages m JOIN questions q ON q.id=m.question_id '
                         'WHERE q.group_name=? AND q.student=? AND q.id<=? AND m.id IN (%s)' % ','.join('?' * len(ids)),
                         (row['group_name'], row['student'], row['id'], *ids))
        values = {m['id']: m['text'] or '' for m in rows}
        return ' '.join(values[mid] for mid in ids) if all(mid in values for mid in ids) else ''

    taken = set()
    out = []
    for u in units:
        if u not in halves:
            out.append(u)
            continue
        have, need = ('source_prompt', 'source_draft') if u.get('source_prompt') else ('source_draft', 'source_prompt')
        matches = {}
        for e in earlier:                 # newest question first
            key = json.dumps(e.get(need), sort_keys=True)
            if e['kind'] != u['kind'] or not e.get(need) or e.get(have) or key in taken:
                continue
            prompt, essay = (text_of(u[have]), text_of(e[need])) if have == 'source_prompt' else (text_of(e[need]), text_of(u[have]))
            if same_essay(u['kind'], prompt, essay, settings):
                matches.setdefault(key, e)
        if len(matches) > 1:
            out.append(u)
            continue
        found = next(iter(matches.values()), None)
        if found is None:
            if need == 'source_prompt':
                page = prompt_in_catalog(u, catalog, text_of(u[have]), settings)
            else:
                owned = {mid for mid, _ in u[have]}
                prompt = text_of(u[have])
                pages = [p for p in reversed(catalog) if p['id'] not in owned and
                         not any(p['id'] == n for e in earlier if e['kind'] == u['kind'] for n,_ in e.get('source_draft') or [])]
                candidates = [p for p in pages[:CATALOG_PAGES] if draft_page(u['kind'], prompt, p, settings)]
                page = candidates[0] if len(candidates) == 1 else None
            if page is not None:
                where = '题面' if need == 'source_prompt' else '习作正文'
                paired = dict(u, status='pending', **{need: [[page['id'], f'原照片里与本题对应的{u["kind"]}{where}']]})
                paired['paired_from'] = dict(question=page.get('question_id'), photo=page['id'])
                out.append(paired)
                continue
        if found is None:
            out.append(u)
            continue
        e = found
        taken.add(json.dumps(e.get(need), sort_keys=True))
        paired = dict(u, status='pending')
        paired[need] = [list(x) for x in e[need]]
        if need == 'source_draft':
            paired['first'], paired['last'] = e.get('first'), e.get('last')
        labels = [x for x in (u.get('label'), e.get('label')) if x and '未标题' not in x]
        paired['label'] = labels[0] if labels else (u.get('label') or e.get('label'))
        paired['paired_from'] = dict(question=e.get('origin'), unit=e.get('unit'))
        delivered = delivered_essay(store, row, e)
        if delivered:
            paired['paired_from']['delivered'] = delivered
        out.append(paired)
    return out




def supplementary_tasks(question, tasks, units):
    """A recovered/supplied prompt for an already delivered essay doesn't ask the other exercises on that photo."""
    supplied = {n for u in units if (u.get('paired_from') or {}).get('delivered') for n, _ in u['prompt']}
    if not supplied:
        return tasks
    text = words(question).strip()
    if text:
        if not re.fullmatch(r'(?:老师[，,：: ]*)?(?:(?:这|那)(?:个|张)?(?:是|就是)|补发|补充|补上)?'
                            r'(?:刚才|刚刚|之前|前面)?(?:那[道篇张])?(?:作文|续写|应用文)?的?'
                            r'(?:原题|原文|题面|题目)(?:照片|图片)?[。！!，, ]*', text):
            return tasks
    elif any(p.get('role') != 'context' for p in question['parts'] if p['kind'] == 'image'):
        return tasks
    return [t for t in tasks if not t.get('images') or not set(t['images']).issubset(supplied)]


def rebind(store, row, payload, units):
    # The inventory references stable message IDs. Rebuild this question's numbering.
    catalog = payload['image_catalog']
    by_id = {p['id']: p for p in catalog}
    for u in units:
        for field in ('prompt', 'draft'):
            rebound = []
            for mid, where in u['source_' + field]:
                if mid not in by_id:
                    pic = store.one("SELECT m.id,m.question_id,m.kind,m.text,m.image_path FROM messages m "
                                    "JOIN questions q ON q.id=m.question_id WHERE m.id=? AND m.kind='image' "
                                    "AND q.group_name=? AND q.student=? AND q.id<=?",
                                    (mid, row['group_name'], row['student'], row['id']))
                    if not pic:
                        raise ValueError('原作文图片归属未确认')
                    pic['image_number'] = len(catalog) + 1
                    catalog.append(pic)
                    by_id[mid] = pic
                rebound.append([by_id[mid]['image_number'], where])
            u[field] = rebound


def confirm_units(store, row, done):
    """Called inside the segment confirmation transaction; mirrored origins update together."""
    ctx = json.loads(row.get('context_plan') or '{}')
    changed = False
    for u in ctx.get('writing_units', []):
        if u['status'] != 'pending' or not 0 < (u.get('delivery_end') or 0) <= done:
            continue
        u['status'] = 'answered'
        changed = True
        if u['origin'] == row['id']:
            continue
        prior = store.one('SELECT context_plan FROM questions WHERE id=? AND group_name=? AND student=?',
                          (u['origin'], row['group_name'], row['student']))
        if prior:
            parent = json.loads(prior['context_plan'] or '{}')
            for old in parent.get('writing_units', []):
                if (old['origin'],old['unit'],old['source_draft']) == (u['origin'],u['unit'],u['source_draft']):
                    old['status'] = 'answered'
            store.run('UPDATE questions SET context_plan=? WHERE id=?', (json.dumps(parent, ensure_ascii=False), u['origin']))
    if changed:
        store.run('UPDATE questions SET context_plan=? WHERE id=?', (json.dumps(ctx, ensure_ascii=False), row['id']))
