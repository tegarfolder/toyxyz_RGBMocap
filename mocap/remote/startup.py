"""Run Backend Mode in the background: one process, its tray window and the login task.

Standard library only, because launch_source.py uses this before a runtime is active.
"""
import ctypes
from ctypes import wintypes
import hashlib
import os
import subprocess
import sys
import threading
from pathlib import Path

from ..paths import ROOT

TASK = 'RGB MoCap Backend'
AT_LOGIN = '--at-login'      # Started by the login task: stay in the tray.
BACKGROUND = '--background'  # Started without a console: show the small window.
LOG = 'cache/remote/backend.log'
DECLINED = 1223  # ERROR_CANCELLED: the administrator prompt was closed.

# Set when the main window closes but Backend Mode must go on. launch_source.py
# starts the background process after it has released the app lock.
requested = False


def start_background(how=BACKGROUND):
    """Start python.exe without a console window. The app accepts no other interpreter."""
    command = [str(Path(sys.executable).with_name('python.exe')), '-I', '-X', 'utf8', '-B', str(ROOT / 'launch_source.py'), how]
    subprocess.Popen(command, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     close_fds=True, creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)


def write_to_log(root=ROOT):
    """A process without a console keeps its messages and errors in a small file."""
    path = Path(root) / LOG
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        large = path.exists() and path.stat().st_size > 1024 ** 2
        sys.stdout = sys.stderr = path.open('w' if large else 'a', encoding='utf-8', errors='replace', buffering=1)
    except OSError:
        pass


# One process per installation -------------------------------------------------

def _kernel():
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateEventW.restype = kernel.OpenEventW.restype = wintypes.HANDLE
    kernel.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.SetEvent.argtypes = kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel


def _event_name():
    return 'Local\\RGBMoCap-' + hashlib.sha256(os.path.normcase(ROOT).encode()).hexdigest()[:24]


def when_started_again(call):
    """Call this from a thread whenever someone starts the app a second time."""
    kernel = _kernel()
    handle = kernel.CreateEventW(None, False, False, _event_name())

    def wait():
        while kernel.WaitForSingleObject(handle, 0xFFFFFFFF) == 0:
            try:
                call()
            except RuntimeError:
                return  # The window is gone; the app is ending.
    if handle:
        threading.Thread(target=wait, daemon=True, name='started-again').start()


def show_running():
    """Ask a running Backend Mode to show its window. False when there is none."""
    kernel = _kernel()
    handle = kernel.OpenEventW(2, False, _event_name())  # EVENT_MODIFY_STATE
    if not handle:
        return False
    ctypes.windll.user32.AllowSetForegroundWindow(0xFFFFFFFF)
    try:
        return bool(kernel.SetEvent(handle))
    finally:
        kernel.CloseHandle(handle)


# Start at login ----------------------------------------------------------------
# Some PCs let only an administrator add a login task. It always runs launch_source.py,
# which ends at once unless Backend Mode and its start option are on. So this is
# needed once, and later changes are ordinary settings. The task uses pythonw.exe,
# which shows no console, only to start the background process.

def user_name():
    size = wintypes.ULONG(512)
    buffer = ctypes.create_unicode_buffer(size.value)
    if ctypes.WinDLL('secur32').GetUserNameExW(2, buffer, ctypes.byref(size)):  # DOMAIN\user
        return buffer.value
    return os.environ['USERDOMAIN'] + '\\' + os.environ['USERNAME']


def task_script(user=None, root=ROOT, name=TASK):
    """PowerShell that adds the task for this user, with normal rights."""
    quote = lambda value: "'" + str(value).replace("'", "''") + "'"
    user = quote(user or user_name())
    return '; '.join((
        "$ErrorActionPreference='Stop'",
        f"$action=New-ScheduledTaskAction -Execute {quote(Path(root) / 'runtime' / 'pythonw.exe')} "
        f"-Argument '-I -X utf8 -B launch_source.py {AT_LOGIN}' -WorkingDirectory {quote(root)}",
        f'$trigger=New-ScheduledTaskTrigger -AtLogOn -User {user}',
        # No time limit (the default ends a task after 3 days) and normal priority (the default is low).
        '$settings=New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries '
        '-ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -Priority 5',
        f'$principal=New-ScheduledTaskPrincipal -UserId {user} -LogonType Interactive -RunLevel Limited',
        f'$null=Register-ScheduledTask -TaskName {quote(name)} -Action $action -Trigger $trigger -Settings $settings '
        '-Principal $principal -Force'))


def task_ready(name=TASK):
    """Whether the login task exists and starts this installation."""
    try:
        result = subprocess.run([_system('schtasks.exe'), '/Query', '/TN', name, '/XML'], capture_output=True,
                                timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return False
    from html import unescape
    folder = str(ROOT).encode('oem', 'replace').decode('oem')
    text = unescape(result.stdout.decode('oem', 'replace')).lower()
    return result.returncode == 0 and f'<workingdirectory>{folder.lower()}</workingdirectory>' in text


def _system(name):
    return str(Path(os.environ['SystemRoot']) / 'System32' / name)


class _Execute(ctypes.Structure):  # SHELLEXECUTEINFOW
    _fields_ = [('size', wintypes.DWORD), ('mask', wintypes.ULONG), ('window', wintypes.HWND), ('verb', wintypes.LPCWSTR),
                ('file', wintypes.LPCWSTR), ('parameters', wintypes.LPCWSTR), ('directory', wintypes.LPCWSTR),
                ('show', ctypes.c_int), ('instance', wintypes.HINSTANCE), ('list', ctypes.c_void_p),
                ('class_name', wintypes.LPCWSTR), ('class_key', wintypes.HKEY), ('hot_key', wintypes.DWORD),
                ('icon', wintypes.HANDLE), ('process', wintypes.HANDLE)]


POWERSHELL = 'WindowsPowerShell\\v1.0\\powershell.exe'


def add_task(window=0):
    """Add the login task, as administrator only if needed. Returns '' or the problem."""
    script = task_script()
    try:
        result = subprocess.run([_system(POWERSHELL), '-NoProfile', '-NonInteractive', '-Command', script],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode == 0:
            return ''
    except (OSError, subprocess.TimeoutExpired):
        pass
    return _add_as_administrator(script, window)


def _add_as_administrator(script, window):
    shell = ctypes.WinDLL('shell32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    info = _Execute(size=ctypes.sizeof(_Execute), mask=0x40 | 0x100, window=window, verb='runas',  # process handle, wait for it
                    file=_system(POWERSHELL), show=0,
                    parameters=f'-NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "{script}"')
    if not shell.ShellExecuteExW(ctypes.byref(info)):
        if ctypes.get_last_error() == DECLINED:
            return 'Administrator permission was not given.'
        return 'Windows could not ask for administrator permission.'
    code = wintypes.DWORD(1)
    kernel.WaitForSingleObject(info.process, 120000)
    kernel.GetExitCodeProcess(info.process, ctypes.byref(code))
    kernel.CloseHandle(info.process)
    return '' if code.value == 0 else 'Windows could not add the login task.'
