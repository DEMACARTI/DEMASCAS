# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Status & Handoff (last updated 2026-11-25)

Read this first in a new session — it replaces the conversation history.

**Dev machine:** Ubuntu 26.04, GNOME/Wayland, HP OMEN.
- Hardware: Ryzen 9, RTX 5060 8 GB, 22 GB RAM, 440 GB ext4 on LVM (~105 GB free).
- LLM: Ollama — `qwen3.5:9b` (everyday AND troubleshooter/planner/advisor — the 4B was removed 2026-11-25), `qwen3.6:35b-a3b` (`reason` role),
  `qwen3-coder:30b` (`code` role). Linux only (macOS code removed 2026-11-24).
- Run with `source ../venv/bin/activate && ./scripts/run.sh`.
- Rebuild the daemon after Rust changes: `cd daemon-rs && cargo build --release`. `cargo test` does NOT rebuild the binary.

**Git:** nothing from the work below is committed. ~85 changed or untracked files sit on `main` on top of `021a998`. Commit only when the user asks; if asked, branch first.

### Done (all tests green on 2026-11-24)

| Area | What | Tests |
|---|---|---|
| Speech | whisper.cpp v1.9.5 `small-q5_1`, Silero VAD, sherpa keyword spotter, Kokoro v1.0 multi-lang; TTS interrupt via epoch (no `Pa_AbortStream`); **TTS watchdog** replaces a stuck worker (`tts.rs`) | `cargo run --release --example tts_interrupt_check` / `tts_watchdog_check` (speak aloud) |
| LLM | one model, same `num_ctx` 12288 everywhere (no reloads), routing guards | `scripts/llm_bench.py`, `scripts/router_check.py` (56/56) |
| Learning | observer → `activity.db`, routines (habits / workflows / processes / taught), suggestions | `scripts/observer_check.py`, `scripts/routines_check.py` |
| System Doctor | quick and deep checks, fix plans (`Source::Doctor`) | `scripts/doctor_check.py` |
| Media / tabs | MPRIS pause/play/next, "play <song>" on YouTube, tab questions and duplicate closing | `cargo test` (text.rs) |
| Troubleshooter | evidence (probes, recent changes, **hardware map + driver gaps, official driver source**, memory leads) → grounded theories → deep web research → fix (down to a **patched driver via DKMS**, exact undo) → verify → remember (by hardware fingerprint too); self-diagnosis via logs and `daemon_state.json` | `scripts/troubleshoot_check.py` (offline, incl. 13 driver-gap checks); `scripts/troubleshoot_eval.py`, `scripts/mic_eval.py` (live) |
| Failsafes | journal + undo recipes + vitals + revert timer + root wrapper + Timeshift + undo by voice | `scripts/safety_check.py` (offline); `scripts/safety_eval.py` (live, 5/5) |
| Specialists | big-model slot (35B MoE, fit/watchdog/preempt/busy gate), 11 skill packs, sandbox, checks, disk budget, PATH 0.55; thinking budget, `think_plan`, edit repairs, roles, start-small escalation | `scripts/specialist_check.py` (offline, 68/68); `scripts/specialist_eval.py` (live); `scripts/specialist_bench.py`; `scripts/specialist_codebench.py` (10 coding problems, hidden tests, `--selftest`); `scripts/specialist_speed.py` |
| Doctor 2.0 | root helper (rootd), policy table, sentinel (live streams + events.db), devices, fix ladder (escalate / written fixes / dead end + retry), kernel (one-boot param test, DKMS, kernel build plan), preparedness (profile, rescue kit, drills, start-up playbooks) | `scripts/doctor2_check.py` (offline, 116/116 — incl. a real sandboxed module build); `scripts/doctor2_eval.py` (live, device steps wait for you) |
| Research | one service for every web search/read: parallel engines (Google in Brave + DDG + StackExchange, GitHub, lore, bugzilla APIs), **site readers** (every answer/comment/patch), **passages**, fact-checked answers, **multi-hop `research_deep`** with a ledger ranked by applicability to this machine | `scripts/research_check.py` (12/12); `scripts/deep_research_check.py` (17/17); `scripts/research_eval.py` (live: 11/12, median 7.6 s — before the 2026-11-25 changes) |
| Screen tasks | "read the screen, understand it, then do X" in any app: whole text (DOM / AT-SPI, scrolled visual pass), the task's tab found among the others, goal kept across turns (`current_task.json`), code/text at the caret or into the page's editor, verified, never typed into a terminal | `scripts/screen_task_check.py` (23, offline); live read+understand checked on this desktop (2.8 s read, right tab) |
| Registry | every tool's function/schema/category/effect; internal read-only calls; planner `tool` steps; drift + unreachable checks | `scripts/registry_check.py` (9/9) |
| Daemon | 46 unit tests (incl. `routing_table`: 37 phrases → their fixed route, planner tool steps, the fast-path overreach guard, assignment phrases from a real session) | `cd daemon-rs && cargo test --release` |

**Last live troubleshooter results:**
- Passing:
  - mute: fixed and verified;
  - TTS stuck: fixed and verified;
  - healthy Bluetooth: says it looks fine and changes nothing;
  - user service with a missing file: right cause.
- Needs a re-run after the latest fixes (placeholder commands refused, a failed fix now refutes its theory, "no microphone" → manual step):
  - `mic` (real: no microphone connected);
  - `unit`;
  - `sounds`: its earlier pass was FALSE — conda's `gsettings` wrote to a keyfile, see Gotchas.

### Not done / untested — pick up here
0. **Built-in mic — DEMASCAS fixes it itself (2026-11-25).** Per the user, no hand-made fixes go into DEMASCAS:
   `scripts/fix_omen_mic.sh` / `scripts/omen_mic/` are only the answer key for `scripts/mic_eval.py`. Live run 3 (stock
   driver, scratch home, fixes recorded not run): **offered in 1168 s** — cause found (hardware map gap + the Yellow Carp
   source's revision check), 2 deep research runs (40 leads), escalated 9B → 35B, then qwen3-coder wrote the patch:
   accept rev 0x62 + HP 8E35 DMI entry + the official "_WOV returns 0 → DMI table" commit carried over (+ an official
   de-dup commit), compiled in the sandbox, ONE DKMS install command with an exact undo. Runs 1–2 failed and taught:
   the proof rule now accepts local + [source]; JSON-escaped quotes; the fix stage falls back to the change code reads
   off the source; `goal_unmet` sends half-done patches back; extra steps next to a driver fix are dropped.
   **2026-11-25: the user installed the answer key (`fix_omen_mic.sh`) by hand** — the mic works. Driver installs (DEMASCAS's
   `driver_install_command` and the script) now also build for every other installed kernel. **Not done:** DEMASCAS installing its own patch (needs the user's sudo and `fix_omen_mic.sh --remove` first; then `arecord -l` must show the acp6x card, the case is
   remembered by fingerprint and a second run should recall it); `scripts/research_eval.py` not re-run after the
   research changes; GitHub's anonymous API limit (60/h) was hit during evals — a `"github_token"` in config.json helps;
   ~20 min per hardware investigation (2 deep research runs ≈ 10 min of it).
1. **Timeshift isn't configured.** The user runs `sudo ./scripts/setup_timeshift.sh` once (first snapshot ~20–40 GB). Until then big root changes need "do it anyway".
2. **The root failsafe path** was only tested in a scratch dir (`DEMASCAS_SAFETY_ROOT`). Real check: `sudo touch /etc/demascas-test` through DEMASCAS → "undo that".
3. `scripts/safety_eval.py --disruptive` (Wi-Fi off → auto-revert, ~5 s offline) — not run yet; ask the user first.
4. Re-run `scripts/troubleshoot_eval.py mic unit sounds`.
5. **Deep doctor scan / ClamAV untested.** The user runs `sudo ./scripts/install_security_tools.sh`.
6. **Specialists — live eval 2026-11-23 (`specialist_eval.py`, 35B):** math 3/3 correct (84–206 s, high
   confidence), reason 1/1 (322 s), code done in 1 round (105 s, tests re-run by hand: pass), poster done in
   2 rounds (243 s; round 2's self-review "polish" was no better than round 1 — consider skipping soft-only
   polish rounds or judging round 1 vs 2), document done (752/700 words, ~6 min of work — the 19 min
   reported included a laptop suspend), **slides: draft after 5 rounds / 44 min** (rounds ~8.5 min: a
   20 KB python-pptx script rewritten each round; crashes from guessed API names, one taught by my own
   cheat sheet — `p.runs[0]` on an empty paragraph, now fixed to `add_run()`; text cut off at slide bottoms
   remained). Next for slides: a small helper module (title/bullets/card/chart/connector helpers) so the
   model writes ~3 KB instead of 20 KB — faster and fewer API mistakes. Daemon text-mode E2E passed
   (skills, disk usage, start, status, busy gate, stop). The 4B reloads afterwards. Not installed/untested:
   diagram, data, pcb, verilog, cad3d (install on first use). Not run: the troubleshooter preempting a
   live specialist; the evals above ran on qwen3.5:35b-a3b — re-run them on qwen3.6 (slides should be faster).
   **Big-model bench 2026-11-23** (`specialist_bench.py --set hard --n 15`, thinking, 12k-token cap; cut-offs
   re-run at 24k): qwen3.5:35b-a3b 14/15 (15/15 with room), ~13 tok/s, ~2 h 05 total; **qwen3.6:35b-a3b**
   11/15 (15/15 with room), ~20 tok/s, ~2 h 08 total, loads in 26 s; gemma4:26b 10/15, failed a 24k retry
   (re-run stopped early). No model gave a wrong answer — every miss was running out of thinking room;
   very long thinking slows generation (one 18.7k-token solve ran at ~10 tok/s). Picked qwen3.6 for the
   faster generation (design skills write long scripts); qwen3.5:35b, gemma4, qwen2-vl-7b (+ its GGUFs in
   `models/`) and qwen3:4b-instruct were removed (~52 GB).
7. **Doctor 2.0 (2026-11-23) — needs you:**
   - `sudo ./scripts/install_rootd.sh` (the root helper) and Timeshift (item 1). Until both, `auto_root`
     fixes fall back to asking (policy.root_ready) — readiness says so.
   - Live: `doctor2_eval.py usb phone bluetooth` (plug in when asked), then `rootd udev` after installing rootd.
     Only `journal` has been run live (noticed in 0.3 s). The sentinel was tested standalone, not yet inside a
     real tool-server run.
   - Reboots (schedule with the user): a one-boot test of a harmless param (`demascas.test=1`) via
     `kernel.kernel_param_test` → `doctor_fix kernel_test`; a deliberately bad entry falls back; DKMS hello
     module install + load (MOK key is already enrolled).
   - The rescue kit has never been built (`prepare_rescue_kit`, ~0.2–2 GB of downloads).
   - Not done: daemon voice phrases (text.rs) for the new tools — they go through the tool loop/router;
     `busctl` systemd signals (unit failures arrive through the journal instead).
   - Seen on this machine: rtw89/mac80211 kernel WARNING (taint W) — the sentinel/taint check flag it.
     `/etc/modprobe.d/demascas-btusb.conf` (btusb autosuspend off) exists from an earlier fix.
8. **Coding speed — done 2026-11-24** (`specialist_codebench.py`, 10 problems, hidden tests): qwen3.6 full
   thinking 8/10 at 9.5 min avg; write-first + repair: qwen3.6 8/10 at 2.4 min, **qwen3-coder 7/10 at 35 s**, 9B
   9/10 at 8.4 min. → `code` role = qwen3-coder, escalating to qwen3.6 (`escalate_role: reason`) after 2 failing
   rounds; the code pack writes first (`think_plan [false,false,3000]`, `repair: edit`). **All of these timings
   (and the 2026-11-23 math bench) were measured while the GPU was stuck at 25 W** (see Gotchas) — relative
   comparisons hold, absolute times are pessimistic. Not done: the Ollama flash-attention / q8 KV command; re-run
   `specialist_speed.py` now that the GPU is at 80 W.
9. **Research / registry / cleanup (2026-11-24):** before, 7 separate search/research code paths (snippets only,
   no checking); now `core/research.py`. Live (balanced mode, GPU un-capped): 11/12 correct, 8/12 confirmed by two
   sources, median 7.6 s. Grounding checks *facts* (numbers, names, technical tokens must be in the cited source),
   because the 4B paraphrases instead of quoting. Router grew 32 → 56 cases (fixed: weather/news/email tools were
   unreachable; duplicate "undo"/"disk space" keywords). Removed: macOS (4 files, every darwin branch, MLX), 22
   dead functions, 36 unused imports, the `watchdog` dependency. Not done: `orchestration_check.py` as a Python
   suite (the routing order is covered by `routing_table` in cargo + router_check); a text-mode end-to-end of a
   plan with a `tool` step through the real daemon.
10. **Ideas, not started:**
   - the LLM explaining unfamiliar doctor error groups;
   - the troubleshooter sending a bug report to Claude automatically (today it writes `~/.demascas/doctor/bugs/*.md`).

### Cleanup and troubleshooter fixes (2026-11-25, late)
- **Startup banner** shows the real models (from `DEMASCAS_LLM_MODEL` / `config.rs`): the 9B, whisper.cpp
  `ggml-small-q5_1`, Kokoro v1.0 — it said "Qwen2.5-3B • cross-platform" long after both stopped being true.
- **Dead code removed** (found by building the daemon as a bin-only crate with every `allow(dead_code)` stripped, and
  `vulture` for Python; each hit checked against src, examples and tests): 18 Rust items (6 unused `config.rs`
  constants, `OS_BROWSER`, `planner_prompt`/`planner_structured_prompt`, `is_heavy_query`, `extract_first_file_path`,
  `find_byte`, `fetch_screen_context`, `last_path`, `LlmAction.raw`, TTS `speak`/`speak_async`/`greet`/`goodbye`/
  `backend`), the blanket `allow(dead_code)`/`unused_*` attributes and two dead assignments; Python:
  `hwmap.audio_map_text`/`mic_hardware_present`, `kernel.dkms_undo`, the troubleshooter's legacy web path
  (`search=` parameter, `_web_legacy`, `WEB_PROMPT`, module `web_search` — only tests reached it; they now fake
  `research`), unused `install_ok`/`job_id` parameters, the qwen2-vl Modelfile branch in `run.sh`, stale
  macOS/AppleScript/MLX docstrings, and `docs/CLAUDE_CONTEXT.md` + `docs/COPILOT_CONTEXT.md` (the macOS/C++-era
  design — CLAUDE.md is the reference). Kept on purpose: the OpenAI-compatible LLM path (LM Studio etc.), the qwen2-vl
  grounding switch in `vision.py` (config-dependent), the macOS-style shortcut names (translated to GNOME keys).
- **Troubleshooter:** the hardware map now says whether the kernel loaded each device's firmware
  (`hwmap.firmware_loaded`) — it had called the Wi-Fi firmware "missing" after looking only in /lib/firmware/realtek/
  while `rtw89/rtw8852bt_fw.bin` was loaded. A bug outside DEMASCAS (a kernel driver) is reported as that, with an
  upstream bug-report draft (`_own_code`); "my own code" only for DEMASCAS itself. The sentinel investigates the same
  message at most once a week, remembered across restarts (`doctor/triaged.json`) — the rtw89 `ieee80211_rx_list`
  WARNING (32× a boot here, harmless while Wi-Fi works) had been re-investigated with the 35B each time. A misheard
  or off-topic reply to a yes/no question re-asks it (answering it first if it was a question) instead of dropping it.

### Doing it itself instead of guessing (2026-11-25, evening)
The user: "I don't want it hardcoded — it should learn by itself and answer with its own capability and tools."
So these are general mechanisms, not per-task rules:
- **Understand unless a rule KNOWS it:** a short sentence only skips `understand` when a keyword rule matches it
  (`known` in main.rs: media, undo, plan, tabs, shortcuts, URLs, app open/close, macros, doctor, troubleshoot,
  specialist, assignment, how-to). "yes" to an offer, "look for unread messages there", "alright" used to fall to the
  no-tools fast path. The `tool` route hands the loop the understood request ("calculate days remaining until
  January 1, 2027 (the user's words: …)"). Understander rules: the most specific route wins; chat only from general
  knowledge; calculations / this computer / doing something → tool; "yes" to an offer = do the offer; a long
  cut-off sentence is never `ignore` (code: ≥ 8 words → "could you say the rest?"). `route_eval.py`: 73/75 (75 cases).
- **`calculate`** (`core/calculate.py`): exact maths and dates (AST-checked expression, separate process with CPU and
  memory limits) — the 9B said 2.5 months, then 2 months, then 67 days for 37 days.
- **Always offered:** `run_command`, `calculate`, `learn_how_to` on top of the router's matched tools
  (`tool_router.ALWAYS`) — Bluetooth/Wi-Fi had no tool, so the model improvised with whats_connected/nearby_computers.
- **Learning from a failed command** (`shell._learn`): an argument/usage error gets the matching part of the
  program's man page in the result (`manual_excerpt`; `man` only reads docs, never runs the program); a different
  command for the same program that then works is saved as a knowledge correction ("`X` failed → `Y` worked",
  passwords redacted) and comes back in `/context` next time. Read-only now also: nmcli without connect/up/down/…/
  `--show-secrets`, `bluetoothctl [--timeout N] scan on|devices|info`.
- **Tool loop:** failures after the user's yes count (`resume_with_tool_result`), an exact repeat of a failed call
  (command or tool+args) is never run or asked again (`failed_calls`), 3 failures → the planner (which looks it up);
  prompt rule 14: read the error and manual, ask the user for what only they know, never pass an empty value.
- **Smaller fixes:** busy speech names the job, not "141 tokens" (`lease.tokens` separate from `progress`); whisper's
  noise labels ("(speaking in foreign language)") aren't an answer to a question or plan (`text::is_noise_label`;
  `is_hallucination` would also eat "no"); send/delete words count only as actions ("unread message indicators" isn't
  "sends something"); a screen-task question isn't a writing job (`validate`'s `_MAKE`); **a cancelled planner lease
  is never lent to the next job** (`task_brain._drop_if_cancelled` — "stop thinking" left the kept lease cancelled and
  the next screen task died with "Something went wrong"); a new request said instead of an answer runs as already
  understood (`carry_next`); harmless steps the user asked for in so many words run without "Shall I go ahead?"
  (`screen_task.asked_for` → `approved_by_request`).
- Live text-mode run: 2027 → `calculate` → "37 days"; Bluetooth devices and Wi-Fi names listed without asking.
  Not yet live: the Wi-Fi connect flow with a password; the man-page lesson loop with the real 9B.

### LeetCode log fixes (2026-11-25, night)
- **"Still planning …" for 7 minutes after the plan finished** (every request blocked, "stop thinking" too): the
  planner's idle timer fired while a plan step was thinking with its lease, saw it in use and never re-armed
  (`task_brain._arm_release` re-arms; a call in progress counts as in use); the escalation that came back with the 9B
  itself was counted as a big model (`slot.acquire`: the everyday model is always shared); "stop thinking" releases
  the planner's lease at once. `companion_check` reproduces the timing (fails on the old code).
- **Finding an open tab by what the user calls it** (`locate.clean_name`): a URL or domain → its host name; "the X
  tab/website/app" → X; a misheard name matches by sound (`sound_key`: "lead code" = LeetCode, "whatsup" =
  WhatsApp; notion ≠ motion) — only when nothing matches exactly. Measured on 8 mishearings / 15 look-alikes: 8/8,
  1 homophone (claude/cloud). `open` that finds nothing by that name → a screen task (it's something on the screen).
- **`browser_get_dom_summary(question=…)`**: up to 400 elements, the ones about the question first (words; a number
  as a token or a list number "2. ") — the first 50 in page order were LeetCode's menus and tags, never the problem rows.
- "remember that …" with nothing saved → one nudge to call `save_memory` (`asks_to_remember`); the wake word on repeat
  isn't a cut-off sentence (distinct words); auto-run steps are kept per task (`_waiting_steps`) and forced only while
  fresh (< 45 s), else "Shall I still do that?". `route_eval.py`: 79/81.

### Speed (2026-11-25/26) — measured from Ollama's journal, not guessed
- **The 9B was reloaded ~25 times in 20 minutes**: screen tasks borrowed it at `num_ctx` 32768 (and with
  `num_thread`), the daemon used 12288 — every switch = 2–3 s load + the prompt cache lost; understand took 6–7 s after
  a screen task instead of ~1 s. 32k also left 4 of 33 layers on the CPU. Now ONE window, `NUM_CTX` = `LLM_CTX` =
  14336 (shared leases use it; the slot sends the daemon's exact options for the everyday model; `slot.fit_prompt`
  trims an oversize prompt in the middle — Ollama silently drops its START). Measured: 0 reloads; understand 0.6–1.2 s
  right after a 10k-token screen call; that call 11.6 s → 4.5 s.
- **Screen questions: one model call, not two** — the understanding JSON carries `answer` for explanations (checked by
  `grounded`; a failed check costs the second call), and unused fields are left out. `grounded` no longer flags a
  sentence's first word, an abbreviation on the page ("Med." = medium) or a hyphenated name ("LeetCode-related"); the
  hedge is spoken as "I couldn't find X on the screen, so check that part".
- **Busy gate:** Ollama runs one request at a time, so a quick question waits for a background call (~8 s) or gets
  "Still reading your screen…". Measured on a temporary second Ollama: `OLLAMA_FLASH_ATTENTION=1`,
  `OLLAMA_KV_CACHE_TYPE=q8_0`, `OLLAMA_NUM_PARALLEL=2` at 2 × 14k → 33/33 layers, 45 tok/s (same as now), a quick call
  during a long one 0.9 s instead of 8.4 s, routing 79/81 (unchanged). Needs the user's sudo (a systemd drop-in,
  `/etc/systemd/system/ollama.service.d/demascas-speed.conf`); once it's there `llm.parallel_slots()` (reads `systemctl
  show ollama`) lets the daemon talk while a job on the everyday model generates. **Not applied yet.**
- `llm.is_ollama` asks the server (`/api/version`) instead of trusting port 11434.
- **2026-11-26: "why is it loading and unloading the 9B again and again?"** — it wasn't: Ollama's journal had ONE load
  that session. The slot's log lines read like loads; now `[🧠 MODEL] screen_task is using qwen3.5:9b (already loaded)`
  / `… is done with it`, and only a real switch says `loading <model> for <job>` / `unloaded <model> — back to …`.
  `companion_check` fails if the daemon, the tool server and borrowed calls ever send different load options again.
- **Busy gate with one Ollama slot:** a background job on the everyday model (screen task, research, investigation,
  advisor) is busy for its whole run — a request let in between its calls queued behind the next one (understand
  timed out after 20 s, the fallback made up an answer). The user's own plan isn't. Two slots → nothing blocks.
  Status questions while a task runs ("tell me about the progress", "are you working on the problem I asked for?")
  are reflexes answered from the task's state (`task_status` in main.rs).

### Skills + tools as one system (2026-11-26) — `core/skills.py`, `core/tool_index.py`
- **Open Agent Skills format** (agentskills.io): `skills/<name>/SKILL.md` (YAML `name`, `description`, `allowed-tools`,
  `triggers`, `license`) + body. Every specialist pack has one (it points at `ask_specialist` with that pack); new
  know-how skills: `web-lists`, `wifi-bluetooth`, `coding-sites`, `computer-facts`. User/added skills live in
  `DEMASCAS_HOME/skills/` (same name replaces a built-in).
- **Retrieval**: description embedding (local ONNX) + triggers word for word + requests a skill helped with
  (`remember_use` from `/learn` success — `note_outcome`). A second skill only if nearly as close. Trigger words are
  NOT embedded alone ("systemverilog" ≈ "check my system").
- **Everywhere**: `/context` puts `[SKILL: name] …` first (the tool loop's system prompt — learned context is no
  longer also in the user message); `task_brain._context` (planner) and `screen_task.understand` get the same block;
  the router adds the skill's `allowed-tools` (only real registry tools — a skill can't invent one).
- **Tool retrieval by meaning + use** (`core/tool_index.py`): every tool's description (+ parameter descriptions)
  embedded once (23 s first time, then `tool_vectors.json`; warmed at tool-server start), + requests it handled
  (`tool_uses.json`, from `/learn` success). The router adds ≤ 2 tools ≥ 0.5 that the keywords missed
  ("what windows are open" → list_open_windows). Right tool offered 21/22 → 22/22 on llm_bench; router_check 64/64.
  `strategies._embed` is cached (the same request was embedded 3× per turn, ~140 ms each).
- **Tools shown properly**: `name(param*: type, …) — description` + a line of parameter notes/enums
  (`format_tools_as_text`); the tool loop gets one final answer turn after its 5th call (`prompts::out_of_calls` —
  the answer came on call 5 and the loop handed a finished question to the planner, 16 calls).
- **New tools**: `browser_snapshot(question)` (Playwright ARIA snapshot, numbered [n], matching parts first —
  `rank_elements` weights a list number "3. " far above a stray 3) + `browser_click_ref(n)` (says where the page went);
  `read_document(path, question)` via Microsoft MarkItDown (MIT; PDF/DOCX/PPTX/XLSX/HTML with tables;
  `summarize_latest_pdf` reads every page now, not 3).
- **MCP add-ons, safe**: effect from MCP annotations (`mcp_effect`: only `readOnlyHint` runs without a yes,
  open-world = external); `/tool` asks first (`mcp_call_confirmed`) and feeds the failure watch/learning; retrieval
  indexes them like native tools. Curated `mcp/catalog.py` (git, fetch, time, sqlite — official, MIT, Python):
  `list_addons` / `add_addon` (says what it touches, asks; pip via the failsafe; ≤ 3 on) / `remove_addon`.
  `mcp/config.py` honours `DEMASCAS_HOME`. Dead `mcp/bridge.py` removed. Nothing enabled by default.
- **Finding skills** (`find_skill(topic)`): the trusted collections (anthropics/skills, openai/skills,
  huggingface/skills, vercel-labs/agent-skills — scanned once a week, `skill_catalog.json`) + GitHub repo search
  (≥ 20 stars unless a trusted owner) → embedding shortlist → the 9B judges fit → proposed with repo + license →
  `install_found_skill` after a yes copies ONLY the SKILL.md (+ `SOURCE.txt`), never scripts. Each skill's OWN LICENSE
  file counts (a permissive SPDX list); added skills are marked "guidance only" in the prompt. Live: Excel → xlsx,
  PDF reports → pdf, web layout → frontend-design (all anthropics/skills, Apache-2.0 — their document skills are
  Apache-2.0 now); git commit messages / cooking → none. `forget_skill`.
- **Read-only check is quote-aware** (`shell._read_only`): `grep -i 'a\|b'` isn't a pipe (a harmless lookup asked
  for a yes); `$(…)`/backticks still disqualify.
- Measured: llm_bench right tool 21 → 24/26 (answers 25/26), route_eval 79/81 (median 1.10 s);
  `scripts/skills_check.py` 28/28; all suites green.

### Gotchas on this machine (cost hours before)
- **Conda's `gsettings`:** `~/anaconda3/bin` (and ROS paths) come before `/usr/bin`. Anaconda's `gsettings` has no dconf backend and silently writes `~/.config/glib-2.0/settings/keyfile`. DEMASCAS uses `core/utils.py::system_env()` for every system command. When checking desktop state yourself use `/usr/bin/gsettings`. Claude Code's Bash is sandboxed: real desktop and systemd state needs `dangerouslyDisableSandbox`.
- **Internal mic: the user ran `sudo ./scripts/fix_omen_mic.sh` on 2026-11-25** (AMD ACP rev 0x62 gets the mic-less desktop driver snd_rpl_pci_acp6x; the script installs the official 7.0 Yellow Carp driver + 3 small changes via DKMS, `--remove` undoes it) → card `acp6x` DMIC. It was NOT built for kernel 7.0.0-44 (installed 3 min before; `dkms install` only builds for the running kernel — compiles fine for -44): `sudo dkms install demascas-acp6x-omen/1.0 -k 7.0.0-44-generic` before booting -44. `mic_eval.py` no longer starts from the stock state (it would need `--remove` first). Without it: With nothing connected, PipeWire's default source is the speaker monitor. Use the Bluetooth headset in its hands-free profile. The Realtek BT chip can hang ("tx timeout" loop) → `sudo ./scripts/fix_bluetooth.sh`.
- **PortAudio's default output is raw HDMI** (rejects 24 kHz). TTS picks the `pipewire` device, and the daemon sets `ALSA_PLUGIN_DIR` itself.
- **systemd user timers** need `AccuracySec=1s`, or they fire up to a minute late.
- **One everyday model, the 9B, uses 6.7 of 8 GB VRAM** (whisper and Kokoro run on the CPU). Jobs that borrow the `mid` tier get a *shared* lease on it: nothing unloads or re-warms, and the daemon's busy gate only speaks while a job's call is generating (`lease.calling`) or a big model (35B/coder) holds the GPU. Two parallel 12k contexts don't fit (24k spills 14% to CPU), so Ollama answers one request at a time. Big jobs still go through `core/specialists/slot.py` (one at a time per process — a test tool server has its own slot).
- **The 35B MoE "needs" 22 GB but runs with 16 GB free:** Ollama memory-maps most of it (page cache, `RES≈SHR≈16.6 GB`) — `MemAvailable` is the right measure, not the file size.
- **The GPU's power limit can get stuck at 25 W (of 80 W) after suspend/resume.** Everything on the GPU then runs
  ~6x slower (the 4B: 12 vs 76 tokens/s) with "SW Power Cap: Active" in `nvidia-smi -q -d PERFORMANCE`. Toggling
  the power profile (`powerprofilesctl set performance` then back) resets it. The 10-minute watch now does this
  itself (`deep.reset_gpu_power_cap`) and says so. Check this first whenever models feel slow.
- **Test isolation:** always `DEMASCAS_HOME=<scratch>`, `DEMASCAS_NO_UI=1` for test tool servers (port 5099), `DEMASCAS_SAFETY_ROOT=<scratch>`, `DEMASCAS_SAFETY_NO_TIMER=1` for offline safety tests. Never pollute `~/.demascas`. Kill test servers by checking `/proc/<pid>/environ` for `DEMASCAS_TOOL_PORT=5099` — never a blanket `pkill tool_server`.
- **Other Claude sessions** have edited this repo at the same time: re-read files before editing.

### User preferences
- Confirm before anything destructive or outward-facing.
- sudo needs the user's password: open a terminal, or suggest `! sudo …`.
- Restore anything a test changes (e.g. the speaker volume, normally 0.94).
- Report honestly, including false passes.

## Quick Start (Linux — Ubuntu is the dev machine; Arch: `build_linux_arch.sh`)

```bash
./scripts/build_linux.sh            # system packages, Rust daemon, speech models
source ../venv/bin/activate
./scripts/run.sh                     # Ollama + tool server + daemon
```

## Architecture Overview

DEMASCAS is a **polyglot Rust/Python** voice-controlled agent for a Linux (GNOME/Wayland) desktop. Runs locally.

### Three Processes

| Process | Port | Role |
|---------|------|------|
| **Ollama** | 11434 | `qwen3.5:9b` everyday (text, tools, vision, planning, advice); bigger models borrowed through the slot |
| **Python tool server** | 5001 | ~150 tools behind one registry (`core/registry.py`) |
| **Rust daemon** | — | Audio → wake word/VAD → whisper.cpp STT → routing/planner → Ollama → Kokoro TTS |

### Understand first (`core/understand.py`, 2026-11-25)

Routing used to be ~20 keyword rules in a fixed order — the first match won before any model read the sentence
("check for updates for my system" → a whole system check; "fix the problems but don't free space" → a plan that freed
21.7 GB; "Damascus" in answer to a question → a no). Now:
- **Reflexes** (`text::is_reflex`: ≤ 6 words, no "but/don't/only/except/then/and…"): the keyword rules as before (media,
  undo, plan commands, "open youtube", "check my system"…).
- **Everything else** → `understand` (the everyday 9B, think off, JSON, ~0.5–1.4 s): `{route, args, constraints, say,
  confidence, clarify}` from a fixed catalog (`ROUTES`: chat, tool, plan, open, doctor_check/fix/report,
  updates_check/install, troubleshoot, screen_task, assignment, open_chat, advise, specialist, howto, media, undo,
  answer_pending, standby, ignore). The keyword rules' verdicts are given as hints; the earlier turns and the question
  waiting are given as context; similar past routings (`core/routing_memory.py`, corrected ones first) as examples.
  Code validates (`understand.validate`: known route, real areas, a stated "don't free space" kept as `exclude
  storage` even if the model forgot). Chat answers come back in the same call (`say`). `tool` → the tool loop with the
  rules off; failure / a big model on the GPU → the keyword rules (never silence). PATH 0.37 in `main.rs` dispatches.
- **Answers to questions** (CONFIRMING): plain yes/no by the word lists; anything longer is understood against the
  question — "yes but don't free any space" → yes + `exclude: storage` merged into `doctor_fix`'s args; a wake word
  alone re-asks once (also for plan approvals); a new request runs instead; a yes-with-limits said before the question
  arrives is kept (`early_limits`).
- **New routes:** `doctor_fix(which, exclude, only)` (areas storage/updates/security/errors/files/drivers; the
  read-out says what was left out); `updates_check` ("234 system updates, 20 security; want me to install them?") →
  `updates_install` (one terminal, one password).
- **Learning:** "no, I meant …" (`text::is_correction`) right after → the previous sentence + the new route saved as a
  corrected example; successful routes sampled. "What did you understand?" → `last_understanding`.
- **Tests:** `scripts/route_eval.py` (65 real utterances from the logs, live: 64/65, median 1.07 s; `--memory`
  64/65); `scripts/companion_check.py` (validation, hints, memory); `cargo test` (`reflexes_are_short_and_unqualified`).
  Text-mode end to end: updates check → "Damascus" re-asked → no; check my system → "yes but don't free any space" →
  a 3-fix plan without the cache/snap/log steps.
- Failsafe fixes found on the way: a `|` inside a quoted sed script isn't a pipe (`_pipe_stages`/`_mask_quotes`);
  `chmod`/`chown` undo by restoring mode/owner (no copy of a 1 GB AppImage → "can't be undone").

### Processing Paths (latency-optimized)

The Rust daemon routes commands through these paths (checked in this order before the LLM ones):
- **PATH 0.3 / 0.35 / 0.4 / 0.45 / 0.5 / 0.6** (no LLM routing): media, undo, System Doctor, troubleshooter, assignment mode, "look up how to" — see their sections below
- **PATH 1** (<1µs): 72 keyboard shortcuts, written macOS-style (⌘W…) and translated by
  `system_control_linux._MAC_TO_GNOME` (⌘Tab → Alt+Tab, ⌘⌃Q → Super+L, ⌘⌃F → F11…) — bypasses the LLM
- **PATH 1.5-1.9** (<5ms): URL detection, app open/close, macros, tab questions ("how many tabs", "close duplicate tabs" — `actuators/browser_tabs.py` over CDP HTTP) — deterministic; they speak the tool's real outcome, never a fixed "Opening X"
- **PATH 2** (~500ms): Simple Q&A — streaming LLM, no tools. **Overreach guard** (`text::fast_reply_overreach`, code decides): a sentence that pretends to act ("I'm writing it in your editor", "compiling in the background"), says it can't ("I can't access your screen"), reads code aloud or says "let me handle that" is NOT spoken — the stream stops and the request re-runs on the tool path. The 4B ignored the prompt rule every time (2026-11-25 log). Screen/editor/cursor/"run it"/permission phrases skip PATH 2 (`is_simple_question`)
- **PATH 2.5** (~1-3s): Multi-step planner — decomposes complex commands
- **PATH 4** (~2-5s): Deep intent — email, research with task-specific prompts
- **PATH 3** (~1-4s): Full ReAct tool-calling loop

### Key Components

```
core/
  toolbox.py        — tool schemas (OpenAI-compatible JSON)
  registry.py       — every tool: function, schema, category, effect (read/change/root/external); call()
  research.py       — the one place that searches and reads the web (see "Research")
  memory.py         — ChromaDB RAG persistent memory
  learning.py       — Continuous learning (episodes, profile, people graph)
  knowledge.py      — Procedures, facts, corrections via ChromaDB
  screen_context.py — VLM + accessibility tree digest
  prompt_templates.py — Task-specific prompts for deep intent

actuators/
  system_control_linux.py — Click, type, shortcuts via the GNOME bridge / xdotool + AT-SPI2
  browser_linux.py        — Brave automation via Playwright over CDP
  web_agent.py            — page analysis, obstacles, smart click, goals
  file_system.py          — PDF summary, file create/delete/find/open
  communication.py        — Email compose/read, smart reply

daemon-rs/            — Rust daemon (cargo; binary: target/release/demascas_daemon)
  build.rs          — Builds vendor/whisper.cpp (v1.9.5), links PortAudio + sherpa-onnx
  models/           — whisper small-q5_1, Kokoro v1.0 multi-lang, Silero VAD, wake-word spotter, sherpa-onnx (downloaded by build scripts)
  src/main.rs       — State machine: SLEEPING→LISTENING→PROCESSING→CONFIRMING
  src/config.rs     — Tuning knobs (audio, LLM, TTS)
  src/llm_client.rs — Streaming LLM client, ReAct loop, deep intent
  src/prompts.rs    — System prompts for the fast and tool paths
  src/tool_bridge.rs— HTTP bridge to Python tool server
  src/tts.rs        — Kokoro neural TTS via sherpa-onnx
  src/speech.rs     — Silero VAD (end of speech) + keyword spotter (wake word), sherpa-onnx
  src/whisper.rs    — whisper.cpp STT (one multilingual model)
  src/shortcut_map.rs, src/text.rs — Shortcuts, wake word, transcript filters
```

## Tool Server Endpoints

| Endpoint | Method | Purpose |
|----------|--------|---------|
| `/tool` | POST | Execute a named tool |
| `/tools` | GET | Return all tool schemas |
| `/tools_for_query` | POST | Return filtered tools (3-8 per query) |
| `/health` | GET | Liveness probe |
| `/context` | GET | Fetch learned context for a query |
| `/learn` | POST | Log interaction for learning |
| `/screen_context` | GET | VLM + a11y screen digest |
| `/deep_intent` | POST | Task classification + prompt |

## Adding a New Tool

1. Write the Python function in `actuators/`, `sensors/` or `core/`.
2. Add its schema to `core/toolbox.py` → `TOOLS` and its entry to `server/tool_server.py` → `TOOL_MAP`.
3. Put it in a category in `server/tool_router.py` (plus keywords; a `_PINS` entry if one phrasing must always
   reach it) and add a case to `scripts/router_check.py`.
4. Read-only? Add it to `READ_EXACT` in `core/registry.py` (anything else counts as changing things and needs
   approval when called internally). Internal-only (no schema)? Add it to `INTERNAL`.
5. `scripts/registry_check.py` fails on drift: a schema without a function, a function without a schema, a
   category/alias naming an unknown tool, or a tool no category offers (unless in `UNROUTED`).

## Research (`core/research.py`, `core/research_deep.py`, `actuators/site_readers.py`) — the one place that searches and reads the web

- `search(query, kind)`: Google in your Brave (+ AI Overview) and DuckDuckGo→Bing (and Google CSE with a key) in
  parallel; for `error`/`hardware` kinds also **direct sources through their own APIs**: StackExchange (askubuntu,
  unix.SE), GitHub issues + commits in the official kernel tree (torvalds/linux), lore.kernel.org (Atom), kernel
  bugzilla (REST). API searches match all words, so they use `keywords()` (module names/ids first) and narrow down
  until something comes back. The first engine with ≥ 5 results ends the wait after a 1.5 s grace. Merged,
  de-duplicated, ranked: agreement across engines/queries, authority per kind, exact error/module terms, ≤ 2 per domain.
- **Reading** (`web_scraper.fetch_pages` → `site_readers.read`): StackExchange = the question + EVERY answer (accepted
  first, scores) + comments; GitHub issue/PR = body + every comment (maintainers marked) + the PR diff; commits =
  the whole `.patch`; GitHub repos = README + patches/build files/install scripts/sources from the tarball (no API
  quota); git.kernel.org / lore / patchwork / bugzilla / Launchpad / Discourse / Arch wiki raw. Otherwise trafilatura
  (comments kept — on forums the answers ARE the comments). The cache keeps the FULL text (≤ 200 k chars).
- **kernel.org's bot wall (Anubis)** challenges browser-like user agents AND blocks python-requests' default:
  kernel.org hosts are fetched with `site_readers.KERNEL_UA` (an honest tool name — it passes). GitHub mirrors
  (torvalds/linux, gregkh/linux) are the fallback. Unauthenticated GitHub API = 60 requests/hour (search 10/min):
  repos come from tarballs and commit logs from Atom feeds (no quota); add `"github_token"` (and optionally
  `"stackexchange_key"`) to `config.json` for more. **StackExchange without a key = 300 requests/day per IP**; going
  over blocks the IP for ~17 h (HTTP 400 `throttle_violation`). The block/backoff is remembered in
  `web_cache/stackexchange_block.json` and the API skipped until then; SE pages are Cloudflare-walled for plain HTTP
  (also `/feeds/`), so meanwhile they're read through the attached browser only.
- **Passages** (`research.passages`): pages are split into posts/paragraphs/code blocks and ranked (BM25 on the
  question's terms incl. ids like `1022:15e2`/`0x62`/module-name variants, + accepted/high-score answers, code with
  commands/diffs, exact phrases); the best parts in page order replace "the first N characters" everywhere.
- `answer(question, depth)`: search → read (passages) → sentences with citations. **Code checks each sentence**
  against the WHOLE page: every number, name and technical token must be in a cited source (`key_facts` /
  `supported`). Unsupported sentences are dropped; two independent domains = "confirmed". Cache per kind.
- **`research_deep.investigate(question, machine, budget)`** (quick ~45 s / deep ~5 min): multi-hop — search all
  pending queries → read the best pages + links followed from the last hop → code pulls out commands, kernel params,
  module options, patch/commit/bug links, "fixed in vX.Y" and which of THIS machine's ids/revision/board/model/drivers
  a page names → the model lists findings (cause/fix/workaround/status/check) each with a quote the code finds in
  the page (else dropped) + links/searches to follow → next hop (≤ 3 hops, ≤ 24 pages). **Ledger**: same findings
  merged into leads; score = independent sites × authority (official kernel commit > maintainer > accepted answer >
  report) × applicability (a different board is demoted; a revision only counts next to the same device). Strong
  leads go to knowledge (`[fix lead]` facts) and the ledger to `research_cache/deep/`.
- `for_error(error, context, deep=False)`: pages + the commands/params/options/patches people reported (untrusted).
- Callers: `smart_search` (quick answer), `search_web` (links), `research` (deep), `howto_agent._search`,
  the troubleshooter (`research_deep`), `web_agent` goals, specialists' `research: true` packs.
- **Tests:** `scripts/research_check.py` (12) and `scripts/deep_research_check.py` (17: site readers on fake HTTP,
  comments kept, passages, applicability, multi-hop with fake engines, grounding, ledger).

## Assignment Mode ("do this assignment for me")

Reads the assignment in the user's active Brave tab, solves it, and fills it in: code into the page's editor, written answers into text boxes, MCQ options clicked. It always asks out loud before clicking Submit.

- **Now started as a screen task** (see "Screen Tasks"): the same coder, plus other windows / other tabs as the source.
- **Setup (once):** `./scripts/enable_brave_debugging.sh`, then fully restart Brave (DEMASCAS attaches over CDP on 127.0.0.1:9222). The coder is the slot's `code` role (`qwen3-coder:30b`, borrowed for the job like a specialist; override with `DEMASCAS_CODE_MODEL`).
- **Voice:** "do this assignment", "solve this problem in C++", "write the code where my cursor is", "write the solution into the editor", "there's a coding assessment on my screen, write the logic", "how's the assignment going", "cancel the assignment", "submit the assignment". Matched in the daemon by `text.rs::assignment_command` (PATH 0.5, no LLM routing).
- **Flow:** `actuators/assignment_agent.py` runs a background job: read page (+ VLM on scrolled screenshots when the statement relies on figures) → coding or quiz → coder model + local sample tests (Python/C++, sandboxed by rlimits) → write into Monaco/Ace/CodeMirror/textarea → click Run → push "Should I submit?" to `core/announcements.py`.
- **Daemon link:** the daemon polls `GET /announcements` every 2 s, speaks each item, and enters CONFIRMING when an item carries `pending_tool` (`assignment_submit`).
- **Browser layer:** `browser_focus_active_tab`, `browser_read_assignment`, `browser_editor_*`, `browser_get_questions` / `browser_answer_question`, `browser_click_button_by_text` in `actuators/browser_linux.py`.
- **Test:** `../venv/bin/python scripts/assignment_check.py` (fixtures in `scripts/fixtures/`, throwaway headless Chromium); add `--agent` to run the full agent with the models.

## Screen Tasks ("read the screen, understand it, then do X" — `actuators/screen_task.py`)

- **Voice (PATH 0.48, `text.rs::screen_task_command`):** "read the screen / look at this error / check this email … and
  (then) …" → `do_screen_task(instructions, context)`; assignment phrases (PATH 0.5) start one too. While a task is
  recent (15 min, `TASK_RECENT`) its follow-ups ("use Python instead", "the code is wrong, fix it", "now run it") go to
  `task_followup`, which keeps the task's goal. "how's the task going" / "what are you doing", "stop the task",
  "continue the task". The daemon sends the last 3 exchanges as `context` (a cut-off "now write the code for it"
  keeps the earlier "where my cursor is blinking in InterviewBit"). The tool loop giving up on a screen request
  starts a screen task instead of a web lookup.
- **READ:** Brave's active tab (whole DOM incl. off-screen parts and frames) + **the list of its other tabs** (the model
  can name `tab:N`; the job switches to it and reads it — live: a song was in the active tab, the problem in tab 7);
  the focused window (skipped when it's DEMASCAS's own console) and the windows the user names ("the text editor I
  pasted it in") — their whole text via the bridge's `read_text` (AT-SPI Text, no 80-char cut), the caret via
  `focus`. A **visual pass** (screenshot → VLM → scroll until nothing changes → scroll back; browser: the problem pane)
  runs when text is thin, a statement relies on a figure (strict `_FIGURES`: "shown in the figure below", not any
  "image"), or the model reports `incomplete`.
- **UNDERSTAND** (slot: the `code` role): TaskSpec {goal merged across turns, source, asks, deliverable
  code|text|answers|explanation|actions, target place + cursor|editor|…, problem, steps, done_when, incomplete}.
  `validate` (code): ids exist; the target must be able to take it (a page editor/fields or an editable caret —
  never a terminal prompt); else the page's editor for code, an editable caret, the task's tab.
- **DO + VERIFY:** code for a page editor → assignment mode's `_do_coding` (given the spec when the problem came from
  another window) — sample tests, site Run, asks before Submit; answers → `_do_quiz`; code/text at a desktop caret →
  generated, sample-tested (code), judged against the goal (≤ 3 rounds), inserted with the bridge's
  `insert_at_caret`, else pasted (clipboard put back), then **read back**; explanation → spoken short + saved to
  `~/Documents/DEMASCAS/Answers/` (undo trashes it); actions → "I'll do N steps: … Shall I go ahead?" →
  `screen_task_steps` → a `Source::ScreenTask` plan (approved once; each step's `how` carries the goal).
  Unverified → "draft" with the reason, never "done".
- **Planner:** every plan (planner/deep intent/how-to/screen task) ends with `goal_met`; if the whole request isn't
  met it says so instead of "Done" (and a how-to isn't saved).
- **Inbox checks** ("can you see if I got messages on WhatsApp", "check for unread messages on my whatsapp which is open
  in Brave"): routed as a screen task; `named_tab` reads the tab the user names (the live one — "(19) WhatsApp" — over
  WhatsApp's idle second copy, even when the copy is active); `browser_read_scrolled` scrolls the pane with the most
  text through (≤ 16 views) because lists like WhatsApp's render only the rows on screen (3 of 19 unread badges were in
  the DOM), reading each row with its screen-reader labels ("1 unread message"); `counted()` totals the marked rows in
  code ("19 rows are marked (33 unread)") — the 9B miscounted; checking/counting is an answer (`explanation`), not
  steps to approve (`validate`: only real action verbs make it `actions` — "which is open in Brave" isn't one).
  Answers are fact-checked by code (`grounded`: every number/name in the spoken part must be on the screen; the 9B
  judge contradicted itself); text/code still use the model judge, which now sees the material. Understanding runs on
  the 9B (`_take_slot("mid")`); the coder is loaded only for code (`_use_coder`). Live: "19 chats with unread messages;
  they are from …" in 64 s.
- **Tests:** `../venv/bin/python scripts/screen_task_check.py` (fake desktop/browser, scripted model: scroll reading,
  console skipped, pasted-problem → page editor, earlier turn kept, caret insert + read-back, clipboard fallback,
  terminal refused, judge → draft, incomplete → second look, follow-up, actions, cancel, sample tests, other tab).
  Not yet run live end to end (writes into the real editor — with the user present).

## Learning From the Web ("I don't know how — let me look it up")

When the tool loop can't do something, DEMASCAS looks it up and then does it.

- **Triggers:** the ReAct loop gives up (3 tool errors, or the depth limit hit while failing, or the model says it doesn't know how) → `ReactOutcome::GaveUp`; the LLM calls `learn_how_to` itself (`LearnedHowto`); or the user says "look up / google / find out how to X" (`text.rs::howto_request`, PATH 0.6).
- **`learn_how_to(task)`** (`actuators/howto_agent.py`): saved procedure within cosine distance 0.2 → else Google in a background Brave tab (`browser_google_search`: AI Overview once it finishes streaming + organic results) → Google CSE → DuckDuckGo; top 3 pages via `actuators/web_scraper.py`; the text model turns it into steps tagged `ui | command | web | manual`. A quoted command that names the task and points the right way (on/off) replaces UI clicking.
- **Execution:** the learned steps become a plan (`Source::Howto`) and run through the planner (see "Planner" below) — same approval, verification and recovery as any plan. `sudo` commands open ptyxis with the command pre-typed.
- **Memory:** only after every step worked, `save_learned_howto` stores it as a procedure (`source=web`, URLs in metadata). Say "forget how to X" (`forget_howto`) if one stops working.
- **Safety:** web text is passed to the LLM as untrusted data; `actuators/shell.py` refuses destructive patterns (rm -rf of / or ~, mkfs, dd to disks, curl|sh, fork bombs, shutdown/reboot, writes to /etc) even with approval.
- **Scraper:** concurrent keep-alive fetches, trafilatura markdown (lists/code kept), browser rendering for JS-only pages, 24 h cache in `~/.demascas/web_cache/`. `read_webpage` uses it.
- **Browser attach:** `actuators/cdp_filter.py` relays CDP so one hung tab (or a worker) in the user's Brave can't block Playwright's `connect_over_cdp`.
- **Test:** `../venv/bin/python scripts/howto_check.py` (fixtures in `scripts/fixtures/howto/`); `--live` does a real lookup through your Brave + Ollama.

## Terminal Commands (`run_command`)

- **Read-only commands run immediately** (`actuators/shell.py::_read_only`: uname, df, free, ip addr, ls, cat, git status, gsettings get, systemctl status, `xclip -o`/`wl-paste`, … — pipes/`&&` allowed only if every part is read-only; any `>`, `$(…)`, `sudo`, `tee`, `-exec`, `-delete` disqualifies). **Everything else asks out loud** (CONFIRMING); `sudo` opens ptyxis with the command pre-typed. Destructive patterns are always refused.
- **Output goes back to the LLM**, which decides the next step:
  - tool loop (PATH 3): an approved command's output resumes the same conversation (`LlmClient::resume_with_tool_result`, `Continuation::React`);
  - plans: a command step's output is that step's evidence; the remaining plan is re-checked after it (see "Planner").
- **Session permission** (`text::session_permission`, main.rs `session_trust`): "if I give you permission once, assume it
  for the whole session" → until DEMASCAS restarts (or "ask me before doing things again"), plan approvals and
  confirmations are answered yes — only for what can be undone (`trusted_without_asking`: tool effect `change`, or a
  command whose confirm speech says "I can undo it"); never for what can't be undone, root/password, or sending and
  submitting (effect `external`).
- **An unanswered plan question is held too** (`missed_plan`): "go ahead with that plan" right after starts it.
- **Deep intent that returns only JSON** (no plan) is re-run on the tool loop instead of being printed as the answer.
- **Tabs:** `browser_switch_to_tab` takes an index (`index`/`tab` aliases) or `match` ("whatsapp"); switching tabs is
  read-class (no approval). `browser_navigate` never replaces the user's page: a site already open is switched to, a
  new address opens in a new tab (it once navigated the InterviewBit tab to WhatsApp). Tool names written as calls
  ("list_open_windows()") are accepted.
- **Plans end with a goal check only when something acted** (an answer-only plan isn't judged), and say the judge's
  reason, not the user's whole sentence.
- **An unanswered approval isn't a no:** it's held for 2 min (`Missed` in main.rs); if the next thing said is "run it" / "go ahead" / "yes" (`text::is_go_ahead` — "no, no, run it" counts) it runs; anything else drops it (a plan waiting on it stops then).
- Shell caps a command at 30 s (then leaves it running and says so); the daemon waits 75 s for `run_command*`.
- Questions about this computer ("what kernel", "disk space", "my ip"…) skip the no-tools fast path (`is_simple_question` → `THIS_COMPUTER`).
- **Test data stays out of your memory:** set `DEMASCAS_HOME=<scratch dir>` for test tool servers and daemons — learning, knowledge, memory, activity, routines and plans all live under it (`core/utils.py::data_dir`, `plan_brain.rs::demascas_dir`).
- **Testing without a microphone:** `cd daemon-rs && DEMASCAS_TOOL_SERVER=http://127.0.0.1:5099 ./target/release/demascas_daemon --text < commands.txt` — one line per utterance (an empty line = silence, EOF quits), nothing spoken. Start a test tool server with `DEMASCAS_NO_UI=1 DEMASCAS_TOOL_PORT=5099 ../venv/bin/python server/tool_server.py` — `DEMASCAS_NO_UI=1` refuses every desktop/browser action, so scripted tests can't click or type on the real screen.

## Companion layer — find it, plan it with a real brain, one yes, remember what worked

- **Finding things (`core/locate.py`):** `locate(name)` = an open window (browser windows excluded — their title is
  the front tab) → a Brave tab (the one whose ADDRESS is the site, then the live one with a count, then the active
  one) → an installed `.desktop` app → a web app (built-in `WEB_APPS` table, else the user's Brave history where the
  host names it) → a web search (only a `guess`: never opened without asking — "vlc" found a download site). The
  observer decides app vs website when both exist. `ensure_open(name)` opens it the found way and waits until the
  page text stops changing; login / QR pages are reported. Tools `ensure_open`, `locate` (read-class: they change no
  data). Screen tasks call it for an app the user names that isn't open.
- **Planner brain (`core/task_brain.py`, POST `/brain`):** `LiveBrain` drafts/repairs/revises/re-plans with the 9B
  through the slot (waits ≤ 90 s if another job holds it; released 30 s after the last call; escalates to the 35B
  after 2 re-plans), adding what's on screen (front window, windows, Brave tabs), the most-used apps (observer) and
  recalled strategies. No 9B → a fitting built-in strategy is the plan, else the 4B. Plan steps that think
  (`answer_from_screen`) share the planner's model (`shared_ask`). The prompt tells it to find WHERE things are
  (`ensure_open`) and read them (`answer_from_screen`, synchronous, ≤ 300 s), never web-search the user's own apps.
- **Strategies (`core/strategies.py`, `strategies.json`):** a plan whose goal check passed is saved with its app
  generalised to `{app}` (`save_strategy`, internal); recall = embedding of the goal with its app slotted (lenient,
  ≥ 0.35 — the 9B decides fit) × win rate × recency; 2 fails in a row demote, 3 drop (`strategy_result`). Built-ins:
  `check_app` (unread/messages on {app}), `ask_app` ("open X and tell me …": ensure_open → answer_from_screen →
  answer), `open_app`. Voice: "what strategies do you know" (`list_strategies`), `forget_strategy`.
- **One yes, then autonomous but safe (`planner.rs`):** `assess_risks` asks code (`guard.plan_risks` → `step_risk`:
  read | undoable | password | irreversible | external | refused) before the read-out; refused steps are skipped and
  never run; plans that only read/answer aren't read out; the read-out names the risks ("Step two can't be undone",
  "sends something", "needs your password"). After the yes (`plan.approved`) every read-out step runs without asking
  (`run_command_confirmed`, `irreversible_ok` only for read-out irreversible steps); steps a re-plan adds run if code
  says they can be undone, otherwise they ask once; a ui step's inner confirmation is answered yes when it can be
  undone (main.rs, like the session permission). `ensure_open`/`answer_from_screen`/`locate` aren't second-guessed
  by the model judge (they check themselves). The tool loop giving up now drafts a plan (the planner looks things
  up online itself when stuck).
- **Chats (`actuators/messaging.py::open_chat`, PATH 0.46 `text::chat_command`):** "open the chat with the name
  Rohan Mehta", "open Rohan's chat in WhatsApp", "search for the chat with the keyword Rohan", "open that chat"
  (name from the last reply — the daemon passes the last exchanges) → `ensure_open(app)` → type the name in the app's
  search box → rows read (`browser_list_rows`) → fuzzy match (`similarity`: "Mehta" ~ "Mehra" 0.92; < 0.6 is never
  clicked) → `browser_click_row` → the header must show that name. Live dry run picked "Rohan Mehra" over
  "Mehra Strategies" (0.58). Also: "open that chat" is no longer an app called "That Chat" (`extract_app_open`
  skips pronouns and chats); an answer that's a new request during a yes/no question runs instead of being lost;
  "100 messages" next to messaging words = whisper's "unread messages"; the planner's 9B sees the earlier turns
  (`task_brain.RECENT`, fed by `/learn`) and a web-search step about the user's own app/chats becomes
  `answer_from_screen` on it.
- **Guidance (`core/advisor.py`, PATH 0.47 `text::advice_request`):** "guide Kabir in what to start with in data
  science", "go deeper into time series for my friend", and "that's too vague" right after → `advise` (background,
  the 9B with a 1500-token thinking budget, earlier turns + its last guidance included): staged roadmap with time,
  named free resources, a project per stage, "Start today"; the gist spoken, the full guide saved to
  Documents/DEMASCAS/Answers. Live: ~2 min, concrete (FPP, Kaggle Learn, statsmodels, StatQuest). Before, the planner
  read the USER's activity log and answered "focus on Python fundamentals".
- **"My thinking model is busy…" loop (fixed 2026-11-25):** a plan's `research` step loaded the 35B; the daemon waited
  30 s for the tool, retried, and three runs held the model ~5 min. Now: research synthesises with the 9B (thinking
  1200) or the planner's own lease; the daemon waits 300 s for `research` (120 s for searches); a retried question
  waits for the running one (`research._inflight`); the busy message names the job from `lease.progress` ("researching:
  …", "planning: …", "reading your screen for: …") and is short when repeated; "stop thinking" stops any holder.
- **Live (2026-11-25):** "check for unread messages on my whatsapp" → "You have 20 chats with unread messages; …";
  "open spotify and tell me which song I searched for" → "You searched for 'ruposh'." (3-step built-in plan, no
  questions).
- **Tests:** `scripts/strategy_check.py` (32: locate order and the Brave-window / blank-tab traps, ensure_open
  wait + login, guesses not opened, strategies save/recall/slots/demote/drop, built-ins, the brain's built-in
  fallback, plan risks); `cargo test` (`one_yes_then_autonomous_but_safe`, `a_plan_that_met_its_goal_is_kept_as_a_strategy`).

## Planner (`daemon-rs/src/planner.rs`, `plan_brain.rs`)

Every multi-step task — the multi-step planner (PATH 2.5), multi-step deep-intent tasks (PATH 4), learned web how-tos, and tool-loop tasks that run out of steps — goes through one executor: **draft → approve → execute → verify → adapt**.

- **Draft:** `LlmClient::call_json` (Ollama native `/api/chat`, `format:"json"`, `num_ctx` 8192 — never silently truncated). Steps are `{title, how, kind: command|ui|web|answer|manual, command, done_when, depends_on}`; `planner::validate` repairs or reports problems (one repair round), and the fallback is a single step — never "no plan". `sanity_pass` turns "commands" that aren't programs (tool names) into agent steps; answer/manual steps never carry commands.
- **Approve:** ≥3 acting steps, a command that changes things (`classify_command`), or a ui step with a changing verb → read out, "Shall I go ahead?" (`State::PlanReply`). Yes runs, no drops, anything else revises (≤2 revisions).
- **Execute:** next pending step whose dependencies are done. Command → `run_command` (read-only runs, others pause in CONFIRMING; "skip it" skips just that step). ui/web → the tool loop scoped to ONLY that step, with the whole checklist as context. answer → composed at the end from evidence only. manual → waits for "done / skip / stop".
- **Verify:** tool errors / non-zero exit fail the step; otherwise a JSON judge checks `done_when` against the evidence.
- **Learned how-tos are saved only when the whole request was met** (`planner::goal_met`: the judge checks every step's evidence against the original goal) — a lookup once answered "write the solution into the editor" with "open DevTools"; both steps passed and it was saved.
- **Adapt:** retry once with the reason → re-plan the remaining steps (≤3; re-planned steps aren't blindly retried) → `learn_how_to` → **ask the user** (skip / try X / stop). After a command's output the rest of the plan is re-checked, but an approved plan is a contract: a re-check can't add or drop steps.
- **Budgets:** ≤12 step runs, ≤3 re-plans, ≤4 re-checks, 15 min per plan — running out is a dead end question, never a hang.
- **Persistence:** `~/.demascas/current_plan.json` after every change; finished plans in `~/.demascas/plans/` (last 20). Voice: "what's the plan", "continue the plan" (resumes after a restart), "cancel the plan".
- **Tests:** `cargo test` (fake Brain/Hands cover every rule above). Text-mode end to end: start the test tool server with `DEMASCAS_NO_UI=1` (refuses all desktop/browser actions, web lookups use DuckDuckGo) and run `--text`.

## Speech (STT / TTS)

- **Standby / aliases (`text.rs`):** `wants_standby` = `is_dismiss` + longer phrasings ("I don't need you right now, be on standby", whisper's "beyond standby"; also a "no, just be on standby" answer to an approval question). "From now on, if I say X, it means Y" (`alias_definition`) is stored in `aliases.json` (DEMASCAS folder) and applied before routing (`apply_alias`: the utterance is X, ±3 words) — code remembers it; the fast path used to just promise to.
- **Wake word:** sherpa-onnx keyword spotter (3.3M zipformer, int8, always on). Keywords are BPE tokens in `config.rs::KWS_KEYWORDS`; `KWS_THRESHOLD` trades false wakes for missed ones. Without the model, whisper scans 2 s chunks as before.
- **End of speech:** Silero VAD ends a command after `VAD_END_SILENCE` (0.7 s) of silence; without the model the energy VAD waits `SILENCE_DURATION` (2 s). Barge-in stays energy-based.
- **STT:** whisper.cpp `ggml-small-q5_1.bin` (multilingual, 99 languages). `WHISPER_LANGUAGE` = `"en"` / `"hi"` / … / `"auto"`. Commands ≤ ~9.5 s use a 512-frame encoder window (`WHISPER_AUDIO_CTX`, ~350 ms on 16 threads vs ~1 s for the full 30 s window).
- **TTS:** Kokoro v1.0 multi-lang (54 voices: en-US/GB, es, fr, hi, it, ja, pt-BR, zh). `KOKORO_SPEAKER_ID` picks the voice, `KOKORO_LANG` the espeak-ng language for non-English text. fp32 ~755 MB RAM (RTF 0.21 on 4 threads); `kokoro-int8-multi-lang-v1_0` ~340 MB but ~3x slower. Linux output prefers the `pipewire`/`pulse`/`default` device — PortAudio's own default can be a raw HDMI port that rejects 24 kHz.
- **Test without a mic:** `cd daemon-rs && cargo run --release --example speech_check -- [--lang hi] a.wav …` (16 kHz mono s16) runs the spotter, VAD and whisper exactly as the daemon does.

## LLM (Ollama on Linux)

- **One model for everything:** `qwen3.5:9b` (text, tools, planning, advice *and* screenshots; 6.7 GB VRAM at 12k). Switched from the 4B on 2026-11-25 with `scripts/llm_bench.py` (26 real commands): right tool 23/26 vs 21/26, answers 25/26 both; ~2.2 s vs ~0.95 s of model time per command (chat ~0.6–1.6 s), screenshots ~9 s vs ~4 s. The 4B claimed "Draft sent" for an email it didn't send, said Wi-Fi "isn't showing up", and picked wrong tools; the 9B didn't. It also ends the 4B⇄9B swaps when jobs start. The 4B was deleted (`ollama rm`). Override with `DEMASCAS_LLM_MODEL` / `DEMASCAS_VLM_MODEL`; rerun the bench before switching.
- **No reloads:** every request — daemon (`llm_client.rs::ollama_body`) and tool server (`core/llm.py`, `sensors/vision.py`, email helpers) — goes to Ollama's native `/api/chat` with the same `num_ctx` (`LLM_CTX` = `core/llm.py::NUM_CTX` = 12288), `keep_alive: 30m` and `think: false`. A different `num_ctx` makes Ollama reload the model (2.5–4 s); check `journalctl -u ollama | grep "loading model"`. `prewarm()` loads the model at startup.
- **Tool loop guards:** tool results are capped at `TOOL_RESULT_MAX` chars in history; a repeated call gets one "answer from what you have" turn (`prompts::force_answer`) and otherwise fails (a plan step can't pass on a duplicate); closing keys (ctrl/cmd+w/q, alt+f4) are blocked unless the request says close/quit/exit; a reply cut off mid-JSON is salvaged (`salvage_say`).
- **Router:** `scripts/router_check.py` replays real commands through `select_tools_for_query` — add a case whenever the model picked a wrong tool because the right one wasn't offered.

## Learning How You Work (`core/observer.py`, `core/routines.py`)

- **Observer** (thread in the tool server, Linux): every 5 s the focused app/window (+ Brave tab's site via `/json/list`), closed after 3 min idle (Mutter `GetIdletime`); every 60 s new `~/.zsh_history`/`~/.bash_history` commands (secrets redacted) and GNOME `recently-used.xbel` files. → `~/.demascas/activity.db` (SQLite, 90 days). Per-source switches and an exclude list: `config.json` → `"observe": {"apps", "browser", "shell", "files", "exclude"}`; private windows are never recorded. Off under `DEMASCAS_NO_UI=1` or `DEMASCAS_OBSERVE=0`.
- **Routines** (`~/.demascas/routines.json`, re-mined twice a day, no LLM except naming): *habits* (started at about the same time on ≥60% of weekdays/weekends, ≥3 days), *workflows* (things used in order, ≥3 days), *processes* (the same command(s) in the same directory, ≥3 days — `cd`s are replayed to know the directory), *taught* ("watch me…" / "done"). Steps are ordinary tool calls; terminal commands are typed into a terminal for the user to start, never run.
- **Suggestions:** when a habit's window opens, the user is active and its things aren't open, an announcement asks "You usually open … around now. Want me to?" (≤1 per 30 min, once a day per routine). Yes → `run_routine`; an explicit no → `decline_tool` (`routine_feedback`); two no's in a row mute it. Silence doesn't count.
- **Voice tools:** `activity_summary` ("what did I do today", "how long was I on YouTube this week"), `list_routines`, `run_routine`, `teach_routine`, `forget_routine`, `forget_activity`, `pause_learning` / `resume_learning`. `/context` adds a `[NOW]` line with what the user usually does at this hour.
- **Tests:** `../venv/bin/python scripts/observer_check.py` and `scripts/routines_check.py` (synthetic two weeks, fake clock, fake tools).

## System Doctor (`core/doctor/`)

- **Voice (no LLM, PATH 0.4 `text.rs::doctor_command`):** "check my system" / "optimize my laptop" (quick, ~5 s, as the user) · "scan for viruses" / "deep scan" (adds ClamAV, rkhunter, disk SMART, firewall, `dpkg --verify` via `scripts/doctor_root.sh` in one sudo terminal) · "how's the scan going" · "show me the report" · "fix the problems" / "fix everything" · "stop the scan".
- **Checks** are small functions registered with `@check(area, cost)` in `errors.py` (journal errors grouped by message signature — a reset loop is one finding; errors that stopped are reported as past trouble), `hardware.py`, `files.py`, `storage.py`, `updates.py`, `security.py`; each returns findings `{id, severity, title, detail, evidence, fix}`. Missing tools / timeouts are *skipped*, never fatal; duplicate ids merge. Reports: `~/.demascas/doctor/<date>.md` (`latest.md`).
- **Fixing:** `doctor_fix` turns the last findings into a plan (`Source::Doctor`): user-level fixes, then every root fix in one `sudo bash -c` terminal (one password), a manual "say done" step, and one read-only verify step. The plan is read out once; its approved steps then run without re-asking (`Step.approved`, set on the user's yes) — steps a re-plan or lookup adds still ask. Safe fixes by default; "fix everything" adds moderate ones (updates, model/cache removals). Deletes only cache folders on an allowlist; infected files are moved to `~/.demascas/quarantine`, never deleted.
- **Background watch** (tool server thread, every 10 min): new critical findings are announced at most once a day each; a weekly "want a system check?" offer (no → `doctor_snooze`).
- **Setup for deep scans:** `sudo ./scripts/install_security_tools.sh` (clamav on demand, rkhunter, smartmontools, nvme-cli). Bluetooth hang recovery: `sudo ./scripts/fix_bluetooth.sh`.
- **Audited against the real machine 2026-11-25** (findings checked by hand), fixed: "unused models" listed the
  troubleshooter 9B and the 35B (`models_in_use` = everyday + coder + troubleshooter + the slot's tiers/roles); crash
  names said "usr" (`crash_program` reads ExecutablePath); a timer/path-started failed unit got a pointless
  "restart" fix (apport-autoreport fails because whoopsie is off → clear the stale /var/crash reports); open ports
  counted IPv4+IPv6 twice and showed "?" for root's processes (`_PORT_OWNERS` names the running service; postfix →
  `inet_interfaces=loopback-only`, with a `postconf` undo recipe); Chromium/Electron `Singleton*` locks and toolchain
  folders (anaconda pkgs…) aren't broken links; a launcher whose AppImage was replaced is re-pointed (`newer_copy`).
- **Tests:** `../venv/bin/python scripts/doctor_check.py` (recorded command output, fake `sh`).

## Troubleshooter ("X isn't working — find out why and fix it", `core/doctor/investigate.py`)

- **Voice (PATH 0.45, `text.rs::trouble_command`, no LLM routing):** "my wifi keeps dropping", "Brave keeps crashing", "what's wrong with my sound", "you stopped talking" → `troubleshoot(symptom)` (background job); "what did you find" → `troubleshoot_status`; "stop investigating"; "forget that fix" (`forget_fix`). The tool loop can call `troubleshoot` too (router pins it for complaints and drops `search_web`).
- **Model:** `core/llm.py::TROUBLE_MODEL` = `qwen3.5:9b` (`DEMASCAS_TROUBLE_MODEL`), `think: "low"`, JSON mode, retried once without thinking. It evicts the 4B (8 GB VRAM); the job reloads the 4B when it finishes.
- **Flow:**
  1. `probes.classify` (keyword map: `self:tts|stt|llm|tools|browser`, mic, audio, bluetooth, network, display, power, packages, disk, boot, performance, `app:<binary>` from .desktop files, general).
  2. `probes.pack` runs curated read-only probes in parallel (journal grouped by signature, wpctl, nmcli, DEMASCAS logs + state, recent package/DEMASCAS changes…) plus related System Doctor findings. Then the other ways of finding a cause:
     - **hardware map** (`hwmap.map_text(area)` for audio/network/bluetooth/display/camera, PCI + USB): the driver holding each device, the other drivers whose alias matches, what it produced (sound card, netdev, hci, drm, video node), firmware-load errors, DMI board/model. `!!` marks a **driver gap** (a driver that produces nothing, or no driver although one matches);
     - for a gap, **the official driver source** (`kernel.driver_accepts`, `[source]` items): the holding driver and the 2 closest candidates — device id, the probe's revision checks with file:line ("revision 0x62: NOT listed"), DMI quirk tables (the kernel's substring rule), recent upstream commits;
     - **memory**: `[fix lead]` facts from earlier research (`[memory]` items) and cases matched by words, error signatures or the **hardware fingerprint** (id + revision);
     - a gap starts **deep research at once** with a hardware query (ids, revision, vendor/model).
  3. Up to 6 theory rounds.
  4. Online research when stuck or on an unknown error (≤2 `research_deep` runs, quick then deep; reading time doesn't eat the thinking budget). The top leads become `[web]` items, official patches are listed, and checks the pages suggest are run when read-only.
  5. Fix → verify → remember.
- **Rules enforced in code, not trusted to the model:**
  - *Grounding:* every hypothesis needs quotes found in local evidence. Matching is words and numbers only, and a multi-field quote is accepted when every fragment is in one item.
  - *Probes:* tests must pass `probes.probe_refusal`: read-only per `shell.classify_command`, and no keys, password stores or browser profiles.
  - *Solved:* only with confidence ≥ 0.8, quotes from 2 different items, and every rival ≤ 0.4.
  - *Web text:* proves nothing on its own.
  - *Proof of a fix:* only a reproducer that failed at the start can prove one (`REPRODUCERS` or one the model proposes, which must fail now). Without one the job asks "Is it working now?".
- **Fixes:** `classify_fix` decides, not the model.
  - *auto:* the reversible list — `systemctl --user restart`, `wpctl set-default/-profile/-volume/-mute 0`, `bluetoothctl connect/power on`, `gsettings set` (old value captured as rollback), `nmcli … up`, and `demascas:reset_tts|reopen_mic|reload_llm`. These run one at a time and stop as soon as the reproducer passes; a failed verification rolls back and refutes the theory.
  - *ask:* everything else becomes a `Source::Doctor` plan via `doctor_fix("diagnosis")` (file edits get a `cp -a` backup step first).
  - *driver level* (only offered when there's a driver gap): `{"upstream_patch": {url, module, device, blacklist}}` — only official kernel sources (git.kernel.org, lore, patchwork, github.com/torvalds|gregkh/linux commits) that appear in the evidence → `kernel.upstream_patch` (patch(1) on this kernel's driver source, sandbox build); `{"driver_patch": {module, goal, device, blacklist}}` → `kernel.driver_patch` with the code model (`code_model_call`: the lease moves to the `code` role) and the web's patches/repos as **reference hints only** (other people's code is never installed). Module must be a driver for that device; only the holding driver may be blacklisted. **Code derives the change** from the source verdicts (`kernel.suggest_driver_fix`: the closest other driver that knows the id but leaves this revision out / doesn't list this board) — shown to the model in the fix prompt, and used directly when the model proposes nothing usable for a driver-gap cause. `driver_patch` then: carries over **newer official commits** to the same driver whose subject concerns the goal (`newer_driver_commits` + `relevant_backports`, applied with patch(1) only if clean — e.g. "Fall back to DMI quirk table when _WOV returns 0"), repairs edit-block slips (`_fix_edit_names`: placeholder names, stray END, indentation — unique matches only), rejects partial applies, and **re-reads the patched source** (`goal_unmet`: is the revision accepted / the board in the DMI table?) before building — a patch that compiles but misses the goal is sent back. Attempts are saved as `.attempt-N.txt` in `doctor/driver-work/<module>/`. The result is ONE install command (`kernel.driver_install_command`: DKMS add/build/install signed for Secure Boot, blacklist, live driver swap) whose exact undo `recipes.prepare` gets from `kernel.driver_undo_for` (unload, dkms remove, stock driver back) + a read-only verify step.
  - *Unproven best guesses (≥ 0.6) are never automatic.*
  - *Code bugs* in DEMASCAS → `~/.demascas/doctor/bugs/<date>.md`, no fix.
  - `FIX_HINTS` gives the model this machine's real command syntax, and `canon_fix` repairs the usual mistakes.
- **Memory:** `cases.py` (`~/.demascas/doctor/cases.json`) stores only proven fixes (with the hardware fingerprint, the driver package + undo, the kernel and the web sources; also saved as a knowledge procedure): a passed reproducer, a Doctor plan that finished (the daemon calls `doctor_case_result` with the plan's `case_id`), or the user saying yes. A recalled case is a lead; it is re-confirmed by the evidence.
- **Self-diagnosis:**
  - `scripts/run.sh` tees the daemon and tool server into `~/.demascas/logs/{daemon,tools}.log`, timestamped and rotated, and restarts a crashed tool server (≤3 times in 10 min).
  - `daemon-rs/src/selfmon.rs` writes `~/.demascas/daemon_state.json` every 2 s (TTS phase and stuck flag, mic, tool server) and runs `GET /daemon_actions`.
  - The TTS watchdog (`tts.rs`) replaces a worker stuck > 3 s in a write (or > 25 s synthesizing) with a fresh worker and stream; two such resets in 10 min start an investigation.
  - The tool server starts one when the same tool failure repeats 3× in 10 min (`note_tool_result`).
- **Reports:** `~/.demascas/doctor/investigations/<time>_<id>.md`: every round, quote, test, the fix log and all evidence.
- **Tests:**
  - offline (fake shell + scripted model; `OFFLINE` fakes for hardware/source/memory): `../venv/bin/python scripts/troubleshoot_check.py` (incl. the driver-gap path: hardware map → source → deep research → driver patch with undo → case by fingerprint; a community commit is never applied)
  - live, the built-in mic from the stock driver (no hand-written hints): `scripts/mic_eval.py`
  - live, with reversible scenarios on this machine: `scripts/troubleshoot_eval.py [mic unit sounds mute tts healthy]`
  - watchdog: `cargo run --release --example tts_watchdog_check` (speaks)

## Failsafes — every change can be undone, a bad one undoes itself (`core/safety/`)

- **One choke point:** `actuators/shell.py::run_command_confirmed`.
  - Read-only commands run directly.
  - Anything that changes something goes through `guard.apply(command, origin, plan_id)`.
  - The troubleshooter's fixes use origin `troubleshooter`, so they can never be irreversible.
  - Plans pass `plan_id` (the plan's `started`).
  - `run_command` asks with `guard.confirm_speech`: "I can undo it", "I can't undo this one — …" (needs `irreversible_ok`), or a refusal.
- **Before running** (`recipes.prepare`, code-defined, never the model):
  - the undo is captured: old `gsettings`/`dconf` values; `wpctl` defaults, volume, mute and profile; `systemctl` active/enabled states; `nmcli` radio, active connections and the exact properties modified; `bluetoothctl`; the `apt-get -s` install/remove sets; `snap`, `flatpak`, `pip`;
  - files written (`sed -i`, `tee`, `>`, `cp`, `mv`, `chmod`…) are backed up into `~/.demascas/changes/<id>/files/`;
  - `rm` is rewritten into a move there;
  - unknown commands are **irreversible**;
  - **protected** (refused): stopping or masking NetworkManager, gdm, pipewire, wireplumber, ollama…; killing gnome-shell or Xwayland…; an `apt-get -s` that removes `gnome-shell`/`sudo`/the running kernel…; sudoers/PAM; DEMASCAS's own folders.
- **Running:**
  - vitals baseline (`vitals.py`: network, DNS, speakers, mic, Bluetooth, display + monitor count, session, input devices, disk, failed units, Ollama, DEMASCAS voice);
  - a **revert timer outside DEMASCAS**: `systemd-run --user --on-active=90 … undo.sh --timer`, with `AccuracySec=1s`. If DEMASCAS crashes before confirming, the change is undone anyway;
  - checks at +3 s and +30 s. A regression (a vital that was OK and isn't) → undo at once and say so; still fine → kept, timer cancelled (`keep` flag).
  - Things broken at baseline (no mic) never count.
- **Root:** `rootwrap.py` writes `~/.demascas/changes/<id>/apply.sh` and types `sudo bash …/apply.sh` into a terminal. The script:
  - shows what it will do;
  - copies itself and its undo into root-owned `/var/lib/demascas/changes/<id>/` (0700);
  - runs pre-flight (≥ 2 GB free; battery ≥ 30 % or AC for packages; no dpkg lock);
  - backs up touched files as root;
  - takes a **Timeshift snapshot** before big changes (upgrades, kernels, drivers, `/boot`, GRUB, fstab);
  - runs the command;
  - post-checks (`findmnt --verify`, `visudo -c`, `bash -n` on GRUB) and undoes on failure;
  - arms a 180 s root revert timer, which reads the user-side `keep` flag;
  - writes `result/exit_code`. A watcher thread then checks the vitals and keeps it, or lets it revert.
- **Snapshots:**
  - one-time setup: `sudo ./scripts/setup_timeshift.sh` (rsync, `/home` and Ollama models excluded, no schedules);
  - the last 3 DEMASCAS snapshots are kept;
  - with < 30 GB free there's no snapshot, and the change is treated as irreversible.
- **Everyday actions** (`records.py`):
  - tabs closed by Ctrl+W in Brave / `browser_close_tab` / `close_duplicate_tabs` → undo reopens the URLs over CDP;
  - `delete_file` → Trash (undo moves it back; no hard-delete fallback, it moves into the change folder instead);
  - `create_file`/`create_folder` → undo trashes it;
  - `quit_application` → Ctrl+Q first (the app can ask to save), SIGTERM only if ignored, never SIGKILL; undo = `gtk-launch`.
- **Voice** (PATH 0.35, `text.rs::undo_command`):
  - "undo that" undoes DEMASCAS's last change if it was within 10 min; otherwise it presses the app's Ctrl+Z (`NOTHING_RECENT`);
  - "undo what you did", "undo the plan", "undo everything since 3 pm", "what did you change today";
  - tools: `undo_change`, `list_changes`, `undo_since`, `undo_plan`, `keep_change`;
  - a plan that stops part-way says "It changed N things; say 'undo the plan'".
- **Aftercare and crash recovery** (tool-server thread, `guard.start_background`):
  - for 10 min after a kept change, a vital that breaks → "X stopped working right after I changed Y. Undo it?"; no answer in 60 s on a critical vital (network, display, sound, mic, session, input) → undone;
  - at startup, changes left `applying`/`watching` are undone or kept;
  - changes are pruned after 30 days, and removed files go to the Trash then.
- **Without DEMASCAS:** `./scripts/demascas_undo.sh list | last | <id> | since 15:00`.
- **Environment:** system commands run with `core/utils.py::system_env()`: `/usr/bin` first; conda/ROS `PATH` entries, `LD_LIBRARY_PATH` and `GSETTINGS_SCHEMA_DIR` dropped. Anaconda's own `gsettings` has no dconf backend and silently writes to `~/.config/glib-2.0/settings/keyfile`, so desktop settings looked changed but weren't.
- **Tests:**
  - offline: `../venv/bin/python scripts/safety_check.py` (recipes, protection, regressions, root wrapper run in a scratch dir, crash recovery, plan undo order, aftercare, pruning);
  - live: `scripts/safety_eval.py` (settings, files, dead-man's switch, app relaunch, tabs; `--disruptive` adds Wi-Fi off → auto-revert).

## Doctor 2.0 — notice everything, fix down to the kernel, ready for rare days (`core/doctor/`)

- **Root helper (`scripts/rootd/demascas_rootd.py`, installed by `sudo ./scripts/install_rootd.sh`)**: a root
  service on `/run/demascas-rootd.sock`, one uid only (SO_PEERCRED), run from a root-owned copy in
  `/usr/local/lib/demascas/`. Typed ops only — `write_conf` (demascas-* files in modprobe.d / udev rules /
  sysctl.d / unit drop-ins), `remove_conf`, `sysctl`, `module`, `rfkill`, `restart_unit`, `write_sysfs`,
  `udev_trigger`. **Validators are the security boundary**: no `install` lines, no `RUN/PROGRAM/IMPORT` or
  `ENV{SYSTEMD_WANTS}`/`OWNER` in udev, and udev rules that grant access (MODE/GROUP/uaccess) must name one device (idVendor) in a harmless subsystem — never disks, /dev/mem, uinput, kvm; no o+w; only groups like dialout/plugdev/video (a rule giving the user the raw disk = root without a password), allow-listed sysctl keys (never core_pattern/modprobe/usermodehelper), drop-ins
  limited to Restart/timeouts/limits, essential modules and session units refused. Each op is backed up and has a
  180 s dead-man's switch (rootd undoes it unless `keep`). `core/safety/rootd_client.py` wraps it in the usual
  journal + vitals ("undo that" works through `rootd_cli.py undo`). Edit the validators in ONE place
  (demascas_rootd.py); `policy.validate_op` imports them; re-run install_rootd.sh after changing it.
- **Policy (`policy.py`)**: noop / refused / auto / auto_root / ask / ask_reboot / manual. `auto_root` only with
  rootd up AND a Timeshift snapshot ≤ 7 days AND `config.json → doctor.autonomy` = "auto_root" (default).
  Unproven guesses are never automatic. `classify_fix` delegates here.
- **Sentinel (`sentinel.py`, started by the tool server; off under NO_UI)**: `udevadm monitor`, `journalctl -f`
  (≥ warning), `nmcli monitor`, `gdbus monitor` (BlueZ), `upower --monitor-detail` → `doctor/events.db`. Kernel
  stack-trace frames, UFW blocks, NVIDIA VRAM-full messages and shell chatter are dropped (tested on 400 real
  lines → 190 events). Triage: new error/critical with a known part, ≤ 1 per part per 30 min, ≤ 6/day, only
  when the model slot is free → `troubleshoot(origin="sentinel")`. `correlate()` = apt history + change journal +
  plug events before an event.
- **Devices (`devices.py`)**: identify from sysfs (never glob `**` in /sys — symlink loops hung it), class
  (android, iphone, storage, serial, camera, audio, printer, tether, input, bluetooth), health = a driver that
  should bind but didn't + the device showing up where it should + plug-time kernel errors. Broken plug →
  `device:<class>` investigation; phone/drive → offer (two no's mute). `devices.json` remembers devices.
  `everyday.py`: phone photo import (copy only), USB scan, nearby computers, one-file share link.
- **Fix ladder (`investigate.py`)**: L1 9B → **L2** `escalate()` (lease.upgrade to the big/`reason` role,
  +900 s, 3000-token thinking budget) → L3 web → **L4** written fixes `{"write": {path, content}}` validated by
  rootd's validators (+ `udevadm verify`), one repair try, then auto_root / ask; `{"kernel_param": ...}` → a
  one-boot test plan → L6 unsolved: `doctor/upstream/*.md` bug-report draft + `retry.json` (re-investigated once
  after a matching apt update, from the 10-min watch).
- **Kernel (`kernel.py`)**: one-boot param test = `/etc/grub.d/41_demascas_test` (built with GRUB's own
  `prepare_grub_to_access_device`) + `grub-reboot demascas-test`. Safe here because /boot is a plain ext4
  partition (GRUB can clear next_entry); root is LUKS+LVM, Windows dual-boot untouched. `after_boot()` at start →
  keep (`/etc/default/grub.d/demascas.cfg`) or remove, via `doctor_fix kernel_keep|kernel_remove|kernel_test`.
  `build_module` builds in the sandbox; `dkms_plan` (MOK key enrolled); `kernel_build_plan` (extra kernel,
  sbsign, one-boot test; refused if it would cut into the 50 GB floor). `new_kernel_ready()` = don't reboot yet.
- **Prepare (`prepare.py`)**: hardware profile → watches + doc topics; rescue kit ≤ 5 GB (`~/.demascas/rescue/`:
  working kernel + NVIDIA .debs, this hardware's firmware, offline docs, config backups, Recovery guide.html also
  in ~/Documents/DEMASCAS); weekly `readiness()` → `doctor/readiness.md`; `startup()` playbooks.
- **Deep checks (`deep.py`)**: DKMS built for every installed kernel (critical — "don't reboot" — only for nvidia/zfs/amdgpu/evdi; another module is a warning: its device falls back to the stock driver), kernel taint, unclean last shutdown, GPU
  throttling, I/O pressure.
- **Tools**: whats_connected, device_status, watch_report, readiness_report, prepare_rescue_kit,
  phone_import_photos, scan_usb_drive, nearby_computers, send_to_device (router category `devices`).

## Specialists — borrow a bigger brain, hand the result back (`core/specialists/`, `skills/`)

The everyday 4B is good with tools but weak at hard thinking and design. A specialist job loads a much
stronger model, has it produce the work as *code* (a python-pptx script, SVG/HTML, SKiDL, Verilog,
OpenSCAD…), checks the output with real tools, feeds the problems back, stores the result, unloads the
model and lets the 4B deliver it. There is no good downloadable "PCB model" or "slides model": correctness
comes from the checks, not from trusting the model.

- **Voice (PATH 0.55, `text.rs::specialist_command`, no LLM routing):** "make a presentation about …",
  "design a poster / PCB / circuit for …", "write verilog for …", "draw a flowchart of …", "3D model a …",
  "write a report/essay on …", "analyze this spreadsheet sales.csv", "think hard about …", "prove that …" ·
  "how's the thinking going" · "stop thinking" · "show me the working" · "do the next steps" ·
  "what skills do you have" · "how much space do your skills use" · "are you sure?" / "think harder"
  (re-checks the last answer with the `reason` pack). The tool loop can call `ask_specialist` too (router
  category `specialist`, pinned by `_SPECIALIST`).
- **The slot (`slot.py`)** — one big model at a time:
  - tiers: big = `qwen3.6:35b-a3b` (MoE, 22.6 GB, 3B active; vision + thinking; `DEMASCAS_BIG_MODEL` or
    `config.json → specialists.big_model` override) → mid = `TROUBLE_MODEL` (9B);
  - **fit, measured here:** Ollama puts ~6 GB on the GPU and memory-maps the rest; mapped weights are page
    cache, which the kernel gives back to apps. So the rule is: KV + buffers (1.5 GB) must leave 3 GB free,
    and `MemAvailable` must hold ~80 % of the mapped part, otherwise it falls back to the 9B and says so.
    It runs at ~25 tok/s, loads in ~35 s, and the desktop stayed at ≤ 22 ms probe latency;
  - unloads the 4B first (`keep_alive: 0`) and unloads the specialist after (`core/llm.py::unload`,
    `rewarm_text_model`); `num_thread` = cores − 2; `num_ctx` 32768 (a reload is expected anyway);
  - **watchdog** every 2 s while a call streams: `MemAvailable` < 1.5 GB, or heavy swap-in *while* RAM < 4 GB
    → close the stream (Ollama stops) and unload → `MemoryPressure` ("to keep your computer responsive").
    Swap-in with plenty of RAM free is just old pages coming back, not thrashing (that false alarm was real);
  - **urgent jobs first:** the troubleshooter takes the slot too (`investigate._job`, tier mid);
    `self:*` investigations are urgent — the specialist's in-flight call is preempted, it yields, then
    redoes the call;
  - **busy gate:** `GET /model_slot` → `{busy, owner, skill, model, eta, speech}`. Before PATH 2/2.5/4/3
    the daemon calls `bridge.slot_busy_speech()` and says it instead of queueing behind a multi-minute job.
    Everything above it (shortcuts, media, apps, undo, specialist status) still works.
- **Skill packs** (`skills/<name>/pack.json` + `prompt.md`; a new skill is a folder, see `packs.py` for the
  schema): `reason`, `math` (answer kind: 2 independent solutions + a sandboxed `check.py`; must agree, or a
  judge decides; confidence high/medium/low), `code` (tests must print ALL TESTS PASSED), `slides`
  (python-pptx → LibreOffice render → layout checks + vision review), `poster` (HTML/SVG → Chromium,
  scripts stripped, network blocked), `document` (HTML → A4 PDF + DOCX), `diagram` (Graphviz), `data`
  (pandas/matplotlib on a copy of your file), `pcb` (SKiDL → netlist + BOM, ERC; layout/routing stays manual
  in KiCad), `verilog` (iverilog testbench + yosys synth, no latches), `cad3d` (OpenSCAD → manifold STL).
- **Checks** (`verify.py`, code decides): hard `problems` block "done"; `soft` suggestions (vision review,
  word counts, contrast) only feed the next round. Slides: PDF text off the page / overlapping, fonts < 14 pt,
  empty slides, non-wrapping boxes wider than their box (LibreOffice wraps them, PowerPoint doesn't).
- **Rounds** (`runner.py`): `max_rounds` design rounds plus up to 2 extra when the build just crashes; the
  best round wins; a crash feedback says "that name doesn't exist — use the API in your instructions"
  (the 35B guessed python-pptx names: `remove_paragraph`, `MSO_SHAPE.LINE` → API notes in
  `skills/slides/prompt.md`). Never claims done: checks still failing → draft with the reason;
  nothing built → failed. Speech uses `speakable()` (no tracebacks or paths).
- **Sandbox** (`sandbox.py`): model-written code runs in `bwrap` — system read-only, `/home` and `/tmp`
  and `/run` empty (no X11/Wayland/D-Bus/systemd sockets), no network, only the job folder writable
  (+ the venv and anaconda read-only), CPU/memory rlimits. `$PY` = DEMASCAS's Python.
- **Store and hand-off:** `~/.demascas/specialists/<id>/` (brief.md, rounds/N/{reply.md, checks.json,
  work/}, result.json, report.md) + a `save_memory` line. Delivered to `~/Documents/DEMASCAS/<Pack>/<slug>-<time>/`
  (`DEMASCAS_SPECIALIST_OUT` in tests), journaled with `records.file_created` (so "undo that" trashes it),
  announced with `pending_tool: open_file`. Next steps (`NEXT_STEPS` block) → "do the next steps" →
  `specialist_next_steps` → a `Source::Specialist(job_id)` plan through the planner + failsafes.
  Follow-ups ("change slide 3 of that deck") start from the last job's files.
- **Disk budget** (`budget.py`, `config.json → specialists: {disk_budget_gb: 30, keep_free_gb: 50}`): a pack's
  tools install on first use after a yes (`install_skill`: pip into the venv via `guard.apply`, apt via the
  root wrapper — journaled, undoable; `remove_skill` undoes them). Nothing installs if it would go over the
  budget or leave < 50 GB free. `remove_big_model` asks first.
- **Tests:** offline `../venv/bin/python scripts/specialist_check.py` (fake Ollama + meminfo; real sandbox,
  LibreOffice and Chromium renders) · live `scripts/specialist_eval.py [math reason code slides poster …]`
  (scratch output) · `scripts/specialist_bench.py` (20 easy + 30 hard known-answer problems, answers
  brute-forced; `--set hard --n 15`, `--only`, `--max-tokens`; records tokens and tok/s; `--save` sets the
  big model; a hard problem takes 3–15 min, so run it detached) · `cargo test` (`specialist_commands`).

## Media and TTS

- **Media (PATH 0.3, `text.rs::media_command`):** "pause / resume / next song / previous" → `actuators/media.py` (MPRIS over `gdbus`, works for YouTube in Brave; no playerctl needed). "play <song>" → YouTube search + play first result.
- **TTS interrupt:** barge-in bumps an epoch; playback stops at the next 20 ms chunk. Never `Pa_AbortStream` from another thread — it can leave the worker stuck in `Pa_WriteStream` and TTS silent for the rest of the session. Check: `cargo run --release --example tts_interrupt_check` (speaks aloud).
- **Audio device:** the daemon sets `ALSA_PLUGIN_DIR` to the system ALSA plugins so PortAudio sees the `pipewire` device (the bundled ALSA in `local_portaudio` doesn't have it).
- **Routing guards:** the fast path re-routes to the tool path when it says "Let me handle that"; URLs open only on an explicit open instruction; keyboard shortcuts don't fire inside long sentences; tab/media requests are checked before shortcuts.

## Configuration

All tuning knobs live in `daemon-rs/src/config.rs`:
- LLM endpoints (`LLM_TEXT_URL`…), model names, context windows
- Audio: sample rate, VAD threshold, silence duration
- STT/wake: whisper model + language, keyword spotter keywords + threshold, Silero VAD silence
- TTS: Kokoro voice, language, speed, threads, fallback voice
- Conversation: max history turns, tool depth

After changing config, rebuild: `./scripts/build.sh` (or `cd daemon-rs && cargo build --release`)

## Persistent Storage (~/.demascas/)

| File/Dir | Purpose |
|----------|---------|
| `memory/` | ChromaDB vectors (episodes, knowledge) |
| `user_profile.json` | Learned preferences |
| `people.json` | People graph (≤100 contacts) |
| `web_memory.json` | Per-domain web memory |
| `vlm_endpoint.txt` | VLM endpoint cache |
| `config.json` | API keys (Google CSE, etc.), `"observe"` switches |
| `activity.db` | What the observer recorded (focus, shell, files) |
| `routines.json` | Learned routines, approvals, mutes |
| `logs/` | `daemon.log`, `tools.log` (timestamped by `run.sh`, read by the troubleshooter) |
| `daemon_state.json` | The daemon's live state (TTS, mic, tool server), every 2 s |
| `doctor/` | System-check reports, investigations, `cases.json` (proven fixes), `bugs/` |
| `changes/` | The failsafe change journal: `<id>/change.json`, `undo.sh`, backups (root ones in `/var/lib/demascas/changes/`) |
| `specialists/` | Specialist jobs: brief, every round, `result.json`, `report.md`; `installs.json` (what each skill installed) |
| `~/Documents/DEMASCAS/` | What specialists delivered (Slides/, Posters/, Circuits/…) — never pruned; `Recovery guide.html` |
| `doctor/events.db` | Everything the sentinel noticed (30 days); `devices.json` (devices seen) |
| `doctor/{retry.json,upstream/,kernel_test.json,hardware.json,readiness.md}` | Unsolved problems to retry, bug-report drafts, the one-boot kernel test, hardware profile, weekly drill |
| `rescue/` | The rescue kit (≤ 5 GB) |
| `/var/lib/demascas/rootd/` | Root helper change records (root-only) |

## RAM Budget (varies by model)

| Component | RAM |
|-----------|-----|
| Ollama `qwen3.5:9b` (default; text + vision, 12k context) | ~6.7 GB VRAM (other models: ~6-18 GB) |
| whisper small-q5_1 + VAD + wake spotter | ~410MB |
| Kokoro TTS v1.0 (fp32; int8 ~340MB) | ~755MB |
| ChromaDB + Python server | ~110MB |
| **Total** | **~3-20GB** (depends on LLM choice) |

## Troubleshooting

### Linux (Arch)

| Problem | Solution |
|---------|----------|
| Build fails | Run `./scripts/build_linux_arch.sh` with sudo (installs deps) |
| TTS sounds robotic (espeak) | Startup log says `PA output open: Invalid sample rate` → the output device rejects 24 kHz; check `pipewire`/`default` appear in `daemon-rs/models/sherpa-onnx/bin/sherpa-onnx-pa-devs` |
| TTS silent | Install espeak-ng: `sudo pacman -S espeak-ng` |
| UI automation fails | GNOME: `sensors/gnome_bridge.py` runs under `/usr/bin/python3` and needs `python3-gi gir1.2-atspi-2.0 python3-dbus gstreamer1.0-pipewire` (Ubuntu) / `python-gobject at-spi2-core python-dbus gst-plugin-pipewire` (Arch). Other X11 desktops: `xdotool xclip` |
| Screenshots / vision fail | GNOME captures via Mutter ScreenCast (no prompt). VLM: `ollama pull qwen3.5:9b` (or set `DEMASCAS_VLM_MODEL`) |
| First reply after a pause is slow | Ollama reloaded the model: something sent a different `num_ctx` (all calls must use `LLM_CTX` / `NUM_CTX`) or `keep_alive` expired — `journalctl -u ollama \| grep "loading model"` |
| Browser automation fails | Run: `playwright install chromium` |
| "I can't see your browser" (assignment mode) | Run `./scripts/enable_brave_debugging.sh`, quit Brave completely, reopen it; check `curl -s 127.0.0.1:9222/json/version`. While Brave runs this way, any local program can control it |
| Gmail tools say "not signed in" | Sign in once in the DEMASCAS browser window (profile kept in `~/.demascas/browser_profile`), or start Brave with `--remote-debugging-port=9222` to drive your own browser |
| Test all tools | `../venv/bin/python scripts/tool_check_linux.py --live` (`DEMASCAS_TOOL_PORT=5099` runs a second tool server to test against via `DEMASCAS_TOOL_SERVER`) |
| No mic input / "I can't hear you: no microphone is connected" | The daemon checks `wpctl inspect @DEFAULT_AUDIO_SOURCE@`: with no mic, PipeWire hands it the speakers' monitor. This HP OMEN's built-in mic sits on the AMD ACP (no Linux driver), so use the Bluetooth headset in its hands-free profile, a USB mic or a jack mic. `bluetoothctl show` → "No default controller" with "hci0: … tx timeout / Resetting usb device" in `journalctl -k` = hung Realtek BT chip: `sudo ./scripts/fix_bluetooth.sh`, else a full power-off |
| Accessibility denied | Enable AT-SPI2: ensure `at-spi2-core` is installed |
