//! Peer Managers — port of peers.py (phase P1: store + client + poller).
//!
//! Ownership: every route and the poller below activate only when
//! MANAGER_PEERS_OWNER=shell (mirrors the F.1a ledger flag). Without the
//! flag these routes are NOT registered and fall through to the relay, so
//! behavior is bit-for-bit today's Python. The backend's boot wiring checks
//! the same flag and stands its peers module down (app.py P0 gate), so
//! exactly one process polls and writes config/peers.json.
//!
//! What deliberately does NOT live here:
//!   * SERVING (/api/peer/hello, /api/peer/services): inbound probes arrive
//!     on the API port (the backend directly), and they answer from that
//!     process's live identity + service rows. Both sides read the same
//!     instance.id file and respect an existing line, so the identity
//!     cannot fork across the two processes.
//!   * mDNS (P2) lives at the bottom of this file: when Phone/LAN access is
//!     on (MANAGER_TOKEN set and HOST=0.0.0.0 in security.env — the exact
//!     _phone_state() test) the shell announces itself over _llm-manager._tcp
//!     and browses for the same type, like peers.py start(). It re-checks
//!     every poll tick, so toggling phone-access (which restarts the units
//!     anyway) needs no signaling. mdns-sd stands in for python's zeroconf;
//!     the wire records are byte-compatible both directions.
//!
//! Parity notes (byte-level where the file is concerned):
//!   * peers.json = json.dumps(sorted by id, indent=1, ensure_ascii=True),
//!     written tmp + chmod 600 + rename — py_dump_opts(v, 1, true).
//!   * The API responses are flask-style (ApiResponse): sorted keys.
//!   * _get_json failure classification mirrors urllib: {'_http': code} for
//!     any HTTP status failure, {'_err': reason[:120]} otherwise. The reason
//!     strings for the common failures mirror what urllib hands Python
//!     ('[Errno 111] Connection refused', '[Errno -2] Name or service not
//!     known', 'TimeoutError', 'URLError'); they only ever surface in the
//!     dashboard's "cannot reach ..." text.
//!   * cfg['token'] is re-read from security.env every poll tick: the
//!     backend rotates MANAGER_TOKEN by rewriting that file (no restart),
//!     and Python's in-process configure(token=...) call has no shell
//!     equivalent — polling the file is the same observable behavior.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};

use axum::extract::{Path as AxPath, State};
use axum::response::{IntoResponse, Response};
use serde_json::{json, Map, Value};

use crate::config_read;
use crate::config_write::{self, py_dump_opts};
use crate::flask_json::ApiResponse;
use crate::proxy;

const POLL_SECS: f64 = 5.0;
const HELLO_SECS: f64 = 30.0;
const PROBE_SECS: f64 = 20.0;
const HTTP_TIMEOUT_SECS: f64 = 4.0;

/// peers.py SERVICE_TYPE — the DNS-SD service both stacks announce/browse.
const SERVICE_TYPE: &str = "_llm-manager._tcp.local.";

pub fn owner_is_shell() -> bool {
    std::env::var("MANAGER_PEERS_OWNER")
        .unwrap_or_default()
        .trim()
        .eq_ignore_ascii_case("shell")
}

/// peers.py resolves CFG_DIR from its own file location — repo/config, NOT
/// LLM_MANAGER_CONFIG_DIR. The shell's handle on that same directory is
/// MANAGER_REPO_DIR (the backend's repo, set by the unit / launcher). If it
/// is unset the shell cannot share the store, so nothing activates.
fn cfg_dir() -> Option<PathBuf> {
    config_read::paths()
        .repo_dir
        .as_ref()
        .map(|r| r.join("config"))
}

fn backend_port() -> u16 {
    // Config::from_env's BACKEND_ORIGIN, port component; default 9000 like
    // peers.py's _cfg.
    let origin = std::env::var("BACKEND_ORIGIN")
        .unwrap_or_else(|_| "http://127.0.0.1:9000".to_string());
    origin
        .rsplit_once(':')
        .and_then(|(_, p)| p.trim_end_matches('/').parse().ok())
        .unwrap_or(9000)
}

fn manager_version() -> String {
    config_read::paths()
        .repo_dir
        .as_ref()
        .and_then(|r| std::fs::read_to_string(r.join("VERSION")).ok())
        .map(|t| t.lines().next().unwrap_or("").to_string())
        .unwrap_or_default()
}

fn hostname() -> String {
    #[cfg(unix)]
    {
        let mut buf = [0i8; 256];
        let rc = unsafe { libc::gethostname(buf.as_mut_ptr(), buf.len()) };
        if rc == 0 {
            let end = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
            let name: Vec<u8> = buf[..end].iter().map(|&c| c as u8).collect();
            String::from_utf8_lossy(&name).into_owned()
        } else {
            String::new()
        }
    }
    #[cfg(windows)]
    {
        // socket.gethostname() on Windows is COMPUTERNAME.
        std::env::var("COMPUTERNAME").unwrap_or_default()
    }
    #[cfg(not(any(unix, windows)))]
    {
        String::new()
    }
}

/// '%Y-%m-%dT%H:%M:%S' local — same helper shape totals_ledger uses.
fn stamp() -> String {
    let epoch = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    #[cfg(unix)]
    {
        unsafe {
            let t = epoch as libc::time_t;
            let mut tm: libc::tm = std::mem::zeroed();
            if !libc::localtime_r(&t, &mut tm).is_null() {
                return format!(
                    "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}",
                    tm.tm_year + 1900,
                    tm.tm_mon + 1,
                    tm.tm_mday,
                    tm.tm_hour,
                    tm.tm_min,
                    tm.tm_sec
                );
            }
        }
    }
    #[cfg(windows)]
    {
        unsafe {
            let t = epoch as libc::time_t;
            let mut tm: libc::tm = std::mem::zeroed();
            if libc::localtime_s(&mut tm, &t) == 0 {
                return format!(
                    "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}",
                    tm.tm_year + 1900,
                    tm.tm_mon + 1,
                    tm.tm_mday,
                    tm.tm_hour,
                    tm.tm_min,
                    tm.tm_sec
                );
            }
        }
    }
    // strftime returns '' when the breakdown fails on the Python side too
    // (rare); '' keeps records well-formed either way.
    String::new()
}

fn now_epoch() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn hex_random(n: usize) -> String {
    // secrets.token_hex(n): n random bytes as 2n hex chars. getrandom is the
    // CSPRNG on every platform (urandom on Linux, bcrypt on Windows).
    let mut bytes = vec![0u8; n];
    if getrandom::fill(&mut bytes).is_err() {
        // Python would raise; we fall back to a mixed clock/pid seed.
        let seed = now_epoch().to_bits() ^ (std::process::id() as u64) << 32;
        for (i, b) in bytes.iter_mut().enumerate() {
            *b = (seed >> ((i % 8) * 8)) as u8 ^ (i as u8).wrapping_mul(37);
        }
    }
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

struct State_ {
    peers: HashMap<String, Value>,
    api_port: u16,
    machine: String,
    // cfg['version'] — read for the mDNS TXT records (P2) and kept for
    // parity with peers.py's _cfg; unused by P1 request paths.
    #[allow(dead_code)]
    version: String,
    token: String, // cfg['token'], re-read from security.env each tick
}

fn store() -> &'static Mutex<State_> {
    static S: OnceLock<Mutex<State_>> = OnceLock::new();
    S.get_or_init(|| {
        let dir = cfg_dir();
        let st = State_ {
            peers: dir.as_ref().map(|d| load(d)).unwrap_or_default(),
            api_port: backend_port(),
            machine: hostname(),
            version: manager_version(),
            token: dir
                .as_ref()
                .map(|d| read_security_token(d))
                .unwrap_or_default(),
        };
        Mutex::new(st)
    })
}

fn read_security_token(dir: &Path) -> String {
    // _phone_state()'s MANAGER_TOKEN: last KEY=value for the key.
    security_env(dir, "MANAGER_TOKEN")
}

fn read_security_host(dir: &Path) -> String {
    // _phone_state()'s HOST; '0.0.0.0' is what Phone/LAN access writes.
    security_env(dir, "HOST")
}

fn security_env(dir: &Path, want: &str) -> String {
    let text = std::fs::read_to_string(dir.join("security.env")).unwrap_or_default();
    let mut val = String::new();
    for line in text.lines() {
        let s = line.trim();
        if s.starts_with('#') {
            continue;
        }
        if let Some((k, v)) = s.split_once('=') {
            if k.trim() == want {
                val = v.trim().to_string();
            }
        }
    }
    val
}

// ------------------------------------------------------------------ store

fn load(dir: &Path) -> HashMap<String, Value> {
    let mut out = HashMap::new();
    if let Ok(text) = std::fs::read_to_string(dir.join("peers.json")) {
        if let Ok(Value::Array(list)) = serde_json::from_str(&text) {
            for p in list {
                if let Value::Object(m) = &p {
                    if let Some(Value::String(id)) = m.get("id") {
                        out.insert(id.clone(), p);
                    }
                }
            }
        }
    }
    out
}

fn save_locked(st: &mut State_) {
    let Some(dir) = cfg_dir() else { return };
    // sorted(_peers.values(), key=lambda p: p['id']), indent=1
    let mut rows: Vec<&Value> = st.peers.values().collect();
    rows.sort_by(|a, b| {
        a.get("id")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .cmp(b.get("id").and_then(|v| v.as_str()).unwrap_or(""))
    });
    let arr: Vec<Value> = rows.into_iter().cloned().collect();
    let body = py_dump_opts(&Value::Array(arr), 1, true);
    let file = dir.join("peers.json");
    let tmp = file.with_file_name("peers.json.tmp");
    let mut result = std::fs::write(&tmp, &body);
    #[cfg(unix)]
    if result.is_ok() {
        use std::os::unix::fs::PermissionsExt;
        result = std::fs::set_permissions(&tmp, std::fs::Permissions::from_mode(0o600));
    }
    if result.is_ok() {
        result = std::fs::rename(&tmp, &file);
    }
    if let Err(e) = result {
        // Python swallows OSError silently; a journal line keeps it honest.
        eprintln!("peers: save failed: {e}");
    }
}

/// upsert(rec): {**existing, **rec} then save. Map::insert keeps existing
/// key positions and appends new keys — Python dict-merge order, preserved
/// through to peers.json bytes.
fn upsert(rec: Map<String, Value>) {
    if cfg_dir().is_none() {
        return;
    }
    let id = match rec.get("id").and_then(|v| v.as_str()) {
        Some(s) => s.to_string(),
        None => return,
    };
    if let Ok(mut st) = store().lock() {
        let entry = st
            .peers
            .entry(id)
            .or_insert_with(|| Value::Object(Map::new()));
        if let Value::Object(m) = entry {
            for (k, v) in rec {
                m.insert(k, v);
            }
        }
        save_locked(&mut st);
    }
}

fn instance_id() -> String {
    // '<host> <id>'; a new id is minted when the host changes (a cloned
    // folder must not look like itself on another machine).
    let host = hostname();
    let dir = match cfg_dir() {
        Some(d) => d,
        None => return format!("ephemeral-{}", hex_random(4)),
    };
    let file = dir.join("instance.id");
    match std::fs::read_to_string(&file) {
        Ok(text) => {
            let parts: Vec<&str> = text.split_whitespace().collect();
            if parts.len() == 2
                && parts[0] == host
                && regex::Regex::new(r"^[0-9a-f]{8,32}$").unwrap().is_match(parts[1])
            {
                return parts[1].to_string();
            }
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
        Err(_) => return format!("ephemeral-{}", hex_random(4)),
    }
    let v = hex_random(8);
    let written = std::fs::write(&file, format!("{host} {v}\n")).map(|_| {
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = std::fs::set_permissions(&file, std::fs::Permissions::from_mode(0o600));
        }
    });
    if written.is_err() {
        return format!("ephemeral-{}", hex_random(4));
    }
    v
}

fn manual_id(api_base: &str) -> String {
    use sha1::Digest;
    let digest = sha1::Sha1::new()
        .chain_update(api_base.as_bytes())
        .finalize();
    format!(
        "manual-{}",
        digest[..6].iter().map(|b| format!("{b:02x}")).collect::<String>()
    )
}

// ------------------------------------------------------------------ client

fn client() -> &'static reqwest::Client {
    static C: OnceLock<reqwest::Client> = OnceLock::new();
    C.get_or_init(|| {
        reqwest::Client::builder()
            .redirect(reqwest::redirect::Policy::none()) // _NoRedirect
            .timeout(std::time::Duration::from_secs_f64(HTTP_TIMEOUT_SECS))
            .build()
            .unwrap_or_default()
    })
}

/// _get_json: JSON on 2xx, {'_http': code} on any HTTP status failure,
/// {'_err': reason[:120]} otherwise.
async fn get_json(url: &str, token: Option<&str>) -> Value {
    let mut req = client()
        .get(url)
        .header("Accept", "application/json");
    if let Some(t) = token.filter(|t| !t.is_empty()) {
        req = req.header("X-Manager-Token", t);
    }
    match req.send().await {
        Ok(r) => {
            let status = r.status();
            if !status.is_success() {
                return json!({"_http": status.as_u16() as i64});
            }
            match r.text().await {
                Ok(body) => serde_json::from_str(&body).unwrap_or_else(|_| {
                    // json.loads failure: urlopen didn't raise, the decode did
                    // — Python reports the exception type name.
                    json!({"_err": "JSONDecodeError"})
                }),
                Err(_) => json!({"_err": "URLError"}),
            }
        }
        Err(e) => {
            let why = if e.is_timeout() {
                "TimeoutError".to_string()
            } else if e.is_connect() {
                let text = format!("{e:?}");
                if text.contains("DomainNotFound") || text.contains("Failed to lookup") {
                    "[Errno -2] Name or service not known".to_string()
                } else {
                    "[Errno 111] Connection refused".to_string()
                }
            } else {
                "URLError".to_string()
            };
            json!({"_err": why.chars().take(120).collect::<String>()})
        }
    }
}

fn fnum(v: Option<&Value>) -> f64 {
    v.and_then(|v| v.as_f64()).unwrap_or(0.0)
}

// ---------------------------------------------------------- parse_pairing

fn parse_pairing(url: &str, api_port: u16) -> (Option<String>, Option<String>) {
    // urlsplit for the shapes pairing URLs actually take.
    let s = url.trim();
    let (scheme, rest) = match s.split_once("://") {
        Some(kv) => (kv.0.to_lowercase(), kv.1),
        None => (
            String::new(),
            "url must be http(s)://host:port/?token=...",
        ),
    };
    if scheme != "http" && scheme != "https" {
        return (None, Some("url must be http(s)://host:port/?token=...".into()));
    }
    let (authority_path, query) = match rest.split_once('?') {
        Some(kv) => (kv.0, Some(kv.1)),
        None => (rest, None),
    };
    let authority = authority_path
        .split(['/', '#'])
        .next()
        .unwrap_or("");
    let authority = authority.rsplit_once('@').map(|kv| kv.1).unwrap_or(authority);
    let (host, port_str) = if let Some(stripped) = authority.strip_prefix('[') {
        let end = match stripped.find(']') {
            Some(e) => e,
            None => return (None, Some("unparsable url".into())),
        };
        let after = &stripped[end + 1..];
        match after.strip_prefix(':') {
            Some(p) => (stripped[..end].to_string(), Some(p.to_string())),
            None => (stripped[..end].to_string(), None),
        }
    } else {
        match authority.rsplit_once(':') {
            Some((h, p)) if p.chars().all(|c| c.is_ascii_digit()) && !p.is_empty() => {
                (h.to_string(), Some(p.to_string()))
            }
            _ => (authority.to_string(), None),
        }
    };
    if host.is_empty() {
        return (None, Some("url must be http(s)://host:port/?token=...".into()));
    }
    let port = match port_str {
        Some(p) => match p.parse::<u32>() {
            Ok(p) if p > 0 && p < 65536 => p as u16,
            _ => return (None, Some("unparsable url".into())),
        },
        None => api_port, // dashboard port -> API port convention (None case)
    };
    let port = if port == 3000 { api_port } else { port };
    // urlsplit().hostname strips brackets an IPv6 literal needs in a URL.
    let host = if host.contains(':') && !host.starts_with('[') {
        format!("[{host}]")
    } else {
        host
    };
    // parse_qs(...).get('token')[0].strip()
    let mut tok: Option<String> = None;
    if let Some(q) = query {
        for pair in q.split('&') {
            if let Some((k, v)) = pair.split_once('=') {
                if k == "token" {
                    let v = v.split('+').collect::<Vec<_>>().join(" ");
                    let v = percent_decode(&v);
                    tok = Some(v.trim().to_string());
                    break;
                }
            }
        }
    }
    let tok = tok.filter(|t| !t.is_empty());
    (Some(format!("{scheme}://{host}:{port}")), tok)
}

fn percent_decode(s: &str) -> String {
    let bytes = s.as_bytes();
    let mut out: Vec<u8> = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            if let Ok(b) = u8::from_str_radix(&s[i + 1..i + 3], 16) {
                out.push(b);
                i += 3;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

// --------------------------------------------------------------- flows

async fn probe(rec: &Value) {
    let api_base = rec.get("api_base").and_then(|v| v.as_str()).unwrap_or("");
    let rec_tok = rec.get("token").and_then(|v| v.as_str()).unwrap_or("");
    let cfg_tok = store().lock().map(|st| st.token.clone()).unwrap_or_default();
    let tok = if !rec_tok.is_empty() {
        rec_tok.to_string()
    } else if !cfg_tok.is_empty() {
        cfg_tok
    } else {
        String::new()
    };
    let hello = get_json(&format!("{api_base}/api/peer/hello"), Some(&tok)).await;
    let now = now_epoch();
    let mut rec_up = Map::new();
    rec_up.insert("id".into(), rec["id"].clone());
    if hello.get("_http").and_then(|v| v.as_i64()) == Some(403) {
        rec_up.insert("state".into(), json!("needs_pairing"));
        rec_up.insert("last_probe".into(), json!(now));
        upsert(rec_up);
        return;
    }
    if hello.get("_http").is_some() || hello.get("_err").is_some() {
        rec_up.insert(
            "state".into(),
            json!(rec.get("state").and_then(|v| v.as_str()).unwrap_or("found")),
        );
        rec_up.insert("last_probe".into(), json!(now));
        upsert(rec_up);
        return;
    }
    let name = match (hello.get("name"), rec.get("name")) {
        (Some(Value::String(s)), _) if !s.is_empty() => Some(json!(s.clone())),
        (_, Some(v)) => Some(v.clone()),
        _ => None,
    };
    if let Some(n) = name {
        rec_up.insert("name".into(), n);
    }
    rec_up.insert("token".into(), json!(tok));
    rec_up.insert("state".into(), json!("paired"));
    rec_up.insert("fails".into(), json!(0));
    rec_up.insert("last_seen".into(), json!(now));
    rec_up.insert("last_probe".into(), json!(now));
    rec_up.insert("hello".into(), hello);
    upsert(rec_up);
}

async fn pair_url(url: &str) -> Value {
    let api_port = store().lock().map(|st| st.api_port).unwrap_or(9000);
    let (api_base, tok) = parse_pairing(url, api_port);
    let api_base = match api_base {
        Some(b) => b,
        None => return json!({"success": false, "message": tok.unwrap_or_else(|| "unparsable url".into())}),
    };
    let tok = match tok {
        Some(t) => t,
        None => {
            return json!({"success": false,
                "message": "no token in that URL — paste the full pairing \
                            link from the other Manager (or turn Phone \
                            access on over there)."});
        }
    };
    let hello = get_json(&format!("{api_base}/api/peer/hello"), Some(&tok)).await;
    if hello.get("_http").and_then(|v| v.as_i64()) == Some(403) {
        return json!({"success": false, "message": "peer refused that token (403)."});
    }
    if hello.get("_http").is_some() || hello.get("_err").is_some() {
        let why = hello
            .get("_http")
            .map(|v| v.to_string())
            .unwrap_or_else(|| hello.get("_err").map(|v| v.as_str().unwrap_or("").to_string()).unwrap_or_default());
        return json!({"success": false,
            "message": format!("cannot reach {api_base}: {why}")});
    }
    let my_id = instance_id();
    if hello.get("id").map(|v| py_str(v)).unwrap_or_default() == my_id {
        return json!({"success": false,
            "message": "that URL points at this Manager itself."});
    }
    let pid = match hello.get("id") {
        Some(v) if py_truth(v) => py_str(v),
        _ => manual_id(&api_base),
    };
    let name = match hello.get("name") {
        Some(v) if py_truth(v) => py_str(v),
        _ => api_base.clone(),
    };
    let now = now_epoch();
    let mut rec = Map::new();
    rec.insert("id".into(), json!(pid));
    rec.insert("name".into(), json!(name));
    rec.insert("api_base".into(), json!(api_base));
    rec.insert("token".into(), json!(tok));
    rec.insert("source".into(), json!("pair"));
    rec.insert("added".into(), json!(stamp()));
    rec.insert("state".into(), json!("paired"));
    rec.insert("fails".into(), json!(0));
    rec.insert("last_seen".into(), json!(now));
    rec.insert("hello".into(), hello.clone());
    upsert(rec);
    json!({"success": true, "id": pid,
        "name": hello.get("name").and_then(|v| v.as_str()).unwrap_or("")})
}

async fn add_manual(url: &str) -> Value {
    let (api_port, cfg_token) = store()
        .lock()
        .map(|st| (st.api_port, st.token.clone()))
        .unwrap_or((9000, String::new()));
    let (api_base, _) = parse_pairing(url, api_port);
    let api_base = match api_base {
        Some(b) => b,
        None => return json!({"success": false, "message": "unparsable host"}),
    };
    let hello = get_json(
        &format!("{api_base}/api/peer/hello"),
        Some(&cfg_token),
    )
    .await;
    if hello.get("_http").and_then(|v| v.as_i64()) == Some(403) {
        let mut rec = Map::new();
        rec.insert("id".into(), json!(manual_id(&api_base)));
        rec.insert("name".into(), json!(api_base));
        rec.insert("api_base".into(), json!(api_base));
        rec.insert("token".into(), json!(""));
        rec.insert("source".into(), json!("manual"));
        rec.insert("added".into(), json!(stamp()));
        rec.insert("state".into(), json!("needs_pairing"));
        rec.insert("fails".into(), json!(0));
        upsert(rec);
        return json!({"success": true, "state": "needs_pairing"});
    }
    if hello.get("_http").is_some() || hello.get("_err").is_some() {
        let why = hello
            .get("_http")
            .map(|v| v.to_string())
            .unwrap_or_else(|| hello.get("_err").map(|v| v.as_str().unwrap_or("").to_string()).unwrap_or_default());
        return json!({"success": false,
            "message": format!("cannot reach {api_base}: {why}")});
    }
    let my_id = instance_id();
    if hello.get("id").map(|v| py_str(v)).unwrap_or_default() == my_id {
        return json!({"success": false,
            "message": "that host is this Manager itself."});
    }
    let pid = match hello.get("id") {
        Some(v) if py_truth(v) => py_str(v),
        _ => manual_id(&api_base),
    };
    let name = match hello.get("name") {
        Some(v) if py_truth(v) => py_str(v),
        _ => api_base.clone(),
    };
    let now = now_epoch();
    let mut rec = Map::new();
    rec.insert("id".into(), json!(pid));
    rec.insert("name".into(), json!(name));
    rec.insert("api_base".into(), json!(api_base));
    rec.insert("token".into(), json!(cfg_token));
    rec.insert("source".into(), json!("auto"));
    rec.insert("added".into(), json!(stamp()));
    rec.insert("state".into(), json!("paired"));
    rec.insert("fails".into(), json!(0));
    rec.insert("last_seen".into(), json!(now));
    rec.insert("hello".into(), hello);
    upsert(rec);
    json!({"success": true, "state": "paired", "id": pid})
}

fn snapshot() -> Value {
    let st = match store().lock() {
        Ok(g) => g,
        Err(_) => return json!({"success": false}),
    };
    let mut out: Vec<Value> = Vec::new();
    for p in st.peers.values() {
        if let Value::Object(m) = p {
            let row: Map<String, Value> = m
                .iter()
                .filter(|(k, _)| k.as_str() != "token" && k.as_str() != "fails")
                .map(|(k, v)| (k.clone(), v.clone()))
                .collect();
            out.push(Value::Object(row));
        }
    }
    // sorted(key=(state != 'paired', name or '')) — stable, like Python.
    out.sort_by(|a, b| {
        let key = |v: &Value| {
            (
                v.get("state").and_then(|s| s.as_str()) != Some("paired"),
                v.get("name").and_then(|s| s.as_str()).unwrap_or("").to_string(),
            )
        };
        key(a).cmp(&key(b))
    });
    json!({
        "success": true,
        "peers": out,
        "lan_enabled": !st.token.is_empty(),
        "machine": st.machine,
        "mdns": mdns_up(), // peers.py: _zc is not None
    })
}

fn py_str(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Bool(b) => if *b { "True".into() } else { "False".into() },
        Value::Number(n) => n.to_string(),
        Value::Null => "None".into(),
        other => other.to_string(),
    }
}

fn py_truth(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(m) => !m.is_empty(),
    }
}

// ---------------------------------------------------------------- poller

pub fn spawn_if_owner() {
    if !owner_is_shell() || cfg_dir().is_none() {
        return;
    }
    tokio::spawn(async {
        loop {
            tokio::time::sleep(std::time::Duration::from_secs_f64(POLL_SECS)).await;
            // security.env re-read: the backend rotates the shared token by
            // rewriting the file; probes must pick it up like Python's
            // configure(token=...) does.
            let (tok, host) = match cfg_dir() {
                Some(dir) => (read_security_token(&dir), read_security_host(&dir)),
                None => (String::new(), String::new()),
            };
            if let Ok(mut st) = store().lock() {
                st.token = tok.clone();
            }
            // peers.py start()/stop(): announce + browse while phone/LAN
            // access is on (_phone_state: token AND HOST=0.0.0.0), silent
            // otherwise. Toggling restarts the units anyway; the tick just
            // follows the file, so both paths land within POLL_SECS.
            let want = !tok.is_empty() && host == "0.0.0.0";
            if want && !mdns_up() {
                start_mdns();
            } else if !want && mdns_up() {
                stop_mdns();
            }
            let peers: Vec<Value> = match store().lock() {
                Ok(st) => st.peers.values().cloned().collect(),
                Err(_) => continue,
            };
            for rec in peers {
                let now = now_epoch();
                let st_ = rec.get("state").and_then(|v| v.as_str()).unwrap_or("");
                if st_ == "paired" {
                    if now - fnum(rec.get("last_seen")) >= POLL_SECS - 1.0 {
                        let sv = get_json(
                            &format!(
                                "{}/api/peer/services",
                                rec.get("api_base").and_then(|v| v.as_str()).unwrap_or("")
                            ),
                            rec.get("token").and_then(|v| v.as_str()),
                        )
                        .await;
                        if sv.get("_http").is_some() || sv.get("_err").is_some() {
                            let f = rec.get("fails").and_then(|v| v.as_i64()).unwrap_or(0) + 1;
                            let mut up = Map::new();
                            up.insert("id".into(), rec["id"].clone());
                            up.insert("fails".into(), json!(f));
                            up.insert(
                                "state".into(),
                                json!(if f >= 3 { "unreachable" } else { "paired" }),
                            );
                            upsert(up);
                        } else {
                            let mut up = Map::new();
                            up.insert("id".into(), rec["id"].clone());
                            up.insert(
                                "services".into(),
                                sv.get("services")
                                    .cloned()
                                    .unwrap_or_else(|| json!([])),
                            );
                            up.insert("fails".into(), json!(0));
                            up.insert("last_seen".into(), json!(now));
                            up.insert("state".into(), json!("paired"));
                            upsert(up);
                        }
                    } else if now - fnum(rec.get("last_hello")) >= HELLO_SECS {
                        let h = get_json(
                            &format!(
                                "{}/api/peer/hello",
                                rec.get("api_base").and_then(|v| v.as_str()).unwrap_or("")
                            ),
                            rec.get("token").and_then(|v| v.as_str()),
                        )
                        .await;
                        if h.get("_http").is_none() && h.get("_err").is_none() {
                            let mut up = Map::new();
                            up.insert("id".into(), rec["id"].clone());
                            up.insert("hello".into(), h);
                            up.insert("last_hello".into(), json!(now));
                            upsert(up);
                        }
                    }
                } else if now - fnum(rec.get("last_probe")) >= PROBE_SECS {
                    probe(&rec).await;
                }
            }
        }
    });
    eprintln!("peers: shell owns the store + poller (MANAGER_PEERS_OWNER=shell)");
}

// ------------------------------------------------------------- mDNS glue (P2)
//
// peers.py start(): Zeroconf + register_service(ServiceInfo at lan_ip) +
// ServiceBrowser. mdns-sd mirrors that shape: one daemon thread, a browse
// receiver, and a registered ServiceInfo. Interop is on-wire, not in-code:
// zeroconf 0.15x reads what mdns-sd announces and vice versa (verified in
// tests/test_shell_parity_phase_p2.py in both directions).

use mdns_sd::{ResolvedService, ServiceDaemon, ServiceEvent, ServiceInfo, TxtProperty};

struct MdnsState {
    daemon: Option<ServiceDaemon>,
}

fn mdns() -> &'static Mutex<MdnsState> {
    static M: OnceLock<Mutex<MdnsState>> = OnceLock::new();
    M.get_or_init(|| Mutex::new(MdnsState { daemon: None }))
}

fn mdns_up() -> bool {
    mdns().lock().map(|g| g.daemon.is_some()).unwrap_or(false)
}

/// ServiceBrowser add/update callback: upsert a discovered peer.
fn on_service(info: &ResolvedService) {
    let props: HashMap<String, String> = info
        .txt_properties
        .iter()
        .map(|p: &TxtProperty| {
            (
                p.key().to_string(),
                String::from_utf8_lossy(p.val().unwrap_or(&[])).into_owned(),
            )
        })
        .collect();
    let pid = props.get("id").cloned().unwrap_or_default();
    if pid.is_empty() || pid == instance_id() {
        return; // never peer with ourselves
    }
    // zeroconf info.parsed_addresses(): first IPv4 wins; no v4 -> skip.
    // (HashSet order is arbitrary like zeroconf's list here; a multi-homed
    // peer rarely matters and both stacks prefer v4 the same way.)
    let ip = match info
        .addresses
        .iter()
        .find_map(|a| match a {
            mdns_sd::ScopedIp::V4(_) => Some(a.to_ip_addr().to_string()),
            _ => None,
        }) {
        Some(ip) => ip,
        None => return,
    };
    let fallback_port = store().lock().map(|st| st.api_port).unwrap_or(9000);
    let api_base = format!(
        "http://{}:{}",
        ip,
        if info.port == 0 { fallback_port } else { info.port }
    );
    let name = props
        .get("name")
        .filter(|n| !n.is_empty())
        .cloned()
        .unwrap_or_else(|| ip.clone());

    if let Ok(mut st) = store().lock() {
        let known = st.peers.get(&pid).cloned();
        // peers.py: a paired peer with a token keeps its record — only the
        // address re-points (the peer changed IPs); anything else is
        // replaced with a fresh 'found' record.
        let paired_token = known
            .as_ref()
            .filter(|k| k.get("state").and_then(|v| v.as_str()) == Some("paired"))
            .and_then(|k| k.get("token").and_then(|v| v.as_str()).map(|t| !t.is_empty()))
            .unwrap_or(false);
        if paired_token {
            let mut merged = known.unwrap().as_object().cloned().unwrap_or_default();
            merged.insert("api_base".into(), json!(api_base));
            merged.insert("last_probe".into(), json!(0));
            st.peers.insert(pid, Value::Object(merged));
        } else {
            let mut rec = Map::new();
            rec.insert("id".into(), json!(pid));
            rec.insert("name".into(), json!(name));
            rec.insert("api_base".into(), json!(api_base));
            rec.insert("source".into(), json!("mdns"));
            rec.insert("mdns_key".into(), json!(info.fullname.clone()));
            rec.insert("added".into(), json!(stamp()));
            rec.insert("state".into(), json!("found"));
            rec.insert("token".into(), json!(""));
            rec.insert("fails".into(), json!(0));
            st.peers.insert(pid, Value::Object(rec));
        }
        save_locked(&mut st);
    }
}

/// remove_service callback: browsing state is transient — a 'found' row
/// whose advertisement just expired is dropped. (Paired rows survive.)
fn forget_mdns(name: &str) {
    if let Ok(mut st) = store().lock() {
        st.peers.retain(|_, p| {
            !(p.get("mdns_key").and_then(|v| v.as_str()) == Some(name)
                && p.get("state").and_then(|v| v.as_str()) == Some("found"))
        });
        save_locked(&mut st);
    }
}

fn start_mdns() {
    let daemon = match ServiceDaemon::new() {
        Ok(d) => d,
        Err(_) => return, // peers.py's except path: _zc stays None, mdns:false
    };
    let (api_port, machine, version) = store()
        .lock()
        .map(|st| (st.api_port, st.machine.clone(), st.version.clone()))
        .unwrap_or((9000, String::new(), String::new()));
    // Announce only with a LAN route (peers.py: `if ip:`); browse anyway.
    // lan_ip() probes interfaces — its Windows arm yields no rows, so the
    // Windows shell browses silently like the code path allows; growing the
    // Windows probe is the windows-parity track's job.
    if let Some(ip) = crate::net_status::lan_ip() {
        let id = instance_id();
        // zeroconf defaults server= to the instance name, so python's
        // announcement is llm-<id>.local. — unique per instance. Reusing the
        // machine name would collide between instances on one host and
        // mdns-sd's proactive probing silently drops the registration.
        let instance = format!("llm-{}", id);
        let host = format!("{}.local.", instance);
        let name: &str = if machine.is_empty() { "manager" } else { machine.as_str() };
        let ap = api_port.to_string();
        let props = [
            ("id", id.as_str()),
            ("name", name),
            ("ver", version.as_str()),
            ("api_port", ap.as_str()),
        ];
        match ServiceInfo::new(
            SERVICE_TYPE,
            &instance,
            &host,
            ip.as_str(),
            api_port,
            &props[..],
        ) {
            Ok(si) => {
                if let Err(e) = daemon.register(si) {
                    eprintln!("peers: mDNS register failed: {e}");
                }
            }
            Err(e) => eprintln!("peers: mDNS ServiceInfo invalid: {e}"),
        }
    }
    match daemon.browse(SERVICE_TYPE) {
        Ok(rx) => {
            std::thread::spawn(move || {
                // ServiceFound is name-only; the Resolved payload carries
                // what _on_service needs, and 0.23 re-sends it on updates.
                while let Ok(ev) = rx.recv() {
                    match ev {
                        // 0.23 re-sends ServiceResolved on updates; there is
                        // no ServiceUpdated variant. zeroconf's add/update
                        // service callbacks both land here.
                        ServiceEvent::ServiceResolved(info) => on_service(&info),
                        ServiceEvent::ServiceRemoved(_, fullname) => {
                            forget_mdns(&fullname)
                        }
                        _ => {}
                    }
                }
            });
        }
        Err(_) => {
            let _ = daemon.shutdown();
            return;
        }
    }
    if let Ok(mut g) = mdns().lock() {
        g.daemon = Some(daemon);
    }
    eprintln!("peers: mDNS announce/browse up (_llm-manager._tcp)");
}

fn stop_mdns() {
    let daemon = mdns().lock().ok().and_then(|mut g| g.daemon.take());
    if let Some(d) = daemon {
        // shutdown unregisters (BYE records) and disconnects the browse
        // receiver, which ends the event thread.
        let _ = d.shutdown();
    }
    // peers.py stop(): drop ALL 'found' rows, paired survive, and save.
    if let Ok(mut st) = store().lock() {
        st.peers
            .retain(|_, p| p.get("state").and_then(|v| v.as_str()) != Some("found"));
        save_locked(&mut st);
    }
}

// ---------------------------------------------------------------- routes

/// The routes below are registered unconditionally like the F.1 ledger
/// routes, but every handler relays untouched unless the flag AND a repo
/// handle are present — with either missing, behavior is byte-identical to
/// the pre-P1 shell.
fn activated() -> bool {
    owner_is_shell() && cfg_dir().is_some()
}

/// When the flag is on, the five routes below answer from OUR store, which
/// skips Flask's before_request. Under the Next arrangement every one of them
/// was relayed and therefore gated, so the shell has to ask the same question
/// before it reads or writes the peer list: a token-less LAN/tailnet caller
/// must not read the peer snapshot, pair a new peer, add one, forget one, or
/// drive a retry. (Backend down falls back to the locality rule — the owner's
/// own machine keeps working.)
fn peer_of(req: &axum::extract::Request) -> std::net::SocketAddr {
    req.extensions()
        .get::<axum::extract::ConnectInfo<std::net::SocketAddr>>()
        .map(|ci| ci.0)
        .unwrap_or_else(|| std::net::SocketAddr::from(([127, 0, 0, 1], 0)))
}

// Owned arguments, not a borrow of `req`: the request body is not Sync, so a
// &Request held across the probe's await would make the handler's future
// non-Send and axum would reject the handler outright.
async fn wall_gate(
    proxy: &proxy::Proxy,
    peer: std::net::SocketAddr,
    headers: axum::http::HeaderMap,
) -> Option<Response> {
    if let Some(deny) = crate::wall::front_deny(peer, &headers) {
        return Some(deny);
    }
    crate::wall::gate_local_answer(proxy, &headers, peer).await
}

pub async fn handle_peers(
    State(proxy): State<proxy::Proxy>,
    req: axum::extract::Request,
) -> Response {
    if !activated() {
        return config_write::relay_untouched(proxy, req).await;
    }
    if let Some(deny) = wall_gate(&proxy, peer_of(&req), req.headers().clone()).await {
        return deny;
    }
    ApiResponse(snapshot()).into_response()
}

pub async fn handle_pair(
    State(proxy): State<proxy::Proxy>,
    req: axum::extract::Request,
) -> Response {
    if !activated() {
        return config_write::relay_untouched(proxy.clone(), req).await;
    }
    if let Some(deny) = wall_gate(&proxy, peer_of(&req), req.headers().clone()).await {
        return deny;
    }
    let data = wall_json(req).await;
    let url = data
        .get("url")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    finish(pair_url(&url).await)
}

pub async fn handle_add(
    State(proxy): State<proxy::Proxy>,
    req: axum::extract::Request,
) -> Response {
    if !activated() {
        return config_write::relay_untouched(proxy.clone(), req).await;
    }
    if let Some(deny) = wall_gate(&proxy, peer_of(&req), req.headers().clone()).await {
        return deny;
    }
    let data = wall_json(req).await;
    let url = data
        .get("url")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    finish(add_manual(&url).await)
}

pub async fn handle_forget(
    State(proxy): State<proxy::Proxy>,
    AxPath(pid): AxPath<String>,
    req: axum::extract::Request,
) -> Response {
    if !activated() {
        return config_write::relay_untouched(proxy, req).await;
    }
    if let Some(deny) = wall_gate(&proxy, peer_of(&req), req.headers().clone()).await {
        return deny;
    }
    let gone = if let (Ok(mut st), Some(_)) = (store().lock(), cfg_dir()) {
        if st.peers.remove(&pid).is_some() {
            save_locked(&mut st);
            true
        } else {
            false
        }
    } else {
        false
    };
    ApiResponse(json!({"success": gone})).into_response()
}

pub async fn handle_retry(
    State(proxy): State<proxy::Proxy>,
    AxPath(pid): AxPath<String>,
    req: axum::extract::Request,
) -> Response {
    if !activated() {
        return config_write::relay_untouched(proxy, req).await;
    }
    if let Some(deny) = wall_gate(&proxy, peer_of(&req), req.headers().clone()).await {
        return deny;
    }
    let rec = store()
        .lock()
        .ok()
        .and_then(|st| st.peers.get(&pid).cloned())
        .unwrap_or(Value::Null);
    if rec.get("api_base").and_then(|v| v.as_str()).unwrap_or("").is_empty() {
        return ApiResponse(json!({"success": false, "message": "unknown peer"}))
            .into_response();
    }
    probe(&rec).await;
    ApiResponse(json!({"success": true})).into_response()
}

async fn wall_json(req: axum::extract::Request) -> Value {
    // request.get_json(silent=True) or {}
    let bytes = axum::body::to_bytes(req.into_body(), 64 * 1024)
        .await
        .unwrap_or_default();
    serde_json::from_slice(&bytes).unwrap_or_else(|_| Value::Object(Map::new()))
}

/// pair/add: 200 when success, 400 otherwise (Flask status code rule).
fn finish(r: Value) -> Response {
    let ok = r.get("success").and_then(|v| v.as_bool()).unwrap_or(false);
    let status = if ok {
        axum::http::StatusCode::OK
    } else {
        axum::http::StatusCode::BAD_REQUEST
    };
    let resp = ApiResponse(r);
    (status, resp).into_response()
}
