"""
The failsafe around every change DEMASCAS makes.

  assess(command)  read_only | reversible | reversible_root | irreversible | irreversible_root | protected
  apply(command)   for a changing command:
                     1. work out the undo (recipes.prepare) and back up what it touches
                     2. measure the vitals it could affect (vitals.measure)
                     3. arm a revert timer OUTSIDE DEMASCAS (systemd-run --user, 90 s): if DEMASCAS
                        crashes or the screen freezes, the change still gets undone
                     4. run it
                     5. vitals at +3 s: anything that broke → undo now
                     6. vitals at +30 s (background): still fine → keep (timer cancelled); broke → undo
                   root changes go through rootwrap (one terminal, one password; the root side
                   arms its own timer) and are checked the same way when the result comes back
  undo(...)        run a change's undo.sh, check, record
  aftercare        for 10 minutes after a change, a vital that breaks → "This started right after
                   I changed X. Undo it?"; no answer in 60 s and it's critical → undone

Never trusted to the model: what is reversible, what is protected, and whether something broke.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time

from core.safety import journal, recipes, vitals
from core.safety.recipes import default_sh
from core.utils import system_env

SETTLE = 3.0
WATCH = 30.0
TIMER = 90          # seconds before the dead-man's switch reverts an unconfirmed change
AFTERCARE = 600     # seconds a kept change stays watched
ANSWER_WAIT = 60    # seconds to wait for "undo it?" before undoing a critical breakage
RECENT = 600        # "undo that" means a DEMASCAS change only if one happened this recently
AUTO_ORIGINS = {"troubleshooter", "routine", "self"}

_lock = threading.Lock()


def _announce(speech: str, **kw) -> None:
    try:
        from core import announcements
        announcements.push(speech, **kw)
    except Exception:
        print(f"[🛟 SAFETY] {speech}")


def _read_only(command: str) -> bool:
    from actuators.shell import _read_only as ro
    return ro(command)


# ══════════════════════════════════════════════════════════════════════
# Assessment
# ══════════════════════════════════════════════════════════════════════

def assess(command: str, sh=default_sh) -> dict:
    command = (command or "").strip()
    if not command or _read_only(command):
        return {"tier": "read_only", "reason": "", "recipe": None}
    if command.startswith("demascas:"):
        r = recipes.Recipe(run=command, scope={"demascas", "audio_out", "audio_in"})
        return {"tier": "reversible", "reason": "", "recipe": r}
    r = recipes.prepare(command, sh)
    if r.protected:
        return {"tier": "protected", "reason": r.protected, "recipe": r}
    if r.root:
        tier = "reversible_root" if (r.reversible or r.snapshot) else "irreversible_root"
    else:
        tier = "reversible" if r.reversible else "irreversible"
    return {"tier": tier, "reason": r.why_not or r.note, "recipe": r}


def confirm_speech(command: str, purpose: str, sh=default_sh) -> tuple[str, dict]:
    """What to say before asking to run a changing command, and extra args for the yes."""
    a = assess(command, sh)
    if a["tier"] == "protected":
        return f"I won't run {command}: {a['reason']}.", {"refused": True}
    if a["tier"] in ("irreversible", "irreversible_root"):
        return (f"{purpose} need to run this command: {command}. I can't undo this one — {a['reason']}. "
                f"Do you still want me to run it?", {"irreversible_ok": True})
    tail = " I'll take a system snapshot first, so it can be undone." if a["recipe"] and a["recipe"].snapshot else \
        " I can undo it if anything goes wrong."
    return f"{purpose} need to run this command: {command}.{tail} Should I run it?", {}


# ══════════════════════════════════════════════════════════════════════
# The dead-man's switch
# ══════════════════════════════════════════════════════════════════════

def _timer_unit(cid: str) -> str:
    return f"demascas-revert-{cid}"


def arm_timer(entry: dict, seconds: int | None = None) -> bool:
    seconds = seconds or TIMER
    if os.environ.get("DEMASCAS_SAFETY_NO_TIMER") == "1" or not shutil.which("systemd-run"):
        return False
    undo = os.path.join(journal.change_dir(entry["id"]), "undo.sh")
    env = [f"--setenv={k}={v}" for k, v in system_env().items()
           if k in ("HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "DISPLAY", "WAYLAND_DISPLAY", "PATH", "USER")]
    p = subprocess.run(["systemd-run", "--user", "--quiet", "--collect", f"--on-active={seconds}", *env,
                        "--timer-property=AccuracySec=1s",  # (the default lets it fire up to a minute late)
                        f"--unit={_timer_unit(entry['id'])}", "/bin/bash", undo, "--timer"],
                       capture_output=True, text=True)
    if p.returncode != 0:
        journal.event(entry, f"couldn't arm the revert timer: {p.stderr.strip()[:120]}")
        return False
    journal.event(entry, f"revert timer armed ({seconds} s)")
    return True


def disarm_timer(entry: dict) -> None:
    open(os.path.join(journal.change_dir(entry["id"]), "keep"), "w").close()  # the root timer reads this flag
    if shutil.which("systemctl") and os.environ.get("DEMASCAS_SAFETY_NO_TIMER") != "1":
        subprocess.run(["systemctl", "--user", "stop", f"{_timer_unit(entry['id'])}.timer"], capture_output=True)


# ══════════════════════════════════════════════════════════════════════
# Running a change
# ══════════════════════════════════════════════════════════════════════

def _backup_steps(entry: dict, r: recipes.Recipe) -> list[str]:
    """Copy what the command will touch into the change folder; return the undo lines for it."""
    files = os.path.join(journal.change_dir(entry["id"]), "files")
    undo = []
    for i, (path, root) in enumerate(r.backups):
        if root:
            continue  # the root wrapper backs these up as root
        dest = os.path.join(files, "backup", f"{i}_{os.path.basename(path.rstrip('/'))}")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        cp = subprocess.run(["cp", "-a", "--", path, dest], capture_output=True, text=True)
        if cp.returncode != 0:
            raise RuntimeError(f"couldn't back up {path}: {cp.stderr.strip()[:120]}")
        undo.append(f"rm -rf -- {shlex.quote(path)} && cp -a -- {shlex.quote(dest)} {shlex.quote(path)}"
                    if os.path.isdir(path) else f"cp -a -- {shlex.quote(dest)} {shlex.quote(path)}")
    for i, (path, root) in enumerate(r.created):
        if root:
            continue
        away = os.path.join(files, "created", f"{i}_{os.path.basename(path.rstrip('/'))}")
        undo.append(f"if [ -e {shlex.quote(path)} ]; then mkdir -p {shlex.quote(os.path.dirname(away))} && "
                    f"mv -- {shlex.quote(path)} {shlex.quote(away)}; fi")
    for src, dest, root in r.moves:
        if not root:
            undo.append(f"mkdir -p {shlex.quote(os.path.dirname(src))} && mv -- {shlex.quote(dest)} {shlex.quote(src)}")
    return undo


def execute(command: str, timeout: float | None = None) -> tuple[int | None, str]:
    """Run a command as the user: (exit code — None if still running after `timeout` — , output).
    The default is the shell's own cap (actuators/shell.py _TIMEOUT), so there is one setting, not two."""
    from actuators import shell
    code, output, _ = shell._execute(command, shell._TIMEOUT if timeout is None else timeout)
    return code, output


def apply(command: str, origin: str = "voice", plan_id: str = "", why: str = "", irreversible_ok: bool = False,
          sh=default_sh, run=execute, settle: float = SETTLE, watch: float = WATCH, background: bool = True,
          act=None) -> dict:
    """Run a changing command inside the failsafe. Returns {ok, text, id, status, regressions}."""
    command = command.strip()
    a = assess(command, sh)
    if a["tier"] == "read_only":
        code, out = run(command)
        return {"ok": code == 0, "text": out, "id": "", "status": "read_only", "regressions": [], "code": code}
    if a["tier"] == "protected":
        return {"ok": False, "text": f"[-] I won't run '{command}': {a['reason']}.", "id": "", "status": "refused",
                "regressions": []}
    irreversible = a["tier"] in ("irreversible", "irreversible_root")
    if irreversible and origin in AUTO_ORIGINS:
        return {"ok": False, "text": f"[-] Not running '{command}' on my own: I couldn't undo it ({a['reason']}).",
                "id": "", "status": "refused", "regressions": []}
    if irreversible and not irreversible_ok:
        return {"ok": False, "status": "needs_confirmation", "id": "", "regressions": [],
                "text": json.dumps({"status": "pending_confirmation",
                                    "confirm_speech": f"I can't undo {command} — {a['reason']}. Do you still want me to run it?",
                                    "pending_tool": "run_command_confirmed",
                                    "pending_args": {"command": command, "irreversible_ok": True,
                                                     "origin": origin, "plan_id": plan_id, "reason": why}})}
    if a["recipe"].root:
        from core.safety import rootwrap
        return rootwrap.start(command, origin=origin, plan_id=plan_id, why=why, irreversible_ok=irreversible_ok, sh=sh)

    entry = journal.new(_title(command, why), command, origin=origin, plan_id=plan_id, why=why)
    r = recipes.prepare(command, sh, change_files=os.path.join(journal.change_dir(entry["id"]), "files"))
    try:
        backup_undo = _backup_steps(entry, r)
    except RuntimeError as e:
        entry["status"] = "failed"
        journal.event(entry, str(e))
        return {"ok": False, "text": f"[-] I didn't run it: {e}.", "id": entry["id"], "status": "failed", "regressions": []}
    entry.update(undo=list(reversed(r.undo)) + list(reversed(backup_undo)), reversible=not irreversible,
                 scope=sorted(r.scope), note=r.why_not or r.note, run=r.run)
    entry["vitals_before"] = vitals.measure(r.scope, sh)
    journal.save(entry)
    armed = arm_timer(entry) if entry["undo"] else False

    print(f"[🛟 SAFETY] {entry['id']}: running {r.run!r} (undo: {len(entry['undo'])} step(s), timer: {armed})")
    if command.startswith("demascas:") and act:
        act(command.split(":", 1)[1])
        code, out = 0, f"asked the daemon to {command.split(':', 1)[1]}"
    else:
        code, out = run(r.run)
    entry["result"] = out[-1500:]
    entry["code"] = code
    if code not in (0, None):
        # It failed part-way: put back whatever it did change
        undone = undo(entry, reason=f"the command failed (exit {code})", sh=sh, speak=False) if entry["undo"] else ""
        entry = journal.load(entry["id"]) or entry
        entry["status"] = "failed"
        journal.save(entry)
        disarm_timer(entry)
        return {"ok": False, "id": entry["id"], "status": "failed", "regressions": [], "code": code,
                "text": f"[-] Command failed (exit {code}): {command}\n{out}" + (f"\n{undone}" if undone else "")}

    entry["status"] = "watching"
    journal.save(entry)
    time.sleep(settle)
    after = vitals.measure(r.scope, sh)
    bad = vitals.regressions(entry["vitals_before"], after)
    entry["vitals_after"] = after
    if bad:
        msg = undo(entry, reason=f"it broke {vitals.describe(bad, after)}", sh=sh, speak=False)
        return {"ok": False, "id": entry["id"], "status": "reverted", "regressions": bad, "code": code,
                "text": f"[-] That broke {vitals.describe(bad, after)}, so I undid it right away. {msg}"}
    journal.save(entry)
    if background:
        threading.Thread(target=_watch, args=(entry["id"], watch, sh), daemon=True).start()
    else:
        _watch(entry["id"], watch, sh)
    note = " I can undo this — just say 'undo that'." if entry["undo"] else ""
    from actuators.shell import format_result
    return {"ok": True, "id": entry["id"], "status": "watching", "regressions": [], "code": code,
            "text": format_result(command, code, out) + note}


def _title(command: str, why: str) -> str:
    return (why or command)[:120]


def _watch(cid: str, after: float, sh) -> None:
    """+30 s: still fine → keep; broke → undo and say so."""
    time.sleep(after)
    entry = journal.load(cid)
    if not entry or entry["status"] != "watching":
        return
    later = vitals.measure(entry["scope"], sh)
    bad = vitals.regressions(entry["vitals_before"], later)
    if bad:
        entry["vitals_after"] = later
        undo(entry, reason=f"it broke {vitals.describe(bad, later)}", sh=sh)
        return
    entry["status"] = "kept"
    entry["kept_at"] = time.time()
    journal.event(entry, "checked after 30 s: everything still works — kept")
    disarm_timer(entry)


# ══════════════════════════════════════════════════════════════════════
# Undo
# ══════════════════════════════════════════════════════════════════════

def undo(entry: dict, reason: str = "you asked", sh=default_sh, speak: bool = True) -> str:
    """Run the change's undo.sh (root ones: in a terminal) and record the result."""
    with _lock:
        entry = journal.load(entry["id"]) or entry
        if entry["status"] in ("undone", "reverted"):
            return "That was already undone."
        if entry.get("root"):
            from core.safety import rootwrap
            return rootwrap.undo(entry, reason)
        if not entry.get("undo"):
            entry["status"] = "kept"
            journal.event(entry, f"nothing to undo ({reason})")
            return f"There's nothing I can undo for {entry['title']}." + (f" {entry['note']}" if entry.get("note") else "")
        disarm_timer(entry)  # don't let the timer run it a second time
        script = os.path.join(journal.change_dir(entry["id"]), "undo.sh")
        try:
            os.remove(os.path.join(journal.change_dir(entry["id"]), "keep"))
        except OSError:
            pass
        p = subprocess.run(["bash", script, "manual"], capture_output=True, text=True, timeout=120, env=system_env())
        ok = p.returncode == 0
        auto = reason != "you asked"
        entry["status"] = ("reverted" if auto else "undone") if ok else "undo_failed"
        journal.event(entry, f"undo ({reason}): {'ok' if ok else 'FAILED'} {p.stdout.strip()[-200:]} {p.stderr.strip()[-300:]}")
        later = vitals.measure(entry.get("scope") or recipes.BASE_SCOPE, sh)
        still = vitals.regressions(entry.get("vitals_before", {}), later)
        entry["vitals_undo"] = later
        journal.save(entry)
    if not ok:
        msg = (f"I tried to undo {entry['title']}, but the undo failed: {p.stderr.strip()[-200:]}. "
               f"The steps are in {script} — I can open them in a terminal.")
    elif still:
        msg = f"I undid {entry['title']}, but {vitals.describe(still, later)} still isn't right."
    else:
        msg = f"I undid {entry['title']}" + (f" because {reason}" if auto else "") + "; everything is back as it was."
    if speak:
        _announce(msg)
    return msg


# ══════════════════════════════════════════════════════════════════════
# Records for everyday actions (tabs, files, apps)
# ══════════════════════════════════════════════════════════════════════

def record(title: str, undo_steps: list[str], kind: str, origin: str = "voice", plan_id: str = "") -> dict:
    """A change that already happened and needs no vitals guard, only an undo."""
    entry = journal.new(title, kind=kind, origin=origin, plan_id=plan_id)
    entry.update(undo=undo_steps, status="kept", kept_at=time.time())
    journal.save(entry)
    return entry


# ══════════════════════════════════════════════════════════════════════
# Aftercare + recovery (tool-server threads)
# ══════════════════════════════════════════════════════════════════════

def aftercare_once(now: float | None = None, sh=default_sh, announce=_announce) -> list[str]:
    """Kept changes from the last 10 minutes: a vital that broke since → ask; critical and
    no answer within 60 s → undo. Returns the ids acted on."""
    now = now or time.time()
    acted = []
    for e in journal.all_entries(since=now - AFTERCARE):
        if e["status"] != "kept" or e["kind"] != "command" or not e.get("undo") or e.get("user_kept"):
            continue
        later = vitals.measure(e["scope"], sh)
        bad = vitals.regressions(e.get("vitals_before", {}), later)
        if not bad:
            if e.get("asked_at"):
                e.pop("asked_at")
                journal.save(e)
            continue
        if not e.get("asked_at"):
            e["asked_at"] = now
            journal.event(e, f"after the change, {','.join(bad)} broke — asking")
            announce(f"{vitals.describe(bad, later)[0].upper()}{vitals.describe(bad, later)[1:]} stopped working right after "
                     f"I changed {e['title']}. Should I undo that?",
                     pending_tool="undo_change", pending_args={"which": e["id"]},
                     decline_tool="keep_change", decline_args={"which": e["id"]})
            acted.append(e["id"])
        elif now - e["asked_at"] > ANSWER_WAIT and set(bad) & vitals.CRITICAL:
            undo(e, reason=f"{vitals.describe(bad, later)} broke after it and you couldn't answer", sh=sh)
            acted.append(e["id"])
    return acted


def recover(sh=default_sh) -> list[str]:
    """At startup: changes left half-way when DEMASCAS stopped. The revert timer may already
    have undone them; otherwise check the vitals and keep or undo."""
    told = []
    for e in journal.all_entries(since=time.time() - 86400):
        if e["status"] not in ("applying", "watching"):
            continue
        if e.get("root"):
            continue  # the root timer decides; rootwrap's watcher reports
        later = vitals.measure(e.get("scope") or recipes.BASE_SCOPE, sh)
        bad = vitals.regressions(e.get("vitals_before", {}), later)
        if bad or e["status"] == "applying":
            told.append(undo(e, reason="DEMASCAS stopped in the middle of it" + (f" and {vitals.describe(bad, later)} is broken" if bad else ""),
                             sh=sh, speak=False))
        else:
            e["status"] = "kept"
            journal.event(e, "recovered after a restart: everything works — kept")
            disarm_timer(e)
            told.append(f"I kept {e['title']} — it was made just before I stopped, and everything still works.")
    if told:
        _announce("While I was down: " + " ".join(told))
    return told


def start_background() -> None:
    if os.environ.get("DEMASCAS_NO_UI") == "1":
        return

    def loop():
        try:
            recover()
            journal.prune()
        except Exception as e:
            print(f"[🛟 SAFETY] recovery: {type(e).__name__}: {e}")
        while True:
            time.sleep(30)
            try:
                aftercare_once()
            except Exception as e:
                print(f"[🛟 SAFETY] aftercare: {type(e).__name__}: {e}")
    threading.Thread(target=loop, name="safety", daemon=True).start()


# ══════════════════════════════════════════════════════════════════════
# Plan risks — what a plan's read-out must name before the user's one "yes" (daemon planner)
# ══════════════════════════════════════════════════════════════════════

# Sending is a verb used as an action: "Send the reply", "… and submit it", "click Submit". The same words as nouns
# ("check for unread message indicators", "the email from Rohan", "the Submit button is grey") made a screen-reading
# step say "sends something, which can't be taken back" (2026-11-25).
_SEND_VERB = r"(send|submit|post|publish|pay|purchase|buy|order|book|transfer|reply|forward|email|message)"
_SENDS = re.compile(rf"(^|[.;:!]\s*|,\s*(then\s+)?|\b(to|and|then|please|will|i'll|click(ing)?(\s+on)?(\s+the)?|"
                    rf"press(\s+the)?|hit(\s+the)?)\s+){_SEND_VERB}\b(?!\s+(button|count|indicators?|list|preview|"
                    rf"history|thread|box|field)\b)", re.I)
_DELETES = re.compile(r"(^|[.;:!]\s*|,\s*(then\s+)?|\b(to|and|then|please|will|i'll)\s+)(delete|remove|erase|wipe|"
                      r"format|uninstall|empty the trash|clear all)\b", re.I)


def step_risk(step: dict, sh=default_sh) -> dict:
    """{"risk": read|undoable|password|irreversible|external|refused, "say": what the read-out says (or "")}.
    Code decides — the model's plan only proposes."""
    kind = step.get("kind", "")
    title = step.get("title", "")
    if kind == "command":
        cmd = (step.get("command") or "").strip()
        from actuators.shell import _refusal
        why = _refusal(cmd)
        if why:
            return {"risk": "refused", "say": f"I won't run '{title}': {why}."}
        a = assess(cmd, sh)
        tier = a["tier"]
        if tier == "protected":
            return {"risk": "refused", "say": f"I won't do '{title}': {a['reason']}."}
        if tier == "read_only":
            return {"risk": "read", "say": ""}
        if tier == "irreversible":
            return {"risk": "irreversible", "say": f"'{title}' can't be undone ({a['reason'] or 'unknown command'})."}
        if tier == "irreversible_root":
            return {"risk": "irreversible", "say": f"'{title}' needs your password and can't be undone."}
        if tier == "reversible_root":
            return {"risk": "password", "say": f"'{title}' needs your password."}
        return {"risk": "undoable", "say": ""}
    if kind == "tool":
        from core.registry import effect_of, tool_effect
        name = step.get("tool") or step.get("command") or ""
        eff = tool_effect(name)
        if eff not in ("read", "change", "root", "external"):
            eff = effect_of(name)          # not loaded here: the static rules (EXTERNAL, ROOT, READ_*)
        if eff == "read":
            return {"risk": "read", "say": ""}
        if eff == "external":
            return {"risk": "external", "say": f"'{title}' sends or submits something — that can't be taken back."}
        if eff == "root":
            return {"risk": "password", "say": f"'{title}' needs your password."}
        return {"risk": "undoable", "say": ""}
    if kind in ("ui", "web"):
        text = f"{title} {step.get('how', '')}"
        if _SENDS.search(text):
            return {"risk": "external", "say": f"'{title}' sends or submits something — that can't be taken back."}
        if _DELETES.search(text):
            return {"risk": "irreversible", "say": f"'{title}' deletes something."}
        return {"risk": "undoable", "say": ""}
    return {"risk": "read", "say": ""}


def plan_risks(steps) -> str:
    """For the daemon: the risk of each step of a plan (JSON list in the steps' order)."""
    import json as _json
    if isinstance(steps, str):
        try:
            steps = _json.loads(steps)
        except ValueError:
            steps = []
    out = []
    for s in steps or []:
        try:
            out.append(step_risk(s if isinstance(s, dict) else {}))
        except Exception as e:
            out.append({"risk": "undoable", "say": "", "error": str(e)[:80]})
    return _json.dumps(out)
