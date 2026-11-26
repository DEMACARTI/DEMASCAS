//! Helpers that reproduce C/C++ standard-library behaviour exactly:
//! iostream float formatting, C-locale character classes, and
//! nlohmann::json's `value()` / `contains()` semantics.

use serde_json::Value;

/// Format a number the way `std::cout << x` does by default (`%g`, 6 digits).
pub fn g(x: f64) -> String {
    let mut buf = [0u8; 64];
    // SAFETY: buffer is large enough for any %g rendering of a double.
    let n = unsafe {
        libc::snprintf(buf.as_mut_ptr() as *mut libc::c_char, buf.len(), c"%g".as_ptr(), x)
    };
    String::from_utf8_lossy(&buf[..n.max(0) as usize]).into_owned()
}

/// `std::transform(..., ::tolower)` in the C locale: ASCII only.
pub fn lower(s: &str) -> String {
    s.to_ascii_lowercase()
}

/// `find_first_not_of(" \t\n\r")` / `find_last_not_of` trim.
pub fn trim(s: &str) -> &str {
    s.trim_matches(|c| c == ' ' || c == '\t' || c == '\n' || c == '\r')
}

/// C `isspace` in the C locale.
pub fn is_c_space(b: u8) -> bool {
    matches!(b, b' ' | b'\t' | b'\n' | 0x0B | 0x0C | b'\r')
}

/// `std::istringstream >> word` tokenisation (C-locale whitespace).
pub fn split_ws(s: &str) -> Vec<&str> {
    s.split(|c: char| c.is_ascii() && is_c_space(c as u8))
        .filter(|w| !w.is_empty())
        .collect()
}

pub fn starts_with(s: &str, prefix: &str) -> bool {
    s.as_bytes().starts_with(prefix.as_bytes())
}

/// Byte-safe `substr(0, n)` for log output (never splits a UTF-8 char).
pub fn prefix(s: &str, n: usize) -> &str {
    if s.len() <= n {
        return s;
    }
    let mut end = n;
    while !s.is_char_boundary(end) {
        end -= 1;
    }
    &s[..end]
}

// ── nlohmann::json semantics ───────────────────────────────────────────

/// Error raised where nlohmann would throw a type_error.
#[derive(Debug)]
pub struct JsonTypeError;

/// `j.contains(key)` — false for non-objects.
pub fn contains(j: &Value, key: &str) -> bool {
    j.as_object().is_some_and(|o| o.contains_key(key))
}

/// `j.value(key, std::string(def))`
pub fn v_str(j: &Value, key: &str, def: &str) -> Result<String, JsonTypeError> {
    let obj = j.as_object().ok_or(JsonTypeError)?;
    match obj.get(key) {
        None => Ok(def.to_string()),
        Some(Value::String(s)) => Ok(s.clone()),
        Some(_) => Err(JsonTypeError),
    }
}

/// `j.value(key, bool)`
pub fn v_bool(j: &Value, key: &str, def: bool) -> Result<bool, JsonTypeError> {
    let obj = j.as_object().ok_or(JsonTypeError)?;
    match obj.get(key) {
        None => Ok(def),
        Some(Value::Bool(b)) => Ok(*b),
        Some(_) => Err(JsonTypeError),
    }
}

/// `j.value(key, int)` — numbers are truncated, booleans convert (as nlohmann does).
pub fn v_int(j: &Value, key: &str, def: i64) -> Result<i64, JsonTypeError> {
    let obj = j.as_object().ok_or(JsonTypeError)?;
    match obj.get(key) {
        None => Ok(def),
        Some(Value::Number(n)) => Ok(n
            .as_i64()
            .or_else(|| n.as_u64().map(|u| u as i64))
            .unwrap_or_else(|| n.as_f64().unwrap_or(0.0) as i64)),
        Some(Value::Bool(b)) => Ok(*b as i64),
        Some(_) => Err(JsonTypeError),
    }
}

/// `j.value(key, json_default)` — returns the member whatever its type.
pub fn v_json(j: &Value, key: &str, def: Value) -> Result<Value, JsonTypeError> {
    let obj = j.as_object().ok_or(JsonTypeError)?;
    Ok(obj.get(key).cloned().unwrap_or(def))
}

/// `json == json` with nlohmann's numeric comparison (1 == 1.0).
pub fn json_eq(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::Number(x), Value::Number(y)) => {
            if x.is_f64() || y.is_f64() {
                x.as_f64() == y.as_f64()
            } else {
                x == y
            }
        }
        (Value::Array(x), Value::Array(y)) => {
            x.len() == y.len() && x.iter().zip(y).all(|(p, q)| json_eq(p, q))
        }
        (Value::Object(x), Value::Object(y)) => {
            x.len() == y.len()
                && x.iter().all(|(k, v)| y.get(k).is_some_and(|w| json_eq(v, w)))
        }
        _ => a == b,
    }
}

/// `json.dump()` — compact, keys sorted (serde_json's default map is a BTreeMap).
pub fn dump(j: &Value) -> String {
    serde_json::to_string(j).unwrap_or_default()
}

/// `j.empty()` — null, empty array or empty object.
pub fn json_empty(j: &Value) -> bool {
    match j {
        Value::Null => true,
        Value::Array(a) => a.is_empty(),
        Value::Object(o) => o.is_empty(),
        _ => false,
    }
}

/// `j.size()`
pub fn json_size(j: &Value) -> usize {
    match j {
        Value::Null => 0,
        Value::Array(a) => a.len(),
        Value::Object(o) => o.len(),
        _ => 1,
    }
}
