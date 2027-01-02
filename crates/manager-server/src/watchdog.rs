//! F.2 — the shell-owned crash supervisor.
//!
//! Port of app.py's watchdog cluster: `_watchdog_loop` + `_watchdog_tick`
//! (~8642/8651), `_watchdog_restart`, `_watchdog_view`, `_log_cause`,
//! `_rotate_log_tail` + `_log_janitor_scan`, plus the shared stop-intent file
//! (`config/watchdog_stop_ts.json`) app.py writes under this same flag.
//!
//! Ownership: active ONLY when MANAGER_WATCHDOG_OWNER=shell; app.py's
//! `_watchdog_loop` thread then never starts (it runs the slim
//! 'gateway-keep' loop instead, so the gateway rail and OpenViking
//! supervision keep their OLD owner). Exactly one process supervises cards.
//!
//! What deliberately did NOT move here:
//!   * alert HISTORY + cooldowns + webhook — app.py still owns them (it has
//!     ~30 other call sites raising alerts); the shell raises through the
//!     loopback POST /api/alerts/raise added by the same flag, so history
//!     still has one owner and GET /api/alerts keeps relaying.
//!   * gateway keepalive + OpenViking supervise — stay backend-side.
//!   * restart execution — the loopback POST hits app.py's real /start,
//!     same guards, same as app.py's own `_watchdog_restart` did.
//!
//! Windows: never registered (live Windows runs relay mode; see PORTING.md).

use crate::config_read;
use crate::flask_json::ApiResponse;
use crate::service_logs;
use crate::services;
use serde_json::{json, Map, Value};
use axum::extract::{ConnectInfo, State};
use axum::response::IntoResponse;
use std::collections::{HashMap, VecDeque};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::Mutex;

/// app.py WATCHDOG/RESTART_* constants (8424-8433).
const RESTART_WINDOW_S: f64 = 1800.0;
const RESTART_MAX: usize = 5;
const LOG_MAX_BYTES: u64 = 12 * 1024 * 1024;
const LOG_KEEP_BYTES: u64 = 6 * 1024 * 1024;
/// app.py's inline stop-settle window in _watchdog_tick.
const STOP_TOLERANCE_S: f64 = 120.0;
/// OOM_PATTERNS (app.py 8436).
const OOM_PATTERNS: [&str; 9] = [
    "out of memory",
    "outofmemory",
    "oom killer",
    "killed process",
    "cuda out of memory",
    "hip out of memory",
    "not enough space on card",
    "std::bad_alloc",
    "cannot allocate",
];

pub fn owner_is_shell() -> bool {
    std::env::var("MANAGER_WATCHDOG_OWNER")
        .map(|v| v.trim().eq_ignore_ascii_case("shell"))
        .unwrap_or(false)
}

// ---------------------------------------------------------------------------
// state (app.py WATCHDOG dict + WATCHDOG_LOCK)
// ---------------------------------------------------------------------------

#[derive(Default)]
struct Card {
    /// None = first observation (app.py setdefault prev_running=running).
    prev_running: Option<bool>,
    stop_ts: f64,
    restarts: VecDeque<f64>, // deque(maxlen=RESTART_MAX + 2)
    gaveup: bool,
    wd_restarted: bool,
    last_cause: String,
}

static MAP: Mutex<Option<HashMap<String, Card>>> = Mutex::new(None);

fn now_epoch() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn cfg_dir() -> Option<PathBuf> {
    config_read::paths().config_dir.clone()
}

fn stop_ts_path() -> Option<PathBuf> {
    Some(cfg_dir()?.join("watchdog_stop_ts.json"))
}

/// app.py `_watchdog_view` (8748): None until the first tick.
pub fn view(key: &str, svc: &Value) -> Option<Value> {
    let guard = MAP.lock().ok()?;
    let w = guard.as_ref()?.get(key)?;
    let now = now_epoch();
    Some(json!({
        "restarts": w.restarts.iter().filter(|t| now - **t < RESTART_WINDOW_S).count(),
        "gaveup": w.gaveup,
        "last_cause": w.last_cause,
        // bool((SERVICES.get(key) or {}).get('restart_on_crash', True))
        "restart_on_crash": match svc.get("restart_on_crash") {
            None | Some(Value::Null) => true,
            Some(v) => match v {
                Value::Bool(b) => *b,
                Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
                Value::String(s) => !s.is_empty(),
                Value::Null => true,
                _ => true,
            },
        },
    }))
}

/// GET /api/watchdog (app.py 10020) — registered only while we own it.
pub async fn handle_state(
    State(proxy): State<crate::proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    req: axum::extract::Request,
) -> axum::response::Response {
    // The watchdog view is the whole service table: state, pids, log tails.
    // Flask's before_request used to gate it on the way through the relay;
    // answered from the shell's own state, the shell has to ask the same
    // question or the table became readable to any LAN/tailnet caller.
    let headers = req.headers().clone();
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    let services = match config_read::services_or_fresh_default() {
        Some(s) => s,
        // Python always has a SERVICES table; if we cannot read one the
        // honest answer is the relay's, not an empty guess.
        None => return ApiResponse(json!({"success": false, "message": "no services config"})).into_response(),
    };
    let mut map = Map::new();
    if let Some(cards) = services.as_object() {
        for (k, svc) in cards {
            map.insert(k.clone(), view(k, svc).unwrap_or(Value::Null));
        }
    }
    ApiResponse(json!({
        "success": true,
        "services": map,
        "log_max_mb": LOG_MAX_BYTES / (1024 * 1024),
    }))
    .into_response()
}

// ---------------------------------------------------------------------------
// loopback helpers (backend origin like poller/peers)
// ---------------------------------------------------------------------------

fn backend_base() -> String {
    std::env::var("BACKEND_ORIGIN")
        .map(|v| v.trim_end_matches('/').to_string())
        .unwrap_or_else(|_| "http://127.0.0.1:9000".to_string())
}

fn http_client() -> reqwest::Client {
    reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(180))
        .build()
        .unwrap_or_else(|_| reqwest::Client::new())
}

/// app.py `_send_alert` — but the HISTORY lives in the backend, so the shell
/// raises through POST /api/alerts/raise; the backend applies the 60-s
/// per-tag cooldown and the webhook exactly as its own call sites do.
async fn raise_alert(client: &reqwest::Client, tag: &str, title: &str, body: &str) {
    let url = format!("{}/api/alerts/raise", backend_base());
    let r = client
        .post(&url)
        .json(&json!({"tag": tag, "title": title, "body": body}))
        .send()
        .await;
    if let Err(e) = r {
        eprintln!("watchdog: alert '{tag}' could not reach the backend: {e}");
    }
}

/// app.py `_watchdog_restart` (8623): loopback POST to the normal /start
/// path, 180 s timeout, alert on failure. Runs detached from the tick.
async fn restart_service(client: reqwest::Client, key: String, name: String, attempt: usize) {
    let url = format!("{}/api/service/{key}/start", backend_base());
    let ok = match client
        .post(&url)
        .header("Content-Type", "application/json")
        .body("{}")
        .send()
        .await
    {
        Ok(r) => match r.json::<Value>().await {
            Ok(v) => v.get("success").map(|s| s.as_bool().unwrap_or(false)).unwrap_or(false),
            Err(_) => false,
        },
        Err(e) => {
            // app.py's log_issue for the exception path (it rings the bell
            // under tag 'watchdog' too); the restart alert follows the print
            // below, exactly like _watchdog_restart does.
            eprintln!("watchdog: auto-restart of {key} failed: {e}");
            raise_alert(
                &client,
                "watchdog",
                "Watchdog could not restart a service",
                &format!("auto-restart of {key} failed: {e}"),
            )
            .await;
            false
        }
    };
    println!(
        "watchdog: {name} auto-restart attempt {attempt}: {}",
        if ok { "ok" } else { "FAILED" }
    );
    if !ok {
        raise_alert(
            &client,
            &format!("restart-{key}"),
            &format!("{name}: auto-restart failed"),
            "the service is down — open its log to see why.",
        )
        .await;
    }
}

// ---------------------------------------------------------------------------
// forensics + janitor (byte-exact ports)
// ---------------------------------------------------------------------------

/// app.py `_log_cause` (8555): classify the death from the log tail and
/// grab the last readable line for the notification.
pub fn log_cause(svc: &Value, home: &Path) -> (String, String) {
    let log = match service_logs::resolve_log_file(svc, home) {
        Some(l) if Path::new(&l).exists() => l,
        _ => return ("exited (no log)".into(), String::new()),
    };
    let res = (|| -> std::io::Result<(String, String)> {
        use std::io::{Seek, SeekFrom};
        let size = std::fs::metadata(&log)?.len();
        let mut f = std::fs::File::open(&log)?;
        f.seek(SeekFrom::Start(size.saturating_sub(65536)))?;
        let mut buf = Vec::new();
        f.read_to_end(&mut buf)?;
        let tail = String::from_utf8_lossy(&buf).into_owned();
        let low = tail.to_lowercase();
        let cause = if OOM_PATTERNS.iter().any(|p| low.contains(p)) {
            "out-of-memory"
        } else {
            "exited"
        };
        let mut errline = String::new();
        for line in tail.trim_end().lines().rev() {
            let line = line.trim();
            // len(line) < 300 in Python counts characters, not bytes.
            if !line.is_empty() && line.chars().count() < 300 {
                errline = line.to_string();
                break;
            }
        }
        Ok((cause.to_string(), errline))
    })();
    res.unwrap_or_else(|_| ("exited".into(), String::new()))
}

/// app.py `_rotate_log_tail` (8582): copytruncate, newest LOG_KEEP_BYTES
/// kept with a dropped-bytes marker; pure byte arithmetic.
pub fn rotate_log_tail(path: &Path) -> u64 {
    let size = match std::fs::metadata(path) {
        Ok(m) => m.len(),
        Err(_) => return 0,
    };
    if size <= LOG_MAX_BYTES {
        return 0;
    }
    let tail = match std::fs::read(path) {
        Ok(all) => all[(size - LOG_KEEP_BYTES) as usize..].to_vec(),
        Err(_) => return 0,
    };
    let mut tail = tail;
    if let Some(nl) = tail.iter().position(|b| *b == b'\n') {
        if nl < 400 {
            // don't start the kept region mid-line
            tail = tail[nl + 1..].to_vec();
        }
    }
    let marker = format!(
        "\n[... log rotated: {} older bytes dropped ...]\n",
        size - tail.len() as u64
    );
    let mut out = marker.into_bytes();
    out.append(&mut tail);
    if std::fs::write(path, &out).is_err() {
        return 0;
    }
    size
}

/// app.py `_log_janitor_scan` (8603): ~/logs/*.log +
/// ~/.lmstudio/server-logs/*/*.log, on-disk size (st_blocks) over the cap.
pub fn janitor_scan(home: &Path) -> usize {
    let mut n = 0;
    let check = |p: &Path, n: &mut usize| {
        let st = match std::fs::metadata(p) {
            Ok(s) => s,
            Err(_) => return,
        };
        // st_blocks * 512 — real blocks, immune to a sparse copytruncate.
        let on_disk = blocks_of(p, st.len());
        if on_disk > LOG_MAX_BYTES && rotate_log_tail(p) > 0 {
            *n += 1;
        }
    };
    let mut paths: Vec<PathBuf> = Vec::new();
    if let Ok(rd) = std::fs::read_dir(home.join("logs")) {
        for e in rd.flatten() {
            let p = e.path();
            if p.extension().and_then(|x| x.to_str()) == Some("log") {
                paths.push(p);
            }
        }
    }
    let roll = home.join(".lmstudio").join("server-logs");
    if let Ok(years) = std::fs::read_dir(&roll) {
        for y in years.flatten() {
            if let Ok(files) = std::fs::read_dir(y.path()) {
                for f in files.flatten() {
                    let p = f.path();
                    if p.extension().and_then(|x| x.to_str()) == Some("log") {
                        paths.push(p);
                    }
                }
            }
        }
    }
    for p in paths {
        check(&p, &mut n);
    }
    n
}

fn blocks_of(path: &Path, size: u64) -> u64 {
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        if let Ok(md) = std::fs::metadata(path) {
            return md.blocks() * 512;
        }
    }
    let _ = path;
    size
}

// ---------------------------------------------------------------------------
// stop-intent file (written by app.py's Stop/Start/remove under the same
// flag; also by the shell once launcher Stop moves here in F.3)
// ---------------------------------------------------------------------------

pub fn read_stop_ts() -> HashMap<String, f64> {
    let Some(p) = stop_ts_path() else {
        return HashMap::new();
    };
    match std::fs::read_to_string(&p)
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
    {
        Some(Value::Object(m)) => m
            .iter()
            .filter_map(|(k, v)| Some((k.clone(), v.as_f64()?)))
            .collect(),
        _ => HashMap::new(),
    }
}

#[allow(dead_code)] // the shell's own Stop route lands in F.3
pub fn write_stop_ts(key: &str, ts: f64) {
    let Some(p) = stop_ts_path() else {
        return;
    };
    let mut map: Map<String, Value> = match std::fs::read_to_string(&p)
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
    {
        Some(Value::Object(m)) => m,
        _ => Map::new(),
    };
    map.insert(key.into(), json!(ts));
    let tmp = p.with_extension("json.tmp");
    if std::fs::write(&tmp, serde_json::to_string(&Value::Object(map)).unwrap_or_default()).is_ok() {
        let _ = std::fs::rename(&tmp, &p);
    }
}

// ---------------------------------------------------------------------------
// the tick (app.py _watchdog_tick 8642)
// ---------------------------------------------------------------------------

fn alerts_cfg_disk_min_gb() -> f64 {
    let dir = match cfg_dir() {
        Some(d) => d,
        None => return 10.0,
    };
    let file: Value = std::fs::read_to_string(dir.join("alerts.json"))
        .ok()
        .and_then(|t| serde_json::from_str(&t).ok())
        .unwrap_or(Value::Null);
    file.get("disk_min_gb")
        .and_then(|v| match v {
            Value::Number(n) => n.as_f64(),
            Value::String(s) => s.parse().ok(),
            _ => None,
        })
        .filter(|v| *v != 0.0)
        .unwrap_or(10.0)
}

fn home_free_gb(home: &Path) -> Option<f64> {
    #[cfg(unix)]
    {
        use std::ffi::CString;
        let c = CString::new(home.to_string_lossy().as_bytes()).ok()?;
        let mut st = unsafe { std::mem::zeroed::<libc::statvfs>() };
        if unsafe { libc::statvfs(c.as_ptr(), &mut st) } != 0 {
            return None;
        }
        // shutil.disk_usage().free = f_bavail * f_frsize
        Some((st.f_bavail as u64 * st.f_frsize as u64) as f64 / 1e9)
    }
    #[cfg(not(unix))]
    {
        let _ = home;
        None
    }
}

async fn tick(client: &reqwest::Client, janitor_due: bool) {
    let now = now_epoch();
    let services = match config_read::services_or_fresh_default() {
        Some(s) => s,
        None => return, // nothing to supervise; never guess
    };
    let cards = match services.as_object() {
        Some(c) => c.clone(),
        None => return,
    };

    // Low disk: model downloads and logs fail silently until it is too late.
    let home = crate::home_logs::home_dir().unwrap_or_else(|| PathBuf::from("/"));
    if let Some(free_gb) = home_free_gb(&home) {
        if free_gb < alerts_cfg_disk_min_gb() {
            raise_alert(
                client,
                "disk",
                "Low disk space",
                &format!(
                    "only {:.0} GB free at home — model downloads and logs will start failing.",
                    free_gb
                ),
            )
            .await;
        }
    }

    let stop_ts_file = read_stop_ts();
    let probe = services::probe();

    // First pass: probe every card (async). Python does this inline per key;
    // the shell must finish the awaits before touching the shared table, so
    // the probe results and any events are collected first.
    let mut observations = Vec::new();
    for (key, svc) in &cards {
        let status = probe.status(key, svc).await;
        let running = status.get("status").and_then(|s| s.as_str()) == Some("running");
        observations.push((key.clone(), svc.clone(), running));
    }

    enum Event {
        Alert { tag: String, title: String, body: String },
        Restart { key: String, name: String, attempt: usize },
    }
    let mut events: Vec<Event> = Vec::new();

    {
        let mut guard = MAP.lock().unwrap_or_else(|p| p.into_inner());
        let map = guard.get_or_insert_with(HashMap::new);

        for (key, svc, running) in observations {
            let w = map.entry(key.clone()).or_insert_with(|| Card {
                prev_running: Some(running),
                ..Default::default()
            });
            // The Stop hook (app.py or ours) owns stop intent through the
            // shared file; a fresh 0 from Start clears it.
            if let Some(ts) = stop_ts_file.get(&key) {
                w.stop_ts = *ts;
            }
            // A user Stop is still settling (engines take minutes to release).
            if w.stop_ts != 0.0 && now - w.stop_ts < STOP_TOLERANCE_S {
                w.prev_running = Some(running);
                continue;
            }
            if running {
                if w.wd_restarted {
                    // We brought it up: keep the counter — a service that
                    // runs a few seconds and dies again is still crash-looping.
                    w.wd_restarted = false;
                } else if w.gaveup {
                    w.gaveup = false; // user resurrected it manually
                    w.restarts.clear();
                }
                w.prev_running = Some(true);
                continue;
            }
            if !w.prev_running.unwrap_or(false) {
                continue; // was and still is stopped
            }
            // A running service died without a Stop: crash.
            let (cause, errline) = log_cause(&svc, &home);
            w.last_cause = cause.clone();
            let name = svc
                .get("name")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .map(|s| s.to_string())
                .unwrap_or_else(|| key.clone());
            let extra = if errline.is_empty() {
                String::new()
            } else {
                format!(" Last log line: {errline}")
            };
            let restart_on_crash = match svc.get("restart_on_crash") {
                None | Some(Value::Null) => true,
                Some(v) => match v {
                    Value::Bool(b) => *b,
                    Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
                    Value::String(s) => !s.is_empty(),
                    _ => true,
                },
            };
            if restart_on_crash {
                let kept: VecDeque<f64> = w
                    .restarts
                    .iter()
                    .filter(|t| now - **t < RESTART_WINDOW_S)
                    .copied()
                    .collect();
                w.restarts = kept;
                while w.restarts.len() > RESTART_MAX + 2 {
                    w.restarts.pop_front();
                }
                if w.restarts.len() < RESTART_MAX {
                    w.restarts.push_back(now);
                    w.wd_restarted = true;
                    let attempt = w.restarts.len();
                    println!(
                        "watchdog: {name} crashed ({cause}) — auto-restart {attempt}/{RESTART_MAX}"
                    );
                    events.push(Event::Alert {
                        tag: format!("crash-{key}"),
                        title: format!("{name} crashed"),
                        body: format!(
                            "{cause} — auto-restarting (attempt {attempt}/{RESTART_MAX}).{extra}"
                        ),
                    });
                    events.push(Event::Restart { key: key.clone(), name: name.clone(), attempt });
                } else if !w.gaveup {
                    w.gaveup = true;
                    events.push(Event::Alert {
                        tag: format!("gaveup-{key}"),
                        title: format!("{name} keeps crashing"),
                        body: format!(
                            "gave up after {RESTART_MAX} restarts in 30 min ({cause}) — check its log.{extra}"
                        ),
                    });
                }
            } else {
                events.push(Event::Alert {
                    tag: format!("stopped-{key}"),
                    title: format!("{name} stopped unexpectedly"),
                    body: format!("{cause} (auto-restart is off for this card).{extra}"),
                });
            }
            w.prev_running = Some(running);
        }
    }

    for ev in events {
        match ev {
            Event::Alert { tag, title, body } => raise_alert(client, &tag, &title, &body).await,
            Event::Restart { key, name, attempt } => {
                let c = client.clone();
                tokio::spawn(async move {
                    restart_service(c, key, name, attempt).await;
                });
            }
        }
    }

    if janitor_due {
        let n = janitor_scan(&home);
        if n > 0 {
            println!("watchdog: rotated {n} oversized log(s)");
        }
    }
}

pub fn spawn_if_owner() {
    if !owner_is_shell() {
        return;
    }
    if cfg_dir().is_none() {
        eprintln!("watchdog: MANAGER_WATCHDOG_OWNER=shell but no config tree — staying off");
        return;
    }
    tokio::spawn(async {
        // app.py _watchdog_loop: let boot settle, 15 s ticks, janitor ~15 min.
        tokio::time::sleep(std::time::Duration::from_secs(25)).await;
        eprintln!("watchdog: shell owns crash supervision (15 s ticks)");
        let client = http_client();
        let mut tick_no: u64 = 0;
        loop {
            tick(&client, tick_no % 60 == 0).await;
            tick_no += 1;
            tokio::time::sleep(std::time::Duration::from_secs(15)).await;
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tmp() -> PathBuf {
        let d = std::env::temp_dir().join(format!("wd-test-{}", std::process::id()));
        std::fs::create_dir_all(&d).unwrap();
        d
    }

    #[test]
    fn rotate_is_copytruncate_with_marker() {
        let d = tmp();
        let p = d.join("big.log");
        // 13 MiB of one-byte lines: 'x\n' repeated.
        let mut body = Vec::new();
        while (body.len() as u64) < LOG_MAX_BYTES + 1024 {
            body.extend_from_slice(b"x\n");
        }
        std::fs::write(&p, &body).unwrap();
        let size = rotate_log_tail(&p);
        assert_eq!(size, body.len() as u64);
        let after = std::fs::read(&p).unwrap();
        // kept region ~ LOG_KEEP_BYTES + marker; starts at the dropped marker.
        assert!(after.starts_with(b"\n[... log rotated: "));
        assert!(after.len() < LOG_KEEP_BYTES as usize + 200);
        // every kept byte is from the tail: last line intact
        assert!(after.ends_with(b"x\n"));
    }

    #[test]
    fn cause_classifies_oom_and_picks_last_short_line() {
        let d = tmp();
        let p = d.join("svc.log");
        std::fs::write(
            &p,
            b"first\nCUDA out of memory when loading\nthis line is fine\n",
        )
        .unwrap();
        let svc = json!({"log_file": p.to_string_lossy()});
        let (cause, errline) = log_cause(&svc, &d);
        assert_eq!(cause, "out-of-memory");
        assert_eq!(errline, "this line is fine");
        let svc2 = json!({"log_file": d.join("missing.log").to_string_lossy()});
        assert_eq!(log_cause(&svc2, &d).0, "exited (no log)");
    }

    #[test]
    fn skip_giant_line_like_python_len_lt_300() {
        let d = tmp();
        let p = d.join("long.log");
        let long = "y".repeat(350);
        std::fs::write(&p, format!("short line\n{long}\n")).unwrap();
        let svc = json!({"log_file": p.to_string_lossy()});
        assert_eq!(log_cause(&svc, &d).1, "short line");
    }
}
