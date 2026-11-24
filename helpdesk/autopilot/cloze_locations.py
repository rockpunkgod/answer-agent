"""Check an explicitly quoted sentence against its numbered blank on verified print."""
import re
from collections import Counter

from .cloze_reference import SQUIER_OPTIONS, SQUIER_PASSAGE, _selected_pages
from .common import question_numbers

# Sentence breaks and numbered underlines are from the two Squier paper pages.
# In particular, the relative clause in 49 is enclosed by commas, not periods.
SQUIER = (
    'Twenty years ago, Virginia Squier was on a tour of England with her 8-year-old daughter Chambers.',
    'While they were waiting at a crowded underground station, a train [41].',
    'Suddenly, Chambers let go of her mother’s hand, jumped on, and the doors began to close.',
    'As the train gathered speed, Squier ran alongside, trying to force the door open, but in vain.',
    'Through the glass, she saw her daughter’s [42] face.',
    'The last thing she saw was Chambers crying and [43] her small fists against the glass.',
    'Behind her, a young man in a black leather jacket [44] from his seat and moved toward Chambers.',
    'The sight terrified Squier.',
    'She immediately [45] help from a station employee, but the chaos made [46] difficult.',
    'Minutes passed and she became more [47].',
    'Just as she was losing hope, she suddenly heard a voice: “Mom!”',
    'Squier turned around and saw her daughter standing there, safe and sound.',
    'She [48] toward her and pulled her into her arms.',
    'It turned out that the man, whom Squier had [49] feared, had witnessed the incident and stepped in to help.',
    'Instead of being a threat, he [50] the terrified girl and led her off the train at the next stop.',
    'He then [51] another train with her to take her back to her mother.',
    'Before Squier could thank him, he had [52] into the crowd.',
    'For weeks afterward, Squier remained deeply [53] by what could have happened.',
    'The stranger did not just rescue her daughter; he taught her to be a more [54] person.',
    'Even twenty years later, she still remembers that [55] often hides behind unexpected faces.',
)
HEADING = re.compile(r'^\s*(?:(?:先|再|接着|最后)(?:看|讲|说)\s*)?(?:第\s*)?(\d{1,3})\s*[空题]')
LABEL = re.compile(r'(?P<label>再下一句|下一句|前一句|后面是|前面是)(?:话)?\s*(?:写的是|写道|提到|说|是)?'
                   r'\s*[:：“"「]?\s*(?P<quote>[A-Za-z][A-Za-z ’\',-]*)')
TOKEN = re.compile(r"[a-z]+|\[\d+\]", re.I)
ASIDE = re.compile(r',\s*(?:whom|who|whose|which)\b[^,.!?]+,', re.I)
REPORTED = re.compile(r'学生(?:问|说)|同学(?:问|说)|有人(?:说|问)|老师(?:说|问)|你(?:刚才|上次)?(?:说|问)|之前(?:说|写)|上次|误以为|误说|'
                      r'错把|错称|假如|假设|如果|是否|是不是|难道|不能说|不要说|不(?:是|在)|[“「？?]')


def _words(text):
    return [m[0].casefold() for m in TOKEN.finditer(text)]


def _position(sentences, quote, blank):
    words = _words(quote)
    if len(words) < 4:
        return None
    found = []
    for i, sentence in enumerate(sentences):
        tokens = _words(sentence)
        positions = [j for j in range(len(tokens)) if tokens[j:j+len(words)] == words]
        if positions:
            for j in positions:
                side = ''
                if blank in tokens:
                    if j+len(words) <= tokens.index(blank):
                        side = '句首' if j == 0 else '前'
                    elif j > tokens.index(blank):
                        side = '后'
                found.append((i, side))
        elif any(blank in m[0] for m in ASIDE.finditer(sentence)) and words == _words(ASIDE.sub('', sentence)):
            found.append((i, '主干'))
    return found[0] if len(found) == 1 else None


def _reported(text, start, end):
    clause = re.split(r'[。！？\n]', text[:start])[-1]
    following = text[end:].lstrip(' ”」"')
    return (REPORTED.search(clause) or re.search(r'^[^。！？\n]{0,70}[？?]', following)
            or re.match(r'[，,]?\s*(?:这(?:种|个)?(?:说法|理解|判断))?(?:是错|不对|错了|有误|不准确|不成立)', following))


def _repair_paragraph(text, number, sentences):
    blank = f'[{number}]'
    targets = [i for i, sentence in enumerate(sentences) if blank in sentence]
    if len(targets) != 1:
        return text
    target = targets[0]
    last_same = -1
    def replace(match):
        nonlocal last_same
        if _reported(text, match.start(), match.end()):
            return match[0]
        at = _position(sentences, match['quote'], blank)
        if not at:
            return match[0]
        i, role = at
        label = match['label']
        if i == target and label in {'下一句', '前一句'}:
            last_same = match.end()
            replacement = '本句主干是' if role == '主干' else '同一句中写道'
        elif i == target and (label, role) in {('后面是', '句首'), ('后面是', '前'), ('前面是', '后')}:
            replacement = '本句开头是' if role == '句首' else '空' + role + '是'
        elif i == target + 1 and label == '再下一句' and last_same >= 0 and re.fullmatch(
                r'[，,\s]*', text[last_same:match.start()]):
            replacement = '下一句'
        else:
            return match[0]
        return replacement + ' ' + match['quote']
    fixed = LABEL.sub(replace, text)
    # This paraphrase names the printed action directly instead of quoting English.
    marker = re.search(r'前一句(?=她向站务员求助)', fixed)
    if marker and not _reported(fixed, marker.start(), marker.end()) and re.search(
            r'\bhelp from a station employee, but [^.!?]*' + re.escape(blank), sentences[target], re.I):
        fixed = fixed[:marker.start()] + '同一句的前半句写' + fixed[marker.end():]
    return fixed


def repair_sentence_locations(payload, task, body):
    """Return (corrected body, changed blank numbers); answer letters and summaries are untouched."""
    if not body or not re.search(r'下一句|前一句|后面是|前面是', body):
        return body, []
    pages = set(_selected_pages(payload, task))
    if SQUIER_PASSAGE not in pages or not pages & SQUIER_OPTIONS or pages - SQUIER_OPTIONS - {SQUIER_PASSAGE}:
        return body, []
    wanted = question_numbers(str(task.get('targets') or ''))
    pieces = re.split(r'(\r\n|\n|\r)', body)
    headings = [(i, int(m[1])) for i in range(0, len(pieces), 2) if (m := HEADING.match(pieces[i]))]
    counts = Counter(n for _, n in headings)
    changes = []
    for i, n in headings:
        if counts[n] == 1 and (n in wanted or '全部' in str(task.get('targets') or '')):
            fixed = _repair_paragraph(pieces[i], n, SQUIER)
            if fixed != pieces[i]:
                pieces[i] = fixed
                changes.append(n)
    return ''.join(pieces), changes


def source_notes(payload, task):
    requested = str(task.get('targets') or '')
    numbers = {43, 46, 49} if '全部' in requested else {43, 46, 49} & question_numbers(requested)
    if not numbers:
        return ''
    pages = set(_selected_pages(payload, task))
    if SQUIER_PASSAGE not in pages or not pages & SQUIER_OPTIONS or pages - SQUIER_OPTIONS - {SQUIER_PASSAGE}:
        return ''
    lines = []
    for i, sentence in enumerate(SQUIER):
        if any(f'[{n}]' in sentence for n in numbers):
            lines.append(sentence)
            if '[49]' in sentence:
                lines.append('下一句：' + SQUIER[i+1])
    return '【本卷印刷句界，方括号内为原空号】\n' + '\n'.join(lines)
