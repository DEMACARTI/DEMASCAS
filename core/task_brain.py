"""
DEMASCAS — core/task_brain.py
The planner's thinking, done by the 9B (the 35B once two approaches have failed) instead of the everyday 4B — which,
planning "show me my unread WhatsApp messages", reached for smart_search and the wrong tab.

The daemon's planner (`plan_brain.rs::LiveBrain`) sends its own prompt to POST /brain for drafts, repairs, revisions
and re-plans; this adds what a person would look at first, gathered by code in well under a second:

  - what's on the screen: the front window, the open windows, Brave's tabs;
  - the apps the user actually uses (the observer, last 30 days);
  - strategies that worked before for a goal like this (core/strategies.py), built-in ones for common shapes;
  - the capabilities that find things and read them (ensure_open, answer_from_screen, do_screen_task);

and holds the model slot between the calls of one plan (released 30 s after the last call, the 4B re-warmed).
When the slot is busy (a specialist, an investigation) it returns nothing and the daemon uses the 4B.
"""

from __future__ import annotations

import json
import os
import threading
import time

import collections
import re

IDLE_RELEASE = 30.0
# The last exchanges (the tool server's /learn hears each one): "open that chat" means the chat just talked about
RECENT: collections.deque = collections.deque(maxlen=4)


def note_exchange(command: str, reply: str) -> None:
    if command:
        RECENT.append((command[:300], (reply or "")[:400]))
_goal = [""]
_lock = threading.Lock()
_held = {"lease": None, "last": 0.0, "timer": None, "escalated": False}

CAPABILITIES = """CAPABILITIES THAT FIND AND READ THINGS (tool steps — prefer them over ui/web clicking):
- ensure_open {"name"}: finds where an app/site lives — an open window, a Brave tab, an installed app, or its website —
  opens it there and waits until it's ready (also says when it needs a login). Use it before reading or acting in it.
- answer_from_screen {"question", "name"}: reads ALL of it (scrolls long lists, counts unread badges in code) and
  answers the question from what's there.
- do_screen_task {"instructions"}: reads the screen and does the rest (code into an editor, a reply at the cursor…).
- locate {"name"}: only says where it is, without opening it."""


def _context(goal: str) -> str:
    parts = []
    if RECENT:
        parts.append("EARLIER TURNS (the goal may refer to them — 'that chat', 'it', 'the one you found'):\n" + "\n".join(
            f"- user: {u}\n  DEMASCAS: {r}" for u, r in list(RECENT)[-3:]))
    try:
        from actuators import system_control_linux as s
        from sensors.desktop_bridge import bridge
        front = s._front()
        wins = [f"{w.get('app')}: {', '.join(t[:50] for t in (w.get('windows') or [])[:3])}"
                for w in (bridge("windows", timeout=5) or []) if w.get("app") not in ("gnome-shell", "gjs")]
        parts.append(f"FRONT WINDOW: {front.get('app')} — {front.get('window')}\nOPEN WINDOWS:\n- " + "\n- ".join(wins[:12]))
    except Exception:
        pass
    try:
        from actuators.screen_task import Desktop
        tabs = Desktop().browser_tabs()
        if tabs:
            parts.append("BRAVE TABS:\n- " + "\n- ".join(f"{t['title'][:60]} ({t['url'][:60]})"
                                                       + (" [active]" if t.get("active") else "") for t in tabs[:15]))
    except Exception:
        pass
    try:
        import sqlite3
        from core.utils import data_dir
        db = sqlite3.connect(f"file:{os.path.join(data_dir(), 'activity.db')}?mode=ro", uri=True, timeout=2)
        rows = db.execute("SELECT app, SUM(ts_end - ts_start) s FROM events WHERE ts_start > ? AND kind = 'focus' "
                          "GROUP BY app ORDER BY s DESC LIMIT 8",
                          (time.time() - 30 * 86400,)).fetchall()
        db.close()
        if rows:
            parts.append("APPS THE USER USES MOST (30 days): " + ", ".join(f"{a} ({int(s // 3600)} h)" for a, s in rows if a))
    except Exception:
        pass
    try:
        from core import strategies
        found = strategies.recall(goal)
        if found:
            parts.append("STRATEGIES THAT WORKED BEFORE for goals like this — follow the best one when it fits (adapt "
                         "names) and put its id in \"strategy\" next to \"steps\":\n" + "\n".join(
                             f"[{s['id']}] {s['pattern']} — worked {s['wins']}/{s['uses']} times: "
                             + json.dumps(s["steps"], ensure_ascii=False) for s in found))
    except Exception as e:
        print(f"[🧭 BRAIN] no strategies: {e}")
    try:      # know-how for this kind of task (core/skills.py) — the same skills the tool loop gets
        from core import skills
        sk = skills.block(skills.relevant(goal))
        if sk:
            parts.append("SKILLS FOR THIS KIND OF TASK (follow them):\n" + sk)
    except Exception:
        pass
    parts.append(CAPABILITIES)
    return "\n\n".join(parts)


def _arm_release() -> None:
    """(Re)start the idle timer. Call with _lock held."""
    if _held["timer"]:
        _held["timer"].cancel()
    _held["timer"] = threading.Timer(IDLE_RELEASE, _release_if_idle)
    _held["timer"].daemon = True
    _held["timer"].start()


def _release_if_idle() -> None:
    with _lock:
        lease = _held["lease"]
        if lease is None:
            return
        if getattr(lease, "calling", False) or time.time() - _held["last"] < IDLE_RELEASE * 0.95:
            # used since (a plan step thinking with it): look again later. Returning without a new timer kept the
            # lease forever — "Still planning: …" for 7 minutes after the plan had finished (2026-11-25)
            _arm_release()
            return
        _held.update(lease=None, timer=None, escalated=False)
    try:
        lease.slot.release(lease)          # unloads the 9B, re-warms the everyday model
        print("[🧭 BRAIN] the planner is done with the model")
    except Exception:
        pass


def _drop_if_cancelled() -> None:
    """'stop thinking' cancels whoever holds the model — the plan it was for is over. The lease is kept for reuse
    between planning calls, so without this the NEXT job got the cancelled lease and stopped at its first call (a screen
    task minutes later: "Cancelled: cancelled" → "Something went wrong while doing that task")."""
    with _lock:
        lease = _held["lease"]
        if lease is None or not (lease.released or lease.cancelled.is_set()):
            return
        _held.update(lease=None, timer=None, escalated=False)
    if not lease.released:
        try:
            lease.slot.release(lease)
            print("[🧭 BRAIN] the planner was stopped — done with the model")
        except Exception:
            pass


def _lease(escalate: bool):
    from core.specialists import slot
    _drop_if_cancelled()
    with _lock:
        lease = _held["lease"]
    if lease is None:
        # another job has it (a screen task, an investigation): a good plan is worth a short wait; a long specialist
        # job isn't (TimeoutError → the caller's fallback)
        lease = slot.SLOT.acquire("planner", "mid", skill="plan", timeout=90)
        with _lock:
            _held["lease"] = lease
    lease.progress = f"planning: {_goal[0][:80]}" if _goal[0] else "planning a task"
    if escalate and not _held["escalated"]:
        try:
            lease.upgrade("big", prefer=slot.role_model("reason"))
            _held["escalated"] = True
            print(f"[🧭 BRAIN] two approaches failed — thinking with {lease.model}")
        except Exception as e:
            print(f"[🧭 BRAIN] couldn't escalate: {e}")
    return lease


def shared_ask():
    """The planner's model while it holds the slot — a plan's own steps (answer_from_screen) think with it instead of
    queueing behind it (which once announced "another job is using the big model" in the middle of a plan)."""
    _drop_if_cancelled()
    with _lock:
        lease = _held["lease"]
        if lease is None or lease.released:
            return None
        _held["last"] = time.time()

    def ask(system, user, max_tokens=2500, temperature=0.2):
        with _lock:
            _held["last"] = time.time()
        try:
            return lease.chat(system, user, think=False, max_tokens=max_tokens, temperature=temperature, timeout=600)
        finally:
            with _lock:
                _held["last"] = time.time()
                if _held["lease"] is lease:
                    _arm_release()
    return ask


def _builtin_plan(goal: str) -> str | None:
    """Without the 9B, a built-in strategy that fits is a better plan than the 4B's (it once 'planned' "open Spotify
    and tell me which song I searched for" as: open Spotify, then answer — without reading anything)."""
    try:
        from core import strategies
        best = next((s for s in strategies.recall(goal) if s["builtin"]), None)
    except Exception:
        return None
    if not best:
        return None
    print(f"[🧭 BRAIN] using the built-in strategy {best['id']}")
    return json.dumps({"steps": best["steps"], "strategy": best["id"]})


def think(kind: str, system: str, user: str, goal: str = "", replans: int = 0, max_tokens: int = 1200) -> str | None:
    """One planning call with context, through the slot. None = use the 4B."""
    if os.environ.get("DEMASCAS_NO_UI") == "1" and not os.environ.get("DEMASCAS_BRAIN_IN_TESTS"):
        return _builtin_plan(goal) if kind == "draft" else None
    _goal[0] = goal
    try:
        lease = _lease(escalate=kind == "replan" and replans >= 2)
    except Exception as e:
        print(f"[🧭 BRAIN] no model slot ({type(e).__name__}: {e})")
        return _builtin_plan(goal) if kind == "draft" else None
    if lease is None:
        return _builtin_plan(goal) if kind == "draft" else None
    extra = _context(goal) if kind in ("draft", "replan", "repair") else ""
    t0 = time.time()
    try:
        text = lease.chat(system, (extra + "\n\n" + user) if extra else user, think=False, json_mode=True,
                          max_tokens=max_tokens, temperature=0.1, timeout=240)
    except Exception as e:
        print(f"[🧭 BRAIN] {kind} failed ({e}) — the 4B plans")
        return None
    finally:
        with _lock:
            _held["last"] = time.time()
            _arm_release()
    print(f"[🧭 BRAIN] {kind} by {lease.model} in {time.time() - t0:.1f} s")
    return _own_apps_not_searched(text, goal)


_WEB_TOOLS = {"smart_search", "search_web", "research"}


def _own_apps_not_searched(text: str, goal: str) -> str:
    """A web search about the user's own app ("search WhatsApp for Rohan" → smart_search) reads strangers' pages, not
    their chats: such a step becomes answer_from_screen on that app. (The 9B planned exactly that on 2026-11-25.)"""
    try:
        from core.strategies import app_in
        plan = json.loads(text[text.find("{"):]) if "{" in text else None
    except (ValueError, ImportError):
        return text
    if not isinstance(plan, dict) or not isinstance(plan.get("steps"), list):
        return text
    earlier = " ".join(u + " " + r for u, r in RECENT)
    changed = False
    for s in plan["steps"]:
        if not isinstance(s, dict) or (s.get("tool") or s.get("command")) not in _WEB_TOOLS:
            continue
        args = s.get("args") if isinstance(s.get("args"), dict) else {}
        q = str(args.get("query") or args.get("question") or s.get("title") or "")
        about = f"{q} {s.get('title', '')}"
        # only a step that is itself about the user's app or chats ("Search WhatsApp for Rohan") — not the weather
        chatty = re.search(r"\b(chat|chats|message|messages|inbox|unread|contact)\b", about, re.I)
        app = app_in(about) or ((app_in(goal) or app_in(earlier)) if chatty else None)
        if app:
            s.update(tool="answer_from_screen", kind="tool", args={"question": q or goal, "name": app},
                     how=f"read {app} itself (not the web)")
            s.pop("command", None)
            changed = True
    if changed:
        print("[🧭 BRAIN] a web search about the user's own app → reading the app instead")
        return json.dumps(plan)
    return text
