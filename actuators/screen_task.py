"""
DEMASCAS — actuators/screen_task.py
"Read the screen, understand it, then do X" — for any app, not just a browser assignment.

One background job at a time (like assignment mode), its state in DEMASCAS_HOME/current_task.json so the goal
survives follow-ups ("use Python instead", "now run it") and restarts:

  READ        every place that matters, whole: Brave's active tab (the full DOM, off-screen parts and frames
              included), the focused window and the windows the user names ("the text editor I pasted it in") —
              their WHOLE text through AT-SPI, plus where the caret is. When text isn't enough (figures, canvas,
              apps without accessibility) a visual pass screenshots → VLM → scrolls on until nothing new comes into
              view, then scrolls back.
  UNDERSTAND  one model call: the user's demand (merged with the earlier turns), where the material is, what it
              asks, what to deliver and where it goes → a TaskSpec that code validates.
  DO          code into the page's editor (assignment mode's coder + sample tests + the site's Run) · answers into
              page fields · code/text at the caret of any app · an explanation (spoken + saved) · actions (a plan the
              user approves once).
  VERIFY      code checks the result (read back where it was put, samples) and a judge checks it against the
              goal; up to 3 rounds. Never "done" unless verified — otherwise it says it's a draft and why.

Submitting or sending always asks first. Terminals are never typed into (pasted code would run).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
import time
import uuid

from core import announcements
from core.llm import json_from as _json_from
from core.utils import data_dir, system_env

MAX_ROUNDS = 3
MAX_VIEWS = 10                  # visual pass: screens per place
_PLACE_CHARS = 24000            # all places together, sent to the model
# a statement that relies on a figure ("the figure below", "shown in the diagram") — not any page with the word "image"
# (a music page set off 5 screenshot transcriptions, ~100 s, in the first live run)
_FIGURES = re.compile(r"\b(figure|diagram|image|picture|graph|illustration)\s+(below|above|shown)\b|"
                      r"\b(shown|see|in|refer to) (the |this )?(figure|diagram|image|picture|graph)\b", re.I)
_TAB_LINE = re.compile(r"^(\d+)\. (.*) \| (\S+?)( \(active\))?$")
_CONSOLE = re.compile(r"\[🟢 LISTENING\]|\[🗣️\s+YOU SAID\]|DEMASCAS is ready")

# words in what the user said → the apps they mean
_MENTIONS = [
    (re.compile(r"text ?editor|text ?box|notepad|gedit|pasted|paste it", re.I),
     ("text editor", "gnome-text-editor", "gedit", "kate", "mousepad", "xed")),
    (re.compile(r"terminal|console|command line|shell", re.I), ("terminal", "ptyxis", "konsole", "console")),
    (re.compile(r"document|libreoffice|writer|word file|docx", re.I), ("libreoffice", "writer")),
    (re.compile(r"\bpdf\b", re.I), ("document viewer", "evince", "papers", "okular")),
    (re.compile(r"vs ?code|visual studio code", re.I), ("code", "visual studio code")),
]

_lock = threading.Lock()
_cancel = threading.Event()
_thread: threading.Thread | None = None


class _Cancelled(Exception):
    pass


class _Stop(Exception):
    """Ends the job with this sentence spoken."""


# ══════════════════════════════════════════════════════════════════════
# State (the goal outlives a single utterance)
# ══════════════════════════════════════════════════════════════════════

def _state_path() -> str:
    return os.path.join(data_dir(), "current_task.json")


def load_state() -> dict:
    try:
        with open(_state_path()) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(st: dict, **changes) -> dict:
    st.update(changes, updated=time.time())
    with _lock:
        tmp = _state_path() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f, indent=1, ensure_ascii=False)
        os.replace(tmp, _state_path())
    if "stage" in changes or "detail" in changes:
        print(f"[🖥️ TASK] {st.get('stage')}: {st.get('detail', '')}")
    return st


_sayer = threading.local()


def _say(speech: str, **kw) -> None:
    """Speak (an announcement) — or hand it to a synchronous caller that collects it instead."""
    collect = getattr(_sayer, "collect", None)
    if collect is not None:
        collect.append(speech)
    else:
        announcements.push(speech, **kw)


def _check_cancel() -> None:
    if _cancel.is_set():
        raise _Cancelled()


# ══════════════════════════════════════════════════════════════════════
# The hands: the real desktop (tests pass a fake with the same methods)
# ══════════════════════════════════════════════════════════════════════

class Desktop:
    def front(self) -> dict:
        from actuators import system_control_linux as s
        return s._front()

    def windows(self) -> list[dict]:
        from sensors.desktop_bridge import bridge
        try:
            return bridge("windows") or []
        except Exception:
            return []

    def read_window(self, app: str | None = None) -> dict:
        from actuators import system_control_linux as s
        return s.read_window_text(app)

    def focus(self) -> dict:
        from actuators import system_control_linux as s
        return s.focused_element()

    def insert(self, text: str) -> dict:
        from actuators import system_control_linux as s
        return s.insert_at_caret(text)

    def keys(self, combo: str) -> str:
        from actuators import system_control_linux as s
        return s.press_keyboard_shortcut(combo)

    def screenshot(self) -> str:
        from sensors.vision import take_screenshot_base64
        return take_screenshot_base64()

    def scroll(self, direction: str, clicks: int) -> None:
        from actuators import system_control_linux as s
        s.scroll_direction(direction, clicks)

    def vlm(self, prompt: str, shot: str) -> str:
        from sensors.vision import vision_query
        return vision_query(prompt, shot, max_tokens=1500)

    def clipboard_get(self) -> str | None:
        try:
            r = subprocess.run(["wl-paste", "-n"], capture_output=True, text=True, timeout=5, env=system_env())
            return r.stdout if r.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            return None

    def clipboard_set(self, text: str) -> bool:
        try:
            subprocess.Popen(["wl-copy"], stdin=subprocess.PIPE, env=system_env(),
                             start_new_session=True).communicate(text.encode(), timeout=5)
            return True
        except (OSError, subprocess.SubprocessError):
            return False

    # the user's Brave over CDP (assignment mode's reader)
    def browser_page(self) -> dict | None:
        from actuators import assignment_agent as aa
        if not aa._IS_LINUX or not aa._cdp_reachable():
            return None
        try:
            aa._attach_users_browser()
            if not aa.br.browser_focus_active_tab()["success"]:
                return None
            page = aa.br.browser_read_assignment()
            return page if page.get("success") else None
        except Exception as e:
            print(f"[🖥️ TASK] browser not readable: {e}")
            return None

    def browser_scrolled(self) -> dict:
        from actuators import browser_linux as br
        r = br.browser_read_scrolled()
        return r if r.get("success") else {}

    def ensure(self, name: str) -> dict:
        from core.locate import ensure_open
        return ensure_open(name)

    def browser_tabs(self) -> list[dict]:
        from actuators import browser_linux as br
        from actuators import assignment_agent as aa
        if not aa._IS_LINUX or not aa._cdp_reachable():
            return []                          # never start a browser just to list tabs
        r = br.browser_list_tabs()
        tabs = []
        for line in (r.get("message") or "").splitlines() if r.get("success") else []:
            m = _TAB_LINE.match(line.strip())
            if m:
                tabs.append({"index": int(m.group(1)), "title": m.group(2), "url": m.group(3), "active": bool(m.group(4))})
        return tabs

    def browser_switch(self, index: int) -> dict | None:
        """Bring another tab to the front (the user's request is about it) and read it."""
        from actuators import browser_linux as br
        if not br.browser_switch_to_tab(index).get("success"):
            return None
        time.sleep(0.5)
        page = br.browser_read_assignment()
        return page if page.get("success") else None

    def browser_shots(self, n: int) -> list[str]:
        from actuators import browser_linux as br
        return br.browser_capture_scroll_screenshots(max_shots=n).get("shots", [])

    def browser_editor(self) -> dict:
        from actuators import browser_linux as br
        return br.browser_editor_detect()

    def browser_questions(self) -> list:
        from actuators import browser_linux as br
        return br.browser_get_questions().get("questions", [])


# ══════════════════════════════════════════════════════════════════════
# READ
# ══════════════════════════════════════════════════════════════════════

def _merge_views(texts: list[str]) -> str:
    """Transcriptions of overlapping screens → one text (lines already seen are dropped)."""
    seen, out = set(), []
    for t in texts:
        for line in t.splitlines():
            key = re.sub(r"\W+", " ", line).strip().lower()
            if len(key) > 8 and key in seen:
                continue
            seen.add(key)
            out.append(line)
    return "\n".join(out).strip()


_TRANSCRIBE = ("This is one screen of what the user is working on. Transcribe EVERYTHING that belongs to the task "
               "or document in the focused window exactly — statement, text, code, formulas, sample inputs/outputs, "
               "error messages — and describe any figure precisely. Ignore menus, ads, the dock and other windows.")


def visual_pass(desk, browser: bool = False, max_views: int = MAX_VIEWS) -> tuple[str, int]:
    """Screenshot → VLM → scroll down, until a screen shows nothing new; then back where the user was.
    (text, screens read)."""
    if browser:
        shots = desk.browser_shots(max_views)       # scrolls the problem pane itself and restores it
    else:
        shots, last, scrolled = [], None, 0
        for _ in range(max_views):
            _check_cancel()
            shot = desk.screenshot()
            if not shot or shot.startswith("[-]"):
                break
            digest = hashlib.sha1(shot.encode()).hexdigest()
            if digest == last:
                break                                # the view didn't move: the end
            shots.append(shot)
            last = digest
            desk.scroll("down", 5)
            scrolled += 5
            time.sleep(0.4)
        if scrolled:
            desk.scroll("up", scrolled)              # put the view back
    texts = []
    for shot in shots:
        _check_cancel()
        t = desk.vlm(_TRANSCRIBE, shot)
        if t and not t.startswith("[-]"):
            texts.append(t)
    return _merge_views(texts), len(shots)


_GENERIC_HOST = {"www", "com", "org", "net", "web", "app", "open", "mail", "google", "in", "co", "io", "about", "blank"}


def named_tab(said: str, tabs: list[dict]) -> dict | None:
    """A tab (not the active one) whose site the user named: "whatsapp" → web.whatsapp.com."""
    from urllib.parse import urlparse
    words = set(re.findall(r"[a-z0-9]+", said.lower()))
    best, best_rank = None, -1
    for t in tabs:
        host = urlparse(t.get("url", "")).netloc.lower()
        names = {w for w in re.split(r"[.\-]", host) if len(w) > 3 and w not in _GENERIC_HOST}
        title = set(re.findall(r"[a-z0-9]+", re.sub(r"^\(\d+\)\s*", "", t.get("title", "")).lower()))
        if names & words or (len(title) <= 4 and title and title <= words):
            # two tabs of one site: the live one shows a count ("(21) WhatsApp") — the other is the idle copy
            # ("WhatsApp is open in another window"; it read 99 characters in the first live run)
            # ties: the active tab (already in front) wins
            rank = 2 * bool(re.match(r"^\(\d+\)", t.get("title", ""))) + bool(t.get("active"))
            if rank > best_rank:
                best, best_rank = t, rank
    return None if best is None or best.get("active") else best   # None: the active tab is the one they named


def counted(rows: str) -> str:
    """Numbers the model shouldn't have to count: rows marked with an "N unread/new/missed …" label.
    (The 9B, counting 199 rows itself, split 19 unread chats into a wrong "14 chats + 5 groups".)"""
    marked = []
    for line in rows.splitlines():
        m = re.search(r"\[([^\]]*)\]\s*$", line)
        if not m:
            continue
        nums = [(int(n), kind.lower()) for n, kind in re.findall(r"(\d+)\s+(unread|new|missed)\b", m.group(1), re.I)]
        if nums:
            name = line.split(" · ", 1)[0].strip()[:60]
            marked.append((name, nums))
    if not marked:
        return ""
    by_kind: dict[str, int] = {}
    for _, nums in marked:
        for n, kind in nums:
            by_kind[kind] = by_kind.get(kind, 0) + n
    totals = ", ".join(f"{v} {k}" for k, v in by_kind.items())
    listing = "; ".join(f"{name} ({', '.join(f'{n} {k}' for n, k in nums)})" for name, nums in marked[:60])
    return (f"[counted by code — use these numbers, don't recount] {len(marked)} rows are marked ({totals} in all): "
            f"{listing}")


def _window_text(r: dict) -> str:
    parts = r.get("parts") or []
    return "\n\n".join((f"[{p['role']}{' — focused' if p.get('focused') else ''}{' — editable' if p.get('editable') else ''}]\n"
                        + p["text"].strip()) for p in parts if p.get("text", "").strip())


def _mentioned_apps(said: str, windows: list[dict]) -> list[str]:
    out = []
    for rx, names in _MENTIONS:
        if rx.search(said):
            for w in windows:
                app = (w.get("app") or "").lower()
                titles = " ".join(w.get("windows") or []).lower()
                if any(n in app or n in titles for n in names) and w.get("app") not in out:
                    out.append(w["app"])
    return out


def read_context(desk, said: str) -> list[dict]:
    """The places the task can be about, each with its whole text: [{id, app, title, kind, text, focused,
    caret?, page?, editor?, views}]."""
    places = []
    # the app/site the user named ("my whatsapp") — opened first if it isn't open anywhere (an app, a tab, a site)
    from core.strategies import app_in
    target = app_in(said)
    if target and hasattr(desk, "ensure"):
        tabs = desk.browser_tabs()
        open_now = named_tab(said, tabs) or any(target.replace(" ", "") in (t.get("title", "") + t.get("url", "")).lower()
                                                .replace(" ", "") for t in tabs if t.get("active")) \
            or any(target in (w.get("app") or "").lower() for w in desk.windows())
        if not open_now:
            r = desk.ensure(target)
            print(f"[🖥️ TASK] {target} wasn't open: {r.get('said') or r.get('why')}")
            if r.get("login"):
                raise _Stop(r["why"])
    front = desk.front() or {}
    front_app = (front.get("app") or "").lower()
    # 1. the browser tab (its DOM has the whole statement, scrolled-off parts included) — the one the user names
    #    ("my whatsapp", "the interviewbit tab") when it isn't the active one
    page = desk.browser_page()
    if page is not None:
        named = named_tab(said, desk.browser_tabs())
        if named is not None:
            page = desk.browser_switch(named["index"]) or page
    if page:
        p = {"id": "browser", "app": "Brave", "title": page.get("title", ""), "url": page.get("url", ""),
             "kind": "browser", "text": page.get("text", ""), "page": page, "focused": "brave" in front_app,
             "views": 0}
        ed = desk.browser_editor()
        p["editor"] = ed if ed.get("success") else None
        p["tabs"] = desk.browser_tabs()       # the task may be in another tab than the active one
        rows = desk.browser_scrolled()        # lists that only render what's on screen: scroll through, read every row
        if rows.get("value"):
            p["rows"] = (counted(rows["value"]) + "\n\n"
                         f"[every row of the scrolling list, read by scrolling it through ({rows.get('views')} views"
                         f"{'' if rows.get('complete') else ', NOT to the end'})]\n" + rows["value"][:20000]).strip()
            p["views"] = rows.get("views", 0)
        if len(p["text"]) < 400 or (page.get("has_images") and _FIGURES.search(p["text"])):
            extra, n = visual_pass(desk, browser=True)
            page["extra"] = (page.get("extra") or "") + ("\n" + extra if extra else "")
            p["views"] = n
        places.append(p)
    _check_cancel()
    # 2. the focused window — unless it's the browser (read above) or DEMASCAS's own console
    if front_app and "brave" not in front_app:
        r = desk.read_window(None)
        text = _window_text(r) if r.get("found") else ""
        if not _CONSOLE.search(text[-6000:]):
            p = {"id": "focused", "app": front.get("app"), "title": front.get("window") or r.get("window") or "",
                 "kind": "window", "text": text, "focused": True, "views": 0}
            f = desk.focus()
            if f.get("found"):
                p["caret"] = {k: f.get(k) for k in ("role", "editable", "caret", "before", "after")}
            if len(text) < 200:                       # little readable through accessibility: look at it too
                seen, p["views"] = visual_pass(desk)
                if seen:
                    p["text"] = (text + "\n\n[seen on screen]\n" + seen).strip()
            places.append(p)
    # 3. the windows the user talked about ("the text editor I pasted it in")
    for i, app in enumerate(_mentioned_apps(said, desk.windows())):
        if any((p.get("app") or "").lower() == app.lower() for p in places):
            continue
        r = desk.read_window(app)
        text = _window_text(r) if r.get("found") else ""
        if text and not _CONSOLE.search(text[-6000:]):
            places.append({"id": f"window{i + 1}", "app": app, "title": r.get("window") or "", "kind": "window",
                           "text": text, "focused": False, "views": 0})
    return places


# ══════════════════════════════════════════════════════════════════════
# UNDERSTAND
# ══════════════════════════════════════════════════════════════════════

DELIVERABLES = ("code", "text", "answers", "explanation", "actions")

_UNDERSTAND_SYSTEM = """You turn a spoken request plus what is on the user's screen into a precise task. The user talks
to you by voice: the request may be cut off or refer to earlier turns ("now write the code for it") — use the earlier
turns to recover the full demand. Reply with ONE JSON object:
{"goal": "the user's demand in one complete sentence, merged with the earlier turns (what to produce AND where)",
 "source": ["ids of the places holding the material"],
 "asks": "what the material itself asks for — every requirement, constraint, input/output format and example",
 "deliverable": "code | text | answers | explanation | actions",
 "target": {"place": "place id, or none", "where": "cursor | editor | field:<name> | new_file | speak"},
 "language": "programming language when code (from the request, the page or the starter code), else empty",
 "problem": {"title": "", "statement": "", "input_format": "", "output_format": "", "constraints": "",
             "samples": [{"input": "", "output": ""}], "function_only": false},
 "steps": [{"title": "", "how": "", "kind": "ui | command | web | manual"}],
 "done_when": "a checkable sign that it's done",
 "incomplete": "what's missing from the material to do it (e.g. text cut off, a figure not described), else empty",
 "answer": "ONLY for explanation: the spoken answer from the material — first sentence = the answer itself (the
            numbers and names that answer it), then a blank line, then details"}
Leave out every field the deliverable doesn't need ("problem" only for code, "steps" only for actions, "answer" only
for explanation) — a short reply is a fast reply.
Rules: code for a programming problem → deliverable code, and fill "problem" (copy the samples exactly; function_only
when the starter code asks to complete a given function). Answers for a quiz/form on the page → answers. Writing
(an email reply, an essay, a message) put somewhere → text. A question about what's shown — explain, summarise,
what's wrong, and also CHECKING or COUNTING something ("any unread messages?", "who messaged me", "how many…", "what
does it say") — → explanation, where speak: answer it from the material, nothing needs operating. Only things to
operate (click, send, fill in, run, open, delete) → actions with steps.
"cursor" = where the user's caret is (a place marked with a caret). Only use place ids from the list."""


def _places_prompt(places: list[dict]) -> str:
    from actuators import assignment_agent as aa
    budget = _PLACE_CHARS // max(1, len(places))
    out = []
    for p in places:
        head = (f"[{p['id']}] {p['app']} — {p['title'][:120]}" + (" (FOCUSED)" if p.get("focused") else "")
                + (f" — has a code editor ({(p.get('editor') or {}).get('kind', '')})" if p.get("editor") else ""))
        if p.get("caret"):
            c = p["caret"]
            head += (f"\n  caret in a {'editable ' if c.get('editable') else ''}{c.get('role')}: "
                     f"…{(c.get('before') or '')[-120:]}⟨CARET⟩{(c.get('after') or '')[:80]}…")
        others = [t for t in p.get("tabs") or [] if not t.get("active")]
        if others:
            head += "\n  other tabs in this browser (use their id as source/target if the task is there): " + "; ".join(
                f"[tab:{t['index']}] {t['title'][:70]} — {t['url'][:80]}" for t in others[:15])
        body = aa._page_context(p["page"]) if p.get("page") else p["text"]
        if p.get("rows"):
            # the scrolled-through list first: it has every row; the page text only the ones that were on screen
            body = p["rows"] + "\n\n" + body
        out.append(head + "\n" + body[:budget])
    return "\n\n".join(out)


def understand(places: list[dict], said: str, history: list, prior: dict | None, ask) -> dict:
    earlier = "\n".join(f"- user: {u}\n  DEMASCAS: {r[:200]}" for u, r in history[-3:]) if history else "(none)"
    pri = ""
    if prior and prior.get("goal"):
        pri = (f"\nThe task in progress: {prior['goal']}\nIts last result: {prior.get('result', {}).get('summary', '')}\n"
               "The user is now changing or continuing THAT task — keep everything they didn't change.")
    know = ""
    try:      # know-how for this kind of task (core/skills.py): e.g. how to find an item in a long web list
        from core import skills
        sk = skills.block(skills.relevant(said), chars=900)
        if sk:
            know = f"\n\nSkills for this kind of task (follow them when you write steps):\n{sk}"
    except Exception:
        pass
    user = (f"The user just said: \"{said}\"\nEarlier turns:\n{earlier}{pri}{know}\n\nPlaces on the screen:\n"
            f"{_places_prompt(places) or '(nothing readable)'}")
    spec = _json_from(ask(_UNDERSTAND_SYSTEM, user, max_tokens=3000, temperature=0.1)) or {}
    return validate(spec, places, said)


def asked_for(steps: list, said: str) -> bool:
    """Steps that need no second yes: at most 3, the user asked to act ('click…', 'open…'), and code rates every
    step harmless (core/safety/guard.step_risk: nothing sent/submitted, deleted, irreversible or root)."""
    _ACT = (r"\b(click|press|tap|open|scroll|switch|select|choose|expand|collapse|run|play|pause|show|go to|zoom)\b(?!\s+(button|key|icon|tab)\b)")    # "the run button" names a thing
    if not steps or len(steps) > 3 or not re.search(_ACT, said, re.I):
        return False
    try:
        from core.safety.guard import step_risk
        return all(step_risk({"kind": s.get("kind") or "ui", "title": s.get("title", ""), "how": s.get("how", ""),
                              "command": s.get("command", "")})["risk"] in ("read", "undoable") for s in steps)
    except Exception:
        return False


def validate(spec: dict, places: list[dict], said: str) -> dict:
    """Code decides what the model can't be trusted with: ids exist, the deliverable is known, the target can take it."""
    ids = {p["id"] for p in places} | {f"tab:{t['index']}" for p in places for t in p.get("tabs") or []}
    spec["goal"] = (spec.get("goal") or said).strip()
    spec["source"] = [s for s in (spec.get("source") or []) if s in ids] or [p["id"] for p in places[:1]]
    d = spec.get("deliverable")
    if d not in DELIVERABLES:
        d = "explanation"
    # "check for unread messages" is a question, not something to operate: unless the user asked to act, answer it
    # ("open" only as a command — "which is open in Brave" describes where it is)
    _ACT = (r"\b(send|reply|click|press|fill|submit|post|delete|remove|type|paste|install|book|buy|forward|mark|"
            r"run|join|accept|decline|archive|mute|block)\b|\bopen (it|that|this|the|a|an|my|up)\b")
    if d == "actions" and not re.search(_ACT, said, re.I):
        d = "explanation"
    # the same for writing: "what message has Ishaan sent me" was "writing the text (round 1–3)", then typed at the
    # terminal. Text, code or filled-in answers only when the user asked for something to be made or done
    _MAKE = (r"\b(write|draft|compose|reply|respond|type|fill|solve|code|implement|program|answer (the|these|this|all|"
             r"each|it)|generate|create|translate|rewrite|fix|complete|finish|attempt|work on|help me (with|solve|do)|"
             r"put|insert|paste)\b|\bdo (it|this|that|the|my)\b|\bsolution\b")
    if d in ("text", "code", "answers") and not re.search(_MAKE, said, re.I):
        d = "explanation"
    spec["deliverable"] = d
    t = spec.get("target") if isinstance(spec.get("target"), dict) else {}
    where = t.get("where") or ("speak" if d == "explanation" else "cursor")
    place = t.get("place") if t.get("place") in ids else None
    by_id = {p["id"]: p for p in places}

    def takes(pid: str | None) -> bool:
        """Can this place receive what's delivered? (a page's editor/fields, or an editable caret — never a
        terminal prompt or a read-only view)"""
        if not pid:
            return False
        if pid.startswith("tab:"):
            return True                       # switched to and checked again after reading it
        p = by_id[pid]
        if p["id"] == "browser":
            return bool(p.get("editor")) or d in ("answers", "text")
        return bool((p.get("caret") or {}).get("editable"))

    if d in ("code", "text", "answers") and not takes(place):
        # unclear or impossible: the page's code editor for code, else an editable caret, else the browser
        tab_src = next((x for x in spec["source"] if x.startswith("tab:")), None)
        browser = next((p for p in places if p["id"] == "browser" and p.get("editor")), None)
        caret = next((p for p in places if (p.get("caret") or {}).get("editable")), None)
        pick = ((browser["id"] if browser else tab_src) if d == "code" else None) or (caret or {}).get("id") \
            or tab_src or ("browser" if "browser" in by_id else None)
        place = pick
    if d == "explanation":
        where = "speak"
    spec["target"] = {"place": place, "where": where}
    spec["problem"] = spec.get("problem") if isinstance(spec.get("problem"), dict) else {}
    spec["steps"] = [s for s in (spec.get("steps") or []) if isinstance(s, dict) and s.get("title")]
    spec["incomplete"] = (spec.get("incomplete") or "").strip()
    spec["language"] = (spec.get("language") or "").strip()
    return spec


# ══════════════════════════════════════════════════════════════════════
# DO + VERIFY
# ══════════════════════════════════════════════════════════════════════

def _material(spec: dict, places: list[dict]) -> str:
    return _places_prompt([p for p in places if p["id"] in spec["source"]] or places)


def _judge(spec: dict, output: str, ask, material: str = "") -> tuple[bool, str]:
    """Is the result what was asked — and, for answers about the screen, backed by what's on it? The judge sees the
    material too (without it, it called an answer naming the user's real chats "hallucinated")."""
    j = _json_from(ask("You check work against what the user asked and the material it was made from. Facts in the "
                       "result (names, numbers, times) must appear in the material. Reply with one JSON object "
                       "{\"ok\": true|false, \"missing\": \"in one short sentence: what's wrong or missing, else empty\"}.",
                       f"The user asked: {spec['goal']}\nThe material required: {spec.get('asks', '')[:3000]}\n"
                       f"Done when: {spec.get('done_when', '')}\n\nThe material (from the screen):\n{material[:20000]}\n\n"
                       f"The result:\n{output[:6000]}",
                       max_tokens=400, temperature=0.0)) or {}
    why = (j.get("missing") or "").strip()
    if not j.get("ok") and not why:
        return True, ""          # a "no" without a reason is noise (a parse slip), not a finding
    why = re.split(r"(?<=[.!?])\s", why, maxsplit=1)[0]          # one sentence, never cut mid-word
    if len(why) > 180:
        why = why[:180].rsplit(" ", 1)[0] + "…"
    return bool(j.get("ok")), why


def grounded(answer: str, material: str) -> tuple[bool, str]:
    """Code's fact check for an answer about the screen: every number and name in the spoken part must be on the
    screen (core/research.py's key_facts — the same rule web answers pass). The 9B judge contradicted itself here."""
    from core.research import _words, key_facts
    src_words = _words(material)
    src = " " + " ".join(src_words) + " "
    vocab = set(src_words)
    first = re.split(r"\n\s*\n", answer.strip(), maxsplit=1)[0]
    # a capital at the start of a sentence isn't a name ("No programming problems…", "You have…")
    starts = {m.lower() for m in re.findall(r"(?:^|[.!?]\s+|\n)[\"'(]*([A-Z][a-z]+)\b", first)}

    def on_screen(fact: str) -> bool:
        parts = _words(fact)
        if f" {' '.join(parts)} " in src:
            return True
        if any(ch.isdigit() for ch in fact):
            return False                                    # numbers must be there exactly
        if fact in starts:
            return True
        if len(parts) > 1 and "-" in fact and parts[0] in vocab:
            return True                                     # "leetcode-related": the name in it is on the screen
        # the page abbreviates it: "Med." → medium, "Diff." → difficulty
        return len(parts) == 1 and any(len(w) >= 3 and parts[0].startswith(w) and len(w) >= 0.35 * len(parts[0])
                                       for w in vocab)

    missing = sorted(f for f in key_facts(first) if not on_screen(f))
    return (not missing, f"these aren't on the screen: {', '.join(missing[:6])}" if missing else "")


def _generate(spec: dict, places: list[dict], ask, feedback: str = "", prev: str = "") -> str:
    kind = spec["deliverable"]
    if kind == "code":
        lang = spec.get("language") or "the language the material uses"
        system = ("You are an expert programmer. Solve exactly what is asked, handling edge cases and the constraints. "
                  "Reply with exactly one fenced code block and nothing else.")
        what = f"Write the code in {lang}."
    elif kind == "explanation":
        system = ("You answer questions about what's on the user's screen, accurately, only from the material. Your "
                  "FIRST sentence is the answer itself — the numbers and names that answer the question (e.g. \"You "
                  "have 19 unread chats; the newest are from A, B and C.\") — never a description of what you did. "
                  "Use numbers marked 'counted by code' as they are. Then a blank line, then the details.")
        what = "Answer the user."
    else:
        system = ("You write exactly the text the user asked for, ready to be put in place as it is — no preamble, no "
                  "quotes around it, no notes.")
        what = "Write it."
    user = (f"The user asked: {spec['goal']}\nWhat the material asks: {spec.get('asks', '')}\n\n"
            f"The material:\n{_material(spec, places)}\n\n{what}")
    if feedback:
        user += f"\n\nYour previous attempt was not right: {feedback}\nPrevious attempt:\n{prev[:6000]}\nFix it."
    out = ask(system, user, max_tokens=4000, temperature=0.2)
    if kind == "code":
        blocks = re.findall(r"```[\w+#-]*\n(.*?)```", out, re.S)
        out = (max(blocks, key=len) if blocks else out).strip("\n") + "\n"
    return out.strip("\n") + ("\n" if kind == "code" else "")


def _landmarks(text: str) -> list[str]:
    lines = [l.strip() for l in text.splitlines() if len(l.strip()) > 6]
    return [lines[0], lines[-1]] if lines else []


def _inserted(desk, text: str) -> bool:
    after = desk.focus()
    seen = (after.get("before") or "") + (after.get("after") or "")
    r = desk.read_window(None)
    seen += _window_text(r) if r.get("found") else ""
    norm = lambda s: re.sub(r"\s+", " ", s)
    return all(norm(m) in norm(seen) for m in _landmarks(text))


def put_at_caret(desk, text: str, target: dict) -> tuple[bool, str]:
    """Insert at the caret (AT-SPI), else paste through the clipboard (the user's clipboard is put back).
    Never into a terminal: pasted code would run."""
    if (target.get("caret") or {}).get("role") == "terminal":
        return False, "the cursor is in a terminal — typing code there would run it"
    r = desk.insert(text)
    if r.get("ok") and _inserted(desk, text):
        return True, "inserted at the cursor"
    old = desk.clipboard_get()
    if not desk.clipboard_set(text):
        return False, r.get("why") or "couldn't insert or use the clipboard"
    desk.keys("ctrl+v")
    time.sleep(0.6)
    ok = _inserted(desk, text)
    if old is not None:
        desk.clipboard_set(old)
    return ok, "pasted at the cursor" if ok else "the text didn't show up where the cursor was"


def _answers_dir() -> str:
    d = os.environ.get("DEMASCAS_SPECIALIST_OUT") or os.path.expanduser("~/Documents/DEMASCAS")
    d = os.path.join(d, "Answers")
    os.makedirs(d, exist_ok=True)
    return d


def _save_answer(spec: dict, text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", spec["goal"].lower())[:50].strip("-") or "answer"
    path = os.path.join(_answers_dir(), f"{slug}-{time.strftime('%Y%m%d-%H%M')}.md")
    with open(path, "w") as f:
        f.write(f"# {spec['goal']}\n\n{text}\n")
    try:
        from core.safety import records
        records.file_created(path, origin="screen_task")
    except Exception:
        pass
    return path


def _spoken(text: str, n: int = 2, limit: int = 400) -> str:
    """The first sentences of the first paragraph, whole (never cut mid-word)."""
    plain = re.sub(r"```.*?```", "", text, flags=re.S)
    plain = re.sub(r"[#*_`>|]", "", plain).strip()
    first = re.split(r"\n\s*\n", plain, maxsplit=1)[0].replace("\n", " ")
    out = ""
    for sent in re.split(r"(?<=[.!?])\s+", first)[:n]:
        if out and len(out) + len(sent) > limit:
            break
        out = f"{out} {sent}".strip()
    return out[:limit]


def do(spec: dict, places: list[dict], desk, ask, st: dict) -> dict:
    """Run the deliverable and verify it. → {"state": done|draft|failed|awaiting_submit|awaiting_approval, "summary"}."""
    from actuators import assignment_agent as aa
    by_id = {p["id"]: p for p in places}
    target = by_id.get(spec["target"]["place"] or "", {})
    kind = spec["deliverable"]

    # code for a page with a code editor: assignment mode's coder (sample tests, the site's Run, ask before submit)
    if kind == "code" and target.get("id") == "browser" and target.get("editor"):
        mine = spec["source"] != ["browser"] and spec.get("problem", {}).get("statement")
        _save(st, stage="solving", detail="writing the solution into the page's editor")
        aa._do_coding(target["page"], spec["goal"] + (f" (language: {spec['language']})" if spec["language"] else ""),
                      target["editor"], spec=spec["problem"] if mine else None)
        job = aa._job
        state = {"awaiting_submit": "awaiting_submit", "done": "draft"}.get(job.get("state"), job.get("state", "draft"))
        return {"state": state, "summary": f"{job.get('title', '')}: {job.get('detail', '')}", "spoken_by": "assignment"}
    if kind == "answers" and target.get("id") == "browser":
        questions = desk.browser_questions()
        if questions:
            _save(st, stage="solving", detail=f"answering {len(questions)} question(s) on the page")
            aa._do_quiz(target["page"], spec["goal"], questions)
            return {"state": aa._job.get("state", "draft"), "summary": aa._job.get("detail", ""),
                    "spoken_by": "assignment"}
        kind = "text"

    if kind == "actions":
        steps = spec["steps"] or [{"title": spec["goal"], "how": spec.get("asks", ""), "kind": "ui"}]
        for s in steps:      # every step carries the goal: the tool loop running it never sees only its title
            s["how"] = (s.get("how") or "") + f" (part of: {spec['goal']})"
        spec["steps"] = steps
        names = "; ".join(f"{i}, {s['title']}" for i, s in enumerate(steps[:6], 1))
        if asked_for(steps, said=st.get("instructions", "")):
            # "click on the run button" → "I'll do 1 step: Click Run. Shall I go ahead?" asked for what was just said.
            # A short, harmless set of steps the user asked for runs at once (the daemon answers its own question)
            _remember_steps(st, spec)
            _say(f"Doing it: {names}.", pending_tool="screen_task_steps",
                 pending_args={"task_id": st["id"], "approved_by_request": True, "at": int(time.time())})
            return {"state": "running", "summary": f"{len(steps)} steps the user asked for", "spoken_by": "task"}
        _remember_steps(st, spec)
        _say(f"I've read it. To {spec['goal'].rstrip('.')}, I'll do {len(steps)} step"
                           f"{'s' if len(steps) != 1 else ''}: {names}. Shall I go ahead?",
                           pending_tool="screen_task_steps", pending_args={"task_id": st["id"]})
        return {"state": "awaiting_approval", "summary": f"{len(steps)} steps waiting for a yes", "spoken_by": "task"}

    # code / text / explanation: write it, check it, put it in place, check again
    if kind == "explanation" or spec["target"]["where"] in ("speak", "new_file") or not target:
        kind_word = "answer" if kind == "explanation" else kind
        out, feedback = "", ""
        # a question was answered in the understanding call already: checked like any answer, and only a failed
        # check costs another call (two calls per question took ~25 s of a 46 s screen question)
        pre = str(spec.get("answer") or "").strip() if kind == "explanation" else ""
        for rnd in range(1, (2 if kind == "explanation" else MAX_ROUNDS) + 1):   # answers: 1 fix round is enough
            _check_cancel()
            if rnd == 1 and pre:
                out = pre
            else:
                _save(st, stage="solving", detail=f"writing the {kind_word} (round {rnd})")
                out = _generate(spec, places, ask, feedback, out)
            if kind == "explanation":
                ok, feedback = grounded(out, _material(spec, places))
            else:
                ok, feedback = _judge(spec, out, ask, _material(spec, places))
            if ok:
                break
        path = _save_answer(spec, out)
        say = _spoken(out) if kind == "explanation" else f"I wrote the {kind_word}."
        # it was meant to go somewhere (the cursor, an editor) but nothing there can take it
        nowhere = kind != "explanation" and spec["target"]["where"] not in ("speak", "new_file") and not target
        if nowhere:
            term = any((p.get("caret") or {}).get("role") == "terminal" for p in places)
            say += (" Your cursor is in a terminal, and typing code there would run it, so I didn't put it there."
                    if term else " I couldn't find an editable place to put it.")
        if not ok and feedback:
            unsure = feedback.split(": ", 1)[-1].rstrip(".…")
            say += f" I couldn't find {unsure} on the screen, so check that part."
        _say(f"{say} The full {kind_word} is saved. Want me to open it?",
                           pending_tool="open_file", pending_args={"file_path": path})
        return {"state": "done" if ok and not nowhere else "draft", "summary": _spoken(out, 1), "file": path,
                "spoken_by": "task", "text": out}

    out, feedback, why = "", "", ""
    for rnd in range(1, MAX_ROUNDS + 1):
        _check_cancel()
        _save(st, stage="solving", detail=f"writing the {kind} (round {rnd})")
        out = _generate(spec, places, ask, feedback, out)
        samples = spec.get("problem", {}).get("samples") or []
        if kind == "code" and samples and not spec.get("problem", {}).get("function_only"):
            lang = aa._detect_language(spec.get("language", ""), out)
            ok_s, report = aa._run_samples(out, lang, samples)
            if ok_s is False:
                feedback = report
                continue
        ok, feedback = _judge(spec, out, ask, _material(spec, places))
        if ok:
            break
    else:
        ok = False
    _save(st, stage="writing", detail=f"putting it {spec['target']['where']} in {target.get('app', 'the window')}")
    placed, why = put_at_caret(desk, out, target)
    if not placed:
        path = _save_answer(spec, out)
        _say(f"I wrote it but couldn't put it there: {why}. It's saved — want me to open it?",
                           pending_tool="open_file", pending_args={"file_path": path})
        return {"state": "draft", "summary": why, "file": path, "spoken_by": "task"}
    verdict = "" if ok else f" It may not be fully right yet: {feedback}."
    _say(f"Done — the {kind} is in {target.get('app', 'place')} where your cursor was.{verdict}")
    return {"state": "done" if ok else "draft", "summary": f"{kind} {why}", "spoken_by": "task"}


# ══════════════════════════════════════════════════════════════════════
# Job
# ══════════════════════════════════════════════════════════════════════

def run_task(said: str, history: list, desk=None, ask=None, prior: dict | None = None, slot: bool = True,
             deliverable: str | None = None) -> dict:
    """The whole job, synchronously (tests call this with fakes; do_screen_task runs it in a thread)."""
    from actuators import assignment_agent as aa
    from core.specialists.slot import Cancelled as SlotCancelled   # "stop thinking" while the model was answering
    desk = desk or Desktop()
    st = {"id": uuid.uuid4().hex[:8], "instructions": said, "history": history[-3:], "goal": "",
          "started": time.time(), "state": "running", "prior": (prior or {}).get("goal", "")}
    _save(st, stage="reading", detail="reading the screen")
    took = False
    try:
        places = read_context(desk, said + " " + " ".join(u for u, _ in history[-3:]) + " " + st["prior"])
        _check_cancel()
        if not places:
            raise _Stop("I couldn't read anything on the screen.")
        _save(st, places=[{k: p.get(k) for k in ("id", "app", "title", "views")} | {"chars": len(p.get("text", ""))}
                          for p in places], stage="understanding", detail="working out what you want")
        if ask is None:
            from core import task_brain
            ask = task_brain.shared_ask()     # inside a plan: the planner already has the 9B
            if ask is None:
                if slot:
                    aa._take_slot("mid")      # understanding / answers: the 9B; code moves to the coder below
                    took = True
                    if aa._lease["now"] is not None:
                        aa._lease["now"].progress = f"reading your screen for: {said[:70]}"
                ask = aa._ask
        spec = understand(places, said, history, prior, ask)
        tab = next((x for x in spec["source"] + [spec["target"]["place"] or ""] if x.startswith("tab:")), None)
        if tab:
            # the task is in another tab: bring it to the front, read it, and work it out again from there
            _save(st, stage="reading", detail=f"switching to the tab with the task ({tab})")
            page = desk.browser_switch(int(tab.split(":")[1]))
            browser = next((p for p in places if p["id"] == "browser"), None)
            if page and browser:
                rows = desk.browser_scrolled()
                browser.pop("rows", None)
                if rows.get("value"):
                    browser["rows"] = (counted(rows["value"]) + "\n\n[every row of the scrolling list]\n"
                                       + rows["value"][:20000]).strip()
                ed = desk.browser_editor()
                browser.update(title=page.get("title", ""), url=page.get("url", ""), text=page.get("text", ""),
                               page=page, editor=ed if ed.get("success") else None, tabs=desk.browser_tabs())
                spec = understand(places, said, history, prior, ask)
                spec["source"] = [x if not x.startswith("tab:") else "browser" for x in spec["source"]]
                if (spec["target"]["place"] or "").startswith("tab:"):
                    spec["target"]["place"] = "browser"
        if spec["incomplete"]:
            # something's missing from what was read: look again (screenshots, scrolled) before solving
            _save(st, stage="reading", detail=f"looking again: {spec['incomplete'][:80]}")
            for p in places:
                if p["id"] in spec["source"]:
                    extra, n = visual_pass(desk, browser=p["id"] == "browser")
                    if extra:
                        if p.get("page"):
                            p["page"]["extra"] = (p["page"].get("extra") or "") + "\n" + extra
                        else:
                            p["text"] += "\n\n[seen on screen]\n" + extra
                        p["views"] = p.get("views", 0) + n
            spec = understand(places, said, history, prior, ask)
        if deliverable:
            spec["deliverable"] = deliverable
            spec["target"] = {"place": None, "where": "speak"} if deliverable == "explanation" else spec["target"]
        if took and spec["deliverable"] == "code":
            aa._use_coder()
        _save(st, goal=spec["goal"], spec={k: v for k, v in spec.items() if k != "problem"} | {"problem": spec["problem"]},
              stage="solving", detail=spec["goal"][:120])
        result = do(spec, places, desk, ask, st)
        _save(st, state=result["state"], result=result, stage=result["state"], detail=result.get("summary", ""))
        return st
    except (_Cancelled, aa._Cancelled, SlotCancelled):
        _save(st, state="cancelled", stage="cancelled", detail="stopped by the user")
        _say("Stopped the task.")
    except (_Stop, aa._Stop) as e:
        _save(st, state="failed", stage="failed", detail=str(e))
        _say(str(e))
    except Exception as e:
        import traceback
        traceback.print_exc()
        _save(st, state="failed", stage="failed", detail=f"{type(e).__name__}: {e}")
        _say("Something went wrong while doing that task.")
    finally:
        if took:
            aa._give_slot_back()
    return st


def _start(said: str, history: list, prior: dict | None) -> str:
    global _thread
    if os.environ.get("DEMASCAS_NO_UI") == "1":
        return "[-] Screen tasks are off in test mode (DEMASCAS_NO_UI)."
    if _thread is not None and _thread.is_alive():
        return "I'm still on the last task. Say 'stop the task' to stop it."
    _cancel.clear()
    from actuators import assignment_agent as aa
    aa._cancel.clear()
    _thread = threading.Thread(target=run_task, args=(said, history), kwargs={"prior": prior},
                               name="screen-task", daemon=True)
    _thread.start()
    return "On it. Reading the screen now."


def _history(context) -> list:
    """The daemon sends the last exchanges as [[user, reply], …] (or a JSON string of that)."""
    if isinstance(context, str):
        try:
            context = json.loads(context) if context.strip() else []
        except ValueError:
            context = [[context, ""]]
    return [(str(u), str(r)) for u, r in (c if isinstance(c, (list, tuple)) and len(c) == 2 else (c, "")
                                          for c in context or [])]


# ── tools ──────────────────────────────────────────────────────────────

def do_screen_task(instructions: str, context=None) -> str:
    """Read the screen (whole content, scrolled), understand what the user wants, do it, verify it."""
    return _start(instructions, _history(context), None)


def task_followup(text: str, context=None) -> str:
    """A change or next step for the task in progress ("use Python instead", "now run it")."""
    st = load_state()
    if not st.get("goal") or time.time() - st.get("updated", 0) > 3600:
        return _start(text, _history(context), None)
    return _start(text, _history(context), {"goal": st["goal"], "result": st.get("result") or {}})


def screen_task_status() -> str:
    """What the current screen task is doing, or how it ended."""
    st = load_state()
    if not st:
        return "There's no task."
    goal = st.get("goal") or st.get("instructions", "")
    running = _thread is not None and _thread.is_alive()
    if running:
        return f"I'm {st.get('stage', 'working')}: {st.get('detail', '')}. The goal: {goal}."
    words = {"done": "Done", "draft": "I left a draft", "failed": "It failed", "cancelled": "It was stopped",
             "awaiting_submit": "It's ready and waiting for you to say submit",
             "awaiting_approval": "It's waiting for your yes"}
    return f"{words.get(st.get('state'), st.get('state', ''))}: {st.get('detail', '')}. The goal was: {goal}."


def cancel_screen_task() -> str:
    from actuators import assignment_agent as aa
    if _thread is None or not _thread.is_alive():
        return "There's no task running."
    _cancel.set()
    aa._cancel.set()
    return "Stopping the task."


def continue_screen_task() -> str:
    """Run the last task again from its goal (after a restart or a failure)."""
    st = load_state()
    if not st.get("instructions"):
        return "There's no task to continue."
    return _start(st["instructions"], [tuple(h) for h in st.get("history") or []],
                  {"goal": st.get("goal", ""), "result": st.get("result") or {}})


def answer_from_screen(question: str, name: str = "") -> str:
    """Read it all (open `name` first if needed) and answer `question` from what's there — synchronously, for plans."""
    if os.environ.get("DEMASCAS_NO_UI") == "1":
        return "[-] Screen reading is off in test mode (DEMASCAS_NO_UI)."
    said = question if not name or name.lower() in question.lower() else f"{question} (in {name})"
    _sayer.collect = heard = []
    try:
        st = run_task(said, [], deliverable="explanation")
    finally:
        _sayer.collect = None
    res = st.get("result") or {}
    if st.get("state") in ("failed", "cancelled"):
        return "[-] " + (st.get("detail") or "I couldn't read it.")
    text = res.get("text") or " ".join(heard)
    return (text or "[-] Nothing came out of reading the screen.")[:3500]


_waiting_steps: dict = {}      # task id → (time, steps, goal): a newer task mustn't lose an older one's steps


def _remember_steps(st: dict, spec: dict) -> None:
    now = time.time()
    for k in [k for k, v in _waiting_steps.items() if now - v[0] > 900]:
        _waiting_steps.pop(k, None)
    _waiting_steps[st["id"]] = (now, spec["steps"], spec.get("goal", ""))


def screen_task_steps(task_id: str = "", approved_by_request: bool = False, at: int = 0) -> str:
    """The steps of an `actions` task the user said yes to — the daemon runs them as a plan."""
    st = load_state()
    steps = (st.get("spec") or {}).get("steps") or []
    if task_id and st.get("id") != task_id:
        # another screen task started meanwhile ("That task has no steps waiting", 2026-11-25): its own steps
        _, steps, goal = _waiting_steps.get(task_id, (0, [], ""))
        if steps:
            return json.dumps({"task_id": task_id, "task": goal, "steps": steps,
                               "message": f"{len(steps)} steps for: {goal}"})
    if not steps:
        return "[-] That task has no steps waiting."
    _save(st, state="running", stage="acting", detail=f"{len(steps)} steps")
    return json.dumps({"task_id": st["id"], "task": st.get("goal", ""), "steps": steps,
                       "message": f"{len(steps)} steps for: {st.get('goal', '')}"})
