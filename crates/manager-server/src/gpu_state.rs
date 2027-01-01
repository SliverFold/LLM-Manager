//! Phase D.6 — `GET /api/gpu` answered by the shell **when the backend is not
//! answering at all**.
//!
//! This is a different kind of route from D.1-D.5, and the difference is the
//! whole point of the module:
//!
//! * D.1-D.5 answer *always* because the bytes they produce are the same bytes
//!   Flask would produce (same file, same rules, byte-compared in the parity
//!   suite).
//! * A live-state route cannot promise that. `/api/gpu` while the backend is up
//!   is relayed untouched — the numbers, the rocm-smi card *names* and the
//!   2s-poll caching all stay Python's. Only when the relay hits a **connection
//!   error** (nothing listening on the backend port: crashed, restarting,
//!   half-upgraded) does the shell answer for itself, straight from amdgpu
//!   sysfs, so the dashboard still says what the GPUs are doing instead of
//!   showing a wall of 502s over a machine whose model servers are fine.
//!
//! So there is no byte-parity test against a live backend for the fallback
//! path — there is a SEMANTICS test: the shell's answer is compared, byte for
//! byte, against the Python that reads the same sysfs tree (`app.py`'s
//! `_gpu_amd_sysfs`, extracted and run against a fixture), and the live-backend
//! comparison is limited to fields that cannot move between two reads.
//!
//! Phase E.5 moved this route the other way: the shell now answers `GET
//! /api/gpu` **always**, and relays only where sysfs cannot answer (no amdgpu
//! files, or a non-Linux box). The reason is cost, not survival: the dashboard
//! polls this every 2 s, and each poll costs the Python backend ~5 ms of CPU
//! building the same array of numbers the kernel already exposes in files.
//! Card *names* were the one thing the shell could not produce, so it now pays
//! the same `rocm-smi --showproductname` call Python pays — once an hour, not
//! once per poll — and the panel says "AMD Radeon AI PRO R9700" either way.
//! Utilisation, power and temperature are live reads and therefore real; they
//! are just not filtered or averaged by the backend's own caching.

use axum::extract::{ConnectInfo, Request, State};
use axum::response::{IntoResponse, Response};
use serde_json::{json, Value};
use std::net::SocketAddr;
use std::path::{Path, PathBuf};

use crate::flask_json::ApiResponse;
use crate::live_ctx;
use crate::proxy::Proxy;

/// Where the drm cards live. Overridable so the parity test can fabricate a
/// card set; the production default is the real sysfs path.
fn drm_dir() -> PathBuf {
    match std::env::var("MANAGER_DRM_DIR") {
        Ok(v) if !v.trim().is_empty() => PathBuf::from(v),
        _ => PathBuf::from("/sys/class/drm"),
    }
}

fn read_number(path: &Path) -> Option<f64> {
    let raw = std::fs::read_to_string(path).ok()?;
    let raw = raw.trim();
    if raw.is_empty() {
        return None;
    }
    raw.parse::<f64>().ok()
}

/// app.py:_hwmon_sensors — every `*_label` whose `*_input` parses, keyed by the
/// lowercased label text (temps milli-°C, freqs Hz, powers µW). A second card
/// dir with the same label overwrites the first, exactly like a Python dict.
fn hwmon_sensors(dev: &Path) -> std::collections::BTreeMap<String, f64> {
    let mut out = std::collections::BTreeMap::new();
    let Some(hws) = dirs_matching(&dev.join("hwmon"), "hwmon") else {
        return out;
    };
    for hw in hws {
        let Ok(entries) = std::fs::read_dir(&hw) else {
            continue;
        };
        let mut labels: Vec<_> = entries
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.file_name().map(|n| n.to_string_lossy().ends_with("_label")).unwrap_or(false))
            .collect();
        labels.sort();
        for lp in labels {
            let name = lp.file_name().unwrap().to_string_lossy().to_string();
            let stem = &name[..name.len() - "_label".len()];
            let Some(raw) = read_number(&lp.with_file_name(format!("{stem}_input"))) else {
                continue;
            };
            let Ok(label) = std::fs::read_to_string(&lp) else {
                continue;
            };
            out.insert(label.trim().to_lowercase(), raw);
        }
    }
    out
}

/// app.py's `Path(dev,'hwmon').glob('hwmon*')` / `hw.glob('power*_average')`:
/// immediate children whose *name* matches `<prefix>*` (glob `*` does not cross
/// `/`, and a missing dir is an empty iterator, not an error).
fn dirs_matching(dir: &Path, prefix: &str) -> Option<Vec<PathBuf>> {
    let entries = std::fs::read_dir(dir).ok()?;
    let mut hits: Vec<PathBuf> = entries
        .flatten()
        .map(|e| e.path())
        .filter(|p| {
            p.file_name()
                .map(|n| n.to_string_lossy().starts_with(prefix))
                .unwrap_or(false)
        })
        .collect();
    hits.sort();
    Some(hits)
}

/// app.py:_amd_power_avg — first non-empty `power*_average` (µW) under any
/// hwmon dir of this card, in W.
fn amd_power_avg(dev: &Path) -> f64 {
    let Some(hws) = dirs_matching(&dev.join("hwmon"), "hwmon") else {
        return 0.0;
    };
    for hw in hws {
        let Ok(entries) = std::fs::read_dir(&hw) else {
            continue;
        };
        let mut avgs: Vec<PathBuf> = entries
            .flatten()
            .map(|e| e.path())
            .filter(|p| {
                let n = p.file_name().map(|n| n.to_string_lossy().to_string()).unwrap_or_default();
                n.starts_with("power") && n.ends_with("_average")
            })
            .collect();
        avgs.sort();
        for a in avgs {
            if let Some(v) = read_number(&a) {
                return v / 1e6;
            }
        }
    }
    0.0
}

/// app.py:_gpu_amd_sysfs — one entry per `card<N>` (ascending N == PCI order),
/// skipping cards whose three core files are unreadable. `names` supplies the
/// per-index card name (Python reads rocm-smi; the shell does not, so it gets
/// the same `AMD GPU <idx>` string Python uses when rocm-smi has no name).
pub fn amd_sysfs(drm: &Path, names: &dyn Fn(usize) -> String) -> Vec<Value> {
    let mut cards: Vec<(u64, PathBuf)> = Vec::new();
    if let Ok(entries) = std::fs::read_dir(drm) {
        for e in entries.flatten() {
            let name = e.file_name().to_string_lossy().to_string();
            if let Some(rest) = name.strip_prefix("card") {
                // Python: name[4:].isdigit() — 'card1-DP-1' is out, 'card0' in.
                if !rest.is_empty() && rest.bytes().all(|b| b.is_ascii_digit()) {
                    if let Ok(n) = rest.parse::<u64>() {
                        cards.push((n, e.path()));
                    }
                }
            }
        }
    }
    cards.sort_by_key(|(n, _)| *n);

    let mut gpus = Vec::new();
    for (_, card) in cards {
        let dev = card.join("device");
        let (Some(busy), Some(vram_used), Some(vram_total)) = (
            read_number(&dev.join("gpu_busy_percent")),
            read_number(&dev.join("mem_info_vram_used")),
            read_number(&dev.join("mem_info_vram_total")),
        ) else {
            continue;
        };
        let s = hwmon_sensors(&dev);
        let get = |k: &str| s.get(k).copied().unwrap_or(0.0);
        // sclk = shader clock; mclk is the memory BASE clock, doubled for the
        // DDR effective rate (same convention as the rocm-smi path).
        let clock_mhz = get("sclk") / 1e6;
        let mem_clock_mhz = get("mclk") / 1e6 * 2.0;
        let mut power_limit = 0.0f64;
        if let Some(hws) = dirs_matching(&dev.join("hwmon"), "hwmon") {
            'caps: for hw in hws {
                let Ok(entries) = std::fs::read_dir(&hw) else {
                    continue;
                };
                let mut caps: Vec<PathBuf> = entries
                    .flatten()
                    .map(|e| e.path())
                    .filter(|p| {
                        p.file_name()
                            .map(|n| n.to_string_lossy() == "power1_cap")
                            .unwrap_or(false)
                    })
                    .collect();
                caps.sort();
                for cap in caps {
                    if let Some(v) = read_number(&cap) {
                        power_limit = v / 1e6;
                        break 'caps;
                    }
                }
            }
        }
        let idx = gpus.len();
        gpus.push(json!({
            "index": idx,
            "name": names(idx),
            "vendor": "amd",
            "utilization": busy,
            "memory_used": vram_used / (1024f64.powi(2)),
            "memory_total": vram_total / (1024f64.powi(2)),
            "temperature": get("junction") / 1000.0,
            "memory_temperature": get("mem") / 1000.0,
            "power_draw": amd_power_avg(&dev),
            "power_limit": power_limit,
            "clock_mhz": clock_mhz,
            "mem_clock_mhz": mem_clock_mhz,
        }));
    }
    gpus
}

/// The card-name rule: Python's fallback when rocm-smi gave no `Card Series`.
fn fallback_name(idx: usize) -> String {
    format!("AMD GPU {idx}")
}

/// `rocm-smi` resolved the way app.py resolves it (app.py:608 `_rocm_smi`): a
/// systemd user service gets a PATH without `/opt/rocm/bin`, so the bare name
/// is a last resort, not the first try.
pub(crate) fn rocm_smi_path() -> String {
    if let Ok(p) = std::env::var("PATH") {
        for dir in p.split(':') {
            let cand = std::path::Path::new(dir).join("rocm-smi");
            if cand.is_file() {
                return cand.to_string_lossy().into_owned();
            }
        }
    }
    for cand in ["/opt/rocm/bin/rocm-smi", "/usr/bin/rocm-smi", "/usr/local/bin/rocm-smi"] {
        if std::path::Path::new(cand).exists() {
            return cand.to_string();
        }
    }
    "rocm-smi".to_string()
}

/// app.py:_gpu_names_rocm — `rocm-smi --showproductname --json`, keyed by the
/// card name the JSON uses (`card0`, ...). Only `Card Series` is read, because
/// that is the only field app.py:735 reads. ROCm's deprecation notice goes to
/// stderr, so stdout stays parseable; timeout, missing binary, non-zero rc or
/// unparseable output is the empty map Python falls back to.
fn rocm_names_fresh() -> std::collections::BTreeMap<String, String> {
    let out = std::process::Command::new(rocm_smi_path())
        .arg("--showproductname")
        .arg("--json")
        .output();
    match out {
        Ok(o) if o.status.success() => {
            let text = String::from_utf8_lossy(&o.stdout).to_string();
            match serde_json::from_str::<Value>(&text) {
                Ok(Value::Object(cards)) => cards
                    .into_iter()
                    .filter_map(|(card, v)| {
                        v.get("Card Series")
                            .and_then(|s| s.as_str())
                            .map(|s| (card, s.to_string()))
                    })
                    .collect(),
                _ => std::collections::BTreeMap::new(),
            }
        }
        _ => std::collections::BTreeMap::new(),
    }
}

/// app.py:_gpu_names_cached (app.py:675): product names change only at reboot,
/// so the ~0.3 s rocm-smi cost is paid once an hour instead of once per 2 s
/// poll. Blocks, so call it through spawn_blocking from an async handler.
fn cached_names() -> std::collections::BTreeMap<String, String> {
    static CACHE: std::sync::OnceLock<
        std::sync::Mutex<(Option<std::time::Instant>, std::collections::BTreeMap<String, String>)>,
    > = std::sync::OnceLock::new();
    let slot = CACHE.get_or_init(|| std::sync::Mutex::new((None, Default::default())));
    let mut guard = slot.lock().unwrap_or_else(|e| e.into_inner());
    let stale = match guard.0 {
        None => true,
        Some(t) => t.elapsed() >= std::time::Duration::from_secs(3600),
    };
    if stale || guard.1.is_empty() {
        // Python keeps the old names when the call fails mid-flight? No: it
        // reassigns whatever comes back, empty included. Same here.
        guard.1 = rocm_names_fresh();
        guard.0 = Some(std::time::Instant::now());
    }
    guard.1.clone()
}

/// The same sysfs scan GET /api/gpu answers from, as plain data for other
/// routes (E.8: the services GPU picker needs card sizes and vendors).
/// Blocking (rocm-smi on a cold name cache), so callers spawn_blocking it.
pub(crate) fn local_cards() -> Vec<Value> {
    amd_sysfs(&drm_dir(), &|idx| name_from(&cached_names(), idx))
}

/// The name rule at app.py:735: `names.get(f'card{idx}')['Card Series']`, else
/// `AMD GPU <idx>`. Split from the cache so it is testable without rocm-smi.
fn name_from(names: &std::collections::BTreeMap<String, String>, idx: usize) -> String {
    names
        .get(&format!("card{idx}"))
        .cloned()
        .unwrap_or_else(|| fallback_name(idx))
}

/// `GET /api/gpu`: answered by the shell from amdgpu sysfs (E.5), relayed only
/// where that cannot produce anything — a non-Linux box, or a kernel that does
/// not expose the files, which is exactly where app.py itself falls back to the
/// rocm-smi CLI. The gate runs either way: `serve_local_gated` asks the backend
/// `/api/authorize` before a local answer, so promoting this route cannot leak
/// telemetry past the password wall.
pub async fn handle_sysfs_or_relay(
    State(proxy): State<Proxy>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    req: Request,
) -> Response {
    // sysfs only means something where sysfs exists (Windows box: the relay's
    // answer, not an empty GPU list).
    if !live_ctx::machine_probeable() {
        return proxy.forward(req, peer).await;
    }
    // The names cost ~0.3 s when the hour-old cache is cold; sysfs reads are
    // microseconds. Keep the blocking call off the runtime's worker threads.
    let names = match tokio::task::spawn_blocking(cached_names).await {
        Ok(n) => n,
        Err(_) => std::collections::BTreeMap::new(),
    };
    let gpus = amd_sysfs(&drm_dir(), &|idx| name_from(&names, idx));
    if gpus.is_empty() {
        // Nothing to read: let the backend's own path (rocm-smi CLI) answer.
        return proxy.forward(req, peer).await;
    }
    crate::wall::serve_local_gated(
        Some(ApiResponse(Value::Array(gpus)).into_response()),
        proxy,
        req,
    )
    .await
}

#[cfg(test)]
mod tests {
    use super::*;

    fn w(dir: &Path, rel: &str, content: &str) {
        let p = dir.join(rel);
        std::fs::create_dir_all(p.parent().unwrap()).unwrap();
        std::fs::write(&p, content).unwrap();
    }

    /// A two-card fixture shaped like the gfx12xx boxes this runs on: card1 and
    /// card2 (sysfs starts at 1), one hwmon each, `power1_input` EMPTY so only
    /// `power1_average` counts, labels edge/junction/sclk/PPT, and a
    /// `card1-DP-1` that must be ignored.
    fn fixture(root: &Path) {
        for (card, busy, used, total, edge, junction, sclk, avg) in [
            ("card1", "22", "33206595584", "34208743424", "64000", "68000", "829000000", "89500000"),
            ("card2", "0", "1073741824", "17179869184", "45000", "51000", "2204000000", "4990000"),
        ] {
            w(root, &format!("{card}/device/gpu_busy_percent"), busy);
            w(root, &format!("{card}/device/mem_info_vram_used"), used);
            w(root, &format!("{card}/device/mem_info_vram_total"), total);
            w(root, &format!("{card}/device/hwmon/hwmon2/freq1_label"), "sclk\n");
            w(root, &format!("{card}/device/hwmon/hwmon2/freq1_input"), sclk);
            w(root, &format!("{card}/device/hwmon/hwmon2/power1_label"), "PPT\n");
            w(root, &format!("{card}/device/hwmon/hwmon2/power1_input"), "");
            w(root, &format!("{card}/device/hwmon/hwmon2/power1_average"), avg);
            w(root, &format!("{card}/device/hwmon/hwmon2/power1_cap"), "300000000\n");
            w(root, &format!("{card}/device/hwmon/hwmon2/temp1_label"), "edge\n");
            w(root, &format!("{card}/device/hwmon/hwmon2/temp1_input"), edge);
            w(root, &format!("{card}/device/hwmon/hwmon2/temp2_label"), "junction\n");
            w(root, &format!("{card}/device/hwmon/hwmon2/temp2_input"), junction);
        }
        std::fs::create_dir_all(root.join("card1-DP-1")).unwrap();
        std::fs::create_dir_all(root.join("renderD128")).unwrap();
    }

    #[test]
    fn sysfs_card_order_units_and_labels() {
        let root = std::env::temp_dir().join(format!("mgr-drm-{}", std::process::id()));
        std::fs::create_dir_all(&root).unwrap();
        fixture(&root);
        let gpus = amd_sysfs(&root, &fallback_name);
        assert_eq!(gpus.len(), 2, "card1-DP-1 and renderD128 must not count");
        assert_eq!(gpus[0]["index"], json!(0), "rocm-smi numbering starts at 0");
        assert_eq!(gpus[0]["name"], json!("AMD GPU 0"));
        assert_eq!(gpus[0]["utilization"], json!(22.0));
        // bytes -> MiB exactly as Python's / 1024**2 float division
        assert_eq!(gpus[0]["memory_used"], json!(31668.27734375));
        assert_eq!(gpus[0]["memory_total"], json!(32624.0));
        assert_eq!(gpus[0]["temperature"], json!(68.0), "junction, not edge");
        assert_eq!(gpus[0]["memory_temperature"], json!(0.0), "no 'mem' sensor here");
        assert_eq!(gpus[0]["power_draw"], json!(89.5), "power1_average, µW -> W");
        assert_eq!(gpus[0]["power_limit"], json!(300.0));
        assert_eq!(gpus[0]["clock_mhz"], json!(829.0));
        assert_eq!(gpus[0]["mem_clock_mhz"], json!(0.0), "no mclk sensor on gfx12xx");
        assert_eq!(gpus[1]["index"], json!(1));
        assert_eq!(gpus[1]["power_draw"], json!(4.99));
        std::fs::remove_dir_all(&root).ok();
    }

    #[test]
    fn card_names_follow_app_py_card_series_lookup() {
        // app.py:735: names.get(f'card{idx}')['Card Series'] — keyed by the
        // POSITION the UI sees (idx = len(gpus) at append time), not the sysfs
        // cardN. So on a box whose only card is card1, rocm's 'card0' entry is
        // what names it. Pinned because it is a quirk, not an accident.
        let mut names = std::collections::BTreeMap::new();
        names.insert("card0".to_string(), "AMD Radeon AI PRO R9700".to_string());
        names.insert("card1".to_string(), "AMD Radeon RX 9070".to_string());
        assert_eq!(name_from(&names, 0), "AMD Radeon AI PRO R9700");
        assert_eq!(name_from(&names, 1), "AMD Radeon RX 9070");
        // No entry: the same string Python falls back to.
        assert_eq!(name_from(&names, 2), "AMD GPU 2");
        assert_eq!(name_from(&std::collections::BTreeMap::new(), 0), "AMD GPU 0");
    }

    #[test]
    fn a_card_without_the_three_core_files_is_skipped_not_zeroed() {
        let root = std::env::temp_dir().join(format!("mgr-drm-skip-{}", std::process::id()));
        std::fs::create_dir_all(&root).unwrap();
        fixture(&root);
        std::fs::remove_file(root.join("card1/device/gpu_busy_percent")).unwrap();
        let gpus = amd_sysfs(&root, &fallback_name);
        assert_eq!(gpus.len(), 1);
        assert_eq!(gpus[0]["index"], json!(0), "the index is the position in the list");
        std::fs::remove_dir_all(&root).ok();
    }

    #[test]
    fn empty_drm_dir_is_an_empty_list_not_an_error() {
        let root = std::env::temp_dir().join(format!("mgr-drm-none-{}", std::process::id()));
        std::fs::create_dir_all(&root).unwrap();
        assert!(amd_sysfs(&root, &fallback_name).is_empty());
        std::fs::remove_dir_all(&root).ok();
    }
}
