//! Phase D.5: three more reads the shell can answer with no state of its own —
//! `GET /api/comfyui/logs`, `GET /api/media/backend/logs` and
//! `GET /api/model-access/friends`.
//!
//! Why these: each answer is either the tail of an append-only file under
//! `~/logs/` or one plain JSON file. No registry, no subprocess, no cache the
//! backend has to refresh — the class Phase D allows (config_read.rs's two
//! rules). They also cover the two shapes a Phase-D handler needs beyond
//! services.json: a query-parameter whitelist (`slug`) and a non-config data
//! path (`~/.local/share/llm-manager/friends.json`, which app.py hardcodes via
//! `expanduser`, so the shell resolves it from HOME rather than from
//! `LLM_MANAGER_CONFIG_DIR`).
//!
//! Mirrored exactly (`app.py` as of the 0.5.633 branch point):
//!
//! * `get_comfyui_logs` — tail `~/logs/comfyui.log`, `lines` default **200**,
//!   and a missing file is `success: false` with the launch-hint message,
//!   byte-for-byte (it is the text the log panel shows).
//! * `media_backend_logs` — `slug` must be a key of `installer.MEDIA_BACKENDS`
//!   (the 13 keys are literals below; `tests/test_shell_parity_home_logs.py`
//!   fails if installer.py ever adds one) or it is a **400**; log file
//!   `~/logs/<slug>.log`, `lines` default **300**, and a missing file is
//!   `success: true` with `logs: ""` — the opposite of the ComfyUI route, which
//!   is exactly the kind of difference a rewrite silently flattens.
//! * `model_access_friends_list` + `_friends_load` — missing/corrupt/non-list
//!   file means `[]`; each entry projects to id, name, viking_user,
//!   `models` (`or []`, so null/""/0 also become []), rpm, created,
//!   `has_key` = truthiness of `litellm_key`.
//!
//! `lines` parsing is `request.args.get('lines', N, type=int)`: unparseable is
//! the default, not an error; `tail_file` then clamps to `max(1, lines)`.

use axum::extract::{Request, State};
use axum::response::{IntoResponse, Response};
use serde_json::{json, Value};
use std::path::{Path, PathBuf};

use crate::config_read::{json_response, serve_local};
use crate::flask_json::ApiResponse;
use crate::proxy;
use crate::service_logs::{lines_from_query, tail_file};
use axum::http::StatusCode;

/// installer.py:MEDIA_BACKENDS keys (0.5.633). Kept as literals so a new
/// backend is a deliberate change here plus a green parity test, not a shell
/// that answers 400 for a card the dashboard can launch.
const MEDIA_BACKENDS: [&str; 13] = [
    "invokeai", "wangp", "fugue", "localai", "litellm", "acestep", "diffrhythm", "musicgpt",
    "sglang", "tensorrt", "koboldcpp", "llamafile", "basalt",
];

/// app.py:get_comfyui_logs's message. The em-dash and both script names are
/// part of the contract with the log panel.
const COMFYUI_MISSING: &str = "No log file yet — launch ComfyUI via the Start button on the \
                               ComfyUI card (or ~/Desktop/AI/comfyui-9070.sh / -9700.sh); \
                               output is captured there";

/// The home every `~/...` route resolves against. app.py reaches it through
/// `os.path.expanduser`, which reads DIFFERENT variables per OS, so the order is
/// Python's and not ours:
///
/// * posixpath.expanduser: `$HOME`, else `pwd.getpwuid(os.getuid()).pw_dir`.
///   The passwd lookup is deliberately not replicated — a home the shell cannot
///   see makes it relay instead of guessing, and the backend answers.
/// * ntpath.expanduser: `%USERPROFILE%`, else `%HOMEDRIVE%`+`%HOMEPATH%`, else no
///   expansion at all. **HOME is not part of the Windows rule.** A Windows box
///   with `HOME` in the environment (git-bash leftovers are common) must not have
///   the shell reading logs from a different folder than the backend does — which
///   is what the old HOME-first order did.
///
/// Empty values count as absent, which is a deliberate divergence: Python treats
/// a present-but-empty `USERPROFILE` as an empty string and glues the rest of the
/// path onto it ("/radiance/models"); the shell would rather relay than reproduce
/// that. Nothing real sets it empty.
pub(crate) fn home_dir() -> Option<PathBuf> {
    let rule = if cfg!(windows) { HomeRule::Nt } else { HomeRule::Posix };
    home_from_env(rule, |k| std::env::var_os(k))
}

/// Which expanduser's rules to follow. A parameter rather than a cfg block so
/// both rules are unit-testable on either OS — the divergence IS the bug.
#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub(crate) enum HomeRule {
    Posix,
    Nt,
}

fn home_from_env(
    rule: HomeRule,
    get: impl Fn(&str) -> Option<std::ffi::OsString>,
) -> Option<PathBuf> {
    let non_empty = |k: &str| get(k).filter(|v| !v.is_empty()).map(PathBuf::from);
    match rule {
        HomeRule::Posix => non_empty("HOME"),
        HomeRule::Nt => {
            if let Some(p) = non_empty("USERPROFILE") {
                return Some(p);
            }
            // ntpath.join(HOMEDRIVE, HOMEPATH). HOMEPATH always begins with a
            // separator, so the join is a concatenation, and it has to be built
            // with OsString: PathBuf::join uses the HOST's separator rules, which
            // on Linux would insert a '/' in front of '\Users\j'.
            let homepath = non_empty("HOMEPATH")?;
            let mut s = std::ffi::OsString::new();
            if let Some(drive) = get("HOMEDRIVE") {
                s.push(drive); // missing OR empty HOMEDRIVE is '' in Python
            }
            s.push(homepath);
            Some(PathBuf::from(s))
        }
    }
}

fn logs_dir(home: &Path) -> PathBuf {
    home.join("logs")
}

/// app.py:get_comfyui_logs — `tail_file(~/logs/comfyui.log, lines or 200)`.
pub fn comfyui_logs(home: &Path, lines: usize) -> Response {
    let log = logs_dir(home).join("comfyui.log");
    if log.exists() {
        json_response(json!({ "success": true, "logs": tail_file(&log, lines) }))
    } else {
        json_response(json!({ "success": false, "message": COMFYUI_MISSING }))
    }
}

/// app.py:media_backend_logs — whitelist first (a bad slug never touches the
/// filesystem), then the tail; a missing log is an empty success.
/// app.py: `if slug not in installer.MEDIA_BACKENDS`. Missing slug and a
/// traversal attempt are both "not a key", so they get the same 400.
pub fn slug_allowed(slug: Option<&str>) -> bool {
    matches!(slug, Some(s) if MEDIA_BACKENDS.contains(&s))
}

fn unknown_backend() -> Response {
    (
        StatusCode::BAD_REQUEST,
        ApiResponse(json!({ "success": false, "message": "unknown media backend" })),
    )
        .into_response()
}

/// `media_backend_logs` AFTER the whitelist: log file `~/logs/<slug>.log`, and
/// a missing file is a success with empty logs.
pub fn media_backend_logs(home: &Path, slug: &str, lines: usize) -> Response {
    let log = logs_dir(home).join(format!("{slug}.log"));
    let logs = if log.exists() {
        tail_file(&log, lines)
    } else {
        String::new()
    };
    json_response(json!({ "success": true, "logs": logs }))
}

/// Python truthiness as used by `_friends_load`'s projection: `f.get('models')
/// or []` and `bool(f.get('litellm_key'))`.
fn truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

/// app.py:model_access_friends_list over `_friends_load()`.
///
/// `_friends_load` wraps the whole read in a bare `except`, so a missing file,
/// an empty file, `not json at all` and a top-level object ALL answer `[]` —
/// four cases a rewrite is tempted to treat as errors. `None` here is reserved
/// for what app.py genuinely cannot do without an environment: no resolvable
/// home. It also stays `None` if an entry is not an object, which would raise
/// inside the comprehension and give Flask a 500 page the shell will not fake.
pub fn friends(home: &Path) -> Option<Response> {
    let empty = || json_response(json!({ "success": true, "friends": [] }));
    let file = home
        .join(".local/share/llm-manager/friends.json");
    let text = match std::fs::read_to_string(&file) {
        Ok(t) => t,
        Err(_) => return Some(empty()),
    };
    let list = match serde_json::from_str::<Value>(&text) {
        Ok(Value::Array(a)) => a,
        // unparseable, or a top-level object: _friends_load's except / isinstance
        // check both mean "no friends yet"
        Ok(_) | Err(_) => return Some(empty()),
    };
    let mut out = Vec::with_capacity(list.len());
    for entry in list {
        let obj = match entry {
            Value::Object(m) => m,
            _ => return None,
        };
        out.push(json!({
            "id": obj.get("id").cloned().unwrap_or(Value::Null),
            "name": obj.get("name").cloned().unwrap_or(Value::Null),
            "viking_user": obj.get("viking_user").cloned().unwrap_or(Value::Null),
            "models": if truthy(obj.get("models")) {
                obj["models"].clone()
            } else {
                Value::Array(Vec::new())
            },
            "rpm": obj.get("rpm").cloned().unwrap_or(Value::Null),
            "created": obj.get("created").cloned().unwrap_or(Value::Null),
            "has_key": truthy(obj.get("litellm_key")),
        }));
    }
    Some(json_response(json!({ "success": true, "friends": out })))
}

/// Query pairs in wire order. Shared with `model_browse` (D.17): the raw URI
/// is what we have before the proxy forwards it, and the order matters when a
/// parameter is repeated (`?service=a&service=b` keeps the first).
pub(crate) fn query_pairs(req: &Request) -> Vec<(String, String)> {
    req.uri()
        .query()
        .map(|q| {
            q.split('&')
                .filter_map(|p| p.split_once('='))
                .map(|(k, v)| (k.to_owned(), v.to_owned()))
                .collect()
        })
        .unwrap_or_default()
}

pub async fn handle_comfyui_logs(State(proxy): State<proxy::Proxy>, req: Request) -> Response {
    let lines = lines_from_query(req.uri().query(), 200);
    let local = home_dir().map(|h| comfyui_logs(&h, lines));
    serve_local(local, proxy, req).await
}

pub async fn handle_media_backend_logs(
    State(proxy): State<proxy::Proxy>,
    req: Request,
) -> Response {
    let lines = lines_from_query(req.uri().query(), 300);
    let slug = query_pairs(&req)
        .into_iter()
        .find(|(k, _)| k == "slug")
        .map(|(_, v)| v);
    // No slug at all is app.py's `slug = None`, which fails the whitelist and
    // returns the same 400 — so this only defers when HOME is unresolvable.
    // The slug is checked before anything else, exactly as app.py does it, so
    // a bad slug is a 400 here regardless of the environment; only a valid slug
    // with an unresolvable home defers to the backend.
    if !slug_allowed(slug.as_deref()) {
        return unknown_backend();
    }
    let local = home_dir().map(|h| media_backend_logs(&h, slug.as_deref().unwrap_or_default(), lines));
    serve_local(local, proxy, req).await
}

pub async fn handle_friends(State(proxy): State<proxy::Proxy>, req: Request) -> Response {
    let local = home_dir().and_then(|h| friends(&h));
    serve_local(local, proxy, req).await
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    // ---- the home rule is Python's, per OS --------------------------------
    // A table instead of set_var: the real functions read the process
    // environment, which cargo's tests share in one process and mutate in
    // parallel.
    fn table(pairs: &[(&str, &str)]) -> impl Fn(&str) -> Option<std::ffi::OsString> {
        let owned: Vec<(String, String)> =
            pairs.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect();
        move |k: &str| {
            owned
                .iter()
                .find(|(name, _)| name == k)
                .map(|(_, v)| std::ffi::OsString::from(v))
        }
    }

    #[test]
    fn posix_takes_home_and_never_userprofile() {
        assert_eq!(
            home_from_env(HomeRule::Posix, table(&[("HOME", "/home/j"), ("USERPROFILE", "C:\\Users\\j")])),
            Some(PathBuf::from("/home/j"))
        );
        // posixpath falls back to pwd.getpwuid, which the shell does not read.
        // No answer means relay, not a guess — and no USERPROFILE substitute.
        assert_eq!(
            home_from_env(HomeRule::Posix, table(&[("USERPROFILE", "/elsewhere")])),
            None
        );
        assert_eq!(
            home_from_env(HomeRule::Posix, table(&[("HOME", ""), ("USERPROFILE", "/elsewhere")])),
            None,
            "an empty HOME is falsy in Python's os.environ check"
        );
    }

    #[test]
    fn nt_takes_userprofile_and_ignores_home() {
        // The bug this change exists for: a Windows box with HOME in the
        // environment (git-bash leftovers) must not send the shell somewhere the
        // backend never looks.
        assert_eq!(
            home_from_env(HomeRule::Nt, table(&[("HOME", "/c/Users/j"), ("USERPROFILE", "C:\\Users\\j")])),
            Some(PathBuf::from("C:\\Users\\j"))
        );
        assert_eq!(
            home_from_env(HomeRule::Nt, table(&[("HOMEDRIVE", "C:"), ("HOMEPATH", "\\Users\\j")])),
            Some(PathBuf::from("C:\\Users\\j"))
        );
        assert_eq!(
            home_from_env(HomeRule::Nt, table(&[("HOMEDRIVE", ""), ("HOMEPATH", "\\Users\\j")])),
            Some(PathBuf::from("\\Users\\j")),
            "join('', x) is x in ntpath"
        );
        assert_eq!(home_from_env(HomeRule::Nt, table(&[("HOME", "/c/Users/j")])), None);
    }

    /// Byte-exact, not parsed: the whole point of Phase D is that the browser
    /// receives the same bytes Flask would have sent (config_read::tests::body
    /// parses, which would hide key order and the trailing newline).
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
    fn comfyui_tail_matches_the_python_shape() {
        let dir = std::env::temp_dir().join(format!("mgr-home-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(dir.join("logs")).unwrap();
        fs::write(dir.join("logs/comfyui.log"), "one\ntwo\nthree\n").unwrap();
        let got = body(comfyui_logs(&dir, 2));
        // Python: json.dumps({"success": True, "logs": "two\nthree\n"},
        //                   sort_keys=True, separators=(",", ":")) + "\n"
        assert_eq!(got, "{\"logs\":\"two\\nthree\\n\",\"success\":true}\n");
        let missing = body(comfyui_logs(&dir.join("nope"), 200));
        assert!(missing.starts_with("{\"message\":\"No log file yet \\u2014 launch"));
        assert!(missing.contains("\"success\":false"));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn media_backend_slug_whitelist_and_empty_log_rules() {
        let dir = std::env::temp_dir().join(format!("mgr-home-b-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(dir.join("logs")).unwrap();
        fs::write(dir.join("logs/invokeai.log"), "a\r\nb\nc\n").unwrap();

        assert!(slug_allowed(Some("invokeai")));
        assert!(!slug_allowed(Some("../etc/passwd")));
        assert!(!slug_allowed(None));
        let ok = body(media_backend_logs(&dir, "invokeai", 300));
        // tail_file keeps \r as its own line boundary (splitlines), so "a\r" and
        // "\nb\n" survive exactly as Python returns them — except that
        // app.py's tail_file collapses "\r\n" to "\n" when IS_WINDOWS, so on
        // Windows this same fixture tails as three plain lines.
        let tail = if cfg!(windows) { "a\\nb\\nc\\n" } else { "a\\r\\nb\\nc\\n" };
        assert_eq!(ok, format!("{{\"logs\":\"{tail}\",\"success\":true}}\n"));
        let empty = body(media_backend_logs(&dir, "wangp", 300));
        assert_eq!(empty, "{\"logs\":\"\",\"success\":true}\n");
        let bad = unknown_backend();
        assert_eq!(bad.status(), StatusCode::BAD_REQUEST);
        assert_eq!(
            body(bad),
            "{\"message\":\"unknown media backend\",\"success\":false}\n"
        );
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn friends_projection_follows_python_truthiness() {
        let dir = std::env::temp_dir().join(format!("mgr-home-f-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        let store = dir.join(".local/share/llm-manager");
        fs::create_dir_all(&store).unwrap();
        fs::write(
            store.join("friends.json"),
            r#"[{"id":"f1","name":"Ana","models":null,"litellm_key":"","rpm":0},
                {"name":"Bo","models":["m2"],"litellm_key":"k"}]"#,
        )
        .unwrap();
        let got = body(friends(&dir).unwrap());
        // Python: [projection(f) for f in json.load(friends.json)], envelope
        // sorted-key + trailing newline. Entry 1: models null -> [], empty key
        // -> has_key false, rpm 0 kept (0 is data, not missing). Entry 2: the
        // absent id/created/rpm are null, not omitted.
        // Expected bytes straight from the Python being mirrored
        // (json.dumps(sort_keys=True, separators=(",", ":")) + "\n"), not typed by hand:
        let want = concat!(
            r#"{"friends":[{"created":null,"has_key":false,"id":"f1","models":[],"name":"Ana","rpm":0,"viking_user":null},{"created":null,"has_key":true,"id":null,"models":["m2"],"name":"Bo","rpm":null,"viking_user":null}],"success":true}"#,
            "\n",
        );
        assert_eq!(got, want);
        // a store that is not there is _friends_load's bare except: [] is the
        // real answer, not an error and not a relay
        assert_eq!(
            body(friends(&dir.join("nothing")).unwrap()),
            "{\"friends\":[],\"success\":true}\n"
        );
        let _ = fs::remove_dir_all(&dir);
    }
}
