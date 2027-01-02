//! Phase G.1: the SearXNG card cluster, answered by the shell.
//!
//!   POST /api/installer/searxng/toggle      power button (docker start/stop)
//!   GET  /api/installer/searxng/engines     merged engine catalog
//!   POST /api/installer/searxng/engines     apply [{name, disabled}, ...]
//!
//! This is the first slice of the G epic (launcher/jobs/installer). It was
//! chosen because it is the one installer cluster with NO in-memory state:
//! installer.py's searxng_* functions touch only the docker CLI, one host
//! directory (~/.llm-manager/searxng) and one cache file, so no Python-side
//! stand-down flag is needed — the same class as the E writers. The job
//! threads (JOBS dict) and the detection sweep behind /api/installer/status
//! stay relayed; they own live state the shell cannot mirror from a second
//! process.
//!
//! Mirrored semantics, each against installer.py (line numbers at write time):
//! * `_run` (l.300): combined stdout+stderr, timeout -> (124, 'timeout') with
//!   the child killed. Spawn failure reports (1, str(error)) like Python's
//!   except arm; unreachable behind the which() guards the callers use.
//! * `detect_searxng` (l.2745): docker bool from shutil.which; the `ps -a`
//!   Status probe; 'running' is the FIRST word equal to 'Up'; api_ok is a
//!   literal substring check on the curl subprocess's combined text.
//! * `searxng_toggle` (l.2766): action whitelist, docker missing -> 'Docker
//!   is not available', failure message is the combined text TRIMMED and cut
//!   to 300 CHARS (Python [:300]), falling back to 'docker {action} failed'
//!   when the text is empty. Success response re-runs detect.
//! * `searxng_engines` (l.2779): image defaults read out of the running
//!   container (`docker exec … cat /usr/local/searxng/searx/settings.yml`,
//!   40 s), cached to engines_cache.json so the panel works while stopped;
//!   cache fallback only when the exec path produced nothing; the merge keeps
//!   defaults order, first name wins, override `disabled` beats default,
//!   categories stringified and capped at 5, `overridden` marks the override.
//! * `searxng_set_engines` (l.2868): body updates must be a NON-EMPTY LIST
//!   (missing key -> None -> the same 400), first 300 entries, blank names
//!   skipped (`str(x or '')` then strip), unknown names appended as
//!   {'name': …, 'disabled': …}, write, permission-retry via
//!   `_searxng_fix_dir_perms` (l.2834), and the container restarts ONLY if it
//!   was actually running.
//!
//! YAML: Python parses with yaml.safe_load and rewrites with
//! yaml.safe_dump(sort_keys=False). The shell uses serde_yaml, which also
//! preserves mapping order, so semantics (key order, values, round-trip)
//! match. Quote-style of the rewritten settings.yml can differ between the
//! two serializers; that is invisible to both owners — every reader re-parses
//! the file, no reader compares its bytes — while the HTTP responses stay
//! byte-parity via flask_json as always.
//!
//! Deliberate divergences, all in unreachable-on-real-input branches:
//! * Python's str(exc) text for unreadable/unparseable settings.yml is
//!   PyYAML's; the shell's is serde_yaml's/io's. The prefixes ('settings.yml
//!   unreadable: ', 'could not write settings.yml: ') are identical.
//! * a non-string body['action'] makes Python raise AttributeError (500);
//!   the shell treats it as the whitelist miss (400). A list/dict engine
//!   name stringifies via JSON, not Python repr.
//! * YAML 1.1 vs 1.2 bool words ('yes'/'no'): PyYAML reads them as bools,
//!   serde_yaml as strings. Real settings.yml uses true/false.

use axum::body::Bytes;
use axum::extract::{ConnectInfo, State};
use axum::response::Response;
use serde_json::{json, Map, Value};
use serde_yaml::Value as Yaml;
use std::path::PathBuf;

use crate::config_read::json_status;

const SEARXNG_CONTAINER: &str = "llm-manager-searxng"; // installer.py l.2740
pub(crate) const SEARXNG_PORT: u64 = 8899; // installer.py l.2742
const IMAGE_DEFAULTS_PATH: &str = "/usr/local/searxng/searx/settings.yml";

fn searxng_dir() -> PathBuf {
    // installer.py l.2741: Path.home() / '.llm-manager' / 'searxng'
    let home = std::env::var_os("HOME").map(PathBuf::from).unwrap_or_default();
    home.join(".llm-manager").join("searxng")
}

/// shutil.which('docker') equivalent: first PATH entry where the name exists
/// as an executable file. Windows mirrors shutil's "file exists" shape
/// (PATHEXT approximated; the docker CLI ships docker.exe on PATH there).
fn which(cmd: &str) -> Option<PathBuf> {
    let path = std::env::var_os("PATH")?;
    for dir in std::env::split_paths(&path) {
        #[allow(unused_mut)] // mut only on the Windows .exe probe
        let mut cand = dir.join(cmd);
        if !cand.is_file() {
            #[cfg(windows)]
            {
                cand = PathBuf::from(format!("{}.exe", cand.display()));
                if !cand.is_file() {
                    continue;
                }
            }
            #[cfg(not(windows))]
            continue;
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            if let Ok(md) = cand.metadata() {
                if md.permissions().mode() & 0o111 == 0 {
                    continue;
                }
            }
        }
        return Some(cand);
    }
    None
}

/// installer.py `_run` (l.300): (rc, combined stdout+stderr); a timeout kills
/// the child and reports (124, 'timeout'); a spawn failure reports
/// (1, str(exception)) — unreachable behind a which() guard on real boxes.
fn run(argv: &[&str], timeout_s: u64) -> (i32, String) {
    use std::io::Read;
    use std::process::Stdio;
    let Some((head, rest)) = argv.split_first() else {
        return (1, "empty command".into());
    };
    let mut cmd = std::process::Command::new(head);
    cmd.args(rest)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => return (1, e.to_string()),
    };
    let out_h = child.stdout.take().map(|mut p| {
        std::thread::spawn(move || {
            let mut buf = Vec::new();
            let _ = p.read_to_end(&mut buf);
            buf
        })
    });
    let err_h = child.stderr.take().map(|mut p| {
        std::thread::spawn(move || {
            let mut buf = Vec::new();
            let _ = p.read_to_end(&mut buf);
            buf
        })
    });
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(timeout_s);
    let mut timed_out = false;
    let status = loop {
        match child.try_wait() {
            Ok(Some(s)) => break s,
            Ok(None) => {
                if std::time::Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    timed_out = true;
                    break std::process::ExitStatus::default();
                }
                std::thread::sleep(std::time::Duration::from_millis(50));
            }
            Err(_) => break std::process::ExitStatus::default(),
        }
    };
    if timed_out {
        return (124, "timeout".into());
    }
    let stdout = out_h
        .map(|h| h.join().unwrap_or_default())
        .unwrap_or_default();
    let stderr = err_h
        .map(|h| h.join().unwrap_or_default())
        .unwrap_or_default();
    let text = format!(
        "{}{}",
        String::from_utf8_lossy(&stdout),
        String::from_utf8_lossy(&stderr)
    );
    (status.code().unwrap_or(-1), text)
}

// --- Python truthiness / str() over JSON-normalised YAML values ---

fn py_bool(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

fn py_str(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Number(n) => n.to_string(),
        Value::Bool(b) => (if *b { "True" } else { "False" }).into(),
        Value::Null => "None".into(),
        other => serde_json::to_string(other).unwrap_or_default(),
    }
}

fn yaml_get_json(v: &Yaml) -> Value {
    // lossless-enough YAML->JSON for the engine rows and the cache file
    match v {
        Yaml::Null => Value::Null,
        Yaml::Bool(b) => Value::Bool(*b),
        Yaml::Number(n) => serde_json::from_str(&n.to_string()).unwrap_or(Value::Null),
        Yaml::String(s) => Value::String(s.clone()),
        Yaml::Sequence(seq) => Value::Array(seq.iter().map(yaml_get_json).collect()),
        Yaml::Mapping(m) => {
            let mut obj = Map::new();
            for (k, v) in m {
                obj.insert(py_str(&yaml_get_json(k)), yaml_get_json(v));
            }
            Value::Object(obj)
        }
        Yaml::Tagged(t) => yaml_get_json(&t.value),
    }
}

/// `data.get('engines') or []` as JSON items, after safe_load -> JSON.
fn engines_items(data: &Value) -> Vec<Value> {
    data.get("engines")
        .and_then(|e| e.as_array().cloned())
        .unwrap_or_default()
}

/// installer.py `detect_searxng` (l.2745).
pub(crate) fn detect() -> Value {
    let dir = searxng_dir();
    let mut out = Map::new();
    out.insert("installed".into(), json!(false));
    out.insert("running".into(), json!(false));
    out.insert("api_ok".into(), json!(false));
    let docker = which("docker");
    out.insert("docker".into(), json!(docker.is_some()));
    out.insert("port".into(), json!(SEARXNG_PORT));
    out.insert("container".into(), json!(SEARXNG_CONTAINER));
    out.insert("dir".into(), json!(dir.display().to_string()));
    let Some(docker) = docker else { return Value::Object(out) };
    let docker = docker.to_str().unwrap_or("").to_string();
    let (rc, txt) = run(
        &[
            &docker,
            "ps",
            "-a",
            "--filter",
            &format!("name=^/{SEARXNG_CONTAINER}$"),
            "--format",
            "{{.Status}}",
        ],
        10,
    );
    if rc != 0 || txt.trim().is_empty() {
        return Value::Object(out);
    }
    out.insert("installed".into(), json!(true));
    let running = txt.trim().split_whitespace().next() == Some("Up");
    out.insert("running".into(), json!(running));
    if running {
        let (_, txt2) = run(
            &[
                "curl",
                "-s",
                "-m",
                "4",
                &format!("http://127.0.0.1:{SEARXNG_PORT}/search?q=test&format=json"),
            ],
            8,
        );
        out.insert("api_ok".into(), json!(txt2.contains("\"results\"")));
    }
    Value::Object(out)
}

/// installer.py `searxng_toggle` (l.2766).
fn toggle(action: &str) -> Result<(), String> {
    if action != "start" && action != "stop" {
        return Err("action must be start or stop".into());
    }
    let Some(docker) = which("docker") else {
        return Err("Docker is not available".into());
    };
    let (rc, txt) = run(
        &[docker.to_str().unwrap_or(""), action, SEARXNG_CONTAINER],
        30,
    );
    if rc != 0 {
        let msg = if txt.trim().is_empty() {
            format!("docker {action} failed")
        } else {
            txt.trim().to_string()
        };
        return Err(msg.chars().take(300).collect());
    }
    Ok(())
}

/// installer.py `searxng_engines` (l.2779).
fn engines() -> Result<Vec<Value>, String> {
    let dir = searxng_dir();
    let cache = dir.join("engines_cache.json");
    let mut defaults: Option<Vec<Value>> = None;
    if let Some(docker) = which("docker") {
        let (rc, txt) = run(
            &[
                docker.to_str().unwrap_or(""),
                "exec",
                SEARXNG_CONTAINER,
                "cat",
                IMAGE_DEFAULTS_PATH,
            ],
            40,
        );
        if rc == 0 {
            // yaml.safe_load(txt) or {}; YAMLError -> keep None
            if let Ok(parsed) = serde_yaml::from_str::<Yaml>(&txt) {
                let data = yaml_get_json(&parsed);
                let data = if data.is_null() { Value::Object(Map::new()) } else { data };
                let defs: Vec<Value> = engines_items(&data)
                    .into_iter()
                    .filter(|e| e.is_object() && py_bool(e.get("name")))
                    .collect();
                if !defs.is_empty() {
                    defaults = Some(defs.clone());
                    // cache.write_text(json.dumps(defs)) — best-effort
                    if let Ok(s) = serde_json::to_string(&defs) {
                        let _ = std::fs::write(&cache, s);
                    }
                }
            }
        }
    }
    if defaults.is_none() && cache.exists() {
        if let Ok(txt) = std::fs::read_to_string(&cache) {
            if let Ok(Value::Array(items)) = serde_json::from_str::<Value>(&txt) {
                let items: Vec<Value> = items
                    .into_iter()
                    .filter(|e| e.is_object() && py_bool(e.get("name")))
                    .collect();
                if !items.is_empty() {
                    defaults = Some(items);
                }
            }
        }
    }
    let Some(defaults) = defaults else {
        return Err("could not read the engine list (start SearXNG once to load it)".into());
    };
    let mut overrides: Vec<(String, bool)> = Vec::new();
    let sp = dir.join("settings.yml");
    if sp.exists() {
        if let Ok(txt) = std::fs::read_to_string(&sp) {
            if let Ok(hdata) = serde_yaml::from_str::<Yaml>(&txt) {
                let hdata = yaml_get_json(&hdata);
                let hdata = if hdata.is_null() { Value::Object(Map::new()) } else { hdata };
                for e in engines_items(&hdata).into_iter().filter(|e| e.is_object()) {
                    if py_bool(e.get("name")) {
                        overrides.push((py_str(e.get("name").unwrap()), py_bool(e.get("disabled"))));
                    }
                }
            }
        }
    }
    let mut out = Vec::new();
    let mut seen: Vec<String> = Vec::new();
    for e in &defaults {
        let name = py_str(e.get("name").unwrap());
        if seen.iter().any(|s| s == &name) {
            continue;
        }
        seen.push(name.clone());
        let over = overrides.iter().find(|(n, _)| *n == name);
        let disabled = match over {
            Some((_, d)) => *d,
            None => py_bool(e.get("disabled")),
        };
        let categories: Vec<String> = e
            .get("categories")
            .and_then(|c| c.as_array().cloned())
            .unwrap_or_default()
            .iter()
            .map(py_str)
            .take(5)
            .collect();
        out.push(json!({
            "name": name,
            "disabled": disabled,
            "categories": categories,
            "overridden": over.is_some(),
        }));
    }
    Ok(out)
}

/// installer.py `_searxng_fix_dir_perms` (l.2834).
fn fix_dir_perms() -> bool {
    let Some(docker) = which("docker") else { return false };
    #[cfg(not(unix))]
    {
        // pc.uid_gid() is (None, None) on Windows -> False (the comment at
        // installer.py l.2849 explains why this whole path is POSIX-only).
        let _ = docker;
        false
    }
    #[cfg(unix)]
    {
        let docker = docker.to_str().unwrap_or("").to_string();
        let (uid, gid) = (unsafe { libc::getuid() }, unsafe { libc::getgid() });
        let (rc, out) = run(
            &[
                &docker,
                "ps",
                "--filter",
                &format!("name=^/{SEARXNG_CONTAINER}$"),
                "--format",
                "{{.Names}}",
            ],
            15,
        );
        if rc == 0 && !out.trim().is_empty() {
            let (rc2, _) = run(
                &[
                    &docker,
                    "exec",
                    "-u",
                    "0",
                    SEARXNG_CONTAINER,
                    "chown",
                    "-R",
                    &format!("{uid}:{gid}"),
                    "/etc/searxng",
                ],
                20,
            );
            return rc2 == 0;
        }
        let (rc3, out3) = run(
            &[
                &docker,
                "ps",
                "-a",
                "--filter",
                &format!("name=^/{SEARXNG_CONTAINER}$"),
                "--format",
                "{{.Names}}",
            ],
            15,
        );
        if rc3 == 0 && !out3.trim().is_empty() {
            let dir = searxng_dir();
            let (rc4, _) = run(
                &[
                    &docker,
                    "run",
                    "--rm",
                    "--entrypoint",
                    "sh",
                    "-v",
                    &format!("{}:/fix", dir.display()),
                    "searxng/searxng:latest",
                    "-c",
                    &format!("chown -R {uid}:{gid} /fix"),
                ],
                60,
            );
            return rc4 == 0;
        }
        false
    }
}

/// installer.py `searxng_set_engines` (l.2868).
fn set_engines(updates: Option<&Value>) -> Result<(usize, bool), String> {
    let Some(Value::Array(updates)) = updates else {
        return Err("updates must be a non-empty list".into());
    };
    if updates.is_empty() {
        return Err("updates must be a non-empty list".into());
    }
    let sp = searxng_dir().join("settings.yml");
    if !sp.exists() {
        return Err("SearXNG settings not found — install SearXNG first".into());
    }
    let txt = match std::fs::read_to_string(&sp) {
        Ok(t) => t,
        Err(e) => return Err(format!("settings.yml unreadable: {e}")),
    };
    let mut data: Yaml = match serde_yaml::from_str(&txt) {
        Ok(d) => d,
        Err(e) => return Err(format!("settings.yml unreadable: {e}")),
    };
    if !data.is_mapping() {
        // `or {}` for empty/None documents; a scalar/list document makes
        // data.get fail in Python (AttributeError -> 500); we treat it as {}
        // like the `or {}` intends for empty documents (noted divergence).
        data = Yaml::Mapping(serde_yaml::Mapping::new());
    }
    let engines_key = Yaml::String("engines".into());
    let name_key = Yaml::String("name".into());
    let dis_key = Yaml::String("disabled".into());
    let existing: Vec<Yaml> = data
        .get(&engines_key)
        .and_then(|e| e.as_sequence().cloned())
        .unwrap_or_default();
    let mut engines: Vec<Yaml> =
        existing.into_iter().filter(|e| e.is_mapping()).collect();
    let mut by_name: Vec<(String, usize)> = Vec::new();
    for (i, e) in engines.iter().enumerate() {
        let nm = e.get(&name_key);
        if py_bool(nm.map(yaml_get_json).as_ref()) {
            by_name.push((py_str(&yaml_get_json(nm.unwrap())), i));
        }
    }
    let mut n = 0usize;
    for u in updates.iter().take(300) {
        let Some(obj) = u.as_object() else { continue };
        // str(u.get('name') or '').strip()
        let raw = obj.get("name");
        let name = if py_bool(raw) {
            py_str(raw.unwrap()).trim().to_string()
        } else {
            String::new()
        };
        if name.is_empty() {
            continue;
        }
        let idx = match by_name.iter().find(|(nm, _)| *nm == name) {
            Some((_, i)) => *i,
            None => {
                let mut m = serde_yaml::Mapping::new();
                m.insert(name_key.clone(), Yaml::String(name.clone()));
                engines.push(Yaml::Mapping(m));
                by_name.push((name.clone(), engines.len() - 1));
                engines.len() - 1
            }
        };
        let dis = py_bool(obj.get("disabled"));
        if let Some(m) = engines[idx].as_mapping_mut() {
            m.insert(dis_key.clone(), Yaml::Bool(dis));
        }
        n += 1;
    }
    if n == 0 {
        return Err("no valid engine names in updates".into());
    }
    if let Some(m) = data.as_mapping_mut() {
        m.insert(engines_key, Yaml::Sequence(engines));
    }
    let dumped = serde_yaml::to_string(&data).unwrap_or_default();
    if let Err(_e) = std::fs::write(&sp, &dumped) {
        // Container re-owns the dir at start (uid 977) — take it back and retry.
        if !fix_dir_perms() {
            return Err("could not write settings.yml (permissions)".into());
        }
        if let Err(e2) = std::fs::write(&sp, &dumped) {
            return Err(format!("could not write settings.yml: {e2}"));
        }
    }
    let mut restarted = false;
    if let Some(docker) = which("docker") {
        let docker = docker.to_str().unwrap_or("").to_string();
        let (rc, out) = run(
            &[
                &docker,
                "ps",
                "--filter",
                &format!("name=^/{SEARXNG_CONTAINER}$"),
                "--format",
                "{{.Names}}",
            ],
            15,
        );
        if rc == 0 && !out.trim().is_empty() {
            // only restart if it was actually running
            let (rc2, _) = run(&[&docker, "restart", SEARXNG_CONTAINER], 90);
            restarted = rc2 == 0;
        }
    }
    Ok((n, restarted))
}

fn silent_json(body: &Bytes) -> Value {
    // request.get_json(silent=True) or {}
    serde_json::from_slice(body).unwrap_or_else(|_| Value::Object(Map::new()))
}

pub async fn handle_toggle(
    State(proxy): State<crate::proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    headers: axum::http::HeaderMap,
    body: Bytes,
) -> Response {
    // The SearXNG engines settings and the service toggles are writes against
    // this machine; relayed they passed Flask's gate, answered here the shell
    // has to ask it itself.
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    let body = silent_json(&body);
    let action = body
        .get("action")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    if let Err(msg) = toggle(&action) {
        return json_status(
            axum::http::StatusCode::BAD_REQUEST,
            json!({"success": false, "message": msg}),
        );
    }
    let mut resp = Map::new();
    resp.insert("success".into(), json!(true));
    if let Value::Object(d) = detect() {
        for (k, v) in d {
            resp.insert(k, v);
        }
    }
    json_status(axum::http::StatusCode::OK, Value::Object(resp))
}

pub async fn handle_engines_get(
    State(proxy): State<crate::proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    headers: axum::http::HeaderMap,
) -> Response {
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    match engines() {
        Err(msg) => json_status(
            axum::http::StatusCode::BAD_REQUEST,
            json!({"success": false, "message": msg}),
        ),
        Ok(list) => json_status(
            axum::http::StatusCode::OK,
            json!({"success": true, "engines": list}),
        ),
    }
}

pub async fn handle_engines_post(
    State(proxy): State<crate::proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    headers: axum::http::HeaderMap,
    body: Bytes,
) -> Response {
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    let body = silent_json(&body);
    match set_engines(body.get("updates")) {
        Err(msg) => json_status(
            axum::http::StatusCode::BAD_REQUEST,
            json!({"success": false, "message": msg}),
        ),
        Ok((n, restarted)) => json_status(
            axum::http::StatusCode::OK,
            json!({"success": true, "updated": n as u64, "restarted": restarted}),
        ),
    }
}
