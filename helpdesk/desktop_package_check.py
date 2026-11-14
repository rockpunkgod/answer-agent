"""Offline packaged-app acceptance; anonymous temporary data, hidden UI only."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
from threading import Thread
import tkinter as tk


def run(output):
    result = {'passed': False, 'real_sending': False, 'models_called': False,
              'external_model_requests': False}
    server = None
    root = None
    try:
        from .demo_server import DemoHTTPServer
        from .desktop_workbench import DesktopWorkbench
        from .workbench_client import WorkbenchClient
        from .storage import Store
        from .performance import PerformanceLedger
        from .performance_reports import PerformanceReports
        from .runtime_paths import workspace_root
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / 'anonymous.db'
            server = DemoHTTPServer(('127.0.0.1', 0), database, processing_mode='ACK_ONLY', performance_enabled=True)
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            client = WorkbenchClient(f'http://127.0.0.1:{server.server_port}')
            state = client.state()
            assert not state['automatic_delivery']['enabled']
            assert not state['automatic_answer']['enabled']
            client.control('paused', True)
            assert client.state()['desktop_controls']['paused']
            with client.opener.open(client.url + '/', timeout=5) as response:
                assert b'collect-now' in response.read() and response.status == 200
            with closing(Store(database)) as store:
                first = PerformanceReports(store, PerformanceLedger(store)).build('2026-11-06')
                second = PerformanceReports(store, PerformanceLedger(store)).build('2026-11-06')
                assert first['summary'] == second['summary']
                assert store.one('SELECT COUNT(*) FROM outbox')[0] == 0
                assert store.one('SELECT MAX(version) FROM schema_migrations')[0] == 7
                assert store.all('PRAGMA foreign_key_check') == []
            # Exercise the actual packaged ONNX engine and bundled model data.
            # This is a self-authored image, with no student data or GUI input.
            from PIL import Image, ImageDraw, ImageFont
            import rapidocr
            from .wecom_background import LocalOCR
            ocr_root=Path(rapidocr.__file__).parent
            for name in ('PP-OCRv6_det_small.onnx','PP-OCRv6_rec_small.onnx',
                         'ch_ppocr_mobile_v2.0_cls_mobile.onnx'):
                assert (ocr_root/'models'/name).is_file(), 'Packaged OCR model missing: '+name
            image=Image.new('RGB',(500,100),'white')
            ImageDraw.Draw(image).text((20,20),'Answer Agent 12345',fill='black',font=ImageFont.load_default(size=32))
            image_path=Path(folder)/'authored-ocr.png';image.save(image_path)
            result['models_called']=True
            words=LocalOCR().read(image_path)
            assert 'AnswerAgent12345' == ''.join(r['text'].replace(' ','') for r in words)
            result['local_ocr_inference']=True
            root = tk.Tk()
            root.withdraw()
            app = DesktopWorkbench(root, client)
            app.render(state)
            root.update_idletasks()
            assert app.show_wecom.cget('text') == '企业微信置前'
            assert app.collect.cget('text') == '立即采集'
            app.close()
            root.destroy()
            root = None
            server.shutdown()
            server.server_close()
            server = None
            thread.join(3)
            result.update(passed=True, embedded_http=True, sqlite_migrations=True,
                          static_assets=True, native_widgets=True, repeatable_report=True,
                          sqlite_schema_version=7,
                          workspace=str(workspace_root()))
    except Exception as error:
        result.update(error_type=type(error).__name__, error=str(error))
    finally:
        if root:
            root.destroy()
        if server:
            server.shutdown()
            server.server_close()
        Path(output).parent.mkdir(parents=True, exist_ok=True)
        Path(output).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    if not result['passed']:
        raise SystemExit(2)
