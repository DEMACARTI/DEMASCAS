//! libcurl-based HTTP bridge to the Python tool server.

use std::thread;
use std::time::Duration;

use curl::easy::{Easy, List};
use serde_json::{json, Value};

use crate::config as cfg;
use crate::util::{dump, v_int, v_str};

#[derive(Default)]
pub struct DeepIntentResult {
    pub task_type: String,
    pub task_prompt: String,
    pub deep_intent_prompt: String,
    pub screen_context: String,
    pub user_profile: String,
    pub people_context: String,
}

#[derive(Default)]
pub struct ToolResult {
    pub result: String,
    pub screen_state: String, // empty if not a UI-mutating tool
}

pub struct ToolBridge;

// ── HTTP helpers (shared with the LLM client) ─────────────────────────

/// POST JSON; returns the response body ("" on failure).
pub fn http_post(url: &str, body: &str) -> String {
    http_post_timeout(url, body, 30)
}

/// POST JSON with a custom timeout in seconds.
pub fn http_post_timeout(url: &str, body: &str, secs: u64) -> String {
    let mut response = Vec::new();
    let mut easy = Easy::new();
    let res = (|| -> Result<(), curl::Error> {
        easy.url(url)?;
        let mut hdrs = List::new();
        hdrs.append("Content-Type: application/json")?;
        easy.http_headers(hdrs)?;
        easy.post_fields_copy(body.as_bytes())?;
        easy.timeout(Duration::from_secs(secs))?;
        easy.signal(false)?;
        let mut transfer = easy.transfer();
        transfer.write_function(|data| {
            response.extend_from_slice(data);
            Ok(data.len())
        })?;
        transfer.perform()
    })();
    if let Err(e) = res {
        eprintln!("[!] CURL POST {url} → {}", e.description());
    }
    String::from_utf8_lossy(&response).into_owned()
}

/// GET; returns the response body ("" on failure, errors silently ignored).
pub fn http_get(url: &str) -> String {
    let mut response = Vec::new();
    let mut easy = Easy::new();
    let _ = (|| -> Result<(), curl::Error> {
        easy.url(url)?;
        easy.timeout(Duration::from_secs(5))?;
        easy.signal(false)?;
        let mut transfer = easy.transfer();
        transfer.write_function(|data| {
            response.extend_from_slice(data);
            Ok(data.len())
        })?;
        transfer.perform()
    })();
    String::from_utf8_lossy(&response).into_owned()
}

/// Seconds a tool may take. Web lookups search, read pages and run the LLM.
fn tool_timeout(name: &str) -> u64 {
    match name {
        "learn_how_to" => 150,
        // reading a whole app (open it, scroll its list, answer with the 9B) / opening one and waiting for it
        "answer_from_screen" => 300,
        // research reads pages and writes with the 9B (≤ ~2 min): a 30 s cut-off made the planner retry it while
        // the first run kept going — three runs held the model for ~5 min ("my thinking model is busy…")
        "research" => 300,
        "smart_search" | "read_webpage" | "search_web" => 120,
        "ensure_open" => 60,
        // the shell caps a command at 30 s (then leaves it running) — never cut it off first
        "run_command" | "run_command_confirmed" => 75,
        _ => 30,
    }
}

impl ToolBridge {
    pub fn new() -> Self {
        ToolBridge
    }

    /// Block until the Python tool server responds to /health.
    pub fn wait_for_server(&self, max_retries: i32) -> bool {
        for i in 0..max_retries {
            let resp = http_get(&format!("{}/health", cfg::tool_server()));
            if !resp.is_empty() {
                if let Ok(j) = serde_json::from_str::<Value>(&resp) {
                    if v_str(&j, "status", "").ok().as_deref() == Some("ok") {
                        if let Ok(n) = v_int(&j, "tools", 0) {
                            println!("[✓] Tool server ready ({n} tools on localhost:5001)");
                            return true;
                        }
                    }
                }
            }
            println!("[*] Waiting for tool server… ({}/{max_retries})", i + 1);
            thread::sleep(Duration::from_secs(1));
        }
        eprintln!("[!] Tool server not responding after {max_retries} retries.");
        false
    }

    /// GET /tools — fetch tool schemas.
    pub fn fetch_tool_schemas(&self) -> Value {
        let resp = http_get(&format!("{}/tools", cfg::tool_server()));
        if resp.is_empty() {
            return json!([]);
        }
        serde_json::from_str(&resp).unwrap_or_else(|_| json!([]))
    }

    fn parse_exec(resp: &str) -> ToolResult {
        let mut tr = ToolResult::default();
        if resp.is_empty() {
            tr.result = "[-] Tool server did not respond.".into();
            return tr;
        }
        let parsed = (|| -> Option<ToolResult> {
            let j: Value = serde_json::from_str(resp).ok()?;
            if let Some(err) = j.as_object()?.get("error") {
                return Some(ToolResult {
                    result: format!("[-] {}", err.as_str()?),
                    screen_state: String::new(),
                });
            }
            Some(ToolResult {
                result: v_str(&j, "result", "[-] No result in response.").ok()?,
                screen_state: v_str(&j, "screen_state", "").ok()?,
            })
        })();
        parsed.unwrap_or_else(|| ToolResult {
            result: "[-] Invalid JSON from tool server.".into(),
            screen_state: String::new(),
        })
    }

    /// POST /tool — execute a named tool with JSON arguments.
    pub fn execute(&self, name: &str, args: &Value) -> String {
        let payload = json!({"name": name, "arguments": args});
        let resp = http_post_timeout(&format!("{}/tool", cfg::tool_server()), &dump(&payload), tool_timeout(name));
        // execute() only reads "result" (a bad "screen_state" type does not matter there)
        if resp.is_empty() {
            return "[-] Tool server did not respond.".into();
        }
        let parsed = (|| -> Option<String> {
            let j: Value = serde_json::from_str(&resp).ok()?;
            if let Some(err) = j.as_object()?.get("error") {
                return Some(format!("[-] {}", err.as_str()?));
            }
            v_str(&j, "result", "[-] No result in response.").ok()
        })();
        parsed.unwrap_or_else(|| "[-] Invalid JSON from tool server.".into())
    }

    /// Execute a tool and return both result and screen_state (if present).
    pub fn execute_with_screen(&self, name: &str, args: &Value) -> ToolResult {
        let payload = json!({"name": name, "arguments": args});
        let resp = http_post_timeout(&format!("{}/tool", cfg::tool_server()), &dump(&payload), tool_timeout(name));
        Self::parse_exec(&resp)
    }

    /// POST /tools_for_query — the 3-8 most relevant tool schemas.
    pub fn fetch_filtered_tools(&self, query: &str, max_tools: i32) -> Value {
        let payload = json!({"query": query, "max_tools": max_tools});
        let resp = http_post(&format!("{}/tools_for_query", cfg::tool_server()), &dump(&payload));
        if resp.is_empty() {
            return json!([]);
        }
        match serde_json::from_str::<Value>(&resp) {
            Ok(Value::Array(a)) => {
                println!("[ROUTER] Filtered to {} tools for query.", a.len());
                Value::Array(a)
            }
            _ => json!([]),
        }
    }

    /// GET /context?query=... — learned context for prompt injection.
    /// What to say instead of calling the LLM while a big model holds the slot ("" = free).
    /// GET /model_slot (core/specialists/slot.py) — Ollama would queue our request behind a long job.
    /// The planner's thinking by the 9B with screen context and learned strategies (POST /brain). None: the tool
    /// server couldn't (the slot is busy, no model) — the caller uses the 4B.
    pub fn brain(&self, kind: &str, system: &str, user: &str, goal: &str, replans: u32, max_tokens: i32) -> Option<Value> {
        let body = serde_json::json!({"kind": kind, "system": system, "user": user, "goal": goal, "replans": replans,
                                      "max_tokens": max_tokens});
        let resp = http_post_timeout(&format!("{}/brain", cfg::tool_server()), &body.to_string(), 300);
        let text = serde_json::from_str::<Value>(&resp).ok()?.get("text")?.as_str()?.to_string();
        let t = text.trim();
        let start = t.find(['{', '['])?;
        serde_json::from_str::<Value>(&t[start..]).ok()
    }

    pub fn slot_busy_speech(&self) -> String {
        let resp = http_get(&format!("{}/model_slot", cfg::tool_server()));
        serde_json::from_str::<Value>(&resp)
            .ok()
            .filter(|j| j.get("busy").and_then(Value::as_bool) == Some(true))
            .and_then(|j| j.get("speech").and_then(Value::as_str).map(str::to_string))
            .unwrap_or_default()
    }

    /// Spoken updates queued by background jobs (GET /announcements).
    pub fn fetch_announcements(&self) -> Vec<Value> {
        let resp = http_get(&format!("{}/announcements", cfg::tool_server()));
        serde_json::from_str::<Value>(&resp)
            .ok()
            .and_then(|j| j.get("items").and_then(Value::as_array).cloned())
            .unwrap_or_default()
    }

    pub fn fetch_learned_context(&self, query: &str) -> String {
        // Minimal URL-encoding 
        let mut encoded = String::new();
        for c in query.chars() {
            match c {
                ' ' => encoded.push('+'),
                '&' => encoded.push_str("%26"),
                '=' => encoded.push_str("%3D"),
                '?' => encoded.push_str("%3F"),
                _ => encoded.push(c),
            }
        }
        let resp = http_get(&format!("{}/context?query={encoded}", cfg::tool_server()));
        if resp.is_empty() {
            return String::new();
        }
        serde_json::from_str::<Value>(&resp)
            .ok()
            .and_then(|j| v_str(&j, "context_text", "").ok())
            .unwrap_or_default()
    }

    /// POST /learn — log a completed interaction (fire-and-forget).
    pub fn log_interaction(&self, command: &str, path: &str, tools_used: &[String], result: &str, success: bool) {
        let cut = result.len().min(300);
        if !result.is_char_boundary(cut) {
            return; // C++: substr splits a UTF-8 char → json::dump() throws → nothing is sent
        }
        let truncated = &result[..cut];
        let payload = json!({
            "command": command,
            "path": path,
            "tools": tools_used,
            "result": truncated,
            "success": success,
        });
        http_post(&format!("{}/learn", cfg::tool_server()), &dump(&payload));
    }

    /// POST /deep_intent — deep intent analysis for a command.
    pub fn fetch_deep_intent(&self, command: &str) -> DeepIntentResult {
        let mut result = DeepIntentResult::default();
        let payload = json!({"command": command});
        let resp = http_post(&format!("{}/deep_intent", cfg::tool_server()), &dump(&payload));
        if resp.is_empty() {
            return result;
        }
        // Fields are assigned in order until one has the wrong type (as in C++)
        if let Ok(j) = serde_json::from_str::<Value>(&resp) {
            let _ = (|| -> Result<(), crate::util::JsonTypeError> {
                result.task_type = v_str(&j, "task_type", "general")?;
                result.task_prompt = v_str(&j, "task_prompt", "")?;
                result.deep_intent_prompt = v_str(&j, "deep_intent_prompt", "")?;
                result.screen_context = v_str(&j, "screen_context", "")?;
                result.user_profile = v_str(&j, "user_profile", "")?;
                result.people_context = v_str(&j, "people_context", "")?;
                Ok(())
            })();
        }
        result
    }
}
