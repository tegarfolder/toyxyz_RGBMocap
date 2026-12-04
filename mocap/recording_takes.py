"""Takes in the recordings folder: names, thumbnails, Good/Bad marks and cleanup.

A take is one MP4 in the recordings folder. Marks and cached clip details live beside the clips in
takes.json, and thumbnails in a hidden .thumbs folder, so the folder stays self-contained: moving or
copying it keeps the marks. Deleting a take moves it to the Recycle Bin, never removes it outright.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from PySide6.QtCore import QFile, QProcess, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QKeySequence, QPainter, QPixmap, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QHBoxLayout, QInputDialog, QLabel,
    QListWidget, QListWidgetItem, QMenu, QMessageBox, QPushButton, QVBoxLayout)

from .paths import HOME
from .theme import set_appearance_style

RECORDINGS = HOME / 'recordings'

INDEX_FILE = 'takes.json'
THUMBS = '.thumbs'
THUMB_SIZE = QSize(160, 90)
MARKS = {'good': ('Good', '#43c463'), 'bad': ('Bad', '#e5534b')}
FILTERS = (('All takes', None), ('Good', 'good'), ('Bad', 'bad'), ('Not marked', ''))
NAME_LIMIT = 60
RESERVED = {'con', 'prn', 'aux', 'nul', *(f'com{n}' for n in range(1, 10)), *(f'lpt{n}' for n in range(1, 10))}
DURATION = re.compile(r'Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)')
VIDEO_SIZE = re.compile(r'Video:.*?\b(\d{2,5})x(\d{2,5})\b')


# Names -----------------------------------------------------------------------
def safe_name(text):
    """A take name usable as a file name on every system: letters, digits, '-' and '_'; '' when nothing is left."""
    name = re.sub(r'[^\w\-]+', '_', str(text or '').strip(), flags=re.UNICODE)
    name = re.sub(r'_+', '_', name).strip('_.')[:NAME_LIMIT].rstrip('_.')
    return f'{name}_take' if name.lower() in RESERVED else name


def _taken(folder, stem):
    return any((folder / f'{stem}{suffix}').exists() for suffix in ('.mp4', '_landscape.mp4', '.partial.mp4'))


def next_take_path(folder, name):
    """walk_casual -> walk_casual_01.mp4, then _02 and so on; an empty name falls back to date and time."""
    folder = Path(folder)
    name = safe_name(name)
    if not name:
        return folder / time.strftime('webcam_%Y%m%d_%H%M%S.mp4')
    number = 1
    while _taken(folder, f'{name}_{number:02d}'):
        number += 1
    return folder / f'{name}_{number:02d}.mp4'


def take_files(folder):
    """Finished takes, newest first. Unfinished portrait turns (.partial.mp4) are not takes."""
    folder = Path(folder)
    if not folder.is_dir():
        return []
    files = [path for path in folder.glob('*.mp4') if path.is_file() and not path.name.endswith('.partial.mp4')]
    return sorted(files, key=lambda path: path.stat().st_mtime, reverse=True)


# Index -----------------------------------------------------------------------
class TakeIndex:
    """takes.json: {"version": 1, "takes": {file name: {"mark", "duration", "width", "height", "stamp"}}}."""

    def __init__(self, folder):
        self.folder = Path(folder)
        self.path = self.folder / INDEX_FILE
        self.takes = {}
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            data = {}
        takes = data.get('takes') if isinstance(data, dict) else None
        if isinstance(takes, dict):
            self.takes = {name: entry for name, entry in takes.items() if isinstance(name, str) and isinstance(entry, dict)}

    def entry(self, path):
        return self.takes.setdefault(Path(path).name, {})

    def mark(self, path):
        value = self.takes.get(Path(path).name, {}).get('mark')
        return value if value in MARKS else ''

    def set_mark(self, path, mark):
        entry = self.entry(path)
        if mark in MARKS:
            entry['mark'] = mark
        else:
            entry.pop('mark', None)

    def details(self, path):
        """Cached duration and size, if the clip has not changed since they were read."""
        entry = self.takes.get(Path(path).name, {})
        return entry if entry.get('stamp') == stamp(path) and 'duration' in entry else None

    def set_details(self, path, duration, width, height):
        self.entry(path).update(duration=duration, width=width, height=height, stamp=stamp(path))

    def rename(self, old, new):
        entry = self.takes.pop(Path(old).name, None)
        if entry is not None:
            self.takes[Path(new).name] = entry

    def forget(self, path):
        self.takes.pop(Path(path).name, None)

    def save(self):
        present = {path.name for path in take_files(self.folder)}
        data = {'version': 1, 'takes': {name: entry for name, entry in sorted(self.takes.items()) if name in present}}
        self.folder.mkdir(parents=True, exist_ok=True)
        partial = self.path.with_name(self.path.name + '.partial')
        partial.write_text(json.dumps(data, indent=2), encoding='utf-8')
        os.replace(partial, self.path)


def stamp(path):
    try:
        status = Path(path).stat()
    except OSError:
        return None
    return [status.st_size, int(status.st_mtime)]


def set_mark(folder, path, mark):
    """Mark one take from outside the takes window (the recorder's Good / Bad buttons)."""
    index = TakeIndex(folder)
    index.set_mark(path, mark)
    index.save()


# Files -----------------------------------------------------------------------
def thumb_path(path):
    path = Path(path)
    return path.parent / THUMBS / (path.name + '.jpg')


def thumb_command(source, target):
    # Seek a little in, past the dark first frames many webcams give while the exposure settles.
    return ['-hide_banner', '-nostdin', '-y', '-ss', '0.5', '-i', str(source), '-frames:v', '1',
            '-vf', f'scale=-2:{THUMB_SIZE.height() * 2}', '-q:v', '4', str(target)]


def parse_details(text):
    """(seconds, width, height) from ffmpeg's input description; None for what it does not say."""
    duration = DURATION.search(text)
    size = VIDEO_SIZE.search(text)
    seconds = int(duration[1]) * 3600 + int(duration[2]) * 60 + float(duration[3]) if duration else None
    return seconds, (int(size[1]) if size else None), (int(size[2]) if size else None)


def hide_folder(folder):
    if os.name == 'nt':
        import ctypes
        FILE_ATTRIBUTE_HIDDEN = 0x2
        ctypes.windll.kernel32.SetFileAttributesW(str(folder), FILE_ATTRIBUTE_HIDDEN)


def projects_using(path):
    """Names of saved projects made from this clip; renaming or deleting it leaves them without their video."""
    from .paths import PROJECTS
    target = os.path.normcase(str(Path(path).resolve()))
    names = []
    for project in list(PROJECTS.glob('*/project.json')) + list(PROJECTS.glob('*/*/project.json')):
        try:
            source = json.loads(project.read_text(encoding='utf-8')).get('source') or {}
        except (OSError, ValueError, AttributeError):
            continue
        location = source.get('path') if isinstance(source, dict) else None
        if isinstance(location, str) and os.path.normcase(os.path.abspath(location)) == target:
            names.append(project.parent.name)
    return sorted(set(names))


def move_to_trash(path):
    """Recycle Bin, so a take deleted by mistake can be restored. Raises OSError when it cannot."""
    if not QFile.moveToTrash(str(path)):
        raise OSError(f'{Path(path).name} could not be moved to the Recycle Bin. It may be open in another app.')
    thumb = thumb_path(path)
    if thumb.exists():
        try:
            thumb.unlink()  # a cache file, made again if the take comes back
        except OSError:
            pass


def clock(seconds):
    seconds = int(round(seconds or 0))
    return f'{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}' if seconds >= 3600 else f'{seconds // 60:02d}:{seconds % 60:02d}'


# Window ----------------------------------------------------------------------
class TakesDialog(QDialog):
    """Browse, mark, rename and clean up the takes in the recordings folder."""

    take_chosen = Signal(Path)

    def __init__(self, folder, parent=None, current=None, in_use=None):
        super().__init__(parent)
        self.folder = Path(folder)
        self.chosen = None
        self.in_use = Path(in_use).resolve() if in_use else None
        self.index = TakeIndex(self.folder)
        self._queue = []
        self._process = None
        self._job = None
        self.setWindowTitle('Recording Takes')
        self.resize(760, 620)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)
        top = QHBoxLayout()
        self.filter = QComboBox()
        for label, value in FILTERS:
            self.filter.addItem(label, value)
        self.filter.setToolTip('Show every take, or only takes marked Good, Bad or not marked yet.')
        self.filter.currentIndexChanged.connect(self._apply_filter)
        top.addWidget(QLabel('Show'))
        top.addWidget(self.filter)
        self.count = QLabel()
        self.count.setObjectName('muted')
        top.addWidget(self.count, 1)
        self.folder_button = QPushButton('Open Folder')
        self.folder_button.setToolTip('Show the recordings folder in File Explorer.')
        self.folder_button.clicked.connect(self.show_in_folder)
        top.addWidget(self.folder_button)
        layout.addLayout(top)

        self.list = QListWidget()
        self.list.setIconSize(THUMB_SIZE)
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.list.setUniformItemSizes(True)
        self.list.setSpacing(2)
        self.list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._menu)
        self.list.itemSelectionChanged.connect(self._update_buttons)
        self.list.itemDoubleClicked.connect(lambda *_: self.use_take())
        layout.addWidget(self.list, 1)
        self.empty = QLabel('No takes yet. Record from the webcam and they appear here.')
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setObjectName('muted')
        layout.addWidget(self.empty)

        marks = QHBoxLayout()
        self.good_button = QPushButton('Good  (G)')
        self.good_button.setToolTip('Mark the selected takes as good.')
        self.good_button.clicked.connect(lambda: self.mark('good'))
        self.bad_button = QPushButton('Bad  (B)')
        self.bad_button.setToolTip('Mark the selected takes as bad, to delete them later with Delete Bad Takes.')
        self.bad_button.clicked.connect(lambda: self.mark('bad'))
        self.clear_button = QPushButton('Clear Mark')
        self.clear_button.setToolTip('Remove the Good or Bad mark from the selected takes.')
        self.clear_button.clicked.connect(lambda: self.mark(''))
        self.rename_button = QPushButton('Rename...  (F2)')
        self.rename_button.clicked.connect(self.rename)
        self.delete_button = QPushButton('Delete...')
        self.delete_button.setToolTip('Move the selected takes to the Recycle Bin.')
        self.delete_button.clicked.connect(lambda: self.delete(self._selected()))
        self.delete_bad_button = QPushButton('Delete Bad Takes...')
        self.delete_bad_button.setToolTip('Move every take marked Bad to the Recycle Bin.')
        self.delete_bad_button.clicked.connect(self.delete_bad)
        for button in (self.good_button, self.bad_button, self.clear_button, self.rename_button):
            marks.addWidget(button)
        marks.addStretch(1)
        marks.addWidget(self.delete_button)
        marks.addWidget(self.delete_bad_button)
        layout.addLayout(marks)

        buttons = QHBoxLayout()
        self.status = QLabel()
        self.status.setWordWrap(True)
        buttons.addWidget(self.status, 1)
        self.use_button = QPushButton('Use Take')
        self.use_button.setDefault(True)
        self.use_button.setToolTip('Open the selected take in the workspace, like File > Open Video.')
        self.use_button.clicked.connect(self.use_take)
        close_button = QPushButton('Close')
        close_button.clicked.connect(self.reject)
        buttons.addWidget(self.use_button)
        buttons.addWidget(close_button)
        layout.addLayout(buttons)

        for key, action in (('G', lambda: self.mark('good')), ('B', lambda: self.mark('bad')),
                            ('F2', self.rename), (QKeySequence.StandardKey.Delete, lambda: self.delete(self._selected()))):
            QShortcut(QKeySequence(key), self.list, action, context=Qt.ShortcutContext.WidgetShortcut)

        self.reload(select=current)

    # Listing ---------------------------------------------------------------
    def reload(self, select=None):
        selected = {Path(select).name} if select else {item.data(Qt.ItemDataRole.UserRole).name for item in self.list.selectedItems()}
        self.list.clear()
        self._queue.clear()
        for path in take_files(self.folder):
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, path)
            self.list.addItem(item)
            self._describe(item)
            if not self.index.details(path) or not self._fresh_thumb(path):
                self._queue.append(item)
            if path.name in selected:
                item.setSelected(True)
                self.list.scrollToItem(item)
        if not self.list.selectedItems() and self.list.count():
            self.list.setCurrentRow(0)
        self._apply_filter()
        self._next_thumb()

    @staticmethod
    def _fresh_thumb(path):
        thumb = thumb_path(path)
        try:
            return thumb.stat().st_mtime >= path.stat().st_mtime
        except OSError:
            return False

    def _describe(self, item):
        path = item.data(Qt.ItemDataRole.UserRole)
        details = self.index.details(path) or {}
        mark = self.index.mark(path)
        parts = []
        if details.get('duration') is not None:
            parts.append(clock(details['duration']))
        if details.get('width') and details.get('height'):
            parts.append(f"{details['width']} × {details['height']}")
        try:
            parts.append(time.strftime('%d %b %Y %H:%M', time.localtime(path.stat().st_mtime)))
        except OSError:
            pass
        if mark:
            parts.append(MARKS[mark][0])
        item.setText(f'{path.stem}\n' + '  ·  '.join(parts))
        item.setToolTip(str(path))
        font = item.font()
        font.setBold(self.in_use is not None and path.resolve() == self.in_use)
        item.setFont(font)
        item.setIcon(QIcon(self._icon(path, mark)))

    def _icon(self, path, mark):
        canvas = QPixmap(THUMB_SIZE)
        canvas.fill(QColor('#1b1b1b'))
        painter = QPainter(canvas)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        picture = QPixmap(str(thumb_path(path))) if self._fresh_thumb(path) else QPixmap()
        if not picture.isNull():
            picture = picture.scaled(THUMB_SIZE, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            painter.drawPixmap((THUMB_SIZE.width() - picture.width()) // 2, (THUMB_SIZE.height() - picture.height()) // 2, picture)
        else:
            painter.setPen(QColor('#707070'))
            painter.drawText(canvas.rect(), Qt.AlignmentFlag.AlignCenter, '…')
        if mark:
            label, colour = MARKS[mark]
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(colour))
            painter.drawRect(0, 0, 5, THUMB_SIZE.height())
            font = QFont(painter.font())
            font.setBold(True)
            font.setPixelSize(12)
            painter.setFont(font)
            badge = painter.fontMetrics().horizontalAdvance(label) + 12
            painter.drawRoundedRect(THUMB_SIZE.width() - badge - 4, 4, badge, 18, 3, 3)
            painter.setPen(QColor('white'))
            painter.drawText(THUMB_SIZE.width() - badge - 4, 4, badge, 18, Qt.AlignmentFlag.AlignCenter, label)
        painter.end()
        return canvas

    def _apply_filter(self, *_):
        wanted = self.filter.currentData()
        shown = 0
        for row in range(self.list.count()):
            item = self.list.item(row)
            visible = wanted is None or self.index.mark(item.data(Qt.ItemDataRole.UserRole)) == wanted
            item.setHidden(not visible)
            if not visible:
                item.setSelected(False)
            shown += visible
        total = self.list.count()
        bad = sum(self.index.mark(self.list.item(row).data(Qt.ItemDataRole.UserRole)) == 'bad' for row in range(total))
        self.count.setText(f'{total} take{"s" * (total != 1)}' + (f', showing {shown}' if shown != total else ''))
        self.empty.setVisible(total == 0)
        self.list.setVisible(total > 0)
        self.delete_bad_button.setEnabled(bad > 0)
        self._update_buttons()

    def _selected(self):
        return [item.data(Qt.ItemDataRole.UserRole) for item in self.list.selectedItems() if not item.isHidden()]

    def _update_buttons(self):
        count = len(self._selected())
        for button in (self.good_button, self.bad_button, self.clear_button, self.delete_button):
            button.setEnabled(count > 0)
        self.rename_button.setEnabled(count == 1)
        self.use_button.setEnabled(count == 1)

    # Thumbnails ------------------------------------------------------------
    def _next_thumb(self):
        if self._process is not None:
            return
        while self._queue:
            item = self._queue.pop(0)
            try:
                path = item.data(Qt.ItemDataRole.UserRole)
            except RuntimeError:  # the item went away with a reload
                continue
            from .video import executable
            try:
                program = executable('ffmpeg')
                thumb_path(path).parent.mkdir(parents=True, exist_ok=True)
                hide_folder(thumb_path(path).parent)
            except (RuntimeError, OSError):
                self._queue.clear()
                return
            process = QProcess(self)
            process.setProgram(program)
            process.setArguments(thumb_command(path, thumb_path(path)))
            process.finished.connect(lambda *_: self._thumb_done())
            process.errorOccurred.connect(lambda error: error == QProcess.ProcessError.FailedToStart and self._thumb_done())
            self._process, self._job = process, (item, path)
            process.start()
            return

    def _thumb_done(self):
        if self._process is None:
            return
        process, (item, path) = self._process, self._job
        self._process = self._job = None
        text = bytes(process.readAllStandardError()).decode('utf-8', 'replace')
        process.deleteLater()
        seconds, width, height = parse_details(text)
        if seconds is not None:
            self.index.set_details(path, seconds, width, height)
            self._save()
        try:
            self._describe(item)
        except RuntimeError:
            pass
        self._next_thumb()

    # Actions ---------------------------------------------------------------
    def _save(self):
        try:
            self.index.save()
        except OSError as error:
            self._set_status(f'Could not save marks: {error}', error=True)
            return False
        return True

    def _set_status(self, text, error=False):
        self.status.setText(text)
        set_appearance_style(self.status, 'color: #f2b899;' if error else '')

    def mark(self, mark):
        paths = self._selected()
        if not paths:
            return
        for path in paths:
            self.index.set_mark(path, mark)
        if self._save():
            for item in self.list.selectedItems():
                self._describe(item)
            label = MARKS[mark][0] if mark else 'not marked'
            self._set_status(f'{len(paths)} take{"s" * (len(paths) != 1)} marked {label}.' if mark
                             else f'Cleared the mark on {len(paths)} take{"s" * (len(paths) != 1)}.')
        self._apply_filter()

    def _busy_with(self, path):
        if self._job and self._job[1] == path and self._process is not None:
            self._process.kill()
            self._process.waitForFinished(2000)

    def _in_use_message(self, paths):
        lines = []
        if self.in_use is not None and any(Path(path).resolve() == self.in_use for path in paths):
            lines.append('One of these takes is open in the workspace.')
        used = sorted({name for path in paths for name in projects_using(path)})
        if used:
            shown = ', '.join(used[:4]) + (f' and {len(used) - 4} more' if len(used) > 4 else '')
            lines.append(f'Saved projects made from it will no longer find their video: {shown}.')
        return '\n\n'.join(lines)

    def rename(self):
        paths = self._selected()
        if len(paths) != 1:
            return
        path = paths[0]
        text, accepted = QInputDialog.getText(self, 'Rename Take', 'New name:', text=path.stem)
        if not accepted or text.strip() == path.stem:
            return
        name = safe_name(text)
        if not name:
            self._set_status('Type a name with at least one letter or digit.', error=True)
            return
        target = path.with_name(name + path.suffix)
        if target.exists() and target.resolve() != path.resolve():
            self._set_status(f'A take named {target.name} already exists.', error=True)
            return
        warning = self._in_use_message([path])
        if warning and QMessageBox.question(self, 'Rename Take', f'{warning}\n\nRename it anyway?') != QMessageBox.StandardButton.Yes:
            return
        self._busy_with(path)
        try:
            path.rename(target)
            if thumb_path(path).exists():
                thumb_path(path).replace(thumb_path(target))
        except OSError as error:
            self._set_status(f'Could not rename {path.name}: {error.strerror or error}', error=True)
            return
        self.index.rename(path, target)
        self._save()
        if self.in_use is not None and path.resolve() == self.in_use:
            self.in_use = target.resolve()
        self._set_status(f'Renamed to {target.name}.')
        self.reload(select=target)

    def delete(self, paths):
        if not paths:
            return
        names = '\n'.join(f'  {path.name}' for path in paths[:8]) + (f'\n  and {len(paths) - 8} more' if len(paths) > 8 else '')
        warning = self._in_use_message(paths)
        question = (f'Move {len(paths)} take{"s" * (len(paths) != 1)} to the Recycle Bin?\n\n{names}'
                    + (f'\n\n{warning}' if warning else '') + '\n\nYou can restore them from the Recycle Bin.')
        if QMessageBox.question(self, 'Delete Takes', question) != QMessageBox.StandardButton.Yes:
            return
        failed = []
        for path in paths:
            self._busy_with(path)
            try:
                move_to_trash(path)
            except OSError as error:
                failed.append(str(error))
            else:
                self.index.forget(path)
        self._save()
        moved = len(paths) - len(failed)
        self._set_status(failed[0] if failed else f'Moved {moved} take{"s" * (moved != 1)} to the Recycle Bin.', error=bool(failed))
        self.reload()

    def delete_bad(self):
        bad = [path for path in take_files(self.folder) if self.index.mark(path) == 'bad']
        self.delete(bad)

    def show_in_folder(self):
        from .explorer_window import show_folder
        paths = self._selected()
        self.folder.mkdir(parents=True, exist_ok=True)
        show_folder(self.folder, self, select=paths[0] if len(paths) == 1 else None)

    def use_take(self):
        paths = self._selected()
        if len(paths) != 1 or not paths[0].is_file():
            return
        self.chosen = paths[0]
        self.accept()

    def _menu(self, position):
        if not self._selected():
            return
        menu = QMenu(self)
        single = len(self._selected()) == 1
        if single:
            menu.addAction('Use Take', self.use_take)
        menu.addAction('Mark Good', lambda: self.mark('good'))
        menu.addAction('Mark Bad', lambda: self.mark('bad'))
        menu.addAction('Clear Mark', lambda: self.mark(''))
        menu.addSeparator()
        if single:
            menu.addAction('Rename...', self.rename)
        menu.addAction('Show in Folder', self.show_in_folder)
        menu.addAction('Delete...', lambda: self.delete(self._selected()))
        menu.exec(self.list.viewport().mapToGlobal(position))

    def done(self, result):
        self._queue.clear()
        if self._process is not None:
            process, self._process, self._job = self._process, None, None
            process.kill()
            process.waitForFinished(2000)
        super().done(result)


def choose_take(parent=None, folder=None, current=None, in_use=None):
    """Show the takes window; return the take picked with Use Take, or None."""
    dialog = TakesDialog(folder or RECORDINGS, parent, current=current, in_use=in_use)
    try:
        return dialog.chosen if dialog.exec() == QDialog.DialogCode.Accepted else None
    finally:
        dialog.deleteLater()
