//! The Brain: LLM client with IST time, pure-JSON tool calling, ReAct loop,
//! memory injection and SSE streaming with sentence-by-sentence TTS callbacks.
//!
//! Tool calling is pure JSON — the model outputs one of:
//!   {"tool":"tool_name","args":{"key":"value"}}   ← call a tool
//!   {"done":true,"say":"spoken text here"}         ← final answer

use std::ffi::CStr;
use std::fs;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

use curl::easy::{Easy, List};
use serde_json::{json, Value};

use crate::config as cfg;
use crate::prompts;
use crate::tool_bridge::{http_get, http_post, http_post_timeout, ToolBridge};
use crate::util::{
    contains, dump, g, json_empty, json_eq, json_size, lower, prefix, v_bool,
    v_json, v_str, JsonTypeError,
};

/// Callback invoked with each complete sentence.
pub type SentenceCallback<'a> = &'a dyn Fn(&str);

// Platform name and default browser, used in system prompts.
pub const OS_NAME: &str = "Linux (Ubuntu, GNOME desktop)";

// ── IST time helpers (UTC+5:30), via libc exactly like the C++ ─────────

fn ist_strftime(fmt: &CStr) -> String {
    unsafe {
        let now = libc::time(std::ptr::null_mut());
        let mut utc: libc::tm = std::mem::zeroed();
        libc::gmtime_r(&now, &mut utc);
        utc.tm_hour += 5;
        utc.tm_min += 30;
        libc::mktime(&mut utc);
        let mut buf = [0u8; 64];
        let n = libc::strftime(buf.as_mut_ptr() as *mut libc::c_char, buf.len(), fmt.as_ptr(), &utc);
        String::from_utf8_lossy(&buf[..n]).into_owned()
    }
}

pub fn ist_time_str() -> String {
    ist_strftime(c"%I:%M %p")
}

pub fn ist_date_str() -> String {
    ist_strftime(c"%A, %d %B %Y")
}

/// Parsed action from the LLM's raw JSON output.
#[derive(Default)]
pub struct LlmAction {
    pub is_done: bool,
    pub tool: String,
    pub args: Value,
    pub say: String,
}

/// Parsed deep intent from the LLM's structured output.
#[derive(Default)]
pub struct DeepIntentAction {
    pub intent: String,
    pub task_type: String,
    pub plan: Vec<String>,
    pub needs_confirm: bool,
    pub is_done: bool,
    pub say: String,
    pub first_tool: String,
    pub first_args: Value,
}

/// How the last tool-calling (ReAct) loop ended.
#[derive(Clone, Debug, Default)]
pub enum ReactOutcome {
    #[default]
    Done,
    /// Tool errors piled up, or the model said it doesn't know how.
    GaveUp,
    /// A tool asked for the user's yes/no (`status: pending_confirmation`).
    NeedsConfirm(Value),
    /// learn_how_to returned steps — the how-to executor takes over.
    LearnedHowto(Value),
    /// Hit the step limit without an answer — too big for one loop; the planner takes over.
    OutOfSteps,
}

#[derive(Default)]
pub struct LlmClient {
    history: Vec<Value>,
    last_tools: Vec<String>,
    last_path: String,
    last_tool_result: String, // raw result of the most recent tool call
    error_count: i32,
    outcome: ReactOutcome,
    defer_give_up: bool, // caller will look things up instead of saying "I couldn't"
    in_howto: bool,      // executing learned steps — don't nest another lookup
    react_sys: Value,    // system prompt of the current ReAct conversation (kept for resume)
    deep_plan: Vec<String>,      // a multi-step deep-intent plan, handed to the planner
    step_log: Vec<String>,       // tool calls + results of the current plan step (its evidence)
    task: String,                // what the user asked — closing keys need it to say close/quit
    failed_calls: Vec<(String, String)>, // (call key, its error) — an exact repeat isn't run or asked again
    pending_call: Option<(String, Value)>, // the call waiting for the user's yes (its result comes via resume)
}

/// What makes two tool calls "the same": for terminal commands the command itself (the model proposes it with
/// run_command, the daemon runs it as run_command_confirmed), otherwise the tool and its arguments.
fn call_key(tool: &str, args: &Value) -> String {
    match args.get("command").and_then(Value::as_str) {
        Some(c) if tool.starts_with("run_command") => format!("cmd:{}", c.trim()),
        _ => format!("{tool}:{}", dump(args)),
    }
}

/// The first line of a failed tool result that says what went wrong.
fn error_line(result: &str) -> String {
    let lines: Vec<&str> = result.lines().map(str::trim).filter(|l| !l.is_empty()).collect();
    let pick = lines.iter().find(|l| l.to_lowercase().contains("error")).or(lines.get(1)).or(lines.first());
    prefix(pick.copied().unwrap_or(""), 200).to_string()
}

/// "remember that …", "keep in mind …", "note that …", "don't forget …"
fn asks_to_remember(task: &str) -> bool {
    let t = lower(task).replace('’', "'");
    ["remember", "keep in mind", "note that", "note down", "make a note", "don't forget", "dont forget"]
        .iter()
        .any(|p| t.contains(p))
        && !t.contains("do you remember")
        && !t.contains("what do you remember")
}

/// The model's way of saying it doesn't know how (triggers a web lookup).
fn sounds_unsure(text: &str) -> bool {
    const UNSURE: &[&str] = &[
        "don't know how", "do not know how", "not sure how", "unable to", "not able to",
        "i can't do", "i cannot do", "i can't help with", "don't have a tool", "do not have a tool",
        "no tool", "isn't possible with", "is not possible with",
    ];
    let t = lower(text);
    UNSURE.iter().any(|u| t.contains(u))
}

// ── Sentence boundary detection ───────────────────────────────────────

pub fn split_sentence(buf: &str) -> (String, String) {
    const MIN_SENTENCE: usize = 10;
    const MIN_CLAUSE: usize = 30;
    let b = buf.as_bytes();
    let n = b.len();
    let mut last_sentence_end: Option<usize> = None;
    let mut last_clause_end: Option<usize> = None;

    for i in 0..n {
        let c = b[i];
        if c == b'\n' {
            let pos = i + 1;
            if pos >= MIN_SENTENCE {
                last_sentence_end = Some(pos);
            }
        } else if c == b'.' || c == b'!' || c == b'?' {
            let mut pos = i + 1;
            if pos >= n || b[pos] == b' ' || b[pos] == b'\n' {
                if pos < n {
                    pos += 1;
                }
                if pos >= MIN_SENTENCE {
                    last_sentence_end = Some(pos);
                }
            }
        } else if c == b',' || c == b';' || c == b':' {
            let mut pos = i + 1;
            if pos < n && b[pos] == b' ' {
                pos += 1;
                if pos >= MIN_CLAUSE {
                    last_clause_end = Some(pos);
                }
            }
        }
    }

    let Some(split_at) = last_sentence_end.or(last_clause_end) else {
        return (String::new(), buf.to_string());
    };
    let sentence = buf[..split_at].trim_end_matches([' ', '\n']).to_string();
    (sentence, buf[split_at..].to_string())
}

/// Detect tool error markers in a tool result string.
pub fn is_tool_error(result: &str) -> bool {
    const ERROR_PREFIXES: [&str; 7] =
        ["[-]", "Failed:", "Error:", "Timeout:", "Could not", "not found", "not responding"];
    ERROR_PREFIXES.iter().any(|p| result.contains(p))
}

/// Shortcuts that close a tab, window or app: ctrl/cmd+w, ctrl/cmd+q, alt+f4…
pub fn is_closing_shortcut(keys: &str) -> bool {
    let k = lower(keys).replace(' ', "");
    let k = ["command", "cmd", "meta", "super"].iter().fold(k, |k, m| k.replace(m, "ctrl"));
    let mut parts: Vec<&str> = k.split('+').collect();
    parts.sort_unstable();
    matches!(
        parts.join("+").as_str(),
        "ctrl+w" | "ctrl+q" | "ctrl+shift+w" | "ctrl+q+shift" | "alt+f4" | "ctrl+f4"
    )
}

/// "close this tab", "quit Spotify", "exit the app" — the user wants something closed.
pub fn asks_to_close(task: &str) -> bool {
    let t = lower(task);
    t.split(|c: char| !c.is_alphanumeric()).any(|w| matches!(w, "close" | "quit" | "exit" | "kill"))
}

/// The "say" text of a reply cut off mid-JSON by the token limit:
/// `{"done":true,"say":"Here are the files: a.deb, b.pdf, c` → `Here are the files: a.deb, b.pdf, c`.
pub fn salvage_say(raw: &str) -> Option<String> {
    let at = raw.find("\"say\"")?;
    let rest = raw[at + 5..].trim_start().strip_prefix(':')?.trim_start().strip_prefix('"')?;
    let mut out = String::new();
    let mut chars = rest.chars();
    while let Some(c) = chars.next() {
        match c {
            '"' => break,
            '\\' => match chars.next() {
                Some('n') => out.push(' '),
                Some(other) => out.push(other),
                None => break,
            },
            _ => out.push(c),
        }
    }
    let out = out.trim().trim_end_matches(',').trim().to_string();
    (!out.is_empty()).then_some(out)
}

/// A tool result as fed back to the model: capped so a few steps can't overflow the context.
fn cap_result(result: &str) -> String {
    if result.len() <= cfg::TOOL_RESULT_MAX {
        return result.to_string();
    }
    format!("{}\n… (cut — {} more characters)", prefix(result, cfg::TOOL_RESULT_MAX), result.len() - cfg::TOOL_RESULT_MAX)
}

/// A failed tool result as one short spoken sentence:
/// "[-] Could not open 'Brave': unknown error" → "That didn't work: could not open 'Brave'."
pub fn spoken_failure(result: &str) -> String {
    let msg = result.trim().trim_start_matches("[-]").trim();
    let msg = msg.split(['\n', '{']).next().unwrap_or("").trim();
    let msg = msg.trim_end_matches(": unknown error").trim_end_matches(['.', ':', ' ']);
    if msg.is_empty() {
        return "That didn't work.".into();
    }
    let mut chars = msg.chars();
    let first = chars.next().unwrap().to_lowercase().collect::<String>();
    let mut short: String = first + chars.as_str();
    if short.len() > 140 {
        let cut = short.char_indices().take_while(|(i, _)| *i < 140).last().map_or(0, |(i, _)| i);
        short.truncate(cut);
    }
    format!("That didn't work: {short}.")
}

/// Extract top-level JSON object slices from free-form model text.
pub fn extract_json_objects(text: &str) -> Vec<String> {
    let b = text.as_bytes();
    let mut out = Vec::new();
    let mut depth = 0i32;
    let mut start: Option<usize> = None;
    let mut in_string = false;
    let mut escaping = false;

    for (i, &c) in b.iter().enumerate() {
        if in_string {
            if escaping {
                escaping = false;
                continue;
            }
            if c == b'\\' {
                escaping = true;
                continue;
            }
            if c == b'"' {
                in_string = false;
            }
            continue;
        }
        if c == b'"' {
            in_string = true;
            continue;
        }
        if c == b'{' {
            if depth == 0 {
                start = Some(i);
            }
            depth += 1;
            continue;
        }
        if c == b'}' && depth > 0 {
            depth -= 1;
            if depth == 0 {
                if let Some(s) = start.take() {
                    out.push(text[s..=i].to_string());
                }
            }
        }
    }
    out
}

/// Format tool schemas as a compact text list for the system prompt.
pub fn format_tools_as_text(schemas: &Value) -> String {
    let mut out = String::new();
    let items: Vec<&Value> = match schemas {
        Value::Array(a) => a.iter().collect(),
        Value::Object(o) => o.values().collect(),
        _ => vec![],
    };
    for s in items {
        let Ok(func) = v_json(s, "function", s.clone()) else { continue };
        let (Ok(name), Ok(desc)) = (v_str(&func, "name", "?"), v_str(&func, "description", "")) else {
            continue;
        };
        // parameters with their type, * = required, and what each one is (the model used to see only the names:
        // it guessed formats and left out required ones)
        let required: Vec<&str> = func
            .get("parameters")
            .and_then(|p| p.get("required"))
            .and_then(Value::as_array)
            .map(|a| a.iter().filter_map(Value::as_str).collect())
            .unwrap_or_default();
        let mut params: Vec<String> = Vec::new();
        let mut notes: Vec<String> = Vec::new();
        if let Some(props) = func
            .get("parameters")
            .and_then(|p| p.get("properties"))
            .and_then(|p| p.as_object())
        {
            for (p, spec) in props {
                let ty = match spec.get("type").and_then(Value::as_str).unwrap_or("") {
                    "string" => "str",
                    "integer" => "int",
                    "number" => "num",
                    "boolean" => "bool",
                    "array" => "list",
                    "object" => "obj",
                    _ => "",
                };
                let star = if required.contains(&p.as_str()) { "*" } else { "" };
                params.push(if ty.is_empty() { format!("{p}{star}") } else { format!("{p}{star}: {ty}") });
                if let Some(d) = spec.get("description").and_then(Value::as_str).filter(|d| !d.is_empty()) {
                    let enumv = spec.get("enum").and_then(Value::as_array).map(|e| {
                        format!(" [{}]", e.iter().filter_map(Value::as_str).collect::<Vec<_>>().join("|"))
                    }).unwrap_or_default();
                    notes.push(format!("{p}: {}{enumv}", prefix(d, 90)));
                }
            }
        }
        out.push_str(&format!("- {name}({})", params.join(", ")));
        if !desc.is_empty() {
            out.push_str(&format!(" — {desc}"));
        }
        if !notes.is_empty() {
            out.push_str(&format!("\n    {}", notes.join("; ")));
        }
        out.push('\n');
    }
    out
}

// ── HTTP: model endpoint selection ────────────────────────────────────

fn effective_model() -> String {
    match std::env::var("DEMASCAS_LLM_MODEL") {
        Ok(s) if !s.is_empty() => s,
        _ => cfg::LLM_TEXT_MODEL.to_string(),
    }
}

fn effective_text_url() -> String {
    match std::env::var("DEMASCAS_LLM_ENDPOINT") {
        Ok(mut s) if !s.is_empty() => {
            if !s.contains("/v1/chat/completions") {
                if s.ends_with('/') {
                    s.pop();
                }
                s.push_str("/v1/chat/completions");
            }
            s
        }
        _ => cfg::LLM_TEXT_URL.to_string(),
    }
}

/// Ollama gets its native API (`/api/chat`): it takes `num_ctx` and `keep_alive`,
/// which the OpenAI-compatible endpoint ignores — so every call shares one loaded model.
fn ollama_chat_url() -> Option<String> {
    let url = effective_text_url();
    (url.contains(":11434") && url.contains("/v1/chat/completions"))
        .then(|| url.replace("/v1/chat/completions", "/api/chat"))
}

/// Request body for Ollama's `/api/chat`.
fn ollama_body(messages: &Value, stream: bool, max_tokens: i32, temperature: f32, json_format: bool) -> Value {
    let mut body = json!({
        "model": effective_model(),
        "messages": messages,
        "stream": stream,
        "keep_alive": cfg::LLM_KEEP_ALIVE,
        // Qwen3/3.5 reason step by step by default — seconds of hidden tokens per reply
        "think": false,
        "options": {
            "num_ctx": cfg::LLM_CTX,
            "num_predict": max_tokens,
            "temperature": temperature as f64,
            "stop": ["<|endoftext|>", "<|im_end|>"],
        },
    });
    if json_format {
        body["format"] = json!("json");
    }
    body
}

/// nlohmann type names, for reproducing its exception messages.
fn type_name(v: &Value) -> &'static str {
    match v {
        Value::Null => "null",
        Value::Bool(_) => "boolean",
        Value::Number(_) => "number",
        Value::String(_) => "string",
        Value::Array(_) => "array",
        Value::Object(_) => "object",
    }
}

/// `j["choices"][0]["message"]["content"].get<std::string>()` on a non-const
/// json, with nlohmann's error messages.
fn choices_content(j: &Value) -> Result<String, String> {
    let key = |v: &Value, k: &str| -> Result<Value, String> {
        match v {
            Value::Object(o) => Ok(o.get(k).cloned().unwrap_or(Value::Null)),
            Value::Null => Ok(Value::Null),
            other => Err(format!(
                "[json.exception.type_error.305] cannot use operator[] with a string argument with {}",
                type_name(other)
            )),
        }
    };
    let c = key(j, "choices")?;
    let first = match &c {
        Value::Array(a) => a.first().cloned().unwrap_or(Value::Null),
        Value::Null => Value::Null,
        other => {
            return Err(format!(
                "[json.exception.type_error.305] cannot use operator[] with a numeric argument with {}",
                type_name(other)
            ))
        }
    };
    let m = key(&first, "message")?;
    match key(&m, "content")? {
        Value::String(s) => Ok(s),
        other => Err(format!(
            "[json.exception.type_error.302] type must be string, but is {}",
            type_name(&other)
        )),
    }
}

impl LlmClient {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn last_tools_used(&self) -> &[String] {
        &self.last_tools
    }

    /// How the last chat_with_tools_streaming call ended.
    pub fn outcome(&self) -> &ReactOutcome {
        &self.outcome
    }

    /// When set, a give-up isn't spoken — the caller looks the task up online instead.
    /// What the current tool-loop conversation is about.
    pub fn task(&self) -> &str {
        &self.task
    }

    pub fn set_defer_give_up(&mut self, on: bool) {
        self.defer_give_up = on;
    }

    // ── Prompts ───────────────────────────────────────────────────────

    pub fn build_tool_prompt(&self, tool_schemas: &Value, learned_context: &str) -> Value {
        let tools_text = format_tools_as_text(tool_schemas);
        let profile_block =
            if learned_context.is_empty() { String::new() } else { format!("\n[CONTEXT] {learned_context}") };
        json!({"role": "system", "content": prompts::tool_prompt(&tools_text, &profile_block)})
    }

    pub fn build_simple_prompt(&self) -> Value {
        json!({"role": "system", "content": prompts::simple_prompt()})
    }

    // ── Streaming / blocking calls ────────────────────────────────────

    /// POST /v1/chat/completions with stream=true; on_sentence per sentence.
    fn call_llm_streaming(
        &self,
        messages: &Value,
        on_sentence: SentenceCallback,
        cancel: &AtomicBool,
        max_tokens: i32,
        temperature: f32,
    ) -> String {
        let t0 = Instant::now();
        let native_url = ollama_chat_url();
        let body = match &native_url {
            Some(_) => ollama_body(messages, true, max_tokens, temperature, false),
            None => json!({
                "model": effective_model(),
                "messages": messages,
                "stream": true,
                "max_tokens": max_tokens,
                "temperature": temperature as f64,
                "stop": ["<|endoftext|>", "<|im_end|>"],
            }),
        };

        let mut buffer = String::new(); // token accumulator for sentence detection
        let mut full_text = String::new(); // all generated text
        let mut line_buffer: Vec<u8> = Vec::new(); // for parsing SSE lines

        let mut easy = Easy::new();
        let res = (|| -> Result<(), curl::Error> {
            let mut hdrs = List::new();
            hdrs.append("Content-Type: application/json")?;
            hdrs.append("Accept: text/event-stream")?;
            easy.url(native_url.as_deref().unwrap_or(&effective_text_url()))?;
            easy.http_headers(hdrs)?;
            easy.post_fields_copy(dump(&body).as_bytes())?;
            easy.timeout(Duration::from_secs(60))?;
            easy.signal(false)?;
            let mut transfer = easy.transfer();
            transfer.write_function(|data| {
                if cancel.load(Ordering::SeqCst) {
                    return Ok(0); // abort transfer
                }
                line_buffer.extend_from_slice(data);
                while let Some(pos) = line_buffer.iter().position(|&b| b == b'\n') {
                    let mut line: Vec<u8> = line_buffer.drain(..=pos).collect();
                    line.pop(); // '\n'
                    if line.last() == Some(&b'\r') {
                        line.pop();
                    }
                    let token = if native_url.is_some() {
                        // Ollama: one JSON object per line, {"message":{"content":"…"},"done":false}
                        let Ok(j) = serde_json::from_slice::<Value>(&line) else { continue };
                        j.pointer("/message/content").and_then(Value::as_str).unwrap_or_default().to_string()
                    } else {
                        // OpenAI-compatible SSE: data: {"choices":[{"delta":{"content":"…"}}]}
                        if line.is_empty() || !line.starts_with(b"data: ") {
                            continue;
                        }
                        let payload = &line[6..];
                        if payload == b"[DONE]" {
                            continue;
                        }
                        let Ok(j) = serde_json::from_slice::<Value>(payload) else { continue };
                        let Some(first) = j.get("choices").and_then(|c| c.as_array()).and_then(|a| a.first())
                        else {
                            continue;
                        };
                        let delta = match v_json(first, "delta", json!({})) {
                            Ok(d) => d,
                            Err(_) => continue,
                        };
                        match v_str(&delta, "content", "") {
                            Ok(t) => t,
                            Err(_) => continue,
                        }
                    };
                    if token.is_empty() {
                        continue;
                    }
                    buffer.push_str(&token);
                    full_text.push_str(&token);
                    let (sentence, remainder) = split_sentence(&buffer);
                    if !sentence.is_empty() {
                        on_sentence(&sentence);
                        buffer = remainder;
                    }
                }
                Ok(data.len())
            })?;
            transfer.perform()
        })();
        if let Err(e) = &res {
            if !e.is_write_error() {
                eprintln!("[!] LLM curl error: {}", e.description());
            }
        }
        let http_code = easy.response_code().unwrap_or(0);
        if http_code != 200 && http_code != 0 {
            eprintln!("[!] LLM HTTP {http_code}");
        }

        // Flush remaining buffer
        if !buffer.is_empty() && !cancel.load(Ordering::SeqCst) {
            let b = buffer.trim_end_matches([' ', '\n']);
            if !b.is_empty() {
                on_sentence(b);
            }
        }

        println!("[LLM streamed in {} s]", g(t0.elapsed().as_secs_f32() as f64));
        if full_text.is_empty() {
            eprintln!("[!] LLM returned EMPTY response — check server is running.");
        }
        full_text
    }

    /// One JSON-only call for the planner. On Ollama this uses the native API with
    /// `format: "json"` (always valid JSON) and the shared `LLM_CTX` window, so a long plan
    /// is never silently cut. One retry if the reply still doesn't parse.
    pub fn call_json(&self, system: &str, user: &str, max_tokens: i32) -> Option<Value> {
        let native = ollama_chat_url();
        for attempt in 0..2 {
            let mut messages = vec![json!({"role": "system", "content": system}), json!({"role": "user", "content": user})];
            if attempt == 1 {
                messages.push(json!({"role": "user", "content": "Reply with valid JSON only, exactly in the format asked."}));
            }
            let t0 = Instant::now();
            let text = if let Some(url) = &native {
                let body = ollama_body(&Value::Array(messages), false, max_tokens, 0.0, true);
                let resp = http_post_timeout(url, &dump(&body), 180);
                serde_json::from_str::<Value>(&resp)
                    .ok()
                    .and_then(|j| j.pointer("/message/content").and_then(Value::as_str).map(String::from))
                    .unwrap_or_default()
            } else {
                self.call_llm_blocking(&Value::Array(messages), max_tokens)
            };
            println!("[PLANNER-LLM {}s] {}", g(t0.elapsed().as_secs_f32() as f64), prefix(&text, 400));
            if let Ok(v) = serde_json::from_str::<Value>(text.trim()) {
                return Some(v);
            }
            for obj in extract_json_objects(&text) {
                if let Ok(v) = serde_json::from_str::<Value>(&obj) {
                    return Some(v);
                }
            }
        }
        None
    }

    /// Plan steps run the tool loop as a sub-agent: no nested web lookups, no spoken give-ups,
    /// and every tool result is kept as the step's evidence.
    pub fn begin_plan_step(&mut self) {
        self.in_howto = true;
        self.defer_give_up = true;
        self.step_log.clear();
        self.last_tool_result.clear(); // a step is judged on its own tool calls
    }

    pub fn end_plan_step(&mut self) -> Vec<String> {
        self.in_howto = false;
        self.defer_give_up = false;
        std::mem::take(&mut self.step_log)
    }

    pub fn last_tool_result(&self) -> &str {
        &self.last_tool_result
    }

    fn call_llm_blocking(&self, messages: &Value, max_tokens: i32) -> String {
        let t0 = Instant::now();
        if let Some(url) = ollama_chat_url() {
            let body = ollama_body(messages, false, max_tokens, cfg::LLM_TEMPERATURE, false);
            let resp = http_post_timeout(&url, &dump(&body), 120);
            println!("[LLM blocked in {} s]", g(t0.elapsed().as_secs_f32() as f64));
            return serde_json::from_str::<Value>(&resp)
                .ok()
                .and_then(|j| j.pointer("/message/content").and_then(Value::as_str).map(String::from))
                .unwrap_or_default();
        }
        let body = json!({
            "model": effective_model(),
            "messages": messages,
            "stream": false,
            "max_tokens": max_tokens,
            "temperature": cfg::LLM_TEMPERATURE as f64,
            "stop": ["<|endoftext|>", "<|im_end|>"],
        });
        let resp = http_post(&effective_text_url(), &dump(&body));
        println!("[LLM blocked in {} s]", g(t0.elapsed().as_secs_f32() as f64));
        if resp.is_empty() {
            return String::new();
        }
        let result = serde_json::from_str::<Value>(&resp)
            .map_err(|e| format!("[json.exception.parse_error.101] parse error: {e}"))
            .and_then(|j| choices_content(&j));
        match result {
            Ok(s) => s,
            Err(e) => {
                eprintln!("[!] LLM parse error: {e}");
                String::new()
            }
        }
    }

    // ── Parsing ───────────────────────────────────────────────────────

    pub fn parse_llm_action(&self, raw_text: &str) -> LlmAction {
        let mut action = LlmAction::default();
        for obj in extract_json_objects(raw_text) {
            let Ok(j) = serde_json::from_str::<Value>(&obj) else { continue };
            // Mirrors the C++ try-block: fields assigned before a type error stay assigned.
            let r = (|| -> Result<bool, JsonTypeError> {
                if contains(&j, "tool") && j["tool"].is_string() {
                    action.is_done = false;
                    action.tool = j["tool"].as_str().unwrap().to_string();
                    action.args = v_json(&j, "args", json!({}))?;
                    return Ok(true);
                }
                if contains(&j, "done") && v_bool(&j, "done", false)? {
                    action.is_done = true;
                    action.say = v_str(&j, "say", "")?;
                    return Ok(true);
                }
                Ok(false)
            })();
            if let Ok(true) = r {
                return action;
            }
        }
        // No parseable action JSON found — treat as spoken text.
        action.is_done = true;
        action.say = salvage_say(raw_text).unwrap_or_else(|| raw_text.to_string());
        action
    }

    pub fn parse_deep_intent(&self, raw_text: &str) -> DeepIntentAction {
        let mut action = DeepIntentAction::default();
        for obj in extract_json_objects(raw_text) {
            let Ok(j) = serde_json::from_str::<Value>(&obj) else { continue };
            let r = (|| -> Result<bool, JsonTypeError> {
                if contains(&j, "done") && v_bool(&j, "done", false)? {
                    action.is_done = true;
                    action.say = v_str(&j, "say", "")?;
                    action.intent = v_str(&j, "intent", "")?;
                    action.task_type = v_str(&j, "task_type", "conversation")?;
                    return Ok(true);
                }
                if contains(&j, "intent") {
                    action.intent = v_str(&j, "intent", "")?;
                    action.task_type = v_str(&j, "task_type", "general")?;
                    action.needs_confirm = v_bool(&j, "needs_confirm", false)?;
                    if let Some(Value::Array(plan)) = j.get("plan") {
                        for step in plan {
                            if let Value::String(s) = step {
                                action.plan.push(s.clone());
                            }
                        }
                    }
                    if let Some(fa @ Value::Object(_)) = j.get("first_action") {
                        action.first_tool = v_str(fa, "tool", "")?;
                        action.first_args = v_json(fa, "args", json!({}))?;
                    }
                    return Ok(true);
                }
                if contains(&j, "tool") && j["tool"].is_string() {
                    action.first_tool = j["tool"].as_str().unwrap().to_string();
                    action.first_args = v_json(&j, "args", json!({}))?;
                    action.intent = "direct action".into();
                    return Ok(true);
                }
                Ok(false)
            })();
            if let Ok(true) = r {
                return action;
            }
        }
        action.is_done = true;
        action.say = raw_text.to_string();
        action
    }

    // ── History & session ─────────────────────────────────────────────

    fn trim_history(&mut self) {
        if self.history.len() > cfg::MAX_HISTORY {
            let drop_n = self.history.len() - cfg::MAX_HISTORY;
            self.history.drain(..drop_n);
        }
    }

    pub fn reset(&mut self) {
        self.history.clear();
    }

    pub fn save_session(&self) {
        let start = self.history.len().saturating_sub(cfg::SESSION_MAX_TURNS);
        let arr = Value::Array(self.history[start..].to_vec());
        let text = serde_json::to_string_pretty(&arr).unwrap_or_default();
        if let Err(e) = fs::write(cfg::SESSION_FILE, text) {
            // C++ silently skips when the file can't be opened
            let _ = e;
        }
    }

    pub fn load_session(&mut self) {
        let Ok(content) = fs::read(cfg::SESSION_FILE) else { return };
        if content.is_empty() {
            return;
        }
        match serde_json::from_slice::<Value>(&content) {
            Ok(Value::Array(arr)) => {
                self.history.clear();
                for msg in arr {
                    if contains(&msg, "role") && contains(&msg, "content") {
                        self.history.push(msg);
                    }
                }
                if !self.history.is_empty() {
                    println!("[SESSION] Restored {} turns from previous session.", self.history.len());
                }
            }
            Ok(_) => {}
            Err(e) => {
                eprintln!("[!] Session load failed (starting fresh): {e}");
                self.history.clear();
            }
        }
    }

    /// Health-check the LLM text server.
    pub fn prewarm(&self) {
        let text_url = effective_text_url();
        println!("[*] Checking LLM server at {text_url}...");
        let t0 = Instant::now();

        let base = match text_url.find("/v1/") {
            Some(p) => text_url[..p].to_string(),
            None => text_url.clone(),
        };
        let health = http_get(&format!("{base}/v1/models"));
        if health.is_empty() {
            eprintln!("[!] LLM server not responding.");
            eprintln!("    Start it: ollama run {}", effective_model());
            return;
        }
        // Ollama loads a model on its first request — do that now, with the same
        // context size every later call uses, instead of on the user's first command.
        if let Some(url) = ollama_chat_url() {
            let body = ollama_body(&json!([{"role": "user", "content": "hi"}]), false, 1, 0.0, false);
            http_post_timeout(&url, &dump(&body), 120);
        }
        println!("[OK] LLM server ready ({} s).", g(t0.elapsed().as_secs_f32() as f64));
    }

    // ── Fast chat (no tools) ──────────────────────────────────────────

    pub fn fast_chat_streaming(&mut self, user_msg: &str, on_sentence: SentenceCallback, cancel: &AtomicBool) -> String {
        self.trim_history();
        self.history.push(json!({"role": "user", "content": user_msg}));

        let mut messages = vec![self.build_simple_prompt()];
        let start = self.history.len().saturating_sub(cfg::MAX_HISTORY);
        messages.extend(self.history[start..].iter().cloned());

        let text = self.call_llm_streaming(
            &Value::Array(messages),
            on_sentence,
            cancel,
            cfg::FAST_PREDICT,
            cfg::LLM_TEMPERATURE,
        );
        self.history.push(json!({"role": "assistant", "content": text}));
        text
    }

    // ── Tool-calling chat (ReAct loop) ────────────────────────────────

    pub fn chat_with_tools_streaming(
        &mut self,
        user_msg: &str,
        bridge: &ToolBridge,
        on_sentence: SentenceCallback,
        cancel: &AtomicBool,
        learned_context: &str,
    ) -> String {
        // Hard-reset history for each new tool command.
        self.history.clear();
        self.last_tools.clear();
        self.last_path = "tool".into();
        self.error_count = 0;
        self.failed_calls.clear();
        self.pending_call = None;

        // ── Tool filtering ──
        let mut filtered = bridge.fetch_filtered_tools(user_msg, 8);
        let all = bridge.fetch_tool_schemas();
        if json_empty(&filtered) || !filtered.is_array() || json_size(&filtered) == 0 {
            filtered = all.clone();
            println!("[ROUTER] Filtering failed — using all {} tools.", json_size(&all));
        } else {
            println!(
                "[ROUTER] Using {} filtered tools (from {} total).",
                json_size(&filtered),
                json_size(&all)
            );
        }

        // Memory auto-retrieval
        let mut enriched = user_msg.to_string();
        let mem = bridge.execute("retrieve_memories", &json!({"query": user_msg, "top_k": 3}));
        if !mem.is_empty() && !mem.contains("No ") && !mem.contains("[-]") {
            enriched.push_str(&format!("\n\n[MEMORY CONTEXT]\n{mem}"));
            println!("[MEMORY] Injected context.");
        }

        // Learned context (skills, procedures, corrections…) goes into the system prompt once (build_tool_prompt); it
        // used to be in the user message as well — the same text twice in every tool-loop prompt
        if !learned_context.is_empty() {
            println!("[LEARN] Injected learned context.");
        }

        self.history.push(json!({"role": "user", "content": enriched}));
        self.task = user_msg.to_string();
        self.react_sys = self.build_tool_prompt(&filtered, learned_context);
        self.react_loop(bridge, on_sentence, cancel)
    }

    /// Continue the current ReAct conversation with the output of a tool that ran
    /// outside the loop (a command the user approved). The model decides what's next.
    pub fn resume_with_tool_result(
        &mut self,
        tool: &str,
        result: &str,
        bridge: &ToolBridge,
        on_sentence: SentenceCallback,
        cancel: &AtomicBool,
    ) -> String {
        self.last_tool_result = result.to_string();
        // the user's yes ran it outside the loop — a failure still counts, and is remembered so it isn't re-asked
        let failed = is_tool_error(result);
        let next = if failed {
            self.error_count += 1;
            if let Some((t, a)) = self.pending_call.take() {
                self.failed_calls.push((call_key(&t, &a), error_line(result)));
            }
            println!("[!] Tool error #{} (after approval): {}", self.error_count, prefix(result, 160));
            "It FAILED. Read the error (and the manual excerpt, if any) and change the command — don't run it again \
             unchanged. If it needs something only the user knows (a password, which device), ask them."
        } else {
            self.error_count = 0;
            self.pending_call = None;
            "Use this output: do the next step, or answer the user from it."
        };
        self.history.push(json!({"role": "user", "content": format!(
            "[TOOL RESULT: {tool}]\n{}\n\n{next}",
            prefix(result, 2400)
        )}));
        if self.error_count >= cfg::REACT_MAX_ERRORS {
            println!("[!] {} failed attempts — handing over.", self.error_count);
            self.outcome = ReactOutcome::GaveUp;
            return String::new();
        }
        self.react_loop(bridge, on_sentence, cancel)
    }

    /// One extra turn when the loop stalls: answer from the tool results so far.
    /// None when the model still doesn't give a usable answer.
    fn force_answer(&mut self, sys: &Value, cancel: &AtomicBool) -> Option<String> {
        self.final_turn(sys, cancel, &prompts::force_answer())
    }

    /// One more model turn with `note`, expecting {"done":true,"say":…}.
    fn final_turn(&mut self, sys: &Value, cancel: &AtomicBool, note: &str) -> Option<String> {
        self.history.push(json!({"role": "user", "content": note}));
        let mut messages = vec![sys.clone()];
        messages.extend(self.history.iter().cloned());
        let silent: &dyn Fn(&str) = &|_s: &str| {};
        let raw = self.call_llm_streaming(&Value::Array(messages), silent, cancel, cfg::TOOL_PREDICT, cfg::LLM_TEMPERATURE);
        let action = self.parse_llm_action(&raw);
        let say = action.say.trim().to_string();
        if !action.is_done || say.is_empty() || sounds_unsure(&say) || say.contains("NOT_DONE") {
            println!("[!] No answer after the repeat — giving up.");
            return None;
        }
        self.history.push(json!({"role": "assistant", "content": say}));
        Some(say)
    }

    /// The ReAct loop over `self.history` with `self.react_sys`.
    fn react_loop(&mut self, bridge: &ToolBridge, on_sentence: SentenceCallback, cancel: &AtomicBool) -> String {
        let sys = self.react_sys.clone();
        self.outcome = ReactOutcome::Done;
        let mut depth = 0;
        let mut final_text = String::new();
        let mut prev_tool = String::new();
        let mut prev_args = Value::Null;
        let mut nudged = false;

        while depth < cfg::MAX_TOOL_DEPTH && !cancel.load(Ordering::SeqCst) {
            depth += 1;

            let mut messages = vec![sys.clone()];
            messages.extend(self.history.iter().cloned());

            // Tool-calling output is not streamed to TTS — we need the whole JSON.
            let silent: &dyn Fn(&str) = &|_s: &str| {};
            let raw_output = self.call_llm_streaming(
                &Value::Array(messages),
                silent,
                cancel,
                cfg::TOOL_PREDICT,
                cfg::LLM_TEMPERATURE,
            );
            if raw_output.is_empty() || cancel.load(Ordering::SeqCst) {
                break;
            }

            let action = self.parse_llm_action(&raw_output);
            // "remember that …" answered "Got it" with nothing saved (2026-11-25): a promise to remember needs a call
            if action.is_done && !nudged && self.last_tools.is_empty() && asks_to_remember(&self.task) {
                nudged = true;
                println!("[!] Asked to remember, but nothing was saved — asking the model to save it");
                self.history.push(json!({"role": "assistant", "content": raw_output}));
                self.history.push(json!({"role": "user", "content":
                    "[NOTE] The user asked you to remember something, and nothing was saved — saying \"got it\" \
                     stores nothing. CALL save_memory with the fact in one self-contained sentence (who/what/where), \
                     then answer."}));
                continue;
            }
            if action.is_done {
                final_text = if action.say.is_empty() { raw_output.clone() } else { action.say };
                self.history.push(json!({"role": "assistant", "content": final_text}));
                if sounds_unsure(&final_text) {
                    self.outcome = ReactOutcome::GaveUp;
                    if self.defer_give_up {
                        println!("[🔎 HOWTO] Model doesn't know how: {final_text}");
                        break;
                    }
                }
                if !final_text.is_empty() {
                    on_sentence(&final_text);
                }
                break;
            }

            let func = action.tool;
            let args = action.args;

            // ── Dedup: the model is going in circles — ask once for an answer from what it has ──
            if func == prev_tool && json_eq(&args, &prev_args) {
                println!("[!] Duplicate tool call detected ({func}) — asking for a final answer.");
                self.history.push(json!({"role": "assistant", "content": raw_output}));
                match self.force_answer(&sys, cancel) {
                    Some(say) => {
                        final_text = say;
                        on_sentence(&final_text);
                    }
                    // No answer: a plan step must not count as done
                    None => self.outcome = ReactOutcome::GaveUp,
                }
                break;
            }
            prev_tool = func.clone();
            prev_args = args.clone();

            // ── The same call already failed: don't run it (or ask the user about it) again ──
            let key = call_key(&func, &args);
            if let Some((_, err)) = self.failed_calls.iter().find(|(k, _)| *k == key).cloned() {
                self.error_count += 1;
                println!("[!] Not repeating a call that already failed ({func}): {err}");
                self.history.push(json!({"role": "assistant", "content": raw_output}));
                if self.error_count >= cfg::REACT_MAX_ERRORS {
                    self.outcome = ReactOutcome::GaveUp;
                    break;
                }
                self.history.push(json!({"role": "user", "content": format!(
                    "[NOT RUN] That exact call already failed with: {err}\nDo something different: fix it from the \
                     error and the manual, try another way, or ask the user for what's missing with \
                     {{\"done\":true,\"say\":\"...\"}}."
                )}));
                continue;
            }

            println!("[TOOL CALL {depth}] {func}({})", dump(&args));
            self.last_tools.push(func.clone());

            self.history.push(json!({"role": "assistant", "content": raw_output}));

            // Closing keys only when the user asked to close something — the model once
            // "counted" tabs with Ctrl+W and closed two of them
            if func == "press_keyboard_shortcut" {
                let keys = args.get("keys").and_then(Value::as_str).unwrap_or_default();
                if is_closing_shortcut(keys) && !asks_to_close(&self.task) {
                    println!("[!] Blocked {keys}: the request doesn't ask to close anything");
                    self.history.push(json!({"role": "user", "content": prompts::closing_key_blocked(keys)}));
                    continue;
                }
            }

            let tr = bridge.execute_with_screen(&func, &args);
            println!("[TOOL RESULT] {}", tr.result);
            self.last_tool_result = tr.result.clone();
            self.step_log.push(format!("{func}({}) → {}", prefix(&dump(&args), 200), prefix(&tr.result, 500)));

            // ── Hand-offs: a yes/no for the user, or learned steps to execute ──
            if let Ok(rj) = serde_json::from_str::<Value>(&tr.result) {
                if rj.get("status").and_then(Value::as_str) == Some("pending_confirmation") {
                    self.pending_call = Some((func.clone(), args.clone()));
                    let speech = rj.get("confirm_speech").and_then(Value::as_str).unwrap_or("Should I proceed?");
                    on_sentence(speech);
                    self.outcome = ReactOutcome::NeedsConfirm(rj);
                    final_text = tr.result.clone();
                    break;
                }
                let has_steps = rj.get("steps").and_then(Value::as_array).is_some_and(|a| !a.is_empty());
                // learned how-to steps, or a system-check fix list — the planner takes over
                if (func == "learn_how_to" || func == "doctor_fix") && has_steps && !self.in_howto {
                    self.outcome = ReactOutcome::LearnedHowto(rj);
                    break;
                }
            }

            // ── Error detection & recovery guidance ──
            let tool_failed = is_tool_error(&tr.result);
            if tool_failed {
                self.failed_calls.push((key.clone(), error_line(&tr.result)));
                self.error_count += 1;
                println!("[!] Tool error #{}: {}", self.error_count, tr.result);
                if self.error_count >= cfg::REACT_MAX_ERRORS {
                    println!("[!] {} consecutive tool errors — aborting ReAct loop.", cfg::REACT_MAX_ERRORS);
                    self.outcome = ReactOutcome::GaveUp;
                    final_text = prompts::react_gave_up();
                    if !self.defer_give_up {
                        on_sentence(&final_text);
                    }
                    self.history.push(json!({"role": "assistant", "content": final_text}));
                    break;
                }
            } else {
                self.error_count = 0;
            }

            // Long results (a 50-element page analysis) would push the prompt past the context
            let mut feedback = format!("[TOOL RESULT: {func}]\n{}", cap_result(&tr.result));
            if func == "run_command" && !tool_failed {
                feedback.push_str("\n(Use this output: do the next part of the task, or answer the user with the actual values.)");
            }

            if tool_failed {
                if func == "find_file" {
                    let folder_not_found = tr.result.contains("Folder not found")
                        || tr.result.contains("does not exist")
                        || tr.result.contains("folder_not_found");
                    if folder_not_found {
                        feedback.push_str(&prompts::hint_folder_not_found());
                    } else {
                        feedback.push_str(&prompts::hint_no_matching_files());
                    }
                } else {
                    feedback.push_str(&prompts::hint_tool_failed());
                }
            }

            if !tr.screen_state.is_empty() {
                let mut screen = tr.screen_state.clone();
                if screen.len() > 3000 {
                    screen = format!("{}... (truncated)", prefix(&screen, 3000));
                }
                feedback.push_str(&format!("\n\n[SCREEN STATE AFTER ACTION]\n{screen}"));
                println!("[SCREEN] Injected {} chars of screen state.", screen.len());
            }

            self.history.push(json!({"role": "user", "content": feedback}));
        }

        if depth >= cfg::MAX_TOOL_DEPTH && final_text.is_empty() && !is_tool_error(&self.last_tool_result)
            && matches!(self.outcome, ReactOutcome::Done) && !cancel.load(Ordering::SeqCst)
        {
            // the last allowed call may be the one that found it ("the latest stable Rust version is 1.100.0" came on
            // call 5 — the loop stopped and handed a finished question to the planner, 16 calls in all)
            println!("[!] Out of tool calls — asking for the answer from what was found.");
            if let Some(say) = self.final_turn(&sys, cancel, &prompts::out_of_calls()) {
                final_text = say;
                on_sentence(&final_text);
            }
        }
        if depth >= cfg::MAX_TOOL_DEPTH && final_text.is_empty() {
            println!("[!] Hit max tool depth ({}).", cfg::MAX_TOOL_DEPTH);
            // Out of steps while still failing → it didn't know how; otherwise it was too big for one loop
            if final_text.is_empty() && is_tool_error(&self.last_tool_result) {
                self.outcome = ReactOutcome::GaveUp;
            } else if final_text.is_empty() && matches!(self.outcome, ReactOutcome::Done) {
                self.outcome = ReactOutcome::OutOfSteps;
            }
        }
        let handed_off = matches!(self.outcome, ReactOutcome::LearnedHowto(_))
            || (self.defer_give_up && matches!(self.outcome, ReactOutcome::GaveUp | ReactOutcome::OutOfSteps));
        if final_text.is_empty() && !handed_off {
            // Never claim success without an answer
            final_text = "I couldn't finish that.".into();
            on_sentence(&final_text);
        }
        final_text
    }

    /// A multi-step deep-intent plan for the planner (empty if there is none).
    pub fn take_deep_plan(&mut self) -> Vec<String> {
        std::mem::take(&mut self.deep_plan)
    }

    // ── Planner ───────────────────────────────────────────────────────

    pub fn is_multi_step_command(&self, command: &str) -> bool {
        let cmd = lower(command);
        const MULTI_STEP_KEYWORDS: &[&str] = &[
            " and then ", " after that ", " then ",
            " next ", " also ", " followed by ",
            "step 1", "step 2", "first ", "second ",
            "search for", "look up", "find and ",
            "go to", "navigate to",
        ];
        if MULTI_STEP_KEYWORDS.iter().any(|k| cmd.contains(k)) {
            return true;
        }
        // Several tasks in one request: "check A, B and C and tell me", "install X and set Y"
        let words: Vec<&str> = cmd.split(|c: char| !c.is_alphanumeric()).filter(|w| !w.is_empty()).collect();
        const ACTION_VERBS: &[&str] = &[
            "open", "click", "type", "search", "scroll", "close", "save", "download", "copy", "paste",
            "check", "show", "find", "get", "list", "install", "uninstall", "create", "make", "set", "turn",
            "enable", "disable", "run", "tell", "send", "delete", "remove", "move", "rename", "update", "start",
            "stop", "restart", "compare", "count", "measure",
        ];
        let verbs: std::collections::BTreeSet<&str> = words.iter().copied().filter(|w| ACTION_VERBS.contains(w)).collect();
        let joins = cmd.matches(", ").count() + cmd.matches(" and ").count();
        verbs.len() >= 2 || (joins >= 2 && !verbs.is_empty())
    }

    // ── PATH 4: Deep Intent ───────────────────────────────────────────

    pub fn is_deep_intent_command(&self, command: &str) -> bool {
        let cmd = lower(command);
        const TOOL_PATH_KEYWORDS: &[&str] = &[
            "compose", "draft", "click the", "click on", "tap the",
            "fill in", "fill out", "type into", "navigate to",
        ];
        if TOOL_PATH_KEYWORDS.iter().any(|k| cmd.contains(k)) {
            return false;
        }
        const DEEP_KEYWORDS: &[&str] = &[
            "reply to", "respond to", "write a reply", "smart reply",
            "research and", "find out", "summarize",
            "tell me about", "give me a report",
            "schedule", "remind me", "set up a meeting",
            "extract contact", "get contact",
            "message", "send a message",
        ];
        DEEP_KEYWORDS.iter().any(|k| cmd.contains(k))
    }

    pub fn deep_intent_streaming(
        &mut self,
        user_msg: &str,
        bridge: &ToolBridge,
        on_sentence: SentenceCallback,
        cancel: &AtomicBool,
    ) -> String {
        self.history.clear();
        self.last_tools.clear();
        self.last_tool_result.clear();
        self.last_path = "deep_intent".into();

        println!("[🧠 DEEP INTENT] Phase 1: Understanding...");
        let di = bridge.fetch_deep_intent(user_msg);
        println!("[🧠 DEEP INTENT] Task type: {}", di.task_type);

        let mut system_content = di.deep_intent_prompt.clone();
        if system_content.is_empty() {
            system_content = prompts::deep_intent_fallback();
        }

        let phase1_messages = json!([
            {"role": "system", "content": system_content},
            {"role": "user", "content": user_msg},
        ]);
        let silent: &dyn Fn(&str) = &|_s: &str| {};
        let phase1_raw = self.call_llm_streaming(
            &phase1_messages,
            silent,
            cancel,
            cfg::TOOL_PREDICT + 100,
            cfg::LLM_TEMPERATURE,
        );

        if phase1_raw.is_empty() || cancel.load(Ordering::SeqCst) {
            let fallback = "I couldn't understand that. Could you rephrase?";
            on_sentence(fallback);
            return fallback.to_string();
        }

        let intent = self.parse_deep_intent(&phase1_raw);
        println!("[🧠 DEEP INTENT] Intent: {}", intent.intent);
        println!("[🧠 DEEP INTENT] Plan: {} steps", intent.plan.len());

        if intent.is_done {
            let answer = if intent.say.is_empty() { phase1_raw } else { intent.say };
            on_sentence(&answer);
            return answer;
        }

        // Several steps → the planner runs them (approval, verification, recovery)
        if intent.plan.len() >= 2 {
            println!("[🧠 DEEP INTENT] {} steps → handing over to the planner", intent.plan.len());
            self.deep_plan = intent.plan.clone();
            return String::new();
        }

        println!("[🧠 DEEP INTENT] Phase 2: Executing plan...");

        if !intent.first_tool.is_empty() {
            println!(
                "[🧠 DEEP INTENT] First action: {}({})",
                intent.first_tool,
                dump(&intent.first_args)
            );
            self.last_tools.push(intent.first_tool.clone());
            let tr = bridge.execute_with_screen(&intent.first_tool, &intent.first_args);
            println!("[TOOL RESULT] {}", tr.result);
            self.last_tool_result = tr.result.clone();

            if let Ok(result_json) = serde_json::from_str::<Value>(&tr.result) {
                let spoken = (|| -> Result<Option<String>, JsonTypeError> {
                    if contains(&result_json, "status")
                        && v_str(&result_json, "status", "")? == "pending_confirmation"
                    {
                        return Ok(Some(v_str(&result_json, "confirm_speech", "Should I proceed?")?));
                    }
                    if contains(&result_json, "confirm") {
                        return Ok(Some(v_str(&result_json, "confirm", "Done.")?));
                    }
                    Ok(None)
                })();
                if let Ok(Some(s)) = spoken {
                    on_sentence(&s);
                    return s;
                }
            }
        }

        let confirm = "Done.";
        on_sentence(confirm);
        confirm.to_string()
    }
}


#[cfg(test)]
mod closing_key_tests {
    use super::{asks_to_close, is_closing_shortcut};

    #[test]
    fn closing_keys_need_a_close_request() {
        for k in ["command+w", "ctrl+W", "cmd+q", "alt+f4", "shift+ctrl+w"] {
            assert!(is_closing_shortcut(k), "{k}");
        }
        for k in ["ctrl+t", "ctrl+c", "command+shift+t", "ctrl+tab"] {
            assert!(!is_closing_shortcut(k), "{k}");
        }
        assert!(asks_to_close("close this tab"));
        assert!(asks_to_close("Quit Spotify"));
        assert!(!asks_to_close("how many tabs are open right now in Brave browser"));
        assert!(!asks_to_close("closed captions on"));
    }
}

#[cfg(test)]
mod salvage_tests {
    use super::salvage_say;

    #[test]
    fn says_what_a_cut_off_reply_had() {
        assert_eq!(salvage_say(r#"{"done":true,"say":"Here are the files: a.deb, b.pdf, c"#).as_deref(),
                   Some("Here are the files: a.deb, b.pdf, c"));
        assert_eq!(salvage_say(r#"{"done": true, "say": "Line one\nline \"two\""}"#).as_deref(),
                   Some("Line one line \"two\""));
        assert_eq!(salvage_say("plain spoken text"), None);
    }
}

#[cfg(test)]
mod spoken_failure_tests {
    use super::spoken_failure;

    #[test]
    fn tool_lines_keep_types_and_required() {
        let tools = serde_json::json!([{"type": "function", "function": {"name": "read_document",
            "description": "Read a document.", "parameters": {"type": "object", "properties": {
                "path": {"type": "string", "description": "The file's path"},
                "question": {"type": "string"}}, "required": ["path"]}}}]);
        let t = super::format_tools_as_text(&tools);
        assert!(t.contains("read_document(path*: str, question: str)"), "{t}");
        assert!(t.contains("path: The file's path"), "{t}");
    }

    #[test]
    fn remember_requests_need_a_save() {
        use super::asks_to_remember as r;
        assert!(r("the website is already opened in my Brave browser, so remember that"));
        assert!(r("keep in mind that my exam is on Friday") && r("don't forget my dentist is Dr. Rao"));
        assert!(!r("do you remember my exam date?") && !r("open the leetcode tab"));
    }

    #[test]
    fn phrases_tool_errors() {
        assert_eq!(spoken_failure("[-] Could not open 'Brave Web Browser': unknown error"),
                   "That didn't work: could not open 'Brave Web Browser'.");
        assert_eq!(spoken_failure("[-] Application 'Foo' is not running"),
                   "That didn't work: application 'Foo' is not running.");
        assert_eq!(spoken_failure("[-]"), "That didn't work.");
    }
}

#[cfg(test)]
mod tests {
    use super::LlmClient;

    #[test]
    fn multi_step_detection() {
        let l = LlmClient::new();
        for yes in ["check the disk space, the free memory and the kernel version and tell me",
                    "find my hostname and then show the uptime", "install vlc and set it as the default player",
                    "open firefox and search for rust"] {
            assert!(l.is_multi_step_command(yes), "{yes}");
        }
        for no in ["what's the weather", "show me black and white photos", "open youtube", "turn on night light"] {
            assert!(!l.is_multi_step_command(no), "{no}");
        }
    }
}
