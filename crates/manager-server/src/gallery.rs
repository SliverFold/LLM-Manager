//! F.2b — the media gallery (media_gallery.py + the /api/media/gallery routes).
//!
//! Registered only while MANAGER_GALLERY_OWNER=shell; unset flag = the
//! catch-all relays every gallery route untouched; Windows = never registered
//! (the routes are cfg(unix) in lib.rs), so everything here is POSIX-shaped
//! on purpose and the crate-wide Windows arm is the module's absence, not a
//! second implementation inside it.
//!
//! The scan reads the SAME roots as the Python module (ComfyUI shared output,
//! the seven non-LLM media backends x MEDIA_GALLERY_SUBDIRS, and the
//! platform.json media_gallery_dirs), keeps the SAME single global 60 s cache
//! (no param key — the route filters and sorts the cached lists afterwards),
//! collapses frame dumps the same way (>=100 media files in a subdir, >=80 %
//! of their names carrying a 3+ digit run), writes thumbs and previews into
//! the repo's config/media-thumbs|media-previews with the same sha1 keys, and
//! moves deleted files to the freedesktop Trash with a .trashinfo.
//!
//! Byte parity, not header parity: 404s are EMPTY bodies (Flask `return '',
//! 404`), JSON bodies go through the sorted-key jsonify responder, and a
//! crash mirrors the exception class Python would raise (AttributeError on a
//! non-dict body, TypeError on a non-str path, ValueError on a bad
//! offset/limit int, OverflowError/ValueError on int(nan)/int(inf)).

use crate::config_read::{json_status, paths};
use crate::config_write::crash_envelope;
use crate::flask_json::ApiResponse;
use crate::inst_probe::{expanduser, real, run_cmd_env, which};
use crate::media_backends_gen::{MEDIA_BACKENDS, MEDIA_BACKEND_META};
use axum::body::Body;
use axum::extract::Request;
use axum::http::{HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::Router;
use serde_json::{json, Map, Value};
use sha1::{Digest, Sha1};
use std::collections::HashSet;
use std::path::Path;
use std::sync::{Mutex, OnceLock};

pub fn activated() -> bool {
    matches!(
        std::env::var("MANAGER_GALLERY_OWNER").ok().as_deref(),
        Some(v) if v == "shell"
    )
}

pub fn routes() -> Router<crate::proxy::Proxy> {
    Router::new()
        .route("/", get(handle_index))
        .route("/thumb", get(handle_thumb))
        .route("/file", get(handle_file))
        .route("/preview", get(handle_preview))
        .route("/codec-test.mp4", get(handle_codec_test))
        .route("/trash", post(handle_trash))
        .route("/reveal", post(handle_reveal))
}

// ------------------------------------------------------------------ tables
// media_gallery.py's ext sets — splitext semantics: ext carries the dot.

const IMAGE_EXTS: &[&str] = &[".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff"];
const VIDEO_EXTS: &[&str] = &[".mp4", ".webm", ".mkv", ".mov", ".avi", ".m4v"];
const AUDIO_EXTS: &[&str] = &[".mp3", ".wav", ".flac", ".ogg", ".m4a", ".opus", ".aac"];
const SKIP_DIRS: &[&str] = &["node_modules", "__pycache__", ".git", ".cache", ".thumbnails"];
const SCAN_TTL: f64 = 60.0;

/// media_gallery.py probes these six spellings under EVERY non-llm backend's
/// home dir (the 'llm' kind check is an exact match, so koboldcpp's
/// 'llm/image/story' and fugue's 'video/image/audio' stay in the gallery).
const GALLERY_SUBS: &[&str] = &[
    "output", "outputs", "Output", "generated", "InvokeAI/output", "ComfyUI/output",
];

// ------------------------------------------------------------------ helpers

fn epoch_secs() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn sha1_hex(s: &str) -> String {
    let mut h = Sha1::new();
    h.update(s.as_bytes());
    h.finalize().iter().map(|b| format!("{b:02x}")).collect()
}

/// os.path.splitext on a basename: leading dots never start an extension,
/// and the LAST dot wins. '.png' -> '', '..png' -> '', 'a..png' -> '.png',
/// 'a.' -> '.'.
fn splitext_ext(name: &str) -> String {
    let bytes = name.as_bytes();
    let mut i = 0usize;
    while i < bytes.len() && bytes[i] == b'.' {
        i += 1;
    }
    match name.rfind('.') {
        Some(sep) if sep >= i && sep >= 1 => name[sep..].to_ascii_lowercase(),
        _ => String::new(),
    }
}

fn kind_of_ext(ext: &str) -> Option<&'static str> {
    if IMAGE_EXTS.contains(&ext) {
        Some("image")
    } else if VIDEO_EXTS.contains(&ext) {
        Some("video")
    } else if AUDIO_EXTS.contains(&ext) {
        Some("audio")
    } else {
        None
    }
}

/// os.path.join for the posix-shaped strings this module carries.
fn join(base: &str, name: &str) -> String {
    if base.ends_with('/') {
        format!("{base}{name}")
    } else {
        format!("{base}/{name}")
    }
}

fn basename(p: &str) -> String {
    match p.rfind('/') {
        Some(i) => p[i + 1..].to_string(),
        None => p.to_string(),
    }
}

fn dirname(p: &str) -> String {
    match p.rfind('/') {
        Some(0) => "/".to_string(),
        Some(i) => p[..i].to_string(),
        None => String::new(),
    }
}

/// os.path.relpath(path, start) for already-absolute, already-clean paths:
/// common prefix, '..' for every remaining start component.
fn relpath(path: &str, start: &str) -> String {
    let pc: Vec<&str> = path.split('/').filter(|s| !s.is_empty() && *s != ".").collect();
    let sc: Vec<&str> = start.split('/').filter(|s| !s.is_empty() && *s != ".").collect();
    let mut common = 0usize;
    while common < pc.len() && common < sc.len() && pc[common] == sc[common] {
        common += 1;
    }
    let mut parts: Vec<String> = vec!["..".to_string(); sc.len() - common];
    parts.extend(pc[common..].iter().map(|s| s.to_string()));
    if parts.is_empty() {
        ".".to_string()
    } else {
        parts.join("/")
    }
}

/// Python int(str): optional sign, ASCII whitespace, single '_' BETWEEN
/// digits. Out-of-i64 magnitudes fold to the i64 sentinels — every caller
/// here clamps or slices, where the sentinel behaves like the bigint.
fn py_int_str(s: &str) -> Option<i64> {
    let t = s.trim_matches(|c: char| c.is_ascii_whitespace());
    let (neg, rest) = match t.strip_prefix('-') {
        Some(r) => (true, r),
        None => (false, t.strip_prefix('+').unwrap_or(t)),
    };
    if rest.is_empty() || !rest.bytes().all(|b| b.is_ascii_digit() || b == b'_') {
        return None;
    }
    if rest.starts_with('_') || rest.ends_with('_') || rest.contains("__") {
        return None;
    }
    let digits: String = rest.chars().filter(|c| *c != '_').collect();
    match digits.parse::<i64>() {
        Ok(v) => Some(if neg { -v } else { v }),
        Err(_) => Some(if neg { i64::MIN } else { i64::MAX }),
    }
}

/// int(float): nan raises ValueError, inf raises OverflowError; magnitudes
/// past 2^52 are already whole, so {:.0} there and a truncating cast below.
fn py_int_f64(x: f64) -> Result<String, &'static str> {
    if x.is_nan() {
        return Err("ValueError");
    }
    if !x.is_finite() {
        return Err("OverflowError");
    }
    if x.abs() < (1i64 << 52) as f64 {
        Ok(((x as i64) as i128).to_string())
    } else {
        Ok(format!("{x:.0}"))
    }
}

/// Python float(str): ASCII whitespace ok, single '_' BETWEEN digits only
/// ('1_0' -> 10.0, '_1' / '1__0' / '1_.' rejected), then the usual parse.
fn py_float_str(s: &str) -> Option<f64> {
    let t = s.trim_matches(|c: char| c.is_ascii_whitespace());
    let bytes = t.as_bytes();
    for (i, b) in bytes.iter().enumerate() {
        if *b == b'_' {
            let dig = |j: isize| -> bool {
                j >= 0 && (j as usize) < bytes.len() && bytes[j as usize].is_ascii_digit()
            };
            if !dig(i as isize - 1) || !dig(i as isize + 1) {
                return None;
            }
        }
    }
    let cleaned: String = t.chars().filter(|c| *c != '_').collect();
    cleaned.parse::<f64>().ok()
}

fn stat_mtime(fp: &Path) -> Option<f64> {
    std::fs::metadata(fp)
        .ok()?
        .modified()
        .ok()?
        .duration_since(std::time::UNIX_EPOCH)
        .ok()
        .map(|d| d.as_secs_f64())
}

fn is_file(fp: &str) -> bool {
    std::fs::metadata(fp).map(|m| m.is_file()).unwrap_or(false)
}

/// datetime.strftime('%Y-%m-%dT%H:%M:%S') in local time (libc::localtime_r,
/// the benchmarks.rs pattern).
fn local_stamp() -> String {
    use std::os::raw::c_char;
    let secs = epoch_secs() as libc::time_t;
    let mut tm = unsafe { std::mem::zeroed::<libc::tm>() };
    if unsafe { libc::localtime_r(&secs, &mut tm) }.is_null() {
        return String::new();
    }
    let mut buf = [0 as c_char; 32];
    let fmt = std::ffi::CString::new("%Y-%m-%dT%H:%M:%S").unwrap();
    let n = unsafe { libc::strftime(buf.as_mut_ptr(), 32, fmt.as_ptr(), &tm) };
    if n == 0 {
        return String::new();
    }
    unsafe { std::ffi::CStr::from_ptr(buf.as_ptr()) }.to_string_lossy().into_owned()
}

// ------------------------------------------------------------------ roots

fn repo_dir() -> Option<&'static Path> {
    let p = paths();
    p.repo_dir.as_deref()
}

fn thumb_dir() -> Option<String> {
    repo_dir().map(|r| join(&r.to_string_lossy(), "config/media-thumbs"))
}

fn preview_dir() -> Option<String> {
    repo_dir().map(|r| join(&r.to_string_lossy(), "config/media-previews"))
}

/// gallery_roots(): ComfyUI four, then the seven media backends x their
/// subdirs, then platform.json custom dirs — deduped by realpath, dirs only.
fn gallery_roots() -> Vec<(String, String)> {
    let mut roots: Vec<(String, String)> = Vec::new();
    let mut add = |label: &str, path: String| {
        let p = real(&expanduser(&path));
        if std::fs::metadata(&p).map(|m| m.is_dir()).unwrap_or(false)
            && !roots.iter().any(|(_, r)| *r == p)
        {
            roots.push((label.to_string(), p));
        }
    };
    for p in [
        "~/ComfyUI-Shared/output",
        "~/ComfyUI/output",
        "~/ComfyUI-plain/output",
    ] {
        add("ComfyUI", p.to_string());
    }
    // The kind/name side of the same dicts: skip entries whose kind is
    // EXACTLY 'llm'; home must exist; then the six subdirs are probed.
    // try/except Exception in Python: a broken installer import just skips
    // the whole backend block (nothing here can raise, so nothing can skip).
    for (slug, kind, name) in MEDIA_BACKEND_META {
        if kind == "llm" {
            continue;
        }
        let dir = MEDIA_BACKENDS
            .iter()
            .find(|(s, _)| *s == slug)
            .map(|(_, d)| *d)
            .unwrap_or("");
        let home_str = if dir.is_empty() { format!("~/{slug}") } else { dir.to_string() };
        let home = expanduser(&home_str);
        if std::fs::metadata(&home).map(|m| m.is_dir()).unwrap_or(false) {
            let label = if name.is_empty() { slug } else { name };
            for sub in GALLERY_SUBS {
                add(label, join(&home, sub));
            }
        }
    }
    // load_platform_config().get('media_gallery_dirs', []) — plain dir
    // strings, all labeled 'Custom'. A non-str entry raises inside the
    // Python try/except Exception: the entry AND every later one are lost.
    if let Some(cfg) = paths().config_dir.as_ref() {
        if let Some(text) = std::fs::read_to_string(cfg.join("platform.json")).ok() {
            if let Ok(v) = serde_json::from_str::<Value>(&text) {
                if let Some(list) = v.get("media_gallery_dirs").and_then(Value::as_array) {
                    for e in list {
                        match e.as_str() {
                            Some(dir) => add("Custom", dir.to_string()),
                            None => break,
                        }
                    }
                }
            }
        }
    }
    roots
}

/// under_root(): realpath(expanduser(path)), kept only if it IS a root or
/// lives under one.
fn under_root(path: &str) -> Option<String> {
    let rp = real(&expanduser(path));
    gallery_roots()
        .into_iter()
        .find(|(_, root)| rp == *root || rp.starts_with(&format!("{root}/")))
        .map(|_| rp)
}

// ------------------------------------------------------------------ scan

fn seq_re() -> &'static regex::Regex {
    static RE: OnceLock<regex::Regex> = OnceLock::new();
    RE.get_or_init(|| regex::Regex::new(r"\d{3,}").unwrap())
}

fn is_sequence(names: &[String]) -> bool {
    if names.len() < 100 {
        return false;
    }
    let numbered = names.iter().filter(|n| seq_re().is_match(n)).count();
    (numbered as f64) >= (names.len() as f64) * 0.8
}

type Media = Vec<(String, String, u64, f64)>; // (name, fp, size, mtime)

/// The single global scan cache — no param key, exactly like _scan_cache.
static SCAN_CACHE: Mutex<Option<(f64, Value)>> = Mutex::new(None);

fn cache_get(now: f64) -> Option<Value> {
    let guard = SCAN_CACHE.lock().unwrap_or_else(|e| e.into_inner());
    let (at, data) = guard.as_ref()?;
    if now - at < SCAN_TTL {
        Some(data.clone())
    } else {
        None
    }
}

fn cache_put(now: f64, data: &Value) {
    *SCAN_CACHE.lock().unwrap_or_else(|e| e.into_inner()) = Some((now, data.clone()));
}

fn scan_gallery(refresh: bool) -> Value {
    let now = epoch_secs();
    if !refresh {
        if let Some(hit) = cache_get(now) {
            return hit;
        }
    }
    let data = build_scan(now);
    cache_put(now, &data);
    data
}

fn build_scan(now: f64) -> Value {
    let home = expanduser("~");
    let mut files: Vec<Value> = Vec::new();
    let mut sequences: Vec<Value> = Vec::new();
    let mut roots_out: Vec<Value> = Vec::new();
    let mut total_files = 0usize;
    let mut total_seqs = 0usize;
    let mut total_size = 0u64;

    for (label, root) in gallery_roots() {
        let n_files_before = files.len();
        let n_seqs_before = sequences.len();
        let mut root_size = 0u64;
        let rel_root = relpath(&root, &home);

        let mut stack = vec![root.clone()];
        while let Some(dirpath) = stack.pop() {
            let rd = match std::fs::read_dir(&dirpath) {
                Ok(r) => r,
                Err(_) => continue,
            };
            let mut dirnames: Vec<String> = Vec::new();
            let mut filenames: Vec<String> = Vec::new();
            for entry in rd.flatten() {
                let name = entry.file_name().to_string_lossy().into_owned();
                // os.walk uses entry.is_dir() WITHOUT following symlinks for
                // the walk decision; symlinked dirs are never descended
                // (followlinks=False).
                let is_dir = entry
                    .path()
                    .symlink_metadata()
                    .map(|m| m.is_dir())
                    .unwrap_or(false);
                if is_dir {
                    dirnames.push(name);
                } else {
                    filenames.push(name);
                }
            }
            dirnames.sort();
            dirnames.retain(|d| !SKIP_DIRS.contains(&d.as_str()) && !d.starts_with('.'));

            let rel = relpath(&dirpath, &root);
            let folder = if rel == "." {
                rel_root.clone()
            } else {
                format!("{rel_root}/{rel}")
            };

            let mut media: Media = Vec::new();
            for fnm in &filenames {
                let ext = splitext_ext(fnm);
                if kind_of_ext(&ext).is_none() {
                    continue;
                }
                let fp = join(&dirpath, fnm);
                let md = match std::fs::metadata(&fp) {
                    Ok(m) => m,
                    Err(_) => continue,
                };
                if md.len() == 0 {
                    continue;
                }
                let mt = md
                    .modified()
                    .ok()
                    .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                    .map(|d| d.as_secs_f64())
                    .unwrap_or(0.0);
                media.push((fnm.clone(), fp, md.len(), mt));
            }

            if dirpath != root && !media.is_empty() && is_sequence(&media.iter().map(|m| m.0.clone()).collect::<Vec<_>>()) {
                let mut names: Vec<String> = media.iter().map(|m| m.0.clone()).collect();
                names.sort();
                let sample = media
                    .iter()
                    .find(|m| m.0 == names[names.len() / 2])
                    .cloned()
                    .unwrap_or_else(|| media[0].clone());
                let size: u64 = media.iter().map(|m| m.2).sum();
                let mtime = media.iter().map(|m| m.3).fold(0.0f64, f64::max);
                let ext = splitext_ext(&sample.0);
                sequences.push(json!({
                    "app": label,
                    "count": media.len(),
                    "ext": ext,
                    "folder": folder,
                    "kind": kind_of_ext(&ext).unwrap_or("image"),
                    "mtime": mtime,
                    "name": basename(&dirpath),
                    "path": dirpath,
                    "sample": sample.1,
                    "size": size,
                }));
                total_size += size;
                root_size += size;
                // The whole dump is one card: never walk into it.
                dirnames.clear();
            } else {
                for (fnm, fp, size, mt) in media {
                    let ext = splitext_ext(&fnm);
                    let kind = match kind_of_ext(&ext) {
                        Some(k) => k,
                        None => continue,
                    };
                    files.push(json!({
                        "app": label,
                        "ext": ext,
                        "folder": folder,
                        "kind": kind,
                        "mtime": mt,
                        "name": fnm,
                        "path": fp,
                        "size": size,
                    }));
                    total_size += size;
                    root_size += size;
                }
            }

            for d in dirnames.iter().rev() {
                stack.push(join(&dirpath, d));
            }
        }

        let n_files = files.len() - n_files_before;
        let n_seqs = sequences.len() - n_seqs_before;
        roots_out.push(json!({
            "app": label,
            "files": n_files,
            "path": root,
            "sequences": n_seqs,
            "size": root_size,
            }));
        total_files += n_files;
        total_seqs += n_seqs;
    }

    // Python sorts both lists by mtime with reverse=True — a stable
    // descending sort, ties keep walk order.
    files.sort_by(|a, b| {
        b.get("mtime").and_then(Value::as_f64)
            .unwrap_or(0.0)
            .total_cmp(&a.get("mtime").and_then(Value::as_f64).unwrap_or(0.0))
    });
    sequences.sort_by(|a, b| {
        b.get("mtime").and_then(Value::as_f64)
            .unwrap_or(0.0)
            .total_cmp(&a.get("mtime").and_then(Value::as_f64).unwrap_or(0.0))
    });

    json!({
        "at": now,
        "ffmpeg": which("ffmpeg").is_some(),
        "files": files,
        "roots": roots_out,
        "sequences": sequences,
        "success": true,
        "totals": {"files": total_files, "sequences": total_seqs, "size": total_size},
    })
}

// ------------------------------------------------------------------ thumb

fn thumb_for(path: &str, t: Option<&str>) -> Result<Option<String>, &'static str> {
    let Some(rp) = under_root(path) else { return Ok(None) };
    if !is_file(&rp) {
        return Ok(None);
    }
    let ext = splitext_ext(&basename(&rp));
    let kind = match kind_of_ext(&ext) {
        Some(k @ ("image" | "video")) => k,
        _ => return Ok(None),
    };
    // float(mtime) if the param was given, else the file's own stat; a bad
    // param falls back to the stat (the isfile check above already passed).
    let mt = match t {
        None => match stat_mtime(Path::new(&rp)) {
            Some(v) => v,
            None => return Ok(None),
        },
        Some(s) => match py_float_str(s) {
            Some(v) => v,
            None => match stat_mtime(Path::new(&rp)) {
                Some(v) => v,
                None => 0.0, // `mt = ... if os.path.isfile(rp) else 0` — isfile passed, but be literal
            },
        },
    };
    // int(mt) is computed in the KEY expression — a nan/inf 't' crashes
    // there, after the 404 gates but before any cache lookup.
    let imt = py_int_f64(mt)?;
    let dir = match thumb_dir() {
        Some(d) => d,
        None => return Ok(None),
    };
    let key = format!("{}.jpg", &sha1_hex(&format!("{rp}|{imt}"))[..20]);
    let out = join(&dir, &key);
    if is_file(&out) {
        return Ok(Some(out));
    }
    // os.makedirs BEFORE the which probe — Python creates the cache dir even
    // when no ffmpeg exists to fill it.
    let _ = std::fs::create_dir_all(&dir);
    let ffmpeg = match which("ffmpeg") {
        Some(f) => f.to_string_lossy().into_owned(),
        None => {
            // With no ffmpeg the 'thumb' of an image IS the image.
            return Ok(if kind == "image" { Some(rp) } else { None });
        }
    };
    let tmp = format!("{out}.tmp.jpg");
    // subprocess.run(timeout=12): TimeoutExpired/OSError returns None and
    // leaves any partial tmp on disk — the tmp is NOT promoted, NOT cleaned.
    if run_timeout(&[ffmpeg.as_str(), "-y", "-loglevel", "quiet", "-i", rp.as_str(),
                     "-frames:v", "1", "-vf", "scale='min(400,iw)':-2", tmp.as_str()], 12)
        .is_none()
    {
        return Ok(None);
    }
    if is_file(&tmp) && std::fs::metadata(&tmp).map(|m| m.len()).unwrap_or(0) > 0 {
        if std::fs::rename(&tmp, &out).is_ok() {
            return Ok(Some(out));
        }
    }
    let _ = std::fs::remove_file(&tmp);
    Ok(None)
}

/// subprocess.run(capture_output=True, timeout=T) for the gallery's ffmpeg
/// calls: Some(exit code) when the child exited, None on spawn failure
/// (OSError) or when it was killed at the timeout (TimeoutExpired).
fn run_timeout(argv: &[&str], timeout_s: u64) -> Option<i32> {
    use std::process::Stdio;
    let (head, rest) = argv.split_first()?;
    let mut child = std::process::Command::new(head)
        .args(rest)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(timeout_s);
    loop {
        match child.try_wait() {
            Ok(Some(st)) => return Some(st.code().unwrap_or(0)),
            Ok(None) => {}
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                return None;
            }
        }
        if std::time::Instant::now() >= deadline {
            let _ = child.kill();
            let _ = child.wait();
            return None;
        }
        std::thread::sleep(std::time::Duration::from_millis(20));
    }
}

// ------------------------------------------------------------------ preview

static PREVIEW_BUSY: std::sync::LazyLock<Mutex<HashSet<String>>> =
    std::sync::LazyLock::new(|| Mutex::new(HashSet::new()));

fn preview_for(path: &str) -> Option<String> {
    let rp = under_root(path)?;
    if !is_file(&rp) {
        return None;
    }
    let ext = splitext_ext(&basename(&rp));
    let kind = match kind_of_ext(&ext) {
        Some(k @ ("video" | "audio")) => k,
        _ => return None,
    };
    let md = std::fs::metadata(&rp).ok()?;
    let mt = md.modified().ok()?.duration_since(std::time::UNIX_EPOCH).ok()?.as_secs_f64();
    if md.len() > 600 * 1024 * 1024 {
        return None;
    }
    let tag = if kind == "audio" { "opus-96" } else { "vp8-720" };
    let key = format!("{}.webm", &sha1_hex(&format!("{rp}|{}|{tag}", mt as i64))[..20]);
    let dir = preview_dir()?;
    let out = join(&dir, &key);
    if is_file(&out) {
        return Some(out);
    }
    let ffmpeg = which("ffmpeg")?.to_string_lossy().into_owned();
    {
        let mut busy = PREVIEW_BUSY.lock().unwrap_or_else(|e| e.into_inner());
        if busy.contains(&key) {
            drop(busy);
            // Already encoding: wait for the other pass instead of starting
            // a second VP8 encode (Python waits on an Event; polling the
            // output file reaches the same answer).
            let until = epoch_secs() + 180.0;
            while epoch_secs() < until {
                if is_file(&out) {
                    return Some(out);
                }
                std::thread::sleep(std::time::Duration::from_millis(250));
            }
            return None;
        }
        busy.insert(key.clone());
    }
    let result = encode_preview(&ffmpeg, &rp, kind == "audio", &out);
    PREVIEW_BUSY.lock().unwrap_or_else(|e| e.into_inner()).remove(&key);
    result
}

fn encode_preview(ffmpeg: &str, rp: &str, audio: bool, out: &str) -> Option<String> {
    let tmp = format!("{out}.tmp.webm");
    let _ = std::fs::create_dir_all(dirname(out).as_str());
    if audio {
        run_cmd_env(
            &[ffmpeg, "-y", "-loglevel", "quiet", "-i", rp, "-vn",
              "-c:a", "libopus", "-b:a", "96k", "-ac", "2", tmp.as_str()],
            180,
            &[],
        );
    } else {
        run_cmd_env(
            &[ffmpeg, "-y", "-loglevel", "quiet", "-i", rp,
              "-vf", "scale='min(1280,iw)':-2",
              "-c:v", "libvpx", "-crf", "32", "-b:v", "0", "-cpu-used", "5",
              "-c:a", "libopus", "-b:a", "96k", "-ac", "2", tmp.as_str()],
            180,
            &[],
        );
    }
    if is_file(&tmp) && std::fs::metadata(&tmp).map(|m| m.len()).unwrap_or(0) > 0 {
        if std::fs::rename(&tmp, out).is_ok() {
            return Some(out.to_string());
        }
    }
    let _ = std::fs::remove_file(&tmp);
    None
}

// ------------------------------------------------------------------ codec clip

fn codec_test_clip() -> Option<String> {
    let dir = preview_dir()?;
    let target = join(&dir, "codec-test.mp4");
    if is_file(&target) {
        return Some(target);
    }
    let ffmpeg = which("ffmpeg")?.to_string_lossy().into_owned();
    let tmp = format!("{target}.tmp.mp4");
    let _ = std::fs::create_dir_all(&dir);
    // The try/except wraps BOTH the run and the tmp check: a timeout or a
    // spawn failure skips the promotion entirely and cleans up. (The preview
    // encoder is the opposite — there the except just `pass`es INTO the
    // check — so that one still uses run_cmd_env.)
    if run_timeout(
        &[
            ffmpeg.as_str(), "-y", "-loglevel", "quiet",
            "-f", "lavfi", "-i", "color=c=black:s=32x32:r=8",
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
            "-t", "0.3",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-profile:v", "baseline", "-level", "3.0",
            "-movflags", "+faststart",
            "-c:a", "aac", "-b:a", "32k", tmp.as_str(),
        ],
        30,
    )
    .is_some()
        && is_file(&tmp)
        && std::fs::metadata(&tmp).map(|m| m.len()).unwrap_or(0) > 0
    {
        if std::fs::rename(&tmp, &target).is_ok() {
            return Some(target);
        }
    }
    if is_file(&tmp) {
        let _ = std::fs::remove_file(&tmp);
    }
    None
}

// ------------------------------------------------------------------ trash

fn trash_dir_for(rp: &str) -> String {
    let home_trash = expanduser("~/.local/share/Trash");
    let parent = {
        let d = dirname(rp);
        if d.is_empty() { "/".to_string() } else { d }
    };
    let dev = |p: &str| -> Option<u64> {
        std::fs::metadata(p).ok().map(|m| {
            use std::os::unix::fs::MetadataExt;
            m.dev()
        })
    };
    match (dev(&parent), dev(&home_trash)) {
        (Some(a), Some(b)) if a == b => return home_trash,
        (Some(_), Some(_)) => {}
        _ => return home_trash, // OSError branch: the home trash anyway
    }
    let mut base = parent;
    while base != "/" && !std::fs::metadata(&base).map(|m| m.is_dir()).unwrap_or(false) {
        base = dirname(&base);
    }
    let uid = unsafe { libc::getuid() };
    let tdir = join(&base, &format!(".Trash-{uid}"));
    if std::fs::create_dir_all(join(&tdir, "files")).is_ok() {
        tdir
    } else {
        home_trash
    }
}

/// shutil.move: rename, and on cross-device failure copy-then-delete.
fn move_all(from: &str, to: &str) -> Result<(), String> {
    if std::fs::rename(from, to).is_ok() {
        return Ok(());
    }
    fn copy_all(from: &Path, to: &Path) -> std::io::Result<()> {
        let md = from.symlink_metadata()?;
        if md.is_dir() {
            std::fs::create_dir_all(to)?;
            for entry in std::fs::read_dir(from)? {
                let e = entry?;
                copy_all(&e.path(), &to.join(e.file_name()))?;
            }
        } else if md.is_symlink() {
            let tgt = std::fs::read_link(from)?;
            std::os::unix::fs::symlink(tgt, to)?;
        } else {
            std::fs::copy(from, to)?;
        }
        Ok(())
    }
    copy_all(Path::new(from), Path::new(to)).map_err(|e| e.to_string())?;
    std::fs::remove_dir_all(from)
        .or_else(|_| std::fs::remove_file(from))
        .map_err(|e| e.to_string())
}

/// → (moved, message). Err("OSError") mirrors the UNGUARDED os.makedirs in
/// Python: that exception escapes to_trash and the route answers 500.
fn to_trash(path: &str) -> Result<(bool, String), &'static str> {
    let rp = match under_root(path) {
        Some(rp) => rp,
        None => return Ok((false, "not a gallery path (or already gone)".into())),
    };
    // os.path.exists: follows symlinks, counts dirs — not metadata().is_file().
    if !Path::new(&rp).exists() {
        return Ok((false, "not a gallery path (or already gone)".into()));
    }
    let name = basename(&rp);
    let tdir = trash_dir_for(&rp);
    let files_dir = join(&tdir, "files");
    let info_dir = join(&tdir, "info");
    for d in [&files_dir, &info_dir] {
        if std::fs::create_dir_all(d).is_err() {
            return Err("OSError");
        }
    }
    let mut dest = join(&files_dir, &name);
    let mut n = 1usize;
    while Path::new(&dest).exists() {
        dest = join(&files_dir, &format!("{name}.{n}"));
        n += 1;
    }
    let info_name = basename(&dest);
    if let Err(e) = move_all(&rp, &dest) {
        return Ok((false, e));
    }
    // Still trashed even if the annotation fails.
    let info = format!("[Trash Info]\nPath={rp}\nDeleteDate={}\n", local_stamp());
    let _ = std::fs::write(join(&info_dir, &format!("{info_name}.trashinfo")), info);
    Ok((true, dest))
}

// ------------------------------------------------------------------ reveal

pub(crate) fn reveal_path(rp: &str) -> (bool, String) {
    let folder = if std::fs::metadata(rp).map(|m| m.is_dir()).unwrap_or(false) {
        rp.to_string()
    } else {
        dirname(rp)
    };
    let mut env: Vec<(String, String)> = std::env::vars().collect();
    let has = |k: &str| env.iter().any(|(n, v)| n == k && !v.is_empty());
    if !has("DISPLAY") && !has("WAYLAND_DISPLAY") {
        env.push(("DISPLAY".into(), ":0".into()));
        let uid = unsafe { libc::getuid() };
        let runtime = format!("/run/user/{uid}");
        if std::fs::metadata(join(&runtime, "wayland-0")).map(|m| m.is_dir()).unwrap_or(false) {
            env.push(("WAYLAND_DISPLAY".into(), "wayland-0".into()));
            env.push(("XDG_RUNTIME_DIR".into(), runtime));
        }
    }
    for opener in ["xdg-open", "dolphin", "nautilus"] {
        let mut cmd = std::process::Command::new(opener);
        cmd.arg(&folder)
            .envs(env.iter().cloned())
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null());
        #[cfg(unix)]
        {
            use std::os::unix::process::CommandExt;
            cmd.process_group(0);
        }
        if cmd.spawn().is_ok() {
            return (true, opener.to_string());
        }
    }
    (false, "no file manager found (xdg-open/dolphin/nautilus)".into())
}

// ------------------------------------------------------------------ gc
//
// media_gallery.py starts these as daemon threads at boot — one pass each,
// no loop, no delay. There is NO name filter: every file in the cache dir
// older than the cutoff goes, .tmp.jpg partials included. The whole loop
// sits inside one try, so the first failing remove aborts the rest.

fn cache_gc(dir: &Path, max_age_days: f64) {
    let cutoff = epoch_secs() - max_age_days * 86400.0;
    let rd = match std::fs::read_dir(dir) {
        Ok(rd) => rd,
        Err(_) => return, // FileNotFoundError/OSError: pass
    };
    for entry in rd {
        let fp = match entry {
            Ok(e) => e.path(),
            Err(_) => return,
        };
        let md = match std::fs::metadata(&fp) {
            Ok(md) => md,
            Err(_) => return,
        };
        if !md.is_file() {
            continue;
        }
        let mtime = md
            .modified()
            .ok()
            .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
            .map(|d| d.as_secs_f64())
            .unwrap_or(0.0);
        if mtime >= cutoff {
            continue;
        }
        if std::fs::remove_file(&fp).is_err() {
            return; // OSError escapes the for, caught by the outer try
        }
    }
}

/// The two startup threads (thumbs 30 d, previews 14 d). Runs against the
/// repo's config/media-thumbs|media-previews whether or not this process
/// owns the gallery routes — the Python app starts them unconditionally.
pub fn start_gc() {
    std::thread::spawn(|| {
        if let Some(dir) = thumb_dir() {
            cache_gc(Path::new(&dir), 30.0);
        }
        if let Some(dir) = preview_dir() {
            cache_gc(Path::new(&dir), 14.0);
        }
    });
}

// ------------------------------------------------------------------ handlers

fn query_pairs(uri_and_query: Option<&str>) -> Vec<(String, String)> {
    let Some(q) = uri_and_query.and_then(|u| u.split_once('?')).map(|x| x.1) else {
        return Vec::new();
    };
    q.split('&')
        .filter(|p| !p.is_empty())
        .map(|p| match p.split_once('=') {
            Some((k, v)) => (
                urldecode(k),
                urldecode(v),
            ),
            None => (urldecode(p), String::new()),
        })
        .collect()
}

fn urldecode(s: &str) -> String {
    let bytes = s.as_bytes();
    let mut out: Vec<u8> = Vec::with_capacity(bytes.len());
    let mut i = 0usize;
    while i < bytes.len() {
        match bytes[i] {
            b'%' if i + 2 < bytes.len() => {
                if let Ok(v) = u8::from_str_radix(&s[i + 1..i + 3], 16) {
                    out.push(v);
                    i += 3;
                } else {
                    out.push(b'%');
                    i += 1;
                }
            }
            b'+' => {
                out.push(b' ');
                i += 1;
            }
            c => {
                out.push(c);
                i += 1;
            }
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn get_param(pairs: &[(String, String)], key: &str) -> Option<String> {
    // request.args.get takes the FIRST occurrence.
    pairs.iter().find(|(k, _)| k == key).map(|(_, v)| v.clone())
}

async fn body_of(req: &mut Request) -> Value {
    let body = std::mem::replace(req.body_mut(), Body::empty());
    let bytes = axum::body::to_bytes(body, 8 * 1024 * 1024).await.unwrap_or_default();
    // request.get_json(silent=True) or {}: an unparseable/empty/null/falsy
    // body is the empty object; a TRUTHY non-dict stays truthy for the
    // body.get AttributeError the handlers turn into the crash envelope.
    let v: Value = serde_json::from_slice(&bytes).unwrap_or(Value::Null);
    if !crate::service_cfg::py_truth(&v) {
        return Value::Object(Map::new());
    }
    v
}

/// ServeFile keeps Flask send_file(conditional=True)'s behaviour: full 200,
/// single/multi-part Range, 416 — so the caller's REAL request must come
/// through, not a rebuilt empty one.
async fn serve_path(req: Request, path: String) -> Response {
    use tower::ServiceExt;
    let svc = tower_http::services::ServeFile::new(path);
    match svc.oneshot(req).await {
        Ok(resp) => resp.into_response(),
        Err(_) => Response::builder()
            .status(StatusCode::NOT_FOUND)
            .body(Body::empty())
            .unwrap(),
    }
}

fn not_found() -> Response {
    Response::builder()
        .status(StatusCode::NOT_FOUND)
        .body(Body::empty())
        .unwrap()
}

// ---- GET /api/media/gallery

async fn handle_index(req: Request) -> Response {
    let uri = req.uri().path_and_query().map(|pq| pq.as_str()).unwrap_or("/");
    let pairs = query_pairs(Some(uri));
    let refresh = get_param(&pairs, "refresh").map(|v| v == "1").unwrap_or(false);
    let data = tokio::task::block_in_place(|| scan_gallery(refresh));

    let mut files: Vec<Value> = data.get("files").and_then(Value::as_array).cloned().unwrap_or_default();

    if let Some(t) = get_param(&pairs, "type") {
        if t == "image" || t == "video" || t == "audio" {
            files.retain(|f| f.get("kind").and_then(Value::as_str) == Some(t.as_str()));
        }
    }
    let app_ = get_param(&pairs, "app");
    if let Some(a) = &app_ {
        if !a.is_empty() {
            files.retain(|f| f.get("app").and_then(Value::as_str) == Some(a.as_str()));
        }
    }
    let q = get_param(&pairs, "q").unwrap_or_default().to_lowercase();
    if !q.is_empty() {
        files.retain(|f| {
            f.get("name")
                .and_then(Value::as_str)
                .map(|n| n.to_lowercase().contains(&q))
                .unwrap_or(false)
                || f.get("folder")
                    .and_then(Value::as_str)
                    .map(|d| d.to_lowercase().contains(&q))
                    .unwrap_or(false)
        });
    }
    let sort = get_param(&pairs, "sort").unwrap_or_else(|| "newest".into());
    files.sort_by(|a, b| {
        let (ak, bk) = if sort == "largest" {
            (
                a.get("size").and_then(Value::as_u64).unwrap_or(0) as f64,
                b.get("size").and_then(Value::as_u64).unwrap_or(0) as f64,
            )
        } else {
            (
                a.get("mtime").and_then(Value::as_f64).unwrap_or(0.0),
                b.get("mtime").and_then(Value::as_f64).unwrap_or(0.0),
            )
        };
        if sort == "oldest" {
            ak.total_cmp(&bk)
        } else {
            bk.total_cmp(&ak)
        }
    });
    let offset = match py_int_str(&get_param(&pairs, "offset").unwrap_or_else(|| "0".into())) {
        Some(v) => v.max(0) as usize,
        None => return crash_envelope("ValueError"),
    };
    let limit = match py_int_str(&get_param(&pairs, "limit").unwrap_or_else(|| "300".into())) {
        Some(v) => v.max(1).min(1000) as usize,
        None => return crash_envelope("ValueError"),
    };
    let start = offset.min(files.len());
    let sliced: Vec<Value> = files[start..files.len().min(start + limit)].to_vec();
    let filtered = files.len();
    let resp = json!({
        "at": data.get("at").cloned().unwrap_or(json!(null)),
        "ffmpeg": data.get("ffmpeg").cloned().unwrap_or(json!(true)),
        "files": sliced,
        "filtered": filtered,
        "roots": data.get("roots").cloned().unwrap_or(json!([])),
        "sequences": data.get("sequences").cloned().unwrap_or(json!([])),
        "success": true,
        "totals": data.get("totals").cloned().unwrap_or(json!({"files": 0, "sequences": 0, "size": 0})),
    });
    ApiResponse(resp).into_response()
}

// ---- GET /api/media/gallery/thumb

async fn handle_thumb(req: Request) -> Response {
    let uri = req.uri().path_and_query().map(|pq| pq.as_str()).unwrap_or("/");
    let pairs = query_pairs(Some(uri));
    let path = get_param(&pairs, "path").unwrap_or_default();
    let t = get_param(&pairs, "t");
    let tp = tokio::task::block_in_place(|| thumb_for(&path, t.as_deref()));
    match tp {
        Ok(Some(p)) => serve_path(req, p).await,
        Ok(None) => not_found(),
        Err(ty) => crash_envelope(ty),
    }
}

// ---- GET /api/media/gallery/file

async fn handle_file(req: Request) -> Response {
    let uri = req.uri().path_and_query().map(|pq| pq.as_str()).unwrap_or("/");
    let pairs = query_pairs(Some(uri));
    let path = get_param(&pairs, "path").unwrap_or_default();
    match tokio::task::block_in_place(|| under_root(&path)) {
        Some(rp) if is_file(&rp) => serve_path(req, rp).await,
        _ => not_found(),
    }
}

// ---- GET /api/media/gallery/preview

async fn handle_preview(req: Request) -> Response {
    let uri = req.uri().path_and_query().map(|pq| pq.as_str()).unwrap_or("/");
    let pairs = query_pairs(Some(uri));
    let path = get_param(&pairs, "path").unwrap_or_default();
    let pp = tokio::task::block_in_place(|| preview_for(&path));
    match pp {
        Some(p) => serve_path(req, p).await,
        None => not_found(),
    }
}

// ---- GET /api/media/gallery/codec-test.mp4

async fn handle_codec_test(req: Request) -> Response {
    let p = tokio::task::block_in_place(codec_test_clip);
    match p {
        Some(p) => {
            let mut resp = serve_path(req, p).await;
            resp.headers_mut().insert(
                axum::http::header::CACHE_CONTROL,
                HeaderValue::from_static("public, max-age=86400"),
            );
            resp
        }
        None => not_found(),
    }
}

// ---- POST /api/media/gallery/trash

async fn handle_trash(mut req: Request) -> Response {
    let body = body_of(&mut req).await;
    let Some(obj) = body.as_object() else {
        return crash_envelope("AttributeError"); // body.get on a truthy non-dict
    };
    // paths = body.get('paths') or ([body['path']] if body.get('path') else [])
    let pv = obj.get("paths").filter(|v| crate::service_cfg::py_truth(v));
    let items: Vec<Value> = match pv {
        Some(Value::Array(list)) => list.clone(),
        Some(Value::String(s)) => s.chars().map(|c| json!(c)).collect(), // for p in 'abc': chars
        Some(Value::Object(m)) => m.keys().map(|k| json!(k)).collect(), // for p in dict: keys
        Some(Value::Number(_) | Value::Bool(_)) => {
            return crash_envelope("TypeError") // for p in 5: TypeError
        }
        Some(Value::Null) | None => {
            let q = obj.get("path").filter(|v| crate::service_cfg::py_truth(v));
            match q {
                Some(v) => vec![v.clone()],
                None => Vec::new(),
            }
        }
    };
    if items.is_empty() {
        return json_status(
            StatusCode::BAD_REQUEST,
            json!({"message": "no paths", "success": false}),
        );
    }
    let mut results: Vec<Value> = Vec::new();
    let mut ok_n = 0usize;
    for item in &items {
        let Some(p) = item.as_str() else {
            // _real_safe(non-str) raises TypeError: the whole request dies.
            return crash_envelope("TypeError");
        };
        let (ok, msg) = match tokio::task::block_in_place(|| to_trash(p)) {
            Ok(v) => v,
            Err(ty) => return crash_envelope(ty), // unguarded os.makedirs
        };
        results.push(json!({"message": msg, "ok": ok, "path": p}));
        if ok {
            ok_n += 1;
        }
    }
    tokio::task::block_in_place(|| {
        scan_gallery(true); // the index must forget what we trashed
    });
    ApiResponse(json!({
        "results": results,
        "success": ok_n > 0,
        "trashed": ok_n,
    }))
    .into_response()
}

// ---- POST /api/media/gallery/reveal

async fn handle_reveal(mut req: Request) -> Response {
    let body = body_of(&mut req).await;
    let path = match body.as_object() {
        Some(obj) => match obj.get("path") {
            None | Some(Value::Null) => String::new(),
            Some(Value::String(s)) => s.clone(),
            Some(v) if crate::service_cfg::py_truth(v) => {
                // under_root(non-str) -> expanduser(int) -> TypeError
                return crash_envelope("TypeError");
            }
            Some(_) => String::new(), // falsy: `or ''`
        },
        None => return crash_envelope("AttributeError"), // truthy non-dict (body_of folded falsy)
    };
    let rp = match tokio::task::block_in_place(|| under_root(&path)) {
        Some(rp) => rp,
        None => {
            return json_status(
                StatusCode::INTERNAL_SERVER_ERROR,
                json!({"message": "not a gallery path", "success": false}),
            )
        }
    };
    let (ok, msg) = tokio::task::block_in_place(|| reveal_path(&rp));
    let status = if ok { StatusCode::OK } else { StatusCode::INTERNAL_SERVER_ERROR };
    json_status(status, json!({"message": msg, "success": ok}))
}

// ------------------------------------------------------------------ tests

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn splitext_matches_python() {
        assert_eq!(splitext_ext("a.png"), ".png");
        assert_eq!(splitext_ext("A.PNG"), ".png");
        assert_eq!(splitext_ext(".png"), "");
        assert_eq!(splitext_ext("..png"), "");
        assert_eq!(splitext_ext("a..png"), ".png");
        assert_eq!(splitext_ext(".hidden.png"), ".png");
        assert_eq!(splitext_ext("a."), ".");
        assert_eq!(splitext_ext("noext"), "");
    }

    #[test]
    fn kinds() {
        assert_eq!(kind_of_ext(".tiff"), Some("image"));
        assert_eq!(kind_of_ext(".mp4"), Some("video"));
        assert_eq!(kind_of_ext(".opus"), Some("audio"));
        assert_eq!(kind_of_ext(".saf"), None);
        assert_eq!(kind_of_ext(""), None);
    }

    #[test]
    fn relpath_home_shaped() {
        assert_eq!(relpath("/home/j/ComfyUI/output", "/home/j"), "ComfyUI/output");
        assert_eq!(relpath("/home/j", "/home/j"), ".");
        assert_eq!(relpath("/mnt/x/out", "/home/j"), "../../mnt/x/out");
        assert_eq!(relpath("/home/j/a/b", "/home/j/a"), "b");
    }

    #[test]
    fn py_int_str_cases() {
        assert_eq!(py_int_str("5"), Some(5));
        assert_eq!(py_int_str(" +5 "), Some(5));
        assert_eq!(py_int_str("-3"), Some(-3));
        assert_eq!(py_int_str("1_000"), Some(1000));
        assert_eq!(py_int_str("1__0"), None);
        assert_eq!(py_int_str("_1"), None);
        assert_eq!(py_int_str("5.0"), None);
        assert_eq!(py_int_str(""), None);
    }

    #[test]
    fn py_int_f64_cases() {
        assert_eq!(py_int_f64(5.9), Ok("5".into()));
        assert_eq!(py_int_f64(-5.9), Ok("-5".into()));
        assert!(py_int_f64(f64::NAN).is_err());
        assert!(py_int_f64(f64::INFINITY).is_err());
    }

    #[test]
    fn sequence_gate() {
        let names: Vec<String> = (0..100).map(|i| format!("frame_{i:04}.png")).collect();
        assert!(is_sequence(&names));
        let few: Vec<String> = (0..99).map(|i| format!("frame_{i:04}.png")).collect();
        assert!(!is_sequence(&few));
        let nonum: Vec<String> = (0..200).map(|i| format!("nomatch{i}x.png")).collect();
        assert!(!is_sequence(&nonum));
    }

    #[test]
    fn under_root_rejects_outside() {
        assert!(under_root("/etc/passwd").is_none());
    }

    #[test]
    fn cache_gc_age_and_abort_semantics() {
        // mirrors the Python loop: NO name filter (tmp partials go too),
        // stale by mtime, a missing dir is silently fine
        let base = std::env::temp_dir().join(format!("gcreport{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&base);
        let dir = base.join("thumbs");
        std::fs::create_dir_all(&dir).unwrap();
        let old = dir.join("a.jpg");
        let old_tmp = dir.join("b.jpg.tmp.jpg"); // no filter: this dies too
        let fresh = dir.join("c.jpg");
        for f in [&old, &old_tmp, &fresh] {
            std::fs::write(f, b"x").unwrap();
        }
        // age the first two to epoch+100 via utimensat
        for f in [&old, &old_tmp] {
            let c = std::ffi::CString::new(f.to_str().unwrap()).unwrap();
            let ts = [
                libc::timespec { tv_sec: 100, tv_nsec: 0 },
                libc::timespec { tv_sec: 100, tv_nsec: 0 },
            ];
            unsafe { libc::utimensat(libc::AT_FDCWD, c.as_ptr(), ts.as_ptr(), 0) };
        }
        cache_gc(&dir, 30.0);
        assert!(!old.exists() && !old_tmp.exists() && fresh.exists());
        // missing dir = no panic, no error
        cache_gc(&base.join("nope"), 30.0);
        std::fs::remove_dir_all(&base).ok();
    }
}
