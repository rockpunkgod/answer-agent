"""Compare offscreen Win32 messages and genuine archived RGB frames to the original."""
import argparse
import ctypes
from ctypes import wintypes as w
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from PIL import Image
from helpdesk.autopilot import wecom


class PrivateWindow:
    """Only this offscreen, nonactivating window can receive test input."""
    name="AnswerRustPrivateMessageReplay"

    def __init__(self, image=None):
        self.image=image
        self.handle=None
        self.ready=threading.Event()
        self.messages=[]
        self.thread=threading.Thread(target=self.pump,daemon=True)
        self.error=None

    def pump(self):
        try:
            self._pump()
        except Exception as err:
            self.error=err
            self.ready.set()

    def _pump(self):
        u=ctypes.WinDLL("user32",use_last_error=True)
        g=ctypes.WinDLL("gdi32",use_last_error=True)
        k=ctypes.WinDLL("kernel32",use_last_error=True)
        proc=ctypes.WINFUNCTYPE(ctypes.c_ssize_t,w.HWND,w.UINT,w.WPARAM,w.LPARAM)
        class WndClass(ctypes.Structure):
            _fields_=[("style",w.UINT),("proc",proc),("cbClsExtra",ctypes.c_int),("cbWndExtra",ctypes.c_int),
                      ("hInstance",w.HINSTANCE),("hIcon",w.HICON),("hCursor",w.HANDLE),("brush",w.HBRUSH),
                      ("menu",w.LPCWSTR),("name",w.LPCWSTR)]
        k.GetModuleHandleW.argtypes=[w.LPCWSTR];k.GetModuleHandleW.restype=w.HMODULE
        u.DefWindowProcW.argtypes=[w.HWND,w.UINT,w.WPARAM,w.LPARAM];u.DefWindowProcW.restype=ctypes.c_ssize_t
        u.RegisterClassW.argtypes=[ctypes.POINTER(WndClass)];u.RegisterClassW.restype=w.ATOM
        u.CreateWindowExW.argtypes=[w.DWORD,w.LPCWSTR,w.LPCWSTR,w.DWORD,ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_int,w.HWND,w.HMENU,w.HINSTANCE,w.LPVOID]
        u.CreateWindowExW.restype=w.HWND
        u.FillRect.argtypes=[w.HDC,ctypes.POINTER(w.RECT),w.HBRUSH]
        u.GetMessageW.argtypes=[ctypes.POINTER(w.MSG),w.HWND,w.UINT,w.UINT]
        u.DispatchMessageW.argtypes=[ctypes.POINTER(w.MSG)]
        u.DestroyWindow.argtypes=[w.HWND]
        class PaintStruct(ctypes.Structure):
            _fields_=[("hdc",w.HDC),("erase",w.BOOL),("rect",w.RECT),("restore",w.BOOL),
                      ("update",w.BOOL),("reserved",ctypes.c_byte*32)]
        u.BeginPaint.argtypes=[w.HWND,ctypes.POINTER(PaintStruct)];u.BeginPaint.restype=w.HDC
        u.EndPaint.argtypes=[w.HWND,ctypes.POINTER(PaintStruct)]
        u.UpdateWindow.argtypes=[w.HWND]
        g.CreateSolidBrush.argtypes=[w.DWORD];g.CreateSolidBrush.restype=w.HBRUSH
        g.DeleteObject.argtypes=[w.HGDIOBJ]

        @proc
        def paint(hwnd,msg,wp,lp):
            if msg in (0xf,0x14,0x317,0x318):
                paint_struct=PaintStruct()
                dc=u.BeginPaint(hwnd,ctypes.byref(paint_struct)) if msg==0xf else wp
                if self.image is None:
                    for rect,color in [(w.RECT(0,0,420,360),0x00e9c457),(w.RECT(31,41,132,198),0x006734af)]:
                        brush=g.CreateSolidBrush(color)
                        u.FillRect(dc,ctypes.byref(rect),brush)
                        g.DeleteObject(brush)
                else:
                    from PIL import ImageWin
                    ImageWin.Dib(self.image).draw(dc,(0,0,*self.image.size))
                if msg==0xf:u.EndPaint(hwnd,ctypes.byref(paint_struct))
                return 1 if msg==0x14 else 0
            if msg in [0x200,0x201,0x202,0x203,0x20a,0x100,0x101,0x102]:
                self.messages.append((msg,wp,lp))
                return 0
            if msg==0x10:
                u.DestroyWindow(hwnd)
                return 0
            if msg==2:
                u.PostQuitMessage(0)
                return 0
            return u.DefWindowProcW(hwnd,msg,wp,lp)

        instance=k.GetModuleHandleW(None)
        cls=WndClass(proc=paint,hInstance=instance,name=self.name)
        if not u.RegisterClassW(ctypes.byref(cls)):raise ctypes.WinError(ctypes.get_last_error())
        width,height=self.image.size if self.image is not None else (420,360)
        self.handle=u.CreateWindowExW(0x08000080,self.name,self.name,0x90000000,-25000,-25000,width,height,None,None,instance,None)
        if not self.handle:raise ctypes.WinError(ctypes.get_last_error())
        u.UpdateWindow(self.handle)
        self.ready.set()
        msg=w.MSG()
        while u.GetMessageW(ctypes.byref(msg),None,0,0)>0:
            u.DispatchMessageW(ctypes.byref(msg))

    def __enter__(self):
        wecom.physical_dpi()
        self.thread.start()
        if not self.ready.wait(10):raise TimeoutError("private window")
        if self.error:raise self.error
        return self

    def __exit__(self,*_):
        wecom.user.PostMessageW(self.handle,0x10,0,0)
        self.thread.join(5)


def describe(frame):
    return dict(width=frame.image.width,height=frame.image.height,
                scale=[frame.scale_x,frame.scale_y],sha256=hashlib.sha256(frame.image.tobytes()).hexdigest(),
                points=[wecom.WeComWindow._lparam(None,frame,p) for p in [(12.5,31.5),(188.5,341.),(-3,50000)]])


def archived(image,client):
    if min(image.size)<300:return dict(error="WECOM_WINDOW_TOO_SMALL")
    box=image.getbbox()
    if not box or box[2]-box[0]<300 or box[3]-box[1]<300:return dict(error="CAPTURE_BLANK")
    trimmed=image.crop((0,0,box[2],box[3]))
    return describe(wecom.Frame(trimmed,0,client[0]/trimmed.width,client[1]/trimmed.height))


def main(args):
    with tempfile.TemporaryDirectory(prefix="rust-window-replay-") as temp, subprocess.Popen(
        [args.executable],stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,encoding="utf-8") as p:
        def call(fields):
            p.stdin.write(json.dumps(fields,ensure_ascii=False)+"\n"); p.stdin.flush()
            return json.loads(p.stdout.readline())
        with PrivateWindow() as private,patch.object(wecom,"find_main_window",side_effect=AssertionError("private window only")):
            python=wecom.WeComWindow()
            python.handle=private.handle
            # DWM returns a blank bitmap until it paints the newly created test window.
            deadline=time.monotonic()+3
            while True:
                try:
                    frame=python.capture()
                    break
                except wecom.WeComUnavailable as exc:
                    if str(exc)!="CAPTURE_BLANK" or time.monotonic()>=deadline:
                        raise
                    time.sleep(.1)
            prior=len(private.messages)
            python.click(frame,(12.5,31.5),double=True)
            python.type_text("老师A😀\r\nB\rC")
            python.key("end")
            delivered=python.scroll(frame,(12.5,31.5),-1)
            messages=private.messages[prior:]
            prior=len(private.messages)
            native=call(dict(hwnd=private.handle))
            same_messages=messages==private.messages[prior:]
            same_frame=native==dict(frame=describe(frame),wheel=delivered)
        seen=set(); frames=0; diff=0
        path=Path(temp)/"frame.bgrx"
        for png in sorted(args.data.glob("cursor-cases*/*/frames/*.png")):
            digest=hashlib.sha256(png.read_bytes()).digest()
            if digest in seen:continue
            seen.add(digest)
            with Image.open(png) as image:
                image=image.convert("RGB")
                path.write_bytes(image.tobytes("raw","BGRX"))
                client=(round(image.width*1.25),round(image.height*1.5))
                native=call(dict(path=str(path),size=image.size,client=client))
                diff+=native!=archived(image,client)
                frames+=1
        p.stdin.close()
        if p.wait():raise RuntimeError("native window adapter failed")
    print(json.dumps(dict(archived_unique=frames,pixel_diffs=diff,private_frame_matches=same_frame,
                          private_messages=len(messages),message_trace_matches=same_messages)))
    return int(diff>0 or not same_messages or not same_frame or frames==0)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable",type=Path);parser.add_argument("data",type=Path)
    raise SystemExit(main(parser.parse_args()))
