"""
DEMASCAS — actuators/media.py
Pause, resume and skip whatever is playing — YouTube in Brave, Spotify, VLC… —
through MPRIS on the session bus (gdbus; no playerctl needed).
"""

from __future__ import annotations

import re
import subprocess

_IFACE = "org.mpris.MediaPlayer2.Player"
_PATH = "/org/mpris/MediaPlayer2"
_METHODS = {"pause": "Pause", "play": "Play", "toggle": "PlayPause", "next": "Next",
            "previous": "Previous", "stop": "Stop"}


def _gdbus(*args: str, timeout: float = 3) -> str:
    try:
        return subprocess.run(["gdbus", "call", "--session", *args], capture_output=True, text=True,
                              timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def players() -> list[str]:
    out = _gdbus("--dest", "org.freedesktop.DBus", "--object-path", "/org/freedesktop/DBus",
                 "--method", "org.freedesktop.DBus.ListNames")
    return re.findall(r"'(org\.mpris\.MediaPlayer2\.[^']+)'", out)


def status(player: str) -> str:
    out = _gdbus("--dest", player, "--object-path", _PATH, "--method", "org.freedesktop.DBus.Properties.Get",
                 _IFACE, "PlaybackStatus")
    m = re.search(r"'(Playing|Paused|Stopped)'", out)
    return m.group(1) if m else ""


def title(player: str) -> str:
    out = _gdbus("--dest", player, "--object-path", _PATH, "--method", "org.freedesktop.DBus.Properties.Get",
                 _IFACE, "Metadata")
    m = re.search(r"'xesam:title': <'([^']*)'>", out)
    return m.group(1) if m else ""


def pick(found: list[tuple[str, str]], action: str) -> str | None:
    """The player to act on: for pause/next/previous the one playing; for play the paused one."""
    want = {"play": ("Paused", "Stopped"), "pause": ("Playing",), "toggle": ("Playing", "Paused")}.get(action, ("Playing",))
    for player, state in found:
        if state in want:
            return player
    return found[0][0] if found and action not in ("pause", "play") else None


def media_control(action: str = "toggle") -> dict:
    """Control what's playing: pause, play (resume), toggle, next, previous, stop."""
    action = action.lower().strip()
    if action not in _METHODS:
        return {"success": False, "message": f"[-] I can pause, play, skip or go back — not '{action}'."}
    found = [(p, status(p)) for p in players()]
    if not found:
        return {"success": False, "message": "[-] Nothing is playing that I can control."}
    player = pick(found, action)
    if not player:
        return {"success": True, "message": "Nothing is playing right now." if action == "pause" else "Nothing is paused."}
    _gdbus("--dest", player, "--object-path", _PATH, "--method", f"{_IFACE}.{_METHODS[action]}")
    name = title(player)
    said = {"pause": "Paused", "play": "Playing", "toggle": "Done", "next": "Skipped to the next one",
            "previous": "Went back", "stop": "Stopped"}[action]
    return {"success": True, "message": f"{said}{f': {name}' if name and action in ('play', 'next', 'previous') else ''}."}
