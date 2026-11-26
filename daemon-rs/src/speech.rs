//! The Ears' front end (sherpa-onnx): Silero VAD finds where speech ends,
//! the keyword spotter listens for the wake word.
//!
//! Both are optional — without their models (or without sherpa-onnx) the
//! daemon falls back to energy VAD and whisper wake scanning.

use std::path::Path;

#[cfg_attr(not(has_sherpa_onnx), allow(dead_code))]
fn readable(path: &str, what: &str) -> bool {
    let ok = Path::new(path).is_file();
    if !ok {
        println!("[*] {what} not found at {path}");
    }
    ok
}

#[cfg(has_sherpa_onnx)]
mod imp {
    use std::ffi::{CStr, CString};

    use super::readable;
    use crate::config as cfg;
    use crate::ffi::sherpa as so;

    // ── Silero VAD ────────────────────────────────────────────────────

    pub struct Vad {
        p: *const so::SherpaOnnxVoiceActivityDetector,
    }

    impl Vad {
        /// Samples per call to `accept` (Silero's window at 16 kHz).
        pub const WINDOW: usize = 512;

        pub fn new(model: &str) -> Option<Vad> {
            if !readable(model, "Silero VAD") {
                return None;
            }
            let model_c = CString::new(model).ok()?;
            let mut c: so::SherpaOnnxVadModelConfig = unsafe { std::mem::zeroed() };
            c.silero_vad.model = model_c.as_ptr();
            c.silero_vad.threshold = cfg::VAD_THRESHOLD;
            c.silero_vad.min_silence_duration = cfg::VAD_END_SILENCE;
            c.silero_vad.min_speech_duration = cfg::VAD_MIN_SPEECH;
            c.silero_vad.window_size = Self::WINDOW as i32;
            c.silero_vad.max_speech_duration = cfg::COMMAND_MAX_SEC;
            c.sample_rate = cfg::SAMPLE_RATE;
            c.num_threads = 1;
            c.provider = c"cpu".as_ptr();
            let p = unsafe { so::SherpaOnnxCreateVoiceActivityDetector(&c, cfg::COMMAND_MAX_SEC + 5.0) };
            if p.is_null() {
                eprintln!("[!] SherpaOnnxCreateVoiceActivityDetector() failed");
                return None;
            }
            Some(Vad { p })
        }

        /// Feed one `WINDOW` of samples. True while inside speech — it stays true
        /// until `VAD_END_SILENCE` seconds of silence have passed.
        pub fn accept(&self, window: &[f32]) -> bool {
            unsafe {
                so::SherpaOnnxVoiceActivityDetectorAcceptWaveform(self.p, window.as_ptr(), window.len() as i32);
                let speech = so::SherpaOnnxVoiceActivityDetectorDetected(self.p) == 1;
                // We keep our own recording — drop the segments the VAD collects.
                if so::SherpaOnnxVoiceActivityDetectorEmpty(self.p) == 0 {
                    so::SherpaOnnxVoiceActivityDetectorClear(self.p);
                }
                speech
            }
        }

        pub fn reset(&self) {
            unsafe { so::SherpaOnnxVoiceActivityDetectorReset(self.p) };
        }
    }

    impl Drop for Vad {
        fn drop(&mut self) {
            unsafe { so::SherpaOnnxDestroyVoiceActivityDetector(self.p) };
        }
    }

    // ── Keyword spotter (wake word) ──────────────────────────────────

    pub struct KeywordSpotter {
        spotter: *const so::SherpaOnnxKeywordSpotter,
        stream: *const so::SherpaOnnxOnlineStream,
    }

    impl KeywordSpotter {
        /// `keywords`: one per line, BPE-tokenized (see `cfg::KWS_KEYWORDS`).
        pub fn new(dir: &str, keywords: &str) -> Option<KeywordSpotter> {
            let path = |name: &str| format!("{dir}/{name}");
            let files = [path(cfg::KWS_ENCODER), path(cfg::KWS_DECODER), path(cfg::KWS_JOINER), path("tokens.txt")];
            if !files.iter().all(|f| readable(f, "Keyword spotter model")) {
                return None;
            }
            let [enc, dec, join, tokens] = files.map(|f| CString::new(f).unwrap());
            let kw = CString::new(keywords).ok()?;

            let mut c: so::SherpaOnnxKeywordSpotterConfig = unsafe { std::mem::zeroed() };
            c.feat_config.sample_rate = cfg::SAMPLE_RATE;
            c.feat_config.feature_dim = 80;
            c.model_config.transducer.encoder = enc.as_ptr();
            c.model_config.transducer.decoder = dec.as_ptr();
            c.model_config.transducer.joiner = join.as_ptr();
            c.model_config.tokens = tokens.as_ptr();
            c.model_config.num_threads = 1;
            c.model_config.provider = c"cpu".as_ptr();
            c.max_active_paths = 4;
            c.num_trailing_blanks = 1;
            c.keywords_score = cfg::KWS_SCORE;
            c.keywords_threshold = cfg::KWS_THRESHOLD;
            c.keywords_buf = kw.as_ptr();
            c.keywords_buf_size = keywords.len() as i32;

            let spotter = unsafe { so::SherpaOnnxCreateKeywordSpotter(&c) };
            if spotter.is_null() {
                eprintln!("[!] SherpaOnnxCreateKeywordSpotter() failed");
                return None;
            }
            let stream = unsafe { so::SherpaOnnxCreateKeywordStream(spotter) };
            Some(KeywordSpotter { spotter, stream })
        }

        /// Feed microphone samples; returns the keyword when one was spoken.
        pub fn feed(&mut self, samples: &[f32]) -> Option<String> {
            if samples.is_empty() {
                return None;
            }
            unsafe {
                so::SherpaOnnxOnlineStreamAcceptWaveform(self.stream, cfg::SAMPLE_RATE, samples.as_ptr(), samples.len() as i32);
                while so::SherpaOnnxIsKeywordStreamReady(self.spotter, self.stream) == 1 {
                    so::SherpaOnnxDecodeKeywordStream(self.spotter, self.stream);
                    let r = so::SherpaOnnxGetKeywordResult(self.spotter, self.stream);
                    if r.is_null() {
                        continue;
                    }
                    let kw = if (*r).keyword.is_null() {
                        String::new()
                    } else {
                        CStr::from_ptr((*r).keyword).to_string_lossy().into_owned()
                    };
                    so::SherpaOnnxDestroyKeywordResult(r);
                    if !kw.is_empty() {
                        so::SherpaOnnxResetKeywordStream(self.spotter, self.stream);
                        return Some(kw);
                    }
                }
            }
            None
        }

        /// Forget buffered audio (after sleeping through our own speech).
        pub fn reset(&mut self) {
            unsafe {
                so::SherpaOnnxDestroyOnlineStream(self.stream);
                self.stream = so::SherpaOnnxCreateKeywordStream(self.spotter);
            }
        }
    }

    impl Drop for KeywordSpotter {
        fn drop(&mut self) {
            unsafe {
                so::SherpaOnnxDestroyOnlineStream(self.stream);
                so::SherpaOnnxDestroyKeywordSpotter(self.spotter);
            }
        }
    }
}

#[cfg(not(has_sherpa_onnx))]
mod imp {
    pub struct Vad;

    impl Vad {
        pub const WINDOW: usize = 512;
        pub fn new(_model: &str) -> Option<Vad> {
            println!("[*] sherpa-onnx not compiled in — using energy VAD");
            None
        }
        pub fn accept(&self, _window: &[f32]) -> bool {
            false
        }
        pub fn reset(&self) {}
    }

    pub struct KeywordSpotter;

    impl KeywordSpotter {
        pub fn new(_dir: &str, _keywords: &str) -> Option<KeywordSpotter> {
            println!("[*] sherpa-onnx not compiled in — wake word uses whisper");
            None
        }
        pub fn feed(&mut self, _samples: &[f32]) -> Option<String> {
            None
        }
        pub fn reset(&mut self) {}
    }
}

pub use imp::{KeywordSpotter, Vad};
