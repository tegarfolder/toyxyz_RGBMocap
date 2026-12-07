"""Record a webcam clip to MP4 and hand it to the motion workspace like an opened video.

Uses Qt Multimedia from the GUI runtime (FFmpeg backend, H.264 in MP4). Recording only:
reconstruction still runs on the finished clip exactly as for File > Open Video.

Portrait is for a webcam turned on its side. The preview is rotated live; the camera still
records its native landscape frames, and after Stop the bundled ffmpeg turns the clip upright,
so the saved MP4 really is portrait (for example 1080 x 1920).
"""
from __future__ import annotations

import json
import time
from collections import deque
from pathlib import Path

import numpy as np
from PySide6.QtCore import QObject, QProcess, QRectF, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen
from PySide6.QtMultimedia import (QAudioInput, QCamera, QMediaCaptureSession, QMediaDevices,
    QMediaFormat, QMediaRecorder, QVideoFrameFormat)
from PySide6.QtMultimediaWidgets import QGraphicsVideoItem
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDialog, QFormLayout, QFrame,
    QGraphicsRectItem, QGraphicsScene, QGraphicsView, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
    QStackedLayout, QVBoxLayout, QWidget)

from .local_choices import remember, restore, saved
from .framing_worker import HEADER as FRAME_HEADER
from .paths import ROOT
from .recording_takes import MARKS, RECORDINGS, next_take_path, safe_name, set_mark
from .theme import set_appearance_style

CHOICES = 'webcam_recorder'
TAKE_NAME = 'webcam_take_name'
COUNTDOWNS = (0, 3, 5, 10)
RECORDING_STYLE = ('QPushButton { background:#c62828; border-color:#8e1c1c; color:white; font-weight:600; }'
                   'QPushButton:hover { background:#d84040; }'
                   'QPushButton:pressed { background:#a32020; }')
# Preview rotation in degrees (clockwise) -> ffmpeg transpose: 1 = 90 clockwise, 2 = 90 counter-clockwise.
TRANSPOSE = {90: '1', 270: '2'}

# Framing check: a person box this close to an image edge (fraction of the image) is treated as cut off,
# a body shorter than MIN_BODY of the image height as too far away, and mean luma below DARK as too dark.
EDGE = .01
MIN_BODY = .30
DARK = 45.
FRAMING_STYLES = {
    'ok': 'background:#2e7d32; color:white; border-radius:3px; padding:4px 8px; font-weight:600;',
    'problem': 'background:#b86e00; color:white; border-radius:3px; padding:4px 8px; font-weight:600;',
    'info': 'color:#a0a0a0; padding:4px 0px;',
}
FRAMING_BOX = {True: '#43c463', False: '#ffb020'}


def assess_framing(boxes, width, height, brightness):
    """Judge whether the main (largest) person is fully inside the upright picture.

    boxes are person boxes (x0, y0, x1, y1, ...) in pixels. Returns (ok, message, box), where box is
    the main person's box as fractions of the image, or None when nobody was found.
    """
    problems = []
    box = None
    if boxes:
        x0, y0, x1, y1 = max(boxes, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))[:4]
        box = (x0 / width, y0 / height, x1 / width, y1 / height)
        head, feet = box[1] <= EDGE, box[3] >= 1 - EDGE
        if head and feet:
            problems.append('Too close: head and feet are cut off. Step back.')
        elif feet:
            problems.append('Feet are cut off. Step back or tilt the camera down.')
        elif head:
            problems.append('Head is cut off. Step back or tilt the camera up.')
        elif box[3] - box[1] < MIN_BODY:
            problems.append('Too far: move closer so your body fills more of the frame.')
        if box[0] <= EDGE:
            problems.append('Body touches the left edge. Move toward the center.')
        elif box[2] >= 1 - EDGE:
            problems.append('Body touches the right edge. Move toward the center.')
    else:
        problems.append('No person found. Step into the frame.')
    if brightness < DARK:
        problems.append('Too dark. Add more light.')
    if problems:
        return False, ' '.join(problems), box
    return True, 'Full body in frame ✓', box


def framing_unavailable():
    """Why this PC cannot run the full-body check, or None. Recording never needs it."""
    from importlib.util import find_spec
    from .models import BY_KEY, ready
    if find_spec('torch') is None:
        return 'This PC has no AI runtime. Recording works without this check.'
    if not ready(BY_KEY['yolo']):
        return (f"Needs {BY_KEY['yolo'].name} on this PC. Add it in Model Manager to use the check. "
                'Recording works without it.')
    return None


class FramingChecker(QObject):
    """Client of the framing worker process (mocap/framing_worker.py); one frame in flight at a time.

    The detector runs outside the GUI process, like the app's other AI workers, so torch and CUDA
    memory are only used while the recorder is open.
    """
    checked = Signal(object)
    failed = Signal(str)
    loaded = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.device = None
        self._waiting = False
        self._closed = False
        self._buffer = b''
        self._process = QProcess(self)
        self._process.readyReadStandardOutput.connect(self._read)
        self._process.finished.connect(self._finished)
        self._process.errorOccurred.connect(self._process_error)

    def start(self):
        python = ROOT / 'runtime' / 'python.exe'
        if not python.is_file():
            self._fail('the app runtime is missing. Run install.cmd')
            return
        self._process.setWorkingDirectory(str(ROOT))
        self._process.start(str(python), ['-I', '-X', 'utf8', '-u', '-B', str(ROOT / 'framing_worker_boot.py')])

    def idle(self):
        return self.device is not None and not self._waiting and not self._closed

    def submit(self, image, token):
        """Send an upright RGB image to the worker."""
        height, width, _ = image.shape
        self._waiting = True
        self._process.write(FRAME_HEADER.pack(width, height, token) + image.tobytes())

    def stop(self):
        self._closed = True
        if self._process.state() != QProcess.ProcessState.NotRunning:
            self._process.closeWriteChannel()  # the worker exits at end of input
            if not self._process.waitForFinished(3000):
                self._process.kill()
                self._process.waitForFinished(1000)

    def _read(self):
        self._buffer += bytes(self._process.readAllStandardOutput())
        *lines, self._buffer = self._buffer.split(b'\n')
        for line in lines:
            try:
                message = json.loads(line)
            except ValueError:
                continue  # not a protocol line
            if not isinstance(message, dict):
                continue
            if 'error' in message:
                self._fail(str(message['error']))
            elif 'ready' in message:
                self.device = str(message['ready'])
                self.loaded.emit(self.device)
            elif 'token' in message:
                self._waiting = False
                self.checked.emit(message)

    def _fail(self, message):
        if not self._closed:
            self._closed = True
            self.failed.emit(message.rstrip('.'))

    def _finished(self, code, _status):
        if not self._closed:
            detail = bytes(self._process.readAllStandardError()).decode('utf-8', 'replace').strip().splitlines()
            self._fail(detail[-1] if detail else f'the detector stopped (exit code {code})')

    def _process_error(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            self._fail('the detector process could not start')


def format_key(width, height, fps):
    return f'{width}x{height}@{fps}'


def camera_key(device):
    return bytes(device.id().toHex()).decode('ascii')


def camera_formats(device):
    """One format per resolution and frame rate, uncompressed preferred over MJPEG when both exist."""
    chosen = {}
    for fmt in device.videoFormats():
        size = fmt.resolution()
        fps = round(fmt.maxFrameRate())
        if size.isEmpty() or fps <= 0:
            continue
        key = format_key(size.width(), size.height(), fps)
        jpeg = fmt.pixelFormat() == QVideoFrameFormat.PixelFormat.Format_Jpeg
        if key not in chosen or (chosen[key][1] and not jpeg):
            chosen[key] = (fmt, jpeg)
    return sorted(((key, fmt) for key, (fmt, _) in chosen.items()),
                  key=lambda item: (item[1].resolution().width() * item[1].resolution().height(),
                                    round(item[1].maxFrameRate())), reverse=True)


def preferred_format(formats):
    """1080p at 30 fps or more, otherwise the largest at 25 fps or more, otherwise the largest."""
    for want in ((1920, 1080), None):
        for key, fmt in formats:
            size, fps = fmt.resolution(), round(fmt.maxFrameRate())
            if fps >= (30 if want else 25) and (want is None or (size.width(), size.height()) == want):
                return key
    return formats[0][0] if formats else None


def rotate_command(source, target, rotation):
    """ffmpeg arguments that turn a landscape recording upright; audio is copied unchanged."""
    return ['-hide_banner', '-loglevel', 'error', '-nostats', '-progress', 'pipe:1', '-i', str(source),
            '-vf', f'transpose={TRANSPOSE[rotation]}', '-c:v', 'libx264', '-preset', 'fast', '-crf', '16',
            '-pix_fmt', 'yuv420p', '-c:a', 'copy', '-movflags', '+faststart', '-y', str(target)]


class RotatedPreview(QGraphicsView):
    """Live camera preview that can be shown turned by 0, 90 or 270 degrees."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setScene(QGraphicsScene(self))
        self.item = QGraphicsVideoItem()
        self.scene().addItem(self.item)
        self.rotation = 0
        self.setBackgroundBrush(Qt.GlobalColor.black)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        self.item.nativeSizeChanged.connect(self.fit)

    def set_rotation(self, degrees):
        self.rotation = degrees
        self.fit()

    def fit(self, *_):
        size = self.item.nativeSize()
        if size.isEmpty():
            return
        self.item.setSize(size)
        self.item.setTransformOriginPoint(size.width() / 2, size.height() / 2)
        self.item.setRotation(self.rotation)
        rect = self.item.sceneBoundingRect()
        self.scene().setSceneRect(rect)
        self.fitInView(rect, Qt.AspectRatioMode.KeepAspectRatio)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit()


class WebcamRecorderDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Record from Webcam')
        self.resize(820, 720)
        self.recording = None
        self._close_after_stop = False
        self._countdown_left = 0
        self._camera = None
        self._formats = {}
        self._process = None
        self._rotation_job = None
        self._recorded_ms = 0
        self._checker = None
        self._checker_error = None
        self._check_token = 0
        self._last_check = 0.
        self._framing_history = deque(maxlen=3)

        self._devices = QMediaDevices(self)
        self._session = QMediaCaptureSession(self)
        self._recorder = QMediaRecorder(self)
        self._session.setRecorder(self._recorder)
        self._audio = QAudioInput(self)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(12)

        preview_holder = QWidget()
        stack = QStackedLayout(preview_holder)
        stack.setStackingMode(QStackedLayout.StackingMode.StackAll)
        self.preview = RotatedPreview()
        self.preview.setMinimumSize(480, 300)
        self.overlay = QLabel()
        self.overlay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.overlay.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        set_appearance_style(self.overlay, 'color: white; font-size: 72px; font-weight: 600; background: transparent;')
        stack.addWidget(self.overlay)
        stack.addWidget(self.preview)
        layout.addWidget(preview_holder, 1)
        self._session.setVideoOutput(self.preview.item)

        # Framing check: a box around the main person and a verdict under the preview.
        self.framing_box = QGraphicsRectItem()
        pen = QPen(QColor(FRAMING_BOX[True]), 3)
        pen.setCosmetic(True)
        self.framing_box.setPen(pen)
        self.framing_box.setZValue(1)
        self.framing_box.hide()
        self.preview.scene().addItem(self.framing_box)
        self.preview.item.videoSink().videoFrameChanged.connect(self._frame_for_check)
        self.framing_label = QLabel()
        self.framing_label.setWordWrap(True)
        self.framing_label.hide()
        layout.addWidget(self.framing_label)

        form = QFormLayout()
        form.setVerticalSpacing(10)
        take = QWidget()
        take_row = QHBoxLayout(take)
        take_row.setContentsMargins(0, 0, 0, 0)
        self.take_name = QLineEdit()
        self.take_name.setPlaceholderText('e.g. walk_casual  (empty: date and time)')
        self.take_name.setMaxLength(80)
        self.take_name.setToolTip('Takes are numbered automatically: walk_casual_01, walk_casual_02, and so on.')
        self.take_name.textChanged.connect(self._show_next_take)
        self.next_take = QLabel()
        self.next_take.setObjectName('muted')
        take_row.addWidget(self.take_name, 1)
        take_row.addWidget(self.next_take)
        form.addRow('Take name', take)
        self.camera_choice = QComboBox()
        self.camera_choice.setToolTip('The webcam to record from.')
        form.addRow('Camera', self.camera_choice)
        self.format_choice = QComboBox()
        self.format_choice.setToolTip('Recording size and frame rate. 30 fps or more tracks fast movement best.')
        form.addRow('Format', self.format_choice)

        orientation = QWidget()
        orientation_row = QHBoxLayout(orientation)
        orientation_row.setContentsMargins(0, 0, 0, 0)
        self.landscape_button = QPushButton('Landscape')
        self.landscape_button.setToolTip('Record the camera as it is: a wide picture.')
        self.portrait_button = QPushButton('Portrait')
        self.portrait_button.setToolTip('For a webcam turned on its side: the preview is turned upright and '
                                        'the saved clip is a tall picture, such as 1080 × 1920.')
        self.flip_button = QPushButton('Flip 180°')
        self.flip_button.setToolTip('Use when the portrait picture is upside down because the camera is turned the other way.')
        self._orientation_group = QButtonGroup(self)
        self._orientation_group.setExclusive(True)
        for button in (self.landscape_button, self.portrait_button, self.flip_button):
            button.setCheckable(True)
            button.setAutoDefault(False)
        self._orientation_group.addButton(self.landscape_button)
        self._orientation_group.addButton(self.portrait_button)
        self.landscape_button.setChecked(True)
        orientation_row.addWidget(self.landscape_button)
        orientation_row.addWidget(self.portrait_button)
        orientation_row.addSpacing(12)
        orientation_row.addWidget(self.flip_button)
        orientation_row.addStretch(1)
        form.addRow('Orientation', orientation)

        self.countdown = QComboBox()
        for seconds in COUNTDOWNS:
            self.countdown.addItem('None' if not seconds else f'{seconds} seconds', str(seconds))
        self.countdown.setCurrentIndex(1)
        self.countdown.setToolTip('Wait before recording starts, so you can step back into the frame.')
        form.addRow('Countdown', self.countdown)
        self.include_audio = QCheckBox('Record microphone audio')
        self.include_audio.setToolTip('Motion does not use audio. It can help line the clip up with other footage.')
        form.addRow('', self.include_audio)
        self.check_framing = QCheckBox('Check full body in frame')
        self.check_framing.setChecked(True)
        self.check_framing.setToolTip('Use the person detector to warn when the head or feet are cut off, the person '
                                      'is too far away or the picture is too dark. Display only: the recording is unchanged. '
                                      'Runs on the GPU when available.')
        self.check_framing.toggled.connect(self._framing_toggled)
        form.addRow('', self.check_framing)
        layout.addLayout(form)

        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.status)

        buttons = QHBoxLayout()
        self.record_button = QPushButton('Record')
        self.record_button.setDefault(True)
        self.record_button.clicked.connect(self.toggle_recording)
        self.use_button = QPushButton('Use Recording')
        self.use_button.setToolTip('Open the last recording in the workspace, like File > Open Video.')
        self.use_button.setEnabled(False)
        self.use_button.clicked.connect(self.accept)
        # Quick verdict on the take just recorded; the Takes window shows and changes it later.
        self.mark_buttons = {}
        for mark, tip in (('good', 'Mark the last recording as a good take.'),
                          ('bad', 'Mark the last recording as a bad take, to delete it later in Takes.')):
            button = QPushButton(MARKS[mark][0])
            button.setCheckable(True)
            button.setAutoDefault(False)
            button.setToolTip(tip)
            button.toggled.connect(lambda checked, value=mark: self._mark_last(value, checked))
            self.mark_buttons[mark] = button
        self.takes_button = QPushButton('Takes...')
        self.takes_button.setToolTip('Browse the recorded takes: thumbnails, Good / Bad marks, rename and delete.')
        self.takes_button.clicked.connect(self.open_takes)
        self.folder_button = QPushButton('Open Recordings Folder')
        self.folder_button.clicked.connect(self.open_folder)
        close_button = QPushButton('Close')
        close_button.clicked.connect(self.reject)
        buttons.addWidget(self.record_button)
        buttons.addWidget(self.use_button)
        buttons.addWidget(self.mark_buttons['good'])
        buttons.addWidget(self.mark_buttons['bad'])
        buttons.addStretch(1)
        buttons.addWidget(self.takes_button)
        buttons.addWidget(self.folder_button)
        buttons.addWidget(close_button)
        layout.addLayout(buttons)

        self._tick = QTimer(self)
        self._tick.setInterval(1000)
        self._tick.timeout.connect(self._countdown_step)

        self._recorder.recorderStateChanged.connect(self._recorder_state)
        self._recorder.durationChanged.connect(self._duration)
        self._recorder.errorOccurred.connect(self._recorder_error)
        self._devices.videoInputsChanged.connect(self.refresh_cameras)
        self.camera_choice.currentIndexChanged.connect(self._camera_changed)
        self.format_choice.currentIndexChanged.connect(self._format_changed)
        self._orientation_group.buttonToggled.connect(self._orientation_changed)
        self.flip_button.toggled.connect(self._orientation_changed)

        self.refresh_cameras()
        self._kept = restore(self._remembered(), CHOICES)
        reason = framing_unavailable()
        if reason:
            # Optional: record without it, and keep the choice for when the detector is here.
            self._kept['framing'] = (self.check_framing.isChecked(), False)
            self.check_framing.setChecked(False)
            self.check_framing.setEnabled(False)
            self.check_framing.setText('Check full body in frame (not available on this PC)')
            self.check_framing.setToolTip(reason)
        remembered_name = saved(TAKE_NAME)
        if isinstance(remembered_name, str):
            self.take_name.setText(safe_name(remembered_name))
        self._show_next_take()
        self._orientation_changed()

    # Choices -------------------------------------------------------------
    def _remembered(self):
        return {'camera': self.camera_choice, 'format': self.format_choice, 'portrait': self.portrait_button,
                'flip': self.flip_button, 'countdown': self.countdown, 'audio': self.include_audio,
                'framing': self.check_framing}

    def rotation(self):
        """Clockwise degrees that turn the camera picture upright: 0 for landscape, 90 or 270 for portrait."""
        if not self.portrait_button.isChecked():
            return 0
        return 270 if self.flip_button.isChecked() else 90

    def _orientation_changed(self, *_):
        self.flip_button.setVisible(self.portrait_button.isChecked())
        self.preview.set_rotation(self.rotation())
        self._label_formats()
        self._reset_framing()

    # Framing check -------------------------------------------------------
    def _framing_active(self):
        return self.check_framing.isChecked() and self._camera is not None

    def _framing_toggled(self, *_):
        if self._framing_active() and self._checker is None and self._checker_error is None and self.isVisible():
            self._checker = FramingChecker(self)
            self._checker.checked.connect(self._framing_result)
            self._checker.failed.connect(self._framing_failed)
            self._checker.loaded.connect(lambda _device: self._reset_framing())
            self._checker.start()
        self._reset_framing()

    def _reset_framing(self):
        """Forget results from an earlier camera or orientation and show the checker's state."""
        self._check_token += 1
        self._framing_history.clear()
        self.framing_box.hide()
        if not self._framing_active():
            self.framing_label.hide()
        elif self._checker_error is not None:
            self._show_framing('info', f'Framing check unavailable: {self._checker_error}.')
        elif self._checker is None or self._checker.device is None:
            self._show_framing('info', 'Loading the person detector…')
        else:
            self._show_framing('info', 'Checking framing…')

    def _show_framing(self, kind, text):
        self.framing_label.setText(text)
        set_appearance_style(self.framing_label, FRAMING_STYLES[kind])
        self.framing_label.show()

    def _frame_for_check(self, frame):
        checker = self._checker
        if checker is None or checker.device is None or not self._framing_active() or not frame.isValid():
            return
        cpu = checker.device == 'cpu'
        if cpu and self._recorder_busy():
            # Without a GPU the detector would compete with the encoder for the CPU.
            if self.framing_box.isVisible() or not self.framing_label.text().startswith('Framing check pauses'):
                self.framing_box.hide()
                self._show_framing('info', 'Framing check pauses while recording (no GPU).')
            return
        now = time.monotonic()
        if now - self._last_check < (1. if cpu else .25) or not checker.idle():
            return
        image = frame.toImage()
        if image.isNull():
            return
        self._last_check = now
        if image.width() > 640:
            image = image.scaledToWidth(640, Qt.TransformationMode.FastTransformation)
        image = image.convertToFormat(QImage.Format.Format_RGB888)
        rows = np.frombuffer(image.constBits(), np.uint8, count=image.sizeInBytes()).reshape(image.height(), image.bytesPerLine())
        picture = rows[:, :image.width() * 3].reshape(image.height(), image.width(), 3)
        # Judge the picture as it is shown and saved: portrait frames are turned upright first.
        turns = {90: -1, 270: 1}.get(self.rotation(), 0)
        checker.submit(np.ascontiguousarray(np.rot90(picture, turns)), self._check_token)

    def _framing_result(self, result):
        if result['token'] != self._check_token or not self._framing_active():
            return
        self._framing_history.append(assess_framing(result['boxes'], result['width'], result['height'],
                                                    result['brightness']))
        # Majority of the last few checks, so a single odd detection does not make the verdict flicker.
        good = 2 * sum(v[0] for v in self._framing_history) > len(self._framing_history)
        ok, message, box = next(v for v in reversed(self._framing_history) if v[0] == good)
        self._show_framing('ok' if ok else 'problem', message)
        if box is None:
            self.framing_box.hide()
            return
        area = self.preview.item.sceneBoundingRect()
        self.framing_box.setRect(QRectF(area.left() + box[0] * area.width(), area.top() + box[1] * area.height(),
                                        (box[2] - box[0]) * area.width(), (box[3] - box[1]) * area.height()))
        pen = self.framing_box.pen()
        pen.setColor(QColor(FRAMING_BOX[ok]))
        self.framing_box.setPen(pen)
        self.framing_box.show()

    def _framing_failed(self, message):
        self._checker_error = message.rstrip('.')
        self._reset_framing()

    def _label_formats(self):
        portrait = self.rotation() != 0
        for index in range(self.format_choice.count()):
            fmt = self._formats.get(self.format_choice.itemData(index))
            if fmt is None:
                continue
            width, height = fmt.resolution().width(), fmt.resolution().height()
            if portrait:
                width, height = height, width
            self.format_choice.setItemText(index, f'{width} × {height}  ·  {round(fmt.maxFrameRate())} fps')

    def refresh_cameras(self):
        if self.is_busy():
            return
        current = self.camera_choice.currentData()
        self.camera_choice.blockSignals(True)
        self.camera_choice.clear()
        for device in QMediaDevices.videoInputs():
            self.camera_choice.addItem(device.description(), camera_key(device))
            if device.isDefault() and current is None:
                current = camera_key(device)
        index = self.camera_choice.findData(current)
        self.camera_choice.setCurrentIndex(max(index, 0))
        self.camera_choice.blockSignals(False)
        self._camera_changed()

    def _device(self):
        key = self.camera_choice.currentData()
        return next((d for d in QMediaDevices.videoInputs() if camera_key(d) == key), None)

    def _camera_changed(self):
        device = self._device()
        self.format_choice.blockSignals(True)
        self.format_choice.clear()
        self._formats = {}
        if device is not None:
            for key, fmt in camera_formats(device):
                self._formats[key] = fmt
                self.format_choice.addItem(key, key)
            self._label_formats()
            index = self.format_choice.findData(preferred_format(list(self._formats.items())))
            self.format_choice.setCurrentIndex(max(index, 0))
        self.format_choice.blockSignals(False)
        self._start_camera(device)

    def _format_changed(self):
        if self._camera is not None:
            self._apply_format()

    def _apply_format(self):
        fmt = self._formats.get(self.format_choice.currentData())
        if fmt is not None and self._camera is not None:
            self._camera.setCameraFormat(fmt)

    def _start_camera(self, device):
        if self._camera is not None:
            self._camera.stop()
            self._camera.deleteLater()
            self._camera = None
        if device is None:
            self._session.setCamera(None)
            self.overlay.setText('')
            self._set_status('No webcam found. Connect one and it will appear here. '
                             'If one is connected, check Windows Settings > Privacy & security > Camera '
                             'and allow desktop apps to use it.', error=True)
            self._reset_framing()
            self._update_controls()
            return
        self._camera = QCamera(device, self)
        self._camera.errorOccurred.connect(self._camera_error)
        self._session.setCamera(self._camera)
        self._apply_format()
        self._camera.start()
        # After the window restores the remembered choices, so a disabled check never loads the detector.
        QTimer.singleShot(0, self._framing_toggled)
        self._set_status(f'Recordings are saved in {RECORDINGS}')
        self._update_controls()

    # Recording -----------------------------------------------------------
    def _recorder_busy(self):
        return self._recorder.recorderState() != QMediaRecorder.RecorderState.StoppedState

    def is_busy(self):
        return self._countdown_left > 0 or self._recorder_busy() or self._process is not None

    def toggle_recording(self):
        if self._process is not None:
            return
        if self._countdown_left > 0:
            self._tick.stop()
            self._countdown_left = 0
            self.overlay.setText('')
            self._set_status('Countdown cancelled.')
        elif self._recorder_busy():
            self._recorder.stop()
        else:
            self._countdown_left = int(self.countdown.currentData() or 0)
            if self._countdown_left:
                self.overlay.setText(str(self._countdown_left))
                self._tick.start()
            else:
                self._start_recording()
        self._update_controls()

    def _countdown_step(self):
        self._countdown_left -= 1
        if self._countdown_left > 0:
            self.overlay.setText(str(self._countdown_left))
            return
        self._tick.stop()
        self.overlay.setText('')
        self._start_recording()

    def _start_recording(self):
        fmt = self._formats.get(self.format_choice.currentData())
        if self._camera is None or fmt is None or not self._camera.isActive():
            self._set_status('The camera is not ready. Choose another camera or format.', error=True)
            self._update_controls()
            return
        try:
            RECORDINGS.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            self._set_status(f'Cannot create {RECORDINGS}: {error}', error=True)
            self._update_controls()
            return
        target = next_take_path(RECORDINGS, self.take_name.text())
        rotation = self.rotation()
        # Portrait records the camera's own landscape frames first and is turned upright after Stop.
        source = target.with_name(target.stem + '_landscape.mp4') if rotation else target
        self._rotation_job = (source, target, rotation) if rotation else None
        media = QMediaFormat(QMediaFormat.FileFormat.MPEG4)
        media.setVideoCodec(QMediaFormat.VideoCodec.H264)
        media.setAudioCodec(QMediaFormat.AudioCodec.AAC)
        self._recorder.setMediaFormat(media)
        self._recorder.setQuality(QMediaRecorder.Quality.VeryHighQuality)
        self._recorder.setEncodingMode(QMediaRecorder.EncodingMode.ConstantQualityEncoding)
        self._recorder.setVideoResolution(QSize(fmt.resolution()))
        self._recorder.setVideoFrameRate(float(round(fmt.maxFrameRate())))
        self._session.setAudioInput(self._audio if self.include_audio.isChecked() else None)
        self._recorder.setOutputLocation(QUrl.fromLocalFile(str(source)))
        self._recorder.record()
        self._update_controls()

    def _recorder_state(self, state):
        if state == QMediaRecorder.RecorderState.RecordingState:
            self._set_status('Recording…  00:00')
        elif state == QMediaRecorder.RecorderState.StoppedState:
            path = Path(self._recorder.actualLocation().toLocalFile())
            self._recorded_ms = self._recorder.duration()
            job, self._rotation_job = self._rotation_job, None
            if path.is_file() and path.stat().st_size > 0:
                if job:
                    self._rotate(path, job[1], job[2])
                    return
                self._saved(path)
            if self._close_after_stop:
                self._close_after_stop = False
                QTimer.singleShot(0, self.reject)
        self._update_controls()

    def _duration(self, milliseconds):
        if self._recorder.recorderState() == QMediaRecorder.RecorderState.RecordingState:
            self._set_status(f'Recording…  {self._clock(milliseconds)}')

    def _recorder_error(self, _error, message):
        self._rotation_job = None
        self._set_status(f'Recording failed: {message or "unknown error"}', error=True)
        self._update_controls()

    def _camera_error(self, _error, message):
        self._set_status(f'Camera error: {message or "unknown error"}. Another app may be using the camera, '
                         'or Windows camera privacy settings may block it.', error=True)
        self._update_controls()

    # Portrait ------------------------------------------------------------
    def _rotate(self, source, target, rotation):
        from .video import executable
        try:
            program = executable('ffmpeg')
        except RuntimeError as error:
            self._rotation_failed(source, target, str(error))
            return
        partial = target.with_name(target.stem + '.partial.mp4')
        process = QProcess(self)
        process.setProgram(program)
        process.setArguments(rotate_command(source, partial, rotation))
        process.readyReadStandardOutput.connect(self._rotation_progress)
        process.finished.connect(lambda code, status: self._rotation_finished(source, target, partial, code, status))
        process.errorOccurred.connect(lambda error: error == QProcess.ProcessError.FailedToStart
                                      and self._rotation_finished(source, target, partial, -1, None))
        self._process = process
        self._set_status('Turning the clip to portrait…  0%')
        self._update_controls()
        process.start()

    def _rotation_progress(self):
        if self._process is None:
            return
        text = bytes(self._process.readAllStandardOutput()).decode('ascii', 'replace')
        done = [line.split('=', 1)[1] for line in text.splitlines() if line.startswith('out_time_us=')]
        if done and done[-1].strip().isdigit() and self._recorded_ms > 0:
            percent = min(99, int(int(done[-1]) / 1000 / self._recorded_ms * 100))
            self._set_status(f'Turning the clip to portrait…  {percent}%')

    def _rotation_finished(self, source, target, partial, code, _status):
        if self._process is None:
            return
        process, self._process = self._process, None
        detail = bytes(process.readAllStandardError()).decode('utf-8', 'replace').strip()
        process.deleteLater()
        if code == 0 and partial.is_file() and partial.stat().st_size > 0:
            try:
                partial.replace(target)
                source.unlink(missing_ok=True)
            except OSError as error:
                self._rotation_failed(source, target, str(error))
            else:
                self._saved(target)
        else:
            partial.unlink(missing_ok=True)
            self._rotation_failed(source, target, detail.splitlines()[-1] if detail else f'ffmpeg exit code {code}')
        if self._close_after_stop:
            self._close_after_stop = False
            QTimer.singleShot(0, self.reject)
        self._update_controls()

    def _rotation_failed(self, source, target, reason):
        # Keep the unrotated recording usable rather than losing the take.
        self.recording = source
        self._set_status(f'Could not turn the clip to portrait ({reason}). The landscape recording is kept as '
                         f'{source.name}.', error=True)
        self._update_controls()

    # Window --------------------------------------------------------------
    @staticmethod
    def _clock(milliseconds):
        seconds = int(milliseconds) // 1000
        return f'{seconds // 60:02d}:{seconds % 60:02d}'

    def _saved(self, path):
        self.recording = path
        self._show_last_mark()
        self._show_next_take()
        self._set_status(f'Saved {path.name} ({self._clock(self._recorded_ms)}). '
                         'Mark it Good or Bad, click Use Recording to open it, or Record the next take.')

    # Takes ---------------------------------------------------------------
    def _show_next_take(self, *_):
        name = safe_name(self.take_name.text())
        self.next_take.setText(f'→ {next_take_path(RECORDINGS, name).name}' if name else '')

    def _show_last_mark(self):
        from .recording_takes import TakeIndex
        mark = TakeIndex(RECORDINGS).mark(self.recording) if self.recording is not None else ''
        for value, button in self.mark_buttons.items():
            button.blockSignals(True)
            button.setChecked(value == mark)
            button.blockSignals(False)

    def _mark_last(self, mark, checked):
        if self.recording is None:
            return
        try:
            set_mark(RECORDINGS, self.recording, mark if checked else '')
        except OSError as error:
            self._set_status(f'Could not save the mark: {error}', error=True)
        else:
            self._set_status(f'{self.recording.name} marked {MARKS[mark][0]}.' if checked
                             else f'Cleared the mark on {self.recording.name}.')
        self._show_last_mark()

    def open_takes(self):
        from .recording_takes import choose_take
        if self.is_busy():
            return
        workspace = getattr(self.parent(), 'video_path', None)
        chosen = choose_take(self, RECORDINGS, current=self.recording, in_use=workspace)
        if self.recording is not None and not Path(self.recording).is_file():
            self.recording = None  # renamed or deleted in the Takes window
        self._show_last_mark()
        self._show_next_take()
        self._update_controls()
        if chosen is not None:
            self.recording = Path(chosen)
            self.accept()

    def _set_status(self, text, error=False):
        self.status.setText(text)
        set_appearance_style(self.status, 'color: #f2b899;' if error else '')

    def _update_controls(self):
        busy = self.is_busy()
        rotating = self._process is not None
        recording = self._recorder_busy()
        self.record_button.setText('Turning…' if rotating else 'Cancel' if self._countdown_left > 0
                                   else '■  Stop' if recording else 'Record')
        # Red while the camera is being recorded, so it is obvious at a glance.
        if recording != self.record_button.property('recording'):
            self.record_button.setProperty('recording', recording)
            set_appearance_style(self.record_button, RECORDING_STYLE if recording else '')
        self.record_button.setEnabled(not rotating and (busy or (self._camera is not None and bool(self._formats))))
        for control in (self.camera_choice, self.format_choice, self.landscape_button, self.portrait_button,
                        self.flip_button, self.countdown, self.include_audio, self.take_name, self.takes_button):
            control.setEnabled(not busy)
        self.use_button.setEnabled(not busy and self.recording is not None)
        for button in self.mark_buttons.values():
            button.setEnabled(not busy and self.recording is not None)

    def open_folder(self):
        from .explorer_window import show_folder
        try:
            RECORDINGS.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            self._set_status(f'Cannot create {RECORDINGS}: {error}', error=True)
            return
        show_folder(RECORDINGS, self, select=self.recording)

    def done(self, result):
        if self._countdown_left > 0:
            self._tick.stop()
            self._countdown_left = 0
        if self._recorder_busy() or self._process is not None:
            # Let the recording (and any portrait turn) finish writing before the window goes away.
            self._close_after_stop = True
            if self._recorder_busy():
                self._recorder.stop()
            self._set_status('Finishing the recording…')
            return
        try:
            from .resource_safety import update
            remember(self._remembered(), CHOICES, self._kept)
            update({TAKE_NAME: safe_name(self.take_name.text())})
        except (OSError, ValueError):
            pass
        if self._checker is not None:
            self._checker.stop()
            self._checker = None
        if self._camera is not None:
            self._camera.stop()
        super().done(result)

    def closeEvent(self, event):
        if self.is_busy():
            event.ignore()
            self.reject()
            return
        super().closeEvent(event)


def record_video(parent=None):
    """Show the recorder; return the chosen recording's path, or None."""
    dialog = WebcamRecorderDialog(parent)
    try:
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        return dialog.recording if accepted else None
    except Exception as error:  # keep the workspace alive if the multimedia backend fails
        QMessageBox.warning(parent, 'Record from Webcam', f'The webcam recorder failed: {error}')
        return None
    finally:
        dialog.deleteLater()
