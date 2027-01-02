//! M.1: the Docker-backed media engines answered by the shell
//! (`MANAGER_MEDIA_OWNER=shell`).
//!
//! 1:1 port of app.py `radiance_media_start` (l.17089), `paiton_media_start`
//! (l.17127) and `media_stop` (l.17166), plus the three helpers they lean on:
//! `_media_docker_guard` (l.16940), `_docker_container_state` (l.16912) and
//! `_radiance_media_yaml` (l.16964). The `PAITON_MEDIA` table below is the
//! app.py dict (l.16880) copied verbatim, in dict order — order is load
//! bearing for the port-conflict loop and for `/api/media/status`'s row order.
//!
//! Flag OFF or Windows => relay untouched (routes registered cfg(unix) in
//! lib.rs, same rule as G.5). Unlike the ComfyUI launcher these engines are
//! not detached children: `docker run -d` hands the container to the daemon,
//! so a shell restart never orphans anything and the Manager owns nothing
//! in-process.
//!
//! Validation ORDER is copied exactly, including the inconsistency a reader
//! will notice: the two start routes check the docker guard BEFORE their body
//! validation, while `media_stop` resolves the container name (400 on a bad
//! engine) BEFORE the guard. A parity test pins both orders, because "fixing"
//! either one changes what a user sees when docker is missing.

// The whole module is unix-only (uid/gid, /dev/kfd, the docker CLI, regen's
// generated-script dir): Windows never registers these routes, so Windows
// never compiles them either — same inner-attribute rule as regen.rs.
#![cfg(unix)]

use std::path::{Path, PathBuf};
use std::time::Duration;

use axum::extract::{ConnectInfo, State};
use axum::response::Response;
use serde_json::{json, Map, Value};

use crate::config_read::json_status;
use crate::config_write::relay_untouched;
use crate::inst_probe::which;
use crate::proxy;
use crate::radiance_catalog::RADIANCE_MODELS;

// app.py:16874-16875 — media engine only; the LLM Radiance service keeps 8080.
pub const MEDIA_RADIANCE_CONTAINER: &str = "manager-media-radiance";
pub const MEDIA_RADIANCE_PORT: u16 = 8004;
pub const RADIANCE_IMAGE: &str = "ghcr.io/stilldeadcode/radiance:latest";

pub fn activated() -> bool {
    matches!(
        std::env::var("MANAGER_MEDIA_OWNER").ok().as_deref(),
        Some(v) if v == "shell"
    )
}

// ---------------------------------------------------------------- catalog

/// One `PAITON_MEDIA` entry. `cache_host_path` picks how `cache` is mounted:
/// true = a host directory (already home-resolved in python at import time,
/// stored here with a leading `~`), false = a named docker volume.
pub struct PaitonMedia {
    pub slug: &'static str,
    pub name: &'static str,
    pub kind: &'static str,
    pub port: u16,
    pub container: &'static str,
    pub image: &'static str,
    pub cache: &'static str,
    pub cache_host_path: bool,
    pub args: &'static [&'static str],
    pub user: bool,
    pub note: &'static str,
    pub url: &'static str,
}

pub const PAITON_MEDIA: &[PaitonMedia] = &[
    PaitonMedia {
        slug: "qwen-image-21",
        name: "Qwen-Image 2.1 (MXFP4)",
        kind: "image",
        port: 8191,
        container: "paiton-qwen-image21",
        image: "ghcr.io/eliovp/paiton-vllm-plugin:qwen-image21-mxfp4-rdna4-v1.1.0",
        cache: "paiton-qwen-image21-cache",
        cache_host_path: false,
        args: &[],
        user: false,
        note: "OpenAI-style image API on :8191; weights auto-download on first start",
        url: "https://github.com/Eliovp-BV/paiton-vllm-plugin/tree/main/models/Qwen-Image-2.1",
    },
    PaitonMedia {
        slug: "minimax-h3",
        name: "MiniMax H3 (video+audio)",
        kind: "video",
        port: 30000,
        container: "paiton-minimax-h3-v12",
        image: "ghcr.io/eliovp/paiton-vllm-plugin:minimax-h3-rdna4-v1.2.1@sha256:27e4c745bcf826b8d5ecc01eb61f53d325440a3785e7157e231881980cab2c5d",
        cache: "~/.cache/paiton/minimax-h3-v12",
        cache_host_path: true,
        args: &["http"],
        user: true,
        note: "POST /v1/videos/generations -> MP4 on :30000; first start downloads ~60 GB",
        url: "https://github.com/Eliovp-BV/paiton-vllm-plugin/tree/main/models/MiniMax-H3",
    },
    PaitonMedia {
        slug: "ltx-2-5",
        name: "LTX-2.5 (video+audio)",
        kind: "video",
        port: 30000,
        container: "paiton-ltx-2.5",
        image: "ghcr.io/eliovp/paiton-vllm-plugin:ltx-2.5-rdna4-v0.1.0@sha256:ec204b710b4536f1cb31785272d4996795522145d8abc7ccbc9442b9769c97a8",
        cache: "paiton-ltx-2.5-cache",
        cache_host_path: false,
        args: &[],
        user: false,
        note: "Gated weights — needs an HF token accepted for EliovpAI/LTX-2.5-FP8-Paiton-RDNA4; :30000",
        url: "https://github.com/Eliovp-BV/paiton-vllm-plugin/tree/main/models/LTX-2.5",
    },
];

pub fn paiton(slug: &str) -> Option<&'static PaitonMedia> {
    PAITON_MEDIA.iter().find(|m| m.slug == slug)
}

fn paiton_cache(spec: &PaitonMedia) -> String {
    if spec.cache_host_path {
        crate::inst_probe::expanduser(spec.cache)
    } else {
        spec.cache.to_string()
    }
}

// ---------------------------------------------------------------- guards

#[cfg(windows)]
const WIN_MSG: &str = "Radiance and Paiton run as Linux Docker containers, which this \
                       Windows install cannot run. Use ComfyUI or a Backend Installers \
                       engine for media generation here.";
const NO_DOCKER_MSG: &str = "Docker is not installed, and Radiance and Paiton run as Docker \
                             containers. Install Docker, or use ComfyUI / a Backend \
                             Installers engine for media generation here.";

/// `_media_docker_guard` — None when drivable, else the message to answer with.
pub fn media_docker_guard() -> Option<String> {
    #[cfg(windows)]
    {
        return Some(WIN_MSG.to_string());
    }
    #[cfg(not(windows))]
    {
        if which("docker").is_none() {
            return Some(NO_DOCKER_MSG.to_string());
        }
        None
    }
}

/// The app.py global handler's body for an exception that escaped a route
/// (app.py:8626) — the start routes' `int()` coercions can still raise.
fn internal_error(kind: &str) -> (u16, Value) {
    (
        500,
        serde_json::json!({
            "success": false,
            "message": format!("Internal error ({}) — details in the manager log and alerts", kind),
        }),
    )
}

// ---------------------------------------------------------------- docker

/// subprocess.run with stdout/stderr kept apart: the start routes report
/// `stderr or stdout or 'docker run failed'` and stop reports `stderr[:300]`,
/// so inst_probe::run_cmd's merged text is not enough here.
fn run_split(argv: &[String], timeout: Duration) -> Result<(i32, String, String), String> {
    use std::io::Read;
    let Some((head, rest)) = argv.split_first() else {
        return Err("empty command".into());
    };
    let mut cmd = std::process::Command::new(head);
    cmd.args(rest).stdin(std::process::Stdio::null());
    let mut child = cmd
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .map_err(|e| format!("{}", e))?;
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
    let deadline = std::time::Instant::now() + timeout;
    loop {
        match child.try_wait() {
            Ok(Some(st)) => {
                let code = st.code().unwrap_or(-1);
                let out = out_h.and_then(|h| h.join().ok()).unwrap_or_default();
                let err = err_h.and_then(|h| h.join().ok()).unwrap_or_default();
                return Ok((
                    code,
                    String::from_utf8_lossy(&out).to_string(),
                    String::from_utf8_lossy(&err).to_string(),
                ));
            }
            Ok(None) => {
                if std::time::Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    // subprocess.TimeoutExpired's str(): the argv repr plus the
                    // seconds. Quoted with python's list repr so a log line
                    // compares.
                    let joined = argv
                        .iter()
                        .map(|a| format!("'{}'", a.replace('\'', "\\'")))
                        .collect::<Vec<_>>()
                        .join(", ");
                    return Err(format!(
                        "Command '[{}]' timed out after {} seconds",
                        joined,
                        timeout.as_secs()
                    ));
                }
                std::thread::sleep(Duration::from_millis(20));
            }
            Err(e) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(format!("{}", e));
            }
        }
    }
}

// ---------------------------------------------------------------------------
// Q.3: POST /api/installer/paiton/update — installer.update_paiton_repo.
// Four git calls in the plugin checkout: read the old commit, tag
// pre-update-backup, discard local edits, pull --ff-only, read the new commit.
// Nothing in the manager process is involved, so the shell can answer it.
// ---------------------------------------------------------------------------

/// installer._git_in: `git <args>` inside the repo, stdout+stderr joined and
/// stripped, ok = exit 0. A missing git comes back as python's FileNotFoundError
/// text and a timeout as python's TimeoutExpired text, because
/// update_paiton_repo drops whatever string it gets straight into the card.
///
/// python passes cwd=repo; `git -C <repo>` resolves the same repo for these
/// four commands.
fn git_in(repo: &Path, args: &[&str], timeout: Duration) -> (bool, String) {
    if which("git").is_none() {
        return (false, crate::hermes_cli_write::py_spawn_err("git"));
    }
    let mut argv: Vec<String> = vec![
        "git".into(),
        "-C".into(),
        repo.display().to_string(),
    ];
    argv.extend(args.iter().map(|a| a.to_string()));
    match run_split(&argv, timeout) {
        Ok((code, out, err)) => (code == 0, format!("{out}{err}").trim().to_string()),
        Err(e) => (false, e),
    }
}

/// The success line, spelled exactly: U+2192 between short hashes, and the
/// rollback hint carries the repo path (flask_json ascii-escapes the arrow, so
/// the wire shows \u2192).
fn paiton_update_msg(old: &str, commit: &str, repo: &Path) -> String {
    format!(
        "Paiton repo updated {} \u{2192} {}. If it misbehaves: git -C {} reset --hard pre-update-backup",
        old,
        commit,
        repo.display()
    )
}

async fn paiton_update() -> Response {
    // Four git calls, the slow one allowed 120 s: never on the async runtime.
    let (code, payload) = tokio::task::spawn_blocking(paiton_update_body)
        .await
        .unwrap_or_else(|_| (200, json!({"success": false, "message": "update failed"})));
    respond(code, payload)
}

/// installer.update_paiton_repo, including its order: read the old hash, tag
/// the backup, discard local edits, pull, read the new hash. Pure apart from
/// the git calls, which git_in makes testable to mock.
fn paiton_update_body() -> (u16, Value) {
    let repo = crate::inst_probe::paiton_repo();
    if !repo.join(".git").exists() {
        return (
            200,
            json!({"success": false, "message": format!("Paiton repo not found at {}", repo.display())}),
        );
    }
    let (ok, old) = git_in(&repo, &["rev-parse", "--short", "HEAD"], Duration::from_secs(30));
    let old_s = if ok { old } else { "?".to_string() };
    // Tag first so a bad upstream release is one command away from being undone.
    git_in(&repo, &["tag", "-f", "pre-update-backup", "HEAD"], Duration::from_secs(30));
    // Discard local edits so the pull cannot conflict.
    git_in(&repo, &["checkout", "--", "."], Duration::from_secs(30));
    let (ok, out) = git_in(
        &repo,
        &["pull", "--ff-only", "--quiet", "origin", "main"],
        Duration::from_secs(120),
    );
    if !ok {
        return (
            200,
            json!({
                "success": false,
                // python slices [:300] over code points, not bytes
                "message": format!(
                    "git pull failed (fast-forward only): {}",
                    out.chars().take(300).collect::<String>()
                ),
            }),
        );
    }
    let (ok, commit) = git_in(&repo, &["rev-parse", "--short", "HEAD"], Duration::from_secs(30));
    let commit = if ok { commit } else { "?".to_string() };
    (
        200,
        json!({"success": true, "message": paiton_update_msg(&old_s, &commit, &repo)}),
    )
}

/// `_docker_container_state` — (running, present). Both a failed spawn and a
/// non-zero exit mean "no containers", not an error.
pub fn docker_container_state(name: &str) -> (bool, bool) {
    let ps = |all: bool| -> Option<String> {
        let filter = format!("name=^{}$", name);
        let mut argv: Vec<String> = vec!["docker".into(), "ps".into()];
        if all {
            argv.push("-a".into());
        }
        argv.push("-q".into());
        argv.push("--filter".into());
        argv.push(filter);
        match run_split(&argv, Duration::from_secs(10)) {
            Ok((0, out, _)) => Some(out),
            _ => None,
        }
    };
    match ps(false) {
        None => return (false, false),
        Some(out) if !out.trim().is_empty() => return (true, true),
        Some(_) => {}
    }
    match ps(true) {
        Some(out) => (false, !out.trim().is_empty()),
        None => (false, false),
    }
}

// ------------------------------------------------------------- coercion

/// python `int(x)` for the JSON types a body can carry: bools are 0/1, floats
/// truncate toward zero, strings take optional sign, surrounding space and
/// PEP 515 underscores. None = what python raises as ValueError.
fn py_int(v: &Value) -> Option<i64> {
    match v {
        Value::Bool(b) => Some(if *b { 1 } else { 0 }),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                return Some(i);
            }
            n.as_f64().map(|f| f.trunc() as i64)
        }
        Value::String(s) => {
            let t = s.trim();
            let (sign, body) = match t.strip_prefix('-') {
                Some(r) => (-1i64, r),
                None => (1i64, t.strip_prefix('+').unwrap_or(t)),
            };
            if body.is_empty() {
                return None;
            }
            let digits: String = body.chars().collect();
            if digits.contains("__") || digits.starts_with('_') || digits.ends_with('_') {
                return None;
            }
            let clean: String = digits.chars().filter(|c| *c != '_').collect();
            clean.parse::<i64>().ok().map(|i| sign * i)
        }
        _ => None,
    }
}

/// Truthiness for the `body.get(k) or default` fallbacks app.py uses.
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

/// `str(value)` for body values — same shape as alerts_write::py_str: null is
/// "None", bools are "True"/"False", numbers print as the JSON carried them.
fn py_str(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Null => "None".into(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        Value::Number(n) => n.to_string(),
        other => other.to_string(),
    }
}

/// `body.get(key) or ''`: the raw value when truthy (formatted with str(), so
/// a numeric body field prints as python prints it in the message), else ''.
fn py_or_str(body: &Map<String, Value>, key: &str) -> String {
    match body.get(key) {
        Some(v) if py_truth(v) => py_str(v),
        _ => String::new(),
    }
}

/// Which exception python's `int(x)` raises for a value py_int could not
/// coerce: strings are ValueError, everything else TypeError.
fn int_kind(v: &Value) -> &'static str {
    if v.is_string() {
        "ValueError"
    } else {
        "TypeError"
    }
}

/// `int(body.get(key) or default)` — falsy (0, "", null, false, [], {}) falls
/// back to the default and never reaches int(); the port field in particular
/// treats an explicit 0 as "not given".
fn py_or_int(body: &Map<String, Value>, key: &str, default: i64) -> Result<i64, &'static str> {
    match body.get(key) {
        Some(v) if py_truth(v) => py_int(v).ok_or_else(|| int_kind(v)),
        _ => Ok(default),
    }
}

fn body_str<'a>(body: &'a Map<String, Value>, key: &str) -> &'a str {
    body.get(key).and_then(Value::as_str).unwrap_or("")
}

// ------------------------------------------------------------- radiance yaml

/// `re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')`
fn model_id(name: &str) -> String {
    let mut out = String::new();
    for c in name.to_lowercase().chars() {
        if c.is_ascii_alphanumeric() {
            out.push(c);
        } else if !out.ends_with('-') {
            out.push('-');
        }
    }
    out.trim_matches('-').to_string()
}

/// `_radiance_media_yaml`'s text, byte for byte. Kind-aware on purpose: no
/// max-model-len / kv-cache / rope keys, those are LLM-only.
pub fn radiance_yaml(model_name: &str, kind: &str, file: &str, gpus: &[i64], port: i64) -> String {
    let cards = gpus
        .iter()
        .map(|g| g.to_string())
        .collect::<Vec<_>>()
        .join(", ");
    format!(
        "# Generated by LLM Manager (media engine, {kind})\n\
         server:\n  host: \"::\"\n  port: {port}\n\
         cards: [{cards}]\n\
         memory:\n  gpu-headroom-mib: 160\n\
         scheduler:\n  load-timeout: 1800s\n\
         models:\n  {model_id}:\n    model: /models/{file}\n    tp: {tp}\n",
        kind = kind,
        port = port,
        cards = cards,
        model_id = model_id(model_name),
        file = file,
        tp = gpus.len(),
    )
}

/// Writes `scripts/generated/media/radiance_media.yaml` (python resolves
/// relative against the repo root; regen::scripts_dir does the same) and
/// returns (yaml_file, models_dir).
fn radiance_media_yaml(model_name: &str, kind: &str, file: &str, gpus: &[i64], port: i64) -> (PathBuf, PathBuf) {
    let text = radiance_yaml(model_name, kind, file, gpus, port);
    let out_dir = PathBuf::from(crate::regen::scripts_dir()).join("media");
    let _ = std::fs::create_dir_all(&out_dir);
    let yaml_file = out_dir.join("radiance_media.yaml");
    let _ = std::fs::write(&yaml_file, text);
    (yaml_file, crate::inst_probe::home().join("radiance/models"))
}

/// The `docker run` argv for Radiance. Every element is a constant except the
/// two generated paths — the requested model never reaches the command line
/// (CodeQL 157-family comment at app.py:17111).
pub fn radiance_run_argv(yaml_file: &Path, models_dir: &Path, port_unused: u16) -> Vec<String> {
    let _ = port_unused; // port lives in the yaml, not the argv (mirrors python)
    vec![
        "docker".into(),
        "run".into(),
        "-d".into(),
        "--rm".into(),
        "--name".into(),
        MEDIA_RADIANCE_CONTAINER.into(),
        "--device".into(),
        "/dev/kfd".into(),
        "--device".into(),
        "/dev/dri".into(),
        "--network".into(),
        "host".into(),
        "--ulimit".into(),
        "memlock=-1:-1".into(),
        "-v".into(),
        format!("{}:/models:ro", models_dir.display()),
        "-v".into(),
        format!("{}:/etc/radiance/radiance.yaml:ro", yaml_file.display()),
        RADIANCE_IMAGE.into(),
        "--config".into(),
        "/etc/radiance/radiance.yaml".into(),
    ]
}

/// The `docker run` argv for a Paiton media model. `gid` is `stat -c %g
/// /dev/kfd`'s stdout (or '0'), `uid`/`egid` this process's ids, `hf` the
/// HuggingFace token when present.
pub fn paiton_run_argv(
    spec: &PaitonMedia,
    gpu: i64,
    port: i64,
    uid: u32,
    gid_group: &str,
    egid: u32,
    hf: Option<&str>,
) -> Vec<String> {
    let mut cmd: Vec<String> = vec![
        "docker".into(),
        "run".into(),
        "-d".into(),
        "--rm".into(),
        "--name".into(),
        spec.container.into(),
        "--device".into(),
        "/dev/kfd".into(),
        "--device".into(),
        "/dev/dri".into(),
        "--ipc".into(),
        "host".into(),
        "-e".into(),
        format!("HIP_VISIBLE_DEVICES={}", gpu),
    ];
    if spec.user {
        cmd.push("--group-add".into());
        cmd.push(gid_group.to_string());
        cmd.push("--group-add".into());
        cmd.push("video".into());
        cmd.push("--user".into());
        cmd.push(format!("{}:{}", uid, egid));
        cmd.push("-e".into());
        cmd.push("HOME=/tmp".into());
    }
    if let Some(tok) = hf {
        cmd.push("-e".into());
        cmd.push(format!("HF_TOKEN={}", tok));
    }
    let inner: u16 = if spec.slug == "ltx-2-5" || spec.slug == "minimax-h3" {
        spec.port
    } else {
        8191
    };
    cmd.push("-p".into());
    cmd.push(format!("127.0.0.1:{}:{}", port, inner));
    cmd.push("-v".into());
    cmd.push(format!("{}:/cache", paiton_cache(spec)));
    cmd.push(spec.image.into());
    cmd.extend(spec.args.iter().map(|a| a.to_string()));
    cmd
}

/// `_hf_token`
fn hf_token() -> Option<String> {
    let home = crate::inst_probe::home();
    for rel in [".cache/huggingface/token", ".huggingface/token"] {
        if let Ok(txt) = std::fs::read_to_string(format!("{}/{}", home.display(), rel)) {
            let tok = txt.trim().to_string();
            if tok.starts_with("hf_") {
                return Some(tok);
            }
        }
    }
    None
}

fn uid_gid() -> (u32, u32) {
    #[cfg(unix)]
    {
        (unsafe { libc::getuid() }, unsafe { libc::getgid() })
    }
    #[cfg(not(unix))]
    {
        (0, 0)
    }
}

fn kfd_gid() -> String {
    let out = run_split(
        &["stat".into(), "-c".into(), "%g".into(), "/dev/kfd".into()],
        Duration::from_secs(5),
    );
    match out {
        Ok((_, stdout, _)) => {
            let t = stdout.trim().to_string();
            if t.is_empty() { "0".into() } else { t }
        }
        _ => "0".into(),
    }
}

// ------------------------------------------------------------- handlers

async fn body_json(req: axum::extract::Request) -> Value {
    let bytes = axum::body::to_bytes(req.into_body(), 4_194_304)
        .await
        .unwrap_or_default();
    serde_json::from_slice(&bytes).unwrap_or(Value::Null)
}

/// Handlers here decide on a numeric code, so map it to axum's type.
fn respond(code: u16, payload: Value) -> Response {
    let status = axum::http::StatusCode::from_u16(code).unwrap_or(axum::http::StatusCode::INTERNAL_SERVER_ERROR);
    json_status(status, payload)
}

/// `radiance_media_start` — validation order copied exactly: guard, catalog,
/// weights on disk, then the coercions that can raise.
pub async fn handle_radiance_start(
    State(proxy): State<proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    req: axum::extract::Request,
) -> Response {
    // Answering this from the shell skips Flask's before_request, so the
    // wall has to run here: relayed traffic used to pass it on the way in.
    let headers = req.headers().clone();
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    if !activated() {
        return relay_untouched(proxy, req).await;
    }
    let data = body_json(req).await;
    let body = data.as_object().cloned().unwrap_or_default();
    let (code, payload) = radiance_start_body(&body);
    respond(code, payload)
}

fn radiance_start_body(body: &Map<String, Value>) -> (u16, Value) {
    if let Some(msg) = media_docker_guard() {
        return (400, serde_json::json!({"success": false, "message": msg}));
    }
    let name = py_or_str(body, "model");
    let cfg = match RADIANCE_MODELS.iter().find(|m| m.name == name) {
        Some(c) if c.kind != "llm" => c,
        _ => {
            return (
                400,
                serde_json::json!({"success": false, "message": format!("{} is not a media model in the Radiance catalog", name)}),
            );
        }
    };
    let rad_file = crate::inst_probe::home().join(format!("radiance/models/{}", cfg.file));
    if !rad_file.exists() {
        return (
            400,
            serde_json::json!({"success": false, "message": format!("{} not downloaded yet — use the Radiance card first", cfg.file)}),
        );
    }
    // gpus: `body.get('gpus') or []`, then a non-list or an empty list falls
    // back to [0]; a bad element raises (ValueError for strings, TypeError for
    // containers) into the global handler.
    let gpus_val = body.get("gpus").cloned().unwrap_or(Value::Null);
    let gpus_in = match gpus_val.as_array() {
        Some(a) if !a.is_empty() => a.clone(),
        _ => vec![Value::from(0)],
    };
    let mut gpus: Vec<i64> = Vec::new();
    for g in gpus_in.iter() {
        match py_int(g) {
            Some(v) => gpus.push(v),
            None => return internal_error(int_kind(g)),
        }
    }
    gpus.truncate(2);
    // port: `int(body.get('port') or MEDIA_RADIANCE_PORT)` — an explicit 0 or
    // "" means "not given".
    let port = match py_or_int(body, "port", MEDIA_RADIANCE_PORT as i64) {
        Ok(p) => p,
        Err(kind) => return internal_error(kind),
    };
    let (yaml_file, models_dir) = radiance_media_yaml(&name, cfg.kind, cfg.file, &gpus, port);
    let _ = run_split(
        &["docker".into(), "rm".into(), "-f".into(), MEDIA_RADIANCE_CONTAINER.into()],
        Duration::from_secs(30),
    );
    let argv = radiance_run_argv(&yaml_file, &models_dir, MEDIA_RADIANCE_PORT);
    match run_split(&argv, Duration::from_secs(120)) {
        Ok((0, _, _)) => (
            200,
            serde_json::json!({
                "success": true, "model": name, "port": port,
                "url": format!("http://127.0.0.1:{}/", port),
            }),
        ),
        Ok((_, out, err)) => {
            let src = if !err.is_empty() { err } else if !out.is_empty() { out } else { "docker run failed".into() };
            let tail: String = src.chars().rev().take(500).collect::<Vec<_>>().into_iter().rev().collect();
            (500, serde_json::json!({"success": false, "message": tail}))
        }
        Err(e) => internal_error(&format!("{}", e)),
    }
}

/// `paiton_media_start`.
pub async fn handle_paiton_start(
    State(proxy): State<proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    req: axum::extract::Request,
) -> Response {
    // Answering this from the shell skips Flask's before_request, so the
    // wall has to run here: relayed traffic used to pass it on the way in.
    let headers = req.headers().clone();
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    if !activated() {
        return relay_untouched(proxy, req).await;
    }
    let data = body_json(req).await;
    let body = data.as_object().cloned().unwrap_or_default();
    let (code, payload) = paiton_start_body(&body);
    respond(code, payload)
}

fn paiton_start_body(body: &Map<String, Value>) -> (u16, Value) {
    if let Some(msg) = media_docker_guard() {
        return (400, serde_json::json!({"success": false, "message": msg}));
    }
    let slug = py_or_str(body, "slug");
    let spec = match paiton(&slug) {
        Some(s) => s,
        None => {
            return (
                400,
                serde_json::json!({"success": false, "message": format!("Unknown Paiton media model: {}", slug)}),
            );
        }
    };
    // gpu: `0 if gpu_raw is None else int(gpu_raw)` — no `or` fallback, so an
    // empty string raises ValueError while 0 and false stay 0.
    let gpu = match body.get("gpu") {
        None | Some(Value::Null) => 0,
        Some(v) => match py_int(v) {
            Some(g) => g,
            None => return internal_error(int_kind(v)),
        },
    };
    let port = match py_or_int(body, "port", spec.port as i64) {
        Ok(p) => p,
        Err(kind) => return internal_error(kind),
    };
    // MiniMax H3 and LTX-2.5 both default to host :30000 — one at a time.
    for other in PAITON_MEDIA.iter() {
        if other.slug != spec.slug && other.port == spec.port && port == other.port as i64 {
            if docker_container_state(other.container).0 {
                return (
                    409,
                    serde_json::json!({"success": false, "message": format!("Port {} is held by {} — stop it first or pick another port", port, other.name)}),
                );
            }
        }
    }
    let _ = run_split(
        &["docker".into(), "rm".into(), "-f".into(), spec.container.into()],
        Duration::from_secs(30),
    );
    let (uid, egid) = uid_gid();
    let gid_group = if spec.user { kfd_gid() } else { "0".into() };
    let tok = hf_token();
    let argv = paiton_run_argv(spec, gpu, port, uid, &gid_group, egid, tok.as_deref());
    match run_split(&argv, Duration::from_secs(180)) {
        Ok((0, _, _)) => (
            200,
            serde_json::json!({
                "success": true, "slug": slug, "port": port,
                "url": format!("http://127.0.0.1:{}/", port),
            }),
        ),
        Ok((_, out, err)) => {
            let src = if !err.is_empty() { err } else if !out.is_empty() { out } else { "docker run failed".into() };
            let tail: String = src.chars().rev().take(500).collect::<Vec<_>>().into_iter().rev().collect();
            (500, serde_json::json!({"success": false, "message": tail}))
        }
        Err(e) => internal_error(&format!("{}", e)),
    }
}

/// `media_stop` — the container name is resolved BEFORE the docker guard
/// (the start routes do the opposite); a parity test pins the difference.
pub async fn handle_media_stop(
    State(proxy): State<proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    req: axum::extract::Request,
) -> Response {
    // Answering this from the shell skips Flask's before_request, so the
    // wall has to run here: relayed traffic used to pass it on the way in.
    let headers = req.headers().clone();
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    if !activated() {
        return relay_untouched(proxy, req).await;
    }
    let data = body_json(req).await;
    let body = data.as_object().cloned().unwrap_or_default();
    let (code, payload) = media_stop_body(&body);
    respond(code, payload)
}

// --------------------------------------------------------------------------
// Q.1: the Paiton endpoint controls (app.py stop_paiton_endpoint l.17205,
// restart_paiton_endpoint l.17210 -> installer.stop_paiton l.?, restart_paiton).
// These are the card's Stop / Restart buttons for the Paiton release model,
// separate from the media-card halves above: they sweep EVERY container whose
// name contains 'paiton', which is deliberately broader than the media table.
// The comment in installer.stop_paiton is the reason and a trap: launcher
// containers are `paiton-qwen38` (dash) while Add-Service containers are
// `paiton_<slug>` (underscore) — filtering on 'paiton-' silently misses the
// second family, and a leftover container pins its image so an uninstall's
// `rmi` fails without saying so. Same bare filter as detect_paiton.
// --------------------------------------------------------------------------

/// installer._run's contract: rc + combined stdout/stderr, 124 on timeout.
fn docker_run(argv: &[&str], timeout_s: u64) -> (i32, String) {
    crate::inst_probe::run_cmd(argv, timeout_s)
}

/// app.py/installer.py: `docker ps [--all] --filter name=<f> [--filter
/// status=running] --format {{.Names}}`, blank lines dropped.
fn docker_names(filter: &str, all: bool, running_only: bool) -> Vec<String> {
    let mut argv: Vec<&str> = vec!["docker", "ps"];
    if all {
        argv.push("-a");
    }
    let name_filter = format!("name={filter}");
    argv.push("--filter");
    argv.push(&name_filter);
    if running_only {
        argv.push("--filter");
        argv.push("status=running");
    }
    argv.push("--format");
    argv.push("{{.Names}}");
    let (_, txt) = docker_run(&argv, 10);
    txt.lines().map(str::trim).filter(|l| !l.is_empty()).map(str::to_string).collect()
}

/// installer.stop_paiton's message shape (the empty case is success, not an
/// error: pressing Stop with nothing running is a no-op the user should not be
/// scolded for).
fn paiton_action_msg(verb: &str, names: &[String]) -> String {
    if names.is_empty() {
        return "no running paiton containers".into();
    }
    format!("{} {} container(s): {}", verb, names.len(), names.join(", "))
}

/// Pure half of stop/restart: 'docker not found' wins before the ps call, and
/// an empty sweep is still success. Testable without a docker daemon.
fn paiton_endpoint_body(verb: &str, docker_present: bool, names: &[String]) -> (u16, Value) {
    if !docker_present {
        return (200, json!({"success": false, "message": "docker not found"}));
    }
    (200, json!({"success": true, "message": paiton_action_msg(verb, names)}))
}

pub async fn handle_paiton_stop(
    State(proxy): State<proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    req: axum::extract::Request,
) -> Response {
    paiton_endpoint(proxy, peer, req, "stop").await
}

pub async fn handle_paiton_update(
    State(proxy): State<proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    req: axum::extract::Request,
) -> Response {
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, req.headers(), peer).await {
        return deny;
    }
    if !activated() {
        return relay_untouched(proxy, req).await;
    }
    drop(req); // app.py reads no body for this route
    paiton_update().await
}

pub async fn handle_paiton_restart(
    State(proxy): State<proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    req: axum::extract::Request,
) -> Response {
    paiton_endpoint(proxy, peer, req, "restart").await
}

async fn paiton_endpoint(
    proxy: proxy::Proxy,
    peer: std::net::SocketAddr,
    req: axum::extract::Request,
    verb: &str,
) -> Response {
    // Registered locally, so Flask's before_request is out of the path: gate here.
    let headers = req.headers().clone();
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    if !activated() {
        return relay_untouched(proxy, req).await;
    }
    drop(req); // the body is ignored by both routes (app.py reads none)
    let verb = verb.to_string();
    let argv_verb = verb.clone();
    let (present, names) = tokio::task::spawn_blocking(move || {
        let present = which("docker").is_some();
        let names = if present { docker_names("paiton", false, true) } else { vec![] };
        if present {
            for name in &names {
                // installer.py ignores each rc: a container that refuses to
                // stop is still counted, and the next status poll tells the truth.
                docker_run(&["docker", argv_verb.as_str(), name.as_str()], if argv_verb == "stop" { 30 } else { 60 });
            }
        }
        (present, names)
    })
    .await
    .unwrap_or((false, vec![]));
    let (code, payload) = paiton_endpoint_body(if verb == "stop" { "stopped" } else { "restarted" }, present, &names);
    respond(code, payload)
}

fn media_stop_body(body: &Map<String, Value>) -> (u16, Value) {
    let engine = body_str(body, "engine");
    let slug = body_str(body, "slug");
    let name = if engine == "radiance" {
        MEDIA_RADIANCE_CONTAINER.to_string()
    } else if engine == "paiton" {
        match paiton(slug) {
            Some(s) => s.container.to_string(),
            None => {
                return (
                    400,
                    serde_json::json!({"success": false, "message": "engine=radiance or paiton+slug required"}),
                );
            }
        }
    } else {
        return (
            400,
            serde_json::json!({"success": false, "message": "engine=radiance or paiton+slug required"}),
        );
    };
    if let Some(msg) = media_docker_guard() {
        return (400, serde_json::json!({"success": false, "message": msg}));
    }
    let argv = vec![
        "docker".into(),
        "stop".into(),
        "--time".into(),
        "30".into(),
        name,
    ];
    match run_split(&argv, Duration::from_secs(60)) {
        Ok((rc, _, err)) => {
            let msg: Value = if rc == 0 {
                Value::Null
            } else {
                let src = if err.is_empty() { "stop failed".to_string() } else { err };
                Value::String(src.chars().take(300).collect())
            };
            (200, serde_json::json!({"success": rc == 0, "message": msg}))
        }
        Err(e) => (
            500,
            serde_json::json!({"success": false, "message": format!("could not reach docker: {}", e)}),
        ),
    }
}

// ---------------------------------------------------------------- tests

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn paiton_table_matches_app_dict_order_and_shape() {
        let slugs: Vec<&str> = PAITON_MEDIA.iter().map(|m| m.slug).collect();
        assert_eq!(slugs, vec!["qwen-image-21", "minimax-h3", "ltx-2-5"]);
        assert_eq!(PAITON_MEDIA[0].port, 8191);
        assert_eq!(PAITON_MEDIA[1].port, 30000);
        assert_eq!(PAITON_MEDIA[2].port, 30000);
        // The two video models share 30000 — the conflict arm depends on it.
        assert!(PAITON_MEDIA[1].cache_host_path && !PAITON_MEDIA[2].cache_host_path);
        assert_eq!(PAITON_MEDIA[1].args, &["http"]);
        assert!(PAITON_MEDIA[1].user && !PAITON_MEDIA[0].user);
        // digests pinned: a typo here starts a different container than the
        // backend starts.
        assert!(PAITON_MEDIA[1].image.contains("@sha256:27e4c745"));
        assert!(PAITON_MEDIA[2].image.contains("@sha256:ec204b71"));
    }

    #[test]
    fn model_id_mirrors_the_regex_sub() {
        assert_eq!(model_id("MiniMax H3"), "minimax-h3");
        assert_eq!(model_id("LTX-2.5 (video+audio)"), "ltx-2-5-video-audio");
        assert_eq!(model_id("--Weird__Name--"), "weird-name");
    }

    #[test]
    fn radiance_yaml_is_byte_exact() {
        let y = radiance_yaml("FLUX.1-dev", "image", "flux1-dev.rad", &[0, 1], 8004);
        assert_eq!(
            y,
            "# Generated by LLM Manager (media engine, image)\n\
             server:\n  host: \"::\"\n  port: 8004\n\
             cards: [0, 1]\n\
             memory:\n  gpu-headroom-mib: 160\n\
             scheduler:\n  load-timeout: 1800s\n\
             models:\n  flux-1-dev:\n    model: /models/flux1-dev.rad\n    tp: 2\n"
        );
    }

    #[test]
    fn radiance_argv_is_all_constants_but_the_two_paths() {
        let argv = radiance_run_argv(Path::new("/repo/scripts/generated/media/radiance_media.yaml"), Path::new("/home/j/radiance/models"), 8004);
        assert_eq!(argv[0..6], ["docker", "run", "-d", "--rm", "--name", MEDIA_RADIANCE_CONTAINER]);
        assert!(argv.windows(2).any(|w| w[0] == "--network" && w[1] == "host"));
        assert!(argv.windows(2).any(|w| w[0] == "--ulimit" && w[1] == "memlock=-1:-1"));
        assert!(argv.windows(2).any(|w| w[0] == "-v" && w[1] == "/home/j/radiance/models:/models:ro"));
        assert!(argv.windows(2).any(|w| w[0] == "-v" && w[1] == "/repo/scripts/generated/media/radiance_media.yaml:/etc/radiance/radiance.yaml:ro"));
        assert_eq!(&argv[argv.len() - 3..], [RADIANCE_IMAGE, "--config", "/etc/radiance/radiance.yaml"]);
        // The model name must never appear (CodeQL 157-family).
        assert!(!argv.iter().any(|a| a.contains("FLUX")));
    }

    #[test]
    fn paiton_argv_arms_user_and_port_map_per_slug() {
        let spec = paiton("minimax-h3").unwrap();
        let argv = paiton_run_argv(spec, 1, 30000, 1000, "987", 100, Some("hf_x"));
        let s = argv.join(" ");
        assert!(s.contains("--ipc host"));
        assert!(s.contains("HIP_VISIBLE_DEVICES=1"));
        assert!(s.contains("--group-add 987 --group-add video --user 1000:100 -e HOME=/tmp"));
        assert!(s.contains("-e HF_TOKEN=hf_x"));
        // host port follows the request, the inner port follows the slug.
        assert!(s.contains(&format!("-p 127.0.0.1:30000:30000")));
        assert!(s.contains(&format!("-v {}:/cache", paiton_cache(spec))));
        assert_eq!(argv[argv.len() - 1], "http");

        let q = paiton("qwen-image-21").unwrap();
        let argv2 = paiton_run_argv(q, 0, 8199, 1000, "0", 100, None);
        let s2 = argv2.join(" ");
        assert!(!s2.contains("--group-add"));
        assert!(!s2.contains("HF_TOKEN"));
        assert!(s2.contains("-p 127.0.0.1:8199:8191"));
        assert!(s2.contains("paiton-qwen-image21-cache:/cache"));
    }

    #[test]
    fn py_int_matches_python_int_coercion() {
        assert_eq!(py_int(&json!(1)), Some(1));
        assert_eq!(py_int(&json!(true)), Some(1));
        assert_eq!(py_int(&json!(-2.7)), Some(-2)); // truncates, not floors
        assert_eq!(py_int(&json!(" 42 ")), Some(42));
        assert_eq!(py_int(&json!("9_000")), Some(9000));
        assert_eq!(py_int(&json!("-13")), Some(-13));
        assert_eq!(py_int(&json!("")), None);
        assert_eq!(py_int(&json!("1.5")), None);
        assert_eq!(py_int(&json!("_1")), None);
        assert_eq!(py_int(&json!(null)), None);
        assert_eq!(py_int(&json!([1])), None);
    }

    #[test]
    fn or_fallbacks_match_python_truthiness() {
        // int(body.get('port') or default): an explicit 0 / "" / [] is "not
        // given"; a real string port works; bad types raise the right kind.
        let mut b = Map::new();
        for (raw, want) in [
            (json!(0), MEDIA_RADIANCE_PORT as i64),
            (json!(""), MEDIA_RADIANCE_PORT as i64),
            (json!(false), MEDIA_RADIANCE_PORT as i64),
            (json!([]), MEDIA_RADIANCE_PORT as i64),
            (json!(null), MEDIA_RADIANCE_PORT as i64),
            (json!("8100"), 8100),
            (json!(8100.9), 8100),
        ] {
            b.insert("port".into(), raw);
            assert_eq!(py_or_int(&b, "port", MEDIA_RADIANCE_PORT as i64), Ok(want));
        }
        b.insert("port".into(), json!("abc"));
        assert_eq!(py_or_int(&b, "port", 8004), Err("ValueError"));
        b.insert("port".into(), json!([1]));
        assert_eq!(py_or_int(&b, "port", 8004), Err("TypeError"));

        // body.get('slug') or '' keeps python's str() for odd types, which the
        // 400 message then prints.
        b.insert("slug".into(), json!(5));
        assert_eq!(py_or_str(&b, "slug"), "5");
        b.insert("slug".into(), json!(false));
        assert_eq!(py_or_str(&b, "slug"), "");
        b.insert("slug".into(), json!(true));
        assert_eq!(py_or_str(&b, "slug"), "True");
    }

    #[test]
    fn stop_resolves_names_and_rejects_like_python() {
        // Unknown engine AND unknown paiton slug share one message.
        assert_eq!(media_stop_body(&Map::new()).0, 400);
        let mut b = Map::new();
        b.insert("engine".into(), json!("paiton"));
        b.insert("slug".into(), json!("nope"));
        let (code, payload) = media_stop_body(&b);
        assert_eq!(code, 400);
        assert_eq!(payload["message"], "engine=radiance or paiton+slug required");
    }

    #[test]
    fn start_validation_happens_after_the_guard_stop_before_it() {
        // On a box with no docker the start routes answer the guard text even
        // when the slug/model is also invalid; media_stop answers the
        // validation text first. Pinned so nobody "unifies" the two.
        if media_docker_guard().is_some() {
            let mut b = Map::new();
            b.insert("slug".into(), json!("not-a-slug"));
            assert!(paiton_start_body(&b).1["message"]
                .as_str()
                .unwrap()
                .starts_with("Docker is not installed"));
            let (code, payload) = media_stop_body(&b);
            assert_eq!(code, 400);
            assert_eq!(payload["message"], "engine=radiance or paiton+slug required");
        }
    }

    #[test]
    fn radiance_rejects_llm_entries_from_the_same_catalog() {
        let llm = RADIANCE_MODELS.iter().find(|m| m.kind == "llm").map(|m| m.name);
        let Some(name) = llm else { return };
        let mut b = Map::new();
        b.insert("model".into(), json!(name));
        if media_docker_guard().is_some() {
            return; // guard wins, as in python
        }
        let (code, payload) = radiance_start_body(&b);
        assert_eq!(code, 400);
        assert!(payload["message"].as_str().unwrap().ends_with("is not a media model in the Radiance catalog"));
    }

    #[test]
    fn paiton_sweep_message_counts_both_naming_families() {
        // Launcher containers are paiton-<model>, Add-Service containers are
        // paiton_<slug>. The bare 'paiton' filter exists so BOTH show up; the
        // message is what the card prints, so both must survive into it.
        let names = vec!["paiton-qwen38".to_string(), "paiton_deepseek-r1".to_string()];
        assert_eq!(
            paiton_action_msg("stopped", &names),
            "stopped 2 container(s): paiton-qwen38, paiton_deepseek-r1"
        );
        assert_eq!(paiton_action_msg("restarted", &[]), "no running paiton containers");
    }

    #[test]
    fn paiton_endpoint_reports_missing_docker_as_a_200_failure() {
        // installer.stop_paiton answers 200 {success: false} when docker is
        // missing; the card renders success:false as a red toast. A 5xx here
        // would look like a Manager crash to the user, so pin the shape.
        let (code, payload) = paiton_endpoint_body("stopped", false, &[]);
        assert_eq!(code, 200);
        assert_eq!(payload["success"], false);
        assert_eq!(payload["message"], "docker not found");
        let (code, payload) = paiton_endpoint_body("stopped", true, &[]);
        assert_eq!(code, 200);
        assert_eq!(payload["success"], true);
    }

    #[test]
    fn container_state_parser_treats_every_docker_failure_as_absent() {
        // No docker on the test host => both false, never a panic.
        if which("docker").is_none() {
            assert_eq!(docker_container_state("manager-media-radiance"), (false, false));
        }
    }
    #[test]
    fn paiton_update_message_keeps_the_arrow_and_rollback_hint() {
        // update_paiton_repo's success line: U+2192 (flask_json escapes it on the
        // wire), the two short hashes, and the reset hint carrying the repo path.
        let msg = paiton_update_msg("1a2b3c4", "9f8e7d6", std::path::Path::new("/home/j/paiton-vllm-plugin"));
        assert_eq!(
            msg,
            "Paiton repo updated 1a2b3c4 \u{2192} 9f8e7d6. If it misbehaves: \
             git -C /home/j/paiton-vllm-plugin reset --hard pre-update-backup"
        );
        // a failed rev-parse on either side prints '?' rather than dropping out
        let unknown = paiton_update_msg("?", "9f8e7d6", std::path::Path::new("/r"));
        assert!(unknown.starts_with("Paiton repo updated ? \u{2192} 9f8e7d6."));
    }

}
