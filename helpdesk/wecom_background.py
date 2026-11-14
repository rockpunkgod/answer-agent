"""Exact-window Win32 capture and local OCR shared by the WeCom collector.

PrintWindow is deliberately isolated in a bounded child process: a hung client
must not hold the sender or its desktop lock. There is no screen-grab fallback,
window activation, clipboard access, or synthetic message metadata here.
"""
import ctypes
from ctypes import wintypes as w
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from uuid import uuid4
import time

from .wecom_native import NativeWeComTransport


def capture_window(root, handle=None, *, popup=False):
    """Child-process implementation; captures only the current verified HWND."""
    from PIL import Image
    root = Path(root).resolve()
    native = NativeWeComTransport({}, root, guard=lambda: None)
    before = native.focus_window()
    pointer = native.pointer()
    clipboard = native.user.GetClipboardSequenceNumber()
    main = native.main_window()
    target = main
    if popup:
        if type(handle) is not int or handle == main['handle']:
            raise ValueError('EXPLICIT_WECOM_POPUP_HANDLE_REQUIRED')
        target = native.focus_window(handle)
        class_name = ctypes.create_unicode_buffer(128)
        native.user.GetClassNameW(handle, class_name, 128)
        if (target['process_id'] != main['process_id'] or target['title']
                or class_name.value != 'WXworkWindow' or not native.user.IsWindowVisible(handle)
                or not 80 <= target['width'] <= 640 or not 80 <= target['height'] <= 640):
            raise ValueError('ACTUAL_WECOM_SMALL_POPUP_REQUIRED')
    elif handle is not None and target['handle'] != handle:
        raise ValueError('WECOM_WINDOW_CHANGED')
    handle = target['handle']
    if native.user.IsIconic(handle):
        raise ValueError('WECOM_WINDOW_MINIMIZED')
    width, height = target['width'], target['height']
    if not 100 <= width <= 8192 or not 100 <= height <= 8192 or width * height > 20_000_000:
        raise ValueError('WECOM_CAPTURE_GEOMETRY_INVALID')
    user = native.user
    gdi = ctypes.WinDLL('gdi32', use_last_error=True)
    user.GetWindowDC.argtypes = [w.HWND]; user.GetWindowDC.restype = w.HDC
    user.ReleaseDC.argtypes = [w.HWND, w.HDC]
    user.PrintWindow.argtypes = [w.HWND, w.HDC, w.UINT]
    gdi.CreateCompatibleDC.argtypes = [w.HDC]; gdi.CreateCompatibleDC.restype = w.HDC
    gdi.CreateCompatibleBitmap.argtypes = [w.HDC, ctypes.c_int, ctypes.c_int]
    gdi.CreateCompatibleBitmap.restype = w.HBITMAP
    gdi.SelectObject.argtypes = [w.HDC, w.HANDLE]; gdi.SelectObject.restype = w.HANDLE
    gdi.DeleteObject.argtypes = [w.HANDLE]; gdi.DeleteDC.argtypes = [w.HDC]
    gdi.GetDIBits.argtypes = [w.HDC, w.HBITMAP, w.UINT, w.UINT, ctypes.c_void_p, ctypes.c_void_p, w.UINT]
    dc = memory = bitmap = previous = None
    try:
        with native._physical_coordinates():
            dc = user.GetWindowDC(handle)
            if not dc: raise ValueError('WECOM_CAPTURE_DC_UNAVAILABLE')
            memory = gdi.CreateCompatibleDC(dc)
            bitmap = gdi.CreateCompatibleBitmap(dc, width, height)
            if not memory or not bitmap: raise ValueError('WECOM_CAPTURE_ALLOCATION_FAILED')
            previous = gdi.SelectObject(memory, bitmap)
            if not previous or previous == ctypes.c_void_p(-1).value:
                raise ValueError('WECOM_CAPTURE_ALLOCATION_FAILED')
            # DWM flush is only a rendering barrier, never identity evidence.
            ctypes.WinDLL('dwmapi').DwmFlush()
            if not user.PrintWindow(handle, memory, 2):
                raise ValueError('WECOM_PRINTWINDOW_FAILED')
            class Header(ctypes.Structure):
                _fields_ = [('size', w.DWORD), ('width', w.LONG), ('height', w.LONG),
                            ('planes', w.WORD), ('bits', w.WORD), ('compression', w.DWORD),
                            ('image_size', w.DWORD), ('x', w.LONG), ('y', w.LONG),
                            ('used', w.DWORD), ('important', w.DWORD)]
            info = Header(); info.size = ctypes.sizeof(Header)
            info.width = width; info.height = -height; info.planes = 1; info.bits = 32
            data = ctypes.create_string_buffer(width * height * 4)
            # A DIB source must be deselected before GetDIBits.
            gdi.SelectObject(memory, previous); previous = None
            if gdi.GetDIBits(memory, bitmap, 0, height, data, ctypes.byref(info), 0) != height:
                raise ValueError('WECOM_CAPTURE_PIXELS_UNAVAILABLE')
            image = Image.frombytes('RGB', (width, height), data.raw, 'raw', 'BGRX')
    finally:
        if previous and memory: gdi.SelectObject(memory, previous)
        if bitmap: gdi.DeleteObject(bitmap)
        if memory: gdi.DeleteDC(memory)
        if dc: user.ReleaseDC(handle, dc)
    if native.focus_window(handle) != target or native.main_window() != main:
        raise ValueError('WECOM_WINDOW_CHANGED_DURING_CAPTURE')
    unchanged = dict(foreground=native.focus_window() == before,
                     pointer=native.pointer() == pointer,
                     clipboard=native.user.GetClipboardSequenceNumber() == clipboard)
    if all(high - low < 3 for low, high in image.getextrema()):
        raise ValueError('WECOM_CAPTURE_BLANK')
    directory = root / 'data/private/wecom-background'
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (uuid4().hex + '.png'); image.save(path)
    from .storage import now
    result = dict(status='WINDOW_CAPTURED', backend='WIN32_PRINTWINDOW', window=target,
                  path=str(path), sha256=sha256(path.read_bytes()).hexdigest(),
                  observed_at=now(), unchanged=unchanged, input_performed=False)
    if popup:
        result.update(scope='WECOM_PROCESS_POPUP_OBSERVATION', main_window=main)
    path.with_suffix('.json').write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')
    return result


def capture(root, handle=None, *, timeout=12, popup=False):
    root = Path(root).resolve()
    arguments = [sys.executable, '-X', 'utf8', '-B', '-m', 'tools.wecom_background',
                 '_capture', '--workspace', str(root)]
    if handle is not None: arguments.extend(['--handle', str(handle)])
    if popup: arguments.append('--popup')
    try:
        child = subprocess.run(arguments, cwd=root, capture_output=True, text=True,
                               encoding='utf-8', timeout=timeout,
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except subprocess.TimeoutExpired:
        raise ValueError('WECOM_CAPTURE_TIMEOUT') from None
    value = json.loads(child.stdout)
    if child.returncode or value.get('status') != 'WINDOW_CAPTURED':
        raise ValueError(value.get('reason', 'WECOM_CAPTURE_FAILED'))
    path = Path(value['path']).resolve(strict=True)
    if not path.is_relative_to(root / 'data/private/wecom-background') or sha256(path.read_bytes()).hexdigest() != value['sha256']:
        raise ValueError('WECOM_CAPTURE_EVIDENCE_CHANGED')
    return value


class LocalOCR:
    """Lazy singleton per runtime; never loads a model on every idle poll."""
    def __init__(self):
        self.engine = None

    def read(self, path):
        if self.engine is None:
            from rapidocr import RapidOCR
            self.engine = RapidOCR(params={'EngineConfig.onnxruntime.intra_op_num_threads': 2,
                                          'EngineConfig.onnxruntime.inter_op_num_threads': 1})
        output = self.engine(str(path))
        result = zip(output.boxes, output.txts, output.scores) if output.boxes is not None else []
        return [dict(box=box, text=text, confidence=float(confidence))
                for raw, text, confidence in result for box in [raw.tolist()]]


class DirectedWindow:
    """Bounded window messages. No global key, cursor, clipboard or activation API."""
    def __init__(self, root, evidence, *, guard):
        self.native = NativeWeComTransport({}, root, guard=guard)
        self.guard = guard
        self.target = evidence['window']
        self.root = Path(root).resolve()
        if self.native.main_window() != self.target:
            raise ValueError('WECOM_WINDOW_CHANGED')
        self.user = self.native.user
        self.user.SendMessageTimeoutW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM,
            w.UINT, w.UINT, ctypes.POINTER(ctypes.c_size_t)]
        self.user.SendMessageTimeoutW.restype = w.LPARAM
        foreground = self.native.focus_window()
        if foreground['process'] == 'WXWork':
            raise ValueError('WECOM_IN_USE_BY_OPERATOR')
        self.foreground = (foreground['handle'], foreground['process_id'])
        self.pointer = self.native.pointer()
        self.clipboard = self.user.GetClipboardSequenceNumber()

    def check(self):
        self.guard()
        self.native._check_modifiers()
        self.native._interactive_desktop()
        current = self.native.focus_window()
        # The operator may keep using unrelated applications. These directed
        # messages never read their keyboard, pointer or clipboard as input.
        if current['process'] == 'WXWork':
            raise ValueError('WECOM_BECAME_FOREGROUND')
        if self.native.main_window() != self.target:
            raise ValueError('WECOM_WINDOW_CHANGED')

    def _message(self, message, wp, lp):
        self.check()
        result = ctypes.c_size_t()
        if not self.user.SendMessageTimeoutW(self.target['handle'], message, wp, lp, 0x22, 500, ctypes.byref(result)):
            raise ValueError('WINDOW_MESSAGE_RESULT_UNKNOWN')
        self.check()

    def click(self, point):
        x, y = point
        if (any(type(v) is not int for v in point) or not 0 <= x < min(self.target['width'], 32768)
                or not 0 <= y < min(self.target['height'], 32768)):
            raise ValueError('POINT_OUTSIDE_WECOM_WINDOW')
        lp = (y << 16) | x
        for message, wp in ((0x200, 0), (0x201, 1), (0x202, 0)):
            self._message(message, wp, lp)
        time.sleep(.15)
        self.check()

    def type_text(self, text):
        # No Enter or shortcuts; submission has a separate guarded send control.
        if not isinstance(text, str) or not text or len(text) > 6000 or any(c in text for c in ('\x00', '\r', '\n', '\t')):
            raise ValueError('BOUNDED_SINGLE_LINE_TEXT_REQUIRED')
        data = text.encode('utf-16-le')
        for offset in range(0, len(data), 2):
            self._message(0x102, int.from_bytes(data[offset:offset+2], 'little'), 1)


class DirectedPopup(DirectedWindow):
    """Only mouse selection in an actually captured same-process small popup."""
    def __init__(self, root, evidence, *, guard):
        if evidence.get('scope') != 'WECOM_PROCESS_POPUP_OBSERVATION':
            raise ValueError('ACTUAL_WECOM_POPUP_CAPTURE_REQUIRED')
        super().__init__(root, dict(evidence, window=evidence['main_window']), guard=guard)
        self.main = self.target
        self.target = evidence['window']
        if self.target['process_id'] != self.main['process_id']:
            raise ValueError('WECOM_POPUP_PROCESS_CHANGED')
        self.check()

    def check(self):
        self.guard()
        self.native._check_modifiers()
        if self.native.focus_window()['process'] == 'WXWork':
            raise ValueError('WECOM_BECAME_FOREGROUND')
        if self.native.main_window() != self.main or self.native.focus_window(self.target['handle']) != self.target:
            raise ValueError('WECOM_WINDOW_CHANGED')

    def _message(self, message, wp, lp):
        if message not in (0x200, 0x201, 0x202):
            raise ValueError('POPUP_MOUSE_SELECTION_ONLY')
        return super()._message(message, wp, lp)

    def type_text(self, text):
        raise ValueError('POPUP_MOUSE_SELECTION_ONLY')
