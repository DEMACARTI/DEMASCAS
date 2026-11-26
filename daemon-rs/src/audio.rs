//! PortAudio-based audio capture. End of speech comes from Silero VAD
//! (sherpa-onnx), or from an energy threshold when that model is missing.

use std::ffi::CStr;
use std::os::raw::{c_ulong, c_void};
use std::ptr;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::thread;
use std::time::{Duration, Instant};

use crate::config as cfg;
use crate::ffi::pa;
use crate::speech::Vad;

/// State shared with the real-time callback (heap-pinned, passed as user data).
struct Shared {
    ring: Mutex<Vec<f32>>,
}

pub struct AudioEngine {
    stream: *mut pa::PaStream,
    shared: Box<Shared>,
    active: AtomicBool,
    vad: Option<Vad>,
}

pub fn pa_error_text(err: pa::PaError) -> String {
    // SAFETY: Pa_GetErrorText returns a static C string.
    unsafe { CStr::from_ptr(pa::Pa_GetErrorText(err)).to_string_lossy().into_owned() }
}

/// PortAudio callback — runs on a high-priority audio thread.
unsafe extern "C" fn pa_callback(
    input: *const c_void,
    _output: *mut c_void,
    frames: c_ulong,
    _time: *const pa::PaStreamCallbackTimeInfo,
    _flags: pa::PaStreamCallbackFlags,
    user: *mut c_void,
) -> i32 {
    let shared = &*(user as *const Shared);
    if !input.is_null() {
        let samples = std::slice::from_raw_parts(input as *const f32, frames as usize);
        if let Ok(mut ring) = shared.ring.lock() {
            ring.extend_from_slice(samples);
        }
    }
    pa::PaStreamCallbackResult_paContinue as i32
}

impl AudioEngine {
    pub fn new() -> Self {
        unsafe { pa::Pa_Initialize() };
        AudioEngine {
            stream: ptr::null_mut(),
            shared: Box::new(Shared { ring: Mutex::new(Vec::new()) }),
            active: AtomicBool::new(false),
            vad: None,
        }
    }

    /// Use Silero VAD for end of speech. False (energy VAD stays) if it can't load.
    pub fn enable_vad(&mut self, model: &str) -> bool {
        self.vad = Vad::new(model);
        if self.vad.is_some() {
            println!("[✓] Silero VAD ready  (ends a command after {} s of silence)", crate::util::g(cfg::VAD_END_SILENCE as f64));
        }
        self.vad.is_some()
    }

    /// Print all available audio input devices to stdout.
    pub fn list_devices() {
        let count = unsafe { pa::Pa_GetDeviceCount() };
        if count <= 0 {
            println!("[*] No audio devices found.");
            return;
        }
        let def_in = unsafe { pa::Pa_GetDefaultInputDevice() };
        println!("\n── Audio Input Devices ─────────────────────────");
        for i in 0..count {
            let info = unsafe { pa::Pa_GetDeviceInfo(i) };
            if info.is_null() {
                continue;
            }
            let info = unsafe { &*info };
            if info.maxInputChannels > 0 {
                let marker = if i == def_in { "  ← DEFAULT" } else { "" };
                let name = unsafe { CStr::from_ptr(info.name) }.to_string_lossy();
                println!("  [{i}] {name}{marker}");
            }
        }
        println!("────────────────────────────────────────────────\n");
    }

    /// Open an input device and start capturing (-1 = system default).
    pub fn start(&mut self, device_index: i32) -> bool {
        if self.active.load(Ordering::SeqCst) {
            return true;
        }
        let user = &*self.shared as *const Shared as *mut c_void;
        let err;
        if device_index < 0 {
            err = unsafe {
                pa::Pa_OpenDefaultStream(
                    &mut self.stream,
                    1, // mono input
                    0, // no output
                    pa::paFloat32 as pa::PaSampleFormat,
                    cfg::SAMPLE_RATE as f64,
                    cfg::FRAMES_PER_BUFFER as c_ulong,
                    Some(pa_callback),
                    user,
                )
            };
        } else {
            let info = unsafe { pa::Pa_GetDeviceInfo(device_index) };
            if info.is_null() || unsafe { (*info).maxInputChannels } < 1 {
                eprintln!("[!] Device {device_index} has no input channels — falling back to default.");
                return self.start(-1);
            }
            let params = pa::PaStreamParameters {
                device: device_index,
                channelCount: 1,
                sampleFormat: pa::paFloat32 as pa::PaSampleFormat,
                suggestedLatency: unsafe { (*info).defaultLowInputLatency },
                hostApiSpecificStreamInfo: ptr::null_mut(),
            };
            err = unsafe {
                pa::Pa_OpenStream(
                    &mut self.stream,
                    &params,
                    ptr::null(),
                    cfg::SAMPLE_RATE as f64,
                    cfg::FRAMES_PER_BUFFER as c_ulong,
                    pa::paNoFlag as pa::PaStreamFlags,
                    Some(pa_callback),
                    user,
                )
            };
        }

        if err != pa::PaErrorCode_paNoError as pa::PaError {
            eprintln!("[!] PortAudio open error: {}", pa_error_text(err));
            return false;
        }

        let err = unsafe { pa::Pa_StartStream(self.stream) };
        if err != pa::PaErrorCode_paNoError as pa::PaError {
            eprintln!("[!] PortAudio start error: {}", pa_error_text(err));
            unsafe { pa::Pa_CloseStream(self.stream) };
            self.stream = ptr::null_mut();
            return false;
        }

        self.active.store(true, Ordering::SeqCst);
        let dev = if device_index < 0 { "default".to_string() } else { device_index.to_string() };
        println!("[✓] Microphone opened (16 kHz mono, device={dev})");
        true
    }

    /// Stop capturing and close the stream.
    pub fn stop(&mut self) {
        if !self.active.load(Ordering::SeqCst) {
            return;
        }
        unsafe {
            pa::Pa_StopStream(self.stream);
            pa::Pa_CloseStream(self.stream);
        }
        self.stream = ptr::null_mut();
        self.active.store(false, Ordering::SeqCst);
    }

    /// False after sleep/wake kills the audio device.
    pub fn is_stream_healthy(&self) -> bool {
        if !self.active.load(Ordering::SeqCst) || self.stream.is_null() {
            return false;
        }
        unsafe { pa::Pa_IsStreamActive(self.stream) == 1 }
    }

    /// Full reinit: tear down PortAudio, re-enumerate devices, re-open stream.
    pub fn reinit_on_wake(&mut self, device_index: i32) -> bool {
        println!("[AUDIO] Reinitializing after sleep/wake...");

        if !self.stream.is_null() {
            unsafe {
                pa::Pa_StopStream(self.stream);
                pa::Pa_CloseStream(self.stream);
            }
            self.stream = ptr::null_mut();
        }
        self.active.store(false, Ordering::SeqCst);
        unsafe { pa::Pa_Terminate() };

        // Give the OS a moment to re-enumerate audio devices
        thread::sleep(Duration::from_millis(500));

        let err = unsafe { pa::Pa_Initialize() };
        if err != pa::PaErrorCode_paNoError as pa::PaError {
            eprintln!("[!] PortAudio re-init failed: {}", pa_error_text(err));
            return false;
        }

        self.shared.ring.lock().unwrap().clear();

        let ok = self.start(device_index);
        if ok {
            println!("[AUDIO] Successfully reinitialized after wake.");
        } else {
            eprintln!("[!] Failed to reopen audio stream after wake.");
        }
        ok
    }

    /// Drain the ring buffer, returning all accumulated samples.
    pub fn drain(&self) -> Vec<f32> {
        std::mem::take(&mut *self.shared.ring.lock().unwrap())
    }

    /// RMS energy of a buffer.
    pub fn rms(data: &[f32]) -> f32 {
        if data.is_empty() {
            return 0.0;
        }
        let sum: f64 = data.iter().map(|&x| x as f64 * x as f64).sum();
        (sum / data.len() as f64).sqrt() as f32
    }

    /// Record a fixed-duration chunk (for periodic wake-word scans).
    pub fn capture_chunk(&self, seconds: f32) -> Vec<f32> {
        self.drain(); // flush stale samples
        let deadline = Instant::now() + Duration::from_millis((seconds * 1000.0) as u64);
        while Instant::now() < deadline {
            thread::sleep(Duration::from_millis(50));
        }
        self.drain()
    }

    /// Wait for speech onset, then record until silence.
    /// Returns an empty vector on timeout (no speech detected).
    pub fn capture_utterance(&self, timeout_sec: f32, silence_sec: f32) -> Vec<f32> {
        self.drain(); // start clean

        let deadline = Instant::now() + Duration::from_millis((timeout_sec * 1000.0) as u64);
        let mut utterance = Utterance::new(self.vad.as_ref(), silence_sec);
        let poll = if self.vad.is_some() { 30 } else { 100 };
        while Instant::now() < deadline {
            thread::sleep(Duration::from_millis(poll));
            if utterance.feed(&self.drain()) {
                break; // silence detected — utterance complete
            }
        }
        utterance.finish()
    }
}

/// Collects one utterance from a stream of audio buffers: waits for speech,
/// records it, and reports when it has ended.
pub struct Utterance<'a> {
    vad: Option<&'a Vad>,
    silence_samples: usize,
    pending: Vec<f32>,  // VAD: samples not yet a full window
    pre_roll: Vec<f32>, // VAD: audio from just before speech was detected
    recording: Vec<f32>,
    started: bool,
    quiet: usize, // samples since speech was last heard
    done: bool,
}

impl<'a> Utterance<'a> {
    /// `silence_sec` ends the utterance in energy mode; with a VAD it's `VAD_END_SILENCE`.
    pub fn new(vad: Option<&'a Vad>, silence_sec: f32) -> Self {
        if let Some(v) = vad {
            v.reset();
        }
        Utterance {
            vad,
            silence_samples: (silence_sec * cfg::SAMPLE_RATE as f32) as usize,
            pending: Vec::new(),
            pre_roll: Vec::new(),
            recording: Vec::new(),
            started: false,
            quiet: 0,
            done: false,
        }
    }

    /// Feed the next buffer; true once the utterance has ended.
    pub fn feed(&mut self, buf: &[f32]) -> bool {
        if self.done || buf.is_empty() {
            return self.done;
        }
        match self.vad {
            Some(vad) => self.feed_vad(vad, buf),
            None => self.feed_energy(buf),
        }
        let max = (cfg::COMMAND_MAX_SEC * cfg::SAMPLE_RATE as f32) as usize;
        if self.recording.len() >= max {
            self.done = true;
        }
        self.done
    }

    fn feed_vad(&mut self, vad: &Vad, buf: &[f32]) {
        let pre_roll_max = (cfg::VAD_PRE_ROLL * cfg::SAMPLE_RATE as f32) as usize;
        self.pending.extend_from_slice(buf);
        let mut used = 0;
        while !self.done && self.pending.len() - used >= Vad::WINDOW {
            let window = &self.pending[used..used + Vad::WINDOW];
            used += Vad::WINDOW;
            let speech = vad.accept(window);
            if self.started {
                self.recording.extend_from_slice(window);
                self.done = !speech;
            } else {
                self.pre_roll.extend_from_slice(window);
                if speech {
                    self.started = true;
                    self.recording = std::mem::take(&mut self.pre_roll);
                } else if self.pre_roll.len() > pre_roll_max {
                    self.pre_roll.drain(..self.pre_roll.len() - pre_roll_max);
                }
            }
        }
        self.pending.drain(..used);
    }

    fn feed_energy(&mut self, buf: &[f32]) {
        if AudioEngine::rms(buf) >= cfg::VAD_ENERGY_THRESHOLD {
            self.started = true;
            self.quiet = 0;
        } else if self.started {
            self.quiet += buf.len();
        }
        if self.started {
            self.recording.extend_from_slice(buf);
            self.done = self.quiet >= self.silence_samples;
        }
    }

    /// The recorded speech (empty if none was heard).
    pub fn finish(self) -> Vec<f32> {
        self.recording
    }
}

/// Why the microphone can't hear the user, if it can't (Linux/PipeWire; None when unknown).
///
/// With no microphone present — headset off or in its music-only profile, nothing in the
/// jack — PipeWire hands the daemon the speakers' monitor instead: it would hear only its own voice.
pub fn mic_problem() -> Option<String> {
    #[cfg(target_os = "linux")]
    {
        let out = std::process::Command::new("wpctl")
            .args(["inspect", "@DEFAULT_AUDIO_SOURCE@"])
            .output()
            .ok()?; // no wpctl: can't tell
        let text = String::from_utf8_lossy(&out.stdout);
        let class = text.lines().find(|l| l.contains("media.class")).unwrap_or("");
        if !out.status.success() || class.is_empty() || class.contains("Audio/Sink") {
            return Some("no microphone is connected".into());
        }
    }
    None
}

impl Drop for AudioEngine {
    fn drop(&mut self) {
        self.stop();
        unsafe { pa::Pa_Terminate() };
    }
}
