# PyInstaller spec for the Answer Autopilot desktop program.
# Build with:  python tools/build_autopilot.py
import os
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

root = Path(SPECPATH)
skill_root = Path(os.environ.get('AUTOPILOT_SKILL_ROOT', r'E:\作业帮\.tools\ANSWER-acceptance-1c388a0'))

# Course skill files used for answering are bundled as a fallback copy.
import sys
sys.path.insert(0, str(root))
from helpdesk.autopilot.brain import SKILL_FILES
skills = []
for relative in sorted({f for files in SKILL_FILES.values() for f in files}):
    source = skill_root / relative
    if source.is_file():
        skills.append((str(source), str(Path('helpdesk/autopilot/skills') / Path(relative).parent)))

analysis = Analysis(
    [str(root / 'AnswerAutopilot.pyw')],
    pathex=[str(root)],
    binaries=[],
    datas=([(str(root / 'helpdesk/autopilot/ui'), 'helpdesk/autopilot/ui'),
            (str(root / 'tools/u2-quota-sync'), 'tools/u2-quota-sync'),
            (str(root / 'helpdesk/autopilot/answer_spec.md'), 'helpdesk/autopilot'),
            (str(root / 'helpdesk/autopilot/gap_transcripts.json'), 'helpdesk/autopilot'),
            (str(root / 'helpdesk/autopilot/grammar_transcripts.json'), 'helpdesk/autopilot'),
            (str(root / 'helpdesk/autopilot/reading_transcripts.json'), 'helpdesk/autopilot'),
            (str(root / 'helpdesk/autopilot/cloze_transcripts.json'), 'helpdesk/autopilot'),
            (str(root / 'helpdesk/autopilot/verified_papers.json'), 'helpdesk/autopilot')] + skills
           + collect_data_files('tzdata')
           + collect_data_files('rapidocr', includes=['config.yaml', 'default_models.yaml', '**/*.yaml',
                'models/PP-OCRv6_det_small.onnx', 'models/PP-OCRv6_rec_small.onnx',
                'models/ch_ppocr_mobile_v2.0_cls_mobile.onnx'])),
    hiddenimports=collect_submodules('helpdesk.autopilot') + ['tzdata'],
    hookspath=[],
    runtime_hooks=[],
    excludes=['PyQt5', 'PyQt6', 'PySide2', 'PySide6', 'torch', 'torchvision', 'torchaudio', 'tensorflow',
              'paddle', 'tensorrt', 'openvino', 'matplotlib', 'pandas', 'scipy', 'playwright', 'IPython',
              'notebook', 'tkinter'],
    noarchive=False,
)
pyz = PYZ(analysis.pure)
exe = EXE(pyz, analysis.scripts, [], exclude_binaries=True, name='AnswerAutopilot',
          icon=str(root / 'build/autopilot.ico'), debug=False, strip=False, upx=False,
          console=False, disable_windowed_traceback=False)
collection = COLLECT(exe, analysis.binaries, analysis.datas, strip=False, upx=False, name='AnswerAutopilot')
