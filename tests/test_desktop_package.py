import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from helpdesk.desktop_bootstrap import choose_workspace
from helpdesk.runtime_paths import WORKSPACE_ENV, workspace_root, script_python


class DesktopPackageTests(unittest.TestCase):
    def test_frozen_program_uses_external_workspace_without_moving_data(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            install=root/'program';install.mkdir()
            private=root/'existing-project';private.mkdir()
            (private/'evidence.db').write_bytes(b'original record')
            executable=install/'AnswerAgent.exe'
            executable.with_suffix('.workspace').write_text(str(private),encoding='utf-8')
            with patch('sys.frozen',True,create=True),patch('sys.executable',str(executable)):
                selected=choose_workspace()
                self.assertEqual(selected,private.resolve())
                with patch.dict(os.environ,{WORKSPACE_ENV:str(selected)}):
                    self.assertEqual(workspace_root(),private.resolve())
            self.assertEqual((private/'evidence.db').read_bytes(),b'original record')
            self.assertFalse((install/'data').exists())

    def test_relative_workspace_rejected_and_explicit_local_path_wins(self):
        with self.assertRaises(ValueError):choose_workspace('relative-project')
        with patch.dict(os.environ,{WORKSPACE_ENV:'relative-project'}):
            with self.assertRaises(ValueError):workspace_root()
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(choose_workspace(folder),Path(folder).resolve())

    def test_frozen_executable_is_never_used_as_a_python_script_runner(self):
        with patch('sys.frozen',True,create=True),patch('sys.executable','C:/app/AnswerAgent.exe'):
            with patch('helpdesk.runtime_paths.shutil.which',return_value='C:/app/AnswerAgent.exe'):
                with self.assertRaises(ValueError):script_python()
            with patch('helpdesk.runtime_paths.shutil.which',return_value='C:/Python313/python.exe'):
                self.assertEqual(script_python(),'C:/Python313/python.exe')
