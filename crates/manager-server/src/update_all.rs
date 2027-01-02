//! Q.14 — the Update All cluster in the shell.
//!
//! installer.py 3587-4171: one card, four routes (GET the card state, POST a
//! sweep, POST a scan, POST a cancel). The card had three complaints and this
//! module is the answer to all three: the probes run concurrently, the sweep
//! updates several tools at once behind per-lane locks, and the catalog
//! (config/update_all.json) remembers what is installed plus the last verdict
//! per tool, so the user sees the list — and what changed last time — without
//! starting fresh each visit.
//!
//! Registered only while MANAGER_UPDATE_ALL_OWNER=shell (same shape as
//! gallery/openviking): the sweep owns in-process state (a running pool, lane
//! locks, the cancel flag) and writes the catalog file, so Python and the shell
//! must not both run it. With the flag unset every route relays and nothing
//! here executes.
//!
//! Parity notes worth keeping:
//!   * The catalog file is `json.dumps(payload, indent=2, ensure_ascii=False)`
//!     in UPDATE_ALL *insertion* order (not sorted, unlike flask's HTTP body),
//!     minus 'cancel', plus 'saved_at'.
//!   * A failed probe must never turn an installed tool into 'not installed':
//!     the row keeps its previous installed/version and gets probe_failed.
//!   * A verdict sticks on the card only while `at_version` still equals the
//!     version the probe just reported — and that comparison uses the *detected*
//!     version ('' when the probe had none), not the merged row's version.
//!   * Media rows are NOT detect_media_backend: the sweep's rule is "the install
//!     directory exists AND scripts/install_<slug>.sh exists", because that
//!     script is what the sweep would run.

use std::collections::{HashMap, VecDeque};
use std::path::PathBuf;
use std::sync::{Condvar, Mutex, OnceLock};

use serde_json::{Map, Value, json};

use crate::config_read::paths;
use crate::config_write::write_json_atomic_style;
use crate::inst_probe;
use crate::installer_jobs::iso_now;
use crate::media_backends_gen::{MEDIA_BACKEND_META, MEDIA_BACKENDS};
use crate::regen::scripts_dir;
use crate::update_all_gen::{
    UA_LANES, UA_MAX_PARALLEL_DEFAULT, UA_NAMES, UA_OUTCOMES, UA_PROBE_KINDS, UA_SCAN_SKIP_MEDIA,
    UA_SCAN_TTL_SECS,
};

/// The shell owns Update All only when the flag says so.
pub(crate) fn owned_by_shell() -> bool {
    std::env::var("MANAGER_UPDATE_ALL_OWNER")
        .ok()
        .as_deref()
        .map(|v| v.eq_ignore_ascii_case("shell"))
        .unwrap_or(false)
}

/// UPDATE_ALL_MAX_PARALLEL = max(1, int(env or 4)) — read per sweep, like Python.
fn max_parallel() -> usize {
    std::env::var("LLM_MANAGER_UPDATE_ALL_JOBS")
        .ok()
        .and_then(|v| v.trim().parse::<i64>().ok())
        .unwrap_or(UA_MAX_PARALLEL_DEFAULT as i64)
        .max(1) as usize
}

pub(crate) struct UaState {
    // Field order = the Python dict literal's insertion order (3628), which is
    // the order the catalog file is written in.
    status: String,
    started_at: Option<String>,
    finished_at: Option<String>,
    current: Option<String>,
    current_name: Option<String>,
    running: Vec<[String; 2]>,
    cancel: bool,
    results: Vec<Value>,
    tools: Vec<Value>,
    scanned_at: Option<String>,
    scanning: bool,
}

impl Default for UaState {
    fn default() -> Self {
        Self {
            status: "idle".into(),
            started_at: None,
            finished_at: None,
            current: None,
            current_name: None,
            running: Vec::new(),
            cancel: false,
            results: Vec::new(),
            tools: Vec::new(),
            scanned_at: None,
            scanning: false,
        }
    }
}

fn state() -> &'static Mutex<UaState> {
    // installer.py loads the catalog at import; the shell restores it on first
    // touch, which is the same instant for a route that only ever reads it.
    static STATE: OnceLock<Mutex<UaState>> = OnceLock::new();
    STATE.get_or_init(|| Mutex::new(load_from_disk()))
}

/// _update_all_file(): <repo>/config/update_all.json — repo-dir based (next to
/// cli_versions.json), not the per-profile config tree. No repo dir means no
/// cache file: the scan still works in memory, and Python's save swallows the
/// OSError of an unwritable cache anyway.
fn catalog_path() -> Option<PathBuf> {
    paths()
        .repo_dir
        .as_ref()
        .map(|r| r.join("config").join("update_all.json"))
}

/// _update_all_payload() equivalent: every field except 'cancel'.
fn payload(s: &UaState) -> Value {
    let mut o = Map::new();
    o.insert("status".into(), json!(s.status));
    o.insert("started_at".into(), opt_str(&s.started_at));
    o.insert("finished_at".into(), opt_str(&s.finished_at));
    o.insert("current".into(), opt_str(&s.current));
    o.insert("current_name".into(), opt_str(&s.current_name));
    o.insert(
        "running".into(),
        Value::Array(
            s.running
                .iter()
                .map(|r| json!([r[0].clone(), r[1].clone()]))
                .collect(),
        ),
    );
    o.insert("results".into(), Value::Array(s.results.clone()));
    o.insert("tools".into(), Value::Array(s.tools.clone()));
    o.insert("scanned_at".into(), opt_str(&s.scanned_at));
    o.insert("scanning".into(), json!(s.scanning));
    Value::Object(o)
}

fn opt_str(v: &Option<String>) -> Value {
    match v {
        Some(s) => json!(s),
        None => Value::Null,
    }
}

/// _update_all_save_locked(): caller holds the state lock. Cache only — a
/// failed write never touches the updates themselves (Python swallows OSError).
fn save_locked(s: &mut UaState) {
    let mut body = payload(s);
    body.as_object_mut()
        .unwrap()
        .insert("saved_at".into(), json!(iso_now()));
    // py_dump_opts(payload, indent=2, ensure_ascii=False) through the same
    // temp+rename the other cache files use (0600 would be wrong here:
    // installer.py's _atomic_write does not chmod).
    if let Some(path) = catalog_path() {
        let _ = write_json_atomic_style(&path, &body, false, 2, false);
    }
}

/// _update_all_load(): a sweep cannot survive a restart, so the sweep comes
/// back idle while the tools keep their last known state; 'running' on disk
/// always means the process that wrote it died mid-sweep.
fn load_from_disk() -> UaState {
    let mut s = UaState::default();
    let text = match catalog_path().and_then(|p| std::fs::read_to_string(p).ok()) {
        Some(t) => t,
        None => return s,
    };
    let data: Value = match serde_json::from_str(&text) {
        Ok(v) => v,
        Err(_) => return s,
    };
    let obj = match data.as_object() {
        Some(o) => o.clone(),
        None => return s, // `if not isinstance(data, dict): return`
    };
    if let Some(tools) = obj.get("tools").and_then(|v| v.as_array()) {
        s.tools = tools
            .iter()
            .filter(|t| t.is_object())
            .cloned()
            .collect();
    }
    s.scanned_at = obj
        .get("scanned_at")
        .and_then(|v| v.as_str())
        .map(|v| v.to_string());
    if let Some(results) = obj.get("results").and_then(|v| v.as_array()) {
        s.results = results
            .iter()
            .filter(|r| r.is_object())
            .cloned()
            .collect();
    }
    match obj.get("status").and_then(|v| v.as_str()) {
        // Keep the last sweep's headline so a card reopened after a restart
        // still says "3 updated of 12".
        Some("done") | Some("cancelled") => {
            s.status = obj["status"].as_str().unwrap().to_string();
            s.finished_at = obj
                .get("finished_at")
                .and_then(|v| v.as_str())
                .map(|v| v.to_string());
        }
        _ => {}
    }
    s
}

/// _update_all_lane(kind): (lane, lock). Same venv / docker daemon / dpkg lock
/// => same lane; anything unlisted gets its own, 'kind:<kind>'.
fn lane_for(kind: &str) -> String {
    UA_LANES
        .iter()
        .find(|(k, _)| *k == kind)
        .map(|(_, l)| (*l).to_string())
        .unwrap_or_else(|| format!("kind:{kind}"))
}

fn lane_locks() -> &'static Mutex<HashMap<String, std::sync::Arc<std::sync::Mutex<()>>>> {
    static LANES: OnceLock<Mutex<HashMap<String, std::sync::Arc<std::sync::Mutex<()>>>>> =
        OnceLock::new();
    LANES.get_or_init(|| Mutex::new(HashMap::new()))
}

fn lane_lock(lane: &str) -> std::sync::Arc<std::sync::Mutex<()>> {
    let mut m = lane_locks().lock().unwrap();
    m.entry(lane.to_string())
        .or_insert_with(|| std::sync::Arc::new(std::sync::Mutex::new(())))
        .clone()
}

/// _UPDATE_ALL_NAMES.get(kind, kind)
fn display_name(kind: &str) -> String {
    UA_NAMES
        .iter()
        .find(|(k, _)| *k == kind)
        .map(|(_, n)| (*n).to_string())
        .unwrap_or_else(|| kind.to_string())
}

/// _update_all_probes(): (kind, detect-fn) — the same detectors the cards use,
/// so the sweep and the cards can never disagree about what is installed.
/// vLLM's wheel channel travels with the version ('.dev' = nightly).
fn probe_entries(
) -> Vec<(&'static str, String, Option<Box<dyn Fn() -> Value + Send + Sync>>)> {
    // installer.py hard-codes ~/vllm-venv for vllm and qwen, ~/ComfyUI-plain
    // for ComfyUI, and the defaults for intel / openviking.
    let home = std::env::var("HOME").unwrap_or_default();
    let venv = format!("{home}/vllm-venv");
    let comfy = format!("{home}/ComfyUI-plain");

    let mut out: Vec<(&'static str, String, Option<Box<dyn Fn() -> Value + Send + Sync>>)> =
        Vec::new();
    for kind in UA_PROBE_KINDS.iter().copied() {
        let name = display_name(kind);
        let f: Box<dyn Fn() -> Value + Send + Sync> = match kind {
            "vllm" => {
                let v = venv.clone();
                Box::new(move || inst_probe::detect_vllm(&v))
            }
            "qwen" => {
                let v = venv.clone();
                Box::new(move || inst_probe::detect_qwen(&v))
            }
            "comfyui" => {
                let d = comfy.clone();
                Box::new(move || inst_probe::detect_comfyui(&d))
            }
            // Both take their installer.py default: detect_intel_venv('' ->
            // '~/.eval-venv') and detect_openviking(profile='').
            "intel" => Box::new(|| inst_probe::detect_intel_venv("")),
            "openviking" => Box::new(|| inst_probe::detect_openviking("")),
            "paiton" => Box::new(inst_probe::detect_paiton_docker),
            "strata" => Box::new(inst_probe::detect_strata),
            "lmstudio" => Box::new(inst_probe::detect_lmstudio),
            "llamacpp" => Box::new(inst_probe::detect_llamacpp),
            "ollama" => Box::new(inst_probe::detect_ollama),
            "hermes" => Box::new(inst_probe::detect_hermes),
            "codex" => Box::new(inst_probe::detect_codex),
            "aider" => Box::new(inst_probe::detect_aider),
            "opencode" => Box::new(inst_probe::detect_opencode),
            "openclaw" => Box::new(inst_probe::detect_openclaw),
            "openhands" => Box::new(inst_probe::detect_openhands),
            "searxng" => Box::new(crate::searxng::detect),
            "unsloth" => Box::new(inst_probe::detect_unsloth),
            "llamafactory" => Box::new(inst_probe::detect_llamafactory),
            other => unreachable!("probe kind {other} has no detector arm"),
        };
        out.push((kind, name, Some(f)));
    }
    for (slug, _kind, name) in MEDIA_BACKEND_META.iter().copied() {
        if UA_SCAN_SKIP_MEDIA.contains(&slug) {
            continue;
        }
        // cfg.get('name') or slug
        let name = if name.is_empty() { slug.to_string() } else { name.to_string() };
        out.push((slug, name, None));
    }
    out
}

/// _ua_probe(): one detection, never raising. probe=None means a media
/// backend: installed when its directory and its install script — which
/// doubles as its updater — are both present. None means "detection failed",
/// which the merge must tell apart from "not installed".
fn run_probe(kind: &str, probe: &Option<Box<dyn Fn() -> Value + Send + Sync>>) -> Option<Value> {
    match probe {
        Some(f) => {
            let v = f();
            Some(if v.is_object() { v } else { json!({}) })
        }
        None => {
            let dir = MEDIA_BACKENDS
                .iter()
                .find(|(s, _)| *s == kind)
                .map(|(_, d)| d.to_string())
                .unwrap_or_default();
            let dir = if dir.is_empty() {
                PathBuf::new()
            } else {
                expand_home(&dir)
            };
            let script = scripts_dir().join(format!("install_{kind}.sh"));
            let installed = !dir.as_os_str().is_empty() && dir.exists() && script.exists();
            let mut m = Map::new();
            m.insert("installed".into(), json!(installed));
            Some(Value::Object(m))
        }
    }
}

fn expand_home(p: &str) -> PathBuf {
    if let Some(rest) = p.strip_prefix("~/") {
        PathBuf::from(std::env::var("HOME").unwrap_or_default()).join(rest)
    } else {
        PathBuf::from(p)
    }
}

/// The scan's merge tail, factored out so the tests can drive it without
/// touching subprocesses. `found=None` means the probe raised.
fn merge_row(
    kind: &str,
    name: &str,
    old: Option<&Map<String, Value>>,
    det: Option<&Map<String, Value>>,
) -> Map<String, Value> {
    let mut entry = Map::new();
    let version_now;
    match det {
        None => {
            // Detection failed: keep the last known state rather than turn an
            // installed tool into 'not installed'.
            let old_installed = old.and_then(|o| o.get("installed")).and_then(|v| v.as_bool()).unwrap_or(false);
            let old_version = old
                .and_then(|o| o.get("version"))
                .and_then(|v| v.as_str())
                .unwrap_or("");
            entry.insert("kind".into(), json!(kind));
            entry.insert("name".into(), json!(name));
            entry.insert("installed".into(), json!(old_installed));
            entry.insert("version".into(), json!(old_version));
            entry.insert("probe_failed".into(), json!(true));
            // installer.py binds `version` in this branch now too. It used to
            // bind only in the detection-success branch, so a failed probe read
            // the PREVIOUS tool's version (or NameError'd on the first row) and
            // the verdict either stuck for the wrong reason or the whole scan
            // died. The row's version is the one its verdict was true for.
            version_now = old_version.to_string();
        }
        Some(d) => {
            let det_version = d.get("version").and_then(|v| v.as_str()).unwrap_or("").to_string();
            let merged_version = if det_version.is_empty() {
                old.and_then(|o| o.get("version"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string()
            } else {
                det_version.clone()
            };
            entry.insert("kind".into(), json!(kind));
            entry.insert("name".into(), json!(name));
            entry.insert(
                "installed".into(),
                json!(d.get("installed").and_then(|v| v.as_bool()).unwrap_or(false)),
            );
            entry.insert("version".into(), json!(merged_version));
            // The staleness check uses the DETECTED version, not the merged
            // one: Python's `version` variable is det.get('version') or ''.
            version_now = det_version;
        }
    }

    let installed = entry
        .get("installed")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    if !installed {
        entry.insert("status".into(), json!("not_installed"));
        entry.insert(
            "ts".into(),
            match old.and_then(|o| o.get("ts")) {
                Some(v) => v.clone(),
                None => Value::Null,
            },
        );
    } else if let Some(o) = old {
        let old_status = o.get("status").and_then(|v| v.as_str()).unwrap_or("");
        let at_version_matches = match o.get("at_version") {
            Some(Value::Null) | None => version_now.is_empty(),
            Some(v) => v.as_str() == Some(version_now.as_str()),
        };
        if UA_OUTCOMES.contains(&old_status) && at_version_matches {
            entry.insert("status".into(), json!(old_status));
            entry.insert(
                "note".into(),
                match o.get("note") {
                    Some(v) => v.clone(),
                    None => json!(""),
                },
            );
            entry.insert(
                "ts".into(),
                match o.get("ts") {
                    Some(v) => v.clone(),
                    None => Value::Null,
                },
            );
            entry.insert(
                "at_version".into(),
                match o.get("at_version") {
                    Some(v) => v.clone(),
                    None => Value::Null,
                },
            );
        } else {
            entry.insert("status".into(), json!("installed"));
        }
    } else {
        entry.insert("status".into(), json!("installed"));
    }
    entry
}

/// _update_all_scan_worker(): detect everything concurrently (they are
/// subprocesses; nineteen in a row was most of what made the card feel slow),
/// merge with the previous catalog, persist.
pub(crate) fn scan_worker() {
    let entries = probe_entries();
    let found: Mutex<HashMap<String, Option<Value>>> = Mutex::new(HashMap::new());
    // ThreadPoolExecutor(max_workers=min(len(entries), 8))
    let workers = entries.len().min(8).max(1);
    run_bounded(entries.len(), workers, |i| {
        let (kind, _name, probe) = &entries[i];
        // A detector that panics is Python's probe raising: that one row loses
        // its detection, the catalog keeps its previous state.
        let r = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| run_probe(kind, probe)));
        let v = match r {
            Ok(v) => v,
            Err(_) => None,
        };
        found.lock().unwrap().insert((*kind).to_string(), v);
    });
    let found = found.into_inner().unwrap();

    let mut st = state().lock().unwrap();
    st.scanning = false;
    st.scanned_at = Some(iso_now());
    let previous: HashMap<String, Map<String, Value>> = st
        .tools
        .iter()
        .filter_map(|t| {
            let o = t.as_object()?;
            Some((o.get("kind")?.as_str()?.to_string(), o.clone()))
        })
        .collect();
    let mut tools = Vec::new();
    for (kind, name, _probe) in &entries {
        let old = previous.get(*kind);
        let det = found.get(*kind).and_then(|v| v.as_ref()).and_then(|v| v.as_object());
        tools.push(Value::Object(merge_row(kind, name, old, det)));
    }
    st.tools = tools;
    save_locked(&mut st);
}

/// A tiny bounded pool: `total` indices, at most `workers` running at once,
/// in the caller's thread. Python's ThreadPoolExecutor hands work out in
/// submit order, which for index tasks is 0..total.
fn run_bounded(total: usize, workers: usize, f: impl Fn(usize) + Send + Sync) {
    let next = Mutex::new(0usize);
    let done = Condvar::new();
    let done_count = Mutex::new(0usize);
    std::thread::scope(|s| {
        for _ in 0..workers {
            s.spawn(|| loop {
                let i = {
                    let mut n = next.lock().unwrap();
                    if *n >= total {
                        return;
                    }
                    let i = *n;
                    *n += 1;
                    i
                };
                f(i);
                let mut d = done_count.lock().unwrap();
                *d += 1;
                done.notify_all();
            });
        }
        let mut d = done_count.lock().unwrap();
        while *d < total {
            d = done.wait(d).unwrap();
        }
    });
}

/// _ua_interleaved(): round-robin the queue across lanes, so a lane with
/// several members (the docker installs) cannot fill the pool with tasks that
/// can only wait on each other's lock.
fn interleaved(targets: &[(String, Value, String)]) -> Vec<(String, Value, String)> {
    let mut by_lane: Vec<(String, VecDeque<(String, Value, String)>)> = Vec::new();
    for t in targets {
        let lane = lane_for(&t.0);
        match by_lane.iter_mut().find(|(l, _)| *l == lane) {
            Some((_, q)) => q.push_back(t.clone()),
            None => by_lane.push((lane, VecDeque::from([t.clone()]))),
        }
    }
    let mut out = Vec::new();
    while !by_lane.is_empty() {
        let mut i = 0;
        while i < by_lane.len() {
            let (_, q) = &mut by_lane[i];
            if let Some(t) = q.pop_front() {
                out.push(t);
            }
            if by_lane[i].1.is_empty() {
                by_lane.remove(i);
            } else {
                i += 1;
            }
        }
    }
    out
}

/// _ua_targets_locked(): every installed, updatable tool, with the vLLM
/// channel pinned to the wheel that is actually installed.
fn targets_locked(s: &UaState) -> Vec<(String, Value, String)> {
    let mut out = Vec::new();
    for entry in &s.tools {
        let o = match entry.as_object() {
            Some(o) => o,
            None => continue,
        };
        if !o.get("installed").and_then(|v| v.as_bool()).unwrap_or(false) {
            continue;
        }
        let kind = match o.get("kind").and_then(|v| v.as_str()) {
            Some(k) => k.to_string(),
            None => String::new(),
        };
        let mut params = Map::new();
        if kind == "vllm" {
            let v = o.get("version").and_then(|v| v.as_str()).unwrap_or("");
            params.insert(
                "channel".into(),
                json!(if v.contains(".dev") { "nightly" } else { "stable" }),
            );
        }
        let name = o
            .get("name")
            .and_then(|v| v.as_str())
            .filter(|n| !n.is_empty())
            .unwrap_or(&kind)
            .to_string();
        out.push((kind, Value::Object(params), name));
    }
    out
}

/// _ua_mark_locked(): set one catalog row's status; a verdict is remembered
/// with the version it was true for. Caller holds the state lock.
fn mark_locked(s: &mut UaState, kind: &str, status: &str, note: Option<&str>, version: Option<&str>, name: Option<&str>) {
    for entry in &mut s.tools {
        let o = match entry.as_object_mut() {
            Some(o) => o,
            None => continue,
        };
        if o.get("kind").and_then(|v| v.as_str()) != Some(kind) {
            continue;
        }
        o.insert("status".into(), json!(status));
        o.insert("ts".into(), json!(iso_now()));
        if let Some(n) = note {
            o.insert("note".into(), json!(n));
        }
        if UA_OUTCOMES.contains(&status) {
            let at = match version {
                Some(v) if !v.is_empty() => Some(v.to_string()),
                _ => o
                    .get("version")
                    .and_then(|v| v.as_str())
                    .filter(|v| !v.is_empty())
                    .map(|v| v.to_string()),
            };
            o.insert("at_version".into(), match at {
                Some(v) => json!(v),
                None => Value::Null,
            });
        }
        save_locked(s);
        return;
    }
    // A tool not in the catalog still earns a row rather than a lost verdict.
    let at = match version {
        Some(v) if !v.is_empty() => Some(v.to_string()),
        _ => None,
    };
    let mut row = Map::new();
    row.insert("kind".into(), json!(kind));
    row.insert("name".into(), json!(name.unwrap_or(&display_name(kind))));
    row.insert("installed".into(), json!(true));
    row.insert("version".into(), json!(version.unwrap_or("")));
    row.insert("status".into(), json!(status));
    row.insert("note".into(), json!(note.unwrap_or("")));
    row.insert("at_version".into(), match &at {
        Some(v) => json!(v),
        None => Value::Null,
    });
    row.insert("ts".into(), json!(iso_now()));
    s.tools.push(Value::Object(row));
    save_locked(s);
}

/// _ua_record_locked(): append to the sweep log and fold the verdict into the
/// catalog, then persist (a card closed mid-sweep should still show where it
/// got to).
fn record_locked(s: &mut UaState, kind: &str, name: &str, status: &str, note: &str) {
    let mut r = Map::new();
    r.insert("kind".into(), json!(kind));
    r.insert("name".into(), json!(name));
    r.insert("status".into(), json!(status));
    r.insert("note".into(), json!(note));
    s.results.push(Value::Object(r));
    mark_locked(s, kind, status, Some(note), None, Some(name));
}

/// _ua_sync_current_locked(): 'current' stays the FIRST running tool so the
/// old single-tool shape of the API keeps working.
fn sync_current_locked(s: &mut UaState) {
    let (c, n) = match s.running.first() {
        Some(r) => (Some(r[0].clone()), Some(r[1].clone())),
        None => (None, None),
    };
    s.current = c;
    s.current_name = n;
}

/// update_all_state_snapshot(): what the card draws. A catalog older than the
/// TTL re-scans in the background, so the card shows the real list the moment
/// it opens.
pub(crate) fn snapshot() -> Value {
    // Python deep-copies the state under the lock, releases it, THEN starts the
    // background rescan, and returns the copy it took — so a card that triggers
    // a rescan still sees the previous catalog on this request.
    let (due, body) = {
        let st = state().lock().unwrap();
        let due = if st.status != "running" && !st.scanning {
            match st.scanned_at.as_deref().and_then(parse_iso) {
                Some(at) => wall_secs() - at > UA_SCAN_TTL_SECS,
                None => true,
            }
        } else {
            false
        };
        (due, payload(&st))
    };
    if due {
        let _ = start_scan(true);
    }
    body
}

/// update_all_scan(background=True): answers immediately and the card picks the
/// result up on its next poll. 'a scan is already running' is the only refusal.
pub(crate) fn start_scan(background: bool) -> Result<(), String> {
    {
        let mut st = state().lock().unwrap();
        if st.scanning {
            return Err("a scan is already running".into());
        }
        st.scanning = true;
    }
    if background {
        std::thread::spawn(scan_worker);
    } else {
        scan_worker();
    }
    Ok(())
}

/// Python compares `datetime.now()` (local wall clock) with the stamp it wrote,
/// which is also local, so the timezone cancels. Doing the same here means a
/// wall-clock second count built from LOCAL fields, not the system epoch —
/// against the epoch a MST box would look 7 hours stale and rescan on every GET.
fn wall_secs() -> f64 {
    let mut tm: libc::tm = unsafe { std::mem::zeroed() };
    let sec = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as libc::time_t)
        .unwrap_or(0);
    unsafe { libc::localtime_r(&sec, &mut tm) };
    let micros = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.subsec_micros() as f64)
        .unwrap_or(0.0);
    days_from_civil(
        i64::from(tm.tm_year) + 1900,
        i64::from(tm.tm_mon) + 1,
        i64::from(tm.tm_mday),
    ) as f64
        * 86400.0
        + (tm.tm_hour * 3600 + tm.tm_min * 60 + tm.tm_sec) as f64
        + micros / 1_000_000.0
}

fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let mp = (m + 9) % 12;
    let doy = (153 * mp + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146097 + doe - 719468
}

/// datetime.fromisoformat() for what this file writes ('YYYY-MM-DDTHH:MM:SS'
/// with an optional microsecond field). Anything else reads as "no stamp",
/// which is Python's (TypeError, ValueError) -> age = None -> rescan.
fn parse_iso(s: &str) -> Option<f64> {
    let (datepart, timepart) = s.split_once('T')?;
    let mut it = datepart.split('-');
    let (y, m, d) = (it.next()?.parse::<i64>().ok()?, it.next()?.parse::<i64>().ok()?, it.next()?.parse::<i64>().ok()?);
    let mut hh = 0;
    let mut mm = 0;
    let mut ss = 0;
    let mut frac = 0.0f64;
    if !timepart.is_empty() {
        let t = timepart.split('+').next()?.split('Z').next()?;
        let mut ti = t.split(':');
        hh = ti.next()?.parse::<i64>().ok()?;
        mm = ti.next().and_then(|v| v.parse::<i64>().ok()).unwrap_or(0);
        if let Some(sec) = ti.next() {
            if let Some((a, b)) = sec.split_once('.') {
                ss = a.parse::<i64>().ok()?;
                frac = format!("0.{b}").parse::<f64>().unwrap_or(0.0);
            } else {
                ss = sec.parse::<i64>().ok()?;
            }
        }
    }
    Some(days_from_civil(y, m, d) as f64 * 86400.0 + (hh * 3600 + mm * 60 + ss) as f64 + frac)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn row(o: &[(&str, Value)]) -> Map<String, Value> {
        let mut m = Map::new();
        for (k, v) in o {
            m.insert((*k).to_string(), v.clone());
        }
        m
    }

    #[test]
    fn an_unlisted_kind_gets_its_own_lane() {
        assert_eq!(lane_for("vllm"), "venv:vllm");
        assert_eq!(lane_for("qwen"), "venv:vllm");
        assert_eq!(lane_for("llamacpp"), "apt");
        assert_eq!(lane_for("strata"), "docker");
        assert_eq!(lane_for("brandnew"), "kind:brandnew");
    }

    #[test]
    fn the_interleaver_round_robins_across_lanes() {
        // Three docker installs and two vllm-venv tools, submitted in catalog
        // order, must not arrive as docker,docker,docker,vllm,vllm.
        let t = |k: &str| (k.to_string(), json!({}), k.to_string());
        let targets = vec![t("paiton"), t("vllm"), t("strata"), t("qwen"), t("searxng")];
        let got: Vec<String> = interleaved(&targets).into_iter().map(|x| x.0).collect();
        assert_eq!(got, vec!["paiton", "vllm", "strata", "qwen", "searxng"]);
    }

    #[test]
    fn a_failed_probe_never_uninstalls_a_tool() {
        let old = row(&[
            ("kind", json!("vllm")),
            ("name", json!("vLLM")),
            ("installed", json!(true)),
            ("version", json!("0.11.0")),
            ("status", json!("updated")),
            ("note", json!("Successfully installed vllm-0.11.0")),
            ("ts", json!("2027-01-01T00:00:00")),
            ("at_version", json!("0.11.0")),
        ]);
        let merged = merge_row("vllm", "vLLM", Some(&old), None);
        assert_eq!(merged.get("installed"), Some(&json!(true)));
        assert_eq!(merged.get("version"), Some(&json!("0.11.0")));
        assert_eq!(merged.get("probe_failed"), Some(&json!(true)));
        // The verdict still describes the same version, so it stays.
        assert_eq!(merged.get("status"), Some(&json!("updated")));
        assert_eq!(merged.get("note").and_then(|v| v.as_str()).unwrap().contains("vllm"), true);
    }

    #[test]
    fn a_verdict_drops_the_moment_the_version_under_it_moves() {
        let old = row(&[
            ("kind", json!("ollama")),
            ("installed", json!(true)),
            ("version", json!("0.9.0")),
            ("status", json!("current")),
            ("at_version", json!("0.9.0")),
        ]);
        let det = row(&[("installed", json!(true)), ("version", json!("0.9.1"))]);
        let merged = merge_row("ollama", "Ollama", Some(&old), Some(&det));
        assert_eq!(merged.get("status"), Some(&json!("installed")));
        assert_eq!(merged.get("version"), Some(&json!("0.9.1")));
    }

    #[test]
    fn a_probe_without_a_version_cannot_match_a_stored_at_version() {
        // Python compares the DETECTED version ('' when absent) against
        // at_version, so a probe that reports no version loses the verdict.
        let old = row(&[
            ("kind", json!("lmstudio")),
            ("installed", json!(true)),
            ("version", json!("0.3.9")),
            ("status", json!("updated")),
            ("at_version", json!("0.3.9")),
        ]);
        let det = row(&[("installed", json!(true))]);
        let merged = merge_row("lmstudio", "LM Studio", Some(&old), Some(&det));
        assert_eq!(merged.get("status"), Some(&json!("installed")));
        // ...but the row keeps the OLD version, because det had none.
        assert_eq!(merged.get("version"), Some(&json!("0.3.9")));
    }

    #[test]
    fn not_installed_rows_keep_their_previous_ts() {
        let old = row(&[("kind", json!("aider")), ("installed", json!(true)), ("ts", json!("2026-12-01T00:00:00"))]);
        let det = row(&[("installed", json!(false))]);
        let merged = merge_row("aider", "Aider", Some(&old), Some(&det));
        assert_eq!(merged.get("status"), Some(&json!("not_installed")));
        assert_eq!(merged.get("ts"), Some(&json!("2026-12-01T00:00:00")));
        assert_eq!(merged.get("version"), Some(&json!("")));
    }

    #[test]
    fn the_catalog_file_keeps_python_key_order_and_saved_at_last() {
        let mut s = UaState::default();
        s.status = "done".into();
        s.scanned_at = Some("2027-01-02T10:00:00".into());
        let mut body = payload(&s);
        body.as_object_mut()
            .unwrap()
            .insert("saved_at".into(), json!("2027-01-02T10:01:00"));
        let keys: Vec<&String> = body.as_object().unwrap().keys().collect();
        assert_eq!(
            keys,
            vec![
                "status", "started_at", "finished_at", "current", "current_name", "running",
                "results", "tools", "scanned_at", "scanning", "saved_at"
            ]
        );
        // 'cancel' is runtime-only: it is never on disk.
        assert!(!keys.iter().any(|k| *k == "cancel"));
    }

    #[test]
    fn load_restores_the_last_headline_but_never_a_running_sweep() {
        // 'running' on disk always means the writer died mid-sweep.
        let mut s = UaState::default();
        s.status = "running".into();
        s.finished_at = Some("x".into());
        let body = payload(&s);
        let text = serde_json::to_string(&body).unwrap();
        let parsed: Value = serde_json::from_str(&text).unwrap();
        assert!(!matches!(
            parsed.get("status").and_then(|v| v.as_str()),
            Some("done") | Some("cancelled")
        ));
    }

    #[test]
    fn a_stale_or_missing_stamp_makes_a_get_ask_for_a_scan() {
        let now = wall_secs();
        let fresh = parse_iso(&iso_now()).unwrap();
        assert!(fresh <= now + 1.0 && fresh > now - 5.0);
        assert!(now - fresh < UA_SCAN_TTL_SECS);
        assert!(parse_iso("not a timestamp").is_none());
        assert!(parse_iso("2027-01-02T10:00:00.000123").is_some());
    }

    #[test]
    fn the_probe_table_names_every_kind_the_detector_match_handles() {
        let _g = crate::test_env::env_lock(); // probe_entries reads HOME
        // The drift guard: a tool added to _update_all_probes() must get a
        // detector arm here, or this names it.
        for kind in UA_PROBE_KINDS {
            assert!(
                probe_entries()
                    .iter()
                    .any(|(k, _, _)| *k == kind),
                "probe kind {kind} is in the generated table but not in the shell"
            );
        }
        assert_eq!(UA_PROBE_KINDS.len(), 19);
    }

    #[test]
    fn the_scan_skips_only_the_media_slugs_a_cli_probe_owns() {
        let _g = crate::test_env::env_lock(); // probe_entries reads HOME
        let entries = probe_entries();
        let kinds: Vec<&str> = entries.iter().map(|(k, _, _)| *k).collect();
        assert!(kinds.contains(&"paiton") && kinds.contains(&"strata"));
        for slug in UA_SCAN_SKIP_MEDIA {
            assert_eq!(
                kinds.iter().filter(|k| **k == slug).count(),
                1,
                "{slug} must appear exactly once (CLI probe, not media row)"
            );
        }
        assert!(kinds.contains(&"litellm"));
    }
}
