"""Updates: packages, snaps, and whether security updates install themselves."""

from __future__ import annotations

from core.doctor import Skip, check, finding, fix, sh


def parse_upgradable(text: str) -> tuple[int, int]:
    """`apt list --upgradable` → (total, security)."""
    lines = [l for l in text.splitlines() if "[upgradable from" in l]
    return len(lines), sum("-security" in l for l in lines)


@check("updates")
def package_updates() -> list[dict]:
    _, out = sh(["apt", "list", "--upgradable"], timeout=20)
    total, security = parse_upgradable(out)
    if not total:
        return []
    sev = "warning" if security else "info"
    title = (f"{total} updates are waiting, {security} of them security fixes" if security
             else f"{total} software updates are waiting")
    return [finding("apt_updates", "updates", sev, title,
                    "Security updates close holes attackers know about. The list is from the last "
                    "time updates were checked.",
                    fix=fix("Install the updates", "apt-get update && apt-get upgrade", needs_root=True,
                            risk="moderate", verify="apt list --upgradable",
                            done_when="no upgradable packages are listed"))]


@check("updates")
def snap_updates() -> list[dict]:
    try:
        _, out = sh(["snap", "refresh", "--list"], timeout=20)
    except Skip:
        return []
    apps = [l.split()[0] for l in out.splitlines()[1:] if l.strip() and not l.startswith("All snaps")]
    if not apps:
        return []
    return [finding("snap_updates", "updates", "info", f"{len(apps)} snap app updates: {', '.join(apps[:4])}",
                    fix=fix("Update snap apps", "snap refresh", needs_root=True, risk="moderate",
                            verify="snap refresh --list", done_when="it says all snaps are up to date"))]


@check("updates")
def automatic_security_updates() -> list[dict]:
    try:
        _, state = sh(["systemctl", "is-enabled", "unattended-upgrades"])
    except Skip:
        return []
    if state.strip() in ("enabled", "static"):
        return []
    return [finding("no_auto_updates", "updates", "info", "Security updates don't install automatically",
                    fix=fix("Turn on automatic security updates",
                            "apt-get install -y unattended-upgrades && systemctl enable --now unattended-upgrades",
                            needs_root=True, risk="moderate", verify="systemctl is-enabled unattended-upgrades",
                            done_when="it prints 'enabled'"))]


# ── voice tools: "check for updates", "install the updates" (core/understand.py routes them) ──

def updates_check() -> str:
    """What updates are waiting (system packages, security fixes, snaps) — and an offer to install them."""
    import json as _json
    try:
        _, out = sh(["apt", "list", "--upgradable"], timeout=30)
    except Skip as e:
        return f"[-] I couldn't check for updates: {e}"
    total, security = parse_upgradable(out)
    try:
        _, sn = sh(["snap", "refresh", "--list"], timeout=30)
        snaps = [l.split()[0] for l in sn.splitlines()[1:] if l.strip() and not l.startswith("All snaps")]
    except Skip:
        snaps = []
    if not total and not snaps:
        return "Everything is up to date (as of the last package list refresh)."
    parts = []
    if total:
        parts.append(f"{total} system update{'s' if total != 1 else ''}" +
                     (f", {security} of them security fixes" if security else ""))
    if snaps:
        parts.append(f"{len(snaps)} snap app update{'s' if len(snaps) != 1 else ''} ({', '.join(snaps[:3])})")
    speech = "There are " + " and ".join(parts) + ". Want me to install them? It needs your password."
    return _json.dumps({"status": "pending_confirmation", "confirm_speech": speech,
                        "pending_tool": "updates_install", "pending_args": {}, "message": speech})


def updates_install(security_only=False) -> str:
    """The updates as plan steps (JSON, like doctor_fix): one terminal, one password; a snapshot first when Timeshift
    is set up (the root wrapper decides); then a check."""
    import json as _json
    sec = str(security_only).lower() in ("true", "1", "yes")
    cmd = ("sudo apt-get update && sudo unattended-upgrade -v" if sec else
           "sudo apt-get update && sudo apt-get -y upgrade ; sudo snap refresh")
    steps = [
        {"title": "Install the " + ("security updates" if sec else "updates"), "how": "one terminal, one password",
         "kind": "command", "command": cmd, "done_when": "the terminal opened with the commands"},
        {"title": "type your password in the terminal and wait for it to finish", "kind": "manual",
         "how": "Say done when the terminal is finished."},
        {"title": "Check what's left to update", "kind": "command", "command": "apt list --upgradable",
         "done_when": "few or no upgradable packages are listed"},
    ]
    return _json.dumps({"task": "Install the " + ("security updates" if sec else "waiting updates"),
                        "steps": steps, "doctor": True})
