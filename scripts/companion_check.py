#!/usr/bin/env python3
"""Offline checks for the companion fixes of 2026-11-25: the busy message names the job (and is short when
repeated), "stop thinking" stops any holder, research isn't run twice, the advisor answers with context.

    ../venv/bin/python scripts/companion_check.py
"""

import os
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
SCRATCH = tempfile.mkdtemp(prefix="demascas-companion-check-")
os.environ["DEMASCAS_HOME"] = SCRATCH
os.environ["DEMASCAS_NO_UI"] = "1"
os.environ["DEMASCAS_SPECIALIST_OUT"] = os.path.join(SCRATCH, "out")

from core import specialists  # noqa: E402
from core.specialists import slot as slot_mod  # noqa: E402
from core import research, advisor  # noqa: E402

failures, total = 0, 0


def check(name, cond, detail=""):
    global failures, total
    total += 1
    failures += not cond
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {detail}" if detail and not cond else ""))


# ── the busy message ──
class FakeLease:
    def __init__(self):
        self.owner, self.skill, self.model, self.tier = "research", "research", "qwen3.5:9b", "mid"
        self.started, self.eta, self.progress = time.time() - 130, None, "researching: best starting points for data science"
        self.cancelled = threading.Event()
        self.shared = False
        self.calling = False


lease = FakeLease()
slot_mod.SLOT._holder = lease
first = specialists.busy_speech()
check("the busy message names the job (not 'busy with something')",
      "researching: best starting points for data science" in first and "something" not in first, first)
again = specialists.busy_speech()
check("…and is short when said again for the same job", again.startswith("Still researching") and len(again) < len(first),
      again)
check("'stop thinking' stops whatever holds the model (not only specialist jobs)",
      specialists.cancel_specialist().startswith("Stopping it") and lease.cancelled.is_set())
slot_mod.SLOT._holder = None
check("not busy → nothing said", specialists.busy_speech() == "")

# ── research: the same question while it's running waits for that run ──
calls = []


def slow_answer(question, depth="deep", **kw):
    calls.append(question)
    time.sleep(0.5)
    return {"text": f"answer to {question}"}


research.answer = slow_answer
out = []
t1 = threading.Thread(target=lambda: out.append(research.research("best starting points for data science")))
t1.start()
time.sleep(0.1)
out.append(research.research("Best starting points for data science?"))   # the retry of a caller that timed out
t1.join()
check("a retried research call waits for the running one instead of starting a second",
      len(calls) == 1 and out[0] == out[1] == "answer to best starting points for data science", (calls, out))

# ── the advisor ──
said = []
prompts = []


def fake_ask(system, user):
    prompts.append(user)
    return ("Kabir should start with Python and statistics, then learn forecasting with time series models. "
            "Give it about three months.\n\n## Stage 1 — Python\n- Learn pandas …\n\nStart today: install Python.")


r = advisor.run("these are really vague terms, explain more explicitly",
                [("Kabir needs guidance in data science, what must he start with?",
                  "Focus on Python fundamentals and pandas.")], ask=fake_ask,
                say=lambda s, **k: said.append((s, k)))
check("the advisor gets the earlier turns (who it's for, what was too vague)",
      "Kabir needs guidance in data science" in prompts[0] and "Focus on Python fundamentals" in prompts[0])
check("it speaks the gist, saves the full guide and offers to open it",
      r["ok"] and os.path.exists(r["file"]) and said and said[0][0].startswith("Kabir should start with Python")
      and "## Stage" not in said[0][0] and said[0][1].get("pending_tool") == "open_file", said)
advisor.run("go deeper into time series for him", [], ask=fake_ask, say=lambda s, **k: None)
check("a follow-up sees the guidance it builds on", "Your last guidance" in prompts[-1])

# ── one everyday model: borrowing the 9B when it IS the everyday model ──
unloaded, rewarmed = [], []
sl = slot_mod.Slot(meminfo=lambda: {"MemAvailable": 16 << 30}, vram_free=lambda: 1 << 30,
                   installed=lambda: {"qwen3.5:9b": 6 << 30, "qwen3.6:35b-a3b": 22 << 30},
                   unload=lambda m, **k: unloaded.append(m), loaded=lambda: [{"name": "qwen3.5:9b", "size_vram": 6 << 30}],
                   rewarm=lambda: rewarmed.append(1), tiers_fn=lambda: {"big": ["qwen3.6:35b-a3b"], "mid": ["qwen3.5:9b"]})
sl.everyday = lambda: "qwen3.5:9b"
le = sl.acquire("advisor", "mid", skill="advice")
check("borrowing the 9B when it's the everyday model unloads nothing", le.shared and le.model == "qwen3.5:9b"
      and not unloaded, unloaded)
slot_mod.SLOT, real = sl, slot_mod.SLOT
from core import llm as _llm  # noqa: E402
_llm._parallel.update(n=1, at=9e12)
le.progress = "preparing guidance: time series for Kabir"
check("…with one Ollama slot a background job is 'busy' even between its calls (a request let in there queued "
      "behind its next call: 20 s, 2026-11-26)", "preparing guidance" in specialists.busy_speech())
le.owner = "planner"
check("…but the user's own plan isn't, between its calls", specialists.busy_speech() == "")
le.owner = "advisor"
_llm._parallel.update(n=2)
check("…and with two Ollama slots nothing on the everyday model blocks the daemon", specialists.busy_speech() == "")
_llm._parallel.update(n=1)
le.calling = True
le.progress = "preparing guidance: time series for Kabir"
check("…but while the job's call is generating, it says what it's finishing (one request at a time on 8 GB)",
      "preparing guidance" in specialists.busy_speech())
le.calling = False
slot_mod.SLOT = real
le.release()
check("…and giving it back neither unloads nor re-warms it", not unloaded and not rewarmed)
big = sl.acquire("specialist", "big")
check("a big model still takes the GPU (the 9B is unloaded for it)", "qwen3.5:9b" in unloaded and not big.shared)
big.release()
check("…and the everyday 9B is re-warmed after", rewarmed == [1])
sl.everyday = lambda: "qwen3.5:4b"
le = sl.acquire("advisor", "mid")
check("while the everyday model is still the 4B, the 9B is a separate load as before", not le.shared)
le.release()

# ── the planner sees earlier turns; a web search about the user's own app becomes reading it ──
from core import task_brain  # noqa: E402
import json as _j  # noqa: E402
task_brain.RECENT.clear()
task_brain.note_exchange("check for the chat named Rohan Mehta on whatsapp", "I found a chat with 'Rohan Mehra'.")
plan = _j.loads(task_brain._own_apps_not_searched(_j.dumps({"steps": [
    {"title": "Search WhatsApp for Rohan", "kind": "tool", "tool": "smart_search", "args": {"query": "Rohan"}},
    {"title": "Look up the weather", "kind": "tool", "tool": "smart_search", "args": {"query": "weather in Delhi"}}]}),
    "search for the chat with the keyword Rohan"))
check("a web search for a chat (the earlier turn was about WhatsApp) becomes reading WhatsApp; the weather stays a search",
      plan["steps"][0]["tool"] == "answer_from_screen" and plan["steps"][0]["args"]["name"] == "whatsapp"
      and plan["steps"][1]["tool"] == "smart_search", plan)

# ── open_chat ──
from actuators import messaging as M  # noqa: E402


class FakeWeb:
    def __init__(self, rows, header):
        self._rows, self._header, self.typed, self.clicked = rows, header, [], []
    def ensure(self, app): return {"ok": True}
    def type_search(self, t): self.typed.append(t); return True
    def rows(self): return self._rows
    def click(self, i): self.clicked.append(i); return True
    def header(self): return self._header
    def sleep(self, s): pass


w = FakeWeb([{"i": 0, "title": "Manish Konda Rohan Friend BBA"}, {"i": 1, "title": "Rohan Mehra"}], "Rohan Mehra | online")
r = M.open_chat("Rohan Mehta", "whatsapp", web=w)
check("open_chat: a misheard name ('Mehta') opens the closest chat ('Mehra') and says so",
      w.clicked == [1] and r.startswith("Opened your chat with Rohan Mehra") and "took" in r, r)
w = FakeWeb([{"i": 0, "title": "Riya"}], "")
check("…a weak match is never clicked", M.open_chat("Rohan Mehra", web=w).startswith("[-]") and not w.clicked)
w = FakeWeb([{"i": 3, "title": "Rohan Mehra"}], "Rohan Mehra")
ctx = _j.dumps([["search for the chat with the keyword Rohan", "I found a chat with 'Rohan Mehra' containing a missed call."]])
check("'open that chat' takes the name from what DEMASCAS just said",
      M.open_chat("", "whatsapp", context=ctx, web=w).startswith("Opened") and w.typed == ["Rohan Mehra"], w.typed)
w = FakeWeb([{"i": 0, "title": "Rohan Mehra"}], "Neel The Great")
check("…and a chat that opened as someone else is reported, not claimed", M.open_chat("Rohan Mehra", web=w).startswith("[-]"))

# ── understanding: code checks what the model decided ──
from core import understand as U  # noqa: E402
v = U.validate({"route": "doctor_fix", "args": {"all": False}, "confidence": 0.9},
               "fix the above problems but leave the freeing of space, do not free out space")
check("a limit the model didn't turn into an argument is kept by code (exclude storage)",
      v["route"] == "doctor_fix" and v["args"].get("exclude") == ["storage"], v)
check("an unknown route is no route (the daemon falls back to its rules)",
      U.validate({"route": "launch_rockets"}, "x")["route"] is None)
v = U.validate({"route": "answer_pending", "args": {"answer": "Yes", "changes": {"exclude": ["storage", "bogus"]}}}, "y")
check("answers are normalised and only real areas kept", v["args"]["answer"] == "yes"
      and v["args"]["changes"]["exclude"] == ["storage"], v)
check("a clarifying question only when it's unsure",
      U.validate({"route": "chat", "confidence": 0.4, "clarify": "Which app?"}, "x")["clarify"] == "Which app?"
      and U.validate({"route": "chat", "confidence": 0.9, "clarify": "Which app?"}, "x")["clarify"] == "")
seen = {}
r = U.understand("check for updates for my system", [], "", "", ["doctor_check"],
                 ask=lambda s, u: seen.update(u=u) or '{"route":"updates_check","confidence":0.95}')
check("the keyword rules are hints in the prompt, the model decides", r["route"] == "updates_check"
      and "Keyword rules suggest: doctor_check" in seen["u"], r)
from core import routing_memory  # noqa: E402
routing_memory.remember("can you check for updates for my system", "updates_check", {}, corrected=True)
U.understand("check for updates on my laptop please", [], "", "", [], ask=lambda s, u: seen.update(u=u) or '{"route":"updates_check"}')
check("a correction is remembered and shown as an example for a similar sentence", "corrected by the user" in seen["u"])

# ── the failsafe reads these right (the read-out said "can't be undone" for both) ──
from core.safety import recipes  # noqa: E402
big = os.path.join(SCRATCH, "big.AppImage")
with open(big, "wb") as fh:
    fh.truncate(400 << 20)                     # sparse: larger than what's backed up
desk = os.path.join(SCRATCH, "app.desktop")
open(desk, "w").write("Exec=/old\n")
r = recipes.prepare(f"sed -i 's|/old|/new|g' -- {desk} && chmod +x -- {big}", sh=lambda c, **k: (0, ""))
check("a sed script with | delimiters and chmod on a big file are both undoable (file backed up, old mode restored)",
      r.reversible and any(b[0] == desk for b in r.backups) and any(u.startswith("chmod ") and big in u for u in r.undo),
      (r.reversible, r.why_not, r.undo))

# ── the sentinel doesn't investigate the same kernel warning again and again ──
from core.doctor import sentinel as SN  # noqa: E402
started = []
clock = {"t": 1000.0}
mem = os.path.join(SCRATCH, "triaged.json")
tr = SN.Triage(start=lambda s: started.append(s), clock=lambda: clock["t"], memory_path=mem)
ev = SN.Event(at=0, source="journal", subsystem="network", signature="warning net/mac80211/rx.c ieee80211_rx_list",
              severity="error", title="WARNING: net/mac80211/rx.c:5601 at ieee80211_rx_list")
tr.handle(ev, True)
clock["t"] += 3 * 3600
tr2 = SN.Triage(start=lambda s: started.append(s), clock=lambda: clock["t"], memory_path=mem)   # after a restart
check("the same warning is investigated once a week, also across restarts",
      len(started) == 1 and tr2.decide(ev, True).startswith("investigated this same message"), tr2.decide(ev, True))

# ── firmware evidence: what the kernel loaded settles "missing firmware" ──
from core.doctor import hwmap  # noqa: E402
hwmap._fw_log["lines"] = ["rtw89_8852bte 0000:05:00.0: loaded firmware rtw89/rtw8852bt_fw.bin",
                          "iwlwifi 0000:00:14.3: Direct firmware load for iwlwifi-x.ucode failed with error -2"]
check("the hardware map says the kernel loaded a device's firmware (or that it failed)",
      "firmware loaded by the kernel" in hwmap.firmware_loaded("rtw89_8852bte", "0000:05:00.0")
      and "FAILED" in hwmap.firmware_loaded("iwlwifi"))

# ── "stop thinking" ends the planner's kept lease: the next job must not inherit the cancel (2026-11-25 log) ──
import threading  # noqa: E402
from core import task_brain as TB  # noqa: E402


class _FSlot:
    def release(self, lease):
        lease.released = True


class _FLease:
    def __init__(self):
        self.slot, self.released, self.cancelled = _FSlot(), False, threading.Event()


_l = _FLease()
TB._held["lease"] = _l
_healthy = TB.shared_ask() is not None
_l.cancelled.set()
check("a cancelled planner lease is released, never lent to the next job",
      _healthy and TB.shared_ask() is None and _l.released and TB._held["lease"] is None)

# ── the planner's lease is released after the plan even when a step used it late (7 min "Still planning", 2026-11-25)
import time as _time  # noqa: E402


class _FLease2(_FLease):
    calling = False

    def chat(self, *a, **k):
        self.calling = True         # a plan step thinking with the planner's model, across the timer's firing
        _time.sleep(0.4)
        self.calling = False
        return "ok"


TB.IDLE_RELEASE = 0.3
_l2 = _FLease2()
with TB._lock:
    TB._held.update(lease=_l2, last=_time.time())
    TB._arm_release()
_time.sleep(0.1)
TB.shared_ask()("s", "u")           # starts 0.1 s in: the timer fires mid-call and must look again later
_time.sleep(1.2)
check("the planner's model is released once idle, even after a step used it late",
      _l2.released and TB._held["lease"] is None, (_l2.released, TB._held["lease"]))

# ── every caller of the everyday model sends the same load options (a difference reloads it: 25 reloads in 20 min
# on 2026-11-25, from num_ctx 32768 + num_thread on screen tasks) ──
import re as _re  # noqa: E402
from core import llm as LLM  # noqa: E402
from core.specialists import slot as SLOTM  # noqa: E402

LOAD_KEYS = {"num_ctx", "num_thread", "num_gpu", "num_batch", "main_gpu", "use_mmap", "use_mlock", "low_vram",
             "f16_kv", "numa"}
seen = {"tool server": {k: v for k, v in LLM.ollama_options(100, 0.1).items() if k in LOAD_KEYS}}
_cfg = open(os.path.join(ROOT, "daemon-rs", "src", "config.rs")).read()
_llm_rs = open(os.path.join(ROOT, "daemon-rs", "src", "llm_client.rs")).read()
_opts = _re.search(r'"options": \{(.*?)\}', _llm_rs[_llm_rs.index("fn ollama_body"):], _re.S).group(1)
seen["daemon"] = {"num_ctx": int(_re.search(r"pub const LLM_CTX: i32 = (\d+);", _cfg).group(1))}
seen["daemon"].update({k: "?" for k in _re.findall(r'"(\w+)":', _opts) if k in LOAD_KEYS - {"num_ctx"}})


class _Stop(Exception):
    pass


def _grab(url, json=None, **kw):
    seen["shared lease"] = {k: v for k, v in json["options"].items() if k in LOAD_KEYS}
    raise _Stop


_post = SLOTM.requests.post
SLOTM.requests.post = _grab
try:
    SLOTM._stream_chat(LLM.TEXT_MODEL, [{"role": "user", "content": "x"}], think=False, json_mode=False, max_tokens=5,
                       temperature=0.1, timeout=5, on_chunk=lambda n: None, holder={}, ctx=LLM.NUM_CTX)
except _Stop:
    pass
finally:
    SLOTM.requests.post = _post
check("the daemon, the tool server and borrowed calls load the everyday model with the same options",
      len({tuple(sorted(v.items())) for v in seen.values()}) == 1, seen)

print(f"\n{total - failures}/{total} passed  (scratch: {SCRATCH})")
sys.exit(1 if failures else 0)
