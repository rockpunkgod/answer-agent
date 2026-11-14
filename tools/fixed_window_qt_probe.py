"""Development-only, anonymous Qt window; no chat account or send control.

PyQt6 is optional and is not added to Answer Agent's production requirements.
The input target is a non-native QPlainTextEdit, as opposed to a Win32 Edit.
"""
import argparse
import ctypes
import json
import os
from pathlib import Path
from uuid import uuid4

from helpdesk.fixed_window_input import NativeWindowMessages
from helpdesk.runtime_paths import workspace_root


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pin',type=Path,required=True)
    args=parser.parse_args(argv)
    root=workspace_root();pin=args.pin.resolve()
    if not pin.is_relative_to((root/'data/private').resolve(strict=True)):
        parser.error('Probe records must stay in data/private')
    state=pin.with_suffix('.state.json')
    if pin.exists() or state.exists():parser.error('Existing probe evidence must not be overwritten')
    from PyQt6.QtCore import QPoint,Qt,QTimer,QT_VERSION_STR,qVersion
    from PyQt6.QtWidgets import QApplication,QWidget,QPlainTextEdit,QLabel,QVBoxLayout

    native=NativeWindowMessages(root);user=native.user
    app=QApplication([])
    token=uuid4().hex
    window=QWidget(flags=Qt.WindowType.Tool|Qt.WindowType.WindowDoesNotAcceptFocus)
    window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    window.setWindowTitle('Answer Agent Qt input probe '+token)
    layout=QVBoxLayout(window)
    layout.addWidget(QLabel('Anonymous Qt input probe - no chat / no send'))
    editor=QPlainTextEdit();editor.setObjectName('AnonymousQtComposer')
    layout.addWidget(editor)
    layout.addWidget(QLabel('System foreground, pointer and clipboard must stay unchanged.'))
    window.resize(480,220)
    handle=int(window.winId())  # hidden until physically placed on the approved display
    with native.native._physical_coordinates():
        if not user.SetWindowPos(handle,None,3200,1200,720,330,0x4|0x10):
            raise ValueError('ANONYMOUS_QT_PLACEMENT_FAILED')
        frame=native.window(handle)
        monitor=user.MonitorFromWindow
        monitor.argtypes=[ctypes.c_void_p,ctypes.c_uint];monitor.restype=ctypes.c_void_p
        class MonitorInfo(ctypes.Structure):
            _fields_=[('size',ctypes.c_uint),('monitor',ctypes.wintypes.RECT),
                      ('work',ctypes.wintypes.RECT),('flags',ctypes.c_uint)]
        info=MonitorInfo();info.size=ctypes.sizeof(info)
        user.GetMonitorInfoW.argtypes=[ctypes.c_void_p,ctypes.POINTER(MonitorInfo)]
        if not user.GetMonitorInfoW(monitor(handle,0),ctypes.byref(info)):
            raise ValueError('APPROVED_DISPLAY_NOT_PRESENT')
        bounds=[info.monitor.left,info.monitor.top,info.monitor.right,info.monitor.bottom]
        if bounds!=[2560,886,5120,2486] or not (2560<=frame['left'] and 886<=frame['top']
                and frame['left']+frame['width']<=5120 and frame['top']+frame['height']<=2486):
            raise ValueError('ANONYMOUS_QT_OUTSIDE_APPROVED_DISPLAY')

    def publish():
        # This is independent observation inside our anonymous host, not WM_GETTEXT
        # on a Qt root (which would only read the window title).
        focus=window.focusWidget()
        value=dict(purpose='ANONYMOUS_QT_INPUT_PROBE',token=token,pid=os.getpid(),
                   text=editor.toPlainText(),qt_focus_object=focus.objectName() if focus else None,
                   active=window.isActiveWindow(),qt_version=qVersion(),
                   qt_compile_version=QT_VERSION_STR,real_sending=False)
        temporary=state.with_suffix('.tmp')
        temporary.write_text(json.dumps(value,ensure_ascii=False),encoding='utf-8')
        temporary.replace(state)

    def ready():
        frame=native.window(handle)
        point=editor.viewport().mapTo(window,QPoint(16,16))
        scale=window.devicePixelRatioF()
        value=dict(purpose='ANONYMOUS_QT_INPUT_PROBE',token=token,pid=os.getpid(),
                   window_handle=handle,control_class=frame['control_class'],
                   window_geometry=[frame[k] for k in ('left','top','width','height')],
                   display_bounds=bounds,readback=state.name,
                   composer_point=[round(point.x()*scale),round(point.y()*scale)])
        publish();pin.write_text(json.dumps(value),encoding='utf-8')
    editor.textChanged.connect(publish)
    window.show()
    QTimer.singleShot(100,ready)
    # Probe never stays resident if its controlling process is interrupted.
    QTimer.singleShot(90000,window.close)
    return app.exec()


if __name__=='__main__':raise SystemExit(main())
