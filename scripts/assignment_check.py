#!/usr/bin/env python3
"""
DEMASCAS — scripts/assignment_check.py
Checks assignment mode against local fixture pages (scripts/fixtures/):
reading the page, every code-editor kind, language picker, Run / Submit
buttons, and written / MCQ answering.

A throwaway headless Chromium with its own debugging port stands in for
your Brave, so nothing in your real browser is touched.

  ../venv/bin/python scripts/assignment_check.py          # browser layer only
  ../venv/bin/python scripts/assignment_check.py --agent  # + full agent runs (needs Ollama models)
"""

import functools
import http.server
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
FIXTURES = os.path.join(ROOT, "scripts", "fixtures")
CDP_PORT = 9333

from actuators import browser_linux as br  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append(ok)
    print(f"  {'✅' if ok else '❌'} {name}" + (f" — {detail}" if detail and not ok else ""))


def serve() -> int:
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=FIXTURES)
    handler.log_message = lambda *a: None
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd.server_address[1]


def start_chromium() -> subprocess.Popen:
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        exe = p.chromium.executable_path
    profile = tempfile.mkdtemp(prefix="demascas_check_")
    # --no-sandbox: Ubuntu's AppArmor blocks Chromium's user-namespace sandbox
    # (Playwright's own launcher passes it too); this browser only loads the fixtures
    proc = subprocess.Popen([exe, "--headless=new", "--no-sandbox", f"--remote-debugging-port={CDP_PORT}",
                             f"--user-data-dir={profile}", "--window-size=1400,900", "about:blank"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    proc.profile = profile
    import requests
    for _ in range(50):
        try:
            if requests.get(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=0.5).ok:
                return proc
        except requests.RequestException:
            time.sleep(0.2)
    raise SystemExit("Chromium didn't start")


def open_fixture(base: str, name: str) -> None:
    br.browser_navigate(f"{base}/{name}")
    for _ in range(360):  # editors load from CDNs (Monaco's bundle can be slow)
        r = br.browser_execute_js("(window.__ready !== false) && document.readyState === 'complete' && "
                                  "!!(window.ace || window.monaco || window.CodeMirror || "
                                  "document.querySelector('.cm-content,textarea,form'))")
        if r.get("value") == "true":
            break
        time.sleep(0.25)
    time.sleep(0.5)


CODE = 'int main() {\n    int t;\n    if (t > 0) { return 1; }\n    return 0;\n}\n'


def check_code_page(base, name, kind):
    print(f"\n── {name} ({kind})")
    open_fixture(base, name)
    tab = br.browser_focus_active_tab()
    check("active tab is the fixture", name in tab.get("url", ""), tab["message"])
    page = br.browser_read_assignment()
    check("statement read", "Add Two Numbers" in page.get("text", ""), page["message"])
    from actuators.assignment_agent import _pair_samples
    samples = _pair_samples(page.get("blocks", []))
    check("sample I/O paired", samples == [{"input": "2\n1 2\n30 40", "output": "3\n70"}], str(samples))
    check("TeX captured", any("\\le T" in m for m in page.get("math", [])), str(page.get("math")))
    det = br.browser_editor_detect()
    check(f"editor detected as {kind}", det.get("kind") == kind, det["message"])
    w = br.browser_editor_set_code(CODE)
    check("code written (verified)", w["success"] and w.get("verified"), w["message"])
    got = br.browser_editor_get_code()
    check("read-back identical (no auto-indent / brackets)",
          br._norm_code(got.get("value", "")) == br._norm_code(CODE), repr(got.get("value", ""))[:120])
    lang = br.browser_get_language_options()
    check("language picker found", lang["success"], lang["message"])
    sl = br.browser_set_language("python")
    check("language switched to Python", "Python" in sl.get("current", ""), sl["message"])
    from actuators.assignment_agent import _site_run
    verdict, out = _site_run(samples)
    check("Run clicked and output judged as pass", verdict == "pass", f"{verdict}: {out[:80]}")
    sub = br.browser_click_button_by_text(["Submit"])
    flag = br.browser_execute_js("String(window.__submitted)").get("value")
    check("Submit button found (fixture only)", sub["success"] and flag == "true", sub["message"])


def check_quiz(base):
    print("\n── quiz.html (written + MCQ)")
    open_fixture(base, "quiz.html")
    br.browser_focus_active_tab()
    qs = br.browser_get_questions().get("questions", [])
    kinds = sorted(q["kind"] for q in qs)
    check("6 questions found", kinds == ["checkbox", "radio", "radio", "select", "text", "textarea"], str(kinds))
    by_prompt = {q["prompt"][:2]: q for q in qs}
    answers = {"1.": "Network layer", "2.": ["TCP", "UDP"], "3.": "443", "4.": "Router",
               "5.": "DNS translates domain names into IP addresses."}
    for key, ans in answers.items():
        q = by_prompt.get(key)
        res = br.browser_answer_question(q["id"], ans) if q else {"success": False, "message": "missing"}
        check(f"answered question {key[0]}", res["success"], res["message"])
    state = br.browser_execute_js("""JSON.stringify({
        q1: document.querySelector('[role=radio][aria-checked=true]')?.dataset.value,
        q2: [...document.querySelectorAll('input[name=q2]:checked')].map(e => e.value),
        q3: document.querySelector('input[name=q3]:checked')?.value,
        q4: document.getElementById('q4').value,
        q5: document.getElementById('q5').value.length > 10 })""").get("value")
    import json
    s = json.loads(state)
    check("page state matches answers",
          s == {"q1": "Network layer", "q2": ["tcp", "udp"], "q3": "443", "q4": "Router", "q5": True}, state)
    from actuators.assignment_agent import _PERSONAL
    name_q = [q for q in qs if q["kind"] == "text"]
    check("name field recognised as personal", bool(name_q) and bool(_PERSONAL.search(name_q[0]["prompt"])),
          str(name_q))


def check_screenshots(base):
    print("\n── scrolled screenshots")
    open_fixture(base, "code_ace.html")
    shots = br.browser_capture_scroll_screenshots(max_shots=3)
    check("screenshots captured", shots["success"] and len(shots.get("shots", [])) >= 1, shots["message"])


def run_agent(base, name, expect_kind):
    from actuators import assignment_agent as ag
    from core import announcements
    print(f"\n── agent on {name}")
    open_fixture(base, name)
    br.browser_execute_js("window.__submitted = false")
    announcements.drain()
    print("   ", ag.do_assignment("do this assignment for me in python"))
    deadline = time.time() + 600
    pending = None
    while time.time() < deadline and ag._thread.is_alive():
        time.sleep(2)
        for item in announcements.drain():
            print(f"    📣 {item['speech']}")
            pending = pending or item.get("pending_tool")
    for item in announcements.drain():
        print(f"    📣 {item['speech']}")
        pending = pending or item.get("pending_tool")
    check(f"agent finished as {expect_kind}", ag._job["kind"] == expect_kind, ag.assignment_status())
    check("asked before submitting", pending == "assignment_submit", ag.assignment_status())
    flag = br.browser_execute_js("String(window.__submitted)").get("value")
    check("did NOT submit on its own", flag == "false")
    if expect_kind == "coding":
        code = br.browser_editor_get_code().get("value", "")
        ok, report = ag._run_samples(code, "python", [{"input": "2\n1 2\n30 40", "output": "3\n70"}])
        check("code in the editor passes the sample", ok is True, report)


def main():
    port = serve()
    base = f"http://127.0.0.1:{port}"
    chrome = start_chromium()
    br._CDP_URL = f"http://127.0.0.1:{CDP_PORT}"
    try:
        attached = br.browser_is_users_browser()
        check("attached over CDP", attached.get("value") is True, attached["message"])
        for name, kind in [("code_ace.html", "ace"), ("code_monaco.html", "monaco"),
                           ("code_cm5.html", "codemirror5"), ("code_cm6.html", "codemirror6"),
                           ("code_iframe.html", "textarea")]:
            check_code_page(base, name, kind)
        check_quiz(base)
        check_screenshots(base)
        if "--agent" in sys.argv:
            run_agent(base, "code_ace.html", "coding")
            run_agent(base, "quiz.html", "quiz")
    finally:
        br.browser_cleanup()
        chrome.terminate()
        chrome.wait(timeout=10)
        shutil.rmtree(chrome.profile, ignore_errors=True)
    print(f"\n{sum(results)}/{len(results)} checks passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
