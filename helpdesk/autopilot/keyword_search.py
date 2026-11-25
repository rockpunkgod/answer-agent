"""Look up a missed paper by printed keywords. Only photographed text can confirm a result."""
from difflib import SequenceMatcher
from hashlib import sha256
from io import BytesIO
import json
import re
import sqlite3
import time
from urllib.parse import quote, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

from bs4 import BeautifulSoup

from .locking import resource_lock
from .vision import text_key
from .zyb_search_journal import _save

CATALOG = 'https://www.wh111.com'
QUESTION_CATALOG = 'https://www.chujuan.cn/question/search'
SITES = {'www.so.com', 'www.wh111.com', 'm.wh111.com', 'wh111-store.oss-cn-shenzhen.aliyuncs.com',
         'zy.21cnjy.com', 'www.21cnjy.com', 'www.51jiaoxi.com', 'www.gaokao.com'}
SCHOOL = re.compile(r'([\u4e00-\u9fff]{2,16}(?:协作体|联合体|联盟|中学|附中|联考))')
ENGLISH = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)?")
RUBRIC = set("""according answer answers article appropriate author based below best blank blanks bracket brackets
    choose choices complete completion correct correctly directions each exercise following given grammar
    incorrect instructions letter letters numbered numbers options passage passages paragraph paragraphs
    parentheses question questions read reading response select sentence sentences sheet spaces statement
    statements suitable suggested table text understanding underlined which words writing written""".split())
IDENTITY_FIELD = re.compile(r'姓名|班级|考号|学号|手机号|(?:name|class|school|student\s+id)\s*[:：]', re.I)


def _distinctive(phrase):
    words = ENGLISH.findall(phrase)
    return {w.lower() for w in words if len(w) >= 5} - RUBRIC - {
        'after', 'before', 'could', 'first', 'should', 'their', 'there', 'these', 'those', 'would', 'where'}


def keywords(raw, second):
    """Send a printed exam heading or a phrase agreed by independent transcriptions."""
    header = next((line.strip() for line in raw.splitlines()[:3] if len(line) <= 80 and
                   not (IDENTITY_FIELD.search(line) or re.search('同学|老师|学生', line)) and
                   re.search(r'(英语|英語).{0,6}(试题|试卷|考试)', line) and SCHOOL.search(line)), '')
    name = SCHOOL.search(header)
    school = name[1] if name else ''
    tags = re.findall(r'20\d{2}|高[一二三]|期[中末]|月考|[一二三]模', header)
    other = ' '.join(w.lower() for w in ENGLISH.findall(second))
    phrases = []
    if second:
        for line in raw.splitlines():
            if IDENTITY_FIELD.search(line):
                continue
            for run in re.findall(r"(?:[A-Za-z]+[ \t]+){5,}[A-Za-z]+", line):
                words = ENGLISH.findall(run)
                for start in range(0, len(words)-5, 4):
                    phrase = ' '.join(words[start:start+8])
                    if (len(_distinctive(phrase)) >= 2 and
                            ' '+phrase.lower()+' ' in ' '+other+' '):
                        phrases.append(phrase)
    phrase = max(phrases, key=lambda p: (sum(len(w) for w in _distinctive(p)), len(p)), default='')
    other_heading = text_key('\n'.join(second.splitlines()[:4]))
    title = (' '.join([school, *tags, '英语']) if school and tags and school in other_heading
             and all(tag in other_heading for tag in tags) else '')
    return school, tags, title, phrase


def _allowed(url):
    try:
        part = urlsplit(url)
        public_page = part.hostname in SITES or (part.hostname == 'www.chujuan.cn' and part.path == '/question/search')
        return part.scheme == 'https' and public_page and not (part.username or part.password) and part.port in (None, 443)
    except ValueError:
        return False


class _Redirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _allowed(newurl):
            raise ValueError('unsupported source')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _get(url, deadline, limit=2_500_000):
    if not _allowed(url) or time.monotonic() >= deadline:
        raise ValueError('source unavailable')
    with build_opener(_Redirect()).open(url, timeout=min(5, max(.1, deadline-time.monotonic()))) as response:
        data = bytearray()
        while len(data) <= limit and time.monotonic() < deadline:
            chunk = response.read(min(65536, limit+1-len(data)))
            if not chunk:
                return bytes(data)
            data.extend(chunk)
    raise ValueError('source too large or timed out')


def _excerpt(text, raw, second=''):
    """Quote only a source passage visibly shared with the original photo, never a search snippet or key."""
    # Long compilations may hold many exercises. Compare only windows containing a photographed phrase.
    words = list(ENGLISH.finditer(text))
    if not words or not raw:
        return ''
    readings = list(dict.fromkeys(text_key(s) for s in (raw, second) if s))
    for start in range(0, len(words), 120):
        window = text[words[start].start():min(words[min(start+239, len(words)-1)].end(), words[start].start()+6500)]
        offsets, chars = [], []
        for i, char in enumerate(window):
            folded = char.lower()
            if folded.isalnum():
                chars.append(folded)
                offsets.append(i)
        key = ''.join(chars)
        if not any(key[i:i+32] in reading for i in range(0, len(key)-31, 16) for reading in readings):
            continue
        spans, strongest = [], []
        for reading in readings:
            source_runs = []
            for a, _, size in SequenceMatcher(None, key, reading, autojunk=False).get_matching_blocks():
                if size < 32:
                    continue
                left, right = offsets[a], offsets[a+size-1]+1
                # Never turn a fragment of a word into a different printed word.
                while left and left < right and window[left-1:left+1].isalpha():
                    left += 1
                while right < len(window) and right > left and window[right-1:right+1].isalpha():
                    right -= 1
                if len(_distinctive(window[left:right])) < 2:
                    continue
                source_runs.append((a, a+size))
                spans.append((left, right))
            strongest.append(source_runs)
        # A second transcription can establish the long match only if the original OCR also identifies this window.
        direct = strongest[0]
        if not any(b-a >= 150 for a, b in direct) and not any(
                d-c >= 150 and min(b, d)-max(a, c) >= 48
                for runs in strongest[1:] for c, d in runs for a, b in direct):
            continue
        joined = []
        for left, right in sorted(spans):
            if joined and (left <= joined[-1][1] or not window[joined[-1][1]:left].strip()):
                joined[-1] = joined[-1][0], max(joined[-1][1], right)
            else:
                joined.append((left, right))
        return '\n[…]\n'.join(window[a:b].strip() for a, b in joined)
    return ''


def _catalog_pdf(school, tags, deadline):
    address = CATALOG + '/xss/index.php?' + urlencode(dict(q=school, fieldname='_all'))
    doc = BeautifulSoup(_get(address, deadline), 'html.parser')
    for link in doc.select('a[href]'):
        title = link.get_text(strip=True)
        if (school not in title or not all(tag in title for tag in tags) or '英语' not in title or
                '试卷' not in title or 'PDF' not in title.upper() or '免费' not in title):
            continue
        url = urljoin(CATALOG, link['href'])
        page = BeautifulSoup(_get(url, deadline), 'html.parser')
        for button in page.select('a[onclick]'):
            match = re.search(r"'(/e/DownSys/GetDown/\?[^']+)'", button['onclick'])
            if match:
                download = urljoin(CATALOG, match[1])
                return url, download, _get(download, deadline, 10_000_000)
    return None


def _pdf_match(data, raw, deadline, second=''):
    from pypdf import PdfReader
    from .vision import ocr
    reader = PdfReader(BytesIO(data), strict=False)
    count = len(reader.pages)
    if not 1 <= count <= 80:
        return None
    # Start near the grammar section for numbered 56–65 blanks. A page number is only a search hint.
    center = (count-1)//2 if re.search(r'(?<!\d)(?:5[6-9]|6[0-5])(?!\d)', raw) else count//3
    scans = 0
    for index in sorted(range(count), key=lambda i: abs(i-center)):
        if time.monotonic() >= deadline:
            break
        page = reader.pages[index]
        content = page.extract_text() or ''
        if len(content.strip()) < 80 and scans < 3 and len(page.images) == 1:
            scans += 1
            im = page.images[0].image
            if im.width*im.height <= 12_000_000:
                im.thumbnail((1200, 1700))
                content = '\n'.join(row[1] for row in ocr(im, upright=True))
        found = _excerpt(content, raw, second)
        if found:
            return index+1, found
    return None


def _named_material(material, printed):
    from .paper_context import _reading_material_words
    # The exercise may open on a previous photo. Match the task's name against
    # the complete published exercise; only the photographed excerpt is passed on.
    article = ' ' + ' '.join(w.lower() for w in ENGLISH.findall(printed)) + ' '
    for phrase in re.findall(r"[A-Za-z]+(?:['’][A-Za-z]+)?(?:[\s.,!?-]+[A-Za-z]+(?:['’][A-Za-z]+)?)*", material or ''):
        words = ENGLISH.findall(phrase.lower())
        size = min(5, len(words))
        for i in range(len(words)-size+1):
            fragment = ' '.join(words[i:i+size])
            if (' '+fragment+' ' in article and
                    len(_reading_material_words(fragment) - RUBRIC) >= 2):
                return True
        # Short task names can combine the printed place/name and the topic
        # ("Shuxin Town pet economy"). Require both phrases in the same exercise.
        if 4 <= len(words) <= 8:
            for split in range(2, len(words)-1):
                left = ' '.join(words[:split])
                right = ' '.join(words[split:])
                left_words = _reading_material_words(left) - RUBRIC
                right_words = _reading_material_words(right) - RUBRIC
                if (left_words and right_words and len(left_words | right_words) >= 3 and
                        ' '+left+' ' in article and ' '+right+' ' in article):
                    return True
    return False


def _question_catalog(phrase, raw, second, material, deadline):
    url = QUESTION_CATALOG + '?' + urlencode(dict(xd=3, chid=4, content=phrase))
    doc = BeautifulSoup(_get(url, deadline), 'html.parser')
    for script in doc.find_all('script', string=re.compile(r'window\.SearchQuesResult\s*=')):
        data = re.split(r'window\.SearchQuesResult\s*=\s*', script.string, maxsplit=1)[1]
        result_page, _ = json.JSONDecoder().raw_decode(data)
        rows = result_page.get('questions') if isinstance(result_page, dict) else None
        if not isinstance(rows, list):
            raise ValueError('invalid public question list')
        other = {}
        for row in rows[:10]:
            if time.monotonic() >= deadline:
                break
            # This field is the printed body displayed to guests on the listing.
            # Keep exercises separate; answer, analysis and neighbouring rows are excluded.
            if not isinstance(row, dict) or str(row.get('xd')) != '3' or str(row.get('chid')) != '4':
                continue
            body = row.get('question_text')
            if not isinstance(body, str) or not body:
                continue
            exercise = BeautifulSoup(body, 'html.parser')
            for blank in exercise.select('.filling'):
                blank.replace_with(' ____ ')
            for mark in exercise.select('em.keyhigh'):
                mark.unwrap()
            exercise.smooth()
            printed = exercise.get_text(' ', strip=True)
            excerpt = _excerpt(printed, raw, second)
            if not excerpt:
                continue
            anchor = re.search(r"[A-Za-z]+(?:[ \t]+[A-Za-z]+){3,7}", excerpt)
            link = url + ('#:~:text='+quote(anchor[0], safe='') if anchor else '')
            result = dict(source='公开同篇试题', url=link, question_id=row.get('question_id'), text=excerpt, query=phrase)
            if _named_material(material, printed):
                return result
            if not other:
                other = dict(result, source_only=True)
        return other
    raise ValueError('public question list unavailable')


def _public(title, phrase, school, tags, raw, deadline, second='', material=''):
    from pypdf.errors import PdfReadError
    if title:
        try:
            report = _catalog_pdf(school, tags, deadline)
            if report:
                url, pdf_url, data = report
                match = _pdf_match(data, raw, deadline, second)
                if match:
                    page, excerpt = match
                    return dict(source='公开原卷', url=url, document=pdf_url+'#page='+str(page), page=page, text=excerpt)
        except (OSError, ValueError, RuntimeError, PdfReadError):
            pass
    other = {}
    if phrase:
        try:
            other = _question_catalog(phrase, raw, second, material, min(deadline, time.monotonic()+4))
            if other and not other.get('source_only'):
                return other
        except (OSError, ValueError, RuntimeError):
            pass
    # The catalogue already searched the exam heading. Search the printed phrase for the actual article.
    query = ' '.join(filter(None, [school if title and phrase else '', '"'+phrase+'"' if phrase else title,
                                   '英语试题' if phrase else '']))
    try:
        doc = BeautifulSoup(_get('https://www.so.com/s?'+urlencode(dict(q=query)), deadline), 'html.parser')
    except (OSError, ValueError, RuntimeError):
        if other:
            return other
        raise
    urls = dict.fromkeys(link.get('data-mdurl') or link.get('href') or '' for link in doc.select('h3 a'))
    for url in [u for u in urls if _allowed(u) and urlsplit(u).hostname in SITES - {'www.so.com'}][:3]:
        try:
            page = BeautifulSoup(_get(url, deadline), 'html.parser')
            for el in page.select('script,style,nav,footer,form'):
                el.decompose()
            excerpt = _excerpt(page.get_text('\n', strip=True)[:180000], raw, second)
            if excerpt:
                return dict(source='公开原卷', url=url, text=excerpt, query=query)
        except (OSError, ValueError, RuntimeError):
            continue
    return other


def lookup(settings, raw, second, digest, *, material=''):
    from .paper_bank import find
    school, tags, title, phrase = keywords(raw, second)
    if settings.paper_bank_mode in ('on', 'supplement'):
        # Search the local corpus even when there is too little corroborated text for a public query.
        try:
            bank = find(settings, raw, keywords=phrase or raw)
        except (OSError, ValueError, sqlite3.Error):
            bank = dict(matches=[], candidates=[])
        ids = {m['candidate_id'] for m in bank['matches']}
        for candidate in bank['candidates']:
            if candidate['hint_id'] in ids or (phrase and second):
                excerpt = _excerpt(candidate['text'], raw, second)
                if excerpt:
                    return dict(status='MATCHED', source='本地原卷库', paper=candidate['hint_id'], text=excerpt)
    if not (title or phrase):
        return dict(status='NO_KEYWORDS')
    cache = settings.data_dir / 'keyword-search'
    cache.mkdir(parents=True, exist_ok=True)
    name = sha256(f'v2:{digest}:{title}:{phrase}:{text_key(raw)}:{text_key(second)}'.encode()).hexdigest()
    # Older confirmed sources remain usable. Catalogue evidence depends on which
    # exercise was asked for, including when a student follows up on the same photo.
    try:
        prior = json.loads((cache / (name+'.json')).read_text(encoding='utf8'))
        if isinstance(prior, dict) and prior.get('status') == 'MATCHED':
            return dict(prior, reused=True)
    except (OSError, ValueError):
        pass
    entry = cache / (sha256(f'v3:{name}:{material}'.encode()).hexdigest()+'.json')
    try:
        with resource_lock(entry.with_suffix('.lock'), timeout=.25):
            try:
                old = json.loads(entry.read_text(encoding='utf8'))
            except (OSError, ValueError):
                old = {}
            if not isinstance(old, dict):
                old = {}
            ttl = 300 if old.get('status') == 'UNAVAILABLE' else 3600
            if old.get('status') == 'MATCHED' or time.time()-old.get('at', 0) < ttl:
                return dict(old, reused=True)
            try:
                result = _public(title, phrase, school, tags, raw, time.monotonic()+22, second, material) or {}
                result['status'] = 'MATCHED' if result.get('text') else 'UNCONFIRMED'
            except (OSError, ValueError, RuntimeError) as error:
                result = dict(status='UNAVAILABLE', error=type(error).__name__)
            result.setdefault('query', title or phrase)
            result['at'] = time.time()
            _save(entry, result)
            return result
    except TimeoutError:
        return dict(status='IN_PROGRESS')
