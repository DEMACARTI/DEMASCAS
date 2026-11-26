"""
DEMASCAS — core/safety/rootd_client.py
Root changes without a password prompt, through demascas-rootd (scripts/rootd/), inside the same failsafe
as everything else: a journal entry ("undo that" / list_changes work), vitals before and after, an
immediate undo on a regression, and a `keep` only after 30 s of everything still working. If DEMASCAS
crashes before that, rootd undoes the change by itself (its own dead-man's switch).
"""

from __future__ import annotations

import json
import os
import shlex
import sys
import threading
import time

from core.safety import journal, vitals
from core.safety.recipes import default_sh

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CLI = os.path.join(ROOT, "scripts", "rootd", "rootd_cli.py")
sys.path.insert(0, os.path.dirname(CLI))
import rootd_cli  # noqa: E402

SETTLE, WATCH = 3.0, 30.0

# what each op can affect, for the vitals check
SCOPE = {"rfkill": {"network", "bluetooth"}, "restart_unit": {"network", "audio_out", "audio_in", "bluetooth", "display"},
         "module": {"network", "audio_out", "audio_in", "bluetooth", "input", "display"},
         "write_sysfs": {"input", "display", "network"}, "sysctl": {"network"}, "udev_trigger": {"input", "audio_in"}}


def sock() -> str:
    return os.environ.get("DEMASCAS_ROOTD_SOCKET", rootd_cli.SOCK)


def call(req: dict, timeout: float = 120) -> dict:
    try:
        return rootd_cli.call(req, sock(), timeout)
    except (OSError, ValueError) as e:
        return {"ok": False, "error": f"rootd isn't reachable ({e})", "unreachable": True}


def available() -> bool:
    return bool(call({"cmd": "ping"}, timeout=3).get("ok"))


def status() -> dict:
    return call({"cmd": "status"}, timeout=90)


def check(op: dict) -> tuple[bool, str]:
    r = call({"cmd": "check", "op": op}, timeout=10)
    return bool(r.get("ok")), r.get("error", "")


def describe(op: dict) -> str:
    k = op.get("op")
    if k == "write_conf":
        return f"write {op.get('path')}"
    if k == "remove_conf":
        return f"remove {op.get('path')}"
    if k == "sysctl":
        return f"set {op.get('key')} to {op.get('value')}"
    if k == "module":
        return f"{op.get('action')} the {op.get('name')} kernel module"
    if k == "rfkill":
        return f"{op.get('action')} {op.get('target')} radio"
    if k == "restart_unit":
        return f"restart {op.get('unit')}"
    if k == "write_sysfs":
        return f"set {op.get('path')} to {op.get('value')}"
    if k == "udev_trigger":
        return f"re-apply device rules for {op.get('subsystem')}"
    return json.dumps(op)[:120]


def scope_of(op: dict) -> set:
    if op.get("op") in ("write_conf", "remove_conf"):
        p = op.get("path", "")
        return {"network", "bluetooth", "audio_out", "audio_in", "input"} if "modprobe" in p or "udev" in p else {"network"}
    return SCOPE.get(op.get("op"), {"network"})


def apply(op: dict, origin: str = "troubleshooter", why: str = "", plan_id: str = "", sh=default_sh,
          settle: float = SETTLE, watch: float = WATCH, background: bool = True) -> dict:
    """Make one rootd change inside the failsafe. Returns {ok, text, id, status, regressions}."""
    title = why or describe(op)
    entry = journal.new(title[:120], command="rootd: " + json.dumps(op)[:400], kind="rootd", origin=origin,
                        plan_id=plan_id, why=why)
    scope = scope_of(op)
    entry.update(scope=sorted(scope), vitals_before=vitals.measure(scope, sh))
    journal.save(entry)
    r = call({"cmd": "apply", "op": op, "timer": 180})
    if not r.get("ok"):
        entry["status"] = "refused" if r.get("refused") else "failed"
        journal.event(entry, f"rootd: {r.get('error') or r.get('text')}")
        return {"ok": False, "id": entry["id"], "status": entry["status"], "regressions": [],
                "text": f"[-] I couldn't {describe(op)}: {r.get('error') or r.get('text')}"}
    rid = r["id"]
    entry["rootd_id"] = rid
    entry["result"] = r.get("text", "")
    if r.get("undoable"):
        entry["undo"] = [f"/usr/bin/python3 {shlex.quote(CLI)} undo {shlex.quote(rid)}"]
    entry["status"] = "watching" if r.get("undoable") else "kept"
    journal.save(entry)
    if not r.get("undoable"):
        return {"ok": True, "id": entry["id"], "status": "kept", "regressions": [],
                "text": f"[+] Done: {describe(op)} ({r.get('text', '')})."}
    time.sleep(settle)
    after = vitals.measure(scope, sh)
    bad = vitals.regressions(entry["vitals_before"], after)
    if bad:
        u = call({"cmd": "undo", "id": rid, "reason": "it broke something"})
        entry.update(status="reverted", vitals_after=after)
        journal.event(entry, f"broke {bad} → undone by rootd: {u.get('text')}")
        return {"ok": False, "id": entry["id"], "status": "reverted", "regressions": bad,
                "text": f"[-] That broke {vitals.describe(bad, after)}, so I undid it right away."}

    def later():
        time.sleep(watch)
        e = journal.load(entry["id"])
        if not e or e["status"] != "watching":
            return
        now = vitals.measure(scope, sh)
        bad2 = vitals.regressions(e["vitals_before"], now)
        if bad2:
            call({"cmd": "undo", "id": rid, "reason": "it broke something"})
            e.update(status="reverted", vitals_after=now)
            journal.event(e, f"broke {bad2} after {watch:.0f} s → undone by rootd")
            return
        k = call({"cmd": "keep", "id": rid})
        e.update(status="kept", kept_at=time.time())
        journal.event(e, f"checked after {watch:.0f} s: everything still works — kept (rootd: {k.get('status')})")
    if background:
        threading.Thread(target=later, daemon=True).start()
    else:
        later()
    return {"ok": True, "id": entry["id"], "status": "watching", "regressions": [],
            "text": f"[+] Done: {describe(op)}. I can undo it — just say 'undo that'."}
