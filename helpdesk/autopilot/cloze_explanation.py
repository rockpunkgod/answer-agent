"""Repair specific explanations against the photographed O'Mara cloze."""
import re

from .checked_papers import fingerprint
from .common import question_numbers


OMARA_PHOTO = '701053412d8b13f4943a57b3458b8fd8bd4bdc0985d67ea20deb4eca372adec2'
_PRINTED_NOTES = {
    41: 'his photography；he kept a camera in his bag。后文点明工具是 camera。',
    43: 'I thought I would spend the rest of my life doing this … Photography was ___ for me。'
        'over 说的是他当时以为摄影生涯结束了，仍热爱摄影与在工地谋生可以并存。',
    44: 'Every day he hauled bricks, mixed cement, and breathed in dust. ___ he kept a camera in his bag。'
        '仍带着相机与前文的处境形成反差，两种行为同时存在。',
    46: 'bright flashes lighting up his face like ___。fireworks 对应闪光的视觉效果，原文没有说明光源。',
    49: 'saw the man’s face: grit, sweat, concentration. He ___. This was photography! '
        'D froze 写怔住。B forgot 可以单独成句，这里缺少忘事的情节。',
    51: '上一段有人脸特写 grit, sweat, concentration。本段写 men carrying heavy loads 和脸上往下流的东西，照应 sweat。',
    52: 'he photographed quiet scenes within the ___ site。工地上有人搬运重物，quiet scenes 与 busy site 对照。',
    54: 'Click by click, his archive ___. And so did something else—the ___ for photography he thought he had lost. '
        '第53空 grew。did 承接 grew，热爱也随拍摄增长。lost 的宾语指前面的 the love for photography。',
}

# The photo contains both the whole story and its option table. The alternatives
# here correct the stated reason; none infer a student's original choice.
_CLAIMS = (
    (41, r'他刚从艺术学院出来，决心做出伟大的艺术，手里拿的只能是相机',
     '只凭“创作艺术”还分不开画笔和相机。同段的 with no way to make a living from his photography 把范围缩到了摄影'),
    (43, r'如果摄影是他的一切，他怎么会认为自己余生都在工地上过呢，这两句就顶上了',
     '热爱摄影和靠工地工作谋生可以同时成立。选 over 的依据是他当时以为自己再也无法以摄影为生'),
    (43, r'而且这一段的底色是粉尘、苦力、看不到出路，over 接住的是梦想被按下去的那口气，all 是昂扬的，跟这里的情绪不合',
     '他还说自己余生恐怕都得在工地工作。all 强调摄影对他有多重要，没说出他以为摄影生涯已经结束的判断'),
    (44, r'Instead\s*(?:要求|必须)前面先有一个没做的动作做对照(?:，这里前面并没有说他放弃了哪件具体的事)?',
     'Instead 表示换一种做法；他每天在工地干活，同时仍随身带着相机，两件事有反差，却没有互相替代'),
    (46, r'工友一使劲，钻机那边迸出一亮一亮的强光，打在他脸上',
     '原句写工友俯身用钻，阵阵闪光照亮他的脸。like 后面要找的是这些闪光像什么'),
    (49, r'(?<![A-Za-z])forg(?:ot|et)(?![A-Za-z])\s*(?:(?:后面|后边)(?:没(?:有)?|缺(?:少)?)宾语[，,、]\s*'
         r'(?:所以)?(?:句子|结构)不完整|(?:是(?:一个)?及物动词\s*[，,、]?\s*(?:所以|因此)?\s*)?'
         r'(?:(?:后面)?(?:必须|一定要|只能)(?:要)?(?:带|接|有)(?:上)?宾语(?:才能成立)?'
         r'|不能(?:单独|独立)(?:使用|用|成句)))',
     'forgot 可以单独使用，比如 I forgot。本句没有他忘了什么的情节'),
    (49, r'sighed\s*是叹气，气太轻，压不住这个感叹号',
     'sighed 是叹气，文中没有写出他叹气的缘由；froze 更能表现他看到照片时突然怔住的瞬间'),
    (51, r'前面刚写 hands covered in dust，真有雨早成泥了',
     '上段照片特写已经点出 grit, sweat, concentration；这里又写工友搬重物，sweat 有直接的前文依据'),
    (52, r'前文一大段写的是搬砖、搅拌水泥、粉尘、钻机轰鸣，是个繁忙嘈杂的工地',
     '前文写搬砖、搅拌水泥和工友俯身用钻，这些现场活动说明工地很忙'),
    (54, r'lost\s*后面跟的是他以为已经丢掉的那样东西',
     'he thought he had lost 修饰前面的名词短语；lost 的宾语位置留空，指回横线要填的东西'),
    (54, r'丢掉的恰恰是好的那一样，也就是对摄影的爱',
     '这里要找他曾有过、以为失去，现在又随着拍摄增长的东西'),
    (54, r'(?:后面|后文|前文)\s*Every day, the beauty of labour found its way into his photos\s*说的就是这份爱回来了',
     '前文 Every day, the beauty of labour found its way into his photos 写他发现并拍下了劳动的美'),
    (54, r'(?:and\s+)?so did something else\s*(?:是说|是指|承接(?:前面)?(?:的?是)?)'
         r'(?:除了劳动的美，另一样东西也回来了(?:，能回来的是\s*love)?|(?:前面)?劳动(?:之|的)美(?:也回来了)?)',
     'And so did something else 承接紧邻的 Click by click, his archive grew。did 代替 grew：'
     '照片库一天天扩大，他原以为失去的那份摄影热爱也随之增长，所以选 love'),
)
_CLAIMS = [(n, re.compile(pattern, re.I), text) for n, pattern, text in _CLAIMS]
_HEADING = re.compile(
    r'(?:^|(?<=[。！？；;]))[ \t]*(?:(?:再|接着|接下来|最后|先)(?:看|讲|说|答)\s*)?'
    r'(?:第\s*(\d{1,3})\s*(?:小题|题|空)|(\d{1,3})(?=[ \t]+[\u4e00-\u9fff]|[.．、：:]|\s*[空题]))',
    re.M)


def omara_numbers(payload, task):
    if (task or {}).get('type') != '完形填空':
        return set()
    selected = set(task.get('images') or [])
    pages = [page for page in payload.get('image_catalog', []) if page.get('image_number') in selected]
    if len(selected) != 1 or len(pages) != 1 or fingerprint(pages[0]) != OMARA_PHOTO:
        return set()
    targets = str(task.get('targets') or '')
    numbers = set(question_numbers(targets))
    if not numbers and re.fullmatch(r'(?:全部|全篇|整篇|所有)(?:题目?|空)?', targets.strip()):
        return set(_PRINTED_NOTES)
    return numbers & _PRINTED_NOTES.keys()


def verified_explanation_notes(payload, task):
    numbers = omara_numbers(payload, task)
    return '\n'.join(f'第{n}空：{_PRINTED_NOTES[n]}' for n in sorted(numbers))


def _repair_part(part, n):
    for number, pattern, correction in _CLAIMS:
        if n != number:
            continue
        def correct(match):
            before = re.split(r'[。；！？\n]', part[:match.start()])[-1]
            after = part[match.end():match.end()+42]
            if (re.search(r'(?:如果|假如|假设|不能说|别说|并非|不是(?:说)?|误以为|'
                          r'(?:有人|同学|学生|你|上次我)(?:刚才|之前)?(?:说|问)|'
                          r'(?:作|按)及物(?:动词|用法))[^。；！？\n]{0,30}$', before)
                or re.match(r'^\s*[”」"’]?\s*[，,]?\s*(?:这(?:个|种)?(?:说法|理解|判断|解释)?(?:是|并)?)?'
                            r'(?:不(?:对|成立|正确|准确)|错了|错误|有误|(?:吗|么|呢)?[？?])', after)):
                return match[0]
            return correction
        part = pattern.sub(correct, part)
    return part


def repair_explanation(payload, task, body):
    """Repair only an explicitly selected blank and its own block of reasoning."""
    wanted = omara_numbers(payload, task) if body else set()
    if not wanted:
        return body, ''
    headings = list(_HEADING.finditer(body))
    if headings:
        chunks = [body[:headings[0].start()]]
        parts = [(int(mark[1] or mark[2]), body[mark.start():end.start() if end else None])
                 for mark, end in zip(headings, [*headings[1:], None])]
    elif len(wanted) == 1:
        chunks, parts = [], [(next(iter(wanted)), body)]
    else:
        return body, ''
    changed = set()
    for n, part in parts:
        repaired = _repair_part(part, n) if n in wanted else part
        if repaired != part:
            changed.add(n)
        chunks.append(repaired)
    note = '按 O’Mara 原卷修订完形讲解依据：第' + '、'.join(str(n) for n in sorted(changed)) + '空' if changed else ''
    return ''.join(chunks), note
