"""The small Backend Mode window: closing, opening the full app and its settings."""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from PySide6.QtWidgets import QApplication, QMessageBox, QSystemTrayIcon, QWidget

from mocap.remote import backend_window, settings, startup
from mocap.remote.window import RemoteController

APP = QApplication.instance() or QApplication([])


class FullApp(QWidget):
    """Stands in for the main window."""
    busy = False

    def __init__(self, controller):
        super().__init__()
        self.remote = controller.attach(self)
        self.timer = mock.Mock(isActive=lambda: False)
        self.update_readiness = mock.Mock()

    def closeEvent(self, event):
        event.setAccepted(not self.remote.keep_in_tray(self))


class BackendWindow(unittest.TestCase):
    def setUp(self):
        self.saved = settings.normalize(dict(mode='backend', backend=dict(key='A' * 20, autostart=False)))

        def save(value):
            self.saved = settings.normalize(value)
            return self.saved
        for target, name, value in (
                (settings, 'load', lambda: self.saved), (settings, 'save', save),
                (startup, 'task_ready', lambda *_: True), (startup, 'requested', False),
                (RemoteController, 'start', lambda _self: None),
                (QSystemTrayIcon, 'isSystemTrayAvailable', staticmethod(lambda: True)),
                (QApplication, 'quit', staticmethod(mock.Mock()))):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.window = backend_window.BackendWindow(FullApp)
        self.addCleanup(APP.setQuitOnLastWindowClosed, APP.quitOnLastWindowClosed())
        self.addCleanup(self.window.deleteLater)
        self.window.show()

    def test_closing_keeps_it_in_the_tray(self):
        self.assertFalse(self.window.close())
        self.assertFalse(self.window.isVisible())
        self.window.show_window()
        self.assertTrue(self.window.isVisible())

    def test_full_app_shares_the_controller_and_hides(self):
        self.window.open_app()
        self.assertIs(self.window.app.remote, self.window.controller)
        self.assertFalse(self.window.app.close())
        self.assertFalse(self.window.app.isVisible())

    def test_apply_saves_the_form_and_keeps_the_start_option(self):
        self.window.form.port.setValue(47500)
        self.window.apply()
        self.assertEqual(self.saved['backend']['port'], 47500)
        self.assertIs(self.saved['backend']['autostart'], False)

    def test_short_key_is_refused(self):
        self.window.form.key.setText('short')
        self.window.apply()
        self.assertIn('at least', self.window.message.text())
        self.assertEqual(self.saved['backend']['key'], 'A' * 20)

    def test_start_option_is_saved(self):
        self.window.set_autostart(True)
        self.assertIs(self.saved['backend']['autostart'], True)
        self.assertTrue(self.window.autostart.isChecked())
        self.window.finish_autostart('Declined.')
        self.assertIs(self.saved['backend']['autostart'], False)
        self.assertFalse(self.window.autostart.isChecked())
        self.assertIn('Declined.', self.window.message.text())

    def test_turning_it_off_leaves_the_full_app(self):
        self.window.turn_off()
        self.assertEqual(self.saved['mode'], 'off')
        self.assertTrue(self.window.app.isVisible())
        self.assertFalse(self.window.isVisible())
        self.assertTrue(self.window.app.close())

    def test_quit_asks_about_running_jobs(self):
        self.window.controller.jobs = [dict(pc='A', stage='track', running=True, percent=1, connected=True, seconds=1)]
        with mock.patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No):
            self.window.quit()
        QApplication.quit.assert_not_called()
        with mock.patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            self.window.quit()
        QApplication.quit.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
