"""Win32 access to the WeCom main window: find, capture, click, type, scroll.

Everything works on a background window through posted messages, so the
machine can be used for other things meanwhile. Coordinates passed in are
pixels of the captured content image; they are scaled to client pixels here.
"""
import ctypes
from ctypes import wintypes as w
import time

user = ctypes.WinDLL('user32', use_last_error=True)
gdi = ctypes.WinDLL('gdi32', use_last_error=True)
kernel = ctypes.WinDLL('kernel32', use_last_error=True)

WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP = 0x200, 0x201, 0x202
WM_LBUTTONDBLCLK, WM_MOUSEWHEEL = 0x203, 0x20A
WM_KEYDOWN, WM_KEYUP, WM_CHAR = 0x100, 0x101, 0x102
VK = dict(enter=0x0D, back=0x08, delete=0x2E, end=0x23, home=0x24, escape=0x1B, down=0x28)

user.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
user.PostMessageW.restype = w.BOOL
user.SendMessageTimeoutW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM, w.UINT, w.UINT, ctypes.POINTER(ctypes.c_size_t)]
user.SendMessageTimeoutW.restype = w.LPARAM
user.GetWindowTextW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
user.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
user.IsWindowVisible.argtypes = [w.HWND]
user.IsWindow.argtypes = [w.HWND]
user.IsIconic.argtypes = [w.HWND]
user.IsHungAppWindow.argtypes = [w.HWND]
user.ShowWindow.argtypes = [w.HWND, ctypes.c_int]
user.GetWindow.argtypes = [w.HWND, w.UINT]
user.GetWindow.restype = w.HWND
user.GetClientRect.argtypes = [w.HWND, ctypes.POINTER(w.RECT)]
user.GetWindowRect.argtypes = [w.HWND, ctypes.POINTER(w.RECT)]
user.ClientToScreen.argtypes = [w.HWND, ctypes.POINTER(w.POINT)]
user.GetWindowDC.argtypes = [w.HWND]
user.GetWindowDC.restype = w.HDC
user.ReleaseDC.argtypes = [w.HWND, w.HDC]
user.PrintWindow.argtypes = [w.HWND, w.HDC, w.UINT]
gdi.CreateCompatibleDC.argtypes = [w.HDC]
gdi.CreateCompatibleDC.restype = w.HDC
gdi.CreateCompatibleBitmap.argtypes = [w.HDC, ctypes.c_int, ctypes.c_int]
gdi.CreateCompatibleBitmap.restype = w.HBITMAP
gdi.SelectObject.argtypes = [w.HDC, w.HANDLE]
gdi.SelectObject.restype = w.HANDLE
gdi.DeleteObject.argtypes = [w.HANDLE]
gdi.DeleteDC.argtypes = [w.HDC]
gdi.GetDIBits.argtypes = [w.HDC, w.HBITMAP, w.UINT, w.UINT, ctypes.c_void_p, ctypes.c_void_p, w.UINT]
kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
kernel.OpenProcess.restype = w.HANDLE
kernel.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)]
kernel.CloseHandle.argtypes = [w.HANDLE]


class WeComUnavailable(RuntimeError):
    pass


_dpi_set = False


def physical_dpi():
    """Per-monitor v2 for the whole process: captures and clicks share pixels."""
    global _dpi_set
    if not _dpi_set:
        try:
            user.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except (AttributeError, OSError):
            pass
        _dpi_set = True


def _process_name(handle):
    pid = w.DWORD()
    user.GetWindowThreadProcessId(handle, ctypes.byref(pid))
    process = kernel.OpenProcess(0x1000, False, pid.value)
    if not process:
        return ''
    try:
        buffer = ctypes.create_unicode_buffer(32768)
        size = w.DWORD(len(buffer))
        if not kernel.QueryFullProcessImageNameW(process, 0, buffer, ctypes.byref(size)):
            return ''
        return buffer.value.rsplit('\\', 1)[-1].lower()
    finally:
        kernel.CloseHandle(process)


def find_main_window():
    """The largest top-level WXWork window titled 企业微信."""
    found = []

    @ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def visit(handle, _):
        title = ctypes.create_unicode_buffer(256)
        user.GetWindowTextW(handle, title, 256)
        if title.value == '企业微信' and not user.GetWindow(handle, 4) and _process_name(handle) == 'wxwork.exe':
            rect = w.RECT()
            user.GetWindowRect(handle, ctypes.byref(rect))
            found.append(((rect.right - rect.left) * (rect.bottom - rect.top), int(handle)))
        return True

    user.EnumWindows(visit, 0)
    if not found:
        raise WeComUnavailable('WECOM_NOT_RUNNING')
    return max(found)[1]


def preview_windows():
    """Visible WeCom image-preview windows (opened by double-clicking a photo)."""
    found = []

    @ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def visit(handle, _):
        if user.IsWindowVisible(handle) and _process_name(handle) == 'wxwork.exe':
            name = ctypes.create_unicode_buffer(64)
            user.GetClassNameW(handle, name, 64)
            if name.value == 'ImagePreview':
                found.append(int(handle))
        return True

    user.EnumWindows(visit, 0)
    return found


def close_window(handle):
    user.PostMessageW(handle, 0x0010, 0, 0)   # WM_CLOSE


class Frame:
    """A captured content image plus the mapping back to client pixels."""
    def __init__(self, image, handle, scale_x, scale_y):
        self.image, self.handle = image, handle
        self.scale_x, self.scale_y = scale_x, scale_y

    @property
    def size(self):
        return self.image.size


class WeComWindow:
    def __init__(self):
        physical_dpi()
        self.handle = None

    def _handle(self):
        if self.handle is None or not user.IsWindow(self.handle):
            self.handle = find_main_window()
        return self.handle

    def ensure_visible(self):
        handle = self._handle()
        if user.IsIconic(handle) or not user.IsWindowVisible(handle):
            user.ShowWindow(handle, 4)  # SW_SHOWNOACTIVATE: restore without stealing focus
            time.sleep(0.8)
        return handle

    def capture(self):
        from PIL import Image
        handle = self.ensure_visible()
        if user.IsHungAppWindow(handle):
            raise WeComUnavailable('WECOM_NOT_RESPONDING')
        rect = w.RECT()
        user.GetWindowRect(handle, ctypes.byref(rect))
        width, height = rect.right - rect.left, rect.bottom - rect.top
        if width < 300 or height < 300:
            raise WeComUnavailable('WECOM_WINDOW_TOO_SMALL')
        dc = user.GetWindowDC(handle)
        memory = gdi.CreateCompatibleDC(dc)
        bitmap = gdi.CreateCompatibleBitmap(dc, width, height)
        previous = gdi.SelectObject(memory, bitmap)
        try:
            try:
                ctypes.WinDLL('dwmapi').DwmFlush()
            except OSError:
                pass
            if not user.PrintWindow(handle, memory, 2):
                raise WeComUnavailable('PRINTWINDOW_FAILED')

            class Header(ctypes.Structure):
                _fields_ = [('size', w.DWORD), ('width', w.LONG), ('height', w.LONG),
                            ('planes', w.WORD), ('bits', w.WORD), ('compression', w.DWORD),
                            ('image_size', w.DWORD), ('x', w.LONG), ('y', w.LONG),
                            ('used', w.DWORD), ('important', w.DWORD)]
            info = Header(size=ctypes.sizeof(Header), width=width, height=-height, planes=1, bits=32)
            data = ctypes.create_string_buffer(width * height * 4)
            gdi.SelectObject(memory, previous)
            previous = None
            if gdi.GetDIBits(memory, bitmap, 0, height, data, ctypes.byref(info), 0) != height:
                raise WeComUnavailable('CAPTURE_PIXELS_UNAVAILABLE')
            image = Image.frombytes('RGB', (width, height), data.raw, 'raw', 'BGRX')
        finally:
            if previous:
                gdi.SelectObject(memory, previous)
            gdi.DeleteObject(bitmap)
            gdi.DeleteDC(memory)
            user.ReleaseDC(handle, dc)
        box = image.getbbox()
        if not box or box[2] - box[0] < 300 or box[3] - box[1] < 300:
            raise WeComUnavailable('CAPTURE_BLANK')
        # Under mixed monitor scaling WeCom paints at logical size into the
        # top-left of a physical-size bitmap. Clicks use the client size.
        content = image.crop((0, 0, box[2], box[3]))
        client = w.RECT()
        user.GetClientRect(handle, ctypes.byref(client))
        return Frame(content, handle, client.right / content.width, client.bottom / content.height)

    # ---- input -------------------------------------------------------
    def _lparam(self, frame, point):
        x = max(0, min(int(round(point[0] * frame.scale_x)), 32767))
        y = max(0, min(int(round(point[1] * frame.scale_y)), 32767))
        return (y << 16) | x

    def _post(self, message, wparam, lparam):
        if not user.PostMessageW(self._handle(), message, wparam, lparam):
            raise WeComUnavailable('POST_MESSAGE_FAILED')

    def click(self, frame, point, *, double=False):
        lp = self._lparam(frame, point)
        self._post(WM_MOUSEMOVE, 0, lp)
        time.sleep(0.02)
        self._post(WM_LBUTTONDOWN, 1, lp)
        time.sleep(0.03)
        self._post(WM_LBUTTONUP, 0, lp)
        if double:
            time.sleep(0.05)
            self._post(WM_LBUTTONDBLCLK, 1, lp)
            time.sleep(0.03)
            self._post(WM_LBUTTONUP, 0, lp)
        time.sleep(0.25)

    def type_text(self, text):
        """WM_CHAR per UTF-16 unit; newline becomes U+2028 (soft line break)."""
        data = text.replace('\r\n', '\n').replace('\n', ' ').encode('utf-16-le')
        for index in range(0, len(data), 2):
            self._post(WM_CHAR, int.from_bytes(data[index:index + 2], 'little'), 1)
            if index % 64 == 62:
                time.sleep(0.01)
        time.sleep(0.3)

    def key(self, name, times=1):
        code = VK[name]
        for index in range(times):
            self._post(WM_KEYDOWN, code, 1)
            self._post(WM_KEYUP, code, 0xC0000001)
            if index % 25 == 24:
                time.sleep(0.01)   # keep well under the 10,000 posted-message queue limit
        time.sleep(0.15)

    def scroll(self, frame, point, notches):
        """Positive notches scroll up (older messages)."""
        handle = self._handle()
        position = w.POINT(int(point[0] * frame.scale_x), int(point[1] * frame.scale_y))
        user.ClientToScreen(handle, ctypes.byref(position))
        lp = ((position.y & 0xFFFF) << 16) | (position.x & 0xFFFF)
        step = 120 if notches > 0 else -120
        result = ctypes.c_size_t()
        delivered = True
        for _ in range(abs(notches)):
            if not user.SendMessageTimeoutW(handle, WM_MOUSEWHEEL, ((step & 0xFFFF) << 16), lp, 0x2, 1000, ctypes.byref(result)):
                delivered = False
            time.sleep(0.05)
        time.sleep(0.4)
        return delivered
