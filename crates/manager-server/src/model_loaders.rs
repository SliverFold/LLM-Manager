// Phase I.1c (part 2): app.py `_collect_all_models` + `_models_cached` in the
// shell, so GET /api/models/map can compose the map without the backend.
//
// Parity notes (what is byte-identical vs. what intentionally is not):
// * The three data steps are ported verbatim: (1) scan_all_model_dirs expanded
//   over each entry's `loaders` list, (2) every registered loader's
//   list_models() when detect() says installed, in _REGISTRY order, (3) the
//   services.json entries (app.py's `SERVICES` global is
//   load_services_config() plus in-memory edits, and every edit writes the
//   file first, so reading the file fresh matches — serde_json's
//   preserve_order keeps the file's member order = Python dict order).
// * detect() runs only the checks whose result feeds the `installed` bool —
//   the version/detail strings that map never reads are not probed (fewer
//   subprocess launches, identical gating).
// * paiton/radiance list_models only run when detect() flips installed; the
//   paiton repo dir / radiance image that flip it are probed faithfully, but
//   their catalog bodies are not ported (they only exist on machines where
//   those engines are actually installed — this port returns `false` for them
//   under the same conditions app.py does).
// * The jobs-key of _models_cached reads the same
//   GET /api/installer/jobs payload the shell's installer status card already
//   fetches (inst_status), so a finished install job busts both engines'
//   caches at the same tick.
use crate::config_read;
use crate::inst_status;
use crate::model_map;
use crate::model_scan;
use crate::proxy::Proxy;
use crate::totals_ledger::py_round_n;
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, UNIX_EPOCH};

pub(crate) fn epoch_now() -> f64 {
    std::time::SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn which(name: &str) -> Option<PathBuf> {
    if name.contains('/') {
        let p = Path::new(name);
        return is_exe(p).then(|| p.to_path_buf());
    }
    for dir in std::env::var("PATH").unwrap_or_default().split(':') {
        if dir.is_empty() {
            continue;
        }
        let p = Path::new(dir).join(name);
        if is_exe(&p) {
            return Some(p);
        }
    }
    None
}

fn is_exe(p: &Path) -> bool {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        match std::fs::metadata(p) {
            Ok(m) => m.is_file() && (m.permissions().mode() & 0o111 != 0),
            Err(_) => false,
        }
    }
    #[cfg(windows)]
    {
        // shutil.which on Windows: an existing file is runnable (PATHEXT
        // matching is what app.py gets, and these gates are probe-only).
        p.is_file()
    }
}

/// stdout-only subprocess with a hard wall (Python _run's timeout= kills too).
fn run_stdout(cmd: &[&str], limit: Duration) -> Option<String> {
    let mut child = Command::new(cmd[0])
        .args(&cmd[1..])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    let deadline = std::time::Instant::now() + limit;
    let out = loop {
        match child.try_wait() {
            Ok(Some(_)) => break child.wait_with_output().ok(),
            Ok(None) => {
                if std::time::Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return None;
                }
                std::thread::sleep(Duration::from_millis(50));
            }
            Err(_) => return None,
        }
    };
    let o = out?;
    Some(String::from_utf8_lossy(&o.stdout).into_owned())
}

/// lms ls needs stdout+stderr combined (app.py concatenates them before
/// json.loads — the local-model-service notice can ride either stream).
fn run_piped(cmd: &[&str], limit: Duration) -> (String, String) {
    let mut child = match Command::new(cmd[0])
        .args(&cmd[1..])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
    {
        Ok(c) => c,
        Err(_) => return (String::new(), String::new()),
    };
    let deadline = std::time::Instant::now() + limit;
    let out = loop {
        match child.try_wait() {
            Ok(Some(_)) => break child.wait_with_output().ok(),
            Ok(None) => {
                if std::time::Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return (String::new(), String::new());
                }
                std::thread::sleep(Duration::from_millis(50));
            }
            Err(_) => return (String::new(), String::new()),
        }
    };
    match out {
        Some(o) => (
            String::from_utf8_lossy(&o.stdout).into_owned(),
            String::from_utf8_lossy(&o.stderr).into_owned(),
        ),
        None => (String::new(), String::new()),
    }
}

/// os.path.realpath best-effort (mirrors comfyui.rs; os.path.realpath never
/// raises for missing paths, std canonicalize does — walk up until an
/// existing ancestor resolves).
pub(crate) fn realpath(p: &Path) -> PathBuf {
    let mut cur = p.to_path_buf();
    let mut tail: Vec<std::ffi::OsString> = Vec::new();
    let mut resolved = loop {
        if let Ok(r) = std::fs::canonicalize(&cur) {
            break r;
        }
        match (cur.file_name(), cur.parent()) {
            (Some(n), Some(par)) => {
                tail.push(n.to_os_string());
                cur = par.to_path_buf();
            }
            _ => break cur.clone(),
        }
    };
    for n in tail.into_iter().rev() {
        resolved.push(n);
    }
    resolved
}

fn fnum(v: Option<&Value>) -> f64 {
    v.and_then(Value::as_f64).unwrap_or(0.0)
}

// ---------------------------------------------------------------------------
// loaders/base.py: model_scan_drive_roots paths, ollama store fallback scan
// ---------------------------------------------------------------------------

fn ollama_store_models() -> Vec<Value> {
    // base.py ollama_store_models: entries carry NO 'loaders' key (the map
    // would print it) — model_map.scan_ollama_store adds loaders for the
    // unified scan, so drop it here.
    let store = PathBuf::from(model_scan::expand("~/.ollama/models/manifests"));
    model_map::scan_ollama_store(&store)
        .into_iter()
        .map(|mut m| {
            if let Some(o) = m.as_object_mut() {
                o.remove("loaders");
            }
            m
        })
        .collect()
}

// ---------------------------------------------------------------------------
// loaders/hardware.py: host_profile (only the fields host_capacity reads)
// ---------------------------------------------------------------------------

fn nominal_gib(x: f64) -> f64 {
    const SIZES: [f64; 27] = [
        1.0, 2.0, 3.0, 4.0, 6.0, 8.0, 10.0, 12.0, 16.0, 20.0, 24.0, 32.0, 40.0, 48.0, 56.0, 64.0, 80.0, 96.0, 128.0,
        160.0, 192.0, 256.0, 320.0, 384.0, 512.0, 768.0, 1024.0,
    ];
    for c in SIZES {
        if c >= x {
            return if x >= 0.90 * c { c } else { py_round_n(x, 1) };
        }
    }
    py_round_n(x, 1)
}

fn amd_cards() -> Vec<f64> {
    let mut names: HashMap<i64, String> = HashMap::new();
    if let Some(out) = run_stdout(&["rocm-smi", "--showproductname"], Duration::from_secs(15)) {
        let re = regex::Regex::new(r"GPU\[(\d+)\].*?Card Series:\s*(.+?)\s*$").unwrap();
        for line in out.lines() {
            if let Some(c) = re.captures(line) {
                if let Ok(i) = c[1].parse::<i64>() {
                    names.insert(i, c[2].trim().to_string());
                }
            }
        }
    }
    let mut vram: HashMap<i64, f64> = HashMap::new();
    if let Some(out) = run_stdout(&["rocm-smi", "--showmeminfo", "vram"], Duration::from_secs(15)) {
        let re = regex::Regex::new(r"GPU\[(\d+)\]\s*:\s*VRAM Total Memory \(B\):\s*(\d+)").unwrap();
        for line in out.lines() {
            if let Some(c) = re.captures(line) {
                if let (Ok(i), Ok(b)) = (c[1].parse::<i64>(), c[2].parse::<u64>()) {
                    vram.insert(i, b as f64 / (2f64.powi(30)));
                }
            }
        }
    }
    let mut idx: Vec<i64> = vram.keys().copied().collect();
    idx.sort();
    idx.into_iter()
        .filter(|i| vram[i] > 0.0)
        .map(|i| nominal_gib(vram[&i]))
        .collect()
}

fn nvidia_cards() -> Vec<f64> {
    let mut cards = Vec::new();
    if let Some(out) = run_stdout(
        &[
            "nvidia-smi",
            "--query-gpu=index,name,memory.total",
            "--format=csv,noheader,nounits",
        ],
        Duration::from_secs(15),
    ) {
        for line in out.lines() {
            let parts: Vec<&str> = line.split(',').map(|p| p.trim()).collect();
            if parts.len() < 3 {
                continue;
            }
            let mib: f64 = match parts[2].parse() {
                Ok(v) => v,
                Err(_) => continue,
            };
            if mib > 0.0 {
                cards.push(nominal_gib(mib / 1024.0));
            }
        }
    }
    cards
}

fn pci_cards() -> Vec<f64> {
    // Only the vram totals feed host_capacity; the vendor/name fields do not.
    let mut cards = Vec::new();
    let base = Path::new("/sys/bus/pci/devices");
    let mut devices: Vec<PathBuf> = match std::fs::read_dir(base) {
        Ok(rd) => rd.filter_map(|e| e.ok().map(|e| e.path())).collect(),
        Err(_) => return cards,
    };
    devices.sort();
    for d in devices {
        let cls = match std::fs::read_to_string(d.join("class")) {
            Ok(s) => s.trim()[..6.min(s.trim().len())].to_string(),
            Err(_) => continue,
        };
        if cls != "0x0300" && cls != "0x0302" {
            continue;
        }
        let mut vram = 0.0f64;
        if let Ok(drm) = std::fs::read_dir(d.join("drm")) {
            let mut dirs: Vec<PathBuf> = drm.filter_map(|e| e.ok().map(|e| e.path())).collect();
            dirs.sort();
            if let Some(first) = dirs.first() {
                if let Ok(s) = std::fs::read_to_string(first.join("device/mem_info_vram_total")) {
                    vram = s.trim().parse().unwrap_or(0.0);
                }
            }
        }
        cards.push(nominal_gib(vram / (2f64.powi(30))));
    }
    cards
}

fn host_capacity() -> (bool, f64, f64) {
    // (checked, capacity_gb, ram+vram sum) cached 300 s like host_profile.
    static CACHE: OnceLock<Mutex<Option<(f64, Value)>>> = OnceLock::new();
    let cache = CACHE.get_or_init(|| Mutex::new(None));
    let mut c = cache.lock().unwrap();
    if let Some((ts, v)) = &*c {
        if epoch_now() - ts < 300.0 {
            let checked = v["checked"].as_bool().unwrap_or(false);
            return (checked, v["capacity_gb"].as_f64().unwrap_or(0.0), 0.0);
        }
    }
    let mut ram = 0.0;
    if let Ok(txt) = std::fs::read_to_string("/proc/meminfo") {
        for line in txt.lines() {
            if line.starts_with("MemTotal:") {
                if let Some(kb) = line.split_whitespace().nth(1) {
                    if let Ok(k) = kb.parse::<f64>() {
                        ram = nominal_gib(k / 1048576.0);
                    }
                }
                break;
            }
        }
    }
    let (cards, _method) = if which("rocm-smi").is_some() {
        (amd_cards(), "rocm-smi")
    } else if which("nvidia-smi").is_some() {
        (nvidia_cards(), "nvidia-smi")
    } else {
        let pc = pci_cards();
        (pc.clone(), if pc.is_empty() { "" } else { "pci" })
    };
    let vram: f64 = cards.iter().sum();
    let checked = ram > 0.0 && vram > 0.0;
    let v = json!({"checked": checked, "capacity_gb": py_round_n(ram + vram, 1)});
    *c = Some((epoch_now(), v.clone()));
    (checked, v["capacity_gb"].as_f64().unwrap_or(0.0), 0.0)
}

// ---------------------------------------------------------------------------
// loaders/strata.py: STRATA_MODELS catalog + local_models + list_models
// ---------------------------------------------------------------------------

struct StrataModel {
    name: &'static str,
    family: &'static str,
    model: &'static str,
    size: &'static str,
    nvidia: bool,
}

/// STRATA_MODELS verbatim (loaders/strata.py:89) — only the keys
/// list_models() reads are carried (bits/repo never touch /api/models).
const STRATA_MODELS: &[StrataModel] = &[
    StrataModel { name: "Qwen4-35B-A3B Compact (Strata)", family: "qwen4-35b-a3b", model: "Compact", size: "~34 GB", nvidia: false },
    StrataModel { name: "Qwen4-35B-A3B Balanced (Strata)", family: "qwen4-35b-a3b", model: "Balanced", size: "~45 GB", nvidia: false },
    StrataModel { name: "Qwen4-35B-A3B Ultra (Strata)", family: "qwen4-35b-a3b", model: "Ultra", size: "~50 GB", nvidia: false },
    StrataModel { name: "Qwen4-35B-A3B UD-Q4_K_XL (Unsloth)", family: "qwen4-35b-a3b", model: "UD-Q4_K_XL", size: "~38 GB", nvidia: false },
    StrataModel { name: "Qwen4-35B-A3B UD-IQ4_XS (Unsloth)", family: "qwen4-35b-a3b", model: "UD-IQ4_XS", size: "~34 GB", nvidia: false },
    StrataModel { name: "Qwen3.8-Flash-Next Q2_0", family: "qwen", model: "Q2_0", size: "~66 GB", nvidia: false },
    StrataModel { name: "Qwen3.8-Flash-Next IQ2_XS", family: "qwen", model: "IQ2_XS", size: "~70 GB", nvidia: false },
    StrataModel { name: "Qwen3.8-Flash-Next IQ3_XXS", family: "qwen", model: "IQ3_XXS", size: "~76 GB", nvidia: false },
    StrataModel { name: "Qwen3.8-Flash-Next IQ3_S", family: "qwen", model: "IQ3_S", size: "~80 GB", nvidia: false },
    StrataModel { name: "Swift 1.5 IQ2_XS", family: "swift", model: "IQ2_XS", size: "~10.7 GB", nvidia: false },
    StrataModel { name: "Swift 1.5 IQ3_XXS", family: "swift", model: "IQ3_XXS", size: "~13.4 GB", nvidia: false },
    StrataModel { name: "Swift 1.5 IQ3_S", family: "swift", model: "IQ3_S", size: "~15.6 GB", nvidia: false },
    StrataModel { name: "Qwen3.8-Flash-Next Coder", family: "coder", model: "IQ1_M", size: "~60 GB", nvidia: false },
    StrataModel { name: "Qwen3.8-Flash-Next UD-IQ1_M (Unsloth)", family: "unsloth", model: "UD-IQ1_M", size: "~55 GB", nvidia: false },
    StrataModel { name: "Qwen3.8-Flash-Next UD-Q2_0 (Unsloth)", family: "unsloth", model: "UD-Q2_0", size: "~68 GB", nvidia: false },
    StrataModel { name: "Qwen3.8-Flash-Next UD-IQ2_XS (Unsloth)", family: "unsloth", model: "UD-IQ2_XS", size: "~72 GB", nvidia: false },
    StrataModel { name: "Qwen3.8-Flash-Next UD-Q2_K_XL (Unsloth)", family: "unsloth", model: "UD-Q2_K_XL", size: "~75 GB", nvidia: false },
    StrataModel { name: "Qwen3.8-Flash-Next UD-IQ3_XXS (Unsloth)", family: "unsloth", model: "UD-IQ3_XXS", size: "~80 GB", nvidia: false },
    StrataModel { name: "Qwen3.8-Flash-Next UD-Q3_K_XL (Unsloth)", family: "unsloth", model: "UD-Q3_K_XL", size: "~85 GB", nvidia: false },
    StrataModel { name: "Qwen3.8-Flash-Next UD-IQ4_XS (Unsloth)", family: "unsloth", model: "UD-IQ4_XS", size: "~94 GB", nvidia: false },
    StrataModel { name: "Qwen3.8-Flash-Next UD-IQ4_XS-v31 (Unsloth)", family: "unsloth", model: "UD-IQ4_XS-v31", size: "~94 GB", nvidia: false },
    StrataModel { name: "Qwen3.8-Flash-Next UD-Q4_K_XL (Unsloth)", family: "unsloth", model: "UD-Q4_K_XL", size: "~111 GB", nvidia: false },
    StrataModel { name: "Qwen3.8-Flash-Next UD-Q5_K_XL (Unsloth)", family: "unsloth", model: "UD-Q5_K_XL", size: "~158 GB", nvidia: false },
    StrataModel { name: "Qwen3.8-Flash-Next UD-Q6_K_XL (Unsloth)", family: "unsloth", model: "UD-Q6_K_XL", size: "~169 GB", nvidia: false },
    StrataModel { name: "Qwen3.8-Flash-Next Q8_0 (Unsloth)", family: "unsloth", model: "Q8_0", size: "~188 GB", nvidia: false },
    StrataModel { name: "Qwen3.8-Flash-Next Gyro-S", family: "gyro", model: "Gyro-S", size: "~58.5 GB", nvidia: false },
    StrataModel { name: "Qwen3.8-Flash-Next Gyro-M", family: "gyro", model: "Gyro-M", size: "~92 GB", nvidia: false },
    StrataModel { name: "Qwen3.8-Flash-Next NVFP4 (Strata)", family: "nvfp4", model: "NVFP4", size: "~128 GB", nvidia: true },
    StrataModel { name: "Qwen3.8-Flash-Next NVFP4 (NVIDIA)", family: "nvfp4", model: "NVFP4-NVIDIA", size: "~128 GB", nvidia: true },
    StrataModel { name: "Qwen3.8-Flash-Next NVFP4-QAD (NVIDIA)", family: "nvfp4", model: "NVFP4-QAD", size: "~102 GB", nvidia: true },
    StrataModel { name: "Qwen3.6-35B-A3B UD-Q4_K_XL", family: "qwen36", model: "UD-Q4_K_XL", size: "~23 GB", nvidia: false },
    StrataModel { name: "Qwen3.6-35B-A3B UD-Q6_K_XL", family: "qwen36", model: "UD-Q6_K_XL", size: "~33 GB", nvidia: false },
    StrataModel { name: "Qwen3.6-35B-A3B Q8_0", family: "qwen36", model: "Q8_0", size: "~38 GB", nvidia: false },
    StrataModel { name: "Ornith-1.5 Q4_K_M", family: "ornith", model: "Q4_K_M", size: "~20 GB", nvidia: false },
    StrataModel { name: "Ornith-1.5 Q5_K_M", family: "ornith", model: "Q5_K_M", size: "~24 GB", nvidia: false },
    StrataModel { name: "Ornith-1.5 Q6_K", family: "ornith", model: "Q6_K", size: "~28 GB", nvidia: false },
    StrataModel { name: "Ornith-1.5 Q8_0", family: "ornith", model: "Q8_0", size: "~35 GB", nvidia: false },
    StrataModel { name: "Hy4-Flash SQ-64", family: "hy4-flash", model: "SQ-64", size: "~130 GB", nvidia: false },
    StrataModel { name: "Hy4-Flash SQ-96", family: "hy4-flash", model: "SQ-96", size: "~157 GB", nvidia: false },
    StrataModel { name: "Hy4-Flash SQ-128", family: "hy4-flash", model: "SQ-128", size: "~181 GB", nvidia: false },
    StrataModel { name: "Inkling-2-Mini SQ-10", family: "inkling-2-mini", model: "SQ-10", size: "~10.5 GB", nvidia: false },
    StrataModel { name: "Inkling-2-Mini SQ-15", family: "inkling-2-mini", model: "SQ-15", size: "~14.3 GB", nvidia: false },
    StrataModel { name: "Inkling-2-Mini SQ-20", family: "inkling-2-mini", model: "SQ-20", size: "~19.4 GB", nvidia: false },
    StrataModel { name: "Inkling-2-Mini GSQ-RCO IQ3_S", family: "inkling-2-mini", model: "GSQ-RCO-IQ3_S", size: "~11.4 GB", nvidia: false },
    StrataModel { name: "Inkling-2-Mini UD-Q4_K_XL", family: "inkling-2-mini", model: "UD-Q4_K_XL", size: "~17.6 GB", nvidia: false },
];

/// '~80 GB' / '~10.7 GB' -> 80.0 / 10.7 (0.0 when unparseable).
fn size_gb_of(text: &str) -> f64 {
    let mut num = String::new();
    let mut started = false;
    for ch in text.chars() {
        if ch.is_ascii_digit() || ch == '.' {
            num.push(ch);
            started = true;
        } else if started {
            break;
        }
    }
    num.parse::<f64>().unwrap_or(0.0)
}

/// The regen path's catalog lookup: display name -> (family, strata model).
/// Only the unix-side regen module calls it (Windows relays start whole).
#[cfg_attr(windows, allow(dead_code))]
pub(crate) fn strata_model_cfg(name: &str) -> Option<(&'static str, &'static str)> {
    STRATA_MODELS.iter().find(|m| m.name == name).map(|m| (m.family, m.model))
}

/// local_layout(): (models_dir, fingerprint-map). Newest terminal build wins.
pub(crate) fn local_layout() -> (Option<PathBuf>, Value) {
    let home = std::path::PathBuf::from(model_scan::expand("~"));
    let mut base = home.join("Documents").join("Strata");
    if let Ok(txt) = std::fs::read_to_string(home.join(".local/share/strata/app-settings.json")) {
        if let Ok(v) = serde_json::from_str::<Value>(&txt) {
            if let Some(dd) = v.get("data_dir").and_then(Value::as_str) {
                if !dd.is_empty() {
                    base = PathBuf::from(model_scan::expand(dd));
                }
            }
        }
    }
    let models_dir = [base.join("Models"), base.join("models")]
        .into_iter()
        .find(|c| c.is_dir());
    let models_dir = match models_dir {
        Some(d) => d,
        None => return (None, Value::Null),
    };
    let tdir = home.join(".local/share/strata/terminal");
    let mut cands: Vec<PathBuf> = match std::fs::read_dir(&tdir) {
        Ok(rd) => rd
            .filter_map(|e| e.ok().map(|e| e.path()))
            .filter(|p| p.join("data/gguf_fingerprints.json").is_file())
            .collect(),
        Err(_) => Vec::new(),
    };
    cands.sort();
    cands.reverse();
    let fp = match cands.first() {
        Some(p) => p.join("data/gguf_fingerprints.json"),
        None => return (Some(models_dir), json!({})),
    };
    let maps = std::fs::read_to_string(fp)
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .unwrap_or(json!({}));
    (Some(models_dir), maps)
}

/// local_models(): 'family/model' -> {bytes_gb, verified}.
fn strata_local_models() -> HashMap<String, (f64, bool)> {
    let (models_dir, maps) = local_layout();
    let mut out = HashMap::new();
    let (mdir, maps) = match (models_dir, maps.as_object()) {
        (Some(d), Some(m)) => (d, m),
        _ => return out,
    };
    for (key, info) in maps {
        let files: Vec<String> = match info.get("files").and_then(Value::as_array) {
            Some(a) => a.iter().filter_map(Value::as_str).map(String::from).collect(),
            None => continue,
        };
        if files.is_empty() {
            continue;
        }
        let mut total = 0u64;
        let mut complete = true;
        for rel in &files {
            let p = mdir.join(rel);
            match std::fs::metadata(&p) {
                Ok(m) if m.is_file() => total += m.len(),
                _ => {
                    complete = false;
                    break;
                }
            }
        }
        if !complete {
            continue;
        }
        let verified = files.iter().all(|rel| {
            let mut s = mdir.join(rel).into_os_string();
            s.push(".done");
            Path::new(&s).exists()
        });
        out.insert(key.clone(), (py_round_n(total as f64 / 1e9, 1), verified));
    }
    out
}

fn strata_list_models() -> Vec<Value> {
    let local = strata_local_models();
    let (cap_checked, cap_gb, _) = host_capacity();
    let nvidia_present = which("nvidia-smi").is_some();
    let mut models = Vec::new();
    for cfgm in STRATA_MODELS {
        if cfgm.nvidia && !nvidia_present {
            continue;
        }
        let have = local.get(&format!("{}/{}", cfgm.family, cfgm.model));
        let est = size_gb_of(cfgm.size);
        let size = match have {
            Some((b, _)) if *b != 0.0 => *b,
            _ => est,
        };
        let mut o = Map::new();
        o.insert("name".into(), json!(cfgm.name));
        o.insert("path".into(), Value::Null);
        o.insert("size_gb".into(), json!(size));
        o.insert("format".into(), json!("strata"));
        o.insert("source".into(), json!("strata_catalog"));
        o.insert("nvidia_only".into(), json!(cfgm.nvidia));
        o.insert("downloaded".into(), json!(have.is_some()));
        if size != 0.0 && cap_checked && size > cap_gb {
            o.insert("too_big".into(), json!(true));
            o.insert("capacity_gb".into(), json!(cap_gb));
        }
        models.push(Value::Object(o));
    }
    models
}

// ---------------------------------------------------------------------------
// loaders/lmstudio.py: lms ls --json
// ---------------------------------------------------------------------------

fn parse_lms_ls(out: &str) -> Vec<Value> {
    let entries: Vec<Value> = match serde_json::from_str(out.trim()) {
        Ok(Value::Array(a)) => a,
        _ => return Vec::new(),
    };
    let mut models = Vec::new();
    for e in entries {
        if e.get("type").and_then(Value::as_str) != Some("llm") {
            continue;
        }
        let key = e
            .get("modelKey")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .or_else(|| e.get("path").and_then(Value::as_str))
            .map(String::from);
        let key = match key {
            Some(k) => k,
            None => continue,
        };
        let quant = e
            .get("quantization")
            .and_then(|q| q.get("name"))
            .and_then(Value::as_str)
            .unwrap_or("");
        let variants: Vec<String> = e
            .get("variants")
            .and_then(Value::as_array)
            .map(|a| a.iter().filter_map(Value::as_str).map(String::from).collect())
            .unwrap_or_default();
        let size = py_round_n(e.get("sizeBytes").and_then(Value::as_f64).unwrap_or(0.0) / (1024f64.powi(3)), 2);
        let ids: Vec<String> = if variants.is_empty() { vec![key.clone()] } else { variants };
        for vid in ids {
            models.push(json!({
                "name": vid,
                "path": Value::Null,
                "size_gb": size,
                "format": "gguf",
                "source": "lmstudio",
                "detail": if vid == key { quant } else { "" },
            }));
        }
    }
    models
}

fn lmstudio_list_models() -> Vec<Value> {
    // The RACE comment in lmstudio.py: the first call after the local model
    // service died starts it and returns an empty table — retry once after 1 s.
    let (so, se) = run_piped(&["lms", "ls", "--json"], Duration::from_secs(15));
    let mut models = parse_lms_ls(&(se + &so));
    if models.is_empty() {
        std::thread::sleep(Duration::from_secs(1));
        let (so, se) = run_piped(&["lms", "ls", "--json"], Duration::from_secs(15));
        models = parse_lms_ls(&(se + &so));
    }
    models
}

// ---------------------------------------------------------------------------
// loaders/ollama.py: /api/tags, `ollama list`, store fallback
// ---------------------------------------------------------------------------

async fn ollama_list_models() -> Vec<Value> {
    let mut models: Vec<Value> = Vec::new();
    // 1) API (if the server is running) — urllib urlopen(timeout=3).
    if let Ok(client) = reqwest::Client::builder().timeout(Duration::from_secs(3)).build() {
        if let Ok(resp) = client.get("http://localhost:11434/api/tags").send().await {
            if let Ok(v) = resp.json::<Value>().await {
                if let Some(arr) = v.get("models").and_then(Value::as_array) {
                    for m in arr {
                        models.push(json!({
                            "name": m.get("name").cloned().unwrap_or(Value::Null),
                            "path": Value::Null,
                            "size_gb": py_round_n(fnum(m.get("size")) / (1024f64.powi(3)), 1),
                            "format": "gguf",
                            "source": "ollama_api",
                        }));
                    }
                }
            }
        }
    }
    // 2) fallback: `ollama list`.
    if models.is_empty() {
        if let Some(out) = run_stdout(&["ollama", "list"], Duration::from_secs(10)) {
            for line in out.lines().skip(1) {
                let parts: Vec<&str> = line.trim().split_whitespace().collect();
                if parts.len() >= 2 {
                    models.push(json!({
                        "name": parts[0],
                        "path": Value::Null,
                        "size_gb": 0.0,
                        "format": "gguf",
                        "source": "ollama_cli",
                    }));
                }
            }
        }
    }
    // 3) fallback: the store manifests.
    if models.is_empty() {
        models = ollama_store_models();
    }
    models
}

// ---------------------------------------------------------------------------
// detect() installed-gates (only the parts that decide the bool)
// ---------------------------------------------------------------------------

fn docker_tags(image: &str) -> Vec<String> {
    match run_stdout(
        &["docker", "images", image, "--format", "{{.Tag}}"],
        Duration::from_secs(10),
    ) {
        Some(out) => out.lines().filter(|l| !l.trim().is_empty()).map(|l| l.trim().to_string()).collect(),
        None => Vec::new(),
    }
}

fn detect_installed(key: &str, cfg: &Value) -> bool {
    match key {
        "vllm" => {
            if which("vllm").is_some() {
                return true;
            }
            match run_stdout(&["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"], Duration::from_secs(15)) {
                Some(out) => out.lines().any(|l| l.to_lowercase().contains("vllm")),
                None => false,
            }
        }
        "ollama" => {
            if which("ollama").is_some() {
                return true;
            }
            matches!(
                run_stdout(&["docker", "images", "ollama/ollama", "--quiet"], Duration::from_secs(10)),
                Some(out) if !out.trim().is_empty()
            )
        }
        "llama_cpp" => {
            if which("llama-server").is_some() || which("llama-server-macos").is_some() {
                return true;
            }
            match run_stdout(&["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"], Duration::from_secs(15)) {
                Some(out) => out.lines().any(|l| {
                    let ll = l.to_lowercase();
                    ll.contains("llama") && (ll.contains("ggml") || ll.contains("llamacpp") || ll.contains("llama.cpp"))
                }),
                None => false,
            }
        }
        "lmstudio" => which("lms").is_some(),
        "paiton" => {
            let repo = model_scan::expand(
                cfg.get("paiton_repo").and_then(Value::as_str).filter(|s| !s.is_empty()).unwrap_or("~/paiton-vllm-plugin"),
            );
            Path::new(&repo).join("paiton_vllm_plugin").is_dir() && which("docker").is_some()
        }
        "strata" => which("docker").is_some() && !docker_tags("ghcr.io/niko1221/strata").is_empty(),
        "radiance" => which("docker").is_some() && !docker_tags("stilldeadcode/radiance").is_empty(),
        "basalt" => {
            let d = model_scan::expand(cfg.get("basalt_dir").and_then(Value::as_str).filter(|s| !s.is_empty()).unwrap_or("~/basalt"));
            let d = Path::new(&d);
            d.join("bin").join("basalt").is_file() || d.join("basalt").is_file()
        }
        "unsloth" => {
            let studio = PathBuf::from(model_scan::expand("~/unsloth/studio/unsloth_studio/bin/unsloth"));
            studio.exists() || which("unsloth").is_some()
        }
        _ => false,
    }
}

// ---------------------------------------------------------------------------
// _collect_all_models + _models_cached
// ---------------------------------------------------------------------------

pub(crate) async fn collect_all_models() -> Vec<Value> {
    let cfg = model_scan::platform_cfg();
    let mut models: Vec<Value> = Vec::new();
    let mut seen: HashSet<(String, String, String)> = HashSet::new();
    let add = |m: Value, models: &mut Vec<Value>, seen: &mut HashSet<(String, String, String)>| {
        let key = (
            m.get("name").and_then(Value::as_str).unwrap_or_default().to_string(),
            m.get("source").and_then(Value::as_str).unwrap_or_default().to_string(),
            m.get("loader").and_then(Value::as_str).unwrap_or_default().to_string(),
        );
        if seen.insert(key) {
            models.push(m);
        }
    };

    // 1) Unified filesystem scan, expanded over each entry's loaders list.
    for m in model_map::scan_all_model_dirs(&cfg) {
        let loaders: Vec<String> = m
            .get("loaders")
            .and_then(Value::as_array)
            .map(|a| a.iter().filter_map(Value::as_str).map(String::from).collect())
            .unwrap_or_default();
        for lk in loaders {
            let mut e = Map::new();
            e.insert("name".into(), m.get("name").cloned().unwrap_or(Value::Null));
            e.insert("path".into(), m.get("path").cloned().unwrap_or(Value::Null));
            e.insert("size_gb".into(), m.get("size_gb").cloned().unwrap_or(json!(0.0)));
            e.insert("format".into(), m.get("format").cloned().unwrap_or(json!("weights")));
            e.insert("source".into(), m.get("source").cloned().unwrap_or(json!("unknown")));
            e.insert("loader".into(), json!(lk));
            add(Value::Object(e), &mut models, &mut seen);
        }
    }

    // 2) Live loader APIs, in _REGISTRY order.
    for key in ["vllm", "ollama", "llama_cpp", "lmstudio", "paiton", "strata", "radiance", "basalt", "unsloth"] {
        if !detect_installed(key, &cfg) {
            continue;
        }
        let listed: Vec<Value> = match key {
            "vllm" => model_map::scan_hf_cache(&cfg),
            "ollama" => ollama_list_models().await,
            "llama_cpp" => model_map::scan_gguf_dirs(&cfg),
            "lmstudio" => lmstudio_list_models(),
            "strata" => strata_list_models(),
            "unsloth" => {
                let mut v = model_map::scan_hf_cache(&cfg);
                v.extend(model_map::scan_gguf_dirs(&cfg));
                v
            }
            // paiton/radiance/basalt catalogs live only where those engines
            // are installed; the gates above say they are not (PORTING.md).
            "paiton" | "radiance" | "basalt" => Vec::new(),
            _ => Vec::new(),
        };
        for m in listed {
            let mut m = m;
            if let Some(o) = m.as_object_mut() {
                o.insert("loader".into(), json!(key));
            }
            add(m, &mut models, &mut seen);
        }
    }

    // 3) services.json (app.py SERVICES): the file is written before every
    // in-memory edit, so a fresh read matches; preserve_order keeps Python's
    // dict order.
    let svcs = config_read::services().unwrap_or(Value::Null);
    if let Some(obj) = svcs.as_object() {
        for (key, svc) in obj {
            let loader_key = match svc.get("loader").and_then(Value::as_str) {
                Some(s) if !s.is_empty() => s.to_string(),
                _ => continue,
            };
            let model_path = svc.get("model_path").and_then(Value::as_str).unwrap_or("");
            let model_name = if !model_path.is_empty() {
                model_path.trim_end_matches('/').rsplit('/').next().unwrap_or("").to_string()
            } else {
                svc.get("name").and_then(Value::as_str).unwrap_or("").to_string()
            };
            if model_name.is_empty() {
                continue;
            }
            add(
                json!({
                    "name": model_name,
                    "path": if model_path.is_empty() { Value::Null } else { json!(model_path) },
                    "size_gb": Value::Null,
                    "format": "service",
                    "source": "service",
                    "loader": loader_key,
                    "from_service": key,
                }),
                &mut models,
                &mut seen,
            );
        }
    }
    models
}

struct ModelsCache {
    jkey: (usize, String),
    ts: f64,
    data: Vec<Value>,
}

/// _models_cached: TTL 15 s, busted instantly when the installer-job key
/// changes — the job key is read from the same GET /api/installer/jobs the
/// installer status card relays (inst_status::fetch_jobs).
pub(crate) async fn models_cached(proxy: &Proxy) -> Vec<Value> {
    static CACHE: OnceLock<Mutex<Option<ModelsCache>>> = OnceLock::new();
    let jobs = inst_status::fetch_jobs(proxy).await;
    let max_finished = jobs
        .iter()
        .map(|j| match j.get("finished_at") {
            Some(Value::String(s)) => s.as_str(),
            _ => "",
        })
        .max()
        .unwrap_or("")
        .to_string();
    let jkey = (jobs.len(), max_finished);
    let cache = CACHE.get_or_init(|| Mutex::new(None));
    {
        let c = cache.lock().unwrap();
        if let Some(mc) = c.as_ref() {
            if mc.jkey == jkey && epoch_now() - mc.ts < 15.0 {
                return mc.data.clone();
            }
        }
    }
    let data = collect_all_models().await;
    cache.lock().unwrap().replace(ModelsCache { jkey, ts: epoch_now(), data: data.clone() });
    data
}
