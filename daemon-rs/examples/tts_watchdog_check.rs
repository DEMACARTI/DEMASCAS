//! Watchdog check: a worker stuck writing audio (a dead device) is replaced within
//! a few seconds, and speech works again without restarting DEMASCAS.
//!
//!   cargo run --release --example tts_watchdog_check   (speaks a few words aloud)

use std::thread::sleep;
use std::time::{Duration, Instant};

use demascas_daemon::tts::{debug_stall_next_write, Tts};

fn wait_until(limit: Duration, f: impl Fn() -> bool) -> bool {
    let t = Instant::now();
    while t.elapsed() < limit {
        if f() {
            return true;
        }
        sleep(Duration::from_millis(50));
    }
    false
}

fn main() {
    let tts = Tts::new();
    let mon = tts.monitor();
    debug_stall_next_write();
    tts.enqueue("This sentence gets stuck.");
    let stuck = wait_until(Duration::from_secs(15), || mon.health()["stuck"] == true);
    let t = Instant::now();
    let reset = wait_until(Duration::from_secs(10), || mon.resets() >= 1);
    println!("stuck seen={stuck}, reset={reset} after {:.1} s, health={}", t.elapsed().as_secs_f32(), mon.health());
    tts.enqueue("I was stuck, and now I can talk again.");
    let resumed = wait_until(Duration::from_secs(10), || tts.is_playing());
    let finished = wait_until(Duration::from_secs(20), || !tts.is_playing());
    let ok_after = mon.health()["ok"] == true;
    println!("resumed={resumed} finished={finished} ok_after={ok_after}");

    // the troubleshooter's reset_tts on a healthy voice must not break it
    mon.request_reset();
    let asked = wait_until(Duration::from_secs(5), || mon.resets() >= 2);
    tts.enqueue("A requested reset worked too.");
    let spoke = wait_until(Duration::from_secs(10), || tts.is_playing()) && wait_until(Duration::from_secs(20), || !tts.is_playing());
    println!("requested reset={asked} spoke_after={spoke}");

    let ok = stuck && reset && resumed && finished && ok_after && asked && spoke;
    println!("{}", if ok { "PASS" } else { "FAIL" });
    std::process::exit(if ok { 0 } else { 1 });
}
