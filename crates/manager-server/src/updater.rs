//! Phase G.2: the updater read-side, answered by the shell.
//!
//!   GET /api/updater/check           both shapes (git comparison or releases)
//!   GET /api/updater/rollback-info   newest pre-update commit != HEAD
//!
//! /api/updater/mode has answered here since Phase D (config_read.rs); the
//! apply/rollback POSTs deliberately STAY RELAYED: they restart the process
//! that owns them (and on H, what restarts is a shell question, not a
//! backend one). Like config_read's updater_mode, these need
//! MANAGER_REPO_DIR (the checkout this install describes) — unset => relay.
//! rollback-info additionally needs LLM_MANAGER_CONFIG_DIR (update_history.json
//! lives in the shared config tree the Python writer uses).
//!
//! Mirrored semantics, each against app.py (line numbers at write time):
//! * `_git` (l.9972): `git …` with cwd=REPO_DIR, combined stdout+stderr
//!   TRIMMED, ok = rc==0, a spawn failure is (false, str(error)) — that is
//!   why the git-shape check can answer "git fetch failed: …" with an OS
//!   error string on a box with no git (documented at app.py l.10321).
//! * `check` release shape (l.10194): fires on ?shape=release, an AppImage
//!   payload, or a missing .git. `_release_latest` is a two-step fetch —
//!   api.github.com can 403 from residential IPs, so the auth-free
//!   github.com/.../releases/latest redirect still yields the tag from the
//!   final URL — cached in memory for 6 h (RELEASE_TTL), ?force=1 skips.
//!   'up_to_date' only counts a real version bump (an unparseable tag
//!   parses to () and never nags).
//! * `check` git shape: fetch --quiet origin main (60 s), HEAD vs
//!   origin/main, then log/diff-stat/rev-list counts; lists capped by
//!   installer.cap_update_list at MAX_UPDATE_LIST_ITEMS=200 with the
//!   '… N more' trailer line.
//! * `rollback-info` (l.10511) + `_rollback_target` (l.10487): walk
//!   update_history.json newest-last REVERSED, first entry whose 'sha' is
//!   truthy and != HEAD. 'commit' is None (never an error string) when git
//!   fails — the rule the l.10520 comment calls out.
//!
//! Deliberate divergences, all in transport-failure message text:
//! urllib's str(e) ('HTTP Error 403: Forbidden') vs reqwest's; the wrapper
//! prefixes ('GitHub is not reachable (', ' / ', ' / )', 120-char cuts) are
//! identical. Non-dict rows in update_history.json make Python raise; the
//! shell skips them.

use axum::extract::Request;
use axum::response::Response;
use axum::extract::State;
use serde_json::{json, Value};
use std::path::Path;

use crate::config_read::{json_status, paths, serve_local};
use crate::proxy;

const RELEASE_REPO: &str = "SliverFold/LLM-Manager"; // app.py l.10171
const RELEASE_TTL_SECS: u64 = 6 * 3600; // app.py l.10172
const MAX_UPDATE_LIST_ITEMS: usize = 200; // installer.py l.1079
const UA: &str = "vllm-model-manager";

/// app.py `_git` (l.9972). `pub(crate)`: Phase I.3's write side
/// (`updater_write.rs`) runs the same subprocess contract for pull/reset.
pub(crate) fn git(repo: &Path, args: &[&str], timeout_s: u64) -> (bool, String) {
    use std::io::Read;
    use std::process::{Command, Stdio};
    let mut cmd = Command::new("git");
    cmd.args(args)
        .current_dir(repo)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => return (false, e.to_string()),
    };
    let out_h = child.stdout.take().map(|mut p| {
        std::thread::spawn(move || {
            let mut buf = Vec::new();
            let _ = p.read_to_end(&mut buf);
            buf
        })
    });
    let err_h = child.stderr.take().map(|mut p| {
        std::thread::spawn(move || {
            let mut buf = Vec::new();
            let _ = p.read_to_end(&mut buf);
            buf
        })
    });
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(timeout_s);
    let status = loop {
        match child.try_wait() {
            Ok(Some(s)) => break s,
            Ok(None) => {
                if std::time::Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return (false, "timeout".into());
                }
                std::thread::sleep(std::time::Duration::from_millis(50));
            }
            Err(_) => break std::process::ExitStatus::default(),
        }
    };
    let stdout = out_h
        .map(|h| h.join().unwrap_or_default())
        .unwrap_or_default();
    let stderr = err_h
        .map(|h| h.join().unwrap_or_default())
        .unwrap_or_default();
    let text = format!(
        "{}{}",
        String::from_utf8_lossy(&stdout),
        String::from_utf8_lossy(&stderr)
    );
    (
        status.code().unwrap_or(-1) == 0,
        text.trim().to_string(),
    )
}

/// app.py `_manager_version` (l.9981): VERSION line 1, default '0.5.0'.
/// (config_read::manager_version RELAYS when VERSION is unreadable — a
/// different, stricter choice for the footer; inside check/rollback-info
/// app.py falls back to '0.5.0', so this helper does too.)
pub(crate) fn version_local(repo: &Path) -> String {
    match std::fs::read_to_string(repo.join("VERSION")) {
        Ok(raw) => {
            let lines: Vec<&str> = raw.trim().lines().collect();
            let first = lines.first().map(|l| l.trim()).unwrap_or("");
            if first.is_empty() {
                "0.5.0".into()
            } else {
                first.into()
            }
        }
        Err(_) => "0.5.0".into(),
    }
}

/// app.py l.10258/10202: bool(APPIMAGE) or '/.mount_' in resolved REPO_DIR.
fn appimage_shape(repo: &Path) -> bool {
    let appimage_env = std::env::var("APPIMAGE").ok().filter(|s| !s.is_empty());
    let resolved = std::fs::canonicalize(repo).unwrap_or_else(|_| repo.to_path_buf());
    appimage_env.is_some() || resolved.to_string_lossy().contains("/.mount_")
}

/// app.py `_version_tuple` (l.10188): first 3 digit runs, () when none.
fn version_tuple(v: &str) -> Vec<u64> {
    let mut out = Vec::new();
    let bytes = v.as_bytes();
    let mut i = 0;
    while i < bytes.len() && out.len() < 3 {
        if bytes[i].is_ascii_digit() {
            let mut j = i;
            while j < bytes.len() && bytes[j].is_ascii_digit() {
                j += 1;
            }
            out.push(v[i..j].parse::<u64>().unwrap_or(0));
            i = j;
        } else {
            i += 1;
        }
    }
    out
}

/// app.py `_release_repo` (l.10176).
fn release_slug(repo: &Path) -> String {
    let (ok, url) = git(repo, &["config", "--get", "remote.origin.url"], 30);
    if ok && !url.is_empty() {
        if let Some(m) = regex::Regex::new(r"[:/]([^/]+)/([^/]+?)(?:\.git)?/?$")
            .unwrap()
            .captures(url.trim())
        {
            if !m[1].is_empty() && !m[2].is_empty() {
                return format!("{}/{}", &m[1], &m[2]);
            }
        }
    }
    RELEASE_REPO.into()
}

/// app.py `_release_latest` (l.10194), including the 6 h in-memory cache.
async fn release_latest(repo: &Path, force: bool) -> Result<Value, String> {
    use std::sync::{Mutex, OnceLock};
    static CACHE: OnceLock<Mutex<Option<(std::time::Instant, Value)>>> = OnceLock::new();
    let cache = CACHE.get_or_init(|| Mutex::new(None));
    if !force {
        if let Some((at, data)) = cache.lock().unwrap().as_ref() {
            if at.elapsed().as_secs() < RELEASE_TTL_SECS {
                return Ok(data.clone());
            }
        }
    }
    let slug = release_slug(repo);
    let client = reqwest::Client::builder()
        .user_agent(UA)
        .timeout(std::time::Duration::from_secs(15))
        .build()
        .unwrap_or_default();
    let mut rel: Option<Value> = None;
    let first_err = match client
        .get(format!("https://api.github.com/repos/{slug}/releases/latest"))
        .send()
        .await
    {
        Ok(r) if r.status().is_success() => match r.json::<Value>().await {
            Ok(v) => {
                rel = Some(v);
                None
            }
            Err(e) => Some(e.to_string()),
        },
        Ok(r) => Some(format!("HTTP Status: {}", r.status())),
        Err(e) => Some(e.to_string()),
    };
    if first_err.is_some() {
        // Two-step shape: the auth-free redirect still names the release.
        let second = match client
            .get(format!("https://github.com/{slug}/releases/latest"))
            .send()
            .await
        {
            Ok(r) if r.status().is_success() => {
                let url = r.url().to_string();
                let tag = url
                    .trim_end_matches('/')
                    .rsplit('/')
                    .next()
                    .unwrap_or("")
                    .to_string();
                if tag.is_empty() {
                    Ok(None)
                } else {
                    Ok(Some(json!({
                        "tag_name": tag, "name": tag,
                        "html_url": format!("https://github.com/{slug}/releases/tag/{tag}"),
                    })))
                }
            }
            Ok(r) => Err(format!("HTTP Status: {}", r.status())),
            Err(e) => Err(e.to_string()),
        };
        match second {
            Ok(Some(v)) => rel = Some(v),
            Ok(None) => {
                let e1 = first_err.unwrap_or_default();
                return Err(format!(
                    "GitHub answered but named no release ({})",
                    e1.chars().take(120).collect::<String>()
                ));
            }
            Err(e2) => {
                let e1 = first_err.unwrap_or_default();
                return Err(format!(
                    "GitHub is not reachable ({} / {})",
                    e1.chars().take(120).collect::<String>(),
                    e2.chars().take(120).collect::<String>()
                ));
            }
        }
    }
    let rel = rel.unwrap();
    let tag = rel
        .get("tag_name")
        .map(|v| match v {
            Value::String(s) => s.clone(),
            Value::Null => String::new(),
            other => other.to_string(),
        })
        .unwrap_or_default();
    let assets: Vec<Value> = rel
        .get("assets")
        .and_then(|a| a.as_array())
        .cloned()
        .unwrap_or_default()
        .iter()
        .filter(|a| a.get("name").map(|n| !n.is_null() && n != &json!("")).unwrap_or(false))
        .map(|a| {
            json!({
                "name": a.get("name").and_then(|v| v.as_str()).unwrap_or(""),
                "label": a.get("label").and_then(|v| v.as_str()).unwrap_or(""),
                "size": a.get("size").and_then(|v| v.as_u64()).unwrap_or(0),
                "url": a.get("browser_download_url")
                    .and_then(|v| v.as_str())
                    .unwrap_or(""),
            })
        })
        .collect();
    let data = json!({
        "tag": tag,
        "version": tag.strip_prefix('v').unwrap_or(&tag),
        "name": rel.get("name").and_then(|v| v.as_str()).filter(|s| !s.is_empty()).unwrap_or(&tag),
        "date": rel.get("published_at").and_then(|v| v.as_str()).unwrap_or("").chars().take(10).collect::<String>(),
        "url": rel.get("html_url").and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .unwrap_or(&format!("https://github.com/{slug}/releases/latest")),
        "assets": assets,
        "notes": rel.get("body").and_then(|v| v.as_str()).unwrap_or("").chars().take(4000).collect::<String>(),
    });
    *cache.lock().unwrap() = Some((std::time::Instant::now(), data.clone()));
    Ok(data)
}

/// installer.py `cap_update_list` (l.1082).
fn cap_update_list(lines: Vec<String>) -> Vec<String> {
    if lines.len() <= MAX_UPDATE_LIST_ITEMS {
        return lines;
    }
    let extra = lines.len() - MAX_UPDATE_LIST_ITEMS;
    let mut out: Vec<String> = lines.into_iter().take(MAX_UPDATE_LIST_ITEMS).collect();
    out.push(format!(
        "… {} more (run `git log HEAD..origin/main` for all)",
        extra
    ));
    out
}

async fn check_local(params: &std::collections::HashMap<String, String>, repo: &Path) -> Response {
    let get = |k: &str| params.get(k).cloned().unwrap_or_default();
    let forced = matches!(get("force").to_lowercase().as_str(), "1" | "true" | "yes");
    let is_git = repo.join(".git").exists();
    if get("shape").to_lowercase() == "release" || appimage_shape(&repo) || !is_git {
        return match release_latest(&repo, forced).await {
            Err(msg) => json_status(
                axum::http::StatusCode::BAD_GATEWAY,
                json!({"success": false, "shape": "release", "message": msg}),
            ),
            Ok(data) => {
                let cur = version_local(&repo);
                let latest = version_tuple(
                    data.get("version").and_then(|v| v.as_str()).unwrap_or(""),
                );
                let uptodate = !latest.is_empty() && latest <= version_tuple(&cur);
                json_status(
                    axum::http::StatusCode::OK,
                    json!({
                        "success": true,
                        "shape": "release",
                        "version": cur,
                        "latest": data,
                        "up_to_date": uptodate,
                    }),
                )
            }
        };
    }
    // git shape
    let (ok, out) = git(&repo, &["fetch", "--quiet", "origin", "main"], 60);
    if !ok {
        return json_status(
            axum::http::StatusCode::INTERNAL_SERVER_ERROR,
            json!({
                "success": false,
                "message": format!(
                    "git fetch failed: {}",
                    out.chars().take(300).collect::<String>()
                )
            }),
        );
    }
    let (ok_local, local) = git(&repo, &["rev-parse", "HEAD"], 30);
    let (ok_remote, remote) = git(&repo, &["rev-parse", "origin/main"], 30);
    if !(ok_local && ok_remote) {
        return json_status(
            axum::http::StatusCode::INTERNAL_SERVER_ERROR,
            json!({"success": false,
                   "message": "This is not a git checkout with a HEAD — run the updater from the repo clone."}),
        );
    }
    let cur = version_local(&repo);
    if local == remote {
        return json_status(
            axum::http::StatusCode::OK,
            json!({
                "success": true,
                "up_to_date": true,
                "commit": local.chars().take(8).collect::<String>(),
                "version": cur,
            }),
        );
    }
    let (_, commits) = git(&repo, &["log", "--pretty=format:%h %s", "HEAD..origin/main"], 30);
    let (_, diffstat) = git(&repo, &["diff", "--stat", "HEAD..origin/main"], 30);
    let (_, behind) = git(&repo, &["rev-list", "--count", "HEAD..origin/main"], 30);
    let (_, ahead) = git(&repo, &["rev-list", "--count", "origin/main..HEAD"], 30);
    json_status(
        axum::http::StatusCode::OK,
        json!({
            "success": true,
            "up_to_date": false,
            "commit": local.chars().take(8).collect::<String>(),
            "remote_commit": remote.chars().take(8).collect::<String>(),
            "behind": behind.trim().parse::<i64>().unwrap_or(0),
            "ahead": ahead.trim().parse::<i64>().unwrap_or(0),
            "commits": cap_update_list(splitlines(&commits)),
            "diffstat": cap_update_list(splitlines(&diffstat)),
            "version": cur,
        }),
    )
}

/// python str.splitlines() on already-trimmed output ('' -> []).
fn splitlines(s: &str) -> Vec<String> {
    if s.is_empty() {
        return Vec::new();
    }
    s.lines().map(|l| l.to_string()).collect()
}

fn urlquery(qs: &str) -> std::collections::HashMap<String, String> {
    let mut out = std::collections::HashMap::new();
    for pair in qs.split('&') {
        if pair.is_empty() {
            continue;
        }
        let (k, v) = pair.split_once('=').unwrap_or((pair, ""));
        out.insert(pct(k), pct(v));
    }
    out
}

fn pct(s: &str) -> String {
    // percent-decode over BYTES (query strings can carry UTF-8 %XX runs);
    // from_utf8_lossy mirrors urllib's errors='replace' half-decodes.
    let bytes = s.as_bytes();
    let mut buf: Vec<u8> = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        match bytes[i] {
            b'%' if i + 2 < bytes.len() => {
                match u8::from_str_radix(&s[i + 1..i + 3], 16) {
                    Ok(v) => {
                        buf.push(v);
                        i += 3;
                    }
                    Err(_) => {
                        buf.push(b'%');
                        i += 1;
                    }
                }
            }
            b'+' => {
                buf.push(b' ');
                i += 1;
            }
            c => {
                buf.push(c);
                i += 1;
            }
        }
    }
    String::from_utf8_lossy(&buf).into_owned()
}

fn rollback_history() -> Option<Vec<Value>> {
    let dir = paths().config_dir.as_ref()?; // unset => we cannot know => relay
    let raw = std::fs::read_to_string(dir.join("update_history.json"))
        .unwrap_or_default(); // missing/unreadable -> [] (app.py's except)
    match serde_json::from_str::<Value>(&raw) {
        Ok(Value::Array(items)) => Some(items),
        _ => Some(Vec::new()), // non-list JSON -> [] (app.py's isinstance guard)
    }
}

fn rollback_local() -> Option<Response> {
    let repo = paths().repo_dir.clone()?;
    let history = rollback_history()?; // config dir unset => we cannot know
    let (ok, head) = git(&repo, &["rev-parse", "HEAD"], 30);
    let mut target: Option<Value> = None;
    if ok {
        for h in history.iter().rev() {
            let sha = h.get("sha").and_then(|v| v.as_str()).unwrap_or("");
            if !sha.is_empty() && sha != head {
                target = Some(h.clone());
                break;
            }
        }
    }
    Some(json_status(
        axum::http::StatusCode::OK,
        json!({
            "success": true,
            "available": target.is_some(),
            "target": target,
            "commit": if ok {
                Value::String(head.chars().take(8).collect::<String>())
            } else {
                Value::Null
            },
            "git_checkout": ok,
            "version": version_local(&repo),
        }),
    ))
}

pub async fn handle_check(State(proxy): State<proxy::Proxy>, req: Request) -> Response {
    // Gated exactly like the other local answers (serve_local_gated): the
    // shell must not answer API routes ahead of the pairing wall.
    let params = urlquery(req.uri().query().unwrap_or(""));
    let local = match paths().repo_dir.as_ref() {
        Some(repo) => Some(check_local(&params, repo).await),
        None => None, // no checkout to describe => the backend answers
    };
    serve_local(local, proxy, req).await
}

pub async fn handle_rollback_info(State(proxy): State<proxy::Proxy>, req: Request) -> Response {
    serve_local(rollback_local(), proxy, req).await
}
