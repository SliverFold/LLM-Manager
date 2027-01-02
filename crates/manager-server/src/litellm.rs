//! The LiteLLM gateway's route table — the cast the proxy routes with.
//!
//! This is the shell's copy of `_litellm_router_config` / `_litellm_router_yaml`
//! / `_litellm_write_router` / `_litellm_master_key`. It matters beyond the
//! summary card because `_litellm_sync_routes` decides whether to restart a live
//! proxy from `sha256(rendered config.yaml)`: build a table that means the same
//! thing but orders or quotes it differently and every Start bounces the gateway
//! out from under the chats using it.
//!
//! Two rules are load-bearing and easy to lose in a port:
//!   * A running card is routed TWICE when it has a readable name — the internal
//!     `svc-<key>` (what keys, friend configs and Hermes `gw` profiles already
//!     reference) and the slug of `gateway_name`/model. An alias never shadows
//!     anything: not an internal name, not a cloud route, not another card's
//!     alias — LiteLLM treats two entries with one name as a load-balancing pair,
//!     so a collision would split one person's chat across two machines.
//!   * Insertion order is part of the bytes. Cloud routes come first (cloud.json
//!     order), then services in services.json order, and `fallbacks` is built
//!     over the LOCAL routes in that same order.
//!
//! The live probes (`_port_listening`, `/v1/models`) are resolved by the caller
//! into a `Resolved` before the table is built: the Flask side calls them inline
//! and blocking, the shell's handlers are async, and the table logic is the same
//! either way — which also makes the whole table testable offline against the
//! Python oracle in tests/fixtures/litellm_router.json.

use std::path::Path;
use std::rc::Rc;

use serde_json::{json, Map, Value};

use crate::py_yaml::{safe_dump, Y};

/// `secrets.token_hex` length for the gateway master key (app.py:_litellm_master_key).
const MASTER_KEY_BYTES: usize = 16;

/// What the live box answered, resolved before the table is built.
pub struct Resolved {
    /// Ports answering right now (`installer._port_listening(port, ttl=0)`).
    pub listening: Vec<i64>,
    /// `/<v1/models>` ids per port, as `[{"id": ...}]` or bare strings.
    pub served: Map<String, Value>,
}

impl Resolved {
    pub fn listening(&self, port: i64) -> bool {
        self.listening.contains(&port)
    }
    fn served_ids(&self, port: i64, api_key: &str) -> Vec<String> {
        // app.py:_litellm_served_models asks the engine itself; the caller does
        // the HTTP and hands the ids over. An empty answer is normal (a server
        // with no /v1/models, or one that needs a key the card never set).
        let _ = api_key;
        match self.served.get(&port.to_string()) {
            Some(Value::Array(items)) => items
                .iter()
                .filter_map(|it| match it {
                    Value::Object(o) => o.get("id").and_then(|v| v.as_str()).map(str::to_string),
                    Value::String(s) => Some(s.clone()),
                    _ => None,
                })
                .collect(),
            _ => Vec::new(),
        }
    }
}

/// One `model_list` entry: the name plus `litellm_params` in the order PyYAML
/// will write them.
pub struct Entry {
    pub name: String,
    pub params: Vec<(String, String)>,
}

/// The table plus the Manager-side legend for each name.
pub struct Table {
    pub local: Vec<Entry>,
    pub cloud: Vec<Entry>,
    pub meta: Map<String, Value>,
}

/// `int(x or 0)` over the two places a card keeps a port, with Python's
/// swallow: a port that is not an integer at all becomes 0, which means "this
/// card is not routable" rather than an error.
fn port_of(svc: &Value) -> i64 {
    let dp = svc.get("default_params").and_then(Value::as_object);
    let raw = [dp.and_then(|d| d.get("port")), svc.get("port")]
        .into_iter()
        .flatten()
        .find(|v| !falsy(v))
        .unwrap_or(&Value::Null);
    match raw {
        Value::Bool(b) => i64::from(*b),
        Value::Number(n) => n.as_i64().or_else(|| n.as_f64().map(|f| f.trunc() as i64)).unwrap_or(0),
        Value::String(s) => s.trim().parse::<i64>().unwrap_or(0),
        _ => 0,
    }
}

/// Python's truthiness for a JSON value — `x or y` in app.py is everywhere.
fn falsy(v: &Value) -> bool {
    match v {
        Value::Null => true,
        Value::Bool(b) => !*b,
        Value::Number(n) => n.as_f64().map(|f| f == 0.0).unwrap_or(false),
        Value::String(s) => s.is_empty(),
        Value::Array(a) => a.is_empty(),
        Value::Object(o) => o.is_empty(),
    }
}

/// `str(a or b or fallback)` — the first truthy candidate, stringified.
fn or_str(svc: &Value, keys: &[&str], fallback: &str) -> String {
    for k in keys {
        if let Some(v) = svc.get(*k) {
            if !falsy(v) {
                return py_str(v);
            }
        }
    }
    fallback.to_string()
}

/// `str(v)` for the handful of shapes a card field can hold.
fn py_str(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Bool(b) => (if *b { "True" } else { "False" }).to_string(),
        Value::Null => "None".to_string(),
        other => other.to_string(),
    }
}

/// `_gateway_slug`: a public model name a person can read off a chat client.
/// Lowercase, path-safe, and it KEEPS the quant token — `Qwen3.8-Flash-Next
/// IQ3_S` becomes `qwen3.8-flash-next-iq3_s`, because a readable name that drops
/// what is actually running stops being readable. 48 CODE POINTS (a Python str
/// slice, not bytes).
pub fn gateway_slug(v: &Value) -> String {
    let raw = if falsy(v) { String::new() } else { py_str(v) };
    let s = raw.trim().to_lowercase();
    let re = regex::Regex::new(r"[^\w.+-]+").expect("static regex");
    let s = re.replace_all(&s, "-").into_owned();
    let s = s.trim_matches(|c: char| c == '-' || c == '.').to_string();
    s.chars().take(48).collect()
}

/// `<dir>/manager.key`, created on first use. The proxy's master key is written
/// into config.yaml, so losing it on a re-render would invalidate every key a
/// person handed out — hence the file, and 0600 on it.
pub fn master_key(dir: &Path) -> String {
    let kf = dir.join("manager.key");
    if let Ok(txt) = std::fs::read_to_string(&kf) {
        let k = txt.trim().to_string();
        if !k.is_empty() {
            return k;
        }
    }
    let k = format!("sk-mgr-{}", token_hex(MASTER_KEY_BYTES));
    if let Ok(()) = std::fs::create_dir_all(dir) {
        if std::fs::write(&kf, &k).is_ok() {
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                let _ = std::fs::set_permissions(&kf, std::fs::Permissions::from_mode(0o600));
            }
        }
        // An unwritable dir is not fatal here: it surfaces later as a failed
        // start, exactly as it does in the Flask path.
    }
    k
}

fn token_hex(n: usize) -> String {
    // A gateway master key must never be short or guessable, so the no-entropy
    // case keeps the right length out of clock + pid rather than coming up short.
    let mut buf = vec![0u8; n];
    if getrandom::fill(&mut buf).is_err() {
        let seed = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos() as u64 ^ (std::process::id() as u64) << 32)
            .unwrap_or(0);
        for (i, b) in buf.iter_mut().enumerate() {
            *b = (seed.wrapping_mul(6364136223846793005).wrapping_add(i as u64) >> 24) as u8;
        }
    }
    buf.iter().map(|b| format!("{b:02x}")).collect()
}

/// `_litellm_router_config`: (local entries, cloud entries, route legend).
pub fn router_config(services: &Value, cloud: &Value, live: &Resolved) -> Table {
    let mut local: Vec<Entry> = Vec::new();
    let mut cloud_entries: Vec<Entry> = Vec::new();
    let mut meta = Map::new();
    let mut used: Vec<String> = Vec::new();

    // Cloud first: these names are stable across restarts, and an alias may not
    // claim one of them.
    if let Some(map) = cloud.as_object() {
        for (eid, ep) in map {
            let model = ep.get("model").map(py_str).unwrap_or_default();
            let model = model.trim().to_string();
            if model.is_empty() {
                continue;
            }
            let base = crate::cloud_write::cloud_norm_base(
                &ep.get("base_url").map(py_str).unwrap_or_default(),
            );
            let prefix = crate::model_access::cloud_provider_for(&base);
            let prefix = if prefix == "anthropic" { "anthropic" } else { "openai" };
            // The Anthropic SDK wants the bare host, not the OpenAI-style path.
            let base = if prefix == "anthropic" && base.ends_with("/v1") {
                base[..base.len() - "/v1".len()].to_string()
            } else {
                base
            };
            let name = format!("cloud-{eid}");
            let key = ep
                .get("api_key")
                .filter(|v| !falsy(v))
                .map(py_str)
                .unwrap_or_else(|| "EMPTY".to_string());
            cloud_entries.push(Entry {
                name: name.clone(),
                params: vec![
                    ("model".to_string(), format!("{prefix}/{model}")),
                    ("api_base".to_string(), base),
                    ("api_key".to_string(), key),
                ],
            });
            used.push(name.clone());
            meta.insert(
                name,
                json!({
                    "kind": "cloud",
                    "endpoint": eid,
                    "label": ep.get("name").filter(|v| !falsy(v)).map(py_str).unwrap_or_else(|| model.clone()),
                    "model": model,
                }),
            );
        }
    }

    let cards = match services.as_object() {
        Some(m) => m,
        None => return Table { local, cloud: cloud_entries, meta },
    };
    for (key, s) in cards {
        if !s.is_object() {
            // A non-object card would raise AttributeError inside Flask (500).
            // Skipping keeps the table honest; the parity harness reports it.
            continue;
        }
        let port = port_of(s);
        if port == 0 || !live.listening(port) {
            continue;
        }
        let api_key = s.get("api_key").filter(|v| !falsy(v)).map(py_str).unwrap_or_default();
        let ids = live.served_ids(port, &api_key);
        let mid = ids
            .first()
            .cloned()
            .unwrap_or_else(|| s.get("model").filter(|v| !falsy(v)).map(py_str).unwrap_or_else(|| key.clone()));
        let params = vec![
            ("model".to_string(), format!("openai/{mid}")),
            ("api_base".to_string(), format!("http://127.0.0.1:{port}/v1")),
            ("api_key".to_string(), if api_key.is_empty() { "EMPTY".to_string() } else { api_key.clone() }),
        ];
        // Two cards serving the same model stay distinct through the internal
        // name, which is also why it is never replaced by the readable one.
        let svc = format!("svc-{key}");
        local.push(Entry { name: svc.clone(), params: params.clone() });
        used.push(svc.clone());
        let dp = s.get("default_params").and_then(Value::as_object);
        let mut info = Map::new();
        info.insert("kind".to_string(), json!("service"));
        info.insert("card".to_string(), json!(key));
        info.insert("label".to_string(), json!(or_str(s, &["name", "model"], key)));
        info.insert("model".to_string(), json!(s.get("model").map(py_str).unwrap_or_default()));
        // The id the engine itself answers with. For a llama.cpp-style card that
        // IS the file name, which says more than any alias can.
        info.insert("served".to_string(), json!(mid));
        info.insert("port".to_string(), json!(port));
        info.insert("loader".to_string(), json!(s.get("loader").map(py_str).unwrap_or_default()));
        let files: Vec<String> = [
            dp.and_then(|d| d.get("model_path")).map(py_str).unwrap_or_default(),
            s.get("model_file").map(py_str).unwrap_or_default(),
        ]
        .into_iter()
        .filter(|f| !f.is_empty())
        .collect();
        info.insert("files".to_string(), json!(files));
        let mut internal = info.clone();
        internal.insert("internal".to_string(), json!(true));
        meta.insert(svc.clone(), Value::Object(internal));

        let want = s
            .get("gateway_name")
            .filter(|v| !falsy(v))
            .or_else(|| s.get("model").filter(|v| !falsy(v)))
            .cloned()
            .unwrap_or_else(|| json!(key));
        let alias = gateway_slug(&want);
        if !alias.is_empty() && !used.contains(&alias) {
            local.push(Entry { name: alias.clone(), params });
            used.push(alias.clone());
            let mut aliased = info.clone();
            aliased.insert("alias_of".to_string(), json!(svc));
            meta.insert(alias, Value::Object(aliased));
        }
    }

    Table { local, cloud: cloud_entries, meta }
}

/// `_litellm_router_yaml`: (yaml text, summary, error). Split from the writer so
/// the sync can judge a change before applying it.
pub fn router_yaml(t: &Table, key: &str) -> Result<(String, Value), String> {
    if t.local.is_empty() && t.cloud.is_empty() {
        return Err(
            "Nothing to route: no service is running and no cloud endpoint is saved. \
             Start a service (or add one in the Cloud card), then start the gateway."
                .to_string(),
        );
    }
    let mut entries: Vec<Y> = Vec::new();
    for e in t.local.iter().chain(t.cloud.iter()) {
        entries.push(Y::map([(
            "model_name",
            Y::s(e.name.clone()),
        ), (
            "litellm_params",
            Y::Map(e.params.iter().map(|(k, v)| (k.clone(), Y::s(v.clone()))).collect()),
        )]));
    }
    let mut cfg: Vec<(&str, Y)> = Vec::new();
    cfg.push(("model_list", Y::seq(entries)));
    cfg.push(("litellm_settings", Y::map([("drop_params", Y::Bool(true))])));
    cfg.push((
        "general_settings",
        Y::map([
            ("master_key", Y::s(key.to_string())),
            // Spend logs stay metadata-only. Both default to False in the
            // vendored proxy, but this table is regenerated on every change:
            // pinning it means a LiteLLM upgrade cannot quietly start writing
            // other people's prompts into the key store.
            ("store_prompts_in_spend_logs", Y::Bool(false)),
            ("redact_tokens_in_spend_logs", Y::Bool(true)),
        ]),
    ));
    if !t.local.is_empty() && !t.cloud.is_empty() {
        // ONE list referenced by every local route, shared by reference exactly
        // as app.py does (`cloud_names` is one Python list). PyYAML writes it as
        // `&id001` under the first key and `*id001` under the rest, so a fresh
        // list per route would change config.yaml's bytes and bounce the proxy.
        let names: Rc<Vec<Y>> = Rc::new(t.cloud.iter().map(|c| Y::s(c.name.clone())).collect());
        let fallbacks: Vec<Y> = t
            .local
            .iter()
            .map(|e| Y::map([(e.name.as_str(), Y::shared(names.clone()))]))
            .collect();
        cfg.push((
            "router_settings",
            Y::map([("num_retries", Y::Int(1)),            ("fallbacks", Y::seq(fallbacks))]),
        ));
    }
    let text = safe_dump(&Y::Map(cfg.into_iter().map(|(k, v)| (k.to_string(), v)).collect()));
    let routes: Vec<Value> = t
        .local
        .iter()
        .chain(t.cloud.iter())
        .map(|e| {
            let mut v = t.meta.get(&e.name).cloned().unwrap_or_else(|| json!({}));
            if let Some(o) = v.as_object_mut() {
                o.insert("name".to_string(), json!(e.name));
            }
            v
        })
        .collect();
    let summary = json!({
        "local": t.local.iter().map(|e| e.name.clone()).collect::<Vec<String>>(),
        "cloud": t.cloud.iter().map(|e| e.name.clone()).collect::<Vec<String>>(),
        "fallbacks": !t.local.is_empty() && !t.cloud.is_empty(),
        "routes": routes,
    });
    Ok((text, summary))
}

/// `_litellm_write_router`: render and write `<dir>/config.yaml` (0600: this
/// file embeds cloud keys), then report the summary with the path.
pub fn write_router(dir: &Path, t: &Table, key: &str) -> Result<Value, String> {
    let (text, mut summary) = router_yaml(t, key)?;
    std::fs::create_dir_all(dir).map_err(|e| format!("Could not create {}: {e}", dir.display()))?;
    let out = dir.join("config.yaml");
    std::fs::write(&out, &text).map_err(|e| format!("Could not write {}: {e}", out.display()))?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = std::fs::set_permissions(&out, std::fs::Permissions::from_mode(0o600));
    }
    if let Some(o) = summary.as_object_mut() {
        o.insert("path".to_string(), json!(out.display().to_string()));
    }
    Ok(summary)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture() -> Vec<Value> {
        // Generated by tools/gen_litellm_fixture.py in the Python repo: the REAL
        // app.py helpers answering for synthetic live state, so these are
        // PyYAML's own bytes and Python's own table, not a transcription.
        let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../tests/fixtures/litellm_router.json");
        let txt = std::fs::read_to_string(path).expect("fixture present");
        serde_json::from_str(&txt).expect("fixture json")
    }

    #[test]
    fn the_rendered_table_matches_pyyaml_case_by_case() {
        let cases: Vec<Value> = fixture();
        assert_eq!(cases.len(), 11, "fixture drifted from the generator");
        let mut checked_yaml = 0;
        for c in &cases {
            let name = c["name"].as_str().unwrap();
            let listening: Vec<i64> = c["listening"]
                .as_array()
                .unwrap()
                .iter()
                .map(|v| v.as_i64().unwrap())
                .collect();
            let served = c["served"].as_object().unwrap().clone();
            let live = Resolved { listening, served };
            let table = router_config(&c["services"], &c["cloud"], &live);
            match router_yaml(&table, c["master_key"].as_str().unwrap()) {
                Err(e) => {
                    assert!(c["yaml"].is_null(), "{name}: Python produced a table");
                    assert_eq!(e, c["error"].as_str().unwrap(), "{name}: error text");
                }
                Ok((text, summary)) => {
                    checked_yaml += 1;
                    assert_eq!(text, c["yaml"].as_str().unwrap(), "{name}: config.yaml bytes");
                    assert_eq!(summary, c["summary"], "{name}: summary");
                }
            }
        }
        assert_eq!(checked_yaml, 10);
    }

    #[test]
    fn an_alias_never_shadows_an_internal_name_a_cloud_route_or_another_alias() {
        let cases: Vec<Value> = fixture();
        let c = cases.iter().find(|c| c["name"] == "alias_collisions").unwrap();
        let live = Resolved {
            listening: c["listening"].as_array().unwrap().iter().map(|v| v.as_i64().unwrap()).collect(),
            served: c["served"].as_object().unwrap().clone(),
        };
        let t = router_config(&c["services"], &c["cloud"], &live);
        let names: Vec<&str> = t.local.iter().map(|e| e.name.as_str()).collect();
        assert!(names.contains(&"svc-one"), "{names:?}");
        // one wanted svc-two, which is card two's internal name -> no alias.
        assert!(!names.contains(&"svc-two-2"), "{names:?}");
        assert_eq!(names.iter().filter(|n| **n == "same-name").count(), 1, "{names:?}");
        // The legend says which card each name belongs to and which is an alias.
        assert_eq!(t.meta["same-name"]["alias_of"], json!("svc-two"));
        assert_eq!(t.meta["svc-three"]["internal"], json!(true));
    }

    #[test]
    fn slug_keeps_the_quant_token_and_cuts_at_48_codepoints() {
        assert_eq!(gateway_slug(&json!("Qwen3.8-Flash-Next IQ3_S")), "qwen3.8-flash-next-iq3_s");
        assert_eq!(gateway_slug(&json!("  ---punct!!  ")), "punct");
        assert_eq!(gateway_slug(&Value::Null), "");
        // Python slices 48 CHARACTERS; a multibyte name must not be cut mid-char.
        let long = gateway_slug(&json!("模型 ".repeat(40)));
        assert_eq!(long.chars().count(), 48);
        assert!(long.chars().all(|c| c == '模' || c == '词' || c == '-' || c.is_alphanumeric()));
    }

    #[test]
    fn master_key_is_stable_per_directory_and_shaped_like_pythons() {
        let dir = std::env::temp_dir().join(format!("mgr-mk-{}", std::process::id()));
        let a = master_key(&dir);
        let b = master_key(&dir);
        assert_eq!(a, b, "a re-render must not hand out a new master key");
        assert!(a.starts_with("sk-mgr-") && a.len() == 7 + 2 * MASTER_KEY_BYTES, "{a}");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = std::fs::metadata(dir.join("manager.key")).unwrap().permissions().mode();
            assert_eq!(mode & 0o777, 0o600, "the key file holds the gateway's master key");
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_card_with_no_port_or_an_unlistening_port_is_not_routed() {
        let services = json!({
            "noprt": {"model": "No Port"},
            "stopped": {"port": 8085, "model": "Stopped"},
            "up": {"default_params": {"port": "8086"}, "model": "Up"},
            "weird": {"port": "not-a-port", "model": "Weird"},
        });
        let live = Resolved { listening: vec![8086], served: Map::new() };
        let t = router_config(&services, &json!({}), &live);
        let names: Vec<&str> = t.local.iter().map(|e| e.name.as_str()).collect();
        assert_eq!(names, vec!["svc-up", "up"]);
    }
}
