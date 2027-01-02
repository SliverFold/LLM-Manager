//! The alert bell: app.py's `_send_alert` (app.py:8538), its loopback route
//! `raise_alert_from_shell` (app.py:8880) and the read side `get_alerts`
//! (app.py:8868).
//!
//! Ownership is gated on `MANAGER_ALERTS_OWNER=shell`, and BOTH halves move
//! together. Today's Flask backend holds the one history the UI dialog reads,
//! so a shell that answered only the raise route would write into a history
//! nobody reads while the dialog kept showing the backend's — two half-histories
//! and half the bells invisible. Registering the read side under the same flag
//! is what keeps it one store.
//!
//! This is the piece every other write path rings: the watchdog, the launcher's
//! stop-harness and routes-changed bells, the Cloud card, the gateway sync. As
//! long as Flask is the backend they ring it over loopback HTTP; once the
//! backend IS the shell, this handler has to exist or every bell lands in the
//! generic relay and nobody is ever told anything.
//!
//! Two things are load-bearing and easy to lose:
//!   * ONE history with ONE cooldown clock. The 60 s per-tag cooldown is what
//!     keeps a flapping service from spamming a phone; keeping the history even
//!     when no webhook is configured is what lets the UI dialog show what
//!     happened. Splitting either per process gives duplicate alerts and an
//!     empty dialog.
//!   * A webhook URL IS a credential, and the host must be matched exactly:
//!     `hooks.slack.com.evil.test` has to be treated as a plain hook, not as
//!     Slack, or an attacker-registered host receives the payload.

use std::collections::{HashMap, VecDeque};
use std::sync::{Mutex, OnceLock};
use std::time::Duration;

use axum::extract::{ConnectInfo, Request, State};
use axum::http::StatusCode;
use axum::response::Response;
use serde_json::{json, Map, Value};
use std::net::SocketAddr;

use crate::alerts_write::alerts_cfg;
use crate::config_read;
use crate::config_write;
use crate::proxy;
use crate::wall;

/// `MANAGER_ALERTS_OWNER=shell`: the shell owns the alert store (raise, read,
/// and the clear_history branch of the save). Unset = relay untouched.
pub fn activated() -> bool {
    matches!(std::env::var("MANAGER_ALERTS_OWNER").ok().as_deref(), Some(v) if v == "shell")
}

/// `ALERT_MAX_AGE_S = 7 * 86400` (app.py:8485).
const ALERT_MAX_AGE_S: f64 = 7.0 * 86400.0;

/// app.py's 60 s per-tag cooldown.
const COOLDOWN_SECS: f64 = 60.0;
/// `deque(maxlen=30)` in app.py:8484.
const HISTORY_MAX: usize = 30;
/// urllib.request.urlopen(req, timeout=8).
const WEBHOOK_TIMEOUT_SECS: u64 = 8;

fn cooldown() -> &'static Mutex<HashMap<String, f64>> {
    static S: OnceLock<Mutex<HashMap<String, f64>>> = OnceLock::new();
    S.get_or_init(Default::default)
}

fn history() -> &'static Mutex<VecDeque<Value>> {
    static S: OnceLock<Mutex<VecDeque<Value>>> = OnceLock::new();
    S.get_or_init(Default::default)
}

fn now_epoch() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// `_send_alert`'s first half: the cooldown gate and the history append, both
/// under the one lock app.py holds (`WATCHDOG_LOCK`). `None` = inside the
/// cooldown, so nothing was recorded and nothing will fire.
fn record(tag: &str, title: &str, body: &str, now: f64) -> Option<()> {
    let mut cd = cooldown().lock().unwrap();
    if now - cd.get(tag).copied().unwrap_or(0.0) < COOLDOWN_SECS {
        return None;
    }
    cd.insert(tag.to_string(), now);
    let mut h = history().lock().unwrap();
    if h.len() >= HISTORY_MAX {
        h.pop_back();
    }
    h.push_front(json!({"ts": now as i64, "title": title, "body": body}));
    Some(())
}

/// `get_alerts`' age-out: appendleft keeps newest first, so the oldest sit at
/// the right end — drop them until the tail is recent enough. Same lock.
fn pruned_history(now: f64) -> Vec<Value> {
    let cutoff = now - ALERT_MAX_AGE_S;
    let mut h = history().lock().unwrap();
    while let Some(last) = h.back() {
        let ts = last.get("ts").and_then(|v| v.as_f64()).unwrap_or(0.0);
        if ts >= cutoff {
            break;
        }
        h.pop_back();
    }
    h.iter().cloned().collect()
}

/// `clear_history` in `set_alerts` (app.py:8955-8957): the clock AND the
/// history go together, or the next alert would be swallowed by a cooldown
/// nobody can see.
pub fn clear_all() {
    cooldown().lock().unwrap().clear();
    history().lock().unwrap().clear();
}

/// What the UI dialog reads (`list(ALERT_HISTORY)`, newest first).
pub fn recent() -> Vec<Value> {
    history().lock().unwrap().iter().cloned().collect()
}

/// Which payload a hook gets, decided by an EXACT host match (never a substring:
/// `hooks.slack.com.evil.test` must fall through to the plain-text branch).
/// `(payload, content_type)`, app.py:8554-8563.
fn webhook_payload(url: &str, text: &str) -> (String, &'static str) {
    let (host, path) = match reqwest::Url::parse(url) {
        Ok(u) => (
            u.host_str().unwrap_or("").to_lowercase(),
            u.path().to_string(),
        ),
        // urlsplit on a URL Python cannot split either leaves hostname '' ->
        // the plain-text branch.
        Err(_) => (String::new(), String::new()),
    };
    let host = host.as_str();
    if host == "hooks.slack.com" || host.ends_with(".hooks.slack.com") {
        return (json!({"text": text}).to_string(), "application/json");
    }
    if (host == "discord.com" || host.ends_with(".discord.com"))
        && path.starts_with("/api/webhooks")
    {
        return (json!({"content": text}).to_string(), "application/json");
    }
    // ntfy topics and most DIY hooks take a plain-text POST body.
    (text.to_string(), "text/plain")
}

/// `_send_alert`. Returns whether a webhook actually fired (app.py returns the
/// same bool; the route reports it as `sent`). Cooldown hits return false
/// WITHOUT touching the network, and a disabled/URL-less config records the
/// alert in history but never sends.
pub async fn send_alert(tag: &str, title: &str, body: &str) -> bool {
    let now = now_epoch();
    if record(tag, title, body, now).is_none() {
        return false;
    }
    let cfg = match config_read::paths().config_dir.as_ref() {
        Some(dir) => alerts_cfg(&dir.join("alerts.json")).unwrap_or_default(),
        // No config tree of our own: read as {} exactly like a missing file,
        // which is disabled.
        None => Map::new(),
    };
    if !cfg.get("enabled").and_then(|v| v.as_bool()).unwrap_or(false) {
        return false;
    }
    let url = cfg
        .get("webhook_url")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    if url.is_empty() {
        return false;
    }
    let text = format!("LLM-Manager: {title} — {body}");
    let (payload, ctype) = webhook_payload(&url, &text);
    let client = match reqwest::Client::builder()
        .timeout(Duration::from_secs(WEBHOOK_TIMEOUT_SECS))
        .build()
    {
        Ok(c) => c,
        Err(_) => return false,
    };
    match client
        .post(&url)
        .header(reqwest::header::CONTENT_TYPE, ctype)
        .body(payload)
        .send()
        .await
    {
        Ok(_) => true,
        Err(e) => {
            // The URL carries the token (Slack and ntfy both), so a failure
            // that quotes it must not leak it into the log.
            let masked = format!("{}…", &url.chars().take(4).collect::<String>());
            eprintln!("alert webhook failed: {}", e.to_string().replace(&url, &masked));
            false
        }
    }
}

fn deny(status: StatusCode, message: &str) -> Response {
    config_read::json_status(status, json!({"success": false, "message": message}))
}

/// `POST /api/alerts/raise` — the shell's watchdog and every internal bell.
/// Loopback-only: a remote caller must not get a free alert. app.py compares
/// `request.remote_addr` against 127.0.0.1/::1; behind the Node front the socket
/// peer is always loopback, so the front's remote stamp has to be honoured too,
/// which is exactly what `caller_is_local` adds.
pub async fn handle_raise(State(proxy): State<proxy::Proxy>,     ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
req: Request) -> Response {
    // Answering this from the shell skips Flask's before_request, so the
    // wall has to run here: relayed traffic used to pass it on the way in.
    let headers = req.headers().clone();
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    if !activated() {
        return config_write::relay_untouched(proxy, req).await;
    }
    let peer = req
        .extensions()
        .get::<ConnectInfo<SocketAddr>>()
        .map(|ci| ci.0)
        .unwrap_or(([0, 0, 0, 0], 0).into());
    if !peer.ip().is_loopback() || !wall::caller_is_local(peer, req.headers()) {
        return deny(StatusCode::FORBIDDEN, "loopback only");
    }
    let bytes = match axum::body::to_bytes(req.into_body(), 64 * 1024).await {
        Ok(b) => b,
        Err(_) => return deny(StatusCode::BAD_REQUEST, "body too large"),
    };
    let data: Value = serde_json::from_slice(&bytes).unwrap_or_else(|_| json!({}));
    // str(data.get('tag') or 'shell')[:64] -- the DEFAULT applies to '', 0 and
    // null alike, and the cut is by characters.
    let tag = py_or_default(&data, "tag", "shell");
    let title = py_or_default(&data, "title", "Manager alert");
    let body = py_or_default(&data, "body", "");
    let sent = send_alert(&tag, &title, &body).await;
    config_read::json_response(json!({"success": true, "sent": sent}))
}

/// `GET /api/alerts` — the alert dialog's whole payload: the normalized config
/// plus the age-pruned history. Only answers once the shell owns the store.
pub async fn handle_get(State(proxy): State<proxy::Proxy>,     ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
req: Request) -> Response {
    // Answering this from the shell skips Flask's before_request, so the
    // wall has to run here: relayed traffic used to pass it on the way in.
    let headers = req.headers().clone();
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    let dir = config_read::paths().config_dir.clone();
    if !activated() {
        return config_write::relay_untouched(proxy, req).await;
    }
    let path = match dir {
        Some(d) => d.join("alerts.json"),
        None => std::path::PathBuf::from("alerts.json"),
    };
    // _alerts_cfg's crash branches answer with the same error handler as the
    // save side: a file that parses to a non-dict, or a disk_min_gb that cannot
    // become a float.
    let cfg = match alerts_cfg(&path) {
        Ok(c) => c,
        Err(kind) => {
            return config_read::json_status(
                StatusCode::INTERNAL_SERVER_ERROR,
                json!({"success": false, "error": kind}),
            )
        }
    };
    config_read::json_response(json!({
        "success": true,
        "config": Value::Object(cfg),
        "history": pruned_history(now_epoch()),
    }))
}

/// `str(x.get(key) or fallback)[:N]` for the raise route's three fields.
fn py_or_default(data: &Value, key: &str, fallback: &str) -> String {
    let limit = match key {
        "tag" => 64,
        "title" => 200,
        _ => 1000,
    };
    let raw = match data.get(key) {
        Some(v) => crate::service_cfg::py_truth(v).then(|| value_to_str(v)).unwrap_or_else(|| fallback.to_string()),
        None => fallback.to_string(),
    };
    raw.chars().take(limit).collect()
}

/// Python's `str(v)` for the scalars JSON can hand back.
fn value_to_str(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Bool(b) => (if *b { "True" } else { "False" }).to_string(),
        Value::Number(n) => n.to_string(),
        Value::Null => "None".to_string(),
        other => other.to_string(),
    }
}


#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn one_tag_cannot_fire_twice_inside_the_cooldown() {
        // A flapping service must not be able to spam a phone: the second hit
        // is suppressed AND left out of history, which is what app.py's single
        // locked block guarantees.
        let t0 = 1_800_000_000.0;
        assert!(record("gpu-hot", "GPU is hot", "92 C", t0).is_some());
        assert!(record("gpu-hot", "GPU is hot", "93 C", t0 + 59.0).is_none());
        assert!(record("gpu-hot", "GPU is hot", "91 C", t0 + 61.0).is_some());
        // A different tag has its own clock.
        assert!(record("disk", "Disk low", "4 GB", t0 + 61.0).is_some());
    }

    #[test]
    fn history_holds_the_last_thirty_newest_first() {
        let t0 = 1_900_000_000.0;
        for i in 0..(HISTORY_MAX + 5) {
            assert!(record(&format!("cap-{i}"), "t", "b", t0 + i as f64 * 61.0).is_some());
        }
        let h = recent();
        assert_eq!(h.len(), HISTORY_MAX);
        assert_eq!(h[0]["title"], json!("t"));
        assert_eq!(
            h[0]["ts"].as_i64().unwrap(),
            (t0 + (HISTORY_MAX + 4) as f64 * 61.0) as i64,
            "newest first"
        );
    }

    #[test]
    fn only_real_slack_and_discord_hosts_get_a_json_payload() {
        let text = "LLM-Manager: x — y";
        let (p, c) = webhook_payload("https://hooks.slack.com/services/T00/B00/xyz", text);
        let v = serde_json::from_str::<Value>(&p).unwrap();
        assert_eq!((c, &v["text"]), ("application/json", &json!(text)));
        let (p, c) = webhook_payload("https://discord.com/api/webhooks/123/token", text);
        let v = serde_json::from_str::<Value>(&p).unwrap();
        assert_eq!((c, &v["content"]), ("application/json", &json!(text)));
        // The host an attacker controls only LOOKS like Slack under a
        // substring test; it must be treated as a plain hook.
        let (p, c) = webhook_payload("https://hooks.slack.com.evil.test/hook", text);
        assert_eq!((c, p.as_str()), ("text/plain", text));
        let (p, c) = webhook_payload("https://ntfy.sh/mytopic", text);
        assert_eq!((c, p.as_str()), ("text/plain", text));
        // A Discord URL that is not a webhook endpoint takes the plain branch.
        let (_, c) = webhook_payload("https://discord.com/api/other", text);
        assert_eq!(c, "text/plain");
    }

    #[test]
    fn the_three_fields_default_and_cut_like_python() {
        let d = json!({"tag": "", "title": 0, "body": null});
        assert_eq!(py_or_default(&d, "tag", "shell"), "shell");
        assert_eq!(py_or_default(&d, "title", "Manager alert"), "Manager alert");
        assert_eq!(py_or_default(&d, "body", ""), "");
        let d = json!({"tag": true, "title": 12.5});
        assert_eq!(py_or_default(&d, "tag", "shell"), "True");
        assert_eq!(py_or_default(&d, "title", "x"), "12.5");
        // 64 CHARACTERS, not bytes: a CJK tag is cut at the same count.
        let d = json!({"tag": "词".repeat(100)});
        assert_eq!(py_or_default(&d, "tag", "shell").chars().count(), 64);
        assert_eq!(py_or_default(&d, "tag", "shell").len(), 64 * 3);
    }
}
