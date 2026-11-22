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
    """The fixed line with the items filled in. parts: [(material or '', [numbers], unit)] (unit 空 or 题)."""
    named = [(p[0], p[1], p[2] if len(p) > 2 else '空') for p in parts if p[1]]
    if not named or not (template or '').strip():
        return ''
    if len(named) == 1:
        blanks = '第' + '、'.join(named[0][1]) + named[0][2]
    else:
        blanks = '；'.join(f'{(m or "").strip()[:16]}第{"、".join(n)}{u}' for m, n, u in named)
    return template.replace('{空号}', blanks).replace('{blanks}', blanks).strip()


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
ITEM = re.compile(r'(?<!\d)第?\s*(\d{1,3})(?!\d|(?:s|st|nd|rd|th)\b)\s*(?:空|题|小题)?\s*[是选填为:：.、]?\s*'
                  r'(待定|(?:[A-G](?![A-Za-z]))?\s*[\.．]?\s*(?:[A-Za-z][A-Za-z\'’\-]*(?:\s+[A-Za-z][A-Za-z\'’\-]*){0,3})?)')


def summary_items(summary):
    items = []
    for number, answer in ITEM.findall(summary or ''):
        answer = answer.strip()
        if not answer:
            continue
        letter = answer[0] if re.match(r'[A-G](?![A-Za-z])', answer) else ''
        words = answer[1:].strip(' .．') if letter else answer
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
    if any(not selected or p.get('image') in selected for p in payload.get('references') or []):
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


def check_summary(body, summary):
    """Compare each summarised answer with the explanation. Returns a short note."""
    summary = (summary or '').strip()
    if not summary:
        return '缺少汇总，无法核对'
    if re.fullmatch(r'[无無]\s*[。.]?', summary):
        return '无题号答案（写作或方法类）'
    items = summary_items(summary)
    if not items:
        return '汇总格式无法识别：' + summary[:40]
    lowered = body.lower()
    problems, done, pending = [], [], []
    for number, letter, words in items:
        if words == '待定':
            pending.append(number)
            continue
        if letter and sum(n == number for n, _, _ in items) == 1:
            explicit = re.findall(rf'第\s*{number}\s*(?:小?题|空)\s*[，,:：]?\s*'
                                  r'(?:正确答案(?:是|为)|答案(?:是|为)|应(?:该)?选|选)\s*([A-G])(?![A-Za-z])', body)
            if explicit and set(explicit) != {letter}:
                problems.append(f'第{number}题正文选{"、".join(dict.fromkeys(explicit))}，汇总选{letter}')
                continue
        found_letter = bool(letter) and re.search(rf'选\s*{letter}(?![A-Za-z])|(?<![A-Za-z]){letter}(?![A-Za-z])\s*[\.．]?\s*{re.escape(words)}', body) is not None
        found_words = bool(words) and words.lower() in lowered
        if found_letter or found_words:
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
