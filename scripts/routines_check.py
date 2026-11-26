#!/usr/bin/env python3
"""Checks for the routine learner (core/routines.py) on two synthetic weeks — no desktop needed.

    ../venv/bin/python scripts/routines_check.py
"""

import os
import random
import sys
import tempfile
import time
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DEMASCAS_HOME"] = tempfile.mkdtemp(prefix="demascas-routines-")

from core import observer as ob  # noqa: E402
from core import routines as rt  # noqa: E402

failures = 0


def check(name, cond, detail=""):
    global failures
    failures += not cond
    print(f"{'✓' if cond else '✗'} {name}" + (f"  — {detail}" if detail and not cond else ""))


# ── two weeks of a person's days ──
rng = random.Random(7)
events = []


def focus(day, hh, mm, minutes, app, title, site=""):
    t = day.replace(hour=hh, minute=mm).timestamp() + rng.randint(-240, 240)
    events.append({"start": t, "end": t + minutes * 60, "kind": "focus", "app": app, "title": title, "detail": site})


def shell(day, hh, mm, cmds):
    t = day.replace(hour=hh, minute=mm).timestamp()
    for i, c in enumerate(cmds):
        events.append({"start": t + 20 * i, "end": t + 20 * i, "kind": "shell", "app": "zsh", "title": "", "detail": c})


start = datetime(2026, 11, 2)  # a Monday
for d in range(14):
    day = start + timedelta(days=d)
    weekday = day.weekday() < 5
    if weekday:
        focus(day, 9, 30, 12, "brave", "Inbox - Gmail - Brave", "mail.google.com")
        focus(day, 9, 45, 40, "code", "main.rs - VS Code")
    if d % 10 not in (3, 7):  # most evenings
        focus(day, 20, 5, 45, "brave", "YouTube - Brave", "youtube.com")
    if d in (0, 3, 7, 9):
        shell(day, 11, 0, ["cd ~/Desktop/OS_RAG/DEMASCAS", "source ../venv/bin/activate", "./scripts/run.sh"])
    for _ in range(4):  # noise
        focus(day, rng.randint(10, 18), rng.randint(0, 59), rng.randint(2, 20),
              rng.choice(["nautilus", "gnome-calculator", "spotify", "ptyxis"]), "x")
events.sort(key=lambda e: e["start"])

found = rt.mine(events)
habits = [r for r in found if r["kind"] == "habit"]
morning = [r for r in habits if r["trigger"]["days"] == "weekday" and 9 * 60 <= r["trigger"]["at"] < 10 * 60]
check("finds the weekday morning habit", len(morning) == 1, [r["summary"] for r in habits])
if morning:
    items = {tuple(i) for i in morning[0]["items"]}
    check("morning = Gmail in Brave + VS Code",
          {("site", "mail.google.com"), ("app", "VS Code")} <= items, items)
    check("morning steps open the site and the app",
          [s["tool"] for s in morning[0]["steps"]] == ["open_url", "open_application"], morning[0]["steps"])
evening = [r for r in habits if ("site", "youtube.com") in {tuple(i) for i in r["items"]}]
check("finds the evening YouTube habit", len(evening) >= 1 and all(r["trigger"]["at"] >= 19 * 60 for r in evening),
      [r["summary"] for r in habits])
check("noise apps aren't habits", not any(("app", "Spotify") in {tuple(i) for i in r["items"]} for r in habits))

procs = [r for r in found if r["kind"] == "process"]
check("finds the start-up command run", any(r["items"] == [["command", "cd ~/Desktop/OS_RAG/DEMASCAS"],
                                                            ["command", "source ../venv/bin/activate"],
                                                            ["command", "./scripts/run.sh"]] for r in procs),
      [r["summary"] for r in procs])
check("commands become one typed-in terminal step",
      procs and procs[0]["steps"] == [{"tool": "open_terminal_with", "args": {
          "command": "cd ~/Desktop/OS_RAG/DEMASCAS && source ../venv/bin/activate && ./scripts/run.sh"}}],
      procs and procs[0]["steps"])
flows = [r for r in found if r["kind"] == "workflow"]
check("finds Gmail → VS Code as a workflow",
      any([("site", "mail.google.com"), ("app", "VS Code")] == [tuple(i) for i in r["items"]][-2:] for r in flows),
      [r["summary"] for r in flows])
check("every routine has a name", all(r["name"] for r in found))

# ── merging keeps what the user said ──
old = [dict(morning[0], status="approved", yes=3)] if morning else []
merged = rt.merge(old, rt.mine(events))
m2 = [r for r in merged if morning and r["id"] == morning[0]["id"]]
check("re-mining keeps approval", m2 and m2[0]["status"] == "approved" and m2[0]["yes"] == 3)

# ── when to suggest (fake clock) ──
r0 = dict(morning[0], status="candidate") if morning else {}
mon = datetime(2026, 11, 23, 0, 0)  # a Monday
at = r0["trigger"]["window"][0]
in_window = mon + timedelta(minutes=at + 5)
check("suggests in the window", rt.due_suggestion([r0], in_window, idle=5, already_open=set(), last_any=0) is r0)
check("not when idle", rt.due_suggestion([r0], in_window, idle=600, already_open=set(), last_any=0) is None)
check("not twice in half an hour",
      rt.due_suggestion([r0], in_window, idle=5, already_open=set(), last_any=in_window.timestamp() - 600) is None)
check("not on a weekend", rt.due_suggestion([r0], in_window + timedelta(days=5), 5, set(), 0) is None)
check("not when it's all open", rt.due_suggestion([r0], in_window, 5, {"mail.google.com", "vs code"}, 0) is None)
check("not twice a day",
      rt.due_suggestion([dict(r0, last_suggested=in_window.timestamp() - 60)], in_window, 5, set(), 0) is None)
check("not when muted", rt.due_suggestion([dict(r0, status="muted")], in_window, 5, set(), 0) is None)
check("not outside the window", rt.due_suggestion([r0], in_window + timedelta(hours=2), 5, set(), 0) is None)

# ── feedback, teach, run (fake tools) ──
rt.save({"routines": [r0], "mined_at": time.time()})
rt.routine_feedback(r0["id"], "no")
check("one no doesn't mute", rt.load()["routines"][0]["status"] == "candidate")
rt.routine_feedback(r0["id"], "no")
check("two no's in a row mute it", rt.load()["routines"][0]["status"] == "muted")

calls = []
rt.use_tools({"open_application": lambda app_name: calls.append(app_name) or f"Success: Opened '{app_name}'.",
              "open_url": lambda url: calls.append(url) or {"success": True, "message": "ok"},
              "open_file": lambda file_path: "[-] File not found"})
store = ob.ActivityStore()
ob._observer = ob.Observer(store)
print("   ", rt.teach_routine("start", "study setup")["message"])
now = time.time()
store.add("focus", now + 1, now + 100, "code", "notes.md - VS Code", "")
store.add("focus", now + 100, now + 200, "brave", "Docs - Brave", "docs.rs")
store.add("file", now + 150, now + 150, "papers", "paper.pdf", "/home/u/paper.pdf")
msg = rt.teach_routine("stop")["message"]
check("teach mode saves what was opened", "study setup" in msg and "docs.rs" in msg and "paper.pdf" in msg, msg)
res = rt.run_routine("study setup")
check("runs a taught routine by name", calls == ["VS Code", "https://docs.rs"], calls)
check("reports what didn't open", "couldn't open paper.pdf" in res["message"], res["message"])
check("lists learned routines", "study setup" in rt.list_routines()["message"])
check("forget a routine", "forgotten" in rt.forget_routine("study setup")["message"]
      and not rt.run_routine("study setup")["success"])

print(f"\n{'all passed' if not failures else f'{failures} failed'}")
sys.exit(1 if failures else 0)
