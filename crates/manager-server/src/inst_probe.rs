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
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};

#[cfg(unix)]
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
        #[cfg_attr(not(windows), allow(unused_mut))] // the .exe retry below re-binds on Windows only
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
            re(r"^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2}) ([+-])(\d{2})(\d{2})$")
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
// (host_vendor_cache / media_ver_memo / litellm_proxy_memo were drafted here
// for the version memos, but no ported probe reads them yet — the sweep goes
// straight to the CLI. Removed rather than #[allow]-annotated: a future probe
// re-adds exactly the memo it needs, with a caller to name.)

// ---------------------------------------------------------------------------
// probes — one fn per installer.detect_* (docs stay on each fn)
// ---------------------------------------------------------------------------

/// Python round(x, 1): banker's rounding at the .05 boundary.
// The only caller is the unix statvfs arm today; keep it compiling (and
// unit-tested) on both targets without a dead-code whisper from rustc.
#[cfg_attr(not(unix), allow(dead_code))]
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
    #[cfg_attr(not(unix), allow(unused_mut))] // only the statvfs arm writes it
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

// ---------------------------------------------------------------------------
// venv probes (installer.detect_vllm / detect_paiton / detect_qwen)
// ---------------------------------------------------------------------------

/// Python str[:n] truncation (code points, not bytes).
pub(crate) fn py_trunc(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}

/// The site-packages dirs of a venv: lib/python*/site-packages on POSIX,
/// Lib/site-packages on Windows (no version dir). The _rocm_sdk glob and the
/// dist-info readers share this.
pub(crate) fn site_packages(venv: &Path) -> Vec<PathBuf> {
    let mut out = Vec::new();
    if let Ok(rd) = std::fs::read_dir(venv.join("lib")) {
        for e in rd.flatten() {
            let n = e.file_name().to_string_lossy().to_string();
            if n.starts_with("python") {
                let sp = e.path().join("site-packages");
                if sp.is_dir() {
                    out.push(sp);
                }
            }
        }
    }
    let w = venv.join("Lib").join("site-packages");
    if w.is_dir() {
        out.push(w);
    }
    out
}

/// sorted(glob('<prefix>-*.dist-info'), key=mtime) across the venv's
/// site-packages dirs — oldest first, callers take the last entry (the
/// package was last installed/updated there).
pub(crate) fn dist_infos(venv: &Path, prefixes: &[&str]) -> Vec<PathBuf> {
    let mut hits = Vec::new();
    for sp in site_packages(venv) {
        if let Ok(rd) = std::fs::read_dir(&sp) {
            for e in rd.flatten() {
                let n = e.file_name().to_string_lossy().to_string();
                if prefixes.iter().any(|p| n.starts_with(p)) && n.ends_with(".dist-info") {
                    hits.push(e.path());
                }
            }
        }
    }
    hits.sort_by_key(|p| p.metadata().and_then(|m| m.modified()).ok());
    hits
}

pub(crate) fn detect_vllm(venv: &str) -> Value {
    // CodeQL path-injection bound: 'venv' is the request's venv dropdown —
    // bounded before it becomes the python binary this probe executes.
    let venv_path = PathBuf::from(bounded_path(venv, &expanduser("~/vllm-venv"), "venv"));
    let mut out = Map::new();
    out.insert("installed".into(), json!(false));
    out.insert("venv".into(), json!(venv_path.display().to_string()));
    out.insert("version".into(), Value::Null);
    out.insert("rocm_version".into(), Value::Null);
    out.insert("cuda_version".into(), Value::Null);
    out.insert("installed_at".into(), Value::Null);
    out.insert("detail".into(), json!(""));
    let py = venv_python(&venv_path);
    if py.exists() {
        // Read the pip metadata, do NOT import: `import vllm, torch` costs
        // ~5 CPU-seconds and dies on librocm_sysdeps_numa.so.1 anyway; pip
        // records the full PEP 440 version including the +rocm local tag.
        let probe = "from importlib.metadata import version\nprint(version('vllm'))\nprint(version('torch'))";
        let mut env: Vec<(&str, String)> = Vec::new();
        let mut sysdirs: Vec<String> = Vec::new();
        for sp in site_packages(&venv_path) {
            if let Ok(rd) = std::fs::read_dir(&sp) {
                for e in rd.flatten() {
                    let n = e.file_name().to_string_lossy().to_string();
                    if n.starts_with("_rocm_sdk_") {
                        let d = e.path().join("lib").join("rocm_sysdeps").join("lib");
                        if d.is_dir() {
                            sysdirs.push(d.to_string_lossy().into_owned());
                        }
                    }
                }
            }
        }
        if !sysdirs.is_empty() {
            // ':'.join(sysdirs + [LD_LIBRARY_PATH or '']).rstrip(':')
            let cur = std::env::var("LD_LIBRARY_PATH").unwrap_or_default();
            let joined = sysdirs.iter().chain(std::iter::once(&cur)).cloned().collect::<Vec<_>>().join(":");
            env.push(("LD_LIBRARY_PATH", joined.trim_end_matches(':').to_string()));
        }
        let pys = py.to_string_lossy().into_owned();
        let (rc, txt) = run_cmd_env(&[&pys, "-c", probe], 20, &env);
        let lines: Vec<String> = txt.trim().lines().filter(|l| !l.trim().is_empty()).map(String::from).collect();
        if rc == 0 && !lines.is_empty() {
            out.insert("installed".into(), json!(true));
            out.insert("version".into(), json!(lines[0]));
            if lines.len() >= 2 {
                if let Some(c) = re(r"\+rocm(\d+\.\d+)").captures(&lines[1]) {
                    out.insert("rocm_version".into(), json!(&c[1]));
                }
                if let Some(c) = re(r"\+cu(\d+)").captures(&lines[1]) {
                    out.insert("cuda_version".into(), json!(&c[1]));
                }
            }
            // When vLLM was last installed/updated in this venv.
            if let Some(last) = dist_infos(&venv_path, &["vllm-"]).pop() {
                out.insert("installed_at".into(), iso_mtime(&last));
            }
        } else {
            out.insert("detail".into(), json!("venv exists but vLLM is not installed in it"));
        }
    } else {
        out.insert("detail".into(), json!(format!("no venv at {}", venv_path.display())));
    }
    if out["installed"] != json!(true) {
        let (rc, txt) = run_cmd(&["vllm", "--version"], 5);
        let t = txt.trim();
        if rc == 0 && !t.is_empty() {
            out.insert("installed".into(), json!(true));
            out.insert("version".into(), json!(t));
            out.insert("detail".into(), json!("found on PATH (system)"));
        }
    }
    Value::Object(out)
}

pub(crate) fn detect_paiton(venv: &str) -> Value {
    let venv_path = PathBuf::from(bounded_path(venv, &expanduser("~/vllm-venv"), "venv"));
    let mut out = Map::new();
    out.insert("installed".into(), json!(false));
    out.insert("version".into(), Value::Null);
    out.insert("detail".into(), json!(""));
    let py = venv_python(&venv_path);
    if py.exists() {
        let pys = py.to_string_lossy().into_owned();
        let (rc, txt) = run_cmd(&[&pys, "-m", "pip", "show", "paiton-vllm-plugin"], 10);
        if rc == 0 && txt.contains("paiton-vllm-plugin") {
            out.insert("installed".into(), json!(true));
            out.insert(
                "version".into(),
                re(r"Version:\s*(\S+)").captures(&txt).map(|c| json!(&c[1])).unwrap_or(Value::Null),
            );
        } else {
            out.insert("detail".into(), json!("paiton-vllm-plugin not in venv"));
        }
    } else {
        out.insert("detail".into(), json!(format!("no venv at {}", venv_path.display())));
    }
    Value::Object(out)
}

pub(crate) fn detect_qwen(venv: &str) -> Value {
    let venv_path = PathBuf::from(bounded_path(venv, &expanduser("~/vllm-venv"), "venv"));
    let mut out = Map::new();
    out.insert("installed".into(), json!(false));
    out.insert("agent".into(), json!(false));
    out.insert("code".into(), json!(false));
    out.insert("version".into(), Value::Null);
    out.insert("installed_at".into(), Value::Null);
    out.insert("detail".into(), json!(""));
    out.insert("connected_to".into(), tool_connected_to("qwen"));
    let py = venv_python(&venv_path);
    if py.exists() {
        let pys = py.to_string_lossy().into_owned();
        let (rc, txt) = run_cmd(&[&pys, "-m", "pip", "show", "qwen-agent"], 10);
        if rc == 0 && txt.contains("qwen-agent") {
            out.insert("agent".into(), json!(true));
            for line in txt.lines() {
                if line.starts_with("Version:") {
                    out.insert("version".into(), json!(line.splitn(2, ':').nth(1).unwrap_or("").trim()));
                    break;
                }
            }
        }
        // When the agent package was last installed/updated (its dist-info,
        // either spelling of the package name).
        if let Some(last) = dist_infos(&venv_path, &["qwen_agent-", "qwen-agent-"]).pop() {
            out.insert("installed_at".into(), iso_mtime(&last));
        }
    }
    // qwen-code is a global npm CLI (not in the venv); its launcher can live
    // in the user-local npm prefix when the default prefix isn't writable.
    out.insert("code".into(), json!(npm_cli_path("qwen").is_some()));
    out.insert(
        "installed".into(),
        json!(out["agent"] == json!(true) || out["code"] == json!(true)),
    );
    Value::Object(out)
}

// ---------------------------------------------------------------------------
// CLI harnesses (codex / aider / opencode / openclaw / agent-canvas)
// ---------------------------------------------------------------------------

pub(crate) fn detect_codex() -> Value {
    let mut out = Map::new();
    out.insert("installed".into(), json!(false));
    out.insert("version".into(), Value::Null);
    out.insert("detail".into(), json!(""));
    out.insert("connected_to".into(), tool_connected_to("codex"));
    if let Some(exe) = npm_cli_path("codex") {
        let (rc, txt) = run_cmd(&[&exe, "--version"], 10);
        let t = txt.trim();
        if rc == 0 && !t.is_empty() {
            out.insert("installed".into(), json!(true));
            out.insert(
                "version".into(),
                re(r"(\d+\.\d+\.\d+)").captures(&txt).map(|c| json!(&c[1])).unwrap_or_else(|| json!(py_trunc(t, 40))),
            );
        } else {
            out.insert("detail".into(), json!(py_trunc(t, 120)));
        }
    } else {
        out.insert("detail".into(), json!("codex CLI not found on PATH"));
    }
    Value::Object(out)
}

pub(crate) fn detect_aider() -> Value {
    let mut out = Map::new();
    out.insert("installed".into(), json!(false));
    out.insert("version".into(), Value::Null);
    out.insert("detail".into(), json!(""));
    out.insert("connected_to".into(), tool_connected_to("aider"));
    let mut exe = which("aider").map(|p| p.to_string_lossy().into_owned());
    if exe.is_none() {
        let local = home().join(".local").join("bin").join("aider");
        if local.exists() {
            exe = Some(local.to_string_lossy().into_owned());
        }
    }
    if let Some(exe) = exe {
        let (rc, txt) = run_cmd(&[&exe, "--version"], 15);
        let t = txt.trim();
        if rc == 0 && !t.is_empty() {
            out.insert("installed".into(), json!(true));
            out.insert(
                "version".into(),
                re(r"(\d+\.\d+\.\d+)").captures(&txt).map(|c| json!(&c[1])).unwrap_or_else(|| json!(py_trunc(t, 40))),
            );
        } else {
            out.insert("detail".into(), json!(py_trunc(t, 120)));
        }
    } else {
        out.insert("detail".into(), json!("aider not found on PATH"));
    }
    Value::Object(out)
}

/// Shared detection for the npm-installed chat harnesses: installed = npm
/// lists it OR its bin resolves; version best-effort from --version then npm.
pub(crate) fn detect_npm_harness(pkg: &str, bin_name: &str) -> Value {
    let mut out = Map::new();
    out.insert("installed".into(), json!(false));
    out.insert("version".into(), Value::Null);
    out.insert("detail".into(), json!(""));
    let exe = npm_cli_path(bin_name);
    let mut ver: Option<String> = None;
    if let Some(exe) = &exe {
        let (rc, txt) = run_cmd(&[exe, "--version"], 20);
        let t = txt.trim();
        if rc == 0 && !t.is_empty() {
            ver = Some(py_trunc(t.lines().last().unwrap_or(""), 40));
        }
    }
    let npm_ver = npm_global_version(pkg);
    out.insert("installed".into(), json!(exe.is_some() || npm_ver.is_some()));
    out.insert("version".into(), ver.or(npm_ver).map(|v| json!(v)).unwrap_or(Value::Null));
    if exe.is_none() && out["installed"] != json!(true) {
        out.insert("detail".into(), json!(format!("{} not installed", bin_name)));
    } else if exe.is_none() {
        let dirs = npm_bin_dirs().iter().map(|d| d.display().to_string()).collect::<Vec<_>>().join(", ");
        let dirs = if dirs.is_empty() { "the npm global bin".to_string() } else { dirs };
        out.insert("detail".into(), json!(format!("installed but no launcher on PATH or in {}", dirs)));
    }
    Value::Object(out)
}

pub(crate) fn detect_opencode() -> Value {
    detect_npm_harness("opencode-ai", "opencode")
}
pub(crate) fn detect_openclaw() -> Value {
    detect_npm_harness("openclaw", "openclaw")
}
pub(crate) fn detect_openhands() -> Value {
    detect_npm_harness("@openhands/agent-canvas", "agent-canvas")
}

// ---------------------------------------------------------------------------
// docker probes (docker / paiton_docker / strata / radiance)
// ---------------------------------------------------------------------------

/// platform_compat.docker_cli_path: PATH first, then the Docker Desktop
/// folders. docker_bin_dirs() is empty by design on POSIX.
pub(crate) fn docker_cli_path() -> Option<String> {
    if let Some(p) = which("docker") {
        return Some(p.to_string_lossy().into_owned());
    }
    #[cfg(windows)]
    {
        for env in ["PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"] {
            if let Some(base) = std::env::var_os(env) {
                let dir = PathBuf::from(base).join("Docker").join("Docker").join("resources").join("bin");
                for cand in ["docker.exe", "docker"] {
                    let p = dir.join(cand);
                    if p.is_file() {
                        return Some(p.to_string_lossy().into_owned());
                    }
                }
            }
        }
    }
    None
}

pub(crate) fn detect_docker() -> Value {
    // Four states, four sentences — see the installer docstring: each one has
    // a different fix and the cards block on this probe.
    let mut out = Map::new();
    out.insert("installed".into(), json!(false));
    out.insert("running".into(), json!(false));
    out.insert("detail".into(), json!(""));
    out.insert("cli".into(), json!(""));
    let cli = docker_cli_path().unwrap_or_default();
    out.insert("cli".into(), json!(&cli));
    if cli.is_empty() {
        out.insert(
            "detail".into(),
            json!(if cfg!(windows) { "Docker Desktop is not installed" } else { "docker not found" }),
        );
        return Value::Object(out);
    }
    // A CLI found outside PATH is worth naming: the fix is PATH/restart, not install.
    let off_path = if which("docker").is_none() {
        format!(" ({} is not on PATH)", cli)
    } else {
        String::new()
    };
    let (rc, txt) = run_cmd(&[&cli, "version", "--format", "{{.Server.Version}}"], 10);
    if rc == 0 && !txt.trim().is_empty() {
        out.insert("installed".into(), json!(true));
        out.insert("running".into(), json!(true));
        out.insert("detail".into(), json!(format!("server {}{}", txt.trim(), off_path)));
        return Value::Object(out);
    }
    out.insert("installed".into(), json!(true));
    let low = txt.to_lowercase();
    if low.contains("permission denied") {
        // The daemon is up and this account may not talk to it — docker group
        // membership on Linux, and the Manager runs as that account.
        out.insert(
            "detail".into(),
            json!("daemon socket not writable by this user - add it to the docker group (sudo usermod -aG docker <user>), then sign back in"),
        );
    } else if rc == 124 {
        out.insert(
            "detail".into(),
            json!(format!("docker client present, the daemon did not answer within 10s{}", off_path)),
        );
    } else {
        out.insert(
            "detail".into(),
            json!(format!(
                "{}{}",
                if cfg!(windows) {
                    "docker client present, no daemon answering - start Docker Desktop"
                } else {
                    "docker client present, no daemon answering - is the docker service running?"
                },
                off_path
            )),
        );
    }
    Value::Object(out)
}

/// installer._paiton_repo — platform.json 'paiton_repo' (expanduser'd),
/// default ~/paiton-vllm-plugin.
pub(crate) fn paiton_repo() -> PathBuf {
    let cfg_dir = std::env::var_os("LLM_MANAGER_CONFIG_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("config"));
    let default = "~/paiton-vllm-plugin".to_string();
    let mut tmpl = default;
    if let Some(text) = std::fs::read_to_string(cfg_dir.join("platform.json")).ok() {
        if let Ok(v) = serde_json::from_str::<Value>(&text) {
            if let Some(t) = v.get("paiton_repo").and_then(|x| x.as_str()) {
                if !t.is_empty() {
                    tmpl = t.to_string();
                }
            }
        }
    }
    PathBuf::from(expanduser(&tmpl))
}

pub(crate) fn detect_paiton_docker() -> Value {
    let mut out = Map::new();
    out.insert("installed".into(), json!(false));
    out.insert("running".into(), json!(false));
    out.insert("image".into(), Value::Null);
    out.insert("version".into(), Value::Null);
    out.insert("detail".into(), json!(""));
    out.insert("models".into(), json!([]));
    out.insert("images".into(), json!([]));
    out.insert("weights".into(), json!([]));
    out.insert("installed_at".into(), Value::Null);
    if which("docker").is_none() {
        out.insert("detail".into(), json!("docker not found"));
        return Value::Object(out);
    }
    // Containers (running or stopped): the container name is paiton_<slug>
    // (underscore), so the filter matches "paiton" without the hyphen.
    let (_, txt) = run_cmd(
        &["docker", "ps", "-a", "--filter", "name=paiton", "--format", "{{.Names}}\t{{.Image}}\t{{.Status}}"],
        10,
    );
    // Only tab-separated container rows: docker can emit warning lines
    // without tabs, and those used to 500 the whole media status.
    let lines: Vec<String> = txt.trim().lines().filter(|l| l.contains('\t')).map(String::from).collect();
    let mut models: Vec<Value> = Vec::new();
    if !lines.is_empty() {
        out.insert("installed".into(), json!(true));
        for line in &lines {
            let mut parts: Vec<String> = line.split('\t').map(String::from).collect();
            while parts.len() < 3 {
                parts.push(String::new());
            }
            let (name, image, status) = (&parts[0], &parts[1], &parts[2]);
            let img = image.split(':').next().unwrap_or(image).to_string();
            models.push(json!({
                "name": name,
                "image": img,
                "running": status.contains("Up"),
                "status": status.trim(),
            }));
        }
        let running = models.iter().any(|m| m["running"] == json!(true));
        out.insert("running".into(), json!(running));
        out.insert("image".into(), models[0]["image"].clone());
        out.insert(
            "detail".into(),
            json!(if models.len() > 1 {
                format!("{} container(s)", models.len())
            } else {
                models[0]["status"].as_str().unwrap_or("").to_string()
            }),
        );
    }
    out.insert("models".into(), Value::Array(models.clone()));
    // The image itself is the real "installed" signal — each downloaded model
    // ships in its own tagged image (newest first).
    let (_, txt) = run_cmd(
        &["docker", "images", "ghcr.io/eliovp/paiton-vllm-plugin", "--format", "{{.Tag}}\t{{.CreatedAt}}"],
        10,
    );
    let mut imgs: Vec<Value> = Vec::new();
    for line in txt.trim().lines() {
        let mut parts: Vec<String> = line.split('\t').map(String::from).collect();
        while parts.len() < 2 {
            parts.push(String::new());
        }
        let tag = parts[0].trim().to_string();
        if !tag.is_empty() && tag != "<none>" {
            imgs.push(json!({"tag": tag, "created": iso_docker_created(parts[1].trim())}));
        }
    }
    imgs.sort_by(|a, b| created_key(b).cmp(&created_key(a)));
    out.insert("images".into(), Value::Array(imgs.clone()));
    if !imgs.is_empty() {
        out.insert("installed".into(), json!(true));
        if out["image"] == Value::Null {
            out.insert("image".into(), json!("ghcr.io/eliovp/paiton-vllm-plugin"));
            out.insert("version".into(), imgs[0]["tag"].clone());
        }
        out.insert("installed_at".into(), imgs[0]["created"].clone());
        if lines.is_empty() {
            out.insert(
                "detail".into(),
                json!(format!("image present ({}), no containers", imgs[0]["tag"].as_str().unwrap_or(""))),
            );
        }
    }
    // Model weights on disk: the paiton-download job puts them in the repo's
    // model-cache — these show which models are actually usable.
    let cache = paiton_repo().join("model-cache");
    if cache.is_dir() {
        let mut weights: Vec<String> = Vec::new();
        if let Ok(rd) = std::fs::read_dir(&cache) {
            for e in rd.flatten() {
                let p = e.path();
                if p.is_dir() {
                    let has_file = std::fs::read_dir(&p).map(|it| it.flatten().any(|f| f.path().is_file())).unwrap_or(false);
                    if has_file {
                        weights.push(e.file_name().to_string_lossy().into_owned());
                    }
                }
            }
        }
        weights.sort();
        out.insert("weights".into(), json!(weights));
    }
    if out["installed"] != json!(true) {
        out.insert("detail".into(), json!("no paiton image or containers"));
    }
    Value::Object(out)
}

/// sort key: i['created'] or '' (Value::Null -> '').
fn created_key(i: &Value) -> String {
    i.get("created").and_then(|c| c.as_str()).unwrap_or("").to_string()
}

// ---------------------------------------------------------------------------
// Strata (loaders/strata.py family rules are part of the probe answer)
// ---------------------------------------------------------------------------

const IMAGE_FAMILIES: [&str; 6] = ["cuda13", "cuda12", "rocm-gfx120x", "rocm-gfx110x", "rocm-gfx1151", "sycl"];

/// '0.2.24-cuda12' -> 'cuda12', '0.2.24-rocm-gfx110x' -> 'rocm-gfx110x'.
/// Searched by SUFFIX, not split on '-': the ROCm families carry a dash of
/// their own, so a split would return 'gfx110x'.
pub(crate) fn strata_family_of_tag(tag: &str) -> &'static str {
    for fam in IMAGE_FAMILIES {
        if tag == fam || tag.ends_with(&format!("-{}", fam)) {
            return fam;
        }
    }
    ""
}

/// Which vendor's stack a family runs on.
pub(crate) fn strata_family_backend(fam: &str) -> &'static str {
    if fam.starts_with("cuda") {
        "nvidia"
    } else if fam.starts_with("rocm") {
        "amd"
    } else if fam == "sycl" {
        "intel"
    } else {
        ""
    }
}

/// 'amd' | 'nvidia' | None — AMD first, same order as detect_system: a box
/// with both cards runs the ROCm build here, and /dev/kfd decides the
/// container flags.
pub(crate) fn strata_host_backend() -> Option<&'static str> {
    if which("rocm-smi").is_some() || which("rocminfo").is_some() || Path::new("/dev/kfd").exists() {
        return Some("amd");
    }
    if which("nvidia-smi").is_some() {
        return Some("nvidia");
    }
    None
}

/// This host's AMD gfx target ('1201'), or None. rocminfo is the only
/// portable source.
pub(crate) fn strata_gfx_target() -> Option<String> {
    for exe in ["rocminfo", "/opt/rocm/bin/rocminfo"] {
        if which(exe).is_none() && !Path::new(exe).exists() {
            continue;
        }
        let (_, txt) = run_cmd(&[exe], 30);
        if let Some(c) = re(r"gfx([0-9a-f]{3,4})").captures(&txt) {
            return Some(c[1].to_string());
        }
    }
    None
}

/// NVIDIA driver major version (580+ = the cuda13 image), or 0 if unknown.
pub(crate) fn strata_driver_major() -> u32 {
    let (_, txt) = run_cmd(&["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"], 10);
    re(r"^\s*(\d+)")
        .captures(&txt)
        .and_then(|c| c[1].parse::<u32>().ok())
        .unwrap_or(0)
}

/// The image family for this computer, or None when it cannot be told.
pub(crate) fn strata_host_family() -> Option<String> {
    let over = std::env::var("STRATA_IMAGE_FAMILY").unwrap_or_default().trim().to_string();
    if !over.is_empty() {
        return Some(over);
    }
    match strata_host_backend() {
        Some("amd") => {
            // Family names follow upstream's tags: 120x = RDNA4, 110x =
            // RDNA3, 1151 = the Ryzen AI APUs. Anything else has no
            // published image.
            let gfx = strata_gfx_target().unwrap_or_default();
            let prefix: String = gfx.chars().take(3).collect();
            match prefix.as_str() {
                "120" => Some("rocm-gfx120x".into()),
                "115" => Some("rocm-gfx1151".into()),
                "110" => Some("rocm-gfx110x".into()),
                _ => None,
            }
        }
        Some("nvidia") => {
            // An unreadable driver version falls back to cuda12 (the older,
            // wider build), never to an image the driver might reject.
            Some(if strata_driver_major() >= 580 { "cuda13".into() } else { "cuda12".into() })
        }
        _ => None,
    }
}

pub(crate) fn detect_strata() -> Value {
    let mut out = Map::new();
    out.insert("installed".into(), json!(false));
    out.insert("image".into(), Value::Null);
    out.insert("version".into(), Value::Null);
    out.insert("cli".into(), json!(false));
    out.insert("detail".into(), json!(""));
    out.insert("containers".into(), json!([]));
    out.insert("installed_at".into(), Value::Null);
    out.insert("family".into(), json!(""));
    out.insert("family_backend".into(), json!(""));
    out.insert("family_unsupported".into(), json!(false));
    out.insert("family_note".into(), json!(""));
    if which("docker").is_none() {
        out.insert("detail".into(), json!("docker not found"));
        return Value::Object(out);
    }
    let want = strata_host_family();
    let backend = strata_host_backend();
    out.insert("family".into(), json!(want.clone().unwrap_or_default()));
    out.insert(
        "family_backend".into(),
        json!(match (&want, backend) {
            (Some(w), _) => strata_family_backend(w),
            (None, Some(b)) => b,
            _ => "",
        }),
    );
    out.insert("family_unsupported".into(), json!(backend.is_some() && want.is_none()));
    let (_, txt) = run_cmd(&["docker", "images", "ghcr.io/niko1221/strata", "--format", "{{.Tag}}\t{{.CreatedAt}}"], 10);
    let mut imgs: Vec<Value> = Vec::new();
    for line in txt.trim().lines() {
        let mut parts: Vec<String> = line.split('\t').map(String::from).collect();
        while parts.len() < 2 {
            parts.push(String::new());
        }
        let tag = parts[0].trim().to_string();
        if !tag.is_empty() && tag != "<none>" {
            imgs.push(json!({"tag": tag, "created": iso_docker_created(parts[1].trim())}));
        }
    }
    imgs.sort_by(|a, b| created_key(b).cmp(&created_key(a)));
    if !imgs.is_empty() {
        out.insert("installed".into(), json!(true));
        // Several card families can be pulled side by side; the one built
        // for this computer is what the services would actually run.
        let chosen = imgs
            .iter()
            .find(|i| {
                want.as_deref()
                    .map(|w| strata_family_of_tag(i["tag"].as_str().unwrap_or("")) == w)
                    .unwrap_or(false)
            })
            .unwrap_or(&imgs[0]);
        out.insert("image".into(), json!("ghcr.io/niko1221/strata"));
        out.insert("version".into(), chosen["tag"].clone());
        out.insert("installed_at".into(), chosen["created"].clone());
        let chosen_fam = strata_family_of_tag(chosen["tag"].as_str().unwrap_or(""));
        let note = match &want {
            Some(w) if chosen_fam != "" && chosen_fam != *w => {
                format!("built for {}, this card wants {}", chosen_fam, w)
            }
            _ => String::new(),
        };
        out.insert("family_note".into(), json!(note));
    }
    // terminal CLI (strata launch/monitor/connect)
    let mut cli = which("strata").map(|p| p.to_string_lossy().into_owned());
    if cli.is_none() {
        for cand in [
            home().join(".local").join("bin").join("strata"),
            home().join("Applications").join("strata"),
            home().join(".strata").join("bin").join("strata"),
        ] {
            if cand.exists() {
                cli = Some(cand.to_string_lossy().into_owned());
                break;
            }
        }
    }
    out.insert("cli".into(), json!(cli.is_some()));
    out.insert("cli_version".into(), Value::Null);
    if let Some(cli) = &cli {
        let (_, vtxt) = run_cmd(&[cli, "--version"], 10);
        if let Some(c) = re(r"strata ([\d.]+)").captures(&vtxt) {
            out.insert("cli_version".into(), json!(&c[1]));
        }
    }
    // containers (running or stopped)
    let (_, txt) = run_cmd(&["docker", "ps", "-a", "--filter", "name=strata", "--format", "{{.Names}}\t{{.Status}}"], 10);
    let mut containers: Vec<Value> = Vec::new();
    for line in txt.trim().lines().filter(|l| !l.trim().is_empty()) {
        let mut parts: Vec<String> = line.split('\t').map(String::from).collect();
        while parts.len() < 2 {
            parts.push(String::new());
        }
        containers.push(json!({
            "name": parts[0],
            "running": parts[1].contains("Up"),
            "status": parts[1].trim(),
        }));
    }
    out.insert("containers".into(), Value::Array(containers));
    if out["installed"] == json!(true) {
        let note = out["family_note"].as_str().unwrap_or("");
        out.insert(
            "detail".into(),
            json!(format!(
                "image {}{}{}",
                out["version"].as_str().unwrap_or(""),
                if note.is_empty() { String::new() } else { format!(" — {}", note) },
                if out["cli"] == json!(true) { " + CLI" } else { " (no terminal CLI)" }
            )),
        );
    } else if out["cli"] == json!(true) {
        out.insert("detail".into(), json!("terminal CLI only, no Docker image"));
    } else {
        out.insert("detail".into(), json!("not installed"));
    }
    Value::Object(out)
}

pub(crate) fn detect_radiance() -> Value {
    let mut out = Map::new();
    out.insert("installed".into(), json!(false));
    out.insert("image".into(), Value::Null);
    out.insert("version".into(), Value::Null);
    out.insert("detail".into(), json!(""));
    out.insert("containers".into(), json!([]));
    out.insert("installed_at".into(), Value::Null);
    if which("docker").is_none() {
        out.insert("detail".into(), json!("docker not found"));
        return Value::Object(out);
    }
    let (_, txt) = run_cmd(&["docker", "images", "stilldeadcode/radiance", "--format", "{{.Tag}}"], 10);
    let tags: Vec<String> = txt.trim().lines().filter(|l| !l.trim().is_empty()).map(String::from).collect();
    if !tags.is_empty() {
        out.insert("installed".into(), json!(true));
        out.insert("image".into(), json!("stilldeadcode/radiance"));
        // The image ID identifies the actually-pulled build — the tag is
        // 'latest', but the ID changes when Update pulls a newer build.
        let (_, txt) = run_cmd(&["docker", "images", "stilldeadcode/radiance", "--format", "{{.ID}}"], 10);
        let first = txt.trim().lines().next().map(str::to_string);
        let version = match &first {
            Some(id) => id.chars().take(8).collect::<String>(),
            None => tags[0].clone(),
        };
        out.insert("version".into(), json!(version));
        // The build this tag currently points at.
        let (_, txt) = run_cmd(&["docker", "images", "stilldeadcode/radiance", "--format", "{{.CreatedAt}}"], 10);
        let t = txt.trim();
        if !t.is_empty() {
            out.insert("installed_at".into(), iso_docker_created(t));
        }
    }
    let (_, txt) = run_cmd(&["docker", "ps", "-a", "--filter", "name=radiance", "--format", "{{.Names}}\t{{.Status}}"], 10);
    let mut containers: Vec<Value> = Vec::new();
    for line in txt.trim().lines().filter(|l| !l.trim().is_empty()) {
        let mut parts: Vec<String> = line.split('\t').map(String::from).collect();
        while parts.len() < 2 {
            parts.push(String::new());
        }
        containers.push(json!({
            "name": parts[0],
            "running": parts[1].contains("Up"),
            "status": parts[1].trim(),
        }));
    }
    out.insert("containers".into(), Value::Array(containers));
    if out["installed"] == json!(true) {
        out.insert("detail".into(), json!(format!("image {}", out["version"].as_str().unwrap_or(""))));
    } else {
        out.insert("detail".into(), json!("not installed"));
    }
    Value::Object(out)
}

// ---------------------------------------------------------------------------
// HTTP reachability (urllib.urlopen(...).status == 200)
// ---------------------------------------------------------------------------

/// GET http://127.0.0.1:<port><path> with a 3 s budget; true only on HTTP
/// 200. urllib raises on connect/timeout and on non-2xx alike, so callers
/// only ever learn 'reachable' vs not — a raw GET + status line is all the
/// probe needs (reqwest::blocking is not a feature we enable).
pub(crate) fn http_local_ok(port: u16, path: &str) -> bool {
    use std::io::{Read, Write};
    use std::net::{SocketAddr, TcpStream};
    use std::time::Duration;
    // Python's side of every caller is urlopen/requests — BOTH follow
    // 3xx with a Location header, so a 302 that lands on a 200 reads as
    // reachable there. Mirror the hop-following (urllib caps it at 10).
    let mut path = path.to_string();
    for _ in 0..=10 {
        let addr = SocketAddr::from(([127, 0, 0, 1], port));
        let Ok(mut s) = TcpStream::connect_timeout(&addr, Duration::from_secs(3)) else {
            return false;
        };
        let _ = s.set_read_timeout(Some(Duration::from_secs(3)));
        let _ = s.set_write_timeout(Some(Duration::from_secs(3)));
        let req = format!(
            "GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUser-Agent: Python-urllib/3.13\r\nAccept-Encoding: identity\r\nConnection: close\r\n\r\n"
        );
        if s.write_all(req.as_bytes()).is_err() {
            return false;
        }
        // Read the whole header block: Location may sit past the first 64 bytes.
        let mut buf = Vec::new();
        let mut chunk = [0u8; 4096];
        while buf.len() < 32 * 1024 {
            let n = s.read(&mut chunk).unwrap_or(0);
            if n == 0 {
                break;
            }
            buf.extend_from_slice(&chunk[..n]);
            if buf.windows(4).any(|w| w == b"\r\n\r\n") {
                break;
            }
        }
        let head = String::from_utf8_lossy(&buf).into_owned();
        let Some(status) = head.split_whitespace().nth(1).and_then(|s| s.parse::<u16>().ok()) else {
            return false;
        };
        if (200..300).contains(&status) {
            return true;
        }
        if !matches!(status, 301 | 302 | 303 | 307 | 308) {
            return false;
        }
        let Some(loc) = head
            .lines()
            .find_map(|l| match l.to_ascii_lowercase().starts_with("location:") {
                true => Some(l[9..].trim().to_string()),
                false => None,
            })
        else {
            return false;
        };
        // Same-origin only; a cross-host hop is where these probes stop.
        let loc = match loc.strip_prefix(&format!("http://127.0.0.1:{port}")) {
            Some(p) => p.to_string(),
            None => loc,
        };
        if !loc.starts_with('/') {
            return false;
        }
        path = loc;
    }
    false
}

// ---------------------------------------------------------------------------
// hermes / comfyui / lmstudio / unsloth / llamafactory / llamacpp / ollama
// ---------------------------------------------------------------------------

pub(crate) fn detect_hermes() -> Value {
    let mut out = Map::new();
    out.insert("installed".into(), json!(false));
    out.insert("version".into(), Value::Null);
    out.insert("webapp_enabled".into(), Value::Null);
    out.insert("webapp_reachable".into(), json!(false));
    out.insert("installed_at".into(), Value::Null);
    out.insert("detail".into(), json!(""));
    let Some(hermes) = hermes_bin() else { return Value::Object(out) };
    out.insert("installed".into(), json!(true));
    out.insert("installed_at".into(), iso_mtime(Path::new(&hermes)));
    let (_, txt) = run_cmd(&[&hermes, "--version"], 15);
    out.insert(
        "version".into(),
        re(r"Hermes Agent v([\d.]+)").captures(&txt).map(|c| json!(&c[1])).unwrap_or(Value::Null),
    );
    // webapp enabled in config.yaml?
    let cfg = hermes_root().join("config.yaml");
    if cfg.exists() {
        if let Ok(text) = std::fs::read_to_string(&cfg) {
            if let Some(c) = re(r"(?m)^\s*webapp:\s*\n\s*enabled:\s*(true|false)").captures(&text) {
                out.insert("webapp_enabled".into(), json!(&c[1] == "true"));
            }
        }
    }
    // webapp reachable?
    out.insert("webapp_reachable".into(), json!(http_local_ok(9120, "/")));
    Value::Object(out)
}

pub(crate) fn detect_comfyui(comfy_dir: &str) -> Value {
    // Bounded request path: this arg (the card's comfy_dir) decides which
    // checkout is probed and which .venv python later feeds git probes.
    let comfy_dir = PathBuf::from(bounded_path(comfy_dir, &expanduser("~/ComfyUI-plain"), "comfy_dir"));
    let mut out = Map::new();
    out.insert("installed".into(), json!(false));
    out.insert("dir".into(), json!(comfy_dir.display().to_string()));
    out.insert("version".into(), Value::Null);
    out.insert("installed_at".into(), Value::Null);
    out.insert("detail".into(), json!(""));
    if comfy_dir.exists() && comfy_dir.join("main.py").exists() {
        out.insert("installed".into(), json!(true));
        out.insert(
            "detail".into(),
            json!(if venv_python(&comfy_dir.join(".venv")).exists() { "venv ready" } else { "checkout present, no venv yet" }),
        );
        // Checkout version (changes on Update — git pull)
        if comfy_dir.join(".git").exists() {
            let dir = comfy_dir.display().to_string();
            let (_, vtxt) = run_cmd(&["git", "-C", &dir, "describe", "--tags", "--always"], 10);
            let v = vtxt.trim().to_string();
            if !v.is_empty() {
                out.insert("version".into(), json!(v));
            }
            // Last update = committer date of HEAD (moves on each git pull)
            let (_, cdt) = run_cmd(&["git", "-C", &dir, "log", "-1", "--format=%cI"], 10);
            let cdt = cdt.trim().to_string();
            if !cdt.is_empty() {
                out.insert("installed_at".into(), json!(cdt));
            }
        }
    } else {
        out.insert("detail".into(), json!(format!("no ComfyUI at {}", comfy_dir.display())));
    }
    Value::Object(out)
}

pub(crate) fn detect_lmstudio() -> Value {
    let home = home();
    let mut out = Map::new();
    out.insert("installed".into(), json!(false));
    out.insert("lms".into(), Value::Null);
    out.insert("version".into(), Value::Null);
    out.insert("detail".into(), json!(""));
    // lms CLI: PATH, then the official curl|bash location, then common AppImage / .deb spots
    let mut lms: Option<String> = which("lms").map(|p| p.to_string_lossy().into_owned());
    for cand in [
        home.join(".lmstudio").join("bin").join("lms"),
        home.join(".lmstudio").join("bin").join("lms.exe"),
        home.join("Applications").join("LM-Studio.AppImage"),
        home.join("Downloads").join("LM-Studio.AppImage"),
        home.join("LM-Studio.AppImage"),
    ] {
        if lms.is_none() && cand.exists() {
            lms = Some(cand.to_string_lossy().into_owned());
        }
    }
    if lms.is_none() && Path::new("/opt/LM Studio").is_dir() {
        lms = Some("/opt/LM Studio".into());
    }
    if let Some(lms) = lms {
        out.insert("installed".into(), json!(true));
        out.insert("lms".into(), json!(&lms));
        out.insert("installed_at".into(), iso_mtime(Path::new(&lms)));
        let is_cli = lms.ends_with("/lms") || lms == "lms" || lms.to_lowercase().ends_with("lms.exe");
        out.insert("detail".into(), json!(if is_cli { "lms CLI" } else { "AppImage / app dir" }));
        // CLI commit (changes with each app update). Only run it when lms is
        // actually a CLI — an AppImage path would launch the app, not print a version.
        if is_cli {
            let (_, vtxt) = run_cmd(&[&lms, "--version"], 10);
            let lmver = match re(r"(?i)commit:\s*([0-9a-f]{6,})").captures(&vtxt) {
                Some(c) => json!(&c[1]),
                None => {
                    let first = vtxt.trim().lines().next().map(str::to_string);
                    first.map(|f| json!(py_trunc(&f, 40))).unwrap_or(Value::Null)
                }
            };
            out.insert("version".into(), lmver);
        }
    } else {
        out.insert("detail".into(), json!("no LM Studio found (lms CLI, AppImage, /opt/LM Studio)"));
    }
    Value::Object(out)
}

/// Shared shape of the two Training Center engine probes (filesystem-only —
/// version from the dist-info dir name, installed_at from its mtime).
fn engine_venv_probe(
    dir: PathBuf,
    venv: PathBuf,
    cli_names: &[&str],
    pkg_prefix: &str,
) -> Value {
    // Literal venv/bin/<name> — traincenter installs this layout on every
    // platform (it is NOT pc.venv_bin, which would switch to Scripts\.exe).
    let mut cli: Option<PathBuf> = None;
    for name in cli_names {
        let c = venv.join("bin").join(*name);
        if c.exists() {
            cli = Some(c);
            break;
        }
    }
    let mut version: Value = Value::Null;
    let mut installed_at: Value = Value::Null;
    // dist-info of the package: version straight off the dir name.
    let infos: Vec<PathBuf> = site_packages(&venv)
        .into_iter()
        .flat_map(|sp| {
            std::fs::read_dir(&sp).map(|rd| rd.flatten().map(|e| e.path()).collect::<Vec<_>>()).unwrap_or_default()
        })
        .filter(|p| {
            p.file_name()
                .map(|n| n.to_string_lossy().starts_with(&format!("{pkg_prefix}-")) && n.to_string_lossy().ends_with(".dist-info"))
                .unwrap_or(false)
        })
        .collect();
    if let Some(first) = infos.first() {
        let name = first.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
        version = json!(&name[pkg_prefix.len() + 1..name.len() - ".dist-info".len()]);
        installed_at = iso_mtime(first);
    }
    let py = venv_python(&venv);
    let has_py = py.exists();
    let mut out = Map::new();
    out.insert("installed".into(), json!(has_py && cli.is_some()));
    out.insert("version".into(), version);
    out.insert("installed_at".into(), installed_at);
    out.insert("dir".into(), json!(dir.display().to_string()));
    out.insert("venv".into(), if has_py { json!(venv.display().to_string()) } else { Value::Null });
    out.insert(
        "detail".into(),
        json!(match cli {
            Some(c) => c.display().to_string(),
            None => format!("no venv at {}", venv.display()),
        }),
    );
    Value::Object(out)
}

fn env_path_or(name: &str, fallback: PathBuf) -> PathBuf {
    match std::env::var_os(name) {
        Some(v) if !v.is_empty() => PathBuf::from(expanduser(&v.to_string_lossy())),
        _ => fallback,
    }
}

pub(crate) fn detect_unsloth() -> Value {
    let unsloth_dir = env_path_or("UNSLOTH_CHECKOUT", home().join("unsloth"));
    let studio_home = env_path_or("UNSLOTH_STUDIO_HOME", unsloth_dir.join("studio"));
    engine_venv_probe(unsloth_dir, studio_home.join("unsloth_studio"), &["unsloth", "unsloth-studio"], "unsloth")
}

pub(crate) fn detect_llamafactory() -> Value {
    let lf_dir = env_path_or("LLAMAFACTORY_CHECKOUT", home().join("llama-factory"));
    engine_venv_probe(lf_dir.clone(), lf_dir.join(".venv"), &["llamafactory-cli"], "llamafactory")
}

pub(crate) fn detect_llamacpp() -> Value {
    let home = home();
    let cands = [
        home.join(".local").join("bin").join("llama-server"),
        home.join("llama.cpp").join("install").join("bin").join("llama-server"),
        home.join("llama.cpp").join("build").join("bin").join("llama-server"),
        PathBuf::from("/usr/local/bin/llama-server"),
        home.join("llama.cpp").join("bin").join("llama-server.exe"), // Windows installer
    ];
    let mut binary = cands.iter().find(|c| c.exists()).map(|c| c.display().to_string());
    if binary.is_none() {
        binary = which("llama-server").map(|p| p.to_string_lossy().into_owned());
    }
    let mut out = Map::new();
    out.insert("installed".into(), json!(false));
    out.insert("version".into(), Value::Null);
    out.insert("installed_at".into(), Value::Null);
    out.insert("detail".into(), json!(""));
    if let Some(binary) = binary {
        out.insert("installed".into(), json!(true));
        out.insert("detail".into(), json!(&binary));
        out.insert("installed_at".into(), iso_mtime(Path::new(&binary)));
        // The stamp sits in the install dir, and that dir is a parameter, not a
        // constant: install_llamacpp.ps1 writes .llama_cpp_version into -Dir and
        // the binary into Dir\bin, so an install pointed anywhere other than the
        // default had a version file the status path never looked at. Derive the
        // candidates from the binary we actually found, default location first.
        let b = PathBuf::from(&binary);
        let mut markers = vec![home.join("llama.cpp").join(".llama_cpp_version")];
        markers.push(b.parent().map(|p| p.to_path_buf()).unwrap_or_default().join(".llama_cpp_version"));
        markers.push(
            b.parent()
                .and_then(|p| p.parent())
                .map(|p| p.to_path_buf())
                .unwrap_or_default()
                .join(".llama_cpp_version"),
        );
        for marker in markers {
            if marker.exists() {
                // Python: read + first line; OSError/IndexError (empty file)
                // falls through to the next marker — the break sits inside the try.
                if let Some(first) = read_lossy(&marker).and_then(|t| t.trim().lines().next().map(str::to_string)) {
                    out.insert("version".into(), json!(py_trunc(&first, 60)));
                    break;
                }
            }
        }
        if cfg!(windows) {
            if out["version"] == Value::Null {
                // release zips unpack as llama-bNNNN-bin-win-<backend>-x64
                if let Some(c) = re(r"(?i)llama-(b\d+)-bin-win-").captures(&binary) {
                    out.insert("version".into(), json!(&c[1]));
                }
            }
            let warning = llamacpp_cuda_runtime_missing(&binary);
            if !warning.is_empty() {
                let d = out["detail"].as_str().unwrap_or("").to_string();
                out.insert("detail".into(), json!(format!("{d} — {warning}")));
            }
        }
    } else {
        out.insert("detail".into(), json!("no llama-server binary (native build or docker image)"));
    }
    Value::Object(out)
}

/// Windows: a CUDA build of llama.cpp ships the CUDA runtime as a separate
/// cudart-llama-bin-win-cuda-*.zip. Without cudart64_*.dll next to the exe
/// (or on PATH) ggml-cuda.dll does not load and llama-server silently runs
/// on the CPU ("Available devices: (none)"). Returns a warning or ''.
fn llamacpp_cuda_runtime_missing(binary: &str) -> String {
    let bin_dir = PathBuf::from(binary).parent().map(|p| p.to_path_buf()).unwrap_or_default();
    if !bin_dir.join("ggml-cuda.dll").exists() {
        return String::new();
    }
    // The DLL needs the runtime of ITS CUDA major (a cuda-12.4 build loads
    // cudart64_12.dll; a CUDA 13 toolkit on PATH does not help). The release
    // folder names it; the manager's own install dir does not, so any major.
    let major = re(r"(?i)cuda-(\d+)").captures(bin_dir.to_str().unwrap_or("")).map(|c| c[1].to_string()).unwrap_or_else(|| "*".into());
    let needed = [format!("cudart64_{major}.dll"), format!("cublas64_{major}.dll")];
    let mut dirs = vec![bin_dir];
    dirs.extend(
        std::env::var("PATH")
            .unwrap_or_default()
            .split(if cfg!(windows) { ';' } else { ':' })
            .filter(|p| !p.is_empty())
            .map(PathBuf::from),
    );
    let has = |name: &str| -> bool {
        dirs.iter().any(|d| {
            let Ok(rd) = std::fs::read_dir(d) else { return false };
            rd.flatten().any(|e| {
                let n = e.file_name().to_string_lossy().to_lowercase();
                if let Some((pre, post)) = name.split_once('*') {
                    n.starts_with(pre) && n.ends_with(post)
                } else {
                    n == name.to_lowercase()
                }
            })
        })
    };
    let missing: Vec<String> = needed.iter().filter(|n| !has(n)).cloned().collect();
    if missing.is_empty() {
        return String::new();
    }
    format!(
        "CUDA build without the CUDA runtime ({}): llama-server runs on the CPU. Update reinstalls it with the runtime.",
        missing.join(", ")
    )
}

pub(crate) fn detect_ollama() -> Value {
    let home = home();
    let localapp = std::env::var_os("LOCALAPPDATA").map(PathBuf::from).unwrap_or_else(|| home.clone());
    let cands = [
        home.join(".local").join("bin").join("ollama"),
        home.join("ollama").join("bin").join("ollama"),
        PathBuf::from("/usr/local/bin/ollama"),
        // Windows (winget / OllamaSetup.exe): a per-user install, visible
        // before the backend's PATH picks it up
        localapp.join("Programs").join("Ollama").join("ollama.exe"),
    ];
    let mut binary = cands.iter().find(|c| c.exists()).map(|c| c.display().to_string());
    if binary.is_none() {
        binary = which("ollama").map(|p| p.to_string_lossy().into_owned());
    }
    let mut out = Map::new();
    out.insert("installed".into(), json!(false));
    out.insert("version".into(), Value::Null);
    out.insert("installed_at".into(), Value::Null);
    out.insert("detail".into(), json!(""));
    if let Some(binary) = binary {
        out.insert("installed".into(), json!(true));
        out.insert("detail".into(), json!(&binary));
        out.insert("installed_at".into(), iso_mtime(Path::new(&binary)));
        let mut markers = vec![home.join("ollama").join(".version")];
        if let Ok(resolved) = PathBuf::from(&binary).canonicalize() {
            markers.push(resolved.parent().map(|p| p.to_path_buf()).unwrap_or_default().parent().map(|p| p.to_path_buf()).unwrap_or_default().join(".version"));
        }
        for marker in markers {
            if marker.exists() {
                // Python sets version then breaks unconditionally — the FIRST
                // existing marker wins even when it reads empty.
                if let Some(text) = read_lossy(&marker) {
                    let first = text.trim().lines().next().unwrap_or("");
                    out.insert("version".into(), json!(py_trunc(first, 60)));
                }
                break;
            }
        }
    } else {
        out.insert("detail".into(), json!("no ollama binary or docker image"));
    }
    Value::Object(out)
}

// ---------------------------------------------------------------------------
// media backend cards (localai / litellm in the status sweep; the whole
// slug set is served so the media poller tail can reuse it)
// ---------------------------------------------------------------------------

/// installer.py read-side lossy text (bytes -> String, invalid UTF-8 U+FFFD).
pub(crate) fn read_lossy(p: &Path) -> Option<String> {
    std::fs::read(p).ok().map(|b| String::from_utf8_lossy(&b).into_owned())
}

fn media_dir(slug: &str) -> PathBuf {
    // The generated table is the POSIX launcher set (F.1d; the Windows names
    // differ and are not ported — the Windows shell relays the whole status
    // route anyway, so this arm only has to compile and stand up straight).
    #[cfg(unix)]
    let table: &[(&str, &str)] = &MEDIA_BACKENDS;
    #[cfg(not(unix))]
    let table: &[(&str, &str)] = &[];
    let raw = table
        .iter()
        .find(|(s, _)| *s == slug)
        .map(|(_, d)| if d.is_empty() { format!("~/{}", slug) } else { d.to_string() })
        .unwrap_or_else(|| format!("~/{}", slug));
    PathBuf::from(expanduser(&raw))
}

pub(crate) fn localai_binary() -> PathBuf {
    // The LocalAI CLI for this platform. One name rule, used by the installer
    // card's detection AND the gallery 'models install' path.
    media_dir("localai").join(exe_name("local-ai"))
}

// ---------------------------------------------------------------------------
// version memo (installer._MEDIA_VER_MEMO + _LITELLM_PROXY_MEMO)
//
// Heavyweight Python CLIs (litellm imports the world: ~6s cold) make every
// status recompute crawl, and the version only changes when the launcher
// itself changes. Memo keyed by launcher path + mtime, disk-backed beside the
// other runtime state (config/cli_versions.json) so restarts don't repay the
// cold start. Same file, same shape as the Python side — both writers keep
// the other's keys.
// ---------------------------------------------------------------------------

fn ver_memo_file() -> PathBuf {
    let cfg_dir = std::env::var_os("LLM_MANAGER_CONFIG_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("config"));
    cfg_dir.join("cli_versions.json")
}

#[derive(Default)]
struct VerMemo {
    loaded: bool,
    // str(tell) -> (launcher mtime, parsed version)
    versions: HashMap<String, (f64, String)>,
    // str(exe) -> has-proxy
    proxy: HashMap<String, bool>,
}

fn ver_memo() -> &'static Mutex<VerMemo> {
    static M: OnceLock<Mutex<VerMemo>> = OnceLock::new();
    M.get_or_init(|| {
        let mut m = VerMemo::default();
        // _ver_memo_load + _proxy_memo_load (missing/garbled file = empty memo)
        if let Some(text) = read_lossy(&ver_memo_file()) {
            if let Ok(raw) = serde_json::from_str::<Value>(&text) {
                if let Some(vs) = raw.get("versions").and_then(|v| v.as_object()) {
                    for (k, v) in vs {
                        if let (Some(mt), Some(ver)) = (
                            v.get("mtime").and_then(|x| x.as_f64()),
                            v.get("version").and_then(|x| x.as_str()),
                        ) {
                            m.versions.entry(k.clone()).or_insert((mt, ver.to_string()));
                        }
                    }
                }
                if let Some(ps) = raw.get("proxy").and_then(|v| v.as_object()) {
                    for (k, ok) in ps {
                        if let Some(ok) = ok.as_bool() {
                            m.proxy.entry(k.clone()).or_insert(ok);
                        }
                    }
                }
            }
        }
        m.loaded = true;
        Mutex::new(m)
    })
}

fn ver_memo_save_locked(m: &VerMemo) {
    // One file, one writer shape: read the existing doc first so a concurrent
    // Python-side writer's keys are not dropped.
    let mut doc = read_lossy(&ver_memo_file())
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .unwrap_or_else(|| json!({}));
    if !doc.is_object() {
        doc = json!({});
    }
    let mut versions = Map::new();
    for (k, (mt, ver)) in &m.versions {
        versions.insert(k.clone(), json!({"mtime": mt, "version": ver}));
    }
    let mut proxy = Map::new();
    for (k, ok) in &m.proxy {
        proxy.insert(k.clone(), json!(ok));
    }
    doc["versions"] = Value::Object(versions);
    doc["proxy"] = Value::Object(proxy);
    let f = ver_memo_file();
    if let Some(parent) = f.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    let tmp = f.with_extension("tmp");
    if let Ok(text) = serde_json::to_string(&doc) {
        if std::fs::write(&tmp, text).is_ok() {
            let _ = std::fs::rename(&tmp, &f);
        }
    }
}

pub(crate) fn cli_version(tell: &Path, timeout_s: u64) -> Option<String> {
    let mt = tell.metadata().and_then(|m| m.modified()).ok().map(|t| {
        t.duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
    }).unwrap_or(0.0);
    let key = tell.display().to_string();
    {
        let guard = ver_memo().lock().unwrap();
        if let Some((h, ver)) = guard.versions.get(&key) {
            if *h == mt {
                return Some(ver.clone());
            }
        }
    }
    let mut ver: Option<String> = None;
    let ts = tell.display().to_string();
    let (rc, vtxt) = run_cmd(&[&ts, "--version"], timeout_s);
    let _ = rc; // the parse below is the judge, as in Python
    if let Some(c) = re(r"(\d+(?:\.\d+)+)").captures(&vtxt) {
        ver = Some(c[1].to_string());
    }
    if let Some(v) = &ver {
        // never cache a failed probe — a transient timeout must retry next time
        let mut guard = ver_memo().lock().unwrap();
        guard.versions.insert(key, (mt, v.clone()));
        ver_memo_save_locked(&guard);
    }
    ver
}

/// Whether a discovered launcher's interpreter can import litellm.proxy —
/// the proxy needs the [proxy] extras, bare `pip install litellm` cannot serve.
/// Checked once per path (the import is slow, like --version).
fn litellm_has_proxy(exe: &Path) -> bool {
    let key = exe.display().to_string();
    {
        let guard = ver_memo().lock().unwrap();
        if let Some(ok) = guard.proxy.get(&key) {
            return *ok;
        }
    }
    let mut ok = false;
    if cfg!(windows) {
        // Windows launchers are PE stubs, not shebang scripts, so the
        // interpreter is the Scripts-dir sibling.
        let py = exe.parent().map(|p| p.join("python.exe")).unwrap_or_default();
        if py.is_file() {
            let pys = py.display().to_string();
            ok = run_cmd(&[&pys, "-c", "import litellm.proxy"], 30).0 == 0;
        }
    } else {
        // absolute-shebang only: pip/venv launchers are, env-style ones we
        // cannot resolve reliably here.
        if let Some(text) = read_lossy(exe) {
            let shebang = text.lines().next().unwrap_or("").to_string();
            if let Some(rest) = shebang.strip_prefix("#!") {
                let parts: Vec<&str> = rest.trim().split_whitespace().collect();
                if parts.len() == 1 {
                    let py = parts[0];
                    if !py.is_empty() && Path::new(py).is_file() {
                        ok = run_cmd(&[py, "-c", "import litellm.proxy"], 30).0 == 0;
                    }
                }
            }
        }
    }
    let mut guard = ver_memo().lock().unwrap();
    guard.proxy.insert(key, ok);
    ver_memo_save_locked(&guard);
    ok
}

pub(crate) fn litellm_binary(d: &Path) -> Option<PathBuf> {
    // (launcher, vendored) for the LiteLLM gateway: vendored venv first, else
    // a verified system proxy. Vendored-ness is not part of the probe answer.
    let vendored = if cfg!(windows) {
        d.join("venv").join("Scripts").join("litellm.exe")
    } else {
        d.join("venv").join("bin").join("litellm")
    };
    if vendored.exists() {
        return Some(vendored);
    }
    let mut cands: Vec<PathBuf> = Vec::new();
    if let Some(w) = which("litellm") {
        cands.push(w);
    }
    if cfg!(windows) {
        // pip --user and python.org installs land in a versioned Scripts dir.
        for base in ["~/AppData/Local/Programs/Python", "~/AppData/Roaming/Python"] {
            let b = PathBuf::from(expanduser(base));
            if b.is_dir() {
                let mut hits: Vec<PathBuf> = std::fs::read_dir(&b)
                        .map(|rd| {
                            rd.flatten()
                                .filter_map(|e| {
                                    let p = e.path().join("Scripts").join("litellm.exe");
                                    p.is_file().then_some(p)
                                })
                                .collect()
                        })
                        .unwrap_or_default();
                hits.sort();
                cands.extend(hits);
            }
        }
    } else {
        for extra in ["~/.local/bin/litellm", "~/.pyenv/shims/litellm"] {
            let p = PathBuf::from(expanduser(extra));
            if p.exists() {
                cands.push(p);
            }
        }
    }
    let mut seen = std::collections::HashSet::new();
    for c in cands {
        let rp = c.canonicalize().unwrap_or_else(|_| c.clone());
        if !seen.insert(rp) {
            continue;
        }
        if litellm_has_proxy(&c) {
            return Some(c);
        }
    }
    None
}

pub(crate) fn detect_media_backend(slug: &str) -> Value {
    let d = media_dir(slug);
    let mut out = Map::new();
    out.insert("installed".into(), json!(false));
    out.insert("dir".into(), json!(d.display().to_string()));
    out.insert("version".into(), Value::Null);
    out.insert("detail".into(), json!(""));
    // Installed? per backend — each has its own tell.
    let mut tell: Option<PathBuf> = match slug {
        "invokeai" => Some(venv_bin(&d.join(".venv"), "invokeai-web")),
        "wangp" => Some(d.join("wgp.py")),
        "acestep" => Some(d.join(".venv").join("bin").join("acestep")),
        "diffrhythm" => Some(d.join("infer").join("infer.py")),
        "localai" => Some(localai_binary()),
        "litellm" => Some(d.join("venv").join("bin").join("litellm")), // replaced below
        "musicgpt" => Some(d.join("musicgpt")),
        "sglang" => Some(d.join(".venv").join("bin").join("sglang")),
        "tensorrt" => Some(d.join(".venv").join("bin").join("trtllm-serve")),
        "llamafile" => Some(d.join(exe_name("llamafile"))),
        _ => None,
    };
    if slug == "litellm" {
        // vendored venv OR a discovered system proxy (see litellm_binary)
        tell = litellm_binary(&d);
    }
    if slug == "koboldcpp" {
        // One .exe tells the whole story; only its name changes per platform.
        let names = [exe_name("koboldcpp"), exe_name("koboldcpp-nocuda")];
        tell = Some(
            names.iter().map(|n| d.join(n)).find(|p| p.exists()).unwrap_or_else(|| d.join(&names[0])),
        );
    }
    if slug == "basalt" {
        let exe = exe_name("basalt");
        let cand = d.join("bin").join(&exe);
        tell = Some(if cand.exists() { cand } else { d.join(&exe) });
    }
    if slug == "fugue" {
        let cand = d.join("fugue");
        tell = Some(if cand.exists() {
            cand
        } else {
            let mut imgs: Vec<PathBuf> = std::fs::read_dir(&d)
                .map(|rd| {
                    rd.flatten()
                        .map(|e| e.path())
                        .filter(|p| {
                            p.file_name()
                                .map(|n| {
                                    let n = n.to_string_lossy();
                                    n.starts_with("Fugue") && n.ends_with(".AppImage")
                                })
                                .unwrap_or(false)
                        })
                        .collect()
                })
                .unwrap_or_default();
            imgs.sort();
            imgs.pop().unwrap_or_default() // None when empty -> .exists() is false
        });
    }
    let Some(tell) = tell.filter(|t| !t.as_os_str().is_empty() && t.exists()) else {
        return Value::Object(out);
    };
    out.insert("installed".into(), json!(true));
    out.insert("detail".into(), json!(tell.display().to_string()));
    if slug == "litellm" {
        // version comes from the CLI itself (pip install, no git checkout);
        // memoized because litellm --version cold-starts ~6s
        out.insert("version".into(), cli_version(&tell, 25).map(|v| json!(v)).unwrap_or(Value::Null));
    }
    if cfg!(windows) {
        // Our installers record the release tag they downloaded, and the card
        // reads that instead of running the binary (koboldcpp.exe --help opens
        // its GUI; local-ai.exe / llamafile.exe are hundreds of MB per spawn).
        const WIN_VERSION_STAMPS: [(&str, &str); 3] = [
            ("koboldcpp", "koboldcpp.version"),
            ("localai", "local-ai.version"),
            ("llamafile", "llamafile.version"),
        ];
        if let Some((_, stamp)) = WIN_VERSION_STAMPS.iter().find(|(s, _)| *s == slug) {
            // .strip() or None — an empty stamp answers null, not a skip.
            let t = read_lossy(&d.join(stamp)).map(|t| t.trim().to_string()).filter(|t| !t.is_empty());
            out.insert("version".into(), t.map(|t| json!(t)).unwrap_or(Value::Null));
        }
    }
    if d.join(".git").exists() {
        let dir = d.display().to_string();
        let (_, vtxt) = run_cmd(&["git", "-C", &dir, "describe", "--tags", "--always"], 10);
        let v = vtxt.trim().to_string();
        out.insert("version".into(), if v.is_empty() { Value::Null } else { json!(v) });
    }
    Value::Object(out)
}

/// platform_compat.venv_bin: <venv>\Scripts\base.exe on Windows, <venv>/bin/base here.
fn venv_bin(venv_dir: &Path, base: &str) -> PathBuf {
    if cfg!(windows) {
        venv_dir.join("Scripts").join(format!("{base}.exe"))
    } else {
        venv_dir.join("bin").join(base)
    }
}

// ---------------------------------------------------------------------------
// Vendor support + 'in use' detection for ALL installer cards.
//
// MAIN_GPU_SUPPORT mirrors each project's hardware docs (Dec 2026), same
// yes/partial/no language as MEDIA_BACKENDS gpus. 'active' answers "which
// vendor stack is this install actually built/runs on" — detected from
// install artifacts only (torch wheel tag, CMake flags, bundled runtime dirs,
// binary names), with the host GPU vendor as fallback for installs that
// bundle every runtime (Ollama, LM Studio). Never guesses when unsure:
// active=None keeps the plain support chips.
// ---------------------------------------------------------------------------

const MAIN_GPU_SUPPORT: [(&str, [(&str, &str); 4]); 9] = [
    ("vllm", [("nvidia", "yes"), ("amd", "yes"), ("intel", "partial"), ("cpu", "partial")]),
    ("paiton", [("nvidia", "no"), ("amd", "yes"), ("intel", "no"), ("cpu", "no")]),
    ("paiton_docker", [("nvidia", "no"), ("amd", "yes"), ("intel", "no"), ("cpu", "no")]),
    ("radiance", [("nvidia", "no"), ("amd", "yes"), ("intel", "no"), ("cpu", "no")]),
    ("lmstudio", [("nvidia", "yes"), ("amd", "yes"), ("intel", "partial"), ("cpu", "partial")]),
    ("llamacpp", [("nvidia", "yes"), ("amd", "yes"), ("intel", "yes"), ("cpu", "yes")]),
    ("ollama", [("nvidia", "yes"), ("amd", "yes"), ("intel", "partial"), ("cpu", "partial")]),
    ("strata", [("nvidia", "yes"), ("amd", "yes"), ("intel", "yes"), ("cpu", "no")]),
    ("comfyui", [("nvidia", "yes"), ("amd", "yes"), ("intel", "yes"), ("cpu", "partial")]),
];

/// Host GPU vendor ('amd'|'nvidia'|'intel'|'unknown'), cached 60 s so the
/// 4 s status polls do not spawn rocm-smi/nvidia-smi every time.
pub(crate) fn host_gpu_vendor() -> String {
    static CACHE: OnceLock<Mutex<(f64, String)>> = OnceLock::new();
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);
    let mut c = CACHE.get_or_init(|| Mutex::new((0.0, "unknown".into()))).lock().unwrap();
    if now - c.0 > 60.0 {
        c.0 = now;
        c.1 = detect_system()
            .get("vendor")
            .and_then(|v| v.as_str())
            .unwrap_or("unknown")
            .to_string();
    }
    c.1.clone()
}

/// Vendor + stack version from a venv's torch/version.py (file read only,
/// no python spawn): __version__ carries +rocm6.4 / +cu128 / +xpu tags.
pub(crate) fn torch_stack(venv_path: &Path) -> Option<Value> {
    // POSIX venvs: lib/python3.12/site-packages. Windows venvs:
    // Lib\site-packages (no version dir).
    let mut paths: Vec<PathBuf> = Vec::new();
    if let Ok(rd) = std::fs::read_dir(venv_path.join("lib")) {
        for e in rd.flatten() {
            let n = e.file_name().to_string_lossy().to_string();
            if n.starts_with("python") {
                paths.push(e.path().join("site-packages").join("torch").join("version.py"));
            }
        }
    }
    paths.push(venv_path.join("Lib").join("site-packages").join("torch").join("version.py"));
    for vf in paths {
        let Some(txt) = read_lossy(&vf) else { continue };
        let Some(m) = re(r#"__version__\s*=\s*['"]([^'"]+)"#).captures(&txt) else { continue };
        let v = m[1].to_string();
        if let Some(mr) = re(r"\+rocm(\d+\.\d+)").captures(&v) {
            return Some(json!({"vendor": "amd", "stack": format!("ROCm {}", &mr[1])}));
        }
        if let Some(mc) = re(r"\+cu(\d{2,3})\b").captures(&v) {
            let c = &mc[1];
            return Some(json!({"vendor": "nvidia", "stack": format!("CUDA {}.{c}", &c[..c.len() - 1])}));
        }
        if v.contains("+xpu") {
            return Some(json!({"vendor": "intel", "stack": "XPU/IPEX"}));
        }
        return Some(json!({"vendor": "cpu", "stack": "CPU build"}));
    }
    None
}

/// Which GGML backend the llama.cpp build tree was compiled with.
fn llamacpp_stack() -> Option<Value> {
    let home = home();
    for cache in [
        home.join("llama.cpp").join("build").join("CMakeCache.txt"),
        home.join("llama.cpp").join("build").join("cuda").join("CMakeCache.txt"),
    ] {
        let Some(txt) = read_lossy(&cache) else { continue };
        let on = |flag: &str| txt.contains(&format!("{flag}:BOOL=ON"));
        if on("GGML_HIP") {
            return Some(json!({"vendor": "amd", "stack": "ROCm (HIP)"}));
        }
        if on("GGML_CUDA") {
            return Some(json!({"vendor": "nvidia", "stack": "CUDA (ggml)"}));
        }
        if on("GGML_VULKAN") {
            let v = host_gpu_vendor();
            let v = if ["amd", "intel", "nvidia"].contains(&v.as_str()) { v } else { "amd".into() };
            return Some(json!({"vendor": v, "stack": "Vulkan"}));
        }
        if on("GGML_SYCL") {
            return Some(json!({"vendor": "intel", "stack": "SYCL"}));
        }
        // First readable cache decides: no accelerator flag = CPU build.
        return Some(json!({"vendor": "cpu", "stack": "CPU build"}));
    }
    None
}

/// Ollama bundles runtimes as subdirs (rocm, cuda_v12, cuda_v13, ggml-cpu*).
/// Installed runtimes + the host GPU vendor decide which one is in use.
fn ollama_stack() -> Option<Value> {
    let home = home();
    let mut runtimes: Vec<&'static str> = Vec::new();
    macro_rules! add {
        ($v:expr) => {
            if !runtimes.contains(&$v) {
                runtimes.push($v);
            }
        };
    }
    for root in [
        home.join(".ollama").join("lib").join("ollama"),
        home.join("ollama").join("lib").join("ollama"),
        PathBuf::from("/usr/local/lib/ollama"),
        PathBuf::from("/usr/lib/ollama"),
    ] {
        let Ok(rd) = std::fs::read_dir(&root) else { continue };
        let names: Vec<String> = rd.flatten().map(|e| e.file_name().to_string_lossy().into_owned()).collect();
        if names.iter().any(|n| n.starts_with("rocm")) {
            add!("amd");
        }
        if names.iter().any(|n| n.starts_with("cuda_v")) {
            add!("nvidia");
        }
        if names.iter().any(|n| n.starts_with("ggml-cpu")) {
            add!("cpu");
        }
    }
    if runtimes.is_empty() {
        return None;
    }
    let v = host_gpu_vendor();
    // Python's fallback is next(iter(runtimes)) over a set — the tie order is
    // hash-dependent there; fixed (amd, nvidia, cpu) order is the stable
    // reading of the same rule.
    let pick = if runtimes.contains(&v.as_str()) && v != "cpu" {
        v.clone()
    } else if runtimes.contains(&"cpu") {
        "cpu".to_string()
    } else {
        ["amd", "nvidia", "cpu"].iter().find(|r| runtimes.contains(r)).unwrap_or(&"amd").to_string()
    };
    let label = match pick.as_str() {
        "amd" => "ROCm runtime",
        "nvidia" => "CUDA runtime",
        _ => "CPU runtime",
    };
    Some(json!({"vendor": pick, "stack": label}))
}

/// {'gpus': ..., 'active': {'vendor','stack'} | None} for a main tool.
/// det = that tool's detect_* output (used for version-derived stacks).
pub(crate) fn main_gpu_info(slug: &str, det: Option<&Value>) -> Option<Value> {
    let (_, chips) = MAIN_GPU_SUPPORT.iter().find(|(s, _)| *s == slug)?;
    let gpus = {
        let mut m = Map::new();
        for (k, v) in chips {
            m.insert((*k).to_string(), json!(*v));
        }
        Value::Object(m)
    };
    let mut active: Option<Value> = None;
    let detd = det.cloned().unwrap_or(Value::Null);
    let installed = detd.get("installed").and_then(|v| v.as_bool()).unwrap_or(false);
    if installed {
        let host = host_gpu_vendor();
        match slug {
            "vllm" => {
                if let Some(rv) = detd.get("rocm_version").and_then(|v| v.as_str()) {
                    active = Some(json!({"vendor": "amd", "stack": format!("ROCm {rv}")}));
                } else if let Some(cv) = detd.get("cuda_version").and_then(|v| v.as_str()) {
                    active = Some(json!({"vendor": "nvidia", "stack": format!("CUDA {cv}")}));
                }
            }
            "comfyui" => {
                let dir = detd.get("dir").and_then(|v| v.as_str()).filter(|s| !s.is_empty()).unwrap_or("~/ComfyUI-plain").to_string();
                active = torch_stack(&PathBuf::from(expanduser(&dir)).join(".venv"));
            }
            "llamacpp" => active = llamacpp_stack(),
            "ollama" => active = ollama_stack(),
            "paiton" => {
                let v = torch_stack(&PathBuf::from(expanduser("~/vllm-venv")));
                active = Some(v.unwrap_or_else(|| json!({"vendor": "amd", "stack": "ROCm kernels"})));
            }
            "paiton_docker" | "radiance" => {
                active = Some(json!({"vendor": "amd", "stack": "ROCm (docker image)"}));
            }
            "strata" => {
                let fam = detd.get("family_backend").and_then(|v| v.as_str()).unwrap_or("").to_string();
                let vmap = [("rocm", "amd"), ("sycl", "intel"), ("cuda", "nvidia")];
                let vendor = vmap.iter().find(|(k, _)| *k == fam).map(|(_, v)| *v).unwrap_or("amd");
                let family = detd.get("family").and_then(|v| v.as_str()).filter(|s| !s.is_empty()).unwrap_or("ROCm").to_string();
                active = Some(json!({"vendor": vendor, "stack": format!("{family} (docker image)")}));
            }
            "lmstudio" => {
                if ["amd", "nvidia", "intel"].contains(&host.as_str()) {
                    active = Some(json!({"vendor": &host, "stack": "bundled runtime"}));
                }
            }
            _ => {}
        }
    }
    Some(json!({"gpus": gpus, "active": active.unwrap_or(Value::Null)}))
}

// ---------------------------------------------------------------------------
// GuideLLM / Intelligence-benchmark engines (filesystem-only; the status
// poll runs every 5 s — a metadata import is cheaper than a pip show spawn)
// ---------------------------------------------------------------------------

pub(crate) fn engine_metadata_probe(venv: &str, pkg: &str, missing: &str) -> Value {
    let home = PathBuf::from(expanduser(venv));
    let mut out = Map::new();
    out.insert("installed".into(), json!(false));
    out.insert("venv".into(), json!(home.display().to_string()));
    out.insert("version".into(), Value::Null);
    out.insert("detail".into(), json!(""));
    let py = venv_python(&home);
    if !py.exists() {
        out.insert("detail".into(), json!(format!("no venv at {}", home.display())));
        return Value::Object(out);
    }
    let pys = py.display().to_string();
    let probe = format!("import importlib.metadata as m; print(m.version(\"{pkg}\"))");
    let (rc, txt) = run_cmd(&[&pys, "-c", &probe], 20);
    let ver = txt.trim().to_string();
    if rc == 0 && !ver.is_empty() && !ver.to_lowercase().contains("not found") {
        out.insert("installed".into(), json!(true));
        out.insert("version".into(), json!(ver));
        return Value::Object(out);
    }
    out.insert("detail".into(), json!(missing));
    Value::Object(out)
}

pub(crate) fn detect_guidellm(venv: &str) -> Value {
    let v = if venv.is_empty() { "~/guidellm-venv" } else { venv };
    engine_metadata_probe(v, "guidellm", "venv present but guidellm missing — re-run the install")
}

pub(crate) fn detect_intel_venv(venv: &str) -> Value {
    let v = if venv.is_empty() { "~/.eval-venv" } else { venv };
    engine_metadata_probe(v, "lm-eval", "venv present but lm-eval missing — re-run the install")
}

// ---------------------------------------------------------------------------
// OpenViking (Hermes long-term memory): server, embeddings, plugin, config
// ---------------------------------------------------------------------------

/// Python bool(x) for JSON values: null/false/0/""/[]/{} are falsy, rest true.
fn py_truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

/// GET http://127.0.0.1:<port><path> and parse the JSON body, 3 s budget;
/// None on connect failure, timeout, non-200, or non-JSON (urllib's
/// except-Exception arms all collapse to 'no answer').
fn http_local_json(port: u16, path: &str) -> Option<Value> {
    use std::io::{Read, Write};
    use std::net::{SocketAddr, TcpStream};
    use std::time::Duration;
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    let mut s = TcpStream::connect_timeout(&addr, Duration::from_secs(3)).ok()?;
    let _ = s.set_read_timeout(Some(Duration::from_secs(3)));
    let _ = s.set_write_timeout(Some(Duration::from_secs(3)));
    let req = format!(
        "GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUser-Agent: Python-urllib/3.13\r\nAccept-Encoding: identity\r\nConnection: close\r\n\r\n"
    );
    s.write_all(req.as_bytes()).ok()?;
    let mut buf = Vec::new();
    s.read_to_end(&mut buf).ok()?; // Connection: close -> EOF ends the body
    let text = String::from_utf8_lossy(&buf).into_owned();
    let (head, body) = text.split_once("\r\n\r\n")?;
    if !head.split_whitespace().nth(1).map_or(false, |s| s == "200") {
        return None;
    }
    serde_json::from_str(body.trim()).ok()
}

/// platform_compat.pid_alive: the pid exists and is not a zombie (a zombie
/// answers kill(0) but is already dead). /proc is the portable Linux read.
fn pid_alive(pid: u32) -> bool {
    if pid == 0 {
        return false;
    }
    match std::fs::read(format!("/proc/{pid}/stat")) {
        Ok(b) => {
            let s = String::from_utf8_lossy(&b);
            // '<comm>' may contain spaces — the state field follows the last ')'
            match s.rsplit_once(')') {
                Some((_, rest)) => {
                    let st = rest.trim().chars().next().unwrap_or('?');
                    st != 'Z'
                }
                None => true,
            }
        }
        Err(_) => false,
    }
}

const OPENVIKING_UNITS: [&str; 2] = ["openviking-server.service", "openviking-embed.service"];

fn openviking_unit_path(unit: &str) -> PathBuf {
    home().join(".config").join("systemd").join("user").join(unit)
}

/// True when the installer wrote its systemd units — where service mode lives.
pub(crate) fn openviking_units_installed() -> bool {
    OPENVIKING_UNITS.iter().any(|u| openviking_unit_path(u).exists())
}

/// True/False per unit, or None if the question cannot be asked (no systemd).
/// 'enabled' is what systemd reports, not what we last set.
fn openviking_autostart_state() -> Option<Vec<bool>> {
    if which("systemctl").is_none() {
        return None;
    }
    Some(
        OPENVIKING_UNITS
            .iter()
            .map(|u| {
                let (_, txt) = run_cmd(&["systemctl", "--user", "is-enabled", u], 10);
                txt.trim() == "enabled"
            })
            .collect(),
    )
}

fn openviking_state_file() -> PathBuf {
    home().join(".openviking").join("manager_mode.json")
}

fn openviking_pid_file() -> PathBuf {
    home().join(".openviking").join("manager_children.json")
}

/// 'service' | 'manager' — the owner the user asked for. With nothing
/// recorded, the default follows the host: units on disk means service; no
/// units but the package present means manager.
pub(crate) fn openviking_mode() -> &'static str {
    let mode = std::fs::read_to_string(openviking_state_file())
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .and_then(|v| v.get("mode").and_then(|m| m.as_str()).map(str::to_string))
        .unwrap_or_default();
    match mode.as_str() {
        "service" => "service",
        "manager" => "manager",
        _ => {
            if openviking_units_installed() {
                "service"
            } else {
                "manager"
            }
        }
    }
}

/// True if systemd is running any of the units right now (never remembered).
fn openviking_units_active() -> bool {
    if which("systemctl").is_none() {
        return false;
    }
    let (_, txt) = run_cmd(&["systemctl", "--user", "is-active", OPENVIKING_UNITS[0], OPENVIKING_UNITS[1]], 10);
    txt.split_whitespace().any(|w| w == "active")
}

fn openviking_pidfile_read() -> Vec<(String, u32)> {
    std::fs::read_to_string(openviking_pid_file())
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .map(|v| {
            v.as_object()
                .map(|m| {
                    m.iter()
                        .filter_map(|(k, pid)| pid.as_u64().map(|p| (k.clone(), p as u32)))
                        .collect()
                })
                .unwrap_or_default()
        })
        .unwrap_or_default()
}

/// Alive check. The Manager's own Popen handles are not visible to the shell
/// process — but the pid file (written by the backend) is, and that is the
/// same adoption path a backend restart uses. So: adopted children only here.
fn openviking_children_alive() -> bool {
    openviking_pidfile_read().iter().any(|(_, pid)| pid_alive(*pid))
}

/// 'service' | 'manager' | 'both' | 'none' — detected from the live side.
pub(crate) fn openviking_owner() -> &'static str {
    let svc = openviking_units_active();
    let kids = openviking_children_alive();
    match (svc, kids) {
        (true, true) => "both",
        (true, false) => "service",
        (false, true) => "manager",
        _ => "none",
    }
}

/// Value of `memory: provider:` in a profile's config.yaml (line-based, no
/// YAML dep — mirrors installer._hermes_memory_provider exactly).
pub(crate) fn hermes_memory_provider(profile: &str) -> Option<String> {
    let (h, _) = hermes_profile_home(profile).ok()?;
    let cfg = h.join("config.yaml");
    if !cfg.exists() {
        return None;
    }
    let lines: Vec<String> = std::fs::read_to_string(&cfg).ok()?.lines().map(str::to_string).collect();
    let n = lines.len();
    let mut i = 0;
    while i < n {
        if re(r"^memory:\s*$").is_match(&lines[i]) {
            let mut j = i + 1;
            while j < n {
                if re(r"^\S").is_match(&lines[j]) && !lines[j].trim_start().starts_with('#') {
                    break; // real top-level key — end of the memory block
                }
                if let Some(m) = re(r"^  provider:\s*(\S+)").captures(&lines[j]) {
                    let v = m[1].trim_matches('"').trim_matches('\'').to_string();
                    return Some(v);
                }
                j += 1;
            }
            return None;
        }
        i += 1;
    }
    None
}

/// Shared profile enumeration for the two *_profiles probes: 'default' lives
/// at the root (if config.yaml is there); the rest under profiles/<name>.
fn hermes_profile_candidates() -> Vec<(String, PathBuf)> {
    let root = hermes_root();
    let mut candidates: Vec<(String, PathBuf)> = Vec::new();
    if root.join("config.yaml").exists() {
        candidates.push(("default".into(), root.clone()));
    }
    let pdir = root.join("profiles");
    if pdir.is_dir() {
        let mut dirs: Vec<(String, PathBuf)> = std::fs::read_dir(&pdir)
            .map(|rd| {
                rd.flatten()
                    .map(|e| (e.file_name().to_string_lossy().into_owned(), e.path()))
                    .filter(|(_, p)| p.is_dir() && !p.file_name().map(|n| n.to_string_lossy().starts_with('.')).unwrap_or(false))
                    .collect()
            })
            .unwrap_or_default();
        dirs.sort_by(|a, b| a.0.cmp(&b.0));
        candidates.extend(dirs);
    }
    candidates
}

fn sticky_default_profile() -> String {
    std::fs::read_to_string(hermes_root().join("active_profile"))
        .map(|t| t.trim().to_string())
        .unwrap_or_default()
}

pub(crate) fn detect_openviking(profile: &str) -> Value {
    let (home_dir, name) = hermes_profile_home(profile).unwrap_or_else(|_| (hermes_root(), "default".into()));
    let mut out = Map::new();
    out.insert("installed".into(), json!(false));
    out.insert("server".into(), json!(false));
    out.insert("server_version".into(), Value::Null);
    out.insert("embed".into(), json!(false));
    out.insert("plugin".into(), json!(false));
    out.insert("hermes_configured".into(), json!(false));
    out.insert("autostart".into(), Value::Null);
    out.insert("mode".into(), Value::Null);
    out.insert("owner".into(), Value::Null);
    out.insert("reboot".into(), Value::Null);
    out.insert("service_available".into(), json!(false));
    out.insert("profile".into(), json!(&name));
    out.insert("installed_at".into(), Value::Null);
    out.insert("detail".into(), json!(""));
    // OpenViking server health (:1934)
    if let Some(data) = http_local_json(1934, "/health") {
        out.insert("server".into(), json!(py_truthy(data.get("healthy"))));
        out.insert("server_version".into(), data.get("version").cloned().unwrap_or(Value::Null));
    }
    // Embedding service health (:8091)
    if let Some(data) = http_local_json(8091, "/health") {
        out.insert("embed".into(), json!(py_truthy(data.get("ready"))));
    }
    // 'Up right now' and 'up after a reboot' are different questions; only
    // answerable where there is a service manager to ask.
    if let Some(units) = openviking_autostart_state() {
        out.insert("autostart".into(), json!(units.iter().all(|v| *v)));
    }
    let mode = openviking_mode();
    let owner = openviking_owner();
    out.insert("mode".into(), json!(mode));
    out.insert("owner".into(), json!(owner));
    out.insert("service_available".into(), json!(openviking_units_installed()));
    // reboot is a promise about the owner the user CHOSE.
    let reboot = if mode == "manager" {
        let r = if owner == "manager" || owner == "none" { "manager" } else { "mixed" };
        if r == "manager" && cfg!(windows) {
            // The Manager's own logon task is what brings Viking back here.
            // (win_task_states is not ported — Windows scope, see windows-port-scope.md.)
            let _ = &r;
        }
        r
    } else if owner == "manager" {
        "mixed" // a child is running while service mode is asked for
    } else if out["autostart"] == json!(true) {
        "service"
    } else if out["autostart"] == json!(false) {
        "off"
    } else {
        "unknown"
    };
    out.insert("reboot".into(), json!(reboot));
    // Hermes plugin (per-profile: each profile installs its own copy)
    out.insert("plugin".into(), json!(home_dir.join("plugins").join("openviking").join("__init__.py").exists()));
    // Hermes memory provider (per-profile config)
    let provider = hermes_memory_provider(profile);
    out.insert("hermes_configured".into(), json!(provider.as_deref() == Some("openviking")));
    // When the server package was last installed/updated (its own venv).
    let mut venv_present = false;
    let venv = home().join(".openviking").join("venv");
    let mut infos: Vec<PathBuf> = Vec::new();
    if cfg!(windows) {
        let sp = venv.join("Lib").join("site-packages");
        if sp.is_dir() {
            infos.extend(
                std::fs::read_dir(&sp).into_iter().flatten().flatten()
                    .map(|e| e.path())
                    .filter(|p| {
                        p.file_name().map(|n| {
                            let n = n.to_string_lossy();
                            n.starts_with("openviking-") && n.ends_with(".dist-info")
                        })
                        .unwrap_or(false)
                    }),
            );
        }
    } else {
        if let Ok(rd) = std::fs::read_dir(venv.join("lib")) {
            for e in rd.flatten() {
                let n = e.file_name().to_string_lossy().to_string();
                if n.starts_with("python") {
                    let sp = e.path().join("site-packages");
                    if sp.is_dir() {
                        infos.extend(
                            std::fs::read_dir(&sp).into_iter().flatten().flatten()
                                .map(|x| x.path())
                                .filter(|p| {
                                    p.file_name().map(|nm| {
                                        let nm = nm.to_string_lossy();
                                        nm.starts_with("openviking-") && nm.ends_with(".dist-info")
                                    })
                                    .unwrap_or(false)
                                }),
                        );
                    }
                }
            }
        }
    }
    infos.sort_by_key(|p| p.metadata().and_then(|m| m.modified()).ok());
    if let Some(last) = infos.last() {
        out.insert("installed_at".into(), iso_mtime(last));
        venv_present = true;
    }
    // 'installed' must survive the card's Stop toggle: venv on disk is the
    // install evidence; server health is the RUN state shown separately.
    let server = out["server"] == json!(true);
    out.insert("running".into(), json!(server));
    let wired_here = out["plugin"] == json!(true) && out["hermes_configured"] == json!(true);
    let wired_any: Vec<String> = if wired_here {
        Vec::new()
    } else {
        detect_openviking_profiles()
            .as_array()
            .cloned()
            .unwrap_or_default()
            .into_iter()
            .filter(|p| p["plugin"] == json!(true) && p["configured"] == json!(true))
            .filter_map(|p| p["id"].as_str().map(str::to_string))
            .collect()
    };
    out.insert("installed".into(), json!((server || venv_present) && (wired_here || !wired_any.is_empty())));
    if out["installed"] != json!(true) {
        let mut missing: Vec<&str> = Vec::new();
        if !(server || venv_present) {
            missing.push("server");
        }
        if out["plugin"] != json!(true) {
            missing.push("Hermes plugin");
        }
        if out["hermes_configured"] != json!(true) {
            missing.push("Hermes memory config");
        }
        let d = if missing.is_empty() { String::new() } else { format!("missing: {}", missing.join(", ")) };
        out.insert("detail".into(), json!(d));
    } else if !wired_any.is_empty() {
        let shown: Vec<&str> = wired_any.iter().map(String::as_str).take(4).collect();
        out.insert("detail".into(), json!(format!("not wired on '{}'; active on: {}", name, shown.join(", "))));
    }
    Value::Object(out)
}

pub(crate) fn detect_openviking_profiles() -> Value {
    let sticky = sticky_default_profile();
    let arr: Vec<Value> = hermes_profile_candidates()
        .into_iter()
        .map(|(name, h)| {
            json!({
                "id": name,
                "plugin": h.join("plugins").join("openviking").join("__init__.py").exists(),
                "configured": hermes_memory_provider(&name).as_deref() == Some("openviking"),
                "is_default": name == (if sticky.is_empty() { "default".to_string() } else { sticky.clone() }),
            })
        })
        .collect();
    Value::Array(arr)
}

// ---------------------------------------------------------------------------
// Hermes-VCC (instant context compaction) state
// ---------------------------------------------------------------------------

/// VCC state for one profile home dir (filesystem-only, no CLI spawn).
/// Plugin dir under <home>/plugins (version from its plugin.yaml), engine
/// from context.engine in config.yaml (absent -> 'compressor', the stock
/// engine).
fn detect_vcc_home(home: &Path) -> Value {
    let mut out = Map::new();
    out.insert("installed".into(), json!(false));
    out.insert("version".into(), Value::Null);
    out.insert("engine".into(), Value::Null);
    let plugins = home.join("plugins");
    if plugins.is_dir() {
        let mut dirs: Vec<PathBuf> = std::fs::read_dir(&plugins)
            .map(|rd| rd.flatten().map(|e| e.path()).collect())
            .unwrap_or_default();
        dirs.sort_by_key(|p| p.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default());
        for d in dirs {
            if d.is_dir() && d.file_name().map(|n| n.to_string_lossy().to_lowercase().contains("vcc")).unwrap_or(false) {
                let manifest = d.join("plugin.yaml");
                if manifest.exists() {
                    out.insert("installed".into(), json!(true));
                    // str(m.get('version') or '') or None
                    if let Some(txt) = read_lossy(&manifest) {
                        if let Ok(y) = serde_yaml::from_str::<Value>(&txt) {
                            let v = match y.get("version") {
                                Some(Value::Null) | None => String::new(),
                                Some(Value::String(s)) => s.clone(),
                                Some(other) => other.to_string(),
                            };
                            if !v.is_empty() {
                                out.insert("version".into(), json!(v));
                            }
                        }
                    }
                }
                break; // Python breaks on the first vcc-named dir, manifest or not
            }
        }
    }
    let cfg = home.join("config.yaml");
    if cfg.exists() {
        if let Some(txt) = read_lossy(&cfg) {
            if let Ok(y) = serde_yaml::from_str::<Value>(&txt) {
                if let Some(ctx) = y.get("context") {
                    if ctx.is_object() {
                        let engine = ctx.get("engine").filter(|e| py_truthy(Some(e))).map(|e| e.clone());
                        out.insert("engine".into(), engine.unwrap_or_else(|| json!("compressor")));
                    }
                }
            }
        }
    }
    Value::Object(out)
}

pub(crate) fn detect_vcc(profile: &str) -> Value {
    let (home_dir, name) = hermes_profile_home(profile).unwrap_or_else(|_| (hermes_root(), "default".into()));
    let mut out = match detect_vcc_home(&home_dir) {
        Value::Object(m) => m,
        _ => Map::new(),
    };
    out.insert("profile".into(), json!(&name));
    out.insert("hermes".into(), json!(hermes_bin().is_some()));
    let detail = if out["installed"] == json!(true) { String::new() } else { format!("plugin not found in {}", home_dir.join("plugins").display()) };
    out.insert("detail".into(), json!(detail));
    Value::Object(out)
}

pub(crate) fn detect_vcc_profiles() -> Value {
    let sticky = sticky_default_profile();
    let arr: Vec<Value> = hermes_profile_candidates()
        .into_iter()
        .map(|(name, h)| {
            let mut state = match detect_vcc_home(&h) {
                Value::Object(m) => m,
                _ => Map::new(),
            };
            state.insert("id".into(), json!(&name));
            state.insert("is_default".into(), json!(name == (if sticky.is_empty() { "default".to_string() } else { sticky.clone() })));
            Value::Object(state)
        })
        .collect();
    Value::Array(arr)
}

/// app.py:_service_profile_map — service key -> Hermes profile name (same
/// naming as the per-card rules), for UIs that follow the active service card.
pub(crate) fn service_profiles() -> Value {
    let mut out = Map::new();
    if let Some(services) = crate::config_read::services() {
        if let Some(map) = services.as_object() {
            for (k, s) in map {
                let p = crate::hermes_card::hermes_profile_for_service(k, s);
                if !p.is_empty() {
                    out.insert(k.clone(), json!(p));
                }
            }
        }
    }
    Value::Object(out)
}

// ---------------------------------------------------------------------------
// The status snapshot: all tool detections + GPU support matrix.
//
// The probes are independent subprocess/`which` calls — ~2.7 s serial, so
// the Python side runs them on a 12-worker ThreadPoolExecutor and wall time
// collapses to the slowest probe. Same here: one std thread per task; the
// first failing task aborts the whole snapshot (Python: first exception from
// f.result() propagates as the route error).
// ---------------------------------------------------------------------------

pub(crate) fn installer_status_snapshot(
    venv: &str,
    comfy_dir: &str,
    tools_venv: &str,
    vcc_profile: &str,
    ov_profile: &str,
    guidellm_venv: &str,
    intel_venv: &str,
) -> Value {
    let venv = venv.to_string();
    let comfy_dir = comfy_dir.to_string();
    let tools_venv = tools_venv.to_string();
    let vcc_profile = vcc_profile.to_string();
    let ov_profile = ov_profile.to_string();
    let guidellm_venv = guidellm_venv.to_string();
    let intel_venv = intel_venv.to_string();

    // Task list in the Python dict's order — that order IS the response key
    // order for the non-merged keys (flask sorts at serialization, but
    // keep it identical anyway: the parity test re-checks key sets).
    let names: &[&str] = &[
        "system", "docker", "vllm", "paiton", "qwen", "qwen_tools", "codex", "aider",
        "opencode", "openclaw", "localai", "litellm", "openhands", "paiton_docker",
        "strata", "radiance", "hermes", "comfyui", "lmstudio", "llamacpp", "unsloth",
        "llamafactory", "ollama", "guidellm", "intel", "openviking", "openviking_profiles",
        "searxng", "vcc", "vcc_profiles", "service_profiles",
    ];
    let tasks: Vec<Box<dyn FnOnce() -> Value + Send>> = vec![
        Box::new(|| detect_system()),
        Box::new(|| detect_docker()),
        Box::new({ let v = venv.clone(); move || detect_vllm(&v) }),
        Box::new({ let v = venv.clone(); move || detect_paiton(&v) }),
        Box::new({ let v = venv.clone(); move || detect_qwen(&v) }),
        Box::new({ let v = tools_venv.clone(); move || detect_qwen(&v) }),
        Box::new(|| detect_codex()),
        Box::new(|| detect_aider()),
        Box::new(|| detect_opencode()),
        Box::new(|| detect_openclaw()),
        Box::new(|| detect_media_backend("localai")),
        Box::new(|| detect_media_backend("litellm")),
        Box::new(|| detect_openhands()),
        Box::new(|| detect_paiton_docker()),
        Box::new(|| detect_strata()),
        Box::new(|| detect_radiance()),
        Box::new(|| detect_hermes()),
        Box::new({ let d = comfy_dir.clone(); move || detect_comfyui(&d) }),
        Box::new(|| detect_lmstudio()),
        Box::new(|| detect_llamacpp()),
        Box::new(|| detect_unsloth()),
        Box::new(|| detect_llamafactory()),
        Box::new(|| detect_ollama()),
        Box::new({ let v = guidellm_venv.clone(); move || detect_guidellm(&v) }),
        Box::new({ let v = intel_venv.clone(); move || detect_intel_venv(&v) }),
        Box::new({ let p = ov_profile.clone(); move || detect_openviking(&p) }),
        Box::new(|| detect_openviking_profiles()),
        Box::new(|| crate::searxng::detect()),
        Box::new({ let p = vcc_profile.clone(); move || detect_vcc(&p) }),
        Box::new(|| detect_vcc_profiles()),
        Box::new(|| service_profiles()),
    ];

    let vals: Vec<Value> = std::thread::scope(|s| {
        let handles: Vec<_> = tasks.into_iter().map(|f| s.spawn(f)).collect();
        handles.into_iter().map(|h| h.join().expect("probe task panicked")).collect()
    });

    let mut all = Map::new();
    for (name, val) in names.iter().zip(vals) {
        all.insert((*name).to_string(), val);
    }
    // Merge the profile sweeps into their parent probe, then drop the
    // standalone keys (the Python snapshot's response shape).
    if let (Some(mut ov), Some(profs)) = (
        all.remove("openviking").and_then(|v| v.as_object().cloned()),
        all.remove("openviking_profiles"),
    ) {
        ov.insert("profiles".into(), profs);
        all.insert("openviking".into(), Value::Object(ov));
    }
    if let Some(mut vc) = all.remove("vcc").and_then(|v| v.as_object().cloned()) {
        vc.insert("profiles".into(), all.remove("vcc_profiles").unwrap_or(Value::Null));
        vc.insert("service_profiles".into(), all.remove("service_profiles").unwrap_or(Value::Null));
        all.insert("vcc".into(), Value::Object(vc));
    }
    let mut data = Map::new();
    for name in names {
        if name.ends_with("_profiles") || *name == "service_profiles" {
            continue;
        }
        if let Some(v) = all.remove(*name) {
            data.insert((*name).to_string(), v);
        }
    }
    // Vendor chips for the main installer cards: support matrix + which stack
    // an installed tool actually runs on.
    for slug in ["vllm", "paiton", "paiton_docker", "strata", "radiance", "lmstudio", "llamacpp", "ollama", "comfyui"] {
        if let Some(info) = main_gpu_info(slug, data.get(slug)) {
            if let (Some(dst), Value::Object(src)) = (data.get_mut(slug), info) {
                if let Some(dsto) = dst.as_object_mut() {
                    for (k, v) in src {
                        dsto.insert(k, v);
                    }
                }
            }
        }
    }
    Value::Object(data)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn iso_docker_created_handles_docker_format() {
        // py: created[:26].strip() -> strptime('%Y-%m-%d %H:%M:%S %z')
        // (the space before the offset is part of the format)
        assert_eq!(
            iso_docker_created("2026-12-25 12:27:54 -0700 MST"),
            json!("2026-12-25T12:27:54-07:00")
        );
        assert_eq!(iso_docker_created(""), Value::Null);
        assert_eq!(iso_docker_created("Dec 25 2026"), Value::Null);
    }
}
