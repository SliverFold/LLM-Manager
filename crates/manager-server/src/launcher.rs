//! G: the card Stop launcher surface answered by the shell
//! (`MANAGER_LAUNCHER_OWNER=shell`). Start stays backend-side (it owns the
//! loaders, VRAM guards and script generation); Stop is the mechanical half:
//! run the stop script, wait for the process/container, escalate.
//!
//! 1:1 port of app.py `stop_service` (l.4495-4618). Two halves of the stop
//! cannot run in this process — the chat harness handles live in app.py's
//! memory, and the gateway table sync rides app.py's debounced
//! `_litellm_routes_may_have_changed` — so both bounce back through
//! loopback-only routes (/api/service/<key>/stop-harness,
//! /api/gateway/routes-changed), same channel as /api/alerts/raise.
//!
//! Flag OFF or Windows => relay untouched (routes registered cfg(unix) in
//! lib.rs).

use std::process::Stdio;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use axum::extract::{ConnectInfo, Path, State};
use axum::http::StatusCode;
use axum::response::Response;
use serde_json::{json, Value};

use crate::config_read::json_status;
use crate::config_write::relay_untouched;
use crate::procs;
use crate::proxy;
use crate::services::ServicesProbe;
use crate::watchdog;

pub fn activated() -> bool {
    matches!(
        std::env::var("MANAGER_LAUNCHER_OWNER").ok().as_deref(),
        Some(v) if v == "shell"
    )
}

fn backend_base() -> String {
    std::env::var("BACKEND_ORIGIN")
        .unwrap_or_else(|_| "http://127.0.0.1:9000".to_string())
}

fn http_client() -> reqwest::Client {
    reqwest::Client::builder()
        .timeout(Duration::from_secs(30))
        .build()
        .unwrap_or_else(|_| reqwest::Client::new())
}

/// app.py l.4506: `_stop_harness(service_key)` runs BEFORE the running check
/// (a dangling serve/UI process red-screens on next use regardless of the
/// card's state). The handles live in app.py, so this is a bell, not a
/// command: app.py's Stop hooks mirror the same ordering.
async fn stop_harness(client: &reqwest::Client, key: &str) {
    let url = format!("{}/api/service/{key}/stop-harness", backend_base());
    if let Err(e) = client.post(&url).body("{}").send().await {
        eprintln!("launcher: stop-harness for {key} could not reach the backend: {e}");
    }
}

/// The bell on its own, for a route that tears a harness down without stopping
/// the card (`/api/services/<key>/chat-harness`): the card stays up, only its
/// harness processes are retired.
pub(crate) async fn ring_stop_harness(key: &str) {
    stop_harness(&http_client(), key).await;
}

/// Q.13: the throughput card's shim-toggle bell (app.py's
/// `ensure_shim_from_shell`). `_ensure_shim` is the only shim supervisor: it
/// reaps the listener by PORT, writes config/shim_config.json, debounces
/// spawns by 6 s and stands down entirely under LLM_MANAGER_NO_SHIM or
/// LLM_MANAGER_RUST_SHIM=external — every one of those decides about another
/// process's ports, so the shell writes the card flag and rings instead.
/// A failure is only logged: app.py also re-ensures on every metrics route.
pub(crate) async fn ring_shim_ensure() {
    let url = format!("{}/api/shim/ensure-from-shell", backend_base());
    if let Err(e) = http_client().post(&url).body("{}").send().await {
        eprintln!("launcher: shim ensure bell could not reach the backend: {e}");
    }
}

/// The other half of app.py's gateway bell: the table sync is app.py's
/// debounced `_litellm_routes_may_have_changed`, and the Cloud card's writes
/// (O.1) ring it by POSTing /api/gateway/routes-changed (app.py:8908, which
/// answers loopback-only and reads just `reason`). Same fire-and-forget shape
/// as `stop_harness`: a bell that cannot be rung is logged, never fatal — the
/// table rebuilds on its own timers.
pub(crate) async fn ring_routes_changed(reason: &str) {
    let client = http_client();
    let url = format!("{}/api/gateway/routes-changed", backend_base());
    let body = serde_json::json!({"reason": reason});
    if let Err(e) = client.post(&url).json(&body).send().await {
        eprintln!("launcher: gateway routes-changed bell could not reach the backend: {e}");
    }
}

/// The same bell, but keeping app.py's VERDICT. The naming route (Q.7) answers
/// with `bounce`/`bounce_reason`, and python's own copy of that route takes them
/// from `_litellm_routes_may_have_changed`, which returns False when this ring
/// folded into a sync that is already debouncing — an answer, not a failure. A
/// backend that predates the `scheduled` field, or that could not be reached,
/// scheduled nothing; that is logged rather than guessed at.
pub(crate) async fn routes_changed_verdict(reason: &str) -> bool {
    let client = http_client();
    let url = format!("{}/api/gateway/routes-changed", backend_base());
    let body = serde_json::json!({"reason": reason});
    match client.post(&url).json(&body).send().await {
        Err(e) => {
            eprintln!("launcher: gateway routes-changed bell could not reach the backend: {e}");
            false
        }
        Ok(r) => match r.json::<serde_json::Value>().await {
            Ok(v) => v.get("scheduled").and_then(|s| s.as_bool()).unwrap_or(false),
            Err(e) => {
                eprintln!("launcher: gateway routes-changed bell answered unreadably: {e}");
                false
            }
        },
    }
}

/// app.py l.4610: the gateway table must forget the stopped card (a dead
/// svc-<key> route trips the cloud fallback chain). The sync itself is
/// app.py's debounced thread; this rings the bell.
async fn routes_changed(client: &reqwest::Client, reason: &str) {
    let url = format!("{}/api/gateway/routes-changed", backend_base());
    let r = client
        .post(&url)
        .json(&json!({"reason": reason}))
        .send()
        .await;
    if let Err(e) = r {
        eprintln!("launcher: routes-changed bell failed: {e}");
    }
}

/// platform_compat.run_script(path, timeout) on Linux:
/// `subprocess.run(['bash', path], capture_output=True, text=True, timeout=..)`.
/// stdout AND stderr are captured (the route answers with either).
async fn run_script(path: &str, timeout: Duration) -> RunOut {
    let path = path.to_string();
    let join = tokio::task::spawn_blocking(move || {
        let mut child = match std::process::Command::new("bash")
            .arg(&path)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
        {
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                // Python raises before the child exists: FileNotFoundError /
                // PermissionDenied with the exact [Errno N] text.
                return RunOut::Exc(format!("[Errno 2] No such file or directory: '{path}'"))
            }
            Err(e) if e.kind() == std::io::ErrorKind::PermissionDenied => {
                return RunOut::Exc(format!("[Errno 13] Permission denied: '{path}'"))
            }
            Err(_) => return RunOut::Exc("Script failed to start".to_string()),
            Ok(c) => c,
        };
        let deadline = Instant::now() + timeout;
        loop {
            match child.try_wait() {
                Ok(Some(status)) => {
                    use std::io::Read;
                    let (mut out, mut err) = (Vec::new(), Vec::new());
                    if let Some(mut o) = child.stdout.take() {
                        let _ = o.read_to_end(&mut out);
                    }
                    if let Some(mut er) = child.stderr.take() {
                        let _ = er.read_to_end(&mut err);
                    }
                    return RunOut::Done {
                        code: status.code().unwrap_or(-1),
                        stdout: String::from_utf8_lossy(&out).into_owned(),
                        stderr: String::from_utf8_lossy(&err).into_owned(),
                    };
                }
                Ok(None) => {
                    if Instant::now() >= deadline {
                        let _ = child.kill();
                        let _ = child.wait();
                        // subprocess.TimeoutExpired branch of the route.
                        return RunOut::Timeout;
                    }
                    std::thread::sleep(Duration::from_millis(20));
                }
                Err(_) => {
                    let _ = child.kill();
                    return RunOut::Exc("Script failed to run".to_string());
                }
            }
        }
    });
    match tokio::time::timeout(timeout + Duration::from_millis(500), join).await {
        Ok(Ok(r)) => r,
        _ => RunOut::Timeout,
    }
}

enum RunOut {
    Done { code: i32, stdout: String, stderr: String },
    Timeout,
    Exc(String),
}

/// platform_compat.pids_matching(pattern) emptiness on Linux (`pgrep -f`):
/// regex search over a FRESH cmdline snapshot, our pid excluded. A pattern
/// that will not compile matches nothing (pgrep's own error also yields no
/// pids). procs::find_pid is the cached-snapshot twin used by the status
/// path; the kill path must not trust a cache.
fn any_pid_matching(pattern: &str) -> bool {
    let Ok(rx) = regex::Regex::new(pattern) else {
        return false;
    };
    let me = std::process::id();
    procs::proc_snapshot_fresh()
        .into_iter()
        .any(|(pid, cmd)| pid != me && rx.is_match(&cmd))
}

/// platform_compat.kill_matching(pattern): `pkill -9 -f pattern`.
fn kill_matching(pattern: &str) {
    let _ = std::process::Command::new("pkill")
        .args(["-9", "-f", pattern])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status();
}

pub async fn handle_stop(
    State(proxy): State<proxy::Proxy>,
    Path(key): Path<String>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    req: axum::extract::Request,
) -> Response {
    // Answering this from the shell skips Flask's before_request, so the
    // wall has to run here: relayed traffic used to pass it on the way in.
    let headers = req.headers().clone();
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    if !activated() {
        return relay_untouched(proxy, req).await;
    }

    let services = crate::config_read::services().unwrap_or(json!({}));
    let Some(svc) = services.get(&key).cloned() else {
        return json_status(
            StatusCode::NOT_FOUND,
            json!({"success": false, "message": "Service not found"}),
        );
    };

    // app.py l.4506: harness first, running check second.
    let client = http_client();
    stop_harness(&client, &key).await;

    // check_service_status(force=True): fresh card-status cache, but NOT a
    // fresh process scan — python's force=True still reads _proc_snapshot()
    // (TTL 1.0), mirrored by procs::proc_snapshot() SNAP_TTL=1s. A Stop
    // within a second of the previous snapshot can therefore legitimately
    // answer 'not running' in BOTH engines; parity means keeping the cache.
    // (The kill loop below is fresh every iteration, like pc.pids_matching's
    // per-iteration real pgrep — that difference is python's too.)
    let probe = ServicesProbe::new();
    let status = probe.status(&key, &svc).await;
    if status.get("status").and_then(Value::as_str) != Some("running") {
        return json_status(
            StatusCode::OK,
            json!({"success": false, "message": "Service is not running"}),
        );
    }

    // The watchdog must know this death was requested, not a crash — and
    // like app.py's _wd_stop_ts_persist gate, the file only matters when the
    // shell's watchdog is the one reading it. The shell's tick re-reads it,
    // so the in-memory WATCHDOG converges within one tick exactly like the
    // flag's backend-side mirror.
    if watchdog::owner_is_shell() {
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_secs_f64())
            .unwrap_or(0.0);
        watchdog::write_stop_ts(&key, now);
    }

    let Some(script) = svc.get("stop_script").and_then(Value::as_str) else {
        // service['stop_script'] KeyError -> str(e) == "'stop_script'"
        return json_status(StatusCode::OK, json!({"success": false, "message": "'stop_script'"}));
    };
    let run = run_script(script, Duration::from_secs(90)).await;
    let (code, stdout, stderr) = match run {
        RunOut::Done { code, stdout, stderr } => (code, stdout, stderr),
        RunOut::Timeout => {
            return json_status(StatusCode::OK, json!({"success": false, "message": "Stop timed out"}))
        }
        RunOut::Exc(msg) => {
            return json_status(StatusCode::OK, json!({"success": false, "message": msg}))
        }
    };

    if code != 0 {
        return json_status(
            StatusCode::OK,
            json!({"success": false, "message": "Failed to stop service", "error": stderr}),
        );
    }

    // A stop click is the classic "about to shut down the machine" moment:
    // force the ledger to disk now (the shell owns it under F.1c).
    crate::totals_ledger::flush_now();

    let container = svc
        .get("container_name")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .map(|s| s.to_string());

    if container.is_none() {
        // Native stop scripts just SIGTERM and return; wait for the process
        // to actually go, escalating to SIGKILL (pkill -9 -f) each round.
        if let Some(pattern) = svc
            .get("process_pattern")
            .and_then(Value::as_str)
            .filter(|p| !p.is_empty())
        {
            for _ in 0..20 {
                if !any_pid_matching(pattern) {
                    break;
                }
                kill_matching(pattern);
                tokio::time::sleep(Duration::from_secs(1)).await;
            }
        }
    } else {
        // Don't trust the docker stop script's exit code: wait until the
        // container is actually gone (120 s), then docker kill (15 s more),
        // then and only then give up.
        let cname = container.clone().unwrap();
        let deadline = Instant::now() + Duration::from_secs(120);
        let mut gone = false;
        while Instant::now() < deadline {
            if docker_ps_gone(&cname).await {
                gone = true;
                break;
            }
            tokio::time::sleep(Duration::from_secs(2)).await;
        }
        if !gone {
            let k = tokio::task::spawn_blocking({
                let cname = cname.clone();
                move || {
                    std::process::Command::new("docker")
                        .args(["kill", &cname])
                        .stdout(Stdio::null())
                        .stderr(Stdio::null())
                        .spawn()
                        .and_then(|mut c| {
                            let deadline = Instant::now() + Duration::from_secs(30);
                            loop {
                                match c.try_wait() {
                                    Ok(Some(_)) => return Ok(()),
                                    Ok(None) => {
                                        if Instant::now() >= deadline {
                                            let _ = c.kill();
                                            let _ = c.wait();
                                            return Err(std::io::Error::new(
                                                std::io::ErrorKind::TimedOut,
                                                "docker kill timed out",
                                            ));
                                        }
                                        std::thread::sleep(Duration::from_millis(50));
                                    }
                                    Err(e) => return Err(e),
                                }
                            }
                        })
                }
            })
            .await;
            // python: the docker kill TimeoutExpired escapes to
            // `except subprocess.TimeoutExpired` -> 'Stop timed out'.
            if matches!(&k, Ok(Err(e)) if e.kind() == std::io::ErrorKind::TimedOut) || k.is_err() {
                return json_status(
                    StatusCode::OK,
                    json!({"success": false, "message": "Stop timed out"}),
                );
            }
            let kill_deadline = Instant::now() + Duration::from_secs(15);
            let mut gone = false;
            while Instant::now() < kill_deadline {
                if docker_ps_gone(&cname).await {
                    gone = true;
                    break;
                }
                tokio::time::sleep(Duration::from_secs(1)).await;
            }
            if !gone {
                return json_status(
                    StatusCode::OK,
                    json!({"success": false, "message": format!(
                        "Stop timed out: container \"{cname}\" ignored both stop and kill — kill it with: docker kill {cname}")}),
                );
            }
            // This early return is deliberate: like app.py, the SIGKILL
            // escalation path never reaches the gateway-table bell or the
            // 'output' field.
            return json_status(
                StatusCode::OK,
                json!({"success": true, "message":
                    "Service stopped (SIGKILL after the graceful stop deadline — the engine was not shutting down)"}),
            );
        }
    }

    routes_changed(&client, &format!("service stop: {key}")).await;
    json_status(
        StatusCode::OK,
        json!({"success": true, "message": "Service stopped", "output": stdout}),
    )
}

/// True when `docker ps --filter name=<cname> --format {{.Names}}` answers
/// rc=0 with empty stdout (the container is gone). A failed/timed-out call
/// counts as "still there" (python re-loops on r is None).
async fn docker_ps_gone(cname: &str) -> bool {
    let cname = cname.to_string();
    let join = tokio::task::spawn_blocking(move || {
        let mut child = match std::process::Command::new("docker")
            .args(["ps", "--filter", &format!("name={cname}"), "--format", "{{.Names}}"])
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
        {
            Ok(c) => c,
            Err(_) => return false,
        };
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            match child.try_wait() {
                Ok(Some(st)) => {
                    use std::io::Read;
                    let mut buf = Vec::new();
                    if let Some(mut o) = child.stdout.take() {
                        let _ = o.read_to_end(&mut buf);
                    }
                    return st.code().unwrap_or(-1) == 0
                        && String::from_utf8_lossy(&buf).trim().is_empty();
                }
                Ok(None) => {
                    if Instant::now() >= deadline {
                        let _ = child.kill();
                        let _ = child.wait();
                        return false;
                    }
                    std::thread::sleep(Duration::from_millis(50));
                }
                Err(_) => {
                    let _ = child.kill();
                    return false;
                }
            }
        }
    });
    join.await.unwrap_or(false)
}

// ==========================================================================
// G.7 — POST /api/service/<key>/start (app.py:4167).
//
// The shell now owns the mechanical parts of a start: the running check,
// the whole validation chain (with CPython crash parity on poisoned
// bodies), the port guard with its container/native stale-clear machinery
// and holder report, the VRAM advisories (concurrent-load warning and the
// container-claim trim), saveAsDefault, and the two launch arms (the
// model_path vLLM command and the start_script run with the dialog's env).
//
// Relayed untouched instead — the regen path and loader machinery that
// still lives in the Python loaders package / in-process state:
//   * cards with a `model` field whose loader is NOT llama_cpp (the
//     build_service regen for vllm/paiton/..., app.py:4414 — I.2a ported
//     llama_cpp's regen local, regen.rs owns that pipeline),
//   * loader radiance / unsloth (settle wait, studio key-capture thread).
// Windows keeps relaying (route registered cfg(unix) only), matching the
// G.6 launcher policy.
// ==========================================================================
#[cfg(unix)]
mod start_g7 {
    use std::collections::{HashMap, HashSet};
    use std::sync::OnceLock;

    use serde_json::Map;

    use crate::loader_schemas_gen::LOADER_PARAM_SCHEMAS;

    use super::*;

    /// python imposes no body cap on this route; 64 MiB is effectively
    /// unbounded for a start dialog and keeps the shell from OOM-ing on a
    /// hostile connection. Unreachable in practice; deviation documented.
    const MAX_START_BODY: usize = 64 * 1024 * 1024;

    pub async fn handle_start(
        State(proxy): State<proxy::Proxy>,
        Path(key): Path<String>,
        req: axum::extract::Request,
    ) -> Response {
        if !activated() {
            return relay_untouched(proxy, req).await;
        }
        let services = crate::config_read::services().unwrap_or(json!({}));
        let Some(svc) = services.get(&key).cloned() else {
            return json_status(
                StatusCode::NOT_FOUND,
                json!({"success": false, "message": "Service not found"}),
            );
        };
        // The regen gate must decide BEFORE touching the body: a relayed
        // request has to reach the backend byte-for-byte.
        if !shell_can_start(&svc) {
            return relay_untouched(proxy, req).await;
        }
        let body = match axum::body::to_bytes(req.into_body(), MAX_START_BODY).await {
            Ok(b) => b,
            Err(_) => {
                return json_status(
                    StatusCode::PAYLOAD_TOO_LARGE,
                    json!({"success": false, "message": "body too large"}),
                );
            }
        };
        start_service(&key, svc, &services, &body).await
    }

    /// The gate described in the section header. Python's start_service is
    /// self-contained for plain and llama_cpp script cards; a `model` field
    /// means the regen/loader pipeline owns the launch. Since I.2g the
    /// radiance regen (radiance.yaml + start/stop + key + settle wait) is
    /// shell-local too; unsloth's side effect
    /// (_capture_studio_launch) is ported (hermes_profile.rs) since I.2e.
    fn shell_can_start(svc: &Value) -> bool {
        if truthy(svc.get("model")) {
            // I.2a/I.2b/I.2c/I.2d/I.2e: the llama.cpp, vLLM, Paiton, LM
            // Studio and Unsloth Studio regen pipelines (regen.rs) are
            // local; the other loaders' build_service still lives in the
            // Python loaders package, so their cards keep relaying.
            // app.py: get_loader(service.get('loader') or 'vllm') — a
            // missing/empty loader means vLLM; any other string is a
            // python-side 'Loader not found' 500, so relay it byte-exact.
            return matches!(
                loader_kind(svc),
                Some("llama_cpp")
                    | Some("vllm")
                    | Some("paiton")
                    | Some("lmstudio")
                    | Some("unsloth")
                    | Some("strata")
                    | Some("radiance")
            );
        }
        !matches!(svc.get("loader").and_then(Value::as_str), Some("radiance"))
    }

    /// app.py: `service.get('loader') or 'vllm'` normalisation; None means
    /// the loader key exists with a non-string value (python's registry
    /// lookup would fail — the relay keeps that answer byte-exact).
    fn loader_kind(svc: &Value) -> Option<&str> {
        match svc.get("loader") {
            None | Some(Value::Null) => Some("vllm"),
            Some(Value::String(s)) => Some(if s.is_empty() { "vllm" } else { s.as_str() }),
            _ => None,
        }
    }

    #[allow(clippy::too_many_arguments)]
    async fn start_service(key: &str, mut svc: Value, services: &Value, body: &[u8]) -> Response {
        // app.py:4171 — the running check runs before the body is parsed.
        let probe = ServicesProbe::new();
        let st = probe.status(key, &svc).await;
        if st.get("status").and_then(Value::as_str) == Some("running") {
            return json_status(
                StatusCode::OK,
                json!({"success": false, "message": "Service already running"}),
            );
        }

        let data = crate::service_cfg::posted(body);
        if !data.is_object() && truthy(Some(&data)) {
            return crate::config_write::crash_envelope("AttributeError");
        }
        // service.get('default_params', {}): a stored null IS the value, so
        // the later dp.get(...) crashes like CPython's None.get would.
        let dp = match svc.get("default_params") {
            None => json!({}),
            Some(v) if v.is_object() => v.clone(),
            Some(_) => return crate::config_write::crash_envelope("AttributeError"),
        };

        // ---- validation, exact app.py order (4187-4302) ----
        let gpus_lit = json!([0]);
        let gpus_v = chain_or(
            &[data.get("gpus"), dp.get("gpus")],
            &gpus_lit,
        );
        let gpus: Vec<Value> = match gpus_v.as_array() {
            Some(list)
                if list.iter().all(|g| py_index(g).is_some_and(|i| (0..16).contains(&i))) =>
            {
                list.clone()
            }
            _ => return bad_request("Invalid GPU parameter"),
        };

        let port_default = json!(8000);
        let port = match py_int(chain_or(
            &[data.get("port"), dp.get("port")],
            &port_default,
        )) {
            Ok(p) => p,
            Err(ty) => return crate::config_write::crash_envelope(ty),
        };
        if !(1024..=65535).contains(&port) {
            return bad_request("Port out of range (1024-65535)");
        }

        let mut own_cards: HashSet<i64> = HashSet::new();
        if own_stale_holder(&svc).await {
            // {int(g) for g in (dp.get('gpus') or gpus)} — unvalidated dp
            // values, so an unparseable entry crashes exactly like int().
            let gpus_default = Value::Array(gpus.clone());
            let src = chain_or(&[dp.get("gpus")], &gpus_default);
            let mut set = HashSet::new();
            for g in src.as_array().cloned().unwrap_or_default() {
                match py_int(&g) {
                    Ok(i) => {
                        set.insert(i);
                    }
                    Err(ty) => return crate::config_write::crash_envelope(ty),
                }
            }
            own_cards = set;
        }

        if port_in_use(port as u16).await {
            let loader_s = svc.get("loader").and_then(Value::as_str);
            let cleared = if truthy(svc.get("container_name")) {
                clear_stale_container(&svc, port as u16, key, services).await
            } else if loader_s == Some("lmstudio") {
                true
            } else {
                // A non-str truthy process_pattern makes python's
                // re.compile raise TypeError inside the clear path.
                match svc.get("process_pattern") {
                    Some(v) if truthy(Some(v)) && !v.is_string() => {
                        return crate::config_write::crash_envelope("TypeError");
                    }
                    _ => {}
                }
                clear_stale_native_process(&svc, port as u16).await
            };
            if !cleared {
                let report = port_holder_report(port as u16, services).await;
                println!("start {key}: REFUSED — port {port} in use — {}", report.text);
                return json_status(
                    StatusCode::CONFLICT,
                    json!({
                        "success": false,
                        "message": format!("Port {port} is already in use — {}", report.text),
                    }),
                );
            }
        }

        let mut vram_warnings: Vec<String> = Vec::new();
        match concurrent_load_warnings(key, &gpus, services, &probe).await {
            Ok(v) => vram_warnings.extend(v),
            Err(resp) => return resp,
        }
        // app.py:4253 — the llama.cpp sizing advice (never blocks).
        {
            let loader_key = svc
                .get("loader")
                .and_then(Value::as_str)
                .filter(|l| !l.is_empty())
                .unwrap_or("vllm");
            if loader_key == "llama_cpp" {
                match llama_cpp_context_guard(&svc, &gpus, &data, &own_cards).await {
                    Ok(ws) => vram_warnings.extend(ws),
                    // the ctx coercion raises out of start_service into
                    // Flask's global errorhandler (500 crash page).
                    Err(ty) => return crate::config_write::crash_envelope(ty),
                }
            }
        }

        let one = json!(1);
        let tp_raw = chain_get3(
            &data,
            "tensorParallelSize",
            "tensor_parallel_size",
            &dp,
            "tensor_parallel_size",
            &one,
        );
        let tp = match py_int(tp_raw) {
            Ok(t) => t,
            Err(ty) => return crate::config_write::crash_envelope(ty),
        };
        if !(1..=16).contains(&tp) {
            return bad_request("tensor_parallel_size out of range (1-16)");
        }

        let gmu_default = json!(0.97);
        let gmu_raw = chain_get3(
            &data,
            "gpuUtil",
            "gpu_memory_utilization",
            &dp,
            "gpu_memory_utilization",
            &gmu_default,
        );
        let gmu = match py_float(gmu_raw) {
            Ok(g) => g,
            Err(ty) => return crate::config_write::crash_envelope(ty),
        };
        // nan survives both parses and fails the range comparisons exactly
        // like CPython's (0.1 <= nan <= 0.97 is False).
        if !(gmu >= 0.1 && gmu <= 0.97) {
            return bad_request("gpu_memory_utilization out of range (0.1-0.97)");
        }

        let gmu_requested = gmu;
        let (claim_warnings, gmu) =
            docker_claim_guard(&svc, &gpus, gmu, key, &own_cards).await;
        vram_warnings.extend(claim_warnings);
        for w in &vram_warnings {
            println!("start {key}: VRAM advisory — {w}");
        }

        let mml_default = json!(102400);
        let mml_raw = chain_get3(
            &data,
            "maxModelLen",
            "max_model_len",
            &dp,
            "max_model_len",
            &mml_default,
        );
        let mml = match py_int(mml_raw) {
            Ok(m) => m,
            Err(ty) => return crate::config_write::crash_envelope(ty),
        };
        // radiance's 1048576 ceiling is gated; the shell only sees the
        // generic 262144.
        let mml_upper = if svc.get("loader").and_then(Value::as_str) == Some("radiance") {
            1048576
        } else {
            262144
        };
        if !(256..=mml_upper).contains(&mml) {
            return bad_request(format!("max_model_len out of range (256-{mml_upper})"));
        }

        let auto = json!("auto");
        let dtype = py_str(chain_get2(&data, "dtype", &dp, "dtype", &auto));
        const VALID_DTYPES: [&str; 4] = ["auto", "bfloat16", "float16", "float32"];
        if !VALID_DTYPES.contains(&dtype.as_str()) {
            // python renders this message from a SET — its repr order is
            // hash-seed dependent per process, so the parity test compares
            // the token set, not the raw order. Fixed order here.
            return bad_request(
                "Invalid dtype, must be one of {'auto', 'bfloat16', 'float16', 'float32'}",
            );
        }

        let kv_default = json!("fp8");
        let kv_cache_raw = chain_get2(&data, "kv_cache", &dp, "kv_cache", &kv_default);
        let kv_cache = py_str(kv_cache_raw);
        if !["auto", "kv4", "fp8", "bf16", "fp16"].contains(&kv_cache.as_str()) {
            return bad_request("Invalid kv_cache, must be one of auto/kv4/fp8/bf16/fp16");
        }

        // int(data.get('cpu_offload_gb', dp.get('cpu_offload_gb', 0) or 0))
        let cpu_raw = match data.get("cpu_offload_gb") {
            Some(v) => v.clone(),
            None => match dp.get("cpu_offload_gb") {
                Some(v) if truthy(Some(v)) => v.clone(),
                _ => json!(0),
            },
        };
        let cpu = match py_int(&cpu_raw) {
            Ok(c) => c,
            // try/except (ValueError, TypeError) -> 400 here, unlike the
            // un-wrapped int() calls above.
            Err(_) => return bad_request("cpu_offload_gb must be a number"),
        };
        if !(0..=512).contains(&cpu) {
            return bad_request("cpu_offload_gb out of range (0-512)");
        }

        let tp_lit = json!("tp");
        let parallel_raw = chain_get3(
            &data,
            "parallelMode",
            "parallel_mode",
            &dp,
            "parallel_mode",
            &tp_lit,
        );
        let parallel_mode = py_str(parallel_raw);
        if parallel_mode != "tp" && parallel_mode != "pp" {
            return bad_request("parallel_mode must be \"tp\" or \"pp\"");
        }

        println!(
            "start {key}: loader={} gpus=[{}] port={port} tp={}",
            svc.get("loader").map(|v| py_str(v)).unwrap_or_else(|| "None".into()),
            gpus.iter().map(py_str).collect::<Vec<_>>().join(", "),
            match dp.get("tp") {
                Some(v) if truthy(Some(v)) => py_str(v),
                _ => tp.to_string(),
            },
        );

        // ---- saveAsDefault (app.py:4309-4343) ----
        if truthy(data.get("saveAsDefault")) {
            let loader_key = match svc.get("loader") {
                Some(v) if truthy(Some(v)) => v.as_str().unwrap_or("\u{0}non-str").to_string(),
                _ => "vllm".to_string(),
            };
            let mut new_params = Map::new();
            new_params.insert("gpus".into(), Value::Array(gpus.clone()));
            new_params.insert("port".into(), json!(port));
            if loader_key == "vllm" {
                new_params.insert("tensor_parallel_size".into(), json!(tp));
                new_params.insert("gpu_memory_utilization".into(), json!(gmu));
                new_params.insert("max_model_len".into(), json!(mml));
                new_params.insert("dtype".into(), json!(dtype));
                if cpu > 0 {
                    new_params.insert("cpu_offload_gb".into(), json!(cpu));
                }
                if truthy(Some(&json!(parallel_mode)))
                    && dp.get("parallel_mode").is_some_and(|v| !v.is_null())
                {
                    new_params.insert("parallel_mode".into(), json!(parallel_mode));
                }
            }
            // The generated param_schema table (tools/gen_loader_param_schemas.py).
            // A non-str loader misses the table like python's get_loader(x).
            if let Some((_, fields)) = LOADER_PARAM_SCHEMAS.iter().find(|(k, _)| *k == loader_key) {
                for f in fields.iter() {
                    if let Some(v) = data.get(*f) {
                        new_params.insert((*f).into(), v.clone());
                    }
                }
            }
            if let Some(obj) = dp.as_object() {
                for (k, v) in obj {
                    if !new_params.contains_key(k) {
                        new_params.insert(k.clone(), v.clone());
                    }
                }
            }
            svc["default_params"] = Value::Object(new_params);
            if let Some(dir) = crate::config_read::paths().config_dir.clone() {
                let mut all = services.clone();
                all[key] = svc.clone();
                let path = dir.join("services.json");
                if let Err(e) =
                    crate::config_write::write_json_atomic_io(&path, &all, true)
                {
                    // python's save_services_config raises; the global
                    // errorhandler answers the 500 envelope with the exception's
                    // own class name -- on a root-owned config dir that is
                    // PermissionError, so a bare OSError would not match.
                    eprintln!("save_services_config failed: {e}");
                    return crate::config_write::crash_envelope(
                        crate::config_write::py_oserror_name(&e),
                    );
                }
            }
        }

        // ---- launch arms (app.py:4346-4502) ----
        let model_path = svc.get("model_path").cloned().unwrap_or(Value::Null);
        if truthy(Some(&model_path)) {
            let cuda = gpus
                .iter()
                .map(py_str)
                .collect::<Vec<_>>()
                .join(",");
            let log_file = match svc.get("log_file") {
                Some(v) => py_str(v),
                None => format!("/tmp/vllm_{key}.log"),
            };
            let extra = match svc.get("extra_args") {
                Some(v) => py_str(v),
                None => String::new(),
            };
            let mut kv_args = String::new();
            if truthy(Some(&json!(kv_cache.clone()))) && kv_cache != "auto" {
                kv_args = format!(" \\\n    --kv-cache-dtype {kv_cache}");
            }
            let loader_truthy = match svc.get("loader") {
                Some(v) if truthy(Some(v)) => v.clone(),
                _ => json!("vllm"),
            };
            let mut offload_arg = String::new();
            if cpu > 0 && loader_truthy == json!("vllm") {
                offload_arg = format!(" \\\n    --cpu-offload-gb {cpu}");
            }
            let mp = py_str(&model_path);
            let gmu_s = py_float_str(gmu);
            let mut cmd = String::new();
            cmd.push('\n');
            cmd.push_str("source /root/miniconda3/etc/profile.d/conda.sh 2>/dev/null || true\n");
            cmd.push_str("conda activate base 2>/dev/null || true\n");
            cmd.push_str(&format!("mkdir -p $(dirname {log_file})\n"));
            cmd.push_str(&format!(
                "CUDA_VISIBLE_DEVICES={cuda} nohup vllm serve {mp} \\\n"
            ));
            cmd.push_str(&format!("    --tensor-parallel-size {tp} \\\n"));
            cmd.push_str(&format!("    --port {port} \\\n"));
            cmd.push_str("    --host 0.0.0.0 \\\n");
            cmd.push_str(&format!("    --gpu-memory-utilization {gmu_s} \\\n"));
            cmd.push_str(&format!("    --max-model-len {mml} \\\n"));
            cmd.push_str(&format!(
                "    --dtype {dtype}{kv_args}{offload_arg} \\\n"
            ));
            cmd.push_str(&format!("    {extra} \\\n"));
            cmd.push_str(&format!("    > {log_file} 2>&1 &\n"));
            cmd.push_str(&format!("echo \"Starting service, log: {log_file}\"\n"));

            match run_argv(&["bash", "-c", &cmd], Duration::from_secs(30)).await {
                RunOut::Done { stdout, .. } => json_status(
                    StatusCode::OK,
                    json!({
                        "success": true,
                        "message": "Service started",
                        "output": stdout,
                        "warnings": vram_warnings,
                        "params": {
                            "gpus": gpus,
                            "port": port,
                            "tensor_parallel_size": tp,
                            "gpu_memory_utilization": gmu,
                            "max_model_len": mml,
                            "dtype": dtype,
                        },
                    }),
                ),
                RunOut::Timeout => json_status(
                    StatusCode::OK,
                    json!({
                        "success": true,
                        "message": "Service is starting in the background",
                        "warnings": vram_warnings,
                    }),
                ),
                RunOut::Exc(e) => json_status(
                    StatusCode::OK,
                    json!({"success": false, "message": e}),
                ),
            }
        } else {
            let mut start_script = svc.get("start_script").cloned().unwrap_or(Value::Null);
            if !truthy(Some(&start_script)) {
                return json_status(
                    StatusCode::OK,
                    json!({"success": false, "message": "Service config missing model_path or start_script"}),
                );
            }
            // I.2a — app.py:4430-4478: cards with a `model` field regenerate
            // their scripts before every launch (the shell only reaches here
            // for loader=llama_cpp; other loaders relayed at the gate).
            if truthy(svc.get("model")) {
                let model = svc.get("model").and_then(Value::as_str).unwrap_or_default().to_string();
                let mut params: Map<String, Value> = match svc.get("default_params") {
                    Some(Value::Object(o)) => o.clone(),
                    // default_params=null crashes earlier in the coercion
                    // chain (None.get), so this arm is defensive only.
                    _ => Map::new(),
                };
                params.insert("port".into(), json!(port));
                params.insert("gpus".into(), json!(gpus));
                // The card's stored key wins over any key file: clients
                // already dial with it, and a re-generated script must not
                // mint or adopt a different one.
                params.insert("existing_key".into(), svc.get("api_key").cloned().unwrap_or(json!("")));
                // YaRN baking: the script needs the model's native window.
                params.insert("native_window".into(), crate::regen::native_window_param(&model, &svc).await);
                // The dialog's per-loader schema keys override the card's
                // stored defaults (both loaders' arms use their own set).
                let kind = loader_kind(&svc).unwrap_or("vllm");
                let schema_key =
                    if kind == "llama_cpp" { "llama_cpp" }
                    else if kind == "paiton" { "paiton" }
                    else if kind == "lmstudio" { "lmstudio" }
                    else if kind == "unsloth" { "unsloth" }
                    else if kind == "strata" { "strata" }
                    else if kind == "radiance" { "radiance" }
                    else { "vllm" };
                if let Some((_, fields)) =
                    LOADER_PARAM_SCHEMAS.iter().find(|(k, _)| *k == schema_key)
                {
                    for f in fields.iter() {
                        if let Some(v) = data.get(*f) {
                            params.insert((*f).into(), v.clone());
                        }
                    }
                }
                // Last on purpose: the claim guard's trimmed number is what
                // the script must bake.
                params.insert("gpu_memory_utilization".into(), json!(gmu));
                // app.py:4261-4286 — Radiance only. A card with the port
                // free can still hold hundreds of GiB of VA space from the
                // previous instance; the wait belongs in the START path,
                // before any docker work (the pre-rm clear pass must be
                // allowed to pass with VA still held).
                if kind == "radiance" {
                    // _wait_radiance_cards_settled casts gpus with int() at
                    // entry; an unparseable entry raises ValueError into the
                    // same outer except as a regen failure (same envelope).
                    let mut settle_gpus: Vec<i64> = Vec::new();
                    let mut cast_err: Option<String> = None;
                    for g in &gpus {
                        match py_int(g) {
                            Ok(i) => settle_gpus.push(i),
                            Err(e) => {
                                cast_err = Some(e.to_string());
                                break;
                            }
                        }
                    }
                    if let Some(e) = cast_err {
                        return json_status(
                            StatusCode::INTERNAL_SERVER_ERROR,
                            json!({"success": false, "message": format!("Failed to regenerate Radiance start script: {e}")}),
                        );
                    }
                    let (ok, settle_detail) = wait_radiance_cards_settled(&settle_gpus, port as u16).await;
                    if !ok {
                        let who = match svc.get("name").filter(|v| truthy(Some(v))) {
                            Some(v) => py_str(v),
                            None => key.to_string(),
                        };
                        return json_status(
                            StatusCode::SERVICE_UNAVAILABLE,
                            json!({
                                "success": false,
                                "message": format!("{who}: cannot launch — {settle_detail}."),
                            }),
                        );
                    }
                }
                let (regen, loader_name) = match schema_key {
                    "radiance" => (
                        crate::regen::build_radiance(key, &model, &params),
                        "Radiance",
                    ),
                    "llama_cpp" => (
                        crate::regen::build_llama_cpp(key, &model, &params, &svc).await,
                        "llama.cpp (llama-server)",
                    ),
                    "paiton" => (
                        crate::regen::build_paiton(key, &model, &params, &svc).await,
                        "Paiton",
                    ),
                    "lmstudio" => (
                        crate::regen::build_lmstudio(key, &model, &params, &svc).await,
                        "LM Studio",
                    ),
                    "unsloth" => (
                        crate::regen::build_unsloth(key, &model, &params),
                        "Unsloth Studio",
                    ),
                    "strata" => (
                        crate::regen::build_strata(key, &model, &params),
                        "Strata",
                    ),
                    _ => (
                        crate::regen::build_vllm(key, &model, &params, &svc).await,
                        "vLLM",
                    ),
                };
                let regen = match regen {
                    Ok(r) => r,
                    Err(e) => {
                        return json_status(
                            StatusCode::INTERNAL_SERVER_ERROR,
                            json!({"success": false, "message": format!("Failed to regenerate {loader_name} start script: {e}")}),
                        );
                    }
                };
                if let Some(obj) = svc.as_object_mut() {
                    obj.insert("start_script".into(), json!(regen.start_path));
                    obj.insert("stop_script".into(), json!(regen.stop_path));
                    // MERGE, never replace: keys a loader doesn't model must
                    // survive the regen.
                    let mut merged = match obj.get("default_params").cloned() {
                        Some(Value::Object(m)) => m,
                        _ => Map::new(),
                    };
                    if let Some(Value::Object(rm)) = regen.service.get("default_params").cloned() {
                        for (k, v) in rm {
                            merged.insert(k, v);
                        }
                    }
                    if gmu != gmu_requested {
                        // The guard trimmed THIS launch; the card keeps the
                        // number the user set (no ratcheting down).
                        merged.insert("gpu_memory_utilization".into(), json!(gmu_requested));
                    }
                    obj.insert("default_params".into(), Value::Object(merged));
                    obj.insert("generated".into(), json!(true));
                }
                start_script = json!(regen.start_path);
                // save_services_config runs INSIDE the regen try/except: an
                // OSError answers the 500 regen envelope, not the crash page.
                let save = crate::config_read::paths()
                    .config_dir
                    .clone()
                    .map(|dir| {
                        let path = dir.join("services.json");
                        let mut all = services.clone();
                        all[key] = svc.clone();
                        crate::config_write::write_json_atomic(&path, &all, true)
                    });
                if let Some(Err(msg)) = save {
                    return json_status(
                        StatusCode::INTERNAL_SERVER_ERROR,
                        json!({"success": false, "message": format!("Failed to regenerate {loader_name} start script: {msg}")}),
                    );
                }
            }
            // The regen arm (loader.build_service) stays python-side: gated.
            // app.py:4422-4430: PORT/HOST dropped (the script's own launcher
            // reads them — the manager's own :9000 values would hijack it),
            // the dialog's choices passed as env.
            let mut kv_env: Vec<(String, String)> = vec![
                ("PARALLEL_MODE".into(), parallel_mode.clone()),
                ("PORT".into(), port.to_string()),
            ];
            if svc.get("loader").and_then(Value::as_str) == Some("paiton")
                && !truthy(svc.get("generated"))
            {
                kv_env.push(("KV_CACHE".into(), kv_cache.clone()));
            }
            let script = match start_script.as_str() {
                Some(s) => s.to_string(),
                None => {
                    // subprocess.run(['bash', <non-str>]) -> TypeError text
                    return json_status(
                        StatusCode::OK,
                        json!({"success": false, "message": format!("expected str, bytes or os.PathLike object, not {}", py_type_name(&start_script)), "warnings": vram_warnings}),
                    );
                }
            };
            let out = run_script_env(&script, Duration::from_secs(300), &kv_env).await;
            match out {
                RunOut::Done { code: 0, stdout, .. } => {
                    // app.py:4494-4497 — Studio mints its own OpenAI key at
                    // launch; the poller pulls it (and a shifted port) off the
                    // log onto the card, then re-binds the Hermes chat profile.
                    if svc.get("loader").and_then(Value::as_str) == Some("unsloth") {
                        crate::hermes_profile::studio_capture(key.to_string());
                    }
                    routes_changed(&http_client(), &format!("service start: {key}")).await;
                    json_status(
                        StatusCode::OK,
                        json!({
                            "success": true,
                            "message": "Service started",
                            "output": stdout,
                            "warnings": vram_warnings,
                        }),
                    )
                }
                RunOut::Done { stderr, .. } => json_status(
                    StatusCode::OK,
                    json!({"success": false, "message": "Failed to start service", "error": stderr}),
                ),
                RunOut::Timeout => json_status(
                    StatusCode::OK,
                    json!({"success": false, "message": "Start timed out"}),
                ),
                RunOut::Exc(e) => json_status(
                    StatusCode::OK,
                    json!({"success": false, "message": e}),
                ),
            }
        }
    }

    /// app.py `_calc_kv_per_token` (HF-shape reads; the GGUF synthetic config
    /// lands flat, so text_config falls back to the dict itself).
    fn calc_kv_per_token(config: &Value, kv: &str) -> f64 {
        let dtype_bytes: f64 = match kv {
            "fp8" | "auto" => 1.0,
            "fp16" | "bf16" | "float16" | "bfloat16" => 2.0,
            "fp4" => 0.5,
            "i8" => 1.0,
            "i6r" => 0.75,
            "i4r" => 0.5,
            // llama.cpp GGUF block quants INCLUDING scale/min overhead.
            "q8_0" => 1.125,
            "q5_0" => 0.8125,
            "q4_0" => 0.3125,
            "q5_1" => 0.875,
            "q4_1" => 0.375,
            _ => 2.0,
        };
        let tc = config.get("text_config").unwrap_or(config);
        let num = |k: &str, d: f64| tc.get(k).and_then(Value::as_f64).unwrap_or(d);
        let mut num_layers = num("num_hidden_layers", 32.0);
        let num_kv_heads = num("num_key_value_heads", 8.0);
        let hidden_size = num("hidden_size", 4096.0);
        let num_heads = num("num_attention_heads", 32.0);
        let head_dim = tc
            .get("head_dim")
            .and_then(Value::as_f64)
            .unwrap_or_else(|| hidden_size / num_heads);
        // Hybrid models: only full_attention layers keep a KV cache.
        if let Some(lt) = tc.get("layer_types").and_then(Value::as_array) {
            let full = lt.iter().filter(|v| v.as_str() == Some("full_attention")).count() as f64;
            if full > 0.0 {
                num_layers = full;
            }
        }
        2.0 * num_kv_heads * head_dim * num_layers * dtype_bytes
    }

    /// f"{v:,}" (int) and f"{v:,.0f}" (float) groupings.
    fn comma_fmt(s: &str) -> String {
        let neg = s.starts_with('-');
        let digits = s.trim_start_matches('-');
        let mut out = String::new();
        for (i, c) in digits.chars().enumerate() {
            if i > 0 && (digits.len() - i) % 3 == 0 {
                out.push(',');
            }
            out.push(c);
        }
        if neg {
            format!("-{out}")
        } else {
            out
        }
    }

    /// app.py `_llama_cpp_context_guard`: advise (never block) when the saved
    /// context cannot fit the card llama.cpp will actually load onto.
    /// Err(type name) = the ctx coercion crashes start_service into the 500
    /// errorhandler (python raises out of the guard).
    async fn llama_cpp_context_guard(
        svc: &Value,
        gpus: &[Value],
        data: &Value,
        own_cards: &HashSet<i64>,
    ) -> Result<Vec<String>, &'static str> {
        let params = match svc.get("default_params") {
            Some(v) if truthy(Some(v)) => v.clone(),
            _ => json!({}),
        };
        let ctx_raw = [
            data.get("context"),
            data.get("max_model_len"),
            params.get("max_model_len"),
            params.get("context_length"),
        ]
        .into_iter()
        .flatten()
        .find(|v| truthy(Some(*v)));
        let ctx = match ctx_raw {
            Some(v) => py_int(v)?,
            None => 4096,
        };
        let model = svc.get("model").and_then(Value::as_str).unwrap_or("");
        if model.is_empty() {
            return Ok(Vec::new());
        }
        let mut model_path = model.to_string();
        let is_file = |p: &str| std::fs::metadata(p).map(|m| m.is_file()).unwrap_or(false);
        if !is_file(&model_path) && !model_path.starts_with('/') {
            // Bare name: resolve against the GGUF dirs the same way the
            // loader does (the service stores the display name).
            for m in crate::model_map::scan_gguf_dirs(&crate::model_scan::platform_cfg()) {
                let n = m.get("name").and_then(Value::as_str).unwrap_or("");
                if n == model || n.starts_with(model) {
                    if let Some(p) = m.get("path").and_then(Value::as_str) {
                        model_path = p.to_string();
                    }
                    break;
                }
            }
        }
        if !is_file(&model_path) {
            return Ok(Vec::new()); // let the engine's own error speak
        }
        let config = match crate::regen::get_gguf_config(model, svc) {
            Some((_, c)) => c,
            None => return Ok(Vec::new()), // arch unknown — no budget to compute
        };
        let kv = match params.get("kv_cache_type") {
            Some(v) if truthy(Some(v)) => py_str(v),
            _ => "f16".to_string(),
        }
        .to_lowercase();
        let kv_per_token = calc_kv_per_token(&config, &kv);
        let model_gb = std::fs::metadata(&model_path).map(|m| m.len() as f64).unwrap_or(0.0)
            / 1024f64.powi(3);
        // ONE card: llama.cpp defaults to --split-mode none, so the model
        // lands on gpus[0] no matter how many are visible.
        let card = gpus.first().and_then(py_index).unwrap_or(0);
        let total_gb = vram_totals_gb().await.get(&card).copied().unwrap_or(0.0);
        let free_map: HashMap<i64, f64> = gpu_free_gb().await.into_iter().collect();
        let budget = if own_cards.contains(&card) || !free_map.contains_key(&card) {
            total_gb
        } else {
            total_gb.min(free_map[&card])
        };
        let overhead = (2.0f64).max(total_gb * 0.05);
        let avail_gb = (budget - model_gb - overhead).max(0.0);
        let mut warnings = Vec::new();
        if gpus.len() > 1 {
            let others = gpus[1..].iter().map(py_str).collect::<Vec<_>>().join(", ");
            warnings.push(format!(
                "llama.cpp defaults to --split-mode none, so the model lands on card {card} and card(s) {others} are not used \u{2014} this check sizes the context for card {card} alone (splitting one model across cards needs --split-mode/--tensor-split on the start command)"
            ));
        }
        if model_gb + overhead > budget {
            warnings.push(format!(
                "the model file alone ({:.1} GB) does not fit in the {:.1} GB available on card {card} of {:.1} \u{2014} llama.cpp will keep layers on the CPU (lower the GPU layers) or refuse the load",
                model_gb, budget, total_gb
            ));
        } else {
            let fit = if kv_per_token != 0.0 {
                (avail_gb * 1024f64.powi(3) / kv_per_token) as i64
            } else {
                0
            };
            if ctx > fit {
                let need_gb = ctx as f64 * kv_per_token / 1024f64.powi(3);
                let ceiling = if fit >= 4096 {
                    format!("~{} tokens is the ceiling here: lower the context, pick a smaller KV cache type, or use a card with more free VRAM", comma_fmt(&fit.to_string()))
                } else {
                    "there is no room left on this card for a usable context right now".to_string()
                };
                warnings.push(format!(
                    "Context {} wants ~{:.1} GB of KV cache, but only ~{:.1} GB is left on card {card} after the model ({:.1} GB) and overhead (KV {} = {} B/token) \u{2014} the load is likely to fail. {}",
                    comma_fmt(&ctx.to_string()), need_gb, avail_gb, model_gb, kv,
                    comma_fmt(&format!("{kv_per_token:.0}")), ceiling
                ));
            }
        }
        if let Some(&free) = free_map.get(&card) {
            if !own_cards.contains(&card) && free < total_gb - 0.5 {
                warnings.push(format!(
                    "card {card} is holding {:.1} GB this manager does not own \u{2014} only ~{:.1} GB of {:.1} is free for this start",
                    total_gb - free, free, total_gb
                ));
            }
        }
        Ok(warnings)
    }

    // ---- coercion (CPython int()/float()/str() semantics) --------------

    fn truthy(v: Option<&Value>) -> bool {
        v.is_some_and(|v| crate::service_cfg::py_truth(v))
    }

    fn chain_or<'a>(candidates: &[Option<&'a Value>], default: &'a Value) -> &'a Value {
        candidates
            .iter()
            .filter_map(|o| *o)
            .find(|v| truthy(Some(*v)))
            .unwrap_or(default)
    }

    fn chain_get2<'a>(
        data: &'a Value,
        k1: &str,
        dp: &'a Value,
        k2: &str,
        def: &'a Value,
    ) -> &'a Value {
        data.get(k1)
            .or_else(|| dp.get(k2))
            .unwrap_or(def)
    }

    fn chain_get3<'a>(
        data: &'a Value,
        k1: &str,
        k2: &str,
        dp: &'a Value,
        k3: &str,
        def: &'a Value,
    ) -> &'a Value {
        data.get(k1)
            .or_else(|| data.get(k2))
            .or_else(|| dp.get(k3))
            .unwrap_or(def)
    }

    /// isinstance(x, int) value as an index (bools are ints in python).
    fn py_index(v: &Value) -> Option<i64> {
        match v {
            Value::Bool(b) => Some(if *b { 1 } else { 0 }),
            Value::Number(n) => n
                .as_i64()
                .or_else(|| n.as_u64().map(|u| u as i64))
                .or_else(|| n.as_f64().map(|f| f.trunc() as i64)),
            _ => None,
        }
    }

    /// CPython int(x): bools, numbers (truncation) and base-10 strings
    /// (surrounding whitespace, digit-separated underscores); Err carries the
    /// exception name the global errorhandler would report.
    fn py_int(v: &Value) -> Result<i64, &'static str> {
        match v {
            Value::Bool(b) => Ok(if *b { 1 } else { 0 }),
            Value::Number(n) => Ok(n
                .as_i64()
                .or_else(|| n.as_u64().map(|u| u as i64))
                .or_else(|| n.as_f64().map(|f| f.trunc() as i64))
                .unwrap_or(i64::MAX)),
            Value::String(s) => py_int_str(s).map_err(|_| "ValueError"),
            _ => Err("TypeError"),
        }
    }

    fn py_int_str(s: &str) -> Result<i64, ()> {
        let t = s.trim();
        let (neg, rest) = match t.strip_prefix('-') {
            Some(r) => (true, r),
            None => (false, t.strip_prefix('+').unwrap_or(t)),
        };
        if rest.is_empty() {
            return Err(());
        }
        let mut digits = String::new();
        let mut prev_digit = false;
        for c in rest.chars() {
            if c.is_ascii_digit() {
                digits.push(c);
                prev_digit = true;
            } else if c == '_' {
                if !prev_digit {
                    return Err(());
                }
                prev_digit = false;
            } else {
                return Err(());
            }
        }
        if !prev_digit {
            return Err(());
        }
        // Beyond i64 python yields a big int that only ever fails the range
        // checks, so saturate.
        digits
            .parse::<i64>()
            .map(|v| if neg { -v } else { v })
            .or_else(|_| Ok(if neg { i64::MIN } else { i64::MAX }))
    }

    /// CPython float(x): also accepts 'inf'/'infinity'/'nan' (any case) and
    /// underscores in numeric literals.
    fn py_float(v: &Value) -> Result<f64, &'static str> {
        match v {
            Value::Bool(b) => Ok(if *b { 1.0 } else { 0.0 }),
            Value::Number(n) => n.as_f64().ok_or("TypeError"),
            Value::String(s) => {
                let t = s.trim();
                let cleaned: String = t.chars().filter(|c| *c != '_').collect();
                // Underscores only legal between digits/letters (python
                // rule); reject leading/trailing/doubled underscores.
                if t.contains('_')
                    && (t.starts_with('_')
                        || t.ends_with('_')
                        || t.contains("__"))
                {
                    return Err("ValueError");
                }
                cleaned
                    .parse::<f64>()
                    .map_err(|_| "ValueError")
            }
            _ => Err("TypeError"),
        }
    }

    /// str(x) for the validation strings. Array/Object reprs are JSON-ish,
    /// which can never equal one of the small literal allow-lists, so the
    /// 400 message bytes are unaffected.
    fn py_str(v: &Value) -> String {
        match v {
            Value::String(s) => s.clone(),
            Value::Null => "None".into(),
            Value::Bool(b) => (if *b { "True" } else { "False" }).into(),
            Value::Number(n) => n.to_string(),
            Value::Array(_) | Value::Object(_) => v.to_string(),
        }
    }

    fn py_type_name(v: &Value) -> &'static str {
        match v {
            Value::Null => "NoneType",
            Value::Bool(_) => "bool",
            Value::Number(_) => "int-or-float",
            Value::Array(_) => "list",
            Value::Object(_) => "dict",
            Value::String(_) => "str",
        }
    }

    /// python str(float) in the f-strings and command: shortest round-trip
    /// repr; integral values print with the '.0' (1.0 -> '1.0').
    fn py_float_str(x: f64) -> String {
        if x.is_finite() && x.fract() == 0.0 && x.abs() < 1e16 {
            format!("{:.1}", x)
        } else {
            format!("{x}")
        }
    }

    fn bad_request(msg: impl Into<String>) -> Response {
        json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false, "message": msg.into()}),
        )
    }

    // ---- port guard -----------------------------------------------------

    /// app.py `_own_stale_holder`: this service's OWN container/process is
    /// still alive or still holding sockets, though status says not running.
    async fn own_stale_holder(svc: &Value) -> bool {
        if let Some(c) = svc.get("container_name").and_then(Value::as_str) {
            if !c.is_empty() {
                return match run_captured("docker", &["ps", "-a", "--filter", &format!("name=^/{c}$"), "--format", "{{.Status}}"], Duration::from_secs(10)).await {
                    Some((_, out)) => !out.trim().is_empty(),
                    None => false,
                };
            }
        }
        match svc.get("process_pattern") {
            Some(v) if truthy(Some(v)) => match v.as_str() {
                Some(p) if !p.trim().is_empty() => any_pid_matching(p),
                _ => false,
            },
            _ => false,
        }
    }

    async fn port_in_use(port: u16) -> bool {
        if !port_holder_pids(port).await.is_empty() {
            return true;
        }
        // Bind fallback. std's TcpListener sets SO_REUSEADDR on unix, which
        // matches the python socket fallback closely enough on this rig.
        let join = tokio::task::spawn_blocking(move || {
            std::net::TcpListener::bind(std::net::SocketAddrV4::new(
                std::net::Ipv4Addr::UNSPECIFIED,
                port,
            ))
            .is_err()
        });
        join.await.unwrap_or(true)
    }

    /// PIDs owning a LISTEN socket on `port` via /proc/*/fd -> the socket
    /// inodes in media_track::listen_inodes (the same LISTEN table the
    /// media watcher maintains).
    async fn port_holder_pids(port: u16) -> Vec<u32> {
        let join = tokio::task::spawn_blocking(move || port_holder_pids_blocking(port));
        join.await.unwrap_or_default()
    }

    fn port_holder_pids_blocking(port: u16) -> Vec<u32> {
        let want: HashSet<u64> = crate::media_track::listen_inodes()
            .into_iter()
            .filter(|(_, p)| *p == port)
            .map(|(i, _)| i)
            .collect();
        if want.is_empty() {
            return Vec::new();
        }
        let mut out: Vec<u32> = Vec::new();
        let rd = match std::fs::read_dir("/proc") {
            Ok(rd) => rd,
            Err(_) => return out,
        };
        for e in rd.flatten() {
            let name = e.file_name();
            let name = name.to_string_lossy();
            if name.is_empty() || !name.bytes().all(|b| b.is_ascii_digit()) {
                continue;
            }
            let pid: u32 = match name.parse() {
                Ok(p) => p,
                Err(_) => continue,
            };
            let fds = match std::fs::read_dir(format!("/proc/{pid}/fd")) {
                Ok(f) => f,
                Err(_) => continue,
            };
            for fd in fds.flatten() {
                if let Ok(link) = std::fs::read_link(fd.path()) {
                    let l = link.to_string_lossy();
                    if let Some(rest) = l.strip_prefix("socket:[") {
                        if let Some(ini) = rest.strip_suffix(']') {
                            if let Ok(ino) = ini.parse::<u64>() {
                                if want.contains(&ino) {
                                    out.push(pid);
                                    break;
                                }
                            }
                        }
                    }
                }
            }
        }
        out.sort();
        out.dedup();
        out
    }

    fn purge_cmdline(pid: u32) -> Option<String> {
        // app.py `_purge_cmdline` (Linux branch): raw cmdline, NUL -> space,
        // utf-8 lossy. No secret redaction — the trailing NUL's space stays.
        if !std::path::Path::new(&format!("/proc/{pid}")).exists() {
            return None;
        }
        let raw = std::fs::read(format!("/proc/{pid}/cmdline")).ok()?;
        let replaced: Vec<u8> = raw.iter().map(|b| if *b == 0 { b' ' } else { *b }).collect();
        Some(String::from_utf8_lossy(&replaced).into_owned())
    }

    /// app.py `_clear_stale_native_process`.
    async fn clear_stale_native_process(svc: &Value, port: u16) -> bool {
        let pattern = match svc.get("process_pattern").and_then(Value::as_str) {
            Some(p) if !p.is_empty() => p.to_string(),
            _ => return false,
        };
        let pids = port_holder_pids(port).await;
        if pids.is_empty() {
            // Holder we cannot enumerate (foreign-uid bind probe) -> refuse.
            return true;
        }
        let rx = regex::Regex::new(&pattern).ok();
        let snap = procs::proc_snapshot_fresh();
        let mut own: Vec<u32> = Vec::new();
        for pid in pids {
            let cmdline = match snap.iter().find(|(p, _)| *p == pid).map(|(_, c)| c.clone()) {
                Some(c) if !c.is_empty() => c,
                _ => continue, // process exited between scans
            };
            let matched = match &rx {
                Some(re) => re.is_match(&cmdline),
                None => cmdline.contains(&pattern), // re.error fallback
            };
            if matched {
                own.push(pid);
            }
        }
        if own.is_empty() {
            return false;
        }
        for pid in &own {
            let pid = *pid;
            let _ = tokio::task::spawn_blocking(move || {
                let _ = std::process::Command::new("kill")
                    .args(["-9", &pid.to_string()])
                    .status();
            })
            .await;
        }
        for _ in 0..20 {
            if !port_in_use(port).await {
                return true;
            }
            tokio::time::sleep(Duration::from_secs(1)).await;
        }
        !port_in_use(port).await
    }

    /// app.py `_resident_process_vram`: [(pid, name, gpus_s, vram_mib)] for
    /// every KFD process. The Used column is per PROCESS (a container is one
    /// process) — the per-card Total-Used also counts kernel page tables.
    async fn resident_process_vram() -> Vec<(i64, String, String, f64)> {
        // python re.match: anchored at line start; the leading \s* keeps the
        // pid capture on the first integer like python's group(1).
        static RE: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
        let re = RE.get_or_init(|| regex::Regex::new(r"^\s*(\d+)\s+(\S+)\s+(\S+)\s+(\d+)").unwrap());
        let exe = gpu_state_smi();
        let out = match run_captured(&exe, &["--showpids"], Duration::from_secs(10)).await {
            Some((_, out)) => out,
            None => return Vec::new(),
        };
        let mut rows = Vec::new();
        for line in out.lines() {
            if let Some(c) = re.captures(line) {
                let pid: i64 = match c[1].parse() {
                    Ok(p) => p,
                    Err(_) => continue,
                };
                let mib: u64 = match c[4].parse() {
                    Ok(m) => m,
                    Err(_) => continue,
                };
                rows.push((
                    pid,
                    c[2].to_string(),
                    c[3].to_string(),
                    mib as f64 / 1024f64.powi(2),
                ));
            }
        }
        rows
    }

    /// app.py `_wait_radiance_cards_settled` — block a Radiance start until
    /// the selected cards stop shedding VA space AND no foreign process still
    /// holds GiB-scale resident VRAM on them (a 0.97 claim will not fit under
    /// a process it cannot evict). Returns (ok, detail) in English.
    async fn wait_radiance_cards_settled(gpus: &[i64], port: u16) -> (bool, String) {
        // The reclaim takes ~45-60s on a real card; 150s is the ceiling.
        let deadline = Instant::now() + Duration::from_secs(150);
        const SETTLE_S: f64 = 8.0; // plateau this long before we trust it
        const MARGIN_MIB: f64 = 256.0; // break the plateau when use drops by more
        const FOREIGN_MIB: f64 = 1536.0; // foreign process worth waiting for
        let mut min_used: HashMap<i64, f64> = HashMap::new();
        let mut stable_since: HashMap<i64, Instant> = HashMap::new();
        let mut used: HashMap<i64, f64> = HashMap::new();
        while Instant::now() < deadline {
            // local_cards is the sysfs scan GET /api/gpu answers from
            // (blocking, so spawn_blocking like its other callers). Empty
            // output is the scan's failure signal — python's except arm also
            // clears `used`, and a successful scan always finds these cards.
            let cards = tokio::task::spawn_blocking(crate::gpu_state::local_cards)
                .await
                .unwrap_or_default();
            if cards.is_empty() {
                used.clear(); // get_gpu_info() exception -> used = {}
            } else {
                for g in cards {
                    let idx = g.get("index");
                    if idx.is_some() && !idx.unwrap().is_null() {
                        if let Some(i) = idx.unwrap().as_i64() {
                            used.insert(
                                i,
                                g.get("memory_used").and_then(Value::as_f64).unwrap_or(0.0),
                            );
                        }
                    }
                }
            }
            let now = Instant::now();
            for g in gpus {
                if let Some(&u) = used.get(g) {
                    let reset = match min_used.get(g) {
                        None => true,
                        Some(&m) => u < m || (u - m) > MARGIN_MIB,
                    };
                    if reset {
                        min_used.insert(*g, u);
                        stable_since.insert(*g, now);
                    }
                }
            }
            let settled = gpus.iter().all(|g| {
                match (min_used.get(g), used.get(g), stable_since.get(g)) {
                    (Some(&m), Some(&u), Some(&since)) => {
                        (u - m) <= MARGIN_MIB
                            && now.duration_since(since).as_secs_f64() >= SETTLE_S
                    }
                    _ => false,
                }
            });
            if settled && !port_in_use(port).await {
                let mut foreign = None;
                for (pid, name, gpus_s, vram) in resident_process_vram().await {
                    if vram > FOREIGN_MIB {
                        foreign = Some(format!(
                            "{name} (PID {pid}, GPU(s) {gpus_s}) still holds {:.1} GiB \
                             — a 97% claim will not fit under it",
                            vram / 1024.0
                        ));
                        break;
                    }
                }
                if let Some(f) = foreign {
                    return (false, f);
                }
                let parts: Vec<String> = gpus
                    .iter()
                    .filter(|g| min_used.contains_key(g))
                    .map(|g| format!("GPU {g} baseline {:.2} GiB", min_used[g] / 1024.0))
                    .collect();
                return (true, format!("settle ok — {}", parts.join("; ")));
            }
            tokio::time::sleep(Duration::from_secs(4)).await;
        }
        let detail = gpus
            .iter()
            .map(|g| match used.get(g) {
                Some(&u) => format!(
                    "GPU {g} {:.2} GiB used (lowest seen {:.2} GiB)",
                    u / 1024.0,
                    min_used.get(g).copied().unwrap_or(u) / 1024.0
                ),
                None => format!("GPU {g} unreadable"),
            })
            .collect::<Vec<_>>()
            .join("; ");
        (false, format!("cards did not settle within 150s — {detail}"))
    }

    /// app.py `_clear_stale_container`. The radiance `old_claim` VRAM wait
    /// is ported in I.2g (radiance regen is local now): the second wait-loop
    /// arm mirrors python whenever old_claim is set from radiance_<key>.yaml.
    async fn clear_stale_container(svc: &Value, port: u16, key: &str, services: &Value) -> bool {
        let container = match svc.get("container_name").and_then(Value::as_str) {
            Some(c) if !c.is_empty() => c.to_string(),
            _ => return false,
        };
        // app.py: the claim the OLD container reserved, read BEFORE anything
        // regenerates radiance_<key>.yaml — the new yaml carries the NEW
        // claim, and waiting for that would accept space the incoming
        // container is about to take back. Radiance only; guarded in python.
        let mut old_claim_mib: Option<i64> = None;
        if !key.is_empty()
            && svc.get("loader").and_then(Value::as_str).unwrap_or("vllm") == "radiance"
            && truthy(svc.get("start_script"))
        {
            if let Some(sp) = svc.get("start_script").and_then(Value::as_str) {
                let yaml = std::path::Path::new(sp).parent().map(|p| p.join(format!("radiance_{key}.yaml")));
                if let Some(y) = yaml {
                    if y.exists() {
                        if let Ok(txt) = std::fs::read_to_string(&y) {
                            static RE: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
                            let re =
                                RE.get_or_init(|| regex::Regex::new(r"gpu-memory-mib:\s*(\d+)").unwrap());
                            if let Some(c) = re.captures(&txt) {
                                old_claim_mib = c[1].parse().ok();
                            }
                        }
                    }
                }
            }
        }
        let inspect = run_captured(
            "docker",
            &["inspect", &container, "--format", "{{.State.Status}}"],
            Duration::from_secs(10),
        )
        .await;
        let (rc, out) = match inspect {
            Some(v) => v,
            None => return false,
        };
        if rc != 0 || out.trim().is_empty() {
            // A different container already owns the port: remove the
            // untracked leftovers first, since 'docker rm' on them would
            // otherwise be refused.
            let strays: Vec<String> = containers_on_port(port)
                .await
                .into_iter()
                .filter(|(n, _)| *n != container && card_for_container(services, n).is_none())
                .map(|(n, _)| n)
                .collect();
            if strays.is_empty() {
                return false;
            }
            for name in &strays {
                let _ = run_captured("docker", &["rm", "-f", name], Duration::from_secs(90)).await;
            }
        }
        let _ = run_captured(
            "docker",
            &["rm", "-f", &container],
            Duration::from_secs(90),
        )
        .await;
        // default_params.gpus for the VRAM wait — unvalidated config, so ANY
        // unparseable entry drops the whole list (python's try around the
        // comprehension).
        let mut gpus: Vec<i64> = Vec::new();
        if let Some(Value::Array(arr)) = svc.get("default_params").and_then(|d| d.get("gpus")) {
            let mut acc = Vec::new();
            for g in arr {
                match py_int(g) {
                    Ok(i) => acc.push(i),
                    Err(_) => {
                        acc.clear();
                        break;
                    }
                }
            }
            gpus = acc;
        }
        let start = Instant::now();
        let deadline = start + Duration::from_secs(150);
        loop {
            let port_free = !port_in_use(port).await;
            let mut vram_free = true;
            if port_free && old_claim_mib.is_some() && !gpus.is_empty() {
                // Pages only come back once the kernel has dropped the VA
                // reservation; wait for the claim to actually be free on
                // every selected card, 0.25 GiB slack for bookkeeping.
                let need = old_claim_mib.unwrap() as f64 / 1024.0 - 0.25;
                let free_map: HashMap<i64, f64> = gpu_free_gb().await.into_iter().collect();
                vram_free = {
                    let mut all_ok = true;
                    for g in &gpus {
                        if let Some(&f) = free_map.get(g) {
                            if f < need {
                                all_ok = false;
                                break;
                            }
                        }
                    }
                    all_ok || free_map.is_empty()
                };
            }
            if port_free && vram_free {
                return true;
            }
            if Instant::now() >= deadline {
                break;
            }
            tokio::time::sleep(Duration::from_secs(1)).await;
        }
        !port_in_use(port).await
    }

    fn vram_line_re() -> &'static regex::Regex {
        static RE: OnceLock<regex::Regex> = OnceLock::new();
        RE.get_or_init(|| {
            regex::Regex::new(r"GPU\[(\d+)\]\s*:\s*VRAM Total Memory \(B\):\s*(\d+)").unwrap()
        })
    }

    /// app.py `_get_gpu_vram_gb`: rocm-smi first (exact per-GPU totals), the
    /// gpu_state monitor as fallback. python TTL-caches across calls; within
    /// one request the totals never move, so one fresh map per call matches.
    async fn vram_totals_gb() -> HashMap<i64, f64> {
        let mut map: HashMap<i64, f64> = HashMap::new();
        if let Some((_, out)) = run_captured(
            &gpu_state_smi(),
            &["--showmeminfo", "vram"],
            Duration::from_secs(15),
        )
        .await
        {
            for line in out.lines() {
                if let Some(cap) = vram_line_re().captures(line) {
                    if let (Some(g), Some(b)) = (
                        cap.get(1).and_then(|m| m.as_str().parse::<i64>().ok()),
                        cap.get(2).and_then(|m| m.as_str().parse::<f64>().ok()),
                    ) {
                        let gb = b / 1073741824.0;
                        if gb >= 1.0 {
                            map.insert(g, gb);
                        }
                    }
                }
            }
        }
        if let Ok(cards) = tokio::task::spawn_blocking(crate::gpu_state::local_cards).await {
            for c in cards {
                let idx = match c.get("index").and_then(|v| v.as_i64()) {
                    Some(i) => i,
                    None => continue,
                };
                let gb = c.get("memory_total").and_then(|v| v.as_f64()).unwrap_or(0.0) / 1024.0;
                if gb >= 1.0 && !map.contains_key(&idx) {
                    map.insert(idx, gb);
                }
            }
        }
        map
    }

    /// The rocm-smi path resolution app.py uses (systemd user units miss
    /// /opt/rocm/bin in PATH) — gpu_state already solved this for the GET.
    fn gpu_state_smi() -> String {
        if let Ok(p) = std::env::var("PATH") {
            for dir in p.split(':') {
                let cand = std::path::Path::new(dir).join("rocm-smi");
                if cand.is_file() {
                    return cand.to_string_lossy().into_owned();
                }
            }
        }
        for cand in ["/opt/rocm/bin/rocm-smi", "/usr/bin/rocm-smi", "/usr/local/bin/rocm-smi"] {
            if std::path::Path::new(cand).exists() {
                return cand.to_string();
            }
        }
        "rocm-smi".to_string()
    }

    /// app.py `_gpu_free_gb`: {index: free GB} from the gpu_state monitor.
    async fn gpu_free_gb() -> Vec<(i64, f64)> {
        let cards = match tokio::task::spawn_blocking(crate::gpu_state::local_cards).await {
            Ok(c) => c,
            Err(_) => return Vec::new(),
        };
        cards
            .iter()
            .filter_map(|c| {
                let idx = c.get("index").and_then(|v| v.as_i64())?;
                let total = c.get("memory_total").and_then(|v| v.as_f64())?;
                let used = c.get("memory_used").and_then(|v| v.as_f64()).unwrap_or(0.0);
                // python skips cards flagged memory_unknown; in this data
                // that is exactly a non-positive total.
                if total <= 0.0 {
                    return None;
                }
                Some((idx, (total - used).max(0.0) / 1024.0))
            })
            .collect()
    }

    /// app.py `_docker_claim_guard` (non-radiance arms only — radiance
    /// relays). Returns (warnings, possibly-trimmed gmu).
    async fn docker_claim_guard(
        svc: &Value,
        gpus: &[Value],
        gmu: f64,
        key: &str,
        own: &HashSet<i64>,
    ) -> (Vec<String>, f64) {
        let loader = match svc.get("loader") {
            Some(v) if truthy(Some(v)) => v.as_str().unwrap_or("\u{0}non-str").to_string(),
            _ => "vllm".to_string(),
        };
        if loader != "vllm" && loader != "paiton" {
            return (Vec::new(), gmu);
        }
        let free = gpu_free_gb().await;
        if free.is_empty() {
            return (Vec::new(), gmu);
        }
        let free_map: HashMap<i64, f64> = free.into_iter().collect();
        let totals_map = vram_totals_gb().await;
        // {g: vram_gb(g) for g in gpus if g in free_map} — insertion order.
        let mut totals: Vec<(i64, f64)> = Vec::new();
        for g in gpus.iter().filter_map(py_index) {
            if free_map.contains_key(&g) && !totals.iter().any(|(k, _)| *k == g) {
                let t = totals_map.get(&g).copied().unwrap_or(16.0);
                totals.push((g, t));
            }
        }
        if totals.is_empty() {
            return (Vec::new(), gmu);
        }
        let usable: HashMap<i64, f64> = totals
            .iter()
            .map(|(g, t)| (*g, if own.contains(g) { *t } else { free_map[g] } - 0.25))
            .collect();
        // cap = min(usable[g]/t) over totals (the radiance smallest-card
        // variant is gated).
        let mut cap = f64::MAX;
        for (g, t) in &totals {
            let r = usable[g] / *t;
            if r < cap {
                cap = r;
            }
        }
        cap = cap.max(0.0).min(1.0);
        if gmu <= cap + 0.005 {
            return (Vec::new(), gmu);
        }
        let occupancy = totals
            .iter()
            .map(|(g, t)| {
                format!(
                    "GPU {g}: claims ~{:.1} GB, {:.1} GB free of {:.1}",
                    gmu * t,
                    usable[g].max(0.0),
                    t
                )
            })
            .collect::<Vec<_>>()
            .join("; ");
        let name = match svc.get("name") {
            Some(v) if truthy(Some(v)) => py_str(v),
            _ => key.to_string(),
        };
        if cap < 0.15 {
            return (
                vec![format!(
                    "{name}: the selected card(s) are essentially full — {occupancy}. Nothing meaningful of the saved claim fits; free the card (or Stop what holds it) and start again. Starting anyway — expect the engine to refuse the reservation."
                )],
                gmu,
            );
        }
        let trimmed = crate::totals_ledger::py_round_n(cap, 3);
        (
            vec![format!(
                "{name}: the {}% VRAM claim does not fit the live cards — {occupancy}. Using {}% for this start (a smaller KV cache); the saved setting is unchanged.",
                (gmu * 100.0) as i64,
                (trimmed * 100.0) as i64,
            )],
            trimmed,
        )
    }

    /// app.py `_concurrent_load_warnings`. Err(Response) when a foreign
    //  card's port poisons int() — python's crash propagates from here.
    async fn concurrent_load_warnings(
        key: &str,
        gpus: &[Value],
        services: &Value,
        probe: &ServicesProbe,
    ) -> Result<Vec<String>, Response> {
        let want: HashSet<i64> = gpus.iter().filter_map(py_index).collect();
        if want.is_empty() {
            return Ok(Vec::new());
        }
        let mut out: Vec<String> = Vec::new();
        let obj = match services.as_object() {
            Some(o) => o.clone(),
            None => return Ok(Vec::new()),
        };
        for (other_key, other) in obj {
            if other_key == key {
                continue;
            }
            let dp2 = match other.get("default_params") {
                Some(v) if truthy(Some(v)) => v.clone(),
                _ => json!({}),
            };
            // other_gpus = {int(g) for g in (dp.get('gpus') or other.get('gpus') or [])}
            let empty_list = json!([]);
            let other_gpus_v = chain_or(&[dp2.get("gpus"), other.get("gpus")], &empty_list);
            let mut other_set: HashSet<i64> = HashSet::new();
            let mut crash: Option<&'static str> = None;
            if let Some(list) = other_gpus_v.as_array() {
                for g in list {
                    match py_int(g) {
                        Ok(i) => {
                            other_set.insert(i);
                        }
                        Err(ty) => {
                            crash = Some(ty);
                            break;
                        }
                    }
                }
            } else if !other_gpus_v.is_null() {
                crash = Some("TypeError");
            }
            // try/except around the comprehension: poisoned gpus -> empty.
            if crash.is_some() {
                other_set.clear();
            }
            let overlap: HashSet<i64> = if other_set.is_empty() {
                want.clone()
            } else {
                want.intersection(&other_set).copied().collect()
            };
            if overlap.is_empty() {
                continue;
            }
            let zero = json!(0);
            let port = match py_int(chain_or(
                &[other.get("port"), dp2.get("port")],
                &zero,
            )) {
                Ok(p) => p,
                // NOT in a try in python: a poisoned other-card port crashes
                // the start.
                Err(ty) => return Err(crate::config_write::crash_envelope(ty)),
            };
            let serving = port != 0 && probe.port_health(&json!(port)).await;
            let st = match probe.status(&other_key, &other).await.as_object() {
                Some(_) => probe.status(&other_key, &other).await,
                None => continue,
            };
            if st.get("status").and_then(Value::as_str) != Some("running") {
                continue;
            }
            let up = st.get("uptime_seconds").and_then(Value::as_f64);
            if serving && matches!(up, Some(u) if u > 180.0) {
                continue;
            }
            let name = match other.get("name") {
                Some(v) if truthy(Some(v)) => py_str(v),
                _ => other_key.clone(),
            };
            let mut cards: Vec<i64> = overlap.into_iter().collect();
            cards.sort();
            let cards_s = cards
                .iter()
                .map(|c| format!("GPU {c}"))
                .collect::<Vec<_>>()
                .join(", ");
            out.push(format!(
                "{name} is still loading on {cards_s}. Its weights are not in VRAM yet, so the free-VRAM check could not count it: a second card on the same GPU now usually costs one of the two. Wait for {name} to finish, or start this one on a different GPU."
            ));
        }
        Ok(out)
    }

    // ---- holder report ---------------------------------------------------

    struct HolderReport {
        text: String,
    }

    async fn containers_on_port(port: u16) -> Vec<(String, String)> {
        let out = match run_captured(
            "docker",
            &["ps", "-a", "--format", "{{.Names}}|{{.State}}|{{.Ports}}"],
            Duration::from_secs(8),
        )
        .await
        {
            Some((rc, out)) if rc == 0 => out,
            _ => return Vec::new(),
        };
        let needle = format!(":{port}->");
        let mut hits: Vec<(String, String)> = Vec::new();
        for line in out.lines() {
            let parts: Vec<&str> = line.split('|').collect();
            if parts.len() >= 3 && parts[2].contains(&needle) {
                hits.push((parts[0].to_string(), parts[1].to_string()));
            }
        }
        hits
    }

    fn card_for_container(services: &Value, name: &str) -> Option<String> {
        services
            .as_object()?
            .iter()
            .find(|(_, s)| s.get("container_name").and_then(Value::as_str) == Some(name))
            .map(|(k, _)| k.clone())
    }

    async fn docker_proxy_holders(port: u16) -> Vec<(u32, String, String)> {
        let join = tokio::task::spawn_blocking(move || {
            let mut hits = Vec::new();
            for (pid, cmd) in procs::proc_snapshot_fresh() {
                let args: Vec<&str> = cmd.split(' ').filter(|a| !a.is_empty()).collect();
                let prog = args.first().and_then(|a| a.rsplit('/').next()).unwrap_or("");
                if prog != "docker-proxy" {
                    continue;
                }
                let mut found = false;
                let mut host_ip = String::new();
                let mut proxy_listen = false;
                for i in 0..args.len() {
                    if args[i] == "-host-port" && i + 1 < args.len() {
                        if args[i + 1] == port.to_string() {
                            found = true;
                        }
                    } else if args[i] == "-host-ip" && i + 1 < args.len() {
                        host_ip = args[i + 1].to_string();
                    } else if args[i] == "-proxy-listen" {
                        proxy_listen = true;
                    }
                }
                // docker-proxy serves both the main port AND -proxy-listen
                // health checks on it — only the main allocation blocks a
                // fresh container bind.
                if found && !proxy_listen {
                    let user = proc_username(pid);
                    hits.push((pid, user, host_ip));
                }
            }
            hits
        });
        join.await.unwrap_or_default()
    }

    /// psutil's username for a pid, via /proc uid + `id -nu` (same passwd db;
    //  the manager cannot read other users' cmdline but CAN read the uid).
    fn proc_username(pid: u32) -> String {
        let status = match std::fs::read_to_string(format!("/proc/{pid}/status")) {
            Ok(s) => s,
            Err(_) => return "?".into(),
        };
        let uid = status.lines().find_map(|l| {
            l.strip_prefix("Uid:")
                .map(|f| f.split_whitespace().nth(1).unwrap_or("0").to_string())
        });
        let uid = match uid {
            Some(u) => u,
            None => return "?".into(),
        };
        match std::process::Command::new("id").args(["-nu", &uid]).output() {
            Ok(o) if o.status.success() => {
                String::from_utf8_lossy(&o.stdout).trim().to_string()
            }
            _ => "?".into(),
        }
    }

    /// app.py `_port_holder_report` — the phrase embedded in the 409.
    async fn port_holder_report(port: u16, services: &Value) -> HolderReport {
        let mut holders: Vec<String> = Vec::new();
        let mut advice = String::new();

        let mut conts = containers_on_port(port).await;
        let proxies = docker_proxy_holders(port).await;
        conts.sort_by(|a, b| a.0.cmp(&b.0));
        for (name, state) in &conts {
            let owner = card_for_container(services, name);
            holders.push(format!(
                "container '{}' [{}, {}]",
                name,
                state,
                match &owner {
                    Some(o) => format!("card {o}"),
                    None => "no card (leftover)".to_string(),
                }
            ));
        }
        for (pid, user, host_ip) in &proxies {
            holders.push(format!(
                "docker-proxy pid {pid} ({}) on {}:{port}",
                if user.is_empty() { "?" } else { user },
                if host_ip.is_empty() { "0.0.0.0" } else { host_ip },
            ));
        }
        if !conts.is_empty() {
            let names = conts
                .iter()
                .map(|(n, _)| n.as_str())
                .collect::<Vec<_>>()
                .join(" ");
            let tracked = conts
                .iter()
                .any(|(n, _)| card_for_container(services, n).is_some());
            advice = if tracked {
                format!("stop the card that owns it first, or: docker rm -f {names}")
            } else {
                format!("clear the leftover: docker rm -f {names}")
            };
        } else if !proxies.is_empty() {
            advice = "no container publishes this port — dockerd itself is keeping the allocation; release it with: sudo systemctl restart docker".to_string();
        } else {
            for pid in port_holder_pids(port).await {
                let cmd = purge_cmdline(pid).unwrap_or_default();
                if cmd.is_empty() {
                    holders.push(format!("pid {pid}"));
                } else {
                    let cut: String = cmd.chars().take(120).collect();
                    holders.push(format!("pid {pid}: {cut}"));
                }
            }
            if holders.is_empty() {
                advice = format!("the holder belongs to another user and is invisible to the manager; identify it with: sudo ss -ltnp '( sport = :{port} )'");
            }
        }

        let mut text = if holders.is_empty() {
            "holder unknown".to_string()
        } else {
            format!("held by {}", holders.join("; "))
        };
        if !advice.is_empty() {
            text = format!("{text} — {advice}");
        }
        HolderReport { text }
    }

    // ---- process running with env overrides ------------------------------

    /// run_script with app.py:4422-4430's env operations: PORT/HOST removed,
    /// the dialog's PARALLEL_MODE/PORT(/KV_CACHE) set. The python env is
    /// os.environ.copy(); the shell's own environment is the equivalent
    /// source (the drop-in's MANAGER_* vars travel along, as in python).
    async fn run_script_env(
        path: &str,
        timeout: Duration,
        extra: &[(String, String)],
    ) -> RunOut {
        let path = path.to_string();
        let extra: Vec<(String, String)> = extra.to_vec();
        let join = tokio::task::spawn_blocking(move || {
            let mut cmd = std::process::Command::new("bash");
            cmd.arg(&path)
                .stdin(Stdio::null())
                .stdout(Stdio::piped())
                .stderr(Stdio::piped())
                .env_remove("PORT")
                .env_remove("HOST");
            for (k, v) in &extra {
                cmd.env(k, v);
            }
            let child = match cmd.spawn() {
                Err(e) => {
                    return RunOut::Exc(format!("{path}: {e}"));
                }
                Ok(c) => c,
            };
            wait_child(child, path, timeout)
        });
        let margin = timeout + Duration::from_millis(500);
        match tokio::time::timeout(margin, join).await {
            Ok(Ok(out)) => out,
            _ => RunOut::Timeout,
        }
    }

    /// subprocess.run(['bash', '-c', cmd], ...) for the model_path arm.
    async fn run_argv(argv: &[&str], timeout: Duration) -> RunOut {
        let argv: Vec<String> = argv.iter().map(|s| s.to_string()).collect();
        let join = tokio::task::spawn_blocking(move || {
            let mut cmd = std::process::Command::new(&argv[0]);
            cmd.args(&argv[1..])
                .stdin(Stdio::null())
                .stdout(Stdio::piped())
                .stderr(Stdio::piped());
            let child = match cmd.spawn() {
                Err(e) => {
                    return RunOut::Exc(format!("{}: {e}", argv[0]));
                }
                Ok(c) => c,
            };
            wait_child(child, argv[0].clone(), timeout)
        });
        let margin = timeout + Duration::from_millis(500);
        match tokio::time::timeout(margin, join).await {
            Ok(Ok(out)) => out,
            _ => RunOut::Timeout,
        }
    }

    fn wait_child(
        mut child: std::process::Child,
        label: String,
        timeout: Duration,
    ) -> RunOut {
        let deadline = Instant::now() + timeout;
        let mut stdout_pipe = child.stdout.take();
        let mut stderr_pipe = child.stderr.take();
        // python's subprocess.run blocks reading the pipes; read on threads.
        let out_join = std::thread::spawn(move || {
            let mut buf = Vec::new();
            if let Some(p) = stdout_pipe.as_mut() {
                let _ = std::io::Read::read_to_end(p, &mut buf);
            }
            buf
        });
        let err_join = std::thread::spawn(move || {
            let mut buf = Vec::new();
            if let Some(p) = stderr_pipe.as_mut() {
                let _ = std::io::Read::read_to_end(p, &mut buf);
            }
            buf
        });
        loop {
            match child.try_wait() {
                Ok(Some(status)) => {
                    let stdout = String::from_utf8_lossy(&out_join.join().unwrap_or_default())
                        .into_owned();
                    let stderr = String::from_utf8_lossy(&err_join.join().unwrap_or_default())
                        .into_owned();
                    return RunOut::Done {
                        code: status.code().unwrap_or(-1),
                        stdout,
                        stderr,
                    };
                }
                Ok(None) => {
                    if Instant::now() >= deadline {
                        let _ = child.kill();
                        let _ = child.wait();
                        return RunOut::Timeout;
                    }
                    std::thread::sleep(Duration::from_millis(50));
                }
                Err(e) => {
                    let _ = child.kill();
                    return RunOut::Exc(format!("{label}: {e}"));
                }
            }
        }
    }

    /// services.rs's run_captured pattern kept local so docker caps match
    /// the python route (8/10/90s per call, not the status probe's 3s).
    async fn run_captured(
        program: &str,
        args: &[&str],
        cap: Duration,
    ) -> Option<(i32, String)> {
        let program = program.to_string();
        let args: Vec<String> = args.iter().map(|s| s.to_string()).collect();
        let join = tokio::task::spawn_blocking(move || {
            let mut child = match std::process::Command::new(&program)
                .args(&args)
                .stdin(Stdio::null())
                .stdout(Stdio::piped())
                .stderr(Stdio::null())
                .spawn()
            {
                Err(_) => return None,
                Ok(c) => c,
            };
            let deadline = Instant::now() + cap;
            loop {
                match child.try_wait() {
                    Ok(Some(st)) => {
                        let mut out = Vec::new();
                        if let Some(mut o) = child.stdout.take() {
                            let _ = std::io::Read::read_to_end(&mut o, &mut out);
                        }
                        return Some((
                            st.code().unwrap_or(-1),
                            String::from_utf8_lossy(&out).into_owned(),
                        ));
                    }
                    Ok(None) => {
                        if Instant::now() >= deadline {
                            let _ = child.kill();
                            let _ = child.wait();
                            return None;
                        }
                        std::thread::sleep(Duration::from_millis(20));
                    }
                    Err(_) => {
                        let _ = child.kill();
                        return None;
                    }
                }
            }
        });
        match tokio::time::timeout(cap + Duration::from_millis(500), join).await {
            Ok(Ok(r)) => r,
            _ => None,
        }
    }

    #[cfg(test)]
    mod unit {
        use serde_json::json;

        use super::*;

        #[test]
        fn py_int_semantics() {
            assert_eq!(py_int(&json!("42")), Ok(42));
            assert_eq!(py_int(&json!(" 8_0_8_0 ")), Ok(8080));
            assert_eq!(py_int(&json!("+16")), Ok(16));
            assert_eq!(py_int(&json!("4_2_")), Err("ValueError"));
            assert_eq!(py_int(&json!("abc")), Err("ValueError"));
            assert_eq!(py_int(&json!(null)), Err("TypeError"));
            assert_eq!(py_int(&json!([1])), Err("TypeError"));
            assert_eq!(py_int(&json!(true)), Ok(1));
            assert_eq!(py_int(&json!(3.7)), Ok(3));
        }

        #[test]
        fn py_float_semantics() {
            assert_eq!(py_float(&json!("0.5")), Ok(0.5));
            assert_eq!(py_float(&json!(" 1e-1 ")), Ok(0.1));
            assert!(py_float(&json!("nan")).unwrap().is_nan());
            assert_eq!(py_float(&json!("abc")), Err("ValueError"));
            assert_eq!(py_float(&json!({"a":1})), Err("TypeError"));
        }

        #[test]
        fn py_float_str_matches_python_repr() {
            assert_eq!(py_float_str(0.9), "0.9");
            assert_eq!(py_float_str(0.62), "0.62");
            assert_eq!(py_float_str(1.0), "1.0");
        }

        #[test]
        fn chain_semantics() {
            let d = json!({"gpus": [], "port": "0"});
            let dp = json!({"gpus": [3]});
            // falsy [] falls through to dp; falsy "0" (str) falls to default
            assert_eq!(chain_or(&[d.get("gpus"), dp.get("gpus")], &json!([0])), &json!([3]));
            assert_eq!(
                chain_or(&[d.get("port"), dp.get("port")], &json!(8000)),
                &json!("0")
            );
            let d2 = json!({"dtype": null});
            // present null wins over dp (get with default, not `or`)
            assert_eq!(chain_get2(&d2, "dtype", &dp, "dtype", &json!("auto")), &json!(null));
        }

        #[test]
        fn claim_messages_format_like_python() {
            // occupancy join + the two canned sentences (frozen wording).
            let name = "Test Card";
            let occ = "GPU 0: claims ~15.5 GB, 2.4 GB free of 16.0";
            let msg = format!(
                "{name}: the {}% VRAM claim does not fit the live cards — {occ}. Using {}% for this start (a smaller KV cache); the saved setting is unchanged.",
                (0.97_f64 * 100.0) as i64,
                (0.605_f64 * 100.0) as i64,
            );
            assert_eq!(
                msg,
                "Test Card: the 97% VRAM claim does not fit the live cards — GPU 0: claims ~15.5 GB, 2.4 GB free of 16.0. Using 60% for this start (a smaller KV cache); the saved setting is unchanged."
            );
        }
    }

    // ==================================================================
    // I.5a — POST /api/stop_all (app.py l.4733 `stop_all`, l.4703
    // `_stop_all_local`, l.4818 `_purge_strays`): the "Unload all" button.
    //
    // The lean loop, exactly as python writes it: per card, a forced status
    // check, then — only when running — the requested-stop timestamp and the
    // stop script under a 30 s budget (the per-card Stop route gives it 90;
    // Unload all has the whole fleet to get through). Unlike per-card Stop it
    // does NOT wait for death, does not ring the harness/gateway bells and
    // does not flush the ledger: the purge below is what reclaims, and it
    // does that by signature rather than by waiting.
    //
    // `_purge_strays` is scoped to the cards: each card's own
    // `process_pattern` and `container_name`, never a free-for-all sweep, so
    // an unrelated process that happens to say "strata" is left alone. Kills
    // are same-UID only, exclude our own ancestor chain and the
    // PURGE_EXCLUDES signatures, SIGTERM first then SIGKILL for survivors
    // whose command line still matches (a recycled pid must not be hit).
    // Containers get `docker stop -t 25` AND `docker rm -f` — the exited
    // container is what kept a published port bound after Unload all on
    // 2026-12-19 — and the report names every port still held so the button
    // cannot imply it fixed what it did not.
    //
    // Parity notes where the two engines could drift:
    //   * python reads the CACHED process snapshot (TTL 1 s) for the pattern
    //     pass and a FRESH /proc read per pid for the escalation — mirrored
    //     (`procs::proc_snapshot()` then `cmdline_of`).
    //   * `cmd[:120]` is characters, not bytes.
    //   * a truthy non-string `process_pattern` / a truthy non-dict
    //     `default_params` crashes python (TypeError / AttributeError) — the
    //     500 envelope, not a skip; falsy oddities skip like python's `if not`.
    //   * `int(port)` on a string raises ValueError, which python catches and
    //     turns into "skip this card"; a port outside 0..=65535 raises
    //     OverflowError inside the bind probe, which python does NOT catch.
    //   * rust's `regex` crate rejects patterns python's `re` accepts
    //     (lookahead); such a pattern is skipped exactly as python skips an
    //     invalid one. Card patterns on this rig are plain substrings.
    // ==================================================================

    /// app.py l.4746: never touch these, even when a card's pattern matches
    /// (the manager's own stack, and the Hermes agent — its profile name can
    /// contain 'strata').
    const PURGE_EXCLUDES: [&str; 6] = [
        "shim.py",
        "/app/app.py",
        "gui.py",
        "media_gallery.py",
        "hermes",
        "node_modules",
    ];

    pub async fn handle_stop_all(
        State(proxy): State<proxy::Proxy>,
        ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
        req: axum::extract::Request,
    ) -> Response {
    // Answering this from the shell skips Flask's before_request, so the
    // wall has to run here: relayed traffic used to pass it on the way in.
    let headers = req.headers().clone();
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
        if !activated() {
            return relay_untouched(proxy, req).await;
        }
        let services = crate::config_read::services().unwrap_or(json!({}));
        let results = stop_all_local(&services).await;
        match purge_strays(&services).await {
            Ok(purge) => json_status(
                StatusCode::OK,
                json!({"success": true, "results": results, "purge": purge}),
            ),
            Err(ty) => crate::config_write::crash_envelope(&ty),
        }
    }

    /// app.py l.4703 `_stop_all_local` — per-card stop with a 30 s budget.
    async fn stop_all_local(services: &Value) -> Value {
        let empty = Map::new();
        let map = services.as_object().unwrap_or(&empty);
        let probe = ServicesProbe::new();
        let mut results = Map::new();
        for (key, svc) in map {
            let status = probe.status(key, svc).await;
            if status.get("status").and_then(Value::as_str) != Some("running") {
                results.insert(key.clone(), json!({"success": true, "message": "not running"}));
                continue;
            }
            // The watchdog must read this death as requested. The file twin is
            // what the shell's tick re-reads (same gate as per-card Stop).
            if watchdog::owner_is_shell() {
                let now = SystemTime::now()
                    .duration_since(UNIX_EPOCH)
                    .map(|d| d.as_secs_f64())
                    .unwrap_or(0.0);
                watchdog::write_stop_ts(key, now);
            }
            let entry = match svc.get("stop_script") {
                // service['stop_script'] KeyError -> str(e) == "'stop_script'"
                None => json!({"success": false, "message": "'stop_script'"}),
                Some(Value::String(script)) => match run_script(script, Duration::from_secs(30)).await {
                    RunOut::Done { code, stderr, .. } => {
                        if code == 0 {
                            json!({"success": true, "message": "stopped"})
                        } else {
                            json!({"success": false, "message": stderr})
                        }
                    }
                    // subprocess.TimeoutExpired -> str(e), the args list repr.
                    RunOut::Timeout => json!({"success": false, "message":
                        format!("Command '['bash', '{}']' timed out after 30 seconds", script)}),
                    RunOut::Exc(msg) => json!({"success": false, "message": msg}),
                },
                // run_script(None) / run_script(5): the os.PathLike complaint.
                Some(other) => json!({"success": false, "message": format!(
                    "expected str, bytes or os.PathLike object, not {}",
                    run_script_type_name(other)
                )}),
            };
            results.insert(key.clone(), entry);
        }
        Value::Object(results)
    }

    /// app.py l.4818 `_purge_strays(dry_run=False)`. The Err arm is the
    /// exception class python would let escape to the global errorhandler.
    async fn purge_strays(services: &Value) -> Result<Value, String> {
        let empty = Map::new();
        let map = services.as_object().unwrap_or(&empty);
        let before = shmem_kb();
        let keep = keep_pids();
        let mut killed: Vec<Value> = Vec::new();

        // 1. pattern kills, scoped to each card's own signature.
        for (key, svc) in map {
            let pattern = match svc.get("process_pattern") {
                Some(v) if truthy(Some(v)) => match v.as_str() {
                    Some(p) => p.to_string(),
                    None => return Err("TypeError".to_string()),
                },
                _ => continue,
            };
            let Ok(rx) = regex::Regex::new(&pattern) else {
                continue; // python: except re.error
            };
            for (pid, cmd) in procs::proc_snapshot() {
                if keep.contains(&pid) || !rx.is_match(&cmd) {
                    continue;
                }
                let low = cmd.to_lowercase();
                if PURGE_EXCLUDES.iter().any(|x| low.contains(x)) {
                    continue;
                }
                let Some(rss) = owned_rss_kb(pid) else {
                    continue; // someone else's, or already gone
                };
                unsafe { libc::kill(pid as i32, libc::SIGTERM) };
                killed.push(json!({
                    "pid": pid,
                    "service": key,
                    "rss_kb": rss,
                    "cmd": head_chars(&cmd, 120),
                }));
            }
        }

        // 2. containers: stop, then remove (an exited container still owns its
        // published-port allocation).
        let mut containers: Vec<String> = Vec::new();
        for (_key, svc) in map {
            let name = match svc.get("container_name").and_then(Value::as_str) {
                Some(s) if !s.is_empty() => s.to_string(),
                // falsy -> skipped; a non-string would make subprocess.run
                // raise TypeError inside the try, and both calls are caught.
                _ => continue,
            };
            if let Some((rc, _)) =
                run_captured("docker", &["stop", "-t", "25", &name], Duration::from_secs(40)).await
            {
                if rc == 0 {
                    containers.push(name.clone());
                }
            }
            let _ = run_captured("docker", &["rm", "-f", &name], Duration::from_secs(30)).await;
        }

        // 3. escalate survivors — re-read the command line so a recycled pid
        // cannot be hit, and re-check the excludes.
        for entry in &killed {
            let pid = match entry.get("pid").and_then(Value::as_u64) {
                Some(p) => p as u32,
                None => continue,
            };
            let cmd = match cmdline_of(pid) {
                Some(c) => c,
                None => continue,
            };
            let svc_key = entry.get("service").and_then(Value::as_str).unwrap_or("");
            let pat = match map.get(svc_key).and_then(|s| s.get("process_pattern")).and_then(Value::as_str) {
                Some(p) => p,
                None => continue,
            };
            let Ok(rx) = regex::Regex::new(pat) else {
                continue;
            };
            let low = cmd.to_lowercase();
            if rx.is_match(&cmd) && !PURGE_EXCLUDES.iter().any(|x| low.contains(x)) {
                unsafe { libc::kill(pid as i32, libc::SIGKILL) };
            }
        }

        tokio::time::sleep(Duration::from_secs(1)).await;
        let after = shmem_kb();

        // 4. report card: which ports are still held, and by whom.
        let mut ports_held = Map::new();
        for (_key, svc) in map {
            let dp = match svc.get("default_params") {
                None | Some(Value::Null) => continue,
                Some(Value::Object(m)) => m.clone(),
                Some(v) if !truthy(Some(v)) => continue,
                // `{}.get` on a truthy list/str -> AttributeError, uncaught.
                Some(_) => return Err("TypeError".to_string()),
            };
            let port = match dp.get("port") {
                None | Some(Value::Null) => continue,
                Some(Value::Number(n)) => n.as_f64().map(|f| f as i64),
                Some(Value::Bool(b)) => Some(if *b { 1 } else { 0 }),
                // int('abc') / int('80.5') -> ValueError, caught -> skip card.
                Some(Value::String(s)) => s.trim().parse::<f64>().ok().map(|f| f as i64),
                Some(_) => continue,
            };
            let port = match port {
                Some(p) => p,
                None => continue,
            };
            if !(0..=65535).contains(&port) {
                // socket.bind raises OverflowError, outside python's try.
                return Err("OverflowError".to_string());
            }
            let port = port as u16;
            if port_in_use(port).await {
                let report = port_holder_report(port, services).await;
                ports_held.insert(port.to_string(), json!(report.text));
            }
        }

        let freed = crate::inst_probe::round_half_even(
            before.saturating_sub(after) as f64 / 1048576.0,
            1,
        );
        Ok(json!({
            "killed": killed,
            "containers": containers,
            "ports_still_held": Value::Object(ports_held),
            "freed_gb": freed,
        }))
    }

    /// app.py `_shmem_kb`: the Shmem: line of /proc/meminfo, kB.
    fn shmem_kb() -> u64 {
        match std::fs::read_to_string("/proc/meminfo") {
            Ok(txt) => {
                for ln in txt.lines() {
                    if ln.starts_with("Shmem:") {
                        return ln
                            .split_whitespace()
                            .nth(1)
                            .and_then(|v| v.parse().ok())
                            .unwrap_or(0);
                    }
                }
                0
            }
            Err(_) => 0,
        }
    }

    /// app.py `_purge_keep_pids`: our pid, our parent, and the ancestor chain
    /// (never kill the launcher that started us).
    fn keep_pids() -> std::collections::HashSet<u32> {
        let mut keep = std::collections::HashSet::new();
        let me = std::process::id();
        keep.insert(me);
        keep.insert(unsafe { libc::getppid() } as u32);
        let mut pid = me;
        for _ in 0..16 {
            let Ok(stat) = std::fs::read_to_string(format!("/proc/{pid}/stat")) else {
                break;
            };
            // comm is parenthesized and may contain spaces: take what follows
            // the LAST ')' — field 2 there is the parent pid, python's way too.
            let Some(rest) = stat.rsplit(')').next() else {
                break;
            };
            let Some(ppid) = rest.split_whitespace().nth(1).and_then(|s| s.parse::<i64>().ok()) else {
                break;
            };
            if ppid <= 1 {
                break;
            }
            keep.insert(ppid as u32);
            pid = ppid as u32;
        }
        keep
    }

    /// app.py `_purge_owned_rss_kb`: kB RSS of OUR user's process, None if it
    /// belongs to someone else or is gone.
    fn owned_rss_kb(pid: u32) -> Option<u64> {
        use std::os::unix::fs::MetadataExt;
        let meta = std::fs::metadata(format!("/proc/{pid}")).ok()?;
        if meta.uid() != unsafe { libc::getuid() } {
            return None;
        }
        match std::fs::read_to_string(format!("/proc/{pid}/status")) {
            Ok(txt) => {
                for ln in txt.lines() {
                    if ln.starts_with("VmRSS:") {
                        return ln.split_whitespace().nth(1).and_then(|v| v.parse().ok());
                    }
                }
                Some(0)
            }
            Err(_) => None,
        }
    }

    /// app.py `_purge_cmdline`: /proc/<pid>/cmdline with NULs turned into
    /// spaces, or None once the process has exited.
    fn cmdline_of(pid: u32) -> Option<String> {
        let raw = std::fs::read(format!("/proc/{pid}/cmdline")).ok()?;
        Some(String::from_utf8_lossy(&raw).replace('\0', " "))
    }

    /// str[:n] in characters, not bytes.
    fn head_chars(s: &str, n: usize) -> String {
        s.chars().take(n).collect()
    }

    /// The name python would print in a TypeError message. (The launcher's
    /// own `py_type_name` folds numbers to "int-or-float" for its messages;
    /// run_script's complaint names the real type, so this one splits them.)
    fn run_script_type_name(v: &Value) -> &'static str {
        match v {
            Value::Null => "NoneType",
            Value::Bool(_) => "bool",
            Value::Number(n) => {
                if n.is_f64() {
                    "float"
                } else {
                    "int"
                }
            }
            Value::String(_) => "str",
            Value::Array(_) => "list",
            Value::Object(_) => "dict",
        }
    }

    #[cfg(test)]
    mod purge_tests {
        use super::*;

        #[test]
        fn the_purge_never_touches_our_own_ancestor_chain() {
            // Killing the launcher that started us would end the manager
            // mid-stop.
            let keep = keep_pids();
            let me = std::process::id();
            assert!(keep.contains(&me));
            assert!(keep.contains(&(unsafe { libc::getppid() } as u32)));
            // The chain is parsed from /proc/<pid>/stat AFTER the last ')':
            // comm may contain spaces and parentheses, and a field-index parse
            // lands on the wrong column exactly the way python's
            // split(')', 1)[-1] avoids.
            let stat = std::fs::read_to_string(format!("/proc/{me}/stat")).unwrap();
            let ppid = stat
                .rsplit(')')
                .next()
                .unwrap()
                .split_whitespace()
                .nth(1)
                .unwrap()
                .parse::<u32>()
                .unwrap();
            assert_eq!(ppid, unsafe { libc::getppid() } as u32);
        }

        #[test]
        fn a_dead_pid_has_no_command_line() {
            // The escalation re-reads it for exactly this reason: a pid that
            // died between the SIGTERM and the SIGKILL must not be reported,
            // and a recycled one must not be hit.
            assert!(cmdline_of(u32::MAX).is_none());
            let ours = cmdline_of(std::process::id()).unwrap();
            // NUL-joined argv rendered with spaces, like python's
            // `open(...).read().replace('\0', ' ')`.
            assert!(!ours.is_empty());
            assert!(!ours.contains('\0'));
        }

        #[test]
        fn the_killed_report_truncates_in_characters_not_bytes() {
            // python slices str[:120]; a byte slice would cut a multibyte argv
            // in half and the report would carry mojibake.
            let s = "é".repeat(200);
            assert_eq!(head_chars(&s, 5), "ééééé");
            assert_eq!(head_chars(&s, 120).chars().count(), 120);
        }

        #[test]
        fn run_script_names_the_type_python_would_name() {
            // subprocess.run(None) -> "expected str, bytes or os.PathLike
            // object, not NoneType": the message the dashboard shows for a bad
            // stop_script field. The launcher's own py_type_name folds numbers
            // because its messages never carry the type; this one does.
            assert_eq!(run_script_type_name(&Value::Null), "NoneType");
            assert_eq!(run_script_type_name(&json!(5)), "int");
            assert_eq!(run_script_type_name(&json!(5.0)), "float");
            assert_eq!(run_script_type_name(&json!(true)), "bool");
            assert_eq!(run_script_type_name(&json!("x")), "str");
            assert_eq!(run_script_type_name(&json!([])), "list");
            assert_eq!(run_script_type_name(&json!({})), "dict");
        }
    }
}

#[cfg(unix)]
pub use start_g7::{handle_start, handle_stop_all};

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn flag_parses_like_the_other_owner_flags() {
        let _g = crate::test_env::env_lock();
        let _e = crate::test_env::EnvRestore::new(&["MANAGER_LAUNCHER_OWNER"]);
        // (activated() reads the env; set/remove around the assertion)
        std::env::set_var("MANAGER_LAUNCHER_OWNER", "shell");
        assert!(activated());
        std::env::set_var("MANAGER_LAUNCHER_OWNER", "backend");
        assert!(!activated());
        std::env::remove_var("MANAGER_LAUNCHER_OWNER");
        assert!(!activated());
    }

    #[test]
    fn bad_regex_matches_nothing() {
        assert!(!any_pid_matching("(["));
    }
}
