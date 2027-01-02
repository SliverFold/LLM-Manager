//! Phase D.16: the Hermes card's three GETs, answered by the shell.
//!
//!   GET /api/hermes/profiles   the profile table (size, sessions, orphan flags, VCC engine)
//!   GET /api/theme/hermes      available skins + the active skin per profile
//!   GET /api/hermes/desktop    is Hermes Desktop installed / built / running
//!
//! Like D.15, every value here is a fact about THIS machine: ~/.hermes trees,
//! ~/.local/share, the .desktop launcher, the process table, and two local
//! CLIs (`hermes skin list`, `lms ls --json`) that the Python side already
//! spawns the same way — so the shell reads the same inputs and answers the
//! same bytes, with no help from Flask.
//!
//! Mirrored from installer.py / app.py with the incidental shapes kept:
//! * `hermes_root()` = HERMES_HOME, else (%LOCALAPPDATA%/hermes when it has a
//!   config.yaml — Windows only), else ~/.hermes. But `detect_hermes_desktop`
//!   deliberately does NOT use it: its packaged-app probe is hardcoded to
//!   `Path.home()/.hermes/hermes-agent/...` in installer.py, so the mirror
//!   keeps that literal (a pinned HERMES_HOME moves the profile table, not
//!   that probe).
//! * `sorted(pdir.iterdir())` — same parent, so sorting by file name is the
//!   same order Python produces; dot-directories are kept for skins/active
//!   (`_hermes_profile_homes` filters nothing) and dropped for the profile
//!   table and the VCC scan (`not d.name.startswith('.')`).
//! * `_profile_size_bytes` uses os.walk (followlinks=False) + lstat: a
//!   symlink-to-dir is listed but neither descended into NOR summed, a
//!   symlink-to-file contributes the LINK's size, and a broken symlink
//!   contributes its size too (lstat succeeds on the link itself).
//! * sessions = `SELECT COUNT(*) FROM sessions` on <home>/state.db opened
//!   read-only; absent file, missing table, locked db, anything -> 0.
//! * `live` is decided by the SAME mapping app.py uses (`_hermes_profile_for_service`
//!   over every card, plus the `hermes_profile` claim in cloud.json),
//!   including the LM Studio branch that shells out to `lms ls --json` for the
//!   real GGUF file name and falls back to the slug of the card's model when
//!   that CLI is missing or says nothing useful.
//! * The desktop "running" probe: Python runs `ps -eo args`; the shell reads
//!   /proc/*/cmdline, which is the same argv joined by single spaces, minus
//!   the `ps` line Python has to skip.
//!
//! Caching parity (behaviour, not bytes): app.py caches the profile table for
//! 30 s keyed on in-memory job counts, and the skin list for an hour. The
//! shell has no job table, so its 30 s window is keyed on the mtimes of the
//! things the payload actually reads (services.json, cloud.json, every
//! profile dir and state.db) — the payload only goes stale while nothing on
//! disk changed. The skin list keeps the plain hour.
//!
//! Windows relays all three: the desktop branch reads MSIX packages and
//! PowerShell probes the shell does not have yet, exactly like D.15's
//! firewall branches.

// On the Windows target every route in this module relays (the .exe is not
// deployed), so the machine-reading helpers below are legitimately unused.
#![cfg_attr(windows, allow(dead_code))]

use std::collections::{HashMap, HashSet};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

use axum::extract::{Request, State};
use axum::response::Response;
use serde_json::{Map, Value};

use crate::config_read::{paths, services};
// Every caller that builds a response is itself cfg(not(windows)); the Windows
// arms relay, so json_response would be an unused import there.
#[cfg(not(windows))]
use crate::config_read::json_response;
use crate::home_logs::home_dir;
use crate::proxy;
use crate::wall;

// ---- the Hermes home and its profiles ------------------------------------

/// installer.hermes_root — the seam every hermes site resolves through.
pub fn hermes_root() -> Option<PathBuf> {
    if let Some(v) = std::env::var_os("HERMES_HOME") {
        if !v.as_os_str().is_empty() {
            return Some(PathBuf::from(v));
        }
    }
    #[cfg(windows)]
    {
        if let Some(lad) = std::env::var_os("LOCALAPPDATA") {
            let cand = PathBuf::from(lad).join("hermes");
            if cand.join("config.yaml").exists() {
                return Some(cand);
            }
        }
    }
    Some(home_dir()?.join(".hermes"))
}

/// app.py:_hermes_profile_homes — the root home plus EVERY dir under
/// profiles/ (no dot filter; the callers that want one apply it themselves).
pub(crate) fn profile_homes(root: &Path) -> Vec<PathBuf> {
    let mut homes = vec![root.to_path_buf()];
    let pdir = root.join("profiles");
    if let Ok(rd) = std::fs::read_dir(&pdir) {
        let mut dirs: Vec<PathBuf> = rd
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.is_dir())
            .collect();
        dirs.sort_by(|a, b| a.file_name().cmp(&b.file_name()));
        homes.extend(dirs);
    }
    homes
}

/// app.py:_profile_name — 'default' for the root home, the dir name below it.
fn profile_name(root: &Path, home: &Path) -> String {
    if home == root {
        "default".to_string()
    } else {
        home.file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default()
    }
}

/// installer._profile_slug — lowercase, `.` extension stripped, runs of
/// anything outside [a-z0-9_] collapsed to one hyphen, trimmed, 64 chars.
fn profile_slug(name: &str) -> String {
    let mut s = name.trim().to_lowercase();
    for ext in [".gguf", ".safetensors", ".bin"] {
        if s.ends_with(ext) {
            s.truncate(s.len() - ext.len());
            break;
        }
    }
    let re_bad = regex::Regex::new(r"[^a-z0-9_]+").expect("regex");
    let re_run = regex::Regex::new(r"-+").expect("regex");
    s = re_bad.replace_all(&s, "-").into_owned();
    s = re_run.replace_all(&s, "-").into_owned();
    let s = s.trim_matches('-');
    s.chars().take(64).collect()
}

/// app.py:_hermes_profile_for_service — one Hermes profile per service card.
/// '' means "the active/default profile" and contributes nothing to the live
/// set (app.py only adds non-empty names).
pub(crate) fn hermes_profile_for_service(key: &str, svc: &Value) -> String {
    if key == "big" || key == "paiton_qwen3_8_27b_big_brain" {
        return String::new();
    }
    let loader = svc.get("loader").and_then(Value::as_str).unwrap_or("");
    let model = svc.get("model").and_then(Value::as_str).unwrap_or("");
    // LM Studio cards are named by the GGUF file the engine actually holds,
    // which `lms ls --json` reports; when that CLI is absent or does not know
    // the model, app.py falls through to the prefix/slug rules below.
    if loader == "lmstudio" && !model.is_empty() {
        if let Some(full) = lms_model_full_filename(model) {
            return profile_slug(&full);
        }
    }
    for prefix in ["strata_", "paiton_", "vllm_", "radiance_"] {
        if let Some(rest) = key.strip_prefix(prefix) {
            let bare = match prefix {
                "strata_" => "strata-",
                "paiton_" => "paiton-",
                "vllm_" => "vllm-",
                _ => "radiance-",
            };
            return format!("{bare}{}", rest.replace('_', "-"));
        }
    }
    if let Some(rest) = key.strip_prefix("llama_cpp_") {
        // One profile per card: a llama.cpp card and an LM Studio card on the
        // same .gguf must not share a profile (app.py's Dec-7 comment).
        let src = if model.is_empty() { rest } else { model };
        return format!("llama-cpp-{}", profile_slug(src));
    }
    if !model.is_empty() {
        return profile_slug(model);
    }
    profile_slug(key)
}

/// loaders/lmstudio.py:LMStudioLoader._model_full_filename — the display
/// name + quantisation turned back into the GGUF file name.
fn lms_model_full_filename(model: &str) -> Option<String> {
    let out = run_bounded(Command::new("lms").args(["ls", "--json"]), Duration::from_secs(15), &[])?;
    let entries: Value = serde_json::from_str(&out).ok()?;
    let entries = entries.as_array()?;
    for e in entries {
        if e.get("type").and_then(Value::as_str) != Some("llm") {
            continue;
        }
        let key = e.get("modelKey").and_then(Value::as_str).unwrap_or("");
        let in_variants = e
            .get("variants")
            .and_then(Value::as_array)
            .map(|v| v.iter().any(|x| x.as_str() == Some(model)))
            .unwrap_or(false);
        if model != key && !in_variants {
            continue;
        }
        let display = e
            .get("displayName")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .unwrap_or(key);
        let quant = e
            .get("quantization")
            .and_then(|q| q.get("name"))
            .and_then(Value::as_str)
            .unwrap_or("");
        let base = display.replace(' ', "-");
        return Some(if quant.is_empty() {
            format!("{base}.gguf")
        } else {
            format!("{base}-{quant}.gguf")
        });
    }
    None
}

// ---- the two local CLIs ---------------------------------------------------

/// installer._hermes_bin — `which hermes`, then the POSIX install layouts,
/// then (Windows) %LOCALAPPDATA%/hermes/bin.
pub(crate) fn hermes_bin() -> Option<PathBuf> {
    if let Some(p) = which_path("hermes") {
        return Some(p);
    }
    let home = home_dir()?;
    for cand in [
        ".local/bin/hermes",
        ".hermes/bin/hermes",
        ".hermes/hermes-agent/.hermes/bin/hermes",
    ] {
        let p = home.join(cand);
        if p.exists() && executable(&p) {
            return Some(p);
        }
    }
    #[cfg(windows)]
    {
        if let Some(lad) = std::env::var_os("LOCALAPPDATA") {
            for name in ["hermes.exe", "hermes"] {
                let p = PathBuf::from(&lad).join("hermes").join("bin").join(name);
                if p.exists() {
                    return Some(p);
                }
            }
        }
    }
    None
}

/// shutil.which, reduced to what these two calls need: an executable file
/// found on PATH.
fn which_path(cmd: &str) -> Option<PathBuf> {
    if cmd.contains('/') {
        let p = PathBuf::from(cmd);
        return if executable(&p) { Some(p) } else { None };
    }
    let path = std::env::var_os("PATH")?;
    for dir in std::env::split_paths(&path) {
        let p = dir.join(cmd);
        if executable(&p) {
            return Some(p);
        }
    }
    None
}

#[cfg(unix)]
fn executable(p: &Path) -> bool {
    use std::os::unix::fs::PermissionsExt;
    p.metadata().map(|m| m.is_file() && m.permissions().mode() & 0o111 != 0).unwrap_or(false)
}

#[cfg(not(unix))]
fn executable(p: &Path) -> bool {
    p.metadata().map(|m| m.is_file()).unwrap_or(false)
}

/// Run a command with a wall-clock bound and capture stdout as text.
/// `overrides` are extra KEY=VALUE pairs added to the inherited environment
/// (Python: `dict(os.environ, HERMES_HOME=...)`). A timeout kills the child
/// and reads as "no answer" — the same honesty Python's TimeoutExpired
/// handling produces at the call sites.
pub(crate) fn run_bounded(cmd: &mut Command, limit: Duration, overrides: &[(&str, String)]) -> Option<String> {
    for (k, v) in overrides {
        cmd.env(k, v);
    }
    let mut child = cmd
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    let mut pipe = child.stdout.take()?;
    // Python passes timeout= to subprocess.run, which kills the child; a hung
    // `lms`/`hermes` must never hang a dashboard request, so the bound lives
    // in a watchdog thread while the read blocks.
    let done = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
    let killed = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
    let (wd_done, wd_killed) = (done.clone(), killed.clone());
    let deadline = Instant::now() + limit;
    let pid = child.id();
    let watchdog = std::thread::spawn(move || {
        use std::sync::atomic::Ordering;
        while !wd_done.load(Ordering::Relaxed) && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(50));
        }
        if !wd_done.load(Ordering::Relaxed) {
            wd_killed.store(true, Ordering::Relaxed);
            kill_pid(pid);
        }
    });
    let mut buf = Vec::new();
    let read_ok = pipe.read_to_end(&mut buf).is_ok();
    done.store(true, std::sync::atomic::Ordering::Relaxed);
    let _ = child.wait();
    let _ = watchdog.join();
    use std::sync::atomic::Ordering;
    if killed.load(Ordering::Relaxed) || !read_ok {
        return None;
    }
    // Python keeps whatever stdout arrived even on a non-zero exit (the
    // callers only parse the text), so status is deliberately not checked.
    // Python captures text=True: invalid bytes become U+FFFD, which can only
    // ever change a skin name we would have rejected anyway.
    Some(String::from_utf8_lossy(&buf).into_owned())
}

#[cfg(unix)]
fn kill_pid(pid: u32) {
    // subprocess.run's timeout path sends kill(); same blunt instrument.
    unsafe {
        libc::kill(pid as libc::pid_t, libc::SIGKILL);
    }
}

#[cfg(not(unix))]
fn kill_pid(_pid: u32) {
    // No Windows deploy yet, and these routes relay there; the bound still
    // stops the read via the pipe closing when the process ends.
}

// ---- GET /api/hermes/desktop ---------------------------------------------

/// installer._DESKTOP_ENTRY_NAME (the name already ends in '.desktop').
const DESKTOP_ENTRY_NAME: &str = "com.nousresearch.hermes.desktop";

fn desktop_run_re() -> &'static regex::Regex {
    static RE: OnceLock<regex::Regex> = OnceLock::new();
    RE.get_or_init(|| {
        regex::Regex::new(
            r"(?i)linux-unpacked/Hermes|hermes\s+desktop|hermes-desktop|Hermes Agent|electron-main\.mjs",
        )
        .expect("regex")
    })
}

/// installer._parse_entry_exec — first Exec= line.
fn parse_entry_exec(text: &str) -> String {
    for line in text.lines() {
        if let Some(rest) = line.strip_prefix("Exec=") {
            return rest.trim().to_string();
        }
    }
    String::new()
}

/// installer._match_running — and the 'ps -eo' self-skip Python needs because
/// it reads `ps` output; reading /proc has no such line, the rule is kept so
/// the two sides stay one function.
fn match_running(cmdlines: &[String]) -> bool {
    for line in cmdlines {
        if line.trim().is_empty() || line.contains("ps -eo") {
            continue;
        }
        if desktop_run_re().is_match(line) {
            return true;
        }
    }
    false
}

/// `ps -eo args` as the shell reads it: argv from /proc, single-space joined.
fn proc_cmdlines() -> Vec<String> {
    let mut out = Vec::new();
    let Ok(rd) = std::fs::read_dir("/proc") else {
        return out;
    };
    for e in rd.flatten() {
        let name = e.file_name();
        let name = name.to_string_lossy();
        if !name.chars().all(|c| c.is_ascii_digit()) || name.is_empty() {
            continue;
        }
        let Ok(mut f) = std::fs::File::open(format!("/proc/{name}/cmdline")) else {
            continue;
        };
        let mut buf = Vec::new();
        if f.read_to_end(&mut buf).is_err() {
            continue;
        }
        let args: Vec<String> = buf
            .split(|b| *b == 0)
            .filter(|a| !a.is_empty())
            .map(|a| String::from_utf8_lossy(a).into_owned())
            .collect();
        if !args.is_empty() {
            out.push(args.join(" "));
        }
    }
    out
}

/// installer._desktop_entry_exec — user dir shadows the system dir, and the
/// first dir that HAS the file decides even when it holds no Exec= line.
fn desktop_entry_exec() -> String {
    let mut dirs: Vec<PathBuf> = Vec::new();
    if let Some(home) = home_dir() {
        dirs.push(home.join(".local/share/applications"));
    }
    dirs.push(PathBuf::from("/usr/share/applications"));
    for d in dirs {
        let p = d.join(DESKTOP_ENTRY_NAME);
        if p.is_file() {
            let text = read_lossy(&p).unwrap_or_default();
            return parse_entry_exec(&text);
        }
    }
    String::new()
}

fn read_lossy(p: &Path) -> Option<String> {
    let mut f = std::fs::File::open(p).ok()?;
    let mut buf = Vec::new();
    f.read_to_end(&mut buf).ok()?;
    Some(String::from_utf8_lossy(&buf).into_owned())
}

/// installer.detect_hermes_desktop (POSIX branch).
pub fn hermes_desktop() -> Option<Response> {
    #[cfg(windows)]
    {
        // MSIX package + PowerShell probes live on the Windows side of
        // installer.py; the .exe is not deployed yet, so relay.
        return None;
    }
    #[cfg(not(windows))]
    {
        let mut out = Map::new();
        // app.py:17679 wraps the detection dict: dict({'success': True}, **...)
        out.insert("success".into(), json_bool(true));
        out.insert("supported".into(), json_bool(true));
        out.insert("hermes_bin".into(), Value::Null);
        out.insert("built".into(), json_bool(false));
        out.insert("bundle_install".into(), json_bool(false));
        out.insert("desktop_entry".into(), json_bool(false));
        out.insert("entry_exec".into(), Value::String(String::new()));
        out.insert("running".into(), json_bool(false));
        out.insert("msix".into(), json_bool(false));
        // `not pc.IS_WINDOWS`: on this branch the Build button is what
        // provisions Hermes, so the card stays actionable.
        out.insert("buildable".into(), json_bool(true));

        let binp = hermes_bin();
        let Some(binp) = binp else {
            // POSIX keeps the block visible without a CLI (installer.py).
            return Some(json_response(Value::Object(out)));
        };
        out.insert(
            "hermes_bin".into(),
            Value::String(binp.to_string_lossy().into_owned()),
        );

        // installer.py hardcodes ~/.hermes here, not hermes_root().
        let pkg = home_dir()?
            .join(".hermes/hermes-agent/apps/desktop/release/linux-unpacked/Hermes");
        let mut built = pkg.is_file() && executable(&pkg);

        let data_home = std::env::var_os("XDG_DATA_HOME")
            .filter(|v| !v.as_os_str().is_empty())
            .map(PathBuf::from)
            .or_else(|| home_dir().map(|h| h.join(".local/share")))?;
        let bundles = data_home.join("hermes/bundles");
        let bundle_install = std::fs::read_dir(&bundles)
            .map(|mut rd| rd.next().is_some())
            .unwrap_or(false);
        if bundle_install {
            built = true;
        }
        let entry = desktop_entry_exec();
        out.insert("desktop_entry".into(), json_bool(!entry.is_empty()));
        out.insert("entry_exec".into(), Value::String(entry));
        out.insert("running".into(), json_bool(match_running(&proc_cmdlines())));
        out.insert("built".into(), json_bool(built));
        out.insert("bundle_install".into(), json_bool(bundle_install));
        Some(json_response(Value::Object(out)))
    }
}

fn json_bool(b: bool) -> Value {
    Value::Bool(b)
}

// ---- GET /api/theme/hermes ------------------------------------------------

/// app.py:_hermes_skins — built-in skins from `hermes skin list`, then the
/// custom skins from every profile's skins/ dir. Hour cache, only when the
/// list is non-empty (Python caches nothing on an empty result).
pub(crate) fn skin_list() -> Vec<Value> {
    static CACHE: OnceLock<Mutex<(Instant, Vec<Value>)>> = OnceLock::new();
    let cache = CACHE.get_or_init(|| Mutex::new((Instant::now() - Duration::from_secs(7200), Vec::new())));
    if let Ok(guard) = cache.lock() {
        let (at, skins) = &*guard;
        if !skins.is_empty() && at.elapsed() < Duration::from_secs(3600) {
            return skins.clone();
        }
    }
    let mut skins: Vec<Value> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    if let (Some(bin), Some(root)) = (hermes_bin(), hermes_root()) {
        let env_home = root.to_string_lossy().into_owned();
        if let Some(out) = run_bounded(
            Command::new(bin).args(["skin", "list"]),
            Duration::from_secs(30),
            &[("HERMES_HOME", env_home)],
        ) {
            for line in parse_builtin_skins(&out) {
                if seen.insert(line.0.clone()) {
                    skins.push(serde_json::json!({"name": line.0, "description": line.1}));
                }
            }
        }
    }
    // The CLI only lists the profile HERMES_HOME points at; custom skins live
    // per profile.
    if let Some(root) = hermes_root() {
        for home in profile_homes(&root) {
            let sdir = home.join("skins");
            if !sdir.is_dir() {
                continue;
            }
            let mut files: Vec<PathBuf> = match std::fs::read_dir(&sdir) {
                Ok(rd) => rd
                    .flatten()
                    .map(|e| e.path())
                    .filter(|p| {
                        p.file_name()
                            .map(|n| glob_yml(n.to_string_lossy().as_ref()))
                            .unwrap_or(false)
                    })
                    .collect(),
                Err(_) => Vec::new(),
            };
            files.sort_by(|a, b| a.file_name().cmp(&b.file_name()));
            for f in files {
                let stem = f
                    .file_stem()
                    .map(|s| s.to_string_lossy().into_owned())
                    .unwrap_or_default();
                if seen.insert(stem.clone()) {
                    skins.push(serde_json::json!({"name": stem, "description": "Custom skin"}));
                }
            }
        }
    }
    if !skins.is_empty() {
        if let Ok(mut g) = cache.lock() {
            *g = (Instant::now(), skins.clone());
        }
    }
    skins
}

/// `Path.glob('*.y*ml')` on a file name: must contain '.y' and end in 'ml'.
/// A leading dot never matches, because glob's `*` skips hidden files.
fn glob_yml(name: &str) -> bool {
    if name.starts_with('.') || !name.ends_with("ml") {
        return false;
    }
    let head = name.len() - 2;
    match position_before(name.as_bytes(), b".y", head) {
        Some(i) => i + 2 <= head,
        None => false,
    }
}

/// First index of `needle` strictly before `head`; the trailing `*` of the
/// glob may be empty, so the needle may end exactly at `head`.
fn position_before(hay: &[u8], needle: &[u8], head: usize) -> Option<usize> {
    if needle.is_empty() || hay.len() < needle.len() {
        return None;
    }
    for i in 0..=(hay.len() - needle.len()).min(head) {
        if &hay[i..i + needle.len()] == needle {
            return Some(i);
        }
    }
    None
}

/// app.py's parse of `hermes skin list`: strip, drop a leading '*', split on
/// whitespace runs keeping the description whole.
fn parse_builtin_skins(stdout: &str) -> Vec<(String, String)> {
    let mut out = Vec::new();
    for raw in stdout.lines() {
        let line = raw.trim().trim_start_matches('*').trim();
        if line.is_empty() {
            continue;
        }
        // line.split(None, 2): at most two splits, so the description keeps
        // its own spaces.
        let mut parts: Vec<&str> = Vec::with_capacity(3);
        let mut rest = line;
        for _ in 0..2 {
            let t = rest.trim_start();
            if t.is_empty() {
                rest = "";
                break;
            }
            match t.find(char::is_whitespace) {
                Some(i) => {
                    parts.push(&t[..i]);
                    rest = &t[i..];
                }
                None => {
                    parts.push(t);
                    rest = "";
                    break;
                }
            }
        }
        let tail = rest.trim();
        if !tail.is_empty() {
            parts.push(tail);
        }
        if parts.len() >= 2 && parts[1] == "builtin" {
            out.push((
                parts[0].to_string(),
                parts.get(2).map(|s| s.to_string()).unwrap_or_default(),
            ));
        }
    }
    out
}

/// app.py:_hermes_active_skins — `^\s*skin:\s*(\S+)` in each profile's
/// config.yaml, else 'default'.
fn active_skins() -> Map<String, Value> {
    let mut out = Map::new();
    let Some(root) = hermes_root() else {
        return out;
    };
    static RE: OnceLock<regex::Regex> = OnceLock::new();
    let re = RE.get_or_init(|| regex::Regex::new(r"(?m)^\s*skin:\s*(\S+)").expect("regex"));
    for home in profile_homes(&root) {
        let cfg = home.join("config.yaml");
        if !cfg.exists() {
            continue;
        }
        let Some(text) = read_lossy(&cfg) else {
            continue;
        };
        let skin = re
            .captures(&text)
            .and_then(|c| c.get(1))
            .map(|m| m.as_str().to_string())
            .unwrap_or_else(|| "default".to_string());
        out.insert(profile_name(&root, &home), Value::String(skin));
    }
    out
}

pub fn theme_hermes() -> Option<Response> {
    #[cfg(windows)]
    {
        return None;
    }
    #[cfg(not(windows))]
    {
        Some(json_response(serde_json::json!({
            "success": true,
            "skins": skin_list(),
            "active": Value::Object(active_skins()),
        })))
    }
}

// ---- GET /api/hermes/profiles --------------------------------------------

/// app.py:_cloud_load — cloud.json, non-dict entries dropped.
fn cloud_load() -> Map<String, Value> {
    let mut out = Map::new();
    let Some(cfg) = paths().config_dir.as_ref() else {
        return out;
    };
    let Some(text) = read_lossy(&cfg.join("cloud.json")) else {
        return out;
    };
    if let Ok(Value::Object(m)) = serde_json::from_str::<Value>(&text) {
        for (k, v) in m {
            if v.is_object() {
                out.insert(k, v);
            }
        }
    }
    out
}

/// app.py:_live_profile_names — profiles claimed by service cards AND by
/// cloud endpoints (a cloud chat profile lives in cloud.json, not in the card
/// list, and looking only at cards made it read as orphaned after every chat).
pub(crate) fn live_profile_names() -> HashSet<String> {
    let mut live = HashSet::new();
    if let Some(svc) = services() {
        if let Some(obj) = svc.as_object() {
            for (key, s) in obj {
                let p = hermes_profile_for_service(key, s);
                if !p.is_empty() {
                    live.insert(p);
                }
            }
        }
    }
    for ep in cloud_load().values() {
        let p = ep
            .get("hermes_profile")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if !p.is_empty() {
            live.insert(p.to_string());
        }
    }
    live
}

/// installer._profile_size_bytes — os.walk with followlinks=False, summed by
/// lstat (symlinks contribute their own size, symlinked dirs are skipped
/// entirely, an unreadable entry contributes nothing).
fn profile_size_bytes(dir: &Path) -> u64 {
    let mut total: u64 = 0;
    let mut stack: Vec<PathBuf> = vec![dir.to_path_buf()];
    while let Some(d) = stack.pop() {
        let Ok(rd) = std::fs::read_dir(&d) else { continue };
        for e in rd.flatten() {
            let p = e.path();
            let Ok(link) = std::fs::symlink_metadata(&p) else {
                continue;
            };
            if link.file_type().is_dir() {
                stack.push(p);
                continue;
            }
            if link.file_type().is_symlink() {
                // os.walk puts a symlinked directory in `dirs` (not summed) and
                // descends only because followlinks=False stops it there.
                if p.metadata().map(|m| m.is_dir()).unwrap_or(false) {
                    continue;
                }
            }
            total += link.len();
        }
    }
    total
}

/// installer._profile_session_count — read-only SQLite, any failure is 0.
fn profile_session_count(dir: &Path) -> i64 {
    let db = dir.join("state.db");
    if !db.exists() {
        return 0;
    }
    #[cfg(unix)]
    {
        match rusqlite::Connection::open_with_flags(
            &db,
            rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY | rusqlite::OpenFlags::SQLITE_OPEN_NO_MUTEX,
        ) {
            Ok(conn) => conn
                .query_row("SELECT COUNT(*) FROM sessions", [], |r| r.get::<_, i64>(0))
                .unwrap_or(0),
            Err(_) => 0,
        }
    }
    #[cfg(not(unix))]
    {
        // The Windows shell relays this route (no rusqlite there); this arm
        // exists so the crate still compiles for that target.
        0
    }
}

/// installer._detect_vcc_home — `context:` block's `engine:` in config.yaml.
/// (The plugin-dir scan behind its installed/version keys feeds
/// /api/installer/hermes, which stays relayed.)
fn vcc_engine(home: &Path) -> Option<String> {
    let cfg = home.join("config.yaml");
    let text = read_lossy(&cfg)?;
    yaml_nested_scalar(&text, "context", "engine")
}

/// The scalar under a top-level block key (`context:` at column 0, then an
/// indented `engine:`), unquoting 'x' / "x". Flow style (`context: {engine: v}`)
/// and anchors are outside what Hermes writes for this key; they read as
/// "absent" here, which is app.py's 'compressor' default anyway.
fn yaml_nested_scalar(text: &str, block: &str, key: &str) -> Option<String> {
    let block_re = regex::Regex::new(&format!(r"(?m)^{block}:\s*$")).expect("regex");
    let key_re = regex::Regex::new(&format!(r"(?m)^[ \t]+{key}:[ \t]*(.*)$")).expect("regex");
    let m = block_re.find(text)?;
    let tail = &text[m.end()..];
    for line in tail.lines().skip(1) {
        if line.trim().is_empty() {
            continue;
        }
        if !line.starts_with([' ', '\t']) {
            break; // the block ended
        }
        if let Some(c) = key_re.captures(line) {
            let v = c[1].trim();
            if v.is_empty() || v.starts_with('#') {
                return None;
            }
            let v = v.split(" #").next().unwrap_or(v).trim();
            let unquoted = if (v.starts_with('"') && v.ends_with('"') || v.starts_with('\'') && v.ends_with('\''))
                && v.len() >= 2
            {
                &v[1..v.len() - 1]
            } else {
                v
            };
            return if unquoted.is_empty() {
                None
            } else {
                Some(unquoted.to_string())
            };
        }
    }
    None
}

/// loaders/base.py:load_platform_config — config/platform.json over the
/// defaults. Read-only: the writer that creates the file when it is missing
/// stays in Python (D rule 1), and the default for this key is ''.
pub(crate) fn platform_vcc_auto_engine() -> String {
    let Some(cfg) = paths().config_dir.as_ref() else {
        return String::new();
    };
    let Some(text) = read_lossy(&cfg.join("platform.json")) else {
        return String::new();
    };
    // app.py: `str(load_platform_config().get('vcc_auto_engine') or '')`, and
    // the only writer puts 'vcc' or '' there, so a non-text value reads empty.
    match serde_json::from_str::<Value>(&text) {
        Ok(v) => v
            .get("vcc_auto_engine")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_string(),
        Err(_) => String::new(), // Python's JSONDecodeError branch also yields the default
    }
}

/// installer.detect_orphan_profiles + app.py's vcc join.
fn profile_table() -> Value {
    let Some(root) = hermes_root() else {
        return Value::Null;
    };
    // D rule 1: answer only from a located source. Without the shared config
    // tree, the live/orphan flags and the VCC policy would be guesses, so the
    // route relays instead.
    if paths().config_dir.is_none() {
        return Value::Null;
    }
    let live = live_profile_names();

    // detect_orphan_profiles: the root profile first (size NOT scanned — the
    // root home holds caches/backups, so a size there would mislead and be
    // slow; sessions still read), then every non-dot profile dir sorted by
    // name. The root row is the ONLY row carrying is_default.
    let mut rows: Vec<Map<String, Value>> = Vec::new();
    let mut candidates: Vec<(String, PathBuf)> = Vec::new();
    if root.join("config.yaml").exists() {
        let mut m = Map::new();
        m.insert("id".into(), Value::String("default".into()));
        m.insert("live".into(), json_bool(true));
        m.insert("is_default".into(), json_bool(true));
        m.insert("size".into(), Value::Null);
        m.insert("sessions".into(), Value::from(profile_session_count(&root)));
        rows.push(m);
        candidates.push(("default".into(), root.clone()));
    }
    let pdir = root.join("profiles");
    let mut dirs: Vec<PathBuf> = match std::fs::read_dir(&pdir) {
        Ok(rd) => rd
            .flatten()
            .map(|e| e.path())
            .filter(|p| {
                p.is_dir()
                    && !p.file_name()
                        .map(|n| n.to_string_lossy().starts_with('.'))
                        .unwrap_or(true)
            })
            .collect(),
        Err(_) => Vec::new(),
    };
    dirs.sort_by(|a, b| a.file_name().cmp(&b.file_name()));
    for d in dirs {
        let name = d.file_name().map(|s| s.to_string_lossy().into_owned()).unwrap_or_default();
        let mut m = Map::new();
        m.insert("id".into(), Value::String(name.clone()));
        m.insert("live".into(), json_bool(live.contains(&name)));
        m.insert("size".into(), Value::from(profile_size_bytes(&d)));
        m.insert("sessions".into(), Value::from(profile_session_count(&d)));
        rows.push(m);
        // detect_vcc_profiles runs over the same candidate set.
        candidates.push((name, d));
    }

    let mut engines: HashMap<String, String> = HashMap::new();
    for (id, home) in candidates {
        // Non-string scalars in `engine:` (unheard of from Hermes) become text
        // here where Python would pass the raw value through.
        let engine = vcc_engine(&home).filter(|e| !e.is_empty());
        engines.insert(id, engine.unwrap_or_else(|| "compressor".into()));
    }
    for row in &mut rows {
        let id = row.get("id").and_then(Value::as_str).unwrap_or("").to_string();
        let engine = engines
            .get(&id)
            .cloned()
            .unwrap_or_else(|| "compressor".into());
        row.insert("engine".into(), Value::String(engine));
    }

    let live_count = rows.iter().filter(|r| r["live"].as_bool() == Some(true)).count();
    let orphan_count = rows.iter().filter(|r| r["live"].as_bool() != Some(true)).count();
    let on = rows
        .iter()
        .filter(|r| r["live"].as_bool() == Some(true) && r["engine"].as_str() == Some("vcc"))
        .count();
    serde_json::json!({
        "profiles": rows.into_iter().map(Value::Object).collect::<Vec<_>>(),
        "live_count": live_count,
        "orphan_count": orphan_count,
        "vcc": { "policy": platform_vcc_auto_engine(), "on": on },
    })
}

/// app.py:hermes_profiles, with the 30 s window re-keyed for a stateless
/// process (see the module docs): same length of time, but busted the moment
/// anything on disk the payload reads actually changes.
fn profiles_cached() -> Option<Value> {
    static CACHE: OnceLock<Mutex<(Instant, String, Value)>> = OnceLock::new();
    let fp = profile_fingerprint()?;
    let cache = CACHE.get_or_init(|| Mutex::new((Instant::now() - Duration::from_secs(3600), String::new(), Value::Null)));
    if let Ok(guard) = cache.lock() {
        let (at, key, data) = &*guard;
        if *key == fp && !data.is_null() && at.elapsed() < Duration::from_secs(30) {
            return Some(data.clone());
        }
    }
    let table = profile_table();
    if table.is_null() {
        return None;
    }
    if let Ok(mut g) = cache.lock() {
        *g = (Instant::now(), fp, table.clone());
    }
    Some(table)
}

/// The facts the table derives from, reduced to mtimes+sizes: a new card, a
/// cloud claim, a policy flip, a profile dir appearing, or a session written
/// busts the 30 s window immediately instead of up to 30 s late. `lms` output
/// can still move inside the window — it has no file to watch, exactly like
/// app.py's cache.
fn profile_fingerprint() -> Option<String> {
    let root = hermes_root()?;
    let cfg = paths().config_dir.clone()?;
    let mut parts = vec![
        root.to_string_lossy().into_owned(),
        stamp(&cfg.join("services.json")),
        stamp(&cfg.join("cloud.json")),
        stamp(&cfg.join("platform.json")),
        stamp(&root.join("config.yaml")),
        stamp(&root.join("profiles")),
    ];
    if let Ok(rd) = std::fs::read_dir(root.join("profiles")) {
        let mut dirs: Vec<PathBuf> = rd
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.is_dir())
            .collect();
        dirs.sort_by(|a, b| a.file_name().cmp(&b.file_name()));
        for d in dirs {
            parts.push(stamp(&d));
            parts.push(stamp(&d.join("state.db")));
            parts.push(stamp(&d.join("config.yaml")));
        }
    }
    Some(parts.join("|"))
}

fn stamp(p: &Path) -> String {
    match std::fs::metadata(p) {
        Ok(m) => format!(
            "{}:{}",
            m.modified()
                .ok()
                .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                .map(|d| d.as_nanos())
                .unwrap_or(0),
            m.len()
        ),
        Err(_) => "-".to_string(),
    }
}

pub fn hermes_profiles() -> Option<Response> {
    #[cfg(windows)]
    {
        return None;
    }
    #[cfg(not(windows))]
    {
        let table = profiles_cached()?;
        Some(json_response(table))
    }
}

/// The three `detect_hermes_desktop` fields the Launch button needs, without
/// building a Response (`installer.launch_hermes_desktop` reads
/// `d['hermes_bin']`, `d['built']`, `d['entry_exec']`). Deliberately separate
/// from `hermes_desktop()` above: that function's job is the byte-exact card
/// JSON, and re-deriving the same fields here keeps the probe from drifting if
/// the card ever grows a field.
#[cfg(not(windows))]
pub(crate) struct DesktopProbe {
    pub hermes_bin: Option<PathBuf>,
    pub built: bool,
    pub entry_exec: String,
}

#[cfg(not(windows))]
pub(crate) fn probe_desktop() -> DesktopProbe {
    // installer.py hardcodes ~/.hermes here, not hermes_root() — same as the
    // card probe.
    let pkg = home_dir()
        .map(|h| h.join(".hermes/hermes-agent/apps/desktop/release/linux-unpacked/Hermes"));
    let mut built = pkg
        .as_ref()
        .map(|p| p.is_file() && executable(p))
        .unwrap_or(false);
    let data_home = std::env::var_os("XDG_DATA_HOME")
        .filter(|v| !v.as_os_str().is_empty())
        .map(PathBuf::from)
        .or_else(|| home_dir().map(|h| h.join(".local/share")));
    let bundles = data_home.map(|d| d.join("hermes/bundles"));
    if let Some(b) = bundles {
        if std::fs::read_dir(&b).map(|mut rd| rd.next().is_some()).unwrap_or(false) {
            built = true;
        }
    }
    DesktopProbe { hermes_bin: hermes_bin(), built, entry_exec: desktop_entry_exec() }
}

pub async fn handle_profiles(State(pr): State<proxy::Proxy>, req: Request) -> Response {
    wall::serve_local_gated(hermes_profiles(), pr, req).await
}

pub async fn handle_theme(State(pr): State<proxy::Proxy>, req: Request) -> Response {
    wall::serve_local_gated(theme_hermes(), pr, req).await
}

pub async fn handle_desktop(State(pr): State<proxy::Proxy>, req: Request) -> Response {
    wall::serve_local_gated(hermes_desktop(), pr, req).await
}

// ---- tests ----------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn slug_shapes_match_profile_slug() {
        assert_eq!(profile_slug("Qwen3.5-9B-Q4_K_M.gguf"), "qwen3-5-9b-q4_k_m");
        assert_eq!(profile_slug("unsloth/Qwen3-1.7B-GGUF"), "unsloth-qwen3-1-7b-gguf");
        assert_eq!(profile_slug("  Qwen4-35B-A3B-Q4_K_M.gguf  "), "qwen4-35b-a3b-q4_k_m");
        assert_eq!(profile_slug("model.safetensors"), "model");
        assert_eq!(profile_slug("weird!!name.bin"), "weird-name");
        let long = profile_slug(&"a".repeat(100));
        assert_eq!(long.len(), 64);
    }

    #[test]
    fn service_profile_mapping() {
        let svc = |loader: &str, model: &str| serde_json::json!({"loader": loader, "model": model});
        assert_eq!(hermes_profile_for_service("big", &svc("vllm", "x")), "");
        assert_eq!(
            hermes_profile_for_service("paiton_qwen3_8_27b_big_brain", &Value::Null),
            ""
        );
        assert_eq!(
            hermes_profile_for_service("strata_qwen3_8_flash_next_iq3_s", &svc("strata", "Qwen")),
            "strata-qwen3-8-flash-next-iq3-s"
        );
        assert_eq!(
            hermes_profile_for_service("vllm_unsloth_qwen3_8_27b_gguf", &svc("vllm", "unsloth/Qwen3.8-27B-GGUF")),
            "vllm-unsloth-qwen3-8-27b-gguf"
        );
        assert_eq!(
            hermes_profile_for_service("llama_cpp_qwen4_35b_a3b_q4_k_m_gguf", &svc("llama_cpp", "Qwen4-35B-A3B-Q4_K_M.gguf")),
            "llama-cpp-qwen4-35b-a3b-q4_k_m"
        );
        // llama.cpp card with no model falls back to the key tail
        assert_eq!(
            hermes_profile_for_service("llama_cpp_qwen4_35b", &svc("llama_cpp", "")),
            "llama-cpp-qwen4_35b"
        );
        // a loader with no branch slugs the model, else the key
        assert_eq!(
            hermes_profile_for_service("unsloth_unsloth_qwen3_1_7b_gguf", &svc("unsloth", "unsloth/Qwen3-1.7B-GGUF")),
            "unsloth-qwen3-1-7b-gguf"
        );
        // no branch matched and no model: the KEY is slugged, and slug keeps
        // underscores (only runs of other characters collapse to hyphens).
        assert_eq!(hermes_profile_for_service("bare_card", &Value::Null), "bare_card");
    }

    #[test]
    fn glob_yml_matches_python_fnmatch() {
        for n in ["a.yaml", "a.yml", "one.two.yml", "a.yamlml"] {
            assert!(glob_yml(n), "{n}");
        }
        // POSIX glob is case-sensitive, and its `*` never matches a leading dot.
        for n in ["a.txt", "yaml", "yml", ".yml", "a.yxmm", "readme", "skin.YML"] {
            assert!(!glob_yml(n), "{n}");
        }
    }

    #[test]
    fn skin_list_lines() {
        let out = "* default builtin Classic Hermes — gold and kawaii\n  ares builtin   War-god theme — crimson and bronze\nonly-one-field\nbroken builtin\n  custom-name user my custom thing\n";
        let got = parse_builtin_skins(out);
        // 'broken builtin' counts too: parts[1] == 'builtin' with no description.
        assert_eq!(got.len(), 3);
        assert_eq!(got[0].0, "default");
        assert_eq!(got[0].1, "Classic Hermes — gold and kawaii");
        assert_eq!(got[1].0, "ares");
        assert_eq!(got[1].1, "War-god theme — crimson and bronze");
        assert_eq!(got[2], ("broken".to_string(), String::new()));
    }

    #[test]
    fn skin_list_without_description() {
        let got = parse_builtin_skins("mono builtin\n");
        assert_eq!(got, vec![("mono".to_string(), String::new())]);
    }

    #[test]
    fn engine_scanner_handles_real_shapes() {
        assert_eq!(
            yaml_nested_scalar("context:\n  engine: vcc\ndashboard:\n  x: 1\n", "context", "engine").as_deref(),
            Some("vcc")
        );
        assert_eq!(yaml_nested_scalar("context:\n  engine: 'compressor'\n", "context", "engine").as_deref(), Some("compressor"));
        // no context block / engine under a different block / block ends
        assert_eq!(yaml_nested_scalar("display:\n  skin: ares\n", "context", "engine"), None);
        assert_eq!(yaml_nested_scalar("other:\n  engine: vcc\n", "context", "engine"), None);
        assert_eq!(yaml_nested_scalar("context:\n  other: 1\nengine: vcc\n", "context", "engine"), None);
        // empty or comment-only value -> 'compressor' via the caller's fallback
        assert_eq!(yaml_nested_scalar("context:\n  engine:\n", "context", "engine"), None);
    }

    #[test]
    fn skin_regex_is_first_match_any_depth() {
        let re = regex::Regex::new(r"(?m)^\s*skin:\s*(\S+)").unwrap();
        let t = "# comment\ndisplay:\n  skin: ares\nother:\n  skin: mono\n";
        assert_eq!(&re.captures(t).unwrap()[1], "ares");
    }

    #[test]
    fn entry_exec_first_line_only() {
        assert_eq!(
            parse_entry_exec("[Desktop Entry]\nName=x\nExec=/home/j/.local/bin/hermes desktop --skip-build\nExec=bogus\n"),
            "/home/j/.local/bin/hermes desktop --skip-build"
        );
        assert_eq!(parse_entry_exec("[Desktop Entry]\nNoExec\n"), "");
    }

    #[test]
    fn desktop_running_patterns() {
        for l in [
            "/home/j/.hermes/hermes-agent/apps/desktop/release/linux-unpacked/Hermes --flag",
            "/home/j/.local/bin/hermes desktop --skip-build",
            "hermes-desktop",
            "node electron-main.mjs",
            "Hermes Agent --web",
        ] {
            assert!(match_running(&[l.to_string()]), "{l}");
        }
        for l in ["", "  ", "ps -eo args", "/home/j/.local/bin/hermes status", "manager shell"] {
            assert!(!match_running(&[l.to_string()]), "{l}");
        }
    }

    #[test]
    fn size_walk_ignores_symlinked_dirs_and_counts_link_sizes() {
        let root = std::env::temp_dir().join(format!("hcwalk-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(root.join("sub")).unwrap();
        std::fs::write(root.join("a.txt"), "12345").unwrap();
        std::fs::write(root.join("sub/b.bin"), "123").unwrap();
        let outside = std::env::temp_dir().join(format!("hcwalk-out-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&outside);
        std::fs::create_dir_all(&outside).unwrap();
        std::fs::write(outside.join("big"), "x".repeat(1000)).unwrap();
        #[cfg(unix)]
        {
            std::os::unix::fs::symlink(&outside, root.join("link-dir")).unwrap();
            std::fs::write(root.join("target.txt"), "ignore me").unwrap();
            std::os::unix::fs::symlink(root.join("target.txt"), root.join("link-file")).unwrap();
        }
        let total = profile_size_bytes(&root);
        #[cfg(unix)]
        {
            let link = std::fs::symlink_metadata(root.join("link-file")).unwrap().len();
            // real files (5 + 3 + the link's own target file) + the LINK's size;
            // never the symlinked dir's contents (big/ = 1000 bytes).
            assert_eq!(total, 5 + 3 + 9 + link);
        }
        #[cfg(not(unix))]
        // Nothing symlinked could be built on this target, so the tree is the two
        // real files only — asserted rather than underscored, so the Windows job
        // proves the walk instead of compiling it and checking nothing.
        assert_eq!(total, 5 + 3, "plain walk: a.txt + sub/b.bin, dirs free");
        let _ = std::fs::remove_dir_all(&root);
        let _ = std::fs::remove_dir_all(&outside);
    }

    #[test]
    fn session_count_is_zero_when_absent_or_not_a_db() {
        let dir = std::env::temp_dir().join(format!("hcsess-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        assert_eq!(profile_session_count(&dir), 0);
        std::fs::write(dir.join("state.db"), "not a database").unwrap();
        assert_eq!(profile_session_count(&dir), 0);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn profile_home_naming() {
        let root = PathBuf::from("/home/j/.hermes");
        assert_eq!(profile_name(&root, &root), "default");
        assert_eq!(
            profile_name(&root, &root.join("profiles/strata-x")),
            "strata-x"
        );
    }
}
