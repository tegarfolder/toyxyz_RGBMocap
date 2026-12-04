"""Open a folder in the file browser as an ordinary window, never maximized.

On Windows, File Explorer reopens in whatever state it was last closed in, so a folder opened with
QDesktopServices often fills the whole screen and hides RGB MoCap. Here Explorer is started, its new
window is found, restored from maximized and placed over the calling window at a moderate size.
Other systems use the desktop's own folder opener.
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

from PySide6.QtCore import QTimer, QUrl

# Fraction of the monitor's work area the folder window takes.
WINDOW_SHARE = (.55, .6)
FIND_TIMEOUT = 5.
FIND_INTERVAL = 100


def show_folder(folder, anchor=None, select=None):
    """Show `folder` (selecting the file `select` when given) in a normal-sized window near `anchor`."""
    folder = Path(folder)
    if sys.platform != 'win32':
        from PySide6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
        return
    before = set(_explorer_windows())
    target = Path(select) if select is not None and Path(select).exists() else None
    # One string: explorer.exe does not understand the quoting subprocess gives a "/select,<path>" argument.
    command = f'explorer.exe /select,"{target}"' if target else f'explorer.exe "{folder}"'
    try:
        subprocess.Popen(command, close_fds=True)
    except OSError:
        from PySide6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
        return
    anchor_handle = int(anchor.window().winId()) if anchor is not None else 0
    started = time.monotonic()
    title = folder.name.lower()

    def look():
        windows = _explorer_windows()
        new = [handle for handle in windows if handle not in before]
        # Explorer may reuse a window already showing this folder instead of opening another.
        reused = [handle for handle, text in windows.items() if text.lower() == title]
        found = new or reused
        if found:
            _place(found[0], anchor_handle)
        elif time.monotonic() - started < FIND_TIMEOUT:
            QTimer.singleShot(FIND_INTERVAL, look)
    QTimer.singleShot(FIND_INTERVAL, look)


def _explorer_windows():
    """Visible File Explorer windows: {handle: title}."""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    found = {}
    buffer = ctypes.create_unicode_buffer(512)

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(handle, _):
        user32.GetClassNameW(handle, buffer, 512)
        if buffer.value == 'CabinetWClass' and user32.IsWindowVisible(handle):
            user32.GetWindowTextW(handle, buffer, 512)
            found[int(handle)] = buffer.value
        return True
    user32.EnumWindows(visit, 0)
    return found


def _place(handle, anchor_handle):
    """Restore a maximized window and size it to part of the monitor, centred over the anchor window."""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32

    class MonitorInfo(ctypes.Structure):
        _fields_ = [('cbSize', wintypes.DWORD), ('rcMonitor', wintypes.RECT),
                    ('rcWork', wintypes.RECT), ('dwFlags', wintypes.DWORD)]
    SW_RESTORE, MONITOR_DEFAULTTONEAREST = 9, 2
    SWP_NOZORDER, SWP_NOACTIVATE = 0x0004, 0x0010
    if user32.IsZoomed(handle):
        user32.ShowWindow(handle, SW_RESTORE)
    reference = anchor_handle or handle
    info = MonitorInfo()
    info.cbSize = ctypes.sizeof(MonitorInfo)
    if not user32.GetMonitorInfoW(user32.MonitorFromWindow(reference, MONITOR_DEFAULTTONEAREST), ctypes.byref(info)):
        return
    work = info.rcWork
    work_width, work_height = work.right - work.left, work.bottom - work.top
    width, height = int(work_width * WINDOW_SHARE[0]), int(work_height * WINDOW_SHARE[1])
    rect = wintypes.RECT()
    if anchor_handle and user32.GetWindowRect(anchor_handle, ctypes.byref(rect)):
        centre_x, centre_y = (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2
    else:
        centre_x, centre_y = work.left + work_width // 2, work.top + work_height // 2
    left = min(max(work.left, centre_x - width // 2), work.right - width)
    top = min(max(work.top, centre_y - height // 2), work.bottom - height)
    # Window coordinates are physical pixels here; Qt 6 runs per-monitor DPI aware, as Explorer does.
    user32.SetWindowPos(handle, 0, left, top, width, height, SWP_NOZORDER | SWP_NOACTIVATE)
