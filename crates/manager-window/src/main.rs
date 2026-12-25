//! LLM-Manager — native desktop window for the dashboard (Phase-B).
//!
//! The window hosts the existing web UI (Tauri/WebKitGTK instead of
//! pywebview+QtWebEngine — Qt ships its own Chromium and is the single
//! biggest RAM item when the GUI is open). Like gui.py this is NOT a
//! re-implementation: the window IS the dashboard.
//!
//! The frontend talks to the shell through `window.pywebview.api.*`
//! (open-webui.ts, clipboard.ts, theme-toggle.tsx, updater-button.tsx).
//! We provide the exact same surface by injecting a compatibility shim
//! BEFORE the page runs (initialization_script), mapping each call onto a
//! Tauri command — so no frontend changes are needed, and the shim is even
//! available earlier than pywebview's async injection was.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::sync::atomic::{AtomicU32, Ordering};

use tauri::webview::WebviewWindowBuilder;
use tauri::{Manager, Theme, WebviewUrl, WebviewWindow};

struct Args {
    url: String,
    title: String,
    width: f64,
    height: f64,
    appimage: bool,
    serve: bool,
    port: u16,
}

fn parse_args() -> Args {
    let argv: Vec<String> = std::env::args().collect();
    let mut a = Args {
        url: String::new(),
        title: "LLM-Manager".into(),
        width: 1360.0,
        height: 900.0,
        appimage: false,
        serve: false,
        port: 3000,
    };
    let mut i = 1;
    while i < argv.len() {
        let flag = argv[i].as_str();
        let norm = flag.replace('_', "-");
        match norm.as_str() {
            "--url" => {
                a.url = argv.get(i + 1).cloned().unwrap_or_default();
                i += 2;
                continue;
            }
            "--title" => {
                a.title = argv.get(i + 1).cloned().unwrap_or(std::mem::take(&mut a.title));
                i += 2;
                continue;
            }
            "--width" => {
                a.width = argv.get(i + 1).and_then(|v| v.parse().ok()).unwrap_or(a.width);
                i += 2;
                continue;
            }
            "--height" => {
                a.height = argv.get(i + 1).and_then(|v| v.parse().ok()).unwrap_or(a.height);
                i += 2;
                continue;
            }
            "--port" => {
                a.port = argv.get(i + 1).and_then(|v| v.parse().ok()).unwrap_or(a.port);
                i += 2;
                continue;
            }
            "--appimage" => a.appimage = true,
            "--serve" => a.serve = true,
            "--help" | "-h" => {
                eprintln!(
                    "usage: manager-window --url URL [--title T] [--width W] [--height H]\n\
                    \x20            [--serve [--port N]] [--appimage]\n\
                    \x20  --serve spawns the sibling `manager shell` backend before opening\n\
                    \x20  the window (AppImage single-entry mode; backend dies with window)."
                );
                std::process::exit(0);
            }
            _ => {}
        }
        i += 1;
    }
    if a.url.is_empty() {
        eprintln!("manager-window: --url is required");
        std::process::exit(2);
    }
    a
}

/// Injected before any page script runs. Reconstructs the pywebview bridge
/// contract the frontend already speaks (see frontend/lib/open-webui.ts):
/// `window.pywebview.api.*` plus the `pywebviewready` event.
const BRIDGE_SHIM: &str = r#"
(function () {
  if (window.pywebview && window.pywebview.api) return; // real pywebview wins
  var invoke = function (cmd, args) {
    try {
      return window.__TAURI__.core.invoke(cmd, args || {});
    } catch (e) {
      return Promise.reject(e);
    }
  };
  window.pywebview = window.pywebview || {};
  window.pywebview.api = {
    app_kind: function () { return invoke('app_kind'); },
    copy_text: function (t) { return invoke('copy_text', { text: String(t == null ? '' : t) }); },
    open_webui: function (u, ti) { return invoke('open_webui', { url: String(u || ''), title: String(ti || '') }); },
    open_external: function (u) { return invoke('open_external', { url: String(u || '') }); },
    set_theme: function (m) { return invoke('set_theme', { mode: String(m || '') }); }
  };
  window.addEventListener('pywebviewready', function () {}, { once: true });
  // pywebview fires the event asynchronously; the frontend listens for either
  // the event or an already-present api object, and our api exists before
  // page JS runs, so fire the event too for anything keyed on it.
  setTimeout(function () { window.dispatchEvent(new Event('pywebviewready')); }, 0);
})();
"#;

/// The frontend hides the Update Manager when app_kind() === 'appimage'
/// (the AppImage has no installer-backend self-update path). This window
/// normally attaches to an installer backend, which DOES self-update, so we
/// identify as 'rust-window' and let the button stay.
#[tauri::command]
fn app_kind(st: tauri::State<AppKind>) -> String {
    st.0.to_string()
}

struct AppKind(&'static str);

#[tauri::command]
fn copy_text(app: tauri::AppHandle, text: String) -> Result<bool, String> {
    // Official clipboard plugin (GTK-backed — works on Wayland and X11,
    // where arboard's backend selection did not).
    use tauri_plugin_clipboard_manager::ClipboardExt;
    app.clipboard().write_text(&text).map_err(|e| e.to_string())?;
    eprintln!("[lm-window] copy_text: {} bytes", text.len());
    Ok(true)
}

/// Always-external navigation (brand -> GitHub): system browser, never an
/// in-app window.
#[tauri::command]
fn open_external(url: String) -> Result<bool, String> {
    let parsed = url::Url::parse(&url).map_err(|e| e.to_string())?;
    if parsed.scheme() != "http" && parsed.scheme() != "https" {
        return Err("only http/https may be opened externally".into());
    }
    open::that(&url).map_err(|e| e.to_string())?;
    eprintln!("[lm-window] open_external: {url}");
    Ok(true)
}

/// Theme follow-through: restyle native window chrome to match the
/// dashboard (the Qt build recolored its tab bar; we recolor decorations).
#[tauri::command]
fn set_theme(app: tauri::AppHandle, mode: String) -> Result<bool, String> {
    let theme = if mode == "dark" { Theme::Dark } else { Theme::Light };
    for w in app.webview_windows().values() {
        let _ = w.set_theme(Some(theme));
    }
    eprintln!("[lm-window] set_theme: {mode}");
    Ok(true)
}

/// "Open UI" buttons route here: open the target service's web UI in its own
/// in-app window. gui.py uses Qt tabs; one-window-per-UI is the documented
/// degradation path there too ("degrades to the old separate extra
/// windows"). Loopback-or-dashboard-host only — the bridge is page-callable
/// and the dashboard must never be baited into rendering a remote site.
#[tauri::command]
fn open_webui(
    app: tauri::AppHandle,
    state: tauri::State<Dash>,
    counter: tauri::State<AtomicU32>,
    url: String,
    title: String,
) -> Result<bool, String> {
    let parsed = url::Url::parse(&url).map_err(|e| e.to_string())?;
    if parsed.scheme() != "http" {
        return Err("only http UIs may be opened in-app".into());
    }
    let host = parsed.host_str().ok_or("URL has no host")?.to_string();
    let loopback = host == "localhost"
        || host == "[::1]"
        || host == "::1"
        || host.starts_with("127.");
    if !loopback && Some(&host) != state.dash_host.as_ref() {
        return Err(format!("refusing to open non-local host {host} in-app"));
    }
    let n = counter.fetch_add(1, Ordering::Relaxed);
    let label = format!("ui-{n}");
    let win = WebviewWindowBuilder::new(&app, &label, WebviewUrl::External(parsed))
        .title(if title.is_empty() { host } else { title })
        .inner_size(1200.0, 800.0)
        .initialization_script(BRIDGE_SHIM)
        .build()
        .map_err(|e| e.to_string())?;
    let _ = win.set_theme(Some(if is_dark_default(&app) { Theme::Dark } else { Theme::Light }));
    eprintln!("[lm-window] open_webui: {url}");
    Ok(true)
}

struct Dash {
    dash_host: Option<String>,
}

fn is_dark_default(_app: &tauri::AppHandle) -> bool {
    // The dashboard calls set_theme() on boot (theme-toggle.tsx); keep new
    // windows in sync with what the last one chose.
    LAST_THEME.load(Ordering::Relaxed) == 1
}

static LAST_THEME: AtomicU32 = AtomicU32::new(0);

fn main() {
    let args = parse_args();
    let parsed = url::Url::parse(&args.url).expect("--url must be a valid URL");
    let dash_host = parsed.host_str().map(|s| s.to_string());
    let kind: &'static str = if args.appimage { "appimage" } else { "rust-window" };
    let (serve, port) = (args.serve, args.port);

    tauri::Builder::default()
        .plugin(tauri_plugin_clipboard_manager::init())
        .manage(AppKind(kind))
        .manage(Dash { dash_host })
        .manage(AtomicU32::new(0))
        .invoke_handler(tauri::generate_handler![
            app_kind, copy_text, open_external, set_theme, open_webui
        ])
        .setup(move |app| {
            if serve {
                // AppImage single-entry mode: start the sibling `manager
                // shell` next to this executable, kill it when the window
                // closes (mirrors gui.py running the backend in-process).
                let exe = std::env::current_exe().unwrap_or_default();
                let dir = exe.parent().unwrap_or(std::path::Path::new("."));
                let sibling = dir.join(if cfg!(windows) { "manager.exe" } else { "manager" });
                let backend =
                    std::env::var_os("MANAGER_BIN").map(std::path::PathBuf::from).unwrap_or(sibling);
                let mut cmd = std::process::Command::new(&backend);
                cmd.arg("shell").env("SHELL_PORT", port.to_string());
                #[cfg(unix)]
                {
                    // If this process dies by ANY means (crash, SIGTERM),
                    // the kernel takes the backend down with it — no orphan
                    // holding the dashboard port.
                    use std::os::unix::process::CommandExt;
                    unsafe {
                        cmd.pre_exec(|| {
                            if libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGTERM) != 0 {
                                return Err(std::io::Error::last_os_error());
                            }
                            Ok(())
                        });
                    }
                }
                match cmd.spawn()
                {
                    Ok(child) => {
                        let shared = std::sync::Arc::new(std::sync::Mutex::new(Some(child)));
                        // if the backend dies, take the window down with it
                        let handle = app.handle().clone();
                        let watched = shared.clone();
                        std::thread::spawn(move || loop {
                            let done = {
                                let mut g = match watched.lock() {
                                    Ok(g) => g,
                                    Err(_) => break,
                                };
                                match g.as_mut() {
                                    Some(c) => c.try_wait().map(|s| s.is_some()).unwrap_or(true),
                                    None => break,
                                }
                            };
                            if done {
                                eprintln!("[lm-window] backend exited; closing window");
                                handle.exit(0);
                                break;
                            }
                            std::thread::sleep(std::time::Duration::from_millis(500));
                        });
                        app.manage(Backend(shared));
                        eprintln!("[lm-window] backend started via {} shell :{port}", backend.display());
                    }
                    Err(e) => {
                        eprintln!("[lm-window] --serve: cannot start {0}: {e}", backend.display());
                        return Err(e.into());
                    }
                }
            }
            let win: WebviewWindow =
                WebviewWindowBuilder::new(app, "main", WebviewUrl::External(parsed))
                    .title(args.title)
                    .inner_size(args.width, args.height)
                    .initialization_script(BRIDGE_SHIM)
                    .build()?;
            let _ = win;
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("failed to build LLM-Manager window")
        .run(|app, event| {
            match &event {
                tauri::RunEvent::WindowEvent { label, .. } if label == "main" => {
                    // mirror theme state for later tabs
                    if let Some(w) = app.get_webview_window("main") {
                        if let Ok(t) = w.theme() {
                            LAST_THEME.store(if t == Theme::Dark { 1 } else { 0 }, Ordering::Relaxed);
                        }
                    }
                }
                tauri::RunEvent::Exit => {
                    if let Some(b) = app.try_state::<Backend>() {
                        if let Some(mut child) = b.0.lock().ok().and_then(|mut g| g.take()) {
                            let _ = child.kill();
                            let _ = child.wait();
                            eprintln!("[lm-window] backend stopped");
                        }
                    }
                }
                _ => {}
            }
        });
}

struct Backend(std::sync::Arc<std::sync::Mutex<Option<std::process::Child>>>);
