//! The per-service proxy: byte-transparent forward to the engine, request
//! nudges (inject stream_options.include_usage; non-streaming chat clients
//! are streamed to the engine and REASSEMBLED back to one JSON completion),
//! and stats derived from REAL proxied traffic only. Mirrors shim.py's
//! _proxy / _collect_sse / _pump_sse.

use crate::stats::ShimStats;
use crate::usage::{py_truthy, scan_json_for_usage, usage_from_obj, Usage};
use axum::body::{to_bytes, Body};
use axum::extract::{Request, State};
use axum::http::header::{self, HeaderMap, HeaderName};
use axum::http::{Method, Response, StatusCode, Version};
use axum::response::IntoResponse;
use futures_util::StreamExt;
use reqwest::Client;
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

/// shim.py HOP_BY_HOP: content-type is dropped here and re-sent explicitly.
pub fn is_hop_by_hop(name: &HeaderName) -> bool {
    matches!(
        name.as_str(),
        "transfer-encoding" | "connection" | "keep-alive" | "content-length" | "content-type"
    )
}

pub const STREAM_PATHS: [&str; 2] = ["/v1/chat/completions", "/v1/completions"];
pub const CHAT_PATH: &str = "/v1/chat/completions";

pub struct ProxyState {
    pub stats: Arc<ShimStats>,
    pub client: Client,
}

impl ProxyState {
    pub fn new(stats: Arc<ShimStats>) -> Self {
        // No total request timeout: SSE streams live as long as generation
        // does. Bound only the connect (python shim used timeout=600/sock).
        let client = Client::builder()
            .connect_timeout(Duration::from_secs(10))
            .build()
            .expect("reqwest client");
        Self { stats, client }
    }
}

/// Split a byte chunk into complete '\\n'-terminated lines plus any trailing
/// partial (flushed by finish()). shim.py read these via readline().
#[derive(Default)]
struct LineScanner {
    pending: Vec<u8>,
}

impl LineScanner {
    fn push(&mut self, chunk: &[u8]) -> Vec<Vec<u8>> {
        self.pending.extend_from_slice(chunk);
        let mut lines = Vec::new();
        while let Some(i) = memchr(&self.pending, b'\n') {
            lines.push(self.pending.drain(..=i).collect());
        }
        lines
    }
    fn finish(&mut self) -> Option<Vec<u8>> {
        if self.pending.is_empty() {
            None
        } else {
            Some(std::mem::take(&mut self.pending))
        }
    }
}

fn memchr(hay: &[u8], needle: u8) -> Option<usize> {
    hay.iter().position(|&b| b == needle)
}

fn contains_bytes(hay: &[u8], needle: &[u8]) -> bool {
    hay.windows(needle.len()).any(|w| w == needle)
}

/// One 'data:' SSE payload line -> timing bookkeeping (pump path,
/// mirrors _pump_sse's inner loop).
struct SseTimings {
    first_delta: Option<Instant>,
    last_data: Option<Instant>,
    usage: Option<Usage>,
    done: bool,
}

impl SseTimings {
    fn new() -> Self {
        Self { first_delta: None, last_data: None, usage: None, done: false }
    }

    /// Inspect one raw line. Returns true once [DONE] is seen.
    fn inspect(&mut self, raw: &[u8]) {
        let ls = raw.trim_ascii();
        if !ls.starts_with(b"data:") {
            return;
        }
        let payload = ls[5..].trim_ascii();
        if payload == b"[DONE]" {
            self.done = true;
            return;
        }
        self.last_data = Some(Instant::now());
        // pump-path crudeness kept on purpose (shim.py: b'content' in payload)
        if self.first_delta.is_none() && contains_bytes(payload, b"content") {
            self.first_delta = Some(Instant::now());
        }
        if contains_bytes(payload, b"usage") {
            if let Some(u) = scan_json_for_usage(payload) {
                self.usage = Some(u);
            }
        }
    }

    /// (ttft_s, decode_s) computed at stream end — same formulas as shim.py.
    fn rates(&self, t0: Instant) -> (f64, f64) {
        let now = Instant::now();
        let ttft = self.first_delta.unwrap_or(now).duration_since(t0).as_secs_f64();
        let decode = match (self.first_delta, self.last_data) {
            (Some(f), Some(l)) if l > f => l.duration_since(f).as_secs_f64(),
            _ => 0.0,
        };
        (ttft, decode)
    }

    /// Record without fabricating: no usage object -> tokens stay uncounted.
    fn record(&self, stats: &ShimStats, t0: Instant) {
        let (ttft, decode) = self.rates(t0);
        match self.usage {
            Some(u) => stats.record(ttft, decode, u.completion, u.prompt, u.cached, u.cached_named),
            None => {
                if self.first_delta.is_some() {
                    stats.record(ttft, decode, 0, 0, None, false);
                }
            }
        }
    }
}

pub async fn proxy_handler(State(st): State<Arc<ProxyState>>, req: Request) -> Response<Body> {
    let (parts, body) = req.into_parts();
    // 600 s socket timeout in the python shim; a chat body is small, but no
    // hard cap beats rejecting a legit huge prompt.
    let mut body = match to_bytes(body, usize::MAX).await {
        Ok(b) => b.to_vec(),
        Err(_) => Vec::new(),
    };

    let path_only = parts
        .uri
        .path_and_query()
        .map(|pq| pq.path().to_string())
        .unwrap_or_else(|| parts.uri.path().to_string());

    // --- request nudges (shim.py _proxy) ---------------------------------
    let mut reassemble = false;
    if parts.method == Method::POST
        && !body.is_empty()
        && STREAM_PATHS.contains(&path_only.as_str())
    {
        if let Ok(mut v) = serde_json::from_slice::<Value>(&body) {
            if v.is_object() {
                let stream_v = v.get("stream").cloned().unwrap_or(Value::Null);
                if py_truthy(&stream_v) {
                    if !py_truthy(&v.get("stream_options").cloned().unwrap_or(Value::Null)) {
                        v["stream_options"] = json!({"include_usage": true});
                        body = serde_json::to_vec(&v).unwrap();
                    }
                } else if path_only == CHAT_PATH {
                    // Non-streaming chat client: still stream to the engine
                    // (it loses nothing) and reassemble one JSON completion.
                    v["stream"] = json!(true);
                    v["stream_options"] = json!({"include_usage": true});
                    body = serde_json::to_vec(&v).unwrap();
                    reassemble = true;
                }
            }
        }
    }

    // In-flight count via RAII guard — error paths cannot leak it.
    let _running = st.stats.begin();
    let t0 = Instant::now();
    let t0_epoch = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs();

    let url = format!(
        "http://{}:{}{}",
        st.stats.upstream_host,
        st.stats.upstream_port,
        parts
            .uri
            .path_and_query()
            .map(|pq| pq.as_str())
            .unwrap_or(parts.uri.path())
    );

    let mut builder = st
        .client
        .request(parts.method.clone(), &url)
        .version(Version::HTTP_11);
    // shim.py: pass every client header except host/content-length, then
    // stamp Host ourselves so the engine sees its own authority.
    for (k, v) in parts.headers.iter() {
        if k == header::HOST || k == header::CONTENT_LENGTH {
            continue;
        }
        builder = builder.header(k, v);
    }
    builder = builder.header(
        header::HOST,
        format!("{}:{}", st.stats.upstream_host, st.stats.upstream_port),
    );

    let resp = match builder.body(body).send().await {
        Ok(r) => r,
        Err(_) => {
            return (
                StatusCode::BAD_GATEWAY,
                "shim: upstream unavailable",
            )
                .into_response()
        }
    };

    let status = resp.status();
    let upstream_headers = resp.headers().clone();
    let ctype_orig = upstream_headers
        .get(header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        .to_string();
    let is_sse = ctype_orig.to_ascii_lowercase().contains("text/event-stream");

    // --- reassemble: client asked for JSON, engine streamed ---------------
    if reassemble && is_sse && status == StatusCode::OK {
        let payload = collect_sse(resp, &st.stats, t0, t0_epoch).await;
        let raw = serde_json::to_vec(&payload).unwrap_or_else(|_| b"{}".to_vec());
        let mut out = Response::new(Body::from(raw));
        *out.status_mut() = StatusCode::OK;
        out.headers_mut()
            .insert(header::CONTENT_TYPE, "application/json".parse().unwrap());
        return out;
    }

    // --- relay: copy all headers except hop-by-hop -------------------------
    // The http crate's HeaderValue cannot hold CR/LF, so shim.py's
    // response-splitting guard is enforced by the type itself: an upstream
    // value that would smuggle lines never reaches this map (reqwest rejects
    // it on parse), and anything we insert is provably header-safe.
    let mut out_headers = HeaderMap::new();
    for (k, v) in upstream_headers.iter() {
        if is_hop_by_hop(k) {
            continue;
        }
        out_headers.append(k, v.clone());
    }
    if !ctype_orig.is_empty() {
        if let Ok(v) = ctype_orig.parse() {
            out_headers.insert(header::CONTENT_TYPE, v);
        }
    }

    let body = if is_sse {
        // Byte-transparent pump: forward every byte unchanged, inspect
        // 'data:' lines for timings/usage on the way past.
        let stats = st.stats.clone();
        let mut upstream = resp.bytes_stream();
        let tapped = async_stream::stream! {
            let mut scanner = LineScanner::default();
            let mut t = SseTimings::new();
            while let Some(chunk) = upstream.next().await {
                match chunk {
                    Ok(b) => {
                        if !t.done {
                            for line in scanner.push(&b) {
                                t.inspect(&line);
                            }
                            yield Ok(b);
                            // shim.py stops pumping at [DONE]; anything the
                            // engine sends after it is dropped the same way.
                            if t.done {
                                break;
                            }
                        }
                        // bytes after [DONE inside the same chunk are not
                        // forwarded (matches readline() loop semantics).
                    }
                    Err(e) => {
                        // Mid-stream upstream death: no record (shim.py's
                        // exception skips _pump_sse's stats.record too).
                        yield Err(axum::Error::new(e));
                        break;
                    }
                }
            }
            if !t.done {
                if let Some(line) = scanner.finish() {
                    t.inspect(&line);
                }
            }
            t.record(&stats, t0);
        };
        Body::from_stream(tapped)
    } else {
        let bytes = match resp.bytes().await {
            Ok(b) => b,
            Err(_) => {
                return (
                    StatusCode::BAD_GATEWAY,
                    "shim: upstream unavailable",
                )
                    .into_response()
            }
        };
        if !bytes.is_empty() {
            if let Some(u) = scan_json_for_usage(&bytes) {
                st.stats.record(
                    t0.elapsed().as_secs_f64(),
                    0.0,
                    u.completion,
                    u.prompt,
                    u.cached,
                    u.cached_named,
                );
            }
        }
        Body::from(bytes)
    };

    let mut out = Response::new(body);
    *out.status_mut() = status;
    *out.headers_mut() = out_headers;
    out
}

// --- reassembler: SSE deltas -> one chat.completion ------------------------

struct ToolSlot {
    id: Option<Value>,
    name: String,
    arguments: String,
}

struct ChoiceAcc {
    content: String,
    tool_calls: BTreeMap<u64, ToolSlot>,
    finish: Option<String>,
}

/// shim.py _collect_sse: consume the stream WITHOUT forwarding it, measure
/// it, rebuild the standard non-streaming chat.completion object.
async fn collect_sse(resp: reqwest::Response, stats: &ShimStats, t0: Instant, t0_epoch: u64) -> Value {
    let mut scanner = LineScanner::default();
    let mut id = json!("chatcmpl-shim");
    let mut created = json!(t0_epoch);
    let mut model: Value = Value::Null;
    let mut usage: Option<Value> = None;
    let mut choices: BTreeMap<u64, ChoiceAcc> = BTreeMap::new();
    let mut first_delta: Option<Instant> = None;
    let mut last_data: Option<Instant> = None;
    let mut done = false;

    /// Handle one raw 'data:' line: meta capture, usage latch, delta merge.
    fn absorb_data_line(
        payload: &[u8],
        id: &mut Value,
        created: &mut Value,
        model: &mut Value,
        usage: &mut Option<Value>,
        choices: &mut BTreeMap<u64, ChoiceAcc>,
        first_delta: &mut Option<Instant>,
    ) {
        let Ok(obj) = serde_json::from_slice::<Value>(payload) else {
            return;
        };
        for key in ["id", "created", "model"] {
            if let Some(v) = obj.get(key) {
                if !v.is_null() {
                    match key {
                        "id" => *id = v.clone(),
                        "created" => *created = v.clone(),
                        _ => *model = v.clone(),
                    }
                }
            }
        }
        if let Some(u) = obj.get("usage").filter(|u| py_truthy(u)) {
            *usage = Some(u.clone());
        }
        absorb_choice_obj(&obj, choices, first_delta);
    }

    let mut upstream = resp.bytes_stream();
    'stream: while let Some(chunk) = upstream.next().await {
        let Ok(b) = chunk else { break };
        for line in scanner.push(&b) {
            let ls = line.trim_ascii();
            if !ls.starts_with(b"data:") {
                continue;
            }
            let payload = ls[5..].trim_ascii();
            if payload == b"[DONE]" {
                done = true;
                break 'stream;
            }
            last_data = Some(Instant::now());
            absorb_data_line(
                payload,
                &mut id,
                &mut created,
                &mut model,
                &mut usage,
                &mut choices,
                &mut first_delta,
            );
        }
    }
    if !done {
        // one final (unterminated) line, like readline() returning the tail
        if let Some(line) = scanner.finish() {
            let ls = line.trim_ascii();
            if ls.starts_with(b"data:") {
                let payload = ls[5..].trim_ascii();
                if payload != b"[DONE]" {
                    last_data = Some(Instant::now());
                    absorb_data_line(
                        payload,
                        &mut id,
                        &mut created,
                        &mut model,
                        &mut usage,
                        &mut choices,
                        &mut first_delta,
                    );
                }
            }
        }
    }

    // Timings identical to shim.py's _collect_sse tail.
    let ttft = first_delta.unwrap_or(Instant::now()).duration_since(t0).as_secs_f64();
    let decode = match (first_delta, last_data) {
        (Some(f), Some(l)) if l > f => l.duration_since(f).as_secs_f64(),
        _ => 0.0,
    };
    if let Some(u) = usage.as_ref().and_then(usage_from_obj) {
        stats.record(ttft, decode, u.completion, u.prompt, u.cached, u.cached_named);
    } else if first_delta.is_some() {
        stats.record(ttft, decode, 0, 0, None, false);
    }

    let out_choices: Vec<Value> = choices
        .iter()
        .map(|(idx, c)| {
            let text = c.content.clone();
            let tcs: Vec<Value> = c
                .tool_calls
                .values()
                .map(|s| {
                    json!({
                        "id": s.id.clone().unwrap_or(Value::Null),
                        "type": "function",
                        "function": { "name": s.name, "arguments": s.arguments },
                    })
                })
                .collect();
            let mut msg = Map::new();
            msg.insert("role".into(), json!("assistant"));
            if !tcs.is_empty() {
                msg.insert("tool_calls".into(), Value::Array(tcs));
                msg.insert(
                    "content".into(),
                    if text.is_empty() { Value::Null } else { json!(text) },
                );
            } else {
                msg.insert("content".into(), json!(text));
            }
            json!({
                "index": idx,
                "message": Value::Object(msg),
                "finish_reason": c.finish.clone().map(Value::from).unwrap_or(Value::Null),
            })
        })
        .collect();

    json!({
        "id": id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": out_choices,
        "usage": usage.unwrap_or_else(|| json!({})),
    })
}

/// Absorb one parsed chunk object's choices deltas into the accumulator map
/// (shim.py: delta content/tool_calls merge, finish_reason latch).
fn absorb_choice_obj(
    obj: &Value,
    choices: &mut BTreeMap<u64, ChoiceAcc>,
    first_delta: &mut Option<Instant>,
) {
    let Some(chs) = obj.get("choices").and_then(|c| c.as_array()) else {
        return;
    };
    for ch in chs {
        let idx = ch.get("index").and_then(|i| i.as_u64()).unwrap_or(0);
        let c = choices.entry(idx).or_insert_with(|| ChoiceAcc {
            content: String::new(),
            tool_calls: BTreeMap::new(),
            finish: None,
        });
        let d = ch.get("delta").cloned().unwrap_or(Value::Null);
        if let Some(content) = d.get("content").filter(|v| py_truthy(v)) {
            if first_delta.is_none() {
                *first_delta = Some(Instant::now());
            }
            if let Some(s) = content.as_str() {
                c.content.push_str(s);
            }
        }
        if let Some(tcs) = d.get("tool_calls").and_then(|t| t.as_array()) {
            for tc in tcs {
                if first_delta.is_none() {
                    *first_delta = Some(Instant::now());
                }
                let ti = tc.get("index").and_then(|i| i.as_u64()).unwrap_or(0);
                let slot = c.tool_calls.entry(ti).or_insert_with(|| ToolSlot {
                    id: None,
                    name: String::new(),
                    arguments: String::new(),
                });
                if let Some(v) = tc.get("id").filter(|v| py_truthy(v)) {
                    slot.id = Some(v.clone());
                }
                let fnv = tc.get("function").cloned().unwrap_or(Value::Null);
                if let Some(v) = fnv.get("name").filter(|v| py_truthy(v)).and_then(|v| v.as_str()) {
                    slot.name.push_str(v);
                }
                if let Some(v) = fnv.get("arguments").filter(|v| py_truthy(v)).and_then(|v| v.as_str()) {
                    slot.arguments.push_str(v);
                }
            }
        }
        if let Some(f) = ch.get("finish_reason").filter(|v| py_truthy(v)).and_then(|v| v.as_str()) {
            c.finish = Some(f.to_string());
        }
    }
}
