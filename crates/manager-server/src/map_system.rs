// Phase I.1c part 3: GET /api/models/map/system + POST /api/models/map/reveal.
//
// Ported verbatim from app.py's map-system block (app.py:15024–15307):
//   _du_gb, _human_size_to_gb, _map_system_docker (images/containers/volumes),
//   _map_system_venvs, _map_system_chats, the OpenViking du block, the
//   60-second cache with stale-while-revalidate (TTL 60 at app.py:15032), and
//   the config/model-map-system.json persist + boot-seed round trip.
// Reveal ports app.py's reveal_any (POST /api/models/map/reveal): expanduser,
// realpath, exists, then the same finder cascade the gallery's reveal uses
// (gallery.rs::reveal_path).
//
// Cross-engine concurrency note (same as map/delete's store note): the
// results file lives in the shared config dir, and the shell and the backend
// each rescan on their own TTL — whichever scanned last writes the file. Both
// formats are identical, so the next boot of either engine seeds from it.
//
// Windows = the routes are never registered (the Model Map owner flag is
// unix-only), same as model_map.rs/model_write.rs; this module still compiles
// there, so the Windows gate keeps covering it.

use crate::config_read;
use crate::config_write;
use crate::flask_json::ApiResponse;
// gallery is a cfg(unix) module; see the reveal call for the Windows arm.
#[cfg(unix)]
use crate::gallery;
use crate::hermes_card;
use crate::model_scan;
use crate::proxy;
use crate::service_cfg::py_truth;
use crate::totals_ledger::py_round_n;
use crate::wall;
use axum::extract::{ConnectInfo, State};
use axum::response::IntoResponse;
use serde_json::{json, Map, Value};
use std::collections::BTreeSet;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{LazyLock, Mutex, OnceLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

/// MAP_SYSTEM_TTL (app.py:15032).
const TTL: f64 = 60.0;
/// Body cap shared with the other model writes (model_write.rs).
const MAX_WRITE_BODY: usize = 4 * 1024 * 1024;

/// _map_system_venvs' PRUNE (app.py) — the venv walk never descends these.
/// The set is deliberately HOME-shaped (models/Documents/Desktop pruned to
/// keep the du/walk cost off the biggest trees); .hermes is pruned here and
/// re-added as the installs candidate below.
const PRUNE: [&str; 11] = [
    "node_modules",
    ".git",
    "models",
    ".cache",
    ".lmstudio",
    "ComfyUI-Shared",
    "Documents",
    "Desktop",
    ".hermes",
    "paiton-vllm-plugin",
    "vllm-models",
];

/// Path.home(): $HOME (or the pwd entry), matching manager_net's helper.
fn home() -> PathBuf {
    manager_net::home::home_dir().unwrap_or_else(|| PathBuf::from("."))
}

fn unix_now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

// ---------------------------------------------------------------- cache
// MAP_SYSTEM_CACHE + the results-file seed. The backend seeds at import; the
// shell can't run code at daemon start, so the seed is lazy (first request).
// MAP_SYSTEM_RESCAN becomes the tokio FG mutex + the BG_SCAN flag: a stale
// serve spawns at most one background rescan (try_lock semantics), forced and
// cold scans serialize on FG.
struct SysCache {
    at: f64,
    data: Option<Value>,
}
static CACHE: OnceLock<Mutex<SysCache>> = OnceLock::new();
static SEED: OnceLock<()> = OnceLock::new();
static BG_SCAN: AtomicBool = AtomicBool::new(false);
static FG_SCAN: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

fn cache() -> &'static Mutex<SysCache> {
    CACHE.get_or_init(|| Mutex::new(SysCache { at: 0.0, data: None }))
}

fn results_file() -> Option<PathBuf> {
    config_read::paths()
        .config_dir
        .as_ref()
        .map(|d| d.join("model-map-system.json"))
}

/// _map_system_load_persisted: ignore a missing/corrupt file; keep only a
/// dict with both a docker and a venvs key.
fn load_persisted() -> Option<Value> {
    let path = results_file()?;
    let text = std::fs::read_to_string(path).ok()?;
    let v: Value = serde_json::from_str(&text).ok()?;
    let obj = v.as_object()?;
    if obj.get("docker")?.is_null() || obj.get("venvs")?.is_null() {
        return None;
    }
    Some(Value::Object(obj.clone()))
}

// ---------------------------------------------------------------- du/size
/// _du_gb: `du -sb` first; on failure (missing du, non-zero, timeout) fall
//  back to a Python-side walk with the same deadline, symlinks skipped, and
//  a timed-out walk reporting 0.0 rather than a half-sum.
fn du_gb(path: &Path, limit: Duration) -> f64 {
    let mut cmd = Command::new("du");
    cmd.arg("-sb").arg(path);
    if let Some(out) = hermes_card::run_bounded(&mut cmd, limit, &[]) {
        // du prints "<bytes>\t<path>"; a non-zero exit prints nothing there.
        if let Some(bytes) = out
            .split_whitespace()
            .next()
            .and_then(|t| t.parse::<u64>().ok())
        {
            return py_round_n(bytes as f64 / 1024f64.powi(3), 3);
        }
    }
    let deadline = Instant::now() + limit;
    let mut total: u64 = 0;
    let mut stack = vec![path.to_path_buf()];
    while let Some(dir) = stack.pop() {
        if let Ok(rd) = std::fs::read_dir(&dir) {
            for ent in rd.flatten() {
                let ft = match ent.file_type() {
                    Ok(t) => t,
                    Err(_) => continue, // scandir's inner try/except
                };
                if ft.is_symlink() {
                    continue;
                }
                if ft.is_dir() {
                    stack.push(ent.path());
                } else if let Ok(m) = std::fs::metadata(ent.path()) {
                    total += m.len();
                }
            }
        }
        if Instant::now() > deadline {
            return 0.0;
        }
    }
    py_round_n(total as f64 / 1024f64.powi(3), 3)
}

/// _human_size_to_gb: regex parse + unit multipliers + 1024**3.
fn human_size_to_gb(txt: &str) -> f64 {
    static RE: LazyLock<regex::Regex> =
        LazyLock::new(|| regex::Regex::new(r"^([\d.]+)\s*([BKMGT]?)[Bb]?(?:\s|$)").unwrap());
    let mult = |u: &str| -> f64 {
        match u {
            "K" => 1024.0,
            "M" => 1024f64.powi(2),
            "G" => 1024f64.powi(3),
            "T" => 1024f64.powi(4),
            _ => 1.0,
        }
    };
    match RE.captures(txt) {
        // A bare "87." parses in Python's float(); Rust's doesn't. Docker
        // never prints one, and the Python version raises uncaught if it did.
        Some(caps) => {
            let num = caps[1].trim_end_matches('.');
            let num = num.trim_end_matches('.');
            let value: f64 = num.parse().unwrap_or(0.0);
            value * mult(&caps[2]) / 1024f64.powi(3)
        }
        None => 0.0,
    }
}

/// Local-time '%Y-%m-%dT%H:%M:%S' — datetime.now().isoformat(timespec="seconds")
/// (same libc approach as benchmarks.rs::local_ymdhm; no chrono).
fn local_iso() -> String {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as libc::time_t)
        .unwrap_or(0);
    let mut tm = unsafe { std::mem::zeroed::<libc::tm>() };
    #[cfg(not(windows))]
    if unsafe { libc::localtime_r(&secs, &mut tm) }.is_null() {
        return String::new();
    }
    #[cfg(windows)]
    if unsafe { libc::localtime_s(&mut tm, &secs) } != 0 {
        return String::new();
    }
    format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}",
        tm.tm_year + 1900,
        tm.tm_mon + 1,
        tm.tm_mday,
        tm.tm_hour,
        tm.tm_min,
        tm.tm_sec
    )
}

// ---------------------------------------------------------------- docker
/// _map_system_docker: three independent docker CLI calls; any failure keeps
//  that section's defaults (subprocess errors) while a non-zero exit still
//  replaces it with whatever stdout produced (run_bounded keeps stdout).
fn docker_section() -> Value {
    let mut out = Map::new();
    out.insert("images".into(), json!([]));
    out.insert("images_total_gb".into(), json!(0));
    out.insert("containers".into(), json!([]));
    out.insert("containers_total_gb".into(), json!(0));
    out.insert("volumes".into(), json!([]));
    out.insert("volumes_total_gb".into(), json!(0));

    // Images: NDJSON {{json .}} — this docker CLI answers Repository/Tag/ID
    // (NOT RepoTags): '<none>' repos become 'dangling <ID12>', a real repo
    // keeps 'repo:tag' unless the tag is empty or '<none>'. SizeBytes is only
    // consulted when present; the human 'Size' column fills in otherwise.
    let mut cmd = Command::new("docker");
    cmd.args(["images", "--format", "{{json .}}"]);
    if let Some(stdout) = hermes_card::run_bounded(&mut cmd, Duration::from_secs(20), &[]) {
        let mut imgs: Vec<Value> = Vec::new();
        for line in stdout.lines() {
            if line.trim().is_empty() {
                continue;
            }
            let d: Value = match serde_json::from_str(line) {
                Ok(v) => v,
                Err(_) => continue,
            };
            let Some(d) = d.as_object() else { continue }; // d.get -> AttributeError
            let repo = match d.get("Repository") {
                Some(Value::String(t)) if !t.is_empty() => t.clone(),
                _ => "<none>".to_string(),
            };
            let tag = d.get("Tag").and_then(Value::as_str).unwrap_or("").to_string();
            let name = if repo == "<none>" {
                format!("dangling {}", &d.get("ID").and_then(Value::as_str).unwrap_or("")[..d.get("ID").and_then(Value::as_str).unwrap_or("").chars().take(12).count()])
            } else if !tag.is_empty() && tag != "<none>" {
                format!("{repo}:{tag}")
            } else {
                repo.clone()
            };
            let size_gb = match d.get("SizeBytes") {
                Some(Value::Number(n)) => n.as_f64().unwrap_or(0.0) / 1024f64.powi(3),
                _ => human_size_to_gb(d.get("Size").and_then(Value::as_str).unwrap_or("0B")),
            };
            imgs.push(json!({"name": name, "size_gb": py_round_n(size_gb, 2)}));
        }
        imgs.sort_by(|a, b| {
            b["size_gb"]
                .as_f64()
                .partial_cmp(&a["size_gb"].as_f64())
                .unwrap_or(std::cmp::Ordering::Equal)
        });
        let total: f64 = imgs.iter().filter_map(|i| i["size_gb"].as_f64()).sum();
        out.insert("images".into(), Value::Array(imgs));
        out.insert("images_total_gb".into(), json!(py_round_n(total, 1)));
    }

    // Containers: ps -as, "name|status|size"; the size regex matches only the
    // leading number+unit of "1.05kB (1.05kB)".
    static RE_C: LazyLock<regex::Regex> =
        LazyLock::new(|| regex::Regex::new(r"^([\d.]+\s*[BKMGT]?B?)").unwrap());
    let mut cmd = Command::new("docker");
    cmd.args(["ps", "-as", "--format", "{{.Names}}|{{.Status}}|{{.Size}}"]);
    if let Some(stdout) = hermes_card::run_bounded(&mut cmd, Duration::from_secs(20), &[]) {
        let mut conts: Vec<Value> = Vec::new();
        for line in stdout.lines() {
            let parts: Vec<&str> = line.split('|').collect();
            if parts.len() < 3 {
                continue;
            }
            let raw = RE_C
                .captures(parts[2])
                .map(|c| c[1].to_string())
                .unwrap_or_else(|| "0B".to_string());
            conts.push(json!({
                "name": parts[0],
                "status": parts[1],
                "size_gb": py_round_n(human_size_to_gb(&raw), 2),
            }));
        }
        conts.sort_by(|a, b| {
            b["size_gb"]
                .as_f64()
                .partial_cmp(&a["size_gb"].as_f64())
                .unwrap_or(std::cmp::Ordering::Equal)
        });
        let total: f64 = conts.iter().filter_map(|c| c["size_gb"].as_f64()).sum();
        out.insert("containers".into(), Value::Array(conts));
        out.insert("containers_total_gb".into(), json!(py_round_n(total, 2)));
    }

    // Volumes: names from volume ls, sizes from the `system df -v` section —
    // a state machine over the report: only "Local Volumes" feeds it, the
    // name is every column except the size column, and a size column must be
    // pure digits (app.py:15156–15160).
    let mut names: Vec<String> = Vec::new();
    let mut cmd = Command::new("docker");
    cmd.args(["volume", "ls", "--format", "{{.Name}}"]);
    let names_ok = match hermes_card::run_bounded(&mut cmd, Duration::from_secs(20), &[]) {
        Some(stdout) => {
            names = stdout.lines().filter(|l| !l.trim().is_empty()).map(String::from).collect();
            true
        }
        None => false,
    };
    if names_ok {
        let mut sizes: std::collections::HashMap<String, String> = Default::default();
        let mut cmd = Command::new("docker");
        cmd.args(["system", "df", "-v"]);
        if let Some(dfv) = hermes_card::run_bounded(&mut cmd, Duration::from_secs(30), &[]) {
            let mut in_vol = false;
            for line in dfv.lines() {
                let line = line.trim();
                if line.starts_with("Local Volumes") {
                    in_vol = true;
                    continue;
                }
                if !in_vol || line.is_empty() {
                    continue;
                }
                if line == "VOLUME NAME" || line.starts_with('-') {
                    continue;
                }
                if line.starts_with("CONTAINER ID")
                    || line.starts_with("REPOSITORY")
                    || line.starts_with("Images")
                    || line.starts_with("Container")
                {
                    break;
                }
                let parts: Vec<&str> = line.split_whitespace().collect();
                if parts.len() >= 3 && parts[parts.len() - 2].bytes().all(|b| b.is_ascii_digit()) {
                    let name = parts[..parts.len() - 2].join(" ");
                    *sizes.entry(name).or_insert_with(|| parts[parts.len() - 1].to_string()) =
                        parts[parts.len() - 1].to_string();
                } else if parts.len() == 2 {
                    *sizes
                        .entry(parts[0].to_string())
                        .or_insert_with(|| parts[1].to_string()) = parts[1].to_string();
                }
            }
        }
        let mut vols: Vec<Value> = names
            .iter()
            .map(|n| {
                let raw = sizes.get(n).cloned().unwrap_or_default();
                json!({"name": n, "size_gb": py_round_n(human_size_to_gb(&raw), 2)})
            })
            .collect();
        vols.sort_by(|a, b| {
            b["size_gb"]
                .as_f64()
                .partial_cmp(&a["size_gb"].as_f64())
                .unwrap_or(std::cmp::Ordering::Equal)
        });
        let total: f64 = vols.iter().filter_map(|v| v["size_gb"].as_f64()).sum();
        out.insert("volumes".into(), Value::Array(vols));
        out.insert("volumes_total_gb".into(), json!(py_round_n(total, 1)));
    }
    Value::Object(out)
}

// ------------------------------------------------------------------ venvs
/// _map_system_venvs: walk HOME topdown, stop descending at depth 4, skip
//  the prune dirs, keep dirs holding a pyvenv.cfg, add .hermes/installs.
fn venvs_section(home: &Path) -> Value {
    let mut found: BTreeSet<String> = Default::default();
    if let Ok(md) = std::fs::metadata(home) {
        if md.is_dir() {
            let mut stack: Vec<(PathBuf, usize)> = vec![(home.to_path_buf(), 0)];
            while let Some((dir, depth)) = stack.pop() {
                if depth >= 4 {
                    continue; // dirnames[:] = [] + continue: files not checked
                }
                if let Ok(rd) = std::fs::read_dir(&dir) {
                    let mut files_here_pyvenv = false;
                    for ent in rd.flatten() {
                        let ft = match ent.file_type() {
                            Ok(t) => t,
                            Err(_) => continue,
                        };
                        // os.walk follows symlinked dirs into dirnames but
                        // never descends them (followlinks=False); file_type()
                        // keeps symlinked dirs out of the stack either way.
                        if ft.is_dir() {
                            if PRUNE.contains(&ent.file_name().to_string_lossy().as_ref()) {
                                continue;
                            }
                            stack.push((ent.path(), depth + 1));
                        } else if ent.file_name() == "pyvenv.cfg" {
                            files_here_pyvenv = true;
                        }
                    }
                    if files_here_pyvenv {
                        found.insert(dir.to_string_lossy().into_owned());
                    }
                }
            }
            let cand = home.join(".hermes").join("installs");
            if std::fs::metadata(&cand).map(|m| m.is_dir()).unwrap_or(false) {
                found.insert(cand.to_string_lossy().into_owned());
            }
        }
    }
    let mut venvs: Vec<Value> = found
        .iter()
        .map(|v| json!({"path": v, "size_gb": du_gb(Path::new(v), Duration::from_secs(60))}))
        .collect();
    venvs.sort_by(|a, b| {
        b["size_gb"]
            .as_f64()
            .partial_cmp(&a["size_gb"].as_f64())
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    Value::Array(venvs)
}

// ------------------------------------------------------------------ chats
/// _map_system_chats: count files + bytes under each Hermes profile's
//  sessions dir, plus the legacy dir and LM Studio's conversations.
fn count_sessions(dir: &Path) -> (u64, u64) {
    if !std::fs::metadata(dir).map(|m| m.is_dir()).unwrap_or(false) {
        return (0, 0);
    }
    // rglob('*'): ** does not descend symlinked dirs; is_file() follows a
    // symlinked file and takes the target's size.
    let mut n = 0u64;
    let mut sz = 0u64;
    let mut stack = vec![dir.to_path_buf()];
    while let Some(d) = stack.pop() {
        if let Ok(rd) = std::fs::read_dir(&d) {
            for ent in rd.flatten() {
                let ft = match ent.file_type() {
                    Ok(t) => t,
                    Err(_) => continue,
                };
                if ft.is_dir() {
                    stack.push(ent.path());
                } else if let Ok(m) = std::fs::metadata(ent.path()) {
                    if m.is_file() {
                        n += 1;
                        sz += m.len();
                    }
                }
            }
        }
    }
    (n, sz)
}

fn chats_section() -> Value {
    let home = home();
    // installer.hermes_root(): HERMES_HOME else ~/.hermes (hermes_card reads
    // the same env; None can't happen on unix).
    let hermes = hermes_card::hermes_root().unwrap_or_else(|| home.join(".hermes"));
    let prof_root = hermes.join("profiles");
    let mut out: Vec<Value> = Vec::new();
    if std::fs::metadata(&prof_root).map(|m| m.is_dir()).unwrap_or(false) {
        let mut profiles: Vec<PathBuf> = std::fs::read_dir(&prof_root)
            .map(|rd| {
                rd.flatten()
                    .filter_map(|e| {
                        let p = e.path();
                        let name = p.file_name()?.to_string_lossy().into_owned();
                        (!name.starts_with('.') && p.is_dir()).then_some(p)
                    })
                    .collect()
            })
            .unwrap_or_default();
        profiles.sort_by_key(|p| {
            p.file_name().unwrap_or_default().to_string_lossy().into_owned()
        });
        // Python appends EVERY profile dir, even one with no sessions.
        for p in profiles {
            let (n, sz) = count_sessions(&p.join("sessions"));
            out.push(json!({
                "name": format!("Hermes \u{b7} {}", p.file_name().unwrap_or_default().to_string_lossy()),
                "files": n,
                "size_gb": py_round_n(sz as f64 / 1024f64.powi(3), 3),
            }));
        }
    }
    // The default profile lives at the root; `if n or sz:` tests the ROUNDED
    // size, so a sub-half-gigabyte... which at round(,3) only zeroes at 0.
    let (n, sz) = count_sessions(&hermes.join("sessions"));
    let sz = py_round_n(sz as f64 / 1024f64.powi(3), 3);
    if n > 0 || sz != 0.0 {
        out.push(json!({"name": "Hermes \u{b7} default", "files": n, "size_gb": sz}));
    }
    let (n, sz) = count_sessions(&home.join(".lmstudio").join("conversations"));
    if n > 0 {
        out.push(json!({
            "name": "LM Studio",
            "files": n,
            "size_gb": py_round_n(sz as f64 / 1024f64.powi(3), 3),
        }));
    }
    out.sort_by(|a, b| {
        b["size_gb"]
            .as_f64()
            .partial_cmp(&a["size_gb"].as_f64())
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    Value::Array(out)
}

// ------------------------------------------------------------------ scan
/// _map_system_scan: compose docker + venvs + chats + OpenViking + the
//  computed-at stamp, keep remembered sizes for sections whose du returned
//  0 (the `or prev.get(...)` chains), persist atomically, update the cache.
fn scan_system() -> Value {
    let prev = cache().lock().unwrap().data.clone().unwrap_or(Value::Null);
    let mut data = Map::new();
    data.insert("docker".into(), docker_section());
    let home = home();
    let mut venvs = venvs_section(&home);
    data.insert("venvs".into(), venvs.clone());
    data.insert("chats".into(), chats_section());

    // OpenViking: flat keys; a 0.0 du keeps the remembered value (`or prev`).
    let prev_ov = prev
        .get("memory")
        .and_then(|m| m.get("openviking"))
        .cloned()
        .unwrap_or(Value::Null);
    let remembered = |key: &str| -> f64 {
        prev_ov.get(key).and_then(Value::as_f64).unwrap_or(0.0)
    };
    let ov_dir = home.join(".openviking");
    let mut ov = Map::new();
    ov.insert("path".into(), json!(ov_dir.to_string_lossy()));
    let size = du_gb(&ov_dir, Duration::from_secs(30));
    ov.insert("size_gb".into(), json!(if size != 0.0 { size } else { remembered("size_gb") }));
    let ws = ov_dir.join("workspace");
    let size = du_gb(&ws, Duration::from_secs(30));
    ov.insert("workspace_gb".into(), json!(if size != 0.0 { size } else { remembered("workspace_gb") }));
    let mo = ov_dir.join("models");
    let size = du_gb(&mo, Duration::from_secs(30));
    ov.insert("models_gb".into(), json!(if size != 0.0 { size } else { remembered("models_gb") }));
    data.insert("memory".into(), json!({"openviking": Value::Object(ov)}));
    data.insert("computed_at".into(), json!(local_iso()));

    // Remembered venv sizes (a du miss keeps the previous number).
    let prev_venvs: std::collections::HashMap<String, f64> = prev
        .get("venvs")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(|v| {
                    Some((v.get("path")?.as_str()?.to_string(), v.get("size_gb")?.as_f64()?))
                })
                .collect()
        })
        .unwrap_or_default();
    if let Some(arr) = venvs.as_array_mut() {
        for v in arr.iter_mut() {
            let zero = v["size_gb"].as_f64().unwrap_or(0.0) == 0.0;
            if zero {
                if let Some(prev_size) = v
                    .get("path")
                    .and_then(Value::as_str)
                    .and_then(|p| prev_venvs.get(p))
                    .copied()
                {
                    if prev_size != 0.0 {
                        v["size_gb"] = json!(prev_size);
                    }
                }
            }
        }
    }
    data.insert("venvs".into(), venvs);

    // _map_system_persist: indent=2 JSON in the shared config dir, tmp+rename
    // (write_json_atomic_style private=false — same style as model-ignore).
    if let Some(path) = results_file() {
        // A failed write only loses the remembered sizes (Python's try/except).
        let _ = config_write::write_json_atomic_style(&path, &Value::Object(data.clone()), false, 2, true);
    }
    Value::Object(data)
}

// ----------------------------------------------------------------- serve
/// GET /api/models/map/system. Serves the fresh cache, or the stale cache
//  while one background rescan runs (TTL 60), or blocks on a scan when
//  forced/cold — the exact shape of the MAP_SYSTEM_CACHE block.
pub async fn handle_system_get(
    State(proxy): State<proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    req: axum::extract::Request,
) -> axum::response::Response {
    if config_read::paths().config_dir.is_none() {
        return config_write::relay_untouched(proxy, req).await;
    }
    // Same table as /api/models/map: hardware, loaders, model paths.
    let headers = req.headers().clone();
    if let Some(deny) = wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    // request.args.get("refresh") == "1": the FIRST refresh= pair decides.
    let force = req
        .uri()
        .query()
        .map(|q| {
            q.split('&')
                .find_map(|kv| {
                    let (k, v) = kv.split_once('=').unwrap_or((kv, ""));
                    (k == "refresh").then_some(v)
                })
                .map(|v| v == "1")
                .unwrap_or(false)
        })
        .unwrap_or(false);
    let body = serve_system(force).await;
    (axum::http::StatusCode::OK, ApiResponse(body)).into_response()
}

async fn serve_system(force: bool) -> Value {
    SEED.get_or_init(|| {
        // The backend seeds at import; the shell seeds on first request.
        let mut g = cache().lock().unwrap();
        if g.data.is_none() {
            g.data = load_persisted();
        }
    });
    {
        let g = cache().lock().unwrap();
        if !force && g.data.is_some() && unix_now() - g.at < TTL {
            return g.data.clone().unwrap();
        }
    }
    if !force && cache().lock().unwrap().data.is_some() {
        // Stale-while-revalidate: MAP_SYSTEM_RESCAN try_lock == FG free + the
        // one-slot BG_SCAN flag; the request answers with the stale data.
        if FG_SCAN.try_lock().is_ok() && !BG_SCAN.swap(true, Ordering::SeqCst) {
            tokio::task::spawn_blocking(|| {
                let v = scan_system();
                let mut g = cache().lock().unwrap();
                g.at = unix_now();
                g.data = Some(v);
                BG_SCAN.store(false, Ordering::SeqCst);
            });
        }
        if let Some(d) = cache().lock().unwrap().data.clone() {
            return d;
        }
        // A scan completed between the checks; fall through like Python does
        // when the cache turns non-None mid-block.
    }
    let _fg = FG_SCAN.lock().await;
    let v = tokio::task::spawn_blocking(scan_system)
        .await
        .unwrap_or(Value::Null);
    let mut g = cache().lock().unwrap();
    g.at = unix_now();
    g.data = Some(v.clone());
    v
}

// ---------------------------------------------------------------- reveal
/// POST /api/models/map/reveal: app.py reveal_any — expanduser, realpath,
//  exists, then the gallery's finder cascade (xdg-open/dolphin/nautilus).
pub async fn handle_map_reveal(
    State(proxy): State<proxy::Proxy>,
    req: axum::extract::Request,
) -> axum::response::Response {
    if config_read::paths().config_dir.is_none() {
        return config_write::relay_untouched(proxy, req).await;
    }
    wall::serve_local_write(proxy, req, MAX_WRITE_BODY, move |b| map_reveal(&b)).await
}

fn map_reveal(body: &[u8]) -> axum::response::Response {
    let data: Value = serde_json::from_slice(body).unwrap_or_else(|_| Value::Object(Map::new()));
    if !data.is_object() && py_truth(&data) {
        return config_write::crash_envelope("AttributeError");
    }
    let p = match data.get("path") {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Null) | None => String::new(),
        // expanduser(5) -> TypeError, uncaught (Flask 500 HTML shape).
        Some(v) if py_truth(v) => return config_write::crash_envelope("TypeError"),
        Some(_) => String::new(), // falsy: `or ''`
    };
    // os.path.realpath raises ValueError on embedded NULs -> 'bad path'
    // (expanduser is pure string work, so the NUL is already in p).
    if p.contains('\0') {
        return config_read::json_status(
            axum::http::StatusCode::OK,
            json!({"success": false, "error": "bad path"}),
        );
    }
    let expanded = model_scan::expand(&p);
    // os.path.realpath never fails and resolves '' to the CWD; canonicalize
    // covers existing paths exactly, and its error path lands on the same
    // exists() answer below for missing ones (norm-preserved fallback).
    let rp: PathBuf = if expanded.is_empty() {
        std::env::current_dir().unwrap_or_default()
    } else {
        std::fs::canonicalize(&expanded)
            .unwrap_or_else(|_| PathBuf::from(crate::model_write::py_normpath(&expanded)))
    };
    if !rp.exists() {
        return config_read::json_status(
            axum::http::StatusCode::OK,
            json!({"success": false, "error": "path does not exist"}),
        );
    }
    // block_in_place: the opener spawns are quick but the cascade is sync.
    // Windows never registers this route (the reveal relays to app.py's
    // explorer.exe branch), so the Windows arm only has to compile.
    #[cfg(unix)]
    let (ok, msg) = tokio::task::block_in_place(|| gallery::reveal_path(&rp.to_string_lossy()));
    #[cfg(not(unix))]
    let (ok, msg) = (false, String::from("reveal is unix-only in the shell"));
    let payload = if ok {
        json!({"success": true, "via": msg})
    } else {
        json!({"success": false, "error": msg})
    };
    config_read::json_status(axum::http::StatusCode::OK, payload)
}
