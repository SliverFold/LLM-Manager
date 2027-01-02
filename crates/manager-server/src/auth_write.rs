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
    /// Insertion-ordered key/value pairs — Python's dict.
    kv: Vec<(String, String)>,
    /// The file's original key order, kept even for keys that were stripped
    /// (Python's `order` list, which `kv.pop` never touches).
    order: Vec<String>,
}

impl SecurityEnv {
    fn parse(text: &str) -> Self {
        let mut kv: Vec<(String, String)> = Vec::new();
        let mut order: Vec<String> = Vec::new();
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
            match kv.iter_mut().find(|(existing, _)| *existing == k) {
                // Python's `kv[k] = v` keeps an existing key's position.
                Some(slot) => slot.1 = v,
                None => kv.push((k.clone(), v)),
            }
            if !order.contains(&k) {
                order.push(k);
            }
        }
        Self { kv, order }
    }

    /// Only the unix phone-access routes read these keys, so the method is
    /// unix-only: on a Windows build it would sit unused and fail the
    /// zero-warning gate.
    #[cfg(unix)]
    fn get(&self, key: &str) -> String {
        self.kv
            .iter()
            .find(|(k, _)| k == key)
            .map(|(_, v)| v.clone())
            .unwrap_or_default()
    }

    fn set(&mut self, key: &str, value: &str) {
        match self.kv.iter_mut().find(|(k, _)| k == key) {
            Some(slot) => slot.1 = value.to_string(),
            // Not in `order` either, so `dump` puts it at the end.
            None => self.kv.push((key.to_string(), value.to_string())),
        }
    }

    /// `kv.pop(key, '')` — and crucially NOT `order.remove(key)`. app.py keeps
    /// the line order even for keys it strips, which is why switching
    /// Networking off and back on puts MANAGER_TOKEN and HOST back on the lines
    /// they were on instead of appending three new ones at the bottom. A single
    /// list would silently re-order a real user's config file.
    fn remove(&mut self, key: &str) {
        self.kv.retain(|(k, _)| k != key);
    }

    /// `_write_security_env`: `KEY=value\n` per key — the surviving `order`
    /// first, then keys that were never in the file.
    fn dump(&self) -> String {
        let mut body = String::new();
        let mut emitted: Vec<&str> = Vec::new();
        for k in &self.order {
            if let Some((_, v)) = self.kv.iter().find(|(ek, _)| ek == k) {
                body.push_str(k);
                body.push('=');
                body.push_str(v);
                body.push('\n');
                emitted.push(k);
            }
        }
        for (k, v) in &self.kv {
            if !emitted.iter().any(|e| e == k) {
                body.push_str(k);
                body.push('=');
                body.push_str(v);
                body.push('\n');
            }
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
pub(crate) fn utc_now_iso() -> String {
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
pub(crate) fn py_repr(v: &Value) -> String {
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

// ---- J.2: the Networking toggle and the token rotation -------------------
//
//   POST /api/phone-access          app.py:6637  `phone_access_set`
//   POST /api/phone-access/rotate   app.py:6710  `phone_access_rotate`
//
// Both write the same `config/security.env` the E.4 writes above own, and both
// decide from the FILE rather than from process env — which is how the shell's
// GET side already reads it (`net_status::phone_state`). Three of app.py's
// process-local effects have no analogue here, and none of them is a gap:
//
//  * app.py mutates its `MANAGER_TOKEN` global so its gate flips without a
//    restart. The shell has no such global: every read goes through
//    `wall::security_env_value`, so a written (or stripped) token is live on
//    the next request — which is what "immediately" meant.
//  * the disable arm tells the backend's peers module to stop probing. With
//    MANAGER_PEERS_OWNER=shell the poller re-reads security.env every tick and
//    the probes die on their own; with the backend owning them, the restart
//    this route fires clears them a second later. Nothing for the shell to do.
//  * rotation does NOT restart anything, so a backend-owned peers poller keeps
//    probing with the OLD token until its next start. Recorded, not papered
//    over; on this rig peers are shell-owned, so the new token lands on the
//    next tick.
//
// Windows keeps relaying both routes: the restart primitive is systemd and the
// firewall note (`_lan_fw_note` → `netsh`) lives on the Python side, so the
// handler is `cfg(unix)` and the route registration is too — the lesson from
// I.5b is that gating only the route leaves the body reaching unix-only code.

/// app.py `_PHONE_KEYS` (l.6384): the keys this toggle owns. Everything else in
/// the file (the wall-local switch, hand-written keys) survives untouched.
#[cfg(unix)]
const PHONE_KEYS: [&str; 3] = ["HOST", "HOSTNAME", "MANAGER_TOKEN"];

/// `secrets.token_urlsafe(24)`: urlsafe base64 of N random bytes with the `=`
/// padding stripped. Python's alphabet is `A-Za-z0-9-_`; 24 bytes is a whole
/// number of groups so the real call yields exactly 32 chars, but the padding
/// rule is written out because the length is not always a multiple of 3.
#[cfg(unix)]
fn token_urlsafe(nbytes: usize) -> String {
    const ALPHA: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    let mut bytes = vec![0u8; nbytes];
    if getrandom::fill(&mut bytes).is_err() {
        // Same last resort peers.rs uses for token_hex; Python would raise.
        let seed = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_secs())
            .unwrap_or(0)
            ^ (std::process::id() as u64) << 32;
        for (i, b) in bytes.iter_mut().enumerate() {
            *b = (seed >> ((i % 8) * 8)) as u8 ^ (i as u8).wrapping_mul(37);
        }
    }
    let mut out = String::with_capacity((nbytes + 2) / 3 * 4);
    for chunk in bytes.chunks(3) {
        let b1 = *chunk.get(1).unwrap_or(&0);
        let b2 = *chunk.get(2).unwrap_or(&0);
        let n = ((chunk[0] as u32) << 16) | ((b1 as u32) << 8) | b2 as u32;
        for i in 0..(chunk.len() * 8 + 5) / 6 {
            out.push(ALPHA[((n >> (18 - 6 * i)) & 0x3f) as usize] as char);
        }
    }
    out
}

/// `_phone_state` against an already-parsed file: the token decides, and
/// 'enabled' additionally requires the `HOST=0.0.0.0` bind the toggle writes.
#[cfg(unix)]
fn phone_state_of(env: &SecurityEnv) -> (String, bool) {
    let tok = env.get("MANAGER_TOKEN");
    let enabled = !tok.is_empty() && env.get("HOST") == "0.0.0.0";
    (tok, enabled)
}

/// The command this route fires, split out so the unit tests can look at the
/// string without restarting the Manager they are running under.
///
/// No `MANAGER_RESTART_UNITS` here: app.py scopes that override to the updater
/// and `/api/manager/restart` (l.6421) precisely so the other restart callers —
/// phone access and autostart — still mean the Manager's own two units.
#[cfg(unix)]
fn manager_restart_command(fam: &str) -> String {
    format!("sleep 1.5; systemctl --user restart {fam}-backend {fam}-frontend")
}

/// app.py's detached restart. The `sleep 1.5` is not decoration: this restart
/// takes down the process that answered the request, and the token plus the QR
/// link have to reach the browser first.
#[cfg(unix)]
fn restart_manager_units(fam: &str) {
    use std::os::unix::process::CommandExt;
    use std::process::{Command, Stdio};
    let _ = Command::new("bash")
        .arg("-c")
        .arg(manager_restart_command(fam))
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .process_group(0) // pc.detached_kwargs(): outlive the process it replaces
        .spawn();
}

/// `phone_access_set` — the Networking card's toggle.
#[cfg(unix)]
pub async fn handle_phone_access_set(
    State(proxy): State<proxy::Proxy>,
    req: axum::extract::Request,
) -> Response {
    let Some(path) = wall::security_env_path() else {
        return config_write::relay_untouched(proxy, req).await;
    };
    wall::serve_local_write(proxy, req, MAX_WRITE_BODY, move |b| {
        phone_set(
            &b,
            &path,
            &|| crate::updater_write::active_unit_family(),
            &|fam| restart_manager_units(fam),
        )
    })
    .await
}

/// `probe` and `fire` are parameters so the unit tests can answer systemd
/// without asking the live host which units it runs — or restarting the Manager
/// they are running under. The parity test proves both against a `systemctl`
/// shim.
#[cfg(unix)]
fn phone_set(
    body: &[u8],
    path: &Path,
    probe: &dyn Fn() -> Option<&'static str>,
    fire: &dyn Fn(&str),
) -> Response {
    // `request.get_json(silent=True) or {}` — a garbage body asks for nothing.
    let data: Value = serde_json::from_slice(body).unwrap_or(Value::Null);
    let want = match &data {
        Value::Object(map) => py_truth(map.get("enabled").unwrap_or(&Value::Null)),
        _ => false,
    };
    let mut env = SecurityEnv::parse(&std::fs::read_to_string(path).unwrap_or_default());
    let (cur_tok, cur_enabled) = phone_state_of(&env);
    if want && cur_enabled {
        // Already on: re-issue the pairing URL with the SAME token, no service
        // churn, and — matching app.py — systemd is never asked. (On Windows
        // this is also the arm that rebuilds the firewall rules; not ported.)
        return config_read::json_response(serde_json::json!({
            "success": true,
            "enabled": true,
            "token": cur_tok,
            "pairing_url": crate::net_status::phone_pairing_url(&cur_tok),
            "message": "Networking was already on.",
        }));
    }
    // app.py resolves the unit family twice on this path (`_systemd_units_active`,
    // then `_unit_names` resolving it again); once answers both. Nothing above
    // this line runs a CLI.
    let Some(fam) = probe() else {
        return config_read::json_status(
            StatusCode::BAD_REQUEST,
            serde_json::json!({
                "success": false,
                "message": "Networking needs the service install \u{2014} AppImage \
                            and ad-hoc runs stay loopback-only.",
            }),
        );
    };
    for key in PHONE_KEYS {
        env.remove(key);
    }
    let mut tok = String::new();
    if want {
        // Keep an existing token, so a disable/enable round-trip does not
        // evict every phone that already scanned the QR.
        tok = if cur_tok.is_empty() {
            format!("mk-{}", token_urlsafe(24))
        } else {
            cur_tok
        };
        env.set("HOST", "0.0.0.0");
        env.set("HOSTNAME", "0.0.0.0");
        env.set("MANAGER_TOKEN", &tok);
    }
    if let Err(msg) = write_security_env(path, &env) {
        return config_read::json_status(
            StatusCode::INTERNAL_SERVER_ERROR,
            serde_json::json!({"success": false, "message": msg}),
        );
    }
    fire(fam);
    config_read::json_response(serde_json::json!({
        "success": true,
        "enabled": want,
        "token": tok,
        "pairing_url": crate::net_status::phone_pairing_url(&tok),
        "restarting": true,
        "message": if want {
            "Networking on \u{2014} scan the QR (or open the link) on the device. Both \
             services restart now; reload the dashboard after a few seconds."
        } else {
            "Networking off \u{2014} LAN callers are refused again; sockets re-bind to \
             loopback shortly."
        },
    }))
}

/// `phone_access_rotate` — a new token, old pairings die now.
#[cfg(unix)]
pub async fn handle_phone_access_rotate(
    State(proxy): State<proxy::Proxy>,
    req: axum::extract::Request,
) -> Response {
    let Some(path) = wall::security_env_path() else {
        return config_write::relay_untouched(proxy, req).await;
    };
    wall::serve_local_write(proxy, req, MAX_WRITE_BODY, move |b| {
        phone_rotate(&b, &path)
    })
    .await
}

#[cfg(unix)]
fn phone_rotate(_body: &[u8], path: &Path) -> Response {
    let mut env = SecurityEnv::parse(&std::fs::read_to_string(path).unwrap_or_default());
    if !phone_state_of(&env).1 {
        return config_read::json_status(
            StatusCode::BAD_REQUEST,
            serde_json::json!({"success": false, "message": "Networking is off."}),
        );
    }
    let tok = format!("mk-{}", token_urlsafe(24));
    // `kv['MANAGER_TOKEN'] = tok` on a key that already exists: the line keeps
    // its position in the file, which is what SecurityEnv::set does.
    env.set("MANAGER_TOKEN", &tok);
    if let Err(msg) = write_security_env(path, &env) {
        return config_read::json_status(
            StatusCode::INTERNAL_SERVER_ERROR,
            serde_json::json!({"success": false, "message": msg}),
        );
    }
    config_read::json_response(serde_json::json!({
        "success": true,
        "token": tok,
        "pairing_url": crate::net_status::phone_pairing_url(&tok),
        "message": "New token issued \u{2014} old pairings stop immediately; scan the \
                    new link on phones.",
    }))
}

/// Windows answers both POSTs by relaying: the restart this route fires is
/// systemd, and the firewall note app.py appends is `netsh` work the Python
/// backend owns (docs/windows-parity-plan.md port-or-hide table). Keeping these
/// as relay stubs instead of cfg-ing the registration keeps one route table for
/// both platforms — the pattern the peers POST and the auth writes already use.
#[cfg(not(unix))]
pub async fn handle_phone_access_set(
    State(proxy): State<proxy::Proxy>,
    req: axum::extract::Request,
) -> Response {
    config_write::relay_untouched(proxy, req).await
}

#[cfg(not(unix))]
pub async fn handle_phone_access_rotate(
    State(proxy): State<proxy::Proxy>,
    req: axum::extract::Request,
) -> Response {
    config_write::relay_untouched(proxy, req).await
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// These tests touch process env (MANAGER_TOKEN, WLB) and throwaway files;
    /// serialize them so they cannot see each other's state.
    fn lock() -> std::sync::MutexGuard<'static, ()> {
        crate::test_env::env_lock()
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

    // ---- J.2: the Networking toggle and the rotation ----------------------
    //
    // `fam` is passed in and `restart` is false: probing systemd here would ask
    // the live host which units it runs, and restarting them from a test would
    // bounce the Manager the tests are running under. Both are proven against a
    // `systemctl` shim in tests/test_shell_parity_phase_j2.py.

    #[cfg(unix)]
    fn sec_env(name: &str, body: &str) -> std::path::PathBuf {
        let path = tmp(name);
        std::fs::write(&path, body).unwrap();
        path
    }

    /// The `probe` seam: answer the unit family without asking the live host.
    #[cfg(unix)]
    fn probe_of(fam: Option<&'static str>) -> impl Fn() -> Option<&'static str> {
        move || fam
    }

    /// The `fire` seam for tests that are not watching the restart.
    #[cfg(unix)]
    fn no_fire() -> impl Fn(&str) {
        |_| {}
    }

    /// A `fire` seam that records, so a test can see the restart was aimed at
    /// the family the probe named.
    #[cfg(unix)]
    fn fired_recorder() -> (std::rc::Rc<std::cell::RefCell<Vec<String>>>, impl Fn(&str)) {
        let log = std::rc::Rc::new(std::cell::RefCell::new(Vec::new()));
        let out = log.clone();
        (log, move |f: &str| out.borrow_mut().push(f.to_string()))
    }

    /// `mk-` + 32 urlsafe characters — `secrets.token_urlsafe(24)`.
    #[cfg(unix)]
    fn assert_pairing_token(tok: &str) {
        assert!(tok.starts_with("mk-"), "{tok}");
        let tail = &tok[3..];
        assert_eq!(tail.len(), 32, "{tok}");
        assert!(
            tail.bytes()
                .all(|c| c.is_ascii_alphanumeric() || c == b'-' || c == b'_'),
            "{tok}"
        );
    }

    #[cfg(unix)]
    fn live_token(path: &std::path::Path) -> String {
        SecurityEnv::parse(&std::fs::read_to_string(path).unwrap()).get("MANAGER_TOKEN")
    }

    #[cfg(unix)]
    fn phone_keys(path: &std::path::Path) -> Vec<String> {
        std::fs::read_to_string(path)
            .unwrap()
            .lines()
            .filter(|l| !l.starts_with('#'))
            .map(String::from)
            .collect()
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn enable_writes_the_three_keys_and_keeps_everything_else() {
        let _g = lock();
        let path = sec_env(
            "sec-enable.env",
            "# hand-written note\nOTHER=keep\nMANAGER_WALL_LOCAL_BROWSER=1\n",
        );
        let r = phone_set(
            br#"{"enabled":true}"#,
            &path,
            &probe_of(Some("vllm-manager")),
            &no_fire(),
        );
        assert_eq!(r.status(), StatusCode::OK);
        let v: Value = serde_json::from_str(&body(r).await).unwrap();
        assert_eq!(v["success"], serde_json::json!(true));
        assert_eq!(v["enabled"], serde_json::json!(true));
        assert_eq!(v["restarting"], serde_json::json!(true));
        let tok = v["token"].as_str().unwrap().to_string();
        assert_pairing_token(&tok);
        assert_eq!(live_token(&path), tok, "the file is the truth");
        // The untouched lines keep their place and the comment survives; the
        // three keys this route owns land after them, in app.py's set order.
        let lines = phone_keys(&path);
        assert_eq!(&lines[..2], ["OTHER=keep", "MANAGER_WALL_LOCAL_BROWSER=1"]);
        assert_eq!(&lines[2..4], ["HOST=0.0.0.0", "HOSTNAME=0.0.0.0"]);
        assert_eq!(lines[4], format!("MANAGER_TOKEN={tok}"));
        // pairing_url is LAN-IP dependent, so only the shape is checked here.
        let url = v["pairing_url"].as_str().unwrap();
        if !url.is_empty() {
            assert!(url.ends_with(&format!("?token={tok}")), "{url}");
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(
                std::fs::metadata(&path).unwrap().permissions().mode() & 0o777,
                0o600
            );
        }
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn enabling_again_is_a_no_op_that_re_shows_the_same_token() {
        let _g = lock();
        let path = sec_env("sec-twice.env", "OTHER=keep\n");
        let r1 = phone_set(
            br#"{"enabled":true}"#,
            &path,
            &probe_of(Some("vllm-manager")),
            &no_fire(),
        );
        assert_eq!(r1.status(), StatusCode::OK);
        let first: Value = serde_json::from_str(&body(r1).await).unwrap();
        let before = std::fs::read_to_string(&path).unwrap();
        let fired = fired_recorder();
        let r2 = phone_set(
            br#"{"enabled":true}"#,
            &path,
            &probe_of(Some("vllm-manager")),
            &fired.1,
        );
        let second: Value = serde_json::from_str(&body(r2).await).unwrap();
        assert_eq!(second["message"], serde_json::json!("Networking was already on."));
        assert_eq!(second["token"], first["token"], "phones stay paired");
        assert_eq!(std::fs::read_to_string(&path).unwrap(), before);
        assert!(second.get("restarting").is_none(), "no service churn on this arm");
        assert!(fired.0.borrow().is_empty(), "and no restart is fired");
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn disable_strips_exactly_the_phone_keys() {
        let _g = lock();
        let path = sec_env("sec-off.env", "OTHER=keep\nMANAGER_WALL_LOCAL_BROWSER=1\n");
        let r = phone_set(
            br#"{"enabled":true}"#,
            &path,
            &probe_of(Some("vllm-manager")),
            &no_fire(),
        );
        assert_eq!(r.status(), StatusCode::OK);
        let _ = body(r).await;
        let fired = fired_recorder();
        let r = phone_set(
            br#"{"enabled":false}"#,
            &path,
            &probe_of(Some("vllm-manager")),
            &fired.1,
        );
        assert_eq!(&*fired.0.borrow(), &["vllm-manager".to_string()], "switching off restarts both units too");
        let v: Value = serde_json::from_str(&body(r).await).unwrap();
        assert_eq!(v["token"], serde_json::json!(""));
        assert_eq!(v["pairing_url"], serde_json::json!(""));
        assert_eq!(
            phone_keys(&path),
            ["OTHER=keep", "MANAGER_WALL_LOCAL_BROWSER=1"],
            "the toggle's three keys go, nothing else does"
        );
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn without_a_service_install_the_toggle_refuses_to_bind() {
        let _g = lock();
        let path = sec_env("sec-nounits.env", "OTHER=keep\n");
        let before = std::fs::read_to_string(&path).unwrap();
        let r = phone_set(br#"{"enabled":true}"#, &path, &probe_of(None), &no_fire());
        assert_eq!(r.status(), StatusCode::BAD_REQUEST);
        let v: Value = serde_json::from_str(&body(r).await).unwrap();
        assert_eq!(v["success"], serde_json::json!(false));
        assert!(
            v["message"]
                .as_str()
                .unwrap()
                .starts_with("Networking needs the service install"),
            "{v}"
        );
        assert_eq!(std::fs::read_to_string(&path).unwrap(), before, "no half-bind");
    }

    /// The drift the J.2 parity test caught. `_read_security_env` returns the
    /// file's key `order` alongside its `kv`, and `_phone_state` pops from `kv`
    /// but never from `order` — so a key that is still in the file keeps its
    /// original line when this route re-sets it, and only the keys that were
    /// absent get appended. A single ordered list put the token at the bottom
    /// and reordered a real user's config file on every toggle.
    #[cfg(unix)]
    #[tokio::test]
    async fn a_key_already_in_the_file_keeps_its_line() {
        let _g = lock();
        let path = sec_env(
            "j2_position",
            "HOST=0.0.0.0\nMANAGER_TOKEN=mk-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n\
             OTHER=keep\nHOSTNAME=0.0.0.0\n",
        );
        let fired = fired_recorder();
        let r = phone_set(
            br#"{"enabled":false}"#,
            &path,
            &probe_of(Some("vllm-manager")),
            &fired.1,
        );
        assert_eq!(r.status(), StatusCode::OK);
        assert_eq!(
            std::fs::read_to_string(&path).unwrap(),
            "OTHER=keep\n",
            "the stripped keys vanish and the rest keeps its order"
        );
        // A fresh enable: the three keys were stripped and the file was
        // rewritten, so their old lines no longer exist to return to — they are
        // appended, in the order app.py assigns them.
        let r = phone_set(
            br#"{"enabled":true}"#,
            &path,
            &probe_of(Some("vllm-manager")),
            &fired.1,
        );
        assert_eq!(r.status(), StatusCode::OK);
        let keys = |p: &std::path::Path| -> Vec<String> {
            SecurityEnv::parse(&std::fs::read_to_string(p).unwrap())
                .dump()
                .lines()
                .map(|l| l.split('=').next().unwrap().to_string())
                .collect()
        };
        assert_eq!(
            keys(&path),
            vec!["OTHER", "HOST", "HOSTNAME", "MANAGER_TOKEN"],
            "nothing to inherit, so they land at the end"
        );
        // Now a toggle where the token was never stripped away first: line 2
        // stays line 2, and the two keys that were absent get appended.
        let keep = sec_env(
            "j2_keep_line",
            "OTHER=keep\nMANAGER_TOKEN=mk-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n",
        );
        let r = phone_set(
            br#"{"enabled":true}"#,
            &keep,
            &probe_of(Some("vllm-manager")),
            &fired.1,
        );
        assert_eq!(r.status(), StatusCode::OK);
        assert_eq!(
            std::fs::read_to_string(&keep).unwrap(),
            "OTHER=keep\nMANAGER_TOKEN=mk-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n\
             HOST=0.0.0.0\nHOSTNAME=0.0.0.0\n",
            "the surviving key holds its place"
        );
        assert_eq!(fired.0.borrow().len(), 3, "each toggle restarts once");
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn rotation_needs_a_live_token_and_rewrites_it_in_place() {
        let _g = lock();
        let path = sec_env("sec-rotate.env", "OTHER=keep\n");
        let r = phone_rotate(b"{}", &path);
        assert_eq!(r.status(), StatusCode::BAD_REQUEST);
        assert_eq!(
            serde_json::from_str::<Value>(&body(r).await).unwrap()["message"],
            serde_json::json!("Networking is off.")
        );
        let r = phone_set(
            br#"{"enabled":true}"#,
            &path,
            &probe_of(Some("vllm-manager")),
            &no_fire(),
        );
        let first: Value = serde_json::from_str(&body(r).await).unwrap();
        let old = first["token"].as_str().unwrap().to_string();
        let r = phone_rotate(b"{}", &path);
        let v: Value = serde_json::from_str(&body(r).await).unwrap();
        let fresh = v["token"].as_str().unwrap().to_string();
        assert_pairing_token(&fresh);
        assert_ne!(fresh, old, "the old pairing is dead");
        assert_eq!(live_token(&path), fresh);
        // `kv['MANAGER_TOKEN'] = tok` on a key that exists: same line position,
        // no duplicate.
        let lines = phone_keys(&path);
        assert_eq!(lines[3], format!("MANAGER_TOKEN={fresh}"), "{lines:?}");
        assert_eq!(lines.iter().filter(|l| l.starts_with("MANAGER_TOKEN=")).count(), 1);
    }

    #[cfg(unix)]
    #[test]
    fn token_urlsafe_is_pythons_urlsafe_base64() {
        let a = token_urlsafe(24);
        let b = token_urlsafe(24);
        assert_eq!(a.len(), 32, "24 bytes -> 32 chars, padding stripped");
        assert_ne!(a, b);
        assert!(a
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || c == b'-' || c == b'_'));
        // The padding rule for the lengths Python's callers might ask for:
        // 1 byte -> 2 chars, 2 -> 3, 3 -> 4, and never a '='.
        for (n, want) in [
            (1usize, 2usize),
            (2, 3),
            (3, 4),
            (6, 8),
            (12, 16),
            (18, 24),
            (24, 32),
        ] {
            let t = token_urlsafe(n);
            assert_eq!(t.len(), want, "nbytes={n}");
            assert!(!t.contains('='), "nbytes={n}");
        }
    }

    #[cfg(unix)]
    #[test]
    fn the_restart_command_is_what_app_py_detaches() {
        assert_eq!(
            manager_restart_command("vllm-manager"),
            "sleep 1.5; systemctl --user restart vllm-manager-backend vllm-manager-frontend"
        );
        assert_eq!(
            manager_restart_command("llm-manager"),
            "sleep 1.5; systemctl --user restart llm-manager-backend llm-manager-frontend"
        );
    }
}
