"""
DEMASCAS — core/observer.py
Watches how the user works, so DEMASCAS can learn their routines.

Every few seconds it notes which app and window are in front (and, for Brave,
which site), and once a minute it picks up new shell commands and recently
opened files. Everything goes into ~/.demascas/activity.db and never leaves
the machine.

  focus  — {app, title, site} with start/end time; merged while unchanged,
           closed after 3 min without keyboard/mouse input (Mutter idle time)
  shell  — commands from ~/.zsh_history / ~/.bash_history, secrets redacted
  file   — files opened, from GNOME's recently-used.xbel

Switches live in ~/.demascas/config.json:
  "observe": {"apps": true, "browser": true, "shell": true, "files": true,
              "exclude": ["keepass", "bitwarden", "mybank.com"]}
Voice: "pause learning for an hour", "forget today", "forget everything about YouTube".
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from typing import Iterator
from urllib.parse import unquote, urlsplit

from core.utils import data_dir

FOCUS_EVERY = 5          # seconds between focus samples
SLOW_EVERY = 60          # seconds between shell / file scans
IDLE_AFTER = 180         # seconds without input that end a focus segment
MERGE_GAP = 20           # a sample this soon after the last one extends the segment
KEEP_DAYS = 90

_DEFAULT_EXCLUDE = ["keepass", "bitwarden", "1password", "seahorse", "passwords and keys"]
_PRIVATE = re.compile(r"\b(private|incognito)\b", re.I)


# ══════════════════════════════════════════════════════════════════════
# Parsing (pure — unit-tested with fixtures)
# ══════════════════════════════════════════════════════════════════════

_SECRET_PATTERNS = [
    # KEY=value where the name says it's secret: API_KEY=…, GITHUB_TOKEN=…, PGPASSWORD=…
    (re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*(?:TOKEN|SECRET|PASS(?:WORD)?|API_?KEY|AUTH)[A-Za-z0-9_]*)=(\S+)", re.I),
     r"\1=<redacted>"),
    # Authorization / bearer headers
    (re.compile(r"(authorization:\s*(?:bearer|basic|token)?\s*)\S+", re.I), r"\1<redacted>"),
    (re.compile(r"(\bbearer\s+)[A-Za-z0-9._\-]+", re.I), r"\1<redacted>"),
    # user:password@ in URLs
    (re.compile(r"(\w+://[^/\s:@]+):[^@\s/]+@"), r"\1:<redacted>@"),
    # --password=x, --token x, -p x for mysql-style tools
    (re.compile(r"(--?(?:password|passwd|token|secret|api-key|apikey)[=\s]+)\S+", re.I), r"\1<redacted>"),
    # Long opaque tokens (GitHub, OpenAI-style, AWS)
    (re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9_\-]{20,}|AKIA[0-9A-Z]{16})\b"), "<redacted>"),
]


def redact(command: str) -> str:
    """Remove passwords, tokens and keys from a shell command."""
    for pattern, repl in _SECRET_PATTERNS:
        command = pattern.sub(repl, command)
    return command


def parse_zsh_history(text: str, now: float) -> list[tuple[float, str]]:
    """[(timestamp, command)] from zsh history. Extended format is ': 1732280000:0;cmd';
    plain lines get `now`. Lines ending in a backslash continue the command."""
    out: list[tuple[float, str]] = []
    current_ts, parts = None, []
    for line in text.split("\n"):
        if not parts:
            m = re.match(r"^: (\d+):\d+;(.*)$", line)
            if m:
                current_ts, line = float(m.group(1)), m.group(2)
            else:
                current_ts = now
        if line.endswith("\\") and not line.endswith("\\\\"):
            parts.append(line[:-1])
            continue
        parts.append(line)
        cmd = "\n".join(parts).strip()
        parts = []
        if cmd:
            out.append((current_ts, cmd))
    return out


def parse_bash_history(text: str, now: float) -> list[tuple[float, str]]:
    """[(timestamp, command)] from bash history; '#1732280000' lines carry the time."""
    out, ts = [], None
    for line in text.split("\n"):
        m = re.match(r"^#(\d{9,})$", line)
        if m:
            ts = float(m.group(1))
            continue
        if line.strip():
            out.append((ts if ts is not None else now, line.strip()))
            ts = None
    return out


def _iso(ts: str) -> float:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()


def parse_xbel(xml_text: str, since: float) -> list[tuple[float, str, str]]:
    """[(timestamp, path, app)] for files used after `since`, from recently-used.xbel."""
    out = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return out
    ns = {"bookmark": "http://www.freedesktop.org/standards/desktop-bookmarks"}
    for bm in root.iter("bookmark"):
        href = bm.get("href", "")
        if not href.startswith("file://"):
            continue
        path = unquote(urlsplit(href).path)
        for app in bm.iterfind(".//bookmark:application", ns):
            try:
                ts = _iso(app.get("modified") or bm.get("visited") or bm.get("modified"))
            except (TypeError, ValueError):
                continue
            if ts > since:
                out.append((ts, path, app.get("name", "")))
    out.sort()
    return out


def browser_site(window_title: str, tabs: list[dict]) -> str:
    """The site of the tab shown in a browser window titled '<page title> - Brave'."""
    page = re.sub(r"\s+[-–—]\s+Brave(?: Browser)?\s*$", "", window_title).strip()
    if not page:
        return ""
    for t in tabs:
        if t.get("title", "").strip() == page:
            host = urlsplit(t.get("url", "")).netloc.lower()
            return host[4:] if host.startswith("www.") else host
    return ""


class Segmenter:
    """Turns focus samples into segments: one row per stretch of the same window."""

    def __init__(self):
        self.open: dict | None = None  # {"app", "title", "site", "start", "end"}

    def sample(self, now: float, app: str, title: str, site: str, idle: float) -> list[dict]:
        """Feed one sample; returns the segments that just closed."""
        closed = []
        active = idle < IDLE_AFTER and bool(app)
        same = (self.open and self.open["app"] == app and self.open["title"] == title
                and now - self.open["end"] <= MERGE_GAP)
        if self.open and (not active or not same):
            if not active:  # input stopped `idle` seconds ago
                self.open["end"] = max(self.open["start"], min(self.open["end"], now - idle))
            closed.append(self.open)
            self.open = None
        if active:
            if self.open:
                self.open["end"] = now
                self.open["site"] = self.open["site"] or site
            else:
                self.open = {"app": app, "title": title, "site": site, "start": now, "end": now}
        return closed

    def flush(self) -> list[dict]:
        closed, self.open = ([self.open] if self.open else []), None
        return closed


# ══════════════════════════════════════════════════════════════════════
# Storage
# ══════════════════════════════════════════════════════════════════════

class ActivityStore:
    def __init__(self, path: str | None = None):
        self.path = path or data_dir("activity.db")
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY,
                ts_start REAL NOT NULL, ts_end REAL NOT NULL,
                kind TEXT NOT NULL, app TEXT, title TEXT, detail TEXT);
            CREATE INDEX IF NOT EXISTS events_time ON events(ts_start);
            CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
        """)

    def add(self, kind: str, ts_start: float, ts_end: float, app: str = "", title: str = "", detail: str = ""):
        with self._lock, self._db:
            self._db.execute("INSERT INTO events(ts_start, ts_end, kind, app, title, detail) VALUES (?,?,?,?,?,?)",
                             (ts_start, ts_end, kind, app, title, detail))

    def events(self, since: float, until: float | None = None, kind: str | None = None) -> list[dict]:
        """Events overlapping [since, until), clipped to it (a session that began before
        `since` counts only from `since`)."""
        until = until if until is not None else 1e12
        sql = ("SELECT max(ts_start, ?), min(ts_end, ?), kind, app, title, detail FROM events "
               "WHERE ts_end >= ? AND ts_start < ?")
        args: list = [since, until, since, until]
        if kind:
            sql += " AND kind = ?"
            args.append(kind)
        with self._lock:
            rows = self._db.execute(sql + " ORDER BY ts_start", args).fetchall()
        return [dict(zip(("start", "end", "kind", "app", "title", "detail"), r)) for r in rows]

    def get(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def put(self, key: str, value) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT OR REPLACE INTO state(key, value) VALUES (?, ?)", (key, str(value)))

    def forget(self, since: float = 0, until: float = 1e12, matching: str = "") -> int:
        """Delete events in a time range, optionally only those mentioning `matching`."""
        sql, args = "DELETE FROM events WHERE ts_start >= ? AND ts_start < ?", [since, until]
        if matching:
            like = f"%{matching.lower()}%"
            sql += " AND (lower(app) LIKE ? OR lower(title) LIKE ? OR lower(detail) LIKE ?)"
            args += [like, like, like]
        with self._lock, self._db:
            return self._db.execute(sql, args).rowcount

    def prune(self, keep_days: int = KEEP_DAYS) -> int:
        return self.forget(0, time.time() - keep_days * 86400)


# ══════════════════════════════════════════════════════════════════════
# The observer thread
# ══════════════════════════════════════════════════════════════════════

def _config() -> dict:
    try:
        with open(data_dir("config.json")) as f:
            cfg = json.load(f).get("observe", {})
    except (OSError, ValueError):
        cfg = {}
    return {"apps": True, "browser": True, "shell": True, "files": True,
            "exclude": _DEFAULT_EXCLUDE, **cfg}


def _idle_seconds() -> float:
    """Seconds since the last keyboard/mouse input (GNOME Mutter). 0 if unknown."""
    try:
        out = subprocess.run(
            ["gdbus", "call", "--session", "--dest", "org.gnome.Mutter.IdleMonitor",
             "--object-path", "/org/gnome/Mutter/IdleMonitor/Core",
             "--method", "org.gnome.Mutter.IdleMonitor.GetIdletime"],
            capture_output=True, text=True, timeout=2).stdout
        m = re.search(r"uint64 (\d+)", out)
        return int(m.group(1)) / 1000 if m else 0.0
    except (OSError, subprocess.SubprocessError):
        return 0.0


class Observer:
    def __init__(self, store: ActivityStore | None = None):
        self.store = store or ActivityStore()
        self.segmenter = Segmenter()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._tabs: list[dict] = []
        self._tabs_at = 0.0

    # ── controls ──
    def paused_until(self) -> float:
        return float(self.store.get("paused_until", "0") or 0)

    def pause(self, minutes: float) -> None:
        self.store.put("paused_until", time.time() + minutes * 60)
        for seg in self.segmenter.flush():
            self._save_segment(seg)

    def resume(self) -> None:
        self.store.put("paused_until", 0)

    # ── loop ──
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="observer", daemon=True)
        self._thread.start()
        print("[👁️ OBSERVER] Learning your routines (pause: \"pause learning\"; data: ~/.demascas/activity.db)")

    def stop(self) -> None:
        self._stop.set()
        for seg in self.segmenter.flush():
            self._save_segment(seg)

    def _run(self) -> None:
        last_slow = 0.0
        while not self._stop.wait(FOCUS_EVERY):
            try:
                cfg = _config()
                now = time.time()
                if now < self.paused_until():
                    continue
                if cfg["apps"]:
                    self._focus(now, cfg)
                if now - last_slow >= SLOW_EVERY:
                    last_slow = now
                    if cfg["shell"]:
                        self._shell(now, cfg)
                    if cfg["files"]:
                        self._files(cfg)
                    if now - float(self.store.get("pruned_at", "0") or 0) > 86400:
                        self.store.prune()
                        self.store.put("pruned_at", now)
            except Exception as e:  # never let a sensor hiccup kill the thread
                print(f"[👁️ OBSERVER] {type(e).__name__}: {e}")

    def _excluded(self, cfg: dict, *texts: str) -> bool:
        blob = " ".join(texts).lower()
        return any(x.lower() in blob for x in cfg["exclude"] if x)

    def _focus(self, now: float, cfg: dict) -> None:
        from actuators.system_control_linux import get_active_window
        win = get_active_window() or {}
        app, title = win.get("app", ""), (win.get("window") or "").strip()
        site = ""
        if cfg["browser"] and "brave" in app.lower():
            site = self._site(title, now)
        if _PRIVATE.search(title) or self._excluded(cfg, app, title, site):
            app, title, site = "", "", ""  # not recorded — ends the current segment
        for seg in self.segmenter.sample(now, app, title, site, _idle_seconds()):
            self._save_segment(seg)

    def _site(self, title: str, now: float) -> str:
        from actuators.browser_tabs import list_tabs
        site = browser_site(title, self._tabs)
        if not site and now - self._tabs_at > 5:
            self._tabs, self._tabs_at = list_tabs() or [], now
            site = browser_site(title, self._tabs)
        return site

    def _save_segment(self, seg: dict) -> None:
        if seg["end"] - seg["start"] >= FOCUS_EVERY:  # ignore alt-tab flicker
            self.store.add("focus", seg["start"], seg["end"], seg["app"], seg["title"], seg["site"])

    def _new_text(self, path: str) -> str:
        """Text appended to a history file since the last scan (all of it the first time)."""
        try:
            size = os.path.getsize(path)
        except OSError:
            return ""
        key = f"offset:{path}"
        offset = int(self.store.get(key, "0") or 0)
        if size < offset:  # rewritten (history trimmed) — start over
            offset = 0
        if size == offset:
            return ""
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read()
        # zsh writes "metafied" bytes; anything undecodable is dropped
        self.store.put(key, size)
        return data.decode("utf-8", errors="ignore")

    def _shell(self, now: float, cfg: dict) -> None:
        for path, parse, shell in ((os.path.expanduser("~/.zsh_history"), parse_zsh_history, "zsh"),
                                   (os.path.expanduser("~/.bash_history"), parse_bash_history, "bash")):
            first_scan = not self.store.get(f"offset:{path}")
            for ts, cmd in parse(self._new_text(path), now):
                if first_scan and ts == now:
                    continue  # old commands with no timestamp — when they ran is unknown
                if not self._excluded(cfg, cmd):
                    self.store.add("shell", ts, ts, shell, "", redact(cmd)[:500])

    def _files(self, cfg: dict) -> None:
        path = os.path.expanduser("~/.local/share/recently-used.xbel")
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return
        since = float(self.store.get("files_since", "0") or 0)
        if mtime <= since:
            return
        with open(path, encoding="utf-8", errors="ignore") as f:
            entries = parse_xbel(f.read(), since)
        for ts, file_path, app in entries:
            if not self._excluded(cfg, file_path, app):
                self.store.add("file", ts, ts, app, os.path.basename(file_path), file_path)
        self.store.put("files_since", max([since, mtime] + [e[0] for e in entries]))


# ══════════════════════════════════════════════════════════════════════
# Questions about the recorded activity (tools)
# ══════════════════════════════════════════════════════════════════════

_observer: Observer | None = None


def observer() -> Observer:
    global _observer
    if _observer is None:
        _observer = Observer()
    return _observer


def start_observer() -> None:
    """Start watching (tool server startup). Off for tests and when switched off."""
    if os.environ.get("DEMASCAS_NO_UI") == "1" or os.environ.get("DEMASCAS_OBSERVE") == "0":
        return
    if _config().get("enabled", True) is False:
        return
    observer().start()


def period_range(period: str, now: datetime | None = None) -> tuple[float, float, str]:
    """(start, end, spoken name) for 'today', 'yesterday', 'this week', 'last 7 days', 'last hour'."""
    now = now or datetime.now().astimezone()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    p = (period or "today").lower().strip()
    if "yesterday" in p:
        return (midnight - timedelta(days=1)).timestamp(), midnight.timestamp(), "yesterday"
    if "hour" in p:
        return (now - timedelta(hours=1)).timestamp(), now.timestamp(), "in the last hour"
    if "week" in p and "last 7" not in p and "past" not in p:
        start = midnight - timedelta(days=now.weekday())
        return start.timestamp(), now.timestamp(), "this week"
    m = re.search(r"(\d+)\s*day", p)
    if m or "week" in p:
        days = int(m.group(1)) if m else 7
        return (midnight - timedelta(days=days - 1)).timestamp(), now.timestamp(), f"in the last {days} days"
    return midnight.timestamp(), now.timestamp(), "today"


def _dur(seconds: float) -> str:
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} hour{'s' if hours != 1 else ''}" + (f" {minutes} minutes" if minutes >= 5 else "")


def _app_label(app: str) -> str:
    return {"ptyxis": "Terminal", "brave": "Brave", "nautilus": "Files", "code": "VS Code",
            "org.gnome.nautilus": "Files"}.get(app.lower(), app)


def summarize(events: list[dict], name: str, about: str = "") -> str:
    """One spoken paragraph about a list of events."""
    focus = [e for e in events if e["kind"] == "focus"]
    if about:
        a = about.lower()
        hits = [e for e in focus if a in f"{e['app']} {e['title']} {e['detail']}".lower()]
        total = sum(e["end"] - e["start"] for e in hits)
        if not hits:
            return f"I didn't see you on {about} {name}."
        return f"You spent about {_dur(total)} on {about} {name}, in {len(hits)} stretch{'es' if len(hits) != 1 else ''}."
    if not events:
        return f"I haven't recorded any activity {name} yet."
    parts = []
    if focus:
        first = datetime.fromtimestamp(focus[0]["start"]).strftime("%-I:%M %p")
        last = datetime.fromtimestamp(focus[-1]["end"]).strftime("%-I:%M %p")
        active = sum(e["end"] - e["start"] for e in focus)
        by_app: dict[str, float] = {}
        by_site: dict[str, float] = {}
        for e in focus:
            by_app[_app_label(e["app"])] = by_app.get(_app_label(e["app"]), 0) + e["end"] - e["start"]
            if e["detail"]:
                by_site[e["detail"]] = by_site.get(e["detail"], 0) + e["end"] - e["start"]
        top = sorted(by_app.items(), key=lambda kv: -kv[1])[:3]
        parts.append(f"{name.capitalize()} you were active from {first} to {last}, about {_dur(active)} in total.")
        parts.append("Most of it in " + ", ".join(f"{a} ({_dur(s)})" for a, s in top) + ".")
        if by_site:
            sites = sorted(by_site.items(), key=lambda kv: -kv[1])[:3]
            parts.append("In Brave mostly " + ", ".join(s for s, _ in sites) + ".")
    shell = [e for e in events if e["kind"] == "shell"]
    if shell:
        parts.append(f"You ran {len(shell)} terminal command{'s' if len(shell) != 1 else ''}.")
    files = [e for e in events if e["kind"] == "file"]
    if files:
        names = list(dict.fromkeys(e["title"] for e in reversed(files)))[:3]
        parts.append(f"You opened {len(files)} file{'s' if len(files) != 1 else ''}, like " + ", ".join(names) + ".")
    return " ".join(parts)


def activity_summary(period: str = "today", about: str = "") -> dict:
    """What the user did in a period ('today', 'yesterday', 'this week', 'last 3 days'),
    or how long they spent on one app or site (`about`)."""
    start, end, name = period_range(period)
    events = observer().store.events(start, end)
    return {"success": True, "message": summarize(events, name, about.strip())}


def pause_learning(minutes: float = 60) -> dict:
    minutes = max(1.0, float(minutes or 60))
    observer().pause(minutes)
    return {"success": True, "message": f"Okay, I've stopped watching for {_dur(minutes * 60)}."}


def resume_learning() -> dict:
    observer().resume()
    return {"success": True, "message": "Okay, I'm learning from what you do again."}


def forget_activity(scope: str = "today") -> dict:
    """Delete recorded activity: 'today', 'last hour', 'yesterday', 'everything',
    or everything mentioning an app or site ('YouTube')."""
    s = (scope or "today").lower().strip()
    store = observer().store
    if s in ("everything", "all", "all of it", "it all"):
        n = store.forget()
        return {"success": True, "message": f"Deleted everything I recorded ({n} entries)."}
    known = ("today", "yesterday", "hour", "week", "day")
    if any(k in s for k in known):
        start, end, name = period_range(s)
        n = store.forget(start, end)
        return {"success": True, "message": f"Deleted what I recorded {name} ({n} entries)."}
    n = store.forget(matching=s)
    return {"success": True, "message": f"Deleted {n} entries about {scope}."}


def iter_days(events: list[dict]) -> Iterator[tuple[str, list[dict]]]:
    """(YYYY-MM-DD, events) per local day — used by the routine miner."""
    day, bucket = None, []
    for e in events:
        d = datetime.fromtimestamp(e["start"]).strftime("%Y-%m-%d")
        if d != day and bucket:
            yield day, bucket
            bucket = []
        day = d
        bucket.append(e)
    if bucket:
        yield day, bucket
