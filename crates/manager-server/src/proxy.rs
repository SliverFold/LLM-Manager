//! Reverse proxy to the Python backend. Buffers the whole body (64 MB cap),
//! copies headers except hop-by-hop, and reproduces the security stamps that
//! frontend/manager-server.js + frontend/middleware.ts used to apply:
//!
//!   - X-Manager-Proxy: 1 (this process IS the dashboard proxy)
//!   - X-Manager-Remote: <peer IP> (first XFF entry only when OUR peer is
//!     loopback — the Tailscale Serve case — mirroring manager-server.js exactly)
//!
//! Both headers are always overwritten: a client-supplied value never passes.
//! The Host header is REPLACED with the backend authority, exactly like Next's
//! rewrites did (they proxy to API_URL and the client Host disappears). The
//! backend's rebinding wall then always sees a loopback name — locality is
//! decided by the socket peer plus these stamps, never by Host.
//! RESPONSES are streamed through (chunked/SSE/log-tail safe); REQUESTS stay
//! buffered under the cap, which the app's JSON calls never approach.
//! WebSocket upgrades are relayed too: the handshake is proxied with the same
//! stamps, then the two connections are spliced byte-for-byte.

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

/// Bridges hyper's own rt traits (which its `Upgraded` speaks) onto tokio's
/// traits, which `reqwest::Upgraded` and `tokio::io::copy_bidirectional` use.
/// `tokio::io::ReadBuf::unfilled` yields zeroed, initialized memory, so
/// wrapping it in a safe `hyper::rt::ReadBuf` is sound; after the read, the
/// filled bytes are initialized by definition, so advancing is sound too.
struct HyperAsTokio<T>(T);

impl<T: hyper::rt::Read + Unpin> tokio::io::AsyncRead for HyperAsTokio<T> {
    fn poll_read(
        self: std::pin::Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
        buf: &mut tokio::io::ReadBuf,
    ) -> std::task::Poll<std::io::Result<()>> {
        // tokio's ReadBuf is always zeroed; initialize_unfilled marks the
        // whole unfilled span initialized and hands it back as MaybeUninit —
        // re-slicing it as &mut [u8] is sound and is what hyper's safe
        // ReadBuf::new wants.
        let unfilled = buf.initialize_unfilled();
        let slice = unsafe { std::slice::from_raw_parts_mut(unfilled.as_mut_ptr(), unfilled.len()) };
        // Scoped so the borrow of `buf` ends before advance().
        let (r, n) = {
            let mut hbuf = hyper::rt::ReadBuf::new(slice);
            let r = std::pin::Pin::new(&mut self.get_mut().0).poll_read(cx, hbuf.unfilled());
            (r, hbuf.filled().len())
        };
        // Those n bytes were just written (or were already zeroed).
        buf.advance(n);
        r
    }
}

impl<T: hyper::rt::Write + Unpin> tokio::io::AsyncWrite for HyperAsTokio<T> {
    fn poll_write(
        self: std::pin::Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
        buf: &[u8],
    ) -> std::task::Poll<std::io::Result<usize>> {
        std::pin::Pin::new(&mut self.get_mut().0).poll_write(cx, buf)
    }
    fn poll_flush(
        self: std::pin::Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
    ) -> std::task::Poll<std::io::Result<()>> {
        std::pin::Pin::new(&mut self.get_mut().0).poll_flush(cx)
    }
    fn poll_shutdown(
        self: std::pin::Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
    ) -> std::task::Poll<std::io::Result<()>> {
        std::pin::Pin::new(&mut self.get_mut().0).poll_shutdown(cx)
    }
}

/// A client asking to switch protocols to WebSocket: `connection` lists
/// `upgrade` and `upgrade` names `websocket`. Both are comma lists and the
/// values are case-insensitive.
fn wants_ws_upgrade(headers: &HeaderMap) -> bool {
    let lists = |name: HeaderName, want: &str| {
        headers
            .get_all(name)
            .iter()
            .filter_map(|v| v.to_str().ok())
            .flat_map(|v| v.split(','))
            .any(|t| t.trim().eq_ignore_ascii_case(want))
    };
    lists(header::CONNECTION, "upgrade") && lists(header::UPGRADE, "websocket")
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

/// The X-Forwarded-For the front door forwards: the caller's chain plus OUR
/// socket peer. Next's standalone server appended this on every rewrite, and
/// app.py reads XFF in exactly one direction — it can mark a caller REMOTE,
/// never local — so this is how a LAN/tailnet caller stops looking like the
/// loopback hop between us and Flask. Without it the gate's no-network-password
/// branch (which decides from socket + XFF alone, before any stamp is read)
/// served an unpaired LAN caller that Next answered 403. A forged client XFF
/// cannot launder locality either: our peer is in the chain and is non-local.
pub fn xff_for(peer: SocketAddr, headers: &HeaderMap) -> String {
    let ip = peer.ip().to_string();
    match headers
        .get("x-forwarded-for")
        .and_then(|v| v.to_str().ok())
        .map(|v| v.trim())
    {
        Some(prev) if !prev.is_empty() => format!("{prev}, {ip}"),
        _ => ip,
    }
}

/// host:port of the backend URL — the value the forwarded `Host` header must
/// carry, replacing whatever the browser sent (Next rewrite parity).
pub fn backend_authority(backend: &str) -> String {
    let rest = backend
        .split_once("://")
        .map(|(_, r)| r)
        .unwrap_or(backend);
    rest.trim_end_matches('/')
        .split('/')
        .next()
        .unwrap_or("")
        .to_string()
}

#[derive(Clone)]
pub struct Proxy {
    client: reqwest::Client,
    backend: String,
    authority: String,
}

impl Proxy {
    pub fn new(backend: &str) -> Self {
        let backend = backend.trim_end_matches('/').to_string();
        let authority = backend_authority(&backend);
        Self {
            client: reqwest::Client::builder()
                .redirect(reqwest::redirect::Policy::none())
                .build()
                .expect("reqwest client"),
            authority,
            backend,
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

    /// WebSocket relay: proxy the handshake like any request (same stamps,
    /// Host replaced with the backend authority), then splice the two
    /// connections byte-for-byte. Once upgraded, frames/masking/fragmentation
    /// are the endpoints' business.
    async fn relay_upgrade(&self, req: Request, peer: SocketAddr) -> Response<Body> {
        let path = req.uri().path();
        let url = match req.uri().query() {
            Some(q) => format!("{}{}?{}", self.backend, path, q),
            None => format!("{}{}", self.backend, path),
        };
        let stamp = stamp_remote(peer, req.headers());
        let method = reqwest::Method::from_bytes(req.method().as_str().as_bytes())
            .unwrap_or(reqwest::Method::GET);

        let mut builder = self.client.request(method, &url);
        for (name, value) in req.headers().iter() {
            if is_hop_by_hop(name)
                || name == header::HOST
                || name == header::CONTENT_LENGTH
                || name.as_str() == X_MANAGER_REMOTE
                || name.as_str() == X_MANAGER_PROXY
                // XFF is ours to write (the caller's chain, plus our peer).
                || name.as_str() == "x-forwarded-for"
            {
                continue;
            }
            builder = builder.header(name.as_str(), value.as_bytes());
        }
        builder = builder
            .header(header::UPGRADE, "websocket")
            .header(header::CONNECTION, "upgrade")
            .header(X_MANAGER_REMOTE, stamp)
            .header(X_MANAGER_PROXY, "1")
            .header("x-forwarded-for", xff_for(peer, req.headers()))
            .header(header::HOST, self.authority.as_str());

        let resp = match builder.send().await {
            Ok(r) => r,
            Err(e) => {
                tracing::warn!(%url, error = %e, "ws handshake upstream unreachable");
                return Response::builder()
                    .status(StatusCode::BAD_GATEWAY)
                    .body(Body::from("backend unreachable"))
                    .unwrap();
            }
        };
        if resp.status() != StatusCode::SWITCHING_PROTOCOLS {
            // Backend refused the upgrade: relay the refusal as a normal response.
            let status = StatusCode::from_u16(resp.status().as_u16())
                .unwrap_or(StatusCode::BAD_GATEWAY);
            let ctype = resp.headers().get(header::CONTENT_TYPE).cloned();
            let bytes = resp.bytes().await.unwrap_or_default().to_vec();
            let mut b = Response::builder().status(status);
            if let Some(ct) = ctype {
                b = b.header(header::CONTENT_TYPE, ct);
            }
            return b.body(Body::from(bytes)).unwrap();
        }
        // Capture what the browser must see BEFORE upgrade() consumes resp.
        let handshake: Vec<(HeaderName, axum::http::HeaderValue)> = ["upgrade", "sec-websocket-accept", "sec-websocket-protocol", "sec-websocket-version"]
            .iter()
            .filter_map(|n| {
                HeaderName::from_bytes(n.as_bytes())
                    .ok()
                    .and_then(|hn| resp.headers().get(&hn).map(|v| (hn, v.clone())))
            })
            .collect();
        let upstream = match resp.upgrade().await {
            Ok(io) => io,
            Err(e) => {
                tracing::warn!(%url, error = %e, "ws upgrade handshake failed");
                return Response::builder()
                    .status(StatusCode::BAD_GATEWAY)
                    .body(Body::from("upgrade failed"))
                    .unwrap();
            }
        };
        let mut out = Response::new(Body::empty());
        *out.status_mut() = StatusCode::SWITCHING_PROTOCOLS;
        for (hn, v) in handshake {
            out.headers_mut().insert(hn, v);
        }
        // hyper parked the raw client connection in the request's extensions;
        // upgrade::on() claims it once this 101 has been written out.
        tokio::spawn(async move {
            match hyper::upgrade::on(req).await {
                Ok(up) => {
                    // hyper's Upgraded replays any read-ahead internally
                    // (Rewind); HyperAsTokio re-exposes it under tokio's
                    // traits so the standard bidirectional pump drives both
                    // halves until one closes.
                    let mut client = HyperAsTokio(up);
                    let mut back = upstream;
                    let _ = tokio::io::copy_bidirectional(&mut client, &mut back).await;
                }
                Err(e) => tracing::warn!(error = %e, "client ws upgrade did not complete"),
            }
        });
        out
    }

    pub async fn forward(&self, req: Request, peer: SocketAddr) -> Response<Body> {
        self.forward_or(req, peer, |_| None).await
    }

    /// `forward`, plus one chance to answer for ourselves when the relay could
    /// not happen. The closure gets the reqwest error and returns `None` to
    /// keep the 502 — a timeout, a reset mid-body or a protocol error is the
    /// backend's business; only `is_connect()` ("nothing listening on that
    /// port") means the backend is not there at all. That distinction is what
    /// keeps a broken backend visible instead of papered over.
    pub async fn forward_or(
        &self,
        req: Request,
        peer: SocketAddr,
        fallback: impl FnOnce(&reqwest::Error) -> Option<Response<Body>>,
    ) -> Response<Body> {
        // The sync form, on top of the async one: computing the answer eagerly
        // is exactly what the sync closure did before (sysfs reads, no awaits).
        self.forward_or_async(req, peer, |e| {
            let answered = fallback(&e);
            async move { answered }
        })
        .await
    }

    /// Same, for answers that need the network themselves — `/api/services`
    /// probes engines and containers before it can reply, so its fallback is
    /// an async closure.
    pub async fn forward_or_async<F, Fut>(
        &self,
        req: Request,
        peer: SocketAddr,
        fallback: F,
    ) -> Response<Body>
    where
        F: FnOnce(reqwest::Error) -> Fut,
        Fut: std::future::Future<Output = Option<Response<Body>>>,
    {
        if wants_ws_upgrade(req.headers()) {
            return self.relay_upgrade(req, peer).await;
        }
        let (parts, body) = req.into_parts();
        let path = parts.uri.path();
        let url = match parts.uri.query() {
            Some(q) => format!("{}{}?{}", self.backend, path, q),
            None => format!("{}{}", self.backend, path),
        };
        let stamp = stamp_remote(peer, &parts.headers);
        // Host is REPLACED with the backend authority (Next rewrite parity):
        // the wall reads locality from the socket peer + our stamps, and the
        // browser's Host would otherwise trip the rebinding check on a
        // Tailscale-Serve hop (Host = <box>.ts.net:9443, socket = loopback).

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
                // So is the XFF chain: forward the caller's entries, append us.
                || name.as_str() == "x-forwarded-for"
            {
                continue;
            }
            builder = builder.header(name.as_str(), value.as_bytes());
        }
        builder = builder
            .header(X_MANAGER_REMOTE, stamp)
            .header(X_MANAGER_PROXY, "1")
            .header("x-forwarded-for", xff_for(peer, &parts.headers))
            .header(header::HOST, self.authority.as_str());
        builder = builder.body(bytes);

        let resp = match builder.send().await {
            Ok(r) => r,
            Err(e) => {
                tracing::warn!(%url, error = %e, "proxy upstream unreachable");
                if let Some(local) = fallback(e).await {
                    return local;
                }
                return Response::builder()
                    .status(StatusCode::BAD_GATEWAY)
                    .body(Body::from("backend unreachable"))
                    .unwrap();
            }
        };

        let status = StatusCode::from_u16(resp.status().as_u16())
            .unwrap_or(StatusCode::BAD_GATEWAY);
        // Phase D.10 tee: for the handful of routes whose payload only the
        // Python backend can produce (Strata's catalog, the token/energy
        // ledger), keep the last real answer so `stale::replay` can serve it
        // if the port dies. Those routes are kilobytes of JSON, so buffering
        // them costs nothing and changes nothing the browser sees; every other
        // response keeps streaming untouched.
        if crate::stale::allowlisted(path) && status == StatusCode::OK {
            let ctype = resp
                .headers()
                .get(header::CONTENT_TYPE)
                .and_then(|v| v.to_str().ok())
                .unwrap_or("")
                .to_string();
            let copied: Vec<(HeaderName, axum::http::HeaderValue)> = resp
                .headers()
                .iter()
                .filter(|(name, _)| !is_hop_by_hop(name))
                .map(|(name, value)| (name.clone(), value.clone()))
                .collect();
            match resp.bytes().await {
                Ok(bytes) => {
                    crate::stale::remember(path, status.as_u16(), &ctype, &bytes);
                    let mut b = Response::builder().status(status);
                    for (name, value) in copied {
                        b = b.header(name, value.as_bytes());
                    }
                    return b.body(Body::from(bytes.to_vec())).expect("valid response");
                }
                // Half a body is worse than none: it cannot be streamed and it
                // must not be snapshotted, so this is a plain bad gateway.
                Err(e) => {
                    tracing::warn!(%url, error = %e, "snapshot route failed to buffer");
                    return Response::builder()
                        .status(StatusCode::BAD_GATEWAY)
                        .body(Body::from("backend body unreadable"))
                        .unwrap();
                }
            }
        }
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
    fn xff_chain_always_names_our_peer() {
        // Next's rewrite appended the peer to X-Forwarded-For; app.py reads XFF
        // in one direction only — it can mark a caller REMOTE. Skipping the
        // append is a missing gate: live on 2027-01-01, the day the shell took
        // the front door, an unpaired LAN caller got 200 on /api/services where
        // Next had answered 403.
        assert_eq!(xff_for(addr("192.168.1.9:5555"), &h(None)), "192.168.1.9");
        // Tailscale Serve: its XFF stays first, our loopback hop goes after.
        assert_eq!(
            xff_for(addr("127.0.0.1:5555"), &h(Some("100.64.1.2"))),
            "100.64.1.2, 127.0.0.1"
        );
        // A LAN caller forging a loopback entry cannot buy locality back.
        let forged = xff_for(addr("192.168.1.9:5555"), &h(Some("127.0.0.1")));
        assert_eq!(forged, "127.0.0.1, 192.168.1.9");
        assert!(crate::wall::xff_says_remote(&h(Some(forged.as_str()))));
        // The owner's own browser stays local (nothing but loopback in the chain).
        let mine = xff_for(addr("127.0.0.1:5555"), &h(None));
        assert_eq!(mine, "127.0.0.1");
        assert!(!crate::wall::xff_says_remote(&h(Some(mine.as_str()))));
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
    fn ws_upgrade_detection() {
        let mut h = HeaderMap::new();
        assert!(!wants_ws_upgrade(&h));
        h.insert(header::CONNECTION, "keep-alive, Upgrade".parse().unwrap());
        assert!(!wants_ws_upgrade(&h)); // no Upgrade: websocket yet
        h.insert(header::UPGRADE, "websocket".parse().unwrap());
        assert!(wants_ws_upgrade(&h));
        let mut h2 = HeaderMap::new();
        h2.insert(header::CONNECTION, "upGrAdE".parse().unwrap());
        h2.insert(header::UPGRADE, "WebSocket, chat".parse().unwrap());
        assert!(wants_ws_upgrade(&h2));
    }

    #[test]
    fn authority_extraction() {
        // The forwarded Host must be the backend's own host:port, never the
        // browser's (Next rewrites behaved this way; the wall depends on it).
        assert_eq!(backend_authority("http://127.0.0.1:9000"), "127.0.0.1:9000");
        assert_eq!(backend_authority("http://127.0.0.1:9000/"), "127.0.0.1:9000");
        assert_eq!(backend_authority("http://localhost:9000"), "localhost:9000");
        assert_eq!(backend_authority("https://box.example:8443"), "box.example:8443");
        assert_eq!(backend_authority("127.0.0.1:9000"), "127.0.0.1:9000");
        assert_eq!(backend_authority("http://127.0.0.1:9000/api"), "127.0.0.1:9000");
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
