"""Errors: the journal, failed services, crashes and interrupted package installs."""

from __future__ import annotations

import glob
import json
import os
import re
import shlex
import time

from core.doctor import ROOT, Skip, check, finding, fix, sh

# Kernel messages that mean a device or disk is failing, with what to do about it
_KNOWN = [
    (re.compile(r"Bluetooth: hci\d+: .*(tx timeout|Resetting usb device|Read reg16 failed|devcoredump)"),
     "bluetooth_hung", "critical", "Your Bluetooth chip has stopped responding",
     "It keeps resetting and failing, so Bluetooth devices — your headset and its microphone — can't connect.",
     fix("Reset the Bluetooth chip and turn off its USB power saving",
         f"{ROOT}/scripts/fix_bluetooth.sh", needs_root=True,
         verify="journalctl -k --since '1 min ago' -q --no-pager | grep -c 'Resetting usb device'",
         done_when="the count is 0")),
    (re.compile(r"(I/O error|EXT4-fs error|Buffer I/O error|nvme\d*.*(timeout|I/O \d+ QID)|ata\d+.*(failed command|exception))"),
     "disk_errors", "critical", "Your disk is reporting read/write errors",
     "This can mean the drive is failing. Back up anything important now, then run a deep scan to read the disk's health.",
     None),
    (re.compile(r"(firmware|fw).*(fail|error|timeout)|Direct firmware load .* failed", re.I),
     "firmware_errors", "warning", "A device's firmware failed to load",
     "The device may not work properly. A firmware update (or linux-firmware package update) often fixes it.",
     fix("Update firmware packages", "apt-get update && apt-get install --only-upgrade linux-firmware",
         needs_root=True, risk="moderate")),
]


def _signature(msg: str) -> str:
    """The message with numbers, addresses and ids masked, so repeats group together."""
    msg = re.sub(r"0x[0-9a-fA-F]+", "0xN", msg)
    msg = re.sub(r"\b[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}\b", "MAC", msg)
    msg = re.sub(r"\d+", "N", msg)
    return msg[:120]


def group_journal(lines: list[str]) -> list[dict]:
    """journalctl -o json lines → [{source, signature, count, example, first, last}], biggest first."""
    groups: dict[tuple, dict] = {}
    for line in lines:
        try:
            j = json.loads(line)
        except ValueError:
            continue
        msg = j.get("MESSAGE")
        if isinstance(msg, list):  # binary message bytes
            msg = bytes(msg).decode(errors="replace")
        msg = str(msg or "")
        src = j.get("SYSLOG_IDENTIFIER") or j.get("_COMM") or "?"
        ts = int(j.get("__REALTIME_TIMESTAMP", 0)) / 1e6
        key = (src, _signature(msg))
        g = groups.setdefault(key, {"source": src, "signature": key[1], "count": 0,
                                    "example": msg[:300], "first": ts, "last": ts})
        g["count"] += 1
        g["last"] = max(g["last"], ts)
    return sorted(groups.values(), key=lambda g: -g["count"])


STALE_AFTER = 30 * 60  # errors that stopped this long ago are history, not a current problem
# A reset loop repeats every few seconds — two quiet minutes mean it has stopped
_STALE_BY_ID = {"bluetooth_hung": 120}


def _ago(ts: float) -> str:
    from datetime import datetime
    return datetime.fromtimestamp(ts).strftime("%-I:%M %p")


def journal_findings(groups: list[dict], now: float | None = None) -> list[dict]:
    now = now or time.time()
    out, seen = [], set()
    for g in groups:
        text = f"{g['source']}: {g['example']}"
        for pattern, fid, sev, title, detail, fx in _KNOWN:
            if fid not in seen and pattern.search(text) and g["count"] >= (20 if sev == "critical" else 3):
                seen.add(fid)
                if now - g["last"] > _STALE_BY_ID.get(fid, STALE_AFTER):
                    # It stopped: report it as past trouble. If it's still broken, the live
                    # check (e.g. the Bluetooth adapter) reports it again under the same id.
                    out.append(finding(fid, "errors", "info", f"Earlier today: {title[0].lower()}{title[1:]}",
                                       f"It happened {g['count']} times, last at {_ago(g['last'])}, and has stopped since.",
                                       evidence=g["example"]))
                else:
                    out.append(finding(fid, "errors", sev, title, detail + f" ({g['count']} times since boot.)",
                                       evidence=g["example"], fix=fx))
    # Anything else that floods the log
    known = [p for p, *_ in _KNOWN]
    for g in groups:
        if g["count"] < 50 or now - g["last"] > STALE_AFTER or any(p.search(f"{g['source']}: {g['example']}") for p in known):
            continue
        out.append(finding(f"log_storm:{g['source']}:{g['signature'][:40]}", "errors", "warning",
                           f"{g['source']} logged the same error {g['count']} times",
                           "Something keeps failing. The report shows the message.",
                           evidence=g["example"]))
        if len(out) >= 6:
            break
    return out


@check("errors", cost="watch")
def journal_errors() -> list[dict]:
    code, out = sh(["journalctl", "-p", "err", "-b", "-o", "json", "--no-pager", "-q", "-n", "30000"], timeout=20)
    return journal_findings(group_journal(out.splitlines()))


def parse_failed_units(text: str) -> list[str]:
    units = []
    for line in text.splitlines():
        parts = line.replace("●", " ").split()
        if parts and parts[0].endswith((".service", ".socket", ".mount", ".timer", ".path", ".target")):
            units.append(parts[0])
    return units


def crash_program(path: str) -> str:
    """The program an apport report is about: its ExecutablePath line, else the file name
    ("_usr_bin_gnome-control-center.1000.crash" → gnome-control-center; it used to say "usr")."""
    try:
        with open(path, errors="replace") as f:
            for _, line in zip(range(40), f):
                if line.startswith("ExecutablePath:"):
                    return os.path.basename(line.split(":", 1)[1].strip())
    except OSError:
        pass
    stem = re.sub(r"\.\d+\.crash$", "", os.path.basename(path))
    return stem.rsplit("_", 1)[-1] or stem   # "/" became "_": the last part is the program (best guess)


def _failed_unit_fix(unit: str, user: bool, status: str) -> tuple[str, dict | None]:
    """What a failed unit means and the fix that addresses its cause. A unit a timer/path starts runs again by
    itself, so "restart it" fixes nothing — it fails the same way."""
    if unit == "apport-autoreport.service" and ".uploaded" in status:
        whoopsie = sh(["systemctl", "is-active", "whoopsie"])[1].strip()
        if whoopsie != "active":
            return ("It sends crash reports to Ubuntu, but the uploader (whoopsie) isn't running, so it waits for the "
                    "old reports in /var/crash forever and fails. Harmless: clear the old reports (they're moved to "
                    "the change folder, so it can be undone) and the failure stops.",
                    fix("Clear the stale crash reports", "rm -f -- " + " ".join(
                        shlex.quote(p) for p in sorted(glob.glob("/var/crash/*.crash") + glob.glob("/var/crash/*.upload"))),
                        risk="safe", verify="ls /var/crash", done_when="no .crash files are listed")
                    if glob.glob("/var/crash/*.crash") else None)
    if re.search(r"TriggeredBy:", status):
        return ("A timer or file watch starts it, so restarting it by hand changes nothing; its last log lines "
                "(in the report) say why it fails. Say \"what's wrong with " + unit.rsplit(".", 1)[0]
                + "\" and I'll investigate.", None)
    restart = f"systemctl {'--user ' if user else ''}restart {unit}"
    return ("A {} service didn't start. Its last log lines are in the report.".format("user" if user else "system"),
            fix(f"Restart {unit}", restart, needs_root=not user, risk="moderate",
                verify=f"systemctl {'--user ' if user else ''}is-failed {unit}",
                done_when="it prints 'active', not 'failed'"))


@check("errors", cost="watch")
def failed_units() -> list[dict]:
    out = []
    for scope, args in (("system", []), ("user", ["--user"])):
        try:
            _, text = sh(["systemctl", *args, "--failed", "--no-legend", "--plain", "--no-pager"])
        except Skip:
            continue
        for unit in parse_failed_units(text):
            _, status = sh(["systemctl", *args, "status", unit, "-n", "5", "--no-pager"])
            detail, the_fix = _failed_unit_fix(unit, bool(args), status)
            out.append(finding(f"failed_unit:{unit}", "errors", "warning", f"The {unit.rsplit('.', 1)[0]} service failed",
                               detail, evidence=status[-1200:], fix=the_fix))
    return out


@check("errors")
def recent_crashes() -> list[dict]:
    week = time.time() - 7 * 86400
    crashes = [p for p in glob.glob("/var/crash/*.crash") if os.path.getmtime(p) > week]
    if not crashes:
        return []
    names = sorted({crash_program(p) for p in crashes})
    return [finding("crashes", "errors", "info", f"{len(crashes)} program crash{'es' if len(crashes) != 1 else ''} this week",
                    "Programs that crashed: " + ", ".join(names[:8]) + ".", evidence="\n".join(crashes[:10]))]


@check("errors")
def interrupted_packages() -> list[dict]:
    _, out = sh(["dpkg", "--audit"])
    if not out.strip():
        return []
    return [finding("dpkg_interrupted", "errors", "critical", "Some software installs were interrupted",
                    "Half-installed packages can break updates and programs.", evidence=out,
                    fix=fix("Finish the interrupted installs", "dpkg --configure -a", needs_root=True,
                            verify="dpkg --audit", done_when="it prints nothing"))]
