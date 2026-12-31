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

use axum::extract::{Path, State};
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
