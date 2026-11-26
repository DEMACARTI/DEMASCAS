#!/usr/bin/env python3
"""Offline checks for finding things (core/locate.py), strategies (core/strategies.py) and plan risks
(core/safety/guard.py::plan_risks). Fake desktop; nothing on the real screen is touched.

    ../venv/bin/python scripts/strategy_check.py
"""

import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
SCRATCH = tempfile.mkdtemp(prefix="demascas-strategy-check-")
os.environ["DEMASCAS_HOME"] = SCRATCH
os.environ["DEMASCAS_NO_UI"] = "1"

from core import locate as L  # noqa: E402
from core import strategies as S  # noqa: E402
from core.safety import guard  # noqa: E402

failures, total = 0, 0


def check(name, cond, detail=""):
    global failures, total
    total += 1
    failures += not cond
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {detail}" if detail and not cond else ""))


class Desk:
    def __init__(self, windows=(), tabs=(), installed=None, history=None, search=None, used=None, pages=(),
                 browser=True):
        self._w, self._t, self._i, self._h, self._s = list(windows), list(tabs), installed or {}, history or {}, search
        self._used = used or {}
        self.pages = list(pages)          # successive page texts
        self.opened, self.switched, self.tabs_opened, self.slept = [], [], [], 0
        self.browser = browser

    def windows(self): return self._w
    def tabs(self): return self._t
    def browser_ready(self): return self.browser
    def installed(self, name): return self._i.get(name.lower())
    def history(self, name): return self._h.get(name.lower())
    def search(self, name): return self._s
    def used(self, what): return self._used.get(what, 0)
    def open_app(self, name): self.opened.append(name); return f"Success: Opened '{name}'."
    def switch_tab(self, i): self.switched.append(i); return True
    def new_tab(self, url): self.tabs_opened.append(url); return True
    def page_text(self): return self.pages.pop(0) if len(self.pages) > 1 else (self.pages[0] if self.pages else "")
    def front(self): return {}
    def sleep(self, s): self.slept += s


# ── locate: cheapest place first ──
d = Desk(windows=[{"app": "brave-browser", "windows": ["(19) WhatsApp - Brave"]}],
         tabs=[{"index": 4, "title": "WhatsApp", "url": "https://web.whatsapp.com/", "active": True},
               {"index": 7, "title": "(19) WhatsApp", "url": "https://web.whatsapp.com/", "active": False}],
         installed={"whatsapp": {"name": "WhatsApp Desktop", "id": "wa.desktop"}})
r = L.locate("WhatsApp", d)
check("an open tab wins over an installed app — and the live one of two (with the count)",
      r["kind"] == "tab" and r["where"]["index"] == 7, r)
check("a browser window's title isn't taken for the app itself", r["kind"] != "window")
# 2026-11-25: the LeetCode tab was open, but "https://leetcode.com", "the LeetCode tab" and the misheard "lead code"
# all came back "not open, installed, or a website"
d = Desk(tabs=[{"index": 1, "title": "YouTube", "url": "https://www.youtube.com/", "active": True},
               {"index": 3, "title": "Problems - LeetCode", "url": "https://leetcode.com/problemset/", "active": False},
               {"index": 5, "title": "Cloud Console", "url": "https://console.cloud.google.com/", "active": False}])
found = [L.locate(n, d).get("where", {}).get("index") for n in
         ("https://leetcode.com", "the LeetCode tab", "lead code", "LETCODE dot com")]
check("a URL, 'the X tab' and a misheard name find the open tab", found == [3, 3, 3, 3], found)
check("names that only sound alike don't win over nothing-but-similar spelling (notion ≠ motion)",
      L.locate("notion", Desk(tabs=[{"index": 2, "title": "Motion app", "url": "https://usemotion.com/"}])
               ).get("kind") != "tab")
d = Desk(windows=[{"app": "Brave Browser", "windows": ["Spotify MiniPlayer - Brave"]}],
         tabs=[{"index": 2, "title": "Spotify MiniPlayer", "url": "about:blank"},
               {"index": 3, "title": "Search for ruposh | Spotify", "url": "https://open.spotify.com/search/ruposh"}])
r = L.locate("spotify", d)
check("a browser window called 'Brave Browser' isn't Spotify; the tab ON open.spotify.com is, not the blank pop-up",
      r["kind"] == "tab" and r["where"]["index"] == 3, r)
d = Desk(windows=[{"app": "telegram-desktop", "windows": ["Telegram"]}])
check("an open app window is found first", L.locate("telegram", d)["kind"] == "window")
d = Desk(installed={"spotify": {"name": "Spotify", "id": "spotify.desktop"}})
check("installed beats the website", L.locate("spotify", d)["kind"] == "app")
d = Desk(installed={"spotify": {"name": "Spotify", "id": "spotify.desktop"}},
         used={"open.spotify.com": 50 * 3600, "Spotify": 600})
check("…unless the user actually uses the website (observer)", L.locate("spotify", d)["kind"] == "webapp")
d = Desk()
check("a known web app opens its official address", L.locate("whatsapp", d)["where"]["url"] == "https://web.whatsapp.com/")
d = Desk(history={"jira": "https://acme.atlassian.net/"})
check("else the user's own browser history", L.locate("jira", d)["where"]["url"] == "https://acme.atlassian.net/")
d = Desk(search="https://www.videolan.org/")
r = L.locate("vlc", d)
check("a web search is only a guess", r.get("guess") is True, r)
check("…and ensure_open doesn't open a guess (it asks)", not L.ensure_open("vlc", d)["ok"] and not d.tabs_opened)
check("nothing found → a plain reason", L.locate("zzqq", Desk())["kind"] is None)
check("names match word-wise ('x' isn't in every title)",
      L.locate("x", Desk(tabs=[{"index": 1, "title": "Inbox (3) - xyz mail", "url": "https://mail.example.com/"}]))
      .get("kind") != "tab")

# ── ensure_open: open it the found way, wait for it ──
d = Desk(pages=["", "Loading…", "Chats\nAman 1 unread message " * 10, "Chats\nAman 1 unread message " * 10])
r = L.ensure_open("whatsapp", d, timeout=10)
check("not open → a new tab with its website, ready once the text stops changing",
      r["ok"] and d.tabs_opened == ["https://web.whatsapp.com/"] and d.slept >= 2, r)
d = Desk(pages=["To use WhatsApp on your computer: scan the QR code with your phone"] * 3)
r = L.ensure_open("whatsapp", d, timeout=5)
check("a login / QR page is reported, not read as empty", not r["ok"] and r.get("login"), r)
d = Desk(tabs=[{"index": 7, "title": "(19) WhatsApp", "url": "https://web.whatsapp.com/"}], pages=["Chats " * 30] * 2)
r = L.ensure_open("whatsapp", d)
check("already in a tab → switched to, nothing new opened", r["ok"] and d.switched == [7] and not d.tabs_opened, r)
d = Desk(installed={"spotify": {"name": "Spotify", "id": "spotify.desktop"}})
check("installed → the app is started", L.ensure_open("spotify", d)["ok"] and d.opened == ["Spotify"])
check("no browser reachable → said plainly", "browser" in (L.ensure_open("gmail", Desk(browser=False)).get("why") or ""))

# ── strategies ──
found = S.recall("show me my unread whatsapp messages")
check("a built-in strategy fits 'check X on {app}', slots filled",
      found and found[0]["id"] == "builtin:check_app" and found[0]["steps"][0]["args"]["name"] == "whatsapp"
      and found[0]["steps"][1]["args"]["question"] == "show me my unread whatsapp messages", found[:1])
check("no app named → that built-in doesn't apply", not any(f["id"] == "builtin:check_app" for f in S.recall("show my messages")))
steps = [{"title": "Open whatsapp", "kind": "tool", "tool": "ensure_open", "args": {"name": "whatsapp"}},
         {"title": "Find the chat with Aman", "kind": "web", "how": "search the WhatsApp chat list for Aman"},
         {"title": "Type and send 'running late'", "kind": "web", "how": "type into the message box and press enter"}]
r = S.save("send running late to Aman on whatsapp", steps, seconds=40)
check("a plan that met its goal is saved, its app generalised to {app}", r.get("saved"), r)
stored = json.load(open(os.path.join(SCRATCH, "strategies.json")))
check("…pattern and steps carry the slot", "{app}" in stored[0]["pattern"] and "{app}" in json.dumps(stored[0]["steps"]),
      stored[0]["pattern"])
got = S.recall("send hello to Riya on telegram")
mine = [g for g in got if not g["builtin"]]
check("recalled for a similar goal on another app, the slot filled with it",
      mine and mine[0]["steps"][0]["args"]["name"] == "telegram", got)
sid = stored[0]["id"]
S.save("send running late to Aman on whatsapp", steps, used=sid, seconds=20)
st = json.load(open(os.path.join(SCRATCH, "strategies.json")))[0]
check("reusing it counts a win", st["wins"] == 2 and st["uses"] == 2, st)
S.result(sid, False)
S.result(sid, False)
st = json.load(open(os.path.join(SCRATCH, "strategies.json")))[0]
score_demoted = next((g["score"] for g in S.recall("send hello to Riya on telegram") if g["id"] == sid), 0)
check("two fails in a row demote it", st["streak_fails"] == 2 and score_demoted < (mine[0]["score"] if mine else 1))
S.result(sid, False)
check("three in a row drop it", not json.load(open(os.path.join(SCRATCH, "strategies.json"))))
r = S.save("what time is it", [{"title": "Tell the user", "kind": "answer"}])
check("an answer-only plan isn't worth keeping", not r.get("saved"))
check("'x' (twitter) isn't slotted into every word with an x",
      S._generalise("fix the x feed on x", "x") == "fix the {app} feed on {app}")

got = S.recall("open spotify and tell me which song I searched for")
check("'open X and tell me…' is a question about X: open it, read it, answer (not just open)",
      got and got[0]["id"] == "builtin:ask_app" and [s.get("tool") for s in got[0]["steps"]][:2]
      == ["ensure_open", "answer_from_screen"], [g["id"] for g in got])
from core import task_brain  # noqa: E402
plan = json.loads(task_brain.think("draft", "sys", "user", goal="open spotify and tell me which song I searched for"))
check("without the 9B (busy / test mode) a fitting built-in is the plan, not the 4B's guess",
      plan["strategy"] == "builtin:ask_app" and plan["steps"][1]["tool"] == "answer_from_screen", plan)
check("…and no built-in fits → the 4B plans", task_brain.think("draft", "s", "u", goal="tidy my downloads folder") is None)
check("a plan that followed a built-in isn't saved again as a copy",
      not S.save("open spotify and tell me x", got[0]["steps"], used="builtin:ask_app").get("saved"))

# ── plan risks (code decides what the read-out must name) ──
risks = json.loads(guard.plan_risks([
    {"kind": "command", "title": "Disk", "command": "df -h"},
    {"kind": "command", "title": "Wipe", "command": "rm -rf ~"},
    {"kind": "command", "title": "Dark mode", "command": "gsettings set org.gnome.desktop.interface color-scheme prefer-dark"},
    {"kind": "tool", "title": "Send it", "tool": "gmail_send"},
    {"kind": "tool", "title": "Open WhatsApp", "tool": "ensure_open"},
    {"kind": "ui", "title": "Send the message", "how": "press enter"},
    {"kind": "answer", "title": "Tell the user"},
]))
got = [r["risk"] for r in risks]
check("risks: read · refused · undoable · external · read (opening) · external (sending by ui) · read",
      got == ["read", "refused", "undoable", "external", "read", "external", "read"], got)

# 2026-11-25: "unread message indicators" / "the email from Rohan" are nouns — reading them sends nothing
nouns = [guard.step_risk({"kind": "ui", "title": t, "how": h})["risk"] for t, h in [
    ("Check the screen to see if unread message indicators are visible", ""),
    ("Read the email from Rohan", ""), ("Check compilation result", "read the output panel")]]
verbs = [guard.step_risk({"kind": "ui", "title": t, "how": h})["risk"] for t, h in [
    ("Send the reply", ""), ("Type the answer", "type it and then submit it"), ("Click Submit", ""),
    ("Reply to Rohan", "")]]
check("send words as nouns aren't 'sends something'; as actions they are",
      "external" not in nouns and set(verbs) == {"external"}, (nouns, verbs))

print(f"\n{total - failures}/{total} passed  (scratch: {SCRATCH})")
sys.exit(1 if failures else 0)
