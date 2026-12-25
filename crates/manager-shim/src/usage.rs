//! Port of shim.py's usage extraction. The cache-spelling ladder and the
//! None-vs-0 distinction are the whole point: cached_named=false means the
//! backend never named a cache bucket (reported as absence, not 0%).

use serde_json::Value;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Usage {
    pub prompt: u64,
    pub completion: u64,
    pub cached: Option<u64>,
    pub cached_named: bool,
}

/// Python truthiness for JSON values (the shim mirrors shim.py's
/// `if req.get('stream')` semantics, where 1 / "yes" / {} are all truthy).
pub fn py_truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

fn as_u64(v: &Value) -> Option<u64> {
    if let Some(u) = v.as_u64() {
        return Some(u);
    }
    v.as_f64().filter(|f| *f >= 0.0).map(|f| f as u64)
}

/// Pull (prompt, completion, cached, cached_named) from a usage dict
/// however the backend spells it — the shim.py _usage_from_obj ladder:
/// prompt_tokens|input_tokens, completion_tokens|output_tokens, then
/// prompt_tokens_details/input_tokens_details/cached_tokens/
/// cache_read_input_tokens for the cache bucket.
pub fn usage_from_obj(obj: &Value) -> Option<Usage> {
    let o = obj.as_object()?;

    // python: obj.get('prompt_tokens', obj.get('input_tokens')) — the
    // fallback only fires when the key is MISSING, not when it is null.
    let pt = match o.get("prompt_tokens") {
        Some(v) => as_u64(v),
        None => o.get("input_tokens").and_then(as_u64),
    };
    let ct = match o.get("completion_tokens") {
        Some(v) => as_u64(v),
        None => o.get("output_tokens").and_then(as_u64),
    };

    // python: details = obj.get('prompt_tokens_details') or
    // obj.get('input_tokens_details') or {} — the first TRUTHY candidate
    // wins as the details dict. It does NOT stop the top-level
    // cached_tokens fallback: shim.py's elif chain only checks
    // details.get('cached_tokens') is not None before falling through.
    let details = o
        .get("prompt_tokens_details")
        .filter(|v| py_truthy(v))
        .or_else(|| o.get("input_tokens_details").filter(|v| py_truthy(v)));

    let mut cached: Option<u64> = None;
    if let Some(d) = details.and_then(|d| d.as_object()) {
        if let Some(v) = d.get("cached_tokens") {
            if !v.is_null() {
                cached = Some(as_u64(v).unwrap_or(0));
            }
        }
    }
    if cached.is_none() {
        if let Some(v) = o.get("cached_tokens") {
            if !v.is_null() {
                cached = Some(as_u64(v).unwrap_or(0));
            }
        }
    }
    if cached.is_none() {
        if let Some(v) = o.get("cache_read_input_tokens") {
            if !v.is_null() {
                cached = Some(as_u64(v).unwrap_or(0));
            }
        }
    }

    if pt.is_none() && ct.is_none() && cached.is_none() {
        return None;
    }
    Some(Usage {
        prompt: pt.unwrap_or(0),
        completion: ct.unwrap_or(0),
        cached,
        cached_named: cached.is_some(),
    })
}

/// Best-effort: find a usage object anywhere in a JSON body/line
/// (shim.py _scan_json_for_usage — same stack-DFS, checks each dict's own
/// 'usage' key before descending).
pub fn scan_json_for_usage(raw: &[u8]) -> Option<Usage> {
    let obj: Value = serde_json::from_slice(raw).ok()?;
    let mut stack = vec![obj];
    while let Some(cur) = stack.pop() {
        match cur {
            Value::Object(map) => {
                if let Some(u) = map.get("usage") {
                    if let Some(usage) = usage_from_obj(u) {
                        return Some(usage);
                    }
                }
                stack.extend(map.values().cloned());
            }
            Value::Array(items) => stack.extend(items),
            _ => {}
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn cache_spelling_ladder() {
        let u = usage_from_obj(&json!({
            "prompt_tokens": 100, "completion_tokens": 5,
            "prompt_tokens_details": {"cached_tokens": 25}
        }))
        .unwrap();
        assert_eq!((u.prompt, u.completion, u.cached, u.cached_named), (100, 5, Some(25), true));

        // OpenAI-flat spelling
        let u = usage_from_obj(&json!({"prompt_tokens": 10, "completion_tokens": 2, "cached_tokens": 0}))
            .unwrap();
        assert_eq!(u.cached, Some(0));
        assert!(u.cached_named); // a NAMED zero is still named

        // Anthropic-ish spelling
        let u = usage_from_obj(&json!({"input_tokens": 7, "output_tokens": 3, "cache_read_input_tokens": 4}))
            .unwrap();
        assert_eq!((u.prompt, u.completion, u.cached), (7, 3, Some(4)));
    }

    #[test]
    fn silent_backend_is_none_not_zero() {
        let u = usage_from_obj(&json!({"prompt_tokens": 10, "completion_tokens": 2})).unwrap();
        assert_eq!(u.cached, None);
        assert!(!u.cached_named);
    }

    #[test]
    fn empty_usage_object_returns_none() {
        assert!(usage_from_obj(&json!({})).is_none());
        assert!(usage_from_obj(&json!("string")).is_none());
    }

    #[test]
    fn details_dict_chain_and_top_level_fallback() {
        // {} is falsy in python -> input_tokens_details wins the 'or' chain
        let u = usage_from_obj(&json!({
            "prompt_tokens": 9, "prompt_tokens_details": {},
            "input_tokens_details": {"cached_tokens": 7}
        }))
        .unwrap();
        assert_eq!(u.cached, Some(7));
        // a truthy details dict picks WHICH details dict is read, but does
        // NOT stop the top-level fallback: shim.py's elif chain tests
        // details.get('cached_tokens') is not None, then obj.get(...) —
        // a details dict WITHOUT cached_tokens still falls through to it.
        let u = usage_from_obj(&json!({
            "prompt_tokens": 9, "prompt_tokens_details": {"other": 1}, "cached_tokens": 5
        }))
        .unwrap();
        assert_eq!(u.cached, Some(5));
        // but a details dict WITH cached_tokens wins over the top level
        let u = usage_from_obj(&json!({
            "prompt_tokens": 9, "prompt_tokens_details": {"cached_tokens": 3}, "cached_tokens": 5
        }))
        .unwrap();
        assert_eq!(u.cached, Some(3));
    }

    #[test]
    fn scan_finds_nested_usage() {
        let body = br#"{"a":{"b":[{"usage":{"prompt_tokens":3,"completion_tokens":1}}]}}"#;
        let u = scan_json_for_usage(body).unwrap();
        assert_eq!((u.prompt, u.completion), (3, 1));
        assert!(scan_json_for_usage(br#"{"choices":[]}"#).is_none());
    }

    #[test]
    fn python_truthiness() {
        assert!(py_truthy(&json!(1)));
        assert!(py_truthy(&json!("no")));
        assert!(!py_truthy(&json!(0)));
        assert!(!py_truthy(&json!("")));
        assert!(!py_truthy(&json!({})));
        assert!(!py_truthy(&Value::Null));
    }
}
