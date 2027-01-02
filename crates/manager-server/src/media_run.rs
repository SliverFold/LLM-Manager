//! Q.11: `POST /api/media/backend/stop` answered by the shell
//! (`MANAGER_MEDIA_OWNER=shell`) — the Stop button on the 13 media "web UI
//! backend" cards (invokeai, wangp, fugue, localai, litellm, acestep,
//! diffrhythm, musicgpt, sglang, tensorrt, koboldcpp, llamafile, basalt).
//! Start is the other half and lands next: it needs the per-slug command
//! builders (`_media_backend_cmd`) and the LiteLLM router writer, so the kill
//! path ships first — it is the half users reach for when a backend is wedged.
//!
//! Two relay-throughs, both deliberate:
//! * flag OFF/unset/Windows => relay untouched, like every route in this family.
//! * `slug == "litellm"` => relay untouched EVEN with the flag on. Python's
//!   Stop sets `_GATEWAY_KEEP['suppressed'] = True` (app.py:17761) because the
//!   poller rail would otherwise relaunch the proxy on its next tick — and that
//!   rail still runs inside Flask. A shell-side kill would leave it armed and
//!   the proxy back within a minute, which is exactly the complaint the
//!   suppression exists for. The branch goes away when the rail moves.
//!
//! `installer.LAUNCHED_MEDIA_PIDS` (app.py:7086) — the pid that route's own
//! Start launched — is python's third pid source, and Stop consults it as the
//! last scan does (it only ever adds a process the two scans could not find: a
//! no-port backend whose argv matches no tell). Q.12 gave this module the Start
//! half, so the pair `LAUNCHED_MEDIA_PIDS`/`MEDIA_RUN_SINCE` now has a shell
//! owner: whichever slug this process last started. media_track reads the same
//! pair for the output totals' baseline.

#![cfg(unix)]

use std::collections::{BTreeSet, HashSet};
use std::net::{SocketAddr, TcpStream, ToSocketAddrs};
use std::time::{Duration, Instant};

use axum::body::Bytes;
use axum::extract::{ConnectInfo, State};
use axum::http::{HeaderMap, StatusCode};
use axum::response::Response;
use serde_json::{json, Map, Value};

use crate::config_read::json_status;
use crate::config_write::crash_envelope;
use crate::media_backends_gen::{
    MEDIA_BACKEND_LLM, MEDIA_BACKEND_META, MEDIA_BACKEND_PORT, MEDIA_PROCESS_ARG_TELL,
    MEDIA_PROCESS_TELL,
};
use crate::media_docker::activated;
use crate::{media_track, procs, proxy, wall};

/// app.py:17761 — the rail suppression only exists inside Flask, so this slug
/// keeps its Stop there. Named constant so the parity test and the ledger note
/// point at the same string.
pub const MEDIA_STOP_RELAY_SLUG: &str = "litellm";

/// `installer.MEDIA_BACKENDS.get(slug)` reduced to the two keys this route
/// reads: `name` (every message) and `port` (the gate, the wait, the fallback).
fn spec(slug: &str) -> Option<(&'static str, i64)> {
    let name = MEDIA_BACKEND_META
        .iter()
        .find(|(s, _, _)| *s == slug)
        .map(|(_, _, n)| *n)?;
    let port = MEDIA_BACKEND_PORT
        .iter()
        .find(|(s, _)| *s == slug)
        .map(|(_, p)| *p)?;
    Some((name, port))
}

fn tells_for(slug: &str) -> &'static [&'static str] {
    MEDIA_PROCESS_TELL
        .iter()
        .find(|(s, _)| *s == slug)
        .map(|(_, t)| *t)
        .unwrap_or(&[])
}

fn arg_tells_for(slug: &str) -> &'static [&'static str] {
    MEDIA_PROCESS_ARG_TELL
        .iter()
        .find(|(s, _)| *s == slug)
        .map(|(_, t)| *t)
        .unwrap_or(&[])
}

// ------------------------------------------------------------------ matching

/// installer.py:7043 `_argv_has_named_arg` — "however the path is spelled".
fn argv_has_named_arg(argv: &[String], name: &str) -> bool {
    argv.iter()
        .skip(1)
        .any(|a| a == name || a.replace('\\', "/").ends_with(&format!("/{name}")))
}

/// installer.py:7049 `tell_matches` — is this argv the backend we manage, or a
/// terminal that merely mentioned it? A one-word tell must be in argv[0]; a
/// tell with a space is executable-NAME + adjacent argv elements, so
/// `bash -c "basalt serve"` does NOT match (the phrase is one element and bash
/// is argv[0]). The arg-tell then demands the manager's own flag, which is how
/// a hand-started Basalt stays invisible to both the card and Stop.
fn tell_matches(argv: &[String], slug: &str) -> bool {
    if argv.is_empty() {
        return false;
    }
    for tell in tells_for(slug) {
        if tell.contains(' ') {
            let parts: Vec<&str> = tell.split_whitespace().collect();
            let head = parts[0];
            let rest = &parts[1..];
            let exe = argv[0].replace('\\', "/");
            let exe = exe.rsplit('/').next().unwrap_or("").to_string();
            if exe != head {
                continue;
            }
            let tail = &argv[1..];
            // python: any(tail[i:i+len(rest)] == rest for i in range(len(tail)))
            let adjacent = !tail.is_empty()
                && rest.len() <= tail.len()
                && tail.windows(rest.len()).any(|w| {
                    w.iter().zip(rest.iter()).all(|(a, b)| a.as_str() == *b)
                });
            if !adjacent {
                continue;
            }
        } else if !argv[0].contains(tell) {
            continue;
        }
        if arg_tells_for(slug)
            .iter()
            .all(|need| argv_has_named_arg(argv, need))
        {
            return true;
        }
    }
    false
}

// ------------------------------------------------------------------- process

/// `psutil.process_iter(['pid','cmdline'])` — argv, not the joined string,
/// because tell matching needs the element boundaries. Kernel threads (empty
/// argv) are skipped: `tell_matches([])` is False in python anyway.
fn proc_argvs() -> Vec<(u32, Vec<String>)> {
    let mut out = Vec::new();
    let Ok(rd) = std::fs::read_dir("/proc") else {
        return out;
    };
    for ent in rd.flatten() {
        let Ok(pid) = ent.file_name().to_string_lossy().parse::<u32>() else {
            continue;
        };
        let Ok(raw) = std::fs::read(ent.path().join("cmdline")) else {
            continue;
        };
        let argv: Vec<String> = raw
            .split(|b| *b == 0)
            .filter(|a| !a.is_empty())
            .map(|a| String::from_utf8_lossy(a).into_owned())
            .collect();
        if argv.is_empty() {
            continue;
        }
        out.push((pid, argv));
    }
    out.sort_by_key(|(pid, _)| *pid);
    out
}

/// `installer._listening_ports(ttl=0)` — the listener table, or None when this
/// machine will not give it up (python then probes).
fn listening_ports() -> Option<HashSet<u16>> {
    let mut any_read = false;
    let mut ports = HashSet::new();
    for f in ["/proc/net/tcp", "/proc/net/tcp6"] {
        if let Ok(txt) = std::fs::read_to_string(f) {
            any_read = true;
            for line in txt.lines().skip(1) {
                let fld: Vec<&str> = line.split_whitespace().collect();
                if fld.len() < 4 || fld[3] != "0A" {
                    continue;
                }
                if let Some(p) = fld[1].rsplit(':').next().and_then(|h| u16::from_str_radix(h, 16).ok())
                {
                    ports.insert(p);
                }
            }
        }
    }
    if any_read {
        Some(ports)
    } else {
        None
    }
}

/// `installer._port_listening(port)` — the table answer, with the 0.35 s
/// connect python falls back to. Fresh every call: this route's wait loop asks
/// with ttl=0 semantics ("ask now"), and a stale-3 s answer only ever delays
/// the loop, never changes the message.
fn port_listening(port: u16) -> bool {
    if let Some(ports) = listening_ports() {
        return ports.contains(&port);
    }
    probe_connect(port)
}

fn probe_connect(port: u16) -> bool {
    let Ok(addrs) = ("127.0.0.1", port).to_socket_addrs() else {
        return false;
    };
    match addrs.into_iter().next() {
        Some(a) => TcpStream::connect_timeout(&a, Duration::from_millis(350)).is_ok(),
        None => false,
    }
}

/// `_port_holder_pids(port)` — pids owning a LISTEN socket on that port.
fn port_holder_pids(port: u16) -> Vec<u32> {
    let want: HashSet<u64> = media_track::listen_inodes()
        .into_iter()
        .filter(|(_, p)| *p == port)
        .map(|(i, _)| i)
        .collect();
    if want.is_empty() {
        return Vec::new();
    }
    let mut out = Vec::new();
    let Ok(rd) = std::fs::read_dir("/proc") else {
        return out;
    };
    for ent in rd.flatten() {
        let Ok(pid) = ent.file_name().to_string_lossy().parse::<u32>() else {
            continue;
        };
        if media_track::socket_inodes_of(pid)
            .iter()
            .any(|i| want.contains(i))
        {
            out.push(pid);
        }
    }
    out.sort();
    out.dedup();
    out
}

/// app.py:17524 `_find_media_backend_pids` — listeners whose cmdline contains a
/// tell, plus every process whose argv `tell_matches`, plus (only when both
/// scans came up empty and the port is answering) whoever holds the port.
/// The whole body is `try/except Exception` in python: a scan that cannot be
/// read yields "nothing found", not an error.
fn find_media_backend_pids(slug: &str, port: i64) -> BTreeSet<u32> {
    let mut pids: BTreeSet<u32> = BTreeSet::new();
    let tells = tells_for(slug);
    if !tells.is_empty() {
        let listeners = media_track::listen_inodes();
        if !listeners.is_empty() {
            let inodes: HashSet<u64> = listeners.keys().copied().collect();
            for (pid, cmd) in procs::proc_snapshot_fresh() {
                if media_track::socket_inodes_of(pid)
                    .iter()
                    .any(|i| inodes.contains(i))
                    && tells.iter().any(|t| cmd.contains(t))
                {
                    pids.insert(pid);
                }
            }
        }
    }
    let me = std::process::id();
    for (pid, argv) in proc_argvs() {
        if pid != me && tell_matches(&argv, slug) {
            pids.insert(pid);
        }
    }
    // installer.LAUNCHED_MEDIA_PIDS.get(slug) — the pid THIS process's Start
    // launched. It only ever adds a process the two scans could not see (a
    // port-less backend whose argv matches no tell, i.e. Fugue); a dead entry is
    // dropped exactly as python's pid_exists check drops it.
    if let Some(pid) = launched_media_pid(slug) {
        pids.insert(pid);
    }
    if port > 0 && pids.is_empty() && port_listening(port as u16) {
        pids.extend(port_holder_pids(port as u16));
    }
    pids
}

// -------------------------------------------------------------------- route

/// `POST /api/media/backend/stop` (app.py:17738). Body `{slug}`; unknown slug
/// and "not running" are both 400 with the python message text.
pub async fn handle_media_backend_stop(
    State(proxy_engine): State<proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy_engine, &headers, peer).await {
        return deny;
    }
    if !activated() {
        return forward_stop(proxy_engine, peer, &headers, body).await;
    }
    // request.get_json(silent=True) or {} — and note what `or {}` does NOT
    // cover: a body that parses to a truthy non-dict (5, "x", [1], true) stays
    // as-is, and `.get` on it raises AttributeError, i.e. Flask's crash page.
    let parsed: Option<Value> = serde_json::from_slice(&body).ok();
    let obj: Option<Value> = match parsed {
        None => Some(json!({})),
        Some(v) => {
            let truthy = match &v {
                Value::Null => false,
                Value::Bool(b) => *b,
                Value::Number(n) => n.as_f64() != Some(0.0),
                Value::String(s) => !s.is_empty(),
                Value::Array(a) => !a.is_empty(),
                Value::Object(_) => true,
            };
            if !truthy {
                Some(json!({})) // `or {}` covers the falsy body
            } else if matches!(v, Value::Object(_)) {
                Some(v)
            } else {
                None // truthy non-dict: `.get` on it is an AttributeError
            }
        }
    };
    let obj = match obj {
        Some(o) => o,
        None => return crash_envelope("AttributeError"),
    };
    let slug = match slug_key(obj.get("slug")) {
        Ok(s) => s,
        // unhashable key: python's `MEDIA_BACKENDS.get([...])` never answers.
        Err(_) => return crash_envelope("TypeError"),
    };
    let slug = slug.as_str();

    if slug == MEDIA_STOP_RELAY_SLUG {
        // The keepalive suppression lives in the Flask process — see the note
        // at the top of this module.
        return forward_stop(proxy_engine, peer, &headers, body).await;
    }

    let Some((name, port)) = spec(slug) else {
        return json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false, "message": format!("unknown media backend: {slug}")}),
        );
    };

    let slug_owned = slug.to_string();
    let pids = tokio::task::spawn_blocking(move || find_media_backend_pids(&slug_owned, port))
        .await
        .unwrap_or_default();
    if pids.is_empty() {
        return json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false, "message": format!("{name} is not running")}),
        );
    }
    // app.py:17748 — the launched entry is dropped once the stop is accepted,
    // before the kills: a Stop that lands must not leave the card pointing at a
    // pid it is about to kill.
    forget_media_launch(slug);

    // for pid in pids: os.kill(pid, SIGTERM) — ProcessLookupError is a shrug,
    // any other OSError (EPERM) escapes the handler and Flask answers its
    // crash envelope.
    for pid in &pids {
        let rc = unsafe { libc::kill(*pid as libc::pid_t, libc::SIGTERM) };
        if rc == 0 {
            continue;
        }
        let err = std::io::Error::last_os_error();
        match err.raw_os_error() {
            Some(libc::ESRCH) => {} // already exited between scan and kill
            _ => return crash_envelope("PermissionError"),
        }
    }

    if port > 0 {
        let deadline = Instant::now() + Duration::from_secs(8);
        while Instant::now() < deadline && port_listening(port as u16) {
            tokio::time::sleep(Duration::from_millis(500)).await;
        }
    }
    // whatever this shell launched and just terminated is reaped here, so the
    // process table does not accumulate defunct entries (see MEDIA_CHILDREN)
    reap_media_children();

    // f'{spec["name"]} stopped (pids {sorted(pids)})' — the LIST repr of the
    // pids python found, which is the set BEFORE the kills (a pid that had
    // already exited is still in it, exactly like python's ProcessLookupError
    // branch keeping it in the set).
    let listed: Vec<String> = pids.iter().map(|p| p.to_string()).collect();
    json_status(
        StatusCode::OK,
        json!({"success": true, "message": format!("{name} stopped (pids [{}])", listed.join(", "))}),
    )
}

/// Relay the Stop (flag off, or the litellm branch). Rebuilt rather than
/// forwarded because the slug — inside the body — picks the path, so the body
/// is already in hand. `wall::gate_headers` is what keeps the Flask gate's
/// locality check working on the way back (it carries the auth headers and
/// marks our peer in X-Forwarded-For).
async fn forward_stop(
    proxy_engine: proxy::Proxy,
    peer: SocketAddr,
    headers: &HeaderMap,
    body: Bytes,
) -> Response {
    let mut hs = wall::gate_headers(headers, peer);
    hs.push(("content-type", "application/json".to_string()));
    match proxy_engine
        .relay(
            "/api/media/backend/stop",
            reqwest::Method::POST,
            hs,
            Some(body.to_vec()),
        )
        .await
    {
        Ok((status, bytes, ctype)) => Response::builder()
            .status(status)
            .header(axum::http::header::CONTENT_TYPE, ctype)
            .body(axum::body::Body::from(bytes))
            .unwrap_or_else(|_| {
                json_status(
                    StatusCode::BAD_GATEWAY,
                    json!({"success": false, "message": "manager backend unreachable"}),
                )
            }),
        Err(_) => json_status(
            StatusCode::BAD_GATEWAY,
            json!({"success": false, "message": "manager backend unreachable"}),
        ),
    }
}

/// `slug = body.get('slug') or ''` followed by `MEDIA_BACKENDS.get(slug)`.
///
/// The `or ''` swallows every FALSY value (missing, null, false, 0, "", [], {}),
/// so those all become the empty string and answer 'unknown media backend: '.
/// A truthy string is itself; a truthy number/bool is what python's f-string
/// would print (5 -> '5', 5.0 -> '5.0', true -> 'True'). A truthy list or dict
/// never gets that far: it goes into `dict.get(...)` and raises
/// `TypeError: unhashable type`, which Flask turns into its crash page — so
/// this returns Err and the caller answers the envelope, not a 400.
fn slug_key(value: Option<&Value>) -> Result<String, ()> {
    match value {
        None | Some(Value::Null) => Ok(String::new()),
        Some(Value::Bool(b)) => {
            if *b {
                Ok("True".to_string())
            } else {
                Ok(String::new())
            }
        }
        Some(Value::Number(n)) => {
            let f = n.as_f64().unwrap_or(0.0);
            if f == 0.0 {
                Ok(String::new())
            } else {
                Ok(py_repr(&Value::Number(n.clone())))
            }
        }
        Some(Value::String(s)) => Ok(s.clone()),
        Some(Value::Array(a)) if a.is_empty() => Ok(String::new()),
        Some(Value::Object(m)) if m.is_empty() => Ok(String::new()),
        Some(Value::Array(_)) | Some(Value::Object(_)) => Err(()),
    }
}

/// python's str() of a parsed JSON value — the shape that lands in the
/// 'unknown media backend: …' message when a client posts something silly.
fn py_repr(value: &Value) -> String {
    match value {
        Value::Null => "None".to_string(),
        Value::Bool(b) => if *b { "True".to_string() } else { "False".to_string() },
        Value::Number(n) => n.to_string(),
        Value::String(s) => format!("'{}'", s.replace('\\', "\\\\").replace('\'', "\\'")),
        Value::Array(a) => format!(
            "[{}]",
            a.iter().map(py_repr).collect::<Vec<_>>().join(", ")
        ),
        Value::Object(m) => format!(
            "{{{}}}",
            m.iter()
                .map(|(k, v)| format!("'{}': {}", k, py_repr(v)))
                .collect::<Vec<_>>()
                .join(", ")
        ),
    }
}

// ==================================================================================
// Start: the launch half of the card
// ==================================================================================

use std::collections::HashMap;
use std::ffi::CStr;
use std::fs::OpenOptions;
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::sync::{Mutex, OnceLock};

use crate::basalt;
use crate::config_write::py_dump_opts;
use crate::inst_probe::{detect_media_backend, exe_name, home, host_gpu_vendor};
use crate::installer_jobs::media_models_dir;
use crate::model_catalog_gen::{MediaEntry, MEDIA_MODELS};

/// Start keeps its own relay-through for the same slug Stop does, so the two
/// halves of one card cannot disagree about who answers.
pub const MEDIA_START_RELAY_SLUG: &str = "litellm";

// --------------------------------------------------------------------------------
// app.py:17631 — the two dicts Start writes.
//
// Readers: `installer._media_backend_running` (installer.py:7205, the card's
// running badge) and `_proc_started` (installer.py:7121, the generation-count
// baseline). Both read the pair, so a pid recorded without its start stamp would
// make the card count a relaunch that never happened. media_track.rs documented
// these as permanently empty; this module is what makes them not.
//
// Scope: python's keepalive rail also writes the *litellm* entry (app.py:9300),
// and litellm's Start relays (MEDIA_START_RELAY_SLUG), so the shell's copy only
// ever holds a slug the shell itself launched.
// --------------------------------------------------------------------------------

fn launched_pids() -> &'static Mutex<HashMap<String, u32>> {
    static M: OnceLock<Mutex<HashMap<String, u32>>> = OnceLock::new();
    M.get_or_init(|| Mutex::new(HashMap::new()))
}

fn run_since() -> &'static Mutex<HashMap<String, f64>> {
    static M: OnceLock<Mutex<HashMap<String, f64>>> = OnceLock::new();
    M.get_or_init(|| Mutex::new(HashMap::new()))
}

fn lock_map<T>(m: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    m.lock().unwrap_or_else(|p| p.into_inner())
}

fn now_epoch() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// `installer._proc_started` (installer.py:7121) takes the launched pid only
/// while it is still alive and drops it from the dict when it is not — that
/// prune is how `_media_backend_running` (installer.py:7205) stops reporting a
/// dead backend. `psutil.pid_exists` also answers yes for a process owned by
/// someone else, which is `kill(pid, 0)` failing with EPERM.
pub(crate) fn launched_media_pid(slug: &str) -> Option<u32> {
    let mut m = lock_map(launched_pids());
    let pid = match m.get(slug) {
        Some(p) => *p,
        None => return None,
    };
    if pid_alive(pid) {
        Some(pid)
    } else {
        m.remove(slug);
        None
    }
}

fn pid_alive(pid: u32) -> bool {
    if unsafe { libc::kill(pid as libc::pid_t, 0) } == 0 {
        return true;
    }
    std::io::Error::last_os_error().raw_os_error() == Some(libc::EPERM)
}

/// Start records the pair (app.py:17681-82); Stop drops the pid (:17775) and
/// keeps the stamp, exactly as python's `pop(slug, None)` does.
fn note_media_launch(slug: &str, pid: u32) {
    lock_map(run_since()).insert(slug.to_string(), now_epoch());
    lock_map(launched_pids()).insert(slug.to_string(), pid);
}

pub(crate) fn forget_media_launch(slug: &str) {
    lock_map(launched_pids()).remove(slug);
}

/// The MEDIA_RUN_SINCE branch of `installer._proc_started` — the baseline the
/// status card compares each candidate's start time against.
pub(crate) fn media_run_base(slug: &str) -> Option<f64> {
    lock_map(run_since()).get(slug).copied()
}

// --------------------------------------------------------------------------------
// Which catalog model a start uses
// --------------------------------------------------------------------------------

/// `installer.list_media_models(slug)` (installer.py:6738) reduced to what Start
/// decides on: the catalog order and each entry's `downloaded` flag.
///
/// What is NOT here is deliberate: the listing's side effect,
/// `media_hub_rebuild_throttled`, only rewrites ~/media-models, a derived
/// symlink view of the per-backend model dirs. It can never change whether a
/// model is in the backend's OWN models dir, which is the only thing Start's
/// decision reads. The rebuild stays with the catalog route.
fn downloaded_models(slug: &str) -> Vec<&'static str> {
    match media_models_dir(slug) {
        Some(dir) => downloaded_in(slug, &dir, &home().join(".local/share/local-ai/models")),
        None => Vec::new(),
    }
}

/// The same decision against explicit directories, so the rules are testable
/// without moving the whole backend tree.
fn downloaded_in(slug: &str, dir: &Path, localai_dir: &Path) -> Vec<&'static str> {
    let Some(group) = MEDIA_MODELS.iter().find(|g| g.slug == slug) else {
        return Vec::new();
    };
    let mut on_disk = HashSet::new();
    walk_names(dir, &mut on_disk);
    group
        .models
        .iter()
        .filter(|(_, e)| entry_downloaded(e, dir, localai_dir, &on_disk))
        .map(|(ms, _)| *ms)
        .collect()
}

/// `Path(dir).rglob('*')` reduced to the set of basenames that can count as
/// downloaded: every entry at any depth whose name does not start with '.',
/// resolved through symlinks (pathlib counts a symlinked file or dir because
/// `is_file()`/`is_dir()` follow it, and it still descends into hidden dirs —
/// the '.' filter only drops the entry, not the recursion).
fn walk_names(dir: &Path, out: &mut HashSet<String>) {
    let Ok(rd) = std::fs::read_dir(dir) else {
        return;
    };
    for entry in rd.flatten() {
        let name = entry.file_name().to_string_lossy().into_owned();
        if entry.file_type().map(|t| t.is_dir()).unwrap_or(false) {
            walk_names(&entry.path(), out);
        }
        if name.starts_with('.') {
            continue;
        }
        match entry.path().metadata() {
            Ok(md) if md.is_file() || md.is_dir() => {
                out.insert(name.to_lowercase());
            }
            _ => {}
        }
    }
}

/// `installed` per entry: gallery models are LocalAI's own business,
/// `managed: False` entries are not tracked, everything else needs every
/// `files` dest present.
fn entry_downloaded(
    e: &MediaEntry,
    dir: &Path,
    localai_dir: &Path,
    on_disk: &HashSet<String>,
) -> bool {
    if let Some(g) = e.gallery {
        let g = g.to_lowercase();
        for gd in [dir.join("models"), localai_dir.to_path_buf()] {
            if !gd.is_dir() {
                continue;
            }
            if let Ok(rd) = std::fs::read_dir(&gd) {
                for entry in rd.flatten() {
                    let n = entry.file_name().to_string_lossy().to_lowercase();
                    if n.ends_with(".yaml") && n.starts_with(&g) {
                        return true;
                    }
                }
            }
        }
        return false;
    }
    if e.managed == Some(false) {
        return false;
    }
    if !dir.is_dir() {
        return false;
    }
    e.files
        .iter()
        .all(|(_, _, dest)| on_disk.contains(&base_name(dest).to_lowercase()))
}

fn base_name(p: &str) -> &str {
    match p.rsplit('/').next() {
        Some(b) if !b.is_empty() => b,
        _ => p,
    }
}

/// `installer.media_model_launch_path` (installer.py:6213) — the artifact Start
/// launches for a catalog entry: `launch` when the entry has one, else the LAST
/// `files` dest. `launch` now rides the generated table; the tail is the rule
/// the installer itself uses.
fn model_launch_path(slug: &str, ms: &str) -> Option<PathBuf> {
    model_launch_path_in(slug, ms, &media_models_dir(slug)?)
}

fn model_launch_path_in(slug: &str, ms: &str, dir: &Path) -> Option<PathBuf> {
    let group = MEDIA_MODELS.iter().find(|g| g.slug == slug)?;
    let entry = &group.models.iter().find(|(s, _)| *s == ms)?.1;
    let last = entry.files.last()?;
    let rel = entry.launch.unwrap_or(last.2);
    Some(dir.join(rel))
}

// --------------------------------------------------------------------------------
// app.py:_media_backend_cmd (app.py:17372) — what argv starts each card
// --------------------------------------------------------------------------------

/// (argv, cwd, extra env) — the three things the launch line needs. `None` where
/// python returns `(None, None, None)`: the route then answers "launch command
/// not found".
struct LaunchCmd {
    argv: Vec<String>,
    cwd: PathBuf,
    env: Vec<(String, String)>,
}

/// `pc.venv_bin` (portability.py:171) on POSIX: `<venv>/bin/<base>`.
fn venv_bin(venv_dir: &Path, base: &str) -> PathBuf {
    venv_dir.join("bin").join(base)
}

fn media_backend_cmd(slug: &str, d: &Path, port: i64, model: Option<&Path>) -> Option<LaunchCmd> {
    let ms = || model.map(|p| p.display().to_string()).unwrap_or_default();
    match slug {
        "invokeai" => Some(LaunchCmd {
            argv: vec![
                venv_bin(&d.join(".venv"), "invokeai-web").display().to_string(),
                "--root".into(),
                d.display().to_string(),
                "--host".into(),
                "127.0.0.1".into(),
                port.to_string(),
            ],
            cwd: d.into(),
            env: Vec::new(),
        }),
        "wangp" => Some(LaunchCmd {
            argv: vec![
                venv_bin(&d.join(".venv"), "python").display().to_string(),
                d.join("wgp.py").display().to_string(),
                "--server_port".into(),
                port.to_string(),
            ],
            cwd: d.into(),
            env: vec![("GRADIO_SERVER_NAME".into(), "127.0.0.1".into())],
        }),
        "acestep" => Some(LaunchCmd {
            argv: vec![
                venv_bin(&d.join(".venv"), "acestep").display().to_string(),
                "--server_port".into(),
                port.to_string(),
            ],
            cwd: d.into(),
            env: vec![("GRADIO_SERVER_NAME".into(), "127.0.0.1".into())],
        }),
        "localai" => Some(LaunchCmd {
            // loader.py:113 installs `local-ai` in the home dir and puts it in
            // PATH; loader.sh puts it in the dir. exe_name covers the .exe case.
            argv: vec![
                d.join(exe_name("local-ai")).display().to_string(),
                "--address".into(),
                format!("127.0.0.1:{port}"),
            ],
            cwd: d.into(),
            env: vec![("LOCALAI_MODULES".into(), "all".into())],
        }),
        "litellm" => {
            // Unreachable in the shell: this slug relays before any launch work
            // (MEDIA_START_RELAY_SLUG) because the router writer and the
            // keepalive rail both live in Flask. Pinned by
            // litellm_start_relays_before_any_launch_work.
            None
        }
        "musicgpt" => {
            let mut argv = vec![
                d.join("musicgpt").display().to_string(),
                "--ui-port".into(),
                port.to_string(),
                "--ui-no-open".into(),
            ];
            if gpu_is_nvidia() {
                argv.push("--gpu".into());
            }
            Some(LaunchCmd { argv, cwd: d.into(), env: Vec::new() })
        }
        "fugue" => {
            // The card's Install button downloads Fugurea's official AppImage and
            // renames it to `<install_dir>/fugue`; a hand-placed .AppImage keeps
            // its name, so glob for that too (last sorted wins, as python does).
            let appimg = {
                let plain = d.join("fugue");
                if plain.exists() {
                    plain
                } else {
                    let mut cands: Vec<PathBuf> = Vec::new();
                    if let Ok(rd) = std::fs::read_dir(d) {
                        for entry in rd.flatten() {
                            let n = entry.file_name().to_string_lossy().into_owned();
                            if n.starts_with("Fugue") && n.ends_with(".AppImage") {
                                cands.push(entry.path());
                            }
                        }
                    }
                    cands.sort();
                    match cands.pop() {
                        Some(p) => p,
                        None => return None,
                    }
                }
            };
            // A GUI AppImage: it needs the desktop session's DISPLAY/XAUTHORITY
            // (the service unit has none) and FUSE, falling back to
            // self-extraction when /dev/fuse is missing.
            let mut env = desktop_session_env();
            let mut args = vec![appimg.display().to_string()];
            if appimg.extension().map(|e| e == "AppImage").unwrap_or(false)
                && !Path::new("/dev/fuse").exists()
            {
                args.push("--appimage-extract-and-run".into());
            }
            // The generation helper (CUDA/Vulkan tarball) has to be a runnable
            // FILE; app.py:17444-17459 searches the install dir and
            // ~/.local/share/fugue/helper for `fugue-helper*` in either shipped
            // shape and takes the last match, so the XDG install wins.
            if let Some(h) = helper_path(d, &home().join(".local/share/fugue/helper")) {
                env.push(("FUGUE_HELPER".into(), h.display().to_string()));
            }
            Some(LaunchCmd { argv: args, cwd: d.into(), env })
        }
        "diffrhythm" => None, // scripts-only; the route 400s it before asking
        "sglang" => {
            let mut env = Vec::new();
            // The ROCm wheel needs AMD's aiter kernels; without them (or on a
            // non-AMD card) the launch dies at import unless SGLANG_USE_AITER is
            // off. The venv's activate already exports it, but a service spawn
            // does not source activate.
            if !gpu_is_nvidia() && Path::new("/opt/rocm").exists() {
                env.push(("SGLANG_USE_AITER".into(), "0".into()));
            }
            Some(LaunchCmd {
                argv: vec![
                    venv_bin(&d.join(".venv"), "sglang").display().to_string(),
                    "serve".into(),
                    "--model-path".into(),
                    ms(),
                    "--host".into(),
                    "127.0.0.1".into(),
                    port.to_string(),
                ],
                cwd: d.into(),
                env,
            })
        }
        "tensorrt" => Some(LaunchCmd {
            argv: vec![
                venv_bin(&d.join(".venv"), "trtllm-serve").display().to_string(),
                ms(),
                "--port".into(),
                port.to_string(),
            ],
            cwd: d.into(),
            env: Vec::new(),
        }),
        "koboldcpp" => {
            let cuda = d.join(exe_name("koboldcpp"));
            let cpu = d.join(exe_name("koboldcpp-nocuda"));
            let mut argv = if !cuda.exists() && cpu.exists() {
                vec![cpu.display().to_string(), "--usevulkan".into()]
            } else {
                vec![cuda.display().to_string()]
            };
            argv.push("--model".into());
            argv.push(ms());
            argv.push("--port".into());
            argv.push(port.to_string());
            Some(LaunchCmd { argv, cwd: d.into(), env: Vec::new() })
        }
        "llamafile" => Some(LaunchCmd {
            // A .run llamafile is self-extracting: it serves its bundled model and
            // needs no --model. -ngl 999 = full offload, which also makes it
            // refuse to fall back to CPU silently if ROCm init fails.
            argv: vec![
                d.join(exe_name("llamafile")).display().to_string(),
                "-m".into(),
                ms(),
                "--port".into(),
                port.to_string(),
                "-ngl".into(),
                "999".into(),
                "--host".into(),
                "127.0.0.1".into(),
            ],
            cwd: d.into(),
            env: Vec::new(),
        }),
        "basalt" => {
            // basalt serve --config. The pack is the path the card chose, else the
            // first sorted *.basalt in the models dir; the options come from
            // basalt_models.json so the card's knobs apply to the run.
            // installer.media_models_dir('basalt') is the install dir's models
            // subdir (the layout table says sub='models'), and `d` IS that install
            // dir here — spelled from `d` so the branch is testable.
            let mdir = d.join("models");
            let pack = match model {
                Some(m) => m.to_path_buf(),
                None => {
                    let mut found: Vec<PathBuf> = Vec::new();
                    if let Ok(rd) = std::fs::read_dir(&mdir) {
                        for entry in rd.flatten() {
                            if entry.file_name().to_string_lossy().ends_with(".basalt") {
                                found.push(entry.path());
                            }
                        }
                    }
                    found.sort();
                    found.into_iter().next()?
                }
            };
            let exe = {
                let cand = d.join("bin").join(exe_name("basalt"));
                if cand.exists() {
                    cand
                } else {
                    d.join(exe_name("basalt"))
                }
            };
            let mut entry = Map::new();
            entry.insert("model".into(), json!(pack.display().to_string()));
            let pack_name = base_name(&pack.display().to_string()).to_string();
            if let Value::Object(opts) = basalt::load_options(d, &pack_name) {
                for (k, v) in opts {
                    entry.insert(k, v);
                }
            }
            let mut server = Map::new();
            server.insert("port".into(), json!(port));
            let conf = json!({
                "version": 2,
                "models": [Value::Object(entry)],
                "server": Value::Object(server),
            });
            // app.py rewrites basalt_config.json on every start, so a Stop +
            // Start picks up option edits.
            std::fs::write(d.join("basalt_config.json"), py_dump_opts(&conf, 2, true)).ok()?;
            Some(LaunchCmd {
                argv: vec![
                    exe.display().to_string(),
                    "serve".into(),
                    "--config".into(),
                    d.join("basalt_config.json").display().to_string(),
                ],
                cwd: d.into(),
                env: Vec::new(),
            })
        }
        _ => None,
    }
}

// --------------------------------------------------------------------------------
// POST /api/media/backend/start
// --------------------------------------------------------------------------------

/// The child's environment: app.py:17617-17623 copies the Manager's own env,
/// drops the Python-path variables, then sets the GPU pin. Dropping PYTHONPATH
/// is not cosmetic — a backend venv that inherits the Manager's PYTHONPATH gets
/// another build's stdlib and dies at import ('Could not import runpy').
fn child_env(gpu: i64, extras: &[(String, String)]) -> Vec<(String, String)> {
    let mut env = drop_python_vars(std::env::vars());
    env.push(("HIP_VISIBLE_DEVICES".into(), gpu.to_string()));
    env.push(("CUDA_VISIBLE_DEVICES".into(), gpu.to_string()));
    env.extend(extras.iter().cloned());
    env
}

fn drop_python_vars(vars: impl Iterator<Item = (String, String)>) -> Vec<(String, String)> {
    vars.filter(|(k, _)| !matches!(k.as_str(), "PYTHONPATH" | "VIRTUAL_ENV" | "PYTHONUNBUFFERED"))
        .collect()
}

/// CPython's Popen message is what the 500 body quotes verbatim:
/// `[Errno 2] No such file or directory: '<argv0>'`.
fn popen_error_text(e: &std::io::Error, prog: &str) -> String {
    match e.raw_os_error() {
        Some(errno) => {
            let msg = unsafe { CStr::from_ptr(libc::strerror(errno)) }.to_string_lossy().into_owned();
            format!("[Errno {errno}] {msg}: '{prog}'")
        }
        None => e.to_string(),
    }
}

pub async fn handle_media_backend_start(
    State(proxy_engine): State<proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy_engine, &headers, peer).await {
        return deny;
    }
    if !activated() {
        return forward_start(proxy_engine, peer, &headers, body).await;
    }
    // Same body semantics as Stop: `get_json(silent=True) or {}` covers the
    // unparsable and the falsy; a truthy non-dict body stays as-is and `.get` on
    // it is an AttributeError, i.e. Flask's crash page.
    let parsed: Option<Value> = serde_json::from_slice(&body).ok();
    let obj: Option<Value> = match parsed {
        None => Some(json!({})),
        Some(v) => {
            let truthy = match &v {
                Value::Null => false,
                Value::Bool(b) => *b,
                Value::Number(n) => n.as_f64() != Some(0.0),
                Value::String(s) => !s.is_empty(),
                Value::Array(a) => !a.is_empty(),
                Value::Object(_) => true,
            };
            if !truthy {
                Some(json!({}))
            } else if matches!(v, Value::Object(_)) {
                Some(v)
            } else {
                None
            }
        }
    };
    let obj = match obj {
        Some(o) => o,
        None => return crash_envelope("AttributeError"),
    };
    let slug = match slug_key(obj.get("slug")) {
        Ok(s) => s,
        Err(_) => return crash_envelope("TypeError"),
    };

    if slug == MEDIA_START_RELAY_SLUG {
        // The router write and the keepalive re-arm both live in Flask.
        return forward_start(proxy_engine, peer, &headers, body).await;
    }
    let Some((name, port)) = spec(&slug) else {
        return json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false, "message": format!("unknown media backend: {slug}")}),
        );
    };

    let det = detect_media_backend(&slug);
    if det.get("installed").and_then(Value::as_bool) != Some(true) {
        return json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false,
                   "message": format!("{name} is not installed — use its Backend Installers card first")}),
        );
    }
    if slug == "diffrhythm" {
        return json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false, "message": "DiffRhythm has no server — run its inference scripts"}),
        );
    }
    // body.get('gpu'): python wants a real int (bool and float are rejected) and
    // clamps negatives; anything else is 0.
    let gpu = match obj.get("gpu") {
        Some(Value::Number(n)) if n.is_i64() => {
            let v = n.as_i64().unwrap_or(0);
            if v < 0 {
                0
            } else {
                v
            }
        }
        _ => 0,
    };
    let d = PathBuf::from(det.get("dir").and_then(Value::as_str).unwrap_or(""));

    // LLM-serving backends need a concrete model artifact; the default is the
    // first downloaded catalog entry and body.model picks another.
    let mut model: Option<PathBuf> = None;
    if MEDIA_BACKEND_LLM.iter().any(|(s, l)| *s == slug && *l) {
        let dl = downloaded_models(&slug);
        if dl.is_empty() {
            return json_status(
                StatusCode::BAD_REQUEST,
                json!({"success": false,
                       "message": format!("{name} needs a model — download one in its installer card first")}),
            );
        }
        let want = match obj.get("model") {
            Some(Value::String(s)) => Some(s.clone()),
            _ => None,
        };
        let ms = match &want {
            Some(w) if dl.contains(&w.as_str()) => w.clone(),
            _ => dl[0].to_string(),
        };
        match model_launch_path(&slug, &ms) {
            Some(p) if p.exists() => model = Some(p),
            _ => {
                return json_status(
                    StatusCode::BAD_REQUEST,
                    json!({"success": false, "message": "Selected model not found on disk"}),
                )
            }
        }
    }

    let Some(cmd) = media_backend_cmd(&slug, &d, port, model.as_deref()) else {
        return json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false, "message": format!("{name} launch command not found")}),
        );
    };

    if port != 0 && port_listening(port as u16) {
        return json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false, "message": format!("Port {port} is already in use — stop the holder first")}),
        );
    }

    // Environment: a copy of this process's, with the GPU pin set, then
    // anything that would bend the target's interpreter toward the Manager's own
    // venv removed, then the branch's extras on top. PYTHONPATH is the sharp
    // one: with it set the venv python gets a different build's stdlib and dies
    // at import ('Could not import runpy').
    let slug_for_launch = slug.clone();
    let spawned = tokio::task::spawn_blocking(move || {
        let env = child_env(gpu, &cmd.env);
        launch_media(&cmd, &env, &slug_for_launch)
    })
    .await;
    let pid = match spawned {
        Ok(Ok(pid)) => pid,
        Ok(Err(msg)) => {
            return json_status(
                StatusCode::INTERNAL_SERVER_ERROR,
                json!({"success": false, "message": format!("Failed to launch {name}: {msg}")}),
            )
        }
        Err(e) => {
            return json_status(
                StatusCode::INTERNAL_SERVER_ERROR,
                json!({"success": false, "message": format!("Failed to launch {name}: {e}")}),
            )
        }
    };

    note_media_launch(&slug, pid);

    // gpu defaults to 0, so a box with no GPU was told "starting on GPU 0"
    // while its own status row said vendor cpu. Name the stack the box has; the
    // exported index stays.
    let mut where_ = format!("GPU {gpu}");
    if !matches!(host_gpu_vendor().as_str(), "amd" | "nvidia" | "intel") {
        where_ = "CPU".into();
    }
    json_status(
        StatusCode::OK,
        json!({
            "success": true,
            "pid": pid,
            "gpu": gpu,
            "url": if port != 0 { json!(format!("http://127.0.0.1:{port}/")) } else { Value::Null },
            "message": format!("{name} starting on {where_} (pid {pid}) — give it a few seconds"),
        }),
    )
}

/// python's `subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT, env=env,
/// cwd=cwd, **pc.detached_kwargs())`. On POSIX the detached kwargs are
/// `start_new_session=True` — setsid — which is what keeps the backend alive
/// across a Manager restart (Stop finds it by tell, not by the pid). `env=` in
/// python fully replaces the inherited environment, hence `env_clear`.
fn launch_media(cmd: &LaunchCmd, env: &[(String, String)], slug: &str) -> Result<u32, String> {
    let log_dir = home().join("logs");
    let _ = std::fs::create_dir_all(&log_dir); // mkdir(exist_ok=True), errors ignored
    let log_file = log_dir.join(format!("{slug}.log"));
    let logf = match OpenOptions::new().append(true).create(true).open(&log_file) {
        Ok(f) => f,
        Err(e) => return Err(popen_error_text(&e, &log_file.display().to_string())),
    };
    // stderr=subprocess.STDOUT is an fd dup, which is what try_clone gives.
    let logf2 = match logf.try_clone() {
        Ok(f) => f,
        Err(e) => return Err(popen_error_text(&e, &log_file.display().to_string())),
    };
    let mut c = Command::new(&cmd.argv[0]);
    c.args(&cmd.argv[1..])
        .current_dir(&cmd.cwd)
        .env_clear()
        .envs(env.iter().cloned())
        .stdout(Stdio::from(logf2))
        .stderr(Stdio::from(logf));
    unsafe {
        c.pre_exec(|| {
            libc::setsid();
            Ok(())
        });
    }
    reap_media_children();
    match c.spawn() {
        Ok(child) => {
            let pid = child.id();
            lock_map(MEDIA_CHILDREN.get_or_init(|| Mutex::new(Vec::new()))).push(child);
            Ok(pid)
        }
        Err(e) => Err(popen_error_text(&e, &cmd.argv[0])),
    }
}

/// Launched backends whose exit status nobody asked for. python drops its
/// `Popen` object and CPython's finalizer reaps it; a dropped Rust `Child`
/// leaves the entry in the process table as a zombie for the whole life of the
/// shell, so the handles live here and every media call drains the finished
/// ones. Bounded by the number of backends.
static MEDIA_CHILDREN: OnceLock<Mutex<Vec<std::process::Child>>> = OnceLock::new();

pub fn reap_media_children() {
    let v = MEDIA_CHILDREN.get_or_init(|| Mutex::new(Vec::new()));
    lock_map(v).retain_mut(|c| match c.try_wait() {
        Ok(Some(_)) => false, // reaped here
        Ok(None) => true,     // still running
        Err(_) => false,      // reaped somewhere else
    });
}

async fn forward_start(
    proxy_engine: proxy::Proxy,
    peer: SocketAddr,
    headers: &HeaderMap,
    body: Bytes,
) -> Response {
    let mut hs = wall::gate_headers(headers, peer);
    hs.push(("content-type", "application/json".to_string()));
    match proxy_engine
        .relay(
            "/api/media/backend/start",
            reqwest::Method::POST,
            hs,
            Some(body.to_vec()),
        )
        .await
    {
        Ok((status, bytes, ctype)) => Response::builder()
            .status(status)
            .header(axum::http::header::CONTENT_TYPE, ctype)
            .body(axum::body::Body::from(bytes))
            .unwrap_or_else(|_| {
                json_status(
                    StatusCode::BAD_GATEWAY,
                    json!({"success": false, "message": "manager backend unreachable"}),
                )
            }),
        Err(_) => json_status(
            StatusCode::BAD_GATEWAY,
            json!({"success": false, "message": "manager backend unreachable"}),
        ),
    }
}

/// app.py:17309 `_gpu_is_nvidia` — cached vendor probe. MusicGPT's --gpu flag is
/// CUDA-only and SGLang's AITER attention kernels are not Radeon-ready yet.
fn gpu_is_nvidia() -> bool {
    static CACHE: OnceLock<Mutex<Option<bool>>> = OnceLock::new();
    let m = CACHE.get_or_init(|| Mutex::new(None));
    {
        let g = lock_map(m);
        if let Some(v) = *g {
            return v;
        }
    }
    let v = crate::inst_probe::run_cmd(&["nvidia-smi", "-L"], 5).0 == 0;
    *lock_map(m) = Some(v);
    v
}

/// Fugue's generation helper (app.py:17444-17459). In each of the install dir
/// and `~/.local/share/fugue/helper`, an entry counts only when its NAME starts
/// with `fugue-helper` and it is one of the two shipped shapes: an executable
/// FILE, or a DIRECTORY whose own name repeats as a binary inside it
/// (`fugue-helper-vulkan-x86_64-linux/fugue-helper-vulkan`). The bare directory
/// never counts: an earlier pass handed execve the extracted tarball directory,
/// got EACCES, and Fugue reported "The Fugue helper could not be started:
/// execve: Permission denied" (burned, user launch test). Entries are sorted
/// and the LAST match across both directories wins, so upstream's XDG location
/// takes priority over a stale copy beside the AppImage.
fn helper_path(primary: &Path, xdg_dir: &Path) -> Option<PathBuf> {
    let mut helpers: Vec<PathBuf> = Vec::new();
    for dir in [primary.to_path_buf(), xdg_dir.to_path_buf()] {
        if !dir.is_dir() {
            continue;
        }
        let mut entries: Vec<PathBuf> = match std::fs::read_dir(&dir) {
            Ok(rd) => rd.flatten().map(|e| e.path()).collect(),
            Err(_) => continue,
        };
        // sorted(dd.iterdir()) -- python's order is what decides helpers[-1]
        entries.sort();
        for p in entries {
            let name = match p.file_name() {
                Some(n) => n.to_string_lossy().into_owned(),
                None => continue,
            };
            if !name.starts_with("fugue-helper") {
                continue;
            }
            if p.is_dir() {
                let inner = p.join(name);
                if inner.is_file() && exec_bit(&inner) {
                    helpers.push(inner);
                }
            } else if p.is_file() && exec_bit(&p) {
                helpers.push(p);
            }
        }
    }
    helpers.pop()
}

/// `stat(p).st_mode & 0o111` -- python's executable test for the helper file.
fn exec_bit(p: &Path) -> bool {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        match std::fs::metadata(p) {
            Ok(md) => md.permissions().mode() & 0o111 != 0,
            Err(_) => false,
        }
    }
    #[cfg(not(unix))]
    {
        p.is_file()
    }
}

/// app.py:17322 `_desktop_session_env` — DISPLAY/XAUTHORITY/WAYLAND_* for GUI
/// apps started from the Manager unit (which has no display env of its own),
/// lifted from the live graphical session's processes; compositors preferred.
fn desktop_session_env() -> Vec<(String, String)> {
    const KEYS: [&str; 8] = [
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "XAUTHORITY",
        "XDG_RUNTIME_DIR",
        "XDG_SESSION_TYPE",
        "HYPRLAND_INSTANCE_SIGNATURE",
        "SWAYSOCK",
        "WAYLAND_SOCKET",
    ];
    const COMPOSITORS: [&str; 8] =
        ["xwayland", "wayland", "sway", "hyprland", "xorg", "weston", "river", "labwc"];
    let uid = unsafe { libc::getuid() };
    let mut best: Vec<(String, String)> = Vec::new();
    let mut best_score = -1i64;
    let rd = match std::fs::read_dir("/proc") {
        Ok(rd) => rd,
        Err(_) => return best,
    };
    for entry in rd.flatten() {
        let pid = entry.file_name().to_string_lossy().into_owned();
        if pid.is_empty() || !pid.bytes().all(|b| b.is_ascii_digit()) {
            continue;
        }
        let status = match std::fs::read_to_string(format!("/proc/{pid}/status")) {
            Ok(s) => s,
            Err(_) => continue,
        };
        // python: status.split('Uid:', 1)[1].split()[0] as int
        let uid_field = match status.split_once("Uid:") {
            Some(rest) => rest.1.split_whitespace().next().unwrap_or("").to_string(),
            None => continue,
        };
        if uid_field.parse::<u32>().ok() != Some(uid) {
            continue;
        }
        let comm = match status.split_once("Name:") {
            Some(rest) => rest.1.split('\n').next().unwrap_or("").trim().to_lowercase(),
            None => String::new(),
        };
        let raw = match std::fs::read(format!("/proc/{pid}/environ")) {
            Ok(b) => b,
            Err(_) => continue,
        };
        let mut found: Vec<(String, String)> = Vec::new();
        for kv in raw.split(|b| *b == 0) {
            if let Some(i) = kv.iter().position(|b| *b == b'=') {
                let k = String::from_utf8_lossy(&kv[..i]).into_owned();
                if KEYS.contains(&k.as_str()) {
                    let v = String::from_utf8_lossy(&kv[i + 1..]).into_owned();
                    if !v.is_empty() {
                        found.push((k, v));
                    }
                }
            }
        }
        if !found.iter().any(|(k, _)| k == "DISPLAY" || k == "WAYLAND_DISPLAY") {
            continue;
        }
        let score = if COMPOSITORS.iter().any(|c| comm.contains(c)) { 3 } else { 1 };
        if score > best_score {
            best = found;
            best_score = score;
        }
    }
    best
}

#[cfg(test)]
mod tests {
    use super::*;

    fn argv(args: &[&str]) -> Vec<String> {
        args.iter().map(|s| s.to_string()).collect()
    }

    /// A copy of sleep under the backend's own name: the tell is argv[0], so a
    /// uniquely named process is the only honest way to test discovery.
    fn spawn_named(
        tag: &str,
        name: &str,
        extra: &[&str],
    ) -> (std::process::Child, std::path::PathBuf) {
        let dir = std::env::temp_dir().join(format!(
            "manager-media-stop-{}-{}",
            tag,
            std::process::id()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let exe = dir.join(name);
        // `yes` ignores its arguments and never exits, so the extra argv
        // elements stay exactly as written (sleep would reject 'serve').
        std::fs::copy("/usr/bin/yes", &exe).expect("copy yes");
        let mut cmd = std::process::Command::new(&exe);
        cmd.args(extra)
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null());
        // ETXTBSY is a real race here: with a dozen tests copying and exec'ing
        // the same source at once, the exec can land while the copy is still
        // being written back. It clears on its own.
        let mut child = None;
        for _ in 0..10 {
            match cmd.spawn() {
                Ok(c) => {
                    child = Some(c);
                    break;
                }
                Err(e) if e.raw_os_error() == Some(libc::ETXTBSY) => {
                    std::thread::sleep(std::time::Duration::from_millis(60));
                }
                Err(e) => panic!("spawn: {e}"),
            }
        }
        let child = child.expect("spawn");
        std::thread::sleep(std::time::Duration::from_millis(120));
        (child, dir)
    }

    #[test]
    fn one_word_tell_only_matches_the_executable() {
        // The bug the installer docstring records: a terminal whose command
        // merely mentions 'fugue' must not make the card say 'running'.
        assert!(tell_matches(&argv(&["/home/j/fugue/fugue", "--ui"]), "fugue"));
        assert!(!tell_matches(&argv(&["bash", "-c", "run fugue for me"]), "fugue"));
        assert!(!tell_matches(&argv(&["grep", "fugue", "log.txt"]), "fugue"));
    }

    #[test]
    fn space_tell_needs_the_exe_name_plus_the_rest_anywhere_in_argv() {
        // 'sglang serve' is the one two-word tell that has no arg-tell, so it
        // isolates the rule. head must EQUAL argv[0]'s basename — a path is
        // fine, an interpreter wrapping the phrase is not.
        assert!(tell_matches(
            &argv(&["/usr/local/bin/sglang", "serve", "--x"]),
            "sglang"
        ));
        assert!(!tell_matches(
            &argv(&["bash", "-c", "sglang serve --port 30000"]),
            "sglang"
        ));
        // The rest is a contiguous SLICE of argv[1:], so with a one-word rest
        // it may sit anywhere after the exe: python's tail[i:i+1] matches
        // 'sglang --flag serve' too. The exe-name equality is what carries the
        // precision, not adjacency.
        assert!(tell_matches(
            &argv(&["sglang", "--flag", "serve"]),
            "sglang"
        ));
        // ...but the other tell for the same slug is a plain substring of
        // argv[0], and no tell at all is a substring of an unrelated exe.
        assert!(tell_matches(
            &argv(&["/opt/sglang.launch_server", "--model", "x"]),
            "sglang"
        ));
        assert!(!tell_matches(&argv(&["sglangctl", "status"]), "sglang"));
        // Windows-style separators still yield the right basename.
        assert!(tell_matches(
            &argv(&["C:\\tools\\basalt\\basalt", "serve", "basalt_config.json"]),
            "basalt"
        ));
    }

    #[test]
    fn arg_tell_keeps_a_hand_started_backend_out() {
        // MEDIA_PROCESS_ARG_TELL adds basalt_config.json to the requirement —
        // the flag only the Manager's own Start passes.
        assert!(!tell_matches(&argv(&["basalt", "serve"]), "basalt"));
        assert!(tell_matches(
            &argv(&[
                "basalt",
                "serve",
                "--config",
                "/home/j/basalt/basalt_config.json"
            ]),
            "basalt"
        ));
        assert!(tell_matches(
            &argv(&["basalt", "serve", "basalt_config.json"]),
            "basalt"
        ));
        // A slug with no arg-tell is unaffected.
        assert!(tell_matches(&argv(&["koboldcpp", "--port", "5001"]), "koboldcpp"));
    }

    #[test]
    fn slug_with_no_tell_matches_nothing() {
        // diffrhythm has no entry in MEDIA_PROCESS_TELL: any([]) is False.
        assert!(tells_for("diffrhythm").is_empty());
        assert!(!tell_matches(&argv(&["python", "diffrhythm.py"]), "diffrhythm"));
    }

    #[test]
    fn unknown_slug_has_no_spec() {
        assert!(spec("nope").is_none());
        assert_eq!(
            spec("litellm").map(|(n, p)| (n, p)),
            Some(("LiteLLM Gateway", 4000))
        );
        // The two port-less cards answer 0, and the stop loop skips the wait.
        assert_eq!(spec("fugue").map(|(_, p)| p), Some(0));
        assert_eq!(spec("diffrhythm").map(|(_, p)| p), Some(0));
    }

    #[test]
    fn a_falsy_slug_collapses_to_the_empty_string() {
        // `body.get('slug') or ''` — every falsy value answers
        // 'unknown media backend: ' with nothing after the colon.
        assert_eq!(slug_key(None), Ok(String::new()));
        assert_eq!(slug_key(Some(&Value::Null)), Ok(String::new()));
        assert_eq!(slug_key(Some(&json!(false))), Ok(String::new()));
        assert_eq!(slug_key(Some(&json!(0))), Ok(String::new()));
        assert_eq!(slug_key(Some(&json!(0.0))), Ok(String::new()));
        assert_eq!(slug_key(Some(&json!(""))), Ok(String::new()));
        assert_eq!(slug_key(Some(&json!([]))), Ok(String::new()));
        assert_eq!(slug_key(Some(&json!({}))), Ok(String::new()));
    }

    #[test]
    fn a_truthy_scalar_slug_is_its_python_str() {
        assert_eq!(slug_key(Some(&json!(true))), Ok("True".to_string()));
        assert_eq!(slug_key(Some(&json!(5))), Ok("5".to_string()));
        assert_eq!(slug_key(Some(&json!(5.5))), Ok("5.5".to_string()));
        assert_eq!(
            slug_key(Some(&json!("koboldcpp"))),
            Ok("koboldcpp".to_string())
        );
    }

    #[test]
    fn an_unhashable_slug_crashes_before_the_lookup() {
        // `MEDIA_BACKENDS.get(['a'])` is a TypeError in python, not a 400 —
        // the route has to answer Flask's crash page instead of a message.
        assert_eq!(slug_key(Some(&json!(["a"]))), Err(()));
        assert_eq!(slug_key(Some(&json!({"slug": "x"}))), Err(()));
    }

    #[test]
    fn stop_relay_slug_is_the_gateway() {
        assert_eq!(MEDIA_STOP_RELAY_SLUG, "litellm");
    }

    #[test]
    fn discovery_finds_the_backend_by_its_argv_only() {
        // `yes` swallows non-option args as its string, so keep the fake argv
        // free of leading dashes.
        let (mut child, dir) = spawn_named("kobold", "koboldcpp", &["run"]);
        let pid = child.id();
        let found = find_media_backend_pids("koboldcpp", 0);
        assert!(
            found.contains(&pid),
            "argv[0] match must be found (pids: {found:?})"
        );
        // A different slug must NOT find it.
        assert!(!find_media_backend_pids("llamafile", 0).contains(&pid));
        unsafe {
            libc::kill(pid as libc::pid_t, libc::SIGKILL);
        }
        let _ = child.wait();
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn arg_tell_gate_applies_to_real_processes_too() {
        let (mut plain, d1) = spawn_named("basalt-plain", "basalt", &["serve"]);
        let (mut owned, d2) = spawn_named(
            "basalt-owned",
            "basalt",
            &["serve", "/home/j/basalt/basalt_config.json"],
        );
        let (plain_pid, owned_pid) = (plain.id(), owned.id());
        let found = find_media_backend_pids("basalt", 0);
        assert!(found.contains(&owned_pid), "the Manager's own Basalt is stoppable");
        assert!(
            !found.contains(&plain_pid),
            "a hand-started Basalt is in neither the card nor Stop"
        );
        for c in [&mut plain, &mut owned] {
            unsafe {
                libc::kill(c.id() as libc::pid_t, libc::SIGKILL);
            }
            let _ = c.wait();
        }
        let _ = std::fs::remove_dir_all(d1);
        let _ = std::fs::remove_dir_all(d2);
    }

    #[test]
    fn the_argv_reader_sees_this_process_too() {
        let me = std::process::id();
        let mine = proc_argvs()
            .into_iter()
            .find(|(p, _)| *p == me)
            .map(|(_, a)| a)
            .expect("cargo test's own argv is readable");
        assert!(!mine.is_empty());
        // Self is excluded from discovery even if it matched — python's
        // `p.pid != os.getpid()`.
        assert!(!find_media_backend_pids("koboldcpp", 0).contains(&me));
    }


    // ---- Q.12: the Start half -------------------------------------------------

    use std::os::unix::fs::PermissionsExt;

    fn tmp(tag: &str) -> std::path::PathBuf {
        let d = std::env::temp_dir().join(format!(
            "manager-media-start-{}-{}",
            tag,
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&d);
        std::fs::create_dir_all(&d).unwrap();
        d
    }

    #[test]
    fn the_launch_pair_records_what_stop_and_the_totals_read() {
        // LAUNCHED_MEDIA_PIDS + MEDIA_RUN_SINCE are python's two Start side
        // effects. Stop takes the pid back out; the output totals take the stamp.
        let child = std::process::Command::new("/usr/bin/sleep")
            .arg("30")
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .expect("sleep");
        let pid = child.id();
        note_media_launch("fugue", pid);
        assert_eq!(launched_media_pid("fugue"), Some(pid));
        assert!(media_run_base("fugue").is_some());

        // A pid that died on its own is dropped from the map on the next read,
        // which is python's `if launched and not psutil.pid_exists(...)`.
        let mut child = child;
        unsafe {
            libc::kill(pid as libc::pid_t, libc::SIGKILL);
        }
        let _ = child.wait();
        assert_eq!(launched_media_pid("fugue"), None);

        // Stop pops the pid but keeps the stamp: MEDIA_RUN_SINCE is the
        // generation baseline the output totals compare against, and app.py's
        // Stop only pops LAUNCHED_MEDIA_PIDS.
        note_media_launch("fugue", std::process::id());
        forget_media_launch("fugue");
        assert_eq!(launched_media_pid("fugue"), None);
        assert!(media_run_base("fugue").is_some());
        lock_map(run_since()).remove("fugue");
    }

    #[test]
    fn the_launched_pid_is_the_only_source_for_a_portless_untracked_backend() {
        // diffrhythm has no port and its argv matches nothing the card can see,
        // so without the launched map Stop would answer "not running" for a
        // backend the shell itself started.
        let (mut child, dir) = spawn_named("start-source", "diffrhythm-run", &[]);
        let pid = child.id();
        assert!(!find_media_backend_pids("diffrhythm", 0).contains(&pid));
        note_media_launch("diffrhythm", pid);
        assert!(find_media_backend_pids("diffrhythm", 0).contains(&pid));
        forget_media_launch("diffrhythm");
        assert!(!find_media_backend_pids("diffrhythm", 0).contains(&pid));
        unsafe {
            libc::kill(pid as libc::pid_t, libc::SIGKILL);
        }
        let _ = child.wait();
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn a_model_counts_as_downloaded_only_when_every_file_landed() {
        let d = tmp("downloaded");
        assert!(!downloaded_in("llamafile", &d, &d).contains(&"cat-ive-4b"));
        std::fs::write(
            d.join("IVE-4B-Q4_K_M.gguf"),
            "x",
        )
        .unwrap();
        assert!(downloaded_in("llamafile", &d, &d).contains(&"cat-ive-4b"));

        // Two-file entry: half a download is not a download.
        assert!(!downloaded_in("diffrhythm", &d, &d).contains(&"diffrhythm-12"));
        std::fs::create_dir_all(d.join("DiffRhythm-1_2")).unwrap();
        std::fs::write(d.join("DiffRhythm-1_2/cfm_model.pt"), "x").unwrap();
        assert!(!downloaded_in("diffrhythm", &d, &d).contains(&"diffrhythm-12"));
        std::fs::write(d.join("DiffRhythm-1_2/config.json"), "{}").unwrap();
        assert!(downloaded_in("diffrhythm", &d, &d).contains(&"diffrhythm-12"));
        let _ = std::fs::remove_dir_all(d);
    }

    #[test]
    fn an_unmanaged_entry_is_never_counted_as_downloaded() {
        // managed=False is python's "installing this is meaningless here".
        let d = tmp("unmanaged");
        for name in ["musicgen-medium", "musicgen-small"] {
            std::fs::create_dir_all(d.join(name)).unwrap();
            std::fs::write(d.join(name).join("model"), "x").unwrap();
        }
        assert!(downloaded_in("musicgpt", &d, &d).is_empty());
        let _ = std::fs::remove_dir_all(d);
    }

    #[test]
    fn a_gallery_entry_needs_its_yaml_in_either_of_the_two_model_dirs() {
        let d = tmp("gallery");
        let xdg = tmp("gallery-xdg");
        assert!(!downloaded_in("localai", &d, &xdg).contains(&"whisper-large"));
        // backend/models/<gallery>*.yaml
        std::fs::create_dir_all(d.join("models")).unwrap();
        std::fs::write(d.join("models/whisper-large-q5_0.yaml"), "{}").unwrap();
        assert!(downloaded_in("localai", &d, &xdg).contains(&"whisper-large"));
        // and the same through the XDG local-ai models dir alone. The scan is
        // one level deep (python's iterdir), so a nested yaml does not count.
        let d2 = tmp("gallery2");
        let g3 = tmp("gallery3");
        std::fs::write(xdg.join("whisper-large-q5_0.yaml"), "{}").unwrap();
        assert!(downloaded_in("localai", &d2, &xdg).contains(&"whisper-large"));
        // the match is a prefix of the FILE NAME one level down, not anywhere in
        // the tree: python's scan is one iterdir deep.
        std::fs::write(g3.join("whisper-large-q5_0.yaml"), "{}").unwrap();
        assert!(downloaded_in("localai", &d2, &g3).contains(&"whisper-large"));
        std::fs::create_dir_all(g3.join("deeper")).unwrap();
        std::fs::write(g3.join("deeper/whisper-large-q5_0.yaml"), "{}").unwrap();
        let g4 = tmp("gallery4");
        std::fs::create_dir_all(g4.join("deeper")).unwrap();
        std::fs::write(g4.join("deeper/whisper-large-q5_0.yaml"), "{}").unwrap();
        assert!(
            !downloaded_in("localai", &d2, &g4).contains(&"whisper-large"),
            "the scan is one level deep"
        );
        assert!(!downloaded_in("localai", &d2, &g3.join("nothing-here")).contains(&"whisper-large"));
        let _ = std::fs::remove_dir_all(d);
        let _ = std::fs::remove_dir_all(d2);
        let _ = std::fs::remove_dir_all(xdg);
        let _ = std::fs::remove_dir_all(g3);
        let _ = std::fs::remove_dir_all(g4);
    }

    #[test]
    fn the_walk_skips_dot_entries_but_descends_into_dot_dirs() {
        let d = tmp("walk");
        std::fs::write(d.join(".hidden.gguf"), "x").unwrap();
        std::fs::create_dir_all(d.join(".cache")).unwrap();
        std::fs::write(d.join(".cache/real.gguf"), "x").unwrap();
        std::fs::create_dir_all(d.join("adir")).unwrap();
        let mut names = HashSet::new();
        walk_names(&d, &mut names);
        assert!(!names.contains(".hidden.gguf"));
        assert!(!names.contains(".cache"));
        assert!(names.contains("real.gguf"));
        assert!(names.contains("adir"));
        let _ = std::fs::remove_dir_all(d);
    }

    #[test]
    fn the_launch_path_is_the_last_downloaded_file_today() {
        // No catalog entry sets the `launch` override, so the launch path is
        // always the last files dest — the pin that keeps the fallback honest
        // if a future model ever does set it.
        for g in MEDIA_MODELS {
            for (ms, e) in g.models {
                assert!(e.launch.is_none(), "{ms} sets a launch override");
                let Some(last) = e.files.last() else {
                    // An entry with no files has nothing to launch.
                    assert!(model_launch_path(g.slug, ms).is_none(), "{ms}");
                    continue;
                };
                let want = media_models_dir(g.slug).unwrap().join(last.2);
                assert_eq!(model_launch_path(g.slug, ms).as_deref(), Some(want.as_path()));
            }
        }
        assert!(model_launch_path("llamafile", "not-a-model").is_none());
    }

    #[test]
    fn basalt_start_writes_the_two_version_config_the_server_reads() {
        let d = tmp("basalt");
        let model = d.join("models/Qwen3.8-27B-QUASAR-NVFP4.basalt");
        std::fs::create_dir_all(d.join("models")).unwrap();
        std::fs::write(&model, "x").unwrap();
        let cmd = media_backend_cmd("basalt", &d, 8085, Some(&model)).unwrap();
        // No bin/ subdir in the temp install, so the exe falls back to the
        // install dir itself, as app.py's `if not exe.exists()` branch does.
        assert_eq!(cmd.argv[0], d.join("basalt").display().to_string());
        assert_eq!(cmd.argv[1], "serve");
        assert_eq!(cmd.argv[2], "--config");
        assert_eq!(cmd.argv[3], d.join("basalt_config.json").display().to_string());
        // json.dumps(conf, indent=2) with no trailing newline — byte for byte,
        // because basalt reads this file and the Python writer wrote it that way.
        let want = format!(
            "{{\n  \"version\": 2,\n  \"models\": [\n    {{\n      \"model\": \"{}\"\n    }}\n  ],\n  \"server\": {{\n    \"port\": 8085\n  }}\n}}",
            model.display()
        );
        assert_eq!(std::fs::read_to_string(d.join("basalt_config.json")).unwrap(), want);
        let _ = std::fs::remove_dir_all(d);
    }

    #[test]
    fn basalt_config_merges_the_saved_per_model_options() {
        let d = tmp("basalt-opts");
        std::fs::create_dir_all(d.join("models")).unwrap();
        let model = d.join("models/Qwen3.8-FN-NVFP4-DQ6_K.basalt");
        std::fs::write(&model, "x").unwrap();
        // The store is keyed by the PACK FILE NAME (load_options(d, pack_name)),
        // and only keys in the card's schema survive clean_options.
        std::fs::write(
            d.join("basalt_models.json"),
            r#"{"Qwen3.8-FN-NVFP4-DQ6_K.basalt": {"max-context": 16384, "spec": 2}}"#,
        )
        .unwrap();
        let cmd = media_backend_cmd("basalt", &d, 8090, Some(&model)).unwrap();
        assert_eq!(cmd.argv[1], "serve");
        let text = std::fs::read_to_string(d.join("basalt_config.json")).unwrap();
        // The saved options are spread into the same entry after `model` —
        // python's insertion order, which preserve_order keeps — so the card's
        // choices reach basalt, and the server block is added last.
        assert_eq!(
            text,
            format!(
                "{{\n  \"version\": 2,\n  \"models\": [\n    {{\n      \"model\": \"{}\",\n      \"max-context\": 16384,\n      \"spec\": 2\n    }}\n  ],\n  \"server\": {{\n    \"port\": 8090\n  }}\n}}",
                model.display()
            )
        );
        let _ = std::fs::remove_dir_all(d);
    }

    #[test]
    fn a_failed_exec_reports_python_popen_s_own_text() {
        let e = std::io::Error::from_raw_os_error(2);
        assert_eq!(
            popen_error_text(&e, "/nope/koboldcpp"),
            "[Errno 2] No such file or directory: '/nope/koboldcpp'"
        );
        let e = std::io::Error::from_raw_os_error(13);
        assert_eq!(
            popen_error_text(&e, "/x/fugue"),
            "[Errno 13] Permission denied: '/x/fugue'"
        );
    }

    #[test]
    fn litellm_has_no_shell_launch_line() {
        // Its Start writes the gateway router file and re-arms the poller's
        // keepalive rail — both inside Flask.
        assert!(media_backend_cmd("litellm", Path::new("/x"), 4000, None).is_none());
    }

    #[test]
    fn the_llm_flag_is_explicit_and_not_the_backend_kind() {
        // The generator records python's own list; kind=='llm' alone would put
        // localai in the model-required group and take musicgpt out of it.
        let llm = MEDIA_BACKEND_LLM
            .iter()
            .filter(|(_, v)| *v)
            .map(|(s, _)| *s)
            .collect::<Vec<_>>();
        assert_eq!(
            llm,
            vec!["sglang", "tensorrt", "koboldcpp", "llamafile", "basalt"]
        );
    }

    #[test]
    fn a_finished_launch_is_reaped_and_not_left_defunct() {
        // python drops the Popen object and CPython's finalizer reaps the child;
        // a dropped Rust Child would sit in the process table as a zombie for the
        // whole life of the shell, one per Start/Stop cycle.
        let child = std::process::Command::new("/bin/sleep").arg("0.05").spawn().unwrap();
        let pid = child.id();
        let v = MEDIA_CHILDREN.get_or_init(|| Mutex::new(Vec::new()));
        lock_map(v).push(child);
        std::thread::sleep(std::time::Duration::from_millis(500));
        reap_media_children();
        // the invariant is the process table, not the vector's length (other
        // tests may hold live children in it)
        assert!(!Path::new(&format!("/proc/{pid}")).exists(),
            "the pid is still in the process table -- unreaped zombie");
    }
    #[test]
    fn the_helper_is_a_file_or_a_directory_holding_its_own_binary() {
        // app.py:17447-17459: both shipped layouts count, and the bare extracted
        // tarball directory is the one thing that must never be handed over --
        // execve on a directory answers EACCES, which is the bug upstream users
        // saw as "The Fugue helper could not be started".
        let d = tmp("fugue-helper");
        let file = d.join("fugue-helper-vulkan");
        std::fs::write(&file, "").unwrap();
        std::fs::set_permissions(&file, std::fs::Permissions::from_mode(0o644)).unwrap();
        assert_eq!(helper_path(&d, &d.join("no-such-dir")), None,
            "installed but not runnable names nothing");
        std::fs::set_permissions(&file, std::fs::Permissions::from_mode(0o755)).unwrap();
        assert_eq!(helper_path(&d, &d.join("no-such-dir")).as_deref(), Some(file.as_path()));
        // The tarball shape: the directory only counts through the binary that
        // repeats its own name inside.
        let dir = d.join("fugue-helper-zzz-x86_64-linux");
        std::fs::create_dir_all(&dir).unwrap();
        assert_eq!(helper_path(&d, &d.join("no-such-dir")).as_deref(), Some(file.as_path()),
            "the directory alone is not a helper");
        let inner = dir.join("fugue-helper-zzz-x86_64-linux");
        std::fs::write(&inner, "").unwrap();
        std::fs::set_permissions(&inner, std::fs::Permissions::from_mode(0o755)).unwrap();
        assert_eq!(helper_path(&d, &d.join("no-such-dir")).as_deref(), Some(inner.as_path()),
            "sorted entries: this one is last");
        std::fs::set_permissions(&inner, std::fs::Permissions::from_mode(0o644)).unwrap();
        assert_eq!(helper_path(&d, &d.join("no-such-dir")).as_deref(), Some(file.as_path()),
            "a non-executable inner binary drops the whole directory");
        let _ = std::fs::remove_dir_all(d);
    }

    #[test]
    fn the_xdg_helper_wins_over_the_copy_beside_the_appimage() {
        // Both directories are scanned in order and the LAST match is used, so
        // upstream's own ~/.local/share/fugue/helper beats a stale copy.
        let d = tmp("fugue-inst");
        let xdg = tmp("fugue-xdg");
        let stale = d.join("fugue-helper-vulkan");
        std::fs::write(&stale, "").unwrap();
        std::fs::set_permissions(&stale, std::fs::Permissions::from_mode(0o755)).unwrap();
        let fresh = xdg.join("fugue-helper-vulkan");
        std::fs::write(&fresh, "").unwrap();
        std::fs::set_permissions(&fresh, std::fs::Permissions::from_mode(0o755)).unwrap();
        assert_eq!(helper_path(&d, &xdg).as_deref(), Some(fresh.as_path()));
        // a file that merely contains the word is noise
        let near = xdg.join("helper-vulkan");
        std::fs::write(&near, "").unwrap();
        std::fs::set_permissions(&near, std::fs::Permissions::from_mode(0o755)).unwrap();
        assert_eq!(helper_path(&d, &xdg).as_deref(), Some(fresh.as_path()));
        // a missing XDG directory leaves the install-dir copy
        assert_eq!(helper_path(&d, &xdg.join("gone")).as_deref(), Some(stale.as_path()));
        // and neither directory there at all means no FUGUE_HELPER at all
        assert!(helper_path(&d.join("nope"), &xdg.join("nope")).is_none());
        let _ = std::fs::remove_dir_all(d);
        let _ = std::fs::remove_dir_all(xdg);
    }
    #[test]
    fn the_child_env_drops_the_python_path_variables() {
        // app.py:17619 pops the same three names; a backend venv that inherits
        // the Manager's PYTHONPATH dies at import.
        let out = drop_python_vars(vec![
            ("PYTHONPATH".to_string(), "/opt/rocm/lib".to_string()),
            ("VIRTUAL_ENV".to_string(), "/home/j/LLM-Manager/.venv".to_string()),
            ("PYTHONUNBUFFERED".to_string(), "1".to_string()),
            ("HOME".to_string(), "/home/j".to_string()),
        ]
        .into_iter());
        assert_eq!(out, vec![("HOME".to_string(), "/home/j".to_string())]);
    }

    #[test]
    fn basalt_without_a_model_takes_the_first_sorted_pack() {
        let d = tmp("basalt-auto");
        std::fs::create_dir_all(d.join("models")).unwrap();
        std::fs::write(d.join("models/b-second.basalt"), "x").unwrap();
        std::fs::write(d.join("models/a-first.basalt"), "x").unwrap();
        std::fs::write(d.join("models/not-a-pack.gguf"), "x").unwrap();
        let cmd = media_backend_cmd("basalt", &d, 8085, None).unwrap();
        // No bin/ subdir in the temp install, so the exe falls back to the
        // install dir itself, as app.py's `if not exe.exists()` branch does.
        assert_eq!(cmd.argv[0], d.join("basalt").display().to_string());
        let conf = std::fs::read_to_string(d.join("basalt_config.json")).unwrap();
        assert!(conf.contains("a-first.basalt"), "{conf}");
        assert!(!conf.contains("b-second"), "{conf}");
        let _ = std::fs::remove_dir_all(d);
    }
}
