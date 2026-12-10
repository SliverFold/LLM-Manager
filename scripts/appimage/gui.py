#!/usr/bin/env python3
"""LLM-Manager — native desktop window for the dashboard.

Opens the existing web UI in an OS window (pywebview). Not a re-implementation:
the window IS the dashboard, so every feature, language and update of the web
UI shows up here for free. Closes when the user closes the window; AppRun then
stops the Manager if this command started it.
"""
import argparse
import os
import re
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

# QtWebEngineWidgets MUST be imported before any QCoreApplication exists
# (Qt hard requirement — importing it later raises ImportError). _style_qt_chrome()
# creates the QApplication, so this import runs first, at module level.
try:
    try:
        from qtpy.QtWebEngineWidgets import QWebEngineView  # noqa: F401
    except Exception:
        from PyQt6.QtWebEngineWidgets import QWebEngineView  # noqa: F401
except Exception:
    QWebEngineView = None  # non-Qt backend (GTK/WebView2) or missing wheel


# GUI diagnostics also land in logs/gui.log — the terminal is invisible when
# the window comes from a desktop entry, and "did the tab bar install?" is
# the first question in any pop-out report.
_LOGF = None
try:
    import pathlib
    _logdir = pathlib.Path(os.environ.get("HOME_DIR")
                           or (pathlib.Path.home() / ".local" / "share" / "llm-manager")
                           ).joinpath("logs")
    if _logdir.parent.is_dir():
        _logdir.mkdir(parents=True, exist_ok=True)
        _LOGF = open(_logdir / "gui.log", "a", encoding="utf-8", buffering=1)
except Exception:  # noqa: BLE001  logging is best-effort
    _LOGF = None


def _plog(msg: str) -> None:
    print(msg, flush=True)
    if _LOGF:
        try:
            import datetime
            _LOGF.write(f"[{datetime.datetime.now().isoformat(timespec='seconds')}] "
                        f"{msg}\n")
        except Exception:  # noqa: BLE001
            pass


def _style_qt_chrome():
    """QtWebEngine renders <select> popups and right-click menus as Qt
    widgets (QMenu), outside the page — the dashboard's theme never reaches
    them. Out of the box that is a tiny unreadable black box on a white
    frame (v0.5.415 AppImage report: GPU pickers and other dropdowns).
    pywebview's Qt backend reuses an existing QApplication, so create one
    here — on the MAIN thread — and style it app-wide before any window
    exists; one fix covers every native popup in the app. (Doing this from
    the pywebview startup callback fails silently: that callback runs on a
    worker thread, and Qt calls / QTimers started there never run.)"""
    try:
        try:
            from qtpy.QtWidgets import QApplication
        except ImportError:
            from PyQt6.QtWidgets import QApplication
    except ImportError:  # non-Qt backend (GTK/WebView2) — no Qt chrome to style
        return
    app = QApplication.instance() or QApplication(sys.argv[:1])
    global _qapp_keep
    _qapp_keep = app  # GC-ing this QApplication kills the thread's event
    # dispatcher; QTimers from the webui bridge would then target a dead one
    try:
        app.setStyle("Fusion")
    except Exception:  # noqa: BLE001  unknown style name — keep default
        pass
    # QtWebEngine paints its <select> popups with the application PALETTE,
    # ignoring stylesheets (Qt >= 6.7 draws them itself, not as QMenu) — so
    # set a theme palette app-wide, plus a QSS for real QMenus (context menus).
    _apply_chrome_theme(app, dark=True)
    _plog("[gui] native popups styled")


def _apply_chrome_theme(app, dark):
    """Palette + QMenu/QToolTip QSS for the Qt chrome (popups, menus).
    Launcher.set_theme re-runs this when the frontend pushes its theme."""
    try:
        try:
            from qtpy.QtGui import QColor, QPalette
        except ImportError:
            from PyQt6.QtGui import QColor, QPalette
        if dark:
            roles = {
                "Window": "#26262e", "WindowText": "#e6e6ee",
                "Base": "#1e1e26", "AlternateBase": "#2c2c36",
                "Text": "#e6e6ee", "Button": "#2c2c36",
                "ButtonText": "#e6e6ee", "Highlight": "#4b4b6a",
                "HighlightedText": "#f0f0f6", "ToolTipBase": "#26262e",
                "ToolTipText": "#e6e6ee", "PlaceholderText": "#8a8a96",
            }
            menu = ("QMenu { background-color:#26262e; color:#e6e6ee;"
                    " border:1px solid #43434e; padding:6px; }"
                    "QMenu::item { padding:7px 26px; font-size:14px;"
                    " border-radius:6px; }"
                    "QMenu::item:selected { background-color:#3d3d4c; }"
                    "QMenu::item:disabled { color:#8a8a96; }"
                    "QMenu::separator { height:1px; background:#43434e;"
                    " margin:5px 8px; }"
                    "QMenu::indicator { width:14px; height:14px; }"
                    "QToolTip { background-color:#26262e; color:#e6e6ee;"
                    " border:1px solid #43434e; padding:4px 8px; }")
        else:
            roles = {
                "Window": "#f4f5f7", "WindowText": "#1b1e24",
                "Base": "#ffffff", "AlternateBase": "#eceef2",
                "Text": "#1b1e24", "Button": "#eceef2",
                "ButtonText": "#1b1e24", "Highlight": "#2f6fed",
                "HighlightedText": "#ffffff", "ToolTipBase": "#ffffff",
                "ToolTipText": "#1b1e24", "PlaceholderText": "#6b7280",
            }
            menu = ("QMenu { background-color:#ffffff; color:#1b1e24;"
                    " border:1px solid #d5d9e0; padding:6px; }"
                    "QMenu::item { padding:7px 26px; font-size:14px;"
                    " border-radius:6px; }"
                    "QMenu::item:selected { background-color:#e9edf3; }"
                    "QMenu::item:disabled { color:#9aa0ab; }"
                    "QMenu::separator { height:1px; background:#d5d9e0;"
                    " margin:5px 8px; }"
                    "QMenu::indicator { width:14px; height:14px; }"
                    "QToolTip { background-color:#ffffff; color:#1b1e24;"
                    " border:1px solid #d5d9e0; padding:4px 8px; }")
        pal = app.palette()
        for role, colour in roles.items():
            pal.setColor(getattr(QPalette.ColorRole, role), QColor(colour))
        app.setPalette(pal)
        app.setStyleSheet(menu)
    except Exception as e:  # noqa: BLE001
        print(f"[gui] could not set chrome theme: {e}", file=sys.stderr,
              flush=True)


def _webui_bridge():
    """js_api object exposed to the page as window.pywebview.api.

    open_webui(url, title): open another local web UI (ComfyUI, Hermes
    webapp, any service UI) as a TAB OF THIS WINDOW — a real Qt tab bar at
    the top, the dashboard staying tab 0. The Hermes webapp sends
    ``frame-ancestors 'none'`` so an in-page iframe is refused; Qt tabs are
    full views, not frames, and they also keep their session alive while
    hidden. If the tab bar cannot be installed (non-Qt backend, unexpected
    pywebview internals) it degrades to the old separate extra windows.
    js_api calls arrive on pywebview's HTTP thread; Qt widgets must be
    created on the MAIN thread (same trap as the popup-styling no-op) — so
    the bridge only queues a queued-connection invoke onto a QObject that
    lives on the main thread. Only loopback (or the dashboard's own host)
    may be opened: the bridge is page-callable, and the dashboard should
    never be baited into rendering some remote site inside the app.
    """
    from urllib.parse import urlsplit
    dash_host = urlsplit(a.url).hostname or ""
    if QWebEngineView is None:  # page falls back to window.open
        class _NoQt:
            def open_webui(self, url, title=""):  # noqa: ARG002
                return False

            def copy_text(self, text):  # noqa: ARG002
                return False
        return _NoQt()
    view_cls = QWebEngineView  # narrowed: guard above ruled out None

    _prof_cache = []

    def _web_profile():
        """One persistent QWebEngineProfile for every webui tab.

        The default profile is off-the-record: no disk cache, so each tab
        open (and every app restart) re-fetches and re-parses the full
        Next.js bundle of the hosted UI. A named profile points Chromium's
        HTTP cache, cookies and localStorage at $HOME_DIR/webcache/tabs,
        which makes tab opens and re-launches markedly snappier."""
        if _prof_cache:
            return _prof_cache[0]
        try:
            try:
                from qtpy.QtWebEngineCore import QWebEngineProfile
            except Exception:  # noqa: BLE001
                from PyQt6.QtWebEngineCore import QWebEngineProfile
            home = pathlib.Path(os.environ.get("HOME_DIR")
                                or "~/.local/share/llm-manager").expanduser()
            store = home / "webcache" / "tabs"
            store.mkdir(parents=True, exist_ok=True)
            prof = QWebEngineProfile("llm-manager-webtabs")
            prof.setPersistentStoragePath(str(store))
            _prof_cache.append(prof)  # must outlive the views
            return prof
        except Exception as e:  # noqa: BLE001
            _plog(f"[gui] persistent tab profile unavailable: {e}")
            return None

    def _page_bg():
        try:
            from qtpy.QtGui import QColor
        except Exception:  # noqa: BLE001
            from PyQt6.QtGui import QColor
        return QColor("#0f1115")  # the dashboard's dark canvas

    _PAGE_BG = _page_bg()

    def _follow_dark(view):
        """QtWebEngine always reports prefers-color-scheme: light, but the
        opened UIs (Hermes webui verified) derive their theme from
        matchMedia. The frontend tags dark-opened URLs with theme=dark;
        spoof the scheme (and pre-apply .dark) before any page JS runs so
        the tab matches the dashboard. Verified end to end: the webui
        renders its exact dark canvas."""
        try:
            try:
                from qtpy.QtWebEngineCore import QWebEngineScript
            except Exception:  # noqa: BLE001
                from PyQt6.QtWebEngineCore import QWebEngineScript
            src = (
                "(() => { const P='prefers-color-scheme';"
                "const mm = window.matchMedia.bind(window);"
                "window.matchMedia = q => String(q).includes(P) ? {"
                "matches:true, media:String(q), onchange:null,"
                "addEventListener(){}, removeEventListener(){},"
                "addListener(){}, removeListener(){}"
                "} : mm(q);"
                "const go = () => document.documentElement"
                " && document.documentElement.classList.add('dark');"
                "go(); document.addEventListener('DOMContentLoaded', go); })()"
            )
            s = QWebEngineScript()
            s.setName("lm-theme-follow")
            s.setSourceCode(src)
            ip = getattr(QWebEngineScript.InjectionPoint, "DocumentCreation", None)
            if hasattr(s, "setInjectionPoint"):
                s.setInjectionPoint(ip)
            else:  # older bindings
                s.setInjectionPoints(ip)
            s.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
            view.page().scripts().insert(s)
        except Exception as e:  # noqa: BLE001
            _plog(f"[gui] theme follow failed: {e}")

    def _grant_clipboard(view):
        """QtWebEngine denies navigator.clipboard.writeText with
        NotAllowedError (or hangs the promise forever) because the page's
        clipboard-sanitized-write permission request is never answered.
        Qt >= 6.8 exposes the request (QWebEnginePermission): auto-grant
        clipboard for every page — main view and webtabs alike. Older
        bindings lack the signal; the frontend's bridge fallback
        (pywebview.api.copy_text) covers those."""
        try:
            try:
                from qtpy.QtWebEngineCore import QWebEnginePermission
            except Exception:  # noqa: BLE001
                from PyQt6.QtWebEngineCore import QWebEnginePermission
            page = view.page()
            signal = getattr(page, "permissionRequested", None)
            if signal is None:
                return

            def _on_perm(perm):
                try:
                    _plog(f"[gui] permission request type={perm.permissionType()!r}")
                    if (perm.permissionType() ==
                            QWebEnginePermission.PermissionType.ClipboardReadWrite):
                        perm.grant()
                        _plog("[gui] clipboard permission granted")
                except Exception as e:  # noqa: BLE001
                    _plog(f"[gui] perm handler failed: {e}")

            signal.connect(_on_perm)
            _plog("[gui] clipboard auto-grant wired")
            # pywebview's legacy featurePermissionRequested handler passes an
            # int into setFeaturePermission on Qt6 bindings — the slot raises
            # a TypeError and PyQt aborts the process. Detach it; the modern
            # permissionRequested handler above covers clipboard, everything
            # else stays at Qt's default (denied).
            legacy = getattr(page, "featurePermissionRequested", None)
            if legacy is not None:
                try:
                    legacy.disconnect()
                except (TypeError, RuntimeError):
                    pass
        except Exception as e:  # noqa: BLE001
            _plog(f"[gui] clipboard auto-grant unavailable: {e}")

    try:
        try:
            from qtpy.QtCore import (Q_ARG, QEvent, QMetaObject, QObject, Qt,
                                     QTimer, QUrl, pyqtSignal, pyqtSlot)
            from qtpy.QtWidgets import QMainWindow, QTabBar, QTabWidget
        except ImportError:
            from PyQt6.QtCore import (Q_ARG, QEvent, QMetaObject, QObject, Qt,
                                      QTimer, QUrl, pyqtSignal, pyqtSlot)
            from PyQt6.QtWidgets import QMainWindow, QTabBar, QTabWidget
    except Exception:
        class _NoQt:
            def open_webui(self, url, title=""):  # noqa: ARG002
                return False

            def copy_text(self, text):  # noqa: ARG002
                return False
        return _NoQt()

    windows = {}  # url -> QMainWindow (legacy fallback, reuse + keep refs)

    class Launcher(QObject):
        # Fired from the service-toggle worker thread when AppRun finishes;
        # Qt queues it onto the GUI thread for the button refresh.
        _svc_done = pyqtSignal()

        def __init__(self):
            super().__init__()
            self.tabs = None       # QTabWidget once installed over the dashboard
            self.home = None       # the dashboard's own WebView (never closable)
            self.host = None       # the QMainWindow hosting the tab widget
            self.webtabs = {}      # netloc -> QWebEngineView (one tab per host)
            self.svc_btn = None    # floating pill: toggle installed services
            self.svc_busy = False
            # Qt chrome cannot see the page's CSS, so the frontend pushes its
            # theme through the bridge (Bridge.set_theme); meanwhile the dark
            # canvas default matches _page_bg's pre-paint colour.
            self.theme = "dark"

        # -- tab bar -------------------------------------------------------
        def _style_tabs(self):
            """Theme-aware tab bar: pill tabs floating on the dashboard's
            own canvas colour, no hard boxes — the bar disappears into the
            page and only the selected pill carries an accent underline.
            Colours mirror the frontend's globals.css (oklch tokens
            flattened to sRGB). Qt palette + menus follow via
            _apply_chrome_theme so popups match too."""
            if self.tabs is None:
                return
            dark = self.theme == "dark"
            if dark:
                canvas, hover, sel = "#101219", "#1d1f28", "#2f3140"
                fg, fg_sel, accent = "#8f94a3", "#eef1f6", "#4f79f6"
            else:
                canvas, hover, sel = "#fafaf8", "#e8eaef", "#ffffff"
                fg, fg_sel, accent = "#616673", "#16181d", "#2f6fed"
            # QTabWidget/QMainWindow are subclassed QWidgets: QSS background
            # on them is a no-op without WA_StyledBackground, and palette
            # propagation across pywebview's threads is unreliable — paint
            # the canvas explicitly at widget level.
            try:
                try:
                    from qtpy.QtGui import QColor
                    from qtpy.QtWidgets import QPalette
                except ImportError:
                    from PyQt6.QtGui import QColor
                    from PyQt6.QtWidgets import QPalette
                for w in (self.tabs, self.host):
                    if w is None:
                        continue
                    pal = w.palette()
                    pal.setColor(QPalette.ColorRole.Window, QColor(canvas))
                    w.setPalette(pal)
                    w.setAutoFillBackground(True)
            except Exception:  # noqa: BLE001
                pass
            self.tabs.setStyleSheet(
                f"QTabWidget {{ background: {canvas}; }}"
                f"QTabWidget::pane {{ border: none; }}"
                f"QTabBar {{ background: {canvas}; }}"
                f"QTabBar::tab {{ background: transparent; color: {fg};"
                f" padding: 9px 26px; margin: 5px 3px 4px 0;"
                " min-width: 96px; border: none;"
                " border-bottom: 2px solid transparent;"
                " border-top-left-radius: 10px; border-top-right-radius: 10px;"
                " font-weight: 500; }"
                f"QTabBar::tab:hover {{ background: {hover}; }}"
                f"QTabBar::tab:selected {{ background: {sel};"
                f" color: {fg_sel}; border-bottom: 2px solid {accent}; }}"
                "QTabBar::close-button { subcontrol-position: right;"
                " margin: 0 4px; }")

        @pyqtSlot(str)
        def copy_clip(self, text):
            """Native clipboard write for the page's Copy buttons.
            QtWebEngine denies BOTH page-side clipboard APIs (writeText
            rejects or hangs, execCommand('copy') returns false), so the
            only reliable path inside the window is Qt itself."""
            try:
                try:
                    from qtpy.QtWidgets import QApplication
                except ImportError:
                    from PyQt6.QtWidgets import QApplication
                QApplication.clipboard().setText(str(text))
            except Exception as e:  # noqa: BLE001
                _plog(f"[gui] clipboard bridge failed: {e}")

        @pyqtSlot(str)
        def set_theme(self, mode):
            mode = str(mode)
            self.theme = mode if mode in ("dark", "light") else "dark"
            self._style_tabs()
            if self.svc_btn is not None:
                self._service_paint(getattr(self, "_svc_st", None) or {})
            try:  # popups/menus/palette follow too
                try:
                    from qtpy.QtWidgets import QApplication
                except ImportError:
                    from PyQt6.QtWidgets import QApplication
                app = QApplication.instance()
                if app is not None:
                    _apply_chrome_theme(app, dark=self.theme == "dark")
            except Exception:  # noqa: BLE001
                pass
            _plog(f"[gui] tab bar themed: {self.theme}")

        def watch_for_window(self):
            """Poll for pywebview's Qt BrowserView, then tabify the window."""
            try:
                from webview.platforms.qt import BrowserView
                insts = list(BrowserView.instances.values())
            except Exception:
                insts = []
            if insts:
                self._tabify(insts[0])
            else:
                QTimer.singleShot(150, self.watch_for_window)

        def _tabify(self, host_window):
            try:
                home = host_window.takeCentralWidget()
                if home is None:
                    return
                tabs = QTabWidget(host_window)
                tabs.setDocumentMode(True)
                tabs.setTabsClosable(True)
                tabs.setMovable(True)
                tabs.setTabBarAutoHide(True)   # bar appears once a 2nd tab opens
                tabs.addTab(home, "Manager")
                tabs.tabBar().setTabButton(0, QTabBar.RightSide, None)  # permanent
                try:
                    tabs.tabBar().setDrawBase(False)  # no Fusion baseline
                except Exception:  # noqa: BLE001
                    pass
                self.host = host_window
                self.home = home
                _grant_clipboard(home)
                self.tabs = tabs
                self._style_tabs()
                tabs.tabCloseRequested.connect(self._close)
                host_window.setCentralWidget(tabs)
                try:
                    self._service_switch()
                except Exception as e:  # noqa: BLE001
                    _plog(f"[gui] service switch unavailable: {e}")
                _plog("[gui] tab bar installed over the dashboard")
            except Exception as e:  # noqa: BLE001
                _plog(f"[gui] tabify failed, using extra windows: {e}")

        def _close(self, i):
            w = self.tabs.widget(i)
            if w is self.home:
                return  # the Manager tab is permanent
            for k, v in list(self.webtabs.items()):
                if v is w:
                    del self.webtabs[k]
            self.tabs.removeTab(i)
            w.deleteLater()

        # -- installed-Manager switch --------------------------------------
        # When this machine also has a classic/install-service Manager
        # installed as user services, a floating pill bottom-left swaps
        # between the two ways of running it:
        #   ON  = the services start at login and this window attaches
        #         to them (Manager keeps running with the window closed)
        #   OFF = nothing at login; this AppImage runs its own Manager
        # The pill sits on the QMainWindow, not the tab bar: the tab bar
        # auto-hides while only the Manager tab is open. Hovering shows
        # the explanation (QToolTip, themed by _apply_chrome_theme); the
        # click shells out to "AppRun service on|off" so the GUI and a
        # terminal share exactly one switch.
        def _appcmd(self):
            d = os.environ.get("APPDIR") or ""
            p = os.path.join(d, "AppRun") if d else ""
            if p and os.access(p, os.X_OK):
                return p
            img = os.environ.get("APPIMAGE") or ""
            return img if img and os.access(img, os.X_OK) else None

        def _service_status(self, cmd):
            import subprocess
            try:
                out = subprocess.run([cmd, "service", "status"],
                                     capture_output=True, text=True,
                                     timeout=30).stdout
            except Exception as e:  # noqa: BLE001
                _plog(f"[gui] service probe failed: {e}")
                return None
            st = {}
            for line in out.splitlines():
                for tok in line.split():
                    if "=" in tok:
                        k, v = tok.split("=", 1)
                        st[k] = v
            return st or None

        def _service_switch(self):
            cmd = self._appcmd()
            if cmd is None:
                return
            st = self._service_status(cmd)
            if not st or st.get("installed") != "1":
                return
            try:
                from qtpy.QtCore import Qt
                from qtpy.QtWidgets import QPushButton
            except ImportError:
                from PyQt6.QtCore import Qt
                from PyQt6.QtWidgets import QPushButton
            btn = QPushButton("", self.host)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda: self._service_toggle(cmd, btn))
            self.svc_btn = btn
            self._svc_done.connect(lambda: self._service_refresh(cmd, btn))
            self._service_paint(st)
            self._service_place()
            btn.show()
            btn.raise_()
            self.host.installEventFilter(self)
            _plog(f"[gui] service switch installed: {st}")

        def _service_refresh(self, cmd, btn):
            btn.setEnabled(True)
            self._service_paint(self._service_status(cmd) or {})
            # The switch restarted the frontend against a new backend;
            # the page is showing a dead connection — repaint it.
            QTimer.singleShot(1200, self._reload_home)

        def _reload_home(self):
            try:
                if self.home is not None and QWebEngineView is not None:
                    view = self.home.findChild(QWebEngineView)
                    if view is not None:
                        view.reload()
            except Exception as e:  # noqa: BLE001
                _plog(f"[gui] home reload after switch failed: {e}")

        def _service_paint(self, st):
            btn = self.svc_btn
            if btn is None:
                return
            on = st.get("enabled", "") == "enabled"
            btn.setEnabled(True)
            btn.setText("Manager service: on" if on
                        else "Manager service: off")
            swap = ("Switching restarts this window's backend (a few "
                    "seconds); model services keep running either way.")
            if on:
                btn.setToolTip(
                    "<b>Installed Manager service: ON</b><br>"
                    "The installed Manager starts at login, and this "
                    "AppImage attaches to it.<br>"
                    "Click to go AppImage-only: the services stop, "
                    "nothing starts at login, and this AppImage runs "
                    "its own Manager.<br>" + swap)
            else:
                btn.setToolTip(
                    "<b>Installed Manager service: OFF</b><br>"
                    "Nothing starts at login; this AppImage runs its "
                    "own Manager.<br>"
                    "Click to use the installed services instead: the "
                    "Manager starts now and at login, and this window "
                    "attaches to it.<br>" + swap)
            dark = self.theme == "dark"
            fg, bg, bd, hv = (("rgba(201,204,214,0.85)", "rgba(34,36,46,0.8)",
                               "#343746", "#2f3140") if dark else
                              (("rgba(58,63,74,0.85)", "rgba(242,243,246,0.85)",
                                "#d7dae1", "#e8eaef")))
            btn.setStyleSheet(
                f"QPushButton {{ background: {bg}; color: {fg};"
                f" border: 1px solid {bd}; border-radius: 10px;"
                " padding: 4px 12px; font-weight: 500; }"
                f"QPushButton:hover {{ background: {hv}; }}"
                "QPushButton:disabled { color: #9aa0ad; }")
            btn.adjustSize()

        def _service_place(self):
            btn = self.svc_btn
            if btn is None or self.host is None:
                return
            btn.adjustSize()
            btn.move(14, max(0, self.host.height() - btn.height() - 16))
            btn.raise_()

        def _service_toggle(self, cmd, btn):
            import subprocess
            import threading
            if self.svc_busy:
                return
            self.svc_busy = True
            target = "off" if btn.text().endswith(": on") else "on"
            btn.setEnabled(False)
            btn.setText(f"switching service {target} ...")
            btn.adjustSize()

            def work():
                try:
                    r = subprocess.run([cmd, "service", target],
                                       capture_output=True, text=True,
                                       timeout=300)
                    _plog(f"[gui] service {target}: rc={r.returncode} "
                          f"{(r.stdout or r.stderr or '').strip()[:150]}")
                except Exception as e:  # noqa: BLE001
                    _plog(f"[gui] service {target} failed: {e}")
                self.svc_busy = False
                self._svc_done.emit()

            threading.Thread(target=work, daemon=True).start()

        def eventFilter(self, obj, event):
            # keep the pill pinned bottom-left while the window resizes
            if obj is self.host and event.type() == QEvent.Type.Resize:
                self._service_place()
            return super().eventFilter(obj, event)

        # -- opening -------------------------------------------------------
        @pyqtSlot(str, str)
        def open(self, url, title):
            o = urlsplit(url)
            host = o.hostname or ""
            if o.scheme not in ("http", "https") or not (
                host in ("localhost", "127.0.0.1", "::1") or host == dash_host
            ):
                _plog(f"[gui] refused non-local webui url: {url}")
                return
            if self.tabs is not None:
                # One tab per webui HOST, except Hermes webapp links, which
                # carry their chat profile in the launch fragment
                # (...launch#ticket=..&query=%3Fprofile%3D<name>..). The
                # profile is the engine binding (strata_* -> Strata,
                # lmstudio_* -> LM Studio), so each engine's chat gets its
                # own titled tab; re-clicking the same engine re-focuses its
                # live tab instead of reloading a fresh launch ticket.
                key = o.netloc
                m = re.search(r"profile(?:%3D|=)([A-Za-z0-9][A-Za-z0-9._-]*)",
                              (o.fragment or "") + "&" + (o.query or ""))
                if m:
                    key = (o.netloc, m.group(1))
                view = self.webtabs.get(key)
                if view is not None:
                    self.tabs.setCurrentWidget(view)  # live session, no reload
                    return
                # URL theme tag (older frontends / set_theme not yet called)
                if "theme%3Ddark" in url or "theme=dark" in url:
                    self.set_theme("dark")
                elif "theme%3Dlight" in url or "theme=light" in url:
                    self.set_theme("light")
                _prof = _web_profile()
                try:
                    view = view_cls(_prof) if _prof else view_cls()
                except TypeError:  # bindings without the (profile) ctor
                    view = view_cls()
                try:  # page canvas while it paints (avoids a wrong-theme flash)
                    from qtpy.QtGui import QColor
                except Exception:  # noqa: BLE001
                    from PyQt6.QtGui import QColor
                try:
                    view.setBackgroundColor(QColor(
                        "#f9f9f9" if self.theme == "light" else "#0f1115"))
                except Exception:  # noqa: BLE001
                    pass
                if "theme%3Ddark" in url or "theme=dark" in url:
                    _follow_dark(view)
                _grant_clipboard(view)
                self.tabs.addTab(view, title or host)
                self.tabs.setCurrentWidget(view)
                view.load(QUrl(url))
                self.webtabs[key] = view
                _plog(f"[gui] webui tab opened (title={title or host!r}, key={key!r}): {url}")
                return
            # fallback: the old extra-window behaviour
            w = windows.get(url)
            if w is not None:
                try:
                    w.raise_()
                    w.activateWindow()
                except RuntimeError:  # closed between destroy and GC
                    windows.pop(url, None)
                else:
                    return
            w = QMainWindow()
            _prof = _web_profile()
            try:
                view = view_cls(_prof, w) if _prof else view_cls(w)
            except TypeError:  # bindings without the (profile, parent) ctor
                view = view_cls(w)
            try:
                view.setBackgroundColor(_PAGE_BG)
            except Exception:  # noqa: BLE001
                pass
            if "theme%3Ddark" in url or "theme=dark" in url:
                _follow_dark(view)
            _grant_clipboard(view)
            w.setCentralWidget(view)
            w.setWindowTitle(title or url)
            w.resize(1200, 800)
            w.destroyed.connect(lambda: windows.pop(url, None))
            windows[url] = w
            view.load(QUrl(url))
            w.show()
            _plog(f"[gui] webui window opened: {url}")

    launcher = Launcher()  # created on the main thread -> queued slots run there
    QTimer.singleShot(100, launcher.watch_for_window)

    # Self-test hook (CI/offscreen): open a tab after startup and snapshot
    # the window. Never set in normal use.
    test_url = os.environ.get("LM_GUI_TEST_OPEN")
    if test_url:
                # Drive the real surface the dashboard button uses — page JS calling
        # window.pywebview.api.open_webui — so a failure in bridge injection
        # shows up here instead of hiding behind a direct launcher.open().
        # evaluate_js blocks waiting for the page, so run it off the Qt
        # main thread.
        def _via_page():
            w = globals().get("win")
            try:
                r = w.evaluate_js(
                    "window.pywebview?.api?.open_webui"
                    f" ? window.pywebview.api.open_webui({test_url!r}, 'Test tab')"
                    ": 'NO_BRIDGE'")
                _plog(f"[gui] page-bridge test -> {r}")
            except Exception as e:  # noqa: BLE001
                _plog(f"[gui] page-bridge test failed: {e}")

        def _fire():
            import threading
            threading.Thread(target=_via_page, daemon=True).start()
        QTimer.singleShot(3000, _fire)
        shot = os.environ.get("LM_GUI_TEST_SHOT")
        if shot:
            def _snap():
                try:
                    from webview.platforms.qt import BrowserView
                    inst = list(BrowserView.instances.values())[0]
                    # grab the whole window, not just the page: the tab
                    # bar and the service pill live on the host chrome
                    (launcher.host or inst).grab().save(shot)
                    _plog(f"[gui] test screenshot -> {shot}")
                except Exception as e:  # noqa: BLE001
                    _plog(f"[gui] test screenshot failed: {e}")
            QTimer.singleShot(8000, _snap)

    class Bridge:
        def open_webui(self, url, title=""):
            if not str(url).startswith(("http://", "https://")):
                return False
            QMetaObject.invokeMethod(
                launcher, "open", Qt.ConnectionType.QueuedConnection,
                Q_ARG(str, str(url)), Q_ARG(str, str(title or "")))
            return True

        def set_theme(self, mode):
            """Frontend pushes its light/dark so the Qt tab bar restyles."""
            if str(mode) not in ("dark", "light"):
                return False
            QMetaObject.invokeMethod(
                launcher, "set_theme", Qt.ConnectionType.QueuedConnection,
                Q_ARG(str, str(mode)))
            return True

        def copy_text(self, text):
            """Page-callable clipboard write (see Launcher.copy_clip)."""
            QMetaObject.invokeMethod(
                launcher, "copy_clip", Qt.ConnectionType.QueuedConnection,
                Q_ARG(str, str(text)))
            return True

    return Bridge()


try:
    _style_qt_chrome()
    # Persistent profile for the dashboard itself: pywebview defaults to
    # private mode (off-the-record) which throws away Chromium's disk cache,
    # cookies and localStorage on every launch. Pointing it at the data home
    # makes window starts reuse cached bundles instead of re-fetching and
    # re-parsing the whole dashboard.
    _home = pathlib.Path(os.environ.get("HOME_DIR")
                         or "~/.local/share/llm-manager").expanduser()
    (_home / "webcache" / "main").mkdir(parents=True, exist_ok=True)
    win = webview.create_window(
        a.title, a.url, width=a.width, height=a.height, resizable=True,
        js_api=_webui_bridge(),
    )
    webview.start(private_mode=False,
                  storage_path=str(_home / "webcache" / "main"))  # blocks
except Exception as e:  # noqa: BLE001
    print(f"Could not open the GUI window: {e}", file=sys.stderr)
    print("Try QT_QPA_PLATFORM=xcb (X11) or =wayland, depending on your session.",
          file=sys.stderr)
    sys.exit(1)