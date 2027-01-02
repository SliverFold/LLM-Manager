//! E.6 — `POST /api/alerts` (app.py:14046 `set_alerts`), the alert card's save.
//!
//! The config half of the route is a plain file write — four keys in
//! `CONFIG_DIR/alerts.json` (json.dumps indent=2 + trailing newline, chmod
//! 600) — and the shell answers it outright. The two side-effect flags do
//! not belong to the shell at all:
//!
//! * `test: true` pushes a test ping through the webhook AND appends to the
//!   watchdog's in-memory history;
//! * `clear_history: true` empties that same in-memory history.
//!
//! So a request carrying either flag relays UNTOUCHED (`WriteChoice::Relay`):
//! one writer applies the config change and the side effect together, exactly
//! as before the port. That decision is taken from the parsed body BEFORE any
//! write, which is the whole reason `serve_local_write_choice` exists.
//!
//! Parity notes, in the order they bite:
//!
//! * `_alerts_cfg` (app.py:14028) normalizes every read: `bool(...)`,
//!   `str(... or '').strip()`, `float(... or 10)`, `bool(..., True)`. The
//!   four keys always come back in that order — the response's `config` and
//!   the file's bytes both depend on it. A file that PARSES to a non-dict,
//!   or a truthy non-numeric disk_min_gb in the file, crashes Python's
//!   `_alerts_cfg` — answered with the global errorhandler's envelope
//!   (`crash_envelope`), like the malformed-body chains in set_alerts
//!   itself; only an UNPARSEABLE file reads as {} (Python's try/except).
//! * `disk_min_gb` is clamped `max(1.0, min(500.0, float(x)))`; in the
//!   MERGE branch a non-numeric value leaves the old one in place
//!   (`except: pass`) — that raise is caught. The clamp chain is written
//!   with plain `<` so NaN answers 500.0 the way Python's min/max do (every
//!   NaN comparison is False).
//! * An empty webhook skips validation; a set one must start with `http`
//!   (lowercased prefix — `HTTPS://…` passes, matching Python).
//!
//! Python's writer is a direct `write_text` (no temp file); the shell writes
//! the SAME bytes through `write_json_atomic_style` (private: 0600) so a
//! crash can never truncate the alert config. At-rest bytes are identical.

use axum::extract::State;
use axum::http::StatusCode;
use axum::response::Response;
use serde_json::{json, Map, Value};
use std::path::Path;

use crate::config_read;
use crate::config_write;
use crate::proxy;
use crate::service_cfg::py_truth;
use crate::wall;

const MAX_WRITE_BODY: usize = 4 * 1024 * 1024;

/// `POST /api/alerts`. The GET on this path is the bell's read side
/// (`alerts_bell::handle_get`); other methods stay relayed through
/// `fallback(api_any)`.
pub async fn handle_set(
    State(proxy): State<proxy::Proxy>,
    req: axum::extract::Request,
) -> Response {
    let Some(dir) = config_read::paths().config_dir.clone() else {
        // No config tree of our own: the backend owns this write.
        return config_write::relay_untouched(proxy, req).await;
    };
    let path = dir.join("alerts.json");
    wall::serve_local_write_choice_async(proxy, req, MAX_WRITE_BODY, move |b| async move {
        let data: Value =
            serde_json::from_slice(&b).unwrap_or_else(|_| Value::Object(Map::new()));
        // get_json(silent=True) or {} first, then the flag peek — Python
        // evaluates `data.get('test')` truthiness AFTER writing the file,
        // but a relay performs that same write in the backend, so deciding
        // early writes the file exactly once either way.
        //
        // `test` and `clear_history` are the two branches that touch process
        // memory: the alert history and the cooldown clock. While Flask owns
        // that memory they have to relay whole; once MANAGER_ALERTS_OWNER=shell
        // the shell answers them itself, which is what keeps the alert log ONE
        // store instead of two half-histories (see alerts_bell).
        let relays = !crate::alerts_bell::activated()
            && (data.get("test").map(py_truth).unwrap_or(false)
                || data.get("clear_history").map(py_truth).unwrap_or(false));
        if relays {
            wall::WriteChoice::Relay
        } else {
            wall::WriteChoice::Local(set_alerts(&data, &path).await)
        }
    })
    .await
}

/// `_alerts_cfg` (app.py:14028) — normalized to the four canonical keys.
/// Err carries the exception TYPE that app.py's global errorhandler would
/// answer: the read/parse itself is wrapped in try/except (any corrupt file
/// reads as {}, matching Python exactly), but a file that PARSES to a
/// non-dict crashes `cfg.get` (AttributeError), and a truthy non-numeric
/// disk_min_gb crashes float(): string → ValueError, container → TypeError.
pub(crate) fn alerts_cfg(path: &Path) -> Result<Map<String, Value>, &'static str> {
    let file: Value = std::fs::read_to_string(path)
        .ok()
        .and_then(|t| serde_json::from_str(&t).ok())
        .unwrap_or(Value::Object(Map::new())); // try/except Exception -> {}
    if !file.is_object() {
        return Err("AttributeError"); // cfg.get on list/str/number/None
    }
    let get = |k: &str| file.get(k);
    let mut m = Map::new();
    m.insert(
        "enabled".into(),
        json!(get("enabled").map(py_truth).unwrap_or(false)),
    );
    // str(cfg.get('webhook_url') or '').strip(): falsy -> ''
    m.insert(
        "webhook_url".into(),
        json!(match get("webhook_url") {
            Some(v) if py_truth_nonnull(v) => py_str(v).trim().to_string(),
            _ => String::new(),
        }),
    );
    // float(cfg.get('disk_min_gb') or 10): falsy or absent -> 10.
    let gb = match get("disk_min_gb") {
        Some(v) if py_truth_nonnull(v) => match crate::service_cfg::py_float(v) {
            Some(x) => Some(x),
            // Python's float() raises, and the raise does NOT carry the old
            // value over — it escapes _alerts_cfg entirely.
            None => match v {
                Value::String(_) => return Err("ValueError"),
                _ => return Err("TypeError"),
            },
        },
        _ => None,
    };
    m.insert("disk_min_gb".into(), json!(gb.unwrap_or(10.0)));
    m.insert(
        "log_errors".into(),
        json!(match get("log_errors") {
            Some(v) => py_truth(v),
            None => true, // bool(cfg.get('log_errors', True))
        }),
    );
    Ok(m)
}

/// Truthiness where None is falsy (Python's `or` idiom) — same as py_truth;
/// kept separate only for the `str(x or '')` reading of it.
fn py_truth_nonnull(v: &Value) -> bool {
    py_truth(v)
}

/// `str(value)` for body values. Strings pass through; null becomes "None"
/// and booleans "True"/"False" exactly like Python's str(); numbers print as
/// the shortest form the JSON carried. (Containers would print Python's
/// repr there — no UI posts those; left as compact JSON, documented.)
fn py_str(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Null => "None".into(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        Value::Number(n) => n.to_string(),
        other => other.to_string(),
    }
}

fn err(status: StatusCode, message: &str) -> Response {
    config_read::json_status(status, json!({"success": false, "message": message}))
}

/// The keys set_alerts probes with `'k' in data` before its first `.get`.
/// Membership on a string body is substring; on a list, element equality.
const ALERT_KEYS: [&str; 4] = ["enabled", "webhook_url", "disk_min_gb", "log_errors"];

async fn set_alerts(data: &Value, path: &Path) -> Response {
    let mut cfg = match alerts_cfg(path) {
        Ok(c) => c,
        Err(ty) => return config_write::crash_envelope(ty),
    };
    // Truthy non-object bodies follow app.py's crash chain statement-for-
    // statement: bool/number die at `'enabled' in data` (TypeError); a string
    // containing a key name (or a list with one) dies subscripting data['k']
    // (TypeError) before any write; everything else survives the merges,
    // WRITES the unchanged cfg — python's write is unconditional — and only
    // then hits `data.get('test')` (AttributeError).
    if !data.is_object() && py_truth(data) {
        return match data {
            Value::Bool(_) | Value::Number(_) => config_write::crash_envelope("TypeError"),
            Value::String(s) if ALERT_KEYS.iter().any(|k| s.contains(k)) => {
                config_write::crash_envelope("TypeError")
            }
            Value::Array(items)
                if items.iter().any(|v| ALERT_KEYS.iter().any(|k| v.as_str() == Some(k))) =>
            {
                config_write::crash_envelope("TypeError")
            }
            _ => crash_after_alerts_write(path),
        };
    }
    if let Some(v) = data.get("enabled") {
        cfg.insert("enabled".into(), json!(py_truth(v)));
    }
    if let Some(v) = data.get("webhook_url") {
        cfg.insert("webhook_url".into(), json!(py_str(v).trim()));
    }
    if let Some(v) = data.get("disk_min_gb") {
        if let Some(x) = crate::service_cfg::py_float(v) {
            // max(1.0, min(500.0, x)) with Python's NaN semantics
            let c = if x < 500.0 { x } else { 500.0 };
            let c = if c < 1.0 { 1.0 } else { c };
            cfg.insert("disk_min_gb".into(), json!(c));
        }
    }
    if let Some(v) = data.get("log_errors") {
        cfg.insert("log_errors".into(), json!(py_truth(v)));
    }
    let webhook = cfg
        .get("webhook_url")
        .and_then(Value::as_str)
        .unwrap_or("");
    if !webhook.is_empty() && !webhook.to_lowercase().starts_with("http") {
        return err(
            StatusCode::BAD_REQUEST,
            "webhook_url must start with http:// or https://",
        );
    }
    // json.dumps(cfg, indent=2) + '\n', then chmod 0600.
    let mut text = config_write::py_dump_opts(&Value::Object(cfg.clone()), 2, true);
    text.push('\n');
    if let Err(e) = write_alerts_file(path, &text) {
        return err(StatusCode::INTERNAL_SERVER_ERROR, &e);
    }
    // app.py's order exactly: file written, THEN the test alert, THEN the
    // clear. A test alert that lands inside the 60 s cooldown reports
    // test_sent=false rather than pretending the webhook fired.
    let mut test_sent = false;
    if data.get("test").map(py_truth).unwrap_or(false) {
        test_sent = crate::alerts_bell::send_alert(
            "test",
            "Test alert",
            "the alert path works — this is LLM-Manager.",
        )
        .await;
    }
    let mut cleared = false;
    if data.get("clear_history").map(py_truth).unwrap_or(false) {
        crate::alerts_bell::clear_all();
        cleared = true;
    }
    config_read::json_response(json!({
        "success": true,
        "config": cfg,
        "test_sent": test_sent,
        "cleared": cleared,
    }))
}

/// The crash tail of set_alerts for bodies that survive every `'k' in data`
/// probe: the webhook check and the UNCONDITIONAL write run against the
/// unchanged cfg (an invalid webhook already on file answers the 400 first,
/// an OSError answers the plain 500 — both exactly as the normal path), and
/// only then does `data.get('test')` raise the AttributeError envelope.
fn crash_after_alerts_write(path: &Path) -> Response {
    let cfg = match alerts_cfg(path) {
        Ok(c) => c,
        Err(ty) => return config_write::crash_envelope(ty),
    };
    let webhook = cfg
        .get("webhook_url")
        .and_then(Value::as_str)
        .unwrap_or("");
    if !webhook.is_empty() && !webhook.to_lowercase().starts_with("http") {
        return err(
            StatusCode::BAD_REQUEST,
            "webhook_url must start with http:// or https://",
        );
    }
    let mut text = config_write::py_dump_opts(&Value::Object(cfg), 2, true);
    text.push('\n');
    if let Err(e) = write_alerts_file(path, &text) {
        return err(StatusCode::INTERNAL_SERVER_ERROR, &e);
    }
    config_write::crash_envelope("AttributeError")
}

/// Direct-file writer mirroring `ALERTS_FILE.write_text` + chmod, but through
/// the atomic path so an interrupted save cannot truncate the config. The
/// at-rest bytes (indent=2, trailing newline, mode 0600) are identical.
fn write_alerts_file(path: &Path, text: &str) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).map_err(|e| format!("{e}"))?;
    }
    let tmp = path.with_file_name(format!(
        "alerts.json.{}.one-off.tmp",
        std::process::id()
    ));
    std::fs::write(&tmp, text).map_err(|e| format!("{e}"))?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = std::fs::set_permissions(&tmp, std::fs::Permissions::from_mode(0o600));
    }
    std::fs::rename(&tmp, path).map_err(|e| format!("{e}"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn tmp_tree(tag: &str) -> std::path::PathBuf {
        let d = std::env::temp_dir().join(format!("llm-alerts-{tag}-e6-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&d);
        std::fs::create_dir_all(&d).unwrap();
        d
    }

    fn data(b: &[u8]) -> Value {
        serde_json::from_slice(b).unwrap_or_else(|_| Value::Object(Map::new()))
    }

    #[tokio::test]
    async fn default_config_bytes_match_cpython() {
        let dir = tmp_tree("default");
        let path = dir.join("alerts.json");
        let r = set_alerts(&data(b"{}"), &path).await;
        let status = r.status();
        let text = String::from_utf8_lossy(
            &axum::body::to_bytes(r.into_body(), usize::MAX).await.unwrap(),
        )
        .into_owned();
        assert_eq!(status, StatusCode::OK, "{text}");
        let raw = std::fs::read_to_string(&path).unwrap();
        // json.dumps(cfg, indent=2) + '\n' with the four canonical keys:
        assert_eq!(
            raw,
            "{\n  \"enabled\": false,\n  \"webhook_url\": \"\",\n  \"disk_min_gb\": 10.0,\n  \"log_errors\": true\n}\n"
        );
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(
                std::fs::metadata(&path).unwrap().permissions().mode() & 0o777,
                0o600
            );
        }
    }

    #[tokio::test]
    async fn read_normalizes_like_alerts_cfg() {
        let dir = tmp_tree("normalize");
        let path = dir.join("alerts.json");
        std::fs::write(
            &path,
            br#"{"enabled": "yes", "webhook_url": "  https://hook.example  ", "disk_min_gb": "42.5", "junk": 1}"#,
        )
        .unwrap();
        // assert cfg via unwrap (corrupt file -> Ok(defaults), parse-level)
        let cfg = alerts_cfg(&path).unwrap();
        assert_eq!(
            Value::Object(cfg),
            json!({
                "enabled": true,          // bool("yes")
                "webhook_url": "https://hook.example",
                "disk_min_gb": 42.5,      // float("42.5")
                "log_errors": true        // default
            })
        );
        // corrupt file -> empty normalization, not a crash
        std::fs::write(&path, b"{broken").unwrap();
        let cfg = alerts_cfg(&path).unwrap();
        assert_eq!(cfg["disk_min_gb"], json!(10.0));
        // parses to a NON-dict -> cfg.get crashes Python: AttributeError
        std::fs::write(&path, b"[1, 2]").unwrap();
        assert_eq!(alerts_cfg(&path), Err("AttributeError"));
        // truthy non-numeric disk_min_gb in the file -> float() raises
        std::fs::write(&path, br#"{"disk_min_gb": "abc"}"#).unwrap();
        assert_eq!(alerts_cfg(&path), Err("ValueError"));
        std::fs::write(&path, br#"{"disk_min_gb": [1]}"#).unwrap();
        assert_eq!(alerts_cfg(&path), Err("TypeError"));
        // falsy in the file folds through `or 10`
        std::fs::write(&path, br#"{"disk_min_gb": ""}"#).unwrap();
        assert_eq!(alerts_cfg(&path).unwrap()["disk_min_gb"], json!(10.0));
    }

    #[tokio::test]
    async fn clamp_and_pass_follow_app_py() {
        let dir = tmp_tree("clamp");
        let path = dir.join("alerts.json");
        for (posted, want) in [
            (r#"{"disk_min_gb": 900}"#, 500.0),
            (r#"{"disk_min_gb": 0}"#, 1.0),
            (r#"{"disk_min_gb": "7.5"}"#, 7.5),
            (r#"{"disk_min_gb": true}"#, 1.0), // float(True) == 1.0
            (r#"{"disk_min_gb": "abc"}"#, 1.0), // except: keep old (prior 1.0)
        ] {
            set_alerts(&data(posted.as_bytes()), &path).await;
            let v: Value = serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
            assert_eq!(v["disk_min_gb"], json!(want), "{posted}");
        }
    }

    #[tokio::test]
    async fn webhook_validation_matches_py() {
        let dir = tmp_tree("webhook");
        let path = dir.join("alerts.json");
        let r = set_alerts(&data(br#"{"webhook_url": "discord://x"}"#), &path).await;
        assert_eq!(r.status(), StatusCode::BAD_REQUEST);
        assert!(!path.exists()); // nothing written on the 400, as in app.py
        // empty webhook skips validation; upper-case HTTPS passes like Python
        set_alerts(&data(br#"{"webhook_url": "HTTPS://hook"}"#), &path).await;
        assert!(path.exists());
        set_alerts(&data(br#"{"webhook_url": ""}"#), &path).await;
        let v: Value = serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
        assert_eq!(v["webhook_url"], json!(""));
    }

    #[tokio::test]
    async fn py_str_matches_python_str() {
        assert_eq!(py_str(&json!("a")), "a");
        assert_eq!(py_str(&json!(null)), "None");
        assert_eq!(py_str(&json!(true)), "True");
        assert_eq!(py_str(&json!(5)), "5");
        assert_eq!(py_str(&json!(5.5)), "5.5");
    }
}
