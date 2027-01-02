//! E.7 — the compaction card's two writers:
//!   `POST /api/frontends/compaction` (app.py:1823 `set_frontends_compaction`)
//!   `POST /api/hermes/profiles/vcc`  (app.py `hermes_profiles_vcc`)
//!
//! Neither route touches a JSON config file the shell owns — they drive the
//! `hermes` CLI (`config set` / `config unset` / `config get`) against Hermes
//! profile homes, plus one plugin-tree copy. The shell pays exactly the same
//! subprocess calls with the same env pinning, so the config.yaml that comes
//! out the other side is written by the same code either way; only the
//! orchestration is ported.
//!
//! Two roots, deliberately not unified (bug-parity with app.py):
//!
//! * frontends.py resolves `HERMES_ROOT = expanduser('~/.hermes')` — HOME
//!   only, HERMES_HOME ignored — and `HERMES_BIN = $HERMES_BIN or
//!   <root>/hermes-agent/.hermes/bin/hermes` (a FIXED path, no `which`).
//! * installer.py resolves `hermes_root()` with HERMES_HOME winning, and
//!   `_hermes_bin()` with a `which('hermes')` search first.
//!
//! `frontends_root()`/`frontends_bin()` below mirror the first pair,
//! `hermes_card::hermes_root()/hermes_bin()` the second. The CLI env also
//! differs per family: frontends pops HERMES_HOME for 'default' (the CLI
//! resolves it itself) and pins <root>/profiles/<name> otherwise; the vcc
//! path pins the profile home always (installer semantics, active_profile
//! for '').
//!
//! Deviations (the usual JSON-instead-of-500 class; Python raises and Flask
//! answers HTML, the shell answers a result object — never a partial write):
//!
//! * `float(threshold)` on an unconvertible value raises BEFORE the first
//!   CLI call — the shell answers that profile-level error with no writes.
//! * A missing CLI binary raises inside `_hermes_set` — the shell answers
//!   `success: false` with the error instead.
//! * `_safe_profile`/`_hermes_profile_home` raise on hostile profile ids —
//!   the shell answers the per-profile error. Live callers only ever pass
//!   'default' or `_live_profile_names()` output, which is pre-sanitized.
//! * A payload target the compaction card never sends but `F` has a setter
//!   for (`aider`, `codex`, `opencode`, `openclaw`, …) relays the WHOLE
//!   request — the shell never half-handles a mixed `targets` list.
//!
//! The `_HPROF_CACHE` invalidation app.py performs needs no port here: the
//! shell's profile table is fingerprint-keyed on the exact files these
//! writes touch (config.yaml, plugins under profiles/, platform.json), so
//! the next card open re-scans on its own.

use axum::extract::State;
use axum::http::StatusCode;
use axum::response::Response;
use serde_json::{json, Map, Value};

use std::path::{Path, PathBuf};
use std::process::Command;

use crate::config_read;
use crate::config_write;
use crate::hermes_card;
use crate::proxy;
use crate::service_cfg::{py_float, py_truth};
use crate::wall;

const MAX_WRITE_BODY: usize = 4 * 1024 * 1024;

// ------------------------------------------------------------------
// POST /api/frontends/compaction  — frontends.py semantics
// ------------------------------------------------------------------

pub async fn handle_compaction(
    State(proxy): State<proxy::Proxy>,
    req: axum::extract::Request,
) -> Response {
    wall::serve_local_write_choice(proxy, req, MAX_WRITE_BODY, |b| {
        let data: Value =
            serde_json::from_slice(&b).unwrap_or_else(|_| Value::Object(Map::new()));
        // app.py dispatches every target through `getattr(F, f'{tgt}_set')`.
        // The shell ports only the two the compaction card actually sends;
        // anything else (aider/codex/opencode/openclaw/openhands/typo) is
        // relayed WHOLE so one writer handles the whole request.
        let targets = target_list(&data);
        if targets.iter().any(|t| t != "hermes" && t != "vcc") {
            wall::WriteChoice::Relay
        } else {
            wall::WriteChoice::Local(compaction(&data))
        }
    })
    .await
}

/// `[x for x in (data.get('targets') or ['hermes']) if isinstance(x, str)]`.
/// A string payload value iterates into single characters — all unported,
/// so the request relays, matching where Python would end up anyway.
fn target_list(data: &Value) -> Vec<String> {
    match data.get("targets") {
        Some(Value::Array(items)) => {
            let kept: Vec<String> = items
                .iter()
                .filter_map(|v| v.as_str().map(str::to_string))
                .collect();
            if kept.is_empty() {
                vec!["hermes".into()]
            } else {
                kept
            }
        }
        Some(Value::String(s)) => {
            let chars: Vec<String> = s.chars().map(|c| c.to_string()).collect();
            if chars.is_empty() {
                vec!["hermes".into()]
            } else {
                chars
            }
        }
        _ => vec!["hermes".into()],
    }
}

/// frontends.py:36 — HOME only, HERMES_HOME deliberately ignored.
fn frontends_root() -> PathBuf {
    let home = std::env::var_os("HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            #[cfg(windows)]
            {
                std::env::var_os("USERPROFILE")
                    .map(PathBuf::from)
                    .unwrap_or_else(|| PathBuf::from("."))
            }
            #[cfg(not(windows))]
            {
                // getpwuid is not in std; every real run has HOME set.
                PathBuf::from(".")
            }
        });
    home.join(".hermes")
}

/// frontends.py:37 — `$HERMES_BIN` or one FIXED path; no existence check
/// (a missing binary raising is part of what the deviations below pin).
fn frontends_bin(root: &Path) -> PathBuf {
    if let Some(b) = std::env::var_os("HERMES_BIN") {
        return PathBuf::from(b);
    }
    root.join("hermes-agent/.hermes/bin/hermes")
}

/// `frontends._hermes_env`: non-'default' pins HERMES_HOME to the profile
/// dir under the FRONTENDS root; 'default' pops it entirely.
fn frontends_env(root: &Path, profile: &str) -> Vec<(String, Option<String>)> {
    if !profile.is_empty() && profile != "default" {
        vec![(
            "HERMES_HOME".into(),
            Some(root.join("profiles").join(profile).to_string_lossy().into_owned()),
        )]
    } else {
        vec![("HERMES_HOME".into(), None)]
    }
}

/// `frontends._hermes_set`: rc + `(stderr or stdout).strip()` — stderr
/// WINS, stdout is only the fallback. (installer._run concatenates; this
/// family does not. Both are reproduced where each is used.)
fn fe_cli_set(root: &Path, profile: &str, key: &str, value: &str) -> (bool, String) {
    let bin = frontends_bin(root);
    let mut cmd = Command::new(&bin);
    cmd.args(["config", "set", key, value]);
    apply_overrides(&mut cmd, &frontends_env(root, profile));
    match run_bounded(cmd, std::time::Duration::from_secs(60)) {
        Some((rc, stdout, stderr)) => (
            rc == 0,
            pick_err(stdout, stderr),
        ),
        None => (
            false,
            format!("{} not found", bin.display()), // FileNotFoundError deviation
        ),
    }
}

fn fe_cli_unset(root: &Path, profile: &str, key: &str) {
    let bin = frontends_bin(root);
    let mut cmd = Command::new(&bin);
    cmd.args(["config", "unset", key]);
    apply_overrides(&mut cmd, &frontends_env(root, profile));
    let _ = run_bounded(cmd, std::time::Duration::from_secs(60));
}

fn pick_err(stdout: String, stderr: String) -> String {
    if !stderr.is_empty() {
        stderr.trim().to_string()
    } else {
        stdout.trim().to_string()
    }
}

fn apply_overrides(cmd: &mut Command, overrides: &[(String, Option<String>)]) {
    for (k, v) in overrides {
        match v {
            Some(s) => cmd.env(k, s),
            None => cmd.env_remove(k),
        };
    }
}

fn run_bounded(
    mut cmd: Command,
    limit: std::time::Duration,
) -> Option<(i32, String, String)> {
    use std::io::Read;
    use std::process::Stdio;
    cmd.stdin(Stdio::null());
    let mut child = cmd.spawn().ok()?;
    let mut out = child.stdout.take().map(|mut r| {
        std::thread::spawn(move || {
            let mut buf = String::new();
            let _ = r.read_to_string(&mut buf);
            buf
        })
    });
    let mut err = child.stderr.take().map(|mut r| {
        std::thread::spawn(move || {
            let mut buf = String::new();
            let _ = r.read_to_string(&mut buf);
            buf
        })
    });
    let started = std::time::Instant::now();
    let status = loop {
        match child.try_wait() {
            Ok(Some(st)) => break st,
            Ok(None) => {
                if started.elapsed() >= limit {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Some((124, "timeout".into(), "timeout".into())); // TimeoutExpired-ish
                }
                std::thread::sleep(std::time::Duration::from_millis(50));
            }
            Err(_) => return None,
        }
    };
    let stdout = out.take().and_then(|h| h.join().ok()).unwrap_or_default();
    let stderr = err.take().and_then(|h| h.join().ok()).unwrap_or_default();
    Some((status.code().unwrap_or(-1), stdout, stderr))
}

fn compaction(data: &Value) -> Response {
    let root = frontends_root();

    // `_compaction_profile`: a known service card wins over the payload
    // profile; the lms lookup inside can raise -> Python falls through.
    let profile = compaction_profile(data);

    // `data['targets']` was already vetted to {hermes, vcc} by the handler;
    // `context_length` only feeds the generic `F.<tgt>_set` branch, which
    // relays — so the CLI read it triggers never reaches the response and
    // the shell skips it (documented: a pure-read skip, zero writes).

    let profiles: Vec<String> = if py_truth_or_false(data.get("apply_all"), false) {
        // frontends.hermes_profiles(): 'default' + EVERY dir, dots included.
        let mut names = vec!["default".to_string()];
        let pdir = root.join("profiles");
        if let Ok(rd) = std::fs::read_dir(&pdir) {
            let mut dirs: Vec<String> = rd
                .flatten()
                .filter_map(|e| e.file_name().to_str().map(str::to_string))
                // F.hermes_profiles() lists EVERY dir; the route drops dot-dirs.
                .filter(|n| !n.starts_with('.') && pdir.join(n).is_dir())
                .collect();
            dirs.sort();
            names.extend(dirs);
        }
        names
    } else {
        vec![profile]
    };

    // `float(threshold)` raises before the first CLI call: no writes at all.
    let threshold: Option<f64> = match data.get("threshold") {
        None | Some(Value::Null) => None,
        Some(v) => match py_float(v) {
            Some(f) => Some(f),
            None => {
                return config_read::json_response(json!({
                    "success": false,
                    "results": targets_map(data, &profiles, "threshold: could not convert"),
                }));
            }
        },
    };
    // `max(0.3, min(0.95, float(t)))` with plain < so NaN lands on 0.95 the
    // way Python's min/max do (parity rule from E.6).
    let threshold = threshold.map(|f| {
        let t = if f < 0.95 { f } else { 0.95 };
        if t < 0.3 {
            0.3
        } else {
            t
        }
    });

    let mut out = Map::new();
    let mut ok_all = true;
    for tgt in target_list(data) {
        let results: Vec<Value> = profiles
            .iter()
            .map(|p| {
                if tgt == "hermes" {
                    hermes_set(&root, p, threshold, data)
                } else {
                    vcc_set(&root, p, data)
                }
            })
            .collect();
        ok_all &= results
            .iter()
            .all(|r| r.get("success").and_then(Value::as_bool) == Some(true));
        out.insert(tgt, Value::Array(results));
    }
    config_read::json_response(json!({"success": ok_all, "results": out}))
}

/// Shape used ONLY by the threshold-raises deviation: same per-target list
/// as success, so the response keeps its two-key contract.
fn targets_map(data: &Value, profiles: &[String], err: &str) -> Map<String, Value> {
    let mut out = Map::new();
    for tgt in target_list(data) {
        let rows: Vec<Value> = profiles
            .iter()
            .map(|_| json!({"success": false, "errors": [err]}))
            .collect();
        out.insert(tgt, Value::Array(rows));
    }
    out
}

fn compaction_profile(data: &Value) -> String {
    if let Some(svc) = data.get("service").and_then(Value::as_str) {
        if !svc.is_empty() {
            let known = config_read::services()
                .and_then(|s| s.get(svc).map(|v| v.is_object()))
                .unwrap_or(false);
            if known {
                if let Some(s) = config_read::services().and_then(|s| s.get(svc).cloned()) {
                    return hermes_card::hermes_profile_for_service(svc, &s);
                }
            }
        }
    }
    match data.get("profile") {
        Some(Value::String(p)) if !p.is_empty() => p.clone(),
        _ => "default".into(),
    }
}

fn py_truth_or_false(v: Option<&Value>, dflt: bool) -> bool {
    match v {
        Some(v) => py_truth(v),
        None => dflt,
    }
}

/// `frontends.hermes_set` — per-profile compaction prefs.
fn hermes_set(root: &Path, profile: &str, threshold: Option<f64>, data: &Value) -> Value {
    let profile = match safe_profile(profile) {
        Ok(p) => p,
        Err(m) => return json!({"success": false, "errors": [m]}),
    };
    let mut errs: Vec<String> = Vec::new();
    if let Some(t) = threshold {
        let (ok, err) = fe_cli_set(root, &profile, "compression.threshold", &py_float_str(t));
        if !ok {
            errs.push(format!("threshold: {err}"));
        }
    }
    match data.get("enabled") {
        None | Some(Value::Null) => {}
        Some(v) => {
            let want = if py_truth(v) { "true" } else { "false" };
            let (ok, err) = fe_cli_set(root, &profile, "compression.enabled", want);
            if !ok {
                errs.push(format!("enabled: {err}"));
            }
        }
    }
    // bool(data.get('null_token_counters', True)) — unset is best-effort.
    let null_tc = py_truth_or_false(data.get("null_token_counters"), true);
    if null_tc {
        for key in ["compression.threshold_tokens", "compression.threshold_tokens_cap"] {
            fe_cli_unset(root, &profile, key);
        }
    }
    json!({"success": errs.is_empty(), "errors": errs})
}

/// `frontends.vcc_set` — per-profile VCC toggles.
fn vcc_set(root: &Path, profile: &str, data: &Value) -> Value {
    let profile = match safe_profile(profile) {
        Ok(p) => p,
        Err(m) => return json!({"success": false, "errors": [m]}),
    };
    let mut errs: Vec<String> = Vec::new();
    let tri = |key: &str, field: &str, errs: &mut Vec<String>| {
        if let Some(v) = data.get(field) {
            if !v.is_null() {
                let want = if py_truth(v) { "true" } else { "false" };
                let (ok, err) = fe_cli_set(root, &profile, key, want);
                if !ok {
                    errs.push(format!("{field}: {err}"));
                }
            }
        }
    };
    if let Some(v) = data.get("active") {
        if !v.is_null() {
            let want = if py_truth(v) { "vcc" } else { "compressor" };
            let (ok, err) = fe_cli_set(root, &profile, "context.engine", want);
            if !ok {
                errs.push(format!("engine: {err}"));
            }
        }
    }
    tri("context.vcc.idle_compaction", "idle_compaction", &mut errs);
    tri("context.vcc.cold_cache_prune", "cold_cache_prune", &mut errs);
    json!({"success": errs.is_empty(), "errors": errs})
}

/// `frontends._safe_profile` -> `traincenter.security.safe_token`:
/// fullmatch `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`. (The containment check that
/// follows is structural here: the name is spliced under <root>/profiles by
/// `frontends_env` only after this class admits it, and the class excludes
/// '/' and leading '.', so '..' can never appear.)
fn safe_profile(profile: &str) -> Result<String, String> {
    let s = profile.trim();
    if s.is_empty() || s == "default" {
        return Ok("default".into());
    }
    let ok = s.len() <= 64
        && s.chars().next().is_some_and(|c| c.is_ascii_alphanumeric())
        && s.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'));
    if ok {
        Ok(s.to_string())
    } else {
        Err(format!("invalid profile: {profile}: only letters, digits and . _ -"))
    }
}

/// `str(float)` for the clamped threshold: Python's shortest repr; integral
/// values keep their `.0`.
fn py_float_str(f: f64) -> String {
    if f.fract() == 0.0 && f.is_finite() {
        format!("{:.1}", f)
    } else {
        format!("{}", f)
    }
}

// ------------------------------------------------------------------
// POST /api/hermes/profiles/vcc  — installer.py semantics
// ------------------------------------------------------------------

pub async fn handle_profiles_vcc(
    State(proxy): State<proxy::Proxy>,
    req: axum::extract::Request,
) -> Response {
    wall::serve_local_write_choice(proxy, req, MAX_WRITE_BODY, |b| {
        wall::WriteChoice::Local(profiles_vcc(&b))
    })
    .await
}

// ---------------------------------------------------------------------------
// Q.2: POST /api/installer/vcc/engine — the card's per-profile engine switch.
// app.py set_vcc_engine_endpoint -> installer.set_vcc_engine: the whitelist is
// checked BEFORE the profile resolves, so a typo gets the 'unknown engine' text
// and never touches a profile. The profile id is optional; '' means the sticky
// default at the home root. Everything after the whitelist is the existing
// set_vcc_engine above (same CLI, same HERMES_HOME pinning, same error texts).
// ---------------------------------------------------------------------------

pub async fn handle_vcc_engine(
    State(proxy): State<proxy::Proxy>,
    req: axum::extract::Request,
) -> Response {
    wall::serve_local_write_choice(proxy, req, MAX_WRITE_BODY, |b| {
        wall::WriteChoice::Local(vcc_engine(&b))
    })
    .await
}

/// installer.set_vcc_engine's whitelist failure, spelled exactly: the value is
/// Python-repr'd, so a missing key reads 'None' and a string keeps its quotes.
fn vcc_engine_reject_message(v: Option<&Value>) -> String {
    format!(
        "unknown engine: {} (vcc | compressor)",
        py_engine_repr(v)
    )
}

/// Python's `{engine!r}` for the values a JSON body can carry here.
fn py_engine_repr(v: Option<&Value>) -> String {
    match v {
        None => "None".into(),
        Some(Value::String(s)) => crate::hermes_cli_write::py_repr_str(s),
        Some(Value::Null) => "None".into(),
        Some(Value::Bool(true)) => "True".into(),
        Some(Value::Bool(false)) => "False".into(),
        Some(Value::Number(n)) => n.to_string(),
        Some(other) => crate::hermes_cli_write::py_repr_str(&other.to_string()),
    }
}

/// Deviation from Flask, on purpose: app.py lets _hermes_profile_home RAISE on
/// a profile id that fails the token class, which reaches the user as a bare
/// 500. The shell answers 400 with the same words instead — the caller gave a
/// bad id, and a 500 hides that. Everything else is byte-for-byte.
fn vcc_engine(body: &[u8]) -> Response {
    let data: Value =
        serde_json::from_slice(body).unwrap_or_else(|_| Value::Object(Map::new()));
    let engine_val = data.get("engine");
    let engine = match engine_val.and_then(Value::as_str) {
        Some(e @ ("vcc" | "compressor")) => e.to_string(),
        _ => {
            return config_read::json_status(
                StatusCode::BAD_REQUEST,
                json!({"success": false, "message": vcc_engine_reject_message(engine_val)}),
            )
        }
    };
    // body.get('profile') or '' — a null/empty/absent profile means default.
    let profile = data.get("profile").and_then(Value::as_str).unwrap_or("");
    let root = match hermes_card::hermes_root() {
        Some(r) => r,
        None => {
            return config_read::json_status(
                StatusCode::BAD_REQUEST,
                json!({"success": false, "message": "no Hermes home"}),
            )
        }
    };
    let (ok, err) = set_vcc_engine(&engine, &root, profile);
    if !ok {
        return config_read::json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false, "message": err}),
        );
    }
    config_read::json_response(json!({"success": true, "engine": engine}))
}

fn profiles_vcc(body: &[u8]) -> Response {
    let data: Value =
        serde_json::from_slice(body).unwrap_or_else(|_| Value::Object(Map::new()));
    let engine = match data.get("engine").and_then(Value::as_str) {
        Some(e @ ("vcc" | "compressor")) => e.to_string(),
        _ => {
            return config_read::json_status(
                StatusCode::BAD_REQUEST,
                json!({"success": false, "message": "engine must be 'vcc' or 'compressor'"}),
            )
        }
    };

    let root = match hermes_card::hermes_root() {
        Some(r) => r,
        None => {
            return config_read::json_response(json!({"success": false, "message": "no Hermes home"}))
        }
    };

    let mut pids: Vec<String> = vec!["default".into()];
    let mut live: Vec<String> = hermes_card::live_profile_names().into_iter().collect();
    live.sort();
    pids.extend(live);

    let mut results = Map::new();
    for pid in &pids {
        let mut ok = true;
        let mut note = String::new();
        if engine == "vcc" {
            let (o, n) = copy_vcc_plugin(&root, pid);
            ok = o;
            note = n;
        }
        if ok {
            let (e, err) = set_vcc_engine(&engine, &root, pid);
            ok = e;
            // `(err or note)`: the engine error wins when non-empty.
            note = if !err.is_empty() { err } else { note };
        }
        results.insert(pid.clone(), json!({"ok": ok, "note": note}));
    }

    // Persist the auto-apply policy for later profiles. The inner try maps
    // missing/corrupt to {}, and the OUTER `except OSError: pass` means any
    // other read failure skips the policy write silently — reproduced.
    let cfg_path = match config_read::paths().config_dir.clone() {
        Some(d) => d.join("platform.json"),
        None => PathBuf::from("platform.json"),
    };
    match std::fs::read_to_string(&cfg_path) {
        Ok(text) => {
            let mut cfg: Map<String, Value> =
                serde_json::from_str::<Value>(&text).ok().and_then(|v| v.as_object().cloned()).unwrap_or_default();
            cfg.insert(
                "vcc_auto_engine".into(),
                json!(if engine == "vcc" { "vcc" } else { "" }),
            );
            let _ = config_write::write_json_atomic_style(
                &cfg_path,
                &Value::Object(cfg),
                false,
                4,
                true,
            );
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            let mut cfg = Map::new();
            cfg.insert(
                "vcc_auto_engine".into(),
                json!(if engine == "vcc" { "vcc" } else { "" }),
            );
            let _ =
                config_write::write_json_atomic_style(&cfg_path, &Value::Object(cfg), false, 4, true);
        }
        Err(_) => {} // other OSError: outer except passes silently
    }

    let n_ok = results.values().filter(|r| r.get("ok").and_then(Value::as_bool) == Some(true)).count();
    let total = results.len();
    config_read::json_response(json!({
        "success": true,
        "engine": engine,
        "updated": n_ok,
        "total": total,
        "results": results,
    }))
}

/// `installer._hermes_profile_home` for the ids this route feeds it
/// ('default' + `_live_profile_names()`, i.e. `safe_token`-shaped already).
/// A hostile id is answered per-profile (deviation), never resolved.
pub(crate) fn profile_home(root: &Path, profile: &str) -> Result<PathBuf, String> {
    let p = profile.trim().trim_matches('"').trim_matches('\'');
    if p.is_empty() {
        let active = root.join("active_profile");
        let p = std::fs::read_to_string(&active)
            .ok()
            .map(|t| t.trim().to_string())
            .unwrap_or_default();
        if p.is_empty() || p == "default" {
            return Ok(root.to_path_buf());
        }
        return Ok(root.join("profiles").join(p));
    }
    if p == "default" {
        return Ok(root.to_path_buf());
    }
    let ok = p.len() <= 64
        && p.chars().next().is_some_and(|c| c.is_ascii_alphanumeric())
        && p.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'));
    if !ok {
        return Err(format!("Unknown Hermes profile: {profile}"));
    }
    Ok(root.join("profiles").join(p))
}

/// `installer._vcc_plugin_dir`: first dir under plugins/ whose lowercased
/// name contains 'vcc'.
fn vcc_plugin_dir(home: &Path) -> Option<PathBuf> {
    let plugins = home.join("plugins");
    if !plugins.is_dir() {
        return None;
    }
    let mut dirs: Vec<PathBuf> = std::fs::read_dir(&plugins)
        .ok()?
        .flatten()
        .map(|e| e.path())
        .filter(|p| p.is_dir())
        .collect();
    dirs.sort();
    dirs.into_iter()
        .find(|p| p.file_name().map(|n| n.to_string_lossy().to_lowercase().contains("vcc")).unwrap_or(false))
}

/// `installer.copy_vcc_plugin` — donor search over root + sorted profile
/// dirs, then a plain recursive copy. Note the em-dash in the no-donor
/// message: it is part of the byte-identical note text.
pub(crate) fn copy_vcc_plugin(root: &Path, profile: &str) -> (bool, String) {
    let home = match profile_home(root, profile) {
        Ok(h) => h,
        Err(m) => return (false, m),
    };
    if !home.join("config.yaml").exists() {
        return (false, format!("no Hermes profile config at {}", home.display()));
    }
    if vcc_plugin_dir(&home).is_some() {
        return (true, "already installed".into());
    }
    let mut cands: Vec<PathBuf> = Vec::new();
    if root.join("config.yaml").exists() {
        cands.push(root.to_path_buf());
    }
    let pdir = root.join("profiles");
    if let Ok(rd) = std::fs::read_dir(&pdir) {
        let mut dirs: Vec<PathBuf> = rd
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.is_dir() && !p.file_name().map(|n| n.to_string_lossy().starts_with('.')).unwrap_or(false))
            .collect();
        dirs.sort();
        cands.extend(dirs);
    }
    let donor = cands.iter().filter(|d| **d != home).find_map(|d| vcc_plugin_dir(d));
    let donor = match donor {
        Some(d) => d,
        None => {
            return (
                false,
                "no profile has the VCC plugin to copy from — install it once from the VCC card"
                    .into(),
            )
        }
    };
    let dest = home.join("plugins").join(
        donor
            .file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .unwrap_or_else(|| "vcc".into()),
    );
    if let Err(e) = std::fs::create_dir_all(home.join("plugins")) {
        return (false, copy_failed(&e));
    }
    match copy_tree(&donor, &dest) {
        Ok(()) => (true, "plugin copied from an installed profile".into()),
        Err(e) => (false, copy_failed(&e)),
    }
}

fn copy_failed(e: &std::io::Error) -> String {
    format!("copy failed: [Errno {}] {}", e.raw_os_error().unwrap_or(0), e)
}

pub(crate) fn copy_tree(from: &Path, to: &Path) -> std::io::Result<()> {
    std::fs::create_dir_all(to)?;
    for entry in std::fs::read_dir(from)? {
        let e = entry?;
        let ft = e.file_type()?;
        let dst = to.join(e.file_name());
        if ft.is_dir() {
            copy_tree(&e.path(), &dst)?;
        } else if ft.is_symlink() {
            #[cfg(unix)]
            {
                let t = std::fs::read_link(e.path())?;
                let _ = std::os::unix::fs::symlink(t, dst);
            }
        } else {
            std::fs::copy(e.path(), dst)?;
        }
    }
    Ok(())
}

/// `installer.set_vcc_engine` — one CLI call with HERMES_HOME pinned to the
/// profile home; error text is (stdout+stderr).strip()[:200] or the rc
/// message. Em-dash in the CLI-not-found message is load-bearing.
pub(crate) fn set_vcc_engine(engine: &str, root: &Path, profile: &str) -> (bool, String) {
    let home = match profile_home(root, profile) {
        Ok(h) => h,
        Err(m) => return (false, m),
    };
    let bin = match hermes_card::hermes_bin() {
        Some(b) => b,
        None => return (false, "hermes CLI not found — install Hermes first".into()),
    };
    if !home.join("config.yaml").exists() {
        return (false, format!("no Hermes profile config at {}", home.display()));
    }
    let mut cmd = Command::new(&bin);
    cmd.args(["config", "set", "context.engine", engine]);
    cmd.env(
        "HERMES_HOME",
        home.to_string_lossy().into_owned(),
    );
    let (rc, stdout, stderr) = match run_bounded(cmd, std::time::Duration::from_secs(60)) {
        Some(r) => r,
        None => return (false, "hermes CLI not found — install Hermes first".into()),
    };
    if rc != 0 {
        let txt = format!("{}{}", stdout, stderr); // installer._run concatenates
        let t = txt.trim();
        let t: String = t.chars().take(200).collect();
        return (
            false,
            if t.is_empty() {
                format!("hermes config set failed (rc {rc})")
            } else {
                t
            },
        );
    }
    (true, String::new())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn safe_profile_matches_the_token_class() {
        assert_eq!(safe_profile("default").unwrap(), "default");
        assert_eq!(safe_profile("").unwrap(), "default");
        assert_eq!(safe_profile("qwen3-8-27b").unwrap(), "qwen3-8-27b");
        assert!(safe_profile(".hidden").is_err());
        assert!(safe_profile("a/../b").is_err());
        assert!(safe_profile("").is_ok());
    }

    #[test]
    fn threshold_clamps_like_python_min_max_with_plain_lt() {
        // max(0.3, min(0.95, x)) — plain < so NaN lands on 0.95 (E.6 rule).
        let clamp = |f: f64| {
            let t = if f < 0.95 { f } else { 0.95 };
            if t < 0.3 { 0.3 } else { t }
        };
        assert_eq!(clamp(0.05), 0.3);
        assert_eq!(clamp(0.99), 0.95);
        assert_eq!(clamp(0.8), 0.8);
        assert_eq!(clamp(f64::NAN), 0.95);
        assert_eq!(py_float_str(clamp(1.0)), "0.95"); // clamp lands on 0.95
        assert_eq!(py_float_str(0.95), "0.95");
        assert_eq!(py_float_str(1.0), "1.0");
    }

    #[test]
    fn target_list_matches_the_comprehension() {
        assert_eq!(target_list(&json!({})), ["hermes"]);
        assert_eq!(target_list(&json!({"targets": []})), ["hermes"]);
        assert_eq!(target_list(&json!({"targets": ["hermes", 1, "vcc"]})), ["hermes", "vcc"]);
        // a bare string iterates into chars (all unported -> relay)
        assert_eq!(target_list(&json!({"targets": "hermes"})), ["h","e","r","m","e","s"]);
    }

    #[test]
    fn vcc_plugin_dir_finds_vcc_case_insensitively_sorted() {
        let base = std::env::temp_dir().join(format!("e7-plug-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&base);
        std::fs::create_dir_all(base.join("plugins/zz-VCC")).unwrap();
        std::fs::create_dir_all(base.join("plugins/ab_other")).unwrap();
        assert_eq!(
            vcc_plugin_dir(&base).unwrap().file_name().unwrap(),
            "zz-VCC"
        );
        std::fs::create_dir_all(base.join("plugins/aaa_vcc")).unwrap();
        assert_eq!(
            vcc_plugin_dir(&base).unwrap().file_name().unwrap(),
            "aaa_vcc"
        );
        let _ = std::fs::remove_dir_all(&base);
    }
    #[test]
    fn vcc_engine_whitelist_message_repros_python() {
        // app.py: f'unknown engine: {engine!r} (vcc | compressor)' — the value
        // goes through Python repr, so these three differ and a sloppy
        // format!("{:?}") would get two of them wrong.
        let missing: Option<Value> = None;
        assert_eq!(
            vcc_engine_reject_message(missing.as_ref()),
            "unknown engine: None (vcc | compressor)"
        );
        let quoted = json!("vcc ");
        assert_eq!(
            vcc_engine_reject_message(Some(&quoted)),
            "unknown engine: 'vcc ' (vcc | compressor)"
        );
        let number = json!(5);
        assert_eq!(
            vcc_engine_reject_message(Some(&number)),
            "unknown engine: 5 (vcc | compressor)"
        );
    }

}
