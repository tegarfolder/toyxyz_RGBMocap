"""Save a worker PC's address and key for the team, or read them from such a file."""
from pathlib import Path

from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QInputDialog,
                               QLabel, QMessageBox, QPushButton, QVBoxLayout)

from . import settings, share

EXPORT, IMPORT = 'Export Remote Settings', 'Import Remote Settings'


def documents():
    folder = Path.home() / 'Documents'
    return folder if folder.is_dir() else Path.home()


class ExportDialog(QDialog):
    def __init__(self, parent, worker, addresses):
        super().__init__(parent)
        from .window import text_field
        self.setWindowTitle(EXPORT)
        self.worker = worker
        layout = QVBoxLayout(self)
        note = QLabel('The file has the address, port and key of the worker PC, encrypted with this password. Each team PC '
                      'needs both. Send the password separately from the file.')
        note.setWordWrap(True)
        note.setObjectName('muted')
        layout.addWidget(note)
        form = QFormLayout()
        layout.addLayout(form)
        self.address = QComboBox()
        self.address.addItems(addresses)
        self.address.setEnabled(len(addresses) > 1)
        self.address.setToolTip('The address that team PCs connect to.')
        form.addRow('Worker PC', self.address)
        self.password = text_field(share.new_password())
        self.password.setReadOnly(True)
        copy = QPushButton('Copy')
        copy.clicked.connect(lambda: QApplication.clipboard().setText(self.password.text()))
        row = QHBoxLayout()
        row.addWidget(self.password, 1)
        row.addWidget(copy)
        form.addRow('Password', row)
        self.result = QLabel()
        self.result.setWordWrap(True)
        layout.addWidget(self.result)
        save = QPushButton('Save File...')
        save.clicked.connect(self.save)
        close = QPushButton('Close')
        close.setAutoDefault(False)
        close.clicked.connect(self.accept)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(save)
        row.addWidget(close)
        layout.addLayout(row)
        self.setMinimumWidth(440)

    def save(self):
        name = self.worker['name'] or self.address.currentText()
        path, _ = QFileDialog.getSaveFileName(self, EXPORT, str(documents() / f'RGB MoCap {name}{share.SUFFIX}'), share.FILTER)
        if not path:
            return
        try:
            path = share.save(path, dict(self.worker, address=self.address.currentText()), self.password.text())
        except OSError as error:
            QMessageBox.warning(self, EXPORT, f'Could not save the file.\n{error}')
            return
        self.result.setText(f'Saved {path.name}. This password is not shown again after you close this window.')


def import_worker(parent):
    """Ask for a file and its password. Returns the worker, or None."""
    path, _ = QFileDialog.getOpenFileName(parent, IMPORT, str(documents()), share.FILTER)
    if not path:
        return None
    try:
        parts = share.read(path)
        question = 'Password from the person who made this file:'
        while True:
            password, accepted = QInputDialog.getText(parent, IMPORT, question)
            if not accepted:
                return None
            try:
                return share.unpack(parts, password)
            except ValueError as error:
                question = f'{error}\nPassword:'
    except (OSError, ValueError) as error:
        QMessageBox.warning(parent, IMPORT, str(error))
        return None
