//! Centralised configuration — all daemon tuning knobs live here.


// ─── Speech-to-text: whisper.cpp (paths relative to daemon-rs/) ──
/// Multilingual small, 5-bit quantized (~190 MB).
pub const WHISPER_MODEL: &str = "models/ggml-small-q5_1.bin";
/// ISO code ("en", "hi", "es", …) or "auto" to detect per utterance.
pub const WHISPER_LANGUAGE: &str = "en";
/// 0 = half the logical CPUs (4–16).
pub const WHISPER_THREADS: i32 = 0;
/// Encoder frames (20 ms each) for commands up to ~10 s; longer ones use all 1500.
pub const WHISPER_AUDIO_CTX: i32 = 512;

// ─── Wake word: sherpa-onnx keyword spotter (~5 MB, always on) ──
pub const KWS_MODEL_DIR: &str = "models/sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01";
pub const KWS_ENCODER: &str = "encoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx";
pub const KWS_DECODER: &str = "decoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx";
pub const KWS_JOINER: &str = "joiner-epoch-12-avg-2-chunk-16-left-64.int8.onnx";
/// One keyword per line: the model's BPE tokens, then `@` and the name it reports.
/// Regenerate the tokens with sentencepiece: `sp.encode("DEMASCAS", out_type=str)`.
pub const KWS_KEYWORDS: &str = "\
▁DE MA S CA S @DEMASCAS
▁DA MA S C US @DAMASCUS
▁DE MA S C US @DEMASCUS
";
/// Higher = fewer false wakes, more missed ones.
pub const KWS_THRESHOLD: f32 = 0.1;
pub const KWS_SCORE: f32 = 1.0;

// ─── LLM servers ─────────────────────────────────────────────────
// Ollama (native /api/chat; any other OpenAI-compatible server works through DEMASCAS_LLM_ENDPOINT, e.g. LM
// Studio). One local model — qwen3.5:9b — does text, tools, vision, planning and advice: on scripts/llm_bench.py
// 23/26 right tools vs 21/26 for the qwen3.5:4b it replaced (2026-11-25), ~1 s slower per command.
pub const LLM_TEXT_URL: &str = "http://127.0.0.1:11434/v1/chat/completions";
pub const LLM_TEXT_MODEL: &str = "qwen3.5:9b";

/// One context window for every request — the daemon's and the tool server's
/// (`core/llm.py::NUM_CTX`). Ollama reloads the model (2.5–4 s) whenever a request
/// asks for a different size. 14k keeps the 9B entirely on the GPU, also with two Ollama slots (see core/llm.py).
pub const LLM_CTX: i32 = 14336;
/// How long Ollama keeps the model loaded after the last request.
pub const LLM_KEEP_ALIVE: &str = "30m";
pub const TOOL_PREDICT: i32 = 300;
/// Characters of each tool result fed back into the tool loop.
pub const TOOL_RESULT_MAX: usize = 1500;
pub const FAST_PREDICT: i32 = 80;
pub const LLM_TEMPERATURE: f32 = 0.1;

// ─── Python tool micro-service ─────────────────────────────────
/// Tool server base URL — `DEMASCAS_TOOL_SERVER` overrides it (tests run a second server).
pub fn tool_server() -> &'static str {
    static URL: std::sync::OnceLock<String> = std::sync::OnceLock::new();
    URL.get_or_init(|| {
        std::env::var("DEMASCAS_TOOL_SERVER")
            .map(|u| u.trim_end_matches('/').to_string())
            .unwrap_or_else(|_| "http://127.0.0.1:5001".into())
    })
}

// ─── Audio capture (PortAudio → whisper.cpp) ───────────────────
pub const SAMPLE_RATE: i32 = 16000;
pub const FRAMES_PER_BUFFER: u64 = 512;
pub const VAD_ENERGY_THRESHOLD: f32 = 0.008;
pub const BARGE_IN_THRESHOLD: f32 = 0.18;
/// End-of-speech silence for the energy VAD (used when Silero VAD is missing).
pub const SILENCE_DURATION: f32 = 2.0;
pub const WAKE_LISTEN_WINDOW: f32 = 2.0;
pub const FOLLOWUP_TIMEOUT: f32 = 15.0;

// ─── Silero VAD (end of speech) ─────────────────────────────────
pub const VAD_MODEL: &str = "models/silero_vad.onnx";
pub const VAD_THRESHOLD: f32 = 0.5;
/// Silence that ends a command.
pub const VAD_END_SILENCE: f32 = 0.7;
pub const VAD_MIN_SPEECH: f32 = 0.25;
/// Audio kept from before speech was detected (VAD needs a moment to trigger).
pub const VAD_PRE_ROLL: f32 = 0.5;
/// Longest command recorded (whisper's window is 30 s).
pub const COMMAND_MAX_SEC: f32 = 25.0;

// ─── Screen stability ──────────────────────────────────────────

// ─── Tool execution limits ─────────────────────────────────────
pub const REACT_MAX_ERRORS: i32 = 3;

// ─── Hallucination / sleep-back ────────────────────────────────
pub const MAX_CONSECUTIVE_BLANKS: i32 = 2;
pub const TTS_COOLDOWN_SEC: f32 = 1.0;

// ─── TTS fallback voice settings ────────────────────────────────
// `espeak-ng -v <voice> -s <rate>`
pub const TTS_VOICE: &str = "en-us";
pub const TTS_RATE: i32 = 160;

// ─── Kokoro TTS v1.0 multi-language (via sherpa-onnx) ───────────
/// fp32: ~755 MB RAM, real-time factor 0.21 on 4 threads. The int8 build
/// (`kokoro-int8-multi-lang-v1_0`, same download page) needs ~340 MB but
/// synthesizes ~3x slower (RTF 0.63) — point this at it if RAM is tight.
pub const KOKORO_MODEL_DIR: &str = "models/kokoro-multi-lang-v1_0";
pub const KOKORO_THREADS: i32 = 4;
pub const USE_KOKORO: bool = true;
/// Voice — 3 = af_heart. Others: 0-10 af_*, 11-19 am_*, 20-23 bf_*, 24-27 bm_*,
/// 28 ef_dora, 29 em_alex, 30 ff_siwis, 31 hf_alpha, 32 hf_beta, 33 hm_omega,
/// 34 hm_psi, 35 if_sara, 36 im_nicola, 37-41 ja, 42-44 pt-BR, 45-52 zh, 53 em_santa.
pub const KOKORO_SPEAKER_ID: i32 = 3;
/// "" = English (+ Chinese) from the lexicons; or an espeak-ng language for
/// the others: "es", "fr", "hi", "it", "ja", "pt-br". Pick a matching voice.
pub const KOKORO_LANG: &str = "";
pub const KOKORO_SPEED: f32 = 1.0;
pub const KOKORO_SAMPLE_RATE: i32 = 24000;

// ─── Input device selection (-1 = system default) ──────────────
pub const INPUT_DEVICE_INDEX: i32 = -1;

// ─── Conversation management ───────────────────────────────────
pub const MAX_HISTORY: usize = 4;
pub const MAX_TOOL_DEPTH: i32 = 5;

// ─── Session persistence ───────────────────────────────────────
pub const SESSION_FILE: &str = "/tmp/demascas_session.json";
pub const SESSION_MAX_TURNS: usize = 6;

// ─── Wake word ─────────────────────────────────────────────────

// ─── Whisper prompt context ────────────────────────────────────
pub const WHISPER_PROMPT: &str = "DEMASCAS, Damascus, Daksh, open, close, search, remember, \
screenshot, Brave, browser, tabs, Firefox, Chrome, YouTube, Gmail, terminal, Claude, claude.ai, \
minimize, maximize, \
copy, paste, undo, redo, quit, scroll, what, how, why, \
my name is, stop, bye, goodbye, thank you";
