"""Launch editable application code using the private common runtime."""
from pathlib import Path
import sys

root=Path(__file__).resolve().parent
sys.path.insert(0,str(root))
from tools.source_launch import configure, verify
configure(root)
from tools.session_lock import AppBusy, app_lock
from mocap.remote import settings, startup


def run(arguments):
    at_login = arguments == [startup.AT_LOGIN]
    background = at_login or arguments == [startup.BACKGROUND]
    if background:
        startup.write_to_log(root)
    saved = settings.load()
    backend = saved['mode'] == settings.BACKEND
    if at_login and not (backend and saved['backend']['autostart']):
        return 0
    if Path(sys.executable).name.lower() == 'pythonw.exe':
        startup.start_background(startup.AT_LOGIN)
        return 0
    try:
        with app_lock(root):
            try:
                verify(root)
            except RuntimeError as error:
                raise SystemExit(str(error)) from None
            # Backend Mode needs no console window, so it goes on without this one.
            if not backend or background or arguments:
                from mocap.team_runtime import activate
                activate(root, 'gui')
                from app import main
                code = main()
                if not startup.requested:
                    return code
    except AppBusy as error:
        if startup.show_running():
            print('RGB MoCap is already running in Backend Mode. Its window is open now.')
            return 0
        raise SystemExit(str(error)) from None
    print('Backend Mode runs in its own window and in the tray.')
    startup.start_background()
    return 0


raise SystemExit(run(sys.argv[1:]))
