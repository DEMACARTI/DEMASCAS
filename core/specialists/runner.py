"""
DEMASCAS — core/specialists/runner.py
A specialist job: brief → borrow the big model → generate → check → repair → store → hand back.

  1. Brief (everyday model, still loaded): the pack's inputs are filled from the request; input
     files are copied into the job; related memories are added.
  2. The slot loads the best model that fits (slot.py) and unloads the everyday one.
  3. Files packs: the model writes files, the build runs in the sandbox, the checks (verify.py)
     decide; problems go back to the model, up to `max_rounds`. The best passing round wins.
     Answer packs: independent solutions + a check script; they must agree, or a judge decides.
  4. Stored: ~/.demascas/specialists/<id>/ (brief, every round, result.json, report.md) and a
     short memory. The specialist is unloaded and the everyday model warmed again.
  5. Delivered to ~/Documents/DEMASCAS/<Pack>/ (journaled: "undo that" removes it), announced with
     an offer to open it; next steps that act on the system become a plan the user approves.
Never claims done when a check still fails: the result is delivered as a draft and says why.
"""

import glob
import json
import os
import re
import shutil
import threading
import time
import uuid

from core import announcements
from core.specialists import budget, sandbox, slot as slot_mod, verify

FILE_RE = re.compile(r"<<<FILE\s+([^>\n]+?)\s*>>>\s*\n(.*?)\n?<<<END>>>", re.S)
# a block ends at <<<END>>> — or at the next block, when the model forgets to close it
BLOCK_RE = r"<<<{}>>>\s*\n?(.*?)(?=\n?\s*<<<(?:END|FILE|SUMMARY|NEXT_STEPS|ANSWER|WORKING)\b|\Z)"
EDIT_RE = re.compile(r"<<<EDIT\s+([^>\n]+?)\s*>>>\s*\n<<<FIND>>>\n(.*?)\n<<<REPLACE>>>\n(.*?)\n?<<<END>>>", re.S)
SAFE_NAME = re.compile(r"^(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)?[A-Za-z0-9_][A-Za-z0-9_.-]*$")

FILES_RULES = """
How you answer (strict — a program reads it):
<<<FILE name.ext>>>
the complete file content
<<<END>>>
(one block per file; no ``` fences inside; always every file, complete — never "same as before")
<<<SUMMARY>>>
one or two plain sentences for the user about what you made
<<<END>>>
Optionally, only for things the user must do on their own computer afterwards:
<<<NEXT_STEPS>>>
[{"title": "…", "kind": "command" or "manual", "command": "shell command if kind is command"}]
<<<END>>>

Where your files run: a sandbox with NO network and no access to the user's files. The work folder
is the current directory; input files (if any) are in ./input/. Python is DEMASCAS's Python 3.12
with only the libraries named below. Write everything the build needs.
"""

ANSWER_RULES = """
Think it through carefully, check each step, and don't guess. Then answer (strict format):
<<<ANSWER>>>
the final answer only — short and exact (a number with units, an expression, a yes/no, a name)
<<<END>>>
<<<WORKING>>>
the key steps of the reasoning, concise
<<<END>>>
<<<FILE check.py>>>
a Python program that INDEPENDENTLY verifies the answer (recompute it another way, substitute it
back, brute-force small cases, use sympy/numpy) and prints exactly one line:
CHECK: PASS   or   CHECK: FAIL <why>   or   CHECK: <the value it computed>
<<<END>>>
(Leave out check.py only if the question can't be checked by computation.) The check runs with
no network.
"""


def _now():
    return time.strftime("%Y-%m-%d %H:%M")


def _slug(text: str, n: int = 40) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (s[:n].rstrip("-") or "result")


def parse_files(text: str) -> dict:
    out = {}
    for name, body in FILE_RE.findall(text or ""):
        name = name.strip().strip("`'\"")
        if not SAFE_NAME.match(name) or ".." in name:
            continue
        body = re.sub(r"^\s*```[\w+-]*\s*\n", "", body)
        body = re.sub(r"\n\s*```\s*$", "", body)
        out[name] = body.rstrip() + "\n"
    return out


def apply_edits(text: str, work: str) -> tuple[dict, list[str]]:
    """<<<EDIT name>>> <<<FIND>>> old <<<REPLACE>>> new <<<END>>> blocks → ({name: new content}, problems).
    A FIND must match the current file exactly once."""
    changed, probs = {}, []
    for name, find, repl in EDIT_RE.findall(text or ""):
        name = name.strip().strip("`'\"")
        path = os.path.join(work, name)
        if not SAFE_NAME.match(name) or ".." in name or not os.path.exists(path):
            probs.append(f"EDIT {name}: no such file")
            continue
        cur = changed.get(name) or open(path, errors="replace").read()
        n = cur.count(find)
        if n != 1:
            probs.append(f"EDIT {name}: the FIND text appears {n} times (it must match exactly once, copied verbatim)")
            continue
        changed[name] = cur.replace(find, repl, 1)
    return changed, probs


_ATTR_PROBE = r"""
import difflib, sys
{imports}
try:
    obj = {expr}
except Exception as e:
    print("(couldn't look it up)"); sys.exit(0)
names = [n for n in dir(obj) if not n.startswith("_")]
close = difflib.get_close_matches({attr!r}, names, n=5, cutoff=0.4)
print("did you mean: " + ", ".join(close) if close else "no similar name")
if len(names) <= 80:
    print("all names: " + ", ".join(names))
else:
    print("some names: " + ", ".join(sorted(names, key=lambda n: -difflib.SequenceMatcher(None, n, {attr!r}).ratio())[:25]))
"""


def attr_hint(out: str, work: str) -> str:
    """'X has no attribute Y' → the real names on X (looked up in the sandbox), so the model stops guessing."""
    m = re.search(r"AttributeError: (?:type object |module )?'([\w.]+)'(?: object)? has no attribute '(\w+)'", out)
    if not m:
        return ""
    attr = m.group(2)
    lines = re.findall(r'File "([^"]+)", line \d+.*\n\s+(.+)', out)
    if not lines:
        return ""
    src_file, code = lines[-1]
    em = re.search(r"([A-Za-z_][\w.]*)\." + attr + r"\b", code)
    if not em:
        return ""
    expr = em.group(1)
    path = os.path.join(work, os.path.basename(src_file))
    if not os.path.exists(path):
        return ""
    imports = "\n".join(l for l in open(path, errors="replace").read().splitlines()
                         if re.match(r"(from\s+\S+\s+)?import\s", l))
    probe = os.path.join(work, ".attr_probe.py")
    open(probe, "w").write(_ATTR_PROBE.format(imports=imports, expr=expr, attr=attr))
    r = sandbox.python(".attr_probe.py", work, timeout=30)
    os.remove(probe)
    said = r["stdout"].strip()
    return f"\n`{expr}` has no `{attr}`; {said}" if said and "couldn't" not in said else ""


def block(text: str, name: str) -> str:
    m = re.search(BLOCK_RE.format(name), text or "", re.S)
    return m.group(1).strip() if m else ""


def speakable(problem: str, n: int = 140) -> str:
    """A check's problem as one short sentence to say out loud (no tracebacks, no paths)."""
    p = problem.strip()
    if "Traceback" in p:
        last = [l.strip() for l in p.splitlines() if l.strip()][-1]
        p = f"the build script crashed ({last})"
    p = re.sub(r"(?:/[\w.-]+){2,}/", "", p.splitlines()[0] if "\n" in p else p)
    return p if len(p) <= n else p[:n].rsplit(" ", 1)[0] + "…"


def next_steps_from(text: str, own_files=()) -> list:
    raw = block(text, "NEXT_STEPS")
    if not raw:
        return []
    try:
        steps = json.loads(raw)
    except json.JSONDecodeError:
        return []
    out = []
    for s in steps if isinstance(steps, list) else []:
        if isinstance(s, dict) and s.get("title"):
            kind = s.get("kind") if s.get("kind") in ("command", "manual") else "manual"
            st = {"title": str(s["title"])[:200], "kind": kind}
            if kind == "command" and s.get("command"):
                st["command"] = str(s["command"])[:500]
                if any(f in st["command"] for f in own_files):
                    continue   # "run build.py" — DEMASCAS already built it
            elif kind == "command":
                st["kind"] = "manual"
            out.append(st)
    return out[:6]


# ── answers: comparing two solutions ─────────────────────────────
_NUM = re.compile(r"-?\d+(?:[.,]\d+)?(?:[eE][-+]?\d+)?")


def _nums(s: str) -> list[float]:
    out = []
    for m in _NUM.findall(s.replace(",", "") if re.search(r"\d,\d{3}", s) else s):
        try:
            out.append(float(m.replace(",", ".")))
        except ValueError:
            pass
    return out


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= 1e-6 * max(1.0, abs(a), abs(b))


def same_answer(a: str, b: str) -> bool | None:
    """True / False when it can tell, None when only a judge can."""
    na, nb = _nums(a), _nums(b)
    if na and nb:
        if len(na) == len(nb) and all(_close(x, y) for x, y in zip(sorted(na), sorted(nb))):
            return True
        return False if (len(na) == len(nb) == 1) else None
    norm = lambda s: re.sub(r"[^a-z0-9]+", "", s.lower())
    if norm(a) == norm(b):
        return True
    return None


def check_verdict(out: str, answer: str) -> tuple[bool | None, str]:
    """What check.py said: (passed?, detail). None = it said nothing usable."""
    m = re.search(r"CHECK:\s*(.+)", out or "")
    if not m:
        return None, (out or "").strip()[-300:]
    said = m.group(1).strip()
    if re.match(r"PASS\b", said, re.I):
        return True, said
    if re.match(r"FAIL\b", said, re.I):
        return False, said
    same = same_answer(said, answer)
    return (same if same is not None else None), said


class Job:
    def __init__(self, pack, task: str, inputs: dict | None = None, input_files: list | None = None,
                 origin: str = "user", slot=None, fill=None, announce=announcements.push,
                 remember=None, deliver: bool = True, clock=time.time, previous: dict | None = None, research=None):
        from core.utils import data_dir
        self.pack, self.task, self.origin = pack, task.strip(), origin
        self.inputs = dict(inputs or {})
        self.input_files = list(input_files or [])
        self.slot = slot or slot_mod.SLOT
        self.fill = fill if fill is not None else fill_inputs
        self.announce, self.clock, self.deliver_files = announce, clock, deliver
        self.remember = remember if remember is not None else _remember
        self.previous = previous
        if research is None:
            from core.research import answer as research
        self.research = research
        self.id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
        self.dir = os.path.join(data_dir(), "specialists", self.id)
        self.work = os.path.join(self.dir, "work")
        self.images: list[str] = []
        self.pdfs: list[str] = []
        self.lease = None
        self.status = "starting"
        self.rounds: list[dict] = []
        self.result: dict = {"state": "running"}
        self.cancelled = threading.Event()
        self.started = clock()

    # ── helpers ───────────────────────────────────────────────────
    def log(self, msg: str):
        print(f"[🧠 SPECIALIST {self.pack.name}] {msg}")

    def _set(self, status: str):
        self.status = status
        if self.lease:
            self.lease.progress = status

    def _check_cancel(self):
        if self.cancelled.is_set():
            raise slot_mod.Cancelled("cancelled")

    def brief(self) -> str:
        p = self.pack
        lines = [f"# Task\n{self.task}", ""]
        if self.inputs:
            lines += ["# Details", json.dumps(self.inputs, ensure_ascii=False, indent=1), ""]
        ins = sorted(glob.glob(os.path.join(self.work, "input", "*")))
        if ins:
            lines.append("# Input files (in ./input/)")
            for f in ins:
                lines.append(f"- input/{os.path.basename(f)} ({os.path.getsize(f)} bytes)")
                if os.path.getsize(f) < 2_000_000 and f.lower().endswith((".csv", ".txt", ".md", ".tsv", ".json")):
                    head = open(f, errors="replace").read(1500)
                    lines.append("  first lines:\n  " + head.replace("\n", "\n  "))
            lines.append("")
        if self.previous:
            lines.append("# The previous version (change it as asked, keep what wasn't mentioned)")
            for name, body in self.previous.get("files", {}).items():
                lines.append(f"<<<FILE {name}>>>\n{body}<<<END>>>")
            lines.append("")
        facts = getattr(self, "facts", [])
        if facts:
            lines.append("# Checked facts from the web (prefer these over your own memory; cite the source when useful)")
            for f in facts:
                lines.append(f"- {f['text']} ({'confirmed by 2+ sources' if f['confirmed'] else 'one source'}: "
                             f"{', '.join(f['sources'][:2])})")
            lines.append("")
        mem = getattr(self, "memories", "")
        if mem:
            lines += ["# Things I know about the user (use only if relevant)", mem, ""]
        if p["kind"] == "files":
            lines.append("Write these files: " + ", ".join(p["files"]))
        return "\n".join(lines)

    def prepare(self):
        os.makedirs(os.path.join(self.work, "input"), exist_ok=True)
        for f in self.input_files:
            f = os.path.expanduser(f)
            if os.path.isfile(f):
                shutil.copy2(f, os.path.join(self.work, "input", os.path.basename(f)))
        if self.previous:
            for name, body in self.previous.get("files", {}).items():
                path = os.path.join(self.work, name)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                open(path, "w").write(body)
        try:
            self.inputs = {**self.fill(self.pack, self.task), **self.inputs}
        except Exception as e:
            self.log(f"couldn't fill the details: {e}")
        for k, spec in self.pack["inputs"].items():
            if k not in self.inputs and isinstance(spec, dict) and "default" in spec:
                self.inputs[k] = spec["default"]
        if self.pack.get("page_px"):
            w, h = verify.poster_size(self)
            self.inputs["page_px"] = f"{w}x{h}"
        if self.pack["inputs"].get("memories", True) is not False:
            try:
                from core.memory import retrieve_memories
                m = retrieve_memories(self.task, top_k=3)
                self.memories = m if m and not re.search(r"no (relevant )?memor", m, re.I) and not m.startswith("[-]") else ""
            except Exception:
                self.memories = ""
        if self.pack.get("research") and not self.previous:
            # content skills (document, slides, poster) write from checked facts, not from memory
            try:
                a = self.research(self.task, kind="general", depth="quick")
                if a.get("answered") and a.get("sentences"):
                    self.facts = [{"text": s["text"], "confirmed": s["confirmed"],
                                   "sources": [x["url"] for x in a["sources"] if x["n"] in s["sources"]]}
                                  for s in a["sentences"]]
            except Exception as e:
                self.log(f"couldn't research the topic: {e}")
        open(os.path.join(self.dir, "brief.md"), "w").write(self.brief())

    # ── the files kind ────────────────────────────────────────────
    def _write(self, files: dict):
        for name, body in files.items():
            path = os.path.join(self.work, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "w").write(body)

    def _build_and_check(self) -> list[dict]:
        p = self.pack
        self.images, self.pdfs = [], []
        argv = [a.replace("{py}", sandbox.python_exe()) for a in p["build"]]
        r = sandbox.run(argv, self.work, timeout=p.get("build_timeout", 180), cpu=p.get("build_timeout", 180),
                        mem=p.get("build_mem_mb", 4096) << 20)
        out = (r["stdout"] + "\n" + r["stderr"]).strip().replace(self.work + "/", "").replace(self.work, ".")
        open(os.path.join(self.work, ".build.log"), "w").write(out)
        if not r["ok"]:
            hint = ""
            if re.search(r"(AttributeError|ImportError|ModuleNotFoundError|NameError|TypeError: .*argument)", out):
                hint = ("\nThat name/argument doesn't exist in the installed library. Use only the API shown in "
                        "your instructions — don't guess other names." + attr_hint(out, self.work))
            for rx, tip in p.get("error_hints", []):   # the pack's known mistakes
                if re.search(rx, out):
                    hint += f"\nHint: {tip}"
            return [{"name": "build", "ok": False, "soft": [],
                     "problems": [f"the build failed:\n{out[-2500:]}{hint}"]}]
        missing = [g for g in p.get("produces", []) if not glob.glob(os.path.join(self.work, g))]
        if missing:
            return [{"name": "build", "ok": False, "soft": [],
                     "problems": [f"the build ran but didn't produce {', '.join(missing)}. Output:\n{out[-1500:]}"]}]
        return [{"name": "build", "ok": True, "problems": [], "soft": [], "info": out[-300:]}] + \
            verify.run_all(self, p["verify"])

    def preferred(self) -> str | None:
        """The pack's own model, else its role's model (code → the coder), else the tier's default."""
        return self.pack.get("model") or (slot_mod.role_model(self.pack["role"]) if self.pack.get("role") else None)

    def think_for(self, designed: int):
        """Thinking for the next round: the pack's `think_plan` (round 1, round 2, …; the last repeats),
        else its fixed `think`. Rounds that only fix a crash don't advance the plan."""
        plan = self.pack.get("think_plan")
        return plan[min(designed, len(plan) - 1)] if plan else self.pack["think"]

    def run_files(self) -> dict:
        p = self.pack
        system = (f"You are an expert {p['title']}. {p.get('description', '')}\n\n" + p.prompt + "\n" + FILES_RULES)
        user = self.brief()
        best = None          # (hard problem count, round index)
        last_files: list[str] = []   # the files as they stand in the work folder after the last round
        edit_failed = False          # the last round's edits didn't apply → ask for whole files next
        # a build that crashes (a wrong API name…) is a cheap fix — it gets up to 3 extra rounds,
        # so crashes don't use up the design rounds
        cap = p["max_rounds"] + 3
        designed = 0
        for n in range(1, cap + 1):
            self._check_cancel()
            if self.lease.preempted():
                self.log("an urgent job needs the model — pausing")
                self._set("paused for an urgent job")
                self.lease.yield_slot()
            self._set(f"designing (round {n})")
            t0 = self.clock()
            text = self.lease.chat(system, user, think=self.think_for(designed),
                                   max_tokens=p.get("max_tokens", 14000), temperature=0.4)
            dur = self.clock() - t0
            files = parse_files(text)
            edit_probs = []
            if "<<<EDIT" in text:
                edited, edit_probs = apply_edits(text, self.work)
                if edited or files:
                    keep = {k: open(os.path.join(self.work, k), errors="replace").read()
                            for k in last_files if k not in edited and k not in files
                            and os.path.exists(os.path.join(self.work, k))}
                    files = {**keep, **edited, **files}
            edit_failed = bool(edit_probs) and not files
            rdir = os.path.join(self.dir, "rounds", str(n))
            os.makedirs(rdir, exist_ok=True)
            open(os.path.join(rdir, "reply.md"), "w").write(text)
            if not files:
                checks = [{"name": "format", "ok": False, "soft": [],
                           "problems": edit_probs or ["no files in the <<<FILE name>>> … <<<END>>> format were found"]}]
            else:
                self._write(files)
                self._set(f"checking (round {n})")
                checks = self._build_and_check()
            hard = [x for c in checks for x in c["problems"]]
            soft = [x for c in checks for x in c.get("soft", [])]
            crashed = checks[0]["name"] in ("build", "format") and not checks[0]["ok"]
            if not crashed:
                designed += 1
            self.rounds.append({"round": n, "seconds": round(dur), "files": sorted(files), "checks": checks,
                                "summary": block(text, "SUMMARY"), "next_steps": next_steps_from(text, p["files"])})
            json.dump(self.rounds[-1], open(os.path.join(rdir, "checks.json"), "w"), indent=1)
            # keep a copy of this round's output so a worse later round can't lose it
            snap = os.path.join(rdir, "work")
            shutil.copytree(self.work, snap, dirs_exist_ok=True, ignore=shutil.ignore_patterns("input", ".home", ".tmp"))
            self.log(f"round {n}: {len(hard)} problem(s), {len(soft)} suggestion(s), {dur:.0f} s")
            # a round that built something always beats one that crashed, whatever the problem count
            rank = (crashed, len(hard))
            if best is None or rank < best[0] or rank == best[0] == (False, 0):
                best = (rank, n)
            if not hard and (not soft or designed >= 2 or designed >= p["max_rounds"]):
                break
            if designed >= p["max_rounds"] or n == cap:
                break
            self.lease.eta = round(dur * 1.2)
            if files:
                last_files = sorted(files)
            if hard and not crashed and p.get("start_tier") and self.lease.tier != p["tier"]:
                # started on the smaller model and the checks failed → escalate for the next round
                self._set("switching to my bigger model")
                self.log(f"escalating {self.lease.model} → tier {p['tier']}")
                self.lease.upgrade(p["tier"], prefer=self.preferred())
            elif hard and not crashed and p.get("escalate_role") and designed >= p.get("escalate_after", 2) \
                    and not getattr(self, "_escalated", False):
                # the fast specialist (e.g. the coder) keeps failing the checks → the stronger thinker takes over
                target = slot_mod.role_model(p["escalate_role"])
                if target and target != self.lease.model:
                    self._escalated = True
                    self._set("handing it to my strongest model")
                    self.log(f"escalating {self.lease.model} → {target} ({p['escalate_role']})")
                    self.lease.upgrade(p["tier"], prefer=target)
            # prompts keep the same beginning (brief, then files) so Ollama can reuse its cache;
            # only the problems at the end change
            listing = "\n".join(f"<<<FILE {k}>>>\n{open(os.path.join(self.work, k), errors='replace').read()}<<<END>>>"
                                for k in last_files if os.path.exists(os.path.join(self.work, k)))
            how_to_edit = ("<<<EDIT file.py>>>\n<<<FIND>>>\nexact lines copied from the file\n<<<REPLACE>>>\n"
                           "the corrected lines\n<<<END>>>\n")
            problems = "\n".join(f"- {h}" for h in hard)
            if crashed and last_files and not edit_failed:
                # a crash is usually a line or two: ask for find/replace edits, not the whole file again
                user = (self.brief() + "\n\n# Your files\n" + listing +
                        "\n\n# The build crashed:\n" + problems +
                        "\n\nFix it with edits — for each change:\n" + how_to_edit +
                        "Fix every other use of the same wrong name too (one EDIT each). Nothing else.")
                continue
            if hard and p.get("repair") == "edit" and last_files and not edit_failed:
                # failing checks (tests) in a skill that repairs by editing: a few lines, not every file again
                user = (self.brief() + "\n\n# Your files\n" + listing +
                        f"\n\n# Round {n} was checked. Fix these problems:\n" + problems +
                        "\n\nFix them with edits — for each change:\n" + how_to_edit +
                        "Change only what's needed, one EDIT per change (a new file can be written whole as "
                        "<<<FILE name>>> … <<<END>>>). Nothing else.")
                continue
            user = (self.brief() + "\n\n# Your files from that round\n" + listing +
                    f"\n\n# Round {n} was checked. Fix " +
                    ("these problems:\n" + problems if hard else "nothing is broken, but improve:") +
                    ("\n\nSuggestions:\n" + "\n".join(f"- {s}" for s in soft) if soft else "") +
                    ("\n\n(Your edits last time didn't apply — the FIND text must be copied exactly.)" if edit_failed else "") +
                    "\n\nWrite ALL the files again, complete, with the fixes.")
        _, bn = best
        chosen = self.rounds[bn - 1]
        # restore the best round's output
        shutil.copytree(os.path.join(self.dir, "rounds", str(bn), "work"), self.work, dirs_exist_ok=True)
        hard = [x for c in chosen["checks"] for x in c["problems"]]
        made = all(glob.glob(os.path.join(self.work, g)) for g in p.get("produces", []))
        crashed = chosen["checks"][0]["name"] in ("build", "format") and not chosen["checks"][0]["ok"]
        state = "failed" if hard and (crashed or not made) else ("done" if not hard else "draft")
        return {"state": state, "round": bn, "problems": hard,
                "summary": chosen["summary"], "next_steps": chosen["next_steps"],
                "checks": [{"name": c["name"], "ok": c["ok"]} for c in chosen["checks"]]}

    # ── the answer kind ───────────────────────────────────────────
    def _solve_once(self, system, user, temperature) -> dict:
        text = self.lease.chat(system, user, think=self.pack["think"], max_tokens=self.pack.get("max_tokens", 12000),
                               temperature=temperature)
        sol = {"answer": block(text, "ANSWER"), "working": block(text, "WORKING"), "check": None, "raw": text}
        files = parse_files(text)
        if not sol["answer"]:
            tail = text.strip().splitlines()[-1:] or [""]
            sol["answer"] = tail[0][:300]
        if "check.py" in files:
            d = os.path.join(self.work, f"s{len(self.rounds) + 1}")
            os.makedirs(d, exist_ok=True)
            open(os.path.join(d, "check.py"), "w").write(files["check.py"])
            r = sandbox.python("check.py", d, timeout=60, cpu=60)
            ok, detail = check_verdict(r["stdout"] + "\n" + r["stderr"], sol["answer"])
            if not r["ok"] and ok is None:
                ok, detail = None, "the check program crashed: " + r["stderr"][-300:]
            sol["check"] = {"passed": ok, "said": detail}
        self.rounds.append({"round": len(self.rounds) + 1, "answer": sol["answer"], "check": sol["check"]})
        return sol

    def run_answer(self) -> dict:
        p = self.pack
        system = (f"You are an expert {p['title']}. {p.get('description', '')}\n\n" + p.prompt + "\n" + ANSWER_RULES)
        user = self.brief()
        sols = []
        for i in range(p.get("samples", 2)):
            self._check_cancel()
            if self.lease.preempted():
                self.lease.yield_slot()
            self._set(f"solving it independently ({i + 1} of {p.get('samples', 2)})")
            s = self._solve_once(system, user, 0.3 if i == 0 else 0.7)
            if s["check"] and s["check"]["passed"] is False:
                self._set("a check failed — solving again with what it found")
                s = self._solve_once(system, user + f"\n\nA previous attempt answered {s['answer']!r} but its "
                                     f"own verification said: {s['check']['said']}. Find the mistake.", 0.5)
            sols.append(s)
        good = [s for s in sols if not (s["check"] and s["check"]["passed"] is False)]
        checked = [s for s in good if s["check"] and s["check"]["passed"]]
        pool = good or sols
        a, b = pool[0], pool[1] if len(pool) > 1 else None
        same = same_answer(a["answer"], b["answer"]) if b else None
        how, final = "", a
        if b and same is None:
            same = self._judge_same(a, b)
        if b and same:
            final = checked[0] if checked else a
            how = "two independent solutions agree" + (" and a computed check confirms it" if checked else "")
            confidence = "high" if checked else "medium"
        elif b:
            self._set("the two solutions disagree — judging")
            final, why = self._judge(a, b)
            how = f"two solutions disagreed; on review: {why}"
            confidence = "medium" if (final.get("check") or {}).get("passed") else "low"
        else:
            how = "one solution" + (" with a computed check" if checked else ", not independently confirmed")
            confidence = "medium" if checked else "low"
        state = "done" if confidence != "low" else "draft"
        return {"state": state, "answer": final["answer"], "working": final["working"], "confidence": confidence,
                "how": how, "problems": [] if state == "done" else ["the answer couldn't be confirmed"],
                "summary": f"{final['answer']}", "next_steps": [],
                "solutions": [{"answer": s["answer"], "check": s["check"]} for s in sols]}

    def _judge_same(self, a, b) -> bool:
        from core.llm import json_from
        text = self.lease.chat("Answer only JSON.", f"Question: {self.task}\nAnswer A: {a['answer']}\n"
                               f"Answer B: {b['answer']}\nAre A and B the same answer (equivalent, maybe written "
                               'differently)? {"same": true|false}', json_mode=True, max_tokens=300, think=False)
        return bool((json_from(text) or {}).get("same"))

    def _judge(self, a, b):
        from core.llm import json_from
        text = self.lease.chat(
            "You are a meticulous examiner. Find the error; don't split the difference. Answer only JSON.",
            f"Question:\n{self.task}\n\nSolution A (answer {a['answer']}):\n{a['working']}\n"
            f"Check A: {a['check']}\n\nSolution B (answer {b['answer']}):\n{b['working']}\nCheck B: {b['check']}\n\n"
            'Which is right? {"correct": "A"|"B"|"neither", "answer": "the right final answer", '
            '"why": "the mistake in the other one, one sentence"}', json_mode=True, max_tokens=4000,
            think=self.pack["think"])
        j = json_from(text) or {}
        pick = {"A": a, "B": b}.get(str(j.get("correct", "")).upper())
        if pick:
            return pick, str(j.get("why", ""))[:300]
        return {"answer": str(j.get("answer") or a["answer"]), "working": str(j.get("why", "")), "check": None}, \
            "neither solution held up; this is the examiner's answer"

    # ── the whole job ─────────────────────────────────────────────
    def run(self) -> dict:
        try:
            self._set("reading the request")
            os.makedirs(self.dir, exist_ok=True)
            self.prepare()
            self._check_cancel()
            self._set("waiting for the thinking slot" if self.slot.busy() else "loading my bigger model")
            p = self.pack
            tier = p.get("start_tier") or p["tier"]
            self.lease = self.slot.acquire("specialist", tier, skill=p.name,
                                           prefer=self.preferred() if tier == p["tier"] else None)
            if self.lease.note:
                self.announce(self.lease.note)
            try:
                out = self.run_answer() if self.pack["kind"] == "answer" else self.run_files()
            finally:
                model = self.lease.model
                self.lease.release()
            out["model"] = model
        except slot_mod.Cancelled:
            out = {"state": "cancelled", "problems": []}
        except slot_mod.MemoryPressure as e:
            out = {"state": "failed", "problems": [str(e)],
                   "speech": f"I stopped the {self.pack['title']} job to keep your computer responsive: {e}."}
        except Exception as e:
            import traceback
            traceback.print_exc()
            out = {"state": "failed", "problems": [f"{type(e).__name__}: {e}"]}
        out.update(job_id=self.id, pack=self.pack.name, task=self.task, seconds=round(self.clock() - self.started))
        if out["state"] in ("done", "draft"):
            self._set("delivering")
            out.update(self.deliver())
        out["speech"] = out.get("speech") or self.speech(out)
        self.result = out
        self.status = out["state"]
        self.save(out)
        return out

    def deliver(self) -> dict:
        p = self.pack
        if p["kind"] == "answer" or not self.deliver_files:
            return {}
        folder = os.path.join(budget.out_root(), p["deliver"].get("folder", p.name.title()),
                              f"{_slug(self.task)}-{time.strftime('%Y%m%d-%H%M')}")
        os.makedirs(folder, exist_ok=True)
        keep = p["deliver"].get("files") or (p.get("produces", []) + p["files"] + ["*.pdf", "*.png", "*.svg"])
        copied = []
        for pat in keep:
            for f in glob.glob(os.path.join(self.work, pat)):
                if os.path.isfile(f) and not f.endswith(".clean.html"):
                    dest = os.path.join(folder, os.path.basename(f))
                    shutil.copy2(f, dest)
                    copied.append(dest)
        try:
            from core.safety import records
            records.file_created(folder, origin="specialist")
        except Exception as e:
            self.log(f"couldn't journal the delivery: {e}")
        main = None
        want = p["deliver"].get("open")
        if want:
            hits = sorted(glob.glob(os.path.join(folder, want)))
            main = hits[0] if hits else None
        return {"folder": folder, "files": copied, "open": main or (copied[0] if copied else folder)}

    def speech(self, out: dict) -> str:
        p, st = self.pack, out["state"]
        if st == "cancelled":
            return f"Stopped the {p['title']} job."
        if st == "failed":
            noun = p["deliver"].get("noun", p["title"])
            if out.get("problems"):
                return (f"I couldn't get the {noun} to work after {len(self.rounds)} tries: "
                        f"{speakable(out['problems'][0])}. The attempts are in my report.")
            return f"The {p['title']} job failed."
        if p["kind"] == "answer":
            lead = "Answer" if st == "done" else "My best answer, but I couldn't confirm it"
            return f"{lead}: {out['answer'][:300]}. ({out['how']}.) Say 'show me the working' for the steps."
        if st == "done":
            s = f"Your {p['deliver'].get('noun', p['title'])} is ready" + (f": {out['summary']}" if out.get("summary") else ".")
            s = s.rstrip(".") + f". Every check passed. It's in Documents, DEMASCAS, {p['deliver'].get('folder', '')}."
        else:
            n = len(out["problems"])
            s = (f"I made a draft of the {p['deliver'].get('noun', p['title'])}, but {n} check"
                 f"{'s' if n != 1 else ''} still fail{'' if n != 1 else 's'}: {speakable(out['problems'][0])}. "
                 "It's saved as a draft.")
        if out.get("next_steps"):
            n = len(out["next_steps"])
            s += f" There {'is' if n == 1 else 'are'} {n} next step{'s' if n != 1 else ''} — say 'do the next steps'."
        return s + " Want me to open it?"

    def save(self, out: dict):
        os.makedirs(self.dir, exist_ok=True)
        json.dump({**out, "inputs": self.inputs, "rounds": self.rounds}, open(os.path.join(self.dir, "result.json"), "w"),
                  indent=1, default=str)
        lines = [f"# {self.pack['title'].title()}: {self.task}", "",
                 f"- When: {_now()}  ·  model: {out.get('model', '?')}  ·  {out.get('seconds', 0)} s",
                 f"- Result: **{out['state']}**", ""]
        if out.get("answer"):
            lines += ["## Answer", out["answer"], "", f"Confidence: {out.get('confidence')} — {out.get('how')}", "",
                      "## Working", out.get("working", ""), ""]
        if out.get("problems"):
            lines += ["## Still failing"] + [f"- {x}" for x in out["problems"]] + [""]
        if out.get("folder"):
            lines += ["## Files", f"`{out['folder']}`"] + [f"- {os.path.basename(f)}" for f in out.get("files", [])] + [""]
        for r in self.rounds:
            lines.append(f"### Round {r['round']}")
            if "checks" in r:
                for c in r["checks"]:
                    lines.append(f"- {'✓' if c['ok'] else '✗'} {c['name']}" +
                                 "".join(f"\n  - {x[:300]}" for x in c["problems"] + c.get("soft", [])))
            else:
                lines.append(f"- answer: {r.get('answer')}  check: {r.get('check')}")
        open(os.path.join(self.dir, "report.md"), "w").write("\n".join(lines) + "\n")
        if out["state"] in ("done", "draft"):
            try:
                self.remember(self, out)
            except Exception as e:
                self.log(f"couldn't save the memory: {e}")


def _remember(job: Job, out: dict) -> None:
    from core.memory import save_memory
    what = out.get("answer") or out.get("summary") or ""
    where = f" Files: {out['folder']}." if out.get("folder") else ""
    save_memory(f"[specialist:{job.pack.name}] {_now()}: asked \"{job.task[:200]}\" → {what[:300]}{where} "
                f"(job {job.id}, {out['state']})")


def fill_inputs(pack, task: str) -> dict:
    """The everyday model fills the pack's details from the request (it's still loaded, ~1 s)."""
    specs = {k: v for k, v in pack["inputs"].items() if isinstance(v, dict)}
    if not specs:
        return {}
    from core.llm import TEXT_MODEL, chat, json_from
    fields = "\n".join(f'- "{k}": {v.get("about", "")} (default {json.dumps(v.get("default"))})' for k, v in specs.items())
    text = chat(TEXT_MODEL, "You extract details from a request. Answer only JSON.",
                f"Request: {task}\n\nFields:\n{fields}\n\nReply with a JSON object with only the fields the request "
                "actually states (leave out anything it doesn't say).", max_tokens=300, json_mode=True, timeout=60)
    data = json_from(text) or {}
    out = {}
    for k, v in data.items():
        if k not in specs or v in (None, "", []):
            continue
        d = specs[k].get("default")
        if isinstance(d, int) and not isinstance(d, bool):
            try:
                v = int(re.search(r"\d+", str(v)).group())
            except (AttributeError, ValueError):
                continue
        out[k] = v
    return out
