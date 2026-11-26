"""
DEMASCAS looking at itself: its log files, the daemon's state file, and the
actions the daemon can take on itself (reset its voice, reopen the mic, reload
the model). Used by the troubleshooter's `self:*` evidence packs.

  ~/.demascas/logs/daemon.log, tools.log   written by scripts/run.sh, one
                                           "YYYY-MM-DD HH:MM:SS " prefix per line
  ~/.demascas/daemon_state.json            the daemon rewrites it every 5 s
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import deque
from datetime import datetime

from core.utils import data_dir

# What the daemon can do to itself when asked (main.rs executes these)
ACTIONS = {
    "reset_tts": "rebuild the voice (TTS) engine and its audio output",
    "reopen_mic": "reopen the microphone input",
    "reload_llm": "load the language model again",
}

STATE_STALE = 20  # seconds: an older state file means the daemon isn't running

# A log line worth reading: errors, warnings, failures, and the events around them
_IMPORTANT = re.compile(
    r"\[!\]|❌|✗|\berror\b|\bfailed\b|\bfailure\b|panick|\bwarn(ing)?\b|timed? ?out|traceback|exception|"
    r"BARGE-IN|refused|not found|unreachable|can'?t|couldn'?t|stuck|reset|exit \d+", re.I)
_STAMP = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (.*)$")


def log_path(name: str) -> str:
    return data_dir("logs", f"{name}.log")


def read_log(name: str, minutes: float = 30, now: float | None = None, max_bytes: int = 4 << 20) -> list[tuple[float, str]]:
    """[(timestamp, line)] from the last `minutes` of a DEMASCAS log (newest last)."""
    path = log_path(name)
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            fh.seek(max(0, size - max_bytes))
            raw = fh.read().decode(errors="replace").splitlines()
    except OSError:
        return []
    return parse_log(raw, minutes, now)


def parse_log(lines: list[str], minutes: float = 30, now: float | None = None) -> list[tuple[float, str]]:
    now = now or time.time()
    out, last_ts = [], 0.0
    for line in lines:
        m = _STAMP.match(line)
        if m:
            try:
                last_ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").timestamp()
            except ValueError:
                pass
            line = m.group(2)
        if last_ts and now - last_ts <= minutes * 60:
            out.append((last_ts, line))
    return out


def _sig(line: str) -> str:
    line = re.sub(r"\d+(\.\d+)?", "N", line)
    return re.sub(r"'[^']{20,}'", "'…'", line)[:140]


def summarize_log(entries: list[tuple[float, str]], tail: int = 30) -> str:
    """Important lines grouped by signature (count, first/last time), then the raw tail."""
    groups: dict[str, dict] = {}
    for ts, line in entries:
        if not _IMPORTANT.search(line):
            continue
        g = groups.setdefault(_sig(line), {"n": 0, "first": ts, "last": ts, "example": line.strip()[:240]})
        g["n"] += 1
        g["last"] = ts
    parts = []
    if groups:
        parts.append("Errors and events (count, first–last):")
        for g in sorted(groups.values(), key=lambda g: g["last"], reverse=True)[:25]:
            parts.append(f"  {g['n']}× [{_hm(g['first'])}–{_hm(g['last'])}] {g['example']}")
    if entries:
        parts.append(f"Last {min(tail, len(entries))} lines:")
        parts += [f"  [{_hm(ts)}] {line.rstrip()[:240]}" for ts, line in entries[-tail:]]
    return "\n".join(parts)


def _hm(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S") if ts else "?"


def daemon_state(now: float | None = None) -> dict:
    """The daemon's last state, with `age` in seconds and `running` (fresh enough)."""
    now = now or time.time()
    try:
        with open(data_dir("daemon_state.json")) as fh:
            st = json.load(fh)
    except (OSError, ValueError):
        return {"running": False, "age": None}
    st["age"] = round(now - float(st.get("at", 0)), 1)
    st["running"] = st["age"] <= STATE_STALE
    return st


def state_value(state: dict, path: str):
    """'tts.stuck' → state['tts']['stuck'] (None if missing)."""
    cur = state
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


# ── Actions for the daemon (picked up with GET /announcements) ───────

_lock = threading.Lock()
_actions: deque = deque(maxlen=20)


def queue_action(name: str, args: dict | None = None) -> None:
    if name not in ACTIONS:
        raise ValueError(f"unknown daemon action {name}")
    print(f"[🩺 SELF] Asking the daemon to {ACTIONS[name]}")
    with _lock:
        _actions.append({"action": name, "args": args or {}})


def drain_actions() -> list:
    with _lock:
        items = list(_actions)
        _actions.clear()
    return items

