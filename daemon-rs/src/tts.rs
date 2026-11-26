//! The Mouth: Kokoro neural TTS (sherpa-onnx) with platform fallback,
//! a thread-safe sentence queue and < 5 ms interrupt.

use std::collections::VecDeque;
use std::ffi::{CString, OsStr};
use std::os::raw::c_ulong;
use std::os::unix::ffi::OsStrExt;
use std::ptr;
use std::sync::atomic::{AtomicBool, AtomicI32, AtomicPtr, AtomicU64, AtomicU8, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use crate::audio::pa_error_text;
use crate::config as cfg;
use crate::ffi::pa;
use crate::util::g;

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Backend {
    Say,
    Kokoro,
}

struct Inner {
    backend: Backend,
    tts_handle: AtomicPtr<std::ffi::c_void>, // const SherpaOnnxOfflineTts*
    out_stream: AtomicPtr<pa::PaStream>,
    queue: Mutex<VecDeque<String>>,
    cv: Condvar,
    current_pid: AtomicI32,
    playing: AtomicBool,
    stop: AtomicBool,
    /// Bumped by interrupt(): audio started under an older epoch stops at the next chunk.
    /// (Aborting the PortAudio stream from another thread instead could leave the worker
    /// blocked in Pa_WriteStream for good — TTS went silent after the first barge-in.)
    epoch: AtomicU64,
    /// What the worker is doing (IDLE / SYNTH / WRITE) and since when (ms on `clock`):
    /// the watchdog spots a worker stuck in Pa_WriteStream or in synthesis
    phase: AtomicU8,
    phase_since: AtomicU64,
    clock: Instant,
    /// Bumped by a reset: an abandoned (stuck) worker exits when it wakes up
    generation: AtomicU64,
    resets: AtomicU64,
    last_reset: AtomicU64,
    reset_requested: AtomicBool,
    sample_rate: AtomicI32,
    worker: Mutex<Option<JoinHandle<()>>>,
}

/// Test hook (examples/tts_watchdog_check.rs): the next chunk write hangs like a dead audio device.
static STALL_NEXT_WRITE: AtomicBool = AtomicBool::new(false);

pub fn debug_stall_next_write() {
    STALL_NEXT_WRITE.store(true, Ordering::SeqCst);
}

const IDLE: u8 = 0;
const SYNTH: u8 = 1;
const WRITE: u8 = 2;
/// A 20 ms chunk that takes this long to write means the audio device stopped taking data
const WRITE_STUCK_MS: u64 = 3_000;
/// Kokoro needs ~0.2 s per second of speech; a sentence taking this long is stuck
const SYNTH_STUCK_MS: u64 = 25_000;

pub struct Tts {
    inner: Arc<Inner>,
    muted: AtomicBool, // text mode: say nothing, play nothing
}

// ── Text sanitisation (single pass, byte-wise like the C++) ───────────

pub fn sanitize(text: &str) -> Vec<u8> {
    let t = text.as_bytes();
    let n = t.len();
    let mut out: Vec<u8> = Vec::with_capacity(n);
    let mut i = 0usize;
    while i < n {
        let c = t[i];
        // Markdown bold/italic asterisks
        if c == b'*' {
            i += 1;
            continue;
        }
        // Inline code spans
        if c == b'`' {
            i += 1;
            while i < n && t[i] != b'`' {
                i += 1;
            }
            if i < n {
                i += 1;
            }
            continue;
        }
        // Markdown link [label](url) → label
        if c == b'[' {
            let mut j = i + 1;
            while j < n && t[j] != b']' {
                j += 1;
            }
            if j < n && j + 1 < n && t[j + 1] == b'(' {
                out.extend_from_slice(&t[i + 1..j]);
                let mut p = j + 2;
                while p < n && t[p] != b')' {
                    p += 1;
                }
                i = if p < n { p + 1 } else { p };
                continue;
            }
            out.push(c);
            i += 1;
            continue;
        }
        // Raw URLs
        if c == b'h' && i + 7 < n && (t[i..].starts_with(b"http://") || t[i..].starts_with(b"https://")) {
            while i < n && t[i] != b' ' && t[i] != b'\n' {
                i += 1;
            }
            continue;
        }
        // Embedded JSON objects (tool call leaks)
        if c == b'{' {
            let mut depth = 1;
            i += 1;
            while i < n && depth > 0 {
                if t[i] == b'{' {
                    depth += 1;
                } else if t[i] == b'}' {
                    depth -= 1;
                }
                i += 1;
            }
            continue;
        }
        // Shell-dangerous chars
        if c == b'"' || c == b'\\' || c == b'$' {
            i += 1;
            continue;
        }
        out.push(c);
        i += 1;
    }
    out.truncate(500);
    out
}

// ── sherpa-onnx (Kokoro) ──────────────────────────────────────────────

#[cfg(has_sherpa_onnx)]
mod kokoro {
    use super::*;
    use crate::ffi::sherpa as so;

    pub type Audio = *const so::SherpaOnnxGeneratedAudio;

    pub fn create(base: &str) -> Option<(*const so::SherpaOnnxOfflineTts, i32, i32)> {
        // fp32 (model.onnx) or the int8 build (model.int8.onnx)
        let model_path = ["model.onnx", "model.int8.onnx"]
            .iter()
            .map(|f| format!("{base}/{f}"))
            .find(|p| std::path::Path::new(p).is_file())
            .unwrap_or_else(|| format!("{base}/model.onnx"));
        let voices_path = format!("{base}/voices.bin");
        let tokens_path = format!("{base}/tokens.txt");
        let data_dir = format!("{base}/espeak-ng-data");
        // v1.0 multi-lang: English + Chinese come from lexicons, other languages from espeak-ng
        let lexicon = ["lexicon-us-en.txt", "lexicon-zh.txt"]
            .iter()
            .map(|f| format!("{base}/{f}"))
            .filter(|p| std::path::Path::new(p).is_file())
            .collect::<Vec<_>>()
            .join(",");

        for (path, what) in [(&model_path, "model"), (&voices_path, "voices"), (&tokens_path, "tokens")] {
            let c = CString::new(path.as_str()).ok()?;
            if unsafe { libc::access(c.as_ptr(), libc::R_OK) } != 0 {
                println!("[*] Kokoro {what} not found at {path}");
                return None;
            }
        }

        let model_c = CString::new(model_path).unwrap();
        let voices_c = CString::new(voices_path).unwrap();
        let tokens_c = CString::new(tokens_path).unwrap();
        let data_c = CString::new(data_dir).unwrap();
        let lexicon_c = CString::new(lexicon).unwrap();
        let lang_c = CString::new(cfg::KOKORO_LANG).unwrap();

        let mut tts_cfg: so::SherpaOnnxOfflineTtsConfig = unsafe { std::mem::zeroed() };
        tts_cfg.model.kokoro.model = model_c.as_ptr();
        tts_cfg.model.kokoro.voices = voices_c.as_ptr();
        tts_cfg.model.kokoro.tokens = tokens_c.as_ptr();
        tts_cfg.model.kokoro.data_dir = data_c.as_ptr();
        tts_cfg.model.kokoro.lexicon = lexicon_c.as_ptr();
        tts_cfg.model.kokoro.lang = lang_c.as_ptr();
        tts_cfg.model.kokoro.length_scale = 1.0 / cfg::KOKORO_SPEED;
        tts_cfg.model.num_threads = cfg::KOKORO_THREADS;
        tts_cfg.model.provider = c"cpu".as_ptr();
        tts_cfg.model.debug = 0;
        tts_cfg.max_num_sentences = 1;

        let tts = unsafe { so::SherpaOnnxCreateOfflineTts(&tts_cfg) };
        if tts.is_null() {
            eprintln!("[!] SherpaOnnxCreateOfflineTts() failed");
            return None;
        }
        let sr = unsafe { so::SherpaOnnxOfflineTtsSampleRate(tts) };
        let speakers = unsafe { so::SherpaOnnxOfflineTtsNumSpeakers(tts) };
        Some((tts, sr, speakers))
    }

    pub fn generate(handle: *mut std::ffi::c_void, text: &[u8]) -> Audio {
        let c = cstr_prefix(text); // C++ passes c_str(): stops at the first NUL
        unsafe {
            so::SherpaOnnxOfflineTtsGenerate(
                handle as *const so::SherpaOnnxOfflineTts,
                c.as_ptr(),
                cfg::KOKORO_SPEAKER_ID,
                cfg::KOKORO_SPEED,
            )
        }
    }

    pub fn samples(a: Audio) -> Option<&'static [f32]> {
        if a.is_null() {
            return None;
        }
        let a = unsafe { &*a };
        if a.n <= 0 {
            return None;
        }
        Some(unsafe { std::slice::from_raw_parts(a.samples, a.n as usize) })
    }

    pub fn sample_rate(a: Audio) -> i32 {
        unsafe { (*a).sample_rate }
    }

    pub fn free(a: Audio) {
        if !a.is_null() {
            unsafe { so::SherpaOnnxDestroyOfflineTtsGeneratedAudio(a) };
        }
    }

    pub fn destroy(handle: *mut std::ffi::c_void) {
        unsafe { so::SherpaOnnxDestroyOfflineTts(handle as *const so::SherpaOnnxOfflineTts) };
    }
}

/// `CString` of the bytes up to the first NUL (what a C++ `c_str()` exposes).
fn cstr_prefix(bytes: &[u8]) -> CString {
    let end = bytes.iter().position(|&b| b == 0).unwrap_or(bytes.len());
    CString::new(&bytes[..end]).unwrap()
}

/// A raw pointer that may cross into the prefetch thread.
struct SendPtr<T>(T);
unsafe impl<T> Send for SendPtr<T> {}

impl Inner {
    fn stopped(&self) -> bool {
        self.stop.load(Ordering::SeqCst)
    }

    fn now_ms(&self) -> u64 {
        self.clock.elapsed().as_millis() as u64
    }

    fn set_phase(&self, p: u8) {
        self.phase_since.store(self.now_ms(), Ordering::SeqCst);
        self.phase.store(p, Ordering::SeqCst);
    }

    /// Stuck: how long the current write/synthesis has taken, if too long.
    fn stuck_for(&self) -> Option<u64> {
        let since = self.now_ms().saturating_sub(self.phase_since.load(Ordering::SeqCst));
        match self.phase.load(Ordering::SeqCst) {
            WRITE if since > WRITE_STUCK_MS => Some(since),
            SYNTH if since > SYNTH_STUCK_MS => Some(since),
            _ => None,
        }
    }

    /// Abandon the (stuck) worker and its output stream; start a fresh worker on a new stream.
    /// The old stream is aborted on a throwaway thread — if that blocks too, nothing waits on it.
    fn reset(self: &Arc<Self>, why: &str) {
        println!("[🩺 TTS] Resetting the voice output: {why}");
        self.generation.fetch_add(1, Ordering::SeqCst);
        self.epoch.fetch_add(1, Ordering::SeqCst);
        self.resets.fetch_add(1, Ordering::SeqCst);
        self.last_reset.store(self.now_ms().max(1), Ordering::SeqCst);
        if self.backend == Backend::Kokoro {
            let old = self.out_stream.swap(ptr::null_mut(), Ordering::SeqCst);
            if !old.is_null() {
                let old = SendPtr(old);
                thread::spawn(move || {
                    let old = old;
                    unsafe { pa::Pa_AbortStream(old.0) };
                });
            }
            let mut fresh: *mut pa::PaStream = ptr::null_mut();
            if open_output_stream(self.sample_rate.load(Ordering::SeqCst), &mut fresh) {
                self.out_stream.store(fresh, Ordering::SeqCst);
            } else {
                eprintln!("[!] TTS reset: couldn't open a new output stream");
            }
        }
        self.set_phase(IDLE);
        self.playing.store(!self.queue.lock().unwrap().is_empty(), Ordering::SeqCst);
        let w = Arc::clone(self);
        // dropping the old JoinHandle detaches the stuck thread
        *self.worker.lock().unwrap() = Some(thread::spawn(move || w.worker_loop()));
        self.cv.notify_all();
    }

    /// Every 0.5 s: reset a stuck worker (at most every 10 s), or when asked to.
    fn watchdog(self: &Arc<Self>) {
        while !self.stopped() {
            thread::sleep(Duration::from_millis(500));
            let asked = self.reset_requested.swap(false, Ordering::SeqCst);
            let since_reset = self.now_ms().saturating_sub(self.last_reset.load(Ordering::SeqCst));
            if asked {
                self.reset("asked to");
            } else if let Some(ms) = self.stuck_for() {
                if self.last_reset.load(Ordering::SeqCst) == 0 || since_reset > 10_000 {
                    let what = if self.phase.load(Ordering::SeqCst) == WRITE { "writing audio" } else { "synthesizing" };
                    self.reset(&format!("the worker has been stuck {what} for {:.1} s", ms as f64 / 1000.0));
                }
            }
        }
    }

    /// Has interrupt() been called since `ep` was read?
    fn interrupted(&self, ep: u64) -> bool {
        self.epoch.load(Ordering::SeqCst) != ep
    }

    /// Stream float32 PCM to PortAudio in 20 ms chunks, stopping at an interrupt.
    fn play_samples(&self, samples: &[f32], ep: u64) {
        let stream = self.out_stream.load(Ordering::SeqCst);
        if samples.is_empty() || stream.is_null() {
            return;
        }
        unsafe {
            if pa::Pa_IsStreamActive(stream) == 0 {
                pa::Pa_StartStream(stream);
            }
        }
        const CHUNK: usize = 480; // 20 ms at 24 kHz — the interrupt latency
        let mut offset = 0;
        while offset < samples.len() && !self.stopped() && !self.interrupted(ep) {
            let count = CHUNK.min(samples.len() - offset);
            self.set_phase(WRITE);
            if STALL_NEXT_WRITE.swap(false, Ordering::SeqCst) {
                thread::sleep(Duration::from_secs(30)); // "blocked in Pa_WriteStream"
                return;
            }
            let err = unsafe {
                pa::Pa_WriteStream(stream, samples[offset..].as_ptr() as *const _, count as c_ulong)
            };
            self.set_phase(IDLE);
            if err != pa::PaErrorCode_paNoError as pa::PaError
                && err != pa::PaErrorCode_paOutputUnderflowed as pa::PaError
            {
                eprintln!("[!] PA write error: {}", pa_error_text(err));
                break;
            }
            offset += count;
        }
    }

    // ── Fallback backend: `espeak-ng` ──
    fn speak_one_say(&self, text: &str) {
        if text.is_empty() || self.stopped() {
            return;
        }
        let safe = sanitize(text);
        if safe.is_empty() {
            return;
        }
        let rate = cfg::TTS_RATE.to_string();
        // Writes the WAV file; playback happens separately.
        let argv: Vec<&OsStr> = vec![
            OsStr::new("espeak-ng"), OsStr::new("-v"), OsStr::new(cfg::TTS_VOICE),
            OsStr::new("-s"), OsStr::new(&rate), OsStr::new("-g"), OsStr::new("5"),
            OsStr::new("-w"), OsStr::new("/tmp/demascas_tts.wav"),
            OsStr::new("--"), OsStr::from_bytes(&safe),
        ];
        let c_argv: Vec<CString> = argv.iter().map(|a| cstr_prefix(a.as_bytes())).collect();
        let mut ptrs: Vec<*const libc::c_char> = c_argv.iter().map(|c| c.as_ptr()).collect();
        ptrs.push(ptr::null());

        let pid = unsafe { libc::fork() };
        if pid == 0 {
            unsafe {
                libc::execvp(ptrs[0], ptrs.as_ptr());
                libc::_exit(1);
            }
        } else if pid > 0 {
            self.current_pid.store(pid, Ordering::SeqCst);
            let mut status = 0;
            unsafe { libc::waitpid(pid, &mut status, 0) };
            self.current_pid.store(0, Ordering::SeqCst);
        }
    }

    fn speak_one(&self, text: &str) {
        if self.backend == Backend::Kokoro {
            self.speak_one_kokoro(text);
        } else {
            self.speak_one_say(text);
        }
    }

    #[cfg(has_sherpa_onnx)]
    fn speak_one_kokoro(&self, text: &str) {
        let handle = self.tts_handle.load(Ordering::SeqCst);
        let ep = self.epoch.load(Ordering::SeqCst);
        if text.is_empty() || self.stopped() || handle.is_null() {
            return;
        }
        let safe = sanitize(text);
        if safe.is_empty() {
            return;
        }
        // Ensure output stream is running (may have been aborted by interrupt)
        let stream = self.out_stream.load(Ordering::SeqCst);
        if !stream.is_null() && unsafe { pa::Pa_IsStreamActive(stream) } == 0 {
            unsafe { pa::Pa_StartStream(stream) };
        }
        self.set_phase(SYNTH);
        let audio = kokoro::generate(handle, &safe);
        self.set_phase(IDLE);
        match kokoro::samples(audio) {
            None => {
                kokoro::free(audio);
                eprintln!("[!] Kokoro generated 0 samples — falling back to say");
                self.speak_one_say(text);
            }
            Some(samples) => {
                let sr = kokoro::sample_rate(audio);
                println!("[*] Kokoro generated {} samples ({} s)", samples.len(), g((samples.len() as f32 / sr as f32) as f64));
                let stream = self.out_stream.load(Ordering::SeqCst);
                if !stream.is_null() && unsafe { pa::Pa_IsStreamActive(stream) } == 0 {
                    println!("[*] Restarting PA output stream...");
                }
                if !self.interrupted(ep) {
                    self.play_samples(samples, ep);
                }
                kokoro::free(audio);
            }
        }
    }

    #[cfg(not(has_sherpa_onnx))]
    fn speak_one_kokoro(&self, text: &str) {
        self.speak_one_say(text);
    }

    // ── Worker (double-buffered: pre-synthesize next while playing) ──
    fn worker_loop(self: &Arc<Self>) {
        let generation = self.generation.load(Ordering::SeqCst);
        let current = || self.generation.load(Ordering::SeqCst) == generation;
        while !self.stopped() && current() {
            let sentence;
            {
                let q = self.queue.lock().unwrap();
                let (mut q, _) = self
                    .cv
                    .wait_timeout_while(q, Duration::from_millis(100), |q| q.is_empty() && !self.stopped())
                    .unwrap();
                if self.stopped() || !current() {
                    break;
                }
                match q.pop_front() {
                    None => {
                        self.playing.store(false, Ordering::SeqCst);
                        continue;
                    }
                    Some(s) => sentence = s,
                }
            }

            self.playing.store(true, Ordering::SeqCst);

            #[cfg(has_sherpa_onnx)]
            let handled = self.kokoro_double_buffer(&sentence);
            #[cfg(not(has_sherpa_onnx))]
            let handled = false;
            if !handled {
                self.speak_one(&sentence);
            }
            if !current() {
                break; // reset while this sentence was stuck — the new worker owns the state now
            }

            let q = self.queue.lock().unwrap();
            if q.is_empty() {
                self.playing.store(false, Ordering::SeqCst);
            }
        }
    }

    /// Kokoro path of the worker loop. Returns false when not applicable
    /// (so the caller uses speak_one, as the C++ `else` branch does).
    #[cfg(has_sherpa_onnx)]
    fn kokoro_double_buffer(&self, sentence: &str) -> bool {
        let handle = self.tts_handle.load(Ordering::SeqCst);
        let ep = self.epoch.load(Ordering::SeqCst);
        let generation = self.generation.load(Ordering::SeqCst);
        if !(self.backend == Backend::Kokoro && !handle.is_null() && !self.stopped()) {
            return false;
        }
        let safe = sanitize(sentence);
        if safe.is_empty() {
            return true;
        }
        self.set_phase(SYNTH);
        let audio = kokoro::generate(handle, &safe);
        self.set_phase(IDLE);
        let Some(samples) = kokoro::samples(audio) else {
            kokoro::free(audio);
            self.speak_one_say(sentence); // fallback
            return true;
        };

        // Peek at the next sentence — synthesize it while this one plays.
        let next_safe: Vec<u8> = self.queue.lock().unwrap().front().map(|s| sanitize(s)).unwrap_or_default();
        thread::scope(|scope| {
            let prefetch = (!next_safe.is_empty() && !self.stopped()).then(|| {
                let h = SendPtr(handle);
                let text = next_safe.clone();
                scope.spawn(move || {
                    let h = h;
                    SendPtr(kokoro::generate(h.0, &text))
                })
            });

            if !self.interrupted(ep) {
                self.play_samples(samples, ep);
            }
            kokoro::free(audio);

            if let Some(job) = prefetch {
                let next_audio = job.join().unwrap().0;
                if let Some(next_samples) = kokoro::samples(next_audio) {
                    // Only if it's still the next thing to say — an interrupt clears the queue
                    let still_next = {
                        let mut q = self.queue.lock().unwrap();
                        // an abandoned worker (reset while stuck) must not take the new one's sentence
                        let yes = self.generation.load(Ordering::SeqCst) == generation
                            && q.front().is_some_and(|f| sanitize(f) == next_safe);
                        if yes {
                            q.pop_front();
                        }
                        yes
                    };
                    if still_next && !self.stopped() && !self.interrupted(ep) {
                        self.play_samples(next_samples, ep);
                    }
                }
                kokoro::free(next_audio);
            }
        });
        true
    }
}

impl Tts {
    pub fn new() -> Self {
        let mut tts_handle: *mut std::ffi::c_void = ptr::null_mut();
        let mut out_stream: *mut pa::PaStream = ptr::null_mut();
        let backend = if cfg::USE_KOKORO && init_kokoro(&mut tts_handle, &mut out_stream) {
            Backend::Kokoro
        } else {
            Backend::Say
        };

        let inner = Arc::new(Inner {
            backend,
            tts_handle: AtomicPtr::new(tts_handle),
            out_stream: AtomicPtr::new(out_stream),
            queue: Mutex::new(VecDeque::new()),
            cv: Condvar::new(),
            current_pid: AtomicI32::new(0),
            playing: AtomicBool::new(false),
            stop: AtomicBool::new(false),
            epoch: AtomicU64::new(0),
            phase: AtomicU8::new(IDLE),
            phase_since: AtomicU64::new(0),
            clock: Instant::now(),
            generation: AtomicU64::new(0),
            resets: AtomicU64::new(0),
            last_reset: AtomicU64::new(0),
            reset_requested: AtomicBool::new(false),
            sample_rate: AtomicI32::new(cfg::KOKORO_SAMPLE_RATE as i32),
            worker: Mutex::new(None),
        });
        let w = Arc::clone(&inner);
        *inner.worker.lock().unwrap() = Some(thread::spawn(move || w.worker_loop()));
        let wd = Arc::clone(&inner);
        thread::spawn(move || wd.watchdog());

        if backend == Backend::Kokoro {
            println!(
                "[✓] TTS ready  (backend=Kokoro, model={}, rate={} Hz, CPU)",
                cfg::KOKORO_MODEL_DIR,
                cfg::KOKORO_SAMPLE_RATE
            );
        } else {
            println!("[✓] TTS ready  (backend=espeak-ng, voice={}, rate={} wpm)", cfg::TTS_VOICE, cfg::TTS_RATE);
        }
        Tts { inner, muted: AtomicBool::new(false) }
    }

    /// Enqueue a sentence (thread-safe, non-blocking).
    pub fn is_muted(&self) -> bool {
        self.muted.load(Ordering::SeqCst)
    }

    /// Text mode: nothing is spoken or played (the transcript still shows every sentence).
    pub fn set_muted(&self, on: bool) {
        self.muted.store(on, Ordering::SeqCst);
    }

    pub fn enqueue(&self, text: &str) {
        if text.is_empty() {
            return;
        }
        if self.muted.load(Ordering::SeqCst) {
            println!("[🔇 SAY] {text}"); // text mode: keep it in the transcript
            return;
        }
        self.inner.queue.lock().unwrap().push_back(text.to_string());
        self.inner.cv.notify_one();
    }

    /// Kill current speech and discard all pending sentences (< 5 ms).
    pub fn interrupt(&self) {
        self.inner.queue.lock().unwrap().clear();
        let pid = self.inner.current_pid.swap(0, Ordering::SeqCst);
        if pid > 0 {
            unsafe {
                libc::kill(pid, libc::SIGTERM);
                libc::waitpid(pid, ptr::null_mut(), libc::WNOHANG);
            }
        }
        // Don't abort the stream under the worker's feet — playback stops within 20 ms
        self.inner.epoch.fetch_add(1, Ordering::SeqCst);
        self.inner.playing.store(false, Ordering::SeqCst);
    }

    pub fn is_playing(&self) -> bool {
        self.inner.playing.load(Ordering::SeqCst)
    }

    /// A handle other threads can use to watch and reset the voice (the self-monitor).
    pub fn monitor(&self) -> TtsMonitor {
        TtsMonitor(Arc::clone(&self.inner))
    }

    pub fn health(&self) -> serde_json::Value {
        let mut h = self.monitor().health();
        h["muted"] = serde_json::json!(self.is_muted());
        h
    }

    /// Block until all queued sentences are spoken (or interrupted).
    pub fn wait_done(&self) {
        while self.inner.playing.load(Ordering::SeqCst) && !self.inner.stopped() {
            thread::sleep(Duration::from_millis(50));
        }
    }

    /// Play a short system sound asynchronously ("Glass", "Tink").
    pub fn play_sound(&self, name: &str) {
        if self.muted.load(Ordering::SeqCst) {
            return;
        }
        play_sound(name);
    }

    /// Clean shutdown — stop worker, destroy TTS engine.
    pub fn shutdown(&mut self) {
        self.inner.stop.store(true, Ordering::SeqCst);
        self.interrupt();
        self.inner.cv.notify_all();
        let worker = self.inner.worker.lock().unwrap().take();
        if let Some(w) = worker {
            if self.inner.stuck_for().is_none() {
                let _ = w.join(); // a stuck worker is left behind rather than hanging the exit
            }
        }
        let stream = self.inner.out_stream.swap(ptr::null_mut(), Ordering::SeqCst);
        if !stream.is_null() {
            unsafe {
                pa::Pa_StopStream(stream);
                pa::Pa_CloseStream(stream);
                pa::Pa_Terminate();
            }
        }
        #[cfg(has_sherpa_onnx)]
        {
            let h = self.inner.tts_handle.swap(ptr::null_mut(), Ordering::SeqCst);
            if !h.is_null() {
                kokoro::destroy(h);
            }
        }
    }
}

/// Shared view of the TTS worker for other threads.
#[derive(Clone)]
pub struct TtsMonitor(Arc<Inner>);

impl TtsMonitor {
    /// Rebuild the worker and output stream (the troubleshooter's `reset_tts`).
    pub fn request_reset(&self) {
        self.0.reset_requested.store(true, Ordering::SeqCst);
    }

    pub fn resets(&self) -> u64 {
        self.0.resets.load(Ordering::SeqCst)
    }

    /// Say something from another thread (not in text mode — the caller checks).
    pub fn say(&self, text: &str) {
        self.0.queue.lock().unwrap().push_back(text.to_string());
        self.0.cv.notify_one();
    }

    /// For the daemon's state file: is speech working, and what is the worker doing.
    pub fn health(&self) -> serde_json::Value {
        let i = &self.0;
        let since = i.now_ms().saturating_sub(i.phase_since.load(Ordering::SeqCst));
        let last_reset = i.last_reset.load(Ordering::SeqCst);
        let stuck = i.stuck_for().is_some();
        let phase = ["idle", "synth", "write"][i.phase.load(Ordering::SeqCst).min(2) as usize];
        let engine = if i.backend == Backend::Kokoro { "kokoro" } else { "espeak/say" };
        let open = i.backend != Backend::Kokoro || !i.out_stream.load(Ordering::SeqCst).is_null();
        let last_reset_ago = if last_reset == 0 {
            serde_json::Value::Null
        } else {
            serde_json::json!(i.now_ms().saturating_sub(last_reset) / 1000)
        };
        serde_json::json!({
            "engine": engine,
            "phase": phase,
            "phase_secs": (since as f64 / 100.0).round() / 10.0,
            "playing": i.playing.load(Ordering::SeqCst),
            "queue": i.queue.lock().map(|q| q.len()).unwrap_or(0),
            "stuck": stuck,
            "resets": i.resets.load(Ordering::SeqCst),
            "last_reset_secs_ago": last_reset_ago,
            "output_open": open,
            "ok": !stuck && open,
        })
    }
}

impl Drop for Tts {
    fn drop(&mut self) {
        self.shutdown();
    }
}

// ── Kokoro initialisation ─────────────────────────────────────────────

#[cfg(has_sherpa_onnx)]
fn init_kokoro(handle: &mut *mut std::ffi::c_void, out_stream: &mut *mut pa::PaStream) -> bool {
    let Ok(cwd) = std::env::current_dir() else { return false };
    let base = format!("{}/{}", cwd.display(), cfg::KOKORO_MODEL_DIR);
    let Some((tts, sr, speakers)) = kokoro::create(&base) else { return false };
    *handle = tts as *mut std::ffi::c_void;
    println!("[*] Kokoro model loaded (sample_rate={sr} Hz, speakers={speakers})");

    if !open_output_stream(sr, out_stream) {
        eprintln!("[!] Cannot open audio output stream.");
        kokoro::destroy(*handle);
        *handle = ptr::null_mut();
        return false;
    }
    true
}

#[cfg(not(has_sherpa_onnx))]
fn init_kokoro(_handle: &mut *mut std::ffi::c_void, _out: &mut *mut pa::PaStream) -> bool {
    println!("[*] sherpa-onnx not compiled in — Kokoro unavailable");
    false
}

/// PortAudio's default output. On Linux that is often a raw ALSA port (an HDMI
/// monitor, hw:0,3) that rejects Kokoro's 24 kHz, so prefer the sound server's
/// device, which resamples to whatever the speakers need.
#[cfg_attr(not(has_sherpa_onnx), allow(dead_code))]
fn output_device() -> pa::PaDeviceIndex {
    #[cfg(target_os = "linux")]
    for want in ["pipewire", "pulse", "default"] {
        for i in 0..unsafe { pa::Pa_GetDeviceCount() } {
            let info = unsafe { pa::Pa_GetDeviceInfo(i) };
            if info.is_null() || unsafe { (*info).maxOutputChannels } < 1 {
                continue;
            }
            if unsafe { std::ffi::CStr::from_ptr((*info).name) }.to_bytes() == want.as_bytes() {
                return i;
            }
        }
    }
    unsafe { pa::Pa_GetDefaultOutputDevice() }
}

#[cfg_attr(not(has_sherpa_onnx), allow(dead_code))]
fn open_output_stream(sample_rate: i32, out_stream: &mut *mut pa::PaStream) -> bool {
    if !out_stream.is_null() {
        return true;
    }
    unsafe { pa::Pa_Initialize() }; // TTS manages its own PA reference

    let out_dev = output_device();
    if out_dev == pa::paNoDevice {
        eprintln!("[!] PortAudio: no default output device found!");
        return false;
    }
    let info = unsafe { pa::Pa_GetDeviceInfo(out_dev) };
    if !info.is_null() {
        let i = unsafe { &*info };
        let name = unsafe { std::ffi::CStr::from_ptr(i.name) }.to_string_lossy();
        println!(
            "[*] TTS output device: {name} (idx={out_dev}, maxOut={}, defaultSR={})",
            i.maxOutputChannels,
            g(i.defaultSampleRate)
        );
    }

    let out_params = pa::PaStreamParameters {
        device: out_dev,
        channelCount: 1,
        sampleFormat: pa::paFloat32 as pa::PaSampleFormat,
        suggestedLatency: if info.is_null() { 0.01 } else { unsafe { (*info).defaultLowOutputLatency } },
        hostApiSpecificStreamInfo: ptr::null_mut(),
    };

    let err = unsafe {
        pa::Pa_OpenStream(
            out_stream,
            ptr::null(),
            &out_params,
            sample_rate as f64,
            256,
            pa::paClipOff as pa::PaStreamFlags,
            None,
            ptr::null_mut(),
        )
    };
    if err != pa::PaErrorCode_paNoError as pa::PaError {
        eprintln!("[!] PA output open: {}", pa_error_text(err));
        *out_stream = ptr::null_mut();
        return false;
    }
    let err = unsafe { pa::Pa_StartStream(*out_stream) };
    if err != pa::PaErrorCode_paNoError as pa::PaError {
        eprintln!("[!] PA output start: {}", pa_error_text(err));
        unsafe { pa::Pa_CloseStream(*out_stream) };
        *out_stream = ptr::null_mut();
        return false;
    }
    println!("[✓] TTS PortAudio stream open ({sample_rate} Hz, float32, mono)");

    // Short test tone (440 Hz, 0.15 s) to verify audio output works
    const TEST_SAMPLES: usize = 3600;
    let buf: Vec<f32> = (0..TEST_SAMPLES)
        .map(|i| 0.2f32 * (2.0f32 * 3.14159265f32 * 440.0f32 * i as f32 / sample_rate as f32).sin())
        .collect();
    let te = unsafe { pa::Pa_WriteStream(*out_stream, buf.as_ptr() as *const _, TEST_SAMPLES as c_ulong) };
    if te == pa::PaErrorCode_paNoError as pa::PaError {
        println!("[✓] TTS test tone played (440 Hz, 0.15 s)");
    } else {
        eprintln!("[!] TTS test tone FAILED: {}", pa_error_text(te));
    }
    true
}

// ── Sound effects ─────────────────────────────────────────────────────

/// Linux: a freedesktop theme sound via pw-play ("Glass" → message, else volume-change).
#[cfg(target_os = "linux")]
pub fn play_sound(name: &str) {
    let path = format!(
        "/usr/share/sounds/freedesktop/stereo/{}",
        if name == "Glass" { "message.oga" } else { "audio-volume-change.oga" }
    );
    let readable = |p: &str, mode| {
        let c = CString::new(p).unwrap();
        unsafe { libc::access(c.as_ptr(), mode) == 0 }
    };
    if !readable(&path, libc::R_OK) || !readable("/usr/bin/pw-play", libc::X_OK) {
        return;
    }
    thread::spawn(move || {
        // The daemon's LD_LIBRARY_PATH points at bundled audio libs that
        // must not leak into the system player.
        let _ = std::process::Command::new("/usr/bin/pw-play")
            .arg(&path)
            .env_remove("LD_LIBRARY_PATH")
            .env_remove("ALSA_PLUGIN_DIR")
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .status();
    });
}
