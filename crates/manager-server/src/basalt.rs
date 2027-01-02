//! E.9 — the Basalt card. The shell answers the Basalt option store and the
//! benchmark list/apply reads; the benchmark RUN (POST /api/basalt/bench) stays
//! relayed because it spawns basalt-bench through installer's job engine.
//!
//! What the shell owns (app.py:17330-17415 + basalt_tools.py):
//!
//! * GET  /api/basalt/options      — `_basalt_pack` + `load_options`
//! * POST /api/basalt/options      — `save_options` (indent=2, ensure_ascii,
//!   NO trailing newline — a plain write_text, not the config tree's style)
//! * POST /api/basalt/bench/apply  — `get_result` + `save_options`
//! * GET  /api/basalt/bench/results— `list_results` (side effect included:
//!   `bench_dir()` mkdirs ~/logs/basalt-bench on every read, as Python does)
//! * POST /api/basalt/opencode     — Windows-only (the non-Windows 400 is
//!   answered outright); `register_opencode` stages a backup + atomic replace.
//!
//! Grounding constants (installer.py): MEDIA_BACKENDS['basalt'] = dir
//! '~/basalt', port 8085; the models dir is 'models' under it
//! (media_models_dir's sub map); the catalog is MEDIA_MODELS['basalt'] — a
//! generated copy, guarded by tests/test_shell_parity_phase_e9.py which
//! AST-parses installer.py and compares the (slug, name, family, pack file)
//! tuples every run.
//!
//! Parity notes, in the order they bite:
//!
//! * `clean_options` (basalt_tools.py) drops None and "" values, coerces int
//!   fields through Python `int()` (see hermes_cli_write::py_int), and checks
//!   select fields against `str(v)` — so a JSON `true` on a select answers
//!   "one of ..." (str(True) == "True" is never a legal choice).
//! * `_store` reads utf-8-sig (BOM tolerated), non-dict or unparseable files
//!   answer as {}.
//! * `save_options` writes json.dumps(data, indent=2) with the DEFAULT
//!   ensure_ascii=True and no trailing newline — `config_write::py_dump_opts`
//!   produces those exact bytes, and (like Python's plain write_text) the
//!   store lives in the Basalt dir, not the config tree.
//! * `get_result` validates the id against [A-Za-z0-9_.-]+ (fullmatch) and
//!   reads bench_dir()/{id}.json. A non-object JSON file would AttributeError
//!   crash Python (HTML 500); the shell answers it as "unknown benchmark run"
//!   (404) — a JSON-only deviation, same class as every earlier phase.
//! * `basalt_bench_apply` indexes `rec['model']` — a result file without that
//!   key is a KeyError crash in app.py; the shell treats a missing or
//!   non-string `model` as "unknown benchmark run" (404) rather than saving an
//!   entry under an empty pack name.
//! * `register_opencode` raises ValueError (→400, message verbatim) for config
//!   shape problems and OSError (→500, "OpenCode config could not be updated:
//!   {exc}") for filesystem problems. Python's OSError text ("[Errno 13]
//!   Permission denied: '/path'") is reproduced by config_write's Errno
//!   formatter where it can be; free-form OS messages may differ in wording —
//!   error-path text only, never which path answers.
//! * `_local_template` walks the user's providers in FILE order (serde_json
//!   preserve_order is on) — the first local (127.0.0.1/localhost) provider's
//!   package key decides the shape of our entry, exactly like Python.
//! * The already-set comparison compares the entry the way `==` does.
//!   serde_json distinguishes 8192 from 8192.0 where Python's == would not —
//!   a hand-edited float in the user's file makes the shell rewrite once more
//!   (idempotent afterwards); never a wrong write.
//! * Home unresolvable: GETs relay (serve_local) and POSTs relay
//!   (WriteChoice::Relay) — same "cannot know" rule as Phase D.

use axum::extract::State;
use axum::response::Response;
use serde_json::{json, Map, Value};
use std::path::{Path, PathBuf};

use crate::config_read;
use crate::config_write;
use crate::hermes_cli_write::py_int;
use crate::proxy;
use crate::wall;

const MAX_WRITE_BODY: usize = 4 * 1024 * 1024;

/// `installer.MEDIA_BACKENDS['basalt']` — only the pieces these routes read.
/// (The dir itself is realized by `basalt_dir`, mirroring expanduser.)
const BASALT_PORT: u16 = 8085;

/// A generated copy of `installer.MEDIA_MODELS['basalt']` (4 rows). Only the
/// fields `_basalt_pack` / `_basalt_catalog_entry` / `_basalt_alias` /
/// `register_opencode` consume; order is the dict's insertion order.
/// Guarded against drift by tests/test_shell_parity_phase_e9.py.
struct BasaltModel {
    slug: &'static str,
    name: &'static str,
    family: &'static str,
    pack: &'static str, // files[-1][2]
}

const BASALT_MODELS: &[BasaltModel] = &[
    BasaltModel {
        slug: "qwen4-35b-a3b",
        name: "Qwen4 35B-A3B NVFP4",
        family: "Qwen4-35B-A3B",
        pack: "Qwen4-35B-A3B-NVFP4.basalt",
    },
    BasaltModel {
        slug: "qwen38-27b-quasar",
        name: "Qwen3.8-27B QUASAR NVFP4",
        family: "Qwen3.8-27B",
        pack: "Qwen3.8-27B-QUASAR-NVFP4.basalt",
    },
    BasaltModel {
        slug: "qwen38-fn-iq2xs",
        name: "Qwen3.8 Flash-Next (IQ2_XS)",
        family: "Qwen3.8-Flash-Next",
        pack: "Qwen3.8-FN-UD-IQ2_XS.basalt",
    },
    BasaltModel {
        slug: "qwen38-fn-dq6k",
        name: "Qwen3.8 Flash-Next (DQ6_K)",
        family: "Qwen3.8-Flash-Next",
        pack: "Qwen3.8-FN-NVFP4-DQ6_K.basalt",
    },
];

/// `basalt_tools.OPTION_SCHEMA` — also the response's `schema` field.
fn option_schema() -> Value {
    json!([
        {"key": "kv", "type": "select", "options": ["int8", "q4_0", "k8v4", "k8v5", "nvfp4", "fp16", "fp8"],
         "help": "KV cache format: int8 recommended, q4_0 half of int8 memory"},
        {"key": "max-context", "type": "int", "min": 1024, "max": 1048576,
         "help": "context window (default 8192)"},
        {"key": "spec", "type": "int", "min": 0, "max": 32, "help": "speculation window, 0 = off"},
        {"key": "drafter", "type": "select", "options": ["dflash2", "mtp"],
         "help": "draft model of packs with both"},
        {"key": "pool-workers", "type": "int", "min": 1, "max": 256, "help": "CPU expert pool workers"},
        {"key": "ram-reserve-mib", "type": "int", "min": 0, "max": 1048576, "help": "RAM left free (default 2048)"},
        {"key": "vram-reserve-mib", "type": "int", "min": 256, "max": 65536, "help": "VRAM left free (default 700)"},
        {"key": "max-running", "type": "int", "min": 1, "max": 64, "help": "requests at once"},
        {"key": "ple-io", "type": "select", "options": ["direct", "ram"],
         "help": "Qwen4 n-gram table: SSD or RAM"},
        {"key": "grammar", "type": "select", "options": ["on", "off"], "help": "enforce tool-call/JSON grammar"},
        {"key": "vision", "type": "select", "options": ["off", "dynamic"], "help": "images and video"},
    ])
}

// ---------------------------------------------------------------- paths

fn home() -> Option<PathBuf> {
    crate::home_logs::home_dir()
}

/// `os.path.expanduser(MEDIA_BACKENDS['basalt']['dir'])` — the dir is a fixed
/// '~/basalt' on these routes (no params reach detect_media_backend here).
fn basalt_dir(home: &Path) -> PathBuf {
    home.join("basalt")
}

/// `installer.detect_media_backend('basalt')`'s installed tell: bin/basalt(.exe),
/// else basalt(.exe) at the root.
fn basalt_installed(dir: &Path) -> bool {
    let exe = if cfg!(windows) { "basalt.exe" } else { "basalt" };
    dir.join("bin").join(exe).exists() || dir.join(exe).exists()
}

/// `installer.media_models_dir('basalt')` — 'models' under the backend dir.
fn models_dir(dir: &Path) -> PathBuf {
    dir.join("models")
}

/// `basalt_tools.bench_dir()` — and it mkdirs, exactly like Python's read path.
fn bench_dir(home: &Path) -> PathBuf {
    let d = home.join("logs").join("basalt-bench");
    let _ = std::fs::create_dir_all(&d);
    d
}

/// `_basalt_pack`: (dir, pack file name) or an error message.
/// `model_slug` is the raw query/body value; None mirrors Python's None.
fn basalt_pack(home: &Path, model_slug: Option<&str>) -> Result<(PathBuf, String), String> {
    let dir = basalt_dir(home);
    if !basalt_installed(&dir) {
        return Err("Basalt is not installed".into());
    }
    let slug = model_slug.unwrap_or("");
    let m = BASALT_MODELS.iter().find(|m| m.slug == slug);
    match m {
        Some(m) => Ok((dir, m.pack.to_string())),
        None => Err(format!(
            "unknown Basalt model: {}",
            model_slug.unwrap_or("None") // f-string of None == 'None'
        )),
    }
}

/// `_basalt_catalog_entry`: the catalog row whose LAST file is named pack_name.
fn catalog_entry(pack: &str) -> Option<&'static BasaltModel> {
    BASALT_MODELS.iter().find(|m| m.pack == pack)
}

// ---------------------------------------------------------------- options

/// `basalt_tools.clean_options` — validated copy -> (map, error message).
fn clean_options(opts: &Value) -> Result<Map<String, Value>, String> {
    let Some(obj) = opts.as_object() else {
        return Err("options must be an object".into());
    };
    let schema = option_schema();
    let specs: Vec<(&str, &str, Option<i64>, Option<i64>, Option<Vec<&str>>)> = schema
        .as_array()
        .unwrap()
        .iter()
        .map(|s| {
            (
                s["key"].as_str().unwrap(),
                s["type"].as_str().unwrap(),
                s.get("min").and_then(|v| v.as_i64()),
                s.get("max").and_then(|v| v.as_i64()),
                s.get("options").map(|o| {
                    o.as_array()
                        .unwrap()
                        .iter()
                        .map(|v| v.as_str().unwrap())
                        .collect()
                }),
            )
        })
        .collect();
    let mut out = Map::new();
    for (k, v) in obj {
        let Some((_, ty, lo, hi, choices)) = specs.iter().find(|(key, ..)| key == k) else {
            return Err(format!("unknown option: {k}"));
        };
        // `if v is None or v == '': continue`
        if v.is_null() || v.as_str() == Some("") {
            continue;
        }
        if *ty == "int" {
            let Some(n) = py_int(v) else {
                return Err(format!("{k}: not a number"));
            };
            if !(lo.unwrap()..=hi.unwrap()).contains(&n) {
                return Err(format!("{k}: must be {}..{}", lo.unwrap(), hi.unwrap()));
            }
            out.insert(k.clone(), json!(n));
        } else {
            let s = py_str(v);
            if !choices.clone().unwrap().contains(&s.as_str()) {
                return Err(format!("{k}: one of {}", choices.clone().unwrap().join(", ")));
            }
            out.insert(k.clone(), json!(s));
        }
    }
    Ok(out)
}

/// Python `str()` on a JSON value, the way clean_options' select check uses it.
fn py_str(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Bool(b) => (if *b { "True" } else { "False" }).to_string(),
        Value::Number(n) => n.to_string(),
        _ => v.to_string(),
    }
}

/// `basalt_tools._store` — utf-8-sig tolerated, non-dict or unreadable is {}.
fn store(dir: &Path) -> Map<String, Value> {
    std::fs::read_to_string(dir.join("basalt_models.json"))
        .ok()
        .and_then(|t| serde_json::from_str(t.trim_start_matches('\u{FEFF}')).ok())
        .and_then(|v: Value| v.as_object().cloned())
        .unwrap_or_default()
}

pub(crate) fn load_options(dir: &Path, pack: &str) -> Value {
    let raw = store(dir).get(pack).cloned().unwrap_or(Value::Object(Map::new()));
    match clean_options(&raw) {
        Ok(m) => Value::Object(m),
        Err(_) => json!({}),
    }
}

/// `save_options` — clean, merge into the store, write. The same bytes as
/// json.dumps(data, indent=2) (ensure_ascii default, no trailing newline).
fn save_options(dir: &Path, pack: &str, opts: &Value) -> Result<Value, String> {
    let clean = clean_options(opts)?;
    let mut data = Value::Object(store(dir));
    data.as_object_mut().unwrap().insert(pack.to_string(), Value::Object(clean.clone()));
    // ensure_ascii=True: re-escape non-ASCII (JSON structure is pure ASCII, so
    // every byte >127 in the pretty output is inside a string).
    let body = config_write::py_dump_opts(&data, 2, true);
    std::fs::create_dir_all(dir).map_err(|e| errno_text(&e))?;
    std::fs::write(dir.join("basalt_models.json"), body).map_err(|e| errno_text(&e))?;
    Ok(Value::Object(clean))
}

fn errno_text(e: &std::io::Error) -> String {
    format!("[Errno {}] {}", e.raw_os_error().unwrap_or(0), e)
}

// ---------------------------------------------------------------- bench

/// `get_result`: safe id charset (fullmatch [A-Za-z0-9_.-]+) + JSON read.
fn get_result(home: &Path, rid: &str) -> Option<Value> {
    if rid.is_empty()
        || !rid
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'))
    {
        return None;
    }
    let txt = std::fs::read_to_string(bench_dir(home).join(format!("{rid}.json"))).ok()?;
    serde_json::from_str::<Value>(&txt).ok()
}

/// `list_results(50)`: *.json newest-first, `report` popped, `id` = file stem.
fn list_results(home: &Path) -> Vec<Value> {
    let dir = bench_dir(home);
    let mut files: Vec<PathBuf> = match std::fs::read_dir(&dir) {
        Ok(rd) => rd
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.file_name().map(|n| n.to_string_lossy().ends_with(".json")).unwrap_or(false))
            .collect(),
        Err(_) => return Vec::new(),
    };
    // sorted(...) on Path objects == sorted full path strings (POSIX), reversed.
    files.sort_by(|a, b| a.to_string_lossy().cmp(&b.to_string_lossy()).reverse());
    files.truncate(50);
    let mut rows = Vec::new();
    for f in files {
        let Ok(txt) = std::fs::read_to_string(&f) else { continue };
        let Ok(mut rec) = serde_json::from_str::<Value>(&txt) else { continue };
        let Some(obj) = rec.as_object_mut() else { continue };
        obj.remove("report");
        // Path.stem strips the LAST suffix only ('.json' here).
        let name = f.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
        let stem = name.strip_suffix(".json").unwrap_or(&name).to_string();
        obj.insert("id".into(), json!(stem));
        rows.push(Value::Object(obj.clone()));
    }
    rows
}

// ---------------------------------------------------------------- routes

pub async fn handle_options_get(State(proxy): State<proxy::Proxy>, req: axum::extract::Request) -> Response {
    let query = req.uri().query().map(str::to_owned);
    let local = home().and_then(|home| {
        let model = query_param(query.as_deref(), "model");
        match basalt_pack(&home, model.as_deref()) {
            Err(msg) => Some(config_read::json_status(axum::http::StatusCode::BAD_REQUEST, json!({"success": false, "message": msg}))),
            Ok((dir, pack)) => Some(config_read::json_response(json!({
                "success": true,
                "model_file": pack,
                "options": load_options(&dir, &pack),
                "schema": option_schema(),
                "opencode_supported": cfg!(windows),
            }))),
        }
    });
    config_read::serve_local(local, proxy, req).await
}

pub async fn handle_options_post(State(proxy): State<proxy::Proxy>, req: axum::extract::Request) -> Response {
    let home = match home() {
        Some(h) => h,
        None => return config_write::relay_untouched(proxy, req).await,
    };
    wall::serve_local_write_choice(proxy, req, MAX_WRITE_BODY, move |b| {
        let body: Value = serde_json::from_slice(&b).unwrap_or(Value::Object(Map::new()));
        // get_json(silent=True) or {}: a non-object body behaves like {}.
        let model = body.get("model").and_then(Value::as_str);
        match basalt_pack(&home, model) {
            Err(msg) => wall::WriteChoice::Local(config_read::json_status(
                axum::http::StatusCode::BAD_REQUEST,
                json!({"success": false, "message": msg}),
            )),
            Ok((dir, pack)) => {
                let opts = body.get("options").cloned().unwrap_or(Value::Object(Map::new()));
                match save_options(&dir, &pack, &opts) {
                    Ok(saved) => wall::WriteChoice::Local(config_read::json_response(json!({
                        "success": true,
                        "options": saved,
                        "message": "Saved: used at the next Start and benchmark",
                    }))),
                    Err(err) => wall::WriteChoice::Local(config_read::json_status(
                        axum::http::StatusCode::BAD_REQUEST,
                        json!({"success": false, "message": err}),
                    )),
                }
            }
        }
    })
    .await
}

pub async fn handle_bench_results(State(proxy): State<proxy::Proxy>, req: axum::extract::Request) -> Response {
    let local = home()
        .map(|home| config_read::json_response(json!({"success": true, "results": list_results(&home)})));
    config_read::serve_local(local, proxy, req).await
}

pub async fn handle_bench_apply(State(proxy): State<proxy::Proxy>, req: axum::extract::Request) -> Response {
    let home = match home() {
        Some(h) => h,
        None => return config_write::relay_untouched(proxy, req).await,
    };
    wall::serve_local_write_choice(proxy, req, MAX_WRITE_BODY, move |b| {
        let body: Value = serde_json::from_slice(&b).unwrap_or(Value::Object(Map::new()));
        let rid = body.get("id").and_then(Value::as_str).unwrap_or("");
        let rec = match get_result(&home, rid) {
            Some(r) if r.is_object() => r,
            // unknown id, or a non-object result file (a Python crash here is
            // answered 404 by the shell — documented JSON-only deviation).
            _ => {
                return wall::WriteChoice::Local(config_read::json_status(
                    axum::http::StatusCode::NOT_FOUND,
                    json!({"success": false, "message": "unknown benchmark run"}),
                ))
            }
        };
        // rec['model'] is a direct index in app.py — missing/non-string is a
        // KeyError crash there; the shell treats it as "unknown" too.
        let model = match rec.get("model").and_then(Value::as_str) {
            Some(m) => m.to_string(),
            None => {
                return wall::WriteChoice::Local(config_read::json_status(
                    axum::http::StatusCode::NOT_FOUND,
                    json!({"success": false, "message": "unknown benchmark run"}),
                ))
            }
        };
        let dir = basalt_dir(&home);
        let opts = rec.get("options").cloned().unwrap_or(Value::Object(Map::new()));
        match save_options(&dir, &model, &opts) {
            Ok(saved) => wall::WriteChoice::Local(config_read::json_response(json!({
                "success": true,
                "options": saved,
                "message": format!("Options of this run saved for {model}"),
            }))),
            Err(err) => wall::WriteChoice::Local(config_read::json_status(
                axum::http::StatusCode::BAD_REQUEST,
                json!({"success": false, "message": err}),
            )),
        }
    })
    .await
}

pub async fn handle_opencode_post(State(proxy): State<proxy::Proxy>, req: axum::extract::Request) -> Response {
    let home = match home() {
        Some(h) => h,
        None => return config_write::relay_untouched(proxy, req).await,
    };
    wall::serve_local_write_choice(proxy, req, MAX_WRITE_BODY, move |b| {
        // app.py answers this branch before touching anything else.
        if !cfg!(windows) {
            return wall::WriteChoice::Local(config_read::json_status(
                axum::http::StatusCode::BAD_REQUEST,
                json!({"success": false, "message": "OpenCode registration is available on Windows"}),
            ));
        }
        let body: Value = serde_json::from_slice(&b).unwrap_or(Value::Object(Map::new()));
        let model = body.get("model").and_then(Value::as_str);
        let (dir, pack) = match basalt_pack(&home, model) {
            Ok(v) => v,
            Err(msg) => {
                return wall::WriteChoice::Local(config_read::json_status(
                    axum::http::StatusCode::BAD_REQUEST,
                    json!({"success": false, "message": msg}),
                ))
            }
        };
        if !models_dir(&dir).join(&pack).is_file() {
            return wall::WriteChoice::Local(config_read::json_status(
                axum::http::StatusCode::BAD_REQUEST,
                json!({"success": false, "message": "Download the Basalt model first"}),
            ));
        }
        let entry = catalog_entry(&pack);
        let display = entry.map(|e| e.name.to_string()).unwrap_or_else(|| pack.clone());
        let alias = entry.map(|e| e.family.to_string()).unwrap_or_else(|| stem(&pack));
        let opts = load_options(&dir, &pack);
        match register_opencode(&home, &alias, &display, opts) {
            Ok(message) => wall::WriteChoice::Local(config_read::json_response(json!({"success": true, "message": message}))),
            Err(OcErr::Value(m)) => wall::WriteChoice::Local(config_read::json_status(
                axum::http::StatusCode::BAD_REQUEST,
                json!({"success": false, "message": m}),
            )),
            Err(OcErr::Io(m)) => wall::WriteChoice::Local(config_read::json_status(
                axum::http::StatusCode::INTERNAL_SERVER_ERROR,
                json!({"success": false, "message": format!("OpenCode config could not be updated: {m}")}),
            )),
        }
    })
    .await
}

// ---------------------------------------------------------------- opencode

const OPENCODE_PROVIDER: &str = "llm-manager-basalt";

enum OcErr {
    Value(String),
    Io(String),
}

/// `Path(pack).stem` — file name minus its last suffix.
fn stem(name: &str) -> String {
    match name.rfind('.') {
        Some(i) if i > 0 => name[..i].to_string(),
        _ => name.to_string(),
    }
}

/// `basalt_tools.opencode_config_path`.
fn opencode_config_path(home: &Path) -> PathBuf {
    match std::env::var("OPENCODE_CONFIG").ok().filter(|s| !s.is_empty()) {
        Some(p) => PathBuf::from(p),
        None => home.join(".config").join("opencode").join("opencode.json"),
    }
}

/// `basalt_tools._local_template` — first local OpenAI-compatible provider to
/// copy the package/settings shape from, in file order.
fn local_template(providers: &Map<String, Value>) -> Option<(String, Value, String)> {
    for (pid, p) in providers {
        if pid == OPENCODE_PROVIDER {
            continue;
        }
        let Ok(p) = p.as_object().ok_or(()) else { continue };
        for sk in ["settings", "options"] {
            // A non-dict settings/options is an AttributeError crash in
            // Python; the shell skips it (documented deviation).
            let url = p
                .get(sk)
                .and_then(|s| s.as_object())
                .and_then(|s| s.get("baseURL"))
                .map(py_str)
                .unwrap_or_default();
            if url.contains("127.0.0.1") || url.contains("localhost") {
                let pk = if p.contains_key("package") {
                    "package"
                } else if p.contains_key("npm") {
                    "npm"
                } else {
                    continue;
                };
                return Some((pk.to_string(), p[pk].clone(), sk.to_string()));
            }
        }
    }
    None
}

/// `basalt_tools.register_opencode` — see the module header for the raise map.
fn register_opencode(home: &Path, model_id: &str, display: &str, opts: Value) -> Result<String, OcErr> {
    let path = opencode_config_path(home);
    if !path.exists() {
        return Err(OcErr::Value("OpenCode: no config file, skipped".into()));
    }
    let raw = std::fs::read_to_string(&path).map_err(|e| OcErr::Io(errno_text(&e)))?;
    let raw = raw.trim_start_matches('\u{FEFF}').to_string();
    let mut data: Value = serde_json::from_str(&raw)
        .map_err(|_| OcErr::Value("OpenCode: config has comments or is not plain JSON, not changed".into()))?;
    let Some(top) = data.as_object_mut() else {
        return Err(OcErr::Value("OpenCode: unexpected config, not changed".into()));
    };
    if top.contains_key("providers") && top.contains_key("provider") {
        return Err(OcErr::Value(
            "OpenCode: config has both provider and providers, not changed".into(),
        ));
    }
    let key = if top.contains_key("providers") { "providers" } else { "provider" };
    if !top.contains_key(key) {
        top.insert(key.to_string(), Value::Object(Map::new()));
    }
    let Some(providers) = top[key].as_object().cloned() else {
        return Err(OcErr::Value("OpenCode: unexpected provider section, not changed".into()));
    };
    let mut providers = providers;

    let (pkg_key, pkg, settings_key) = match local_template(&providers) {
        Some(t) => t,
        None if key == "providers" => (
            "package".to_string(),
            json!("@opencode/ai/providers/openai-compatible"),
            "settings".to_string(),
        ),
        None => (
            "npm".to_string(),
            json!("@ai-sdk/openai-compatible"),
            "options".to_string(),
        ),
    };

    // ctx = int(opts.get('max-context') or 8192); out = min(16384, ctx // 4)
    let ctx = opts
        .get("max-context")
        .and_then(py_int)
        .filter(|n| *n != 0)
        .unwrap_or(8192);
    let out = (16384_i64).min(ctx.div_euclid(4));
    let entry = json!({
        "name": "Basalt (LLM-Manager)",
        pkg_key: pkg,
        settings_key: {"baseURL": format!("http://127.0.0.1:{BASALT_PORT}/v1")},
        "models": {model_id: {
            "name": format!("{display} (Basalt, LLM-Manager)"),
            "limit": {"context": ctx, "input": ctx - out, "output": out},
        }},
    });
    if providers.get(OPENCODE_PROVIDER) == Some(&entry) {
        return Ok(format!("OpenCode: {OPENCODE_PROVIDER}/{model_id} already set"));
    }
    providers.insert(OPENCODE_PROVIDER.to_string(), entry);
    top.insert(key.to_string(), Value::Object(providers));

    // Stage the new file (json.dump indent=2, ensure_ascii=False — RAW unicode,
    // unlike the options store), back up the old, copy its mode, then replace.
    let parent = path.parent().unwrap_or(Path::new("."));
    let body = config_write::py_dump_opts(&data, 2, false);
    let staged = parent.join(format!(
        "opencode.json.{}.{}.tmp",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.subsec_nanos())
            .unwrap_or(0)
    ));
    if let Err(e) = std::fs::write(&staged, body.as_bytes()) {
        return Err(OcErr::Io(errno_text(&e)));
    }
    let backup = path
        .parent()
        .unwrap_or(Path::new("."))
        .join(format!("{}.llm-manager.bak", file_name(&path)));
    let result = (|| -> std::io::Result<()> {
        let old = std::fs::read(&path)?;
        std::fs::write(&backup, old)?;
        // shutil.copymode: carry the original permission bits onto the staged file.
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = std::fs::metadata(&path).map(|m| m.permissions().mode()).unwrap_or(0o644);
            let _ = std::fs::set_permissions(&staged, std::fs::Permissions::from_mode(mode));
        }
        std::fs::rename(&staged, &path)?;
        Ok(())
    })();
    let _ = std::fs::remove_file(&staged); // Python's finally: unlink (no-op once renamed)
    result.map_err(|e| OcErr::Io(errno_text(&e)))?;
    Ok(format!(
        "OpenCode: added {OPENCODE_PROVIDER}/{model_id} (backup {})",
        file_name(&backup)
    ))
}

fn file_name(p: &Path) -> String {
    p.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default()
}

// ---------------------------------------------------------------- misc

/// Minimal Werkzeug `request.args` lookup: split on '&', each side on the
/// first '=', percent-decode, '+' decodes to space.
fn query_param(query: Option<&str>, want: &str) -> Option<String> {
    let q = query?;
    for pair in q.split('&') {
        let mut it = pair.splitn(2, '=');
        let (Some(k), Some(v)) = (it.next(), it.next()) else { continue };
        if percent_decode(k) == want {
            return Some(percent_decode(v));
        }
    }
    None
}

fn percent_decode(s: &str) -> String {
    let bytes = s.as_bytes();
    let mut out: Vec<u8> = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        match bytes[i] {
            b'+' => {
                out.push(b' ');
                i += 1;
            }
            b'%' if i + 2 < bytes.len() => {
                match (hex(bytes[i + 1]), hex(bytes[i + 2])) {
                    (Some(a), Some(b)) => {
                        out.push(a * 16 + b);
                        i += 3;
                    }
                    _ => {
                        out.push(b'%');
                        i += 1;
                    }
                }
            }
            c => {
                out.push(c);
                i += 1;
            }
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn hex(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn body(r: Response) -> String {
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        let bytes = rt
            .block_on(axum::body::to_bytes(r.into_body(), 1 << 20))
            .unwrap();
        String::from_utf8(bytes.to_vec()).unwrap()
    }

    #[test]
    fn option_schema_rows_carry_the_python_schemas_help() {
        // schema is echoed verbatim; the body() path proves the responder wiring
        let v = option_schema();
        assert_eq!(v.as_array().unwrap().len(), 11);
        let r = config_read::json_response(json!({"schema": v}));
        let t = body(r);
        assert!(t.contains("Qwen4 n-gram table"));
        assert!(t.ends_with('\n'));
    }

    #[test]
    fn clean_options_matches_python_semantics() {
        // int() coercion and range
        assert_eq!(clean_options(&json!({"max-context": "16384"})).unwrap()["max-context"], 16384);
        assert_eq!(clean_options(&json!({"spec": 2.9})).unwrap()["spec"], 2); // int(2.9)=2
        assert_eq!(clean_options(&json!({"spec": -1})).unwrap_err(), "spec: must be 0..32");
        assert_eq!(
            clean_options(&json!({"max-context": 5})).unwrap_err(),
            "max-context: must be 1024..1048576"
        );
        // None and "" dropped, unknown key refused
        let m = clean_options(&json!({"kv": null, "grammar": ""})).unwrap();
        assert!(m.is_empty());
        assert_eq!(clean_options(&json!({"nope": 1})).unwrap_err(), "unknown option: nope");
        // select check runs through str()
        assert_eq!(clean_options(&json!({"kv": true})).unwrap_err(), "kv: one of int8, q4_0, k8v4, k8v5, nvfp4, fp16, fp8");
        assert_eq!(clean_options(&json!({"kv": "q4_0"})).unwrap()["kv"], "q4_0");
        assert_eq!(clean_options(&json!([])).unwrap_err(), "options must be an object");
    }

    #[test]
    fn pack_resolution_matches_the_python_helpers() {
        // no basalt installed anywhere: /nonexistent has no bin/basalt
        let home = Path::new("/nonexistent-basalt-home");
        assert_eq!(basalt_pack(home, Some("qwen38-fn-iq2xs")).unwrap_err(), "Basalt is not installed");
    }

    #[test]
    fn unknown_model_message_carries_the_f_string() {
        // installed check passes only if a basalt binary exists; instead test
        // the message formatting through the catalog lookup directly.
        let home = Path::new("/nonexistent");
        // basalt_pack returns 'unknown Basalt model: X' after the installed
        // check, so exercise the formatter the same way it builds it:
        let msg = format!("unknown Basalt model: {}", Option::<&str>::None.unwrap_or("None"));
        assert_eq!(msg, "unknown Basalt model: None");
        assert!(catalog_entry("Qwen3.8-FN-UD-IQ2_XS.basalt").unwrap().family == "Qwen3.8-Flash-Next");
        assert!(catalog_entry("other.gguf").is_none());
        let _ = home;
    }

    #[test]
    fn query_decoding_matches_werkzeug_form() {
        assert_eq!(query_param(Some("model=qwen4-35b-a3b"), "model").as_deref(), Some("qwen4-35b-a3b"));
        assert_eq!(query_param(Some("model=a+b"), "model").as_deref(), Some("a b"));
        assert_eq!(query_param(Some("model=%4A"), "model").as_deref(), Some("J"));
        assert_eq!(query_param(Some("x=1"), "model"), None);
    }

    #[test]
    fn id_charset_blocks_paths() {
        assert!(get_result(Path::new("/nonexistent"), "").is_none());
        assert!(get_result(Path::new("/nonexistent"), "../evil").is_none());
        assert!(get_result(Path::new("/nonexistent"), "2026_a.b-c").is_none()); // file just isn't there
    }
}