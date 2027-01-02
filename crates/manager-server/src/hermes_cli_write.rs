//! E.8: the Hermes routes whose work is a `hermes` CLI subprocess.
//!
//! ```text
//! POST /api/theme/hermes              set display.skin on every profile
//! POST /api/hermes/profiles/remove    delete one profile (guards + CLI)
//! POST /api/hermes/context            model.context_length (+ read-back)
//! POST /api/hermes/switch             model.base_url + gateway restart
//! ```
//!
//! These are the remaining non-`installer` writes that touch only files, the
//! CLI and systemd — nothing lives in the backend process, so the shell can
//! own them. The gate is the same `wall::serve_local_write_choice` (D.13) as
//! every other write; the relay fallback stays byte-identical because the
//! backend answers the identical request.
//!
//! The env each route builds differs, and the difference is the point of the
//! parity test:
//!  * skin set:  `HERMES_HOME=home` per profile, CLI path from `_hermes_bin()`.
//!  * remove:    PATH + the fixed bin dir (`installer.hermes_extra_path()`),
//!    `HERMES_HOME=hermes_root()`, bare `hermes` resolved through PATH.
//!  * context/switch: PATH + `installer.hermes_extra_path()`, bare `hermes`.
//!  * switch restart: `systemctl --user restart hermes-gateway` (POSIX; the
//!    Windows branch runs `hermes gateway restart` and never builds here).
//!
//! Deviations from Python, all in the safe direction, all recorded where they
//! occur:
//!  * an unparsable port / a hostile profile token raises in Python (Flask
//!    500); the shell answers the route's own 400 text.
//!  * a CLI that cannot spawn or that times out raises in Python; the shell
//!    reproduces `str(FileNotFoundError)` / `str(TimeoutExpired)` byte for
//!    byte inside the route's error envelope, so the visible text matches.

use axum::extract::State;
use axum::http::StatusCode;
use axum::response::Response;
use serde_json::{json, Value};

use crate::config_read;
use crate::hermes_card;
use crate::proxy;
use crate::wall;

pub(crate) const MAX_WRITE_BODY: usize = 1 << 20;

/// app.py: `_HERMES_CLI_T = 60`.
const CLI_T: u64 = 60;

// ---------------------------------------------------------------------------
// shared bits
// ---------------------------------------------------------------------------

/// `os.environ.copy()` plus the PATH addition — Command inherits the parent
/// environment, so only PATH is re-stamped, `os.pathsep`-joined like Python.
pub(crate) fn path_env(extra: &str) -> (&'static str, String) {
    let path = std::env::var("PATH").unwrap_or_default();
    ("PATH", format!("{path}:{extra}"))
}

pub(crate) fn hermes_extra_path() -> String {
    #[cfg(windows)]
    {
        hermes_card::hermes_root()
            .map(|r| r.join("bin").display().to_string())
            .unwrap_or_else(|| "bin".into())
    }
    #[cfg(not(windows))]
    {
        let home = std::env::var("HOME").unwrap_or_default();
        format!("{home}/.hermes/hermes-agent/.hermes/bin")
    }
}

/// Spawn `bin …argv`, inheriting the environment plus `env_extra`, draining
/// both pipes in threads while waiting (what `communicate()` protects Python
/// from: a chatty CLI cannot fill a 64 KiB pipe and stall the wait).
/// `None` = could not spawn (Python: FileNotFoundError). A timeout KILLS the
/// child and reports rc = -9 (Python kills too); callers turn both sentinels
/// into the byte-exact Python exception text.
fn run_cli(
    bin: &str,
    argv: &[&str],
    timeout_s: u64,
    env_extra: &[(&str, String)],
) -> Option<(i32, String, String)> {
    use std::io::Read;
    use std::process::Stdio;
    let mut cmd = std::process::Command::new(bin);
    cmd.args(argv)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    for (k, v) in env_extra {
        cmd.env(k, v);
    }
    // The Python calls pass no cwd: the subprocess runs in the manager's cwd,
    // which is what this process already has. Command inherits it.
    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(_) => return None,
    };
    let out_h = child.stdout.take().map(|mut p| {
        std::thread::spawn(move || {
            let mut buf = Vec::new();
            let _ = p.read_to_end(&mut buf);
            buf
        })
    });
    let err_h = child.stderr.take().map(|mut p| {
        std::thread::spawn(move || {
            let mut buf = Vec::new();
            let _ = p.read_to_end(&mut buf);
            buf
        })
    });
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(timeout_s);
    let mut timed_out = false;
    let status = loop {
        match child.try_wait() {
            Ok(Some(s)) => break s,
            Ok(None) => {
                if std::time::Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    timed_out = true;
                    break std::process::ExitStatus::default();
                }
                std::thread::sleep(std::time::Duration::from_millis(50));
            }
            Err(_) => break std::process::ExitStatus::default(),
        }
    };
    let stdout = out_h.map(|h| h.join().unwrap_or_default()).unwrap_or_default();
    let stderr = err_h.map(|h| h.join().unwrap_or_default()).unwrap_or_default();
    let code = if timed_out { -9 } else { status.code().unwrap_or(-1) };
    Some((
        code,
        String::from_utf8_lossy(&stdout).into_owned(),
        String::from_utf8_lossy(&stderr).into_owned(),
    ))
}

/// Python's `int(x)` for JSON values: bool counts (True -> 1), floats
/// truncate toward zero, a string is trimmed, carries one optional sign, and
/// must then be all digits. `None` = the ValueError Python raises.
pub(crate) fn py_int(v: &Value) -> Option<i64> {
    match v {
        Value::Bool(b) => Some(if *b { 1 } else { 0 }),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                Some(i)
            } else if let Some(f) = n.as_f64() {
                Some(f.trunc() as i64)
            } else {
                None
            }
        }
        Value::String(s) => {
            let t = s.trim();
            let (neg, digits) = match t.strip_prefix('-') {
                Some(d) => (true, d),
                None => (false, t.strip_prefix('+').unwrap_or(t)),
            };
            if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
                return None;
            }
            let n: i64 = digits.parse().ok()?;
            Some(if neg { -n } else { n })
        }
        _ => None,
    }
}

/// `traincenter.security.safe_token` charset, same class as
/// hermes_write::safe_profile (kept local: this route's guard differs).
pub(crate) fn token_ok(s: &str) -> bool {
    s.len() <= 64
        && s.chars().next().is_some_and(|c| c.is_ascii_alphanumeric())
        && s.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'))
}

/// Python's `repr(str)` as used by `'Unknown skin: %r' % name`: single
/// quotes, backslash escapes; a value containing `'` but no `"` flips to
/// double quotes exactly like CPython.
pub(crate) fn py_repr_str(s: &str) -> String {
    if s.contains('\'') && !s.contains('"') {
        let mut alt = String::new();
        for c in s.chars() {
            match c {
                '\n' => alt.push_str("\\n"),
                '\r' => alt.push_str("\\r"),
                '\t' => alt.push_str("\\t"),
                '\\' => alt.push_str("\\\\"),
                c => alt.push(c),
            }
        }
        return format!("\"{alt}\"");
    }
    let mut body = String::new();
    for c in s.chars() {
        match c {
            '\n' => body.push_str("\\n"),
            '\r' => body.push_str("\\r"),
            '\t' => body.push_str("\\t"),
            '\\' => body.push_str("\\\\"),
            '\'' => body.push_str("\\'"),
            c => body.push(c),
        }
    }
    format!("'{body}'")
}

/// `str(TimeoutExpired)`: `Command '[<argv elements, repr-quoted>]' timed out
/// after N seconds`.
pub(crate) fn py_timeout(cmd_bin: &str, argv: &[&str], secs: u64) -> String {
    let parts: Vec<String> = std::iter::once(cmd_bin)
        .chain(argv.iter().copied())
        .map(py_repr_str)
        .collect();
    format!("Command '[{}]' timed out after {secs} seconds", parts.join(", "))
}

/// `str(FileNotFoundError)` from a subprocess spawn:
/// `[Errno 2] No such file or directory: 'bin'`.
pub(crate) fn py_spawn_err(bin: &str) -> String {
    format!("[Errno 2] No such file or directory: {}", py_repr_str(bin))
}

pub(crate) enum Cli {
    SpawnFailed,
    TimedOut,
    Ran { rc: i32, out: String, err: String },
}

pub(crate) fn cli(bin: &str, argv: &[&str], timeout_s: u64, env_extra: &[(&str, String)]) -> Cli {
    match run_cli(bin, argv, timeout_s, env_extra) {
        None => Cli::SpawnFailed,
        Some((-9, _, _)) => Cli::TimedOut,
        Some((rc, out, err)) => Cli::Ran { rc, out, err },
    }
}

// ---------------------------------------------------------------------------
// POST /api/theme/hermes  (app.py:set_theme_hermes)
// ---------------------------------------------------------------------------

pub async fn handle_theme_set(State(proxy): State<proxy::Proxy>, req: axum::extract::Request) -> Response {
    wall::serve_local_write_choice(proxy, req, MAX_WRITE_BODY, |b| {
        wall::WriteChoice::Local(write_theme_set(&b))
    })
    .await
}

fn write_theme_set(body: &[u8]) -> Response {
    let data: Value = serde_json::from_slice(body).unwrap_or(json!({}));
    // `name = (json or {}).get('skin') or ''` — every falsy value (null,
    // false, 0, "") becomes ''; a truthy non-string stays and simply fails
    // membership, printed with %r.
    let name_val = data.get("skin").cloned().unwrap_or(Value::Null);
    let name_owned: String = match &name_val {
        Value::String(s) if !s.is_empty() => s.clone(),
        v if crate::service_cfg::py_truth(v) => match v {
            Value::Number(n) => n.to_string(),
            Value::Bool(true) => "True".into(),
            other => other.as_str().map(String::from).unwrap_or_else(|| other.to_string()),
        },
        _ => String::new(),
    };
    let name = name_owned.as_str();
    let valid: Vec<String> = hermes_card::skin_list()
        .iter()
        .filter_map(|s| s.get("name").and_then(|n| n.as_str()).map(String::from))
        .collect();
    if !valid.iter().any(|v| v == name) {
        return config_read::json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false, "error": format!("Unknown skin: {}", py_repr_str(name))}),
        );
    }
    let binpath = match hermes_card::hermes_bin() {
        Some(p) => p,
        None => {
            return config_read::json_status(
                StatusCode::INTERNAL_SERVER_ERROR,
                json!({"success": false, "error": "hermes CLI not found"}),
            )
        }
    };
    let root = match hermes_card::hermes_root() {
        Some(r) => r,
        None => {
            return config_read::json_status(
                StatusCode::INTERNAL_SERVER_ERROR,
                json!({"success": false, "error": "hermes CLI not found"}),
            )
        }
    };
    let bin = binpath.display().to_string();
    let mut results = Vec::new();
    for home in hermes_card::profile_homes(&root) {
        if !home.join("config.yaml").exists() {
            continue;
        }
        // _profile_name: 'default' for the root home, the dir name otherwise.
        let pname = if home == root {
            "default".to_string()
        } else {
            home.file_name().map(|s| s.to_string_lossy().into_owned()).unwrap_or_default()
        };
        let argv = ["config", "set", "display.skin", name];
        let (ok, detail) = match cli(&bin, &argv, CLI_T, &[("HERMES_HOME".into(), home.display().to_string())]) {
            Cli::SpawnFailed => (false, py_spawn_err(&bin).chars().take(200).collect::<String>()),
            Cli::TimedOut => {
                let s = py_timeout(&bin, &argv, CLI_T);
                (false, s.chars().take(200).collect::<String>())
            }
            Cli::Ran { rc, out, err } => {
                if rc == 0 {
                    (true, String::new())
                } else {
                    // ((p.stderr or p.stdout) or '').strip()[:200]
                    let raw = if err.is_empty() { out.as_str() } else { err.as_str() };
                    (false, raw.trim().chars().take(200).collect::<String>())
                }
            }
        };
        results.push(json!({"profile": pname, "ok": ok, "detail": detail}));
    }
    // all() over an empty list is True in Python, so no homes = success.
    let all_ok = results.iter().all(|r| r.get("ok").and_then(Value::as_bool).unwrap_or(false));
    config_read::json_response(json!({"success": all_ok, "results": results}))
}

// ---------------------------------------------------------------------------
// POST /api/hermes/profiles/remove  (app.py:hermes_profiles_remove)
// ---------------------------------------------------------------------------

pub async fn handle_profiles_remove(State(proxy): State<proxy::Proxy>, req: axum::extract::Request) -> Response {
    wall::serve_local_write_choice(proxy, req, MAX_WRITE_BODY, |b| {
        wall::WriteChoice::Local(write_profiles_remove(&b))
    })
    .await
}

fn write_profiles_remove(body: &[u8]) -> Response {
    let data: Value = serde_json::from_slice(body).unwrap_or(json!({}));
    let name = data.get("profile").and_then(Value::as_str).unwrap_or("").trim().to_string();
    // The literal guard:
    // `not name or name == 'default' or '/' in name or '\\' in name or
    //  name.startswith('.') or '..' in name`.
    if name.is_empty()
        || name == "default"
        || name.contains('/')
        || name.contains('\\')
        || name.starts_with('.')
        || name.contains("..")
    {
        return config_read::json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false, "message": "invalid profile name"}),
        );
    }
    // _hermes_profile_dir(name): safe_token -> _path_safe -> resolve confined
    // to the profiles root. Python RAISES on a hostile token (a 500); the
    // shell answers the same 400 text as the guard above — recorded
    // deviation. (Python also nulls _HPROF_CACHE on several paths; that is
    // the backend's in-memory list cache and needs no port — see the
    // hermes_write.rs header note.)
    if !token_ok(&name) {
        return config_read::json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false, "message": "invalid profile name"}),
        );
    }
    let root = match hermes_card::hermes_root() {
        Some(r) => r,
        None => {
            return config_read::json_status(
                StatusCode::BAD_REQUEST,
                json!({"success": false, "message": "invalid profile name"}),
            )
        }
    };
    let proot = root.join("profiles");
    let proot = proot.canonicalize().unwrap_or(proot);
    let joined = proot.join(&name);
    let home = joined.canonicalize().unwrap_or(joined);
    if home.parent() != Some(proot.as_path()) || !home.is_dir() {
        return config_read::json_status(
            StatusCode::NOT_FOUND,
            json!({"success": false, "message": "profile not found"}),
        );
    }
    // env: _hermes_env() (PATH add) + HERMES_HOME=hermes_root(); bare
    // 'hermes' through PATH. Python IGNORES the CLI exit code — only an
    // exception (spawn/timeout) answers early, with f'delete failed: {e}'.
    let pe = path_env(&hermes_extra_path());
    let env = [pe, ("HERMES_HOME", root.display().to_string())];
    let argv = ["profile", "delete", name.as_str(), "-y"];
    match cli("hermes", &argv, CLI_T, &env) {
        Cli::SpawnFailed => {
            return config_read::json_status(
                StatusCode::INTERNAL_SERVER_ERROR,
                json!({"success": false, "message": format!("delete failed: {}", py_spawn_err("hermes"))}),
            );
        }
        Cli::TimedOut => {
            return config_read::json_status(
                StatusCode::INTERNAL_SERVER_ERROR,
                json!({"success": false, "message": format!("delete failed: {}", py_timeout("hermes", &argv, CLI_T))}),
            );
        }
        Cli::Ran { .. } => {}
    }
    if home.is_dir() {
        return config_read::json_status(
            StatusCode::INTERNAL_SERVER_ERROR,
            json!({"success": false, "message": format!("profile {name} still on disk after delete")}),
        );
    }
    config_read::json_response(json!({"success": true, "message": format!("Profile {name} removed")}))
}

// ---------------------------------------------------------------------------
// POST /api/hermes/context  (app.py:set_hermes_context)
// ---------------------------------------------------------------------------

pub async fn handle_context(State(proxy): State<proxy::Proxy>, req: axum::extract::Request) -> Response {
    wall::serve_local_write_choice(proxy, req, MAX_WRITE_BODY, |b| {
        wall::WriteChoice::Local(write_hermes_context(&b))
    })
    .await
}

fn write_hermes_context(body: &[u8]) -> Response {
    let data: Value = serde_json::from_slice(body).unwrap_or(json!({}));
    // `ctx = data.get('context_length')` then `if ctx is None` — a JSON null
    // is Python None, i.e. 'required'.
    let raw = match data.get("context_length") {
        Some(v) if !v.is_null() => v.clone(),
        _ => {
            return config_read::json_status(
                StatusCode::BAD_REQUEST,
                json!({"success": false, "message": "context_length is required"}),
            )
        }
    };
    let Some(mut ctx) = py_int(&raw) else {
        return config_read::json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false, "message": "context_length must be an integer"}),
        );
    };
    if !(0..=262144).contains(&ctx) {
        return config_read::json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false, "message": "context_length must be 0-262144"}),
        );
    }
    let pe = path_env(&hermes_extra_path());
    let ctx_s = ctx.to_string();
    let argv = ["config", "set", "model.context_length", ctx_s.as_str()];
    match cli("hermes", &argv, CLI_T, &[pe.clone()]) {
        // except Exception as e -> jsonify(str(e)) with NO status: 200.
        Cli::SpawnFailed => {
            return config_read::json_response(json!({"success": false, "message": py_spawn_err("hermes")}))
        }
        Cli::TimedOut => {
            return config_read::json_response(json!({"success": false, "message": py_timeout("hermes", &argv, CLI_T)}))
        }
        Cli::Ran { rc, err, .. } if rc != 0 => {
            // f'Failed to set context_length: {result.stderr}' — raw stream,
            // no strip, and also a 200 (no status code in the route).
            return config_read::json_response(
                json!({"success": false, "message": format!("Failed to set context_length: {err}")}),
            );
        }
        Cli::Ran { .. } => {}
    }
    // Verify it landed: int(verify.stdout.strip()); any failure is swallowed
    // (`except Exception: pass`), leaving the requested value in the answer.
    let vargv = ["config", "get", "model.context_length"];
    if let Cli::Ran { rc: 0, out, .. } = cli("hermes", &vargv, 10, &[pe.clone()]) {
        if let Some(n) = py_int(&Value::String(out.trim().to_string())) {
            ctx = n;
        }
    }
    config_read::json_response(json!({
        "success": true,
        "message": format!("Hermes context_length set to {ctx}"),
        "context_length": ctx,
    }))
}

// ---------------------------------------------------------------------------
// POST /api/hermes/switch  (app.py:switch_hermes_port)
// ---------------------------------------------------------------------------

pub async fn handle_switch(State(proxy): State<proxy::Proxy>, req: axum::extract::Request) -> Response {
    wall::serve_local_write_choice(proxy, req, MAX_WRITE_BODY, |b| {
        wall::WriteChoice::Local(write_hermes_switch(&b))
    })
    .await
}

fn write_hermes_switch(body: &[u8]) -> Response {
    let data: Value = serde_json::from_slice(body).unwrap_or(json!({}));
    let Some(port) = data.get("port") else {
        return config_read::json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false, "message": "Invalid port"}),
        );
    };
    // `not port or not (1024 <= int(port) <= 65535)`. An unparsable port
    // raises int() uncaught in Python (a 500); the shell answers the same 400
    // text as an out-of-range port — recorded deviation.
    if !crate::service_cfg::py_truth(port) {
        return config_read::json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false, "message": "Invalid port"}),
        );
    }
    let Some(port) = py_int(port) else {
        return config_read::json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false, "message": "Invalid port"}),
        );
    };
    if !(1024..=65535).contains(&port) {
        return config_read::json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false, "message": "Invalid port"}),
        );
    }
    // base_url formats the INT port, so '8081' and 8081 and 8081.9 all land
    // on http://127.0.0.1:8081/v1 exactly as Python's int(port) does.
    let base_url = format!("http://127.0.0.1:{port}/v1");
    let pe = path_env(&hermes_extra_path());
    let argv = ["config", "set", "model.base_url", base_url.as_str()];
    match cli("hermes", &argv, CLI_T, &[pe.clone()]) {
        Cli::SpawnFailed => {
            return config_read::json_response(json!({"success": false, "message": py_spawn_err("hermes")}))
        }
        Cli::TimedOut => {
            return config_read::json_response(json!({"success": false, "message": py_timeout("hermes", &argv, CLI_T)}))
        }
        Cli::Ran { rc, err, .. } if rc != 0 => {
            return config_read::json_response(
                json!({"success": false, "message": format!("Failed to set config: {err}")}),
            );
        }
        Cli::Ran { .. } => {}
    }
    #[cfg(not(windows))]
    {
        // err = result.stderr, RAW (not stripped), and a 200 body.
        let rargv = ["--user", "restart", "hermes-gateway"];
        match cli("systemctl", &rargv, 15, &[]) {
            Cli::SpawnFailed => {
                return config_read::json_response(json!({"success": false, "message": py_spawn_err("systemctl")}))
            }
            Cli::TimedOut => {
                return config_read::json_response(
                    json!({"success": false, "message": py_timeout("systemctl", &rargv, 15)}),
                )
            }
            Cli::Ran { rc, err, .. } if rc != 0 => {
                return config_read::json_response(json!({
                    "success": false,
                    "message": format!("Config set to {base_url}, but gateway restart failed: {err}"),
                }));
            }
            Cli::Ran { .. } => {}
        }
    }
    #[cfg(windows)]
    {
        let hb = match hermes_card::hermes_bin() {
            Some(p) => p.display().to_string(),
            None => {
                return config_read::json_response(json!({
                    "success": false,
                    "message": format!(
                        "Config set to {base_url}, but the hermes CLI was not found to restart its gateway"
                    ),
                }));
            }
        };
        let rargv = ["gateway", "restart"];
        match cli(&hb, &rargv, 30, &[]) {
            Cli::SpawnFailed => {
                return config_read::json_response(json!({"success": false, "message": py_spawn_err(&hb)}))
            }
            Cli::TimedOut => {
                return config_read::json_response(
                    json!({"success": false, "message": py_timeout(&hb, &rargv, 30)}),
                )
            }
            Cli::Ran { rc, out, err } if rc != 0 => {
                // err = (result.stderr or result.stdout or '').strip()
                let raw = if err.is_empty() { out.as_str() } else { err.as_str() };
                return config_read::json_response(json!({
                    "success": false,
                    "message": format!("Config set to {base_url}, but gateway restart failed: {}", raw.trim()),
                }));
            }
            Cli::Ran { .. } => {}
        }
    }
    config_read::json_response(json!({
        "success": true,
        "message": format!("Hermes switched to port {port} ({base_url}). Gateway restarting."),
        "port": port,
        "base_url": base_url,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn py_int_matches_python_int_semantics() {
        assert_eq!(py_int(&json!(245760)), Some(245760));
        assert_eq!(py_int(&json!(true)), Some(1));
        assert_eq!(py_int(&json!(false)), Some(0));
        assert_eq!(py_int(&json!(2.7)), Some(2));
        assert_eq!(py_int(&json!(-0.5)), Some(0)); // truncates toward zero
        assert_eq!(py_int(&json!(" 123 ")), Some(123));
        assert_eq!(py_int(&json!("+42")), Some(42));
        assert_eq!(py_int(&json!("-7")), Some(-7));
        assert_eq!(py_int(&json!("245k")), None);
        assert_eq!(py_int(&json!("")), None);
        assert_eq!(py_int(&json!([])), None);
        assert_eq!(py_int(&json!(null)), None);
    }

    #[test]
    fn token_ok_matches_the_safe_token_class() {
        assert!(token_ok("qwen3-8-27b"));
        assert!(token_ok("a.b_c-d"));
        assert!(!token_ok(""));
        assert!(!token_ok(".hidden"));
        assert!(!token_ok(".."));
        assert!(!token_ok("a/b"));
        assert!(!token_ok(&"x".repeat(65)));
    }

    #[test]
    fn py_repr_matches_python_quoting() {
        assert_eq!(py_repr_str("dracula"), "'dracula'");
        assert_eq!(py_repr_str(""), "''");
        // has ' but no " -> double-quoted, like CPython
        assert_eq!(py_repr_str("it's"), "\"it's\"");
        assert_eq!(py_repr_str("a\nb"), "'a\\nb'");
        assert_eq!(py_repr_str("back\\slash"), "'back\\\\slash'");
    }

    #[test]
    fn py_timeout_matches_str_timeoutexpired() {
        assert_eq!(
            py_timeout("hermes", &["config", "get", "x"], 10),
            "Command '['hermes', 'config', 'get', 'x']' timed out after 10 seconds"
        );
    }

    #[test]
    fn guard_paths_answer_without_the_cli() {
        // context: null is required, range text, integer text
        for payload in [
            json!({}),
            json!({"context_length": null}),
            json!({"context_length": "245k"}),
            json!({"context_length": 262145}),
        ] {
            let resp = write_hermes_context(&serde_json::to_vec(&payload).unwrap());
            assert_eq!(resp.status().as_u16(), 400, "{payload}");
        }
        // switch: port guard (no CLI runs for these)
        for payload in [json!({}), json!({"port": 80}), json!({"port": 0}), json!({"port": "x"})] {
            let resp = write_hermes_switch(&serde_json::to_vec(&payload).unwrap());
            assert_eq!(resp.status().as_u16(), 400, "{payload}");
        }
        // remove: name guard list
        for payload in [
            json!({"profile": ""}),
            json!({"profile": "default"}),
            json!({"profile": "a/b"}),
            json!({"profile": ".."}),
            json!({"profile": ".hidden"}),
        ] {
            let resp = write_profiles_remove(&serde_json::to_vec(&payload).unwrap());
            assert_eq!(resp.status().as_u16(), 400, "{payload}");
        }
    }
}
