//! Admin port: GET /stats and /health return {key: payload} for the LIVE
//! services; everything else is 404. Mirrors shim.py's Admin handler. The
//! manager's _shim_stats reads this to decide the shim is alive — a shim
//! that answers nothing here holds public ports invisibly, which is the
//! half-dead state that made chat go silent (see PORTING.md).

use crate::Shim;
use axum::extract::{Request, State};
use axum::http::{Response, StatusCode};
use axum::response::IntoResponse;
use std::sync::Arc;

pub async fn admin_handler(State(shim): State<Arc<Shim>>, req: Request) -> Response<axum::body::Body> {
    match req.uri().path() {
        "/stats" | "/health" => {
            let payload = serde_json::Value::Object(shim.stats_payload());
            (StatusCode::OK, axum::Json(payload)).into_response()
        }
        _ => (StatusCode::NOT_FOUND, "not found").into_response(),
    }
}
