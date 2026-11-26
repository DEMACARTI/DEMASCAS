"""
Root changes, made observable and undoable.

Instead of typing `sudo <command>` into a terminal and never hearing back, DEMASCAS
types `sudo bash ~/.demascas/changes/<id>/apply.sh`. The wrapper:

  1. shows what it will do and waits for Enter
  2. copies itself and the undo script into root-owned /var/lib/demascas/changes/<id>/ (0700)
  3. pre-flight: free space, battery, no package manager running
  4. backs up every file the command touches (as root) and moves instead of deleting
  5. takes a Timeshift snapshot first when the change is big (upgrades, kernels, drivers, boot)
  6. runs the command
  7. post-checks (fstab, sudoers, grub syntax) — a failed check is undone on the spot
  8. arms a root revert timer (180 s) that does nothing once DEMASCAS writes the
     `keep` flag — so if the change broke the session and DEMASCAS can't confirm, it reverts
  9. writes the exit code and output to ~/.demascas/changes/<id>/result/ for DEMASCAS

A watcher thread waits for the result, checks the vitals, and keeps or lets it revert.
"""

from __future__ import annotations

import os
import shlex
import threading
import time

from core.safety import journal, recipes, snapshots, vitals
from core.safety.recipes import default_sh

ROOT_TIMER = 180
WAIT_FOR_PASSWORD = 30 * 60
q = shlex.quote


def _strip_sudo(line: str) -> str:
    """The wrapper already runs as root: 'sudo a && sudo b; c' → 'a && b; c'."""
    import re
    return re.sub(r"(^|&&|\|\||;|\|)(\s*)sudo\s+(-\S+\s+)*", r"\1\2", line.strip())


def wrapper_script(entry: dict, r: recipes.Recipe, snapshot_required: bool) -> tuple[str, str]:
    """(apply.sh, undo.sh) for a root change."""
    rdir = os.path.join(journal.root_base(), entry["id"])
    udir = journal.change_dir(entry["id"])
    owner = f"{os.getuid()}:{os.getgid()}"
    files = os.path.join(rdir, "files")

    undo = ["#!/bin/bash", f"# DEMASCAS undo (root) for: {entry['title']}", "set -u",
            f"UDIR={q(udir)}", f"RDIR={q(rdir)}",
            'if [ "$(id -u)" -ne 0 ]; then echo "Run it with sudo"; exit 1; fi',
            'if [ "${1:-}" = "--timer" ] && [ -e "$UDIR/keep" ]; then exit 0; fi',
            'if [ -e "$UDIR/undone" ]; then echo "Already undone."; exit 0; fi', "fail=0"]
    steps = [_strip_sudo(u) for u in reversed(r.undo)]
    for i, (path, _) in enumerate(r.backups):
        b = f"{files}/backup/{i}_{os.path.basename(path.rstrip('/'))}"
        steps.append(f"if [ -e {q(b)} ]; then rm -rf -- {q(path)}; cp -a -- {q(b)} {q(path)}; fi")
    for i, (path, _) in enumerate(r.created):
        away = f"{files}/created/{i}_{os.path.basename(path.rstrip('/'))}"
        steps.append(f"if [ -e {q(path)} ]; then mkdir -p {q(os.path.dirname(away))}; mv -- {q(path)} {q(away)}; fi")
    for src, dest, _ in r.moves:
        steps.append(f"mkdir -p {q(os.path.dirname(src))} && mv -- {q(dest)} {q(src)}")
    if r.snapshot:
        steps.append('if [ -s "$RDIR/snapshot" ] && [ "${1:-}" != "--timer" ]; then '
                     'echo "Restoring the system snapshot $(cat "$RDIR/snapshot") — the computer restarts after."; '
                     'timeshift --restore --snapshot "$(cat "$RDIR/snapshot")" --scripted --yes; fi')
    for s in steps:
        undo.append(f"{{ {s} ; }} || {{ echo {q('[!] undo step failed: ' + s)} >&2; fail=1; }}")
    undo += [f'echo "$(date +%s) ${{1:-manual}} $fail" > "$UDIR/undone"; chown {owner} "$UDIR/undone"',
             'if [ "$fail" = 0 ]; then echo "Undone."; else echo "Undone, with errors (see above)."; fi', "exit $fail"]
    undo_text = "\n".join(undo) + "\n"

    pkg = bool(r.packages) or "apt" in entry["command"] or "dpkg" in entry["command"]
    lines = ["#!/bin/bash", f"# DEMASCAS root change {entry['id']}", "set -u",
             f"UDIR={q(udir)}", f"RDIR={q(rdir)}",
             'result() { mkdir -p "$UDIR/result"; echo "$1" > "$UDIR/result/exit_code"; '
             f'[ -f "$RDIR/output.log" ] && cp "$RDIR/output.log" "$UDIR/result/output.log"; chown -R {owner} "$UDIR/result"; }}',
             'if [ "$(id -u)" -ne 0 ]; then echo "Run it with sudo"; exit 1; fi',
             "echo", f"echo {q('DEMASCAS will run:  ' + r.run)}",
             f"echo {q('It can be undone: backups and the undo steps go to ' + rdir)}",
             *([f"echo {q('First it takes a Timeshift system snapshot (a few minutes).')}"] if r.snapshot else []),
             'read -r -p "Press Enter to go ahead (Ctrl+C to cancel) " _',
             'mkdir -p "$RDIR/files" && chmod 700 "$RDIR"',
             'cp -- "$0" "$RDIR/apply.sh"',
             "cat > \"$RDIR/undo.sh\" <<'DEMASCAS_UNDO'", undo_text.rstrip("\n"), "DEMASCAS_UNDO",
             'chmod 700 "$RDIR/undo.sh"',
             # pre-flight
             'free_kb=$(df --output=avail / | tail -1)',
             'if [ "$free_kb" -lt 2097152 ]; then echo "[!] Less than 2 GB free — not changing anything."; result 90; exit 90; fi']
    if pkg:
        lines += ['for b in /sys/class/power_supply/BAT*; do [ -e "$b/capacity" ] || continue; '
                  'ac=$(cat /sys/class/power_supply/A*/online 2>/dev/null | head -1); '
                  'if [ "${ac:-1}" != 1 ] && [ "$(cat "$b/capacity")" -lt 30 ]; then '
                  'echo "[!] Battery below 30% — plug in first."; result 90; exit 90; fi; done',
                  'if command -v fuser >/dev/null && fuser /var/lib/dpkg/lock-frontend >/dev/null 2>&1; then '
                  'echo "[!] Another package install is running — try again when it finishes."; result 90; exit 90; fi']
    # backups (as root)
    for i, (path, _) in enumerate(r.backups):
        b = f"{files}/backup/{i}_{os.path.basename(path.rstrip('/'))}"
        lines.append(f"mkdir -p {q(os.path.dirname(b))} && cp -a -- {q(path)} {q(b)} || "
                     f"{{ echo {q('[!] Could not back up ' + path + ' — not changing anything.')}; result 90; exit 90; }}")
    if r.snapshot:
        lines.append(snapshots.create_lines(entry["title"], required=snapshot_required))
    run = _strip_sudo(r.run)
    lines += ['echo', '( set -o pipefail; ' + run + ' ) 2>&1 | tee "$RDIR/output.log"', "code=${PIPESTATUS[0]}"]
    # post-checks for files that can stop the machine from booting or you from using sudo
    targets = [p for p, _ in r.backups] + [p for p, _ in r.created]
    checks = []
    if any(p == "/etc/fstab" for p in targets):
        checks.append("findmnt --verify --tab-file /etc/fstab >/dev/null 2>&1")
    if any(p.startswith("/etc/sudoers") for p in targets):
        checks.append("visudo -c >/dev/null 2>&1")
    if any(p == "/etc/default/grub" for p in targets):
        checks.append("bash -n /etc/default/grub")
    if checks:
        lines.append(f'if [ "$code" = 0 ] && ! {{ {" && ".join(checks)} ; }}; then '
                     'echo "[!] The change left a broken system file — undoing it now."; bash "$RDIR/undo.sh" check; code=92; fi')
    if r.undo or r.backups or r.created or r.moves:
        # the dead-man's switch: undone in 3 minutes unless DEMASCAS confirms everything still works
        timer = "" if r.snapshot and not (r.undo or r.backups) else \
            (f'systemd-run --quiet --collect --on-active={ROOT_TIMER} --timer-property=AccuracySec=1s --unit=demascas-revert-{entry["id"]} '
             f'/bin/bash "$RDIR/undo.sh" --timer || echo "[!] couldn\'t arm the revert timer"')
        if timer:
            lines.append(f'if [ "$code" = 0 ]; then {timer}; fi')
    lines += ['result "$code"',
              'if [ "$code" = 0 ]; then echo "Done. DEMASCAS is checking that everything still works — you can close this."; '
              'else echo "It failed (exit $code). Nothing else was changed."; fi']
    return "\n".join(lines) + "\n", undo_text


def start(command: str, origin: str = "voice", plan_id: str = "", why: str = "", irreversible_ok: bool = False,
          sh=default_sh, open_terminal=None) -> dict:
    entry = journal.new((why or command)[:120], command, origin=origin, plan_id=plan_id, why=why, root=True)
    rdir = os.path.join(journal.root_base(), entry["id"])
    r = recipes.prepare(command, sh, change_files=os.path.join(rdir, "files"))
    if r.snapshot and not irreversible_ok:
        ready, why_not = snapshots.ready()
        if not ready:
            entry["status"] = "cancelled"
            journal.save(entry)
            import json
            return {"ok": False, "status": "needs_confirmation", "id": entry["id"], "regressions": [],
                    "text": json.dumps({"status": "pending_confirmation",
                                        "confirm_speech": f"This is a big system change, and I can't take a snapshot first "
                                                          f"({why_not}), so I couldn't undo it. Do it anyway?",
                                        "pending_tool": "run_command_confirmed",
                                        "pending_args": {"command": command, "irreversible_ok": True,
                                                         "origin": origin, "plan_id": plan_id, "reason": why}})}
    entry.update(undo=r.undo, reversible=r.reversible or r.snapshot, scope=sorted(r.scope), run=r.run,
                 note=r.why_not or r.note, snapshot=r.snapshot)
    entry["vitals_before"] = vitals.measure(r.scope, sh)
    apply_sh, _ = wrapper_script(entry, r, snapshot_required=not irreversible_ok)
    path = os.path.join(journal.change_dir(entry["id"]), "apply.sh")
    with open(path, "w") as fh:
        fh.write(apply_sh)
    os.chmod(path, 0o600)
    journal.save(entry)
    if open_terminal is None:
        from actuators.shell import _open_prefilled_terminal as open_terminal
    if os.environ.get("DEMASCAS_NO_UI") == "1" or not open_terminal(f"sudo bash {q(path)}"):
        entry["status"] = "failed"
        journal.event(entry, "couldn't open a terminal")
        return {"ok": False, "id": entry["id"], "status": "failed", "regressions": [],
                "text": f"[-] '{command}' needs your password and I couldn't open a terminal. Please run: sudo bash {path}"}
    threading.Thread(target=_wait_result, args=(entry["id"], sh), daemon=True).start()
    extra = " It takes a system snapshot first." if r.snapshot else ""
    return {"ok": True, "id": entry["id"], "status": "applying", "regressions": [],
            "text": f"This needs your admin password, so I opened a terminal. Press Enter and type your password there.{extra} "
                    f"I'll check that everything still works afterwards, and undo it if not."}


def _wait_result(cid: str, sh, poll: float = 2.0) -> None:
    from core.safety.guard import _announce, disarm_timer
    res = os.path.join(journal.change_dir(cid), "result", "exit_code")
    deadline = time.time() + WAIT_FOR_PASSWORD
    while not os.path.exists(res):
        if time.time() > deadline:
            e = journal.load(cid)
            if e:
                e["status"] = "cancelled"
                journal.event(e, "the terminal was never run")
            return
        time.sleep(poll)
    entry = journal.load(cid)
    try:
        code = int(open(res).read().strip() or 1)
    except ValueError:
        code = 1
    entry["code"] = code
    try:
        entry["result"] = open(os.path.join(journal.change_dir(cid), "result", "output.log"), errors="replace").read()[-1500:]
    except OSError:
        pass
    if code != 0:
        entry["status"] = "failed"
        journal.event(entry, f"root command failed (exit {code})")
        _announce(f"The command in the terminal failed (exit {code})." +
                  (" It undid itself." if code == 92 else " Nothing else was changed." if code in (90, 91) else
                   " Say 'undo that' if it changed anything."))
        return
    entry["status"] = "watching"
    journal.save(entry)
    from core.safety.guard import SETTLE, WATCH
    for wait in (SETTLE, WATCH):
        time.sleep(wait)
        later = vitals.measure(entry["scope"], sh)
        bad = vitals.regressions(entry["vitals_before"], later)
        if bad:
            entry["vitals_after"] = later
            journal.event(entry, f"broke {bad} — not confirming, the root timer undoes it")
            _announce(f"That change broke {vitals.describe(bad, later)}. It undoes itself within three minutes; "
                      f"say 'undo that' to do it now.")
            return
    entry["status"] = "kept"
    entry["kept_at"] = time.time()
    entry["vitals_after"] = later
    journal.event(entry, "checked: everything still works — kept")
    disarm_timer(entry)  # writes the keep flag the root timer looks for
    _announce("Done — I checked, and everything still works.")


def undo(entry: dict, reason: str) -> str:
    """Root undo needs the password: open a terminal with it typed in."""
    from actuators.shell import _open_prefilled_terminal
    script = os.path.join(journal.root_base(), entry["id"], "undo.sh")
    try:
        os.remove(os.path.join(journal.change_dir(entry["id"]), "keep"))
    except OSError:
        pass
    if os.environ.get("DEMASCAS_NO_UI") == "1" or not _open_prefilled_terminal(f"sudo bash {q(script)} manual"):
        return f"To undo {entry['title']}, run: sudo bash {script}"
    journal.event(entry, f"undo requested ({reason}) — terminal opened")
    return f"Undoing {entry['title']} needs your password — I opened a terminal with it typed in."
