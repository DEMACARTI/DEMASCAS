# DEMASCAS

> **Decision Engineering Machine Algorithm for System Control and Action Sequencing**

A local, voice-controlled assistant for a Linux desktop (Ubuntu / GNOME, Wayland). It hears you (whisper.cpp),
answers and acts (Ollama models + ~150 tools), speaks (Kokoro TTS), and looks after the computer itself — every
change it makes can be undone, and a bad one undoes itself. Nothing leaves the machine except web searches and
pages you ask about.

`CLAUDE.md` is the detailed engineering guide (every subsystem, its tests and the machine's gotchas). This file is
the overview.

## What it does

| Area | Say things like | Where |
|---|---|---|
| Desktop & apps | "open Spotify", "close this tab", "close duplicate tabs", "pause", "play lofi on YouTube" | `actuators/`, PATH 0.3–1.9 in the daemon |
| Answers from the web | "who won the match yesterday", "research solid-state batteries" — every sentence is checked against its source | `core/research.py` |
| Multi-step tasks | "find my latest invoice and email it to …" — a plan: draft → approve → run → verify → adapt | `daemon-rs/src/planner.rs` |
| Learning how | "look up how to change the wallpaper and do it" | `actuators/howto_agent.py` |
| System Doctor | "check my system", "scan for viruses", "fix the problems" | `core/doctor/` |
| Troubleshooter | "my wifi keeps dropping", "you stopped talking" — evidence, theories, proof, fix, verify | `core/doctor/investigate.py` |
| Devices | "what's connected", "is my phone working", "copy the photos from my phone", "send this to my other laptop" | `core/doctor/devices.py`, `everyday.py` |
| Specialists | "make a presentation about …", "write a script that …", "design a PCB for …", "think hard about …" | `core/specialists/`, `skills/` |
| Undo | "undo that", "undo the plan", "what did you change today" | `core/safety/` |
| Routines | "what did I do today", suggestions for what you usually open | `core/observer.py`, `core/routines.py` |
| Assignments | "do this assignment" (in the open Brave tab; asks before submitting) | `actuators/assignment_agent.py` |

## How it fits together

```
mic → Rust daemon (daemon-rs/) ─ wake word, VAD, whisper.cpp STT, Kokoro TTS, routing, planner
        │  HTTP 127.0.0.1:5001
        ▼
Python tool server (server/tool_server.py) ─ ~150 tools, one registry (core/registry.py)
        │
        ├─ Ollama 127.0.0.1:11434 ─ qwen3.5:9b (everyday: understanding, text, tools, vision, planning)
        │                           qwen3.6:35b-a3b (reasoning) · qwen3-coder:30b (code) — borrowed when needed
        ├─ core/research.py ─ the one place that searches (Google in your Brave + DuckDuckGo) and reads the web
        ├─ core/doctor/ ─ checks, live sentinel (udev/journal/network/BT/power), devices, kernel work, rescue kit
        ├─ core/specialists/ ─ the big-model slot (one at a time, memory-watched), skill packs, sandbox, checks
        └─ core/safety/ ─ change journal, undo recipes, vitals, revert timers, root wrapper, root helper (rootd)
```

**Routing.** Short, plain commands ("pause", "open youtube", "undo that") take fixed routes with no model. Everything
else is read first by the everyday model (`core/understand.py`), which picks the route, its arguments and your
limits ("fix the problems but don't free space"); the keyword rules are only its hints, and its fallback. Checked by
`scripts/route_eval.py` (real sentences from the logs) and `scripts/router_check.py`.

**Tools.** `core/registry.py` knows every tool's function, schema, router category and effect (read / change /
root / external). Any part of DEMASCAS can call a read tool; anything that changes something needs your approval.
Plans can call tools directly (`kind: "tool"` steps).

**Models.** The 9B stays loaded (6.7 of 8 GB VRAM); jobs that need it share it. The big models (35B, coder) borrow the
GPU one at a time and the 9B comes back after. They are mixtures of experts (~3B active per token), ~20 tokens/s here.

## Requirements

- Linux (developed on Ubuntu 26.04, GNOME/Wayland; Arch build script included), x86_64 or aarch64
- NVIDIA or CPU for Ollama; 16 GB+ RAM (22 GB here); ~60 GB disk for all models
- Brave with remote debugging for web automation and Google search (`scripts/enable_brave_debugging.sh`)
- A microphone (on the HP OMEN dev machine: a Bluetooth headset — the internal one has no Linux driver)

## Install and run

```bash
./scripts/build_linux.sh            # (Arch: build_linux_arch.sh) system packages, Rust daemon, speech models
ollama pull qwen3.5:9b               # everyday model; the others are pulled when first needed
source ../venv/bin/activate
./scripts/run.sh                     # Ollama + tool server + daemon; logs in ~/.demascas/logs/
```

Optional one-time steps (each asks for your password in a terminal):

```bash
sudo ./scripts/setup_timeshift.sh    # snapshots before big system changes
sudo ./scripts/install_rootd.sh      # lets DEMASCAS make small, validated, auto-reverting root fixes without a prompt
sudo ./scripts/install_security_tools.sh   # ClamAV, rkhunter, smartmontools for deep scans
```

After changing Rust code: `cd daemon-rs && cargo build --release`.

## Tests

Every subsystem has an offline suite (scratch data, fakes; nothing touches your desktop or `~/.demascas`):

```bash
cd daemon-rs && cargo test --release && cd ..
for t in router registry research troubleshoot doctor doctor2 safety specialist howto assignment observer routines; do
    ../venv/bin/python scripts/${t}_check.py
done
```

Live evaluations use the real models and machine (still with scratch data): `research_eval.py`,
`troubleshoot_eval.py`, `safety_eval.py`, `specialist_eval.py`, `specialist_bench.py`, `specialist_codebench.py`,
`specialist_speed.py`, `doctor2_eval.py`, `llm_bench.py`.

## Adding a tool

1. Write the function (in `actuators/`, `sensors/` or `core/`).
2. Add its schema to `core/toolbox.py` and its entry to `TOOL_MAP` in `server/tool_server.py`.
3. Put it in a category in `server/tool_router.py` (plus keywords), and add a phrase to `scripts/router_check.py`.
4. If it only reads, add it to `READ_EXACT` in `core/registry.py`; anything else is treated as changing things.
5. `scripts/registry_check.py` fails if a schema, function, category or alias is missing — run it.

## Privacy and safety

- Speech, models, memory and logs stay on the machine (`~/.demascas/`). Web searches go to Google (in your
  Brave) and DuckDuckGo; search queries about errors have names, paths, addresses and ids removed.
- Every change goes through the failsafe: an undo is recorded first, vitals are checked after, and a change that
  breaks something is reverted. Root changes run in a terminal you see, or through the validated root helper.
- Model-written code runs in a bubblewrap sandbox (no network, only its own folder writable).

## License

Private project — all rights reserved.
