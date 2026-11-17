"""Turn a model answer into chat-sized messages plus a summary kept for checking."""
import re

SUMMARY_START = re.compile(r'(按原?题号汇总|按题号汇总|答案汇总|最后汇总|汇总一下|汇总如下)')
SENTENCE_END = re.compile(r'(?<=[。！？!?])(?![”’」』）)])')


MARKER = '【汇总】'
# A closing paragraph that is only "12 B，14 B" / "第12题选D，第14题选B。" style items.
ANSWER_LIST = re.compile(r'^[\s(（]*(?:第?\s*\d{1,3}\s*(?:空|题|小题)?\s*[是选为:：.、\s]*[A-G](?:\s*[\.．]?\s*'
                         r'[A-Za-z][A-Za-z\'\- ]{0,30})?[\s，,；;。.、)）]*)+$')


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


ITEM = re.compile(r'第?\s*(\d{1,3})\s*[空题小题]*\s*[是选为:：]?\s*([A-G])\b\.?\s*([A-Za-z][A-Za-z\'\- ]{0,40})?')


def check_summary(body, summary):
    """Compare each summarised answer with the explanation. Returns a short note."""
    if not summary:
        return '没有汇总，无法核对'
    items = [(n, letter, (word or '').strip().split(' ')[0]) for n, letter, word in ITEM.findall(summary)]
    if not items:
        return '汇总里没有识别出题号和选项'
    problems = []
    for number, letter, word in items:
        mentioned_letter = re.search(rf'选\s*{letter}\b|{letter}\s*[\.．]?\s*{re.escape(word)}' if word else rf'选\s*{letter}\b', body)
        mentioned_word = bool(word) and word.lower() in body.lower()
        if not (mentioned_letter or mentioned_word):
            problems.append(f'第{number}题 {letter} {word}'.strip())
    if problems:
        return '讲解里没有对应结论：' + '；'.join(problems)
    return '一致：' + '，'.join(f'{n}{l}' for n, l, _ in items)
