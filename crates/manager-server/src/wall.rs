//! Phase D.13 — the front door, for the routes the shell answers itself.
//!
//! Phases D.4-D.10 moved real GET endpoints behind the shell's own answers.
//! The Python gate in app.py runs the checks in ``_security_gate`` BEFORE any
//! route is reached — but a request the shell answers never reaches the gate,
//! so the shell must run the same front door itself. Measured on the live
//! deployment while auditing D.11: a plain LAN curl of ``/api/backups`` and
//! ``/api/settings`` returned full data with NO token, and a cross-site
//! browser fetch with ``Origin: http://evil.example`` passed straight through.
//! Relayed routes were never the hole (the gate guards those); local-served
//! routes were.
//!
//! Design — one place decides, the same way ``/api/authorize`` already
//! works for the Next proxy: the shell re-runs the *header* wall itself
//! (cross-site, Origin, Host rebinding), then asks the backend's
//! ``/api/authorize`` probe with the caller's headers forwarded. The probe
//! passes through the Python gate untouched, so token state, throttle,
//! wall_local_browser and the chat-password check stay in exactly ONE
//! implementation — the backend's. Only when the backend is unreachable
//! (the D.6/D.8/D.9/D.10 case: the local answer exists PRECISELY for that)
//! does the shell decide alone, and then it only ever serves loopback
//! callers that no X-Forwarded-For header marks remote.
//!
//! Mirrors app.py: ``_clean_ip``/``_loopback``/``_xff_says_remote``/
//! ``_origin_ok``/``_host_ok_local``/``_local_addrs``/``_ts_host``/
//! ``_wall_local_browser``/``_net_key_active`` and the gate's own 403 bodies.

use std::net::{IpAddr, SocketAddr};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

use axum::body::Body;
use axum::extract::ConnectInfo;
use axum::http::{header, HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};

use crate::config_read::paths;
use crate::flask_json::flask_json_body;
use crate::proxy::Proxy;

// ---------------------------------------------------------------------------
// addresses (app.py: _clean_ip / _loopback / _xff_says_remote)
// ---------------------------------------------------------------------------

/// An address as the gate reads it: stripped, ONE IPv4-mapped prefix removed
/// (app.py:224 uses removeprefix — exactly one, so a forged double prefix
/// stays non-loopback).
pub fn clean_ip(value: &str) -> String {
    let mut s = value.trim();
    if let Some(rest) = s.strip_prefix("::ffff:") {
        s = rest;
    }
    s.trim().to_string()
}

/// 'This machine' — 127/8 and ::1. Empty is NOT loopback (unknown peer).
pub fn loopback(value: &str) -> bool {
    let ip = clean_ip(value);
    ip == "::1" || ip.starts_with("127.")
}

fn loopback_addr(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => v4.is_loopback(),
        IpAddr::V6(v6) => v6.is_loopback(),
    }
}

/// True when any X-Forwarded-For entry names a non-local address. One
/// direction only: XFF can mark a caller remote, never local (app.py's
/// reasoning: the header arrives written by someone else, and checking
/// every entry stops '127.0.0.1, 192.168.1.9' chains).
pub fn xff_says_remote(headers: &HeaderMap) -> bool {
    let raw = headers
        .get("x-forwarded-for")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("");
    raw.split(',').any(|a| {
        let a = clean_ip(a);
        !a.is_empty() && !loopback(&a)
    })
}

/// 'This machine's own browser/CLI' — loopback socket AND no XFF marking a
/// remote hop (the gate's ``local`` with the proxy stamp already folded in).
pub fn caller_is_local(peer: SocketAddr, headers: &HeaderMap) -> bool {
    loopback_addr(peer.ip()) && !xff_says_remote(headers)
}

// ---------------------------------------------------------------------------
// Origin / Host walls (app.py: _origin_ok / _host_ok_local / _local_addrs)
// ---------------------------------------------------------------------------

/// DASHBOARD_PORT: the unit sets LLM_MANAGER_DASHBOARD_PORT; 3000 is the
/// repo default. This is the port the rebinding wall admits non-loopback
/// Host headers on.
pub fn dashboard_port() -> u16 {
    std::env::var("LLM_MANAGER_DASHBOARD_PORT")
        .ok()
        .and_then(|s| s.trim().parse().ok())
        .unwrap_or(3000)
}

/// Split an http(s) origin 'scheme://host[:port]' into (scheme, host, Option
/// port). Deliberately strict: a browser Origin has no path, user or query,
/// and anything else fails the wall (mirrors urlsplit's behaviour on the
/// well-formed values real browsers send).
fn split_origin(origin: &str) -> Option<(String, String, Option<u16>)> {
    let (scheme, rest) = origin.split_once("://")?;
    if scheme != "http" && scheme != "https" {
        return None;
    }
    if rest.contains('/') || rest.contains('@') || rest.contains('?') {
        return None;
    }
    let (host, port) = match rest.rsplit_once(':') {
        Some((h, p)) => (h, Some(p.parse::<u16>().ok()?)),
        None => (rest, None),
    };
    let host = host
        .trim_matches(|c| c == '[' || c == ']')
        .to_ascii_lowercase();
    Some((scheme.to_ascii_lowercase(), host, port))
}

/// This box's global IPv4s, re-read every 5 minutes so a new Wi-Fi address
/// picks up automatically (app.py _local_addrs/_iface_v4 via psutil; the
/// shell goes straight to getifaddrs).
fn local_addrs() -> Vec<String> {
    static CACHE: OnceLock<Mutex<(Instant, Vec<String>)>> = OnceLock::new();
    let cell =
        CACHE.get_or_init(|| Mutex::new((Instant::now() - Duration::from_secs(600), Vec::new())));
    let mut g = cell.lock().unwrap();
    if g.0.elapsed() > Duration::from_secs(300) || g.1.is_empty() {
        let ips = iface_v4();
        if !ips.is_empty() {
            *g = (Instant::now(), ips);
        }
    }
    g.1.clone()
}

fn iface_v4() -> Vec<String> {
    // app.py uses psutil.net_if_addrs() for exactly this. The shell's
    // equivalent on Unix is getifaddrs(3) (libc is already a dependency);
    // on Windows there is no getifaddrs in the CRT, and GetAdaptersAddresses
    // is a whole crate of structs for one Origin check — so Windows parses
    // `ipconfig` best-effort. The failure mode of an EMPTY list is the one
    // app.py already documented (Windows install: every LAN-phone Origin got
    // rejected and POSTs 403'd), so it is loud, not silent, and the Windows
    // shell has never served these routes on a real box yet.
    #[cfg(unix)]
    {
        let mut ips = Vec::new();
        unsafe {
            let mut ifap: *mut libc::ifaddrs = std::ptr::null_mut();
            if libc::getifaddrs(&mut ifap) == 0 {
                let mut cur = ifap;
                while !cur.is_null() {
                    let sa = (*cur).ifa_addr;
                    if !sa.is_null() && (*sa).sa_family as i32 == libc::AF_INET {
                        let sin = &*(sa as *const libc::sockaddr_in);
                        ips.push(
                            std::net::Ipv4Addr::from(u32::from_be(sin.sin_addr.s_addr)).to_string(),
                        );
                    }
                    cur = (*cur).ifa_next;
                }
                libc::freeifaddrs(ifap);
            }
        }
        ips.sort();
        ips.dedup();
        ips
    }
    #[cfg(windows)]
    {
        let mut ips = Vec::new();
        if let Ok(out) = std::process::Command::new("ipconfig").output() {
            let txt = String::from_utf8_lossy(&out.stdout);
            for line in txt.lines() {
                if let Some(pos) = line.find("IPv4") {
                    if let Some(addr) = line[pos..].split(':').nth(1) {
                        let addr = addr.trim();
                        if addr.parse::<std::net::Ipv4Addr>().is_ok() {
                            ips.push(addr.to_string());
                        }
                    }
                }
            }
        }
        ips.sort();
        ips.dedup();
        ips
    }
}

/// The tailnet DNS name of this machine (first CertDomain, else Self.DNSName),
/// cached 60 s exactly like app.py's _ts_state. '' when tailscale is absent.
fn ts_host() -> String {
    static CACHE: OnceLock<Mutex<(Instant, String)>> = OnceLock::new();
    let cell = CACHE
        .get_or_init(|| Mutex::new((Instant::now() - Duration::from_secs(120), String::new())));
    let mut g = cell.lock().unwrap();
    if g.0.elapsed() > Duration::from_secs(60) {
        g.0 = Instant::now();
        g.1 = tailscale_host();
    }
    g.1.clone()
}

fn tailscale_host() -> String {
    let out = match std::process::Command::new("tailscale")
        .arg("status")
        .arg("--json")
        .output()
    {
        Ok(o) if o.status.success() => o.stdout,
        _ => return String::new(),
    };
    let st: serde_json::Value = match serde_json::from_slice(&out) {
        Ok(v) => v,
        Err(_) => return String::new(),
    };
    let domains: Vec<String> = st
        .get("CertDomains")
        .and_then(|v| v.as_array())
        .map(|a| {
            a.iter()
                .filter_map(|d| d.as_str())
                .map(|d| d.to_string())
                .filter(|d| !d.is_empty())
                .collect()
        })
        .unwrap_or_default();
    if let Some(d) = domains.first() {
        return d.to_ascii_lowercase();
    }
    st.get("Self")
        .and_then(|s| s.get("DNSName"))
        .and_then(|d| d.as_str())
        .unwrap_or("")
        .trim_end_matches('.')
        .to_ascii_lowercase()
}

/// app.py _origin_ok, byte-for-byte semantics.
pub fn origin_ok(origin: &str) -> bool {
    if origin.is_empty() {
        return true; // CLI/SDK never send Origin
    }
    let (_scheme, host, port) = match split_origin(origin) {
        Some(v) => v,
        None => return false,
    };
    if host == "localhost" || host == "127.0.0.1" || host == "::1" {
        return true;
    }
    let ts = ts_host();
    if !ts.is_empty() && host == ts {
        return true; // tailnet-served dashboard (Tailscale Serve https route)
    }
    port == Some(dashboard_port()) && local_addrs().contains(&host)
}

/// app.py _RFC1918 (fullmatch).
fn rfc1918(host: &str) -> bool {
    let parts: Vec<&str> = host.split('.').collect();
    if parts.len() != 4 {
        return false;
    }
    let parsed: Option<Vec<u32>> = parts.iter().map(|p| p.parse::<u32>().ok()).collect();
    let n = match parsed {
        Some(n) => n,
        None => return false,
    };
    let (a, b, c, d) = (n[0], n[1], n[2], n[3]);
    if d > 255 || c > 255 {
        return false;
    }
    if a == 192 && b == 168 {
        return true;
    }
    if a == 10 {
        return true;
    }
    if a == 172 && (16..=31).contains(&b) {
        return true;
    }
    false
}

/// app.py _host_ok_local: the Host header of a LOCAL caller must name this
/// machine by a loopback name, a LAN IP literal, or carry the dashboard port
/// (the :3000 proxy forwards the browser's Host). A domain name on :9000 is
/// DNS rebinding.
pub fn host_ok_local(host: &str) -> bool {
    if host.is_empty() {
        return true; // pre-HTTP/1.1 client with no Host header
    }
    let (name, _port) = match host.rsplit_once(':') {
        Some((h, p)) if p.parse::<u16>().is_ok() => (h, p),
        _ => (host, ""),
    };
    let name = name
        .trim_matches(|c| c == '[' || c == ']')
        .to_ascii_lowercase();
    if name.is_empty() {
        return true; // no Host hostname: urlsplit('//' + host).hostname is None
    }
    if name == "localhost" || name == "127.0.0.1" || name == "::1" || rfc1918(&name) {
        return true;
    }
    host.ends_with(&format!(":{}", dashboard_port()))
}

/// The Tailscale Serve shape from the box itself.
///
/// A browser ON this machine opening `https://<box>.<tailnet>.ts.net:9443`
/// reaches us through Serve's own loopback hop: the socket peer is loopback
/// while `Host` carries the Serve name and its 9443 port. `host_ok_local`
/// rejects that (not a loopback name, not `:3000`), but the layer this shell
/// replaced never saw that Host at all — Next's rewrite proxy set it to
/// `localhost:9000` before Flask's wall ran, so the same visit used to pass by
/// construction. Accepting this box's own Serve name restores that behaviour
/// without opening anything: the arm needs OUR socket peer to be loopback
/// (a remote caller cannot forge that), and the name must equal this machine's
/// own tailnet DNS name from `ts_host()` — any other `.ts.net`, and any other
/// machine's, still fails.
fn ts_serve_host_ok(host: &str, peer: SocketAddr) -> bool {
    if !peer.ip().is_loopback() {
        return false;
    }
    let ts = ts_host();
    if ts.is_empty() {
        return false; // no tailnet here: the arm is inert
    }
    let (name, _port) = match host.rsplit_once(':') {
        Some((h, p)) if p.parse::<u16>().is_ok() => (h, p),
        _ => (host, ""),
    };
    let name = name
        .trim_matches(|c| c == '[' || c == ']')
        .to_ascii_lowercase();
    name == ts.to_ascii_lowercase()
}

// ---------------------------------------------------------------------------
// the gate's 403 bodies (flask_json keeps them byte-identical to jsonify)
// ---------------------------------------------------------------------------

pub fn flask_forbidden_json(message: &str) -> Response {
    let body = serde_json::json!({ "success": false, "message": message });
    (
        StatusCode::FORBIDDEN,
        [(header::CONTENT_TYPE, "application/json")],
        flask_json_body(&body),
    )
        .into_response()
}

/// The password prompt the gate sends a remote caller with no valid token.
/// Static on purpose — app.py ships literal '<host>:<dashboard-port>'
/// placeholders (the shell must NOT invent its own host into it, or the
/// bytes stop matching what the gate says when the backend answers).
pub fn net_pw_message() -> &'static str {
    "Manager password required \u{2014} open the dashboard once as \
     http://<host>:<dashboard-port>/?token=<password> (set one under \
     Networking \u{2192} Tailscale)"
}

/// security.env lives at repo/config/security.env (app.py's SECURITY_ENV_FILE
/// is __file__-relative, not the state tree). During the Rust transition the
/// shell runs from the port clone while the live backend runs from the Python
/// repo, so the LIVE unit pins LLM_MANAGER_SECURITY_ENV to the file the
/// backend actually reads — without that pin the shell would answer phone
/// state from the clone's copy and silently disagree after any Settings
/// toggle. Env override wins, then repo_dir/config/security.env.
pub(crate) fn security_env_text() -> String {
    match security_env_path() {
        Some(p) => std::fs::read_to_string(p).unwrap_or_default(),
        None => String::new(),
    }
}

/// The same resolution as a function, so a writer can target exactly the file
/// the gate reads (`POST /api/auth/wall-local` in auth_write.rs). One place
/// decides, or the gate and the writer can disagree about WHICH security.env
/// they are arguing over.
pub fn security_env_path() -> Option<std::path::PathBuf> {
    if let Some(p) = std::env::var("LLM_MANAGER_SECURITY_ENV")
        .ok()
        .filter(|s| !s.trim().is_empty())
    {
        return Some(std::path::PathBuf::from(p.trim()));
    }
    paths()
        .repo_dir
        .as_ref()
        .map(|repo| repo.join("config").join("security.env"))
}

pub(crate) fn security_env_value(key: &str) -> String {
    for line in security_env_text().lines() {
        if let Some(v) = line.trim().strip_prefix(&format!("{key}=")) {
            return v.trim().to_string();
        }
    }
    String::new()
}

/// app.py _wall_local_browser: env first (settings route takes effect with no
/// restart), file second (hand-edited security.env in run modes that never
/// load it). '' means off.
pub fn wall_local_browser() -> bool {
    let v = std::env::var("MANAGER_WALL_LOCAL_BROWSER")
        .unwrap_or_default()
        .trim()
        .to_ascii_lowercase();
    let v = if !v.is_empty() {
        v
    } else {
        security_env_value("MANAGER_WALL_LOCAL_BROWSER").to_ascii_lowercase()
    };
    v == "1" || v == "true" || v == "yes" || v == "on"
}

/// app.py _net_key_active: a network password EXISTS somewhere (MANAGER_TOKEN
/// env or security.env, or the dashboard auth hash). The chat-password store
/// is deliberately not probed here: this only chooses the denial *message*,
/// and a token can never be *verified* while the backend is down anyway —
/// remote callers get denied either way, and the probe path (backend up)
/// checks every key through the real gate.
/// `AUTH_FILE` (app.py:80): `~/.local/share/llm-manager/auth.json`, overridable
/// for tests the way the other stores are (`LLM_MANAGER_CONFIG_DIR`,
/// `LLM_MANAGER_SECURITY_ENV`). One path for reader and writer, or the shell can
/// save a password into one file and knock on another.
pub fn auth_json_path() -> Option<std::path::PathBuf> {
    if let Some(p) = std::env::var("LLM_MANAGER_AUTH_FILE")
        .ok()
        .filter(|s| !s.trim().is_empty())
    {
        return Some(std::path::PathBuf::from(p.trim()));
    }
    crate::home_logs::home_dir().map(|h| h.join(".local/share/llm-manager/auth.json"))
}

pub fn net_key_active() -> bool {
    if !std::env::var("MANAGER_TOKEN")
        .unwrap_or_default()
        .trim()
        .is_empty()
    {
        return true;
    }
    if !security_env_value("MANAGER_TOKEN").is_empty() {
        return true;
    }
    // One home rule for the whole shell: ntpath ignores HOME, so reading HOME
    // first here would look for auth.json in a folder the backend never uses.
    if let Some(auth) = auth_json_path() {
        if let Ok(txt) = std::fs::read_to_string(auth) {
            if let Ok(v) = serde_json::from_str::<serde_json::Value>(&txt) {
                if v.get("token_hash")
                    .and_then(|h| h.as_str())
                    .map(|h| !h.is_empty())
                    .unwrap_or(false)
                {
                    return true;
                }
            }
        }
    }
    false
}

// ---------------------------------------------------------------------------
// the front door itself
// ---------------------------------------------------------------------------

/// The pure header wall — everything the gate checks BEFORE token state, so
/// it needs no backend. Returns Some(deny) with the gate's exact 403 body.
pub fn front_deny(peer: SocketAddr, headers: &HeaderMap) -> Option<Response> {
    if headers
        .get("sec-fetch-site")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        == "cross-site"
    {
        return Some(flask_forbidden_json("blocked: cross-site browser request"));
    }
    let origin = headers
        .get(header::ORIGIN)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("");
    if !origin_ok(origin) {
        return Some(flask_forbidden_json(
            "blocked: browser Origin is not the Manager dashboard",
        ));
    }
    if caller_is_local(peer, headers) {
        let host = headers
            .get(header::HOST)
            .and_then(|v| v.to_str().ok())
            .unwrap_or("");
        if !host_ok_local(host) && !ts_serve_host_ok(host, peer) {
            return Some(flask_forbidden_json(
                "blocked: request Host is not a local address (DNS-rebinding protection)",
            ));
        }
    }
    None
}

/// Headers the probe must carry so the backend gate sees THIS caller, not
/// the shell: the socket stamp, the caller's token, and the Origin /
/// Sec-Fetch / XFF / Cookie values the wall itself reads. (autostart.rs's
/// original probe forwarded only token + stamp; the gate reads more than
/// that, so a stripped probe could pass where the real relayed request
/// would have been blocked.)
pub fn gate_headers(headers: &HeaderMap, peer: SocketAddr) -> Vec<(&'static str, String)> {
    let mut out = vec![
        ("x-manager-proxy", "1".to_string()),
        (
            "x-manager-remote",
            crate::proxy::stamp_remote(peer, headers),
        ),
    ];
    for name in [
        "x-manager-token",
        "origin",
        "sec-fetch-site",
        "sec-fetch-mode",
        "cookie",
    ] {
        if let Some(v) = headers.get(name).and_then(|v| v.to_str().ok()) {
            out.push((name, v.to_string()));
        }
    }
    // XFF is written, not echoed: the probe must reach the gate with the SAME
    // locality the relayed request would have carried (the caller's chain plus
    // our peer), or a route we answer locally would be MORE open than the same
    // route relayed to Flask.
    out.push(("x-forwarded-for", crate::proxy::xff_for(peer, headers)));
    out
}

pub enum Probe {
    Allowed,
    /// The backend gate refused: pass its status + bytes through untouched,
    /// exactly as a relayed request would have delivered them.
    Denied(StatusCode, Vec<u8>, String),
    /// The backend is not answering at all.
    Down,
}

pub async fn probe(proxy: &Proxy, headers: &HeaderMap, peer: SocketAddr) -> Probe {
    let hs = gate_headers(headers, peer);
    match proxy
        .relay("/api/authorize", reqwest::Method::GET, hs, None)
        .await
    {
        Ok((status, bytes, ctype)) => {
            if status.is_success() {
                Probe::Allowed
            } else if status == StatusCode::NOT_FOUND || status == StatusCode::METHOD_NOT_ALLOWED {
                // A backend too old to HAVE /api/authorize has no gate at
                // all — every Flask route answers ungated there, so gating
                // the shell's local answers would not be parity, it would be
                // a new lock that the Python stack never had. The header
                // walls (front_deny) still ran; only the token half is a
                // no-op because there is nothing enforcing it behind us.
                Probe::Allowed
            } else {
                Probe::Denied(status, bytes, ctype)
            }
        }
        Err(_) => Probe::Down,
    }
}

/// The token half of the wall for a route the shell answers from its OWN state
/// (front_deny has already run). A route that used to reach the gate by being
/// relayed must not become more open just because the shell can answer it
/// faster: this asks the backend "may this caller act?" and hands back its 403
/// untouched when it may not. Backend down => the locality rule
/// (`deny_when_backend_down`): the owner's own machine may still see the
/// answer, a remote caller may not.
pub async fn gate_local_answer(
    proxy: &Proxy,
    headers: &HeaderMap,
    peer: SocketAddr,
) -> Option<Response> {
    match probe(proxy, headers, peer).await {
        Probe::Allowed => None,
        Probe::Denied(status, bytes, ctype) => {
            Some((status, [(header::CONTENT_TYPE, ctype)], bytes).into_response())
        }
        Probe::Down => deny_when_backend_down(peer, headers),
    }
}

/// One call for a handler that answers entirely from the shell's own state and
/// has no relay fallback of its own: the header walls, then the backend's own
/// gate. Every `/api/` path in app.py passes `_security_gate()` — a route the
/// shell used to relay was therefore gated whether or not it cared about the
/// caller, so a route the shell now answers must ask the same question or it
/// became more open by being faster.
pub async fn gate_shell_answer(
    proxy: &Proxy,
    headers: &HeaderMap,
    peer: SocketAddr,
) -> Option<Response> {
    if let Some(deny) = front_deny(peer, headers) {
        return Some(deny);
    }
    gate_local_answer(proxy, headers, peer).await
}

/// The backend is unreachable: decide alone, and only ever serve this
/// machine. A caller XFF marks remote, or a local BROWSER while
/// wall_local_browser is on, still gets the gate's wall text. This branch
/// exists for the degraded state the D.6/D.8/D.9/D.10 answers were built
/// for; every normal request is decided by the probe instead.
pub fn deny_when_backend_down(peer: SocketAddr, headers: &HeaderMap) -> Option<Response> {
    if !caller_is_local(peer, headers) {
        let msg = if net_key_active() {
            net_pw_message().to_string()
        } else {
            "This Manager has no network password set, so it only serves localhost. \
             Set one (Networking card) to allow LAN/tailnet access."
                .to_string()
        };
        return Some(flask_forbidden_json(&msg));
    }
    // Local caller: the gate's local-browser pass applies unless
    // wall_local_browser is on (then a browser without a verified token is
    // stopped; a script still passes — 'local scripts/CLIs keep working').
    if net_key_active() && wall_local_browser() && headers.contains_key("sec-fetch-mode") {
        return Some(flask_forbidden_json(net_pw_message()));
    }
    None
}

/// Wrap a locally-computed answer: run the front door, let the backend's own
/// gate decide the caller (probe), then serve `local` — or relay when there
/// is no local answer (HOME unresolvable etc.), exactly like before.
/// `serve_local_gated` for answers with a side effect. The difference is the
/// order: the write closure runs only after the front door and the backend's
/// own gate have let the caller through, so a caller the gate would refuse
/// never touches the file. When the backend is unreachable the degraded wall
/// decides (`deny_when_backend_down`) and, if it passes, the shell writes —
/// the config card still saving with the engine down is the whole point.
pub async fn serve_local_write(
    proxy: Proxy,
    req: axum::extract::Request,
    body_limit: usize,
    write: impl FnOnce(axum::body::Bytes) -> Response,
) -> Response {
    serve_local_write_choice(proxy, req, body_limit, |b| WriteChoice::Local(write(b))).await
}

/// Either answer from the shell's own state or hand the SAME request to the
/// backend after it has been read once. Routes like `/api/alerts` write a
/// plain config file but also have flags (`test`, `clear_history`) whose
/// effects live in the backend's memory: the flags are peeked, and a request
/// carrying them relays untouched instead of being half-applied by two
/// writers.
pub enum WriteChoice {
    Local(Response),
    Relay,
}

pub async fn serve_local_write_choice(
    proxy: Proxy,
    req: axum::extract::Request,
    body_limit: usize,
    decide: impl FnOnce(axum::body::Bytes) -> WriteChoice,
) -> Response {
    serve_local_write_choice_async(proxy, req, body_limit, |b| async move { decide(b) }).await
}

/// The read-side twin of `serve_local_write_choice_async`, for a GET whose
/// local answer has to await (engine probes) and may write something on the way
/// (`/api/model-access/friend/script` hands an older friend row a `dl` token,
/// app.py:7950). `decide` returns `None` for "this answer needs the backend",
/// and the untouched request is forwarded. The gate runs before `decide`, so a
/// caller the wall refuses never touches the store.
pub async fn serve_local_read_choice_async<F>(
    proxy: Proxy,
    req: axum::extract::Request,
    decide: impl FnOnce() -> F,
) -> Response
where
    F: std::future::Future<Output = Option<Response>>,
{
    let peer = req
        .extensions()
        .get::<ConnectInfo<SocketAddr>>()
        .map(|ci| ci.0)
        .unwrap_or_else(|| SocketAddr::from(([127, 0, 0, 1], 0)));
    let (parts, body) = req.into_parts();
    let headers = parts.headers.clone();
    if let Some(deny) = front_deny(peer, &headers) {
        return deny;
    }
    let allowed = match probe(&proxy, &headers, peer).await {
        Probe::Allowed => true,
        Probe::Denied(status, bytes, ctype) => {
            return (status, [(header::CONTENT_TYPE, ctype)], bytes).into_response()
        }
        Probe::Down => deny_when_backend_down(peer, &headers).is_none(),
    };
    if !allowed {
        return deny_when_backend_down(peer, &headers)
            .unwrap_or_else(|| (StatusCode::FORBIDDEN).into_response());
    }
    match decide().await {
        Some(r) => r,
        None => {
            let req = axum::http::Request::from_parts(parts, body);
            proxy.forward(req, peer).await
        }
    }
}

/// The same gate for a local answer that has to await on the way to the disk.
/// `/api/services/<key>/chat-harness` rings the backend's loopback
/// stop-harness bell BEFORE it rewrites services.json (app.py tears the old
/// harness down first, and that teardown branches on the value still on disk),
/// which a sync `decide` closure cannot do.
pub async fn serve_local_write_choice_async<F>(
    proxy: Proxy,
    req: axum::extract::Request,
    body_limit: usize,
    decide: impl FnOnce(axum::body::Bytes) -> F,
) -> Response
where
    F: std::future::Future<Output = WriteChoice>,
{
    let peer = req
        .extensions()
        .get::<ConnectInfo<SocketAddr>>()
        .map(|ci| ci.0)
        .unwrap_or_else(|| SocketAddr::from(([127, 0, 0, 1], 0)));
    let (parts, body) = req.into_parts();
    let headers = parts.headers.clone();
    if let Some(deny) = front_deny(peer, &headers) {
        return deny;
    }
    let allowed = match probe(&proxy, &headers, peer).await {
        Probe::Allowed => true,
        Probe::Denied(status, bytes, ctype) => {
            return (status, [(header::CONTENT_TYPE, ctype)], bytes).into_response()
        }
        Probe::Down => deny_when_backend_down(peer, &headers).is_none(),
    };
    if !allowed {
        // probe Denied already returned; this is the Down-and-refused case, and
        // the body the caller sent is dropped unread.
        return deny_when_backend_down(peer, &headers)
            .unwrap_or_else(|| (StatusCode::FORBIDDEN).into_response());
    }
    match axum::body::to_bytes(body, body_limit).await {
        Ok(bytes) => match decide(bytes.clone()).await {
            WriteChoice::Local(r) => r,
            WriteChoice::Relay => {
                // The gate already allowed this caller; the backend runs its
                // own gate on the forwarded copy, exactly as on any relayed
                // request. Rebuild the request from the untouched parts.
                let req = axum::http::Request::from_parts(parts, Body::from(bytes));
                proxy.forward(req, peer).await
            }
        },
        Err(_) => (
            StatusCode::PAYLOAD_TOO_LARGE,
            [(header::CONTENT_TYPE, "application/json")],
            flask_json_body(&serde_json::json!({
                "success": false,
                "message": "request body too large"
            })),
        )
            .into_response(),
    }
}

pub async fn serve_local_gated(
    local: Option<Response>,
    proxy: Proxy,
    req: axum::extract::Request,
) -> Response {
    let peer = req
        .extensions()
        .get::<ConnectInfo<SocketAddr>>()
        .map(|ci| ci.0)
        .unwrap_or_else(|| SocketAddr::from(([127, 0, 0, 1], 0)));
    let headers = req.headers().clone();
    if let Some(deny) = front_deny(peer, &headers) {
        return deny;
    }
    match probe(&proxy, &headers, peer).await {
        Probe::Allowed => match local {
            Some(r) => r,
            None => proxy.forward(forwardable(req), peer).await,
        },
        Probe::Denied(status, bytes, ctype) => {
            (status, [(header::CONTENT_TYPE, ctype)], bytes).into_response()
        }
        Probe::Down => {
            if let Some(deny) = deny_when_backend_down(peer, &headers) {
                return deny;
            }
            match local {
                Some(r) => r,
                None => proxy.forward(forwardable(req), peer).await,
            }
        }
    }
}

/// Rebuild the request for forwarding after the header clone. Every gated
/// route is a GET (the shell only answers GETs; other methods relay whole),
/// so an empty body is faithful.
fn forwardable(req: axum::extract::Request) -> axum::http::Request<Body> {
    let (parts, _body) = req.into_parts();
    axum::http::Request::from_parts(parts, Body::empty())
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::http::HeaderValue;

    fn peer(s: &str) -> SocketAddr {
        s.parse().unwrap()
    }

    #[test]
    fn loopback_matrix() {
        // mirrors app.py _loopback: 127/8 + ::1, mapped prefix stripped,
        // empty is NOT loopback
        assert!(loopback("127.0.0.1"));
        assert!(loopback("127.4.5.6"));
        assert!(loopback("::1"));
        assert!(loopback("::ffff:127.0.0.1"));
        assert!(loopback("::ffff:127.0.0.1"));
        assert!(!loopback(" ::ffff::1 ")); // removeprefix eats ONE prefix -> ":1"
        assert!(!loopback("::ffff::ffff:127.0.0.1")); // forged double prefix
        assert!(!loopback(""));
        assert!(!loopback("192.168.1.9"));
        assert!(!loopback("100.64.0.3")); // tailnet is NOT local
        assert!(!loopback("fe80::2"));
    }

    #[test]
    fn xff_marks_remote_only() {
        let mut h = HeaderMap::new();
        assert!(!xff_says_remote(&h));
        h.insert("x-forwarded-for", HeaderValue::from_static("127.0.0.1"));
        assert!(!xff_says_remote(&h));
        h.insert("x-forwarded-for", HeaderValue::from_static("100.64.5.6"));
        assert!(xff_says_remote(&h));
        // forged first hop with a local prefix: EVERY entry is checked
        h.insert(
            "x-forwarded-for",
            HeaderValue::from_static("127.0.0.1, 192.168.1.9"),
        );
        assert!(xff_says_remote(&h));
    }

    #[test]
    fn origin_wall() {
        // empty = CLI, allowed; loopback names on any port allowed
        assert!(origin_ok(""));
        assert!(origin_ok("http://127.0.0.1:3000"));
        assert!(origin_ok("http://localhost:9000"));
        assert!(origin_ok("http://[::1]:3000"));
        // foreign schemes/hosts rejected; non-loopback needs our own IP +
        // the dashboard port (192.168.1.170 is this box, port 3000 the dash)
        assert!(!origin_ok("https://evil.example"));
        assert!(!origin_ok("http://evil.example:3000"));
        assert!(!origin_ok("null"));
        let ours = local_addrs();
        if let Some(ip) = ours.iter().find(|a| rfc1918(a)) {
            assert!(origin_ok(&format!("http://{ip}:3000")));
            assert!(!origin_ok(&format!("http://{ip}:8080")));
        }
    }

    #[test]
    fn host_rebinding_guard() {
        assert!(host_ok_local("")); // no Host header
        assert!(host_ok_local("127.0.0.1:9000"));
        assert!(host_ok_local("localhost:3000"));
        assert!(host_ok_local("192.168.1.170:9000")); // LAN literal
        assert!(host_ok_local("10.0.0.5:9000"));
        assert!(host_ok_local("172.16.0.2:9000"));
        assert!(!host_ok_local("evil.example:9000"));
        assert!(!host_ok_local("attacker.invalid"));
        // domain + dashboard port passes exactly like app.py (the :3000 proxy
        // forwards the browser's Host; rebinding is caught by Origin instead)
        assert!(host_ok_local("evil.example:3000"));
    }

    #[test]
    fn serve_host_from_the_box_itself_is_not_rebinding() {
        let ts = ts_host();
        if ts.is_empty() {
            // No tailnet on this machine (CI): the arm must stay inert, and the
            // Serve name must not be special-cased into a pass.
            assert!(!ts_serve_host_ok(
                "some-box.ts.net:9443",
                peer("127.0.0.1:5555")
            ));
            return;
        }
        // The owner's browser on this box, arriving through Serve's loopback hop.
        assert!(ts_serve_host_ok(
            &format!("{}:9443", ts),
            peer("127.0.0.1:5555")
        ));
        assert!(ts_serve_host_ok(&ts, peer("127.0.0.1:5555")));
        // Another tailnet machine's name, or any other domain, is still rebinding.
        assert!(!ts_serve_host_ok(
            "other-box.ts.net:9443",
            peer("127.0.0.1:5555")
        ));
        assert!(!ts_serve_host_ok(
            "evil.example:9443",
            peer("127.0.0.1:5555")
        ));
        // Only the Serve hop's own loopback socket qualifies; a LAN socket with
        // the same Host header does not.
        assert!(!ts_serve_host_ok(
            &format!("{}:9443", ts),
            peer("192.168.1.40:5555")
        ));
        // End to end: the same shape rust-live.sh verify probes must not deny.
        let mut h = HeaderMap::new();
        h.insert(
            header::HOST,
            HeaderValue::from_str(&format!("{}:9443", ts)).unwrap(),
        );
        h.insert(
            header::ORIGIN,
            HeaderValue::from_str(&format!("https://{ts}")).unwrap(),
        );
        h.insert("sec-fetch-mode", HeaderValue::from_static("navigate"));
        h.insert("sec-fetch-site", HeaderValue::from_static("same-origin"));
        assert!(
            front_deny(peer("127.0.0.1:5555"), &h).is_none(),
            "Serve-shaped call from this box must reach the route, not the wall"
        );
    }

    #[test]
    fn front_deny_matrix() {
        // cross-site browser fetch -> blocked, whatever the socket
        let mut h = HeaderMap::new();
        h.insert("sec-fetch-site", HeaderValue::from_static("cross-site"));
        let d = front_deny(peer("127.0.0.1:5555"), &h).expect("cross-site denied");
        assert_eq!(d.status(), StatusCode::FORBIDDEN);

        // evil Origin -> blocked
        let mut h = HeaderMap::new();
        h.insert("origin", HeaderValue::from_static("http://evil.example"));
        assert!(front_deny(peer("127.0.0.1:5555"), &h).is_some());

        // local socket under a rebinding Host -> blocked
        let mut h = HeaderMap::new();
        h.insert(header::HOST, HeaderValue::from_static("evil.example:9000"));
        assert!(front_deny(peer("127.0.0.1:5555"), &h).is_some());

        // XFF marking a remote hop over a loopback socket -> NOT local
        let mut h = HeaderMap::new();
        h.insert("x-forwarded-for", HeaderValue::from_static("100.64.1.2"));
        // (no Host header set here, so front_deny itself allows; the locality
        // flip is what deny_when_backend_down keys on below)
        assert!(front_deny(peer("127.0.0.1:5555"), &h).is_none());
        assert!(!caller_is_local(peer("127.0.0.1:5555"), &h));
        assert!(caller_is_local(peer("127.0.0.1:5555"), &HeaderMap::new()));
        assert!(!caller_is_local(
            peer("192.168.1.9:5555"),
            &HeaderMap::new()
        ));
    }

    #[test]
    fn backend_down_fallback_serves_localhost_only() {
        // remote caller -> denied, with a wall message
        let d = deny_when_backend_down(peer("192.168.1.9:5555"), &HeaderMap::new())
            .expect("remote denied while backend is down");
        assert_eq!(d.status(), StatusCode::FORBIDDEN);

        // XFF-marked caller over a loopback socket -> denied
        let mut h = HeaderMap::new();
        h.insert("x-forwarded-for", HeaderValue::from_static("8.8.8.8"));
        assert!(deny_when_backend_down(peer("127.0.0.1:5555"), &h).is_some());

        // plain local script -> allowed
        assert!(deny_when_backend_down(peer("127.0.0.1:5555"), &HeaderMap::new()).is_none());
    }

    #[test]
    fn gate_headers_forward_everything_the_gate_reads() {
        let mut h = HeaderMap::new();
        h.insert("x-manager-token", HeaderValue::from_static("tk"));
        h.insert("origin", HeaderValue::from_static("http://127.0.0.1:3000"));
        h.insert("sec-fetch-site", HeaderValue::from_static("same-origin"));
        h.insert("sec-fetch-mode", HeaderValue::from_static("navigate"));
        h.insert("x-forwarded-for", HeaderValue::from_static("100.64.0.9"));
        h.insert("cookie", HeaderValue::from_static("mgr_wall=1"));
        let names: Vec<&str> = gate_headers(&h, peer("127.0.0.1:5"))
            .iter()
            .map(|(n, _)| *n)
            .collect();
        for want in [
            "x-manager-proxy",
            "x-manager-remote",
            "x-manager-token",
            "origin",
            "sec-fetch-site",
            "sec-fetch-mode",
            "x-forwarded-for",
            "cookie",
        ] {
            assert!(names.contains(&want), "probe must carry {want}: {names:?}");
        }
    }

    #[test]
    fn probe_locality_matches_what_a_relay_would_carry() {
        // The probe must not see a MORE local caller than the relayed request
        // would have: XFF is written (caller chain + our peer), not echoed.
        let mut h = HeaderMap::new();
        h.insert("x-forwarded-for", HeaderValue::from_static("8.8.8.8"));
        let got = gate_headers(&h, peer("192.168.1.9:5"))
            .into_iter()
            .find(|(n, _)| *n == "x-forwarded-for")
            .map(|(_, v)| v)
            .expect("probe carries x-forwarded-for");
        assert_eq!(got, "8.8.8.8, 192.168.1.9");

        // No client XFF at all (curl from a LAN device) still names the peer, so
        // the gate's socket+XFF branch cannot read that caller as local.
        let bare = gate_headers(&HeaderMap::new(), peer("192.168.1.9:5"))
            .into_iter()
            .find(|(n, _)| *n == "x-forwarded-for")
            .map(|(_, v)| v)
            .expect("probe carries x-forwarded-for");
        assert_eq!(bare, "192.168.1.9");
    }
}
