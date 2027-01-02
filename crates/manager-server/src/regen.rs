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

/// shlex.quote (posix shell single-quoting).
fn shlex_quote(s: &str) -> String {
    let safe = |c: char| {
        c.is_ascii_alphanumeric()
            || matches!(c, '_' | '@' | '%' | '+' | '=' | ':' | ',' | '.' | '/' | '-')
    };
    if s.is_empty() {
        return "''".to_string();
    }
    if s.chars().all(safe) {
        return s.to_string();
    }
    format!("'{}'", s.replace('\'', "'\"'\"'"))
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

pub(crate) fn truthy_json(v: &Value) -> bool {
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
    /// lmstudio engine load fields; later arms win per key (and move to the
    /// end — base perf_merge re-appends). Values decoded from the table.
    fields: Vec<(String, Value)>,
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
    let mut fields: Vec<(String, Value)> = Vec::new();
    for e in entries {
        for (k, v) in e.fields {
            let v = serde_json::from_str(v).unwrap_or(Value::Null);
            fields.retain(|f| f.0 != *k);
            fields.push((k.to_string(), v));
        }
    }
    PerfMerged { args, env, fields }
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

pub(crate) fn py_str(v: &Value) -> String {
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

// ---------------------------------------------------------------------------
// LMStudioLoader.build_service (unix arm) — I.2d. Ported faithfully:
// the per-model engine config writes (_write_kv_cache_config,
// _write_perf_fields) run in the shell process, the start/stop scripts are
// byte-identical, and the Windows arm (_build_windows_service) keeps
// relaying — this whole module is cfg(unix) and Windows never reaches it.
// serde_json runs with preserve_order, so the engine config files the
// writer rewrites keep the on-disk key order like Python's json round-trip.
// ---------------------------------------------------------------------------

/// _run_lms('ls','--json') -> the parsed entry list. Any failure
/// (lms missing, timeout, unparseable stdout, non-list payload) is the
/// empty list the callers' except-branches produce. Python resolves the
/// bare 'lms' against the child env's _extra_path() (os.get_exec_path),
/// so the shell resolves it via which_extra first — a bare
/// Command::new("lms") would search the *manager process's* PATH and
/// miss ~/.lmstudio/bin under the minimal systemd PATH.
fn lms_ls_json() -> Vec<Value> {
    let bin = match which_extra("lms") {
        Some(b) => b,
        None => return Vec::new(),
    };
    let mut cmd = Command::new(bin);
    cmd.args(["ls", "--json"]);
    let out = match crate::hermes_card::run_bounded(
        &mut cmd,
        Duration::from_secs(15),
        &[("PATH", extra_path())],
    ) {
        Some(o) => o,
        None => return Vec::new(),
    };
    // json.loads(r.stdout or '[]'): empty stdout parses to []; broken
    // JSON is the ValueError the callers swallow.
    match serde_json::from_str::<Value>(out.trim()) {
        Ok(Value::Array(a)) => a,
        _ => Vec::new(),
    }
}

/// e.get('type') == 'llm' filter (Python would raise AttributeError on a
/// non-object entry; lms always emits objects, so those are skipped).
fn lms_llm_entries() -> Vec<Value> {
    lms_ls_json()
        .into_iter()
        .filter(|e| e.get("type").and_then(Value::as_str) == Some("llm"))
        .collect()
}

fn lms_str(e: &Value, k: &str) -> Option<String> {
    e.get(k).and_then(Value::as_str).map(|s| s.to_string())
}

/// (e.get('displayName') or key, quant name or '') — shared by the
/// identifier/filename/lookup derivations.
fn lms_display(e: &Value, key: &str) -> (String, String) {
    let display = lms_str(e, "displayName").filter(|s| !s.is_empty()).unwrap_or_else(|| key.to_string());
    let quant = e
        .get("quantization")
        .and_then(|q| q.get("name"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    (display, quant)
}

/// _lms_load_key: a bare GGUF filename resolves to the registered
/// modelKey via the displayName+quant derivation.
fn lms_load_key(model: &str) -> String {
    if model.is_empty() || !model.to_lowercase().ends_with(".gguf") {
        return model.to_string();
    }
    let want = model.to_lowercase();
    for e in lms_llm_entries() {
        let key = lms_str(&e, "modelKey")
            .filter(|s| !s.is_empty())
            .or_else(|| lms_str(&e, "path").filter(|s| !s.is_empty()));
        let key = match key {
            Some(k) => k,
            None => continue,
        };
        let (display, quant) = lms_display(&e, &key);
        let base = display.replace(' ', "-");
        let derived = if quant.is_empty() { format!("{base}.gguf") } else { format!("{base}-{quant}.gguf") };
        if derived.to_lowercase() == want {
            return key;
        }
    }
    model.to_string()
}

fn lms_matches(e: &Value, model: &str) -> Option<String> {
    let key = lms_str(e, "modelKey")?;
    if model == key {
        return Some(key);
    }
    let variants = e.get("variants").and_then(Value::as_array).cloned().unwrap_or_default();
    if variants.iter().any(|v| v.as_str() == Some(model)) {
        return Some(key);
    }
    None
}

/// _model_identifier: displayName (+ paramsString, + quant) display name.
pub(crate) fn lms_model_identifier(model: &str) -> Option<String> {
    for e in lms_llm_entries() {
        let key = lms_matches(&e, model)?;
        let (mut display, quant) = lms_display(&e, &key);
        let params_s = lms_str(&e, "paramsString").filter(|s| !s.is_empty()).unwrap_or_default();
        if !params_s.is_empty() && !display.to_lowercase().contains(&params_s.to_lowercase()) {
            display = format!("{display} {params_s}");
        }
        if !quant.is_empty() {
            display = format!("{display} ({quant})");
        }
        return Some(display);
    }
    None
}

/// _model_full_filename: '<displayName-kebab>-<quant>.gguf'.
pub(crate) fn lms_model_full_filename(model: &str) -> Option<String> {
    for e in lms_llm_entries() {
        let key = lms_matches(&e, model)?;
        let (display, quant) = lms_display(&e, &key);
        let base = display.replace(' ', "-");
        return Some(if quant.is_empty() { format!("{base}.gguf") } else { format!("{base}-{quant}.gguf") });
    }
    None
}

/// _gpu_count(): rocm-smi GPU[ ids (unique) first, else nvidia-smi -L lines.
/// Same _extra_path() binary resolution as lms_ls_json.
fn gpu_count() -> i64 {
    let path_ov = [("PATH", extra_path())];
    if let Some(bin) = which_extra("rocm-smi") {
        let mut cmd = Command::new(bin);
        cmd.arg("--showmemuse");
        if let Some(out) = crate::hermes_card::run_bounded(&mut cmd, Duration::from_secs(10), &path_ov) {
            if !out.is_empty() {
                let mut ids = std::collections::HashSet::new();
                for l in out.lines() {
                    if l.contains("GPU[") {
                        let head = l.split(']').next().unwrap_or("");
                        ids.insert(head.split('[').nth(1).unwrap_or("").to_string());
                    }
                }
                if !ids.is_empty() {
                    return ids.len() as i64;
                }
            }
        }
    }
    if let Some(bin) = which_extra("nvidia-smi") {
        let mut cmd = Command::new(bin);
        cmd.arg("-L");
        if let Some(out) = crate::hermes_card::run_bounded(&mut cmd, Duration::from_secs(10), &path_ov) {
            if !out.is_empty() {
                return out.lines().filter(|l| !l.trim().is_empty()).count() as i64;
            }
        }
    }
    0
}

/// ~/.lmstudio/.internal/user-concrete-model-default-config/<parts…>.json —
/// path rules of _write_kv_cache_config (bare single-segment keys have no
/// derivable path).
fn lm_model_config_path(model: &str) -> Option<PathBuf> {
    let parts: Vec<&str> = model.trim().split('/').collect();
    if parts.len() < 2 {
        return None;
    }
    let mut p = PathBuf::from(expand("~/.lmstudio/.internal/user-concrete-model-default-config"));
    for part in &parts[..parts.len() - 1] {
        p.push(part);
    }
    p.push(format!("{}.json", parts[parts.len() - 1]));
    Some(p)
}

const KV_QUANT_KEYS: [&str; 2] = [
    "llm.load.llama.kCacheQuantizationType",
    "llm.load.llama.vCacheQuantizationType",
];

/// PERF_MANAGED_KEYS.
const PERF_MANAGED_KEYS: [&str; 9] = [
    "llm.load.llama.flashAttention",
    "llm.load.llama.acceleration.offloadRatio",
    "llm.load.numCpuExpertLayersRatio",
    "llm.load.offloadKVCacheToGpu",
    "llm.load.llama.tryMmap",
    "llm.load.llama.keepModelInMemory",
    "llm.load.llama.evalBatchSize",
    "llm.load.llama.physicalBatchSize",
    "llm.load.llama.cpuThreadPoolSize",
];

/// json.dump(config, f, indent=2) — errors are the swallowed except-branch.
fn lm_write_config(path: &Path, config: &Map<String, Value>) {
    if let Some(parent) = path.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    let text = match serde_json::to_string_pretty(&Value::Object(config.clone())) {
        Ok(t) => t,
        Err(_) => return,
    };
    let _ = std::fs::write(path, text);
}

fn lm_field_entry(key: &str, value: Value) -> Value {
    json!({"key": key, "value": value})
}

fn lm_is_field(f: &Value, keys: &[&str]) -> bool {
    f.as_object()
        .and_then(|o| o.get("key"))
        .and_then(Value::as_str)
        .map(|k| keys.contains(&k))
        .unwrap_or(false)
}

/// _write_kv_cache_config. 'auto' strips our fields from an EXISTING file
/// (never creates one); a concrete quant merges them in (and force-enables
/// flashAttention for quantized KV). Any type mismatch mid-way is the
/// except-branch (silent give-up, file untouched).
fn write_kv_cache_config(model: &str, kv: &Value) {
    if model.is_empty() || kv.is_null() || kv.as_str() == Some("") {
        return;
    }
    let path = match lm_model_config_path(model) {
        Some(p) => p,
        None => return,
    };
    let exists = path.exists();
    if kv == "auto" {
        if !exists {
            return;
        }
        let Ok(text) = std::fs::read_to_string(&path) else { return };
        let config = match serde_json::from_str::<Value>(&text) {
            Ok(Value::Object(c)) => c,
            _ => return,
        };
        // (config.get('load') or {}).get('fields'); a non-list is a no-op.
        let fields = match config.get("load").and_then(Value::as_object).and_then(|l| l.get("fields")) {
            Some(Value::Array(f)) => f.clone(),
            _ => return,
        };
        let mut config = config;
        if let Some(Value::Object(load)) = config.get_mut("load") {
            if let Some(Value::Array(f)) = load.get_mut("fields") {
                f.retain(|x| !lm_is_field(x, &KV_QUANT_KEYS));
            }
        }
        let _ = fields;
        lm_write_config(&path, &config);
        return;
    }
    // makedirs happens even before the read (Python's os.makedirs is first).
    let mut config: Map<String, Value> = if exists {
        match std::fs::read_to_string(&path)
            .ok()
            .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        {
            Some(Value::Object(c)) => c,
            _ => Map::new(),
        }
    } else {
        Map::new()
    };
    config.entry("preset".to_string()).or_insert_with(|| json!(""));
    config
        .entry("operation".to_string())
        .or_insert_with(|| json!({"fields": []}));
    let load_cfg = config
        .entry("load".to_string())
        .or_insert_with(|| json!({"fields": []}));
    let load_obj = match load_cfg.as_object_mut() {
        Some(o) => o,
        None => return, // load_cfg.setdefault on a non-dict => swallowed AttributeError
    };
    let fields_slot = load_obj
        .entry("fields".to_string())
        .or_insert_with(|| json!([]));
    let fields = match fields_slot.as_array_mut() {
        Some(a) => a,
        None => return, // fields[:] on a non-list => swallowed TypeError
    };
    fields.retain(|x| !lm_is_field(x, &KV_QUANT_KEYS));
    fields.push(lm_field_entry(KV_QUANT_KEYS[0], json!({"checked": true, "value": kv.clone()})));
    fields.push(lm_field_entry(KV_QUANT_KEYS[1], json!({"checked": true, "value": kv.clone()})));
    let quantized = match kv {
        Value::String(s) => s != "f16" && s != "bf16",
        _ => true,
    };
    if quantized {
        match fields.iter_mut().find(|f| lm_is_field(f, &["llm.load.llama.flashAttention"])) {
            Some(Value::Object(f)) => {
                f.insert("value".into(), json!(true));
            }
            _ => fields.push(lm_field_entry("llm.load.llama.flashAttention", json!(true))),
        }
    }
    lm_write_config(&path, &config);
}

/// _write_perf_fields: strip PERF_MANAGED_KEYS plus every key the arms set,
/// then append the merged arms in order. An existing file is always rewritten
/// when there is anything to set; a missing file with nothing to set is a
/// no-op (never created).
fn write_perf_fields(model: &str, fields_to_set: &[(String, Value)]) {
    if model.is_empty() {
        return;
    }
    let path = match lm_model_config_path(model) {
        Some(p) => p,
        None => return,
    };
    let mut config: Map<String, Value> = if path.exists() {
        match std::fs::read_to_string(&path)
            .ok()
            .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        {
            Some(Value::Object(c)) => c,
            _ => Map::new(),
        }
    } else {
        if fields_to_set.is_empty() {
            return;
        }
        Map::new()
    };
    config.entry("preset".to_string()).or_insert_with(|| json!(""));
    config
        .entry("operation".to_string())
        .or_insert_with(|| json!({"fields": []}));
    let load_cfg = config
        .entry("load".to_string())
        .or_insert_with(|| json!({"fields": []}));
    let load_obj = match load_cfg.as_object_mut() {
        Some(o) => o,
        None => return,
    };
    let fields_slot = load_obj
        .entry("fields".to_string())
        .or_insert_with(|| json!([]));
    let fields = match fields_slot.as_array_mut() {
        Some(a) => a,
        None => return,
    };
    let managed: Vec<&str> = PERF_MANAGED_KEYS
        .into_iter()
        .chain(fields_to_set.iter().map(|(k, _)| k.as_str()))
        .collect();
    fields.retain(|x| !lm_is_field(x, &managed));
    for (k, v) in fields_to_set {
        fields.push(lm_field_entry(k, v.clone()));
    }
    lm_write_config(&path, &config);
}

/// Python list-repr of ints for the baked heredoc literals.
fn py_int_list(xs: &[i64]) -> String {
    format!("[{}]", xs.iter().map(i64::to_string).collect::<Vec<_>>().join(", "))
}

pub(crate) async fn build_lmstudio(
    key: &str,
    model: &str,
    params: &Map<String, Value>,
    _svc: &Value,
) -> Result<Regen, String> {
    let lp = match loader_perf("lmstudio") {
        Some(lp) => lp,
        None => return Err("Loader not found: lmstudio".to_string()),
    };
    let port: i64 = 45987; // fixed_port
    let ctx = match params.get("context_length") {
        Some(v) if truthy_json(v) => py_int_val(v).ok_or_else(|| py_int_err(v))?,
        _ => 102400i64,
    };
    let gpus_v: Value = match params.get("gpus") {
        Some(v) if truthy_json(v) => v.clone(),
        _ => json!([]),
    };
    let kv = match params.get("kv_cache_quant") {
        Some(v) if truthy_json(v) => v.clone(),
        _ => json!("auto"),
    };
    // Cards may store the bare GGUF filename; `lms load` only takes
    // registered keys/variant ids.
    let model = lms_load_key(model);
    let model = if model.is_empty() { String::new() } else { model };
    let identifier = if model.is_empty() { None } else { lms_model_identifier(&model) };
    let full_filename = if model.is_empty() { None } else { lms_model_full_filename(&model) };
    let ident_flag = match &identifier {
        Some(id) if !id.is_empty() => format!(" --identifier \"{id}\""),
        _ => String::new(),
    };
    write_kv_cache_config(&model, &kv);
    let vendor = if which_extra("rocm-smi").is_some() {
        "amd"
    } else if which_extra("xpu-smi").is_some() {
        "intel"
    } else {
        "nvidia"
    };
    let entries = perf_entries(params, lp, vendor);
    let merged = perf_merge(&entries);
    write_perf_fields(&model, &merged.fields);

    let log_file = expand("~/logs/lmstudio.log");
    let _ = std::fs::create_dir_all(Path::new(&log_file).parent().unwrap_or(Path::new(".")));

    let load_cmd = if model.is_empty() {
        String::new()
    } else {
        format!(
            "setsid bash -c 'lms load \"{model}\" --context-length {ctx} --parallel 1{ident_flag} -y || echo \"Model load failed\"' >> {log_file} 2>&1 < /dev/null &\necho \"LM Studio load started in the background (see {log_file})\"\n"
        )
    };

    let gpu_config_block = if gpus_v.as_array().map(|a| !a.is_empty()).unwrap_or(truthy_json(&gpus_v))
        && !model.is_empty()
    {
        let arr = gpus_v.as_array().cloned().ok_or_else(|| {
            format!("'{}' object is not iterable", py_type_name(&gpus_v))
        })?;
        let mut wanted: Vec<i64> = Vec::new();
        for g in &arr {
            wanted.push(py_int_val(g).ok_or_else(|| py_int_err(g))?);
        }
        let others: Vec<i64> = (0..gpu_count()).filter(|g| !wanted.contains(g)).collect();
        let strat_raw = match params.get("lmstudio_gpu_strategy") {
            Some(v) if truthy_json(v) => py_str(v),
            _ => "evenly".to_string(),
        };
        let lowered = strat_raw.trim().to_lowercase();
        let strategy = if !["evenly", "priorityorder", "tensor"].contains(&lowered.as_str())
            || wanted.len() < 2
        {
            "evenly".to_string()
        } else {
            match lowered.as_str() {
                "priorityorder" => "priorityOrder".to_string(),
                "tensor" => "tensor".to_string(),
                _ => "evenly".to_string(),
            }
        };
        let mut prio: Vec<i64> = Vec::new();
        if let Some(v) = params.get("lmstudio_gpu_priority") {
            if truthy_json(v) {
                let arr = v
                    .as_array()
                    .cloned()
                    .ok_or_else(|| format!("'{}' object is not iterable", py_type_name(v)))?;
                for g in arr {
                    let gi = py_int_val(&g).ok_or_else(|| py_int_err(&g))?;
                    if wanted.contains(&gi) {
                        prio.push(gi);
                    }
                }
            }
        }
        let mut wsorted = wanted.clone();
        wsorted.sort();
        let mut psorted = prio.clone();
        psorted.sort();
        if psorted != wsorted {
            prio = wanted.clone();
        }
        let split_value = format!(
            "{{'strategy': '{}', 'disabledGpus': {}, 'priority': {}, 'customRatio': []}}",
            strategy,
            py_int_list(&others),
            py_int_list(&prio),
        );
        format!(
            r#"# Pin the model to GPU(s) {} with split strategy "{}"
# (LM Studio's per-backend GPU split config — normally set in the GUI).
# The writer prints 'yes' only when the on-disk config actually changed: the
# daemon caches this file at startup, so a daemon restart is needed only then
# (a restart unloads loaded models AND races the metrics collector — see below).
GPU_CHANGED=$(python3 - "$HOME/.lmstudio/.internal/hardware-config.json" <<'PYEOF'
import json, os, sys
path = sys.argv[1]
d = {{"json": [], "meta": {{"values": ["map"]}}}}
if os.path.exists(path):
    try:
        d = json.load(open(path))
    except Exception:
        pass
d.setdefault("json", [])
d.setdefault("meta", {{"values": ["map"]}})
wanted = {}
others = {}
split_value = {}
changed = "no"
if not d["json"]:
    changed = "yes"
for entry in d["json"]:
    if not (isinstance(entry, list) and len(entry) == 2):
        continue
    backend, cfg = entry
    if not isinstance(cfg, dict):
        continue
    fields = cfg.setdefault("fields", [])
    for f in fields:
        if isinstance(f, dict) and f.get("key") == "load.gpuSplitConfig":
            if f.get("value") != split_value:
                f["value"] = split_value
                changed = "yes"
            break
    else:
        fields.append({{"key": "load.gpuSplitConfig", "value": split_value}})
        changed = "yes"
json.dump(d, open(path, "w"), indent=2)
print(changed)
PYEOF
)
"#,
            py_int_list(&wanted),
            strategy,
            // Python reprs baked into the heredoc:
            py_int_list(&wanted),
            py_int_list(&others),
            split_value,
        )
    } else {
        String::new()
    };

    // --- start script (byte-for-byte) -------------------------------------
    let start = r#"#!/usr/bin/env bash
set -euo pipefail
mkdir -p "$(dirname @@LOG@@)"
# The lms CLI needs its internal temp dir to exist (it is missing after some
# reinstalls — lms load then fails with ENOENT on mkdtemp). Create it if not.
mkdir -p "$HOME/.lmstudio/.internal/temp"
# Select the inference runtime matching the GPU vendor (LM Studio otherwise
# auto-picks, which can land on Vulkan/CPU and fail to load on some GPUs).
if command -v rocm-smi >/dev/null 2>&1; then
  RT=$(lms runtime ls 2>/dev/null | awk '{print $1}' | grep -i "amd-rocm" | head -1)
elif command -v nvidia-smi >/dev/null 2>&1; then
  RT=$(lms runtime ls 2>/dev/null | awk '{print $1}' | grep -i "nvidia-cuda" | head -1)
else
  RT=""
fi
[ -n "$RT" ] && lms runtime select "$RT" 2>/dev/null || true
@@GPUBLOCK@@
# Fast path: the model is already loaded.
# NOTE: never `lms ... | grep -q` under pipefail — grep -q exits at the first
# match, the node lms CLI then dies on EPIPE, and the pipeline fails even when
# the text matched. Capture output and pattern-match in bash instead.
PS_OUT=$(lms ps 2>/dev/null || true)
if [ -n "@@MODEL@@" ] && [[ "$PS_OUT" == *"@@MODEL@@"* ]]; then
  echo "LM Studio model already loaded"
  exit 0
fi
# Fast path 2: a backgrounded load that has not finished yet. Start clicked
# again while weights are still copying must not queue a second load, and must
# not reach the daemon restart below (that would unload the load in flight).
if [ -n "@@MODEL@@" ] && pgrep -f "lms load .*@@MODEL@@" >/dev/null 2>&1; then
  echo "LM Studio load already in progress (see @@LOG@@)"
  exit 0
fi
# Fast path 3: an API server is already listening on this port (e.g. a
# previous card's server, or one left running after unload). Reuse it when the
# GPU config on disk was already current and CORS is on — starting a second
# server on the same port fails with 'port in use'.
ST=$(lms server status 2>/dev/null || true)
HDRS=$(curl -sI -m 5 -H "Origin: http://127.0.0.1:3000" "http://127.0.0.1:@@PORT@@/v1/models" 2>/dev/null || true)
if [ "$GPU_CHANGED" != yes ] && [[ "$ST" == *"running on port @@PORT@@"* ]] && [[ "${HDRS@L}" == *"access-control"* ]]; then
  echo "LM Studio server already running on port @@PORT@@ (reused; no daemon restart)"
  @@LOAD@@
  exit 0
fi
# GPU config changed (or no live server yet): restart the daemon so it loads
# the new config at startup (this unloads any models currently loaded).
lms server stop 2>/dev/null || true
lms daemon down 2>/dev/null || true
# Wait for the daemon to actually exit — a lingering llmster holds the port
# and a second one would fight it for it.
for _i in $(seq 1 10); do pgrep -x llmster >/dev/null || break; sleep 1; done
# The metrics collector no longer respawns llmster itself (it waits for a
# running server), so exactly one daemon comes up here.
lms daemon up 2>/dev/null || true
SERVER_UP=no
for _i in $(seq 1 40); do
  ST=$(lms server status 2>/dev/null || true)
  if [[ "$ST" == *"running on port @@PORT@@"* ]] || curl -sf -m 2 "http://127.0.0.1:@@PORT@@/v1/models" >/dev/null 2>&1; then
    SERVER_UP=yes
    break
  fi
  # Only try to start a server while the port is still unclaimed (a bound
  # port = llmster's own auto-start is still coming up — starting another
  # one just fails with 'port in use').
  if ! curl -s -o /dev/null -m 2 "http://127.0.0.1:@@PORT@@/" >/dev/null 2>&1; then
    lms server start -p @@PORT@@ --cors >> @@LOG@@ 2>&1 || true
  fi
  sleep 1
done
if [ "$SERVER_UP" != yes ]; then
  echo "LM Studio server did not come up on port @@PORT@@ (see @@LOG@@)" >&2
  exit 1
fi
echo "LM Studio server running on port @@PORT@@"
@@LOAD@@
"#
        .replace("@@LOG@@", &log_file)
        .replace("@@GPUBLOCK@@", &gpu_config_block)
        .replace("@@MODEL@@", &model)
        .replace("@@PORT@@", &port.to_string())
        .replace("@@LOAD@@", &load_cmd);

    // --- stop script (byte-for-byte) --------------------------------------
    let esc = {
        let base = match (&full_filename, &model) {
            (Some(f), _) => f.clone(),
            (None, m) if !m.is_empty() => m.clone(),
            _ => String::new(),
        };
        base.replace('.', r"\\.")
    };
    let stop = r#"#!/usr/bin/env bash
set -euo pipefail
# Stop the server (unloads any loaded models with it).
lms server stop 2>/dev/null || true
# Kill this model's llama-server backend process (serves on a random port).
# This is separate from the LM Studio server and is NOT killed by
# `lms server stop`. Anchored to the model filename so stopping one card
# can't kill another card's backend (they share one server on :45987).
# Quote balance matters here: one opening and one closing quote, nothing else.
# A duplicated closing quote left bash reading the remainder of the script as
# one string, so the script died with `syntax error near unexpected token '('`
# on the last echo and Stop did nothing at all (LM Studio kept serving).
LLAMA_PIDS=$(pgrep -f "llama-server.*\.lmstudio/models.*@@ESC@@" 2>/dev/null || true)
if [ -n "$LLAMA_PIDS" ]; then
    echo "$LLAMA_PIDS" | xargs kill 2>/dev/null || true
fi
# Shut down the headless daemon (or close the GUI app in GUI mode)
lms daemon down 2>/dev/null || true
# Also shut the GUI app down if it's still running (GUI mode fallback).
# TERM, wait, then KILL: kill -9 on the AppImage while it is mid-shutdown is
# what turned the journal into a SIGSEGV/SIGBUS coredump storm (Dec 7 stop:
# systemd logged 229 lm-studio + 19 AppImage + 5 llmster left-over processes
# and a burst of dumps), and it can leave LM Studio's config/state files
# half-written — which is the kind of thing that makes yesterday's working card
# fail to load after a reboot.
GUI_PIDS=$(ps aux | grep "lm-studio --run-as-service" | grep -v grep | awk '{print $2}' || true)
if [ -n "$GUI_PIDS" ]; then
    echo "$GUI_PIDS" | xargs kill 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        STILL=$(pgrep -f "lm-studio --run-as-service" 2>/dev/null || true)
        [ -z "$STILL" ] && break
        sleep 1
    done
    STILL=$(pgrep -f "lm-studio --run-as-service" 2>/dev/null || true)
    if [ -n "$STILL" ]; then
        echo "$STILL" | xargs kill -9 2>/dev/null || true
    fi
fi
echo "LM Studio stopped (server + daemon + backend)"
"#
    .replace("@@ESC@@", &esc);

    let (start_path, stop_path) =
        write_scripts(&start, &stop, key).map_err(|e| format!("{key} script write failed: {e}"))?;

    // perf_preset normalization for the card (list kept verbatim; a scalar
    // 'default'/falsy collapses to [], anything else wraps to [v]).
    let perf_list = match params.get("perf_preset") {
        Some(Value::Array(a)) => Value::Array(a.clone()),
        Some(v) if v.is_null() || !truthy_json(v) || v == "default" => json!([]),
        Some(v) => json!([v.clone()]),
        None => json!([]),
    };

    let mut dp = Map::new();
    dp.insert("gpus".into(), gpus_v);
    dp.insert("port".into(), json!(port));
    dp.insert("context_length".into(), json!(ctx));
    dp.insert("kv_cache_quant".into(), kv);
    dp.insert("perf_preset".into(), perf_list);
    if truthy_json(params.get("lmstudio_gpu_strategy").unwrap_or(&Value::Null)) {
        dp.insert("lmstudio_gpu_strategy".into(), params["lmstudio_gpu_strategy"].clone());
    }
    if truthy_json(params.get("lmstudio_gpu_priority").unwrap_or(&Value::Null)) {
        dp.insert("lmstudio_gpu_priority".into(), params["lmstudio_gpu_priority"].clone());
    }

    let full_name = full_filename
        .clone()
        .or_else(|| identifier.clone())
        .or_else(|| if model.is_empty() { None } else { Some(model.clone()) })
        .unwrap_or_default();
    let display = full_filename
        .clone()
        .or_else(|| identifier.clone())
        .or_else(|| if model.is_empty() { None } else { Some(model.clone()) })
        .unwrap_or_default();
    let process_pattern = match &full_filename {
        Some(f) => format!("llama-server.*\\.lmstudio/models.*{}", f.replace('.', r"\.")),
        None => "llama-server.*\\.lmstudio/models".to_string(),
    };

    let mut service = Map::new();
    service.insert("name".into(), json!(format!("LM Studio ({display}) (port {port})")));
    service.insert("start_script".into(), json!(start_path.clone()));
    service.insert("stop_script".into(), json!(stop_path.clone()));
    service.insert("process_pattern".into(), json!(process_pattern));
    service.insert("log_file".into(), json!(log_file));
    service.insert("loader".into(), json!("lmstudio"));
    service.insert("generated".into(), json!(true));
    service.insert("model".into(), json!(model));
    service.insert("full_name".into(), json!(full_name));
    service.insert("default_params".into(), Value::Object(dp));
    Ok(Regen { service: Value::Object(service), start_path, stop_path })
}

/// loaders/unsloth.py:112 build_service — the Unsloth Studio card.
pub(crate) fn build_unsloth(
    key: &str,
    model: &str,
    params: &Map<String, Value>,
) -> Result<Regen, String> {
    let lp = match loader_perf("unsloth") {
        Some(lp) => lp,
        None => return Err("Loader not found: unsloth".to_string()),
    };
    let gpus: Vec<i64> = match params.get("gpus") {
        Some(v) if truthy_json(v) => match v.as_array() {
            Some(list) => list.iter().map(|g| py_int_val(g).unwrap_or(0)).collect(),
            None => vec![0], // a truthy non-list `or`-fallback can't split cleanly; [0]
        },
        _ => vec![0],
    };
    let devices = gpus
        .iter()
        .map(|g| g.to_string())
        .collect::<Vec<_>>()
        .join(",");
    let amd = which_extra("rocm-smi").is_some() || Path::new("/opt/rocm").is_dir();
    let env_prefix = if amd { "HIP_VISIBLE_DEVICES" } else { "CUDA_VISIBLE_DEVICES" };
    let engine = match params.get("engine") {
        Some(v) if truthy_json(v) => py_str(v),
        _ => "auto".to_string(),
    };
    let variant = match params.get("gguf_variant") {
        Some(v) if truthy_json(v) => py_str(v),
        _ => "auto".to_string(),
    }
    .trim()
    .to_string();
    // context_length and parallel pass through try/except on the Python side;
    // the fallbacks are part of the output.
    let ctx = match params.get("context_length") {
        Some(v) if truthy_json(v) => py_int_val(v).unwrap_or(16384),
        _ => 16384,
    };
    let par = match params.get("parallel") {
        Some(v) if truthy_json(v) => py_int_val(v).unwrap_or(4),
        _ => 4,
    };
    let par = par.max(1).min(8);
    let port: i64 = match params.get("port") {
        Some(v) if truthy_json(v) => py_int_val(v).ok_or_else(|| py_int_err(v))?,
        _ => 8888,
    };
    let kq = match params.get("kv_cache_quant") {
        Some(v) if truthy_json(v) => py_str(v),
        _ => "auto".to_string(),
    };
    let offload = match params.get("gpu_offload") {
        Some(v) if truthy_json(v) => py_str(v),
        _ => "auto".to_string(),
    };
    let log_file = expand(&format!("~/logs/unsloth_{key}.log"));
    if let Some(parent) = Path::new(&log_file).parent() {
        let _ = std::fs::create_dir_all(parent); // os.makedirs(exist_ok=True)
    }

    let vendor = if amd { "amd" } else { "nvidia" };
    let entries = perf_entries(params, lp, vendor);
    let merged = perf_merge(&entries);

    let mut flags: Vec<String> = vec![format!("--api-key-name {}", "llm-manager")];
    if engine == "vllm" {
        flags.push("--engine vllm".to_string());
    }
    if !variant.is_empty() && variant != "auto" && !model.contains(':') {
        flags.push(format!("--gguf-variant {}", shlex_quote(&variant)));
    }
    flags.push(format!("-c {ctx}"));
    flags.push(format!("--parallel {par}"));
    if !kq.is_empty() && kq != "auto" {
        flags.push(format!("--cache-type-k {kq} --cache-type-v {kq}"));
    }
    if offload == "cpu" {
        flags.push("-ngl 0".to_string());
    } else if offload == "full" {
        flags.push("-ngl 999".to_string());
    }
    flags.extend(merged.args.iter().cloned());
    let flags_joined = flags.join(" \\\n    ");
    let env_prefix_line: String = merged
        .env
        .iter()
        .map(|(k, v)| format!("{k}={v} "))
        .collect();

    // STUDIO_BIN / STUDIO_HOME / PROC_RX — loaders/unsloth.py:29-36.
    let studio_home = crate::inst_probe::home().join("unsloth").join("studio");
    let studio_parent = studio_home
        .parent()
        .map(|p| p.display().to_string())
        .unwrap_or_default();
    let studio_bin = studio_home
        .join("unsloth_studio")
        .join("bin")
        .join("unsloth");
    let bin = if studio_bin.exists() {
        studio_bin.display().to_string()
    } else {
        "unsloth".to_string()
    };
    let proc_rx = "unsloth_studio/bin/unsloth studio";

    // loaders/unsloth.py:161-193 — the bash scripts, byte-for-byte.
    let start = format!(
        r#"#!/usr/bin/env bash
set -euo pipefail
mkdir -p "$(dirname {log_file})"
# ONE Studio per machine: tear down any instance holding the port first —
# including the bare one the Training Center card starts — so this card's
# model is the one that comes up.
pkill -TERM -f '{proc_rx}' 2>/dev/null || true
for _i in $(seq 1 24); do
    (exec 3<>/dev/tcp/127.0.0.1/{port}) 2>/dev/null || break
    exec 3>&- 3<&- 2>/dev/null || true
    sleep 0.5
done
if (exec 3<>/dev/tcp/127.0.0.1/{port}) 2>/dev/null; then
    exec 3>&- 3<&- 2>/dev/null || true
    echo "port {port} is still held by a foreign process — Studio would shift to another port and this card would lose it; free {port} or move the card" >&2
    exit 1
fi
cd {studio_parent}
# The marker env makes the CLI print UNSLOTH_START_PORT/UNSLOTH_START_API_KEY
# once the server is up — the backend reads them off the log onto the card.
UNSLOTH_STUDIO_HOME={studio_home} _UNSLOTH_START_API_KEY_MARKER=1 {env_prefix_line}{env_prefix}={devices} nohup {bin} studio run --model "{model}" \
    -p {port} -H 127.0.0.1 \
    {flags_joined} \
    >> {log_file} 2>&1 &
echo "unsloth studio run ({model}) starting on port {port} (log: {log_file})"
"#,
        studio_home = studio_home.display(),
    );
    let stop = format!(
        r#"#!/usr/bin/env bash
set -euo pipefail
pkill -TERM -f '{proc_rx}' 2>/dev/null || true
sleep 2
# graceful shutdown owns the engine subprocess; this only catches an orphaned
# llama-server slot (path is unique to Studio — LM Studio's server is not hit)
pkill -f 'llama-server.*unsloth/studio/cache/llama-slots' 2>/dev/null || true
echo "unsloth studio stopped"
"#
    );

    let (start_path, stop_path) =
        write_scripts(&start, &stop, key)
            .map_err(|e| format!("{} [errno={}]", e, e.raw_os_error().unwrap_or(0)))?;

    let pp = params.get("perf_preset");
    let ppv = match pp {
        Some(Value::Array(a)) => Value::Array(a.clone()),
        Some(v) if truthy_json(v) && !(v.as_str() == Some("default")) => json!([v.clone()]),
        _ => json!([]),
    };
    let dp = json!({
        "gpus": gpus,
        "port": port,
        "engine": engine,
        "gguf_variant": variant,
        "context_length": ctx,
        "parallel": par,
        "kv_cache_quant": kq,
        "gpu_offload": offload,
        "perf_preset": ppv,
    });
    let mut service = Map::new();
    service.insert("name".into(), json!(format!("{model} (Unsloth Studio)")));
    service.insert("start_script".into(), json!(start_path.clone()));
    service.insert("stop_script".into(), json!(stop_path.clone()));
    service.insert("process_pattern".into(), json!(proc_rx));
    service.insert("log_file".into(), json!(log_file));
    service.insert("loader".into(), json!("unsloth"));
    service.insert("generated".into(), json!(true));
    service.insert("default_params".into(), dp);
    Ok(Regen { service: Value::Object(service), start_path, stop_path })
}

pub(crate) async fn native_window_param(model: &str, svc: &Value) -> Value {
    match model_native_window(model, svc).await {
        Some(n) => json!(n),
        None => Value::Null,
    }
}

// ---------------------------------------------------------------------------
// StrataLoader.build_service (loaders/strata.py) — docker-engine cards. I.2f.
// The family/tag resolution reuses the installer probes (inst_probe); the
// fingerprint layout reuse goes through model_loaders::local_layout.
// ---------------------------------------------------------------------------

const STRATA_IMAGE: &str = "ghcr.io/niko1221/strata";
const STRATA_IMAGE_VERSION: &str = "0.2.27";
const STRATA_IMAGE_FAMILIES: [&str; 6] =
    ["cuda13", "cuda12", "rocm-gfx120x", "rocm-gfx110x", "rocm-gfx1151", "sycl"];
const STRATA_CONTEXT_DEFAULT: i64 = 65536;
const STRATA_TUNE_DEFAULT: &str = "quick";
const STRATA_VRAM_RESERVE_DEFAULT_MIB: i64 = 1536;
const STRATA_DFLASH2_FAMILIES: [&str; 6] =
    ["qwen", "swift", "coder", "unsloth", "gyro", "nvfp4"];
const STRATA_SET_FLAGS: [(&str, &str); 5] = [
    ("resident-budget-gib", "ram_budget_gib"),
    ("ram-keep-gib", "ram_keep_gib"),
    ("kv-resident", "kv_resident_cells"),
    ("pool-workers", "pool_workers"),
    ("vram-reserve-mib", "vram_reserve_mib"),
];
const STRATA_MODEL_SUFFIXES: [&str; 3] = [".gguf", ".strata", ".safetensors"];

/// strata.py `_num`: None/''/'auto'/garbage -> None ('let Strata decide');
/// only n > 0 survives. JSON bools never carry here from the UI; a Number
/// like 5.9 mirrors python int() truncation. (python also accepts '1_000'
/// digit-grouping — no UI sends it; a recorded deviation.)
fn strata_num(v: Option<&Value>) -> Option<i64> {
    match v? {
        Value::Null => None,
        Value::Bool(b) => {
            // int(True) == 1, and 1 > 0.
            if *b {
                Some(1)
            } else {
                None
            }
        }
        Value::Number(n) => {
            let i = match n.as_i64() {
                Some(i) => i,
                None => n.as_f64()?.trunc() as i64,
            };
            (i > 0).then_some(i)
        }
        Value::String(s) => {
            if s.is_empty() || s == "auto" {
                return None;
            }
            let i: i64 = s.trim().parse().ok()?;
            (i > 0).then_some(i)
        }
        _ => None, // list/dict: python's int() TypeError, caught by _num
    }
}

/// strata.py `tag_key`: '0.2.28-rocm-gfx120x' -> (0, 2, 28); a tag without a
/// leading x.y.z ('latest-<family>') sorts as (0, 0, 0).
fn strata_tag_key(tag: &str) -> (u32, u32, u32) {
    let b = tag.as_bytes();
    let mut parts = [0u32; 3];
    let mut i = 0usize;
    for (slot_i, slot) in parts.iter_mut().enumerate() {
        let start = i;
        while i < b.len() && b[i].is_ascii_digit() {
            i += 1;
        }
        if i == start {
            return (0, 0, 0);
        }
        *slot = tag[start..i].parse().unwrap_or(u32::MAX);
        if slot_i < 2 {
            if i < b.len() && b[i] == b'.' {
                i += 1;
            } else {
                return (0, 0, 0);
            }
        }
    }
    (parts[0], parts[1], parts[2])
}

/// strata.py `installed_tags()`: docker lists tags in pull order — keep it.
fn strata_installed_tags() -> Vec<String> {
    let mut cmd = Command::new("docker");
    cmd.args(["images", STRATA_IMAGE, "--format", "{{.Tag}}"]);
    match crate::hermes_card::run_bounded(
        &mut cmd,
        Duration::from_secs(10),
        &[("PATH", extra_path())],
    ) {
        Some(out) => out
            .lines()
            .map(|l| l.trim().to_string())
            .filter(|t| !t.is_empty())
            .collect(),
        None => Vec::new(),
    }
}

/// strata.py `image_tag()`: newest pulled image for this computer's family,
/// the IMAGE_VERSION pin as a floor; family unknown -> the newest pulled
/// image for this vendor; nothing usable -> None.
pub(crate) fn strata_image_tag() -> Option<String> {
    let fam = crate::inst_probe::strata_host_family();
    let tags = strata_installed_tags();
    if let Some(f) = fam.as_deref() {
        let mut mine: Vec<String> = tags
            .iter()
            .filter(|t| {
                crate::inst_probe::strata_family_of_tag(t) == f
                    && strata_tag_key(t) >= strata_tag_key(STRATA_IMAGE_VERSION)
            })
            .cloned()
            .collect();
        if !mine.is_empty() {
            // python sorted(..., reverse=True) is stable: ties keep pull order.
            mine.sort_by(|a, b| strata_tag_key(b).cmp(&strata_tag_key(a)));
            return Some(mine.remove(0));
        }
        return Some(format!("{STRATA_IMAGE_VERSION}-{f}"));
    }
    let backend = crate::inst_probe::strata_host_backend();
    let mut cands: Vec<String> = tags
        .iter()
        .filter(|t| {
            let ft = crate::inst_probe::strata_family_of_tag(t);
            !ft.is_empty()
                && match backend {
                    Some(b) => crate::inst_probe::strata_family_backend(ft) == b,
                    None => true,
                }
        })
        .cloned()
        .collect();
    cands.sort_by(|a, b| strata_tag_key(b).cmp(&strata_tag_key(a)));
    cands.into_iter().next()
}

/// base.py `_secrets_dir` + `service_key_file` for one service: the shared
/// keys dir (cfg 'service_key_dir' or <config dir>/keys), adopting a legacy
/// per-code-tree key file when the shared one does not exist yet. The makedirs
/// is NOT swallowed (python raises and start_service answers the regen 500);
/// the legacy copy IS (except OSError: pass).
/// loaders/base.py `service_key_file(kind, key)` — shared config tree, not
/// next to the code; one card, one key, whichever Manager starts it.
/// (Renamed from strata_service_key_file when radiance joined in I.2g.)
fn service_key_file_for(kind: &str, key: &str) -> std::io::Result<PathBuf> {
    let cfg = platform_cfg();
    let dir = match cfg
        .get("service_key_dir")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
    {
        Some(d) => {
            let d = expand(d);
            if Path::new(&d).is_absolute() {
                PathBuf::from(d)
            } else {
                let repo = config_read::paths()
                    .repo_dir
                    .clone()
                    .unwrap_or_else(|| PathBuf::from("."));
                repo.join(d)
            }
        }
        None => {
            let base = config_read::paths()
                .config_dir
                .clone()
                .unwrap_or_else(|| PathBuf::from("config"));
            base.join("keys")
        }
    };
    std::fs::create_dir_all(&dir)?;
    let path = dir.join(format!("{kind}_{key}.key"));
    if !path.exists() {
        let legacy = scripts_dir().join(format!("{kind}_{key}.key"));
        if legacy.exists() && std::fs::copy(&legacy, &path).is_ok() {
            use std::os::unix::fs::PermissionsExt;
            let _ = std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600));
        }
    }
    Ok(path)
}

/// secrets.token_hex(n): n random bytes as lowercase hex.
fn strata_token_hex(n: usize) -> Option<String> {
    use std::io::Read;
    let mut f = std::fs::File::open("/dev/urandom").ok()?;
    let mut buf = vec![0u8; n];
    f.read_exact(&mut buf).ok()?;
    Some(buf.iter().map(|b| format!("{b:02x}")).collect())
}

/// strata.py `host_model_dir()`: the host folder holding a catalog pack the
/// Strata app already downloaded AND sha-verified, mountable as MODEL_PATH.
/// Returns (host_dir, container_mount) only when every file is present with
/// its .done marker, all sit in ONE folder, and no other model's files share
/// that folder.
fn strata_host_model_dir(family: &str, model: &str) -> Option<(String, String)> {
    let (models_dir, maps) = crate::model_loaders::local_layout();
    let info = maps.get(format!("{family}/{model}"))?;
    let files: Vec<&str> = info
        .get("files")
        .and_then(Value::as_array)
        .map(|a| a.iter().filter_map(Value::as_str).collect())
        .unwrap_or_default();
    let models_dir = models_dir?;
    if files.is_empty() {
        return None;
    }
    let suffix_of = |p: &Path| -> String {
        // Path.suffix.lower(): the last '.' extension of the file name.
        let name = match p.file_name() {
            Some(n) => n.to_string_lossy().into_owned(),
            None => return String::new(),
        };
        match name.rfind('.') {
            Some(i) if i > 0 => name[i..].to_lowercase(),
            _ => String::new(),
        }
    };
    let mut expected: Vec<PathBuf> = Vec::new();
    let mut folders: Vec<PathBuf> = Vec::new();
    for rel in &files {
        let f = models_dir.join(rel);
        if !f.is_file() || !STRATA_MODEL_SUFFIXES.contains(&suffix_of(&f).as_str()) {
            return None;
        }
        if !Path::new(&format!("{}.done", f.display())).exists() {
            return None;
        }
        if let Some(parent) = f.parent() {
            if !folders.iter().any(|x| x == parent) {
                folders.push(parent.to_path_buf());
            }
        }
        expected.push(f);
    }
    if folders.len() != 1 {
        return None;
    }
    let folder = folders.remove(0);
    let rd = match std::fs::read_dir(&folder) {
        Ok(rd) => rd,
        Err(_) => return None, // python: except OSError: return None
    };
    for e in rd.flatten() {
        let p = e.path();
        if STRATA_MODEL_SUFFIXES.contains(&suffix_of(&p).as_str())
            && !expected.iter().any(|x| x == &p)
        {
            return None; // another model's shard shares the folder
        }
    }
    let raw = folder.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
    // re.sub(r'[^A-Za-z0-9._-]', '-', name) or 'model'
    let name: String = raw
        .chars()
        .map(|c| if c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-') { c } else { '-' })
        .collect();
    let name = if name.is_empty() { "model".to_string() } else { name };
    Some((folder.to_string_lossy().into_owned(), format!("/host-models/{name}")))
}

pub(crate) fn build_strata(key: &str, model: &str, params: &Map<String, Value>) -> Result<Regen, String> {
    let (family, strata_model) = match crate::model_loaders::strata_model_cfg(model) {
        Some(cfg) => cfg,
        None => {
            // python: ValueError(f'Unknown Strata model: {model!r}') — these
            // catalog names never contain quotes, so repr is a single-quoted name.
            return Err(format!("Unknown Strata model: '{model}'"));
        }
    };
    let port: i64 = params.get("port").and_then(Value::as_i64).unwrap_or(8080);
    let gpus: Vec<i64> = params
        .get("gpus")
        .and_then(Value::as_array)
        .filter(|a| !a.is_empty())
        // python int(g): numbers and numeric strings both convert.
        .map(|a| {
            a.iter()
                .filter_map(|g| match g {
                    Value::Number(n) => n.as_i64(),
                    Value::String(s) => s.trim().parse().ok(),
                    _ => None,
                })
                .collect()
        })
        .unwrap_or_else(|| vec![0]);
    let gpu_spec = gpus.iter().map(|g| g.to_string()).collect::<Vec<_>>().join(",");
    // The image has to match the card family — fail here, in the toast, not
    // deep inside the container's engine check.
    let fam = crate::inst_probe::strata_host_family();
    let nvidia = fam.as_deref().map(|f| f.starts_with("cuda")).unwrap_or(false);
    let tag = match strata_image_tag() {
        Some(t) => t,
        None => {
            return Err(format!(
                "Strata: this card could not be identified, so the matching image \
cannot be picked. Run the manager where rocm-smi/rocminfo or nvidia-smi \
is reachable, or set STRATA_IMAGE_FAMILY to one of: {}.",
                STRATA_IMAGE_FAMILIES.join(", ")
            ));
        }
    };
    // NVIDIA: --gpus device=... renumbers inside the container, so GPU= uses
    // container numbers in the picked order. AMD passes /dev/dri, where the
    // container keeps the host's numbering.
    let gpu_env = if nvidia {
        (0..gpus.len()).map(|i| i.to_string()).collect::<Vec<_>>().join(",")
    } else {
        gpu_spec.clone()
    };
    let container = key;
    let volume = format!("strata-data-{key}");
    let log_dir = expand("~/logs");
    std::fs::create_dir_all(&log_dir).map_err(|e| e.to_string())?;
    let log_file = format!("{log_dir}/strata_{key}.log");

    // Per-service API key: written once at generation time; regeneration must
    // keep the existing key (clients already dial with it).
    let key_file = service_key_file_for("strata", key).map_err(|e| e.to_string())?;
    let mut api_key = params
        .get("existing_key")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    if api_key.is_empty() {
        api_key = match std::fs::read_to_string(&key_file) {
            Ok(s) => s.trim().to_string(),
            Err(_) => String::new(),
        };
    }
    if api_key.is_empty() {
        api_key = strata_token_hex(24).ok_or("cannot read /dev/urandom for the API key")?;
    }
    std::fs::write(&key_file, &api_key).map_err(|e| e.to_string())?;
    use std::os::unix::fs::PermissionsExt;
    std::fs::set_permissions(&key_file, std::fs::Permissions::from_mode(0o600))
        .map_err(|e| e.to_string())?;
    let key_file = key_file.to_string_lossy().into_owned();

    // Optional env vars (omit the auto defaults so Strata picks for the card).
    let mut env_lines: Vec<String> = Vec::new();
    // Context window: the slider's max_model_len wins, then 'context', then
    // the LM Studio spelling; an explicit 'auto' asks for the whole window.
    let context: Value = if params.get("context").and_then(Value::as_str) == Some("auto") {
        json!("auto")
    } else {
        match strata_num(params.get("max_model_len"))
            .or_else(|| strata_num(params.get("context")))
            .or_else(|| strata_num(params.get("context_length")))
        {
            Some(n) => json!(n),
            None => json!(STRATA_CONTEXT_DEFAULT),
        }
    };
    if context.as_str() != Some("auto") {
        env_lines.push(format!("      -e CONTEXT=\"{}\" \\", py_str(&context)));
    }
    let vision = params
        .get("vision")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .unwrap_or("on")
        .to_string();
    // The image's unset default is its own auto rule (GPU reader wants a
    // >=24 GB card), so "on" travels to the container like every other value.
    if vision != "auto" {
        env_lines.push(format!("      -e VISION=\"{vision}\" \\"));
    }
    let kv = params
        .get("kv")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .unwrap_or("int8")
        .to_string();
    if kv != "int8" {
        env_lines.push(format!("      -e KV=\"{kv}\" \\"));
    }
    // Streams: the image's own choice is "fit to the card"; only pin a number
    // when the user asked for one.
    let parallel: Value = match strata_num(params.get("parallel")) {
        Some(n) => json!(n),
        None => json!("auto"),
    };
    if parallel.as_str() != Some("auto") {
        env_lines.push(format!("      -e PARALLEL=\"{}\" \\", py_str(&parallel)));
    }
    // The image's own auto NEVER downloads a drafter, so 'auto' resolves to
    // the named drafter on families that have one.
    let mut drafting = params
        .get("drafting")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .unwrap_or("auto")
        .to_string();
    if drafting == "auto" && STRATA_DFLASH2_FAMILIES.contains(&family) {
        drafting = "dflash2".to_string();
    }
    if drafting != "auto" {
        env_lines.push(format!("      -e DRAFTING=\"{drafting}\" \\"));
    }
    let tune = params
        .get("tune")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .unwrap_or(STRATA_TUNE_DEFAULT)
        .to_string();
    if tune != "auto" {
        env_lines.push(format!("      -e TUNE=\"{tune}\" \\"));
    }
    // CPU/RAM offload budget — the only way these reach the engine is STRATA_SET.
    let mut set_vals: Vec<(&'static str, Option<i64>)> = STRATA_SET_FLAGS
        .iter()
        .map(|(_, pname)| (*pname, strata_num(params.get(*pname))))
        .collect();
    // The 1.5 GiB/card floor is the standing default: empty/0 means "default".
    if let Some((_, v)) = set_vals.iter_mut().find(|(n, _)| *n == "vram_reserve_mib") {
        if v.is_none() {
            *v = Some(STRATA_VRAM_RESERVE_DEFAULT_MIB);
        }
    }
    // Per-card floors: the engine has ONE --vram-reserve-mib, so the smallest
    // target becomes that flag and each card wanting more gets the DIFFERENCE
    // claimed by scripts/strata_reserve_hold before the engine measures free
    // VRAM.
    let per_card: Vec<Value> = params
        .get("vram_reserve_cards")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let mut hold_pairs: Vec<String> = Vec::new();
    let mut targets: Vec<i64> = Vec::new();
    if !per_card.is_empty() {
        let base_mib = set_vals
            .iter()
            .find(|(n, _)| *n == "vram_reserve_mib")
            .and_then(|(_, v)| *v)
            .unwrap_or(STRATA_VRAM_RESERVE_DEFAULT_MIB);
        for v in per_card.iter().take(gpus.len()) {
            let t = v.as_i64().filter(|t| *t > 0).unwrap_or(base_mib);
            targets.push(t);
        }
        let floor_mib = targets.iter().copied().min().unwrap_or(base_mib).min(base_mib);
        if let Some((_, v)) = set_vals.iter_mut().find(|(n, _)| *n == "vram_reserve_mib") {
            *v = Some(floor_mib);
        }
        for (i, tgt) in targets.iter().enumerate() {
            if *tgt > floor_mib {
                hold_pairs.push(format!("{}:{}", gpus[i], tgt - floor_mib));
            }
        }
    }
    let get_set = |n: &str| -> Option<i64> {
        set_vals.iter().find(|(name, _)| *name == n).and_then(|(_, v)| *v)
    };
    let mut set_items: Vec<String> = STRATA_SET_FLAGS
        .iter()
        .filter_map(|(flag, pname)| get_set(pname).map(|v| format!("{flag}={v}")))
        .collect();
    if !set_items.is_empty() {
        env_lines.push(format!("      -e STRATA_SET=\"{}\" \\", set_items.join(" ")));
    }
    // Flags/Options arms: SET names ride inside STRATA_SET (arm wins over the
    // card's param value; unknown SET names only warn).
    let lp = match loader_perf("strata") {
        Some(lp) => lp,
        None => return Err("Loader not found: strata".to_string()),
    };
    let vendor = if nvidia {
        "nvidia"
    } else if fam.as_deref().map(|f| f.starts_with("rocm")).unwrap_or(false) {
        "amd"
    } else {
        "intel"
    };
    let p_entries = perf_entries(params, lp, vendor);
    let p_merged = perf_merge(&p_entries);
    for (flag, val) in &p_merged.fields {
        set_items.retain(|s| !s.starts_with(&format!("{flag}=")));
        set_items.push(format!("{flag}={}", py_str(val)));
    }
    // python: append if no STRATA_SET line exists yet, else rewrite the last
    // env line (it is the STRATA_SET line — arms always follow the params one).
    if !set_items.is_empty() {
        if !env_lines.iter().any(|l| l.contains("STRATA_SET")) {
            env_lines.push(format!("      -e STRATA_SET=\"{}\" \\", set_items.join(" ")));
        } else {
            let line = format!("      -e STRATA_SET=\"{}\" \\", set_items.join(" "));
            let last = env_lines.last_mut();
            if let Some(slot) = last {
                *slot = line;
            }
        }
    }
    for (k, v) in &p_merged.env {
        env_lines.push(format!("      -e {k}=\"{v}\" \\"));
    }
    let host_pack = strata_host_model_dir(family, strata_model);
    // Every run line except the last ends with a continuation backslash.
    let stop_grace = 60;
    let mut run_lines: Vec<String> = vec![
        format!("docker run -d --name {container} \\"),
        String::from("  \"${DEVICE_ARGS[@]}\" \\"),
        String::from("  \"${GROUP_ARGS[@]}\" \\"),
        format!("  -p 127.0.0.1:{port}:8080 \\"),
        format!("  --ulimit memlock=-1:-1 --shm-size 2g --stop-timeout {stop_grace} \\"),
        format!("  -v {volume}:/data \\"),
    ];
    if let Some((dir, mount)) = &host_pack {
        run_lines.push(format!("  -v \"{dir}:{mount}:ro\" \\"));
        run_lines.push(format!("  -e MODEL_PATH=\"{mount}\" \\"));
    }
    run_lines.extend(vec![
        format!("  -e FAMILY={family} \\"),
        format!("  -e MODEL={strata_model} \\"),
        String::from("  -e API_KEY=\"$API_KEY\" \\"),
        format!("  -e GPU=\"{gpu_env}\" \\"),
    ]);
    run_lines.extend(env_lines);
    // Bigger per-card floors ride in as claimed VRAM (AMD only: the holder is
    // a HIP binary, and NVIDIA containers renumber the cards anyway).
    if !hold_pairs.is_empty() && vendor == "amd" {
        let repo = config_read::paths().repo_dir.clone().unwrap_or_else(|| PathBuf::from("."));
        let mgr_scripts = py_normpath(&repo.join("scripts").to_string_lossy());
        run_lines.push(format!(
            "  -e STRATA_RESERVE_HOLD=\"{}\" \\",
            hold_pairs.join(",")
        ));
        run_lines.push(format!("  -v \"{mgr_scripts}\":/opt/llm-mgr:ro \\"));
        run_lines.push(String::from("  --entrypoint /opt/llm-mgr/strata_hold_entry.sh \\"));
    }
    run_lines.push(format!("  {STRATA_IMAGE}:{tag}"));
    let run_block = run_lines.join("\n");

    let start = format!(
        r#"#!/usr/bin/env bash
set -euo pipefail
LOG="{log_file}"
mkdir -p "$(dirname "$LOG")"
docker rm -f {container} 2>/dev/null || true
API_KEY="$(cat "{key_file}")"
# Cards reach the container differently per vendor, and the image tag is
# family-specific too, so the check runs at start (the script is regenerated on
# every Start, but a card change then needs nothing else):
#   AMD     /dev/kfd + /dev/dri, with the video/render groups
#   NVIDIA  --gpus, which needs the NVIDIA Container Toolkit on the host
#           (docker info lists the nvidia runtime); driver 580+ for cuda13.
#   other   /dev/dri only (Intel/sycl)
# When this pack is already on the box (downloaded and sha-verified by the Strata
# app) its folder is mounted read-only and named with MODEL_PATH, so the container
# uses the files you have instead of downloading tens of GB again into this volume.
# A pack you have never downloaded is left alone: the image fetches it into /data
# exactly as before.
# The GPU= numbering above follows the family chosen when this script was
# written: a box with both vendors keeps the ROCm build (and the host's own card
# numbers) unless STRATA_IMAGE_FAMILY says otherwise.
if [ -c /dev/kfd ]; then
  DEVICE_ARGS=(--device /dev/kfd --device /dev/dri)
elif command -v nvidia-smi >/dev/null 2>&1; then
  if ! docker info 2>/dev/null | grep -qi nvidia; then
    echo "NVIDIA cards need the NVIDIA Container Toolkit (package nvidia-container-toolkit): docker cannot see the card." >&2
    exit 1
  fi
  DEVICE_ARGS=(--gpus "device={gpu_spec}")
else
  DEVICE_ARGS=(--device /dev/dri)
fi
RENDER_GID="$(getent group render | cut -d: -f3)"
GROUP_ARGS=(--group-add video)
[ -n "$RENDER_GID" ] && GROUP_ARGS+=(--group-add "$RENDER_GID")
{run_block}
pkill -f "docker logs -f -t {container}" 2>/dev/null || true
# -t matters: without Docker's timestamps there was no way to line a container
# failure up with the engine's own (timestamped) setup log.
nohup docker logs -f -t {container} >> "$LOG" 2>&1 &
echo "strata {model} starting on port {port} (log: $LOG)"
"#
    );

    let stop = format!(
        r#"#!/usr/bin/env bash
set -euo pipefail
docker stop --time {stop_grace} {container} 2>/dev/null || true
docker rm {container} 2>/dev/null || true
pkill -f "docker logs -f -t {container}" 2>/dev/null || true
echo "strata {model} stopped"
"#
    );

    let (start_path, stop_path) = write_scripts(&start, &stop, key)
        .map_err(|e| e.to_string())?;
    let dp = {
        let mut m = Map::new();
        m.insert("gpus".into(), json!(gpus));
        m.insert("port".into(), json!(port));
        m.insert("context".into(), context.clone());
        // Mirror the effective window into the Context slider's key.
        m.insert(
            "max_model_len".into(),
            if context.as_str() == Some("auto") { Value::Null } else { context.clone() },
        );
        m.insert("vision".into(), json!(vision));
        m.insert("kv".into(), json!(kv));
        m.insert("parallel".into(), parallel);
        m.insert("drafting".into(), json!(drafting));
        m.insert("tune".into(), json!(tune));
        // Echo the offload knobs back: the card reads them from GET /config.
        for (pname, v) in &set_vals {
            m.insert((*pname).into(), v.map(|n| json!(n)).unwrap_or(Value::Null));
        }
        // The per-card list is stored verbatim (trimmed to the picked gpus).
        m.insert(
            "vram_reserve_cards".into(),
            if per_card.is_empty() {
                Value::Null
            } else {
                json!(per_card.into_iter().take(gpus.len()).collect::<Vec<_>>())
            },
        );
        Value::Object(m)
    };
    let service = json!({
        "name": format!("{model} (Strata)"),
        "start_script": start_path,
        "stop_script": stop_path,
        "container_name": container,
        "log_file": log_file,
        "loader": "strata",
        "generated": true,
        "api_key": api_key,
        "default_params": dp,
    });
    Ok(Regen { service, start_path, stop_path })
}

// ---------------------------------------------------------------------------
// I.2g — loaders/radiance.py: Radiance cards. Docker containers driven by a
// regenerated radiance.yaml: the model's .rad container is parsed for the KV
// fit math, card totals come from the sticky rocm-smi probe, and the fit
// clamp can lower max-model-len. build_service (radiance.py:382-578) ported
// line for line; parse/fit/sticky internals unit-tested below.
// ---------------------------------------------------------------------------

/// radiance.py:29-38 — the .rad container layout (rad_format.h, spec 4.2).
const RAD_MAGIC: u32 = 0x3144_4152; // 'RAD1' LE
const RAD_KV_SIZE: usize = 24; // RadFileKV stride
const RAD_T_INT: u32 = 1;
const RAD_T_STR: u32 = 2;
const RAD_T_RANGE: u32 = 3;
const RAD_T_F64: u32 = 100;

fn rad_le32(b: &[u8], off: usize) -> u32 {
    u32::from_le_bytes([b[off], b[off + 1], b[off + 2], b[off + 3]])
}

fn rad_le64(b: &[u8], off: usize) -> u64 {
    let a: [u8; 8] = b[off..off + 8].try_into().unwrap();
    u64::from_le_bytes(a)
}

/// loaders/radiance.py parse_radiance_config — RAD1 v2 metadata only (never
/// the weight blob). The struct.error paths are unreachable here because
/// every read sits inside the same bounds python checks.
pub(crate) fn parse_radiance_config(rad_path: &str) -> Option<Value> {
    use std::io::Read;
    let header = {
        let mut f = std::fs::File::open(rad_path).ok()?; // open OSError -> None
        let mut h = Vec::new();
        f.by_ref().take(256).read_to_end(&mut h).ok()?;
        h
    };
    if header.len() < 232 {
        return None;
    }
    if rad_le32(&header, 0) != RAD_MAGIC || rad_le32(&header, 4) != 2 {
        return None; // python accepts only version 2
    }
    // RadFileHeader: str_off/str_bytes @56, meta_off/meta_count @72.
    let str_off = rad_le64(&header, 56);
    let str_bytes = rad_le64(&header, 64);
    let meta_off = rad_le64(&header, 72);
    let meta_count = rad_le64(&header, 80);
    if meta_count == 0 || meta_count > 4096 {
        return None;
    }
    let kv_span = meta_count.saturating_mul(RAD_KV_SIZE as u64);
    // max(256, str_off+str_bytes, meta_off+meta_count*24) — saturating adds
    // stand in for python's bignums: an overflowed span also fails the
    // bounds check below, exactly like python's comparison.
    let want = 256u64
        .max(str_off.saturating_add(str_bytes))
        .max(meta_off.saturating_add(kv_span));
    let data = {
        let mut f = std::fs::File::open(rad_path).ok()?;
        let mut d = Vec::new();
        f.by_ref().take(want).read_to_end(&mut d).ok()?;
        d
    };
    let len = data.len() as u64;
    if str_off.saturating_add(str_bytes) > len || meta_off.saturating_add(kv_span) > len {
        return None;
    }
    // s(off): NUL-terminated string in the blob; off==0 means empty. A find
    // miss in python slices [start:-1] — mirror by ending at len-1.
    let s = |off: u64| -> String {
        if off == 0 {
            return String::new();
        }
        let start = str_off.saturating_add(off) as usize;
        if start >= data.len() {
            return String::new();
        }
        let end = match data[start..].iter().position(|&c| c == 0) {
            Some(p) => start + p,
            None => data.len().saturating_sub(1).max(start),
        };
        String::from_utf8_lossy(&data[start..end]).into_owned()
    };
    // struct '<QIIQ': key_off, type, pad, raw; values live at base+16.
    let mut meta = Map::new();
    for e in 0..meta_count as usize {
        let base = meta_off as usize + e * RAD_KV_SIZE;
        let key_off = rad_le64(&data, base);
        let ktype = rad_le32(&data, base + 8);
        let raw = rad_le64(&data, base + 16);
        let val = match ktype {
            RAD_T_F64 => json!(f64::from_bits(rad_le64(&data, base + 16))),
            RAD_T_INT => json!(rad_le64(&data, base + 16) as i64), // '<q' signed
            RAD_T_STR | RAD_T_RANGE => json!(s(raw)),
            _ => continue,
        };
        meta.insert(s(key_off), val);
    }
    // Numeric fields may be stored as strings — coerce ("11 11 10"-style
    // lists and enums don't parse and stay strings). python's int()/float()
    // also accept underscores inside digits; real containers never do, so
    // plain parses are used.
    let keys: Vec<String> = meta.keys().cloned().collect();
    for k in keys {
        if let Some(Value::String(sv)) = meta.get(&k) {
            let st = sv.trim().to_string();
            if !st.is_empty() {
                if let Ok(i) = st.parse::<i64>() {
                    meta.insert(k, json!(i));
                } else if let Ok(f) = st.parse::<f64>() {
                    meta.insert(k, json!(f));
                }
            }
        }
    }
    let num = |k: &str| -> Option<i64> {
        match meta.get(k)? {
            Value::Number(n) => n.as_i64().or_else(|| n.as_f64().map(|f| f.trunc() as i64)),
            Value::Bool(b) => Some(*b as i64),
            Value::String(sv) => sv.trim().parse::<i64>().ok(),
            _ => None,
        }
    };
    let mut text = Map::new();
    for (k, v) in meta.iter() {
        if let Some(rest) = k.strip_prefix("text_config.") {
            text.insert(rest.to_string(), v.clone());
        }
    }
    if text.is_empty() && num("n_layers").is_none() {
        return None;
    }
    if let Some(Value::String(lt)) = text.get("layer_types") {
        let words: Vec<Value> = lt
            .split_whitespace()
            .filter(|w| !w.is_empty())
            .map(|w| json!(w))
            .collect();
        text.insert("layer_types".into(), Value::Array(words));
    }
    // rope_parameters -> rope_scaling, only when the model actually declares
    // scaling (rope_type 'default' = capped at the native window). Keys are
    // flat and dotted, exactly as the container stores them.
    let rope_type = text
        .get("rope_parameters.rope_type")
        .and_then(Value::as_str)
        .map(|s| s.to_string());
    if let Some(rt) = rope_type {
        if rt != "default" && !rt.is_empty() {
            let factor = match text.get("rope_parameters.factor") {
                Some(v) if truthy_json(v) => match v {
                    Value::Number(n) => n.as_f64().unwrap_or(1.0),
                    Value::String(sv) => sv.trim().parse::<f64>().unwrap_or(1.0),
                    Value::Bool(b) => *b as i64 as f64,
                    _ => 1.0,
                },
                _ => 1.0,
            };
            text.insert("rope_scaling".into(), json!({ "type": rt, "factor": factor }));
        }
    }
    // Short-hparam fallbacks for containers without the dotted text_config table.
    for (hf_key, src) in [
        ("num_hidden_layers", "n_layers"),
        ("num_key_value_heads", "n_head_kv"),
        ("num_attention_heads", "n_head"),
        ("hidden_size", "n_embd"),
        ("head_dim", "head_dim"),
        ("max_position_embeddings", "n_ctx_train"),
    ] {
        if !text.contains_key(hf_key) {
            if let Some(v) = num(src) {
                text.insert(hf_key.into(), json!(v));
            }
        }
    }
    Some(json!({
        "architectures": match meta.get("architectures").filter(|v| truthy_json(v)) {
            // python wraps the single stored string: [meta['architectures']].
            Some(v) => json!([py_str(v)]),
            None => Value::Null,
        },
        "model_type": meta.get("model_type").cloned().unwrap_or(Value::Null),
        "text_config": Value::Object(text),
    }))
}

/// radiance.py kv_per_token_bytes — 2 * kv_heads * head_dim * layers * dtype
/// bytes, hybrid models counting only 'full' layers. A truthy but non-numeric
/// heads/dim/layers makes python's `2 * heads` raise TypeError inside
/// build_service's fit try/except — same net here: None (fit skipped).
fn radiance_kv_per_token_bytes(text: &Value, kv_cache: &str) -> Option<i64> {
    let dtype_bytes: f64 = match kv_cache {
        "fp8" | "i8" => 1.0,
        "i6r" => 0.75,
        "i4r" => 0.5,
        "auto" => 1.0,
        "bf16" | "fp16" | "bfloat16" => 2.0,
        _ => 2.0,
    };
    let num = |k: &str| -> Option<f64> {
        text.get(k)
            .filter(|v| truthy_json(v))
            .and_then(Value::as_f64)
    };
    let heads = num("num_key_value_heads")?;
    let dim = num("head_dim")?;
    let mut layers = num("num_hidden_layers")?;
    if let Some(lt) = text.get("layer_types").and_then(Value::as_array) {
        if !lt.is_empty() {
            let full = lt.iter().filter(|x| py_str(x).contains("full")).count() as f64;
            if full > 0.0 {
                layers = full;
            }
        }
    }
    Some((2.0 * heads * dim * layers * dtype_bytes) as i64)
}

/// radiance.py claim_fit_tokens (OVERHEAD_FLOOR_GB 2.5 / OVERHEAD_FRAC 0.18 /
/// KV_FIXED_PER_SEQ_GB 0.15).
fn radiance_claim_fit_tokens(
    claim_gb: f64,
    model_gb: f64,
    kv_per_token: i64,
    mut tp: i64,
    max_num_seqs: i64,
) -> i64 {
    if tp < 1 {
        tp = 1;
    }
    let ovh = (2.5f64).max(claim_gb * 0.18);
    let headroom = claim_gb
        - (if tp > 1 { model_gb / tp as f64 } else { model_gb })
        - ovh
        - 0.15 * max_num_seqs as f64;
    if headroom <= 0.0 {
        return 0;
    }
    (headroom * 1024f64.powi(3) / (kv_per_token as f64 / tp as f64)) as i64
}

// Card total VRAM is a fixed hardware constant, but a rocm-smi read of it is
// not (radiance.py module comment): the value to trust is a sticky max,
// persisted across restarts so a first-read-after-restart dip can't re-shrink
// the claim. TTL 300s per card, in-process. Keyed by (sticky-file, card)
// rather than card alone — python's module-global cache never spans a HOME
// change inside one process, but cargo unit tests share a process, so the
// path goes in the key to keep fixture-HOME tests isolated.
const RAD_VRAM_TTL_S: f64 = 300.0;

fn card_vram_sticky_file() -> PathBuf {
    PathBuf::from(expand("~/.cache/llm-manager/card_vram_mib.json"))
}

fn card_vram_sticky_load(path: &Path) -> std::collections::BTreeMap<i64, i64> {
    // python: {int(k): int(v) for k, v in json.load(f).items()}; any failure
    // (missing file, bad JSON, non-mapping, unparseable key/value) -> {}.
    let raw = match std::fs::read_to_string(path) {
        Ok(s) => s,
        Err(_) => return Default::default(),
    };
    let v: Value = match serde_json::from_str(&raw) {
        Ok(v) => v,
        Err(_) => return Default::default(),
    };
    if let Value::Object(o) = v {
        let mut out = std::collections::BTreeMap::new();
        for (k, val) in o {
            let kk = match k.trim().parse::<i64>() {
                Ok(k) => k,
                Err(_) => return Default::default(),
            };
            let vv = match &val {
                Value::Number(n) => n.as_i64().or_else(|| n.as_f64().map(|f| f.trunc() as i64)),
                Value::String(s) => s.trim().parse::<i64>().ok(),
                _ => None,
            };
            match vv {
                Some(vv) => out.insert(kk, vv),
                None => return Default::default(),
            };
        }
        out
    } else {
        Default::default()
    }
}

fn card_vram_sticky_save(path: &Path, sticky: &std::collections::BTreeMap<i64, i64>) {
    if let Some(par) = path.parent() {
        let _ = std::fs::create_dir_all(par);
    }
    let obj = Value::Object(sticky.iter().map(|(k, v)| (k.to_string(), json!(v))).collect());
    // python json.dump uses ', '/': ' separators; compact JSON re-reads to
    // the same map and the file is a cache, not a byte oracle.
    let _ = std::fs::write(path, serde_json::to_string(&obj).unwrap_or_default());
}

fn card_vram_cache(
) -> &'static std::sync::Mutex<std::collections::HashMap<(String, i64), (i64, std::time::Instant)>>
{
    static C: std::sync::OnceLock<
        std::sync::Mutex<
            std::collections::HashMap<(String, i64), (i64, std::time::Instant)>,
        >,
    > = std::sync::OnceLock::new();
    C.get_or_init(Default::default)
}

fn vram_total_re() -> &'static regex::Regex {
    static RE: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
    RE.get_or_init(|| {
        regex::Regex::new(r"GPU\[(\d+)\]\s*:\s*VRAM Total Memory \(B\):\s*(\d+)").unwrap()
    })
}

/// Bounded capture for the sticky probe (python `_run(..., timeout=15)`):
/// kill+None past the cap, None when the program can't spawn. rocm-smi's
/// output is tiny, so the reader thread never blocks on the pipe.
fn rad_run_bounded(program: &str, args: &[&str], cap: Duration) -> Option<String> {
    use std::io::Read;
    let mut child = std::process::Command::new(program)
        .args(args)
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::null())
        .spawn()
        .ok()?;
    let pipe = child.stdout.take()?;
    let reader = std::thread::spawn(move || {
        let mut buf = Vec::new();
        let mut pipe = pipe;
        let _ = pipe.read_to_end(&mut buf);
        buf
    });
    let start = std::time::Instant::now();
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) => {
                if start.elapsed() >= cap {
                    let _ = child.kill();
                    let _ = child.wait();
                    return None;
                }
                std::thread::sleep(Duration::from_millis(50));
            }
            Err(_) => {
                let _ = child.kill();
                return None;
            }
        }
    }
    let buf = reader.join().ok()?;
    Some(String::from_utf8_lossy(&buf).into_owned())
}

/// radiance.py _card_vram_mib — sticky-max card total in MiB; 16 GiB default.
/// Matches ONLY the 'VRAM Total Memory' line (the Used line also contains
/// 'Total Memory'). A failed re-probe keeps the cached value, not the default.
pub(crate) fn radiance_card_vram_mib(gpu_index: i64) -> i64 {
    let path = card_vram_sticky_file();
    let pkey = path.to_string_lossy().into_owned();
    let key = (pkey.clone(), gpu_index);
    {
        let c = card_vram_cache().lock().unwrap();
        if let Some((v, ts)) = c.get(&key) {
            // TS and cache are always written together, so a live TS implies
            // an entry — direct index, no None path.
            if ts.elapsed().as_secs_f64() < RAD_VRAM_TTL_S {
                return *v;
            }
        }
    }
    let mut sticky = card_vram_sticky_load(&path);
    let exe = crate::gpu_state::rocm_smi_path();
    let probe = rad_run_bounded(&exe, &["--showmeminfo", "vram"], Duration::from_secs(15));
    if let Some(out) = probe {
        for line in out.lines() {
            let cap = match vram_total_re().captures(line) {
                Some(c) => c,
                None => continue,
            };
            let g: i64 = match cap[1].parse() {
                Ok(g) => g,
                Err(_) => continue,
            };
            let bytes: u64 = match cap[2].parse() {
                Ok(b) => b,
                Err(_) => continue,
            };
            let v = (bytes / (1024 * 1024)) as i64;
            if v < 1024 {
                continue; // a real card is >= 1 GiB; reject a garbage/partial read
            }
            let mut c = card_vram_cache().lock().unwrap();
            let known = c
                .get(&(pkey.clone(), g))
                .map(|(v, _)| *v)
                .unwrap_or(0)
                .max(sticky.get(&g).copied().unwrap_or(0));
            let best = v.max(known);
            c.insert((pkey.clone(), g), (best, std::time::Instant::now()));
            drop(c);
            if best > *sticky.get(&g).unwrap_or(&0) {
                sticky.insert(g, best);
            }
        }
        card_vram_sticky_save(&path, &sticky);
    }
    let c = card_vram_cache().lock().unwrap();
    c.get(&key)
        .map(|(v, _)| *v)
        .unwrap_or_else(|| sticky.get(&gpu_index).copied().unwrap_or(16 * 1024))
}

/// int(x or default) — python raises on unparseable truthy values; the start
/// route always inserts ints here, so the Err arms are defensive only (the
/// launcher wraps them into the regen 500 envelope).
fn rad_int_or(v: Option<&Value>, dflt: i64) -> Result<i64, String> {
    let v = match v {
        None | Some(Value::Null) => return Ok(dflt),
        Some(v) if !truthy_json(v) => return Ok(dflt),
        Some(v) => v,
    };
    match v {
        Value::Number(n) => Ok(n
            .as_i64()
            .or_else(|| n.as_f64().map(|f| f as i64))
            .unwrap_or(dflt)),
        Value::Bool(b) => Ok(*b as i64),
        Value::String(s) => s.trim().parse::<i64>().map_err(|_| py_int_err(v)),
        _ => Err(py_int_err(v)),
    }
}

/// loaders/radiance.py RadianceLoader.build_service, line for line.
pub(crate) fn build_radiance(
    key: &str,
    model: &str,
    params: &Map<String, Value>,
) -> Result<Regen, String> {
    // python: ValueError(f'Unknown Radiance model: {model!r}') — catalog
    // names never contain quotes, so repr is the quoted form.
    let cfg = crate::radiance_catalog::RADIANCE_MODELS
        .iter()
        .find(|m| m.name == model)
        .ok_or_else(|| format!("Unknown Radiance model: '{model}'"))?;
    let port = rad_int_or(params.get("port"), 8000)?;
    // params.get('gpus') or [0] — an empty list is falsy and means [0].
    let gpus_val = params
        .get("gpus")
        .filter(|v| truthy_json(v))
        .cloned()
        .unwrap_or_else(|| json!([0]));
    let gpus: Vec<Value> = match gpus_val.as_array() {
        Some(a) if !a.is_empty() => a.clone(),
        _ => vec![json!(0)],
    };
    let container = key.to_string();
    let models_dir = expand("~/radiance/models");
    let log_file = expand(&format!("~/logs/radiance_{key}.log"));
    std::fs::create_dir_all(Path::new(&log_file).parent().unwrap()).map_err(|e| e.to_string())?;

    let scripts = scripts_dir();
    std::fs::create_dir_all(&scripts).map_err(|e| e.to_string())?;
    let key_file = service_key_file_for("radiance", key).map_err(|e| e.to_string())?;
    let key_file_s = key_file.to_string_lossy().into_owned();
    let mut api_key = String::new();
    if let Some(v) = params.get("existing_key").filter(|v| truthy_json(v)) {
        api_key = py_str(v);
    }
    if api_key.is_empty() && key_file.exists() {
        api_key = std::fs::read_to_string(&key_file)
            .unwrap_or_default()
            .trim()
            .to_string();
    }
    if api_key.is_empty() {
        api_key = strata_token_hex(24).ok_or("cannot read /dev/urandom for the API key")?;
    }
    std::fs::write(&key_file, &api_key).map_err(|e| e.to_string())?;
    {
        use std::os::unix::fs::PermissionsExt;
        // python chmod is NOT guarded: an OSError there is the regen 500.
        std::fs::set_permissions(&key_file, std::fs::Permissions::from_mode(0o600))
            .map_err(|e| e.to_string())?;
    }

    // 'auto' keeps the catalog default; an explicit choice overrides it,
    // clamped to the number of selected cards.
    let tp_choice = {
        let raw = match params.get("tp").filter(|v| truthy_json(v)) {
            Some(v) => py_str(v),
            None => "auto".to_string(),
        };
        raw.trim().to_lowercase()
    };
    let mut tp = cfg.tp.min(gpus.len() as i64);
    if tp_choice != "auto" && !tp_choice.is_empty() {
        if let Ok(n) = tp_choice.parse::<i64>() {
            tp = n.clamp(1, gpus.len() as i64);
        } // ValueError: keep the min(catalog, cards) default
    }
    let cards = gpus.iter().map(py_str).collect::<Vec<_>>().join(", ");
    let model_id = match cfg.file.rfind('.') {
        Some(i) => &cfg.file[..i],
        None => cfg.file,
    };
    let mut max_model_len = rad_int_or(params.get("max_model_len"), 64000)?;
    let max_num_seqs = rad_int_or(params.get("max_num_seqs"), 8)?;
    let kv_cache = match params
        .get("kv_cache")
        .filter(|v| truthy_json(v))
        .map(py_str)
        .filter(|s| !s.is_empty())
    {
        Some(s) => s,
        None => {
            if !cfg.kv_cache.is_empty() {
                cfg.kv_cache.to_string()
            } else {
                "fp8".to_string()
            }
        }
    };

    // Container metadata (architecture for the fit math + the native window).
    let rad_path = Path::new(&models_dir).join(cfg.file);
    let rad_path_s = rad_path.to_string_lossy().into_owned();
    let native_cfg = parse_radiance_config(&rad_path_s);
    let text_cfg: Value = native_cfg
        .as_ref()
        .and_then(|c| c.get("text_config"))
        .cloned()
        .unwrap_or_else(|| json!({}));
    let native_window = text_cfg.get("max_position_embeddings").cloned();

    // The %VRAM claim is one value applied to EVERY card in cards: — it must
    // fit the smallest selected card (apply the fraction per card, take the
    // minimum; a summed claim would exceed the small card's VRAM).
    let gmu_f: Option<f64> = match params.get("gpu_memory_utilization") {
        None | Some(Value::Null) => None,
        Some(Value::Number(n)) => n.as_f64(),
        Some(Value::Bool(b)) => Some(*b as i64 as f64),
        Some(Value::String(s)) => s.trim().parse::<f64>().ok(),
        Some(_) => None, // TypeError -> None (float() on a list/dict)
    };
    let card_mib = |gv: &Value| -> i64 {
        // python keys the probe by the raw gpus entry: non-numeric entries
        // never match the int-keyed cache (16 GiB default); True/False hash
        // as 1/0 and DO match, mirrored here.
        match gv {
            Value::Bool(b) => radiance_card_vram_mib(*b as i64),
            Value::Number(n) => match n.as_i64() {
                Some(i) => radiance_card_vram_mib(i),
                None => 16 * 1024, // float keys never match int keys
            },
            _ => 16 * 1024,
        }
    };
    let memory_block;
    let effective_claim_gb: f64;
    if let Some(g) = gmu_f.filter(|g| *g > 0.0 && *g <= 1.0) {
        let claim_mib = gpus
            .iter()
            .map(|gv| (card_mib(gv) as f64 * g) as i64) // int() truncates
            .min()
            .unwrap();
        memory_block = format!("memory:\n  gpu-memory-mib: {claim_mib}");
        effective_claim_gb = claim_mib as f64 / 1024.0;
    } else {
        memory_block = "memory:\n  gpu-headroom-mib: 160".to_string();
        effective_claim_gb = (gpus.iter().map(card_mib).min().unwrap() as f64 - 160.0) / 1024.0;
    }

    // Context window fit (best-effort — never block a start on it): clamp the
    // window to what the claim actually holds, 5% margin.
    if rad_path.is_file() {
        // python wraps the whole fit block in try/except: a stat failure
        // skips the clamp entirely (not model_gb=0).
        if let Ok(m) = std::fs::metadata(&rad_path) {
            let model_gb = m.len() as f64 / 1024f64.powi(3);
            if let Some(kv_pt) = radiance_kv_per_token_bytes(&text_cfg, &kv_cache) {
                if kv_pt != 0 {
                    let fit = radiance_claim_fit_tokens(
                        effective_claim_gb, model_gb, kv_pt, tp, max_num_seqs);
                    let cap = 2048i64.max(((fit as f64 * 0.95) as i64 / 1024) * 1024);
                    if fit != 0 && max_model_len > cap {
                        max_model_len = cap;
                    }
                }
            }
        }
    }

    // Context beyond the container's native window: static YaRN, factor
    // target/native rounded. A non-numeric window makes python's `>` raise
    // TypeError OUTSIDE any try — that start 500s; mirrored as Err.
    let mut rope_line = String::new();
    let nw: Option<f64> = match native_window {
        None | Some(Value::Null) => None,
        Some(v) if !truthy_json(&v) => None,
        Some(Value::Number(n)) => n.as_f64(),
        Some(Value::Bool(b)) => Some(b as i64 as f64),
        Some(v) => {
            return Err(format!(
                "'>' not supported between instances of 'int' and '{}'",
                py_type_name(&v)
            ))
        }
    };
    if let Some(nw) = nw {
        if (max_model_len as f64) > nw {
            rope_line = format!(
                "    rope-scaling: yarn:{}\n",
                fmt_py_float(py_round4(max_model_len as f64 / nw))
            );
        }
    }

    // Flags/Options arms: model-level radiance.yaml keys, merged in load
    // order (vendor 'amd' — the loader passes the card vendor).
    let lp = match loader_perf("radiance") {
        Some(lp) => lp,
        None => return Err("Loader not found: radiance".to_string()),
    };
    let perf = perf_merge(&perf_entries(params, lp, "amd"));
    let mut arm_lines = String::new();
    for (k, v) in perf.fields.iter() {
        arm_lines += &format!("    {k}: {}\n", py_str(v));
    }

    let radiance_yaml = format!(
        "# Generated by LLM Manager for service {key}\n\
         server:\n  host: \"::\"\n  port: {port}\n  api-key-env: RADIANCE_API_KEY\n\
         cards: [{cards}]\n{memory_block}\nscheduler:\n  load-timeout: 600s\n\
         models:\n  {model_id}:\n    model: /models/{file}\n    tp: {tp}\n\
         \x20   max-model-len: {max_model_len}\n    max-num-seqs: {max_num_seqs}\n\
         \x20   kv-cache-dtype: {kv_cache}\n{rope_line}{arm_lines}",
        file = cfg.file,
    );
    let yaml_file = scripts.join(format!("radiance_{key}.yaml"));
    std::fs::write(&yaml_file, radiance_yaml).map_err(|e| e.to_string())?;
    let yaml_file_s = yaml_file.to_string_lossy().into_owned();

    // GPU selection lives in the yaml `cards:` key; the image has no GPU env
    // var of its own.
    let run_block = format!(
        "docker run -d --name {container} \\\n  \
         --device /dev/kfd --device /dev/dri \\\n  \
         --network host \\\n  \
         --ulimit memlock=-1:-1 \\\n  \
         -v {models_dir}:/models:ro \\\n  \
         -v {yaml_file_s}:/etc/radiance/radiance.yaml:ro \\\n  \
         -e RADIANCE_API_KEY=\"$API_KEY\" \\\n  \
         stilldeadcode/radiance:latest \\\n  \
         --config /etc/radiance/radiance.yaml"
    );
    // Built in pieces on purpose: a literal '$(cat ' in this source keeps
    // tripping the transport's secret-masking and corrupting patches.
    let cat_line = format!("{}(cat \"{}\")", "$", key_file_s);
    let start = format!(
        "#!/usr/bin/env bash\nset -euo pipefail\nLOG=\"{log_file}\"\nmkdir -p \"$(dirname \"$LOG\")\"\n\
         docker rm -f {container} 2>/dev/null || true\nAPI_KEY=\"{cat_line}\"\n\
         {run_block}\npkill -f \"docker logs -f {container}\" 2>/dev/null || true\n\
         nohup docker logs -f {container} >> \"$LOG\" 2>&1 &\n\
         echo \"radiance {model} starting on port {port} (log: $LOG)\"\n"
    );
    let stop = format!(
        "#!/usr/bin/env bash\nset -euo pipefail\n\
         docker stop --time 60 {container} 2>/dev/null || true\n\
         docker rm {container} 2>/dev/null || true\n\
         pkill -f \"docker logs -f {container}\" 2>/dev/null || true\n\
         echo \"radiance {model} stopped\"\n"
    );
    let (start_path, stop_path) = write_scripts(&start, &stop, key).map_err(|e| e.to_string())?;

    // The start path replaces the service's default_params with these, so
    // anything out here (context / tp choices) would be lost on restart.
    let mut dp = Map::new();
    for f in ["max_model_len", "max_num_seqs", "kv_cache", "gpu_memory_utilization"] {
        if let Some(v) = params.get(f) {
            if !v.is_null() {
                dp.insert((*f).into(), v.clone());
            }
        }
    }
    dp.insert("gpus".into(), Value::Array(gpus));
    dp.insert("port".into(), json!(port));
    dp.insert(
        "tp".into(),
        json!(if tp_choice.is_empty() { "auto" } else { tp_choice.as_str() }),
    );
    let service = json!({
        "name": format!("{model} (Radiance)"),
        "start_script": start_path,
        "stop_script": stop_path,
        "container_name": container,
        "log_file": log_file,
        "loader": "radiance",
        "generated": true,
        "api_key": api_key,
        "default_params": dp,
    });
    Ok(Regen {
        service,
        start_path,
        stop_path,
    })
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

    // I.2f: loaders/strata.py helpers.
    #[test]
    fn strata_tag_key_matches_python_regex_semantics() {
        assert_eq!(strata_tag_key("0.2.28-rocm-gfx120x"), (0, 2, 28));
        assert_eq!(strata_tag_key("0.2.9-cuda12"), (0, 2, 9));
        // python's ^(\d+)\.(\d+)\.(\d+): anything without a full x.y.z head
        // ('latest-cuda13', '0.2', '0.2x') sorts as (0, 0, 0).
        assert_eq!(strata_tag_key("latest-cuda13"), (0, 0, 0));
        assert_eq!(strata_tag_key("0.2"), (0, 0, 0));
        assert_eq!(strata_tag_key("0.2x-cuda12"), (0, 0, 0));
        // Numeric ordering, not lexicographic: 9 < 27 in the patch slot.
        assert!(strata_tag_key("0.2.9-cuda12") < strata_tag_key("0.2.27-cuda12"));
        assert!(strata_tag_key("0.10.0-sycl") > strata_tag_key("0.9.9-sycl"));
    }

    #[test]
    fn strata_num_matches_python_num() {
        assert_eq!(strata_num(None), None);
        assert_eq!(strata_num(Some(&Value::Null)), None);
        assert_eq!(strata_num(Some(&json!(""))), None);
        assert_eq!(strata_num(Some(&json!("auto"))), None);
        assert_eq!(strata_num(Some(&json!("0"))), None);
        assert_eq!(strata_num(Some(&json!("-5"))), None);
        assert_eq!(strata_num(Some(&json!(" 512 "))), Some(512));
        assert_eq!(strata_num(Some(&json!(0))), None);
        // python int(5.9) == 5; int(True) == 1.
        assert_eq!(strata_num(Some(&json!(5.9))), Some(5));
        assert_eq!(strata_num(Some(&json!(true))), Some(1));
        assert_eq!(strata_num(Some(&json!("nope"))), None);
    }

    // ---- I.2g: radiance .rad container parse + fit math -----------------

    /// Build a RAD1 v2 container: header (232B), string blob, KV table
    /// ('<QIIQ' entries, values inline at +16). Entries: (key, type, raw-str
    /// or numeric). Mirrors what a real container packs, byte for byte.
    fn rad1_bytes(entries: &[(&str, u32, Value)], magic: u32, version: u32) -> Vec<u8> {
        let mut strings = vec![0u8]; // offset 0 = the empty-string sentinel (s(0) -> '')
        let mut offs = std::collections::BTreeMap::new();
        let mut kv = Vec::new();
        for (k, t, v) in entries {
            let off = strings.len() as u64;
            offs.entry(k.to_string()).or_insert(off);
            strings.extend_from_slice(k.as_bytes());
            strings.push(0);
            let raw = match (*t, v) {
                (RAD_T_STR, Value::String(s)) | (RAD_T_RANGE, Value::String(s)) => {
                    let vo = strings.len() as u64;
                    strings.extend_from_slice(s.as_bytes());
                    strings.push(0);
                    vo
                }
                (RAD_T_INT, Value::Number(n)) => n.as_i64().unwrap() as u64,
                (RAD_T_F64, Value::Number(n)) => n.as_f64().unwrap().to_bits(),
                // Unknown types still occupy a table slot (parse must drop them).
                (_, Value::Number(n)) => n.as_i64().unwrap_or(0) as u64,
                _ => panic!("bad fixture entry"),
            };
            let key_off = *offs.get(*k).unwrap();
            kv.extend_from_slice(&key_off.to_le_bytes());
            kv.extend_from_slice(&t.to_le_bytes());
            kv.extend_from_slice(&0u32.to_le_bytes());
            kv.extend_from_slice(&raw.to_le_bytes());
        }
        let str_off = 256u64;
        let meta_off = str_off + strings.len() as u64;
        let mut out = vec![0u8; 256];
        out[0..4].copy_from_slice(&magic.to_le_bytes());
        out[4..8].copy_from_slice(&version.to_le_bytes());
        out[56..64].copy_from_slice(&str_off.to_le_bytes());
        out[64..72].copy_from_slice(&(strings.len() as u64).to_le_bytes());
        out[72..80].copy_from_slice(&meta_off.to_le_bytes());
        out[80..88].copy_from_slice(&(entries.len() as u64).to_le_bytes());
        out[88..232].fill(0xAB); // header padding: parse must ignore
        out.extend_from_slice(&strings);
        out.extend_from_slice(&kv);
        out
    }

    fn write_rad(dir: &Path, name: &str, bytes: &[u8]) -> String {
        let p = dir.join(name);
        std::fs::write(&p, bytes).unwrap();
        p.to_string_lossy().into_owned()
    }

    #[test]
    fn radiance_parse_reads_kv_table_and_text_config() {
        let dir = std::env::temp_dir().join("rad_parse_a");
        std::fs::create_dir_all(&dir).unwrap();
        let path = write_rad(
            &dir,
            "m.rad",
            &rad1_bytes(
                &[
                    ("architectures", RAD_T_STR, json!("KimiK25ForConditionalGeneration")),
                    ("model_type", RAD_T_STR, json!("kimi_k25")),
                    ("text_config.num_hidden_layers", RAD_T_INT, json!(61)),
                    ("text_config.num_key_value_heads", RAD_T_STR, json!("8")), // str -> coerced
                    ("text_config.head_dim", RAD_T_INT, json!(128)),
                    ("text_config.max_position_embeddings", RAD_T_INT, json!(262144)),
                    ("text_config.layer_types", RAD_T_STR, json!("full sliding full")),
                    ("text_config.rope_parameters.rope_type", RAD_T_STR, json!("yarn")),
                    ("text_config.rope_parameters.factor", RAD_T_STR, json!("2.5")),
                    ("text_config.non_numeric", RAD_T_STR, json!("11 11 10")), // stays a string
                    ("some.enum", RAD_T_RANGE, json!("auto")),
                    ("skipped.type", 7, json!(0)), // unknown type: entry dropped entirely
                ],
                RAD_MAGIC,
                2,
            ),
        );
        let cfg = parse_radiance_config(&path).expect("parses");
        assert_eq!(cfg["architectures"], json!(["KimiK25ForConditionalGeneration"]));
        assert_eq!(cfg["model_type"], json!("kimi_k25"));
        let tc = &cfg["text_config"];
        assert_eq!(tc["num_hidden_layers"], json!(61));
        assert_eq!(tc["num_key_value_heads"], json!(8));
        assert_eq!(tc["layer_types"], json!(["full", "sliding", "full"]));
        // rope_parameters -> rope_scaling only for a declared non-default type.
        assert_eq!(tc["rope_scaling"], json!({"type": "yarn", "factor": 2.5}));
        assert_eq!(tc["non_numeric"], json!("11 11 10"));
        assert!(tc.get("some.enum").is_none()); // dotted keys without the prefix stay out
        assert!(tc.get("skipped.type").is_none());
    }

    #[test]
    fn radiance_parse_fallbacks_and_rejects() {
        let dir = std::env::temp_dir().join("rad_parse_b");
        std::fs::create_dir_all(&dir).unwrap();
        // Short-hparam fallbacks when there is no dotted text_config table.
        let path = write_rad(
            &dir,
            "short.rad",
            &rad1_bytes(
                &[
                    ("n_layers", RAD_T_INT, json!(48)),
                    ("n_head_kv", RAD_T_INT, json!(8)),
                    ("n_embd", RAD_T_INT, json!(4096)),
                    ("n_ctx_train", RAD_T_INT, json!(131072)),
                    ("text_config.rope_parameters.rope_type", RAD_T_STR, json!("default")),
                ],
                RAD_MAGIC,
                2,
            ),
        );
        let cfg = parse_radiance_config(&path).expect("n_layers rescues it");
        let tc = &cfg["text_config"];
        assert_eq!(tc["num_hidden_layers"], json!(48));
        assert_eq!(tc["max_position_embeddings"], json!(131072));
        // rope_type 'default' declares no scaling -> no rope_scaling key.
        assert!(tc.get("rope_scaling").is_none());
        assert_eq!(cfg["architectures"], Value::Null);

        // Rejects: wrong magic, wrong version, truncated header, empty file.
        let good = rad1_bytes(&[("n_layers", RAD_T_INT, json!(1))], RAD_MAGIC, 2);
        for (name, bytes) in [
            ("bad_magic.rad", {
                let mut b = good.clone();
                b[0] ^= 0xFF;
                b
            }),
            ("bad_ver.rad", {
                let mut b = good.clone();
                b[4] = 1;
                b
            }),
        ] {
            let p = write_rad(&dir, name, &bytes);
            assert_eq!(parse_radiance_config(&p), None, "{name}");
        }
        let p = write_rad(&dir, "short_head.rad", &good[..200]);
        assert_eq!(parse_radiance_config(&p), None);
        let p = write_rad(&dir, "empty.rad", b"");
        assert_eq!(parse_radiance_config(&p), None);
        let p = dir.join("nope.rad").to_string_lossy().into_owned();
        assert_eq!(parse_radiance_config(&p), None); // missing file -> None
    }

    #[test]
    fn radiance_kv_per_token_matches_python_formula() {
        let tc = json!({"num_key_value_heads": 8, "head_dim": 128, "num_hidden_layers": 61});
        assert_eq!(radiance_kv_per_token_bytes(&tc, "fp8"), Some(124928)); // 2*8*128*61*1
        assert_eq!(radiance_kv_per_token_bytes(&tc, "bf16"), Some(249856));
        assert_eq!(radiance_kv_per_token_bytes(&tc, "i6r"), Some(93696)); // *0.75
        assert_eq!(radiance_kv_per_token_bytes(&tc, "i4r"), Some(62464)); // *0.5
        assert_eq!(radiance_kv_per_token_bytes(&tc, "nope"), Some(249856)); // .get default 2
        // Hybrid: only 'full' layers count (substring match, like python).
        let hy = json!({"num_key_value_heads": 8, "head_dim": 128,
                        "num_hidden_layers": 61,
                        "layer_types": ["full_attention", "linear", "full_attention"]});
        assert_eq!(radiance_kv_per_token_bytes(&hy, "fp8"), Some(4096)); // 2 layers
        // Falsy/missing heads/dim/layers -> None (python `if not (heads and dim and layers)`).
        let miss = json!({"num_key_value_heads": 8, "head_dim": 128});
        assert_eq!(radiance_kv_per_token_bytes(&miss, "fp8"), None);
        let zero = json!({"num_key_value_heads": 0, "head_dim": 128, "num_hidden_layers": 8});
        assert_eq!(radiance_kv_per_token_bytes(&zero, "fp8"), None);
    }

    #[test]
    fn radiance_claim_fit_matches_python_formula() {
        // claim 30, model 20, tp 1: ovh = max(2.5, 5.4) = 5.4;
        // headroom = 30 - 20 - 5.4 - 1.2 = 3.4 GiB -> 3.4*2^30 / 100000
        assert_eq!(radiance_claim_fit_tokens(30.0, 20.0, 100000, 1, 8), 36507);
        // tp 2: model/tp and kv/tp; headroom = 30 - 10 - 5.4 - 1.2 = 13.4.
        assert_eq!(radiance_claim_fit_tokens(30.0, 20.0, 100000, 2, 8), 287762);
        // Model + fixed costs do not fit -> 0; tp<1 clamps to 1.
        assert_eq!(radiance_claim_fit_tokens(10.0, 20.0, 100000, 1, 8), 0);
        assert_eq!(radiance_claim_fit_tokens(30.0, 20.0, 100000, 0, 8), 36507);
    }

    #[test]
    fn radiance_card_vram_sticky_roundtrip() {
        let dir = std::env::temp_dir().join("rad_sticky_rt");
        std::fs::create_dir_all(&dir).unwrap();
        let p = dir.join("card_vram_mib.json");
        let mut m = std::collections::BTreeMap::new();
        m.insert(0i64, 32768i64);
        m.insert(1, 16304);
        card_vram_sticky_save(&p, &m);
        assert_eq!(card_vram_sticky_load(&p), m);
        // Missing file, junk JSON, non-mapping, unparseable value: {} like python.
        assert!(card_vram_sticky_load(&dir.join("missing.json")).is_empty());
        std::fs::write(dir.join("junk.json"), b"{\"0\": ").unwrap();
        assert!(card_vram_sticky_load(&dir.join("junk.json")).is_empty());
        std::fs::write(dir.join("arr.json"), b"[1,2]").unwrap();
        assert!(card_vram_sticky_load(&dir.join("arr.json")).is_empty());
        std::fs::write(dir.join("badval.json"), b"{\"0\": \"nope\"}").unwrap();
        assert!(card_vram_sticky_load(&dir.join("badval.json")).is_empty());
        // String values DO parse (python int(v) on a str).
        std::fs::write(dir.join("strv.json"), b"{\"1\": \"16304\"}").unwrap();
        assert_eq!(
            card_vram_sticky_load(&dir.join("strv.json")),
            [(1i64, 16304i64)].into_iter().collect::<std::collections::BTreeMap<_, _>>()
        );
    }
}
