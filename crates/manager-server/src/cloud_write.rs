//! O.1 — the Cloud card's writes: `POST /api/cloud/add|remove|set|chat`
//! (app.py:9995 / 10033 / 10065 / 10112).
//!
//! A cloud endpoint is pure data: one record in `CONFIG_DIR/cloud.json` and an
//! HTTPS call the browser is not allowed to make itself (the key stays here, and
//! provider CORS never applies). Nothing in this family touches SERVICES, the
//! watchdog, the GPU budget or a local process, which is why the whole family
//! lands in one module.
//!
//! Parity notes, in the order they bite:
//!
//! * The file is `json.dumps(endpoints, indent=2) + "\n"`, ensure_ascii left at
//!   its default (True), mode 0600 — NOT the indent=4 style services.json uses,
//!   and NOT sorted: the top level is insertion order (file order as read, new
//!   id appended), and each record is `name, base_url, api_key, model, added,
//!   provider`. `serde_json` is built with `preserve_order`, so the same order
//!   comes back out. app.py's writer is a plain truncating `write_text`
//!   followed by `chmod 600`, and the shell writes IN PLACE the same way
//!   (config_write::write_json_in_place_nl_io) — the atomic writer would change
//!   which failures the store can produce (unwritable file vs unwritable
//!   directory), so the truncate-in-place shape is the parity choice.
//! * `str(x or '')` chains: a falsy posted value (0, "", false, [], {}) becomes
//!   the empty string, and a truthy non-string becomes Python's `str()`.
//!   Truncation is `[:N]` in CHARACTERS, after `.strip()`, except in
//!   `/api/cloud/chat`, where roles/contents truncate WITHOUT stripping.
//! * `model` loses a leading `models/` (Google's list ids carry it) AFTER the
//!   truncation, so a 120-char cut inside the prefix leaves the prefix alone.
//!   Names with meaningful slashes (`meta-llama/…`) stay.
//! * `base_url` validation is `re.match(r'^https?://[^\s/]+', base)` — the
//!   scheme is case-SENSITIVE (`HTTP://x` fails), and at least one character
//!   that is neither `/` nor whitespace has to follow it.
//! * `_cloud_norm_base` strips trailing '/' and appends '/v1' unless the base
//!   already ends in it, so `https://api.x.ai` becomes `https://api.x.ai/v1` and
//!   `https://…/v1beta/openai/v1` is left alone.
//! * The preset (`provider` matching a known id) fills an empty base_url and an
//!   empty NAME (the preset's label, untruncated); the stored `provider` is the
//!   preset id when there is one, otherwise the host lookup — so posting
//!   `provider: "OpenAI "` normalized by `.lower()` picks the preset while a
//!   matching host with an unknown provider still stores `custom`.
//! * The 12-endpoint ceiling counts the records that survive `_cloud_load`'s
//!   filter (a non-dict value in the file is invisible to both sides).
//! * Ordering is the real contract: `add` and `remove` ring the gateway's
//!   routes-changed bell AFTER the save, and `set` rings the harness teardown
//!   bell (`_stop_harness('cloud-<eid>')`) BEFORE the save and even when the
//!   save then fails — the teardown already happened, so replaying a failed
//!   request must not skip it.
//! * `remove` also drops the endpoint's bound Hermes chat profile (it holds the
//!   provider key in `.env` plus the chat history). Best-effort, 30 s ceiling,
//!   every failure swallowed — including the missing-hermes case a Windows or
//!   half-installed box hits.
//! * `chat` trims history HARD: the last 32 posted items, non-dict items
//!   dropped, role `[:16]`, content `[:16000]`, answer content `[:32000]`,
//!   provider error body `[:300]`, exception text `[:200]`. `max_tokens` is
//!   clamped into 1..=8192 and a value Python's `int()` would reject (a word, a
//!   list, NaN) is simply left off.
//! * Provider failures answer 502 with `str(e)` — for a closed port that is
//!   exactly `<urlopen error [Errno 111] Connection refused>`, for a timeout
//!   `timed out`, and for a non-2xx `provider returned HTTP <code>: <body[:300]>`.
//!   A body that is not a JSON object, or a `choices`/`message` that is not a
//!   dict/list, dies inside app.py's own `try` and answers 502 with Python's
//!   attribute/type message, NOT the global crash envelope.
//!
//! The probe cache (`_CLOUD_PROBE_CACHE`, 10 s) and `_CLOUD_PROBE_RUNNING` stay
//! in whatever process answers the probe GET; the writers here only ever
//! *invalidate*, so leaving them alone costs at most 10 s of staleness on the
//! other side.

use axum::extract::State;
use axum::http::StatusCode;
use axum::response::Response;
use axum::routing::post;
use axum::Router;
use serde_json::{json, Map, Value};
use std::path::{Path, PathBuf};

use crate::config_read;
use crate::config_write;
use crate::launcher;
use crate::model_write;
use crate::proxy;
use crate::service_cfg::{posted, py_str_exact, py_truth};
use crate::wall;

const MAX_WRITE_BODY: usize = 4 * 1024 * 1024;

/// `CLOUD_FILE = CONFIG_DIR / 'cloud.json'` (app.py:8972).
const CLOUD_FILE: &str = "cloud.json";
/// `CLOUD_MAX_ENDPOINTS` (app.py:8974).
const CLOUD_MAX_ENDPOINTS: usize = 12;
/// `CHAT_HARNESS_KINDS` (app.py:5081) — shared spelling with the service cards.
const CHAT_HARNESS_KINDS: [&str; 6] =
    ["hermes", "opencode", "openclaw", "openhands", "localai", "litellm"];

/// `CLOUD_PROVIDERS` (app.py:8984) — id, label, base_url, key_page. The label
/// is what `add` stores when the post carries a preset and no name.
/// `model_access.rs` keeps its own id/base list for the router table;
/// `model_access::tests::provider_table_matches_the_writers` pins the two.
pub(crate) const CLOUD_PROVIDERS: [(&str, &str, &str, &str); 10] = [
    (
        "google",
        "Google Gemini",
        "https://generativelanguage.googleapis.com/v1beta/openai/v1",
        "https://aistudio.google.com/api-keys",
    ),
    (
        "openai",
        "OpenAI",
        "https://api.openai.com/v1",
        "https://platform.openai.com/api-keys",
    ),
    (
        "anthropic",
        "Anthropic (Claude)",
        "https://api.anthropic.com/v1",
        "https://console.anthropic.com/settings/keys",
    ),
    (
        "deepseek",
        "DeepSeek",
        "https://api.deepseek.com/v1",
        "https://platform.deepseek.com/api_keys",
    ),
    (
        "xai",
        "xAI (Grok)",
        "https://api.x.ai/v1",
        "https://console.x.ai",
    ),
    (
        "mistral",
        "Mistral",
        "https://api.mistral.ai/v1",
        "https://console.mistral.ai",
    ),
    (
        "groq",
        "Groq",
        "https://api.groq.com/openai/v1",
        "https://console.groq.com/keys",
    ),
    (
        "cerebras",
        "Cerebras",
        "https://api.cerebras.ai/v1",
        "https://cloud.cerebras.ai",
    ),
    (
        "openrouter",
        "OpenRouter",
        "https://openrouter.ai/api/v1",
        "https://openrouter.ai/keys",
    ),
    (
        "together",
        "Together",
        "https://api.together.xyz/v1",
        "https://api.together.xyz/settings/api-keys",
    ),
];

/// The four writes. GETs under `/api/cloud` (the card's list, the probe) stay
/// relayed through the `fallback(api_any)` this router is nested with.
pub fn routes() -> Router<proxy::Proxy> {
    Router::new()
        .route("/add", post(handle_add))
        .route("/remove", post(handle_remove))
        .route("/set", post(handle_set))
        .route("/chat", post(handle_chat))
}

fn cloud_path() -> Option<PathBuf> {
    config_read::paths().config_dir.as_ref().map(|d| d.join(CLOUD_FILE))
}

// ---------------------------------------------------------------------------
// the store: _cloud_load / _cloud_save / _cloud_public
// ---------------------------------------------------------------------------

/// `_cloud_load` (app.py:9026): any read or parse error means `{}`, a parsed
/// non-object means `{}`, and a non-dict VALUE is dropped.
fn cloud_load(path: &Path) -> Value {
    let raw: Value = std::fs::read_to_string(path)
        .ok()
        .and_then(|t| serde_json::from_str(&t).ok())
        .unwrap_or(Value::Null);
    let Some(obj) = raw.as_object() else {
        return Value::Object(Map::new());
    };
    let mut out = Map::new();
    for (k, v) in obj {
        if v.is_object() {
            out.insert(k.clone(), v.clone());
        }
    }
    Value::Object(out)
}

/// `_cloud_save` (app.py:9034): mkdir, `json.dumps(indent=2)` + newline, chmod
/// 600 (the records carry the provider keys).
fn cloud_save(path: &Path, endpoints: &Value) -> Result<(), std::io::Error> {
    // In place, like `_cloud_save`: same bytes (indent=2, ensure_ascii, trailing
    // newline), and the same store we fail to write for.
    config_write::write_json_in_place_nl_io(path, endpoints, 2, true)
}

/// `_cloud_public` (app.py:9112) — the key itself never leaves the backend; the
/// UI gets `has_key` plus a hint that is `…<last 4>` only for a key longer than
/// 4 characters, and the bare word `set` for a short one.
fn cloud_public(eid: &str, ep: &Value) -> Value {
    let key = ep.get("api_key").map(py_str_exact).unwrap_or_default();
    let base_url = ep
        .get("base_url")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    json!({
        "id": eid,
        "name": ep.get("name").map(py_str_exact).unwrap_or_default(),
        "base_url": base_url.clone(),
        "provider": match ep.get("provider") {
            Some(v) if py_truth(v) => py_str_exact(v),
            _ => provider_for(&base_url),
        },
        "model": ep.get("model").map(py_str_exact).unwrap_or_default(),
        "has_key": !key.is_empty(),
        "chat_harness": match ep.get("chat_harness") {
            Some(v) if py_truth(v) => Value::String(py_str_exact(v)),
            _ => Value::String("hermes".into()),
        },
        "key_hint": if key.chars().count() > 4 {
            let n = key.chars().count();
            format!("…{}", key.chars().skip(n - 4).collect::<String>())
        } else if key.is_empty() {
            String::new()
        } else {
            "set".into()
        },
    })
}

/// `_cloud_provider_for` (app.py:9066) — host equality, lower-cased.
fn provider_for(base_url: &str) -> String {
    let host = host_of(base_url);
    for (id, _label, base, _page) in CLOUD_PROVIDERS {
        if host == host_of(base) {
            return id.to_string();
        }
    }
    "custom".to_string()
}

fn host_of(url: &str) -> String {
    url.split("//")
        .last()
        .unwrap_or("")
        .split('/')
        .next()
        .unwrap_or("")
        .to_lowercase()
}

/// `_cloud_norm_base` (app.py:9056).
pub(crate) fn cloud_norm_base(url: &str) -> String {
    let u = py_strip(url).trim_end_matches('/');
    if u.ends_with("/v1") {
        u.to_string()
    } else {
        format!("{u}/v1")
    }
}

/// `re.match(r'^https?://[^\s/]+', base)` — case-sensitive scheme, then one
/// character that is neither `/` nor whitespace.
fn base_ok(base: &str) -> bool {
    let rest = match base.strip_prefix("https://") {
        Some(r) => r,
        None => match base.strip_prefix("http://") {
            Some(r) => r,
            None => return false,
        },
    };
    match rest.chars().next() {
        Some(c) => c != '/' && !py_is_ws(c),
        None => false,
    }
}

/// The preset whose `id` equals the posted provider (already lower-cased).
fn preset_for(provider: &str) -> Option<(String, String)> {
    CLOUD_PROVIDERS
        .iter()
        .find(|(id, _label, _base, _page)| *id == provider)
        .map(|(_id, label, base, _page)| (label.to_string(), base.to_string()))
}

// ---------------------------------------------------------------------------
// python scalar helpers, this family's spelling
// ---------------------------------------------------------------------------

fn py_is_ws(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c) || c == '\u{85}'
}

fn py_strip(s: &str) -> &str {
    s.trim_matches(py_is_ws as fn(char) -> bool)
}

/// `str(data.get(k) or '')` — falsy (including missing) is `""`.
fn py_or_empty(v: Option<&Value>) -> String {
    match v {
        None | Some(Value::Null) => String::new(),
        Some(Value::Bool(false)) => String::new(),
        Some(Value::Number(n)) if n.as_f64() == Some(0.0) => String::new(),
        Some(Value::String(s)) if s.is_empty() => String::new(),
        Some(Value::Array(a)) if a.is_empty() => String::new(),
        Some(Value::Object(o)) if o.is_empty() => String::new(),
        Some(v) => py_str_exact(v),
    }
}

/// `[:N]` on characters, not bytes.
fn py_trunc(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}

/// `str(x or '').strip()[:N]` — what `add` and `set` use for every field.
fn py_field(v: Option<&Value>, n: usize) -> String {
    py_trunc(py_strip(&py_or_empty(v)), n)
}

/// `if model.startswith('models/'): model = model[len('models/'):]`
fn ungoogle_model(model: &str) -> String {
    match model.strip_prefix("models/") {
        Some(rest) => rest.to_string(),
        None => model.to_string(),
    }
}

fn err(msg: impl Into<String>) -> Response {
    config_read::json_status(
        StatusCode::INTERNAL_SERVER_ERROR,
        json!({"success": false, "message": msg.into()}),
    )
}

// ---------------------------------------------------------------------------
// POST /api/cloud/add
// ---------------------------------------------------------------------------

pub(crate) async fn handle_add(State(proxy): State<proxy::Proxy>, req: axum::extract::Request) -> Response {
    let Some(path) = cloud_path() else {
        return config_write::relay_untouched(proxy, req).await;
    };
    wall::serve_local_write_choice_async(proxy, req, MAX_WRITE_BODY, move |body| async move {
        let local = |r: Response| wall::WriteChoice::Local(r);
        let data = posted(&body);
        // `data.get('name')` on a truthy non-dict body is an AttributeError,
        // which app.py's global errorhandler turns into the crash envelope.
        if !data.is_object() {
            return local(config_write::crash_envelope("AttributeError"));
        }
        let mut name = py_field(data.get("name"), 60);
        let mut base = py_field(data.get("base_url"), usize::MAX);
        let provider = py_field(data.get("provider"), usize::MAX).to_lowercase();
        let preset = preset_for(&provider);
        if preset.is_some() && base.is_empty() {
            base = preset.as_ref().unwrap().1.clone();
        }
        if name.is_empty() {
            if let Some(p) = &preset {
                name = p.0.clone(); // the label, NOT truncated at 60
            }
        }
        let key = py_field(data.get("api_key"), 400);
        let model = ungoogle_model(&py_field(data.get("model"), 120));
        if name.is_empty() {
            return local(config_read::json_status(
                StatusCode::BAD_REQUEST,
                json!({"success": false, "message": "name required"}),
            ));
        }
        if !base_ok(&base) {
            return local(config_read::json_status(
                StatusCode::BAD_REQUEST,
                json!({"success": false, "message": "base_url must start with http:// or https://"}),
            ));
        }
        let mut eps = cloud_load(&path);
        let count = eps.as_object().map(|o| o.len()).unwrap_or(0);
        if count >= CLOUD_MAX_ENDPOINTS {
            return local(config_read::json_status(
                StatusCode::BAD_REQUEST,
                json!({"success": false,
                       "message": format!("cloud endpoint limit reached ({CLOUD_MAX_ENDPOINTS})")}),
            ));
        }
        let eid = format!("c{}", token_hex(4));
        let stored_provider = match &preset {
            Some(_) => provider.clone(),
            None => provider_for(&base),
        };
        let mut rec = Map::new();
        rec.insert("name".into(), json!(name));
        rec.insert("base_url".into(), json!(cloud_norm_base(&base)));
        rec.insert("api_key".into(), json!(key));
        rec.insert("model".into(), json!(model));
        rec.insert("added".into(), json!(epoch_seconds()));
        rec.insert("provider".into(), json!(stored_provider));
        eps.as_object_mut().unwrap().insert(eid.clone(), Value::Object(rec));
        if let Err(e) = cloud_save(&path, &eps) {
            return local(err(model_write::py_oserror_str(
                &e,
                &path.to_string_lossy(),
            )));
        }
        // A new endpoint is a new gateway route and a new fallback target for
        // every local one, so the running proxy has to hear about it.
        launcher::ring_routes_changed(&format!("cloud endpoint added: {eid}")).await;
        let record = eps.get(&eid).cloned().unwrap_or(Value::Null);
        local(config_read::json_status(
            StatusCode::OK,
            json!({"success": true, "id": eid, "endpoint": cloud_public(&eid, &record)}),
        ))
    })
    .await
}

// ---------------------------------------------------------------------------
// POST /api/cloud/remove
// ---------------------------------------------------------------------------

pub(crate) async fn handle_remove(State(proxy): State<proxy::Proxy>, req: axum::extract::Request) -> Response {
    let Some(path) = cloud_path() else {
        return config_write::relay_untouched(proxy, req).await;
    };
    wall::serve_local_write_choice_async(proxy, req, MAX_WRITE_BODY, move |body| async move {
        let local = |r: Response| wall::WriteChoice::Local(r);
        let data = posted(&body);
        if !data.is_object() {
            return local(config_write::crash_envelope("AttributeError"));
        }
        let eid = py_or_empty(data.get("id"));
        let mut eps = cloud_load(&path);
        let Some(removed) = eps.as_object_mut().unwrap().remove(&eid) else {
            return local(config_read::json_status(
                StatusCode::NOT_FOUND,
                json!({"success": false, "message": "endpoint not found"}),
            ));
        };
        if let Err(e) = cloud_save(&path, &eps) {
            // The pop is in-memory only, so a failed save leaves the file whole.
            return local(err(model_write::py_oserror_str(
                &e,
                &path.to_string_lossy(),
            )));
        }
        // Mirror card removal: the bound Hermes chat profile holds this
        // provider's key in .env plus its chat history. Best-effort.
        let ps = py_or_empty(removed.get("hermes_profile"));
        let profile = py_strip(&ps).to_string();
        if !profile.is_empty() {
            delete_hermes_profile(&profile).await;
        }
        launcher::ring_routes_changed(&format!("cloud endpoint removed: {eid}")).await;
        local(config_read::json_status(
            StatusCode::OK,
            json!({"success": true}),
        ))
    })
    .await
}

/// `subprocess.run(['hermes','profile','delete',profile,'-y'], capture_output,
/// timeout=30, env=_hermes_env())` inside `except Exception: pass`. The env
/// shim (`_hermes_env`, app.py) puts the Hermes user-bin dir on PATH; the
/// command's own output is discarded either way.
#[cfg(unix)]
async fn delete_hermes_profile(profile: &str) {
    let profile = profile.to_string();
    // Off the runtime: the CLI call is a blocking subprocess with its own
    // 30 s ceiling (app.py's subprocess.run(timeout=30)).
    let res = tokio::task::spawn_blocking(move || {
        crate::hermes_cli_write::cli(
            "hermes",
            &["profile", "delete", &profile, "-y"],
            30,
            &crate::hermes_profile::hermes_env(),
        )
    })
    .await;
    if let Err(e) = res {
        eprintln!("cloud remove: profile teardown join failed: {e}");
    }
}

/// Windows has no `hermes` CLI to shell out to (the profile module is
/// unix-only), and app.py's teardown is swallowed by `except Exception` there
/// too — the whole call is skipped, which is what the backend does when the
/// binary is missing.
#[cfg(not(unix))]
async fn delete_hermes_profile(_profile: &str) {}

// ---------------------------------------------------------------------------
// POST /api/cloud/set
// ---------------------------------------------------------------------------

pub(crate) async fn handle_set(State(proxy): State<proxy::Proxy>, req: axum::extract::Request) -> Response {
    let Some(path) = cloud_path() else {
        return config_write::relay_untouched(proxy, req).await;
    };
    wall::serve_local_write_choice_async(proxy, req, MAX_WRITE_BODY, move |body| async move {
        let local = |r: Response| wall::WriteChoice::Local(r);
        let data = posted(&body);
        if !data.is_object() {
            return local(config_write::crash_envelope("AttributeError"));
        }
        let eid = py_or_empty(data.get("id"));
        let mut eps = cloud_load(&path);
        if eps.get(&eid).map(|v| !v.is_object()).unwrap_or(true) {
            return local(config_read::json_status(
                StatusCode::NOT_FOUND,
                json!({"success": false, "message": "endpoint not found"}),
            ));
        }
        // `data.get('model') is not None`: a posted null (or no key) leaves the
        // stored model alone; "" clears it.
        let model_patch: Option<String> = match data.get("model") {
            None | Some(Value::Null) => None,
            Some(_) => Some(ungoogle_model(&py_field(data.get("model"), 120))),
        };
        // `str(data.get('harness') or 'hermes')` — no strip; a truthy
        // non-string keeps its Python repr for the 400 message.
        let harness: Option<String> = match data.get("harness") {
            None | Some(Value::Null) => None,
            Some(v) => Some(match py_truth(v) {
                true => py_str_exact(v),
                false => "hermes".to_string(),
            }),
        };
        if let Some(kind) = &harness {
            if !CHAT_HARNESS_KINDS.contains(&kind.as_str()) {
                return local(config_read::json_status(
                    StatusCode::BAD_REQUEST,
                    json!({"success": false, "message": format!("Unknown harness: {kind}")}),
                ));
            }
            // app.py tears the harness down BEFORE the file changes, so the
            // teardown sees the card's OLD frontend (localai's proxy yaml,
            // openhands' agent stack). Ringing after the save would leak one.
            launcher::ring_stop_harness(&format!("cloud-{eid}")).await;
        }
        let card = eps.get_mut(&eid).unwrap();
        if let Some(m) = model_patch {
            card["model"] = json!(m);
        }
        if let Some(kind) = harness {
            if kind == "hermes" {
                // hermes is what the record remembers by NOT having the key.
                if let Some(obj) = card.as_object_mut() {
                    obj.remove("chat_harness");
                }
            } else {
                card["chat_harness"] = json!(kind);
            }
        }
        if let Err(e) = cloud_save(&path, &eps) {
            return local(err(model_write::py_oserror_str(
                &e,
                &path.to_string_lossy(),
            )));
        }
        let ep = eps.get(&eid).cloned().unwrap_or(Value::Null);
        local(config_read::json_status(
            StatusCode::OK,
            json!({"success": true, "endpoint": cloud_public(&eid, &ep)}),
        ))
    })
    .await
}

// ---------------------------------------------------------------------------
// POST /api/cloud/chat
// ---------------------------------------------------------------------------

pub(crate) async fn handle_chat(State(proxy): State<proxy::Proxy>, req: axum::extract::Request) -> Response {
    let Some(path) = cloud_path() else {
        return config_write::relay_untouched(proxy, req).await;
    };
    wall::serve_local_write_choice_async(proxy, req, MAX_WRITE_BODY, move |body| async move {
        let local = |r: Response| wall::WriteChoice::Local(r);
        let data = posted(&body);
        if !data.is_object() {
            return local(config_write::crash_envelope("AttributeError"));
        }
        let eid = py_or_empty(data.get("id"));
        let eps = cloud_load(&path);
        let Some(ep) = eps.get(&eid) else {
            return local(config_read::json_status(
                StatusCode::NOT_FOUND,
                json!({"success": false, "message": "endpoint not found"}),
            ));
        };
        let raw = match data.get("messages") {
            Some(Value::Array(a)) if !a.is_empty() => a.clone(),
            _ => {
                return local(config_read::json_status(
                    StatusCode::BAD_REQUEST,
                    json!({"success": false, "message": "messages required"}),
                ))
            }
        };
        // `raw_msgs[-32:]`, then non-dict items are dropped.
        let msgs: Vec<Value> = raw
            .iter()
            .rev()
            .take(32)
            .collect::<Vec<_>>()
            .into_iter()
            .rev()
            .filter_map(|m| m.as_object().cloned())
            .map(|m| {
                json!({
                    "role": py_trunc(&py_or_empty_or(m.get("role"), "user"), 16),
                    "content": py_trunc(&py_or_empty(m.get("content")), 16000),
                })
            })
            .collect();
        let model = py_trunc(
            &py_strip(&py_or_empty(
                data.get("model").filter(|v| py_truth(v)).or_else(|| {
                    ep.get("model").filter(|v| py_truth(v))
                }),
            )),
            160,
        );
        if model.is_empty() {
            return local(config_read::json_status(
                StatusCode::BAD_REQUEST,
                json!({"success": false,
                       "message": "no model chosen — pick one (the endpoint advertises none if the probe failed)"}),
            ));
        }
        let mut payload = Map::new();
        payload.insert("model".into(), json!(model.clone()));
        payload.insert("messages".into(), Value::Array(msgs));
        if let Some(mt) = data.get("max_tokens").filter(|v| py_truth(v)) {
            if let Some(n) = py_int(mt) {
                payload.insert("max_tokens".into(), json!(n.clamp(1, 8192)));
            }
        }
        let url = format!(
            "{}{}",
            py_or_empty(ep.get("base_url")),
            "/chat/completions"
        );
        local(
            chat_upstream(
                &url,
                py_or_empty(ep.get("api_key")),
                payload,
                &model,
            )
            .await,
        )
    })
    .await
}

/// `str(x or 'user')` for the role: a falsy role becomes 'user'.
fn py_or_empty_or(v: Option<&Value>, dflt: &str) -> String {
    let s = py_or_empty(v);
    if s.is_empty() {
        dflt.to_string()
    } else {
        s
    }
}

/// `int(x)` with the `except (TypeError, ValueError): pass` caller. Floats
/// truncate toward zero, numeric strings parse, everything else is `None`.
fn py_int(v: &Value) -> Option<i64> {
    match v {
        Value::Bool(b) => Some(if *b { 1 } else { 0 }),
        Value::Number(n) => n.as_f64().map(|f| f.trunc() as i64),
        Value::String(s) => {
            let t = py_strip(s);
            t.parse::<i64>().ok().or_else(|| {
                t.parse::<f64>()
                    .ok()
                    .filter(|f| f.is_finite())
                    .map(|f| f.trunc() as i64)
            })
        }
        _ => None,
    }
}

/// The upstream call and app.py's three answer shapes.
async fn chat_upstream(
    url: &str,
    api_key: String,
    payload: Map<String, Value>,
    model: &str,
) -> Response {
    let client = match reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(90))
        .build()
    {
        Ok(c) => c,
        Err(e) => return provider_error(&e.to_string()),
    };
    let mut req = client
        .post(url)
        .header("Content-Type", "application/json")
        .body(serde_json::Value::Object(payload).to_string());
    if !api_key.is_empty() {
        req = req.header("Authorization", format!("Bearer {api_key}"));
    }
    let resp = match req.send().await {
        Ok(r) => r,
        Err(e) => {
            // urlopen's own words, since the message reaches the UI verbatim.
            if e.is_timeout() {
                return provider_error("timed out");
            }
            if e.is_connect() {
                return provider_error("<urlopen error [Errno 111] Connection refused>");
            }
            return provider_error(&e.to_string());
        }
    };
    let status = resp.status();
    let bytes = match resp.bytes().await {
        Ok(b) => b,
        Err(e) => return provider_error(&e.to_string()),
    };
    if !status.is_success() {
        // `except urllib.error.HTTPError`: the provider's body, 300 chars.
        let body = py_trunc(&String::from_utf8_lossy(&bytes), 300);
        return config_read::json_status(
            StatusCode::BAD_GATEWAY,
            json!({"success": false,
                   "message": format!("provider returned HTTP {}: {}", status.as_u16(), body)}),
        );
    }
    let out: Value = match serde_json::from_slice(&bytes) {
        Ok(v) => v,
        // `json.loads` in the try block, so a non-JSON body is Python's decode
        // message in a 502, not a crash.
        Err(_) => return provider_error("Expecting value: line 1 column 1 (char 0)"),
    };
    let choice = match first_choice(&out) {
        Ok(c) => c,
        Err(msg) => return provider_error(&msg),
    };
    // The first thing app.py does with the choice is `choice.get('message')`,
    // so a non-dict choice (`choices: ["x"]`, or a string indexed to a char)
    // answers 502 with Python's attribute message.
    if !choice.is_object() {
        return provider_error(&format!(
            "'{}' object has no attribute 'get'",
            py_type_name(&choice)
        ));
    }
    // `content = ((choice.get('message') or {}).get('content'))`: a truthy
    // non-dict message raises AttributeError inside app.py's try, so it answers
    // 502 with Python's attribute message rather than the crash envelope.
    let message = choice.get("message");
    if message
        .as_ref()
        .map(|v| py_truth(v) && !v.is_object())
        .unwrap_or(false)
    {
        return provider_error(&format!(
            "'{}' object has no attribute 'get'",
            py_type_name(message.unwrap())
        ));
    }
    // `if content is None: content = choice.get('text') or ''` — only a MISSING
    // content falls through to 'text'; "" or 0 stays as the answer.
    let content = match message.and_then(|m| m.get("content")) {
        Some(v) if !v.is_null() => py_str_exact(v),
        _ => match choice.get("text") {
            Some(t) if py_truth(t) => py_str_exact(t),
            _ => String::new(),
        },
    };
    config_read::json_status(
        StatusCode::OK,
        json!({
            "success": true,
            "content": py_trunc(&content, 32000),
            // The provider's own model name, or the one we asked for.
            "model": match out.get("model") {
                Some(v) if py_truth(v) => Value::String(py_str_exact(v)),
                _ => json!(model),
            },
            "usage": match out.get("usage") {
                Some(v) if py_truth(v) => v.clone(),
                _ => json!({}),
            },
            "finish_reason": match choice.get("finish_reason") {
                Some(v) if py_truth(v) => Value::String(py_str_exact(v)),
                _ => Value::String(String::new()),
            },
        }),
    )
}

/// `(out.get('choices') or [{}])[0]` — including the exceptions Python raises
/// when `choices` is a truthy non-list, since they land in the 502 message.
fn first_choice(out: &Value) -> Result<Value, String> {
    let obj = match out.as_object() {
        Some(o) => o,
        None => {
            return Err(format!(
                "'{}' object has no attribute 'get'",
                py_type_name(out)
            ))
        }
    };
    let picked = match obj.get("choices").filter(|v| py_truth(v)) {
        None => return Ok(json!({})),
        Some(Value::Array(a)) if a.is_empty() => return Ok(json!({})),
        Some(Value::Array(a)) => a[0].clone(),
        // A truthy string indexes to its first character; the .get() on it then
        // raises, which the caller turns into the 502.
        Some(Value::String(s)) => {
            Value::String(s.chars().next().unwrap_or_default().to_string())
        }
        Some(Value::Object(_)) => {
            // A JSON object's keys are strings, so `[0]` is always KeyError(0),
            // whose str() is "0".
            return Err("0".to_string());
        }
        Some(other) => {
            return Err(format!("'{}' object is not subscriptable", py_type_name(other)))
        }
    };
    Ok(picked)
}

fn py_type_name(v: &Value) -> &'static str {
    match v {
        Value::Null => "NoneType",
        Value::Bool(_) => "bool",
        Value::Number(n) => {
            if n.is_i64() || n.is_u64() {
                "int"
            } else {
                "float"
            }
        }
        Value::String(_) => "str",
        Value::Array(_) => "list",
        Value::Object(_) => "dict",
    }
}

fn provider_error(msg: &str) -> Response {
    config_read::json_status(
        StatusCode::BAD_GATEWAY,
        json!({"success": false, "message": py_trunc(msg, 200)}),
    )
}

// ---------------------------------------------------------------------------
// misc
// ---------------------------------------------------------------------------

/// `'c' + os.urandom(4).hex()`.
fn token_hex(n: usize) -> String {
    let mut bytes = [0u8; 8];
    let n = n.min(8);
    if getrandom::fill(&mut bytes[..n]).is_err() {
        // No CSPRNG: nothing to mint, and app.py would have raised too.
        return String::new();
    }
    bytes[..n].iter().map(|b| format!("{b:02x}")).collect()
}

/// `time.time()`, in the seconds-since-epoch float Python writes into the file.
fn epoch_seconds() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

// ---------------------------------------------------------------------------
// unit tests: the rules that only bite on an edge case
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn norm_base_matches_python() {
        // `_cloud_norm_base`: strip trailing slashes, add /v1 unless it is there.
        assert_eq!(cloud_norm_base("https://api.x.ai"), "https://api.x.ai/v1");
        assert_eq!(cloud_norm_base("https://api.x.ai/"), "https://api.x.ai/v1");
        assert_eq!(cloud_norm_base("https://a.ai/v1/"), "https://a.ai/v1");
        assert_eq!(
            cloud_norm_base("  https://gen.ai/v1beta/openai/v1  "),
            "https://gen.ai/v1beta/openai/v1"
        );
        // A bare '/v1' suffix in the middle of the path is NOT the end.
        assert_eq!(cloud_norm_base("https://a.ai/v1/models"), "https://a.ai/v1/models/v1");
    }

    #[test]
    fn provider_host_match() {
        assert_eq!(provider_for("https://api.openai.com/v1"), "openai");
        assert_eq!(provider_for("https://API.OpenAI.com/anything"), "openai");
        assert_eq!(provider_for("https://api.openai.co/v1"), "custom");
        assert_eq!(provider_for(""), "custom");
        assert_eq!(provider_for("//api.x.ai/v1"), "xai");
        assert_eq!(
            provider_for("https://generativelanguage.googleapis.com/v1beta/openai/v1"),
            "google"
        );
    }

    #[test]
    fn base_validation_is_the_python_regex() {
        assert!(base_ok("http://a"));
        assert!(base_ok("https://a/b"));
        assert!(base_ok("https://a?v=1"));
        // The regex is case-sensitive on the scheme.
        assert!(!base_ok("HTTPS://a"));
        assert!(!base_ok("https:/a"));
        assert!(!base_ok("https://"));
        assert!(!base_ok("https:///a"));
        // `[^\s/]` rejects whitespace straight after the scheme.
        assert!(!base_ok("https:// a"));
    }

    #[test]
    fn truncation_counts_characters() {
        assert_eq!(py_field(Some(&json!("émoji ✓ name")), 5), "émoji");
        assert_eq!(py_field(Some(&json!("  padded  ")), 60), "padded");
        assert_eq!(py_field(Some(&json!(0)), 60), "");
        assert_eq!(py_field(Some(&json!(false)), 60), "");
        assert_eq!(py_field(Some(&json!([])), 60), "");
        assert_eq!(py_field(Some(&json!({})), 60), "");
        // A truthy non-string reaches str(), exactly like Python.
        assert_eq!(py_field(Some(&json!(12)), 60), "12");
        assert_eq!(py_field(Some(&json!(null)), 60), "");
    }

    #[test]
    fn models_prefix_strips_only_after_the_cut() {
        assert_eq!(ungoogle_model("models/gemini-3"), "gemini-3");
        assert_eq!(ungoogle_model("meta-llama/llama-3"), "meta-llama/llama-3");
        // A [:120] cut that lands inside the prefix leaves it alone.
        assert_eq!(ungoogle_model("models"), "models");
        assert_eq!(ungoogle_model("model"), "model");
    }

    #[test]
    fn public_shape_and_key_hint() {
        let ep = json!({"name": "g", "base_url": "https://api.openai.com/v1",
                        "api_key": "sk-secret987", "model": "gpt"});
        let p = cloud_public("c1", &ep);
        assert_eq!(p["has_key"], json!(true));
        assert_eq!(p["key_hint"], json!("…t987"));
        assert_eq!(p["provider"], json!("openai"));
        assert_eq!(p["chat_harness"], json!("hermes"));
        assert_eq!(p["id"], json!("c1"));
        // Short keys are 'set', never a hint that leaks most of the key.
        assert_eq!(cloud_public("c", &json!({"api_key": "abcd"}))["key_hint"], json!("set"));
        assert_eq!(cloud_public("c", &json!({"api_key": "abcde"}))["key_hint"], json!("…bcde"));
        assert_eq!(cloud_public("c", &json!({}))["key_hint"], json!(""));
        assert_eq!(cloud_public("c", &json!({}))["has_key"], json!(false));
        // A unicode key's hint is 4 CHARACTERS.
        assert_eq!(
            cloud_public("c", &json!({"api_key": "key-✓✓✓✓"}))["key_hint"],
            json!("…✓✓✓✓")
        );
        // A stored provider of "" falls back to the host lookup.
        assert_eq!(
            cloud_public("c", &json!({"provider": "", "base_url": "https://api.groq.com/x"}))["provider"],
            json!("groq")
        );
    }

    #[test]
    fn load_drops_broken_records() {
        let dir = std::env::temp_dir().join(format!("cloudload-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("cloud.json");
        std::fs::write(&path, "{\"a\": {\"name\": \"x\"}, \"b\": 5, \"c\": null}").unwrap();
        let got = cloud_load(&path);
        assert_eq!(got.as_object().unwrap().len(), 1);
        assert!(got.get("a").is_some());
        std::fs::write(&path, "[1,2]").unwrap();
        assert_eq!(cloud_load(&path), json!({}));
        std::fs::write(&path, "not json").unwrap();
        assert_eq!(cloud_load(&path), json!({}));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn saved_bytes_are_python_indent2_in_insertion_order() {
        let dir = std::env::temp_dir().join(format!("cloudsave-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("cloud.json");
        let mut m = Map::new();
        // Insertion order, NOT sorted: 'z' before 'a' stays that way on disk.
        m.insert("z1".into(), json!({"name": "z"}));
        m.insert("a2".into(), json!({"name": "a"}));
        cloud_save(&path, &Value::Object(m)).unwrap();
        let text = std::fs::read_to_string(&path).unwrap();
        assert_eq!(
            text,
            "{\n  \"z1\": {\n    \"name\": \"z\"\n  },\n  \"a2\": {\n    \"name\": \"a\"\n  }\n}\n"
        );
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(
                std::fs::metadata(&path).unwrap().permissions().mode() & 0o777,
                0o600
            );
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn harness_field_reuses_the_service_spelling() {
        assert!(CHAT_HARNESS_KINDS.contains(&"hermes"));
        assert!(!CHAT_HARNESS_KINDS.contains(&"Hermes"));
    }

    #[test]
    fn max_tokens_coercion_matches_int() {
        assert_eq!(py_int(&json!(12000)), Some(12000));
        assert_eq!(py_int(&json!("512")), Some(512));
        assert_eq!(py_int(&json!(" 512 ")), Some(512));
        assert_eq!(py_int(&json!(48.9)), Some(48));
        assert_eq!(py_int(&json!(-48.9)), Some(-48));
        assert_eq!(py_int(&json!(true)), Some(1));
        assert_eq!(py_int(&json!("1e3")), Some(1000));
        assert_eq!(py_int(&json!("nano")), None);
        assert_eq!(py_int(&json!([])), None);
        assert_eq!(py_int(&json!({})), None);
    }

    #[test]
    fn role_defaults_but_content_does_not() {
        assert_eq!(py_or_empty_or(None, "user"), "user");
        assert_eq!(py_or_empty_or(Some(&json!("")), "user"), "user");
        assert_eq!(py_or_empty_or(Some(&json!(0)), "user"), "user");
        assert_eq!(py_or_empty_or(Some(&json!("system")), "user"), "system");
        // 0 is falsy in Python, so a numeric 0 content becomes '' — the
        // `or ''` in `str(m.get('content') or '')` swallows it.
        assert_eq!(py_or_empty(Some(&json!(0))), "");
        assert_eq!(py_or_empty(Some(&json!(7))), "7");
        assert_eq!(py_or_empty(Some(&json!("0"))), "0");
    }

    #[test]
    fn non_json_answer_carries_pythons_decode_message() {
        let r = provider_error("Expecting value: line 1 column 1 (char 0)");
        assert_eq!(r.status(), StatusCode::BAD_GATEWAY);
    }

    #[test]
    fn choices_edge_cases_answer_like_python() {
        assert_eq!(first_choice(&json!({})).unwrap(), json!({}));
        assert_eq!(first_choice(&json!({"choices": []})).unwrap(), json!({}));
        assert_eq!(first_choice(&json!({"choices": null})).unwrap(), json!({}));
        assert_eq!(first_choice(&json!({"choices": [{"a": 1}]})).unwrap(), json!({"a": 1}));
        assert_eq!(first_choice(&json!({"choices": {"a": 1}})).unwrap_err(), "0");
        assert_eq!(
            first_choice(&json!({"choices": 5})).unwrap_err(),
            "'int' object is not subscriptable"
        );
        assert_eq!(
            first_choice(&json!([1])).unwrap_err(),
            "'list' object has no attribute 'get'"
        );
    }

    #[test]
    fn token_ids_are_python_shaped() {
        let t = token_hex(4);
        assert_eq!(t.len(), 8);
        assert!(t.chars().all(|c| c.is_ascii_hexdigit()));
        assert_ne!(token_hex(4), token_hex(4));
    }
}
