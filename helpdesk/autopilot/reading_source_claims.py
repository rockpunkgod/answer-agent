"""Restore a source detail only where the selected, transcribed original proves it."""
import re

from .common import question_numbers
from .semantic_review import reading_transcript, review_kind


def _reported(text, start, end):
    prefix = re.split(r'[。！？\n]', text[:start])[-1]
    block = text[:start].rsplit('\n\n', 1)[-1]
    rest = text[end:].lstrip('”」』" ')
    if (re.search(r'如果|假[如设]|是不是|是否|误以为|不能说|并非|不是说|(?:上次|之前|曾经|学生|你|有人|同学|选项)[^。！？\n]{0,15}(?:说|写|认为|问|以为)', prefix)
            or block.rfind('“') > block.rfind('”') or block.rfind('「') > block.rfind('」')):
        return True
    return bool(re.search(r'^[^。！？\n]{0,80}[？?]', rest)
                or re.match(r'[”」』"，,。：: ]*(?:这(?:种|个)?(?:说法|判断|定位|表述))?'
                            r'(?:不成立|不对|有误|错误|是错的|(?:并)?不准确)', rest))


def _replace(text, pattern, replacement):
    return re.sub(pattern, lambda m: m[0] if _reported(text, *m.span()) else m.expand(replacement), text, flags=re.I)


def _accuracy(body, paragraphs):
    source = '\n'.join(paragraphs)
    achieved = re.search(r'\bachieved (\d{1,3})% accuracy\b', source, re.I)
    if not achieved:
        return body, []
    rate = achieved[1]
    if not re.search(rf'\boften fell far short of that {rate}\s*%? maximum accuracy rating\b', source, re.I):
        return body, []
    changed = _replace(body, rf'(?:^|(?<=[。！？\n]))(?:BCI|(?:这个|这套|该)?系统)\s*(?:离|距离)\s*{rate}\s*[%％]\s*'
                       r'(?:这个|这一)?最高准确率(?:还|仍然)?(?:差得远|相差很远)',
                       f'这套系统的准确率曾达到 {rate}%，但实际表现常常远低于这个数值')
    notes = ['已区分曾达到的准确率和经常低于该值的实际表现'] if changed != body else []
    for claim, evidence, label in (
            (r'看第[一二三四五六七八九1-9]段(?=。系统把传感器植入运动皮层)', 'implanting sensors in the motor cortex', '传感器植入'),
            (r'第[一二三四五六七八九1-9]段(?=更进一层。[^。]{0,35}脑信号有重叠[^。]{0,20}概率计算)', 'through probability calculations', '概率计算')):
        actual = [n for n, p in enumerate(paragraphs, 1) if evidence in p.lower()]
        if len(actual) == 1 and actual[0] <= 9:
            right = '一二三四五六七八九'[actual[0]-1] + str(actual[0])
            wrong_position = claim.replace('第[', f'第(?![{right}]段)[')
            corrected = _replace(changed, wrong_position, ('看' if claim.startswith('看') else '') + f'第{actual[0]}段')
            if corrected != changed:
                notes.append(f'已将{label}定位在第{actual[0]}段')
            changed = corrected
    return changed, notes


def _street_locations(body, sheet):
    p = sheet['paragraphs']
    if (len(p) != 5 or 'rush' in p[0].lower() or not all(x in p[0].lower() for x in ('pedestrian', 'pack them into the car'))
            or 'not just rush through' not in p[2].lower()
            or not all(x in p[-1].lower() for x in ('roads that help us rush', 'the true costs'))):
        return body, []
    first = r'(?:首段|第一段)'
    # The historical explanations mixed two paragraphs within one sentence:
    # investment and costs are in the closing, while the children are in the opening.
    repairs = (
        (first + r'(?:说|写的?是)(?:我们花(?:了)?(?:很多)?钱修路让人快速通过|道路投资帮我们\s*rush(?: through)?)'
                 r'[，,]\s*(?:我们)?(?:却|但)没(?:有)?(?:算|计算)(?:真正|真实)(?:成本|代价)[，,]'
                 r'(?P<opening>(?:行人|孩子)[^。！？\n]{1,100}(?:接送|用车送|塞进车里))',
         r'首段写的是\g<opening>。作者在末段才把这个现象与道路投资和快速通行的代价联系起来'),
        (first + r'(?:是|写的?是)\s*we invest a lot in roads that help us rush(?: through)?'
                 r'(?:[，,]这是文章一开篇就立起来的批评对象)?',
         '末段开头写 We invest a lot in roads that help us rush，随后作者追问快速通行的代价'),
        (r'rush\s*(?:只抓了|仅抓住了)' + first + r'快速通过这个局部词',
         'rush 对应第三段 Jane Jacobs 所说的 not just rush through，也呼应末段对道路投资的反思'),
        (r'rush\s*在' + first + r'(?=和\s*Jane Jacobs[^。！？\n]{0,110}跨段重复)', 'rush 在末段'),
        (r'而不是\s*not just rush through', '而不能只让人匆匆穿过（not just rush through）'),
    )
    changed = body
    for pattern, correct in repairs:
        changed = _replace(changed, pattern, correct)
    # For the opening-paragraph question, traffic volume supports parents driving
    # children. It does not say cars are frequently stuck in a traffic jam.
    row = sheet['questions'].get('28', {})
    if ('paragraph 1' in row.get('stem', '') and row.get('options', {}).get('A') == 'Cars often get stuck on the road.'):
        blocks = re.split(r'(\n\s*\n)', changed)
        for i in range(0, len(blocks), 2):
            if not re.search(r'(?:第\s*)?28\s*题', blocks[i]):
                continue
            blocks[i] = _replace(blocks[i], r'A说车经常堵在路上[，,]原文是\s*rush through[，,]不是堵车|'
                                 r'A把\s*rush\s*读成了堵车[，,]方向就不对',
                                 'A 说车经常堵在路上。首段的 too much traffic 说明家长担心步行上学不安全，不能推出经常堵车')
        changed = ''.join(blocks)
    notes = ['已按首段步行上学、第三段记者引语和末段道路投资的原文区分证据来源'] if body != changed else []
    row = sheet['questions'].get('30', {})
    if ('campaigns in Australia' in row.get('stem', '') and row.get('options', {}).get('C') == 'They won government support.'
            and 'Although these campaigns were widespread' in p[3] and 'redesigned around the needs of the motor car' in p[3]):
        blocks = re.split(r'(\n\s*\n)', changed)
        for i in range(0, len(blocks), 2):
            if not re.search(r'(?:第\s*)?30\s*题', blocks[i]):
                continue
            revised = _replace(blocks[i], r'C\s*(?:项)?说(?:这些运动)?(?:赢得|得到|获得)(?:了)?政府(?:的)?支持[，,]\s*'
                               r'(?:这)?(?:与|和)后文城市仍被(?:重新?设计|改造)(?:的事实)?(?:相)?矛盾',
                               'C 说这些运动赢得了政府支持。第四段交代的是多数城市仍围绕汽车重新设计，由此可推断运动成效有限；这句话没有交代政府的态度')
            if revised != blocks[i]:
                blocks[i] = revised
                notes.append('已按第30题区分运动成效与政府态度，排除 C 的理由是缺少依据')
        changed = ''.join(blocks)
    return changed, notes


def repair_source_claims(payload, task, body):
    if review_kind(task) != '阅读理解' or not body:
        return body, []
    selected = set(task.get('images') or [])
    photos = [p for p in payload.get('image_catalog') or [] if p.get('image_number') in selected]
    if not selected or {p['image_number'] for p in photos} != selected:
        return body, []
    numbers = {str(n) for n in question_numbers(str(task.get('targets') or ''))}
    sheet = reading_transcript(photos, numbers)
    if not sheet:
        return body, []
    body, accuracy = _accuracy(body, sheet['paragraphs'])
    body, street = _street_locations(body, sheet)
    return body, accuracy + street
