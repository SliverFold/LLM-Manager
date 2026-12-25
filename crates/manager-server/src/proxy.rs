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
//! RESPONSES are streamed through (chunked/SSE/log-tail safe); REQUESTS stay
//! buffered under the cap, which the app's JSON calls never approach.
//! WebSocket upgrade is NOT handled yet.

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
        // Copy ALL upstream headers except hop-by-hop ones — the whitelist
        // version silently dropped Location (breaking redirects), ETag and
        // Vary. Content-Length, when the backend sent one, stays valid:
        // we stream the exact same bytes, just unbuffered.
        let mut b = Response::builder().status(status);
        for (name, value) in resp.headers().iter() {
            if is_hop_by_hop(name) {
                continue;
            }
            b = b.header(name.as_str(), value.as_bytes());
        }
        b.body(Body::from_stream(resp.bytes_stream()))
            .expect("valid response")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn h(xff: Option<&str>) -> HeaderMap {
        let mut m = HeaderMap::new();
        if let Some(v) = xff {
            m.insert("x-forwarded-for", v.parse().unwrap());
        }
        m
    }
    fn addr(s: &str) -> SocketAddr {
        s.parse().unwrap()
    }

    #[test]
    fn stamp_matrix() {
        // Loopback peer + XFF: first entry trusted (Tailscale Serve case).
        assert_eq!(
            stamp_remote(addr("127.0.0.1:5555"), &h(Some("100.64.1.2, 10.0.0.5"))),
            "100.64.1.2"
        );
        // Loopback peer, no XFF: own peer address.
        assert_eq!(stamp_remote(addr("127.0.0.1:5555"), &h(None)), "127.0.0.1");
        // Non-loopback peer: XFF ignored — a client cannot claim to be local.
        assert_eq!(
            stamp_remote(addr("192.168.1.9:5555"), &h(Some("127.0.0.1"))),
            "192.168.1.9"
        );
        // IPv6 loopback + XFF.
        assert_eq!(stamp_remote(addr("[::1]:5555"), &h(Some("fd00::5, ::1"))), "fd00::5");
        // Empty first XFF entry falls through to the peer address.
        assert_eq!(stamp_remote(addr("127.0.0.1:5555"), &h(Some(" , 10.0.0.5"))), "127.0.0.1");
    }

    #[test]
    fn hop_by_hop_filter() {
        assert!(is_hop_by_hop(&header::TRANSFER_ENCODING));
        assert!(is_hop_by_hop(&header::CONNECTION));
        assert!(is_hop_by_hop(&header::UPGRADE));
        // These MUST pass through — the old whitelist dropped Location/ETag.
        assert!(!is_hop_by_hop(&header::CONTENT_LENGTH));
        assert!(!is_hop_by_hop(&header::CACHE_CONTROL));
        assert!(!is_hop_by_hop(&header::SET_COOKIE));
    }
}
