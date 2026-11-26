//! Offline check of the speech front end — no microphone needed.
//!
//!   cargo run --release --example speech_check -- [--lang hi] a.wav b.wav …
//!
//! Each WAV (16 kHz mono 16-bit) is fed through what the daemon uses live:
//! the wake-word spotter, the Silero VAD end-of-speech collector and whisper.

use std::time::Instant;

use demascas_daemon::audio::Utterance;
use demascas_daemon::config as cfg;
use demascas_daemon::speech::{KeywordSpotter, Vad};
use demascas_daemon::whisper::WhisperEngine;

fn read_wav(path: &str) -> Vec<f32> {
    let bytes = std::fs::read(path).unwrap_or_else(|e| panic!("{path}: {e}"));
    let mut i = 12; // after "RIFF....WAVE"
    while i + 8 <= bytes.len() {
        let id = &bytes[i..i + 4];
        let len = u32::from_le_bytes(bytes[i + 4..i + 8].try_into().unwrap()) as usize;
        if id == b"fmt " {
            let channels = u16::from_le_bytes([bytes[i + 10], bytes[i + 11]]);
            let rate = u32::from_le_bytes(bytes[i + 12..i + 16].try_into().unwrap());
            let bits = u16::from_le_bytes([bytes[i + 22], bytes[i + 23]]);
            assert!(channels == 1 && rate == 16000 && bits == 16, "{path}: need 16 kHz mono s16");
        }
        if id == b"data" {
            let end = (i + 8 + len).min(bytes.len());
            return bytes[i + 8..end]
                .chunks_exact(2)
                .map(|b| i16::from_le_bytes([b[0], b[1]]) as f32 / 32768.0)
                .collect();
        }
        i += 8 + len + (len & 1);
    }
    panic!("{path}: no data chunk");
}

fn main() {
    let mut args: Vec<String> = std::env::args().skip(1).collect();
    let mut lang = None;
    if let Some(at) = args.iter().position(|a| a == "--lang") {
        lang = Some(args.remove(at + 1));
        args.remove(at);
    }

    let vad = Vad::new(cfg::VAD_MODEL);
    let mut spotter = KeywordSpotter::new(cfg::KWS_MODEL_DIR, cfg::KWS_KEYWORDS);
    let mut whisper = WhisperEngine::new();
    if let Some(l) = &lang {
        whisper.set_language(l);
    }
    assert!(whisper.init(cfg::WHISPER_MODEL), "whisper model missing");
    whisper.set_prompt(cfg::WHISPER_PROMPT);
    println!("VAD: {}   wake spotter: {}\n", vad.is_some(), spotter.is_some());

    let chunk = (cfg::SAMPLE_RATE / 10) as usize; // 100 ms, like the live loops
    for path in &args {
        let pcm = read_wav(path);
        let secs = |n: usize| n as f32 / cfg::SAMPLE_RATE as f32;

        let mut wakes = Vec::new();
        if let Some(s) = spotter.as_mut() {
            s.reset();
            for (k, c) in pcm.chunks(chunk).enumerate() {
                if let Some(kw) = s.feed(c) {
                    wakes.push(format!("{kw}@{:.1}s", secs((k + 1) * chunk)));
                }
            }
        }

        let mut utt = Utterance::new(vad.as_ref(), cfg::SILENCE_DURATION);
        let mut ended_at = None;
        for (k, c) in pcm.chunks(chunk).enumerate() {
            if utt.feed(c) {
                ended_at = Some(secs((k + 1) * chunk));
                break;
            }
        }
        let speech = utt.finish();

        let t0 = Instant::now();
        let text = whisper.transcribe(&speech);
        let stt_ms = t0.elapsed().as_millis();

        let name = path.rsplit('/').next().unwrap_or(path);
        println!("{name}  ({:.1} s audio)", secs(pcm.len()));
        println!("  wake:  {}", if wakes.is_empty() { "-".into() } else { wakes.join(", ") });
        println!(
            "  end:   {}  (kept {:.1} s)",
            ended_at.map_or("not detected".into(), |t| format!("{t:.1} s")),
            secs(speech.len())
        );
        println!("  text:  \"{text}\"  ({stt_ms} ms)\n");
    }
}
