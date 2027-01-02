//! F.1c: the poller's media tails — the ComfyUI history diff (app.py's
//! _comfyui_track_history discovery half) and the per-slug media-backend
//! output diff (installer.py's media_backends_output_totals). Both feed the
//! ledger folds in totals_ledger (track_comfyui / track_mb); the counting
//! rules themselves live there.
//!
//! Linux-only (the poller calls it under cfg(unix)): server discovery reads
//! /proc/net/tcp + /proc/<pid>/fd socket inodes, and process baselines come
//! from /proc start times. On Windows these reads cannot be reproduced with
//! std, so the backend keeps owning the ledger there — the same
//! machine_probeable gate the D.6/D.8/D.9 machine routes use.
//!
//! MEDIA_RUN_SINCE and LAUNCHED_MEDIA_PIDS have a shell owner since Q.12:
//! media_run's Start records the pair for the slug it launched, and reads them
//! back here (`launched_pid`, `run_since_base`). Before that — and still on
//! Windows, where the shell never owns a media backend — the maps are empty, so
//! a baseline is the live process' own start time, exactly what the Python
//! fallback does on a manager that launched nothing itself.

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant, UNIX_EPOCH};

use serde_json::{Map, Value};

use crate::config_read::paths;
use crate::media_backends_gen::{
    MEDIA_BACKENDS, MEDIA_EXTRA_DIRS, MEDIA_PROCESS_ARG_TELL, MEDIA_PROCESS_TELL,
};
use crate::procs;

fn home() -> Option<PathBuf> {
    std::env::var_os("HOME").map(PathBuf::from)
}

/// The launched-pid / run-stamp pair, now that the shell owns Start
/// (media_run.rs). Windows has no shell-side media owner, so it stays "the
/// manager launched nothing", which is what the python fallback does there too.
#[cfg(unix)]
fn launched_pid(slug: &str) -> Option<u32> {
    crate::media_run::launched_media_pid(slug)
}

#[cfg(not(unix))]
fn launched_pid(_slug: &str) -> Option<u32> {
    None
}

#[cfg(unix)]
fn run_since_base(slug: &str) -> Option<f64> {
    crate::media_run::media_run_base(slug)
}

#[cfg(not(unix))]
fn run_since_base(_slug: &str) -> Option<f64> {
    None
}

/// os.path.expanduser for the generated table entries ("~/x" only, plus "").
fn expand(t: &str) -> Option<PathBuf> {
    if t.is_empty() {
        return None;
    }
    if t == "~" {
        return home();
    }
    if let Some(rest) = t.strip_prefix("~/") {
        return home().map(|h| h.join(rest));
    }
    Some(PathBuf::from(t))
}

fn extra_dirs(slug: &str) -> &'static [&'static str] {
    MEDIA_EXTRA_DIRS
        .iter()
        .find(|(s, _)| *s == slug)
        .map(|(_, d)| *d)
        .unwrap_or(&[])
}

// ---------------------------------------------------------------------------
// process tells (installer.tell_matches / _argv_has_named_arg)
// ---------------------------------------------------------------------------

fn argv_of(pid: u32) -> Vec<String> {
    let raw = match std::fs::read(format!("/proc/{pid}/cmdline")) {
        Ok(r) => r,
        Err(_) => return Vec::new(),
    };
    raw.split(|b| *b == 0)
        .filter(|a| !a.is_empty())
        .map(|a| String::from_utf8_lossy(a).into_owned())
        .collect()
}

fn all_pids() -> Vec<u32> {
    let mut v = Vec::new();
    if let Ok(rd) = std::fs::read_dir("/proc") {
        for e in rd.flatten() {
            if let Ok(p) = e.file_name().to_string_lossy().parse::<u32>() {
                v.push(p);
            }
        }
    }
    v.sort_unstable(); // process_iter walks ascending pid
    v
}

fn argv_has_named_arg(argv: &[String], name: &str) -> bool {
    // argv[1:]: the flag, however the path is spelled.
    argv.iter().skip(1).any(|a| {
        a == name || a.replace('\\', "/").ends_with(&format!("/{name}"))
    })
}

fn tell_matches(argv: &[String], slug: &str) -> bool {
    if argv.is_empty() {
        return false;
    }
    let tells: &[&str] = MEDIA_PROCESS_TELL
        .iter()
        .find(|(s, _)| *s == slug)
        .map(|(_, t)| *t)
        .unwrap_or(&[]);
    let needs: &[&str] = MEDIA_PROCESS_ARG_TELL
        .iter()
        .find(|(s, _)| *s == slug)
        .map(|(_, t)| *t)
        .unwrap_or(&[]);
    for tell in tells {
        if tell.contains(' ') {
            let mut it = tell.split_whitespace();
            let head = it.next().unwrap_or("");
            let rest: Vec<&str> = it.collect();
            let exe = argv[0].replace('\\', "/");
            let exe = exe.rsplit('/').next().unwrap_or("");
            if exe != head {
                continue;
            }
            let tail = &argv[1..];
            let adjacent = rest.is_empty()
                || tail.len() >= rest.len()
                    && (0..=tail.len() - rest.len()).any(|i| {
                        tail[i..i + rest.len()]
                            .iter()
                            .zip(&rest)
                            .all(|(a, b)| *a == *b)
                    });
            if !adjacent {
                continue;
            }
        } else if !argv[0].contains(tell) {
            continue;
        }
        if needs.iter().all(|n| argv_has_named_arg(argv, n)) {
            return true;
        }
    }
    false
}

/// _proc_started(): epoch seconds of the matching process' start, or None.
fn proc_started(slug: &str) -> Option<f64> {
    // LAUNCHED_MEDIA_PIDS first, as python does: the pid this process started
    // wins over a tell match, because the card may have started a second
    // instance while an unrelated process still matches the tell. A dead entry
    // is dropped (pid_exists), then the tell scan takes over.
    if let Some(pid) = launched_pid(slug) {
        return procs::proc_stat(pid).map(|s| s.start_epoch);
    }
    // `not MEDIA_PROCESS_TELL.get(slug)` -> no baseline for this slug.
    match MEDIA_PROCESS_TELL.iter().find(|(s, _)| *s == slug) {
        Some((_, t)) if !t.is_empty() => {}
        _ => return None,
    }
    for pid in all_pids() {
        let argv = argv_of(pid);
        if !argv.is_empty() && tell_matches(&argv, slug) {
            return procs::proc_stat(pid).map(|s| s.start_epoch);
        }
    }
    None
}

// ---------------------------------------------------------------------------
// install detection (installer.detect_media_backend, fs tells only — the
// version fields it also fills never reach the ledger diff)
// ---------------------------------------------------------------------------

fn proxy_memo() -> &'static Mutex<HashMap<String, bool>> {
    static M: OnceLock<Mutex<HashMap<String, bool>>> = OnceLock::new();
    M.get_or_init(|| {
        let mut map = HashMap::new();
        if let Some(f) = memo_file() {
            if let Ok(txt) = std::fs::read_to_string(&f) {
                if let Ok(v) = serde_json::from_str::<Value>(&txt) {
                    if let Some(obj) = v.get("proxy").and_then(|p| p.as_object()) {
                        for (k, b) in obj {
                            if let Some(b) = b.as_bool() {
                                map.insert(k.clone(), b);
                            }
                        }
                    }
                }
            }
        }
        Mutex::new(map)
    })
}

fn memo_file() -> Option<PathBuf> {
    // installer._ver_memo_file(): <repo>/config/cli_versions.json. The shell
    // resolves the repo from MANAGER_REPO_DIR (the backend's own dir).
    paths().repo_dir.as_ref().map(|r| r.join("config").join("cli_versions.json"))
}

fn memo_save() {
    let Some(f) = memo_file() else { return };
    let mut raw: Value = std::fs::read_to_string(&f)
        .ok()
        .and_then(|t| serde_json::from_str(&t).ok())
        .unwrap_or_else(|| serde_json::json!({}));
    if !raw.is_object() {
        raw = serde_json::json!({});
    }
    let guard = match proxy_memo().lock() {
        Ok(g) => g,
        Err(_) => return,
    };
    let mut map = serde_json::Map::new();
    // Python rewrites the whole memo from its in-process copy; we write only
    // 'proxy' and leave 'versions' as found on disk, so the shell can never
    // clobber backend-maintained version entries.
    for (k, v) in guard.iter() {
        map.insert(k.clone(), Value::Bool(*v));
    }
    raw.as_object_mut().unwrap().insert("proxy".into(), Value::Object(map));
    let text = serde_json::to_string(&raw).unwrap_or_default();
    let tmp = f.with_extension("tmp");
    let _ = std::fs::write(&tmp, text).and_then(|_| std::fs::rename(&tmp, &f));
}

/// _litellm_has_proxy(): memoized 'does this launcher import litellm.proxy'.
fn litellm_has_proxy(exe: &Path) -> bool {
    let key = exe.to_string_lossy().to_string();
    if let Ok(g) = proxy_memo().lock() {
        if let Some(hit) = g.get(&key) {
            return *hit;
        }
    }
    let mut ok = false;
    if let Ok(txt) = std::fs::read_to_string(exe) {
        let shebang = txt.lines().next().unwrap_or("").to_string();
        if let Some(rest) = shebang.strip_prefix("#!") {
            let parts: Vec<&str> = rest.trim().split_whitespace().collect();
            // absolute-shebang only: pip/venv launchers are, env-style ones we
            // cannot resolve reliably here.
            let py = if parts.len() == 1 { parts[0].to_string() } else { String::new() };
            let pyp = Path::new(&py);
            if py.starts_with('/') && pyp.is_file() {
                ok = run_with_timeout(py, &["-c", "import litellm.proxy"], 30).unwrap_or(1) == 0;
            }
        }
    }
    if let Ok(mut g) = proxy_memo().lock() {
        g.insert(key, ok);
    }
    memo_save();
    ok
}

/// subprocess.run([...], capture_output=True, timeout=30).returncode, with
/// the child killed on timeout (mirrors TimeoutExpired's kill+wait).
fn run_with_timeout(prog: String, args: &[&str], secs: u64) -> Option<i32> {
    use std::process::Stdio;
    let mut child = std::process::Command::new(prog)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    let deadline = Instant::now() + Duration::from_secs(secs);
    loop {
        match child.try_wait() {
            Ok(Some(st)) => return st.code(),
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return None;
                }
                std::thread::sleep(Duration::from_millis(100));
            }
            Err(_) => return None,
        }
    }
}

/// shutil.which for 'litellm' (PATH scan, executable regular files).
fn which(name: &str) -> Option<PathBuf> {
    use std::os::unix::fs::PermissionsExt;
    let path = std::env::var_os("PATH")?;
    for dir in std::env::split_paths(&path) {
        let cand = dir.join(name);
        if let Ok(md) = cand.metadata() {
            if md.is_file() && md.permissions().mode() & 0o111 != 0 {
                return Some(cand);
            }
        }
    }
    None
}

/// litellm_binary(d)[0]: vendored venv first, else a verified system proxy.
fn litellm_binary(d: &Path) -> Option<PathBuf> {
    let vendored = d.join("venv").join("bin").join("litellm");
    if vendored.exists() {
        return Some(vendored);
    }
    let mut cands: Vec<PathBuf> = Vec::new();
    if let Some(w) = which("litellm") {
        cands.push(w);
    }
    for extra in ["~/.local/bin/litellm", "~/.pyenv/shims/litellm"] {
        if let Some(p) = expand(extra) {
            if p.exists() {
                cands.push(p);
            }
        }
    }
    let mut seen: HashSet<PathBuf> = HashSet::new();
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

/// detect_media_backend(slug) — fs tell per slug. Some(dir) when installed.
fn detect_installed(slug: &str, dir_tmpl: &str) -> Option<PathBuf> {
    let tmpl = if dir_tmpl.is_empty() { format!("~/{}", slug) } else { dir_tmpl.to_string() };
    let d = expand(&tmpl)?;
    let bin = "bin"; // venv_bin()/exe_name() on posix: no suffix, bin/ dir
    let tell: Option<PathBuf> = match slug {
        "invokeai" => Some(d.join(".venv").join(bin).join("invokeai-web")),
        "wangp" => Some(d.join("wgp.py")),
        "acestep" => Some(d.join(".venv").join(bin).join("acestep")),
        "diffrhythm" => Some(d.join("infer").join("infer.py")),
        "localai" => Some(d.join("local-ai")),
        "litellm" => litellm_binary(&d),
        "musicgpt" => Some(d.join("musicgpt")),
        "sglang" => Some(d.join(".venv").join(bin).join("sglang")),
        "tensorrt" => Some(d.join(".venv").join(bin).join("trtllm-serve")),
        "llamafile" => Some(d.join("llamafile")),
        "koboldcpp" => {
            // pc.exe_name on POSIX: no suffix. The nocuda variant name is
            // platform-specific (upstream Linux release asset naming).
            let names = ["koboldcpp", "koboldcpp-linux-x64-nocuda"];
            let found = names
                .iter()
                .map(|n| d.join(n))
                .find(|p| p.exists());
            Some(found.unwrap_or_else(|| d.join(names[0])))
        }
        "basalt" => {
            let cand = d.join("bin").join("basalt");
            Some(if cand.exists() { cand } else { d.join("basalt") })
        }
        "fugue" => {
            let cand = d.join("fugue");
            if cand.exists() {
                Some(cand)
            } else {
                // sorted(glob('Fugue*.AppImage'))[-1]
                let mut imgs: Vec<PathBuf> = Vec::new();
                if let Ok(rd) = std::fs::read_dir(&d) {
                    for e in rd.flatten() {
                        let n = e.file_name().to_string_lossy().to_string();
                        if n.starts_with("Fugue") && n.ends_with(".AppImage") {
                            imgs.push(e.path());
                        }
                    }
                }
                imgs.sort_by(|a, b| {
                    a.file_name().unwrap_or_default().cmp(b.file_name().unwrap_or_default())
                });
                imgs.pop()
            }
        }
        _ => None,
    };
    if let Some(t) = tell {
        if t.exists() {
            return Some(d);
        }
    }
    None
}

// ---------------------------------------------------------------------------
// output scan (installer.media_output_stats)
// ---------------------------------------------------------------------------

const MEDIA_EXT_IMAGES: &[&str] = &["png", "jpg", "jpeg", "webp", "gif", "bmp", "tiff"];

fn ext_bucket(ext: &str) -> Option<&'static str> {
    if MEDIA_EXT_IMAGES.contains(&ext) {
        Some("images")
    } else if matches!(ext, "mp4" | "webm" | "mov" | "mkv" | "avi") {
        Some("videos")
    } else if matches!(ext, "wav" | "mp3" | "flac" | "ogg" | "m4a" | "aac") {
        Some("audio")
    } else {
        None
    }
}

const SCAN_SKIP: &[&str] = &[
    ".venv", "venv", ".git", "node_modules", "__pycache__", ".cache", ".github",
    "docs", "examples", "tests", "assets", "static", "public", "models", "model",
    "weights", "custom_models", "custom_nodes",
];

fn out_cache() -> &'static Mutex<HashMap<String, (Instant, Map<String, Value>)>> {
    static C: OnceLock<Mutex<HashMap<String, (Instant, Map<String, Value>)>>> = OnceLock::new();
    C.get_or_init(|| Mutex::new(HashMap::new()))
}

fn walk_media(dir: &Path, depth: usize, base: f64, out: &mut [i64; 3]) {
    if depth > 8 {
        return;
    }
    let rd = match std::fs::read_dir(dir) {
        Ok(r) => r,
        Err(_) => return, // OSError
    };
    for e in rd.flatten() {
        let md = match e.path().symlink_metadata() {
            Ok(m) => m,
            Err(_) => continue,
        };
        let name = e.file_name().to_string_lossy().to_string();
        if md.is_dir() {
            if !SCAN_SKIP.contains(&name.as_str()) && !name.starts_with('.') {
                walk_media(&e.path(), depth + 1, base, out);
            }
        } else if md.is_file() {
            let dot = match name.rfind('.') {
                Some(i) if i + 1 < name.len() => i,
                _ => continue, // '.' not in name / nothing after it
            };
            let ext = name[dot + 1..].to_lowercase();
            match ext_bucket(&ext) {
                Some("images") => {
                    if mtime(&md) >= base {
                        out[0] += 1;
                    }
                }
                Some("videos") => {
                    if mtime(&md) >= base {
                        out[1] += 1;
                    }
                }
                Some("audio") => {
                    if mtime(&md) >= base {
                        out[2] += 1;
                    }
                }
                _ => {}
            }
        }
    }
}

fn mtime(md: &std::fs::Metadata) -> f64 {
    md.modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn media_output_stats(slug: &str, det_dir: &Path) -> Map<String, Value> {
    let now = Instant::now();
    if let Ok(g) = out_cache().lock() {
        if let Some((t, out)) = g.get(slug) {
            if now.duration_since(*t) < Duration::from_secs_f64(10.0) {
                return out.clone();
            }
        }
    }
    // MEDIA_RUN_SINCE.get(slug) first — the stamp Start records — and only then
    // the process' own start time. Without the stamp a restart of the SAME pid
    // name would keep counting into the previous run's totals.
    let base = run_since_base(slug).or_else(|| proc_started(slug));
    let mut out = [0i64; 3];
    if let Some(base) = base {
        let mut roots: Vec<PathBuf> = Vec::new();
        if det_dir != Path::new("") {
            roots.push(det_dir.to_path_buf());
        }
        for p in extra_dirs(slug) {
            if let Some(p) = expand(p) {
                roots.push(p);
            }
        }
        for r in roots {
            if r.is_dir() {
                walk_media(&r, 0, base, &mut out);
            }
        }
    }
    let mut m = Map::new();
    m.insert("images".into(), serde_json::json!(out[0]));
    m.insert("videos".into(), serde_json::json!(out[1]));
    m.insert("audio".into(), serde_json::json!(out[2]));
    if let Ok(mut g) = out_cache().lock() {
        g.insert(slug.to_string(), (now, m.clone()));
    }
    m
}

/// media_backends_output_totals(): per-slug fresh counts, installed only,
/// in MEDIA_BACKENDS order — the input to totals_ledger::track_mb.
pub fn output_totals() -> Vec<(String, Map<String, Value>)> {
    let mut out = Vec::new();
    for (slug, dir_tmpl) in MEDIA_BACKENDS {
        if let Some(d) = detect_installed(slug, dir_tmpl) {
            out.push((slug.to_string(), media_output_stats(slug, &d)));
        }
    }
    out
}

// ---------------------------------------------------------------------------
// ComfyUI servers (_find_comfyui_servers) + history fetch
// ---------------------------------------------------------------------------

fn is_venv_python(tok: &str) -> bool {
    let norm = tok.replace('\\', "/");
    let base = norm.rsplit('/').next().unwrap_or("").to_lowercase();
    if !matches!(base.as_str(), "python" | "python.exe" | "python3" | "python3.exe") {
        return false;
    }
    format!("/{norm}").contains("/.venv/")
}

/// _comfyui_cmdline_match(cmd) — cmd is the space-joined cmdline.
pub(crate) fn comfyui_cmdline_match(cmd: &str) -> bool {
    if cmd.is_empty() {
        return false;
    }
    if cmd.contains("main.py") && (cmd.contains("ComfyUI") || cmd.contains("comfyui")) {
        return true;
    }
    let head = cmd.split_whitespace().next();
    if let Some(h) = head {
        if cmd.contains("main.py") && is_venv_python(h) {
            return true;
        }
    }
    if cmd.contains("comfyui-desktop") || cmd.contains("comfyui-standalone") {
        return true;
    }
    cmd.contains("ComfyUI-Installs")
}

/// inode -> port for every TCP LISTEN socket (/proc/net/tcp{,6}).
pub(crate) fn listen_inodes() -> HashMap<u64, u16> {
    let mut map = HashMap::new();
    for f in ["/proc/net/tcp", "/proc/net/tcp6"] {
        let Ok(txt) = std::fs::read_to_string(f) else { continue };
        for line in txt.lines().skip(1) {
            let fld: Vec<&str> = line.split_whitespace().collect();
            if fld.len() < 10 || fld[3] != "0A" {
                continue; // LISTEN
            }
            let port = match fld[1].rsplit(':').next().and_then(|h| u16::from_str_radix(h, 16).ok()) {
                Some(p) => p,
                None => continue,
            };
            if let Ok(ino) = fld[9].parse::<u64>() {
                if ino != 0 {
                    map.insert(ino, port);
                }
            }
        }
    }
    map
}

pub(crate) fn socket_inodes_of(pid: u32) -> Vec<u64> {
    let mut v = Vec::new();
    if let Ok(rd) = std::fs::read_dir(format!("/proc/{pid}/fd")) {
        for e in rd.flatten() {
            if let Ok(l) = std::fs::read_link(e.path()) {
                let s = l.to_string_lossy().to_string();
                if let Some(rest) = s.strip_prefix("socket:[") {
                    if let Some(num) = rest.strip_suffix(']') {
                        if let Ok(ino) = num.parse::<u64>() {
                            v.push(ino);
                        }
                    }
                }
            }
        }
    }
    v
}

pub fn find_comfyui_servers() -> Vec<(u16, u32)> {
    let mut servers: Vec<(u16, u32)> = Vec::new();
    let listeners = listen_inodes();
    if !listeners.is_empty() {
        for (pid, cmd) in procs::proc_snapshot() {
            if !comfyui_cmdline_match(&cmd) {
                continue;
            }
            for ino in socket_inodes_of(pid) {
                if let Some(port) = listeners.get(&ino) {
                    let pair = (*port, pid);
                    if !servers.contains(&pair) {
                        servers.push(pair);
                    }
                }
            }
        }
    }
    if !servers.is_empty() {
        servers.sort();
        return servers;
    }
    // fallback: process scan, port unknown -> default 8188 (first match only)
    for (pid, cmd) in procs::proc_snapshot() {
        if comfyui_cmdline_match(&cmd) {
            return vec![(8188, pid)];
        }
    }
    servers
}

/// GET /api/history?max_items=200 on every server (5 s each), merged with
/// h.update() semantics: later servers overwrite same-key payloads.
pub async fn fetch_history(
    client: &reqwest::Client,
    servers: &[(u16, u32)],
) -> Map<String, Value> {
    let mut history = Map::new();
    for (port, _pid) in servers {
        let url = format!("http://127.0.0.1:{port}/api/history?max_items=200");
        let resp = match client.get(&url).send().await {
            Ok(r) => r,
            Err(_) => continue,
        };
        let val = match resp.json::<Value>().await {
            Ok(v) => v,
            Err(_) => continue,
        };
        if let Value::Object(m) = val {
            for (k, v) in m {
                history.insert(k, v);
            }
        }
    }
    history
}
