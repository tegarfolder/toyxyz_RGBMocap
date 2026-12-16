"""Software drawing starts only where OpenGL windows are really blank."""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mocap import display_check as check


@unittest.skipUnless(sys.platform == 'win32', 'Windows only')
class NeedsSoftware(unittest.TestCase):
    def decide(self, monitor=False, remote=False, default=False, software=True, env=None):
        clean = {k: v for k, v in os.environ.items() if k not in ('QT_OPENGL', 'QT_QPA_PLATFORM')}
        with mock.patch.object(check, 'monitor_connected', return_value=monitor), \
                mock.patch.object(check, 'remote_session', return_value=remote), \
                mock.patch.object(check, 'visible', side_effect=lambda soft: software if soft else default) as self.visible, \
                mock.patch.dict(os.environ, {**clean, **(env or {})}, clear=True):
            return check.needs_software()

    def test_normal_pc_is_not_tested(self):
        self.assertFalse(self.decide(monitor=True))
        self.visible.assert_not_called()

    def test_blank_without_monitor_or_in_remote_session(self):
        self.assertTrue(self.decide())
        self.assertTrue(self.decide(monitor=True, remote=True))

    def test_working_opengl_is_kept(self):
        self.assertFalse(self.decide(default=True))

    def test_no_switch_when_software_is_not_proven(self):
        self.assertFalse(self.decide(software=False))
        self.assertFalse(self.decide(software=None))
        self.assertFalse(self.decide(default=None))

    def test_explicit_setting_wins(self):
        self.assertFalse(self.decide(env={'QT_OPENGL': 'desktop'}))
        self.assertFalse(self.decide(env={'QT_QPA_PLATFORM': 'offscreen'}))
        self.visible.assert_not_called()


if __name__ == '__main__':
    unittest.main()
