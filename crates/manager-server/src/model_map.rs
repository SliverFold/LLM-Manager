//! Model Map scanners (port of loaders/base.py's scan_all_model_dirs /
//! scan_model_map_dirs family — Phase I.1b).
//!
//! These answer "what models are on this machine": the HF hub cache, every
//! configured GGUF dir (incl. drive mounts), LM Studio's models dir, ollama's
//! manifest store, and the model-map dirs (Strata/ComfyUI/Radiance/paiton
//! caches) with multi-shard + per-layer grouping. GET /api/models/map
//! (Phase I.1b-2) composes them; they also feed the rogue scan's known-dirs
//! set (model_scan), which is what makes MANAGER_MODELMAP_OWNER safe to set.
//!
//! PARITY with the Python functions is line-for-line, quirks included: the
//! HF entry name is stem[9:] (one char PAST 'models--', so 'org--repo'
//! renders 'rg--repo' — upstream behaviour, kept), the HF 'format' check
//! tests directories ending in '.safetensors' (always false — kept), and an
//! ollama manifest whose size field won't int() is skipped entirely.

use serde_json::{Map, Value};
use std::fs;
use std::path::Path;

// base.py MODEL_MAP_SKIP_DIRS (walked model-map trees are pruned at these).
const MODEL_MAP_SKIP_DIRS: &[&str] = &[
    "node_modules",
    ".git",
    "__pycache__",
    "venv",
    ".venv",
    "site-packages",
    ".npm",
    ".cache",
    "lost+found",
    // game libraries: enormous file counts, never hold model weights
    "steamlibrary",
    "steamapps",
    "steam",
    ".steam",
];

// base.py MODEL_MAP_WEIGHT_EXTS verbatim. NOTE: match is on splitext()[1]
// (the LAST dot), so '.safetensors.index.json' can never match anyway.
const MODEL_MAP_WEIGHT_EXTS: &[&str] = &[
    ".gguf",
    ".safetensors",
    ".bin",
    ".rad",
    ".pt",
    ".torch",
    ".onnx",
];

// base.py _GENERIC_WEIGHT_PREFIXES verbatim — basenames too generic to
// display alone (the parent dir names the model instead).
const GENERIC_WEIGHT_PREFIXES: &[&str] = &[
    "model",
    "weights",
    "pytorch_model",
    "consolidated",
];

// base.py gguf_sidecar(name) — projector/MTP companion files, not models.
pub(crate) fn gguf_sidecar(name: &str) -> bool {
    name.contains("mmproj") || name.starts_with("mtp-") || name.contains(".mtp-")
}

fn model_map_skipped_dir(name: &str) -> bool {
    MODEL_MAP_SKIP_DIRS.contains(&&*name.to_lowercase())
}

fn model_entry(
    name: &str,
    path: &str,
    size_gb: f64,
    format: &str,
    source: &str,
    loaders: &[&str],
) -> Value {
    let mut o = Map::new();
    o.insert("name".into(), Value::String(name.to_string()));
    o.insert("path".into(), Value::String(path.to_string()));
    o.insert("size_gb".into(), Value::from(size_gb));
    o.insert("format".into(), Value::String(format.to_string()));
    o.insert("source".into(), Value::String(source.to_string()));
    o.insert(
        "loaders".into(),
        Value::Array(loaders.iter().map(|l| Value::String(l.to_string())).collect()),
    );
    Value::Object(o)
}

fn base_name(p: &str) -> &str {
    Path::new(p)
        .file_name()
        .map(|s| s.to_str().unwrap_or(""))
        .unwrap_or("")
}

/// Python splitext: (stem, last-dot extension).
// consumed by GET /api/models/map once I.1b-2 wires the route; tested now
#[allow(dead_code)]
fn splitext(name: &str) -> (&str, &str) {
    match name.rfind('.') {
        Some(i) if i > 0 => (&name[..i], &name[i..]),
        _ => (name, ""),
    }
}

/// os.walk (follow_links=False): symlink→file counts as a file (scandir
/// follows for CLASSIFICATION but walk never descends symlinked dirs).
/// Visit order mirrors os.walk top-down: each directory's FILES are handled
/// before descending, and subdirs are descended in readdir order (the order
/// scan_model_map_dirs appends entries — and thus _mm_match candidate order
/// — depends on it).
fn walk_files<F: FnMut(&str, &str)>(root: &Path, skip: &dyn Fn(&str) -> bool, f: &mut F) {
    walk_into(root, skip, f);
}

fn walk_into<F: FnMut(&str, &str)>(dir: &Path, skip: &dyn Fn(&str) -> bool, f: &mut F) {
    let rd = match fs::read_dir(dir) {
        Ok(rd) => rd,
        Err(_) => return,
    };
    let dp = match dir.to_str() {
        Some(s) => s.to_string(),
        None => return,
    };
    let mut subdirs = Vec::new();
    for e in rd.flatten() {
        let name = e.file_name().to_string_lossy().to_string();
        let p = e.path();
        let ft = match e.file_type() {
            Ok(ft) => ft,
            Err(_) => continue,
        };
        if ft.is_dir() {
            if !skip(&name) {
                subdirs.push(p);
            }
        } else if ft.is_file() {
            f(&dp, &name);
        } else if ft.is_symlink() {
            match fs::metadata(&p) {
                Ok(md) if md.is_file() => f(&dp, &name),
                _ => {} // symlink→dir: listed but never descended
            }
        }
    }
    for sd in subdirs {
        walk_into(&sd, skip, f);
    }
}

/// base.py scan_hf_cache: ONE entry per hub/models--org--repo directory.
/// name = stem minus 'models--' with the FIRST '--' turned into '/'; size =
/// weight files (.safetensors/.bin/.gguf) summed under snapshots/ — os.walk
/// default never descends symlinked dirs, but the blob *files* are symlinks
/// walk still counts (getsize follows them). Skipped entirely when no such
/// file exists. The format quirk reads os.listdir(repo root) for a DIRECTORY
/// named *.safetensors.
pub(crate) fn scan_hf_cache(cfg: &Value) -> Vec<Value> {
    let mut out = Vec::new();
    let hub = std::path::PathBuf::from(crate::model_scan::expand(
        cfg.get("hf_cache")
            .and_then(Value::as_str)
            .unwrap_or("~/.cache/huggingface"),
    ))
    .join("hub");
    let mut repos: Vec<String> = fs::read_dir(&hub)
        .ok()
        .map(|rd| {
            rd.flatten()
                .filter_map(|e| e.file_name().to_str().map(str::to_string))
                .filter(|n| n.starts_with("models--"))
                .map(|n| hub.join(n).to_string_lossy().into_owned())
                .collect()
        })
        .unwrap_or_default();
    repos.sort(); // sorted(glob(hub/models--*))
    for d in repos {
        let stem = py_basename(&d);
        let stem = &stem["models--".len()..];
        let repo = match stem.find("--") {
            Some(i) => format!("{}/{}", &stem[..i], &stem[i + 2..]),
            None => stem.to_string(),
        };
        let mut total = 0u64;
        let mut has = false;
        let snapshots = std::path::Path::new(&d).join("snapshots");
        walk_files(&snapshots, &|_| false, &mut |_dir, name| {
            if name.ends_with(".safetensors") || name.ends_with(".bin") || name.ends_with(".gguf") {
                has = true;
                if let Ok(m) = fs::metadata(format!("{_dir}/{name}")) {
                    total += m.len();
                }
            }
        });
        if !has {
            continue;
        }
        let fmt = fs::read_dir(&d)
            .map(|rd| {
                rd.flatten()
                    .any(|e| {
                        e.file_type().map(|ft| ft.is_dir()).unwrap_or(false)
                            && e.file_name().to_string_lossy().ends_with(".safetensors")
                    })
            })
            .unwrap_or(false);
        out.push(model_entry(
            &repo,
            &d,
            crate::totals_ledger::py_round_n(total as f64 / (1024f64.powi(3)), 1),
            if fmt { "safetensors" } else { "weights" },
            "hf_cache",
            &["vllm"],
        ));
    }
    out
}

/// gguf_scan_roots: expanded gguf_dirs + extra_model_dirs + drive mounts.
pub(crate) fn gguf_scan_roots(cfg: &Value) -> Vec<String> {
    let mut roots: Vec<String> = ["gguf_dirs", "extra_model_dirs"]
        .iter()
        .flat_map(|k| {
            cfg.get(*k)
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default()
                .iter()
                .filter_map(Value::as_str)
                .map(crate::model_scan::expand)
                .collect::<Vec<_>>()
        })
        .collect();
    roots.extend(crate::model_scan::drive_root_paths(cfg));
    roots
}

pub(crate) fn scan_gguf_dirs(cfg: &Value) -> Vec<Value> {
    let mut out = Vec::new();
    for root_base in gguf_scan_roots(cfg) {
        let root = Path::new(&root_base); // expand() only — no realpath
        if !root.is_dir() {
            continue;
        }
        let mut found: Vec<String> = Vec::new();
        walk_files(
            root,
            &|n| model_map_skipped_dir(n),
            &mut |dir, name| {
                if name.ends_with(".gguf") && !gguf_sidecar(name) {
                    found.push(dir.to_string() + "/" + name);
                }
            },
        );
        found.sort();
        for f in found {
            out.push(model_entry(
                base_name(&f),
                &f,
                crate::totals_ledger::py_round_n(
                    fs::metadata(&f).map(|m| m.len()).unwrap_or(0) as f64 / (1024f64.powi(3)),
                    1,
                ),
                "gguf",
                "gguf_dir",
                &["llama_cpp", "lmstudio"],
            ));
        }
    }
    out
}

/// LM Studio models dir: recursive *.gguf, sidecars skipped, sorted by path
/// (Python's sorted(glob('**/*.gguf')) — '**' also matches files directly
/// in the dir).
fn scan_lmstudio(models_dir: &Path) -> Vec<Value> {
    let mut out = Vec::new();
    if !models_dir.is_dir() {
        return out;
    }
    let mut found: Vec<String> = Vec::new();
    walk_files(
        models_dir,
        &|_| false,
        &mut |dir, name| {
            if name.ends_with(".gguf") && !gguf_sidecar(name) {
                found.push(dir.to_string() + "/" + name);
            }
        },
    );
    found.sort();
    for f in found {
        out.push(model_entry(
            base_name(&f),
            &f,
            crate::totals_ledger::py_round_n(
                fs::metadata(&f).map(|m| m.len()).unwrap_or(0) as f64 / (1024f64.powi(3)),
                1,
            ),
            "gguf",
            "lmstudio_models",
            &["lmstudio", "llama_cpp"],
        ));
    }
    out
}

/// Python int(x or 0): falsy -> 0, floats truncate, non-empty strings must
/// parse as int or int() raises ValueError (the caller skips the manifest).
/// None models the ValueError path.
fn py_int_or(v: Option<&Value>) -> Option<u64> {
    match v {
        None | Some(Value::Null) | Some(Value::Bool(false)) => Some(0),
        Some(Value::Bool(true)) => Some(1),
        Some(Value::Number(n)) => Some(n.as_f64().unwrap_or(0.0).trunc().max(0.0) as u64),
        Some(Value::String(s)) => {
            if s.trim().is_empty() {
                Some(0) // "" is falsy in Python: ('' or 0) -> 0
            } else {
                s.trim().parse::<u64>().ok()
            }
        }
        _ => Some(0), // list/dict: int() raises TypeError (uncaught upstream); 0 keeps parity with 'or 0' for sane payloads
    }
}

/// ollama's manifest store: the files ARE the tags ('latest', '135m').
pub(crate) fn scan_ollama_store(manifests: &Path) -> Vec<Value> {
    let mut out = Vec::new();
    if !manifests.is_dir() {
        return out;
    }
    walk_files(
        manifests,
        &|_| false,
        &mut |dir, name| {
            let body = match fs::read_to_string(&(dir.to_string() + "/" + name)) {
                Ok(b) => b,
                Err(_) => return,
            };
            let parsed: Value = match serde_json::from_str(&body) {
                Ok(v) => v,
                Err(_) => return, // json.JSONDecodeError -> skip tag
            };
            let mut total = 0u64;
            if let Some(layers) = parsed.get("layers").and_then(Value::as_array) {
                for l in layers {
                    match py_int_or(l.get("size")) {
                        Some(x) => total += x,
                        None => return, // ValueError -> skip whole tag
                    }
                }
            }
            if let Some(cs) = parsed.get("config").and_then(|c| c.get("size")) {
                match py_int_or(Some(cs)) {
                    Some(x) => total += x,
                    None => return,
                }
            }
            // repo = the tag file's parent dir; name = repo (latest) or repo:tag
            let repo = base_name(dir);
            let disp = if name == "latest" {
                repo.to_string()
            } else {
                format!("{repo}:{name}")
            };
            out.push(model_entry(
                &disp,
                &(dir.to_string() + "/" + name),
                crate::totals_ledger::py_round_n(total as f64 / (1024f64.powi(3)), 1),
                "gguf",
                "ollama_store",
                &["ollama"],
            ));
        },
    );
    out
}

/// The unified scan (base.py scan_all_model_dirs). Store-based managers are
/// covered by live detection upstream; we only read what's on disk. Dedup on
/// (name, source), first entry wins.
pub(crate) fn scan_all_model_dirs(cfg: &Value) -> Vec<Value> {
    let home = crate::model_scan::expand("~");
    let mut out: Vec<Value> = Vec::new();
    let mut seen: Vec<(String, String)> = Vec::new();
    for m in scan_hf_cache(cfg)
        .into_iter()
        .chain(scan_gguf_dirs(cfg))
        .chain(scan_lmstudio(&Path::new(&home).join(".lmstudio/models")))
        .chain(scan_ollama_store(
            &Path::new(&home).join(".ollama/models/manifests"),
        ))
    {
        let key = (
            m["name"].as_str().unwrap_or("").to_string(),
            m["source"].as_str().unwrap_or("").to_string(),
        );
        if !seen.contains(&key) {
            seen.push(key);
            out.push(m);
        }
    }
    out
}

// consumed by GET /api/models/map once I.1b-2 wires the route; tested now
#[allow(dead_code)]
struct ShardGroup {
    dir: String,
    g1: String,
    ext: String, // layer groups only: the per-(dir, stem, ext) key
    name: String,
    size: u64,
    path: String,
    kind_layer: bool,
}

/// Model Map dirs: weight files of ANY format, multi-shard and per-layer
/// groups collapsed to one model, generic basenames prefixed by their dir.
// consumed by GET /api/models/map once I.1b-2 wires the route; tested now
#[allow(dead_code)]
pub(crate) fn scan_model_map_dirs(cfg: &Value) -> Vec<Value> {
    let mut models: Vec<Value> = Vec::new();
    let mut seen_paths: Vec<String> = Vec::new();
    let roots: Vec<String> = cfg
        .get("model_map_dirs")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
        .iter()
        .filter_map(Value::as_str)
        .map(crate::model_scan::expand)
        .chain(crate::model_scan::drive_root_paths(cfg))
        .collect();
    let shard_re = regex::Regex::new(r"^(.*?)-\d{4,5}-of-\d{4,5}$").unwrap();
    let layer_re = regex::Regex::new(r"^(.*?)[-_]L?\d{2,5}$").unwrap();
    for root_base in roots {
        let root = Path::new(&root_base);
        if !root.is_dir() {
            continue;
        }
        // insertion-ordered shard groups (Python dict per root)
        let mut shards: Vec<ShardGroup> = Vec::new();
        walk_files(
            root,
            &|n| model_map_skipped_dir(n),
            &mut |dir, name| {
                let (stem, ext0) = splitext(name);
                let ext = ext0.to_lowercase();
                if !MODEL_MAP_WEIGHT_EXTS.contains(&&*ext) {
                    return;
                }
                let p = dir.to_string() + "/" + name;
                let size = match fs::metadata(&p) {
                    Ok(m) => m.len(),
                    Err(_) => return,
                };
                if let Some(caps) = shard_re.captures(stem) {
                    let g1 = caps.get(1).map(|m| m.as_str()).unwrap_or("").to_string();
                    if let Some(e) = shards
                        .iter_mut()
                        .find(|e| !e.kind_layer && e.dir == dir && e.g1 == g1)
                    {
                        e.size += size;
                    } else {
                        shards.push(ShardGroup {
                            dir: dir.to_string(),
                            ext: String::new(),
                            g1: g1.clone(),
                            name: g1,
                            size,
                            path: p,
                            kind_layer: false,
                        });
                    }
                    return;
                }
                if let Some(caps) = layer_re.captures(stem) {
                    let g1 = caps.get(1).map(|m| m.as_str()).unwrap_or("").to_string();
                    if let Some(e) = shards.iter_mut().find(|e| {
                        e.kind_layer && e.dir == dir && e.g1 == g1 && e.ext == ext
                    }) {
                        e.size += size;
                    } else {
                        shards.push(ShardGroup {
                            dir: dir.to_string(),
                            ext,
                            g1: g1.clone(),
                            name: g1,
                            size,
                            path: p,
                            kind_layer: true,
                        });
                    }
                    return;
                }
                if seen_paths.contains(&p) {
                    return;
                }
                seen_paths.push(p.clone());
                let generic = GENERIC_WEIGHT_PREFIXES
                    .iter()
                    .any(|g| stem.to_lowercase().starts_with(g));
                let parent = base_name(dir);
                let display = if generic && !parent.is_empty() {
                    format!("{parent}/{name}")
                } else {
                    name.to_string()
                };
                models.push(model_entry(
                    &display,
                    &p,
                    crate::totals_ledger::py_round_n(size as f64 / (1024f64.powi(3)), 2),
                    ext.trim_start_matches('.'),
                    "map_dir",
                    &[],
                ));
            },
        );
        for e in shards {
            // format comes from splitext(basename(path))[1] — NOT lowered
            let ext = splitext(base_name(&e.path)).1;
            let parent = base_name(&e.dir);
            let display = if e.kind_layer {
                // per-layer group: the parent dir IS the model identity
                if parent.is_empty() {
                    format!("{}{}", e.name, ext)
                } else {
                    parent.to_string()
                }
            } else {
                let generic = GENERIC_WEIGHT_PREFIXES
                    .iter()
                    .any(|g| e.name.to_lowercase().starts_with(g));
                if generic && !parent.is_empty() {
                    format!("{parent}/{}{}", e.name, ext)
                } else {
                    format!("{}{}", e.name, ext)
                }
            };
            models.push(model_entry(
                &display,
                &e.path,
                crate::totals_ledger::py_round_n(e.size as f64 / (1024f64.powi(3)), 2),
                ext.trim_start_matches('.'),
                "map_dir",
                &[],
            ));
        }
    }
    models
}

// ---------------------------------------------------------------------------
// Phase I.1c (part 2): GET /api/models/map — app.py models_map (15406).
// Composes model_loaders::models_cached() (disk scan x loaders + services)
// with the I.1b store-dir scan, resolves store/service references onto
// physical files with app.py's _mm_match cascade, and groups by nearest root.
// Registered GET-only under MANAGER_MODELMAP_OWNER=shell; everything else
// (map/system, map/reveal, GET /api/models) keeps relaying.
// ---------------------------------------------------------------------------

use crate::config_read;
use crate::flask_json::ApiResponse;
use crate::model_loaders;
use crate::proxy::Proxy;
use axum::extract::{ConnectInfo, Request, State};
use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use serde_json::json;
use std::collections::HashMap;

static MM_QUANT_MERGE: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
static MM_NON_ALNUM: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
static MM_QUANT_HEAD: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
static MM_TRAIL_PAREN: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
static MM_MMPROJ: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
static MM_LMS_REF: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
static MM_DOTNUM_A: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
static MM_DOTNUM_B: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();

fn mm_re(rs: &'static std::sync::OnceLock<regex::Regex>, pat: &str) -> &'static regex::Regex {
    rs.get_or_init(|| regex::Regex::new(pat).unwrap())
}

/// app.py _mm_toks: quant labels collapse to ONE token first (IQ3_S -> iq3s),
/// then split; 'qwen3' + '8'/'27b' neighbours also merge (qwen38).
pub(crate) fn mm_toks(name: &str) -> std::collections::HashSet<String> {
    let lower = name.to_lowercase();
    let merged = mm_re(&MM_QUANT_MERGE, r"(iq|q|nf|bf|fp|nvfp|mxfp|w)(\d+)[\s_-]*(xxs|k_xl|k_m|k_s|k_x|xs|k|xl|l|m|s)\b")
        .replace_all(&lower, |caps: &regex::Captures| {
            format!("{}{}{}", &caps[1], &caps[2], caps[3].replace('_', ""))
        });
    let parts: Vec<String> = mm_re(&MM_NON_ALNUM, r"[^a-z0-9]+")
        .split(&merged)
        .filter(|s| !s.is_empty())
        .map(String::from)
        .collect();
    let mut t: std::collections::HashSet<String> = parts.iter().cloned().collect();
    for i in 0..parts.len().saturating_sub(1) {
        if mm_re(&MM_DOTNUM_A, r"^[a-z]+[0-9]+$").is_match(&parts[i])
            && mm_re(&MM_DOTNUM_B, r"^[0-9]{1,2}b?$").is_match(&parts[i + 1])
        {
            t.insert(parts[i].clone() + &parts[i + 1]);
        }
    }
    t
}

fn mm_quants(t: &std::collections::HashSet<String>) -> std::collections::HashSet<String> {
    let re = mm_re(&MM_QUANT_HEAD, r"^(iq|q|nf|bf|fp|nvfp|mxfp|w)[0-9]");
    t.iter().filter(|x| re.is_match(x)).cloned().collect()
}

fn mm_collapsed(name: &str) -> String {
    mm_re(&MM_NON_ALNUM, r"[^a-z0-9]+")
        .replace_all(&name.to_lowercase(), "")
        .into_owned()
}

/// os.path.dirname / basename as pure string ops (Python never touches the fs).
fn py_dirname(p: &str) -> &str {
    match p.rfind('/') {
        Some(0) => "/",
        Some(i) => &p[..i],
        None => "",
    }
}

fn py_basename(p: &str) -> &str {
    match p.rfind('/') {
        Some(i) => &p[i + 1..],
        None => p,
    }
}

fn truthy(v: Option<&serde_json::Value>) -> bool {
    match v {
        None | Some(serde_json::Value::Null) => false,
        Some(serde_json::Value::Bool(b)) => *b,
        Some(serde_json::Value::String(s)) => !s.is_empty(),
        Some(serde_json::Value::Number(n)) => n.as_f64().map(|x| x != 0.0).unwrap_or(true),
        Some(serde_json::Value::Array(a)) => !a.is_empty(),
        Some(serde_json::Value::Object(o)) => !o.is_empty(),
    }
}

fn size_of(entries: &[serde_json::Value], i: usize) -> f64 {
    entries[i].get("size_gb").and_then(Value::as_f64).unwrap_or(0.0)
}

/// app.py _mm_match(ref, display_name, disk, is_svc): A exact/endswith,
/// B token subset, C >=70% overlap + all quant tokens, D collapsed-file
/// subsequence. disk entries may carry `_claimed`; service refs re-claim.
fn mm_match(
    entries: &mut Vec<serde_json::Value>,
    disk: &[usize],
    reference: &str,
    display_name: &str,
    is_svc: bool,
) -> Option<usize> {
    let st_name0 = reference.rsplit('/').next().unwrap_or("");
    let sl = mm_re(&MM_TRAIL_PAREN, r"\s*\([^()]*\)$").replace(st_name0, "").trim().to_string();
    let mut st_name = st_name0;
    if mm_re(&MM_NON_ALNUM, r"[^a-z0-9]+")
        .split(&sl.to_lowercase())
        .filter(|x| !x.is_empty())
        .count()
        >= 4
    {
        st_name = &sl;
    }
    let st_full = mm_toks(reference);
    let claimed = |d: usize, entries: &Vec<serde_json::Value>| truthy(entries[d].get("_claimed"));
    let name_of = |d: usize, entries: &Vec<serde_json::Value>| {
        entries[d].get("name").and_then(Value::as_str).unwrap_or("").to_string()
    };
    // A) exact / ends-with name match.
    let mut cand: Option<usize> = None;
    for &d in disk {
        if claimed(d, entries) && !is_svc {
            continue;
        }
        let dn = name_of(d, entries).to_lowercase();
        let stl = st_name.to_lowercase();
        if dn == stl || stl.ends_with(&dn) {
            cand = Some(d);
            break;
        }
    }
    let toks_of_disk_name = |d: usize, entries: &Vec<serde_json::Value>| -> std::collections::HashSet<String> {
        let p = entries[d].get("path").and_then(Value::as_str).unwrap_or("").to_string();
        mm_toks(&format!("{} {}", py_basename(&p), py_basename(py_dirname(&p))))
    };
    let skip_aux = |d: usize, entries: &Vec<serde_json::Value>| {
        (claimed(d, entries) && !is_svc)
            || mm_re(&MM_MMPROJ, r"(?i)mmproj|projector").is_match(&name_of(d, entries))
    };
    // B) token subset (org prefix dropped).
    if cand.is_none() {
        let st = mm_toks(st_name);
        if !st.is_empty() {
            for &d in disk {
                if skip_aux(d, entries) {
                    continue;
                }
                let dt = toks_of_disk_name(d, entries);
                if st.is_subset(&dt) {
                    cand = Some(d);
                    break;
                }
            }
        }
    }
    // C) relaxed overlap, quant tokens must all match; scores on the full ref.
    if cand.is_none() {
        let st = &st_full;
        if st.len() >= 4 {
            let qs = mm_quants(st);
            let mut best: Option<usize> = None;
            let mut best_score: (usize, f64) = (0, 0.0);
            for &d in disk {
                if skip_aux(d, entries) {
                    continue;
                }
                let dt = toks_of_disk_name(d, entries);
                let overlap = st.iter().filter(|x| dt.contains(*x)).count();
                if (overlap as f64) >= 0.7 * st.len() as f64 && overlap >= 3 && qs.is_subset(&dt) {
                    let score = (overlap, size_of(entries, d));
                    if score > best_score {
                        best = Some(d);
                        best_score = score;
                    }
                }
            }
            cand = best;
        }
    }
    // D) collapsed parent-dir name is a subsequence of the store name.
    if cand.is_none() {
        let mc = mm_collapsed(display_name);
        for &d in disk {
            if claimed(d, entries) && !is_svc {
                continue;
            }
            let p = entries[d].get("path").and_then(Value::as_str).unwrap_or("").to_string();
            let fc = mm_collapsed(py_basename(py_dirname(&p)));
            if fc.len() >= 8 {
                let mut it = mc.chars();
                if fc.chars().all(|c| it.any(|m| m == c)) {
                    cand = Some(d);
                    break;
                }
            }
        }
    }
    if let Some(c) = cand {
        if let Some(o) = entries[c].as_object_mut() {
            o.insert("_claimed".into(), Value::Bool(true));
        }
    }
    cand
}

const SCAN_SUFFIXES: [&str; 4] = [".gguf", ".safetensors", ".bin", ".rad"];

pub async fn handle_map_get(
    State(proxy): State<Proxy>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    req: Request,
) -> Response {
    if config_read::paths().config_dir.is_none() {
        return crate::config_write::relay_untouched(proxy, req).await;
    }
    // The map is every model on every loader, with paths. It used to reach the
    // caller through Flask's gate; the shell answering it runs the gate now.
    let headers = req.headers().clone();
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    let all = model_loaders::models_cached(&proxy).await;
    let body = build_map(all);
    (StatusCode::OK, ApiResponse(body)).into_response()
}

fn build_map(all: Vec<serde_json::Value>) -> serde_json::Value {
    let cfg = crate::model_scan::platform_cfg();

    // Roots: known model homes + configured dirs + drive roots + service dirs,
    // realpath'd, deepest-first (stable sort like Python's sort key=len).
    let mut roots: Vec<String> = Vec::new();
    {
        let mut add_root = |base: &str| {
            let p = model_loaders::realpath(std::path::Path::new(&crate::model_scan::expand(base)));
            let s = p.to_string_lossy().into_owned();
            if std::path::Path::new(&s).is_dir() && !roots.contains(&s) {
                roots.push(s);
            }
        };
        let hf_default = cfg
            .get("hf_cache")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .unwrap_or("~/.cache/huggingface");
        add_root(hf_default);
        add_root("~/.lmstudio/models");
        add_root("~/.ollama/models");
        for key in ["gguf_dirs", "extra_model_dirs", "model_map_dirs"] {
            if let Some(a) = cfg.get(key).and_then(Value::as_array) {
                for v in a.iter().filter_map(Value::as_str) {
                    add_root(v);
                }
            }
        }
        for p in crate::model_scan::drive_root_paths(&cfg) {
            add_root(&p);
        }
        if let Some(obj) = config_read::services().unwrap_or(Value::Null).as_object() {
            for svc in obj.values() {
                if let Some(p) = svc.get("model_path").and_then(Value::as_str) {
                    if !p.is_empty() {
                        let expanded = crate::model_scan::expand(p);
                        add_root(py_dirname(&expanded));
                    }
                }
            }
        }
    }
    roots.sort_by(|a, b| b.len().cmp(&a.len()));

    // Dedupe by (name, path), merging size + from_service across entries.
    let mut entries: Vec<serde_json::Value> = Vec::new();
    let mut order: Vec<usize> = Vec::new();
    let mut dedup: HashMap<(String, String), usize> = HashMap::new();
    for m in all {
        let name = m.get("name").and_then(Value::as_str).unwrap_or("").to_string();
        let path = m
            .get("path")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .unwrap_or("")
            .to_string();
        let key = (name, path);
        if let Some(&i) = dedup.get(&key) {
            let e = &mut entries[i];
            if let Some(fs) = m.get("from_service") {
                if truthy(Some(fs)) && !truthy(e.get("from_service")) {
                    e["from_service"] = fs.clone();
                }
            }
            if !truthy(e.get("size_gb")) && truthy(m.get("size_gb")) {
                e["size_gb"] = m.get("size_gb").cloned().unwrap();
            }
        } else {
            let i = entries.len();
            dedup.insert(key, i);
            entries.push(m);
            order.push(i);
        }
    }

    // Fill missing sizes (service entries carry none) — single file or a
    // directory tree of weight files.
    for &i in &order {
        if truthy(entries[i].get("size_gb")) {
            continue;
        }
        let p = match entries[i].get("path").and_then(Value::as_str) {
            Some(s) if !s.is_empty() => s.to_string(),
            _ => continue,
        };
        let path = std::path::Path::new(&p);
        if path.is_file() {
            if let Ok(m) = std::fs::metadata(path) {
                entries[i]["size_gb"] =
                    serde_json::json!(crate::totals_ledger::py_round_n(m.len() as f64 / (1024f64.powi(3)), 1));
            }
        } else if path.is_dir() {
            let mut tot = 0u64;
            walk_files(path, &|_| false, &mut |_dir, name| {
                if SCAN_SUFFIXES.iter().any(|s| name.ends_with(s)) {
                    if let Ok(m) = std::fs::metadata(format!("{_dir}/{name}")) {
                        tot += m.len();
                    }
                }
            });
            entries[i]["size_gb"] =
                serde_json::json!(crate::totals_ledger::py_round_n(tot as f64 / (1024f64.powi(3)), 1));
        }
    }

    // Merge in the model-map dirs (Strata/ComfyUI/Radiance caches).
    let mut have_paths: std::collections::HashSet<String> = order
        .iter()
        .filter_map(|&i| entries[i].get("path").and_then(Value::as_str).filter(|s| !s.is_empty()).map(String::from))
        .collect();
    for m in scan_model_map_dirs(&cfg) {
        let p = m.get("path").and_then(Value::as_str).unwrap_or("").to_string();
        if p.is_empty() || have_paths.contains(&p) {
            continue;
        }
        let name = m.get("name").and_then(Value::as_str).unwrap_or("").to_string();
        let i = entries.len();
        entries.push(m);
        order.push(i);
        dedup.insert((name, p.clone()), i);
        have_paths.insert(p);
    }

    // Resolve store-managed / service references to the file they point at.
    let disk: Vec<usize> = order
        .iter()
        .copied()
        .filter(|&i| {
            truthy(entries[i].get("path")) && (entries[i].get("size_gb").and_then(Value::as_f64).unwrap_or(0.0) > 0.0)
        })
        .collect();
    for &i in &order {
        if truthy(entries[i].get("path")) {
            continue;
        }
        let name = entries[i].get("name").and_then(Value::as_str).unwrap_or("").to_string();
        let reference = match mm_re(&MM_LMS_REF, r"^LM Studio \((.+?)\)").captures(&name) {
            Some(c) => c[1].to_string(),
            None => name.clone(),
        };
        let is_svc = truthy(entries[i].get("from_service"));
        if let Some(c) = mm_match(&mut entries, &disk, &reference, &name, is_svc) {
            let cp = entries[c].get("path").cloned().unwrap_or(Value::Null);
            let cs = entries[c].get("size_gb").cloned().unwrap_or(Value::Null);
            let cf = entries[c].get("format").cloned().unwrap_or(Value::Null);
            let cn = entries[c].get("name").cloned().unwrap_or(Value::Null);
            let cfs = entries[c].get("from_service").cloned();
            let e = &mut entries[i];
            e["path"] = cp;
            e["size_gb"] = cs;
            if truthy(Some(&cf)) {
                e["format"] = cf;
            }
            e["name"] = cn;
            if !truthy(e.get("from_service")) {
                e["from_service"] = cfs.unwrap_or(Value::Null);
            }
        }
    }

    // Installed only, one entry per physical file, ignore list respected.
    let ignored = crate::model_write::ignored_paths();
    let mut final_idx: Vec<usize> = Vec::new();
    let mut seen_k: std::collections::HashSet<String> = std::collections::HashSet::new();
    for &i in &order {
        if entries[i].get("size_gb").and_then(Value::as_f64).unwrap_or(0.0) <= 0.0 {
            continue;
        }
        if entries[i].get("downloaded") == Some(&Value::Bool(false)) {
            continue;
        }
        let path = entries[i].get("path").and_then(Value::as_str).unwrap_or("").to_string();
        if !path.is_empty() && ignored.contains(&path) {
            continue;
        }
        let k = if !path.is_empty() {
            path.clone()
        } else {
            entries[i].get("name").and_then(Value::as_str).unwrap_or("").to_lowercase()
        };
        if !seen_k.insert(k.clone()) {
            if let Some(fs) = entries[i].get("from_service") {
                if truthy(Some(fs)) {
                    if let Some(&fi) = final_idx.iter().find(|&&fi| {
                        let fp = entries[fi].get("path").and_then(Value::as_str).unwrap_or("").to_string();
                        let fk = if !fp.is_empty() {
                            fp
                        } else {
                            entries[fi].get("name").and_then(Value::as_str).unwrap_or("").to_lowercase()
                        };
                        fk == k
                    }) {
                        if !truthy(entries[fi].get("from_service")) {
                            entries[fi]["from_service"] = fs.clone();
                        }
                    }
                }
            }
            continue;
        }
        final_idx.push(i);
    }

    // Group by nearest root; no path -> 'store'.
    let mut loc_map: Vec<(String, serde_json::Value, f64, Vec<usize>)> = Vec::new();
    let mut loc_ix: HashMap<String, usize> = HashMap::new();
    let mut store: Vec<usize> = Vec::new();
    for &i in &final_idx {
        let p = match entries[i].get("path").and_then(Value::as_str) {
            Some(s) if !s.is_empty() => s.to_string(),
            _ => {
                store.push(i);
                continue;
            }
        };
        let dir = py_dirname(&p);
        let rp = model_loaders::realpath(std::path::Path::new(dir)).to_string_lossy().into_owned();
        let label = roots
            .iter()
            .find(|r| rp == **r || rp.starts_with(&format!("{r}/")))
            .cloned()
            .unwrap_or_else(|| rp.clone());
        let ix = match loc_ix.get(&label) {
            Some(&x) => x,
            None => {
                let x = loc_map.len();
                loc_map.push((label.clone(), serde_json::json!({}), 0.0, Vec::new()));
                loc_ix.insert(label, x);
                x
            }
        };
        loc_map[ix].3.push(i);
        loc_map[ix].2 += entries[i].get("size_gb").and_then(Value::as_f64).unwrap_or(0.0);
    }

    let mut locations: Vec<Value> = Vec::new();
    let mut groups: Vec<(String, f64, Vec<usize>)> =
        loc_map.into_iter().map(|(p, _, t, ms)| (p, t, ms)).collect();
    for g in groups.iter_mut() {
        g.2.sort_by(|a, b| size_of(&entries, *b).total_cmp(&size_of(&entries, *a)));
        g.1 = crate::totals_ledger::py_round_n(g.1, 1);
    }
    groups.sort_by(|a, b| b.1.total_cmp(&a.1));
    for (label, total, ms) in groups {
        locations.push(json!({
            "path": label,
            "models": ms.iter().map(|&i| entries[i].clone()).collect::<Vec<Value>>(),
            "total_gb": total,
            "count": ms.len(),
        }));
    }
    let total_gb = crate::totals_ledger::py_round_n(
        final_idx.iter().map(|&i| entries[i].get("size_gb").and_then(Value::as_f64).unwrap_or(0.0)).sum(),
        1,
    );
    json!({
        "locations": locations,
        "store": store.iter().map(|&i| entries[i].clone()).collect::<Vec<Value>>(),
        "total_models": final_idx.len(),
        "total_gb": total_gb,
    })
}

#[cfg(test)]
mod map_get_tests {
    use super::*;

    #[test]
    fn mm_toks_collapses_quants_and_merges_dotnums() {
        let t = mm_toks("Qwen3.8-Flash-Next IQ3_XXS");
        assert!(t.contains("iq3xxs"), "{t:?}");
        assert!(t.contains("qwen3"), "{t:?}");
        let t2 = mm_toks("qwen3.8 27b mxfp4");
        assert!(t2.contains("qwen38"), "{t2:?}");
        assert!(t2.contains("mxfp4"), "{t2:?}");
        // IQ3_S and IQ3_XXS must NOT share an exact quant token (the
        // double-count bug the merge was built for).
        let a = mm_toks("model IQ3_S.gguf");
        let b = mm_toks("model IQ3_XXS.gguf");
        assert!(a.contains("iq3s") && !a.contains("iq3xxs"));
        assert!(b.contains("iq3xxs") && !a.contains("iq3xxs"));
    }

    #[test]
    fn mm_quants_subset_filters_variant_mismatches() {
        let st = mm_toks("Qwen3.8 UD-IQ3_XXS");
        let qs = mm_quants(&st);
        assert!(qs.contains("iq3xxs"));
        let dt = mm_toks("qwen38-ud-iq3_s-thing.gguf");
        assert!(!qs.is_subset(&dt), "IQ3_XXS must not claim an IQ3_S file");
    }

    #[test]
    fn py_path_ops_match_python_edge_shapes() {
        assert_eq!(py_dirname("/x/y/"), "/x/y");
        assert_eq!(py_basename("/x/y/"), "");
        assert_eq!(py_dirname("/y.gguf"), "/");
        assert_eq!(py_basename("y.gguf"), "y.gguf");
        assert_eq!(py_dirname("y.gguf"), "");
    }
}

#[cfg(test)]
mod tests {

    use super::*;
    use std::io::Write;

    fn fx(label: &str) -> std::path::PathBuf {
        // per-test label: the suites run in parallel and share a process id
        let d = std::env::temp_dir().join(format!(
            "mm-test-{}-{}",
            std::process::id(),
            label
        ));
        let _ = fs::remove_dir_all(&d);
        d
    }

    fn file(path: &Path, len: usize) -> std::path::PathBuf {
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        let mut f = fs::File::create(path).unwrap();
        f.write_all(&vec![0u8; len]).unwrap();
        path.to_path_buf()
    }

    #[test]
    fn sidecar_rules() {
        assert!(gguf_sidecar("mmproj-bf16.somemodel.gguf"));
        assert!(gguf_sidecar("mtp-something.gguf"));
        assert!(gguf_sidecar("model.mtp-2.gguf"));
        assert!(!gguf_sidecar("model.gguf"));
    }

    #[test]
    fn ollama_store_reads_manifest_sizes() {
        let d = fx("ollama");
        let m = d.join("manifests/library/llama3");
        file(&m.join("latest"), 0);
        fs::write(
            &m.join("latest"),
            r#"{"layers":[{"size":100},{"size":"200"}],"config":{"size":300}}"#,
        )
        .unwrap();
        file(&m.join("135m"), 0);
        fs::write(&m.join("135m"), r#"{"layers":[{"size":5}]}"#).unwrap();
        file(&d.join("manifests/library/bad/latest"), 0);
        fs::write(&d.join("manifests/library/bad/latest"), "not json").unwrap();
        let got = scan_ollama_store(&d.join("manifests"));
        let names: Vec<&str> = got.iter().map(|m| m["name"].as_str().unwrap()).collect();
        assert!(names.contains(&"llama3"), "{names:?}");
        assert!(names.contains(&"llama3:135m"), "{names:?}");
        assert!(!names.iter().any(|n| n.starts_with("bad")), "{names:?}");
        let latest = got.iter().find(|m| m["name"] == "llama3").unwrap();
        assert_eq!(latest["size_gb"].as_f64().unwrap(), 0.0); // 600 B rounds to 0.0
        assert_eq!(latest["source"], "ollama_store");
        assert_eq!(latest["loaders"].as_array().unwrap().len(), 1);
        let _ = fs::remove_dir_all(&d);
    }

    #[test]
    fn hf_cache_entries_are_per_repo_dir() {
        let d = fx("hf");
        let hub = d.join("hub/models--org--repo/snapshots/hash1");
        file(&hub.join("config.json"), 10);
        // 1 GiB blob + 10 B -> round(1.0000000009, 1)
        file(&hub.join("model.safetensors"), 1usize << 30);
        // weightless repo -> skipped entirely
        file(&d.join("hub/models--x--y/snapshots/h2/config.json"), 5);
        // name = stem minus 'models--', FIRST '--' becomes '/'
        file(&d.join("hub/models--a--b--c/snapshots/h3/m.gguf"), 1 << 30);
        let cfg = serde_json::json!({"hf_cache": d.to_str().unwrap()});
        let got = scan_hf_cache(&cfg);
        assert_eq!(got.len(), 2, "{got:?}");
        // repos iterate sorted(glob) — models--a--b--c sorts first
        assert_eq!(got[0]["name"], "a/b--c");
        assert_eq!(got[1]["name"], "org/repo");
        assert_eq!(got[1]["path"], d.join("hub/models--org--repo").to_str().unwrap());
        assert_eq!(got[1]["size_gb"], 1.0);
        assert_eq!(got[1]["format"], "weights"); // the isdir quirk
        assert_eq!(got[1]["source"], "hf_cache");
        let _ = fs::remove_dir_all(&d);
    }

    #[test]
    fn gguf_dirs_skip_sidecars_and_sort() {
        let d = fx("gguf");
        file(&d.join("b.gguf"), 1024);
        file(&d.join("a.mmproj.gguf"), 10);
        file(&d.join("mtp-x.gguf"), 10);
        file(&d.join("sub/c.gguf"), 1024);
        let cfg = serde_json::json!({
            "gguf_dirs": [d.to_str().unwrap()],
            "discovered_model_dirs": [],
            "scan_drive_mounts": false,
        });
        let got = scan_gguf_dirs(&cfg);
        let paths: Vec<&str> = got.iter().map(|m| m["path"].as_str().unwrap()).collect();
        assert_eq!(paths.len(), 2, "{paths:?}");
        assert!(paths.iter().any(|p| p.ends_with("/b.gguf")));
        assert!(paths.iter().any(|p| p.ends_with("/sub/c.gguf")));
        assert_eq!(got[0]["loaders"].as_array().unwrap().len(), 2);
        let _ = fs::remove_dir_all(&d);
    }

    #[test]
    fn map_dirs_group_shards_and_layers() {
        let d = fx("mapdirs");
        // multi-shard: stem 'model' is generic -> parent-prefixed display
        file(&d.join("repo/model-00001-of-00002.safetensors"), 1 << 30);
        file(&d.join("repo/model-00002-of-00002.safetensors"), 1 << 30);
        // generic single file gets the parent-dir prefix
        file(&d.join("other/model.safetensors"), 1 << 29);
        // per-layer group: the parent dir IS the display name
        file(&d.join("layered/w3rot-L00.safetensors"), 1000);
        file(&d.join("layered/w3rot-L01.safetensors"), 1000);
        let cfg = serde_json::json!({
            "model_map_dirs": [d.to_str().unwrap()],
            "discovered_model_dirs": [],
            "scan_drive_mounts": false,
        });
        let got = scan_model_map_dirs(&cfg);
        let names: Vec<&str> = got.iter().map(|m| m["name"].as_str().unwrap()).collect();
        let by = |n: &str| got.iter().find(|m| m["name"] == n).cloned();
        assert!(
            names.contains(&"repo/model.safetensors"),
            "{names:?}"
        );
        assert_eq!(by("repo/model.safetensors").unwrap()["size_gb"], 2.0);
        assert!(names.contains(&"other/model.safetensors"), "{names:?}");
        assert!(names.contains(&"layered"), "{names:?}");
        assert_eq!(by("layered").unwrap()["size_gb"], 0.0);
        for m in &got {
            assert_eq!(m["source"], "map_dir");
        }
        let _ = fs::remove_dir_all(&d);
    }
}
