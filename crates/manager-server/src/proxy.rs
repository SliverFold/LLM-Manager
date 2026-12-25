//! Reverse proxy to the Python backend. Skeleton: buffer the whole body
//! (64 MB cap), copy headers except hop-by-hop. WebSocket upgrade and
//! streaming responses are deliberately NOT handled yet — log-tail and any
//! ws surfaces keep talking to the backend directly until this grows.

use axum::body::Body;
use axum::extract::Request;
use axum::http::{header, HeaderName, Response, StatusCode};

const MAX_BODY: usize = 64 * 1024 * 1024;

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

    pub async fn forward(&self, req: Request) -> Response<Body> {
        let (parts, body) = req.into_parts();
        let path = parts.uri.path();
        let url = match parts.uri.query() {
            Some(q) => format!("{}{}?{}", self.backend, path, q),
            None => format!("{}{}", self.backend, path),
        };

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
            // HOST is recomputed from the target URL by reqwest.
            if is_hop_by_hop(name) || name == header::HOST || name == header::CONTENT_LENGTH {
                continue;
            }
            builder = builder.header(name.as_str(), value.as_bytes());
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
