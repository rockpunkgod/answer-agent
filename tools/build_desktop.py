"""Build the existing desktop/workbench as a windowed Windows executable."""
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def main():
    destination = (ROOT / 'dist').resolve()
    target = (destination / 'AnswerAgent').resolve()
    if not destination.is_relative_to(ROOT) or not target.is_relative_to(destination) or target == destination:
        raise ValueError('Build destination escaped dist')
    if (target / 'data').exists() or (target / 'private').exists():
        raise ValueError('Build destination contains business data; it will not be overwritten')
    subprocess.run([sys.executable, '-m', 'PyInstaller', '--noconfirm',
                    '--distpath', str(destination), '--workpath', str(ROOT / 'build/desktop'),
                    str(ROOT / 'AnswerAgent.spec')], cwd=ROOT, check=True)
    # Installation pointer only, with no credentials or copied business data.
    (target / 'AnswerAgent.workspace').write_text(str(ROOT) + '\n', encoding='utf-8')
    print(target / 'AnswerAgent.exe')


if __name__ == '__main__':
    main()
