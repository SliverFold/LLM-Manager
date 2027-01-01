//! Byte-for-byte `jsonify` serialization.
//!
//! Flask 3's `jsonify` is not "some JSON" — it is exactly
//! `json.dumps(obj, sort_keys=True, separators=(",", ":"))` with the default
//! `ensure_ascii=True`, and the body ends with `b"\n"`. Verified against this
//! repo's own Flask (3.1.3):
//!
//! ```text
//! jsonify({"logs": "café 中 — ok\n", "success": True})
//!   -> b'{"logs":"caf\\u00e9 \\u4e2d \\u2014 ok\\n","success":true}\n'
//! ```
//!
//! `serde_json::to_string` differs from that in three ways that matter once
//! anything checksums a body instead of parsing it: no trailing newline, no
//! key sorting (serde sorts a `Map` only when it is a `Map`; a value passed
//! through `json!` from a parsed file keeps whatever order the file had), and
//! non-ASCII emitted as raw UTF-8 instead of `\uXXXX`. So Phase D's promise —
//! the shell's answer is indistinguishable from the backend's — needs this
//! writer, not `to_string`.
//!
//! Rules mirrored, with the Python-visible reason for each:
//! * keys sorted (Flask's `sort_keys=True`), compact separators;
//! * `"` `\` escaped with a backslash, control chars as `\b \f \n \r \t` and
//!   anything else below 0x20 as `\u00XX`;
//! * `/` is NOT escaped (json.dumps leaves it alone — the logs are full of
//!   paths and URLs, and escaping it would corrupt them in the viewer);
//! * every code point >= 0x7F becomes `\uXXXX`, with astral characters split
//!   into a surrogate pair exactly like Python's encoder.

use axum::http::header;
use axum::response::{IntoResponse, Response};
use serde_json::Value;

pub(crate) fn flask_json_text(value: &Value) -> String {
    let mut out = String::new();
    write_value(&mut out, value);
    out
}

/// The full body Flask would send: compact, sorted, ASCII-escaped, newline.
pub(crate) fn flask_json_body(value: &Value) -> String {
    let mut body = flask_json_text(value);
    body.push('\n');
    body
}

/// Body + content-type, as `axum::Json` would send it but byte-identical to
/// `jsonify`. Wrapping it in a tuple with a status still works
/// (`(StatusCode::NOT_FOUND, ApiResponse(v)).into_response()`), which is how
/// the existing call sites are written.
pub struct ApiResponse(pub Value);

impl IntoResponse for ApiResponse {
    fn into_response(self) -> Response {
        (
            [(header::CONTENT_TYPE, "application/json")],
            flask_json_body(&self.0),
        )
            .into_response()
    }
}

fn write_value(out: &mut String, value: &Value) {
    match value {
        Value::Null => out.push_str("null"),
        Value::Bool(true) => out.push_str("true"),
        Value::Bool(false) => out.push_str("false"),
        Value::Number(n) => out.push_str(&n.to_string()),
        Value::String(s) => write_string(out, s),
        Value::Array(items) => {
            out.push('[');
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                write_value(out, item);
            }
            out.push(']');
        }
        Value::Object(map) => {
            // serde_json's Map iterates in key order already, but do not rely
            // on the feature combination: sort explicitly, like Flask does.
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort();
            out.push('{');
            for (i, key) in keys.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                write_string(out, key);
                out.push(':');
                write_value(out, &map[*key]);
            }
            out.push('}');
        }
    }
}

/// JSON string with Python's `ensure_ascii=True` escaping. Also used by the
/// updater's snapshot `manifest.json` (app.py:8206 json.dumps(indent=1)), which
/// is a file, not a response — same escaper, one place.
pub(crate) fn write_string(out: &mut String, s: &str) {
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\u{08}' => out.push_str("\\b"),
            '\u{0c}' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c if (c as u32) < 0x7f => out.push(c),
            c => write_non_ascii(out, c),
        }
    }
    out.push('"');
}

fn write_non_ascii(out: &mut String, c: char) {
    let cp = c as u32;
    if cp <= 0xFFFF {
        out.push_str(&format!("\\u{cp:04x}"));
    } else {
        // Python encodes astral characters as a surrogate pair.
        let v = cp - 0x1_0000;
        let hi = 0xD800 + (v >> 10);
        let lo = 0xDC00 + (v & 0x3FF);
        out.push_str(&format!("\\u{hi:04x}\\u{lo:04x}"));
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// Expected strings come from `json.dumps(..., sort_keys=True,
    /// separators=(",", ":"))` under this repo's Python, not from hand.
    #[test]
    fn matches_python_json_dumps_shape() {
        let v = json!({
            "logs": "café 中 — ok\npath/a/b https://x.y/z 50%",
            "success": true,
            "n": 3,
            "neg": -2,
            "flt": 12.5,
            "nested": {"b": [1, 2], "a": null},
            "ctrl": "a\tb\u{0001}c\u{007f}d",
            "emoji": "🙂",
            "quote": "he said \"hi\" back\\slash",
        });
        // Note \u007f (DEL) IS escaped: Python escapes everything >= 0x7f.
        let want = r#"{"ctrl":"a\tb\u0001c\u007fd","emoji":"\ud83d\ude42","flt":12.5,"logs":"caf\u00e9 \u4e2d \u2014 ok\npath/a/b https://x.y/z 50%","n":3,"neg":-2,"nested":{"a":null,"b":[1,2]},"quote":"he said \"hi\" back\\slash","success":true}"#;
        assert_eq!(flask_json_text(&v), want);
        assert!(flask_json_body(&v).ends_with('\n'));
        assert_eq!(flask_json_body(&v).len(), want.len() + 1);
    }

    #[test]
    fn keys_sort_the_way_flask_sorts_them() {
        // A parsed file keeps file order; Flask sorts anyway.
        let v: Value = serde_json::from_str(r#"{"z":1,"a":2,"B":3,"_":4,"key 1":5}"#).unwrap();
        assert_eq!(
            flask_json_text(&v),
            r#"{"B":3,"_":4,"a":2,"key 1":5,"z":1}"#
        );
    }
}
