"""Bind a deictic option question to the student's photographs, asking when several numbers are visible."""
import json
import re

from .common import question_numbers, quoted_text


STEM = re.compile(r'(?im)^[ \t]*(\d{1,3})(?:\s*[.．、)]\s*|\s+)((?:which|what|how|when|where|who|why|according|the underlined)\b[^\n?？]*[?？])')
NUMBER = re.compile(r'(?im)^[ \t]*(\d{1,3})(?:[.．、)]\s*|\s+)(?=[A-Za-z])')


def _single_stem(photo):
    text = photo.get('text') or ''
    stems = list(STEM.finditer(text))
    if len(stems) != 1 or len(set(NUMBER.findall(text))) != 1:
        return None
    return stems[0]


def _options(words):
    """None means this message does not need a photographed question number."""
    if (not re.search(r'这(?:一?道)?题|这一题|这两个选项', words) or question_numbers(words)
            or re.search(r'上次|上一题|还有|另外|所有|全部|整篇', words)):
        return None
    m = re.search(r'(?<![a-z])([a-d])[\s、，,和与或跟/]*([a-d])(?![a-z])', words, re.I)
    if m and m[1].lower() != m[2].lower():
        return '、'.join(s.upper() for s in m.groups())
    single = re.search(r'(?:[不没]?选|选项)\s*([a-d])(?![a-z])|(?<![a-z])([a-d])\s*选项', words, re.I)
    if single:
        return (single[1] or single[2]).upper()
    if re.fullmatch(r'(?:老师[，, ]*)?(?:可以|麻烦|请)?这(?:一?道)?题(?:怎么(?:做|选|讲)|(?:能|可以)?(?:给我)?讲(?:一)?下|不会)[吗呀啊。！!？?\s]*', words):
        return ''
    return None


def _clarify(photos, letters, candidate=''):
    state = dict(photo_ids=[p['id'] for p in photos], options=letters, candidate=candidate)
    subject = f'的 {letters} 选项' if letters else ''
    if candidate:
        text = f'你想问的是近照上第{candidate}题{subject}吗？回我一个题号就行。'
    else:
        text = f'你想问的是第几题{subject}呀？把题号发我就行。'
    text += '如果题号或选项没拍全，可以单独拍一下那一题，把题号、题干和选项一起拍进去。'
    return dict(reply=text, state=state)


def _task(photos, number, letters):
    stems = [m[2] for p in photos for m in STEM.finditer(p.get('text') or '') if m[1] == number]
    if len(set(stems)) != 1:
        return None
    subject = f'的 {letters} 选项' if letters else ''
    return dict(task=dict(type='阅读理解', material=f'第{number}题 {stems[0]}', targets=number,
                          images=[p['image_number'] for p in photos],
                          focus=f'学生问第{number}题{subject}。对照本题原文讲解，不把圈画当作标准答案。'))


def decision(question):
    if (question.get('context_plan') or {}).get('manual_kind'):
        return None
    current = [p for p in question.get('parts') or [] if p.get('role') in ('student', None)]
    texts = [p for p in current if p.get('kind') == 'text']
    if any(p.get('quoted') or quoted_text(p.get('text') or '') for p in texts):
        return None
    words = ' '.join(p.get('student_text') or p.get('text') or '' for p in texts).strip()
    ids = {p['id'] for p in current if p.get('kind') == 'image' and p.get('id') is not None}
    catalog = question.get('image_catalog') or []
    fresh = [p for p in catalog if p.get('id') in ids]
    # A short confirmation refers only to the last delivered turn for this student.
    history = question.get('history') or []
    last = history[-1] if history else {}
    if last.get('kind') == '确认题号' and (last.get('status') == 'SENT' and not last.get('partial') or last.get('delivered')):
        context = last.get('context_plan') or {}
        if isinstance(context, str):
            try:
                context = json.loads(context)
            except ValueError:
                return None
        state = context.get('choice_location') or {} if isinstance(context, dict) else {}
        if not isinstance(state, dict) or 'options' not in state:
            return None
        named = re.fullmatch(r'(?:老师[，,\s]*)?(?:我(?:想)?问(?:的)?(?:是)?|是|就(?:是)?)?\s*第?\s*(\d{1,3})\s*(?:小?题)?[呀啊的，。.!！\s]*', words)
        yes = re.fullmatch(r'(?:是的?|对的?|没错|就是这(?:一)?[道题]+)[呀啊，。.!！\s]*', words)
        new_stem = _single_stem(fresh[0]) if len(fresh) == 1 and (not words or re.fullmatch(r'这(?:一)?[道题张]+[。！!]?|重拍的', words)) else None
        number = ''
        if named:
            number = named[1]
        elif yes:
            number = state.get('candidate')
        elif new_stem:
            number = new_stem[1]
        original_ids = state.get('photo_ids') or []
        photos = [p for p in catalog if p.get('id') in original_ids or p.get('id') in ids]
        if number and photos:
            relevant = [p for p in photos if not (m := _single_stem(p)) or m[1] == number]
            found = _task(relevant, number, state['options'])
            if found:
                return found
            if not fresh and named:
                # Other task types and unclear stems go through normal planning using the student's explicit number.
                return None
        if (fresh and not words) or yes:
            return _clarify(photos, state['options'], '')
    letters = _options(words)
    if letters is None or not fresh:
        return None
    proposed = {m[1] for p in fresh if (m := _single_stem(p))}
    numbers = {n for p in fresh for n in NUMBER.findall(p.get('text') or '')}
    candidate = next(iter(proposed)) if len(proposed) == 1 else ''
    if candidate and numbers == {candidate}:
        return _task(fresh, candidate, letters)
    return _clarify(fresh, letters, candidate)

