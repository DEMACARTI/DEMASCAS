#!/usr/bin/env python3
"""Offline checks for core/specialists — fake model, fake memory readings, scratch DEMASCAS_HOME.

    ../venv/bin/python scripts/specialist_check.py

Real: the sandbox (bubblewrap), python-pptx + LibreOffice renders, Chromium renders.
Fake: Ollama (scripted replies), /proc/meminfo, nvidia-smi, the clock where it matters.
"""

import json
import os
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
SCRATCH = tempfile.mkdtemp(prefix="demascas-specialist-check-")
os.environ["DEMASCAS_HOME"] = os.path.join(SCRATCH, "home")
os.environ["DEMASCAS_SPECIALIST_OUT"] = os.path.join(SCRATCH, "out")
os.environ["DEMASCAS_NO_UI"] = "1"
os.environ["DEMASCAS_SAFETY_ROOT"] = os.path.join(SCRATCH, "root")
os.environ["DEMASCAS_SAFETY_NO_TIMER"] = "1"

import core.research as _research_mod
_research_mod.answer = lambda *a, **k: {'answered': False, 'sentences': [], 'sources': []}
from core.specialists import budget, packs, runner, sandbox, slot as S, verify  # noqa: E402

GB = 1 << 30
results = []


def ok(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {detail}" if detail and not cond else ""))


# ── a fake Ollama ───────────────────────────────────────────────
class FakeOllama:
    def __init__(self, replies=None, mem=16 * GB):
        self.replies = list(replies or [])
        self.mem = mem
        self.loaded = []
        self.unloaded = []
        self.calls = []
        self.rewarmed = 0
        self.slow = 0.0

    def slot(self, sizes=None, vram=7.5 * GB, tiers=None):
        sizes = sizes or {"big:35b": 22 * GB, "mid:9b": 6 * GB}
        tiers = tiers or {"big": ["big:35b"], "mid": ["mid:9b"]}
        return S.Slot(meminfo=lambda: {"MemAvailable": self.mem}, vram_free=lambda: int(vram),
                      installed=lambda: dict(sizes), chat=self.chat, unload=self.unload,
                      loaded=lambda: [{"name": m, "size_vram": 3 * GB} for m in self.loaded],
                      rewarm=self.rewarm, swap_in=lambda: 0, tiers_fn=lambda: tiers, watch_every=0.05)

    def chat(self, model, messages, *, on_chunk, holder, **kw):
        self.calls.append((model, messages, kw))
        if model not in self.loaded:
            self.loaded.append(model)
        for i in range(int(self.slow * 20)):
            time.sleep(0.05)
            on_chunk(i + 1)
        on_chunk(1)
        r = self.replies.pop(0) if self.replies else ""
        return r(messages) if callable(r) else r

    def unload(self, m):
        self.unloaded.append(m)
        if m in self.loaded:
            self.loaded.remove(m)
        return True

    def rewarm(self):
        self.rewarmed += 1


# ── 1. the slot ─────────────────────────────────────────────────
def test_slot():
    f = FakeOllama(mem=16 * GB)
    s = f.slot()
    fits, why = s.fit("big:35b")
    ok("slot: a 22 GB MoE fits with 16 GB free (mapped weights)", fits, why)
    f.mem = 9 * GB
    m, tier, note = s.pick("big")
    ok("slot: falls back to the mid tier when RAM is short, and says so",
       m == "mid:9b" and tier == "mid" and "smaller thinker" in note, f"{m} {tier} {note}")
    f.mem = 3 * GB
    try:
        s.acquire("t", "big")
        ok("slot: nothing fits → MemoryPressure", False)
    except S.MemoryPressure:
        ok("slot: nothing fits → MemoryPressure", True)
    f.mem = 16 * GB
    f.loaded = ["qwen3.5:4b"]
    lease = s.acquire("t", "big", skill="slides")
    ok("slot: acquiring unloads the everyday model", "qwen3.5:4b" in f.unloaded)
    st = s.status()
    ok("slot: status shows who holds it", st["busy"] and st["skill"] == "slides" and st["model"] == "big:35b", st)
    f.replies = ["hello"]
    ok("slot: chat goes to the leased model", lease.chat("", "hi") == "hello" and f.calls[-1][0] == "big:35b")
    lease.release()
    ok("slot: release unloads the specialist and rewarms the everyday model",
       "big:35b" in f.unloaded and f.rewarmed == 1 and not s.busy())

    # memory pressure mid-call → abort + unload
    f = FakeOllama(mem=16 * GB)
    s = f.slot()
    lease = s.acquire("t", "big")
    f.slow = 2.0
    threading.Timer(0.2, lambda: setattr(f, "mem", 1 * GB)).start()
    try:
        lease.chat("", "long job")
        ok("slot: RAM running out mid-call aborts it", False)
    except S.MemoryPressure as e:
        ok("slot: RAM running out mid-call aborts it", "RAM ran low" in str(e) and "big:35b" in f.unloaded, str(e))
    lease.release()

    # cancel
    f = FakeOllama(mem=16 * GB)
    s = f.slot()
    lease = s.acquire("t", "big")
    f.slow = 2.0
    threading.Timer(0.2, lease.cancelled.set).start()
    try:
        lease.chat("", "x")
        ok("slot: cancel stops a running call", False)
    except S.Cancelled:
        ok("slot: cancel stops a running call", True)
    lease.release()

    # urgent preemption: the specialist steps aside, then finishes its call
    f = FakeOllama(mem=16 * GB, replies=["urgent answer", "finished"])   # the preempted call never got a reply
    s = f.slot()
    spec = s.acquire("specialist", "big", skill="slides")
    f.slow = 1.0
    got = {}

    def urgent():
        time.sleep(0.15)
        l2 = s.acquire("troubleshooter", "mid", urgent=True, timeout=10)
        f.slow = 0
        got["urgent_model"] = l2.model
        got["urgent"] = l2.chat("", "fix tts")
        l2.release()
    t = threading.Thread(target=urgent)
    t.start()
    res = spec.chat("", "design")
    t.join(5)
    ok("slot: an urgent job preempts a specialist, which then redoes its call",
       got.get("urgent") == "urgent answer" and got.get("urgent_model") == "mid:9b" and res == "finished"
       and spec.model == "big:35b", f"{got} {res}")
    spec.release()

    # non-urgent waits
    f = FakeOllama(mem=16 * GB)
    s = f.slot()
    a = s.acquire("a", "big")
    try:
        s.acquire("b", "big", timeout=0.3)
        ok("slot: a second job waits for the first", False)
    except TimeoutError:
        ok("slot: a second job waits for the first", True)
    a.release()

    # thinking budget: thinking is cut, then the model answers from its notes without thinking
    f = FakeOllama(mem=16 * GB)

    def budget_chat(model, messages, *, on_chunk, holder, **kw):
        f.calls.append((model, messages, kw))
        if kw.get("think_budget"):
            for i in range(5):
                on_chunk(i + 1)
            holder["n"] = 5
            holder["thinking_cut"] = "notes: try a two-pointer scan"
            return ""
        on_chunk(1)
        return "ANSWER: 42"
    f.chat = budget_chat
    s = f.slot()
    lease = s.acquire("t", "big")
    out = lease.chat("sys", "q", think=3000)
    first, second = f.calls[-2], f.calls[-1]
    ok("slot: a thinking budget hands the notes to a no-thinking answer",
       out == "ANSWER: 42" and first[2].get("think") is True and first[2].get("think_budget") == 3000
       and second[2].get("think") is False and "think_budget" not in second[2]
       and "two-pointer" in second[1][-1]["content"] and lease.tokens == 6, f"{out} {f.calls[-2:]}")
    lease.release()

    # a preferred model that isn't in the tier list (a skill's own model) is used when installed
    f = FakeOllama(mem=16 * GB)
    s = f.slot(sizes={"big:35b": 22 * GB, "mid:9b": 6 * GB, "coder:30b": 19 * GB})
    m, tier, _ = s.pick("big", prefer="coder:30b")
    m2, _, _ = s.pick("big", prefer="missing:1b")
    ok("slot: a skill's preferred model goes first when installed, else the tier's", m == "coder:30b" and m2 == "big:35b",
       f"{m} {m2}")

    # start small, escalate: mid → big keeps the same lease
    f = FakeOllama(mem=16 * GB, replies=["small", "big"])
    s = f.slot()
    lease = s.acquire("t", "mid")
    a1 = lease.chat("", "x")
    changed = lease.upgrade("big")
    a2 = lease.chat("", "x")
    ok("slot: upgrade swaps mid → big mid-job", changed and a1 == "small" and a2 == "big" and lease.model == "big:35b"
       and "mid:9b" in f.unloaded and s.busy() and f.rewarmed == 0, f"{lease.model} {f.unloaded}")
    lease.release()


# ── 2. budget ───────────────────────────────────────────────────
def test_budget():
    good, _ = budget.can_add(1 * GB, used=10 * GB, free=80 * GB)
    bad_free, why1 = budget.can_add(35 * GB, used=0, free=80 * GB)
    bad_budget, why2 = budget.can_add(5 * GB, used=43 * GB, free=200 * GB)
    ok("budget: a small install fits", good)
    ok("budget: refuses an install that leaves < 50 GB free", not bad_free and "50 GB" in why1, why1)
    ok("budget: refuses going over the 45 GB budget", not bad_budget and "budget" in why2, why2)


# ── 3. packs ────────────────────────────────────────────────────
def test_packs():
    P = packs.load_all()
    ok("packs: all 11 load and validate", len(P) == 11 and all(not packs.validate(p) for p in P.values()),
       sorted(P))
    cases = {"make a presentation about solar panels": "slides", "design a poster for my gig": "poster",
             "write verilog for a counter": "verilog", "design a pcb for a 555 blinker": "pcb",
             "what is the integral of x^2": "math", "think hard about buying a car": "reason",
             "analyze this spreadsheet sales.csv": "data", "draw a flowchart of login": "diagram",
             "3d model a phone stand": "cad3d", "write a report on climate": "document",
             "write a python function that parses dates": "code"}
    wrong = {t: (packs.match(t, P)[0] or {}).get("name") for t, want in cases.items()
             if (packs.match(t, P)[0] or {}).get("name") != want}
    ok("packs: requests pick the right skill", not wrong, wrong)
    d = os.path.join(SCRATCH, "badskills", "x")
    os.makedirs(d)
    json.dump({"name": "x", "title": "x", "kind": "files", "triggers": ["x"], "verify": [{"check": "nope"}]},
              open(os.path.join(d, "pack.json"), "w"))
    ok("packs: a broken pack is skipped, not loaded", packs.load_all(os.path.dirname(d)) == {})


# ── 4. sandbox ──────────────────────────────────────────────────
def test_sandbox():
    if not sandbox.available():
        return ok("sandbox: bubblewrap installed", False)
    d = tempfile.mkdtemp(dir=SCRATCH)
    victim = os.path.join(SCRATCH, "victim.txt")
    open(os.path.join(d, "t.py"), "w").write(
        "import socket, os\n"
        "try:\n socket.create_connection(('1.1.1.1', 80), timeout=2); print('NET')\nexcept OSError: print('nonet')\n"
        f"try:\n open({victim!r}, 'w').write('x'); print('wrote-outside')\nexcept OSError: print('ro')\n"
        "try:\n open(os.path.expanduser('~/../../etc/passwd-x'), 'w'); print('ETC')\nexcept OSError: print('etc-ro')\n"
        f"print('docs', os.path.exists({os.path.expanduser('~/Documents')!r}), os.path.exists({os.path.expanduser('~/.ssh')!r}))\n"
        "open('mine.txt', 'w').write('ok')\n")
    r = sandbox.python("t.py", d, timeout=20)
    ok("sandbox: no network", "nonet" in r["stdout"] and "NET" not in r["stdout"], r)
    ok("sandbox: writes outside the job folder never reach the disk", not os.path.exists(victim), r["stdout"])
    ok("sandbox: the job folder is writable", open(os.path.join(d, "mine.txt")).read() == "ok")
    ok("sandbox: the user's Documents and ~/.ssh aren't visible", "docs False False" in r["stdout"], r["stdout"])
    open(os.path.join(d, "loop.py"), "w").write("while True: pass\n")
    r = sandbox.python("loop.py", d, timeout=3)
    ok("sandbox: an endless loop is stopped", r["timeout"] or not r["ok"])


# ── 5. checks ───────────────────────────────────────────────────
class Ctx:
    def __init__(self, work, inputs=None, task="t"):
        self.work, self.inputs, self.task = work, inputs or {}, task
        self.images, self.pdfs, self.lease, self.pack = [], [], None, None


GOOD_DECK = """
from pptx import Presentation
from pptx.util import Inches, Pt
p = Presentation(); p.slide_width = Inches(13.333); p.slide_height = Inches(7.5)
for i in range(3):
    s = p.slides.add_slide(p.slide_layouts[6])
    b = s.shapes.add_textbox(Inches(1), Inches(1), Inches(11), Inches(1.5)); tf = b.text_frame; tf.word_wrap = True
    tf.paragraphs[0].text = f"Slide {i + 1}: a clear title"; tf.paragraphs[0].runs[0].font.size = Pt(36)
    b = s.shapes.add_textbox(Inches(1), Inches(3), Inches(11), Inches(3)); tf = b.text_frame; tf.word_wrap = True
    tf.paragraphs[0].text = "One short point"; tf.paragraphs[0].runs[0].font.size = Pt(22)
p.save("presentation.pptx")
"""
BAD_DECK = """
from pptx import Presentation
from pptx.util import Inches, Pt
p = Presentation(); p.slide_width = Inches(13.333); p.slide_height = Inches(7.5)
s = p.slides.add_slide(p.slide_layouts[6])
b = s.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(1))
b.text_frame.text = "This line is far too long and has no wrapping so it runs right off the side of the slide " * 2
b.text_frame.paragraphs[0].runs[0].font.size = Pt(32)
t = s.shapes.add_textbox(Inches(1), Inches(4), Inches(4), Inches(1)); t.text_frame.text = "tiny footnote"
t.text_frame.paragraphs[0].runs[0].font.size = Pt(8)
p.slides.add_slide(p.slide_layouts[6])   # empty
p.save("presentation.pptx")
"""


def _build(src, name="build.py"):
    d = tempfile.mkdtemp(dir=SCRATCH)
    open(os.path.join(d, name), "w").write(src)
    r = sandbox.python(name, d, timeout=60)
    return d, r


def test_checks():
    d, r = _build(GOOD_DECK)
    c = Ctx(d, {"slides": 3})
    a = verify.check_office_render(c, {})
    b = verify.check_slide_layout(c, {"min_font_pt": 14})
    ok("checks: a clean deck renders and passes the layout check", r["ok"] and a["ok"] and b["ok"] and c.images,
       (r["stderr"][-200:], a, b))
    d, r = _build(BAD_DECK)
    c = Ctx(d, {"slides": 2})
    verify.check_office_render(c, {})
    b = verify.check_slide_layout(c, {"min_font_pt": 14})
    txt = " | ".join(b["problems"])
    ok("checks: a bad deck fails — off the edge, tiny text, empty slide",
       not b["ok"] and "doesn't wrap" in txt and "8 pt" in txt and "empty" in txt, txt)

    d = tempfile.mkdtemp(dir=SCRATCH)
    open(os.path.join(d, "poster.html"), "w").write(
        "<html><body style='margin:0;width:400px;height:600px;overflow:hidden;font-family:Inter'>"
        "<div style='width:400px;height:600px;background:#123;color:#fff;padding:40px;box-sizing:border-box'>"
        "<h1 style='font-size:48px;margin:0'>Big Gig</h1><p style='font-size:20px'>Friday 8 pm</p></div>"
        "<script>document.body.innerHTML='hacked'</script></body></html>")
    c = Ctx(d, {"size": "400x600px"})
    r = verify.check_html_render(c, {"file": "poster.html"})
    ok("checks: a clean poster renders (scripts stripped) and passes", r["ok"] and os.path.exists(os.path.join(d, "poster.png")), r)
    open(os.path.join(d, "poster.html"), "w").write(
        "<html><body style='margin:0;width:400px;height:600px;font-family:Inter'>"
        "<div style='position:absolute;left:300px;top:20px;font-size:40px;white-space:nowrap'>Way off the side</div>"
        "<div style='position:absolute;left:20px;top:200px;font-size:30px'>Overlap A text</div>"
        "<div style='position:absolute;left:24px;top:205px;font-size:30px'>Overlap B text</div>"
        "<p style='position:absolute;top:500px;font-size:8px'>tiny</p>"
        "<p style='position:absolute;top:540px;color:#eee;background:#fff;font-size:20px'>pale</p></body></html>")
    r = verify.check_html_render(c, {"file": "poster.html"})
    txt = " | ".join(r["problems"] + r["soft"])
    ok("checks: a bad poster fails — off the edge, overlap, tiny text, low contrast",
       not r["ok"] and "edge" in txt and "overlaps" in txt and "too small" in txt and "contrast" in txt, txt)

    d = tempfile.mkdtemp(dir=SCRATCH)
    open(os.path.join(d, ".build.log"), "w").write("ERC: 2 errors found\n")
    c = Ctx(d)
    ok("checks: the log check catches ERC errors",
       not verify.check_log(c, {"fail_if": r"\b[1-9]\d* errors? found"})["ok"])
    open(os.path.join(d, ".build.log"), "w").write("all good\nTEST PASSED\n")
    ok("checks: the log check passes a passing testbench", verify.check_log(c, {"pass_if": "TEST PASSED"})["ok"])
    r = verify.check_command(c, {"run": ["bash", "-c", "echo 3 tests; exit 1"], "name": "tests"})
    ok("checks: a failing command check reports its output", not r["ok"] and "3 tests" in r["problems"][0])

    ok("answers: 391 == 391.0", runner.same_answer("391", "The answer is 391.0") is True)
    ok("answers: 391 != 392", runner.same_answer("391", "392") is False)
    ok("answers: x = 2 or 3 matches 3, 2", runner.same_answer("x = 2 or x = 3", "3 and 2") is True)
    ok("answers: check.py PASS / FAIL / value", runner.check_verdict("CHECK: PASS", "5")[0] is True and
       runner.check_verdict("CHECK: FAIL off by one", "5")[0] is False and runner.check_verdict("CHECK: 5.0", "5")[0] is True)

    t = "<<<FILE ../evil.py>>>\nx\n<<<END>>>\n<<<FILE /etc/x>>>\nx\n<<<END>>>\n<<<FILE ok.py>>>\n```python\nprint(1)\n```\n<<<END>>>"
    ok("parse: unsafe file names are dropped, fences stripped", runner.parse_files(t) == {"ok.py": "print(1)\n"},
       runner.parse_files(t))
    ns = runner.next_steps_from('<<<NEXT_STEPS>>>\n[{"title": "Install it", "kind": "command", "command": "pip install x"},'
                                '{"title": "Plug it in", "kind": "manual"}, {"kind": "command"}]\n<<<END>>>')
    tb = ('the build failed:\nTraceback (most recent call last):\n  File "/tmp/x/work/build.py", line 3\n'
          "AttributeError: 'TextFrame' object has no attribute 'remove_paragraph'")
    sp = runner.speakable(tb)
    ok("speech: a traceback becomes one short sentence", sp.startswith("the build script crashed (AttributeError")
       and "/tmp" not in sp and len(sp) <= 141, sp)
    t2 = "<<<SUMMARY>>>\nA deck.\n<<<NEXT_STEPS>>>\n[{\"title\": \"Run it\", \"kind\": \"command\", \"command\": \"python build.py\"}," \
         "{\"title\": \"Rehearse\", \"kind\": \"manual\"}]\n<<<END>>>"
    ok("parse: an unclosed SUMMARY stops at the next block; 'run build.py' isn't a next step",
       runner.block(t2, "SUMMARY") == "A deck." and runner.next_steps_from(t2, ["build.py"]) == [{"title": "Rehearse", "kind": "manual"}],
       (runner.block(t2, "SUMMARY"), runner.next_steps_from(t2, ["build.py"])))
    ok("parse: next steps become plan steps", ns == [{"title": "Install it", "kind": "command", "command": "pip install x"},
                                                      {"title": "Plug it in", "kind": "manual"}], ns)


# ── 6. the runner ───────────────────────────────────────────────
def _pack(name="tst", **kw):
    d = os.path.join(SCRATCH, "skills", name)
    os.makedirs(d, exist_ok=True)
    open(os.path.join(d, "prompt.md"), "w").write("Write out.txt.")
    p = packs.Pack({"name": name, "title": "tester", "kind": "files", "tier": "big", "think": False,
                    "triggers": [name], "files": ["make.py"], "build": ["{py}", "make.py"], "produces": ["out.txt"],
                    "verify": [{"check": "log", "pass_if": "GOOD", "explain": "not good"}], "max_rounds": 3,
                    "inputs": {"n": {"default": 3}}, "requires": {}, "deliver": {"folder": "Tests", "open": "out.txt"},
                    "dir": d, **kw})
    return p


def _files(code, summary="made it", steps=""):
    return f"<<<FILE make.py>>>\n{code}\n<<<END>>>\n<<<SUMMARY>>>\n{summary}\n<<<END>>>\n" + steps


def test_runner():
    said = []
    f = FakeOllama(replies=[
        _files("raise SystemExit('broken')"),
        _files("open('out.txt','w').write('x'); print('GOOD')", "a test file",
               '<<<NEXT_STEPS>>>\n[{"title": "Print it", "kind": "manual"}]\n<<<END>>>'),
    ])
    s = f.slot()
    job = runner.Job(_pack(), "make a test file", slot=s, fill=lambda p, t: {}, announce=said.append,
                     remember=lambda j, o: said.append("remembered"))
    out = job.run()
    second = f.calls[1][1][-1]["content"]
    ok("runner: a broken build is fed back and repaired", out["state"] == "done" and out["round"] == 2
       and "broken" in second and "make.py" in second, (out, second[-300:]))
    ok("runner: the model is unloaded and the everyday one rewarmed afterwards", not s.busy() and f.rewarmed == 1)
    ok("runner: the result is delivered (journaled) and stored",
       os.path.exists(os.path.join(out["folder"], "out.txt")) and os.path.exists(os.path.join(job.dir, "report.md"))
       and os.path.exists(os.path.join(job.dir, "result.json")) and "remembered" in said, out)
    ok("runner: next steps are kept for a plan", out["next_steps"] == [{"title": "Print it", "kind": "manual"}])
    ok("runner: the speech offers to open it and mentions the next steps",
       "ready" in out["speech"] and "next step" in out["speech"] and "open it" in out["speech"], out["speech"])
    from core.safety import journal
    ok("runner: 'undo that' would remove the delivered folder",
       any("created" in e["title"] and e.get("origin") == "specialist" for e in journal.all_entries()))

    f = FakeOllama(replies=[_files("open('out.txt','w').write('x'); print('meh')")] * 5)
    job = runner.Job(_pack(), "make a test file", slot=f.slot(), fill=lambda p, t: {}, announce=said.append,
                     remember=lambda j, o: None)
    out = job.run()
    ok("runner: never passing → a draft that says what still fails, never 'done'",
       out["state"] == "draft" and "still fail" in out["speech"] and len(job.rounds) == 3, out["speech"])

    f = FakeOllama(replies=["no files here"] * 6)
    out = runner.Job(_pack(), "x", slot=f.slot(), fill=lambda p, t: {}, announce=said.append, remember=lambda j, o: None).run()
    ok("runner: a reply in the wrong format counts as a failure (with 3 extra tries)", out["state"] == "failed"
       and "format" in out["problems"][0] and len(f.calls) == 6, out)
    f = FakeOllama(replies=[_files("raise SystemExit('a')"), _files("raise SystemExit('b')"),
                            _files("open('out.txt','w').write('x'); print('GOOD')")])
    out = runner.Job(_pack(max_rounds=1), "x", slot=f.slot(), fill=lambda p, t: {}, announce=said.append,
                     remember=lambda j, o: None).run()
    edit = ("<<<EDIT make.py>>>\n<<<FIND>>>\nraise SystemExit('typo')\n<<<REPLACE>>>\n"
            "open('out.txt','w').write('x'); print('GOOD')\n<<<END>>>")
    f2 = FakeOllama(replies=[_files("raise SystemExit('typo')"), edit])
    o2 = runner.Job(_pack(), "x", slot=f2.slot(), fill=lambda p, t: {}, announce=said.append,
                    remember=lambda j, o: None).run()
    ok("runner: a crash is repaired with a quick find/replace edit", o2["state"] == "done"
       and "<<<EDIT" in f2.calls[1][1][-1]["content"], o2)
    bad_edit = "<<<EDIT make.py>>>\n<<<FIND>>>\nnot in the file\n<<<REPLACE>>>\nx\n<<<END>>>"
    f3 = FakeOllama(replies=[_files("raise SystemExit('typo')"), bad_edit,
                             _files("open('out.txt','w').write('x'); print('GOOD')")])
    o3 = runner.Job(_pack(), "x", slot=f3.slot(), fill=lambda p, t: {}, announce=said.append,
                    remember=lambda j, o: None).run()
    ok("runner: an edit that doesn't match is reported back", o3["state"] == "done"
       and "appears 0 times" in f3.calls[2][1][-1]["content"], f3.calls[2][1][-1]["content"][-300:] if len(f3.calls) > 2 else o3)
    f4 = FakeOllama(replies=[_files("open('out.txt','w').write('x'); print('meh')"), _files("raise SystemExit('x')"),
                             _files("raise SystemExit('y')")])
    o4 = runner.Job(_pack(max_rounds=1), "x", slot=f4.slot(), fill=lambda p, t: {}, announce=said.append,
                    remember=lambda j, o: None).run()
    ok("runner: a round that built something beats later crashes", o4["state"] == "draft" and o4["round"] == 1, o4)
    ok("runner: build crashes don't use up the design rounds", out["state"] == "done" and len(f.calls) == 3, out)

    # faster repairs: no thinking first, a short think budget next; failing checks fixed with edits; the
    # prompt keeps brief → files first (cache-friendly), the problems last
    fix = ("<<<EDIT make.py>>>\n<<<FIND>>>\nprint('meh')\n<<<REPLACE>>>\nprint('GOOD')\n<<<END>>>")
    f5 = FakeOllama(replies=[_files("open('out.txt','w').write('x'); print('meh')"), fix])
    o5 = runner.Job(_pack(think_plan=[False, 3000, True], repair="edit"), "x", slot=f5.slot(),
                    fill=lambda p, t: {}, announce=said.append, remember=lambda j, o: None).run()
    p2 = f5.calls[1][1][-1]["content"] if len(f5.calls) > 1 else ""
    ok("runner: think_plan — round 1 doesn't think, round 2 thinks with a budget",
       len(f5.calls) == 2 and f5.calls[0][2].get("think") is False and f5.calls[1][2].get("think") is True
       and f5.calls[1][2].get("think_budget") == 3000, [c[2] for c in f5.calls])
    ok("runner: failing checks are repaired with edits, files before problems in the prompt",
       o5["state"] == "done" and "<<<EDIT" in p2 and 0 < p2.find("# Your files") < p2.find("Fix these problems"),
       (o5.get("state"), p2[-400:]))

    # start small, escalate: round 1 on the mid model, the big one after the checks failed
    f6 = FakeOllama(replies=[_files("open('out.txt','w').write('x'); print('meh')"),
                             _files("open('out.txt','w').write('x'); print('GOOD')")])
    o6 = runner.Job(_pack(start_tier="mid"), "x", slot=f6.slot(), fill=lambda p, t: {}, announce=said.append,
                    remember=lambda j, o: None).run()
    ok("runner: start_tier mid → escalates to the big model when the checks fail",
       o6["state"] == "done" and [c[0] for c in f6.calls] == ["mid:9b", "big:35b"] and o6["model"] == "big:35b",
       ([c[0] for c in f6.calls], o6.get("model")))

    # the code cascade: the coder writes; still failing after 2 design rounds → the reason model takes over
    from core.specialists import slot as slot_mod
    orig = dict(slot_mod.DEFAULT_ROLES)
    slot_mod.DEFAULT_ROLES.update(code="coder:30b", reason="big:35b")
    meh = _files("open('out.txt','w').write('x'); print('meh')")
    f8 = FakeOllama(replies=[meh, meh, _files("open('out.txt','w').write('x'); print('GOOD')")])
    o8 = runner.Job(_pack(role="code", escalate_role="reason", max_rounds=4), "x",
                    slot=f8.slot(sizes={"big:35b": 22 * GB, "mid:9b": 6 * GB, "coder:30b": 19 * GB}),
                    fill=lambda p, t: {}, announce=said.append, remember=lambda j, o: None).run()
    slot_mod.DEFAULT_ROLES.clear()
    slot_mod.DEFAULT_ROLES.update(orig)
    ok("runner: code cascade — the coder writes, and after 2 failing rounds the stronger model takes over",
       [c[0] for c in f8.calls] == ["coder:30b", "coder:30b", "big:35b"] and o8["state"] == "done",
       ([c[0] for c in f8.calls], o8.get("state")))

    # content skills get checked facts from research in their brief
    rp = _pack("res", research=True)
    facts = {"answered": True, "sentences": [{"text": "Canberra is Australia's capital.", "confirmed": True, "sources": [1, 2]}],
             "sources": [{"n": 1, "url": "https://en.wikipedia.org/wiki/Canberra"}, {"n": 2, "url": "https://britannica.com/x"}]}
    f9 = FakeOllama(replies=[_files("open('out.txt','w').write('x'); print('GOOD')")])
    j9 = runner.Job(rp, "a poster about Australia", slot=f9.slot(), fill=lambda p, t: {}, announce=said.append,
                    remember=lambda j, o: None, research=lambda *a, **k: facts)
    j9.run()
    first = f9.calls[0][1][-1]["content"]
    ok("runner: content skills get checked facts (with sources) in the brief",
       "Checked facts" in first and "Canberra is Australia's capital" in first and "wikipedia.org" in first, first[:400])

    # a skill's own model (the coder for code) is preferred when it's installed
    f7 = FakeOllama(replies=[_files("open('out.txt','w').write('x'); print('GOOD')")])
    o7 = runner.Job(_pack(model="coder:30b"), "x",
                    slot=f7.slot(sizes={"big:35b": 22 * GB, "mid:9b": 6 * GB, "coder:30b": 19 * GB}),
                    fill=lambda p, t: {}, announce=said.append, remember=lambda j, o: None).run()
    ok("runner: a skill's preferred model is used when installed", o7.get("model") == "coder:30b", o7.get("model"))

    # answers
    ap = _pack("ans", kind="answer", samples=2, files=[], build=[], produces=[], verify=[])
    good = ("<<<ANSWER>>>\n391\n<<<END>>>\n<<<WORKING>>>\n17*23\n<<<END>>>\n"
            "<<<FILE check.py>>>\nprint('CHECK:', 17*23)\n<<<END>>>")
    f = FakeOllama(replies=[good, good])
    out = runner.Job(ap, "what is 17*23", slot=f.slot(), fill=lambda p, t: {}, announce=said.append,
                     remember=lambda j, o: None).run()
    ok("answers: two agreeing, checked solutions → high confidence", out["state"] == "done"
       and out["confidence"] == "high" and out["answer"] == "391", out)
    wrong = good.replace("391", "392").replace("17*23)", "17*23+1)")
    judge = '{"correct": "A", "answer": "391", "why": "B added one"}'
    f = FakeOllama(replies=[good, wrong, judge])
    out = runner.Job(ap, "what is 17*23", slot=f.slot(), fill=lambda p, t: {}, announce=said.append,
                     remember=lambda j, o: None).run()
    ok("answers: disagreeing solutions go to a judge", out["answer"] == "391" and "disagreed" in out["how"], out)
    bad = ("<<<ANSWER>>>\n5\n<<<END>>>\n<<<WORKING>>>\nguess\n<<<END>>>\n"
           "<<<FILE check.py>>>\nprint('CHECK: FAIL it is 6')\n<<<END>>>")
    fixed = bad.replace("5", "6").replace("FAIL it is 6", "PASS")
    f = FakeOllama(replies=[bad, fixed, fixed])
    out = runner.Job(ap, "q", slot=f.slot(), fill=lambda p, t: {}, announce=said.append, remember=lambda j, o: None).run()
    ok("answers: a failed self-check triggers a re-solve with what it found",
       out["answer"] == "6" and "FAIL it is 6" in f.calls[1][1][-1]["content"], out)

    # memory pressure → failed with a clear reason, slot freed
    f = FakeOllama(mem=2 * GB)
    out = runner.Job(_pack(), "x", slot=f.slot(), fill=lambda p, t: {}, announce=said.append,
                     remember=lambda j, o: None).run()
    ok("runner: not enough memory → a clear failure, nothing loaded", out["state"] == "failed"
       and "responsive" in out["speech"], out.get("speech"))


# ── 7. tools ────────────────────────────────────────────────────
def test_tools():
    import core.specialists as sp
    r = sp.ask_specialist("")
    ok("tools: an empty task asks what to do", r.startswith("[?]"))
    r = sp.ask_specialist("analyze this spreadsheet")
    ok("tools: the data skill asks which file", "Which file" in r, r)
    f = FakeOllama()
    s = f.slot()
    old = S.SLOT
    S.SLOT = s
    try:
        lease = s.acquire("specialist", "big", skill="slides")
        with sp._lock:
            sp._state["job"] = type("J", (), {"pack": {"title": "presentation designer"}, "status": "designing"})()
        lease.eta = 180
        speech = sp.busy_speech()
        ok("tools: while busy, the daemon is told what to say instead of calling the LLM",
           "presentation designer" in speech and "3 more minutes" in speech and "stop thinking" in speech, speech)
        lease.release()
        with sp._lock:
            sp._state["job"] = None
        ok("tools: not busy → no busy speech", sp.busy_speech() == "")
    finally:
        S.SLOT = old
    ok("tools: next steps without a job say so", sp.specialist_next_steps().startswith("[-]"))
    ok("tools: disk usage answers", "budget" in sp.skills_disk_usage())


for fn in (test_slot, test_budget, test_packs, test_sandbox, test_checks, test_runner, test_tools):
    try:
        fn()
    except Exception as e:
        import traceback
        traceback.print_exc()
        ok(f"{fn.__name__} crashed: {e}", False)
print(f"\n{sum(o for _, o in results)}/{len(results)} passed  (scratch: {SCRATCH})")
sys.exit(0 if all(o for _, o in results) else 1)
