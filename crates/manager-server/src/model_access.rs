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

/// Python `str.strip()`'s whitespace set (includes \x1c-\x1f and U+0085, which
/// `char::is_whitespace` misses) — same rule as model_browse.rs:78.
fn py_strip(s: &str) -> &str {
    let is_ws = |c: char| {
        c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c) || c == '\u{85}'
    };
    s.trim_matches(is_ws)
}

/// Python's `repr()` on a JSON value, reached by `str(...)` when the gateway's
/// `detail` is a container — FastAPI answers 422 with `detail` as a LIST OF
/// DICTS, so this is not hypothetical. Rules that matter: `True/False/None`,
/// `1.0` for a whole float, single-quoted strings (double quotes only when the
/// string itself contains a `'` and no `"`), `, ` between items, `: ` between
/// key and value. Python writes a float like `1e+30` in exponent form where
/// Rust's `{}` would not; a LiteLLM admin response has never carried one.
fn py_repr(v: &Value) -> String {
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

/// app.py:7149 `_litellm_admin_api`. `(Ok(body), _)` on a 2xx with a JSON body;
/// `Err(message)` for the three failures, with app.py's wording, because the
/// route hands that string straight to the UI.
///
/// `e.reason` in the HTTPError branch is the response's reason phrase; hyper
/// hands us the standard phrase for the status (`canonical_reason`), which is
/// what LiteLLM's Starlette actually sends. A gateway that invents its own
/// reason phrase would differ — the JSON `detail` is the path that matters and
/// is what LiteLLM always fills.
async fn litellm_admin_api(
    path: &str,
    payload: &Value,
) -> Result<Value, String> {
    let port = ma_port();
    if !port_listening(port) {
        return Err("LiteLLM gateway is not running — start it from the sidebar".into());
    }
    let key = litellm_master_key(&home().join("litellm"));
    let client = match reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(8))
        .build()
    {
        Ok(c) => c,
        Err(_) => return Err(format!("LiteLLM gateway not reachable on port {port}")),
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
        Err(_) => return Err(format!("LiteLLM gateway not reachable on port {port}")),
    };
    let status = resp.status();
    let bytes = match resp.bytes().await {
        Ok(b) => b,
        Err(_) => return Err(format!("LiteLLM gateway not reachable on port {port}")),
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
            // http.client maps an unknown status code to the literal 'Unknown'.
            None => status.canonical_reason().unwrap_or("Unknown").to_string(),
        };
        return Err(format!("gateway refused: {}", py_trunc(&msg, 300)));
    }
    if bytes.is_empty() {
        return Ok(json!({}));
    }
    match serde_json::from_slice::<Value>(&bytes) {
        Ok(v) => Ok(v),
        Err(_) => Ok(json!({})),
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
            Err(err) => {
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
            Some(Value::Object(o)) => o
                .keys()
                .map(|k| Value::String(k.clone()))
                .collect(),
            Some(_) => {
                return local(crate::config_write::crash_envelope("TypeError"))
            }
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
    let model = if ms.len() == 1 { ms[0].clone() } else { String::new() };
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
            Err(err) => {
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
        let plain = resp.get("key").filter(|v| py_truth(v)).map(py_str).unwrap_or_default();
        // This LiteLLM build puts no token hash in the generate response, but
        // the listed hash IS sha256(plaintext) — the UI needs it to address the
        // key afterwards, so app.py derives it when the gateway does not give it.
        let hashed = info
            .get("token")
            .filter(|v| py_truth(v))
            .map(py_str)
            .unwrap_or_else(|| if plain.is_empty() { String::new() } else { sha256_hex(plain.as_bytes()) });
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
            let _ = write_json_atomic_style_io(
                &ma_pair_file(),
                &rec,
                true,
                1,
                true,
            );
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
            let _ = litellm_admin_api("/key/delete", &json!({"keys": [hash.clone()]})).await;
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

#[cfg(test)]
mod tests {
    use super::*;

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
            let m = std::fs::metadata(dir.join("manager.key")).unwrap().permissions().mode();
            assert_eq!(m & 0o777, 0o600, "manager.key mode: {m:o}");
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    // ---- N.2a: the pairing URI, the mint payload, the serve-row pick ----
    // Every expected string below is app.py's own output, captured by running
    // its _ma_pair_uri (copied out of app.py at 7208) and its inline payload
    // rules in a scratch probe, not by hand.

    #[test]
    fn pair_uri_bytes_match_python() {
        let got = pair_uri(
            "abc123",
            "http://127.0.0.1:4000",
            &[json!("qwen3-8")],
        );
        assert_eq!(
            got,
            "hermes://connect?url=http%3A%2F%2F127.0.0.1%3A4000%2Fv1&token=abc123&label=127&json=%7B%22v%22%3A%201%2C%20%22kind%22%3A%20%22hermes-model%22%2C%20%22url%22%3A%20%22http%3A%2F%2F127.0.0.1%3A4000%2Fv1%22%2C%20%22token%22%3A%20%22abc123%22%2C%20%22label%22%3A%20%22127%22%2C%20%22model%22%3A%20%22qwen3-8%22%7D"
        );
        // '/' is safe in a URL but NOT in quote(safe=''), and the label stops
        // at the first '.' or '/'; an IPv6 host contains neither, so the whole
        // bracketed host becomes the label.
        let got = pair_uri("k", "http://[::1]:4000", &[Value::Null, json!(""), json!("x")]);
        assert_eq!(
            got,
            "hermes://connect?url=http%3A%2F%2F%5B%3A%3A1%5D%3A4000%2Fv1&token=k&label=%5B%3A%3A1%5D%3A4000&json=%7B%22v%22%3A%201%2C%20%22kind%22%3A%20%22hermes-model%22%2C%20%22url%22%3A%20%22http%3A%2F%2F%5B%3A%3A1%5D%3A4000%2Fv1%22%2C%20%22token%22%3A%20%22k%22%2C%20%22label%22%3A%20%22%5B%3A%3A1%5D%3A4000%22%2C%20%22model%22%3A%20%22x%22%7D"
        );
        // json.dumps' default ensure_ascii=True escapes non-ASCII in the json=
        // payload, and quote() then escapes the backslash-u form byte by byte.
        let got = pair_uri("ké", "http://ex\u{e4}mple.com:4000/sub", &[json!("m\u{f6}del")]);
        assert_eq!(
            got,
            "hermes://connect?url=http%3A%2F%2Fex%C3%A4mple.com%3A4000%2Fsub%2Fv1&token=k%C3%A9&label=ex%C3%A4mple&json=%7B%22v%22%3A%201%2C%20%22kind%22%3A%20%22hermes-model%22%2C%20%22url%22%3A%20%22http%3A%2F%2Fex%5Cu00e4mple.com%3A4000%2Fsub%2Fv1%22%2C%20%22token%22%3A%20%22k%5Cu00e9%22%2C%20%22label%22%3A%20%22ex%5Cu00e4mple%22%2C%20%22model%22%3A%20%22m%5Cu00f6del%22%7D"
        );
        // two models, one model, '*' only, and the empty-arg guards
        assert!(pair_uri("k", "https://box.tailnet.ts.net", &[json!("a"), json!("b")])
            .contains("%22model%22%3A%20%22%22"));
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
            pick_serve_url(&json!({"serve": [{"target": "http://127.0.0.1:4000", "url": "https://a.ts.net"}]}), port),
            "https://a.ts.net"
        );
        assert_eq!(
            pick_serve_url(&json!({"serve": [{"target": "http://x", "port": "4000", "url": "https://b.ts.net"}]}), port),
            "https://b.ts.net"
        );
        // a numeric port is not the string '4000'
        assert_eq!(pick_serve_url(&json!({"serve": [{"port": 4000, "url": "u"}]}), port), "");
        // a matched row with no url is still ''
        assert_eq!(pick_serve_url(&json!({"serve": [{"target": null, "port": "4000"}]}), port), "");
        assert_eq!(pick_serve_url(&json!({"serve": []}), port), "");
        assert_eq!(pick_serve_url(&json!({}), port), "");
    }
}
