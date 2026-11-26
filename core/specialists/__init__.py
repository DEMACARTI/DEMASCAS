"""
DEMASCAS — core/specialists
Borrow a bigger brain for hard thinking and design work, then hand the result to the everyday model.

  slot.py     one big model at a time: fit check, unload/rewarm, memory watchdog, busy state
  packs.py    skills/<name>/pack.json + prompt.md — a skill is a folder
  verify.py   the checks that decide "done" (renders, layout, compilers, testbenches, check scripts)
  sandbox.py  model-written code runs in bubblewrap: no network, only the job folder writable
  budget.py   disk budget; tools install on first use after a yes, through the failsafes
  runner.py   one job: brief → generate → check → repair → store → deliver → announce

Tools (voice and tool loop): ask_specialist, specialist_status, cancel_specialist, specialist_result,
specialist_next_steps, list_skills, install_skill, remove_skill, skills_disk_usage, remove_big_model.
"""

import glob
import json
import os
import re
import threading

from core import announcements
from core.specialists import budget, packs as packs_mod, runner, slot as slot_mod

_lock = threading.Lock()
_state: dict = {"job": None, "thread": None, "queue": [], "last": None}

GENERAL = "reason"   # the pack for "think hard about X" with no design words in it


def _installs_path():
    from core.utils import data_dir
    return os.path.join(data_dir(), "specialists", "installs.json")


def _installs() -> dict:
    try:
        return json.load(open(_installs_path()))
    except Exception:
        return {}


def _save_installs(d: dict):
    os.makedirs(os.path.dirname(_installs_path()), exist_ok=True)
    json.dump(d, open(_installs_path(), "w"), indent=1)


def _pending(speech: str, tool: str, args: dict) -> str:
    return json.dumps({"status": "pending_confirmation", "confirm_speech": speech,
                       "pending_tool": tool, "pending_args": args})


# ── jobs ─────────────────────────────────────────────────────────
def _worker():
    while True:
        with _lock:
            if not _state["queue"]:
                _state["thread"] = None
                return
            job = _state["queue"].pop(0)
            _state["job"] = job
        out = job.run()
        print(f"[🧠 SPECIALIST] {out['state']}: {out.get('speech')}")
        if out["state"] != "cancelled":
            pending = {}
            if out["state"] in ("done", "draft") and out.get("open"):
                pending = {"pending_tool": "open_file", "pending_args": {"file_path": out["open"]}}
            announcements.push(out["speech"], **pending)
        with _lock:
            _state["last"] = job
            _state["job"] = None


def _start(job) -> None:
    with _lock:
        _state["queue"].append(job)
        if not _state["thread"] or not _state["thread"].is_alive():
            t = threading.Thread(target=_worker, name="specialist", daemon=True)
            _state["thread"] = t
            t.start()


_FOLLOWUP = re.compile(r"\b(change|edit|update|fix|modify|redo|improve|tweak|make (it|the|that))\b", re.I)
_THAT = re.compile(r"\b(that|the last|my last|previous|same|the)\s+(deck|presentation|slides?|poster|flyer|report|"
                   r"document|essay|diagram|circuit|pcb|board|design|model|code|program|module|analysis)\b", re.I)


def _previous_for(pack, task: str) -> dict | None:
    """'change slide 3 of that deck' → the last job of the same pack, its files as the starting point."""
    if not (_FOLLOWUP.search(task) and _THAT.search(task)):
        return None
    from core.utils import data_dir
    for d in sorted(glob.glob(os.path.join(data_dir(), "specialists", "*", "result.json")), reverse=True):
        try:
            r = json.load(open(d))
        except Exception:
            continue
        if r.get("pack") != pack.name or r.get("state") not in ("done", "draft"):
            continue
        work = os.path.join(os.path.dirname(d), "work")
        files = {}
        for name in pack.get("files", []):
            p = os.path.join(work, name)
            if os.path.exists(p):
                files[name] = open(p, errors="replace").read()
        return {"job_id": r.get("job_id"), "files": files} if files else None
    return None


def _input_files(task: str) -> list[str]:
    """Files named in the request ("analyze ~/Downloads/sales.csv", "this spreadsheet sales.xlsx")."""
    found = []
    for m in re.findall(r"(~?/[\w./ -]+\.\w{1,5}|[\w-]+\.(?:csv|xlsx|xls|tsv|json|txt|md|pdf))", task):
        p = os.path.expanduser(m.strip())
        if os.path.isfile(p):
            found.append(p)
            continue
        try:
            from actuators.file_system import find_file
            hit = find_file("~", os.path.splitext(os.path.basename(m))[0], os.path.splitext(m)[1].lstrip("."))
            if isinstance(hit, dict) and hit.get("path") and os.path.isfile(hit["path"]):
                found.append(hit["path"])
        except Exception:
            pass
    return found[:5]


def ask_specialist(task: str, pack: str = "") -> str:
    """Hand a hard or specialised task to a bigger model in the background: slides, posters,
    documents, diagrams, data analysis, PCB circuits, Verilog, 3D models, code, maths, reasoning."""
    task = (task or "").strip()
    if not task:
        return "[?] What should I work on?"
    all_packs = packs_mod.load_all()
    p = all_packs.get(pack.strip().lower()) if pack else None
    if not p:
        p, _ = packs_mod.match(task, all_packs)
    p = p or all_packs.get(GENERAL)
    if not p:
        return "[-] I don't have any skills installed (the skills/ folder is empty)."
    files = _input_files(task)
    if p.get("needs_files") and not files:
        return "[?] Which file should I analyze? Say its name, like 'analyze sales.csv in Downloads'."
    if not budget.ready(p):
        m = budget.missing(p)
        need = budget.describe_missing(p, m)
        mb = p["requires"].get("disk_mb", 100)
        ok, why = budget.can_add(mb << 20)
        if not ok:
            return f"[-] The {p['title']} skill needs {need}, but {why}. Say 'how much space do your skills use'."
        if os.environ.get("DEMASCAS_NO_UI") == "1":
            return f"[-] The {p['title']} skill needs {need} (not installed)."
        return _pending(f"The {p['title']} skill needs {need}, about {mb} megabytes. Install it?",
                        "install_skill", {"name": p.name, "then_task": task})
    with _lock:
        busy = _state["job"]
        queued = len(_state["queue"])
    job = runner.Job(p, task, input_files=files, previous=_previous_for(p, task))
    _start(job)
    st = slot_mod.SLOT.status()
    if busy:
        return (f"I'm still working on the {busy.pack['title']} job; I'll start the {p['title']} one right after"
                + (f" ({queued} ahead of it)." if queued else "."))
    if st.get("busy"):
        return f"I'll start the {p['title']} job as soon as the {st.get('owner')} finishes with the model."
    eta = {"answer": "a minute or two"}.get(p["kind"], "a few minutes")
    return f"On it — I'm handing this to my bigger model as a {p['title']}. That takes {eta}; I'll tell you when it's ready."


def specialist_status() -> str:
    with _lock:
        job, last, queue = _state["job"], _state["last"], list(_state["queue"])
    if job:
        st = slot_mod.SLOT.status()
        mins = int((job.clock() - job.started) // 60)
        s = f"The {job.pack['title']} job: {job.status}, {mins} minute{'s' if mins != 1 else ''} in"
        if st.get("busy") and st.get("model"):
            s += f", using {st['model']}"
        if st.get("eta"):
            s += f", about {max(1, round(st['eta'] / 60))} more minute(s) for this round"
        s += "."
        if queue:
            s += f" {len(queue)} more waiting."
        return s
    if last:
        return f"Nothing running. Last: {last.result.get('speech', last.status)}"
    return "I'm not working on anything with my bigger model."


def cancel_specialist() -> str:
    with _lock:
        job = _state["job"]
        n = len(_state["queue"])
        _state["queue"].clear()
    if not job:
        # not a specialist: whatever else holds the model (research, a plan's brain, a screen task) is stopped too
        holder = slot_mod.SLOT._holder
        if holder is not None:
            holder.cancelled.set()
            what = holder.progress or _OWNERS.get(holder.owner, holder.owner)
            try:      # the planner keeps its lease between calls: let it go now, not at its next call
                from core import task_brain
                task_brain._drop_if_cancelled()
            except Exception:
                pass
            return f"Stopping it ({what[:80]})."
        return "Nothing to stop." if not n else f"Cancelled {n} waiting job(s)."
    job.cancelled.set()
    if job.lease:
        job.lease.cancelled.set()
    return f"Stopping the {job.pack['title']} job."


def _last_result() -> dict | None:
    from core.utils import data_dir
    with _lock:
        if _state["last"]:
            return _state["last"].result | {"dir": _state["last"].dir}
    hits = sorted(glob.glob(os.path.join(data_dir(), "specialists", "*", "result.json")), reverse=True)
    for h in hits:
        try:
            return json.load(open(h)) | {"dir": os.path.dirname(h)}
        except Exception:
            continue
    return None


def specialist_result(what: str = "working") -> str:
    """'show me the working' / 'what did you conclude' — the last specialist job's result."""
    r = _last_result()
    if not r:
        return "I haven't done any specialist jobs yet."
    report = os.path.join(r["dir"], "report.md")
    if what in ("open", "report") and os.path.exists(report):
        try:
            from actuators.file_system import open_file
            open_file(report)
        except Exception:
            pass
    if r.get("answer"):
        return f"Answer: {r['answer']}\n\nWorking:\n{r.get('working', '')[:3000]}\n\n({r.get('how', '')}; full report: {report})"
    return f"{r.get('speech', '')}\nReport: {report}"


def specialist_next_steps() -> str:
    """The last job's next steps as plan steps (JSON) — the daemon runs them through the planner."""
    r = _last_result()
    if not r or not r.get("next_steps"):
        return "[-] The last specialist job didn't suggest any next steps."
    return json.dumps({"job_id": r.get("job_id"), "task": r.get("task"), "steps": r["next_steps"],
                       "message": f"{len(r['next_steps'])} next step(s) from the {r.get('pack')} job"})


# ── skills and disk ──────────────────────────────────────────────
def list_skills() -> str:
    all_packs = packs_mod.load_all()
    ready = [p["title"] for p in all_packs.values() if budget.ready(p)]
    need = [p["title"] for p in all_packs.values() if not budget.ready(p)]
    model, tier, note = slot_mod.SLOT.pick("big")
    s = f"I have {len(all_packs)} skills. Ready: {', '.join(ready) or 'none'}."
    if need:
        s += f" These need a quick install first: {', '.join(need)}."
    s += f" Thinking model: {model or 'none fits right now'}" + (f" ({tier} tier)." if model else f" — {note}.")
    try:      # know-how skills (SKILL.md) that any task uses, not only specialist jobs
        from core import skills as skills_mod
        knowhow = [k.name for k in skills_mod.all_skills() if k.name not in all_packs]
        if knowhow:
            s += f" Know-how I use in any task: {', '.join(sorted(knowhow))}."
    except Exception:
        pass
    return s


def install_skill(name: str, then_task: str = "") -> str:
    """Install a skill's tools (after the user said yes). pip → venv; apt → a sudo terminal (undoable)."""
    p = packs_mod.get(name)
    if not p:
        return f"[-] I don't have a skill called {name}."
    if os.environ.get("DEMASCAS_NO_UI") == "1":
        return "[-] Not installing anything in test mode."
    m = budget.missing(p)
    if not (m["apt"] or m["pip"] or m["bin"]):
        return ask_specialist(then_task, p.name) if then_task else f"The {p['title']} skill is ready."
    ok, why = budget.can_add(p["requires"].get("disk_mb", 100) << 20)
    if not ok:
        return f"[-] Not installing: {why}."
    from core.safety import guard
    log, ids = [], _installs()
    if m["pip"]:
        r = guard.apply(f"{budget.pip_exe()} install " + " ".join(m["pip"]), origin="voice",
                        why=f"tools for the {p['title']} skill", background=False)
        log.append(r["text"][-200:] if not r["ok"] else f"installed {', '.join(m['pip'])}")
        if r.get("id"):
            ids.setdefault(p.name, []).append(r["id"])
        if not r["ok"]:
            _save_installs(ids)
            return f"[-] Installing {', '.join(m['pip'])} failed: {r['text'][-300:]}"
    if m["apt"]:
        r = guard.apply("sudo apt-get install -y --no-install-recommends " + " ".join(m["apt"]), origin="voice",
                        why=f"tools for the {p['title']} skill")
        if r.get("id"):
            ids.setdefault(p.name, []).append(r["id"])
        _save_installs(ids)
        if r.get("status") == "needs_confirmation":
            return r["text"]
        return (f"I've opened a terminal to install {', '.join(m['apt'])} — type your password there. "
                f"When it finishes, ask me again" + (f" to {then_task[:80]}." if then_task else "."))
    _save_installs(ids)
    if then_task:
        return ask_specialist(then_task, p.name)
    return f"The {p['title']} skill is ready."


def remove_skill(name: str) -> str:
    """Uninstall what DEMASCAS installed for a skill (undoes those installs through the failsafes)."""
    p = packs_mod.get(name)
    if not p:
        return f"[-] I don't have a skill called {name}."
    ids = _installs()
    mine = ids.pop(p.name, [])
    if not mine:
        return (f"I didn't install anything for the {p['title']} skill — its tools were already on your "
                "computer, so I'm leaving them.")
    from core.safety import tools as safety_tools
    out = [safety_tools.undo_change(i) for i in reversed(mine)]
    _save_installs(ids)
    return f"Removed the {p['title']} skill's tools. " + " ".join(o for o in out if o)[:400]


def skills_disk_usage() -> str:
    u = budget.usage()
    s = budget.settings()
    gb = lambda b: f"{b / (1 << 30):.1f} GB"
    tools = sum(u["tools"].values())
    parts = [f"{m} {gb(b)}" for m, b in u["models"].items()] + \
            ([f"the skills' tools {gb(tools)}"] if tools > 50 << 20 else [])
    if u["jobs"] > 50 << 20:
        parts.append(f"job folders {gb(u['jobs'])}")
    if u["outputs"] > 50 << 20:
        parts.append(f"delivered files {gb(u['outputs'])}")
    import shutil
    free = shutil.disk_usage("/").free
    return (f"My skills use {gb(u['total'])} of their {s['disk_budget_gb']} GB budget"
            + (f" ({', '.join(parts)})" if parts else "") + f". {gb(free)} is free on your disk; "
            f"I always leave at least {s['keep_free_gb']} GB.")


def remove_big_model(model: str = "", confirmed: bool = False) -> str:
    """Delete a big thinking model from disk (re-downloading it takes a while, so this asks first)."""
    installed = slot_mod._installed()
    cands = [m for m in slot_mod.configured_big() if m in installed]
    model = model or (cands[0] if cands else "")
    if model not in installed:
        return "[-] That model isn't downloaded."
    if not confirmed:
        return _pending(f"Delete {model} ({installed[model] / (1 << 30):.0f} GB)? Getting it back means downloading "
                        "it again.", "remove_big_model", {"model": model, "confirmed": True})
    import subprocess
    r = subprocess.run(["ollama", "rm", model], capture_output=True, text=True, timeout=120)
    return f"Deleted {model}." if r.returncode == 0 else f"[-] Couldn't delete {model}: {r.stderr[-200:]}"


def model_slot_status() -> dict:
    st = slot_mod.SLOT.status()
    with _lock:
        job = _state["job"]
    if job and st.get("busy"):
        st["title"] = job.pack["title"]
        st["job_status"] = job.status
    return st


_OWNERS = {"troubleshooter": "investigating a problem", "research": "researching", "planner": "planning a task",
           "screen_task": "reading your screen", "assignment": "writing code for the assignment",
           "advisor": "preparing guidance"}
_said_busy = {"job": None, "at": 0.0}


def busy_speech() -> str:
    """What the daemon says when an LLM command arrives while the slot is busy ('' = not busy). It names the job
    ("researching: best starting points for data science") — "busy with something", four times in a row, was useless —
    and is short when said again for the same job."""
    import time as _t
    st = model_slot_status()
    if not st.get("busy"):
        return ""
    if st.get("shared"):
        from core.llm import parallel_slots
        if parallel_slots() >= 2:
            return ""  # Ollama runs two requests at once: the daemon's goes to the free slot (~1 s, not ~8 s)
        # One Ollama slot. A BACKGROUND job (screen task, research, an investigation…) calls the model back to back:
        # a request let in between two of its calls queued behind the next one — understand waited 20 s, timed out,
        # and the no-context fallback made up an answer (2026-11-26). The planner is the user's own plan: between its
        # calls the daemon may talk.
        if st.get("owner") in ("planner",) and not st.get("calling"):
            return ""
    what = (st.get("title") and f"the {st['title']} job") or st.get("progress") or \
        _OWNERS.get(st.get("owner"), f"a {st.get('owner') or 'background'} job")
    what = what.rstrip(".")
    eta = st.get("eta")
    left = f"about {max(1, round(eta / 60))} more minute{'s' if round(eta / 60) > 1 else ''}" if eta else \
        f"it started {max(1, round((st.get('elapsed') or 0) / 60))} minute{'s' if (st.get('elapsed') or 0) >= 90 else ''} ago"
    job = (st.get("owner"), st.get("started"))
    again = _said_busy["job"] == job and _t.time() - _said_busy["at"] < 300
    _said_busy.update(job=job, at=_t.time())
    if again:
        return f"Still {what} — {left}. Say 'stop thinking' to stop it."
    return (f"My thinking model is busy {what if what.startswith(('investigating', 'researching', 'planning', 'reading', 'writing')) else 'with ' + what} "
            f"— {left}. I can still open apps, control media and do shortcuts meanwhile, or say 'stop thinking' to stop it.")
