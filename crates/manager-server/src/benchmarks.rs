//! Phase D.14: `GET /api/benchmarks/results` answered by the shell.
//!
//! The Benchmark card's history list. Its entire input is files under
//! `~/logs/benchmarks/` — saved GuideLLM reports plus their `.suite` and
//! `.preset` sidecars — exactly the class Phase D allows (config_read.rs's
//! two rules): no registry, no subprocess, no cache.
//!
//! Mirrored from app.py `benchmarks_results` + `_bench_dir` + `_bench_summary`,
//! including the shapes that look incidental:
//! * `?service` missing/blank -> 400 `service required`; `?limit` is
//!   `min(int(x or 20), 100)` — an unparseable limit is NOT the default, it
//!   raises in Flask (500), so the shell relays instead of guessing.
//! * glob `{service}_*.json` reverse-sorted BY NAME (Python sorts Paths),
//!   truncated to the limit BEFORE parsing — a report that fails to parse is
//!   dropped but still consumed its slot (the try/except wraps
//!   _bench_summary, not the glob). A key containing fnmatch metacharacters
//!   relays (character classes vs a literal prefix — not what the UI sends).
//! * every `x or fallback` is Python TRUTHINESS (0/''/[]/{} fall through
//!   too), and `_num` coerces JSON numbers to FLOAT: `5` in a report renders
//!   as `5.0` through Flask, so the mirror forces f64 — an int-shaped value
//!   re-emitting as an int is a byte diff.
//! * `.suite`: empty text -> null. `.preset`: JSON object -> perf_preset
//!   (' + '-joined ids or null) + perf_flags + run_ctx (only when `ctx` is
//!   an object); invalid JSON -> legacy text; JSON that parses but is not an
//!   object -> AttributeError in Python, which the caller also swallows ->
//!   the whole row is dropped.
//! * intel reports (`kind == 'intel'`) return early with scores; level rows
//!   only join when output_tps or ttft_ms exist; levels sort by concurrency
//!   (stable); total_seconds sums the durations; a run with no successful
//!   request gets null headlines instead of a "0 words/s" card.
//! * ts is `%Y-%m-%d %H:%M` in LOCAL time — same host, same zone.

use axum::extract::{Request, State};
use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use serde_json::{json, Value};
use std::path::{Path, PathBuf};

use crate::config_read::{json_response, serve_local};
use crate::proxy;

fn bench_dir(home: &Path) -> PathBuf {
    home.join("logs").join("benchmarks")
}

fn query_value(query: Option<&str>, key: &str) -> Option<String> {
    query?.split('&').find_map(|pair| {
        let mut kv = pair.splitn(2, '=');
        match (kv.next(), kv.next()) {
            (Some(k), Some(v)) if k == key => Some(v.to_string()),
            _ => None,
        }
    })
}

/// Python truthiness for JSON values — the rule behind every `x or y`.
fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// `expr or fallback` for an Optional lookup.
fn or_fb<'a>(v: Option<&'a Value>, fb: &'a Value) -> &'a Value {
    match v {
        Some(v) if truthy(v) => v,
        _ => fb,
    }
}

/// Python float(x) for JSON scalars (numbers only), forced through f64 so
/// ints re-emit float-style like Flask does.
/// Python `_num`: float(x) — bools count as 1.0/0.0, numeric strings coerce
/// ("3" -> 3.0; Python float() also accepts inf/nan spellings Rust doesn't,
/// which never appear in these files), anything else -> None.
fn num(v: &Value) -> Option<Value> {
    match v {
        Value::Bool(b) => Some(json!(if *b { 1.0 } else { 0.0 })),
        Value::String(s) => s.trim().parse::<f64>().ok().map(|x| json!(x)),
        other => Some(json!(other.as_f64()?)),
    }
}

/// {mean,p50,p95,min,max} from a metric's stats block, or None (_stat).
/// p50/p95 come from successful.percentiles; the v2 writers sometimes
/// emit the metric WITHOUT that key, so percentiles falls back to the
/// metric level — `or_fb(m.get(k), &empty)` in Python terms.
fn stat(m: &Value) -> Option<Value> {
    if !m.is_object() {
        return None;
    }
    let s = m.get("successful")?;
    if !s.is_object() {
        return None;
    }
    let s_empty = json!({});
    let sp = or_fb(s.get("percentiles"), &s_empty);
    let pget = |k: &str| sp.get(k).and_then(num);
    Some(json!({
        "mean": s.get("mean").and_then(num),
        "p50": pget("p50"),
        "p95": pget("p95"),
        "min": s.get("min").and_then(num),
        "max": s.get("max").and_then(num),
    }))
}

/// total_sum from a metric's stats block, or None (_total).
fn total_sum(m: &Value) -> Option<Value> {
    if !m.is_object() {
        return None;
    }
    let s = m.get("successful")?;
    if !s.is_object() {
        return None;
    }
    s.get("total_sum").and_then(num)
}

/// int(streams or ... or 1) — truncates floats, parses numeric strings, and
/// a value int() would REJECT drops the row (None), like Python raising.
fn to_int(v: &Value) -> Option<i64> {
    match v {
        Value::Bool(b) => Some(if *b { 1 } else { 0 }),
        Value::Number(n) => n.as_f64().map(|f| f.trunc() as i64),
        Value::String(s) => s.trim().parse::<i64>().ok(),
        _ => None,
    }
}

/// str(x) for scalars in the preset sidecar's ids list.
fn py_str(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Number(n) => n.to_string(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        Value::Null => "None".into(),
        other => other.to_string(),
    }
}

/// %Y-%m-%d %H:%M local time via libc (chrono is not a dependency).
fn local_ymdhm(t: &std::time::SystemTime) -> Option<String> {
    let secs = t.duration_since(std::time::UNIX_EPOCH).ok()?.as_secs() as libc::time_t;
    let mut tm = unsafe { std::mem::zeroed::<libc::tm>() };
    #[cfg(not(windows))]
    if unsafe { libc::localtime_r(&secs, &mut tm) }.is_null() {
        return None;
    }
    // The CRT's reentrant variant returns an errno, not a pointer.
    #[cfg(windows)]
    if unsafe { libc::localtime_s(&mut tm, &secs) } != 0 {
        return None;
    }
    Some(format!(
        "{:04}-{:02}-{:02} {:02}:{:02}",
        tm.tm_year + 1900,
        tm.tm_mon + 1,
        tm.tm_mday,
        tm.tm_hour,
        tm.tm_min
    ))
}

/// app.py:_bench_summary. None == row dropped (the caller's except Exception
/// swallows parse errors, sidecar read errors, and int()/attr errors).
/// Exact-JSON parse for Python-written report files.
///
/// Why not plain serde_json: this build's serde f64 parser is off by
/// 1 ULP on some 17-significant-digit decimals (probe below:
/// 10.044339895248413 parses to ...411). Python's json.load is correctly
/// rounded and jsonify re-emits the shortest repr of THAT double, while
/// flask_json prints Number tokens verbatim — one ULP off and the answer
/// is wrong on both bytes and parsed equality. So float literals are
/// masked into "\u0000f<token>" strings (serde never parses them), then
/// unmasked through std's correctly-rounded parser and re-injected as
/// Numbers, whose emitted repr matches Python's. Ints pass untouched,
/// like Python's json.load. Strings are tracked so digits inside them
/// are never masked.
fn parse_py_json(text: &str) -> Result<Value, ()> {
    let ch: Vec<char> = text.chars().collect();
    let mut out = String::with_capacity(text.len() + 16);
    let mut i = 0usize;
    let mut in_str = false;
    while i < ch.len() {
        let c = ch[i];
        if in_str {
            out.push(c);
            if c == '\\' && i + 1 < ch.len() {
                i += 1;
                out.push(ch[i]);
            } else if c == '"' {
                in_str = false;
            }
            i += 1;
            continue;
        }
        if c == '"' {
            in_str = true;
            out.push(c);
            i += 1;
            continue;
        }
        if c == '-' || c.is_ascii_digit() {
            // JSON number grammar scan: [-]int[.frac][e[+-]exp]
            let start = i;
            let mut has_frac = false;
            let mut ok = true;
            if c == '-' {
                i += 1;
                if i >= ch.len() || !ch[i].is_ascii_digit() { ok = false; }
            }
            while ok && i < ch.len() && ch[i].is_ascii_digit() { i += 1; }
            if ok && i < ch.len() && ch[i] == '.' {
                has_frac = true;
                i += 1;
                if i >= ch.len() || !ch[i].is_ascii_digit() { ok = false; }
                while ok && i < ch.len() && ch[i].is_ascii_digit() { i += 1; }
            }
            if ok && i < ch.len() && (ch[i] == 'e' || ch[i] == 'E') {
                let save = i;
                i += 1;
                if i < ch.len() && (ch[i] == '+' || ch[i] == '-') { i += 1; }
                if i >= ch.len() || !ch[i].is_ascii_digit() {
                    i = save; // not an exponent after all
                } else {
                    has_frac = true; // exponent floats too
                    while i < ch.len() && ch[i].is_ascii_digit() { i += 1; }
                }
            }
            if !ok || i == start {
                // not a number; emit one char and continue (valid JSON never hits this)
                i = start + 1;
                out.push(c);
                continue;
            }
            let token: String = ch[start..i].iter().collect();
            if has_frac {
                out.push_str("\"\\u0000f");
                out.push_str(&token);
                out.push('"');
            } else {
                out.push_str(&token);
            }
            continue;
        }
        out.push(c);
        i += 1;
    }
    let mut v = match serde_json::from_str::<Value>(&out) {
        Ok(v) => v,
        Err(_) => return Err(()), // invalid JSON: callers pick text-arm vs drop
    };
    fn unmask(v: &mut Value) {
        match v {
            Value::Object(m) => m.values_mut().for_each(unmask),
            Value::Array(a) => a.iter_mut().for_each(unmask),
            Value::String(s) => {
                if let Some(rest) = s.strip_prefix("\u{0}f") {
                    // std's parser is correctly rounded; non-finite tokens
                    // (Python Infinity) can't become Numbers and stay Null.
                    if let Ok(x) = rest.parse::<f64>() {
                        if let Some(n) = serde_json::Number::from_f64(x) {
                            *v = Value::Number(n);
                        } else {
                            *v = Value::Null;
                        }
                    }
                }
            }
            _ => {}
        }
    }
    unmask(&mut v);
    Ok(v)
}

#[cfg(test)]
mod parse_py_tests {
    use super::*;
    #[test]
    fn floats_survive_byte_exact() {
        for lit in [
            "10.044339895248413",
            "0.014563322067260742",
            "1.25",
            "-350.0", // Python re-emits shortest repr, not the file token (-3.5e2)
        ] {
            let v = parse_py_json(lit).unwrap();
            assert_eq!(v.to_string(), lit, "float {}", lit);
        }
    }
    #[test]
    fn ints_strings_and_nesting_untouched() {
        let src = r#"{"n": 42, "s": "10.044339895248413", "a": [1, -7, 2.5], "k\u0000f9": 1}"#;
        let v = parse_py_json(src).unwrap();
        assert_eq!(v["n"], 42);
        assert_eq!(v["s"].as_str().unwrap(), "10.044339895248413");
        assert_eq!(v["a"].to_string(), "[1,-7,2.5]");
        assert!(v.get("k\u{0}f9").is_some());
    }
}

fn bench_summary(path: &Path) -> Option<Value> {
    let text = std::fs::read_to_string(path).ok()?;
    let raw: Value = parse_py_json(&text).ok()?;
    let ts = local_ymdhm(&std::fs::metadata(path).ok()?.modified().ok()?)?;

    let mut out = serde_json::Map::new();
    out.insert("file".into(), json!(path.to_string_lossy()));
    out.insert("ts".into(), json!(ts));
    out.insert("suite".into(), Value::Null);
    let empty0 = json!({});
    out.insert(
        "model".into(),
        or_fb(
            or_fb(or_fb(raw.get("config"), &empty0).get("spec"), &empty0).get("backend"),
            &empty0,
        )
        .get("model")
        .cloned()
        .unwrap_or(Value::Null),
    );
    out.insert("levels".into(), json!([]));
    out.insert("total_seconds".into(), Value::Null);

    let stem = path.file_name()?.to_string_lossy().into_owned();
    let side = path.with_file_name(format!("{stem}.suite"));
    if side.exists() {
        let txt = std::fs::read_to_string(&side).ok()?;
        let t = txt.trim();
        let v = if t.is_empty() { Value::Null } else { json!(t) };
        out.insert("suite".into(), v);
    }
    let pside = path.with_file_name(format!("{stem}.preset"));
    if pside.exists() {
        let txt = std::fs::read_to_string(&pside).ok()?;
        let stamp_txt = txt.trim().to_string();
        match parse_py_json(&stamp_txt) {
            Ok(Value::Object(stamp)) => {
                let ids: Vec<String> = or_fb(stamp.get("ids"), &json!([]))
                    .as_array()
                    .map(|a| a.iter().map(py_str).collect())
                    .unwrap_or_default();
                let pp = if ids.is_empty() { Value::Null } else { json!(ids.join(" + ")) };
                out.insert("perf_preset".into(), pp);
                let ee = json!({});
                let aa = json!([]);
                out.insert("perf_flags".into(), json!({
                    "args": or_fb(stamp.get("args"), &aa),
                    "env": or_fb(stamp.get("env"), &ee),
                }));
                // UNCONDITIONAL insert: a non-dict ctx yields a present
                // run_ctx:null in the answer, not an absent key.
                let ctx = stamp
                    .get("ctx")
                    .filter(|c| c.is_object())
                    .cloned()
                    .unwrap_or(Value::Null);
                out.insert("run_ctx".into(), ctx);
            }
            Ok(_) => return None, // list/str/num preset: Python AttributeError -> row dropped
            Err(_) => {
                // ValueError branch: legacy text sidecar.
                let pp = if stamp_txt.is_empty() { Value::Null } else { json!(stamp_txt) };
                out.insert("perf_preset".into(), pp);
            }
        }
    }

    if raw.get("kind").and_then(Value::as_str) == Some("intel") {
        let model = or_fb(raw.get("model"), &Value::Null).clone();
        out.insert("model".into(), model);
        if out.get("suite") == Some(&Value::Null) {
            let s = or_fb(raw.get("suite"), &Value::Null).clone();
            out.insert("suite".into(), s);
        }
        let sc = or_fb(raw.get("scores"), &json!([])).clone();
        out.insert("scores".into(), sc);
        let tsec = raw.get("total_seconds").cloned().unwrap_or(Value::Null);
        out.insert("total_seconds".into(), tsec);
        return Some(Value::Object(out));
    }

    let empty = json!({});
    let mut levels: Vec<Value> = Vec::new();
    for b in raw.get("benchmarks").and_then(Value::as_array).cloned().unwrap_or_default() {
        let m = or_fb(b.get("metrics"), &empty).clone();
        let strat = or_fb(or_fb(b.get("config"), &empty).get("strategy"), &empty).clone();
        // streams or max_concurrency or 1, then int()
        let one = json!(1);
        let streams = strat
            .get("streams")
            .filter(|v| truthy(v))
            .or_else(|| strat.get("max_concurrency").filter(|v| truthy(v)))
            .unwrap_or(&one);
        let concurrency = to_int(streams)?;
        let rt = or_fb(m.get("request_totals"), &empty).clone();
        let tps = stat(or_fb(m.get("output_tokens_per_second"), &Value::Null));
        let ttft = stat(or_fb(m.get("time_to_first_token_ms"), &Value::Null));
        let itl = stat(or_fb(m.get("inter_token_latency_ms"), &Value::Null));
        let rps = stat(or_fb(m.get("requests_per_second"), &Value::Null));
        let total_tps = stat(or_fb(m.get("tokens_per_second"), &Value::Null));
        let get_mean = |s: &Option<Value>| s.as_ref().and_then(|s| s.get("mean")).cloned().unwrap_or(Value::Null);
        let lvl = json!({
            "concurrency": concurrency,
            "reqs": rt.get("total").and_then(num).unwrap_or(Value::Null),
            "ok": rt.get("successful").and_then(num).unwrap_or(Value::Null),
            "err": rt.get("errored").and_then(num).unwrap_or(Value::Null),
            "incomplete": rt.get("incomplete").and_then(num).unwrap_or(Value::Null),
            "rps": get_mean(&rps),
            "total_tps": get_mean(&total_tps),
            "prompt_tokens": total_sum(m.get("prompt_token_count").unwrap_or(&Value::Null)).unwrap_or(Value::Null),
            "output_tokens": total_sum(m.get("output_token_count").unwrap_or(&Value::Null)).unwrap_or(Value::Null),
            "total_tokens": total_sum(m.get("total_token_count").unwrap_or(&Value::Null)).unwrap_or(Value::Null),
            "output_tps": get_mean(&tps),
            "output_tps_p50": tps.as_ref().and_then(|s| s.get("p50")).cloned().unwrap_or(Value::Null),
            "ttft_ms": get_mean(&ttft),
            "ttft_ms_p95": ttft.as_ref().and_then(|s| s.get("p95")).cloned().unwrap_or(Value::Null),
            "ttft_ms_min": ttft.as_ref().and_then(|s| s.get("min")).cloned().unwrap_or(Value::Null),
            "ttft_ms_max": ttft.as_ref().and_then(|s| s.get("max")).cloned().unwrap_or(Value::Null),
            "itl_ms": get_mean(&itl),
            "itl_ms_p50": itl.as_ref().and_then(|s| s.get("p50")).cloned().unwrap_or(Value::Null),
            "itl_ms_p95": itl.as_ref().and_then(|s| s.get("p95")).cloned().unwrap_or(Value::Null),
            "duration_s": b.get("duration").and_then(num).unwrap_or(Value::Null),
        });
        if lvl["output_tps"] != Value::Null || lvl["ttft_ms"] != Value::Null {
            levels.push(lvl);
        }
    }
    levels.sort_by_key(|l| l["concurrency"].as_i64().unwrap_or(0)); // stable, like Python
    out.insert("levels".into(), Value::Array(levels));
    let ds: Vec<f64> = out
        .get("levels")
        .and_then(Value::as_array)
        .map(|a| a.iter().filter_map(|l| l["duration_s"].as_f64()).collect())
        .unwrap_or_default();
    if !ds.is_empty() {
        out.insert("total_seconds".into(), json!(ds.iter().sum::<f64>()));
    }
    let levels_arr = out.get("levels").and_then(Value::as_array).cloned().unwrap_or_default();
    if levels_arr.is_empty()
        || levels_arr.iter().all(|l| or_fb(l.get("ok"), &Value::Null).as_f64().unwrap_or(0.0) == 0.0)
    {
        out.insert("headlines".into(), json!({"output_tps": null, "ttft_ms": null}));
        return Some(Value::Object(out));
    }
    let c1 = levels_arr
        .iter()
        .find(|l| l["concurrency"].as_i64() == Some(1))
        .or_else(|| levels_arr.first())
        .cloned()
        .unwrap();
    out.insert("headlines".into(), json!({"output_tps": c1["output_tps"], "ttft_ms": c1["ttft_ms"]}));
    Some(Value::Object(out))
}

/// GET /api/benchmarks/results (app.py:benchmarks_results).
pub fn results(query: Option<&str>, home: &Path) -> Option<Response> {
    let service = query_value(query, "service").unwrap_or_default();
    let service = service.trim().to_string();
    if service.is_empty() {
        return Some(
            (
                StatusCode::BAD_REQUEST,
                crate::flask_json::ApiResponse(json!({"success": false, "message": "service required"})),
            )
                .into_response(),
        );
    }
    // min(int(x or 20), 100): absent/empty is 20; unparseable raises in
    // Flask (500) -> relay; a negative limit slices like Python's [:-n].
    let limit: i64 = match query_value(query, "limit").map(|s| s.trim().to_string()) {
        None => 20,
        Some(s) if s.is_empty() => 20,
        Some(s) => match s.parse::<i64>() {
            Ok(v) => v,
            Err(_) => return None,
        },
    };
    let limit = limit.min(100);

    // fnmatch metacharacters in the key: relay rather than reimplement
    // fnmatch's character classes for a shape the UI never sends.
    if service.contains(['[', '?', '*']) {
        return None;
    }

    let dir = bench_dir(home);
    let mut names: Vec<String> = Vec::new();
    if let Ok(rd) = std::fs::read_dir(&dir) {
        for e in rd.flatten() {
            let n = e.file_name().to_string_lossy().into_owned();
            if n.starts_with(&format!("{service}_")) && n.ends_with(".json") {
                names.push(n);
            }
        }
    }
    // Python sorted(glob(...), reverse=True) sorts full path strings.
    names.sort();
    names.reverse();
    if limit < 0 {
        let keep = (names.len() as i64 + limit).max(0) as usize;
        names.truncate(keep);
    } else {
        names.truncate(limit as usize);
    }

    let mut runs: Vec<Value> = Vec::new();
    for n in names {
        if let Some(run) = bench_summary(&dir.join(&n)) {
            runs.push(run);
        }
    }
    Some(json_response(json!({ "success": true, "runs": runs })))
}

pub async fn handle_results(State(proxy): State<proxy::Proxy>, req: Request) -> Response {
    let query = req.uri().query().map(str::to_owned);
    let local = crate::home_logs::home_dir().and_then(|home| results(query.as_deref(), &home));
    serve_local(local, proxy, req).await
}

/// `scores` reads `<report>.preset` the way `_stamp_of` does, which is a
/// three-way answer the UI renders differently: no sidecar -> (null, null),
/// unreadable/unparseable/non-object -> ("", null), object -> (' + '.join(ids),
/// str() on each id; ctx only when ctx is itself an object).
fn stamp_of(path: &Path) -> (Value, Value) {
    if !path.is_file() {
        return (Value::Null, Value::Null);
    }
    let Ok(txt) = std::fs::read_to_string(path) else {
        // A non-UTF-8 sidecar is an OSError, which Python lets 500. The shell
        // degrades to the "unreadable" arm instead — a documented divergence:
        // nothing writes one, and killing the card is worse than the label.
        return (json!(""), Value::Null);
    };
    let Ok(v) = parse_py_json(&txt) else {
        return (json!(""), Value::Null);
    };
    let Some(obj) = v.as_object() else {
        return (json!(""), Value::Null);
    };
    let ids: Vec<String> = obj
        .get("ids")
        .and_then(Value::as_array)
        .filter(|a| !a.is_empty())
        .map(|a| a.iter().map(py_str).collect())
        .unwrap_or_default();
    let label = if ids.is_empty() { String::new() } else { ids.join(" + ") };
    let ctx = match obj.get("ctx") {
        Some(v) if v.is_object() => v.clone(),
        _ => Value::Null,
    };
    (json!(label), ctx)
}

/// One row of the Benchmark Center store, limited to what `benchmarks_scores`
/// reads: kind, status, target.id, created, finished, id.
struct BcRun {
    id: String,
    kind: String,
    status: String,
    target_id: String,
    /// Kept as raw JSON, not coerced: `fin = finished or created or 0` follows
    /// Python truthiness and a string stays a string.
    created: Option<Value>,
    finished: Option<Value>,
}

/// benchcenter/store.py:root() + list_runs(include_legacy=False). The store
/// applies `schema.migrate` first, which only defaults keys this route never
/// reads (tags/favorite/configs/...), so the rows here carry just the six
/// fields above. `list_runs` then caps the list at 500 sorted by `created`
/// descending with missing values last — reproduced even though the filter
/// below rarely reaches the cap, because a box with 600 runs would otherwise
/// disagree about which 500 got considered.
///
/// `root()` mkdirs. A read-only GET in the shell deliberately does not: the
/// payload is identical either way (an absent dir and an empty one both list no
/// runs), and a dashboard request that creates directories is its own bug.
fn bc_runs(root: &Path) -> Option<Vec<BcRun>> {
    let Ok(rd) = std::fs::read_dir(root) else {
        return Some(Vec::new());
    };
    let mut rows: Vec<BcRun> = Vec::new();
    for e in rd.flatten() {
        let name = e.file_name().to_string_lossy().into_owned();
        if !name.ends_with(".json") || name.ends_with(".progress.json") {
            continue;
        }
        let Ok(txt) = std::fs::read_to_string(e.path()) else { continue };
        let Ok(v) = parse_py_json(&txt) else { continue };
        let Some(rec) = v.as_object() else { continue };
        let id = match rec.get("id") {
            Some(Value::String(s)) if !s.is_empty() => s.clone(),
            Some(v) if !v.is_null() => py_str(v),
            _ => continue, // `if isinstance(rec, dict) and rec.get('id')`
        };
        let target = rec.get("target").and_then(Value::as_object);
        rows.push(BcRun {
            id,
            kind: rec.get("kind").and_then(Value::as_str).unwrap_or_default().to_string(),
            status: rec.get("status").and_then(Value::as_str).unwrap_or_default().to_string(),
            target_id: target
                .and_then(|t| t.get("id"))
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string(),
            created: rec.get("created").cloned(),
            finished: rec.get("finished").cloned(),
        });
    }
    // list_runs' key is `(created is None, created or '')`. Numbers and strings
    // are kept in their own lane, and the whole list falls back to the backend
    // when the two lanes would have to be compared against each other — Python
    // raises TypeError out of `list_runs`, which the route does not catch (a
    // 500). Reproducing a crash is not worth a line of parity: relaying gives
    // the backend's own answer, same file, same moment.
    #[derive(PartialEq, PartialOrd)]
    enum SKey {
        Missing,
        Text(String),
        Num(f64),
    }
    let mut keyed: Vec<(SKey, BcRun)> = Vec::new();
    for r in rows {
        let k = match r.created.as_ref() {
            None | Some(Value::Null) => SKey::Missing,
            Some(Value::Bool(b)) => SKey::Num(if *b { 1.0 } else { 0.0 }),
            Some(Value::Number(n)) => match n.as_f64() {
                Some(f) => SKey::Num(f),
                None => SKey::Text(n.to_string()),
            },
            Some(Value::String(s)) => SKey::Text(s.clone()),
            Some(other) => SKey::Text(other.to_string()),
        };
        keyed.push((k, r));
    }
    let has_num = keyed.iter().any(|(k, _)| matches!(k, SKey::Num(_)));
    let has_text = keyed.iter().any(|(k, _)| matches!(k, SKey::Text(_)));
    if has_num && has_text {
        return None;
    }
    // rows.sort(key=key) ascending, then: present rows reversed, missing kept
    // at the end, cap at 500.
    let (mut present, mut missing): (Vec<(SKey, BcRun)>, Vec<(SKey, BcRun)>) =
        (Vec::new(), Vec::new());
    for e in keyed {
        if e.0 == SKey::Missing {
            missing.push(e);
        } else {
            present.push(e);
        }
    }
    present.sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(std::cmp::Ordering::Equal));
    present.reverse();
    present.extend(missing);
    present.truncate(500);
    Some(present.into_iter().map(|(_, r)| r).collect())
}

/// GET /api/benchmarks/scores (app.py:benchmarks_scores): per service, the
/// newest brains/tools/livebench report plus run history from
/// `~/logs/benchmarks`, the newest GuideLLM perf report, the newest finished
/// Benchmark Center run, and the live `config/bench_reference.json`.
pub fn scores(home: &Path, config_dir: Option<&Path>) -> Option<Response> {
    // Without the backend's config tree, bench_reference.json is unknowable,
    // so the honest answer is "the backend answers".
    let config_dir = config_dir?;
    let mut out = serde_json::Map::new();
    out.insert("success".into(), json!(true));

    // Published cloud reference scores, served live so an edit applies without
    // a restart. A corrupt file leaves reference at null (ValueError swallowed).
    let ref_path = config_dir.join("bench_reference.json");
    let mut reference = Value::Null;
    if ref_path.is_file() {
        if let Ok(txt) = std::fs::read_to_string(&ref_path) {
            if let Ok(v) = parse_py_json(&txt) {
                reference = v;
            }
        }
    }
    out.insert("reference".into(), reference);

    // ---- the archives: ~/logs/benchmarks ---------------------------------
    // Python's `^(.+)_(\d{8}_\d{6})\.json$`. One narrow divergence, noted and
    // accepted: \d in Python matches unicode digits, [0-9] here does not, and no
    // benchmark writer names a file in Devanagari numerals.
    static NAME_RE: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
    let re = NAME_RE.get_or_init(|| {
        regex::Regex::new(r"^(.+)_(\d{8}_\d{6})\.json$").expect("static regex")
    });

    #[derive(Clone)]
    struct IntelRun {
        t: std::time::SystemTime,
        scores: Value,
        preset: Value,
        ctx: Value,
    }
    type Stamp = std::time::SystemTime;
    let mut latest: std::collections::HashMap<(String, String), (Stamp, Value)> =
        std::collections::HashMap::new();
    let mut latest_perf: std::collections::HashMap<String, (Stamp, Value)> =
        std::collections::HashMap::new();
    let mut allruns: std::collections::HashMap<(String, String), Vec<IntelRun>> =
        std::collections::HashMap::new();
    let mut all_perf: std::collections::HashMap<String, Vec<(Stamp, Value)>> =
        std::collections::HashMap::new();

    let dir = bench_dir(home);
    if let Ok(rd) = std::fs::read_dir(&dir) {
        for e in rd.flatten() {
            let name = e.file_name().to_string_lossy().into_owned();
            if name.starts_with('.') {
                continue;
            }
            let Some(caps) = re.captures(&name) else { continue };
            let key = caps[1].to_string();
            let path = e.path();
            let Ok(txt) = std::fs::read_to_string(&path) else { continue };
            let Ok(raw) = parse_py_json(&txt) else { continue };
            let kind = raw.get("kind").and_then(Value::as_str).unwrap_or_default();
            let Ok(mt) = e.metadata().and_then(|m| m.modified()) else { continue };

            if kind != "intel" {
                // GuideLLM performance report -> newest (and every run) per service.
                if raw.get("benchmarks").is_some() {
                    if let Some(summ) = bench_summary(&path) {
                        let hl = summ.get("headlines").cloned().unwrap_or(Value::Null);
                        let tps = hl.get("output_tps").cloned().unwrap_or(Value::Null);
                        if !tps.is_null() {
                            // config.spec.backend.model, else the report's own
                            // model. A config whose spec is explicitly null is an
                            // AttributeError (500) in Python; read it as absent.
                            let model = raw
                                .get("config")
                                .and_then(|c| c.get("spec"))
                                .and_then(|s| s.get("backend"))
                                .and_then(|b| b.get("model"))
                                .filter(|v| !v.is_null() && !v.as_str().map(str::is_empty).unwrap_or(false))
                                .cloned()
                                .or_else(|| raw.get("model").cloned())
                                .unwrap_or(Value::Null);
                            let ent = json!({
                                "ts": summ.get("ts").cloned().unwrap_or(Value::Null),
                                "output_tps": tps,
                                "ttft_ms": hl.get("ttft_ms").cloned().unwrap_or(Value::Null),
                                "preset": match summ.get("perf_preset") {
                                    Some(v) if !v.is_null() => v.clone(),
                                    _ => json!(""),
                                },
                                "ctx": summ.get("run_ctx").cloned().unwrap_or(Value::Null),
                                "model": model,
                            });
                            all_perf.entry(key.clone()).or_default().push((mt, ent.clone()));
                            match latest_perf.get(&key) {
                                Some((t, _)) if *t >= mt => {}
                                _ => {
                                    latest_perf.insert(key, (mt, ent));
                                }
                            }
                        }
                    }
                }
                continue;
            }

            let suite = raw.get("suite").and_then(Value::as_str).unwrap_or_default();
            if !matches!(suite, "brains" | "tools" | "livebench") {
                continue;
            }
            let k = (key.clone(), suite.to_string());
            match latest.get(&k) {
                Some((t, _)) if *t >= mt => {}
                _ => {
                    latest.insert(k.clone(), (mt, raw.clone()));
                }
            }
            let (label, ctx) = stamp_of(&dir.join(format!("{name}.preset")));
            allruns.entry(k).or_default().push(IntelRun {
                t: mt,
                scores: or_fb(raw.get("scores"), &Value::Array(Vec::new())).clone(),
                preset: label,
                ctx,
            });
        }
    }

    // ---- the Benchmark Center store --------------------------------------
    let bc_root = std::env::var("BENCHCENTER_DIR")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| home.join("logs").join("benchcenter"));
    // (finished, run id) per service key. Python's `fin = finished or created
    // or 0` keeps whatever type the store holds, and the comparison that picks
    // the newest runs inside the one try that wraps the whole loop: a string
    // against a number raises TypeError there and drops ALL center data.
    // Truthy non-numbers therefore get an explicit arm rather than being
    // silently coerced; `fin` as a string also survives the max loop (str vs str
    // compares) but fails `fromtimestamp` in the per-key try, which drops only
    // that key. Both outcomes are reproduced.
    #[derive(Clone)]
    enum Fin {
        Num(f64),
        Str(String),
    }
    impl Fin {
        /// Python's `a or b or 0`, then the truthiness rules: None/0/False/"" /[]
        /// are falsy and fall through, everything else is used as-is.
        fn py_or(a: Option<&Value>, b: Option<&Value>) -> Option<Fin> {
            for v in [a, b] {
                match v {
                    Some(Value::Number(n)) => {
                        if let Some(f) = n.as_f64() {
                            if f != 0.0 {
                                return Some(Fin::Num(f));
                            }
                        } else {
                            return Some(Fin::Num(0.0)); // bignum: out of range anyway
                        }
                    }
                    Some(Value::Bool(true)) => return Some(Fin::Num(1.0)),
                    Some(Value::String(s)) if !s.is_empty() => {
                        return Some(Fin::Str(s.clone()))
                    }
                    Some(Value::Array(a)) if !a.is_empty() => {
                        return Some(Fin::Str(format!("{a:?}")))
                    }
                    Some(Value::Object(o)) if !o.is_empty() => {
                        return Some(Fin::Str(format!("{o:?}")))
                    }
                    _ => {}
                }
            }
            Some(Fin::Num(0.0))
        }
        /// True when Python would say `self > other`. A cross-type compare is
        /// TypeError: the caller drops the whole center map when that happens.
        fn gt(&self, other: &Fin) -> Result<bool, ()> {
            match (self, other) {
                (Fin::Num(a), Fin::Num(b)) => Ok(a > b),
                (Fin::Str(a), Fin::Str(b)) => Ok(a > b),
                _ => Err(()),
            }
        }
    }
    let mut center_latest: std::collections::HashMap<String, (Fin, String)> =
        std::collections::HashMap::new();
    let store_rows = match bc_runs(&bc_root) {
        Some(rows) => rows,
        // A store whose `created` mixes numbers and strings makes Python's
        // list_runs raise out of the route (a 500). The shell relays instead:
        // same file, same moment, no invented answer.
        None => return None,
    };
    'store: {
        for r in store_rows {
            if r.kind != "benchmark" || r.status != "done" {
                continue;
            }
            let Some(ck) = r.target_id.strip_prefix("service:") else { continue };
            let Some(fin) = Fin::py_or(r.finished.as_ref(), r.created.as_ref()) else {
                continue;
            };
            match center_latest.get(ck) {
                Some((cur, _)) => match fin.gt(cur) {
                    Ok(false) => {}
                    Ok(true) => {
                        center_latest.insert(ck.to_string(), (fin, r.id));
                    }
                    Err(_) => {
                        center_latest.clear();
                        break 'store;
                    }
                },
                None => {
                    center_latest.insert(ck.to_string(), (fin, r.id));
                }
            }
        }
    }

    // ---- assemble ---------------------------------------------------------
    let mut keys: std::collections::BTreeSet<String> = std::collections::BTreeSet::new();
    keys.extend(latest.keys().map(|(k, _)| k.clone()));
    keys.extend(latest_perf.keys().cloned());
    keys.extend(center_latest.keys().cloned());

    let mut models: Vec<Value> = Vec::new();
    for key in keys {
        let mut ent = serde_json::Map::new();
        ent.insert("key".into(), json!(key));
        for suite in ["brains", "tools", "livebench"] {
            let k = (key.clone(), suite.to_string());
            let Some((mt, raw)) = latest.get(&k) else { continue };
            let mut runs = allruns.get(&k).cloned().unwrap_or_default();
            runs.sort_by(|a, b| b.t.cmp(&a.t)); // stable: ties keep scan order
            ent.insert(
                suite.to_string(),
                json!({
                    "ts": local_ymdhm(mt),
                    "scores": or_fb(raw.get("scores"), &Value::Array(Vec::new())),
                    "preset": runs.first().map(|r| r.preset.clone()).unwrap_or(Value::Null),
                    "ctx": runs.first().map(|r| r.ctx.clone()).unwrap_or(Value::Null),
                    "runs": runs
                        .iter()
                        .take(12)
                        .map(|r| json!({
                            "ts": local_ymdhm(&r.t),
                            "scores": r.scores,
                            "preset": r.preset,
                            "ctx": r.ctx,
                        }))
                        .collect::<Vec<Value>>(),
                }),
            );
        }
        if let Some((_, perf)) = latest_perf.get(&key) {
            let mut perf = perf.as_object().cloned().unwrap_or_default();
            let mut runs = all_perf.get(&key).cloned().unwrap_or_default();
            runs.sort_by(|a, b| b.0.cmp(&a.0));
            if runs.len() > 1 {
                // The per-run list drops `model`: it repeats the headline's.
                perf.insert(
                    "runs".into(),
                    Value::Array(
                        runs.iter()
                            .take(12)
                            .map(|(_, e)| {
                                let mut m = e.as_object().cloned().unwrap_or_default();
                                m.remove("model");
                                Value::Object(m)
                            })
                            .collect(),
                    ),
                );
            }
            ent.insert("perf".into(), Value::Object(perf));
        }
        if let Some((Fin::Num(f), rid)) = center_latest.get(&key) {
            // store.run_path validates the id and the handler swallows that
            // ValueError: an id that would escape the store gets no center entry.
            let valid = rid.len() <= 120
                && !rid.contains("..")
                && rid.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '-'));
            if valid {
                let path = bc_root.join(format!("{rid}.json"));
                let rec = std::fs::read_to_string(&path)
                    .ok()
                    .and_then(|t| parse_py_json(&t).ok());
                let qs = rec
                    .as_ref()
                    .and_then(|r| r.get("configs"))
                    .and_then(Value::as_array)
                    .and_then(|cfgs| {
                        cfgs.iter().find_map(|c| {
                            let q = c.get("results")?.get("quality")?.get("score")?;
                            if q.is_null() || q == &json!(0) || q == &json!("") {
                                None
                            } else {
                                Some(q.clone())
                            }
                        })
                    });
                // fromtimestamp() also raises on a stamp outside the platform
                // range; that is the same per-key skip.
                let when = std::time::Duration::try_from_secs_f64(*f)
                    .ok()
                    .and_then(|d| std::time::UNIX_EPOCH.checked_add(d));
                if let (Some(when), Some(qs)) = (when, qs) {
                    ent.insert(
                        "center".into(),
                        json!({
                            "ts": local_ymdhm(&when),
                            "run_id": rid,
                            "run_name": rec
                                .as_ref()
                                .and_then(|r| r.get("name"))
                                .filter(|v| !v.is_null())
                                .cloned()
                                .unwrap_or(json!("")),
                            "scores": qs,
                        }),
                    );
                }
            }
        }
        // The report's own model string, preferring livebench, then tools, then
        // brains — while the entry's suite keys above are built in the opposite
        // order. Both orders are Python's; keep both.
        let mut model: Option<Value> = None;
        for suite in ["livebench", "tools", "brains"] {
            if let Some((_, raw)) = latest.get(&(key.clone(), suite.to_string())) {
                let m = raw.get("model").cloned().unwrap_or(Value::Null);
                if !m.is_null() && m != json!("") {
                    model = Some(m);
                    break;
                }
            }
        }
        if model.is_none() {
            if let Some((_, perf)) = latest_perf.get(&key) {
                let m = perf.get("model").cloned().unwrap_or(Value::Null);
                if !m.is_null() && m != json!("") {
                    model = Some(m);
                }
            }
        }
        if let Some(m) = model {
            ent.insert("model".into(), m);
        }
        models.push(Value::Object(ent));
    }
    out.insert("models".into(), Value::Array(models));
    Some(json_response(Value::Object(out)))
}

pub async fn handle_scores(State(proxy): State<proxy::Proxy>, req: Request) -> Response {
    let local = crate::home_logs::home_dir().and_then(|home| {
        let cfg = std::env::var("LLM_MANAGER_CONFIG_DIR")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .map(PathBuf::from);
        scores(&home, cfg.as_deref())
    });
    serve_local(local, proxy, req).await
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    fn home(tag: &str) -> PathBuf {
        // per-test subdir: cargo runs these in parallel in one process
        let p = std::env::temp_dir().join(format!("mgr-bench-{}-{}", std::process::id(), tag));
        fs::remove_dir_all(&p).ok();
        fs::create_dir_all(p.join("logs/benchmarks")).unwrap();
        p
    }

    fn body(resp: Response) -> Value {
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        let bytes = rt
            .block_on(axum::body::to_bytes(resp.into_body(), 1 << 20))
            .unwrap();
        serde_json::from_slice(&bytes).unwrap()
    }

    #[test]
    fn missing_service_is_400_shape() {
        let r = results(None, &home("nosvc")).unwrap();
        assert_eq!(body(r)["message"], "service required");
    }

    #[test]
    fn parses_levels_and_headlines() {
        let h = home("levels");
        let d = h.join("logs/benchmarks");
        fs::write(
            d.join("svc_a_1.json"),
            r#"{"config":{"spec":{"backend":{"model":"m1"}}},
                "benchmarks":[
                  {"duration":10.0,"config":{"strategy":{"streams":4}},"metrics":{
                    "output_tokens_per_second":{"successful":{"mean":30.0,"percentiles":{"p50":29.0,"p95":31.0}}},
                    "request_totals":{"total":100,"successful":100,"errored":0}}},
                  {"duration":5.0,"config":{"strategy":{"streams":1}},"metrics":{
                    "output_tokens_per_second":{"successful":{"mean":32.0}},
                    "time_to_first_token_ms":{"successful":{"mean":120.5}},
                    "request_totals":{"total":20,"successful":20}}}]}"#,
        )
        .unwrap();
        fs::write(d.join("svc_a_1.json.suite"), "suiteX\n").unwrap();
        let r = results(Some("service=svc"), &h).unwrap();
        let b = body(r);
        assert_eq!(b["runs"][0]["suite"], "suiteX");
        assert_eq!(b["runs"][0]["model"], "m1");
        assert_eq!(b["runs"][0]["levels"][0]["concurrency"], 1);
        assert_eq!(b["runs"][0]["headlines"]["output_tps"], 32.0);
        assert_eq!(b["runs"][0]["total_seconds"], 15.0);
    }

    #[test]
    fn intel_kind_and_bad_rows_dropped() {
        let h = home("intel");
        let d = h.join("logs/benchmarks");
        fs::write(
            d.join("svc_b_2.json"),
            r#"{"kind":"intel","model":"mm","suite":"brains","scores":[{"k":1}],"total_seconds":3}"#,
        )
        .unwrap();
        fs::write(d.join("svc_b_3.json"), b"{not json").unwrap();
        let r = results(Some("service=svc&limit=5"), &h).unwrap();
        let b = body(r);
        assert_eq!(b["runs"].as_array().unwrap().len(), 1);
        assert_eq!(b["runs"][0]["scores"][0]["k"], 1);
    }

    #[test]
    fn preset_sidecar_object_and_text() {
        let h = home("preset");
        let d = h.join("logs/benchmarks");
        fs::write(d.join("svc_c_1.json"), r#"{"benchmarks":[]}"#).unwrap();
        fs::write(d.join("svc_c_1.json.preset"), r#"{"ids":["mlock","bmm"],"args":["-x"],"env":{"A":"1"},"ctx":{"gpu":"amd"}}"#).unwrap();
        fs::write(d.join("svc_c_2.json"), r#"{"benchmarks":[]}"#).unwrap();
        fs::write(d.join("svc_c_2.json.preset"), "plain text stamp").unwrap();
        let r = results(Some("service=svc"), &h).unwrap();
        let b = body(r);
        // reverse name order: _2 first
        assert!(b["runs"][0]["file"].as_str().unwrap().ends_with("svc_c_2.json"));
        assert_eq!(b["runs"][0]["perf_preset"], "plain text stamp");
        assert_eq!(b["runs"][1]["perf_preset"], "mlock + bmm");
        assert_eq!(b["runs"][1]["run_ctx"]["gpu"], "amd");
    }

    // ---- scores (app.py:benchmarks_scores) --------------------------------

    #[cfg(unix)]
    fn set_mtime(p: &Path, secs: i64) {
        // The route orders everything by mtime, so a fixture that cannot set it
        // cannot be asserted on. utimensat is the portable-enough answer here;
        // the Windows side of this route is covered by the live shell trial.
        let c = std::ffi::CString::new(p.to_string_lossy().into_owned()).unwrap();
        let ts = [
            libc::timespec { tv_sec: secs, tv_nsec: 0 },
            libc::timespec { tv_sec: secs, tv_nsec: 0 },
        ];
        unsafe { libc::utimensat(libc::AT_FDCWD, c.as_ptr(), ts.as_ptr(), 0) };
    }

    #[cfg(unix)]
    fn perf_report(tps: f64) -> String {
        format!(
            r#"{{"config":{{"spec":{{"backend":{{"model":"GL"}}}}}},
               "benchmarks":[
                 {{"duration":4.0,"config":{{"strategy":{{"streams":1}}}},"metrics":{{
                   "output_tokens_per_second":{{"successful":{{"mean":{tps}}}}},
                   "time_to_first_token_ms":{{"successful":{{"mean":90.0}}}},
                   "request_totals":{{"total":10,"successful":10}}}}}}]}}"#
        )
    }

    #[cfg(unix)]
    fn bc_write(d: &Path, id: &str, body: &str) {
        fs::write(d.join(format!("{id}.json")), body).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn scores_merges_archives_sidecars_perf_and_center() {
        let h = home("scores");
        let d = h.join("logs/benchmarks");
        let bc = h.join("logs/benchcenter");
        fs::create_dir_all(&bc).unwrap();
        let cfg = h.join("config");
        fs::create_dir_all(&cfg).unwrap();
        fs::write(
            cfg.join("bench_reference.json"),
            r#"{"mxfp4":{"strata":{"scores":{"brains":42.0}}}}"#,
        )
        .unwrap();

        let put = |name: &str, body: &str, when: i64| {
            fs::write(d.join(name), body).unwrap();
            set_mtime(&d.join(name), when);
        };
        // Two brains runs: the newer one is the headline, both are history.
        put(
            "strata_20250101_000000.json",
            r#"{"kind":"intel","suite":"brains","model":"Q3","scores":[{"name":"read","score":4.0}]}"#,
            1735689600,
        );
        put(
            "strata_20250102_000000.json",
            r#"{"kind":"intel","suite":"brains","model":"Q38","scores":[{"name":"read","score":6.0}]}"#,
            1735776000,
        );
        fs::write(
            d.join("strata_20250102_000000.json.preset"),
            r#"{"ids":["mlock",101],"ctx":{"gpu":"R9700"}}"#,
        )
        .unwrap();
        // An empty model string must not win the model fallback.
        put(
            "strata_20250103_000000.json",
            r#"{"kind":"intel","suite":"tools","model":"","scores":[]}"#,
            1735862400,
        );
        // Two GuideLLM perf reports; the newest is the card, both are runs.
        put("strata_20250104_000000.json", &perf_report(20.0), 1735948800);
        put("strata_20250105_000000.json", &perf_report(30.0), 1736035200);
        fs::write(d.join("strata_20250105_000000.json.preset"), r#"{"ids":["pmlock"]}"#).unwrap();
        // Ignored: a suite the card does not render, a name that does not match
        // the stamp pattern, a dot-file, and a corrupt report.
        put("strata_20250106_000000.json", r#"{"kind":"intel","suite":"misc"}"#, 1736121600);
        put("notes_2025.json", r#"{"kind":"intel","suite":"brains"}"#, 1736121600);
        put(".hidden_20250101_000000.json", r#"{"kind":"intel","suite":"brains"}"#, 1736121600);
        put("strata_20250107_000000.json", "{not json", 1736208000);

        bc_write(&bc, "run-old", r#"{"id":"run-old","kind":"benchmark","status":"done","target":{"id":"service:strata"},"created":1000.0,"finished":1735700000.0,"name":"Old run","configs":[{"results":{"quality":{"score":70.0}}}]}"#);
        bc_write(&bc, "run-new", r#"{"id":"run-new","kind":"benchmark","status":"done","target":{"id":"service:strata"},"created":1100.0,"finished":1735900000.0,"name":"New run","configs":[{"results":{"quality":{"score":null}}},{"results":{"quality":{"score":81.5}}}]}"#);
        bc_write(&bc, "run-running", r#"{"id":"run-running","kind":"benchmark","status":"running","target":{"id":"service:strata"},"created":1200.0,"finished":1799999999.0,"configs":[{"results":{"quality":{"score":99.0}}}]}"#);
        bc_write(&bc, "run-other", r#"{"id":"run-other","kind":"benchmark","status":"done","target":{"id":"model:z"},"created":1300.0,"finished":1799999998.0,"configs":[{"results":{"quality":{"score":98.0}}}]}"#);
        fs::write(bc.join("run-new.progress.json"), r#"{"status":"running"}"#).unwrap();

        let r = scores(&h, Some(&cfg)).unwrap();
        let b = body(r);
        assert_eq!(b["success"], true);
        assert_eq!(b["reference"]["mxfp4"]["strata"]["scores"]["brains"], 42.0);
        let models = b["models"].as_array().unwrap();
        assert_eq!(models.len(), 1, "one service key: {b}");
        let m = &models[0];
        assert_eq!(m["key"], "strata");

        let brains = &m["brains"];
        assert_eq!(brains["scores"][0]["score"], 6.0);
        assert_eq!(brains["preset"], "mlock + 101");
        assert_eq!(brains["ctx"]["gpu"], "R9700");
        let runs = brains["runs"].as_array().unwrap();
        assert_eq!(runs.len(), 2);
        assert!(
            runs[0]["ts"].as_str().unwrap() > runs[1]["ts"].as_str().unwrap(),
            "newest first: {runs:?}"
        );
        assert_eq!(runs[0]["preset"], "mlock + 101");
        assert_eq!(runs[1]["preset"], Value::Null, "no sidecar, no label");

        assert_eq!(m["tools"]["scores"].as_array().unwrap().len(), 0);
        assert!(m.get("misc").is_none());
        assert!(m.get("hidden").is_none());

        let perf = &m["perf"];
        assert_eq!(perf["output_tps"], 30.0, "newest perf report wins");
        assert_eq!(perf["preset"], "pmlock");
        assert_eq!(perf["model"], "GL");
        let pruns = perf["runs"].as_array().unwrap();
        assert_eq!(pruns.len(), 2);
        assert!(pruns[0].get("model").is_none(), "runs drop the repeated model");
        assert_eq!(pruns[0]["output_tps"], 30.0);

        let center = &m["center"];
        assert_eq!(center["run_id"], "run-new");
        assert_eq!(center["run_name"], "New run");
        assert_eq!(center["scores"], 81.5, "first config with a score");
        // The stamp comes from the run's `finished`, formatted in local time.
        let want = local_ymdhm(
            &std::time::UNIX_EPOCH
                .checked_add(std::time::Duration::from_secs(1735900000))
                .unwrap(),
        );
        assert_eq!(center["ts"], serde_json::to_value(&want).unwrap());
        // livebench missing, tools' model is "", brains carries it.
        assert_eq!(m["model"], "Q38");
    }

    #[cfg(unix)]
    #[test]
    fn scores_center_store_edge_rules() {
        let h = home("scores-edge");
        let d = h.join("logs/benchmarks");
        let bc = h.join("logs/benchcenter");
        fs::create_dir_all(&bc).unwrap();
        fs::write(
            d.join("a_20250101_000000.json"),
            r#"{"kind":"intel","suite":"brains","model":"A","scores":[]}"#,
        )
        .unwrap();
        set_mtime(&d.join("a_20250101_000000.json"), 1735689600);

        // (1) A run whose id would escape the store gets no center entry.
        fs::write(
            bc.join("evil.json"),
            r#"{"id":"..","kind":"benchmark","status":"done","target":{"id":"service:a"},"created":1.0,"finished":1735700000.0,"configs":[{"results":{"quality":{"score":5.0}}}]}"#,
        )
        .unwrap();
        let b = body(scores(&h, Some(&h.join("config"))).unwrap());
        assert_eq!(b["models"][0].get("center"), None);

        // (2) A string `finished` next to a numeric one is a TypeError in the
        // one try that wraps the store loop: every center entry goes away.
        fs::remove_file(bc.join("evil.json")).unwrap();
        bc_write(&bc, "good", r#"{"id":"good","kind":"benchmark","status":"done","target":{"id":"service:a"},"created":1.0,"finished":1735700000.0,"configs":[{"results":{"quality":{"score":5.0}}}]}"#);
        bc_write(&bc, "str", r#"{"id":"str","kind":"benchmark","status":"done","target":{"id":"service:a"},"created":2.0,"finished":"soon","configs":[{"results":{"quality":{"score":6.0}}}]}"#);
        let b = body(scores(&h, Some(&h.join("config"))).unwrap());
        assert_eq!(b["models"][0].get("center"), None, "cross-type compare drops the store");
        assert_eq!(b["models"][0]["brains"]["scores"].as_array().unwrap().len(), 0);

        // (3) A store whose `created` mixes numbers and strings cannot even be
        // listed in Python: the shell relays rather than inventing an order.
        fs::remove_file(bc.join("str.json")).unwrap();
        let mixed = h.join("logs/benchcenter2");
        fs::create_dir_all(&mixed).unwrap();
        bc_write(&mixed, "n", r#"{"id":"n","created":1.0}"#);
        bc_write(&mixed, "s", r#"{"id":"s","created":"yesterday"}"#);
        assert!(bc_runs(&mixed).is_none());
    }
}

#[cfg(test)]
mod float_probe {
    /// Documents the raw-serde 1 ULP defect parse_py_json works around —
    /// assert-free so it stays an executable comment if serde is fixed.
    #[test]
    fn serde_float_roundtrip_is_ulp_off_on_this_build() {
        let s = "10.044339895248413";
        let std_v: f64 = s.parse().unwrap();
        let v: serde_json::Value = serde_json::from_str(s).unwrap();
        if std_v == v.as_f64().unwrap() {
            eprintln!("serde float parse fixed: parse_py_json still safe");
        }
    }
}
