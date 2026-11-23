"""Trace Chinese evidence claims to the numbered paragraphs of a verified original."""
import re


# Narrow bilingual search terms. A match only retrieves print; absence of a
# translation is never taken to mean an idea is absent from a passage.
TERMS = (
    (r'运动皮层|运动皮质', r'motor cortex'),
    (r'概率计算|概率去分|概率.*区分|probability calculations', r'probability calculations'),
    (r'销量|读者选小社书|读者选小(?:出版)?社|销售支持|小出版社的书被选中', r'readers now choose small press titles|the sales back her up'),
    (r'真实成本|真正成本|(?:修路|道路投资).{0,15}(?:快速|赶路|rush)', r'the true costs|we invest a lot in roads'),
    (r'防病能力|预防慢性病|preventing chronic diseases', r'less effective at preventing chronic'),
    (r'问题出在现代耕作|问题在于现代耕作|现代耕作方式有问题|problem lies in modern farming practices', r'the problem lies in modern farming practices'),
)
LOCATION = re.compile(r'(?:第\s*([一二三四五六七八九1-9])\s*(?:自然)?段|(?P<first>首段)|(?P<last>尾段|末段))')
REPORTED = re.compile(r'不是说|不能说|不是在|并非在|误以为|上次(?:把|说)|错误地说')
PRIVACY = (
    (r'存储|(?:记录|保存|记下)(?:想法|思维|念头|内心|个人|私人|用户)|(?:谈|涉及|提及|提到)(?:记录|保存)',
     r'\b(?:logging|storing|recording)\b'),
    (r'(?:把|将)?内心独白.{0,7}(?:说出|读出|公开)|(?:说出|读出|公开)(?:内心独白|私人想法)',
     r'\bspeaking out inner monologues\b'),
)
ABSENCE = re.compile(r'(?:没(?:有)?|未|不曾)(?:明确)?(?:谈及?|讨论|说(?:到|过)?|提(?:到|过|及)?|涉及|讲(?:到|过)?)')
ABSOLUTE = re.compile(r'必然|一定会|必定|总是会|肯定会|都会(?:被)?(?:保存|记录|公开)')


def negated_predicate_supported(claim, source):
    """A paper mentioning a participant does not assert every predicate about them."""
    denial = ABSENCE.search(claim)
    if not denial:
        return True
    scope = re.split(r'[，,；;。]', claim[denial.end():], maxsplit=1)[0].strip('过这')
    if re.search(r'一定|已经|必定|实际|真的', scope):
        return False
    if re.search(r'许可|授权|同意', scope):
        return bool(re.search(r'consent|permission|authori[sz]', source, re.I))
    terms = (*PRIVACY, (r'隐私', r'\b(?:private|privacy)\b'), (r'治愈|治好', r'\b(?:cure[ds]?|heal(?:ed|s)?)\b'))
    if any(re.search(chinese, scope) and re.search(english, source, re.I) for chinese, english in terms):
        return True
    # A literally named predicate may also be proven without a translation.
    phrases = re.findall(r'\b[A-Za-z][A-Za-z -]{5,}\b', scope)
    return any(len(p.split()) >= 2 and p.casefold().strip() in source.casefold() for p in phrases)


def _sentence(passage, start):
    start_of_sentence = max([m.end() for m in re.finditer(r'(?<=[.!?])\s+', passage[:start])] or [0])
    end = re.search(r'(?<=[.!?])\s+', passage[start:])
    return passage[start_of_sentence:start + end.start() if end else None].strip()


def _hits(paragraphs, pattern):
    found = {}
    for n, p in enumerate(paragraphs, 1):
        match = re.search(pattern, p, re.I)
        if match:
            found[n] = _sentence(p, match.start())
    return found


def _locate(block, paragraphs):
    notes = []
    positions = list(LOCATION.finditer(block))
    for i, anchor in enumerate(positions):
        if REPORTED.search(block[max(0, anchor.start()-8):anchor.start()]):
            continue
        token = anchor[1]
        claimed = (int(token) if token and token.isdigit() else '一二三四五六七八九'.find(token)+1
                   if token else 1 if anchor['first'] else len(paragraphs))
        if claimed > len(paragraphs) or '[…]' in paragraphs[claimed-1]:
            continue
        # A new question, a competing option or an explicit reference to another
        # location ends the attribution. Do not assign a whole essay to one anchor.
        span = block[anchor.end():positions[i+1].start() if i+1 < len(positions) else None][:310]
        leading = re.split(r'[。？！；;\n]', block[:anchor.start()])[-1]
        if re.search(r'(?:这句话|这段话|这件事)(?:就)?在\s*$', leading):
            span = leading + span
        span = re.split(r'(?:第[一二三四五六七八九1-9][、和至到][一二三四五六七八九1-9]段|再看|回到|(?:另外|其他)段|'
                        r'再化简|再梳理|中间各段|紧接着的下一段|上一段|后一段|前一段|选项|所以选|[ABCD]\s*(?:说|错在))', span, maxsplit=1)[0]
        if not span or re.match(r'\s*[、与和至到和—-]', span):
            continue
        pairs = list(TERMS)
        for number in re.finditer(r'(?<![0-9])\d{1,3}(?:,\d{3})+|(?<![0-9])\d{5,}(?![0-9])', span):
            pattern = ',?'.join(re.findall(r'\d{1,3}(?=(?:\d{3})*$)', number[0].replace(',', '')))
            pairs.append((re.escape(number[0]), r'(?<!\d)' + pattern + r'(?!\d)'))
        for search, english in pairs:
            mention = re.search(search, span, re.I)
            if not mention or re.search(r'未提|未说|没有说|没有提|没谈|不在|并非|否认', span[max(0,mention.start()-22):mention.start()]):
                continue
            hits = _hits(paragraphs, english)
            if len(hits) == 1 and claimed not in hits:
                actual, witness = next(iter(hits.items()))
                notes.append(f'讲解把“{mention[0]}”归到第{claimed}段。原卷对应的印刷依据在第{actual}段：“{witness}”。请用第{claimed}段自己的依据作答。')
    return notes


def _relative_paragraphs(block, paragraphs):
    notes = []
    for marker in re.finditer(r'(?:而|但|，|,)\s*([前后])一段(?:刚|就)?(?:说|讲|提到)', block):
        before = block[max(0, marker.start()-190):marker.start()]
        after = re.split(r'[。，,；;\n]', block[marker.end():marker.end()+150], maxsplit=1)[0]
        locs = []
        for fragment in (before, after):
            found = {}
            for search, english in TERMS:
                if re.search(search, fragment, re.I):
                    hits = _hits(paragraphs, english)
                    if len(hits) == 1:
                        found.update(hits)
            if len(found) == 1:
                locs.append(next(iter(found.items())))
        if len(locs) != 2:
            continue
        (p, left), (q, right) = locs
        if p != q and q != p + (-1 if marker[1] == '前' else 1):
            notes.append(f'讲解用“{marker[1]}一段”连接的两处印刷依据，实际依次在第{p}段“{left}”和第{q}段“{right}”。请按原卷先后说明。')
    return notes


def _risk_and_subject(block, paragraphs):
    notes = []
    for sentence in re.split(r'[。！？\n]', block):
        for chinese, english in PRIVACY:
            # A negated mention and an assertion that it actually happens are
            # different errors. Explicitly allowing for a risk is correct.
            claim = next((clause for clause in re.split(r'[，,；;]', sentence)
                          if re.search(chinese, clause) and (ABSENCE.search(clause) or ABSOLUTE.search(clause))
                          and not re.search(r'没(?:有)?(?:说|讲|谈到).{0,4}(?:一定|已经|真的)|无法断定|不能说|是否|不(?:是)?一定|'
                                            r'未必|无法保证|如果|假如|假设|选项(?:称|说)|担心', clause)), None)
            if not claim:
                continue
            for n, witness in _hits(paragraphs, english).items():
                if re.search(r'potential|risk|possib|\bcould\b|\bmay\b', witness, re.I):
                    notes.append(f'讲解称“{claim.strip()}”。第{n}段讨论的是潜在风险：“{witness}”。区分提到了这种风险与实际发生。')
                    break
        if (re.search(r'(?:系统|设备|这次研究).{0,34}(?:单人定制|针对单人|针对一个人|只适用(?:于)?一|personalized to one)', sentence, re.I)
                and not re.search(r'另一|其他|别的|另外|另有|早先|此前|先前|并非|不(?:能|是|等于)|没有说|未(?:说|提)|不代表', sentence)):
            for n, witness in _hits(paragraphs, r'personalized to one individual').items():
                if re.search(r'other progress|another study|other stud(?:y|ies)|previous study', witness, re.I):
                    notes.append(f'讲解把单人定制归给本次系统。第{n}段把它归给另一项研究：“{witness}”。')
    return notes


def printed_facts(paragraphs, body):
    notes = []
    for block in re.split(r'\n\s*\n', body):
        notes.extend(_locate(block, paragraphs))
        notes.extend(_relative_paragraphs(block, paragraphs))
        notes.extend(_risk_and_subject(block, paragraphs))
    return list(dict.fromkeys(notes))
