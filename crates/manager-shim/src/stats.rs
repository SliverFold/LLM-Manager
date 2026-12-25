//! Per-service rolling stats. Mirrors ShimStats in shim.py 1:1 — the
//! /stats payload keys must match what the dashboard card consumes, and
//! the "never dilute unreported cache samples" rule is a deliberate fix
//! (a silent backend is a labeled absence, not a 0% hit).

use serde_json::{Map, Value};
use std::collections::VecDeque;
use std::sync::Mutex;

pub const SAMPLE_CAP: usize = 500;
pub const LIVE_WINDOW_S: f64 = 60.0;

pub fn now() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs_f64()
}

/// Python's round(x, d) for display values.
pub fn pyround(x: f64, d: i32) -> f64 {
    let f = 10f64.powi(d);
    (x * f).round() / f
}

#[derive(Clone, Copy)]
pub struct Sample {
    pub ts: f64,
    pub ttft: f64,
    pub decode: f64,
    pub gen: u64,
    pub prompt: u64,
    pub cached: Option<u64>,
    pub cached_named: bool,
}

struct Inner {
    samples: VecDeque<Sample>,
    prompt_total: u64,
    gen_total: u64,
    req_total: u64,
    running: i64,
    cache_named_seen: bool,
    last_done_ts: f64,
    last_rate: f64,
}

pub struct ShimStats {
    pub key: String,
    pub public_port: u16,
    pub upstream_port: u16,
    pub upstream_host: String,
    inner: Mutex<Inner>,
}

/// Decrements the in-flight counter when the request handler exits —
/// Drop so error paths can't leak the count.
pub struct RunningGuard<'a>(&'a ShimStats);

impl Drop for RunningGuard<'_> {
    fn drop(&mut self) {
        let mut g = self.0.inner.lock().unwrap();
        g.running -= 1;
    }
}

impl ShimStats {
    pub fn new(key: &str, public_port: u16, upstream_port: u16) -> Self {
        Self {
            key: key.into(),
            public_port,
            upstream_port,
            upstream_host: "127.0.0.1".into(),
            inner: Mutex::new(Inner {
                samples: VecDeque::with_capacity(SAMPLE_CAP),
                prompt_total: 0,
                gen_total: 0,
                req_total: 0,
                running: 0,
                cache_named_seen: false,
                last_done_ts: 0.0,
                last_rate: 0.0,
            }),
        }
    }

    pub fn begin(&self) -> RunningGuard<'_> {
        let mut g = self.inner.lock().unwrap();
        g.running += 1;
        g.req_total += 1;
        RunningGuard(self)
    }

    pub fn record(
        &self,
        ttft: f64,
        decode: f64,
        gen: u64,
        prompt: u64,
        cached: Option<u64>,
        cached_named: bool,
    ) {
        let mut g = self.inner.lock().unwrap();
        if g.samples.len() == SAMPLE_CAP {
            g.samples.pop_front();
        }
        g.samples.push_back(Sample {
            ts: now(),
            ttft,
            decode,
            gen,
            prompt,
            cached,
            cached_named,
        });
        g.prompt_total += prompt;
        g.gen_total += gen;
        if cached_named {
            g.cache_named_seen = true;
        }
        if decode > 0.0 && gen > 0 {
            g.last_rate = gen as f64 / decode;
            g.last_done_ts = now();
        }
    }

    pub fn payload(&self) -> Map<String, Value> {
        let (samples, prompt_total, gen_total, req_total, running, named, live) = {
            let g = self.inner.lock().unwrap();
            (
                g.samples.iter().cloned().collect::<Vec<_>>(),
                g.prompt_total,
                g.gen_total,
                g.req_total,
                g.running,
                g.cache_named_seen,
                if now() - g.last_done_ts < LIVE_WINDOW_S {
                    g.last_rate
                } else {
                    0.0
                },
            )
        };
        let mut out = Map::new();
        out.insert("loader".into(), Value::from("shim"));
        out.insert("service".into(), Value::from(self.key.clone()));

        let ttfts: Vec<f64> = samples.iter().filter(|s| s.ttft > 0.0).map(|s| s.ttft).collect();
        let decodes: Vec<(u64, f64)> = samples
            .iter()
            .filter(|s| s.decode > 0.0 && s.gen > 0)
            .map(|s| (s.gen, s.decode))
            .collect();
        // Client-observed prefill: FRESH prompt tokens over TTFT. Cached
        // prompt tokens were not prefilled — excluded when the engine names
        // them (the 52K-vs-2K prefix-cache bug); silent engines get an
        // upper bound.
        let prefills: Vec<f64> = samples
            .iter()
            .filter_map(|s| {
                let fresh = s.prompt.saturating_sub(s.cached.unwrap_or(0));
                if s.prompt > 0 && s.ttft > 0.0 && fresh > 0 {
                    Some(fresh as f64 / s.ttft.max(1e-6))
                } else {
                    None
                }
            })
            .collect();

        if !decodes.is_empty() {
            let gen_sum: u64 = decodes.iter().map(|(g, _)| g).sum();
            let dur_sum: f64 = decodes.iter().map(|(_, d)| d).sum();
            out.insert(
                "avg_tokens_per_sec".into(),
                if dur_sum > 0.0 {
                    Value::from(pyround(gen_sum as f64 / dur_sum, 1))
                } else {
                    Value::Null
                },
            );
        }
        out.insert("live_tokens_per_sec".into(), Value::from(pyround(live, 1)));
        if !ttfts.is_empty() {
            let mn = ttfts.iter().cloned().f64fold_min();
            let mx = ttfts.iter().cloned().f64fold_max();
            let avg = ttfts.iter().sum::<f64>() / ttfts.len() as f64;
            out.insert("ttft_min_s".into(), Value::from(pyround(mn, 2)));
            out.insert("ttft_avg_s".into(), Value::from(pyround(avg, 2)));
            out.insert("ttft_max_s".into(), Value::from(pyround(mx, 2)));
        }
        if !prefills.is_empty() {
            out.insert("prefill_min".into(), Value::from(pyround(prefills.iter().cloned().f64fold_min(), 1)));
            out.insert("prefill_avg".into(), Value::from(pyround(prefills.iter().sum::<f64>() / prefills.len() as f64, 1)));
            out.insert("prefill_max".into(), Value::from(pyround(prefills.iter().cloned().f64fold_max(), 1)));
            out.insert("prefill_last".into(), Value::from(pyround(prefills[prefills.len() - 1], 1)));
        }
        out.insert("prompt_tokens".into(), Value::from(prompt_total));
        out.insert("generation_tokens".into(), Value::from(gen_total));
        out.insert("requests_running".into(), Value::from(running));
        out.insert("total_requests".into(), Value::from(req_total));

        // CACHE: backend-named only. Never divide by a denominator that
        // includes unreported responses.
        let rep: Vec<&Sample> = samples.iter().filter(|s| s.cached_named).collect();
        if !rep.is_empty() {
            let pc: u64 = rep.iter().map(|s| s.prompt).sum();
            let cc: u64 = rep.iter().map(|s| s.cached.unwrap_or(0)).sum();
            if pc > 0 {
                let pct = pyround(cc as f64 / pc as f64 * 100.0, 1);
                out.insert("cache_hit_pct".into(), Value::from(pct));
                out.insert("cache_hit_avg_pct".into(), Value::from(pct));
                out.insert("cache_read".into(), Value::from(cc));
            }
        }
        out.insert("cache_reported".into(), Value::from(named));
        let mut sources = Map::new();
        sources.insert("throughput".into(), Value::from("shim"));
        sources.insert(
            "cache".into(),
            Value::from(if named { "backend-usage" } else { "none" }),
        );
        sources.insert("queue".into(), Value::from("connections"));
        out.insert("sources".into(), Value::Object(sources));
        let mut shim = Map::new();
        shim.insert("public_port".into(), Value::from(self.public_port as u64));
        shim.insert("upstream".into(), Value::from(self.upstream_port.to_string()));
        out.insert("shim".into(), Value::Object(shim));
        out
    }
}

// f64 isn't Ord; these keep min/max readable without unwrap chains.
trait F64Fold: Iterator<Item = f64> + Sized {
    fn f64fold_min(self) -> f64 {
        self.fold(f64::INFINITY, f64::min)
    }
    fn f64fold_max(self) -> f64 {
        self.fold(f64::NEG_INFINITY, f64::max)
    }
}
impl<I: Iterator<Item = f64>> F64Fold for I {}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cache_never_dilutes_unreported() {
        let st = ShimStats::new("svc", 1, 2);
        // One reported sample: 25 of 100 prompt tokens cached.
        st.record(0.5, 1.0, 10, 100, Some(25), true);
        // One silent sample with 100 prompt tokens: must NOT enter the
        // denominator (the diluted number would be 12.5%).
        st.record(0.4, 1.0, 5, 100, None, false);
        let p = st.payload();
        assert_eq!(p["cache_hit_pct"], serde_json::json!(25.0));
        assert_eq!(p["cache_read"], serde_json::json!(25));
        assert_eq!(p["cache_reported"], serde_json::json!(true));
        assert_eq!(p["sources"]["cache"], serde_json::json!("backend-usage"));
    }

    #[test]
    fn silent_backend_reports_absence() {
        let st = ShimStats::new("svc", 1, 2);
        st.record(0.5, 1.0, 10, 100, None, false);
        let p = st.payload();
        assert!(p.get("cache_hit_pct").is_none());
        assert_eq!(p["cache_reported"], serde_json::json!(false));
        assert_eq!(p["sources"]["cache"], serde_json::json!("none"));
    }

    #[test]
    fn prefill_excludes_cached() {
        let st = ShimStats::new("svc", 1, 2);
        // 100 prompt, 40 cached, TTFT 0.2s -> fresh prefill = 60/0.2 = 300.
        st.record(0.2, 1.0, 10, 100, Some(40), true);
        let p = st.payload();
        assert_eq!(p["prefill_last"], serde_json::json!(300.0));
    }

    #[test]
    fn rates_totals_and_guards() {
        let st = ShimStats::new("svc", 1, 2);
        {
            let g = st.begin();
            assert_eq!(st.payload()["requests_running"], serde_json::json!(1));
            drop(g);
        }
        st.record(0.3, 0.5, 25, 50, None, false); // 50 tok/s
        let p = st.payload();
        assert_eq!(p["avg_tokens_per_sec"], serde_json::json!(50.0));
        assert_eq!(p["live_tokens_per_sec"], serde_json::json!(50.0));
        assert_eq!(p["prompt_tokens"], serde_json::json!(50));
        assert_eq!(p["generation_tokens"], serde_json::json!(25));
        assert_eq!(p["total_requests"], serde_json::json!(1));
        assert_eq!(p["requests_running"], serde_json::json!(0));
    }
}
