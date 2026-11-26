"""
Every change DEMASCAS makes, with how to undo it.

  ~/.demascas/changes/<id>/change.json   what, why, who asked, status, vitals, undo steps
                           undo.sh       plain bash: works without DEMASCAS
                                         (`scripts/demascas_undo.sh` runs it)
                           files/        backups of files it touched or removed
                           keep          flag: the change was checked and kept
                           undone        written by undo.sh when it ran
  /var/lib/demascas/changes/<id>/        the same for root changes, root-owned (0700):
                                         a script root runs never lives where your user can write

Status: applying → watching → kept | reverted | failed | undone
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import time
import uuid

from core.utils import data_dir

KEEP_DAYS = 30
MAX_BACKUP_BYTES = 2 << 30


def root_base() -> str:
    return os.environ.get("DEMASCAS_SAFETY_ROOT", "/var/lib/demascas/changes")


def base() -> str:
    return data_dir("changes")


def change_dir(cid: str) -> str:
    return os.path.join(base(), cid)


def new_id() -> str:
    now = time.time()
    return time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + f"{int(now * 1000) % 1000:03d}-" + uuid.uuid4().hex[:4]


def new(title: str, command: str = "", kind: str = "command", origin: str = "voice", plan_id: str = "",
        why: str = "", root: bool = False) -> dict:
    cid = new_id()
    os.makedirs(os.path.join(change_dir(cid), "files"), exist_ok=True)
    entry = {"id": cid, "at": time.time(), "title": title, "command": command, "kind": kind, "origin": origin,
             "plan_id": plan_id, "why": why, "root": root, "status": "applying", "undo": [], "reversible": True,
             "note": "", "scope": [], "vitals_before": {}, "vitals_after": {}, "result": "", "events": []}
    save(entry)
    return entry


def save(entry: dict) -> None:
    d = change_dir(entry["id"])
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, "change.json.tmp")
    with open(tmp, "w") as fh:
        json.dump(entry, fh, indent=1, default=str)
    os.replace(tmp, os.path.join(d, "change.json"))
    if not entry.get("root"):
        write_undo_script(entry)


def event(entry: dict, text: str) -> None:
    entry.setdefault("events", []).append(f"{time.strftime('%H:%M:%S')} {text}")
    save(entry)


def load(cid: str) -> dict | None:
    try:
        with open(os.path.join(change_dir(cid), "change.json")) as fh:
            entry = json.load(fh)
    except (OSError, ValueError):
        return None
    # undo.sh may have run on its own (the revert timer, or the terminal script)
    if entry["status"] not in ("undone", "reverted") and os.path.exists(os.path.join(change_dir(cid), "undone")):
        entry["status"] = "reverted" if entry["status"] in ("applying", "watching") else "undone"
        entry.setdefault("events", []).append("undo.sh ran outside DEMASCAS (revert timer or terminal)")
        save(entry)
    return entry


def all_entries(since: float = 0) -> list[dict]:
    """Newest first."""
    try:
        ids = sorted(os.listdir(base()), reverse=True)
    except OSError:
        return []
    out = []
    for cid in ids:
        e = load(cid)
        if e and e.get("at", 0) >= since:
            out.append(e)
    return sorted(out, key=lambda e: e.get("at", 0), reverse=True)


def undoable(entry: dict) -> bool:
    return entry["status"] in ("kept", "watching", "applying") and (entry.get("undo") or entry.get("root"))


# ── undo.sh ───────────────────────────────────────────────────────────

def write_undo_script(entry: dict) -> str:
    """A plain bash script that undoes the change (newest step first). `--timer` (the
    dead-man's switch) does nothing once the change was checked and kept."""
    d = change_dir(entry["id"])
    lines = ["#!/bin/bash", f"# DEMASCAS undo for: {entry['title']}", f"# change {entry['id']}, made {time.ctime(entry['at'])}",
             "set -u", f"DIR={shlex.quote(d)}",
             'if [ "${1:-}" = "--timer" ] && [ -e "$DIR/keep" ]; then exit 0; fi',
             'if [ -e "$DIR/undone" ]; then echo "Already undone."; exit 0; fi',
             "fail=0"]
    for step in entry.get("undo", []):
        lines.append(f"{{ {step} ; }} || {{ echo {shlex.quote('[!] undo step failed: ' + step)} >&2; fail=1; }}")
    lines += ['echo "$(date +%s) ${1:-manual} $fail" > "$DIR/undone"',
              'if [ "$fail" = 0 ]; then echo "Undone."; else echo "Undone, with errors (see above)."; fi',
              'exit $fail']
    path = os.path.join(d, "undo.sh")
    with open(path, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    os.chmod(path, 0o700)
    return path


# ── Housekeeping ──────────────────────────────────────────────────────

def _size(path: str) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def prune(now: float | None = None) -> int:
    """Forget changes older than 30 days (and the oldest kept ones beyond 2 GB of backups).
    Removed files backed up there go to the Trash, not into nothing."""
    now = now or time.time()
    entries = sorted(all_entries(), key=lambda e: e["at"])
    total = sum(_size(change_dir(e["id"])) for e in entries)
    gone = 0
    for e in entries:
        old = now - e["at"] > KEEP_DAYS * 86400
        if not old and total <= MAX_BACKUP_BYTES:
            break
        if e["status"] in ("applying", "watching"):
            continue
        d = change_dir(e["id"])
        removed = os.path.join(d, "files", "removed")
        if os.path.isdir(removed) and shutil.which("gio"):
            for name in os.listdir(removed):
                os.system(f"gio trash -- {shlex.quote(os.path.join(removed, name))} >/dev/null 2>&1")
        total -= _size(d)
        shutil.rmtree(d, ignore_errors=True)
        gone += 1
    return gone
