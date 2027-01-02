//! Phase D.9 — `GET /api/system` answered by the shell **when the backend is
//! not answering at all** (same rule as D.6/D.8: relay while the backend
//! listens, self-answer only on a connect error, never rewrite a live answer).
//!
//! The payload is the dashboard's stat bar: CPU/mem/disk pressure, the CPU's
//! name and live clock, CPU/RAM temperatures, one entry per physical drive,
//! and `hardware` (RAM + per-card VRAM — what could hold weights at once).
//! Every number here is a fresh read of `/proc` and `/sys`, which is exactly
//! why the shell can produce it while Python is down: none of it needs the
//! backend's state, only the machine's.
//!
//! Rules copied from `app.py:get_system_info`, `_system_disks` and
//! `loaders/hardware.py:host_profile`, including the ugly parts psutil hides:
//!
//! * `memory.used = MemTotal - MemAvailable` (not total-free-buffers),
//!   `percent = round(used/total*100, 1)`;
//! * a disk's `used = (f_blocks - f_bfree) * frsize` but its `percent` is
//!   `used / (used + f_bavail)` — root's reserved blocks are excluded from the
//!   denominator, so 85.2% raw reads 85.6% on the card;
//! * `cpu_percent` is a **delta** since the previous call and reads 0.0 on the
//!   first call (app.py's comment: a blocking 1s sample made every poll feel
//!   like 3s);
//! * drive sizes are `sectors*512/1024**3` rounded to 1 dp, VRAM/RAM go through
//!   `_nominal_gib` so a 31.86 GiB card reports 32, not 31.9 or 34.2.

use axum::extract::{ConnectInfo, Request, State};
use axum::response::{IntoResponse, Response};
use serde_json::{json, Value};
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::Mutex;

use crate::flask_json::ApiResponse;
use crate::live_ctx;
use crate::proxy::Proxy;

// ---------------------------------------------------------------------------
// Roots, overridable so the tests can fabricate a machine
// ---------------------------------------------------------------------------

fn env_root(key: &str, default: &str) -> PathBuf {
    match std::env::var(key) {
        Ok(v) if !v.trim().is_empty() => PathBuf::from(v),
        _ => PathBuf::from(default),
    }
}

fn proc_root() -> PathBuf {
    env_root("MANAGER_PROC_ROOT", "/proc")
}
fn sys_root() -> PathBuf {
    env_root("MANAGER_SYS_ROOT", "/sys")
}
fn dri_root() -> PathBuf {
    env_root("MANAGER_DRI_ROOT", "/dev/dri")
}

/// Python's `round(x, 1)` — half-to-even on the decimal, which is what the
/// dashboard's numbers were produced with.
fn round1(x: f64) -> f64 {
    format!("{:.1}", x).parse::<f64>().unwrap_or(x)
}

fn read_to_string(path: &Path) -> Option<String> {
    std::fs::read_to_string(path).ok()
}

fn read_int(path: &Path) -> Option<i64> {
    read_to_string(path)?.trim().parse::<i64>().ok()
}

/// `glob.glob(dir/prefix*)` for directories, sorted the way Python sorts.
fn dirs_matching(dir: &Path, prefix: &str) -> Vec<PathBuf> {
    let mut out = Vec::new();
    if let Ok(rd) = std::fs::read_dir(dir) {
        for e in rd.flatten() {
            let name = e.file_name().to_string_lossy().to_string();
            if name.starts_with(prefix) && e.path().is_dir() {
                out.push(e.path());
            }
        }
    }
    out.sort();
    out
}

/// Every entry whose name starts with `prefix`, whatever its type — /dev/dri's
/// render nodes are character devices, not regular files.
fn entries_matching(dir: &Path, prefix: &str) -> Vec<PathBuf> {
    let mut out = Vec::new();
    if let Ok(rd) = std::fs::read_dir(dir) {
        for e in rd.flatten() {
            if e.file_name().to_string_lossy().starts_with(prefix) {
                out.push(e.path());
            }
        }
    }
    out.sort();
    out
}

fn files_matching(dir: &Path, prefix: &str, suffix: &str) -> Vec<PathBuf> {
    let mut out = Vec::new();
    if let Ok(rd) = std::fs::read_dir(dir) {
        for e in rd.flatten() {
            let name = e.file_name().to_string_lossy().to_string();
            if name.starts_with(prefix) && name.ends_with(suffix) && e.path().is_file() {
                out.push(e.path());
            }
        }
    }
    out.sort();
    out
}

// ---------------------------------------------------------------------------
// CPU: name, live clock, delta-percent, temperature
// ---------------------------------------------------------------------------

/// app.py reads every line and keeps the LAST match, so the live clock is the
/// last core's `cpu MHz`, not the first.
fn cpu_name_mhz(proc_root: &Path) -> (String, f64) {
    let mut name = String::new();
    let mut mhz = 0.0;
    if let Some(text) = read_to_string(&proc_root.join("cpuinfo")) {
        for line in text.lines() {
            if line.starts_with("model name") {
                if let Some((_, v)) = line.split_once(':') {
                    name = v.trim().to_string();
                }
            } else if line.starts_with("cpu MHz") {
                if let Some((_, v)) = line.split_once(':') {
                    if let Ok(x) = v.trim().parse::<f64>() {
                        mhz = x;
                    }
                }
            }
        }
    }
    (name, mhz)
}

/// psutil's non-blocking cpu_percent: busy/total since the previous call.
/// The first call has no previous sample and reports 0.0, exactly like psutil.
static CPU_PREV: Mutex<Option<(u64, u64)>> = Mutex::new(None);

fn cpu_percent(proc_root: &Path) -> f64 {
    cpu_percent_from(&CPU_PREV, proc_root)
}

/// The previous sample is a parameter rather than only the process-global one,
/// because cargo runs tests on parallel threads and the machine-status snapshot
/// (line ~843) also takes a sample: a test reading the global can have its
/// previous sample replaced between its two calls.
fn cpu_percent_from(prev: &Mutex<Option<(u64, u64)>>, proc_root: &Path) -> f64 {
    let Some(text) = read_to_string(&proc_root.join("stat")) else {
        return 0.0;
    };
    let Some(line) = text.lines().find(|l| l.starts_with("cpu ")) else {
        return 0.0;
    };
    let mut fields: Vec<u64> = Vec::new();
    for f in line.split_whitespace().skip(1) {
        if let Ok(v) = f.parse::<u64>() {
            fields.push(v);
        }
    }
    // user nice system idle iowait irq softirq steal [guest guest_nice]
    // psutil's total excludes guest/guest_nice (they are already inside user).
    let total: u64 = fields.iter().take(8).sum();
    let idle = fields.get(3).copied().unwrap_or(0) + fields.get(4).copied().unwrap_or(0);
    let was = prev.lock().unwrap().replace((total, idle));
    let Some((p_total, p_idle)) = was else {
        return 0.0;
    };
    let d_total = total.saturating_sub(p_total);
    let d_idle = idle.saturating_sub(p_idle);
    if d_total == 0 {
        return 0.0;
    }
    round1(((d_total - d_idle) as f64 / d_total as f64) * 100.0)
}

/// k10temp hwmon, else the first thermal zone that is not a wifi chip.
fn cpu_temp(sys_root: &Path) -> f64 {
    for hw in dirs_matching(&sys_root.join("class/hwmon"), "hwmon") {
        let Some(name) = read_to_string(&hw.join("name")) else {
            continue;
        };
        if name.trim() == "k10temp" {
            if let Some(v) = read_int(&hw.join("temp1_input")) {
                return v as f64 / 1000.0;
            }
            break;
        }
    }
    for tz in dirs_matching(&sys_root.join("class/thermal"), "thermal_zone") {
        let Some(ty) = read_to_string(&tz.join("type")) else {
            continue;
        };
        if !ty.to_lowercase().contains("wifi") {
            if let Some(v) = read_int(&tz.join("temp")) {
                return v as f64 / 1000.0;
            }
        }
    }
    0.0
}

/// RAM/DRAM temperature where the platform exposes one (server BMCs, some
/// laptop ECs). `null` when there is nothing to read, so the UI shows nothing
/// instead of a 0 that looks like a frozen sensor.
fn ram_temp(sys_root: &Path) -> Option<f64> {
    let matched = |name: &str| {
        let n = name.to_lowercase();
        n.contains("ram") || n.contains("dram") || n.contains("memory")
    };
    for hw in dirs_matching(&sys_root.join("class/hwmon"), "hwmon") {
        let Some(name) = read_to_string(&hw.join("name")) else {
            continue;
        };
        if matched(name.trim()) {
            for t in files_matching(&hw, "temp", "_input") {
                if let Some(v) = read_int(&t) {
                    return Some(v as f64 / 1000.0);
                }
            }
            break;
        }
    }
    for tz in dirs_matching(&sys_root.join("class/thermal"), "thermal_zone") {
        let Some(ty) = read_to_string(&tz.join("type")) else {
            continue;
        };
        if matched(ty.trim()) {
            if let Some(v) = read_int(&tz.join("temp")) {
                return Some(v as f64 / 1000.0);
            }
            break;
        }
    }
    None
}

// ---------------------------------------------------------------------------
// Memory + the root disk summary
// ---------------------------------------------------------------------------

struct Mem {
    total: u64,
    used: u64,
}

/// psutil.virtual_memory(): used = MemTotal - MemAvailable.
fn memory(proc_root: &Path) -> Option<Mem> {
    let text = read_to_string(&proc_root.join("meminfo"))?;
    let mut total = 0u64;
    let mut avail = 0u64;
    for line in text.lines() {
        if let Some(rest) = line.strip_prefix("MemTotal:") {
            total = rest.split_whitespace().next()?.parse().unwrap_or(0) * 1024;
        } else if let Some(rest) = line.strip_prefix("MemAvailable:") {
            avail = rest.split_whitespace().next()?.parse().unwrap_or(0) * 1024;
        }
    }
    if total == 0 {
        return None;
    }
    Some(Mem {
        total,
        used: total.saturating_sub(avail),
    })
}

/// psutil.disk_usage(): total from f_blocks, used from f_bfree, percent
/// against used+f_bavail (root's reserved blocks do not count as usable).
#[cfg(unix)]
fn disk_usage(path: &Path) -> Option<(f64, f64, f64)> {
    let c = std::ffi::CString::new(path.to_string_lossy().as_bytes()).ok()?;
    let mut st = unsafe { std::mem::zeroed::<libc::statvfs>() };
    if unsafe { libc::statvfs(c.as_ptr(), &mut st) } != 0 {
        return None;
    }
    let frsize = st.f_frsize as u64;
    let total = st.f_blocks as u64 * frsize;
    if total == 0 {
        return None;
    }
    let used = st.f_blocks.saturating_sub(st.f_bfree as u64) * frsize;
    let avail = st.f_bavail as u64 * frsize;
    let denom = used + avail;
    let percent = if denom > 0 {
        round1(used as f64 / denom as f64 * 100.0)
    } else {
        0.0
    };
    let gb = |b: u64| b as f64 / 1024f64.powi(3);
    Some((percent, gb(used), gb(total)))
}

/// statvfs is a libc call. `None` means "this drive has nothing to report",
/// which every caller already handles, and `live_ctx::machine_probeable()`
/// keeps the whole `/api/system` fallback off the wire on those OSes -- the
/// honest answer there is the relay's 502, not a drive list of ones and zeros.
#[cfg(not(unix))]
fn disk_usage(_path: &Path) -> Option<(f64, f64, f64)> {
    None
}

// ---------------------------------------------------------------------------
// One entry per physical drive (app.py:_system_disks)
// ---------------------------------------------------------------------------

fn py_strip_partition_suffix(base: &str) -> String {
    // re.sub(r'(p)?\d+$', '', base) — drop trailing digits and an optional p.
    let chars: Vec<char> = base.chars().collect();
    let mut i = chars.len();
    while i > 0 && chars[i - 1].is_ascii_digit() {
        i -= 1;
    }
    if i > 0 && chars[i - 1] == 'p' && i < chars.len() {
        i -= 1;
    }
    chars[..i].iter().collect()
}

/// app.py's `glob.glob(dev + '/p[0-9]*')`: mmc-style children hang under the
/// parent as `p1`, `p2`. (NVMe/SATA partitions are siblings instead, and are
/// caught by the `partition` file.)
fn mmc_style_child(dev: &Path) -> bool {
    if let Ok(rd) = std::fs::read_dir(dev) {
        for e in rd.flatten() {
            let name = e.file_name().to_string_lossy().to_string();
            let rest = match name.strip_prefix('p') {
                Some(r) => r,
                None => continue,
            };
            if rest.chars().next().is_some_and(|c| c.is_ascii_digit()) {
                return true;
            }
        }
    }
    false
}

fn disk_label_for_model(model: &str, device: &str) -> String {
    // NVMe exposes the product string behind an 'eui.' junk suffix; the readable
    // part comes first.
    if model.contains("eui.") {
        let head = model.split("eui.").next().unwrap_or("").trim();
        if !head.is_empty() {
            return head.chars().take(48).collect();
        }
        return device.to_string();
    }
    model.chars().take(48).collect()
}

fn system_disks(sys_root: &Path, proc_root: &Path) -> Vec<Value> {
    let block = sys_root.join("class/block");
    let mut order: Vec<String> = Vec::new();
    let mut drives: Vec<Value> = Vec::new();
    for dev in dirs_matching(&block, "") {
        let name = dev.file_name().unwrap().to_string_lossy().to_string();
        if name.starts_with("loop")
            || name.starts_with("ram")
            || name.starts_with("zram")
            || name.starts_with("dm-")
            || name.starts_with("md")
        {
            continue;
        }
        // Whole drives only: a partition carries a `partition` file, and
        // mmc-style children named pN hang under the parent.
        if dev.join("partition").exists() {
            continue;
        }
        if mmc_style_child(&dev) {
            continue;
        }
        let sectors = match read_int(&dev.join("size")) {
            Some(s) if s > 0 => s,
            _ => continue,
        };
        let mut model = String::new();
        for cand in ["device/model", "device/wwid", "model"] {
            let p = dev.join(cand);
            if p.exists() {
                if let Some(raw) = read_to_string(&p) {
                    let t = raw.trim().to_string();
                    if !t.is_empty() {
                        model = t;
                        break;
                    }
                }
            }
        }
        let model = disk_label_for_model(&model, &name);
        order.push(name.clone());
        drives.push(json!({
            "device": name,
            "model": model,
            "size_gb": round1(sectors as f64 * 512.0 / 1024f64.powi(3)),
            "mount": Value::Null,
            "fstype": Value::Null,
            "used_gb": Value::Null,
            "total_gb": Value::Null,
            "percent": Value::Null,
        }));
    }
    if drives.is_empty() {
        return Vec::new();
    }

    // partition -> parent drive, so a subvolume/partition mount finds its drive
    let mut by_partition: Vec<(String, usize)> = Vec::new();
    for part in dirs_matching(&block, "") {
        if !part.join("partition").exists() {
            continue;
        }
        let base = part.file_name().unwrap().to_string_lossy().to_string();
        let parent = py_strip_partition_suffix(&base);
        if parent.is_empty() {
            continue;
        }
        if let Some(idx) = order.iter().position(|d| *d == parent) {
            by_partition.push((base, idx));
        }
    }

    // psutil.disk_partitions(all=False) on Linux is /proc/mounts minus the
    // pseudo filesystems; btrfs subvolume mounts carry their subvol in
    // brackets, which app strips before taking the basename.
    type DriveMount = (String, String, f64, f64, f64);
    let mut chosen: Vec<Option<DriveMount>> = vec![None; drives.len()];
    if let Some(text) = read_to_string(&proc_root.join("mounts")) {
        for line in text.lines() {
            let f: Vec<&str> = line.split_whitespace().collect();
            if f.len() < 3 {
                continue;
            }
            let dev = f[0].split('[').next().unwrap_or("");
            let base = match dev.rsplit('/').next() {
                Some(b) if !b.is_empty() => b.to_string(),
                _ => continue,
            };
            if base == "efivarfs" {
                continue;
            }
            let Some(idx) = order.iter().position(|d| *d == base).or_else(|| {
                by_partition
                    .iter()
                    .find(|(b, _)| *b == base)
                    .map(|(_, i)| *i)
            }) else {
                continue;
            };
            let mountpoint = f[1].replace("\\040", " ");
            let Some((percent, used_gb, total_gb)) = disk_usage(Path::new(&mountpoint)) else {
                continue;
            };
            let keep = match &chosen[idx] {
                None => true,
                Some((cur, _, _, cur_total, _)) => {
                    (mountpoint == "/" && cur != "/")
                        || (cur != "/" && mountpoint != "/" && total_gb > *cur_total)
                }
            };
            if keep {
                chosen[idx] = Some((mountpoint, f[2].to_string(), used_gb, total_gb, percent));
            }
        }
    }

    let mut out: Vec<Value> = Vec::new();
    for (i, name) in order.iter().enumerate() {
        let mut d = drives[i].clone();
        if let Some((mount, fstype, used, total, percent)) = &chosen[i] {
            d["mount"] = json!(mount);
            d["fstype"] = json!(fstype);
            d["total_gb"] = json!(round1(*total));
            d["used_gb"] = json!(round1(*used));
            d["percent"] = json!(round1(*percent));
        }
        let model = d["model"].as_str().unwrap_or("").to_string();
        d["label"] = json!(if model.is_empty() { name } else { &model });
        out.push(d);
    }
    // Mounted drives first (the interesting ones), biggest first inside a group.
    out.sort_by(|a, b| {
        let a_un = a["percent"].is_null();
        let b_un = b["percent"].is_null();
        a_un.cmp(&b_un).then(
            b["size_gb"]
                .as_f64()
                .unwrap_or(0.0)
                .partial_cmp(&a["size_gb"].as_f64().unwrap_or(0.0))
                .unwrap_or(std::cmp::Ordering::Equal),
        )
    });
    out
}

// ---------------------------------------------------------------------------
// hardware: what this machine IS (loaders/hardware.py:host_profile)
// ---------------------------------------------------------------------------

/// loaders/hardware.py:_nominal_gib — snap a raw GiB read up to the size the
/// part is sold as, as long as the read still explains >=90% of it.
fn nominal_gib(x: f64) -> f64 {
    for c in [
        1.0f64, 2.0, 3.0, 4.0, 6.0, 8.0, 10.0, 12.0, 16.0, 20.0, 24.0, 32.0, 40.0, 48.0, 56.0,
        64.0, 80.0, 96.0, 128.0, 160.0, 192.0, 256.0, 320.0, 384.0, 512.0, 768.0, 1024.0,
    ] {
        if c >= x {
            return if x >= 0.90 * c { c } else { round1(x) };
        }
    }
    round1(x)
}

/// loaders/base.py:_extra_path — the manager runs as a systemd user service
/// with a minimal PATH, so user-installed tools (rocm-smi lives in
/// /opt/rocm/bin, lms in ~/.lmstudio/bin) need the same augmentation here.
fn tool_path() -> String {
    let base = std::env::var("PATH").unwrap_or_else(|_| "/usr/bin:/bin".to_string());
    // expanduser('~'): the workspace rule, so a Windows manager probes
    // %USERPROFILE%\.lmstudio\bin like the backend does instead of a $HOME that
    // is usually absent there. With no home, Python leaves the literal '~' in
    // the path — same here, which keeps the probe list pointing at nothing real
    // rather than at '/'.
    let home = manager_net::home::home_dir()
        .map(|h| h.to_string_lossy().into_owned())
        .unwrap_or_else(|| "~".to_string());
    let extras = [
        "/usr/local/bin".to_string(),
        format!("{home}/.lmstudio/bin"),
        format!("{home}/.local/bin"),
        format!("{home}/.cargo/bin"),
        "/opt/rocm/bin".to_string(),
    ];
    let mut parts: Vec<String> = Vec::new();
    for p in extras.iter().chain(std::iter::once(&base)) {
        for seg in p.split(':') {
            if !seg.is_empty() && !parts.iter().any(|s| s == seg) {
                parts.push(seg.to_string());
            }
        }
    }
    parts.join(":")
}

fn which(tool: &str) -> bool {
    let path = tool_path();
    for dir in path.split(':') {
        let cand = Path::new(dir).join(tool);
        if cand.is_file() {
            return true;
        }
    }
    false
}

fn run(args: &[&str]) -> Option<String> {
    let out = Command::new(args[0])
        .args(&args[1..])
        .env("PATH", tool_path())
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    Some(String::from_utf8_lossy(&out.stdout).to_string())
}

/// rocm-smi prints product names and memory in two tables that share the
/// GPU[N] index space; both are needed and both are parsed like Python does.
fn amd_cards() -> Vec<Value> {
    let mut names: Vec<(usize, String)> = Vec::new();
    if let Some(text) = run(&["rocm-smi", "--showproductname"]) {
        for line in text.lines() {
            if let Some(rest) = line.split("GPU[").nth(1) {
                let Some(idx_end) = rest.find(']') else { continue };
                let Ok(idx) = rest[..idx_end].parse::<usize>() else { continue };
                if let Some(series) = line.rsplit("Card Series:").next() {
                    let series = series.trim();
                    if !series.is_empty() {
                        names.push((idx, series.to_string()));
                    }
                }
            }
        }
    }
    let mut vram: Vec<(usize, f64)> = Vec::new();
    if let Some(text) = run(&["rocm-smi", "--showmeminfo", "vram"]) {
        for line in text.lines() {
            let Some(rest) = line.split("GPU[").nth(1) else { continue };
            let Some(idx_end) = rest.find(']') else { continue };
            let Ok(idx) = rest[..idx_end].parse::<usize>() else { continue };
            if let Some(bytes) = line.rsplit("VRAM Total Memory (B):").next() {
                if let Ok(b) = bytes.trim().parse::<f64>() {
                    if b > 0.0 {
                        vram.push((idx, b / 2f64.powi(30)));
                    }
                }
            }
        }
    }
    vram.sort_by_key(|(i, _)| *i);
    vram.into_iter()
        .map(|(i, gib)| {
            let name = names
                .iter()
                .find(|(n, _)| *n == i)
                .map(|(_, s)| s.clone())
                .unwrap_or_else(|| format!("AMD GPU {i}"));
            json!({"index": i, "vendor": "amd", "name": name, "vram_gb": nominal_gib(gib)})
        })
        .collect()
}

fn nvidia_cards() -> Vec<Value> {
    let mut cards = Vec::new();
    let Some(text) = run(&[
        "nvidia-smi",
        "--query-gpu=index,name,memory.total",
        "--format=csv,noheader,nounits",
    ]) else {
        return cards;
    };
    for line in text.lines() {
        let parts: Vec<&str> = line.split(',').map(|p| p.trim()).collect();
        if parts.len() < 3 {
            continue;
        }
        let (Ok(idx), Ok(mib)) = (parts[0].parse::<usize>(), parts[2].parse::<f64>()) else {
            continue;
        };
        if mib > 0.0 {
            cards.push(json!({
                "index": idx, "vendor": "nvidia", "name": parts[1],
                "vram_gb": nominal_gib(mib / 1024.0),
            }));
        }
    }
    cards
}

/// Cards the kernel sees on PCI, VRAM from the DRM driver when it publishes
/// one — what makes an Intel card visible with neither ROCm nor CUDA installed.
fn pci_cards(sys_root: &Path) -> Vec<Value> {
    let vendors = [
        ("0x1002", "amd"),
        ("0x10de", "nvidia"),
        ("0x8086", "intel"),
    ];
    let mut cards: Vec<Value> = Vec::new();
    for d in dirs_matching(&sys_root.join("bus/pci/devices"), "") {
        let Some(cls) = read_to_string(&d.join("class")) else {
            continue;
        };
        let cls: String = cls.trim().chars().take(6).collect();
        if cls != "0x0300" && cls != "0x0302" {
            continue;
        }
        let Some(ven) = read_to_string(&d.join("vendor")) else {
            continue;
        };
        let ven = ven.trim().to_string();
        let vendor = vendors
            .iter()
            .find(|(id, _)| *id == ven)
            .map(|(_, v)| v.to_string())
            .unwrap_or_else(|| "other".to_string());
        let mut vram = 0.0;
        let drm = dirs_matching(&d.join("drm"), "");
        if let Some(first) = drm.first() {
            if let Some(raw) = read_to_string(&first.join("device/mem_info_vram_total")) {
                vram = raw.trim().parse::<f64>().unwrap_or(0.0);
            }
        }
        cards.push(json!({
            "index": cards.len(), "vendor": vendor, "name": "",
            "vram_gb": nominal_gib(vram / 2f64.powi(30)),
        }));
    }
    cards
}

fn cpu_info(proc_root: &Path) -> Value {
    let mut info = json!({"threads": 0usize, "model": "", "avx2": Value::Null});
    info["threads"] = json!(std::thread::available_parallelism()
        .map(|n| n.get())
        .unwrap_or(0));
    if let Some(text) = read_to_string(&proc_root.join("cpuinfo")) {
        for line in text.lines() {
            if line.starts_with("model name") && info["model"].as_str().unwrap().is_empty() {
                info["model"] = json!(line.split_once(':').map(|(_, v)| v).unwrap_or("").trim());
            } else if line.starts_with("flags") {
                let flags = line.split_once(':').map(|(_, v)| v).unwrap_or("");
                info["avx2"] = json!(flags.split_whitespace().any(|f| f == "avx2"));
                break;
            }
            if line.is_empty() {
                break; // first block only; every core repeats it
            }
        }
    }
    info
}

fn render_gid(dri: &Path) -> Option<u32> {
    // hardware.py: sorted(glob('renderD*'))[0].stat().st_gid — the group a
    // non-root manager must be in to open the card at all.
    let nodes = entries_matching(dri, "renderD");
    let first = nodes.first()?;
    let md = std::fs::metadata(first).ok()?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        Some(md.gid())
    }
    #[cfg(not(unix))]
    {
        let _ = md;
        None
    }
}

/// host_profile, TTL-cached for 300s like hardware.py: hardware does not
/// change under a running manager, but a manager that lives for weeks should
/// notice a card being added.
static PROFILE: Mutex<Option<(std::time::Instant, Value)>> = Mutex::new(None);
const PROFILE_TTL: std::time::Duration = std::time::Duration::from_secs(300);

fn host_profile() -> Value {
    {
        let guard = PROFILE.lock().unwrap();
        if let Some((at, value)) = guard.as_ref() {
            if at.elapsed() < PROFILE_TTL {
                return value.clone();
            }
        }
    }
    let value = probe_hardware();
    *PROFILE.lock().unwrap() = Some((std::time::Instant::now(), value.clone()));
    value
}

fn probe_hardware() -> Value {
    let (sys, proc, dri) = (sys_root(), proc_root(), dri_root());
    let mut errors: Vec<String> = Vec::new();

    let mut ram = 0.0f64;
    match memory(&proc) {
        Some(m) => ram = nominal_gib(m.total as f64 / 1048576.0 / 1024.0),
        None => errors.push("ram".to_string()),
    };

    let mut cards: Vec<Value> = Vec::new();
    let mut method = String::new();
    if which("rocm-smi") {
        cards = amd_cards();
        method = "rocm-smi".to_string();
    }
    if cards.is_empty() && which("nvidia-smi") {
        cards = nvidia_cards();
        method = "nvidia-smi".to_string();
    }
    if cards.is_empty() {
        cards = pci_cards(&sys);
        method = if !cards.is_empty() { "pci".to_string() } else { String::new() };
        if cards.is_empty() {
            errors.push("no display device found on PCI".to_string());
        }
    }

    let vram: f64 = cards
        .iter()
        .map(|c| c["vram_gb"].as_f64().unwrap_or(0.0))
        .sum();
    let checked = ram > 0.0 && vram > 0.0;
    if !checked && errors.is_empty() {
        errors.push("card memory unreadable".to_string());
    }

    json!({
        "checked": checked,
        "ram_gb": round1(ram),
        "vram_gb": round1(vram),
        "capacity_gb": if checked { round1(ram + vram) } else { 0.0 },
        "cards": cards,
        "method": method,
        "cpu": cpu_info(&proc),
        "render_gid": render_gid(&dri),
        "errors": errors,
    })
}

// ---------------------------------------------------------------------------
// The payload, and the route
// ---------------------------------------------------------------------------

/// app.py's BOOT_TIME is `time.time()` at import — the answering process's own
/// start. /proc/self's starttime + /proc/stat's btime give the same number for
/// this process without a global captured at startup.
fn boot_time(proc_root: &Path) -> f64 {
    let pid = std::process::id().to_string();
    if let Some(text) = read_to_string(&proc_root.join("stat")) {
        if let Some(btime) = text
            .lines()
            .find(|l| l.starts_with("btime "))
            .and_then(|l| l.split_whitespace().nth(1))
            .and_then(|v| v.parse::<f64>().ok())
        {
            if let Some(stat) = read_to_string(&proc_root.join(&pid)) {
                // field 22 (starttime, clock ticks since boot); comm can hold
                // spaces, so count from the closing paren.
                if let Some(rest) = stat.rsplit(')').next() {
                    let fields: Vec<&str> = rest.split_whitespace().collect();
                    // fields[0] is state (field 3); starttime is field 22 -> index 19
                    if let Some(ticks) = fields.get(19).and_then(|v| v.parse::<f64>().ok()) {
                        // Same CLK_TCK the process probes ask for; procs.rs
                        // owns the one call, and answers 100 where sysconf
                        // does not exist (no /proc there either).
                        let hz = crate::procs::clock_ticks();
                        if hz > 0 {
                            return btime + ticks / hz as f64;
                        }
                    }
                }
            }
            return btime;
        }
    }
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// The `/api/system` body: same 14 keys, same units, same rounding.
pub fn system_payload() -> Value {
    let (proc, sys) = (proc_root(), sys_root());
    let (cpu_name, cpu_mhz) = cpu_name_mhz(&proc);
    let mem = memory(&proc);
    let disk = disk_usage(Path::new("/"));
    json!({
        "boot_time": boot_time(&proc),
        "cpu_percent": cpu_percent(&proc),
        "cpu_name": cpu_name,
        "cpu_mhz": cpu_mhz,
        "cpu_temp_c": cpu_temp(&sys),
        "ram_temp_c": ram_temp(&sys),
        "memory_percent": mem.as_ref().map(|m| round1(m.used as f64 / m.total as f64 * 100.0)).unwrap_or(0.0),
        "memory_used_gb": mem.as_ref().map(|m| m.used as f64 / 1024f64.powi(3)).unwrap_or(0.0),
        "memory_total_gb": mem.as_ref().map(|m| m.total as f64 / 1024f64.powi(3)).unwrap_or(0.0),
        "disk_percent": disk.map(|d| d.0).unwrap_or(0.0),
        "disk_used_gb": disk.map(|d| d.1).unwrap_or(0.0),
        "disk_total_gb": disk.map(|d| d.2).unwrap_or(0.0),
        "disks": system_disks(&sys, &proc),
        "hardware": host_profile(),
    })
}

/// `GET /api/system`: answered by the shell from /proc + /sys (E.5), relayed
/// only where those do not exist — on another OS the payload would report free
/// memory and no disks, so the backend's answer is better than our zeros.
///
/// Phase D.9 built this as the dead-backend answer; E.5 promoted it to the
/// normal path for the same reason as /api/gpu: the stat bar polls it on every
/// refresh and the numbers are already sitting in kernel files. The gate runs
/// either way — `serve_local_gated` asks the backend `/api/authorize` first.
pub async fn handle_local_or_relay(
    State(proxy): State<Proxy>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    req: Request,
) -> Response {
    if !live_ctx::machine_probeable() {
        return proxy.forward(req, peer).await;
    }
    crate::wall::serve_local_gated(
        Some(ApiResponse(system_payload()).into_response()),
        proxy,
        req,
    )
    .await
}

#[cfg(test)]
mod tests {
    use super::*;

    fn w(root: &Path, rel: &str, content: &str) {
        let p = root.join(rel);
        std::fs::create_dir_all(p.parent().unwrap()).unwrap();
        std::fs::write(&p, content).unwrap();
    }

    #[test]
    fn nominal_gib_snaps_to_the_sold_size() {
        // 31.86 GiB is a 32 GB card (reads >=90% of it); 34.5 is not a 40.
        assert_eq!(nominal_gib(31.86), 32.0);
        assert_eq!(nominal_gib(15.92), 16.0);
        assert_eq!(nominal_gib(62.7), 64.0);
        assert_eq!(nominal_gib(34.5), 34.5);
        // Nothing measured stays nothing: Python's round(0.0, 1), not 1 GB.
        assert_eq!(nominal_gib(0.0), 0.0);
    }

    #[test]
    fn partition_suffix_strip_matches_the_python_regex() {
        assert_eq!(py_strip_partition_suffix("nvme1n1p2"), "nvme1n1");
        assert_eq!(py_strip_partition_suffix("sda1"), "sda");
        assert_eq!(py_strip_partition_suffix("mmcblk0p1"), "mmcblk0");
        // The rule is only ever applied to PARTITION names. On a whole-drive
        // name the same regex eats a digit — Python does that too, and the
        // drive-scan loop never feeds it one.
        assert_eq!(py_strip_partition_suffix("nvme1n1"), "nvme1n");
        assert_eq!(py_strip_partition_suffix("nvme0n1p1"), "nvme0n1");
    }

    #[test]
    fn eui_junk_is_stripped_from_the_nvme_model() {
        assert_eq!(
            disk_label_for_model("eui.00253853017d52e1", "nvme0n1"),
            "nvme0n1"
        );
        assert_eq!(
            disk_label_for_model("Samsung SSD 980 PRO eui.00253853", "nvme1n1"),
            "Samsung SSD 980 PRO"
        );
    }

    #[test]
    fn cpu_percent_first_call_is_zero_then_a_delta() {
        let dir = std::env::temp_dir().join(format!("mgr-sys-cpu-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        // The machine snapshot test samples the global at the same time, so this
        // test keeps its own sample chain instead of clearing the shared one.
        let prev = Mutex::new(None);
        // user nice system idle iowait irq softirq steal
        w(&dir, "stat", "cpu  100 0 100 800 0 0 0 0\nbtime 1700000000\n");
        assert_eq!(cpu_percent_from(&prev, &dir), 0.0, "first call has no previous sample");
        w(&dir, "stat", "cpu  150 0 150 900 0 0 0 0\nbtime 1700000000\n");
        // +200 jiffies of which +100 were idle => 50.0% busy.
        assert_eq!(cpu_percent_from(&prev, &dir), 50.0);
        std::fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn cpu_temp_prefers_k10temp_then_a_non_wifi_thermal_zone() {
        let dir = std::env::temp_dir().join(format!("mgr-sys-temp-{}", std::process::id()));
        std::fs::remove_dir_all(&dir).ok();
        w(&dir, "class/thermal/thermal_zone0/type", "acpitz\n");
        w(&dir, "class/thermal/thermal_zone0/temp", "55000\n");
        assert_eq!(cpu_temp(&dir), 55.0, "thermal zone when no k10temp");
        w(&dir, "class/hwmon/hwmon3/name", "k10temp\n");
        w(&dir, "class/hwmon/hwmon3/temp1_input", "47250\n");
        assert_eq!(cpu_temp(&dir), 47.25, "k10temp wins");
        std::fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn ram_temp_is_null_when_the_platform_has_no_sensor() {
        let dir = std::env::temp_dir().join(format!("mgr-sys-ram-{}", std::process::id()));
        std::fs::remove_dir_all(&dir).ok();
        w(&dir, "class/hwmon/hwmon1/name", "k10temp\n");
        w(&dir, "class/hwmon/hwmon1/temp1_input", "40000\n");
        assert_eq!(ram_temp(&dir), None, "a CPU sensor is not a RAM sensor");
        w(&dir, "class/thermal/thermal_zone2/type", "dram\n");
        w(&dir, "class/thermal/thermal_zone2/temp", "41000\n");
        assert_eq!(ram_temp(&dir), Some(41.0));
        std::fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn memory_used_is_total_minus_available() {
        let dir = std::env::temp_dir().join(format!("mgr-sys-mem-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        w(
            &dir,
            "meminfo",
            "MemTotal:       65536000 kB\nMemFree: 1000 kB\nMemAvailable:   15536000 kB\n",
        );
        let m = memory(&dir).unwrap();
        assert_eq!(m.total, 65536000 * 1024);
        assert_eq!(m.used, (65536000 - 15536000) * 1024);
        std::fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn disks_skip_virtual_devices_and_report_one_entry_per_drive() {
        let dir = std::env::temp_dir().join(format!("mgr-sys-blk-{}", std::process::id()));
        std::fs::remove_dir_all(&dir).ok();
        w(&dir, "class/block/loop0/size", "1024\n");
        w(&dir, "class/block/zram0/size", "131504128\n");
        w(&dir, "class/block/sda/size", "1953525168\n");
        w(&dir, "class/block/sda/model", "PNY CS900 1TB SS\n");
        w(&dir, "class/block/sda1/size", "1953521664\n");
        w(&dir, "class/block/sda1/partition", "1\n");
        w(&dir, "class/block/nvme0n1/size", "3907029168\n");
        w(&dir, "class/block/nvme0n1/device/model", "Samsung SSD 980 PRO with Heatsink 2TB\n");
        w(&dir, "class/block/nvme0n1p1/size", "8388608\n");
        w(&dir, "class/block/nvme0n1p1/partition", "1\n");
        let out = system_disks(&dir, &dir); // no mounts file -> nothing mounted
        let names: Vec<&str> = out.iter().map(|d| d["device"].as_str().unwrap()).collect();
        assert_eq!(names, ["nvme0n1", "sda"]);
        assert_eq!(out[0]["size_gb"], 1863.0);
        assert_eq!(out[0]["model"], "Samsung SSD 980 PRO with Heatsink 2TB");
        assert_eq!(out[0]["mount"], Value::Null);
        assert_eq!(out[1]["label"], "PNY CS900 1TB SS");
        std::fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn a_partition_mount_is_attributed_to_its_whole_drive() {
        if !cfg!(target_os = "linux") {
            // The fake mount table below is a Linux table, and attributing a
            // mount runs statvfs on the mountpoint: "/" and "/home" are not
            // paths a Windows runner can stat. The whole probe is disarmed on
            // that target anyway (machine_probeable() is Linux-only).
            return;
        }
        let dir = std::env::temp_dir().join(format!("mgr-sys-mnt-{}", std::process::id()));
        std::fs::remove_dir_all(&dir).ok();
        w(&dir, "class/block/nvme1n1/size", "3907029168\n");
        w(&dir, "class/block/nvme1n1/device/model", "Samsung SSD 980 PRO\n");
        w(&dir, "class/block/nvme1n1p1/size", "8388608\n");
        w(&dir, "class/block/nvme1n1p1/partition", "1\n");
        w(&dir, "class/block/nvme1n1p2/size", "3898636392\n");
        w(&dir, "class/block/nvme1n1p2/partition", "1\n");
        w(
            &dir,
            "mounts",
            "/dev/nvme1n1p2 / btrfs rw,noatime 0 0\n/dev/nvme1n1p2 /home btrfs rw 0 0\nsysfs /sys sysfs rw 0 0\n",
        );
        let out = system_disks(&dir, &dir);
        assert_eq!(out.len(), 1);
        assert_eq!(out[0]["device"], "nvme1n1");
        assert_eq!(out[0]["mount"], "/", "the '/' mount beats the /home duplicate");
        assert_eq!(out[0]["fstype"], "btrfs");
        assert!(out[0]["total_gb"].as_f64().unwrap() > 100.0);
        std::fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn payload_has_the_fourteen_keys_app_emits() {
        let v = system_payload();
        let mut keys: Vec<&String> = v.as_object().unwrap().keys().collect();
        keys.sort();
        let want = [
            "boot_time",
            "cpu_mhz",
            "cpu_name",
            "cpu_percent",
            "cpu_temp_c",
            "disk_percent",
            "disk_total_gb",
            "disk_used_gb",
            "disks",
            "hardware",
            "memory_percent",
            "memory_total_gb",
            "memory_used_gb",
            "ram_temp_c",
        ];
        assert_eq!(keys, want, "the stat bar keys must not drift");
        for d in v["disks"].as_array().unwrap() {
            assert!(d["device"].is_string() && d["size_gb"].is_number());
        }
        let hw = &v["hardware"];
        for k in ["checked", "ram_gb", "vram_gb", "capacity_gb", "cards", "method", "cpu", "render_gid", "errors"] {
            assert!(hw.get(k).is_some(), "hardware lost {k}");
        }
    }
}
