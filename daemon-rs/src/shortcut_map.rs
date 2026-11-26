//! 72+ keyboard shortcuts (written as command+…; the Linux actuator maps command→Ctrl, option→Alt),
//! URL / app-open / app-close detection,
//! simple-question detection and the macro system (PATH 1–1.8).


use std::collections::{BTreeSet, HashMap};
use std::sync::OnceLock;

use regex::Regex;

use crate::shortcut_tables::{SHORTCUTS, SITE_NAMES};
use crate::util::{lower as lower_s, split_ws, starts_with, trim as trim_s};

fn lower(s: &str) -> String {
    lower_s(s)
}
fn trim(s: &str) -> String {
    trim_s(s).to_string()
}

pub struct UrlMatch {
    pub url: String,
    pub browser: String, // "" = system default
}

pub struct AppMatch {
    pub app_name: String,
}

const BROWSERS: &[(&str, &str)] = &[
    ("safari", "Safari"),
    ("chrome", "Google Chrome"),
    ("firefox", "Firefox"),
    ("brave", "Brave Browser"),
    ("edge", "Microsoft Edge"),
    ("arc", "Arc"),
];

fn detect_browser(t: &str) -> String {
    BROWSERS
        .iter()
        .find(|(kw, _)| t.contains(kw))
        .map(|(_, name)| name.to_string())
        .unwrap_or_default()
}

/// Title-case byte-wise like the C++ (`toupper` on the first byte of each word).
fn title_case(s: &str) -> String {
    let mut out: Vec<u8> = Vec::with_capacity(s.len());
    let mut cap_next = true;
    for &b in s.as_bytes() {
        if b == b' ' {
            out.push(b' ');
            cap_next = true;
        } else {
            out.push(if cap_next { b.to_ascii_uppercase() } else { b });
            cap_next = false;
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn word_count(s: &str) -> usize {
    1 + s.bytes().filter(|&b| b == b' ').count()
}

pub struct ShortcutMap {
    exact: HashMap<&'static str, &'static str>,
}

impl ShortcutMap {
    pub fn new() -> Self {
        ShortcutMap { exact: SHORTCUTS.iter().copied().collect() }
    }

    /// Match user text against the shortcut map (PATH 1).
    pub fn match_shortcut(&self, text: &str) -> Option<String> {
        let t = lower(&trim(text));

        const TOOL_ONLY: &[&str] = &[
            "summarize", "summarise", "read pdf", "list files", "what files",
            "what's in", "show files", "files in", "open ", "launch ",
            "start ", "click ", "type ", "activate ", "switch to ",
            "which app", "what app", "running app", "what is open",
            "downloads folder", "documents folder", "desktop folder",
            "search the web", "search online", "look up", "google",
            "browse", "read webpage", "read website", "fetch url",
            "remember", "save memory", "recall", "do you remember",
            "scroll ", "drag ",
            "list windows", "what windows", "show windows", "all windows",
            "[file]",
        ];
        if TOOL_ONLY.iter().any(|p| t.contains(p)) {
            return None;
        }

        // "close X" / "quit X" where X is an app name → tool path
        for qw in ["close ", "quit ", "exit "] {
            if starts_with(&t, qw) {
                let after = &t[qw.len()..];
                if !after.is_empty() {
                    let first = after.split(' ').next().unwrap_or("");
                    if first != "window" && first != "tab" && first != "this" && first != "the" && first != "all" {
                        return None;
                    }
                }
            }
        }
        if t.contains("close it") || t.contains("quit it") || t.contains("exit it") {
            return None;
        }

        // Direct exact lookup
        if let Some(keys) = self.exact.get(t.as_str()) {
            return Some(keys.to_string());
        }

        // Fuzzy match: prefer longer (more specific) phrases; ties → first in
        // libstdc++ iteration order (SHORTCUTS is stored in that order).
        let words_set: BTreeSet<&str> = split_ws(&t).into_iter().collect();
        let input_word_count = words_set.len();
        let mut best: Option<String> = None;
        let mut best_len = 0usize;
        for (phrase, keys) in SHORTCUTS.iter() {
            let pwords = split_ws(phrase);
            if pwords.len() == 1 {
                if input_word_count <= 3 && words_set.contains(pwords[0]) && 1 > best_len {
                    best = Some(keys.to_string());
                    best_len = 1;
                }
            } else {
                // A long sentence that happens to contain "close" and "tab" isn't the shortcut
                let all = pwords.iter().all(|w| t.contains(w)) && input_word_count <= pwords.len() + 3;
                if all && pwords.len() > best_len {
                    best = Some(keys.to_string());
                    best_len = pwords.len();
                }
            }
        }
        best
    }

    /// Detect a URL/domain the user wants to open (PATH 1.5).
    pub fn extract_url(&self, text: &str) -> Option<UrlMatch> {
        let mut t = lower(&trim(text));

        const OPEN_INTENTS: &[&str] = &[
            "open", "go to", "goto", "visit", "navigate",
            "browse", "load", "take me to", "show me",
            "pull up", "launch", "can you open",
        ];
        // A real instruction to open something: the word "open" (not "opened", not "is still
        // open"), and not a request to play, pause, search or check
        let says = |i: &&str| {
            t.match_indices(*i).any(|(p, _)| {
                let before = t[..p].chars().last().map_or(true, |c| !c.is_alphanumeric());
                let after = t[p + i.len()..].chars().next().map_or(true, |c| !c.is_alphanumeric());
                before && after
            })
        };
        const NOT_OPENING: &[&str] = &[
            "play ", "pause", "resume", "search for", "check if", "is open", "still open", "are open",
            "has opened", "have opened", "is it open", "find me", "song",
        ];
        if !OPEN_INTENTS.iter().any(says) || NOT_OPENING.iter().any(|n| t.contains(n)) {
            return None;
        }

        // Normalise whisper "dot com" → ".com" (first occurrence of each)
        const DOT_FIXES: &[(&str, &str)] = &[
            (" dot com", ".com"), (" dot org", ".org"),
            (" dot net", ".net"), (" dot io", ".io"),
            (" dot edu", ".edu"), (" dot gov", ".gov"),
            (" dot co ", ".co "), (" dot dev", ".dev"),
            (" dot app", ".app"), (" dot in", ".in"),
            (" dot me", ".me"),
        ];
        for (from, to) in DOT_FIXES {
            if let Some(pos) = t.find(from) {
                t.replace_range(pos..pos + from.len(), to);
            }
        }

        // Bare site names (e.g. "google" → "google.com")
        for (name, domain) in SITE_NAMES.iter() {
            if t.contains(name) {
                return Some(UrlMatch { url: format!("https://{domain}"), browser: detect_browser(&t) });
            }
        }

        static DOMAIN_RE: OnceLock<Regex> = OnceLock::new();
        let re = DOMAIN_RE.get_or_init(|| {
            Regex::new(
                r"([a-z0-9][-a-z0-9]*(?:\.[a-z0-9][-a-z0-9]*)*\.(?:com|org|net|io|edu|gov|co|dev|app|me|tv|info|xyz|in|ai|gg|so|sh|ly|to|uk|us|eu))(?-u:\b)",
            )
            .unwrap()
        });
        let m = re.captures(&t)?;
        let domain = m.get(1)?.as_str();
        Some(UrlMatch { url: format!("https://{domain}"), browser: detect_browser(&t) })
    }

    /// Detect "open [app]" / "launch [app]" (PATH 1.6).
    pub fn extract_app_open(&self, text: &str) -> Option<AppMatch> {
        let t = lower(&trim(text));

        const OPEN_PREFIXES: &[&str] = &[
            "can you open ", "could you open ", "please open ",
            "open up ", "fire up ", "launch ", "open ", "start ",
        ];
        let p = OPEN_PREFIXES.iter().find(|p| starts_with(&t, p))?;
        let mut after = t[p.len()..].to_string();

        for f in ["the ", "a ", "an ", "my ", "up "] {
            if starts_with(&after, f) {
                after = after[f.len()..].to_string();
            }
        }

        while after.ends_with([' ', '.', '!']) {
            after.pop();
        }
        if after.is_empty() || after.contains('.') || word_count(&after) > 3 {
            return None;
        }

        const SKIP: &[&str] = &[
            "file", "folder", "directory", "document", "window",
            "tab", "page", "link", "pdf", "image", "photo", "chat", "conversation",
        ];
        if SKIP.iter().any(|s| after.contains(s)) {
            return None;
        }
        // "open that chat", "open it" — a thing just talked about, not an app named "That Chat"
        if ["that", "this", "it", "them", "those", "these"].contains(&after.split(' ').next().unwrap_or("")) {
            return None;
        }

        const ALIASES: &[(&str, &str)] = &[
            ("safari", "Safari"), ("chrome", "Google Chrome"),
            ("google chrome", "Google Chrome"), ("firefox", "Firefox"),
            ("brave", "Brave Browser"), ("brave browser", "Brave Browser"),
            ("arc", "Arc"), ("edge", "Microsoft Edge"),
            ("terminal", "Terminal"), ("iterm", "iTerm"),
            ("iterm2", "iTerm"), ("finder", "Finder"),
            ("notes", "Notes"), ("messages", "Messages"),
            ("facetime", "FaceTime"), ("mail", "Mail"),
            ("maps", "Maps"), ("music", "Music"),
            ("photos", "Photos"), ("calendar", "Calendar"),
            ("reminders", "Reminders"), ("calculator", "Calculator"),
            ("preview", "Preview"), ("textedit", "TextEdit"),
            ("text edit", "TextEdit"), ("books", "Books"),
            ("news", "News"), ("stocks", "Stocks"),
            ("weather", "Weather"), ("clock", "Clock"),
            ("activity monitor", "Activity Monitor"),
            ("disk utility", "Disk Utility"),
            ("system settings", "System Settings"),
            ("system preferences", "System Preferences"),
            ("vscode", "Visual Studio Code"),
            ("vs code", "Visual Studio Code"),
            ("visual studio code", "Visual Studio Code"),
            ("xcode", "Xcode"), ("slack", "Slack"),
            ("discord", "Discord"), ("spotify", "Spotify"),
            ("telegram", "Telegram"), ("whatsapp", "WhatsApp"),
            ("zoom", "zoom.us"), ("teams", "Microsoft Teams"),
            ("microsoft teams", "Microsoft Teams"),
            ("word", "Microsoft Word"), ("excel", "Microsoft Excel"),
            ("powerpoint", "Microsoft PowerPoint"),
            ("notion", "Notion"), ("obsidian", "Obsidian"),
            ("figma", "Figma"), ("keynote", "Keynote"),
            ("pages", "Pages"), ("numbers", "Numbers"),
            ("garageband", "GarageBand"), ("imovie", "iMovie"),
        ];
        if let Some((_, name)) = ALIASES.iter().find(|(k, _)| *k == after) {
            return Some(AppMatch { app_name: name.to_string() });
        }
        Some(AppMatch { app_name: title_case(&after) })
    }

    /// Detect "close [app]" / "quit [app]" (PATH 1.7).
    pub fn extract_app_close(&self, text: &str) -> Option<AppMatch> {
        let t = lower(&trim(text));

        const CLOSE_PREFIXES: &[&str] = &[
            "can you close ", "please close ", "could you close ",
            "can you quit ", "please quit ",
            "close ", "quit ", "exit ",
        ];
        let p = CLOSE_PREFIXES.iter().find(|p| starts_with(&t, p))?;
        let mut after = t[p.len()..].to_string();

        if starts_with(&after, "the ") {
            after = after[4..].to_string();
        }
        if starts_with(&after, "a ") {
            after = after[2..].to_string();
        }
        while after.ends_with(' ') {
            after.pop();
        }
        if after.is_empty() {
            return None;
        }

        const NOT_APP: &[&str] = &["window", "tab", "this", "it", "that", "all", "everything", "app", "application"];
        if NOT_APP.iter().any(|na| after == *na || starts_with(&after, &format!("{na} "))) {
            return None;
        }
        // "close the duplicate browser tabs" is about tabs, not an app called that
        const NOT_APP_ANYWHERE: &[&str] = &["tab", "tabs", "window", "windows", "duplicate", "duplicates", "unnecessary"];
        if after.split_whitespace().any(|w| NOT_APP_ANYWHERE.contains(&w)) {
            return None;
        }
        if word_count(&after) > 3 {
            return None;
        }

        const CLOSE_ALIASES: &[(&str, &str)] = &[
            ("safari", "Safari"), ("chrome", "Google Chrome"),
            ("google chrome", "Google Chrome"), ("firefox", "Firefox"),
            ("brave", "Brave Browser"), ("terminal", "Terminal"),
            ("finder", "Finder"), ("notes", "Notes"),
            ("messages", "Messages"), ("mail", "Mail"),
            ("music", "Music"), ("photos", "Photos"),
            ("calendar", "Calendar"), ("vscode", "Visual Studio Code"),
            ("vs code", "Visual Studio Code"),
            ("slack", "Slack"), ("discord", "Discord"),
            ("spotify", "Spotify"), ("xcode", "Xcode"),
            ("activity monitor", "Activity Monitor"),
            ("system settings", "System Settings"),
        ];
        if let Some((_, name)) = CLOSE_ALIASES.iter().find(|(k, _)| *k == after) {
            return Some(AppMatch { app_name: name.to_string() });
        }
        Some(AppMatch { app_name: title_case(&after) })
    }

    /// Queries needing live data (weather, news, …) — never the fast path.
    pub fn is_realtime_query(&self, text: &str) -> bool {
        let t = lower(&trim(text));
        const TRIGGERS: &[&str] = &[
            "weather", "temperature", "forecast", "rain", "sunny",
            "humid", "degrees", "climate",
            "news", "latest", "current events",
            "stock", "price of", "market",
            "score", "result of", "who won", "what happened",
            "search for", "look up", "find out", "check the",
        ];
        TRIGGERS.iter().chain(["what time is it in"].iter()).any(|k| t.contains(k))
    }

    /// Conversational / knowledge question needing no OS tools (PATH 2).
    pub fn is_simple_question(&self, text: &str) -> bool {
        let t = lower(&trim(text));
        if self.is_realtime_query(text) {
            return false;
        }

        const FORCE_TOOL: &[&str] = &[
            "compose", "draft an email", "draft a mail", "draft email",
            "write an email", "write a mail", "write email",
            "send an email", "send a mail", "send email",
            "reply to", "respond to",
            "click the", "click on", "tap the", "tap on",
            "fill in", "fill out", "fill the",
            "type into", "type in the",
            "navigate to", "go to ",
            "search for", "search on",
            "play on youtube", "play video",
            "add to cart", "buy ",
            // local / live lookups need the web, which the fast path doesn't have
            "near me", "nearby", "nearest", "around me", "list out", "find me", "look up", "recommend",
            "on youtube", "in my browser", "in brave",
            // acting on what's on screen / in an app — the fast path has no tools and would pretend
            "cursor", "the editor", "my editor", "my screen", "the screen", "run it", "run the code",
            "permission", "allowing you", "allow you", "i allow", "you can go ahead", "go ahead and",
            "the plan", "that plan", "the logs", "in the background",
        ];
        const FORCE_TOOL2: &[&str] = &["open gmail", "open youtube", "open amazon"];
        // Questions about THIS computer need a command to answer — the fast path would guess
        const THIS_COMPUTER: &[&str] = &[
            "my computer", "this computer", "my laptop", "this laptop", "my system", "this system",
            "my pc", "this machine", "kernel", "disk space", "free space", "storage", "memory usage",
            "how much ram", "ram usage", " ram ", "cpu", "processor", "ip address", "my ip", "hostname",
            "uptime", "how long has", "battery", "running process", "processes", "terminal",
            "which version", "what version", "version of", "am i running", "i have installed",
            "is installed", "gpu", "graphics card", "wifi network", "connected to",
        ];
        if FORCE_TOOL.iter().chain(FORCE_TOOL2.iter()).chain(THIS_COMPUTER.iter()).any(|k| t.contains(k)) {
            return false;
        }

        const TRIGGERS: &[&str] = &[
            "open ", "launch ", "start ", "close ", "quit ", "exit",
            "minimize", "maximize", "click ", "type ", "press ",
            "search for", "go to", "switch to", "screenshot", "save",
            "copy", "paste", "undo", "redo", "find ", "select all",
            "summarize", "summarise", "read pdf", "full screen", "hide ",
            "new tab", "new window", "refresh", "reload", "zoom",
            "lock", "log out", "show desktop", "mission control",
            "force quit", "bookmark", "download", "private", "incognito",
            "trash", "emoji", "activate",
            "list files", "what files", "files in", "show files",
            "which app", "what app", "running app", "what is open",
            "what's open", "whats open",
            "search the web", "search online", "look up", "google ",
            "browse ", "read webpage", "read website", "fetch ",
            "remember ", "save memory", "recall ", "do you remember",
            "what did i tell", "what did i say",
            "scroll ", "drag ",
            "list windows", "what windows", "show windows", "all windows",
            "installed",
        ];
        const TRIGGERS2: &[&str] = &[
            " apps", " app ", " applications", " programs",
            "on the screen", "on my screen", "on screen", "displayed",
            "looking at",
            "[file]",
        ];
        if TRIGGERS.iter().chain(TRIGGERS2.iter()).any(|tr| t.contains(tr)) {
            return false;
        }

        const PREFIXES: &[&str] = &[
            "what", "who", "when", "where", "why", "how",
            "is ", "are ", "do ", "does ", "can ", "could ",
            "would ", "will ", "should ", "shall ",
            "tell me", "explain", "define", "describe", "calculate",
            "what's", "whats", "how's", "hows",
            "thank", "thanks", "hello", "hi ", "hey ", "good ",
            "name a", "list ", "give me",
            "say ", "sing ", "joke", "story", "poem", "quote",
            "meaning of", "convert ", "translate ",
            "introduce", "my name", "your name", "you are",
            "nice to", "pleased to", "glad to",
            "i am ", "i'm ", "call me ",
            "alright", "okay", "ok ",
        ];
        const PREFIXES2: &[&str] = &["so ", "you know", "actually", "well "];
        if PREFIXES.iter().chain(PREFIXES2.iter()).any(|p| starts_with(&t, p)) {
            return true;
        }

        if t.ends_with('?') {
            return true;
        }

        const ACTION_VERBS: &[&str] = &[
            "open", "close", "click", "type", "press", "scroll",
            "search", "download", "upload", "save", "delete",
            "create", "move", "copy", "paste", "drag",
            "launch", "quit", "minimize", "maximize", "switch",
            "screenshot", "activate", "navigate", "browse",
        ];
        !ACTION_VERBS.iter().any(|v| t.contains(v))
    }
}

// ── Macro system (PATH 1.8) ────────────────────────────────────────────

pub struct MacroStep {
    pub tool: String,
    pub args_json: String, // parsed at runtime (may be invalid, as in C++)
    pub delay_ms: u64,
}

pub struct Macro {
    pub description: String,
    pub steps: Vec<MacroStep>,
}

fn mac(description: &str, steps: &[(&str, &str, u64)]) -> Option<Macro> {
    Some(Macro {
        description: description.to_string(),
        steps: steps
            .iter()
            .map(|(t, a, d)| MacroStep { tool: t.to_string(), args_json: a.to_string(), delay_ms: *d })
            .collect(),
    })
}

/// Match a command to a pre-built macro.
pub fn try_macro(text: &str) -> Option<Macro> {
    let mut t = lower(text);

    // ── Planning language guard ──
    const PLANNING_PHRASES: &[&str] = &[
        "first ", "then ", " then ", "after that", " next ",
        "finally ", "and then", "followed by", "step ",
        "steps", "afterwards", "once you", "when you",
        "before ", " before ",
    ];
    if PLANNING_PHRASES.iter().any(|p| t.contains(p)) {
        return None;
    }

    // ── File intent guard ──
    {
        const FOLDER_REFS: &[&str] = &["downloads", "documents", "desktop", "folder"];
        const FILE_ACTIONS: &[&str] = &["open", "find", "search", "look for", "show", "read", "locate"];
        const FILE_TYPES: &[&str] = &[
            "pdf", "ppt", "pptx", "doc", "docx", "xls", "xlsx",
            "file", "certificate", "txt", "zip", "mp4", "mp3",
            "named", "called",
        ];
        const SPECIFIC: &[&str] = &[
            "pdf", "ppt", "pptx", "doc", "docx", "xls", "xlsx",
            "file", "certificate", "txt", "zip", "named", "called",
            "mp4", "mp3",
        ];
        let has_folder = FOLDER_REFS.iter().any(|f| t.contains(f));
        if has_folder {
            let has_file_signal =
                FILE_ACTIONS.iter().any(|f| t.contains(f)) || FILE_TYPES.iter().any(|f| t.contains(f));
            if has_file_signal && SPECIFIC.iter().any(|s| t.contains(s)) {
                return None; // → planner
            }
        }
    }

    for p in ["can you ", "could you ", "please ", "hey ", "demascas "] {
        if starts_with(&t, p) {
            t = t[p.len()..].to_string();
        }
    }
    let t = t.trim_matches(' ').to_string();

    if ["open gmail", "check my email", "check email", "open my email", "check my gmail"].contains(&t.as_str()) {
        return mac("Opening Gmail.", &[("open_url", r#"{"url":"https://mail.google.com"}"#, 0)]);
    }
    if t == "open youtube" || t == "go to youtube" {
        return mac("Opening YouTube.", &[("open_url", r#"{"url":"https://www.youtube.com"}"#, 0)]);
    }
    if t == "new tab" || t == "open a new tab" || t == "open new tab" {
        return mac("New tab.", &[("press_keyboard_shortcut", r#"{"keys":"command+t"}"#, 0)]);
    }
    if t == "close tab" || t == "close this tab" || t == "close the tab" {
        return mac("Tab closed.", &[("press_keyboard_shortcut", r#"{"keys":"command+w"}"#, 0)]);
    }
    if t == "go back" || t == "back" || t == "go back a page" || t == "previous page" {
        return mac("Going back.", &[("press_keyboard_shortcut", r#"{"keys":"command+["}"#, 0)]);
    }
    if t.contains("downloads")
        && (t.contains("folder") || t.contains("open") || t.contains("finder") || t == "downloads")
    {
        return mac(
            "Opening Downloads folder.",
            &[
                ("open_file", r#"{"file_path":"~/Downloads"}"#, 0),
            ],
        );
    }
    if t.contains("documents") && (t.contains("folder") || t.contains("open") || t.contains("finder")) {
        return mac(
            "Opening Documents folder.",
            &[
                ("open_file", r#"{"file_path":"~/Documents"}"#, 0),
            ],
        );
    }
    if t.contains("desktop") && (t.contains("folder") || t.contains("open") || t.contains("finder")) {
        return mac(
            "Opening Desktop folder.",
            &[
                ("open_file", r#"{"file_path":"~/Desktop"}"#, 0),
            ],
        );
    }

    // ── Google search macro ──
    let query = if starts_with(&t, "google ") {
        t[7..].to_string()
    } else if starts_with(&t, "search google for ") {
        t[18..].to_string()
    } else {
        String::new()
    };
    if !query.is_empty() {
        let encoded = query.replace(' ', "+");
        return Some(Macro {
            description: format!("Searching Google for {query}."),
            steps: vec![MacroStep {
                tool: "open_url".into(),
                args_json: format!(r#"{{"url":"https://www.google.com/search?q={encoded}"}}"#),
                delay_ms: 0,
            }],
        });
    }
    None
}

#[cfg(test)]
mod tests {
    use super::ShortcutMap;

    #[test]
    fn urls_only_when_asked_to_open() {
        let s = ShortcutMap::new();
        let url = |t: &str| s.extract_url(t).map(|m| m.url);
        assert_eq!(url("open youtube").as_deref(), Some("https://youtube.com"));
        assert_eq!(url("can you open claude.ai").as_deref(), Some("https://claude.ai"));
        for not in ["I wanted to check if Brave browser YouTube has opened or not", "YouTube is still open, pause this",
                    "Play the song Mere Bina in YouTube.com in my Brave browser",
                    "I want you to, there is a YouTube tab open in my Brave, I wanted to look up Merid in our song"] {
            assert_eq!(url(not), None, "{not}");
        }
    }

    #[test]
    fn shortcuts_stay_out_of_long_sentences() {
        let s = ShortcutMap::new();
        assert!(s.match_shortcut("close tab").is_some());
        assert_eq!(s.match_shortcut("good one, first of all, close all the duplicate YouTube tabs in Brave"), None);
    }

    #[test]
    fn app_close_is_only_for_apps() {
        let s = ShortcutMap::new();
        let name = |t: &str| s.extract_app_close(t).map(|m| m.app_name);
        assert_eq!(name("close spotify").as_deref(), Some("Spotify"));
        assert_eq!(name("quit brave").as_deref(), Some("Brave Browser"));
        for not_app in ["close the duplicate browser tabs", "close all the unnecessary browsers",
                        "close this window", "close the other tabs", "close tab 3"] {
            assert_eq!(name(not_app), None, "{not_app}");
        }
    }
}
