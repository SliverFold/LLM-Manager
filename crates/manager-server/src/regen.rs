//! Loader regen pipeline (Phase I.2): start_service's
//! loader.build_service() arm — the model-card path G.7 left relayed.
//!
//! I.2a owns llama_cpp (the GGUF cards); vllm/paiton follow. The gate in
//! launcher::start_g7 only routes llama_cpp model cards here; everything
//! else still relays.
//!
//! Byte-shape is the contract: the start/stop scripts written here are run
//! verbatim by bash and compared byte-for-byte against app.py's output by
//! tests/test_shell_parity_phase_i2a.py.

#![cfg(unix)]

use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

use serde_json::{json, Map, Value};

use crate::config_read;
use crate::loader_perf_gen::{loader_perf, LoaderPerf, PerfPreset};
use crate::model_scan::{expand, platform_cfg};
use crate::model_write::py_normpath;

// ---------------------------------------------------------------------------
// base.py _extra_path()/which(): the systemd PATH is minimal, so detection
// and the scripts' PATH header both use PATH + the user-bin extras.
// ---------------------------------------------------------------------------

pub(crate) fn extra_path() -> String {
    let base = std::env::var("PATH").unwrap_or_else(|_| "/usr/bin:/bin".to_string());
    let extras = [
        "/usr/local/bin".to_string(),
        expand("~/.lmstudio/bin"),
        expand("~/.local/bin"),
        expand("~/.cargo/bin"),
        "/opt/rocm/bin".to_string(),
    ];
    let mut parts: Vec<String> = base.split(':').map(str::to_string).collect();
    for e in extras {
        if !parts.contains(&e) {
            parts.push(e);
        }
    }
    parts.join(":")
}

/// shutil.which(name, path=_extra_path()): first executable hit.
fn which_extra(name: &str) -> Option<PathBuf> {
    for dir in extra_path().split(':') {
        if dir.is_empty() {
            continue;
        }
        let cand = Path::new(dir).join(name);
        if let Ok(md) = std::fs::metadata(&cand) {
            use std::os::unix::fs::PermissionsExt;
            if md.is_file() && md.permissions().mode() & 0o111 != 0 {
                return Some(cand);
            }
        }
    }
    None
}

// ---------------------------------------------------------------------------
// base.Loader perf_selection/perf_entries/perf_merge over the generated
// table. Tri-state selection: no key => vendor baseline; list => those arms
// ('default' and empties filtered); scalar => one arm.
// ---------------------------------------------------------------------------

fn truthy_json(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

fn normalize_pid(x: &Value) -> Option<String> {
    let s = py_str(x);
    if s.is_empty() || s == "default" {
        None
    } else {
        Some(s)
    }
}

fn perf_selection(params: &Map<String, Value>, lp: &LoaderPerf, vendor: &str) -> Vec<String> {
    let sel: Option<Vec<String>> = match params.get("perf_preset") {
        None | Some(Value::Null) => None,
        Some(Value::Array(a)) if a.is_empty() => None,
        Some(Value::Array(a)) => Some(a.iter().filter_map(normalize_pid).collect()),
        Some(v) => Some(vec![normalize_pid(v)].into_iter().flatten().collect()),
    };
    match sel {
        None => lp
            .defaults
            .iter()
            .find(|(v, _)| *v == vendor)
            .map(|(_, ids)| ids.iter().map(|s| s.to_string()).collect())
            .unwrap_or_default(),
        Some(ids) => ids,
    }
}

fn perf_entries(params: &Map<String, Value>, lp: &LoaderPerf, vendor: &str) -> Vec<&'static PerfPreset> {
    let mut out = Vec::new();
    for pid in perf_selection(params, lp, vendor) {
        let p = match lp.presets.iter().find(|p| p.id == pid) {
            Some(p) => p,
            None => continue,
        };
        if !p.vendors.is_empty() && !p.vendors.contains(&vendor) {
            continue;
        }
        out.push(p);
    }
    out
}

struct PerfMerged {
    args: Vec<String>,
    /// insertion-ordered; an update rewrites the value IN PLACE (dict
    /// semantics: first insert keeps the position).
    env: Vec<(String, String)>,
}

fn perf_merge(entries: &[&'static PerfPreset]) -> PerfMerged {
    let mut args: Vec<String> = Vec::new();
    let mut env: Vec<(String, String)> = Vec::new();
    for e in entries {
        for a in e.args {
            let a = a.to_string();
            let nm = a.split_whitespace().next().unwrap_or("").to_string();
            args.retain(|x| x.split_whitespace().next().unwrap_or("") != nm);
            args.push(a);
        }
        for (k, v) in e.env {
            match env.iter_mut().find(|(ek, _)| ek == k) {
                Some(slot) => slot.1 = v.to_string(),
                None => env.push((k.to_string(), v.to_string())),
            }
        }
    }
    PerfMerged { args, env }
}

// ---------------------------------------------------------------------------
// base.write_scripts: PATH header after the shebang, 0700, mgr_<key>_{start,stop}.sh
// ---------------------------------------------------------------------------

pub(crate) fn scripts_dir() -> PathBuf {
    let cfg = platform_cfg();
    let d = cfg
        .get("generated_scripts_dir")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .unwrap_or("scripts/generated");
    let d = expand(d);
    if Path::new(&d).is_absolute() {
        PathBuf::from(d)
    } else {
        // Python resolves relative against its own repo root (the parent of
        // loaders/); the shell must land in the SAME directory or the two
        // engines regenerate different files.
        let repo = config_read::paths()
            .repo_dir
            .clone()
            .unwrap_or_else(|| PathBuf::from("."));
        repo.join(d)
    }
}

pub(crate) fn write_scripts(start: &str, stop: &str, key: &str) -> std::io::Result<(String, String)> {
    let dir = scripts_dir();
    std::fs::create_dir_all(&dir)?;
    let header = format!("export PATH=\"{}:$PATH\"\n", extra_path());
    let mut paths = Vec::new();
    for (name, content) in [
        (format!("mgr_{key}_start.sh"), start),
        (format!("mgr_{key}_stop.sh"), stop),
    ] {
        let path = dir.join(name);
        // _with_path_header: insert right after a leading '#!' line.
        let body = match content.split_once('\n') {
            Some((first, rest)) if first.starts_with("#!") => {
                format!("{first}\n{header}{rest}")
            }
            _ => content.to_string(),
        };
        std::fs::write(&path, body)?;
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o700))?;
        paths.push(path.to_string_lossy().into_owned());
    }
    Ok((paths.remove(0), paths.remove(0)))
}

// ---------------------------------------------------------------------------
// Python int()/str() fidelity for the params build_service reads.
// ---------------------------------------------------------------------------

fn py_str(v: &Value) -> String {
    match v {
        Value::Null => "None".into(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        Value::String(s) => s.clone(),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                i.to_string()
            } else if let Some(u) = n.as_u64() {
                u.to_string()
            } else {
                // str(float): Python's shortest repr; integral keeps '.0'.
                let f = n.as_f64().unwrap_or(0.0);
                if f.fract() == 0.0 && f.is_finite() {
                    format!("{f:.1}")
                } else {
                    format!("{f}")
                }
            }
        }
        v => v.to_string(),
    }
}

/// int(x) — None on TypeError/ValueError. Floats truncate toward zero;
/// strings go through CPython's int(str) rules (sign, underscores).
fn py_int_val(v: &Value) -> Option<i64> {
    match v {
        Value::Bool(b) => Some(*b as i64),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                Some(i)
            } else {
                n.as_f64().map(|f| f.trunc() as i64)
            }
        }
        Value::String(s) => {
            let t = s.trim();
            let (sign, digits) = match t.strip_prefix('+') {
                Some(r) => (1i64, r),
                None => match t.strip_prefix('-') {
                    Some(r) => (-1i64, r),
                    None => (1i64, t),
                },
            };
            if digits.is_empty()
                || digits.starts_with('_')
                || digits.ends_with('_')
                || !digits.chars().all(|c| c.is_ascii_digit() || c == '_')
                || digits.contains("__")
            {
                return None;
            }
            let cleaned: String = digits.chars().filter(|c| *c != '_').collect();
            cleaned.parse::<i64>().ok().map(|i| sign * i)
        }
        _ => None,
    }
}

fn py_int_err(v: &Value) -> String {
    match v {
        Value::String(s) => format!("invalid literal for int() with base 10: '{s}'"),
        v => format!(
            "int() argument must be a string, a bytes-like object or a real number, not '{}'",
            py_type_name(v)
        ),
    }
}

fn py_type_name(v: &Value) -> &'static str {
    match v {
        Value::Null => "NoneType",
        Value::Bool(_) => "bool",
        Value::Number(n) if n.is_i64() => "int",
        Value::Number(_) => "float",
        Value::String(_) => "str",
        Value::Array(_) => "list",
        Value::Object(_) => "dict",
    }
}

// ---------------------------------------------------------------------------
// GGUF header read + native window (_model_native_window).
// ---------------------------------------------------------------------------

/// _get_gguf_config/_parse_gguf_header port: GGUF KV metadata mapped onto
/// the synthetic HF-config shape (_calc_kv_per_token reads it unchanged).
/// Reads the first 8 MiB (the KV section precedes tensor data); any read
/// failure => None (GGUFReader raising is the same answer). Returns
/// (path used, config) so the caller can reuse the resolved path.
pub(crate) fn get_gguf_config(model: &str, svc: &Value) -> Option<(PathBuf, Value)> {
    let path = find_gguf_file(model, svc)?;
    let cfg = parse_gguf_header(&path)?;
    Some((path, cfg))
}

fn parse_gguf_header(path: &Path) -> Option<Value> {
    use std::io::{Cursor, Read, Seek, SeekFrom};
    let mut f = std::fs::File::open(path).ok()?;
    let mut buf = Vec::new();
    f.by_ref().take(8 << 20).read_to_end(&mut buf).ok()?;
    let mut c = Cursor::new(&buf[..]);

    fn rd_u32(c: &mut Cursor<&[u8]>) -> Option<u32> {
        let mut b = [0u8; 4];
        c.read_exact(&mut b).ok()?;
        Some(u32::from_le_bytes(b))
    }
    fn rd_u64(c: &mut Cursor<&[u8]>) -> Option<u64> {
        let mut b = [0u8; 8];
        c.read_exact(&mut b).ok()?;
        Some(u64::from_le_bytes(b))
    }
    fn rd_str(c: &mut Cursor<&[u8]>) -> Option<String> {
        let n = rd_u64(c)? as usize;
        if c.position() + n as u64 > c.get_ref().len() as u64 {
            return None;
        }
        let mut b = vec![0u8; n];
        c.read_exact(&mut b).ok()?;
        Some(String::from_utf8_lossy(&b).into_owned())
    }
    /// one scalar/array value; None = unreadable (=> whole parse fails).
    fn rd_val(c: &mut Cursor<&[u8]>, ty: u32) -> Option<Value> {
        match ty {
            0 => { let mut b = [0u8; 1]; c.read_exact(&mut b).ok()?; Some(json!(b[0])) }
            1 => { let mut b = [0u8; 1]; c.read_exact(&mut b).ok()?; Some(json!(b[0] as i8)) }
            2 => { let mut b = [0u8; 2]; c.read_exact(&mut b).ok()?; Some(json!(u16::from_le_bytes(b))) }
            3 => { let mut b = [0u8; 2]; c.read_exact(&mut b).ok()?; Some(json!(i16::from_le_bytes(b))) }
            4 => Some(json!(rd_u32(c)?)),
            5 => { let mut b = [0u8; 4]; c.read_exact(&mut b).ok()?; Some(json!(i32::from_le_bytes(b))) }
            6 => { let mut b = [0u8; 4]; c.read_exact(&mut b).ok()?; Some(json!(f32::from_le_bytes(b) as f64)) }
            7 => { let mut b = [0u8; 1]; c.read_exact(&mut b).ok()?; Some(json!(b[0] != 0)) }
            8 => Some(json!(rd_str(c)?)),
            9 => {
                let ity = rd_u32(c)?;
                let n = rd_u64(c)? as usize;
                if n > (1 << 22) {
                    return None; // nonsense length => unreadable
                }
                let mut out = Vec::with_capacity(n);
                for _ in 0..n {
                    out.push(rd_val(c, ity)?);
                }
                Some(Value::Array(out))
            }
            10 => Some(json!(rd_u64(c)?)),
            11 => { let mut b = [0u8; 8]; c.read_exact(&mut b).ok()?; Some(json!(i64::from_le_bytes(b))) }
            12 => { let mut b = [0u8; 8]; c.read_exact(&mut b).ok()?; Some(json!(f64::from_le_bytes(b))) }
            _ => None,
        }
    }
    fn skip_val(c: &mut Cursor<&[u8]>, ty: u32) -> Option<()> {
        match ty {
            0 | 1 | 7 => { c.seek(SeekFrom::Current(1)).ok()?; }
            2 | 3 => { c.seek(SeekFrom::Current(2)).ok()?; }
            4 | 5 | 6 => { c.seek(SeekFrom::Current(4)).ok()?; }
            10 | 11 | 12 => { c.seek(SeekFrom::Current(8)).ok()?; }
            8 => { let n = rd_u64(c)?; c.seek(SeekFrom::Current(n as i64)).ok()?; }
            9 => { let ity = rd_u32(c)?; let n = rd_u64(c)?; for _ in 0..n.min(1 << 20) { skip_val(c, ity)?; } }
            _ => return None,
        }
        Some(())
    }

    let mut magic = [0u8; 4];
    c.read_exact(&mut magic).ok()?;
    if &magic != b"GGUF" {
        return None;
    }
    let version = rd_u32(&mut c)?;
    let n_kv = if version == 1 {
        let _t = rd_u32(&mut c)?;
        rd_u32(&mut c)? as u64
    } else if version == 2 || version == 3 {
        let _t = rd_u64(&mut c)?;
        rd_u64(&mut c)?
    } else {
        return None;
    };
    // GGUFReader.get_field decodes on demand; we keep every key the synthetic
    // config could read, arch-prefixed ones matched after the walk.
    const WANT_SUFFIXES: &[&str] = &[
        ".context_length", ".rope.scaling.type", ".rope.scaling.factor",
        ".block_count", ".n_layer", ".embedding_length", ".n_embd",
        ".attention.head_count", ".attention.head_count_kv", ".n_head", ".n_head_kv",
        ".attention.key_length", ".attention.value_length", ".full_attention_interval",
    ];
    let mut found: Vec<(String, Value)> = Vec::new();
    for _ in 0..n_kv {
        let key = rd_str(&mut c)?;
        let ty = rd_u32(&mut c)?;
        if key == "general.architecture" || WANT_SUFFIXES.iter().any(|s| key.ends_with(s)) {
            found.push((key.clone(), rd_val(&mut c, ty)?));
        } else {
            skip_val(&mut c, ty)?;
        }
    }
    let decode = |k: &str| -> Option<Value> {
        found.iter().find(|(fk, _)| fk == k).map(|(_, v)| v.clone())
    };
    let truth = |v: &Value| truthy_json(v);

    let arch = match decode("general.architecture") {
        Some(Value::String(a)) if !a.is_empty() => a,
        _ => return None, // `if not arch: return None`
    };
    let mut config = Map::new();
    if let Some(v) = decode(&format!("{arch}.context_length")) {
        if truth(&v) {
            config.insert("max_position_embeddings".into(), json!(py_int_val(&v).unwrap_or(0)));
        }
    }
    let rope_type = decode(&format!("{arch}.rope.scaling.type"));
    if rope_type.as_ref().is_some_and(truth) {
        let factor = decode(&format!("{arch}.rope.scaling.factor"));
        let factor_f = match factor {
            Some(ref f) if truth(f) => f.as_f64().unwrap_or(1.0),
            _ => 1.0,
        };
        config.insert("rope_scaling".into(), json!({
            "type": rope_type.unwrap().as_str().unwrap_or_default(),
            "factor": factor_f,
        }));
    }
    for (gguf_field, hf_field) in [("block_count", "num_hidden_layers"), ("n_layer", "num_hidden_layers")] {
        if let Some(v) = decode(&format!("{arch}.{gguf_field}")) {
            config.insert(hf_field.into(), json!(py_int_val(&v).unwrap_or(0)));
            break;
        }
    }
    let embd = decode(&format!("{arch}.embedding_length")).filter(truth)
        .or_else(|| decode(&format!("{arch}.n_embd")));
    if embd.as_ref().is_some_and(truth) {
        config.insert("hidden_size".into(), json!(py_int_val(&embd.unwrap()).unwrap_or(0)));
    }
    let n_head = decode(&format!("{arch}.attention.head_count")).filter(truth)
        .or_else(|| decode(&format!("{arch}.n_head")));
    if n_head.as_ref().is_some_and(truth) {
        config.insert("num_attention_heads".into(), json!(py_int_val(&n_head.unwrap()).unwrap_or(0)));
    }
    let n_head_kv = decode(&format!("{arch}.attention.head_count_kv")).filter(truth)
        .or_else(|| decode(&format!("{arch}.n_head_kv")));
    if n_head_kv.as_ref().is_some_and(truth) {
        config.insert("num_key_value_heads".into(), json!(py_int_val(&n_head_kv.unwrap()).unwrap_or(0)));
    }
    let head_dim = decode(&format!("{arch}.attention.key_length")).filter(truth)
        .or_else(|| decode(&format!("{arch}.attention.value_length")));
    if head_dim.as_ref().is_some_and(truth) {
        config.insert("head_dim".into(), json!(py_int_val(&head_dim.unwrap()).unwrap_or(0)));
    }
    let interval = decode(&format!("{arch}.full_attention_interval"));
    let total_layers = config
        .get("num_hidden_layers")
        .and_then(py_int_val)
        .unwrap_or(0);
    if let Some(iv) = interval.filter(truth) {
        let iv = py_int_val(&iv).unwrap_or(0);
        if iv > 1 && total_layers > 0 {
            config.insert("full_attention_interval".into(), json!(iv));
            config.insert("layer_types".into(), json!(
                (0..total_layers)
                    .map(|i| if i % iv == 0 { "full_attention" } else { "linear_attention" })
                    .collect::<Vec<_>>()
            ));
        }
    }
    Some(Value::Object(config))
}

/// Path.home()/.lmstudio/models recursive exact-name search. (Python's
/// rglob treats the name as a glob pattern — deviation documented; card
/// filenames with glob metacharacters are not a real shape.)
fn find_gguf_file(model: &str, svc: &Value) -> Option<PathBuf> {
    let lmstudio = PathBuf::from(expand("~/.lmstudio/models"));
    for name in [
        svc.get("full_name").and_then(Value::as_str).unwrap_or(""),
        model,
    ] {
        if name.is_empty() {
            continue;
        }
        let p = Path::new(name);
        if p.exists() && p.extension().and_then(|e| e.to_str()) == Some("gguf") {
            return Some(p.to_path_buf());
        }
        if name.ends_with(".gguf") {
            if let Some(hit) = rglob_file(&lmstudio, name) {
                return Some(hit);
            }
        }
    }
    None
}

fn rglob_file(root: &Path, name: &str) -> Option<PathBuf> {
    let mut stack = vec![root.to_path_buf()];
    while let Some(d) = stack.pop() {
        let Ok(rd) = std::fs::read_dir(&d) else { continue };
        let mut dirs = Vec::new();
        for e in rd.flatten() {
            let p = e.path();
            if p.is_dir() {
                dirs.push(p);
            } else if p.file_name().and_then(|n| n.to_str()) == Some(name) {
                return Some(p);
            }
        }
        stack.extend(dirs);
    }
    None
}

/// The rig's Paiton plugin cache aliases (verbatim from app.py).
fn paiton_cache_dir(model: &str) -> Option<PathBuf> {
    let root = PathBuf::from(expand("~/Desktop/AI/paiton-vllm-plugin/model-cache"));
    if !root.exists() {
        return None;
    }
    const MAP: &[(&str, &str)] = &[
        ("qwen3.8 27b (mxfp4)", "qwen38-mxfp4"),
        ("qwen3.8 27b (3-bit w3a4)", "qwen38-nvfp4"),
        ("gpt-oss 20b", "gpt-oss-20b"),
        ("minicpm5 2b", "minicpm5-2b"),
        ("ornith 1.5 35b", "ornith-1.5-35b"),
        ("qwen3-coder 30b", "qwen3-coder-30b"),
        ("qwen3.8 neo coder max", "qwen3.8-neo-coder-max"),
    ];
    let lower = model.to_lowercase();
    for (disp, dir) in MAP {
        if lower.contains(disp) {
            let cand = root.join(dir);
            if cand.exists() {
                return Some(cand);
            }
        }
    }
    None
}

/// _get_model_config: HF cache snapshot, Paiton cache dir, then HF API.
async fn get_model_config(model: &str) -> Option<Value> {
    if model.is_empty() {
        return None;
    }
    let hf_cache = PathBuf::from(expand("~/.cache/huggingface/hub"))
        .join(format!("models--{}", model.replace('/', "--")));
    if hf_cache.exists() {
        if let Ok(snaps) = std::fs::read_dir(hf_cache.join("snapshots")) {
            for s in snaps.flatten() {
                let cfg = s.path().join("config.json");
                if let Ok(txt) = std::fs::read_to_string(&cfg) {
                    if let Ok(v) = serde_json::from_str(&txt) {
                        return Some(v);
                    }
                }
            }
        }
    }
    if let Some(dir) = paiton_cache_dir(model) {
        if let Ok(txt) = std::fs::read_to_string(dir.join("config.json")) {
            if let Ok(v) = serde_json::from_str(&txt) {
                return Some(v);
            }
        }
    }
    // urllib (timeout 10, UA 'vllm-model-manager'); any failure => None.
    let url = format!("https://huggingface.co/{model}/raw/main/config.json");
    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(10))
        .user_agent("vllm-model-manager")
        .build()
        .ok()?;
    let resp = client.get(&url).send().await.ok()?;
    if !resp.status().is_success() {
        return None;
    }
    resp.json::<Value>().await.ok()
}

/// _model_native_window (llama_cpp shape): GGUF context_length first, HF
/// config fallback, None on any failure.
async fn model_native_window(model: &str, svc: &Value) -> Option<i64> {
    let loader = svc.get("loader").and_then(Value::as_str).unwrap_or("");
    if loader == "lmstudio" || loader == "llama_cpp" || model.ends_with(".gguf") {
        if let Some((_, cfg)) = get_gguf_config(model, svc) {
            if let Some(ctx) = cfg.get("max_position_embeddings").and_then(py_int_val) {
                if ctx != 0 {
                    return Some(ctx);
                }
            }
        }
    }
    let cfg = get_model_config(model).await?;
    let mp = cfg
        .get("max_position_embeddings")
        .or_else(|| cfg.get("text_config").and_then(|t| t.get("max_position_embeddings")))?;
    py_int_val(mp).filter(|v| *v != 0)
}

// ---------------------------------------------------------------------------
// LlamaCppLoader.build_service (unix arms).
// ---------------------------------------------------------------------------

pub(crate) struct Regen {
    pub service: Value,
    pub start_path: String,
    pub stop_path: String,
}

pub(crate) async fn build_llama_cpp(key: &str, model: &str, params: &Map<String, Value>, _svc: &Value) -> Result<Regen, String> {
    let lp = match loader_perf("llama_cpp") {
        Some(lp) => lp,
        None => return Err("Loader not found: llama_cpp".to_string()),
    };

    let gpus: Vec<i64> = match params.get("gpus").and_then(Value::as_array) {
        Some(list) => list.iter().map(|g| py_int_val(g).unwrap_or(0)).collect(),
        None => vec![0],
    };
    let port = match params.get("port") {
        Some(v) if truthy_json(v) => py_int_val(v).ok_or_else(|| py_int_err(v))?,
        _ => 8010,
    };
    // ctx: `max_model_len or context_length or 4096`, then int().
    let ctx_src = [params.get("max_model_len"), params.get("context_length")]
        .into_iter()
        .flatten()
        .find(|v| truthy_json(v));
    let ctx = match ctx_src {
        Some(v) => py_int_val(v).ok_or_else(|| py_int_err(v))?,
        None => 4096i64,
    };
    // ngl: NOT an `or` chain — 0 is a real answer, only None defaults.
    let ngl = match params.get("gpu_layers") {
        None | Some(Value::Null) => -1i64,
        Some(v) => py_int_val(v).ok_or_else(|| py_int_err(v))?,
    };
    let kv = match params.get("kv_cache_type") {
        Some(v) if truthy_json(v) => py_str(v),
        _ => "f16".to_string(),
    };
    let kv = if ["f16", "bf16", "q8_0", "q5_0", "q4_0", "q5_1", "q4_1"].contains(&kv.as_str()) {
        kv
    } else {
        "f16".to_string()
    };

    // int(params.get('native_window') or 0) — TypeError/ValueError => 0.
    let native_win = match params.get("native_window") {
        Some(v) if truthy_json(v) => py_int_val(v).unwrap_or(0),
        _ => 0,
    };
    let rope_flags = if native_win != 0 && ctx > native_win {
        format!(" --rope-scaling yarn --yarn-orig-ctx {native_win}")
    } else {
        String::new()
    };
    let kv_flags = if kv == "f16" {
        String::new()
    } else {
        format!("    --cache-type-k {kv} \\\n    --cache-type-v {kv} \\\n")
    };

    let log_file = expand(&format!("~/logs/llamacpp_{key}.log"));
    let _ = std::fs::create_dir_all(Path::new(&log_file).parent().unwrap_or(Path::new(".")));

    // model may be a path or a bare name (resolved against the GGUF dirs).
    let model_path = if Path::new(model).is_absolute() || Path::new(model).exists() {
        model.to_string()
    } else {
        resolve_gguf_name(model)
    };
    if !Path::new(&model_path).exists() {
        return Err(format!(
            "model not found: {model_path} \u{2014} it is not in the configured GGUF dirs (Settings \u{2192} GGUF directories) and no file by that name exists; re-pick the model on this service card"
        ));
    }
    let model_base = Path::new(&model_path)
        .file_name()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_else(|| model_path.clone());

    let mut extra_flags = String::new();
    if let Some(mm) = sibling_gguf(&model_path, "mmproj") {
        extra_flags.push_str(&format!(" -mm \"{mm}\""));
    }
    if let Some(mtp) = sibling_gguf(&model_path, "mtp") {
        extra_flags.push_str(&format!(" --spec-type draft-mtp -md \"{mtp}\""));
    }

    let model_path_re = model_path.replace('.', "\\.");
    let hip = gpus
        .iter()
        .map(|g| g.to_string())
        .collect::<Vec<_>>()
        .join(",");
    let amd = which_extra("rocm-smi").is_some() || Path::new("/opt/rocm").is_dir();
    let gpu_env = if amd { "HIP_VISIBLE_DEVICES" } else { "CUDA_VISIBLE_DEVICES" };
    let vendor = if amd {
        "amd"
    } else if which_extra("sycl-ls").is_some() || which_extra("xpu-smi").is_some() {
        "intel"
    } else {
        "nvidia"
    };

    let entries = perf_entries(params, lp, vendor);
    let merged = perf_merge(&entries);
    let perf_exports: String = merged.env.iter().map(|(k, v)| format!("export {k}={v}\n")).collect();
    let perf_dk: String = merged.env.iter().map(|(k, v)| format!("    -e {k}={v} \\\n")).collect();
    let perf_flags: String = merged.args.iter().map(|a| format!(" {a}")).collect();

    // process_pattern is port-qualified BEFORE the branch picks a script.
    let process_pattern = format!("llama-server -m {model_path_re}.*--port {port}\\b");

    let bin = which_extra("llama-server");
    let start = if let Some(bin) = &bin {
        // _bin resolves symlinks; _lib = normpath(dirname(_bin)/'..'): the
        // tree around the REAL binary whose lib dir the shim needs
        // (cleared-RPATH builds), plus the generic HIP runtime when present.
        let real = std::fs::canonicalize(bin).unwrap_or_else(|_| bin.clone());
        let lib = py_normpath(
            &real
                .parent()
                .unwrap_or(Path::new("."))
                .join("..")
                .join("lib")
                .to_string_lossy(),
        );
        let hipdir = expand("~/rocm-hip-generic/lib");
        let mut libdirs: Vec<String> = Vec::new();
        if Path::new(&lib).is_dir() {
            libdirs.push(lib);
        }
        if Path::new(&hipdir).join("libamdhip64.so.7").is_file() {
            libdirs.push(hipdir);
        }
        let lib_export = if !libdirs.is_empty() {
            format!(
                "export LD_LIBRARY_PATH=\"{}:${{LD_LIBRARY_PATH:-}}\"\n",
                libdirs.join(":")
            )
        } else {
            String::new()
        };

        // --metrics is probed against the ACTUAL binary's --help (the
        // Throughput Card scrapes /metrics); any probe failure => no flag.
        let mut has_metrics = !merged.args.iter().any(|a| a.contains("--metrics"));
        if has_metrics {
            let mut cmd = Command::new(bin);
            cmd.arg("--help");
            let mut env: Vec<(String, String)> = std::env::vars().collect();
            if !libdirs.is_empty() {
                let ld = libdirs.join(":");
                match env.iter_mut().find(|(k, _)| k == "LD_LIBRARY_PATH") {
                    Some(slot) => slot.1 = format!("{ld}:{}", slot.1),
                    None => env.push(("LD_LIBRARY_PATH".into(), ld)),
                }
            }
            cmd.envs(env);
            match crate::hermes_card::run_bounded(&mut cmd, Duration::from_secs(15), &[]) {
                Some(stdout) => has_metrics = stdout.contains("--metrics"),
                None => has_metrics = false,
            }
        }
        let metrics_flag = if has_metrics { " --metrics" } else { "" };
        format!(
            "#!/usr/bin/env bash\nset -euo pipefail\n{lib_export}{perf_exports}mkdir -p \"$(dirname {log_file})\"\n{gpu_env}={hip} nohup llama-server     -m \"{model_path}\"     --port {port}     --host 0.0.0.0     -c {ctx}     --gpu-layers {ngl}{rope_flags}{extra_flags}{perf_flags}{metrics_flag} {kv_flags}    > {log_file} 2>&1 &\necho \"llama-server {model_base} starting on port {port} (log: {log_file})\"\n"
        )
    } else {
        let image = first_docker_image();
        let docker_gpu = if amd {
            "--device /dev/kfd --device /dev/dri \\\n    --group-add=video --cap-add=SYS_PTRACE --security-opt seccomp=unconfined \\\n    -e HIP_VISIBLE_DEVICES={hip} \\\n".to_string()
        } else {
            format!("--gpus \"device={hip}\" \\\n")
        };
        format!(
            "#!/usr/bin/env bash\nset -euo pipefail\nmkdir -p \"$(dirname {log_file})\"\ndocker rm -f mgr_{key} 2>/dev/null || true\ndocker run -d --name mgr_{key} \\\n    --network=host --ipc=host \\\n    {docker_gpu}    {perf_dk}    -v \"{model_path}\":/models/model.gguf:ro \\\n    {image} llama-server \\\n        -m /models/model.gguf         --port {port}         --host 0.0.0.0         -c {ctx}         --gpu-layers {ngl}{rope_flags}{perf_flags} {kv_flags}    > {log_file} 2>&1\necho \"llama-server {model_base} starting on port {port} (log: {log_file})\"\n"
        )
    };
    let stop = format!(
        "#!/usr/bin/env bash\nset -euo pipefail\npkill -f \"^llama-server -m {model_path_re}\" 2>/dev/null || true\ndocker rm -f mgr_{key} 2>/dev/null || true\necho \"llama-server {key} stopped\"\n"
    );

    let (start_path, stop_path) =
        write_scripts(&start, &stop, key).map_err(|e| format!("{key} script write failed: {e}"))?;

    // default_params for the card (python builds this dict fresh).
    let mut dp = Map::new();
    dp.insert("gpus".into(), params.get("gpus").cloned().unwrap_or(json!([0])));
    dp.insert("port".into(), json!(port));
    dp.insert("context_length".into(), json!(ctx));
    dp.insert("gpu_layers".into(), json!(ngl));
    dp.insert("kv_cache_type".into(), json!(kv));
    dp.insert(
        "perf_preset".into(),
        json!(match params.get("perf_preset") {
            Some(Value::Array(a)) => a.clone(),
            Some(Value::String(s)) if !s.is_empty() && s != "default" => vec![json!(s)],
            Some(v) if truthy_json(v) && !v.is_null() => vec![v.clone()],
            _ => vec![],
        }),
    );

    let mut service = Map::new();
    service.insert("name".into(), json!(format!("{model_base} (llama.cpp)")));
    service.insert("start_script".into(), json!(start_path.clone()));
    service.insert("stop_script".into(), json!(stop_path.clone()));
    service.insert("process_pattern".into(), json!(process_pattern));
    service.insert("log_file".into(), json!(log_file));
    service.insert("loader".into(), json!("llama_cpp"));
    service.insert("generated".into(), json!(true));
    service.insert("default_params".into(), Value::Object(dp));
    Ok(Regen { service: Value::Object(service), start_path, stop_path })
}

/// _resolve: bare name against scan_gguf_dirs (exact name, then startswith).
fn resolve_gguf_name(name: &str) -> String {
    let cfg = platform_cfg();
    let models = crate::model_map::scan_gguf_dirs(&cfg);
    for m in &models {
        let n = m.get("name").and_then(Value::as_str).unwrap_or("");
        if n == name || n.starts_with(name) {
            if let Some(p) = m.get("path").and_then(Value::as_str) {
                return p.to_string();
            }
        }
    }
    name.to_string()
}

/// _sibling_gguf: <kind>-*.gguf sharing >= 2 leading '-' segments of the
/// model stem; the largest file wins.
fn sibling_gguf(model_path: &str, kind: &str) -> Option<String> {
    let dir = Path::new(model_path).parent().unwrap_or(Path::new("."));
    let stem0 = Path::new(model_path).file_name()?.to_string_lossy().into_owned();
    let stem = stem0.strip_suffix(".gguf").unwrap_or(&stem0).to_string();
    let a: Vec<&str> = stem.split('-').collect();
    let Ok(rd) = std::fs::read_dir(dir) else { return None };
    let mut cands: Vec<PathBuf> = rd
        .flatten()
        .map(|e| e.path())
        .filter(|p| {
            p.file_name().and_then(|n| n.to_str()).is_some_and(|n| {
                n.starts_with(&format!("{kind}-")) && n.ends_with(".gguf")
            })
        })
        .collect();
    cands.sort(); // deterministic order (glob walks dir order)
    let mut best: Option<(u64, String)> = None;
    for cand in cands {
        let b0 = cand.file_name().unwrap().to_string_lossy().into_owned();
        let b: Vec<&str> = b0
            .strip_suffix(".gguf")
            .unwrap_or(&b0)
            .split('-')
            .skip(1)
            .collect();
        let common = a.iter().zip(b.iter()).take_while(|(x, y)| x == y).count();
        if common >= 2 {
            if let Ok(md) = std::fs::metadata(&cand) {
                let sz = md.len();
                if best.as_ref().is_none_or(|(bs, _)| sz > *bs) {
                    best = Some((sz, cand.to_string_lossy().into_owned()));
                }
            }
        }
    }
    best.map(|(_, p)| p)
}

/// _first_docker_image: first 'llama' image tag, else the stock one.
fn first_docker_image() -> String {
    let mut cmd = Command::new("docker");
    cmd.args(["images", "--format", "{{.Repository}}:{{.Tag}}"]);
    if let Some(stdout) = crate::hermes_card::run_bounded(&mut cmd, Duration::from_secs(15), &[]) {
        if let Some(line) = stdout.lines().find(|l| l.to_lowercase().contains("llama")) {
            return line.to_string();
        }
    }
    "ggml/llama.cpp:latest".to_string()
}

// ---------------------------------------------------------------------------
// VllmLoader.build_service (unix arms). I.2b.
// ---------------------------------------------------------------------------

/// python str(float) / f-string: shortest round-trip repr, '.0' when integral
/// (str(4.0) == '4.0' while Rust's Display says '4').
fn fmt_py_float(x: f64) -> String {
    let t = format!("{x}");
    if t.contains('.') || t.contains('e') || t.contains("inf") || t.contains("nan") {
        t
    } else {
        format!("{t}.0")
    }
}

/// python round(x, 4) for the magnitudes YaRN factors live in.
fn py_round4(x: f64) -> f64 {
    if !x.is_finite() || x.abs() >= 1e15 {
        return x;
    }
    let scaled = x * 1e4;
    let t = scaled.floor();
    let frac = scaled - t;
    let r = if frac > 0.5 {
        t + 1.0
    } else if frac < 0.5 {
        t
    } else if t % 2.0 == 0.0 {
        t
    } else {
        t + 1.0
    };
    r / 1e4
}

/// _detect_tool_call_parser (the second 'mistral' branch is dead code there
/// too — the first one wins on 'mistral').
fn detect_tool_call_parser(model: &str) -> &'static str {
    let m = model.to_lowercase();
    if m.contains("qwen") {
        "qwen3_coder"
    } else if m.contains("llama") {
        "llama3_json"
    } else if m.contains("mistral") || m.contains("mixtral") {
        "mistral"
    } else if m.contains("gemma") {
        "functiongemma"
    } else if m.contains("phi") {
        "phi4_mini_json"
    } else if m.contains("deepseek") {
        "deepseek_v3"
    } else {
        "openai"
    }
}

/// _detect_max_num_seqs: hybrid (layer_types / mamba_ssm_dtype) config in the
/// HF cache -> 32; any per-file failure is 'continue', not an error.
fn detect_max_num_seqs(model: &str) -> i64 {
    let hub = expand("~/.cache/huggingface/hub");
    let cache = Path::new(&hub).join(format!("models--{}", model.replace('/', "--")));
    let Ok(snaps) = std::fs::read_dir(cache.join("snapshots")) else {
        return 0;
    };
    for snap in snaps.flatten() {
        let cfg = snap.path().join("config.json");
        let Ok(txt) = std::fs::read_to_string(&cfg) else { continue };
        let Ok(v) = serde_json::from_str::<Value>(&txt) else { continue };
        // config.get('text_config', config): key MISSING -> self; key null ->
        // None, and None.get raises AttributeError -> except -> continue.
        let tc: Option<&Value> = match v.get("text_config") {
            Some(t) => Some(t),
            None => Some(&v),
        };
        let Some(tc) = tc.filter(|t| t.is_object()) else { continue };
        if tc.get("layer_types").is_some_and(|l| truthy_json(l)) {
            return 32;
        }
        if tc.get("mamba_ssm_dtype").is_some_and(|l| truthy_json(l)) {
            return 32;
        }
    }
    0
}

/// _docker_images: 'docker images' tags containing 'vllm' (case-insensitive).
fn vllm_docker_images() -> Vec<String> {
    let mut cmd = Command::new("docker");
    cmd.args(["images", "--format", "{{.Repository}}:{{.Tag}}"]);
    match crate::hermes_card::run_bounded(&mut cmd, Duration::from_secs(15), &[]) {
        Some(stdout) => stdout
            .lines()
            .filter(|l| l.to_lowercase().contains("vllm"))
            .map(str::to_string)
            .collect(),
        None => Vec::new(),
    }
}

/// float(x or 0.97) — python float() semantics incl. the ValueError message.
fn py_float_or(v: Option<&Value>, dflt: f64) -> Result<f64, String> {
    let Some(v) = v.filter(|v| truthy_json(v)) else { return Ok(dflt) };
    match v {
        Value::Number(n) => Ok(n.as_f64().unwrap_or(0.0)),
        Value::Bool(b) => Ok(if *b { 1.0 } else { 0.0 }),
        Value::String(s) => s
            .trim()
            .replace('_', "")
            .parse::<f64>()
            .map_err(|_| format!("could not convert string to float: '{s}'")),
        _ => Err(format!("could not convert string to float: '{v}'")),
    }
}

pub(crate) async fn build_vllm(key: &str, model: &str, params: &Map<String, Value>, _svc: &Value) -> Result<Regen, String> {
    let lp = match loader_perf("vllm") {
        Some(lp) => lp,
        None => return Err("Loader not found: vllm".to_string()),
    };

    // python keeps the raw json values (no int coercion): str(g) formats them.
    let gpus: Vec<Value> = match params.get("gpus").and_then(Value::as_array) {
        Some(list) if !list.is_empty() => list.clone(),
        _ => vec![json!(0)],
    };
    let port = match params.get("port") {
        Some(v) if truthy_json(v) => v.clone(),
        _ => json!(8000),
    };
    let port_s = py_str(&port);
    // tp can never exceed the selected cards (vLLM ranks = first tp visible
    // devices); clamp covers a stale saved value after a card switch.
    let tp = {
        let raw = match params.get("tensor_parallel_size") {
            Some(v) if truthy_json(v) => py_int_val(v).ok_or_else(|| py_int_err(v))?,
            _ => 1i64,
        };
        raw.max(1).min(gpus.len() as i64).max(1)
    };
    let gmu = py_float_or(params.get("gpu_memory_utilization"), 0.97)?;
    let mml = match params.get("max_model_len") {
        Some(v) if truthy_json(v) => py_int_val(v).ok_or_else(|| py_int_err(v))?,
        _ => 102400i64,
    };
    let dtype = match params.get("dtype") {
        Some(v) if truthy_json(v) => py_str(v),
        _ => "auto".to_string(),
    };
    let kv_cache = match params.get("kv_cache") {
        Some(v) if truthy_json(v) => py_str(v),
        _ => "auto".to_string(),
    };
    let mut max_num_seqs = match params.get("max_num_seqs") {
        Some(v) if truthy_json(v) => py_int_val(v).ok_or_else(|| py_int_err(v))?,
        _ => 0i64,
    };
    let vendor_req = match params.get("vendor") {
        Some(v) if truthy_json(v) => py_str(v).to_lowercase(),
        _ => "auto".to_string(),
    };
    let vendor = if vendor_req == "nvidia" || vendor_req == "amd" {
        vendor_req
    } else if which_extra("rocm-smi").is_some() || Path::new("/opt/rocm").is_dir() {
        "amd".to_string()
    } else {
        "nvidia".to_string()
    };
    let amd = vendor == "amd";
    let multi_gpu = gpus.len() > 1;

    let entries = perf_entries(params, lp, &vendor);
    let merged = perf_merge(&entries);
    // serve-line and docker flag forms differ (env exports vs -e lines).
    let perf_env: String = merged.env.iter().map(|(k, v)| format!("{k}={v} ")).collect();
    let perf_dk: String = merged.env.iter().map(|(k, v)| format!("    -e {k}={v} \\\n")).collect();
    let perf_args: String = merged.args.iter().map(|a| format!(" \\\n    {a}")).collect();

    let log_file = expand(&format!("~/logs/vllm_{key}.log"));
    let _ = std::fs::create_dir_all(Path::new(&log_file).parent().unwrap_or(Path::new(".")));
    let devices = gpus.iter().map(py_str).collect::<Vec<_>>().join(",");

    let kv_args = if !kv_cache.is_empty() && kv_cache != "auto" {
        format!(" \\\n    --kv-cache-dtype {kv_cache}")
    } else {
        String::new()
    };
    // CPU expert offload: int() with TypeError/ValueError swallowed to 0.
    let offload_gb = match params.get("cpu_offload_gb") {
        Some(v) if truthy_json(v) => py_int_val(v).unwrap_or(0),
        _ => 0i64,
    };
    let offload_args = if offload_gb > 0 {
        format!(" \\\n    --cpu-offload-gb {offload_gb}")
    } else {
        String::new()
    };
    if max_num_seqs == 0 {
        max_num_seqs = detect_max_num_seqs(model);
    }
    let mns_args = if max_num_seqs > 0 {
        format!(" \\\n    --max-num-seqs {max_num_seqs}")
    } else {
        String::new()
    };
    let tool_parser = detect_tool_call_parser(model);
    let tool_args = format!(
        " \\\n    --enable-auto-tool-choice \\\n    --tool-call-parser {tool_parser}"
    );
    // YaRN: the estimator passes the model's native window in at build time.
    let native_win = match params.get("native_window") {
        Some(v) if truthy_json(v) => py_int_val(v).unwrap_or(0),
        _ => 0i64,
    };
    let rope_args = if native_win != 0 && mml > native_win {
        let factor = py_round4(mml as f64 / native_win as f64);
        let yarn = format!(
            "{{\"rope_type\": \"yarn\", \"factor\": {}, \"original_max_position_embeddings\": {}}}",
            fmt_py_float(factor),
            native_win
        );
        format!(" --rope-scaling '{yarn}'")
    } else {
        String::new()
    };

    let serve_flags = format!(
        "--tensor-parallel-size {tp} \\\n    --port {port_s} \\\n    --host 0.0.0.0 \\\n    --gpu-memory-utilization {} \\\n    --max-model-len {mml} \\\n    --dtype {dtype}{kv_args}{offload_args}{mns_args}{tool_args}{rope_args}{perf_args}",
        fmt_py_float(gmu)
    );

    let start = if let Some(_bin) = which_extra("vllm") {
        let env_prefix = if amd { "HIP_VISIBLE_DEVICES" } else { "CUDA_VISIBLE_DEVICES" };
        let amd_multi_env = if amd && multi_gpu { "NCCL_P2P_DISABLE=1 HSA_ENABLE_SDMA=0 " } else { "" };
        // ROCm wheel sysdeps: the venv's _rocm_sdk_*/lib/rocm_sysdeps/lib on
        // the loader path (vLLM's env_override preloads libtorch_cpu.so
        // before torch sets its own search path). No-op elsewhere.
        let sysdeps = "for d in \"$(dirname \"$(readlink -f \"$(command -v vllm)\")\")\"/../lib/python*/site-packages/_rocm_sdk_*/lib/rocm_sysdeps/lib; do [ -d \"$d\" ] && export LD_LIBRARY_PATH=\"$d${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}\"; done\n";
        format!(
            "#!/usr/bin/env bash\nset -euo pipefail\nmkdir -p \"$(dirname {log_file})\"\n{sysdeps}{amd_multi_env}{perf_env}{env_prefix}={devices} nohup vllm serve \"{model}\" \\\n    {serve_flags} \\\n    > {log_file} 2>&1 &\necho \"vllm {model} starting on port {port_s} (log: {log_file})\"\n"
        )
    } else {
        let image = match params.get("image") {
            Some(v) if truthy_json(v) => py_str(v),
            _ => String::new(),
        };
        let image = if image.is_empty() {
            let images = vllm_docker_images();
            match images.first() {
                Some(i) => i.clone(),
                None => if amd { "rocm/vllm:latest" } else { "vllm/vllm-openai:latest" }.to_string(),
            }
        } else {
            image
        };
        // Local model paths: mount the checkpoint dir at the same path.
        let model_abs = expand(model);
        let model_mount = if Path::new(&model_abs).is_dir() {
            format!("    -v {model_abs}:{model_abs} \\\n")
        } else {
            String::new()
        };
        let (gpu_flags, mut env_lines) = if amd {
            (
                "--device /dev/kfd --device /dev/dri \\\n    --group-add=video --cap-add=SYS_PTRACE --security-opt seccomp=unconfined \\\n".to_string(),
                format!("    -e HIP_VISIBLE_DEVICES={devices} \\\n"),
            )
        } else {
            (format!("--gpus \"device={devices}\" \\\n    "), String::new())
        };
        if amd && multi_gpu {
            env_lines.push_str("    -e NCCL_P2P_DISABLE=1 \\\n    -e HSA_ENABLE_SDMA=0 \\\n    -e VLLM_ROCM_USE_AITER=1 \\\n");
        }
        format!(
            "#!/usr/bin/env bash\nset -euo pipefail\nmkdir -p \"$(dirname {log_file})\"\ndocker rm -f mgr_{key} 2>/dev/null || true\ndocker run -d --name mgr_{key} \\\n    --network=host --ipc=host \\\n    {gpu_flags}    {env_lines}    {perf_dk}    -e VLLM_NO_USAGE_STATS=1 \\\n    -v {hf}/:/root/.cache/huggingface \\\n{model_mount}    {image} vllm serve \"{model}\" \\\n        {serve_flags} \\\n    > {log_file} 2>&1\npkill -f \"docker logs -f mgr_{key}\" 2>/dev/null || true\nnohup docker logs -f mgr_{key} >> {log_file} 2>&1 &\necho \"vllm {model} starting on port {port_s} (log: {log_file})\"\n",
            hf = expand("~/.cache/huggingface")
        )
    };
    let stop = format!(
        "#!/usr/bin/env bash\nset -euo pipefail\npkill -f \"^vllm serve.*{}\" 2>/dev/null || true\ndocker stop --time 60 mgr_{key} 2>/dev/null || true\ndocker rm -f mgr_{key} 2>/dev/null || true\npkill -f \"docker logs -f mgr_{key}\" 2>/dev/null || true\necho \"vllm {key} stopped\"\n",
        model.replace('/', "\\\\/")
    );
    let (start_path, stop_path) =
        write_scripts(&start, &stop, key).map_err(|e| format!("{} [errno={}]", e, e.raw_os_error().unwrap_or(0)))?;

    let mut dp = Map::new();
    dp.insert("gpus".into(), json!(gpus));
    dp.insert("port".into(), port.clone());
    dp.insert("tensor_parallel_size".into(), json!(tp));
    dp.insert("gpu_memory_utilization".into(), json!(gmu));
    dp.insert("max_model_len".into(), json!(mml));
    dp.insert("dtype".into(), json!(dtype));
    dp.insert("kv_cache".into(), json!(kv_cache));
    dp.insert("vendor".into(), json!(vendor));
    if max_num_seqs > 0 {
        dp.insert("max_num_seqs".into(), json!(max_num_seqs));
    }
    dp.insert(
        "perf_preset".into(),
        json!(match params.get("perf_preset") {
            Some(Value::Array(a)) => a.clone(),
            Some(Value::String(s)) if !s.is_empty() && s != "default" => vec![json!(s)],
            Some(v) if truthy_json(v) && !v.is_null() => vec![v.clone()],
            _ => vec![],
        }),
    );
    let mut service = Map::new();
    service.insert("name".into(), json!(format!("{model} (vLLM)")));
    service.insert("start_script".into(), json!(start_path));
    service.insert("stop_script".into(), json!(stop_path));
    service.insert("process_pattern".into(), json!(format!("vllm serve.*{model}")));
    service.insert("log_file".into(), json!(log_file));
    service.insert("loader".into(), json!("vllm"));
    service.insert("generated".into(), json!(true));
    service.insert("default_params".into(), Value::Object(dp));
    Ok(Regen { service: Value::Object(service), start_path, stop_path })
}

/// python '%g' format (general, precision 6) — paiton's --gpu-memory-utilization.
fn fmt_g(x: f64) -> String {
    if x == 0.0 {
        return "0".to_string();
    }
    if !x.is_finite() {
        return fmt_py_float(x);
    }
    // {:e} gives the exact fast exponent; python picks fixed vs sci on its floor.
    let sci = format!("{x:e}");
    let (_, exp) = sci.split_once('e').unwrap();
    let e: i32 = exp.parse().unwrap();
    if (-4..6).contains(&e) {
        let digits = (6 - 1 - e).max(0) as usize;
        let mut out = format!("{:.*}", digits, x);
        if out.contains('.') {
            while out.ends_with('0') {
                out.pop();
            }
            if out.ends_with('.') {
                out.pop();
            }
        }
        out
    } else {
        let m = format!("{x:.5e}");
        let (mant, exp) = m.split_once('e').unwrap();
        let mut mant = mant.to_string();
        while mant.ends_with('0') {
            mant.pop();
        }
        if mant.ends_with('.') {
            mant.pop();
        }
        let exp_i: i32 = exp.parse().unwrap();
        format!("{mant}e{exp_i:+03}")
    }
}

/// float(...) inside paiton's try/except (TypeError|ValueError) => None.
fn py_float_loose(v: Option<&Value>) -> Option<f64> {
    match v {
        Some(Value::Number(n)) => n.as_f64(),
        Some(Value::Bool(b)) => Some(if *b { 1.0 } else { 0.0 }),
        Some(Value::String(s)) => s.trim().replace('_', "").parse::<f64>().ok(),
        _ => None,
    }
}

/// paiton._repo(): platform.json 'paiton_repo' (default ~/paiton-vllm-plugin).
fn paiton_repo() -> String {
    let cfg_dir = crate::config_read::paths().config_dir.clone();
    let mut repo = "~/paiton-vllm-plugin".to_string();
    if let Some(dir) = cfg_dir {
        if let Some(text) = std::fs::read_to_string(dir.join("platform.json")).ok() {
            if let Ok(v) = serde_json::from_str::<Value>(&text) {
                if let Some(r) = v.get("paiton_repo").and_then(Value::as_str) {
                    repo = r.to_string();
                }
            }
        }
    }
    expand(&repo)
}

/// PaitonLoader.build_service (I.2c). Paiton bakes a launcher invocation
/// against the generated catalog; the launcher is AMD-only so the perf
/// vendor is fixed 'amd'. Paiton's perf_entries override gates arms with a
/// non-empty models list on params['model'] — the regen caller never passes
/// it, so those arms are always dropped (faithful, not a bug fix).
pub(crate) async fn build_paiton(
    key: &str,
    model: &str,
    params: &Map<String, Value>,
    _svc: &Value,
) -> Result<Regen, String> {
    let lp = match loader_perf("paiton") {
        Some(lp) => lp,
        None => return Err("Loader not found: paiton".to_string()),
    };
    let cfg = match crate::paiton_catalog_gen::paiton_model(model) {
        Some(c) => c,
        None => {
            // ValueError(f'Unknown Paiton model: {model!r}') -> the regen
            // 500 envelope; repr quoting for the plain names in the wild.
            return Err(format!("Unknown Paiton model: '{model}'"));
        }
    };
    let port = match params.get("port") {
        Some(v) if truthy_json(v) => py_int_val(v).ok_or_else(|| py_int_err(v))?,
        _ => 8000i64,
    };
    let gpus: Vec<Value> = match params.get("gpus") {
        Some(Value::Array(a)) if !a.is_empty() => a.clone(),
        _ => vec![json!(0)],
    };
    let gpu0 = py_int_val(&gpus[0]).ok_or_else(|| py_int_err(&gpus[0]))?;
    let repo = paiton_repo();
    let launcher = match cfg.worktree {
        Some(wt) => format!("{repo}/{wt}/models/{}/{}", cfg.dir, cfg.launcher),
        None => format!("{repo}/models/{}/{}", cfg.dir, cfg.launcher),
    };
    let log_file = expand(&format!("~/logs/paiton_{key}.log"));
    if let Some(parent) = std::path::Path::new(&log_file).parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    let mut container = match cfg.fixed_container {
        Some(c) if !c.is_empty() => c.to_string(),
        _ => key.to_string(),
    };
    let kv_cache = match params.get("kv_cache") {
        Some(v) if truthy_json(v) => py_str(v),
        _ => "fp8".to_string(),
    };
    let gmu = py_float_loose(params.get("gpu_memory_utilization"))
        .filter(|x| *x > 0.0 && *x < 1.0);
    let mml = params
        .get("max_model_len")
        .filter(|v| truthy_json(v))
        .and_then(py_int_val)
        .filter(|x| *x > 0);

    let model_param = params.get("model").and_then(Value::as_str);
    let entries: Vec<&'static PerfPreset> = perf_entries(params, lp, "amd")
        .into_iter()
        .filter(|e| {
            e.models.is_empty()
                || model_param.map(|m| e.models.contains(&m)).unwrap_or(false)
        })
        .collect();
    let merged = perf_merge(&entries);
    let perf_extra_flags = format!(" {}", merged.args.join(" "));
    let perf_exports: String =
        merged.env.iter().map(|(k, v)| format!("export {k}=\"{v}\"\n")).collect();
    let perf_env_extra: String =
        merged.env.iter().map(|(k, v)| format!(" {k}={v}")).collect();

    let start: String = match cfg.ptype {
        "q4" => {
            container = format!("paiton-qwen4-35b-{port}");
            let cache_dir = expand(cfg.home_cache.unwrap_or("~/paiton-models/qwen4-35b"));
            let mut q4_extra =
                format!(" --weights {}", cfg.weights_variant.unwrap_or("3bit"));
            if let (Some(m), Some(cm)) = (mml, cfg.context_max) {
                if cm != 0 && m <= cm {
                    q4_extra += &format!(" --max-model-len {m}");
                }
            }
            if params.get("thinking") == Some(&json!(false)) {
                q4_extra += " --thinking off";
            }
            q4_extra += &perf_extra_flags;
            format!(
                "#!/usr/bin/env bash\nset -euo pipefail\nROOT=\"{repo}\"\n{perf_exports}LOG=\"{log_file}\"\nmkdir -p \"$(dirname \"$LOG\")\" '{cache_dir}'\ndocker rm -f {container} 2>/dev/null || true\nnohup bash \"{launcher}\" --gpu {gpu0} --cache '{cache_dir}' --port {port}{q4_extra} >> \"$LOG\" 2>&1 &\necho \"paiton {model} starting on port {port} (log: $LOG)\"\n"
            )
        }
        "flags" => {
            let weights_lines: String = cfg
                .weights
                .iter()
                .map(|(var, path)| format!("export {var}=\"$ROOT/{path}\"\n"))
                .collect();
            let mut extra = String::new();
            if !kv_cache.is_empty() && kv_cache != "auto" {
                extra += &format!(" --kv-cache {kv_cache}");
            }
            extra += &format!(" {}", cfg.extra_flags.unwrap_or("").trim());
            extra = format!(" --devices {gpu0}") + &extra;
            if let Some(g) = gmu {
                extra += &format!(" --gpu-memory-utilization {}", fmt_g(g));
            }
            if let (Some(m), Some(cm)) = (mml, cfg.context_max) {
                if cm != 0 && m <= cm {
                    extra += &format!(" --context {m}");
                }
            }
            extra += &perf_extra_flags;
            format!(
                "#!/usr/bin/env bash\nset -euo pipefail\nROOT=\"{repo}\"\n{weights_lines}{perf_exports}LOG=\"{log_file}\"\nmkdir -p \"$(dirname \"$LOG\")\"\ndocker rm -f {container} 2>/dev/null || true\nbash \"{launcher}\" --name {container} --port {port} --detach --compile-cache{extra}\npkill -f \"docker logs -f {container}\" 2>/dev/null || true\nnohup docker logs -f {container} >> \"$LOG\" 2>&1 &\necho \"paiton {model} starting on port {port} (log: $LOG)\"\n"
            )
        }
        "env" => {
            // cfg['port_var']: the catalog's env entries all carry it (the
            // generator kept it Some for every env row); name_var None/''.
            let port_var = cfg.port_var.unwrap_or("");
            let mut env_prefix = format!("{port_var}={port}");
            if let Some(nv) = cfg.name_var.filter(|v| !v.is_empty()) {
                env_prefix += &format!(" {nv}={container}");
            }
            for (var, val) in cfg.env {
                env_prefix += &format!(" {var}={val}");
            }
            env_prefix += &perf_env_extra;
            format!(
                "#!/usr/bin/env bash\nset -euo pipefail\nROOT=\"{repo}\"\nLOG=\"{log_file}\"\nmkdir -p \"$(dirname \"$LOG\")\"\ndocker rm -f {container} 2>/dev/null || true\n{env_prefix} nohup bash \"{launcher}\" >> \"$LOG\" 2>&1 &\necho \"paiton {model} starting on port {port} (log: $LOG)\"\n"
            )
        }
        other => {
            return Err(format!("unknown Paiton launcher type: {other}"));
        }
    };

    let stop = format!(
        "#!/usr/bin/env bash\nset -euo pipefail\ndocker stop --time 60 {container} 2>/dev/null || true\ndocker rm -f {container} 2>/dev/null || true\npkill -f \"docker logs -f {container}\" 2>/dev/null || true\necho \"paiton {model} stopped\"\n"
    );

    let (start_path, stop_path) =
        write_scripts(&start, &stop, key).map_err(|e| format!("{key} script write failed: {e}"))?;

    let mut dp = Map::new();
    dp.insert("gpus".into(), Value::Array(gpus));
    dp.insert("port".into(), json!(port));
    dp.insert("kv_cache".into(), json!(kv_cache));
    // The card keeps %VRAM / context across the start-regen.
    if let Some(g) = gmu {
        dp.insert("gpu_memory_utilization".into(), json!(g));
    }
    if let Some(m) = mml {
        dp.insert("max_model_len".into(), json!(m));
    }

    let mut service = Map::new();
    service.insert("name".into(), json!(format!("{model} (Paiton)")));
    service.insert("start_script".into(), json!(start_path.clone()));
    service.insert("stop_script".into(), json!(stop_path.clone()));
    service.insert("process_pattern".into(), json!(container.clone()));
    service.insert("container_name".into(), json!(container));
    service.insert("log_file".into(), json!(log_file));
    service.insert("loader".into(), json!("paiton"));
    service.insert("generated".into(), json!(true));
    service.insert("default_params".into(), Value::Object(dp));
    Ok(Regen { service: Value::Object(service), start_path, stop_path })
}

pub(crate) async fn native_window_param(model: &str, svc: &Value) -> Value {
    match model_native_window(model, svc).await {
        Some(n) => json!(n),
        None => Value::Null,
    }
}

#[cfg(test)]
mod probe_tests {
    use super::*;
    #[test]
    fn parse_fixture_gguf() {
        let dir = std::env::temp_dir().join("gguf_probe_dir");
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("fixture-model.Q4_K_M.gguf");
        let mut b: Vec<u8> = b"GGUF".to_vec();
        b.extend_from_slice(&3u32.to_le_bytes());
        b.extend_from_slice(&0u64.to_le_bytes());
        b.extend_from_slice(&7u64.to_le_bytes());
        let mut kv = |k: &str, ty: u32, payload: Vec<u8>| {
            b.extend_from_slice(&(k.len() as u64).to_le_bytes());
            b.extend_from_slice(k.as_bytes());
            b.extend_from_slice(&ty.to_le_bytes());
            b.extend_from_slice(&payload);
        };
        let s = |v: &str| { let mut x = (v.len() as u64).to_le_bytes().to_vec(); x.extend_from_slice(v.as_bytes()); x };
        kv("general.architecture", 8, s("qwen25"));
        kv("qwen25.context_length", 4, 262144u32.to_le_bytes().to_vec());
        kv("qwen25.block_count", 4, 64u32.to_le_bytes().to_vec());
        kv("qwen25.embedding_length", 4, 5120u32.to_le_bytes().to_vec());
        kv("qwen25.attention.head_count", 4, 28u32.to_le_bytes().to_vec());
        kv("qwen25.attention.head_count_kv", 4, 4u32.to_le_bytes().to_vec());
        kv("qwen25.attention.key_length", 4, 256u32.to_le_bytes().to_vec());
        let cfgres = parse_gguf_header(&path);
        std::fs::write(&path, &b).unwrap();
        let got = parse_gguf_header(&path);
        println!("first={:?} got={:?}", cfgres, got);
        assert!(got.is_some());
    }
}
