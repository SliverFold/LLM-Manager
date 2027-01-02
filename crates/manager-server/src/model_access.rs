//! Phase N.1 — the two model-access revokes.
//!
//! `POST /api/model-access/key/delete` (app.py:7246) and
//! `POST /api/model-access/friend/revoke` (app.py:7457) are the small ends of
//! the model-access family: both call the LiteLLM gateway's admin API on
//! loopback, and the friend one also rewrites `friends.json`. They are the
//! first routes that need the gateway as an HTTP peer rather than a process,
//! so this module owns the client (`litellm_admin_api`) that N.2's two mints
//! and N.3's `gateway/name` will reuse.
//!
//! What stays backend-side, and why:
//!
//! * The **gateway itself**. The admin API answers on `127.0.0.1:<litellm
//!   port>` and the master key lives in `~/litellm/manager.key`; the shell
//!   reads that same file (app.py `_litellm_master_key` creates it, and both
//!   processes must see one value), but the gateway process is still the
//!   backend's to launch and bounce. So `/api/model-access/db` (which starts a
//!   Postgres container and SIGTERMs the proxy so it re-reads `DATABASE_URL`)
//!   is not here yet — that is a bell-shaped write like M.2's harness switch.
//! * The **mints**, until `_model_name_siblings` / `_litellm_router_config`
//!   (the readable-name table) land: a mint's `models` list is expanded through
//!   that table, so minting locally before the table is local would write
//!   narrower allowlists into the gateway than app.py would.
//!
//! Parity points that are easy to lose:
//!
//! * `_litellm_admin_api` answers `(None, err)` for THREE different situations
//!   and the caller turns any of them into a 400/409 with `err` as the message:
//!   the port not listening ("…is not running — start it from the sidebar",
//!   em dash), an HTTP status the gateway refused (its JSON `detail`, or the
//!   reason phrase when there is none), and a connect failure ("not reachable
//!   on port N"). A shell that collapses these into one generic 500 relays a
//!   different UX than app.py.
//! * `if not data:` is Python truthiness on the PARSED body. A gateway that
//!   answers `200 {}` or `200 []` — LiteLLM does answer `{}` for some admin
//!   calls when a store is empty — is a FAILURE to app.py, a 409 whose message
//!   is the empty string. Returning success there would be the difference
//!   between "revoke failed" in the UI and a row that silently stays.
//! * The friend revoke IGNORES the gateway result: an unreachable gateway still
//!   removes the friend row (app.py does not even look at the return value).
//!   The row removal is the user-visible action; the key is cleaned up next
//!   time the gateway is up.
//! * `_friends_save` rewrites the whole file with `json.dumps(rows, indent=1)`
//!   and `chmod 0600`, keys in the row's stored order, no trailing newline.
//!   One row removed still means every other row is rewritten, so anything the
//!   shell does not model has to survive byte-for-byte.
//! * A `friends.json` row that is not an object dies inside app.py's
//!   `next(x for x in rows if x.get('id') == fid)` — AttributeError, a 500
//!   page — before anything is deleted. Both engines must fail there rather
//!   than "skip the bad row".
//!
//! One documented divergence: app.py's `_friends_save` uses
//! `Path.write_text`, which truncates the target before writing, so an
//! ENOSPC/EACCES mid-write can leave a half-written (or empty) file next to a
//! 500. The shell writes through a temp and renames, so the same failure
//! answers the same 500 and leaves the OLD file intact. The status codes match;
//! the wreckage on disk does not, and it is wreckage either way.

use axum::extract::State;
use axum::http::StatusCode;
use axum::response::Response;
use serde_json::{json, Value};
use std::path::{Path, PathBuf};

use crate::config_read;
use crate::config_write::{py_dump_flat, write_json_atomic_style_io};
use crate::inst_probe::home;
use crate::proxy;
use crate::sha256::sha256_hex;
use crate::wall;

const MAX_WRITE_BODY: usize = 4 * 1024 * 1024;

/// app.py:7141 `_ma_port` reads `installer.MEDIA_BACKENDS['litellm']['port']`
/// with 4000 as the fallback. The generated table (media_backends_gen.rs)
/// carries dir/kind/tells but no ports yet, and installer.py:5662 pins the
/// value at 4000 with no runtime override anywhere, so 4000 is what both
/// engines use. If the generator gains ports, read it from there instead — the
/// parity test that points both engines at a stub gateway depends on the two
/// sides agreeing on this number with no environment help.
pub(crate) fn ma_port() -> u16 {
    4000
}

/// `MANAGER_MODEL_ACCESS_OWNER=shell`: the two revokes answer locally. Unset =
/// the routes are never registered and the generic relay answers, exactly as
/// before this phase.
pub(crate) fn owner_flag() -> bool {
    matches!(
        std::env::var("MANAGER_MODEL_ACCESS_OWNER").ok().as_deref(),
        Some("shell")
    )
}

/// app.py `FRIENDS_FILE` — hardcoded `~/…`, not the config dir.
fn friends_file() -> PathBuf {
    home().join(".local/share/llm-manager/friends.json")
}

/// Python truthiness on a `.get()` result: missing is falsy.
fn truthy(v: Option<&Value>) -> bool {
    v.is_some_and(|x| py_truth(x))
}

/// Python `str.strip()`'s whitespace set (includes \x1c-\x1f and U+0085, which
/// `char::is_whitespace` misses) — same rule as model_browse.rs:78.
fn py_strip(s: &str) -> &str {
    let is_ws = |c: char| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c) || c == '\u{85}';
    s.trim_matches(is_ws)
}

/// Python truthiness of a JSON value — the `x or y` test every route here leans
/// on. It lives with the other python-coercion helpers rather than in `regen`,
/// because `regen` is POSIX-only (its generated tables are) and the naming route
/// (Q.7) needs this on every platform; `regen` re-exports it so its own call
/// sites keep reading `regen::truthy_json`.
pub(crate) fn truthy_json(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// Python's `repr()` on a JSON value, reached by `str(...)` when the gateway's
/// `detail` is a container — FastAPI answers 422 with `detail` as a LIST OF
/// DICTS, so this is not hypothetical. The naming route reaches it the same way
/// (Q.7: `str(body.get('card') or '')` on a posted container). Rules that
/// matter: `True/False/None`, `1.0` for a whole float, single-quoted strings
/// (double quotes only when the string itself contains a `'` and no `"`), `, `
/// between items, `: ` between key and value. Python writes a float like
/// `1e+30` in exponent form where Rust's `{}` would not; a LiteLLM admin
/// response has never carried one.
pub(crate) fn py_repr(v: &Value) -> String {
    match v {
        Value::Null => "None".into(),
        Value::Bool(b) => (if *b { "True" } else { "False" }).into(),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                i.to_string()
            } else if let Some(u) = n.as_u64() {
                u.to_string()
            } else {
                let f = n.as_f64().unwrap_or(0.0);
                if f == f.trunc() && f.abs() < 1e16 {
                    format!("{f:.1}")
                } else {
                    format!("{f}")
                }
            }
        }
        Value::String(s) => py_repr_str(s),
        Value::Array(a) => {
            let parts: Vec<String> = a.iter().map(py_repr).collect();
            format!("[{}]", parts.join(", "))
        }
        Value::Object(o) => {
            let parts: Vec<String> = o
                .iter()
                .map(|(k, v)| format!("{}: {}", py_repr_str(k), py_repr(v)))
                .collect();
            format!("{{{}}}", parts.join(", "))
        }
    }
}

/// Python's `repr()` of a str: `'...'` normally, `"..."` when the text has a
/// `'` but no `"`; backslashes, \n, \r, \t escaped; other control characters as
/// \xNN. Non-ASCII stays literal (Python 3 repr keeps printable unicode).
fn py_repr_str(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::with_capacity(s.len() + 2);
    out.push(quote);
    for c in s.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c if (c as u32) < 0x20 || c as u32 == 0x7f => {
                out.push_str(&format!("\\x{:02x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

/// Python's `str(x)` on a JSON value: scalars as above, containers through
/// `repr()`.
fn py_str(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        other => py_repr(other),
    }
}

fn py_truth(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// Python's slice `[:n]` counts code points, not bytes.
fn py_trunc(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}

/// app.py:9067 `_litellm_master_key`. Reads `~/litellm/manager.key`; mints
/// `sk-mgr-<32 hex>` and stores it 0600 when the file is missing or empty.
/// Both processes call this, so a fresh box gets one key, not two.
fn litellm_master_key(dir: &Path) -> String {
    let kf = dir.join("manager.key");
    if let Ok(t) = std::fs::read_to_string(&kf) {
        let k = py_strip(&t).to_string();
        if !k.is_empty() {
            return k;
        }
    }
    let mut bytes = [0u8; 16];
    if getrandom::fill(&mut bytes).is_err() {
        // Python would raise here; peers.rs:177 keeps going with a fixed
        // value in the same situation, and a wrong key refuses every call.
        return String::new();
    }
    let k = format!("sk-mgr-{}", hex_of(&bytes));
    let _ = std::fs::create_dir_all(dir);
    if std::fs::write(&kf, &k).is_ok() {
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = std::fs::set_permissions(&kf, std::fs::Permissions::from_mode(0o600));
        }
    }
    k
}

fn hex_of(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// app.py:5103 `_port_listening(port)`, which delegates to
/// `installer._port_listening`: one read of the OS listener table, and a
/// connect only when no table exists on this machine. Not memoized here (ttl=0
/// in Python means "ask now" — "did the gateway just come up" is exactly what
/// this route is asked about), but it shares live_ctx's table reader.
fn port_listening(port: u16) -> bool {
    match crate::live_ctx::read_listener_table() {
        Some(ports) => ports.contains(&port),
        None => {
            use std::net::{TcpStream, ToSocketAddrs};
            match ("127.0.0.1", port).to_socket_addrs() {
                Ok(addrs) => addrs.into_iter().any(|a| {
                    TcpStream::connect_timeout(&a, std::time::Duration::from_secs(2)).is_ok()
                }),
                Err(_) => false,
            }
        }
    }
}

/// Why `_litellm_admin_api` gave up. `Message` is app.py's `err` string, which
/// the routes hand straight to the UI as a 409. `JsonDecode` is NOT a message:
/// there Python's `json.loads(r.read())` raises, the helper catches only
/// HTTPError and URLError/OSError, so ValueError escapes the call and the route
/// answers with the crash envelope. Turning it into a 409 message invents an
/// answer app.py never gives.
#[derive(Debug)]
pub(crate) enum GatewayFailure {
    Message(String),
    JsonDecode,
}

/// `http.client.responses` — the table behind `HTTPResponse.reason`, and so
/// behind the `e.reason` app.py prints when the gateway sends no JSON `detail`.
/// Copied from CPython 3.14 rather than taken from `StatusCode::canonical_reason`,
/// which follows older IANA spellings, and the difference is user-visible in the
/// message: 418 'I'm a Teapot' vs 'teapot', 422 'Unprocessable Content' vs
/// 'Entity', 413 'Content Too Large' vs 'Payload Too Large'. A code the table
/// lacks (306, 510-and-up, anything unassigned) gives http.client's literal
/// 'Unknown', which `canonical_reason` would report as None.
fn py_reason_phrase(code: u16) -> &'static str {
    match code {
        100 => "Continue",
        101 => "Switching Protocols",
        102 => "Processing",
        103 => "Early Hints",
        200 => "OK",
        201 => "Created",
        202 => "Accepted",
        203 => "Non-Authoritative Information",
        204 => "No Content",
        205 => "Reset Content",
        206 => "Partial Content",
        207 => "Multi-Status",
        208 => "Already Reported",
        226 => "IM Used",
        300 => "Multiple Choices",
        301 => "Moved Permanently",
        302 => "Found",
        303 => "See Other",
        304 => "Not Modified",
        305 => "Use Proxy",
        307 => "Temporary Redirect",
        308 => "Permanent Redirect",
        400 => "Bad Request",
        401 => "Unauthorized",
        402 => "Payment Required",
        403 => "Forbidden",
        404 => "Not Found",
        405 => "Method Not Allowed",
        406 => "Not Acceptable",
        407 => "Proxy Authentication Required",
        408 => "Request Timeout",
        409 => "Conflict",
        410 => "Gone",
        411 => "Length Required",
        412 => "Precondition Failed",
        413 => "Content Too Large",
        414 => "URI Too Long",
        415 => "Unsupported Media Type",
        416 => "Range Not Satisfiable",
        417 => "Expectation Failed",
        418 => "I'm a Teapot",
        421 => "Misdirected Request",
        422 => "Unprocessable Content",
        423 => "Locked",
        424 => "Failed Dependency",
        425 => "Too Early",
        426 => "Upgrade Required",
        428 => "Precondition Required",
        429 => "Too Many Requests",
        431 => "Request Header Fields Too Large",
        451 => "Unavailable For Legal Reasons",
        500 => "Internal Server Error",
        501 => "Not Implemented",
        502 => "Bad Gateway",
        503 => "Service Unavailable",
        504 => "Gateway Timeout",
        505 => "HTTP Version Not Supported",
        506 => "Variant Also Negotiates",
        507 => "Insufficient Storage",
        508 => "Loop Detected",
        510 => "Not Extended",
        511 => "Network Authentication Required",
        _ => "Unknown",
    }
}

/// app.py:7149 `_litellm_admin_api`. `Ok(body)` on a 2xx with a JSON body;
/// `Err(Message(..))` for the three failures, with app.py's wording, because the
/// route hands that string straight to the UI, and `Err(JsonDecode)` for a 2xx
/// whose body is not JSON, which the routes must turn into the crash envelope.
///
/// `e.reason` in the HTTPError branch is http.client's phrase for the status
/// (see `py_reason_phrase`), not the phrase hyper/reqwest carries.
async fn litellm_admin_api(path: &str, payload: &Value) -> Result<Value, GatewayFailure> {
    let port = ma_port();
    if !port_listening(port) {
        return Err(GatewayFailure::Message(
            "LiteLLM gateway is not running — start it from the sidebar".into(),
        ));
    }
    let key = litellm_master_key(&home().join("litellm"));
    let client = match reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(8))
        .build()
    {
        Ok(c) => c,
        Err(_) => {
            return Err(GatewayFailure::Message(format!(
                "LiteLLM gateway not reachable on port {port}"
            )))
        }
    };
    let req = client
        .post(format!("http://127.0.0.1:{port}{path}"))
        .header("Content-Type", "application/json")
        .header("Authorization", format!("Bearer {key}"))
        // `json.dumps(payload or {})` — Python's flat separators, so the bytes
        // the gateway logs match what app.py sent.
        .body(crate::config_write::py_dump_flat(payload));
    let resp = match req.send().await {
        Ok(r) => r,
        Err(_) => {
            return Err(GatewayFailure::Message(format!(
                "LiteLLM gateway not reachable on port {port}"
            )))
        }
    };
    let status = resp.status();
    let bytes = match resp.bytes().await {
        Ok(b) => b,
        Err(_) => {
            return Err(GatewayFailure::Message(format!(
                "LiteLLM gateway not reachable on port {port}"
            )))
        }
    };
    if !status.is_success() {
        // `str(json.loads(e.read() or b'{}').get('detail') or e.reason)` —
        // detail wins when it is present and non-empty (and keeps its Python
        // repr if it is not a string), the reason phrase otherwise, and
        // `[:300]` applies to the result.
        let parsed: Value = if bytes.is_empty() {
            json!({})
        } else {
            serde_json::from_slice(&bytes).unwrap_or(Value::Null)
        };
        let detail = parsed.get("detail").filter(|d| py_truth(d));
        let msg = match detail {
            Some(d) => py_str(d),
            // http.client maps an unknown status code to the literal 'Unknown'
            // — same fallback as py_reason_phrase, reached with e.g. 599.
            None => py_reason_phrase(status.as_u16()).to_string(),
        };
        return Err(GatewayFailure::Message(format!(
            "gateway refused: {}",
            py_trunc(&msg, 300)
        )));
    }
    if bytes.is_empty() {
        return Ok(json!({}));
    }
    // `json.loads(r.read() or b'{}')`: an EMPTY body is {}, but a body that is
    // not JSON raises. The n1 suite pins a 200 + "not json" to app.py's 500
    // crash envelope, so the two empty-ish cases must not be merged.
    match serde_json::from_slice::<Value>(&bytes) {
        Ok(v) => Ok(v),
        Err(_) => Err(GatewayFailure::JsonDecode),
    }
}

/// `request.get_json(silent=True) or {}`: an unparseable or absent body is
/// `None`, and Python's `or` also turns `null`, `false`, `0` and `""` into
/// `{}`. A TRUTHY non-object body (`"hi"`, `7`, `[1]`, `true`) survives the
/// `or` and dies on `body.get(...)` — AttributeError, a 500 page. `None` here
/// means "that second case", so the caller hands it to `crash_envelope`.
fn json_or_empty(body: &[u8]) -> Option<Value> {
    if body.is_empty() {
        return Some(json!({}));
    }
    let raw = serde_json::from_slice::<Value>(body).unwrap_or(Value::Null);
    if raw.is_object() {
        return Some(raw);
    }
    if py_truth(&raw) {
        return None;
    }
    Some(json!({}))
}

/// POST /api/model-access/key/delete (app.py:7246).
pub async fn handle_key_delete(
    State(proxy): State<proxy::Proxy>,
    req: axum::extract::Request,
) -> Response {
    wall::serve_local_write_choice_async(proxy, req, MAX_WRITE_BODY, |body| async move {
        let local = |r: Response| wall::WriteChoice::Local(r);
        let data = match json_or_empty(&body) {
            Some(v) => v,
            None => return local(crate::config_write::crash_envelope("AttributeError")),
        };
        let token_raw = match data.get("token") {
            Some(v) if py_truth(v) => py_str(v),
            _ => String::new(),
        };
        let token = py_trunc(py_strip(&token_raw), 128);
        if token.is_empty() {
            return local(config_read::json_status(
                StatusCode::BAD_REQUEST,
                json!({"success": false, "message": "token is required"}),
            ));
        }
        let data = match litellm_admin_api("/key/delete", &json!({"keys": [token]})).await {
            Ok(v) => v,
            // A non-JSON 2xx body raised inside app.py's helper and reached the
            // crash handler — it is not a gateway refusal, so not a 409.
            Err(GatewayFailure::JsonDecode) => {
                return local(crate::config_write::crash_envelope("JSONDecodeError"))
            }
            Err(GatewayFailure::Message(err)) => {
                return local(config_read::json_status(
                    StatusCode::CONFLICT,
                    json!({"success": false, "message": err}),
                ))
            }
        };
        // `if not data:` — a 200 whose body is `{}`, `[]`, `""`, `0` or `null`
        // is a failure here, and the message is the empty string.
        if !py_truth(&data) {
            return local(config_read::json_status(
                StatusCode::CONFLICT,
                json!({"success": false, "message": ""}),
            ));
        }
        // `data.get('deleted_keys') or [token]` — missing, null, empty list, ""
        // or 0 all fall back to the token we asked for. Anything else is
        // ITERATED by the comprehension: a list per element, a string per
        // CHARACTER ("solo" -> s,o,l,o), an object per KEY, and a number or
        // bool raises TypeError inside the route, which reaches Flask as a 500.
        let listed = data.get("deleted_keys").filter(|v| py_truth(v));
        let items: Vec<Value> = match listed {
            None => vec![Value::String(token.clone())],
            Some(Value::Array(a)) => a.clone(),
            Some(Value::String(s)) => s.chars().map(|c| Value::String(c.to_string())).collect(),
            Some(Value::Object(o)) => o.keys().map(|k| Value::String(k.clone())).collect(),
            Some(_) => return local(crate::config_write::crash_envelope("TypeError")),
        };
        let deleted: Vec<Value> = items
            .iter()
            .map(|x| Value::String(py_trunc(&py_str(x), 128)))
            .collect();
        local(config_read::json_status(
            StatusCode::OK,
            json!({"success": true, "deleted": deleted}),
        ))
    })
    .await
}

// ---------------------------------------------------------------------------
// POST /api/model-access/key — the mint (app.py:7302)
// ---------------------------------------------------------------------------

/// `MA_PAIR_FILE` (app.py:7193): HOME-based like the friends store, so it moves
/// with the engine, and mode 0600 because it holds the only copy of every
/// plaintext key the gateway will ever give up (LiteLLM stores hashes alone).
fn ma_pair_file() -> PathBuf {
    home().join(".local/share/llm-manager/model-access-pairing.json")
}

/// `_ma_pairs_load` (app.py:7196). Missing, unreadable, unparseable or a
/// non-object are all the same thing to app.py (`except Exception: return {}`):
/// no pairing links yet.
fn pairs_load() -> Value {
    std::fs::read_to_string(ma_pair_file())
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .filter(|v| v.is_object())
        .unwrap_or_else(|| json!({}))
}

/// `urllib.parse.quote(x, safe='')`: ASCII letters, digits and `_.-~` pass
/// through, everything else becomes `%XX` of its UTF-8 bytes with upper-case
/// hex. The mobile client parses this verbatim, so a lower-case hex or a left
/// over `/` is a pairing link that fails to scan.
fn py_quote(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for b in s.as_bytes() {
        let c = *b as char;
        if c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '-' | '~') {
            out.push(c);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

/// `_ma_pair_uri` (app.py:7208). Two details worth their weight:
/// * the label is `re.match(r'https?://([^.\/]+)', serve_url)` — greedy up to
///   the first '.' or '/', so `http://127.0.0.1:4000` labels as '127' and a
///   tailnet host as its first label. Cosmetic (the client reads the `json=`
///   payload), but the QR bytes are user-visible, so it is reproduced exactly;
/// * `model` is the single model ONLY when exactly one non-'*' model is listed;
///   two models or none is the empty string, not a joined list.
fn pair_uri(key_plain: &str, serve_url: &str, models: &[Value]) -> String {
    if key_plain.is_empty() || serve_url.is_empty() {
        return String::new();
    }
    let base = format!("{}/v1", serve_url.trim_end_matches('/'));
    let label = regex::Regex::new(r"^https?://([^./]+)")
        .expect("static pattern")
        .captures(serve_url)
        .and_then(|c| c.get(1))
        .map(|m| m.as_str())
        .unwrap_or("llm-manager");
    let ms: Vec<String> = models
        .iter()
        // the comprehension filters the RAW item, so None and '' drop out
        // before str() could turn them into 'None' and ''; a non-string is
        // never equal to '*' and survives as its str() form.
        .filter(|x| py_truth(x) && x.as_str() != Some("*"))
        .map(py_str)
        .collect();
    let model = if ms.len() == 1 {
        ms[0].clone()
    } else {
        String::new()
    };
    let payload = py_dump_flat(&json!({
        "v": 1,
        "kind": "hermes-model",
        "url": base,
        "token": key_plain,
        "label": label,
        "model": model,
    }));
    format!(
        "hermes://connect?url={}&token={}&label={}&json={}",
        py_quote(&base),
        py_quote(key_plain),
        py_quote(label),
        py_quote(&payload)
    )
}

/// The `/key/generate` payload for a mint (app.py:7309-7318), split out so the
/// argument rules can be tested without a gateway in the loop.
fn mint_payload(data: &Value, alias: &str) -> Value {
    let mut payload = json!({"key_alias": alias});
    // `if isinstance(models, list) and models:` — a non-list is ignored (not a
    // 400), and an empty list falls through to the gateway's own default.
    if let Some(Value::Array(a)) = data.get("models") {
        if !a.is_empty() {
            payload["models"] = Value::Array(
                a.iter()
                    .take(40)
                    .map(|m| Value::String(py_trunc(&py_str(m), 128)))
                    .collect(),
            );
        }
    }
    for field in ["rpm_limit", "tpm_limit"] {
        // `isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0`:
        // a NUMERIC STRING is not a number, True is not a number, and 0 or -5
        // leave the field off entirely (the gateway then applies its default).
        let n = match data.get(field) {
            Some(Value::Number(num)) => num.as_i64().map(|i| i as f64).or_else(|| num.as_f64()),
            _ => None,
        };
        if let Some(f) = n {
            if f > 0.0 {
                // `int(v)` truncates toward zero. Beyond i64 Python would keep
                // the exact bigint; the shell falls back to the float form.
                // Both are gateway-rejected limits, and the deviation is in the
                // request to LiteLLM, not in the answer's shape.
                let t = f.trunc();
                payload[field] = if t >= i64::MIN as f64 && t <= i64::MAX as f64 {
                    json!(t as i64)
                } else {
                    json!(t)
                };
            }
        }
    }
    payload
}

/// The `serve0` row both model-access GET/mint routes pick (app.py:7340): the
/// first `tailscale serve` row whose `target` contains `':<port>'` (1.9x prints
/// a bare host URL with no port, so the target is the only handle), else the
/// first whose `port` equals the port as a string (1.7x `/proxy/<port>` style).
/// Rows come from the serve parser, which only ever writes strings, so a
/// missing/non-string `target` is simply "no match" here.
fn pick_serve_url(ts: &Value, port: u16) -> String {
    let rows: Vec<&Value> = match ts.get("serve") {
        Some(Value::Array(a)) => a.iter().collect(),
        _ => Vec::new(),
    };
    let needle = format!(":{port}");
    let port_s = port.to_string();
    let by_target = rows.iter().find(|r| {
        r.get("target")
            .and_then(Value::as_str)
            .is_some_and(|t| t.contains(&needle))
    });
    let row = by_target.or_else(|| {
        rows.iter()
            .find(|r| r.get("port").and_then(Value::as_str) == Some(port_s.as_str()))
    });
    row.and_then(|r| r.get("url"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string()
}

/// POST /api/model-access/key (app.py:7302).
pub async fn handle_key_mint(
    State(proxy): State<proxy::Proxy>,
    req: axum::extract::Request,
) -> Response {
    wall::serve_local_write_choice_async(proxy, req, MAX_WRITE_BODY, |body| async move {
        let local = |r: Response| wall::WriteChoice::Local(r);
        let data = match json_or_empty(&body) {
            Some(v) => v,
            None => return local(crate::config_write::crash_envelope("AttributeError")),
        };
        // `str(body.get('alias') or '').strip()[:64]` — the `or ''` is
        // TRUTHINESS, so 0, false, null, [] and "" all mean 'no alias' (a 400),
        // while 12 becomes '12' and ['a','b'] becomes the string "['a', 'b']".
        let alias = py_trunc(
            &py_strip(
                &data
                    .get("alias")
                    .filter(|v| py_truth(v))
                    .map(py_str)
                    .unwrap_or_default(),
            ),
            64,
        );
        if alias.is_empty() {
            return local(config_read::json_status(
                StatusCode::BAD_REQUEST,
                json!({"success": false, "message": "alias is required"}),
            ));
        }
        let payload = mint_payload(&data, &alias);
        let resp = match litellm_admin_api("/key/generate", &payload).await {
            Ok(v) => v,
            // A non-JSON 2xx body raised inside app.py's helper and reached the
            // crash handler — it is not a gateway refusal, so not a 409.
            Err(GatewayFailure::JsonDecode) => {
                return local(crate::config_write::crash_envelope("JSONDecodeError"))
            }
            Err(GatewayFailure::Message(err)) => {
                return local(config_read::json_status(
                    StatusCode::CONFLICT,
                    json!({"success": false, "message": err}),
                ))
            }
        };
        // `if not data:` — a 200 whose body is `{}` / `[]` / `""` / `0` is a
        // failure, and app.py's message is then the empty string.
        if !py_truth(&resp) {
            return local(config_read::json_status(
                StatusCode::CONFLICT,
                json!({"success": false, "message": ""}),
            ));
        }
        let info = resp
            .get("key_info")
            .filter(|v| py_truth(v))
            .cloned()
            .unwrap_or_else(|| json!({}));
        let plain = resp
            .get("key")
            .filter(|v| py_truth(v))
            .map(py_str)
            .unwrap_or_default();
        // This LiteLLM build puts no token hash in the generate response, but
        // the listed hash IS sha256(plaintext) — the UI needs it to address the
        // key afterwards, so app.py derives it when the gateway does not give it.
        let hashed = info
            .get("token")
            .filter(|v| py_truth(v))
            .map(py_str)
            .unwrap_or_else(|| {
                if plain.is_empty() {
                    String::new()
                } else {
                    sha256_hex(plain.as_bytes())
                }
            });
        // `info.get('models') or payload.get('models')` — the gateway's answer
        // wins, the request we sent is the fallback, and neither means ['*'].
        let models0 = info
            .get("models")
            .filter(|v| py_truth(v))
            .cloned()
            .or_else(|| payload.get("models").cloned());
        let models: Vec<Value> = match &models0 {
            Some(Value::Array(a)) if !a.is_empty() => {
                a.iter().map(|x| Value::String(py_str(x))).collect()
            }
            _ => vec![Value::String("*".to_string())],
        };
        if !plain.is_empty() && !hashed.is_empty() {
            // The pairing record outlives restarts and even revokes: it is what
            // lets the QR be re-shown from any browser. app.py appends-or-
            // replaces under the hash, keeping insertion order (`rec[h] = {}`).
            let mut rec = pairs_load();
            if let Some(map) = rec.as_object_mut() {
                map.insert(
                    hashed.clone(),
                    json!({
                        "alias": alias,
                        "key": plain,
                        "models": models,
                        "created": crate::auth_write::utc_now_iso(),
                    }),
                );
            }
            // json.dumps(rec, indent=1) with ensure_ascii default (True), chmod
            // 0600, and `except OSError: pass` — a store that will not take the
            // record must not undo the key the gateway just minted.
            let _ = write_json_atomic_style_io(&ma_pair_file(), &rec, true, 1, true);
        }
        let url0 = pick_serve_url(&crate::tailscale::ts_state(false), ma_port());
        local(config_read::json_status(
            StatusCode::OK,
            json!({
                "success": true,
                "key": plain,
                "token": hashed,
                "pair_uri": pair_uri(&plain, &url0, &models),
                "alias": info
                    .get("key_alias")
                    .filter(|v| py_truth(v))
                    .map(py_str)
                    .unwrap_or_else(|| alias.clone()),
                "models": Value::Array(models),
            }),
        ))
    })
    .await
}

/// POST /api/model-access/friend/revoke (app.py:7457).
pub async fn handle_friend_revoke(
    State(proxy): State<proxy::Proxy>,
    req: axum::extract::Request,
) -> Response {
    wall::serve_local_write_choice_async(proxy, req, MAX_WRITE_BODY, |body| async move {
        let local = |r: Response| wall::WriteChoice::Local(r);
        let data = match json_or_empty(&body) {
            Some(v) => v,
            None => return local(crate::config_write::crash_envelope("AttributeError")),
        };
        let fid_raw = match data.get("id") {
            Some(v) if py_truth(v) => py_str(v),
            _ => String::new(),
        };
        let fid = py_trunc(py_strip(&fid_raw), 32);

        let file = if home().as_os_str().is_empty() {
            // Python's `Path('~/…').expanduser()` raises RuntimeError when it
            // cannot resolve a home, which reaches Flask as a 500 page.
            return local(crate::config_write::crash_envelope("RuntimeError"));
        } else {
            friends_file()
        };
        // `_friends_load`: unreadable, unparseable or a non-list file all mean
        // "no friends yet" -> [].
        let rows: Vec<Value> = match std::fs::read_to_string(&file) {
            Ok(t) => match serde_json::from_str::<Value>(&t) {
                Ok(Value::Array(a)) => a,
                _ => Vec::new(),
            },
            Err(_) => Vec::new(),
        };
        // app.py's generator calls `x.get('id')` on every row, so a row that is
        // not an object raises AttributeError before anything is removed.
        let mut found: Option<&Value> = None;
        for x in &rows {
            let Value::Object(m) = x else {
                return local(crate::config_write::crash_envelope("AttributeError"));
            };
            // Python's `x.get('id') == fid` is TYPED: fid is always a str, so a
            // row whose id is 5 (or true, or null) never matches -- do not run
            // the id through py_str here or `{"id": 5}` would match "5".
            if m.get("id").and_then(Value::as_str) == Some(fid.as_str()) {
                found = Some(x);
                break;
            }
        }
        let Some(friend) = found else {
            return local(config_read::json_status(
                StatusCode::NOT_FOUND,
                json!({"success": false, "message": "friend not found"}),
            ));
        };
        // The gateway call's result is discarded by app.py: an unreachable
        // gateway still revokes the friend. `litellm_hash` missing, null, "" or
        // 0 skips the call entirely (`if f.get('litellm_hash'):`).
        // The value goes to the gateway AS STORED -- app.py writes
        // `{'keys': [f['litellm_hash']]}`, no str() -- so a numeric hash would
        // reach LiteLLM as a number. Only the truth test decides whether the
        // call happens at all.
        if let Some(hash) = friend.get("litellm_hash").filter(|v| py_truth(v)) {
            // The RESULT is discarded by app.py, but the FAILURE is not: a
            // non-JSON body raises out of the discarded call and the route 500s
            // before the store is written.
            if let Err(GatewayFailure::JsonDecode) =
                litellm_admin_api("/key/delete", &json!({"keys": [hash.clone()]})).await
            {
                return local(crate::config_write::crash_envelope("JSONDecodeError"));
            }
        }
        // `_friends_save([x for x in rows if x.get('id') != fid])` — the whole
        // file, indent=1, ensure_ascii default (True), 0600. The comparison is
        // Python's `!=` on values: a row whose id is a non-string (5) never
        // equals the string fid, so it survives.
        let keep: Vec<Value> = rows
            .into_iter()
            .filter(|x| {
                x.as_object()
                    .and_then(|m| m.get("id"))
                    .and_then(Value::as_str)
                    .map(|s| s != fid.as_str())
                    .unwrap_or(true)
            })
            .collect();
        let payload = Value::Array(keep);
        if let Err(e) = write_json_atomic_style_io(&file, &payload, true, 1, true) {
            // app.py lets the write failure reach Flask's handler (a 500 page)
            // and that handler prints `type(e).__name__`, so the errno's Python
            // class is part of the answer: a read-only store directory is
            // PermissionError there, not the bare OSError the message string
            // would suggest. The module doc records the one place the wreckage
            // differs (app.py truncates the file first; this writes a tmp and
            // renames, so nothing is lost).
            eprintln!("friends save failed: {e}");
            return local(crate::config_write::crash_envelope(
                crate::config_write::py_oserror_name(&e),
            ));
        }
        local(config_read::json_status(
            StatusCode::OK,
            json!({"success": true, "id": fid}),
        ))
    })
    .await
}

/// N.2 will need this: the mint routes store the pairing record keyed by the
/// token hash, and LiteLLM's generate response has no hash on this build, so
/// app.py derives `sha256(plaintext)` (app.py:7262). Kept here so the hashing
/// rule lives next to the client that produces the value.
#[allow(dead_code)]
fn derived_token_hash(plain: &str) -> String {
    sha256_hex(plain.as_bytes())
}

// ---------------------------------------------------------------------------
// The friend rail — POST /api/model-access/friend, its GET, its script, the
// router table both of them read, and GET /api/fs/<slug>/<spec>
// (app.py:7381-7440, 7746-7936, 7942-7986, 9016-9175)
// ---------------------------------------------------------------------------
//
// This is the part of the model-access family that leaves the machine: the mint
// writes a row into `friends.json`, and the row's key and memory secret are then
// handed to a stranger's agent as a shell script, either inline (`/friend/script`)
// or through a typed one-liner (`/api/fs/<slug>/<token>.sh`). The script text has
// exactly one generator — app.py — so the shell borrows its two templates
// byte-for-byte (`crate::friend_scripts`, generated by tools/gen_friend_scripts.py)
// and reproduces the placeholder substitution, including the PowerShell form's
// doubled single quotes.
//
// Parity points that are easy to lose:
//
// * **The router table is live state, not config.** `_litellm_router_config`
//   walks the cloud endpoints plus every service card whose port is LISTENING
//   right now, and for each of those it GETs `/v1/models` (2.5 s timeout) to ask
//   the engine which id it answers with. Nothing is cached in app.py, and each
//   of the three consumers (`_model_name_siblings`, `_friend_default_model_name`,
//   `_model_legend_for`) rebuilds it — so one friend mint probes the cards up to
//   three times. Caching here would answer a mint that raced a card coming up
//   differently than app.py does.
// * **Two names per card, and the alias never shadows.** `svc-<key>` is the
//   internal name (every key, friend config and `gw` profile written before
//   readable names existed spells it); the readable name — `gateway_name` or the
//   model string slugged, quant token kept — sits beside it. `used` blocks an
//   alias from taking a name another card or cloud route already owns, because a
//   silent collision would send someone's chat to the wrong machine.
// * **`meta` iteration order is load-bearing.** The first non-internal service
//   route becomes the model name baked into a friend's config, and the legend
//   line order comes out of the same walk. serde_json's `preserve_order` keeps
//   the file order the Python dict has, so the walk order is: cloud endpoints in
//   `cloud.json` order, then services in `services.json` order, each emitting
//   `svc-…` before its alias.
// * **`_serve_url` returns '' only when no serve row matched.** A matched row
//   with a missing/empty `url` still goes through the fallback-port rule, which
//   for a `fallback_port` of e.g. 19443 produces the literal `:19443`. Silly, but
//   it reaches the script a friend runs, so it is reproduced rather than tidied.
// * **`_cloud_provider_for` compares HOSTS**, not prefixes: `base.split('//')[-1]
//   .split('/')[0].lower()` against each catalog entry's own host; anything else
//   is `custom`, and `_LITELLM_MODEL_PREFIX` only knows `anthropic`, so every
//   other provider gets the `openai/` prefix. The Anthropic special case strips a
//   trailing `/v1` from api_base because the Anthropic SDK wants the bare host.
// * **`_litellm_served_models` swallows every exception** (urllib raises on a
//   non-2xx, on a non-dict body, and on `m.get('id')` when an item is not an
//   object), always as an empty list. A malformed item therefore discards the
//   ids that were already collected — the caller then falls back to the card's
//   `model` string, not to the partial list.
// * **`/api/fs` is a bearer-URL route**: app.py's gate runs the cross-site and
//   DNS-rebinding walls and then returns before the token check (app.py:334),
//   because the friend fetching it has no Manager token by design. The path token
//   is the whole credential, compared in constant time, and it is minted lazily
//   for rows that predate the feature (`_friend_with_dl` WRITES `friends.json`
//   during a GET).
// * **Randomness.** `fr-<8 hex>`, `fk-<32 base64url>` and the 10-character
//   unambiguous download token come from `secrets`; the parity test masks them
//   and compares the rest of the row and the whole script byte-for-byte.
//
// Where the shell cannot answer, it relays: `_litellm_router_config` needs
// `CONFIG_DIR` (for `services.json` and `cloud.json`), and a shell that was never
// told the config tree has no honest version of either.

/// app.py:7369-7370 — the Viking proxy's container port and the port Tailscale
/// Serve fronts it with, which is `_serve_url`'s fallback for the friend's
/// memory URL.
const VIKING_PROXY_TARGET_PORT: u16 = 1935;
const VIKING_PROXY_URL_PORT: u16 = 19443;

/// app.py:7397 `FRIEND_DL_ALPHABET` / `FRIEND_DL_LEN` — no 0/o/1/l/i, because a
/// human types this into a terminal.
const FRIEND_DL_ALPHABET: &[u8] = b"abcdefghjkmnpqrstuvwxyz23456789";
const FRIEND_DL_LEN: usize = 10;

/// app.py:9064 `_LITELLM_MODEL_PREFIX` — one entry; every other provider id
/// takes the `openai/` default.
fn litellm_model_prefix(provider: &str) -> &'static str {
    if provider == "anthropic" {
        "anthropic"
    } else {
        "openai"
    }
}

/// app.py:8984 `CLOUD_PROVIDERS`, the two fields `_cloud_provider_for` reads.
/// The catalog's labels and key-page links belong to the cloud-config routes.
const CLOUD_PROVIDERS: [(&str, &str); 10] = [
    (
        "google",
        "https://generativelanguage.googleapis.com/v1beta/openai/v1",
    ),
    ("openai", "https://api.openai.com/v1"),
    ("anthropic", "https://api.anthropic.com/v1"),
    ("deepseek", "https://api.deepseek.com/v1"),
    ("xai", "https://api.x.ai/v1"),
    ("mistral", "https://api.mistral.ai/v1"),
    ("groq", "https://api.groq.com/openai/v1"),
    ("cerebras", "https://api.cerebras.ai/v1"),
    ("openrouter", "https://openrouter.ai/api/v1"),
    ("together", "https://api.together.xyz/v1"),
];

/// `url.split('//')[-1].split('/')[0].lower()` — the host LiteLLM's provider
/// lookup compares.
fn host_of(url: &str) -> String {
    url.split("//")
        .last()
        .unwrap_or("")
        .split('/')
        .next()
        .unwrap_or("")
        .to_lowercase()
}

/// app.py:9066 `_cloud_provider_for`.
pub(crate) fn cloud_provider_for(base_url: &str) -> &'static str {
    let host = host_of(base_url);
    for (id, base) in CLOUD_PROVIDERS {
        if host == host_of(base) {
            return id;
        }
    }
    "custom"
}

/// app.py:9056 `_cloud_norm_base` — OpenAI-compatible base ending in `/v1`.
fn cloud_norm_base(url: &Value) -> String {
    let raw = url.as_str().unwrap_or("");
    let u = py_strip(raw).trim_end_matches('/');
    if u.ends_with("/v1") {
        u.to_string()
    } else {
        format!("{u}/v1")
    }
}

/// app.py:9033 `_cloud_load` (CLOUD_FILE = CONFIG_DIR/`cloud.json`, app.py:8972).
/// `None` = this shell was never told where the config tree lives, so the file's
/// location is not knowable and the route has to relay.
fn cloud_load() -> Option<Value> {
    let cfg = config_read::paths().config_dir.as_ref()?;
    let raw: Value = std::fs::read_to_string(cfg.join("cloud.json"))
        .ok()
        .and_then(|t| serde_json::from_str(&t).ok())
        .unwrap_or(Value::Null);
    // `raw if isinstance(raw, dict) else {}`, then only dict values survive.
    let Some(obj) = raw.as_object() else {
        return Some(json!({}));
    };
    let mut out = serde_json::Map::new();
    for (k, v) in obj {
        if v.is_object() {
            out.insert(k.clone(), v.clone());
        }
    }
    Some(Value::Object(out))
}

/// `str(x or default)` with Python's truthiness on the `or`.
fn str_or(v: Option<&Value>, default: &str) -> String {
    match v {
        Some(x) if py_truth(x) => py_str(x),
        _ => default.to_string(),
    }
}

/// Python's `int(x)` for the values a services.json port can hold: bool counts
/// (True -> 1), a float truncates toward zero, a digit string parses, anything
/// else is the TypeError/ValueError the caller catches.
fn py_int_or_none(v: &Value) -> Option<i64> {
    match v {
        Value::Bool(b) => Some(i64::from(*b)),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                Some(i)
            } else if let Some(u) = n.as_u64() {
                if u <= i64::MAX as u64 {
                    Some(u as i64)
                } else {
                    n.as_f64().map(|f| f.trunc() as i64)
                }
            } else {
                n.as_f64().map(|f| f.trunc() as i64)
            }
        }
        Value::String(s) => {
            let t = py_strip(s).replace('_', "");
            match t.parse::<i64>() {
                Ok(i) => Some(i),
                Err(_) => t
                    .parse::<f64>()
                    .ok()
                    .filter(|f| f.is_finite())
                    .and_then(|f| {
                        // int('3.5') is a ValueError in Python, not a truncation.
                        if f.trunc() as i64 as f64 == f {
                            Some(f.trunc() as i64)
                        } else {
                            None
                        }
                    }),
            }
        }
        _ => None,
    }
}

/// The serve row `_serve_url` matches: target contains `:<port>` first (1.9x
/// prints bare host URLs), then `port == str(port)` (1.7x `/proxy/<port>`).
fn serve_row<'a>(ts: &'a Value, target_port: u16) -> Option<&'a Value> {
    let rows: Vec<&Value> = match ts.get("serve") {
        Some(Value::Array(a)) => a.iter().collect(),
        _ => Vec::new(),
    };
    let needle = format!(":{target_port}");
    rows.iter()
        .find(|r| {
            r.get("target")
                .and_then(Value::as_str)
                .is_some_and(|t| t.contains(&needle))
        })
        .or_else(|| {
            let p = target_port.to_string();
            rows.iter()
                .find(|r| r.get("port").and_then(Value::as_str) == Some(p.as_str()))
        })
        .copied()
}

/// app.py:7440 `_serve_url(ts, target_port, fallback_port='')`.
fn serve_url(ts: &Value, target_port: u16, fallback_port: &str) -> String {
    let Some(row) = serve_row(ts, target_port) else {
        return String::new();
    };
    // `(r.get('url') or '').rstrip('/')` — a matched row with no url is still a
    // matched row, so the fallback-port rule below runs on the empty string.
    let mut url = row
        .get("url")
        .map(|v| py_str_if_str(v))
        .unwrap_or_default()
        .trim_end_matches('/')
        .to_string();
    if !fallback_port.is_empty() && fallback_port != "443" {
        let after = url.split("//").last().unwrap_or("");
        let host = after.split('/').next().unwrap_or("");
        if !host.contains(':') {
            url.push(':');
            url.push_str(fallback_port);
        }
    }
    url
}

/// A `url` field is always a string from the serve parser, but a hand-edited
/// state file could hold anything; `x.get('url') or ''` then str()-s it.
fn py_str_if_str(v: &Value) -> String {
    if py_truth(v) {
        py_str(v)
    } else {
        String::new()
    }
}

/// app.py:7421 `_serve_host_label(target_port)` — `host:port` of the serve route
/// in front of `target_port`, `''` when unserved.
fn serve_host_label(ts: &Value, target_port: u16) -> String {
    let url = serve_url(ts, target_port, "");
    if url.is_empty() {
        return String::new();
    }
    // `re.sub(r'^https?://', '', url).split('/')[0]` — case-sensitive scheme.
    let bare = url
        .strip_prefix("http://")
        .or_else(|| url.strip_prefix("https://"))
        .unwrap_or(&url);
    bare.split('/').next().unwrap_or("").to_string()
}

/// app.py:7391 `_friend_slug(name)` — ASCII lowercase only (`[^a-z0-9]`), unlike
/// `_gateway_slug`'s Unicode `\w`.
fn friend_slug(name: Option<&Value>) -> String {
    let s = str_or(name, "").to_lowercase();
    let re = regex::Regex::new(r"[^a-z0-9]+").expect("static pattern");
    let sub = re.replace_all(&s, "-");
    py_trunc(sub.trim_matches('-'), 32)
}

/// app.py:9020 `_gateway_slug(v)` — path-safe, keeps the quant token, Unicode
/// word characters (`\w`), then `.strip('-.')` and `[:48]`.
fn gateway_slug(v: Option<&Value>) -> String {
    let s = str_or(v, "");
    let s = py_strip(&s).to_lowercase();
    let re = regex::Regex::new(r"[^\p{L}\p{N}_.+-]+").expect("static pattern");
    let sub = re.replace_all(&s, "-");
    py_trunc(sub.trim_matches(|c: char| c == '-' || c == '.'), 48)
}

/// `secrets.token_hex(n)` — n bytes as 2n lower-case hex chars (peers.rs:177 has
/// the same rule for the peer store).
fn token_hex(n: usize) -> Option<String> {
    let mut bytes = vec![0u8; n];
    if getrandom::fill(&mut bytes).is_err() {
        return None;
    }
    Some(bytes.iter().map(|b| format!("{b:02x}")).collect())
}

/// `secrets.token_urlsafe(nbytes)` — base64url of n bytes, padding stripped.
fn token_urlsafe(nbytes: usize) -> Option<String> {
    const ALPHABET: &[u8] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    let mut bytes = vec![0u8; nbytes];
    if getrandom::fill(&mut bytes).is_err() {
        return None;
    }
    let mut out = String::new();
    for chunk in bytes.chunks(3) {
        let b = [
            chunk[0],
            chunk.get(1).copied().unwrap_or(0),
            chunk.get(2).copied().unwrap_or(0),
        ];
        let n = (u32::from(b[0]) << 16) | (u32::from(b[1]) << 8) | u32::from(b[2]);
        out.push(ALPHABET[((n >> 18) & 63) as usize] as char);
        out.push(ALPHABET[((n >> 12) & 63) as usize] as char);
        if chunk.len() > 1 {
            out.push(ALPHABET[((n >> 6) & 63) as usize] as char);
        }
        if chunk.len() > 2 {
            out.push(ALPHABET[(n & 63) as usize] as char);
        }
    }
    Some(out)
}

/// app.py:7401 `_friend_dl_token`. `secrets.choice` draws uniformly; rejecting
/// the tail of the byte range keeps that uniform instead of accepting a modulo
/// skew (the token is a credential).
fn dl_token() -> Option<String> {
    let limit = 256 - (256 % FRIEND_DL_ALPHABET.len());
    let mut out = String::with_capacity(FRIEND_DL_LEN);
    let mut buf = [0u8; 16];
    while out.len() < FRIEND_DL_LEN {
        if getrandom::fill(&mut buf).is_err() {
            return None;
        }
        for b in buf.iter().take(16) {
            if (*b as usize) < limit {
                out.push(FRIEND_DL_ALPHABET[(*b as usize) % FRIEND_DL_ALPHABET.len()] as char);
                if out.len() == FRIEND_DL_LEN {
                    break;
                }
            }
        }
    }
    Some(out)
}

/// `hmac.compare_digest` for two ASCII tokens: same length, and every byte
/// compared rather than a short-circuit on the first difference.
fn ct_eq(a: &str, b: &str) -> bool {
    let (a, b) = (a.as_bytes(), b.as_bytes());
    if a.len() != b.len() {
        return false;
    }
    let mut diff = 0u8;
    for i in 0..a.len() {
        diff |= a[i] ^ b[i];
    }
    diff == 0
}

/// `_friends_load` (app.py:7381): missing, unreadable, unparseable or a non-list
/// file are all the same thing — no friends yet. Rows come back RAW (a
/// non-object row has to reach the caller, where app.py's `x.get(...)` dies).
fn friends_rows() -> Vec<Value> {
    std::fs::read_to_string(friends_file())
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .and_then(|v| v.as_array().cloned())
        .unwrap_or_default()
}

/// `_friends_save` (app.py:7387) — the whole file, `json.dumps(rows, indent=1)`
/// with ensure_ascii True, then chmod 0600.
fn friends_save(rows: &[Value]) -> std::io::Result<()> {
    write_json_atomic_style_io(&friends_file(), &Value::Array(rows.to_vec()), true, 1, true)
}

/// `_friend_with_dl` (app.py:7414): rows that predate the download link get a
/// token on first use, which WRITES the store during a GET.
/// `Ok(None)` is the one branch with no Python twin: `secrets.choice` cannot
/// fail, `getrandom` can. The error is app.py's, not a Rust invention —
/// `_friends_save(rows)` here is NOT wrapped in try/except, so an unwritable
/// store raises into the route and the GET answers the crash envelope.
/// Returning the row anyway (the old `.ok()`) was worse than the 500: it handed
/// the caller a token the store never received, so the link printed on screen
/// 404'd forever and nothing said why.
fn friend_with_dl(rows: &mut [Value], idx: usize) -> Result<Option<Value>, std::io::Error> {
    if truthy(rows[idx].get("dl")) {
        return Ok(Some(rows[idx].clone()));
    }
    let tok = match dl_token() {
        Some(t) => t,
        None => return Ok(None),
    };
    rows[idx]["dl"] = json!(tok);
    friends_save(rows)?;
    Ok(Some(rows[idx].clone()))
}

/// app.py:7428 `_friend_dl_urls` — `{}` unless the dashboard is served and the
/// row has both a slug and a token.
fn friend_dl_urls(f: &Value) -> Value {
    let base = serve_url(
        &crate::tailscale::ts_state(false),
        wall::dashboard_port(),
        "",
    );
    let slug = str_or(f.get("viking_user"), "");
    let tok = str_or(f.get("dl"), "");
    if base.is_empty() || slug.is_empty() || tok.is_empty() {
        return json!({});
    }
    json!({
        "windows": format!("{base}/api/fs/{slug}/{tok}.ps1"),
        "linux": format!("{base}/api/fs/{slug}/{tok}.sh"),
    })
}

// --- the router table -------------------------------------------------------

/// `_litellm_router_config` (app.py:9108): the gateway's model_list as live
/// Manager state, plus the per-route metadata the friend script's comment line
/// and the mint's model expansion read.
struct RouterCfg {
    /// `model_list` for a local card. Nothing in the shell writes a LiteLLM
    /// config, but building it is how `used` learns which readable names are
    /// taken, so it is built and kept, just not read.
    _local: Vec<Value>,
    /// Same, for the cloud endpoints.
    _cloud: Vec<Value>,
    meta: Value,
}

/// Model ids a running OpenAI-compatible engine advertises.
/// app.py:9075 `_litellm_served_models` — every failure path (connect, timeout,
/// non-2xx, non-JSON body, a non-dict item in `data`) is an empty list.
async fn litellm_served_models(port: u16, api_key: &str) -> Vec<Value> {
    let client = match reqwest::Client::builder()
        .timeout(std::time::Duration::from_millis(2500))
        .build()
    {
        Ok(c) => c,
        Err(_) => return Vec::new(),
    };
    let mut req = client.get(format!("http://127.0.0.1:{port}/v1/models"));
    if !api_key.is_empty() {
        req = req.header("Authorization", format!("Bearer {api_key}"));
    }
    let resp = match req.send().await {
        Ok(r) => r,
        Err(_) => return Vec::new(),
    };
    if !resp.status().is_success() {
        return Vec::new();
    }
    let bytes = match resp.bytes().await {
        Ok(b) => b,
        Err(_) => return Vec::new(),
    };
    let data: Value = match serde_json::from_slice(&bytes) {
        Ok(v) => v,
        Err(_) => return Vec::new(),
    };
    // `(data or {}).get('data', [])`: falsy body -> {}, a truthy non-dict raises,
    // and a non-list `data` iterates keys (or nothing) and raises on `.get`.
    let rows = match data.as_object().filter(|_| py_truth(&data)) {
        Some(obj) => match obj.get("data") {
            Some(Value::Array(a)) => a.clone(),
            Some(Value::Object(m)) if m.is_empty() => Vec::new(),
            _ => return Vec::new(),
        },
        None => return Vec::new(),
    };
    let mut out = Vec::new();
    for m in rows {
        let Some(o) = m.as_object() else {
            return Vec::new();
        };
        if let Some(id) = o.get("id").filter(|v| py_truth(v)) {
            out.push(id.clone());
        }
    }
    out
}

/// Can this shell know the router table at all? `CONFIG_DIR` decides: app.py
/// builds it from `<repo>/config` when the env is unset, and a shell with no
/// `MANAGER_REPO_DIR`/`LLM_MANAGER_CONFIG_DIR` has no honest equivalent, so the
/// route relays instead of inventing an empty table.
pub(crate) fn router_knowable() -> bool {
    config_read::paths().config_dir.is_some()
}

/// app.py:9108 `_litellm_router_config`. `None` means "app.py would have raised"
/// — the three callers wrap it in `try/except Exception` and degrade, which is
/// what they do with `None` here.
async fn router_config() -> Option<RouterCfg> {
    let cloud = cloud_load()?;
    // SERVICES is load_services_config's copy of services.json; a config dir with
    // no file is a fresh install and app.py has {} there.
    let services = config_read::services_or_fresh_default()?;
    let Some(services) = services.as_object() else {
        return None;
    };
    let Some(cloud) = cloud.as_object() else {
        return None;
    };

    let mut local: Vec<Value> = Vec::new();
    let mut cloud_entries: Vec<Value> = Vec::new();
    let mut meta = serde_json::Map::new();
    let mut used: Vec<String> = Vec::new();

    for (eid, ep) in cloud {
        let model = py_strip(&str_or(ep.get("model"), "")).to_string();
        if model.is_empty() {
            continue;
        }
        let base0 = ep
            .get("base_url")
            .map(|v| Value::String(str_or(Some(v), "")))
            .unwrap_or(Value::Null);
        let mut base = cloud_norm_base(&base0);
        let prefix = litellm_model_prefix(cloud_provider_for(&base));
        if prefix == "anthropic" && base.ends_with("/v1") {
            base.truncate(base.len() - "/v1".len());
        }
        let name = format!("cloud-{eid}");
        cloud_entries.push(json!({
            "model_name": name,
            "litellm_params": {
                "model": format!("{prefix}/{model}"),
                "api_base": base,
                "api_key": str_or(ep.get("api_key"), "EMPTY"),
            },
        }));
        used.push(name.clone());
        meta.insert(
            name,
            json!({
                "kind": "cloud",
                "endpoint": eid,
                "label": str_or(ep.get("name"), &model),
                "model": model,
            }),
        );
    }

    for (key, s) in services {
        if !s.is_object() {
            // app.py's `s.get(...)` would raise AttributeError inside
            // router_config, which every caller catches.
            return None;
        }
        // `int((s.get('default_params') or {}).get('port') or s.get('port') or 0)`
        // with TypeError/ValueError caught as 0. A truthy non-dict
        // default_params raises AttributeError instead, which the callers catch
        // as a whole-table failure.
        let dp = match s.get("default_params") {
            Some(v) if py_truth(v) => match v.as_object() {
                Some(o) => Some(o.clone()),
                None => return None,
            },
            _ => None,
        };
        let port_val = dp
            .as_ref()
            .and_then(|o| o.get("port"))
            .filter(|v| py_truth(v))
            .or_else(|| s.get("port").filter(|v| py_truth(v)))
            .cloned()
            .unwrap_or(Value::Number(0.into()));
        let port_i = match py_int_or_none(&port_val) {
            Some(i) => i,
            None => 0,
        };
        let port = match u16::try_from(port_i) {
            Ok(p) if p != 0 && port_listening(p) => p,
            _ => continue,
        };
        let api_key = str_or(s.get("api_key"), "");
        let ids = litellm_served_models(port, &api_key).await;
        let mid = if let Some(first) = ids.first() {
            first.clone()
        } else {
            Value::String(str_or(s.get("model"), key))
        };
        let params = json!({
            "model": format!("openai/{}", py_str(&mid)),
            "api_base": format!("http://127.0.0.1:{port}/v1"),
            "api_key": if api_key.is_empty() { "EMPTY".to_string() } else { api_key.clone() },
        });
        let svc = format!("svc-{key}");
        local.push(json!({"model_name": svc.clone(), "litellm_params": params.clone()}));
        used.push(svc.clone());
        // `files` = the two candidate paths, empties dropped.
        let mp = dp
            .as_ref()
            .and_then(|o| o.get("model_path"))
            .map(|v| str_or(Some(v), ""))
            .unwrap_or_default();
        let mf = str_or(s.get("model_file"), "");
        let files: Vec<String> = [mp, mf].into_iter().filter(|f| !f.is_empty()).collect();
        let info = json!({
            "kind": "service",
            "card": key,
            "label": str_or(s.get("name"), &str_or(s.get("model"), key)),
            "model": str_or(s.get("model"), ""),
            "served": py_str(&mid),
            "port": port,
            "loader": str_or(s.get("loader"), ""),
            "files": files,
        });
        let mut internal = info.as_object().expect("object").clone();
        internal.insert("internal".into(), json!(true));
        meta.insert(svc.clone(), Value::Object(internal));
        // The readable alias, first truthy of gateway_name / model / key.
        let alias_src = s
            .get("gateway_name")
            .filter(|v| py_truth(v))
            .or_else(|| s.get("model").filter(|v| py_truth(v)))
            .cloned()
            .unwrap_or(Value::String(key.clone()));
        let alias = gateway_slug(Some(&alias_src));
        if !alias.is_empty() && !used.contains(&alias) {
            local.push(json!({"model_name": alias.clone(), "litellm_params": params}));
            used.push(alias.clone());
            let mut with_alias = info.as_object().expect("object").clone();
            with_alias.insert("alias_of".into(), json!(svc));
            meta.insert(alias, Value::Object(with_alias));
        }
    }

    Some(RouterCfg {
        _local: local,
        _cloud: cloud_entries,
        meta: Value::Object(meta),
    })
}

/// `_litellm_taken_names`'s live half: every name the RUNNING table already
/// speaks (each card's `svc-<key>`, its readable alias, and every `cloud-<eid>`).
/// `None` is app.py's `except Exception` around `_litellm_router_config` — the
/// caller then builds its taken-name set from the saved cards alone.
pub(crate) async fn router_route_names() -> Option<Vec<String>> {
    let cfg = router_config().await?;
    Some(
        cfg._local
            .iter()
            .chain(cfg._cloud.iter())
            .filter_map(|e| e.get("model_name").and_then(Value::as_str).map(str::to_string))
            .collect(),
    )
}

/// `for eid in _cloud_load()`: the saved cloud endpoint ids, in file order.
/// `None` is app.py's `except (OSError, ValueError): return {}` — no ids.
pub(crate) fn cloud_ids() -> Option<Vec<String>> {
    Some(cloud_load()?.as_object()?.keys().cloned().collect())
}

/// app.py:7746 `_model_name_siblings` — every name a chosen card answers to,
/// readable one FIRST. `None` from the table is app.py's `except Exception`,
/// which returns the names unchanged.
async fn model_name_siblings(names: &[Value]) -> Vec<Value> {
    let want: Vec<Value> = names.iter().map(|n| Value::String(py_str(n))).collect();
    if want.iter().any(|n| n.as_str() == Some("*")) {
        return want;
    }
    let cfg = match router_config().await {
        Some(c) => c,
        None => return want,
    };
    let Some(meta) = cfg.meta.as_object() else {
        return want;
    };
    // `alias_of = {n: m['alias_of'] for n, m in meta.items() if m.get('alias_of')}`
    // — a row whose alias_of is not a string still keys the dict; the membership
    // tests below compare strings, so keep values as Values.
    let mut alias_of: Vec<(String, Value)> = Vec::new();
    for (n, m) in meta {
        if let Some(v) = m.get("alias_of").filter(|v| py_truth(v)) {
            alias_of.push((n.clone(), v.clone()));
        }
    }
    let mut svc_to_alias: Vec<(String, String)> = Vec::new();
    for (alias, svc) in &alias_of {
        let svc = py_str(svc);
        if !svc_to_alias.iter().any(|(s, _)| *s == svc) {
            svc_to_alias.push((svc, alias.clone()));
        }
    }
    let mut out: Vec<Value> = Vec::new();
    for n in &want {
        let ns = n.as_str().expect("string");
        let cand: Vec<String> = if let Some((_, svc)) = alias_of.iter().find(|(a, _)| a == ns) {
            vec![ns.to_string(), py_str(svc)]
        } else if let Some((_, alias)) = svc_to_alias.iter().find(|(s, _)| s == ns) {
            vec![alias.clone(), ns.to_string()]
        } else {
            vec![ns.to_string()]
        };
        for c in cand {
            if !c.is_empty() && !out.iter().any(|x| x.as_str() == Some(c.as_str())) {
                out.push(Value::String(c));
            }
        }
    }
    out
}

/// app.py:7784 `_model_legend_for` — one line per name saying what it actually
/// is (label, model string with the quant, the id the engine answers with, the
/// files, the port), joined with ' | '.
async fn model_legend_for(models: &Value) -> String {
    let cfg = match router_config().await {
        Some(c) => c,
        None => return "route list was not readable here - ask the Manager owner".into(),
    };
    let Some(meta) = cfg.meta.as_object() else {
        return "route list was not readable here - ask the Manager owner".into();
    };
    // `want = list(names or [])` — a string name list iterates its characters.
    let want: Vec<Value> = match models {
        Value::Null => Vec::new(),
        Value::Array(a) => a.clone(),
        Value::String(s) => s.chars().map(|c| Value::String(c.to_string())).collect(),
        Value::Bool(_) => return "no route matched those names - ask the Manager owner".into(),
        other => vec![other.clone()],
    };
    let want = if want.iter().any(|n| n.as_str() == Some("*")) {
        meta.iter()
            .filter(|(_, m)| !truthy(m.get("internal")))
            .map(|(n, _)| Value::String(n.clone()))
            .collect()
    } else {
        want
    };
    let mut lines: Vec<String> = Vec::new();
    for n in &want {
        let ns = py_str(n);
        let Some(m) = meta.get(&ns) else { continue };
        let mut bits: Vec<String> = Vec::new();
        let mut seen: Vec<String> = Vec::new();
        for key in ["label", "model"] {
            let v = py_strip(&str_or(m.get(key), "")).to_string();
            if v.is_empty() || seen.iter().any(|s| *s == v) || bits.iter().any(|b| b.contains(&v)) {
                continue;
            }
            seen.push(v.clone());
            bits.push(v);
        }
        if let Some(sv) = m.get("served").filter(|v| py_truth(v)) {
            bits.push(format!("served as {}", py_str(sv)));
        }
        if let Some(Value::Array(fs)) = m.get("files") {
            for fp in fs {
                bits.push(format!("file {}", py_str(fp)));
            }
        }
        if let Some(p) = m.get("port").filter(|v| py_truth(v)) {
            bits.push(format!("port {}", py_str(p)));
        } else if m.get("kind").and_then(Value::as_str) == Some("cloud") {
            bits.push("cloud endpoint".into());
        }
        lines.push(format!("{ns} = {}", bits.join("; ")));
    }
    let joined = lines.join(" | ");
    if joined.is_empty() {
        "no route matched those names - ask the Manager owner".into()
    } else {
        joined
    }
}

/// app.py:7833 `_friend_default_model_name` — the name the setup script bakes
/// into the friend's config: the running card's readable alias, then its svc-
/// name, then any other non-internal route, then the editable placeholder.
async fn friend_default_model_name(models: &Value) -> String {
    let first = match models {
        Value::Array(a) => a.first().cloned(),
        Value::String(s) => s.chars().next().map(|c| {
            let mut b = [0u8; 4];
            Value::String(c.encode_utf8(&mut b).to_string())
        }),
        _ => None,
    };
    let truthy_first = match models {
        Value::Array(a) => !a.is_empty(),
        Value::String(s) => !s.is_empty(),
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(_) => true,
        Value::Object(_) => true,
    };
    if truthy_first {
        if let Some(f) = first {
            if py_str(&f) != "*" {
                return py_str(&f);
            }
        }
    }
    let cfg = match router_config().await {
        Some(c) => c,
        None => return "MODEL-NAME".into(),
    };
    let Some(meta) = cfg.meta.as_object() else {
        return "MODEL-NAME".into();
    };
    let cands: Vec<Vec<String>> = vec![
        meta.iter()
            .filter(|(_, m)| {
                m.get("kind").and_then(Value::as_str) == Some("service")
                    && !truthy(m.get("internal"))
            })
            .map(|(n, _)| n.clone())
            .collect(),
        meta.iter()
            .filter(|(_, m)| m.get("kind").and_then(Value::as_str) == Some("service"))
            .map(|(n, _)| n.clone())
            .collect(),
        meta.iter()
            .filter(|(_, m)| !truthy(m.get("internal")))
            .map(|(n, _)| n.clone())
            .collect(),
    ];
    for c in cands {
        if let Some(first) = c.first() {
            return first.clone();
        }
    }
    "MODEL-NAME".into()
}

/// app.py:7522 `_ps_literal`. The template already carries the single quotes
/// (`$VikingUser = '__VIKING_USER__'`), so this only makes the value SAFE inside
/// them — it never adds quotes of its own, which is why a placeholder in a
/// comment line stays plain text there.
///
/// * `\n`/`\r` would end the statement: the value becomes `ERROR` rather than
///   smuggling a newline into the generated script.
/// * everything outside printable ASCII becomes a space: Windows PowerShell 5.1
///   reads a BOM-less UTF-8 .ps1 as the ANSI codepage, where an em dash arrives
///   as a character that IS a quote in the grammar and unbalances the script.
/// * then every `'` doubles.
fn ps_literal(v: &str) -> String {
    if v.contains('\n') || v.contains('\r') {
        return "ERROR".into();
    }
    let s: String = v
        .chars()
        .map(|c| {
            if (32..127).contains(&(c as u32)) {
                c
            } else {
                ' '
            }
        })
        .collect();
    s.replace('\'', "''")
}

/// app.py:7483 `_friend_script_text`. `platform` decides the template:
/// `windows|win|win32|powershell|ps` (lower-cased) is PowerShell, anything else
/// stays bash. The placeholder replacement runs in insertion order, like Python.
async fn friend_script_text(f: &Value, host_label: &str, platform: &str) -> String {
    let ts = crate::tailscale::ts_state(false);
    let mp = ma_port();
    // fallback_port = the matched serve row's own `port`, stringified, or ''.
    let fb = serve_row(&ts, mp)
        .and_then(|r| r.get("port"))
        .map(|v| py_str(v))
        .unwrap_or_default();
    let mut model_url = serve_url(&ts, mp, &fb);
    if model_url.is_empty() {
        model_url = format!("http://CHOOSE-LAN-IP:{mp}/v1");
    } else if !model_url.ends_with("/v1") {
        model_url.push_str("/v1");
    }
    let viking_url = {
        let u = serve_url(
            &ts,
            VIKING_PROXY_TARGET_PORT,
            &VIKING_PROXY_URL_PORT.to_string(),
        );
        if u.is_empty() {
            "https://HOST:19443".to_string()
        } else {
            u
        }
    };
    // `models = f.get('models') or ['*']`
    let models = match f.get("models") {
        Some(v) if py_truth(v) => v.clone(),
        _ => json!(["*"]),
    };
    let note = model_legend_for(&models).await.replace('\n', " ");
    let name_val = friend_default_model_name(&models).await;

    let values: Vec<(&str, String)> = vec![
        ("__NAME__", str_or(f.get("name"), "")),
        ("__HOST__", host_label.to_string()),
        ("__MODEL_URL__", model_url),
        ("__MODEL_KEY__", str_or(f.get("litellm_key"), "ERROR")),
        ("__MODEL_NAME__", name_val),
        ("__MODEL_NOTE__", note),
        ("__VIKING_URL__", viking_url),
        ("__VIKING_KEY__", str_or(f.get("secret"), "ERROR")),
        ("__VIKING_USER__", str_or(f.get("viking_user"), "")),
    ];
    let windows = matches!(
        platform.to_lowercase().as_str(),
        "windows" | "win" | "win32" | "powershell" | "ps"
    );
    let template = if windows {
        crate::friend_scripts::FRIEND_SCRIPT_PS
    } else {
        crate::friend_scripts::FRIEND_SCRIPT
    };
    substitute_values(template, &values, windows)
}

/// app.py:7554's loop: for each placeholder in insertion order, `.replace()` the
/// token with the value — PowerShell quoting the value first. Insertion order
/// matters if a value ever contains a placeholder token.
fn substitute_values(template: &str, values: &[(&str, String)], windows: bool) -> String {
    let mut out = template.to_string();
    for (key, val) in values {
        let val = if windows {
            ps_literal(val)
        } else {
            val.clone()
        };
        out = out.replace(key, &val);
    }
    out
}

/// The friend lookup both GET routes do, app.py's `next(...)`: a non-object row
/// reaches `x.get(...)` and raises, which is a 500 page on both engines.
fn friend_row_by_id(rows: &[Value], fid: &str) -> Result<Option<usize>, ()> {
    for (i, x) in rows.iter().enumerate() {
        let Value::Object(m) = x else {
            // `x.get('id')` on a non-object: the generator dies here, and a row
            // after the match is never reached.
            return Err(());
        };
        if m.get("id").and_then(Value::as_str) == Some(fid) {
            return Ok(Some(i));
        }
    }
    Ok(None)
}

/// POST /api/model-access/friend (app.py:7888) — mint a friend: a gateway key,
/// a memory user, and the script that configures the friend's machine.
pub async fn handle_friend_mint(
    State(proxy): State<proxy::Proxy>,
    req: axum::extract::Request,
) -> Response {
    wall::serve_local_write_choice_async(proxy, req, MAX_WRITE_BODY, |body| async move {
        let local = |r: Response| wall::WriteChoice::Local(r);
        // `_litellm_router_config` needs the config tree; without it the mint
        // would write a narrower allowlist than app.py would.
        if !router_knowable() {
            return wall::WriteChoice::Relay;
        }
        let data = match json_or_empty(&body) {
            Some(v) => v,
            None => return local(crate::config_write::crash_envelope("AttributeError")),
        };
        let name = py_trunc(
            &py_strip(
                &data
                    .get("name")
                    .filter(|v| py_truth(v))
                    .map(py_str)
                    .unwrap_or_default(),
            ),
            48,
        );
        let slug = friend_slug(Some(&Value::String(name.clone())));
        if slug.is_empty() {
            return local(config_read::json_status(
                StatusCode::BAD_REQUEST,
                json!({"success": false, "message": "name is required"}),
            ));
        }
        if home().as_os_str().is_empty() {
            return local(crate::config_write::crash_envelope("RuntimeError"));
        }
        let mut rows = friends_rows();
        // `any(f.get('viking_user') == slug for f in rows)` — typed comparison,
        // and a non-object row raises AttributeError.
        for x in &rows {
            let Value::Object(m) = x else {
                return local(crate::config_write::crash_envelope("AttributeError"));
            };
            if m.get("viking_user").and_then(Value::as_str) == Some(slug.as_str()) {
                return local(config_read::json_status(
                    StatusCode::CONFLICT,
                    json!({"success": false, "message": format!("a friend named {slug} already exists")}),
                ));
            }
        }
        // `[str(m)[:128] for m in models if m][:20]` when models is a non-empty
        // list, else the wildcard.
        let models_in: Vec<Value> = match data.get("models") {
            Some(Value::Array(a)) if !a.is_empty() => a
                .iter()
                .filter(|m| py_truth(m))
                .map(|m| Value::String(py_trunc(&py_str(m), 128)))
                // the slice is on the OUTSIDE of the comprehension: 20 items
                // survive, and each was already cut to 128 chars.
                .take(20)
                .collect(),
            _ => vec![json!("*")],
        };
        let models = model_name_siblings(&models_in).await;
        // `int(rpm) if isinstance(rpm, (int, float)) and not isinstance(rpm, bool) and rpm > 0 else 30`
        let rpm = match data.get("rpm") {
            Some(Value::Number(n)) => {
                let f = n.as_i64().map(|i| i as f64).or_else(|| n.as_f64()).unwrap_or(0.0);
                if f > 0.0 {
                    let t = f.trunc();
                    if t >= i64::MIN as f64 && t <= i64::MAX as f64 {
                        t as i64
                    } else {
                        30
                    }
                } else {
                    30
                }
            }
            _ => 30,
        };
        let payload = json!({"key_alias": format!("friend-{slug}"), "models": models, "rpm_limit": rpm});
        let (gw, err) = match litellm_admin_api("/key/generate", &payload).await {
            Ok(v) => (v, Value::Null),
            Err(GatewayFailure::JsonDecode) => {
                return local(crate::config_write::crash_envelope("JSONDecodeError"))
            }
            Err(GatewayFailure::Message(e)) => (Value::Null, Value::String(e)),
        };
        // `if not data:` — the empty body `{}` and the failure are the same
        // branch, and `message` is app.py's `err`, which is None on the empty
        // body.
        if !py_truth(&gw) {
            return local(config_read::json_status(
                StatusCode::CONFLICT,
                json!({"success": false, "message": err}),
            ));
        }
        let plain = str_or(gw.get("key"), "");
        // `str((data.get('key_info') or {}).get('token') or '')` — a truthy
        // non-dict key_info raises AttributeError.
        let token_field = match gw.get("key_info") {
            Some(v) if py_truth(v) => match v.as_object() {
                Some(o) => o.get("token").cloned().unwrap_or(Value::Null),
                None => {
                    return local(crate::config_write::crash_envelope("AttributeError"));
                }
            },
            _ => Value::Null,
        };
        let hashed = {
            let t = str_or(Some(&token_field), "");
            if !t.is_empty() {
                t
            } else if !plain.is_empty() {
                sha256_hex(plain.as_bytes())
            } else {
                String::new()
            }
        };
        let (Some(id_suffix), Some(secret_suffix), Some(dl)) = (
            token_hex(4),
            token_urlsafe(24),
            dl_token(),
        ) else {
            // Python's `secrets` raises on the same failure; the 500 page names
            // the class.
            return local(crate::config_write::crash_envelope("NotImplementedError"));
        };
        let f = json!({
            "id": format!("fr-{id_suffix}"),
            "name": name,
            "viking_user": slug,
            "secret": format!("fk-{secret_suffix}"),
            "litellm_key": plain,
            "litellm_hash": hashed,
            "models": models,
            "rpm": rpm,
            "dl": dl,
            "created": crate::auth_write::utc_now_iso(),
        });
        rows.push(f.clone());
        if let Err(e) = friends_save(&rows) {
            eprintln!("friends save failed: {e}");
            return local(crate::config_write::crash_envelope(
                crate::config_write::py_oserror_name(&e),
            ));
        }
        let host_label = {
            let h = serve_host_label(&crate::tailscale::ts_state(false), ma_port());
            if h.is_empty() {
                "this machine".to_string()
            } else {
                h
            }
        };
        let script = friend_script_text(&f, &host_label, "linux").await;
        local(config_read::json_status(
            StatusCode::OK,
            json!({
                "success": true,
                "friend": {
                    "id": f["id"], "name": f["name"], "viking_user": f["viking_user"],
                    "models": f["models"], "rpm": f["rpm"], "created": f["created"],
                },
                "dl_urls": friend_dl_urls(&f),
                "script": script,
            }),
        ))
    })
    .await
}

/// GET /api/model-access/friend/script (app.py:7942).
pub async fn handle_friend_script(
    State(proxy): State<proxy::Proxy>,
    req: axum::extract::Request,
) -> Response {
    // Query args first: relaying has to hand the original request over.
    let query = req.uri().query().unwrap_or("").to_string();
    if !router_knowable() {
        let peer = peer_of(&req);
        return proxy.forward(req, peer).await;
    }
    wall::serve_local_read_choice_async(proxy, req, move || async move {
        if home().as_os_str().is_empty() {
            return Some(crate::config_write::crash_envelope("RuntimeError"));
        }
        let fid = py_trunc(&py_strip(&query_arg(&query, "id")), 32);
        let platform_default = query_arg(&query, "platform");
        let mut rows = friends_rows();
        let idx = match friend_row_by_id(&rows, &fid) {
            Ok(Some(i)) => i,
            Ok(None) => {
                return Some(config_read::json_status(
                    StatusCode::NOT_FOUND,
                    json!({"success": false, "message": "friend not found"}),
                ))
            }
            Err(_) => return Some(crate::config_write::crash_envelope("AttributeError")),
        };
        // app.py's `request.args.get('platform', 'linux')`: absent is 'linux',
        // `?platform=` is the empty string (still bash).
        let platform = if query_key_present(&query, "platform") {
            platform_default
        } else {
            "linux".to_string()
        };
        let f = match friend_with_dl(&mut rows, idx) {
            Ok(Some(f)) => f,
            Ok(None) => return Some(crate::config_write::crash_envelope("NotImplementedError")),
            Err(e) => {
                eprintln!("friend dl token save failed: {e}");
                return Some(crate::config_write::crash_envelope(
                    crate::config_write::py_oserror_name(&e),
                ));
            }
        };
        let host = {
            let h = serve_host_label(&crate::tailscale::ts_state(false), wall::dashboard_port());
            if h.is_empty() {
                "the LLM-Manager host".to_string()
            } else {
                h
            }
        };
        let script = friend_script_text(&f, &host, &platform).await;
        Some(config_read::json_status(
            StatusCode::OK,
            json!({"success": true, "dl_urls": friend_dl_urls(&f), "script": script}),
        ))
    })
    .await
}

/// GET /api/fs/<slug>/<spec> (app.py:7959) — the typed one-liner. app.py's gate
/// runs the cross-site and rebinding walls and then returns BEFORE the token
/// check: the path token is the credential and the friend has no Manager token.
pub async fn handle_fs_fetch(
    State(proxy): State<proxy::Proxy>,
    req: axum::extract::Request,
) -> Response {
    let peer = peer_of(&req);
    if let Some(deny) = wall::front_deny(peer, &req.headers().clone()) {
        return deny;
    }
    if !router_knowable() || home().as_os_str().is_empty() {
        return proxy.forward(req, peer).await;
    }
    let (parts, _body) = req.into_parts();
    let path = parts.uri.path().to_string();
    // `/api/fs/<slug>/<spec>` — both segments come from the URL; percent-decoding
    // is axum's, as Flask's is.
    let mut segs = path.trim_start_matches('/').split('/');
    // Four segments before the token: `api`, `fs`, the slug, the spec.
    let (Some(_api), Some(_fs), Some(slug), Some(spec), None) = (
        segs.next(),
        segs.next(),
        segs.next(),
        segs.next(),
        segs.next(),
    ) else {
        // Not the two-segment shape this route owns: let the normal relay answer.
        return proxy
            .forward(axum::http::Request::from_parts(parts, _body), peer)
            .await;
    };
    let slug = slug.to_string();
    let spec = spec.to_string();
    // `tok, _, ext = str(spec or '').partition('.')`; the extension picks the
    // platform and an unknown one must look exactly like a wrong token.
    let (tok, _, ext) = match spec.find('.') {
        Some(i) => (spec[..i].to_string(), '.', spec[i + 1..].to_string()),
        None => (spec.clone(), '.', String::new()),
    };
    let platform = match ext.to_lowercase().as_str() {
        "ps1" => Some("windows"),
        "sh" | "bash" => Some("linux"),
        _ => None,
    };
    let not_found = || {
        config_read::json_status(
            StatusCode::NOT_FOUND,
            json!({"success": false, "message": "not found"}),
        )
    };
    let Some(platform) = platform else {
        return not_found();
    };
    let platform = platform.to_string();
    let mut rows = friends_rows();
    let mut idx: Option<usize> = None;
    for (i, x) in rows.iter().enumerate() {
        let Value::Object(m) = x else {
            return crate::config_write::crash_envelope("AttributeError");
        };
        let by_user = m.get("viking_user").and_then(Value::as_str) == Some(slug.as_str());
        let by_name = friend_slug(m.get("name")) == slug;
        if by_user || by_name {
            idx = Some(i);
            break;
        }
    }
    let Some(i) = idx else { return not_found() };
    let f = match friend_with_dl(&mut rows, i) {
        Ok(Some(f)) => f,
        Ok(None) => return crate::config_write::crash_envelope("NotImplementedError"),
        Err(e) => {
            eprintln!("friend dl token save failed: {e}");
            return crate::config_write::crash_envelope(crate::config_write::py_oserror_name(&e));
        }
    };
    if !ct_eq(&str_or(f.get("dl"), ""), &tok) {
        return not_found();
    }
    let host = {
        let h = serve_host_label(&crate::tailscale::ts_state(false), wall::dashboard_port());
        if h.is_empty() {
            "the LLM-Manager host".to_string()
        } else {
            h
        }
    };
    let text = friend_script_text(&f, &host, &platform).await;
    let resp = axum::http::Response::builder()
        .status(StatusCode::OK)
        .header("Content-Type", "text/plain; charset=utf-8")
        .header("Cache-Control", "no-store")
        .header("X-Content-Type-Options", "nosniff")
        .body(axum::body::Body::from(text));
    match resp {
        Ok(r) => r,
        Err(_) => crate::config_write::crash_envelope("ValueError"),
    }
}

/// The socket peer, as the wall reads it. `serve_local_*` helpers take it from
/// the request extensions; the routes that skip the token gate need it directly.
fn peer_of(req: &axum::extract::Request) -> std::net::SocketAddr {
    req.extensions()
        .get::<axum::extract::ConnectInfo<std::net::SocketAddr>>()
        .map(|ci| ci.0)
        .unwrap_or(std::net::SocketAddr::from(([127, 0, 0, 1], 0)))
}

/// `request.args.get(name, '')` and `name in request.args`, on the raw query
/// string: these two routes only ever pass tiny ASCII arguments through.
fn query_arg(query: &str, name: &str) -> String {
    for pair in query.split('&') {
        let mut it = pair.splitn(2, '=');
        let k = it.next().unwrap_or("");
        if k == name {
            return percent_decode(it.next().unwrap_or(""));
        }
    }
    String::new()
}

fn query_key_present(query: &str, name: &str) -> bool {
    query
        .split('&')
        .any(|p| p.splitn(2, '=').next().unwrap_or("") == name)
}

/// Minimal `unquote`: `%XX` sequences and `+` as space, which is all a Flask
/// query string of these shapes carries.
fn percent_decode(s: &str) -> String {
    let bytes = s.as_bytes();
    let mut out: Vec<u8> = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        match bytes[i] {
            b'%' if i + 2 < bytes.len() => {
                let h = std::str::from_utf8(&bytes[i + 1..i + 3])
                    .ok()
                    .and_then(|h| u8::from_str_radix(h, 16).ok());
                match h {
                    Some(b) => {
                        out.push(b);
                        i += 3;
                    }
                    None => {
                        out.push(b'%');
                        i += 1;
                    }
                }
            }
            b'+' => {
                out.push(b' ');
                i += 1;
            }
            c => {
                out.push(c);
                i += 1;
            }
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

#[cfg(test)]
mod tests {
    use super::*;

    // --- the friend rail (N.2b) ------------------------------------------------

    #[test]
    fn friend_slug_is_ascii_only_and_gateway_slug_is_path_safe() {
        // `_friend_slug`: ASCII lowercase only, so the accent is a separator.
        assert_eq!(friend_slug(Some(&json!("Ana Ruiz"))), "ana-ruiz");
        assert_eq!(friend_slug(Some(&json!("  Hélène  Q4 "))), "h-l-ne-q4");
        assert_eq!(friend_slug(None), "");
        assert_eq!(friend_slug(Some(&json!("///"))), "");
        // `[:32]` after the strip.
        assert_eq!(friend_slug(Some(&json!("a".repeat(40)))), "a".repeat(32));
        // `_gateway_slug`: keeps the quant token, dots and underscores, and
        // Unicode word characters (Python's \w is Unicode).
        assert_eq!(
            gateway_slug(Some(&json!(" Qwen3.8-27B-Q4_K_M.gguf "))),
            "qwen3.8-27b-q4_k_m.gguf"
        );
        assert_eq!(gateway_slug(Some(&json!("Hélène Q4"))), "hélène-q4");
        assert_eq!(gateway_slug(Some(&json!("--x--"))), "x");
        assert_eq!(gateway_slug(Some(&json!("q".repeat(60)))), "q".repeat(48));
    }

    /// The Cloud card's writer (O.1, cloud_write) and this gateway route table
    /// each keep a provider table because app.py has exactly one
    /// (`CLOUD_PROVIDERS`, app.py:8984). If the two drift, an endpoint added
    /// through the card stores one preset's base_url while the gateway builds
    /// its route from another's — a silent split, not a compile error.
    #[test]
    fn provider_table_matches_the_writers() {
        assert_eq!(
            CLOUD_PROVIDERS.len(),
            crate::cloud_write::CLOUD_PROVIDERS.len()
        );
        for ((id, base), (wid, label, wbase, page)) in CLOUD_PROVIDERS
            .iter()
            .zip(crate::cloud_write::CLOUD_PROVIDERS.iter())
        {
            assert_eq!(id, wid, "provider id drift");
            assert_eq!(base, wbase, "provider base_url drift for {id}");
            assert!(!label.is_empty(), "preset {id} carries no label");
            assert!(!page.is_empty(), "preset {id} carries no key_page");
        }
    }

    #[test]
    fn provider_lookup_compares_hosts_not_prefixes() {
        // `_cloud_provider_for` splits the host out of both sides and compares
        // lower-cased hosts, so a different path or port is still the provider.
        assert_eq!(
            cloud_provider_for("https://api.together.xyz/v1"),
            "together"
        );
        assert_eq!(cloud_provider_for("https://API.OpenAI.com/V1/"), "openai");
        assert_eq!(cloud_provider_for("https://api.anthropic.com"), "anthropic");
        assert_eq!(cloud_provider_for("http://127.0.0.1:4000/v1"), "custom");
        // A host that only ENDS with a catalog host is not that provider.
        assert_eq!(
            cloud_provider_for("https://evil-api.openai.com/x"),
            "custom"
        );
        // `_LITELLM_MODEL_PREFIX` has one entry; everything else is openai/.
        assert_eq!(litellm_model_prefix("anthropic"), "anthropic");
        assert_eq!(litellm_model_prefix("google"), "openai");
        assert_eq!(litellm_model_prefix("custom"), "openai");
        // `_cloud_norm_base`: OpenAI-compatible base ending in /v1, idempotent.
        assert_eq!(
            cloud_norm_base(&json!("https://api.x.ai")),
            "https://api.x.ai/v1"
        );
        assert_eq!(
            cloud_norm_base(&json!("  https://api.x.ai/v1/ ")),
            "https://api.x.ai/v1"
        );
    }

    #[test]
    fn serve_url_follows_1_9_then_1_7_rows_and_the_fallback_port_rule() {
        let ts = json!({"serve": [
            {"url": "https://box.tailnet.ts.net/", "target": "http://127.0.0.1:9000", "port": "443"},
            {"url": "https://box.tailnet.ts.net/proxy/1935", "target": "http://127.0.0.1:1935", "port": "443"},
        ]});
        // 1.9x form: the target carries ':<port>'; rstrip('/'), then the
        // fallback port is appended because the host has none.
        assert_eq!(
            serve_url(&ts, 9000, "19443"),
            "https://box.tailnet.ts.net:19443"
        );
        // fallback '443' or '' leaves the URL alone.
        assert_eq!(serve_url(&ts, 9000, ""), "https://box.tailnet.ts.net");
        assert_eq!(serve_url(&ts, 9000, "443"), "https://box.tailnet.ts.net");
        // An unmatched port has NO url at all — that is what makes the script
        // print its CHOOSE-LAN-IP placeholder instead of a half-built URL.
        assert_eq!(serve_url(&ts, 8080, "19443"), "");
        // A matched row whose url is empty still takes the fallback rule, which
        // produces the literal ':19443'. Silly, and app.py does it.
        let broken = json!({"serve": [{"url": "", "target": "http://127.0.0.1:9000"}]});
        assert_eq!(serve_url(&broken, 9000, "19443"), ":19443");
        // 1.7x form: no ':port' in the target, so the row matches on its `port`.
        let old = json!({"serve": [{"url": "https://box.ts.net/proxy/9000", "port": "9000"}]});
        assert_eq!(serve_url(&old, 9000, ""), "https://box.ts.net/proxy/9000");
        // `serve_host_label` is what the script's prose uses.
        assert_eq!(serve_host_label(&ts, 9000), "box.tailnet.ts.net");
        assert_eq!(serve_host_label(&ts, 8080), "");
    }

    #[test]
    fn friend_tokens_stay_in_their_documented_alphabets() {
        // `secrets.token_hex(4)` -> 'fr-' + 8 hex; the memory secret is
        // token_urlsafe(24) -> 32 base64url chars; the dl token is 10 chars of a
        // no-0/o/1/l/i alphabet. The parity test masks these; the shape check
        // lives here.
        let hex = token_hex(4).unwrap();
        assert_eq!(hex.len(), 8);
        assert!(hex
            .chars()
            .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()));
        let u = token_urlsafe(24).unwrap();
        assert_eq!(u.len(), 32);
        assert!(u
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_'));
        assert_eq!(token_urlsafe(1).unwrap().len(), 2); // 1 byte -> 2 chars, no padding
        assert_eq!(token_urlsafe(2).unwrap().len(), 3);
        for _ in 0..200 {
            let d = dl_token().unwrap();
            assert_eq!(d.len(), FRIEND_DL_LEN);
            assert!(d.chars().all(|c| FRIEND_DL_ALPHABET.contains(&(c as u8))));
            assert!(!d.chars().any(|c| "0o1li".contains(c)));
        }
    }

    #[test]
    fn download_token_compare_is_length_and_byte_exact() {
        assert!(ct_eq("abcdefgh23", "abcdefgh23"));
        assert!(!ct_eq("abcdefgh23", "abcdefgh24"));
        // A prefix of the right credential is not a match (short-circuit ==).
        assert!(!ct_eq("abcdefgh23", "abcdefgh2"));
        assert!(!ct_eq("", "x"));
    }

    #[test]
    fn ps_literal_escapes_without_quoting() {
        // The quote belongs to the template; a value that brought its own would
        // end up as ''value'' in the generated script.
        assert_eq!(ps_literal("Ana Ruiz"), "Ana Ruiz");
        assert_eq!(ps_literal("O'Brien"), "O''Brien");
        // printable-ASCII reduction: non-ASCII decoration becomes a space
        assert_eq!(ps_literal("H\u{e9}llo"), "H llo");
        assert_eq!(ps_literal("\u{2014}"), " ");
        assert_eq!(ps_literal("tab\there"), "tab here"); // the TAB itself is the space
                                                         // a newline would close the statement: refused, not smuggled
        assert_eq!(ps_literal("two\nlines"), "ERROR");
        assert_eq!(ps_literal("cr\r"), "ERROR");
        assert_eq!(ps_literal(""), "");
    }

    #[test]
    fn script_substitution_quotes_powershell_and_leaves_no_placeholder() {
        let vals: Vec<(&str, String)> = vec![
            ("__NAME__", "O'Brien".into()),
            ("__HOST__", "box.ts.net".into()),
            ("__MODEL_URL__", "https://box.ts.net:9000/v1".into()),
            ("__MODEL_KEY__", "sk-abcd".into()),
            ("__MODEL_NAME__", "svc-big".into()),
            ("__MODEL_NOTE__", "svc-big = Big; q4".into()),
            ("__VIKING_URL__", "https://box.ts.net:19443".into()),
            ("__VIKING_KEY__", "fk-x".into()),
            ("__VIKING_USER__", "ana-ruiz".into()),
        ];
        let bash = substitute_values(crate::friend_scripts::FRIEND_SCRIPT, &vals, false);
        assert!(bash.contains("# Hermes friend setup for O'Brien on box.ts.net"));
        assert!(bash.contains("export FM_MODEL_KEY=\"sk-abcd\""));
        assert!(bash.contains("export FM_VIKING_KEY=\"fk-x\""));
        assert!(bash.contains("export FM_VIKING_USER=\"ana-ruiz\""));
        assert!(bash.contains("# svc-big = Big; q4"));
        assert!(
            !bash.contains("__"),
            "bash template left a placeholder behind"
        );

        // PowerShell: the template supplies the quotes, `_ps_literal` only makes
        // the value safe inside them — so the apostrophe in a name doubles, and a
        // placeholder sitting in a COMMENT stays plain (doubled) text there.
        let ps = substitute_values(crate::friend_scripts::FRIEND_SCRIPT_PS, &vals, true);
        assert!(ps.contains("friend setup for O''Brien on box.ts.net"));
        assert!(ps.contains("$ModelKey   = 'sk-abcd'"));
        assert!(ps.contains("$VikingKey  = 'fk-x'"));
        assert!(ps.contains("$VikingUser = 'ana-ruiz'"));
        assert!(
            !ps.contains("__"),
            "powershell template left a placeholder behind"
        );
    }

    #[test]
    fn friend_rows_scan_stops_where_python_would() {
        // app.py's `next(x for x in rows if x.get('id') == fid)` is an ordered
        // generator: a bad row only matters BEFORE the match.
        let rows = vec![json!({"id": "fr-1"}), json!("not a dict")];
        assert_eq!(friend_row_by_id(&rows, "fr-1"), Ok(Some(0)));
        assert!(friend_row_by_id(&rows, "fr-2").is_err());
        let ok = vec![json!({"id": "fr-1"}), json!({"id": "fr-2"})];
        assert_eq!(friend_row_by_id(&ok, "fr-2"), Ok(Some(1)));
        assert_eq!(friend_row_by_id(&ok, "fr-3"), Ok(None));
    }

    #[test]
    fn services_port_coercion_matches_python() {
        // int((default_params or {}).get('port') or s.get('port') or 0) with
        // TypeError/ValueError caught as 0.
        assert_eq!(py_int_or_none(&json!(4000)), Some(4000));
        assert_eq!(py_int_or_none(&json!("4000")), Some(4000));
        assert_eq!(py_int_or_none(&json!(" 4000 ")), Some(4000));
        assert_eq!(py_int_or_none(&json!(4000.9)), Some(4000));
        assert_eq!(py_int_or_none(&json!(true)), Some(1));
        // int('3.5') is a ValueError, not a truncation.
        assert_eq!(py_int_or_none(&json!("3.5")), None);
        assert_eq!(py_int_or_none(&json!(null)), None);
        assert_eq!(py_int_or_none(&json!({})), None);
    }

    #[test]
    fn query_helpers_separate_absent_from_empty_like_flask() {
        let q = "id=fr%2D1&platform=";
        assert_eq!(query_arg(q, "id"), "fr-1");
        assert_eq!(query_arg(q, "platform"), "");
        assert!(query_key_present(q, "platform"));
        assert!(!query_key_present(q, "os"));
        assert_eq!(query_arg(q, "os"), "");
        assert_eq!(percent_decode("a+b%20c%25"), "a b c%");
    }

    #[test]
    fn py_helpers_match_python() {
        assert_eq!(py_str(&json!("x")), "x");
        assert_eq!(py_str(&json!(true)), "True");
        assert_eq!(py_str(&json!(null)), "None");
        assert_eq!(py_str(&json!(7)), "7");
        assert_eq!(py_str(&json!(7.0)), "7.0");
        assert_eq!(py_strip("  tok\u{1f}\u{85} "), "tok");
        assert_eq!(py_trunc("tokén", 3), "tok");
        assert_eq!(py_trunc("日本語x", 2), "日本");
        assert!(!py_truth(&json!([])));
        assert!(!py_truth(&json!({})));
        assert!(!py_truth(&json!("")));
        assert!(!py_truth(&json!(0)));
        assert!(py_truth(&json!([1])));
    }

    #[test]
    fn derived_hash_matches_hashlib() {
        // hashlib.sha256(b"sk-abc").hexdigest()
        assert_eq!(
            derived_token_hash("sk-abc"),
            "1460db1b6902f8b1fc2a40d9381a24d0fd22c3bc1b2c6f999c521da73776fbe0"
        );
    }

    #[test]
    fn master_key_is_read_stripped_and_minted_once() {
        let dir = std::env::temp_dir().join(format!("ma-key-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        // A stored key is read and stripped, never regenerated.
        std::fs::write(dir.join("manager.key"), "  sk-mgr-fixture\n").unwrap();
        assert_eq!(litellm_master_key(&dir), "sk-mgr-fixture");
        // An empty file counts as no key: app.py's `if key:` falls through to
        // the mint branch, and the second call must see the minted one.
        std::fs::write(dir.join("manager.key"), "\n").unwrap();
        let minted = litellm_master_key(&dir);
        assert!(minted.starts_with("sk-mgr-") && minted.len() == 39);
        assert_eq!(litellm_master_key(&dir), minted);
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let m = std::fs::metadata(dir.join("manager.key"))
                .unwrap()
                .permissions()
                .mode();
            assert_eq!(m & 0o777, 0o600, "manager.key mode: {m:o}");
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    // ---- N.2a: the pairing URI, the mint payload, the serve-row pick ----
    // Every expected string below is app.py's own output, captured by running
    // its _ma_pair_uri (copied out of app.py at 7208) and its inline payload
    // rules in a scratch probe, not by hand.

    #[test]
    fn reason_phrases_follow_http_client_not_the_iana_crate() {
        // The three codes where the two tables disagree, and the fallback for
        // a code http.client has no name for. A gateway that answers 418/422 is
        // contrived; the MESSAGE is what these tests pin, because it is shown.
        assert_eq!(py_reason_phrase(418), "I'm a Teapot");
        assert_eq!(py_reason_phrase(422), "Unprocessable Content");
        assert_eq!(py_reason_phrase(413), "Content Too Large");
        assert_eq!(py_reason_phrase(400), "Bad Request");
        assert_eq!(py_reason_phrase(500), "Internal Server Error");
        assert_eq!(py_reason_phrase(306), "Unknown");
        assert_eq!(py_reason_phrase(599), "Unknown");
    }

    #[test]
    fn pair_uri_bytes_match_python() {
        let got = pair_uri("abc123", "http://127.0.0.1:4000", &[json!("qwen3-8")]);
        assert_eq!(
            got,
            "hermes://connect?url=http%3A%2F%2F127.0.0.1%3A4000%2Fv1&token=abc123&label=127&json=%7B%22v%22%3A%201%2C%20%22kind%22%3A%20%22hermes-model%22%2C%20%22url%22%3A%20%22http%3A%2F%2F127.0.0.1%3A4000%2Fv1%22%2C%20%22token%22%3A%20%22abc123%22%2C%20%22label%22%3A%20%22127%22%2C%20%22model%22%3A%20%22qwen3-8%22%7D"
        );
        // '/' is safe in a URL but NOT in quote(safe=''), and the label stops
        // at the first '.' or '/'; an IPv6 host contains neither, so the whole
        // bracketed host becomes the label.
        let got = pair_uri(
            "k",
            "http://[::1]:4000",
            &[Value::Null, json!(""), json!("x")],
        );
        assert_eq!(
            got,
            "hermes://connect?url=http%3A%2F%2F%5B%3A%3A1%5D%3A4000%2Fv1&token=k&label=%5B%3A%3A1%5D%3A4000&json=%7B%22v%22%3A%201%2C%20%22kind%22%3A%20%22hermes-model%22%2C%20%22url%22%3A%20%22http%3A%2F%2F%5B%3A%3A1%5D%3A4000%2Fv1%22%2C%20%22token%22%3A%20%22k%22%2C%20%22label%22%3A%20%22%5B%3A%3A1%5D%3A4000%22%2C%20%22model%22%3A%20%22x%22%7D"
        );
        // json.dumps' default ensure_ascii=True escapes non-ASCII in the json=
        // payload, and quote() then escapes the backslash-u form byte by byte.
        let got = pair_uri(
            "ké",
            "http://ex\u{e4}mple.com:4000/sub",
            &[json!("m\u{f6}del")],
        );
        assert_eq!(
            got,
            "hermes://connect?url=http%3A%2F%2Fex%C3%A4mple.com%3A4000%2Fsub%2Fv1&token=k%C3%A9&label=ex%C3%A4mple&json=%7B%22v%22%3A%201%2C%20%22kind%22%3A%20%22hermes-model%22%2C%20%22url%22%3A%20%22http%3A%2F%2Fex%5Cu00e4mple.com%3A4000%2Fsub%2Fv1%22%2C%20%22token%22%3A%20%22k%5Cu00e9%22%2C%20%22label%22%3A%20%22ex%5Cu00e4mple%22%2C%20%22model%22%3A%20%22m%5Cu00f6del%22%7D"
        );
        // two models, one model, '*' only, and the empty-arg guards
        assert!(
            pair_uri("k", "https://box.tailnet.ts.net", &[json!("a"), json!("b")])
                .contains("%22model%22%3A%20%22%22")
        );
        assert!(pair_uri("k", "https://box.tailnet.ts.net/", &[json!("*")])
            .contains("%22model%22%3A%20%22%22"));
        assert_eq!(pair_uri("", "http://x", &[json!("a")]), "");
        assert_eq!(pair_uri("k", "", &[json!("a")]), "");
    }

    #[test]
    fn mint_payload_rules_match_python() {
        let cases: Vec<(Value, String)> = vec![
            (
                json!({"models": ["x", 5, {"k": 1}, null, true]}),
                "{\"key_alias\": \"a\", \"models\": [\"x\", \"5\", \"{'k': 1}\", \"None\", \"True\"]}".to_string(),
            ),
            (json!({"models": []}), "{\"key_alias\": \"a\"}".to_string()),
            (json!({"models": "notalist"}), "{\"key_alias\": \"a\"}".to_string()),
            (
                json!({"rpm_limit": 300, "tpm_limit": "1000"}),
                "{\"key_alias\": \"a\", \"rpm_limit\": 300}".to_string(),
            ),
            (
                json!({"rpm_limit": true, "tpm_limit": 0}),
                "{\"key_alias\": \"a\"}".to_string(),
            ),
            (
                json!({"rpm_limit": -5, "tpm_limit": 30.7}),
                "{\"key_alias\": \"a\", \"tpm_limit\": 30}".to_string(),
            ),
            (
                json!({"rpm_limit": 1_900_000_000.0}),
                "{\"key_alias\": \"a\", \"rpm_limit\": 1900000000}".to_string(),
            ),
        ];
        for (body, want) in cases {
            assert_eq!(py_dump_flat(&mint_payload(&body, "a")), want, "{body}");
        }
        // models[:40]
        let many: Vec<Value> = (0..45).map(|i| json!(format!("m{i}"))).collect();
        let got = mint_payload(&json!({"models": many}), "a");
        assert_eq!(got["models"].as_array().unwrap().len(), 40);
        assert_eq!(got["models"][39], json!("m39"));
    }

    #[test]
    fn serve_row_prefers_the_target_then_the_port() {
        let port: u16 = 4000;
        assert_eq!(
            pick_serve_url(
                &json!({"serve": [{"target": "http://127.0.0.1:4000", "url": "https://a.ts.net"}]}),
                port
            ),
            "https://a.ts.net"
        );
        assert_eq!(
            pick_serve_url(
                &json!({"serve": [{"target": "http://x", "port": "4000", "url": "https://b.ts.net"}]}),
                port
            ),
            "https://b.ts.net"
        );
        // a numeric port is not the string '4000'
        assert_eq!(
            pick_serve_url(&json!({"serve": [{"port": 4000, "url": "u"}]}), port),
            ""
        );
        // a matched row with no url is still ''
        assert_eq!(
            pick_serve_url(&json!({"serve": [{"target": null, "port": "4000"}]}), port),
            ""
        );
        assert_eq!(pick_serve_url(&json!({"serve": []}), port), "");
        assert_eq!(pick_serve_url(&json!({}), port), "");
    }
}
