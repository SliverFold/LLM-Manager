//! Strangler shell skeleton (Phase A/C of the Rust port).
//!
//! Shape: this process owns the public port. It serves the baked Next.js
//! frontend statically and proxies /api/* to the Python backend until the
//! endpoint families move over one by one. For now it proves the shell:
//! /api/health answers from Rust, everything else is proxied or served.

use std::path::PathBuf;

use axum::extract::Request;
use axum::http::StatusCode;
use axum::response::IntoResponse;
use axum::routing::get;
use axum::{Json, Router};
use tower_http::services::ServeDir;

mod proxy;

#[derive(Debug)]
struct Config {
    /// Public port this shell listens on (default 3000, the old Next port).
    port: u16,
    /// Python backend origin to proxy /api/* to until endpoints move over.
    backend: String,
    /// Directory holding the baked frontend (frontend/out or .next/static tree).
    static_dir: PathBuf,
}

impl Config {
    fn from_env() -> Self {
        Self {
            port: std::env::var("SHELL_PORT")
                .ok()
                .and_then(|p| p.parse().ok())
                .unwrap_or(3000),
            backend: std::env::var("BACKEND_ORIGIN")
                .unwrap_or_else(|_| "http://127.0.0.1:9000".to_string()),
            static_dir: std::env::var("STATIC_DIR")
                .map(PathBuf::from)
                .unwrap_or_else(|_| PathBuf::from("frontend/static-shell")),
        }
    }
}

async fn health() -> impl IntoResponse {
    (
        StatusCode::OK,
        Json(serde_json::json!({
            "ok": true,
            "shell": "manager-server",
            "phase": "A-skeleton",
        })),
    )
}

#[tokio::main]
async fn main() {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "info,tower_http=warn".into()),
        )
        .init();

    let cfg = Config::from_env();
    tracing::info!(
        port = cfg.port,
        backend = %cfg.backend,
        static_dir = %cfg.static_dir.display(),
        "manager-server shell starting"
    );

    let proxy = proxy::Proxy::new(&cfg.backend);

    // Static first; anything the baked frontend doesn't have goes to the backend.
    let static_and_proxy = ServeDir::new(&cfg.static_dir).fallback(tower::service_fn(
        move |req: Request| {
            let proxy = proxy.clone();
            async move { Ok::<_, std::convert::Infallible>(proxy.forward(req).await) }
        },
    ));

    let app = Router::new()
        .route("/api/health", get(health))
        .fallback(move |req: Request| {
            let svc = static_and_proxy.clone();
            async move {
                tower::ServiceExt::oneshot(svc, req)
                    .await
                    .unwrap_or_else(|never| match never {})
            }
        })
        .layer(tower_http::trace::TraceLayer::new_for_http());

    let listener = tokio::net::TcpListener::bind(("127.0.0.1", cfg.port))
        .await
        .expect("bind shell port");
    tracing::info!("listening on http://127.0.0.1:{}", cfg.port);
    axum::serve(listener, app)
        .with_graceful_shutdown(shutdown_signal())
        .await
        .expect("server");
}

async fn shutdown_signal() {
    let _ = tokio::signal::ctrl_c().await;
}
