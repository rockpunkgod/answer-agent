"""Question-only projection of the observed ZYB mainPageInfo schema.

Read tidInfo.question.content, never neighboring answer/analysis/VIP branches.
HTML structure and printed option order are preserved. A complete structure is
an extraction fact, not a claim that this reference matches the student's image.
"""
from hashlib import sha256
from html.parser import HTMLParser
import re

MAX_QUESTION_CHARS = 40000
MAX_CANDIDATES = 2
_NUMBER = re.compile(r'(?m)^\s*(?:\((\d{1,3})\)|（(\d{1,3})）|(\d{1,3})[.、．)])\s*')
_OPTION = re.compile(r'(?<!\S)([A-G])[.、．:：)]\s*')


class _QuestionHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.ignored = 0
        self.has_image = False

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            self.ignored += 1
        if self.ignored:
            return
        if tag in ('p', 'div', 'br', 'tr', 'li'):
            self.parts.append('\n')
        elif tag in ('td', 'th'):
            self.parts.append('\t')
        elif tag == 'img':
            self.has_image = True
        elif tag == 'span' and 'tkspec-fill-blank-underline' in dict(attrs).get('class', '').split():
            # The actual HTML renders an empty underlined blank with CSS.
            # Preserve that visible blank, without inventing a printed number.
            self.parts.append(' ____ ')

    def handle_endtag(self, tag):
        if tag in ('script', 'style') and self.ignored:
            self.ignored -= 1
            return
        if not self.ignored and tag in ('p', 'div', 'tr', 'li'):
            self.parts.append('\n')

    def handle_data(self, value):
        if not self.ignored:
            self.parts.append(value)

    def text(self):
        return '\n'.join(' '.join(line.replace('\x00', '').split())
                         for line in ''.join(self.parts).splitlines() if line.strip())


def _structure(text):
    starts = list(_NUMBER.finditer(text))
    questions = []
    missing = []
    for index, start in enumerate(starts):
        end = starts[index+1].start() if index+1 < len(starts) else len(text)
        block = text[start.end():end].strip()
        number = next(value for value in start.groups() if value is not None)
        labels = list(_OPTION.finditer(block))
        if ''.join(m[1] for m in labels) not in ('ABCD', 'ABCDEFG'):
            missing.append('question:' + number + ':complete_options')
            continue
        options = {m[1]: block[m.end():labels[i+1].start() if i+1 < len(labels) else len(block)].strip()
                   for i, m in enumerate(labels)}
        if not all(options.values()):
            missing.append('question:' + number + ':nonempty_options')
            continue
        questions.append(dict(number=number, source_ordinal=index+1, stem=block[:labels[0].start()].strip(),
                              options=options, option_order=[m[1] for m in labels]))
    passage = text[:starts[0].start()].strip() if starts else text
    if not starts:
        labels = list(_OPTION.finditer(text))
        if labels and len(labels) % 4 == 0 and ''.join(m[1] for m in labels) == 'ABCD' * (len(labels)//4):
            passage = text[:labels[0].start()].strip()
            for offset in range(0, len(labels), 4):
                group = labels[offset:offset+4]
                options = {m[1]: text[m.end():labels[offset+i+1].start()
                           if offset+i+1 < len(labels) else len(text)].strip()
                           for i, m in enumerate(group)}
                if all(options.values()):
                    questions.append(dict(number=None, source_ordinal=offset//4+1, stem='',
                                          options=options, option_order=list('ABCD')))
            missing.append('printed_question_numbers')
    if not questions:
        missing.append('numbered_questions')
    if not passage:
        missing.append('reading_material')
    numbers = [q['number'] for q in questions if q['number'] is not None]
    if len(numbers) != len(set(numbers)):
        missing.append('unique_printed_numbers')
    blanks = len(re.findall(r'_{2,}', passage))
    if questions and all(not q['stem'] for q in questions) and blanks != len(questions):
        missing.append('all_cloze_blank_contexts')
    return dict(passage=passage, questions=questions, missing_fields=missing,
                text_structure_complete=not missing, blank_count=blanks)


def question_candidates(decoded):
    pages = decoded.get('mainPageInfo') if isinstance(decoded, dict) else None
    if not isinstance(pages, list):
        return []
    found, seen = [], set()

    def walk(node, path, depth=0):
        if depth > 6 or len(found) >= MAX_CANDIDATES:
            return
        if isinstance(node, list):
            for index, item in enumerate(node[:30]):
                walk(item, path + '[' + str(index) + ']', depth+1)
        elif isinstance(node, dict):
            for name in ('tidInfo', 'tidInfoDx'):
                info = node.get(name)
                question = info.get('question') if isinstance(info, dict) else None
                content = question.get('content') if isinstance(question, dict) else None
                if not isinstance(content, str) or not content.strip() or len(content) > 200000:
                    continue
                parser = _QuestionHTML()
                parser.feed(content)
                parser.close()
                text = parser.text()
                if not 8 <= len(text) <= MAX_QUESTION_CHARS:
                    continue
                digest = sha256(text.encode('utf8')).hexdigest()
                if digest in seen:
                    continue
                seen.add(digest)
                structured = _structure(text)
                if parser.has_image or question.get('picList'):
                    structured['missing_fields'].append('reference_image_content_unverified')
                    structured['text_structure_complete'] = False
                found.append(dict(hint_id='zyb-text:' + digest, source_path=path + '.' + name + '.question.content',
                    text=text, text_sha256=digest, **structured))
                if len(found) >= MAX_CANDIDATES:
                    break

    walk(pages, 'decoded.mainPageInfo')
    return found


def answer_keys(decoded, candidates):
    """{hint_id: answer text} from the same tidInfo as each candidate.

    For checking the program's answers afterwards only (docs/manual-reply-zyb-u2-scheduler.md §2.5);
    never given to the answering model. question_candidates itself stays question-only.
    """
    keys = {}
    pages = decoded.get('mainPageInfo') if isinstance(decoded, dict) else None
    for c in candidates or []:
        m = re.fullmatch(r'decoded\.mainPageInfo((?:\[\d+\]){1,6})\.(tidInfo(?:Dx)?)\.question\.content', c.get('source_path', ''))
        if not m or not isinstance(pages, list):
            continue
        node = pages
        try:
            for index in re.findall(r'\[(\d+)\]', m.group(1)):
                node = node[int(index)]
            info = node[m.group(2)]
        except (IndexError, KeyError, TypeError):
            continue
        if not isinstance(info, dict):
            continue
        text = ''
        analysis = info.get('analysis') if isinstance(info.get('analysis'), dict) else {}
        for branch in ('dynAnalysis', 'aiAnalysis'):
            value = analysis.get(branch).get('answer') if isinstance(analysis.get(branch), dict) else None
            if isinstance(value, str) and value.strip():
                text = value.strip()
                break
        if not text and isinstance(info.get('answer'), list):
            parser = _QuestionHTML()
            parser.feed(' '.join(a['content'] for a in info['answer'] if isinstance(a, dict) and isinstance(a.get('content'), str)))
            parser.close()
            text = parser.text().strip()
        if text:
            keys[c['hint_id']] = text[:4000]
    return keys


def answer_analyses(decoded, candidates):
    """{hint_id: Zuoyebang's worked analysis} from the same tidInfo as each candidate.

    Per blank it gives the sentences around it, the reasoning and the answer,
    so a differently numbered version can still be matched blank by blank
    (11-22 #95). Like answer_keys: for the answer check only (pipeline._check_key),
    never given to the answering model.
    """
    found = {}
    pages = decoded.get('mainPageInfo') if isinstance(decoded, dict) else None
    for c in candidates or []:
        m = re.fullmatch(r'decoded\.mainPageInfo((?:\[\d+\]){1,6})\.(tidInfo(?:Dx)?)\.question\.content', c.get('source_path', ''))
        if not m or not isinstance(pages, list):
            continue
        node = pages
        try:
            for index in re.findall(r'\[(\d+)\]', m.group(1)):
                node = node[int(index)]
            info = node[m.group(2)]
        except (IndexError, KeyError, TypeError):
            continue
        analysis = info.get('analysis') if isinstance(info, dict) and isinstance(info.get('analysis'), dict) else {}
        for branch in ('dynAnalysis', 'aiAnalysis'):
            value = analysis.get(branch).get('analyze') if isinstance(analysis.get(branch), dict) else None
            if isinstance(value, str) and value.strip():
                text = re.sub(r'<[^>]+>', ' ', value)
                found[c['hint_id']] = re.sub(r'[ \t]+', ' ', text).strip()[:6000]
                break
    return found


def validate_candidates(items):
    """Validate the frozen projection again before passing it to DeepSeek."""
    if not isinstance(items, list) or len(items) > MAX_CANDIDATES:
        raise ValueError('ZYB_QUESTION_CANDIDATES_INVALID')
    seen = set()
    for item in items:
        if (not isinstance(item, dict) or set(item) != {'hint_id', 'source_path', 'text', 'text_sha256',
                'passage', 'questions', 'missing_fields', 'text_structure_complete', 'blank_count'}
                or not isinstance(item['text'], str) or not 8 <= len(item['text']) <= MAX_QUESTION_CHARS
                or sha256(item['text'].encode('utf8')).hexdigest() != item['text_sha256']
                or item['hint_id'] != 'zyb-text:' + item['text_sha256']
                or item['text_sha256'] in seen
                or not re.fullmatch(r'decoded\.mainPageInfo(?:\[\d+\]){1,6}\.tidInfo(?:Dx)?\.question\.content', item['source_path'])):
            raise ValueError('ZYB_QUESTION_CANDIDATES_INVALID')
        expected = _structure(item['text'])
        for key in ('passage', 'questions', 'blank_count'):
            if item[key] != expected[key]:
                raise ValueError('ZYB_QUESTION_STRUCTURE_CHANGED')
        missing = expected['missing_fields']
        if item['missing_fields'] not in (missing, missing + ['reference_image_content_unverified']):
            raise ValueError('ZYB_QUESTION_COMPLETENESS_CHANGED')
        if type(item['text_structure_complete']) is not bool or item['text_structure_complete'] != (not item['missing_fields']):
            raise ValueError('ZYB_QUESTION_COMPLETENESS_CHANGED')
        seen.add(item['text_sha256'])
