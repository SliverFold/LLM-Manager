#!/usr/bin/env python3
"""LLM-Manager — native desktop window for the dashboard.

Opens the existing web UI in an OS window (pywebview). Not a re-implementation:
the window IS the dashboard, so every feature, language and update of the web
UI shows up here for free. Closes when the user closes the window; AppRun then
stops the Manager if this command started it.
"""
import argparse
import sys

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
