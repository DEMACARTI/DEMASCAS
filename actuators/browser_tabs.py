"""
DEMASCAS — actuators/browser_tabs.py
The user's Brave tabs over plain CDP HTTP (/json/list, /json/close/<id>).

No Playwright: answering "how many tabs are open" must not hang on a stuck
tab, and must never start a browser of its own when Brave isn't reachable.
Brave has to run with --remote-debugging-port (./scripts/enable_brave_debugging.sh).
"""

from __future__ import annotations

import json
import os
import time
from collections import Counter
from urllib.parse import urlsplit, urlunsplit

import requests

_CDP_URL = os.environ.get("DEMASCAS_BROWSER_CDP", "http://127.0.0.1:9222").rstrip("/")
_TIMEOUT = 2.0
_NOT_TABS = ("devtools://", "chrome-extension://", "brave-extension://", "chrome://newtab-footer")


def _ok(message: str, **extra) -> dict:
    return {"success": True, "message": message, **extra}


def _fail(message: str) -> dict:
    return {"success": False, "message": f"[-] {message}"}


def list_tabs() -> list[dict] | None:
    """[{id, title, url}] for every real tab, most recently used first. None if Brave isn't reachable."""
    try:
        r = requests.get(f"{_CDP_URL}/json/list", timeout=_TIMEOUT)
        r.raise_for_status()
        targets = r.json()
    except (requests.RequestException, ValueError):
        return None
    return [
        {"id": t["id"], "title": (t.get("title") or "").strip(), "url": t.get("url", "")}
        for t in targets
        if t.get("type") == "page" and not t.get("url", "").startswith(_NOT_TABS)
    ]


def _same_page(url: str) -> str:
    """URL identity for duplicate detection: no #fragment, no trailing slash."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path.rstrip("/"), parts.query, ""))


def _site(tab: dict) -> str:
    """What to call a tab when counting: its site, or its title for file/data/about pages."""
    host = urlsplit(tab["url"]).netloc.lower()
    if host:
        return host[4:] if host.startswith("www.") else host
    return tab["title"][:40] or urlsplit(tab["url"]).scheme or "blank"


def find_duplicates(tabs: list[dict]) -> list[dict]:
    """Tabs showing a page another (more recently used) tab already shows."""
    seen, dups = set(), []
    for t in tabs:
        key = _same_page(t["url"])
        if key in seen:
            dups.append(t)
        else:
            seen.add(key)
    return dups


_UNREACHABLE = ("I can't see Brave's tabs. Start Brave with remote debugging: "
                "run ./scripts/enable_brave_debugging.sh, then restart Brave.")


def browser_tab_summary() -> dict:
    """How many tabs are open, on which sites, and how many are duplicates — one spoken answer."""
    tabs = list_tabs()
    if tabs is None:
        return _fail(_UNREACHABLE)
    if not tabs:
        return _ok("No tabs are open in Brave.", count=0)
    sites = Counter(_site(t) for t in tabs)
    top = ", ".join(f"{n} {site}" for site, n in sites.most_common(4))
    more = len(sites) - 4
    dups = find_duplicates(tabs)
    msg = f"You have {len(tabs)} tab{'s' if len(tabs) != 1 else ''} open in Brave: {top}"
    msg += f", and {more} other site{'s' if more != 1 else ''}." if more > 0 else "."
    if dups:
        msg += f" {len(dups)} {'is a duplicate' if len(dups) == 1 else 'are duplicates'}."
    return _ok(msg, count=len(tabs), duplicates=len(dups),
               tabs=[f"{t['title'][:60]} | {t['url'][:100]}" for t in tabs])


def _close(tab_id: str) -> bool:
    for method in (requests.get, requests.put):  # older builds take GET, newer ones PUT
        try:
            if method(f"{_CDP_URL}/json/close/{tab_id}", timeout=_TIMEOUT).ok:
                return True
        except requests.RequestException:
            pass
    return False


def browser_close_duplicate_tabs(confirm: bool = False) -> dict | str:
    """Close tabs that show the same page as another tab. Asks first unless confirm=True."""
    tabs = list_tabs()
    if tabs is None:
        return _fail(_UNREACHABLE)
    dups = find_duplicates(tabs)
    if not dups:
        return _ok(f"There are no duplicate tabs — all {len(tabs)} show different pages.")
    if not confirm:
        names = Counter(_site(t) for t in dups)
        which = ", ".join(f"{n} {site}" for site, n in names.most_common(3))
        return json.dumps({
            "status": "pending_confirmation",
            "confirm_speech": f"I found {len(dups)} duplicate tab{'s' if len(dups) != 1 else ''}: {which}. "
                              f"Should I close {'them' if len(dups) != 1 else 'it'}?",
            "pending_tool": "browser_close_duplicate_tabs",
            "pending_args": {"confirm": True},
        })
    try:
        from core.safety import records
        records.tabs_closed(dups, how="closed duplicate")  # "undo that" reopens them
    except Exception as e:
        print(f"[🛟 SAFETY] couldn't record the closed tabs: {e}")
    for t in dups:
        _close(t["id"])
    # Closing is asynchronous — report what actually went away
    wanted = {t["id"] for t in dups}
    deadline = time.monotonic() + 3
    while True:
        now = list_tabs() or []
        left = wanted & {t["id"] for t in now}
        if not left or time.monotonic() > deadline:
            break
        time.sleep(0.2)
    closed = len(wanted) - len(left)
    if closed == 0:
        return _fail("Brave didn't let me close the duplicate tabs.")
    return _ok(f"Closed {closed} duplicate tab{'s' if closed != 1 else ''}. "
               f"{len(now)} tab{'s' if len(now) != 1 else ''} left.")
