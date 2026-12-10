#!/usr/bin/env python3
"""LLM-Manager — native desktop window for the dashboard.

Opens the existing web UI in an OS window (pywebview). Not a re-implementation:
the window IS the dashboard, so every feature, language and update of the web
UI shows up here for free. Closes when the user closes the window; AppRun then
stops the Manager if this command started it.
"""
import argparse
import sys

if "--first-run" in sys.argv:
    # First-launch question; the exit code is the choice (AppRun acts on it):
    # 0 = just run, 10 = menu+autostart, 11 = install as services.
    try:
        from PyQt6.QtWidgets import QApplication, QMessageBox
    except ImportError:
        print("Qt unavailable — skipping the first-run question.", file=sys.stderr)
        sys.exit(0)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    box = QMessageBox()
    box.setIcon(QMessageBox.Icon.Question)
    box.setWindowTitle("LLM Manager")
    box.setText("LLM Manager is installed and running.")
    box.setInformativeText(
        "How should it stay available?\n\n"
        "\u2022 Install as services \u2014 starts by itself at login (recommended)\n"
        "\u2022 Menu + autostart \u2014 app-menu icon, window opens at login\n"
        "\u2022 Just run \u2014 nothing kept; start the AppImage by hand"
    )
    svc = box.addButton("Install as services", QMessageBox.ButtonRole.AcceptRole)
    menu = box.addButton("Menu + autostart", QMessageBox.ButtonRole.ActionRole)
    box.addButton("Just run", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(svc)
    box.exec()
    clicked = box.clickedButton()
    sys.exit(11 if clicked is svc else 10 if clicked is menu else 0)

p = argparse.ArgumentParser()
p.add_argument("--url", required=True, help="dashboard URL to host")
p.add_argument("--title", default="LLM-Manager")
p.add_argument("--width", type=int, default=1360)
p.add_argument("--height", type=int, default=900)
a = p.parse_args()

try:
    import webview
except ImportError:
    print("GUI engine missing (expected $HOME_DIR/gui on PYTHONPATH).", file=sys.stderr)
    sys.exit(1)


def _style_qt_chrome():
    """QtWebEngine renders <select> popups and right-click menus as Qt
    widgets, not with page CSS — the dashboard's theme never reaches them.
    Out of the box that is a tiny unreadable black box on a white frame
    (v0.5.415 AppImage report: GPU pickers and other dropdowns). Style the
    Qt chrome once, app-wide: one fix covers every native popup in the app.
    The pywebview startup callback runs on a worker thread, so defer the
    Qt calls onto the GUI thread with QTimer."""
    try:
        try:
            from qtpy.QtCore import QTimer
            from qtpy.QtWidgets import QApplication
        except ImportError:
            from PyQt6.QtCore import QTimer
            from PyQt6.QtWidgets import QApplication
    except ImportError:
        return

    def apply():
        try:
            app = QApplication.instance()
            if app is None:
                return
            app.setStyle('Fusion')
            app.setStyleSheet(
                "QMenu { background-color:#26262e; color:#e6e6ee;"
                " border:1px solid #43434e; padding:6px; }"
                "QMenu::item { padding:7px 26px; font-size:14px; border-radius:6px; }"
                "QMenu::item:selected { background-color:#3d3d4c; }"
                "QMenu::item:disabled { color:#8a8a96; }"
                "QMenu::separator { height:1px; background:#43434e; margin:5px 8px; }"
                "QMenu::indicator { width:14px; height:14px; }"
                "QToolTip { background-color:#26262e; color:#e6e6ee;"
                " border:1px solid #43434e; padding:4px 8px; }"
            )
            print("[gui] native popups styled", flush=True)
        except Exception as e:  # styling must never take the window down
            print(f"[gui] could not style native popups: {e}", file=sys.stderr, flush=True)

    QTimer.singleShot(0, apply)


try:
    win = webview.create_window(
        a.title, a.url, width=a.width, height=a.height, resizable=True
    )
    webview.start(_style_qt_chrome)  # blocks until the window is closed
except Exception as e:  # noqa: BLE001
    print(f"Could not open the GUI window: {e}", file=sys.stderr)
    print("Try QT_QPA_PLATFORM=xcb (X11) or =wayland, depending on your session.",
          file=sys.stderr)
    sys.exit(1)
