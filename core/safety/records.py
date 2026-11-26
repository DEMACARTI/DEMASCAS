"""
Undo records for everyday actions that don't go through the shell: closed tabs,
deleted or created files, apps DEMASCAS quit. Each becomes a change-journal entry
whose undo.sh puts it back ("undo that").
"""

from __future__ import annotations

import glob
import os
import shlex
import time
import urllib.parse

from core.safety import guard

q = shlex.quote
CDP = os.environ.get("DEMASCAS_BROWSER_CDP", "http://127.0.0.1:9222")


def tabs_closed(tabs: list[dict], how: str = "closed", origin: str = "voice") -> dict | None:
    """Tabs (url, title) DEMASCAS closed → undo reopens each one in the browser."""
    tabs = [t for t in tabs if t.get("url", "").startswith(("http", "file"))]
    if not tabs:
        return None
    steps = [f"curl -s -m 5 -X PUT {q(CDP + '/json/new?' + urllib.parse.quote(t['url'], safe=''))} >/dev/null || "
             f"xdg-open {q(t['url'])}" for t in tabs]
    title = f"{how} {len(tabs)} tab{'s' if len(tabs) != 1 else ''}" + (f" ({tabs[0].get('title', '')[:40]})" if len(tabs) == 1 else "")
    return guard.record(title, steps, kind="tabs", origin=origin)


def active_tab() -> dict | None:
    """The tab Brave shows now (CDP lists pages most recently used first)."""
    try:
        import requests
        tabs = [t for t in requests.get(f"{CDP}/json/list", timeout=2).json() if t.get("type") == "page"]
        return tabs[0] if tabs else None
    except Exception:
        return None


def _trash_entry(path: str, since: float) -> tuple[str, str] | None:
    """(files/<name>, info/<name>.trashinfo) of the item `gio trash` just made for `path`."""
    trash = os.path.expanduser("~/.local/share/Trash")
    want = "Path=" + urllib.parse.quote(os.path.abspath(path))
    for info in sorted(glob.glob(os.path.join(trash, "info", "*.trashinfo")), key=os.path.getmtime, reverse=True):
        if os.path.getmtime(info) < since - 2:
            break
        try:
            if want in open(info).read():
                name = os.path.basename(info)[:-len(".trashinfo")]
                return os.path.join(trash, "files", name), info
        except OSError:
            continue
    return None


def file_trashed(path: str, since: float, origin: str = "voice") -> dict | None:
    """A file `gio trash` moved to the Trash → undo moves it back."""
    found = _trash_entry(path, since)
    if not found:
        return None
    item, info = found
    steps = [f"mkdir -p {q(os.path.dirname(path))} && mv -- {q(item)} {q(path)} && rm -f -- {q(info)}"]
    return guard.record(f"deleted {os.path.basename(path)}", steps, kind="file", origin=origin)


def file_moved_away(path: str, origin: str = "voice") -> tuple[dict, str]:
    """No Trash available: move the file into the change folder instead of deleting it."""
    from core.safety import journal
    entry = journal.new(f"deleted {os.path.basename(path)}", kind="file", origin=origin)
    dest = os.path.join(journal.change_dir(entry["id"]), "files", "removed", "0_" + os.path.basename(path.rstrip("/")))
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    os.replace(path, dest)
    entry.update(undo=[f"mkdir -p {q(os.path.dirname(path))} && mv -- {q(dest)} {q(path)}"], status="kept",
                 kept_at=time.time())
    journal.save(entry)
    return entry, dest


def file_created(path: str, origin: str = "voice") -> dict:
    """A new file or folder → undo moves it to the Trash (never a hard delete)."""
    is_dir = os.path.isdir(path)
    step = (f"rmdir -- {q(path)} 2>/dev/null || gio trash -- {q(path)}" if is_dir else f"gio trash -- {q(path)}")
    return guard.record(f"created {os.path.basename(path)}", [step], kind="file", origin=origin)


def app_quit(name: str, desktop_id: str, origin: str = "voice") -> dict | None:
    if not desktop_id:
        return None
    did = desktop_id[:-8] if desktop_id.endswith(".desktop") else desktop_id
    return guard.record(f"quit {name}", [f"setsid -f gtk-launch {q(did)} >/dev/null 2>&1"], kind="app", origin=origin)
