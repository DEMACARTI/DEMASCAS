//! Transcript helpers: wake/dismiss/hallucination
//! detection, the transcription normalizer and find_file path extraction.
//! All byte-wise with C-locale character classes, like the C++.


use crate::util::{lower, prefix};

/// Wake-word variants — whisper transcribes "demascas" in many ways (fallback
/// wake scanning when the keyword spotter model is missing).
pub fn is_wake_phrase(text: &str) -> bool {
    let t = lower(text);
    const HALLUCINATIONS: &[&str] = &[
        "thank you", "thanks for watching", "subscribe",
        "[music]", "(music)", "you", "bye",
        "the end", "silence", "...",
        "[blank_audio]", "blank audio",
    ];
    if HALLUCINATIONS.contains(&t.as_str()) {
        return false;
    }
    const WAKE_WORDS: &[&str] = &[
        "damascus", "demascas", "demascus", "damaskus",
        "de mascas", "the mascus", "damasco", "demasco",
        "dimascas", "dimascus", "damask", "da mascas",
        "hey damascus", "hey demascas",
        "maskers", "the mask is", "the mask",
        "mascas", "mascus", "demas",
        "wake up",
    ];
    WAKE_WORDS.iter().any(|w| t.contains(w))
}

/// Assignment-mode voice commands, handled without the LLM.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AssignmentCmd {
    Start,
    Submit,
    Cancel,
    Status,
}

/// "do this assignment", "solve this problem in C++", "submit the assignment",
/// "cancel the assignment", "how's the assignment going".
pub fn assignment_command(text: &str) -> Option<AssignmentCmd> {
    let t = lower(text);
    let has = |words: &[&str]| words.iter().any(|w| t.contains(w));
    // "write the code where my cursor is blinking" / "write the solution into the editor": code for the page
    // the user is on — the fast path has no tools and would only pretend to type it
    const INTO: &[&str] = &["cursor", "into the editor", "in the editor", "into my editor", "in my editor",
                            "code box", "code editor"];
    const CODE: &[&str] = &["code", "solution", "logic", "program", "answer"];
    const PUT: &[&str] = &["write", "paste", "type", "put", "fill", "solve", "generate", "create", "implement",
                           "produce", "come up with"];
    if has(INTO) && has(CODE) && has(PUT) && !has(&["stop", "cancel", "abort", "submit"]) {
        return Some(AssignmentCmd::Start);
    }
    const SUBJECTS: &[&str] = &[
        "assignment", "homework", "quiz", "this problem", "this question",
        "the problem", "this exercise", "this coding", "coding assessment", "coding question",
        "coding problem", "coding challenge", "online assessment", "interviewbit", "leetcode", "codechef", "hackerrank", "codeforces",
    ];
    if !has(SUBJECTS) {
        return None;
    }
    if has(&["stop", "cancel", "abort"]) {
        return Some(AssignmentCmd::Cancel);
    }
    if has(&["how's", "how is", "status", "progress", "how far", "are you done"]) {
        return Some(AssignmentCmd::Status);
    }
    if t.contains("submit") {
        return Some(AssignmentCmd::Submit);
    }
    const VERBS: &[&str] = &[
        "do ", "do it", "solve", "complete", "finish", "attempt", "answer",
        "work on", "write the code", "code this", "help me with", "write the logic", "write the solution",
        "write code", "write a solution", "write the program", "generate a solution", "generate the solution",
        "generate the code", "generate code", "generate a program", "implement", "come up with a solution",
    ];
    if has(VERBS) {
        return Some(AssignmentCmd::Start);
    }
    None
}

/// Screen tasks (actuators/screen_task.py): read everything on screen, understand the demand, do it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TaskCmd {
    Start,
    Status,
    Cancel,
    Continue,
    /// A change or next step for the task in progress ("use Python instead", "now run it")
    FollowUp,
}

/// "read the screen, understand the context and then write …", "look at this error and tell me what's wrong",
/// task status / stop / continue — and, while a task is recent (`task_recent`), the follow-ups that refer to it.
pub fn screen_task_command(text: &str, task_recent: bool) -> Option<TaskCmd> {
    let t = lower(text).replace('’', "'");
    let has = |ws: &[&str]| ws.iter().any(|w| t.contains(w));
    if has(&["stop the task", "cancel the task", "abort the task"]) || (task_recent && has(&["stop working on it"])) {
        return Some(TaskCmd::Cancel);
    }
    if has(&["continue the task", "resume the task", "carry on with the task", "finish the task", "complete the task"]) {
        return Some(TaskCmd::Continue);
    }
    // 2026-11-26: "tell me about the progress" / "are you working on the problem I asked for?" went to the model while
    // the task held it (a 20 s wait, then a made-up answer) — the task's own state answers them at once
    if has(&["how's the task", "how is the task", "task status", "what's the task", "what is the task"])
        || (task_recent && has(&["what are you doing", "are you done", "is it done", "how's it going", "how is it going",
                                 "progress", "how far", "are you working on", "are you still working",
                                 "working on the problem", "working on what i asked", "are you on it", "still on it",
                                 "the problem i asked", "what i asked for"]))
    {
        return Some(TaskCmd::Status);
    }
    const READ: &[&str] = &["read", "look at", "check", "understand", "see what", "go through", "scan"];
    const SCREEN: &[&str] = &["screen", "this problem", "this question", "this page", "this error", "this document",
                              "this email", "this text", "this code", "the context", "the problem", "the question",
                              "what's on", "the error", "this assessment", "this message"];
    const THEN: &[&str] = &[" and ", " then ", ", "];
    if has(READ) && has(SCREEN) && has(THEN) && !has(&["read it out", "read it aloud", "read aloud", "read out"]) {
        return Some(TaskCmd::Start);
    }
    // "can you see if I have received any messages on WhatsApp through my Brave browser", "check for unread
    // messages on my whatsapp", "anything new in my gmail tab" — read that tab and answer from it
    const INBOX: &[&str] = &["message", "unread", "notification", "inbox", "chats", "mail", "dms", "anything new"];
    const SITE: &[&str] = &["whatsapp", "telegram", "gmail", "discord", "slack", "instagram", "messenger", "linkedin",
                            "outlook", "teams", "in my browser", "in brave", "my browser", "brave browser", " tab"];
    const LOOK: &[&str] = &["check", "see", "look", "read", "any", "show", "tell me", "what", "did i get", "have i",
                            "received", "new", "how many"];
    if has(INBOX) && has(SITE) && has(LOOK) && !has(&["send ", "reply to", "write ", "compose", "draft"]) {
        return Some(TaskCmd::Start);
    }
    if task_recent {
        const FOLLOW: &[&str] = &["instead", "use python", "use c++", "use java", "in python", "in c++", "in java",
                                  "make it", "change it", "now run", "run it again", "put it", "paste it", "try again",
                                  "fix it", "it's wrong", "that's wrong", "doesn't work", "didn't work", "not working",
                                  "shorter", "longer", "the code", "the solution", "the answer", "the reply", "redo"];
        if has(FOLLOW) {
            return Some(TaskCmd::FollowUp);
        }
    }
    None
}

/// "If I give you permission once, assume it for the whole session" → Some(true); "ask me before doing things
/// again" → Some(false).
pub fn session_permission(text: &str) -> Option<bool> {
    let t = lower(text).replace('’', "'");
    let has = |ws: &[&str]| ws.iter().any(|w| t.contains(w));
    if has(&["ask me again", "ask me before", "start asking", "ask for permission again", "ask permission again",
             "take back the permission", "revoke the permission", "always ask me"])
    {
        return Some(false);
    }
    let about_asking = has(&["permission", "don't need to ask", "dont need to ask", "don't ask me", "dont ask me",
                             "stop asking", "no need to ask"]);
    let lasting = has(&["whole session", "for the session", "this session", "again and again", "all the time",
                        "every time", "everytime", "from now on", "each time", "don't need to ask", "stop asking",
                        "no need to ask", "for everything"]);
    (about_asking && lasting).then_some(true)
}

/// Short, unqualified commands the keyword rules handle without a model ("pause", "open youtube", "undo that",
/// "check my system"). Anything longer, or with a limit/condition ("but", "don't", "only", "except", "instead",
/// "without", "then"), is read by the understander first (core/understand.py) — the first matching keyword rule
/// used to win ("check for updates for my system" → a whole system check; "fix … but don't free space" → freed it).
pub fn is_reflex(text: &str) -> bool {
    let t = lower(text).replace('’', "'");
    let words: Vec<&str> = t.split(|c: char| !c.is_alphanumeric() && c != '\'').filter(|w| !w.is_empty()).collect();
    const QUALIFIERS: &[&str] = &["but", "don't", "dont", "not", "only", "except", "instead", "without", "then",
                                  "after", "before", "unless", "if", "leave", "skip", "also", "and"];
    words.len() <= 6 && !words.iter().any(|w| QUALIFIERS.contains(w))
}

/// "no, I meant only the updates", "that's not what I asked" — a correction of the last route (remembered).
pub fn is_correction(text: &str) -> bool {
    let t = lower(text).replace('’', "'");
    let t = t.trim_start_matches(|c: char| !c.is_alphanumeric());
    ["no ", "no,", "nope", "i meant", "i mean ", "not that", "that's not what", "that is not what", "wrong",
     "i didn't ask", "i did not ask", "i asked you to", "i said "]
        .iter()
        .any(|p| t.starts_with(p))
}

/// "I want you to open the chat with the name Rohan Mehta", "open Rohan's chat in WhatsApp", "check for the chat
/// named Rohan", "open that chat" (right after one was mentioned) → (name — "" means "the one just mentioned", app).
pub fn chat_command(text: &str, recent_chat: bool) -> Option<(String, String)> {
    let t = lower(text).replace('’', "'");
    let has = |ws: &[&str]| ws.iter().any(|w| t.contains(w));
    if !(t.contains("chat") || t.contains("conversation")) {
        return None;
    }
    if !has(&["open", "check for", "find", "search for", "go to", "show me", "pull up", "bring up"])
        || has(&["send ", "message to", "reply to", "delete", "archive", "mute", "block"])
    {
        return None;
    }
    const APPS: &[&str] = &["whatsapp", "telegram", "messenger", "instagram", "signal", "slack", "discord", "teams"];
    let app = APPS.iter().find(|a| t.contains(**a)).map(|a| a.to_string());
    // the name, cut from the original text (keeps its capitals) — lower() keeps ASCII byte offsets
    let same = t.len() == text.len();
    let cut = |i: usize, j: usize| if same { text[i..j].to_string() } else { t[i..j].to_string() };
    let mut name = String::new();
    for m in ["with the keyword ", "the keyword ", "keyword ", "by the name of ", "with the name ", "by the name ",
              "named ", "called ", "chat with ", "conversation with ", "chat of ", "chat for "] {
        if let Some(i) = t.find(m) {
            let start = i + m.len();
            let rest = &t[start..];
            let end = [" on ", " in ", " from ", " please", ",", "."]
                .iter()
                .filter_map(|e| rest.find(e))
                .min()
                .unwrap_or(rest.len());
            name = cut(start, start + end);
            break;
        }
    }
    if name.is_empty() {
        if let Some(i) = t.find("'s chat") {
            let before = &t[..i];
            let start = before.rfind(" open ").map(|k| k + 6).or_else(|| before.rfind(' ').map(|k| k + 1)).unwrap_or(0);
            name = cut(start, i);
        }
    }
    let name = name.trim().trim_matches(|c: char| !c.is_alphanumeric()).to_string();
    let pronoun = name.is_empty() || matches!(name.to_lowercase().as_str(), "that" | "this" | "it" | "them");
    if pronoun && !(recent_chat && has(&["that chat", "this chat", "the chat", "that one", "it"])) {
        return None;
    }
    if app.is_none() && name.is_empty() && !recent_chat {
        return None;
    }
    Some((if pronoun { String::new() } else { name }, app.unwrap_or_else(|| "whatsapp".into())))
}

/// "Can you guide Kabir in what he must start with in data science?", "go deeper into time series and give my friend
/// some guidance", "these are really vague, explain more explicitly" (right after guidance) → the advisor: one
/// thought-through answer, not a plan of tool steps (which read the user's activity log and stayed vague).
pub fn advice_request(text: &str, after_advice: bool) -> bool {
    let t = lower(text).replace('’', "'");
    let has = |ws: &[&str]| ws.iter().any(|w| t.contains(w));
    if has(&["on my screen", "this page", "open ", "play ", "send ", "remind me", "set a timer", "my wifi", "my sound",
             "not working", "isn't working", "my laptop", "my computer"]) {
        return false;
    }
    if has(&["guide him", "guide her", "guide me", "guide them", "guide my", "guidance", "roadmap", "road map",
             "learning path", "study plan", "how should i start", "how should he start", "how should she start",
             "where should i start", "where do i start", "what should i learn", "what should he learn",
             "what should she learn", "must start with", "should start with", "teach me", "mentor", "career advice",
             "advice on", "advise", "how do i get better at", "how to get started with", "how to prepare for"]) {
        return true;
    }
    // a follow-up to guidance just given
    after_advice
        && has(&["vague", "more explicit", "more specific", "more detail", "in detail", "deeper", "elaborate",
                 "explain more", "go further", "what next", "what should", "next step", "tell my friend", "my friend"])
}

/// The request is about something on screen (the tool loop giving up on it → a screen task, not a web lookup).
pub fn mentions_screen(text: &str) -> bool {
    let t = lower(text);
    ["screen", "cursor", "editor", "this problem", "this question", "coding problem", "this page", "this error",
     "this document", "this email", "in my browser", "on my browser", "opened in brave", "this tab"]
        .iter()
        .any(|w| t.contains(w))
}

/// Media commands, handled without the LLM.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum MediaCmd {
    /// pause / play (resume) / next / previous — media_control's action names
    Control(&'static str),
    /// "play mere bina" → search YouTube and play the first result
    PlaySong(String),
}

/// "pause the song", "resume", "next song", "play mere bina on youtube"…
pub fn media_command(text: &str) -> Option<MediaCmd> {
    let t = lower(text);
    let t = t.trim().trim_end_matches(['.', '!', '?']).trim();
    let words: Vec<&str> = t.split(|c: char| !c.is_alphanumeric() && c != '\'').filter(|w| !w.is_empty()).collect();
    let has = |w: &str| words.contains(&w);
    const MEDIA: &[&str] = &["song", "music", "video", "track", "playback", "it", "this", "that", "youtube", "spotify"];
    let about_media = words.iter().any(|w| MEDIA.contains(w)) || words.len() <= 2;
    if has("pause") && about_media {
        return Some(MediaCmd::Control("pause"));
    }
    if (has("resume") || has("unpause") || t == "play" || t == "continue playing") && about_media {
        return Some(MediaCmd::Control("play"));
    }
    if t.contains("next song") || t.contains("next track") || t.contains("next video") || t.contains("skip this")
        || t.contains("skip the song") || t.contains("skip song") || t == "skip" || t == "next"
    {
        return Some(MediaCmd::Control("next"));
    }
    if t.contains("previous song") || t.contains("previous track") || t.contains("last song") || t == "previous" {
        return Some(MediaCmd::Control("previous"));
    }
    if t.contains("stop the music") || t.contains("stop the song") || t.contains("stop the video") || t.contains("stop playing") {
        return Some(MediaCmd::Control("pause"));
    }
    // "play X" / "can you play X on youtube" — X is a song, not "it"/"music"/"the video"
    let lead = ["please play ", "can you play ", "could you play ", "now play ", "play the song ", "play song ", "play "]
        .iter()
        .find_map(|l| t.find(l).filter(|&i| i == 0 || !l.starts_with("play")).map(|i| (i, l.len())));
    if let Some((i, n)) = lead {
        let unquote = |s: &str| s.trim().trim_matches(|c: char| c == '"' || c == '\'').trim().to_string();
        let mut q = unquote(&t[i + n..]);
        const TAILS: &[&str] = &[" on youtube.com", " in youtube.com", " on youtube", " in youtube", " in my brave browser",
                                 " in my browser", " in brave browser", " in brave", " for me", " please"];
        // `…"mere bina" in youtube.com in my brave browser`: peel endings until none is left
        while let Some(tail) = TAILS.iter().find(|tl| q.ends_with(*tl)) {
            q = unquote(&q[..q.len() - tail.len()]);
        }
        const NOT_A_SONG: &[&str] = &["", "it", "music", "the music", "the song", "the video", "something", "a song", "again"];
        if !NOT_A_SONG.contains(&q.as_str()) && q.split_whitespace().count() <= 8 {
            return Some(MediaCmd::PlaySong(q));
        }
    }
    None
}

/// System-check voice commands, handled without the LLM.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DoctorCmd {
    Quick,
    Deep,
    Status,
    Report,
    /// true = everything, false = the safe fixes
    Fix(bool),
    Cancel,
}

/// "check my system", "optimize my laptop", "scan for viruses", "fix the problems you found"…
pub fn doctor_command(text: &str) -> Option<DoctorCmd> {
    let t = lower(text);
    let words: Vec<&str> = t.split(|c: char| !c.is_alphanumeric() && c != '\'').filter(|w| !w.is_empty()).collect();
    let has = |w: &str| words.contains(&w);
    let any = |ws: &[&str]| ws.iter().any(|w| has(w));
    const MACHINE: &[&str] = &["system", "computer", "laptop", "pc", "machine", "os"];
    let machine = any(MACHINE);
    let about_code = any(&["code", "script", "program", "function", "file", "essay", "document"]);
    let scan_talk = t.contains("system check") || t.contains("health check") || t.contains("the scan")
        || t.contains("virus scan") || t.contains("deep scan");

    if scan_talk && any(&["stop", "cancel", "abort"]) {
        return Some(DoctorCmd::Cancel);
    }
    if scan_talk && (t.contains("how's") || t.contains("how is") || any(&["status", "progress", "going", "done", "finished"])) {
        return Some(DoctorCmd::Status);
    }
    if has("report") && any(&["show", "open", "read", "see", "display"]) && (machine || scan_talk || t.contains("the report")) {
        return Some(DoctorCmd::Report);
    }
    if has("fix") && !about_code
        && (any(&["problems", "issues"]) || machine || t.contains("you found") || t.contains("fix everything"))
    {
        return Some(DoctorCmd::Fix(t.contains("everything") || has("all")));
    }
    if any(&["virus", "viruses", "malware", "rootkit", "rootkits", "trojan", "spyware"])
        || t.contains("deep scan") || t.contains("full scan") || t.contains("security scan")
        || (t.contains("deep") && (machine || t.contains("check")) && any(&["check", "scan"]))
    {
        return Some(DoctorCmd::Deep);
    }
    let checks = any(&["check", "scan", "diagnose", "examine", "inspect", "test", "analyze", "analyse"]);
    let improves = any(&["optimize", "optimise", "tune", "clean", "speed", "declutter"]);
    let problems = any(&["errors", "problems", "bugs", "issues", "broken"]);
    if t.contains("system check") || t.contains("health check")
        || (machine && !about_code && (checks || improves || (problems && any(&["find", "any", "look", "what"]))))
    {
        return Some(DoctorCmd::Quick);
    }
    None
}

/// Undo voice commands (core/safety): the change journal, handled without the LLM.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum UndoCmd {
    /// "undo that" — DEMASCAS's last change if it was recent, otherwise the app's Ctrl+Z
    That,
    /// "undo what you did", "undo your last change" — always the journal
    Last,
    Plan,
    /// "undo everything since 3 pm" / "… today"
    Since(String),
    /// "what did you change today"
    List(String),
}

pub fn undo_command(text: &str) -> Option<UndoCmd> {
    let t = lower(text);
    let t = t.trim().trim_end_matches(['.', '?', '!']).trim();
    let t = t.strip_prefix("please ").unwrap_or(t).trim_start_matches("can you ").trim_start_matches("could you ");
    let changed = ["what did you change", "what have you changed", "what changes did you make", "what did you modify",
                   "list your changes", "what changes have you made"];
    if changed.iter().any(|p| t.contains(p)) {
        let when = if t.contains("yesterday") { "yesterday" } else { "today" };
        return Some(UndoCmd::List(when.into()));
    }
    let undo_verb = t.starts_with("undo") || t.starts_with("revert") || t.starts_with("roll back")
        || t.starts_with("rollback") || t.starts_with("put it back") || t.starts_with("put that back")
        || t.starts_with("reverse") || t.starts_with("take that back") || t.starts_with("restore what");
    if !undo_verb {
        return None;
    }
    if t.contains("plan") {
        return Some(UndoCmd::Plan);
    }
    if t.contains("everything") || t.contains("all the changes") || t.contains("all your changes") || t.contains(" since ") {
        let when = t.split(" since ").nth(1).map(|w| w.trim().to_string())
            .unwrap_or_else(|| if t.contains("yesterday") { "yesterday".into() } else { "today".into() });
        return Some(UndoCmd::Since(when));
    }
    if t.contains("you did") || t.contains("you just did") || t.contains("you changed") || t.contains("your change")
        || t.contains("your last") || t.contains("the last change") || t.contains("that change") || t.contains("the fix")
        || t.contains("that fix")
    {
        return Some(UndoCmd::Last);
    }
    let words = t.split_whitespace().count();
    if words <= 3 && (t.ends_with("that") || t.ends_with("it") || t == "undo" || t.ends_with("back")) {
        return Some(UndoCmd::That);
    }
    None
}

/// Troubleshooter voice commands (core/doctor/investigate.py), handled without the LLM.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TroubleCmd {
    /// The complaint in the user's words
    Investigate(String),
    Status,
    Cancel,
    ForgetFix,
}

/// "my wifi keeps dropping", "Brave keeps crashing", "what's wrong with my sound",
/// "you stopped talking", "what did you find", "stop investigating", "forget that fix".
pub fn trouble_command(text: &str) -> Option<TroubleCmd> {
    let t = lower(text);
    let t = t.trim().trim_end_matches(['.', '?', '!']).trim();
    let investigating = t.contains("investigat") || t.contains("troubleshoot");
    if investigating && ["stop", "cancel", "abort", "quit"].iter().any(|w| t.contains(w)) {
        return Some(TroubleCmd::Cancel);
    }
    if t.contains("what did you find") || t.contains("what have you found") || t.contains("did you find the problem")
        || t.contains("did you find anything")
        || (investigating && ["how's", "how is", "status", "going", "done", "finished", "progress"].iter().any(|w| t.contains(w)))
    {
        return Some(TroubleCmd::Status);
    }
    if t.contains("forget that fix") || t.contains("forget the fix") || t.contains("forget this fix") {
        return Some(TroubleCmd::ForgetFix);
    }
    // Things that aren't the computer misbehaving
    const NOT: &[&str] = &["code", "script", "function", "program i", "essay", "my plan", "the plan", "relationship",
                           "recipe", "my homework", "this sentence", "the joke"];
    if NOT.iter().any(|w| t.contains(w)) {
        return None;
    }
    const BROKEN: &[&str] = &[
        "isn't working", "is not working", "isnt working", "not working", "stopped working", "doesn't work",
        "does not work", "won't work", "keeps crashing", "keeps freezing", "keeps disconnecting", "keeps dropping",
        "keeps failing", "keeps lagging", "keeps hanging", "keeps restarting", "keeps closing", "keeps turning off",
        "is broken", "are broken", "is so slow", "is very slow", "is really slow", "is slow", "is lagging", "is frozen",
        "is stuck", "won't open", "won't start", "won't connect", "won't load", "won't turn on", "won't play",
        "can't connect", "cannot connect", "crashed", "froze", "stopped responding", "not responding", "has no sound",
        "no sound", "not detected", "isn't detected", "not showing up", "isn't showing up", "not charging", "isn't charging",
    ];
    const ASKS: &[&str] = &[
        "what's wrong with", "what is wrong with", "whats wrong with", "why does my", "why is my", "why won't",
        "why doesn't", "why can't i", "why do my", "figure out why", "find out why", "look into why",
        "troubleshoot", "diagnose my", "diagnose the", "look into my", "look into the", "look into what happened",
    ];
    // DEMASCAS itself: its voice and its hearing
    const SELF: &[&str] = &[
        "you're not speaking", "you are not speaking", "you stopped talking", "you stopped speaking",
        "you're not talking", "you are not talking", "i can't hear you", "i cannot hear you", "you're silent",
        "you are silent", "you're not listening", "you are not listening", "you can't hear me", "you don't hear me",
        "you're not hearing me", "not taking my voice", "your voice is", "your tts", "the tts",
    ];
    let broken = BROKEN.iter().any(|p| t.contains(p));
    let asks = ASKS.iter().any(|p| t.contains(p));
    let about_self = SELF.iter().any(|p| t.contains(p));
    // "why is my laptop slow" yes; "why is the sky blue" no — an ask needs something wrong in it
    let wrong = broken || t.contains("wrong") || t.contains("slow") || t.contains("keep") || t.contains("crash")
        || t.contains("not ") || t.contains("n't") || t.contains("happened");
    if about_self || broken || (asks && wrong) || (t.starts_with("fix my ") && t.split_whitespace().count() <= 6) {
        return Some(TroubleCmd::Investigate(text.trim().to_string()));
    }
    None
}

/// Specialist voice commands (core/specialists): a bigger model + real checks for design work
/// and hard thinking, handled without LLM routing.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SpecialistCmd {
    /// The request in the user's words ("make a presentation about solar panels")
    Start(String),
    Status,
    Cancel,
    /// "do the next steps" — the last job's follow-up steps become a plan
    NextSteps,
    /// "show me the working"
    Working,
    Skills,
    DiskUsage,
    /// "are you sure?" / "think harder" — re-check the last answer with the big model
    ThinkHarder,
}

const SPEC_VERBS: &[&str] = &["make", "create", "design", "build", "draw", "write", "generate", "prepare", "produce",
                              "put together", "sketch", "model", "lay out", "come up with"];
const SPEC_NOUNS: &[&str] = &[
    "presentation", "slides", "slide deck", "slideshow", "pitch deck", "powerpoint", "poster", "flyer", "leaflet",
    "infographic", "banner", "brochure", "pcb", "circuit board", "circuit", "schematic", "netlist", "verilog",
    "systemverilog", "fpga", "testbench", "3d model", "3d printable", "3d print", "openscad", "stl", "diagram",
    "flowchart", "flow chart", "mind map", "org chart", "essay", "whitepaper", "white paper", "cover letter",
    "research paper", "proposal", "program that", "script that", "function that", "a program", "a python program",
    "a python script", "a function",
];

/// "make a presentation about X", "design a PCB for a 555 blinker", "think hard about X",
/// "how's the thinking going", "stop thinking", "do the next steps", "show me the working".
pub fn specialist_command(text: &str) -> Option<SpecialistCmd> {
    let t = lower(text);
    let t = t.trim().trim_end_matches(['.', '?', '!']).trim();
    let thinking = t.contains("thinking") || t.contains("specialist") || t.contains("big model") || t.contains("big brain");
    let job_noun = ["presentation", "slides", "poster", "flyer", "circuit", "pcb", "diagram", "essay", "report",
                    "design", "analysis", "3d model", "verilog"].iter().any(|n| t.contains(n));
    if ["stop thinking", "cancel the thinking", "stop the specialist", "cancel the specialist"].iter().any(|p| t.contains(p))
        || (job_noun && ["stop the", "cancel the", "abort the"].iter().any(|p| t.starts_with(p) || t.contains(&format!("{p} "))))
            && !t.contains("plan") && !t.contains("scan")
    {
        return Some(SpecialistCmd::Cancel);
    }
    if (thinking && ["how's", "how is", "status", "going", "done", "finished", "progress", "ready"].iter().any(|w| t.contains(w)))
        || (job_noun && ["how's the", "how is the", "is the"].iter().any(|p| t.starts_with(p))
            && ["going", "coming", "coming along", "ready", "done", "finished"].iter().any(|w| t.ends_with(w)))
    {
        return Some(SpecialistCmd::Status);
    }
    if t.contains("do the next steps") || t.contains("do those next steps") || t.contains("run the next steps")
        || t == "next steps" || t.contains("go ahead with the next steps")
    {
        return Some(SpecialistCmd::NextSteps);
    }
    if t.contains("show me the working") || t.contains("show your working") || t.contains("show me your working")
        || t.contains("how did you get that") || t.contains("show me the steps") || t.contains("explain your answer")
    {
        return Some(SpecialistCmd::Working);
    }
    if t.contains("what skills do you have") || t.contains("which skills do you have") || t.contains("list your skills")
        || t.contains("what can your specialists")
    {
        return Some(SpecialistCmd::Skills);
    }
    if t.contains("skills") && (t.contains("space") || t.contains("disk") || t.contains("storage")) {
        return Some(SpecialistCmd::DiskUsage);
    }
    let words = t.split_whitespace().count();
    let bare = t.trim_end_matches(" please").trim_end_matches(" about that").trim_end_matches(" about it")
        .trim_end_matches(" on that").trim_start_matches("hmm ").trim_start_matches("wait ");
    if ["are you sure", "think harder", "double check that", "double-check that", "check that again", "check again",
        "is that right", "is that correct", "are you certain"].contains(&bare) {
        return Some(SpecialistCmd::ThinkHarder);
    }
    // Starting a job
    const THINK: &[&str] = &["think hard", "think harder about", "think carefully", "think deeply", "think it through",
                             "use your big brain", "big brain", "solve this properly", "work this out properly",
                             "prove that", "reason carefully"];
    if THINK.iter().any(|p| t.contains(p)) && words >= 4 {
        return Some(SpecialistCmd::Start(text.trim().to_string()));
    }
    let analyse = (t.contains("analyze") || t.contains("analyse"))
        && ["spreadsheet", "csv", "excel", "xlsx", "the data", "this data", "my data", "data in", "data from"].iter().any(|n| t.contains(n));
    let verb = SPEC_VERBS.iter().any(|v| t.starts_with(v) || t.contains(&format!(" {v} ")) || t.contains(&format!("me {v}")));
    let noun = SPEC_NOUNS.iter().any(|n| {
        // whole words: "stl" must not match inside "listless"
        t.split(|c: char| !c.is_alphanumeric() && c != ' ').any(|chunk| {
            let c = format!(" {chunk} ");
            c.contains(&format!(" {n} "))
        })
    });
    let report = (t.contains("write") || t.contains("make") || t.contains("prepare"))
        && (t.contains("report on") || t.contains("report about") || t.contains("an essay"));
    // things other paths own: email, messages, notes, the system check's report
    const NOT: &[&str] = &["email", "e-mail", "message", "text to", "reminder", "note", "tweet", "the plan",
                           "system report", "show me the report", "shortcut"];
    if NOT.iter().any(|w| t.contains(w)) && !analyse {
        return None;
    }
    if analyse || report || (verb && noun) {
        return Some(SpecialistCmd::Start(text.trim().to_string()));
    }
    None
}

/// "look up how to X", "google how to X and do it", "find out how to X" → X.
pub fn howto_request(text: &str) -> Option<String> {
    let t = lower(text);
    let t = t.trim().trim_end_matches(['.', '?', '!']);
    const LEADS: &[&str] = &[
        "look up how to ", "look up how do i ", "google how to ", "google how do i ",
        "search how to ", "search for how to ", "search online how to ", "find out how to ",
        "figure out how to ", "learn how to ", "check online how to ", "check how to ",
    ];
    let (_, rest) = LEADS.iter().find_map(|l| t.find(l).map(|i| (i, &t[i + l.len()..])))?;
    let mut task = rest.trim().to_string();
    for tail in [" and do it", " and then do it", " and do that", " and then do that", " for me", " please"] {
        if let Some(stripped) = task.strip_suffix(tail) {
            task = stripped.trim().to_string();
        }
    }
    if task.is_empty() { None } else { Some(task) }
}

/// A command that starts with the wake word: "Demascus, open YouTube" → Some("open YouTube"),
/// "Hey Demascus." → Some(""). None when it doesn't start with the wake word — a wake word
/// later in the sentence (a file name, "put on the mask") is just part of the command.
pub fn strip_wake_prefix(text: &str) -> Option<String> {
    const WAKE: &[&str] = &[
        "demascas", "demascus", "damascus", "damaskus", "de mascas", "the mascus", "dimascas",
        "dimascus", "da mascas", "damasco", "demasco", "mascas", "mascus",
    ];
    let trimmed = text.trim_start_matches(|c: char| !c.is_alphanumeric());
    let t = lower(trimmed);
    let mut start = 0;
    for lead in ["hey ", "hi ", "okay ", "ok ", "hide "] {   // "hide mascus" = whisper's "hi Demascus"
        if t.starts_with(lead) {
            start = lead.len();
            break;
        }
    }
    // The wake word at `at`, ending at a word boundary ("demascas_terminal_test" is a file name)
    let wake_at = |at: usize| -> Option<usize> {
        let w = WAKE.iter().filter(|w| t[at..].starts_with(*w)).max_by_key(|w| w.len())?;
        let end = at + w.len();
        (!t[end..].chars().next().is_some_and(|c| c.is_alphanumeric() || c == '_')).then_some(end)
    };
    let mut end = wake_at(start)?;
    // "Damascus, Damascus" — people repeat it when they're not sure it heard
    loop {
        let skip = t[end..].len() - t[end..].trim_start_matches(|c: char| !c.is_alphanumeric()).len();
        match wake_at(end + skip) {
            Some(next) => end = next,
            None => break,
        }
    }
    Some(trimmed[end..].trim_start_matches(|c: char| !c.is_alphanumeric()).trim_end().to_string())
}

/// Detect whisper.cpp hallucinations — phantom transcriptions from silence/noise.
pub fn is_hallucination(text: &str) -> bool {
    let t = lower(text);
    let t = t.trim_matches(|c: char| c.is_ascii() && crate::util::is_c_space(c as u8));
    if t.is_empty() {
        return true;
    }
    const KNOWN: &[&str] = &[
        "[blank_audio]", "blank_audio", "blank audio",
        "thank you.", "thank you", "thanks for watching.",
        "thanks for watching", "thank you for watching.",
        "thank you for watching", "like and subscribe",
        "subscribe", "you",
        "the end.", "the end", "...", "..", ".",
        "silence", "[silence]", "(silence)",
        "[music]", "(music)", "(upbeat music)", "(soft music)",
        "[no audio]", "(no audio)",
        "[inaudible]", "(inaudible)",
    ];
    if KNOWN.contains(&t) {
        return true;
    }
    let b = t.as_bytes();
    if b.len() >= 3
        && ((b[0] == b'[' && b[b.len() - 1] == b']') || (b[0] == b'(' && b[b.len() - 1] == b')'))
    {
        return true;
    }
    // Very short junk (≤ 2 alphanumeric chars)
    b.iter().filter(|c| c.is_ascii_alphanumeric()).count() <= 2
}

/// Whisper's labels for sounds that aren't words: "(speaking in foreign language)", "[music]", "(chattering)".
/// Narrower than `is_hallucination` — a short real answer ("no", "ok") is never one.
pub fn is_noise_label(text: &str) -> bool {
    let t = text.trim().trim_end_matches(['.', '!']);
    t.len() >= 3 && ((t.starts_with('(') && t.ends_with(')')) || (t.starts_with('[') && t.ends_with(']')))
}

/// Fixes common Whisper artifacts before routing (never touches normal words).
pub fn normalize_transcription(raw: &str) -> String {
    let mut s: Vec<u8> = raw.as_bytes().to_vec();
    if s.is_empty() {
        return String::new();
    }

    // ── STEP 1: strip ONE leading filler word followed by ',' or '.' ──
    {
        const FILLERS: &[&str] = &["alright", "right", "okay", "so", "well", "um", "uh"];
        let sl = s.to_ascii_lowercase();
        for f in FILLERS {
            let f = f.as_bytes();
            if sl.len() > f.len() + 1 && sl.starts_with(f) {
                let next = sl[f.len()];
                if next == b',' || next == b'.' {
                    let mut start = f.len() + 1;
                    while start < s.len() && s[start] == b' ' {
                        start += 1;
                    }
                    if start < s.len() {
                        s = s[start..].to_vec();
                    }
                    break;
                }
            }
        }
    }

    let alpha = |c: u8| c.is_ascii_alphabetic();
    let digit = |c: u8| c.is_ascii_digit();

    // ── STEP 2: collapse spelled-out letters "S, I, H" / "S-I-H" → "SIH" ──
    {
        let mut result = Vec::with_capacity(s.len());
        let mut i = 0;
        while i < s.len() {
            let at_boundary = i == 0 || !alpha(s[i - 1]);
            let is_single_alpha = alpha(s[i]) && (i + 1 >= s.len() || !alpha(s[i + 1]));
            if at_boundary && is_single_alpha {
                let mut letters = vec![s[i].to_ascii_uppercase()];
                let mut j = i + 1;
                while j < s.len() {
                    if s[j] == b',' || s[j] == b'-' {
                        let mut k = j + 1;
                        while k < s.len() && s[k] == b' ' && k - j <= 2 {
                            k += 1;
                        }
                        if k < s.len() && alpha(s[k]) && (k + 1 >= s.len() || !alpha(s[k + 1])) {
                            letters.push(s[k].to_ascii_uppercase());
                            j = k + 1;
                            continue;
                        }
                    }
                    break;
                }
                if letters.len() >= 2 {
                    result.extend_from_slice(&letters);
                    i = j;
                } else {
                    result.push(s[i]);
                    i += 1;
                }
            } else {
                result.push(s[i]);
                i += 1;
            }
        }
        s = result;
    }

    // ── STEP 3: collapse comma-separated single digits "2, 0, 2, 5" → "2025" ──
    {
        let mut result = Vec::with_capacity(s.len());
        let mut i = 0;
        while i < s.len() {
            if digit(s[i]) && (i + 1 >= s.len() || !digit(s[i + 1])) {
                let mut digits = vec![s[i]];
                let mut j = i + 1;
                while j < s.len() {
                    if s[j] == b',' {
                        let mut k = j + 1;
                        while k < s.len() && s[k] == b' ' && k - j <= 2 {
                            k += 1;
                        }
                        if k < s.len() && digit(s[k]) && (k + 1 >= s.len() || !digit(s[k + 1])) {
                            digits.push(s[k]);
                            j = k + 1;
                            continue;
                        }
                    }
                    break;
                }
                if digits.len() >= 2 {
                    result.extend_from_slice(&digits);
                    i = j;
                } else {
                    result.push(s[i]);
                    i += 1;
                }
            } else {
                result.push(s[i]);
                i += 1;
            }
        }
        s = result;
    }

    // ── STEP 4: [FILE] tag ──
    {
        const EXT_WORDS: &[&str] =
            &["pdf", "ppt", "pptx", "doc", "docx", "xls", "xlsx", "mp4", "mp3", "zip", "txt", "jpg", "png", "csv"];
        const GENERIC_PRECEDES: &[&str] =
            &["a", "the", "my", "this", "that", "any", "some", "an", "opening", "open", "find", "search"];
        const ACTION_WORDS: &[&str] = &["open", "find", "search", "locate", "look"];

        let sl = s.to_ascii_lowercase();
        let sl_str = String::from_utf8_lossy(&sl);
        if ACTION_WORDS.iter().any(|a| sl_str.contains(a)) {
            let tokens: Vec<&[u8]> =
                sl.split(|&c| c == b' ' || c == b',' || c == b'.').filter(|t| !t.is_empty()).collect();
            let mut should_tag = false;
            for ti in 0..tokens.len() {
                if !EXT_WORDS.iter().any(|e| e.as_bytes() == tokens[ti]) {
                    continue;
                }
                if ti == 0 {
                    continue;
                }
                if GENERIC_PRECEDES.iter().any(|g| g.as_bytes() == tokens[ti - 1]) {
                    continue;
                }
                should_tag = true;
                break;
            }
            if should_tag {
                while matches!(s.last(), Some(b'.' | b',' | b' ')) {
                    s.pop();
                }
                s.extend_from_slice(b" [FILE]");
            }
        }
    }

    // ── STEP 5: trim trailing periods and surrounding spaces ──
    while s.last() == Some(&b'.') {
        s.pop();
    }
    let start = s.iter().position(|&c| c != b' ').unwrap_or(s.len());
    s.drain(..start);
    while s.last() == Some(&b' ') {
        s.pop();
    }
    unread_misheard(&String::from_utf8_lossy(&s))
}

/// Whisper hears "unread messages" as "100 messages" ("check for any 100 messages on WhatsApp" — three times on
/// 2026-11-25). Only next to messaging words, where a literal "100 messages" is very unlikely.
fn unread_misheard(text: &str) -> String {
    let l = lower(text);
    let messaging = ["whatsapp", "telegram", "messages", "chats", "inbox", "mail"].iter().any(|w| l.contains(w));
    if !messaging {
        return text.to_string();
    }
    let mut out = text.to_string();
    for wrong in ["100 messages", "hundred messages", "100 message", "100 chats", "100 mails"] {
        if let Some(i) = lower(&out).find(wrong) {
            let fixed = if wrong.ends_with("chats") { "unread chats" } else if wrong.ends_with("mails") { "unread mails" }
                        else { "unread messages" };
            out.replace_range(i..i + wrong.len(), fixed);
        }
    }
    out
}

/// Detect dismissal / stop commands.
pub fn is_dismiss(text: &str) -> bool {
    // A clause made only of these words is a dismissal ("stop", "go to sleep", "that's all thanks",
    // "...I said, stop"). Commands that merely contain one ("stop the docker service",
    // "run sleep 40", "is it done downloading", "nearby") are not.
    const VOCAB: &[&str] = &[
        "stop", "shut", "up", "be", "quiet", "go", "to", "sleep", "goodbye", "good", "bye",
        "that's", "thats", "that", "is", "all", "it", "never", "mind", "nevermind", "nah",
        "can", "you", "talking", "enough", "i'm", "im", "done", "we're", "away", "stand", "by",
        "standing", "thanks", "thank", "no", "please", "now", "okay", "ok", "just", "hey", "for",
        "now.", "the", "moment", "demascas", "demascus", "damascus", "on", "standby",
    ];
    const KEY: &[&str] = &[
        "stop", "quiet", "sleep", "goodbye", "bye", "never", "nevermind", "nah", "enough", "done",
        "away", "stand", "standing", "standby", "that's", "thats", "shut", "thanks", "thank",
    ];
    let t = lower(text);
    t.split(|c: char| matches!(c, '.' | ',' | '!' | '?' | ';' | '\n')).any(|clause| {
        let words: Vec<&str> = clause.split_whitespace().collect();
        !words.is_empty()
            && words.len() <= 5
            && words.iter().all(|w| VOCAB.contains(w))
            && words.iter().any(|w| KEY.contains(w))
            // "thank you" alone is politeness, not a dismissal
            && !(words.iter().all(|w| matches!(*w, "thanks" | "thank" | "you" | "okay" | "ok")))
    })
}

/// "I don't need you right now, you can be on standby now" — a longer way of saying bye that `is_dismiss`'s
/// all-small-words rule doesn't cover ("beyond standby" is how whisper hears "be on standby").
pub fn wants_standby(text: &str) -> bool {
    if is_dismiss(text) {
        return true;
    }
    let t = lower(text).replace('’', "'");
    if alias_definition(&t).is_some() || t.contains("remember") || t.contains("when i say") || t.contains("if i say") {
        return false;
    }
    const PHRASES: &[&str] = &["be on standby", "beyond standby", "go on standby", "go to standby", "into standby",
                               "standby mode", "on standby now", "on standby for now", "don't need you right now",
                               "don't need you now", "don't need you for now", "don't need you anymore",
                               "go back to sleep", "you can rest now"];
    PHRASES.iter().any(|p| t.contains(p))
}

fn plain_words(text: &str) -> String {
    lower(text)
        .replace('’', "'")
        .split(|c: char| !(c.is_alphanumeric() || c == '\''))
        .filter(|w| !w.is_empty())
        .collect::<Vec<_>>()
        .join(" ")
}

/// "from now on, remember, if I say that be on standby, then it means I'm saying you bye"
/// → ("be on standby", "bye"). Only standing instructions (from now on / remember / whenever / every time).
pub fn alias_definition(text: &str) -> Option<(String, String)> {
    let t = lower(text).replace('’', "'");
    if !["from now on", "remember", "whenever", "every time", "each time"].iter().any(|w| t.contains(w)) {
        return None;
    }
    const STARTS: &[&str] = &["whenever i say ", "when i say ", "if i say ", "every time i say ", "each time i say ",
                              "if i tell you ", "when i tell you "];
    let (i, n) = STARTS.iter().filter_map(|s| t.find(s).map(|i| (i, s.len()))).min_by_key(|&(i, _)| i)?;
    let rest = &t[i + n..];
    const SEPS: &[&str] = &[", then it means ", " then it means ", ", it means ", " it means ", " that means ",
                            " means ", ", then ", " then ", ", "];
    let (j, m) = SEPS
        .iter()
        .filter_map(|s| rest.find(s).map(|j| (j, s.len())))
        .min_by_key(|&(j, m)| (j, usize::MAX - m))?;
    let mut say = plain_words(&rest[..j]);
    for lead in ["that ", "the word ", "the words ", "the phrase "] {
        if say.starts_with(lead) && say.split(' ').count() > 2 {
            say = say[lead.len()..].to_string();
        }
    }
    let mut means = plain_words(&rest[j + m..]);
    loop {
        let before = means.clone();
        for lead in ["it means ", "that means ", "means ", "then ", "i'm saying ", "i am saying ", "i want you to ",
                     "you should ", "you have to ", "please ", "to ", "do ", "you ", "say "] {
            if means.starts_with(lead) && means.len() > lead.len() {
                means = means[lead.len()..].to_string();
            }
        }
        if means == before {
            break;
        }
    }
    let n_say = say.split(' ').count();
    (!say.is_empty() && !means.is_empty() && n_say <= 6 && say != means).then_some((say, means))
}

/// The meaning of a phrase the user defined, when the utterance is that phrase (give or take a few words).
pub fn apply_alias(text: &str, aliases: &[(String, String)]) -> Option<String> {
    let t = plain_words(text);
    let n = t.split(' ').count();
    aliases
        .iter()
        .filter(|(say, _)| {
            t == *say || (format!(" {t} ").contains(&format!(" {say} ")) && n <= say.split(' ').count() + 3)
        })
        .max_by_key(|(say, _)| say.len())
        .map(|(_, means)| means.clone())
}

pub fn find_bytes(hay: &[u8], needle: &[u8], from: usize) -> Option<usize> {
    if from > hay.len() {
        return None;
    }
    hay[from..].windows(needle.len()).position(|w| w == needle).map(|p| p + from)
}

/// The planner's fallback message extraction from a Python dict repr.
pub fn extract_message_repr(result: &str, default: &str) -> String {
    let b = result.as_bytes();
    let mpos = find_bytes(b, b"'message':", 0).or_else(|| find_bytes(b, b"\"message\":", 0));
    if let Some(m) = mpos {
        let mut mpos = m + 10;
        while mpos < b.len() && b[mpos] == b' ' {
            mpos += 1;
        }
        // Python quotes with " when the text has an apostrophe ("I can't see…")
        let Some(&quote) = b.get(mpos).filter(|q| matches!(q, b'\'' | b'"')) else {
            return default.to_string();
        };
        let start = mpos + 1;
        let mut end = start;
        while end < b.len() && !(b[end] == quote && b[end - 1] != b'\\') {
            end += 1;
        }
        if end < b.len() {
            return String::from_utf8_lossy(&b[start..end]).replace("\\'", "'").replace("\\n", " ");
        }
    }
    default.to_string()
}

/// Tab questions answered without the LLM (PATH 1.9).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TabCmd {
    /// "how many tabs are open", "what tabs do I have open", "list my tabs"
    Summary,
    /// "close the duplicate tabs"
    CloseDuplicates,
}

pub fn tab_command(text: &str) -> Option<TabCmd> {
    let t = lower(text);
    let words: Vec<&str> = t.split(|c: char| !c.is_alphanumeric() && c != '\'').filter(|w| !w.is_empty()).collect();
    if !words.iter().any(|w| matches!(*w, "tab" | "tabs")) {
        return None;
    }
    let has = |w: &str| words.contains(&w);
    if (has("duplicate") || has("duplicates") || has("duplicated")) && (has("close") || has("remove") || has("kill")) {
        return Some(TabCmd::CloseDuplicates);
    }
    let asks = t.contains("how many") || t.contains("which tabs") || t.contains("what tabs")
        || ((has("list") || has("count")) && has("tabs"));
    // An instruction starts with its verb ("open a new tab"); in a question "open" is a state
    let first = words.iter().find(|w| !matches!(**w, "please" | "can" | "could" | "you" | "hey" | "okay" | "ok"));
    let acts = first.is_some_and(|w| matches!(*w, "close" | "open" | "switch" | "go" | "move" | "reload" | "pin" | "new"));
    if asks && !acts {
        return Some(TabCmd::Summary);
    }
    None
}

/// `on_sentence` filter: true when the sentence should not be spoken.
pub fn sentence_filter(sentence: &str) -> Option<&'static str> {
    if let Some(pos) = sentence.bytes().position(|c| c != b' ' && c != b'\t' && c != b'\n') {
        if sentence.as_bytes()[pos] == b'{' {
            return Some("filtered JSON");
        }
    }
    let l = lower(sentence);
    const SKIP_PHRASES: &[&str] = &[
        "press enter", "pressed enter",
        "pressing ", "clicked ",
        "clicking ", "typed ",
        "typing ", "scrolled ",
        "scrolling ", "keystroke",
        "key code", "keyboard shortcut",
        "the terminal should",
        "you can now search",
        "you can now browse",
        "what would you like to do next",
        "command you entered",
    ];
    if SKIP_PHRASES.iter().any(|p| l.contains(p)) {
        return Some("filtered chatter");
    }
    None
}

/// "no, no, I want you to run it", "yes go ahead", "do it" — said right after an approval question went
/// unanswered. A leading "no" here corrects the cancellation; only an explicit refusal counts as one.
pub fn is_go_ahead(text: &str) -> bool {
    let l = lower(text).replace('’', "'");
    let has = |ws: &[&str]| ws.iter().any(|w| l.contains(w));
    if has(&["don't", "do not", "cancel", "stop", "never mind", "not now", "leave it", "forget it"]) {
        return false;
    }
    if has(&["run it", "run that", "do it", "do that", "go ahead", "proceed", "execute it", "carry on",
             "you can run", "please run", "want you to run", "go for it", "approve", "i said yes"]) {
        return true;
    }
    let words: Vec<&str> = l.split(|c: char| !c.is_alphanumeric()).filter(|w| !w.is_empty()).collect();
    words.len() <= 4 && words.iter().any(|w| matches!(*w, "yes" | "yeah" | "yep" | "yup" | "sure" | "ok" | "okay"))
}

/// The fast path has no tools. A sentence where it pretends to act ("I'm generating the solution in your
/// editor", "the code is compiling in the background"), claims it can't ("I can't access your screen"), reads
/// code aloud, or hands over ("let me handle that") means the request needed the tool path: the daemon stops
/// the stream before the sentence is spoken and re-runs the request there. Code decides — the 4B ignored the
/// prompt's "say 'Let me handle that'" rule every time in the 2026-11-25 log.
pub fn fast_reply_overreach(sentence: &str) -> bool {
    let l = lower(sentence).replace('’', "'");
    let has = |ws: &[&str]| ws.iter().any(|w| l.contains(w));
    if has(&["let me handle that", "```", "running in the background", "compiling", "for security reasons"]) {
        return true;
    }
    const CANT: &[&str] = &["i can't ", "i cannot ", "i can not ", "i'm unable", "i am unable", "i'm not able",
                            "i am not able", "i don't have access", "i do not have access", "i don't have the ability",
                            "beyond my capabilities", "i'm not allowed", "i am not allowed"];
    if has(CANT) && !has(&["can't wait", "can't believe", "can't help but", "cannot wait"]) {
        return true;
    }
    const ME: &[&str] = &["i'm ", "i am ", "i've ", "i have ", "i'll ", "i will ", "i just ", "i see ", "i can see",
                          "i'm now", "i'd "];
    const PLACE: &[&str] = &["editor", "cursor", "your screen", "on screen", "terminal", "browser", "clipboard",
                             "in the background", "your file", "the file", "window", " tab", "the page"];
    has(ME) && has(PLACE)
}

/// `sentence.substr(0, 80)` for log lines.
pub fn head80(s: &str) -> &str {
    prefix(s, 80)
}

#[cfg(test)]
mod tests {
    use super::{assignment_command as a_cmd, doctor_command as d_cmd, howto_request as h_req, media_command as m_cmd,
                specialist_command as s_cmd, trouble_command as t_cmd, undo_command as u_cmd};

    /// Which fixed route catches a phrase, in main.rs's order (PATH 0.3 → 0.6); "-" = the LLM paths decide.
    pub(super) fn route(p: &str) -> &'static str {
        if m_cmd(p).is_some() { "media" }
        else if u_cmd(p).is_some() { "undo" }
        else if d_cmd(p).is_some() { "doctor" }
        else if t_cmd(p).is_some() { "trouble" }
        else if a_cmd(p).is_some() { "assignment" }
        else if s_cmd(p).is_some() { "specialist" }
        else if h_req(p).is_some() { "howto" }
        else { "-" }
    }

    /// Each everyday request lands on exactly one fixed route, or falls through to the LLM paths ("-") where the
    /// tool router picks the tool (device questions, web answers, research — see scripts/router_check.py).
    #[test]
    fn routing_table() {
        let table = [
            ("play despacito", "media"),
            ("pause", "media"),
            ("next song", "media"),
            ("undo that", "undo"),
            ("undo everything since 3 pm", "undo"),
            ("what did you change today", "undo"),
            ("check my system", "doctor"),
            ("scan for viruses", "doctor"),
            ("fix the problems", "doctor"),
            ("my wifi keeps dropping", "trouble"),
            ("you stopped talking", "trouble"),
            ("my laptop is slow", "trouble"),
            ("why isn't my arduino showing up", "-"),
            ("is my phone working", "-"),
            ("make a presentation about solar energy", "specialist"),
            ("write an essay on climate change", "specialist"),
            ("think hard about whether to buy a car", "specialist"),
            ("how's the thinking going", "specialist"),
            ("stop thinking", "specialist"),
            ("design a pcb for a 555 timer", "specialist"),
            ("do this assignment", "assignment"),
            ("look up how to change the wallpaper", "howto"),
            ("google how to install docker", "howto"),
            ("search for the latest kernel version", "-"),
            ("what's the weather", "-"),
            ("what's connected to my laptop", "-"),
            ("copy the photos from my phone", "-"),
            ("send this file to my other laptop", "-"),
            ("how prepared are you", "-"),
            ("what are you watching", "-"),
            ("research the history of rome", "-"),
            ("find out about the new iphone", "-"),
            ("who won the match yesterday", "-"),
            ("open spotify", "-"),
            ("close this tab", "-"),
            ("explain how a transistor works", "-"),
        ];
        let wrong: Vec<String> = table
            .iter()
            .filter(|(p, want)| route(p) != *want)
            .map(|(p, want)| format!("{p}: {} (want {want})", route(p)))
            .collect();
        assert!(wrong.is_empty(), "misrouted: {wrong:#?}");
    }

    use super::{assignment_command, AssignmentCmd::*};

    #[test]
    fn assignment_commands() {
        let cases = [
            ("Do this assignment for me", Some(Start)),
            ("can you solve this problem in C++", Some(Start)),
            ("in my current browser window there is a codechef assignment open, write the code", Some(Start)),
            ("answer this quiz", Some(Start)),
            ("submit the assignment", Some(Submit)),
            ("cancel the assignment", Some(Cancel)),
            ("stop working on the homework", Some(Cancel)),
            ("how's the assignment going", Some(Status)),
            ("what is the weather today", None),
            ("open youtube", None),
            ("I have an assignment due tomorrow", None),
            ("solve 2 plus 2", None),
            // 2026-11-25 log: these went to the fast path, which pretended to type the code
            ("I want you to write the code where my cursor is blinking right now", Some(Start)),
            ("go ahead and write solution into the editor", Some(Start)),
            ("well now I am allowing you to write the specific code in the editor", Some(Start)),
            ("ok so in the Brave browser where there's a coding assessment related to gas station, I want you to \
              solve that question and write the code where the cursor is blinking right now", Some(Start)),
            ("all right, see, you can see that on my screen currently there is a coding assessment written, \
              I wanted to write the logic for it,", Some(Start)),
            ("I have pasted the problem into the textbox, now I want you to write the code for it", Some(Start)),
            ("I have currently opened a coding problem on my browser and I want to look at it and generate a \
              solution for it in the code editor which is opened in Brave", Some(Start)),
            ("why are you not able to write in the editor itself?", None),
            ("open the code editor", None),
            ("what do you think about that problem", None),
        ];
        for (text, want) in cases {
            assert_eq!(assignment_command(text), want, "{text}");
        }
    }

    #[test]
    fn unread_is_not_a_hundred() {
        use super::normalize_transcription as n;
        assert_eq!(n("check for my WhatsApp messages if there are any 100 messages left"),
                   "check for my WhatsApp messages if there are any unread messages left");
        assert_eq!(n("I want to look for 100 messages in the WhatsApp tab"), "I want to look for unread messages in the WhatsApp tab");
        assert_eq!(n("set a timer for 100 seconds"), "set a timer for 100 seconds");
    }

    #[test]
    fn task_status_questions_while_a_task_runs() {
        use super::{screen_task_command as stc, TaskCmd};
        for q in ["tell me about the progress", "are you working on the problem I asked for?", "how far along are you"] {
            assert!(matches!(stc(q, true), Some(TaskCmd::Status)), "{q}");
            assert!(!matches!(stc(q, false), Some(TaskCmd::Status)), "{q} (no task)");
        }
    }

    #[test]
    fn reflexes_are_short_and_unqualified() {
        use super::{is_correction, is_reflex};
        for yes in ["pause", "open youtube", "undo that", "check my system", "next song", "stop thinking"] {
            assert!(is_reflex(yes), "{yes}");
        }
        // 2026-11-25: these were taken by the first keyword rule that matched
        for no in ["I just need some help regarding an update, can you check for updates for my system?",
                   "I want you to fix the above problems, but leave the freeing of space",
                   "fix the problems but don't free space", "open spotify and tell me which song I searched for"] {
            assert!(!is_reflex(no), "{no}");
        }
        assert!(is_correction("no, I meant only the updates") && is_correction("that's not what I asked"));
        // 2026-11-25: noise labels answered a yes/no question; a short real answer must survive
        use super::is_noise_label;
        assert!(is_noise_label("(speaking in foreign language)") && is_noise_label("[Music]") && is_noise_label("(chattering)."));
        assert!(!is_noise_label("no") && !is_noise_label("ok") && !is_noise_label("yes (please)"));
        assert!(!is_correction("now open youtube") && !is_correction("notify me at 5"));
    }

    #[test]
    fn chat_commands() {
        use super::chat_command as cc;
        // 2026-11-25 log: a "Draft"/URL/app-open mess instead of opening the chat
        assert_eq!(cc("I want you to open the chat with the name Rohan Mehta", false),
                   Some(("Rohan Mehta".into(), "whatsapp".into())));
        assert_eq!(cc("I want you to open the chat and WhatsApp by the name of Rohan Mehta", false),
                   Some(("Rohan Mehta".into(), "whatsapp".into())));
        assert_eq!(cc("check for the chat named Rohan Mehta", false), Some(("Rohan Mehta".into(), "whatsapp".into())));
        assert_eq!(cc("I meant that you open Rohan's chat in WhatsApp", false), Some(("Rohan".into(), "whatsapp".into())));
        assert_eq!(cc("ok, open that chat", true), Some((String::new(), "whatsapp".into())));
        assert_eq!(cc("open that chat", false), None);
        assert_eq!(cc("open my chat with Riya on telegram", false), Some(("Riya".into(), "telegram".into())));
        assert_eq!(cc("send a message to Riya on whatsapp", false), None);
        assert_eq!(cc("open chatgpt", false), None);
        assert_eq!(cc("search for the chat with the keyword Rohan", false), Some(("Rohan".into(), "whatsapp".into())));
    }

    #[test]
    fn advice_requests() {
        use super::advice_request as adv;
        // 2026-11-25 log: planned as tool steps (activity log + search) and answered vaguely
        assert!(adv("Kabir needs a little bit of guidance in the field of data science and he needs your help, can \
                     you guide him in what he must start with by learning in data science?", false));
        assert!(adv("these are really vague terms, I wanted to explain more explicitly about what you should plan next", true));
        assert!(adv("what I wanted to do is go a little bit more deeper into the time series domain in data science and \
                     tell my friend, give my friend a little guidance", false));
        assert!(!adv("these are really vague terms", false));
        assert!(!adv("open spotify and tell me which song I searched for", false));
        assert!(!adv("my wifi keeps dropping, guide me", false));
    }

    #[test]
    fn session_permission_phrases() {
        use super::session_permission as sp;
        // 2026-11-25 log: both were planned as "acknowledge the policy" and judged "not done"
        assert_eq!(sp("first of all you don't need to ask me for the permissions all the time, if I give you the \
                       permission once, you should assume that I have given permission for you for the whole session"),
                   Some(true));
        assert_eq!(sp("I mean that if I have given you permission once, then it means that you have the permission \
                       for the whole session, alright, so you don't need to ask me for the permissions again and again"),
                   Some(true));
        assert_eq!(sp("okay, ask me before doing things again"), Some(false));
        assert_eq!(sp("do you need permission to open my camera?"), None);
        assert_eq!(sp("open youtube"), None);
    }

    #[test]
    fn screen_tasks() {
        use super::{screen_task_command as st, TaskCmd::*};
        for (text, recent, want) in [
            ("read the screen, understand the context and then write the solution where my cursor is", false, Some(Start)),
            ("look at this error in my terminal and tell me what's wrong", false, Some(Start)),
            ("check this email on my screen and write a reply", false, Some(Start)),
            ("how's the task going", false, Some(Status)),
            ("what are you doing", true, Some(Status)),
            ("what are you doing", false, None),
            ("stop the task", false, Some(Cancel)),
            ("continue the task", false, Some(Continue)),
            ("use python instead", true, Some(FollowUp)),
            ("the code is wrong, fix it", true, Some(FollowUp)),
            ("use python instead", false, None),
            ("open youtube", true, None),
            ("read it out loud", false, None),
            ("what is the weather", true, None),
            // 2026-11-25 log: these went to the fast path / deep intent / a planner that never read the tab
            ("ok, so what I want you to do is, can you see that, if I have received any messages on WhatsApp through \
              my Brave browser?", false, Some(Start)),
            ("check for unread messages on my whatsapp which is open in Brave browser", false, Some(Start)),
            ("I want to look for 100 messages in the WhatsApp tab", false, Some(Start)),
            ("send a message to mom on whatsapp", false, None),
        ] {
            assert_eq!(st(text, recent), want, "{text} (recent: {recent})");
        }
    }

    #[test]
    fn standby_and_aliases() {
        use super::{alias_definition, apply_alias, wants_standby};
        // 2026-11-25 log
        let def = alias_definition("from now on, remember, if I say that be on standby, then it means I'm saying you bye");
        assert_eq!(def, Some(("be on standby".into(), "bye".into())));
        assert_eq!(alias_definition("whenever I say movie time, open netflix"),
                   Some(("movie time".into(), "open netflix".into())));
        assert_eq!(alias_definition("if I say stop, what happens?"), None);
        assert_eq!(alias_definition("what is the weather"), None);
        let aliases = vec![("be on standby".to_string(), "bye".to_string()), ("movie time".into(), "open netflix".into())];
        assert_eq!(apply_alias("Be on standby.", &aliases), Some("bye".into()));
        assert_eq!(apply_alias("okay movie time", &aliases), Some("open netflix".into()));
        assert_eq!(apply_alias("what time does the movie start", &aliases), None);
        for yes in ["I don't need you right now so you can be on standby now", "beyond standby",
                    "I just want you to be on standby for now", "go on standby"] {
            assert!(wants_standby(yes), "{yes}");
        }
        for no in ["from now on, remember, if I say that be on standby, then it means I'm saying you bye",
                   "what does standby power mean", "open youtube"] {
            assert!(!wants_standby(no), "{no}");
        }
    }

    #[test]
    fn go_ahead_after_a_missed_question() {
        use super::is_go_ahead;
        for yes in ["no, no, I want you to run it", "yes", "yeah go ahead", "do it", "okay run it", "please run that"] {
            assert!(is_go_ahead(yes), "{yes}");
        }
        for no in ["no don't run it", "cancel that", "what is the weather", "never mind", "can you open that script in a text editor?",
                   "yes I want you to tell me what is currently open on my screen right now"] {
            assert!(!is_go_ahead(no), "{no}");
        }
    }

    #[test]
    fn fast_path_overreach() {
        use super::fast_reply_overreach as over;
        // every one of these was spoken by the fast path in the 2026-11-25 log
        for bad in [
            "Daksh, I see your cursor is positioned right at the start of the `main` function for that Gas Station problem.",
            " Since I can't type directly into your editor,",
            "Alright, Daksh, I'm generating the complete C++ solution right now in your editor.",
            "The code is compiling and running in the background,",
            "I can't directly edit your files or click buttons because I'm running locally without those specific tools enabled right now.",
            "I can't navigate to your browser or edit the code directly for you.",
            "but I can't access your screen or edit files directly for security reasons.",
            "```cpp\n#include <iostream>",
            "I can't execute code directly for you,",
            "I don't have access to past plans or scripts I created before.",
            "Let me handle that for you.",
        ] {
            assert!(over(bad), "{bad}");
        }
        for ok in [
            "I'm here with Daksh, ready to help you out anytime.",
            "Just let me know what's on your mind this morning.",
            "Hm? Did I miss something, or are you just thinking out loud?",
            "The capital of France is Paris.",
            "I can't wait to hear how it goes!",
            "I'll remember that you like jazz.",
            "Why did the scarecrow win an award? Because he was outstanding in his field.",
        ] {
            assert!(!over(ok), "{ok}");
        }
    }

    #[test]
    fn dismissals() {
        use super::is_dismiss;
        for yes in ["stop", "Stop!", "go to sleep", "that's all, thanks", "Okay, that's it.",
                    "I'm sorry, what is the pop-up word? Yeah, stop, stop. I said, stop", "never mind",
                    "bye", "goodbye", "we're done", "shut up", "be quiet please", "stand by",
                    "okay, go on standby now", "standby"] {
            assert!(is_dismiss(yes), "{yes}");
        }
        for no in ["run the command sleep 40 in the terminal", "stop the docker service",
                   "is it done downloading", "show me nearby restaurants", "thank you",
                   "is that enough memory for the build", "open youtube", "go on"] {
            assert!(!is_dismiss(no), "{no}");
        }
    }

    #[test]
    fn media_commands() {
        use super::{media_command, MediaCmd::*};
        let cases = [
            ("pause the current running song", Some(Control("pause"))),
            ("the song didn't pause, pause the song", Some(Control("pause"))),
            ("YouTube is still open, pause this", Some(Control("pause"))),
            ("pause", Some(Control("pause"))),
            ("resume the music", Some(Control("play"))),
            ("next song", Some(Control("next"))),
            ("skip this one", Some(Control("next"))),
            ("stop the music", Some(Control("pause"))),
            ("play mere bina", Some(PlaySong("mere bina".into()))),
            ("Play the song \"Mere Bina\" in YouTube.com in my Brave browser", Some(PlaySong("mere bina".into()))),
            ("can you play tum hi ho on youtube", Some(PlaySong("tum hi ho".into()))),
            ("play it", None),
            ("pause the download in my terminal", None),
            ("what should I play tonight", None),
            ("display settings", None),
        ];
        for (text, want) in cases {
            assert_eq!(media_command(text), want, "{text}");
        }
    }

    #[test]
    fn doctor_commands() {
        use super::{doctor_command, DoctorCmd::*};
        let cases = [
            ("check my system", Some(Quick)),
            ("can you run a system check", Some(Quick)),
            ("optimize my laptop", Some(Quick)),
            ("speed up my computer please", Some(Quick)),
            ("are there any errors on my system", Some(Quick)),
            ("look for broken files on my computer", Some(Quick)),
            ("scan my computer for viruses", Some(Deep)),
            ("check for malware", Some(Deep)),
            ("do a deep scan", Some(Deep)),
            ("how's the system check going", Some(Status)),
            ("is the scan done", Some(Status)),
            ("show me the report", Some(Report)),
            ("fix the problems you found", Some(Fix(false))),
            ("fix everything", Some(Fix(true))),
            ("fix my computer", Some(Fix(false))),
            ("stop the scan", Some(Cancel)),
            ("fix the errors in my code", None),
            ("optimize my code", None),
            ("check my email", None),
            ("scan this document", None),
            ("what's the weather", None),
        ];
        for (text, want) in cases {
            assert_eq!(doctor_command(text), want, "{text}");
        }
    }

    #[test]
    fn undo_commands() {
        use super::{undo_command, UndoCmd::*};
        assert_eq!(undo_command("undo that"), Some(That));
        assert_eq!(undo_command("Undo it."), Some(That));
        assert_eq!(undo_command("put it back"), Some(That));
        assert_eq!(undo_command("undo what you just did"), Some(Last));
        assert_eq!(undo_command("revert your last change"), Some(Last));
        assert_eq!(undo_command("undo the fix"), Some(Last));
        assert_eq!(undo_command("undo the plan"), Some(Plan));
        assert_eq!(undo_command("undo everything you did today"), Some(Since("today".into())));
        assert_eq!(undo_command("undo all the changes since 3 pm"), Some(Since("3 pm".into())));
        assert_eq!(undo_command("what did you change today"), Some(List("today".into())));
        for t in ["open the undo history in vscode", "how do I undo a git commit", "what's the weather", "undo the last three paragraphs in my essay please"] {
            assert_eq!(undo_command(t), None, "{t}");
        }
    }

    #[test]
    fn specialist_commands() {
        use super::{specialist_command, SpecialistCmd::*};
        let start = |t: &str| Some(Start(t.to_string()));
        for t in [
            "make a presentation about how solar panels work",
            "create a 10 slide pitch deck for my startup",
            "design a poster for my band's gig on Friday",
            "design a PCB for a 555 timer LED blinker",
            "write verilog for a 4 bit counter",
            "draw a flowchart of the login process",
            "make a 3d model of a phone stand",
            "write an essay about the french revolution",
            "write a report on renewable energy in India",
            "analyze this spreadsheet sales.csv",
            "think hard about whether I should lease or buy a car",
            "prove that the square root of 2 is irrational",
            "write a python program that renames my photos by date",
            "can you make me a flyer for the bake sale",
        ] {
            assert_eq!(specialist_command(t), start(t), "{t}");
        }
        // the paths checked before this one (PATH 0.3–0.5) must leave these alone
        for t in ["make a presentation about how solar panels work", "write a report on renewable energy in India",
                  "design a poster for my band's gig on Friday", "think hard about whether I should lease or buy a car",
                  "analyze this spreadsheet sales.csv", "write verilog for a 4 bit counter"] {
            assert!(super::media_command(t).is_none(), "media: {t}");
            assert!(super::undo_command(t).is_none(), "undo: {t}");
            assert!(super::doctor_command(t).is_none(), "doctor: {t}");
            assert!(super::trouble_command(t).is_none(), "trouble: {t}");
            assert!(super::assignment_command(t).is_none(), "assignment: {t}");
            assert!(super::howto_request(t).is_none(), "howto: {t}");
        }
        assert_eq!(specialist_command("how's the thinking going"), Some(Status));
        assert_eq!(specialist_command("how's the presentation coming along"), Some(Status));
        assert_eq!(specialist_command("is the poster ready"), Some(Status));
        assert_eq!(specialist_command("stop thinking"), Some(Cancel));
        assert_eq!(specialist_command("cancel the poster"), Some(Cancel));
        assert_eq!(specialist_command("do the next steps"), Some(NextSteps));
        assert_eq!(specialist_command("show me the working"), Some(Working));
        assert_eq!(specialist_command("what skills do you have"), Some(Skills));
        assert_eq!(specialist_command("how much space do your skills use"), Some(DiskUsage));
        assert_eq!(specialist_command("are you sure?"), Some(ThinkHarder));
        assert_eq!(specialist_command("think harder"), Some(ThinkHarder));
        assert_eq!(specialist_command("are you sure about that"), Some(ThinkHarder));
        assert_eq!(specialist_command("think harder about chess openings"), start("think harder about chess openings"));
        assert_eq!(specialist_command("really cool"), None);
        for t in [
            "write an email to John about the meeting",
            "open the presentation in my downloads",
            "show me the report",
            "cancel the plan",
            "stop the scan",
            "what time is it",
            "make a note to buy milk",
            "my wifi keeps dropping",
            "write hello in the text box",
            "I feel listless today",
        ] {
            assert_eq!(specialist_command(t), None, "{t}");
        }
    }

    #[test]
    fn trouble_commands() {
        use super::{trouble_command, TroubleCmd::*};
        let inv = |t: &str| Some(Investigate(t.to_string()));
        for t in [
            "my wifi keeps disconnecting",
            "Brave keeps crashing",
            "the sound is not working",
            "what's wrong with my bluetooth",
            "why is my laptop so slow",
            "your TTS is not working, can you look into what happened?",
            "I can't hear you anymore",
            "you are not taking my voice",
            "spotify won't open",
            "fix my wifi",
            "my second monitor is not detected",
        ] {
            assert_eq!(trouble_command(t), inv(t), "{t}");
        }
        assert_eq!(trouble_command("what did you find"), Some(Status));
        assert_eq!(trouble_command("how's the investigation going"), Some(Status));
        assert_eq!(trouble_command("stop investigating"), Some(Cancel));
        assert_eq!(trouble_command("forget that fix"), Some(ForgetFix));
        for t in ["why is the sky blue", "my code is not working", "open spotify", "what's the weather",
                  "check my system", "play some music", "why is the plan stuck"] {
            assert_eq!(trouble_command(t), None, "{t}");
        }
    }

    #[test]
    fn tab_commands() {
        use super::{tab_command, TabCmd::*};
        let cases = [
            ("how many tabs are open right now in Brave browser", Some(Summary)),
            ("I wanted to know how many tabs are open in the browser", Some(Summary)),
            ("what tabs do I have open", Some(Summary)),
            ("list my tabs", Some(Summary)),
            ("close the duplicate browser tabs", Some(CloseDuplicates)),
            ("remove duplicate tabs please", Some(CloseDuplicates)),
            ("open a new tab", None),
            ("close this tab", None),
            ("switch to the second tab", None),
            ("how many files are in downloads", None),
            ("how many tabs should I close", Some(Summary)),
            ("please open the tabs list", None),
        ];
        for (text, want) in cases {
            assert_eq!(tab_command(text), want, "{text}");
        }
    }

    #[test]
    fn message_repr() {
        use super::extract_message_repr as m;
        assert_eq!(m("{'success': True, 'message': 'Closed 2 tabs.'}", "x"), "Closed 2 tabs.");
        assert_eq!(m("{'success': False, 'message': \"[-] I can't see Brave's tabs.\"}", "x"), "[-] I can't see Brave's tabs.");
        assert_eq!(m("no message here", "fallback"), "fallback");
    }

    #[test]
    fn wake_prefix() {
        use super::strip_wake_prefix as w;
        assert_eq!(w("Demascus, open YouTube").as_deref(), Some("open YouTube"));
        assert_eq!(w("Hey Damascus.").as_deref(), Some(""));
        assert_eq!(w("Demascus"), Some(String::new()));
        assert_eq!(w("Damascus, Damascus"), Some(String::new()));
        assert_eq!(w("Damascus, Damascus, open YouTube").as_deref(), Some("open YouTube"));
        assert_eq!(w("create a file called demascas_terminal_test in /tmp"), None);
        assert_eq!(w("demascas_terminal_test is the name"), None);
        assert_eq!(w("put on the mask"), None);
        assert_eq!(w("open youtube"), None);
    }

    #[test]
    fn howto_requests() {
        use super::howto_request;
        let cases = [
            ("Look up how to turn on night light and do it", Some("turn on night light")),
            ("Demascus, google how to change the wallpaper for me.", Some("change the wallpaper")),
            ("can you find out how to connect a bluetooth speaker?", Some("connect a bluetooth speaker")),
            ("search how to install VLC please", Some("install vlc")),
            ("how to make pasta", None),
            ("open youtube", None),
            ("look up how to", None),
        ];
        for (text, want) in cases {
            assert_eq!(howto_request(text).as_deref(), want, "{text}");
        }
    }
}
