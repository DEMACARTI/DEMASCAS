"""
DEMASCAS — core/locate.py
"Where does WhatsApp live on this computer?" — and open it there.

  locate(name)       the cheapest place that has it, in this order:
                       1. open already: a window (app or title) or a Brave tab (the live one of duplicates)
                       2. installed: a .desktop entry (system, user, flatpak, snap — also Brave web apps)
                       3. a web app: the built-in table, else the user's own Brave history, else a web search
                     → {"kind": window|tab|app|webapp, "name", "how", "where": {...}}  or {"kind": None, "why"}
  ensure_open(name)  locate, then open it the found way and wait until it's ready: the window is in front, or the
                     page has loaded and its text stopped changing. A page that only asks to log in / scan a QR code
                     is reported as such — reading it would give an empty answer.

The observer's history decides between two ways to reach the same thing (the app vs the website): the one the user
actually uses wins.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import tempfile
import time
from urllib.parse import urlparse

# Web apps people mean by name (the official addresses)
WEB_APPS = {
    "whatsapp": "https://web.whatsapp.com/", "gmail": "https://mail.google.com/", "google mail": "https://mail.google.com/",
    "telegram": "https://web.telegram.org/", "discord": "https://discord.com/app", "slack": "https://app.slack.com/",
    "spotify": "https://open.spotify.com/", "youtube music": "https://music.youtube.com/",
    "youtube": "https://www.youtube.com/", "notion": "https://www.notion.so/", "teams": "https://teams.microsoft.com/",
    "microsoft teams": "https://teams.microsoft.com/", "outlook": "https://outlook.live.com/mail/",
    "instagram": "https://www.instagram.com/direct/inbox/", "messenger": "https://www.messenger.com/",
    "linkedin": "https://www.linkedin.com/messaging/", "chatgpt": "https://chatgpt.com/", "claude": "https://claude.ai/",
    "gemini": "https://gemini.google.com/", "google calendar": "https://calendar.google.com/",
    "calendar": "https://calendar.google.com/", "google drive": "https://drive.google.com/",
    "drive": "https://drive.google.com/", "google docs": "https://docs.google.com/", "github": "https://github.com/",
    "x": "https://x.com/", "twitter": "https://x.com/", "reddit": "https://www.reddit.com/",
    "netflix": "https://www.netflix.com/", "amazon": "https://www.amazon.in/", "zoom": "https://app.zoom.us/",
    "google meet": "https://meet.google.com/", "meet": "https://meet.google.com/", "canva": "https://www.canva.com/",
    "figma": "https://www.figma.com/", "leetcode": "https://leetcode.com/", "interviewbit": "https://www.interviewbit.com/",
}
_LOGIN = re.compile(r"\b(scan (the|this) qr code|use whatsapp on your computer|link (a|with) (phone|device)|"
                    r"sign in to continue|log ?in to continue|sign in with google|enter your password|"
                    r"choose an account|create (an )?account|forgot password)\b", re.I)
_GENERIC = {"www", "com", "org", "net", "web", "app", "open", "in", "co", "io", "about", "blank", "the"}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def _host_words(url: str) -> set[str]:
    host = urlparse(url).netloc.lower()
    return {w for w in re.split(r"[.\-]", host) if len(w) > 1 and w not in _GENERIC}


_FILLER = {"the", "my", "a", "an", "tab", "tabs", "website", "site", "web", "app", "application", "page", "window",
           "in", "on", "of", "brave", "browser", "opened", "open", "that", "this", "dot", "com"}


def clean_name(name: str) -> str:
    """What the user calls it, without the wrapping: "https://leetcode.com" → "leetcode", "the LeetCode tab" →
    "leetcode" (2026-11-25: both were "not open, installed, or a website" while the tab was open)."""
    raw = (name or "").strip()
    if re.match(r"^(https?://)?[\w-]+(\.[\w-]+)+(/\S*)?$", raw):          # a URL or a bare domain
        host = urlparse(raw if "://" in raw else "https://" + raw).netloc.lower()
        words = [w for w in re.split(r"[.\-]", host) if len(w) > 1 and w not in _GENERIC]
        if words:
            return " ".join(words)
    words = [w for w in _norm(raw).split() if w not in _FILLER]
    return " ".join(words) or _norm(raw)


def _names(name: str) -> set[str]:
    n = _norm(clean_name(name))
    return {n, n.replace(" ", "")} - {""}


def sound_key(word: str) -> str:
    """How a word sounds, roughly (consonant skeleton): "leadcode" and "leetcode" → "ltkt", "whatsup" and "whatsapp"
    → "wtsp", but "notion" ≠ "motion", "slack" ≠ "stack". Speech-to-text mishears by sound, so a misheard name is
    matched by sound — spelling similarity can't tell "lead code" (0.75) from "notion"/"motion" (0.83)."""
    w = re.sub(r"[^a-z]", "", (word or "").lower())
    if not w:
        return ""
    for a, b in (("ph", "f"), ("ch", "%"), ("sh", "%"), ("ck", "k"), ("qu", "k"), ("th", "t"), ("x", "ks")):
        w = w.replace(a, b)
    w = re.sub(r"c(?=[eiy])", "s", w).translate(str.maketrans("cqzdbvg", "kkstpfk"))
    key = w[0] + re.sub(r"[aeiouyhw]", "", w[1:])
    return re.sub(r"(.)\1+", r"\1", key)


def _similar(a: str, b: str) -> float:
    import difflib
    return difflib.SequenceMatcher(None, a, b).ratio()


def _mentions(name: str, *texts: str, fuzzy: bool = False) -> bool:
    """Does any of these texts name it? Word-wise ("x" doesn't match every title with an x in it), and a mishearing
    of a long enough name still matches ("lead code" → LeetCode: speech-to-text writes what it heard)."""
    targets = _names(name)
    compact = max(targets, key=len, default="").replace(" ", "")
    for t in texts:
        nt = _norm(t)
        words = nt.split()
        if any((" " in n and f" {n} " in f" {nt} ") or n in set(words) for n in targets):
            return True
        if fuzzy and len(compact) >= 5:
            joined = words + [a + b for a, b in zip(words, words[1:])]
            key = sound_key(compact)
            if any(len(key) >= 3 and sound_key(w) == key and _similar(w, compact) >= 0.6 for w in joined):
                return True
    return False


# ══════════════════════════════════════════════════════════════════════
# The real desktop (tests pass a fake with the same methods)
# ══════════════════════════════════════════════════════════════════════

class Desk:
    def windows(self) -> list[dict]:
        from sensors.desktop_bridge import bridge
        try:
            return bridge("windows") or []
        except Exception:
            return []

    def tabs(self) -> list[dict]:
        try:
            from actuators.screen_task import Desktop
            return Desktop().browser_tabs()
        except Exception:
            return []

    def browser_ready(self) -> bool:
        try:
            from actuators import assignment_agent as aa
            return aa._cdp_reachable()
        except Exception:
            return False

    def installed(self, name: str) -> dict | None:
        from actuators import system_control_linux as s
        app = s._match_app(name, s._installed_apps())
        return {"name": app["Name"], "id": app["_id"], "exec": app.get("Exec", "")} if app else None

    def history(self, name: str) -> str | None:
        return brave_history_url(name)

    def search(self, name: str) -> str | None:
        try:
            from core import research
            res = research.search(f"{name} official website", kind="general")
            for r in (res.get("results") if isinstance(res, dict) else res) or []:
                url = r.get("url", "")
                # only the thing's own site ("notion.so" for notion) — a page ABOUT it (Wikipedia) isn't where it lives
                if url and _mentions(name, " ".join(_host_words(url))):
                    u = urlparse(url)
                    return f"{u.scheme}://{u.netloc}/"
        except Exception:
            pass
        return None

    def used(self, app_or_host: str) -> float:
        """Seconds the user spent in it over the last 30 days (observer)."""
        try:
            from core.utils import data_dir
            db = sqlite3.connect(f"file:{os.path.join(data_dir(), 'activity.db')}?mode=ro", uri=True, timeout=2)
            q = f"%{app_or_host.lower()}%"
            row = db.execute("SELECT SUM(ts_end - ts_start) FROM events WHERE ts_start > ? AND "
                             "(lower(app) LIKE ? OR lower(title) LIKE ? OR lower(detail) LIKE ?)",
                             (time.time() - 30 * 86400, q, q, q)).fetchone()
            db.close()
            return float(row[0] or 0)
        except Exception:
            return 0.0

    def open_app(self, name: str) -> str:
        from actuators import system_control_linux as s
        return s.open_application(name)

    def switch_tab(self, index: int) -> bool:
        from actuators import browser_linux as br
        return bool(br.browser_switch_to_tab(index).get("success"))

    def new_tab(self, url: str) -> bool:
        from actuators import browser_linux as br
        from actuators import assignment_agent as aa
        try:
            aa._attach_users_browser()
        except Exception:
            pass
        return bool(br.browser_navigate(url).get("success"))

    def page_text(self) -> str:
        from actuators import browser_linux as br
        r = br.browser_read_assignment(max_chars=8000)
        return r.get("text", "") if r.get("success") else ""

    def front(self) -> dict:
        from actuators import system_control_linux as s
        return s._front()

    def sleep(self, s: float) -> None:
        time.sleep(s)


def brave_history_url(name: str) -> str | None:
    """The most-visited address in the user's Brave history whose title or host names it (read from a copy — Brave
    keeps the file locked)."""
    src = os.path.expanduser("~/.config/BraveSoftware/Brave-Browser/Default/History")
    if not os.path.exists(src):
        return None
    tmp = tempfile.mktemp(suffix=".sqlite")
    try:
        shutil.copy2(src, tmp)
        db = sqlite3.connect(tmp)
        n = _norm(name)
        rows = db.execute("SELECT url, title, visit_count FROM urls WHERE lower(title) LIKE ? OR lower(url) LIKE ? "
                          "ORDER BY visit_count DESC LIMIT 20", (f"%{n}%", f"%{n.replace(' ', '')}%")).fetchall()
        db.close()
        for url, title, _ in rows:
            # the site itself must be named after it: a Google search titled "vlc - Google Search" isn't VLC
            if url.startswith("http") and _mentions(name, " ".join(_host_words(url))):
                u = urlparse(url)
                return f"{u.scheme}://{u.netloc}/"
    except Exception:
        return None
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    return None


# ══════════════════════════════════════════════════════════════════════
# locate / ensure_open
# ══════════════════════════════════════════════════════════════════════

_BROWSER_APP = re.compile(r"brave|chrom|firefox|edge|opera|vivaldi|librewolf|epiphany|web browser", re.I)


def _live_rank(t: dict, name: str = "") -> int:
    """Of several tabs for one thing: the one whose ADDRESS is the site (not a blank pop-up that only has the name in
    its title — "Spotify MiniPlayer | about:blank"), then the live one with a count ("(21) WhatsApp"), then the
    active one."""
    url = t.get("url", "")
    on_site = bool(name) and _mentions(name, " ".join(_host_words(url)))
    blank = not url.startswith("http")
    return 8 * on_site - 8 * blank + 2 * bool(re.match(r"^\(\d+\)", t.get("title", ""))) + bool(t.get("active"))


def locate(name: str, desk: Desk | None = None) -> dict:
    desk = desk or Desk()
    said = name.strip()
    name = clean_name(said)
    if not name:
        return {"kind": None, "why": "nothing to look for"}
    key = _norm(name)
    web = WEB_APPS.get(key)
    # 1. open already — a window, or a tab of the browser. Exact names first; only if nothing matches, names that
    # SOUND the same (a misheard "lead code" is the LeetCode tab)
    windows, all_tabs = desk.windows(), desk.tabs()
    for fuzzy in (False, True):
        for w in windows:
            app = w.get("app") or ""
            if app.lower() in ("gnome-shell", "gjs"):
                continue
            titles = w.get("windows") or []
            # a browser's window title names whatever tab is in front — that's the tab check's job below
            if not _BROWSER_APP.search(app) and (_mentions(name, app, fuzzy=fuzzy)
                                                 or any(_mentions(name, t, fuzzy=fuzzy) for t in titles)):
                return {"kind": "window", "name": name, "how": f"{app} is open",
                        "where": {"app": app, "titles": titles}}
        tabs = [t for t in all_tabs
                if _mentions(name, t.get("title", ""), " ".join(_host_words(t.get("url", ""))), fuzzy=fuzzy)
                or (web and urlparse(web).netloc == urlparse(t.get("url", "")).netloc)]
        if tabs:
            t = max(tabs, key=lambda t: _live_rank(t, name))
            return {"kind": "tab", "name": name, "how": f"open in a Brave tab ({t.get('title', '')})", "where": t}
    # 2. installed app vs 3. web app: the one the user actually uses wins when both exist
    app = desk.installed(name)
    url = web or desk.history(name)
    if app and url:
        if desk.used(urlparse(url).netloc) > 2 * desk.used(app["name"]) + 60:
            app = None
    if app:
        return {"kind": "app", "name": name, "how": f"installed as {app['name']}", "where": app}
    if url:
        return {"kind": "webapp", "name": name, "how": f"the website {urlparse(url).netloc}", "where": {"url": url}}
    # last resort: a web search — only a guess (for "vlc" it found a download site, not a place VLC lives)
    url = desk.search(name)
    if url:
        return {"kind": "webapp", "name": name, "how": f"maybe the website {urlparse(url).netloc}", "guess": True,
                "where": {"url": url}}
    return {"kind": None, "name": name, "why": f"I couldn't find {name} open, installed, or as a website."}


def _settled_text(desk: Desk, timeout: float) -> str:
    """The page text once it stops changing (single-page apps keep loading after 'load')."""
    deadline, last, text = time.time() + timeout, None, ""
    while time.time() < deadline:
        text = desk.page_text()
        if text and text == last and len(text) > 80:
            return text
        last = text
        desk.sleep(1.0)
    return text


def ensure_open(name: str, desk: Desk | None = None, timeout: float = 25.0) -> dict:
    """Open it where it lives and wait until it's usable.
    → {"ok", "kind", "how", "where", "said", "login"?: True, "why"?}"""
    desk = desk or Desk()
    loc = locate(name, desk)
    kind = loc.get("kind")
    if kind is None:
        return {"ok": False, **loc}
    if loc.get("guess"):
        return {"ok": False, **loc, "why": f"{name} isn't open or installed. The closest I found online is "
                                           f"{loc['where']['url']} — should I open that, or install {name}?"}
    if kind in ("window", "app"):
        app = loc["where"].get("app") or loc["where"].get("name") or name
        r = desk.open_app(app)
        ok = not str(r).startswith("[-]")
        return {"ok": ok, **loc, "said": f"{'Opened' if kind == 'app' else 'Brought up'} {app}." if ok else str(r)}
    if kind == "tab":
        if not desk.switch_tab(loc["where"]["index"]):
            return {"ok": False, **loc, "why": "I couldn't switch to that tab."}
        opened = False
    else:  # webapp
        if not desk.browser_ready():
            return {"ok": False, **loc, "why": "I can't reach your browser (Brave isn't running with remote control)."}
        if not desk.new_tab(loc["where"]["url"]):
            return {"ok": False, **loc, "why": f"I couldn't open {loc['where']['url']}."}
        opened = True
    text = _settled_text(desk, timeout if opened else 4.0)
    if _LOGIN.search(text[:4000]):
        return {"ok": False, **loc, "login": True,
                "why": f"{name} needs you to log in first (it's showing its sign-in page)."}
    return {"ok": bool(text), **loc, "said": f"Opened {name}." if opened else f"Switched to {name}.",
            "text_chars": len(text)}


# ── tools ──────────────────────────────────────────────────────────────

def locate_tool(name: str) -> str:
    loc = locate(name)
    return loc.get("why") if loc.get("kind") is None else f"{name}: {loc['how']}."


def ensure_open_tool(name: str) -> str:
    r = ensure_open(name)
    if r.get("ok"):
        return r.get("said") or f"{name} is open."
    return "[-] " + (r.get("why") or f"I couldn't open {name}.")
