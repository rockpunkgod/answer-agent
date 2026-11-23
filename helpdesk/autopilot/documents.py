"""Documents students send in the chat (Word, PDF, text): find WeCom's downloaded copy and read it.

A file arrives as a card: the file name, its size ("16.4K") and a file-type icon.
WeCom downloads small files by itself into <WXWork>/<account>/Cache/File/<YYYY-MM>/,
adding "(1)", "(2)" when the same name came before (11-23 测试: 英语(1).docx, the
16.4K card, 16 788 bytes). The text goes into the question like words the student
typed, so an essay in a .docx is marked the way a typed essay is.
"""
import re
import time
import zipfile
from pathlib import Path
from xml.etree import ElementTree

EXTENSIONS = ('docx', 'pdf', 'txt', 'doc', 'rtf', 'wps', 'xlsx', 'xls', 'pptx', 'ppt', 'md')
READABLE = ('docx', 'pdf', 'txt', 'md')
# The whole name line up to the extension: names often have spaces ("期中作文 修改稿.pdf").
NAME = re.compile(r'\s*([^/\\:*?"<>|\[\]\n]{1,120}?\.(?:' + '|'.join(EXTENSIONS) + r'))(?![A-Za-z])', re.I)
SIZE = re.compile(r'^\s*(\d+(?:\.\d+)?)\s*([KMG]B?|B|字节)\s*$', re.I)
UNITS = {'B': 1, '字节': 1, 'K': 1024, 'M': 1024 ** 2, 'G': 1024 ** 3}
MAX_CHARS = 12000
MISSING = '程序没拿到文件内容'


def card(text):
    """dict(name, size, label) when OCR text is a file card (a file name line and a size line), else None."""
    lines = [line.replace('[表情]', '').strip() for line in (text or '').split('\n')]
    lines = [line for line in lines if line]
    if not 2 <= len(lines) <= 4:
        return None
    sizes = [m for m in (SIZE.match(line) for line in lines) if m]
    names = [m.group(1).strip() for line in lines if not SIZE.match(line) for m in [NAME.match(line)] if m]
    if len(sizes) != 1 or len(names) != 1:
        return None
    # The type icon sits a little higher than the name, so OCR can put its letter first:
    # "W 英语.docx" (11-23 测试). A lone short capital token before the name is the icon.
    raw = names[0]
    names = [re.sub(r'^(?:[A-Z]{1,4})\s+(?=\S)', '', n) for n in names]
    number, unit = float(sizes[0].group(1)), sizes[0].group(2).upper().rstrip('B') or 'B'
    if sizes[0].group(2) == '字节':
        unit = '字节'
    label = f'{sizes[0].group(1)}{sizes[0].group(2)}'
    # Also try the name as read, in case the capital word was the file's own ("PET Writing.docx").
    return dict(name=names[0], size=number * UNITS.get(unit, 1), label=label,
                spellings=list(dict.fromkeys([names[0], raw])))


def card_text(info):
    """What the card shows, the same on every read: the fingerprint for finding it again."""
    return f'{info["name"]}\n{info["label"]}'


def _file_dirs(cache_root, seen):
    root = Path(cache_root) if cache_root else None
    if not root or not root.is_dir():
        return []
    months = {time.strftime('%Y-%m', time.localtime(seen + delta)) for delta in (-40 * 86400, -86400, 0, 86400)}
    found = []
    for account in root.iterdir():
        for month in months:
            directory = account / 'Cache' / 'File' / month
            if directory.is_dir():
                found.append(directory)
    return found


def find(cache_root, info, seen=None):
    """The downloaded copy of the card's file, or None. Same name (or name(n)), size within the card's rounding."""
    seen = time.time() if seen is None else seen
    names = [Path(n) for n in info.get('spellings') or [info['name']]]
    suffix = names[0].suffix.lower()
    shapes = [re.compile(re.escape(n.stem).replace('…', '.*') + r'(?:\(\d+\))?', re.I) for n in names]
    tolerance = max(512, info['size'] * 0.06)
    best = None
    for directory in _file_dirs(cache_root, seen):
        try:
            files = list(directory.iterdir())
        except OSError:
            continue
        for path in files:
            try:
                if path.suffix.lower() != suffix or not any(s.fullmatch(path.stem) for s in shapes) or not path.is_file():
                    continue
                stat = path.stat()
            except OSError:
                continue
            if abs(stat.st_size - info['size']) > tolerance or stat.st_mtime > seen + 600:
                continue
            # The newest copy that was already there when the card was read.
            if best is None or stat.st_mtime > best[0]:
                best = (stat.st_mtime, path)
    return best[1] if best else None


def _docx(path):
    word = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
    with zipfile.ZipFile(path) as archive:
        root = ElementTree.fromstring(archive.read('word/document.xml'))
    paragraphs = []
    for paragraph in root.iter(word + 'p'):
        text = ''.join((node.text or '') if node.tag == word + 't' else '\t' if node.tag == word + 'tab' else '\n'
                       for node in paragraph.iter() if node.tag in (word + 't', word + 'tab', word + 'br'))
        if text.strip():
            paragraphs.append(text.rstrip())
    return '\n'.join(paragraphs)


def _pdf(path):
    from pypdf import PdfReader
    return '\n'.join((page.extract_text() or '').strip() for page in PdfReader(str(path)).pages[:20]).strip()


def _plain(path):
    raw = Path(path).read_bytes()[:400000]
    for encoding in ('utf-8-sig', 'gb18030'):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode('utf-8', 'replace')


def read(path):
    """The document's text, or '' when this kind of file cannot be read."""
    kind = Path(path).suffix.lower().lstrip('.')
    reader = {'docx': _docx, 'pdf': _pdf, 'txt': _plain, 'md': _plain}.get(kind)
    return (reader(path) if reader else '').strip()


def message_text(info, cache_root, seen=None):
    """The question text for a student's file card: the document's text under a heading, or why it is missing."""
    name, label = info['name'], info['label']
    kind = Path(name).suffix.lower().lstrip('.')
    if kind not in READABLE:
        return f'（学生发来了文件《{name}》，{label}；这种文件程序读不了内容，请学生把内容直接发文字或拍照）'
    path = find(cache_root, info, seen)
    if not path:
        return f'（学生发来了文件《{name}》，{label}，{MISSING}）'
    try:
        text = read(path)
    except Exception as error:          # a damaged or locked file: say so, never stop reading the chat
        return f'（学生发来了文件《{name}》，{label}，{MISSING}：{type(error).__name__}）'
    if not text:
        return f'（学生发来了文件《{name}》，{label}，文件里没有读出文字，可能是扫描件或图片，请学生直接拍照发来）'
    clipped = text[:MAX_CHARS] + ('\n……（文件较长，后面没有收进来）' if len(text) > MAX_CHARS else '')
    return f'（学生发来的文件《{name}》的全文）\n{clipped}'


def unresolved(text):
    """(name, label) of a file message whose content was not there yet, else None."""
    match = re.match(r'（学生发来了文件《(.+?)》，(.+?)，' + MISSING + r'(?:：\w+)?）$', text or '')
    return (match.group(1), match.group(2)) if match else None
