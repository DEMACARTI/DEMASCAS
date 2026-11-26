"""
DEMASCAS — core/announcements.py
Things background jobs want the daemon to say.

Long-running tools (e.g. assignment mode) run on their own thread and can't
answer within the daemon's tool timeout, so they push spoken updates here.
The daemon polls GET /announcements and speaks each item; an item with a
pending_tool puts the daemon into its CONFIRMING (yes/no) state.
"""

import threading
from collections import deque

_lock = threading.Lock()
_queue: deque = deque(maxlen=50)


def push(speech: str, pending_tool: str = None, pending_args: dict = None,
         decline_tool: str = None, decline_args: dict = None) -> None:
    """Queue a sentence for the daemon to speak (optionally asking yes/no).
    `decline_tool` runs when the user says no (silence doesn't count) — a declined
    suggestion is how the routine learner hears "not now"."""
    item = {"speech": speech}
    if pending_tool:
        item["pending_tool"] = pending_tool
        item["pending_args"] = pending_args or {}
    if decline_tool:
        item["decline_tool"] = decline_tool
        item["decline_args"] = decline_args or {}
    print(f"[📣 ANNOUNCE] {speech}" + (f"  (asks to run {pending_tool})" if pending_tool else ""))
    with _lock:
        _queue.append(item)


def drain() -> list:
    """Return and clear everything queued so far."""
    with _lock:
        items = list(_queue)
        _queue.clear()
    return items
