//! Phase E.2 — the eight per-card config writes.
//!
//! All eight follow the same shape in app.py: 404 if the key is not a card,
//! then edit one card inside `SERVICES`, then `save_services_config()`
//! (app.py:1425) which rewrites the WHOLE `services.json` atomically and
//! owner-only (it holds every card's api_key). The routes differ only in what
//! they change and what they say back:
//!
//!   POST /api/service/<key>/settings          restart_on_crash           (app.py:9951)
//!   POST /api/service/<key>/vram              gpu_memory_utilization     (app.py:1688)
//!   POST /api/service/<key>/max-model-len     max_model_len              (app.py:1755)
//!   POST /api/service/<key>/kv-cache          loader-specific KV param   (app.py:1979)
//!   POST /api/service/<key>/cpu-offload       cpu_offload_gb (vLLM)      (app.py:2009)
//!   POST /api/service/<key>/strata-params     the Strata knobs           (app.py:2297)
//!   POST /api/service/<key>/reset-params      clear RESET_PARAM_KEYS     (app.py:2119)
//!   POST /api/service/<key>/config            replace default_params     (app.py:1666)
//!
//! Three things this has to get right, because a second process (Flask) owns
//! the same file:
//!
//! * **Everything not touched survives.** The write rewrites the file, so a
//!   field the shell does not model (api_key, gpus, a future key) must come
//!   back out byte-equivalent. The edit is therefore done *in place on the
//!   parsed file*, not by rebuilding a card from the fields we know about.
//! * **Key order survives too.** Python dumps dict insertion order; if the
//!   shell's map sorted, every write would reshuffle the whole file (and the
//!   diff of the next backup with it). `serde_json`'s `preserve_order` feature
//!   makes its map an insertion-ordered map, so the file keeps the order Flask
//!   wrote. Response bytes are unaffected: `flask_json` sorts keys explicitly,
//!   the way `jsonify` does.
//! * **Python's coercion, not Rust's.** `int(mml)` accepts `"4096"`, `True`
//!   and `4096.7` (truncating the float) and rejects `"4096.5"`; `float("1e3")`
//!   is fine. Validation branches that get this wrong answer 400 where app.py
//!   answers 200, which is the kind of break that only shows up when someone
//!   types a value into the card.
//!
//! Writes go through `wall::serve_local_write`, so the gate runs before the
//! disk is touched. There is no lock: app.py has none either (its own writes
//! race the same way), and last-writer-wins on a whole-file rename is the
//! behavior both sides already have.

use axum::extract::{Path as AxPath, State};
use axum::http::StatusCode;
use axum::response::Response;
use serde_json::{json, Map, Value};
use std::path::Path;

use crate::config_read;
use crate::config_write::write_json_atomic;
use crate::loader_perf_gen::{loader_perf, PerfPreset};
use crate::proxy;
use crate::wall;

const MAX_WRITE_BODY: usize = 4 * 1024 * 1024;

/// app.py:1964 KV_QUANT_MAP / app.py:1976 KV_QUANT_PARAM. The order of the
/// allowed list is part of the 400 message, and the loader's own vocabulary is
/// what lands in the file.
const KV_QUANT: &[(&str, &[(&str, &str)], &str)] = &[
    ("vllm", &[("fp8", "fp8"), ("fp4", "fp4")], "kv_cache"),
    ("paiton", &[("fp8", "fp8"), ("fp4", "kv4")], "kv_cache"),
    (
        "lmstudio",
        &[("fp8", "q8_0"), ("fp4", "q4_0"), ("auto", "auto")],
        "kv_cache_quant",
    ),
    (
        "llama_cpp",
        &[
            ("f16", "f16"),
            ("q8_0", "q8_0"),
            ("q5_0", "q5_0"),
            ("q4_0", "q4_0"),
        ],
        "kv_cache_type",
    ),
    (
        "strata",
        &[("int8", "int8"), ("q4_0", "q4_0"), ("k8v4", "k8v4"), ("fp16", "fp16")],
        "kv",
    ),
];

/// app.py:2051 RESET_PARAM_KEYS — what the card's 'Defaults' button clears.
const RESET_PARAM_KEYS: &[&str] = &[
    "gpu_memory_utilization",
    "max_model_len",
    "context_length",
    "kv_cache",
    "kv_cache_quant",
    "kv_cache_type",
    "kv",
    "dtype",
    "cpu_offload_gb",
    "max_num_seqs",
    "perf_preset",
    "ram_budget_gib",
    "ram_keep_gib",
    "kv_resident_cells",
    "pool_workers",
    "vram_reserve_mib",
    "vram_reserve_cards",
    "vision",
    "drafting",
    "tune",
    "parallel",
];

/// app.py:2282 STRATA_NUMBER_PARAMS (name -> min, max).
const STRATA_NUMBER: &[(&str, i64, i64)] = &[
    ("ram_budget_gib", 1, 512),
    ("ram_keep_gib", 1, 128),
    ("kv_resident_cells", 1024, 1048576),
    ("pool_workers", 1, 64),
    ("vram_reserve_mib", 1, 16384),
];

/// app.py:2290 STRATA_SELECT_PARAMS (allowed tuples, in the order they are
/// listed in the 400 message).
const STRATA_SELECT: &[(&str, &[&str])] = &[
    ("vision", &["on", "off", "gpu", "cpu"]),
    ("drafting", &["auto", "mtp", "dflash2", "off"]),
    ("tune", &["auto", "quick", "thorough", "skip"]),
];

// ---------------------------------------------------------------------------
// python coercion
// ---------------------------------------------------------------------------

/// `int(x)`: bools count, floats truncate, strings must be bare integers
/// (`int("4096")` yes, `int("4096.5")` no), anything else raises.
fn py_int(v: &Value) -> Option<i64> {
    match v {
        Value::Bool(b) => Some(if *b { 1 } else { 0 }),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                Some(i)
            } else {
                n.as_f64().map(|f| f.trunc() as i64)
            }
        }
        Value::String(s) => {
            let t = s.trim();
            if t.parse::<i64>().is_ok() {
                t.parse::<i64>().ok()
            } else {
                // Python's int() rejects a decimal string outright.
                None
            }
        }
        _ => None,
    }
}

/// `float(x)`: bools count, numbers pass, strings may be decimal or exponent.
pub(crate) fn py_float(v: &Value) -> Option<f64> {
    match v {
        Value::Bool(b) => Some(if *b { 1.0 } else { 0.0 }),
        Value::Number(n) => n.as_f64(),
        Value::String(s) => s.trim().parse::<f64>().ok(),
        _ => None,
    }
}

/// `bool(x)`: null, false, 0, 0.0, "", [] and {} are false; everything else
/// is true. Empty list and empty object matter -- the card posts those for
/// 'no selection' and Python stores False, not True.
pub(crate) fn py_truth(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64() != Some(0.0),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// `str(x)` exactly: no strip, no lower. The kv-cache route compares this
/// against its allowed list without normalizing, so 'FP8' is a 400 there even
/// though 'fp8' is accepted. Booleans render the way python's str() does
/// ('True'/'False') — the perf-preset route stores the stringified id, so a
/// bool element in the posted list has to come out with python's spelling.
pub(crate) fn py_str_exact(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Bool(b) => (if *b { "True" } else { "False" }).to_string(),
        Value::Number(n) => n.to_string(),
        Value::Null => "None".to_string(),
        other => other.to_string(),
    }
}

/// `str(x).strip().lower()` for the scalar types a card can post.
fn py_str_lower(v: &Value) -> String {
    match v {
        Value::String(s) => s.trim().to_lowercase(),
        Value::Bool(b) => (if *b { "true" } else { "false" }).to_string(),
        Value::Number(n) => n.to_string(),
        Value::Null => "none".to_string(),
        other => other.to_string(),
    }
}

fn flask_err(status: StatusCode, message: &str) -> (StatusCode, Value) {
    (status, json!({"success": false, "message": message}))
}

// ---------------------------------------------------------------------------
// read the file, edit one card, write the file back
// ---------------------------------------------------------------------------

/// The card being edited plus the file it came from. `params` is the card's
/// `default_params` object (a fresh empty map when the card has none, matching
/// `service.get('default_params', {}) or {}`); the caller mutates it and it is
/// written back under that key.
struct Card<'a> {
    card: &'a mut Map<String, Value>,
    params: Map<String, Value>,
    /// Whether this route writes `default_params` back at all. Seven of the
    /// eight do — `SERVICES[key]['default_params'] = default_params` on their
    /// success path, even when the set comes out empty (a card that never had
    /// one gains `"default_params": {}`, which is what app.py writes). The
    /// eighth, /settings, never touches it: adding an empty one there would be
    /// a field the backend does not write.
    keep_params: bool,
}

impl Card<'_> {
    fn loader(&self) -> String {
        // `SERVICES[key].get('loader') or 'vllm'`
        self.card
            .get("loader")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .unwrap_or("vllm")
            .to_string()
    }
    fn keep_params(&mut self) {
        self.keep_params = true;
    }
    fn set_params(self) {
        self.card.insert("default_params".into(), Value::Object(self.params));
    }
}

/// `data = request.get_json(silent=True) or {}` — parse failure reads as
/// None, and None AND every falsy JSON value fold into `{}` (0, "", [], {}
/// all die to `or {}`). A TRUTHY non-dict (non-empty list/str/number/true)
/// survives as itself, and every route except reset-params then crashes on
/// `data.get(...)` — an AttributeError the global errorhandler answers as a
/// 500 envelope. edit_card enforces that after the 404 card check.
pub(crate) fn posted(body: &[u8]) -> Value {
    let v = serde_json::from_slice(body).unwrap_or(Value::Object(Map::new()));
    if py_truth(&v) {
        v
    } else {
        Value::Object(Map::new())
    }
}

/// Load services.json, find the card, run `edit`, write the whole file back
/// owner-only. `skip_write` in the Ok payload means app.py answered 200
/// without calling save_services_config() (the 'nothing to do' paths).
///
/// The file is re-read for every write on purpose: the shell does not keep a
/// copy of SERVICES, so it cannot serve a stale one after Flask has written.
fn edit_card(
    services_path: &Path,
    key: &str,
    body: &[u8],
    reads_body: bool,
    edit: impl FnOnce(&Value, &mut Card) -> Result<(Value, bool), (StatusCode, Value)>,
) -> Response {
    let text = match std::fs::read_to_string(services_path) {
        Ok(t) => t,
        // No services.json: app.py's SERVICES is empty at startup, so every
        // card lookup 404s. Reading a missing file is not a 500.
        Err(_) => {
            return config_read::json_status(
                StatusCode::NOT_FOUND,
                json!({"success": false, "message": "Service not found"}),
            )
        }
    };
    let mut services: Value = match serde_json::from_str(&text) {
        Ok(v) => v,
        Err(e) => {
            return config_read::json_status(
                StatusCode::INTERNAL_SERVER_ERROR,
                json!({"success": false, "message": format!("services.json: {e}")}),
            )
        }
    };
    let data = posted(body);
    let top = match services.as_object_mut() {
        Some(top) => top,
        None => {
            return config_read::json_status(
                StatusCode::NOT_FOUND,
                json!({"success": false, "message": "Service not found"}),
            )
        }
    };
    let card = match top.get_mut(key).and_then(|v| v.as_object_mut()) {
        Some(c) => c,
        None => {
            return config_read::json_status(
                StatusCode::NOT_FOUND,
                json!({"success": false, "message": "Service not found"}),
            )
        }
    };
    // The 404 arm ran first (app.py checks `service_key in SERVICES` before
    // get_json), then every route except reset-params hits `data.get(...)` on
    // a truthy non-dict body: AttributeError, and the global errorhandler's
    // 500 envelope answers it. Nothing has been mutated yet either way.
    if reads_body && !data.is_object() {
        return crate::config_write::crash_envelope("AttributeError");
    }
    let params = card
        .get("default_params")
        .and_then(|v| v.as_object())
        .cloned()
        .unwrap_or_default();
    let mut cardref = Card { card, params, keep_params: false };
    let (payload, skip_write) = match edit(&data, &mut cardref) {
        Ok(v) => v,
        Err((status, body)) => return config_read::json_status(status, body),
    };
    if !skip_write {
        if cardref.keep_params {
            cardref.set_params();
        }
        if let Err(msg) = write_json_atomic(services_path, &services, true) {
            return config_read::json_status(
                StatusCode::INTERNAL_SERVER_ERROR,
                json!({"success": false, "message": msg}),
            );
        }
    }
    config_read::json_response(payload)
}

/// Every route here starts the same way: config tree, then the gate, then the
/// write against `services.json`. With no config tree of our own the backend
/// owns the write and the request goes through untouched.
async fn route_write(
    proxy: proxy::Proxy,
    key: String,
    req: axum::extract::Request,
    reads_body: bool,
    edit: impl FnOnce(&Value, &mut Card) -> Result<(Value, bool), (StatusCode, Value)>,
) -> Response {
    let Some(dir) = config_read::paths().config_dir.clone() else {
        let peer = req
            .extensions()
            .get::<axum::extract::ConnectInfo<std::net::SocketAddr>>()
            .map(|ci| ci.0)
            .unwrap_or_else(|| std::net::SocketAddr::from(([127, 0, 0, 1], 0)));
        return proxy.forward(req, peer).await;
    };
    let path = dir.join("services.json");
    wall::serve_local_write(proxy, req, MAX_WRITE_BODY, move |b| {
        edit_card(&path, &key, &b, reads_body, edit)
    })
    .await
}

// ---------------------------------------------------------------------------
// the eight routes
// ---------------------------------------------------------------------------

/// POST /api/service/<key>/settings (app.py:9951).
pub async fn settings(
    State(proxy): State<proxy::Proxy>,
    AxPath(key): AxPath<String>,
    req: axum::extract::Request,
) -> Response {
    route_write(proxy, key, req, true, |data, card| {
        if let Some(v) = data.get("restart_on_crash") {
            // `bool(...)`: [] and {} are false too, not just 0 and "".
            let on = py_truth(v);
            card.card.insert("restart_on_crash".into(), json!(on));
        }
        // `bool(SERVICES[key].get('restart_on_crash', True))` -- the file may
        // hold anything a previous version wrote, and it is truth-tested.
        let shown = py_truth(card.card.get("restart_on_crash").unwrap_or(&Value::Bool(true)));
        Ok((json!({"success": true, "restart_on_crash": shown}), false))
    })
    .await
}

/// POST /api/service/<key>/vram (app.py:1688). The value is stored as a
/// fraction capped at 0.97 and echoed back as a percentage.
pub async fn vram(
    State(proxy): State<proxy::Proxy>,
    AxPath(key): AxPath<String>,
    req: axum::extract::Request,
) -> Response {
    route_write(proxy, key, req, true, |data, card| {
        card.keep_params();
        let Some(pct) = data.get("vram_pct") else {
            return Err(flask_err(
                StatusCode::BAD_REQUEST,
                "vram_pct is required",
            ));
        };
        let Some(pct) = py_float(pct) else {
            return Err(flask_err(StatusCode::BAD_REQUEST, "vram_pct must be a number"));
        };
        if !(0.0..=100.0).contains(&pct) {
            return Err(flask_err(StatusCode::BAD_REQUEST, "vram_pct out of range (0-100)"));
        }
        let gmu = (pct / 100.0).min(0.97);
        card.params
            .insert("gpu_memory_utilization".into(), json!(gmu));
        Ok((
            json!({"success": true, "message": "VRAM utilization set", "vram_pct": gmu * 100.0}),
            false,
        ))
    })
    .await
}

/// POST /api/service/<key>/max-model-len (app.py:1755). Radiance may stretch
/// past the model's native window (static YaRN), so its bound is 1M.
pub async fn max_model_len(
    State(proxy): State<proxy::Proxy>,
    AxPath(key): AxPath<String>,
    req: axum::extract::Request,
) -> Response {
    route_write(proxy, key, req, true, |data, card| {
        card.keep_params();
        let Some(raw) = data.get("max_model_len") else {
            return Err(flask_err(
                StatusCode::BAD_REQUEST,
                "max_model_len is required",
            ));
        };
        if raw.is_null() {
            return Err(flask_err(
                StatusCode::BAD_REQUEST,
                "max_model_len is required",
            ));
        }
        let Some(mml) = py_int(raw) else {
            return Err(flask_err(
                StatusCode::BAD_REQUEST,
                "max_model_len must be a number",
            ));
        };
        let upper = if card.loader() == "radiance" { 1_048_576 } else { 262_144 };
        if !(2048..=upper).contains(&mml) {
            return Err(flask_err(
                StatusCode::BAD_REQUEST,
                &format!("max_model_len out of range (2048-{upper})"),
            ));
        }
        card.params.insert("max_model_len".into(), json!(mml));
        Ok((
            json!({"success": true, "message": "Max model length set", "max_model_len": mml}),
            false,
        ))
    })
    .await
}

/// POST /api/service/<key>/kv-cache (app.py:1979). The file stores the
/// loader's own value, not the UI's.
pub async fn kv_cache(
    State(proxy): State<proxy::Proxy>,
    AxPath(key): AxPath<String>,
    req: axum::extract::Request,
) -> Response {
    route_write(proxy, key, req, true, |data, card| {
        card.keep_params();
        let loader = card.loader();
        let Some((_, allowed, param)) = KV_QUANT.iter().find(|(l, _, _)| *l == loader) else {
            return Err(flask_err(
                StatusCode::BAD_REQUEST,
                &format!("{loader} services have no KV cache quantization setting"),
            ));
        };
        // `str(quant) if quant is not None else ''` -- compared as-is, so
        // 'FP8 ' is a 400 while 'fp8' is not.
        let quant = match data.get("kv_cache") {
            None | Some(Value::Null) => String::new(),
            Some(v) => py_str_exact(v),
        };
        let Some((_, value)) = allowed.iter().find(|(q, _)| *q == quant.as_str()) else {
            let list = allowed
                .iter()
                .map(|(q, _)| q.to_string())
                .collect::<Vec<_>>()
                .join(", ");
            return Err(flask_err(
                StatusCode::BAD_REQUEST,
                &format!("kv_cache must be one of: {list}"),
            ));
        };
        let value = (*value).to_string();
        card.params
            .insert((*param).into(), json!(value.clone()));
        Ok((
            json!({"success": true, "message": "KV cache quantization set", "kv_cache": quant, "loader_value": value}),
            false,
        ))
    })
    .await
}

/// POST /api/service/<key>/cpu-offload (app.py:2009). Zero removes the key:
/// absent means the engine default, which keeps the file clean.
pub async fn cpu_offload(
    State(proxy): State<proxy::Proxy>,
    AxPath(key): AxPath<String>,
    req: axum::extract::Request,
) -> Response {
    route_write(proxy, key, req, true, |data, card| {
        card.keep_params();
        if card.loader() != "vllm" {
            return Err(flask_err(
                StatusCode::BAD_REQUEST,
                "Only vLLM services have a CPU offload setting",
            ));
        }
        // `data.get('cpu_offload_gb', 0)`: a missing key is zero, and zero means
        // "remove the override" below.
        let zero = Value::from(0);
        let raw = data.get("cpu_offload_gb").unwrap_or(&zero);
        let Some(gb) = py_int(raw) else {
            return Err(flask_err(
                StatusCode::BAD_REQUEST,
                "cpu_offload_gb must be a whole number of GB",
            ));
        };
        if !(0..=512).contains(&gb) {
            return Err(flask_err(
                StatusCode::BAD_REQUEST,
                "cpu_offload_gb out of range (0-512)",
            ));
        }
        if gb > 0 {
            card.params.insert("cpu_offload_gb".into(), json!(gb));
        } else {
            card.params.remove("cpu_offload_gb");
        }
        Ok((
            json!({"success": true, "message": "CPU offload set (applies on next start)", "cpu_offload_gb": gb}),
            false,
        ))
    })
    .await
}

/// POST /api/service/<key>/reset-params (app.py:2119). The button's whole
/// point: the card's launch overrides go, the card itself stays.
pub async fn reset_params(
    State(proxy): State<proxy::Proxy>,
    AxPath(key): AxPath<String>,
    req: axum::extract::Request,
) -> Response {
    route_write(proxy, key, req, false, |_data, card| {
        card.keep_params();
        let mut cleared: Vec<String> = Vec::new();
        for k in RESET_PARAM_KEYS {
            // `pop(k, None) is not None`: a key saved as null was never set.
            if matches!(card.params.remove(*k), Some(v) if !v.is_null()) {
                cleared.push((*k).to_string());
            }
        }
        Ok((
            json!({"success": true, "message": "Options cleared — engine defaults on next start", "cleared": cleared}),
            false,
        ))
    })
    .await
}

/// POST /api/service/<key>/config (app.py:1666). The one route that REPLACES
/// default_params, and that answers 200 without writing when `params` is
/// empty.
pub async fn card_config(
    State(proxy): State<proxy::Proxy>,
    AxPath(key): AxPath<String>,
    req: axum::extract::Request,
) -> Response {
    route_write(proxy, key, req, true, |data, card| {
        card.keep_params();
        let params = data.get("params").cloned().unwrap_or(Value::Object(Map::new()));
        let params = params.as_object().cloned().unwrap_or_default();
        if params.is_empty() {
            return Ok((json!({"success": true, "message": "Configuration saved"}), true));
        }
        // `params.get('gpus', [0])` -- a key present with null is a hit, so a
        // card that posts "gpus": null saves null, not [0].
        let get = |names: &[&str], dflt: Value| -> Value {
            for n in names {
                if let Some(v) = params.get(*n) {
                    return v.clone();
                }
            }
            dflt
        };
        // The camelCase form is what the web UI posts; the snake_case form is
        // what a script posts. app.py accepts either.
        card.params = json!({
            "gpus": get(&["gpus"], json!([0])),
            "port": get(&["port"], json!(8000)),
            "tensor_parallel_size": get(
                &["tensorParallelSize", "tensor_parallel_size"],
                json!(1)
            ),
            "gpu_memory_utilization": get(&["gpuUtil", "gpu_memory_utilization"], json!(0.97)),
            "max_model_len": get(&["maxModelLen", "max_model_len"], json!(102400)),
            "dtype": get(&["dtype"], json!("auto")),
        })
        .as_object()
        .cloned()
        .unwrap();
        Ok((json!({"success": true, "message": "Configuration saved"}), false))
    })
    .await
}

/// POST /api/service/<key>/strata-params (app.py:2297). The wide one: five
/// numbers, three selects, a per-card VRAM floor list and a parallel choice.
pub async fn strata_params(
    State(proxy): State<proxy::Proxy>,
    AxPath(key): AxPath<String>,
    req: axum::extract::Request,
) -> Response {
    route_write(proxy, key, req, true, |data, card| {
        if card.loader() != "strata" {
            return Err(flask_err(StatusCode::BAD_REQUEST, "Not a Strata service"));
        }
        let mut changed = false;

        for (name, lo, hi) in STRATA_NUMBER {
            let Some(raw) = data.get(*name) else { continue };
            if is_auto(raw) {
                card.params.insert((*name).into(), Value::Null);
                changed = true;
                continue;
            }
            let Some(val) = py_int(raw) else {
                return Err(flask_err(
                    StatusCode::BAD_REQUEST,
                    &format!("{name} must be a number (0 = auto)"),
                ));
            };
            if !(*lo..=*hi).contains(&val) {
                return Err(flask_err(
                    StatusCode::BAD_REQUEST,
                    &format!("{name} out of range ({lo}-{hi}, or 0 for auto)"),
                ));
            }
            card.params.insert((*name).into(), json!(val));
            changed = true;
        }

        for (name, allowed) in STRATA_SELECT {
            let Some(raw) = data.get(*name) else { continue };
            let val = py_str_lower(raw);
            if !allowed.contains(&val.as_str()) {
                return Err(flask_err(
                    StatusCode::BAD_REQUEST,
                    &format!("{} must be one of: {}", name, allowed.join(", ")),
                ));
            }
            card.params.insert((*name).into(), json!(val));
            changed = true;
        }

        if let Some(raw) = data.get("vram_reserve_cards") {
            if raw.is_null() || matches!(raw, Value::String(s) if s.is_empty()) || matches!(raw, Value::Array(a) if a.is_empty()) {
                card.params.remove("vram_reserve_cards");
                changed = true;
            } else {
                let Some(items) = raw.as_array() else {
                    return Err(flask_err(
                        StatusCode::BAD_REQUEST,
                        "vram_reserve_cards needs a list of up to 4 entries",
                    ));
                };
                if items.len() > 4 {
                    return Err(flask_err(
                        StatusCode::BAD_REQUEST,
                        "vram_reserve_cards needs a list of up to 4 entries",
                    ));
                }
                let mut vals: Vec<Value> = Vec::new();
                for (i, item) in items.iter().enumerate() {
                    if item.is_null() || matches!(item, Value::String(s) if s.is_empty() || s == "auto") {
                        vals.push(Value::Null);
                        continue;
                    }
                    let Some(v) = py_int(item) else {
                        return Err(flask_err(
                            StatusCode::BAD_REQUEST,
                            &format!("card {i} reserve must be a number (1-16384, empty = base value)"),
                        ));
                    };
                    if !(1..=16384).contains(&v) {
                        return Err(flask_err(
                            StatusCode::BAD_REQUEST,
                            &format!("card {i} reserve out of range (1-16384)"),
                        ));
                    }
                    vals.push(json!(v));
                }
                card.params
                    .insert("vram_reserve_cards".into(), Value::Array(vals));
                changed = true;
            }
        }

        if let Some(raw) = data.get("parallel") {
            if is_auto(raw) {
                card.params.insert("parallel".into(), json!("auto"));
            } else {
                let Some(val) = py_int(raw) else {
                    return Err(flask_err(
                        StatusCode::BAD_REQUEST,
                        "parallel must be 'auto' or a number",
                    ));
                };
                if !(1..=8).contains(&val) {
                    return Err(flask_err(
                        StatusCode::BAD_REQUEST,
                        "parallel out of range (1-8)",
                    ));
                }
                card.params.insert("parallel".into(), json!(val));
            }
            changed = true;
        }

        // app.py only reassigns (and only saves) when something changed.
        if changed {
            card.keep_params();
        }
        let mut echo = Map::new();
        for (name, _, _) in STRATA_NUMBER {
            echo.insert((*name).into(), card.params.get(*name).cloned().unwrap_or(Value::Null));
        }
        for (name, _) in STRATA_SELECT {
            echo.insert((*name).into(), card.params.get(*name).cloned().unwrap_or(Value::Null));
        }
        echo.insert("parallel".into(), card.params.get("parallel").cloned().unwrap_or(Value::Null));
        echo.insert(
            "vram_reserve_cards".into(),
            card.params
                .get("vram_reserve_cards")
                .cloned()
                .unwrap_or(Value::Null),
        );
        Ok((
            json!({"success": true, "message": "Strata settings saved (they apply on the next start)", "params": echo}),
            !changed,
        ))
    })
    .await
}

/// `raw in (None, '', 0, '0', 'auto')` -- the 'let the engine size it' set.
/// Python compares with ==, and False == 0 there, so a posted false is 'auto'
/// while a posted true goes on to become the number 1.
fn is_auto(v: &Value) -> bool {
    match v {
        Value::Null => true,
        Value::Bool(false) => true,
        Value::String(s) => matches!(s.as_str(), "" | "0" | "auto"),
        Value::Number(n) => n.as_f64() == Some(0.0),
        _ => false,
    }
}

// ---------------------------------------------------------------------------
// registration
// ---------------------------------------------------------------------------

// The routes are registered in lib.rs next to the rest, so every one of them
// keeps the same `.fallback(api_any)` convention: only the POST is answered
// here, any other method on the same path relays.

/// POST /api/service/<key>/gpus (app.py:set_service_gpus, E.8). The
/// GPU-aware branches (Strata's biggest-card-first ordering, LM Studio's
/// CUDA gating) read the same amdgpu sysfs data as GET /api/gpu. Where that
/// cannot produce a card list — non-Linux, a kernel without sysfs, or a
/// vendor the shell does not probe — the whole request is relayed rather
/// than risk misordering cards or wrongly gating tensor.
pub async fn gpus(
    State(proxy): State<proxy::Proxy>,
    AxPath(key): AxPath<String>,
    req: axum::extract::Request,
) -> Response {
    let peer = req
        .extensions()
        .get::<axum::extract::ConnectInfo<std::net::SocketAddr>>()
        .map(|ci| ci.0)
        .unwrap_or_else(|| std::net::SocketAddr::from(([127, 0, 0, 1], 0)));
    if !crate::live_ctx::machine_probeable() {
        return proxy.forward(req, peer).await;
    }
    let cards = match tokio::task::spawn_blocking(crate::gpu_state::local_cards).await {
        Ok(c) => c,
        Err(_) => Vec::new(),
    };
    if cards.is_empty() {
        // app.py's get_gpu_info has rocm-smi/nvidia-smi CLI paths the shell
        // does not replicate; its answer relays.
        return proxy.forward(req, peer).await;
    }
    route_write(proxy, key, req, true, move |data, card| edit_gpus(data, card, &cards)).await
}

/// `app.py:_strata_gpu_order` as a pure function (testable without sysfs):
/// biggest card first by `memory_total`, ties broken by host index; an
/// all-zero/empty size map leaves the order untouched (Python's
/// `if not any(sizes.values())` and its except path).
pub(crate) fn strata_gpu_order(gpus: &[i64], cards: &[Value]) -> Vec<i64> {
    let mut sizes: Vec<(i64, f64)> = Vec::new();
    for c in cards {
        if let Some(idx) = c.get("index").and_then(Value::as_i64) {
            // `g.get('memory_total') or 0`: null/0/missing all become 0.
            let mt = c.get("memory_total").and_then(Value::as_f64).unwrap_or(0.0);
            sizes.push((idx, mt));
        }
    }
    if sizes.iter().all(|(_, m)| *m == 0.0) {
        return gpus.to_vec();
    }
    let size_of = |i: i64| sizes.iter().find(|(k, _)| *k == i).map(|(_, m)| *m).unwrap_or(0.0);
    let mut out = gpus.to_vec();
    out.sort_by_key(|i| (-(size_of(*i) * 1e9) as i64, *i));
    out
}

/// The edit for /gpus. `cards` is the sysfs scan from the async wrapper.
fn edit_gpus(
    data: &Value,
    card: &mut Card,
    cards: &[Value],
) -> Result<(Value, bool), (StatusCode, Value)> {
    card.keep_params();
    // `not isinstance(gpus, list) or not gpus or len(gpus) > 8
//  or not all(isinstance(g, int) and 0 <= g < 16 for g in gpus)`
    // `as_i64` mirrors isinstance(g, int): JSON floats (3.0) are rejected,
    // matching Python. `true` would pass Python's isinstance as 1; the shell
    // rejects it — recorded deviation for a value no UI sends.
    let Some(list) = data.get("gpus").and_then(Value::as_array) else {
        return Err(flask_err(
            StatusCode::BAD_REQUEST,
            "gpus must be a list of 1-8 card indices (0-15)",
        ));
    };
    let mut gpus: Vec<i64> = Vec::new();
    if list.is_empty() || list.len() > 8 {
        return Err(flask_err(
            StatusCode::BAD_REQUEST,
            "gpus must be a list of 1-8 card indices (0-15)",
        ));
    }
    for g in list {
        match g.as_i64() {
            Some(v) if (0..16).contains(&v) => gpus.push(v),
            _ => {
                return Err(flask_err(
                    StatusCode::BAD_REQUEST,
                    "gpus must be a list of 1-8 card indices (0-15)",
                ))
            }
        }
    }
    // NOTE: this route reads `SERVICES[key].get('loader')` WITHOUT the
    // `or 'vllm'` default the neighbours use — None matches no loader.
    let loader = card.card.get("loader").and_then(Value::as_str).map(String::from);
    gpus.sort_unstable();
    gpus.dedup();
    if loader.as_deref() == Some("strata") {
        gpus = strata_gpu_order(&gpus, cards);
    }
    // tp: default 'auto' for one card, str(N) for N; then str/strip/lower,
    // and unless 'auto' it must parse as an int, clamped to the card count.
    let tp_raw = data.get("tp");
    let tp = match tp_raw {
        None | Some(Value::Null) => {
            if gpus.len() == 1 { "auto".to_string() } else { gpus.len().to_string() }
        }
        Some(v) => {
            let s = match v {
                Value::String(s) => s.clone(),
                Value::Bool(b) => if *b { "True".into() } else { "False".into() },
                Value::Number(n) => n.to_string(),
                other => other.to_string(),
            };
            let s = s.trim().to_lowercase();
            if s == "auto" {
                s
            } else {
                match crate::hermes_cli_write::py_int(&Value::String(s)) {
                    Some(n) => {
                        let clamped = n.min(gpus.len() as i64);
                        if !(1..=8).contains(&clamped) {
                            return Err(flask_err(StatusCode::BAD_REQUEST, "tp out of range (1-8)"));
                        }
                        clamped.to_string()
                    }
                    None => {
                        return Err(flask_err(StatusCode::BAD_REQUEST, "tp must be 'auto' or a number"))
                    }
                }
            }
        }
    };
    card.params.insert("gpus".into(), json!(gpus));
    match loader.as_deref() {
        Some("radiance") => {
            card.params.insert("tp".into(), json!(tp)); // vLLM uses tensor_parallel_size, not tp
        }
        Some("vllm") => {
            // 'auto' = all selected cards; a number = the clamped ranks.
            let tpn = tp.parse::<i64>().unwrap_or(gpus.len() as i64);
            card.params.insert("tensor_parallel_size".into(), json!(tpn));
        }
        Some("paiton") => {
            // One GPU per server: only the card selection persists.
        }
        Some("lmstudio") => {
            // `str(data.get('strategy') or 'evenly')`
            let sraw = match data.get("strategy") {
                None | Some(Value::Null) => "evenly".to_string(),
                Some(Value::String(s)) => s.clone(),
                Some(Value::Bool(false)) => "evenly".to_string(),
                Some(Value::Number(n)) => n.to_string(),
                Some(other) => other.to_string(),
            };
            let lowered = sraw.trim().to_lowercase();
            let strategy = match lowered.as_str() {
                "evenly" => "evenly",
                "priorityorder" => "priorityOrder",
                "tensor" => "tensor",
                _ => {
                    return Err(flask_err(
                        StatusCode::BAD_REQUEST,
                        "strategy must be 'evenly', 'priorityorder' or 'tensor'",
                    ))
                }
            };
            let mut strategy = strategy.to_string();
            if gpus.len() == 1 {
                strategy = "evenly".into(); // nothing to split on one card
            }
            if strategy == "tensor" {
                if !cards.iter().any(|c| c.get("vendor").and_then(Value::as_str) == Some("nvidia")) {
                    return Err(flask_err(
                        StatusCode::BAD_REQUEST,
                        "Tensor parallelism is only available on NVIDIA (CUDA) hardware — LM Studio gates it to CUDA runtimes.",
                    ));
                }
            }
            if strategy == "priorityOrder" {
                // `isinstance(prio, list) and prio and all ints and
                //  sorted(prio) == gpus`
                let prio: Option<Vec<i64>> = data
                    .get("priority")
                    .and_then(Value::as_array)
                    .and_then(|a| a.iter().map(|p| p.as_i64()).collect::<Option<Vec<_>>>());
                match prio {
                    Some(p) if !p.is_empty() && { let mut s = p.clone(); s.sort(); s == gpus } => {
                        card.params.insert("lmstudio_gpu_priority".into(), json!(p));
                    }
                    _ => {
                        return Err(flask_err(
                            StatusCode::BAD_REQUEST,
                            "priority must be an ordering of the selected cards",
                        ))
                    }
                }
            } else {
                card.params.remove("lmstudio_gpu_priority");
            }
            card.params.insert("lmstudio_gpu_strategy".into(), json!(strategy));
        }
        _ => {}
    }
    Ok((
        json!({"success": true, "message": "GPU selection saved", "gpus": gpus, "tp": tp}),
        false,
    ))
}

/// POST /api/service/<key>/context (app.py:1796) — the context-length slider
/// for LM Studio and anything else that takes a `context_length` param.
///
/// A merge, not a replace: `default_params.get('default_params', {}) or {}`
/// then one key set, so every other field on the card survives. The range is
/// the UI's guardrail written into app.py, 30000-260000 tokens.
#[cfg_attr(windows, allow(dead_code))] // the route is registered unix-only
pub async fn context(
    State(proxy): State<proxy::Proxy>,
    AxPath(key): AxPath<String>,
    req: axum::extract::Request,
) -> Response {
    let resp = route_write(proxy, key.clone(), req, true, |data, card| {
        card.keep_params();
        // `ctx = data.get('context_length')`; `if ctx is None` — a JSON null
        // reads as missing, but 0 does not (0 fails int()'s sibling check
        // later, i.e. it is a number out of range, not a missing field).
        let Some(raw) = data.get("context_length") else {
            return Err(flask_err(
                StatusCode::BAD_REQUEST,
                "context_length is required",
            ));
        };
        if raw.is_null() {
            return Err(flask_err(
                StatusCode::BAD_REQUEST,
                "context_length is required",
            ));
        }
        let Some(ctx) = py_int(raw) else {
            return Err(flask_err(
                StatusCode::BAD_REQUEST,
                "context_length must be a number",
            ));
        };
        if !(30_000..=260_000).contains(&ctx) {
            return Err(flask_err(
                StatusCode::BAD_REQUEST,
                "context_length out of range (30000-260000)",
            ));
        }
        card.params
            .insert("context_length".into(), json!(ctx));
        Ok((
            json!({"success": true, "message": "Context length set",
                   "context_length": ctx}),
            false,
        ))
    })
    .await;

    // app.py:1823, after the save: the bound Hermes profile's context_length
    // is re-synced, because LM Studio does not report it through /v1/models
    // and the profile needs the explicit value. Wrapped in `except Exception:
    // pass` — the profile is re-synced on the next chat click, so the answer
    // never changes. Same order here: the file is already written, and the
    // sync reads back the card that app.py had in memory. Gated with the
    // route that reaches it (`/api/service/<key>/context` is registered on
    // unix only): `hermes_profile` does not exist in a Windows build, and an
    // ungated call here broke `cargo check --target x86_64-pc-windows-gnu`
    // even though the route itself was cfg(unix).
    #[cfg(unix)]
    if resp.status() == StatusCode::OK {
        if let Some(svc) = card_from_disk(&key) {
            let _ = crate::hermes_profile::ensure_hermes_profile(&key, &svc);
        }
    }
    resp
}

/// POST /api/service/<key>/perf-preset (app.py:2307) — which benchmark arms
/// the next start bakes, in load order.
///
/// The catalog is the loader's (`loader_perf_gen`, generated from
/// loaders/*.py's perf_presets by tools), so an unknown loader and a loader
/// without arms give the same 400 python gives. Every arm is *selectable* on
/// any machine — arms the card's vendor cannot run are skipped at bake time
/// (regen.rs) rather than refused here, which is why app.py computes the
/// vendor in this handler and never uses it.
///
/// `'presets'` is the ordered replacement list; a lone `'preset'` is the old
/// single-arm spelling. `'default'` means "engine only" and cannot be mixed
/// with arms; an empty explicit selection means the same baseline, so it
/// stays `[]` rather than becoming `['default']`.
pub async fn perf_preset(
    State(proxy): State<proxy::Proxy>,
    AxPath(key): AxPath<String>,
    req: axum::extract::Request,
) -> Response {
    route_write(proxy, key, req, true, |data, card| {
        let presets: &[PerfPreset] =
            loader_perf(&card.loader()).map(|lp| lp.presets).unwrap_or(&[]);
        if presets.is_empty() {
            return Err(flask_err(
                StatusCode::BAD_REQUEST,
                "This loader has no perf presets",
            ));
        }
        // 'presets' present at all wins, even when it is [] or null (that is
        // the "no arms" answer); only its absence falls back to 'preset'.
        let wanted: Vec<String> = if let Some(v) = data.get("presets") {
            // `wanted = data.get('presets') or []` then the isinstance check:
            // a falsy body (null, 0, "", {}, false) folds to the empty
            // selection, and only a *truthy* non-list is refused.
            let list = if py_truth(v) {
                let Some(l) = v.as_array() else {
                    return Err(flask_err(
                        StatusCode::BAD_REQUEST,
                        "presets must be a list",
                    ));
                };
                l.clone()
            } else {
                Vec::new()
            };
            // [str(x) for x in wanted if str(x)] — elements are stringified
            // the way python str() does it (5 -> "5", True -> "True"), and an
            // element that stringifies empty is dropped.
            list.iter().map(py_str_exact).filter(|s| !s.is_empty()).collect()
        } else {
            // str(data.get('preset') or '') — falsy (null, 0, "", false, [],
            // {}) reads as "".
            let one = match data.get("preset") {
                Some(v) if py_truth(v) => py_str_exact(v),
                _ => String::new(),
            };
            if one == "" || one == "default" {
                Vec::new()
            } else {
                vec![one]
            }
        };
        // app.py's order: the 'default' rule first, then duplicates. With
        // ["default","default"] python reports the default rule (two ids, one
        // of them 'default'), not the duplicate — reversing these two answers
        // a different 400 for that body.
        let ids = wanted;
        if ids.iter().any(|x| x == "default") && ids.len() > 1 {
            return Err(flask_err(
                StatusCode::BAD_REQUEST,
                "'default' cannot be combined with other arms",
            ));
        }
        if ids.iter().collect::<std::collections::HashSet<_>>().len() != ids.len() {
            return Err(flask_err(StatusCode::BAD_REQUEST, "duplicate presets"));
        }
        let allowed: Vec<String> = presets
            .iter()
            .map(|p| p.id.to_string())
            .chain(std::iter::once("default".to_string()))
            .collect();
        let bad: Vec<&String> = ids.iter().filter(|x| !allowed.contains(x)).collect();
        if !bad.is_empty() {
            return Err(flask_err(
                StatusCode::BAD_REQUEST,
                &format!(
                    "unknown/inapplicable preset(s): {} (allowed: {})",
                    bad.iter().map(|s| s.as_str()).collect::<Vec<_>>().join(", "),
                    allowed.join(", ")
                ),
            ));
        }
        card.keep_params();
        card.params.insert(
            "perf_preset".into(),
            Value::Array(ids.iter().map(|s| json!(s)).collect()),
        );
        Ok((
            json!({"success": true,
                   "message": "Perf arms set in load order (applied at next start)",
                   "perf_presets": ids}),
            false,
        ))
    })
    .await
}

/// app.py l.5081 `CHAT_HARNESS_KINDS`. Membership is the contract; the
/// tuple's order only shows up in an error message this route never prints.
const CHAT_HARNESS_KINDS: [&str; 6] =
    ["hermes", "opencode", "openclaw", "openhands", "localai", "litellm"];

/// POST /api/service/<key>/shim (app.py:13089). The throughput card's
/// enrol/withdraw toggle: `metrics_shim` set on the card, services.json saved,
/// then the shim restarted so its listeners match the cards that want one
/// (cards sharing an engine port share one listener, which is why the restart
/// is app.py's decision and not this one's).
///
/// Written against the same primitives as `edit_card` rather than through it,
/// because two details of this route differ from the rest of the family:
///   * app.py's 404 message here is `unknown service`, not the `Service not
///     found` the other card routes answer.
///   * a card that is not a dict passes `service_key in SERVICES` and then
///     crashes on `SERVICES[key]['metrics_shim'] = on` — a TypeError the global
///     errorhandler answers as the 500 envelope, with nothing written and no
///     bell. `edit_card` would call that card a 404.
///
/// The restart is a bell, not a command (see launcher::ring_shim_ensure), and
/// it rings AFTER the save, which is app.py's order: the shim re-reads the
/// targets file, so it has to see the flag the shell just wrote.
pub async fn shim_toggle(
    State(proxy): State<proxy::Proxy>,
    AxPath(key): AxPath<String>,
    req: axum::extract::Request,
) -> Response {
    let Some(dir) = config_read::paths().config_dir.clone() else {
        let peer = req
            .extensions()
            .get::<axum::extract::ConnectInfo<std::net::SocketAddr>>()
            .map(|ci| ci.0)
            .unwrap_or_else(|| std::net::SocketAddr::from(([127, 0, 0, 1], 0)));
        return proxy.forward(req, peer).await;
    };
    let path = dir.join("services.json");
    wall::serve_local_write_choice_async(proxy, req, MAX_WRITE_BODY, move |body| async move {
        let local = |r: Response| wall::WriteChoice::Local(r);
        let unknown = || {
            config_read::json_status(
                StatusCode::NOT_FOUND,
                json!({"success": false, "message": "unknown service"}),
            )
        };
        let Ok(text) = std::fs::read_to_string(&path) else {
            // No services.json: app.py's SERVICES is empty at startup, so the
            // card lookup misses — reading a missing file is not a 500.
            return local(unknown());
        };
        let mut services: Value = match serde_json::from_str(&text) {
            Ok(v) => v,
            Err(e) => {
                return local(config_read::json_status(
                    StatusCode::INTERNAL_SERVER_ERROR,
                    json!({"success": false, "message": format!("services.json: {e}")}),
                ))
            }
        };
        // app.py checks `service_key not in SERVICES` BEFORE it reads the body.
        let Some(top) = services.as_object_mut() else {
            return local(unknown());
        };
        let Some(card) = top.get_mut(key.as_str()) else {
            return local(unknown());
        };
        // `data = request.get_json(silent=True) or {}`: garbage is {}, a falsy
        // body is {}, and only a truthy non-dict reaches `.get` and crashes.
        let data = posted(&body);
        if !data.is_object() {
            return local(crate::config_write::crash_envelope("AttributeError"));
        }
        let Some(card) = card.as_object_mut() else {
            return local(crate::config_write::crash_envelope("TypeError"));
        };
        // `bool(data.get('on'))`: absent, null and every falsy JSON value are
        // False; a non-empty string — including "false" — is True.
        let on = data.get("on").map(py_truth).unwrap_or(false);
        card.insert("metrics_shim".into(), json!(on));
        if let Err(msg) = write_json_atomic(&path, &services, true) {
            return local(config_read::json_status(
                StatusCode::INTERNAL_SERVER_ERROR,
                json!({"success": false, "message": msg}),
            ));
        }
        crate::launcher::ring_shim_ensure().await;
        local(config_read::json_response(
            json!({"success": true, "on": on}),
        ))
    })
    .await
}

/// POST /api/services/<key>/chat-harness (app.py l.5599). The path is the odd
/// one of the card family — `/api/services/...` plural — because the dashboard
/// posts it as a service action rather than a card-config action; the ledger
/// keeps both spellings.
///
/// The write itself is a plain services.json edit (the backend re-syncs its
/// SERVICES from disk since G.3b). What makes this route not a `route_write`
/// call is app.py's ordering: `_stop_harness(service_key)` runs BEFORE the
/// save, and that teardown branches on the OLD `chat_harness` value — 'localai'
/// deletes the card's proxy-model yaml and key file, 'openhands' pattern-kills
/// the shared agent-canvas stack. Those processes were launched by the backend
/// and their handles live there, so the shell rings the loopback bell the
/// launcher Stop already uses (`/api/service/<key>/stop-harness`) and only then
/// rewrites the file. Writing first would let the backend see the NEW kind when
/// it tears down, so switching away from localai/openhands would leave the old
/// harness's files or process stack behind — a behaviour difference, not
/// formatting.
pub async fn chat_harness(
    State(proxy): State<proxy::Proxy>,
    AxPath(key): AxPath<String>,
    req: axum::extract::Request,
) -> Response {
    let Some(dir) = config_read::paths().config_dir.clone() else {
        let peer = req
            .extensions()
            .get::<axum::extract::ConnectInfo<std::net::SocketAddr>>()
            .map(|ci| ci.0)
            .unwrap_or_else(|| std::net::SocketAddr::from(([127, 0, 0, 1], 0)));
        return proxy.forward(req, peer).await;
    };
    let path = dir.join("services.json");
    wall::serve_local_write_choice_async(proxy, req, MAX_WRITE_BODY, move |body| async move {
        let local = |r: Response| wall::WriteChoice::Local(r);
        let not_found = || {
            config_read::json_status(
                StatusCode::NOT_FOUND,
                json!({"success": false, "message": "Service not found"}),
            )
        };
        // app.py checks `service_key not in SERVICES` before it looks at the
        // body, so a missing card 404s even with an unparseable body, and the
        // AttributeError a truthy non-dict body raises on `data.get('harness')`
        // only happens once the card exists. One read for the checks;
        // edit_card re-reads before writing (the family's rule: the shell never
        // keeps a copy of SERVICES).
        let seed = match std::fs::read_to_string(&path) {
            // No services.json: app.py's SERVICES is empty at startup, so
            // every card lookup 404s.
            Err(_) => return local(not_found()),
            Ok(t) => match serde_json::from_str::<Value>(&t) {
                Ok(v) => v,
                Err(e) => {
                    return local(config_read::json_status(
                        StatusCode::INTERNAL_SERVER_ERROR,
                        json!({"success": false, "message": format!("services.json: {e}")}),
                    ))
                }
            },
        };
        let Some(card) = seed.get(&key) else {
            return local(not_found());
        };
        // A card that is not a dict passes app.py's `in SERVICES` check and
        // then dies on the mutation: `.pop(...)` is an AttributeError,
        // `[...]= kind` a TypeError. The crash comes AFTER `_stop_harness`, so
        // this is remembered and paid out below the bell, not here.
        let card_broken = !card.is_object();
        let data = posted(&body);
        if !data.is_object() {
            return local(crate::config_write::crash_envelope("AttributeError"));
        }
        // `data.get('harness') or 'hermes'`: absent, null and every falsy JSON
        // value (0, "", false, [], {}) mean hermes. A truthy non-string keeps
        // its Python repr for the 400 message ('Unknown harness: 5').
        let kind = match data.get("harness") {
            Some(v) if py_truth(v) => py_str_exact(v),
            _ => "hermes".to_string(),
        };
        if !CHAT_HARNESS_KINDS.contains(&kind.as_str()) {
            return local(config_read::json_status(
                StatusCode::BAD_REQUEST,
                json!({"success": false, "message": format!("Unknown harness: {kind}")}),
            ));
        }
        // The bell is app.py's `_stop_harness(service_key)`, in app.py's place:
        // before the file changes. It carries no payload because the backend
        // decides what to tear down from its own (still old) view of the card,
        // and its failure is only logged, exactly like the launcher Stop's.
        crate::launcher::ring_stop_harness(&key).await;
        let harness = kind;
        if card_broken {
            // Which exception the backend dies on is decided by app.py's
            // teardown, not by this route's own mutation. `_stop_harness` opens
            // with `(SERVICES.get(key) or _cloud_ep_for_key(key)).get(
            // 'chat_harness')`, and `_cloud_ep_for_key` answers `{}` for
            // anything that is not a 'cloud-…' key. So a TRUTHY broken card
            // (5, "x", [1]) reaches `.get` on that value: AttributeError, before
            // this route mutates anything. A FALSY broken card (0, "", [])
            // folds to `{}` and survives the teardown, and then it is the
            // mutation that dies: `pop(...)` is an AttributeError,
            // `[key] = kind` a TypeError.
            let exc = if !py_truth(card) && harness != "hermes" {
                "TypeError"
            } else {
                "AttributeError"
            };
            return local(crate::config_write::crash_envelope(exc));
        }
        local(edit_card(&path, &key, &body, false, move |_data, card| {
            if harness == "hermes" {
                // `SERVICES[key].pop('chat_harness', None)` — hermes is what
                // the file remembers by NOT having the key; writing
                // "chat_harness": "hermes" would be a field app.py never writes.
                card.card.remove("chat_harness");
            } else {
                card.card
                    .insert("chat_harness".into(), json!(harness.clone()));
            }
            // No 'message' key: app.py returns only success + harness.
            Ok((json!({"success": true, "harness": harness.clone()}), false))
        }))
    })
    .await
}

/// The card as it now sits on disk. app.py hands the profile sync the
/// in-memory dict it just saved; re-reading the file is the same data and
/// keeps the shell's write-then-sync order honest.
#[cfg_attr(windows, allow(dead_code))]
fn card_from_disk(key: &str) -> Option<Value> {
    let dir = config_read::paths().config_dir.clone()?;
    let text = std::fs::read_to_string(dir.join("services.json")).ok()?;
    serde_json::from_str::<Value>(&text).ok()?.get(key).cloned()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn scratch(tag: &str) -> std::path::PathBuf {
        let d = std::env::temp_dir().join(format!(
            "manager-svc-{}-{}",
            tag,
            std::process::id()
        ));
        let _ = std::fs::create_dir_all(&d);
        d
    }

    fn seeded(tag: &str) -> std::path::PathBuf {
        let dir = scratch(tag);
        std::fs::write(
            dir.join("services.json"),
            r#"{
    "strata_qwen3_8": {
        "name": "Strata",
        "loader": "strata",
        "api_key": "secret-keep-me",
        "default_params": {
            "gpus": [0, 1],
            "port": 45987,
            "max_model_len": 131072,
            "ram_budget_gib": 24
        }
    },
    "comfyui": {"name": "ComfyUI", "loader": "comfyui"}
}"#,
        )
        .unwrap();
        dir
    }

    fn params_of(dir: &std::path::Path, key: &str) -> Value {
        let svc: Value =
            serde_json::from_str(&std::fs::read_to_string(dir.join("services.json")).unwrap())
                .unwrap();
        svc[key]
            .get("default_params")
            .cloned()
            .unwrap_or(Value::Null)
    }

    #[test]
    fn coercion_matches_python_not_rust() {
        assert_eq!(py_int(&json!("4096")), Some(4096));
        assert_eq!(py_int(&json!("4096.5")), None); // int("4096.5") raises
        assert_eq!(py_int(&json!(4096.7)), Some(4096)); // int(4096.7) truncates
        assert_eq!(py_int(&json!(true)), Some(1));
        assert_eq!(py_int(&json!(" 42 ")), Some(42));
        assert_eq!(py_int(&json!(null)), None);
        assert_eq!(py_float(&json!("1e3")), Some(1000.0));
        assert_eq!(py_float(&json!("abc")), None);
        assert_eq!(py_str_lower(&json!("  FP8 ")), "fp8");
    }

    #[tokio::test]
    async fn unknown_service_is_404_like_app_py() {
        let dir = seeded("404");
        let r = edit_card(
            &dir.join("services.json"),
            "nope",
            br#"{"vram_pct": 90}"#,
            true,
            |_, _| Ok((json!({"success": true}), false)),
        );
        assert_eq!(r.status(), StatusCode::NOT_FOUND);
        let bytes = axum::body::to_bytes(r.into_body(), 4096).await.unwrap();
        let body: Value = serde_json::from_slice(bytes.as_ref()).unwrap();
        assert_eq!(body, json!({"success": false, "message": "Service not found"}));
    }

    #[tokio::test]
    async fn a_card_write_keeps_every_field_it_does_not_touch() {
        // The whole reason the edit happens in place: services.json holds
        // api_keys and card fields the shell has no handlers for.
        let dir = seeded("keep");
        let r = edit_card(&dir.join("services.json"), "strata_qwen3_8", br#"{"vram_pct": 90}"#, true, |data, card| {
            card.params
                .insert("gpu_memory_utilization".into(), json!(0.9));
            Ok((json!({"success": true, "vram_pct": data["vram_pct"]}), false))
        });
        assert_eq!(r.status(), StatusCode::OK);
        let raw = std::fs::read_to_string(&dir.join("services.json")).unwrap();
        let svc: Value = serde_json::from_str(&raw).unwrap();
        assert_eq!(svc["strata_qwen3_8"]["api_key"], json!("secret-keep-me"));
        assert_eq!(svc["strata_qwen3_8"]["name"], json!("Strata"));
        assert_eq!(svc["comfyui"]["loader"], json!("comfyui"));
        assert_eq!(params_of(&dir, "strata_qwen3_8")["gpus"], json!([0, 1]));
        assert_eq!(params_of(&dir, "strata_qwen3_8")["port"], json!(45987));
        // services.json stays owner-only (api_key).
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = std::fs::metadata(&dir.join("services.json"))
                .unwrap()
                .permissions()
                .mode()
                & 0o777;
            assert_eq!(mode, 0o600);
        }
    }

    #[test]
    fn key_order_survives_the_rewrite() {
        // Python dumps insertion order; a sorted rewrite would reshuffle the
        // whole file (every backup diff with it).
        let dir = seeded("order");
        let r = edit_card(
            &dir.join("services.json"),
            "strata_qwen3_8",
            br#"{"restart_on_crash": false}"#,
            true,
            |_, _| Ok((json!({"success": true}), false)),
        );
        assert_eq!(r.status(), StatusCode::OK);
        let raw = std::fs::read_to_string(&dir.join("services.json")).unwrap();
        let order: Vec<String> = serde_json::from_str::<Value>(&raw)
            .unwrap()
            .as_object()
            .unwrap()
            .keys()
            .cloned()
            .collect();
        assert_eq!(order, vec!["strata_qwen3_8", "comfyui"]);
        // Key ORDER, not just the set: `reset` writes the file back and a
        // sorted map would reshuffle j's services.json (serde_json is built
        // with `preserve_order` so a read/modify/write keeps a dict's order,
        // exactly like Python).
        let keys: Vec<String> = params_of(&dir, "strata_qwen3_8")
            .as_object()
            .unwrap()
            .keys()
            .cloned()
            .collect();
        assert_eq!(
            keys,
            vec!["gpus", "port", "max_model_len", "ram_budget_gib"]
        );
    }

    #[test]
    fn param_routes_answer_pythons_crash_on_truthy_non_dict_body() {
        let dir = seeded("crashbody");
        let before = std::fs::read(dir.join("services.json")).unwrap();
        for body in [
            b"[1]".as_slice(),
            b"\"vram_pct\"".as_slice(),
            b"12".as_slice(),
            b"true".as_slice(),
        ] {
            let r = edit_card(&dir.join("services.json"), "strata_qwen3_8", body, true, |_d, _c| {
                unreachable!("app.py raises at data.get before any edit")
            });
            assert_eq!(r.status(), StatusCode::INTERNAL_SERVER_ERROR);
        }
        assert_eq!(std::fs::read(dir.join("services.json")).unwrap(), before);
        // falsy bodies fold into {} (the `or {}`) and reach the edit;
        // reset-params never reads the body, so even [1] edits there.
        let r = edit_card(&dir.join("services.json"), "strata_qwen3_8", b"[]", true, |_d, _c| {
            Ok((json!({"success": true}), true))
        });
        assert_eq!(r.status(), StatusCode::OK);
        let r = edit_card(&dir.join("services.json"), "strata_qwen3_8", b"[1]", false, |_d, _c| {
            Ok((json!({"success": true}), true))
        });
        assert_eq!(r.status(), StatusCode::OK);
        // unknown key still 404s BEFORE the crash (Python's key check first)
        let r = edit_card(&dir.join("services.json"), "nope", b"[1]", true, |_d, _c| {
            unreachable!("404 first")
        });
        assert_eq!(r.status(), StatusCode::NOT_FOUND);
    }

    #[test]
    fn reset_clears_only_the_launch_overrides() {
        let dir = seeded("reset");
        let r = edit_card(&dir.join("services.json"), "strata_qwen3_8", b"{}", false, |_d, card| {
            card.keep_params();
            let mut cleared: Vec<String> = Vec::new();
            for k in RESET_PARAM_KEYS {
                if matches!(card.params.remove(*k), Some(v) if !v.is_null()) {
                    cleared.push((*k).to_string());
                }
            }
            Ok((json!({"success": true, "cleared": cleared}), false))
        });
        assert_eq!(r.status(), StatusCode::OK);
        let left = params_of(&dir, "strata_qwen3_8");
        assert_eq!(left["gpus"], json!([0, 1])); // card selection survives
        assert_eq!(left["port"], json!(45987));
        assert!(left.get("max_model_len").is_none());
        assert!(left.get("ram_budget_gib").is_none());
    }

    /// `SERVICES[key]['default_params'] = default_params` is on seven routes'
    /// success path and absent from the eighth. On a card that never had the
    /// key, that is the difference between the file gaining an empty block and
    /// the card keeping its shape — the reason `edit_card` asks the route
    /// rather than always writing the map back.
    #[test]
    fn only_the_routes_that_reassign_create_default_params() {
        let dir = scratch("keep-params");
        let file = dir.join("services.json");

        // /settings stores a card-level field and never creates default_params.
        std::fs::write(&file, r#"{"c": {"loader": "vllm"}}"#).unwrap();
        let r = edit_card(
            &file,
            "c",
            br#"{"restart_on_crash": false}"#,
            true,
            |data, card| {
                if let Some(v) = data.get("restart_on_crash") {
                    let on = py_truth(v);
                    card.card.insert("restart_on_crash".into(), json!(on));
                }
                Ok((json!({"success": true}), false))
            },
        );
        assert_eq!(r.status(), StatusCode::OK);
        let svc: Value = serde_json::from_str(&std::fs::read_to_string(&file).unwrap()).unwrap();
        assert_eq!(svc["c"], json!({"loader": "vllm", "restart_on_crash": false}));

        // /cpu-offload 0 on the same card assigns the (empty) set, so the file
        // gains `"default_params": {}` even though nothing was removed.
        std::fs::write(&file, r#"{"c": {"loader": "vllm"}}"#).unwrap();
        let r = edit_card(
            &file,
            "c",
            br#"{"cpu_offload_gb": 0}"#,
            true,
            |_data, card| {
                card.params.remove("cpu_offload_gb");
                card.keep_params();
                Ok((json!({"success": true, "message": "CPU offload cleared"}), false))
            },
        );
        assert_eq!(r.status(), StatusCode::OK);
        let svc: Value = serde_json::from_str(&std::fs::read_to_string(&file).unwrap()).unwrap();
        assert_eq!(svc["c"], json!({"loader": "vllm", "default_params": {}}));
    }

    #[test]
    fn kv_cache_writes_the_loaders_own_word() {
        // paiton's fp4 is kv4 in the file; strata's knob is named kv.
        for (loader, posted, want_param, want_value) in [
            ("strata", "k8v4", "kv", "k8v4"),
            ("llama_cpp", "q4_0", "kv_cache_type", "q4_0"),
            // The UI's 4-bit means 'kv4' to Paiton, not 'fp4'.
            ("paiton", "fp4", "kv_cache", "kv4"),
        ] {
            let d = scratch(&format!("kv-{loader}"));
            std::fs::write(
                d.join("services.json"),
                json!({"c": {"loader": loader}}).to_string(),
            )
            .unwrap();
            let body = format!(r#"{{"kv_cache": "{posted}"}}"#);
            let r = edit_card(&d.join("services.json"), "c", body.as_bytes(), true, |data, card| {
                card.keep_params();
                let loader = card.loader();
                let Some((_, allowed, param)) = KV_QUANT.iter().find(|(l, _, _)| *l == loader) else {
                    return Err(flask_err(StatusCode::BAD_REQUEST, "no kv"));
                };
                let quant = py_str_lower(data.get("kv_cache").unwrap());
                let Some((_, v)) = allowed.iter().find(|(q, _)| *q == quant.as_str()) else {
                    return Err(flask_err(StatusCode::BAD_REQUEST, "bad kv"));
                };
                card.params.insert((*param).into(), json!(*v));
                Ok((json!({"success": true}), false))
            });
            assert_eq!(r.status(), StatusCode::OK, "{loader}");
            let p = params_of(&d, "c");
            assert_eq!(p[want_param], json!(want_value), "{loader}: {p}");
        }
    }
}
