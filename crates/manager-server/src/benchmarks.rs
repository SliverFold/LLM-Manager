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
