//! Phase D.10 — the last good answer, kept for when the backend dies.
//!
//! D.6/D.8/D.9 taught the shell to answer a route **itself** from the machine
//! (`/proc`, `/sys`, `/dev`, `services.json`) when nothing is listening on the
//! backend's port. `/api/models` is different in kind: its payload is mostly
//! **Python's own data**. On this host, 42 of the 96 entries come from Strata's
//! catalog table (`loaders/strata.py:get_catalog`) and 4 more from the `lms ls`
//! CLI — a shell that reimplemented those would be a second copy of a list that
//! has to stay in sync with the first, which is the trap `docs/replacement-map.md`
//! warns about. So the shell does not invent that payload; it **remembers** it.
//! The dashboard polls these routes every couple of seconds while the backend
//! is healthy, so the shell has already seen the real bytes, thousands of times
//! a day. When the port dies the honest answer is "this is what the backend
//! itself said N seconds ago" — not a guess, and not a 502 that blanks the card.
//!
//! The rules that keep that honest:
//!
//! * Only routes on [ALLOWLIST] are snapshotted, and only when the backend
//!   actually answered 200 with a JSON body under 2 MiB. Nothing is synthesized:
//!   a snapshot is a fact the Python backend asserted, tee'd off the live relay
//!   in `proxy::forward_or_async`.
//! * A snapshot is replayed on the same trigger as every other fallback:
//!   **connect error** to the backend port. A backend that answers 500, hangs
//!   or returns garbage stays visible as broken — a timeout or a reset mid-body
//!   never buys a replay.
//! * Every replay says so. `X-Manager-Stale: <seconds>` and
//!   `X-Manager-Stale-At: <iso>` always; when the payload is a JSON **object**
//!   also `"stale": true` + `"stale_age_s"` inside it. `/api/models` is
//!   `jsonify(models)` — a top-level **array** (app.py:14532) — where no key
//!   can be added without changing the shape the frontend parses, so there the
//!   headers are the only marker.
//! * [MAX_AGE_SECS]: 30 minutes, after which the snapshot is dropped rather
//!   than replayed. A model list from an hour ago invites a 90 GB download
//!   decision on data nobody has looked at; a 502 is kinder.
//! * The live relay's bytes are never rewritten — only a replay gains the
//!   marker keys.

use axum::body::Body;
use axum::extract::{ConnectInfo, Request, State};
use axum::http::{header, HeaderName, HeaderValue, Response, StatusCode};
use std::collections::HashMap;
use std::net::SocketAddr;
use std::sync::{Mutex, OnceLock};
use std::time::{SystemTime, UNIX_EPOCH};

use crate::proxy::Proxy;

/// Routes whose last good backend answer the shell keeps. Each is a read-only
/// GET shown as a card or picker whose content the shell cannot honestly
/// rebuild from the machine alone.
pub const ALLOWLIST: &[&str] = &[
    "/api/models", // model picker (Strata catalog + loader CLIs + disk scan)
    "/api/totals", // token/energy ledger (in-process counters + power ledger)
    "/api/loaders", // loader install/detect report (app.py:14416)
];

/// A snapshot older than this is dropped rather than replayed.
pub const MAX_AGE_SECS: i64 = 30 * 60;

/// The body cap: these routes are kilobytes, never the multi-megabyte log
/// tails, and a runaway backend must not grow the shell's memory.
pub const MAX_SNAPSHOT_BYTES: usize = 2 * 1024 * 1024;

pub const X_MANAGER_STALE: &str = "x-manager-stale";
pub const X_MANAGER_STALE_AT: &str = "x-manager-stale-at";

pub fn allowlisted(path: &str) -> bool {
    ALLOWLIST.contains(&path)
}

struct Snapshot {
    body: Vec<u8>,
    content_type: String,
    at_unix: i64,
}

fn store() -> &'static Mutex<HashMap<String, Snapshot>> {
    static S: OnceLock<Mutex<HashMap<String, Snapshot>>> = OnceLock::new();
    S.get_or_init(|| Mutex::new(HashMap::new()))
}

fn now_unix() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

/// Remember what the backend just said. Called from the relay path after a
/// 200/JSON answer on an allowlisted GET.
pub fn remember(path: &str, status: u16, content_type: &str, body: &[u8]) {
    if !allowlisted(path)
        || status != 200
        || body.len() > MAX_SNAPSHOT_BYTES
        || !content_type.starts_with("application/json")
    {
        return;
    }
    let mut guard = match store().lock() {
        Ok(g) => g,
        Err(p) => p.into_inner(),
    };
    guard.insert(
        path.to_string(),
        Snapshot {
            body: body.to_vec(),
            content_type: content_type.to_string(),
            at_unix: now_unix(),
        },
    );
}

/// Age in seconds of the snapshot for `path` (None if there is none).
pub fn age_secs(path: &str) -> Option<i64> {
    let guard = store().lock().ok()?;
    let snap = guard.get(path)?;
    Some(now_unix() - snap.at_unix)
}

/// Drop a route's snapshot (used by tests; also the hook for a future
/// "backend recovered, forget the old answer" rule).
pub fn forget(path: &str) {
    if let Ok(mut guard) = store().lock() {
        guard.remove(path);
    }
}

/// The payload a replay would serve: (body, content-type, age). Body already
/// carries the in-body marker when the payload is a JSON object. None when
/// there is nothing to replay, or nothing fresh enough.
fn replay_parts(path: &str) -> Option<(Vec<u8>, String, i64)> {
    let (body, content_type, at_unix) = {
        let guard = store().lock().ok()?;
        let snap = guard.get(path)?;
        (snap.body.clone(), snap.content_type.clone(), snap.at_unix)
    };
    let age = now_unix() - at_unix;
    if !(0..=MAX_AGE_SECS).contains(&age) {
        return None;
    }
    let served = match serde_json::from_slice::<serde_json::Value>(&body) {
        // An object can carry the marker inside. An array cannot without
        // changing the shape the frontend parses, so it passes through as-is.
        Ok(serde_json::Value::Object(mut map)) => {
            map.insert("stale".into(), serde_json::Value::Bool(true));
            map.insert("stale_age_s".into(), serde_json::Value::from(age));
            serde_json::to_vec(&map).unwrap_or(body)
        }
        _ => body,
    };
    Some((served, content_type, age))
}

/// Build the replay response, or None when the caller should return its
/// normal 502.
pub fn replay(path: &str) -> Option<Response<Body>> {
    let (served, content_type, age) = replay_parts(path)?;
    let mut resp = Response::new(Body::from(served));
    *resp.status_mut() = StatusCode::OK;
    resp.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_str(&content_type)
            .unwrap_or_else(|_| HeaderValue::from_static("application/json")),
    );
    resp.headers_mut().insert(
        HeaderName::from_static(X_MANAGER_STALE),
        HeaderValue::from_str(&age.to_string()).ok()?,
    );
    resp.headers_mut().insert(
        HeaderName::from_static(X_MANAGER_STALE_AT),
        HeaderValue::from_str(&iso_utc(now_unix() - age)).ok()?,
    );
    Some(resp)
}

/// Route handler for the allowlisted GETs: relay normally, and when nothing
/// is listening on the backend port at all, replay the last real answer.
pub async fn handle_relay_or_stale(
    State(proxy): State<Proxy>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    req: Request,
) -> Response<Body> {
    let path = req.uri().path().to_string();
    // Phase D.13: front door parity — see gpu_state.rs. A replayed model
    // list is still model data: remote callers pay the wall even while the
    // backend is down.
    let headers = req.headers().clone();
    if let Some(deny) = crate::wall::front_deny(peer, &headers) {
        return deny;
    }
    proxy
        .forward_or_async(req, peer, move |e| async move {
            // Same gate as D.6/D.8/D.9: only "nothing listening". Anything the
            // backend managed to break with stays reported as broken.
            if !e.is_connect() {
                return None;
            }
            if let Some(deny) = crate::wall::deny_when_backend_down(peer, &headers) {
                return Some(deny);
            }
            match replay(&path) {
                Some(resp) => {
                    tracing::info!(
                        path = %path,
                        "backend unreachable: replaying the last real answer for {path}"
                    );
                    Some(resp)
                }
                None => {
                    tracing::info!(path = %path, "backend unreachable and no snapshot to replay");
                    None
                }
            }
        })
        .await
}

/// `2026-12-26T18:39:01Z` — the shape the app's JSON timestamps use, from a
/// UTC epoch second, so one header costs no date crate (days-from-civil,
/// Howard Hinnant's algorithm).
fn iso_utc(secs: i64) -> String {
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = if m <= 2 { y + 1 } else { y };
    format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}Z",
        y,
        m,
        d,
        rem / 3600,
        (rem % 3600) / 60,
        rem % 60
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The store is one process-wide map on purpose (that is the whole point:
    /// the relay tee and the fallback handler share it), so these tests take a
    /// turn instead of racing each other for the same route key.
    fn turn() -> std::sync::MutexGuard<'static, ()> {
        static L: std::sync::Mutex<()> = std::sync::Mutex::new(());
        L.lock().unwrap_or_else(|p| p.into_inner())
    }

    fn headers_of(path: &str) -> Vec<(String, String)> {
        replay(path)
            .expect("replay")
            .headers()
            .iter()
            .map(|(k, v)| (k.as_str().to_string(), v.to_str().unwrap().to_string()))
            .collect()
    }

    fn header_map(path: &str) -> HashMap<String, String> {
        headers_of(path).into_iter().collect()
    }

    #[test]
    fn an_array_payload_replays_byte_for_byte_and_marks_headers_only() {
        let _turn = turn();
        // /api/models is jsonify([...]): adding a key would change the shape
        // the frontend parses, so the marker has to live in the headers.
        forget("/api/models");
        let body = br#"[{"name":"a.gguf","size_gb":42.0}]"#;
        remember("/api/models", 200, "application/json", body);
        let (served, ctype, age) = replay_parts("/api/models").unwrap();
        assert_eq!(served, body.to_vec(), "array payload must not be touched");
        assert_eq!(ctype, "application/json");
        assert_eq!(age, 0);
        let h = header_map("/api/models");
        assert_eq!(h.get(X_MANAGER_STALE).map(String::as_str), Some("0"));
        assert!(h
            .get(X_MANAGER_STALE_AT)
            .map(|v| v.len() == 20 && v.ends_with('Z'))
            .unwrap_or(false));
        assert_eq!(h.get("content-type").map(String::as_str), Some("application/json"));
    }

    #[test]
    fn an_object_payload_carries_the_marker_inside_too() {
        let _turn = turn();
        forget("/api/totals");
        remember("/api/totals", 200, "application/json", br#"{"total_tokens":123}"#);
        let (served, _, _) = replay_parts("/api/totals").unwrap();
        let v: serde_json::Value = serde_json::from_slice(&served).unwrap();
        assert_eq!(v["total_tokens"], 123);
        assert_eq!(v["stale"], true);
        assert_eq!(v["stale_age_s"], 0);
    }

    #[test]
    fn only_200_json_on_the_allowlist_is_kept() {
        let _turn = turn();
        forget("/api/loaders");
        remember("/api/loaders", 500, "application/json", b"{\"error\":\"boom\"}");
        assert!(replay("/api/loaders").is_none(), "a 500 is never a fact");
        remember("/api/loaders", 200, "text/html", b"<html>nope</html>");
        assert!(replay("/api/loaders").is_none(), "non-JSON is never a fact");
        remember("/api/logs", 200, "application/json", b"{}");
        assert!(!allowlisted("/api/logs"));
        assert!(replay("/api/logs").is_none(), "off-allowlist is never kept");
    }

    #[test]
    fn an_oversized_body_is_not_snapshotpped() {
        let _turn = turn();
        forget("/api/models");
        let big = vec![b' '; MAX_SNAPSHOT_BYTES + 1];
        remember("/api/models", 200, "application/json", &big);
        assert!(replay("/api/models").is_none());
    }

    #[test]
    fn an_over_old_snapshot_is_dropped_not_replayed() {
        let _turn = turn();
        forget("/api/models");
        {
            let mut guard = store().lock().unwrap();
            guard.insert(
                "/api/models".into(),
                Snapshot {
                    body: b"[1]".to_vec(),
                    content_type: "application/json".into(),
                    at_unix: now_unix() - (MAX_AGE_SECS + 5),
                },
            );
        }
        assert!(replay("/api/models").is_none());
        assert!(age_secs("/api/models").unwrap() > MAX_AGE_SECS);
    }

    #[test]
    fn iso_utc_matches_the_civil_calendar() {
        // Cross-checked against Python's datetime (same four values).
        assert_eq!(iso_utc(0), "1970-01-01T00:00:00Z");
        assert_eq!(iso_utc(1_798_310_341), "2026-12-26T18:39:01Z");
        assert_eq!(iso_utc(1_709_208_000), "2024-02-29T12:00:00Z");
        assert_eq!(iso_utc(-1), "1969-12-31T23:59:59Z");
    }
}
