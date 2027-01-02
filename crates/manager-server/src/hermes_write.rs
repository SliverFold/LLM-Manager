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

// ------------------------------------------------------------------
// POST /api/hermes/desktop/launch — installer.launch_hermes_desktop
// ------------------------------------------------------------------
//
// Q.10. The Launch button on the Hermes Desktop card. Nothing about it is
// stateful: probe the install, pick the user's own desktop-entry line (or
// `hermes desktop --skip-build`), fill in the session's display variables the
// Manager process never inherited, spawn detached with the output going to
// `~/logs/hermes-desktop-launch.log`, and explain the launch through that log
// if the child died at once. The only reason it was still relayed is the
// systemd round trip and the log tail — both ordinary file/process work.
//
// Deviations (the usual class: same answer, message text re-rendered):
//
// * A spawn failure carries Python's `[Errno N] strerror: 'prog'` shape,
//   rebuilt from the OS errno; an io::Error with no raw errno (rare) prints
//   its own Debug-ish text instead.
// * The env merge returns only the KEYS IT ADDS — the shell's Command already
//   inherits this process's environment, and Python's merged dict differs from
//   it by exactly those keys (fill-only, and an inherited-but-empty value is
//   treated as missing, as `not env.get(key)` does).
// * `systemctl --user show-environment` gets the same 4 s ceiling Python's
//   `timeout=4` gives it; a timeout, a missing binary, a non-zero exit or a
//   systemd without a user manager all mean "inherit as before".
// * The Windows branch of installer.py (MSIX + explorer.exe) stays relayed:
//   the .exe is not deployed, exactly as for the desktop card itself.

/// installer._SESSION_ENV_KEYS — the session keys a user unit can start without.
#[cfg_attr(windows, allow(dead_code))]
const SESSION_ENV_KEYS: &[&str] = &[
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XAUTHORITY",
    "XDG_SESSION_TYPE",
    "XDG_CURRENT_DESKTOP",
    "XDG_SEAT",
    "XDG_VTNR",
    "DBUS_SESSION_BUS_ADDRESS",
    "XDG_RUNTIME_DIR",
    "XKB_DEFAULT_LAYOUT",
    "XKB_DEFAULT_MODEL",
    "XKB_DEFAULT_VARIANT",
    "GDK_BACKEND",
    "QT_QPA_PLATFORM",
    "MOZ_ENABLE_WAYLAND",
];

/// installer._unquote_unit_value — `systemctl show-environment` double-quotes
/// values containing '$' and backslash-escapes '$', '"' and '\' inside them.
#[cfg_attr(windows, allow(dead_code))]
fn unquote_unit_value(raw: &str) -> String {
    let v = raw.trim();
    if v.len() < 2 || !v.starts_with('"') || !v.ends_with('"') {
        return v.to_string();
    }
    let inner = &v[1..v.len() - 1];
    let mut out = String::new();
    let mut it = inner.chars().peekable();
    while let Some(c) = it.next() {
        if c == '\\' {
            match it.next() {
                Some(n) => out.push(n),
                None => out.push('\\'), // a trailing lone backslash survives
            }
        } else {
            out.push(c);
        }
    }
    out
}

/// The body of installer._session_environment, split out so the fill-only rule
/// is testable without a systemd: `have(key)` is what this process already
/// carries (non-empty), and only missing keys are added.
#[cfg_attr(windows, allow(dead_code))]
fn session_env_additions<F>(stdout: &str, have: F) -> Vec<(String, String)>
where
    F: Fn(&str) -> bool,
{
    let mut added = Vec::new();
    for line in stdout.lines() {
        let Some((k, v)) = line.split_once('=') else {
            continue; // `if '=' not in line: continue`
        };
        let key = k.trim();
        let val = unquote_unit_value(v);
        if !SESSION_ENV_KEYS.contains(&key) || val.is_empty() || have(key) {
            continue;
        }
        added.push((key.to_string(), val));
    }
    added
}

/// installer._session_environment (POSIX): this process's environment plus any
/// session key it is missing, as the systemd user manager reports it.
#[cfg(not(windows))]
async fn session_environment() -> Vec<(String, String)> {
    // The tokio `process` feature is not enabled in this crate, so the 4 s
    // ceiling Python's `timeout=4` gives subprocess.run is done the same way
    // the launch below does it: poll try_wait against a deadline, kill on
    // overrun. systemctl's output is a few hundred bytes, well inside the pipe
    // buffer, so reading after the child exits cannot deadlock.
    let spawned = std::process::Command::new("systemctl")
        .args(["--user", "show-environment"])
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::null())
        .spawn();
    let Ok(mut child) = spawned else { return Vec::new() };
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(4);
    let mut status = child.try_wait().ok().flatten();
    while status.is_none() && std::time::Instant::now() < deadline {
        tokio::time::sleep(std::time::Duration::from_millis(50)).await;
        status = child.try_wait().ok().flatten();
    }
    let Some(status) = status else {
        let _ = child.kill();
        let _ = child.wait();
        return Vec::new(); // timeout=4 raising in Python inherits the env as-is
    };
    if !status.success() {
        return Vec::new();
    }
    let mut buf = Vec::new();
    match child.stdout.as_mut() {
        Some(fh) => {
            if std::io::Read::read_to_end(fh, &mut buf).is_err() {
                return Vec::new();
            }
        }
        None => return Vec::new(),
    }
    session_env_additions(&String::from_utf8_lossy(&buf), |k| {
        std::env::var_os(k).map(|v| !v.is_empty()).unwrap_or(false)
    })
}

/// re.fullmatch(r'%[a-zA-Z@fFuUdDnNickvm]', c) — a desktop-entry field code.
/// The class' non-letter members are only '@' (fFuUdDnNickvm are all letters),
/// so this is '%' + one ASCII letter or '@'.
#[cfg_attr(windows, allow(dead_code))]
fn is_field_code(c: &str) -> bool {
    let bytes = c.as_bytes();
    bytes.len() == 2
        && bytes[0] == b'%'
        && (bytes[1] == b'@' || bytes[1].is_ascii_alphabetic())
}

/// installer._desktop_death_reason(tail, code) — why a just-spawned desktop
/// exited, or '' when nothing looks wrong. `'single-instance lock'` in the log
/// means the existing window was focused, not a failure.
#[cfg_attr(windows, allow(dead_code))]
fn desktop_death_reason(tail: &str, code: Option<i32>) -> String {
    if tail.contains("single-instance lock") {
        return String::new();
    }
    for line in tail.lines().map(str::trim).filter(|l| !l.is_empty()).rev() {
        let low = line.to_lowercase();
        if low.contains("missing x server") || low.contains("$display") {
            return "the Manager backend has no display in its environment — it \
                    started before the desktop session exported one. Restart it \
                    while logged in: systemctl --user restart vllm-manager-backend"
                .into();
        }
        if low.contains("wayland") && (low.contains("display") || low.contains("connect")) {
            return "the Manager backend has no Wayland display in its environment".into();
        }
        if low.contains("platform failed to initialize") {
            return "Hermes Desktop could not open a display — the Manager backend \
                    has none in its environment; restart it while logged in: \
                    systemctl --user restart vllm-manager-backend"
                .into();
        }
        if low.contains("no such file or directory") || low.contains("command not found") {
            return format!("the desktop launch command failed: {line}");
        }
    }
    // `if code:` — a 0 exit is not news; a signal death reads negative in Python.
    if let Some(c) = code {
        if c != 0 {
            return format!("Hermes Desktop exited at once (code {c}); see the launch log");
        }
    }
    String::new()
}

/// installer.LOG_DIR / 'hermes-desktop-launch.log', truncated past a quarter
/// megabyte so a long-running app does not grow it forever. Returns
/// (path, byte offset where this launch starts); (None, 0) means /dev/null —
/// Python's `except OSError` branch for every step of this.
#[cfg(not(windows))]
fn prepare_launch_log() -> (Option<std::path::PathBuf>, u64) {
    let Some(home) = crate::home_logs::home_dir() else {
        return (None, 0);
    };
    let dir = home.join("logs");
    if std::fs::create_dir_all(&dir).is_err() {
        return (None, 0);
    }
    let path = dir.join("hermes-desktop-launch.log");
    let mut size = std::fs::metadata(&path).map(|m| m.len()).unwrap_or(0);
    if size > 262144 {
        if std::fs::write(&path, b"").is_err() {
            return (None, 0);
        }
        size = 0;
    }
    match std::fs::OpenOptions::new().append(true).create(true).open(&path) {
        Ok(_) => (Some(path), size), // the handle is dropped; the child reopens it
        Err(_) => (None, 0),
    }
}

/// str(OSError) as subprocess renders it: `[Errno N] strerror: 'prog'`.
#[cfg(not(windows))]
fn py_oserror(e: &std::io::Error, prog: &str) -> String {
    let code = e.raw_os_error().unwrap_or(0);
    if code == 0 {
        return e.to_string();
    }
    // Rust's Display already carries the same strerror text plus " (os error N)".
    let text = e.to_string().replace(&format!(" (os error {code})"), "");
    format!("[Errno {code}] {text}: '{prog}'")
}

/// installer.launch_hermes_desktop (POSIX branch). Ok(pid) on a launch Python
/// would report as up; Err(message) is the 409 body.
#[cfg(not(windows))]
async fn launch_desktop() -> Result<u32, String> {
    let probe = crate::hermes_card::probe_desktop();
    let Some(bin) = probe.hermes_bin.as_ref() else {
        return Err("Hermes CLI is not installed".into());
    };
    if !probe.built {
        return Err("Hermes Desktop is not built yet — use Build first".into());
    }
    let cmd: Vec<String> = if !probe.entry_exec.is_empty() {
        crate::openviking::shlex_posix(&probe.entry_exec)
            .into_iter()
            .filter(|c| !is_field_code(c))
            .collect()
    } else {
        vec![bin.to_string_lossy().into_owned(), "desktop".into(), "--skip-build".into()]
    };
    if cmd.is_empty() {
        return Err("desktop entry Exec is empty".into());
    }
    let extra_env = session_environment().await;
    let (log_path, offset) = prepare_launch_log();

    let mut cm = std::process::Command::new(&cmd[0]);
    cm.args(&cmd[1..])
        .stdin(std::process::Stdio::null())
        .envs(extra_env.iter().map(|(k, v)| (k.as_str(), v.as_str())));
    if let Some(p) = &log_path {
        match std::fs::File::options().append(true).open(p) {
            Ok(f) => match f.try_clone() {
                // Python hands ONE descriptor to stdout and stderr; try_clone
                // dups that same open file description.
                Ok(f2) => {
                    cm.stdout(std::process::Stdio::from(f));
                    cm.stderr(std::process::Stdio::from(f2));
                }
                Err(_) => {
                    cm.stdout(std::process::Stdio::null());
                    cm.stderr(std::process::Stdio::null());
                }
            },
            Err(_) => {
                cm.stdout(std::process::Stdio::null());
                cm.stderr(std::process::Stdio::null());
            }
        }
    } else {
        cm.stdout(std::process::Stdio::null());
        cm.stderr(std::process::Stdio::null());
    }
    unsafe {
        use std::os::unix::process::CommandExt;
        cm.pre_exec(|| {
            // pc.detached_kwargs(): start_new_session=True.
            if libc::setsid() == -1 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }
    let mut child = match cm.spawn() {
        Ok(c) => c,
        Err(e) => return Err(format!("launch failed: {}", py_oserror(&e, &cmd[0]))),
    };
    let pid = child.id();
    // The wrapper exits on its own once Electron is up, so Python waits 1.5 s
    // for a fast death and then reads what THIS launch appended to the log.
    let deadline = std::time::Instant::now() + std::time::Duration::from_millis(1500);
    let mut status = child.try_wait().ok().flatten();
    while status.is_none() && std::time::Instant::now() < deadline {
        tokio::time::sleep(std::time::Duration::from_millis(150)).await;
        status = child.try_wait().ok().flatten();
    }
    let Some(status) = status else {
        return Ok(pid);
    };
    let mut code = status.code();
    if code.is_none() {
        #[cfg(unix)]
        {
            use std::os::unix::process::ExitStatusExt;
            code = status.signal().map(|s| -s); // Python's returncode is negative
        }
    }
    let mut tail = String::new();
    if let Some(p) = &log_path {
        if let Ok(mut fh) = std::fs::File::open(p) {
            use std::io::{Read, Seek, SeekFrom};
            if fh.seek(SeekFrom::Start(offset)).is_ok() {
                let mut buf = Vec::new();
                let _ = fh.by_ref().take(4000).read_to_end(&mut buf);
                tail = String::from_utf8_lossy(&buf).into_owned();
            }
        }
    }
    let reason = desktop_death_reason(&tail, code);
    if !reason.is_empty() {
        return Err(reason);
    }
    Ok(pid)
}

pub async fn handle_desktop_launch(
    State(proxy): State<proxy::Proxy>,
    req: axum::extract::Request,
) -> Response {
    wall::serve_local_write_choice_async(proxy, req, MAX_WRITE_BODY, |_b| async move {
        #[cfg(windows)]
        {
            // installer.py's Windows branch is MSIX/explorer-specific and the
            // .exe is not deployed yet — hermes_card.rs relays that card too.
            wall::WriteChoice::Relay
        }
        #[cfg(not(windows))]
        {
            match launch_desktop().await {
                Ok(pid) => wall::WriteChoice::Local(config_read::json_response(
                    json!({"success": true, "pid": pid}),
                )),
                Err(msg) => wall::WriteChoice::Local(config_read::json_status(
                    StatusCode::CONFLICT,
                    json!({"success": false, "message": msg}),
                )),
            }
        }
    })
    .await
}

#[cfg(test)]
mod desktop_tests {
    use super::*;

    #[test]
    fn unquote_unit_value_matches_installer() {
        assert_eq!(unquote_unit_value("  :0  "), ":0");
        assert_eq!(unquote_unit_value("\"unix:/run/user/1000/bus\""), "unix:/run/user/1000/bus");
        // systemctl escapes '$', '"' and '\' inside quotes; a lone backslash at
        // the end of the value survives (python's loop leaves it).
        assert_eq!(unquote_unit_value(r#""a \$ b""#), "a $ b");
        assert_eq!(unquote_unit_value(r#""say \"hi\"""#), r#"say "hi""#);
        assert_eq!(unquote_unit_value(r#""a \\ b""#), r"a \ b");
        assert_eq!(unquote_unit_value(r#""trailing \""#), r"trailing \");
        // Too short to be a quoted pair, or not quoted both ends: literal.
        assert_eq!(unquote_unit_value("\""), "\"");
        assert_eq!(unquote_unit_value("\"a"), "\"a");
        assert_eq!(unquote_unit_value("a\""), "a\"");
    }

    #[test]
    fn session_env_additions_is_fill_only_and_key_whitelisted() {
        let have = |k: &str| k == "XDG_RUNTIME_DIR";
        let out = session_env_additions(
            "DISPLAY=:0\nWAYLAND_DISPLAY=wayland-0\nXDG_RUNTIME_DIR=/run/user/1000\n\
             SOMETHING_ELSE=nope\nPATH=/bin\nMAVEN=noeq\n\nBROKEN_LINE\n\
             XAUTHORITY=\"\\$HOME/.Xauthority\"",
            have,
        );
        assert_eq!(
            out,
            vec![
                ("DISPLAY".to_string(), ":0".to_string()),
                ("WAYLAND_DISPLAY".to_string(), "wayland-0".to_string()),
                ("XAUTHORITY".to_string(), "$HOME/.Xauthority".to_string()),
            ]
        );
        // An empty value never gets set: python's `and val`.
        assert!(session_env_additions("DISPLAY=", |_| false).is_empty());
    }

    #[test]
    fn field_codes_are_dropped_from_the_entry_line() {
        for c in ["%U", "%f", "%F", "%u", "%d", "%D", "%n", "%N", "%i", "%c", "%k", "%v", "%m", "@%", "%@"] {
            let want = c == "%U" || c == "%f" || c == "%F" || c == "%u" || c == "%d" || c == "%D"
                || c == "%n"
                || c == "%N"
                || c == "%i"
                || c == "%c"
                || c == "%k"
                || c == "%v"
                || c == "%m"
                || c == "%@";
            assert_eq!(is_field_code(c), want, "{c}");
        }
        for c in ["%", "%%", "%1", "% ", "Exec", "/usr/bin/hermes", "--skip-build"] {
            assert!(!is_field_code(c), "{c}");
        }
    }

    #[test]
    fn death_reason_table_matches_installer() {
        // Single-instance lock: the existing window was focused, not a failure.
        assert_eq!(desktop_death_reason("waited for the single-instance lock\n", Some(0)), "");
        assert_eq!(
            desktop_death_reason("x11 error: Missing X Server\n", Some(1)),
            "the Manager backend has no display in its environment — it started \
             before the desktop session exported one. Restart it while logged in: \
             systemctl --user restart vllm-manager-backend"
        );
        // '$display' (Electron's own wording) is the same answer.
        assert!(desktop_death_reason("Cannot open $DISPLAY", Some(1)).starts_with("the Manager backend has no display"));
        assert_eq!(
            desktop_death_reason("failed to connect to wayland display", Some(1)),
            "the Manager backend has no Wayland display in its environment"
        );
        assert!(desktop_death_reason("qt.qpa.plugin: platform failed to initialize", Some(1))
            .starts_with("Hermes Desktop could not open a display"));
        // The LAST line is examined first (python iterates reversed), so when
        // two lines are both suspicious the later one decides.
        assert!(
            desktop_death_reason("sh: 1: /nope: command not found\nMissing X Server\n", Some(1))
                .starts_with("the Manager backend has no display")
        );
        assert_eq!(
            desktop_death_reason("Missing X Server\nsh: 1: /nope: command not found\n", Some(127)),
            "the desktop launch command failed: sh: 1: /nope: command not found"
        );
        // Nothing suspicious: the exit code is the story; 0 is not.
        assert_eq!(desktop_death_reason("all good\n", Some(0)), "");
        assert_eq!(desktop_death_reason("all good\n", None), "");
        assert_eq!(desktop_death_reason("all good\n", Some(1)), "Hermes Desktop exited at once (code 1); see the launch log");
        assert_eq!(desktop_death_reason("", Some(-9)), "Hermes Desktop exited at once (code -9); see the launch log");
        assert_eq!(desktop_death_reason("", None), "");
    }
}
