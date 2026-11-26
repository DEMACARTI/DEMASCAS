"""
The things you depend on, measured before and after every change. A regression is a
vital that was fine before and isn't now — something already broken (no mic) never
blocks a change and never counts against it.

measure(scope, sh) → {name: {"ok": True | False | None, "detail": str}}   (None = can't tell)
"""

from __future__ import annotations

import os
import re
import time
from concurrent.futures import ThreadPoolExecutor

from core.safety.recipes import default_sh

# Vitals whose loss you may not be able to report (no voice, no screen, no network):
# if one breaks after a change and nobody answers, the change is undone anyway
CRITICAL = {"network", "display", "audio_out", "audio_in", "session", "input"}

LABEL = {"network": "your internet connection", "dns": "name lookups (DNS)", "audio_out": "your speakers",
         "audio_in": "your microphone", "bluetooth": "Bluetooth", "display": "your display",
         "session": "your desktop session", "input": "your keyboard and mouse", "disk": "free disk space",
         "units": "your system services", "ollama": "my language model", "demascas": "my voice and hearing",
         "packages": "the package system"}


def _network(sh):
    code, out = sh("nmcli -t -f CONNECTIVITY general")
    state = out.strip().splitlines()[0] if out.strip() else ""
    return (None if code else state == "full"), state or f"exit {code}"


def _dns(sh):
    code, out = sh("timeout 3 getent hosts one.one.one.one")
    return code == 0, "resolves" if code == 0 else "no answer"


def _audio(sh, kind):
    code, out = sh(f"wpctl inspect @DEFAULT_AUDIO_{kind}@")
    want = "Audio/Sink" if kind == "SINK" else "Audio/Source"
    if code:
        return None, "PipeWire didn't answer"
    m = re.search(r'media\.class = "([^"]+)"', out)
    cls = m.group(1) if m else "none"
    return cls.startswith(want), cls


def _bluetooth(sh):
    code, out = sh("bluetoothctl show")
    if "No default controller" in out or code:
        return False, "no adapter"
    return "Powered: yes" in out, "powered" if "Powered: yes" in out else "off"


def _display(sh):
    code, _ = sh("pgrep -x gnome-shell")
    if code:
        return False, "gnome-shell isn't running"
    code, out = sh("gdbus call --session --dest org.gnome.Mutter.DisplayConfig --object-path /org/gnome/Mutter/DisplayConfig "
                   "--method org.gnome.Mutter.DisplayConfig.GetCurrentState")
    if code:
        return True, "shell running"
    monitors = len(re.findall(r"\(\('([A-Za-z]+-[\w-]+)', '", out))
    return monitors >= 1, f"{monitors} monitor(s)"


def _session(sh):
    sid = os.environ.get("XDG_SESSION_ID", "")
    if not sid:  # started outside the desktop session: the user's graphical session
        _, sid = sh(f"loginctl show-user {os.environ.get('USER', '')} -p Display --value")
        sid = sid.strip()
    if not sid:
        return None, "unknown session"
    code, out = sh(f"loginctl show-session {sid} -p State --value")
    return (None if code else out.strip() in ("active", "online")), out.strip()


def _input(sh):
    code, out = sh("cat /proc/bus/input/devices")
    if code:
        return None, "unreadable"
    kbd = len(re.findall(r"Handlers=.*\bkbd\b", out))
    mouse = len(re.findall(r"Handlers=.*\bmouse\d", out))
    return kbd >= 1 and mouse >= 1, f"{kbd} keyboard(s), {mouse} pointer(s)"


def _disk(sh):
    try:
        st = os.statvfs("/")
        free = st.f_bavail * st.f_frsize
    except OSError:
        return None, "unknown"
    return free > (1 << 30), f"{free / (1 << 30):.1f} GB free"


def _units(sh):
    _, a = sh("systemctl list-units --failed --no-legend --plain --no-pager")
    _, b = sh("systemctl --user list-units --failed --no-legend --plain --no-pager")
    failed = sorted({l.split()[0] for l in (a + "\n" + b).splitlines() if l.strip()})
    return True, ",".join(failed)  # judged by comparison: new failures are the regression


def _ollama(sh):
    code, out = sh("curl -s -m 3 http://127.0.0.1:11434/api/tags")
    return code == 0 and '"models"' in out, "up" if code == 0 else "down"


def _demascas(sh):
    from core.doctor import selfcheck
    st = selfcheck.daemon_state()
    if not st.get("running"):
        return None, "daemon not running"
    ok = bool(st.get("tts", {}).get("ok", True))
    return ok, "voice ok" if ok else "voice stuck"


def _packages(sh):
    code, out = sh("dpkg --audit")
    return code == 0 and not out.strip(), "healthy" if not out.strip() else out.strip()[:120]


CHECKS = {"network": _network, "dns": _dns, "audio_out": lambda sh: _audio(sh, "SINK"),
          "audio_in": lambda sh: _audio(sh, "SOURCE"), "bluetooth": _bluetooth, "display": _display,
          "session": _session, "input": _input, "disk": _disk, "units": _units, "ollama": _ollama,
          "demascas": _demascas, "packages": _packages}


def measure(scope, sh=default_sh) -> dict:
    names = [n for n in CHECKS if n in set(scope)]
    if "dns" in names and "network" not in names:
        names.append("network")

    def one(n):
        try:
            ok, detail = CHECKS[n](sh)
        except Exception as e:
            ok, detail = None, f"check failed: {type(e).__name__}"
        return n, {"ok": ok, "detail": detail}
    with ThreadPoolExecutor(max_workers=8) as pool:
        out = dict(pool.map(one, names))
    out["at"] = {"ok": None, "detail": str(round(time.time(), 1))}
    return out


def regressions(before: dict, after: dict) -> list[str]:
    """Vitals that were fine before and aren't now (and services that newly failed)."""
    bad = []
    for name, b in before.items():
        a = after.get(name)
        if not a or name == "at":
            continue
        if name == "units":
            new = set(filter(None, a["detail"].split(","))) - set(filter(None, b["detail"].split(",")))
            if new:
                bad.append(name)
        elif name == "display" and b["ok"] and a["ok"]:
            nb = re.match(r"(\d+)", b["detail"] or "")
            na = re.match(r"(\d+)", a["detail"] or "")
            if nb and na and int(na.group(1)) < int(nb.group(1)):
                bad.append(name)  # a monitor went dark
        elif b["ok"] is True and a["ok"] is False:
            bad.append(name)
    return bad


def describe(names: list[str], after: dict | None = None) -> str:
    parts = []
    for n in names:
        part = LABEL.get(n, n)
        if n == "units" and after:
            part += f" ({after['units']['detail']})"
        parts.append(part)
    return ", ".join(parts[:-1]) + (" and " if len(parts) > 1 else "") + parts[-1] if parts else ""
