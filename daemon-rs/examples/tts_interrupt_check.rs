//! Barge-in regression check: after an interrupt, TTS must keep speaking.
//!
//!   cargo run --release --example tts_interrupt_check   (speaks a few words aloud)

use std::thread::sleep;
use std::time::{Duration, Instant};

use demascas_daemon::tts::Tts;

fn wait_until(limit: Duration, f: impl Fn() -> bool) -> bool {
    let t = Instant::now();
    while t.elapsed() < limit {
        if f() {
            return true;
        }
        sleep(Duration::from_millis(20));
    }
    false
}

fn main() {
    let tts = Tts::new();
    let mut ok = true;
    for round in 1..=3 {
        tts.enqueue("This is a long sentence that will be cut off part of the way through by a pretend barge in.");
        tts.enqueue("And this second sentence must never be heard.");
        let started = wait_until(Duration::from_secs(10), || tts.is_playing());
        sleep(Duration::from_millis(800));
        let t = Instant::now();
        tts.interrupt();
        sleep(Duration::from_millis(300));
        tts.enqueue(&format!("Round {round}: I can still talk."));
        let resumed = wait_until(Duration::from_secs(10), || tts.is_playing());
        let finished = wait_until(Duration::from_secs(15), || !tts.is_playing());
        println!("round {round}: started={started} resumed_after_interrupt={resumed} finished={finished} ({:.1} s)",
                 t.elapsed().as_secs_f32());
        ok &= started && resumed && finished;
    }
    println!("{}", if ok { "PASS" } else { "FAIL" });
    std::process::exit(if ok { 0 } else { 1 });
}
