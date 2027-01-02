//! I.2e — the Unsloth Studio launch capture and the Hermes profile binding
//! chain it fires, ported from app.py:
//!
//!   _capture_studio_launch (4133)      studio_capture
//!   _ensure_hermes_profile (12402)     ensure_hermes_profile
//!   _service_api_port (12937)          service_api_port
//!   _service_model_id (12123)          service_model_id
//!   _apply_profile_settings (12553)    apply_profile_settings
//!   _write_profile_env (12253)         write_profile_env
//!   _write_private (12191)             write_private
//!   _verify_hermes_key_ref (12533)     verify_hermes_key_ref
//!   _apply_vcc_auto/_apply_ov_auto/_apply_searxng_auto   *_auto
//!   installer.provision_openviking (3146)                provision_openviking
//!   installer._hermes_memory_provider (2022)             memory_provider
//!   installer._append_env_private (3118)                 append_env_private
//!   loaders/base.tail_file                             tail_file
//!
//! The chain was Python-only until now: an unsloth start relayed so the
//! backend thread could tail the log for the two marker lines Studio prints
//! (`UNSLOTH_START_PORT:` / `UNSLOTH_START_API_KEY:`), copy them onto the
//! card, and (re)bind the card's Hermes chat profile. The thread model is
//! kept: a detached OS thread polling every 2 s with a 150 s deadline, not a
//! request-blocking call.
//!
//! Deviations (recorded in PORTING.md):
//!  - _port_listening reads the OS listener table in Python and falls back to
//!    a connect probe; the shell only connects (same answer on loopback).
//!  - the capture re-reads services.json immediately before writing it
//!    instead of mutating the in-process SERVICES global, so a concurrent
//!    route's save is not clobbered.
//!  - Python's capture thread dies with a stderr traceback on internal
//!    exceptions; the thread here dies silently (same visible state).

use std::io::{Read, Seek, SeekFrom, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use regex::Regex;
use serde_json::{json, Map, Value};

use crate::hermes_card;
use crate::hermes_cli_write::{self, Cli};
use crate::hermes_write;
use crate::regen;
use crate::searxng;

const HERMES_CLI_T: u64 = 60; // app.py _HERMES_CLI_T
const SHIM_ADMIN_PORT: u16 = 9010; // app.py SHIM_ADMIN_PORT
const TAIL_CHUNK: usize = 64 * 1024; // loaders/base.py _TAIL_CHUNK
const TAIL_MAX_BYTES: usize = 512 * 1024; // loaders/base.py TAIL_MAX_BYTES

/// app.py:4133 _capture_studio_launch. Detached thread; the start route
/// answers long before the marker lands.
pub(crate) fn studio_capture(service_key: String) {
    std::thread::spawn(move || capture(service_key));
}

fn capture(service_key: String) {
    // svc = SERVICES.get(service_key); log_file guard.
    let Some(all) = load_services() else { return };
    let Some(svc) = all.get(&service_key).cloned() else { return };
    let log_file = svc.get("log_file").and_then(Value::as_str).unwrap_or("");
    if log_file.is_empty() {
        return;
    }
    let log_file = log_file.to_string();

    let key_re = Regex::new(r"UNSLOTH_START_API_KEY: (\S+)").unwrap();
    let port_re = Regex::new(r"UNSLOTH_START_PORT: (\d+)").unwrap();

    let deadline = Instant::now() + Duration::from_secs(150);
    while Instant::now() < deadline {
        let text = tail_file(&log_file, 400);
        if let Some(last) = key_re.captures(&text).and_then(|c| c.get(1)).map(|m| m.as_str().to_string()) {
            // Python keeps the mk.findall() order; last = most recent marker.
            let mut last = last;
            for c in key_re.captures_iter(&text) {
                last = c[1].to_string();
            }
            apply_capture(&service_key, &last, &port_re, &text);
            return;
        }
        std::thread::sleep(Duration::from_secs(2));
    }
}

fn apply_capture(service_key: &str, api_key: &str, port_re: &Regex, text: &str) {
    // s = SERVICES.get(service_key); if s: mutate, save, ensure.
    let Some(mut all) = load_services() else { return };
    let Some(s) = all.get_mut(service_key) else { return };
    s["api_key"] = json!(api_key);
    if let Some(m) = port_re.captures(text).and_then(|c| c.get(1)) {
        // int(mp[-1]) — \d+ always parses (leading zeros fold).
        let port: i64 = m.as_str().parse().unwrap_or(0);
        let dp = s
            .as_object_mut()
            .map(|o| {
                o.entry("default_params".to_string())
                    .or_insert_with(|| json!({}))
            });
        if let Some(dp) = dp.and_then(|v| v.as_object_mut()) {
            let cur = dp.get("port");
            let cur_i = cur
                .and_then(|v| py_int_like(v))
                .unwrap_or(0);
            if cur_i != port {
                // print(f'studio {key}: card follows shifted port ...')
                eprintln!(
                    "studio {service_key}: card follows shifted port {} -> {port}",
                    match cur {
                        Some(v) if !v.is_null() => regen::py_str(v),
                        _ => "None".to_string(),
                    }
                );
                dp.insert("port".into(), json!(port));
            }
        }
    }
    // save_services_config(): re-read first so a concurrent route's save is
    // not clobbered (deviation note in the module header).
    if let Some(mut fresh) = load_services() {
        if let Some(fs) = fresh.get_mut(service_key) {
            if let (Some(t), Some(o)) = (s.as_object(), fs.as_object_mut()) {
                for (k, v) in t {
                    o.insert(k.clone(), v.clone());
                }
            }
        }
        if let Err(e) = save_services(&fresh) {
            eprintln!("studio {service_key}: services.json save failed: {e}");
            return;
        }
    }
    let svc = s.clone();
    if let Err(e) = ensure_hermes_profile(service_key, &svc) {
        // capture's try/except Exception: pass (traceback in python, quiet here)
        eprintln!("studio {service_key}: hermes profile re-bind failed: {e}");
    }
}

// ---------------------------------------------------------------------------
// _ensure_hermes_profile (app.py:12402)
// ---------------------------------------------------------------------------

pub(crate) fn ensure_hermes_profile(service_key: &str, service: &Value) -> Result<String, String> {
    let profile = hermes_card::hermes_profile_for_service(service_key, service);
    if profile.is_empty() {
        return Ok(profile); // the default profile — already configured
    }
    let pdir = profile_dir(&profile)?;
    let env = hermes_env();
    let created = !pdir.join("config.yaml").exists();
    if created {
        let argv = ["profile", "create", profile.as_str(), "--no-alias"];
        match hermes_cli_write::cli("hermes", &argv, HERMES_CLI_T, &env) {
            Cli::Ran { rc: 0, .. } => {}
            Cli::Ran { out, err, .. } => {
                let txt = format!("{}{}", out, err);
                let t = txt.trim();
                let t: String = t.chars().take(300).collect();
                return Err(format!("hermes profile create failed: {t}"));
            }
            Cli::SpawnFailed => return Err(hermes_cli_write::py_spawn_err("hermes")),
            Cli::TimedOut => {
                return Err(hermes_cli_write::py_timeout("hermes", &argv, HERMES_CLI_T))
            }
        }
    }
    let port = service_api_port(service_key, service);
    let api_key = service
        .get("api_key")
        .and_then(Value::as_str)
        .unwrap_or("");
    let model_id = service_model_id(service_key, service);
    // LM Studio pins the saved context_length (it is not on /v1/models);
    // every other loader answers 0 = auto-detect from the live server.
    let ctx_val = if service.get("loader").and_then(Value::as_str) == Some("lmstudio") {
        let ctx = service
            .get("default_params")
            .and_then(|d| d.get("context_length"))
            .cloned()
            .unwrap_or(Value::from(0));
        if regen::truthy_json(&ctx) {
            regen::py_str(&ctx)
        } else {
            "0".to_string()
        }
    } else {
        "0".to_string()
    };
    if !api_key.is_empty() {
        write_profile_env(&pdir, "HERMES_MODEL_API_KEY", api_key)?;
    }
    let settings: Vec<(String, String)> = vec![
        ("model.default".into(), model_id),
        ("model.provider".into(), "custom".into()),
        (
            "model.base_url".into(),
            if port != 0 { format!("http://127.0.0.1:{port}/v1") } else { String::new() },
        ),
        // Literal: ${...} refs plus stale cached secrets — see the Python note.
        ("model.api_key".into(), api_key.to_string()),
        ("model.context_length".into(), ctx_val),
    ];
    apply_profile_settings(&profile, &pdir, &settings, created)?;
    if created {
        apply_vcc_auto(&profile);
        apply_ov_auto(&profile);
        apply_searxng_auto(&profile, &pdir);
    }
    Ok(profile)
}

/// app.py:5881 _hermes_profile_dir (must_exist=False): safe_token class +
/// confinement to the profiles root, no existence check (the create path
/// calls this first).
pub(crate) fn profile_dir(profile: &str) -> Result<PathBuf, String> {
    if !hermes_cli_write::token_ok(profile) {
        return Err(format!("Invalid Hermes profile: {profile}"));
    }
    let root = match hermes_card::hermes_root() {
        Some(r) => r,
        None => return Err(format!("Invalid Hermes profile: {profile}")),
    };
    let proot = root.join("profiles");
    let proot = proot.canonicalize().unwrap_or(proot);
    let joined = proot.join(profile);
    let dir = joined.canonicalize().unwrap_or(joined);
    if dir.parent() != Some(proot.as_path()) {
        return Err(format!("Invalid Hermes profile: {profile}"));
    }
    Ok(dir)
}

/// _hermes_env(): the process env plus the Hermes user-bin dir on PATH.
pub(crate) fn hermes_env() -> [(&'static str, String); 1] {
    [hermes_cli_write::path_env(&hermes_cli_write::hermes_extra_path())]
}

// ---------------------------------------------------------------------------
// _write_profile_env / _write_private / _append_env_private
// ---------------------------------------------------------------------------

fn write_profile_env(pdir: &Path, var: &str, value: &str) -> Result<(), String> {
    let env_file = pdir.join(".env");
    let line = format!("{var}={value}");
    let text = match std::fs::read_to_string(&env_file) {
        Ok(t) => t,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => String::new(),
        Err(e) => return Err(format!("could not write profile .env: {e}")),
    };
    let text = if text.contains(var) {
        let re = Regex::new(&format!(r"(?m)^{var}=.*$")).unwrap();
        re.replace_all(&text, line.as_str()).into_owned()
    } else {
        let sep = if !text.is_empty() && !text.ends_with('\n') { "\n" } else { "" };
        format!("{text}{sep}{line}\n")
    };
    write_private(&env_file, &text).map_err(|e| format!("could not write profile .env: {e}"))
}

/// app.py:12191 _write_private — O_CREAT mode 0600 BEFORE the secret exists.
/// Windows: the mode bit is decorative (per-user ACL is the protection), so
/// the write must not fail over it.
fn write_private(path: &Path, text: &str) -> std::io::Result<()> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
        let mut f = std::fs::OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .mode(0o600)
            .open(path)?;
        f.write_all(text.as_bytes())?;
        // An older build may have left the file at 0644 — pull it in.
        let _ = std::fs::set_permissions(
            path,
            std::fs::Permissions::from_mode(0o600),
        );
    }
    #[cfg(not(unix))]
    {
        std::fs::write(path, text)?;
    }
    Ok(())
}

/// installer._append_env_private — KEY=VALUE lines appended without ever
/// making the file readable (CodeQL #334).
fn append_env_private(path: &Path, lines: &[String]) -> std::io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
        // An existing group/other-readable file is fixed first.
        if let Ok(md) = std::fs::metadata(path) {
            if md.permissions().mode() & 0o077 != 0 {
                let _ = std::fs::set_permissions(
                    path,
                    std::fs::Permissions::from_mode(0o600),
                );
            }
        }
        // A missing trailing newline would glue the first new pair onto the
        // last line.
        let mut glue = String::new();
        if let Ok(md) = std::fs::metadata(path) {
            if md.len() > 0 {
                if let Ok(mut raw) = std::fs::File::open(path) {
                    let _ = raw.seek(SeekFrom::End(-1));
                    let mut b = [0u8; 1];
                    if raw.read_exact(&mut b).is_ok() && b[0] != b'\n' {
                        glue = "\n".into();
                    }
                }
            }
        }
        let mut f = std::fs::OpenOptions::new()
            .write(true)
            .create(true)
            .append(true)
            .mode(0o600)
            .open(path)?;
        f.write_all(glue.as_bytes())?;
        f.write_all(format!("{}\n", lines.join("\n")).as_bytes())?;
    }
    #[cfg(not(unix))]
    {
        let mut text = String::new();
        if let Ok(mut raw) = std::fs::File::open(path) {
            if let Ok(md) = raw.metadata() {
                if md.len() > 0 {
                    let _ = raw.seek(SeekFrom::End(-1));
                    let mut b = [0u8; 1];
                    if raw.read_exact(&mut b).is_ok() && b[0] != b'\n' {
                        text.push('\n');
                    }
                }
            }
        }
        text.push_str(&format!("{}\n", lines.join("\n")));
        use std::os::windows::fs::OpenOptionsExt;
        let mut f = std::fs::OpenOptions::new()
            .write(true)
            .create(true)
            .append(true)
            .open(path)?;
        f.write_all(text.as_bytes())?;
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// _apply_profile_settings (app.py:12553) + _verify_hermes_key_ref (12533)
// ---------------------------------------------------------------------------

fn apply_profile_settings(
    profile: &str,
    pdir: &Path,
    settings: &[(String, String)],
    force: bool,
) -> Result<(), String> {
    // wanted = {k: str(v) for k, v in settings if v}, then
    // api_val = wanted.pop('model.api_key', None); if None: return. A
    // duplicate key in the comprehension keeps the LAST value, and the pop
    // removes it before the config-set loop runs.
    let api_val = settings
        .iter()
        .rev()
        .find(|(k, v)| k == "model.api_key" && !v.is_empty())
        .map(|(_, v)| v.clone());
    let wanted: Vec<(String, String)> = settings
        .iter()
        .filter(|(k, v)| !v.is_empty() && k != "model.api_key")
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    let cfg_val: Value = match std::fs::read_to_string(pdir.join("config.yaml")) {
        Ok(t) => serde_yaml::from_str::<serde_yaml::Value>(&t)
            .ok()
            .and_then(|y| yaml_to_json(&y))
            .unwrap_or_else(|| json!({})),
        Err(_) => json!({}),
    };
    let env = hermes_env();
    let mut changed: Vec<(&String, &String)> = Vec::new();
    for (key, val) in &wanted {
        let mut node = Some(&cfg_val);
        for part in key.split('.') {
            node = match node {
                Some(n) => match n.get(part) {
                    Some(v) if n.is_object() => Some(v),
                    _ => None,
                },
                None => None,
            };
        }
        let cur = node.and_then(scalar_py_str);
        match cur {
            Some(c) if c == *val => {}
            _ => changed.push((key, val)),
        }
    }
    for (key, val) in changed {
        let argv = ["config", "set", key.as_str(), val.as_str()];
        match hermes_cli_write::cli(
            "hermes",
            &["-p", profile, "config", "set", key.as_str(), val.as_str()],
            HERMES_CLI_T,
            &env,
        ) {
            Cli::Ran { .. } => {}
            Cli::SpawnFailed => return Err(hermes_cli_write::py_spawn_err("hermes")),
            Cli::TimedOut => {
                return Err(hermes_cli_write::py_timeout("hermes", &argv, HERMES_CLI_T))
            }
        }
    }
    let api_val = match api_val {
        Some(v) => v,
        None => return Ok(()),
    };
    let key_hash = crate::sha256::sha256_hex(api_val.as_bytes());
    let marker = pdir.join(".llm-manager-key");
    let current = match std::fs::read_to_string(&marker) {
        Ok(t) => t.trim() == key_hash && !force,
        Err(_) => false,
    };
    if !current {
        let argv = ["config", "set", "model.api_key", api_val.as_str()];
        match hermes_cli_write::cli(
            "hermes",
            &["-p", profile, "config", "set", "model.api_key", &api_val],
            HERMES_CLI_T,
            &env,
        ) {
            Cli::Ran { .. } => {}
            Cli::SpawnFailed => return Err(hermes_cli_write::py_spawn_err("hermes")),
            Cli::TimedOut => {
                return Err(hermes_cli_write::py_timeout("hermes", &argv, HERMES_CLI_T))
            }
        }
        verify_hermes_key_ref(profile, &api_val);
        let _ = std::fs::write(&marker, format!("{key_hash}\n"));
    }
    Ok(())
}

/// The scalar types PyYAML compares with str(cur); containers answer None.
fn scalar_py_str(v: &Value) -> Option<String> {
    match v {
        Value::Null => None,
        Value::Bool(b) => Some(if *b { "True".into() } else { "False".into() }),
        Value::Number(n) => Some(n.to_string()),
        Value::String(s) => Some(s.clone()),
        _ => None,
    }
}

fn yaml_to_json(y: &serde_yaml::Value) -> Option<Value> {
    // serde_json cannot represent non-string map keys; Hermes config maps are
    // string-keyed, so a failure here means "cfg = {}" like yaml.safe_load's
    // non-dict answers that the walk then treats as missing.
    serde_json::to_value(y).ok()
}

fn verify_hermes_key_ref(profile: &str, api_key: &str) {
    let env = hermes_env();
    let got = match hermes_cli_write::cli(
        "hermes",
        &["-p", profile, "config", "get", "--raw", "model.api_key"],
        HERMES_CLI_T,
        &env,
    ) {
        Cli::Ran { out, .. } => out.trim().to_string(),
        // Python's except Exception: return covers spawn failure and timeout.
        _ => return,
    };
    if got == api_key {
        return;
    }
    let _ = hermes_cli_write::cli(
        "hermes",
        &["-p", profile, "config", "set", "model.api_key", api_key],
        HERMES_CLI_T,
        &env,
    );
}

// ---------------------------------------------------------------------------
// auto-wire policies (created profiles only)
// ---------------------------------------------------------------------------

fn apply_vcc_auto(profile: &str) {
    // load_platform_config().get('vcc_auto_engine') != 'vcc' -> return.
    if hermes_card::platform_vcc_auto_engine() != "vcc" {
        return;
    }
    let root = match hermes_card::hermes_root() {
        Some(r) => r,
        None => return,
    };
    // Best-effort: return values are ignored by the caller on purpose.
    let _ = hermes_write::copy_vcc_plugin(&root, profile);
    let _ = hermes_write::set_vcc_engine("vcc", &root, profile);
}

fn apply_ov_auto(profile: &str) {
    let _ = provision_openviking(profile);
}

/// installer.provision_openviking (installer.py:3146) — zero-network OpenViking
/// wiring: plugin copy from a donor profile, memory.provider=openviking,
/// OPENVIKING_* env from ~/.openviking/ov.conf. Only fills gaps.
fn provision_openviking(profile: &str) -> (bool, String) {
    let root = match hermes_card::hermes_root() {
        Some(r) => r,
        None => return (false, "no Hermes home".into()),
    };
    let home = match hermes_write::profile_home(&root, profile) {
        Ok(h) => h,
        Err(m) => return (false, m),
    };
    if !home.join("config.yaml").exists() {
        return (false, format!("no Hermes profile config at {}", home.display()));
    }
    let ov_conf = crate::inst_probe::home().join(".openviking").join("ov.conf");
    if !ov_conf.exists() {
        return (
            false,
            "OpenViking not installed on this host (~/.openviking/ov.conf missing)".into(),
        );
    }
    let mut notes: Vec<String> = Vec::new();
    // 1. plugin: copy from a donor profile — the plugin dir IS the install.
    if !home.join("plugins").join("openviking").join("__init__.py").exists() {
        let mut cands: Vec<PathBuf> = Vec::new();
        if root.join("config.yaml").exists() {
            cands.push(root.clone());
        }
        let pdir = root.join("profiles");
        if let Ok(rd) = std::fs::read_dir(&pdir) {
            let mut dirs: Vec<PathBuf> = rd.flatten().map(|e| e.path()).filter(|p| p.is_dir()).collect();
            dirs.sort();
            cands.extend(dirs);
        }
        let donor = cands.into_iter().find(|d| {
            d != &home && d.join("plugins").join("openviking").join("__init__.py").exists()
        });
        let donor = match donor {
            Some(d) => d.join("plugins").join("openviking"),
            None => {
                return (
                    false,
                    "no profile has the openviking plugin to copy from — install it once from the OpenViking card".into(),
                )
            }
        };
        if let Err(e) = std::fs::create_dir_all(home.join("plugins"))
            .and_then(|_| hermes_write::copy_tree(&donor, &home.join("plugins").join("openviking")))
        {
            return (false, format!("plugin copy failed: {e}"));
        }
        notes.push("plugin copied".into());
    }
    // 2. memory provider (HERMES_HOME pinned so the CLI cannot land elsewhere).
    let binp = match hermes_card::hermes_bin() {
        Some(b) => b,
        None => return (false, "hermes CLI not found — install Hermes first".into()),
    };
    let env: [(&str, String); 1] = [(
        "HERMES_HOME",
        home.to_string_lossy().into_owned(),
    )];
    if memory_provider(profile).as_deref() != Some("openviking") {
        let argv = ["config", "set", "memory.provider", "openviking"];
        match run_home(binp.as_path(), &argv, &env) {
            Some(0) => notes.push("memory.provider=openviking".into()),
            Some(rc) => {
                // (txt or '').strip()[:200] or f'hermes config set failed (rc N)'
                // run_home drops the text here; the rc form is the fallback
                // the shell can answer without capturing (deviation: the CLI
                // error text is not surfaced — recorded in PORTING.md).
                return (false, format!("hermes config set failed (rc {rc})"));
            }
            None => return (false, "hermes CLI not found — install Hermes first".into()),
        }
    }
    let _ = run_home(binp.as_path(), &["config", "set", "memory.memory_enabled", "false"], &env);
    let _ = run_home(
        binp.as_path(),
        &["config", "set", "memory.user_profile_enabled", "false"],
        &env,
    );
    // 3. env vars -> the profile's .env (append only; never overwrite).
    let mut port: i64 = 1934;
    let mut key = String::new();
    if let Ok(txt) = std::fs::read_to_string(&ov_conf) {
        if let Ok(conf) = serde_json::from_str::<Value>(&txt) {
            if let Some(p) = conf.get("server").and_then(|s| s.get("port")) {
                port = py_int_like(p).unwrap_or(1934);
            }
            if let Some(k) = conf.get("server").and_then(|s| s.get("root_api_key")) {
                key = regen::py_str(k);
            }
        }
    }
    let user = std::env::var("USER")
        .ok()
        .filter(|s| !s.is_empty())
        .or_else(|| std::env::var("USERNAME").ok().filter(|s| !s.is_empty()))
        .unwrap_or_default();
    let mut pairs: Vec<(String, String)> =
        vec![("OPENVIKING_ENDPOINT".into(), format!("http://127.0.0.1:{port}"))];
    if !key.is_empty() {
        pairs.push(("OPENVIKING_API_KEY".into(), key));
    }
    if !user.is_empty() {
        pairs.push(("OPENVIKING_ACCOUNT".into(), user.clone()));
        pairs.push(("OPENVIKING_USER".into(), user));
    }
    let envf = home.join(".env");
    let existing = std::fs::read_to_string(&envf).unwrap_or_default();
    let missing: Vec<String> = pairs
        .iter()
        .filter(|(k, _)| !existing.contains(&format!("{k}=")))
        .map(|(k, v)| format!("{k}={v}"))
        .collect();
    if !missing.is_empty() {
        if let Err(e) = append_env_private(&envf, &missing) {
            return (false, format!(".env write failed: {e}"));
        }
        notes.push(format!("{} env var(s) added", missing.len()));
    }
    (true, if notes.is_empty() { "already wired".into() } else { notes.join("; ") })
}

/// installer._run(cmd, timeout=60, env): (rc, stdout+stderr); None on spawn
/// failure/timeout (installer treats those as raise; the callers here only
/// distinguish rc).
fn run_home(bin: &Path, argv: &[&str], env: &[(&str, String)]) -> Option<i32> {
    match hermes_cli_write::cli(bin.to_str()?, argv, 60, env) {
        Cli::Ran { rc, .. } => Some(rc),
        _ => None,
    }
}

/// installer._hermes_memory_provider — value of `memory: provider:` by line
/// scan (no YAML dep).
fn memory_provider(profile: &str) -> Option<String> {
    let root = hermes_card::hermes_root()?;
    let home = hermes_write::profile_home(&root, profile).ok()?;
    let cfg = home.join("config.yaml");
    let txt = std::fs::read_to_string(&cfg).ok()?;
    let lines: Vec<&str> = txt.lines().collect();
    let (mut i, n) = (0usize, lines.len());
    let mem_re = Regex::new(r"^memory:\s*$").unwrap();
    let stop_re = Regex::new(r"^\S").unwrap();
    let prov_re = Regex::new(r"^  provider:\s*(\S+)").unwrap();
    while i < n {
        if mem_re.is_match(lines[i]) {
            let mut j = i + 1;
            while j < n {
                if stop_re.is_match(lines[j]) && !lines[j].trim_start().starts_with('#') {
                    break; // real top-level key — end of the memory block
                }
                if let Some(m) = prov_re.captures(lines[j]) {
                    return Some(
                        m[1].trim_matches('"')
                            .trim_matches('\'')
                            .to_string(),
                    );
                }
                j += 1;
            }
            return None;
        }
        i += 1;
    }
    None
}

fn apply_searxng_auto(profile: &str, pdir: &Path) {
    let st = searxng::detect();
    let truthy = |k: &str| st.get(k).and_then(Value::as_bool).unwrap_or(false);
    if !(truthy("installed") && truthy("running") && truthy("api_ok")) {
        return;
    }
    if let Err(e) = write_profile_env(
        pdir,
        "SEARXNG_URL",
        &format!("http://127.0.0.1:{}", searxng::SEARXNG_PORT),
    ) {
        eprintln!("searxng auto: {e}");
        return;
    }
    let mut settings: Vec<(String, String)> =
        vec![("web.search_backend".into(), "searxng".into())];
    if searxng_extract_pin_needed(pdir) {
        settings.push(("web.extract_backend".into(), "keenable".into()));
    }
    let _ = apply_profile_settings(profile, pdir, &settings, false);
}

/// app.py:12341 — a keenable pin is only needed when no extract-capable
/// vendor is configured (process env or the profile's .env).
fn searxng_extract_pin_needed(pdir: &Path) -> bool {
    const EXTRACT_ENV: [&str; 7] = [
        "TAVILY_API_KEY",
        "PERPLEXITY_API_KEY",
        "EXA_API_KEY",
        "PARALLEL_API_KEY",
        "KEENABLE_API_KEY",
        "FIRECRAWL_API_KEY",
        "FIRECRAWL_API_URL",
    ];
    for k in EXTRACT_ENV {
        if std::env::var(k).map(|v| !v.is_empty()).unwrap_or(false) {
            return false;
        }
    }
    if let Ok(txt) = std::fs::read_to_string(pdir.join(".env")) {
        for line in txt.lines() {
            let (name, _, value) = (|| {
                let mut it = line.splitn(2, '=');
                (
                    it.next().unwrap_or(""),
                    "=",
                    it.next().unwrap_or(""),
                )
            })();
            if !value.trim().is_empty() && EXTRACT_ENV.contains(&name.trim()) {
                return false;
            }
        }
    }
    true
}

// ---------------------------------------------------------------------------
// _service_api_port (app.py:12937) + shim lookups
// ---------------------------------------------------------------------------

fn service_api_port(service_key: &str, service: &Value) -> i64 {
    let dp = service.get("default_params");
    let port = or_int(
        &[dp.and_then(|d| d.get("port")), service.get("port")],
        8000,
    );
    if !shim_enabled_for(service) {
        return port;
    }
    let st = match shim_stats_for(service_key, service) {
        Some(st) if regen::truthy_json(&st) => st,
        _ => return port, // nothing answering /stats: nothing to proxy through
    };
    let mut shim_port = st
        .get("shim")
        .cloned()
        .unwrap_or(Value::Null)
        .get("public_port")
        .and_then(|v| if regen::truthy_json(v) { py_int_like(v) } else { None })
        .unwrap_or(0);
    if shim_port == 0 {
        shim_port = or_int(
            &[service.get("metrics_shim_port"), service.get("shim_port")],
            port + 1000,
        );
    }
    if !port_listening(shim_port) || !port_listening(port) {
        return port;
    }
    shim_port
}

fn shim_enabled_for(service: &Value) -> bool {
    match service.get("metrics_shim") {
        None | Some(Value::Null) => {
            matches!(
                service.get("loader").and_then(Value::as_str).unwrap_or(""),
                "lmstudio" | "ollama"
            )
        }
        Some(v) => regen::truthy_json(v),
    }
}

fn shim_stats_for(service_key: &str, service: &Value) -> Option<Value> {
    let stats = shim_stats()?;
    if !regen::truthy_json(&stats) {
        return None;
    }
    if let Some(obj) = stats.as_object() {
        if let Some(st) = obj.get(service_key) {
            return Some(st.clone());
        }
        // Cards sharing one engine port share one shim listener — find it by
        // upstream port instead of by owning key.
        let port = or_int(
            &[
                service.get("port"),
                service.get("default_params").and_then(|d| d.get("port")),
            ],
            0,
        );
        for st in obj.values() {
            let up = st
                .get("shim")
                .cloned()
                .unwrap_or(Value::Null)
                .get("upstream")
                .cloned()
                .unwrap_or(Value::Null);
            if up == json!(port.to_string()) {
                return Some(st.clone());
            }
        }
    }
    None
}

fn shim_stats() -> Option<Value> {
    http_get_json(&format!("http://127.0.0.1:{SHIM_ADMIN_PORT}/stats"), 1.0, None)
}

fn port_listening(port: i64) -> bool {
    let port = port as u16;
    if let Ok(mut addrs) = ("127.0.0.1", port).to_socket_addrs() {
        if let Some(a) = addrs.next() {
            return TcpStream::connect_timeout(&a, Duration::from_millis(500)).is_ok();
        }
    }
    false
}

// ---------------------------------------------------------------------------
// _service_model_id (app.py:12123)
// ---------------------------------------------------------------------------

fn service_model_id(service_key: &str, service: &Value) -> String {
    let loader = service.get("loader").and_then(Value::as_str).unwrap_or("");
    if loader == "lmstudio" {
        #[cfg(windows)]
        {
            // loaders/lmstudio_windows.py is not ported; the unsloth capture
            // chain never reaches this branch (the loader is 'unsloth'), and
            // the chat seam that does still relays. Recorded in PORTING.md.
            return service.get("model").and_then(Value::as_str).unwrap_or("").to_string();
        }
        // Live truth first: llmster serves the model under its own identifier.
        let port = service
            .get("default_params")
            .and_then(|d| d.get("port"))
            .and_then(|v| if regen::truthy_json(v) { py_int_like(v) } else { None })
            .or_else(|| {
                service
                    .get("port")
                    .and_then(|v| if regen::truthy_json(v) { py_int_like(v) } else { None })
            });
        if let Some(port) = port {
            if port != 0 {
                let api_key = service.get("api_key").and_then(Value::as_str).unwrap_or("");
                if let Some(data) = http_get_json(
                    &format!("http://127.0.0.1:{port}/v1/models"),
                    3.0,
                    Some(api_key),
                )
                .and_then(|v| v.get("data").cloned())
                {
                    let norm = |s: &str| -> String {
                        s.to_lowercase()
                            .chars()
                            .filter(|c| c.is_ascii_alphanumeric())
                            .collect()
                    };
                    let want = norm(service.get("model").and_then(Value::as_str).unwrap_or(""));
                    if let Some(list) = data.as_array() {
                        for cand in list.iter().filter_map(|m| m.get("id").and_then(Value::as_str)) {
                            let c = norm(cand);
                            if !c.is_empty() && !want.is_empty() && (c.contains(&want) || want.contains(&c)) {
                                return cand.to_string();
                            }
                        }
                    }
                }
            }
        }
        if let Some(ident) = regen::lms_model_identifier(
            service.get("model").and_then(Value::as_str).unwrap_or(""),
        ) {
            return ident;
        }
    }
    // Radiance serves under the .rad file's basename.
    if loader == "radiance" {
        let model = service.get("model").and_then(Value::as_str).unwrap_or("");
        if let Some(cfg) = crate::radiance_catalog::RADIANCE_MODELS
            .iter()
            .find(|m| m.name == model)
        {
            return cfg.file.rsplit('.').next_back().unwrap_or(cfg.file).to_string();
        }
    }
    // Strata answers under its own id on the live server.
    if loader == "strata" {
        let port = or_int(
            &[
                service.get("default_params").and_then(|d| d.get("port")),
                service.get("port"),
            ],
            8080,
        );
        let api_key = service.get("api_key").and_then(Value::as_str).unwrap_or("");
        if let Some(data) = http_get_json(
            &format!("http://127.0.0.1:{port}/v1/models"),
            3.0,
            Some(api_key),
        )
        .and_then(|v| v.get("data").cloned())
        {
            if let Some(list) = data.as_array() {
                if let Some(first) = list.first().and_then(|m| m.get("id")).and_then(Value::as_str) {
                    if !first.is_empty() {
                        return first.to_string();
                    }
                }
            }
        }
        // fall through to the card model (the strata_* key name is used by
        // _strata_model_id elsewhere, not here).
    }
    let _ = service_key;
    service.get("model").and_then(Value::as_str).unwrap_or("").to_string()
}

// ---------------------------------------------------------------------------
// tail_file (loaders/base.py) and the tiny HTTP helper
// ---------------------------------------------------------------------------

/// Last `want` lines of a file, read backwards in 64 KiB chunks, bounded at
/// 512 KiB; '' when unreadable.
pub(crate) fn tail_file(path: &str, want: usize) -> String {
    let want = want.max(1);
    let mut f = match std::fs::File::open(path) {
        Ok(f) => f,
        Err(_) => return String::new(),
    };
    let mut pos = match f.seek(SeekFrom::End(0)) {
        Ok(p) => p as usize,
        Err(_) => return String::new(),
    };
    let mut data: Vec<u8> = Vec::new();
    while pos > 0 && data.iter().filter(|b| **b == b'\n').count() < want + 1 && data.len() < TAIL_MAX_BYTES {
        let step = TAIL_CHUNK.min(TAIL_MAX_BYTES - data.len()).min(pos);
        if step == 0 {
            break;
        }
        pos -= step;
        if f.seek(SeekFrom::Start(pos as u64)).is_err() {
            return String::new();
        }
        let mut chunk = vec![0u8; step];
        if f.read_exact(&mut chunk).is_err() {
            return String::new();
        }
        let mut joined = chunk;
        joined.append(&mut data);
        data = joined;
    }
    #[cfg(windows)]
    let text = String::from_utf8_lossy(&data).replace("\r\n", "\n");
    #[cfg(not(windows))]
    let text = String::from_utf8_lossy(&data).into_owned();
    // splitlines(keepends=True)[-want:]: count physical lines.
    let lines_total = if text.is_empty() {
        0
    } else {
        text.split_inclusive('\n').count()
    };
    let skip = lines_total.saturating_sub(want);
    text.split_inclusive('\n').skip(skip).collect()
}

/// urllib/requests GET -> parsed JSON, None on any failure (including a
/// non-2xx answer, which Python raises on).
fn http_get_json(url: &str, timeout_s: f64, bearer: Option<&str>) -> Option<Value> {
    let rest = url.strip_prefix("http://")?;
    let (hostport, path) = match rest.find('/') {
        Some(i) => (&rest[..i], &rest[i..]),
        None => (rest, "/"),
    };
    let hostport = if hostport.contains(':') {
        hostport.to_string()
    } else {
        format!("{hostport}:80")
    };
    let addr = hostport.to_socket_addrs().ok()?.next()?;
    let mut sock = TcpStream::connect_timeout(&addr, Duration::from_secs_f64(timeout_s)).ok()?;
    let to = Duration::from_secs_f64(timeout_s);
    sock.set_read_timeout(Some(to)).ok()?;
    sock.set_write_timeout(Some(to)).ok()?;
    let mut req = format!("GET {path} HTTP/1.0\r\nHost: {hostport}\r\n");
    if let Some(k) = bearer {
        req.push_str(&format!("Authorization: Bearer {k}\r\n"));
    }
    req.push_str("Connection: close\r\n\r\n");
    sock.write_all(req.as_bytes()).ok()?;
    let mut raw = Vec::new();
    let _ = sock.read_to_end(&mut raw);
    let split = raw.windows(4).find(|w| *w == b"\r\n\r\n").map(|w| (w.as_ptr() as usize) - (raw.as_ptr() as usize))?;
    let head = String::from_utf8_lossy(&raw[..split]).into_owned();
    if !head.lines().next().map(|l| l.contains(" 200 ") || l.ends_with(" 200")).unwrap_or(false) {
        return None;
    }
    let body = &raw[split + 4..];
    let txt = String::from_utf8_lossy(body).into_owned();
    serde_json::from_str(&txt).ok()
}

// ---------------------------------------------------------------------------
// services.json read/write (the capture thread has no in-process copy)
// ---------------------------------------------------------------------------

fn load_services() -> Option<Map<String, Value>> {
    let dir = crate::config_read::paths().config_dir.clone()?;
    let txt = std::fs::read_to_string(dir.join("services.json")).ok()?;
    let v: Value = serde_json::from_str(&txt).ok()?;
    v.as_object().cloned()
}

fn save_services(all: &Map<String, Value>) -> Result<(), String> {
    let dir = crate::config_read::paths().config_dir.clone().ok_or("no config dir")?;
    crate::config_write::write_json_atomic(&dir.join("services.json"), &Value::Object(all.clone()), true)
        .map_err(|e| e.to_string())
}

/// `a or b or c or fallback` over JSON numbers/strings (int() semantics).
fn or_int(chain: &[Option<&Value>], fallback: i64) -> i64 {
    for v in chain {
        if let Some(v) = v {
            if regen::truthy_json(v) {
                if let Some(n) = py_int_like(v) {
                    return n;
                }
            }
        }
    }
    fallback
}

pub(crate) fn py_int_like(v: &Value) -> Option<i64> {
    match v {
        Value::Number(n) => n.as_i64().or_else(|| n.as_f64().map(|f| f as i64)),
        Value::String(s) => s.trim().parse::<i64>().ok(),
        Value::Bool(b) => Some(*b as i64),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tail_file_reads_trailing_bytes_from_a_large_log() {
        let dir = std::env::temp_dir().join(format!("mktail_{}_{}", std::process::id(), "i2e"));
        std::fs::create_dir_all(&dir).unwrap();
        let p = dir.join("big.log");
        let mut s = String::new();
        for i in 0..2000 {
            s.push_str(&format!("line {i} filler filler filler\n"));
        }
        std::fs::write(&p, &s).unwrap();
        let t = tail_file(p.to_str().unwrap(), 5);
        assert!(t.ends_with("line 1999 filler filler filler\n"));
        assert!(t.contains("line 1995 "));
        assert!(!t.contains("line 1994 "));
        let p2 = dir.join("small.log");
        std::fs::write(&p2, "abc\ndef\n").unwrap();
        assert_eq!(tail_file(p2.to_str().unwrap(), 4096), "abc\ndef\n");
        assert_eq!(tail_file(dir.join("missing.log").to_str().unwrap(), 4096), "");
        std::fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn py_int_like_matches_python_int_semantics() {
        assert_eq!(py_int_like(&json!("45098")), Some(45098));
        assert_eq!(py_int_like(&json!(42)), Some(42));
        assert_eq!(py_int_like(&json!(" 42 ")), Some(42));
        assert_eq!(py_int_like(&json!("")), None);
        assert_eq!(py_int_like(&json!("45098abc")), None);
        assert_eq!(py_int_like(&json!("45.0")), None);
        assert_eq!(py_int_like(&Value::Null), None);
    }
}
