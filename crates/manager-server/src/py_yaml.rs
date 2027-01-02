//! PyYAML `safe_dump(cfg, sort_keys=False)` byte-compatible emitter.
//!
//! Why this exists at all: the LiteLLM route sync decides whether to bounce a
//! live gateway from `sha256(text)` of the generated `config.yaml`
//! (`_litellm_sync_routes`, app.py:9465). A table that means the same thing but
//! *bytes* differently is read as a change, so the gateway restarts on every
//! tick; a table that bytes the same as the old one is skipped. There is no
//! "close enough" here, which is why this is a hand-written emitter instead of
//! serde_yaml's writer.
//!
//! Matched against real PyYAML output (`cache/scratch/yaml_oracle.json`, the
//! cases below plus the parity harness): block style, keys in insertion order,
//! sequence dashes at their parent mapping's own indent, trailing newline.
//! Scalars are plain unless the implicit resolvers would read them as something
//! else or the character set forbids it; non-ASCII becomes double-quoted with
//! `\uXXXX` because `allow_unicode` defaults to False; and a scalar longer than
//! `best_width` (80) folds AT SPACES ONLY, continuation indented two columns
//! past the block it belongs to — which is why a 138-character `openai/<id>`
//! with no spaces stays on one line.

use std::collections::HashMap;
use std::fmt::Write as _;
use std::rc::Rc;

/// The tree the generator builds. Insertion order is the contract, so a map is
/// a Vec of pairs and never a HashMap.
#[derive(Debug, Clone)]
pub enum Y {
    Map(Vec<(String, Y)>),
    /// Shared by reference count, exactly like a Python list: the same `Rc` under
    /// two keys is PyYAML's signal to write `&id001` once and `*id001` after. The
    /// LiteLLM `fallbacks` table does this on purpose, so cloning the list here
    /// would change the file's bytes and bounce a live gateway.
    Seq(Rc<Vec<Y>>),
    Str(String),
    Bool(bool),
    Int(i64),
}

impl Y {
    pub fn map<const N: usize>(entries: [(&str, Y); N]) -> Y {
        Y::Map(entries.into_iter().map(|(k, v)| (k.to_string(), v)).collect())
    }
    pub fn s(v: impl Into<String>) -> Y {
        Y::Str(v.into())
    }
    pub fn names(v: &[String]) -> Y {
        Y::Seq(Rc::new(v.iter().map(|n| Y::Str(n.clone())).collect()))
    }
    pub fn seq(items: Vec<Y>) -> Y {
        Y::Seq(Rc::new(items))
    }
    /// One shared list, referenced from several keys (PyYAML anchors it).
    pub fn shared(items: Rc<Vec<Y>>) -> Y {
        Y::Seq(items)
    }
}

const BEST_WIDTH: usize = 80;
const BEST_INDENT: usize = 2;

/// YAML 1.1 implicit resolvers PyYAML's SafeDumper applies to plain scalars.
/// Quoting the wrong set changes bytes, so these are the resolver words, not a
/// guess at what looks like a number.
const BOOL_WORDS: &[&str] = &[
    "y", "Y", "yes", "Yes", "YES", "n", "N", "no", "No", "NO", "true", "True", "TRUE", "false",
    "False", "FALSE", "on", "On", "ON", "off", "Off", "OFF",
];
const NULL_WORDS: &[&str] = &["", "~", "null", "Null", "NULL"];

fn looks_int(s: &str) -> bool {
    let t = s.strip_prefix('+').or_else(|| s.strip_prefix('-')).unwrap_or(s);
    if t.is_empty() {
        return false;
    }
    if t.starts_with("0x") || t.starts_with("0X") {
        return t[2..].bytes().all(|b| b.is_ascii_hexdigit());
    }
    t.bytes().all(|b| b.is_ascii_digit())
}

fn looks_float(s: &str) -> bool {
    let t = s.strip_prefix('+').or_else(|| s.strip_prefix('-')).unwrap_or(s);
    if matches!(t, ".inf" | ".Inf" | ".INF" | "-.inf" | ".nan" | ".NaN" | ".NAN") {
        return true;
    }
    let (mant, exp) = match t.find(['e', 'E']) {
        Some(i) => (&t[..i], Some(&t[i + 1..])),
        None => (t, None),
    };
    if let Some(e) = exp {
        let e = e.strip_prefix('+').or_else(|| e.strip_prefix('-')).unwrap_or(e);
        if e.is_empty() || !e.bytes().all(|b| b.is_ascii_digit()) {
            return false;
        }
    }
    let (ip, fp) = match mant.find('.') {
        Some(i) => (&mant[..i], Some(&mant[i + 1..])),
        None => (mant, None),
    };
    let left_ok = ip.bytes().all(|b| b.is_ascii_digit());
    let right_ok = fp.map_or(true, |f| !f.is_empty() && f.bytes().all(|b| b.is_ascii_digit()));
    let has_digit = !ip.is_empty() || fp.is_some_and(|f| !f.is_empty());
    left_ok && right_ok && has_digit
}

#[derive(PartialEq, Eq)]
enum Style {
    Plain,
    Single,
    Double,
}

/// `analyze_scalar` (block context): can this be plain, else is single-quoted
/// enough, else double-quoted.
fn style_for(s: &str) -> Style {
    if s.is_empty() || NULL_WORDS.contains(&s) || BOOL_WORDS.contains(&s) {
        return Style::Single;
    }
    if s.chars().any(|c| c > '\u{7f}') || s.chars().any(|c| (c as u32) < 0x20) {
        return Style::Double;
    }
    if looks_int(s) || looks_float(s) {
        return Style::Single;
    }
    // Indicator characters and the two adjacency rules that make a plain scalar
    // ambiguous inside a block mapping.
    let first = s.as_bytes()[0];
    if matches!(first, b'-' | b'?' | b':' | b',' | b'[' | b']' | b'{' | b'}' | b'#' | b'&' | b'*'
        | b'!' | b'|' | b'>' | b'\'' | b'"' | b'%' | b'@' | b'`')
    {
        // `-`, `?` and `:` are only indicators when followed by a space (or at
        // the end of the scalar); `-foo` and `http://x` stay plain.
        let space_after = s.len() == 1 || s.as_bytes()[1] == b' ';
        if !space_after && matches!(first, b'-' | b'?' | b':') {
            // fall through to the remaining checks
        } else {
            return Style::Single;
        }
    }
    if s.starts_with(' ') || s.ends_with(' ') {
        return Style::Single;
    }
    if s.contains(": ") || s.ends_with(':') || s.contains(" #") {
        return Style::Single;
    }
    if s.contains('\t') {
        return Style::Single;
    }
    Style::Plain
}

struct Emitter {
    out: String,
    col: usize,
    /// How many times each shared list is reachable in the tree, and the anchor
    /// it got the first time it was written.
    seen_count: HashMap<usize, usize>,
    anchor_of: HashMap<usize, String>,
    next_anchor: usize,
}

/// PyYAML only anchors a node that is actually referenced more than once.
fn count_shares(node: &Y, counts: &mut HashMap<usize, usize>) {
    match node {
        Y::Map(entries) => {
            for (_, v) in entries {
                count_shares(v, counts);
            }
        }
        Y::Seq(rc) => {
            let ptr = Rc::as_ptr(rc) as usize;
            *counts.entry(ptr).or_insert(0) += 1;
            for item in rc.iter() {
                count_shares(item, counts);
            }
        }
        _ => {}
    }
}

impl Emitter {
    fn break_to(&mut self, indent: usize) {
        self.out.push('\n');
        for _ in 0..indent {
            self.out.push(' ');
        }
        self.col = indent;
    }

    fn emit(&mut self, node: &Y, indent: usize, first_inline: bool) {
        match node {
            Y::Str(s) => self.scalar(s, indent),
            Y::Bool(b) => {
                self.out.push_str(if *b { "true" } else { "false" });
                self.col += 5.min(if *b { 4 } else { 5 });
            }
            Y::Int(i) => {
                let _ = write!(self.out, "{i}");
                self.col += i.to_string().len();
            }
            Y::Seq(rc) => {
                let items = &**rc;
                let ptr = Rc::as_ptr(rc) as usize;
                if let Some(alias) = self.anchor_of.get(&ptr) {
                    // Already written elsewhere in this document: a reference,
                    // inline on this line, exactly as PyYAML's `*id001`. Unlike a
                    // block child, a reference needs the space after `key:`.
                    if self.out.ends_with(':') {
                        self.out.push(' ');
                        self.col += 1;
                    }
                    self.out.push_str(alias);
                    self.col += alias.len();
                    return;
                }
                let shared = !items.is_empty() && self.seen_count.get(&ptr).copied().unwrap_or(0) > 1;
                if shared {
                    let anchor = format!("&id{:03}", self.next_anchor);
                    self.anchor_of.insert(ptr, format!("*id{:03}", self.next_anchor));
                    self.next_anchor += 1;
                    if self.out.ends_with(':') {
                        self.out.push(' ');
                        self.col += 1;
                    }
                    self.out.push_str(&anchor);
                    self.col += anchor.len();
                    // The anchor stays on the key's line; the sequence's own
                    // break follows it. Breaking here too leaves a blank line
                    // with trailing spaces, which PyYAML never writes.
                    if first_inline {
                        self.break_to(indent + BEST_INDENT);
                    }
                }
                if items.is_empty() {
                    self.out.push_str("[]");
                    self.col += 2;
                    return;
                }
                for (n, item) in items.iter().enumerate() {
                    if !(n == 0 && first_inline) {
                        self.break_to(indent);
                    }
                    self.out.push_str("- ");
                    self.col += 2;
                    self.emit(item, indent + BEST_INDENT, true);
                }
            }
            Y::Map(entries) => {
                if entries.is_empty() {
                    self.out.push_str("{}");
                    self.col += 2;
                    return;
                }
                for (n, (k, v)) in entries.iter().enumerate() {
                    if !(n == 0 && first_inline) {
                        self.break_to(indent);
                    }
                    self.scalar(k, indent);
                    self.out.push(':');
                    self.col += 1;
                    // `key:` followed by a block child takes no space after the
                    // colon -- PyYAML lets the child's own line break do the
                    // work, so a trailing space before that break is a diff.
                    let block_child = match v {
                        Y::Seq(items) => !items.is_empty(),
                        Y::Map(m) => !m.is_empty(),
                        _ => false,
                    };
                    if !block_child {
                        self.out.push(' ');
                        self.col += 1;
                    }
                    // A sequence under a key sits at the KEY's indent, not +2:
                    // `model_list:` then `- model_name: ...` at column 0.
                    match v {
                        Y::Seq(items) if !items.is_empty() => self.emit(v, indent, false),
                        Y::Map(m) if !m.is_empty() => self.emit(v, indent + BEST_INDENT, false),
                        _ => self.emit(v, indent, false),
                    }
                }
            }
        }
    }

    /// A scalar value, quoted as `analyze_scalar` demands and folded the way
    /// PyYAML's emitter folds — at spaces, once the column passes 80, with the
    /// continuation two columns past the block indent.
    fn scalar(&mut self, s: &str, indent: usize) {
        let fold_indent = indent + BEST_INDENT;
        match style_for(s) {
            Style::Plain => {
                let mut chars = s.chars().peekable();
                let mut last_was_space = false;
                while let Some(c) = chars.next() {
                    if c == ' ' {
                        last_was_space = true;
                        self.out.push(' ');
                        self.col += 1;
                        continue;
                    }
                    if last_was_space && self.col > BEST_WIDTH {
                        // The space we already wrote becomes the line break; a
                        // second one would have to survive as a literal.
                        self.out.pop();
                        self.break_to(fold_indent);
                    }
                    last_was_space = false;
                    self.out.push(c);
                    self.col += 1;
                }
            }
            Style::Single => {
                self.out.push('\'');
                self.col += 1;
                let mut chars = s.chars().peekable();
                let mut last_was_space = false;
                while let Some(c) = chars.next() {
                    if c == ' ' {
                        last_was_space = true;
                        self.out.push(' ');
                        self.col += 1;
                        continue;
                    }
                    if last_was_space && self.col > BEST_WIDTH {
                        self.out.pop();
                        self.break_to(fold_indent);
                    }
                    last_was_space = false;
                    if c == '\'' {
                        self.out.push('\'');
                        self.col += 1;
                    }
                    self.out.push(c);
                    self.col += 1;
                }
                self.out.push('\'');
                self.col += 1;
            }
            Style::Double => {
                self.out.push('"');
                self.col += 1;
                let chars: Vec<char> = s.chars().collect();
                for (i, &c) in chars.iter().enumerate() {
                    // PyYAML may end the line just BEFORE one of these, but only
                    // once the column has already passed the width: it keeps
                    // writing past column 80 and takes the NEXT legal break, so
                    // a folded line can sit ~87 columns out. Getting this wrong
                    // by one escape changes config.yaml's bytes.
                    if i > 0 && self.col > BEST_WIDTH && break_before(c) {
                        self.out.push('\\');
                        self.break_to(fold_indent);
                        if c == ' ' {
                            // The space that carried the break is escaped so it
                            // survives the round trip.
                            self.out.push_str("\\ ");
                            self.col += 2;
                            continue;
                        }
                    }
                    let piece = match c {
                        '"' => "\\\"".to_string(),
                        '\\' => "\\\\".to_string(),
                        '\n' => "\\n".to_string(),
                        '\r' => "\\r".to_string(),
                        '\t' => "\\t".to_string(),
                        c if (c as u32) < 0x20 || c > '\u{7f}' => {
                            format!("\\u{:04X}", c as u32)
                        }
                        c => c.to_string(),
                    };
                    self.col += piece.chars().count();
                    self.out.push_str(&piece);
                }
                self.out.push('"');
                self.col += 1;
            }
        }
    }
}

/// PyYAML's length indicators: a folded double-quoted line may break just before
/// one of these. Letters, digits and CJK are NOT in the set, which is why a long
/// ASCII slug with no punctuation stays on one line no matter how wide it gets.
fn break_before(c: char) -> bool {
    let u = c as u32;
    u == 0x20
        || (0x22..=0x2F).contains(&u)
        || (0x3A..=0x40).contains(&u)
        || (0x5B..=0x5E).contains(&u)
        || u == 0x60
        || (0x7B..=0x7E).contains(&u)
}

/// `yaml.safe_dump(node, sort_keys=False)` for the tree above.
pub fn safe_dump(node: &Y) -> String {
    let mut counts = HashMap::new();
    count_shares(node, &mut counts);
    let mut e = Emitter { out: String::new(), col: 0, seen_count: counts, anchor_of: HashMap::new(), next_anchor: 1 };
    e.emit(node, 0, true);
    e.out.push('\n');
    e.out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn table(model: &str, base: &str, key: &str) -> Y {
        Y::map([
            (
                "model_list",
                Y::seq(vec![Y::map([
                    ("model_name", Y::s("svc-a")),
                    (
                        "litellm_params",
                        Y::map([
                            ("model", Y::s(model)),
                            ("api_base", Y::s(base)),
                            ("api_key", Y::s(key)),
                        ]),
                    ),
                ])]),
            ),
            ("litellm_settings", Y::map([("drop_params", Y::Bool(true))])),
        ])
    }

    fn rendered(model: &str, base: &str, key: &str) -> String {
        safe_dump(&table(model, base, key))
    }

    #[test]
    fn plain_table_matches_pyyaml_bytes() {
        assert_eq!(
            rendered("openai/qwen", "http://127.0.0.1:8000/v1", "EMPTY"),
            "model_list:\n- model_name: svc-a\n  litellm_params:\n    model: openai/qwen\n    \
             api_base: http://127.0.0.1:8000/v1\n    api_key: EMPTY\n\
             litellm_settings:\n  drop_params: true\n"
        );
    }

    #[test]
    fn non_ascii_is_double_quoted_with_escapes() {
        assert_eq!(
            rendered("openai/模型 IQ3_S", "http://127.0.0.1:8000/v1", "EMPTY"),
            "model_list:\n- model_name: svc-a\n  litellm_params:\n    \
             model: \"openai/\\u6A21\\u578B IQ3_S\"\n    \
             api_base: http://127.0.0.1:8000/v1\n    api_key: EMPTY\n\
             litellm_settings:\n  drop_params: true\n"
        );
    }

    #[test]
    fn ambiguous_scalars_are_single_quoted() {
        // `: ` inside, a value an int resolver would eat, `#` first, an empty
        // string, and the word null: all quoted, none escaped.
        assert_eq!(
            rendered("openai/a: b", "http://127.0.0.1:8000/v1", "EMPTY"),
            "model_list:\n- model_name: svc-a\n  litellm_params:\n    \
             model: 'openai/a: b'\n    api_base: http://127.0.0.1:8000/v1\n    \
             api_key: EMPTY\nlitellm_settings:\n  drop_params: true\n"
        );
        assert_eq!(
            rendered("openai/x", "http://127.0.0.1:8000/v1", "007"),
            "model_list:\n- model_name: svc-a\n  litellm_params:\n    model: openai/x\n    \
             api_base: http://127.0.0.1:8000/v1\n    api_key: '007'\n\
             litellm_settings:\n  drop_params: true\n"
        );
        assert_eq!(
            rendered("openai/x", "http://127.0.0.1:8000/v1", ""),
            "model_list:\n- model_name: svc-a\n  litellm_params:\n    model: openai/x\n    \
             api_base: http://127.0.0.1:8000/v1\n    api_key: ''\n\
             litellm_settings:\n  drop_params: true\n"
        );
        assert_eq!(
            rendered("openai/--x", "http://127.0.0.1:8000/v1", "#f"),
            "model_list:\n- model_name: svc-a\n  litellm_params:\n    model: openai/--x\n    \
             api_base: http://127.0.0.1:8000/v1\n    api_key: '#f'\n\
             litellm_settings:\n  drop_params: true\n"
        );
    }

    #[test]
    fn long_scalars_without_spaces_do_not_fold() {
        // 138 columns and still one line: PyYAML folds at break points, and
        // model ids have none.
        let long = format!("openai/{}", "x".repeat(120));
        let text = rendered(&long, "http://127.0.0.1:8000/v1", "EMPTY");
        let line = text.lines().find(|l| l.contains("model: openai/")).unwrap();
        assert_eq!(line.chars().count(), 138);
        assert_eq!(text.lines().count(), 8);
    }

    #[test]
    fn a_double_quoted_fold_escapes_both_the_break_and_the_space() {
        // PyYAML cannot leave a bare break inside `"..."` (it would fold to a
        // space of its own), so the break is `\` + a continuation line that
        // re-escapes the consumed space: `\ `.
        let long = format!("openai/模型 {}词 ", "词 ".repeat(29));
        let text = rendered(&long, "http://127.0.0.1:8000/v1", "EMPTY");
        assert!(text.contains("\\\n      \\ "), "{text}");
        assert!(text.starts_with("model_list:\n- model_name: svc-a\n  litellm_params:\n    model: \"openai/\\u6A21\\u578B "), "{text}");
    }

    #[test]
    fn long_scalars_fold_at_spaces_two_columns_deep() {
        let text = rendered(&format!("openai/{}", "word ".repeat(25)), "http://127.0.0.1:8000/v1", "EMPTY");
        let lines: Vec<&str> = text.lines().collect();
        let at = lines.iter().position(|l| l.starts_with("    model: 'openai/word")).unwrap();
        // PyYAML breaks at a space once the column passes 80 and continues two
        // columns past the block indent, inside the same quote.
        assert!(lines[at].chars().count() > BEST_WIDTH, "{:?}", lines[at]);
        assert!(lines[at + 1].starts_with("      word word"), "{text}");
        assert!(lines[at + 1].ends_with("word '"), "the value's trailing space stays inside the quote: {text}");
        assert!(text.contains("'\n    api_base:"), "{text}");
    }

    #[test]
    fn a_shared_list_is_anchored_once_and_referenced_after() {
        // app.py builds LiteLLM's `fallbacks` from ONE cloud-name list, and
        // PyYAML writes that as an anchor plus references. Cloning the list per
        // key would render the same data as different bytes -- and the sync would
        // bounce a running proxy for a change nobody made.
        use std::rc::Rc;
        let names = Rc::new(vec![Y::s("cloud-c-one"), Y::s("cloud-c-two")]);
        let y = Y::map([
            ("num_retries", Y::Int(1)),
            (
                "fallbacks",
                Y::seq(vec![
                    Y::map([("svc-big", Y::shared(names.clone()))]),
                    Y::map([("qwen-a", Y::shared(names.clone()))]),
                ]),
            ),
        ]);
        assert_eq!(
            safe_dump(&y),
            "num_retries: 1\nfallbacks:\n- svc-big: &id001\n  - cloud-c-one\n  - cloud-c-two\n\
             - qwen-a: *id001\n"
        );
    }

    #[test]
    fn nested_shapes_use_flow_style_only_when_empty() {
        let y =            Y::map([
            ("model_list", Y::seq(vec![])),
            ("fallbacks", Y::names(&["cloud-one".to_string(), "cloud-two".to_string()])),
            ("num_retries", Y::Int(1)),
            ("store", Y::Bool(false)),
        ]);
        assert_eq!(
            safe_dump(&y),
            "model_list: []\nfallbacks:\n- cloud-one\n- cloud-two\nnum_retries: 1\nstore: false\n"
        );
    }
}
