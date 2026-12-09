"""The worker PC's queue, seen from any PC that may use it."""
import socket
import threading

from PySide6.QtCore import QTimer, Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QHBoxLayout, QHeaderView, QLabel, QPushButton,
                               QTableWidget, QTableWidgetItem, QVBoxLayout)

from ..theme import set_appearance_style
from . import settings

INTERVAL = 2000
COLUMNS = ('PC', 'Step', 'Status', 'Time')


def duration(seconds):
    if seconds < 60:
        return f'{seconds} s'
    return f'{seconds // 60} min' if seconds < 3600 else f'{seconds // 3600} h {seconds % 3600 // 60} min'


def status_text(job, position):
    if job['running']:
        text = 'Running' + (f" {job['percent']}%" if job['percent'] is not None else '')
    else:
        text = f'Waiting, {position} ahead'
    return text if job['connected'] else text + ', connection lost'


def size_text(size):
    return f'{size / 1024 ** 3:.1f} GB' if size >= 1024 ** 3 else f'{size / 1024 ** 2:.0f} MB'


class QueueWindow(QDialog):
    received = Signal(int, object)

    def __init__(self, parent, controller):
        super().__init__(parent)
        self.setWindowTitle('Worker Queue')
        self.controller = controller
        self.lock = threading.Lock()
        self.client, self.number, self.pending = None, 0, False
        layout = QVBoxLayout(self)
        self.place = QLabel()
        self.place.setWordWrap(True)
        layout.addWidget(self.place)
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.verticalHeader().hide()
        self.table.setShowGrid(False)
        set_appearance_style(self.table, 'QTableWidget::item { padding:0 10px; } QHeaderView::section { padding:6px 10px; }')
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        header = self.table.horizontalHeader()
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        for column in range(len(COLUMNS)):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch if column == 1
                                        else QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.table, 1)
        self.copies = QLabel()
        self.copies.setObjectName('muted')
        self.copies.setWordWrap(True)
        self.clear = QPushButton('Clear Copies')
        self.clear.setToolTip('Remove the temporary project copies on this PC now. Team PCs keep their projects '
                              'and send them again when needed. Copies used in the last 10 minutes stay.')
        self.clear.clicked.connect(lambda: self.request(clean=True))
        row = QHBoxLayout()
        row.addWidget(self.copies, 1)
        row.addWidget(self.clear)
        layout.addLayout(row)
        self.change = QPushButton('Settings...')
        self.change.clicked.connect(controller.open_settings)
        close = QPushButton('Close')
        close.clicked.connect(self.close)
        row = QHBoxLayout()
        row.addWidget(self.change)
        row.addStretch()
        row.addWidget(close)
        layout.addLayout(row)
        self.resize(560, 320)
        self.received.connect(self.show_answer)
        self.timer = QTimer(self)
        self.timer.setInterval(INTERVAL)
        self.timer.timeout.connect(self.request)
        controller.changed.connect(self.mode_changed)

    def target(self):
        value = self.controller.value
        if value['mode'] == settings.BACKEND:
            return dict(value['backend'], address='127.0.0.1')
        return settings.current_worker(value) if value['mode'] == settings.REMOTE else None

    def showEvent(self, event):
        super().showEvent(event)
        self.target_changed()
        self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        self.number += 1
        super().hideEvent(event)

    def target_changed(self):
        self.shown = self.target()
        self.number, self.pending = self.number + 1, False
        with self.lock:
            self.client = None
        backend = self.controller.value['mode'] == settings.BACKEND
        self.copies.setVisible(backend)
        self.clear.setVisible(backend)
        self.copies.clear()
        self.place.setText('Connecting...')
        self.fill([])
        self.request()

    def mode_changed(self):
        if self.isVisible() and self.target() != self.shown:
            self.target_changed()

    def request(self, clean=False):
        """Ask in the background; the window never waits for the network."""
        target = self.target()
        if target is None:
            self.place.setText('Choose Remote Mode or Backend Mode in Settings.')
            return
        if self.pending:
            if clean:
                QTimer.singleShot(200, lambda: self.request(clean=True) if self.isVisible() else None)
            return
        self.pending, number = True, self.number

        def work():
            from .protocol import RemoteError
            from .relay import connect
            try:
                with self.lock:
                    client = self.client
                client = client or connect(target, timeout=8)
                if clean:
                    client.call('/clean', {})
                answer = client.call('/queue', {})
            except (RemoteError, OSError, ValueError, KeyError) as error:
                client, answer = None, str(error)
            with self.lock:
                if number == self.number:
                    self.client = client
            try:
                self.received.emit(number, answer)
            except RuntimeError:
                pass  # The app was closed first.
        threading.Thread(target=work, daemon=True).start()

    def show_answer(self, number, answer):
        if number != self.number:
            return
        self.pending = False
        busy = self.controller.window.busy
        self.change.setEnabled(not busy)
        self.change.setToolTip('Wait for the current job to finish, or cancel it, before changing the mode.' if busy else '')
        if isinstance(answer, str):
            starting = self.controller.state == 'starting' and self.controller.value['mode'] == settings.BACKEND
            self.place.setText('Backend Mode is starting...' if starting else answer)
            self.fill([])
            return
        count = len(answer['jobs'])
        jobs = f"{count} job{'s' if count != 1 else ''} in the queue" if count else 'ready, no jobs'
        self.place.setText(f"Worker PC {answer['name']}: {jobs}.")
        self.fill(answer['jobs'])
        stored, days = answer['copies'], self.controller.value['backend']['keep_days']
        self.copies.setText(f"Project copies on this PC: {stored['projects']} ({size_text(stored['size'])}). "
                            f"Removed after {days} day{'s' if days != 1 else ''} without use.")
        self.clear.setEnabled(stored['projects'] > 0)

    def fill(self, jobs):
        from ..gui import STAGES
        backend = self.controller.value['mode'] == settings.BACKEND
        self.table.setRowCount(len(jobs))
        for row, job in enumerate(jobs):
            mine = job['pc'] == ('This PC' if backend else socket.gethostname())
            pc = 'This PC' if mine else 'Worker PC' if job['pc'] == 'This PC' else job['pc']
            stage = STAGES.get(job['stage'], job['stage']) if job['stage'] else 'Own work'
            for column, text in enumerate((pc, stage, status_text(job, row), duration(job['seconds']))):
                item = QTableWidgetItem(text)
                if mine:
                    font = item.font()
                    font.setBold(True)
                    item.setFont(font)
                self.table.setItem(row, column, item)
