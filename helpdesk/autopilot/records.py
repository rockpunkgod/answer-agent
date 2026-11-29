"""Forwarded chat records: a "XX的聊天记录" card a student sends is opened and read in full.

In the chat the card shows only a title and three preview lines ("张博栋: [图片]").
Double-clicking it opens WeCom's 转发消息详情 window (class ForwardMessageWnd):
a header (title, date), then one entry per message — a sender line
"张博栋@北京大学附属中学 10/21 23:16:05" and the content below it, a photo
(drawn in a thin frame) or text. The window is read page by page, photos are
matched to WeCom's cache (or the clear rendering in the window is kept), and
every entry is stored under the card's question with role 'record'. Those rows
are not part of the group chat, so they never take part in finding where
reading left off.
"""
import ctypes
from ctypes import wintypes as w
from datetime import datetime, timedelta
from hashlib import sha256
import logging
import re
import time

import numpy as np

from . import vision
from .store import now_iso
from .wecom import WeComWindow, WeComUnavailable, close_window

log = logging.getLogger('autopilot')
user = ctypes.WinDLL('user32', use_last_error=True)

WHEN = re.compile(r'((?:\d{4}[-/])?\d{1,2}[-/]\d{1,2})?\s*(\d{1,2}:\d{2}(?::\d{2})?)\s*$')


PREVIEW = re.compile(r'^\S{1,24}\s*[:：]')


def collapse_cards(rows):
    """Stored rows (newest first) with old split cards merged back into one 'record' row.

    Builds before record cards were recognised stored a card as its title row
    plus one row per preview line. The chat now shows one 'record' message, so
    the read boundary would not be found next to such a card without this.
    """
    chronological = list(reversed(rows))
    merged, index = [], 0
    while index < len(chronological):
        row = chronological[index]
        if row['kind'] == 'text' and vision.RECORD_TITLE.search(row.get('text') or ''):
            lines, end = [row['text']], index + 1
            while end < len(chronological) and chronological[end]['kind'] == 'text' \
                    and PREVIEW.match(chronological[end].get('text') or ''):
                lines.append(chronological[end]['text'])
                end += 1
            if end > index + 1:
                text = '\n'.join(lines)
                key = vision.text_key(text)
                following = chronological[end] if end < len(chronological) else None
                index = end
                if following and following['kind'] == 'record' and following['side'] == row['side'] \
                        and following['fingerprint'] == key:
                    continue      # the same card stored again in the new form while resyncing: keep one
                merged.append(dict(chronological[end - 1], side=row['side'], kind='record', sender=row.get('sender') or '',
                                   text=text, fingerprint=key))
                continue
        merged.append(row)
        index += 1
    return list(reversed(merged))


def record_windows():
    """Visible WeCom forwarded-record windows."""
    from .wecom import _process_name
    found = []

    @ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def visit(handle, _):
        if user.IsWindowVisible(handle) and _process_name(handle) == 'wxwork.exe':
            name = ctypes.create_unicode_buffer(64)
            user.GetClassNameW(handle, name, 64)
            if name.value == 'ForwardMessageWnd':
                found.append(int(handle))
        return True

    user.EnumWindows(visit, 0)
    return found


class _ScrollInfo(ctypes.Structure):
    _fields_ = [('cbSize', w.UINT), ('fMask', w.UINT), ('nMin', ctypes.c_int),
                ('nMax', ctypes.c_int), ('nPage', w.UINT), ('nPos', ctypes.c_int), ('nTrackPos', ctypes.c_int)]


def _scroll_info(handle):
    """Standard vertical scrollbar, if exposed by this version of the record window."""
    info = _ScrollInfo(cbSize=ctypes.sizeof(_ScrollInfo), fMask=7)
    if user.GetScrollInfo(w.HWND(handle), 1, ctypes.byref(info)) and 0 < info.nPage < info.nMax-info.nMin+1:
        return (info.nMin, info.nMax, info.nPage), info.nPos
    return None


class _RecordWindow(WeComWindow):
    def _handle(self):
        if self.handle not in record_windows():
            raise WeComUnavailable('转发详情窗口已关闭')
        return self.handle


def _lines(rows):
    """OCR can return the name, date and time in separate boxes on one line."""
    lines = []
    for box, text, score in sorted(rows, key=lambda r: (r[0][1] + r[0][3]) / 2):
        if score < 0.3 or not text.strip():
            continue
        center = (box[1] + box[3]) / 2
        if not lines or abs(center - lines[-1][0]) > max(4, (box[3] - box[1]) * 0.45):
            lines.append((center, []))
        lines[-1][1].append((box, text.strip()))
    result = []
    for _, words in lines:
        words.sort(key=lambda word: word[0][0])
        result.append((min(w[0][0] for w in words), min(w[0][1] for w in words),
                       max(w[0][3] for w in words), ' '.join(w[1] for w in words)))
    return result


def _body_top(rows):
    # Only the fixed title/date belong to the header. A first sender near
    # its lower edge must not be consumed merely for being above y=110.
    ends = []
    for _, y, bottom, text in _lines(rows):
        if y >= 110 or WHEN.search(text):
            break
        if ('聊天记录' in text or re.fullmatch(r'[\d年月日./\s至—-]+', text)
                and re.search(r'\d{1,2}[-./月]\d{1,2}', text)):
            ends.append(bottom)
    return max(ends, default=54) + 5


def _photo_regions(image, header, at_end):
    """Return complete frames and visible fragments whose internal OCR is not a message."""
    import cv2
    gray = np.asarray(image.convert('L'))
    # Exclude window chrome and the scrollbar, retaining the content at its
    # original resolution for cache matching and for the fallback rendering.
    ink = (gray[header:, 6:-9] < 248).astype(np.uint8)
    contours, _ = cv2.findContours(ink, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    photos, fragments = [], []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if w < 80 or h < 4:
            continue
        x, y = x + 6, y + header
        block = gray[y:y+h, x:x+w] < 248
        # A full-width attachment can have its right edge lost against the
        # white background. Its connected left edge and both horizontal
        # borders still enclose the image, independently of any OCR inside.
        sides = (block[:, :3].mean(axis=0).max(), block[:, -3:].mean(axis=0).max())
        if max(sides) < 0.75:
            continue
        top = block[:3].mean(axis=1).max() > 0.85
        bottom = block[-3:].mean(axis=1).max() > 0.85
        if min(sides) < 0.75:
            # With only one side visible, require unbroken horizontal strokes
            # spanning the same width. Dense printed text alone cannot qualify.
            top = block[:3, 2:-2].all(axis=1).any()
            bottom = block[-3:, 2:-2].all(axis=1).any()
        if top and y + h >= image.height - 2:
            # A dark band inside a clipped photo can also span its width.
            # At EOF require the actual closing frame, separated from its interior.
            edge = gray[y+h-1, x+2:x+w-2].astype(np.int16)
            border = gray[y, x+2:x+w-2].astype(np.int16)
            interior = gray[y+h-4:y+h-1, x+2:x+w-2].astype(np.int16)
            bottom = bottom and np.abs(border-edge).mean() < 8 and np.abs(interior-edge).mean() > 1
            if at_end and not bottom:
                raise ValueError('转发记录末图下边框不完整')
        if at_end and top != bottom and (y < header + 20 or y+h >= image.height - 20):
            raise ValueError('转发记录图片起止边框不完整')
        if top != bottom and (y <= header+2 or y+h >= image.height-2):
            fragments.append((x, y, x+w, y+h))
        elif h >= 40 and top and bottom:
            photos.append((x, y, x+w, y+h))
    return sorted(photos, key=lambda b: (b[1], b[0])), fragments


def parse_record(image, *, rows=None, header=None, at_end=False):
    rows = vision.ocr(image) if rows is None else rows
    header = _body_top(rows) if header is None else header
    photos, fragments = _photo_regions(image, header, at_end)
    image_regions = photos + fragments
    outside = []
    for row in rows:
        box = row[0]
        cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        if cy >= header and not any(x <= cx < right and y <= cy < end for x, y, right, end in image_regions):
            outside.append(row)
    events = [(y, x, 'image', (x, y, right, end)) for x, y, right, end in photos]
    names = set()
    for x, y, end, text in _lines(outside):
        match = WHEN.search(text)
        name = text[:match.start()].strip() if match else ''
        is_sender = (x <= 80 and name and
                     (match.group(1) or '@' in name or name in names
                      or any(abs(box[1]-y) <= 4 and box[0] > x+40 and WHEN.fullmatch(word.strip())
                             for box, word, _ in outside)))
        if is_sender:
            names.add(name)
            events.append((y, x, 'sender', (name.split('@')[0].strip(),
                                             ' '.join(g for g in match.groups() if g))))
        else:
            events.append((y, x, 'text', (text, end)))
    entries = []
    author = None
    new_message = True
    for y, _, kind, value in sorted(events, key=lambda event: event[:2]):
        if kind == 'sender':
            if at_end and author and new_message:
                raise ValueError('转发记录有发送行，但未能读取其内容')
            author = value
            new_message = True
            continue
        if not author:
            if at_end and kind == 'image':
                raise ValueError('转发记录图片缺少对应发送行')
            continue
        if kind == 'text':
            text, end = value
            if not new_message and entries[-1]['kind'] == 'text':
                entries[-1]['text'] += '\n' + text
                entries[-1]['bottom'] = end
                continue
            crop = None
        else:
            x, y, right, end = value
            crop = image.crop((x+1, y+1, right-1, end-1))
            text = ''
        entries.append(dict(sender=author[0], when=author[1], kind=kind, text=text, crop=crop, top=y, bottom=end))
        new_message = False
    if at_end and author and new_message:
        raise ValueError('转发记录末条内容未读全')
    return entries


def loading(entries):
    for entry in entries:
        if entry['kind'] == 'image' and max(entry['crop'].size) <= 140:
            if np.asarray(entry['crop'].convert('L')).std() < 12:
                return True
    return False


class RecordMixin:
    """Opens forwarded chat records the students sent (called after every read)."""

    def open_records(self, group):
        from .cursor import Viewport
        since = (datetime.now().astimezone() - timedelta(hours=2)).isoformat(timespec='seconds')
        rows = self.store.all(
            "SELECT m.id, m.fingerprint, m.text, m.sender, m.question_id, "
            "CAST(strftime('%s',m.seen_at) AS INTEGER)+600 AS wait_until FROM messages m JOIN questions q ON q.id=m.question_id "
            "WHERE m.group_name=? AND m.kind='record' AND m.role='student' AND m.seen_at>=? "
            "AND NOT EXISTS (SELECT 1 FROM kv WHERE key='record_done:' || m.id) "
            "AND COALESCE((SELECT CAST(value AS INTEGER) FROM kv WHERE key='record_tries:' || m.id),0)<2 "
            "AND q.status IN ('COLLECTING','READY') ORDER BY m.id", (group, since))
        if not rows:
            return
        # Hold planning until the record is read: the question would otherwise settle
        # and be answered from the card's three preview lines (seen live).
        frame, layout = self.capture()
        if not self.title_matches(vision.read_title(frame.image, layout), group):
            return
        shown = vision.parse_chat(frame.image, layout)
        opened = 0
        for row in rows:
            cards = [m for m in shown if m.kind == 'record' and not m.cut
                     and m.side == 'left' and m.fingerprint == row['fingerprint']
                     and not m.sender_cut and m.sender == row['sender']]
            if len(cards) != 1:
                # Allow another read, without sliding the deadline indefinitely
                # for a card that has already scrolled off screen.
                if (row['wait_until'] or 0) > time.time():
                    self.store.run('UPDATE questions SET next_try_at=MAX(next_try_at, ?) WHERE id=?',
                                   (row['wait_until'], row['question_id']))
                continue
            card = cards[0]
            self.store.run('UPDATE questions SET next_try_at=MAX(next_try_at, ?) WHERE id=?', (time.time() + 600, row['question_id']))
            opened += 1
            tries = int(self.store.get(f'record_tries:{row["id"]}', 0)) + 1
            self.store.put(f'record_tries:{row["id"]}', tries)
            self.store.activity('window', f'{group}：打开 {row["sender"]} 转发的聊天记录，逐条读取', group, row['question_id'])
            try:
                entries = self._read_record(frame, card, step=3 if tries == 1 else 1)
                if not entries:
                    self.store.event('WARN', f'{group}：聊天记录窗口里没读出内容（第 {tries} 次）', row['question_id'], group)
            except Exception as error:
                self.store.event('WARN', f'{group}：读取转发的聊天记录失败（第 {tries} 次）：{error}', row['question_id'], group)
                entries = None
            if entries:
                self._store_record(group, row, entries)
            elif tries >= 2:
                self.store.run('UPDATE questions SET next_try_at=0 WHERE id=?', (row['question_id'],))
                self.store.event('WARN', f'{group}：两次都没读出 {row["sender"]} 转发的聊天记录，按卡片预览继续', row['question_id'], group)
            # The popup result belongs to the already verified card. Commit it
            # before another window operation can fail or the user switches.
            frame, layout, _ = Viewport(self, group).restore()
            if opened == 3 or row is rows[-1]:
                break
            shown = vision.parse_chat(frame.image, layout)

    def _read_record(self, frame, card, *, step=3):
        # A teacher may have a record window open on this machine too, and the
        # class name does not say who opened it. Only windows that appeared after
        # this program's own double-click are its own; they are remembered (in kv,
        # so a read cut short by a crash is cleaned up next time) and only those closed.
        mine = set(self.store.get('record_windows:ours') or [])
        for leftover in record_windows():
            if leftover in mine:
                close_window(leftover)
        self.store.put('record_windows:ours', [])
        time.sleep(0.4)
        already = set(record_windows())
        x0, y0, x1, y1 = card.box
        self.window.click(frame, ((x0 + x1) // 2, y0 + 12), double=True)
        handle, new = None, []
        for _ in range(10):
            time.sleep(0.5)
            new = [h for h in record_windows() if h not in already]
            if new:
                handle = new[0]
                break
        self.store.put('record_windows:ours', sorted(new))
        if handle is None:
            raise RuntimeError('聊天记录窗口没有打开（若同一条记录已被人打开，企业微信不会再开新窗口）')
        try:
            window = _RecordWindow()
            window.handle = handle
            return self._read_pages(window, handle, step)
        finally:
            # Close only the handles observed at the original double-click.
            for h in set(new).intersection(record_windows()):
                close_window(h)
            time.sleep(0.4)
            self.store.put('record_windows:ours', [])

    def _read_pages(self, window, handle, step):
        from .record_pages import assemble, page_shift
        deadline = time.monotonic() + 180
        pages = []
        header = None
        stationary = 0
        area = 0
        position = 0
        previous_scroll = scale = None
        while len(pages) < 96 and time.monotonic() < deadline:
            for _ in range(20 if not pages else 8):
                self.heartbeat()
                if self.stop.is_set() or handle not in record_windows():
                    raise RuntimeError('转发详情窗口已关闭或读取已中断')
                if time.monotonic() >= deadline:
                    raise RuntimeError('转发记录读取超时，未保存不完整记录')
                time.sleep(0.8)
                shot = window.capture()
                if shot.handle != handle:
                    raise RuntimeError('转发详情窗口已变化')
                rows = vision.ocr(shot.image)
                if header is None:
                    if not rows:
                        continue
                    header = _body_top(rows)
                view = shot.image.crop((0, header, shot.image.width, shot.image.height))
                # A partial attachment cannot be looked up by its thumbnail.
                # Wait for a visible loading tile; find originals from the full
                # bounding box only after consecutive viewports are assembled.
                tiles, _ = _photo_regions(view, 0, False)
                pending = [dict(kind='image', crop=view.crop((x+1,y+1,r-1,b-1)))
                           for x,y,r,b in tiles if max(r-x,b-y) <= 142 and y > 2 and b < view.height-2]
                if not loading(pending):
                    break
            else:
                raise RuntimeError('转发记录图片加载超时，未保存不完整记录')

            scroll = _scroll_info(handle)
            if not pages and scroll and scroll[1] > scroll[0][0]:
                if window.scroll(shot, (view.width//2, header+view.height//2), 6) is False:
                    raise RuntimeError('转发记录向开头翻页超时')
                continue
            delta = scroll[1]-previous_scroll[1] if scroll and previous_scroll and scroll[0] == previous_scroll[0] else None
            if delta is None:
                scale = None
            expected = delta*scale if delta is not None and scale is not None else None
            shift = page_shift(pages[-1][1], view) if pages else None
            if pages and (shift is None or (shift == 0 and delta)) and expected is not None:
                # Corroboration for repeated artwork only: even when the native
                # scroll position is known, the proposed seam must match pixels.
                shift = page_shift(pages[-1][1], view, expected)
            if shift and delta and delta > 0:
                scale = shift / delta
            elif shift and delta is not None:
                scale = None
            if shift == 0 and delta:
                shift = None
            previous_scroll = scroll
            if pages and shift is None:
                raise RuntimeError('转发记录翻页无法唯一衔接，保留卡片按较小步长重读')
            if pages and shift == 0:
                stationary += 1
                if stationary >= 2:
                    if scroll and scroll[1] < scroll[0][1]-scroll[0][2]+1:
                        raise RuntimeError('转发记录停在中途，未保存不完整记录')
                    document, rows = assemble(pages)
                    entries = parse_record(document, rows=rows, header=0, at_end=True)
                    if loading(entries):
                        raise RuntimeError('转发记录仍含未加载的图片')
                    if self.stop.is_set() or time.monotonic() >= deadline:
                        raise RuntimeError('转发记录读取中断或超时，未保存不完整记录')
                    return entries
            else:
                stationary = 0
                position += shift or 0
                area += view.width * view.height
                if area > 48_000_000:
                    raise RuntimeError('转发记录超过本次读取容量，未保存不完整记录')
                local_rows = [((x,y-header,r,b-header),text,score) for (x,y,r,b),text,score in rows
                              if (y+b)/2 >= header]
                pages.append((position, view, local_rows))
            if handle not in record_windows() or self.stop.is_set():
                raise RuntimeError('转发详情窗口已关闭或读取已中断')
            if window.scroll(shot, (view.width//2, header+view.height//2), -1 if stationary else -step) is False:
                raise RuntimeError('转发记录翻页超时，未保存不完整记录')
        raise RuntimeError('转发记录读取达到翻页或时间上限，未保存不完整记录')

    def _store_record(self, group, row, entries):
        from .images import find_original, original_text
        directory = self.settings.data_dir / 'record-images'
        directory.mkdir(exist_ok=True)
        lines, materials = [], []
        for entry in entries:
            if entry['kind'] == 'image':
                path = find_original(entry['crop'], self.settings.wecom_cache_root, self.settings.image_lookback_hours)
                if path:
                    path = self.retain_photo(group, path)
                if not path:
                    # The window shows the photo clearly; keep that rendering.
                    raw = entry['crop'].tobytes()
                    path = str(directory / (sha256(raw).hexdigest()[:24] + '.png'))
                    entry['crop'].save(path)
                text = original_text(path)
                materials.append(('image', vision.dhash(entry['crop'], 16), text, path, entry['crop']))
                lines.append(f'{entry["sender"]} {entry["when"]}：[图片]')
            else:
                text = f'（聊天记录里 {entry["sender"]} {entry["when"]} 说）{entry["text"]}'
                materials.append(('text', vision.text_key(entry['text']), text, None, None))
                lines.append(f'{entry["sender"]} {entry["when"]}：{entry["text"][:200]}')
        title = (row['text'] or '').split('\n')[0]
        transcript = f'【学生转发了一段聊天记录：{title}，共 {len(entries)} 条】\n' + '\n'.join(lines)
        thumbs = []
        with self.store.tx():
            question = self.store.one(
                "SELECT q.* FROM questions q JOIN messages m ON m.question_id=q.id WHERE q.id=? AND m.id=? "
                "AND q.group_name=? AND m.group_name=q.group_name AND q.student=? AND m.sender=q.student "
                "AND m.kind='record' AND m.role='student' AND q.status IN "
                "('COLLECTING','READY','CLASSIFYING','NEEDS_CONTEXT','CLASSIFIED','ANSWERING','ANSWERED')",
                (row['question_id'], row['id'], group, row['sender']))
            if not question or self.store.get(f'record_done:{row["id"]}'):
                return
            for kind, fingerprint, text, path, crop in materials:
                cursor = self.store.run(
                    'INSERT INTO messages(group_name,side,sender,kind,fingerprint,text,image_path,role,question_id,seen_at) '
                    'VALUES(?,?,?,?,?,?,?,?,?,?)', (group, 'left', row['sender'], kind, fingerprint, text, path,
                                                    'record', question['id'], now_iso()))
                if crop is not None:
                    thumbs.append((cursor.lastrowid, crop))
            self.store.run('UPDATE messages SET text=? WHERE id=?', (transcript, row['id']))
            self.store.put(f'record_done:{row["id"]}', len(entries))
            self._recollect(question, time.time())
            self.store.run('UPDATE questions SET next_try_at=0 WHERE id=?', (question['id'],))
        for mid, crop in thumbs:
            try:
                thumb = crop.copy()
                thumb.thumbnail((300, 300))
                thumb.save(self.settings.thumbs_dir / f'{mid}.png')
            except OSError:
                pass
        self.store.event('INFO', f'{group}：读完 {row["sender"]} 转发的聊天记录：{len(entries)} 条（{len(thumbs)} 张图片），并进同一道题',
                         row['question_id'], group)
