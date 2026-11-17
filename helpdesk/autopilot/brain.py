"""DeepSeek calls: decide whether a message batch is a question, then answer it
with the ANSWER course skill for that question type."""
import json
import logging
from pathlib import Path
import re
import time
import urllib.error
import urllib.request

log = logging.getLogger('autopilot')

TYPES = ['阅读理解', '七选五', '完形填空', '语法填空', '应用文', '读后续写', '方法问答', '其他英语问题']

SKILL_FILES = {
    '阅读理解': ['gaokao-english/SKILL.md', 'gaokao-english/references/delivery-contract.md',
             'gaokao-english/references/reading-comprehension.md'],
    '七选五': ['gaokao-english/SKILL.md', 'gaokao-english/references/delivery-contract.md',
            'gaokao-english/references/seven-five.md'],
    '完形填空': ['gaokao-english/SKILL.md', 'gaokao-english/references/delivery-contract.md',
             'gaokao-english/references/cloze.md'],
    '语法填空': ['gaokao-grammar-fill/SKILL.md', 'gaokao-grammar-fill/references/grammar-fill.md'],
    '应用文': ['gaokao-writing/SKILL.md', 'gaokao-writing/references/application-writing-and-correction.md'],
    '读后续写': ['gaokao-writing/SKILL.md', 'gaokao-writing/references/continuation-writing-and-correction.md'],
    '方法问答': ['gaokao-english/SKILL.md', 'gaokao-english/references/delivery-contract.md',
             'gaokao-english/references/router.md'],
    '其他英语问题': ['gaokao-english/references/delivery-contract.md'],
}

CLASSIFY_PROMPT = """你在高考英语答疑群里帮老师分拣学生消息。根据学生发来的文字和图片识别文字，判断：
1. needs_answer：这是不是需要老师讲解/解答的英语学习问题（发题求讲、问为什么选某项、问方法等为 true；“谢谢老师”“好的”“收到”、闲聊、表情、通知为 false）。只有图片没有文字、但图片是英语题目，也视为 true。
2. type：从 {types} 中选一个最贴切的题型。
3. targets：学生具体问了哪些题号或空号（没说就填“全部”）。
只输出 JSON：{{"needs_answer": true/false, "type": "...", "targets": "...", "reason": "一句话"}}"""

ANSWER_PREAMBLE = """你是开明致学高考英语的答疑老师，现在在企业微信答疑群里回复一位学生。
下面是本题型的课程 Skill 原文，讲题方法、顺序和交付格式都以它为准：

{skills}

额外要求：
- 题目来自学生照片的 OCR 识别，可能有错字、串行或缺字，先在心里把题面还原好再讲；看不清的地方直接说明哪里看不清，请学生补拍，不要编造。
- 只讲学生问到的题号/空号；学生没指定时按题型要求讲完整。
- 只输出要发给学生的消息正文：纯文本，不要 Markdown（不要 #、*、表格、代码块），不要分点编号罗列。
- 讲解分成多个自然段，每段讲清一个步骤或一个判断，一般 2 到 4 句、不超过 200 字，段与段之间空一行；每个自然段会作为一条消息单独发出。
- 最后单独一段以【汇总】开头，按原题号列出答案，例如：【汇总】12 D supported，14 B medicine。这一段只给老师核对，不会发给学生；正文里每道题的结论必须和汇总一致。
- 总长度控制在 {limit} 字以内。"""


class ModelError(RuntimeError):
    pass


class DeepSeek:
    def __init__(self, settings):
        self.settings = settings
        self._skill_cache = {}

    # ---- transport ---------------------------------------------------
    def _chat(self, model, messages, *, json_mode=False, timeout=300, attempts=4):
        key = self.settings.deepseek_key()
        if not key:
            raise ModelError('DEEPSEEK_API_KEY_MISSING')
        body = dict(model=model, messages=messages, stream=False)
        if json_mode:
            body['response_format'] = {'type': 'json_object'}
        payload = json.dumps(body, ensure_ascii=False).encode('utf-8')
        url = self.settings.deepseek_base_url.rstrip('/') + '/chat/completions'
        delay = 5
        last = None
        for attempt in range(attempts):
            request = urllib.request.Request(url, data=payload, method='POST', headers={
                'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key})
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    value = json.loads(response.read().decode('utf-8'))
                content = value['choices'][0]['message'].get('content') or ''
                if content.strip():
                    return content
                last = 'EMPTY_COMPLETION'
            except urllib.error.HTTPError as error:
                last = f'HTTP_{error.code}'
                if error.code in (400, 401, 402, 403, 422):
                    raise ModelError(last) from None
            except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError) as error:
                last = type(error).__name__
            log.warning('DeepSeek %s attempt %d failed: %s', model, attempt + 1, last)
            if attempt + 1 < attempts:
                time.sleep(delay)
            delay *= 3
        raise ModelError(last or 'DEEPSEEK_FAILED')

    # ---- prompts -----------------------------------------------------
    def ping(self):
        """Cheap round trip used by the settings page."""
        return self._chat(self.settings.classify_model, [{'role': 'user', 'content': '回复：ok'}], timeout=30, attempts=1)

    def skills(self, kind):
        if kind not in self._skill_cache:
            from .config import bundle_dir
            roots = [Path(self.settings.skill_root), bundle_dir() / 'skills']
            parts = []
            for relative in SKILL_FILES.get(kind, SKILL_FILES['其他英语问题']):
                for root in roots:
                    try:
                        parts.append(f'--- {relative} ---\n' + (root / relative).read_text(encoding='utf-8'))
                        break
                    except OSError:
                        continue
                else:
                    log.warning('skill file missing: %s', relative)
            self._skill_cache[kind] = '\n\n'.join(parts) or '（课程 Skill 文件不可用，按高考英语常规讲法回答。）'
        return self._skill_cache[kind]

    @staticmethod
    def material(question):
        lines = [f'学生：{question["student"]}']
        for index, part in enumerate(question['parts'], 1):
            if part['kind'] == 'image':
                lines.append(f'[图片{index} 识别文字]\n{part["text"] or "（图片文字未能识别）"}')
            else:
                lines.append(f'[学生文字] {part["text"]}')
        if question.get('history'):
            lines.append('[此前与该学生的答疑记录，供追问参考]')
            for item in question['history']:
                lines.append(f'学生问：{item["question"][:600]}\n老师答：{item["answer"][:1500]}')
        return '\n\n'.join(lines)

    def classify(self, question):
        prompt = CLASSIFY_PROMPT.format(types='、'.join(TYPES))
        raw = self._chat(self.settings.classify_model, [
            {'role': 'system', 'content': prompt},
            {'role': 'user', 'content': self.material(question)[:12000]}], json_mode=True, timeout=90)
        try:
            value = json.loads(raw)
        except ValueError:
            match = re.search(r'\{.*\}', raw, re.S)
            value = json.loads(match.group(0)) if match else {}
        kind = value.get('type') if value.get('type') in TYPES else '其他英语问题'
        return dict(needs_answer=bool(value.get('needs_answer', True)), type=kind,
                    targets=str(value.get('targets') or '全部'), reason=str(value.get('reason') or ''))

    def answer(self, question, kind, targets):
        system = ANSWER_PREAMBLE.format(skills=self.skills(kind), limit=3000)
        user = self.material(question) + f'\n\n题型：{kind}；学生要讲：{targets}。请直接写出回复学生的消息。'
        text = self._chat(self.settings.answer_model, [
            {'role': 'system', 'content': system}, {'role': 'user', 'content': user}], timeout=600)
        return clean_reply(text)


def clean_reply(text):
    text = re.sub(r'```.*?```', '', text, flags=re.S)
    text = re.sub(r'^\s{0,3}#{1,6}\s*', '', text, flags=re.M)
    text = text.replace('**', '').replace('__', '')
    text = re.sub(r'^\s*[-*•]\s+', '', text, flags=re.M)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()
