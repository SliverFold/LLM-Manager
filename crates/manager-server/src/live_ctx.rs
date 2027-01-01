//! Phase D.7 groundwork — the engine context probe (`app.py:live_context`).
//!
//! `/api/services` asks one question per card that no settings file can answer:
//! *what context window is that engine actually running?* Python answers it by
//! probing the engine itself (llama.cpp `/props` → `n_ctx`, then any
//! OpenAI-compatible `/v1/models` → `max_model_len` / `max_context_length`) and
//! only falls back to the configured launch value when the port does not answer.
//! Nearly every remaining live-state read needs the same probe, so it is
//! mirrored here once, on its own, before any route tries to assemble it.
//!
//! Mirror of `app.py:live_context` (10 s per-key answer cache, 1.2 s per HTTP
//! probe) plus `installer._port_listening` (per-port answer cache, listener
//! table snapshot 3 s, 0.35 s connect when the table cannot be read). The
//! listener table is the whole reason the probe is cheap: on Windows a connect
//! to a *closed* loopback port is not refused, it waits out its timeout, and
//! `/api/services` asks for every card on every poll. Linux answers from
//! `/proc/net/tcp`; a machine whose table cannot be read falls back to a real
//! connect, exactly like the Python.
//!
//! Not wired into a route yet: `/api/services` is still relayed (D.8 assembles
//! it). This module is deliberately standalone so its semantics can be pinned
//! before the payload gets complicated.

use serde_json::Value;
use std::collections::{HashMap, HashSet};
use std::sync::Mutex;
use std::time::{Duration, Instant};

/// `live_context`'s per-key answer cache TTL (it is polled with `/api/services`).
const CTX_TTL: Duration = Duration::from_secs(10);
/// `installer._port_listening(port, ttl=3.0)` — one answer lives a poll cycle.
const PORT_TTL: Duration = Duration::from_secs(3);
/// Same 3 s as Python's listener snapshot, so a poll cannot outrun the table.
const SNAPSHOT_TTL: Duration = Duration::from_secs(3);
/// `requests.get(..., timeout=1.2)` for both engine probes.
const HTTP_TIMEOUT: Duration = Duration::from_millis(1200);
/// `installer._port_connect`'s `socket.create_connection(timeout=0.35)`.
const CONNECT_TIMEOUT: Duration = Duration::from_millis(350);

pub struct LiveCtx {
    /// key -> (answer, when). Python: `_LIVE_CTX_CACHE`.
    ctx_cache: Mutex<HashMap<String, (Option<u64>, Instant)>>,
    /// port -> (answer, when). Python: `_PORT_CACHE`.
    port_cache: Mutex<HashMap<u16, (bool, Instant)>>,
    /// One read of the listener table. Python: `_LISTENER_SNAPSHOT`.
    snapshot: Mutex<Option<(HashSet<u16>, Instant)>>,
    ctx_ttl: Duration,
}

impl Default for LiveCtx {
    fn default() -> Self {
        Self::new()
    }
}

impl LiveCtx {
    pub fn new() -> Self {
        Self {
            ctx_cache: Mutex::new(HashMap::new()),
            port_cache: Mutex::new(HashMap::new()),
            snapshot: Mutex::new(None),
            ctx_ttl: CTX_TTL,
        }
    }

    /// Tests shrink the cache so a TTL can be observed in milliseconds.
    #[cfg(test)]
    fn with_ctx_ttl(mut self, ttl: Duration) -> Self {
        self.ctx_ttl = ttl;
        self
    }

    /// Total context window of one service, as the engine runs it.
    ///
    /// `default_params` is the card's configured launch params (the fallback
    /// when nothing answers). Returns `None` when neither the engine nor the
    /// config has a usable number — the frontend renders that as "—" rather
    /// than inventing one.
    pub async fn context(&self, key: &str, port: u16, default_params: &Value) -> Option<u64> {
        let now = Instant::now();
        if let Some((value, at)) = self.ctx_cache.lock().unwrap().get(key) {
            if now.duration_since(*at) < self.ctx_ttl {
                return *value;
            }
        }

        let mut ctx: Option<u64> = None;
        if self.port_listening(port, PORT_TTL).await {
            // llama.cpp / LM Studio answer directly.
            if let Some(body) = self.get_json(&format!("http://127.0.0.1:{port}/props")).await {
                // Python: int(body.get('n_ctx') or 0) or None — missing, null,
                // false, 0 and "" all mean "nothing learned".
                let n = match body.get("n_ctx") {
                    Some(v) if is_truthy(v) => as_int(v),
                    _ => Some(0),
                };
                ctx = n.filter(|v| *v != 0);
            }
            // OpenAI-compatible engines (vLLM/Paiton/Radiance/LM Studio) report
            // it per model; first model that carries a number wins.
            if ctx.is_none() {
                if let Some(body) =
                    self.get_json(&format!("http://127.0.0.1:{port}/v1/models")).await
                {
                    if let Some(models) = body.get("data").and_then(Value::as_array) {
                        for model in models {
                            let reported = model
                                .get("max_model_len")
                                .filter(|v| is_truthy(v))
                                .or_else(|| model.get("max_context_length").filter(|v| is_truthy(v)));
                            if let Some(v) = reported {
                                if let Some(n) = as_int(v) {
                                    ctx = Some(n);
                                    break;
                                }
                            }
                        }
                    }
                }
            }
        }

        // Nothing answered: report the configured launch value. The key order and
        // the break are Python's — a present-but-unparseable value stops the
        // search instead of falling through to the next key.
        if ctx.is_none() {
            for pk in ["max_model_len", "context_length", "max_context_length"] {
                if let Some(v) = default_params.get(pk).filter(|v| is_truthy(v)) {
                    ctx = as_int(v);
                    break;
                }
            }
        }

        self.ctx_cache
            .lock()
            .unwrap()
            .insert(key.to_string(), (ctx, now));
        ctx
    }

    /// Is anything listening on this port right now (cached for `ttl`)?
    /// Shared with the D.8 status probe: `_port_health` asks the same table
    /// before connecting, so both routes pay one table read per cycle.
    pub(crate) async fn port_listening(&self, port: u16, ttl: Duration) -> bool {
        let now = Instant::now();
        if let Some((answer, at)) = self.port_cache.lock().unwrap().get(&port) {
            if now.duration_since(*at) < ttl {
                return *answer;
            }
        }
        // ttl=0 in Python means "ask now" and forces a fresh table read too.
        let fresh = ttl.is_zero();
        let answer = match self.listener_ports(fresh) {
            Some(ports) => ports.contains(&port),
            None => connect(port).await,
        };
        self.port_cache.lock().unwrap().insert(port, (answer, now));
        answer
    }

    /// Ports with a TCP listener here, from one table read (cached 3 s).
    /// `None` = no table on this machine; callers fall back to a connect.
    ///
    /// A port listening on ANY interface counts — the connect this replaces
    /// asked only about 127.0.0.1, and "bound to the LAN adapter only" is still
    /// "up" on this card.
    fn listener_ports(&self, fresh: bool) -> Option<HashSet<u16>> {
        let now = Instant::now();
        if !fresh {
            if let Some((ports, at)) = self.snapshot.lock().unwrap().as_ref() {
                if now.duration_since(*at) < SNAPSHOT_TTL {
                    return Some(ports.clone());
                }
            }
        }
        let ports = read_listener_table();
        if let Some(ports) = ports.as_ref() {
            *self.snapshot.lock().unwrap() = Some((ports.clone(), now));
        }
        ports
    }

    async fn get_json(&self, url: &str) -> Option<Value> {
        let client = reqwest::Client::new();
        let resp = match tokio::time::timeout(HTTP_TIMEOUT, client.get(url).send()).await {
            Ok(Ok(resp)) => resp,
            // timed out, or no route to that port at all
            _ => return None,
        };
        if !resp.status().is_success() {
            return None; // Python: `if r.ok`
        }
        resp.json::<Value>().await.ok() // Python: r.json() raising is swallowed
    }
}

/// `/proc/net/tcp{,6}`: `st == 0A` is LISTEN, and the local address column is
/// `IP_HEX:PORT_HEX`. `None` when neither file can be read. Shared with the
/// model-access routes (app.py's `_port_listening` answers from this same
/// table for the gateway check).
pub(crate) fn read_listener_table() -> Option<HashSet<u16>> {
    let mut ports = HashSet::new();
    let mut read_any = false;
    for path in ["/proc/net/tcp", "/proc/net/tcp6"] {
        if let Ok(text) = std::fs::read_to_string(path) {
            read_any = true;
            for line in text.lines().skip(1) {
                let field: Vec<&str> = line.split_whitespace().collect();
                if field.len() < 4 || field[3] != "0A" {
                    continue;
                }
                if let Some(hex) = field[1].split(':').nth(1) {
                    if let Ok(v) = u32::from_str_radix(hex, 16) {
                        ports.insert(v as u16);
                    }
                }
            }
        }
    }
    if read_any {
        Some(ports)
    } else {
        None
    }
}

async fn connect(port: u16) -> bool {
    use tokio::net::TcpStream;
    matches!(
        tokio::time::timeout(CONNECT_TIMEOUT, TcpStream::connect(("127.0.0.1", port))).await,
        Ok(Ok(_))
    )
}

/// Python truthiness for the JSON values these endpoints actually return.
fn is_truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(_) | Value::Object(_) => true,
    }
}

/// Python's `int(x)` on a JSON value: floats truncate, strings must be plain
/// integers (`int("12.5")` raises), anything else is a miss.
fn as_int(v: &Value) -> Option<u64> {
    match v {
        Value::Number(n) => n
            .as_u64()
            .or_else(|| n.as_f64().filter(|f| *f >= 0.0).map(|f| f as u64)),
        Value::String(s) => s.trim().parse::<u64>().ok(),
        Value::Bool(b) => Some(*b as u64),
        _ => None,
    }
}

/// Can this OS's machine probes actually see the machine?
///
/// The D.6/D.8/D.9 fallbacks read Linux surfaces: `/sys/class/drm`,
/// `/proc/meminfo`, `/sys/block`, and a `/proc/<pid>` command-line scan. On any
/// other OS those reads come back **empty rather than failing** — an empty pid
/// set would make every service card report stopped, a missing meminfo would
/// make memory look free, an empty block list would report a machine with no
/// disks. That is confidently wrong in the worst direction, so a fallback asks
/// this before answering. The relay, the config-file reads and the D.10 replay
/// stay OS-neutral: they never claim to have measured anything.
pub fn machine_probeable() -> bool {
    cfg!(target_os = "linux")
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;
    use std::io::{BufRead, BufReader, Write};
    use std::net::TcpListener;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::{Arc, Mutex};
    use std::thread;

    /// A canned HTTP server on an ephemeral loopback port: `(status, body)` per
    /// path, plus a per-path hit counter so a test can see whether a probe was
    /// actually paid for. Anything unlisted gets 404, like an engine without
    /// that endpoint.
    fn stub(routes: Vec<(&str, u16, &str)>) -> (u16, Arc<Mutex<HashMap<String, AtomicUsize>>>) {
        let listener = TcpListener::bind("127.0.0.1:0").expect("stub bind");
        let port = listener.local_addr().unwrap().port();
        let routes: Vec<(String, u16, String)> = routes
            .into_iter()
            .map(|(p, s, b)| (p.to_string(), s, b.to_string()))
            .collect();
        let counter_map: Arc<Mutex<HashMap<String, AtomicUsize>>> =
            Arc::new(Mutex::new(HashMap::new()));
        let counter = counter_map.clone();
        thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(mut stream) = stream else { continue };
                let line = BufReader::new(&stream)
                    .lines()
                    .next()
                    .and_then(|l| l.ok())
                    .unwrap_or_default();
                let path = line.split_whitespace().nth(1).unwrap_or("").to_string();
                counter
                    .lock()
                    .unwrap()
                    .entry(path.clone())
                    .or_insert_with(|| AtomicUsize::new(0))
                    .fetch_add(1, Ordering::SeqCst);
                let (status, body) = routes
                    .iter()
                    .find(|(p, _, _)| p == &path)
                    .map(|(_, s, b)| (*s, b.clone()))
                    .unwrap_or((404, "{}".into()));
                let reason = if status == 200 { "OK" } else { "Not Found" };
                let _ = write!(
                    stream,
                    "HTTP/1.1 {status} {reason}\r\ncontent-type: application/json\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = stream.flush();
            }
        });
        (port, counter_map)
    }

    fn count(map: &HashMap<String, AtomicUsize>, path: &str) -> usize {
        map.get(path).map(|c| c.load(Ordering::SeqCst)).unwrap_or(0)
    }

    fn rt<F: std::future::Future>(f: F) -> F::Output {
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
            .block_on(f)
    }

    #[test]
    fn llama_cpp_props_wins_and_the_models_probe_is_never_paid_for() {
        let (port, hits) = stub(vec![("/props", 200, r#"{"n_ctx": 131072}"#)]);
        let ctx = LiveCtx::new();
        assert_eq!(
            rt(ctx.context("big", port, &serde_json::json!({}))),
            Some(131072)
        );
        let hits = hits.lock().unwrap();
        assert_eq!(count(&hits, "/props"), 1);
        assert_eq!(count(&hits, "/v1/models"), 0);
    }

    #[test]
    fn openai_models_is_the_second_probe() {
        // No /props on a vLLM/Paiton engine; the per-model field is the answer,
        // and max_model_len beats max_context_length within one model.
        let (port, _) = stub(vec![(
            "/v1/models",
            200,
            r#"{"data":[{"max_model_len": 32768},{"max_context_length": 4096}]}"#,
        )]);
        let ctx = LiveCtx::new();
        assert_eq!(
            rt(ctx.context("a", port, &serde_json::json!({}))),
            Some(32768)
        );
    }

    #[test]
    fn a_zero_props_falls_through_to_the_models_probe() {
        // Python: `int(n_ctx or 0) or None` — 0 means nothing learned, and the
        // engine that answers /props with 0 is still asked /v1/models.
        let (port, hits) = stub(vec![
            ("/props", 200, r#"{"n_ctx": 0}"#),
            ("/v1/models", 200, r#"{"data":[{"max_model_len": 8192}]}"#),
        ]);
        let ctx = LiveCtx::new();
        assert_eq!(
            rt(ctx.context("a", port, &serde_json::json!({}))),
            Some(8192)
        );
        let hits = hits.lock().unwrap();
        assert_eq!(count(&hits, "/props"), 1);
        assert_eq!(count(&hits, "/v1/models"), 1);
    }

    #[test]
    fn a_numeric_string_is_accepted_but_a_float_string_is_not() {
        let (port, _) = stub(vec![("/props", 200, r#"{"n_ctx": "4096"}"#)]);
        let ctx = LiveCtx::new();
        assert_eq!(
            rt(ctx.context("a", port, &serde_json::json!({}))),
            Some(4096)
        );

        let (port, _) = stub(vec![("/props", 200, r#"{"n_ctx": "12.5"}"#)]);
        let ctx = LiveCtx::new();
        // int("12.5") raises in Python, so the configured value is reported.
        assert_eq!(
            rt(ctx.context("a", port, &serde_json::json!({"max_model_len": 102400}))),
            Some(102400)
        );
    }

    #[test]
    fn configured_keys_are_tried_in_pythons_order() {
        let port = closed_port();

        // 1: nothing listens, so the config answers; the key order is Python's
        // and the first truthy value breaks.
        let ctx = LiveCtx::new();
        let params = serde_json::json!({"context_length": 65536, "max_context_length": 4096});
        assert_eq!(rt(ctx.context("a", port, &params)), Some(65536));

        // 2: a present-but-unparseable value stops the search (Python breaks out
        // of the loop with ctx=None rather than trying the next key).
        let ctx = LiveCtx::new();
        let params = serde_json::json!({"max_model_len": "lots", "context_length": 65536});
        assert_eq!(rt(ctx.context("a", port, &params)), None);

        // 3: nothing configured at all -> no number, and the frontend draws "—"
        // instead of inventing one.
        let ctx = LiveCtx::new();
        assert_eq!(rt(ctx.context("a", port, &serde_json::json!({}))), None);
    }

    #[test]
    fn the_answer_is_cached_per_key_for_a_poll_cycle() {
        let (port, hits) = stub(vec![("/props", 200, r#"{"n_ctx": 4096}"#)]);
        let ctx = LiveCtx::new().with_ctx_ttl(Duration::from_millis(250));
        assert_eq!(rt(ctx.context("a", port, &serde_json::json!({}))), Some(4096));
        assert_eq!(rt(ctx.context("a", port, &serde_json::json!({}))), Some(4096));
        assert_eq!(count(&hits.lock().unwrap(), "/props"), 1);

        // Another card is its own key: it pays its own probe.
        assert_eq!(rt(ctx.context("b", port, &serde_json::json!({}))), Some(4096));
        assert_eq!(count(&hits.lock().unwrap(), "/props"), 2);

        // Past the TTL the answer is re-probed.
        thread::sleep(Duration::from_millis(300));
        assert_eq!(rt(ctx.context("a", port, &serde_json::json!({}))), Some(4096));
        assert_eq!(count(&hits.lock().unwrap(), "/props"), 3);
    }

    #[test]
    fn machine_probes_are_claimed_only_where_they_can_read() {
        // The claim is a compile-time fact about the target, not a runtime hope:
        // the machine-state fallbacks are armed exactly where the surfaces they
        // read (/proc, /sys) exist, which today means Linux. On the Windows
        // target they must stay disarmed so those cards relay instead.
        assert_eq!(machine_probeable(), cfg!(target_os = "linux"));
        if cfg!(target_os = "linux") {
            assert!(std::path::Path::new("/proc/meminfo").exists());
            assert!(std::path::Path::new("/sys/block").exists());
        }
    }

    #[test]
    fn the_listener_table_answers_listening_and_closed_alike() {
        // The table (never a connect) has to be right in both directions: the
        // stub's port is listening on loopback, the closed port has an address
        // but no listener.
        let (port, _) = stub(vec![("/props", 200, "{}")]);
        let ctx = LiveCtx::new();
        assert!(rt(ctx.port_listening(port, Duration::ZERO)));
        assert!(!rt(ctx.port_listening(closed_port(), Duration::ZERO)));
    }

    fn closed_port() -> u16 {
        let l = TcpListener::bind("127.0.0.1:0").expect("free port");
        let p = l.local_addr().unwrap().port();
        drop(l);
        p
    }
}
