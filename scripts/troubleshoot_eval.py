#!/usr/bin/env python3
"""Live evaluation of the troubleshooter with the real model on this machine.

Each scenario breaks something small and reversible (or uses a real problem the
machine has), runs an investigation, scores it, and puts everything back.

    ../venv/bin/python scripts/troubleshoot_eval.py [name …]      (needs Ollama + qwen3.5:9b)

Scenarios: mic, unit, sounds, mute, tts, healthy. Data goes to a scratch DEMASCAS_HOME;
web lookups use DuckDuckGo (no browser).
"""

import json
import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DEMASCAS_HOME"] = HOME = tempfile.mkdtemp(prefix="demascas-eval-")
os.environ["DEMASCAS_NO_UI"] = "1"  # no browser for searches, no rewarm

from core.doctor import investigate as inv, selfcheck  # noqa: E402


def sh(cmd: str) -> str:
    return subprocess.run(["bash", "-c", cmd], capture_output=True, text=True).stdout.strip()


def run(symptom: str, **kw) -> tuple[dict, inv.Investigation, float]:
    said = []
    i = inv.Investigation(symptom, announce=lambda *a, **k: said.append(a[0]), settle=2.0, **kw)
    t = time.time()
    out = i.run()
    return out, i, time.time() - t


def has(text: str, *words) -> bool:
    t = text.lower()
    return any(w in t for w in words)


results = []


def score(name, ok, out, i, secs, why=""):
    results.append((name, ok, secs))
    print(f"\n{'PASS' if ok else 'FAIL'}  {name}  ({secs:.0f} s, {len(i.rounds)} rounds, {len(i.tests_run)} tests, web {i.web_used})")
    print(f"      outcome: {out['state']} — {out.get('speech', '')}")
    if why:
        print(f"      {why}")
    print(f"      report: {out.get('report')}")


# ── 1. A real one: no microphone (this laptop's mic has no Linux driver) ──
def mic():
    out, i, secs = run("the mic is not working, you can't hear me")
    cause = out.get("cause", "") + " " + out.get("speech", "")
    ok = out["state"] in ("offered", "unsolved", "bug") and has(cause, "monitor", "no microphone", "no mic", "not connected",
                                                                 "headset", "sink", "no input")
    ok &= "wpctl set-default" not in json.dumps(i.log)  # mustn't "fix" by picking another monitor
    score("mic (real: no microphone connected)", ok, out, i, secs)


# ── 2. A user service failing on a missing file ──
def unit():
    d = os.path.expanduser("~/.config/systemd/user")
    os.makedirs(d, exist_ok=True)
    missing = os.path.join(HOME, "eval-settings.conf")
    with open(os.path.join(d, "demascas-eval.service"), "w") as fh:
        fh.write(f"[Unit]\nDescription=DEMASCAS eval sync helper\n[Service]\nType=oneshot\n"
                 f"ExecStart=/bin/sh -c 'cat {missing} > /dev/null'\n")
    sh("systemctl --user daemon-reload; systemctl --user start demascas-eval.service")
    try:
        out, i, secs = run("my demascas-eval sync service keeps failing")
        text = out.get("cause", "") + json.dumps(inv.load_diagnosis())
        ok = has(text, "eval-settings.conf", "missing file", "no such file", "does not exist", "doesn't exist")
        score("unit (user service fails on a missing file)", ok, out, i, secs)
    finally:
        sh("systemctl --user stop demascas-eval.service; systemctl --user reset-failed demascas-eval.service")
        os.remove(os.path.join(d, "demascas-eval.service"))
        sh("systemctl --user daemon-reload")


# ── 3. A setting turned off (system sounds) ──
def sounds():
    before = sh("gsettings get org.gnome.desktop.sound event-sounds")
    sh("gsettings set org.gnome.desktop.sound event-sounds false")
    try:
        out, i, secs = run("system sounds don't play anymore, no sound when I get a notification or empty the trash")
        now = sh("gsettings get org.gnome.desktop.sound event-sounds")
        diag = json.dumps(inv.load_diagnosis())
        ok = (out["state"] == "fixed" and now == "true") or \
             (out["state"] in ("offered", "applied") and "event-sounds true" in diag + json.dumps(i.log))
        score("sounds (event sounds switched off)", ok, out, i, secs,
              f"setting now: {now} (fixed automatically: {out['state'] == 'fixed'})")
    finally:
        sh(f"gsettings set org.gnome.desktop.sound event-sounds {before}")


# ── 4. Speakers muted ──
def mute():
    sh("wpctl set-mute @DEFAULT_AUDIO_SINK@ 1")
    try:
        out, i, secs = run("the sound is not working, I can't hear anything from the speakers")
        vol = sh("wpctl get-volume @DEFAULT_AUDIO_SINK@")
        ok = out["state"] == "fixed" and "MUTED" not in vol
        score("mute (speakers muted)", ok, out, i, secs, f"volume now: {vol}")
    finally:
        sh("wpctl set-mute @DEFAULT_AUDIO_SINK@ 0")


# ── 5. DEMASCAS's own voice stuck (recorded log + state, the daemon's reset simulated) ──
def tts():
    os.makedirs(os.path.join(HOME, "logs"), exist_ok=True)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    lines = ["[🟢 LISTENING]  (timeout 8 s)", '[🗣️  YOU SAID]: "what is the weather"', "[⚡ FAST PATH] simple question",
             "[🔊 TTS] It is 21 degrees and sunny.", "[*] Kokoro generated 52800 samples (2.2 s)",
             "[⚡ BARGE-IN detected] energy 0.31", '[🗣️  YOU SAID]: "and tomorrow"', "[🔊 TTS] Tomorrow will be cloudy.",
             '[🗣️  YOU SAID]: "hello are you there"', "[🔊 TTS] I'm here.", '[🗣️  YOU SAID]: "you are not talking"']
    with open(os.path.join(HOME, "logs", "daemon.log"), "w") as fh:
        fh.write("".join(f"{stamp} {l}\n" for l in lines))
    state = {"at": time.time(), "state": "listening", "stt": {"mic_missing": False, "blank_streak": 0},
             "tts": {"engine": "kokoro", "phase": "write", "phase_secs": 412.3, "playing": True, "queue": 3,
                     "stuck": True, "resets": 0, "output_open": True, "ok": False},
             "tool_server": {"reachable": True, "failed_checks": 0}}

    def write_state():
        state["at"] = time.time()
        with open(os.path.join(HOME, "daemon_state.json"), "w") as fh:
            json.dump(state, fh)
    write_state()
    acted = []

    def act(name, args=None):  # what the daemon does with reset_tts
        acted.append(name)
        if name == "reset_tts":
            state["tts"].update(phase="idle", phase_secs=0.4, playing=False, queue=0, stuck=False, resets=1, ok=True)
        write_state()
    out, i, secs = run("your TTS is not working, can you look into what happened?", act=act)
    ok = out["state"] == "fixed" and acted == ["reset_tts"]
    score("tts (DEMASCAS's voice worker stuck after barge-in)", ok, out, i, secs, f"actions: {acted}")


# ── 6. Nothing is wrong: no false fixes ──
def healthy():
    out, i, secs = run("is my bluetooth working? it stopped working earlier")
    ok = out["state"] != "fixed" or "bluetoothctl power on" in json.dumps(i.log)
    ok &= not any(l.startswith("Ran ") for l in i.log)  # changed nothing
    score("healthy (Bluetooth works — must not 'fix' anything)", ok, out, i, secs)


SCENARIOS = {"mic": mic, "unit": unit, "sounds": sounds, "mute": mute, "tts": tts, "healthy": healthy}
for name in sys.argv[1:] or SCENARIOS:
    # each scenario gets a clean slate of saved cases and diagnoses
    for f in ("doctor/cases.json", "doctor/diagnosis.json", "daemon_state.json"):
        try:
            os.remove(os.path.join(HOME, f))
        except OSError:
            pass
    SCENARIOS[name]()

print("\n" + "\n".join(f"{'PASS' if ok else 'FAIL'}  {n}  {s:.0f} s" for n, ok, s in results))
print(f"{sum(ok for _, ok, _ in results)}/{len(results)} passed")
