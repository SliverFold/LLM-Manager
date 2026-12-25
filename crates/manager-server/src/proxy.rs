//! Reverse proxy to the Python backend. Buffers the whole body (64 MB cap),
//! copies headers except hop-by-hop, and reproduces the security stamps that
//! frontend/manager-server.js + frontend/middleware.ts used to apply:
//!   - X-Manager-Proxy: 1            (this process IS the dashboard proxy)
//!   - X-Manager-Remote: <peer IP>   (first XFF entry only when OUR peer is
//!                                     loopback — the Tailscale Serve case —
//!                                     mirroring manager-server.js exactly)
//! Both headers are always overwritten: a client-supplied value never passes.
//! The original Host header is preserved so the backend's rebinding wall sees
//! the browser's Host (:3000), exactly like the Next rewrites did.
//! WebSocket upgrade and streaming responses are NOT handled yet — log-tail
//! and ws surfaces must bypass the shell until this grows.

use axum::body::Body;
use axum::extract::Request;
use axum::http::{header, HeaderMap, HeaderName, Response, StatusCode};
use std::net::SocketAddr;

const MAX_BODY: usize = 64 * 1024 * 1024;

pub const X_MANAGER_PROXY: &str = "x-manager-proxy";
pub const X_MANAGER_REMOTE: &str = "x-manager-remote";

fn is_hop_by_hop(name: &HeaderName) -> bool {
    matches!(
        name.as_str(),
        "connection"
            | "keep-alive"
            | "proxy-connection"
            | "te"
            | "trailer"
            | "transfer-encoding"
            | "upgrade"
    )
}

/// The stamp value for a request whose TCP peer is `peer` — same rule as the
/// Node wrapper: trust the first X-Forwarded-For entry ONLY when the socket
/// that connected to US is loopback (an upstream hop, e.g. Tailscale Serve,
/// wrote it authoritatively); otherwise use the real peer address.
pub fn stamp_remote(peer: SocketAddr, headers: &HeaderMap) -> String {
    if peer.ip().is_loopback() {
        if let Some(xff) = headers
            .get("x-forwarded-for")
            .and_then(|v| v.to_str().ok())
        {
            let first = xff.split(',').next().unwrap_or("").trim();
            if !first.is_empty() {
                return first.to_string();
            }
        }
    }
    peer.ip().to_string()
}

#[derive(Clone)]
pub struct Proxy {
    client: reqwest::Client,
    backend: String,
}

impl Proxy {
    pub fn new(backend: &str) -> Self {
        Self {
            client: reqwest::Client::builder()
                .redirect(reqwest::redirect::Policy::none())
                .build()
                .expect("reqwest client"),
            backend: backend.trim_end_matches('/').to_string(),
        }
    }

    /// Relay a browser-facing call straight to the backend (autostart route
    /// and the /api/authorize probe), carrying the gate headers explicitly.
    pub async fn relay(
        &self,
        path_and_query: &str,
        method: reqwest::Method,
        headers: Vec<(&'static str, String)>,
        body: Option<Vec<u8>>,
    ) -> Result<(StatusCode, Vec<u8>, String), reqwest::Error> {
        let url = format!("{}{}", self.backend, path_and_query);
        let mut req = self.client.request(method, &url);
        for (name, value) in headers {
            req = req.header(name, value);
        }
        if let Some(b) = body {
            req = req.body(b);
        }
        let resp = req.send().await?;
        let status = StatusCode::from_u16(resp.status().as_u16())
            .unwrap_or(StatusCode::BAD_GATEWAY);
        let ctype = resp
            .headers()
            .get(header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .unwrap_or("application/json")
            .to_string();
        let bytes = resp.bytes().await?.to_vec();
        Ok((status, bytes, ctype))
    }

    pub async fn forward(&self, req: Request, peer: SocketAddr) -> Response<Body> {
        let (parts, body) = req.into_parts();
        let path = parts.uri.path();
        let url = match parts.uri.query() {
            Some(q) => format!("{}{}?{}", self.backend, path, q),
            None => format!("{}{}", self.backend, path),
        };
        let stamp = stamp_remote(peer, &parts.headers);
        // Preserve the browser's Host so the backend's rebinding wall sees the
        // dashboard port it was written for (Next rewrites did the same).
        let original_host = parts
            .headers
            .get(header::HOST)
            .and_then(|v| v.to_str().ok())
            .map(|s| s.to_string());

        let method = reqwest::Method::from_bytes(parts.method.as_str().as_bytes())
            .unwrap_or(reqwest::Method::GET);
        let bytes = match axum::body::to_bytes(body, MAX_BODY).await {
            Ok(b) => b,
            Err(_) => {
                return Response::builder()
                    .status(StatusCode::PAYLOAD_TOO_LARGE)
                    .body(Body::from("request body too large"))
                    .unwrap()
            }
        };

        let mut builder = self.client.request(method, &url);
        for (name, value) in parts.headers.iter() {
            if is_hop_by_hop(name)
                || name == header::HOST
                || name == header::CONTENT_LENGTH
                // The stamped pair is ours to write; drop any client value.
                || name.as_str() == X_MANAGER_REMOTE
                || name.as_str() == X_MANAGER_PROXY
            {
                continue;
            }
            builder = builder.header(name.as_str(), value.as_bytes());
        }
        builder = builder
            .header(X_MANAGER_REMOTE, stamp)
            .header(X_MANAGER_PROXY, "1");
        if let Some(h) = original_host {
            builder = builder.header(header::HOST, h);
        }
        builder = builder.body(bytes);

        let resp = match builder.send().await {
            Ok(r) => r,
            Err(e) => {
                tracing::warn!(%url, error = %e, "proxy upstream unreachable");
                return Response::builder()
                    .status(StatusCode::BAD_GATEWAY)
                    .body(Body::from("backend unreachable"))
                    .unwrap();
            }
        };

        let status = StatusCode::from_u16(resp.status().as_u16())
            .unwrap_or(StatusCode::BAD_GATEWAY);
        // Clone the headers out before bytes() consumes the response.
        let headers = resp.headers().clone();
        let content_type = headers
            .get(header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .unwrap_or("application/octet-stream")
            .to_string();
        let out = match resp.bytes().await {
            Ok(bytes) => {
                let mut b = Response::builder()
                    .status(status)
                    .header(header::CONTENT_TYPE, content_type)
                    .header(header::CONTENT_LENGTH, bytes.len());
                // Mirror a few operationally important headers the wall keys on.
                for h in [header::SET_COOKIE, header::CACHE_CONTROL, header::RETRY_AFTER] {
                    if let Some(v) = headers.get(h.clone()) {
                        b = b.header(h, v.clone());
                    }
                }
                b.body(Body::from(bytes))
            }
            Err(e) => {
                tracing::warn!(%url, error = %e, "proxy upstream body read failed");
                Response::builder()
                    .status(StatusCode::BAD_GATEWAY)
                    .body(Body::from("backend body read failed"))
            }
        };
        out.expect("valid response")
    }
}
