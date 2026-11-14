"""Keep writable business data separate from bundled application resources."""
import os
from pathlib import Path
import shutil
import sys

WORKSPACE_ENV = 'ANSWER_AGENT_WORKSPACE'


def workspace_root():
    value = os.environ.get(WORKSPACE_ENV)
    if not value:
        return Path(__file__).resolve().parents[1]
    path = Path(value)
    if not path.is_absolute() or value.startswith(('\\\\', '//')):
        raise ValueError('工作目录必须是本机绝对路径')
    return path.resolve(strict=True)


def script_python():
    """A frozen GUI executable is not a general Python script interpreter."""
    if not getattr(sys, 'frozen', False):
        return sys.executable
    executable = shutil.which('python.exe')
    if not executable or Path(executable).resolve() == Path(sys.executable).resolve():
        raise ValueError('教学脚本需要已安装的本机 Python，不能用桌面程序代替解释器')
    return executable
