"""Record a webcam clip to MP4 and hand it to the motion workspace like an opened video.

Uses Qt Multimedia from the GUI runtime (FFmpeg backend, H.264 in MP4). Recording only:
reconstruction still runs on the finished clip exactly as for File > Open Video.

Portrait is for a webcam turned on its side. The preview is rotated live; the camera still
records its native landscape frames, and after Stop the bundled ffmpeg turns the clip upright,
so the saved MP4 really is portrait (for example 1080 x 1920).
"""
from __future__ import annotations

import time
from pathlib import Path

from PySide6.QtCore import QProcess, QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QPainter
from PySide6.QtMultimedia import (QAudioInput, QCamera, QMediaCaptureSession, QMediaDevices,
    QMediaFormat, QMediaRecorder, QVideoFrameFormat)
from PySide6.QtMultimediaWidgets import QGraphicsVideoItem
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDialog, QFormLayout, QFrame,
    QGraphicsScene, QGraphicsView, QHBoxLayout, QLabel, QMessageBox, QPushButton, QStackedLayout,
    QVBoxLayout, QWidget)

from .local_choices import remember, restore
from .paths import HOME
from .theme import set_appearance_style

RECORDINGS = HOME / 'recordings'
CHOICES = 'webcam_recorder'
COUNTDOWNS = (0, 3, 5, 10)
RECORDING_STYLE = ('QPushButton { background:#c62828; border-color:#8e1c1c; color:white; font-weight:600; }'
                   'QPushButton:hover { background:#d84040; }'
                   'QPushButton:pressed { background:#a32020; }')
# Preview rotation in degrees (clockwise) -> ffmpeg transpose: 1 = 90 clockwise, 2 = 90 counter-clockwise.
TRANSPOSE = {90: '1', 270: '2'}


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

        form = QFormLayout()
        form.setVerticalSpacing(10)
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
        self.folder_button = QPushButton('Open Recordings Folder')
        self.folder_button.clicked.connect(self.open_folder)
        close_button = QPushButton('Close')
        close_button.clicked.connect(self.reject)
        buttons.addWidget(self.record_button)
        buttons.addWidget(self.use_button)
        buttons.addStretch(1)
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
        self._orientation_changed()

    # Choices -------------------------------------------------------------
    def _remembered(self):
        return {'camera': self.camera_choice, 'format': self.format_choice, 'portrait': self.portrait_button,
                'flip': self.flip_button, 'countdown': self.countdown, 'audio': self.include_audio}

    def rotation(self):
        """Clockwise degrees that turn the camera picture upright: 0 for landscape, 90 or 270 for portrait."""
        if not self.portrait_button.isChecked():
            return 0
        return 270 if self.flip_button.isChecked() else 90

    def _orientation_changed(self, *_):
        self.flip_button.setVisible(self.portrait_button.isChecked())
        self.preview.set_rotation(self.rotation())
        self._label_formats()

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
            self._update_controls()
            return
        self._camera = QCamera(device, self)
        self._camera.errorOccurred.connect(self._camera_error)
        self._session.setCamera(self._camera)
        self._apply_format()
        self._camera.start()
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
        target = RECORDINGS / time.strftime('webcam_%Y%m%d_%H%M%S.mp4')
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
        self._set_status(f'Saved {path.name} ({self._clock(self._recorded_ms)}). '
                         'Click Use Recording to open it, or Record to try again.')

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
                        self.flip_button, self.countdown, self.include_audio):
            control.setEnabled(not busy)
        self.use_button.setEnabled(not busy and self.recording is not None)

    def open_folder(self):
        from PySide6.QtGui import QDesktopServices
        RECORDINGS.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(RECORDINGS)))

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
            remember(self._remembered(), CHOICES, self._kept)
        except (OSError, ValueError):
            pass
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
