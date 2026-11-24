"""Restore a misquoted connector only between unique, matching pieces of verified print."""
import re

from .common import question_numbers

TOKEN = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)?|\d+")
CLAIM = re.compile(r'(?:原文(?:接着|还)?(?:写道?|说|写的是|是)|(?<![A-Za-z])(?P<letter>[A-D])\s*(?:项|选项)?\s*'
                   r'(?:的(?:原文|原句)?|原文是|写的是|原句是))\s*[:：“"「]?\s*(?P<quote>[A-Za-z][A-Za-z0-9 ’\',.;:–—-]*)')
CONNECTORS = {'and', 'or', 'for', 'to', 'with', 'without', 'of', 'from', 'by'}


def _connector_change(draft, printed, option):
    left = 0
    while left < min(len(draft), len(printed)) and draft[left] == printed[left]:
        left += 1
    right = 0
    while right < min(len(draft), len(printed)) - left and draft[-1-right] == printed[-1-right]:
        right += 1
    if left < (2 if option else 3) or right < (1 if option else 3):
        return False
    old, new = draft[left:len(draft)-right], printed[left:len(printed)-right]
    # A short substitution in a long literal quote can change the verb or
    # omit its subject. Require five unchanged words on either side. The
    # caller additionally checks uniqueness and never bridges obscured print.
    if not option and min(left, right) >= 5 and 1 <= len(old) <= 3 and 1 <= len(new) <= 3:
        return True
    if len(old) == len(new) == 1:
        return old[0] in CONNECTORS and new[0] in CONNECTORS
    # "X to <verb> Y" and "X or <modifier> Y" express different relationships.
    return (not option and len(old) == 2 and old[0] == 'to'
            and 1 <= len(new) <= 2 and new[0] in {'and', 'or'})


def _original(quote, sources, option):
    draft = [token[0].casefold() for token in TOKEN.finditer(quote)]
    if len(draft) < (5 if option else 9):
        return ''
    candidates = []
    for source in sources:
        # Unknown print must never be used to infer a missing connector.
        for complete in source.split('[…]'):
            tokens = list(TOKEN.finditer(complete))
            words = [t[0].casefold() for t in tokens]
            for start in range(len(words)):
                if words[start:start+2] != draft[:2] or (option and start):
                    continue
                for end in range(start + len(draft) - 1, min(len(words), start + len(draft) + 1) + 1):
                    if end > len(words) or words[end-1] != draft[-1] or (option and end != len(words)):
                        continue
                    observed = words[start:end]
                    if observed == draft:
                        return ''
                    if _connector_change(draft, observed, option):
                        candidates.append(complete[tokens[start].start():tokens[end-1].end()])
    return candidates[0] if len(candidates) == 1 else ''


def asserted_quote(body, match):
    """Preserve student questions, hypothetical readings and quotations of earlier mistakes."""
    before = re.split(r'[。！？\n]', body[:match.start()])[-1]
    after = body[match.end():].lstrip(' ”’」"')[:100]
    return not (re.search(r'学生|同学说|有人(?:说|问)|你(?:说|问|把|以为)|老师(?:曾说|说过)|上次|曾(?:说|写)|原先|之前|误以为|误写|错写|假(?:设|如)|如果|若|'
                          r'是不是|是否|难道|不能说|不要说|并非|不是说', before)
                or re.search(r'^[^。！？\n]{0,65}[？?]', after)
                or re.match(r'[，,]?\s*(?:这(?:种|个)?(?:说法|读法|转述|引文|理解))?(?:是错|不对|有误|不准确|不成立|'
                            r'错了|(?:并)?不是|并非|不见于|读错|抄错|写错)', after))


def restore(body, task, sheet):
    if not sheet:
        return body, []
    requested = question_numbers(str(task.get('targets') or ''))
    row = sheet.get('questions', {}).get(str(next(iter(requested))), {}) if len(requested) == 1 else {}
    notes = []
    def replace(match):
        letter = match['letter']
        source = row.get('options', {}).get(letter) if letter else None
        if letter and not source:
            return match[0]
        if not asserted_quote(body, match):
            return match[0]
        quoted = match['quote'].rstrip(' ,.;:')
        original = _original(quoted, [source] if letter else sheet['paragraphs'], bool(letter))
        if not original:
            return match[0]
        notes.append(('选项' + letter if letter else '正文') + f'引文应按原卷“{original}”')
        at = match.start('quote') - match.start()
        return match[0][:at] + original + match[0][at+len(quoted):]
    return CLAIM.sub(replace, body), notes


def restore_for_task(payload, task, body):
    from .semantic_review import reading_transcript, review_kind
    if review_kind(task) != '阅读理解' or not CLAIM.search(body):
        return body, []
    selected = set(task.get('images') or [])
    photos = [p for p in payload.get('image_catalog') or [] if p.get('image_number') in selected]
    if {p['image_number'] for p in photos} != selected:
        return body, []
    numbers = {str(n) for n in question_numbers(str(task.get('targets') or ''))}
    return restore(body, task, reading_transcript(photos, numbers))
