//! /api/autostart — Rust port of frontend/app/api/autostart/route.ts.
//!
//! This endpoint is answered by the SHELL (not Flask): only the shell process
//! (AppRun's child, like the old Next server) carries APPIMAGE in its env.
//! Access control mirrors the TS route exactly: it asks the Flask gate through
//! /api/authorize, carrying the pairing token and OUR OWN socket stamp
//! (ConnectInfo — clients cannot forge it), and fails closed if the probe
//! errors or the backend is unreachable.

use crate::flask_json::ApiResponse as Json;
use axum::extract::{ConnectInfo, Request, State};
use axum::http::{HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};
use serde_json::{json, Value};
use std::net::SocketAddr;
use std::path::PathBuf;

use crate::proxy::Proxy;

const ENTRY_NAME: &str = "llm-manager.desktop";
const NOT_APPIMAGE: &str = "Autostart is AppImage-only — a service install starts at boot via systemctl --user enable instead.";

fn appimage_path() -> String {
    match std::env::var("APPIMAGE") {
        Ok(p) if !p.is_empty() && PathBuf::from(&p).exists() => p,
        _ => String::new(),
    }
}

/// The route answers from `frontend/app/api/autostart/route.ts`, which uses Node's
/// `os.homedir()` — `$HOME` on Linux, `%USERPROFILE%` on Windows. `$HOME` is NOT
/// the Windows answer (git-bash boxes put one in the environment and the entry
/// would then be read from a folder that does not exist).
fn home() -> PathBuf {
    manager_net::home::home_dir().unwrap_or_else(|| PathBuf::from("."))
}

fn autostart_file() -> PathBuf {
    home().join(".config").join("autostart").join(ENTRY_NAME)
}

fn menu_file() -> PathBuf {
    home()
        .join(".local")
        .join("share")
        .join("applications")
        .join(ENTRY_NAME)
}

/// Same entry do_autostart() in AppRun writes (plus an explicit enabled flag
/// so DEs that soft-disable can be revived by the toggle).
fn desktop_entry(app: &str) -> String {
    let data_home = match std::env::var("LLM_MANAGER_CONFIG_DIR") {
        Ok(d) if !d.is_empty() => PathBuf::from(d)
            .parent()
            .map(|p| p.to_path_buf())
            .unwrap_or_else(|| home().join(".local/share/llm-manager")),
        _ => home().join(".local/share/llm-manager"),
    };
    [
        "[Desktop Entry]",
        "Type=Application",
        "Name=LLM Manager",
        "Comment=Local LLM model manager",
        &format!("Exec=\"{app}\""),
        &format!("Icon={}/app/assets/favicon.svg", data_home.display()),
        "Terminal=false",
        "Categories=Utility;",
        "X-GNOME-Autostart-enabled=true",
        "",
    ]
    .join("\n")
}

/// The window half of enable(): refresh the app-menu entry AND (re)write the
/// autostart copy, always pointing at the CURRENT AppImage path. Split out of
/// the POST handler so it is unit-testable.
pub(crate) fn window_enable(app: &str) -> std::io::Result<()> {
    std::fs::create_dir_all(menu_file().parent().unwrap())?;
    std::fs::create_dir_all(autostart_file().parent().unwrap())?;
    let entry = desktop_entry(app);
    std::fs::write(menu_file(), &entry)?;
    std::fs::write(autostart_file(), &entry)?;
    Ok(())
}

fn read_enabled() -> bool {
    match std::fs::read_to_string(autostart_file()) {
        Ok(txt) => !autostart_disabled(&txt),
        Err(_) => false,
    }
}

/// JS equivalent: /X-GNOME-Autostart-enabled\s*=\s*false/i
fn autostart_disabled(txt: &str) -> bool {
    let lower = txt.to_lowercase();
    let key = "x-gnome-autostart-enabled";
    let mut at = 0usize;
    while let Some(found) = lower[at..].find(key) {
        let mut p = at + found + key.len();
        while lower[p..].starts_with(char::is_whitespace) {
            p += 1;
        }
        if lower[p..].starts_with('=') {
            p += 1;
            while lower[p..].starts_with(char::is_whitespace) {
                p += 1;
            }
            if lower[p..].starts_with("false") {
                return true;
            }
        }
        at += found + key.len();
    }
    false
}

/// Gate headers for the probe and the relay: see wall::gate_headers — the
/// probe must carry every header the gate itself reads (token, Origin,
/// Sec-Fetch, XFF, Cookie), or the probe passes where the real relayed
/// request would have been blocked.
fn gate_headers(headers: &HeaderMap, peer: SocketAddr) -> Vec<(&'static str, String)> {
    crate::wall::gate_headers(headers, peer)
}

/// '' = allowed; anything else is the refusal message shown to the browser.
async fn refusal(proxy: &Proxy, headers: &HeaderMap, peer: SocketAddr) -> String {
    match proxy
        .relay(
            "/api/authorize",
            reqwest::Method::GET,
            gate_headers(headers, peer),
            None,
        )
        .await
    {
        Ok((status, _, _)) if status.is_success() => String::new(),
        Ok((StatusCode::FORBIDDEN, _, _)) => "Sign in first: open the dashboard once as http://<host>:<port>/?token=<password> before changing autostart.".to_string(),
        Ok((status, _, _)) => format!(
            "The Manager refused the sign-in check (HTTP {}).",
            status.as_u16()
        ),
        Err(_) => {
            "Cannot reach the Manager backend, so autostart cannot be checked or changed."
                .to_string()
        }
    }
}

fn fail_service() -> Value {
    json!({ "success": false, "message": "Cannot reach the Manager backend, so start-at-boot cannot be read or changed." })
}

/// Parse a relayed backend JSON; failure-shaped on any transport/parse error
/// (same as the TS catch).
fn parse_service(bytes: &[u8]) -> Value {
    serde_json::from_slice(bytes).unwrap_or_else(|_| fail_service())
}

pub async fn handle_get(
    State(proxy): State<Proxy>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    req: Request,
) -> Response {
    let (parts, _body) = req.into_parts();
    let denied = refusal(&proxy, &parts.headers, peer).await;
    if !denied.is_empty() {
        return (
            StatusCode::FORBIDDEN,
            Json(json!({
                "success": false, "supported": false, "enabled": false,
                "appimage": "", "path": "", "service": Value::Null, "message": denied,
            })),
        )
            .into_response();
    }
    let app = appimage_path();
    let service = match proxy
        .relay(
            "/api/autostart",
            reqwest::Method::GET,
            gate_headers(&parts.headers, peer),
            None,
        )
        .await
    {
        Ok((_, bytes, _)) => parse_service(&bytes),
        Err(_) => fail_service(),
    };
    let service = if service.get("success").and_then(Value::as_bool) == Some(true) {
        service
    } else {
        Value::Null
    };
    (
        StatusCode::OK,
        Json(json!({
            "success": true,
            "supported": !app.is_empty(),
            "enabled": !app.is_empty() && read_enabled(),
            "appimage": app,
            "path": autostart_file().to_string_lossy(),
            "service": service,
            "message": if app.is_empty() { NOT_APPIMAGE } else { "" },
        })),
    )
        .into_response()
}

pub async fn handle_post(
    State(proxy): State<Proxy>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    req: Request,
) -> Response {
    let (parts, body) = req.into_parts();
    let denied = refusal(&proxy, &parts.headers, peer).await;
    if !denied.is_empty() {
        return (
            StatusCode::FORBIDDEN,
            Json(json!({ "success": false, "message": denied })),
        )
            .into_response();
    }

    let parsed: Value = match axum::body::to_bytes(body, 64 * 1024).await {
        Ok(b) => serde_json::from_slice(&b).unwrap_or(Value::Null),
        Err(_) => Value::Null,
    };
    // TS: `await req.json() || {}` — a parse ERROR refuses (no silent off);
    // a parsed body without `enabled` counts as off. Distinguish them.
    if parsed.is_null() {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({ "success": false, "message": "Expected JSON body {enabled}." })),
        )
            .into_response();
    }
    let want = parsed
        .get("enabled")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let target = parsed
        .get("target")
        .and_then(Value::as_str)
        .unwrap_or("window");

    if target == "service" {
        let hs = {
            let mut hs = gate_headers(&parts.headers, peer);
            hs.push(("content-type", "application/json".to_string()));
            hs
        };
        let out = proxy
            .relay(
                "/api/autostart",
                reqwest::Method::POST,
                hs,
                Some(json!({ "enabled": want }).to_string().into_bytes()),
            )
            .await;
        let result = match out {
            Ok((_, bytes, _)) => parse_service(&bytes),
            Err(_) => fail_service(),
        };
        let status = if result.get("success").and_then(Value::as_bool) == Some(true) {
            StatusCode::OK
        } else {
            StatusCode::CONFLICT
        };
        return (status, Json(result)).into_response();
    }

    let app = appimage_path();
    if app.is_empty() {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({ "success": false, "message": NOT_APPIMAGE })),
        )
            .into_response();
    }
    if want {
        // Mirror do_autostart(): refresh the app-menu entry AND (re)write
        // the autostart copy, always pointing at the CURRENT AppImage path.
        if let Err(e) = window_enable(&app) {
            return (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(
                    json!({ "success": false, "message": format!("Autostart change failed: {e}") }),
                ),
            )
                .into_response();
        }
        return (
            StatusCode::OK,
            Json(json!({
                "success": true, "enabled": true, "appimage": app,
                "path": autostart_file().to_string_lossy(),
                "message": format!("Autostart on — the Manager opens at login from {app}."),
            })),
        )
            .into_response();
    }
    // Turning off removes ONLY the login entry; the app-menu shortcut stays.
    if let Err(e) = std::fs::remove_file(autostart_file()) {
        if e.kind() != std::io::ErrorKind::NotFound {
            return (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(
                    json!({ "success": false, "message": format!("Autostart change failed: {e}") }),
                ),
            )
                .into_response();
        }
    }
    (
        StatusCode::OK,
        Json(json!({
            "success": true, "enabled": false, "appimage": app,
            "path": autostart_file().to_string_lossy(),
            "message": "Autostart off — the login entry was removed; the app-menu entry stays.",
        })),
    )
        .into_response()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn disabled_flag_parsing() {
        assert!(autostart_disabled("X-GNOME-Autostart-enabled=false"));
        // DEs soft-disable by rewriting the key, any case/spacing.
        assert!(autostart_disabled("x-gnome-autostart-enabled  =  FALSE"));
        assert!(!autostart_disabled("X-GNOME-Autostart-enabled=true"));
        assert!(!autostart_disabled("no key here at all"));
    }

    #[test]
    fn desktop_entry_points_at_current_appimage() {
        let e = desktop_entry("/some/dir/LLM Manager.AppImage");
        assert!(e.contains("Exec=\"/some/dir/LLM Manager.AppImage\""));
        assert!(e.contains("X-GNOME-Autostart-enabled=true"));
    }

    /// One test: HOME/APPIMAGE are process-global env, and cargo runs tests
    /// in threads, so everything env-dependent lives here, serially.
    #[test]
    fn window_toggle_roundtrip() {
        let _g = crate::test_env::env_lock();
        // HOME and APPIMAGE are swapped process-wide here; restore, not just
        // remove, or every expanduser() test that already resolved HOME breaks.
        let _e = crate::test_env::EnvRestore::new(&["HOME", "APPIMAGE"]);
        let base = std::env::var("TMPDIR").unwrap_or_else(|_| "/tmp".into());
        let tmp = PathBuf::from(base).join(format!("mgr-autostart-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&tmp);
        std::fs::create_dir_all(&tmp).unwrap();
        std::env::set_var("HOME", &tmp);
        let appimg = tmp.join("LLM Manager.AppImage");
        std::env::set_var("APPIMAGE", &appimg);

        // Without the AppImage existing: unsupported (mirrors the real guard).
        assert!(appimage_path().is_empty());
        std::fs::write(&appimg, b"#!/run/this\n").unwrap();
        assert_eq!(appimage_path(), appimg.to_string_lossy());

        assert!(!read_enabled());
        window_enable(appimg.to_str().unwrap()).unwrap();
        assert!(read_enabled());
        let txt = std::fs::read_to_string(autostart_file()).unwrap();
        assert!(txt.contains(&format!("Exec=\"{}\"", appimg.to_string_lossy())));

        // Turning OFF removes only the login entry; the menu shortcut stays
        // (same as handle_post's remove_file path).
        std::fs::remove_file(autostart_file()).unwrap();
        assert!(!read_enabled());
        assert!(menu_file().exists());

        std::env::remove_var("APPIMAGE");
        std::env::remove_var("HOME");
        let _ = std::fs::remove_dir_all(&tmp);
    }
}
