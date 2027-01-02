// Phase P.3 — the install/update job engine, answered by the shell.
//
// What this is: installer.py's job registry and worker (295-297 JOBS/_ACTIVE,
// 3230-3276 _job_worker, 3277-3343 cancel_job/cancel_running_for_kind,
// 3346-3482 _build_install_cmd, 3485-3543 _job_kind/_start_install_like_job/
// start_job/start_update_job) plus the 24 routes that ring it:
//
//   /api/installer/{vllm,hermes,hermes-desktop,comfyui,unsloth,llamafactory,
//   lmstudio,guidellm,intel,openviking,searxng,docker,qwen,codex,aider,
//   opencode,openclaw,openhands,vcc,llamacpp,ollama} POST  (start_job)
//   /api/installer/update POST (start_update_job)   /api/installer/cancel POST
//   /api/installer/media/install POST (start_job with the slug as kind)
//   /api/installer/jobs GET (the raw list the status route embeds)
//
// Ownership is gated on `MANAGER_JOBS_OWNER=shell` (same flag shape as
// MANAGER_ALERTS_OWNER / MANAGER_COMFYUI_OWNER / MANAGER_GALLERY_OWNER /
// MANAGER_LAUNCHER_OWNER): with the flag off every route relays whole, so the
// backend's JOBS stay the single ledger; with it on the shell runs the jobs
// AND answers the list, because a job started here is invisible to a Python
// `GET /api/installer/jobs` and half a ledger is worse than a relayed one.
// `inst_status::fetch_jobs` reads that flag too, so /api/installer/status and
// the card list can never disagree about who owns the jobs.
//
// Jobs are threads of the owning process, and their state (status, exit code,
// cancel flag) lives in that process's memory — the log FILES are on disk and
// stay readable from either side (/api/installer/logs*, installer_logs.rs),
// which is why the log-reading routes already flipped ahead of this one.
//
// NOT here (still relayed, and they keep relaying until their own engines
// land — they are separate stores, not half of this one): the Windows job
// table (`_windows_job_cmd`; this module is cfg(unix), so a Windows shell
// relays the whole cluster), update-all (installer.py 3546-3699), uninstall
// jobs (4857+), and the download jobs with their own command builders
// (paiton/strata/radiance/comfyui-model/media-model/*-model jobs, 3779+,
// 7291+, 5114+). `media/install` is here because its command comes from
// `_build_install_cmd`, which is.
//
// This reverses the G.3b note "the job engine stays relayed by design": that
// was written while the job engine's status side was the only thing the shell
// could not answer twice. With the flip coming, jobs are the LAST in-memory
// store a running dashboard needs from Python.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::{Mutex, OnceLock};

use serde_json::{Map, Value};

use axum::extract::State;
use axum::response::{IntoResponse, Response};
use std::os::unix::process::{CommandExt, ExitStatusExt};

use crate::flask_json::{flask_json_body, ApiResponse};
use crate::media_backends_gen::MEDIA_BACKENDS;
use crate::openviking::kill_tree;
use crate::proxy::Proxy;
use crate::{regen, wall};

const MAX_WRITE_BODY: usize = 4 * 1024 * 1024;

/// `MANAGER_JOBS_OWNER=shell`: the shell runs install/update jobs and owns the
/// job ledger. Off = every route in this module relays.
pub fn activated() -> bool {
    matches!(
        std::env::var("MANAGER_JOBS_OWNER").ok().as_deref(),
        Some(v) if v == "shell"
    )
}

// ---------------------------------------------------------------------------
// the registry (installer.py: JOBS / _ACTIVE / JOBS_LOCK)
// ---------------------------------------------------------------------------

#[derive(Clone, Default)]
struct Job {
    kind: String,
    status: String,
    log_file: String,
    started_at: String,
    exit_code: Option<i64>,
    finished_at: Option<String>,
    proc_pid: Option<u32>,
    cancel_requested: bool,
    detail: Option<String>,
    /// Model pull jobs carry the catalog display name (installer.py's job dict
    /// has 'model'); install jobs never do, so the key stays absent for them.
    /// It is the body value itself, not a string: python stores `params.get(...)
    /// or default`, so a dict model sits in the entry as a dict all the way out
    /// to GET /api/installer/jobs.
    model: Option<Value>,
}

struct Registry {
    /// Insertion order matters: `GET /api/installer/jobs` hands the cards the
    /// dict order of the backend, and cancel_running_for_kind walks it.
    jobs: Vec<(String, Job)>,
    active: HashMap<String, String>,
}

fn registry() -> &'static Mutex<Registry> {
    static R: OnceLock<Mutex<Registry>> = OnceLock::new();
    R.get_or_init(|| Mutex::new(Registry { jobs: Vec::new(), active: HashMap::new() }))
}

fn with_registry<T>(f: impl FnOnce(&mut Registry) -> T) -> T {
    // A poisoned lock only means a worker thread died mid-update; the job
    // entries themselves are plain data, so keep serving them.
    let mut guard = registry().lock().unwrap_or_else(|e| e.into_inner());
    f(&mut guard)
}

/// `JOBS[job_id] = {...}` — python's ledger is a dict, so registering an id that
/// already exists **replaces** that entry where it sits (GET /jobs keeps the
/// original insertion order). This is not hypothetical: every id is
/// `<stem>-<int(time.time())>`, so two requests in the same second share one id
/// and one log file. Pushing a second entry instead leaves the first one behind,
/// and every later update (`finish_failed`, the worker's status write) then
/// finds and mutates the stale entry while the caller watches a job that never
/// ends.
fn put_job(r: &mut Registry, id: String, job: Job) {
    match r.jobs.iter_mut().find(|(jid, _)| *jid == id) {
        Some(slot) => slot.1 = job,
        None => r.jobs.push((id, job)),
    }
}

/// `dict(job, id=jid)` — the keys a job actually carries. flask_json sorts
/// them, so the insertion order here is only about which keys exist.
fn job_json(id: &str, j: &Job) -> Value {
    let mut m = Map::new();
    m.insert("id".into(), Value::String(id.to_string()));
    m.insert("kind".into(), Value::String(j.kind.clone()));
    m.insert("status".into(), Value::String(j.status.clone()));
    m.insert("log_file".into(), Value::String(j.log_file.clone()));
    m.insert("started_at".into(), Value::String(j.started_at.clone()));
    if let Some(md) = &j.model {
        m.insert("model".into(), md.clone());
    }
    if let Some(p) = j.proc_pid {
        m.insert("proc_pid".into(), Value::from(p));
    }
    if let Some(e) = j.exit_code {
        m.insert("exit_code".into(), Value::from(e));
    }
    if let Some(f) = &j.finished_at {
        m.insert("finished_at".into(), Value::String(f.clone()));
    }
    if j.cancel_requested {
        m.insert("cancel_requested".into(), Value::Bool(true));
    }
    if let Some(d) = &j.detail {
        m.insert("detail".into(), Value::String(d.clone()));
    }
    Value::Object(m)
}

/// `GET /api/installer/jobs` — the same array the status route embeds.
pub(crate) fn jobs_array() -> Vec<Value> {
    with_registry(|r| r.jobs.iter().map(|(id, j)| job_json(id, j)).collect())
}

/// One list on screen (P.3). Turning MANAGER_JOBS_OWNER=shell moves the 25
/// install/update routes here, but installer.py still runs OTHER job families
/// in its own JOBS dict — model downloads, benchmark runs, update-all, radiance
/// pulls — and the UI reads a single list. So the shell's answer is the
/// backend's entries in Python's order, then the shell's own; an id present in
/// both takes the SHELL's copy, because the shell is the one that ran it.
pub(crate) fn merge_job_lists(remote: &[Value], local: &[Value]) -> Vec<Value> {
    let mut out: Vec<Value> = remote.to_vec();
    for j in local {
        let id = j.get("id").and_then(Value::as_str);
        match id.and_then(|id| {
            out.iter()
                .position(|e| e.get("id").and_then(Value::as_str) == Some(id))
        }) {
            Some(pos) => out[pos] = j.clone(),
            None => out.push(j.clone()),
        }
    }
    out
}

/// The backend's ledger, fetched per call (same relay path the status route
/// already uses). An unreachable or unparseable backend contributes nothing.
async fn backend_jobs(proxy: &Proxy) -> Vec<Value> {
    match proxy
        .relay("/api/installer/jobs", axum::http::Method::GET, vec![], None)
        .await
    {
        Ok((axum::http::StatusCode::OK, bytes, _)) => serde_json::from_slice::<Value>(&bytes)
            .ok()
            .and_then(|v| v.get("jobs").and_then(Value::as_array).cloned())
            .unwrap_or_default(),
        _ => Vec::new(),
    }
}

pub(crate) async fn merged_jobs(proxy: &Proxy) -> Vec<Value> {
    merge_job_lists(&backend_jobs(proxy).await, &jobs_array())
}

pub(crate) fn has_job(id: &str) -> bool {
    with_registry(|r| find_job_mut(r, id).is_some())
}

fn find_job_mut<'a>(r: &'a mut Registry, id: &str) -> Option<&'a mut Job> {
    r.jobs.iter_mut().find(|(jid, _)| jid == id).map(|(_, j)| j)
}

// ---------------------------------------------------------------------------
// time (datetime.now().isoformat() / strftime('%Y-%m-%d %H:%M:%S'), local)
// ---------------------------------------------------------------------------

fn now_wall() -> (i64, u32) {
    let mut tv = libc::timeval { tv_sec: 0, tv_usec: 0 };
    if unsafe { libc::gettimeofday(&mut tv as *mut libc::timeval, std::ptr::null_mut()) } != 0 {
        return (std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_secs() as i64)
            .unwrap_or(0), 0);
    }
    (tv.tv_sec as i64, (tv.tv_usec.max(0) as u32) % 1_000_000)
}

fn tm_now() -> libc::tm {
    let (sec, _) = now_wall();
    let mut tm: libc::tm = unsafe { std::mem::zeroed() };
    let sec_c = sec as libc::time_t;
    unsafe { libc::localtime_r(&sec_c as *const libc::time_t, &mut tm as *mut libc::tm) };
    tm
}

fn strftime(fmt: &str, tm: &libc::tm) -> String {
    let mut buf = [0u8; 64];
    let cfmt = std::ffi::CString::new(fmt).unwrap();
    let n = unsafe {
        libc::strftime(
            buf.as_mut_ptr() as *mut std::os::raw::c_char,
            buf.len(),
            cfmt.as_ptr(),
            tm as *const libc::tm,
        )
    };
    String::from_utf8_lossy(&buf[..n as usize]).into_owned()
}

/// `datetime.now().isoformat()` — the fraction appears only when there IS a
/// microsecond, and then it is exactly six digits.
pub(crate) fn iso_now() -> String {
    let tm = tm_now();
    let micros = now_wall().1;
    let base = strftime("%Y-%m-%dT%H:%M:%S", &tm);
    if micros == 0 {
        base
    } else {
        format!("{base}.{micros:06}")
    }
}

// ---------------------------------------------------------------------------
// names: _job_kind (3485) = _path_safe(_sec.safe_token(kind.strip(), 'kind'))
// ---------------------------------------------------------------------------

/// traincenter/security.safe_token: `[A-Za-z0-9][A-Za-z0-9._-]{0,63}` full,
/// empty -> the default (''), anything else raises UnsafeValue, which app.py's
/// errorhandler turns into 400 {'success': False, 'message': str(e)}.
fn safe_token(value: &str, field: &str) -> Result<String, String> {
    if value.is_empty() {
        return Ok(String::new());
    }
    let bytes_ok = |c: char| c.is_ascii_alphanumeric() || c == '.' || c == '_' || c == '-';
    let chars: Vec<char> = value.chars().collect();
    let shape_ok = chars.len() <= 64
        && chars[0].is_ascii_alphanumeric()
        && chars[1..].iter().all(|c| bytes_ok(*c));
    if shape_ok {
        Ok(value.to_string())
    } else {
        Err(format!("invalid {field}: only letters, digits and . _ -"))
    }
}

/// installer._path_safe is Werkzeug's secure_filename behind a CodeQL barrier;
/// its own docstring: a no-op on every name this app uses (letters, digits,
/// `.`, `-`, `_`), and it cannot widen what the allow-list already let through.
fn path_safe(s: &str) -> String {
    s.to_string()
}

/// `_job_kind`: strip, validate. Err = the 400 message.
fn job_kind(raw: &Value) -> Result<String, String> {
    let s = match raw {
        Value::Null => String::new(),
        Value::String(s) => s.trim().to_string(),
        // The route hands body.get('kind'), which the UI always sends as a
        // string; Python would run str.strip() on it and crash (400 via the
        // generic handler). Name it the same 400 instead of a 500.
        other => other.to_string(),
    };
    safe_token(&s, "kind").map(|t| path_safe(&t))
}

// ---------------------------------------------------------------------------
// params: body.get('x') or DEFAULT, os.path.expanduser(...)
// ---------------------------------------------------------------------------

/// `params.get(key) or default` for the path-ish params. A JSON string is used
/// verbatim; an empty string is falsy in Python and falls to the default.
fn param_or<'a>(params: &'a Value, key: &str, default: &str) -> String {
    match params.get(key) {
        Some(Value::String(s)) if !s.is_empty() => s.clone(),
        Some(Value::Null) | None | Some(Value::String(_)) => default.to_string(),
        // The UI never sends a number here (Python would hand it to
        // expanduser and crash); keep the job buildable rather than 500.
        Some(other) => py_text(other),
    }
}

/// python truthiness — '', 0, null, absent, [] and {} are all false.
fn truthy_value(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::String(s) => !s.is_empty(),
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// `params.get(key)` truthiness.
fn truthy(params: &Value, key: &str) -> bool {
    params.get(key).map(truthy_value).unwrap_or(false)
}

/// `str(value)` for the params appended to a command line.
fn py_text(v: &Value) -> String {
    match v {
        Value::Null => "None".into(),
        Value::Bool(b) => (if *b { "True" } else { "False" }).into(),
        Value::String(s) => s.clone(),
        Value::Number(n) => n.to_string(),
        other => other.to_string(),
    }
}

/// `os.path.expanduser('~/logs')` — the installer log directory.
fn log_dir() -> PathBuf {
    crate::home_logs::home_dir()
        .unwrap_or_else(|| PathBuf::from("~"))
        .join("logs")
}

// ---------------------------------------------------------------------------
// _build_install_cmd (3346-3482) — the POSIX branch
// ---------------------------------------------------------------------------

fn scripts_dir() -> PathBuf {
    // installer.py's SCRIPTS_DIR = Path(__file__).parent / 'scripts' — the
    // CHECKED-IN install_*.sh / run_*.sh / download_*.{sh,py}. It is NOT
    // config/platform.json's generated_scripts_dir ('scripts/generated'), which
    // holds the mgr_*_start/stop.sh service pairs regen.rs writes. The two
    // directories differ, and for a job the difference is fatal: the shell would
    // exec a path that does not exist and python would not.
    let repo = crate::config_read::paths()
        .repo_dir
        .clone()
        .unwrap_or_else(|| PathBuf::from("."));
    repo.join("scripts")
}

fn script(name: &str) -> String {
    scripts_dir().join(name).to_string_lossy().into_owned()
}

/// installer.MEDIA_BACKENDS[slug]['dir'] — the generated table (its own parity
/// test pins it against installer.py).
fn media_dir(slug: &str) -> Option<&'static str> {
    MEDIA_BACKENDS.iter().find(|(s, _)| *s == slug).map(|(_, d)| *d)
}

pub(crate) fn build_install_cmd(kind: &str, params: &Value) -> Option<Vec<String>> {
    // (The Windows branch — _windows_job_cmd — is not ported; this module is
    // cfg(unix), so a Windows shell relays the routes whole.)
    let s = |name: String| vec!["bash".to_string(), name];
    match kind {
        "vllm" => Some(vec![
            "bash".into(),
            script("install_vllm.sh"),
            crate::inst_probe::expanduser(&param_or(params, "venv", "~/vllm-venv")),
            param_or(params, "channel", "nightly"),
            if truthy(params, "paiton") { "true".into() } else { "false".into() },
            if truthy(params, "qwentools") { "true".into() } else { "false".into() },
        ]),
        "hermes" => Some(s(script("install_hermes.sh"))),
        "hermes-desktop" => {
            // Electron app from the Hermes install tree; --build-only so the
            // job ENDS (plain `hermes desktop` stays attached while it runs).
            crate::inst_probe::hermes_bin().map(|hb| vec![hb, "desktop".into(), "--build-only".into()])
        }
        "comfyui" => Some(vec![
            "bash".into(),
            script("install_comfyui.sh"),
            crate::inst_probe::expanduser(&param_or(params, "dir", "~/ComfyUI-plain")),
        ]),
        "lmstudio" => Some(s(script("install_lmstudio.sh"))),
        "guidellm" => Some(vec![
            "bash".into(),
            script("install_guidellm.sh"),
            crate::inst_probe::expanduser(&param_or(params, "venv", "~/guidellm-venv")),
        ]),
        "intel" => Some(vec![
            "bash".into(),
            script("install_intel_venv.sh"),
            crate::inst_probe::expanduser(&param_or(params, "venv", "~/.eval-venv")),
        ]),
        // The benchmark kinds reach _build_install_cmd through
        // /api/benchmarks/run, which still relays (its own job engine). Their
        // argv is kept here so the table is complete for the engine's callers.
        "intel_bench" if params.get("suite").and_then(Value::as_str) == Some("livebench") => {
            Some(vec![
                script("run_livebench.sh"),
                crate::inst_probe::expanduser(&param_or(params, "venv", "~/.livebench/.venv")),
                py_text(params.get("base_url")?),
                params.get("key_file").map(py_text).unwrap_or_default(),
                py_text(params.get("model")?),
                params.get("suite").map(py_text).unwrap_or_else(|| "livebench".into()),
                py_text(params.get("out_file")?),
            ])
        }
        "intel_bench" => Some(vec![
            script("run_intel_bench.sh"),
            crate::inst_probe::expanduser(&param_or(params, "venv", "~/.eval-venv")),
            py_text(params.get("base_url")?),
            params.get("key_file").map(py_text).unwrap_or_default(),
            py_text(params.get("model")?),
            params.get("suite").map(py_text).unwrap_or_else(|| "brains".into()),
            py_text(params.get("out_file")?),
        ]),
        "benchmark" => Some(vec![
            script("run_benchmark.sh"),
            crate::inst_probe::expanduser(&param_or(params, "venv", "~/guidellm-venv")),
            py_text(params.get("base_url")?),
            params.get("key_file").map(py_text).unwrap_or_default(),
            py_text(params.get("model")?),
            params.get("suite").map(py_text).unwrap_or_else(|| "quick".into()),
            py_text(params.get("out_file")?),
            params.get("tokenizer").map(py_text).unwrap_or_default(),
        ]),
        "openviking" => {
            let profile = match params.get("profile") {
                Some(Value::String(s)) => s.trim().to_string(),
                Some(Value::Null) | None => String::new(),
                Some(other) => py_text(other).trim().to_string(),
            };
            let mut cmd = vec!["bash".into(), script("install_openviking.sh"), profile];
            // $2/$3 are the VLM endpoint and model the server will use.
            if truthy(params, "vlm_api_base") {
                cmd.push(py_text(params.get("vlm_api_base").unwrap()));
                if truthy(params, "vlm_model") {
                    cmd.push(py_text(params.get("vlm_model").unwrap()));
                }
                if truthy(params, "vlm_api_key") {
                    cmd.push(py_text(params.get("vlm_api_key").unwrap()));
                }
            }
            Some(cmd)
        }
        "strata" => Some(s(script("install_strata.sh"))),
        "qwen" => Some(vec![
            "bash".into(),
            script("install_qwen_tools.sh"),
            crate::inst_probe::expanduser(&param_or(params, "venv", "~/vllm-venv")),
        ]),
        "codex" => Some(s(script("install_codex.sh"))),
        "aider" => Some(vec![
            "bash".into(),
            script("install_aider.sh"),
            crate::inst_probe::expanduser(&param_or(params, "venv", "~/aider-venv")),
        ]),
        "opencode" => Some(s(script("install_opencode.sh"))),
        "openclaw" => Some(s(script("install_openclaw.sh"))),
        "openhands" => Some(s(script("install_openhands.sh"))),
        "vcc" => {
            let profile = match params.get("profile") {
                Some(Value::String(s)) => s.trim().to_string(),
                Some(Value::Null) | None => String::new(),
                Some(other) => py_text(other).trim().to_string(),
            };
            Some(vec!["bash".into(), script("install_vcc.sh"), profile])
        }
        "unsloth" => Some(vec![
            "bash".into(),
            script("install_unsloth.sh"),
            crate::inst_probe::expanduser(&param_or(params, "dir", "~/unsloth")),
        ]),
        "llamafactory" => Some(vec![
            "bash".into(),
            script("install_llamafactory.sh"),
            crate::inst_probe::expanduser(&param_or(params, "dir", "~/llama-factory")),
        ]),
        "llamacpp" => Some(vec![
            "bash".into(),
            script("install_llamacpp.sh"),
            crate::inst_probe::expanduser(&param_or(params, "dir", "~/llama.cpp")),
        ]),
        "ollama" => Some(vec![
            "bash".into(),
            script("install_ollama.sh"),
            crate::inst_probe::expanduser(&param_or(params, "dir", "~/ollama")),
        ]),
        "searxng" => Some(s(script("install_searxng.sh"))),
        "docker" => Some(s(script("install_docker.sh"))),
        _ => {
            // elif kind in MEDIA_BACKENDS: install_<slug>.sh, dir from the table
            let d = media_dir(kind)?;
            Some(vec![
                "bash".into(),
                script(&format!("install_{kind}.sh")),
                crate::inst_probe::expanduser(&param_or(params, "dir", d)),
            ])
        }
    }
}

// ---------------------------------------------------------------------------
// the uninstall command table (installer.py 4893-4953) — POSIX branch
// ---------------------------------------------------------------------------

/// `(params.get('profile') or '').strip()` — the per-profile uninstallers pass
/// the Hermes profile as $1 and an absent one as the empty string.
fn profile_param(params: &Value) -> String {
    match params.get("profile") {
        Some(Value::String(s)) => s.trim().to_string(),
        Some(Value::Null) | None => String::new(),
        Some(other) => py_text(other).trim().to_string(),
    }
}

/// The uninstall argv table. Two differences from the install table are easy to
/// copy wrong and are the reason this is its own function: intel runs
/// `uninstall_intel.sh` while install runs `install_intel_venv.sh`, and the
/// media backends share ONE `uninstall_media.sh <kind> <dir>` rather than a
/// script per slug. None = `unknown kind: {kind}` (the route's allow-list is
/// what answers 400 for a name that is not installable at all).
pub(crate) fn build_uninstall_cmd(kind: &str, params: &Value) -> Option<Vec<String>> {
    let s = |name: String| vec!["bash".to_string(), name];
    let flag = |key: &str| if truthy(params, key) { "true".to_string() } else { "false".to_string() };
    let dir = |key: &str, d: &str| crate::inst_probe::expanduser(&param_or(params, key, d));
    match kind {
        "vllm" => Some(vec![
            "bash".into(),
            script("uninstall_vllm.sh"),
            dir("venv", "~/vllm-venv"),
            flag("remove_venv"),
        ]),
        "hermes" => Some(s(script("uninstall_hermes.sh"))),
        "comfyui" => Some(vec![
            "bash".into(),
            script("uninstall_comfyui.sh"),
            dir("dir", "~/ComfyUI-plain"),
            flag("remove_checkout"),
        ]),
        "lmstudio" => Some(s(script("uninstall_lmstudio.sh"))),
        "guidellm" => Some(vec![
            "bash".into(),
            script("uninstall_guidellm.sh"),
            dir("venv", "~/guidellm-venv"),
        ]),
        "intel" => Some(vec![
            "bash".into(),
            script("uninstall_intel.sh"),
            dir("venv", "~/.eval-venv"),
        ]),
        "openviking" => Some(vec![
            "bash".into(),
            script("uninstall_openviking.sh"),
            profile_param(params),
            flag("remove_workspace"),
        ]),
        "vcc" => Some(vec!["bash".into(), script("uninstall_vcc.sh"), profile_param(params)]),
        "unsloth" => Some(vec![
            "bash".into(),
            script("uninstall_unsloth.sh"),
            dir("dir", "~/unsloth"),
        ]),
        "llamafactory" => Some(vec![
            "bash".into(),
            script("uninstall_llamafactory.sh"),
            dir("dir", "~/llama-factory"),
        ]),
        "strata" => Some(s(script("uninstall_strata.sh"))),
        "qwen" => Some(vec![
            "bash".into(),
            script("uninstall_qwen_tools.sh"),
            dir("venv", "~/vllm-venv"),
        ]),
        "codex" => Some(s(script("uninstall_codex.sh"))),
        "aider" => Some(vec![
            "bash".into(),
            script("uninstall_aider.sh"),
            dir("venv", "~/aider-venv"),
        ]),
        "opencode" => Some(s(script("uninstall_opencode.sh"))),
        "openclaw" => Some(s(script("uninstall_openclaw.sh"))),
        "openhands" => Some(s(script("uninstall_openhands.sh"))),
        "llamacpp" => Some(vec![
            "bash".into(),
            script("uninstall_llamacpp.sh"),
            dir("dir", "~/llama.cpp"),
        ]),
        "ollama" => Some(vec![
            "bash".into(),
            script("uninstall_ollama.sh"),
            dir("dir", "~/ollama"),
        ]),
        // installer.py 4947-4948: the searxng arm exists even though the route's
        // allow-list never names the kind (its 400 does not either) — porting the
        // table means porting the arms the current route cannot reach. ONE arm:
        // python has one, and a second match arm here is unreachable code.
        "searxng" => Some(s(script("uninstall_searxng.sh"))),
        _ => {
            // elif kind in MEDIA_BACKENDS: one script, the slug is $1
            let d = media_dir(kind)?;
            Some(vec![
                "bash".into(),
                script("uninstall_media.sh"),
                kind.to_string(),
                dir("dir", d),
            ])
        }
    }
}

// ---------------------------------------------------------------------------
// the worker (installer.py 3230-3276)
// ---------------------------------------------------------------------------

fn worker(job_id: String, log_file: PathBuf, cmd: Vec<String>) {
    worker_cwd(job_id, log_file, cmd, None)
}

/// `_job_worker(job_id, log_file, cmd, job_cwd)` — job_cwd is python's
/// cwd= on Popen. A missing cwd makes Popen raise FileNotFoundError before
/// the child starts (its message reaches the job's failure text); Rust's
/// spawn reports the same errno in its own words, and the job ends 'failed'
/// either way.
fn worker_cwd(job_id: String, log_file: PathBuf, cmd: Vec<String>, cwd: Option<PathBuf>) {
    let lf = match std::fs::OpenOptions::new().create(true).append(true).open(&log_file) {
        Ok(f) => f,
        Err(e) => return finish_failed(&job_id, &e.to_string()),
    };
    let header = format!(
        "=== install started {} ===\n$ {}\n\n",
        strftime("%Y-%m-%d %H:%M:%S", &tm_now()),
        cmd.join(" ")
    );
    if let Err(e) = write_all(&lf, header.as_bytes()) {
        return finish_failed(&job_id, &e.to_string());
    }
    let mut c = std::process::Command::new(&cmd[0]);
    c.args(&cmd[1..]);
    if let Some(d) = cwd {
        c.current_dir(d);
    }
    // pc.detached_kwargs() == start_new_session=True: a session of its own, so
    // the pid IS the group cancel_job signals and the job outlives the request
    // (and the terminal that started the Manager).
    unsafe {
        c.pre_exec(|| {
            if libc::setsid() == -1 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }
    let child = match lf.try_clone() {
        Ok(out) => {
            c.stdout(std::process::Stdio::from(out));
            match lf.try_clone() {
                Ok(err) => {
                    c.stderr(std::process::Stdio::from(err));
                    c.spawn()
                }
                Err(e) => return finish_failed(&job_id, &e.to_string()),
            }
        }
        Err(e) => return finish_failed(&job_id, &e.to_string()),
    };
    let mut child = match child {
        Ok(ch) => ch,
        Err(e) => return finish_failed(&job_id, &format!("{e}")),
    };
    let pid = child.id();
    with_registry(|r| {
        if let Some(j) = find_job_mut(r, &job_id) {
            j.proc_pid = Some(pid);
        }
    });
    // Python waits on the pipe-less child and reads returncode; a child killed
    // by a signal has returncode -N there, which is what ExitStatus::signal()
    // gives here.
    let rc = match child.wait() {
        Ok(st) => match st.code() {
            Some(code) => code as i64,
            None => -(st.signal().unwrap_or(0) as i64),
        },
        Err(e) => return finish_failed(&job_id, &e.to_string()),
    };
    with_registry(|r| {
        if let Some(j) = find_job_mut(r, &job_id) {
            j.status = if j.cancel_requested {
                "cancelled".to_string()
            } else if rc == 0 {
                "done".to_string()
            } else {
                "failed".to_string()
            };
            j.exit_code = Some(rc);
            j.finished_at = Some(iso_now());
            j.proc_pid = None;
        }
    });
}

fn finish_failed(job_id: &str, detail: &str) {
    with_registry(|r| {
        if let Some(j) = find_job_mut(r, job_id) {
            j.status = "failed".to_string();
            j.exit_code = Some(-1);
            j.finished_at = Some(iso_now());
            j.detail = Some(detail.to_string());
        }
    });
}

fn write_all(file: &std::fs::File, bytes: &[u8]) -> std::io::Result<()> {
    use std::io::Write;
    let mut f = file;
    f.write_all(bytes)?;
    f.flush()
}

// ---------------------------------------------------------------------------
// start_job / start_update_job (installer.py 3497-3543)
// ---------------------------------------------------------------------------

/// Err(message) = the 400/409 body the route turns into {'success': False}.
fn start_job_from_table(
    kind_raw: &Value,
    params: &Value,
    operation: &str,
    busy_word: &str,
    build: fn(&str, &Value) -> Option<Vec<String>>,
) -> Result<(String, String), String> {
    let kind = job_kind(kind_raw)?;
    let (job_id, log_path, log_file) = with_registry(|r| {
        if let Some(active) = r.active.get(&kind).cloned() {
            let running = r
                .jobs
                .iter()
                .any(|(jid, j)| *jid == active && j.status == "running");
            if running {
                // install/update say '{kind} install already running'; the
                // uninstall engine drops the word (installer.py 4861 vs 3503),
                // so it is a parameter rather than the operation name.
                return Err(format!("{kind} {busy_word} already running (job {active})"));
            }
        }
        let ts = now_wall().0;
        let job_id = format!("{operation}-{kind}-{ts}");
        let log_path = log_dir().join(format!("{operation}_{kind}_{ts}.log"));
        let log_file = log_path.to_string_lossy().into_owned();
        put_job(
            r,
            job_id.clone(),
            Job {
                kind: kind.clone(),
                status: "running".to_string(),
                log_file: log_file.clone(),
                started_at: iso_now(),
                ..Default::default()
            },
        );
        r.active.insert(kind.clone(), job_id.clone());
        Ok((job_id, log_path, log_file))
    })?;
    // LOG_DIR.mkdir(exist_ok=True) — the worker opens the file itself.
    let _ = std::fs::create_dir_all(log_dir());
    let cmd = match build(&kind, params) {
        Some(c) => c,
        None => {
            // Roll the placeholder back: a job left 'running' here would block
            // every future install/update of this kind until the backend
            // restarts.
            with_registry(|r| {
                r.jobs.retain(|(jid, _)| jid != &job_id);
                if r.active.get(&kind).map(|v| v == &job_id).unwrap_or(false) {
                    r.active.remove(&kind);
                }
            });
            return Err(format!("unknown kind: {kind}"));
        }
    };
    let id_thread = job_id.clone();
    std::thread::spawn(move || worker(id_thread, log_path, cmd));
    Ok((job_id, log_file))
}

/// install/update share the engine and the clash wording ('vllm install already
/// running'); uninstall shares the engine but not the wording, so it goes
/// through start_uninstall_job.
fn start_install_like_job(
    kind_raw: &Value,
    params: &Value,
    operation: &str,
) -> Result<(String, String), String> {
    start_job_from_table(kind_raw, params, operation, operation, build_install_cmd)
}

/// installer.start_uninstall_job — same registry, same one-job-per-kind guard,
/// same 'uninstall_<kind>_<ts>.log'; the differences are the id prefix
/// ('uninstall-'), the clash wording ('{kind} job already running') and the
/// command table.
fn start_uninstall_job(kind_raw: &Value, params: &Value) -> Result<(String, String), String> {
    start_job_from_table(kind_raw, params, "uninstall", "job", build_uninstall_cmd)
}

/// The test seam: start a registered job with an explicit argv, so the worker,
/// the registry, the log header and cancel_job get exercised without running a
/// real installer.
#[cfg(test)]
fn start_job_with_cmd(kind: &str, cmd: Vec<String>) -> (String, PathBuf) {
    let ts = now_wall().0 + NEXT_TS_BIAS.with(|b| {
        let v = b.get() + 1;
        b.set(v);
        v
    });
    let job_id = format!("install-{kind}-{ts}");
    let log_path = log_dir().join(format!("install_{kind}_{ts}.log"));
    let log_file = log_path.to_string_lossy().into_owned();
    with_registry(|r| {
        put_job(
            r,
            job_id.clone(),
            Job {
                kind: kind.to_string(),
                status: "running".to_string(),
                log_file,
                started_at: iso_now(),
                ..Default::default()
            },
        );
        r.active.insert(kind.to_string(), job_id.clone());
    });
    let _ = std::fs::create_dir_all(log_dir());
    std::thread::spawn({
        let id = job_id.clone();
        let lp = log_path.clone();
        move || worker(id, lp, cmd)
    });
    (job_id, log_path)
}

// ---------------------------------------------------------------------------
// model pull jobs — installer.py _start_model_job
// ---------------------------------------------------------------------------

use crate::model_catalog_gen::{LMSTUDIO_MODELS, VLLM_MODELS};

/// What a pull needs out of a curated row. vLLM rows have no 'file' key, which
/// is why its file argument is '' (python: entry.get('file', '')).
struct ModelEntry {
    name: &'static str,
    repo: &'static str,
    file: &'static str,
}

fn catalog_lookup(kind: &str, slug: &str) -> Option<ModelEntry> {
    match kind {
        "vllm" => VLLM_MODELS
            .iter()
            .find(|m| m.slug == slug)
            .map(|m| ModelEntry { name: m.name, repo: m.repo, file: "" }),
        // llama.cpp and Ollama reuse the curated GGUF catalog: llama.cpp
        // downloads the same repo/file into its own scanned dir, Ollama pulls
        // the repo natively with the quant tag from the file name.
        "lmstudio" | "llamacpp" | "ollama" => LMSTUDIO_MODELS
            .iter()
            .find(|m| m.slug == slug)
            .map(|m| ModelEntry { name: m.name, repo: m.repo, file: m.file }),
        _ => None,
    }
}

fn model_script(kind: &str) -> &'static str {
    match kind {
        "vllm" => "download_vllm_model.sh",
        "ollama" => "download_ollama_model.sh",
        // unsloth shares the GGUF downloader; its route still runs on Flask
        // until the live Unsloth catalog is ported.
        "llamacpp" | "unsloth" => "download_gguf_model.sh",
        _ => "download_lmstudio_model.sh",
    }
}

/// installer.gguf_quant_tag: the curated file name -> the quant tag Ollama
/// wants ('llama-3.1-8b-q4_k_m.gguf' -> 'Q4_K_M'). Python is
/// re.search(r'[-_]((?:iq|q)\d+[a-z0-9]*(?:_[a-z0-9]+)*)', file.lower()) and
/// uppercases group 1, '' when nothing matches. The scan below is that regex by
/// hand: leftmost separator that can start (iq|q)\d+ wins, then [a-z0-9]* and
/// any number of _[a-z0-9]+ runs.
fn gguf_quant_tag(file: &str) -> String {
    let lower: Vec<char> = file.to_lowercase().chars().collect();
    let alnum = |c: char| c.is_ascii_lowercase() || c.is_ascii_digit();
    for i in 0..lower.len() {
        if lower[i] != '-' && lower[i] != '_' {
            continue;
        }
        let start = i + 1;
        if start >= lower.len() {
            continue;
        }
        let mut k = start;
        if lower[k] == 'i' {
            k += 1;
            if k >= lower.len() || lower[k] != 'q' {
                continue; // 'iq' alternative failed at this separator
            }
        }
        if lower[k] != 'q' {
            continue;
        }
        k += 1;
        if k >= lower.len() || !lower[k].is_ascii_digit() {
            continue; // (iq|q) matched but \d+ did not
        }
        while k < lower.len() && lower[k].is_ascii_digit() {
            k += 1;
        }
        while k < lower.len() && alnum(lower[k]) {
            k += 1;
        }
        loop {
            if lower.get(k) != Some(&'_') {
                break;
            }
            let mut m = k + 1;
            if m >= lower.len() || !alnum(lower[m]) {
                break; // _[a-z0-9]+ needs at least one
            }
            while m < lower.len() && alnum(lower[m]) {
                m += 1;
            }
            k = m;
        }
        let out: String = lower[start..k].iter().collect();
        return out.to_uppercase();
    }
    String::new()
}

/// installer._validate_gguf_dest: llama.cpp sends a download dir, and it has to
/// be a root GGUF already scans (a file that lands where nothing looks for it is
/// a lost download) and be writable. The scanned-root list is computed in shell
/// terms, so a root the shell cannot see fails closed with python's message.
fn validate_gguf_dest(dest: &str) -> Option<String> {
    let cfg = crate::model_scan::platform_cfg();
    let allowed: Vec<String> = crate::model_map::gguf_scan_roots(&cfg)
        .iter()
        .map(|r| crate::model_scan::real_path(r))
        .collect();
    let d = crate::model_scan::real_path(dest);
    if !allowed.iter().any(|a| a == &d) {
        return Some(format!(
            "download destination must be a scanned model location ({})",
            allowed.join(", ")
        ));
    }
    let writable = match std::ffi::CString::new(d.as_str()) {
        Ok(c) => unsafe { libc::access(c.as_ptr(), libc::W_OK | libc::X_OK) == 0 },
        Err(_) => false,
    };
    if !std::path::Path::new(&d).is_dir() || !writable {
        return Some(format!("download destination is not writable: {dest}"));
    }
    None
}

/// repr(model) in 'unknown model slug {model!r}'. Python raises AttributeError
/// on a non-string body value (500); the shell reads it as '' and reaches this
/// message instead, so it reprs what the body actually held.
fn py_body_repr(v: Option<&Value>) -> String {
    match v {
        None | Some(Value::Null) => "None".to_string(),
        Some(Value::Bool(b)) => (if *b { "True" } else { "False" }).to_string(),
        Some(Value::Number(n)) => n.to_string(),
        Some(Value::String(s)) => crate::hermes_cli_write::py_repr_str(s),
        // A list/dict would have crashed python before this line; keep the
        // message consistent with the '' the shell resolved the slug to.
        Some(Value::Array(_)) | Some(Value::Object(_)) => "''".to_string(),
    }
}

/// Ok((job_id, log_file)) / Err(message) — the message is the 409 body.
fn start_model_job(kind: &'static str, data: &Value) -> Result<(String, String), String> {
    let model_v = data.get("model");
    let slug = match model_v {
        Some(Value::String(s)) => s.trim().to_string(),
        _ => String::new(),
    };
    let job_kind = format!("{kind}-model");
    let clash = with_registry(|r| {
        r.active.get(&job_kind).cloned().filter(|jid| {
            r.jobs
                .iter()
                .any(|(id, j)| id == jid && j.status == "running")
        })
    });
    if let Some(active) = clash {
        return Err(format!("{kind} model download already running (job {active})"));
    }
    let entry = match catalog_lookup(kind, &slug) {
        Some(e) => e,
        None => return Err(format!("unknown model slug {}", py_body_repr(model_v))),
    };
    // dest is llama.cpp only: safe_path first (its own message), then the
    // scanned-root bound. It reaches the script as a positional argument.
    let mut extra: Vec<String> = Vec::new();
    if kind == "llamacpp" {
        let raw = match data.get("dest") {
            Some(Value::String(s)) => s.trim().to_string(),
            _ => String::new(),
        };
        if !raw.is_empty() {
            let dest = match crate::comfyui::safe_path(&raw, "dest") {
                Ok(d) => d,
                Err(_) => {
                    return Err(
                        "invalid download destination (no spaces or shell metacharacters)".to_string(),
                    )
                }
            };
            if let Some(e) = validate_gguf_dest(&dest) {
                return Err(e);
            }
            extra.push(dest);
        }
    }
    let file_arg = if kind == "ollama" {
        gguf_quant_tag(entry.file)
    } else {
        entry.file.to_string()
    };
    let mut cmd = vec![
        "bash".to_string(),
        script(model_script(kind)),
        entry.repo.to_string(),
        file_arg,
        slug,
    ];
    cmd.extend(extra);
    // ts comes from the wall clock, same as python's int(time.time()): two
    // pulls of the same kind inside one second share a job id there too.
    let (job_id, log_path, log_file) = with_registry(|r| {
        let ts = now_wall().0;
        let job_id = format!("{kind}-model-{ts}");
        let log_path = log_dir().join(format!("{kind}_model_{ts}.log"));
        let log_file = log_path.to_string_lossy().into_owned();
        put_job(
            r,
            job_id.clone(),
            Job {
                kind: job_kind.clone(),
                status: "running".to_string(),
                log_file: log_file.clone(),
                started_at: iso_now(),
                model: Some(Value::String(entry.name.to_string())),
                ..Default::default()
            },
        );
        r.active.insert(job_kind.clone(), job_id.clone());
        (job_id, log_path, log_file)
    });
    let _ = std::fs::create_dir_all(log_dir());
    std::thread::spawn({
        let id = job_id.clone();
        let lp = log_path.clone();
        move || worker(id, lp, cmd)
    });
    Ok((job_id, log_file))
}

async fn model_route(
    proxy: Proxy,
    req: axum::extract::Request,
    kind: &'static str,
) -> Response {
    wall::serve_local_write_choice_async(proxy, req, MAX_WRITE_BODY, move |b| async move {
        if !activated() {
            return wall::WriteChoice::Relay;
        }
        let data = body_value(&b);
        match start_model_job(kind, &data) {
            Ok((job_id, log_file)) => wall::WriteChoice::Local(ok_job(&job_id, &log_file)),
            Err(m) => wall::WriteChoice::Local(err_status(409, &m)),
        }
    })
    .await
}

/// POST /api/installer/vllm-model — {model: slug}; curated safetensors repo.
pub async fn handle_vllm_model(
    State(proxy): State<Proxy>,
    req: axum::extract::Request,
) -> Response {
    model_route(proxy, req, "vllm").await
}
/// POST /api/installer/lmstudio-model — {model: slug}; curated GGUF file.
pub async fn handle_lmstudio_model(
    State(proxy): State<Proxy>,
    req: axum::extract::Request,
) -> Response {
    model_route(proxy, req, "lmstudio").await
}
/// POST /api/installer/llamacpp-model — {model: slug, dest?}; the same GGUF
/// files downloaded into a scanned GGUF root.
pub async fn handle_llamacpp_model(
    State(proxy): State<Proxy>,
    req: axum::extract::Request,
) -> Response {
    model_route(proxy, req, "llamacpp").await
}
/// POST /api/installer/ollama-model — {model: slug}; 'ollama pull
/// hf.co/<repo>:<QUANT>', the quant tag read out of the curated file name.
pub async fn handle_ollama_model(
    State(proxy): State<Proxy>,
    req: axum::extract::Request,
) -> Response {
    model_route(proxy, req, "ollama").await
}

// ---------------------------------------------------------------------------
// download jobs — installer.py start_{paiton,radiance,strata,comfy,media}_download_job
// ---------------------------------------------------------------------------
//
// The five Download buttons (Paiton, Radiance, Strata, ComfyUI, media backends)
// start like installs do — catalog lookup, one running job per card, a script
// that does the fetching — but each resolves something different around the
// lookup (a ComfyUI checkout, a LocalAI binary, a Strata data volume), so they
// keep their own function instead of a shared template. The commands name
// /usr/bin/python3.14 and POSIX paths; this module is cfg(unix), so a Windows
// shell relays the routes whole.

use crate::model_catalog_gen::{CatFile, COMFY_MODELS, MEDIA_MODELS, RADIANCE_MODELS, STRATA_MODELS};

/// `sys.executable if pc.IS_WINDOWS else '/usr/bin/python3.14'`: the download
/// scripts run under the SYSTEM interpreter, where huggingface_hub is installed
/// — not the Manager's venv. (On Windows python's own executable would be used;
/// the shell never runs these routes there.)
const SYSTEM_PY: &str = "/usr/bin/python3.14";

fn py_json_str(s: &str) -> String {
    // json.dumps(..., ensure_ascii=True): control chars and everything above
    // U+007F are \u-escaped, astral code points as a surrogate pair.
    let mut out = String::from("\"");
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c if (c as u32) < 0x80 => out.push(c),
            c if (c as u32) <= 0xFFFF => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => {
                let cp = c as u32 - 0x10000;
                out.push_str(&format!("\\u{:04x}\\u{:04x}", 0xD800 + (cp >> 10), 0xDC00 + (cp & 0x3FF)));
            }
        }
    }
    out.push('"');
    out
}

/// `json.dumps(cfg['files'])` — a list of [repo, pattern, dest] lists, default
/// separators (', ' between items). The script only json.loads it, but the
/// parity harness diffs the recorded argv bytes, and an entry that downloads the
/// wrong file is a silently wrong download.
fn py_json_files(files: &[CatFile]) -> String {
    let mut out = String::from("[");
    for (i, (a, b, c)) in files.iter().enumerate() {
        if i > 0 {
            out.push_str(", ");
        }
        out.push('[');
        for (j, part) in [a, b, c].iter().enumerate() {
            if j > 0 {
                out.push_str(", ");
            }
            out.push_str(&py_json_str(part));
        }
        out.push(']');
    }
    out.push(']');
    out
}

/// loaders.base.make_service_key: `re.sub(r'[^a-z0-9]+', '_', (model or
/// loader).lower()).strip('_')`, then `f"{loader}_{slug}"[:40] or loader`.
/// The slice is a code-point slice (python), and a run of separators becomes one
/// underscore — 'Qwen4 35B!!' -> 'qwen4_35b'.
fn make_service_key(loader: &str, model: &str) -> String {
    let src: &str = if model.is_empty() { loader } else { model };
    let mut slug = String::new();
    let mut pending = false;
    for ch in src.to_lowercase().chars() {
        if ch.is_ascii_alphanumeric() {
            if pending && !slug.is_empty() {
                slug.push('_');
            }
            pending = false;
            slug.push(ch);
        } else {
            pending = true;
        }
    }
    // .strip('_') on the slug: a name that starts or ends with punctuation.
    let slug = slug.trim_matches('_').to_string();
    let joined: String = format!("{loader}_{slug}").chars().take(40).collect();
    if joined.is_empty() {
        loader.to_string()
    } else {
        joined
    }
}

/// installer.media_models_dir(slug) — the subdir each backend keeps models in.
fn media_models_sub(slug: &str) -> &'static str {
    match slug {
        "invokeai" | "sglang" | "tensorrt" | "koboldcpp" | "llamafile" | "basalt" => "models",
        "wangp" => "ckpt",
        "acestep" | "diffrhythm" => "checkpoints",
        _ => "",
    }
}

pub(crate) fn media_models_dir(slug: &str) -> Option<PathBuf> {
    let dir = crate::inst_probe::expanduser(media_dir(slug)?);
    let sub = media_models_sub(slug);
    Some(if sub.is_empty() { PathBuf::from(dir) } else { PathBuf::from(dir).join(sub) })
}

/// installer.localai_binary() — one name rule for the LocalAI CLI (the Windows
/// installer drops local-ai.exe; this module is unix-only, so 'local-ai').
fn localai_binary() -> PathBuf {
    let dir = crate::inst_probe::expanduser(media_dir("localai").unwrap_or("~/localai"));
    PathBuf::from(dir).join("local-ai")
}

/// installer._comfy_models_dir(params): the card's dir (bounded like the
/// ComfyUI route: safe_path + home containment) then the four checkouts we know
/// about, first one holding main.py wins; its models/ is created on the way out.
fn comfy_models_dir(params: &Value) -> Result<PathBuf, String> {
    let home = crate::home_logs::home_dir().unwrap_or_else(|| PathBuf::from("~"));
    let mut cands: Vec<PathBuf> = Vec::new();
    let raw = params.get("dir").and_then(|v| v.as_str()).unwrap_or("").trim().to_string();
    if !raw.is_empty() {
        let p = match crate::comfyui::safe_path(&raw, "dir") {
            Ok(p) => p,
            Err(_) => return Err("invalid ComfyUI dir (no spaces or shell metacharacters)".to_string()),
        };
        if !crate::inst_probe::under_root(&p, &home) {
            return Err("invalid ComfyUI dir (must be inside the home directory)".to_string());
        }
        cands.push(PathBuf::from(p));
    }
    for c in ["~/ComfyUI-Shared", "~/ComfyUI-plain", "~/ComfyUI", "~/comfyui"] {
        cands.push(PathBuf::from(crate::inst_probe::expanduser(c)));
    }
    for c in cands {
        if c.join("main.py").exists() {
            let md = c.join("models");
            let _ = std::fs::create_dir_all(&md);
            return Ok(md);
        }
    }
    Err("No ComfyUI checkout found (looked at the card dir, ~/ComfyUI-Shared, ~/ComfyUI-plain, ~/ComfyUI)".to_string())
}

/// python's `_ACTIVE.get(key)` still 'running' in JOBS.
fn running_job(active_key: &str) -> Option<String> {
    with_registry(|r| {
        r.active.get(active_key).cloned().filter(|jid| {
            r.jobs.iter().any(|(id, j)| id == jid && j.status == "running")
        })
    })
}

/// The registry half of every download job. python builds id/log/kind per
/// builder, so they arrive as stems: id = `{id_stem}-{ts}`, log =
/// `{log_stem}_{ts}.log`.
fn start_dl_job(
    active_key: &str,
    id_stem: &str,
    log_stem: &str,
    kind: &str,
    model: Option<String>,
    cmd: Vec<String>,
    cwd: Option<PathBuf>,
) -> (String, String) {
    let (job_id, log_file) =
        register_dl_job(active_key, id_stem, log_stem, kind, model.map(Value::String));
    let log_path = PathBuf::from(&log_file);
    let _ = std::fs::create_dir_all(log_dir());
    std::thread::spawn({
        let id = job_id.clone();
        let lp = log_path.clone();
        move || worker_cwd(id, lp, cmd, cwd)
    });
    (job_id, log_file)
}

/// The same registration without the spawn — for a job python registers and then
/// kills itself (Popen TypeError).
fn register_dl_job(
    active_key: &str,
    id_stem: &str,
    log_stem: &str,
    kind: &str,
    model: Option<Value>,
) -> (String, String) {
    let ts = now_wall().0;
    let job_id = format!("{id_stem}-{ts}");
    let log_path = log_dir().join(format!("{log_stem}_{ts}.log"));
    let log_file = log_path.to_string_lossy().into_owned();
    with_registry(|r| {
        put_job(
            r,
            job_id.clone(),
            Job {
                kind: kind.to_string(),
                status: "running".to_string(),
                log_file: log_file.clone(),
                started_at: iso_now(),
                model,
                ..Default::default()
            },
        );
        r.active.insert(active_key.to_string(), job_id.clone());
    });
    (job_id, log_file)
}

fn py_type_name(v: &Value) -> &'static str {
    match v {
        Value::Null => "NoneType",
        Value::Bool(_) => "bool",
        Value::String(_) => "str",
        Value::Number(n) => {
            if n.is_i64() || n.is_u64() {
                "int"
            } else {
                "float"
            }
        }
        Value::Array(_) => "list",
        Value::Object(_) => "dict",
    }
}

/// One item of the argv as python assembles it: text, or the request value's
/// type when the body handed over something that is not a string.
#[derive(Debug)]
enum Arg {
    S(String),
    Bad(&'static str),
}

fn arg_bad(v: &Value) -> Arg {
    Arg::Bad(py_type_name(v))
}

/// python's `_job_worker` opens the job log, writes the header line, and only
/// then does `'$ ' + ' '.join(cmd)` — so a non-string argument dies in **join**,
/// before Popen is ever reached: `sequence item <i>: expected str instance,
/// <type> found`, with <i> counted over the whole argv. That is why the builder
/// keeps the bad value in place instead of bailing where it notices it.
/// Ok = every item is text, and the worker will really run.
fn arg_strings(cmd: &[Arg]) -> Result<Vec<String>, String> {
    let mut out = Vec::with_capacity(cmd.len());
    for (i, a) in cmd.iter().enumerate() {
        match a {
            Arg::S(s) => out.push(s.clone()),
            Arg::Bad(t) => {
                return Err(format!("sequence item {i}: expected str instance, {t} found"))
            }
        }
    }
    Ok(out)
}

/// The job python registered a moment before join raised: it is in the ledger
/// (so the API still answered with an id), its log holds the header line and
/// nothing else, and it never ran a command.
fn spawn_arg_type_job(
    active_key: &str,
    id_stem: &str,
    log_stem: &str,
    kind: &str,
    model: Option<&Value>,
    cmd: &[Arg],
) -> (String, String) {
    let (job_id, log_file) = register_dl_job(
        active_key,
        id_stem,
        log_stem,
        kind,
        model.cloned(),
    );
    let path = PathBuf::from(&log_file);
    let _ = std::fs::create_dir_all(
        path.parent().unwrap_or_else(|| std::path::Path::new(".")),
    );
    if let Ok(f) = std::fs::OpenOptions::new().create(true).append(true).open(&path) {
        let header = format!(
            "=== install started {} ===\n",
            strftime("%Y-%m-%d %H:%M:%S", &tm_now())
        );
        let _ = write_all(&f, header.as_bytes());
    }
    let detail = arg_strings(cmd).unwrap_err();
    finish_failed(&job_id, &detail);
    (job_id, log_file)
}

/// installer.start_paiton_download_job: model defaults to 'qwen38', no catalog
/// (the script resolves it), one job per card.
fn start_paiton_download_job(data: &Value) -> Result<(String, String), (u16, String)> {
    // guard first — python checks _ACTIVE before it looks at anything else
    if let Some(active) = running_job("paiton_download") {
        return Err((409, format!("paiton download already running (job {active})")));
    }
    // `model = params.get('model') or 'qwen38'`: the value itself goes into both
    // the job entry and the argv, so a dict downloads as a dict.
    let model = data
        .get("model")
        .filter(|v| truthy_value(v))
        .cloned()
        .unwrap_or_else(|| Value::String("qwen38".to_string()));
    let cmd = vec![
        Arg::S("bash".to_string()),
        Arg::S(script("install_paiton.sh")),
        match &model {
            Value::String(s) => Arg::S(s.clone()),
            x => arg_bad(x),
        },
        Arg::S(String::new()),
        Arg::S("--download-only".to_string()),
    ];
    match arg_strings(&cmd) {
        Ok(argv) => Ok(start_dl_job(
            "paiton_download",
            "paiton-download",
            "paiton_download",
            "paiton_download",
            model.as_str().map(|s| s.to_string()),
            argv,
            None,
        )),
        Err(_) => Ok(spawn_arg_type_job(
            "paiton_download",
            "paiton-download",
            "paiton_download",
            "paiton_download",
            Some(&model),
            &cmd,
        )),
    }
}

/// installer.start_radiance_download_job — `params.get('model', '')` (an
/// explicit null stays None, which simply misses the catalog).
fn start_radiance_download_job(data: &Value) -> Result<(String, String), (u16, String)> {
    let raw = data.get("model");
    let name = match raw {
        Some(Value::String(s)) => s.clone(),
        _ => String::new(),
    };
    let entry = match RADIANCE_MODELS.iter().find(|(n, _)| *n == name) {
        Some((_, e)) => e,
        None => {
            let shown = match raw {
                Some(v) => py_text(v),
                None => String::new(),
            };
            return Err((409, format!("Unknown model: {shown}")));
        }
    };
    if let Some(active) = running_job("radiance_download") {
        return Err((409, format!("radiance download already running (job {active})")));
    }
    let cmd = vec![
        "bash".to_string(),
        script("install_radiance.sh"),
        "--download".to_string(),
        name,
        entry.repo.to_string(),
        entry.file.to_string(),
    ];
    Ok(start_dl_job(
        "radiance_download",
        "radiance_dl",
        "radiance_dl",
        "radiance_download",
        None,
        cmd,
        None,
    ))
}

/// installer.start_strata_download_job — download into the volume the service
/// for this model would use. If that service exists, the script stops it for the
/// download and brings it back; the shell only passes its key.
fn start_strata_download_job(data: &Value) -> Result<(String, String), (u16, String)> {
    let raw = data.get("model");
    // python: `(params or {}).get('model') or ''` — a truthy non-string simply
    // misses the catalog and reprs into the message the way python printed it.
    let model = match raw {
        Some(v) if truthy(data, "model") && v.is_string() => v.as_str().unwrap().to_string(),
        Some(v) if truthy(data, "model") => {
            return Err((409, format!("Unknown Strata model: {}", py_body_repr(Some(v)))))
        }
        _ => String::new(),
    };
    let entry = match STRATA_MODELS.iter().find(|(n, _)| *n == model) {
        Some((_, e)) => e,
        None => {
            // python applies `or ''` first, so a falsy body value reprs as ''.
            let shown = py_body_repr(Some(&Value::String(model.clone())));
            return Err((409, format!("Unknown Strata model: {shown}")));
        }
    };
    let key = make_service_key("strata", &model);
    let volume = format!("strata-data-{key}");
    // services.json from the shared config tree; python falls back to the repo's
    // config dir, which is MANAGER_REPO_DIR for the shell, and treats any read
    // error as {}.
    let svc = crate::config_read::services().or_else(|| {
        let repo = std::env::var("MANAGER_REPO_DIR").ok().filter(|s| !s.trim().is_empty())?;
        let text = std::fs::read_to_string(PathBuf::from(repo).join("config").join("services.json")).ok()?;
        serde_json::from_str::<Value>(&text).ok()
    });
    // python: `key if _svc_cfg.get(key) else ''` — an entry that exists but is
    // falsy still means "no service to stop".
    let service_key = match svc.as_ref().and_then(|v| v.get(&key)) {
        Some(entry) if truthy_value(entry) => key.clone(),
        _ => String::new(),
    };
    if let Some(active) = running_job("strata_download") {
        return Err((409, format!("strata download already running (job {active})")));
    }
    let cmd = vec![
        "bash".to_string(),
        script("strata_download_model.sh"),
        entry.family.to_string(),
        entry.model.to_string(),
        volume,
        service_key,
    ];
    Ok(start_dl_job(
        "strata_download",
        "strata-download",
        "strata_download",
        "strata_download",
        Some(model),
        cmd,
        None,
    ))
}

/// installer.start_comfy_download_job
fn start_comfy_download_job(data: &Value) -> Result<(String, String), (u16, String)> {
    let raw = data.get("model");
    let name = match raw {
        Some(Value::String(s)) if !s.is_empty() => s.clone(),
        _ => String::new(),
    };
    let entry = match COMFY_MODELS.iter().find(|(n, _)| *n == name) {
        Some((_, e)) => e,
        None => {
            // `params.get('model') or ''` then the f-string: a truthy non-string
            // shows as str(value), a falsy one as ''.
            let shown = if truthy(data, "model") { py_text(raw.unwrap()) } else { String::new() };
            return Err((409, format!("Unknown ComfyUI model: {shown}")));
        }
    };
    let models_dir = match comfy_models_dir(data) {
        Ok(d) => d,
        Err(m) => return Err((409, m)),
    };
    if let Some(active) = running_job("comfyui_download") {
        return Err((409, format!("ComfyUI download already running (job {active})")));
    }
    let cmd = vec![
        SYSTEM_PY.to_string(),
        script("download_comfyui_model.py"),
        models_dir.to_string_lossy().into_owned(),
        py_json_files(entry.files),
    ];
    Ok(start_dl_job(
        "comfyui_download",
        "comfyui_dl",
        "comfyui_dl",
        "comfyui_download",
        None,
        cmd,
        None,
    ))
}

/// installer.start_media_download_job — the media backend cards share one
/// route; the slug is in the body. A 'gallery' entry is installed by LocalAI's
/// own CLI (which resolves backends/ and models/ relative to cwd, hence the
/// mkdirs and the job cwd); everything else goes through the dir-aware
/// download script.
fn start_media_download_job(data: &Value) -> Result<(String, String), (u16, String)> {
    let slug_raw = data.get("slug");
    let slug = match slug_raw {
        Some(Value::String(s)) if !s.is_empty() => s.clone(),
        _ => String::new(),
    };
    let model_raw = data.get("model");
    let model = match model_raw {
        Some(Value::String(s)) if !s.is_empty() => s.clone(),
        _ => String::new(),
    };
    let entry = MEDIA_MODELS
        .iter()
        .find(|g| g.slug == slug)
        .and_then(|g| g.models.iter().find(|(m, _)| *m == model))
        .map(|(_, e)| e);
    let entry = match entry {
        Some(e) => e,
        None => {
            let slug_shown = if truthy(data, "slug") {
                py_text(slug_raw.unwrap())
            } else {
                "media".to_string()
            };
            let model_shown = if truthy(data, "model") { py_text(model_raw.unwrap()) } else { String::new() };
            return Err((409, format!("Unknown {slug_shown} model: {model_shown}")));
        }
    };
    if entry.managed == Some(false) {
        return Err((
            409,
            format!("{} is downloaded by the app itself on first run — nothing to fetch here.", entry.name),
        ));
    }
    let active_key = format!("media_dl_{slug}");
    let (cmd, cwd): (Vec<String>, Option<PathBuf>) = match entry.gallery {
        Some(gallery) => {
            let binary = localai_binary();
            if !binary.exists() {
                return Err((409, "LocalAI is not installed yet — install it first.".to_string()));
            }
            if let Some(bdir) = binary.parent() {
                let _ = std::fs::create_dir_all(bdir.join("backends"));
                let _ = std::fs::create_dir_all(bdir.join("models"));
            }
            let job_cwd = media_dir(&slug).map(|d| PathBuf::from(crate::inst_probe::expanduser(d)));
            (
                vec![binary.to_string_lossy().into_owned(), "models".to_string(), "install".to_string(), gallery.to_string()],
                job_cwd,
            )
        }
        None => {
            let md = match media_models_dir(&slug) {
                Some(d) => d,
                None => return Err((409, format!("Unknown {slug} model: {model}"))),
            };
            // python's os.makedirs runs in the request: a failure raises there
            // (Flask's HTML 500), so the shell refuses rather than starting a
            // job whose destination cannot be created.
            if let Err(e) = std::fs::create_dir_all(&md) {
                return Err((500, format!("could not create {}: {e}", md.display())));
            }
            (
                vec![
                    SYSTEM_PY.to_string(),
                    script("download_media_model.py"),
                    md.to_string_lossy().into_owned(),
                    py_json_files(entry.files),
                ],
                None,
            )
        }
    };
    if let Some(active) = running_job(&active_key) {
        return Err((409, format!("{slug} download already running (job {active})")));
    }
    Ok(start_dl_job(
        &active_key,
        &format!("media_dl-{slug}"),
        &format!("media_dl_{slug}"),
        &format!("media_dl_{slug}"),
        None,
        cmd,
        cwd,
    ))
}

/// `str(x or '')` — the Paiton card's numeric-ish options: python stringifies
/// whatever arrives, so a JSON number/list/dict reaches the script as its str(),
/// never as a type error. str() of a container IS its repr in python, which is
/// why the containers do not go through the JSON writer.
fn str_or_empty(v: Option<&Value>) -> String {
    match v {
        Some(x) if truthy_value(x) => py_display(x),
        _ => String::new(),
    }
}

fn py_display(v: &Value) -> String {
    match v {
        Value::Array(_) | Value::Object(_) => crate::auth_write::py_repr(v),
        other => py_text(other),
    }
}

/// The Paiton install argv as python assembles it: `[bash, install_paiton.sh,
/// model, port]` (+ `--kv-cache x`) (+ `--context y`). `model` and `kv_cache`
/// are the request value itself, so a non-string stays in place as `Arg::Bad`
/// and the job dies in the worker's `' '.join(cmd)`. `port` and `context` are
/// stringified first (`str(x or '')`), so they can never raise.
fn paiton_install_argv(
    model: Arg,
    port: String,
    kv_cache: Option<&Value>,
    context: String,
) -> Vec<Arg> {
    let mut cmd = vec![
        Arg::S("bash".to_string()),
        Arg::S(script("install_paiton.sh")),
        model,
        Arg::S(port),
    ];
    if let Some(kv) = kv_cache {
        cmd.push(Arg::S("--kv-cache".to_string()));
        cmd.push(match kv {
            Value::String(k) => Arg::S(k.clone()),
            x => arg_bad(x),
        });
    }
    if !context.is_empty() {
        cmd.push(Arg::S("--context".to_string()));
        cmd.push(Arg::S(context));
    }
    cmd
}

/// POST /api/installer/paiton (installer.py 3801): pull the Paiton image,
/// download weights, recreate the container.
fn start_paiton_install_job(data: &Value) -> Result<(String, String), (u16, String)> {
    if let Some(active) = running_job("paiton") {
        return Err((409, format!("paiton install already running (job {active})")));
    }
    // `model = params.get('model') or 'qwen38'` — the effective value is what the
    // job entry stores, so an absent model still says 'qwen38' in GET /jobs.
    let raw = data.get("model").filter(|v| truthy_value(v));
    let model = raw.cloned().unwrap_or_else(|| Value::String("qwen38".to_string()));
    let model_arg = match &model {
        Value::String(s) => Arg::S(s.clone()),
        x => arg_bad(x),
    };
    let cmd = paiton_install_argv(
        model_arg,
        str_or_empty(data.get("port")),
        if truthy(data, "kv_cache") { data.get("kv_cache") } else { None },
        str_or_empty(data.get("context")),
    );
    match arg_strings(&cmd) {
        Ok(argv) => Ok(start_dl_job(
            "paiton",
            "paiton",
            "paiton",
            "paiton",
            model.as_str().map(|s| s.to_string()),
            argv,
            None,
        )),
        Err(_) => Ok(spawn_arg_type_job("paiton", "paiton", "paiton", "paiton", Some(&model), &cmd)),
    }
}

/// POST /api/installer/radiance (installer.py 4780): pull the Radiance image.
/// The body is ignored entirely — no type-error path exists.
fn start_radiance_install_job(_data: &Value) -> Result<(String, String), (u16, String)> {
    if let Some(active) = running_job("radiance") {
        return Err((409, format!("radiance install already running (job {active})")));
    }
    Ok(start_dl_job(
        "radiance",
        "radiance",
        "radiance",
        "radiance",
        None,
        vec!["bash".to_string(), script("install_radiance.sh")],
        None,
    ))
}

/// POST /api/installer/strata (installer.py 3977): pull the image for this
/// computer's card family. `tag` is passed to Popen raw (a non-string is a type
/// error); when it is absent or falsy the loader's image_tag() picks the family
/// and '' when even that has no answer.
fn start_strata_install_job(data: &Value) -> Result<(String, String), (u16, String)> {
    if let Some(active) = running_job("strata") {
        return Err((409, format!("strata install already running (job {active})")));
    }
    let raw = data.get("tag").filter(|v| truthy_value(v));
    let cmd = vec![
        Arg::S("bash".to_string()),
        Arg::S(script("install_strata.sh")),
        match raw {
            Some(Value::String(s)) => Arg::S(s.clone()),
            Some(x) => arg_bad(x),
            None => Arg::S(regen::strata_image_tag().unwrap_or_default()),
        },
    ];
    match arg_strings(&cmd) {
        Ok(argv) => Ok(start_dl_job(
            "strata",
            "strata",
            "strata",
            "strata",
            None,
            argv,
            None,
        )),
        Err(_) => Ok(spawn_arg_type_job("strata", "strata", "strata", "strata", None, &cmd)),
    }
}

async fn dl_route(
    proxy: Proxy,
    req: axum::extract::Request,
    start: fn(&Value) -> Result<(String, String), (u16, String)>,
) -> Response {
    wall::serve_local_write_choice_async(proxy, req, MAX_WRITE_BODY, move |b| async move {
        if !activated() {
            return wall::WriteChoice::Relay;
        }
        let data = body_value(&b);
        match start(&data) {
            Ok((job_id, log_file)) => wall::WriteChoice::Local(ok_job(&job_id, &log_file)),
            Err((status, m)) => wall::WriteChoice::Local(err_status(status, &m)),
        }
    })
    .await
}

/// POST /api/installer/paiton-download — {model?}: Paiton's own download.
pub async fn handle_paiton_download(
    State(proxy): State<Proxy>,
    req: axum::extract::Request,
) -> Response {
    dl_route(proxy, req, start_paiton_download_job).await
}
/// POST /api/installer/radiance/download — {model: display name}.
pub async fn handle_radiance_download(
    State(proxy): State<Proxy>,
    req: axum::extract::Request,
) -> Response {
    dl_route(proxy, req, start_radiance_download_job).await
}
/// POST /api/installer/strata/download — {model: display name}; pulls into the
/// service's data volume.
pub async fn handle_strata_download(
    State(proxy): State<Proxy>,
    req: axum::extract::Request,
) -> Response {
    dl_route(proxy, req, start_strata_download_job).await
}
/// POST /api/installer/comfyui/download — {model: slug, dir?: checkout}.
pub async fn handle_comfy_download(
    State(proxy): State<Proxy>,
    req: axum::extract::Request,
) -> Response {
    dl_route(proxy, req, start_comfy_download_job).await
}
/// POST /api/installer/media/download — {slug, model}; gallery entries run
/// LocalAI's own installer.
pub async fn handle_media_download(
    State(proxy): State<Proxy>,
    req: axum::extract::Request,
) -> Response {
    dl_route(proxy, req, start_media_download_job).await
}
/// POST /api/installer/paiton — {model?, port?, kv_cache?, context?}.
pub async fn handle_paiton_install(
    State(proxy): State<Proxy>,
    req: axum::extract::Request,
) -> Response {
    dl_route(proxy, req, start_paiton_install_job).await
}
/// POST /api/installer/radiance — body ignored; pulls the image.
pub async fn handle_radiance_install(
    State(proxy): State<Proxy>,
    req: axum::extract::Request,
) -> Response {
    dl_route(proxy, req, start_radiance_install_job).await
}
/// POST /api/installer/strata — {tag?}; the family comes from the card.
pub async fn handle_strata_install(
    State(proxy): State<Proxy>,
    req: axum::extract::Request,
) -> Response {
    dl_route(proxy, req, start_strata_install_job).await
}


#[cfg(test)]
thread_local! {
    /// Two jobs started in the same second would collide (the real path gets
    /// its ts from time.time(), which is fine — installs never start twice in
    /// one second); tests need distinct ids.
    static NEXT_TS_BIAS: std::cell::Cell<i64> = const { std::cell::Cell::new(0) };
}

// ---------------------------------------------------------------------------
// cancel (installer.py 3277-3343)
// ---------------------------------------------------------------------------

/// Err(message) = the 400 body. None = cancelled.
fn cancel_job(job_id: &str) -> Option<String> {
    let (pid, log_file) = match with_registry(|r| -> Result<(Option<u32>, String), String> {
        let j = match find_job_mut(r, job_id) {
            Some(j) => j,
            None => return Err(format!("unknown job: {job_id}")),
        };
        if j.status != "running" {
            return Err("job is not running".to_string());
        }
        let pid = j.proc_pid;
        let log_file = j.log_file.clone();
        j.cancel_requested = true;
        Ok((pid, log_file))
    }) {
        Ok(v) => v,
        Err(m) => return Some(m),
    };
    let pid = match pid {
        Some(p) => p,
        None => return Some("job process has not started yet".to_string()),
    };
    if !kill_tree(pid) {
        with_registry(|r| {
            if let Some(j) = find_job_mut(r, job_id) {
                j.cancel_requested = false;
            }
        });
        return Some("job process already exited".to_string());
    }
    if let Ok(f) = std::fs::OpenOptions::new().create(true).append(true).open(&log_file) {
        let _ = write_all(
            &f,
            format!("\n=== cancelled by user {} ===\n", strftime("%Y-%m-%d %H:%M:%S", &tm_now()))
                .as_bytes(),
        );
    }
    None
}

fn cancel_running_for_kind(kind: &str) -> Option<String> {
    let running = with_registry(|r| {
        r.jobs
            .iter()
            .filter(|(_, j)| {
                j.status == "running" && (j.kind == kind || j.kind.starts_with(&format!("{kind}-")))
            })
            .map(|(jid, _)| jid.clone())
            .collect::<Vec<_>>()
    });
    if running.is_empty() {
        return Some(format!("no running {kind} job to cancel"));
    }
    // Python keeps the LAST error (the loop reuses `err`), and cancels them all.
    let mut err = None;
    for jid in running {
        err = cancel_job(&jid);
    }
    err
}

// ---------------------------------------------------------------------------
// routes
// ---------------------------------------------------------------------------

fn body_value(bytes: &[u8]) -> Value {
    // request.get_json(silent=True) or {}
    serde_json::from_slice(bytes).unwrap_or_else(|_| Value::Object(Map::new()))
}

fn ok_job(job_id: &str, log_file: &str) -> Response {
    let v = serde_json::json!({ "success": true, "job": job_id, "log_file": log_file });
    ApiResponse(v).into_response()
}

fn err_status(status: u16, message: &str) -> Response {
    let v = serde_json::json!({ "success": false, "message": message });
    (axum::http::StatusCode::from_u16(status).unwrap(), ApiResponse(v)).into_response()
}

/// The one shape every install/update route shares: {success, job, log_file},
/// with the engine's message on failure. use_body=false is the `start_job(kind,
/// {})` cards; status is 400 everywhere except media/install (409).
async fn start_route(
    proxy: Proxy,
    req: axum::extract::Request,
    kind: &'static str,
    use_body: bool,
    on_err: u16,
) -> Response {
    wall::serve_local_write_choice_async(proxy, req, MAX_WRITE_BODY, move |b| async move {
        if !activated() {
            return wall::WriteChoice::Relay;
        }
        let data = body_value(&b);
        let params = if use_body { data } else { Value::Object(Map::new()) };
        let kind_v = Value::String(kind.to_string());
        match start_install_like_job(&kind_v, &params, "install") {
            Ok((job_id, log_file)) => wall::WriteChoice::Local(ok_job(&job_id, &log_file)),
            Err(m) => wall::WriteChoice::Local(err_status(on_err, &m)),
        }
    })
    .await
}

pub async fn handle_vllm(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    start_route(proxy, req, "vllm", true, 400).await
}
pub async fn handle_hermes(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    start_route(proxy, req, "hermes", false, 400).await
}
pub async fn handle_hermes_desktop(
    State(proxy): State<Proxy>,
    req: axum::extract::Request,
) -> Response {
    start_route(proxy, req, "hermes-desktop", false, 400).await
}
pub async fn handle_comfyui(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    start_route(proxy, req, "comfyui", true, 400).await
}
pub async fn handle_unsloth(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    start_route(proxy, req, "unsloth", true, 400).await
}
pub async fn handle_llamafactory(
    State(proxy): State<Proxy>,
    req: axum::extract::Request,
) -> Response {
    start_route(proxy, req, "llamafactory", true, 400).await
}
pub async fn handle_lmstudio(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    start_route(proxy, req, "lmstudio", false, 400).await
}
pub async fn handle_guidellm(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    start_route(proxy, req, "guidellm", true, 400).await
}
pub async fn handle_intel(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    start_route(proxy, req, "intel", true, 400).await
}
pub async fn handle_openviking(
    State(proxy): State<Proxy>,
    req: axum::extract::Request,
) -> Response {
    start_route(proxy, req, "openviking", true, 400).await
}
pub async fn handle_searxng(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    start_route(proxy, req, "searxng", false, 400).await
}
pub async fn handle_docker(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    start_route(proxy, req, "docker", false, 400).await
}
pub async fn handle_qwen(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    start_route(proxy, req, "qwen", true, 400).await
}
pub async fn handle_codex(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    start_route(proxy, req, "codex", true, 400).await
}
pub async fn handle_aider(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    start_route(proxy, req, "aider", true, 400).await
}
pub async fn handle_opencode(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    start_route(proxy, req, "opencode", false, 400).await
}
pub async fn handle_openclaw(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    start_route(proxy, req, "openclaw", false, 400).await
}
pub async fn handle_openhands(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    start_route(proxy, req, "openhands", false, 400).await
}
pub async fn handle_vcc(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    start_route(proxy, req, "vcc", true, 400).await
}
pub async fn handle_llamacpp(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    start_route(proxy, req, "llamacpp", true, 400).await
}
pub async fn handle_ollama(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    start_route(proxy, req, "ollama", true, 400).await
}

/// POST /api/installer/update — the kind allow-list runs BEFORE the engine
/// (app.py 18937) with its own message; the engine then builds the same
/// idempotent install script with operation 'update'.
pub async fn handle_update(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    wall::serve_local_write_choice_async(proxy, req, MAX_WRITE_BODY, |b| async move {
        if !activated() {
            return wall::WriteChoice::Relay;
        }
        let data = body_value(&b);
        let kind = data.get("kind");
        let known = match kind {
            Some(Value::String(s)) => {
                [
                    "vllm", "hermes", "comfyui", "lmstudio", "openviking", "strata", "qwen",
                    "codex", "aider", "llamacpp", "ollama", "intel", "opencode", "openclaw",
                    "openhands", "guidellm", "unsloth", "llamafactory",
                ]
                .contains(&s.as_str())
                    || media_dir(s).is_some()
            }
            _ => false,
        };
        if !known {
            return wall::WriteChoice::Local(err_status(400, "kind must be vllm, hermes, comfyui, lmstudio, openviking, strata, qwen, codex, aider, llamacpp, ollama, intel, opencode, openclaw, openhands, guidellm, unsloth, or llamafactory"));
        }
        match start_install_like_job(&kind.cloned().unwrap_or(Value::Null), &data, "update") {
            Ok((job_id, log_file)) => wall::WriteChoice::Local(ok_job(&job_id, &log_file)),
            Err(m) => wall::WriteChoice::Local(err_status(400, &m)),
        }
    })
    .await
}

/// POST /api/installer/media/install — {slug, dir?}; the slug IS the kind
/// (`install_<slug>.sh`), and a job clash is a 409 here.
pub async fn handle_media_install(
    State(proxy): State<Proxy>,
    req: axum::extract::Request,
) -> Response {
    wall::serve_local_write_choice_async(proxy, req, MAX_WRITE_BODY, |b| async move {
        if !activated() {
            return wall::WriteChoice::Relay;
        }
        let data = body_value(&b);
        let slug = data.get("slug");
        let known = match slug {
            Some(Value::String(s)) => media_dir(s).is_some(),
            _ => false,
        };
        if !known {
            return wall::WriteChoice::Local(err_status(
                400,
                &format!("unknown media backend: {}", py_text(slug.unwrap_or(&Value::Null))),
            ));
        }
        match start_install_like_job(&slug.cloned().unwrap(), &data, "install") {
            Ok((job_id, log_file)) => wall::WriteChoice::Local(ok_job(&job_id, &log_file)),
            Err(m) => wall::WriteChoice::Local(err_status(409, &m)),
        }
    })
    .await
}

/// POST /api/installer/uninstall — {kind, venv?, dir?, remove_venv?,
/// remove_checkout?, remove_workspace?, profile?}. The allow-list is the
/// route's own (app.py 19591) and its message is verbatim: it names eighteen
/// kinds and stops at 'unsloth' even though llamafactory and the media slugs
/// are accepted too, so the list and the string are deliberately not derived
/// from one another.
pub async fn handle_uninstall(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    wall::serve_local_write_choice_async(proxy, req, MAX_WRITE_BODY, |b| async move {
        if !activated() {
            return wall::WriteChoice::Relay;
        }
        let data = body_value(&b);
        let kind = data.get("kind");
        let known = match kind {
            Some(Value::String(s)) => [
                "vllm", "hermes", "comfyui", "lmstudio", "openviking", "strata", "qwen", "codex",
                "aider", "llamacpp", "ollama", "intel", "opencode", "openclaw", "openhands",
                "guidellm", "vcc", "unsloth", "llamafactory",
            ]
            .contains(&s.as_str())
                || media_dir(s).is_some(),
            _ => false,
        };
        if !known {
            return wall::WriteChoice::Local(err_status(400, "kind must be vllm, hermes, comfyui, lmstudio, openviking, strata, qwen, codex, aider, llamacpp, ollama, intel, opencode, openclaw, openhands, guidellm, vcc, or unsloth"));
        }
        // Same registry as install/update: an install in flight for this kind
        // blocks the uninstall, and the clash reads '{kind} job already
        // running (job …)'.
        match start_uninstall_job(&kind.cloned().unwrap_or(Value::Null), &data) {
            Ok((job_id, log_file)) => wall::WriteChoice::Local(ok_job(&job_id, &log_file)),
            Err(m) => wall::WriteChoice::Local(err_status(400, &m)),
        }
    })
    .await
}

/// POST /api/installer/cancel — {job} for one id, {kind} for that kind's
/// running job(s) (sub-kinds included: 'llamacpp' also catches 'llamacpp-model').
pub async fn handle_cancel(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    wall::serve_local_write_choice_async(proxy, req, MAX_WRITE_BODY, |b| async move {
        if !activated() {
            return wall::WriteChoice::Relay;
        }
        let data = body_value(&b);
        let job = data.get("job").and_then(Value::as_str).unwrap_or("").trim().to_string();
        let kind = data.get("kind").and_then(Value::as_str).unwrap_or("").trim().to_string();
        if !job.is_empty() {
            // re.fullmatch(r'[A-Za-z0-9_-]+', job) — no '.', unlike a kind.
            let ok = !job.is_empty()
                && job.chars().all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-');
            if !ok {
                return wall::WriteChoice::Local(err_status(400, "bad job id"));
            }
            // A job id the shell never started belongs to one of Python's own
            // job families (downloads, benchmarks, update-all) — those routes
            // are still relayed, so the cancel has to go there too.
            if !has_job(&job) {
                return wall::WriteChoice::Relay;
            }
            return match cancel_job(&job) {
                None => wall::WriteChoice::Local(ok_message(&format!("job {job} cancelled"))),
                Some(m) => wall::WriteChoice::Local(err_status(400, &m)),
            };
        }
        let ok = !kind.is_empty()
            && kind.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_' || c == '-');
        if !ok {
            return wall::WriteChoice::Local(err_status(400, "bad kind"));
        }
        match cancel_running_for_kind(&kind) {
            None => wall::WriteChoice::Local(ok_message(&format!("{kind} job cancelled"))),
            // Nothing of that kind runs here: ask the backend, which owns the
            // download/benchmark families and answers with its own message.
            Some(_) => wall::WriteChoice::Relay,
        }
    })
    .await
}

fn ok_message(message: &str) -> Response {
    let v = serde_json::json!({ "success": true, "message": message });
    ApiResponse(v).into_response()
}

/// GET /api/installer/jobs — the raw ledger; /api/installer/status embeds the
/// same array (inst_status::fetch_jobs), so both halves follow this flag.
pub async fn handle_jobs(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    // The wall takes the Proxy to relay with; the local half needs its own
    // handle to fetch the backend's ledger, so clone before the move.
    let fetch = proxy.clone();
    wall::serve_local_read_choice_async(proxy, req, move || async move {
        if !activated() {
            return None;
        }
        Some(ApiResponse(serde_json::json!({ "jobs": merged_jobs(&fetch).await })).into_response())
    })
    .await
}

// Keep the unused-import checker honest about the raw-body helper.
#[allow(dead_code)]
fn _body_shape_is_json(bytes: &[u8]) -> String {
    flask_json_body(&body_value(bytes))
}

// ---------------------------------------------------------------------------
// parity tests
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    /// The registry is one process-global map, and cargo runs these tests on
    /// parallel threads: a test that plants a 'running' job for 'paiton',
    /// 'radiance', 'strata' or 'vllm-model' makes another test's real start
    /// answer the clash 409 instead of starting (seen as
    /// `paiton install already running (job paiton-1)`). Every test that plants
    /// an _ACTIVE entry, and every test that starts a real job in one of those
    /// key spaces, holds this for its body.
    static ACTIVE_GUARD_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

    fn params(j: &str) -> Value {
        serde_json::from_str(j).unwrap()
    }

    fn scripts(name: &str) -> String {
        scripts_dir().join(name).to_string_lossy().into_owned()
    }

    // ---- download jobs (Q.5) ------------------------------------------------

    #[test]
    fn make_service_key_matches_the_python_slug_rule() {
        assert_eq!(
            make_service_key("strata", "Qwen4 35B-A3B Compact (Strata)"),
            "strata_qwen4_35b_a3b_compact_strata"
        );
        assert_eq!(make_service_key("strata", "  !!Hy4-Flash SQ-64!!  "), "strata_hy4_flash_sq_64");
        // python: `(model or loader_key)` — an empty name falls back to the loader
        assert_eq!(make_service_key("strata", ""), "strata_strata");
        // [:40] slices the WHOLE key (code points), not the slug
        let long = make_service_key("strata", &"a".repeat(80));
        assert_eq!(long.chars().count(), 40);
        assert_eq!(long, format!("strata_{}", "a".repeat(33)));
    }

    #[test]
    fn py_json_files_is_json_dumps_of_the_file_triples() {
        let one: &[CatFile] = &[("a/b", "x y.bin", "sub/x y.bin")];
        assert_eq!(py_json_files(one), "[[\"a/b\", \"x y.bin\", \"sub/x y.bin\"]]");
        let two: &[CatFile] = &[("a", "b", "c"), ("d", "e", "f")];
        assert_eq!(py_json_files(two), "[[\"a\", \"b\", \"c\"], [\"d\", \"e\", \"f\"]]");
        assert_eq!(py_json_files(&[]), "[]");
        // ensure_ascii=True, lowercase hex, astral points as a surrogate pair
        let uni: &[CatFile] = &[("\u{e9}", "\u{1F600}", "q\"x\\")];
        assert_eq!(py_json_files(uni), "[[\"\\u00e9\", \"\\ud83d\\ude00\", \"q\\\"x\\\\\"]]");
    }

    #[test]
    fn media_models_dir_follows_each_backend_layout() {
        for (slug, sub) in [
            ("invokeai", "models"),
            ("wangp", "ckpt"),
            ("acestep", "checkpoints"),
            ("basalt", "models"),
            ("localai", ""),
            ("musicgpt", ""),
        ] {
            let base = PathBuf::from(crate::inst_probe::expanduser(media_dir(slug).unwrap()));
            let want = if sub.is_empty() { base.clone() } else { base.join(sub) };
            assert_eq!(media_models_dir(slug).unwrap(), want, "{slug}");
        }
    }

    #[test]
    fn the_catalog_tables_carry_what_the_jobs_read() {
        let localai = MEDIA_MODELS.iter().find(|g| g.slug == "localai").expect("localai group");
        let gallery = localai
            .models
            .iter()
            .find(|(m, _)| *m == "kokoro")
            .map(|(_, g)| g)
            .expect("kokoro");
        assert_eq!(gallery.gallery, Some("kokoro"));
        assert!(gallery.files.is_empty(), "gallery rows are installed by LocalAI itself");
        let rad = RADIANCE_MODELS.iter().find(|(n, _)| *n == "Breeze TTS 2 BF16").expect("breeze");
        assert!(!rad.1.repo.is_empty() && !rad.1.file.is_empty());
        let st = STRATA_MODELS.iter().find(|(n, _)| *n == "Hy4-Flash SQ-64").expect("hy4");
        assert_eq!((st.1.family, st.1.model), ("hy4-flash", "SQ-64"));
    }

    #[test]
    fn unknown_names_refuse_with_python_messages() {
        let (st, msg) = start_radiance_download_job(&params(r#"{"model":"nope"}"#)).unwrap_err();
        assert_eq!((st, msg.as_str()), (409, "Unknown model: nope"));
        let (_, msg) = start_radiance_download_job(&params(r#"{"model":null}"#)).unwrap_err();
        assert_eq!(msg, "Unknown model: None");
        let (_, msg) = start_radiance_download_job(&params("{}")).unwrap_err();
        assert_eq!(msg, "Unknown model: ");
        let (_, msg) = start_strata_download_job(&params(r#"{"model":"nope"}"#)).unwrap_err();
        assert_eq!(msg, "Unknown Strata model: 'nope'");
        let (_, msg) = start_strata_download_job(&params(r#"{"model":5}"#)).unwrap_err();
        assert_eq!(msg, "Unknown Strata model: 5");
        let (_, msg) = start_strata_download_job(&params(r#"{"model":null}"#)).unwrap_err();
        assert_eq!(msg, "Unknown Strata model: ''", "`or ''` applies before the message");
        let (_, msg) = start_comfy_download_job(&params(r#"{"model":"nope"}"#)).unwrap_err();
        assert_eq!(msg, "Unknown ComfyUI model: nope");
        let (_, msg) = start_media_download_job(&params(r#"{"model":"x"}"#)).unwrap_err();
        assert_eq!(msg, "Unknown media model: x", "an empty slug prints 'media'");
        let (_, msg) = start_media_download_job(&params(r#"{"slug":"localai","model":"x"}"#)).unwrap_err();
        assert_eq!(msg, "Unknown localai model: x");
    }

    #[test]
    fn unmanaged_media_entries_refuse_by_name() {
        let (st, msg) =
            start_media_download_job(&params(r#"{"slug":"musicgpt","model":"musicgen-small"}"#))
                .unwrap_err();
        assert_eq!(st, 409);
        assert!(
            msg.ends_with(" is downloaded by the app itself on first run \u{2014} nothing to fetch here."),
            "{msg}"
        );
        assert!(!msg.starts_with("Unknown"), "the entry exists: {msg}");
    }

    #[test]
    fn the_comfy_dir_param_is_bounded_before_anything_runs() {
        let (st, msg) =
            start_comfy_download_job(&params(r#"{"model":"z-image-turbo","dir":"/tmp/a b"}"#)).unwrap_err();
        assert_eq!(
            (st, msg.as_str()),
            (409, "invalid ComfyUI dir (no spaces or shell metacharacters)")
        );
        let (_, msg) =
            start_comfy_download_job(&params(r#"{"model":"z-image-turbo","dir":"/etc"}"#)).unwrap_err();
        assert_eq!(msg, "invalid ComfyUI dir (must be inside the home directory)");
    }

    #[test]
    fn a_gallery_entry_without_the_localai_binary_starts_nothing() {
        if localai_binary().exists() {
            return; // a box that has LocalAI installed takes the real branch
        }
        let (st, msg) =
            start_media_download_job(&params(r#"{"slug":"localai","model":"kokoro"}"#)).unwrap_err();
        assert_eq!((st, msg.as_str()), (409, "LocalAI is not installed yet \u{2014} install it first."));
    }

    #[test]
    fn paiton_registers_then_fails_where_python_would_hit_popen() {
        // python puts the body value straight into Popen: a dict dies there with
        // TypeError, but only AFTER the job is registered, so the API still
        // answers with a job id and the job flips to 'failed'.
        let (job_id, _log) = start_paiton_download_job(&params(r#"{"model": {"a": 1}}"#)).unwrap();
        let seen = with_registry(|r| {
            r.jobs
                .iter()
                .find(|(id, _)| id == &job_id)
                .map(|(_, j)| (j.status.clone(), j.kind.clone()))
        });
        assert_eq!(seen, Some(("failed".to_string(), "paiton_download".to_string())));
    }

    #[test]
    fn the_install_cards_clash_before_they_look_at_the_body() {
        let _serial = ACTIVE_GUARD_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        // _ACTIVE is checked inside the lock, before the params are read: a live
        // job answers even for a body that would otherwise be refused.
        for kind in ["paiton", "radiance", "strata"] {
            with_registry(|r| {
                r.jobs.push((
                    format!("{kind}-1"),
                    Job {
                        kind: kind.into(),
                        status: "running".into(),
                        log_file: "/dev/null".into(),
                        started_at: "2027-01-01T00:00:00".into(),
                        ..Default::default()
                    },
                ));
                r.active.insert(kind.into(), format!("{kind}-1"));
            });
        }
        assert_eq!(
            start_paiton_install_job(&params(r#"{"model": {"bad": 1}}"#)).unwrap_err(),
            (409, "paiton install already running (job paiton-1)".to_string())
        );
        assert_eq!(
            start_radiance_install_job(&params("{}")).unwrap_err(),
            (409, "radiance install already running (job radiance-1)".to_string())
        );
        assert_eq!(
            start_strata_install_job(&params(r#"{"tag": 5}"#)).unwrap_err(),
            (409, "strata install already running (job strata-1)".to_string())
        );
        // The registry is process-global, so leave no 'running' job behind.
        with_registry(|r| {
            for kind in ["paiton", "radiance", "strata"] {
                r.jobs.retain(|(id, _)| id != &format!("{kind}-1"));
                r.active.remove(kind);
            }
        });
    }

    #[test]
    fn put_job_replaces_a_colliding_id_in_place() {
        // Every job id is `<stem>-<int(time.time())>`, so two requests in one
        // second — a double click — register the SAME id and the same log file.
        // python's JOBS is a dict: `JOBS[job_id] = {…}` replaces the entry where
        // it sits, and every later update (finish_failed, the worker's status
        // write) finds that one. The Rust ledger is a Vec, so registration goes
        // through put_job instead of push: pushing leaves a stale entry under the
        // id, and the next update mutates the entry nobody is watching.
        let other = "strata-1".to_string();
        let clash = "paiton-1".to_string();
        with_registry(|r| {
            r.jobs.push((
                other.clone(),
                Job {
                    kind: "strata".to_string(),
                    ..Default::default()
                },
            ));
            put_job(
                r,
                clash.clone(),
                Job {
                    kind: "paiton".to_string(),
                    status: "running".to_string(),
                    model: Some(Value::Object(
                        serde_json::from_str(r#"{"a": 1}"#).unwrap(),
                    )),
                    ..Default::default()
                },
            );
            // The registry is process-global in unit tests, so measure the
            // colliding entry against its neighbours instead of the whole table.
            let before = r.jobs.iter().position(|(id, _)| id == &clash).unwrap();
            put_job(
                r,
                clash.clone(),
                Job {
                    kind: "paiton".to_string(),
                    status: "failed".to_string(),
                    model: Some(Value::String("qwen38".to_string())),
                    detail: Some("sequence item 5: expected str instance, list found".to_string()),
                    ..Default::default()
                },
            );
            assert_eq!(
                r.jobs.iter().filter(|(id, _)| id == &clash).count(),
                1,
                "one entry per id"
            );
            assert_eq!(
                r.jobs.iter().position(|(id, _)| id == &clash),
                Some(before),
                "the replacement keeps the id's dict position"
            );
            let job = &r.jobs.iter().find(|(id, _)| id == &clash).unwrap().1;
            assert_eq!(job.status, "failed");
            assert_eq!(job.model, Some(Value::String("qwen38".to_string())));
            assert_eq!(
                job.detail.as_deref(),
                Some("sequence item 5: expected str instance, list found")
            );
        });
    }

    #[test]
    fn paiton_install_argv_pins_the_card_options() {
        let argv = |a: &[Arg]| arg_strings(a).unwrap();
        let bare = argv(&paiton_install_argv(
            Arg::S("qwen38".to_string()),
            String::new(),
            None,
            String::new(),
        ));
        assert_eq!(&bare[0..2], &["bash".to_string(), script("install_paiton.sh")]);
        assert_eq!(&bare[2..], &[("qwen38".to_string()), String::new()]);
        // port/context go through str(x or ''), so a JSON number/bool arrives as
        // text and never as a join error.
        let full = argv(&paiton_install_argv(
            Arg::S("qwen38".to_string()),
            py_text(&serde_json::json!(8080)),
            Some(&serde_json::json!("fp8")),
            py_text(&serde_json::json!(true)),
        ));
        assert_eq!(
            &full[2..],
            [
                "qwen38".to_string(),
                "8080".to_string(),
                "--kv-cache".to_string(),
                "fp8".to_string(),
                "--context".to_string(),
                "True".to_string(),
            ]
        );
        // An empty context string means the flag is absent, not empty-valued.
        let no_ctx = paiton_install_argv(
            Arg::S("qwen38".to_string()),
            "8080".to_string(),
            None,
            String::new(),
        );
        assert!(!argv(&no_ctx).iter().any(|a| a == "--context"), "{no_ctx:?}");

        // model/kv_cache are the body value itself, so a non-string keeps its
        // argv position and python's `' '.join(cmd)` names that index.
        let bad_kv = paiton_install_argv(
            Arg::S("qwen38".to_string()),
            String::new(),
            Some(&serde_json::json!([1])),
            String::new(),
        );
        assert_eq!(
            arg_strings(&bad_kv).unwrap_err(),
            "sequence item 5: expected str instance, list found"
        );
        let bad_model = paiton_install_argv(
            arg_bad(&serde_json::json!({"a": 1})),
            String::new(),
            Some(&serde_json::json!([1])),
            String::new(),
        );
        assert_eq!(
            arg_strings(&bad_model).unwrap_err(),
            "sequence item 2: expected str instance, dict found",
            "join is left to right: the model wins"
        );
        // ... but port/context go through str(), and str() of a container is
        // python's repr, not JSON: a dict arrives single-quoted with ', '.
        assert_eq!(str_or_empty(Some(&serde_json::json!({"a": 1}))), "{'a': 1}");
        assert_eq!(str_or_empty(Some(&serde_json::json!([1, "x"]))), "[1, 'x']");
        assert_eq!(str_or_empty(Some(&serde_json::json!({}))), "", "empty is falsy");
        assert_eq!(str_or_empty(Some(&serde_json::json!(false))), "");
    }

    #[test]
    fn paiton_install_and_strata_tag_fail_where_python_hits_join() {
        let _serial = ACTIVE_GUARD_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        // Registered first, then 'failed': the API still answers with a job id,
        // the log keeps only the header line, and the entry keeps the raw value.
        let (job_id, log_file) =
            start_paiton_install_job(&params(r#"{"model": {"a": 1}}"#)).unwrap();
        let seen = with_registry(|r| {
            r.jobs
                .iter()
                .find(|(id, _)| id == &job_id)
                .map(|(_, j)| {
                    (j.status.clone(), j.kind.clone(), j.model.clone(), j.detail.clone())
                })
        });
        assert_eq!(
            seen,
            Some((
                "failed".to_string(),
                "paiton".to_string(),
                Some(serde_json::json!({"a": 1})),
                Some("sequence item 2: expected str instance, dict found".to_string()),
            )),
            "python stores params.get('model') in the entry, dict and all"
        );
        let text = std::fs::read_to_string(&log_file).unwrap_or_default();
        assert!(text.starts_with("=== install started "), "{text:?}");
        assert!(!text.contains("$ "), "join raised before the command line: {text:?}");

        let (job_id, _) =
            start_paiton_install_job(&params(r#"{"model": "qwen38", "kv_cache": [1]}"#)).unwrap();
        let seen = with_registry(|r| {
            r.jobs
                .iter()
                .find(|(id, _)| id == &job_id)
                .map(|(_, j)| (j.status.clone(), j.detail.clone()))
        });
        assert_eq!(
            seen,
            Some((
                "failed".to_string(),
                Some("sequence item 5: expected str instance, list found".to_string())
            ))
        );

        // strata's tag is raw too, and its entry has no model key at all.
        let (job_id, _) = start_strata_install_job(&params(r#"{"tag": 5}"#)).unwrap();
        let seen = with_registry(|r| {
            r.jobs
                .iter()
                .find(|(id, _)| id == &job_id)
                .map(|(_, j)| (j.status.clone(), j.kind.clone(), j.model.clone(), j.detail.clone()))
        });
        assert_eq!(
            seen,
            Some((
                "failed".to_string(),
                "strata".to_string(),
                None,
                Some("sequence item 2: expected str instance, int found".to_string())
            ))
        );
    }

    #[test]
    fn merged_ledgers_keep_the_backend_order_and_the_shell_copy() {
        let remote = params(
            r#"[{"id":"install-download-a","kind":"download","status":"running"},
                {"id":"install-vllm-1","kind":"vllm","status":"done","exit_code":0}]"#,
        );
        let local = params(
            r#"[{"id":"install-vllm-1","kind":"vllm","status":"failed","exit_code":1},
                {"id":"update-comfyui-2","kind":"comfyui","status":"running"}]"#,
        );
        let merged = merge_job_lists(remote.as_array().unwrap(), local.as_array().unwrap());
        // Backend order first; the shared id keeps the SHELL's copy; the
        // shell-only job is appended.
        assert_eq!(
            merged.iter().map(|j| j["id"].as_str().unwrap()).collect::<Vec<_>>(),
            vec!["install-download-a", "install-vllm-1", "update-comfyui-2"]
        );
        assert_eq!(merged[1]["status"], "failed");
        assert_eq!(merged[1]["exit_code"], 1);
        // An unreachable backend is just the shell's ledger.
        assert_eq!(
            merge_job_lists(&[], local.as_array().unwrap()).len(),
            2
        );
    }

    #[test]
    fn job_kind_validate_like_safe_token() {
        assert_eq!(job_kind(&Value::String("vllm".into())).unwrap(), "vllm");
        assert_eq!(job_kind(&Value::String("  comfyui ".into())).unwrap(), "comfyui");
        assert_eq!(job_kind(&Value::Null).unwrap(), "");
        assert_eq!(job_kind(&Value::String("llamacpp-model".into())).unwrap(), "llamacpp-model");
        assert_eq!(job_kind(&Value::String("a.b_c-d".into())).unwrap(), "a.b_c-d");
        // 64 chars is the ceiling ({0,63} after the first).
        let long = "a".repeat(64);
        assert_eq!(job_kind(&Value::String(long.clone())).unwrap(), long);
        assert_eq!(
            job_kind(&Value::String("a".repeat(65))).unwrap_err(),
            "invalid kind: only letters, digits and . _ -"
        );
        for bad in ["../x", "a/b", "..", ".hidden", "-lead", "with space", "kïnd"] {
            assert!(job_kind(&Value::String(bad.into())).is_err(), "{bad}");
        }
    }

    #[test]
    fn vllm_argv_matches_install_vllm_defaults() {
        let c = build_install_cmd("vllm", &params("{}")).unwrap();
        assert_eq!(
            c,
            vec![
                "bash".to_string(),
                scripts("install_vllm.sh"),
                crate::inst_probe::expanduser("~/vllm-venv"),
                "nightly".to_string(),
                "false".to_string(),
                "false".to_string()
            ]
        );
    }

    #[test]
    fn vllm_argv_passes_venv_channel_and_flags() {
        let c = build_install_cmd(
            "vllm",
            &params(r#"{"venv":"~/custom-venv","channel":"stable","paiton":true,"qwentools":false}"#),
        )
        .unwrap();
        assert_eq!(
            c,
            vec![
                "bash".to_string(),
                scripts("install_vllm.sh"),
                crate::inst_probe::expanduser("~/custom-venv"),
                "stable".to_string(),
                "true".to_string(),
                "false".to_string()
            ]
        );
    }

    #[test]
    fn dir_and_venv_kinds_use_their_own_defaults() {
        let cases: [(&str, &str); 10] = [
            ("comfyui", "~/ComfyUI-plain"),
            ("guidellm", "~/guidellm-venv"),
            ("intel", "~/.eval-venv"),
            ("qwen", "~/vllm-venv"),
            ("aider", "~/aider-venv"),
            ("unsloth", "~/unsloth"),
            ("llamafactory", "~/llama-factory"),
            ("llamacpp", "~/llama.cpp"),
            ("ollama", "~/ollama"),
            // A media-table slug (installer.MEDIA_BACKENDS) reaches the same
            // dispatch; its dir default comes from the generated table.
            ("invokeai", "~/invokeai"),
        ];
        for (kind, default) in cases {
            let c = build_install_cmd(kind, &params("{}")).unwrap();
            assert_eq!(c[0], "bash");
            let script_name = match kind {
                "intel" => "install_intel_venv.sh".to_string(),
                // installer.py 3444: the qwen card installs the Qwen tool-call
                // patch script, not a script named after the kind.
                "qwen" => "install_qwen_tools.sh".to_string(),
                other => format!("install_{other}.sh"),
            };
            assert_eq!(c[1], scripts(&script_name), "{kind}");
            assert_eq!(c[2], crate::inst_probe::expanduser(default), "{kind}");
            assert_eq!(c.len(), 3, "{kind}");
        }
        // A body dir wins over the table default.
        let c = build_install_cmd("invokeai", &params(r#"{"dir":"~/my-media"}"#)).unwrap();
        assert_eq!(c[1], scripts("install_invokeai.sh"));
        assert_eq!(c[2], crate::inst_probe::expanduser("~/my-media"));
    }

    #[test]
    fn fixed_script_kinds() {
        for kind in ["hermes", "lmstudio", "codex", "opencode", "openclaw", "openhands", "searxng", "docker", "strata"] {
            let c = build_install_cmd(kind, &params("{}")).unwrap();
            assert_eq!(c, vec!["bash".to_string(), scripts(&format!("install_{kind}.sh"))], "{kind}");
        }
    }

    #[test]
    fn openviking_argv_chains_the_vlm_args() {
        let c = build_install_cmd("openviking", &params(r#"{"profile":" strata "}"#)).unwrap();
        assert_eq!(
            c,
            vec!["bash".to_string(), scripts("install_openviking.sh"), "strata".to_string()]
        );
        let c = build_install_cmd(
            "openviking",
            &params(r#"{"profile":"","vlm_api_base":"http://127.0.0.1:8000/v1","vlm_model":"qwen","vlm_api_key":"k"}"#),
        )
        .unwrap();
        assert_eq!(
            c,
            vec![
                "bash".to_string(),
                scripts("install_openviking.sh"),
                "".to_string(),
                "http://127.0.0.1:8000/v1".to_string(),
                "qwen".to_string(),
                "k".to_string()
            ]
        );
        // A missing model leaves a hole in the chain (installer.py appends the
        // key under the same `if vlm_api_base`, with no placeholder for $3).
        let c = build_install_cmd("openviking", &params(r#"{"vlm_api_base":"http://x/v1","vlm_api_key":"k"}"#)).unwrap();
        assert_eq!(c, vec!["bash".to_string(), scripts("install_openviking.sh"), "".to_string(), "http://x/v1".to_string(), "k".to_string()]);
        // No endpoint: neither model nor key travel.
        let c = build_install_cmd("openviking", &params(r#"{"vlm_model":"qwen"}"#)).unwrap();
        assert_eq!(c.len(), 3);
    }

    #[test]
    fn vcc_argv_passes_the_profile_through() {
        let c = build_install_cmd("vcc", &params(r#"{"profile":"default"}"#)).unwrap();
        assert_eq!(c, vec!["bash".to_string(), scripts("install_vcc.sh"), "default".to_string()]);
        let c = build_install_cmd("vcc", &params("{}")).unwrap();
        assert_eq!(c[2], "");
    }

    #[test]
    fn unknown_and_media_only_kinds() {
        assert!(build_install_cmd("nope", &params("{}")).is_none());
        assert!(build_install_cmd("", &params("{}")).is_none());
        // The media table's slugs are the only extras the dispatch accepts.
        for (slug, _) in MEDIA_BACKENDS.iter() {
            assert!(build_install_cmd(slug, &params("{}")).is_some(), "{slug}");
        }
    }

    // --- Q.8: the uninstall table (installer.py 4893-4953) ------------------

    #[test]
    fn uninstall_argv_defaults_match_python() {
        for kind in [
            "hermes", "lmstudio", "strata", "codex", "opencode", "openclaw", "openhands", "searxng",
        ] {
            // 'searxng' reaches the table only through this test: the route
            // allow-list stops it with a 400 first.
            let c = build_uninstall_cmd(kind, &params("{}")).unwrap();
            assert_eq!(
                c,
                vec!["bash".to_string(), scripts(&format!("uninstall_{kind}.sh"))],
                "{kind}"
            );
        }
        // comfyui is not in this list: its uninstall passes remove_checkout as a
        // fourth argument (checked in uninstall_carries_the_removal_flags).
        let dirs: [(&str, &str); 8] = [
            ("guidellm", "~/guidellm-venv"),
            ("intel", "~/.eval-venv"),
            ("qwen", "~/vllm-venv"),
            ("aider", "~/aider-venv"),
            ("unsloth", "~/unsloth"),
            ("llamafactory", "~/llama-factory"),
            ("llamacpp", "~/llama.cpp"),
            ("ollama", "~/ollama"),
        ];
        for (kind, default) in dirs {
            let c = build_uninstall_cmd(kind, &params("{}")).unwrap();
            // The qwen card's script keeps its '_tools' suffix on the way out,
            // and intel's uninstall is uninstall_intel.sh while install runs
            // install_intel_venv.sh — the two tables are NOT the same names.
            let want = match kind {
                "qwen" => "uninstall_qwen_tools.sh".to_string(),
                other => format!("uninstall_{other}.sh"),
            };
            assert_eq!(c[0], "bash", "{kind}");
            assert_eq!(c[1], scripts(&want), "{kind}");
            assert_eq!(c[2], crate::inst_probe::expanduser(default), "{kind}");
            assert_eq!(c.len(), 3, "{kind}");
        }
        let c = build_uninstall_cmd("ollama", &params(r#"{"dir":"~/my-ollama"}"#)).unwrap();
        assert_eq!(c[2], crate::inst_probe::expanduser("~/my-ollama"));
    }

    #[test]
    fn uninstall_carries_the_removal_flags_and_profiles() {
        let c = build_uninstall_cmd("vllm", &params(r#"{"venv":"~/x-venv","remove_venv":true}"#)).unwrap();
        assert_eq!(
            c,
            vec![
                "bash".to_string(),
                scripts("uninstall_vllm.sh"),
                crate::inst_probe::expanduser("~/x-venv"),
                "true".to_string()
            ]
        );
        // python truthiness, not JSON truthiness: the STRING '0' is true, an
        // empty string is not.
        assert_eq!(build_uninstall_cmd("vllm", &params(r#"{"remove_venv":"0"}"#)).unwrap()[3], "true");
        assert_eq!(build_uninstall_cmd("vllm", &params(r#"{"remove_venv":""}"#)).unwrap()[3], "false");
        assert_eq!(build_uninstall_cmd("vllm", &params("{}")).unwrap()[3], "false");
        let c = build_uninstall_cmd("comfyui", &params("{}")).unwrap();
        assert_eq!(
            c,
            vec![
                "bash".to_string(),
                scripts("uninstall_comfyui.sh"),
                crate::inst_probe::expanduser("~/ComfyUI-plain"),
                "false".to_string()
            ]
        );
        assert_eq!(
            build_uninstall_cmd("comfyui", &params(r#"{"remove_checkout":1}"#)).unwrap()[3],
            "true"
        );
        let c = build_uninstall_cmd(
            "openviking",
            &params(r#"{"profile":" strata ","remove_workspace":true}"#),
        )
        .unwrap();
        assert_eq!(
            c,
            vec![
                "bash".to_string(),
                scripts("uninstall_openviking.sh"),
                "strata".to_string(),
                "true".to_string()
            ]
        );
        let c = build_uninstall_cmd("openviking", &params("{}")).unwrap();
        assert_eq!(c[2], "");
        assert_eq!(c[3], "false");
        let c = build_uninstall_cmd("vcc", &params(r#"{"profile":null}"#)).unwrap();
        assert_eq!(c[2], "");
        let c = build_uninstall_cmd("vcc", &params(r#"{"profile":"alpha"}"#)).unwrap();
        assert_eq!(c[2], "alpha");
    }

    #[test]
    fn uninstall_media_backends_share_one_script() {
        // installer.py 4949: `uninstall_media.sh <kind> <dir>`, one script for
        // every slug — copying the install table's install_<slug>.sh shape here
        // would exec a file that does not exist.
        for (slug, dir) in MEDIA_BACKENDS.iter() {
            let c = build_uninstall_cmd(slug, &params("{}")).unwrap();
            assert_eq!(
                c,
                vec![
                    "bash".to_string(),
                    scripts("uninstall_media.sh"),
                    slug.to_string(),
                    crate::inst_probe::expanduser(dir)
                ],
                "{slug}"
            );
        }
        let c = build_uninstall_cmd("invokeai", &params(r#"{"dir":"~/elsewhere"}"#)).unwrap();
        assert_eq!(c[3], crate::inst_probe::expanduser("~/elsewhere"));
        assert!(build_uninstall_cmd("nope", &params("{}")).is_none());
        // hermes-desktop installs through the CLI but has no uninstall entry.
        assert!(build_uninstall_cmd("hermes-desktop", &params("{}")).is_none());
    }

    #[test]
    fn uninstall_clash_wording_drops_the_operation_word() {
        let (_id, path) = start_job_with_cmd("parityunsleep", vec!["sleep".into(), "20".into()]);
        let again = start_uninstall_job(&Value::String("parityunsleep".into()), &params("{}"));
        let m = again.unwrap_err();
        // The registry is shared with install/update, so an install in flight
        // blocks the uninstall — but python words it without the operation
        // ('{kind} job already running', installer.py 4861 vs 3503).
        assert!(
            m.starts_with("parityunsleep job already running (job install-parityunsleep-"),
            "{m}"
        );
        cancel_running_for_kind("parityunsleep");
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn hermes_desktop_needs_the_cli() {
        let c = build_install_cmd("hermes-desktop", &params("{}"));
        match crate::inst_probe::hermes_bin() {
            Some(b) => assert_eq!(c.unwrap(), vec![b, "desktop".to_string(), "--build-only".to_string()]),
            None => assert!(c.is_none()),
        }
    }

    #[test]
    fn start_refuses_a_second_job_of_the_same_kind() {
        let (_id, path) = start_job_with_cmd("paritysleep", vec!["sleep".into(), "20".into()]);
        let again = start_install_like_job(
            &Value::String("paritysleep".into()),
            &params("{}"),
            "install",
        );
        // 'paritysleep' is not an installable kind, so the clash message comes
        // first — that is the point: the guard runs before the command build.
        let m = again.unwrap_err();
        assert!(m.starts_with("paritysleep install already running (job install-paritysleep-"), "{m}");
        cancel_running_for_kind("paritysleep");
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn worker_logs_header_then_cancel_writes_the_tail() {
        let (id, path) = start_job_with_cmd("paritysleep2", vec!["sleep".into(), "30".into()]);
        assert!(id.starts_with("install-paritysleep2-"), "{id}");
        // The pid tell lands within a moment of the spawn.
        let mut pid = None;
        for _ in 0..100 {
            pid = with_registry(|r| {
                find_job_mut(r, &id).and_then(|j| j.proc_pid)
            });
            if pid.is_some() {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(20));
        }
        assert!(pid.is_some(), "job process never reported a pid");
        assert_eq!(cancel_job(&id), None);
        // kill_tree SIGTERMs the group; the worker then marks it cancelled.
        let mut status = String::new();
        for _ in 0..100 {
            status = with_registry(|r| {
                find_job_mut(r, &id).map(|j| j.status.clone()).unwrap_or_default()
            });
            if status != "running" {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(20));
        }
        assert_eq!(status, "cancelled");
        let text = std::fs::read_to_string(&path).unwrap();
        assert!(text.starts_with("=== install started "), "{text}");
        assert!(text.contains("$ sleep 30\n\n"), "{text}");
        assert!(text.contains("=== cancelled by user "), "{text}");
        let j = with_registry(|r| find_job_mut(r, &id).cloned()).unwrap();
        assert_eq!(j.exit_code, Some(-15)); // SIGTERM: Python's returncode -N
        assert!(j.finished_at.as_deref().unwrap().contains('T'));
        assert!(j.proc_pid.is_none());
        assert_eq!(cancel_job(&id), Some("job is not running".to_string()));
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn cancel_paths_report_the_way_python_does() {
        assert_eq!(cancel_job("no-such-job"), Some("unknown job: no-such-job".to_string()));
        assert_eq!(
            cancel_running_for_kind("nothingrunning"),
            Some("no running nothingrunning job to cancel".to_string())
        );
        // A job whose child already exited: cancel pops cancel_requested and
        // says so, and the worker's own 'done' wins.
        let (id, path) = start_job_with_cmd("parityshort", vec!["true".into()]);
        std::thread::sleep(std::time::Duration::from_millis(300));
        assert_eq!(
            with_registry(|r| find_job_mut(r, &id).map(|j| j.status.clone())).unwrap(),
            "done"
        );
        assert_eq!(cancel_job(&id), Some("job is not running".to_string()));
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn sub_kind_cancel_matches_the_parent_kind() {
        let (id, path) = start_job_with_cmd("paritysub-model", vec!["sleep".into(), "30".into()]);
        // The pid tell has to land first — Python's cancel reads the same
        // proc_pid and answers 'job process has not started yet' if it is None.
        for _ in 0..100 {
            if with_registry(|r| find_job_mut(r, &id).and_then(|j| j.proc_pid).is_some()) {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(20));
        }
        assert_eq!(cancel_running_for_kind("paritysub"), None);
        let j = with_registry(|r| find_job_mut(r, &id).cloned()).unwrap();
        assert!(j.cancel_requested || j.status == "cancelled", "{:?}", j.status);
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn jobs_array_carries_only_the_keys_a_job_has() {
        let (id, path) = start_job_with_cmd("paritylist", vec!["sleep".into(), "30".into()]);
        let list = jobs_array();
        let mine = list.iter().find(|v| v["id"] == id.as_str()).unwrap().clone();
        assert_eq!(mine["kind"], "paritylist");
        assert_eq!(mine["status"], "running");
        let ts = &id["install-paritylist-".len()..];
        assert!(mine["log_file"].as_str().unwrap().ends_with(&format!("install_paritylist_{ts}.log")));
        assert!(mine["started_at"].as_str().unwrap().contains('T'));
        assert!(!flask_json_body(&mine).contains("exit_code"));
        cancel_running_for_kind("paritylist");
        let _ = std::fs::remove_file(path);
    }


    /// The registry is process-global and tests share it, so a test reads back
    /// its own entry by id rather than by position.
    fn r_jobs_snapshot() -> Vec<(String, Job)> {
        with_registry(|r| r.jobs.clone())
    }


    #[test]
    fn gguf_quant_tag_matches_python() {
        // installer.py: re.search(r'[-_]((?:iq|q)\d+[a-z0-9]*(?:_[a-z0-9]+)*)',
        // file.lower()).group(1).upper(), '' when nothing matches.
        assert_eq!(gguf_quant_tag("llama-3.1-8b-instruct-q4_k_m.gguf"), "Q4_K_M");
        assert_eq!(gguf_quant_tag("qwen2.5-coder-7b-iq4_xs.gguf"), "IQ4_XS");
        assert_eq!(gguf_quant_tag("gemma-2-2b-it-Q8_0.gguf"), "Q8_0");
        assert_eq!(gguf_quant_tag("x-iq2_q5_k.gguf"), "IQ2_Q5_K");
        assert_eq!(gguf_quant_tag("model-q4"), "Q4");
        assert_eq!(gguf_quant_tag("no-quant-here.gguf"), ""); // 'q' without digits
        assert_eq!(gguf_quant_tag("model-q_5.gguf"), ""); // '_' after q ends \d+
        assert_eq!(gguf_quant_tag("underscore_only_.gguf"), "");
    }

    #[test]
    fn model_pull_rejects_unknown_slug_like_python() {
        // 'unknown model slug {model!r}' — python's repr of whatever was sent.
        assert_eq!(
            start_model_job("lmstudio", &serde_json::json!({"model": "not-in-the-catalog"})).unwrap_err(),
            "unknown model slug 'not-in-the-catalog'"
        );
        assert_eq!(
            start_model_job("ollama", &serde_json::json!({"other": 1})).unwrap_err(),
            "unknown model slug None"
        );
        // python's f-string quotes the RAW body value; only the lookup trims.
        assert_eq!(
            start_model_job("lmstudio", &serde_json::json!({"model": "  nope  "})).unwrap_err(),
            "unknown model slug '  nope  '"
        );
        // The curated tables are shared by kind: a vLLM-only slug is not in the
        // GGUF catalog.
        assert!(start_model_job("ollama", &serde_json::json!({"model": VLLM_MODELS[0].slug})).is_err());
    }

    #[test]
    fn model_pull_refuses_a_second_download_of_the_same_kind() {
        let _serial = ACTIVE_GUARD_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        // The clash check runs before the slug lookup, so a live job answers
        // even for a slug that does not exist.
        with_registry(|r| {
            r.jobs.push((
                "vllm-model-1".into(),
                Job {
                    kind: "vllm-model".into(),
                    status: "running".into(),
                    log_file: "/dev/null".into(),
                    started_at: "2027-01-01T00:00:00".into(),
                    model: Some("Existing Pull".into()),
                    ..Default::default()
                },
            ));
            r.active.insert("vllm-model".into(), "vllm-model-1".into());
        });
        assert_eq!(
            start_model_job("vllm", &serde_json::json!({"model": "not-in-the-catalog"})).unwrap_err(),
            "vllm model download already running (job vllm-model-1)"
        );
        // A model job is listed with its display name, install jobs are not.
        let listed = r_jobs_snapshot()
            .into_iter()
            .find(|(id, _)| id == "vllm-model-1")
            .map(|(id, j)| job_json(&id, &j))
            .expect("the inserted job is listed");
        assert_eq!(listed["kind"], "vllm-model");
        assert_eq!(listed["model"], "Existing Pull");
        assert_eq!(
            job_json("x", &Job {
                kind: "install-ollama".into(),
                status: "done".into(),
                log_file: "/dev/null".into(),
                started_at: "2027-01-01T00:00:00".into(),
                ..Default::default()
            })
            .get("model"),
            None
        );
    }

    #[test]
    fn llamacpp_pull_bounds_a_request_dest() {
        let slug = LMSTUDIO_MODELS[0].slug;
        // well-formed but not a root GGUF scans: the containment bound.
        let e = start_model_job("llamacpp", &serde_json::json!({"model": slug, "dest": "/tmp/definitely-not-a-gguf-root"}))
            .unwrap_err();
        assert!(
            e.starts_with("download destination must be a scanned model location ("),
            "{e}"
        );
        // spaces/metacharacters are refused earlier, with python's own message.
        assert_eq!(
            start_model_job("llamacpp", &serde_json::json!({"model": slug, "dest": "~/models gguf"})).unwrap_err(),
            "invalid download destination (no spaces or shell metacharacters)"
        );
    }

    #[test]
    fn body_value_matches_get_json_silent_or_empty() {
        assert_eq!(body_value(b"not json"), Value::Object(Map::new()));
        assert_eq!(body_value(b""), Value::Object(Map::new()));
        assert_eq!(body_value(b"[1,2]"), params("[1,2]"));
    }
}
