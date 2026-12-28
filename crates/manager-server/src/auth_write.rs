//! Phase E.4 — the three writes that belong to the shell's own wall:
//!
//!   POST /api/auth/set-token    app.py:437  `auth_set_token_post`
//!   POST /api/auth/clear-token  app.py:452  `auth_clear_token_post`
//!   POST /api/auth/wall-local   app.py:462  `auth_wall_local_post`
//!
//! The shell has read `auth.json` and `security.env` for its gate since D.13
//! (`wall::net_key_active`, `wall::wall_local_browser`) and answers the GET
//! sides (`/api/auth/status`, `/api/phone-access`) since then too. Those three
//! writes were the only half left on the Python side, which meant the Networking
//! card could not set, clear, or re-arm a password with the backend stopped —
//! the one thing the degraded shell is for.
//!
//! What is shared with Flask, and therefore byte-exact:
//!
//! * **`~/.lo...son`** — `_auth_set` (app.py:88) writes
//!   `json.dumps({"token_hash": sha256(token), "updated": iso})` with
//!   **no indent**, so the separators are Python's default `, ` / `: `, the keys
//!   stay in call order, and the file is written by `write_text` (not the atomic
//!   tmp+rename the config files use). `_auth_clear` writes
//!   `{"token_hash": ""}` and swallows `OSError` — it answers `success` even
//!   when the write failed, because that is what app.py does.
//! * **`config/security.env`** — `_read_security_env`/`_write_security_env`
//!   (app.py:6343/6360): `KEY=value` lines, first-occurrence order preserved,
//!   unknown keys kept, comments and bare lines dropped on rewrite, `chmod 600`
//!   on the temp then `os.replace`. The path comes from `wall::security_env_path`
//!   so the gate and this writer cannot end up arguing over different files.
//! * **`sha256`** — the store holds a digest, never the password. `sha256.rs` is
//!   pinned to CPython's `hashlib`; the backend verifies that digest on every
//!   gated request, so a mismatch here would save a password that logs nobody in.
//!
//! Two things this does NOT do, both recorded rather than hidden:
//!
//! * It cannot touch another process's environment. app.py's `wall-local` also
//!   sets `os.environ[WLB_KEY]`, and the shell mirrors that for **itself** — but
//!   the backend unit loads `security.env` through `EnvironmentFile=`, so its
//!   env-first read keeps the old value until it restarts. The wall the owner
//!   actually hits is the one on the dashboard port, which is this process, so
//!   the switch takes effect where it is felt; a direct :9000 caller follows on
//!   the backend's next start.
//! * Token *verification* stays the backend's job while it is up (the gate
//!   probes `/api/authorize`); with the backend down the shell still serves only
//!   this machine, exactly as before. Writing the password does not make the
//!   shell able to check one.

use axum::extract::State;
use axum::http::StatusCode;
use axum::response::Response;
use serde_json::{Map, Value};
use std::path::{Path, PathBuf};

use crate::config_read;
use crate::config_write;
use crate::proxy;
use crate::service_cfg::py_truth;
use crate::sha256::sha256_hex;
use crate::wall;

const MAX_WRITE_BODY: usize = 4 * 1024 * 1024;

/// `WLB_KEY` (app.py:106).
const WLB_KEY: &str = "MANAGER_WALL_LOCAL_BROWSER";

// ---------------------------------------------------------------------------
// paths
// ---------------------------------------------------------------------------

/// `AUTH_FILE` (app.py:80): `~/.local/share/llm-manager/auth.json` — under the
/// data dir, NOT under config/. One home rule for the whole shell
/// (`ntpath` ignores HOME on Windows), same as `wall::net_key_active` uses.
pub fn auth_file_path() -> Option<PathBuf> {
    wall::auth_json_path()
}

// ---------------------------------------------------------------------------
// the two stores
// ---------------------------------------------------------------------------

/// `_auth_set` (app.py:88). app.py does not catch anything here, so a failed
/// write is a 500; the JSON body is the port's own (Flask would have produced
/// its HTML error page) — the status is what a client branches on.
fn auth_set(path: &Path, token: &str) -> Result<(), String> {
    let dir = path.parent().unwrap_or(Path::new("."));
    std::fs::create_dir_all(dir).map_err(|e| e.to_string())?;
    let mut obj = Map::new();
    obj.insert("token_hash".into(), Value::String(sha256_hex(token.as_bytes())));
    obj.insert("updated".into(), Value::String(utc_now_iso()));
    let text = config_write::py_dump_flat(&Value::Object(obj));
    std::fs::write(path, text.as_bytes()).map_err(|e| e.to_string())?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600));
    }
    Ok(())
}

/// `_auth_clear` (app.py:95) — note the swallowed error: app.py answers success
/// even when the write failed, so the port does too.
fn auth_clear(path: &Path) {
    let mut obj = Map::new();
    obj.insert("token_hash".into(), Value::String(String::new()));
    if let Some(parent) = path.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    let _ = std::fs::write(path, config_write::py_dump_flat(&Value::Object(obj)).as_bytes());
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600));
    }
}

/// The store as `_read_security_env` sees it: `KEY=value` lines in
/// first-occurrence order, with blank lines, `#` comments and lines without `=`
/// skipped. Skipping them is what makes a rewrite drop them — Python's
/// behaviour exactly, pinned by a test so nobody "fixes" it into a divergence.
/// A Vec, not a map, because the order IS the file's contract with its readers.
struct SecurityEnv {
    entries: Vec<(String, String)>,
}

impl SecurityEnv {
    fn parse(text: &str) -> Self {
        let mut entries: Vec<(String, String)> = Vec::new();
        for line in text.lines() {
            let s = line.trim();
            if s.is_empty() || s.starts_with('#') {
                continue;
            }
            let (k, v) = match s.split_once('=') {
                Some(kv) => kv,
                None => continue,
            };
            let k = k.trim().to_string();
            let v = v.trim().to_string();
            match entries.iter_mut().find(|(existing, _)| *existing == k) {
                // Python's `kv[k] = v` keeps an existing key's position.
                Some(slot) => slot.1 = v,
                None => entries.push((k, v)),
            }
        }
        Self { entries }
    }

    fn set(&mut self, key: &str, value: &str) {
        match self.entries.iter_mut().find(|(k, _)| k == key) {
            Some(slot) => slot.1 = value.to_string(),
            None => self.entries.push((key.to_string(), value.to_string())),
        }
    }

    fn remove(&mut self, key: &str) {
        self.entries.retain(|(k, _)| k != key);
    }

    /// `_write_security_env`: `KEY=value\n` per key, in parse order. Python
    /// walks `order + [keys not in order]`, which is the same list: its dict is
    /// insertion-ordered, so the second part is always empty.
    fn dump(&self) -> String {
        let mut body = String::new();
        for (k, v) in &self.entries {
            body.push_str(k);
            body.push('=');
            body.push_str(v);
            body.push('\n');
        }
        body
    }
}

/// `_write_security_env` (app.py:6360): temp at `<name>.tmp`, `chmod 600`, then
/// `os.replace`. Same directory, so the rename is atomic on one filesystem.
fn write_security_env(path: &Path, env: &SecurityEnv) -> Result<(), String> {
    if let Some(dir) = path.parent() {
        std::fs::create_dir_all(dir).map_err(|e| e.to_string())?;
    }
    let name = path
        .file_name()
        .map(|s| s.to_string_lossy().to_string())
        .unwrap_or_else(|| "security.env".to_string());
    let tmp = path.with_file_name(format!("{name}.tmp"));
    let done = (|| -> std::io::Result<()> {
        std::fs::write(&tmp, env.dump().as_bytes())?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = std::fs::set_permissions(&tmp, std::fs::Permissions::from_mode(0o600));
        }
        std::fs::rename(&tmp, path)?;
        Ok(())
    })();
    match done {
        Ok(()) => Ok(()),
        Err(e) => {
            let _ = std::fs::remove_file(&tmp);
            Err(e.to_string())
        }
    }
}

/// `datetime.now(timezone.utc).isoformat(timespec='seconds')` — CPython writes
/// `2026-12-27T20:15:04+00:00`, so the offset is spelled out, not `Z`.
fn utc_now_iso() -> String {
    let secs = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0);
    let days = secs.div_euclid(86_400);
    let tod = secs.rem_euclid(86_400);
    let (y, m, d) = civil_from_days(days);
    format!(
        "{y:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}+00:00",
        tod / 3600,
        (tod % 3600) / 60,
        tod % 60
    )
}

/// Howard Hinnant's `civil_from_days`: days since 1970-01-01 -> (y, m, d).
/// No date library for one timestamp.
fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64; // [0, 146096]
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365; // [0, 399]
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100); // [0, 365]
    let mp = (5 * doy + 2) / 153; // [0, 11]
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32; // [1, 31]
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (if m <= 2 { y + 1 } else { y }, m, d)
}

// ---------------------------------------------------------------------------
// python's str() for the token body
// ---------------------------------------------------------------------------

/// `str(body.get('token') or '')` (app.py:443). The `or` makes every falsy JSON
/// value — null, false, 0, "" — an empty token, and everything else goes through
/// `str()`, which for a number is its decimal text, for `True` is `True`, and for
/// a list/dict is Python's repr. A UI never sends the last two, but the answer
/// is the *password*, so the port spells out the same text rather than guessing:
/// a token that differs by a character from what app.py would have stored is a
/// password the owner cannot log in with.
fn py_str_or_empty(v: &Value) -> String {
    match v {
        Value::Null => String::new(),
        Value::Bool(b) => if *b { "True".to_string() } else { String::new() },
        Value::Number(n) => {
            if n.is_i64() && n.as_i64() == Some(0) || n.is_f64() && n.as_f64() == Some(0.0) {
                String::new()
            } else {
                n.to_string()
            }
        }
        Value::String(s) => s.clone(),
        Value::Array(_) | Value::Object(_) => py_repr(v),
    }
}

/// Python's `repr()` for the container shapes, enough that the resulting text
/// matches: single-quoted strings, `True`/`False`/`None`, ", " separators.
fn py_repr(v: &Value) -> String {
    match v {
        Value::Null => "None".into(),
        Value::Bool(b) => (if *b { "True" } else { "False" }).into(),
        Value::Number(n) => n.to_string(),
        Value::String(s) => {
            let quote = if s.contains('\'') && !s.contains('"') { '"' } else { '\'' };
            let mut out = String::new();
            out.push(quote);
            for c in s.chars() {
                if c == '\\' {
                    out.push_str("\\\\");
                } else if c == quote {
                    out.push('\\');
                    out.push(c);
                } else if c == '\n' {
                    out.push_str("\\n");
                } else if c == '\r' {
                    out.push_str("\\r");
                } else if c == '\t' {
                    out.push_str("\\t");
                } else if (c as u32) < 0x20 || c as u32 == 0x7f {
                    out.push_str(&format!("\\x{:02x}", c as u32));
                } else {
                    out.push(c);
                }
            }
            out.push(quote);
            out
        }
        Value::Array(items) => format!(
            "[{}]",
            items.iter().map(py_repr).collect::<Vec<_>>().join(", ")
        ),
        Value::Object(map) => format!(
            "{{{}}}",
            map.iter()
                .map(|(k, v)| format!("{}: {}", py_repr(&Value::String(k.clone())), py_repr(v)))
                .collect::<Vec<_>>()
                .join(", ")
        ),
    }
}

// ---------------------------------------------------------------------------
// the three routes
// ---------------------------------------------------------------------------

fn env_token_set() -> bool {
    !std::env::var("MANAGER_TOKEN").unwrap_or_default().trim().is_empty()
}

/// `auth_set_token_post`.
pub async fn handle_set_token(State(proxy): State<proxy::Proxy>, req: axum::extract::Request) -> Response {
    let Some(path) = auth_file_path() else {
        return config_write::relay_untouched(proxy, req).await;
    };
    wall::serve_local_write(proxy, req, MAX_WRITE_BODY, move |b| set_token(&b, &path)).await
}

fn set_token(body: &[u8], path: &Path) -> Response {
    if env_token_set() {
        return config_read::json_status(
            StatusCode::CONFLICT,
            serde_json::json!({
                "success": false,
                "message": "a MANAGER_TOKEN environment variable is set \u{2014} manage the \
                            password there instead",
            }),
        );
    }
    // `request.get_json(silent=True) or {}`: a missing/garbage body is {} here,
    // which simply produces an empty (too short) token and the same 400.
    let data: Value = serde_json::from_slice(body).unwrap_or(Value::Null);
    let tok = match &data {
        Value::Object(map) => py_str_or_empty(map.get("token").unwrap_or(&Value::Null)),
        _ => String::new(),
    };
    let tok = tok.trim().to_string();
    let chars: Vec<char> = tok.chars().collect();
    if chars.len() < 8 || chars.len() > 128 || chars.iter().any(|c| (*c as u32) < 32) {
        return config_read::json_status(
            StatusCode::BAD_REQUEST,
            serde_json::json!({"success": false, "message": "password must be 8\u{2013}128 printable characters"}),
        );
    }
    match auth_set(path, &tok) {
        Ok(()) => config_read::json_response(serde_json::json!({"success": true})),
        Err(msg) => config_read::json_status(
            StatusCode::INTERNAL_SERVER_ERROR,
            serde_json::json!({"success": false, "message": msg}),
        ),
    }
}

/// `auth_clear_token_post`.
pub async fn handle_clear_token(State(proxy): State<proxy::Proxy>, req: axum::extract::Request) -> Response {
    let Some(path) = auth_file_path() else {
        return config_write::relay_untouched(proxy, req).await;
    };
    wall::serve_local_write(proxy, req, MAX_WRITE_BODY, move |b| clear_token(&b, &path)).await
}

fn clear_token(_body: &[u8], path: &Path) -> Response {
    if env_token_set() {
        return config_read::json_status(
            StatusCode::CONFLICT,
            serde_json::json!({
                "success": false,
                "message": "a MANAGER_TOKEN environment variable is set \u{2014} manage the \
                            password there instead",
            }),
        );
    }
    auth_clear(path);
    config_read::json_response(serde_json::json!({"success": true}))
}

/// `auth_wall_local_post` — the owner's switch for whether THIS machine's
/// dashboards also have to present the password.
pub async fn handle_wall_local(State(proxy): State<proxy::Proxy>, req: axum::extract::Request) -> Response {
    let Some(path) = wall::security_env_path() else {
        return config_write::relay_untouched(proxy, req).await;
    };
    wall::serve_local_write(proxy, req, MAX_WRITE_BODY, move |b| wall_local(&b, &path)).await
}

fn wall_local(body: &[u8], path: &Path) -> Response {
    let data: Value = serde_json::from_slice(body).unwrap_or(Value::Null);
    let obj = match &data {
        Value::Object(map) => map.clone(),
        _ => Map::new(),
    };
    if !obj.contains_key("enabled") {
        return config_read::json_status(
            StatusCode::BAD_REQUEST,
            serde_json::json!({
                "success": false,
                "wall_local_browser": wall::wall_local_browser(),
                "message": "expected {\"enabled\": true|false}",
            }),
        );
    }
    let want = py_truth(obj.get("enabled").unwrap_or(&Value::Null));
    if !wall::net_key_active() {
        // Turning this on with no credential anywhere would 403 every browser on
        // the box with nothing to type into the unlock card.
        return config_read::json_status(
            StatusCode::CONFLICT,
            serde_json::json!({
                "success": false,
                "wall_local_browser": false,
                "message": "No Manager password is set yet \u{2014} set one under Networking \
                            first. Turning this on now would ask every browser on this machine \
                            for a password that does not exist.",
            }),
        );
    }
    let mut env = SecurityEnv::parse(&std::fs::read_to_string(path).unwrap_or_default());
    if want {
        env.set(WLB_KEY, "1");
    } else {
        env.remove(WLB_KEY);
    }
    if let Err(msg) = write_security_env(path, &env) {
        return config_read::json_status(
            StatusCode::INTERNAL_SERVER_ERROR,
            serde_json::json!({"success": false, "message": msg}),
        );
    }
    // The gate reads the environment first, so this lands on the next request.
    // Clearing (rather than removing) matches app.py: an empty value means the
    // file, which no longer holds the key, decides.
    std::env::set_var(WLB_KEY, if want { "1" } else { "" });
    config_read::json_response(serde_json::json!({
        "success": true,
        "wall_local_browser": want,
        "message": if want {
            "This machine's dashboards ask for the password now too \u{2014} reload the desktop \
             dashboard and unlock once with the network password (or your Hermes chat sign-in \
             password). Locked out? Delete MANAGER_WALL_LOCAL_BROWSER from config/security.env \
             and restart the Manager."
        } else {
            "This machine's dashboards are password-free again; phones, LAN and tailnet \
             devices still need it."
        },
    }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// These tests touch process env (MANAGER_TOKEN, WLB) and throwaway files;
    /// serialize them so they cannot see each other's state.
    fn lock() -> std::sync::MutexGuard<'static, ()> {
        static L: std::sync::Mutex<()> = std::sync::Mutex::new(());
        L.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn tmp(name: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!("llm-auth-e4-{}", std::process::id()));
        std::fs::create_dir_all(&d).unwrap();
        d.join(name)
    }

    /// The exact bytes the route put on the wire.
    async fn body(r: Response) -> String {
        let bytes = axum::body::to_bytes(r.into_body(), usize::MAX)
            .await
            .unwrap_or_default();
        String::from_utf8(bytes.to_vec()).unwrap_or_default()
    }

    #[tokio::test]
    async fn set_token_writes_pythons_auth_json_shape() {
        let _g = lock();
        std::env::remove_var("MANAGER_TOKEN");
        let path = tmp("auth.json");
        let _ = std::fs::remove_file(&path);
        let r = set_token(br#"{"token":"hunter22"}"#, &path);
        assert_eq!(r.status(), StatusCode::OK, "{}", body(r).await);
        let text = std::fs::read_to_string(&path).unwrap();
        // app.py: json.dumps({'token_hash': ..., 'updated': ...}) — no indent,
        // ", " separator, keys in call order, no trailing newline.
        let h = sha256_hex(b"hunter22");
        assert!(
            text.starts_with(&format!("{{\"token_hash\": \"{h}\", \"updated\": \"")),
            "{text}"
        );
        assert!(text.ends_with("+00:00\"}"), "{text}");
        // The timestamp is only read by a person and by the backend's own writer,
        // but it has to be a Python-shaped UTC stamp with second precision.
        let iso = text.split("\"updated\": \"").nth(1).unwrap().trim_end_matches("\"}");
        assert!(iso.len() == 25 && iso.ends_with("+00:00"), "{iso}");
        assert_eq!(&iso[4..5], "-");
        assert_eq!(&iso[13..14], ":");
        assert_eq!(&iso[16..17], ":");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(
                std::fs::metadata(&path).unwrap().permissions().mode() & 0o777,
                0o600
            );
        }
        // The store holds only the digest; the password must never appear.
        assert!(!text.contains("hunter22"));
    }

    #[tokio::test]
    async fn validation_is_app_pys_and_no_file_is_touched() {
        let _g = lock();
        std::env::remove_var("MANAGER_TOKEN");
        let path = tmp("auth-bad.json");
        let _ = std::fs::remove_file(&path);
        for raw in [
            br#"{"token":"short"}"#.as_ref(),         // under 8
            br#"{"token":""}"#.as_ref(),              // empty
            br#"{"token":"  seven  "}"#.as_ref(),     // strips to 5
            br#"{"token":"tab\tinside1"}"#.as_ref(), // control char
            br#"{"other":"012345678"}"#.as_ref(),     // no token key
            b"not json".as_ref(),                     // get_json(silent=True) -> {}
        ] {
            let r = set_token(raw, &path);
            // The responder is Python's json.dumps, so the en dash goes on the
            // wire as an escape, not as UTF-8 bytes.
            let want = "{\"message\":\"password must be 8\\u2013128 printable characters\",\"success\":false}\n";
            assert_eq!(r.status(), StatusCode::BAD_REQUEST, "{raw:?}");
            assert_eq!(body(r).await, want, "{raw:?}");
        }
        assert!(!path.exists());
        // 128 is the ceiling app.py enforces; 129 is refused, not truncated.
        let long = "x".repeat(129);
        let r = set_token(json!({"token": long}).to_string().as_bytes(), &path);
        assert_eq!(r.status(), StatusCode::BAD_REQUEST);
        assert!(!path.exists());
    }

    #[tokio::test]
    async fn an_environment_token_wins_over_both_routes() {
        let _g = lock();
        std::env::set_var("MANAGER_TOKEN", "mk-something");
        let path = tmp("auth-env.json");
        let _ = std::fs::remove_file(&path);
        let want = "{\"message\":\"a MANAGER_TOKEN environment variable is set \\u2014 manage \
                    the password there instead\",\"success\":false}\n";
        let r1 = set_token(br#"{"token":"0123456789"}"#, &path);
        assert_eq!(r1.status(), StatusCode::CONFLICT);
        assert_eq!(body(r1).await, want);
        let r2 = clear_token(b"{}", &path);
        assert_eq!(r2.status(), StatusCode::CONFLICT);
        assert_eq!(body(r2).await, want);
        assert!(!path.exists(), "an env-managed password must not gain a file");
        std::env::remove_var("MANAGER_TOKEN");
    }

    #[tokio::test]
    async fn str_conversion_matches_python_for_odd_bodies() {
        let _g = lock();
        std::env::remove_var("MANAGER_TOKEN");
        // Falsy values all become the empty token -> the same 400.
        for v in [json!(null), json!(false), json!(0), json!("")] {
            assert_eq!(py_str_or_empty(&v), "");
        }
        // str() of the rest, including the repr() of a container.
        assert_eq!(py_str_or_empty(&json!(true)), "True");
        assert_eq!(py_str_or_empty(&json!(12345678)), "12345678");
        assert_eq!(py_str_or_empty(&json!(["a", 1])), "['a', 1]");
        assert_eq!(py_str_or_empty(&json!({"k": "v"})), "{'k': 'v'}");
        // And such a token is stored exactly as app.py would store it.
        let path = tmp("auth-odd.json");
        let _ = std::fs::remove_file(&path);
        let r = set_token(br#"{"token":["a","bcdefg"]}"#, &path);
        assert_eq!(r.status(), StatusCode::OK, "{}", body(r).await);
        let text = std::fs::read_to_string(&path).unwrap();
        let want = sha256_hex(b"['a', 'bcdefg']");
        assert!(text.contains(&want), "{text}");
    }

    #[test]
    fn clear_token_blanks_the_hash_rather_than_the_file() {
        let _g = lock();
        std::env::remove_var("MANAGER_TOKEN");
        let path = tmp("auth-clear.json");
        auth_set(&path, "0123456789").unwrap();
        assert!(!store_hash(&path).is_empty());
        clear_token(b"{}", &path);
        assert_eq!(std::fs::read_to_string(&path).unwrap(), "{\"token_hash\": \"\"}");
        assert_eq!(store_hash(&path), "");
    }

    /// Read the store the way the gate does, to prove the two halves agree: a
    /// password this module writes must be one `wall::net_key_active` sees.
    fn store_hash(path: &Path) -> String {
        let v: Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
        v.get("token_hash")
            .and_then(|h| h.as_str())
            .unwrap_or("")
            .to_string()
    }

    #[test]
    fn the_store_key_the_gate_reads_is_the_key_this_writes() {
        // Regression: net_key_active looked at "hash" while app.py has always
        // written "token_hash", so the shell thought no password existed.
        let _g = lock();
        let dir = tmp("gate");
        std::env::set_var("LLM_MANAGER_AUTH_FILE", dir.join("auth.json").display().to_string());
        std::env::remove_var("MANAGER_TOKEN");
        let path = auth_file_path().unwrap();
        let _ = std::fs::remove_file(&path);
        auth_set(&path, "0123456789").unwrap();
        assert!(wall::net_key_active(), "the gate must see a stored password");
        auth_clear(&path);
        assert!(!wall::net_key_active(), "a cleared store must disarm the gate");
        std::env::remove_var("LLM_MANAGER_AUTH_FILE");
    }

    #[test]
    fn security_env_rewrite_keeps_order_and_strangers_drops_comments() {
        let _g = lock();
        let path = tmp("security.env");
        std::fs::write(
            &path,
            "# written by Settings\nHOST=0.0.0.0\n\nMANAGER_TOKEN=mk-keep\nnot-a-pair\nHOSTNAME=0.0.0.0\n",
        )
        .unwrap();
        let mut env = SecurityEnv::parse(&std::fs::read_to_string(&path).unwrap());
        env.set(WLB_KEY, "1");
        write_security_env(&path, &env).unwrap();
        // Comments and bare lines are gone (Python's `_read_security_env` never
        // saw them), the original order is kept, the new key is appended.
        assert_eq!(
            std::fs::read_to_string(&path).unwrap(),
            "HOST=0.0.0.0\nMANAGER_TOKEN=mk-keep\nHOSTNAME=0.0.0.0\nMANAGER_WALL_LOCAL_BROWSER=1\n"
        );
        // Turning it off removes only that key.
        let mut env = SecurityEnv::parse(&std::fs::read_to_string(&path).unwrap());
        env.remove(WLB_KEY);
        write_security_env(&path, &env).unwrap();
        assert_eq!(
            std::fs::read_to_string(&path).unwrap(),
            "HOST=0.0.0.0\nMANAGER_TOKEN=mk-keep\nHOSTNAME=0.0.0.0\n"
        );
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(
                std::fs::metadata(&path).unwrap().permissions().mode() & 0o777,
                0o600
            );
        }
    }

    #[tokio::test]
    async fn wall_local_refuses_without_a_password_and_needs_the_key() {
        let _g = lock();
        let path = tmp("security-wl.env");
        std::fs::write(&path, "HOST=127.0.0.1\n").unwrap();
        std::env::remove_var("MANAGER_TOKEN");
        std::env::remove_var(WLB_KEY);
        // No password anywhere: this switch would lock every browser on the box
        // out of a wall with nothing to type into.
        let r = wall_local(br#"{"enabled": true}"#, &path);
        assert_eq!(r.status(), StatusCode::CONFLICT);
        let b = body(r).await;
        assert!(b.contains("No Manager password is set yet"), "{b}");
        assert!(!std::fs::read_to_string(&path).unwrap().contains(WLB_KEY));
        // A body without the key is a 400 that reports the current state.
        let r = wall_local(br#"{"other": 1}"#, &path);
        assert_eq!(r.status(), StatusCode::BAD_REQUEST);
        assert_eq!(
            body(r).await,
            "{\"message\":\"expected {\\\"enabled\\\": true|false}\",\"success\":false,\"wall_local_browser\":false}\n"
        );
    }

    #[test]
    fn utc_iso_matches_pythons_second_precision_utc_stamp() {
        let s = utc_now_iso();
        assert!(s.ends_with("+00:00") && s.len() == 25, "{s}");
        // Cross-check the hand-rolled calendar at the edges, which is where it
        // breaks: the epoch, before it, and a leap day.
        // Values cross-checked against Python's date arithmetic.
        assert_eq!(fmt_days(0), "1970-01-01");
        assert_eq!(fmt_days(-1), "1969-12-31");
        assert_eq!(fmt_days(11_016), "2000-02-29"); // leap day
        assert_eq!(fmt_days(11_017), "2000-03-01"); // and the day after it
        assert_eq!(fmt_days(17_269), "2017-04-13");
        assert_eq!(fmt_days(20_454), "2026-01-01");
    }

    fn fmt_days(days: i64) -> String {
        let (y, m, d) = civil_from_days(days);
        format!("{y:04}-{m:02}-{d:02}")
    }
}
