//! Phase D.15: the Networking card's GETs, answered by the shell.
//!
//! Every value here is a fact about THIS machine — security.env, the socket
//! table, the host firewall, ~/.hermes config files — so the shell answers it
//! with the same inputs Python reads (same files, same subprocesses on the
//! same box). What deliberately does NOT live here:
//! - updater_rollback_info: it reads the git repo the UPDATER updates, which
//!   during the Rust transition is the live Python repo at a different path
//!   than our MANAGER_REPO_DIR. Answering from the clone would report the
//!   wrong HEAD. It returns to relay until push main = cut-over lines the two
//!   repos up.
//! - watchdog_state / get_alerts / cloud_list: in-memory backend state
//!   (crash supervisor, alert history, 60 s probe cache) — stays relayed.
//! - The Windows firewall branches (pc.win_firewall_status, lan_firewall_state):
//!   the shell is not deployed on Windows yet, so those routes relay there
//!   instead of answering with half the picture.
//!
//! Gate parity: /api/auth/status is GATE-EXEMPT in app.py (line 301), so it
//! is answered behind the front-door headers only, never behind the token
//! probe — and it carries booleans only, no hashes, no secrets.

// On the Windows target the firewall/is-active probes and the interface table
// are not ported yet — every route here relays — so those helpers are
// legitimately unused until the .exe ships.
#![cfg_attr(windows, allow(dead_code))]

use crate::config_read::json_response;
use crate::home_logs::home_dir;
use crate::wall;
use axum::extract::{ConnectInfo, Request, State};
use axum::response::Response;
use serde_json::{json, Value};
use std::net::SocketAddr;
use std::path::PathBuf;
use std::time::{Duration, Instant};

use crate::proxy;

// ---- security.env-backed facts -------------------------------------------

/// app.py _phone_state: the token is what security.env says, not what the
/// process env says; 'enabled' additionally requires HOST=0.0.0.0 bound.
pub(crate) fn phone_state() -> (String, bool) {
    let tok = wall::security_env_value("MANAGER_TOKEN");
    let enabled = !tok.is_empty() && wall::security_env_value("HOST") == "0.0.0.0";
    (tok, enabled)
}

/// app.py _phone_pairing_url.
pub(crate) fn phone_pairing_url(tok: &str) -> String {
    match lan_ip() {
        Some(ip) if !tok.is_empty() => format!(
            "http://{}:{}/?token={}",
            ip,
            wall::dashboard_port(),
            tok
        ),
        _ => String::new(),
    }
}

// ---- GET /api/auth/status (gate-exempt; booleans only) --------------------

/// app.py _auth_hash: token_hash from ~/.local/share/llm-manager/auth.json.
fn auth_hash() -> String {
    let text = match home_dir() {
        Some(h) => std::fs::read_to_string(
            h.join(".local/share/llm-manager/auth.json"),
        )
        .ok(),
        None => None,
    };
    match text.and_then(|t| serde_json::from_str::<Value>(&t).ok()) {
        Some(v) => v
            .get("token_hash")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        None => String::new(),
    }
}

/// app.py _chat_pw_hashes — a scrypt hash under dashboard.basic_auth in ANY
/// Hermes config.yaml on this box means the chat account also logs you into
/// the Manager. Only the boolean crosses the wire. app.py parses the YAML;
/// the scanner here follows the exact nesting Settings writes (block-style,
/// 2-space indents) and refuses to match at the wrong depth, so an unrelated
/// key named password_hash deeper or shallower never counts.
fn chat_pw_set() -> bool {
    let home = match home_dir() {
        Some(h) => h,
        None => return false,
    };
    let mut paths = vec![home.join(".hermes/config.yaml")];
    if let Ok(rd) = std::fs::read_dir(home.join(".hermes/profiles")) {
        let mut found: Vec<PathBuf> = rd
            .flatten()
            .map(|e| e.path().join("config.yaml"))
            .filter(|p| p.is_file())
            .collect();
        found.sort();
        paths.extend(found);
    }
    paths
        .iter()
        .any(|p| std::fs::read_to_string(p).map(|t| has_chat_pw(&t)).unwrap_or(false))
}

fn has_chat_pw(text: &str) -> bool {
    let lines: Vec<&str> = text.lines().collect();
    let indent = |l: &str| l.len() - l.trim_start().len();
    let key_at = |l: &str, k: &str| -> bool {
        let t = l.trim();
        t.strip_suffix(':').map(|k2| k2 == k).unwrap_or(false)
            || {
                // 'key:  # comment' form — colon, then only a comment
                match t.split_once(':') {
                    Some((k2, rest)) => k2 == k && rest.trim_start().starts_with('#'),
                    None => false,
                }
            }
    };
    for (i, dash) in lines.iter().enumerate() {
        if indent(dash) != 0 || !key_at(dash, "dashboard") {
            continue;
        }
        // dashboard block: every following line indented > 0 (or blank).
        for j in i + 1..lines.len() {
            let l = lines[j];
            if l.trim().is_empty() {
                continue;
            }
            if indent(l) == 0 {
                break;
            }
            if !key_at(l, "basic_auth") {
                continue;
            }
            let ba_indent = indent(l);
            for m in lines.iter().skip(j + 1) {
                if m.trim().is_empty() {
                    continue;
                }
                if indent(m) <= ba_indent {
                    break;
                }
                let mt = m.trim();
                let rest = match mt.split_once(':') {
                    Some(("password_hash", rest)) => rest,
                    _ => continue,
                };
                let val = rest.trim();
                let val = val
                    .strip_prefix('\'')
                    .and_then(|v| v.strip_suffix('\''))
                    .or_else(|| val.strip_prefix('"').and_then(|v| v.strip_suffix('"')))
                    .unwrap_or(val);
                if val.starts_with("scrypt$") {
                    return true;
                }
            }
        }
    }
    false
}

pub async fn handle_auth_status(req: Request) -> Response {
    let peer = req
        .extensions()
        .get::<ConnectInfo<SocketAddr>>()
        .map(|ci| ci.0)
        .unwrap_or_else(|| SocketAddr::from(([127, 0, 0, 1], 0)));
    let headers = req.headers().clone();
    // The front-door header walls ran on the relayed request too; the TOKEN
    // gate did not (app.py exempts this route), so the probe must not run.
    if let Some(deny) = wall::front_deny(peer, &headers) {
        return deny;
    }
    let env_tok = std::env::var("MANAGER_TOKEN").unwrap_or_default();
    let env_tok = env_tok.trim();
    let src = if !env_tok.is_empty() {
        "env"
    } else if !auth_hash().is_empty() {
        "stored"
    } else {
        "none"
    };
    json_response(json!({
        "success": true,
        "token_set": src != "none",
        "source": src,
        "local": wall::caller_is_local(peer, &headers),
        "dashboard_port": wall::dashboard_port(),
        "chat_pw_set": chat_pw_set(),
        "wall_local_browser": wall::wall_local_browser(),
    }))
}

// ---- GET /api/phone-access ------------------------------------------------

/// app.py _systemd_units_active: any unit family whose backend unit is active.
fn systemd_units_active() -> bool {
    for fam in ["vllm-manager", "llm-manager"] {
        let out = std::process::Command::new("systemctl")
            .args(["--user", "is-active", &format!("{fam}-backend")])
            .output();
        if let Ok(o) = out {
            if String::from_utf8_lossy(&o.stdout).trim() == "active" {
                return true;
            }
        }
    }
    false
}

pub fn phone_access() -> Option<Response> {
    #[cfg(windows)]
    {
        // The Windows branch reads the firewall through pc.* helpers the shell
        // does not have yet — relay until the .exe is deployed there.
        return None;
    }
    #[cfg(not(windows))]
    {
        let (tok, enabled) = phone_state();
        let supported = systemd_units_active();
        let message = if supported {
            String::new()
        } else {
            "Networking needs the service install — AppImage and ad-hoc \
             runs stay loopback-only."
                .to_string()
        };
        let pairing = if enabled { phone_pairing_url(&tok) } else { String::new() };
        Some(json_response(json!({
            "success": true,
            "enabled": enabled,
            "supported": supported,
            "firewall": "ok",
            "token": if enabled { tok } else { String::new() },
            "pairing_url": pairing,
            "wall_local_browser": wall::wall_local_browser(),
            "message": message,
        })))
    }
}

pub async fn handle_phone_access(
    State(pr): State<proxy::Proxy>,
    req: Request,
) -> Response {
    wall::serve_local_gated(phone_access(), pr, req).await
}

// ---- GET /api/network-info ------------------------------------------------

/// One row per IPv4 interface address, shaped like app.py's _iface_v4():
/// (iface, ip, prefix_len, has_broadcast, up). getifaddrs straight, like
/// wall::local_addrs, but keeping the flags _lan_ip() chooses with.
fn iface_v4_rows() -> Vec<(String, String, Option<u8>, bool, bool)> {
    // `mut` is only used by the Unix arm below.
    #[cfg_attr(windows, allow(unused_mut))]
    let mut rows = Vec::new();
    // getifaddrs is a POSIX CRT call; the Windows shell relays this route
    // (D.15), so this arm only has to keep the crate compiling for that
    // target — wall::iface_v4 is the one that grows a Windows answer.
    #[cfg(not(windows))]
    unsafe {
        let mut ifaddrs: *mut libc::ifaddrs = std::ptr::null_mut();
        if libc::getifaddrs(&mut ifaddrs) != 0 {
            return rows;
        }
        let mut p = ifaddrs;
        while !p.is_null() {
            let sa = (*p).ifa_addr;
            if !sa.is_null() && (*sa).sa_family as i32 == libc::AF_INET {
                let name = std::ffi::CStr::from_ptr((*p).ifa_name)
                    .to_string_lossy()
                    .to_string();
                let sin = &*(sa as *const libc::sockaddr_in);
                let ip = u32::from_be(sin.sin_addr.s_addr);
                let ip = std::net::Ipv4Addr::from(ip).to_string();
                let flags = (*p).ifa_flags as u32;
                let up = flags & (libc::IFF_UP as u32) != 0;
                let brd = flags & (libc::IFF_BROADCAST as u32) != 0
                    && !(*p).ifa_ifu.is_null();
                let mut prefix = None;
                let nm = (*p).ifa_netmask;
                if !nm.is_null() && (*nm).sa_family as i32 == libc::AF_INET {
                    let nmsin = &*(nm as *const libc::sockaddr_in);
                    let mask = u32::from_be(nmsin.sin_addr.s_addr);
                    prefix = Some(mask.count_ones() as u8);
                }
                rows.push((name, ip, prefix, brd, up));
            }
            p = (*p).ifa_next;
        }
        libc::freeifaddrs(ifaddrs);
    }
    rows
}

const VPNISH: &[&str] = &[
    "proton", "wg", "quick", "tun", "tap", "docker", "br-", "veth", "virbr", "br0", "br1", "br2",
    "br3", "br4", "br5", "br6", "br7", "br8", "br9", "lxd", "incus", "tailscale", "ts", "zt",
    "vmnet", "vbox", "lo", "kube",
];

fn vpnish(iface: &str) -> bool {
    let l = iface.to_lowercase();
    VPNISH.iter().any(|p| l.starts_with(p))
}

fn rfc1918(ip: &str) -> bool {
    let o: Vec<u32> = ip.split('.').filter_map(|s| s.parse().ok()).collect();
    if o.len() != 4 {
        return false;
    }
    o[0] == 10
        || (o[0] == 172 && (16..=31).contains(&o[1]))
        || (o[0] == 192 && o[1] == 168)
}

/// app.py _lan_ip: prefer an up, broadcast-capable RFC1918 address on a real
/// LAN interface; VPN tunnels and bridges are unreachable from a phone.
pub(crate) fn lan_ip() -> Option<String> {
    let mut best: Option<String> = None;
    for (iface, ip, _pfx, brd, up) in iface_v4_rows() {
        if vpnish(&iface) {
            continue;
        }
        if rfc1918(&ip) {
            if brd && up {
                return Some(ip);
            }
            if best.is_none() {
                best = Some(ip);
            }
        }
    }
    if let Some(ip) = best {
        return Some(ip);
    }
    // last resort: default-route trick (app.py's connect('10.255.255.255',1))
    let s = std::net::UdpSocket::bind("0.0.0.0:0").ok()?;
    s.connect(("10.255.255.255", 1)).ok()?;
    let ip = s.local_addr().ok()?.ip().to_string();
    if ip.starts_with("169.254.") {
        None
    } else {
        Some(ip)
    }
}

/// app.py _lan_subnet: CIDR of the chosen interface, /24 assumed.
fn lan_subnet() -> String {
    let ip = match lan_ip() {
        Some(ip) => ip,
        None => return String::new(),
    };
    let mut prefix: u8 = 24;
    for (_iface, addr, pfx, _brd, _up) in iface_v4_rows() {
        if addr == ip {
            if let Some(p) = pfx {
                prefix = p;
            }
            break;
        }
    }
    let octets: Vec<&str> = ip.split('.').collect();
    if octets.len() != 4 {
        return String::new();
    }
    if prefix <= 24 {
        format!("{}.{}.{}.0/24", octets[0], octets[1], octets[2])
    } else {
        format!("{}/{}", ip, prefix)
    }
}

/// app.py _firewall_info (Linux branches), cached 60 s exactly like _FW_TS.
fn firewall_info(api_port: u16) -> Value {
    static CACHE: std::sync::OnceLock<
        std::sync::Mutex<(Instant, Value)>,
    > = std::sync::OnceLock::new();
    let cell = CACHE.get_or_init(|| {
        std::sync::Mutex::new((Instant::now() - Duration::from_secs(120), Value::Null))
    });
    let mut g = cell.lock().unwrap();
    if g.0.elapsed() <= Duration::from_secs(60) {
        return g.1.clone();
    }
    g.0 = Instant::now();
    g.1 = firewall_info_uncached(api_port);
    g.1.clone()
}

fn which(cmd: &str) -> bool {
    std::process::Command::new(cmd)
        .arg("--version")
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .status()
        .is_ok()
}

fn firewall_info_uncached(api_port: u16) -> Value {
    // ports: UI, API/peers, Hermes webapp (app.py).
    let ports = [wall::dashboard_port(), api_port, 9120];
    let subnet = lan_subnet();
    let src = if subnet.is_empty() {
        String::new()
    } else {
        format!(" from {subnet}")
    };
    let (kind, status, commands): (String, String, Vec<String>) = if which("ufw") {
        // ufw.conf first (root-readable on this box), 'ufw status' fallback.
        let conf = std::fs::read_to_string("/etc/ufw/ufw.conf");
        let enabled: Option<bool> = match conf {
            Ok(t) => Some(t.contains("ENABLED=yes")),
            Err(_) => match std::process::Command::new("ufw")
                .arg("status")
                .output()
            {
                Ok(o) => {
                    let out = format!(
                        "{}{}",
                        String::from_utf8_lossy(&o.stdout),
                        String::from_utf8_lossy(&o.stderr)
                    );
                    Some(out.contains("Status: active"))
                }
                Err(_) => None,
            },
        };
        let status = match enabled {
            Some(true) => "on",
            Some(false) => "off",
            None => "unknown",
        };
        let mut commands = Vec::new();
        if enabled != Some(false) {
            for p in ports {
                commands.push(format!(
                    "sudo ufw allow proto tcp{src} to any port {p} comment \"LLM-Manager\""
                ));
            }
            commands.push(format!(
                "sudo ufw allow proto udp{src} to any port 5353 comment \"LLM-Manager peers\""
            ));
        }
        ("ufw".into(), status.into(), commands)
    } else if which("firewall-cmd") {
        let running: Option<bool> = match std::process::Command::new("firewall-cmd")
            .arg("--state")
            .output()
        {
            Ok(o) => Some(String::from_utf8_lossy(&o.stdout).trim() == "running"),
            Err(_) => None,
        };
        let status = match running {
            Some(true) => "on",
            Some(false) => "off",
            None => "unknown",
        };
        let mut commands = Vec::new();
        if running != Some(false) {
            let src_opt = if subnet.is_empty() {
                String::new()
            } else {
                format!(" source address=\"{subnet}\"")
            };
            for p in ports {
                commands.push(format!(
                    "sudo firewall-cmd --permanent --add-rich-rule='rule family=ipv4{src_opt} port port={p} protocol=tcp'"
                ));
            }
            commands.push(format!(
                "sudo firewall-cmd --permanent --add-rich-rule='rule family=ipv4{src_opt} port port=5353 protocol=udp'"
            ));
            commands.push("sudo firewall-cmd --reload".into());
        }
        ("firewalld".into(), status.into(), commands)
    } else {
        ("none".into(), "off".into(), Vec::new())
    };
    json!({ "kind": kind, "status": status, "subnet": subnet, "commands": commands })
}

pub fn network_info() -> Option<Response> {
    #[cfg(windows)]
    {
        return None; // pc.* firewall picture lives in Python until Win deploy
    }
    #[cfg(not(windows))]
    {
        let (tok, enabled) = phone_state();
        let api_port = std::env::var("PORT")
            .ok()
            .and_then(|s| s.trim().parse::<u16>().ok())
            .unwrap_or(9000);
        let pairing = if enabled { phone_pairing_url(&tok) } else { String::new() };
        Some(json_response(json!({
            "success": true,
            "enabled": enabled,
            "token": if enabled { tok.clone() } else { String::new() },
            "pairing_url": pairing,
            "lan_ip": lan_ip().unwrap_or_default(),
            "ports": [
                { "port": wall::dashboard_port(), "what": "dashboard" },
                { "port": api_port, "what": "API + Manager peers" },
                { "port": 9120, "what": "Hermes Web UI chat" },
            ],
            "firewall": firewall_info(api_port),
        })))
    }
}

pub async fn handle_network_info(
    State(pr): State<proxy::Proxy>,
    req: Request,
) -> Response {
    wall::serve_local_gated(network_info(), pr, req).await
}

// ---- tests ----------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    fn pw_yaml(text: &str) -> bool {
        has_chat_pw(text)
    }

    #[test]
    fn chat_pw_scanner_matches_real_shapes() {
        // block form as Settings writes it, quoted and not.
        assert!(pw_yaml("dashboard:\n  basic_auth:\n    username: j\n    password_hash: scrypt$16$8$1$x$y\n"));
        assert!(pw_yaml("dashboard:\n  basic_auth:\n    password_hash: 'scrypt$1$x$y'\n"));
        // no basic_auth / wrong depth / not-scrypt -> no
        assert!(!pw_yaml("dashboard:\n  theme: dark\n"));
        assert!(!pw_yaml("other:\n  password_hash: scrypt$1$x$y\n"));
        assert!(!pw_yaml("dashboard:\n  basic_auth:\n    password_hash: bcrypt$1$x\n"));
        // a top-level key after the block ends must not be swallowed
        assert!(!pw_yaml("dashboard:\n  basic_auth:\n    username: j\nprofiles:\n  x: 1\npassword_hash: scrypt$1$a$b\n"));
        // nested under dashboard but NOT under basic_auth
        assert!(!pw_yaml("dashboard:\n  extra:\n    password_hash: scrypt$1$a$b\n"));
    }

    #[test]
    fn vpnish_rejects_tunnels_keeps_lan() {
        for i in ["proton0", "wg0", "tailscale0", "docker0", "br-7c9c0c667d48", "lo", "zt1"] {
            assert!(vpnish(i), "{i}");
        }
        for i in ["wlp34s0", "enp1s0", "br0x"] {
            // 'br0x': br0 prefix matches (br[0-9] family) — matches Python's
            // regex; plain LAN names must not.
            if i != "br0x" {
                assert!(!vpnish(i), "{i}");
            }
        }
    }

    #[test]
    fn rfc1918_ranges() {
        assert!(rfc1918("10.0.44.3"));
        assert!(rfc1918("172.16.0.1"));
        assert!(rfc1918("172.31.255.255"));
        assert!(!rfc1918("172.15.0.1"));
        assert!(!rfc1918("172.32.0.1"));
        assert!(rfc1918("192.168.4.9"));
        assert!(!rfc1918("8.8.8.8"));
    }

    #[test]
    fn iface_rows_are_sane() {
        if cfg!(windows) {
            // getifaddrs is POSIX: iface_v4_rows() compiles to an empty vec on
            // the Windows target and network_info()/phone_access() return None
            // so the routes relay to the backend (D.15). Pinned so a future
            // Windows implementation has to change this on purpose.
            assert!(iface_v4_rows().is_empty());
            assert!(network_info().is_none());
            assert!(phone_access().is_none());
            return;
        }
        // this box has at least loopback
        let rows = iface_v4_rows();
        assert!(rows.iter().any(|(n, ip, _, _, _)| n == "lo" && ip == "127.0.0.1"), "{rows:?}");
    }
}
