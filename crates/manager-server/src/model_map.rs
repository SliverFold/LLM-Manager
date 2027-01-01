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
    ".pixi",
    ".cache",
    ".git",
    "node_modules",
    "__pycache__",
    "venv",
    ".venv",
    ".conda",
    "share",
    "games",
    "playwright",
    ".pnpm-store",
    "games",
    "runtime-cache",
];

// base.py MODEL_MAP_WEIGHT_EXTS. NOTE: match is on splitext()[1] (the LAST
// dot), so '.safetensors.index.json' can never match — kept for faithfulness.
// consumed by GET /api/models/map once I.1b-2 wires the route; tested now
#[allow(dead_code)]
const MODEL_MAP_WEIGHT_EXTS: &[&str] = &[
    ".gguf",
    ".safetensors",
    ".bin",
    ".pt",
    ".onnx",
    ".ckpt",
    ".safetensors.index.json",
];

// base.py _GENERIC_WEIGHT_PREFIXES — basenames too generic to display alone.
// consumed by GET /api/models/map once I.1b-2 wires the route; tested now
#[allow(dead_code)]
const GENERIC_WEIGHT_PREFIXES: &[&str] = &[
    "model",
    "consolidated",
    "pytorch_model",
    "params",
    "fp16",
    "fp32",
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

/// Python char-slice s[9:] (not a byte slice).
fn char_slice_9(s: &str) -> String {
    s.chars().skip(9).collect()
}

/// os.walk (follow_links=False): symlink→file counts as a file (scandir
/// follows for CLASSIFICATION but walk never descends symlinked dirs).
fn walk_files<F: FnMut(&str, &str)>(root: &Path, skip: &dyn Fn(&str) -> bool, f: &mut F) {
    let mut stack = vec![root.to_path_buf()];
    while let Some(dir) = stack.pop() {
        let rd = match fs::read_dir(&dir) {
            Ok(rd) => rd,
            Err(_) => continue,
        };
        let dp = match dir.to_str() {
            Some(s) => s.to_string(),
            None => continue,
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
        stack.extend(subdirs);
    }
}

/// HF hub cache: every models--org--repo/snapshots/<hash> dir (dir_bytes
/// follows symlinks, mirroring os.walk(followlinks=True) over the blobs).
fn scan_hf_cache(cfg: &Value) -> Vec<Value> {
    let mut out = Vec::new();
    let hub = Path::new(&crate::model_scan::expand(
        cfg.get("hf_cache")
            .and_then(Value::as_str)
            .unwrap_or("~/.cache/huggingface"),
    ))
    .join("hub");
    if !hub.is_dir() {
        return out;
    }
    let mut stems: Vec<String> = fs::read_dir(&hub)
        .ok()
        .map(|rd| {
            rd.flatten()
                .filter_map(|e| e.file_name().to_str().map(str::to_string))
                .filter(|n| n.starts_with("models--"))
                .collect()
        })
        .unwrap_or_default();
    stems.sort(); // Python's sorted(glob('models--*'))
    for stem in stems {
        let snapshots = hub.join(&stem).join("snapshots");
        if !snapshots.is_dir() {
            continue;
        }
        // iterdir is UNSORTED in Python — readdir order, faithfully.
        let dirs: Vec<String> = fs::read_dir(&snapshots)
            .ok()
            .map(|rd| {
                rd.flatten()
                    .filter(|e| e.file_type().map(|ft| ft.is_dir()).unwrap_or(false))
                    .filter_map(|e| e.path().to_str().map(str::to_string))
                    .collect()
            })
            .unwrap_or_default();
        for d in dirs {
            let mut total = 0u64;
            dir_bytes_follow(Path::new(&d), &mut total, 0);
            // 'safetensors' if any DIRECTORY ends in .safetensors (base.py's
            // quirk — always false in practice)
            let fmt = fs::read_dir(&d)
                .map(|rd| {
                    rd.flatten().any(|e| {
                        e.file_type()
                            .map(|ft| {
                                ft.is_dir()
                                    && e.file_name().to_string_lossy().ends_with(".safetensors")
                            })
                            .unwrap_or(false)
                    })
                })
                .unwrap_or(false);
            out.push(model_entry(
                &char_slice_9(&stem), // [len('models--')+1:] — the upstream off-by-one
                &d,
                crate::totals_ledger::py_round_n(total as f64 / (1024f64.powi(3)), 1),
                if fmt { "safetensors" } else { "weights" },
                "hf_cache",
                &["vllm"],
            ));
        }
    }
    out
}

fn dir_bytes_follow(p: &Path, total: &mut u64, depth: u32) {
    if depth > 64 {
        return;
    }
    let rd = match fs::read_dir(p) {
        Ok(rd) => rd,
        Err(_) => return,
    };
    for e in rd.flatten() {
        let path = e.path();
        // metadata() FOLLOWS symlinks — HF snapshots are link farms to blobs/
        match fs::metadata(&path) {
            Ok(md) if md.is_dir() => dir_bytes_follow(&path, total, depth + 1),
            Ok(md) if md.is_file() => *total += md.len(),
            _ => {}
        }
    }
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

fn scan_gguf_dirs(cfg: &Value) -> Vec<Value> {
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
            "lmstudio",
            &["lmstudio"],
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
fn scan_ollama_store(manifests: &Path) -> Vec<Value> {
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
    fn hf_cache_sizes_follow_symlink_blobs() {
        let d = fx("hf");
        let hub = d.join("hub/models--org--repo/snapshots/hash1");
        file(&hub.join("config.json"), 10);
        // 1 GiB blob + 10 B -> round(1.0000000009, 1)
        file(&hub.join("model.safetensors"), 1usize << 30);
        let cfg = serde_json::json!({"hf_cache": d.to_str().unwrap()});
        let got = scan_hf_cache(&cfg);
        assert_eq!(got.len(), 1);
        // stem[9:] — the upstream off-by-one (models-- = 8 chars)
        assert_eq!(got[0]["name"], "rg--repo");
        assert_eq!(got[0]["size_gb"], 1.0);
        assert_eq!(got[0]["format"], "weights"); // the isdir quirk
        assert_eq!(got[0]["source"], "hf_cache");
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
