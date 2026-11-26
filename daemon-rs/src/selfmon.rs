//! The daemon watching itself, for the troubleshooter (core/doctor/investigate.py):
//!
//! - writes `~/.demascas/daemon_state.json` every 2 s (voice, hearing, model, tool server)
//! - runs the repair actions the troubleshooter queues (`GET /daemon_actions`):
//!   `reset_tts` here; `reopen_mic` / `reload_llm` through flags the main loop picks up
//! - notices its own repeated failures (the voice stuck twice in 10 minutes, the tool
//!   server gone) and asks the troubleshooter to investigate

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{LazyLock, Mutex};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::{json, Value};

use crate::config as cfg;
use crate::plan_brain::demascas_dir;
use crate::tool_bridge::{http_get, http_post_timeout};
use crate::tts::TtsMonitor;

/// Set by `reopen_mic` / `reload_llm`; the main loop does them between commands.
pub static REOPEN_MIC: AtomicBool = AtomicBool::new(false);
pub static RELOAD_LLM: AtomicBool = AtomicBool::new(false);

/// What the main loop reports: state, hearing, model ({"state", "stt": {…}, "llm": {…}}).
static BOARD: LazyLock<Mutex<Value>> = LazyLock::new(|| Mutex::new(json!({"stt": {}, "llm": {}})));

fn now_secs() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}

/// Record a fact for the state file: `note("stt", "mic_missing", json!(true))`.
pub fn note(section: &str, key: &str, value: Value) {
    if let Ok(mut b) = BOARD.lock() {
        if !b.get(section).is_some_and(Value::is_object) {
            b[section] = json!({});
        }
        b[section][key] = value;
    }
}

pub fn note_state(state: &str) {
    if let Ok(mut b) = BOARD.lock() {
        b["state"] = json!(state);
    }
}

/// A transcript arrived (blank = whisper heard nothing usable).
pub fn note_transcript(blank: bool) {
    if let Ok(mut b) = BOARD.lock() {
        let streak = b["stt"]["blank_streak"].as_u64().unwrap_or(0);
        b["stt"]["blank_streak"] = json!(if blank { streak + 1 } else { 0 });
        if !blank {
            b["stt"]["last_transcript_at"] = json!(now_secs());
        }
    }
}

fn write_state(tts: &TtsMonitor, tools_up: bool, tool_failures: u32) {
    let mut st = BOARD.lock().map(|b| b.clone()).unwrap_or_else(|_| json!({}));
    if let Some(at) = st["stt"]["last_transcript_at"].as_f64() {
        st["stt"]["last_transcript_secs_ago"] = json!((now_secs() - at).round());
    }
    st["at"] = json!(now_secs());
    st["pid"] = json!(std::process::id());
    st["tts"] = tts.health();
    st["tool_server"] = json!({"reachable": tools_up, "failed_checks": tool_failures});
    let dir = demascas_dir();
    let _ = std::fs::create_dir_all(&dir);
    let tmp = dir.join("daemon_state.json.tmp");
    if std::fs::write(&tmp, serde_json::to_string_pretty(&st).unwrap_or_default()).is_ok() {
        let _ = std::fs::rename(&tmp, dir.join("daemon_state.json"));
    }
}

fn investigate(symptom: &str) {
    let body = json!({"name": "troubleshoot", "arguments": {"symptom": symptom, "origin": "self"}});
    let res = http_post_timeout(&format!("{}/tool", cfg::tool_server()), &body.to_string(), 10);
    println!("[🩺 SELF] Asked the troubleshooter: {symptom} → {}", res.chars().take(160).collect::<String>());
}

/// Start the self-monitor thread. `quiet` (text mode): never speak.
pub fn spawn(tts: TtsMonitor, quiet: bool) {
    thread::spawn(move || {
        let mut tool_failures = 0u32;
        let mut tools_up = true;
        let mut resets_seen = tts.resets();
        let mut watchdog_resets: Vec<Instant> = Vec::new();
        loop {
            // Repairs the troubleshooter asked for
            let resp = http_get(&format!("{}/daemon_actions", cfg::tool_server()));
            let up = !resp.is_empty();
            if let Ok(j) = serde_json::from_str::<Value>(&resp) {
                for a in j.get("actions").and_then(Value::as_array).cloned().unwrap_or_default() {
                    match a.get("action").and_then(Value::as_str).unwrap_or("") {
                        "reset_tts" => {
                            resets_seen += 1; // asked for, not a watchdog reset
                            tts.request_reset();
                        }
                        "reopen_mic" => REOPEN_MIC.store(true, Ordering::SeqCst),
                        "reload_llm" => RELOAD_LLM.store(true, Ordering::SeqCst),
                        other => println!("[🩺 SELF] Unknown action {other}"),
                    }
                }
            }

            // The tool server: three missed checks in a row = gone (run.sh restarts it)
            if up {
                if !tools_up && !quiet {
                    tts.say("My tools are back.");
                }
                tool_failures = 0;
                tools_up = true;
            } else {
                tool_failures += 1;
                if tool_failures == 3 {
                    tools_up = false;
                    println!("[🩺 SELF] The tool server isn't answering.");
                    if !quiet {
                        tts.say("My tool server stopped responding. I'm waiting for it to restart.");
                    }
                }
            }

            // The voice watchdog reset the worker on its own: twice in 10 minutes → investigate
            let resets = tts.resets();
            if resets > resets_seen {
                watchdog_resets.push(Instant::now());
                resets_seen = resets;
                watchdog_resets.retain(|t| t.elapsed() < Duration::from_secs(600));
                if watchdog_resets.len() >= 2 && tools_up {
                    investigate("self:tts my voice output got stuck twice in 10 minutes and had to be reset");
                    watchdog_resets.clear();
                }
            }

            write_state(&tts, tools_up, tool_failures);
            thread::sleep(Duration::from_secs(2));
        }
    });
}
