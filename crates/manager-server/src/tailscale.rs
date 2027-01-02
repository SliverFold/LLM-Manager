//! Phase J.1: the Tailscale rail, answered by the shell (routes from 0.5.531).
//!
//!   GET  /api/tailscale/status   probe: installed / daemon / tailnet host /
//!                                served routes / setup + firewall hints
//!   POST /api/tailscale/serve    add or remove one tailnet-only HTTPS route
//!
//! Why the shell can own this outright (no stand-down flag, like G.1's
//! SearXNG card): every fact it reports comes from the `tailscale` CLI,
//! `systemctl is-active`, and /etc/os-release — all disk/CLI reads — and the
//! only in-process state is `_ts_cache`, a 60 s memo of the probe. Two
//! memos, one per process, cannot disagree about anything except how fresh a
//! probe is, and the panel always re-probes on `?refresh=1`.
//!
//! One cross-process read worth knowing: app.py's model-access panel derives
//! its serve_url/chat_url from its OWN _ts_state(). Until model-access moves
//! too, a serve change made here can lag that panel by up to 60 s (the
//! backend's memo, which this process cannot invalidate). Post-flip there is
//! one memo again.
//!
//! Mirrored semantics, each against app.py (line numbers at write time):
//! * `_ts_exe` (l.6892): PATH first; the Windows %PROGRAMFILES% fallbacks
//!   only when PATH misses. '' means "not installed" and drives both the
//!   127 probe result and the POST's 409.
//! * `_ts_run` (l.6912): merged `stdout + '\n' + stderr`, STRIPPED; no
//!   binary -> (127, 'tailscale binary not found'); any other failure ->
//!   (125, str(exc)), whose timeout text is rebuilt byte-for-byte because
//!   the POST returns it in `message`.
//! * `_ts_parse_status` (l.6924): junk/non-object JSON -> {}; CertDomains
//!   wins over Self.DNSName for the tailnet host, DNSName loses its
//!   trailing dot and case.
//! * `_ts_parse_serve` (l.6945): two CLI shapes (1.7x `https://host:port` +
//!   `proxies <target>`, 1.9x bare host + tree `-- proxy <target>`); a URL
//!   line never updates the previous route, `tcp/8080` targets keep the
//!   port only, and the bare host has port '' (callers match on target).
//! * `_ts_state` (l.6999): 60 s memo stamped with the time the probe
//!   STARTED; daemon from `systemctl is-active tailscaled` on POSIX, from
//!   "the CLI reached its service" (rc 0) on Windows; serve routes only
//!   while backend == Running; ufw hints only when ufw is installed AND its
//!   unit is active.
//! * `tailscale_serve_post` (l.7055): validation order — missing port+url,
//!   int coercion, 1..65535, THEN the installed 409, THEN the password
//!   gate; remove resolves the front from the live route table (bare routes
//!   answer '443', target-suffix match when the panel gives no URL);
//!   enabling the dashboard route while 443 is taken moves it to 9443;
//!   non-zero CLI exit is a 502 carrying the CLI text cut to 600 CHARS and
//!   the first https:// link found in it (the cert-approval click-through).
//!
//! Deliberate divergences, all in unreachable-on-real-input branches:
//! * a `status --json` payload whose Self/CertDomains/TailscaleIPs are the
//!   wrong TYPE makes Python raise out of _ts_parse_status (Flask 500); the
//!   shell reads them as empty and answers 200. The CLI always emits
//!   objects/arrays of strings.
//! * a body whose `url`/`port` is a non-scalar stringifies through JSON,
//!   not Python repr; a non-UTF8 CLI response decodes lossily where Python
//!   would raise UnicodeDecodeError into the (125, str) arm.
//! * spawn failure text is the OS error string (Python's PermissionError
//!   text differs). Behind _ts_exe, a found-but-unspawnable binary is a
//!   broken install either way.

use axum::body::Bytes;
use axum::extract::{ConnectInfo, Query, State};
use axum::response::Response;
use regex::Regex;
use serde_json::{json, Map, Value};
use std::path::PathBuf;
use std::sync::Mutex;

use crate::config_read::json_status;

/// app.py l.6877: `_ts_cache = {'t': 0.0}` + the 60 s rule in _ts_state.
static TS_CACHE: Mutex<(f64, Option<Value>)> = Mutex::new((0.0, None));
const TS_TTL: f64 = 60.0;

fn epoch_secs() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// shutil.which('tailscale') equivalent: first PATH entry holding the name
/// as an executable file. Windows mirrors shutil's PATHEXT behaviour.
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

/// app.py `_ts_exe` (l.6892).
fn ts_exe() -> Option<PathBuf> {
    if let Some(w) = which("tailscale") {
        return Some(w);
    }
    #[cfg(windows)]
    {
        for key in ["PROGRAMFILES", "PROGRAMFILES(X86)"] {
            if let Some(base) = std::env::var_os(key) {
                let cand = PathBuf::from(base).join("Tailscale").join("tailscale.exe");
                if cand.is_file() {
                    return Some(cand);
                }
            }
        }
    }
    None
}

/// Python's repr() of a list of strings — the text inside TimeoutExpired's
/// message, which the POST surfaces in `message`.
fn py_repr_list(items: &[&str]) -> String {
    let parts: Vec<String> = items
        .iter()
        .map(|s| {
            let esc = s.replace('\\', "\\\\").replace('\n', "\\n").replace('\r', "\\r");
            if esc.contains('\'') && !esc.contains('"') {
                format!("\"{esc}\"")
            } else {
                format!("'{}'", esc.replace('\'', "\\'"))
            }
        })
        .collect();
    format!("[{}]", parts.join(", "))
}

/// app.py `_ts_run` (l.6912): (returncode, merged+stripped output).
/// `timeout_text` is how Python prints the timeout number in its
/// TimeoutExpired text — str(8.0) is '8.0', str(30) is '30'.
fn ts_run(argv: &[&str], timeout_s: f64, timeout_text: &str) -> (i32, String) {
    use std::io::Read;
    use std::process::Stdio;
    let Some(exe) = ts_exe() else {
        return (127, "tailscale binary not found".into());
    };
    let full: Vec<String> = std::iter::once(exe.display().to_string())
        .chain(argv.iter().map(|s| s.to_string()))
        .collect();
    let mut cmd = std::process::Command::new(&exe);
    cmd.args(argv)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = match cmd.spawn() {
        Ok(c) => c,
        // Python: the except arm -> (125, str(exc)). The OS texts differ;
        // unreachable behind _ts_exe on a working install.
        Err(e) => return (125, e.to_string()),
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
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs_f64(timeout_s);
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
                std::thread::sleep(std::time::Duration::from_millis(25));
            }
            Err(_) => break std::process::ExitStatus::default(),
        }
    };
    if timed_out {
        return (
            125,
            format!(
                "Command {} timed out after {} seconds",
                py_repr_list(&full.iter().map(|s| s.as_str()).collect::<Vec<_>>()),
                timeout_text
            ),
        );
    }
    let stdout = out_h.map(|h| h.join().unwrap_or_default()).unwrap_or_default();
    let stderr = err_h.map(|h| h.join().unwrap_or_default()).unwrap_or_default();
    // (p.stdout or '') + '\n' + (p.stderr or ''), then .strip()
    let merged = format!(
        "{}\n{}",
        String::from_utf8_lossy(&stdout),
        String::from_utf8_lossy(&stderr)
    );
    // A signal death reports -N, the way Python's returncode does.
    let rc = match status.code() {
        Some(c) => c,
        None => {
            #[cfg(unix)]
            {
                use std::os::unix::process::ExitStatusExt;
                -status.signal().unwrap_or(1)
            }
            #[cfg(not(unix))]
            {
                -1
            }
        }
    };
    (rc, merged.trim().to_string())
}

/// app.py `_ts_service_active` (l.6884): a SYSTEM unit's state, False on
/// non-POSIX or without systemctl.
fn ts_service_active(name: &str) -> bool {
    #[cfg(unix)]
    {
        if which("systemctl").is_none() {
            return false;
        }
        let out = match std::process::Command::new("systemctl")
            .args(["is-active", name])
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::null())
            .output()
        {
            Ok(o) => o,
            Err(_) => return false,
        };
        String::from_utf8_lossy(&out.stdout).trim() == "active"
    }
    #[cfg(not(unix))]
    {
        let _ = name;
        false
    }
}

/// app.py `_ts_parse_status` (l.6924). Value::Object on success, an empty
/// object for junk (callers read fields off it either way).
fn ts_parse_status(out: &str) -> Value {
    let st: Value = match serde_json::from_str(out) {
        Ok(v) => v,
        Err(_) => return json!({}),
    };
    let st = match st {
        Value::Object(m) => m,
        _ => return json!({}),
    };
    let me: Map<String, Value> = match st.get("Self") {
        Some(Value::Object(m)) => m.clone(),
        // Python `st.get('Self') or {}`: null/0/'' all become {}; a list
        // would blow up later in Python (divergence, see header).
        _ => Map::new(),
    };
    let domains: Vec<String> = match st.get("CertDomains") {
        Some(Value::Array(items)) => items
            .iter()
            .map(py_str)
            .filter(|s| !s.is_empty())
            .collect(),
        // Python iterates a dict's keys; nothing real emits one.
        _ => Vec::new(),
    };
    let dns = match me.get("DNSName") {
        Some(v) => py_str(v),
        None => String::new(),
    };
    let dns = dns.trim_end_matches('.').to_lowercase();
    let host = match domains.first() {
        Some(d) => d.to_lowercase(),
        None => dns,
    };
    let ips: Vec<Value> = match st.get("TailscaleIPs") {
        Some(Value::Array(items)) => items.iter().map(|v| json!(py_str(v))).collect(),
        _ => Vec::new(),
    };
    json!({
        "backend": match st.get("BackendState") { Some(v) => py_str(v), None => String::new() },
        "tailnet_host": host,
        "tailscale_ips": ips,
        "hostname": match me.get("HostName") { Some(v) => py_str(v), None => String::new() },
    })
}

/// app.py `_ts_parse_serve` (l.6945): [{url, port, target}].
fn ts_parse_serve(out: &str) -> Vec<Value> {
    let url_line = Regex::new(r"^(https?://\S+)").unwrap();
    let tree_line = Regex::new(r"^(\||--|->|├|└)").unwrap();
    let url_port = Regex::new(r":(\d+)(/|$)").unwrap();
    let target_re = Regex::new(r"prox(?:y|ies)\s+(?:tcp/)?(\S+)").unwrap();
    let mut routes: Vec<Value> = Vec::new();
    let mut cur: Option<usize> = None;
    for line in out.lines() {
        let stripped = line.trim();
        if stripped.is_empty() {
            continue;
        }
        let is_url = url_line.is_match(stripped) && !tree_line.is_match(stripped);
        if is_url {
            let raw = url_line.find_iter(stripped).next().map(|m| m.as_str()).unwrap_or("");
            let url = raw.trim_end_matches(':').to_string();
            let port = url_port
                .captures(&url)
                .and_then(|c| c.get(1))
                .map(|m| m.as_str().to_string())
                .unwrap_or_default();
            routes.push(json!({"url": url, "port": port, "target": ""}));
            cur = Some(routes.len() - 1);
        } else if let Some(i) = cur {
            if let Some(cap) = target_re.captures(stripped) {
                if let Some(m) = cap.get(1) {
                    let t = m.as_str().trim_end_matches('/').to_string();
                    if let Some(obj) = routes[i].as_object_mut() {
                        obj.insert("target".into(), json!(t));
                    }
                }
            }
        }
    }
    routes
}

/// app.py `_ts_setup_commands` (l.6970): copy-paste lines for this distro.
fn ts_setup_commands() -> Vec<Value> {
    #[cfg(windows)]
    {
        return vec![
            json!("winget install --id Tailscale.Tailscale -e"),
            json!("tailscale up"),
        ];
    }
    #[cfg(not(windows))]
    {
        let mut dist = String::new();
        if let Ok(text) = std::fs::read_to_string("/etc/os-release") {
            for line in text.lines() {
                if line.starts_with("ID=") || line.starts_with("ID_LIKE=") {
                    if let Some((_, val)) = line.split_once('=') {
                        dist.push_str(
                            &val.trim()
                                .trim_matches('"')
                                .to_lowercase()
                                .chars()
                                .collect::<String>(),
                        );
                        dist.push(' ');
                    }
                }
            }
        }
        if dist.contains("arch") || dist.contains("cachy") {
            return vec![
                json!("sudo pacman -S tailscale"),
                json!("sudo systemctl enable --now tailscaled"),
                json!("tailscale up"),
            ];
        }
        vec![
            json!("curl -fsSL https://tailscale.com/install.sh | sh"),
            json!("tailscale up"),
        ]
    }
}

/// app.py `_ts_state` (l.6999). The memo is stamped with the time the probe
/// started, exactly like Python's `now`.
pub(crate) fn ts_state(force: bool) -> Value {
    let now = epoch_secs();
    {
        let guard = TS_CACHE.lock().unwrap_or_else(|p| p.into_inner());
        if !force {
            if let (t, Some(data)) = &*guard {
                if now - t < TS_TTL {
                    return data.clone();
                }
            }
        }
    }
    let installed = ts_exe().is_some();
    let (rc, out) = ts_run(&["status", "--json"], 8.0, "8.0");
    let st = if rc == 0 { ts_parse_status(&out) } else { json!({}) };
    let backend = st
        .get("backend")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let mut daemon = String::new();
    if installed {
        #[cfg(windows)]
        {
            // No systemd to ask; the CLI reaching its service IS the signal.
            daemon = if rc == 0 { "active".into() } else { "inactive".into() };
        }
        #[cfg(not(windows))]
        {
            daemon = if ts_service_active("tailscaled") {
                "active".into()
            } else {
                "inactive".into()
            };
        }
    }
    let mut serve: Vec<Value> = Vec::new();
    if backend == "Running" {
        let (rc2, out2) = ts_run(&["serve", "status"], 8.0, "8.0");
        if rc2 == 0 {
            serve = ts_parse_serve(&out2);
        }
    }
    let mut fw_rules: Vec<Value> = Vec::new();
    if installed && daemon == "active" && which("ufw").is_some() && ts_service_active("ufw") {
        fw_rules = vec![
            json!("sudo ufw allow in on tailscale0"),
            json!("sudo ufw allow in to any port 41641 proto udp"),
        ];
    }
    let data = json!({
        "success": true,
        "installed": installed,
        "daemon": daemon,
        "logged_in": backend == "Running",
        "backend": backend,
        "tailnet_host": st.get("tailnet_host").and_then(|v| v.as_str()).unwrap_or(""),
        "tailscale_ips": st.get("tailscale_ips").cloned().unwrap_or_else(|| json!([])),
        "serve": serve,
        "serve_possible": installed && backend == "Running",
        "setup_commands": if installed { json!([]) } else { Value::Array(ts_setup_commands()) },
        "fw_rules": fw_rules,
    });
    let mut guard = TS_CACHE.lock().unwrap_or_else(|p| p.into_inner());
    *guard = (now, Some(data.clone()));
    data
}

// --- Python coercions the POST needs -------------------------------------

/// str(x) over a JSON value (Python str()).
fn py_str(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Number(n) => n.to_string(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        Value::Null => "None".into(),
        other => other.to_string(),
    }
}

/// bool(x) over a JSON value: only null, false, 0 and empty containers are
/// falsy — the string "false" is truthy, like Python.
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

/// int(x) over a JSON value, following CPython: floats truncate, strings go
/// through py_int_str, bools are 0/1, everything else raises (None here).
fn py_int(v: &Value) -> Option<i64> {
    match v {
        Value::Bool(b) => Some(if *b { 1 } else { 0 }),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                Some(i)
            } else if let Some(f) = n.as_f64() {
                if f.is_nan() || !f.is_finite() {
                    None
                } else {
                    Some(f.trunc() as i64)
                }
            } else {
                None
            }
        }
        Value::String(s) => py_int_str(s),
        _ => None,
    }
}

/// Python int(str): optional sign, ASCII whitespace, single '_' BETWEEN
/// digits (same helper the gallery writer uses).
fn py_int_str(s: &str) -> Option<i64> {
    let t = s.trim_matches(|c: char| c.is_ascii_whitespace());
    let (neg, rest) = match t.strip_prefix('-') {
        Some(r) => (true, r),
        None => (false, t.strip_prefix('+').unwrap_or(t)),
    };
    if rest.is_empty() || !rest.bytes().all(|b| b.is_ascii_digit() || b == b'_') {
        return None;
    }
    if rest.starts_with('_') || rest.ends_with('_') || rest.contains("__") {
        return None;
    }
    let digits: String = rest.chars().filter(|c| *c != '_').collect();
    match digits.parse::<i64>() {
        Ok(v) => Some(if neg { -v } else { v }),
        Err(_) => Some(if neg { i64::MIN } else { i64::MAX }),
    }
}

/// Python's [:600] — a CHAR cut, not a byte cut.
fn py_cut(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}

fn serve_routes() -> Vec<Value> {
    match ts_state(false).get("serve") {
        Some(Value::Array(a)) => a.clone(),
        _ => Vec::new(),
    }
}

/// The route table entry's front port: '' (bare route) means 443.
fn front_port(r: &Value) -> String {
    match r.get("port").map(py_str) {
        Some(p) if !p.is_empty() => p,
        _ => "443".into(),
    }
}

// --- routes ---------------------------------------------------------------

/// GET /api/tailscale/status — app.py l.7049. `refresh` follows Python's
/// bool(str): any non-empty value forces a re-probe ('0' included).
pub async fn handle_status(
    State(proxy): State<crate::proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    headers: axum::http::HeaderMap,
    Query(q): Query<std::collections::BTreeMap<String, String>>,
) -> Response {
    // Tailnet identity and Serve state: relayed it passed Flask's gate.
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    let force = q.get("refresh").map(|s| !s.is_empty()).unwrap_or(false);
    json_status(axum::http::StatusCode::OK, ts_state(force))
}

/// POST /api/tailscale/serve — app.py l.7055.
pub async fn handle_serve_post(
    State(proxy): State<crate::proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    headers: axum::http::HeaderMap,
    body: Bytes,
) -> Response {
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    let body: Value = serde_json::from_slice(&body).unwrap_or_else(|_| json!({}));
    let bad_400 = |msg: &str| {
        json_status(
            axum::http::StatusCode::BAD_REQUEST,
            json!({"success": false, "message": msg}),
        )
    };
    let route_url = match body.get("url") {
        Some(v) => py_str(v),
        None => String::new(),
    };
    let raw_port = body.get("port");
    if raw_port.is_none() && route_url.is_empty() {
        return bad_400("port must be an integer");
    }
    let mut port: i64 = 0;
    if let Some(rp) = raw_port {
        port = match py_int(rp) {
            Some(p) => p,
            None => return bad_400("port must be an integer"),
        };
        if !(1..=65535).contains(&port) {
            return bad_400("port out of range");
        }
    }
    let enabled = py_bool(body.get("enabled"));
    if ts_exe().is_none() {
        return json_status(
            axum::http::StatusCode::CONFLICT,
            json!({"success": false, "message": "tailscale is not installed on this machine"}),
        );
    }
    if enabled
        && (port == crate::wall::dashboard_port() as i64 || port == backend_port())
        && !crate::wall::net_key_active()
    {
        // Publishing the dashboard/API with no network password would put an
        // unauthenticated admin surface on the tailnet.
        return json_status(
            axum::http::StatusCode::CONFLICT,
            json!({
                "success": false,
                "code": "password_required",
                "message": "set a Manager network password before sharing the dashboard over the tailnet"
            }),
        );
    }
    // The route table is probed only where app.py probes it: in the remove
    // branch, and in the enable branch solely when the dashboard port is
    // being published with no explicit https_port. Reading it eagerly would
    // shell out on requests Python never lets reach the CLI.
    let cmd: Vec<String> = if !enabled {
        let routes = serve_routes();
        let mut front: Option<String> = None;
        for r in &routes {
            let rp = front_port(r);
            let target = r.get("target").map(py_str).unwrap_or_default();
            let url = r.get("url").map(py_str).unwrap_or_default();
            let hit = if !route_url.is_empty() {
                url == route_url
            } else {
                rp == port.to_string() || target.ends_with(&format!(":{port}"))
            };
            if hit {
                front = Some(rp);
                break;
            }
        }
        let front = front.unwrap_or_else(|| {
            if port == 0 {
                "443".into()
            } else {
                port.to_string()
            }
        });
        vec!["serve".into(), format!("--https={front}"), "off".into()]
    } else {
        let raw_hp = body.get("https_port");
        let mut https_port: Option<i64> = None;
        if py_bool(raw_hp) {
            let hp = match raw_hp.and_then(py_int) {
                Some(h) if (1..=65535).contains(&h) => h,
                _ => return bad_400("https_port must be an integer"),
            };
            https_port = Some(hp);
        } else if port == crate::wall::dashboard_port() as i64 {
            if serve_routes().iter().any(|r| front_port(r) == "443") {
                https_port = Some(9443);
            }
        }
        let mut c = vec!["serve".to_string()];
        if let Some(hp) = https_port {
            c.push(format!("--https={hp}"));
        }
        c.push("--bg".into());
        c.push(port.to_string());
        c
    };
    let argv: Vec<&str> = cmd.iter().map(|s| s.as_str()).collect();
    let (rc, out) = ts_run(&argv, 30.0, "30");
    TS_CACHE.lock().unwrap_or_else(|p| p.into_inner()).0 = 0.0; // invalidate
    let ok = rc == 0;
    let mut approval = String::new();
    if !ok {
        if let Some(m) = Regex::new(r"https://\S+").unwrap().find(&out) {
            approval = m.as_str().to_string();
        }
    }
    json_status(
        if ok {
            axum::http::StatusCode::OK
        } else {
            axum::http::StatusCode::BAD_GATEWAY
        },
        json!({"success": ok, "message": py_cut(&out, 600), "approval_url": approval}),
    )
}

/// app.py `_backend_port`: the API port from PORT, 9000 on junk.
fn backend_port() -> i64 {
    std::env::var("PORT")
        .ok()
        .and_then(|p| p.trim().parse::<i64>().ok())
        .unwrap_or(9000)
}

#[cfg(test)]
mod tests {
    use super::*;

    // Same fixtures as tests/test_tailscale.py, so both engines are held to
    // the shapes the Python tests already pin.
    // One raw string, not a concat: a segment ending `...},"#,` has no `"#`
    // terminator on its line, so the raw string swallows the newline and the
    // next segment and the JSON stops parsing.
    const STATUS_JSON: &str = r#"{"Version":"1.80.0","BackendState":"Running","Self":{"HostName":"playground","DNSName":"playground.example.ts.net."},"TailscaleIPs":["100.101.102.103"],"CertDomains":["playground.example.ts.net"]}"#;

    #[test]
    fn parse_status_running() {
        let st = ts_parse_status(STATUS_JSON);
        assert_eq!(st["backend"], "Running");
        assert_eq!(st["tailnet_host"], "playground.example.ts.net");
        assert_eq!(st["tailscale_ips"], json!(["100.101.102.103"]));
        assert_eq!(st["hostname"], "playground");
    }

    #[test]
    fn parse_status_junk_is_empty() {
        assert_eq!(ts_parse_status("not json"), json!({}));
        assert_eq!(ts_parse_status("[1, 2]"), json!({}));
        // DNSName-only shape: trailing dot and case come off.
        let st = ts_parse_status(r#"{"BackendState":"NeedsLogin","Self":{"DNSName":"Box.example.ts.net."}}"#);
        assert_eq!(st["tailnet_host"], "box.example.ts.net");
        assert_eq!(st["tailscale_ips"], json!([]));
    }

    const SERVE_OUT: &str = "\
# tailscale serve configuration:

https://playground.example.ts.net:9120
    proxies http://127.0.0.1:9120
        enabled by: tailscale serve --bg 9120

https://playground.example.ts.net:9121
    proxies tcp/8080
";

    #[test]
    fn parse_serve_routes() {
        let routes = ts_parse_serve(SERVE_OUT);
        assert_eq!(routes.len(), 2);
        assert_eq!(routes[0]["port"], "9120");
        assert_eq!(routes[0]["target"], "http://127.0.0.1:9120");
        assert_eq!(routes[1]["port"], "9121");
        assert_eq!(routes[1]["target"], "8080");
    }

    const SERVE_OUT_190: &str = "\
https://compute2.example.ts.net (tailnet only)
|-- / proxy http://127.0.0.1:4000
";

    #[test]
    fn parse_serve_190_tree_form() {
        let routes = ts_parse_serve(SERVE_OUT_190);
        assert_eq!(routes.len(), 1);
        assert_eq!(routes[0]["url"], "https://compute2.example.ts.net");
        assert_eq!(routes[0]["port"], "");
        assert_eq!(routes[0]["target"], "http://127.0.0.1:4000");
    }

    #[test]
    fn parse_serve_empty_and_junk() {
        assert!(ts_parse_serve("").is_empty());
        assert!(ts_parse_serve("no serve config here").is_empty());
    }

    #[test]
    fn front_port_bare_route_is_443() {
        assert_eq!(front_port(&json!({"port": ""})), "443");
        assert_eq!(front_port(&json!({"port": "9443"})), "9443");
        assert_eq!(front_port(&json!({})), "443");
    }

    #[test]
    fn timeout_text_matches_python_repr() {
        // subprocess.run([exe, 'serve', '--bg', '9120'], timeout=30)
        assert_eq!(
            py_repr_list(&["/usr/bin/tailscale", "serve", "--bg", "9120"]),
            "['/usr/bin/tailscale', 'serve', '--bg', '9120']"
        );
    }

    #[test]
    fn int_and_bool_coercions_follow_python() {
        assert_eq!(py_int(&json!("9120")), Some(9120));
        assert_eq!(py_int(&json!(" 9120 ")), Some(9120));
        assert_eq!(py_int(&json!("9_120")), Some(9120));
        assert_eq!(py_int(&json!("9.0")), None);
        assert_eq!(py_int(&json!(9120.9)), Some(9120));
        assert_eq!(py_int(&json!(true)), Some(1));
        assert_eq!(py_int(&json!(null)), None);
        assert!(py_bool(Some(&json!("false"))));
        assert!(!py_bool(Some(&json!(0))));
        assert!(!py_bool(Some(&json!(""))));
        assert!(!py_bool(None));
        assert_eq!(py_cut(&"é中".repeat(400), 600).chars().count(), 600);
        assert_eq!(py_cut("abcdefgh", 3), "abc");
    }

    #[test]
    fn cache_respects_ttl_and_force() {
        // A probe just stored is served from the memo; force bypasses it.
        *TS_CACHE.lock().unwrap() = (epoch_secs(), Some(json!({"sentinel": true})));
        assert_eq!(ts_state(false)["sentinel"], true);
        // (Not asserting the forced probe's shape: no tailscale binary in
        // the unit-test PATH on every machine, and that path is covered by
        // the parity test with a stub CLI.)
    }
}
