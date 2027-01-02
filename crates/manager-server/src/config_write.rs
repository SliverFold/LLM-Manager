//! Phase E.1 — the first two writes the shell answers itself.
//!
//! POST /api/card-order (app.py:1525) and POST /api/chat-order (app.py:1465).
//! Both are pure config writes: validate the posted list, then write it through
//! `_write_json_atomic` (app.py:1375) into the shared config tree. No process,
//! network or registry side effect — the right place to establish the rules
//! every remaining `write_cfg` route will share.
//!
//! Three things are load-bearing, not style:
//!
//! * **File bytes.** The file has to be what `json.dump(payload, indent=4,
//!   ensure_ascii=False)` writes, because the backend reads these same files
//!   and so does the shell (`config_read` answers their GETs). Python's layout
//!   with an indent is `,\n` between items, `": "` after keys, four spaces per
//!   level, no trailing newline. serde's pretty printer uses two spaces, so the
//!   dump is written out here rather than translated afterwards — the fixtures
//!   in `tests_py_dump_matches_python` were produced by Python itself.
//! * **Temp + fsync + rename.** Two processes now write these files (Flask and
//!   the shell) and both read them. A truncate-and-write lets a reader in the
//!   other process see an empty or half-made document; a rename is atomic
//!   within a filesystem. One temp name per writer, because two writers
//!   sharing a temp name interleave their output into one garbage document.
//! * **The gate runs before the file is touched.** `wall::serve_local_write`
//!   hands the handler the body only after the caller is allowed.

use axum::extract::{ConnectInfo, State};
use axum::http::StatusCode;
use axum::response::Response;
use serde_json::{json, Map, Value};
use crate::service_cfg::py_truth;
use std::io::Write;
use std::net::SocketAddr;
use std::path::Path;

use crate::config_read;
use crate::proxy;
use crate::wall;

/// Writes are small by construction (a list of ids); this only stops a hostile
/// or broken client from pinning memory.
const MAX_WRITE_BODY: usize = 4 * 1024 * 1024;

// ---------------------------------------------------------------------------
// python's json text
// ---------------------------------------------------------------------------

/// `json.dump(payload, indent=4, ensure_ascii=False)` — the exact bytes.
/// services.json, card_order.json and chat_order.json are the files app.py
/// dumps that way (app.py:1429/1481/1537); other files it writes use other
/// options, so use `py_dump_opts` and match the call site.
pub fn py_dump(payload: &Value) -> String {
    py_dump_opts(payload, 4, false)
}

/// `json.dump(payload, indent=N, ensure_ascii=B)` — the exact bytes. Python's
/// two settings are independent, and app.py's call sites disagree about both:
/// the order/services files are `indent=4, ensure_ascii=False`, while
/// `_save_settings` (app.py:13830) uses the writer's default `ensure_ascii=True`
/// with `indent=2`. Writing a file with the wrong pair doesn't corrupt it for
/// Python (it re-parses either way) — it silently rewrites the file's shape on
/// every save, which is exactly the churn a second writer must not cause.
pub fn py_dump_opts(payload: &Value, indent: usize, ensure_ascii: bool) -> String {
    let mut out = String::new();
    dump_into(payload, 0, indent, ensure_ascii, &mut out);
    out
}

/// `json.dumps(payload)` with no `indent` — the flat form, whose separators are
/// `, ` and `: ` (Python changes its separators only when `indent` is set).
/// `~/.local/share/llm-manager/auth.json` is written exactly this way by
/// `_auth_set` (app.py:90), and its keys are in call order, not sorted.
pub fn py_dump_flat(payload: &Value) -> String {
    let mut out = String::new();
    dump_flat_into(payload, &mut out);
    out
}

fn dump_flat_into(v: &Value, out: &mut String) {
    match v {
        Value::Object(map) if map.is_empty() => out.push_str("{}"),
        Value::Object(map) => {
            out.push('{');
            for (i, (k, val)) in map.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                out.push_str(&py_str(k, true));
                out.push_str(": ");
                dump_flat_into(val, out);
            }
            out.push('}');
        }
        Value::Array(items) if items.is_empty() => out.push_str("[]"),
        Value::Array(items) => {
            out.push('[');
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                dump_flat_into(item, out);
            }
            out.push(']');
        }
        Value::String(s) => out.push_str(&py_str(s, true)),
        other => dump_into(other, 0, 0, true, out),
    }
}

fn dump_into(v: &Value, level: usize, indent: usize, ensure_ascii: bool, out: &mut String) {
    match v {
        Value::Object(map) if map.is_empty() => out.push_str("{}"),
        Value::Object(map) => {
            out.push_str("{\n");
            for (i, (k, val)) in map.iter().enumerate() {
                if i > 0 {
                    out.push_str(",\n");
                }
                out.push_str(&" ".repeat(indent * (level + 1)));
                out.push_str(&py_str(k, ensure_ascii));
                out.push_str(": ");
                dump_into(val, level + 1, indent, ensure_ascii, out);
            }
            out.push('\n');
            out.push_str(&" ".repeat(indent * level));
            out.push('}');
        }
        Value::Array(items) if items.is_empty() => out.push_str("[]"),
        Value::Array(items) => {
            out.push_str("[\n");
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    out.push_str(",\n");
                }
                out.push_str(&" ".repeat(indent * (level + 1)));
                dump_into(item, level + 1, indent, ensure_ascii, out);
            }
            out.push('\n');
            out.push_str(&" ".repeat(indent * level));
            out.push(']');
        }
        Value::String(s) => out.push_str(&py_str(s, ensure_ascii)),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Null => out.push_str("null"),
        Value::Number(n) => out.push_str(&n.to_string()),
    }
}

/// Python's escaping. With `ensure_ascii=False`: the JSON control escapes, and
/// everything >= U+0020 written as raw UTF-8. With `ensure_ascii=True`
/// (json.dump's default, which `_save_settings` inherits) anything above
/// U+007F becomes `\uXXXX`, surrogate-paired for astral code points exactly the
/// way CPython emits it.
fn py_str(s: &str, ensure_ascii: bool) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{08}' => out.push_str("\\b"),
            '\u{0c}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c if !ensure_ascii => out.push(c),
            // ensure_ascii escapes only what is not ASCII — U+0080 and above.
            // (Escaping plain ASCII, as the first version of this arm did, is
            // what json.dump does NOT do: it wrote "model_map_expanded" as
            // "\u006d\u006f...", still valid JSON but a completely different
            // file from the one Python keeps rewriting.)
            c if (c as u32) <= 0x7F => out.push(c),
            c => {
                let cp = c as u32;
                if cp <= 0xFFFF {
                    out.push_str(&format!("\\u{:04x}", cp));
                } else {
                    // CPython splits astral characters into a surrogate pair.
                    let v = cp - 0x1_0000;
                    out.push_str(&format!(
                        "\\u{:04x}\\u{:04x}",
                        0xD800 + (v >> 10),
                        0xDC00 + (v & 0x3FF)
                    ));
                }
            }
        }
    }
    out.push('"');
    out
}

// ---------------------------------------------------------------------------
// the atomic write
// ---------------------------------------------------------------------------

/// `_write_json_atomic` (app.py:1375): one temp per writer in the target's own
/// directory, fsync, rename. `Err(String)` is the message Flask would put in
/// its 500 body.
pub fn write_json_atomic(path: &Path, payload: &Value, private: bool) -> Result<(), String> {
    write_json_atomic_io(path, payload, private)
        .map_err(|e| format!("[Errno {}] {}", raw_os(e.raw_os_error()), e))
}

/// `write_json_atomic` with the `io::Error` kept, for routes that have to name
/// the Python exception class in their 500 body.
pub(crate) fn write_json_atomic_io(
    path: &Path,
    payload: &Value,
    private: bool,
) -> Result<(), std::io::Error> {
    write_json_atomic_style_io(path, payload, private, 4, false)
}

/// The same atomic write with the dump options the target file's Python writer
/// uses (see `py_dump_opts`).
pub fn write_json_atomic_style(
    path: &Path,
    payload: &Value,
    private: bool,
    indent: usize,
    ensure_ascii: bool,
) -> Result<(), String> {
    write_json_atomic_style_io(path, payload, private, indent, ensure_ascii)
        .map_err(|e| format!("[Errno {}] {}", raw_os(e.raw_os_error()), e))
}

/// The same write with the failure left as an `io::Error`. Routes that answer
/// Python's 500 envelope need the errno itself -- app.py's handler prints
/// `type(e).__name__`, and PEP 3151 means a permission failure is
/// PermissionError, not OSError -- which the message string has already thrown
/// away.
pub(crate) fn write_json_atomic_style_io(
    path: &Path,
    payload: &Value,
    private: bool,
    indent: usize,
    ensure_ascii: bool,
) -> Result<(), std::io::Error> {
    write_atomic_text_io(path, &py_dump_opts(payload, indent, ensure_ascii), private)
}

/// `Path.write_text(...)` then `os.chmod(path, 0o600)` — an IN-PLACE config
/// write. app.py uses this shape for a few small stores (config/cloud.json),
/// and the point of matching it is the failure modes, not the style: with this
/// writer an unwritable FILE raises and an unwritable DIRECTORY does not, which
/// is what the Python backend does, while the atomic writer above has the
/// opposite behaviour. A crash mid-write can truncate the store here exactly as
/// it can in app.py — the parity choice, not an oversight.
pub(crate) fn write_json_in_place_nl_io(
    path: &Path,
    payload: &Value,
    indent: usize,
    ensure_ascii: bool,
) -> Result<(), std::io::Error> {
    // `CLOUD_FILE.parent.mkdir(parents=True, exist_ok=True)` — outside the
    // route's try in app.py? No: inside, so a mkdir failure is the 500 message.
    if let Some(dir) = path.parent() {
        std::fs::create_dir_all(dir)?;
    }
    std::fs::write(path, py_dump_opts(payload, indent, ensure_ascii) + "\n")?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        // `_cloud_save` swallows a chmod failure: the bytes are already there.
        let _ = std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600));
    }
    Ok(())
}

/// mkdir, temp write, fsync, optional 0600, rename, cleanup on failure.
fn write_atomic_text_io(
    path: &Path,
    text: &str,
    private: bool,
) -> Result<(), std::io::Error> {
    let dir = path.parent().unwrap_or(Path::new("."));
    std::fs::create_dir_all(dir)?;
    let name = path
        .file_name()
        .map(|s| s.to_string_lossy().to_string())
        .unwrap_or_else(|| "config.json".to_string());
    // pid + counter: the pid matches Python's temp naming so a stray temp from
    // either process is recognizable; the counter covers axum's worker threads,
    // which all share one pid.
    static SEQ: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(1);
    let seq = SEQ.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    let tmp = dir.join(format!("{name}.{}.{}.tmp", std::process::id(), seq));

    let done = (|| -> std::io::Result<()> {
        let mut f = std::fs::File::create(&tmp)?;
        f.write_all(text.as_bytes())?;
        f.flush()?;
        f.sync_all()?;
        if private {
            // Hardening, not the point of the save: a filesystem that refuses
            // chmod must not lose the config (Python's try/except OSError).
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                let _ = std::fs::set_permissions(&tmp, std::fs::Permissions::from_mode(0o600));
            }
        }
        std::fs::rename(&tmp, path)?;
        Ok(())
    })();
    if done.is_err() {
        // No litter: config/ is also the directory the stack export walks.
        let _ = std::fs::remove_file(&tmp);
    }
    done
}

fn raw_os(code: Option<i32>) -> u32 {
    code.unwrap_or(0) as u32
}

// ---------------------------------------------------------------------------
// the two routes
// ---------------------------------------------------------------------------

/// The GET side's rule, reused rather than rewritten: `_clean_card_list`
/// (app.py:1493) -- a non-list is [], unknown ids and repeats are dropped, and
/// the survivors keep their posted order.
fn clean_card_list(v: Option<&Value>, allowed: &[&str]) -> Vec<String> {
    match v {
        Some(Value::Array(items)) => config_read::clean_card_list(Some(items), allowed),
        _ => Vec::new(),
    }
}

/// app.py's global errorhandler (app.py:8592) turns an uncaught exception in
/// any route into this exact envelope — `jsonify` sorted keys, em dash
/// escaped. A truthy non-object body (or a truthy non-string field) reaches
/// `.get`/`in`/`[]`/`.strip()` on a Python type that has none, raising
/// AttributeError or TypeError; the shell answers the same envelope instead
/// of deviating to a lenient 4xx/2xx.
/// `type(e).__name__` for a failed filesystem call, on PEP 3151's errno map:
/// EACCES/EPERM is PermissionError, ENOENT is FileNotFoundError, and so on,
/// while an unmapped errno (EROFS, ENOSPC) stays a plain OSError. app.py's
/// global errorhandler prints that name in the 500 body, so getting the class
/// wrong is a visible difference in the answer, not a logging nicety.
pub(crate) fn py_oserror_name(e: &std::io::Error) -> &'static str {
    match e.raw_os_error() {
        Some(1) | Some(13) => "PermissionError",           // EPERM, EACCES
        Some(2) => "FileNotFoundError",                    // ENOENT
        Some(17) => "FileExistsError",                     // EEXIST
        Some(20) => "NotADirectoryError",                  // ENOTDIR
        Some(21) => "IsADirectoryError",                   // EISDIR
        Some(4) => "InterruptedError",                     // EINTR
        Some(11) | Some(114) | Some(115) => "BlockingIOError", // EAGAIN & friends
        Some(32) | Some(108) => "BrokenPipeError",         // EPIPE, ESHUTDOWN
        Some(111) => "ConnectionRefusedError",             // ECONNREFUSED
        Some(104) => "ConnectionResetError",               // ECONNRESET
        Some(103) => "ConnectionAbortedError",             // ECONNABORTED
        _ => match e.kind() {
            std::io::ErrorKind::PermissionDenied => "PermissionError",
            std::io::ErrorKind::NotFound => "FileNotFoundError",
            std::io::ErrorKind::AlreadyExists => "FileExistsError",
            // EROFS and friends: Rust has a kind for it, Python does not.
            _ => "OSError",
        },
    }
}

pub(crate) fn crash_envelope(ty: &str) -> Response {
    config_read::json_status(
        StatusCode::INTERNAL_SERVER_ERROR,
        json!({"success": false,
               "message": format!("Internal error ({ty}) — details in the manager log and alerts")}),
    )
}

/// `set_card_order` (app.py:1525) after the gate. `request.get_json(silent=True)
/// or {}` means a garbage body is the empty object: not an error, an empty order.
/// A truthy NON-object body is the other case: `{...data.get('left')...}` is
/// Python's first statement, so list/string/number/true crash with
/// AttributeError — 500 envelope, no write. Falsy (including `[]`) folds to {}.
fn set_card_order(body: &[u8], path: &Path) -> Response {
    let data: Value = serde_json::from_slice(body).unwrap_or_else(|_| Value::Object(Map::new()));
    if !data.is_object() && py_truth(&data) {
        return crash_envelope("AttributeError");
    }
    let left = clean_card_list(data.get("left"), &config_read::CARD_ORDER_LEFT);
    let right = clean_card_list(data.get("right"), &config_read::CARD_ORDER_RIGHT);
    let clean = json!({ "left": left, "right": right });
    match write_json_atomic(path, &clean, false) {
        Ok(()) => config_read::json_response(json!({"success": true, "order": clean})),
        Err(msg) => config_read::json_status(
            StatusCode::INTERNAL_SERVER_ERROR,
            json!({"success": false, "message": msg}),
        ),
    }
}

pub async fn handle_set_card_order(State(proxy): State<proxy::Proxy>, req: axum::extract::Request) -> Response {
    let Some(dir) = config_read::paths().config_dir.clone() else {
        // No config tree of our own: the backend owns this write.
        return relay_untouched(proxy, req).await;
    };
    let path = dir.join("card_order.json");
    wall::serve_local_write(proxy, req, MAX_WRITE_BODY, move |b| set_card_order(&b, &path)).await
}

/// `set_chat_order` (app.py:1465): `order` must be a list (400 otherwise), then
/// `_valid_chat_key` (app.py:1445) — a key in services.json, or a chat media
/// row accepted by shape. Unknown keys (a card removed mid-edit) drop silently,
/// repeats collapse to the first.
fn set_chat_order(body: &[u8], path: &Path, services: &Value) -> Response {
    let data: Value = serde_json::from_slice(body).unwrap_or_else(|_| Value::Object(Map::new()));
    // `data.get('order')` is Python's first statement: a truthy non-object
    // body crashes (AttributeError), while falsy bodies (including []) read
    // as {} and answer the 400 below.
    if !data.is_object() && py_truth(&data) {
        return crash_envelope("AttributeError");
    }
    let posted = match data.get("order") {
        Some(Value::Array(items)) => items.clone(),
        _ => {
            return config_read::json_status(
                StatusCode::BAD_REQUEST,
                json!({"success": false, "message": "order must be a list"}),
            )
        }
    };
    // `services` is the caller's read of services.json (a second process
    // cannot share app.py's in-memory SERVICES). A missing file is a fresh
    // install, where app.py's SERVICES is {} and only media shapes survive.
    let mut clean: Vec<String> = Vec::new();
    for item in posted {
        if let Value::String(s) = item {
            let s = s.as_str();
            let known = services
                .as_object()
                .map(|m| m.contains_key(s))
                .unwrap_or(false);
            if (known || config_read::is_chat_media_key(s)) && !clean.contains(&s.to_string()) {
                clean.push(s.to_string());
            }
        }
    }
    match write_json_atomic(path, &json!(clean), false) {
        Ok(()) => config_read::json_response(json!({"success": true, "order": clean})),
        Err(msg) => config_read::json_status(
            StatusCode::INTERNAL_SERVER_ERROR,
            json!({"success": false, "message": msg}),
        ),
    }
}

pub async fn handle_set_chat_order(State(proxy): State<proxy::Proxy>, req: axum::extract::Request) -> Response {
    let Some(dir) = config_read::paths().config_dir.clone() else {
        return relay_untouched(proxy, req).await;
    };
    let path = dir.join("chat_order.json");
    wall::serve_local_write(proxy, req, MAX_WRITE_BODY, move |b| {
        // Read per answer, like app.py re-reads SERVICES after a card change.
        let services = config_read::services().unwrap_or(Value::Null);
        set_chat_order(&b, &path, &services)
    })
    .await
}

/// No config tree of our own means the backend owns this write: forward the
/// request exactly as the catch-all would, body and all.
pub(crate) async fn relay_untouched(proxy: proxy::Proxy, req: axum::extract::Request) -> Response {
    let peer = req
        .extensions()
        .get::<ConnectInfo<SocketAddr>>()
        .map(|ci| ci.0)
        .unwrap_or_else(|| SocketAddr::from(([127, 0, 0, 1], 0)));
    proxy.forward(req, peer).await
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    fn scratch(tag: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!(
            "manager-write-{}-{}",
            tag,
            std::process::id()
        ));
        let _ = std::fs::create_dir_all(&d);
        d
    }

    #[cfg(unix)]
    #[test]
    fn in_place_writer_fails_where_python_fails() {
        // config/cloud.json is written in place by app.py, and the point of
        // matching that shape (see write_json_in_place_nl_io) is that the
        // store fails for the same reasons. These two cases are the split.
        use std::os::unix::fs::PermissionsExt;
        let dir = scratch("in-place").join(format!("t{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        let path = dir.join("cloud.json");

        write_json_in_place_nl_io(&path, &json!({"é": "café"}), 2, true).unwrap();
        // indent=2, ensure_ascii=True, write_text's trailing newline, and the
        // 0600 that `_cloud_save` chmods after writing.
        assert_eq!(
            std::fs::read_to_string(&path).unwrap(),
            "{\n  \"\\u00e9\": \"caf\\u00e9\"\n}\n"
        );
        assert_eq!(
            std::fs::metadata(&path).unwrap().permissions().mode() & 0o777,
            0o600
        );

        // A read-only FILE: `write_text` raises, and so does this. The atomic
        // writer would shrug and rename a temp over it.
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o444)).unwrap();
        let err = write_json_in_place_nl_io(&path, &json!({}), 2, true).unwrap_err();
        assert_eq!(err.kind(), std::io::ErrorKind::PermissionDenied);

        // A read-only DIRECTORY: the file inside it is still writable, so both
        // backends succeed. This is the case the atomic writer used to get
        // wrong in the other direction.
        let dir2 = scratch("in-place-dir").join(format!("d{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir2);
        let file = dir2.join("cloud.json");
        write_json_in_place_nl_io(&file, &json!({"a": 1}), 2, true).unwrap();
        std::fs::set_permissions(&dir2, std::fs::Permissions::from_mode(0o555)).unwrap();
        write_json_in_place_nl_io(&file, &json!({"a": 2}), 2, true).unwrap();
        std::fs::set_permissions(&dir2, std::fs::Permissions::from_mode(0o755)).unwrap();
        assert_eq!(std::fs::read_to_string(&file).unwrap(), "{\n  \"a\": 2\n}\n");
    }

    #[test]
    fn py_dump_matches_python_byte_for_byte() {
        // Every string here was produced by Python's
        // json.dumps(obj, indent=4, ensure_ascii=False) — see
        // tools/pydump_fixtures.py. Nothing about this is stylistic: the
        // backend reads these files.
        let cases: Vec<(Value, &str)> = vec![
            (
                json!({"left": ["comfy", "backend", "system"], "right": ["totals", "benchmark"]}),
                "{\n    \"left\": [\n        \"comfy\",\n        \"backend\",\n        \"system\"\n    ],\n    \"right\": [\n        \"totals\",\n        \"benchmark\"\n    ]\n}",
            ),
            (
                json!({"left": [], "right": []}),
                "{\n    \"left\": [],\n    \"right\": []\n}",
            ),
            (json!(["comfyui"]), "[\n    \"comfyui\"\n]"),
            (json!([]), "[]"),
            (json!({}), "{}"),
            (
                json!(["café-média", "日本語-svc"]),
                "[\n    \"café-média\",\n    \"日本語-svc\"\n]",
            ),
            (
                json!(["a\"b", "a\\b", "a\nb", "a\tb", "a\u{08}b\u{0c}b"]),
                "[\n    \"a\\\"b\",\n    \"a\\\\b\",\n    \"a\\nb\",\n    \"a\\tb\",\n    \"a\\bb\\fb\"\n]",
            ),
            (
                // serde_json is built with `preserve_order`, so its map is an
                // insertion-ordered map like a Python dict: the key order a
                // file had when it was read comes back out the same. Without
                // that feature every rewrite would reshuffle the file (a
                // services.json edit touching one card would reorder all ten).
                json!({"note": null, "n": 3, "f": 1.5, "t": true}),
                "{\n    \"note\": null,\n    \"n\": 3,\n    \"f\": 1.5,\n    \"t\": true\n}",
            ),
        ];
        for (obj, want) in cases {
            assert_eq!(py_dump(&obj), want, "for {obj}");
        }
    }

    #[test]
    fn atomic_write_leaves_the_named_file_and_no_temp() {
        let dir = scratch("atomic");
        let path = dir.join("card_order.json");
        std::fs::write(&path, "OLD").unwrap();
        write_json_atomic(&path, &json!({"left": ["comfy"], "right": []}), false).unwrap();
        assert_eq!(
            std::fs::read_to_string(&path).unwrap(),
            "{\n    \"left\": [\n        \"comfy\"\n    ],\n    \"right\": []\n}"
        );
        let leftovers: Vec<String> = std::fs::read_dir(&dir)
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().to_string())
            .filter(|n| n.ends_with(".tmp"))
            .collect();
        assert!(leftovers.is_empty(), "temp litter left behind: {leftovers:?}");
    }

    #[test]
    fn atomic_write_private_600_on_unix() {
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let dir = scratch("private");
            let path = dir.join("services.json");
            write_json_atomic(&path, &json!({"a": 1}), true).unwrap();
            let mode = std::fs::metadata(&path).unwrap().permissions().mode() & 0o777;
            assert_eq!(mode, 0o600);
        }
    }

    #[test]
    fn card_list_drops_unknown_repeats_and_non_lists() {
        assert_eq!(
            clean_card_list(Some(&json!(["system", "comfy", "comfy", "nope", 7])), &config_read::CARD_ORDER_LEFT),
            vec!["system".to_string(), "comfy".to_string()]
        );
        assert!(clean_card_list(Some(&json!("comfy")), &config_read::CARD_ORDER_LEFT).is_empty());
        assert!(clean_card_list(None, &config_read::CARD_ORDER_LEFT).is_empty());
    }

    #[test]
    fn set_chat_order_400s_on_a_non_list_and_prunes_unknown_keys() {
        // Path and services are arguments, not process state: the config dir
        // is a OnceLock in the shell, and a test that set an env var would
        // depend on which test happened to run first.
        let dir = scratch("chat");
        let path = dir.join("chat_order.json");
        let services = json!({"strata_qwen3_8": {"name": "x"}});

        let r = set_chat_order(br#"{"order": "not-a-list"}"#, &path, &services);
        assert_eq!(r.status(), StatusCode::BAD_REQUEST);
        assert!(!path.exists(), "the 400 must not create the file");

        let r = set_chat_order(
            br#"{"order": ["strata_qwen3_8", "comfyui", "paiton-a.b", "gone", "comfyui", 5]}"#,
            &path,
            &services,
        );
        assert_eq!(r.status(), StatusCode::OK);
        assert_eq!(
            std::fs::read_to_string(&path).unwrap(),
            "[\n    \"strata_qwen3_8\",\n    \"comfyui\",\n    \"paiton-a.b\"\n]"
        );

        // A garbage body is `get_json(silent=True) or {}`: no 'order' key -> 400.
        let r = set_chat_order(b"this is not json", &path, &services);
        assert_eq!(r.status(), StatusCode::BAD_REQUEST);

        // A missing services.json is a fresh install: app.py's SERVICES is {}
        // there, so only media shapes survive.
        let r = set_chat_order(
            br#"{"order": ["strata_qwen3_8", "paiton-a.b"]}"#,
            &path,
            &Value::Null,
        );
        assert_eq!(r.status(), StatusCode::OK);
        assert_eq!(std::fs::read_to_string(&path).unwrap(), "[\n    \"paiton-a.b\"\n]");
    }

    #[test]
    fn set_card_order_accepts_a_garbage_body_as_empty() {
        let dir = scratch("card");
        let r = set_card_order(b"<html>not json</html>", &dir.join("card_order.json"));
        assert_eq!(r.status(), StatusCode::OK);
        assert_eq!(
            std::fs::read_to_string(dir.join("card_order.json")).unwrap(),
            "{\n    \"left\": [],\n    \"right\": []\n}"
        );
    }

    #[tokio::test]
    async fn a_failed_write_reports_500_like_flask_not_a_silent_ok() {
        // The parent path cannot exist as a directory: ENOTDIR (or ENOENT on
        // some systems) must come back as Flask's 500 shape, never success.
        let dir = scratch("fail");
        std::fs::write(dir.join("afile"), b"x").unwrap();
        let r = set_card_order(
            br#"{"left": ["comfy"], "right": []}"#,
            &dir.join("afile/nested/card_order.json"),
        );
        assert_eq!(r.status(), StatusCode::INTERNAL_SERVER_ERROR);
        let bytes = axum::body::to_bytes(r.into_body(), 4096).await.unwrap();
        let body: Value = serde_json::from_slice(bytes.as_ref()).unwrap();
        assert_eq!(body["success"], json!(false));
        assert!(body["message"].as_str().unwrap().starts_with("[Errno "), "{body}");
    }

    #[test]
    fn oserror_names_follow_pep_3151() {
        // app.py's errorhandler prints type(e).__name__, so the class the errno
        // maps to is part of the answer the shell has to reproduce.
        use std::io::Error;
        let e = |c: i32| Error::from_raw_os_error(c);
        assert_eq!(py_oserror_name(&e(13)), "PermissionError"); // EACCES
        assert_eq!(py_oserror_name(&e(1)), "PermissionError"); // EPERM
        assert_eq!(py_oserror_name(&e(2)), "FileNotFoundError"); // ENOENT
        assert_eq!(py_oserror_name(&e(17)), "FileExistsError"); // EEXIST
        assert_eq!(py_oserror_name(&e(20)), "NotADirectoryError"); // ENOTDIR
        assert_eq!(py_oserror_name(&e(21)), "IsADirectoryError"); // EISDIR
        assert_eq!(py_oserror_name(&e(4)), "InterruptedError"); // EINTR
        assert_eq!(py_oserror_name(&e(11)), "BlockingIOError"); // EAGAIN
        assert_eq!(py_oserror_name(&e(32)), "BrokenPipeError"); // EPIPE
        // Unmapped errnos stay plain OSError in Python -- EROFS (read-only fs,
        // the other way a store goes unwritable) and ENOSPC among them.
        assert_eq!(py_oserror_name(&e(30)), "OSError"); // EROFS
        assert_eq!(py_oserror_name(&e(28)), "OSError"); // ENOSPC
    }
}
