"""The encrypted worker file, and importing it in the Remote Mode dialog."""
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
        self.password = share.new_password()
        self.path = share.save(Path(folder.name) / 'worker', WORKER, self.password)

    def test_published_aes_gcm_vector(self):
        data, tag = share._aes_gcm(bytes(32), bytes(12), bytes(16), b'')
        self.assertEqual(data.hex(), 'cea7403d4d606b6e074ec5d3baf39d18')
        self.assertEqual(tag.hex(), 'd0d1c8a799996bf0265b98b5d48ab919')

    def test_round_trip_forgives_typing(self):
        self.assertEqual(self.path.suffix, share.SUFFIX)
        for password in (self.password, f' {self.password.lower()} ', self.password.replace('-', '')):
            self.assertEqual(share.unpack(share.read(self.path), password), WORKER)

    def test_nothing_is_readable(self):
        content = self.path.read_text()
        for secret in (WORKER['address'], WORKER['key'], WORKER['name'], self.password):
            self.assertNotIn(secret, content)

    def test_wrong_password_and_changes_are_noticed(self):
        parts = share.read(self.path)
        for changed, password in ((parts, share.new_password()),
                                  *((dict(parts, **{name: bytes([parts[name][0] ^ 1]) + parts[name][1:]}), self.password)
                                    for name in parts)):
            with self.assertRaisesRegex(ValueError, 'password is wrong'):
                share.unpack(changed, password)

    def test_other_files_are_refused(self):
        value = json.loads(self.path.read_text())
        for content in (b'', b'\xff\x00', b'[]', b'{}', b'x' * (share.LIMIT + 1),
                        json.dumps(dict(value, nonce='AA==')).encode(), json.dumps(dict(value, salt=5)).encode()):
            self.path.write_bytes(content)
            with self.assertRaisesRegex(ValueError, 'not an RGB MoCap'):
                share.read(self.path)
        self.path.write_text(json.dumps(dict(value, version=2)))
        with self.assertRaisesRegex(ValueError, 'newer'):
            share.read(self.path)

    def test_dialog_imports_over_a_saved_key(self):
        saved = settings.normalize(dict(mode='remote', workers=[dict(WORKER, key='OLD-KEY-OLD-KEY', port=47168)]))
        with mock.patch.object(settings, 'load', return_value=saved), \
                mock.patch.object(window.RemoteDialog, 'test') as test, \
                mock.patch.object(QFileDialog, 'getOpenFileName', return_value=(str(self.path), '')), \
                mock.patch.object(QInputDialog, 'getText', side_effect=[('wrong', True), (self.password, True)]) as ask:
            parent = QWidget()
            self.addCleanup(parent.deleteLater)
            dialog = window.RemoteDialog(parent, mock.Mock(addresses=[]))
            dialog.import_file()
            self.assertEqual(ask.call_count, 2)
            test.assert_called_once_with()
            dialog.accept()
        self.assertEqual(settings.current_worker(dialog.result_value), WORKER)

    def test_cancel_changes_nothing(self):
        with mock.patch.object(QFileDialog, 'getOpenFileName', return_value=(str(self.path), '')), \
                mock.patch.object(QInputDialog, 'getText', return_value=('', False)), \
                mock.patch.object(QMessageBox, 'warning') as warning:
            self.assertIsNone(share_window.import_worker(None))
        warning.assert_not_called()

    def test_export_dialog_saves_the_chosen_address(self):
        dialog = share_window.ExportDialog(None, WORKER, ['192.0.2.7', '192.0.2.8'])
        self.addCleanup(dialog.deleteLater)
        dialog.address.setCurrentIndex(1)
        with mock.patch.object(QFileDialog, 'getSaveFileName', return_value=(str(self.path), '')):
            dialog.save()
        self.assertEqual(share.unpack(share.read(self.path), dialog.password.text())['address'], '192.0.2.8')


if __name__ == '__main__':
    unittest.main()
