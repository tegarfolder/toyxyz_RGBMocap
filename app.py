from __future__ import annotations

import argparse
import sys
from pathlib import Path


def main():
    from mocap.portable_startup import configure_portable_environment
    configure_portable_environment()
    from mocap.runtime_limits import configure_preview_cpu
    configure_preview_cpu()
    parser = argparse.ArgumentParser()
    parser.add_argument("--video", type=Path)
    parser.add_argument("--project", type=Path)
    parser.add_argument("--smoke-screenshot", type=Path)
    parser.add_argument("--smoke-run-analysis", action="store_true")
    parser.add_argument("--smoke-playback-seconds", type=float, default=0)
    parser.add_argument("--smoke-report", type=Path)
    parser.add_argument("--smoke-camera-distance", type=float)
    parser.add_argument('--smoke-render-mode',choices=['raw','box','mixamo'],default='box',help=argparse.SUPPRESS)
    parser.add_argument('--smoke-bone-overlay',choices=['on','off'])
    # Used by mocap/remote/startup.py for Backend Mode.
    parser.add_argument('--background', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--at-login', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    # Give Windows a stable app identity so the taskbar uses the app icon.
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("toyxyz.RGBMoCap")
        except (AttributeError, OSError):
            pass
    from PySide6.QtWidgets import QApplication
    from PySide6.QtGui import QIcon, QSurfaceFormat
    from PySide6.QtCore import Qt, QTimer
    from mocap.display_check import SOFTWARE_NOTICE, needs_software
    from mocap.theme import configure_application, load_appearance
    # QOpenGLWidget's private FBO format does not configure the top-level
    # window's composition context. Avoid blocking input on that context's
    # default swap interval; camera redraws are paced in MotionView.
    surface = QSurfaceFormat.defaultFormat()
    surface.setSwapInterval(0)
    QSurfaceFormat.setDefaultFormat(surface)
    # An attribute, unlike QT_OPENGL, does not reach worker and export processes.
    software_drawing = needs_software()
    if software_drawing:
        QApplication.setAttribute(Qt.AA_UseSoftwareOpenGL)
    app = QApplication(sys.argv[:1])
    app.setWindowIcon(QIcon(str(Path(__file__).resolve().parent / "assets" / "rgbmocap-icon.png")))
    configure_application(app, *load_appearance())

    def create_window(remote=None):
        from mocap.gui import MainWindow
        window = MainWindow(args.video, remote)
        if software_drawing:
            window.log.append(SOFTWARE_NOTICE)
        window.bone_overlay.setChecked(args.smoke_bone_overlay=='on' if args.smoke_bone_overlay else args.smoke_render_mode!='raw')
        if args.project:
            window.load_project(args.project)
        app.aboutToQuit.connect(window.shutdown_preview)
        if not smoke:
            window.start_blender_stream()
        return window

    from mocap.remote import settings
    smoke = args.smoke_screenshot or args.smoke_run_analysis or args.smoke_playback_seconds
    if not smoke and settings.load()['mode'] == settings.BACKEND:
        from mocap.remote.backend_window import BackendWindow
        backend = BackendWindow(create_window)
        backend.start(visible=not args.at_login)
        if args.video or args.project:
            backend.open_app()
        return app.exec()
    window = create_window()
    window.show()
    if not args.smoke_screenshot:
        window.remote.start()
    if args.smoke_camera_distance is not None:
        window.motion_view.auto_fit = False
        window.motion_view.distance = max(0.4, min(80, args.smoke_camera_distance))
        window.motion_view.update()
    if args.smoke_playback_seconds:
        from mocap.playback_check import schedule_check
        schedule_check(window, args.smoke_playback_seconds, args.smoke_report or Path("playback_report.json"),
                       args.smoke_screenshot, app.quit)
    if args.smoke_screenshot and not args.smoke_run_analysis and not args.smoke_playback_seconds:
        def capture(success=True):
            args.smoke_screenshot.parent.mkdir(parents=True, exist_ok=True)
            from mocap.capture import capture_window
            capture_window(window).save(str(args.smoke_screenshot))
            app.exit(0 if success else 1)
        if args.smoke_report:
            from mocap.startup_check import schedule_check
            QTimer.singleShot(400, lambda: schedule_check(window, args.smoke_report, capture))
        else:
            QTimer.singleShot(800, capture)
    if args.smoke_run_analysis:
        import json
        from mocap.storage import atomic_json
        deadline = __import__('time').monotonic() + 180
        watchdog = QTimer()
        watchdog.setInterval(250)
        def verify():
            if not window.busy or __import__('time').monotonic() > deadline:
                success = not window.busy and not window.failed and window.project is not None and (window.project / 'keypoints.npz').exists()
                if window.busy:
                    window.cancel_job()
                if args.smoke_screenshot:
                    args.smoke_screenshot.parent.mkdir(parents=True, exist_ok=True)
                    window.grab().save(str(args.smoke_screenshot))
                    atomic_json(args.smoke_screenshot.with_suffix('.json'), {'success': success, 'status': window.status.text(), 'project': str(window.project)})
                app.exit(0 if success else 1)
        def start_test():
            window.run_analysis()
            watchdog.timeout.connect(verify)
            watchdog.start()
        QTimer.singleShot(200, start_test)
    code = app.exec()
    if smoke:
        from mocap.remote import startup
        startup.requested = False  # A check never leaves Backend Mode running.
    return code


if __name__ == "__main__":
    raise SystemExit(main())
