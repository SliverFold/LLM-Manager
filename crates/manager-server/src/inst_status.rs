//! Phase G.3b — GET /api/installer/status answered by the shell.
//!
//! Mirrors app.py `get_installer_status` (17741) with the jobs key FETCHED (or
//! read in-process once MANAGER_JOBS_OWNER=shell — see fetch_jobs)
//! instead of owned: the probe sweep is G.3a's `inst_probe` (the shell can
//! observe the host as well as the backend can), but install jobs are
//! threads of the backend process — process control, the standing relay line.
//! One writer remains for `installer.JOBS`; the shell fetches the identical
//! `dict(job, id=jid)` list from the backend's `GET /api/installer/jobs`
//! (Python-repo prep commit eebb253) on every call and embeds it, so the
//! cache key churns on job changes exactly as it does backend-side.
//!
//! Pieces of the Python route reproduced here:
//! * key = (venv, comfy_dir, tools_venv, vcc, ov, guidellm, intel,
//!   len(jobs), max finished_at) — provided query args stay RAW in the key
//!   (Python only expanduser-s the defaults);
//! * 30 s TTL; a fresh hit serves, a stale hit serves AND fires one
//!   background refresh per key (`_INSTALLER_REFRESHING` single-flight);
//!   a running job busts the cache and re-sweeps synchronously;
//! * cache pruned to 6 entries (oldest ts first) before each insert;
//! * the default-args snapshot persisted at <repo>/config/
//!   installer_status_snapshot.json — REPO-relative (Path(__file__)-parent
//!   'config'), raw `json.dumps` defaults, `{'key': first 7, 'data': ...}`,
//!   tmp+rename (Python's `with_suffix('.tmp')` names it
//!   `installer_status.tmp` — reproduced byte-for-byte, and yes the backend
//!   writes the same path: both writers produce valid seeds and renames are
//!   atomic, last writer wins, no torn file possible);
//! * on startup that file seeds the cache EXPIRED (ts 0.0) so a cold shell
//!   answers the icons instantly and refreshes in the background.
//!
//! Arms Python cannot have: the backend unreachable still answers probes
//! with `jobs: []` (the route dies with its process there — an improvement,
//! documented in PORTING.md). Windows relays the WHOLE route (no sweep
//! parity there, same rule as the updater), so `windows_kinds` stays
//! Python-only.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::hash::{Hash, Hasher};
use std::path::PathBuf;
use std::sync::{Mutex, OnceLock};

use axum::body::Body;
use axum::extract::{ConnectInfo, Query, Request, State};
use axum::http::{Method, StatusCode};
use axum::response::{IntoResponse, Response};
use serde_json::{json, Map, Value};
use std::net::SocketAddr;

use crate::config_read;
use crate::flask_json::ApiResponse;
use crate::inst_probe;
use crate::live_ctx;
use crate::proxy::Proxy;

const TTL: f64 = 30.0;
const CACHE_MAX: usize = 6;

#[derive(Clone, Debug)]
pub(crate) struct StatusKey {
    args: [String; 7],
    njobs: usize,
    max_finished: String,
}

impl PartialEq for StatusKey {
    fn eq(&self, other: &Self) -> bool {
        self.args == other.args && self.njobs == other.njobs && self.max_finished == other.max_finished
    }
}
impl Eq for StatusKey {}
impl Hash for StatusKey {
    fn hash<H: Hasher>(&self, h: &mut H) {
        self.args.hash(h);
        self.njobs.hash(h);
        self.max_finished.hash(h);
    }
}

#[derive(Default)]
struct StatusCache {
    map: HashMap<StatusKey, (f64, Value)>,
    refreshing: HashSet<StatusKey>,
}

fn cache() -> &'static Mutex<StatusCache> {
    static C: OnceLock<Mutex<StatusCache>> = OnceLock::new();
    C.get_or_init(|| {
        let mut c = StatusCache::default();
        // _installer_snapshot_load: seed the persisted default snapshot EXPIRED
        // (Python seeds with ts 0.0, so the first request serves it and
        // triggers the background refresh).
        if let Some((k, v)) = load_snapshot() {
            c.map.insert(k, (0.0, v));
        }
        Mutex::new(c)
    })
}

fn now_secs() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn expanduser(p: &str) -> String {
    inst_probe::expanduser(p)
}

/// The route's arg defaults: `request.args.get(x) or <default>` — an empty
/// query value falls to the default (falsy in Python), and only the DEFAULT
/// is expanduser'd; a provided value stays raw.
fn pick_args(q: &BTreeMap<String, String>) -> [String; 7] {
    let get = |k: &str| q.get(k).filter(|s| !s.is_empty()).cloned();
    [
        get("venv").unwrap_or_else(|| expanduser("~/vllm-venv")),
        get("comfy_dir").unwrap_or_else(|| expanduser("~/ComfyUI-plain")),
        get("tools_venv").unwrap_or_else(|| expanduser("~/vllm-venv")),
        get("vcc_profile").unwrap_or_default(),
        get("ov_profile").unwrap_or_default(),
        "~/guidellm-venv".to_string(),
        "~/.eval-venv".to_string(),
    ]
}

fn jobs_meta(jobs: &[Value]) -> (usize, String, bool) {
    let max_finished = jobs
        .iter()
        .map(|j| match j.get("finished_at") {
            Some(Value::String(s)) => s.as_str(),
            _ => "",
        })
        .max()
        .unwrap_or("")
        .to_string();
    let has_running = jobs
        .iter()
        .any(|j| j.get("status").and_then(Value::as_str) == Some("running"));
    (jobs.len(), max_finished, has_running)
}

fn make_key(args: &[String; 7], jobs: &[Value]) -> StatusKey {
    let (njobs, max_finished, _) = jobs_meta(jobs);
    StatusKey {
        args: args.clone(),
        njobs,
        max_finished,
    }
}

/// `_installer_snapshot_is_default`: only the default-args snapshot
/// persists — a custom-dropdown snapshot must never become the boot seed.
fn is_default(key: &StatusKey) -> bool {
    let dv = expanduser("~/vllm-venv");
    let dc = expanduser("~/ComfyUI-plain");
    key.args[0] == dv && key.args[1] == dc && key.args[2] == dv && key.args[3] == "" && key.args[4] == ""
}

/// `<repo>/config/installer_status_snapshot.json`. REPO tree, not CONFIG_DIR
/// (Python: `Path(__file__).parent / 'config'`); no repo dir => no snapshot
/// (the cache just starts cold, like a Python backend with no file).
fn snapshot_file() -> Option<PathBuf> {
    config_read::paths()
        .repo_dir
        .as_ref()
        .map(|r| r.join("config").join("installer_status_snapshot.json"))
}

fn save_snapshot(key: &StatusKey, data: &Value) {
    let Some(f) = snapshot_file() else { return };
    let Some(dir) = f.parent() else { return };
    let _ = std::fs::create_dir_all(dir);
    let mut payload = Map::new(); // key order = Python's dict insertion order
    payload.insert(
        "key".into(),
        Value::Array(key.args.iter().map(|s| Value::String(s.clone())).collect()),
    );
    payload.insert("data".into(), data.clone());
    let tmp = f.with_extension("tmp"); // with_suffix('.tmp') in Python
    let text = crate::config_write::py_dump_flat(&Value::Object(payload));
    if std::fs::write(&tmp, text.as_bytes()).is_ok() {
        let _ = std::fs::rename(&tmp, &f); // os.replace
    }
}

fn load_snapshot() -> Option<(StatusKey, Value)> {
    let f = snapshot_file()?;
    let raw: Value = serde_json::from_slice(&std::fs::read(f).ok()?).ok()?;
    let data = raw.get("data")?.as_object()?.clone();
    let arr = raw.get("key")?.as_array()?;
    if arr.len() != 7 {
        return None;
    }
    let args: Option<[String; 7]> = arr
        .iter()
        .map(|v| v.as_str().map(str::to_string))
        .collect::<Option<Vec<_>>>()
        .and_then(|v| v.try_into().ok());
    Some((
        StatusKey {
            args: args?,
            njobs: 0,
            max_finished: String::new(),
        },
        Value::Object(data),
    ))
}

fn store_locked(c: &mut StatusCache, key: &StatusKey, now: f64, data: &Value) -> bool {
    // Python prunes BEFORE inserting: oldest ts first down to CACHE_MAX.
    if c.map.len() >= CACHE_MAX {
        let mut by_ts: Vec<(f64, StatusKey)> = c.map.iter().map(|(k, (t, _))| (*t, k.clone())).collect();
        by_ts.sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(std::cmp::Ordering::Equal));
        for (_, k) in by_ts.into_iter().take(c.map.len() - CACHE_MAX + 1) {
            c.map.remove(&k);
        }
    }
    c.map.insert(key.clone(), (now, data.clone()));
    is_default(key)
}

async fn run_sweep(args: &[String; 7], key: &StatusKey) -> Value {
    let a = args.clone();
    match tokio::task::spawn_blocking(move || {
        inst_probe::installer_status_snapshot(&a[0], &a[1], &a[2], &a[3], &a[4], &a[5], &a[6])
    })
    .await
    {
        Ok(data) => {
            let snap = {
                let mut c = cache().lock().unwrap();
                store_locked(&mut c, key, now_secs(), &data)
            };
            if snap {
                save_snapshot(key, &data);
            }
            data
        }
        // Python lets the exception 500 the route; there is no local
        // exception here — say so in the body rather than invent probes.
        Err(_) => json!({"error": "probe sweep failed"}),
    }
}

/// app.py's `_INSTALLER_STATUS_CACHE.clear()` (19147, 19275): the two uninstall
/// routes drop the whole map so the installed badges move without a reload.
/// The persisted snapshot file is NOT touched — Python's dict clear doesn't
/// reach it either, and the next request re-sweeps because the map is empty.
/// (A shell-answered uninstall can't clear the *backend's* copy of this cache;
/// see docs/parity-notes for the up-to-30 s window that leaves.)
/// Callers live in media_docker.rs, which is `#![cfg(unix)]`, so on Windows this
/// is unreached code — the usual allow, not a bug.
#[cfg_attr(windows, allow(dead_code))]
pub(crate) fn clear_status_cache() {
    let mut c = cache().lock().unwrap();
    c.map.clear();
    c.refreshing.clear();
}

fn start_refresh(key: StatusKey, args: [String; 7]) {
    {
        let mut c = cache().lock().unwrap();
        if !c.refreshing.insert(key.clone()) {
            return; // Python's _INSTALLER_REFRESHING single-flight
        }
    }
    std::thread::spawn(move || {
        let swept = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            inst_probe::installer_status_snapshot(&args[0], &args[1], &args[2], &args[3], &args[4], &args[5], &args[6])
        }));
        let mut c = cache().lock().unwrap();
        c.refreshing.remove(&key); // Python removes in finally
        match swept {
            Ok(data) => {
                let snap = store_locked(&mut c, &key, now_secs(), &data);
                drop(c);
                if snap {
                    save_snapshot(&key, &data);
                }
            }
            Err(_) => eprintln!("background installer refresh failed"),
        }
    });
}

pub(crate) async fn fetch_jobs(proxy: &Proxy) -> Vec<Value> {
    // Phase P.3: once MANAGER_JOBS_OWNER=shell the jobs ARE this process, and
    // reading them from the relay would hand the cards Python's (empty) ledger
    // next to jobs the shell is actually running.
    #[cfg(unix)]
    if crate::installer_jobs::activated() {
        // Merged, not just local: Python keeps its own job families (model
        // downloads, benchmarks, update-all) and the cards read ONE list here.
        return crate::installer_jobs::merged_jobs(proxy).await;
    }
    match proxy.relay("/api/installer/jobs", Method::GET, vec![], None).await {
        Ok((StatusCode::OK, bytes, _)) => {
            match serde_json::from_slice::<Value>(&bytes) {
                Ok(v) => v.get("jobs").and_then(Value::as_array).cloned().unwrap_or_default(),
                Err(_) => Vec::new(),
            }
        }
        _ => Vec::new(), // backend down: probes answer with jobs: [] (arm Python cannot serve)
    }
}

async fn answer(args: [String; 7], jobs: Vec<Value>) -> Value {
    let key = make_key(&args, &jobs);
    let (_, _, has_running) = jobs_meta(&jobs);
    let hit = cache().lock().unwrap().map.get(&key).cloned();
    let now = now_secs();
    let mut stale = false;
    let mut base = match hit {
        Some((ts, v)) if !has_running && now - ts < TTL => v,
        Some((_, v)) if !has_running => {
            stale = true;
            v
        }
        _ => run_sweep(&args, &key).await,
    };
    if stale {
        start_refresh(key, args);
    }
    if !base.is_object() {
        base = Value::Object(Map::new());
    }
    base["jobs"] = Value::Array(jobs); // data['jobs'] = jobs — never cached
    base
}

pub async fn handle(
    Query(q): Query<BTreeMap<String, String>>,
    State(proxy): State<Proxy>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    req: Request,
) -> Response {
    // The sweep is host observation for THIS machine's shape (subprocess
    // CLIs, POSIX paths). A Windows box has no MANAGER_REPO_DIR arm and no
    // parity to win there: let the relay answer, same rule as the updater.
    if !live_ctx::machine_probeable() {
        let (parts, _) = req.into_parts();
        return proxy
            .forward(axum::http::Request::from_parts(parts, Body::empty()), peer)
            .await;
    }
    let args = pick_args(&q);
    let jobs = fetch_jobs(&proxy).await;
    let data = answer(args, jobs).await;
    crate::wall::serve_local_gated(Some(ApiResponse(data).into_response()), proxy, req).await
}

#[cfg(test)]
mod tests {
    use super::*;

    fn key(venv: &str, njobs: usize, fin: &str) -> StatusKey {
        StatusKey {
            args: [
                venv.into(),
                "~/ComfyUI-plain".into(),
                venv.into(),
                String::new(),
                String::new(),
                "~/guidellm-venv".into(),
                "~/.eval-venv".into(),
            ],
            njobs,
            max_finished: fin.into(),
        }
    }

    #[test]
    fn jobs_meta_max_and_running() {
        let jobs = vec![
            json!({"id": "a", "status": "done", "finished_at": "2026-12-30T10:00:00"}),
            json!({"id": "b", "status": "running"}),
            json!({"id": "c", "status": "done", "finished_at": "2026-12-30T09:00:00"}),
        ];
        let (n, max, running) = jobs_meta(&jobs);
        assert_eq!((n, max.as_str(), running), (3, "2026-12-30T10:00:00", true));
        // missing/null finished_at behaves as '' (Python's `or ''`)
        let (n2, max2, r2) = jobs_meta(&[json!({"status": "done", "finished_at": null})]);
        assert_eq!((n2, max2.as_str(), r2), (1, "", false));
    }

    #[test]
    fn cache_prunes_oldest_to_six() {
        let mut c = StatusCache::default();
        for i in 0..8 {
            let k = key(&format!("/v{i}"), 0, "");
            c.map.insert(k, (i as f64, json!({"i": i})));
        }
        let fresh = key("/x", 0, "");
        store_locked(&mut c, &fresh, 100.0, &json!({"i": 8}));
        assert_eq!(c.map.len(), CACHE_MAX);
        assert!(c.map.contains_key(&fresh));
        // the two oldest (/v0, /v1) are gone; the newest kept ones remain
        assert!(!c.map.contains_key(&key("/v0", 0, "")));
        assert!(!c.map.contains_key(&key("/v1", 0, "")));
        assert!(c.map.contains_key(&key("/v6", 0, "")));
        assert!(c.map.contains_key(&key("/v7", 0, "")));
    }

    #[test]
    fn only_the_default_key_persists() {
        let dv = expanduser("~/vllm-venv");
        let dc = expanduser("~/ComfyUI-plain");
        let mut k = key(&dv, 0, "");
        k.args[1] = dc.clone();
        assert!(is_default(&k));
        let mut custom = k.clone();
        custom.args[0] = format!("{dv}-alt");
        assert!(!is_default(&custom));
        let mut vcc = k.clone();
        vcc.args[3] = "prof".into();
        assert!(!is_default(&vcc));
    }

    #[test]
    fn snapshot_round_trip_matches_py_dump_shape() {
        let _g = crate::test_env::env_lock();
        let _e = crate::test_env::EnvRestore::new(&["MANAGER_REPO_DIR"]);
        let dir = std::env::temp_dir().join(format!(
            "inst_status_snap_{}",
            std::process::id()
        ));
        std::fs::create_dir_all(dir.join("config")).unwrap();
        std::env::set_var("MANAGER_REPO_DIR", &dir);
        // paths() is a OnceLock — only pin the snapshot file directly here.
        let f = dir.join("config").join("installer_status_snapshot.json");
        let k = key(&expanduser("~/vllm-venv"), 0, "");
        let data = json!({"system": {"gpu_vendor": "amd"}, "name": "é"});
        let mut payload = Map::new();
        payload.insert(
            "key".into(),
            Value::Array(k.args.iter().map(|s| Value::String(s.clone())).collect()),
        );
        payload.insert("data".into(), data.clone());
        let text = crate::config_write::py_dump_flat(&Value::Object(payload));
        std::fs::write(&f, text.as_bytes()).unwrap();
        // json.dumps defaults: ', ' and ': ' separators, ensure_ascii (é
        // escaped), no trailing newline.
        assert!(text.starts_with("{\"key\": [\"") && text.contains(", \"data\": {\"system\""));
        assert!(text.contains("\\u00e9"));
        assert!(!text.ends_with('\n'));
        let raw: Value = serde_json::from_slice(&std::fs::read(&f).unwrap()).unwrap();
        assert_eq!(raw["key"].as_array().unwrap().len(), 7);
        let _ = std::fs::remove_dir_all(&dir);
    }
}
