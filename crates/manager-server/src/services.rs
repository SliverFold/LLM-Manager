//! Phase D.8 — `GET /api/services`, the dashboard poll, assembled by the shell.
//!
//! The route is still relay-first: the Python backend answers it whenever it is
//! there, because it owns the same data plus the supervisor state. This module
//! is the fallback for the desktop case (no backend running): it reads the same
//! `config/services.json` and runs the same probes Flask runs, so the page shows
//! live cards instead of an offline error.
//!
//! Mirrored from app.py: `get_services` (1596), `check_service_status` (1221),
//! `_check_service_status_uncached` (1157), `_port_health` (806),
//! `_engine_model_count` (817), `_docker_state` (500), `_rocm_pid_vram` (964),
//! `_gpu_mem_mb_for_pid` (1001), `_shim_enabled_for` (1781); the strata phase
//! line is `prepare_phase` in loaders/strata.py (395) and the Windows LM Studio
//! branch is `loaded_instances` in loaders/lmstudio_windows.py (35).
//!
//! Two honest gaps, both documented rather than faked:
//!   * `watchdog` is always null. The supervisor table lives in the backend's
//!     process — with no backend there is no supervisor, so null is the true
//!     answer, not a stub.
//!   * A card with no `name` makes Flask raise a KeyError out of `get_services`
//!     (a 500). The shell cannot reproduce that HTML, so it declines to answer
//!     at all and the request falls back to the proxy's own error.

use crate::config_read;
use crate::flask_json::ApiResponse;
use crate::live_ctx::LiveCtx;
use crate::procs;
use crate::proxy::Proxy;
use axum::extract::{ConnectInfo, State};
use axum::extract::Request;
use axum::http::header;
use axum::response::{IntoResponse, Response};
use serde_json::{json, Map, Value};
use std::collections::HashMap;
use std::net::SocketAddr;
use std::path::PathBuf;
use std::process::Stdio;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

/// app.py:1217 `_SERVICE_STATUS_TTL = 1.0`.
const STATUS_TTL: Duration = Duration::from_secs(1);
/// app.py:496 `_docker_state(name, ttl=2.0)` — result cache TTL.
const DOCKER_TTL: Duration = Duration::from_secs(2);
/// app.py:814 `_MODEL_COUNT_TTL = 4.0`.
const MODEL_COUNT_TTL: Duration = Duration::from_secs(4);
/// app.py:960 `_GPU_PIDS_TTL = 10.0`.
const GPU_PIDS_TTL: Duration = Duration::from_secs(10);
/// The `docker ps`/`docker inspect` call cap: app.py `_docker_state` runs
/// both subprocesses with timeout=10. (An older app.py had a 3 s
/// _DOCKER_CMD_TTL here; the current code gives the daemon 10 s to answer
/// before a container counts as unreadable — shorter desyncs 'stopped'.)
const DOCKER_CMD_TTL: Duration = Duration::from_secs(10);
/// app.py:812 `_PORT_HEALTH_TIMEOUT = 2.0`.
const PORT_HEALTH_TIMEOUT: Duration = Duration::from_millis(2000);
/// app.py:815 `_MODEL_COUNT_TIMEOUT = 2.0`.
const MODEL_COUNT_TIMEOUT: Duration = Duration::from_millis(2000);
/// loaders/strata.py:507,512 — a phase line older than this says nothing about
/// the present. Tuning passes are long (up to 30 min of silence is normal).
const PHASE_FRESH_S: f64 = 300.0;
const PHASE_TUNE_FRESH_S: f64 = 1800.0;
/// loaders/strata.py:484 `_PHASE_PATTERNS` — (kind, regex), first match wins per
/// line. Group 1/2 carry the GB pair, the seconds wait, or the minutes worked.
const PHASE_PATTERNS: &[(&str, &str)] = &[
    ("verifying", r"(?:The model files are on this computer; checking them|Checking that the model files are complete[^:]*): (\d+(?:\.\d+)?) of (\d+(?:\.\d+)?) GB"),
    ("files", r"(?:Getting|Downloading) the model files: (\d+(?:\.\d+)?) of (\d+(?:\.\d+)?) GB"),
    ("extra", r"Downloading the (?:picture reader|draft layer)[^:]*?: (\d+(?:\.\d+)?) of (\d+(?:\.\d+)?) GB"),
    ("net", r"Waiting for \S+ to answer \((\d+) s so far\)"),
    ("tuning", r"(?:Tuning for the best speed|Measuring your current settings|Trying settings that need no restart|Trying: )"),
    ("preparing", r"Preparing (?:the draft layer|the model data)[^(]*\(still working, (\d+) min so far\)"),
];

/// `str.splitlines()` boundaries — Python splits on more than `\n`, and a log
/// with a form feed in a progress bar would otherwise become one long line.
fn splitlines_py(text: &str) -> Vec<&str> {
    let mut out = Vec::new();
    let mut start = 0usize;
    let mut iter = text.char_indices().peekable();
    while let Some((i, c)) = iter.next() {
        if i < start {
            continue;
        }
        let is_break = matches!(c,
            '\n' | '\r' | '\u{b}' | '\u{c}' | '\u{1c}' | '\u{1d}' | '\u{1e}'
            | '\u{85}' | '\u{2028}' | '\u{2029}');
        if !is_break {
            continue;
        }
        // \r\n is ONE break, not two empty lines.
        if c == '\r' && iter.peek().map(|&(_, n)| n) == Some('\n') {
            iter.next();
        }
        out.push(&text[start..i]);
        start = iter.peek().map(|&(j, _)| j).unwrap_or(text.len());
    }
    if start < text.len() {
        out.push(&text[start..]);
    }
    out
}

/// loaders/lmstudio_windows.py:16 `PORT = 45987`.
const LMSTUDIO_WINDOWS_PORT: u16 = 45987;

fn is_truthy(v: Option<&Value>) -> bool {
    matches!(v, Some(x) if match x {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
    })
}

/// Python's `int(x)` on a JSON value that may have arrived as a string.
fn as_u64(v: Option<&Value>) -> Option<u64> {
    match v? {
        Value::Number(n) => n.as_u64().or_else(|| n.as_i64().map(|i| i as u64)),
        Value::String(s) => s.trim().parse::<u64>().ok(),
        _ => None,
    }
}

/// The port Flask puts in a URL: `default_params.get('port', service.get('port',
/// 8000))` in `get_services`, and the reversed pair in `_check_service_status_
/// uncached`. Both orders exist in the Python; keeping them separate is what
/// makes a card that sets only one of them answer identically.
fn port_for_card(svc: &Value) -> Value {
    if let Some(p) = svc.get("default_params").and_then(|d| d.get("port")) {
        return p.clone();
    }
    if let Some(p) = svc.get("port") {
        return p.clone();
    }
    json!(8000)
}

fn port_for_status(svc: &Value) -> Value {
    if let Some(p) = svc.get("port") {
        return p.clone();
    }
    if let Some(p) = svc.get("default_params").and_then(|d| d.get("port")) {
        return p.clone();
    }
    json!(8000)
}

fn port_num(v: &Value) -> Option<u16> {
    as_u64(Some(v)).and_then(|p| u16::try_from(p).ok())
}

fn str_field<'a>(svc: &'a Value, key: &str) -> Option<&'a str> {
    svc.get(key).and_then(Value::as_str)
}

pub struct ServicesProbe {
    live: LiveCtx,
    /// app.py:1216 `_SERVICE_STATUS_CACHE`.
    status_cache: Mutex<HashMap<String, (Value, Instant)>>,
    /// app.py:497 `_DOCKER_STATE`.
    docker_cache: Mutex<HashMap<String, (bool, u32, Instant)>>,
    /// app.py:816 `_MODEL_COUNT_CACHE`.
    model_counts: Mutex<HashMap<u16, (Option<u64>, Instant)>>,
    /// app.py:961 `_GPU_PIDS_CACHE = {'ts': 0.0, 'map': None}` — the map itself
    /// may be None (the probe failed), which is cached too.
    gpu_pids: Mutex<(Option<HashMap<u64, u64>>, f64)>,
    /// app.py:1075 `_NVIDIA_SMI_ABSENT`.
    nvidia_absent: AtomicBool,
    /// How long a status verdict stays fresh. `Shell::status_ttl`: a parity run
    /// against the live Flask is a race at one-second caches, so it takes a
    /// larger window there (0 s would mean no caching at all).
    status_ttl: Duration,
    http: reqwest::Client,
}

impl Default for ServicesProbe {
    fn default() -> Self {
        Self::new()
    }
}

impl ServicesProbe {
    pub fn new() -> Self {
        Self {
            live: LiveCtx::new(),
            status_cache: Mutex::new(HashMap::new()),
            docker_cache: Mutex::new(HashMap::new()),
            model_counts: Mutex::new(HashMap::new()),
            gpu_pids: Mutex::new((None, 0.0)),
            nvidia_absent: AtomicBool::new(false),
            status_ttl: STATUS_TTL,
            http: reqwest::Client::builder()
                .timeout(PORT_HEALTH_TIMEOUT)
                .build()
                .unwrap_or_default(),
        }
    }


    /// app.py:1221 `check_service_status` — the 1 s cache in front of the probe.
    pub async fn status(&self, key: &str, svc: &Value) -> Value {
        if let Some(hit) = self.status_cache.lock().unwrap().get(key) {
            if hit.1.elapsed() < self.status_ttl {
                return hit.0.clone();
            }
        }
        let fresh = self.status_uncached(key, svc).await;
        self.status_cache
            .lock()
            .unwrap()
            .insert(key.to_string(), (fresh.clone(), Instant::now()));
        fresh
    }

    /// app.py:1157 `_check_service_status_uncached`.
    async fn status_uncached(&self, key: &str, svc: &Value) -> Value {
        // The Windows LM Studio branch, and only there: `pc.IS_WINDOWS and
        // svc.get('loader') == 'lmstudio'`. The function itself is testable on
        // any OS; the call site is what Windows gates.
        if cfg!(windows) && str_field(svc, "loader") == Some("lmstudio") {
            let api_key = svc
                .get("api_key")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            return self
                .lmstudio_status(&format!("lm-manager-{key}"), LMSTUDIO_WINDOWS_PORT, &api_key)
                .await;
        }

        if let Some(name) = str_field(svc, "container_name") {
            let (running, pid) = self.docker_state(name).await;
            if !running {
                return json!({"status": "stopped"});
            }
            if pid == 0 {
                // No pid to attach to: the port is the only evidence, and on
                // Linux the container's engine is not local, so False.
                return json!({
                    "status": "running",
                    "port_accessible": if cfg!(windows) {
                        self.port_health(&port_for_status(svc)).await
                    } else {
                        false
                    },
                });
            }
            // psutil opens a fresh Process per call here, so cpu_percent is the
            // "since process start" first-call figure — which is what the loader
            // returns when it has no earlier window for this pid.
            return match procs::cpu_percent(pid) {
                Some(cpu) => match procs::proc_stat(pid) {
                    Some(st) => self.running_card(svc, pid, cpu, &st).await,
                    None => json!({"status": "stopped"}),
                },
                None => json!({"status": "stopped"}),
            };
        }

        let pattern = match str_field(svc, "process_pattern") {
            Some(p) => p.to_string(),
            None => {
                // KeyError, caught by check_service_status into the error shape.
                return json!({"status": "error", "message": "'process_pattern'"});
            }
        };
        let pid = match procs::find_pid(&pattern) {
            Some(p) => p,
            None => {
                return json!({"status": "stopped"});
            }
        };
        // proc.cpu_percent() then proc.memory_info() — either one raising
        // NoSuchProcess ends as 'stopped'.
        match procs::cpu_percent(pid) {
            None => {
                json!({"status": "stopped"})
            }
            Some(cpu) => match procs::proc_stat(pid) {
                Some(st) => self.running_card(svc, pid, cpu, &st).await,
                None => json!({"status": "stopped"}),
            },
        }
    }

    /// The running-card dict, identical in the container and process paths.
    async fn running_card(&self, svc: &Value, pid: u32, cpu: f64, st: &procs::ProcStat) -> Value {
        let port_v = port_for_status(svc);
        let port_accessible = self.port_health(&port_v).await;
        let api_key = svc
            .get("api_key")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let served = if port_accessible {
            self.engine_model_count(&port_v, &api_key).await
        } else {
            None
        };
        let model_loaded = match served {
            Some(n) => json!(n > 0),
            None => Value::Null,
        };
        let gpu_mb = self.gpu_mem_mb_for_pid(pid).await;
        let up_s = procs::uptime_seconds(st.start_epoch);
        let up_st = procs::uptime_string(st.start_epoch);
        json!({
            "status": "running",
            "pid": pid,
            "cpu_percent": cpu,
            // memory_info().rss / 1024 / 1024 — a float, same value.
            "memory_mb": (st.rss_bytes as f64) / 1024.0 / 1024.0,
            "port_accessible": port_accessible,
            "models_served": served.map(Value::from).unwrap_or(Value::Null),
            "model_loaded": model_loaded,
            "gpu_memory_mb": gpu_mb.map(Value::from).unwrap_or(Value::Null),
            "uptime": up_st,
            "uptime_seconds": up_s,
        })
    }

    /// loaders/lmstudio_windows.py:20-33: the server's health, then whether this
    /// card's serverless instance is in `/api/v1/models`.
    async fn lmstudio_status(&self, instance: &str, port: u16, api_key: &str) -> Value {
        let port_ok = {
            let alive = self.live.port_listening(port, Duration::from_secs(3)).await;
            alive
                && self
                    .responds(&format!("http://localhost:{port}/health"), PORT_HEALTH_TIMEOUT, None)
                    .await
        };
        let loaded = self.loaded_instances(port, api_key).await;
        let running = match &loaded {
            Some(ids) => ids.iter().any(|i| i == instance),
            None => port_ok,
        };
        if running {
            return json!({
                "status": "running",
                "pid": 0,
                "cpu_percent": 0.0,
                "memory_mb": 0.0,
                "port_accessible": port_ok,
                "models_served": Value::Null,
                "model_loaded": Value::Null,
                "gpu_memory_mb": Value::Null,
                "uptime": "-",
                "uptime_seconds": 0,
            });
        }
        json!({"status": "stopped"})
    }

    /// loaders/lmstudio_windows.py:35 `loaded_instances`.
    async fn loaded_instances(&self, port: u16, api_key: &str) -> Option<Vec<String>> {
        let url = format!("http://127.0.0.1:{port}/api/v1/models");
        let auth = auth_header(api_key);
        let data = self.get_json(&url, Duration::from_millis(1000), auth.as_deref()).await?;
        let models = data.get("models")?.as_array()?;
        let mut ids = Vec::new();
        for model in models {
            let inst = model.get("loaded_instances").and_then(Value::as_array)?;
            for instance in inst {
                // Python reads instance['id'] -> KeyError -> None for the whole
                // call. Same outcome here.
                let id = instance.get("id").and_then(Value::as_str)?;
                ids.push(id.to_string());
            }
        }
        Some(ids)
    }

    /// app.py:1596 `get_services`: one card per entry of services.json. Returns
    /// None when the answer could not be made faithful (a card Flask would
    /// crash on, or unreadable config) so the caller keeps the proxy's error.
    pub async fn payload(&self, services: &Value) -> Option<Value> {
        let cards = services.as_object()?;
        let mut out = Map::new();
        for (key, svc) in cards {
            if !svc.is_object() {
                return None;
            }
            let name = svc.get("name")?.clone();
            let status = self.status(key, svc).await;
            let default_params = svc
                .get("default_params")
                .cloned()
                .unwrap_or_else(|| json!({}));
            let loader = svc.get("loader").cloned().unwrap_or(Value::Null);
            let port = port_for_card(svc);

            let mut card = Map::new();
            card.insert("name".into(), name);
            card.insert("port".into(), port.clone());
            card.insert(
                "gpus".into(),
                default_params
                    .get("gpus")
                    .cloned()
                    .or_else(|| svc.get("gpus").cloned())
                    .unwrap_or_else(|| json!([])),
            );
            card.insert("default_params".into(), default_params.clone());
            card.insert("loader".into(), loader.clone());
            // pc.IS_WINDOWS and loader == 'lmstudio'
            card.insert(
                "gpu_managed_by_lmstudio".into(),
                json!(cfg!(windows) && loader.as_str() == Some("lmstudio")),
            );
            card.insert("metrics_shim".into(), json!(self.shim_enabled(svc, &loader)));
            // service.get('chat_harness') or 'hermes'
            card.insert(
                "chat_harness".into(),
                match is_truthy(svc.get("chat_harness")) {
                    true => svc["chat_harness"].clone(),
                    false => json!("hermes"),
                },
            );
            card.insert("model".into(), svc.get("model").cloned().unwrap_or(Value::Null));
            // service.get('full_name') or service.get('model')
            card.insert(
                "full_name".into(),
                match is_truthy(svc.get("full_name")) {
                    true => svc["full_name"].clone(),
                    false => svc.get("model").cloned().unwrap_or(Value::Null),
                },
            );
            let context = match port_num(&port) {
                // A port that is not a number is not probeable; Python's f-string
                // URL would fail the same way and live_context swallows it.
                Some(p) => self
                    .live
                    .context(key, p, &default_params)
                    .await
                    .map(Value::from)
                    .unwrap_or(Value::Null),
                None => Value::Null,
            };
            card.insert("context".into(), context);
            // F.2: under MANAGER_WATCHDOG_OWNER=shell the supervisor table
            // lives HERE, so the payload carries our own view; otherwise
            // `view` finds no map and this stays null (the backend's own
            // view is what the relay answers with).
            card.insert(
                "watchdog".into(),
                crate::watchdog::view(key, svc).unwrap_or(Value::Null),
            );
            for (k, v) in status.as_object()? {
                card.insert(k.clone(), v.clone());
            }
            if status.get("status").and_then(Value::as_str) == Some("running")
                && (svc.get("loader").and_then(Value::as_str).unwrap_or("")) == "strata"
            {
                let log_file = svc.get("log_file").and_then(Value::as_str);
                match self.prepare_phase(log_file, &port).await {
                    Ok(Some(phase)) => {
                        card.insert("phase".into(), phase);
                    }
                    Ok(None) => {}
                    // A strata card with no log_file is a TypeError in Flask
                    // (a 500 on the whole route). Refuse to answer instead.
                    Err(()) => return None,
                }
            }
            out.insert(key.clone(), Value::Object(card));
        }
        Some(Value::Object(out))
    }

    /// app.py:1781 `_shim_enabled_for`.
    fn shim_enabled(&self, svc: &Value, loader: &Value) -> bool {
        match svc.get("metrics_shim") {
            None => matches!(loader.as_str(), Some("lmstudio") | Some("ollama")),
            Some(v) => is_truthy(Some(v)),
        }
    }

    /// app.py:806 `_port_health`: gate on the listener table, then one GET that
    /// counts as alive on *any* HTTP status (a 401 engine is still an engine).
    pub(crate) async fn port_health(&self, port_v: &Value) -> bool {
        let port = match port_num(port_v) {
            Some(p) => p,
            None => return false,
        };
        if !self.live.port_listening(port, Duration::from_secs(3)).await {
            return false;
        }
        self.responds(
            &format!("http://localhost:{port}/health"),
            PORT_HEALTH_TIMEOUT,
            None,
        )
        .await
    }

    async fn responds(&self, url: &str, limit: Duration, auth: Option<&str>) -> bool {
        let mut req = self.http.get(url);
        if let Some(a) = auth {
            req = req.header(header::AUTHORIZATION, a);
        }
        match tokio::time::timeout(limit, req.send()).await {
            Ok(Ok(_)) => true,
            // A status code is not a failure: urllib raises HTTPError for 4xx/5xx
            // and _port_health still reports the port as alive.
            Ok(Err(e)) => !e.is_connect() && !e.is_timeout(),
            Err(_) => false,
        }
    }

    /// app.py:817 `_engine_model_count`: 4 s cache per port, None on any failure.
    async fn engine_model_count(&self, port_v: &Value, api_key: &str) -> Option<u64> {
        let port = port_num(port_v)?;
        if let Some(hit) = self.model_counts.lock().unwrap().get(&port) {
            if hit.1.elapsed() < MODEL_COUNT_TTL {
                return hit.0;
            }
        }
        let auth = auth_header(api_key);
        let url = format!("http://127.0.0.1:{port}/v1/models");
        let count = match tokio::time::timeout(
            MODEL_COUNT_TIMEOUT,
            self.get_json(&url, MODEL_COUNT_TIMEOUT, auth.as_deref()),
        )
        .await
        {
            Ok(Some(data)) => match data.get("data").and_then(Value::as_array) {
                Some(items) => Some(items.len() as u64),
                None => Some(0),
            },
            _ => None,
        };
        self.model_counts
            .lock()
            .unwrap()
            .insert(port, (count, Instant::now()));
        count
    }

    async fn get_json(&self, url: &str, limit: Duration, auth: Option<&str>) -> Option<Value> {
        let mut req = self.http.get(url);
        if let Some(a) = auth {
            req = req.header(header::AUTHORIZATION, a);
        }
        let resp = tokio::time::timeout(limit, req.send()).await.ok()?.ok()?;
        let bytes = tokio::time::timeout(limit, resp.bytes()).await.ok()?.ok()?;
        serde_json::from_slice(&bytes).ok()
    }

    /// app.py:500 `_docker_state`: is the container up, and what is its pid.
    async fn docker_state(&self, name: &str) -> (bool, u32) {
        if let Some(hit) = self.docker_cache.lock().unwrap().get(name) {
            if hit.2.elapsed() < DOCKER_TTL {
                return (hit.0, hit.1);
            }
        }
        let running = match self
            .docker_exec(&["ps", "--filter", &format!("name={name}"), "--format", "{{.State}}"])
            .await
        {
            Some((0, out)) => out.contains("running"),
            _ => false,
        };
        let mut pid = 0u32;
        if running {
            if let Some((0, out)) = self
                .docker_exec(&["inspect", name, "--format", "{{.State.Pid}}"])
                .await
            {
                pid = out.trim().parse::<u32>().unwrap_or(0);
            }
        }
        // A Windows docker container has no pid we can watch.
        if cfg!(windows) {
            pid = 0;
        }
        self.docker_cache
            .lock()
            .unwrap()
            .insert(name.to_string(), (running, pid, Instant::now()));
        (running, pid)
    }

    /// `docker <args>` with the 3 s cap the Python uses. None = the command
    /// could not run at all (docker missing) or ran past the cap.
    async fn docker_exec(&self, args: &[&str]) -> Option<(i32, String)> {
        run_captured("docker", args, DOCKER_CMD_TTL).await.ok()
    }

    /// loaders/strata.py:515 `prepare_phase(log_file, port)` — the phase a
    /// running Strata container is in before its port answers, from its own log
    /// tail. `log_file` is the card's own field and the port is the card's port
    /// (app.py:1629-1630), i.e. the same value the card shows.
    ///
    /// Returns None for "nothing honest to say" (already serving, log quiet, or
    /// the last line names no phase). A strata card with no `log_file` makes the
    /// Python raise TypeError inside the route, so this returns Err and the
    /// caller declines to answer rather than inventing a card.
    async fn prepare_phase(&self, log_file: Option<&str>, port_v: &Value) -> Result<Option<Value>, ()> {
        let path = match log_file {
            Some(l) if !l.is_empty() => PathBuf::from(l),
            _ => return Err(()),
        };
        let meta = match std::fs::metadata(&path) {
            Ok(m) => m,
            Err(_) => return Ok(None), // OSError -> None
        };
        let mtime = meta
            .modified()
            .ok()
            .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
            .map(|d| d.as_secs_f64())
            .unwrap_or(0.0);
        let age = now_secs() - mtime;
        // seek(max(0, size - 8192)) then read, decode(errors='replace')
        let size = meta.len();
        let all = match std::fs::read(&path) {
            Ok(b) => b,
            Err(_) => return Ok(None),
        };
        let start = size.saturating_sub(8192) as usize;
        let tail = String::from_utf8_lossy(&all[start.min(all.len())..]).into_owned();
        // "A TCP connect is NOT the test": docker binds the published port while
        // the engine is still loading, so only an HTTP answer ends a phase.
        if self.is_serving(port_v).await {
            return Ok(None);
        }
        for line in splitlines_py(&tail).into_iter().rev() {
            let line = line.trim();
            if line.is_empty() {
                continue;
            }
            for (kind, pattern) in PHASE_PATTERNS {
                let re = match regex::Regex::new(pattern) {
                    Ok(r) => r,
                    Err(_) => continue,
                };
                let m = match re.captures(line) {
                    Some(c) => c,
                    None => continue,
                };
                let fresh = if *kind == "tuning" {
                    PHASE_TUNE_FRESH_S
                } else {
                    PHASE_FRESH_S
                };
                if age > fresh {
                    return Ok(None);
                }
                let g = |i: usize| m.get(i).map(|x| x.as_str()).unwrap_or("");
                let mut out = Map::new();
                out.insert("kind".into(), json!(kind));
                if *kind == "net" {
                    out.insert("seconds".into(), json!(g(1).parse::<i64>().unwrap_or(0)));
                } else if *kind == "preparing" {
                    out.insert("minutes".into(), json!(g(1).parse::<i64>().unwrap_or(0)));
                } else if *kind != "tuning" {
                    out.insert("have_gb".into(), json!(g(1).parse::<f64>().unwrap_or(0.0)));
                    out.insert("total_gb".into(), json!(g(2).parse::<f64>().unwrap_or(0.0)));
                }
                return Ok(Some(Value::Object(out)));
            }
            // Only the LAST non-empty line counts: any other text means the
            // phase changed and the card says nothing.
            return Ok(None);
        }
        Ok(None)
    }

    /// loaders/strata.py:468 `_is_serving`: any HTTP status means a server is
    /// there; refused, reset or timeout means it is not serving yet.
    async fn is_serving(&self, port_v: &Value) -> bool {
        let port = match as_u64(Some(port_v)) {
            Some(p) => p,
            None => return false, // int(port) ValueError -> False
        };
        let url = format!("http://127.0.0.1:{port}/v1/models");
        let req = self
            .http
            .get(&url)
            .header(header::USER_AGENT, "vllm-model-manager");
        match tokio::time::timeout(Duration::from_millis(1500), req.send()).await {
            // reqwest only returns Ok for a received response, any status.
            Ok(Ok(r)) => (200..600).contains(&r.status().as_u16()),
            Ok(Err(e)) => !e.is_connect() && !e.is_timeout(),
            Err(_) => false,
        }
    }

    /// app.py:1001 `_gpu_mem_mb_for_pid`.
    async fn gpu_mem_mb_for_pid(&self, pid: u32) -> Option<f64> {
        if self.nvidia_absent.load(Ordering::Relaxed) {
            return None;
        }
        let map = self.gpu_pid_map().await;
        if let Some(map) = map {
            // 0 bytes for a pid rocm-smi does not list, and no nvidia-smi retry
            // (it would be the wrong tool on this box anyway).
            return Some((*map.get(&(pid as u64)).unwrap_or(&0) as f64) / 1024f64.powi(2));
        }
        if cfg!(windows) {
            self.nvidia_absent.store(true, Ordering::Relaxed);
            return None;
        }
        let out = match run_captured(
            "nvidia-smi",
            &["--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"],
            Duration::from_secs(5),
        )
        .await
        {
            Ok(o) => o,
            // FileNotFoundError: no nvidia-smi on a ROCm/CPU box. Latch it so a
            // dashboard poll does not respawn it every card forever.
            Err(RunError::NotFound) => {
                self.nvidia_absent.store(true, Ordering::Relaxed);
                return None;
            }
            Err(RunError::Failed) => return None,
        };
        if out.0 != 0 {
            return None;
        }
        for line in out.1.lines() {
            let parts: Vec<&str> = line.split(',').map(|p| p.trim()).collect();
            if parts.first().map(|s| s.to_string()) == Some(pid.to_string()) && parts.len() >= 2 {
                if let Ok(v) = parts[1].parse::<f64>() {
                    return Some(v);
                }
            }
        }
        None
    }

    /// app.py:964 `_rocm_pid_vram`: sum each pid's allocated bytes across GPUs.
    async fn gpu_pid_map(&self) -> Option<HashMap<u64, u64>> {
        let cached = {
            let guard = self.gpu_pids.lock().unwrap();
            if guard.1 > 0.0 && guard.0.is_some() {
                let age = now_secs() - guard.1;
                if age < GPU_PIDS_TTL.as_secs_f64() {
                    return guard.0.clone();
                }
            }
            if guard.1 > 0.0 && guard.0.is_none() && (now_secs() - guard.1) < GPU_PIDS_TTL.as_secs_f64()
            {
                return None;
            }
            None
        };
        if cached.is_some() {
            return cached;
        }
        let program = rocm_smi_path();
        let result = run_captured(&program, &["--showpids"], Duration::from_secs(5)).await;
        let mut map: Option<HashMap<u64, u64>> = None;
        match result {
            Ok((_, out)) => {
                let mut m = HashMap::new();
                for line in out.lines() {
                    let parts: Vec<&str> = line.split_whitespace().collect();
                    if parts.len() >= 4 && parts[0].chars().all(|c| c.is_ascii_digit()) && !parts[0].is_empty() {
                        if let Ok(pid) = parts[0].parse::<u64>() {
                            if let Ok(size) = parts[3].parse::<u64>() {
                                *m.entry(pid).or_insert(0) += size;
                            }
                        }
                    }
                }
                map = Some(m);
            }
            Err(_) => {
                // Probe failed: nvidia-smi gets the turn, and the failure itself
                // is cached so the next poll does not retry for 10 s.
            }
        }
        *self.gpu_pids.lock().unwrap() = (map.clone(), now_secs());
        map
    }
}

fn now_secs() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn auth_header(api_key: &str) -> Option<String> {
    if api_key.is_empty() {
        None
    } else {
        Some(format!("Bearer {api_key}"))
    }
}

/// app.py:590 `_rocm_smi()`: the SDK env first, then PATH, then the known
/// installs, then plain PATH at execution time.
fn rocm_smi_path() -> String {
    if let Ok(sdk) = std::env::var("ROCM_PATH") {
        let p = PathBuf::from(sdk).join("bin/rocm-smi");
        if p.exists() {
            return p.to_string_lossy().into_owned();
        }
    }
    if !cfg!(windows) {
        if let Some(found) = which("rocm-smi") {
            return found;
        }
    }
    for c in [
        "/usr/bin/rocm-smi",
        "/opt/rocm/bin/rocm-smi",
        "/usr/libexec/rocm-smi/rocm-smi",
    ] {
        if PathBuf::from(c).exists() {
            return c.to_string();
        }
    }
    "rocm-smi".to_string()
}

fn which(prog: &str) -> Option<String> {
    std::env::var("PATH").ok()?.split(':').find_map(|dir| {
        let p = PathBuf::from(dir).join(prog);
        p.is_file().then(|| p.to_string_lossy().into_owned())
    })
}

enum RunError {
    /// The program itself could not be started (FileNotFoundError in Python).
    NotFound,
    /// It started and failed some other way, or ran past its cap.
    Failed,
}

/// `subprocess.run([...], stdout=PIPE, timeout=N)`: stdout as text, plus the
/// exit code; the child is killed if it passes the cap. Blocking work, so it
/// runs on the blocking pool — a ROCm card with 50 processes must not stall the
/// poll loop that answers the other cards.
async fn run_captured(program: &str, args: &[&str], limit: Duration) -> Result<(i32, String), RunError> {
    let program = program.to_string();
    let args: Vec<String> = args.iter().map(|s| s.to_string()).collect();
    let join = tokio::task::spawn_blocking(move || {
        let mut child = match std::process::Command::new(&program)
            .args(&args)
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
        {
            Ok(c) => c,
            Err(_) => return Err(RunError::NotFound),
        };
        let deadline = Instant::now() + limit;
        loop {
            match child.try_wait() {
                Ok(Some(status)) => {
                    let mut buf = Vec::new();
                    if let Some(mut out) = child.stdout.take() {
                        use std::io::Read;
                        let _ = out.read_to_end(&mut buf);
                    }
                    return Ok((
                        status.code().unwrap_or(-1),
                        String::from_utf8_lossy(&buf).into_owned(),
                    ));
                }
                Ok(None) => {
                    if Instant::now() >= deadline {
                        let _ = child.kill();
                        let _ = child.wait();
                        return Err(RunError::Failed);
                    }
                    std::thread::sleep(Duration::from_millis(5));
                }
                Err(_) => {
                    let _ = child.kill();
                    return Err(RunError::Failed);
                }
            }
        }
    });
    match tokio::time::timeout(limit + Duration::from_millis(500), join).await {
        Ok(Ok(r)) => r,
        // spawn_blocking itself timed out or panicked: same treatment as a cap.
        _ => Err(RunError::Failed),
    }
}

/// app.py:1595 `@app.route('/api/services')`.
/// One probe for the process: the caches inside it are the point (1 s status,
/// 2 s docker, 4 s model count, 10 s per-pid VRAM), and the dashboard polls
/// every couple of seconds.
pub(crate) fn probe() -> Arc<ServicesProbe> {
    static P: std::sync::OnceLock<Arc<ServicesProbe>> = std::sync::OnceLock::new();
    P.get_or_init(|| Arc::new(ServicesProbe::new())).clone()
}

pub async fn handle_relay_or_local(
    State(proxy): State<Proxy>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    req: Request,
) -> Response {
    // Phase D.13: front door parity — see gpu_state.rs. /api/services is the
    // dashboard poll; when the shell answers it itself, it runs the wall.
    let headers = req.headers().clone();
    if let Some(deny) = crate::wall::front_deny(peer, &headers) {
        return deny;
    }
    // ... and the header walls are only half of it. Answering this poll from
    // our own state skips Flask's before_request, so the token half has to be
    // asked here: an unpaired LAN/tailnet caller must not read the service
    // table (loaders, model paths, pids, watchdog state) that the Next
    // arrangement kept behind the wall.
    if let Some(deny) = crate::wall::gate_local_answer(&proxy, &headers, peer).await {
        return deny;
    }
    // F.2: when we own the crash supervisor, the payload must carry OUR
    // watchdog view, and the backend's answer cannot have it — so we lead.
    if crate::watchdog::owner_is_shell() && crate::live_ctx::machine_probeable() {
        if let Some(services) = config_read::services_or_fresh_default() {
            if let Some(payload) = probe().payload(&services).await {
                return ApiResponse(payload).into_response();
            }
        }
        // A card we cannot probe faithfully: fall through and let the
        // backend answer rather than ship a wrong table.
    }
    proxy
        .forward_or_async(req, peer, move |e| {
            let probe = probe();
            let headers = headers.clone();
            async move {
                // Only "nothing listening on the backend port" (D.6 rule), and
                // only with a services answer we can make faithful — including
                // the first-run case, where there is no services.json and
                // app.py answers `{}` (services_or_fresh_default).
                if !e.is_connect() {
                    return None;
                }
                // The engine probes walk /proc/<pid>. With no /proc the pid set
                // is empty and every card would report stopped -- on a machine
                // where they may all be running.
                if !crate::live_ctx::machine_probeable() {
                    return None;
                }
                if let Some(deny) = crate::wall::deny_when_backend_down(peer, &headers) {
                    return Some(deny);
                }
                let services = config_read::services_or_fresh_default()?;
                let payload = probe.payload(&services).await?;
                // The payload has no room for a "I am the fallback" flag -- its
                // top-level keys ARE the service ids, so an extra one would read
                // as a card named after the flag. D.6 and D.9 log the same fact;
                // this route was the one that stayed silent.
                tracing::warn!(
                    cards = payload.as_object().map(|m| m.len()).unwrap_or(0),
                    "backend unreachable: answering /api/services from services.json + our own probes"
                );
                Some(ApiResponse(payload).into_response())
            }
        })
        .await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rocm_smi_rows_sum_per_pid() {
        // app.py:989-996: pid column first, bytes in column 4 (index 3).
        let sample = "pid    gpu   memory (B)\n111\t0\t1\t1048576\n111\t1\t2\t2097152\n222\t0\t1\t524288\n";
        let mut m: HashMap<u64, u64> = HashMap::new();
        for line in sample.lines() {
            let parts: Vec<&str> = line.split_whitespace().collect();
            if parts.len() >= 4 && parts[0].chars().all(|c| c.is_ascii_digit()) && !parts[0].is_empty() {
                if let Ok(pid) = parts[0].parse::<u64>() {
                    if let Ok(size) = parts[3].parse::<u64>() {
                        *m.entry(pid).or_insert(0) += size;
                    }
                }
            }
        }
        assert_eq!(m.get(&111), Some(&3145728));
        assert_eq!(m.get(&222), Some(&524288));
        assert_eq!(m.get(&333), None);
    }

    #[test]
    fn port_orders_stay_separate() {
        let svc = json!({"port": 8188, "default_params": {"port": 9000}});
        // get_services takes default_params first...
        assert_eq!(port_for_card(&svc), json!(9000));
        // ...and the status probe takes the card's own port first.
        assert_eq!(port_for_status(&svc), json!(8188));
        let only_card = json!({"port": 8188});
        assert_eq!(port_for_card(&only_card), json!(8188));
        assert_eq!(port_for_status(&only_card), json!(8188));
        assert_eq!(port_for_card(&json!({})), json!(8000));
        assert_eq!(port_for_status(&json!({})), json!(8000));
    }

    #[test]
    fn shim_default_follows_the_loader() {
        let p = ServicesProbe::new();
        assert!(p.shim_enabled(&json!({"loader": "lmstudio"}), &json!("lmstudio")));
        assert!(p.shim_enabled(&json!({"loader": "ollama"}), &json!("ollama")));
        assert!(!p.shim_enabled(&json!({"loader": "vllm"}), &json!("vllm")));
        assert!(!p.shim_enabled(&json!({"loader": "vllm", "metrics_shim": false}), &json!("vllm")));
        assert!(p.shim_enabled(&json!({"loader": "vllm", "metrics_shim": true}), &json!("vllm")));
    }

    #[tokio::test]
    async fn fake_engine_gates_health_and_counts_models() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        tokio::spawn(async move {
            use tokio::io::{AsyncReadExt, AsyncWriteExt};
            while let Ok((mut sock, _)) = listener.accept().await {
                let mut buf = [0u8; 2048];
                let n = sock.read(&mut buf).await.unwrap_or(0);
                let head = String::from_utf8_lossy(&buf[..n]).to_string();
                let body = if head.contains("GET /health") {
                    "{\"status\":\"ok\"}".to_string()
                } else if head.contains("/v1/models") {
                    let authed = head.to_lowercase().contains("authorization: bearer");
                    if !authed {
                        let _ = sock
                            .write_all(b"HTTP/1.1 401 Unauthorized\r\ncontent-length: 0\r\n\r\n")
                            .await;
                        continue;
                    }
                    "{\"object\":\"list\",\"data\":[{\"id\":\"m\"},{\"id\":\"n\"}]}".to_string()
                } else {
                    "{}".to_string()
                };
                let resp = format!(
                    "HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: {}\r\n\r\n{body}",
                    body.len()
                );
                let _ = sock.write_all(resp.as_bytes()).await;
            }
        });

        let p = ServicesProbe::new();
        // Port gate + health: the fake answers 200 on /health.
        assert!(p.port_health(&json!(port)).await);
        // A 401 is still a live port: _port_health counts any response.
        assert!(p
            .responds(
                &format!("http://127.0.0.1:{port}/v1/models"),
                PORT_HEALTH_TIMEOUT,
                None
            )
            .await);
        // No key -> the 401 body is not JSON -> count is None, and the cache
        // keeps that None for 4 s (Python the same).
        assert_eq!(p.engine_model_count(&json!(port), "").await, None);
        assert_eq!(p.engine_model_count(&json!(port), "").await, None);
        // A fresh probe object, with the key this time.
        let p2 = ServicesProbe::new();
        assert_eq!(p2.engine_model_count(&json!(port), "sekret").await, Some(2));
        // Dead port: no listener at all.
        assert!(!p.port_health(&json!(1)).await);
        assert_eq!(p.engine_model_count(&json!(1), "").await, None);
    }

    #[tokio::test]
    async fn lmstudio_branch_reads_loaded_instances() {
        // loaders/lmstudio_windows.py:35: the set of loaded_instances ids.
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        tokio::spawn(async move {
            use tokio::io::{AsyncReadExt, AsyncWriteExt};
            while let Ok((mut sock, _)) = listener.accept().await {
                let mut buf = [0u8; 2048];
                let n = sock.read(&mut buf).await.unwrap_or(0);
                let head = String::from_utf8_lossy(&buf[..n]).to_string();
                let body = if head.contains("/health") {
                    "{\"status\":\"ok\"}".to_string()
                } else {
                    "{\"models\":[{\"id\":\"a\",\"loaded_instances\":[{\"id\":\"lm-manager-card\"}]}]}".to_string()
                };
                let resp = format!(
                    "HTTP/1.1 200 OK\r\ncontent-length: {}\r\n\r\n{body}",
                    body.len()
                );
                let _ = sock.write_all(resp.as_bytes()).await;
            }
        });
        let p = ServicesProbe::new();
        assert_eq!(
            p.loaded_instances(port, "").await,
            Some(vec!["lm-manager-card".to_string()])
        );
        let card = p.lmstudio_status("lm-manager-card", port, "").await;
        assert_eq!(card["status"], "running");
        assert_eq!(card["port_accessible"], true);
        assert_eq!(card["pid"], 0);
        // An instance that is not loaded is stopped even though the server is up.
        let other = p.lmstudio_status("lm-manager-other", port, "").await;
        assert_eq!(other["status"], "stopped");
    }

    #[tokio::test]
    async fn container_card_without_pid_reports_no_local_port() {
        // Not worth forcing a docker call in CI: exercise the shape by calling
        // docker_state for a container that cannot exist.
        let p = ServicesProbe::new();
        let (running, pid) = p.docker_state("definitely-not-a-container").await;
        assert!(!running);
        assert_eq!(pid, 0);
        assert_eq!(p.status_uncached("x", &json!({"container_name": "definitely-not-a-container"})).await, json!({"status": "stopped"}));
    }

    #[tokio::test]
    async fn missing_process_pattern_is_the_error_shape() {
        let p = ServicesProbe::new();
        let v = p.status_uncached("x", &json!({"name": "nope"})).await;
        assert_eq!(v["status"], "error");
        assert_eq!(v["message"], "'process_pattern'");
    }

    #[tokio::test]
    async fn prepare_phase_reads_the_last_phase_line_only() {
        // loaders/strata.py:536-557: walk the tail backwards, the first
        // non-empty line must name a phase or the answer is nothing.
        let key = "d8probe";
        let path = format!("/tmp/manager-{key}.log");
        let p = ServicesProbe::new();
        let log = Some(path.as_str());
        // Port 1: refused at once, so `_is_serving` is honestly false and the
        // phase survives. (An ephemeral port here would be a race — the rest of
        // the suite binds them and the kernel hands them out again.)

        std::fs::write(&path, "Downloading the model files: 12.5 of 84.5 GB\n").unwrap();
        let v = p.prepare_phase(log, &json!(1)).await.unwrap().unwrap();
        assert_eq!(v, json!({"kind": "files", "have_gb": 12.5, "total_gb": 84.5}));

        // A later line that names no phase cancels the phase entirely.
        std::fs::write(
            &path,
            "Downloading the model files: 12.5 of 84.5 GB\nINFO token count 128\n",
        )
        .unwrap();
        assert_eq!(p.prepare_phase(log, &json!(1)).await.unwrap(), None);

        // tuning: kind only, and a 30-minute-old tuning line is still fresh
        // (1800 s) while a 6-minute-old download line is not (300 s).
        std::fs::write(&path, "Measuring your current settings\n").unwrap();
        let v = p.prepare_phase(log, &json!(1)).await.unwrap().unwrap();
        assert_eq!(v, json!({"kind": "tuning"}));

        std::fs::write(&path, "Waiting for 127.0.0.1:8080 to answer (45 s so far)\n").unwrap();
        let v = p.prepare_phase(log, &json!(1)).await.unwrap().unwrap();
        assert_eq!(v, json!({"kind": "net", "seconds": 45}));

        std::fs::write(&path, "Preparing the model data (still working, 7 min so far)\n").unwrap();
        let v = p.prepare_phase(log, &json!(1)).await.unwrap().unwrap();
        assert_eq!(v, json!({"kind": "preparing", "minutes": 7}));

        // Stale past the freshness window -> no phase.
        std::fs::write(&path, "Downloading the model files: 12.5 of 84.5 GB\n").unwrap();
        let f = std::fs::OpenOptions::new().write(true).open(&path).unwrap();
        let _ = f.set_modified(std::time::SystemTime::now() - Duration::from_secs(400));
        assert_eq!(p.prepare_phase(log, &json!(1)).await.unwrap(), None);

        // No log file at all -> None; a strata card that does not name one is
        // the TypeError case, and the shell refuses rather than guessing.
        let _ = std::fs::remove_file(&path);
        assert_eq!(p.prepare_phase(log, &json!(1)).await.unwrap(), None);
        assert!(p.prepare_phase(None, &json!(1)).await.is_err());
    }

    #[tokio::test]
    async fn is_serving_needs_an_http_answer_not_a_tcp_connect() {
        // An engine that answers anything (even 404) is serving; a port with no
        // listener is not. This is why docker's port proxy cannot fake it.
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        tokio::spawn(async move {
            use tokio::io::{AsyncReadExt, AsyncWriteExt};
            while let Ok((mut sock, _)) = listener.accept().await {
                let mut buf = [0u8; 1024];
                let _ = sock.read(&mut buf).await;
                let _ = sock
                    .write_all(b"HTTP/1.1 404 Not Found\r\ncontent-length: 0\r\n\r\n")
                    .await;
            }
        });
        let p = ServicesProbe::new();
        assert!(p.is_serving(&json!(port)).await);
        assert!(!p.is_serving(&json!(1)).await);
        assert!(!p.is_serving(&Value::Null).await);
    }

    #[test]
    fn splitlines_matches_python_boundaries() {
        let got = splitlines_py("a\nb\r\nc\rd\u{c}e");
        assert_eq!(got, vec!["a", "b", "c", "d", "e"]);
        assert_eq!(splitlines_py(""), Vec::<&str>::new());
        assert_eq!(splitlines_py("only"), vec!["only"]);
    }

    #[test]
    fn card_fields_follow_the_python_or_default_rules() {
        // service.get('chat_harness') or 'hermes' — an empty string falls back.
        for empty in [json!(""), json!(null), json!(0)] {
            let svc = json!({"chat_harness": empty});
            let chosen = if is_truthy(svc.get("chat_harness")) {
                svc["chat_harness"].clone()
            } else {
                json!("hermes")
            };
            assert_eq!(chosen, "hermes");
        }
        let svc = json!({"chat_harness": "custom", "full_name": "", "model": "Qwen"});
        assert_eq!(svc["chat_harness"], "custom");
        let full = if is_truthy(svc.get("full_name")) {
            svc["full_name"].clone()
        } else {
            svc["model"].clone()
        };
        assert_eq!(full, "Qwen");
    }
}
