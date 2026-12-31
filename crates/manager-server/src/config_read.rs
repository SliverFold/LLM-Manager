//! Phase D: read-only API answered by the shell itself, from the shared
//! config tree, instead of relaying to Flask.
//!
//! Two rules keep this safe while the Python backend is still the writer:
//!
//! 1. WRITE PATHS STAY IN PYTHON. Only the GETs whose data is a plain config
//!    file move here. The POSTs that create/edit/reorder cards are unchanged,
//!    so there is exactly one writer and one lock discipline (app.py's
//!    save_services_config / *_order writers, now atomic).
//! 2. ANSWER ONLY IF THE SOURCE IS LOCATED. Every handler returns Option: when
//!    the config dir is not configured, or a file the Python side would have
//!    read is missing in a way that would make the answer a guess rather than
//!    a fact, the router relays to the backend instead of inventing a default.
//!    (app.py answers '0.5.0' when VERSION is unreadable; that is its
//!    fallback, not ours to invent from the wrong directory.)
//!
//! Parity is checked against app.py's own behaviour in
//! tests/test_shell_parity_phase_d1.py, not asserted here by eye.
//!
//! Config dir resolution mirrors app.py:558 exactly —
//!   LLM_MANAGER_CONFIG_DIR, else <repo>/config
//! so the shell must be given the SAME LLM_MANAGER_CONFIG_DIR the backend unit
//! sets (packaging/llm-manager-rust.service; rust-live.sh renders it from the
//! live backend unit). A shell pointed at the wrong directory would answer
//! with an empty card list, which is the one failure mode worse than a relay.

use axum::extract::{Path as AxPath, Request, State};
use axum::http::{header, StatusCode};
use axum::response::{IntoResponse, Response};
use serde_json::{json, Value};
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

use crate::proxy;

/// Card ids the Python side accepts in card_order.json (app.py:1427-1428).
/// Kept as literals on purpose: they are the shipped sidebar's fixed cards,
/// and the parity test fails loudly if app.py's lists ever drift.
pub(crate) const CARD_ORDER_LEFT: [&str; 6] = [
    "comfy", "backend", "frontend", "training", "system", "media",
];
pub(crate) const CARD_ORDER_RIGHT: [&str; 4] = ["totals", "throughput", "benchmark", "livebench"];

pub struct ConfigPaths {
    /// Shared config tree (services.json, card_order.json, chat_order.json).
    pub config_dir: Option<PathBuf>,
    /// Where VERSION / BUILD_STAMP live (app.py's REPO_DIR).
    pub repo_dir: Option<PathBuf>,
}

impl ConfigPaths {
    fn from_env() -> Self {
        #[cfg(test)]
        {
            // The unit-test binary resolves ONE shared tree regardless of who
            // touched paths() first: env-based resolution in a threaded test
            // process is a race (OnceLock would freeze whichever snapshot a
            // lucky earlier test left). Production keeps the env logic below.
            let d = test_tree().to_path_buf();
            return Self {
                config_dir: Some(d.clone()),
                repo_dir: Some(d),
            };
        }
        #[cfg(not(test))]
        {
            let config_dir = std::env::var("LLM_MANAGER_CONFIG_DIR")
                .ok()
                .filter(|s| !s.trim().is_empty())
                .map(PathBuf::from);
            // MANAGER_REPO_DIR is set by the shell's unit / launcher. There is
            // deliberately no "guess from argv[0]" fallback: a packaged binary
            // (AppImage payload, Windows install) sits at a depth that may or may
            // not land on a VERSION file, and answering the version footer from
            // the wrong directory is exactly the silent-wrong-data failure
            // Phase D is supposed to make impossible. Unset => the backend
            // answers.
            let repo_dir = std::env::var("MANAGER_REPO_DIR")
                .ok()
                .filter(|s| !s.trim().is_empty())
                .map(PathBuf::from);
            Self {
                config_dir,
                repo_dir,
            }
        }
    }
}

/// The unit-test binary's single throwaway config tree.
#[cfg(test)]
pub(crate) fn test_tree() -> &'static std::path::Path {
    static D: OnceLock<PathBuf> = OnceLock::new();
    D.get_or_init(|| {
        let p = std::env::temp_dir().join(format!("mgr-config-read-{}", std::process::id()));
        std::fs::remove_dir_all(&p).ok();
        std::fs::create_dir_all(&p).unwrap();
        p
    })
    .as_path()
}

pub fn paths() -> &'static ConfigPaths {
    static P: OnceLock<ConfigPaths> = OnceLock::new();
    P.get_or_init(ConfigPaths::from_env)
}

pub fn json_response(value: Value) -> Response {
    json_status(StatusCode::OK, value)
}

/// `json_response` with an explicit status. Flask's error branches
/// (`jsonify({...}), 400`) keep the same body rules — sorted keys,
/// ensure_ascii, trailing newline — only the status differs.
pub fn json_status(status: StatusCode, value: Value) -> Response {
    (
        status,
        [(header::CONTENT_TYPE, "application/json")],
        crate::flask_json::flask_json_body(&value),
    )
        .into_response()
}

/// Read a JSON file the same way app.py does: any error means "no data".
fn read_json(path: &Path) -> Option<Value> {
    let text = std::fs::read_to_string(path).ok()?;
    serde_json::from_str(&text).ok()
}

/// app.py:1431 _clean_card_list — keep known ids, first occurrence wins.
pub(crate) fn clean_card_list(order: Option<&Vec<Value>>, allowed: &[&str]) -> Vec<String> {
    let mut clean: Vec<String> = Vec::new();
    for v in order.into_iter().flatten() {
        if let Some(s) = v.as_str() {
            if allowed.contains(&s) && !clean.iter().any(|c| c == s) {
                clean.push(s.to_string());
            }
        }
    }
    clean
}

/// app.py:570 `SERVICES = load_services_config()` — the whole services.json
/// object, key order included. Python keeps an in-memory copy that its own
/// writers refresh; the shell reads the file per answer, which is fresher and
/// the only honest option for a second process. Any read/parse error means
/// "no data" (Python raises at import in that case and the backend never
/// starts, so there is nothing to mirror).
pub fn services() -> Option<Value> {
    paths()
        .config_dir
        .as_ref()
        .map(|d| d.join("services.json"))
        .and_then(|p| read_json(&p))
}

/// `services()` with the first-run default filled in. A config dir that IS set
/// but has no `services.json` at all is a fresh install, and app.py's
/// `get_services` answers `{}` there — so the shell must answer `{}` too rather
/// than leave the relay's 502 (W.4: caught by the empty-tree parity run; the
/// sibling `card_order` already behaved this way). A file that exists but will
/// not parse stays `None`: that is a real problem, and the proxy's error is the
/// honest answer.
pub fn services_or_fresh_default() -> Option<Value> {
    let dir = paths().config_dir.as_ref()?;
    let path = dir.join("services.json");
    match read_json(&path) {
        Some(v) => Some(v),
        None if !path.exists() => Some(json!({})),
        None => None,
    }
}

/// GET /api/service/<key>/config (D.14; app.py:get_service_config).
/// SERVICES is load_services_config's in-memory copy of services.json — the
/// shell re-reads the file per answer, same argument as services(). The
/// default_params fallback only applies when the KEY IS MISSING: a stored
/// null comes back as null (Python's .get default is not an `or`), and the
/// fallback itself reads gpus/port off the same entry, [0]/8000 defaults.
/// A non-object entry would raise AttributeError in Flask (500) -> relay.
pub fn service_config(key: &str) -> Option<Response> {
    let services = services_or_fresh_default()?;
    let svc = services.get(key)?;
    if !svc.is_object() {
        return None;
    }
    let config = match svc.get("default_params") {
        Some(v) => v.clone(),
        None => json!({
            "gpus": svc.get("gpus").cloned().unwrap_or(json!([0])),
            "port": svc.get("port").cloned().unwrap_or(json!(8000)),
            "tensor_parallel_size": 1,
            "gpu_memory_utilization": 0.97,
            "max_model_len": 102400,
            "dtype": "auto",
        }),
    };
    Some(json_response(json!({
        "success": true,
        "config": config,
        "model_path": svc.get("model_path").cloned().unwrap_or(json!("")),
        "extra_args": svc.get("extra_args").cloned().unwrap_or(json!("")),
    })))
}

pub async fn handle_service_config(
    State(proxy): State<proxy::Proxy>,
    AxPath(key): AxPath<String>,
    req: Request,
) -> Response {
    serve_local(service_config(&key), proxy, req).await
}

/// GET /api/card-order (app.py:1458 + load_card_order:1442).
/// Missing/corrupt file answers {'order': {'left': [], 'right': []}}, which is
/// app.py's own fallback, so it is a fact here too.
pub fn card_order() -> Option<Response> {
    let dir = paths().config_dir.as_ref()?;
    let data = read_json(&dir.join("card_order.json"));
    let (left, right) = match data.as_ref().and_then(Value::as_object) {
        Some(map) => (
            clean_card_list(map.get("left").and_then(Value::as_array), &CARD_ORDER_LEFT),
            clean_card_list(
                map.get("right").and_then(Value::as_array),
                &CARD_ORDER_RIGHT,
            ),
        ),
        // app.py only trusts a dict; a list or garbage means "no saved order".
        _ => (Vec::new(), Vec::new()),
    };
    Some(json_response(
        json!({ "order": { "left": left, "right": right } }),
    ))
}

/// app.py:1380 _CHAT_MEDIA_RE — ^(comfyui|radiance|paiton-[a-z0-9_.-]+|backend-[a-z0-9_.-]+)$, IGNORECASE.
/// Hand-rolled to keep the shell regex-free.
pub(crate) fn is_chat_media_key(k: &str) -> bool {
    let lower = k.to_ascii_lowercase();
    if lower == "comfyui" || lower == "radiance" {
        return true;
    }
    for prefix in ["paiton-", "backend-"] {
        if let Some(rest) = lower.strip_prefix(prefix) {
            if !rest.is_empty()
                && rest.chars().all(|c| {
                    c.is_ascii_lowercase() || c.is_ascii_digit() || matches!(c, '_' | '.' | '-')
                })
            {
                return true;
            }
        }
    }
    false
}

/// GET /api/chat-order (app.py:1398 + load_chat_order:1385). A key survives if
/// it names a current service card or a chat media card, so services.json is
/// part of this answer's source set — but a MISSING services.json is not a
/// reason to relay. On a fresh install `load_chat_order` prunes against an
/// empty `SERVICES` and returns `[]` (or just the media keys), so the shell
/// prunes the same way and keeps answering; only an unset config dir relays.
/// (W.4: a parity run against an empty config tree caught this — the shell 502'd
/// where a fresh Flask install answers 200, while its sibling `card_order`
/// already defaulted. Same family, two different freshness behaviours.)
pub fn chat_order() -> Option<Response> {
    let dir = paths().config_dir.as_ref()?;
    let services = read_json(&dir.join("services.json")).unwrap_or(Value::Null);
    let order = read_json(&dir.join("chat_order.json"));
    let keep = match order.as_ref() {
        Some(Value::Array(list)) => list,
        Some(_) => return Some(json_response(json!({ "order": [] }))),
        None => return Some(json_response(json!({ "order": [] }))),
    };
    let out: Vec<String> = keep
        .iter()
        .filter_map(Value::as_str)
        .filter(|k| {
            services
                .as_object()
                .map(|s| s.contains_key(*k))
                .unwrap_or(false)
                || is_chat_media_key(k)
        })
        .map(String::from)
        .collect();
    Some(json_response(json!({ "order": out })))
}

/// GET /api/manager/version (app.py:9964). None => the shell does not know
/// where VERSION lives, so the backend answers rather than us guessing 0.5.0.
pub fn manager_version() -> Option<Response> {
    let repo = paths().repo_dir.as_ref()?;
    let raw = std::fs::read_to_string(repo.join("VERSION")).ok()?;
    let lines: Vec<&str> = raw.trim().lines().map(str::trim).collect();
    let version = lines
        .first()
        .filter(|s| !s.is_empty())
        .unwrap_or(&"0.5.0")
        .to_string();
    let date = lines.get(1).unwrap_or(&"").to_string();
    let build = std::fs::read_to_string(repo.join("BUILD_STAMP"))
        .map(|s| {
            let t = s.trim();
            t.chars().take(64).collect::<String>()
        })
        .unwrap_or_default();
    Some(json_response(
        json!({ "version": version, "date": date, "build": build }),
    ))
}

/// GET /api/settings (app.py:13768 + `_load_settings`:13751) — the dashboard
/// prefs (welcome_shown, cost_per_kwh, …) straight out of
/// CONFIG_DIR/dashboard-settings.json. Safe to answer here even though the
/// backend still owns the writes: `_save_settings` (app.py:13762) writes a tmp
/// file and os.replace()s it into place, so a reader in another process can
/// only ever see a complete old or new file. A missing, unreadable or
/// non-object file answers `{}` — app.py's own fallback, not an invention.
pub fn settings() -> Option<Response> {
    let dir = paths().config_dir.as_ref()?;
    let obj = match read_json(&dir.join("dashboard-settings.json")) {
        Some(Value::Object(map)) => Value::Object(map),
        _ => json!({}),
    };
    Some(json_response(obj))
}

/// GET /api/updater/mode (app.py:10182) — pure facts about the install: is this
/// a git checkout, is this a read-only AppImage payload. Needs MANAGER_REPO_DIR
/// (same source as /api/manager/version); unset => relay rather than asserting
/// "no git checkout" about a directory we never saw.
pub fn updater_mode() -> Option<Response> {
    let repo = paths().repo_dir.as_ref()?;
    // app.py: bool(os.environ.get('APPIMAGE')) — an empty value is False.
    let appimage_env = std::env::var("APPIMAGE").ok().filter(|s| !s.is_empty());
    // Path(REPO_DIR).resolve() is non-strict: an inexisting path still comes
    // back resolved, so fall back to the raw value when canonicalize fails.
    let resolved = std::fs::canonicalize(repo).unwrap_or_else(|_| repo.to_path_buf());
    let appimage = appimage_env.is_some() || resolved.to_string_lossy().contains("/.mount_");
    let git_checkout = resolved.join(".git").exists();
    Some(json_response(json!({
        "success": true,
        "self_update": git_checkout && !appimage,
        "appimage": appimage,
        "git_checkout": git_checkout,
    })))
}

/// GET /api/backups (app.py:8118) — the Settings dialog's restore list. The
/// Python side writes these archives; listing a file mid-write shows a short
/// size there too, so there is no torn-read class to worry about (unlike a
/// half-written JSON config). Sorted by name, newest first, exactly like
/// `sorted(glob('stack-*.tar.gz'), reverse=True)`.
pub fn backups() -> Option<Response> {
    let dir = paths().config_dir.as_ref()?.join("backups");
    let mut items: Vec<Value> = Vec::new();
    if let Ok(rd) = std::fs::read_dir(&dir) {
        for entry in rd.flatten() {
            let name = entry.file_name().to_string_lossy().into_owned();
            if !name.starts_with("stack-") || !name.ends_with(".tar.gz") {
                continue;
            }
            // Python stats through symlinks (Path.stat), and read_dir's
            // metadata() does not — so ask the path, not the entry. A name we
            // cannot stat (dangling link, permission) is skipped; app.py would
            // raise there, and answering without the bad row beats a 500.
            let Ok(md) = std::fs::metadata(entry.path()) else {
                continue;
            };
            items.push(json!({
                "name": name,
                "size": md.len(),
                "created": md
                    .modified()
                    .ok()
                    .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                    .map(|d| d.as_secs() as i64)
                    .unwrap_or(0),
            }));
        }
        items.sort_by(|a, b| {
            b["name"]
                .as_str()
                .unwrap_or("")
                .cmp(a["name"].as_str().unwrap_or(""))
        });
    }
    Some(json_response(json!({ "success": true, "backups": items })))
}

/// Route glue: run the front door first (Phase D.13 — these answers never
/// reach app.py's gate, so the shell re-runs it here and lets the backend's
/// own gate decide the caller via the /api/authorize probe), then answer
/// locally when the data was located, otherwise relay the original request
/// to the backend untouched (same stamps as every other /api/* call, so the
/// backend's locality wall sees the same thing).
pub(crate) async fn serve_local(
    local: Option<Response>,
    proxy: proxy::Proxy,
    req: Request,
) -> Response {
    crate::wall::serve_local_gated(local, proxy, req).await
}

pub async fn handle_card_order(State(proxy): State<proxy::Proxy>, req: Request) -> Response {
    serve_local(card_order(), proxy, req).await
}

pub async fn handle_chat_order(State(proxy): State<proxy::Proxy>, req: Request) -> Response {
    serve_local(chat_order(), proxy, req).await
}

pub async fn handle_manager_version(State(proxy): State<proxy::Proxy>, req: Request) -> Response {
    serve_local(manager_version(), proxy, req).await
}

pub async fn handle_settings(State(proxy): State<proxy::Proxy>, req: Request) -> Response {
    serve_local(settings(), proxy, req).await
}

pub async fn handle_updater_mode(State(proxy): State<proxy::Proxy>, req: Request) -> Response {
    serve_local(updater_mode(), proxy, req).await
}

pub async fn handle_backups(State(proxy): State<proxy::Proxy>, req: Request) -> Response {
    serve_local(backups(), proxy, req).await
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    /// The router resolves ONE ConfigPaths per process (OnceLock), so these
    /// tests share one throwaway config tree and serialize on this lock —
    /// otherwise one test's remove_file lands inside another's request.
    fn lock() -> std::sync::MutexGuard<'static, ()> {
        crate::test_env::env_lock()
    }

    /// Point the tests at the throwaway config tree. OnceLock means these
    /// tests share one ConfigPaths, so they all use the same dir; under
    /// cfg(test) ConfigPaths itself resolves to this tree, so nothing here
    /// depends on which test touched paths() first.
    fn dir() -> &'static Path {
        test_tree()
    }

    fn body(resp: Response) -> Value {
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        let bytes = rt
            .block_on(axum::body::to_bytes(resp.into_body(), 1 << 20))
            .unwrap();
        serde_json::from_slice(&bytes).unwrap()
    }

    #[test]
    fn card_order_prunes_unknown_and_duplicate_ids() {
        let _g = lock();
        dir();
        fs::write(
            dir().join("card_order.json"),
            r#"{"left":["system","bogus","system","comfy"],"right":["livebench","nope"]}"#,
        )
        .unwrap();
        let got = body(card_order().unwrap());
        assert_eq!(
            got,
            json!({"order": {"left": ["system", "comfy"], "right": ["livebench"]}})
        );
    }

    #[test]
    fn card_order_answers_empty_without_a_file() {
        let _g = lock();
        dir();
        fs::remove_file(dir().join("card_order.json")).ok();
        assert_eq!(
            body(card_order().unwrap()),
            json!({"order": {"left": [], "right": []}})
        );
    }

    #[test]
    fn chat_order_keeps_live_cards_and_media_drops_stale() {
        let _g = lock();
        dir();
        fs::write(
            dir().join("services.json"),
            r#"{"strata_qwen3_8":{"id":"x"},"comfyui":{"id":"y"}}"#,
        )
        .unwrap();
        fs::write(
            dir().join("chat_order.json"),
            r#"["strata_qwen3_8","paiton-MXFP4","gone_card","backend-a.b_1","radiance","nope"]"#,
        )
        .unwrap();
        let got = body(chat_order().unwrap());
        assert_eq!(
            got,
            json!({"order": ["strata_qwen3_8", "paiton-MXFP4", "backend-a.b_1", "radiance"]})
        );
    }

    #[test]
    fn chat_order_prunes_to_media_only_when_services_json_is_missing() {
        // W.4: this used to assert `is_none()` (relay). app.py on a fresh tree
        // prunes against an empty SERVICES and answers 200, so the shell must
        // answer too — otherwise a first-run install with the backend down has
        // no chat-order answer at all.
        let _g = lock();
        dir();
        fs::remove_file(dir().join("services.json")).ok();
        fs::write(
            dir().join("chat_order.json"),
            r#"["strata_qwen3_8","paiton-MXFP4","radiance","nope"]"#,
        )
        .unwrap();
        assert_eq!(
            body(chat_order().unwrap()),
            json!({"order": ["paiton-MXFP4", "radiance"]})
        );
        fs::remove_file(dir().join("chat_order.json")).ok();
        assert_eq!(body(chat_order().unwrap()), json!({"order": []}));
    }

    #[test]
    fn services_or_fresh_default_answers_empty_on_first_run_not_when_corrupt() {
        let _g = lock();
        dir();
        let path = dir().join("services.json");
        let saved = std::fs::read(&path).ok();
        fs::remove_file(&path).ok();
        assert_eq!(services_or_fresh_default().unwrap(), json!({}));
        fs::write(&path, "{ not json").unwrap();
        assert!(services_or_fresh_default().is_none(), "corrupt file => relay");
        fs::remove_file(&path).ok();
        if let Some(b) = saved {
            fs::write(&path, b).unwrap();
        }
    }

    #[test]
    fn version_reads_two_lines_and_an_absent_stamp() {
        let _g = lock();
        dir();
        fs::write(dir().join("VERSION"), "0.5.634\n2026-12-24 03:10 UTC\n").unwrap();
        fs::remove_file(dir().join("BUILD_STAMP")).ok();
        assert_eq!(
            body(manager_version().unwrap()),
            json!({"version": "0.5.634", "date": "2026-12-24 03:10 UTC", "build": ""})
        );
    }

    #[test]
    fn version_is_not_invented_when_the_file_is_not_there() {
        let _g = lock();
        dir();
        fs::remove_file(dir().join("VERSION")).ok();
        assert!(manager_version().is_none(), "no VERSION => relay");
    }

    #[test]
    fn settings_passes_the_file_through_verbatim() {
        let _g = lock();
        dir();
        fs::write(
            dir().join("dashboard-settings.json"),
            "{\n  \"welcome_shown\": true,\n  \"cost_per_kwh\": 0.12\n}\n",
        )
        .unwrap();
        assert_eq!(
            body(settings().unwrap()),
            json!({"welcome_shown": true, "cost_per_kwh": 0.12})
        );
    }

    #[test]
    fn settings_falls_back_to_an_empty_object_like_app_py() {
        // app.py's _load_settings returns {} for a missing file, unreadable
        // file, or a top level that is not a dict. Same here — with a config
        // dir configured, {} is a fact about the file, not a guess.
        let _g = lock();
        dir();
        let f = dir().join("dashboard-settings.json");
        fs::remove_file(&f).ok();
        assert_eq!(body(settings().unwrap()), json!({}));
        fs::write(&f, "not json").unwrap();
        assert_eq!(body(settings().unwrap()), json!({}));
        fs::write(&f, "[1,2]").unwrap();
        assert_eq!(body(settings().unwrap()), json!({}));
        fs::remove_file(&f).ok();
    }

    #[test]
    fn updater_mode_reports_a_plain_repo_checkout() {
        let _g = lock();
        dir();
        fs::create_dir_all(dir().join(".git")).unwrap();
        std::env::remove_var("APPIMAGE");
        assert_eq!(
            body(updater_mode().unwrap()),
            json!({"success": true, "self_update": true, "appimage": false, "git_checkout": true})
        );
    }

    #[test]
    fn updater_mode_knows_an_appimage_payload_cannot_self_update() {
        let _g = lock();
        dir();
        fs::remove_dir_all(dir().join(".git")).ok();
        std::env::set_var("APPIMAGE", "/nope/LLM-Manager.AppImage");
        assert_eq!(
            body(updater_mode().unwrap()),
            json!({"success": true, "self_update": false, "appimage": true, "git_checkout": false})
        );
        std::env::set_var("APPIMAGE", ""); // bool('') is False in app.py
        assert_eq!(body(updater_mode().unwrap())["appimage"], json!(false));
        std::env::remove_var("APPIMAGE");
    }

    #[test]
    fn backups_lists_archives_newest_first_and_ignores_the_rest() {
        let _g = lock();
        dir();
        let b = dir().join("backups");
        fs::create_dir_all(&b).unwrap();
        for n in [
            "stack-20260101-000000.tar.gz",
            "stack-20260103-000000.tar.gz",
            "stack-20260102-000000.tar.gz",
            "not-a-backup.tar.gz",
            "stack-keep.zip",
        ] {
            fs::write(b.join(n), n).unwrap();
        }
        let got = body(backups().unwrap());
        let names: Vec<&str> = got["backups"]
            .as_array()
            .unwrap()
            .iter()
            .map(|r| r["name"].as_str().unwrap())
            .collect();
        assert_eq!(
            names,
            [
                "stack-20260103-000000.tar.gz",
                "stack-20260102-000000.tar.gz",
                "stack-20260101-000000.tar.gz"
            ]
        );
        assert_eq!(got["backups"][0]["size"], json!(28)); // len of its own name
        assert!(got["backups"][0]["created"].as_i64().unwrap() > 0);
    }

    #[test]
    fn backups_answers_an_empty_list_when_the_dir_does_not_exist() {
        let _g = lock();
        dir();
        fs::remove_dir_all(dir().join("backups")).ok();
        assert_eq!(
            body(backups().unwrap()),
            json!({"success": true, "backups": []})
        );
    }
}
