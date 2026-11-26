"""
DEMASCAS — core/doctor
"Check my system": finds errors, broken drivers and files, wasted space,
missing updates and security problems, and offers fixes.

A check is a small function that runs read-only commands and returns findings:

    @check("storage")
    def disk_space() -> list[dict]:
        ...
        return [finding("disk_full:/", "storage", "critical", "Your disk is 96% full", fix=...)]

  finding  {id, area, severity: critical|warning|info, title, detail, evidence, fix}
  fix      {title, command, needs_root, risk: safe|moderate, verify, done_when}
           `verify` is a read-only command that shows the fix worked; it becomes the
           plan's check step. Fixes never run here — the user approves a plan first.

Quick checks run as the user; deep checks (virus scan, disk health, package
integrity, firewall) run in one sudo terminal (scripts/doctor_root.sh).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime
from typing import Callable

from core.utils import data_dir, system_env

SEVERITY = {"critical": 0, "warning": 1, "info": 2}
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_CHECKS: list[dict] = []


class Skip(Exception):
    """A check that can't run here (tool not installed, no permission)."""


def check(area: str, cost: str = "quick"):
    """Register a check. cost: 'quick' (seconds, as the user) or 'watch' (also cheap enough
    for the 10-minute background watch)."""
    def wrap(fn: Callable[[], list[dict]]):
        _CHECKS.append({"name": fn.__name__, "area": area, "cost": cost, "fn": fn})
        return fn
    return wrap


def finding(id: str, area: str, severity: str, title: str, detail: str = "",
            evidence: str = "", fix: dict | None = None) -> dict:
    return {"id": id, "area": area, "severity": severity, "title": title,
            "detail": detail, "evidence": evidence[:1500], "fix": fix}


def fix(title: str, command: str, needs_root: bool = False, risk: str = "safe",
        verify: str = "", done_when: str = "") -> dict:
    return {"title": title, "command": command, "needs_root": needs_root, "risk": risk,
            "verify": verify, "done_when": done_when}


def sh(argv: list[str], timeout: float = 10) -> tuple[int, str]:
    """Run a read-only command; (exit code, stdout+stderr). Raises Skip if the tool is missing."""
    if not shutil.which(argv[0]):
        raise Skip(f"{argv[0]} isn't installed")
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, errors="replace", env=system_env())
    except subprocess.TimeoutExpired:
        raise Skip(f"{argv[0]} took longer than {timeout:.0f} s")
    return p.returncode, (p.stdout + p.stderr)


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _load_checks() -> None:
    # Always import every module: importing one of them elsewhere (job.py needs security's
    # parsers) registers only its own checks, so "registry not empty" isn't "all loaded".
    from core.doctor import errors, hardware, files, storage, updates, security, deep  # noqa: F401


def run_checks(cost: str = "quick", timeout: float = 25,
               only: set[str] | None = None) -> tuple[list[dict], list[str]]:
    """Run checks in parallel. Returns (findings worst first, skipped notes)."""
    _load_checks()
    todo = [c for c in _CHECKS if (cost == "quick" or c["cost"] == cost) and (not only or c["name"] in only)]
    findings, skipped = [], []
    pool = ThreadPoolExecutor(max_workers=8)
    futures = {pool.submit(c["fn"]): c for c in todo}
    done, late = wait(futures, timeout=timeout)
    for fut in done:
        c = futures[fut]
        try:
            findings += fut.result() or []
        except Skip as e:
            skipped.append(f"{c['name']}: {e}")
        except Exception as e:  # a broken check must not break the scan
            skipped.append(f"{c['name']}: {type(e).__name__}: {e}")
    skipped += [f"{futures[f]['name']}: still running after {timeout:.0f} s" for f in late]
    pool.shutdown(wait=False, cancel_futures=True)
    findings.sort(key=lambda f: (SEVERITY[f["severity"]], f["area"], f["id"]))
    # Two checks can see the same problem (the journal and the adapter both notice a hung
    # Bluetooth chip): keep the first (most severe) finding per id
    unique: dict[str, dict] = {}
    for f in findings:
        unique.setdefault(f["id"], f)
    return list(unique.values()), skipped


# ── Report and summary ──────────────────────────────────────────────

def write_report(findings: list[dict], skipped: list[str], depth: str) -> str:
    os.makedirs(data_dir("doctor"), exist_ok=True)
    path = data_dir("doctor", datetime.now().strftime("%Y-%m-%d_%H%M") + ".md")
    lines = [f"# System check — {datetime.now():%A %d %B %Y, %H:%M} ({depth})", ""]
    counts = {s: sum(f["severity"] == s for f in findings) for s in SEVERITY}
    lines += [f"**{counts['critical']} critical, {counts['warning']} warnings, {counts['info']} notes.**", ""]
    for sev, label in (("critical", "Critical"), ("warning", "Warnings"), ("info", "Notes")):
        group = [f for f in findings if f["severity"] == sev]
        if not group:
            continue
        lines += [f"## {label}", ""]
        for f in group:
            lines.append(f"### {f['title']}  `{f['area']}`")
            if f["detail"]:
                lines += ["", f["detail"]]
            if f["evidence"]:
                lines += ["", "```", f["evidence"].strip(), "```"]
            if f["fix"]:
                fx = f["fix"]
                lines += ["", f"**Fix ({fx['risk']}{', needs your password' if fx['needs_root'] else ''}):** "
                              f"{fx['title']}", "", f"    {fx['command']}"]
            lines.append("")
    if skipped:
        lines += ["## Not checked", ""] + [f"- {s}" for s in skipped] + [""]
    with open(path, "w") as fh:
        fh.write("\n".join(lines))
    latest = data_dir("doctor", "latest.md")
    try:
        if os.path.lexists(latest):
            os.remove(latest)
        os.symlink(os.path.basename(path), latest)
    except OSError:
        pass
    return path


def _mid(title: str) -> str:
    """A title inside a sentence: 'Your disk…' → 'your disk…' (acronyms stay)."""
    return title[0].lower() + title[1:] if len(title) > 1 and not title[1].isupper() else title


def summarize(findings: list[dict]) -> str:
    """What to say out loud: the count, the worst few, and space that can be freed."""
    crit = [f for f in findings if f["severity"] == "critical"]
    warn = [f for f in findings if f["severity"] == "warning"]
    if not crit and not warn:
        notes = len(findings)
        return "Your system looks healthy." + (f" I have {notes} small note{'s' if notes != 1 else ''} in the report." if notes else "")
    n = len(crit) + len(warn)
    parts = [f"I found {n} problem{'s' if n != 1 else ''}."]
    worst = (crit + warn)[:3]
    if crit:
        parts.append(("The serious one: " if len(crit) == 1 else "The serious ones: ")
                     + "; ".join(_mid(f["title"]) for f in crit[:2]) + ".")
        worst = warn[:2] if len(crit) <= 2 else []
    if worst:
        lead = "Also: " if crit else ("The main ones: " if n > len(worst) else "")
        listed = "; ".join(_mid(f["title"]) for f in worst)
        parts.append((lead + listed if lead else listed[0].upper() + listed[1:]) + ".")
    free = sum(f.get("bytes", 0) for f in fixable(findings))
    more = sum(f.get("bytes", 0) for f in fixable(findings, "all")) - free
    if free > 1 << 30:
        parts.append(f"I can free about {human(free)}" + (f", and {human(more)} more if you want." if more > 1 << 30 else "."))
    return " ".join(parts)


def fixable(findings: list[dict], which: str = "safe") -> list[dict]:
    """Findings whose fix is offered: 'safe' fixes (and every critical one), or 'all'."""
    return [f for f in findings if f.get("fix") and
            (which == "all" or f["fix"]["risk"] == "safe" or f["severity"] == "critical")]
