"""Backend Mode in the background: launcher decisions, login task and one process."""
import contextlib
import io
import runpy
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from mocap.remote import settings, startup
from tools import session_lock


class Launcher(unittest.TestCase):
    """launch_source.py with every side effect replaced."""

    def launch(self, *arguments, mode='backend', autostart=True, busy=False, running=False, program='python.exe', requested=False):
        value = settings.normalize(dict(mode=mode, backend=dict(autostart=autostart)))
        app = mock.Mock()
        app.main.side_effect = lambda: setattr(startup, 'requested', requested) or 0
        lock = mock.Mock(side_effect=session_lock.AppBusy('busy')) if busy else lambda _root: contextlib.nullcontext()
        with mock.patch.object(settings, 'load', return_value=value), mock.patch.object(startup, 'start_background') as self.background, \
                mock.patch.object(startup, 'write_to_log'), mock.patch.object(startup, 'show_running', return_value=running), \
                mock.patch.object(startup, 'requested', False), mock.patch.object(session_lock, 'app_lock', lock), \
                mock.patch('tools.source_launch.configure'), mock.patch('tools.source_launch.verify'), \
                mock.patch('mocap.team_runtime.activate'), mock.patch.dict(sys.modules, app=app), \
                mock.patch.object(sys, 'executable', str(ROOT / 'runtime' / program)), \
                mock.patch.object(sys, 'argv', ['launch_source.py', *arguments]), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as ended:
                runpy.run_path(str(ROOT / 'launch_source.py'))
        self.opened = app.main.called
        return ended.exception.code

    def test_backend_leaves_the_console(self):
        self.assertEqual(self.launch(), 0)
        self.assertFalse(self.opened)
        self.background.assert_called_once_with()

    def test_other_modes_start_as_before(self):
        self.assertEqual(self.launch(mode='remote'), 0)
        self.assertTrue(self.opened)
        self.background.assert_not_called()

    def test_background_process_opens_the_window(self):
        self.launch(startup.BACKGROUND)
        self.assertTrue(self.opened)
        self.background.assert_not_called()

    def test_login_start_needs_the_mode_and_the_option(self):
        for options in (dict(mode='off'), dict(mode='remote'), dict(autostart=False), dict(autostart=None)):
            self.assertEqual(self.launch(startup.AT_LOGIN, program='pythonw.exe', **options), 0)
            self.assertFalse(self.opened)
            self.background.assert_not_called()

    def test_login_start_continues_without_a_console(self):
        self.launch(startup.AT_LOGIN, program='pythonw.exe')
        self.background.assert_called_once_with(startup.AT_LOGIN)
        self.launch(startup.AT_LOGIN)
        self.assertTrue(self.opened)

    def test_second_start_shows_the_running_window(self):
        self.assertEqual(self.launch(busy=True, running=True), 0)
        self.assertEqual(self.launch(busy=True), 'busy')

    def test_turning_the_mode_on_continues_in_the_background(self):
        self.launch(mode='off', requested=True)
        self.background.assert_called_once_with()


class Startup(unittest.TestCase):
    def test_choice_is_kept_and_unknown_until_made(self):
        choice = lambda value: settings.normalize(dict(backend=dict(autostart=value)))['backend']['autostart']
        self.assertEqual([choice(value) for value in (True, False, None, 'yes', 1)], [True, False, None, None, None])

    def test_task_has_normal_rights_and_no_time_limit(self):
        script = startup.task_script(user="PC\\O'Neil", root=Path("C:/It's here"))
        for part in ("'PC\\O''Neil'", "'C:\\It''s here'", '-RunLevel Limited', '-ExecutionTimeLimit ([TimeSpan]::Zero)', startup.AT_LOGIN):
            self.assertIn(part, script)
        self.assertNotIn('"', script)  # It is passed inside double quotes.

    def test_administrator_is_asked_only_when_needed(self):
        with mock.patch.object(startup, '_add_as_administrator', return_value='declined') as ask, \
                mock.patch.object(startup.subprocess, 'run', return_value=mock.Mock(returncode=0)) as run:
            self.assertEqual(startup.add_task(), '')
            ask.assert_not_called()
            run.return_value.returncode = 1
            self.assertEqual(startup.add_task(), 'declined')

    def test_started_again(self):
        called = threading.Event()
        with mock.patch.object(startup, '_event_name', return_value='Local\\RGBMoCap-test'):
            self.assertFalse(startup.show_running())
            startup.when_started_again(called.set)
            self.assertTrue(startup.show_running())
        self.assertTrue(called.wait(5))


if __name__ == '__main__':
    unittest.main()
