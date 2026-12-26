//! manager-shim — Rust port of shim.py: a universal OpenAI-compatible
//! proxy that measures throughput-card metrics for backends whose own
//! telemetry is silent. One listener per enrolled service, byte-transparent
//! forward, and /stats on the admin port in the exact payload shape the
//! dashboard card consumes.

pub mod admin;
pub mod cli;
pub mod proxy;
pub mod stats;
pub mod usage;

use crate::stats::ShimStats;
use serde::Deserialize;
use std::collections::HashMap;
use std::sync::Arc;

pub const ADMIN_PORT_DEFAULT: u16 = 9010;

/// One entry of the shim config JSON (same file format as the python shim:
/// [{"key", "public_port", "upstream_host", "upstream_port"}, ...]).
#[derive(Debug, Deserialize)]
pub struct ServiceCfg {
    pub key: String,
    pub public_port: u16,
    #[serde(default)]
    pub upstream_host: Option<String>,
    #[serde(default)]
    pub upstream_port: Option<u16>,
}

pub fn load_config(path: &str) -> anyhow::Result<Vec<ServiceCfg>> {
    let raw = std::fs::read_to_string(path)?;
    Ok(serde_json::from_str(&raw)?)
}

/// The set of LIVE services. A listener that never bound is NOT part of
/// this map: /stats is how the manager decides the shim is up to date
/// (set(alive) == want in _ensure_shim), so a failed listener still being
/// reported as healthy prevented the restart that would fix it (Dec 7
/// incident). Dropping it makes the mismatch trigger a real restart.
#[derive(Default)]
pub struct Shim {
    pub services: HashMap<String, Arc<ShimStats>>,
}

/// Bind one public listener.
///
/// Windows needs SO_EXCLUSIVEADDRUSE here. A plain bind() on Windows happily
/// succeeds on 0.0.0.0:port while another process already owns 127.0.0.1:port
/// (Windows has no overlap rule between a wildcard and a specific address), so
/// a fresh shim would "start fine" on top of a stale one, connections would be
/// split unpredictably between them, and the manager's set(alive)==want check
/// would report green. The first Windows CI run of this port hit exactly that:
/// the failed-listener test's squatter was never rejected. Unix already refuses
/// the overlap, so it keeps tokio's default (SO_REUSEADDR, matching shim.py's
/// allow_reuse_address, which is about TIME_WAIT not about stealing ports).
fn bind_public(port: u16) -> std::io::Result<tokio::net::TcpListener> {
    let addr = std::net::SocketAddr::from(([0, 0, 0, 0], port));
    let sock = socket2::Socket::new(
        socket2::Domain::IPV4,
        socket2::Type::STREAM,
        None,
    )?;
    sock.set_reuse_address(true)?;
    #[cfg(windows)]
    sock.set_exclusive_address_use(true)?;
    sock.bind(&addr.into())?;
    sock.listen(128)?;
    sock.set_nonblocking(true)?;
    // socket2 hands the bound, listening socket to std and tokio adopts it
    // (tokio's own builder would not let us set the Windows-only option).
    let std_listener: std::net::TcpListener = sock.into();
    tokio::net::TcpListener::from_std(std_listener)
}

/// Bind one public listener; on success the axum serve loop is spawned.
/// Returns None if the port never bound after `retries` extra attempts
/// (a restart overlap can hold a port for a few hundred ms).
pub async fn serve_service(
    cfg: &ServiceCfg,
    retries: usize,
    retry_delay: std::time::Duration,
) -> Option<Arc<ShimStats>> {
    let mut stats = ShimStats::new(
        &cfg.key,
        cfg.public_port,
        cfg.upstream_port.unwrap_or(0),
    );
    if let Some(h) = cfg.upstream_host.as_deref() {
        stats.upstream_host = h.to_string();
    }
    let stats = Arc::new(stats);

    let mut attempt = 0;
    loop {
        match bind_public(cfg.public_port) {
            Ok(listener) => {
                let state = Arc::new(proxy::ProxyState::new(stats.clone()));
                let router = axum::Router::new().fallback(proxy::proxy_handler).with_state(state);
                tokio::spawn(async move {
                    let _ = axum::serve(listener, router).await;
                });
                return Some(stats);
            }
            Err(e) if attempt < retries => {
                attempt += 1;
                tracing::warn!(
                    "listener {} failed ({e}); retry {attempt}/{retries}",
                    cfg.public_port
                );
                tokio::time::sleep(retry_delay).await;
            }
            Err(e) => {
                eprintln!(
                    "shim: listener {} failed after retries ({})",
                    cfg.public_port, cfg.key
                );
                tracing::error!("listener {} bind failed permanently: {e}", cfg.public_port);
                return None;
            }
        }
    }
}

impl Shim {
    /// Mirror of shim.py Shim.__init__: build + bind every configured
    /// service; failed listeners are dropped from the reported set.
    pub async fn start(cfgs: &[ServiceCfg], retries: usize, retry_delay: std::time::Duration) -> Self {
        let mut services = HashMap::new();
        for cfg in cfgs {
            if let Some(st) = serve_service(cfg, retries, retry_delay).await {
                services.insert(st.key.clone(), st);
            }
        }
        Self { services }
    }

    pub fn stats_payload(&self) -> serde_json::Map<String, serde_json::Value> {
        self.services
            .iter()
            .map(|(k, st)| (k.clone(), serde_json::Value::Object(st.payload())))
            .collect()
    }
}
