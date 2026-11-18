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
    """The fixed script with the blanks filled in. parts: [(material or '', [numbers])]."""
    named = [(material, numbers) for material, numbers in parts if numbers]
    if not named or not (template or '').strip():
        return ''
    if len(named) == 1:
        blanks = '第' + '、'.join(named[0][1]) + '空'
    else:
        blanks = '；'.join(f'{(m or "").strip()[:16]}第{"、".join(n)}空' for m, n in named)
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
ITEM = re.compile(r'第?\s*(\d{1,3})\s*(?:空|题|小题)?\s*[是选填为:：.、]?\s*'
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
    problems, done = [], []
    for number, letter, words in items:
        if words == '待定':
            done.append(f'{number}待定')
            continue
        found_letter = bool(letter) and re.search(rf'选\s*{letter}(?![A-Za-z])|{letter}\s*[\.．]?\s*{re.escape(words)}', body) is not None
        found_words = bool(words) and words.lower() in lowered
        if found_letter or found_words:
            done.append(f'{number}{letter or ""}{" " + words if words and not letter else ""}')
        else:
            problems.append(f'第{number}题 {letter} {words}'.strip())
    if problems:
        return '讲解里没有对应结论：' + '；'.join(problems)
    return '一致：' + '，'.join(done)
