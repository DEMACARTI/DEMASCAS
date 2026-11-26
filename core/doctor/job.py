"""
The system check as a background job (like assignment mode): "check my system"
returns at once, the scan runs on its own thread, and the result is spoken through
announcements with "Want me to fix …?" — a yes turns the fixes into a plan.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import threading
import time

from core import announcements
from core.doctor import (ROOT, SEVERITY, fixable, human, run_checks, summarize, write_report)
from core.doctor.security import deep_findings
from core.utils import data_dir

_lock = threading.Lock()
_job = {"state": "idle", "depth": "", "started": 0.0, "detail": ""}
_cancel = threading.Event()
ROOT_SCRIPT = os.path.join(ROOT, "scripts", "doctor_root.sh")
DEEP_WAIT = 45 * 60  # how long to wait for the password + root scan


def _no_ui() -> bool:
    return os.environ.get("DEMASCAS_NO_UI") == "1"


def _root_out() -> str:
    return os.path.join(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}", "demascas-doctor")


def _save_last(findings: list[dict], report: str, depth: str) -> None:
    os.makedirs(data_dir("doctor"), exist_ok=True)
    with open(data_dir("doctor", "last.json"), "w") as fh:
        json.dump({"at": time.time(), "depth": depth, "report": report, "findings": findings}, fh)


def load_last() -> dict:
    try:
        with open(data_dir("doctor", "last.json")) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"findings": [], "report": "", "at": 0}


def _set(state: str, detail: str = "") -> None:
    with _lock:
        _job["state"], _job["detail"] = state, detail


def _read_root_results(out: str) -> dict:
    results: dict = {"smart": {}}
    for name in os.listdir(out):
        if not name.endswith(".txt"):
            continue
        with open(os.path.join(out, name), errors="replace") as fh:
            text = fh.read()
        key = name[:-4]
        if key.startswith("smart_"):
            results["smart"][key[6:]] = text
        else:
            results[key] = text.strip() if key == "clamscan_scope" else text
    return results


def _deep(findings: list[dict]) -> tuple[list[dict], str]:
    """Run the root script in a terminal and wait for its results. (findings, note)"""
    if _no_ui():
        return findings, "The deep part needs a terminal, and desktop actions are off."
    out = _root_out()
    subprocess.run(["rm", "-rf", out], check=False)
    os.makedirs(out, exist_ok=True)
    from actuators.shell import _open_prefilled_terminal
    term = _open_prefilled_terminal(f"sudo {shlex.quote(ROOT_SCRIPT)} {shlex.quote(out)}")
    if not term:
        return findings, "I couldn't open a terminal for the deep scan."
    announcements.push("For the deep scan I opened a terminal. Press Enter there and type your password. "
                       "The virus scan can take a while; I'll tell you when it's done.")
    _set("waiting_root", "waiting for your password in the terminal")
    deadline = time.time() + DEEP_WAIT
    while not os.path.exists(os.path.join(out, "done")):
        if _cancel.wait(3) or time.time() > deadline:
            return findings, "The deep scan didn't finish, so only the quick results are in."
        if os.path.exists(os.path.join(out, "started")):
            _set("deep_scan", "scanning as administrator")
    return findings + deep_findings(_read_root_results(out)), ""


def _run(depth: str) -> None:
    try:
        _set("scanning", "quick checks")
        findings, skipped = run_checks("quick")
        note = ""
        if depth == "deep" and not _cancel.is_set():
            findings, note = _deep(findings)
            findings.sort(key=lambda f: SEVERITY[f["severity"]])
        if _cancel.is_set():
            _set("cancelled")
            return
        report = write_report(findings, skipped, depth)
        _save_last(findings, report, depth)
        speech = summarize(findings) + (f" {note}" if note else "")
        offer = fixable(findings)
        if offer:
            speech += f" Want me to fix {'it' if len(offer) == 1 else 'these'}?"
            announcements.push(speech, pending_tool="doctor_fix", pending_args={"which": "safe"},
                               decline_tool="doctor_snooze", decline_args={})
        else:
            announcements.push(speech + " The full report is ready if you want it.")
        _set("done", speech)
    except Exception as e:
        _set("failed", str(e))
        announcements.push(f"The system check failed: {e}")


def system_check(depth: str = "quick") -> str:
    """Start a system check: 'quick' (seconds, no password) or 'deep' (adds virus, rootkit,
    disk-health and package-integrity checks — asks for the password in a terminal)."""
    depth = "deep" if str(depth).lower().startswith(("deep", "full", "virus", "malware")) else "quick"
    with _lock:
        if _job["state"] in ("scanning", "waiting_root", "deep_scan"):
            return f"A system check is already running ({_job['detail']})."
        _job.update(state="scanning", depth=depth, started=time.time(), detail="starting")
    _cancel.clear()
    threading.Thread(target=_run, args=(depth,), name="doctor", daemon=True).start()
    if depth == "deep":
        return "Starting a deep system check. First the quick checks, then I'll need your password for the rest."
    return "Checking your system. This takes a few seconds."


def doctor_status() -> str:
    with _lock:
        state, detail, started = _job["state"], _job["detail"], _job["started"]
    if state == "idle":
        last = load_last()
        if last.get("at"):
            mins = int((time.time() - last["at"]) / 60)
            ago = f"{mins} minutes" if mins < 120 else f"{mins // 60} hours" if mins < 2880 else f"{mins // 1440} days"
            return f"The last system check was {ago} ago. " + summarize(last["findings"])
        return "I haven't checked your system yet. Say 'check my system' to start."
    if state in ("scanning", "waiting_root", "deep_scan"):
        return f"Still going — {detail} ({int(time.time() - started)} seconds so far)."
    return detail or state


def doctor_cancel() -> str:
    _cancel.set()
    _set("cancelled")
    return "Okay, I stopped the system check."


def doctor_report() -> str:
    last = load_last()
    path = last.get("report") or ""
    if not path or not os.path.exists(path):
        return "[-] There's no report yet. Say 'check my system' first."
    if not _no_ui():
        subprocess.Popen(["gio", "open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return f"Opened the report ({os.path.basename(path)})."


def doctor_snooze() -> str:
    """The user said no to fixing: don't offer again until the next check (or a week)."""
    os.makedirs(data_dir("doctor"), exist_ok=True)
    with open(data_dir("doctor", "snoozed"), "w") as fh:
        fh.write(str(time.time()))
    return "Okay. The report is there if you want it later."


def _areas(v) -> set[str]:
    if isinstance(v, str):
        v = [x for x in v.replace(";", ",").split(",")]
    return {str(x).strip().lower() for x in v or [] if str(x).strip()}


_AREA_WORDS = {"storage": "freeing space", "updates": "the updates", "security": "the security items",
               "errors": "the error fixes", "files": "the file fixes", "drivers": "the drivers"}


def doctor_fix(which: str = "safe", exclude="", only="") -> str:
    """The last check's fixes as plan steps (JSON) for the planner: user-level fixes first,
    then every root fix in one terminal (one password), then one read-only check of it all.
    `exclude` / `only`: areas (storage, updates, security, errors, files, drivers…) or finding ids — the user's limits
    ("fix the problems but don't free space" → exclude storage)."""
    w = str(which).lower()
    if w in ("kernel_keep", "kernel_remove", "kernel_test"):  # the one-boot kernel parameter test (kernel.py)
        from core.doctor import kernel
        st = kernel.load_state()
        if w == "kernel_test":
            steps = st.get("steps") or []
            task = f"Test kernel parameters {' '.join(st.get('params', []))} for one boot"
        elif w == "kernel_keep":
            steps, task = kernel.make_permanent_steps(), "Keep the tested kernel parameters"
        else:
            steps, task = kernel.remove_test_steps(), "Remove the kernel test boot entry"
        return json.dumps({"task": task, "steps": steps, "doctor": True}) if steps else "[-] There's no kernel test waiting."
    if str(which).lower() == "diagnosis":  # the troubleshooter's fix for one problem
        from core.doctor.investigate import diagnosis_steps
        plan = diagnosis_steps()
        return json.dumps(plan) if plan and plan["steps"] else "[-] There's no fix waiting from an investigation."
    last = load_last()
    chosen = fixable(last.get("findings", []), "all" if str(which).lower() in ("all", "everything") else "safe")
    skip, keep = _areas(exclude), _areas(only)
    if skip or keep:
        def wanted(f):
            tags = {f.get("area", ""), f.get("id", "").split(":")[0], f.get("id", "")}
            return not (tags & skip) and (not keep or bool(tags & keep))
        left_out = [f for f in chosen if not wanted(f)]
        chosen = [f for f in chosen if wanted(f)]
        if not chosen:
            return "[-] Nothing is left to fix once " + ", ".join(sorted(skip | keep)) + " is left out."
    else:
        left_out = []
    steps, verify, done_when = [], [], []
    user = [f for f in chosen if not f["fix"]["needs_root"]][:6]
    root = [f for f in chosen if f["fix"]["needs_root"]]
    for f in user:
        fx = f["fix"]
        steps.append({"title": fx["title"], "how": f["title"], "kind": "command", "command": fx["command"],
                      "done_when": "the command finishes without an error"})
    if root:
        # Spelled out (not hidden in `bash -c`) so the failsafe can back up and undo each one;
        # it all still runs in one terminal with one password (core/safety/rootwrap.py)
        script = " ; ".join(f"sudo {f['fix']['command']}" for f in root)
        steps.append({"title": "Run the fixes that need your password: " + ", ".join(f["fix"]["title"] for f in root),
                      "how": "one terminal, one password", "kind": "command",
                      "command": script,
                      "done_when": "the terminal opened with the commands"})
        steps.append({"title": "type your password in the terminal and wait for it to finish",
                      "kind": "manual", "how": "Say done when the terminal is finished."})
    for f in chosen:
        if f["fix"].get("verify"):
            verify.append(f["fix"]["verify"])
            done_when.append(f"{f['fix']['title']}: {f['fix']['done_when'] or 'it worked'}")
    if verify:
        steps.append({"title": "Check that the fixes worked", "kind": "command",
                      "command": " ; echo --- ; ".join(verify), "done_when": "; ".join(done_when)})
    freed = sum(f.get("bytes", 0) for f in chosen)
    goal = f"Fix {len(chosen)} problem{'s' if len(chosen) != 1 else ''} from the system check" + \
           (f" and free {human(freed)}" if freed > 1 << 30 else "")
    if left_out:
        what = ", ".join(_AREA_WORDS.get(a, a) for a in sorted(skip)) if skip else \
            f"everything except {', '.join(sorted(keep))}"
        goal += f", leaving out {what} as you asked"
    return json.dumps({"task": goal, "steps": steps, "doctor": True,
                       "left_out": [f["title"] for f in left_out]})


# ══════════════════════════════════════════════════════════════════════
# Background watch — speaks up only when something new goes wrong
# ══════════════════════════════════════════════════════════════════════

WATCH_EVERY = 10 * 60
WEEK = 7 * 86400


def new_alerts(findings: list[dict], notified: dict[str, float], now: float) -> list[dict]:
    """Critical findings not mentioned in the last day (pure — tested)."""
    return [f for f in findings if f["severity"] == "critical" and now - notified.get(f["id"], 0) > 86400]


def _watch_loop() -> None:
    notified: dict[str, float] = {}
    last_spoke = 0.0
    while not _cancel_watch.wait(WATCH_EVERY):
        try:
            from core.doctor.deep import reset_gpu_power_cap
            said = reset_gpu_power_cap()      # stuck after a resume: a reversible profile toggle fixes it
            if said:
                announcements.push(said)
        except Exception as e:
            print(f"[🩺 DOCTOR] GPU power check: {e}")
        try:
            from core.doctor import prepare
            prepare.weekly()
        except Exception as e:
            print(f"[🩺 DOCTOR] weekly drill: {e}")
        try:
            from core.doctor.cases import recheck_after_kernel_change
            for c in recheck_after_kernel_change():
                drv = (c.get("driver") or {}).get("module", "a driver")
                announcements.push(f"After the kernel update, the fix I made for '{c['symptom'][:60]}' ({drv}) doesn't "
                                   f"pass its check any more. Want me to look into it again?",
                                   pending_tool="troubleshoot", pending_args={"symptom": c["symptom"]})
        except Exception as e:
            print(f"[🩺 DOCTOR] driver fix re-check: {e}")
        try:
            from core.doctor.investigate import retry_due
            for symptom in retry_due():
                print(f"[🩺 DOCTOR] an update arrived for an unsolved problem — looking again: {symptom}")
        except Exception as e:
            print(f"[🩺 DOCTOR] retry check: {e}")
        try:
            findings, _ = run_checks("watch", timeout=30)
            now = time.time()
            alerts = new_alerts(findings, notified, now)
            if alerts and now - last_spoke > 3600:
                for f in alerts:
                    notified[f["id"]] = now
                last_spoke = now
                titles = "; ".join(f["title"] for f in alerts[:2])
                announcements.push(f"Heads up: {titles}. Say 'check my system' for details and a fix.")
                continue
            last = load_last().get("at", 0)
            try:
                with open(data_dir("doctor", "snoozed")) as fh:
                    snoozed = float(fh.read() or 0)
            except (OSError, ValueError):
                snoozed = 0
            hour = time.localtime(now).tm_hour
            if now - max(last, snoozed) > WEEK and 10 <= hour <= 20 and now - last_spoke > 3600:
                last_spoke = now
                announcements.push("It's been a week since I last checked your system. Want me to run a check?",
                                   pending_tool="system_check", pending_args={"depth": "quick"},
                                   decline_tool="doctor_snooze", decline_args={})
        except Exception as e:
            print(f"[🩺 DOCTOR] watch: {type(e).__name__}: {e}")


_cancel_watch = threading.Event()


def start_watch() -> None:
    if _no_ui() or os.environ.get("DEMASCAS_DOCTOR_WATCH") == "0":
        return
    threading.Thread(target=_watch_loop, name="doctor-watch", daemon=True).start()
