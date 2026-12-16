"""The full setup stops before downloading when the Visual C++ runtime is missing."""
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
import git_managed_install as installer


class Reached(Exception):
    """Setup went past the check to the download preparation."""


class VisualCpp(unittest.TestCase):
    def test_detection(self):
        with mock.patch('ctypes.WinDLL'):
            self.assertTrue(installer.visual_cpp_ready())
        with mock.patch('ctypes.WinDLL', side_effect=OSError(126, 'missing')):
            self.assertFalse(installer.visual_cpp_ready())

    def run_setup(self, ready, *args, pending=False):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        for name in ('installer/engine.py', 'installer/verify_runtime.py', 'mocap/runtime_registry.py',
                     'installer/git-support-lock.json', 'installer/external-assets.json', 'installer/team-runtime.json'):
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((ROOT / name).read_bytes())
        self.pending = root / '.setup/git-sync.pending'
        if pending:
            self.pending.parent.mkdir()
            self.pending.write_text('Run install.cmd to complete or retry.\n', encoding='utf8')
        usage = mock.Mock(free=1024**4)
        with mock.patch.object(installer, 'ROOT', root), \
                mock.patch.object(installer, 'cache_dependency_files'), \
                mock.patch.object(installer, 'app_lock', lambda _: contextlib.nullcontext()), \
                mock.patch.object(installer, 'source_snapshot', return_value={}), \
                mock.patch.object(installer.shutil, 'disk_usage', return_value=usage), \
                mock.patch.object(installer, 'visual_cpp_ready', return_value=ready), \
                mock.patch.object(installer, 'prepare_certificates', side_effect=Reached), \
                mock.patch.object(sys, 'argv', ['setup', *args]), \
                contextlib.redirect_stdout(io.StringIO()):
            installer.setup()

    def test_missing_stops_full_setup_and_leaves_no_marker(self):
        with self.assertRaises(SystemExit) as stopped:
            self.run_setup(False)
        self.assertIn('winget install --id Microsoft.VCRedist.2015+.x64', str(stopped.exception))
        self.assertFalse(self.pending.exists())

    def test_missing_keeps_the_marker_of_an_unfinished_setup(self):
        with self.assertRaises(SystemExit):
            self.run_setup(False, pending=True)
        self.assertTrue(self.pending.exists())

    def test_present_continues(self):
        with self.assertRaises(Reached):
            self.run_setup(True)

    def test_team_setup_does_not_need_it(self):
        with self.assertRaises(Reached):
            self.run_setup(False, '--team')


if __name__ == '__main__':
    unittest.main()
