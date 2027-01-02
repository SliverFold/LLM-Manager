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
    model: Option<String>,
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
        m.insert("model".into(), Value::String(md.clone()));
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
fn iso_now() -> String {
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

/// `params.get(key)` truthiness — '', 0, null, absent and [] are all false.
fn truthy(params: &Value, key: &str) -> bool {
    match params.get(key) {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Number(n)) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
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
    regen::scripts_dir()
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
// the worker (installer.py 3230-3276)
// ---------------------------------------------------------------------------

fn worker(job_id: String, log_file: PathBuf, cmd: Vec<String>) {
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
fn start_install_like_job(
    kind_raw: &Value,
    params: &Value,
    operation: &str,
) -> Result<(String, String), String> {
    let kind = job_kind(kind_raw)?;
    let (job_id, log_path, log_file) = with_registry(|r| {
        if let Some(active) = r.active.get(&kind).cloned() {
            let running = r
                .jobs
                .iter()
                .any(|(jid, j)| *jid == active && j.status == "running");
            if running {
                return Err(format!("{kind} {operation} already running (job {active})"));
            }
        }
        let ts = now_wall().0;
        let job_id = format!("{operation}-{kind}-{ts}");
        let log_path = log_dir().join(format!("{operation}_{kind}_{ts}.log"));
        let log_file = log_path.to_string_lossy().into_owned();
        r.jobs.push((
            job_id.clone(),
            Job {
                kind: kind.clone(),
                status: "running".to_string(),
                log_file: log_file.clone(),
                started_at: iso_now(),
                ..Default::default()
            },
        ));
        r.active.insert(kind.clone(), job_id.clone());
        Ok((job_id, log_path, log_file))
    })?;
    // LOG_DIR.mkdir(exist_ok=True) — the worker opens the file itself.
    let _ = std::fs::create_dir_all(log_dir());
    let cmd = match build_install_cmd(&kind, params) {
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
        r.jobs.push((
            job_id.clone(),
            Job {
                kind: kind.to_string(),
                status: "running".to_string(),
                log_file,
                started_at: iso_now(),
                ..Default::default()
            },
        ));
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
        r.jobs.push((
            job_id.clone(),
            Job {
                kind: job_kind.clone(),
                status: "running".to_string(),
                log_file: log_file.clone(),
                started_at: iso_now(),
                model: Some(entry.name.to_string()),
                ..Default::default()
            },
        ));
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

    fn params(j: &str) -> Value {
        serde_json::from_str(j).unwrap()
    }

    fn scripts(name: &str) -> String {
        scripts_dir().join(name).to_string_lossy().into_owned()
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
