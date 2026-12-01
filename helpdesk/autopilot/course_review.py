"""Check the scope of a claimed reading method against the actual passage and the draft."""
import json
import re
from functools import lru_cache
from types import SimpleNamespace

from .local_intent import api


READING_SCOPE = ('先从本篇原文判断文体和所问题型。记叙文的全文标题，顺着人物、事件起因、变化和结局串起故事，'
                 '按需要用首段法、合并法或首尾呼应法比较候选，不把说明议论文的三化法套到叙事上。'
                 '说明议论文的全文主旨、结构、标题在主要段落齐备时可以用三化法。单凭篇号或“标题”不能断定。'
                 '只把实际包含相同表达的选项说成有共同词；文意相关和字面相同要分开。'
                 '学生说题能做对但读不懂文章时，先把文章讲清楚。')
PASSIVE_SCOPE = ('判断主动与被动时，区分本题最自然的用法与另一种表达是否合乎语法；被动语态可以省略施动者，'
                 '不能单凭没有 by 短语或没有交代谁做的就排除被动。')
GUIDE = ('你是英语课程讲解校对员，输入是题面与一份草稿。只查如下明确错误。'
         'narrative：把三化法实际用于以人物经历和情节推进为主的记叙文。'
         'title：泛称三化法不适用于标题，或说所有标题都该用它。'
         'resend：明明已提供这篇原文、所问题干与选项，却仍要求学生再发同一篇。'
         'common：草稿明确把同一主题词归给所有选项，却至少有一项印刷文字连所说的主题都不同。'
         'passive：把没有施动者或by短语当作不能用被动的充分理由。'
         '正确提到方法的适用边界、转述或纠正上一次的错误，都填 ok。不要按篇号猜文体。'
         'quote 只抄草稿中犯错的一小句，最多36字。source 只从所给原文逐字抄4至12个英文单词，两栏都不解释。'
         '证据不足填 ok。')
SCHEMA = dict(type='object', properties=dict(issue=dict(type='string', enum=['ok','narrative','title','resend','passive','common']),
              quote=dict(type='string', maxLength=100), source=dict(type='string', maxLength=150)), required=['issue','quote','source'], additionalProperties=False)


@lru_cache(maxsize=32)
def _read(endpoint, model, timeout, request):
    result = api(SimpleNamespace(local_model_url=endpoint, local_model_timeout=timeout), '/api/chat',
                 dict(model=model, stream=False, think=False, format=SCHEMA, options=dict(temperature=0, num_ctx=8192, num_predict=420),
                      messages=[dict(role='system', content=GUIDE), dict(role='user', content=request)]), timeout=timeout)
    if not result.get('done') or result.get('done_reason') == 'length':
        raise ValueError('课程适用范围复核未完成')
    return json.loads(result['message']['content'])


def check(task, body, paper, settings):
    if task['type'] == '语法填空':
        if '被动' not in body or not any(word in body for word in ('施动者', '执行者', 'by短语', 'by 短语')):
            return ''
        invalid = re.search(r'(?:这里|句中|本句)(?:没有|没给出)(?:明确的)?(?:施动者|执行者)[，,][^。！？\n]{0,45}用被动就(?:错|不对|把意思讲偏)', body)
        if invalid:
            return f'讲解「{invalid[0]}」将省略施动者作为排除被动的理由。{PASSIVE_SCOPE}'
        allowed = {'passive'}
    elif task['type'] in ('阅读理解', '客观题方法'):
        blanket = re.search(r'(?:^|[。！？\n])\s*(三化法不是给标题题准备的)(?=[，。])', body)
        if blanket:
            return f'讲解「{blanket[1]}」把个别记叙文的限制扩大到了所有标题题。{READING_SCOPE}'
        if task.get('reading_genre') == '记叙文':
            for sentence in re.split(r'[。！？\n]', body):
                taking_method = re.search(r'(?:我(?:们)?(?:就)?用三化法(?:走|做|来|讲)|(?:正好|可以|应该)用三化法的入口)', sentence)
                if taking_method and not re.search(r'刚才|上次|刚刚|之前|不该|不应|不能|不宜|如果|假如|说明文|议论文|[“「]', sentence[:taking_method.start()]):
                    return f'本篇记叙文的讲解使用了「{taking_method[0]}」。{READING_SCOPE}'
        allowed = {'title', 'narrative'} if '三化法' in body else set()
        if task.get('quoted_reading') and any(word in body for word in ('发我', '再发', '补发', '重发')):
            allowed.add('resend')
        if '共同' in body and '选项' in body:
            allowed.add('common')
    else:
        return ''
    if not paper or not allowed:
        return ''
    request = json.dumps(dict(本文题面=paper[:9500], 讲解草稿=body[:6000]), ensure_ascii=False)
    result = _read(settings.local_model_url, settings.local_model, settings.local_model_timeout, request)
    issue, quote, source = (str(result.get(k) or '').strip() for k in ('issue', 'quote', 'source'))
    if issue not in allowed or len(quote) < 4 or quote not in body:
        return ''
    if issue in ('title', 'narrative'):
        sentence = next((s for s in re.split(r'[。！？\n]', body) if quote in s), '')
        if '三化法' not in sentence:
            return ''
    if issue != 'title' and (len(source.split()) < 3 or source.casefold() not in ' '.join(paper.split()).casefold()):
        return ''
    correction = {'title': READING_SCOPE, 'narrative': READING_SCOPE, 'passive': PASSIVE_SCOPE,
                  'common': '对照每个印刷选项的完整意思，说明哪些选项确实有共同线索、哪一项讨论别的内容。',
                  'resend': '已关联原卷，请接着学生引用的讲解就本题具体回应。'}[issue]
    return f'讲解「{quote}」需要纠正。{correction}'


def verified_issue(payload, task, body):
    from .reading_claims import verified_notes
    from .semantic_review import reading_transcript
    if task['type'] not in ('阅读理解', '客观题方法', '语法填空'):
        return ''
    notes = verified_notes(payload, task, body)
    genre = ''
    if task['type'] in ('阅读理解', '客观题方法') and '三化法' in body:
        selected = set(task.get('images') or [])
        sheet = reading_transcript([p for p in payload.get('image_catalog') or [] if p.get('image_number') in selected])
        genre = (sheet or {}).get('reading_genre') or ''
    # No paper here: only the literal scope checks run, never the local model.
    specific = check(dict(task, reading_genre=genre), body, '', None)
    return '；'.join(notes + ([specific] if specific else []))


GRAMMAR_SCOPE = ('定语是句法成分；名词前面既可用形容词，也可用名词作定语。'
                 '解释系表结构时说清本句要表达的性质或状态；be 后的表语也可以是名词或地点表达。')


def repair_grammar_scope(body):
    """Keep a correct completion while correcting an affirmative, overgeneralized explanation."""
    engineering = bool(re.search(r'\bengineering\s+practices\b', body, re.I))
    efficiency = bool(re.search(r'\bthey are much efficiently\b', body, re.I) and
                      re.search(r'\bmore efficient\b', body, re.I))
    generic = re.compile(r'名词前(?:的修饰位置|作定语的词|的定语)?(?:要的是|只能(?:是|用)|必须(?:是|用)|一定(?:是|要用))形容词')
    pieces = re.split(r'(?<=[。！？\n])', body)
    for index, sentence in enumerate(pieces):
        if re.search(r'不能说|并非|不(?:能认为|代表|一定|等于)|不是说|误以为|有人说|误区|'
                     r'(?:这种|这个)说法.{0,5}(?:错误|不对|不准确)|[“「？?]', sentence):
            continue
        sentence = generic.sub('名词前作定语的既可以是形容词，也可以是名词', sentence)
        if engineering:
            sentence = re.sub(r'(?:它的形容词形式是\s*engineering|engineering\s*是\s*engineer\s*的形容词形式)',
                              '这里用表示“工程”的名词 engineering 修饰 practices', sentence, flags=re.I)
            sentence = re.sub(r'但这里空后已经有\s*practices\s*这个中心词了，空只负责修饰，所以取的是它的形容词用法',
                              '这里它修饰中心词 practices，指工程方面的实践', sentence, flags=re.I)
        if efficiency:
            sentence = sentence.replace('表语位置要的是形容词', '这句话要用形容词说明效率高低')
            sentence = sentence.replace('系动词后面直接跟副词，这个结构立不住',
                                        '这里的 efficiently 描述做事的方式，不能说明这些系统本身效率更高')
        pieces[index] = sentence
    return ''.join(pieces)


def _advice_without_draft(payload, task):
    if task.get('type') != '作文其他' or task.get('unit') or task.get('images') or task.get('writing_history'):
        return False
    bindings = task.get('writing_sources') or []
    if any(b.get('role') == 'draft' for b in bindings):
        return False
    ids = {b.get('id') for b in bindings}
    parts = [p for p in payload.get('parts') or [] if not ids or p.get('id') in ids]
    english_sentence = r"\b[A-Za-z]+(?:['’][a-z]+)?(?:\s+[A-Za-z]+(?:['’][a-z]+)?){2,}\b|\b[A-Z][a-z]*\s+[a-z]+[.!?]"
    if any(p.get('kind') == 'image' or re.search(english_sentence, p.get('text') or '') for p in parts):
        return False
    concern = ' '.join([str(task.get('focus') or ''), *(p.get('text') or '' for p in parts)])
    return bool(re.search(r'怎么练|怎么(?:把作文)?写|写作训练|语法.{0,8}(?:错|糟)|练作文|练习写作', concern))


WRITING_CLAIMS = [
    (re.compile(r'(?:绝大多数情况|往往不是因为|你(?:的)?(?:主要问题|真正的问题|出错的原因|语法错误的原因)).{0,90}(?:而是|就在于|就是|是因为)'
                r'|(?:语法(?:问题|错误)|句子(?:问题|错误))\s*(?:多因|多半是|主要是|就是因为)'),
     '先写三到五句，把不确定的地方圈出来，再看看是主语和谓语没对上，还是时态或词形出了问题。'),
    (re.compile(r'(?:一句(?:话)?|每(?:一)?句(?:话)?)(?:只能|只许|只(?:能)?放)(?:写|有|包含)?一个动作'),
     '练短句时可以先定主语和谓语。要表达两个并列动作，也可以用 and 把它们接起来。'),
    (re.compile(r'(?:都能靠|只要|就能|就可以|完全可以通过).{0,35}(?:彻底解决|完全解决|不再犯错|攻克)'
                r'|你(?:常犯|常错)的[“「:：](?:时态|主谓|单复数|词性|搭配)'),
     '这些都可以作为自查项目，先从自己写下的句子里找例子。'),
    (re.compile(r'(?:错误率|失误率)(?:立刻|一定|肯定|必然)|(?:练(?:上|习)?[一二三四两\d]+[天周]|坚持[^，。]{1,12})[，,].{0,12}(?:你会明显|你一定|肯定能|必然会)'
                r'|[一二三四五六七两\d]+(?:天|周|个月)(?:之)?[后内].{0,24}(?:就会|会明显|肯定会|一定会)'),
     '可以留一段练习前写的短文，过一段时间再写一段同难度、长度相近的，按同一标准数数同类错误各有几处。'),
]


ADVICE_EDITS = (
    (r'(?:高中作文里)?真正的扣分点(?:翻来覆去)?就那么几类', '检查语言时可以先看这几类常见问题'),
    (r'比刷[十几两三\d]+套题都管用', '下次写完还可以用它自查'),
    (r'比(?:周末|偶尔)[^，。！？]{1,15}有效得多', '方便你写完就对照修改'),
)


def repair_writing_advice(payload, task, body):
    """Change unsupported guarantees and personal diagnoses only in a sample-free training request."""
    if not _advice_without_draft(payload, task):
        return body, ''
    own = ' '.join(p.get('student_text', p.get('text')) or '' for p in payload.get('parts') or []
                   if p.get('kind') == 'text' and p.get('role') != 'context')
    from .writing_units import NAMED_GENRE
    genre_open = not NAMED_GENRE.search(own or task.get('focus') or '')
    examples = []
    output = []
    used = set()
    for sentence in re.findall(r'[^。！？\n]+[。！？]*|[。！？]+|\n+', body):
        for pattern, correction in WRITING_CLAIMS:
            match = pattern.search(sentence)
            if not match or re.search(r'不能断言|不能保证|无法保证|不能说|并不是说|未必|你担心|你问|有人说', sentence[:match.start()]):
                continue
            if sentence.endswith(('？','?')):
                continue
            examples.append(match[0])
            sentence = (('同学你好，' if sentence.startswith('同学你好') else '') + correction) if correction not in used else ''
            used.add(correction)
            break
        else:
            if genre_open:
                # Attribute a named course routine to its genre. Preserve conditional examples.
                routine = re.search(r'(?:建议(?:你)?|可以|应该|需要|必须|就)[^，。；：:]{0,5}'
                                    r'(?:按|用)(应用文|读后续写|续写)(?:写作)?(?:六步训练法|六步法|跳定思提润|十句五定)', sentence)
                if routine and not re.search(r'如果|若是|要是|练的是|写的是|比如|例如|以.{0,6}为例', sentence[:routine.start()]):
                    genre = routine[1]
                    examples.append(routine[0])
                    sentence = (f'可以先用三到五句话写清想表达的意思，检查后再改写。如果这次练的是{genre}，'
                                + '可以按' + sentence[routine.start(1):])
                source = re.search(r'(找|选|拿)一篇(?:应用文|读后续写|续写)范文', sentence)
                if source and not re.search(r'如果|若是|要是|练的是|写的是|比如|例如|以.{0,6}为例', sentence[:source.start()]):
                    examples.append(source[0])
                    sentence = sentence[:source.start()] + source[1] + '一篇和这次练习同体裁的范文' + sentence[source.end():]
            for pattern, replacement in ADVICE_EDITS:
                found = re.search(pattern, sentence)
                if found and not re.search(r'未必|不能说|不能保证|有人说', sentence[:found.start()]):
                    examples.append(found[0])
                    sentence = sentence[:found.start()] + replacement + sentence[found.end():]
        output.append(sentence)
    if not examples:
        return body, ''
    note = '无习作样稿，已按学生实际提问限定写作训练建议：' + '、'.join(examples[:4])
    return ''.join(output), note


def writing_advice_note(payload, task, body):
    return repair_writing_advice(payload, task, body)[1]


FACT_CLAIM = re.compile(r'(?:原文|文章|文中|本段|这项研究|本次研究|研究者|研究人员|系统)(?:[^。！？\n]{0,16})(?:'
                        r'没(?:有)?(?:说|提|谈|记录)|只(?:能|会|有|适用)|一定|必然|肯定|证明|是针对|只针对)|'
                        r'第[一二三四五六七八九1-9]段(?:的主体是|就两件事|说|指出|发现|证实|证明)|[A-Z][a-z-]{2,}\s*(?:声称|断言|证明|发现)')
FACT_SCHEMA = dict(type='object', properties={
    'issue': dict(type='string', enum=['ok', 'subject', 'certainty', 'negation', 'paragraph']),
    'claim': dict(type='string'), 'paragraph': dict(type='integer'),
    'source': dict(type='string'), 'reason': dict(type='string')},
    required=['issue','claim','paragraph','source','reason'], additionalProperties=False)
FACT_GUIDE = ('对照本卷英文核验中文讲解的事实。找一条明确矛盾，若没有则 issue=ok。'
              'subject 表示把别人的观点、另一项研究的对象或结果归给本研究。certainty 表示把明确可能说成肯定，'
              'negation 表示否认原文明说的内容（注意原文提到风险不等于风险实际发生）。paragraph 表示题干限定的段落用错。'
              '概括、意译和有根据的推断允许，讲解为排除选项而转述的错误说法不要当成作者主张。'
              'claim 逐字复制中文讲解中完整的错误论断。source 逐字摘取印刷原文中能直接核对的连续英文，保留实际主语、修饰或否定。'
              'paragraph 给出 source 所在材料编号。reason 用一句中文列出究竟把谁/哪段/何种范围说成什么。')
CONFIRM_GUIDE = ('逐条比较：中文把什么事归给谁、肯定到什么程度？原文同一事项的主语、段落、肯定程度是什么？'
                 '先在 comparison 用一句话说清双方的意思，再填 conflict。若中文明确将另一项研究说成本研究、把未来可能说成已证实、'
                 '否认英文有提到的事实、或明确把某项内容说错段，则 true。单纯意译、合理推断、排除选项时转述及证据不足都为 false。')
CONFIRM_SCHEMA = dict(type='object', properties={'comparison': dict(type='string'), 'conflict': dict(type='boolean')},
                      required=['comparison','conflict'], additionalProperties=False)


@lru_cache(maxsize=48)
def _read_fact(endpoint, model, timeout, request, confirm):
    response = api(SimpleNamespace(local_model_url=endpoint, local_model_timeout=timeout), '/api/chat', dict(
        model=model, stream=False, think=False, format=CONFIRM_SCHEMA if confirm else FACT_SCHEMA,
        options=dict(temperature=0, num_ctx=8192, num_predict=200 if confirm else 360),
        messages=[dict(role='system', content=CONFIRM_GUIDE if confirm else FACT_GUIDE), dict(role='user', content=request)]), timeout=timeout)
    if not response.get('done') or response.get('done_reason') == 'length':
        raise ValueError('讲解事实复核未完成')
    return json.loads(response['message']['content'])


def _local_fact_note(payload, task, body, settings):
    from .fact_review import negated_predicate_supported
    from .paper_context import reading_passages
    from .semantic_review import review_kind, supporting_quote
    if review_kind(task) != '阅读理解':
        return ''
    claims = [s.strip() for s in re.split(r'(?<=[。！？])|\n+', body) if FACT_CLAIM.search(s)]
    if not claims:
        return ''
    blocks = reading_passages(payload, task)
    if len(blocks) != 1:
        return ''
    block = blocks[0]
    # OCR line breaks are not reliable paragraph numbers. Only verified paragraph
    # boundaries may support a claim that the draft cites the wrong numbered paragraph.
    paras = block['text'].splitlines() if block.get('verified_paragraphs') else [block['text']]
    if len(block['text']) > 10800 or len(block['text'].split()) < 35:
        return ''
    reading = {i: p for i,p in enumerate(paras, 1)}
    args = settings.local_model_url, settings.local_model, settings.local_model_timeout
    request = json.dumps(dict(英文材料=reading, 印刷题干=block['questions'], 讲解原句='\n'.join(claims)[:3600]), ensure_ascii=False)
    result = _read_fact(*args, request, False)
    issue, claim, number = result.get('issue'), str(result.get('claim') or '').strip(), result.get('paragraph')
    if (issue not in ('subject','certainty','negation','paragraph') or not 5 <= len(claim) <= 260
            or claim not in body or type(number) is not int or number not in reading):
        return ''
    if issue == 'paragraph' and not block.get('verified_paragraphs'):
        return ''
    quote = supporting_quote({'passage': reading[number]}, str(result.get('source') or ''))
    reason = str(result.get('reason') or '').strip()
    if not quote or not 4 <= len(reason) <= 160 or not negated_predicate_supported(claim, quote):
        return ''
    verify = json.dumps(dict(讲解原句=claim, 印刷原句=quote, 原句所在段=reading[number],
                             本篇按段原文=reading if issue == 'paragraph' else {}, 印刷题干=block['questions']), ensure_ascii=False)
    if _read_fact(*args, verify, True).get('conflict') is not True:
        return ''
    where = f'第{number}段' if block.get('verified_paragraphs') else '原卷'
    return f'讲解“{claim}”与{where}“{quote}”的事实需核实。{reason}'


def explanation_issue(payload, task, body, settings):
    from .reading_claims import mixed_claims
    from .segments import task_pages
    from .semantic_review import source_text
    fact = verified_issue(payload, task, body)
    if fact:
        return fact
    mixed = mixed_claims(payload, task, body)
    if mixed:
        return '；'.join(mixed)
    paper = source_text(task.get('_semantic_items') or {}) or task.get('_reading_context') or '\n'.join(task_pages(payload, task))
    return check(task, body, paper, settings) or _local_fact_note(payload, task, body, settings)
