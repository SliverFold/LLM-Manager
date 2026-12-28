//! Phase E.3 — `POST /api/settings` (app.py:13839 `update_settings`).
//!
//! The dashboard's settings save: five known keys merged into
//! `CONFIG_DIR/dashboard-settings.json`, unknown keys ignored so a newer UI
//! never 400s an older backend. The GET side of the same path has been the
//! shell's since D.1 (`config_read::settings`), so this closes the pair: the
//! settings card keeps working with the backend stopped.
//!
//! What this file is careful about, in the order the care matters:
//!
//! * **The file is shared with Flask.** app.py reads it through `_load_settings`
//!   (app.py:13816) on every request and writes it through `_save_settings`
//!   (app.py:13827) with `indent=2` and `json.dump`'s default `ensure_ascii=True`
//!   — a different shape from the order/services files. So the write goes
//!   through `write_json_atomic_style(path, _, _, 2, true)`; using the shell's
//!   default dump would have kept the file valid but reformatted it on every
//!   save, churning the file (and every backup diff of it) for no reason.
//! * **Edit in place on the parsed file.** Keys the shell does not model must
//!   survive untouched and in their original order — `serde_json`'s
//!   `preserve_order` makes an `insert` on an existing key keep its position,
//!   which is what Python's dict assignment does.
//! * **Python's coercion, not Rust's.** `bool("0")` is True, `float("0.12")` is
//!   fine, `float(None)` is the 400, an unsupported currency is *ignored* rather
//!   than rejected, and a `model_map_expanded` containing one non-string is
//!   ignored wholesale.
//! * **Response is the merged settings themselves**, not a success wrapper —
//!   app.py returns `jsonify(settings)`. `flask_json` sorts keys the way
//!   `jsonify` does, while the file keeps insertion order.
//!
//! One deliberate deviation, and it is a safety one: Python's `float("nan")` /
//! `float("inf")` succeed, and `json.dump` then writes bare `NaN` / `Infinity`
//! into the file — valid to Python, unparseable to every other JSON reader
//! including this shell. The shell answers those with the same 400 it gives any
//! other bad number. Likewise a settings file that *already* contains those
//! tokens is relayed to the backend untouched (see `owned_by_backend_only`)
//! rather than re-read as `{}` — app.py's own fallback on an unreadable file,
//! which here would silently delete settings the shell cannot see.

use axum::extract::State;
use axum::http::StatusCode;
use axum::response::Response;
use serde_json::{Map, Value};
use std::path::Path;

use crate::config_read;
use crate::config_write;
use crate::proxy;
use crate::service_cfg::{py_float, py_truth};
use crate::wall;

const MAX_WRITE_BODY: usize = 4 * 1024 * 1024;

/// `SETTINGS_FILE` (app.py:13813).
pub fn settings_path() -> Option<std::path::PathBuf> {
    config_read::paths()
        .config_dir
        .as_ref()
        .map(|d| d.join("dashboard-settings.json"))
}

/// app.py's json module writes `NaN`, `Infinity`, `-Infinity` for non-finite
/// floats. Nothing else can read that, so such a file stays the backend's.
fn owned_by_backend_only(path: &Path) -> bool {
    let Ok(text) = std::fs::read_to_string(path) else {
        return false; // missing or unreadable: app.py's `_load_settings` starts from {}
    };
    if serde_json::from_str::<Value>(&text).is_ok() {
        return false;
    }
    text.contains("NaN") || text.contains("Infinity")
}

/// `_load_settings` (app.py:13816): the file if it parses to an object, `{}`
/// for anything else — missing, unreadable, a list, garbage. Python logs to
/// stdout on the exception path; there is nothing here worth logging past that.
fn load_settings(path: &Path) -> Map<String, Value> {
    match std::fs::read_to_string(path)
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
    {
        Some(Value::Object(map)) => map,
        _ => Map::new(),
    }
}

/// `update_settings` after the gate. `None` means "this one belongs to the
/// backend" (see the module header) and the caller relays untouched.
pub fn update_settings(body: &[u8], path: &Path) -> Response {
    // `request.get_json(silent=True)`: unparseable is None, and None is not a
    // dict — both take the same 400.
    let data: Value = match serde_json::from_slice(body) {
        Ok(v) => v,
        Err(_) => Value::Null,
    };
    let data = match data {
        Value::Object(map) => map,
        _ => {
            return config_read::json_status(
                StatusCode::BAD_REQUEST,
                serde_json::json!({"success": false, "error": "invalid JSON body"}),
            )
        }
    };

    let mut settings = load_settings(path);

    if let Some(v) = data.get("welcome_shown") {
        settings.insert("welcome_shown".into(), Value::Bool(py_truth(v)));
    }
    if let Some(v) = data.get("child_care_on_stop") {
        settings.insert("child_care_on_stop".into(), Value::Bool(py_truth(v)));
    }
    if let Some(v) = data.get("cost_per_kwh") {
        match py_float(v) {
            Some(n) if n.is_finite() => {
                // Python stores the float; json.dump writes repr(), which is
                // shortest-roundtrip — the same rule serde's f64 uses.
                settings.insert("cost_per_kwh".into(), Value::from(n));
            }
            // `float()` raises TypeError/ValueError on the rest; the non-finite
            // arm is the documented deviation in the module header.
            _ => {
                return config_read::json_status(
                    StatusCode::BAD_REQUEST,
                    serde_json::json!({"success": false, "error": "cost_per_kwh must be a number"}),
                )
            }
        }
    }
    if let Some(v) = data.get("currency") {
        // A fixed set (frontend/lib/currency.ts); an unknown value is dropped,
        // not a 400, so a stale client can never break a settings save.
        const CURRENCIES: [&str; 11] = [
            "USD", "CNY", "EUR", "JPY", "KRW", "RUB", "BRL", "MXN", "GBP", "CAD", "AUD",
        ];
        if let Value::String(c) = v {
            if CURRENCIES.contains(&c.as_str()) {
                settings.insert("currency".into(), Value::String(c.clone()));
            }
        }
    }
    if let Some(v) = data.get("model_map_expanded") {
        if let Value::Array(items) = v {
            if items.iter().all(|i| i.is_string()) {
                settings.insert("model_map_expanded".into(), Value::Array(items.clone()));
            }
        }
    }

    match config_write::write_json_atomic_style(path, &Value::Object(settings.clone()), false, 2, true)
    {
        // `return jsonify(settings)`: the merged settings, not a wrapper.
        Ok(()) => config_read::json_response(Value::Object(settings)),
        Err(msg) => config_read::json_status(
            StatusCode::INTERNAL_SERVER_ERROR,
            serde_json::json!({"success": false, "error": msg}),
        ),
    }
}

pub async fn handle_update(State(proxy): State<proxy::Proxy>, req: axum::extract::Request) -> Response {
    let Some(path) = settings_path() else {
        // No config tree of our own: the backend owns this write.
        return config_write::relay_untouched(proxy, req).await;
    };
    if owned_by_backend_only(&path) {
        return config_write::relay_untouched(proxy, req).await;
    }
    wall::serve_local_write(proxy, req, MAX_WRITE_BODY, move |b| {
        update_settings(&b, &path)
    })
    .await
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::fs;

    /// The router resolves one ConfigPaths per process (OnceLock); these tests
    /// share it, so serialize on this lock and use one throwaway tree.
    fn lock() -> std::sync::MutexGuard<'static, ()> {
        static L: std::sync::Mutex<()> = std::sync::Mutex::new(());
        L.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn dir() -> &'static Path {
        static D: std::sync::OnceLock<std::path::PathBuf> = std::sync::OnceLock::new();
        D.get_or_init(|| {
            let d = std::env::temp_dir().join(format!("llm-settings-e3-{}", std::process::id()));
            fs::create_dir_all(&d).unwrap();
            d
        })
        .as_path()
    }

    fn path() -> std::path::PathBuf {
        dir().join("dashboard-settings.json")
    }

    fn body(v: Value) -> Vec<u8> {
        serde_json::to_vec(&v).unwrap()
    }

    fn status_of(resp: Response) -> u16 {
        resp.status().as_u16()
    }

    #[test]
    fn merge_follows_pythons_coercion() {
        let _g = lock();
        let p = path();
        let _ = fs::remove_file(&p);
        let resp = update_settings(
            &body(json!({
                "welcome_shown": "no",       // bool("no") -> True
                "child_care_on_stop": 0,     // bool(0)    -> False
                "cost_per_kwh": "0.17",      // float(str) -> 0.17
                "currency": "usd",           // case-sensitive, unsupported -> ignored
                "model_map_expanded": ["a", "b"],
                "brand_new_key": 7,          // unknown -> ignored
            })),
            &p,
        );
        assert_eq!(status_of(resp), 200);
        let on_disk: Value = serde_json::from_str(&fs::read_to_string(&p).unwrap()).unwrap();
        assert_eq!(
            on_disk,
            json!({
                "welcome_shown": true,
                "child_care_on_stop": false,
                "cost_per_kwh": 0.17,
                "model_map_expanded": ["a", "b"],
            }),
            "unknown keys ignored, currency dropped, coercion per Python"
        );
    }

    #[test]
    fn bad_bodies_and_values_take_the_same_400s_as_app_py() {
        let _g = lock();
        let p = path();
        let _ = fs::remove_file(&p);
        // not JSON at all (get_json(silent=True) -> None)
        assert_eq!(status_of(update_settings(b"not json", &p)), 400);
        // valid JSON but not an object
        assert_eq!(status_of(update_settings(b"[1,2]", &p)), 400);
        // cost_per_kwh that float() would raise on
        let resp = update_settings(&body(json!({"cost_per_kwh": {"a": 1}})), &p);
        assert_eq!(status_of(resp), 400);
        // ...and the file was never created by a rejected write
        assert!(!p.exists());
    }

    #[test]
    fn a_mixed_list_for_model_map_expanded_is_ignored_whole() {
        let _g = lock();
        let p = path();
        fs::write(&p, serde_json::to_string(&json!({"model_map_expanded": ["old"]})).unwrap()).unwrap();
        let resp = update_settings(&body(json!({"model_map_expanded": ["ok", 3]})), &p);
        assert_eq!(status_of(resp), 200);
        let on_disk: Value = serde_json::from_str(&fs::read_to_string(&p).unwrap()).unwrap();
        assert_eq!(on_disk, json!({"model_map_expanded": ["old"]}));
    }

    #[test]
    fn untouched_keys_survive_in_their_original_order() {
        let _g = lock();
        let p = path();
        fs::write(
            &p,
            r#"{"zeta": 1, "welcome_shown": false, "alpha": {"deep": [1, 2, 3]}}"#,
        )
        .unwrap();
        let resp = update_settings(&body(json!({"welcome_shown": true, "currency": "JPY"})), &p);
        assert_eq!(status_of(resp), 200);
        let text = fs::read_to_string(&p).unwrap();
        let on_disk: Value = serde_json::from_str(&text).unwrap();
        assert_eq!(
            on_disk,
            json!({"zeta": 1, "welcome_shown": true, "alpha": {"deep": [1, 2, 3]}, "currency": "JPY"})
        );
        // Order on disk is insertion order, not sorted: the updated key stayed
        // in place and the new one was appended.
        let keys: Vec<&str> = on_disk.as_object().unwrap().keys().map(|s| s.as_str()).collect();
        assert_eq!(keys, ["zeta", "welcome_shown", "alpha", "currency"]);
    }

    #[test]
    fn the_file_keeps_app_py_dump_shape_indent_2_and_escaped_non_ascii() {
        let _g = lock();
        let p = path();
        let _ = fs::remove_file(&p);
        update_settings(
            &body(json!({"model_map_expanded": ["café \u{1F600}"]})),
            &p,
        );
        let text = fs::read_to_string(&p).unwrap();
        // indent=2 (app.py:13830), ensure_ascii=True (json.dump's default):
        // CPython escapes astral characters as a surrogate pair.
        assert_eq!(
            text,
            "{\n  \"model_map_expanded\": [\n    \"caf\\u00e9 \\ud83d\\ude00\"\n  ]\n}"
        );
    }

    #[test]
    fn non_finite_numbers_are_refused_rather_than_written_as_nan() {
        let _g = lock();
        let p = path();
        let _ = fs::remove_file(&p);
        for bad in ["nan", "Infinity", "-inf"] {
            let resp = update_settings(&body(json!({"cost_per_kwh": bad})), &p);
            assert_eq!(status_of(resp), 400, "{bad} must not become NaN in the file");
        }
        assert!(!p.exists());
    }

    #[test]
    fn a_settings_file_python_can_write_and_rust_cannot_read_stays_relayed() {
        let _g = lock();
        let p = path();
        fs::write(&p, "{\"cost_per_kwh\": NaN}").unwrap();
        assert!(owned_by_backend_only(&p));
        // A normal file, and a missing file, are ours to write.
        fs::write(&p, "{\"cost_per_kwh\": 0.2}").unwrap();
        assert!(!owned_by_backend_only(&p));
        let _ = fs::remove_file(&p);
        assert!(!owned_by_backend_only(&p));
    }
}
