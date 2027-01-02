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
//! What the shell cannot see yet: `installer.LAUNCHED_MEDIA_PIDS` (app.py:7086),
//! the dict of pids that route's own Start launched. It is python's third pid
//! source, and it only ever adds a process the two scans below could not find —
//! a no-port backend whose argv matches no tell (diffrhythm). Until Start is
//! ported nothing writes that dict from the shell, so Stop relies on the same
//! discovery the status card uses. Start's commit will pair its own map with
//! this one.

#![cfg(unix)]

use std::collections::{BTreeSet, HashSet};
use std::net::{SocketAddr, TcpStream, ToSocketAddrs};
use std::time::{Duration, Instant};

use axum::body::Bytes;
use axum::extract::{ConnectInfo, State};
use axum::http::{HeaderMap, StatusCode};
use axum::response::Response;
use serde_json::{json, Value};

use crate::config_read::json_status;
use crate::config_write::crash_envelope;
use crate::media_backends_gen::{
    MEDIA_BACKEND_META, MEDIA_BACKEND_PORT, MEDIA_PROCESS_ARG_TELL, MEDIA_PROCESS_TELL,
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
        let child = cmd.spawn().expect("spawn");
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
}
