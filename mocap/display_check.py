"""Use software drawing when Windows cannot show OpenGL windows.

Qt draws the whole main window through OpenGL because it holds the 3D viewport.
On a PC without a monitor the graphics card can create an OpenGL context, yet
its windows stay blank. Only such PCs run the test below: a small window drawn
in a child process and read back from the screen.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import subprocess
import sys
from pathlib import Path

SOFTWARE_NOTICE = ('OpenGL windows stay blank on this PC, so RGB MoCap uses software drawing. Connect a monitor or a '
                   'dummy plug to the graphics card, then restart the app. Until then, the 3D view is slower and '
                   'cannot show body meshes or characters. AI processing still uses the graphics card.')
COLOR = (32, 160, 96)


class _DeviceInfo(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('guid', ctypes.c_byte * 16),
                ('instance', wintypes.DWORD), ('reserved', ctypes.c_void_p)]


def monitor_connected():
    """Whether Windows has a monitor device. Unknown counts as connected."""
    try:
        setup = ctypes.WinDLL('setupapi')
        setup.SetupDiGetClassDevsW.restype = ctypes.c_void_p
        setup.SetupDiGetClassDevsW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, wintypes.HWND, wintypes.DWORD]
        setup.SetupDiEnumDeviceInfo.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p]
        setup.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
        from uuid import UUID
        monitors = (ctypes.c_byte * 16).from_buffer_copy(UUID('4d36e96e-e325-11ce-bfc1-08002be10318').bytes_le)
        present = 2
        devices = setup.SetupDiGetClassDevsW(monitors, None, None, present)
        if devices in (None, ctypes.c_void_p(-1).value):
            return True
        try:
            info = _DeviceInfo(size=ctypes.sizeof(_DeviceInfo))
            return bool(setup.SetupDiEnumDeviceInfo(devices, 0, ctypes.byref(info)))
        finally:
            setup.SetupDiDestroyDeviceInfoList(devices)
    except (AttributeError, OSError):
        return True


def remote_session():
    return bool(ctypes.windll.user32.GetSystemMetrics(0x1000))


def visible(software):
    """Whether a small OpenGL window really reaches the screen. None if the test could not run."""
    import PySide6
    command = [sys.executable, '-I', '-X', 'utf8', '-B', str(Path(__file__).resolve()),
               str(Path(PySide6.__file__).resolve().parents[1]), 'software' if software else 'default']
    try:
        result = subprocess.run(command, capture_output=True, text=True, errors='replace', timeout=20,
                                creationflags=subprocess.CREATE_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return None
    lines = result.stdout.split()
    return {'visible': True, 'blank': False}.get(lines[-1] if lines else '')


def needs_software():
    """Decide before QApplication exists. An explicit Qt setting always wins."""
    if sys.platform != 'win32' or getattr(sys, 'frozen', False):
        return False
    if os.environ.get('QT_OPENGL') or os.environ.get('QT_QPA_PLATFORM'):
        return False
    if monitor_connected() and not remote_session():
        return False
    # Switch only if software drawing is seen to work: a locked screen makes both blank.
    return visible(False) is False and visible(True) is True


def probe(software):
    from PySide6.QtCore import QElapsedTimer, Qt, QTimer
    from PySide6.QtGui import QColor
    from PySide6.QtOpenGLWidgets import QOpenGLWidget
    from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget
    if software:
        QApplication.setAttribute(Qt.AA_UseSoftwareOpenGL)
    app = QApplication([])

    class View(QOpenGLWidget):
        def paintGL(self):
            functions = self.context().functions()
            functions.glClearColor(*(value / 255 for value in COLOR), 1)
            functions.glClear(0x4000)

    window = QWidget(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
    window.setAttribute(Qt.WA_ShowWithoutActivating)
    layout = QVBoxLayout(window)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(View())
    corner = app.primaryScreen().availableGeometry().topLeft()
    window.setGeometry(corner.x() + 8, corner.y() + 8, 64, 64)
    window.show()
    clock = QElapsedTimer()
    clock.start()

    def look():
        image = app.primaryScreen().grabWindow(0, window.x() - app.primaryScreen().geometry().x(),
                                               window.y() - app.primaryScreen().geometry().y(), 64, 64).toImage()
        color = QColor(image.pixel(image.width() // 2, image.height() // 2)) if not image.isNull() else QColor()
        shown = all(abs(a - b) <= 24 for a, b in zip((color.red(), color.green(), color.blue()), COLOR))
        if shown or clock.elapsed() > 3000:
            print('visible' if shown else 'blank', flush=True)
            app.quit()

    timer = QTimer()
    timer.timeout.connect(look)
    timer.start(150)
    app.exec()


if __name__ == '__main__':
    sys.path.insert(0, sys.argv[1])
    probe(sys.argv[2] == 'software')
