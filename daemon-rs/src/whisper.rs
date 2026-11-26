//! whisper.cpp integration for bare-metal STT.
//!
//! One multilingual model (small, 5-bit, ~190 MB) for commands. The wake word
//! is the keyword spotter's job; this model only scans for it as a fallback.

use std::ffi::{CStr, CString};
use std::ptr;
use std::time::Instant;

use crate::config as cfg;
use crate::ffi::whisper as w;
use crate::util::{g, trim};

pub struct WhisperEngine {
    prompt: Option<CString>,
    language: CString,
    ctx: *mut w::whisper_context,
}

impl WhisperEngine {
    pub fn new() -> Self {
        WhisperEngine {
            prompt: None,
            language: CString::new(cfg::WHISPER_LANGUAGE).unwrap_or_default(),
            ctx: ptr::null_mut(),
        }
    }

    /// Override `WHISPER_LANGUAGE` ("en", "hi", "auto", …).
    pub fn set_language(&mut self, lang: &str) {
        self.language = CString::new(lang).unwrap_or_default();
    }

    /// Load the GGML model. Returns false if it fails.
    pub fn init(&mut self, model_path: &str) -> bool {
        let t0 = Instant::now();
        println!("[*] Loading whisper  → {model_path}  (language={})", self.language.to_string_lossy());
        let cparams = unsafe { w::whisper_context_default_params() };
        let path_c = CString::new(model_path).unwrap();
        self.ctx = unsafe { w::whisper_init_from_file_with_params(path_c.as_ptr(), cparams) };
        if self.ctx.is_null() {
            eprintln!("[!] Failed to load: {model_path}");
            return false;
        }
        println!("[✓] Whisper model loaded in {} s", g(t0.elapsed().as_secs_f32() as f64));
        true
    }

    /// Release model weights.
    pub fn shutdown(&mut self) {
        if !self.ctx.is_null() {
            unsafe { w::whisper_free(self.ctx) };
            self.ctx = ptr::null_mut();
        }
    }

    /// Set initial prompt context for better recognition.
    pub fn set_prompt(&mut self, prompt: &str) {
        self.prompt = Some(CString::new(prompt).unwrap_or_default());
    }

    /// Transcribe 16 kHz mono PCM.
    pub fn transcribe(&self, pcm: &[f32]) -> String {
        let ctx = self.ctx;
        if ctx.is_null() || pcm.is_empty() {
            return String::new();
        }

        let mut params =
            unsafe { w::whisper_full_default_params(w::whisper_sampling_strategy_WHISPER_SAMPLING_GREEDY) };
        params.print_progress = false;
        params.print_timestamps = false;
        params.print_realtime = false;
        params.print_special = false;
        params.single_segment = true;
        params.language = self.language.as_ptr();
        params.n_threads = threads();
        params.no_context = true;
        // A ~10 s encoder window instead of 30 s: ~3x faster on commands, same
        // transcripts. Longer audio takes the full window (switching re-allocates
        // whisper's buffers once, ~2 s), so it isn't sized per utterance.
        let short_max = cfg::WHISPER_AUDIO_CTX as usize * (cfg::SAMPLE_RATE as usize / 50) - cfg::SAMPLE_RATE as usize / 2;
        if pcm.len() <= short_max {
            params.audio_ctx = cfg::WHISPER_AUDIO_CTX;
        }

        // Initial prompt — biases whisper towards expected vocabulary.
        if let Some(p) = &self.prompt {
            if !p.as_bytes().is_empty() {
                params.initial_prompt = p.as_ptr();
            }
        }

        if unsafe { w::whisper_full(ctx, params, pcm.as_ptr(), pcm.len() as i32) } != 0 {
            eprintln!("[!] whisper_full() failed");
            return String::new();
        }

        let mut result: Vec<u8> = Vec::new();
        let n_seg = unsafe { w::whisper_full_n_segments(ctx) };
        for i in 0..n_seg {
            let txt = unsafe { w::whisper_full_get_segment_text(ctx, i) };
            if !txt.is_null() {
                result.extend_from_slice(unsafe { CStr::from_ptr(txt) }.to_bytes());
            }
        }
        let text = String::from_utf8_lossy(&result);
        trim(&text).to_string()
    }
}

/// `WHISPER_THREADS`, or half the logical CPUs (4–16) when it is 0.
fn threads() -> i32 {
    if cfg::WHISPER_THREADS > 0 {
        return cfg::WHISPER_THREADS;
    }
    let n = std::thread::available_parallelism().map_or(8, |n| n.get());
    (n / 2).clamp(4, 16) as i32
}

impl Drop for WhisperEngine {
    fn drop(&mut self) {
        self.shutdown();
    }
}
