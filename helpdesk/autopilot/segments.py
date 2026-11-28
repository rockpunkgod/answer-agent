"""Turn a model answer into chat-sized messages plus a summary kept for checking."""
import json
import re

SUMMARY_START = re.compile(r'(按原?题号汇总|按题号汇总|答案汇总|最后汇总|汇总一下|汇总如下)')
SENTENCE_END = re.compile(r'(?<=[。！？!?])(?![”’」』）)])')


MARKER = '【汇总】'
# A closing paragraph that is only "12 B，14 B" / "第12题选D，第14题选B。" style items.
ANSWER_LIST = re.compile(r'^[\s(（]*(?:第?\s*\d{1,3}\s*(?:空|题|小题)?\s*[是选填为:：.、\s]*'
                         r'(?:待定|(?:[A-G](?![A-Za-z])\s*[\.．]?\s*)?(?:[A-Za-z][A-Za-z\'’\-]*(?:\s+[A-Za-z][A-Za-z\'’\-]*){0,3})?)'
                         r'[\s，,；;。.、)）]*)+$')


def split_summary(text):
    """(body, summary). The closing per-question summary is not sent; it is the check item."""
    text = (text or '').strip()
    if MARKER in text:
        cut = text.rfind(MARKER)
        return text[:cut].rstrip(), text[cut + len(MARKER):].strip()
    if '\n' in text:
        head, last = text.rsplit('\n', 1)
        if ANSWER_LIST.match(last.strip()):
            return head.rstrip(), last.strip()
    matches = list(SUMMARY_START.finditer(text))
    if not matches:
        return text, ''
    start = matches[-1].start()
    # Only a closing summary counts: it must sit in the last stretch of the answer.
    if len(text) - start > max(400, len(text) // 3):
        return text, ''
    # Cut at the beginning of the sentence/paragraph that holds the summary.
    head = text[:start]
    boundary = max(head.rfind('\n'), head.rfind('。'), head.rfind('？'), head.rfind('！'))
    cut = boundary + 1 if boundary >= 0 else 0
    return text[:cut].rstrip(), text[cut:].strip()


UNCLEAR = re.compile(r'^\s*【看不清】\s*(.*)$', re.M)


def split_unclear(text):
    """(text without the 【看不清】 line, [blank numbers]).

    The model only marks which blanks could not be read; the request to the
    student is the fixed script from the settings, added by the program.
    """
    numbers = []
    for match in UNCLEAR.finditer(text or ''):
        numbers += [n for n in re.findall(r'\d{1,3}', match.group(1)) if n not in numbers]
    return UNCLEAR.sub('', text or '').strip(), numbers


def unclear_request(template, parts):
    """Format only the locations confirmed on original photos, keeping each with its number."""
    if not (template or '').strip():
        return ''
    descriptions, labels, answer_sheet = [], [], []
    for material, numbers, reasons, unit in parts:
        by_location = {}
        for number in numbers:
            if reasons.get(number):
                by_location.setdefault(reasons[number], []).append(number)
        for location, group in by_location.items():
            label = (f'《{material}》' if material else '') + '第' + '、'.join(sorted(set(group), key=int)) + unit
            if location == '只有答题卡':
                answer_sheet.append(label)
                continue
            if label + '的' + location not in descriptions:
                labels.append(label)
                descriptions.append(label + '的' + location)
    messages = []
    if descriptions:
        detail = '，'.join(descriptions)
        line = template.replace('{空号}', '、'.join(labels)).replace('{blanks}', '、'.join(labels))
        messages.append(line.replace('{看不清处}', detail).strip() if '{看不清处}' in line else detail + '。' + line.strip())
    if answer_sheet:
        messages.append('、'.join(dict.fromkeys(answer_sheet)) + '我看到答题卡上的答案了。能把有这几道原题的那一页发我一下吗？')
    return '\n\n'.join(messages)


_RETAKE = re.compile(r'^(?:(?:麻烦|请|你把|你再|你能|你可以|能不能|能把|能再|可以|方便的话|最好|把)[^，。！？；\n]{0,54})?'
                     r'(?:补拍|重拍|重新拍|再拍|拍清(?:楚|晰)|拍全|拍一下|拍一张|再发.{0,8}清晰|发.{0,6}清晰[的版])')


def without_retake_requests(text):
    """Only the original-photo check can append a retake. Keep explanations and model essays intact."""
    output = []
    in_essay = False
    for sentence in re.split(r'(?<=[。！？；\n])', text):
        if ESSAY_START in sentence:
            in_essay = True
        if in_essay:
            output.append(sentence)
            if ESSAY_END in sentence:
                in_essay = False
            continue
        clauses = sentence.split('，')
        kept = []
        removed = False
        for clause in clauses:
            words = clause.strip()
            if _RETAKE.match(words) and not re.search(r'(?:不用|无需|不必|不用再|不要|不需要).{0,8}拍', words):
                removed = True
            elif removed and (re.search(r'拍全|拍清楚|各带一句|选项一起带', words)
                              or re.match(r'最好|特别是每个空|收到后我|我.{0,10}(?:接着|再给你|就能)', words)):
                continue
            else:
                kept.append(clause)
        if not removed:
            output.append(sentence)
        elif kept:
            remaining = '，'.join(kept).rstrip()
            if remaining:
                output.append(remaining if remaining[-1] in '。！？；' else remaining + '。')
    return ''.join(output).strip()


def segments(text, limit=1500):
    """One message per natural paragraph. Only a paragraph longer than `limit`
    is split, at sentence ends, so no sentence is ever cut in half."""
    pieces = []
    for paragraph in re.split(r'\n+', (text or '').strip()):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        if len(paragraph) <= limit:
            pieces.append(paragraph)
            continue
        current = ''
        for sentence in (s for s in SENTENCE_END.split(paragraph) if s):
            if current and len(current) + len(sentence) > limit:
                pieces.append(current)
                current = ''
            current += sentence
        if current:
            pieces.append(current)
    return pieces


ESSAY_START = '【范文开始】'
ESSAY_END = '【范文结束】'


def writing_blocks(body):
    """Keep explicit model essays intact. Regular commentary retains its paragraph boundaries."""
    blocks = []
    for index, part in enumerate(body.split(ESSAY_START)):
        if index:
            essay, _, part = part.partition(ESSAY_END)
            if essay.strip():
                blocks.append((True, essay.strip()))
        blocks.extend((False, line.strip()) for line in part.replace(ESSAY_END, '').split('\n') if line.strip())
    return blocks


def freeze_messages(blocks, prefix, limit):
    """Freeze exact outbound text and indices at generation, including first-message addressing."""
    if limit <= 0:
        raise ValueError('单条消息字数上限必须大于零')
    result = []
    for is_essay, text in blocks:
        if not result:
            text = prefix + text
        while len(text) > limit:
            piece = text[:limit]
            sentence_ends = [match.end() for match in SENTENCE_END.finditer(piece)] if not is_essay else []
            cut = (piece.rfind('\n') + 1 or (sentence_ends[-1] if sentence_ends else 0)
                   or piece.rfind(' ') + 1 or limit)
            result.append(text[:cut])
            text = text[cut:]
        if text:
            result.append(text)
    return result


def answer_messages(row, limit):
    if row.get('answer_messages') and row.get('answer'):
        return json.loads(row['answer_messages'])
    return segments(row.get('answer') or '', limit)


# One summary item: number, then an option letter and/or an answer word, or 待定.
# A quoted option can contain a year, decade ("my 70s") or ordinal.
ITEM_NUMBER = r'(?<!\d)第?\s*(\d{1,3})(?!\d|(?:s|st|nd|rd|th)\b)\s*(?:空|题|小题)?\s*[是选填为:：.、]?\s*'
ITEM = re.compile(ITEM_NUMBER +
                  r'(待定|(?:[A-G](?![A-Za-z]))?\s*[\.．]?\s*(?:[A-Za-z][A-Za-z\'’\-]*(?:\s+[A-Za-z][A-Za-z\'’\-]*){0,3})?)')
GRAMMAR_FILL = r"[A-Za-z][A-Za-z'’/／ \t-]*"
GRAMMAR_ITEM = re.compile(ITEM_NUMBER + rf"(待定|{GRAMMAR_FILL}(?:(?:或者|或)\s*{GRAMMAR_FILL})*)")


def summary_items(summary, *, scoped=False, grammar=False, alternatives=False):
    items = []
    for match in (GRAMMAR_ITEM if grammar else ITEM).finditer(summary or ''):
        number, answer = match.groups()
        answer = answer.strip()
        if not answer:
            continue
        letter = answer[0] if not grammar and re.match(r'[A-G](?![A-Za-z])', answer) else ''
        words = answer[1:].strip(' .．') if letter else answer
        if alternatives and not letter:
            fill = GRAMMAR_ITEM.match(summary, match.start())
            if fill and re.search(r'[/／]', fill[2]):
                words = re.sub(r'\s*[/／]\s*', '/', fill[2].strip())
        if scoped:
            section = re.search(r'(巩固|拓展|基础|提高)(?:练习)?\s*$', summary[:match.start()])
            if section:
                number = section[1] + number
        items.append((number, letter, words))
    return items


def scoped_choices(summary):
    """Keep repeated worksheet numbers distinct, e.g. 3 and 巩固3."""
    choices = []
    for match in ITEM.finditer(summary or ''):
        number, value = match.groups()
        value = value.strip()
        if re.match(r'[A-G](?![A-Za-z])', value):
            section = re.search(r'(巩固|拓展|基础|提高)(?:练习)?\s*$', summary[:match.start()])
            key = (section[1] if section else '') + number
            choices.append((key, value[0], value[1:].strip(' .．')))
    return choices


def printed_rows(pages):
    from .zyb_question_parser import _structure
    return [q for page in pages for q in _structure(page)['questions'] if q.get('number')]


def task_pages(payload, task):
    selected = set(task.get('images') or [])
    cleaned = {p.get('image'): p.get('text') for p in payload.get('cleaned_images') or []}
    return [text for p in payload.get('image_catalog') or [] if p.get('image_number') in selected
            for text in (p.get('text'), cleaned.get(p['image_number'])) if text]


def cloze_thumbnail_gap(payload, task):
    """A fragment of an option column cannot locate a cloze blank (#2)."""
    if task.get('type') != '完形填空' or task.get('items') or task.get('recovered'):
        return ''
    selected = set(task.get('images') or [])
    pictures = ([p for p in payload.get('image_catalog') or [] if p.get('image_number') in selected]
                if selected else [p for p in payload.get('parts') or [] if p['kind'] == 'image'])
    if not pictures or any(p.get('image_path') for p in pictures):
        return ''
    from .search import task_references
    if any(not selected or p.get('image') in selected for p in task_references(payload, task)):
        return ''
    texts = [p.get('text') or '' for p in pictures]
    texts.extend(p.get('text') or '' for p in payload.get('cleaned_images') or [] if not selected or p.get('image') in selected)
    texts.extend(p.get('text') or '' for p in payload.get('parts') or [] if p['kind'] == 'text')
    if any(re.search(r"\b[A-Za-z]+(?:[ ,]+[A-Za-z]+){4}\b", text) for text in texts):
        return ''
    return '本次题图只取得缩略图，未定位到完形空前后原句'


def read_choice_matches(letter, words, item):
    """Return None when the transcribed choices lack the specified label or the summary lacks a quote."""
    options = str(item.get('options') or '')
    labels = list(re.finditer(r'(?<![a-zA-Z])([A-G])\s*[.．、]\s*', options))
    quoted = re.findall(r'[a-z]+', words.lower())
    if not quoted or len({m[1] for m in labels}) != len(labels):
        return None
    for i, match in enumerate(labels):
        if match[1] == letter:
            end = labels[i + 1].start() if i + 1 < len(labels) else len(options)
            printed = re.findall(r'[a-z]+', options[match.end():end].lower())
            return printed[:len(quoted)] == quoted if printed else None
    return None


def missing_targets(targets, summary):
    """Only enumerate an explicit list, never numbers in a free-form planning note."""
    chunks = re.split(r'[,，、；;]', str(targets or ''))
    wanted = set()
    for chunk in chunks:
        match = re.fullmatch(r'\s*(?:(巩固|拓展|基础|提高)(?:练习)?)?第?\s*(\d{1,3})(?:\s*[-~～—–至]\s*(\d{1,3}))?\s*[空题]?\s*', chunk)
        if not match:
            return []
        start, end = int(match[2]), int(match[3] or match[2])
        if not 0 < start <= end < start + 100:
            return []
        wanted.update((match[1] or '') + str(n) for n in range(start, end + 1))
    found = {n for n, _, _ in scoped_choices(summary)}
    for match in ITEM.finditer(summary or ''):
        if match[2].strip():
            section = re.search(r'(巩固|拓展|基础|提高)(?:练习)?\s*$', summary[:match.start()])
            found.add((section[1] if section else '') + match[1])
    return sorted(wanted - found, key=lambda s: (re.sub(r'\d', '', s), int(re.search(r'\d+', s)[0])))


BODY_NUMBER = re.compile(
    r'(?<![\dA-Za-z])(?:(巩固|拓展|基础|提高)(?:练习)?)?第?\s*(\d{1,3})(?!\d)\s*'
    r'(?:(?:小?题|(?:这(?:一)?|这个)?空)|(?=应该?选|应该?填|选|填|定\s*[A-G]|是\s*[A-G](?![A-Za-z])|问|这里|的空前|的提示词))'
)
TOPIC_NUMBER = re.compile(r'(?:(?:先看|接着看|再看|回到|最后(?:是|落到)?|接着做|再做|先做|拿这个去试|最容易突破的|剩下)\s*|^\s*)'
                          r'(?:第\s*)?(\d{1,3})(?!\d)\s*(?=[，,。]|[先和与看的还最要])', re.M)
PICK = re.compile(r'(?:(?:正确)?答案(?:应为|应该是|就是|还是|是|为|[:：])|正确的是|应(?:该)?选|选择|选(?:的是|的就是)?|'
                  r'填(?:入|的是)?|定(?:为)?|^\s*是)\s*([A-G])(?![A-Za-z])')
INFERRED = re.compile(r'(?:所以|因此|故|最后(?:选项)?|只(?:能是|有)|说明[^。；;，,\n]{2,24}[，,])\s*([A-G])(?![A-Za-z])')
NUMBERED_LANDING = re.compile(r'^\s*落(?:在)?\s*([A-G])(?![A-Za-z])')
ACCEPTED = re.compile(r'(?<![a-zA-Z])([A-G])\s*(?:项)?(?:才?成立|正确|是(?:对的|正解|正确答案|这一段的主题句)|'
                      r'最(?:合适|恰当|符合)|立得住|的落点正好对上|的[^A-G。！？；\n]{2,35}正是这个内容)')
WRONG_BEFORE = re.compile(r'(?:不(?:能|要|该|应该|可|是)?|没(?:有)?|别|排除|假设|假如|假定|如果|要是|无论|是否|为什么|'
                          r'以为|误|错|暂|先暂|(?:你|我)(?:原来|刚才|起初|上次|之前|当时)?|原来|刚才|上次|之前|当时)\s*$')
WRONG_AFTER = re.compile(r'^\s*(?:(?:[、/或和与]|还是)\s*[A-G](?![A-Za-z])|[吗呢？?]|[，,]?\s*(?:这(?:一)?项)?(?:也|都|先|应|就|要|其实)?'
                         r'(?:不(?:对|行|能|该|应|成立|符合|合适|准确|正确)|没有依据|错误|错了|排[除掉]|有误|缺乏|缺少|只能|只抓|只覆盖|只说)|是(?:错|误)|就错)')


def _answer_sections(body, keys):
    """Use printed question labels and explicit transitions, including jumps back to an earlier item."""
    marks = [(m.start(), m.end(), (m[1] or '') + m[2]) for m in BODY_NUMBER.finditer(body)]
    marks.extend((m.start(1), m.end(1), m[1]) for m in TOPIC_NUMBER.finditer(body))
    marks.sort()
    if not marks and len(keys) == 1:
        return {next(iter(keys)): [body]}
    sections = {}
    for i, (start, end, key) in enumerate(marks):
        if key in keys:
            stop = marks[i+1][0] if i+1 < len(marks) else len(body)
            if stop > end:
                prior = WRONG_BEFORE.search(body[max(0, start-10):start].rstrip())
                part = (prior[0] if prior else '') + body[end:stop]
                sections.setdefault(key, []).append(part)
                if i and re.fullmatch(r'\s*[和与]\s*', body[marks[i-1][1]:start]) and part.startswith('是同一个'):
                    sections.setdefault(marks[i-1][2], []).append(part)
    return sections


def _affirmed(text, start, end):
    left = re.split(r'[。！？；;，,\n]', text[max(0, start-28):start])[-1]
    right = text[end:end+65]
    if WRONG_BEFORE.search(left) or WRONG_AFTER.match(right) or re.match(r'^[^。；;，,！？?\n]{0,45}[？?]', right):
        return False
    clause = re.split(r'[。！？；;，,\n]', right, maxsplit=1)[0]
    return not re.search(r'(?:排除|排掉|不成立|不正确|不合适|不是答案|是错的|没有依据|说反了|说不通)', clause)


def _choice_conclusions(parts, patterns):
    return [m[1] for part in parts for pattern in patterns for m in pattern.finditer(part)
            if _affirmed(part, m.start(), m.end())
            and not (pattern is INFERRED and re.match(r'\s*(?:项)?(?:问|讨论的是|对不上)', part[m.end():]))]


def _answer_words(part, words):
    """A numbered explanation can state the answer in words without repeating the option label."""
    phrase = re.escape(words).replace(r'\ ', r'\s+')
    for m in re.finditer(r'(?<![A-Za-z])' + phrase + r'(?![A-Za-z])', part, flags=re.I):
        before = part[max(0, m.start()-30):m.start()]
        grammar = re.search(r'(?:填|用)(?:定冠词|不定冠词|副词|形容词|名词|代词|介词)\s*$', before)
        if grammar:
            after = part[m.end():]
            contrast = re.match(r'\s*[，,]\s*不能只填\s+([a-zA-Z]+)\b', after)
            clause = part[:m.end()] if contrast and contrast[1].casefold() != words.casefold() else part
            if _affirmed(clause, max(0, m.start()-30)+grammar.start(), m.end()):
                return True
        cue = re.search(r'(?:所以(?:应为|是)?|选(?:择)?|填(?:入|的是)?|答案(?:是|为)?|应(?:该)?用|'
                        r'用(?:[\u4e00-\u9fff]{1,8}(?:式|形|词|时|级))?[，,]?|只有|就是|是|变成?|加\s*[A-Za-z-]+\s*成)\s*$', before)
        if cue and _affirmed(part, max(0, m.start()-30)+cue.start(), m.end()):
            return True
    return False


def _explained_choice(part, letter, words):
    """A quoted choice supported in its own sentence, rather than an option merely listed there."""
    if not words:
        return False
    excerpt = re.escape(words).replace(r'\ ', r'\s+')
    for sentence in re.split(r'[。！？；;\n]', part):
        preferred = re.search(r'[，,]\s*都不如\s*' + letter + r'\s+(?i:' + excerpt + r')\s*$', sentence)
        if preferred and not re.search(r'并非|不能说|假如|如果|是否|难道', sentence):
            return True
        if re.search(r'(?<![A-Za-z])' + letter + r'\s+' + '(?i:' + excerpt + r')'
                     + r'\s*[\u4e00-\u9fff]{0,4}最合(?:适)?\s*$', sentence):
            if not re.search(r'并非|不是|不能说|并不', sentence):
                return True
        quoted = re.search(r'(?<![A-Za-z])' + letter + r'\s*(?:项)?里(?:面)?的\s*'
                           r'([A-Za-z]+(?:\s+[A-Za-z]+)+)\s*就是这句话的同义改写', sentence)
        if quoted and words.casefold().startswith(quoted[1].casefold()+' '):
            return True
        quote = re.search(r'(?<![A-Za-z])' + letter + r'\s*(?:项)?(?:的|说|写|列的是[^。；，]{0,15}[，,])?\s*'
                          + '(?i:' + excerpt + r')(?![A-Za-z])', sentence, re.ASCII)
        if not quote or re.search(r'排[除掉]|但|可是|不对|不合|对不上|没有依据|不成立|正相反|多加|多说', sentence):
            continue
        if re.search(r'正(?:好|是|接住)|对得上|担得起|最顺|确实符合|能接住', sentence[quote.end():]):
            return True
    return False


def _stated_words(parts, letter, words):
    if not words:
        return False
    if letter:
        denial = rf'(?:排[除掉]|(?:不(?:该|应|能|要)?|误|错)选)\s*{letter}(?![A-Za-z])|(?<![A-Za-z]){letter}\s*(?:项)?(?:错误|不成立|不对|有误)'
        if any(re.search(denial, part) for part in parts):
            return False
    return any(_answer_words(part, words) or (letter and _explained_choice(part, letter, words)) for part in parts)


def followup_summary(payload, task, body, summary):
    """Trim only out-of-scope choices demonstrably repeated from the quoted, delivered worksheet."""
    from .common import question_numbers
    from .semantic_review import reading_transcript
    if task.get('quoted_rule'):
        return '无'
    source_id = task.get('quoted_reading')
    if not source_id or task.get('type') != '阅读理解' or not summary:
        return summary
    wanted = set(missing_targets(task.get('targets'), ''))
    if not wanted or not all(n.isdigit() for n in wanted) or (payload.get('context_plan') or {}).get('scope') in ('all_batch','remaining_batch'):
        return summary
    # Keep the complete option text, including commas and more than four words.
    rows = re.split(r'\s*[,，；;\n]+\s*(?=(?:第\s*)?\d{1,3}(?!\d))', summary.strip())
    matches = [re.fullmatch(r'(?:第\s*)?(\d{1,3})\s*(?:题)?\s*[:：]?\s*([A-G])(?![A-Za-z])\s*[.．]?\s*(.*)', row)
               for row in rows]
    if not all(matches):
        return summary
    numbers = [m[1] for m in matches]
    if len(set(numbers)) != len(numbers) or not wanted <= set(numbers) or not set(numbers) - wanted:
        return summary
    previous = next((h for h in payload.get('history') or [] if h.get('id') == source_id), {})
    if not previous.get('delivered') or not previous.get('answer'):
        return summary
    try:
        plan = json.loads(previous.get('plan') or '[]')
        catalog = json.loads(previous.get('context_plan') or '{}').get('catalog_ids') or []
    except (ValueError, TypeError, AttributeError):
        return summary
    # Receipt paragraphs have no per-worksheet tags. Across several old tasks
    # the same printed number may refer to a different passage.
    if not isinstance(plan, list) or len(plan) != 1 or not isinstance(plan[0], dict):
        return summary
    image_numbers = set(task.get('images') or [])
    photos = [p for p in payload.get('image_catalog') or [] if p.get('image_number') in image_numbers]
    indices = plan[0].get('images') or []
    if not photos or not indices or any(type(i) is not int or not 1 <= i <= len(catalog) for i in indices):
        return summary
    if {p.get('id') for p in photos} != {catalog[i-1] for i in indices}:
        return summary
    sheet = reading_transcript(photos)
    printed = (sheet or {}).get('questions', {})
    # Include the target numbers as boundaries as well as extra numbers.
    delivered = _answer_sections(previous['answer'], set(numbers))
    discussed = question_numbers(body or '')
    kept = []
    for row, match in zip(rows, matches):
        n, letter, words = match.groups()
        if n in wanted or int(n) in discussed or re.search(r'(?<!\d)' + n + r'(?!\d)', body or ''):
            kept.append(row)
            continue
        parts = delivered.get(n, [])
        choices = _choice_conclusions(parts, (PICK,)) or _choice_conclusions(parts, (ACCEPTED, INFERRED))
        option = (printed.get(n) or {}).get('options', {}).get(letter, '')
        quoted = re.findall(r"[a-z]+|\d+", words.lower())
        word_match = not words.strip()
        if quoted and not re.search(r'[\u3400-\u9fff]', words):
            word_match = quoted == re.findall(r"[a-z]+|\d+", option.lower())
            if not option:
                # Even on a new worksheet the literal choice may already be in
                # the sent explanation. Require the letter and the whole phrase.
                phrase = r"[^\w\u3400-\u9fff]+".join(map(re.escape, quoted))
                cited = rf'(?<![A-Za-z]){letter}\s*[.．]?\s*(?i:{phrase})(?=\s*(?:[，。；;!?！？]|$))'
                word_match = any(re.search(cited, p) for p in parts)
        if set(choices) != {letter} or not word_match:
            kept.append(row)
    return '；'.join(kept) if len(kept) != len(rows) else summary


def _alternative_words(parts, words):
    """Every alternative in a grammar answer needs affirmative evidence in this blank."""
    forms = {word.casefold() for word in words.split('/')}
    accepted = set()
    for part in parts:
        for m in re.finditer(r'(?<![A-Za-z])([A-Za-z]+)\s*(?:和|与|或|/)\s*([A-Za-z]+)\s*'
                             r'(?:两(?:者|个))?都(?:成立|行|可以|可用|正确)(?![A-Za-z])', part):
            lead = re.split(r'[。！？；;，,\n]', part[:m.start()])[-1]
            if not re.search(r'并非|不能说|不能认为|并不意味着|假设|如果|是否', lead) and _affirmed(part, m.start(), m.end()):
                accepted.update(word.casefold() for word in m.groups())
    return all(form in accepted or any(_answer_words(part, form) for part in parts) for form in forms)


def check_summary(body, summary, *, writing=False):
    """Compare each summarised answer with the explanation. Returns a short note."""
    summary = (summary or '').strip()
    if not summary:
        return '缺少汇总，无法核对'
    if re.fullmatch(r'[无無]\s*[。.]?', summary):
        return '无题号答案（写作或方法类）'
    if writing and re.fullmatch(r'(?:第\d+部分\s*)?(?:应用文|读后续写|作文其他)?\s*[:：]?\s*无'
                                r'(?:[（(][^()（）\n]*[）)])?\s*[。.]?', summary):
        return '无题号答案（写作或方法类）'
    # An edited ticket can contain multiple worksheets with overlapping printed numbers.
    # The normal pipeline calls this per worksheet. Rebuild its boundaries on a joined answer
    # only when the body explicitly announces the same material as the summary header.
    grouped = re.split(r'【([^】]+)】', summary)
    blocks = []
    start = 0
    if len(grouped) > 3 and not grouped[0].strip():
        headers = grouped[1::2]
        for i in range(3, len(grouped), 2):
            name = re.split(r'[:：]', grouped[i], maxsplit=1)[0].strip()
            change = r'(?:接下来|接着|下面|现在|然后)(?:来)?(?:看|讲)\s*'
            rest = (body or '')[start:]
            transitions = list(re.finditer(change + re.escape(name), rest))
            if not transitions:
                # A teacher may name the paper by its issuing body, followed by “这份卷子”.
                transitions = [m for m in re.finditer(change + r'([\u4e00-\u9fff]{3,20}?)这(?:份|张)(?:卷子|试卷)', rest)
                               if name.startswith(m[1]) and sum(m[1] in h for h in headers) == 1]
            if len(transitions) != 1:
                blocks.clear()
                break
            cut = start + transitions[0].start()
            blocks.append((body[start:cut], grouped[i-1]))
            start = cut
        if blocks:
            blocks.append((body[start:], grouped[-1]))
    if not blocks:
        blocks = [(body or '', re.sub(r'【[^】]*】', '', summary))]
    pairs = []
    for explanation, subtotal in blocks:
        items = summary_items(subtotal, scoped=True, alternatives=True)
        # Bind each reverse assignment to its own printed number before the
        # generic “所以 E” rule sees the comparison in the current paragraph.
        explanation = re.sub(r'(?<![A-Za-z])([A-G])\s*归\s*(?:第\s*)?(\d{1,3})(?!\d)(?:\s*题)?'
                             r'(?=\s*[，,。；;！？?!\n]|\s*$)', r'第\2题选\1', explanation)
        sections = _answer_sections(explanation, {n for n, _, _ in items})
        for number, letter, words in items:
            parts = sections.get(number, []) if sum(n == number for n, _, _ in items) == 1 else []
            pairs.append((number, letter, words, parts))
    if not pairs:
        return '汇总格式无法识别：' + summary[:40]
    problems, done, pending = [], [], []
    for number, letter, words, parts in pairs:
        if words == '待定':
            pending.append(number)
            continue
        explicit = _choice_conclusions(parts, (PICK, NUMBERED_LANDING)) if letter else []
        if letter and not explicit:
            explicit = _choice_conclusions(parts, (ACCEPTED, INFERRED))
        if explicit and set(explicit) != {letter}:
            problems.append(f'第{number}题正文选{"、".join(dict.fromkeys(explicit))}，汇总选{letter}')
            continue
        if explicit or (_alternative_words(parts, words) if '/' in words and not letter
                        else _stated_words(parts, letter, words)):
            done.append(f'{number}{letter or ""}{" " + words if words and not letter else ""}')
        else:
            problems.append(f'第{number}题 {letter} {words}'.strip())
    notes = []
    if problems:
        notes.append('讲解里没有对应结论：' + '；'.join(problems))
    if pending:
        notes.append('仍待定：第' + '、'.join(pending) + '题')
    return '；'.join(notes) if notes else '讲解与汇总相符：' + '，'.join(done)


def _near(token, vocabulary):
    """An OCR misreading of this word on the page ("Fajiling" for "Failing", "ncourags" for "encourage")."""
    from difflib import SequenceMatcher
    if len(token) < 5:
        return False
    return any(abs(len(word) - len(token)) <= 2 and SequenceMatcher(None, token, word).ratio() >= 0.8
               for word in vocabulary)


def _page_words(text):
    """Words on the page, as OCR gives them: accents dropped ("bétween"), and a word
    with its option letter glued on ("Bloved" is "B. loved") also counted bare."""
    import unicodedata
    plain = ''.join(c for c in unicodedata.normalize('NFKD', text) if not unicodedata.combining(c))
    words = set()
    for word in re.findall(r'[A-Za-z]+', plain):
        words.add(word.lower())
        if re.fullmatch(r'[A-G][a-z]{2,}', word):
            words.add(word[1:])
    return plain, words


# An option label just before the option text: "B. cheating", "fixingC.seated", "C Having been caught".
LABEL_BEFORE = re.compile(r'([A-G])\s*[.．、]\s*$|(?<![A-Za-z])([A-G])\s+$')


def option_mismatches(summary, material, *, pages=()):
    """Summary items whose chosen option is not on the page as the answer gives it.

    [(number, letter, words, why)]: why is 'absent' when a word of the option is
    nowhere in the photo text, 'letter' when the page has that option only under
    another letter. Only items with both a letter and option words are checked; a
    filled-in word is the answer's own. 11-21 #73 explained 第14题 as "A discussing"
    (not an option on the page) and 第16题 as "A cheating" (B on the page).
    """
    flat, vocabulary = _page_words(re.sub(r'\s+', ' ', material or ''))
    if not flat.strip():
        return []
    rows = [(q['number'], {k: re.findall('[a-z]+', v.lower()) for k, v in q['options'].items()})
            for q in printed_rows(pages)]
    out = []
    for number, letter, words in scoped_choices(summary):
        if not letter or not words or words == '待定':
            continue
        parts = re.findall(r'[A-Za-z]+', words)
        prefix = [t.lower() for t in parts]
        own = [opts for n, opts in rows if n == number and letter in opts]
        if any(len(t) >= 3 for t in prefix) and own and not any(opts[letter][:len(prefix)] == prefix for opts in own):
            elsewhere = [(n, k) for n, opts in rows for k, tokens in opts.items()
                         if tokens[:len(prefix)] == prefix]
            if elsewhere:
                why = 'letter' if any(n == number for n, _ in elsewhere) else 'other_question'
                out.append((number, letter, words, why))
                continue
        tokens = [t.lower() for t in parts if len(t) >= 3]
        if not tokens:
            continue
        if any(t not in vocabulary and not _near(t, vocabulary) for t in tokens):
            out.append((number, letter, words, 'absent'))
            continue
        labels = set()
        for match in re.finditer(r'(?<![A-Za-z])' + r'[^A-Za-z]+'.join(map(re.escape, parts)), flat, re.I):
            label = LABEL_BEFORE.search(flat[max(0, match.start() - 4):match.start()])
            if label:
                labels.add(label.group(1) or label.group(2))
        if labels and letter not in labels:
            out.append((number, letter, words, 'letter'))
    return out


# Wording that gives away the machinery behind a teacher's reply (11-19: "图片4那句" in 4 of
# 29 sent answers; "是按识别出来错位的选项位置标的" in #49). Passage content such as
# "AI听诊器" or "生态系统" is not machinery, so this lists the program's own words only.
MACHINE = re.compile(r'OCR|识别(?:文字|结果|错位|出来的|成了|有误|不准)|照片识别|文字识别|去手写|看图判对错|U2|'
                     r'批改记录|图片目录|材料里|材料中|程序|识别出来错位|按识别')
IMAGE_LABEL = re.compile(r'图片\s*(\d{1,2})')
LEFTOVER = re.compile(r'【(?:看不清|汇总|范文开始|范文结束)[^】]*】[^\n]*')


def machine_sentences(text):
    """The sentences of `text` that mention the program's machinery."""
    return [s for s in re.split(r'(?<=[。！？!?])', text or '') if MACHINE.search(s)]


def humanize(text, rewrite=None):
    """A teacher's reply without the program showing through: enforced on every paragraph sent.

    Image labels become what a person says ("第4张图"); leftover markers go; a
    sentence about recognition or the program is rewritten by `rewrite(sentence)`
    and kept only if the rewrite drops the machinery and keeps every number and
    English word of the original (otherwise the original stays).
    """
    text = IMAGE_LABEL.sub(lambda m: f'第{m.group(1)}张图', text or '')
    text = LEFTOVER.sub('', text).strip()
    if rewrite is None:
        return text
    for sentence in machine_sentences(text):
        try:
            new = (rewrite(sentence) or '').strip()
        except Exception:
            continue
        keep = set(re.findall(r'[A-Za-z]+|\d+', sentence)) - set(re.findall(r'OCR|U2', sentence))
        if new and not MACHINE.search(new) and keep <= set(re.findall(r'[A-Za-z]+|\d+', new)) and len(new) <= len(sentence) * 1.5:
            text = text.replace(sentence, new)
    return text
