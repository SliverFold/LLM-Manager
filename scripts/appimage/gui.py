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

try:
    win = webview.create_window(
        a.title, a.url, width=a.width, height=a.height, resizable=True
    )
    webview.start()  # blocks until the window is closed
except Exception as e:  # noqa: BLE001
    print(f"Could not open the GUI window: {e}", file=sys.stderr)
    print("Try QT_QPA_PLATFORM=xcb (X11) or =wayland, depending on your session.",
          file=sys.stderr)
    sys.exit(1)
