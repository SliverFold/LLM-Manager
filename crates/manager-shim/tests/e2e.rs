//! End-to-end port tests: fake SSE upstream (multi-chunk, final usage
//! chunk), asserting tok/s + TTFT + cache semantics AND byte-transparency
//! for the passthrough paths — the test approach pinned in PORTING.md.

use manager_shim::proxy::{proxy_handler, ProxyState};
use manager_shim::stats::ShimStats;
use manager_shim::{ServiceCfg, Shim};
use axum::extract::State;
use serde_json::{json, Value};
use std::net::SocketAddr;
use std::sync::{Arc, Mutex};
use std::time::Duration;

/// The SSE fixture the fake engine emits, chunk by chunk. One event is
/// deliberately split across two chunks to exercise the line scanner.
fn sse_chunks() -> Vec<&'static str> {
    vec![
        "data: {\"id\":\"chatcmpl-1\",\"object\":\"chat.completion.chunk\",\"created\":1700000000,\"model\":\"test-m\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\"}}]}\n\n",
        // one 'data:' line split across two network chunks:
        "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"Hel",
        "lo\"}}]}\n\n",
        "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\", world\"},\"finish_reason\":null}]}\n\n",
        "data: {\"choices\":[{\"index\":0,\"delta\":{\"tool_calls\":[{\"index\":0,\"id\":\"call_9\",\"function\":{\"name\":\"get_weather\",\"arguments\":\"{\\\"city\\\":\\\"Denver\\\"}\"}}]},\"finish_reason\":\"tool_calls\"}]}\n\n",
        "data: {\"choices\":[],\"usage\":{\"prompt_tokens\":100,\"completion_tokens\":10,\"prompt_tokens_details\":{\"cached_tokens\":25}}}\n\n",
        "data: [DONE]\n\n",
    ]
}

fn sse_fixture() -> String {
    sse_chunks().concat()
}

/// Fake engine: echoes the JSON request body into `echo` and answers
/// /v1/chat/completions with the chunked SSE fixture (25 ms apart so the
/// decode window is measurable). Other paths get a plain JSON answer that
/// carries a usage object (to test the non-streaming scan path).
async fn fake_engine(echo: Arc<Mutex<Option<Value>>>) -> SocketAddr {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        let app = axum::Router::new()
            .fallback(engine_handler)
            .with_state(echo);
        let _ = axum::serve(listener, app).await;
    });
    addr
}

async fn engine_handler(
    State(state): State<Arc<Mutex<Option<Value>>>>,
    req: axum::extract::Request,
) -> axum::response::Response {
    let (parts, body) = req.into_parts();
    let raw = axum::body::to_bytes(body, usize::MAX).await.unwrap_or_default();
    if !raw.is_empty() {
        *state.lock().unwrap() = Some(serde_json::from_slice(&raw).unwrap_or(Value::Null));
    }
    if parts.uri.path() == "/v1/chat/completions" {
        let chunks = sse_chunks();
        let stream = async_stream::stream! {
            for c in chunks {
                yield Ok::<_, std::io::Error>(axum::body::Bytes::from_static(c.as_bytes()));
                tokio::time::sleep(Duration::from_millis(25)).await;
            }
        };
        return axum::response::Response::builder()
            .header("content-type", "text/event-stream")
            .header("x-upstream-marker", "engine-canary")
            .body(axum::body::Body::from_stream(stream))
            .unwrap();
    }
    // Non-streaming JSON path — includes a usage object for the scan.
    axum::response::Response::builder()
        .header("content-type", "application/json")
        .header("x-upstream-marker", "engine-canary")
        .body(axum::body::Body::from(
            r#"{"models":["m"],"usage":{"prompt_tokens":7,"completion_tokens":3,"cached_tokens":2}}"#,
        ))
        .unwrap()
}

/// Start a proxy listener (ephemeral port) for one service pointing at
/// `upstream`; returns (proxy addr, stats).
async fn start_proxy(upstream: SocketAddr) -> (SocketAddr, Arc<ShimStats>) {
    let stats = Arc::new(ShimStats::new("svc", 0, upstream.port()));
    let state = Arc::new(ProxyState::new(stats.clone()));
    let router = axum::Router::new()
        .fallback(proxy_handler)
        .with_state(state);
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        let _ = axum::serve(listener, router).await;
    });
    (addr, stats)
}

fn client() -> reqwest::Client {
    reqwest::Client::builder()
        .timeout(Duration::from_secs(30))
        .build()
        .unwrap()
}

fn echo_of(echo: &Arc<Mutex<Option<Value>>>) -> Value {
    echo.lock().unwrap().clone().unwrap_or(Value::Null)
}

// --- 1. non-streaming chat client -> streamed engine -> REASSEMBLED -----

#[tokio::test]
async fn nonstream_chat_is_reassembled_and_counted() {
    let echo = Arc::new(Mutex::new(None));
    let engine = fake_engine(echo.clone()).await;
    let (proxy, stats) = start_proxy(engine).await;

    let resp = client()
        .post(format!("http://{proxy}/v1/chat/completions"))
        .json(&json!({"model": "m", "messages": [{"role": "user", "content": "hi"}]}))
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status().as_u16(), 200);
    assert!(resp
        .headers()
        .get("content-type")
        .unwrap()
        .to_str()
        .unwrap()
        .starts_with("application/json"));

    let body: Value = resp.json().await.unwrap();
    assert_eq!(body["object"], "chat.completion");
    assert_eq!(body["id"], "chatcmpl-1"); // meta captured from the first chunk
    assert_eq!(body["model"], "test-m");
    let msg = &body["choices"][0]["message"];
    assert_eq!(msg["role"], "assistant");
    // text AND tool calls both present -> content kept as text
    assert_eq!(msg["content"], "Hello, world");
    assert_eq!(msg["tool_calls"][0]["id"], "call_9");
    assert_eq!(msg["tool_calls"][0]["function"]["name"], "get_weather");
    assert_eq!(
        msg["tool_calls"][0]["function"]["arguments"],
        r#"{"city":"Denver"}"#
    );
    assert_eq!(body["choices"][0]["finish_reason"], "tool_calls");
    assert_eq!(body["usage"]["prompt_tokens"], 100);
    assert_eq!(body["usage"]["completion_tokens"], 10);

    // engine must have seen the nudge: stream=true + include_usage
    let sent = echo_of(&echo);
    assert_eq!(sent["stream"], true);
    assert_eq!(sent["stream_options"]["include_usage"], true);

    // stats: real counted traffic, cache named at 25%
    let p = serde_json::Value::Object(stats.payload());
    assert_eq!(p["total_requests"], 1);
    assert_eq!(p["requests_running"], 0); // RAII guard released
    assert_eq!(p["prompt_tokens"], 100);
    assert_eq!(p["generation_tokens"], 10);
    assert_eq!(p["cache_hit_pct"], 25.0);
    assert_eq!(p["cache_read"], 25);
    assert!(p["ttft_min_s"].as_f64().unwrap() > 0.0);
    // decode window measured (>0 because chunks are 25 ms apart)
    assert!(p["avg_tokens_per_sec"].as_f64().unwrap() > 0.0);
}

// --- 2. streaming client: byte-for-byte transparent pump ---------------

#[tokio::test]
async fn streaming_client_gets_identical_bytes_and_counted_stats() {
    let echo = Arc::new(Mutex::new(None));
    let engine = fake_engine(echo.clone()).await;
    let (proxy, stats) = start_proxy(engine).await;

    let resp = client()
        .post(format!("http://{proxy}/v1/chat/completions"))
        .json(&json!({"model": "m", "messages": [], "stream": true}))
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status().as_u16(), 200);
    // non-hop-by-hop upstream headers ride through unchanged
    assert_eq!(
        resp.headers().get("x-upstream-marker").unwrap().to_str().unwrap(),
        "engine-canary"
    );
    let raw = resp.bytes().await.unwrap();
    assert_eq!(std::str::from_utf8(&raw).unwrap(), sse_fixture());

    // stream_options injected for the streaming client too
    assert_eq!(echo_of(&echo)["stream_options"]["include_usage"], true);

    let p = serde_json::Value::Object(stats.payload());
    assert_eq!(p["total_requests"], 1);
    assert_eq!(p["requests_running"], 0);
    assert_eq!(p["prompt_tokens"], 100);
    assert_eq!(p["generation_tokens"], 10);
    assert_eq!(p["cache_hit_pct"], 25.0);
    assert!(p["avg_tokens_per_sec"].as_f64().unwrap() > 0.0);
}

// --- 3. plain JSON passthrough: bytes + headers unchanged, usage scanned

#[tokio::test]
async fn non_streaming_path_is_transparent_and_scans_usage() {
    let echo = Arc::new(Mutex::new(None));
    let engine = fake_engine(echo.clone()).await;
    let (proxy, stats) = start_proxy(engine).await;

    let resp = client()
        .get(format!("http://{proxy}/v1/models"))
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status().as_u16(), 200);
    assert_eq!(
        resp.headers().get("x-upstream-marker").unwrap().to_str().unwrap(),
        "engine-canary"
    );
    let raw = resp.bytes().await.unwrap();
    assert_eq!(
        std::str::from_utf8(&raw).unwrap(),
        r#"{"models":["m"],"usage":{"prompt_tokens":7,"completion_tokens":3,"cached_tokens":2}}"#
    );

    let p = serde_json::Value::Object(stats.payload());
    assert_eq!(p["total_requests"], 1);
    assert_eq!(p["prompt_tokens"], 7);
    assert_eq!(p["generation_tokens"], 3);
    assert_eq!(p["cache_hit_pct"], json!((2.0f64 / 7.0 * 100.0 * 10.0).round() / 10.0));
}

// --- 4. upstream down -> 502, running count still released --------------

#[tokio::test]
async fn dead_upstream_yields_502_without_leaking_running_count() {
    // bind-and-drop: the port is almost certainly free
    let dead = {
        let l = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        l.local_addr().unwrap()
    };
    let (proxy, stats) = start_proxy(dead).await;
    let resp = client()
        .post(format!("http://{proxy}/v1/chat/completions"))
        .json(&json!({"model": "m", "messages": []}))
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status().as_u16(), 502);
    let p = serde_json::Value::Object(stats.payload());
    assert_eq!(p["requests_running"], 0);
    // begin() counts the attempt (shim.py increments on begin too) —
    // what must NOT happen is a leaked running count or a recorded sample.
    assert_eq!(p["total_requests"], 1);
    assert!(p.get("avg_tokens_per_sec").is_none());
}

// --- 5. the Dec 7 rule: a listener that never binds is NOT reported -----

/// A port held by another shim instance: squatted with the shim's OWN bind,
/// because that is the competitor that exists in production (the previous
/// instance has not let go of the port yet) and it is the one the socket
/// options can actually refuse on both OSes. A foreign listener is a Windows
/// hole no option on the later bind closes — see bind_public's note.
async fn held_by_another_shim() -> (u16, tokio::net::TcpListener) {
    let probe = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = probe.local_addr().unwrap().port();
    drop(probe);
    let held = manager_shim::bind_public(port)
        .unwrap_or_else(|e| panic!("could not squat port {port}: {e}"));
    (port, held)
}

#[tokio::test]
async fn failed_listener_is_dropped_from_the_reported_set() {
    // occupy a port, then ask the shim to serve it (retries=0 keeps it fast)
    let (port, _held) = held_by_another_shim().await;
    let free = {
        let l = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        l.local_addr().unwrap().port()
    }; // released

    let shim = Shim::start(
        &[
            ServiceCfg { key: "held".into(), public_port: port, upstream_host: None, upstream_port: Some(1) },
            ServiceCfg { key: "ok".into(), public_port: free, upstream_host: None, upstream_port: Some(1) },
        ],
        0,
        Duration::from_millis(1),
    )
    .await;

    let mut keys: Vec<&String> = shim.services.keys().collect();
    keys.sort();
    assert_eq!(keys, vec!["ok"]); // 'held' dropped -> manager sees mismatch and restarts
}
