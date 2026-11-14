"""Select existing writable workspace before loading desktop/business modules."""
import argparse
import multiprocessing
import os
from pathlib import Path
import sys


def choose_workspace(explicit=None):
    if explicit:
        root = Path(explicit)
    elif getattr(sys, 'frozen', False):
        setting = Path(sys.executable).with_suffix('.workspace')
        root = Path(setting.read_text(encoding='utf-8').strip()) if setting.is_file() else Path(sys.executable).parent
    else:
        root = Path(__file__).resolve().parents[1]
    if not root.is_absolute() or str(root).startswith(('\\\\', '//')):
        raise ValueError('请选择本机的项目工作目录')
    return root.resolve(strict=True)


def main():
    multiprocessing.freeze_support()
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('--workspace', type=Path)
    parser.add_argument('--package-check', type=Path)
    args, remaining = parser.parse_known_args()
    root = choose_workspace(args.workspace)
    os.environ['ANSWER_AGENT_WORKSPACE'] = str(root)
    os.chdir(root)
    sys.argv = [sys.argv[0], *remaining]
    if args.package_check:
        from .desktop_package_check import run
        run(args.package_check)
    else:
        from .desktop_workbench import main as desktop_main
        desktop_main()
