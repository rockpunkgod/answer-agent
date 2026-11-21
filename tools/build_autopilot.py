"""Build AnswerAutopilot.exe and install it to %LOCALAPPDATA%\\Programs\\AnswerAutopilot.

    python tools/build_autopilot.py            build + install (stops a running copy first)
    python tools/build_autopilot.py --no-install
"""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
INSTALL = Path(os.environ['LOCALAPPDATA']) / 'Programs' / 'AnswerAutopilot'


def make_icon(path):
    from PIL import Image, ImageDraw, ImageFont
    size = 256
    image = Image.new('RGBA', (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((8, 8, size - 8, size - 8), 56, fill=(37, 99, 235, 255))
    try:
        font = ImageFont.truetype('C:/Windows/Fonts/segoeuib.ttf', 150)
    except OSError:
        font = ImageFont.load_default()
    box = draw.textbbox((0, 0), 'A', font=font)
    draw.text(((size - box[2] - box[0]) / 2, (size - box[3] - box[1]) / 2 - 6), 'A', font=font, fill='white')
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])


def stop_running():
    script = ("Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'AnswerAutopilot.exe' -or "
              "$_.CommandLine -match 'helpdesk\\.autopilot (service|run)' } | "
              "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")
    subprocess.run(['powershell', '-NoProfile', '-Command', script], check=False)
    time.sleep(2)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--no-install', action='store_true')
    args = parser.parse_args()
    make_icon(ROOT / 'build/autopilot.ico')
    subprocess.run([sys.executable, '-m', 'PyInstaller', '--noconfirm', '--clean',
                    '--distpath', str(ROOT / 'dist'), '--workpath', str(ROOT / 'build/autopilot'),
                    str(ROOT / 'AnswerAutopilot.spec')], cwd=ROOT, check=True)
    built = ROOT / 'dist/AnswerAutopilot'
    # Which commit this build is: alert mails quote it so a report points at the right code.
    commit = subprocess.run(['git', 'rev-parse', '--short', 'HEAD'], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    dirty = subprocess.run(['git', 'status', '--porcelain', '--untracked-files=no'], cwd=ROOT,
                           capture_output=True, text=True).stdout.strip()
    (built / 'BUILD.txt').write_text(f'{commit or "unknown"}{" (uncommitted changes)" if dirty else ""} '
                                     f'{time.strftime("%Y-%m-%d %H:%M")}\n', encoding='utf-8')
    print('built', built / 'AnswerAutopilot.exe')
    if args.no_install:
        return
    stop_running()
    if INSTALL.exists():
        shutil.rmtree(INSTALL)
    shutil.copytree(built, INSTALL)
    print('installed', INSTALL / 'AnswerAutopilot.exe')


if __name__ == '__main__':
    main()
