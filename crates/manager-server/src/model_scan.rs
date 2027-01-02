//! Phase I.1a — the Model Map rogue-model scan (POST + GET /api/models/scan).
//!
//! The scan is app.py's background walk: os.walk over HOME, /data, /mnt and
//! /media, pruning any directory whose realpath is a KNOWN model dir, skipping
//! tool caches/node_modules by name, and reporting every model-suffix file
//! that is neither inside a known dir nor too small to be a real weight file.
//! It is the last thing keeping a Python scan thread in the backend for the
//! Model Map, and GET /api/models' D.10 replay only exists because /api/models
//! reads this state.
//!
//! Faithfulness that the byte tests pin:
//! * the roots list is FIXED at home + /data + /mnt + /media (app.py
//!   MODEL_SCAN_ROOTS); drives never join the walk, they only join `known`
//!   through model_scan_drive_roots' path set (via model_write's
//!   discovered_roots, whose /proc/mounts filters are already parity-tested),
//! * skip set, suffix set, the 1 KiB floor and the 0.5 GiB floor for *.bin are
//!   app.py's constants; suffix endswith is CASE-SENSITIVE like Python's,
//! * directory symlinks appear in dirnames but are never descended
//!   (os.walk followlinks=False); file symlinks are skipped by islink;
//! * `known` = platform.json cfg roots (hf_cache default '~/.cache/
//!   huggingface', lmstudio/ollama roots, gguf_dirs/extra_model_dirs/
//!   model_map_dirs) + discovered drive roots (minus drive_scan_exclude, when
//!   scan_drive_mounts) + every service's expanded model_path, each realpath'd
//!   iff it is a directory — loader-detected dirs arrive via the I.1b
//!   model_map scanners, so the family's store coverage is complete (the
//!   `ollama list` CLI fallback and live-service /api/models entries are
//!   non-disk and don't affect `known`).
//! * checked counts files that PASS the gates, live through GET while
//!   running; elapsed_s is Python round() (bankers) of the wall seconds;
//! * the finished state is persisted to config_dir/model-scan.json exactly as
//!   json.dump(payload, indent=2) writes it (no trailing newline), and a shell
//!   that starts with that file on disk reports it like app.py's
//!   _load_model_scan_state() at import did.
//!
//! Registered ONLY under MANAGER_MODELMAP_OWNER=shell (the model-ignore and
//! scan-roots writes registered unconditionally in E; the walk joins them
//! under this one flag); Windows stays relayed (drive discovery reads
//! /proc/mounts).

// Windows never registers the walk (drive discovery reads /proc/mounts), so
// the whole module is dead code there — same relay-only allowance the other
// unix-gated owners carry.
#![cfg_attr(windows, allow(dead_code))]

use std::collections::{BTreeSet, HashMap, HashSet};
use std::fs;
use std::path::Path;
use std::sync::{Mutex, OnceLock};
use std::time::{SystemTime, UNIX_EPOCH};

use axum::extract::{ConnectInfo, State};
use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use serde_json::{json, Value};

use crate::config_read::paths;
use crate::config_write;
use crate::flask_json::ApiResponse;
use crate::model_write::discovered_roots;
use crate::totals_ledger::py_round_n;

pub(crate) fn owner_flag() -> bool {
    matches!(
        std::env::var("MANAGER_MODELMAP_OWNER").ok().as_deref(),
        Some("shell")
    )
}

const ROOTS_EXTRA: [&str; 3] = ["/data", "/mnt", "/media"];

// app.py MODEL_SCAN_SKIP_DIRS (15635) / MODEL_SCAN_SUFFIXES / MODEL_SCAN_BIN_MIN.
const SKIP_DIRS: &[&str] = &[
    "node_modules", ".git", "venv", ".venv", "__pycache__", "site-packages",
    ".npm", ".cargo", ".rustup", ".local", ".cache", ".npm-global",
    ".hermes", ".config", ".vscode", ".idea", ".flatpak", ".snap",
    "lost+found", ".docker", "CMakeFiles", "testdata", ".godot", ".internal",
    "steamlibrary", "steamapps", "steam", ".steam",
];
const SUFFIXES: [&str; 4] = [".gguf", ".safetensors", ".bin", ".rad"];
const BIN_MIN_BYTES: u64 = 536_870_912; // MODEL_SCAN_BIN_MIN = 0.5 * 1024**3

struct ScanState {
    running: bool,
    started_at: Option<String>,
    started_epoch: Option<f64>,
    checked: u64,
    rogue: Vec<Value>,
    finished_at: Option<String>,
    last_error: Option<Value>,
}

fn state() -> &'static Mutex<ScanState> {
    static STATE: OnceLock<Mutex<ScanState>> = OnceLock::new();
    STATE.get_or_init(|| Mutex::new(load_persisted()))
}

/// app.py `_load_model_scan_state()`: finished_at/checked/rogue from
/// config_dir/model-scan.json; anything missing/unreadable keeps defaults.
fn load_persisted() -> ScanState {
    let mut st = ScanState {
        running: false,
        started_at: None,
        started_epoch: None,
        checked: 0,
        rogue: Vec::new(),
        finished_at: None,
        last_error: None,
    };
    let Some(dir) = paths().config_dir.as_ref() else { return st };
    let Ok(raw) = fs::read_to_string(dir.join("model-scan.json")) else { return st };
    let Ok(v) = serde_json::from_str::<Value>(&raw) else { return st };
    if !v.is_object() { return st; }
    st.finished_at = v.get("finished_at").and_then(Value::as_str).map(str::to_string);
    st.checked = v.get("checked").and_then(Value::as_u64).unwrap_or(0);
    if let Some(Value::Array(items)) = v.get("rogue") {
        st.rogue = items.clone();
    }
    st
}

fn epoch_now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}

/// datetime.now().isoformat(timespec='seconds') in local time — the same
/// localtime_r/localtime_s shape as peers.rs stamps with.
fn now_iso() -> String {
    let epoch = epoch_now() as i64;
    #[cfg(unix)]
    {
        unsafe {
            let t = epoch as libc::time_t;
            let mut tm: libc::tm = std::mem::zeroed();
            if !libc::localtime_r(&t, &mut tm).is_null() {
                return format!(
                    "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}",
                    tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday, tm.tm_hour, tm.tm_min, tm.tm_sec
                );
            }
        }
    }
    #[cfg(windows)]
    {
        unsafe {
            let t = epoch as libc::time_t;
            let mut tm: libc::tm = std::mem::zeroed();
            if libc::localtime_s(&mut tm, &t) == 0 {
                return format!(
                    "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}",
                    tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday, tm.tm_hour, tm.tm_min, tm.tm_sec
                );
            }
        }
    }
    format!("{epoch}")
}

/// app.py `_model_expand`: '~' → home; normpath is a no-op on POSIX.
pub(crate) fn expand(p: &str) -> String {
    let home = home_dir();
    if p == "~" {
        home
    } else if let Some(rest) = p.strip_prefix("~/") {
        format!("{home}/{rest}")
    } else {
        p.to_string()
    }
}

fn home_dir() -> String {
    std::env::var("HOME").unwrap_or_else(|_| "/".to_string())
}

fn is_dir(p: &str) -> bool {
    fs::metadata(p).map(|m| m.is_dir()).unwrap_or(false)
}

/// load_platform_config() DEFAULTS for the keys this route reads; the file is
/// merged OVER them. Read-only (rule 1: creation stays Python's).
pub(crate) fn platform_cfg() -> Value {
    let mut cfg: HashMap<String, Value> = [
        ("hf_cache".to_string(), json!("~/.cache/huggingface")),
        ("gguf_dirs".to_string(), json!(["~/models/gguf"])),
        ("extra_model_dirs".to_string(), json!([])),
        ("model_map_dirs".to_string(), json!([])),
        ("scan_drive_mounts".to_string(), json!(true)),
        ("drive_scan_exclude".to_string(), json!([])),
    ]
    .into_iter()
    .collect();
    if let Some(dir) = paths().config_dir.as_ref() {
        if let Ok(raw) = fs::read_to_string(dir.join("platform.json")) {
            if let Ok(Value::Object(loaded)) = serde_json::from_str::<Value>(&raw) {
                for (k, v) in loaded {
                    cfg.insert(k, v);
                }
            }
        }
    }
    Value::Object(cfg.into_iter().collect())
}

fn strings_of(v: Option<&Value>) -> Vec<String> {
    match v {
        Some(Value::Array(items)) => items.iter().filter_map(Value::as_str).map(str::to_string).collect(),
        _ => Vec::new(),
    }
}

/// app.py model_scan_drive_roots(cfg) — mount points as path strings (the
/// device/dedup machinery lives in model_write::discovered_roots, already
/// parity-tested against discovered_drive_roots).
pub(crate) fn drive_root_paths(cfg: &Value) -> Vec<String> {
    let scan = cfg.get("scan_drive_mounts").and_then(Value::as_bool).unwrap_or(true);
    if !scan {
        return Vec::new();
    }
    let excl: HashSet<String> = strings_of(cfg.get("drive_scan_exclude")).into_iter().collect();
    discovered_roots().into_iter().filter(|p| !excl.contains(p)).collect()
}

/// app.py `_model_scan_known_dirs()` — expanded sources, then realpath iff
/// isdir. Sources: cfg roots + drive roots + scan_all_model_dirs dirnames
/// (I.1b model_map) + services model_path.
fn known_dirs() -> HashSet<String> {
    let cfg = platform_cfg();
    let mut out: BTreeSet<String> = BTreeSet::new();
    out.insert(expand(cfg.get("hf_cache").and_then(Value::as_str).unwrap_or("")));
    out.insert(expand("~/.lmstudio/models"));
    out.insert(expand("~/.ollama/models"));
    for key in ["gguf_dirs", "extra_model_dirs", "model_map_dirs"] {
        for d in strings_of(cfg.get(key)) {
            out.insert(expand(&d));
        }
    }
    for d in drive_root_paths(&cfg) {
        out.insert(d);
    }
    // scan_all_model_dirs() contributions (I.1b model_map scanners): the
    // dirname of every detected model path — HF snapshots, GGUF dirs,
    // LM Studio files, ollama manifest dirs, service-free paiton caches.
    for m in crate::model_map::scan_all_model_dirs(&cfg) {
        if let Some(p) = m.get("path").and_then(Value::as_str) {
            if !p.is_empty() {
                out.insert(p.rsplit_once('/').map(|(parent, _)| parent.to_string()).unwrap_or_default());
            }
        }
    }
    // load_services_config() equivalent: config_read::services reads the same
    // config_dir/services.json; the scan runs with config-pinned content.
    if let Some(cfg_dir) = paths().config_dir.as_ref() {
        if let Some(Value::Array(items)) = config_read_services(cfg_dir) {
            for s in items {
                if let Some(mp) = s.get("model_path").and_then(Value::as_str) {
                    // os.path.dirname(expand(p)) — model_path may be a FILE.
                    let e = expand(mp);
                    let dir = e.rsplit_once('/').map(|(parent, _)| parent.to_string()).unwrap_or_default();
                    out.insert(dir);
                }
            }
        }
    }
    out.into_iter().filter(|k| is_dir(k)).map(|k| real_path(&k)).collect()
}

fn config_read_services(dir: &Path) -> Option<Value> {
    let raw = fs::read_to_string(dir.join("services.json")).ok()?;
    serde_json::from_str::<Value>(&raw).ok()
}

/// MODEL_SCAN_ROOTS as resolved strings (home + fixed extra roots) — the
/// containment boundary app.py model_map_delete enforces.
pub(crate) fn scan_roots() -> Vec<String> {
    std::iter::once(home_dir())
        .chain(ROOTS_EXTRA.iter().map(|s| s.to_string()))
        .collect()
}

/// app.py model_map_delete post-pass: drop the deleted paths from the cached
/// rogue-scan state and rewrite model-scan.json with the same payload shape
/// (only when 'rogue' is truthy, same as Python's `if`).
pub(crate) fn prune_rogue(deleted: &std::collections::HashSet<String>) {
    let mut st = state().lock().unwrap();
    if st.rogue.is_empty() {
        return;
    }
    st.rogue.retain(|r| match r.get("path").and_then(Value::as_str) {
        Some(p) => !deleted.contains(p),
        None => true,
    });
    let payload = json!({
        "finished_at": st.finished_at.clone(),
        "checked": st.checked,
        "rogue": st.rogue.clone(),
    });
    drop(st);
    if let Some(dir) = paths().config_dir.as_ref() {
        // Same call the scan thread uses to persist (json.dump indent=2,
        // ensure_ascii, no trailing newline, atomic tmp+rename).
        let _ = config_write::write_json_atomic_style(&dir.join("model-scan.json"), &payload, false, 2, true);
    }
}

/// os.path.realpath: canonicalize when it exists; otherwise the lexical form
/// (Python resolves '..'/'symlinks' without requiring existence).
pub(crate) fn real_path(p: &str) -> String {
    match fs::canonicalize(p) {
        Ok(c) => c.to_string_lossy().into_owned(),
        Err(_) => p.to_string(),
    }
}

fn scan_suffix(name: &str) -> Option<&'static str> {
    SUFFIXES.iter().copied().find(|s| name.ends_with(s))
}

/// os.walk (topdown, followlinks=False, onerror=None) with the known-dirs
/// prune and the gate set; returns (found, checked).
fn walk(roots: &[String], known: &HashSet<String>, live: &Mutex<ScanState>) -> (Vec<Value>, u64) {
    let mut found: Vec<Value> = Vec::new();
    let mut checked: u64 = 0;
    for root in roots {
        if !is_dir(root) {
            continue;
        }
        let mut stack: Vec<String> = vec![root.clone()];
        // os.walk yields the current dir before its kept children, in scandir
        // order; a manual stack with reversed pushes reproduces that order.
        while let Some(dirpath) = stack.pop() {
            let Ok(rd) = fs::read_dir(&dirpath) else { continue };
            let mut dirs: Vec<String> = Vec::new();
            for entry in rd {
                let Ok(entry) = entry else { continue };
                let name = entry.file_name().to_string_lossy().into_owned();
                let ft = match entry.file_type() {
                    Ok(ft) => ft,
                    Err(_) => continue,
                };
                let path = format!("{dirpath}/{name}");
                if ft.is_dir() {
                    // dirnames entry; symlinked dirs stay listed but are never
                    // descended (followlinks=False).
                    if ft.is_symlink() {
                        continue;
                    }
                    let rp = match fs::canonicalize(&path) {
                        Ok(rp) => rp.to_string_lossy().into_owned(),
                        Err(_) => continue, // Python: OSError -> drop from keep
                    };
                    if known.contains(&rp) || SKIP_DIRS.contains(&name.to_lowercase().as_str()) {
                        continue;
                    }
                    dirs.push(path);
                } else if scan_suffix(&name).is_some() && !ft.is_symlink() {
                    let Ok(meta) = entry.metadata() else { continue };
                    if !meta.is_file() {
                        continue;
                    }
                    let size = meta.len();
                    if size < 1024 {
                        continue;
                    }
                    // Python gates the ambiguous .bin on the LOWERCASE name.
                    if name.to_lowercase().ends_with(".bin") && size < BIN_MIN_BYTES {
                        continue;
                    }
                    checked += 1;
                    live.lock().map(|mut st| st.checked = checked).ok();
                    found.push(json!({
                        "path": path,
                        "size_gb": round2(size as f64 / 1024f64.powi(3)),
                        "format": name.rsplit('.').next().unwrap_or(""),
                    }));
                }
            }
            for d in dirs.into_iter().rev() {
                stack.push(d);
            }
        }
    }
    (found, checked)
}

/// model_browse's proven round(x, 2) shape (Python decimal round, half-even).
fn round2(x: f64) -> f64 {
    py_round_n(x, 2)
}

fn ignore_set() -> HashSet<String> {
    let Some(dir) = paths().config_dir.as_ref() else { return HashSet::new() };
    let Ok(raw) = fs::read_to_string(dir.join("model-ignore.json")) else { return HashSet::new() };
    let Ok(v) = serde_json::from_str::<Value>(&raw) else { return HashSet::new() };
    strings_of(v.get("ignored")).into_iter().collect()
}

fn status_body() -> Value {
    let st = state().lock().unwrap();
    let ignored = ignore_set();
    let elapsed = match (st.running, st.started_epoch) {
        (true, Some(ts)) => Value::from(py_round_n(epoch_now() - ts, 0) as i64),
        _ => Value::Null,
    };
    json!({
        "running": st.running,
        "started_at": st.started_at,
        "checked": st.checked,
        "rogue": st.rogue.iter().filter(|r| {
            r.get("path").and_then(Value::as_str).map(|p| !ignored.contains(p)).unwrap_or(true)
        }).collect::<Vec<_>>(),
        "finished_at": st.finished_at,
        "last_error": st.last_error,
        "elapsed_s": elapsed,
    })
}

/// app.py start_model_scan (POST /api/models/scan).
pub(crate) async fn handle_start(
    State(proxy): State<crate::proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    req: axum::extract::Request,
) -> Response {
    // Starting a scan walks the filesystem and burns a core; an unpaired
    // network caller does not get to ask for either.
    let headers = req.headers().clone();
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    {
        let mut st = state().lock().unwrap();
        if st.running {
            return (StatusCode::OK, ApiResponse(json!({"success": true, "already_running": true}))).into_response();
        }
        st.running = true;
        st.started_at = Some(now_iso());
        // started_at prints truncated to whole seconds, and GET recomputes
        // elapsed from THAT string (datetime.fromisoformat), so the epoch
        // baseline is the floored second — not the exact instant.
        st.started_epoch = Some(epoch_now().floor());
        st.checked = 0;
        st.last_error = None;
    }
    let spawned = std::thread::Builder::new().spawn(|| {
        let known = known_dirs();
        let roots: Vec<String> = std::iter::once(home_dir())
            .chain(ROOTS_EXTRA.iter().map(|s| s.to_string()))
            .collect();
        let (found, _checked) = walk(&roots, &known, state());
        let finished_at = now_iso();
        {
            let mut st = state().lock().unwrap();
            st.running = false;
            st.finished_at = Some(finished_at);
            st.rogue = found;
        }
        // json.dump({'finished_at','checked','rogue'}, indent=2) — the file
        // the NEXT boot (either engine) loads back.
        if let Some(dir) = paths().config_dir.as_ref() {
            let st = state().lock().unwrap();
            let payload = json!({
                "finished_at": st.finished_at,
                "checked": st.checked,
                "rogue": st.rogue,
            });
            let _ = config_write::write_json_atomic_style(&dir.join("model-scan.json"), &payload, false, 2, true);
        }
    });
    if spawned.is_err() {
        // 0.5.624's lesson: never report a scan that will never finish.
        // app.py lets threading.Thread().start()'s RuntimeError become a Flask
        // 500; the shell answers the same failure shape as every other
        // internal error here instead of a half-started scan.
        let mut st = state().lock().unwrap();
        st.running = false;
        st.started_at = None;
        st.started_epoch = None;
        return (StatusCode::OK, ApiResponse(json!({"success": false, "message": "can't start new thread"}))).into_response();
    }
    (StatusCode::OK, ApiResponse(json!({"success": true, "started": true}))).into_response()
}

/// app.py model_scan_status (GET /api/models/scan).
pub(crate) async fn handle_status(
    State(proxy): State<crate::proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    req: axum::extract::Request,
) -> Response {
    // The scan body carries every model path on the machine. It reached the
    // gate by being relayed; answered locally it has to run the gate itself.
    let headers = req.headers().clone();
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    (StatusCode::OK, ApiResponse(status_body())).into_response()
}
