#!/usr/bin/env python3
"""Checks for the activity observer (core/observer.py) — no desktop needed.

    ../venv/bin/python scripts/observer_check.py
"""

import os
import sys
import tempfile
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DEMASCAS_HOME"] = tempfile.mkdtemp(prefix="demascas-observer-")

from core import observer as ob  # noqa: E402

failures = 0


def check(name, cond, detail=""):
    global failures
    failures += not cond
    print(f"{'✓' if cond else '✗'} {name}" + (f"  — {detail}" if detail and not cond else ""))


# ── redaction ──
r = ob.redact
check("redacts KEY=value secrets", r("export GITHUB_TOKEN=ghp_abc123 && make") == "export GITHUB_TOKEN=<redacted> && make",
      r("export GITHUB_TOKEN=ghp_abc123 && make"))
check("redacts bearer headers", "<redacted>" in r('curl -H "Authorization: Bearer eyJhbGciOi.x.y" api'))
check("redacts url passwords", r("git clone https://bob:hunter2@host/repo") == "git clone https://bob:<redacted>@host/repo")
check("redacts --password", r("mysql --password=s3cret -u root") == "mysql --password=<redacted> -u root")
check("redacts raw tokens", r("echo sk-proj-ABCDEFGHIJKLMNOPQRSTUV") == "echo <redacted>")
check("keeps ordinary commands", r("cd ~/Desktop/OS_RAG && ./scripts/run.sh") == "cd ~/Desktop/OS_RAG && ./scripts/run.sh")

# ── shell history ──
zsh = ": 1700000000:0;cd ~/proj\n: 1700000060:0;docker compose \\\n  up -d\nplain command\n"
got = ob.parse_zsh_history(zsh, now=1800000000)
check("zsh extended history", got == [(1700000000.0, "cd ~/proj"), (1700000060.0, "docker compose \n  up -d"),
                                      (1800000000, "plain command")], got)
bash = "#1700000000\nls -la\ngit status\n"
got = ob.parse_bash_history(bash, now=1800000000)
check("bash history timestamps", got == [(1700000000.0, "ls -la"), (1800000000, "git status")], got)

# ── recent files ──
with open(os.path.join(ROOT, "scripts/fixtures/observer/recently-used.xbel")) as f:
    xbel = f.read()
got = ob.parse_xbel(xbel, since=0)
check("xbel: files with app and time", [(p, a) for _, p, a in got] ==
      [("/home/user/notes.txt", "gnome-text-editor"), ("/home/user/Documents/Report Q3.pdf", "Document Viewer")], got)
cut = datetime.fromisoformat("2026-11-20T00:00:00+00:00").timestamp()
check("xbel: only newer than `since`", [p for _, p, _ in ob.parse_xbel(xbel, since=cut)] ==
      ["/home/user/Documents/Report Q3.pdf"])

# ── browser site from window title ──
tabs = [{"title": "Inbox (3) - Gmail", "url": "https://mail.google.com/mail/u/0/"},
        {"title": "GitHub", "url": "https://www.github.com/"}]
check("site from Brave window title", ob.browser_site("Inbox (3) - Gmail - Brave", tabs) == "mail.google.com")
check("www stripped", ob.browser_site("GitHub – Brave", tabs) == "github.com")
check("unknown tab → no site", ob.browser_site("Something else - Brave", tabs) == "")

# ── segments ──
seg = ob.Segmenter()
out = []
t = 1000.0
for i in range(6):  # 30 s in the editor
    out += seg.sample(t + 5 * i, "code", "main.rs", "", idle=1)
out += seg.sample(t + 30, "brave", "Gmail - Brave", "mail.google.com", idle=1)  # switch
check("switching windows closes the segment", len(out) == 1 and out[0]["app"] == "code"
      and out[0]["end"] - out[0]["start"] == 25, out)
out = seg.sample(t + 35, "brave", "Gmail - Brave", "mail.google.com", idle=200)  # walked away 200 s ago
check("idle ends the segment at the last input", len(out) == 1 and out[0]["end"] == t + 30, out)
check("no segment while idle", seg.open is None)
out = seg.sample(t + 600, "brave", "Gmail - Brave", "mail.google.com", idle=0)
check("back from idle starts a new segment", seg.open and seg.open["start"] == t + 600 and not out)
out = seg.sample(t + 700, "brave", "Gmail - Brave", "mail.google.com", idle=0)  # gap > MERGE_GAP
check("a long gap doesn't stretch a segment", len(out) == 1 and out[0]["end"] == t + 600)

# ── store, summary, forget ──
store = ob.ActivityStore()
ob._observer = ob.Observer(store)
now = time.time()
store.add("focus", now - 3600, now - 1800, "code", "observer.py", "")
store.add("focus", now - 1800, now - 600, "brave", "YouTube - Brave", "youtube.com")
store.add("focus", now - 600, now - 300, "brave", "Gmail - Brave", "mail.google.com")
store.add("shell", now - 1000, now - 1000, "zsh", "", "git status")
store.add("file", now - 900, now - 900, "papers", "Report.pdf", "/home/u/Report.pdf")
start, end, name = ob.period_range("last hour")
msg = ob.summarize(store.events(start, end), name)
check("summary names top apps", "VS Code" in msg and "Brave" in msg and "1 terminal command" in msg, msg)
msg = ob.activity_summary("today", about="youtube")["message"]
check("time on one site", "20 minutes on youtube" in msg, msg)
check("forget a site", "Deleted 1 entries about youtube" in ob.forget_activity("youtube")["message"])
check("site is gone", "didn't see you on youtube" in ob.activity_summary("today", about="youtube")["message"])
ob.pause_learning(30)
check("pause sets a deadline", ob.observer().paused_until() > time.time() + 29 * 60)
ob.resume_learning()
check("resume clears it", ob.observer().paused_until() == 0)

print(f"\n{'all passed' if not failures else f'{failures} failed'}")
sys.exit(1 if failures else 0)
