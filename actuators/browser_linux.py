"""
DEMASCAS — actuators/browser_linux.py
Browser automation via Playwright. Every function returns {"success": bool, "message": str, ...}
(plus "value" / "url" / "title" where it has them).

Which browser is driven:
  1. Your own Brave/Chrome, if it is running with remote debugging
     (brave-browser --remote-debugging-port=9222) — your logged-in sessions.
  2. Otherwise a DEMASCAS Chromium window with a persistent profile in
     ~/.demascas/browser_profile, so sign-ins (e.g. Gmail) survive restarts.

Install dependencies:
  pip install playwright
  playwright install chromium
"""

import concurrent.futures
import functools
import json
import os
import re
import threading
from typing import List, Optional

_CDP_URL = os.environ.get("DEMASCAS_BROWSER_CDP", "http://127.0.0.1:9222")
_PROFILE_DIR = os.path.join(os.path.expanduser("~"), ".demascas", "browser_profile")
_NAV_TIMEOUT_MS = 30000
_ACTION_TIMEOUT_MS = 10000

_playwright = None
_browser = None      # set when attached over CDP
_context = None
_page = None
_mode = None         # "cdp" or "persistent"


def _ok(message: str, **extra) -> dict:
    return {"success": True, "message": message, **extra}


def _fail(message: str) -> dict:
    return {"success": False, "message": message if message.startswith("[-]") else f"[-] {message}"}


def _err(prefix: str, e: Exception) -> dict:
    first = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
    return _fail(f"{prefix}: {first}")


# ══════════════════════════════════════════════════════════════════════
# Browser lifecycle
# ══════════════════════════════════════════════════════════════════════

def _start():
    """Attach to the user's browser over CDP, else open the persistent profile."""
    global _playwright, _browser, _context, _page, _mode
    from playwright.sync_api import sync_playwright

    _playwright = sync_playwright().start()
    try:
        # Through a relay that hides hung tabs and workers — Playwright would
        # otherwise wait forever for every tab in the user's browser to answer
        from actuators.cdp_filter import filtered_endpoint
        _browser = _playwright.chromium.connect_over_cdp(filtered_endpoint(_CDP_URL), timeout=15000)
        _context = _browser.contexts[0] if _browser.contexts else _browser.new_context()
        _mode = "cdp"
        print(f"[BROWSER] Attached to your browser at {_CDP_URL}")
    except Exception:
        _browser = None
        os.makedirs(_PROFILE_DIR, exist_ok=True)
        _context = _playwright.chromium.launch_persistent_context(
            _PROFILE_DIR, headless=False, no_viewport=True,
            args=["--start-maximized"])
        _mode = "persistent"
        print(f"[BROWSER] Started DEMASCAS browser (profile: {_PROFILE_DIR})")
    _context.set_default_timeout(_ACTION_TIMEOUT_MS)
    _context.set_default_navigation_timeout(_NAV_TIMEOUT_MS)
    pages = [p for p in _context.pages if not p.is_closed()]
    _page = pages[-1] if pages else _context.new_page()


def _alive() -> bool:
    try:
        if _context is None:
            return False
        if _mode == "cdp":
            return _browser is not None and _browser.is_connected()
        _context.pages  # raises once the persistent window was closed
        return _context.browser is None or _context.browser.is_connected()
    except Exception:
        return False


def _ensure_page():
    """The active tab, (re)starting the browser if needed. None if Playwright is missing."""
    global _page
    if not _alive():
        browser_cleanup()
        try:
            _start()
        except Exception as e:
            print(f"[!] Playwright not available: {e}")
            print("    Install: pip install playwright && playwright install chromium")
            browser_cleanup()
            return None
    if _page is None or _page.is_closed():
        pages = [p for p in _context.pages if not p.is_closed()]
        _page = pages[-1] if pages else _context.new_page()
    return _page


def _no_browser() -> dict:
    return _fail("[-] Browser not available (pip install playwright && playwright install chromium)")


def _normalize_url(url: str) -> str:
    url = (url or "").strip()
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", url):  # no scheme → assume https
        url = "https://" + url
    return url


def _js_value(value) -> str:
    """A JS result as text (booleans as true/false, whole floats without .0)."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value)


def browser_cleanup():
    """Close the browser (or detach from the user's) and reset state."""
    global _playwright, _browser, _context, _page, _mode
    try:
        if _mode == "persistent" and _context is not None:
            _context.close()
        if _playwright is not None:
            _playwright.stop()  # detaches from a CDP browser without closing it
    except Exception:
        pass
    _playwright = _browser = _context = _page = _mode = None


# ══════════════════════════════════════════════════════════════════════
# Low-level JS execution
# ══════════════════════════════════════════════════════════════════════

def browser_execute_js(js_code: str) -> dict:
    """
    Execute JavaScript in the active tab: statements are allowed and the value of the
    last expression is returned as a string.

    Returns:
        {"success": bool, "message": str, "value": str}
    """
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        out = _js_value(page.evaluate(js_code))
        return {"success": True, "message": out, "value": out}
    except Exception as e:
        return _err("JS error", e)


# ══════════════════════════════════════════════════════════════════════
# Navigation & tabs
# ══════════════════════════════════════════════════════════════════════

def browser_get_url() -> dict:
    page = _ensure_page()
    if not page:
        return _no_browser()
    return _ok(page.url, url=page.url)


def browser_get_title() -> dict:
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        title = page.title()
    except Exception as e:
        return _err("Could not get title", e)
    return _ok(title, title=title)


def _open_tab_for(url: str):
    """A tab that already shows this site (going there again would only replace another page)."""
    from urllib.parse import urlparse
    host = urlparse(url).netloc.lower().removeprefix("www.")
    if not host or _context is None:
        return None
    for p in [p for p in _context.pages if not p.is_closed()]:
        try:
            if urlparse(p.url).netloc.lower().removeprefix("www.") == host:
                return p
        except Exception:
            continue
    return None


def browser_navigate(url: str) -> dict:
    """Go to a page. A site that's already open in a tab is switched to; in the user's own browser a new address
    opens in a NEW tab — navigating would throw away the page they had open (it once replaced their coding problem
    with WhatsApp)."""
    global _page
    page = _ensure_page()
    if not page:
        return _no_browser()
    url = _normalize_url(url)
    existing = _open_tab_for(url)
    if existing is not None and existing is not page:
        _page = existing
        existing.bring_to_front()
        return _ok(f"Switched to the tab already showing {existing.url}")
    if existing is None and _mode == "cdp" and page.url not in ("about:blank", "chrome://newtab/", "") \
            and not page.url.startswith(("chrome://", "brave://")):
        return browser_new_tab(url)
    try:
        page.goto(url, wait_until="domcontentloaded")
        page.bring_to_front()
        return _ok(f"Navigated to {url}")
    except Exception as e:
        return _err("Navigation failed", e)


def browser_navigate_and_wait(url: str, wait_seconds: float = 3.0) -> dict:
    r = browser_navigate(url)            # same rules: an open tab is reused, the user's page is never replaced
    if not r.get("success"):
        return r
    page = _page
    try:
        try:
            page.wait_for_load_state("load", timeout=int(float(wait_seconds) * 1000))
            return _ok(f"Navigated to {url} (page loaded)")
        except Exception:
            return _ok(f"Navigated to {url} (waited {wait_seconds}s)")
    except Exception as e:
        return _err("Navigation failed", e)


def browser_new_tab(url: str = "") -> dict:
    global _page
    if not _ensure_page():
        return _no_browser()
    try:
        page = _context.new_page()
        _page = page
        if url:
            page.goto(_normalize_url(url), wait_until="domcontentloaded")
        page.bring_to_front()
        return _ok(f"Opened new tab{' to ' + url if url else ''}")
    except Exception as e:
        return _err("New tab failed", e)


def browser_close_tab() -> dict:
    global _page
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        try:
            from core.safety import records
            records.tabs_closed([{"url": page.url, "title": page.title()}])
        except Exception:
            pass
        page.close()
        pages = [p for p in _context.pages if not p.is_closed()]
        _page = pages[-1] if pages else _context.new_page()
        _page.bring_to_front()
        return _ok("Closed active tab")
    except Exception as e:
        return _err("Close tab failed", e)


def browser_list_tabs() -> dict:
    if not _ensure_page():
        return _no_browser()
    try:
        lines = []
        for i, p in enumerate([p for p in _context.pages if not p.is_closed()], 1):
            mark = " (active)" if p is _page else ""
            lines.append(f"{i}. {p.title()} | {p.url}{mark}")
        return _ok("\n".join(lines) or "No open tabs")
    except Exception as e:
        return _err("List tabs failed", e)


def _tab_matching(pages: list, match: str):
    """The tab whose title or address names `match` ("whatsapp", "interviewbit", "gas station")."""
    words = [w for w in re.split(r"\W+", match.lower()) if len(w) > 2 and w not in ("tab", "the", "open", "brave")]
    if not words:
        return None
    best, score = None, 0
    for p in pages:
        try:
            hay = f"{p.title()} {p.url}".lower()
        except Exception:
            continue
        n = sum(w in hay for w in words)
        if n > score:
            best, score = p, n
    return best


def browser_switch_to_tab(tab_index: int | None = None, match: str = "") -> dict:
    """Switch to a tab by 1-based index, or to the tab whose title/address names `match` ("whatsapp")."""
    global _page
    if not _ensure_page():
        return _no_browser()
    pages = [p for p in _context.pages if not p.is_closed()]
    if (tab_index is None or str(tab_index).strip() in ("", "None")) and match:
        p = _tab_matching(pages, match)
        if p is None:
            return _fail(f"[-] No open tab matches '{match}'")
        tab_index = pages.index(p) + 1
    try:
        idx = int(tab_index)
    except (TypeError, ValueError):
        if isinstance(tab_index, str) and tab_index.strip():
            return browser_switch_to_tab(None, tab_index)   # "whatsapp" given as the index
        return _fail(f"[-] Invalid tab index: {tab_index}")
    if not 1 <= idx <= len(pages):
        return _fail(f"[-] Invalid tab index: {tab_index} (tabs: 1-{len(pages)})")
    _page = pages[idx - 1]
    _page.bring_to_front()
    return _ok(f"Switched to tab {idx}")


def _history(step: str) -> dict:
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        before = page.url
        resp = (page.go_back if step == "back" else page.go_forward)(wait_until="domcontentloaded")
        if resp is None and page.url == before:
            return _fail(f"[-] No page to go {step} to")
        return _ok(f"went {step}")
    except Exception as e:
        return _err(f"Go {step} failed", e)


def browser_back() -> dict:
    return _history("back")


def browser_forward() -> dict:
    return _history("forward")


def browser_reload() -> dict:
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        page.reload(wait_until="domcontentloaded")
        return _ok("reloading")
    except Exception as e:
        return _err("Reload failed", e)


# ══════════════════════════════════════════════════════════════════════
# Page content extraction
# ══════════════════════════════════════════════════════════════════════

def browser_get_page_text(max_chars: int = 5000) -> dict:
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        text = page.inner_text("body")
        text = re.sub(r"\n{3,}", "\n\n", text).strip()[:int(max_chars)]
        return _ok(text, value=text)
    except Exception as e:
        return _err("Failed to get page text", e)


def browser_get_page_html(max_chars: int = 10000) -> dict:
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        html = page.content()[:int(max_chars)]
        return _ok(html, value=html)
    except Exception as e:
        return _err("Failed to get HTML", e)


def browser_get_links(max_links: int = 20) -> dict:
    return browser_execute_js(f'''
    (function() {{
        var links = Array.from(document.querySelectorAll('a[href]')).slice(0, {int(max_links)});
        return links.map(function(a, i) {{
            var t = (a.innerText || a.getAttribute('aria-label') || '').trim().substring(0, 80) || '[no text]';
            return (i + 1) + '. ' + t + ' -> ' + a.href;
        }}).join('\\n');
    }})()''')


def browser_get_inputs() -> dict:
    """List inputs, textareas and selects as JSON."""
    return browser_execute_js('''
    (function() {
        var inputs = Array.from(document.querySelectorAll('input,textarea,select,[contenteditable=true]'));
        return JSON.stringify(inputs.slice(0, 30).map(function(el, i) {
            var label = '';
            if (el.id) {
                var l = document.querySelector('label[for="' + el.id + '"]');
                if (l) label = l.innerText.trim();
            }
            return {
                index: i,
                tag: el.tagName.toLowerCase(),
                type: el.type || el.getAttribute('contenteditable') || '',
                name: el.name || '',
                id: el.id || '',
                placeholder: el.placeholder || '',
                label: label,
                value: (el.value || el.innerText || '').substring(0, 100),
                ariaLabel: el.getAttribute('aria-label') || ''
            };
        }));
    })()''')


_STOP = {"the", "a", "an", "of", "to", "and", "or", "in", "on", "for", "find", "locate", "list", "page", "click",
         "open", "number", "is", "it", "this", "that", "with", "where", "which", "what", "show", "me", "all", "see"}


def rank_elements(lines: list[str], question: str, limit: int) -> list[str]:
    """The elements about the question first (its words; a number as a whole token or a list number like "2. "),
    then the rest in page order. The first 50 in page order were the site's menus — LeetCode's problem rows never
    made it in, however often the model asked (2026-11-25)."""
    words = [w for w in re.findall(r"[a-z0-9]+", (question or "").lower()) if w not in _STOP and (len(w) > 2 or w.isdigit())]
    if not words:
        return lines[:limit]

    def score(line: str) -> int:
        text = line.lower()
        s = 0
        for w in words:
            if w.isdigit():
                # a list item numbered w ("3. Longest Substring") is what "problem 3" means; a stray 3 ("Tag 3 · 120",
                # a count) barely counts
                if re.search(rf'"{w}\.\s', text):
                    s += 5
                elif re.search(rf'(?<![\w.]){w}(?![\w])', text):
                    s += 1
            else:
                s += bool(re.search(rf"\b{re.escape(w)}", text))
        return s

    scored = [(score(l), i, l) for i, l in enumerate(lines)]
    hits = sorted([x for x in scored if x[0] > 0], key=lambda x: (-x[0], x[1]))
    keep = {i for _, i, _ in hits[:limit]}
    rest = [l for s, i, l in scored if i not in keep][: max(0, limit - len(keep))]
    return [l for _, _, l in hits[:limit]] + rest


def browser_get_dom_summary(max_elements: int = 50, question: str = "") -> dict:
    """Interactive elements of the page; with `question`, the ones about it come first."""
    limit = max(5, min(int(max_elements or 50), 120))
    r = _dom_lines(400 if question else limit)
    if not r.get("success") or not question:
        return r
    lines = [l for l in (r.get("value") or "").split("\n")[1:] if l.strip()]
    picked = rank_elements(lines, question, limit)
    text = f"Interactive elements ({len(picked)} of {len(lines)}, the ones about '{question[:60]}' first):\n" + "\n".join(picked)
    return {"success": True, "message": text, "value": text}


def _dom_lines(max_elements: int) -> dict:
    return browser_execute_js(f'''
    (function() {{
        var result = [];
        var selectors = 'button,a[href],input,textarea,select,[role=button],[role=link],[role=tab],[role=menuitem],[contenteditable=true]';
        var elements = document.querySelectorAll(selectors);
        var count = 0;
        for (var i = 0; i < elements.length && count < {int(max_elements)}; i++) {{
            var el = elements[i];
            if (el.offsetWidth === 0 && el.offsetHeight === 0) continue;
            var style = window.getComputedStyle(el);
            if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') continue;
            var tag = el.tagName.toLowerCase();
            var text = (el.innerText || el.value || el.getAttribute('aria-label') || el.placeholder || '').trim().replace(/\\s*\\n\\s*/g, ' · ').substring(0, 80);
            var type = el.type || el.getAttribute('role') || '';
            var id = el.id || '';
            var name = el.name || '';
            if (text || id || name) {{
                var line = tag + (type ? '[' + type + ']' : '') + ': ';
                if (text) line += '"' + text + '"';
                if (id) line += ' id=' + id;
                if (name && name !== id) line += ' name=' + name;
                result.push(line);
                count++;
            }}
        }}
        return 'Interactive elements (' + count + '):\\n' + result.join('\\n');
    }})()''')


# ══════════════════════════════════════════════════════════════════════
# Clicking
# ══════════════════════════════════════════════════════════════════════

def _looks_like_css(selector: str) -> bool:
    return bool(re.search(r"[#.\[\]>:=]", selector)) or bool(
        re.fullmatch(r"(a|button|input|select|textarea|form|div|span|li|h[1-6])", selector.strip()))


def browser_click(selector: str = None) -> dict:
    """Click by CSS selector; plain words are treated as visible text."""
    if not selector:
        return _fail("[-] No selector provided. Use a CSS selector, or browser_click_text for visible text.")
    page = _ensure_page()
    if not page:
        return _no_browser()
    if not _looks_like_css(selector):
        return browser_click_text(selector)
    try:
        page.locator(selector).first.click()
        return _ok(f"Clicked: {selector}")
    except Exception as e:
        fallback = browser_click_text(selector)
        return fallback if fallback["success"] else _err(f"Click failed for {selector}", e)


def browser_click_text(text: str = None) -> dict:
    """Click the best element whose visible text / label matches."""
    if not text:
        return _fail("[-] No text provided to click.")
    page = _ensure_page()
    if not page:
        return _no_browser()
    candidates = [
        page.get_by_role("button", name=text, exact=True),
        page.get_by_role("link", name=text, exact=True),
        page.get_by_role("button", name=text),
        page.get_by_role("link", name=text),
        page.get_by_role("menuitem", name=text),
        page.get_by_role("tab", name=text),
        page.get_by_label(text),
        page.get_by_text(text, exact=True),
        page.get_by_text(text),
    ]
    for loc in candidates:
        try:
            visible = loc.locator("visible=true")
            if visible.count() > 0:
                visible.first.click()
                return _ok(f"Clicked text: {text}")
        except Exception:
            continue
    return _fail(f"[-] No clickable element with text '{text}'")


# ══════════════════════════════════════════════════════════════════════
# Accessibility snapshot — the page as the model should see it
# ══════════════════════════════════════════════════════════════════════

_CLICKABLE = ("link", "button", "row", "tab", "menuitem", "option", "checkbox", "radio", "treeitem", "switch",
              "combobox", "gridcell", "listitem")
_snap: dict = {"url": "", "refs": []}     # the last snapshot's numbered elements: [(role, name)]


def snapshot_lines(aria: str) -> tuple[list[str], list[tuple[str, str]]]:
    """Playwright's ARIA snapshot (YAML-like: `- link "2. Add Two Numbers":`) → lines with [n] on everything
    clickable, and the (role, name) behind each number."""
    lines, refs = [], []
    for raw in aria.splitlines():
        m = re.match(r'^(\s*)- (\w+)(?: "((?:[^"\\]|\\.)*)")?(.*)$', raw)
        if not m:
            if raw.strip():
                lines.append(raw.rstrip())
            continue
        indent, role, name, rest = m.group(1), m.group(2), (m.group(3) or "").replace('\\"', '"'), m.group(4)
        if role in _CLICKABLE and name:
            refs.append((role, name))
            lines.append(f"{indent}- [{len(refs)}] {role} \"{name}\"{rest.rstrip(':')}")
        else:
            lines.append(raw.rstrip().rstrip(":"))
    return lines, refs


def browser_snapshot(question: str = "", max_chars: int = 7000) -> dict:
    """The page as an accessibility tree: headings, text, every list row and link — numbered [n] so browser_click_ref
    can click one. With `question`, the parts about it come first (the DOM summary only showed the first 50
    interactive elements: LeetCode's menus and tags, never the problem rows)."""
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        aria = page.locator("body").aria_snapshot(timeout=8000)
    except Exception as e:
        return _err("Snapshot failed", e)
    lines, refs = snapshot_lines(aria)
    _snap.update(url=page.url, refs=refs)
    head = f"PAGE: {page.title()[:100]} — {page.url[:120]}\n"
    if question:
        top = [l.strip() for l in rank_elements([l for l in lines if "[" in l], question, 25)]
        body = "MOST RELEVANT:\n" + "\n".join(top) + "\n\nPAGE TREE:\n"
    else:
        body = ""
    tree = "\n".join(lines)
    text = head + body + tree
    if len(text) > max_chars:
        text = text[:max_chars].rsplit("\n", 1)[0] + f"\n[… {len(lines)} lines in all; ask with a question to get the part you need]"
    return {"success": True, "message": text, "value": text}


def browser_click_ref(ref: int) -> dict:
    """Click element [ref] of the last browser_snapshot, then say where the page went."""
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        n = int(ref)
    except (TypeError, ValueError):
        return _fail("[-] ref must be the number shown as [n] in browser_snapshot")
    if not _snap["refs"] or _snap["url"] != page.url:
        return _fail("[-] Take a browser_snapshot of this page first — the numbers belong to a snapshot.")
    if not 1 <= n <= len(_snap["refs"]):
        return _fail(f"[-] There's no [{n}]; the snapshot has 1–{len(_snap['refs'])}.")
    role, name = _snap["refs"][n - 1]
    before = page.url
    try:
        loc = page.get_by_role(role, name=name, exact=True)
        if loc.count() == 0:
            loc = page.get_by_role(role, name=name)
        loc.first.scroll_into_view_if_needed(timeout=3000)
        loc.first.click(timeout=5000)
        try:
            page.wait_for_load_state("domcontentloaded", timeout=5000)
        except Exception:
            pass
    except Exception as e:
        return _err(f"Couldn't click [{n}] {role} '{name}'", e)
    moved = page.url != before
    return _ok(f"Clicked [{n}] {role} '{name[:80]}'." + (f" The page is now {page.title()[:80]} — {page.url[:120]}."
                                                          if moved else " The address didn't change."))


def browser_click_xpath(xpath: str) -> dict:
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        loc = page.locator(f"xpath={xpath}")
        if loc.count() == 0:
            return _fail(f"[-] Element not found for XPath '{xpath}'")
        loc.first.click()
        return _ok(f"Clicked XPath: {xpath}")
    except Exception as e:
        return _err("XPath click failed", e)


# ══════════════════════════════════════════════════════════════════════
# Typing & keys
# ══════════════════════════════════════════════════════════════════════

def _fill(loc, text: str, clear_first: bool) -> None:
    if clear_first:
        loc.fill(text)
    else:
        loc.click()
        loc.press("End")
        loc.press_sequentially(text)


def browser_type(selector: str = None, text: str = None, clear_first: bool = True) -> dict:
    if not selector:
        return _fail("[-] No selector provided. Use a CSS selector like 'input[name=q]' "
                     "or '#search-box', or use browser_type_by_label to type by visible label.")
    if text is None:
        return _fail("[-] No text provided. Specify the text to type.")
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        loc = page.locator(selector).first
        if loc.count() == 0:
            return _fail(f"[-] Input element not found: {selector}")
        _fill(loc, str(text), clear_first)
        return _ok(f"typed into: {selector}")
    except Exception as e:
        return _err("Type failed", e)


def browser_type_by_label(label_or_placeholder: str, text: str, clear_first: bool = True) -> dict:
    page = _ensure_page()
    if not page:
        return _no_browser()
    label = label_or_placeholder
    for loc in (page.get_by_label(label, exact=True), page.get_by_placeholder(label, exact=True),
                page.get_by_label(label), page.get_by_placeholder(label),
                page.get_by_role("textbox", name=label), page.get_by_role("combobox", name=label),
                page.get_by_role("searchbox", name=label)):
        try:
            if loc.count() > 0:
                _fill(loc.first, str(text), clear_first)
                return _ok(f"Typed into field '{label}'")
        except Exception:
            continue
    return _fail(f"[-] No input found with label/placeholder '{label}'")


# Rows of a list on the page (chats, contacts, search results): their first line is the name
_LIST_ROWS_JS = r"""() => {
    const out = [];
    let rows = [];
    for (const sel of ['[role="row"]', '[role="listitem"]', '[role="option"]', 'li']) {
        rows = [...document.querySelectorAll(sel)].filter(r => r.offsetParent !== null);
        if (rows.length) break;
    }
    rows.forEach((r, i) => {
        const lines = (r.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
        if (!lines.length) return;
        r.setAttribute('data-demascas-row', String(i));
        out.push({i: i, title: lines[0].slice(0, 80), text: lines.slice(0, 3).join(' · ').slice(0, 160)});
    });
    return out.slice(0, 80);
}"""


def browser_list_rows() -> dict:
    """The visible rows of the page's main list (chats, contacts, results): [{i, title, text}]."""
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        rows = page.evaluate(_LIST_ROWS_JS) or []
    except Exception as e:
        return _err("Reading the list failed", e)
    return _ok(f"{len(rows)} rows", rows=rows)


def browser_click_row(index: int) -> dict:
    """Click a row found by browser_list_rows (its data-demascas-row index)."""
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        loc = page.locator(f'[data-demascas-row="{int(index)}"]').first
        loc.scroll_into_view_if_needed(timeout=3000)
        loc.click(timeout=5000)
        return _ok(f"Clicked row {index}")
    except Exception as e:
        return _err("Clicking the row failed", e)


def browser_header_text() -> dict:
    """The text of the main pane's header (an opened chat shows the person's name there)."""
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        t = page.evaluate("""() => { const hs = [...document.querySelectorAll('#main header, main header, header')]
            .filter(h => h.offsetParent !== null); return hs.map(h => (h.innerText || '').trim()).join(' | '); }""")
        return _ok("header", value=t or "")
    except Exception as e:
        return _err("Reading the header failed", e)


_KEY_NAMES = {
    "enter": "Enter", "return": "Enter", "tab": "Tab", "escape": "Escape", "esc": "Escape",
    "backspace": "Backspace", "delete": "Delete", "space": "Space", "home": "Home", "end": "End",
    "pageup": "PageUp", "pagedown": "PageDown", "up": "ArrowUp", "down": "ArrowDown",
    "left": "ArrowLeft", "right": "ArrowRight", "arrowup": "ArrowUp", "arrowdown": "ArrowDown",
    "arrowleft": "ArrowLeft", "arrowright": "ArrowRight",
    "cmd": "Control", "command": "Control", "ctrl": "Control", "control": "Control",
    "option": "Alt", "alt": "Alt", "shift": "Shift", "meta": "Meta",
}


def _playwright_key(key: str) -> str:
    """'cmd+a' → 'Control+a', 'enter' → 'Enter', 'ArrowDown' unchanged."""
    parts = [p.strip() for p in str(key).split("+") if p.strip()]
    return "+".join(_KEY_NAMES.get(p.lower(), p if len(p) > 1 else p) for p in parts)


def browser_press_key(key: str, selector: str = "") -> dict:
    if not key:
        return _fail("[-] No key provided (e.g. 'Enter', 'Tab', 'Escape').")
    page = _ensure_page()
    if not page:
        return _no_browser()
    pw_key = _playwright_key(key)
    try:
        if selector:
            page.locator(selector).first.press(pw_key)
        else:
            page.keyboard.press(pw_key)
        return _ok(f"Pressed {pw_key}")
    except Exception as e:
        return _err("Key press failed", e)


# ══════════════════════════════════════════════════════════════════════
# Scrolling
# ══════════════════════════════════════════════════════════════════════

def browser_scroll(direction: str = "down", pixels: int = 500) -> dict:
    d = (direction or "down").lower()
    px = int(pixels)
    js = {
        "down": f"window.scrollBy(0, {px})", "up": f"window.scrollBy(0, -{px})",
        "left": f"window.scrollBy(-{px}, 0)", "right": f"window.scrollBy({px}, 0)",
        "top": "window.scrollTo(0, 0)", "bottom": "window.scrollTo(0, document.body.scrollHeight)",
    }.get(d)
    if js is None:
        return _fail(f"[-] Invalid direction: {direction}. Use up, down, left, right, top or bottom.")
    result = browser_execute_js(js + "; 'scrolled'")
    return _ok(f"Scrolled {d}") if result["success"] else result


def browser_scroll_to_element(selector: str) -> dict:
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        loc = page.locator(selector).first
        if loc.count() == 0:
            return _fail(f"[-] Element not found: {selector}")
        loc.scroll_into_view_if_needed()
        return _ok(f"Scrolled to: {selector}")
    except Exception as e:
        return _err("Scroll to element failed", e)


# ══════════════════════════════════════════════════════════════════════
# Forms
# ══════════════════════════════════════════════════════════════════════

def browser_fill_form(field_values: str) -> dict:
    """field_values: JSON {"css selector or label": "value", ...}"""
    try:
        values = json.loads(field_values) if isinstance(field_values, str) else dict(field_values)
    except (ValueError, TypeError):
        return _fail("[-] Invalid JSON for field_values")
    results = []
    for field, value in values.items():
        r = browser_type(field, str(value)) if _looks_like_css(field) else browser_type_by_label(field, str(value))
        results.append(f"{field}: {'ok' if r['success'] else 'not found'}")
    ok = any(r.endswith(": ok") for r in results)
    msg = "Form fill results: " + "; ".join(results)
    return _ok(msg) if ok else _fail(msg)


def browser_select_option(selector: str, value: str) -> dict:
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        loc = page.locator(selector).first
        if loc.count() == 0:
            return _fail(f"[-] Select or option not found: {selector} / {value}")
        try:
            loc.select_option(value=value, timeout=2000)
        except Exception:
            loc.select_option(label=value, timeout=2000)
        return _ok(f"Selected '{value}' in {selector}")
    except Exception:
        return _fail(f"[-] Select or option not found: {selector} / {value}")


def browser_check_checkbox(selector: str, check: bool = True) -> dict:
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        loc = page.locator(selector).first
        if loc.count() == 0:
            return _fail(f"[-] Checkbox not found: {selector}")
        loc.set_checked(bool(check))
        return _ok(f"{'Checked' if check else 'Unchecked'}: {selector}")
    except Exception as e:
        return _err("Checkbox failed", e)


def browser_submit_form(selector: str = "form") -> dict:
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        form = page.locator(selector or "form").first
        if form.count() == 0:
            return _fail(f"[-] Form not found: {selector}")
        submit = form.locator("button[type=submit], input[type=submit], button:not([type])")
        if submit.count() > 0:
            submit.first.click()
        else:
            form.evaluate("f => f.requestSubmit ? f.requestSubmit() : f.submit()")
        return _ok(f"Submitted form: {selector}")
    except Exception as e:
        return _err("Submit failed", e)


# ══════════════════════════════════════════════════════════════════════
# Waiting
# ══════════════════════════════════════════════════════════════════════

def browser_wait_for_element(selector: str, timeout: int = 10) -> dict:
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        page.wait_for_selector(selector, timeout=int(float(timeout) * 1000))
        return _ok(f"Element found: {selector}")
    except Exception:
        return _fail(f"[-] Timeout: Element '{selector}' not found after {timeout}s")


def browser_wait_for_page_load(timeout: float = 10.0) -> dict:
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        page.wait_for_load_state("load", timeout=int(float(timeout) * 1000))
        return _ok("Page loaded")
    except Exception:
        return _fail(f"[-] Page did not finish loading within {timeout}s")


def browser_element_exists(selector: str) -> dict:
    """{"success": True, "message": "exists" | "not_found"}."""
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        return _ok("exists" if page.locator(selector).count() > 0 else "not_found")
    except Exception as e:
        return _err("Check failed", e)


# ══════════════════════════════════════════════════════════════════════
# Gmail (draft-only, never auto-send)
# ══════════════════════════════════════════════════════════════════════

_GMAIL = "https://mail.google.com/mail/u/0/"


def _open_gmail() -> Optional[dict]:
    """Make sure the active tab is the Gmail inbox; error dict if not signed in."""
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        if "mail.google.com" not in page.url:
            page.goto(_GMAIL, wait_until="domcontentloaded")
        page.bring_to_front()
        try:
            page.wait_for_selector("div.T-I.T-I-KE.L3, [gh=cm]", timeout=15000)
        except Exception:
            if "accounts.google.com" in page.url or "workspace.google.com" in page.url:
                where = ("your browser" if _mode == "cdp"
                         else "the DEMASCAS browser window (only needed once)")
                return _fail(f"[-] Not signed in to Gmail. Sign in in {where}, then try again.")
            return _fail("[-] Gmail did not finish loading")
    except Exception as e:
        return _err("Could not open Gmail", e)
    return None


def gmail_compose_draft(to: str = "", subject: str = "", body: str = "") -> dict:
    """Open Gmail compose and fill a DRAFT. Never sends."""
    problem = _open_gmail()
    if problem:
        return problem
    page = _page
    try:
        page.locator("div.T-I.T-I-KE.L3, [gh=cm]").first.click()
        page.wait_for_selector("div[aria-label='Message Body'], div[contenteditable=true][role=textbox]",
                               timeout=10000)
        if to:
            field = page.locator("input[aria-label='To recipients'], input[name=to], "
                                 "input[peoplekit-id], textarea[name=to]").first
            field.fill(to)
            field.press("Enter")
        if subject:
            page.locator("input[name=subjectbox]").first.fill(subject)
        if body:
            box = page.locator("div[aria-label='Message Body'], div[contenteditable=true][role=textbox]").first
            box.click()
            box.fill(body)
    except Exception as e:
        return _err("Gmail compose failed", e)
    filled = [f"To={to}"] * bool(to) + [f"Subject={subject}"] * bool(subject) + ["Body=filled"] * bool(body)
    return _ok(f"Gmail draft ready: {', '.join(filled) or 'blank compose'}. Review and click Send manually.")


def gmail_read_email() -> dict:
    """Read the email currently open in Gmail (sender, subject, date, body)."""
    page = _ensure_page()
    if not page:
        return _no_browser()
    if "mail.google.com" not in page.url:
        problem = _open_gmail()
        if problem:
            return problem
        return _fail("[-] Gmail is open but no email is selected. Open an email first.")
    result = browser_execute_js('''
    (function() {
        var subj = document.querySelector('h2.hP');
        var senderEl = document.querySelector('.gD');
        var dateEl = document.querySelector('.g3');
        var bodies = document.querySelectorAll('.a3s.aiL, .a3s');
        if (!subj && !bodies.length) return 'NO_EMAIL';
        return JSON.stringify({
            sender: senderEl ? (senderEl.getAttribute('email') || senderEl.innerText) : '(unknown)',
            subject: subj ? subj.innerText : '(no subject)',
            date: dateEl ? (dateEl.getAttribute('title') || dateEl.innerText) : '',
            body: bodies.length ? bodies[bodies.length - 1].innerText.substring(0, 2000) : ''
        });
    })()''')
    if not result["success"]:
        return result
    if result["value"] == "NO_EMAIL":
        return _fail("[-] No email is open in Gmail. Open an email first.")
    data = json.loads(result["value"])
    return _ok(f"From: {data['sender']}\nSubject: {data['subject']}\nDate: {data['date']}\n\n{data['body']}")


# ══════════════════════════════════════════════════════════════════════
# Assignment mode — read the active tab, write into code editors, fill
# written / MCQ questions, click Run / Submit (actuators/assignment_agent.py)
# ══════════════════════════════════════════════════════════════════════

def browser_is_users_browser() -> dict:
    """Whether we're attached to the user's own browser over CDP (not the DEMASCAS window)."""
    if not _ensure_page():
        return _no_browser()
    return _ok(_mode or "", value=(_mode == "cdp"))


def browser_focus_active_tab() -> dict:
    """Make the tab the user is looking at (focused window's visible tab) the active one."""
    global _page
    if not _ensure_page():
        return _no_browser()
    focused = visible = None
    pages = [p for p in _context.pages if not p.is_closed()
             and not p.url.startswith(("devtools://", "chrome-extension://", "brave://", "chrome://"))]
    # DevTools lists targets most-recently-active first; probe in that order
    try:
        import requests
        order = [t.get("url") for t in requests.get(f"{_CDP_URL}/json/list", timeout=1).json()
                 if t.get("type") == "page"] if _mode == "cdp" else []
    except Exception:
        order = []
    pages.sort(key=lambda p: order.index(p.url) if p.url in order else len(order))
    for p in pages:
        try:
            # Times out on hidden or frozen background tabs instead of hanging
            p.wait_for_function("document.visibilityState === 'visible'", timeout=250)
            has_focus = p.evaluate("document.hasFocus()")
        except Exception:
            continue
        visible = visible or p
        if has_focus:
            focused = p
            break
    pages_all = [p for p in _context.pages if not p.is_closed()]
    _page = focused or visible or (pages_all[-1] if pages_all else _context.new_page())
    try:
        title = _page.title()
    except Exception:
        title = ""
    return _ok(f"Active tab: {title} | {_page.url}", url=_page.url, title=title)


_READ_JS = r"""() => {
    const body = document.body;
    if (!body) return null;
    const clean = s => (s || '').replace(/ /g, ' ').replace(/[ \t]+\n/g, '\n')
                                .replace(/\n{3,}/g, '\n\n').trim();
    // Short label just before an element ("Sample Input 1", "Output", ...)
    const labelOf = el => {
        let n = el;
        for (let d = 0; d < 4 && n; d++) {
            let p = n.previousElementSibling;
            while (p) {
                const t = (p.innerText || '').trim();
                if (t && t.length < 80) return t;
                if (t) break;
                p = p.previousElementSibling;
            }
            n = n.parentElement;
        }
        return '';
    };
    const inEditor = el => !!el.closest('.monaco-editor,.ace_editor,.CodeMirror,.cm-editor');
    const blocks = [...document.querySelectorAll('pre')]
        .filter(el => !inEditor(el) && (el.innerText || '').trim())
        .slice(0, 30)
        .map(el => ({label: labelOf(el), text: el.innerText.replace(/\s+$/, '')}));
    const math = [...document.querySelectorAll(
            'annotation[encoding="application/x-tex"], script[type^="math/tex"]')]
        .map(el => el.textContent.trim()).filter(Boolean).slice(0, 200);
    const images = [...document.querySelectorAll('img, canvas, svg')].filter(el => {
        const r = el.getBoundingClientRect();
        return r.width >= 120 && r.height >= 60 && !inEditor(el);
    });
    // What only screen readers see: badges and icons that carry meaning in an aria-label ("3 unread messages",
    // "Missed voice call", "Pinned") — innerText has just "3" or nothing
    const pageText = body.innerText || '';
    const labels = [];
    for (const el of document.querySelectorAll('[aria-label]')) {
        const l = (el.getAttribute('aria-label') || '').trim();
        if (l.length < 3 || l.length > 120 || pageText.includes(l)) continue;
        if (!/\d|unread|new|missed|mention|pinned|muted|online|typing|delivered|read|sent|failed|error|warning/i.test(l)) continue;
        const row = el.closest('[role="row"],[role="listitem"],li,[role="gridcell"]');
        const ctx = row ? (row.innerText || '').split('\n')[0].trim().slice(0, 60) : '';
        labels.push(ctx ? `${ctx}: ${l}` : l);
        if (labels.length >= 150) break;
    }
    return {
        title: document.title,
        url: location.href,
        text: clean(body.innerText) + (labels.length ? '\n\n[status labels]\n' + [...new Set(labels)].join('\n') : ''),
        blocks: blocks,
        math: math,
        images: images.length,
        image_alts: images.map(el => el.alt || el.getAttribute('aria-label') || '').filter(Boolean).slice(0, 20),
    };
}"""


# Lists that only render the rows on screen (WhatsApp's chats, Gmail, feeds, long problem panes): scroll the pane
# that holds the most text view by view, collect every row's text and status labels, then scroll back.
_SCROLL_READ_JS = r"""async (maxSteps) => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    let best = null, bestLen = 0;
    for (const el of document.querySelectorAll('body *')) {
        if (el.clientHeight < 200 || el.scrollHeight <= el.clientHeight * 1.2) continue;
        const oy = getComputedStyle(el).overflowY;
        if (oy !== 'auto' && oy !== 'scroll') continue;
        if (el.closest('.monaco-editor,.ace_editor,.CodeMirror,.cm-editor')) continue;
        const len = (el.innerText || '').length;
        if (len > bestLen) { best = el; bestLen = len; }
    }
    if (!best) return null;
    const start = best.scrollTop, seen = new Set(), lines = [];
    const take = () => {
        // rows first (a row's lines stay together, with its screen-reader labels: "1 unread message")
        // one kind of row (rows nest: a [role=row] inside a [role=listitem] would be read twice)
        let rows = [];
        for (const sel of ['[role="row"]', '[role="listitem"]', 'li', 'article']) {
            rows = best.querySelectorAll(sel);
            if (rows.length) break;
        }
        const units = rows.length ? rows : [best];
        for (const r of units) {
            const t = (r.innerText || '').trim().replace(/\n+/g, ' · ');
            const labels = [...r.querySelectorAll('[aria-label]')].map(e => e.getAttribute('aria-label'))
                .filter(l => l && l.length < 80 && /\d|unread|missed|new|mention/i.test(l) && !t.includes(l));
            const line = t + (labels.length ? '  [' + [...new Set(labels)].join('; ') + ']' : '');
            if (line.trim() && !seen.has(line)) { seen.add(line); lines.push(line); }
        }
    };
    best.scrollTop = 0; await sleep(350); take();
    let steps = 0, last = -1;
    while (steps < maxSteps && best.scrollTop !== last) {
        last = best.scrollTop;
        best.scrollTop = last + best.clientHeight * 0.85;
        await sleep(350);
        take();
        steps++;
    }
    best.scrollTop = start;
    return {lines: lines, steps: steps, complete: best.scrollTop + best.clientHeight >= best.scrollHeight - 5 || steps < maxSteps};
}"""


def browser_read_scrolled(max_steps: int = 15) -> dict:
    """Scroll the page's main list/pane through and read every row — for lists that only render what's on screen.
    Puts the scroll position back."""
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        r = page.evaluate(_SCROLL_READ_JS, int(max_steps))
    except Exception as e:
        return _err("Scrolled read failed", e)
    if not r or not r.get("lines"):
        return _fail("[-] Nothing to scroll through on this page")
    return _ok(f"Read {len(r['lines'])} rows over {r['steps'] + 1} views", value="\n".join(r["lines"]),
               rows=len(r["lines"]), views=r["steps"] + 1, complete=bool(r.get("complete")))


_AD_FRAME = re.compile(r"doubleclick|googlesyndication|googletagmanager|adservice|recaptcha|"
                       r"youtube\.com/embed|facebook\.com/plugins|disqus|intercom|hotjar|/ads?/", re.I)


def browser_read_assignment(max_chars: int = 30000) -> dict:
    """
    Full read of the active tab for assignment mode: page text of the main
    document and every frame, <pre> blocks with their labels (sample I/O),
    TeX source of rendered math, and whether the statement has figures.
    """
    page = _ensure_page()
    if not page:
        return _no_browser()
    parts, blocks, math, alts, images = [], [], [], [], 0
    title, url = "", page.url
    for i, frame in enumerate(page.frames):
        if i and _AD_FRAME.search(frame.url):
            continue
        try:
            data = frame.evaluate(_READ_JS)
        except Exception:
            continue
        if not data or not data.get("text") or (i and len(data["text"]) < 200):
            continue
        if i == 0:
            title, url = data["title"], data["url"]
        parts.append(data["text"] if i == 0 else f"[frame: {data['url']}]\n{data['text']}")
        blocks += data["blocks"]
        math += data["math"]
        alts += data["image_alts"]
        images += data["images"]
    text = "\n\n".join(parts)[:int(max_chars)]
    if not text:
        return _fail("[-] The active tab has no readable text")
    return _ok(f"Read {len(text)} characters from '{title}'", title=title, url=url, text=text,
               blocks=blocks, math=math, image_alts=alts, has_images=images > 0)


_SCROLLER_JS = r"""() => {
    // The scrollable element holding the most text (problem pane), else the page
    let best = null, bestLen = 0;
    for (const el of document.querySelectorAll('body *')) {
        if (el.clientHeight < 200 || el.scrollHeight <= el.clientHeight + 50) continue;
        const oy = getComputedStyle(el).overflowY;
        if (oy !== 'auto' && oy !== 'scroll') continue;
        if (el.closest('.monaco-editor,.ace_editor,.CodeMirror,.cm-editor')) continue;
        const len = (el.innerText || '').length;
        if (len > bestLen) { best = el; bestLen = len; }
    }
    // A pane holding most of the page text wins; otherwise scroll the page itself
    const root = document.scrollingElement || document.documentElement;
    const pageLen = (document.body.innerText || '').length;
    if ((!best || bestLen < pageLen * 0.3) && root.scrollHeight > innerHeight + 50) best = root;
    if (!best) return null;
    document.querySelectorAll('[data-demascas-scroller]').forEach(e => e.removeAttribute('data-demascas-scroller'));
    best.setAttribute('data-demascas-scroller', '1');
    return {top: best.scrollTop, height: best.scrollHeight, view: best.clientHeight || innerHeight};
}"""


def browser_capture_scroll_screenshots(max_shots: int = 6) -> dict:
    """Scroll through the statement viewport by viewport and screenshot each (base64 PNGs)."""
    import base64
    import time as _time
    page = _ensure_page()
    if not page:
        return _no_browser()
    try:
        info = page.evaluate(_SCROLLER_JS)
        shots = []
        if not info:
            shots.append(base64.b64encode(page.screenshot()).decode())
            return _ok("Captured 1 screenshot", shots=shots)
        step = max(200, int(info["view"] * 0.9))
        pos, last_top, last_png = 0, None, None
        while len(shots) < min(int(max_shots), 12):
            top = page.evaluate("p => { const el = document.querySelector('[data-demascas-scroller]');"
                                " if (!el) return -1; el.scrollTop = p; return el.scrollTop; }", pos)
            if top == last_top:
                break                       # the pane can't scroll further
            _time.sleep(0.4)  # let lazy content / math render
            png = page.screenshot()
            if png == last_png:
                break                       # nothing new came into view
            shots.append(base64.b64encode(png).decode())
            last_top, last_png = top, png
            pos += step
            # lazy-loaded pages grow while scrolling: keep going while there's more below
            height = page.evaluate("() => { const el = document.querySelector('[data-demascas-scroller]');"
                                   " return el ? el.scrollHeight : 0; }") or info["height"]
            if pos >= height:
                break
        page.evaluate("p => { const el = document.querySelector('[data-demascas-scroller]');"
                      " if (el) el.scrollTop = p; }", info["top"])
        return _ok(f"Captured {len(shots)} screenshot(s)", shots=shots)
    except Exception as e:
        return _err("Screenshot capture failed", e)


# ── Code editors ─────────────────────────────────────────────────────

_EDITOR_JS = r"""([op, code]) => {
    const vis = el => el && el.offsetWidth > 0 && el.offsetHeight > 0;
    const first = sel => [...document.querySelectorAll(sel)].find(vis);
    let kind = null, ed = null;
    if (window.monaco && monaco.editor) {
        const eds = monaco.editor.getEditors ? monaco.editor.getEditors() : [];
        ed = eds.find(e => vis(e.getDomNode())) || eds[0];
        if (ed) kind = 'monaco';
        else if (monaco.editor.getModels().length) { kind = 'monaco-model'; ed = monaco.editor.getModels()[0]; }
    }
    if (!kind) { const el = first('.ace_editor'); if (el && el.env && el.env.editor) { kind = 'ace'; ed = el.env.editor; } }
    if (!kind) { const el = first('.CodeMirror'); if (el && el.CodeMirror) { kind = 'codemirror5'; ed = el.CodeMirror; } }
    if (!kind) { const el = first('.cm-content'); const t = el && (el.cmView || el.cmTile);  // cmTile in @codemirror/view >= 6.3x
                 const v = t && (t.view || (t.root && t.root.view));
                 if (v && v.state && v.dispatch) { kind = 'codemirror6'; ed = v; } }
    if (!kind) {
        const ta = [...document.querySelectorAll('textarea')].filter(vis).find(t =>
            /code|source|editor|program|solution/i.test(t.id + ' ' + t.name + ' ' + t.className)
            // monospace alone isn't enough — it's Chrome's default textarea font
            || (t.spellcheck === false && t.getAttribute('spellcheck') === 'false' && /mono/i.test(getComputedStyle(t).fontFamily)));
        if (ta) { kind = 'textarea'; ed = ta; }
    }
    // Editors whose API isn't reachable — pasted into with the keyboard
    if (!kind) { const el = first('.monaco-editor'); if (el) { kind = 'paste:.monaco-editor .view-lines'; } }
    if (!kind) { const el = first('.cm-content,[contenteditable=true][class*=code],[contenteditable=true][class*=editor]');
                 if (el) kind = 'paste:' + (el.classList.contains('cm-content') ? '.cm-content' : '[contenteditable=true]'); }
    if (!kind) return {kind: null};
    if (kind.startsWith('paste:')) return {kind: kind};

    const get = () => {
        if (kind === 'monaco') return ed.getValue();
        if (kind === 'monaco-model') return ed.getValue();
        if (kind === 'ace' || kind === 'codemirror5') return ed.getValue();
        if (kind === 'codemirror6') return ed.state.doc.toString();
        return ed.value;
    };
    if (op === 'set') {
        if (kind === 'monaco') { ed.getModel().setValue(code); ed.focus(); }
        else if (kind === 'monaco-model') ed.setValue(code);
        else if (kind === 'ace') { ed.setValue(code, 1); ed.focus(); }
        else if (kind === 'codemirror5') { ed.setValue(code); ed.focus(); }
        else if (kind === 'codemirror6') ed.dispatch({changes: {from: 0, to: ed.state.doc.length, insert: code}});
        else {  // textarea — native setter so React/Vue see the change
            Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(ed, code);
            ed.dispatchEvent(new Event('input', {bubbles: true}));
            ed.dispatchEvent(new Event('change', {bubbles: true}));
        }
    }
    return {kind: kind, code: get()};
}"""


def _editor_call(op: str, code: str = ""):
    """Run the editor probe in every frame; (frame, result) for the first frame with an editor."""
    page = _ensure_page()
    if not page:
        return None, None
    for frame in page.frames:
        try:
            res = frame.evaluate(_EDITOR_JS, [op, code])
        except Exception:
            continue
        if res and res.get("kind"):
            return frame, res
    return None, None


def browser_editor_detect() -> dict:
    """Find the code editor on the page: monaco / ace / codemirror5 / codemirror6 / textarea / paste:*."""
    if not _ensure_page():
        return _no_browser()
    _, res = _editor_call("get")
    if not res:
        return _fail("[-] No code editor found on the page")
    return _ok(f"Code editor: {res['kind']}", kind=res["kind"], code=res.get("code", ""))


def browser_editor_get_code() -> dict:
    if not _ensure_page():
        return _no_browser()
    _, res = _editor_call("get")
    if not res:
        return _fail("[-] No code editor found on the page")
    if res["kind"].startswith("paste:"):
        return _fail(f"[-] Editor ({res['kind']}) has no readable API")
    return _ok(res["code"], kind=res["kind"], value=res["code"])


def browser_editor_set_code(code: str) -> dict:
    """
    Replace the editor's whole content with `code`. Uses the editor's own API
    when reachable (no auto-indent / auto-closed brackets); otherwise focuses
    the editor, selects all and pastes from the clipboard.
    """
    page = _ensure_page()
    if not page:
        return _no_browser()
    frame, res = _editor_call("set", code)
    if not res:
        return _fail("[-] No code editor found on the page")
    kind = res["kind"]
    if not kind.startswith("paste:"):
        return _ok(f"Code written via {kind} API", kind=kind, value=res["code"],
                   verified=_norm_code(res["code"]) == _norm_code(code))
    try:
        from actuators.system_control_linux import set_clipboard
        frame.locator(kind[len("paste:"):]).first.click()
        page.keyboard.press("Control+a")
        page.keyboard.press("Delete")
        if set_clipboard(code).startswith("[-]"):
            page.keyboard.insert_text(code)  # one input event — no per-key auto-format
        else:
            page.keyboard.press("Control+v")
        return _ok(f"Code pasted into {kind[6:]}", kind=kind, value="", verified=False)
    except Exception as e:
        return _err("Could not write into the editor", e)


def _norm_code(s: str) -> str:
    return "\n".join(line.rstrip() for line in (s or "").replace("\r\n", "\n").strip().split("\n"))


_LANG_JS = r"""() => {
    const LANG = /^\s*(python|pypy|c\+\+|cpp|c|java|javascript|node|kotlin|go|rust|c#|ruby|swift|typescript|php|scala)\b/i;
    const vis = el => el && el.offsetWidth > 0 && el.offsetHeight > 0;
    for (const s of document.querySelectorAll('select')) {
        if (!vis(s)) continue;
        const opts = [...s.options].map(o => o.text.trim());
        if (opts.filter(t => LANG.test(t)).length >= 2) {
            document.querySelectorAll('[data-demascas-lang]').forEach(e => e.removeAttribute('data-demascas-lang'));
            s.setAttribute('data-demascas-lang', '1');
            return {kind: 'select', current: s.options[s.selectedIndex] ? s.options[s.selectedIndex].text.trim() : '', options: opts};
        }
    }
    const cands = [...document.querySelectorAll('[role=combobox],[aria-haspopup],button,[class*=select],[class*=dropdown]')]
        .filter(el => vis(el) && LANG.test((el.innerText || '').trim()) && (el.innerText || '').trim().length < 40);
    if (cands.length) {
        document.querySelectorAll('[data-demascas-lang]').forEach(e => e.removeAttribute('data-demascas-lang'));
        cands[0].setAttribute('data-demascas-lang', '1');
        return {kind: 'dropdown', current: cands[0].innerText.trim(), options: []};
    }
    return null;
}"""


def browser_get_language_options() -> dict:
    """The language picker near the code editor: current language and (for <select>) the options."""
    page = _ensure_page()
    if not page:
        return _no_browser()
    for frame in page.frames:
        try:
            res = frame.evaluate(_LANG_JS)
        except Exception:
            continue
        if res:
            return _ok(f"Language: {res['current']}", **res)
    return _fail("[-] No language selector found")


def _lang_score(option: str, wanted: str) -> int:
    o, w = option.lower(), wanted.lower().replace("cpp", "c++")
    if w in ("python", "python3", "python 3"):
        return 3 if re.search(r"python\s*3|python3", o) else 2 if "pypy3" in o or "pypy 3" in o \
            else 1 if "python" in o else 0
    if w in ("c++", "c++17", "c++20"):
        m = re.search(r"c\+\+\s*(\d+)", o) or re.search(r"cpp\s*(\d+)", o)
        return (10 + int(m.group(1))) if m else (5 if "c++" in o or "cpp" in o else 0)
    return 2 if o.strip() == w else 1 if o.startswith(w) else 0


def browser_set_language(language: str) -> dict:
    """Pick `language` (e.g. 'python', 'c++', 'java') in the editor's language selector."""
    page = _ensure_page()
    if not page:
        return _no_browser()
    for frame in page.frames:
        try:
            res = frame.evaluate(_LANG_JS)
        except Exception:
            continue
        if not res:
            continue
        if _lang_score(res["current"], language) > 0:
            return _ok(f"Language already {res['current']}", current=res["current"])
        try:
            if res["kind"] == "select":
                best = max(res["options"], key=lambda o: _lang_score(o, language))
                if _lang_score(best, language) == 0:
                    return _fail(f"[-] '{language}' is not offered ({', '.join(res['options'][:8])})")
                frame.locator("[data-demascas-lang]").select_option(label=best)
                return _ok(f"Language set to {best}", current=best)
            frame.locator("[data-demascas-lang]").click()
            page.wait_for_timeout(400)
            opts = frame.locator("[role=option],li,[class*=option],[class*=item]").locator("visible=true")
            texts = [t.strip() for t in opts.all_inner_texts()]
            scored = [(i, _lang_score(t, language)) for i, t in enumerate(texts) if len(t) < 40]
            scored = [s for s in scored if s[1] > 0]
            if not scored:
                page.keyboard.press("Escape")
                return _fail(f"[-] '{language}' not found in the language dropdown")
            i = max(scored, key=lambda s: s[1])[0]
            opts.nth(i).click()
            return _ok(f"Language set to {texts[i]}", current=texts[i])
        except Exception as e:
            return _err("Could not change language", e)
    return _fail("[-] No language selector found")


# ── Written answers & MCQs ───────────────────────────────────────────

_QUESTIONS_JS = r"""(fi) => {
    const vis = el => el && el.offsetWidth > 0 && el.offsetHeight > 0;
    const txt = el => (el ? (el.innerText || el.textContent || '') : '').replace(/\s+/g, ' ').trim();
    const skip = el => el.closest('.monaco-editor,.ace_editor,.CodeMirror,.cm-editor,header,nav,footer,[role=search]')
        || el.type === 'search' || el.type === 'hidden' || el.type === 'password' || el.getAttribute('role') === 'searchbox';
    const labelFor = el => {
        if (el.id) { const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]'); if (l) return txt(l); }
        const wrap = el.closest('label'); if (wrap) return txt(wrap);
        return el.getAttribute('aria-label') || el.getAttribute('data-value') || el.value || '';
    };
    // Question text: legend / heading / nearest preceding text of the container
    const promptOf = box => {
        const h = box.querySelector('legend,[role=heading],h1,h2,h3,h4,h5,h6,.question,[class*=question-text],[class*=title]');
        if (h && txt(h)) return txt(h).slice(0, 600);
        let p = box.previousElementSibling;
        while (p && !txt(p)) p = p.previousElementSibling;
        return (p ? txt(p) : txt(box)).slice(0, 600);
    };
    document.querySelectorAll('[data-demascas-q],[data-demascas-opt]').forEach(e => {
        e.removeAttribute('data-demascas-q'); e.removeAttribute('data-demascas-opt'); });
    const qs = []; const used = new Set();
    const add = (kind, box, opts, field) => {
        const id = 'f' + fi + 'q' + qs.length;
        if (field) { field.setAttribute('data-demascas-q', id); used.add(field); }
        opts.forEach((o, i) => { o.setAttribute('data-demascas-opt', id + '-' + i); used.add(o); });
        qs.push({id: id, kind: kind, prompt: promptOf(box), options: opts.map(o => labelFor(o) || txt(o))});
    };
    // Google-Forms style ARIA widgets
    for (const box of document.querySelectorAll('[role=listitem],[role=radiogroup],[role=group]')) {
        const radios = [...box.querySelectorAll('[role=radio]')].filter(o => !used.has(o));
        const checks = [...box.querySelectorAll('[role=checkbox]')].filter(o => !used.has(o));
        if (radios.length >= 2) add('radio', box, radios, null);
        else if (checks.length >= 2) add('checkbox', box, checks, null);
    }
    // Native radio / checkbox groups by name
    const groups = {};
    for (const el of document.querySelectorAll('input[type=radio],input[type=checkbox]')) {
        if (used.has(el) || skip(el) || !el.name) continue;
        (groups[el.type + ':' + el.name] = groups[el.type + ':' + el.name] || []).push(el);
    }
    for (const [key, els] of Object.entries(groups)) {
        if (els.length < 2 && key.startsWith('radio')) continue;
        let box = els[0].closest('fieldset') || els[0].parentElement;
        while (box && !els.every(e => box.contains(e))) box = box.parentElement;
        add(key.split(':')[0], box || document.body, els, null);
    }
    // Free-text answers
    for (const el of document.querySelectorAll('textarea,input[type=text],input:not([type]),input[type=number],[contenteditable=true],select')) {
        if (used.has(el) || skip(el) || !vis(el)) continue;
        const kind = el.tagName === 'SELECT' ? 'select' : el.tagName === 'TEXTAREA' || el.isContentEditable ? 'textarea' : 'text';
        const box = el.closest('[role=listitem],fieldset,.question,[class*=question]') || el.parentElement;
        const before = qs.length;
        add(kind, box, [], el);
        const q = qs[before];
        if (kind === 'select') q.options = [...el.options].map(o => o.text.trim()).filter(Boolean);
        let own = '';
        if (el.id) { const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]'); if (l) own = txt(l); }
        own = own || (el.closest('label') ? txt(el.closest('label')) : '')
                  || el.getAttribute('aria-label') || el.placeholder || '';
        if (own) q.prompt = own.slice(0, 600);
    }
    return qs.filter(q => q.prompt || q.options.length);
}"""

_question_frames: dict = {}


def browser_get_questions() -> dict:
    """Discover answerable questions (text, textarea, radio, checkbox, select) on the active tab."""
    page = _ensure_page()
    if not page:
        return _no_browser()
    _question_frames.clear()
    questions = []
    for fi, frame in enumerate(page.frames):
        try:
            found = frame.evaluate(_QUESTIONS_JS, fi)
        except Exception:
            continue
        for q in found or []:
            _question_frames[q["id"]] = frame
            questions.append(q)
    return _ok(f"Found {len(questions)} question(s)", questions=questions)


def _best_option(options: list, answer: str) -> int:
    import difflib
    norm = lambda s: re.sub(r"\s+", " ", re.sub(r"^\(?[a-dA-D1-9][\).:]\s+", "", str(s))).strip().lower()
    a = norm(answer)
    best, best_score = -1, 0.0
    for i, o in enumerate(options):
        o_n = norm(o)
        if not o_n:
            continue
        score = 1.0 if o_n == a else 0.9 if (a and (a in o_n or o_n in a)) else \
            difflib.SequenceMatcher(None, a, o_n).ratio()
        if score > best_score:
            best, best_score = i, score
    return best if best_score >= 0.6 else -1


def browser_answer_question(question_id: str, answer) -> dict:
    """
    Answer one question from browser_get_questions. `answer` is text for
    text/textarea, the option text for radio/select, or a list of option
    texts for checkbox.
    """
    page = _ensure_page()
    if not page:
        return _no_browser()
    frame = _question_frames.get(question_id)
    if frame is None:
        return _fail(f"[-] Unknown question id {question_id} — call browser_get_questions first")
    try:
        field = frame.locator(f'[data-demascas-q="{question_id}"]')
        if field.count():
            tag = field.first.evaluate("e => e.tagName")
            if tag == "SELECT":
                opts = field.first.evaluate("e => [...e.options].map(o => o.text.trim())")
                i = _best_option(opts, answer)
                if i < 0:
                    return _fail(f"[-] '{answer}' matches no option")
                field.first.select_option(index=i)
                return _ok(f"Selected '{opts[i]}'")
            field.first.fill(str(answer))
            return _ok(f"Answered {question_id}")
        opts = frame.locator(f'[data-demascas-opt^="{question_id}-"]')
        labels = [(o.get_attribute("aria-label") or o.get_attribute("data-value")
                   or o.evaluate("e => { const l = e.id && document.querySelector('label[for=\"' + CSS.escape(e.id) + '\"]');"
                                 " return (l || e.closest('label') || e).innerText || e.value || ''; }")).strip()
                  for o in opts.all()]
        answers = answer if isinstance(answer, list) else [answer]
        picked = []
        for a in answers:
            i = _best_option(labels, a)
            if i < 0:
                continue
            el = frame.locator(f'[data-demascas-opt="{question_id}-{i}"]').first
            checked = el.evaluate("e => e.checked === true || e.getAttribute('aria-checked') === 'true'")
            if not checked:
                el.click(force=True)
            picked.append(labels[i])
        if not picked:
            return _fail(f"[-] '{answer}' matches none of: {'; '.join(labels[:6])}")
        return _ok(f"Picked {', '.join(picked)}")
    except Exception as e:
        return _err(f"Could not answer {question_id}", e)


# ── Run / Submit buttons and their output ────────────────────────────

def browser_click_button_by_text(candidates: list) -> dict:
    """Click the first visible, enabled button whose whole label matches one of `candidates` (in order)."""
    page = _ensure_page()
    if not page:
        return _no_browser()
    for text in candidates:
        pattern = re.compile(rf"^\s*{re.escape(text)}\s*$", re.I)
        for frame in page.frames:
            for loc in (frame.get_by_role("button", name=pattern),
                        frame.locator("input[type=submit],input[type=button]").filter(has_text=pattern),
                        frame.locator("button,[role=button],a").filter(has_text=pattern)):
                try:
                    vis = loc.locator("visible=true")
                    for i in range(min(vis.count(), 3)):
                        el = vis.nth(i)
                        if el.is_enabled():
                            el.click()
                            return _ok(f"Clicked '{text}'", clicked=text)
                except Exception:
                    continue
    return _fail(f"[-] No button labelled {', '.join(repr(c) for c in candidates)}")


_OUTPUT_JS = r"""() => {
    const vis = el => el && el.offsetWidth > 0 && el.offsetHeight > 0;
    const out = [];
    for (const el of document.querySelectorAll('[class*=output],[id*=output],[class*=result],[id*=result],'
            + '[class*=verdict],[class*=console],[class*=status],[class*=testcase],[data-e2e-locator*=result]')) {
        if (!vis(el) || el.closest('.monaco-editor,.ace_editor,.CodeMirror,.cm-editor')) continue;
        if ([...out].some(o => o.el.contains(el))) continue;
        const t = (el.innerText || '').trim();
        if (t && t.length < 5000) out.push({el: el, t: t});
    }
    return out.map(o => o.t).join('\n---\n').slice(0, 8000);
}"""


def browser_read_run_output() -> dict:
    """Text of the output / result / verdict panels (after clicking Run or Submit)."""
    page = _ensure_page()
    if not page:
        return _no_browser()
    texts = []
    for frame in page.frames:
        try:
            t = frame.evaluate(_OUTPUT_JS)
        except Exception:
            continue
        if t:
            texts.append(t)
    text = "\n---\n".join(texts)
    return _ok(text or "(no output panel text)", value=text)


# ══════════════════════════════════════════════════════════════════════
# Web lookups in a background tab — Google + AI Overview, JS page rendering
# (actuators/howto_agent.py, actuators/web_scraper.py). The user's active tab
# and window focus are never touched.
# ══════════════════════════════════════════════════════════════════════

def _background_page():
    """A new tab opened behind the user's current one (CDP), else a normal new page."""
    if _mode == "cdp" and _browser is not None:
        try:
            cdp = _browser.new_browser_cdp_session()
            with _context.expect_page(timeout=5000) as info:
                cdp.send("Target.createTarget", {"url": "about:blank", "background": True})
            cdp.detach()
            return info.value
        except Exception:
            pass
    return _context.new_page()


_MAIN_TEXT_JS = r"""() => {
    const pick = document.querySelector('main, article, [role=main]') || document.body;
    return {title: document.title, text: (pick.innerText || '').replace(/\n{3,}/g, '\n\n').trim()};
}"""


def browser_render_text(url: str, max_chars: int = 8000) -> dict:
    """Load `url` in a background tab with JavaScript and return its main text."""
    if not _ensure_page():
        return _no_browser()
    page = None
    try:
        page = _background_page()
        page.goto(_normalize_url(url), wait_until="domcontentloaded")
        try:
            page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            pass
        data = page.evaluate(_MAIN_TEXT_JS)
        text = data["text"][:int(max_chars)]
        return _ok(f"Rendered {len(text)} characters", value=text, title=data["title"])
    except Exception as e:
        return _err(f"Could not render {url}", e)
    finally:
        if page is not None and not page.is_closed():
            page.close()


_GOOGLE_JS = r"""(max) => {
    const txt = el => (el && el.innerText || '').trim();
    const head = (document.body.innerText || '').slice(0, 4000);
    const blocked = location.pathname.startsWith('/sorry') || /unusual traffic|not a robot/i.test(head)
        || location.hostname.startsWith('consent.');
    // AI Overview: climb from its heading to the largest block that doesn't reach the organic results
    let aio = '';
    const heads = [...document.querySelectorAll('h1,h2,h3,[role=heading],span,div')]
        .filter(e => e.children.length <= 2 && /^AI Overview$/i.test(txt(e)));
    for (const h of heads.slice(0, 5)) {
        let box = h;
        while (box.parentElement && box.parentElement !== document.body
               && !box.parentElement.querySelector('#rso a h3, a h3[class]')) box = box.parentElement;
        const t = txt(box);
        if (t.length > aio.length) aio = t;
    }
    aio = aio.replace(/^AI Overview\s*/i, '')
             .replace(/\n(Show (more|all)|AI responses may include mistakes\.?|Learn more|Dive deeper in AI Mode)[^\n]*/gi, '')
             .trim();
    // Organic results
    const seen = new Set(), results = [];
    for (const h3 of document.querySelectorAll('#rso a h3, #search a h3')) {
        const a = h3.closest('a');
        if (!a || !a.href || seen.has(a.href) || /^https?:\/\/(www\.)?google\./.test(a.href)) continue;
        seen.add(a.href);
        let block = a;
        for (let i = 0; i < 6 && block.parentElement; i++) {
            block = block.parentElement;
            if (txt(block).length > txt(a).length + 60) break;
        }
        results.push({title: txt(h3), url: a.href,
                      snippet: txt(block).replace(txt(a), '').replace(/\s+/g, ' ').trim().slice(0, 400)});
        if (results.length >= max) break;
    }
    return {blocked: blocked, ai_overview: aio.slice(0, 6000), results: results};
}"""


_AIO_PLACEHOLDER = re.compile(r"^\W*(thinking|searching|generating|analy[sz]ing|loading)\b", re.I)


def browser_google_search(query: str, max_results: int = 6) -> dict:
    """
    Search Google in a background tab and read Google's AI Overview (when shown)
    plus the organic results: {"ai_overview", "results": [{title, url, snippet}], "blocked"}.
    """
    import urllib.parse
    if not _ensure_page():
        return _no_browser()
    page = None
    try:
        page = _background_page()
        page.goto("https://www.google.com/search?hl=en&q=" + urllib.parse.quote_plus(query),
                  wait_until="domcontentloaded")
        try:  # the AI Overview streams in after the results
            page.wait_for_function("() => [...document.querySelectorAll('h1,h2,[role=heading],span')]"
                                   ".some(e => /^AI Overview$/i.test((e.innerText || '').trim()))", timeout=6000)
            has_aio = True
        except Exception:
            has_aio = False
        data = page.evaluate(_GOOGLE_JS, int(max_results))
        if has_aio:
            # Wait for the answer itself: placeholders ("Thinking", "Searching") gone and text stable
            last, expanded = None, False
            for _ in range(20):  # ≤ 10 s
                aio = data["ai_overview"]
                streaming = len(aio) < 150 or _AIO_PLACEHOLDER.search(aio[:80])
                if not streaming and aio == last:
                    if expanded:
                        break
                    more = page.get_by_role("button", name=re.compile(r"^Show more", re.I)).locator("visible=true")
                    if more.count():
                        try:
                            more.first.click(timeout=1500)
                        except Exception:
                            pass
                    expanded = True
                last = aio
                page.wait_for_timeout(500)
                data = page.evaluate(_GOOGLE_JS, int(max_results))
            if _AIO_PLACEHOLDER.search(data["ai_overview"][:80]) or len(data["ai_overview"]) < 80:
                data["ai_overview"] = ""  # never finished — don't hand placeholders to the LLM
        if data["blocked"]:
            return _fail("[-] Google asked for a captcha / consent") | {"blocked": True, "ai_overview": "", "results": []}
        return _ok(f"Google: {len(data['results'])} results" + (", AI Overview" if data["ai_overview"] else ""),
                   **data)
    except Exception as e:
        return _err("Google search failed", e) | {"blocked": False, "ai_overview": "", "results": []}
    finally:
        if page is not None and not page.is_closed():
            page.close()


# ── Thread affinity ──────────────────────────────────────────────────
# Playwright's sync API only works on the thread that started it, but the
# Flask tool server handles every request on a new thread.  All public
# browser functions therefore run on one dedicated worker thread; calls made
# from that thread (one tool calling another) run directly.

_worker = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="playwright")
_worker_ident: List[int] = []
_worker.submit(lambda: _worker_ident.append(threading.get_ident())).result()


def _on_browser_thread(func):
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        if threading.get_ident() in _worker_ident:
            return func(*args, **kwargs)
        return _worker.submit(func, *args, **kwargs).result()
    return wrapper


for _name, _obj in list(globals().items()):
    if (callable(_obj) and getattr(_obj, "__module__", None) == __name__
            and _name.startswith(("browser_", "gmail_"))):
        globals()[_name] = _on_browser_thread(_obj)
