"""Printed text of a photo without the student's handwriting: for search, its check, and as a second text layer.

Readers, chosen by `settings.print_reader`:
- 'youdao' (default): Youdao erases the handwriting (paid per photo) and RapidOCR reads the cleaned image;
- 'assisted': the same Youdao answer layer and search image; search.enrich also uses the local transcript
  to check the remaining original candidates;
- 'joint': existing U2 question numbers and the local transcript can confirm all printed rows of a
  single reading passage before paying for a clean image. Inconclusive pages use the Youdao route;
- 'local': the local vision model (`settings.local_model`) transcribes only the print, and Pillow
  renders that text as a clean page, because the Zuoyebang service searches by image only.
Both return youdao.erase's shape (status CLEANED, text, processed_path, hashes), so search.py and
everything reading `cleaned_images` work unchanged. 'local' falls back to Youdao when the local
model fails: a stopped or slow Ollama costs one fee, never a photo.

Checked 11-24 on the 3 first photos whose original was found only after erasure: the local text
passed the verbatim check on all 3 (longest runs 428 / 1704 / 1154 characters; Youdao's OCR 144 /
190 / 563) in 24-38 s each (Youdao median 8.7 s). Before switching, run tools/search_tiers_eval.py
on all searched photos and repeat the 11-18 answer test (photo OCR plus this text), since the
text is also what the answer reads when no original is found.
"""
import base64
from hashlib import sha256
import io
import json
from pathlib import Path
import re
import time

from .locking import resource_lock
from .zyb_search_journal import _save

PROMPT = ('Copy the printed exam exactly in reading order. In each sentence copy every printed blank in its '
          'original position, including its printed number, the blank line (write ___), and the entire printed '
          'word in parentheses, even when handwriting crosses the line. Keep question numbers, option letters '
          'and punctuation. Ignore only handwritten answers, ticks and annotations. Never fill a blank, finish '
          'a sentence or move a blank number to a heading. Omit illegible characters. Output plain text only.')
VERSION = 'print-v2'
MAX_EDGE = 1600
TIMEOUT = 180
FAILURE_TTL = 30 * 60
FONTS = ('C:/Windows/Fonts/msyh.ttc', 'C:/Windows/Fonts/simsun.ttc', 'C:/Windows/Fonts/arial.ttf',
         '/System/Library/Fonts/PingFang.ttc', '/System/Library/Fonts/Supplemental/Arial Unicode.ttf')


def _plain(text):
    """Model output as plain lines: no Markdown fences, bullets or emphasis marks."""
    lines = []
    for line in (text or '').replace('\r', '').split('\n'):
        if line.strip().startswith('```'):
            continue
        line = re.sub(r'^\s*#{1,6}\s*', '', line)
        line = line.replace('**', '')
        lines.append(line.rstrip())
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip()


def _font(size):
    from PIL import ImageFont
    for path in FONTS:
        if Path(path).is_file():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default(size=size)


def render(text, output, *, width=1240, margin=60, size=30):
    """Draw `text` as a plain printed page (black on white) and save it as PNG."""
    from PIL import Image, ImageDraw
    font = _font(size)
    measure = ImageDraw.Draw(Image.new('RGB', (1, 1)))
    room, rows = width - 2 * margin, []
    for paragraph in text.split('\n'):
        line = ''
        for word in paragraph.split(' '):
            trial = (line + ' ' + word).strip()
            if line and measure.textlength(trial, font=font) > room:
                rows.append(line)
                line = word
            else:
                line = trial
        rows.append(line)
    step = int(size * 1.4)
    height = min(8000, 2 * margin + step * len(rows))
    page = Image.new('RGB', (width, height), 'white')
    draw = ImageDraw.Draw(page)
    for i, row in enumerate(rows):
        y = margin + i * step
        if y + step > height - margin // 2:
            break
        draw.text((margin, y), row, fill='black', font=font)
    temporary = Path(output).with_suffix('.tmp.png')
    page.save(temporary, format='PNG')
    temporary.replace(output)


def _ask(path, settings, *, timeout=TIMEOUT):
    from PIL import Image, ImageOps
    from .local_intent import api
    with Image.open(path) as opened:
        image = ImageOps.exif_transpose(opened).convert('RGB')
    image.thumbnail((MAX_EDGE, MAX_EDGE))
    buffer = io.BytesIO()
    image.save(buffer, format='JPEG', quality=90)
    response = api(settings, '/api/chat', dict(
        model=settings.local_model, stream=False, think=False, options=dict(num_ctx=8192, temperature=0),
        messages=[dict(role='user', content=PROMPT, images=[base64.b64encode(buffer.getvalue()).decode('ascii')])]),
        timeout=timeout)
    return _plain((response.get('message') or {}).get('content') or ''), response.get('eval_count')


def _cached_result(marker, output):
    if marker.is_file():
        old = json.loads(marker.read_text(encoding='utf8'))
        if old.get('status') == 'FAILED' and time.time() < old.get('finished_at', 0) + FAILURE_TTL:
            return dict(old, reused=True)
        if old.get('status') == 'CLEANED' and output.is_file():
            return dict(old, reused=True)
    return None


def read_print(path, settings, *, cached_only=False, deadline=None):
    """Read committed cache entries without waiting for a model when only reusing a transcript."""
    original_hash = sha256(Path(path).read_bytes()).hexdigest()
    digest = sha256(f'{VERSION}:{settings.local_model}:{original_hash}'.encode()).hexdigest()
    directory = settings.data_dir / 'print-text'
    marker, output = directory / (digest + '.json'), directory / (digest + '.png')
    if cached_only:
        return _cached_result(marker, output) or dict(status='NOT_CACHED')
    remaining = lambda: TIMEOUT if deadline is None else deadline-time.monotonic()
    if remaining() <= 0:
        raise TimeoutError('关键词补查时间预算已用完')
    directory.mkdir(parents=True, exist_ok=True)
    with resource_lock(directory / (digest + '.lock'), timeout=TIMEOUT + 30 if deadline is None else remaining()):
        old = _cached_result(marker, output)
        if old:
            return old
        state = dict(status='UNKNOWN', reader='local', model=settings.local_model, original_sha256=original_hash,
                     started_at=time.time(), reused=False)
        try:
            if remaining() <= 0:
                raise TimeoutError('关键词补查时间预算已用完')
            text, tokens = _ask(path, settings) if deadline is None else _ask(path, settings, timeout=min(TIMEOUT, remaining()))
            if remaining() <= 0:
                raise TimeoutError('关键词补查时间预算已用完')
            if len(re.findall(r'[A-Za-z]{2,}', text)) < 8:
                raise ValueError('本地模型没读出印刷文字')
            render(text, output)
            state.update(status='CLEANED', text=text, processed_path=str(output), output_tokens=tokens,
                         processed_sha256=sha256(output.read_bytes()).hexdigest(), print_preservation_verified=False)
        except Exception as error:
            if deadline is not None and (isinstance(error, TimeoutError) or remaining() <= 0):
                raise TimeoutError('关键词补查时间预算已用完') from None
            state.update(status='FAILED', error=str(error) or type(error).__name__)
        state['finished_at'] = time.time()
        _save(marker, state)
        return state


def clean_print(path, settings, *, cached_only=False):
    """The configured reader; 'local' falls back to Youdao (see module notes)."""
    from .youdao import erase
    if getattr(settings, 'print_reader', 'youdao') != 'local':
        return erase(path, settings, cached_only=cached_only)
    result = read_print(path, settings, cached_only=cached_only)
    if result.get('status') == 'CLEANED':
        return result
    fallback = erase(path, settings, cached_only=cached_only)
    return dict(fallback, local_error=result.get('error', ''))
