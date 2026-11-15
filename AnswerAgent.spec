# Windows desktop package; private data and browser profiles are never included.
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

root = Path(SPECPATH)
analysis = Analysis(
    [str(root / 'run_desktop.pyw')],
    pathex=[str(root)],
    binaries=[],
    datas=(collect_data_files('helpdesk', includes=['migrations/*.sql', 'static/*', 'teaching/*.md', '*.mjs'])
           + collect_data_files('rapidocr', includes=['config.yaml', 'default_models.yaml',
                'models/PP-OCRv6_det_small.onnx', 'models/PP-OCRv6_rec_small.onnx',
                'models/ch_ppocr_mobile_v2.0_cls_mobile.onnx', 'models/en_PP-OCRv5_rec_mobile.onnx'])),
    hiddenimports=collect_submodules('helpdesk'),
    hookspath=[],
    runtime_hooks=[],
    # LocalOCR explicitly runs ONNX Runtime; optional RapidOCR engines are not
    # desktop dependencies. Avoid dragging the host's unrelated ML stack in.
    excludes=['PyQt5', 'PyQt6', 'PySide2', 'PySide6', 'torch', 'torchvision',
              'torchaudio', 'tensorflow', 'paddle', 'tensorrt', 'openvino'],
    noarchive=False,
)
pyz = PYZ(analysis.pure)
exe = EXE(pyz, analysis.scripts, [], exclude_binaries=True, name='AnswerAgent',
          debug=False, bootloader_ignore_signals=False, strip=False, upx=False,
          console=False, disable_windowed_traceback=False)
collection = COLLECT(exe, analysis.binaries, analysis.datas,
                     strip=False, upx=False, name='AnswerAgent')
