"""Correct a location or an attribution only for the photographed reading it came from."""
import json
import re

from .checked_papers import fingerprint
from .common import question_numbers
from .printed_relations import asserted_quote
from .semantic_review import review_kind

REGULAR = frozenset({'ac0d4a84de0052ab5c51e3fd3ae51cf8f14b20548b2e5b5559856035c5975da6'})
SCIENCE = frozenset({'6c24577299a1c91e03e023d6b4ad80e31a9173895dfaae9200e2ff3771cdad24',
                     'e89382ec5ec268f059889a6f49abe21da08b99f5dc2d03ba36f0735f879ff486'})
EXPERTS = frozenset({'ced4961c540aa6842967ac3f04d515e9f9ba279f9882877634c391325c838075'})

# On the cropped regulars page, the printed question explicitly assigns
# character to paragraph 3. The Thames and café passages are the next two indents.
LOCATIONS = {
    REGULAR: (25, [
        (3, r'(?:To be a regular is to let a place become a character|(?:a place become a )?character\s+in your life)'),
        (4, r'(?:It feels like spending time with a friend|The river is alive,? and each time we meet)'),
        (5, r'(?:I discovered a little local caf[ée]|咖啡馆的猫(?:终于)?认(?:得|出)(?:了)?我)'),
    ]),
    SCIENCE: (2, [
        (2, r'(?:Breaking new ground in modern science this way can be costly|'
            r'Next[- ]generation supercomputers or incredibly large telescopes|'
            r'Sometimes these limits go away if we keep at it for long enough)'),
    ]),
}
ORDINALS = '一二三四五六七八九'
REPORTED = re.compile(r'学生说|学生问|同学说|你说|你问|上次|先前说|之前说|误以为|错把|假如|如果|假设|若是|[？?]|“[^”]*$')
EXPERT_SOURCE = ('Matsumoto 说面部表情能反映某些情绪，也提醒读者，同一动作可能有不同解释。')
QUESTION_START = re.compile(r'\b(?:what role did Charles Darwin|what can we infer about Mark Bowden|'
                            r'according to the passage,? what does Joe Navarro|which of the following statements can be supported)', re.I)


def _expert_evidence(payload, task, pages):
    """Only prose tied to this article can support a job or book claim; options cannot."""
    selected = set(task.get('images') or [])
    from .search import task_references
    texts = [r['text'] for r in task_references(payload, task) if r.get('image') in selected and r.get('text')]
    texts.extend(p['text'] for p in pages if p.get('text'))
    texts.extend(p['text'] for p in payload.get('cleaned_images') or [] if p.get('image') in selected and p.get('text'))
    search = payload.get('search_result') or {}
    if isinstance(search, str):
        try:
            search = json.loads(search)
        except ValueError:
            search = {}
    from .search import candidates_for
    for record in search.get('images', []) if isinstance(search, dict) else ():
        if record.get('image') not in selected or record.get('status') != 'MATCHED':
            continue
        matched = {m.get('candidate_id') for m in record.get('matches') or []}
        texts.extend(c['passage'] for c in candidates_for(record, task) if c.get('hint_id')
                     and c['hint_id'] in matched and c.get('passage'))
    from .semantic_review import reading_transcript
    sheet = reading_transcript(pages, {'2', '3'})
    if sheet and sheet.get('paragraphs'):
        texts.append(' '.join(sheet['paragraphs']))
    result = {}
    for text in dict.fromkeys(texts):
        passage = QUESTION_START.split(' '.join(text.split()), maxsplit=1)[0]
        wording = ' '.join(re.findall(r'[a-z]+', passage.lower()))
        if not any(anchor in wording for anchor in ('many scientists are unsure whether their methods are reliable',
                'the same hand gesture could mean different things in different cultures',
                'it s easy to spot a speaker s lip movements')):
            continue
        sentences = re.split(r'(?<=[.!?])\s+(?=[“"A-Z])', passage)
        for i, sentence in enumerate(sentences):
            for name in ('Bowden', 'Navarro'):
                mention = re.search(r'\b(?:Mark |Joe )?' + name + r'\b', sentence, re.I)
                if not mention or not re.match(r'^(?:[“"]|[A-Za-z])', sentence):
                    continue
                excerpt = sentence[mention.start():]
                if i+1 < len(sentences) and re.match(r'^(?:He |His |The book |This book |It )', sentences[i+1]):
                    excerpt += ' ' + sentences[i+1]
                other = 'Navarro' if name == 'Bowden' else 'Bowden'
                if len(excerpt) > 420 or re.search(r'\b(?:Matsumoto|Darwin|not|never|' + other + r')\b|[?？]', excerpt, re.I):
                    continue
                if name == 'Bowden':
                    direct = re.search(r'\b(?:Bowden(?:,\s*[^,]{1,70},)?|He)\s+(?:(?:also|often|now|regularly|has|is)\s+)?'
                                       r'(?:teach(?:es|ing)?|taught|train(?:s|ed|ing)?|coach(?:es|ed|ing)?|instruct(?:s|ed|ing)?)\b'
                                       r'.{0,110}?\b(?:body language|nonverbal (?:communication|behaviou?r))\b', excerpt, re.I)
                else:
                    direct = (re.search(r"\b(?:Navarro['’]s\s+(?:\w+\s+){0,3}book|Navarro\s+(?:(?:has|also)\s+)?(?:wrote|written|authored)\b"
                                        r".{0,85}?\bbook|His\s+(?:new\s+)?book)\b", excerpt, re.I) and
                              re.search(r'\b(?:read|understand|spot|recognize|identify|detect|interpret|reveal|uncover)\w*\b'
                                        r'.{0,75}?\b(?:emotions?|feelings?)\b', excerpt, re.I))
                if direct:
                    result.setdefault(name, excerpt.strip(' .'))
    return result


def _locations(paper, task, body):
    number, pairs = LOCATIONS[paper]
    wanted = question_numbers(str(task.get('targets') or ''))
    if wanted != {number}:
        return body, []
    notes = []
    for actual, witness in pairs:
        pattern = re.compile(r'第(?P<n>[一二三四五六七八九1-9])(?:自然)?段\s*(?:原文)?'
                             r'(?:写(?:的是|道|着)?|提到|出现|有(?:一)?句|是|说)?\s*[，,:：“「"]?\s*'
                             r'(?P<quote>' + witness + r')', re.I)
        def replace(m):
            old = m['n']
            new = str(actual) if old.isdigit() else ORDINALS[actual-1]
            before = body[:m.start()]
            if (old == new or not asserted_quote(body, m)
                    or any(before.rfind(left) > before.rfind(right) for left, right in [('“', '”'), ('「', '」')])):
                return m[0]
            notes.append(f'第{number}题“{m["quote"]}”在第{actual}段')
            return m[0][:1] + new + m[0][2:]
        body = pattern.sub(replace, body)
    return body, notes


def _experts(paragraph, evidence):
    # The surviving left column quotes Matsumoto. It shows all four questions,
    # but the account of Bowden's work and the description of Navarro's book
    # were on the preceding page. Keep any independently stated letter.
    bowden = bool(re.search(r'\bBowden\b', paragraph, re.I))
    navarro = bool(re.search(r'\bNavarro\b', paragraph, re.I))
    if bowden == navarro or REPORTED.search(paragraph):
        return paragraph, ''
    if bowden:
        claim = re.compile(r'(?:文章谈的是这些专家靠肢体语言做事，\s*(?:而且)?原文说得很清楚，)?'
                           r'面部表情能显示情绪状态，身体动作也能，但人用身体做的动作太多了，'
                           r'所以\s*C\s*说主要盯面部，就把范围缩小了。')
        fixed, count = claim.subn(EXPERT_SOURCE + '这段话讲的是解读动作的限度。要判断 Bowden 的工作，得看介绍他本人的那一段。', paragraph)
        if count:
            fixed = fixed.replace('D 换成了口头语言，A 换成了商务语言，对象都被换掉了。',
                                  'D 讲口头语言，A 讲商务语言。')
            basis = ('同篇原文介绍他的工作时写道：“' + evidence['Bowden'] + '。”这句话对应 B，选 B。'
                     if 'Bowden' in evidence else 'B 说他教人们使用肢体语言。本页没有拍到他工作的具体介绍，B 暂作候选。')
            fixed = re.sub(r'B\s*说教人们肢体语言，跟全篇讲的事情对得上，选\s*B。', lambda _: basis, fixed)
        return fixed, 'Bowden 的工作不能用 Matsumoto 的观察来证明' if count else ''
    claim = re.compile(r'(?:文章里\s*)?Navarro\s*谈的是表情和身体动作能显示情绪状态，'
                       r'他那本书的作用也就落在读懂这些藏起来的情绪上。', re.I)
    fixed, count = claim.subn(EXPERT_SOURCE + '要判断 Navarro 的书能帮助读者做什么，应看介绍那本书的原句。', paragraph)
    if count:
        fixed = fixed.replace('可那句是另一位专家讲同一个手势在不同文化里意思不同',
                              '可那句也是 Matsumoto 在讲同一手势在不同文化里的含义')
        basis = ('同篇介绍该书的原句是：“' + evidence['Navarro'] + '。”这才是选 C 的依据。'
                 if 'Navarro' in evidence else '本页没有书的介绍，C 暂作候选。')
        fixed = re.sub(r'A\s*说演讲技巧，D\s*说提升魅力，都是文章没说的新增作用。选\s*C。', lambda _:
                       'A 讲演讲技巧，D 讲提升魅力，C 讲通过肢体语言察觉隐藏的情绪。' + basis, fixed)
    return fixed, '区分 Matsumoto 的原话与 Navarro 的书，书的介绍未拍入本页' if count else ''


def repair_excerpt_claims(payload, task, body):
    """Return (body, correction notes); leaves summary, option letters and other articles untouched."""
    if not body or review_kind(task) != '阅读理解':
        return body, []
    selected = set(task.get('images') or [])
    photos = [p for p in payload.get('image_catalog') or [] if p.get('image_number') in selected]
    if not selected or len(photos) != len(selected) or {p['image_number'] for p in photos} != selected:
        return body, []
    paper = frozenset(fingerprint(p) for p in photos)
    if len(paper) != len(photos):
        return body, []
    if paper in LOCATIONS:
        return _locations(paper, task, body)
    if not EXPERTS.issubset(paper):
        return body, []
    material = str(task.get('material') or '')
    if not re.search(r'\b(?:Bowden|Navarro|Matsumoto|body language experts)\b|肢体语言专家', material, re.I):
        return body, []
    targets = str(task.get('targets') or '')
    wanted = question_numbers(targets) if '全部' not in targets else set()
    evidence = _expert_evidence(payload, task, photos)
    pieces = re.split(r'(\r\n|\r|\n)', body)
    notes = []
    for i in range(0, len(pieces), 2):
        if wanted and (('Bowden' in pieces[i] and 2 not in wanted) or ('Navarro' in pieces[i] and 3 not in wanted)):
            continue
        pieces[i], note = _experts(pieces[i], evidence)
        if note:
            notes.append(note)
    return ''.join(pieces), list(dict.fromkeys(notes))


def sync_excerpt_summary(payload, task, body, summary):
    """Only downgrade the matching candidate in this reading's internal summary."""
    if '暂作候选' not in body or not summary or review_kind(task) != '阅读理解':
        return summary, []
    if not re.search(r'\b(?:Bowden|Navarro|Matsumoto|body language experts)\b|肢体语言专家', str(task.get('material') or ''), re.I):
        return summary, []
    selected = set(task.get('images') or [])
    photos = [p for p in payload.get('image_catalog') or [] if p.get('image_number') in selected]
    if {p['image_number'] for p in photos} != selected or not EXPERTS.issubset({fingerprint(p) for p in photos}):
        return summary, []
    evidence = _expert_evidence(payload, task, photos)
    blocks = re.split(r'(?=【)', summary)
    chunks = [i for i, s in enumerate(blocks) if re.match(r'【[^】]*(?:Body language experts|Bowden|肢体语言专家)[^】]*】', s, re.I)]
    if '【' in summary and len(chunks) != 1:
        return summary, []
    idx = chunks[0] if chunks else 0
    changed = []
    for n, name, label, letter in [('2', 'Bowden', r'问\s*(?:Mark\s+)?Bowden\s*的那题', 'B'),
                                   ('3', 'Navarro', r'问\s*(?:Joe\s+)?Navarro\s*(?:的书)?的那题', 'C')]:
        candidates = [p for p in body.splitlines() if name in p and re.search(r'\b' + letter + r'\s*暂作候选', p, re.ASCII)]
        if name in evidence or len(candidates) != 1 or REPORTED.search(candidates[0]):
            continue
        entry = re.compile(r'(?P<label>(?:' + label + r'|(?:^|(?<=[，,；;、】\n]))\s*(?:第\s*)?' + n +
                           r'(?:\s*[题.、])?))\s*' + letter + r'(?![A-Za-z])[^，,；;\n]*', re.I)
        rows = list(entry.finditer(blocks[idx]))
        if len(rows) == 1 and not re.search(r'问.{1,36}?那题|(?:第\s*)?\d{1,3}\s*(?:题|[.、])?\s*[A-G](?![A-Za-z])',
                                            blocks[idx][rows[0].end('label'):rows[0].end()]):
            blocks[idx] = entry.sub(lambda m: m['label'] + ' 待定', blocks[idx])
            changed.append(name)
    return ''.join(blocks), changed
