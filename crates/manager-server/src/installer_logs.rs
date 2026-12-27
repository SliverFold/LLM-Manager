//! Phase D.14: the installer cards' "last run" line answered by the shell.
//!
//! `GET /api/installer/last-logs` is pure filesystem fact: installer.py's
//! `latest_installer_log_times` walks `~/logs`, regex-matches names, and
//! keeps the newest mtime per kind. No registry, no subprocess — the same
//! class Phase D answers (config_read.rs's two rules).
//!
//! The SIBLING endpoint deliberately does NOT move here.
//! `GET /api/installer/logs/<kind>` — even its `?file=` tail branch — starts
//! with `list_installer_logs`, which prepends the installer's in-memory
//! `JOBS` entry when a job for that kind is running (running=True + job_id,
//! the "in progress" marker the log dialog shows during an install). That
//! registry lives in the backend's memory and cannot be seen from a second
//! process; answering from disk alone would drop the marker exactly while a
//! job runs, and a listing that silently goes stale mid-install is the kind
//! of partial-wrong answer Phase D promises not to ship. The tail itself is
//! trivial (200 KB bounded, `read_installer_log`) but the entries list rides
//! in the same response, so the whole route relays.
//!
//! Mirrored semantics, with the Python-visible reason for each:
//! * `latest_installer_log_times`: the three named patterns from
//!   _INSTALLER_LOG_PATTERNS (paiton/strata/radiance) win before the generic
//!   `(install|update|uninstall)_<kind>_` scan, per file, first match wins
//!   (the `for…else`), then `break`.
//! * ties break by DIR ORDER because Python keeps the FIRST max (strict `>`);
//!   iterdir order is the same plain readdir both processes see.
//! * a file Python stats with `Path.stat` (follows symlinks) — same here via
//!   metadata(); a name that fails to stat is skipped like `except OSError`.
//! * missing ~/logs is the all-None map (LOG_DIR.exists() guard), a fact.

use axum::extract::{Request, State};
use axum::response::Response;
use regex::Regex;
use serde_json::{json, Value};
use std::path::{Path, PathBuf};

use crate::config_read::{json_response, serve_local};
use crate::proxy;

/// installer.py: LOG_DIR = Path.home() / 'logs' (no env override).
fn logs_dir(home: &Path) -> PathBuf {
    home.join("logs")
}

/// installer.py:_LAST_LOG_KINDS (order irrelevant in the answer — Flask
/// sorts keys — kept as the literal for the generic scan).
const LAST_LOG_KINDS: [&str; 32] = [
    "vllm", "paiton", "radiance", "lmstudio", "llamacpp", "ollama", "strata", "hermes",
    "openviking", "vcc", "comfyui", "guidellm", "intel", "qwen", "codex", "aider", "opencode",
    "openclaw", "openhands", "localai", "litellm", "invokeai", "wangp", "fugue", "acestep",
    "diffrhythm", "musicgpt", "sglang", "tensorrt", "koboldcpp", "llamafile", "basalt",
];

/// installer.py:_INSTALLER_LOG_PATTERNS (insertion order matters per file:
/// these are tried first, in this order).
fn kind_patterns() -> [(&'static str, &'static str); 3] {
    [
        ("paiton", r"^(?:paiton(?:_(download))?|uninstall_paiton)_(\d+)\.log$"),
        ("strata", r"^(?:strata(?:_(download))?|uninstall_strata)_(\d+)\.log$"),
        ("radiance", r"^(?:radiance(?:_(dl))?|uninstall_radiance)_(\d+)\.log$"),
    ]
}

/// installer.py:_installer_log_pattern generic form; metacharacters in the
/// kind escaped (the route allow-lists [a-z0-9]+ anyway; escaping keeps the
/// builder honest, same comment as Python's).
fn generic_pattern(kind: &str) -> String {
    let escaped: String = kind
        .chars()
        .map(|c| if "\\^$.|?*+()[]{}".contains(c) { format!("\\{c}") } else { c.to_string() })
        .collect();
    format!(r"^(install|update|uninstall)_{}_(\d+)\.log$", escaped)
}

/// (mtime_secs, name) for every plain file in dir, in readdir order.
/// Python stats through symlinks (Path.stat / is_file); std::fs::metadata
/// matches that (entry.file_type() would NOT — it reads the link itself).
fn dir_files(dir: &Path) -> Vec<(f64, String)> {
    let mut out = Vec::new();
    if let Ok(rd) = std::fs::read_dir(dir) {
        for entry in rd.flatten() {
            let Ok(md) = std::fs::metadata(entry.path()) else { continue };
            if !md.is_file() {
                continue;
            }
            let mtime = md
                .modified()
                .ok()
                .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                .map(|d| d.as_secs_f64())
                .unwrap_or(0.0);
            out.push((mtime, entry.file_name().to_string_lossy().into_owned()));
        }
    }
    out
}

/// GET /api/installer/last-logs (app.py:get_installer_last_logs +
/// installer.py:latest_installer_log_times).
pub fn last_logs(home: &Path) -> Response {
    let dir = logs_dir(home);
    let specials: Vec<(&'static str, Regex)> = kind_patterns()
        .into_iter()
        .map(|(k, p)| (k, Regex::new(p).unwrap()))
        .collect();
    let generic: Vec<(&'static str, Regex)> = LAST_LOG_KINDS
        .iter()
        .map(|k| (*k, Regex::new(&generic_pattern(k)).unwrap()))
        .collect();

    // every kind starts None; Flask sorts the keys on the way out
    let mut latest: Vec<(&'static str, Option<Value>)> =
        LAST_LOG_KINDS.iter().map(|k| (*k, None)).collect();

    for (mtime, name) in dir_files(&dir) {
        // kind_rx first (dict insertion order); the for/else means the
        // generic scan only runs when NO special pattern matched.
        let mut hit: Option<(&'static str, String)> = None;
        for (kind, rx) in &specials {
            if rx.is_match(&name) {
                // paiton/strata/radiance names carry the action only in the
                // uninstall_ prefix; installs and downloads both read as
                // "install".
                let act = if name.starts_with("uninstall_") { "uninstall" } else { "install" };
                hit = Some((*kind, act.to_string()));
                break;
            }
        }
        if hit.is_none() {
            for (kind, rx) in &generic {
                if let Some(c) = rx.captures(&name) {
                    hit = Some((*kind, c[1].to_string()));
                    break;
                }
            }
        }
        if let Some((kind, action)) = hit {
            // strict `>`: a tie keeps the earlier dir entry, like Python.
            if let Some(slot) = latest.iter_mut().find(|(k, _)| *k == kind).map(|(_, v)| v) {
                match slot {
                    Some(cur) => {
                        let cur_ts = cur["ts"].as_f64().unwrap_or(0.0);
                        if mtime > cur_ts {
                            *slot = Some(json!({ "ts": mtime, "action": action }));
                        }
                    }
                    None => *slot = Some(json!({ "ts": mtime, "action": action })),
                }
            }
        }
    }

    let map: serde_json::Map<String, Value> = latest
        .into_iter()
        .map(|(k, v)| (k.to_string(), v.unwrap_or(Value::Null)))
        .collect();
    json_response(json!({ "last": map, "success": true }))
}

pub async fn handle_last_logs(State(proxy): State<proxy::Proxy>, req: Request) -> Response {
    match crate::home_logs::home_dir() {
        // A missing ~/logs is Python's all-None map — a fact, not a guess.
        Some(home) => serve_local(Some(last_logs(&home)), proxy, req).await,
        None => serve_local(None, proxy, req).await,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    fn tmp() -> PathBuf {
        let p = std::env::temp_dir().join(format!("mgr-inst-{}-one", std::process::id()));
        fs::remove_dir_all(&p).ok();
        fs::create_dir_all(p.join("logs")).unwrap();
        p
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
    fn last_logs_picks_newest_per_kind_and_skips_other_names() {
        let home = tmp();
        let logs = home.join("logs");
        fs::write(logs.join("install_vllm_1.log"), b"x").unwrap();
        fs::write(logs.join("update_comfyui_3.log"), b"z").unwrap();
        // _2 gets the latest mtime (sleep so the clock moves)
        std::thread::sleep(std::time::Duration::from_millis(1100));
        fs::write(logs.join("uninstall_vllm_2.log"), b"y").unwrap();
        fs::write(logs.join("notes.txt"), b"skip me").unwrap();
        fs::write(logs.join("uninstall_paiton_4.log"), b"w").unwrap();
        fs::write(logs.join("strata_5.log"), b"d").unwrap();
        let b = body(last_logs(&home));
        assert_eq!(b["last"]["vllm"]["action"], "uninstall");
        assert!(b["last"]["vllm"]["ts"].as_f64().unwrap() > b["last"]["comfyui"]["ts"].as_f64().unwrap());
        assert_eq!(b["last"]["comfyui"]["action"], "update");
        assert_eq!(b["last"]["paiton"]["action"], "uninstall");
        // plain strata_<n>.log is the SPECIAL pattern -> action 'install'
        assert_eq!(b["last"]["strata"]["action"], "install");
        assert_eq!(b["last"]["radiance"], Value::Null);
        assert!(b["last"].get("notes").is_none());
        assert_eq!(b["success"], true);
    }
}
