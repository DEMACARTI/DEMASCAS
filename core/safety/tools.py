"""Voice tools for the change journal: "undo that", "what did you change today", "undo the plan"."""

from __future__ import annotations

import re
import time
from datetime import datetime

from core.safety import guard, journal

NOTHING_RECENT = "[-] NOTHING_RECENT"


def _pick(which: str) -> dict | None:
    entries = [e for e in journal.all_entries() if journal.undoable(e)]
    if not entries:
        return None
    if which and which != "last":
        return next((e for e in entries if e["id"] == which), None)
    return entries[0]


def undo_change(which: str = "last", recent_only: bool = False) -> str:
    """Undo the last change DEMASCAS made (or the one with this id)."""
    e = _pick(which)
    if recent_only and (not e or time.time() - e["at"] > guard.RECENT):
        return NOTHING_RECENT  # "undo that" with nothing of ours recent → it's the app's Ctrl+Z
    if not e:
        return "[-] I haven't changed anything I could undo."
    return guard.undo(e, reason="you asked", speak=False)


def keep_change(which: str = "last") -> str:
    e = _pick(which)
    if not e:
        return "Okay."
    e["user_kept"] = True
    e["status"] = "kept"
    journal.event(e, "you said to keep it")
    guard.disarm_timer(e)
    return f"Okay, I'll keep {e['title']}."


def _since(when: str) -> float:
    w = (when or "today").lower().strip()
    now = datetime.now()
    if w in ("today", "", "this morning"):
        return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    if w in ("yesterday",):
        return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() - 86400
    m = re.search(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", w)
    if m:
        h, mi = int(m.group(1)), int(m.group(2) or 0)
        if m.group(3) == "pm" and h < 12:
            h += 12
        elif not m.group(3) and h < 7 and now.hour >= 12:
            h += 12  # "since 3" in the afternoon means 15:00
        return now.replace(hour=h % 24, minute=mi, second=0, microsecond=0).timestamp()
    m = re.search(r"(\d+)\s*(minute|hour)", w)
    if m:
        return time.time() - int(m.group(1)) * (60 if m.group(2) == "minute" else 3600)
    return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def list_changes(since: str = "today") -> str:
    """What DEMASCAS changed (today by default), newest first."""
    entries = [e for e in journal.all_entries(_since(since)) if e["status"] not in ("cancelled", "refused")]
    if not entries:
        return f"I haven't changed anything {since or 'today'}."
    words = {"kept": "", "watching": " (still checking)", "undone": " (undone)", "reverted": " (undone automatically)",
             "failed": " (failed)", "undo_failed": " (undo failed!)", "applying": " (in progress)"}
    items = [f"{datetime.fromtimestamp(e['at']):%H:%M} {e['title']}{words.get(e['status'], '')}" for e in entries[:8]]
    more = f" — and {len(entries) - 8} more" if len(entries) > 8 else ""
    return f"{len(entries)} change{'s' if len(entries) != 1 else ''}: " + "; ".join(items) + more + "."


def undo_since(when: str = "today") -> str:
    """Undo every change since a time (newest first)."""
    entries = [e for e in journal.all_entries(_since(when)) if journal.undoable(e)]
    if not entries:
        return f"There's nothing to undo since {when}."
    results = [guard.undo(e, reason="you asked", speak=False) for e in entries]
    bad = [r for r in results if "failed" in r or "still isn't" in r]
    return f"I undid {len(entries) - len(bad)} of {len(entries)} changes." + (" " + " ".join(bad) if bad else "")


def undo_plan(plan_id: str = "") -> str:
    """Undo everything the last plan (or plan `plan_id`) changed, newest first."""
    entries = [e for e in journal.all_entries() if e.get("plan_id")]
    if not entries:
        return "[-] No plan has changed anything."
    pid = plan_id or entries[0]["plan_id"]
    mine = [e for e in entries if e["plan_id"] == pid and journal.undoable(e)]
    if not mine:
        return "Nothing from that plan is left to undo."
    results = [guard.undo(e, reason="you asked", speak=False) for e in mine]
    return f"I undid the plan's {len(mine)} change{'s' if len(mine) != 1 else ''}. " + " ".join(results[:2])


def plan_changes(plan_id: str) -> int:
    return sum(1 for e in journal.all_entries() if e.get("plan_id") == str(plan_id) and journal.undoable(e))
