//! DEMASCAS — daemon entry point.
//!
//! Multi-threaded state machine with full-duplex audio:
//!   SLEEPING  → (speech detected)  →
//!   LISTENING → (command captured) →
//!   PROCESSING → (streaming LLM + sentence-by-sentence TTS) →
//!   back to LISTENING (follow-up) or SLEEPING (timeout).
//!
//! Interrupt support: if the user speaks while TTS is playing, the audio
//! stops instantly and the new command is processed.

use demascas_daemon::{audio, config, llm_client, plan_brain, planner, selfmon, shortcut_map, speech, text, tool_bridge, tts, util, whisper};

use std::sync::atomic::{AtomicBool, Ordering};
use std::thread;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use audio::AudioEngine;
use config as cfg;
use llm_client::{is_tool_error, spoken_failure, LlmClient, ReactOutcome};
use plan_brain::{load_current_plan, plan_command, LiveBrain, LiveHands};
use planner::{Plan, PlanEvent, Source, Waiting};
use shortcut_map::{try_macro, ShortcutMap};
use text::{
    assignment_command, doctor_command, extract_message_repr, media_command, trouble_command, undo_command, DoctorCmd, MediaCmd,
    TroubleCmd, UndoCmd, head80, howto_request, is_hallucination, is_wake_phrase,
    normalize_transcription, sentence_filter, specialist_command, strip_wake_prefix, tab_command, AssignmentCmd,
    SpecialistCmd, TabCmd, TaskCmd,
};
use tool_bridge::ToolBridge;
use tts::Tts;
use util::{g, lower, prefix, split_ws, v_json, v_str};
use speech::KeywordSpotter;
use whisper::WhisperEngine;

// ── Graceful shutdown via SIGINT / SIGTERM ──────────────────────────────

static RUNNING: AtomicBool = AtomicBool::new(true);

extern "C" fn on_signal(_: libc::c_int) {
    RUNNING.store(false, Ordering::SeqCst);
}

fn running() -> bool {
    RUNNING.load(Ordering::SeqCst)
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum State {
    Sleeping,
    Listening,
    Processing,
    Confirming,
    Clarifying,
    /// A plan waits for the user: approval, a dead end, or a manual step.
    PlanReply,
}

fn sleep_ms(ms: u64) {
    thread::sleep(Duration::from_millis(ms));
}

/// Ordinal / fuzzy-name selection among pending file choices.
/// What a yes/no (CONFIRMING) resumes once the approved tool has run.
enum Continuation {
    /// The tool loop: its output goes back to the model, which decides the next step.
    React,
    /// A plan paused on a command: the output becomes that step's evidence.
    Plan(Plan),
}

/// An approval question nobody answered: held for a while, so "no, no, run it" right after still works.
struct Missed {
    at: Instant,
    tool: String,
    args: Value,
    desc: String,
    resume: Option<Continuation>,
}
const MISSED_HOLD: Duration = Duration::from_secs(120);
/// How long after a screen task its follow-ups ("use Python instead") still go to it
const TASK_RECENT: Duration = Duration::from_secs(15 * 60);

/// With the session permission: may this pending action run without asking? Only what can be undone — never an
/// action DEMASCAS can't undo, one that needs the password (root), or one that sends/submits (external).
fn trusted_without_asking(bridge: &ToolBridge, tool: &str, args: &Value, speech: &str) -> bool {
    let speech = lower(speech);
    if speech.contains("can't undo") || speech.contains("cannot undo") || speech.contains("password") {
        return false;
    }
    if matches!(tool, "run_command" | "run_command_confirmed") {
        let cmd = args.get("command").and_then(Value::as_str).unwrap_or("");
        return !cmd.contains("sudo ") && speech.contains("i can undo");
    }
    bridge.execute("tool_effect", &json!({"name": tool})).trim() == "change"
}

/// "whenever I say X, it means Y" — the user's own phrases (`aliases.json` in the DEMASCAS folder).
fn aliases_path() -> std::path::PathBuf {
    plan_brain::demascas_dir().join("aliases.json")
}

fn load_aliases() -> Vec<(String, String)> {
    std::fs::read_to_string(aliases_path())
        .ok()
        .and_then(|t| serde_json::from_str::<Vec<Value>>(&t).ok())
        .unwrap_or_default()
        .iter()
        .filter_map(|a| Some((a.get("say")?.as_str()?.to_string(), a.get("means")?.as_str()?.to_string())))
        .collect()
}

fn save_aliases(aliases: &[(String, String)]) {
    let list: Vec<Value> = aliases.iter().map(|(s, m)| json!({"say": s, "means": m})).collect();
    let _ = std::fs::create_dir_all(plan_brain::demascas_dir());
    if let Err(e) = std::fs::write(aliases_path(), serde_json::to_string_pretty(&list).unwrap_or_default()) {
        println!("[🔤 ALIAS] couldn't save: {e}");
    }
}

fn now_secs() -> u64 {
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0)
}

/// Learn how to do `task` (memory → Google + AI Overview → pages) as a plan.
/// None when nothing usable was found (already said so).
fn lookup_plan(task: &str, bridge: &ToolBridge, on_sentence: &dyn Fn(&str)) -> Option<Plan> {
    println!("[🔎 HOWTO] Looking up: {task}");
    let res = bridge.execute("learn_how_to", &json!({"task": task}));
    println!("[TOOL RESULT] {}", prefix(&res, 800));
    let parsed = serde_json::from_str::<Value>(&res).ok();
    match parsed.as_ref().and_then(|j| j.get("steps").and_then(Value::as_array).filter(|a| !a.is_empty()).map(|a| (j, a))) {
        Some((j, steps)) => {
            let id = j.get("howto_id").and_then(Value::as_str).unwrap_or("").to_string();
            let goal = j.get("task").and_then(Value::as_str).unwrap_or(task);
            if j.get("source").and_then(Value::as_str) == Some("memory") {
                on_sentence("I've done this before.");
            } else {
                let n = steps.len();
                on_sentence(&format!("Found it: {n} step{}.", if n == 1 { "" } else { "s" }));
            }
            Some(planner::from_steps(goal, Source::Howto(id), steps, now_secs()))
        }
        None => {
            let why = res.trim_start_matches("[-]").trim();
            on_sentence(if why.is_empty() || why.starts_with('{') { "I couldn't find out how to do that." } else { why });
            None
        }
    }
}

/// The last system check's fixes as a plan (one approval for the whole list).
/// None when there's nothing to fix (already said so).
fn doctor_plan(bridge: &ToolBridge, which: &str, on_sentence: &dyn Fn(&str)) -> Option<Plan> {
    steps_plan(bridge, "doctor_fix", &json!({"which": which}), on_sentence)
}

/// A tool that answers with plan steps (`doctor_fix` with the user's limits, `updates_install`) → a plan that is read
/// out once. None when there's nothing to do (already said so).
fn steps_plan(bridge: &ToolBridge, tool: &str, args: &Value, on_sentence: &dyn Fn(&str)) -> Option<Plan> {
    let res = bridge.execute(tool, args);
    println!("[🩺 DOCTOR] {}", prefix(&res, 600));
    let j = serde_json::from_str::<Value>(&res).ok();
    match j.as_ref().and_then(|j| j.get("steps").and_then(Value::as_array).filter(|a| !a.is_empty()).map(|a| (j, a))) {
        Some((j, steps)) => {
            let goal = j.get("task").and_then(Value::as_str).unwrap_or("Fix the problems the system check found");
            let mut plan = planner::from_steps(goal, Source::Doctor, steps, now_secs());
            plan.case_id = j.get("case_id").and_then(Value::as_str).unwrap_or("").to_string();
            Some(plan)
        }
        None => {
            on_sentence(res.trim_start_matches("[-]").trim());
            None
        }
    }
}

/// Text mode (`--text`): one typed line stands in for an utterance. None at end of input.
fn read_typed() -> Option<String> {
    use std::io::{BufRead, Write};
    print!("you> ");
    let _ = std::io::stdout().flush();
    let mut line = String::new();
    match std::io::stdin().lock().read_line(&mut line) {
        Ok(0) | Err(_) => None,
        Ok(_) => {
            let t = line.trim().to_string();
            println!();
            Some(t)
        }
    }
}

/// Speak updates queued by background jobs (assignment mode). Returns the
/// (tool, args, description) of an update that asks the user yes/no.
/// A spoken announcement that asks yes/no: (tool, args, question, what to run on "no").
type Ask = (String, Value, String, Option<(String, Value)>);

fn speak_announcements(bridge: &ToolBridge, tts: &Tts, last_poll: &mut Instant) -> Option<Ask> {
    if last_poll.elapsed() < Duration::from_secs(2) || tts.is_playing() {
        return None;
    }
    *last_poll = Instant::now();
    let mut pending = None;
    for item in bridge.fetch_announcements() {
        let speech = item.get("speech").and_then(Value::as_str).unwrap_or("");
        if !speech.is_empty() {
            println!("[📣 DEMASCAS]: {speech}");
            tts.enqueue(speech);
        }
        if let Some(tool) = item.get("pending_tool").and_then(Value::as_str).filter(|t| !t.is_empty()) {
            let args = item.get("pending_args").cloned().unwrap_or_else(|| json!({}));
            let decline = item.get("decline_tool").and_then(Value::as_str).filter(|t| !t.is_empty()).map(|t| {
                (t.to_string(), item.get("decline_args").cloned().unwrap_or_else(|| json!({})))
            });
            pending = Some((tool.to_string(), args, speech.to_string(), decline));
        }
    }
    pending
}

fn select_choice(
    sel_lower: &str,
    choices: &[(String, String)],
    ordinals: &[(&str, i32)],
) -> Option<(String, String)> {
    // Strategy 1: ordinal
    for (word, idx) in ordinals {
        if sel_lower.contains(word) {
            let actual = if *idx == -1 { choices.len() as i32 - 1 } else { *idx };
            if actual >= 0 && (actual as usize) < choices.len() {
                return Some(choices[actual as usize].clone());
            }
            break; // matched an ordinal word but out of range → try fuzzy
        }
    }
    // Strategy 2: fuzzy name match
    let mut best_score = 0;
    let mut best: Option<(String, String)> = None;
    for (fname, fpath) in choices {
        let fn_lower = lower(fname);
        let score: usize =
            split_ws(sel_lower).iter().filter(|w| w.len() >= 2 && fn_lower.contains(*w)).map(|w| w.len()).sum();
        if score > best_score {
            best_score = score;
            best = Some((fname.clone(), fpath.clone()));
        }
    }
    if best_score < 3 {
        return None;
    }
    best
}

fn main() {
    let code = run();
    std::process::exit(code);
}

fn run() -> i32 {
    unsafe {
        let handler = on_signal as extern "C" fn(libc::c_int) as *const () as libc::sighandler_t;
        libc::signal(libc::SIGINT, handler);
        libc::signal(libc::SIGTERM, handler);
    }

    // The bundled ALSA (local_portaudio) has no PipeWire plugin: without the system's, PortAudio
    // only sees raw hw: devices that reject 16/24 kHz and TTS falls back to espeak.
    #[cfg(target_os = "linux")]
    if std::env::var_os("ALSA_PLUGIN_DIR").is_none() {
        for d in ["/usr/lib/x86_64-linux-gnu/alsa-lib", "/usr/lib/aarch64-linux-gnu/alsa-lib", "/usr/lib/alsa-lib", "/usr/lib64/alsa-lib"] {
            let p = std::path::Path::new(d);
            if p.join("libasound_module_pcm_pipewire.so").exists() || p.join("libasound_module_pcm_pulse.so").exists() {
                std::env::set_var("ALSA_PLUGIN_DIR", d);
                break;
            }
        }
    }

    // what this daemon really runs (it said "Qwen2.5-3B • cross-platform" long after both stopped being true)
    let model = std::env::var("DEMASCAS_LLM_MODEL").ok().filter(|m| !m.is_empty())
        .unwrap_or_else(|| cfg::LLM_TEXT_MODEL.to_string());
    let stt = std::path::Path::new(cfg::WHISPER_MODEL).file_name().and_then(|f| f.to_str()).unwrap_or("whisper");
    println!("\n╔════════════════════════════════════════════════════╗");
    println!("  DEMASCAS daemon (Rust) · Linux");
    println!("  LLM  {model} (Ollama)");
    println!("  STT  whisper.cpp {stt}");
    println!("  TTS  Kokoro v1.0 (sherpa-onnx)");
    println!("╚════════════════════════════════════════════════════╝\n");

    // ── 1. Connect to the Python tool micro-service ──
    let bridge = ToolBridge::new();
    if !bridge.wait_for_server(10) {
        eprintln!("[FATAL] Tool server unreachable. Start it with:\n  python server/tool_server.py");
        return 1;
    }

    // ── 2. Fetch tool schemas ──
    let schemas = bridge.fetch_tool_schemas();
    println!("[✓] Loaded {} tool schemas", util::json_size(&schemas));

    // ── 3. Init LLM client & verify server ──
    let mut llm = LlmClient::new();
    llm.prewarm();
    llm.load_session();

    // ── 4. Shortcut map ──
    let shortcuts = ShortcutMap::new();

    // ── 5. TTS ──
    let tts = Tts::new();

    // ── 6. Audio engine ──
    // `--text`: typed input instead of the microphone, nothing spoken (testing)
    let text_mode = std::env::args().any(|a| a == "--text");
    let mut audio = AudioEngine::new();
    if !text_mode {
        AudioEngine::list_devices();
    }
    // State file + repairs the troubleshooter asks for + noticing our own failures
    selfmon::spawn(tts.monitor(), text_mode);
    if !text_mode && !audio.start(cfg::INPUT_DEVICE_INDEX) {
        eprintln!("[FATAL] Cannot open microphone.  Check System Settings → Privacy → Microphone.");
        return 1;
    }

    // ── 7. whisper.cpp + Silero VAD + wake-word spotter ──
    let mut whisper = WhisperEngine::new();
    if !whisper.init(cfg::WHISPER_MODEL) {
        eprintln!("[FATAL] Cannot load the Whisper model.  Run:\n  ./scripts/build.sh   (downloads models automatically)");
        return 1;
    }
    whisper.set_prompt(cfg::WHISPER_PROMPT);
    let mut wake_spotter = None;
    if !text_mode {
        audio.enable_vad(cfg::VAD_MODEL);
        wake_spotter = KeywordSpotter::new(cfg::KWS_MODEL_DIR, cfg::KWS_KEYWORDS);
        match &wake_spotter {
            Some(_) => println!("[✓] Wake-word spotter ready"),
            None => println!("[*] Wake word falls back to whisper scanning"),
        }
    }

    println!("\n[*] DEMASCAS is ready and listening.\n");

    // ── State machine ──
    let mut state = State::Listening;
    // No microphone → PipeWire would feed us the speakers; say so and wait for one
    let mut mic_missing = false;
    let mut last_mic_check = Instant::now();
    if !text_mode {
        if let Some(problem) = audio::mic_problem() {
            println!("[🎤 MIC] {problem} — PipeWire's default input is the speaker monitor.");
            println!("        Connect your headset (hands-free profile) or plug in a mic; I'll pick it up.");
            tts.enqueue("I can't hear you: no microphone is connected. Plug one in or connect your headset.");
            mic_missing = true;
            state = State::Sleeping;
        }
    }
    let mut current_command = String::new();
    let cancel_llm = AtomicBool::new(false);
    let mut consecutive_blank = 0;

    // CONFIRMING — pending action for user approval
    let mut pending_tool = String::new();
    let mut pending_args = Value::Null;
    let mut pending_description = String::new();
    // Run on an explicit "no" — a declined routine suggestion is how it learns "not now"
    let mut pending_decline: Option<(String, Value)> = None;

    // CLARIFYING — multi-match file disambiguation
    let mut pending_file_choices: Vec<(String, String)> = Vec::new();
    // the last question and answer, for "are you sure?" (re-checked by a specialist)
    let mut last_exchange: (String, String) = (String::new(), String::new());
    let mut clarifying_goal = String::new();

    let mut last_tts_done = Instant::now().checked_sub(Duration::from_secs(5)).unwrap_or_else(Instant::now);
    let mut last_announce_poll = Instant::now();
    // What a yes/no resumes once the approved tool has run
    let mut resume: Option<Continuation> = None;
    // An unanswered approval (see Missed) and "the user just said run it": answer it with yes
    let mut missed: Option<Missed> = None;
    let mut aliases = load_aliases();
    // The last few exchanges: a screen task gets them so "now write the code for it" keeps the earlier goal
    let mut recent: std::collections::VecDeque<(String, String)> = std::collections::VecDeque::new();
    // When the last screen task started / was talked about — its follow-ups go back to it for a while
    let mut task_at: Option<Instant> = None;
    // When guidance was last given — "that's too vague, be explicit" right after goes back to the advisor
    let mut advice_at: Option<Instant> = None;
    // The last request the understander routed: a correction right after ("no, I meant …") teaches its right route
    let mut last_routed: Option<(String, String)> = None;
    // "Damascus" alone while a question waits: ask again (once)
    let mut confirm_reasked = false;
    // a new request said instead of an answer was already understood — run it as understood, don't ask the model
    // again (it once came back as screen_task, then as tool: the tool loop clicked blindly)
    let mut carry_next: Option<Value> = None;
    // Limits said before the question came ("yes but don't free space" while the check still runs): applied to it
    let mut early_limits: Option<Value> = None;
    // A plan question ("Shall I go ahead?") nobody answered: "go ahead with that plan" right after still starts it
    let mut missed_plan: Option<(Instant, Plan)> = None;
    let mut forced_plan_yes = false;
    // "If I give you permission once, assume it for the whole session" — until DEMASCAS restarts or the user takes
    // it back. Covers what can be undone; never what can't, what needs the password, or sending/submitting.
    let mut session_trust = false;
    let mut forced_yes = false;
    // A plan waiting for the user's reply (PLAN_REPLY state)
    let mut active_plan: Option<Plan> = None;
    if text_mode {
        tts.set_muted(true);
        println!("[*] Text mode — type commands; an empty line is silence, Ctrl-D quits.");
    }

    // Sentence callback — streams each sentence to TTS, filtering leaked
    // JSON tool calls and low-level action chatter.
    let tts_ref = &tts;
    let on_sentence = move |sentence: &str| {
        if sentence.is_empty() {
            return;
        }
        if let Some(kind) = sentence_filter(sentence) {
            println!("[🔊 TTS] ({kind}) {}...", head80(sentence));
            return;
        }
        if !tts_ref.is_muted() {
            println!("[🔊 TTS] {sentence}"); // muted (text mode) prints it in enqueue
        }
        tts_ref.enqueue(sentence);
    };
    let on_sentence: &dyn Fn(&str) = &on_sentence;

    // Call the planner with the live model and tools: plan_call!(b, h => planner::start(&mut plan, &mut b, &mut h))
    macro_rules! plan_call {
        ($b:ident, $h:ident => $e:expr) => {{
            let mut $b = LiveBrain { llm: &mut llm, bridge: &bridge, cancel: &cancel_llm };
            let mut $h = LiveHands { bridge: &bridge, on_sentence, cancel: &cancel_llm };
            $e
        }};
    }
    // Apply what the planner returned to the daemon's state.
    macro_rules! apply_plan {
        ($plan:expr, $ev:expr, $reply:expr) => {{
            match $ev {
                PlanEvent::Done(msg) => $reply = msg,
                PlanEvent::AskConfirm(j) => {
                    pending_tool = v_str(&j, "pending_tool", "").unwrap_or_default();
                    pending_args = j.get("pending_args").cloned().unwrap_or_else(|| json!({}));
                    pending_description = v_str(&j, "confirm_speech", "Should I run it?").unwrap_or_default();
                    on_sentence(&pending_description);
                    resume = Some(Continuation::Plan($plan));
                    state = State::Confirming;
                }
                PlanEvent::AskApproval | PlanEvent::AskDeadEnd | PlanEvent::AskManual => {
                    active_plan = Some($plan);
                    state = State::PlanReply;
                }
            }
        }};
    }

    while running() {
        if text_mode && state == State::Sleeping {
            state = State::Listening; // no microphone to wake from
        }
        selfmon::note_state(match state {
            State::Sleeping => "sleeping",
            State::Listening => "listening",
            State::Processing => "processing",
            State::Confirming => "confirming",
            State::Clarifying => "clarifying",
            State::PlanReply => "plan_reply",
        });
        selfmon::note("stt", "mic_missing", json!(mic_missing));
        // Repairs the troubleshooter asked for (core/doctor/investigate.py → /daemon_actions)
        if selfmon::REOPEN_MIC.swap(false, Ordering::SeqCst) && !text_mode {
            println!("[🩺 SELF] Reopening the microphone");
            audio.stop();
            if !audio.start(cfg::INPUT_DEVICE_INDEX) {
                eprintln!("[!] Couldn't reopen the microphone");
            }
            audio.drain();
        }
        if selfmon::RELOAD_LLM.swap(false, Ordering::SeqCst) {
            println!("[🩺 SELF] Reloading the language model");
            llm.prewarm();
        }
        match state {
            // ────────────────────────────────────────────────────────
            // SLEEPING — scan for speech, wake only on the wake word
            // ────────────────────────────────────────────────────────
            State::Sleeping => {
                if !audio.is_stream_healthy() {
                    println!("[!] Audio stream unhealthy — reinitializing...");
                    audio.reinit_on_wake(cfg::INPUT_DEVICE_INDEX);
                    continue;
                }
                if last_mic_check.elapsed() >= Duration::from_secs(15) {
                    last_mic_check = Instant::now();
                    match (audio::mic_problem(), mic_missing) {
                        (Some(problem), false) => {
                            println!("[🎤 MIC] {problem} — waiting for one.");
                            tts.enqueue("My microphone is gone. Plug one in or connect your headset.");
                            mic_missing = true;
                        }
                        (None, true) => {
                            println!("[🎤 MIC] Microphone found — listening again.");
                            tts.enqueue("Microphone connected. I'm listening.");
                            tts.wait_done();
                            last_tts_done = Instant::now();
                            audio.drain();
                            if let Some(s) = wake_spotter.as_mut() {
                                s.reset();
                            }
                            mic_missing = false;
                        }
                        _ => {}
                    }
                }
                if mic_missing {
                    sleep_ms(500);
                    audio.drain(); // only the speakers — don't listen to ourselves
                    continue;
                }
                if let Some((tool, args, desc, decline)) = speak_announcements(&bridge, &tts, &mut last_announce_poll) {
                    pending_tool = tool;
                    pending_args = args;
                    pending_description = desc;
                    pending_decline = decline;
                    // a background job doing exactly what the user asked, with harmless steps: no second question
                    // … while it's still what was just asked: later (the user went on talking) it asks after all
                    let fresh = pending_args.get("at").and_then(Value::as_u64).is_none_or(|at| now_secs().saturating_sub(at) < 45);
                    if pending_args.get("approved_by_request").and_then(Value::as_bool) == Some(true) {
                        if fresh {
                            forced_yes = true;
                        } else {
                            pending_description = format!("{} Shall I still do that?", pending_description.trim_end());
                            tts.enqueue("Shall I still do that?");
                        }
                    }
                    state = State::Confirming;
                    continue;
                }
                if tts.is_playing() {
                    sleep_ms(100);
                    audio.drain();
                    continue;
                }
                if last_tts_done.elapsed().as_secs_f32() < cfg::TTS_COOLDOWN_SEC {
                    sleep_ms(100);
                    audio.drain();
                    continue;
                }

                let woke = if let Some(spotter) = wake_spotter.as_mut() {
                    sleep_ms(100);
                    spotter.feed(&audio.drain())
                } else {
                    let chunk = audio.capture_chunk(cfg::WAKE_LISTEN_WINDOW);
                    let energy = AudioEngine::rms(&chunk);
                    if chunk.is_empty() || energy < cfg::VAD_ENERGY_THRESHOLD * 0.5 {
                        continue;
                    }
                    let transcript = whisper.transcribe(&chunk);
                    let tl = lower(&transcript);
                    let is_artifact =
                        transcript.is_empty() || tl.contains("blank_audio") || tl.contains("blank audio");
                    if !is_artifact {
                        println!("[👂 heard] \"{transcript}\"  (energy={})", g(energy as f64));
                    }
                    // Only the wake word wakes us — waking on any speech picked up
                    // background chatter and our own TTS bleed.
                    (!is_artifact && is_wake_phrase(&transcript)).then_some(transcript)
                };

                if let Some(heard) = woke {
                    println!("[🔊 WAKE WORD] \"{heard}\"");
                    tts.play_sound("Glass");
                    tts.enqueue("At your service.");
                    tts.wait_done();
                    last_tts_done = Instant::now();
                    sleep_ms(500);
                    audio.drain();
                    state = State::Listening;
                }
            }

            // ────────────────────────────────────────────────────────
            // LISTENING — capture a full spoken command (barge-in aware)
            // ────────────────────────────────────────────────────────
            State::Listening => {
                if let Some((tool, args, desc, decline)) = speak_announcements(&bridge, &tts, &mut last_announce_poll) {
                    pending_tool = tool;
                    pending_args = args;
                    pending_description = desc;
                    pending_decline = decline;
                    // a background job doing exactly what the user asked, with harmless steps: no second question
                    // … while it's still what was just asked: later (the user went on talking) it asks after all
                    let fresh = pending_args.get("at").and_then(Value::as_u64).is_none_or(|at| now_secs().saturating_sub(at) < 45);
                    if pending_args.get("approved_by_request").and_then(Value::as_bool) == Some(true) {
                        if fresh {
                            forced_yes = true;
                        } else {
                            pending_description = format!("{} Shall I still do that?", pending_description.trim_end());
                            tts.enqueue("Shall I still do that?");
                        }
                    }
                    state = State::Confirming;
                    continue;
                }
                if tts.is_playing() {
                    println!("[🟢 LISTENING]  (barge-in armed, threshold={})", g(cfg::BARGE_IN_THRESHOLD as f64));
                    let mut barged_in = false;
                    while tts.is_playing() && running() {
                        sleep_ms(80);
                        let buf = audio.drain();
                        if buf.is_empty() {
                            continue;
                        }
                        let energy = AudioEngine::rms(&buf);
                        if energy >= cfg::BARGE_IN_THRESHOLD {
                            println!("[!] BARGE-IN detected (energy={})", g(energy as f64));
                            tts.interrupt();
                            barged_in = true;
                            break;
                        }
                    }
                    if !barged_in {
                        tts.play_sound("Tink");
                        last_tts_done = Instant::now();
                        sleep_ms(400);
                        audio.drain();
                    }
                }

                println!("[🟢 LISTENING]  (timeout {} s)", g(cfg::FOLLOWUP_TIMEOUT as f64));
                let typed = if text_mode {
                    match read_typed() {
                        Some(t) if t.is_empty() => continue,
                        Some(t) => t,
                        None => break,
                    }
                } else {
                    String::new()
                };
                let utterance = if text_mode { Vec::new() } else { audio.capture_utterance(cfg::FOLLOWUP_TIMEOUT, cfg::SILENCE_DURATION) };

                if !text_mode && utterance.is_empty() {
                    println!("[*] No speech detected — going back to sleep.");
                    tts.enqueue("Standing by.");
                    tts.wait_done();
                    last_tts_done = Instant::now();
                    audio.drain();
                    llm.reset();
                    consecutive_blank = 0;
                    state = State::Sleeping;
                    continue;
                }

                current_command = if text_mode { typed } else { whisper.transcribe(&utterance) };

                if !current_command.is_empty() {
                    let normalized = normalize_transcription(&current_command);
                    if normalized != current_command {
                        println!("[📝 NORMALIZED] \"{current_command}\" → \"{normalized}\"");
                        current_command = normalized;
                    }
                }

                selfmon::note_transcript(current_command.is_empty() || is_hallucination(&current_command));
                if current_command.is_empty() || is_hallucination(&current_command) {
                    if !current_command.is_empty() {
                        println!("[*] Hallucination filtered: \"{current_command}\"");
                    }
                    consecutive_blank += 1;
                    println!("[*] Blank {consecutive_blank}/{}", cfg::MAX_CONSECUTIVE_BLANKS);
                    if consecutive_blank >= cfg::MAX_CONSECUTIVE_BLANKS {
                        println!("[*] Too many blanks — going back to sleep.");
                        tts.enqueue("Standing by.");
                        tts.wait_done();
                        last_tts_done = Instant::now();
                        audio.drain();
                        llm.reset();
                        consecutive_blank = 0;
                        state = State::Sleeping;
                    }
                    continue;
                }

                // "Demascus" alone → acknowledge; "Demascus, open YouTube" → run "open YouTube"
                match strip_wake_prefix(&current_command) {
                    Some(rest) if rest.is_empty() => {
                        println!("[*] Wake word in LISTENING state — acknowledging.");
                        tts.enqueue("I'm here. What can I do for you?");
                        continue;
                    }
                    Some(rest) => {
                        println!("[*] Wake word + command → \"{rest}\"");
                        current_command = rest;
                    }
                    None => {}
                }

                // "from now on, if I say X it means Y" — remembered here, not promised by the model
                if let Some((say, means)) = text::alias_definition(&current_command) {
                    println!("[🔤 ALIAS] \"{say}\" → \"{means}\"");
                    aliases.retain(|(s, _)| *s != say);
                    aliases.push((say.clone(), means.clone()));
                    save_aliases(&aliases);
                    tts.enqueue(&format!("Got it. From now on, \"{say}\" means \"{means}\"."));
                    continue;
                }
                if let Some(means) = text::apply_alias(&current_command, &aliases) {
                    println!("[🔤 ALIAS] \"{current_command}\" → \"{means}\"");
                    current_command = means;
                }

                if text::wants_standby(&current_command) {
                    println!("[*] Dismiss → \"{current_command}\"");
                    tts.interrupt();
                    tts.enqueue("Standing by.");
                    tts.wait_done();
                    last_tts_done = Instant::now();
                    audio.drain();
                    llm.reset();
                    consecutive_blank = 0;
                    state = State::Sleeping;
                    continue;
                }

                consecutive_blank = 0;
                println!("[🗣️  YOU SAID]: \"{current_command}\"");
                state = State::Processing;
            }

            // ────────────────────────────────────────────────────────
            // PROCESSING — route through fast paths or the tool loop
            // ────────────────────────────────────────────────────────
            State::Processing => {
                let mut reply = String::new();
                let mut path_taken: String;
                let mut succeeded = true; // logged to /learn — failures become corrections
                cancel_llm.store(false, Ordering::SeqCst);

                // ── "Session permission": granted / taken back ──
                if let Some(grant) = text::session_permission(&current_command) {
                    session_trust = grant;
                    println!("[🔓 TRUST] session permission {}", if grant { "granted" } else { "taken back" });
                    let say = if grant {
                        "Okay. For the rest of this session I won't ask before things I can undo. I'll still ask \
                         before anything I can't undo, anything that needs your password, and before sending or \
                         submitting anything."
                    } else {
                        "Okay, I'll ask before doing things again."
                    };
                    on_sentence(say);
                    if let Some((at, plan)) = missed_plan.take() {
                        if grant && at.elapsed() < MISSED_HOLD {
                            active_plan = Some(plan); // the plan that was waiting for a yes starts now
                            forced_plan_yes = true;
                            state = State::PlanReply;
                            continue;
                        }
                    }
                    state = State::Listening;
                    continue;
                }
                // ── A plan question went unanswered a moment ago: "go ahead with that plan" starts it ──
                if let Some((at, plan)) = missed_plan.take() {
                    if at.elapsed() < MISSED_HOLD
                        && (text::is_go_ahead(&current_command) || plan_command(&current_command) == Some("continue"))
                    {
                        println!("[🗺️ PLAN] \"{current_command}\" → starting the plan that was waiting for a yes");
                        active_plan = Some(plan);
                        forced_plan_yes = true;
                        state = State::PlanReply;
                        continue;
                    }
                }
                // ── The approval question went unanswered a moment ago: "run it" / "yes, go ahead" answers it ──
                if let Some(m) = missed.take() {
                    if m.at.elapsed() < MISSED_HOLD && (text::is_go_ahead(&current_command)
                        || (matches!(m.resume, Some(Continuation::Plan(_))) && plan_command(&current_command) == Some("continue")))
                    {
                        println!("[⚠️ CONFIRMING] \"{current_command}\" → running what was waiting for approval");
                        pending_tool = m.tool;
                        pending_args = m.args;
                        pending_description = m.desc;
                        resume = m.resume;
                        forced_yes = true;
                        state = State::Confirming;
                        continue;
                    }
                    // something else: the held step is dropped, and a plan waiting on it stops here
                    if let Some(Continuation::Plan(mut plan)) = m.resume {
                        plan_call!(b, h => planner::on_confirm_result(&mut plan, None, &mut b, &mut h));
                    }
                }

                // ── Continuation: a selection among pending file choices ──
                if !pending_file_choices.is_empty() {
                    let cl = lower(&current_command);
                    const SELECTION_WORDS: &[&str] = &[
                        "first", "second", "third", "fourth", "fifth",
                        "1st", "2nd", "3rd", "4th", "5th",
                        "one", "two", "three", "four", "five",
                        "number", "that one", "the one", "open it",
                        "yes", "last",
                    ];
                    let mut is_selection = SELECTION_WORDS.iter().any(|w| cl.contains(w));
                    if !is_selection {
                        is_selection = pending_file_choices.iter().any(|(fname, _)| {
                            let fl = lower(fname);
                            split_ws(&cl).iter().any(|w| w.len() >= 3 && fl.contains(*w))
                        });
                    }
                    let mut goto_normal = false;
                    if is_selection {
                        println!("[🔄 CONTINUATION] Routing to CLARIFYING for selection.");
                        state = State::Clarifying;
                        const ORDINALS: &[(&str, i32)] = &[
                            ("first", 0), ("1st", 0), ("one", 0), ("number 1", 0),
                            ("second", 1), ("2nd", 1), ("two", 1), ("number 2", 1),
                            ("third", 2), ("3rd", 2), ("three", 2), ("number 3", 2),
                            ("fourth", 3), ("4th", 3), ("four", 3),
                            ("fifth", 4), ("5th", 4), ("five", 4),
                            ("last", -1),
                        ];
                        match select_choice(&cl, &pending_file_choices, ORDINALS) {
                            Some((chosen_name, chosen_path)) => {
                                println!("[🔄 CONTINUATION] Selected: {chosen_name}");
                                let result = bridge.execute("open_file", &json!({"file_path": chosen_path}));
                                println!("[TOOL RESULT] {result}");
                                on_sentence(&format!("Opening {chosen_name}."));
                            }
                            None => {
                                tts.enqueue("I couldn't match that. Let me process your full command.");
                                tts.wait_done();
                                last_tts_done = Instant::now();
                                pending_file_choices.clear();
                                clarifying_goal.clear();
                                goto_normal = true; // C++: goto normal_processing
                            }
                        }
                        if !goto_normal {
                            pending_file_choices.clear();
                            clarifying_goal.clear();
                            state = State::Listening;
                            continue;
                        }
                    } else {
                        pending_file_choices.clear();
                        clarifying_goal.clear();
                    }
                }

                // normal_processing:

                // PATH 1: Shortcut fast-path
                // Tab and media requests have their own paths — a shortcut must not grab them
                let shortcut = if tab_command(&current_command).is_some() || media_command(&current_command).is_some() {
                    None
                } else {
                    shortcuts.match_shortcut(&current_command)
                };
                let url_guard = || {
                    let cl = lower(&current_command);
                    const QUESTION_ABOUT_URL: &[&str] = &[
                        "why did you open", "why did you go to", "why are you on",
                        "what is", "what's", "close", "stop", "don't open",
                        "i didn't want", "i didn't ask", "go back",
                        "why did you", "i said", "that's wrong",
                        "why is", "who told you",
                    ];
                    if QUESTION_ABOUT_URL.iter().any(|q| cl.contains(q)) {
                        return false;
                    }
                    shortcuts.extract_url(&current_command).is_some()
                };

                // PATH 0.4: "what's the plan" / "continue the plan" / "cancel the plan"
                let mut force_tools = false;
                let mut force_react = false; // straight to the tool loop (deep intent returned JSON, not a plan)

                // ── Understand first (core/understand.py): anything but a short unqualified command is read by the
                // everyday model, which picks the route, its arguments and the user's limits. The keyword rules
                // below only run for reflexes — or when understanding fails (a big model holds the GPU, a timeout).
                let mut understood: Option<Value> = carry_next.take();
                if let Some(u) = &understood {
                    println!("[🧭 UNDERSTOOD] {} {} (from the answer to the question)",
                             u["route"].as_str().unwrap_or(""), prefix(&u["args"].to_string(), 140));
                }
                // A reflex is a short, unqualified command that a keyword rule KNOWS ("pause", "open youtube", "undo
                // that"). A short sentence no rule knows ("yes" to an offer, "look for unread messages there",
                // "alright") used to go to the no-tools fast path by default — it lost the conversation and guessed.
                let known = media_command(&current_command).is_some() || undo_command(&current_command).is_some()
                    || plan_command(&current_command).is_some() || tab_command(&current_command).is_some()
                    || shortcut.is_some() || url_guard()
                    || shortcuts.extract_app_open(&current_command).is_some()
                    || shortcuts.extract_app_close(&current_command).is_some()
                    || try_macro(&current_command).is_some() || doctor_command(&current_command).is_some()
                    || trouble_command(&current_command).is_some() || specialist_command(&current_command).is_some()
                    || assignment_command(&current_command).is_some() || howto_request(&current_command).is_some();
                // "how's the task going", "tell me about the progress" while a task runs: its state answers, at once,
                // whatever the length (the model is busy with that very task)
                let task_status = matches!(text::screen_task_command(&current_command,
                                                                     task_at.is_some_and(|t| t.elapsed() < TASK_RECENT)),
                                           Some(TaskCmd::Status));
                let reflex = (text::is_reflex(&current_command) && known) || task_status;
                if understood.is_none() && !reflex && bridge.slot_busy_speech().is_empty() {
                    let mut hints: Vec<&str> = Vec::new();
                    if doctor_command(&current_command).is_some() { hints.push("doctor_check/doctor_fix"); }
                    if trouble_command(&current_command).is_some() { hints.push("troubleshoot"); }
                    if text::chat_command(&current_command, true).is_some() { hints.push("open_chat"); }
                    if text::advice_request(&current_command, false) { hints.push("advise"); }
                    if text::screen_task_command(&current_command, false).is_some() { hints.push("screen_task"); }
                    if assignment_command(&current_command).is_some() { hints.push("assignment"); }
                    if specialist_command(&current_command).is_some() { hints.push("specialist"); }
                    if howto_request(&current_command).is_some() { hints.push("howto"); }
                    if shortcuts.is_simple_question(&current_command) { hints.push("chat"); }
                    if llm.is_multi_step_command(&current_command) { hints.push("plan"); }
                    let context = json!(recent.iter().map(|(u, r)| json!([u, r])).collect::<Vec<_>>()).to_string();
                    let res = bridge.execute("understand",
                                             &json!({"text": current_command, "context": context, "hints": hints.join(",")}));
                    understood = serde_json::from_str::<Value>(&res)
                        .ok()
                        .filter(|u| u.get("route").and_then(Value::as_str).is_some());
                    match &understood {
                        Some(u) => {
                            let route = u["route"].as_str().unwrap_or("");
                            println!("[🧭 UNDERSTOOD] {route} {} ({} ms)", prefix(&u["args"].to_string(), 140),
                                     u.get("ms").and_then(Value::as_u64).unwrap_or(0));
                            // "no, I meant only the updates" — the sentence before should have gone here
                            if text::is_correction(&current_command) {
                                if let Some((prev, _)) = &last_routed {
                                    bridge.execute("routing_feedback", &json!({"text": prev, "route": route,
                                                                               "args": u["args"].to_string(), "corrected": true}));
                                }
                            }
                            last_routed = Some((current_command.clone(), route.to_string()));
                        }
                        None => println!("[🧭 UNDERSTOOD] — falling back to the keyword rules ({})", res.trim()),
                    }
                }
                let rules_ok = understood.is_none();
                let u_route = understood.as_ref().and_then(|u| u.get("route")).and_then(Value::as_str).unwrap_or("").to_string();
                let u_args = understood.as_ref().and_then(|u| u.get("args")).cloned().unwrap_or_else(|| json!({}));
                let u_str = |k: &str| understood.as_ref().and_then(|u| u.get(k)).and_then(Value::as_str).unwrap_or("").to_string();
                let a_str = |k: &str| u_args.get(k).and_then(Value::as_str).unwrap_or("").to_string();
                let a_list = |k: &str| u_args.get(k).and_then(Value::as_array)
                    .map(|a| a.iter().filter_map(Value::as_str).collect::<Vec<_>>().join(","))
                    .unwrap_or_default();
                loop {
                    if let Some(cmd) = plan_command(&current_command) {
                        path_taken = "plan".into();
                        match (cmd, load_current_plan()) {
                            (_, None) => {
                                reply = "There's no plan in progress.".into();
                                on_sentence(&reply);
                            }
                            ("status", Some(p)) => {
                                reply = planner::status_speech(&p);
                                on_sentence(&reply);
                            }
                            ("cancel", Some(_)) => {
                                let mut hands = LiveHands { bridge: &bridge, on_sentence, cancel: &cancel_llm };
                                planner::Hands::persist(&mut hands, None);
                                reply = "Okay, I cancelled the plan.".into();
                                on_sentence(&reply);
                            }
                            (_, Some(mut p)) => {
                                on_sentence("Continuing the plan.");
                                let ev = plan_call!(b, h => planner::run(&mut p, &mut b, &mut h));
                                apply_plan!(p, ev, reply);
                            }
                        }
                    }
                    // PATH 0.3: Media — pause / resume / skip (MPRIS) and "play <song>" on YouTube, no LLM
                    else if let Some(m) = media_command(&current_command) {
                        path_taken = "media".into();
                        println!("[🎵 MEDIA] {m:?}");
                        let result = match &m {
                            MediaCmd::Control(action) => bridge.execute("media_control", &json!({"action": action})),
                            MediaCmd::PlaySong(q) => {
                                let found = bridge.execute("web_youtube_search", &json!({"query": q}));
                                if is_tool_error(&found) { found } else { bridge.execute("web_youtube_play_first", &json!({})) }
                            }
                        };
                        println!("[TOOL RESULT] {result}");
                        let msg = extract_message_repr(&result, &result);
                        reply = if is_tool_error(&msg) {
                            succeeded = false;
                            spoken_failure(&msg)
                        } else if let MediaCmd::PlaySong(q) = &m {
                            // "playing: Enna Sona | @ARRahman | OK Jaanu" → "Playing Enna Sona."
                            let title = msg.strip_prefix("playing: ").map(|t| t.split(" | ").next().unwrap_or(t).to_string());
                            format!("Playing {}.", title.unwrap_or_else(|| q.clone()))
                        } else {
                            msg
                        };
                        on_sentence(&reply);
                    }
                    // PATH 0.35: Undo — "undo that", "undo the plan", "what did you change today" (core/safety)
                    else if let Some(cmd) = undo_command(&current_command) {
                        path_taken = "undo".into();
                        println!("[🛟 UNDO] {cmd:?}");
                        let (tool, args) = match &cmd {
                            UndoCmd::That => ("undo_change", json!({"which": "last", "recent_only": true})),
                            UndoCmd::Last => ("undo_change", json!({"which": "last"})),
                            UndoCmd::Plan => ("undo_plan", json!({})),
                            UndoCmd::Since(w) => ("undo_since", json!({"when": w})),
                            UndoCmd::List(w) => ("list_changes", json!({"since": w})),
                        };
                        let res = bridge.execute(tool, &args);
                        println!("[TOOL RESULT] {res}");
                        if res.contains("NOTHING_RECENT") {
                            // nothing of ours to undo: "undo that" is the app's own undo
                            let r = bridge.execute("press_keyboard_shortcut", &json!({"keys": "ctrl+z"}));
                            reply = if is_tool_error(&r) { spoken_failure(&r) } else { "Undone.".into() };
                        } else {
                            reply = if is_tool_error(&res) {
                                succeeded = false;
                                res.trim_start_matches("[-]").trim().to_string()
                            } else {
                                res
                            };
                        }
                        on_sentence(&reply);
                    }
                    // PATH 0.37: what the understander decided. A single tool action ("tool") falls through to the
                    // tool loop below (the keyword rules are off for this request).
                    else if !u_route.is_empty() && u_route != "tool" {
                        path_taken = format!("u:{u_route}");
                        let context = json!(recent.iter().map(|(u, r)| json!([u, r])).collect::<Vec<_>>()).to_string();
                        let clarify = u_str("clarify");
                        // a route that is one tool call: (tool, args); the rest are handled in place
                        let mut call: Option<(&str, Value)> = None;
                        if !clarify.is_empty() {
                            reply = clarify;
                            on_sentence(&reply);
                        } else {
                            match u_route.as_str() {
                                // an answer, but no question is waiting (the check that will ask is still running)
                                "answer_pending" => {
                                    let changes = u_args.get("changes").cloned().filter(|c| c.as_object().is_some_and(|o| !o.is_empty()));
                                    reply = match (changes, u_args["answer"].as_str()) {
                                        (Some(c), Some("yes")) => {
                                            let what = c.to_string();
                                            early_limits = Some(c);
                                            println!("[🧭 UNDERSTOOD] limits kept for the next question: {what}");
                                            "Okay. When I offer the fixes, I'll keep to that.".to_string()
                                        }
                                        _ => "There's nothing waiting for an answer right now.".to_string(),
                                    };
                                    on_sentence(&reply);
                                }
                                "chat" => {
                                    let say = u_str("say");
                                    if !say.is_empty() {
                                        on_sentence(&say);
                                        reply = say;
                                    } else {
                                        reply = llm.fast_chat_streaming(&current_command, on_sentence, &cancel_llm);
                                    }
                                }
                                "ignore" => reply.clear(),
                                "standby" => {
                                    tts.enqueue("Standing by.");
                                    state = State::Sleeping;
                                }
                                "doctor_check" => {
                                    let deep = u_args.get("deep").and_then(Value::as_bool).unwrap_or(false);
                                    call = Some(("system_check", json!({"depth": if deep { "deep" } else { "quick" }})));
                                }
                                "doctor_report" => call = Some(("doctor_report", json!({}))),
                                "doctor_fix" | "updates_install" => {
                                    let (tool, args) = if u_route == "doctor_fix" {
                                        let all = u_args.get("all").and_then(Value::as_bool).unwrap_or(false);
                                        ("doctor_fix", json!({"which": if all { "all" } else { "safe" },
                                                              "exclude": a_list("exclude"), "only": a_list("only")}))
                                    } else {
                                        ("updates_install", json!({"security_only": u_args.get("security_only")
                                            .and_then(Value::as_bool).unwrap_or(false)}))
                                    };
                                    if let Some(mut plan) = steps_plan(&bridge, tool, &args, on_sentence) {
                                        let ev = plan_call!(b, h => planner::start(&mut plan, &mut b, &mut h));
                                        apply_plan!(plan, ev, reply);
                                    }
                                }
                                "updates_check" => call = Some(("updates_check", json!({}))),
                                "troubleshoot" => {
                                    let sym = a_str("symptom");
                                    call = Some(("troubleshoot", json!({"symptom": if sym.is_empty() { current_command.clone() } else { sym }})));
                                }
                                "screen_task" | "assignment" => {
                                    task_at = Some(Instant::now());
                                    call = Some(("do_screen_task", json!({"instructions": current_command, "context": context})));
                                }
                                "open_chat" => {
                                    let app = a_str("app");
                                    call = Some(("open_chat", json!({"name": a_str("name"), "context": context,
                                                                     "app": if app.is_empty() { "whatsapp".into() } else { app }})));
                                }
                                "advise" => {
                                    advice_at = Some(Instant::now());
                                    call = Some(("advise", json!({"question": current_command, "context": context})));
                                }
                                "specialist" => {
                                    let task = a_str("task");
                                    call = Some(("ask_specialist", json!({"task": if task.is_empty() { current_command.clone() } else { task }})));
                                }
                                "open" => {
                                    let target = a_str("target");
                                    let name = if target.is_empty() { current_command.clone() } else { target };
                                    let res = bridge.execute("ensure_open", &json!({"name": name}));
                                    if res.contains("couldn't find") {
                                        // no app, tab or site by that name: it's probably something ON the screen
                                        // ("open the problem number two on that tab") — read the screen and do it
                                        println!("[🧭 OPEN] nothing called '{name}' — looking for it on the screen");
                                        task_at = Some(Instant::now());
                                        call = Some(("do_screen_task", json!({"instructions": current_command, "context": context})));
                                    } else {
                                        reply = res.trim_start_matches("[-]").trim().to_string();
                                        succeeded = !is_tool_error(&res);
                                        on_sentence(&reply);
                                    }
                                }
                                "media" => {
                                    let song = a_str("song");
                                    if song.is_empty() {
                                        let action = a_str("action");
                                        call = Some(("media_control", json!({"action": if action.is_empty() { "toggle".into() } else { action }})));
                                    } else {
                                        let found = bridge.execute("web_youtube_search", &json!({"query": song}));
                                        let res = if is_tool_error(&found) { found } else { bridge.execute("web_youtube_play_first", &json!({})) };
                                        reply = if is_tool_error(&res) { succeeded = false; spoken_failure(&res) } else { format!("Playing {song}.") };
                                        on_sentence(&reply);
                                    }
                                }
                                "undo" => call = Some(("undo_change", json!({"which": "last"}))),
                                "howto" => {
                                    let task = a_str("task");
                                    on_sentence("Let me look that up.");
                                    let task = if task.is_empty() { current_command.clone() } else { task };
                                    if let Some(mut plan) = lookup_plan(&task, &bridge, on_sentence) {
                                        let ev = plan_call!(b, h => planner::start(&mut plan, &mut b, &mut h));
                                        apply_plan!(plan, ev, reply);
                                    }
                                }
                                _ => {
                                    // "plan" (and anything unexpected): a proper plan by the planner's 9B brain
                                    let mut plan = plan_call!(b, h => planner::draft(&current_command, &mut b, &mut h));
                                    let ev = plan_call!(b, h => planner::start(&mut plan, &mut b, &mut h));
                                    apply_plan!(plan, ev, reply);
                                }
                            }
                        }
                        if let Some((tool, args)) = call {
                            let res = bridge.execute(tool, &args);
                            println!("[TOOL RESULT] {}", prefix(&res, 400));
                            let j = serde_json::from_str::<Value>(&res).ok();
                            if let Some(j) = j.filter(|j| j.get("status").and_then(Value::as_str) == Some("pending_confirmation")) {
                                // "There are 177 updates … want me to install them?"
                                pending_tool = v_str(&j, "pending_tool", "").unwrap_or_default();
                                pending_args = j.get("pending_args").cloned().unwrap_or_else(|| json!({}));
                                pending_description = v_str(&j, "confirm_speech", "Should I go ahead?").unwrap_or_default();
                                on_sentence(&pending_description);
                                state = State::Confirming;
                            } else {
                                reply = if is_tool_error(&res) {
                                    succeeded = false;
                                    res.trim_start_matches("[-]").trim().to_string()
                                } else {
                                    extract_message_repr(&res, &res)
                                };
                                on_sentence(&reply);
                            }
                        }
                        if succeeded && !matches!(u_route.as_str(), "ignore" | "chat" | "answer_pending") {
                            bridge.execute("routing_feedback", &json!({"text": current_command, "route": u_route,
                                                                       "args": u_args.to_string()}));
                        }
                    }
                    // PATH 0.4: System doctor — "check my system", "scan for viruses", "fix the problems"
                    else if let Some(cmd) = doctor_command(&current_command).filter(|_| rules_ok) {
                        path_taken = "doctor".into();
                        println!("[🩺 DOCTOR] {cmd:?}");
                        if let DoctorCmd::Fix(all) = cmd {
                            if let Some(mut plan) = doctor_plan(&bridge, if all { "all" } else { "safe" }, on_sentence) {
                                let ev = plan_call!(b, h => planner::start(&mut plan, &mut b, &mut h));
                                apply_plan!(plan, ev, reply);
                            }
                        } else {
                            let (tool, args) = match cmd {
                                DoctorCmd::Quick => ("system_check", json!({"depth": "quick"})),
                                DoctorCmd::Deep => ("system_check", json!({"depth": "deep"})),
                                DoctorCmd::Status => ("doctor_status", json!({})),
                                DoctorCmd::Report => ("doctor_report", json!({})),
                                DoctorCmd::Cancel => ("doctor_cancel", json!({})),
                                DoctorCmd::Fix(_) => unreachable!(),
                            };
                            let res = bridge.execute(tool, &args);
                            println!("[TOOL RESULT] {res}");
                            reply = if is_tool_error(&res) {
                                succeeded = false;
                                res.trim_start_matches("[-]").trim().to_string()
                            } else {
                                res
                            };
                            on_sentence(&reply);
                        }
                    }
                    // PATH 0.45: Troubleshooter — "my wifi keeps dropping", "you stopped talking"
                    else if let Some(cmd) = trouble_command(&current_command).filter(|_| rules_ok) {
                        path_taken = "troubleshoot".into();
                        println!("[🩺 TROUBLE] {cmd:?}");
                        let (tool, args) = match &cmd {
                            TroubleCmd::Investigate(s) => ("troubleshoot", json!({"symptom": s})),
                            TroubleCmd::Status => ("troubleshoot_status", json!({})),
                            TroubleCmd::Cancel => ("troubleshoot_cancel", json!({})),
                            TroubleCmd::ForgetFix => ("forget_fix", json!({"what": ""})),
                        };
                        let res = bridge.execute(tool, &args);
                        println!("[TOOL RESULT] {res}");
                        reply = if is_tool_error(&res) {
                            succeeded = false;
                            res.trim_start_matches("[-]").trim().to_string()
                        } else {
                            res
                        };
                        on_sentence(&reply);
                    }
                    // PATH 0.46: Chats — "open Rohan's chat on WhatsApp", "open that chat"
                    else if let Some((name, app)) = text::chat_command(
                        &current_command,
                        recent.iter().any(|(_, r)| lower(r).contains("chat")),
                    ).filter(|_| rules_ok) {
                        path_taken = "chat".into();
                        let context = json!(recent.iter().map(|(u, r)| json!([u, r])).collect::<Vec<_>>()).to_string();
                        println!("[💬 CHAT] open_chat name={name:?} app={app}");
                        let result = bridge.execute("open_chat", &json!({"name": name, "app": app, "context": context}));
                        println!("[TOOL RESULT] {result}");
                        reply = if is_tool_error(&result) {
                            succeeded = false;
                            result.trim_start_matches("[-]").trim().to_string()
                        } else {
                            result
                        };
                        on_sentence(&reply);
                    }
                    // PATH 0.47: Guidance — one thought-through answer by the 9B (background), not tool steps
                    else if rules_ok && text::advice_request(&current_command, advice_at.is_some_and(|t| t.elapsed() < TASK_RECENT)) {
                        path_taken = "advice".into();
                        advice_at = Some(Instant::now());
                        let context = json!(recent.iter().map(|(u, r)| json!([u, r])).collect::<Vec<_>>()).to_string();
                        println!("[🧑‍🏫 ADVICE] → advise");
                        let result = bridge.execute("advise", &json!({"question": current_command, "context": context}));
                        reply = result.trim_start_matches("[-]").trim().to_string();
                        on_sentence(&reply);
                    }
                    // PATH 0.48: Screen tasks — read everything on screen, understand the demand, do it, keep the goal
                    else if let Some(cmd) = text::screen_task_command(
                        &current_command,
                        task_at.is_some_and(|t| t.elapsed() < TASK_RECENT),
                    ).filter(|_| rules_ok) {
                        path_taken = "screen_task".into();
                        let context = json!(recent.iter().map(|(u, r)| json!([u, r])).collect::<Vec<_>>()).to_string();
                        let (tool, args) = match cmd {
                            TaskCmd::Start => ("do_screen_task", json!({"instructions": current_command, "context": context})),
                            TaskCmd::FollowUp => ("task_followup", json!({"text": current_command, "context": context})),
                            TaskCmd::Continue => ("continue_screen_task", json!({})),
                            TaskCmd::Status => ("screen_task_status", json!({})),
                            TaskCmd::Cancel => ("cancel_screen_task", json!({})),
                        };
                        if matches!(cmd, TaskCmd::Start | TaskCmd::FollowUp | TaskCmd::Continue) {
                            task_at = Some(Instant::now());
                        }
                        println!("[🖥️ TASK] {cmd:?} → {tool}");
                        let result = bridge.execute(tool, &args);
                        println!("[TOOL RESULT] {result}");
                        reply = result.trim_start_matches("[-]").trim().to_string();
                        on_sentence(&reply);
                    }
                    // PATH 0.5: Assignment mode — deterministic, the job runs in the tool server (as a screen task:
                    // it reads the page, and the windows the user names, then delegates to the assignment coder)
                    else if let Some(cmd) = assignment_command(&current_command).filter(|_| rules_ok) {
                        path_taken = "assignment".into();
                        let context = json!(recent.iter().map(|(u, r)| json!([u, r])).collect::<Vec<_>>()).to_string();
                        if cmd == AssignmentCmd::Start {
                            task_at = Some(Instant::now());
                        }
                        let (tool, args) = match cmd {
                            AssignmentCmd::Start => ("do_screen_task", json!({"instructions": current_command, "context": context})),
                            AssignmentCmd::Submit => ("assignment_submit", json!({})),
                            AssignmentCmd::Cancel => ("cancel_assignment", json!({})),
                            AssignmentCmd::Status => ("assignment_status", json!({})),
                        };
                        println!("[📝 ASSIGNMENT] {cmd:?} → {tool}");
                        let result = bridge.execute(tool, &args);
                        println!("[TOOL RESULT] {result}");
                        let spoken = result.trim_start_matches("[-]").trim().to_string();
                        on_sentence(&spoken);
                        reply = spoken;
                    }
                    // PATH 0.55: Specialists — design work and hard thinking go to a bigger model, checked by real tools
                    else if let Some(cmd) = specialist_command(&current_command).filter(|_| rules_ok) {
                        path_taken = "specialist".into();
                        println!("[🧠 SPECIALIST] {cmd:?}");
                        let (tool, args) = match &cmd {
                            SpecialistCmd::Start(t) => ("ask_specialist", json!({"task": t})),
                            SpecialistCmd::Status => ("specialist_status", json!({})),
                            SpecialistCmd::Cancel => ("cancel_specialist", json!({})),
                            SpecialistCmd::NextSteps => ("specialist_next_steps", json!({})),
                            SpecialistCmd::Working => ("specialist_result", json!({"what": "working"})),
                            SpecialistCmd::Skills => ("list_skills", json!({})),
                            SpecialistCmd::DiskUsage => ("skills_disk_usage", json!({})),
                            SpecialistCmd::ThinkHarder => {
                                let (q, a) = &last_exchange;
                                let task = if q.is_empty() {
                                    String::new()
                                } else {
                                    format!("{q}\n\n(My quick answer was: \"{}\". Check it carefully: is it right? \
                                             If not, give the correct answer.)", prefix(a, 600))
                                };
                                ("ask_specialist", json!({"task": task, "pack": "reason"}))
                            }
                        };
                        let res = if matches!(cmd, SpecialistCmd::ThinkHarder) && last_exchange.0.is_empty() {
                            "There's nothing for me to double-check yet.".to_string()
                        } else {
                            bridge.execute(tool, &args)
                        };
                        println!("[TOOL RESULT] {}", prefix(&res, 600));
                        let j = serde_json::from_str::<Value>(&res).ok();
                        let ask = j.as_ref().filter(|j| j.get("status").and_then(Value::as_str) == Some("pending_confirmation"));
                        let steps = j.as_ref().and_then(|j| j.get("steps").and_then(Value::as_array).filter(|a| !a.is_empty()));
                        if let Some(j) = ask {
                            pending_tool = v_str(j, "pending_tool", "").unwrap_or_default();
                            pending_args = j.get("pending_args").cloned().unwrap_or_else(|| json!({}));
                            pending_description = v_str(j, "confirm_speech", "Should I go ahead?").unwrap_or_default();
                            on_sentence(&pending_description);
                            state = State::Confirming;
                        } else if let (SpecialistCmd::NextSteps, Some(steps)) = (&cmd, steps) {
                            let j = j.as_ref().unwrap();
                            let id = v_str(j, "job_id", "").unwrap_or_default();
                            let goal = v_str(j, "task", "the next steps").unwrap_or_default();
                            let mut plan = planner::from_steps(&goal, Source::Specialist(id), steps, now_secs());
                            let ev = plan_call!(b, h => planner::start(&mut plan, &mut b, &mut h));
                            apply_plan!(plan, ev, reply);
                        } else {
                            reply = if is_tool_error(&res) {
                                succeeded = false;
                                res.trim_start_matches("[-]").trim_start_matches("[?]").trim().to_string()
                            } else if matches!(cmd, SpecialistCmd::Working) {
                                // the working can be long: say the answer, the rest is on screen / in the report
                                res.split("\n\nWorking:").next().unwrap_or(&res).to_string()
                            } else {
                                res
                            };
                            on_sentence(&reply);
                        }
                    }
                    // PATH 0.6: "look up how to X (and do it)"
                    else if let Some(task) = howto_request(&current_command).filter(|_| rules_ok) {
                        path_taken = "howto".into();
                        on_sentence("Let me look that up.");
                        if let Some(mut plan) = lookup_plan(&task, &bridge, on_sentence) {
                            let ev = plan_call!(b, h => planner::start(&mut plan, &mut b, &mut h));
                            apply_plan!(plan, ev, reply);
                        }
                    } else if let Some(keys) = shortcut.clone().filter(|_| rules_ok) {
                        path_taken = "shortcut".into();
                        println!("[⚡ SHORTCUT] {current_command} → {keys}");
                        let result = bridge.execute("press_keyboard_shortcut", &json!({"keys": keys}));
                        // The keys are the answer — no LLM call (it used to say "Let me handle that")
                        reply = if is_tool_error(&result) {
                            succeeded = false;
                            spoken_failure(&result)
                        } else {
                            "Done.".into()
                        };
                        on_sentence(&reply);
                    }
                    // PATH 1.9: tab questions — counted and closed over CDP, no LLM
                    else if let Some(cmd) = tab_command(&current_command) {
                        path_taken = "tabs".into();
                        let tool = match cmd {
                            TabCmd::Summary => "browser_tab_summary",
                            TabCmd::CloseDuplicates => "browser_close_duplicate_tabs",
                        };
                        println!("[🗂️ TABS] {tool}");
                        let result = bridge.execute(tool, &json!({}));
                        println!("[TOOL RESULT] {result}");
                        let ask = serde_json::from_str::<Value>(&result)
                            .ok()
                            .filter(|j| j.get("status").and_then(Value::as_str) == Some("pending_confirmation"));
                        if let Some(j) = ask {
                            pending_tool = v_str(&j, "pending_tool", "").unwrap_or_default();
                            pending_args = j.get("pending_args").cloned().unwrap_or_else(|| json!({}));
                            pending_description = v_str(&j, "confirm_speech", "Should I go ahead?").unwrap_or_default();
                            on_sentence(&pending_description);
                            state = State::Confirming;
                        } else {
                            let msg = extract_message_repr(&result, &result);
                            reply = if is_tool_error(&msg) {
                                succeeded = false;
                                spoken_failure(&msg)
                            } else {
                                msg
                            };
                            on_sentence(&reply);
                        }
                    }
                    // PATH 1.5: URL detection
                    else if rules_ok && url_guard() {
                        let url_match = shortcuts.extract_url(&current_command).unwrap();
                        path_taken = "url".into();
                        if url_match.browser.is_empty() {
                            println!("[🌐 URL PATH] {}", url_match.url);
                        } else {
                            println!("[🌐 URL PATH] {} ({})", url_match.url, url_match.browser);
                        }
                        let mut url_args = json!({"url": url_match.url});
                        if !url_match.browser.is_empty() {
                            url_args["browser"] = json!(url_match.browser);
                        }
                        let result = bridge.execute("open_url", &url_args);
                        println!("[TOOL RESULT] {result}");

                        let domain = url_match.url.strip_prefix("https://").unwrap_or(&url_match.url);
                        let mut confirm = format!("Opening {domain}");
                        if !url_match.browser.is_empty() {
                            confirm.push_str(&format!(" in {}", url_match.browser));
                        }
                        confirm.push('.');
                        if is_tool_error(&result) {
                            succeeded = false;
                            confirm = spoken_failure(&result);
                        }
                        on_sentence(&confirm);
                        reply = confirm;
                    }
                    // PATH 1.6: App open
                    else if let Some(app_open) = shortcuts.extract_app_open(&current_command).filter(|_| rules_ok) {
                        path_taken = "app_open".into();
                        println!("[🚀 APP OPEN] {}", app_open.app_name);
                        let result = bridge.execute("open_application", &json!({"app_name": app_open.app_name}));
                        println!("[TOOL RESULT] {result}");
                        let confirm = if is_tool_error(&result) {
                            succeeded = false;
                            spoken_failure(&result)
                        } else if result.contains("already") {
                            format!("{} is already open.", app_open.app_name)
                        } else {
                            format!("Opening {}.", app_open.app_name)
                        };
                        on_sentence(&confirm);
                        reply = confirm;
                    }
                    // PATH 1.7: App close
                    else if let Some(app_close) = shortcuts.extract_app_close(&current_command).filter(|_| rules_ok) {
                        path_taken = "app_close".into();
                        println!("[🛑 APP CLOSE] {}", app_close.app_name);
                        let result = bridge.execute("quit_application", &json!({"app_name": app_close.app_name}));
                        println!("[TOOL RESULT] {result}");
                        let confirm = if result.contains("not running") {
                            format!("{} isn't open.", app_close.app_name)
                        } else if is_tool_error(&result) {
                            succeeded = false;
                            spoken_failure(&result)
                        } else {
                            format!("Closing {}.", app_close.app_name)
                        };
                        on_sentence(&confirm);
                        reply = confirm;
                    }
                    // PATH 1.8: Macros
                    else if let Some(m) = try_macro(&current_command).filter(|_| rules_ok) {
                        path_taken = "macro".into();
                        println!("[📦 MACRO] {}", m.description);
                        for step in &m.steps {
                            match serde_json::from_str::<Value>(&step.args_json) {
                                Ok(args) => {
                                    let result = bridge.execute(&step.tool, &args);
                                    println!("[MACRO STEP] {} → {result}", step.tool);
                                }
                                Err(e) => eprintln!("[!] Macro step failed: {e}"),
                            }
                            if step.delay_ms > 0 {
                                sleep_ms(step.delay_ms);
                            }
                        }
                        on_sentence(&m.description);
                        reply = m.description.clone();
                    }
                    // Busy gate: a big model holds the GPU (a specialist job or an investigation) — Ollama would
                    // queue this behind it for minutes. Everything above (shortcuts, media, apps, undo) still works.
                    else if let Some(msg) = Some(bridge.slot_busy_speech()).filter(|m| !m.is_empty()) {
                        path_taken = "busy".into();
                        println!("[🧠 SLOT] busy — not calling the LLM");
                        reply = msg;
                        on_sentence(&reply);
                    }
                    // PATH 2: Simple question
                    else if rules_ok && !force_tools && shortcuts.is_simple_question(&current_command) {
                        path_taken = "fast".into();
                        println!("[⚡ FAST PATH] Simple question — streaming.");
                        // Nothing that pretends to act (or says it can't) is spoken: stop and use the tool path
                        let overreach = std::cell::Cell::new(false);
                        let guarded = |s: &str| {
                            if overreach.get() {
                                return;
                            }
                            if text::fast_reply_overreach(s) {
                                println!("[↪️ REROUTE] fast path overreached: \"{}\"", head80(s.trim()));
                                overreach.set(true);
                                cancel_llm.store(true, Ordering::SeqCst);
                                return;
                            }
                            on_sentence(s);
                        };
                        reply = llm.fast_chat_streaming(&current_command, &guarded, &cancel_llm);
                        if overreach.get() {
                            cancel_llm.store(false, Ordering::SeqCst);
                            reply = "let me handle that".into();
                        }
                    }
                    // PATH 2.5: Multi-step planner
                    else if rules_ok && !force_react && llm.is_multi_step_command(&current_command) {
                        path_taken = "planner".into();
                        println!("[📋 PLANNER] Multi-step command detected.");
                        let mut plan = plan_call!(b, h => planner::draft(&current_command, &mut b, &mut h));
                        let ev = plan_call!(b, h => planner::start(&mut plan, &mut b, &mut h));
                        apply_plan!(plan, ev, reply);
                    }
                    // PATH 4: Deep intent
                    else if rules_ok && !force_react && llm.is_deep_intent_command(&current_command) {
                        path_taken = "deep_intent".into();
                        println!("[🧠 DEEP INTENT] Complex task detected.");
                        reply = llm.deep_intent_streaming(&current_command, &bridge, on_sentence, &cancel_llm);

                        if let Ok(rj) = serde_json::from_str::<Value>(&reply) {
                            let r = (|| -> Result<bool, util::JsonTypeError> {
                                if util::contains(&rj, "status") && v_str(&rj, "status", "")? == "pending_confirmation" {
                                    pending_tool = v_str(&rj, "pending_tool", "")?;
                                    pending_args = v_json(&rj, "pending_args", json!({}))?;
                                    pending_description = v_str(&rj, "confirm_speech", "Should I proceed?")?;
                                    return Ok(true);
                                }
                                Ok(false)
                            })();
                            if let Ok(true) = r {
                                state = State::Confirming;
                                continue;
                            }
                        }
                        let steps = llm.take_deep_plan();
                        if !steps.is_empty() {
                            let steps: Vec<Value> = steps.into_iter().map(|t| json!({"title": t})).collect();
                            let mut plan = planner::from_steps(&current_command, Source::DeepIntent, &steps, now_secs());
                            let ev = plan_call!(b, h => planner::start(&mut plan, &mut b, &mut h));
                            apply_plan!(plan, ev, reply);
                        } else if reply.trim_start().starts_with('{') && state == State::Processing {
                            // No plan came out, only its JSON (it was printed as the answer) — do it with tools
                            println!("[↪️ REROUTE] deep intent gave no usable plan — using the tool loop.");
                            force_tools = true;
                            force_react = true;
                            path_taken.clear();
                            reply.clear();
                            continue;
                        }
                    }
                    // PATH 3: Full streaming tool-calling ReAct loop
                    else {
                        path_taken = "tool".into();
                        println!("[🔧 TOOL PATH] Full processing — streaming.");
                        // what the understander worked out ("yes" → "calculate the days from today to 1 Jan 2027")
                        let request = a_str("request");
                        let task_text = if u_route == "tool" && !request.is_empty() && lower(&request) != lower(&current_command) {
                            format!("{request} (the user's words: \"{current_command}\")")
                        } else {
                            current_command.clone()
                        };
                        let learned_ctx = bridge.fetch_learned_context(&task_text);
                        llm.set_defer_give_up(true);
                        reply = llm.chat_with_tools_streaming(
                            &task_text,
                            &bridge,
                            on_sentence,
                            &cancel_llm,
                            &learned_ctx,
                        );
                        llm.set_defer_give_up(false);

                        // Didn't know how → learn it online; or a tool wants a yes/no
                        let learned = match llm.outcome().clone() {
                            // About something on screen: read it all and do it (a web lookup of the whole sentence
                            // once came back with "open DevTools")
                            ReactOutcome::GaveUp if text::mentions_screen(&current_command) => {
                                println!("[🖥️ TASK] the tool loop gave up on a screen request — starting a screen task");
                                let context = json!(recent.iter().map(|(u, r)| json!([u, r])).collect::<Vec<_>>()).to_string();
                                task_at = Some(Instant::now());
                                let res = bridge.execute("do_screen_task",
                                                         &json!({"instructions": current_command, "context": context}));
                                on_sentence(res.trim_start_matches("[-]").trim());
                                None
                            }
                            // Not a one-tool job: plan it properly (the 9B, with what's on screen and the strategies
                            // that worked before); the planner looks it up online itself if it gets stuck
                            ReactOutcome::GaveUp => {
                                on_sentence("Let me work out a proper plan for that.");
                                let mut plan = plan_call!(b, h => planner::draft(&task_text, &mut b, &mut h));
                                let ev = plan_call!(b, h => planner::start(&mut plan, &mut b, &mut h));
                                apply_plan!(plan, ev, reply);
                                None
                            }
                            ReactOutcome::LearnedHowto(j) => {
                                let id = j.get("howto_id").and_then(Value::as_str).unwrap_or("").to_string();
                                let steps = j.get("steps").and_then(Value::as_array).cloned().unwrap_or_default();
                                // a system-check fix list (doctor_fix) is approved as a whole
                                let source = if j.get("doctor").is_some() { Source::Doctor } else { Source::Howto(id) };
                                let mut plan = planner::from_steps(&current_command, source, &steps, now_secs());
                                plan.case_id = v_str(&j, "case_id", "").unwrap_or_default();
                                Some(plan)
                            }
                            ReactOutcome::NeedsConfirm(j) => {
                                pending_tool = v_str(&j, "pending_tool", "").unwrap_or_default();
                                pending_args = j.get("pending_args").cloned().unwrap_or_else(|| json!({}));
                                pending_description = v_str(&j, "confirm_speech", "").unwrap_or_default();
                                resume = Some(Continuation::React);
                                state = State::Confirming;
                                None
                            }
                            ReactOutcome::OutOfSteps => {
                                println!("[🗺️ PLAN] The tool loop ran out of steps — handing over to the planner.");
                                on_sentence("This needs a proper plan.");
                                let mut plan = plan_call!(b, h => planner::draft(&task_text, &mut b, &mut h));
                                let ev = plan_call!(b, h => planner::start(&mut plan, &mut b, &mut h));
                                apply_plan!(plan, ev, reply);
                                None
                            }
                            ReactOutcome::Done => None,
                        };
                        if let Some(mut plan) = learned {
                            path_taken = "howto".into();
                            let ev = plan_call!(b, h => planner::start(&mut plan, &mut b, &mut h));
                            apply_plan!(plan, ev, reply);
                        }
                    }
                    // The fast path has no tools; when it says it'll hand over ("Let me handle that
                    // for you"), actually do it — run the request again on the tool path
                    if path_taken == "fast" && !force_tools && lower(&reply).contains("let me handle that") {
                        println!("[↪️ REROUTE] The fast path can't do this — using the tool path.");
                        force_tools = true;
                        path_taken.clear();
                        reply.clear();
                        continue;
                    }
                    break;
                }

                if state == State::Sleeping {
                    // the understander heard "be on standby" / "bye"
                    tts.wait_done();
                    last_tts_done = Instant::now();
                    audio.drain();
                    llm.reset();
                    continue;
                }
                if state == State::Clarifying || state == State::Confirming || state == State::PlanReply {
                    continue;
                }

                if !reply.is_empty() {
                    println!("[DEMASCAS]: {reply}");
                }

                if path_taken == "tool" && matches!(llm.outcome(), ReactOutcome::GaveUp | ReactOutcome::OutOfSteps) {
                    succeeded = false;
                }
                if !reply.is_empty() && !matches!(path_taken.as_str(), "specialist" | "busy" | "shortcut" | "media" | "undo") {
                    last_exchange = (current_command.clone(), reply.clone());
                }
                if !matches!(path_taken.as_str(), "busy" | "shortcut" | "media" | "undo") {
                    recent.push_back((current_command.clone(), reply.clone()));
                    while recent.len() > 3 {
                        recent.pop_front();
                    }
                }
                bridge.log_interaction(
                    &current_command,
                    &path_taken,
                    llm.last_tools_used(),
                    if reply.is_empty() { "Done." } else { &reply },
                    succeeded,
                );
                llm.save_session();

                state = State::Listening;
            }

            // ────────────────────────────────────────────────────────
            // CONFIRMING — wait for yes/no on a pending action
            // ────────────────────────────────────────────────────────
            State::Confirming => {
                println!("[⚠️ CONFIRMING] Waiting for user approval...");
                println!("[⚠️ CONFIRMING] Pending: {pending_tool} — {pending_description}");
                let mut forced = std::mem::take(&mut forced_yes);
                // the one "yes" to a plan covers what its steps do inside (a ui step's command) when it can be undone
                let plan_said_yes = matches!(&resume, Some(Continuation::Plan(p)) if p.approved);
                if !forced && (session_trust || plan_said_yes)
                    && trusted_without_asking(&bridge, &pending_tool, &pending_args, &pending_description)
                {
                    println!("[🔓 TRUST] {pending_tool}: approved by {}",
                             if session_trust { "the session permission" } else { "the plan's yes" });
                    forced = true;
                }

                if !forced && tts.is_playing() {
                    while tts.is_playing() && running() {
                        sleep_ms(100);
                    }
                    tts.play_sound("Tink");
                    last_tts_done = Instant::now();
                    sleep_ms(400);
                    audio.drain();
                }

                let typed = if text_mode && !forced { read_typed().unwrap_or_default() } else { String::new() };
                let utterance = if text_mode || forced { Vec::new() } else { audio.capture_utterance(8.0, cfg::SILENCE_DURATION) };
                if !forced && ((text_mode && typed.is_empty()) || (!text_mode && utterance.is_empty())) {
                    // Silence isn't a no: hold the question — "run it" as the next thing said still answers it
                    println!("[⚠️ CONFIRMING] No response — holding it for {} s.", MISSED_HOLD.as_secs());
                    pending_decline = None;
                    missed = Some(Missed {
                        at: Instant::now(),
                        tool: std::mem::take(&mut pending_tool),
                        args: std::mem::take(&mut pending_args),
                        desc: std::mem::take(&mut pending_description),
                        resume: resume.take(),
                    });
                    tts.enqueue("No answer, so I haven't run it. Say \"run it\" if you still want it.");
                    tts.wait_done();
                    last_tts_done = Instant::now();
                    state = State::Listening;
                    continue;
                }

                let confirmation = if forced {
                    "yes".to_string()
                } else if text_mode {
                    typed
                } else {
                    whisper.transcribe(&utterance)
                };
                let conf_lower = lower(&confirmation);
                println!("[⚠️ CONFIRMING] User said: \"{confirmation}\"");
                // whisper's noise labels ("(speaking in foreign language)", "(chattering)") aren't an answer either:
                // they used to be "understood" (5 s) and then counted as a no
                if !forced && text::is_noise_label(&confirmation) {
                    println!("[*] Hallucination filtered: \"{confirmation}\"");
                    if !confirm_reasked {
                        confirm_reasked = true;
                        tts.enqueue("Sorry, I didn't catch that. Yes or no?");
                        continue;
                    }
                    println!("[⚠️ CONFIRMING] Only noise — holding it for {} s.", MISSED_HOLD.as_secs());
                    pending_decline = None;
                    confirm_reasked = false;
                    missed = Some(Missed {
                        at: Instant::now(),
                        tool: std::mem::take(&mut pending_tool),
                        args: std::mem::take(&mut pending_args),
                        desc: std::mem::take(&mut pending_description),
                        resume: resume.take(),
                    });
                    tts.enqueue("I'll hold that. Say \"run it\" if you want it.");
                    state = State::Listening;
                    continue;
                }
                // just the wake word ("Damascus") isn't an answer — ask again, once (it used to count as a no)
                if strip_wake_prefix(&confirmation).is_some_and(|r| r.trim().is_empty()) && !confirm_reasked {
                    confirm_reasked = true;
                    println!("[⚠️ CONFIRMING] only the wake word — asking again");
                    tts.enqueue(&pending_description);
                    continue;
                }

                const YES_WORDS: &[&str] = &[
                    "yes", "yeah", "yep", "yup", "sure",
                    "go ahead", "do it", "proceed", "confirm",
                    "okay", "ok", "alright", "affirmative",
                    "absolutely", "of course", "please",
                    "send it", "send that", "go for it", "submit",
                ];
                // A refusal anywhere wins ("no, don't submit please" is a no)
                const NO_PHRASES: &[&str] = &["don't", "do not", "cancel", "stop", "wait", "not yet", "never mind"];
                let mut denied = NO_PHRASES.iter().any(|w| conf_lower.contains(w))
                    || split_ws(&conf_lower)
                        .iter()
                        .any(|w| matches!(w.trim_matches(|c: char| !c.is_alphanumeric()), "no" | "nope" | "nah"));
                let mut confirmed = !denied && YES_WORDS.iter().any(|w| conf_lower.contains(w));
                // An answer that isn't a plain yes/no is understood against the question: "yes but don't free
                // space" = yes with a limit (it used to run everything), "no, just stand by", or a new request
                let mut carried_understanding: Option<Value> = None;
                if !forced && split_ws(&confirmation).len() > 2 && bridge.slot_busy_speech().is_empty() {
                    let context = json!(recent.iter().map(|(u, r)| json!([u, r])).collect::<Vec<_>>()).to_string();
                    let res = bridge.execute("understand", &json!({"text": confirmation, "pending": pending_description,
                                                                   "context": context}));
                    if let Some(u) = serde_json::from_str::<Value>(&res).ok().filter(|u| u["route"].is_string()) {
                        let route = u["route"].as_str().unwrap_or("");
                        if !matches!(route, "answer_pending" | "ignore" | "chat" | "standby") {
                            carried_understanding = Some(u.clone());
                        }
                        println!("[⚠️ CONFIRMING] understood: {route} {}", prefix(&u["args"].to_string(), 120));
                        match route {
                            "answer_pending" => {
                                confirmed = u["args"]["answer"] == "yes";
                                denied = !confirmed;
                                if let Some(ch) = u["args"].get("changes").and_then(Value::as_object) {
                                    for key in ["exclude", "only"] {
                                        if let Some(list) = ch.get(key).and_then(Value::as_array).filter(|l| !l.is_empty()) {
                                            let joined = list.iter().filter_map(Value::as_str).collect::<Vec<_>>().join(",");
                                            if pending_args.is_object() {
                                                pending_args[key] = json!(joined);
                                            }
                                            println!("[⚠️ CONFIRMING] yes, with {key} = {joined}");
                                        }
                                    }
                                }
                            }
                            // not an answer and not a task: noise, a misheard line ("who's there? I'm a copy of
                            // the killer"), or a question about it — answer that if it was one, then ask again
                            "ignore" | "chat" if !confirm_reasked => {
                                confirm_reasked = true;
                                if let Some(say) = u["say"].as_str().filter(|s| !s.trim().is_empty() && route == "chat") {
                                    tts.enqueue(say);
                                }
                                tts.enqueue(&pending_description);
                                continue;
                            }
                            "standby" => {
                                confirmed = false;
                                denied = true;
                            }
                            // a new request: run it instead (below)
                            _ => {
                                confirmed = false;
                                denied = false;
                            }
                        }
                    }
                }
                confirm_reasked = false;

                // What to ask next if the resumed work needs another approval
                // Inside a plan, "skip it" skips just this step and carries on
                if conf_lower.contains("skip") && matches!(resume, Some(Continuation::Plan(_))) {
                    let Some(Continuation::Plan(mut plan)) = resume.take() else { unreachable!() };
                    println!("[⚠️ CONFIRMING] SKIPPED — the plan carries on");
                    let ev = plan_call!(b, h => planner::on_confirm_skipped(&mut plan, &mut b, &mut h));
                    let mut _r = String::new();
                    state = State::Listening;
                    pending_tool.clear();
                    pending_args = Value::Null;
                    pending_description.clear();
                    apply_plan!(plan, ev, _r);
                    continue;
                }
                let mut ask_again: Option<(Continuation, Value)> = None;
                let clarify: Option<(String, Vec<(String, String)>)> = None;
                let mut plan_wait: Option<Plan> = None;
                let decline = pending_decline.take();
                if confirmed && pending_tool == "screen_task_steps" {
                    // "To reply to that email I'll do 3 steps: … Shall I go ahead?" — yes: run them as one plan
                    println!("[⚠️ CONFIRMING] APPROVED — the screen task's steps");
                    let res = bridge.execute("screen_task_steps", &pending_args);
                    let j = serde_json::from_str::<Value>(&res).ok();
                    match j.as_ref().and_then(|j| j.get("steps").and_then(Value::as_array).filter(|a| !a.is_empty())) {
                        Some(steps) => {
                            let j = j.as_ref().unwrap();
                            let id = v_str(j, "task_id", "").unwrap_or_default();
                            let goal = v_str(j, "task", "the task").unwrap_or_default();
                            let mut plan = planner::from_steps(&goal, Source::ScreenTask(id), steps, now_secs());
                            for s in plan.steps.iter_mut() {
                                s.approved = true; // what was read out is what's approved
                            }
                            task_at = Some(Instant::now());
                            match plan_call!(b, h => planner::start(&mut plan, &mut b, &mut h)) {
                                PlanEvent::Done(_) => {}
                                PlanEvent::AskConfirm(j) => {
                                    on_sentence(&v_str(&j, "confirm_speech", "Should I run it?").unwrap_or_default());
                                    ask_again = Some((Continuation::Plan(plan), j));
                                }
                                _ => plan_wait = Some(plan),
                            }
                        }
                        None => on_sentence(res.trim_start_matches("[-]").trim()),
                    }
                } else if confirmed && (pending_tool == "doctor_fix" || pending_tool == "updates_install") {
                    // "Want me to fix these?" — yes: the fixes become a plan, read out for one approval
                    println!("[⚠️ CONFIRMING] APPROVED — planning the fixes");
                    // the tool's args, with any limit the yes added ("yes but don't free space" → exclude storage) —
                    // or one said before the question came
                    let mut args = if pending_args.is_object() { pending_args.clone() } else { json!({"which": "safe"}) };
                    if let Some(c) = early_limits.take().and_then(|c| c.as_object().cloned()) {
                        for key in ["exclude", "only"] {
                            if let Some(list) = c.get(key).and_then(Value::as_array).filter(|l| !l.is_empty()) {
                                if args.get(key).and_then(Value::as_str).unwrap_or("").is_empty() {
                                    args[key] = json!(list.iter().filter_map(Value::as_str).collect::<Vec<_>>().join(","));
                                }
                            }
                        }
                    }
                    if let Some(mut plan) = steps_plan(&bridge, &pending_tool, &args, on_sentence) {
                        match plan_call!(b, h => planner::start(&mut plan, &mut b, &mut h)) {
                            PlanEvent::Done(_) => {}
                            PlanEvent::AskConfirm(j) => {
                                on_sentence(&v_str(&j, "confirm_speech", "Should I run it?").unwrap_or_default());
                                ask_again = Some((Continuation::Plan(plan), j));
                            }
                            _ => plan_wait = Some(plan),
                        }
                    }
                } else if confirmed && !pending_tool.is_empty() {
                    println!("[⚠️ CONFIRMING] APPROVED — executing {pending_tool}");
                    tts.enqueue("Executing now.");
                    let result = bridge.execute(&pending_tool, &pending_args);
                    println!("[TOOL RESULT] {result}");
                    let failed = result.contains("[-]");
                    if result.contains("opened a terminal") {
                        on_sentence(&prefix(&result, 160));
                    }
                    match resume.take() {
                        // The tool loop gets the output (even a failure — it may fix the command)
                        Some(Continuation::React) => {
                            llm.set_defer_give_up(true);
                            llm.resume_with_tool_result("run_command", &result, &bridge, on_sentence, &cancel_llm);
                            llm.set_defer_give_up(false);
                            match llm.outcome().clone() {
                                ReactOutcome::NeedsConfirm(j) => ask_again = Some((Continuation::React, j)),
                                // tried and failed several times: plan it properly (it looks things up when stuck)
                                ReactOutcome::GaveUp | ReactOutcome::OutOfSteps => {
                                    let task = llm.task().to_string();
                                    on_sentence("That didn't work. Let me work out a proper plan for it.");
                                    let mut plan = plan_call!(b, h => planner::draft(&task, &mut b, &mut h));
                                    match plan_call!(b, h => planner::start(&mut plan, &mut b, &mut h)) {
                                        PlanEvent::Done(_) => {}
                                        PlanEvent::AskConfirm(j) => {
                                            on_sentence(&v_str(&j, "confirm_speech", "Should I run it?").unwrap_or_default());
                                            ask_again = Some((Continuation::Plan(plan), j));
                                        }
                                        _ => plan_wait = Some(plan),
                                    }
                                }
                                _ => {}
                            }
                        }
                        // A plan carries on: the output is that step's evidence (a failure escalates)
                        Some(Continuation::Plan(mut plan)) => {
                            let ev = plan_call!(b, h => planner::on_confirm_result(&mut plan, Some(&result), &mut b, &mut h));
                            match ev {
                                PlanEvent::Done(_) => {}
                                PlanEvent::AskConfirm(j) => {
                                    on_sentence(&v_str(&j, "confirm_speech", "Should I run it?").unwrap_or_default());
                                    ask_again = Some((Continuation::Plan(plan), j));
                                }
                                _ => plan_wait = Some(plan),
                            }
                        }
                        // Say what the tool reported ("Closed 2 duplicate tabs. 4 tabs left.")
                        None => {
                            let msg = extract_message_repr(&result, "");
                            if failed {
                                on_sentence(&spoken_failure(if msg.is_empty() { &result } else { &msg }));
                            } else if msg.is_empty() || msg.starts_with('{') {
                                on_sentence("Done.");
                            } else {
                                on_sentence(&msg);
                            }
                        }
                    }
                } else {
                    println!("[⚠️ CONFIRMING] DENIED — cancelling.");
                    if let Some((tool, args)) = decline.filter(|_| denied) {
                        println!("[⚠️ CONFIRMING] Noting the no → {tool}");
                        bridge.execute(&tool, &args);
                    }
                    match resume.take() {
                        Some(Continuation::Plan(mut plan)) => {
                            plan_call!(b, h => planner::on_confirm_result(&mut plan, None, &mut b, &mut h));
                        }
                        Some(_) => tts.enqueue("Okay, I didn't run it. Stopping there."),
                        None => tts.enqueue("Cancelled."),
                    }
                }

                tts.wait_done();
                last_tts_done = Instant::now();
                if let Some((cont, pending)) = ask_again {
                    pending_tool = v_str(&pending, "pending_tool", "").unwrap_or_default();
                    pending_args = pending.get("pending_args").cloned().unwrap_or_else(|| json!({}));
                    pending_description = v_str(&pending, "confirm_speech", "").unwrap_or_default();
                    resume = Some(cont);
                    continue;
                }
                if let Some(plan) = plan_wait {
                    active_plan = Some(plan);
                    pending_tool.clear();
                    pending_args = Value::Null;
                    pending_description.clear();
                    state = State::PlanReply;
                    continue;
                }
                if let Some((_msg, choices)) = clarify {
                    pending_file_choices = choices;
                    clarifying_goal = current_command.clone();
                    pending_tool.clear();
                    pending_args = Value::Null;
                    pending_description.clear();
                    state = State::Clarifying;
                    continue;
                }
                pending_tool.clear();
                pending_args = Value::Null;
                pending_description.clear();
                state = State::Listening;
                // Not a yes or a no but a new request ("I want you to open the chat with Rohan") — the question is
                // dropped and the request runs; it used to be taken as "no" and lost
                if !confirmed && !denied && split_ws(&confirmation).len() > 3 && !text::wants_standby(&confirmation) {
                    println!("[⚠️ CONFIRMING] a new request instead of an answer — running it");
                    current_command = confirmation.clone();
                    carry_next = carried_understanding.take();
                    state = State::Processing;
                    continue;
                }
                // "no, I just want you to be on standby for now"
                if !confirmed && text::wants_standby(&confirmation) {
                    println!("[*] Dismiss after the no → standing by");
                    tts.enqueue("Standing by.");
                    tts.wait_done();
                    last_tts_done = Instant::now();
                    audio.drain();
                    llm.reset();
                    state = State::Sleeping;
                }
            }

            // ────────────────────────────────────────────────────────
            // PLAN_REPLY — a plan waits: approval, a dead end, a manual step
            // ────────────────────────────────────────────────────────
            State::PlanReply => {
                let Some(mut plan) = active_plan.take() else {
                    state = State::Listening;
                    continue;
                };
                if tts.is_playing() {
                    while tts.is_playing() && running() {
                        sleep_ms(100);
                    }
                    tts.play_sound("Tink");
                    last_tts_done = Instant::now();
                    sleep_ms(400);
                    audio.drain();
                }
                println!("[🗺️ PLAN] Waiting for you ({:?})...", plan.waiting);
                // the user's "yes" came a moment late, or they gave permission for the whole session
                let auto_yes = std::mem::take(&mut forced_plan_yes) || (session_trust && plan.waiting == Waiting::Approval);
                if auto_yes {
                    println!("[🗺️ PLAN] approved ({})", if session_trust { "session permission" } else { "late yes" });
                }
                let typed = if text_mode && !auto_yes { read_typed().unwrap_or_default() } else { String::new() };
                let utterance = if text_mode || auto_yes {
                    Vec::new()
                } else {
                    audio.capture_utterance(12.0, cfg::SILENCE_DURATION)
                };
                let heard = if auto_yes {
                    "yes".to_string()
                } else if text_mode {
                    typed
                } else if utterance.is_empty() {
                    String::new()
                } else {
                    whisper.transcribe(&utterance)
                };
                println!("[🗺️ PLAN] You said: \"{heard}\"");
                // noise ("(speaking in foreign language)") is silence, not a revision request
                let heard = if text::is_noise_label(&heard) && !auto_yes { String::new() } else { heard };
                // just the wake word isn't an answer — read the question again, once
                if plan.waiting == Waiting::Approval && !confirm_reasked
                    && strip_wake_prefix(&heard).is_some_and(|r| r.trim().is_empty()) && !heard.trim().is_empty()
                {
                    confirm_reasked = true;
                    tts.enqueue(&planner::approval_speech(&plan));
                    active_plan = Some(plan);
                    state = State::PlanReply;
                    continue;
                }
                confirm_reasked = false;
                if heard.trim().is_empty() && plan.waiting == Waiting::Approval {
                    // silence isn't a no: hold it — "go ahead with that plan" as the next thing said starts it
                    println!("[🗺️ PLAN] No answer — holding the plan for {} s.", MISSED_HOLD.as_secs());
                    tts.enqueue("No answer, so I haven't started. Say \"go ahead\" if you want me to.");
                    tts.wait_done();
                    last_tts_done = Instant::now();
                    missed_plan = Some((Instant::now(), plan));
                    state = State::Listening;
                    continue;
                }
                if plan_command(&heard) == Some("status") {
                    on_sentence(&planner::status_speech(&plan));
                    active_plan = Some(plan);
                    continue;
                }
                let mut _reply = String::new();
                state = State::Listening;
                let ev = match plan.waiting {
                    Waiting::Approval => plan_call!(b, h => planner::on_approval_reply(&mut plan, &heard, &mut b, &mut h)),
                    Waiting::Manual(_) => plan_call!(b, h => planner::on_manual_reply(&mut plan, &heard, &mut b, &mut h)),
                    _ => plan_call!(b, h => planner::on_dead_end_reply(&mut plan, &heard, &mut b, &mut h)),
                };
                apply_plan!(plan, ev, _reply);
                if !_reply.is_empty() {
                    println!("[DEMASCAS]: {_reply}");
                }
            }

            // ────────────────────────────────────────────────────────
            // CLARIFYING — pick one of several matching files
            // ────────────────────────────────────────────────────────
            State::Clarifying => {
                println!("[❓ CLARIFYING] Waiting for user selection ({} choices)...", pending_file_choices.len());
                for (ci, (fname, fpath)) in pending_file_choices.iter().enumerate() {
                    println!("  [{}] {fname} → {fpath}", ci + 1);
                }

                if tts.is_playing() {
                    while tts.is_playing() && running() {
                        sleep_ms(100);
                    }
                    tts.play_sound("Tink");
                    sleep_ms(400);
                    audio.drain();
                }

                let typed = if text_mode { read_typed().unwrap_or_default() } else { String::new() };
                let utterance = if text_mode { Vec::new() } else { audio.capture_utterance(10.0, cfg::SILENCE_DURATION) };
                if (text_mode && typed.is_empty()) || (!text_mode && utterance.is_empty()) {
                    println!("[❓ CLARIFYING] No response — cancelling.");
                    tts.enqueue("Cancelled.");
                    tts.wait_done();
                    last_tts_done = Instant::now();
                    pending_file_choices.clear();
                    clarifying_goal.clear();
                    state = State::Listening;
                    continue;
                }

                let selection = if text_mode { typed } else { whisper.transcribe(&utterance) };
                let sel_lower = lower(&selection);
                println!("[❓ CLARIFYING] User said: \"{selection}\"");

                const ORDINALS: &[(&str, i32)] = &[
                    ("first", 0), ("1st", 0), ("one", 0), ("number 1", 0), ("number one", 0),
                    ("second", 1), ("2nd", 1), ("two", 1), ("number 2", 1), ("number two", 1),
                    ("third", 2), ("3rd", 2), ("three", 2), ("number 3", 2),
                    ("fourth", 3), ("4th", 3), ("four", 3),
                    ("fifth", 4), ("5th", 4), ("five", 4),
                    ("last", -1),
                ];
                match select_choice(&sel_lower, &pending_file_choices, ORDINALS) {
                    Some((chosen_name, chosen_path)) => {
                        println!("[❓ CLARIFYING] Selected: {chosen_name} → {chosen_path}");
                        let result = bridge.execute("open_file", &json!({"file_path": chosen_path}));
                        println!("[TOOL RESULT] {result}");
                        on_sentence(&format!("Opening {chosen_name}."));
                    }
                    None => {
                        println!("[❓ CLARIFYING] No match — cancelling.");
                        tts.enqueue("I couldn't match that to any of the files. Please try again.");
                    }
                }

                tts.wait_done();
                last_tts_done = Instant::now();
                pending_file_choices.clear();
                clarifying_goal.clear();
                state = State::Listening;
            }
        }
    }

    // ── Cleanup (drop order mirrors the C++ destructors) ──
    println!("\n[*] Shutting down DEMASCAS daemon.");
    audio.stop();
    whisper.shutdown();
    let _ = clarifying_goal;
    0
}
