"""The worker file, and importing it in the Remote Mode dialog."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMessageBox, QWidget

from mocap.remote import settings, share, share_window, window

APP = QApplication.instance() or QApplication([])
WORKER = dict(address='192.0.2.7', port=47200, key='TEST-KEYS-ONLY-FOR-TEST', name='WORKER')


class File(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = share.save(Path(folder.name) / 'worker', WORKER)

    def test_round_trip(self):
        self.assertEqual(self.path.suffix, share.SUFFIX)
        self.assertEqual(share.read(self.path), WORKER)

    def test_other_files_are_refused(self):
        value = json.loads(self.path.read_text())
        for content in (b'', b'\xff\x00', b'[]', b'{}', b'x' * (share.LIMIT + 1),
                        json.dumps(dict(value, key='')).encode(), json.dumps(dict(value, address='a b')).encode(),
                        json.dumps(dict(value, address=5)).encode()):
            self.path.write_bytes(content)
            with self.assertRaisesRegex(ValueError, 'not an RGB MoCap'):
                share.read(self.path)
        for version, message in ((1, 'Export a new file'), (3, 'newer')):
            self.path.write_text(json.dumps(dict(value, version=version)))
            with self.assertRaisesRegex(ValueError, message):
                share.read(self.path)

    def test_dialog_imports_over_a_saved_key(self):
        saved = settings.normalize(dict(mode='remote', workers=[dict(WORKER, key='OLD-KEY-OLD-KEY', port=47168)]))
        with mock.patch.object(settings, 'load', return_value=saved), \
                mock.patch.object(window.RemoteDialog, 'test') as test, \
                mock.patch.object(QFileDialog, 'getOpenFileName', return_value=(str(self.path), '')):
            parent = QWidget()
            self.addCleanup(parent.deleteLater)
            dialog = window.RemoteDialog(parent, mock.Mock(addresses=[]))
            dialog.import_file()
            test.assert_called_once_with()
            with mock.patch.object(QFileDialog, 'getSaveFileName', return_value=(str(self.path), '')):
                dialog.export_file()
            self.assertIn(self.path.name, dialog.test_result.text())
            dialog.accept()
        self.assertEqual(settings.current_worker(dialog.result_value), WORKER)
        self.assertEqual(share.read(self.path), WORKER)

    def test_cancel_changes_nothing(self):
        with mock.patch.object(QFileDialog, 'getOpenFileName', return_value=('', '')), \
                mock.patch.object(QMessageBox, 'warning') as warning:
            self.assertIsNone(share_window.import_worker(None))
        warning.assert_not_called()

    def test_export_saves_the_chosen_address(self):
        addresses = ['192.0.2.7', '192.0.2.8']
        with mock.patch.object(QFileDialog, 'getSaveFileName', return_value=(str(self.path), '')) as ask:
            with mock.patch.object(QInputDialog, 'getItem', return_value=('192.0.2.8', False)):
                self.assertIsNone(share_window.export_worker(None, WORKER, addresses))
            ask.assert_not_called()
            with mock.patch.object(QInputDialog, 'getItem', return_value=('192.0.2.8', True)):
                self.assertEqual(share_window.export_worker(None, WORKER, addresses), self.path)
        self.assertEqual(share.read(self.path), dict(WORKER, address='192.0.2.8'))


if __name__ == '__main__':
    unittest.main()
