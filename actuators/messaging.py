"""
DEMASCAS — actuators/messaging.py
"Open Rohan's chat on WhatsApp", "open that chat" — in the web apps people message with.

  open_chat(name, app, context)
    1. ensure_open(app) — the live tab / the app / its website (core/locate.py)
    2. type the name into the app's search box ("Search or start a new chat", "Search")
    3. read the result rows and pick the closest name — speech recognition mangles names ("Rohan Mehta" for
       "Rohan Mehra"), so it's a fuzzy match, and a weak one is never clicked
    4. click it and check the chat's header shows that name
  With no name ("open that chat") the name comes from what DEMASCAS just said (the earlier turns).
"""

from __future__ import annotations

import difflib
import json
import re
import time

_SEARCH_LABELS = ("Search or start a new chat", "Search", "Search chats", "Search Messenger", "Find or start a conversation")
MIN_MATCH = 0.6


class Web:
    """The real browser (tests pass a fake with the same methods)."""

    def ensure(self, app: str) -> dict:
        from core.locate import ensure_open
        return ensure_open(app)

    def type_search(self, text: str) -> bool:
        from actuators import browser_linux as br
        return any(br.browser_type_by_label(label, text).get("success") for label in _SEARCH_LABELS)

    def rows(self) -> list[dict]:
        from actuators import browser_linux as br
        return br.browser_list_rows().get("rows", [])

    def click(self, i: int) -> bool:
        from actuators import browser_linux as br
        return bool(br.browser_click_row(i).get("success"))

    def header(self) -> str:
        from actuators import browser_linux as br
        return br.browser_header_text().get("value", "")

    def sleep(self, s: float) -> None:
        time.sleep(s)


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", (s or "").lower()).strip()


def similarity(want: str, title: str) -> float:
    """Name match that tolerates misheard letters and extra words ("Rohan Mehta" ~ "Rohan Mehra")."""
    a, b = _norm(want), _norm(title)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    whole = difflib.SequenceMatcher(None, a, b).ratio()
    # every spoken word should match some word of the title (first names are said, full names shown)
    words = [max((difflib.SequenceMatcher(None, w, t).ratio() for t in b.split()), default=0) for w in a.split()]
    per_word = sum(words) / len(words)
    return max(whole, per_word * (0.92 if len(a.split()) < len(b.split()) else 1.0))


def name_from_context(context) -> str:
    """'open that chat' → the chat DEMASCAS just talked about: a quoted name, or "chat with/from X"."""
    if isinstance(context, str):
        try:
            context = json.loads(context) if context.strip() else []
        except ValueError:
            context = [["", context]]
    for user, reply in reversed([tuple(c) for c in context or [] if isinstance(c, (list, tuple)) and len(c) == 2]):
        for text in (reply, user):
            m = re.search(r"['\"‘“]([^'\"’”]{2,40})['\"’”]", text or "")
            if m:
                return m.group(1).strip()
            m = re.search(r"\bchat (?:with|from|named|of) ([A-Z][\w.]*(?: [A-Z][\w.]*){0,3})", text or "")
            if m:
                return m.group(1).strip()
    return ""


def open_chat(name: str = "", app: str = "whatsapp", context=None, web: Web | None = None) -> str:
    """Open the chat with `name` in a messaging web app (WhatsApp by default)."""
    web = web or Web()
    name = (name or "").strip().strip("'\".")
    if not name or name.lower() in ("that", "this", "it", "that chat", "this chat", "the chat"):
        name = name_from_context(context)
    if not name:
        return "[-] Whose chat should I open?"
    app = (app or "whatsapp").strip()
    r = web.ensure(app)
    if not r.get("ok"):
        return "[-] " + (r.get("why") or f"I couldn't open {app}.")
    if not web.type_search(name):
        return f"[-] I couldn't find the search box in {app}."
    best, score = None, 0.0
    for _ in range(4):                     # results appear as you type
        web.sleep(0.8)
        rows = web.rows()
        for row in rows:
            sc = similarity(name, row.get("title", ""))
            if sc > score:
                best, score = row, sc
        if score >= 0.95:
            break
    if best is None or score < MIN_MATCH:
        near = f" The closest was {best['title']}." if best else ""
        return f"[-] I couldn't find a chat with {name} in {app}.{near}"
    if not web.click(best["i"]):
        return f"[-] I found {best['title']} but couldn't open the chat."
    web.sleep(0.8)
    head = web.header()
    if head and similarity(best["title"], head.split(" | ")[0].split("\n")[0]) < MIN_MATCH and \
            _norm(best["title"]) not in _norm(head):
        return f"[-] I clicked {best['title']}, but the chat that opened shows '{head[:60]}'."
    said = f"Opened your chat with {best['title']} in {app.title() if app.islower() else app}."
    if _norm(best["title"]) != _norm(name) and score < 0.95:
        said += f" (I took '{name}' to mean {best['title']}.)"
    return said
