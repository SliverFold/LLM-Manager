//! Phase G.3a: the installer-status sweep answered by the shell.
//!
//! installer.py's get_installer_status = 31 detection probes + the merged
//! snapshot. The probes are READ-ONLY host observation (subprocess version
//! calls, path existence, config reads, docker CLI) — no writer, no state the
//! launcher also owns — so the shell answers them directly and the per-card
//! POST endpoints (install/update/start/stop) stay on the backend until G.3b
//! moves them with the job engine.
//!
//! Shape of the answer: 31 probe keys + the openviking/vcc 'profiles' lists
//! + vcc['service_profiles']. NO 'jobs' key yet (the job ledger's state is
//! owned by jobs.py — that join arrives with G.3b's route flip), no cache
//! (the sweep re-runs per call; the Python 20s stale-while-revalidate cache
//! belongs to the jobs-backed route, where a spawn storm is user-facing).
//!
//! Windows: the installer's IS_WINDOWS branches are ported behind cfg!
//! guards where the code is portable (path/CLI shapes only), and the Linux
//! behaviour is what this machine's parity tests pin. The Windows-only
//! version-stamp readers (win_paths) stay on the backend until the Windows
//! parity pass — the probe reports the same "not detected" shape the Python
//! Windows arm would when its sources are absent.

use regex::Regex;
use serde_json::{json, Map, Value};
use std::collections::{HashMap, VecDeque};
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};

use crate::media_backends_gen::MEDIA_BACKENDS;

// ---------------------------------------------------------------------------
// small platform helpers (installer.py _run / pc.* / traincenter.security)
// ---------------------------------------------------------------------------

pub(crate) fn home() -> PathBuf {
    #[cfg(windows)]
    {
        std::env::var_os("USERPROFILE")
            .map(PathBuf::from)
            .unwrap_or_default()
    }
    #[cfg(not(windows))]
    {
        std::env::var_os("HOME").map(PathBuf::from).unwrap_or_default()
    }
}

/// os.path.expanduser: '~' or '~/rest'.
pub(crate) fn expanduser(p: &str) -> String {
    if p == "~" {
        return home().to_string_lossy().into_owned();
    }
    if let Some(rest) = p.strip_prefix("~/") {
        return home().join(rest).to_string_lossy().into_owned();
    }
    p.to_string()
}

/// installer.py `_run`: (rc, combined stdout+stderr), sharing searxng.rs's
/// proven timeout discipline: a timeout kills the child and reports
/// (124, 'timeout'); a spawn failure reports (1, str(exception)) — the
/// installer probes only call this behind a which() guard or on interpreters
/// they already stat'd, so that shape never reaches a detail string on real
/// boxes.
pub(crate) fn run_cmd(argv: &[&str], timeout_s: u64) -> (i32, String) {
    run_cmd_env(argv, timeout_s, &[])
}

pub(crate) fn run_cmd_env(
    argv: &[&str],
    timeout_s: u64,
    extra_env: &[(&str, String)],
) -> (i32, String) {
    use std::io::Read;
    use std::process::Stdio;
    let Some((head, rest)) = argv.split_first() else {
        return (1, "empty command".into());
    };
    let mut cmd = std::process::Command::new(head);
    cmd.args(rest)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    for (k, v) in extra_env {
        cmd.env(k, v);
    }
    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => return (1, e.to_string()),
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
    let mut timed_out = false;
    let mut status: Option<std::process::ExitStatus> = None;
    loop {
        match child.try_wait() {
            Ok(Some(s)) => {
                status = Some(s);
                break;
            }
            Ok(None) => {
                if std::time::Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    timed_out = true;
                    break;
                }
                std::thread::sleep(std::time::Duration::from_millis(20));
            }
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                timed_out = true;
                break;
            }
        }
    }
    let out = out_h.map(|h| h.join().unwrap_or_default()).unwrap_or_default();
    let err = err_h.map(|h| h.join().unwrap_or_default()).unwrap_or_default();
    if timed_out {
        return (124, "timeout".to_string());
    }
    let txt = format!(
        "{}{}",
        String::from_utf8_lossy(&out),
        String::from_utf8_lossy(&err)
    );
    (child_status_code(&status), txt)
}

pub(crate) fn child_status_code(s: &Option<std::process::ExitStatus>) -> i32 {
    match s.as_ref().and_then(|x| x.code()) {
        Some(c) => c,
        None => -1,
    }
}

/// shutil.which equivalent (same shape as searxng::which).
pub(crate) fn which(cmd: &str) -> Option<PathBuf> {
    let path = std::env::var_os("PATH")?;
    for dir in std::env::split_paths(&path) {
        let mut cand = dir.join(cmd);
        if !cand.is_file() {
            #[cfg(windows)]
            {
                cand = PathBuf::from(format!("{}.exe", cand.display()));
                if !cand.is_file() {
                    continue;
                }
            }
            #[cfg(not(windows))]
            continue;
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            if let Ok(md) = cand.metadata() {
                if md.permissions().mode() & 0o111 == 0 {
                    continue;
                }
            }
        }
        return Some(cand);
    }
    None
}

pub(crate) fn re(pat: &str) -> Regex {
    Regex::new(pat).expect("static regex compiles")
}

// ---------------------------------------------------------------------------
// time formatting (Python datetime.fromtimestamp(...).astimezone() .isoformat
// (timespec='seconds')) — local wall clock with a ±HH:MM offset.
// ---------------------------------------------------------------------------

pub(crate) fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let y = y - if m <= 2 { 1 } else { 0 };
    let era = (if y >= 0 { y } else { y - 399 }) / 400;
    let yoe = y - era * 400;
    let mp = (m + 9) % 12;
    let doy = (153 * mp + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146097 + doe - 719468
}

pub(crate) fn civil_from_days(z: i64) -> (i64, i64, i64) {
    let z = z + 719468;
    let era = (if z >= 0 { z } else { z - 146096 }) / 146097;
    let doe = (z - era * 146097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    (if m <= 2 { y + 1 } else { y }, m as i64, d as i64)
}

/// Local UTC offset (seconds) at the given epoch, via the platform's
/// localtime. On unix this is localtime_r; the Windows build (cross-check
/// clean, exercised in the parity pass) uses the same shape through
/// localtime_s — the tz rules are the host's either way.
pub(crate) fn local_offset_secs(epoch: i64) -> i64 {
    #[cfg(unix)]
    {
        unsafe {
            let tm = libc::localtime_r(&epoch, &mut std::mem::zeroed::<libc::tm>());
            if tm.is_null() {
                return 0;
            }
            let tm = *tm;
            let (y, m, d) = ((tm.tm_year + 1900) as i64, (tm.tm_mon + 1) as i64, tm.tm_mday as i64);
            let secs_of_day = (tm.tm_hour * 3600 + tm.tm_min * 60 + tm.tm_sec) as i64;
            (days_from_civil(y, m, d) * 86400 + secs_of_day) - epoch
        }
    }
    #[cfg(windows)]
    {
        // MinGW-w64 provides localtime_s; tm holds the broken-down local time.
        unsafe {
            let mut tm = std::mem::zeroed::<libc::tm>();
            if libc::localtime_s(&mut tm, &epoch) != 0 {
                return 0;
            }
            let (y, m, d) = ((tm.tm_year + 1900) as i64, (tm.tm_mon + 1) as i64, tm.tm_mday as i64);
            let secs_of_day = (tm.tm_hour * 3600 + tm.tm_min * 60 + tm.tm_sec) as i64;
            (days_from_civil(y, m, d) * 86400 + secs_of_day) - epoch
        }
    }
}

pub(crate) fn local_iso(epoch: i64) -> String {
    let off = local_offset_secs(epoch);
    let l = epoch + off;
    let (y, m, d) = civil_from_days(l.div_euclid(86400));
    let sod = l.rem_euclid(86400);
    let (hh, mm, ss) = (sod / 3600, (sod % 3600) / 60, sod % 60);
    let sign = if off < 0 { '-' } else { '+' };
    let ao = off.abs();
    format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}{}{:02}:{:02}",
        y,
        m,
        d,
        hh,
        mm,
        ss,
        sign,
        ao / 3600,
        (ao % 3600) / 60
    )
}


/// installer._iso_docker_created: '2026-11-29 16:21:45 -0700 MST' -> ISO or None.
pub(crate) fn iso_docker_created(s: &str) -> Value {
    static RE: OnceLock<Regex> = OnceLock::new();
    let head: String = s.chars().take(26).collect(); // python created[:26].strip()
    let head = head.trim().to_string();
    let Some(caps) = RE
        .get_or_init(|| {
            re(r"^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})([+-])(\d{2})(\d{2})$")
        })
        .captures(&head)
    else {
        return Value::Null;
    };
    let g = |i: usize| caps[i].parse::<i64>().unwrap_or(0);
    let epoch = days_from_civil(g(1), g(2), g(3)) * 86400 + g(4) * 3600 + g(5) * 60 + g(6);
    let off = g(8) * 3600 + g(9) * 60;
    let off = if &caps[7] == "-" { -off } else { off };
    json!(local_iso(epoch - off))
}

// ---------------------------------------------------------------------------
// bounded paths (installer.py _bounded_path + traincenter.security)
// ---------------------------------------------------------------------------

/// installer._bounded_path: allow-list class, then HOME containment; a bad
/// or escaping override falls back to the card default (status is polled
/// every few seconds — one typo must not take the dashboard down).
pub(crate) fn bounded_path(value: &str, default: &str, field: &str) -> String {
    let _ = field; // only names the UnsafeValue message, which never surfaces
    if value.is_empty() {
        return default.to_string();
    }
    // security.safe_path: on nt, backslashes normalize to '/' first.
    let v = if cfg!(windows) { value.replace('\\', "/") } else { value.to_string() };
    let pat = if cfg!(windows) { r"^~?[A-Za-z0-9+@._/:-]{1,300}$" } else { r"^~?[A-Za-z0-9+@._/-]{1,300}$" };
    if !re(pat).is_match(&v) {
        return default.to_string();
    }
    // safe_path returns os.path.abspath(os.path.expanduser(x))
    let expanded = expanduser(&v);
    let abspath = if expanded.starts_with('/')
        || (cfg!(windows) && expanded.as_bytes().get(1) == Some(&b':'))
    {
        normalize(&expanded)
    } else {
        match std::env::current_dir() {
            Ok(cwd) => normalize(&format!("{}/{}", cwd.to_string_lossy(), expanded)),
            Err(_) => normalize(&expanded),
        }
    };
    // security.under_root: strictly UNDER home (realpath prefix + sep).
    if under_root(&abspath, &home()) {
        abspath
    } else {
        default.to_string()
    }
}

/// security.under_root.
pub(crate) fn under_root(path: &str, root: &Path) -> bool {
    let sep = std::path::MAIN_SEPARATOR_STR;
    real(path).starts_with(&format!("{}{}", real(&root.to_string_lossy()), sep))
}

pub(crate) fn normalize(p: &str) -> String {
    // Collapse '.' and 'x/..' textually; enough for probe paths and matches
    // os.path.expanduser + Path() display.
    let mut stack: Vec<&str> = Vec::new();
    for part in p.split('/') {
        match part {
            "" | "." => continue,
            ".." => {
                stack.pop();
            }
            other => stack.push(other),
        }
    }
    let joined = stack.join("/");
    if p.starts_with('/') {
        format!("/{}", joined)
    } else {
        joined
    }
}

pub(crate) fn real(p: &str) -> String {
    let pb = Path::new(p);
    match std::fs::canonicalize(pb) {
        Ok(r) => r.to_string_lossy().into_owned(),
        Err(_) => {
            // Python's _real: first existing ancestor resolved, remainder
            // appended.
            let mut cur = pb.to_path_buf();
            let mut rest: Vec<std::ffi::OsString> = Vec::new();
            loop {
                if let Ok(r) = std::fs::canonicalize(&cur) {
                    let mut out = r;
                    for r2 in rest.iter().rev() {
                        out.push(r2);
                    }
                    return out.to_string_lossy().into_owned();
                }
                match (cur.parent(), cur.file_name()) {
                    (Some(parent), Some(name)) => {
                        rest.push(name.to_os_string());
                        cur = parent.to_path_buf();
                    }
                    _ => return p.to_string(),
                }
            }
        }
    }
}

// ---------------------------------------------------------------------------
// profile paths (installer._hermes_profile_home) and hermes root
// ---------------------------------------------------------------------------

pub(crate) fn hermes_root() -> PathBuf {
    if let Some(h) = std::env::var_os("HERMES_HOME") {
        if !h.is_empty() {
            return PathBuf::from(h);
        }
    }
    home().join(".hermes")
}

/// installer._hermes_profile_home: '' -> sticky (active_profile), 'default'
/// -> home root, token -> <root>/profiles/<token> (resolved). Err mirrors the
/// Python ValueError (route 500s exactly as the shell does).
pub(crate) fn hermes_profile_home(profile: &str) -> Result<(PathBuf, String), String> {
    let mut p = profile.trim().trim_matches('"').trim_matches('\'').to_string();
    if !p.is_empty() && p != "default" {
        // security.safe_token class + secure_filename (a no-op on that class).
        if !re(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$").is_match(&p) {
            return Err(format!("invalid profile: only letters, digits and . _ -"));
        }
    }
    let root = hermes_root();
    if p.is_empty() {
        p = std::fs::read_to_string(root.join("active_profile"))
            .map(|s| s.trim().to_string())
            .unwrap_or_default();
    }
    if p.is_empty() || p == "default" {
        return Ok((root, if p.is_empty() { "default".to_string() } else { p }));
    }
    let proot = real(&root.join("profiles").to_string_lossy());
    let home = real(&format!("{}/{}", proot, p));
    let parent = PathBuf::from(&home)
        .parent()
        .map(|x| x.to_string_lossy().into_owned())
        .unwrap_or_default();
    if parent != proot {
        return Err(format!("Unknown Hermes profile: {profile}"));
    }
    Ok((PathBuf::from(home), p))
}

// ---------------------------------------------------------------------------
// probe memo / cache statics (installer.py module state)
// ---------------------------------------------------------------------------

pub(crate) fn host_vendor_cache() -> &'static Mutex<Option<(f64, String)>> {
    static C: OnceLock<Mutex<Option<(f64, String)>>> = OnceLock::new();
    C.get_or_init(|| Mutex::new(None))
}

pub(crate) fn media_ver_memo() -> &'static Mutex<HashMap<String, (f64, String)>> {
    static C: OnceLock<Mutex<HashMap<String, (f64, String)>>> = OnceLock::new();
    C.get_or_init(Default::default)
}

pub(crate) fn litellm_proxy_memo() -> &'static Mutex<HashMap<String, bool>> {
    static C: OnceLock<Mutex<HashMap<String, bool>>> = OnceLock::new();
    C.get_or_init(Default::default)
}

// ---------------------------------------------------------------------------
// probes — one fn per installer.detect_* (docs stay on each fn)
// ---------------------------------------------------------------------------

/// Python round(x, 1): banker's rounding at the .05 boundary.
pub(crate) fn round_half_even(x: f64, digits: i32) -> f64 {
    let m = 10f64.powi(digits);
    let v = x * m;
    let f = v.floor();
    let diff = v - f;
    let r = if diff > 0.5 {
        f + 1.0
    } else if diff < 0.5 {
        f
    } else if (f as i64) % 2 == 0 {
        f
    } else {
        f + 1.0
    };
    r / m
}

pub(crate) fn detect_system() -> Value {
    let mut out = Map::new();
    out.insert("vendor".into(), json!("unknown"));
    out.insert("vendor_detail".into(), json!(""));
    out.insert("python".into(), Value::Null);
    out.insert("python312".into(), Value::Null);
    out.insert("uv".into(), Value::Null);
    out.insert("disk_free_gb".into(), json!(0.0));
    // GPU vendor: AMD first (rocm-smi / /opt/rocm), then NVIDIA. The system
    // ROCm version is deliberately NOT reported — vLLM runs on the
    // pip-bundled SDK, which detect_vllm reports per venv.
    let rocm = match which("rocm-smi") {
        Some(p) => Some(p),
        None if Path::new("/opt/rocm/bin/rocm-smi").exists() => {
            Some(PathBuf::from("/opt/rocm/bin/rocm-smi"))
        }
        _ => None,
    };
    if let Some(rocm) = rocm {
        out.insert("vendor".into(), json!("amd"));
        out.insert("vendor_detail".into(), json!("AMD GPU"));
        let _ = rocm;
    } else if let Some(smi) = which("nvidia-smi") {
        out.insert("vendor".into(), json!("nvidia"));
        let (_, txt) = run_cmd(&[&smi.to_string_lossy(), "--query", "--format=csv,noheader"], 5);
        let lines: Vec<&str> = txt.trim().lines().map(|l| l.trim()).filter(|l| !l.is_empty()).collect();
        out.insert(
            "vendor_detail".into(),
            if lines.is_empty() {
                json!("NVIDIA")
            } else {
                json!(format!("{} GPU(s), driver {}", lines.len(), lines[0]))
            },
        );
    }
    let (_, txt) = run_cmd(&["python3", "--version"], 5);
    let t = txt.trim();
    if !t.is_empty() {
        out.insert("python".into(), json!(t));
    }
    if let Some(p) = which("python3.12") {
        out.insert("python312".into(), json!(p.to_string_lossy()));
    }
    if let Some(p) = which("uv") {
        out.insert("uv".into(), json!(p.to_string_lossy()));
    }
    // psutil.disk_usage('/').free GB, rounded to 1: statvfs on the same root.
    let mut gb = 0.0f64;
    #[cfg(unix)]
    {
        use std::ffi::CString;
        if let Ok(c) = CString::new("/") {
            unsafe {
                let mut st = std::mem::zeroed::<libc::statvfs>();
                if libc::statvfs(c.as_ptr(), &mut st) == 0 {
                    let fr = st.f_bavail as u64 as f64 * st.f_frsize as u64 as f64;
                    gb = round_half_even(fr / 1024.0 / 1024.0 / 1024.0, 1);
                }
            }
        }
    }
    out.insert("disk_free_gb".into(), json!(gb));
    Value::Object(out)
}

// ---------------------------------------------------------------------------
// shared probe helpers
// ---------------------------------------------------------------------------

/// platform_compat.exe_name.
pub(crate) fn exe_name(base: &str) -> String {
    if cfg!(windows) {
        format!("{base}.exe")
    } else {
        base.to_string()
    }
}

/// platform_compat.venv_python.
pub(crate) fn venv_python(dir: &Path) -> PathBuf {
    if cfg!(windows) {
        dir.join("Scripts").join("python.exe")
    } else {
        dir.join("bin").join("python")
    }
}

/// platform_compat.npm_bin_dirs.
pub(crate) fn npm_bin_dirs() -> Vec<PathBuf> {
    let mut out = Vec::new();
    if let Ok(prefix) = std::env::var("NPM_CONFIG_PREFIX") {
        if !prefix.is_empty() {
            out.push(if cfg!(windows) {
                PathBuf::from(prefix)
            } else {
                PathBuf::from(prefix).join("bin")
            });
        }
    }
    if cfg!(windows) {
        if let Ok(a) = std::env::var("APPDATA") {
            out.push(PathBuf::from(a).join("npm"));
        }
    } else {
        out.push(home().join(".npm-global").join("bin"));
    }
    out
}

/// platform_compat.npm_global_modules_dirs.
pub(crate) fn npm_global_modules_dirs() -> Vec<PathBuf> {
    if cfg!(windows) {
        let mut roots = Vec::new();
        if let Ok(prefix) = std::env::var("NPM_CONFIG_PREFIX") {
            roots.push(PathBuf::from(prefix).join("node_modules"));
        }
        if let Ok(a) = std::env::var("APPDATA") {
            roots.push(PathBuf::from(a).join("npm").join("node_modules"));
        }
        return roots;
    }
    vec![
        home().join(".npm-global").join("lib").join("node_modules"),
        PathBuf::from("/usr/lib/node_modules"),
        PathBuf::from("/usr/local/lib/node_modules"),
    ]
}

/// platform_compat.npm_cli_path: PATH first, then the prefix dirs. Callers
/// must never fall back to the bare name (Windows CreateProcess trap).
pub(crate) fn npm_cli_path(name: &str) -> Option<String> {
    if let Some(p) = which(name) {
        return Some(p.to_string_lossy().into_owned());
    }
    for d in npm_bin_dirs() {
        let cands: Vec<String> = if cfg!(windows) {
            vec![name.into(), format!("{name}.cmd"), format!("{name}.bat"), format!("{name}.ps1")]
        } else {
            vec![name.into()]
        };
        for cand in cands {
            let p = d.join(&cand);
            if p.is_file() && (cfg!(windows) || is_exec(&p)) {
                return Some(p.to_string_lossy().into_owned());
            }
        }
    }
    None
}

#[cfg(unix)]
pub(crate) fn is_exec(p: &Path) -> bool {
    use std::os::unix::fs::PermissionsExt;
    p.metadata().map(|m| m.permissions().mode() & 0o111 != 0).unwrap_or(false)
}
#[cfg(not(unix))]
pub(crate) fn is_exec(p: &Path) -> bool {
    p.is_file()
}

/// installer._npm_global_version: package.json under the global roots beats
/// `npm ls -g` (which only lists the configured prefix).
pub(crate) fn npm_global_version(pkg: &str) -> Option<String> {
    for root in npm_global_modules_dirs() {
        let pj = root.join(pkg).join("package.json");
        if let Ok(raw) = std::fs::read_to_string(&pj) {
            if let Ok(v) = serde_json::from_str::<Value>(&raw) {
                if let Some(ver) = v.get("version").and_then(|x| x.as_str()) {
                    return Some(ver.chars().take(40).collect());
                }
            }
        }
    }
    let (rc, txt) = run_cmd(&["npm", "ls", "-g", "--depth=0", pkg], 30);
    if rc == 0 {
        let pat = format!("{}@({})", regex::escape(pkg), r"(\d[^\s]*)");
        if let Some(c) = re(&pat).captures(&txt) {
            return Some(c[1].to_string());
        }
    }
    None
}

/// installer._model_tool_cfg_path + tool_connected_to.
pub(crate) fn tool_connected_to(tool: &str) -> Value {
    let path = match tool {
        "codex" => home().join(".codex").join("config.toml"),
        "qwen" => home().join(".qwen").join("settings.json"),
        _ => home().join(".aider.conf.yml"),
    };
    match std::fs::read_to_string(&path) {
        Ok(text) => match re(r"LLM-Manager connect: service=([\w\-]+)").captures(&text) {
            Some(c) => json!(c[1].to_string()),
            None => Value::Null,
        },
        Err(_) => Value::Null,
    }
}

/// platform_compat.hermes_bin_candidates (POSIX arm first-class; the Windows
/// LOCALAPPDATA arm compiles and is exercised in the Windows parity pass).
pub(crate) fn hermes_bin_candidates() -> Vec<String> {
    let hb = exe_name("hermes");
    let mut out = Vec::new();
    if cfg!(windows) {
        for var in ["LOCALAPPDATA", "APPDATA"] {
            if let Ok(base) = std::env::var(var) {
                out.push(PathBuf::from(base).join("hermes").join("bin").join(&hb).to_string_lossy().into_owned());
            }
        }
    }
    let h = home();
    out.push(h.join(".hermes").join("hermes-agent").join(".hermes").join("bin").join(&hb).to_string_lossy().into_owned());
    out.push(h.join(".local").join("bin").join(&hb).to_string_lossy().into_owned());
    out.push(h.join(".hermes").join("bin").join(&hb).to_string_lossy().into_owned());
    out
}

/// installer._hermes_bin: which('hermes') first, then the candidates.
pub(crate) fn hermes_bin() -> Option<String> {
    if let Some(b) = which("hermes") {
        return Some(b.to_string_lossy().into_owned());
    }
    hermes_bin_candidates().into_iter().find(|c| Path::new(c).exists())
}

/// installer._iso_mtime.
pub(crate) fn iso_mtime(p: &Path) -> Value {
    let p = if p.symlink_metadata().map(|m| m.file_type().is_symlink()).unwrap_or(false) {
        match std::fs::canonicalize(p) {
            Ok(r) => r,
            Err(_) => return Value::Null,
        }
    } else {
        p.to_path_buf()
    };
    match p.metadata().ok().and_then(|m| m.modified().ok()) {
        Some(t) => match t.duration_since(std::time::UNIX_EPOCH) {
            Ok(d) => json!(local_iso(d.as_secs() as i64)),
            Err(_) => Value::Null,
        },
        None => Value::Null,
    }
}
