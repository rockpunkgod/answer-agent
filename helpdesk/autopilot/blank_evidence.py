"""Extract local grammar-blank evidence without using the proposed answer."""
import re
import json
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

NUMBER = re.compile(r'(?<![A-Za-z0-9])(\d{1,3})(?![A-Za-z0-9])')
WORD = r"[A-Za-z]+(?:['’-][A-Za-z]+)*"
HINT = re.compile(r'^\s*[._．:：]*\s*[（(]\s*(' + WORD + r')\s*[)）]')
LEFT = re.compile(r'(' + WORD + r'(?:[ \t\n,]+' + WORD + r'){0,6})[ \t_]*$')
RIGHT = re.compile(r'^[ \t_]*(' + WORD + r'(?:[ \t\n,]+' + WORD + r'){0,6})')
WORKSHEET = re.compile(r'(?m)^[ \t]*[（(][一二三四五六七八九十百\d]+[)）][^\n]{0,65}?语法填空')


def _article(text, material):
    """Each printed worksheet starts numbering again, even on the same photo."""
    headers = list(WORKSHEET.finditer(text))
    if not headers:
        return text
    starts = [0, *(m.start() for m in headers), len(text)]
    chunks = [text[a:b] for a, b in zip(starts, starts[1:]) if len(re.findall(WORD, text[a:b])) >= 5]
    if len(chunks) <= 1:
        return ''.join(chunks)
    terms = set(re.findall(r'[a-z]{4,}|[\u4e00-\u9fff]{2,}', material.lower())) - {
        'with', 'what', 'that', 'which', 'this', 'from', 'their', 'they', 'them', 'were', 'there',
        'have', 'into', 'grammar', 'paragraph', 'passage', '语法填空'}
    hits = [part for part in chunks if any(term in part.lower() and
            sum(term in c.lower() for c in chunks) == 1 for term in terms)]
    return hits[0] if len(hits) == 1 else ''


def _page_evidence(text, wanted):
    marks = list(NUMBER.finditer(text))
    explicit = [bool(HINT.match(text[m.end():]) or re.search(r'_+\s*$', text[:m.start()])
                     or re.match(r'\s*_+', text[m.end():])) for m in marks]
    for i, mark in enumerate(marks):
        n = mark[1]
        if n not in wanted:
            continue
        start, end = mark.span()
        if not explicit[i]:
            # Plain digits can be a year, a quantity or an answer-list number.
            # Require an adjacent numbered blank with a printed hint/underline.
            neighbours = [j for j in (i - 1, i + 1) if 0 <= j < len(marks)]
            if not any(explicit[j] and int(marks[j][1]) - int(n) == j - i
                       and abs(marks[j].start() - start) <= 360 for j in neighbours):
                continue
        left_edge = max(0, start - 110, marks[i - 1].end() if i else 0)
        right_edge = min(len(text), end + 110, marks[i + 1].start() if i + 1 < len(marks) else len(text))
        left, right = text[left_edge:start], text[end:right_edge]
        hint = HINT.match(right)
        if hint:
            right = right[hint.end():]
        if re.match(r'^[.．、)）]\s*(?:What|How|Which|Why|When|Where)\b', right, re.I):
            continue
        before, after = LEFT.search(left), RIGHT.match(right)
        if not after or (not before and not re.search(r'[.!?。]\s*_*\s*$', left) and left.strip(' _\t\r\n')):
            continue
        before = ' '.join(before[1].split()) if before else ''
        after = ' '.join(after[1].split())
        if len(re.findall(WORD, before + ' ' + after)) < 4 or len(before + after) < 19:
            continue
        yield n, dict(before=before, after=after, hint=hint[1] if hint else '')


def _overlaps(a, b):
    """Require local agreement at both edges where both readings have words."""
    for side in ('before', 'after'):
        first, other = (re.findall(WORD, item[side].lower()) for item in (a, b))
        if bool(first) != bool(other):
            return False
        if side == 'before':
            first.reverse()
            other.reverse()
        common = min(3, len(first), len(other))
        if first[:common] != other[:common]:
            return False
    return not (a['hint'] and b['hint'] and a['hint'].lower() != b['hint'].lower())


@lru_cache(maxsize=1)
def _transcripts():
    from .config import bundle_dir
    return {item['photo']: item for item in json.loads((bundle_dir() / 'grammar_transcripts.json').read_text(encoding='utf-8'))}


def unique_reviewed_blank(pages, number):
    """Bind an explicit follow-up only when every original has an audited inventory of visible numbers."""
    from .checked_papers import fingerprint
    matches = {}
    for page in pages:
        digest = fingerprint(page)
        sheet = _transcripts().get(digest, {})
        inventory = sheet.get('visible_numbers')
        if inventory is None:
            return None
        if number not in inventory:
            continue
        if inventory.count(number) != 1 or str(number) not in sheet['blanks'] or sheet.get('kind', '语法填空') != '语法填空':
            return None
        matches.setdefault(digest, (page['image_number'], sheet['identifiers'][0]))
    if len(matches) == 1:
        return next(iter(matches.values()))
    return None


def reference_blank(anchor, passage):
    """Compare the printed gap at the same words in two editions, independent of numbering and answers."""
    if not anchor.get('verified') or not passage:
        return ''
    def words(text):
        return [w.casefold().replace('’', "'") for w in re.findall(WORD, text)]
    left, right = words(anchor['before'])[-5:], words(anchor['after'])[:5]
    if min(len(left), len(right)) < 3:
        return ''
    tokens = list(re.finditer(WORD, passage))
    values = [m[0].casefold().replace('’', "'") for m in tokens]
    gaps = []
    for i in range(len(left), len(tokens)):
        if values[i-len(left):i] != left:
            continue
        for j in range(i, min(i+6, len(tokens))):
            if values[j:j+len(right)] == right:
                gaps.append(passage[tokens[i-1].end():tokens[j].start()].strip())
    if len(gaps) != 1:
        return ''
    gap = gaps[0]
    blank = re.fullmatch(r'(?:\d{1,3}\s*[.)．、]?\s*)?_{2,}\s*(?:[（(]\s*(' + WORD + r')\s*[)）])?', gap)
    if blank:
        return 'same' if (blank[1] or '').casefold() == (anchor.get('hint') or '').casefold() else 'different'
    return 'filled' if re.fullmatch(WORD + r'(?:\s+' + WORD + r'){0,3}', gap) else ''


def _printed_blanks(catalog, selected, wanted, material, kind='语法填空'):
    from .semantic_review import _photo_digest
    found = defaultdict(list)
    for page in catalog or ():
        number = page.get('image_number')
        if number not in selected or not page.get('image_path'):
            continue
        path = Path(page['image_path'])
        try:
            stat = path.stat()
            sheet = _transcripts().get(_photo_digest(str(path), stat.st_size, stat.st_mtime_ns))
        except OSError:
            continue
        if not sheet or sheet.get('kind', '语法填空') != kind:
            continue
        if (sheet.get('mixed') or len(selected) > 1) and not any(
                name.casefold() in material.casefold() for name in sheet['identifiers']):
            continue
        for n, (before, after, hint) in sheet['blanks'].items():
            if not wanted or n in wanted:
                found[n].append(dict(image=number, photo=sheet['photo'], before=before, after=after, hint=hint, verified=True,
                                     context=sheet.get('context', ''),
                                     structure_note=sheet.get('structure_notes', {}).get(n, '')))
    return {n: items[0] for n, items in found.items() if all(
        (item['before'], item['after'], item['hint']) == (items[0]['before'], items[0]['after'], items[0]['hint'])
        for item in items)}


def grammar_blank_evidence(catalog, cleaned, images, numbers, material=''):
    """Return the OCR text beside each uniquely located target on the selected photos.

    Treat the returned words as OCR, including any spelling slips. Missing keys
    mean the text could not independently locate a blank. Never interpolate
    numbers, fill in a word, or choose a reading by the model's proposed answer.
    """
    selected = set(images or ())
    if isinstance(numbers, (str, int)):
        numbers = [numbers]
    wanted = {str(n) for n in numbers or () if str(n).isdigit()}
    if not selected:
        return {}
    verified = _printed_blanks(catalog, selected, wanted, material or '')
    if not wanted:
        return verified
    hits = defaultdict(list)
    seen = set()
    sources = [(p.get('image_number'), p.get('text')) for p in catalog or ()]
    sources.extend((p.get('image'), p.get('text')) for p in cleaned or ())
    for image, text in sources:
        if image not in selected or not text or (image, text) in seen:
            continue
        seen.add((image, text))
        for n, item in _page_evidence(_article(text, material), wanted):
            hits[n].append(dict(item, image=image, source=len(seen)))
    from_ocr = {n: dict(items[-1], corroborated=len({i['source'] for i in items}) > 1) for n, items in hits.items()
                if all(_overlaps(item, other) for i, item in enumerate(items) for other in items[i + 1:])}
    return {**from_ocr, **verified}


def spelling_task(task):
    return bool(task and task.get('type') in ('其他英语问题', '单词拼写', '语法填空') and
                re.search(r'单词拼写|词汇拼写|根据(?:汉语|中文)提示(?:写|填)', ' '.join(
                    str(task.get(k) or '') for k in ('type', 'material', 'focus'))))


def _compact_grid_numbers(text, kind):
    """Locate positively identified numbers in a named answer area; never fill holes in OCR numbering."""
    if not re.search(r'(?:答题|答案)区域内作答|超出黑色边框.{0,10}无效', text):
        return set()
    sections = re.split(r'(语法填空|单词拼写|词汇拼写|第[一二三四五六七八九十]+部分\s*写作)', text)
    numbers = set()
    for header, body in zip(sections[1::2], sections[2::2]):
        if header.replace('词汇拼写', '单词拼写') != kind:
            continue
        for line in body.splitlines():
            slots = list(re.finditer(r'(?<!\d)([1-9]\d{0,2})[.．]', line))
            run = []
            for i, slot in enumerate(slots):
                cell = line[slot.end():slots[i+1].start() if i+1 < len(slots) else len(line)].strip()
                n = int(slot[1])
                if not re.fullmatch(WORD + r'(?:\s+' + WORD + r'){0,2}', cell):
                    run = []
                    continue
                if run and n != run[-1] + 1:
                    run = []
                run.append(n)
                if len(run) >= 3:
                    numbers.update(run[-3:])
    return numbers


def answer_grid_numbers(page, kind):
    from .checked_papers import fingerprint
    span = _transcripts().get(fingerprint(page), {}).get('grids', {}).get(kind)
    numbers = set(range(span[0], span[1]+1)) if span else _compact_grid_numbers(page.get('text') or '', kind)
    return numbers, bool(span)


def answer_grid_note(pages, kind, requested, anchors):
    """Keep handwriting as evidence while identifying which blanks also have checked printed sentences."""
    notes, listed = [], set()
    for page in pages:
        numbers, verified = answer_grid_numbers(page, kind)
        numbers = numbers & requested if requested else numbers
        if numbers:
            listed.update(numbers)
            origin = '已核原图答题栏' if verified else '按卷面填写说明及连续编号识别的答题栏'
            notes.append(f'图片{page["image_number"]}（{origin}）第' + '、'.join(map(str, sorted(numbers))) + '题。')
    if not notes:
        return ''
    confirmed = {int(n) for n, anchor in anchors.items() if str(n).isdigit() and anchor.get('verified')}
    notes.append('这些栏位用于记录作答和批改。栏内词只作为卷面填写记录，须与印刷原句、原题答案分别使用。')
    if confirmed & listed:
        notes.append('已从题页逐字核到印刷原句的题号：' + '、'.join(map(str, sorted(confirmed & listed))) + '。')
    if listed - confirmed:
        notes.append('仍需从其他题面材料核实原句的题号：' + '、'.join(map(str, sorted(listed - confirmed))) +
                     '。请核对所问句及提示词，能定位的照常讲；缺少决定性文字的只说明缺哪一题哪句话。')
    return '\n【对应题号的材料来源】\n' + '\n'.join(notes)


def spelling_blank_evidence(payload, task):
    """Read numbered spelling sentences independently of the student's handwritten or generated fill."""
    from .common import question_numbers
    selected = set(task.get('images') or ())
    wanted = {str(n) for n in question_numbers(re.split(r'[（(]', task.get('targets') or '', maxsplit=1)[0])}
    catalog = payload.get('image_catalog') or []
    verified = _printed_blanks(catalog, selected, wanted, task.get('material') or '', kind='单词拼写')
    layers = [(p.get('image_number'), p.get('text')) for p in catalog]
    layers += [(p.get('image'), p.get('text')) for p in payload.get('cleaned_images') or []]
    hits = defaultdict(list)
    for image, text in layers:
        if image not in selected or not text:
            continue
        rows = re.split(r'(?m)^[ \t]*(\d{1,3})[.．、]\s*', text)
        for n, row in zip(rows[1::2], rows[2::2]):
            if wanted and n not in wanted:
                continue
            row = re.split(r'第[一二三四五六七八九十]+部分|第[一二三四五六七八九十]+节', row, maxsplit=1)[0]
            blanks = list(re.finditer(r'[_＿]{2,}\s*[（(]\s*([\u4e00-\u9fff]{1,10})\s*[)）]', row))
            if len(blanks) != 1:
                continue
            mark = blanks[0]
            before = ' '.join(row[:mark.start()].split())
            after = ' '.join(re.split(r'(?<=[.!?])\s', row[mark.end():], maxsplit=1)[0].split())
            if len(before) + len(after) > 550 or len(re.findall(WORD, before + ' ' + after)) < 4:
                continue
            hits[n].append(dict(image=image, before=before, after=after, hint=mark[1]))
    result = {}
    for n, items in hits.items():
        if all(item['image'] == items[0]['image'] and _overlaps(item, items[0]) for item in items):
            result[n] = items[-1]
    for n, anchor in verified.items():
        if any(item['image'] != anchor['image'] and not _overlaps(item, anchor) for item in hits[n]):
            result.pop(n, None)
        else:
            result[n] = anchor
    return result


def blank_sentence(n, item):
    before = item['before'].replace('___', '〔另一空〕')
    after = item['after'].replace('___', '〔另一空〕')
    return f'{before} 〔第{n}空〕 {after}'


def reviewed_explanation(n, anchor):
    """Use a human-reviewed explanation only for this exact original and slot."""
    if not anchor.get('verified'):
        return None
    sheet = _transcripts().get(anchor.get('photo'), {})
    if sheet.get('blanks', {}).get(n) != [anchor['before'], anchor['after'], anchor['hint']]:
        return None
    return sheet.get('reviewed_explanations', {}).get(n)

# A section must name its own blank before any quotation counts as a claim.
SECTION = re.compile(r'^[\s*#【（(]*(?:先看|再看|接着看|最后看|来看|回到)?\s*第?\s*'
                     r'(\d{1,3})(?=空|题|[、，。.,:：)）\s]|看|先|这里)')
QUOTE = re.compile(r'空([前后])(?:的(?:原文|原句|词组))?(?:是|为|紧跟着?的是|紧接着?的是)'
                   r'\s*[:：]?\s*["“‘「]?(' + WORD + r'(?:[ \t]+' + WORD + r'){0,15})')
COMMON = frozenset('that this these those have having been were will would could should must with '
                   'into onto from than their them they your there when which where what only more also'.split())


def _phrase_here(phrase, excerpt):
    """Find multiple distinctive words of a short quotation in their printed order."""
    def terms(s):
        return [w.lower() for w in re.findall(WORD, s) if len(w) >= 4 and w.lower() not in COMMON]

    def matches(a, b):
        short, long = sorted((a, b), key=len)
        return a == b or (len(short) >= 4 and long.startswith(short) and len(short) * 3 >= len(long) * 2)

    claim, printed = terms(phrase), terms(excerpt)
    if len(set(claim)) < 2 or len(printed) < 2:
        return False
    for pos, word in enumerate(printed):
        if not matches(claim[0], word):
            continue
        count, length, last = 1, len(word), pos
        for target in claim[1:]:
            hit = next((j for j in range(last + 1, min(last + 4, len(printed))) if matches(target, printed[j])), None)
            if hit is None:
                break
            count, length, last = count + 1, length + min(len(target), len(printed[hit])), hit
        if count >= 2 and count * 3 >= len(claim) * 2 and length >= 10:
            return True
    return False


def grammar_quote_conflicts(body, anchors):
    """Report explicit nearby-word claims found beside a different printed blank.

    Ordinary explanations, vocabulary examples and shared single words do not
    identify a blank. Neighbouring blanks can share the same short sentence.
    """
    found = {}
    for paragraph in (body or '').splitlines():
        heading = SECTION.match(paragraph)
        if not heading:
            continue
        n = heading[1]
        for match in QUOTE.finditer(paragraph):
            prefix = paragraph[heading.end():match.start()]
            mentioned = re.findall(r'第?\s*(\d{1,3})\s*[空题]', prefix)
            if mentioned and mentioned[-1] != n:
                continue
            if re.search(r'(?:误以为|误认为|错以为|假设|不能说|有人说)(?:这个|这道题的)?\s*$', prefix):
                continue
            side = 'before' if match[1] == '前' else 'after'
            quote = match[2]
            if _phrase_here(quote, (anchors.get(n) or {}).get(side, '')):
                continue
            others = [k for k, item in anchors.items() if str(k).isdigit() and abs(int(k) - int(n)) > 1
                      and _phrase_here(quote, item.get(side, ''))]
            if len(others) == 1:
                found[n] = (f'第{n}空的讲解把“{quote}”作为空{match[1]}原文；'
                            f'这段文字出现在第{others[0]}空附近，需按原图核对所问空号。')
                break
    return found


def numbered_explanations(body):
    """Group paragraphs under their explicit blank numbers for isolated repair."""
    sections = defaultdict(list)
    current = None
    paragraphs = re.split(r'\n+|(?<=[。！？])(?=(?:第\s*\d+\s*[空题]|再答\d+))', body or '')
    for paragraph in paragraphs:
        heading = SECTION.match(paragraph) or re.match(r'^(?:再答|先讲|接着讲|最后讲)\s*第?\s*(\d{1,3})', paragraph)
        if not heading:
            # Some answers introduce the next item after one sentence about the method.
            heading = re.search(r'(?:^|[。！？]\s*)(?:先看|再看|然后是|再回头做有提示词的)\s*'
                                r'第?\s*(\d{1,3})(?=\s*(?:[。！，,：:]|空|题))', paragraph)
        if not heading:
            heading = re.search(r'第\s*(\d{1,3})\s*[空题][。！]?\s*$', paragraph)
        if heading:
            current = heading[1]
        if current and paragraph.strip():
            sections[current].append(paragraph)
    return {n: '\n\n'.join(parts) for n, parts in sections.items()}


def grammar_answer_conflicts(body, summary, anchors, unclear=()):
    """Compare each proposed fill to its own printed boundaries and hint."""
    from .segments import summary_items
    from .search import answer_fits
    answers = {n: words for n, _, words in summary_items(summary, grammar=True)}
    sections = numbered_explanations(body)
    notes = {}
    for n, item in anchors.items():
        answer = answers.get(n, '').lower()
        prose = sections.get(n, '')
        fills = [answer]
        for match in re.finditer(r'(?:填入|填)\s*[“"]?(' + WORD + r'(?:[ \t]+' + WORD + r'){0,3})', prose):
            if (not re.search(r'如果|若|不能|不应|不要|错填|原(?:本|来)|你(?:选|想)?|假如|为什么', prose[max(0, match.start()-6):match.start()])
                    and not re.match(r'[”"]?\s*(?:是错|不对|不正确|会重复|就会|会多|会把)', prose[match.end():])):
                fills.append(match[1].lower())
        right = item['after'].strip()
        first = re.match(WORD, right)
        hint = item['hint'].lower()
        for fill in fills:
            words = re.findall(WORD, fill)
            if (hint and len(words) >= 2 and first and words[-1] == first[0].lower()
                    and words[-1] in {'about', 'to', 'from', 'for', 'of', 'by', 'with', 'in', 'into', 'on', 'at'}
                    and any(w.startswith(hint[:max(3, len(hint)-1)]) for w in words[:-1])):
                notes[n] = f'第{n}空写成填 {fill}，但紧接横线的印刷文字已是 {right}，请区分空内填写和整句搭配。'
                break
        missing = n in unclear or (answer == '待定' and re.search(
            r'看不清|没(?:有)?(?:看清|拍全|读出|识别出来)|(?:整句|完整句子|原句|题面).{0,16}(?:没|缺)|再?拍清楚|补拍|重新拍', prose))
        if missing and (item.get('verified') or (item.get('corroborated') and hint)):
            notes[n] = f'第{n}空边界已在所选原图或两份 OCR 中定位，按已读到的上下文复核。'
        if not item.get('verified'):
            continue
        if (hint and answer in {hint, hint + 's'} and re.search(r'\bplenty$', item['before'], re.I)
                and re.fullmatch(r'(?:about|for|with|at|on|of)[.!?]', right, re.I)):
            notes[n] = f'第{n}空代入 {answer} 后是 plenty {answer} {right}，核对 plenty 后的修饰成分及句末介词。'
        claim = re.search(r'(?<!没有)(?<!不是)(?:提示词\s*(?:是|为)?|括号(?:里|中)?\s*(?:给(?:出)?(?:的是|的|了)?|是|为))'
                          r'\s*[:：]?\s*[“"（(]?(' + WORD + r')', prose)
        if (claim and claim[1].lower() != hint
                and not re.search(r'(?:如果|假设|假如|若|误以为|误读为|看错成|不要以为)[^。！？；，,]{0,12}$', prose[:claim.start()])
                and not re.match(r'[”"」]?\s*(?:的说法|这种说法)?(?:是错|不对|有误|不准确)', prose[claim.end():])):
            actual = f'印刷提示词是 {hint}' if hint else '横线处没有印刷括号提示词'
            notes[n] = f'第{n}空的讲解使用提示词 {claim[1]}，该题{actual}。'
        present = {hint, hint + 's', hint + 'es'}
        if hint.endswith('y'):
            present.add(hint[:-1] + 'ies')
        if (hint and answer in present
                and re.search(r'一般现在时|现在时第三人称', prose)
                and re.search(r'\bin (?:19|20)\d{2}[.!]', right, re.I)):
            notes[n] = f'第{n}空的原句末尾有明确年份：{right} 请核对该处自身的时间、主语与动词关系。'
        pair = re.search(r'\b([a-z]+) together with$', item['before'], re.I)
        if (pair and item.get('context') and hint in {'we', 'they', 'you', 'i'}
                and answer in {'we', 'us', 'ourselves', 'they', 'them', 'themselves', 'yourself', 'yourselves', 'myself'}
                and re.search(r'\b(?:two|both) ' + re.escape(pair[1]) + r's\b', item['context'], re.I)):
            notes[n] = f'第{n}空要对齐 {pair[1]} together with 前后并列的对象。结合本篇印刷原文：{item["context"]}'
        checked = reviewed_explanation(n, item)
        if checked and not checked.get('example'):
            conclusion = re.search(r'(?:^|[。！？\n])\s*第\s*' + re.escape(n) + r'\s*[空题]\s*(?:应(?:该)?|要)?填\s*'
                                   + r'(' + WORD + r'(?:[ \t]+' + WORD + r'){0,3})\s*(?=[。，,；\n]|$)', prose)
            if (conclusion and not answer_fits(conclusion[1], checked.get('answer_key') or checked['fill'], grammar=True)
                    and not re.match(r'[，,]\s*(?:是错|不对|不正确|不合适|会错|会把|就会)', prose[conclusion.end():])):
                notes[n] = f'第{n}空正文明确填写 {conclusion[1]}，与这处经原图复核的句子结构不符。'
        if checked and checked['fill'].lower() == 'where' and re.search(r'\bsituation$', item['before'], re.I):
            rejects = re.search(r'(?:^|[。！？\n])\s*(?:这里|本空|这(?:一)?空)?(?:不(?:能|可|该|应该)|不宜)\s*(?:填|用|选)\s*where\s*[。！]', prose, re.I)
            place_only = re.search(r'\bwhere\s*(?:只(?:能|可)(?:用于?|修饰|指(?:代)?)|必须(?:要)?(?:是|指(?:代)?))\s*(?:一个)?具体地点', prose, re.I)
            if rejects or (place_only and not re.search(r'并非|不是说|不能说|误以为|说法.{0,5}(?:错|不对)', prose)):
                notes[n] = f'第{n}空横线前是 situation，本句的关系副词可回指这种情形；不能以非具体地点排除 where。'
        if checked and n not in notes and answer and answer != '待定':
            if (not checked.get('example') and not answer_fits(answer, checked.get('answer_key') or checked['fill'], grammar=True)) or (
                    checked.get('example') and answer.endswith('ed') and not hint
                    and re.search(r'\b' + re.escape(answer) + r'\b', item['before'], re.I)):
                notes[n] = f'第{n}空的填写 {answer} 与这处经原图复核的句子结构不符，请按该空重查。'
    return notes
