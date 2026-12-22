"""Backend Mode without the full app: settings, queue and tray icon in one small window.

This window owns the process. Closing it, or the full app opened from it, leaves
Backend Mode running in the tray. It has no 3D view, so it needs no OpenGL.
"""
import socket
import threading
import time

from PySide6.QtCore import QTimer, Qt, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (QApplication, QCheckBox, QGroupBox, QHBoxLayout, QLabel, QMenu, QMessageBox,
                               QPushButton, QSystemTrayIcon, QVBoxLayout, QWidget)

from ..paths import ROOT
from . import settings, startup
from .queue_window import QueuePanel
from .window import BackendForm, RemoteController

NAME = 'RGB MoCap Backend'


class Log:
    def append(self, text):
        print(time.strftime('%Y-%m-%d %H:%M:%S ') + str(text), flush=True)


class BackendWindow(QWidget):
    task_added = Signal(str)
    started_again = Signal()
    busy = False  # The controller asks its window; only the full app runs own jobs.

    def __init__(self, create_app):
        super().__init__()
        self.create_app = create_app
        self.app = None
        self.quitting = self.told = self.adding = False
        self.log = Log()
        self.controller = RemoteController(self, host=self)
        self.setWindowTitle(NAME)
        layout = QVBoxLayout(self)

        box = QGroupBox('Backend Settings')
        inner = QVBoxLayout(box)
        self.form = BackendForm(self.controller, self.controller.value['backend'])
        self.form.changed.connect(self.update_apply)
        inner.addWidget(self.form)
        self.autostart = QCheckBox('Start when I sign in to Windows')
        self.autostart.setToolTip('Backend Mode starts in the tray. Windows may ask for administrator permission the first time.')
        self.autostart.setChecked(bool(self.controller.value['backend']['autostart']) and startup.task_ready())
        self.autostart.clicked.connect(self.set_autostart)
        self.task_added.connect(self.finish_autostart)
        self.apply_button = QPushButton('Apply')
        self.apply_button.clicked.connect(self.apply)
        row = QHBoxLayout()
        self.export_button = QPushButton('Export...')
        self.export_button.clicked.connect(self.export_file)
        row.addWidget(self.autostart, 1)
        row.addWidget(self.export_button)
        row.addWidget(self.apply_button)
        inner.addLayout(row)
        self.message = QLabel()
        self.message.setWordWrap(True)
        self.message.hide()
        inner.addWidget(self.message)
        layout.addWidget(box)

        box = QGroupBox('Worker Queue')
        inner = QVBoxLayout(box)
        self.queue = QueuePanel(self.controller)
        inner.addWidget(self.queue)
        layout.addWidget(box, 1)

        self.open_button = QPushButton('Open Full App')
        self.open_button.setToolTip('Open the motion workspace on this PC. Team jobs keep running.')
        self.open_button.clicked.connect(self.open_app)
        self.off_button = QPushButton('Turn Off Backend Mode')
        self.off_button.clicked.connect(self.turn_off)
        quit_button = QPushButton('Quit')
        quit_button.setToolTip('Stop Backend Mode until RGB MoCap is started again. '
                               'Close the window instead to keep it running in the tray.')
        quit_button.clicked.connect(self.quit)
        row = QHBoxLayout()
        row.addWidget(self.open_button)
        row.addWidget(self.off_button)
        row.addStretch()
        row.addWidget(quit_button)
        layout.addLayout(row)
        self.resize(580, 620)

        menu = self.menu = QMenu()
        self.state_action = menu.addAction('')
        self.state_action.setEnabled(False)
        menu.addSeparator()
        menu.addAction('Settings and Queue', self.show_window)
        menu.addAction('Open Full App', self.open_app)
        menu.addSeparator()
        menu.addAction('Quit', self.quit)
        self.tray = QSystemTrayIcon(QIcon(str(ROOT / 'assets/rgbmocap-icon.png')), self)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self.tray_clicked)
        self.tray.messageClicked.connect(self.show_window)
        self.controller.changed.connect(self.refresh)
        self.refresh()

    def start(self, visible=True):
        application = QApplication.instance()
        application.setQuitOnLastWindowClosed(False)
        application.commitDataRequest.connect(self.session_ends, Qt.ConnectionType.DirectConnection)
        application.aboutToQuit.connect(self.controller.close)
        self.started_again.connect(self.show_window)
        startup.when_started_again(self.started_again.emit)
        self.tray.show()
        self.controller.start()
        if visible:
            self.show_window()
            if self.controller.value['backend']['autostart'] is None:
                QTimer.singleShot(300, self.ask_autostart)

    def update_readiness(self):
        """The controller calls this after a change. Only the full app has jobs to enable."""

    # Window and tray ----------------------------------------------------------------

    def show_window(self):
        if self.controller.host is None:  # Backend Mode was turned off; the full app is left.
            self.raise_window(self.app)
            return
        self.form.show_addresses()
        self.raise_window(self)

    @staticmethod
    def raise_window(window):
        window.setWindowState(window.windowState() & ~Qt.WindowState.WindowMinimized)
        window.show()
        window.raise_()
        window.activateWindow()

    def tray_clicked(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.show_window()

    def keep(self, window):
        """Put a closed window into the tray. False when the app is really ending."""
        if self.quitting:
            return False
        if window is self.app and window.timer.isActive():
            window.stop_playback()
        if not QSystemTrayIcon.isSystemTrayAvailable():
            window.showMinimized()  # Without a tray the window is the only way back.
            return True
        window.hide()
        if not self.told and not self.isVisible() and (self.app is None or not self.app.isVisible()):
            self.told = True
            self.tray.showMessage('RGB MoCap is still running', 'Team PCs can use this PC. Right-click the tray icon to quit.',
                                  self.tray.icon(), 6000)
        return True

    def closeEvent(self, event):
        if self.controller.host is not None and self.keep(self):
            event.ignore()
        else:
            event.accept()

    def session_ends(self, *_):
        self.quitting = True

    def refresh(self):
        controller = self.controller
        if controller.host is not None and controller.value['mode'] != settings.BACKEND:
            self.leave()
            return
        jobs = len(controller.jobs)
        text = {'listening': 'ready', 'starting': 'starting', 'failed': 'not running'}.get(controller.state, 'off')
        if jobs:
            text = f"{jobs} job{'s' if jobs != 1 else ''}"
        self.state_action.setText('Backend: ' + text)
        self.tray.setToolTip(f'{NAME}: {text}')
        self.update_apply()

    # Settings ------------------------------------------------------------------------

    def tell(self, text=''):
        self.message.setText(text)
        self.message.setVisible(bool(text))

    def changed_values(self):
        saved = self.controller.value['backend']
        try:
            return any(saved[name] != value for name, value in self.form.value().items())
        except ValueError:
            return True

    def update_apply(self):
        failed = self.controller.state in ('failed', 'off')
        self.apply_button.setText('Start Again' if failed else 'Apply')
        changed = self.changed_values()
        self.apply_button.setEnabled(failed or changed)
        self.export_button.setEnabled(not changed)
        self.export_button.setToolTip('Press Apply first.' if changed else
                                      'Save the address and key in an encrypted file for the team PCs.')

    def save(self, mode=settings.BACKEND, **backend):
        if self.controller.window.busy and (mode != settings.BACKEND or 'port' in backend):
            self.tell('Wait for the current job in the full app to finish, or cancel it, first.')
            return False
        value = dict(self.controller.value, mode=mode, backend=dict(self.controller.value['backend'], **backend))
        try:
            return self.controller.apply(value)
        except (OSError, ValueError) as error:
            self.tell(f'Could not save settings. {error}')
            return False

    def apply(self):
        self.tell()
        try:
            value = self.form.value()
        except ValueError as error:
            self.tell(str(error))
            return
        if self.save(**value):
            self.form.key.setText(value['key'])
            self.update_apply()

    def export_file(self):
        from .server import local_addresses
        from .share_window import ExportDialog
        backend, name = self.controller.value['backend'], socket.gethostname()
        worker = dict(address=name, port=backend['port'], key=backend['key'], name=name)
        dialog = ExportDialog(self, worker, local_addresses() + [name])
        dialog.exec()
        dialog.deleteLater()

    def ask_autostart(self):
        answer = QMessageBox.question(self, NAME, 'Start Backend Mode when you sign in to Windows?\n\n'
                                      'Windows may ask for administrator permission once.')
        if answer == QMessageBox.StandardButton.Yes:
            self.set_autostart(True)
        else:
            self.save(autostart=False)

    def set_autostart(self, on):
        self.tell()
        if self.adding:
            return
        if not on or startup.task_ready():
            self.autostart.setChecked(self.save(autostart=on) and on)
            return
        self.adding = True
        self.autostart.setChecked(True)
        self.autostart.setEnabled(False)
        self.tell('Adding the login task. If Windows asks for administrator permission, choose Yes...')
        window = int(self.winId())

        def work():
            problem = startup.add_task(window)
            try:
                self.task_added.emit(problem)
            except RuntimeError:
                pass  # The app was closed first.
        threading.Thread(target=work, daemon=True).start()

    def finish_autostart(self, problem):
        self.adding = False
        self.autostart.setEnabled(True)
        self.tell()
        on = not problem and self.save(autostart=True)
        if problem:
            self.save(autostart=False)
            self.tell(problem + ' Backend Mode will not start by itself. Tick the box to try again.')
        self.autostart.setChecked(on)

    # Full app ---------------------------------------------------------------------------

    def open_app(self):
        if self.app is None:
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            try:
                self.app = self.create_app(self.controller)
            finally:
                QApplication.restoreOverrideCursor()
        self.raise_window(self.app)

    def turn_off(self):
        self.tell()
        self.save(mode=settings.OFF)

    def leave(self):
        """Backend Mode is off: go on as the ordinary app."""
        self.controller.host = None
        self.open_app()
        self.tray.hide()
        self.hide()
        QApplication.instance().setQuitOnLastWindowClosed(True)

    def quit(self):
        if self.quitting:
            return
        self.quitting = True
        # The full app asks about its own work and team jobs while it closes.
        closed = self.app.close() if self.app is not None else self.controller.confirm_close('Stop this work and quit?')
        if not closed:
            self.quitting = False
            return
        self.tray.hide()
        QApplication.quit()
