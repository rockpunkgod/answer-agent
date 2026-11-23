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
    return check(task, body, paper, settings)
