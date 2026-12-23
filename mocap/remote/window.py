"""Remote and Backend Mode in the main window: settings, status and job routing."""
import json
import secrets
import socket
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, Qt, Signal
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
                               QLabel, QLineEdit, QMessageBox, QPushButton, QSpinBox, QVBoxLayout, QWidget)

from ..paths import ROOT, worker_command
from ..team_runtime import is_team
from . import settings, startup

TITLE = 'Remote and Backend Mode'
# Work that is light or waits for the user; it never queues behind team jobs.
UNQUEUED = {'prepare', 'save_fbx', 'copy_bvh', 'save_blend', 'save_blend_scene', 'save_project', 'diagnose',
            'download', 'import_model', 'stream_reference', 'object_fbx'}


NOTES = {
    settings.OFF: 'Everything is processed on this PC.',
    settings.REMOTE: 'ExMR runs on a worker PC and the result comes back here. This PC needs no AI models for it. '
                     'Other motion models still run here.',
    settings.BACKEND: 'Team PCs can use this PC for ExMR, one job at a time. A small window replaces this one, '
                      'and closing it keeps Backend Mode in the tray. This PC stays awake while the mode is on.',
}
TEAM_NOTE = ('This PC has the team setup. ExMR runs on the worker PC and the result comes back here. Import the '
             'settings file from the worker PC, or enter its address and key.')
FIELD = 'background:#454545; border:1px solid #242424; border-radius:3px; padding:3px 5px; min-height:20px;'


def text_field(text=''):
    from ..theme import set_appearance_style
    field = QLineEdit(text)
    set_appearance_style(field, FIELD)
    return field


def port_box(value):
    box = QSpinBox()
    box.setRange(1024, 65535)
    box.setValue(value)
    return box


def boot(*arguments):
    return [sys.executable, '-I', '-X', 'utf8', '-B', str(ROOT / 'remote_boot.py'), *map(str, arguments)]


class RemoteController(QObject):
    changed = Signal()

    def __init__(self, window, host=None):
        super().__init__(window)
        self.window = window
        self.host = host  # The Backend Mode window that owns this process, if any.
        self.value = settings.load()
        self.process = None
        self.state, self.message, self.addresses, self.jobs = 'off', '', [], []
        self.job, self.cancelling, self.queue_window = None, None, None
        self.button = QPushButton()
        self.button.setFlat(True)
        self.button.clicked.connect(self.open_queue)
        self.changed.connect(self.refresh)
        self.refresh()

    def attach(self, window):
        """Serve the full app too, without restarting the backend process."""
        self.window = window
        return self

    def front(self):
        """The window that questions belong to."""
        return self.window if self.host is None or self.window.isVisible() else self.host

    def keep_in_tray(self, window):
        """Closing the full app hides it while Backend Mode owns this process."""
        return self.host is not None and self.host.keep(window)

    # Job routing --------------------------------------------------------------

    @property
    def remote(self):
        return self.value['mode'] == settings.REMOTE

    def uses_worker(self, tool, stage):
        return settings.uses_worker(tool, stage, self.value)

    def worker_label(self):
        worker = settings.current_worker(self.value)
        if worker is None:
            return ''
        return f"{worker['name']} ({worker['address']})" if worker['name'] else worker['address']

    def command(self, stage, arguments):
        """Return the process to start, and whether another PC does the work."""
        self.job = None
        if self.remote and stage in settings.WORKER_STAGES:
            from ..motion_tools import require_supported_project
            project = Path(arguments[arguments.index('--project') + 1])
            if self.uses_worker(require_supported_project(project).key, stage):
                self.job = (settings.current_worker(self.value), secrets.token_hex(16))
                return boot('relay', self.job[1], stage, *arguments), True
        command = worker_command(stage, *arguments)
        if self.state == 'listening' and stage not in UNQUEUED:
            return boot('hold', *command), False
        return command, False

    def cancel_job(self):
        """Tell the worker PC too: it keeps a job running while a connection is lost."""
        if self.job is None or self.job[0] is None:
            return
        job, self.job = self.job, None

        def work():
            from .protocol import RemoteError
            from .relay import cancel
            try:
                cancel(*job)
            except (RemoteError, OSError, ValueError, KeyError):
                pass  # Unreachable. The worker PC stops the job by itself later.
        self.cancelling = threading.Thread(target=work, daemon=True)
        self.cancelling.start()

    # Backend process ------------------------------------------------------------

    def start(self):
        if is_team() and settings.current_worker(self.value) is None:
            QTimer.singleShot(0, self.open_settings)  # The first start on a team PC.
        if self.value['mode'] != settings.BACKEND or self.process is not None:
            return
        self.state, self.message, self.jobs = 'starting', '', []
        self._buffer = b''
        process = self.process = QProcess(self)
        process.setWorkingDirectory(str(ROOT))
        environment = QProcessEnvironment.systemEnvironment()
        environment.insert('PYTHONUNBUFFERED', '1')
        process.setProcessEnvironment(environment)
        process.readyReadStandardOutput.connect(self.read)
        process.readyReadStandardError.connect(
            lambda: self.log(bytes(process.readAllStandardError()).decode('utf-8', 'replace').strip()))
        process.finished.connect(lambda *_: self.ended(process))
        process.errorOccurred.connect(lambda _error: self.ended(process) if process.state() == QProcess.NotRunning else None)
        command = boot('serve')
        process.start(command[0], command[1:])
        self.changed.emit()

    def close(self):
        if self.queue_window is not None:
            self.queue_window.close()
        if self.cancelling is not None:
            self.cancelling.join(3)
        if self.host is None and self.value['mode'] == settings.BACKEND:
            startup.requested = True
        self.stop()

    def stop(self):
        process, self.process = self.process, None
        self.state, self.message, self.jobs = 'off', '', []
        if process is not None:
            # The server ends its jobs and itself when this pipe closes.
            process.closeWriteChannel()
            if not process.waitForFinished(8000):
                process.kill()
                process.waitForFinished(1000)
            process.deleteLater()
        self.changed.emit()

    def log(self, text):
        if text:
            self.window.log.append(text)

    def read(self):
        process = self.process
        if process is None:
            return
        self._buffer += bytes(process.readAllStandardOutput())
        *lines, self._buffer = self._buffer.split(b'\n')
        for line in lines:
            line = line.decode('utf-8', 'replace').strip()
            try:
                event = json.loads(line[len('@@MOCAP@@'):]) if line.startswith('@@MOCAP@@') else None
            except ValueError:
                event = None
            if event is None:
                self.log(line)
                continue
            state = event.get('state')
            if state == 'listening':
                self.state, self.addresses = 'listening', event['addresses']
                self.log(f"Backend Mode is on. Team PCs can connect to {' or '.join(self.addresses) or event['name']}, port {event['port']}.")
            elif state == 'failed':
                self.state, self.message = 'failed', event['message']
                self.log(self.message)
            elif state == 'queue':
                self.jobs = event['jobs']
            elif state == 'started':
                self.log(f"Backend Mode: {self.describe(event)} requested.")
            elif state == 'ended':
                self.log(f"Backend Mode: {self.describe(event)} {event['result']} after {event['seconds']} s.")
        self.changed.emit()

    def ended(self, process):
        if process is not self.process:
            return
        self.read()
        self.process = None
        process.deleteLater()
        if self.state != 'failed':
            self.state, self.message = 'failed', 'Backend Mode stopped. ' + ('Press Start Again.' if self.host else
                                                                             'Open its settings and press OK to start it again.')
            self.log(self.message)
        self.jobs = []
        self.changed.emit()

    def team_jobs(self):
        return [job for job in self.jobs if job['pc'] != 'This PC']

    @staticmethod
    def describe(job):
        from ..stage_names import STAGES
        return job['pc'] + (': ' + STAGES.get(job['stage'], job['stage']) if job['stage'] else '')

    def confirm_close(self, question='Close RGB MoCap and stop this work?'):
        """Ask before closing or changing the mode ends work for other people."""
        jobs = self.team_jobs()
        if not jobs:
            return True
        answer = QMessageBox.question(self.front(), 'Backend Mode', 'Team PCs are using this PC:\n\n' + '\n'.join(map(self.describe, jobs[:8]))
                                      + '\n\n' + question)
        return answer == QMessageBox.Yes

    # Settings ---------------------------------------------------------------------

    def refresh(self):
        mode = self.value['mode']
        self.button.setVisible(mode != settings.OFF)
        if mode == settings.REMOTE:
            self.button.setText('Remote: ' + (self.worker_label() or 'choose a worker PC'))
            self.button.setToolTip('ExMR runs on this worker PC. Click to see its queue.')
        elif mode == settings.BACKEND:
            text = {'listening': 'ready', 'starting': 'starting', 'failed': 'not running'}.get(self.state, 'off')
            jobs = len(self.jobs)
            self.button.setText('Backend: ' + (f"{jobs} job{'s' if jobs != 1 else ''}" if jobs else text))
            self.button.setToolTip('\n'.join(map(self.describe, self.jobs)) or self.message
                                   or 'Team PCs can use this PC for ExMR. Click to see the queue.')

    def apply(self, value):
        access = lambda item: (item['mode'], item['backend']['port'], item['backend']['key'])
        restart = self.process is not None and access(settings.normalize(value)) != access(self.value)
        if restart and not self.confirm_close('Change the mode and stop this work?'):
            return False
        new = self.value['mode'] != settings.BACKEND
        self.value = settings.save(value)
        if new and self.host is None and self.value['mode'] == settings.BACKEND and self.window.close():
            QApplication.quit()  # launch_source.py continues with the small window.
            return True
        if restart:
            self.stop()
        self.start()
        self.changed.emit()
        self.window.update_readiness()
        return True

    def open_queue(self):
        if self.host is not None:
            self.host.show_window()
            return
        from .queue_window import QueueWindow
        if self.queue_window is None:
            self.queue_window = QueueWindow(self.window, self)
        self.queue_window.show()
        self.queue_window.raise_()
        self.queue_window.activateWindow()

    def open_settings(self):
        if self.host is not None:
            self.host.show_window()
            return
        if self.window.busy:
            self.window.status.setText('Wait for the current job to finish, or cancel it, before changing the mode.')
            return
        dialog = RemoteDialog(self.window, self)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                self.apply(dialog.result_value)
        except (OSError, ValueError) as error:
            QMessageBox.warning(self.window, TITLE, f'Could not save settings.\n{error}')
        finally:
            dialog.deleteLater()


class BackendForm(QWidget):
    """Address, key and limits of this worker PC."""
    changed = Signal()

    def __init__(self, controller, value):
        super().__init__()
        self.controller = controller
        form = QFormLayout(self)
        form.setContentsMargins(0, 6, 0, 8)
        self.place = QLabel()
        self.place.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.place.setToolTip('Enter one of these on each team PC.')
        self.show_addresses()
        form.addRow('This PC', self.place)
        self.key = text_field(value['key'] or settings.new_key())
        self.key.setToolTip('Enter the same key on each team PC. To replace a worker PC, enter its key here '
                            'and team PCs only need the new address.')
        copy = QPushButton('Copy')
        copy.clicked.connect(lambda: QApplication.clipboard().setText(settings.clean_key(self.key.text())))
        renew = QPushButton('New Key')
        renew.setToolTip('Team PCs must enter the new key before they can connect again.')
        renew.clicked.connect(lambda: self.key.setText(settings.new_key()))
        row = QHBoxLayout()
        row.addWidget(self.key, 1)
        row.addWidget(copy)
        row.addWidget(renew)
        form.addRow('Key', row)
        self.port = port_box(value['port'])
        form.addRow('Port', self.port)
        self.keep_days = QSpinBox()
        self.keep_days.setRange(1, 365)
        self.keep_days.setSuffix(' days')
        self.keep_days.setValue(value['keep_days'])
        self.keep_days.setToolTip('Remove temporary project copies on this PC after this time without use. '
                                  'Team PCs keep their projects. When this drive is nearly full, the oldest copies go earlier.')
        form.addRow('Keep copies for', self.keep_days)
        note = QLabel('If Windows Firewall asks, allow Python on private networks. Share the key only with your team: '
                      'it lets a PC run processing here.')
        note.setWordWrap(True)
        note.setObjectName('muted')
        form.addRow(note)
        for signal in (self.key.textChanged, self.port.valueChanged, self.keep_days.valueChanged):
            signal.connect(lambda *_: self.changed.emit())

    def show_addresses(self):
        from .server import local_addresses
        self.place.setText('\n'.join((local_addresses() or self.controller.addresses) + [socket.gethostname()]))

    def value(self):
        key = settings.clean_key(self.key.text())
        if len(key) < settings.MIN_KEY:
            raise ValueError(f'Use a key with at least {settings.MIN_KEY} characters, or press New Key.')
        return dict(port=self.port.value(), key=key, keep_days=self.keep_days.value())


class RemoteDialog(QDialog):
    tested = Signal(int, object)

    def __init__(self, parent, controller):
        super().__init__(parent)
        self.setWindowTitle(TITLE)
        self.controller = controller
        self.value = settings.load()
        self.result_value = None
        self._test = 0
        self._worker_name = ''
        self.tested.connect(self.show_test)

        layout = QVBoxLayout(self)
        self.choice = QComboBox()
        for title, mode in (('This PC only', settings.OFF), ('Remote Mode: use a worker PC', settings.REMOTE),
                            ('Backend Mode: share this PC', settings.BACKEND)):
            if mode == settings.REMOTE or not is_team():
                self.choice.addItem(title, mode)
        self.choice.setCurrentIndex(self.choice.findData(self.value['mode']))
        self.choice.currentIndexChanged.connect(lambda _index: self.update_pages())
        self.choice.setVisible(not is_team())
        layout.addWidget(self.choice)
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.note.setObjectName('muted')
        layout.addWidget(self.note)
        page = QWidget()
        form = QFormLayout(page)
        form.setContentsMargins(0, 6, 0, 8)
        self.remote_form(form)
        self.backend = BackendForm(controller, self.value['backend'])
        self.pages = {settings.REMOTE: page, settings.BACKEND: self.backend}
        for page in self.pages.values():
            layout.addWidget(page)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addStretch()
        layout.addWidget(buttons)
        self.setMinimumWidth(460)
        self.update_pages()

    def remote_form(self, form):
        self.address = QComboBox()
        self.address.setEditable(True)
        self.address.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.address.lineEdit().setPlaceholderText('192.168.1.72 or the PC name')
        for worker in self.value['workers']:
            self.address.addItem(worker['address'])
            if worker['name']:
                self.address.setItemData(self.address.count() - 1, worker['name'], Qt.ItemDataRole.ToolTipRole)
        self.forget = QPushButton('Remove')
        self.forget.setToolTip('Forget this worker PC.')
        self.forget.clicked.connect(self.forget_worker)
        row = QHBoxLayout()
        row.addWidget(self.address, 1)
        row.addWidget(self.forget)
        form.addRow('Worker PC', row)
        self.key = text_field()
        self.key.setPlaceholderText('Key shown in Backend Mode on the worker PC')
        form.addRow('Key', self.key)
        self.port = port_box(settings.DEFAULT_PORT)
        form.addRow('Port', self.port)
        self.test_button = QPushButton('Test Connection')
        self.test_button.clicked.connect(self.test)
        form.addRow('', self.test_button)
        self.import_button = QPushButton('Import...')
        self.import_button.setToolTip('Fill in the worker PC from a file that was exported on another PC.')
        self.import_button.clicked.connect(self.import_file)
        self.export_button = QPushButton('Export...')
        self.export_button.setToolTip('Save the address and key of this worker PC in a file for another team PC.')
        self.export_button.clicked.connect(self.export_file)
        row = QHBoxLayout()
        row.addWidget(self.import_button)
        row.addWidget(self.export_button)
        row.addStretch()
        form.addRow('Settings file', row)
        self.test_result = QLabel()
        self.test_result.setWordWrap(True)
        self.test_result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        form.addRow(self.test_result)
        self.address.setCurrentText(self.value['worker'])
        self.address.currentTextChanged.connect(self.worker_changed)
        for signal in (self.key.textEdited, self.port.valueChanged):
            signal.connect(self.reset_test)
        self.worker_changed(self.value['worker'])

    def mode(self):
        return self.choice.currentData()

    def update_pages(self):
        self.note.setText(TEAM_NOTE if is_team() else NOTES[self.mode()])
        for mode, page in self.pages.items():
            page.setVisible(mode == self.mode())
        QTimer.singleShot(0, self.adjustSize)

    def saved_worker(self, address):
        return next((w for w in self.value['workers'] if w['address'].lower() == address.strip().lower()), None)

    def worker_changed(self, address):
        worker = self.saved_worker(address)
        self.forget.setEnabled(worker is not None)
        if worker is not None:
            self.key.setText(worker['key'])
            self.port.setValue(worker['port'])
        self._worker_name = worker['name'] if worker else ''
        self.reset_test()

    def forget_worker(self):
        worker = self.saved_worker(self.address.currentText())
        if worker is None:
            return
        self.value['workers'].remove(worker)
        self.address.removeItem(self.address.findText(worker['address']))
        self.key.clear()
        self.address.setCurrentText(self.value['workers'][0]['address'] if self.value['workers'] else '')
        self.worker_changed(self.address.currentText())

    def worker(self):
        address = settings.clean_address(self.address.currentText())
        key = settings.clean_key(self.key.text())
        if not address:
            raise ValueError('Enter the address of the worker PC.')
        if not key:
            raise ValueError('Enter the key shown in Backend Mode on the worker PC.')
        return dict(address=address, port=self.port.value(), key=key, name=self._worker_name)

    def import_file(self):
        from .share_window import import_worker
        worker = import_worker(self)
        if worker is None:
            return
        self.address.setCurrentText(worker['address'])
        self.key.setText(worker['key'])  # After the address, which fills in a saved key.
        self.port.setValue(worker['port'])
        self._worker_name = worker['name']
        self.test()

    def export_file(self):
        from .share_window import export_worker
        try:
            worker = self.worker()
        except ValueError as error:
            self.test_result.setText(str(error))
            return
        path = export_worker(self, worker, [worker['address']])
        if path:
            self.test_result.setText(f'Saved {path.name}.')

    def reset_test(self, *_):
        self._test += 1  # A late answer belongs to the previous entry.
        self.test_button.setEnabled(True)
        self.test_result.clear()

    def test(self):
        try:
            worker = self.worker()
        except ValueError as error:
            self.test_result.setText(str(error))
            return
        self.reset_test()
        self.test_button.setEnabled(False)
        self.test_result.setText('Connecting...')
        number = self._test

        def work():
            from .protocol import RemoteError
            from .relay import test
            try:
                result = test(worker)
            except (RemoteError, OSError, ValueError, KeyError) as error:
                result = str(error)
            try:
                self.tested.emit(number, result)
            except RuntimeError:
                pass  # The dialog was closed first.
        threading.Thread(target=work, daemon=True).start()

    def show_test(self, number, result):
        if number != self._test:
            return
        self.test_button.setEnabled(True)
        if isinstance(result, str):
            self.test_result.setText(result)
        else:
            self._worker_name = str(result['name'])[:64]
            text = f"Connected to {result['name']}" + (f" ({result['gpu']})." if result['gpu'] else '.')
            if result['missing']:
                text += ' Models missing on the worker PC: ' + ', '.join(result['missing']) + '.'
            else:
                text += ' ExMR is ready.'
            jobs = len(result['jobs'])
            text += f" {jobs} job{'s' if jobs != 1 else ''} in the queue." if jobs else ''
            self.test_result.setText(text)
        QTimer.singleShot(0, self.adjustSize)

    def accept(self):
        value, mode = self.value, self.mode()
        try:
            if mode == settings.REMOTE:
                worker = self.worker()
                settings.remember_worker(value, **worker)
            elif mode == settings.BACKEND:
                value['backend'].update(self.backend.value())
        except ValueError as error:
            QMessageBox.warning(self, TITLE, str(error))
            return
        value['mode'] = mode
        self.result_value = value
        super().accept()
