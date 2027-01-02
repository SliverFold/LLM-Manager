//! Phase Q.7: the gateway's readable-name route and the gateway restart,
//! answered in the shell under `MANAGER_MODEL_ACCESS_OWNER=shell`.
//!
//!   POST /api/gateway/name              app.py:9341 `gateway_name_set`
//!   POST /api/installer/gateway/restart  app.py:19664 `restart_hermes_gateway`
//!
//! Naming a card is a pure config write: one key in one card of services.json,
//! then the "the cast changed" bell. The table sync itself stays app.py's —
//! debounced, with the proxy bounce and the rail keepalive — exactly as in phase
//! G, where the shell only rings `/api/gateway/routes-changed`. What Q.7 adds is
//! that the bell now ANSWERS (`scheduled`, `reason`), because python's own
//! `gateway_name_set` returns `bounce`/`bounce_reason` from
//! `_litellm_routes_may_have_changed`, and a shell that guessed at them would
//! disagree with the backend about whether a resync was scheduled.
//!
//! The three refusals are the route's whole personality, and all three are
//! visible in the answer:
//!
//!   * `svc-` / `cloud-` are reserved for the internal routes — 400;
//!   * a name with no usable characters after the slug rules — 400;
//!   * a name that is ALREADY a route (live route, another saved card's alias,
//!     or a cloud endpoint) — 409, because LiteLLM treats two `model_list`
//!     entries with one name as a load-balancing pair, so a clash would split
//!     one friend's chat across two machines.
//!
//! `_litellm_taken_names` deliberately looks at the SAVED cards too, not only
//! the live routes: a stopped card still owns the name it would take the moment
//! it starts.

use std::collections::BTreeSet;

use axum::extract::State;
use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use serde_json::{json, Value};

use crate::flask_json::ApiResponse;
use crate::{config_read, config_write, inst_probe, launcher, litellm, model_access, wall};
use crate::proxy::Proxy;

const MAX_WRITE_BODY: usize = 4 * 1024 * 1024;

/// Both routes ride `MANAGER_MODEL_ACCESS_OWNER=shell`, the flag that already
/// decides who speaks for the gateway table (the keys, the friends, the mints).
/// Naming a card writes the alias that table is built from, and the restart is
/// the gateway the table runs on — one family, one switch, so the card table and
/// the route table never have two writers.
pub fn activated() -> bool {
    model_access::owner_flag()
}

// ---------------------------------------------------------------------------
// body coercion: `str(body.get('card') or '').strip()`
// ---------------------------------------------------------------------------

/// `str(v)` where v is a JSON value that already survived `or ''`, so it is
/// truthy. A str stays itself; every other type goes through `repr`, because
/// that is what Python's `str()` falls back to for containers — the case the
/// FastAPI 422 work already met, and the reason `py_repr` exists.
pub(crate) fn py_str_coerce(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        other => model_access::py_repr(other),
    }
}

/// `str(body.get(field) or '').strip()` — falsy (None, False, 0, "", [], {})
/// folds to the empty string BEFORE any coercion.
pub(crate) fn body_field(data: &Value, field: &str) -> String {
    match data.get(field) {
        Some(v) if model_access::truthy_json(v) => py_str_coerce(v).trim().to_string(),
        _ => String::new(),
    }
}

// ---------------------------------------------------------------------------
// `_litellm_taken_names`
// ---------------------------------------------------------------------------

/// Names already spoken for: the live routes, every OTHER saved card's
/// `svc-<key>` and readable alias, and every saved cloud endpoint.
///
/// `live` is `_litellm_router_config`'s model_list; an empty slice here is
/// app.py's `except Exception` around it (the saved-card half still counts).
/// `cloud_ids` is `_cloud_load()`'s keys; `None` is app.py's `except` there.
///
/// `Err(class)` is app.py crashing, not a refusal: the card loop has no type
/// guard, so a hand-edited services.json with a card that isn't a mapping dies
/// on `s.get('gateway_name')` — AttributeError — and the app-wide errorhandler
/// turns that into its 500 body. The order of the walk matters: the card being
/// renamed is skipped, so renaming a broken card crashes on the NEXT one (or
/// not at all, which is what then crashes on the write).
pub(crate) fn taken_names(
    services: &Value,
    cloud_ids: Option<&[String]>,
    live: &[String],
    exclude: &str,
) -> Result<BTreeSet<String>, &'static str> {
    let mut names: BTreeSet<String> = live.iter().cloned().collect();
    if let Some(obj) = services.as_object() {
        for (key, s) in obj {
            if key == exclude {
                continue;
            }
            let Some(card) = s.as_object() else {
                return Err("AttributeError");
            };
            names.insert(format!("svc-{key}"));
            // `_gateway_slug(s.get('gateway_name') or s.get('model') or key)`:
            // `_gateway_slug` takes `str(v or '')`, so a non-string value is
            // not a crash, it is just a strange name.
            let src = card
                .get("gateway_name")
                .filter(|v| model_access::truthy_json(v))
                .or_else(|| card.get("model").filter(|v| model_access::truthy_json(v)))
                .cloned()
                .unwrap_or_else(|| Value::String(key.clone()));
            let want = litellm::gateway_slug(&src);
            if !want.is_empty() {
                names.insert(want);
            }
        }
    }
    if let Some(ids) = cloud_ids {
        for eid in ids {
            names.insert(format!("cloud-{eid}"));
        }
    }
    Ok(names)
}

// ---------------------------------------------------------------------------
// the decision, apart from IO — in app.py's order
// ---------------------------------------------------------------------------

/// The clear branch: python's `s.pop('gateway_name', None)`, which for a card
/// that isn't a mapping crashes on `.pop` — TypeError for a list (it HAS pop,
/// but takes an index), AttributeError for a string or number (no pop at all).
pub(crate) fn clear_name(card: &mut Value) -> Result<(), (u16, String)> {
    if let Some(o) = card.as_object_mut() {
        o.remove("gateway_name");
        return Ok(());
    }
    Err((500, if card.is_array() { "TypeError" } else { "AttributeError" }.to_string()))
}

/// The two 400s python raises BEFORE it consults the route table — so a
/// reserved name never depends on what the gateway happens to be running.
pub(crate) fn precheck_slug(raw: &str) -> Result<String, (u16, String)> {
    let slug = litellm::gateway_slug(&Value::String(raw.to_string()));
    if slug.starts_with("svc-") || slug.starts_with("cloud-") {
        return Err((
            400,
            "svc- and cloud- are reserved for the internal routes; use a plain name like main."
                .to_string(),
        ));
    }
    if slug.is_empty() {
        return Err((400, "That name has no usable characters.".to_string()));
    }
    Ok(slug)
}

/// The clash refusal and the write. `s['gateway_name'] = slug` on a card that
/// isn't a mapping is Python's TypeError — reachable when that card was the
/// excluded one and no other broken card was in the walk.
pub(crate) fn write_name(
    card: &mut Value,
    slug: &str,
    taken: &BTreeSet<String>,
) -> Result<(), (u16, String)> {
    if taken.contains(slug) {
        return Err((
            409,
            format!(
                "\"{slug}\" is already a route here. Two models with one name would split traffic between them."
            ),
        ));
    }
    match card.as_object_mut() {
        Some(o) => {
            o.insert("gateway_name".into(), Value::String(slug.to_string()));
            Ok(())
        }
        None => Err((500, "TypeError".to_string())),
    }
}

/// The refusal shape every non-crash answer shares: `{'success': False,
/// 'message': ...}` at the status the route chose.
fn refuse(status: u16, message: String) -> Response {
    config_read::json_status(
        StatusCode::from_u16(status).unwrap_or(StatusCode::BAD_REQUEST),
        json!({"success": false, "message": message}),
    )
}

/// The success body. Key order is irrelevant (the responder sorts), the derived
/// name is the card's OWN model slugged, with the card key under it.
pub(crate) fn name_answer(card: &str, svc: &Value, slug: &str, bounce: bool) -> Value {
    let derived_src = svc
        .get("model")
        .filter(|v| model_access::truthy_json(v))
        .cloned()
        .unwrap_or_else(|| Value::String(card.to_string()));
    json!({
        "success": true,
        "card": card,
        "name": slug,
        "derived": litellm::gateway_slug(&derived_src),
        "internal": format!("svc-{card}"),
        "bounce": bounce,
        "bounce_reason": format!("gateway name for {card}"),
    })
}

// ---------------------------------------------------------------------------
// POST /api/gateway/name
// ---------------------------------------------------------------------------

/// app.py reads `request.json`, NOT `get_json(silent=True)`. That distinction is
/// a real behavior: a body that is not JSON, or a Content-Type that is not
/// `application/json`, makes werkzeug raise BadRequest/UnsupportedMediaType, and
/// the app-wide errorhandler lets HTTPException pass through — so the browser
/// gets Flask's HTML error page, not a JSON body. The shell does not reproduce
/// werkzeug's page, so it hands exactly those requests to the backend, which
/// answers them the way it always has.
fn content_type_is_json(req: &axum::extract::Request) -> bool {
    req.headers()
        .get(axum::http::header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .map(|ct| ct.split(';').next().unwrap_or("").trim().eq_ignore_ascii_case("application/json"))
        .unwrap_or(false)
}

pub async fn handle_gateway_name(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    let json_ct = content_type_is_json(&req);
    wall::serve_local_write_choice_async(proxy, req, MAX_WRITE_BODY, |b| async move {
        if !activated() {
            return wall::WriteChoice::Relay;
        }
        let Ok(data) = serde_json::from_slice::<Value>(&b) else {
            return wall::WriteChoice::Relay;
        };
        if !json_ct || !data.is_object() {
            // A JSON body under the wrong Content-Type is werkzeug's 415; a
            // top-level array/string/number is what `body.get` would crash on,
            // and python's `request.json or {}` keeps it as-is — Flask would
            // raise AttributeError on `.get`. Let the backend make that call.
            return wall::WriteChoice::Relay;
        }
        // No config dir means no honest copy of the card table: relay rather
        // than answer "No such service" out of a tree we did not read.
        let Some(dir) = config_read::paths().config_dir.clone() else {
            return wall::WriteChoice::Relay;
        };
        let Some(mut services) = config_read::services_or_fresh_default() else {
            return wall::WriteChoice::Relay;
        };
        let key = body_field(&data, "card");
        let Some(services_obj) = services.as_object().cloned() else {
            return wall::WriteChoice::Relay;
        };
        let Some(svc) = services_obj.get(&key).cloned() else {
            return wall::WriteChoice::Local(
                config_read::json_status(
                    StatusCode::NOT_FOUND,
                    json!({"success": false, "message": format!("No such service: {key}")}),
                ),
            );
        };
        let raw = body_field(&data, "name");
        let mut svc = svc;
        // app.py's order, which is observable: the two 400s come BEFORE the
        // route table is consulted, the taken-name walk (which can crash on a
        // hand-edited card) comes after them, and the 409 after that.
        let slug = if raw.is_empty() {
            match clear_name(&mut svc) {
                Ok(()) => String::new(),
                Err((_, ty)) => {
                    return wall::WriteChoice::Local(config_write::crash_envelope(&ty));
                }
            }
        } else {
            let slug = match precheck_slug(&raw) {
                Ok(s) => s,
                Err((status, message)) => {
                    return wall::WriteChoice::Local(refuse(status, message));
                }
            };
            let live = model_access::router_route_names().await.unwrap_or_default();
            let clouds = model_access::cloud_ids();
            let taken = match taken_names(&services, clouds.as_deref(), &live, &key) {
                Ok(t) => t,
                Err(ty) => return wall::WriteChoice::Local(config_write::crash_envelope(ty)),
            };
            if let Err((status, message)) = write_name(&mut svc, &slug, &taken) {
                if status == 500 {
                    return wall::WriteChoice::Local(config_write::crash_envelope(&message));
                }
                return wall::WriteChoice::Local(refuse(status, message));
            }
            slug
        };
        if let Some(obj) = services.as_object_mut() {
            obj.insert(key.clone(), svc.clone());
        }
        // `save_services_config()`: indent=4, ensure_ascii=False, private,
        // atomic. A failed write is app.py's uncaught OSError, which the
        // app-wide errorhandler answers with its class name.
        if let Err(e) = config_write::write_json_atomic_io(
            &dir.join("services.json"),
            &services,
            true,
        ) {
            let ty = config_write::py_oserror_name(&e);
            return wall::WriteChoice::Local(config_write::crash_envelope(ty));
        }
        // The bell, with app.py's verdict: did this ring schedule the debounced
        // table sync, or fold into one already pending?
        let bounce = launcher::routes_changed_verdict(&format!("gateway name for {key}")).await;
        wall::WriteChoice::Local(ApiResponse(name_answer(&key, &svc, &slug, bounce)).into_response())
    })
    .await
}

// ---------------------------------------------------------------------------
// POST /api/installer/gateway/restart  (app.py:19664)
// ---------------------------------------------------------------------------

pub async fn handle_gateway_restart(State(proxy): State<Proxy>, req: axum::extract::Request) -> Response {
    wall::serve_local_write_choice_async(proxy, req, MAX_WRITE_BODY, |_b| async move {
        if !activated() {
            return wall::WriteChoice::Relay;
        }
        let Some(hermes) = inst_probe::hermes_bin() else {
            return wall::WriteChoice::Local(
                config_read::json_status(
                    StatusCode::BAD_REQUEST,
                    json!({"success": false, "message": "hermes not found — install Hermes first"}),
                ),
            );
        };
        let mut c = std::process::Command::new(&hermes);
        c.args(["gateway", "restart"]);
        #[cfg(unix)]
        {
            // pc.detached_kwargs(): a session of its own, so the gateway outlives
            // the shell process that replaced the backend.
            use std::os::unix::process::CommandExt;
            c.process_group(0);
        }
        c.stdout(std::process::Stdio::null());
        c.stderr(std::process::Stdio::null());
        match c.spawn() {
            Ok(_) => wall::WriteChoice::Local(
                ApiResponse(json!({
                    "success": true,
                    "message": "Hermes gateway restarting — the UI will reconnect in a few seconds.",
                }))
                .into_response(),
            ),
            Err(e) => {
                // Python's `f'Failed to restart gateway: {e}'` on the Popen
                // failure: `[Errno 2] No such file or directory: '<bin>'`.
                let text = match e.raw_os_error() {
                    Some(2) => crate::hermes_cli_write::py_spawn_err(&hermes),
                    Some(n) => format!("[Errno {n}] {e}"),
                    None => format!("{e}"),
                };
                wall::WriteChoice::Local(
                    config_read::json_status(
                        StatusCode::INTERNAL_SERVER_ERROR,
                        json!({"success": false, "message": format!("Failed to restart gateway: {text}")}),
                    ),
                )
            }
        }
    })
    .await
}

// ---------------------------------------------------------------------------
// tests
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    fn cards() -> Value {
        json!({
            "alpha": {"model": "Qwen3.8-Flash-Next IQ3_S", "gateway_name": "main"},
            "beta": {"model": "gpt-oss 120b"},
        })
    }

    #[test]
    fn taken_names_covers_the_internal_name_the_alias_and_the_cloud_route() {
        let taken = taken_names(&cards(), Some(&["openrouter".to_string()]), &[], "ghost").unwrap();
        assert!(taken.contains("svc-alpha"));
        assert!(taken.contains("main"), "the saved alias");
        assert!(
            !taken.contains("qwen3.8-flash-next-iq3_s"),
            "an ALIASED card reserves the alias only: `gateway_name or model or key` stops at the first one"
        );
        assert!(taken.contains("svc-beta"), "every card in the table, running or not");
        assert!(taken.contains("gpt-oss-120b"), "an unaliased card reserves its derived model name");
        assert!(taken.contains("cloud-openrouter"));
    }

    #[test]
    fn the_excluded_card_is_the_only_one_skipped() {
        let taken = taken_names(&cards(), None, &[], "alpha").unwrap();
        assert!(!taken.contains("main"));
        assert!(!taken.contains("qwen3.8-flash-next-iq3_s"));
        assert!(taken.contains("gpt-oss-120b"));
    }

    #[test]
    fn a_live_route_name_is_taken_even_with_no_cards() {
        let taken = taken_names(&json!({}), None, &["some-live-route".to_string()], "").unwrap();
        assert_eq!(taken.iter().collect::<Vec<_>>(), vec!["some-live-route"]);
    }

    #[test]
    fn a_card_that_is_not_a_mapping_crashes_the_walk_like_pythons_get_does() {
        // app.py has no isinstance guard in this loop; it is the app-wide
        // errorhandler that turns the crash into a 500 carrying the class name.
        let with_list = json!({"alpha": {"model": "m"}, "broken": ["not", "a", "card"]});
        assert_eq!(
            taken_names(&with_list, None, &[], "alpha").err(),
            Some("AttributeError")
        );
        // Renaming the broken card skips it in the walk, so the walk survives —
        // the crash then happens at the write instead (see the write tests).
        assert!(taken_names(&with_list, None, &[], "broken").is_ok());
    }

    #[test]
    fn an_empty_name_clears_the_key_and_leaves_the_rest_of_the_card() {
        let mut card = json!({"model": "m", "gateway_name": "main", "port": 8080});
        clear_name(&mut card).expect("clear");
        assert!(card.get("gateway_name").is_none(), "pop('gateway_name', None)");
        assert_eq!(card.get("port"), Some(&json!(8080)), "the rest of the card stays");
    }

    #[test]
    fn the_internal_prefixes_are_refused_before_the_table_is_read() {
        for raw in ["svc-alpha", "cloud-openrouter"] {
            let (status, msg) = precheck_slug(raw).unwrap_err();
            assert_eq!(status, 400, "{raw}");
            assert_eq!(
                msg,
                "svc- and cloud- are reserved for the internal routes; use a plain name like main."
            );
        }
    }

    #[test]
    fn a_name_with_nothing_left_after_the_slug_rules_is_a_400_of_its_own() {
        let (status, msg) = precheck_slug("———").unwrap_err();
        assert_eq!(status, 400);
        assert_eq!(msg, "That name has no usable characters.");
        // The spaces python's .strip() eats are not what the empty check sees.
        assert_eq!(precheck_slug("  main  ").unwrap(), "main");
    }

    #[test]
    fn a_name_that_is_already_a_route_is_a_409_that_says_why() {
        let mut card = json!({"model": "m"});
        let mut taken = BTreeSet::new();
        taken.insert("main".to_string());
        let (status, msg) = write_name(&mut card, "main", &taken).unwrap_err();
        assert_eq!(status, 409);
        assert_eq!(
            msg,
            "\"main\" is already a route here. Two models with one name would split traffic between them."
        );
        assert!(card.get("gateway_name").is_none(), "a refusal must not write");
    }

    #[test]
    fn a_plain_name_is_stored_slugged() {
        let mut card = json!({"model": "m"});
        let slug = precheck_slug("  My Main Card!!  ").unwrap();
        write_name(&mut card, &slug, &BTreeSet::new()).expect("set");
        assert_eq!(slug, "my-main-card");
        assert_eq!(card.get("gateway_name"), Some(&json!("my-main-card")));
    }

    #[test]
    fn the_answer_carries_the_derived_name_the_internal_name_and_the_bell_verdict() {
        let svc = json!({"model": "Qwen3.8-Flash-Next IQ3_S", "gateway_name": "main"});
        let a = name_answer("alpha", &svc, "main", true);
        assert_eq!(a["derived"], "qwen3.8-flash-next-iq3_s");
        assert_eq!(a["internal"], "svc-alpha");
        assert_eq!(a["bounce"], true);
        assert_eq!(a["bounce_reason"], "gateway name for alpha");
        assert_eq!(a["name"], "main");
    }

    #[test]
    fn a_card_with_no_model_derives_from_its_key() {
        let a = name_answer("zz", &json!({"model": ""}), "", false);
        assert_eq!(a["derived"], "zz");
        assert_eq!(a["bounce"], false, "a folded ring says bounce=false");
    }

    #[test]
    fn body_fields_fold_falsy_values_but_stringify_containers_like_python() {
        let data = json!({"card": {"a": 1}, "name": 0});
        assert_eq!(body_field(&data, "card"), "{'a': 1}");
        assert_eq!(body_field(&data, "name"), "");
        assert_eq!(body_field(&json!({"name": "  x  "}), "name"), "x");
        assert_eq!(body_field(&json!({}), "name"), "");
    }

    #[test]
    fn a_card_that_is_not_a_mapping_crashes_with_pythons_class() {
        // Setting a name is `s['gateway_name'] = slug` — item assignment, which
        // every non-mapping refuses with TypeError. Clearing is `.pop`: a list
        // HAS pop but takes an index (TypeError), a string or number has it not
        // at all (AttributeError).
        for (card, ty) in [
            (json!(["not", "a", "card"]), "TypeError"),
            (json!("not a card"), "TypeError"),
            (json!(7), "TypeError"),
        ] {
            let mut card = card;
            let (status, got) = write_name(&mut card, "main", &BTreeSet::new()).unwrap_err();
            assert_eq!((status, got.as_str()), (500, ty), "{card}");
        }
        for (card, ty) in [
            (json!(["not", "a", "card"]), "TypeError"),
            (json!("not a card"), "AttributeError"),
            (json!(7), "AttributeError"),
        ] {
            let mut card = card;
            let (status, got) = clear_name(&mut card).unwrap_err();
            assert_eq!((status, got.as_str()), (500, ty), "{card}");
        }
    }
}
