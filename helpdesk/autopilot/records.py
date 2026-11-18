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

log = logging.getLogger('autopilot')
user = ctypes.WinDLL('user32', use_last_error=True)

WHEN = re.compile(r'((?:\d{4}/)?\d{1,2}/\d{1,2})?\s*(\d{1,2}:\d{2}(?::\d{2})?)\s*$')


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


def parse_record(image):
    """Entries fully visible in one capture of the record window, top to bottom.

    [dict(sender, when, kind='image'|'text', text, crop, top, bottom)]; an entry
    running into the bottom edge is left for the next page.
    """
    rows = vision.ocr(image)
    width, height = image.size
    pixels = np.asarray(image.convert('L')).astype(np.int16)
    # The header: title and the date under it; entries start below.
    header = max([r[0][3] for r in rows if r[0][1] < 110] + [60]) + 6
    senders = []
    for box, text, score in rows:
        if box[0] > 80 or box[1] < header or score < 0.5:
            continue
        match = WHEN.search(text.replace(' ', ''))
        if not match or not match.group(2):
            continue
        name = text.replace(' ', '')[:match.start()].split('@')[0].strip()
        if name:
            senders.append(dict(name=name, when=' '.join(g for g in match.groups() if g), top=box[1], bottom=box[3]))
    senders.sort(key=lambda s: s['top'])
    entries = []
    for index, sender in enumerate(senders):
        start = sender['bottom'] + 4
        end = senders[index + 1]['top'] - 4 if index + 1 < len(senders) else height - 2
        if end - start < 12:
            continue
        region = pixels[start:end]
        dark = region < 248          # light enough to include a photo's pale frame
        # Drop the full-width separator between entries. A photo's frame line is
        # as wide, but vertical frame edges join its ends; a separator's ends are free.
        for y in np.flatnonzero(dark.sum(axis=1) > 0.8 * width):
            cols = np.flatnonzero(dark[y])
            joined = any(dark[max(0, y - 6):y - 1, cols[0]].any() or dark[y + 2:y + 7, cols[0]].any() for _ in [0])
            if not joined:
                dark[y] = False
        ys, xs = np.nonzero(dark[:, 20:width - 20])
        if not len(ys):
            continue
        top, bottom = start + int(ys.min()), start + int(ys.max())
        left, right = 20 + int(xs.min()), 20 + int(xs.max())
        if index + 1 == len(senders) and bottom >= height - 10:
            break        # runs off the bottom: complete on the next page
        framed = _framed(pixels, left, top, right, bottom)
        inside = [r for r in rows if top - 2 <= (r[0][1] + r[0][3]) / 2 <= bottom + 2]
        if framed:
            crop = image.crop((left + 1, top + 1, right, bottom))
            entries.append(dict(sender=sender['name'], when=sender['when'], kind='image', text='', crop=crop,
                                top=top, bottom=bottom))
        else:
            text = '\n'.join(r[1] for r in sorted(inside, key=lambda r: (r[0][1] // 8, r[0][0])))
            if text.strip():
                entries.append(dict(sender=sender['name'], when=sender['when'], kind='text', text=text.strip(),
                                    crop=None, top=top, bottom=bottom))
    return entries


def _framed(pixels, left, top, right, bottom):
    """A photo is drawn in a thin light frame: long light-grey runs on its top and bottom edges."""
    if bottom - top < 40 or right - left < 80:
        return False
    span = right - left

    def edge(rows):
        # A faint shadow row can sit just outside the frame line: look at three rows.
        return any((pixels[y, left:right] < 246).sum() > 0.85 * span for y in rows)

    return edge(range(top, top + 3)) and edge(range(bottom - 2, bottom + 1))


def loading(entries):
    """A photo still loading shows as a small, nearly uniform placeholder (about 123 px)."""
    for entry in entries:
        if entry['kind'] == 'image':
            gray = np.asarray(entry['crop'].convert('L')).astype(np.int16)
            if max(entry['crop'].size) <= 140 or gray.std() < 12:
                return True
    return False


def entry_key(entry):
    body = vision.dhash(entry['crop'], 16) if entry['kind'] == 'image' else vision.text_key(entry['text'])
    return (entry['sender'], entry['when'], entry['kind'], body)


class RecordMixin:
    """Opens forwarded chat records the students sent (called after every read)."""

    def open_records(self, group):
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
                entries = self._read_record(frame, card)
                if not entries:
                    self.store.event('WARN', f'{group}：聊天记录窗口里没读出内容（第 {tries} 次）', row['question_id'], group)
            except Exception as error:
                self.store.event('WARN', f'{group}：读取转发的聊天记录失败（第 {tries} 次）：{error}', row['question_id'], group)
                entries = None
            frame, layout = self.capture()
            if not self.title_matches(vision.read_title(frame.image, layout), group):
                frame, layout = self.open_group(group)
            shown = vision.parse_chat(frame.image, layout)
            if entries:
                self._store_record(group, row, entries)
            if entries or tries >= 2:
                # Read, or given up: planning may go ahead (with the card's preview if need be).
                self.store.run('UPDATE questions SET next_try_at=0 WHERE id=?', (row['question_id'],))
                if not entries:
                    self.store.event('WARN', f'{group}：两次都没读出 {row["sender"]} 转发的聊天记录，按卡片预览继续', row['question_id'], group)
            if opened == 3:
                break

    def _read_record(self, frame, card):
        from .wecom import WeComWindow, close_window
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
        entries, seen = [], set()
        try:
            window = WeComWindow()
            window.handle = handle
            last = None
            for page_number in range(40):
                # Photos load lazily (after opening and after each scroll): wait
                # until no placeholder is left; longer for the first page.
                for _ in range(20 if page_number == 0 else 8):
                    time.sleep(0.8)
                    shot = window.capture()
                    page = parse_record(shot.image)
                    if not loading(page):
                        break
                page = [e for e in page if not loading([e])]
                signature = vision.digest(shot.image.convert('L').resize((96, 96)).tobytes().hex())
                for entry in page:
                    key = entry_key(entry)
                    if key not in seen:
                        seen.add(key)
                        entries.append(entry)
                if signature == last:
                    break                # the end: scrolling no longer moves
                last = signature
                width, height = shot.image.size
                window.scroll(shot, (width // 2, height // 2), -4)
        finally:
            # Double-clicking can open two windows: close every one that appeared, nothing else.
            for h in record_windows():
                if h not in already:
                    close_window(h)
            time.sleep(0.4)
            self.store.put('record_windows:ours', [])
        return entries

    def _store_record(self, group, row, entries):
        from .images import find_original, photo_text
        directory = self.settings.data_dir / 'record-images'
        directory.mkdir(exist_ok=True)
        lines, materials = [], []
        for entry in entries:
            if entry['kind'] == 'image':
                path = find_original(entry['crop'], self.settings.wecom_cache_root, self.settings.image_lookback_hours)
                if not path:
                    # The window shows the photo clearly; keep that rendering.
                    raw = entry['crop'].tobytes()
                    path = str(directory / (sha256(raw).hexdigest()[:24] + '.png'))
                    entry['crop'].save(path)
                from .images import _load
                text = photo_text(_load(path))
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
        for mid, crop in thumbs:
            try:
                thumb = crop.copy()
                thumb.thumbnail((300, 300))
                thumb.save(self.settings.thumbs_dir / f'{mid}.png')
            except OSError:
                pass
        self.store.event('INFO', f'{group}：读完 {row["sender"]} 转发的聊天记录：{len(entries)} 条（{len(thumbs)} 张图片），并进同一道题',
                         row['question_id'], group)
