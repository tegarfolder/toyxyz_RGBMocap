"""Save a worker PC's address and key for the team, or read them from such a file."""
from pathlib import Path

from PySide6.QtWidgets import QFileDialog, QInputDialog, QMessageBox

from . import share

EXPORT, IMPORT = 'Export Remote Settings', 'Import Remote Settings'


def documents():
    folder = Path.home() / 'Documents'
    return folder if folder.is_dir() else Path.home()


def export_worker(parent, worker, addresses):
    """Ask for the address, if there is a choice, and a file. Returns the saved path, or None."""
    address = addresses[0]
    if len(addresses) > 1:
        address, accepted = QInputDialog.getItem(parent, EXPORT, 'Address that team PCs connect to:', addresses, 0, False)
        if not accepted:
            return None
    name = worker['name'] or address
    path, _ = QFileDialog.getSaveFileName(parent, EXPORT, str(documents() / f'RGB MoCap {name}{share.SUFFIX}'), share.FILTER)
    if not path:
        return None
    try:
        return share.save(path, dict(worker, address=address))
    except OSError as error:
        QMessageBox.warning(parent, EXPORT, f'Could not save the file.\n{error}')
        return None


def import_worker(parent):
    """Ask for a file. Returns the worker, or None."""
    path, _ = QFileDialog.getOpenFileName(parent, IMPORT, str(documents()), share.FILTER)
    if not path:
        return None
    try:
        return share.read(path)
    except (OSError, ValueError) as error:
        QMessageBox.warning(parent, IMPORT, str(error))
        return None
