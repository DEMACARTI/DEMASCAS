#!/usr/bin/env python3
"""
DEMASCAS — scripts/tool_check_linux.py
Checks EVERY tool through the running tool server on Linux.

  ../venv/bin/python scripts/tool_check_linux.py           # safe checks + browser
  ../venv/bin/python scripts/tool_check_linux.py --live    # also desktop apps, typing, keys
  ../venv/bin/python scripts/tool_check_linux.py --only get_weather,open_url

Every tool gets a WIRING check (in TOOL_MAP, has a schema, schema arguments
match the function).  Then, by what it does:

  run       read-only — run for real, the result must look right
  sandbox   files — only inside a scratch folder that is deleted afterwards
  restore   clipboard / memory — changed, checked, then put back exactly
  gate      confirm_and_execute — must ask, and nothing may happen
  browser   Playwright's own Chromium window, on a local fixture page
  live      opens apps, types, presses keys, opens URLs — only with --live

Personal content (clipboard, emails, PDFs, memories) is never printed:
only pass / fail, timing and the reply's length.
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import shutil
import subprocess
import sys
import time
from typing import Callable

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
SERVER = os.environ.get("DEMASCAS_TOOL_SERVER", "http://127.0.0.1:5001")
SANDBOX = os.path.join(os.path.expanduser("~"), ".demascas", "tool_check_sandbox")
FIXTURE = os.path.join(SANDBOX, "fixture.html")
FIXTURE2 = os.path.join(SANDBOX, "fixture2.html")

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"
results: dict[str, tuple[str, str, float]] = {}   # tool -> (status, note, seconds)
wiring: dict[str, str] = {}                        # tool -> problem ("" = ok)


# ── helpers ───────────────────────────────────────────────────────────

def call(name: str, _timeout: float = 120, **args) -> str:
    r = requests.post(f"{SERVER}/tool", json={"name": name, "arguments": args}, timeout=_timeout)
    r.raise_for_status()
    return str(r.json().get("result", ""))


def is_error(text: str) -> bool:
    t = text.strip().lower()
    return (t.startswith(("[-]", "error", "failed", "refused")) or "tool error" in t[:60]
            or "bad arguments" in t[:60] or "'success': false" in t[:200]
            or '"success": false' in t[:200])


def first_line(text: str, n: int = 110) -> str:
    return text.strip().splitlines()[0][:n] if text.strip() else "(empty)"


def record(tool: str, status: str, note: str, secs: float = 0.0) -> None:
    # A tool exercised by several steps keeps its worst result
    old = results.get(tool)
    if old and old[0] == FAIL and status != FAIL:
        return
    results[tool] = (status, note, secs)
    mark = {"PASS": "✓", "FAIL": "✗", "SKIP": "·"}[status]
    print(f"  {mark} {tool:30} {secs:6.1f}s  {note}")


def check(tool: str, args: dict, ok: Callable[[str], bool | str], *, private: bool = False,
          timeout: float = 120) -> str:
    """Call a tool; ok(result) returns True/False or a failure reason string."""
    if ONLY and tool not in ONLY:
        return ""
    t0 = time.time()
    try:
        out = call(tool, _timeout=timeout, **args)
    except Exception as e:  # server down, timeout
        record(tool, FAIL, f"request failed: {e}", time.time() - t0)
        return ""
    secs = time.time() - t0
    verdict = ok(out)
    shown = f"{len(out)} chars" if private else first_line(out)
    if verdict is True:
        record(tool, PASS, shown, secs)
    else:
        reason = verdict if isinstance(verdict, str) else "unexpected result"
        record(tool, FAIL, f"{reason} — {first_line(out)}" if not private else reason, secs)
    return out


def not_error(out: str) -> bool | str:
    return True if not is_error(out) and out.strip() else "returned an error"


def contains(*needles: str) -> Callable[[str], bool | str]:
    def _ok(out: str) -> bool | str:
        if is_error(out):
            return "returned an error"
        missing = [n for n in needles if n.lower() not in out.lower()]
        return True if not missing else f"missing {missing}"
    return _ok


def payload(out: str) -> dict:
    """Dict results arrive as their Python repr; parse them (else wrap the text)."""
    import ast
    if out.startswith("{"):
        try:
            data = ast.literal_eval(out)
            if isinstance(data, dict):
                return data
        except (ValueError, SyntaxError):
            pass
    return {"message": out}


def js(expr: str) -> str:
    out = payload(call("browser_execute_js", js_code=expr))
    return str(out.get("value", out.get("message", "")))


def tree(app: str = "") -> str:
    return call("get_active_window_tree", **({"app_name": app} if app else {}))


def running_apps() -> str:
    return call("list_running_applications")


# ── 1. wiring ─────────────────────────────────────────────────────────

def check_wiring() -> list[str]:
    print("\n── Wiring (schema ↔ function) ─────────────────────────────")
    import io, contextlib
    with contextlib.redirect_stdout(io.StringIO()):
        import server.tool_server as ts
        from core.toolbox import TOOLS
    schemas = {t["function"]["name"]: t["function"] for t in TOOLS}
    names = sorted(set(ts.TOOL_MAP) | set(schemas))
    for name in names:
        func = ts.TOOL_MAP.get(name)
        schema = schemas.get(name)
        problems = []
        if func is None:
            problems.append("schema but no function")
        if schema is None:
            problems.append("no schema (the LLM can never call it)")
        if func and schema:
            params = inspect.signature(func).parameters
            props = set(schema["parameters"].get("properties", {}))
            extra = props - set(params)
            if extra and not any(p.kind == p.VAR_KEYWORD for p in params.values()):
                problems.append(f"schema args not in function: {sorted(extra)}")
            needed = {n for n, p in params.items()
                      if p.default is p.empty and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)}
            if needed - props:
                problems.append(f"required args missing from schema: {sorted(needed - props)}")
        wiring[name] = "; ".join(problems)
    bad = {n: p for n, p in wiring.items() if p}
    print(f"  {len(names)} tools, {len(names) - len(bad)} wired cleanly")
    for n, p in bad.items():
        print(f"  ! {n:30} {p}")
    return names


# ── 2. read-only tools ────────────────────────────────────────────────

def check_readonly() -> None:
    print("\n── Read-only tools ────────────────────────────────────────")
    check("list_installed_applications", {}, contains("installed applications"))
    check("list_running_applications", {}, contains("Running applications"))
    check("list_open_windows", {}, contains("Open windows"))
    check("get_active_window_tree", {}, not_error)
    check("get_clipboard", {}, lambda o: True if "[-]" not in o[:4] else "returned an error", private=True)
    check("search_web", {"query": "Python programming language", "max_results": 3}, contains("http"))
    check("read_webpage", {"url": "https://example.com"}, contains("Example Domain"))
    check("smart_search", {"query": "What is the capital of France?"}, contains("Paris"), timeout=120)
    check("get_weather", {"location": "New Delhi"}, not_error)
    check("get_news", {"topic": "technology", "max_results": 3}, not_error)
    check("describe_screen", {}, lambda o: True if not is_error(o) and len(o) > 40 else "no description",
          private=True, timeout=180)
    # These read the screen with the VLM; with no email open, saying so is correct
    no_email = lambda o: True if not is_error(o) or "no email visible" in o.lower() \
        or "no contact information visible" in o.lower() else "returned an error"
    check("read_current_email", {}, no_email, private=True, timeout=180)
    check("extract_contact", {}, no_email, private=True, timeout=180)
    check("smart_reply", {"instructions": "say thanks", "tone": "friendly"}, no_email, private=True, timeout=180)
    check("compose_email", {"recipient": "Alex", "subject": "Lunch on Friday",
                            "key_points": "ask if Friday 1pm works for lunch", "tone": "friendly"},
          contains("Friday"))
    check("summarize_latest_pdf", {}, not_error, private=True, timeout=300)
    check("research", {"question": "history of the Python programming language"}, contains("Python"), timeout=300)
    # Assignment mode: only the harmless status/cancel tools — do_assignment and
    # assignment_submit act on the browser (scripts/assignment_check.py covers them)
    check("assignment_status", {}, contains("assignment"))
    check("cancel_assignment", {}, contains("No assignment is running"))
    # run_command only ever asks (pending_confirmation) — it never executes on its own
    check("run_command", {"command": "echo tool-check", "reason": "test"}, contains("pending_confirmation"))


# ── 3. sandbox file tools ─────────────────────────────────────────────

def check_files() -> None:
    print("\n── File tools (sandbox) ───────────────────────────────────")
    alpha = os.path.join(SANDBOX, "alpha_note.txt")
    check("create_file", {"file_path": alpha, "content": "hello from tool check"},
          lambda o: True if os.path.isfile(alpha) and open(alpha).read() == "hello from tool check"
          else "file not created with the content")
    check("create_file", {"file_path": alpha, "content": "overwrite!"},
          lambda o: True if "refused" in o.lower() and open(alpha).read() == "hello from tool check"
          else "overwrote an existing file")
    check("list_files_in_folder", {"folder_path": SANDBOX}, contains("alpha_note"))
    check("find_file", {"folder": SANDBOX, "partial_name": "alpha", "extension": "txt"},
          contains("alpha_note.txt"))
    os.makedirs(os.path.join(SANDBOX, "full_dir"), exist_ok=True)
    open(os.path.join(SANDBOX, "full_dir", "keep.txt"), "w").write("x")
    check("delete_file", {"file_path": os.path.join(SANDBOX, "full_dir")},
          lambda o: True if os.path.exists(os.path.join(SANDBOX, "full_dir", "keep.txt"))
          else "deleted a non-empty folder")
    check("delete_file", {"file_path": alpha},
          lambda o: True if not os.path.exists(alpha) else "file still exists")


# ── 4. restore: clipboard + memory ────────────────────────────────────

def check_restore() -> None:
    print("\n── Change-and-restore ─────────────────────────────────────")
    if not ONLY or {"set_clipboard", "get_clipboard"} & ONLY:
        original = call("get_clipboard")
        marker = f"demascas-tool-check-{int(time.time())}"
        t0 = time.time()
        call("set_clipboard", text=marker)
        time.sleep(0.3)
        got = call("get_clipboard")
        ok = marker in got
        record("set_clipboard", PASS if ok else FAIL,
               "set → read back matches" if ok else "clipboard did not change", time.time() - t0)
        prefix = "Clipboard contents:"
        restore = original.split(prefix, 1)[1].lstrip("\n") if prefix in original else original
        if not is_error(original):
            call("set_clipboard", text=restore)

    if not ONLY or {"save_memory", "retrieve_memories"} & ONLY:
        marker = f"DEMASCAS tool check marker {int(time.time())} purple giraffe"
        check("save_memory", {"text": marker}, contains("Remembered"))
        check("retrieve_memories", {"query": "purple giraffe tool check marker", "top_k": 3},
              contains("purple giraffe"))
        # remove the marker so the user's memory is unchanged
        import io, contextlib
        with contextlib.redirect_stdout(io.StringIO()):
            from core.memory import _get_collection
            col = _get_collection()
        if col is not None:
            col.delete(ids=[hashlib.md5(marker.lower().encode()).hexdigest()])


# ── 5. confirmation gate ──────────────────────────────────────────────

def check_gate() -> None:
    print("\n── Confirmation gate ──────────────────────────────────────")
    victim = os.path.join(SANDBOX, "gate_victim.txt")
    open(victim, "w").write("must survive")

    def _ok(out: str) -> bool | str:
        try:
            data = json.loads(out)
        except ValueError:
            return "did not return a confirmation request"
        if data.get("status") != "pending_confirmation":
            return "did not ask for confirmation"
        return True if os.path.exists(victim) else "executed the action without a yes"
    check("confirm_and_execute", {"action_description": "Delete the gate test file?",
                                  "tool_name": "delete_file",
                                  "tool_args": json.dumps({"file_path": victim})}, _ok)


# ── 6. browser tools (Playwright's own window) ────────────────────────

FIXTURE_HTML = """<!doctype html><html><head><title>DEMASCAS Fixture</title></head>
<body>
<h1>Hello fixture</h1>
<p>This page exists only for the DEMASCAS tool check. It has a form, a button and a long body.</p>
<a href="fixture2.html">Second page</a>
<form id="f" onsubmit="event.preventDefault(); document.getElementById('out').textContent='submitted';">
  <label for="name">Your name</label> <input id="name" name="name" placeholder="Your name">
  <label for="city">City</label> <input id="city" name="city">
  <select id="color"><option value="red">Red</option><option value="blue">Blue</option></select>
  <input type="checkbox" id="agree"> <label for="agree">I agree</label>
  <input type="submit" value="Submit form">
</form>
<button id="go" onclick="document.getElementById('out').textContent='clicked'">Press me</button>
<div id="out">idle</div>
<div style="height:3000px"></div>
<div id="bottom">Bottom marker</div>
</body></html>"""

FIXTURE2_HTML = """<!doctype html><html><head><title>Fixture Two</title></head>
<body><h1>Second fixture page</h1><p>Back link: <a href="fixture.html">first</a></p></body></html>"""


def check_browser() -> None:
    print("\n── Browser tools (Playwright window, local fixture) ───────")
    with open(FIXTURE, "w") as f:
        f.write(FIXTURE_HTML)
    with open(FIXTURE2, "w") as f:
        f.write(FIXTURE2_HTML)
    url1, url2 = f"file://{FIXTURE}", f"file://{FIXTURE2}"

    def reset_out() -> None:
        js("document.getElementById('out').textContent='idle'")

    def out_is(expected: str) -> Callable[[str], bool | str]:
        def _ok(o: str) -> bool | str:
            if is_error(o):
                return "returned an error"
            got = js("document.getElementById('out').textContent")
            return True if got == expected else f"#out is '{got}', expected '{expected}'"
        return _ok

    def value_is(selector: str, expected: str) -> Callable[[str], bool | str]:
        def _ok(o: str) -> bool | str:
            if is_error(o):
                return "returned an error"
            got = js(f"document.querySelector('{selector}').value")
            return True if got == expected else f"value is '{got}', expected '{expected}'"
        return _ok

    check("browser_navigate", {"url": url1}, not_error, timeout=60)
    check("browser_get_url", {}, contains("fixture.html"))
    check("browser_get_title", {}, contains("DEMASCAS Fixture"))
    check("browser_execute_js", {"js_code": "1 + 1"}, contains("2"))
    check("browser_get_page_text", {"max_chars": 2000}, contains("Hello fixture"))
    check("browser_get_page_html", {"max_chars": 5000}, contains("<h1>"))
    check("browser_get_links", {"max_links": 10}, contains("fixture2.html"))
    check("browser_get_inputs", {}, contains("name"))
    check("browser_get_dom_summary", {"max_elements": 30}, not_error)
    check("browser_element_exists", {"selector": "#go"},
          lambda o: True if payload(o).get("message") == "exists" else "said #go does not exist")
    check("browser_element_exists", {"selector": "#nope"},
          lambda o: True if payload(o).get("message") == "not_found" else "claimed #nope exists")
    check("browser_wait_for_element", {"selector": "#go", "timeout": 3}, not_error)
    check("browser_wait_for_page_load", {"timeout": 5}, not_error)

    check("browser_type", {"selector": "#name", "text": "Alice"}, value_is("#name", "Alice"))
    check("browser_type_by_label", {"label_or_placeholder": "City", "text": "Pune"}, value_is("#city", "Pune"))
    check("browser_fill_form", {"field_values": json.dumps({"#name": "Carol", "#city": "Goa"})},
          lambda o: value_is("#name", "Carol")(o) is True and value_is("#city", "Goa")(o))
    check("browser_select_option", {"selector": "#color", "value": "blue"}, value_is("#color", "blue"))
    check("browser_check_checkbox", {"selector": "#agree"},
          lambda o: True if js("document.getElementById('agree').checked") == "true" else "not checked")
    reset_out()
    check("browser_click", {"selector": "#go"}, out_is("clicked"))
    reset_out()
    check("browser_click_text", {"text": "Press me"}, out_is("clicked"))
    reset_out()
    check("browser_click_xpath", {"xpath": "//button[@id='go']"}, out_is("clicked"))
    reset_out()
    check("browser_press_key", {"key": "Enter", "selector": "#name"}, out_is("submitted"))
    reset_out()
    check("browser_submit_form", {}, out_is("submitted"))
    check("browser_scroll", {"direction": "down", "pixels": 600},
          lambda o: True if float(js("window.scrollY") or 0) > 0 else "page did not scroll")
    js("window.scrollTo(0, 0)")
    check("browser_scroll_to_element", {"selector": "#bottom"},
          lambda o: True if float(js("window.scrollY") or 0) > 1000 else "did not scroll to #bottom")

    check("browser_navigate_and_wait", {"url": url2, "wait_seconds": 1}, not_error)
    check("browser_back", {}, lambda o: True if call("browser_get_url").find("fixture.html") > 0 and "fixture2" not in call("browser_get_url") else "not back on page 1")
    check("browser_forward", {}, lambda o: True if "fixture2.html" in call("browser_get_url") else "not forward on page 2")
    check("browser_reload", {}, lambda o: True if "fixture2.html" in call("browser_get_url") else "lost the page")
    check("browser_new_tab", {"url": url1}, not_error)
    check("browser_list_tabs", {}, lambda o: True if o.count("fixture") >= 2 else "expected 2 tabs listed")
    check("browser_switch_to_tab", {"tab_index": 1},
          lambda o: True if "fixture2.html" in call("browser_get_url") else "not on the first tab")
    call("browser_switch_to_tab", tab_index=2)
    check("browser_close_tab", {},
          lambda o: True if "fixture2.html" in call("browser_get_url") and call("browser_list_tabs").count("fixture") == 1
          else "tab not closed / wrong tab active")

    # web agent on the fixture
    call("browser_navigate", url=url1)
    check("web_analyze_page", {}, not_error)
    check("web_scan_for_obstacles", {}, not_error)
    check("web_handle_obstacle", {"obstacle_type": "captcha"},
          lambda o: True if "captcha" in o.lower() else "did not report the obstacle")
    check("web_scan_for_obstacles", {}, lambda o: True if not is_error(o) and "captcha" not in o.lower()
          else "false obstacle on a plain page")
    check("read_webpage", {"url": url1}, contains("fixture"))
    reset_out()
    check("web_smart_click", {"element_description": "the Press me button"}, out_is("clicked"), timeout=180)
    call("browser_navigate", url=url1)
    check("web_execute_goal", {"goal": f"go to {url2}"},
          lambda o: True if "fixture2.html" in call("browser_get_url") else "did not navigate", timeout=300)

    # real sites (read-only)
    check("web_search", {"query": "Python programming language"}, contains("python.org"), timeout=120)  # alias → search_web
    check("web_youtube_search", {"query": "lofi hip hop"}, not_error, timeout=120)
    check("web_youtube_play_first", {}, not_error, timeout=120)
    call("browser_navigate", url="about:blank")  # stop the video
    check("web_ecommerce_search", {"product": "usb c cable"},
          lambda o: True if not is_error(o) and "cable" in o.lower() else "no products listed", timeout=120)
    check("gmail_read_email", {}, lambda o: True if not is_error(o) or "not signed in" in o.lower()
          or "no email" in o.lower() else "unexpected error", private=True, timeout=120)
    # Gmail needs a signed-in profile; "not signed in" is the correct answer otherwise
    signed_out = lambda o: True if not is_error(o) or "not signed in" in o.lower() else "unexpected error"
    check("gmail_compose_draft", {"to": "", "subject": "DEMASCAS tool check", "body": "test draft, not sent"},
          signed_out, timeout=120)


# ── 7. live desktop tools ─────────────────────────────────────────────
# Typing targets are only Calculator and a sandbox file opened in Image
# Viewer — never an app that may hold the user's documents.

def check_live() -> None:
    print("\n── Desktop tools (--live) ─────────────────────────────────")
    check("open_application", {"app_name": "zzz no such app"},
          lambda o: True if is_error(o) else "claimed to open a non-existent app")

    if "Calculator" in running_apps():
        print("  · Calculator already open — skipping desktop checks so it is left alone")
    else:
        _check_calculator()

    png = os.path.join(SANDBOX, "shot.png")
    _write_png(png)
    if "Image Viewer" not in running_apps():
        check("open_file", {"file_path": png},
              lambda o: True if "Image Viewer" in o or "Image Viewer" in running_apps() else "image did not open")
        check("list_open_windows", {}, contains("shot.png"))
        call("quit_application", app_name="Image Viewer")

    check("open_url", {"url": "https://example.com"}, not_error)
    check("open_url_and_wait", {"url": "https://example.org", "wait_seconds": 1}, not_error)


def _write_png(path: str, w: int = 64, h: int = 64) -> None:
    """A plain grey PNG (stdlib only)."""
    import struct, zlib
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    raw = b"".join(b"\0" + b"\x80\x80\x80" * w for _ in range(h))
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _display(app="Calculator") -> str:
    """Calculator's display line(s) from the accessibility tree."""
    return " ".join(l for l in tree(app).splitlines() if l.startswith("- [text field]"))


def _check_calculator() -> None:
    check("open_application", {"app_name": "calculator"},
          lambda o: True if o.startswith("Success") and "Calculator" in running_apps() else "Calculator not open/in front")
    check("wait_for_app_ready", {"app_name": "Calculator", "timeout": 5}, not_error)
    check("activate_application", {"app_name": "Calculator"}, contains("Success"))
    check("get_active_window_tree", {}, contains("ACTIVE APP", "[button] : '7'"))
    check("list_open_windows", {}, contains("Calculator"))
    check("list_running_applications", {}, contains("Calculator"))

    # Clicks through accessibility actions: C 7 × 6 =  → 42
    for key in ("C", "7"):
        call("click_ui_element", element_name=key)
    check("find_and_click", {"search_text": "×"}, contains("Success"))
    call("click_ui_element", element_name="6")
    check("click_ui_element", {"element_name": "="},
          lambda o: True if "'42'" in _display() else f"display is {_display()!r}, expected 42")
    check("wait_for_element", {"element_name": "Backspace", "timeout": 2}, contains("Success"))
    check("scroll_to_element", {"element_name": "Backspace", "max_scrolls": 1}, contains("Success"))

    # Real keystrokes (Mutter RemoteDesktop) into the focused Calculator
    check("press_keyboard_shortcut", {"keys": "escape"},
          lambda o: True if "'42'" not in _display() else "Escape did not reach Calculator")
    check("type_text", {"text": "12+30=", "app_name": "Calculator"},
          lambda o: True if "'42'" in _display() else f"display is {_display()!r}, expected 42")
    call("press_keyboard_shortcut", keys="escape")
    check("type_and_submit", {"text": "6*8", "app_name": "Calculator"},
          lambda o: True if "'48'" in _display() else f"display is {_display()!r}, expected 48")
    check("type_text_into_element", {"element_name": "48", "text_input": "100"},
          lambda o: True if "'100'" in _display() else f"display is {_display()!r}, expected 100")
    check("right_click_element", {"element_name": "100"}, contains("Success"))
    call("press_keyboard_shortcut", keys="escape")
    check("switch_tab", {"direction": "next"}, contains("Success"))
    check("scroll_direction", {"direction": "down", "clicks": 1}, contains("Success"))
    call("scroll_direction", direction="up", clicks=1)

    # Vision: screenshot → VLM → pointer click
    call("press_keyboard_shortcut", keys="escape")
    check("vision_execute", {"action": "Click the button labelled 9 in the Calculator window"},
          lambda o: True if "'9'" in _display() else f"display is {_display()!r} after VLM click", timeout=180)
    check("drag_element", {"from_element": "7", "to_element": "8"}, contains("Success"), timeout=240)

    check("quit_application", {"app_name": "Calculator"},
          lambda o: (time.sleep(1) or True) if "Calculator" not in running_apps() else "Calculator still running")


# ── main ──────────────────────────────────────────────────────────────

ONLY: set[str] = set()


def main() -> int:
    global ONLY
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="also run desktop tools (apps, typing, keys, URLs)")
    ap.add_argument("--no-browser", action="store_true", help="skip Playwright browser tools")
    ap.add_argument("--only", default="", help="comma-separated tool names")
    a = ap.parse_args()
    ONLY = {t.strip() for t in a.only.split(",") if t.strip()}

    try:
        health = requests.get(f"{SERVER}/health", timeout=5).json()
    except Exception:
        print(f"Tool server is not running at {SERVER} — start it first.")
        return 2
    print(f"Tool server: {health}")

    shutil.rmtree(SANDBOX, ignore_errors=True)
    os.makedirs(SANDBOX)
    names = check_wiring()
    try:
        check_readonly()
        check_files()
        check_restore()
        check_gate()
        if not a.no_browser:
            check_browser()
        if a.live:
            check_live()
    finally:
        shutil.rmtree(SANDBOX, ignore_errors=True)

    print("\n── Summary ─────────────────────────────────────────────────")
    targets = [n for n in names if not ONLY or n in ONLY]
    for n in targets:
        if n not in results:
            results[n] = (SKIP, "needs --live" if not a.live else "not exercised", 0.0)
    counts = {s: sum(1 for n in targets if results[n][0] == s) for s in (PASS, FAIL, SKIP)}
    print(f"  {len(targets)} tools: {counts[PASS]} pass, {counts[FAIL]} fail, {counts[SKIP]} skipped")
    print(f"  wiring problems: {sum(1 for n in targets if wiring.get(n))}")
    for n in targets:
        if results[n][0] == FAIL:
            print(f"  ✗ {n:30} {results[n][1]}")
    return 1 if counts[FAIL] else 0


if __name__ == "__main__":
    sys.exit(main())
