"""Look up a missed paper by printed keywords. Only photographed text can confirm a result."""
from difflib import SequenceMatcher
from hashlib import sha256
from io import BytesIO
import json
import re
import sqlite3
import threading
import time
from urllib.parse import quote, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

from bs4 import BeautifulSoup

from . import brave_search
from .locking import resource_lock
from .vision import text_key
from .zyb_search_journal import _save

CATALOG = 'https://www.wh111.com'
QUESTION_CATALOG = 'https://www.chujuan.cn/question/search'
SITES = {'www.wh111.com', 'm.wh111.com', 'wh111-store.oss-cn-shenzhen.aliyuncs.com',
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
        pdf = part.path.lower().endswith('.pdf') and part.hostname in ('img.gaokaozhitongche.com', 'raw.githubusercontent.com')
        public_page = pdf or part.hostname in SITES or (part.hostname == 'www.chujuan.cn' and part.path == '/question/search')
        return part.scheme == 'https' and public_page and not (part.username or part.password) and part.port in (None, 443)
    except ValueError:
        return False


def candidate_links(parts):
    urls = (m.rstrip('.,;:!?)]}') for p in parts if p.get('kind') == 'text'
            for m in re.findall(r'https://[!-~]+', p.get('text') or ''))
    return list(dict.fromkeys(url for url in urls if _allowed(url)))[:3]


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


def _excerpt(text, raw, second='', *, corroborated=False, proof=None):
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
        long_match = any(b-a >= 150 for a, b in direct) or any(
                d-c >= 150 and min(b, d)-max(a, c) >= 48
                for runs in strongest[1:] for c, d in runs for a, b in direct)
        # For an already verified full exercise only: three distinct printed
        # runs totalling more than the ordinary 150-character bar can establish identity
        # when BOTH independent photo transcriptions attest them letter for letter.
        # Never use this exception to discover an unverified public page.
        multi_match = False
        if corroborated and len(strongest) > 1:
            intersections = [(max(a, c), min(b, d)) for a, b in direct for c, d in strongest[1]
                             if min(b, d)-max(a, c) >= 32]
            multi_match = len(intersections) >= 3 and sum(d-c for c, d in intersections) >= 160
        if not (long_match or multi_match):
            continue
        joined = []
        for left, right in sorted(spans):
            if joined and (left <= joined[-1][1] or not window[joined[-1][1]:left].strip()):
                joined[-1] = joined[-1][0], max(joined[-1][1], right)
            else:
                joined.append((left, right))
        if proof is not None:
            offset = words[start].start()
            proof['spans'] = [(offset+a, offset+b) for a, b in joined]
        return '\n[…]\n'.join(window[a:b].strip() for a, b in joined)
    return ''



def reuse_sources(raw, second, material, sources, *, cache=None, deadline=None):
    """Independently verify an already saved, separable local source against this photo.

    Sources with ambiguous exercise boundaries are not reused as complete passages.
    A previous excerpt is still useful when the new photo overlaps it.
    """
    deadline = float('inf') if deadline is None else deadline
    other = {}
    for source in sources:
        if time.monotonic() >= deadline:
            break
        pdf_sha = source.get('pdf_sha') or ''
        if cache is not None and re.fullmatch(r'[a-f0-9]{64}', pdf_sha):
            saved = cache / ('source-'+pdf_sha+'.pdf')
            try:
                if saved.is_file():
                    data = saved.read_bytes()
                    if sha256(data).hexdigest() == pdf_sha:
                        details = {}
                        match = _pdf_match(data, raw, deadline, second, cache=cache, material=material, details=details)
                        if match:
                            page, excerpt = match
                            document = (source.get('document') or source.get('url') or '').split('#')[0]
                            return dict(status='MATCHED', source='同单已核原卷', url=source.get('url'),
                                        document=document+'#page='+str(page), page=page, text=excerpt,
                                        pdf_sha=pdf_sha, reused=True, **details)
            except (OSError, ValueError, RuntimeError):
                pass
        body = source.get('printed_body') or source.get('passage') or source.get('text') or ''
        if not body:
            continue
        excerpt = _excerpt(body, raw, second, corroborated=bool(source.get('printed_body') or source.get('passage')))
        if not excerpt:
            continue
        hit = {k: source[k] for k in ('url', 'document', 'page', 'question_id', 'paper', 'printed_body') if k in source}
        hit.update(status='MATCHED', source='同单已核来源', text=excerpt, reused=True,
                   source_only=not _named_material(material, body))
        if not hit['source_only']:
            return hit
        other = other or hit
    return other


def _verified_body(body):
    """Keep only explicit single-exercise print with no answer/solution markers."""
    if not body or len(body) > 6500:
        return ''
    if re.search(r'(?:参考答案|【答案】|【解析】|〖解题导语〗|答案\s*[:：]|解析\s*[:：]|(?im:^\s*(?:Answer Key|Solutions?|答案|解析|√|✔)))', body):
        return ''
    if re.search(r'登录|验证码|请先注册|captcha|sign in to', body, re.I):
        return ''
    return body



def _contains_unprinted_markup(element):
    """Unsafe to archive complete body when visibility or answer DOM is ambiguous."""
    for node in element.find_all(True):
        if node.name in ('script', 'style', 'noscript', 'input', 'textarea'):
            return True
        if node.has_attr('hidden') or str(node.get('aria-hidden', '')).lower() == 'true':
            return True
        style = str(node.get('style', '')).lower().replace(' ', '')
        if 'display:none' in style or 'visibility:hidden' in style:
            return True
        labels = ' '.join(node.get('class') or []) + ' ' + str(node.get('id') or '')
        if re.search(r'(?:answer|analysis|solution|解析|答案)', labels, re.I):
            return True
    return False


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
                return url, download, _get(download, deadline, 16_000_000)
    return None


_pdf_render_lock = threading.Lock()


def _scan_page(data, index):
    import pypdfium2 as pdfium
    from .vision import ocr
    # PDFium must not be called concurrently. Release the native resources
    # before OCR so that other jobs can render while the recognizer is busy.
    with _pdf_render_lock, pdfium.PdfDocument(data) as document:
        page = document[index]
        try:
            width, height = page.get_size()
            if min(width, height) <= 0:
                return ''
            bitmap = page.render(scale=min(1700/max(width, height), 3))
            try:
                image = bitmap.to_pil().convert('RGB')
            finally:
                bitmap.close()
        finally:
            page.close()
    return '\n'.join(row[1] for row in ocr(image, upright=True))



def _cache_pdf(data, cache):
    if cache is None or not data.startswith(b'%PDF-'):
        return ''
    digest = sha256(data).hexdigest()
    saved = cache / ('source-'+digest+'.pdf')
    try:
        cache.mkdir(parents=True, exist_ok=True)
        if not saved.is_file():
            saved.write_bytes(data)
    except OSError:
        return ''
    return digest



def _pdf_material(material, printed, excerpt, proof):
    """A material name may cross a short OCR omission INSIDE confirmed print.

    Never search the whole page: only the continuity between two on-photo
    source spans with no sentence or exercise boundary is eligible. This
    supplies identity evidence, not missing text to the student's excerpt.
    """
    if any(_named_material(material, fragment) for fragment in excerpt.split('[…]')):
        return True
    spans = proof.get('spans') or []
    for (left_start, left_end), (right_start, right_end) in zip(spans, spans[1:]):
        gap = printed[left_end:right_start]
        if not gap or len(gap) > 64 or len(ENGLISH.findall(gap)) > 6:
            continue
        # Ordinary OCR word/line wrapping is OK, but not a paragraph/heading,
        # exercise number, or sentence boundary between printed anchors.
        if (re.search(r'[.!?。！？；;]|\n\s*\n|[\u4e00-\u9fff]', gap) or
                re.search(r'(?m)^\s*(?:[A-D]|\d{1,3}[.)、])\s*$', gap)):
            continue
        # The material may include a little of the established wording on both
        # sides of the gap, never text outside the confirmed adjacent spans.
        start = max(left_start, left_end-96)
        end = min(right_end, right_start+96)
        bridge = printed[start:end]
        if _named_material(material, bridge):
            return True
    return False


def _pdf_match(data, raw, deadline, second='', *, cache=None, material=None, details=None, require_material=True):
    if time.monotonic() >= deadline:
        return None
    from pypdf import PdfReader
    reader = PdfReader(BytesIO(data), strict=False)
    count = len(reader.pages)
    if not 1 <= count <= 80:
        return None
    # Start near the grammar section for numbered 56–65 blanks. A page number is only a search hint.
    center = (count-1)//2 if re.search(r'(?<!\d)(?:5[6-9]|6[0-5])(?!\d)', raw) else count//3
    footer = re.search(r'第\s*(\d{1,2})\s*页\s*[,，/（(]?\s*共\s*(\d{1,2})\s*页', raw)
    if footer and int(footer[2]) == count and 1 <= int(footer[1]) <= count:
        center = int(footer[1])-1
    order = sorted(range(count), key=lambda i: abs(i-center))
    def scoped_excerpt(content):
        # Two explicit printed exercise boundaries on one physical PDF page
        # prove the complete intervening exercise. Open-ended page fragments
        # remain useful as local page evidence but are not complete bank text.
        sections = re.split(r'(?m)^[ \t]*(?:[A-D]|(?:[Ⅰ-ⅫIVX]+[.、．]\s*)?(?:阅读理解|七选五|完形填空|语法填空))[ \t]*$', content)
        matches = []
        for i, section in enumerate(sections):
            if not _verified_body(section):
                continue
            proof = {}
            excerpt = _excerpt(section, raw, second, proof=proof)
            if excerpt:
                complete = 0 < i < len(sections)-1
                owned = (material is None or
                         (complete and _named_material(material, section)) or
                         _pdf_material(material, section, excerpt, proof))
                matches.append((i, section.strip(), excerpt, owned))
        scoped = [item for item in matches if item[3]]
        if len(scoped) == 1 or (len(matches) == 1 and not require_material):
            i, body, excerpt, owned = scoped[0] if len(scoped) == 1 else matches[0]
            if details is not None:
                if material is not None:
                    details['material_verified'] = owned
                if 0 < i < len(sections)-1:
                    details['printed_body'] = body
            return excerpt
        if material is None or not require_material:
            # Preserve existing independently matched excerpts when no reliable
            # exercise boundary can be established. Do not persist a full body.
            proof = {}
            excerpt = _excerpt(content, raw, second, proof=proof)
            if excerpt and details is not None and material is not None:
                # Ambiguous/multiple sections cannot identify a task by a
                # page-wide name or by a bridge crossing their boundary.
                details['material_verified'] = False
            return excerpt
        return ''
    scans = []
    folder = cache / ('pdf-'+sha256(data).hexdigest()) if cache is not None else None
    for index in order:
        if time.monotonic() >= deadline:
            break
        page = reader.pages[index]
        content = page.extract_text() or ''
        if time.monotonic() >= deadline:
            break
        found = scoped_excerpt(content)
        if found:
            return index+1, found
        if sum(len(w) for w in ENGLISH.findall(content)) < 150:
            scans.append(index)
    for index in scans:
        if time.monotonic() >= deadline:
            break
        saved = folder / f'page-{index+1}.json' if folder else None
        try:
            printed = json.loads(saved.read_text(encoding='utf8')) if saved and saved.is_file() else None
        except (ValueError, OSError):
            printed = None
        if not isinstance(printed, str):
            printed = _scan_page(data, index)
            if saved:
                folder.mkdir(parents=True, exist_ok=True)
                _save(saved, printed)
        if time.monotonic() >= deadline:
            break
        found = scoped_excerpt(printed)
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
            archivable = not _contains_unprinted_markup(exercise)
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
            body = _verified_body(printed)
            if body and archivable:
                result['printed_body'] = body
            if _named_material(material, printed):
                return result
            if not other:
                other = dict(result, source_only=True)
        return other
    raise ValueError('public question list unavailable')


def _web_candidate(url, raw, second, material, deadline, cache=None, *, follow_pdf=True):
    """Verify the guest-visible printed body; a search result or answer key is never a source."""
    if not _allowed(url) or urlsplit(url).hostname == 'www.chujuan.cn':
        return {}
    path = urlsplit(url).path.lower()
    pdf_link = path.endswith('.pdf') or path == '/e/downsys/getdown/'
    data = _get(url, deadline, 16_000_000 if pdf_link else 2_500_000)
    if data.startswith(b'%PDF-'):
        details = {}
        match = _pdf_match(data, raw, deadline, second, cache=cache, details=details, material=material, require_material=False)
        if match:
            page, excerpt = match
            return dict(source='公开同篇试题', url=url, document=url.split('#')[0]+'#page='+str(page),
                        text=excerpt, page=page, pdf_sha=_cache_pdf(data, cache),
                        source_only=not details.get('material_verified'), **details)
        return {}
    doc = BeautifulSoup(data, 'html.parser')
    preview = doc.select_one('article .assets-intro')
    body = preview if preview is not None else doc.select_one('article,main') or doc
    archivable = preview is not None and not _contains_unprinted_markup(preview)
    for el in body.select('script,style,nav,footer,input,textarea,button,select,noscript'):
        el.decompose()
    # The published preview can be nested inside a form. Keep visible print and
    # discard answer/analysis lines before either checking material or quoting it.
    text = body.get_text('\n', strip=True)[:180000]
    original_text = text
    text = '\n'.join(line for line in text.splitlines()
                     if not re.match(r'^\s*(?:解析|答案|参考答案|【解析】|【答案】|〖解题导语〗|√|✔)', line))
    other = {}
    boundary = r'(?m)^[ \t]*(?:[A-D]|(?:[Ⅰ-ⅫIVX]+[.、．]\s*)?(?:七选五|阅读理解|语法填空|完形填空))[ \t]*$'
    sections = re.split(boundary, text)
    original_sections = re.split(boundary, original_text)
    for index, section in enumerate(sections):
        if time.monotonic() >= deadline:
            break
        excerpt = _excerpt(section, raw, second)
        if excerpt:
            hit = dict(source='公开同篇试题', url=url, text=excerpt)
            if (archivable and len(original_sections) == len(sections)
                    and 0 < index < len(sections)-1 and _verified_body(original_sections[index])):
                hit['printed_body'] = original_sections[index].strip()
            if _named_material(material, excerpt) or (preview is not None and len(section) <= 6500
                                                      and _named_material(material, section)):
                return hit
            other = dict(hit, source_only=True)
    if follow_pdf:
        # Some public PDF landing pages expose their download as a button.
        if urlsplit(url).hostname in ('www.wh111.com', 'm.wh111.com'):
            for button in doc.select('a[onclick]'):
                match = re.search(r"'(/e/DownSys/GetDown/\?[^']+)'", button['onclick'])
                if match and not re.search('答案|解析|答题卡', button.get_text(' ', strip=True)):
                    document = urljoin(url, match[1])
                    hit = _web_candidate(document, raw, second, material, deadline, cache, follow_pdf=False)
                    if hit:
                        return dict(hit, url=url)
                    break
        for a in body.select('a[href]'):
            link = urljoin(url, a.get('href') or '')
            if (not _allowed(link) or not urlsplit(link).path.lower().endswith('.pdf') or
                    re.search(r'答案|解析|答题卡|answer|solution', a.get_text(' ', strip=True)+' '+link, re.I)):
                continue
            if time.monotonic() < deadline:
                hit = _web_candidate(link, raw, second, material, deadline, cache, follow_pdf=False)
                if hit and (not other or not hit.get('source_only')):
                    return hit
            break
    return other


def search_query(title, phrase, school):
    return ' '.join(filter(None, [school if title and phrase else '', '"'+phrase+'"' if phrase else title,
                                  '英语试题' if phrase else '']))


def _public(title, phrase, school, tags, raw, deadline, second='', material='', *,
            cache=None, source_urls=(), brave_key='', search_audit=None):
    from pypdf.errors import PdfReadError
    query = search_query(title, phrase, school)
    other = {}
    tried = set()

    def verify(urls):
        nonlocal other
        for url in urls:
            if len(tried) >= 4 or time.monotonic() >= deadline:
                break
            if url in tried or not _allowed(url):
                continue
            tried.add(url)
            try:
                hit = _web_candidate(url, raw, second, material, deadline, cache)
            except (OSError, ValueError, RuntimeError, PdfReadError):
                continue
            if hit and not hit.get('source_only'):
                return dict(hit, query=query)
            other = other or hit
        return {}

    supplied = verify(source_urls)
    if supplied:
        return supplied
    if title and time.monotonic() < deadline:
        try:
            report = _catalog_pdf(school, tags, deadline)
            if report:
                url, pdf_url, data = report
                details = {}
                match = _pdf_match(data, raw, deadline, second, cache=cache, details=details, material=material, require_material=False)
                if match:
                    page, excerpt = match
                    hit = dict(source='公开原卷', url=url, document=pdf_url+'#page='+str(page), page=page,
                               text=excerpt, pdf_sha=_cache_pdf(data, cache), **details)
                    if details.get('material_verified'):
                        return hit
                    other = other or dict(hit, source_only=True)
        except (OSError, ValueError, RuntimeError, PdfReadError):
            pass
    if phrase and time.monotonic() < deadline:
        try:
            catalog = _question_catalog(phrase, raw, second, material, min(deadline, time.monotonic()+4))
            if catalog and not catalog.get('source_only'):
                return catalog
            other = other or catalog
        except (OSError, ValueError, RuntimeError):
            pass
    if query and len(tried) < 4 and time.monotonic() < deadline:
        audit = search_audit if search_audit is not None else {}
        hit = verify(brave_search.candidates(brave_key, query, deadline, _allowed, audit))
        if hit:
            return hit
    return other


def lookup(settings, raw, second, digest, *, material='', source_urls=(), deadline=None, sources=(), local_only=False):
    from .paper_bank import find, remember_public

    def save_verified(hit, previously_verified=False):
        if hit.get('printed_body') and settings.paper_bank_mode != 'off':
            try:
                remember_public(settings, hit, raw=raw, second=second, photo_sha=digest,
                                previously_verified=previously_verified)
            except (OSError, sqlite3.Error) as error:
                hit['bank_error'] = type(error).__name__
        return hit

    deadline = min(deadline if deadline is not None else float('inf'), time.monotonic()+22)
    if time.monotonic() >= deadline:
        return dict(status='BUDGET_EXPIRED')
    cache = settings.data_dir / 'keyword-search'
    reused = reuse_sources(raw, second, material, sources, cache=cache, deadline=deadline)
    if reused and not reused.get('source_only'):
        return save_verified(reused, previously_verified=True)
    school, tags, title, phrase = keywords(raw, second)
    if settings.paper_bank_mode in ('on', 'supplement'):
        # Search the local corpus even when there is too little corroborated text for a public query.
        try:
            bank = find(settings, raw, photo_sha=digest, keywords=phrase or raw, include_public=True)
        except (OSError, ValueError, sqlite3.Error):
            bank = dict(matches=[], candidates=[])
        for candidate in bank['candidates']:
            hit = reuse_sources(raw, second, material, [dict(candidate, paper=candidate['hint_id'])], cache=cache, deadline=deadline)
            if hit and not hit.get('source_only'):
                hit['source'] = '本地原卷库'
                return hit
            reused = reused or hit
    if not (title or phrase or source_urls):
        return reused or dict(status='UNCONFIRMED' if local_only else 'NO_KEYWORDS')
    cache.mkdir(parents=True, exist_ok=True)
    name = sha256(f'v2:{digest}:{title}:{phrase}:{text_key(raw)}:{text_key(second)}'.encode()).hexdigest()
    # Older confirmed sources remain usable. Catalogue evidence depends on which
    # exercise was asked for, including when a student follows up on the same photo.
    try:
        prior = json.loads((cache / (name+'.json')).read_text(encoding='utf8'))
        if isinstance(prior, dict) and prior.get('status') == 'MATCHED':
            if material and not _named_material(material, prior.get('printed_body') or prior.get('text') or ''):
                reused = reused or dict(prior, reused=True, source_only=True)
            elif not prior.get('source_only'):
                return dict(prior, reused=True)
            else:
                reused = reused or dict(prior, reused=True)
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
            if old.get('status') == 'MATCHED' and old.get('source') == '公开原卷' and material and not old.get('material_verified'):
                if not _named_material(material, old.get('printed_body') or old.get('text') or ''):
                    old = dict(old, source_only=True)
            if local_only:
                if old.get('status') == 'MATCHED' and not old.get('source_only'):
                    return dict(old, reused=True)
                return reused or (dict(old, reused=True) if old.get('status') == 'MATCHED' else
                                  dict(status='UNCONFIRMED'))
            ttl = 300 if old.get('status') == 'UNAVAILABLE' else 3600
            key = brave_search.read_key(settings)
            inputs = ['brave-v1' if key else 'catalog-v1', *source_urls]
            if ((old.get('status') == 'MATCHED' and not old.get('source_only')) or
                    (old.get('web_inputs') == inputs and time.time()-old.get('at', 0) < ttl)):
                return dict(old, reused=True)
            try:
                if time.monotonic() >= deadline:
                    return dict(status='BUDGET_EXPIRED')
                audit = {}
                result = _public(title, phrase, school, tags, raw, deadline, second, material,
                                 cache=cache, source_urls=source_urls, brave_key=key, search_audit=audit) or {}
                if not result and time.monotonic() >= deadline:
                    return dict(status='BUDGET_EXPIRED')
                if not result and old.get('status') == 'MATCHED':
                    result = dict(old)
                result['status'] = ('MATCHED' if result.get('text') else
                                    'UNAVAILABLE' if audit.get('error') else 'UNCONFIRMED')
                if audit:
                    result['search_audit'] = audit
            except (OSError, ValueError, RuntimeError) as error:
                result = (dict(old) if old.get('status') == 'MATCHED' else
                          dict(status='UNAVAILABLE', error=type(error).__name__))
            if result.get('status') != 'MATCHED' and reused:
                if result.get('search_audit'):
                    reused['search_audit'] = result['search_audit']
                result = reused
            if result.get('status') == 'MATCHED':
                save_verified(result)
            result.setdefault('query', title or phrase)
            result['web_inputs'] = inputs
            result['at'] = time.time()
            try:
                _save(entry, result)
            except OSError as error:
                result['cache_error'] = type(error).__name__
            return result
    except TimeoutError:
        return dict(status='IN_PROGRESS')
