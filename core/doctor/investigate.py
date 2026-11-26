"""
The troubleshooter: "X isn't working — find out why and fix it".

Works the way a careful engineer does, with the rules enforced by code rather
than left to the model:

  1. symptom    → which part of the system (probes.classify) and a reproducer:
                  a check that shows the problem now and must pass once fixed
  2. evidence   → curated read-only probes for that part, logs grouped by signature,
                  the system check's findings, recent package changes, a case that worked before
                  (matched by words, error signatures or this hardware), leads from earlier research,
                  the hardware map (which driver holds each device and what it provides) and — when a
                  device's driver provides nothing — the official source of the drivers that could take it
                  (id tables, revision checks, DMI quirk lists, upstream commits)
  3. theories   → the model keeps 2-4 competing hypotheses; every quote it cites
                  must really be in the evidence (else the hypothesis is dropped);
                  each test it asks for must be a read-only command
  4. online     → a driver gap, stuck after 3 rounds or an unknown error: multi-hop research
                  (core/research_deep.py: many engines, every answer/comment/patch, links followed,
                  findings checked against their pages and ranked by how well they apply here);
                  web text can suggest a cause but only local evidence proves it
  5. fix        → steps classified by code: reversible ones run on their own,
                  everything else is one approval (a Source::Doctor plan) — down to the driver:
                  an official kernel commit applied, or DEMASCAS's own small patch to the official
                  source, compiled in the sandbox, installed with DKMS (exact undo in the journal)
  6. verify     → the reproducer again; failure rolls back and refutes the theory
  7. remember   → only fixes that were proven are saved (cases.py)
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from actuators.shell import classify_command
from core import announcements
from core.doctor import cases, policy, probes, selfcheck
from core.utils import data_dir

MAX_ROUNDS = 6
MAX_TESTS = 20
TESTS_PER_ROUND = 3
MAX_WEB = 2                # research runs (each one is multi-hop: research_deep)
MAX_FIX_ATTEMPTS = 3
TIME_BUDGET = 240          # seconds of investigating (fix attempts get their own time)
ESCALATED_BUDGET = 900     # more time once the bigger model takes over (it thinks slower, and deeper)
ESCALATED_ROUNDS = 4
BIG_THINK = 3000           # thinking budget (tokens) per call for the bigger model
MID_THINK = 1200           # …and for the quick (9B) one
EVIDENCE_CHARS = 22000     # what fits next to the prompt in the model's 12k-token window
MIN_QUOTE = 8
SOLVED_CONFIDENCE = 0.8
RIVAL_MAX = 0.4
GUESS_CONFIDENCE = 0.6
TRIAL_CONFIDENCE = 0.7     # a best guess may be *tried* when its fix is reversible and a failing check can judge it
SELF_REPEAT = 3600         # the same self-failure is investigated at most once an hour

# What a fix may do on its own is decided in one place: core/doctor/policy.py
_AUTO = policy.AUTO
_DAEMON_ACTION = policy.DAEMON_ACTION


def classify_fix(command: str) -> str:
    """'auto' (reversible, runs on its own), 'auto_root' (through demascas-rootd), 'ask', 'ask_reboot',
    'refused', 'noop' (only looks) or 'manual' — see core/doctor/policy.py."""
    return policy.decide(command, unit_exists=_user_unit_exists).kind


def _user_unit_exists(unit: str) -> bool:
    import subprocess
    try:
        return subprocess.run(["systemctl", "--user", "cat", unit], capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _guarded_change(cmd: str) -> tuple[str, str]:
    """Run one fix step inside the failsafe (core/safety/guard.py): undo recorded, revert
    timer armed, vitals checked — and nothing it couldn't undo ("troubleshooter" origin)."""
    from core.safety import guard
    res = guard.apply(cmd, origin="troubleshooter", why=f"troubleshooter fix: {cmd}")
    return res["text"], res.get("id", "")


def _undo_change(cid: str) -> str:
    from core.safety import guard, journal
    e = journal.load(cid)
    return guard.undo(e, reason="the fix didn't help", speak=False) if e else "no record"


def _root_change(op: dict) -> tuple[str, str]:
    """A safe root fix through demascas-rootd, inside the same failsafe (core/safety/rootd_client.py)."""
    from core.safety import rootd_client
    res = rootd_client.apply(op, origin="troubleshooter", why=f"troubleshooter fix: {rootd_client.describe(op)}")
    return res["text"], res.get("id", "")


CHANGE = _guarded_change   # (swapped for fakes in scripts/troubleshoot_check.py)
ROOT_CHANGE = _root_change
UNDO = _undo_change


def _norm(text: str) -> str:
    """Words and numbers only: a quote still matches when the model re-punctuates JSON
    ('phase: write' for '"phase": "write"') or drops the tree lines of `wpctl status`."""
    text = re.sub(r"\\[ntr]", " ", str(text))      # a quote written with JSON escapes ('163:\\n\\tswitch')
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def _platform() -> str:
    from actuators.howto_agent import _platform as p
    return p()


def _window(symptom: str) -> int:
    """Minutes of logs to read, from how the user described when it started."""
    s = symptom.lower()
    if re.search(r"\b(yesterday|last night)\b", s):
        return 36 * 60
    if re.search(r"\b(today|this morning|since (i )?(booted|started))\b", s):
        return 12 * 60
    if re.search(r"\b(just now|a (few|couple of) minutes|minutes? ago|after a (few|couple of) minutes)\b", s):
        return 30
    return 60


def sanitize_query(text: str) -> str:
    """A web search query that says what went wrong but nothing about who you are (core/research.py)."""
    from core.research import sanitize
    return sanitize(text)


SYSTEM = """You are DEMASCAS's troubleshooter on {platform}. You find the real cause of a computer problem from evidence, like a careful engineer.

Rules:
- Use ONLY the evidence given. Support every hypothesis with "quotes": text copied exactly from an evidence item, with its id (E3). The code checks each quote; a hypothesis whose quotes aren't really in the evidence is thrown away.
- Keep 2-4 competing hypotheses until tests rule them out. Confidence 0.0-1.0, honest.
- A test may also be one of DEMASCAS's own read-only tools, written as tool:<name> {{json args}}: tool:device_status {{"name": "headset"}} (does a connected device work and why not), tool:whats_connected {{}}, tool:list_changes {{}} (what DEMASCAS changed recently), tool:watch_report {{}} (errors noticed today).
- To learn more, give a hypothesis a "test": ONE read-only shell command that only looks (wpctl status / inspect, journalctl, systemctl status, cat, ls, grep, ip, nmcli -t, gsettings get, ps, pgrep). Commands that change things are refused. Programs that aren't installed fail — use what the evidence shows exists. Never repeat a test that was already run.
- Items marked [web] come from the internet: they suggest causes, they don't prove them. Proof is local evidence.
- Items marked [source] are the official source code of drivers, read for THIS device (id tables, revision checks, quirk lists): they explain how a driver treats this hardware and can support a cause next to local evidence.
- Items marked [memory] are leads from earlier research on this computer — check them like web items.
- In a hardware map, a line starting with !! is a device whose driver provides nothing usable (or that has no driver): when the problem is that hardware, the driver choice itself may be the cause — compare the [source] items.
- "solved": true only when one hypothesis is clearly right (confidence >= 0.8, quotes from at least two different evidence items — local ones, or a local one plus a [source] item) and the others are ruled out. Name it in "winner".
- Quotes are copied text: no \\n escapes; for text over several lines quote one line, or give several short quotes.
- "need_web": true with "web_query" (the exact error message, without names, paths or numbers) when the evidence shows an error you can't explain.
{extra}
Reply with JSON only:
{{"hypotheses":[{{"id":"H1","cause":"...","confidence":0.5,"quotes":[{{"E":"E2","text":"..."}}],"test":"..."}}],"solved":false,"winner":"","need_web":false,"web_query":""{rep_field}}}"""

SELF_NOTE = """- DEMASCAS is the voice assistant on this computer: a Rust daemon (microphone → wake word → whisper speech-to-text → language model → Kokoro text-to-speech → speakers) and a Python tool server. Its logs (daemon.log, tools.log) and state file are in the evidence.
- DEMASCAS can repair itself with these fix actions: {actions}."""

# Commands that are known to work here, so the model doesn't invent syntax
FIX_HINTS = {
    "audio": ["unmute the speakers: wpctl set-mute @DEFAULT_AUDIO_SINK@ 0",
              "set the volume: wpctl set-volume @DEFAULT_AUDIO_SINK@ 0.6",
              "choose the output: wpctl set-default <sink id from wpctl status>",
              "restart the sound system: systemctl --user restart wireplumber"],
    "mic": ["choose the input: wpctl set-default <source id from wpctl status>",
            "unmute the mic: wpctl set-mute @DEFAULT_AUDIO_SOURCE@ 0",
            "a headset mic needs its hands-free profile: wpctl set-profile <device id> <profile index from wpctl inspect>",
            "only if the hardware map shows NO microphone hardware at all → a manual step: connect a headset or a USB/jack mic"],
    "bluetooth": ["turn the adapter on: bluetoothctl power on", "connect a device: bluetoothctl connect <MAC>",
                  "restart the service: sudo systemctl restart bluetooth",
                  f"a hung Realtek chip (tx timeout / Resetting usb device): sudo {os.path.join(probes.ROOT, 'scripts', 'fix_bluetooth.sh')}"],
    "network": ["Wi-Fi on: nmcli radio wifi on", "reconnect: nmcli connection up <name>",
                "restart networking: sudo systemctl restart NetworkManager"],
    "self:tts": ["rebuild my voice output: demascas:reset_tts"],
    "self:stt": ["reopen my microphone input: demascas:reopen_mic", "choose the input: wpctl set-default <source id>"],
    "self:llm": ["reload my model: demascas:reload_llm", "restart Ollama: sudo systemctl restart ollama"],
    "any": ["a desktop setting: gsettings set <schema> <key> <value>",
            "a user service: systemctl --user restart <unit>  (and systemctl --user reset-failed <unit>)",
            "a system service: sudo systemctl restart <unit>", "a package: sudo apt install <package>"],
}


# System-check findings that no command fixes, and what to tell the user instead
MANUAL_FIXES = {
    "no_microphone": "Connect a headset (a Bluetooth one in its hands-free profile) or plug in a USB or jack microphone.",
}
# …but only when there is no hardware it could be fixed on: a driver gap means the fix is a driver, not a cable


def canon_fix(cmd: str, subsystem: str) -> str:
    """Repair the usual small mistakes in a proposed command."""
    target = "@DEFAULT_AUDIO_SOURCE@" if subsystem in ("mic", "self:stt") else "@DEFAULT_AUDIO_SINK@"
    cmd = re.sub(r"^(wpctl set-(?:mute|volume)) @(?=\s)", rf"\1 {target}", cmd.strip())
    cmd = re.sub(r"^(wpctl set-mute \S+) (false|off|no)$", r"\1 0", cmd)
    cmd = re.sub(r"^(wpctl set-mute \S+) (true|on|yes)$", r"\1 1", cmd)
    cmd = re.sub(r"^demascas[ .]", "demascas:", cmd)
    return cmd


FIX_PROMPT = """The cause has been found:
{cause}
Supported by:
{quotes}

Propose the smallest fix for THIS machine ({platform}; audio is PipeWire — use wpctl, not pactl; systemctl --user for user services; sudo only for system changes).
Commands that work here (fill in the <…> from the evidence):
{hints}
{builtin}{self_actions}
Rules:
- "steps": [{{"command": "...", "why": "...", "rollback": "command that undoes it, or empty"}}] — real commands, one action each. A step a person must do (plug in, press a button, log in) is {{"manual": "what to do"}}.
- If the cause is a bug in DEMASCAS's own program code that no setting or restart can fix, set "code_bug": true and give no steps.
- Only what fixes THIS cause. Don't change anything else (no volume changes, restarts or clean-ups "while you're at it"). Order steps from least to most disruptive: they run one at a time and stop as soon as the problem is gone.
- A fix that needs a config file is {{"write": {{"path": "...", "content": "..."}}, "why": "..."}} — only these places, file names starting with demascas-: /etc/udev/rules.d/NN-demascas-<name>.rules (match keys + MODE/GROUP/OWNER/TAG/SYMLINK/ENV/power ATTRs; never RUN or PROGRAM), /etc/modprobe.d/demascas-<name>.conf (options / blacklist / softdep lines), /etc/sysctl.d/NN-demascas-<name>.conf, /etc/systemd/system/<unit>.d/demascas.conf (Restart=, timeouts, limits).
- A fix that needs a kernel parameter (e.g. turning off a driver's power saving) is {{"kernel_param": "name=value", "why": "..."}} — it is tested for one boot first, never made permanent blindly.
- "why": a short phrase for speech, like "unmute the speakers".
- "summary": one short spoken sentence: what is wrong and what you will do.
{driver}{rep_ask}
Reply with JSON only: {{"steps":[...],"code_bug":false,"summary":"..."{rep_field}}}"""

FIX_FILE_RULES = ("udev: match keys + MODE/GROUP/OWNER/TAG/SYMLINK/ENV/ATTR{power/...} only, no RUN/PROGRAM/IMPORT, "
                  "every value quoted; modprobe.d: options/blacklist/softdep lines; sysctl.d: vm./net./fs.inotify keys; "
                  "drop-ins: [Service] Restart/RestartSec/Timeout*/limits, [Unit] After/Before; file names demascas-*")

DRIVER_FIX = """DRIVER-LEVEL FIXES (this problem involves a device whose driver provides nothing):
{devices}
- An OFFICIAL kernel fix found in the evidence: {{"upstream_patch": {{"url": "<a git.kernel.org / lore.kernel.org / patchwork.kernel.org / github.com/torvalds/linux/commit URL that appears in the evidence>", "module": "<the driver it changes>", "device": "<PCI address>", "blacklist": ["<the driver that holds the device now>"]}}, "why": "..."}}
- Otherwise a change to the official driver source: {{"driver_patch": {{"module": "<the in-tree driver that should drive the device>", "goal": "<the exact change, e.g. accept PCI revision 0xNN in the probe; add board XXXX to the DMI quirk table that enables the digital microphone>", "device": "<PCI address>", "blacklist": ["<the driver that holds the device now>"]}}, "why": "..."}}
  DEMASCAS downloads the official source for this kernel, makes the smallest change, compiles it in a sandbox and installs it with DKMS only after the user agrees. Other people's repositories are never installed: describe the change they make in "goal" instead.
"""

REP_ASK = ('- "reproducer": a read-only command plus a condition that shows the problem NOW and will pass once it is '
           'fixed: {"command": "...", "ok_if": {"contains": "..."} or {"absent": "..."} or {"regex": "..."}}.')
REP_FIELD = ',"reproducer":{"command":"...","ok_if":{"contains":"..."}}'


_lease = {"now": None}   # the model slot this investigation holds (core/specialists/slot.py)


def llm_call(system: str, user: str, think="low") -> dict | None:
    """One JSON answer from the troubleshooting model. Thinking first; if that fails or runs
    out of room (Ollama's thinking can run long), once more without thinking."""
    from core.llm import TROUBLE_MODEL, chat, json_from
    for attempt, mode in enumerate((think, False)):
        try:
            lease = _lease["now"]
            if lease is not None:
                big = lease.tier == "big"
                # a thinking budget: past it the model answers from its notes (an unbounded think could use the
                # whole reply and return nothing — it did, 2026-11-24)
                text = lease.chat(system, user, think=((BIG_THINK if big else MID_THINK) if mode else False), json_mode=True,
                                  max_tokens=(6000 if big else 2500) if mode else 1200, temperature=0.2,
                                  timeout=600 if big else 180)
            else:
                text = chat(TROUBLE_MODEL, system, user, max_tokens=2500 if mode else 1200, temperature=0.2,
                            timeout=180, think=mode, json_mode=True, keep_alive="5m")
        except Exception as e:
            print(f"[🩺 TROUBLE] model call failed ({'thinking' if mode else 'no thinking'}): {e}")
            continue
        data = json_from(text)
        if isinstance(data, dict):
            return data
        print(f"[🩺 TROUBLE] no JSON in the reply ({len(text)} chars) — retrying")
    return None


# ── the other ways of finding a cause (module-level so tests can swap them) ──

BUILT_IN = re.compile(r"built-?in|internal|integrated|laptop'?s (own )?(mic|microphone|speaker|camera)|on-?board", re.I)


def deep_research(question: str, **kw) -> dict:
    from core import research_deep
    return research_deep.investigate(question, **kw)


def hardware_map(area: str) -> tuple[str, list[dict]]:
    from core.doctor import hwmap
    return hwmap.map_text(area), hwmap.driver_gaps(area=area)


def driver_source_text(module: str, gap: dict, machine: dict) -> tuple[str, dict]:
    from core.doctor import hwmap, kernel
    d = hwmap.dmi()
    verdict: dict = {}
    text = kernel.driver_accepts(module, gap, board=d.get("board_name", ""), model=d.get("product_name", ""),
                                 verdict=verdict)
    return text, verdict


def rank_candidates(gap: dict) -> list[str]:
    """The other drivers most likely meant for this device: closest in name to the one holding it."""
    import difflib
    held = gap.get("driver", "").replace("-", "_")
    return sorted(gap.get("candidates") or [],
                  key=lambda c: -difflib.SequenceMatcher(None, c.replace("-", "_"), held).ratio())


def recall_leads(what: str) -> list[str]:
    from core import knowledge
    return [f for f in knowledge.get_fact(what, top_k=6) if f.startswith("[fix lead]")]


def code_model_call(system: str, user: str) -> str:
    """Driver patches are code: the code model through the slot (the investigation's lease moves to it)."""
    lease = _lease["now"]
    if lease is None:
        from core.llm import TROUBLE_MODEL, chat
        return chat(TROUBLE_MODEL, system, user, max_tokens=6000, temperature=0.1, timeout=600, think=False)
    from core.specialists.slot import role_model
    want = role_model("code")
    if want and lease.model != want:
        try:
            lease.upgrade("big", prefer=want)
        except Exception as e:
            print(f"[🩺 TROUBLE] couldn't switch to the code model: {e}")
    return lease.chat(system, user, think=False, json_mode=False, max_tokens=8000, temperature=0.1, timeout=900)


class Investigation:
    def __init__(self, symptom: str, origin: str = "user", llm=llm_call, runner=probes.run_probe,
                 state=selfcheck.daemon_state, clock=time.time,
                 announce=announcements.push, act=selfcheck.queue_action, settle: float = 3.0,
                 doctor_findings=None, apps: dict | None = None, research=None, hardware=None, driver_source=None,
                 code_llm=None, recall=None):
        self.symptom, self.origin = symptom.strip(), origin
        self.llm, self.runner, self.state, self.clock = llm, runner, state, clock
        self.announce, self.act, self.settle = announce, act, settle
        self.doctor_findings = doctor_findings
        self.id = uuid.uuid4().hex[:8]
        self.subsystem = probes.classify(self.symptom, apps)
        self.evidence: list[dict] = []
        self.tests_run: list[str] = []
        self.refuted: list[str] = []
        self.feedback: list[str] = []
        self.rounds: list[dict] = []
        self.web_used = 0
        self.fix_attempts = 0
        self.log: list[str] = []
        self.outcome = {"state": "running"}
        self.reproducer = dict(probes.REPRODUCERS.get(self.subsystem) or {}) or None
        if self.subsystem == "mic" and BUILT_IN.search(self.symptom):
            self.reproducer = None   # "a mic is the default input" passes with a headset — it can't judge the built-in one
        # more ways to find the cause (each injectable for tests)
        self.research = research or deep_research          # multi-hop web research (core/research_deep.py)
        self.hardware = hardware or hardware_map           # area → (map text, driver gaps)
        self.driver_source = driver_source or driver_source_text
        self.code_llm = code_llm or code_model_call
        self.recall = recall or recall_leads
        self.gaps: list[dict] = []
        self.machine: dict | None = None
        self.fingerprint: list[str] = []
        self.patches: list[dict] = []
        self.leads: list[dict] = []
        self.driver_fix: dict | None = None
        self.verdicts: dict[str, list[dict]] = {}     # device → what each driver's official source says about it
        self.rep_failing = None   # True: the reproducer showed the problem at the start
        self.cancelled = threading.Event()
        self.started = clock()
        self.case = None
        self.findings_by_e: dict[str, dict] = {}
        self.status = "starting"
        self.best = None
        self.max_rounds = MAX_ROUNDS
        self.looks_fine = ""  # the usual check for this part passes right now
        self.escalate_fn = None   # → True when a bigger model took over (set by _job)
        from core import registry
        self.tool_call = lambda name, args: registry.ensure().invoke(name, args)   # read-only tools only
        self.escalated = False
        self.time_budget = TIME_BUDGET

    # ── evidence ──────────────────────────────────────────────────────

    def add(self, source: str, text: str, kind: str = "local", limit: int = probes.MAX_ITEM) -> str:
        eid = f"{ {'web': 'W', 'source': 'S', 'memory': 'M'}.get(kind, 'E') }{sum(e['kind'] == kind for e in self.evidence) + 1}"
        self.evidence.append({"id": eid, "source": source, "text": (text or "(empty)").strip()[:limit],
                              "kind": kind, "round": len(self.rounds)})
        return eid

    def _evidence_text(self) -> str:
        parts, total = [], 0
        for e in reversed(self.evidence):  # newest first when cutting, printed in order
            block = f"{e['id']} [{e['kind']}] {e['source']}\n{e['text']}"
            if total + len(block) > EVIDENCE_CHARS:
                block = block[:max(200, EVIDENCE_CHARS - total)]
            total += len(block)
            parts.append(block)
            if total >= EVIDENCE_CHARS:
                break
        return "\n\n".join(reversed(parts))

    def gather(self) -> None:
        minutes = _window(self.symptom)
        self.status = "collecting evidence"
        items = probes.pack(self.subsystem, minutes)

        def run(p):
            if isinstance(p, tuple):
                label, fn = p
                try:
                    return label, fn()
                except Exception as e:
                    return label, f"(failed: {type(e).__name__}: {e})"
            why = probes.probe_refusal(p)
            if why:
                return None  # not installed here — skip quietly
            try:
                code, out = self.runner(p)
            except ValueError:
                return None
            return f"$ {p}" + (f"  (exit {code})" if code else ""), out or "(no output)"

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(run, items))
        for r in results:
            if r and r[1]:  # an empty result (no log file, no state file) isn't evidence
                self.add(*r)
        for f in self._related_findings():
            eid = self.add(f"system check finding: {f['id']}",
                           f"{f['severity'].upper()}: {f['title']}. {f['detail']}\n{f.get('evidence', '')}"[:1200])
            self.findings_by_e[eid] = f
        if self.reproducer:
            ok, seen = probes.check_reproducer(self.reproducer, self.runner, self.state)
            self.rep_failing = ok is False
            self.add(f"the usual check for this kind of problem ({self.reproducer.get('says', '')}): "
                     f"{'FAILS now' if ok is False else 'passes now — so it is not the problem' if ok else 'could not run'}", seen)
            if not self.rep_failing:
                # It doesn't show this problem, so it can't prove a fix: let the model find a check that does
                if ok:
                    self.looks_fine = self.reproducer.get("says", "")
                self.reproducer = None
        self._hardware()
        self._recall()
        self.case = cases.match(self.subsystem, self.symptom, "\n".join(e["text"] for e in self.evidence),
                                fingerprint=self.fingerprint)
        if self.gaps:
            # a device whose driver provides nothing: research the exact hardware straight away (deep)
            g = self.gaps[0]
            from core.doctor import hwmap
            self.web(hwmap.hardware_query(g, self._thing()), budget="deep")

    def _thing(self) -> str:
        m = re.search(r"(microphone|mic|speakers?|camera|webcam|wi-?fi|bluetooth|touchpad|keyboard|screen|display|sound)",
                      self.symptom, re.I)
        return {"mic": "microphone"}.get(m.group(1).lower(), m.group(1).lower()) if m else "device"

    def _hardware(self) -> None:
        """The hardware map for this part of the system; for a device whose driver provides nothing, what the
        official source of each driver that could take it says about this exact device."""
        from core.doctor import hwmap
        area = hwmap.SUBSYSTEM_AREA.get(self.subsystem)
        if not area:
            return
        try:
            text, gaps = self.hardware(area)
        except Exception as e:
            self.log.append(f"Hardware map failed: {e}")
            return
        self.add(f"hardware and drivers ({area}): which driver runs each device and what it provides", text, limit=4000)
        self.gaps = gaps[:2]
        if not self.gaps:
            return
        from core.research_deep import machine_facts
        self.machine = machine_facts(self.gaps)
        self.fingerprint = [f"{g['id']} rev {g['revision']}" for g in self.gaps] + \
            ([f"board {self.machine['board']}"] if self.machine.get("board") else [])
        jobs = []
        for g in self.gaps:
            for mod in [g["driver"]] + rank_candidates(g)[:2]:
                jobs.append((g, mod))
        self.status = "reading the drivers' source"
        with ThreadPoolExecutor(max_workers=4) as pool:
            texts = list(pool.map(lambda gm: self._source_for(*gm), jobs))
        for (g, mod), text in zip(jobs, texts):
            if isinstance(text, tuple):
                text, verdict = text
                self.verdicts.setdefault(g["addr"], []).append(verdict)
            if text:
                self.add(f"official driver source: how {mod} treats {g['addr']} ({g['id']} rev {g['revision']})",
                         text, kind="source", limit=3500)

    def _source_for(self, gap: dict, module: str) -> str:
        try:
            return self.driver_source(module, gap, self.machine or {})
        except Exception as e:
            return f"(couldn't read the {module} source: {e})"

    def _recall(self) -> None:
        """Leads earlier research saved about this kind of problem (core/research_deep.remember)."""
        try:
            what = " ".join([self.symptom] + [g["name"] for g in self.gaps])
            leads = self.recall(what)
        except Exception:
            leads = []
        if leads:
            self.add("what earlier research on this computer found (leads, not proof)", "\n".join(leads[:5]), kind="memory")

    def _related_findings(self) -> list[dict]:
        findings = self.doctor_findings
        if findings is None:
            try:
                from core.doctor import run_checks
                findings, _ = run_checks("quick", timeout=20)
            except Exception:
                findings = []
        pattern = dict(probes.SUBSYSTEMS).get(self.subsystem.replace("self:stt", "mic").replace("self:tts", "audio"))
        out = []
        for f in findings:
            if f["severity"] == "info":
                continue
            text = f"{f['id']} {f['title']} {f['detail']}"
            if (pattern and pattern.search(text)) or (self.subsystem in ("general", "performance") and f["severity"] == "critical"):
                out.append(f)
        return out[:4]

    # ── the theory loop ──────────────────────────────────────────────

    def _grounded(self, h: dict) -> tuple[list[dict], str]:
        """The quotes that really are in the evidence (re-attributed if the id was wrong)."""
        good, bad = [], []
        for q in h.get("quotes") or []:
            if not isinstance(q, dict):
                continue
            text = _norm(q.get("text", ""))
            if len(text) < MIN_QUOTE or len(text.split()) < 2:
                bad.append(f"too short: {q.get('text')!r}")
                continue
            cited = next((e for e in self.evidence if e["id"] == str(q.get("E", "")).strip()), None)
            hit = cited if cited and text in _norm(cited["text"]) else \
                next((e for e in self.evidence if text in _norm(e["text"])), None)
            if not hit:
                # several fields picked from one item ('phase: write, stuck: true, ok: false'):
                # every fragment must be in that same item
                parts = [_norm(p) for p in re.split(r"[,;\n]|\\n|\.\.\.|…", str(q.get("text", "")))]
                parts = [p for p in parts if len(p.split()) >= 2]
                if len(parts) >= 2:
                    pool = ([cited] if cited else []) + [e for e in self.evidence if e is not cited]
                    hit = next((e for e in pool if all(p in _norm(e["text"]) for p in parts)), None)
            if hit:
                good.append({"E": hit["id"], "text": q.get("text"), "kind": hit["kind"]})
            else:
                bad.append(f"not in the evidence: {str(q.get('text'))[:80]!r}")
        return good, "; ".join(bad)

    def _round_prompt(self) -> str:
        rep = self.reproducer
        lines = [f'Problem: "{self.symptom}" (part of the system: {self.subsystem})']
        if rep:
            lines.append(f"Check for this problem: {rep.get('says') or rep.get('command')} — "
                         f"{'it FAILS now, so the problem is visible' if self.rep_failing else 'it passes right now (the problem may come and go)'}")
        if self.case:
            lines.append(f"A similar problem was fixed before on this computer: cause \"{self.case['cause']}\", "
                         f"fix {[s.get('command') or s.get('manual') for s in self.case.get('steps', [])]}. "
                         "Check whether the evidence shows the same cause — it may not.")
        lines += ["", "Evidence:", self._evidence_text(), ""]
        if self.refuted:
            lines.append("Ruled out (a fix for it didn't help, or a test disproved it):\n- " + "\n- ".join(self.refuted))
        if self.tests_run:
            lines.append("Tests already run: " + "; ".join(self.tests_run))
        if self.feedback:
            lines.append("Problems with your last reply:\n- " + "\n- ".join(self.feedback))
        lines.append(f"Round {len(self.rounds) + 1} of {self.max_rounds}; {MAX_TESTS - len(self.tests_run)} tests left.")
        if not rep:
            lines.append("No automatic check exists for this problem yet: include \"reproducer\" if you can.")
        return "\n".join(lines)

    def _system(self) -> str:
        extra = SELF_NOTE.format(actions=", ".join(f"demascas:{a} ({d})" for a, d in selfcheck.ACTIONS.items())) \
            if self.subsystem.startswith("self:") else ""
        return SYSTEM.format(platform=_platform(), extra=extra, rep_field="" if self.reproducer else REP_FIELD)

    def _accept_reproducer(self, rep) -> None:
        if self.reproducer or not rep:
            return
        why = probes.valid_reproducer(rep)
        if why:
            self.feedback.append(f"reproducer not usable: {why}")
            return
        ok, seen = probes.check_reproducer({**rep, "kind": "command"}, self.runner, self.state)
        if ok is False:  # it must show the problem now, or it proves nothing later
            self.reproducer = {**rep, "kind": "command", "says": rep.get("says") or "the problem is gone"}
            self.rep_failing = True
            self.add(f"the check for this problem: FAILS now", seen)
        else:
            self.feedback.append("your reproducer passes already, so it doesn't show the problem")

    def judge(self, reply: dict) -> tuple[list[dict], dict | None]:
        """Keep grounded hypotheses; return (hypotheses, winner if the stop rule holds)."""
        kept = []
        self.feedback = []
        for h in (reply.get("hypotheses") or [])[:4]:
            if not isinstance(h, dict) or not h.get("cause"):
                continue
            good, bad = self._grounded(h)
            local = [q for q in good if q["kind"] == "local"]
            try:
                conf = max(0.0, min(1.0, float(h.get("confidence", 0))))
            except (TypeError, ValueError):
                conf = 0.0
            hid = str(h.get("id") or f"H{len(kept) + 1}")
            if not local:
                self.feedback.append(f"{hid} dropped — no quote from local evidence" + (f" ({bad})" if bad else ""))
                continue
            if bad:
                self.feedback.append(f"{hid}: some quotes ignored ({bad})")
            kept.append({"id": hid, "cause": str(h["cause"])[:300], "confidence": conf, "quotes": good,
                         "test": str(h.get("test") or "").strip()})
        kept.sort(key=lambda h: -h["confidence"])
        winner = None
        if kept:
            named = str(reply.get("winner") or "")
            top = next((h for h in kept if h["id"] == named), kept[0])
            # two different items: at least one local, the other local or the official source read for THIS device
            # by code ([source] — computed facts, not model or web text)
            local_ids = {q["E"] for q in top["quotes"] if q["kind"] == "local"}
            sources = local_ids | {q["E"] for q in top["quotes"] if q["kind"] == "source"} if local_ids else set()
            rivals = [h for h in kept if h is not top]
            if top["confidence"] >= SOLVED_CONFIDENCE and len(sources) >= 2 and all(h["confidence"] <= RIVAL_MAX for h in rivals):
                winner = top
            elif reply.get("solved"):
                why = []
                if top["confidence"] < SOLVED_CONFIDENCE:
                    why.append(f"confidence {top['confidence']:.2f} < {SOLVED_CONFIDENCE}")
                if len(sources) < 2:
                    why.append("it needs quotes from two different evidence items (local, or a [source] item next to a "
                               "local one) — run a test that confirms it")
                if any(h["confidence"] > RIVAL_MAX for h in rivals):
                    why.append("a rival hypothesis is still above 0.4 — test to rule it out")
                self.feedback.append("not solved yet: " + "; ".join(why))
        return kept, winner

    def run_tests(self, hyps: list[dict]) -> int:
        ran = 0
        for h in hyps:
            cmd = h["test"]
            if not cmd or ran >= TESTS_PER_ROUND or len(self.tests_run) >= MAX_TESTS:
                continue
            if cmd in self.tests_run:
                self.feedback.append(f"test for {h['id']} was already run: {cmd}")
                continue
            m = re.match(r"^tool:(\w+)\s*(\{.*\})?\s*$", cmd)
            if m:
                # one of DEMASCAS's own read-only tools (core/registry.py refuses anything that changes things)
                try:
                    args = json.loads(m.group(2) or "{}")
                except ValueError:
                    args = {}
                res = self.tool_call(m.group(1), args)
                if res.refused:
                    self.feedback.append(f"test for {h['id']} refused ({res.text.lstrip('[-] ')[:100]}): {cmd}")
                    continue
                code, out = (0 if res.ok else 1), res.text
            else:
                why = probes.probe_refusal(cmd)
                if why:
                    self.feedback.append(f"test for {h['id']} refused ({why}): {cmd}")
                    continue
                self.status = f"testing: {h['cause'][:60]}"
                try:
                    code, out = self.runner(cmd)
                except ValueError as e:
                    self.feedback.append(f"test for {h['id']} refused ({e})")
                    continue
            self.tests_run.append(cmd)
            self.add(f"test for {h['id']} ({h['cause'][:60]}): $ {cmd}" + (f"  (exit {code})" if code else ""),
                     out or "(no output)")
            ran += 1
        return ran

    def web(self, query: str, budget: str | None = None) -> None:
        query = sanitize_query(query)
        if not query or self.web_used >= MAX_WEB:
            return
        self.web_used += 1
        budget = budget or ("deep" if self.escalated or self.web_used > 1 or self.gaps else "quick")
        from core.doctor import hwmap
        from core.research_deep import machine_facts
        queries = [query] + [hwmap.hardware_query(g, self._thing()) for g in self.gaps]
        if self._top_signature() != self.symptom:
            queries.append(self._top_signature())
        self.log.append(f"Researched online ({budget}): {query}")
        self.status = f"researching online: {query[:60]}"
        t = self.clock()

        def say(text):
            self.status = text
        try:
            res = self.research(f"{self.symptom} — {query}", context=self.subsystem,
                                machine=self.machine or machine_facts(self.gaps), budget=budget, queries=queries,
                                kind="hardware" if self.gaps else "error",
                                llm=lambda system, user: self.llm(system, user, False), status=say)
        except Exception as e:
            self.add(f"web research: {query}", f"(research failed: {e})", kind="web")
            return
        finally:
            self.started += self.clock() - t     # reading the web doesn't eat the thinking budget
        self.patches += res.get("patches") or []
        self.leads = (res.get("leads") or []) + self.leads
        from core.research_deep import ledger_text
        if not res.get("leads"):
            self.add(f"web research: {query}", f"(read {len(res.get('pages') or [])} pages; nothing that explains it)", kind="web")
        for i, L in enumerate(res["leads"][:6]):
            self.add(f"web lead (score {L['score']}): " + ", ".join(s["domain"] for s in L["sources"][:3]),
                     ledger_text([L]).split("] ", 1)[-1] if L else "", kind="web", limit=900)
        official = [p for p in self.patches if p.get("official")]
        if official:
            self.add("official kernel commits/patches found", "\n".join(f"- {p['title'][:140]} <{p['url']}>"
                                                                       for p in official[:8]), kind="web")
        sug = res.get("suggestions") or {}
        reported = [f"{k.replace('_', ' ')}: " + "; ".join(v[:5]) for k, v in sug.items() if v]
        if reported:
            self.add("web: fixes people reported", "\n".join(reported), kind="web")
        # the checks pages suggest, run here (read-only only)
        ran = 0
        for L in res["leads"]:
            cmd = (L.get("fix") or "").strip().strip("`")
            if L["type"] != "check" or not cmd or ran >= 3 or cmd in self.tests_run or probes.probe_refusal(cmd):
                continue
            try:
                code, out = self.runner(cmd)
            except ValueError:
                continue
            self.tests_run.append(cmd)
            self.add(f"check suggested by {L['sources'][0]['domain']}: $ {cmd}" + (f"  (exit {code})" if code else ""),
                     out or "(no output)")
            ran += 1

    def _top_signature(self) -> str:
        for e in self.evidence:
            if e["kind"] != "local":
                continue
            for line in e["text"].splitlines():
                m = re.search(r"\d+× \[[^\]]*\] (.*)", line)
                if m and re.search(r"error|fail|timeout|denied|cannot|unable", m.group(1), re.I):
                    return m.group(1)
        return self.symptom

    def investigate(self) -> dict | None:
        """Rounds until a winner (returned) or the budget runs out (None)."""
        best = None
        stale = 0
        while len(self.rounds) < self.max_rounds and not self.cancelled.is_set():
            if self.clock() - self.started > self.time_budget:
                self.log.append("Ran out of time.")
                break
            self.status = f"thinking (round {len(self.rounds) + 1})"
            reply = self.llm(self._system(), self._round_prompt(), "low")
            if reply is None:
                self.log.append("The model didn't answer.")
                break
            self._accept_reproducer(reply.get("reproducer"))
            hyps, winner = self.judge(reply)
            self.rounds.append({"hypotheses": hyps, "feedback": list(self.feedback)})
            if hyps and (best is None or hyps[0]["confidence"] >= best["confidence"]):
                best = hyps[0]
            if winner:
                return winner
            ran = self.run_tests(hyps)
            stale = 0 if ran else stale + 1
            want_web = reply.get("need_web") or len(self.rounds) >= 3 or stale >= 2
            if want_web and self.web_used < MAX_WEB and (reply.get("need_web") or not any(e["kind"] == "web" for e in self.evidence)):
                self.web(str(reply.get("web_query") or self._top_signature()))
                stale = 0
            elif stale >= 3:
                self.log.append("No new evidence for three rounds.")
                break
        self.best = best
        return None

    # ── fixing ───────────────────────────────────────────────────────

    def propose_fix(self, cause: dict, guess: bool = False) -> dict:
        # …unless the fix is reversible and a check that fails now will judge it (then rolled back if it doesn't help)
        trial = guess and cause["confidence"] >= TRIAL_CONFIDENCE and bool(self.reproducer and self.rep_failing)
        quotes = "\n".join(f"- {q['E']}: {q['text']}" for q in cause["quotes"])
        builtin = ""
        for q in cause["quotes"]:
            f = self.findings_by_e.get(q["E"])
            if f and f.get("fix"):
                builtin = f"A built-in fix exists for this: {f['fix']['command']} ({f['fix']['title']}). Use it if it fits.\n"
                break
            if f and f["id"] in MANUAL_FIXES and not self.gaps:
                # a problem only a person can fix (no microphone at all): say what to do, change nothing
                return {"steps": [{"kind": "manual", "manual": MANUAL_FIXES[f["id"]]}], "code_bug": False,
                        "summary": f"{f['title']}. {MANUAL_FIXES[f['id']]}"}
        self_actions = ("DEMASCAS fix actions (write them as the command): " +
                        ", ".join(f"demascas:{a} — {d}" for a, d in selfcheck.ACTIONS.items()) + "\n") \
            if self.subsystem.startswith("self:") else ""
        reply = self.llm("You fix computer problems safely and precisely. JSON only.",
                         FIX_PROMPT.format(cause=cause["cause"], quotes=quotes, platform=_platform(), builtin=builtin,
                                           hints="\n".join(f"- {h}" for h in FIX_HINTS.get(self.subsystem, [])
                                                           + FIX_HINTS["any"]),
                                           self_actions=self_actions, driver=self._driver_block(),
                                           rep_ask="" if self.reproducer else REP_ASK,
                                           rep_field="" if self.reproducer else REP_FIELD), "low") or {}
        self._accept_reproducer(reply.get("reproducer"))
        steps = []
        for s in reply.get("steps") or []:
            if not isinstance(s, dict):
                continue
            if s.get("manual"):
                steps.append({"kind": "manual", "manual": str(s["manual"])[:200]})
                continue
            if s.get("kernel_param"):
                from core.doctor import kernel
                kp = kernel.kernel_param_test(str(s["kernel_param"]), why=str(s.get("why") or ""))
                if kp["ok"]:
                    self.log.append(f"Kernel parameter fix (one-boot test): {s['kernel_param']}")
                    steps += [{**st, "kind": "manual" if st["kind"] == "manual" else "ask_reboot",
                               "why": st["title"][:160], "rollback": ""}
                              | ({"manual": st["title"]} if st["kind"] == "manual" else {}) for st in kp["steps"]]
                else:
                    self.log.append(f"Kernel parameter dropped: {kp['speech']}")
                continue
            if isinstance(s.get("upstream_patch"), dict) or isinstance(s.get("driver_patch"), dict):
                steps += self._driver_fix(s, cause)
                continue
            if isinstance(s.get("write"), dict):
                st = self._written_fix(s, guess, trial)
                if st:
                    steps.append(st)
                continue
            cmd = canon_fix(str(s.get("command") or ""), self.subsystem)
            d = policy.decide(cmd, unit_exists=_user_unit_exists)
            cls = d.kind
            if cls in ("noop", "refused"):
                self.log.append(f"Fix step dropped ({cls}): {cmd}")
                continue
            if guess and cls in ("auto", "auto_root") and not trial:
                cls = "ask"  # an unproven cause never gets an automatic fix…
            rb = str(s.get("rollback") or "").strip()
            step = {"kind": cls, "command": cmd, "why": str(s.get("why") or "")[:160],
                    "rollback": rb if rb and classify_fix(rb) in ("auto", "auto_root", "ask") else ""}
            if d.op:
                step["op"] = d.op
            steps.append(step)
        if not any(s["kind"] != "manual" for s in steps) and self.gaps:
            # the model proposed nothing that can run, but the cause is a device's driver and the official source
            # shows the missing piece: use the change code derived from it (still asked before installing)
            text = cause["cause"].lower()
            for g in self.gaps:
                names = [g["addr"], g["driver"], g["id"]] + list(g.get("candidates") or [])
                sug = self._suggested_driver_fix(g)
                if sug and any(n and n.lower().replace("-", "_") in text.replace("-", "_") for n in names):
                    self.log.append(f"No usable fix from the model — using the driver change the source shows: {sug['goal']}")
                    steps += self._driver_fix({"driver_patch": {k: v for k, v in sug.items() if k != "require"}}, cause)
                    break
        if any(s.get("driver") for s in steps):
            # the driver install is self-contained (blocks the old driver, swaps live, checks): anything else the model
            # added around it (another blacklist, initramfs, restarts) is redundant — or would run before the driver
            extra = [s for s in steps if not s.get("driver") and s["kind"] != "manual"]
            for s in extra:
                self.log.append(f"Dropped next to the driver fix: {s.get('command')}")
            steps = [s for s in steps if s.get("driver") or s["kind"] == "manual"]
        self.log += [f"Proposed fix ({s['kind']}): {s.get('command') or s.get('manual')}" for s in steps]
        return {"steps": steps, "code_bug": bool(reply.get("code_bug")),
                "summary": str(reply.get("summary") or f"The cause: {cause['cause']}.")[:300]}

    def _written_fix(self, s: dict, guess: bool, trial: bool) -> dict | None:
        """A config file the model wrote → a validated rootd operation (one repair try if it's invalid)."""
        w = s["write"]
        op = {"op": "write_conf", "path": str(w.get("path", "")).strip(), "content": str(w.get("content", ""))}
        ok, err = policy.validate_op(op)
        if not ok:
            reply = self.llm("You write Linux config files. JSON only.",
                             f"This file was rejected:\nPATH: {op['path']}\n---\n{op['content']}\n---\nWHY: {err}\n"
                             f"Rules: {FIX_FILE_RULES}\nReply JSON: {{\"path\": \"...\", \"content\": \"...\"}} "
                             f"— or {{\"path\": \"\"}} if it can't be done within the rules.", "low") or {}
            op = {"op": "write_conf", "path": str(reply.get("path", "")).strip(), "content": str(reply.get("content", ""))}
            ok, err = policy.validate_op(op) if op["path"] else (False, "the model gave up")
        if not ok:
            self.log.append(f"Written fix dropped (invalid): {err}")
            return None
        d = policy.decide_op(op)
        kind = d.kind
        if guess and kind == "auto_root" and not trial:
            kind = "ask"
        self.log.append(f"Written fix ({kind}): {op['path']}")
        return {"kind": kind, "command": policy.op_as_command(op), "op": op,
                "why": str(s.get("why") or f"add {os.path.basename(op['path'])}")[:160], "rollback": ""}


    # ── driver-level fixes ───────────────────────────────────────────

    def _suggested_driver_fix(self, gap: dict) -> dict | None:
        """What code reads off the official source: the change that would let a driver take this device."""
        from core.doctor import kernel
        m = self.machine or {}
        try:
            from core.doctor import hwmap
            product = hwmap.dmi().get("product_name", "") or m.get("model", "")
        except Exception:
            product = m.get("model", "")
        return kernel.suggest_driver_fix(gap, self.verdicts.get(gap["addr"], []), m.get("board", ""), product)

    def _driver_block(self) -> str:
        if not self.gaps:
            return ""
        lines = []
        for g in self.gaps:
            lines.append(f"- device {g['addr']} ({g['name']}, {g['id']} rev {g['revision']}): held by "
                         f"{g['driver'] or 'no driver'}; other drivers for this id: {', '.join(rank_candidates(g)[:6])}")
            sug = self._suggested_driver_fix(g)
            if sug:
                lines.append(f"  The official source (the [source] items) shows what is missing — code suggests: "
                             f"{json.dumps({'driver_patch': {k: v for k, v in sug.items() if k != 'require'}})}")
        return DRIVER_FIX.format(devices="\n".join(lines))

    def _evidence_urls(self) -> str:
        return "\n".join(e["text"] for e in self.evidence) + "\n" + "\n".join(p["url"] for p in self.patches)

    def _patch_hints(self, module: str, gap: dict) -> str:
        """What the web showed about this change — official patches first, then others' code, as reference text."""
        from core import research as R
        terms = R.query_terms(" ".join([module, gap.get("id", ""), gap.get("revision", ""), self.machine.get("board", "")
                                        if self.machine else "", "revision dmi quirk probe"]))
        parts = []
        for p in sorted(self.patches, key=lambda p: (not p.get("official"), p.get("kind") != "patch"))[:4]:
            body = R.passages(p["text"], terms, 2200)
            if p.get("official") or any(t in body.lower() for t in terms):
                parts.append(f"--- {'OFFICIAL ' if p.get('official') else ''}{p.get('kind')} {p['url']}\n{body}")
        # newer official changes to this same driver (the running kernel may lack one the goal needs)
        for c in self._newer_commits(module, gap)[:2]:
            parts.append(f"--- NEWER OFFICIAL COMMIT ({c['date']}): {c['title']} <{c['url']}>\n"
                         f"{R.passages(c['text'], terms, 2500)}")
        for L in self.leads[:6]:
            if L.get("fix") and L["type"] in ("fix", "workaround"):
                parts.append(f"--- reported fix ({L['sources'][0]['domain']}): {L['fix']} — {L['claim']}")
        return "\n\n".join(parts)[:9000]

    def _requirements(self, module: str, gap: dict, spec: dict) -> dict | None:
        """What code will check in the patched source: the suggestion's requirements when the model's goal is about
        the same driver (so a patch that compiles but leaves the revision or the board out is sent back)."""
        sug = self._suggested_driver_fix(gap)
        if sug and sug["module"] == module:
            return sug.get("require")
        return None

    def _newer_commits(self, module: str, gap: dict) -> list[dict]:
        """Behaviour-changing official commits to the driver's directory, newest first (cached per module)."""
        cache = self.__dict__.setdefault("_commits", {})
        if module not in cache:
            from core.doctor import kernel
            rel = next((v.get("rel") for v in self.verdicts.get(gap.get("addr", ""), [])
                        if v.get("module", "").replace("-", "_") == module and v.get("rel")), None)
            try:
                cache[module] = kernel.newer_driver_commits(rel, 4) if rel else []
            except Exception as e:
                self.log.append(f"Couldn't read newer commits to {rel}: {e}")
                cache[module] = []
        return cache[module]

    def _driver_fix(self, s: dict, cause: dict) -> list[dict]:
        from actuators.site_readers import official_commit, read as read_site
        from core.doctor import kernel
        spec = s.get("upstream_patch") or s.get("driver_patch")
        norm = lambda m: str(m or "").strip().replace("-", "_")
        gap = next((g for g in self.gaps if g["addr"] == str(spec.get("device", "")).strip()), None) or \
            (self.gaps[0] if len(self.gaps) == 1 else None)
        if not gap:
            self.log.append(f"Driver fix dropped: unknown device {spec.get('device')!r}")
            return []
        module = norm(spec.get("module"))
        allowed = [norm(gap["driver"])] + [norm(c) for c in gap["candidates"]]
        if module not in allowed:
            self.log.append(f"Driver fix dropped: {module!r} isn't a driver for {gap['id']}")
            return []
        blacklist = [norm(b) for b in spec.get("blacklist") or [] if norm(b) == norm(gap["driver"]) and norm(b) != module]
        res = None
        if s.get("upstream_patch"):
            url = str(spec.get("url", "")).strip()
            if not official_commit(url) or url not in self._evidence_urls():
                self.log.append(f"Upstream patch refused (not an official kernel source, or not from the evidence): {url}")
            else:
                self.status = "applying the official kernel fix"
                text = next((p["text"] for p in self.patches if p["url"] == url), "") or (read_site(url) or {}).get("text", "")
                res = kernel.upstream_patch(module, text, url, blacklist, gap["addr"]) if text else \
                    {"ok": False, "why": "couldn't download it"}
                if not res["ok"]:
                    self.log.append(f"The official patch didn't work here ({res['why'][:160]}) — writing my own change")
                    spec = {**spec, "goal": spec.get("goal") or f"make the change this official commit makes: {url}"}
                    self.patches.insert(0, {"url": url, "title": "the official fix", "kind": "patch", "official": True,
                                            "text": text})
                    res = None
        if res is None:
            goal = str(spec.get("goal") or cause["cause"])[:400]
            sug = self._suggested_driver_fix(gap)
            if sug and sug["module"] == module and sug["goal"] not in goal:
                # what code read off the official source is part of the job (and what the patch is checked against)
                goal = f"{goal}; also: {sug['goal']}"[:900]
            self.status = f"patching the {module} driver"
            context = "\n\n".join(e["text"] for e in self.evidence if e["kind"] in ("local", "source")
                                   and re.search(r"hardware and drivers|official driver source", e["source"]))
            try:
                backports = kernel.relevant_backports(self._newer_commits(module, gap), goal)
                res = kernel.driver_patch(module, goal, context=context, hints=self._patch_hints(module, gap),
                                          blacklist=blacklist, device=gap["addr"], llm=self.code_llm,
                                          backports=backports, require=self._requirements(module, gap, spec))
            except Exception as e:
                res = {"ok": False, "speech": f"patching failed: {e}"}
        if not res.get("ok"):
            self.log.append(f"Driver fix failed: {res.get('speech') or res.get('why')}")
            self.feedback.append(f"the driver fix for {module} failed: {(res.get('speech') or res.get('why') or '')[:200]}")
            return []
        self.driver_fix = {k: res.get(k) for k in ("pkg", "name", "version", "module", "blacklist", "device", "undo", "diff",
                                                     "modules", "changed", "backported")}
        self.log.append(f"Driver fix ready: {res['pkg']} ({res.get('changed')} lines changed)\n{(res.get('diff') or '')[:1500]}")
        out = []
        for i, st in enumerate(res["steps"]):
            out.append({"kind": "ask", "command": st["command"], "why": st["title"][:160], "driver": True,
                        "rollback": res["undo"] if i == 0 else ""})
        return out

    def apply_auto(self, steps: list[dict]) -> list[str]:
        """Run the reversible steps through the failsafe; returns what was done (for the announcement).
        A step whose command fails stops the list — and doesn't count as done."""
        done = []
        for s in steps:
            cmd = s["command"]
            m = _DAEMON_ACTION.match(cmd)
            if m:
                self.act(m.group(1))
                done.append(selfcheck.ACTIONS[m.group(1)])
                continue
            out, cid = ROOT_CHANGE(s["op"]) if s["kind"] == "auto_root" and s.get("op") else CHANGE(cmd)
            if cid:
                s["change_id"] = cid
            self.log.append(f"Ran {cmd}: {out[:200]}")
            if out.startswith("[-]"):
                self.add(f"fix step failed: $ {cmd}", out)
                self.refuted.append(f"the fix '{cmd}' failed: {out.splitlines()[0][3:].strip()[:120]}")
                break
            done.append(s.get("why") or cmd)
        return done

    def rollback(self, steps: list[dict]) -> None:
        """Undo the fix steps that ran (the change journal knows how)."""
        for s in reversed(steps):
            if s.get("change_id"):
                self.log.append(f"Rolled back: {s['command']} → {UNDO(s['change_id'])[:120]}")

    def verify(self) -> tuple[bool | None, str]:
        """Only a check that showed the problem at the start can prove it's gone."""
        if not (self.reproducer and self.rep_failing):
            return None, "no check that showed the problem"
        if self.cancelled.wait(self.settle):
            return None, "cancelled"
        return probes.check_reproducer(self.reproducer, self.runner, self.state)

    def _case(self, cause: dict, steps: list[dict]) -> dict:
        sigs = []
        for q in cause["quotes"]:
            if q["kind"] == "local":
                sigs.append(_norm(q["text"])[:120])
        return {"id": self.id, "subsystem": self.subsystem, "symptom": self.symptom, "signatures": sigs,
                "cause": cause["cause"], "steps": steps, "reproducer": self.reproducer, "fingerprint": self.fingerprint,
                "driver": self.driver_fix, "kernel": os.uname().release,
                "sources": [s["url"] for L in self.leads[:4] for s in L["sources"][:2]]}

    # ── the whole job ────────────────────────────────────────────────

    def escalate(self) -> bool:
        """The quick model couldn't prove a cause: hand the same evidence to the bigger one (once)."""
        if self.escalated or not self.escalate_fn or self.cancelled.is_set():
            return False
        self.status = "asking my bigger model"
        try:
            took = bool(self.escalate_fn())
        except Exception as e:
            self.log.append(f"Couldn't switch to the bigger model: {e}")
            return False
        self.escalated = True
        if not took:
            self.log.append("The bigger model doesn't fit in memory right now — stayed with the quick one.")
            return False
        self.log.append("Escalated: the bigger model takes over with all the evidence so far.")
        self.max_rounds = len(self.rounds) + ESCALATED_ROUNDS
        self.time_budget = (self.clock() - self.started) + ESCALATED_BUDGET
        self.feedback.append("A first pass couldn't prove a cause. Look at the evidence afresh; the earlier theories "
                             "are listed — find what they missed.")
        return True

    def run(self) -> dict:
        self.gather()
        while not self.cancelled.is_set():
            winner = self.investigate()
            if not winner and self.escalate():
                winner = self.investigate()
            guess = False
            if not winner:
                best = getattr(self, "best", None)
                if best and best["confidence"] >= GUESS_CONFIDENCE and not self.looks_fine:
                    winner, guess = best, True
                else:
                    return self._finish_unsolved()
            self.status = "working out the fix"
            plan = self.propose_fix(winner, guess)
            if plan["code_bug"]:
                return self._finish_bug(winner, plan)
            auto = [s for s in plan["steps"] if s["kind"] in ("auto", "auto_root")]
            rest = [s for s in plan["steps"] if s["kind"] not in ("auto", "auto_root")]
            if not plan["steps"]:
                return self._finish_unsolved(winner)
            if auto and self.fix_attempts < MAX_FIX_ATTEMPTS:
                self.fix_attempts += 1
                self.status = "fixing"
                done, ok, seen = [], None, ""
                proven = bool(self.reproducer and self.rep_failing)
                for n, step in enumerate(auto):  # one at a time: stop as soon as it's fixed
                    did = self.apply_auto([step])
                    done += did
                    if not did:
                        break
                    if proven:
                        ok, seen = self.verify()
                        if ok:
                            auto = auto[:n + 1]
                            break
                if ok:
                    return self._finish_fixed(winner, auto, done, seen)
                if not done:  # the fix command itself failed: that theory's fix doesn't work
                    self.rollback(auto)
                    if rest:
                        return self._finish_offer(winner, rest, plan["summary"], guess)
                    self.rounds_budget_reset()
                    continue
                if ok is None and not rest:
                    return self._finish_ask_confirm(winner, auto, done)
                if ok is False:
                    self.rollback(auto)
                    self.refuted.append(f"{winner['cause']} — fixing it ({'; '.join(s['command'] for s in auto)}) "
                                        f"didn't make the check pass")
                    self.add("after the fix, the check still FAILS", seen)
                    if rest:
                        return self._finish_offer(winner, rest, plan["summary"], guess, tried=done)
                    self.rounds_budget_reset()
                    continue
            return self._finish_offer(winner, rest or auto, plan["summary"], guess)
        return self._done({"state": "cancelled", "speech": "Okay, I stopped investigating."})

    def rounds_budget_reset(self) -> None:
        """After a refuted fix, allow a few more rounds and a minute more (the evidence changed)."""
        self.max_rounds = len(self.rounds) + 3
        self.started += 60

    # ── endings ──────────────────────────────────────────────────────

    def _done(self, outcome: dict) -> dict:
        self.outcome = outcome
        outcome["report"] = self.write_report()
        return outcome

    def _finish_fixed(self, cause, steps, done, seen) -> dict:
        if self.rep_failing:  # it failed before and passes now: that's proof
            cases.save(self._case(cause, steps))
        speech = f"Found it: {_mid(cause['cause'])}. I fixed it — {_whats(done)} — and checked: it works now."
        self.log.append(f"Verified: {seen[:200]}")
        return self._done({"state": "fixed", "speech": speech, "cause": cause["cause"]})

    def _finish_ask_confirm(self, cause, steps, done) -> dict:
        save_pending(self._case(cause, steps))
        speech = f"I think {_mid(cause['cause'])}. I tried a fix — {_whats(done)}. Is it working now?"
        return self._done({"state": "applied", "speech": speech, "cause": cause["cause"],
                           "pending_tool": "doctor_case_result", "pending_args": {"case_id": self.id, "ok": True},
                           "decline_tool": "doctor_case_result", "decline_args": {"case_id": self.id, "ok": False}})

    def _finish_offer(self, cause, steps, summary, guess, tried=None) -> dict:
        steps = with_backups(steps)
        save_diagnosis({"case_id": self.id, "symptom": self.symptom, "cause": cause["cause"], "guess": guess,
                        "steps": steps, "reproducer": self.reproducer, "case": self._case(cause, steps),
                        "summary": summary})
        lead = f"My best guess, not certain: {_mid(cause['cause'])}." if guess else summary
        if tried:
            lead = f"I tried a fix — {_whats(tried)} — but that didn't fix it. " + lead
        n = sum(s["kind"] != "manual" for s in steps)
        ask = " Want me to try the fix?" if n else " It needs you to do something; want me to walk you through it?"
        return self._done({"state": "offered", "speech": lead + ask, "cause": cause["cause"],
                           "pending_tool": "doctor_fix", "pending_args": {"which": "diagnosis"}})

    def _own_code(self, cause) -> bool:
        """Is the broken thing DEMASCAS itself? Only then is it "my own code" (a kernel driver's bug once was)."""
        quotes = cause.get("quotes") if isinstance(cause.get("quotes"), list) else []
        text = cause.get("cause", "") + " " + " ".join(q.get("text", "") if isinstance(q, dict) else str(q) for q in quotes)
        return self.subsystem.startswith("self:") or bool(re.search(
            r"\bdemascas\b|tool[_ ]server|daemon\.log|tools\.log|\.py\b|\.rs\b|core/|actuators/", text, re.I))

    def _finish_bug(self, cause, plan) -> dict:
        if not self._own_code(cause):
            # a bug in a driver / another program: nothing on this computer can fix it — say so plainly, and write a
            # report for its developers
            draft = write_upstream_draft(self, cause)
            speech = (f"That's a bug in the software itself, not something a setting or restart fixes: "
                      f"{_mid(cause['cause'])}. It's harmless as long as things keep working. I wrote a bug report "
                      f"for its developers in the doctor's upstream folder, if you want to send it.")
            return self._done({"state": "upstream", "speech": speech, "cause": cause["cause"], "upstream_draft": draft})
        path = write_bug_report(self, cause)
        speech = (f"This looks like a bug in my own code: {_mid(cause['cause'])}. Settings won't fix it, so I wrote it up "
                  f"in {os.path.basename(path)} in the doctor folder — you can hand that to Claude.")
        return self._done({"state": "bug", "speech": speech, "cause": cause["cause"], "bug_report": path})

    def _finish_unsolved(self, best=None) -> dict:
        best = best or getattr(self, "best", None)
        if self.looks_fine:  # nothing to fix right now — don't offer one
            speech = f"Right now {self.looks_fine.replace('you', 'you')}, so it looks fine."
            if best:
                speech += f" It may have been a passing problem — my best guess: {_mid(best['cause'])}."
            speech += " If it happens again, tell me straight away and I'll catch it in the act."
            return self._done({"state": "looks_fine", "speech": speech, "cause": best["cause"] if best else ""})
        checked = len([e for e in self.evidence if e["kind"] == "local"])
        speech = f"I couldn't pin it down. I looked at {checked} things"
        if self.web_used:
            speech += " and searched online"
        speech += "."
        if best:
            speech += f" The likeliest cause I found, but couldn't prove: {_mid(best['cause'])}."
        if self.refuted:
            speech += f" I ruled out {len(self.refuted)} other cause{'s' if len(self.refuted) > 1 else ''}."
        draft = write_upstream_draft(self, best)
        save_retry(self, best)
        speech += (" I'll look again by myself after the next kernel or driver update. I also wrote a bug report "
                   "you could send to the developers.") if draft else " The details are in the report."
        return self._done({"state": "unsolved", "speech": speech, "cause": best["cause"] if best else "",
                           "upstream_draft": draft})

    def write_report(self) -> str:
        os.makedirs(data_dir("doctor", "investigations"), exist_ok=True)
        path = data_dir("doctor", "investigations", datetime.now().strftime("%Y-%m-%d_%H%M%S") + f"_{self.id}.md")
        lines = [f"# Investigation — {datetime.now():%A %d %B %Y, %H:%M}", "",
                 f"**Problem:** {self.symptom}  ", f"**Part:** {self.subsystem}  ",
                 f"**Outcome:** {self.outcome.get('state')} — {self.outcome.get('speech', '')}", ""]
        if self.reproducer:
            lines += [f"**Check:** `{self.reproducer.get('command') or self.reproducer.get('path')}` "
                      f"({self.reproducer.get('says', '')}), failing at the start: {self.rep_failing}", ""]
        for i, r in enumerate(self.rounds, 1):
            lines.append(f"## Round {i}")
            for h in r["hypotheses"]:
                lines.append(f"- **{h['id']}** ({h['confidence']:.2f}) {h['cause']}")
                lines += [f"  - {q['E']}: `{str(q['text'])[:160]}`" for q in h["quotes"]]
                if h["test"]:
                    lines.append(f"  - test: `{h['test']}`")
            lines += [f"- _{f}_" for f in r["feedback"]] + [""]
        if self.refuted:
            lines += ["## Ruled out", ""] + [f"- {r}" for r in self.refuted] + [""]
        if self.log:
            lines += ["## Log", ""] + [f"- {l}" for l in self.log] + [""]
        lines += ["## Evidence", ""]
        for e in self.evidence:
            lines += [f"### {e['id']} [{e['kind']}] {e['source']}", "```", e["text"], "```", ""]
        with open(path, "w") as fh:
            fh.write("\n".join(lines))
        return path


def _whats(done: list[str]) -> str:
    return "; ".join(_mid(d) for d in done[:3]) or "a quick fix"


def _mid(text: str) -> str:
    text = text.strip().rstrip(".")
    return text[0].lower() + text[1:] if len(text) > 1 and not text[1].isupper() else text


def with_backups(steps: list[dict]) -> list[dict]:
    """A step that edits a file is preceded by a copy of it, and can be rolled back from it."""
    out, stamp = [], datetime.now().strftime("%Y%m%d%H%M%S")
    from core.doctor.kernel import DRIVER_INSTALL
    for s in steps:
        cmd = s.get("command", "")
        if DRIVER_INSTALL.search(cmd):   # a driver install carries its own exact undo
            out.append(s)
            continue
        m = re.search(r"\bsed\s+-i\S*\s.*\s(/\S+|~\S+)\s*$", cmd) or re.search(r"\btee\s+(?:-a\s+)?(/\S+|~\S+)", cmd) \
            or re.search(r">>?\s*(/\S+|~\S+)", cmd)
        if m and not s.get("backup"):
            path = m.group(1)
            sudo = "sudo " if re.search(r"(^|\s)sudo\s", cmd) else ""
            if not os.path.exists(os.path.expanduser(path)):
                # a new file: nothing to copy; undoing it is removing it
                s = {**s, "rollback": s.get("rollback") or f"{sudo}rm -f {path}"}
                out.append(s)
                continue
            backup = f"{path}.demascas-{stamp}"
            out.append({"kind": "ask", "command": f"{sudo}cp -a {path} {backup}", "why": f"keep a copy of {path} first",
                        "rollback": "", "backup": True})
            s = {**s, "rollback": s.get("rollback") or f"{sudo}cp -a {backup} {path}"}
        out.append(s)
    return out


# ══════════════════════════════════════════════════════════════════════
# Saved diagnosis (→ doctor_fix "diagnosis"), pending cases, bug reports
# ══════════════════════════════════════════════════════════════════════

def save_diagnosis(d: dict) -> None:
    os.makedirs(data_dir("doctor"), exist_ok=True)
    with open(data_dir("doctor", "diagnosis.json"), "w") as fh:
        json.dump({**d, "at": time.time()}, fh, indent=1)
    save_pending(d["case"])


def load_diagnosis() -> dict:
    try:
        with open(data_dir("doctor", "diagnosis.json")) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_pending(case: dict) -> None:
    os.makedirs(data_dir("doctor"), exist_ok=True)
    path = data_dir("doctor", "pending_cases.json")
    try:
        with open(path) as fh:
            pending = json.load(fh)
    except (OSError, ValueError):
        pending = {}
    pending[case["id"]] = case
    pending = dict(list(pending.items())[-20:])
    with open(path, "w") as fh:
        json.dump(pending, fh)


def case_result(case_id: str, ok: bool) -> str:
    """The fix for an investigation worked (ok) or didn't — only proven fixes are remembered."""
    path = data_dir("doctor", "pending_cases.json")
    try:
        with open(path) as fh:
            pending = json.load(fh)
    except (OSError, ValueError):
        pending = {}
    case = pending.pop(case_id, None)
    if not case:
        return "[-] I don't have that investigation any more."
    with open(path, "w") as fh:
        json.dump(pending, fh)
    if ok in (True, "true", "yes", 1):
        cases.save(case)
        return "Good — I'll remember that fix."
    return "Okay. Say what's still wrong and I'll look again."


# ── unsolved: retry later, and a report for the developers ────────────

RETRY_FILE = ("doctor", "retry.json")
RETRY_WHEN = {"network": r"linux-(image|modules|firmware)|firmware|network-manager|wpasupplicant|rtw|iwlwifi",
              "bluetooth": r"linux-(image|modules|firmware)|firmware|bluez", "audio": r"linux-(image|modules)|pipewire|wireplumber|alsa|sof-firmware|firmware",
              "display": r"linux-(image|modules)|nvidia|mesa|mutter|gnome-shell|firmware", "power": r"linux-(image|modules)|upower|firmware",
              "disk": r"linux-(image|modules)|udisks|firmware", "default": r"linux-(image|modules|firmware)|firmware"}


def save_retry(inv: "Investigation", best: dict | None) -> None:
    if inv.origin == "retry":
        return  # one retry per problem, not a loop
    path = data_dir(*RETRY_FILE)
    try:
        items = json.load(open(path))
    except (OSError, ValueError):
        items = []
    sub = inv.subsystem.split(":")[0] if not inv.subsystem.startswith("device:") else "default"
    items = [i for i in items if i["symptom"] != inv.symptom][-19:]
    items.append({"symptom": inv.symptom, "subsystem": inv.subsystem, "at": time.time(),
                  "when": RETRY_WHEN.get(sub, RETRY_WHEN["default"]), "best": (best or {}).get("cause", "")})
    with open(path, "w") as f:
        json.dump(items, f, indent=1)


def retry_due(now: float | None = None, apt_path: str = "/var/log/apt/history.log", start=None) -> list[str]:
    """Called by the 10-minute watch: unsolved problems whose part got an update since → investigate again."""
    from core.doctor.sentinel import apt_history
    path = data_dir(*RETRY_FILE)
    try:
        items = json.load(open(path))
    except (OSError, ValueError):
        return []
    if not items:
        return []
    started, keep = [], []
    runs = apt_history(min(i["at"] for i in items), apt_path)
    for i in items:
        hit = [r for r in runs if r["at"] > i["at"] and any(re.search(i["when"], p) for p in r["packages"])]
        if hit and len(started) < 1:
            (start or (lambda s: troubleshoot(s, origin="retry")))(i["symptom"])
            started.append(i["symptom"])
        else:
            keep.append(i)
    if started:
        with open(path, "w") as f:
            json.dump(keep, f, indent=1)
    return started


def _package_for(inv: "Investigation") -> str:
    """Which package's bug tracker fits: the app, the kernel for drivers, else the service behind the part."""
    if inv.subsystem.startswith("app:"):
        return inv.subsystem[4:]
    return {"network": "linux (or network-manager)", "bluetooth": "linux (or bluez)", "audio": "pipewire",
            "display": "linux (or mutter / nvidia-graphics-drivers)", "power": "linux", "disk": "linux",
            "boot": "grub2", "packages": "apt"}.get(inv.subsystem.split(":")[0], "linux")


def write_upstream_draft(inv: "Investigation", best: dict | None) -> str:
    """A bug report draft for the developers of the part that's broken (never sent without the user)."""
    try:
        d = data_dir("doctor", "upstream")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, datetime.now().strftime("%Y-%m-%d_%H%M%S") + f"_{inv.id}.md")
        local = [e for e in inv.evidence if e["kind"] == "local"][:8]
        pkg = _package_for(inv)
        lines = [f"# Bug report draft: {inv.symptom}", "",
                 f"**Where to send it:** Ubuntu's tracker for `{pkg}` — run `ubuntu-bug {pkg.split()[0]}` "
                 f"(it attaches system details itself), or the project's own issue tracker.", "",
                 "## What happens", inv.symptom, "",
                 "## System", f"{_platform()}", "",
                 "## What was ruled out", *([f"- {r}" for r in inv.refuted] or ["- (nothing conclusive)"]), "",
                 "## Most likely cause (unproven)", (best or {}).get("cause", "unknown"), "",
                 "## Evidence", *[f"### {e['source']}\n```\n{e['text'][:1200]}\n```" for e in local],
                 "", "_Written by DEMASCAS. Check it before sending — remove anything private._"]
        with open(path, "w") as f:
            f.write("\n".join(lines))
        return path
    except Exception as e:
        print(f"[🩺 TROUBLE] couldn't write the upstream draft: {e}")
        return ""


def write_bug_report(inv: Investigation, cause: dict) -> str:
    os.makedirs(data_dir("doctor", "bugs"), exist_ok=True)
    path = data_dir("doctor", "bugs", datetime.now().strftime("%Y-%m-%d_%H%M%S") + ".md")
    lines = [f"# DEMASCAS bug — {cause['cause']}", "", f"Reported by the troubleshooter for: \"{inv.symptom}\" "
             f"({inv.subsystem}), {datetime.now():%Y-%m-%d %H:%M}.", "", "## Evidence", ""]
    for q in cause["quotes"]:
        e = next((e for e in inv.evidence if e["id"] == q["E"]), None)
        if e:
            lines += [f"**{e['source']}** — `{q['text']}`", "```", e["text"][:1500], "```", ""]
    with open(path, "w") as fh:
        fh.write("\n".join(lines))
    return path


# ══════════════════════════════════════════════════════════════════════
# Background job + tools
# ══════════════════════════════════════════════════════════════════════

_lock = threading.Lock()
_current: dict = {"inv": None, "thread": None, "last": None}
_self_seen: dict[str, float] = {}


def _job(inv: Investigation) -> None:
    lease = None
    if os.environ.get("DEMASCAS_NO_UI") != "1":
        try:
            # one big model at a time; repairing DEMASCAS's own voice/hearing goes first
            from core.specialists.slot import SLOT
            if SLOT.busy():
                inv.status = "waiting for the thinking model"
            lease = SLOT.acquire("troubleshooter", "mid", skill=inv.subsystem,
                                 urgent=inv.subsystem.startswith("self:"), timeout=1800)
        except Exception as e:
            print(f"[🩺 TROUBLE] no model slot ({e}) — calling the model directly")
    _lease["now"] = lease
    if lease is not None:
        from core.specialists import slot as slot_mod
        inv.escalate_fn = lambda: lease.upgrade("big", prefer=slot_mod.role_model("reason"))
    try:
        out = inv.run()
    except Exception as e:
        import traceback
        traceback.print_exc()
        out = {"state": "failed", "speech": f"The investigation failed: {type(e).__name__}: {e}"}
        inv.outcome = out
    finally:
        _lease["now"] = None
        if lease is not None:
            lease.slot.release(lease, rewarm=False)  # _rewarm_text_model below
    print(f"[🩺 TROUBLE] {out.get('state')}: {out.get('speech')}  ({out.get('report', '')})")
    if out.get("state") != "cancelled":
        inv.announce(out["speech"], pending_tool=out.get("pending_tool"), pending_args=out.get("pending_args"),
                     decline_tool=out.get("decline_tool"), decline_args=out.get("decline_args"))
    with _lock:
        _current["last"] = out
    _rewarm_text_model()


def _rewarm_text_model() -> None:
    from core.llm import rewarm_text_model
    rewarm_text_model()


def troubleshoot(symptom: str, origin: str = "user") -> str:
    """Investigate a problem ("my wifi keeps dropping", "you stopped talking") in the background:
    read logs, test theories, search online if stuck, fix what's safe, offer the rest."""
    symptom = (symptom or "").strip()
    if not symptom:
        return "[-] Tell me what isn't working."
    if origin == "self":
        key = re.sub(r"\W+", " ", symptom.lower())[:60]
        if time.time() - _self_seen.get(key, 0) < SELF_REPEAT:
            return "Already looked into that in the last hour."
        _self_seen[key] = time.time()
    with _lock:
        cur = _current["inv"]
        if cur and _current["thread"] and _current["thread"].is_alive():
            return f"I'm still investigating \"{cur.symptom}\" ({cur.status})."
        inv = Investigation(symptom, origin)
        t = threading.Thread(target=_job, args=(inv,), name="troubleshoot", daemon=True)
        _current.update(inv=inv, thread=t)
    t.start()
    part = {"self:tts": "my voice", "self:stt": "how I hear you", "self:llm": "my thinking speed",
            "self:tools": "my tools", "self:browser": "my browser connection"}.get(inv.subsystem, inv.subsystem.replace("app:", ""))
    if origin == "self":
        return f"Something's wrong with {part}; I'm looking into it."
    return f"Looking into it — I'll check {part if part != 'general' else 'your system'} and tell you what I find."


# ── DEMASCAS's own repeated tool failures → an investigation ────────

_TOOL_FAILS: dict[str, list[float]] = {}
_QUIET_TOOLS = ("troubleshoot", "doctor_", "forget_", "run_command", "system_check", "learn_how_to")


def note_tool_result(name: str, result: str, now: float | None = None) -> str | None:
    """Count failing tool calls; the same failure 3 times in 10 minutes starts a background
    investigation (at most once an hour each). Returns the symptom when one was started."""
    if not str(result).startswith("[-]") or name.startswith(_QUIET_TOOLS) or os.environ.get("DEMASCAS_NO_UI") == "1":
        return None
    now = now or time.time()
    first = str(result).splitlines()[0][3:].strip()
    key = f"{name}:{re.sub(r'[0-9]+', 'N', first)[:80]}"
    times = [t for t in _TOOL_FAILS.get(key, []) if now - t < 600] + [now]
    _TOOL_FAILS[key] = times
    if len(times) < 3:
        return None
    _TOOL_FAILS[key] = []
    symptom = f"self:tools the {name} tool keeps failing: {first[:160]}"
    threading.Thread(target=troubleshoot, args=(symptom, "self"), daemon=True).start()
    return symptom


def troubleshoot_status() -> str:
    with _lock:
        inv, t, last = _current["inv"], _current["thread"], _current["last"]
    if inv and t and t.is_alive():
        top = inv.rounds[-1]["hypotheses"][0]["cause"] if inv.rounds and inv.rounds[-1]["hypotheses"] else ""
        return (f"Still investigating \"{inv.symptom}\": {inv.status}, {int(time.time() - inv.started)} seconds in."
                + (f" Leading theory: {_mid(top)}." if top else ""))
    if last:
        return last.get("speech", "")
    return "I haven't investigated anything yet. Tell me what isn't working."


def troubleshoot_cancel() -> str:
    with _lock:
        inv = _current["inv"]
    if inv:
        inv.cancelled.set()
    return "Okay, I stopped investigating."


def forget_fix(what: str = "") -> str:
    return cases.forget(what)


def diagnosis_steps() -> dict | None:
    """The saved diagnosis as planner steps (job.doctor_fix('diagnosis'))."""
    d = load_diagnosis()
    if not d.get("steps"):
        return None
    steps = []
    for s in d["steps"]:
        if s["kind"] == "manual":
            steps.append({"title": s["manual"], "kind": "manual", "how": "Say done when you've done it."})
            continue
        if _DAEMON_ACTION.match(s["command"]):
            continue  # daemon actions don't go through the shell; they were tried already
        steps.append({"title": s.get("why") or s["command"], "how": "", "kind": "command", "command": s["command"],
                      "done_when": "the command finishes without an error"})
    rep = d.get("reproducer") or {}
    if any(s["kind"] == "ask_reboot" for s in d["steps"]):
        rep = {}   # it only takes effect after a restart — the check happens at the next start (kernel.after_boot)
    if rep.get("kind") == "command" and classify_command(rep.get("command", "")) == "read_only":
        cond = rep.get("ok_if", {})
        want = "; ".join(f"{k} {v!r}" for k, v in cond.items())
        steps.append({"title": "Check that it's fixed", "kind": "command", "command": rep["command"],
                      "done_when": f"the output shows the problem is gone ({want})"})
    return {"task": f"Fix: {d.get('symptom', '')} — {d.get('cause', '')}"[:200], "steps": steps,
            "doctor": True, "case_id": d.get("case_id", "")}
