"""
DEMASCAS — actuators/assignment_agent.py
"Do this assignment for me" — reads the assignment open in the user's
browser tab, works out what is asked, answers it and puts the answer in the
right place: code into the page's code editor, written answers into text
boxes, MCQ options clicked. Never submits on its own — it asks first.

Pipeline (one background job at a time, progress spoken via core.announcements):
  READ        full page text + frames + sample blocks + TeX; scrolled
              screenshots → VLM when the statement relies on figures
  UNDERSTAND  coding (code editor on the page) or quiz (written / MCQ fields)
  SOLVE       coding: coder model → local sample tests (Python / C++) → retry
              quiz:   text model answers every question as JSON
  WRITE       editor API (Monaco / Ace / CodeMirror / textarea) or paste;
              form fields filled / options clicked
  TEST        coding: clicks the site's Run button and checks the output
  CONFIRM     "Should I submit?" → daemon yes/no → assignment_submit()

Needs the user's Brave started with --remote-debugging-port=9222
(scripts/enable_brave_debugging.sh). Linux only for now.
"""

import json
import os
import re
import resource
import subprocess
import sys
import tempfile
import threading
import time

import requests

from core import announcements, llm
from core.llm import chat as _chat, json_from as _json_from

_IS_LINUX = sys.platform.startswith("linux")
if _IS_LINUX:
    from actuators import browser_linux as br

_TEXT_MODEL = llm.TEXT_MODEL
_lease = {"now": None}    # the model slot while a job runs (core/specialists/slot.py): the `code` role model
_PAGE_CHARS = 20000       # page text sent to the model
MAX_ATTEMPTS = 3          # solve → test → fix rounds for code
_RUN_BUTTONS = ["Run", "Run Code", "Run Tests", "Run Test", "Test", "Compile & Run", "Run & Test",
                "Test Run", "Execute"]
_SUBMIT_BUTTONS = ["Submit", "Submit Code", "Submit Solution", "Submit Answers", "Submit Assignment",
                   "Submit Quiz", "Turn in", "Hand in"]
_PERSONAL = re.compile(r"^\W*(your\s+)?(full\s+|first\s+|last\s+)?(name|e-?mail( address| id)?|"
                       r"roll( no\.?| number)?|registration( no\.?| number)?|enrol?ment( no\.?| number)?|"
                       r"student id|phone( number)?|mobile( number)?|section|class|batch)\W*$", re.I)
_FIGURE_WORDS = re.compile(r"\b(figure|diagram|image|picture|shown below|graph below|illustrat)", re.I)

_job = {"state": "idle", "detail": "", "title": "", "kind": "", "started": 0.0}
_job_lock = threading.Lock()
_cancel = threading.Event()
_thread = None


class _Cancelled(Exception):
    pass


class _Stop(Exception):
    """Ends the job with a spoken message."""


def _set(state: str, detail: str = "", speak: str = None) -> None:
    with _job_lock:
        _job["state"], _job["detail"] = state, detail
    print(f"[📝 ASSIGNMENT] {state}: {detail}")
    if speak:
        announcements.push(speak)


def _check_cancel() -> None:
    if _cancel.is_set():
        raise _Cancelled()


def _code_model() -> str:
    """The coder to call without the slot: DEMASCAS_CODE_MODEL, else the `code` role, else whatever is installed."""
    from core.specialists import slot
    installed = slot._installed()
    for m in (os.environ.get("DEMASCAS_CODE_MODEL"), slot.role_model("code"), llm.TROUBLE_MODEL, _TEXT_MODEL):
        if m and (not installed or m in installed):
            return m
    return _TEXT_MODEL


def _ask(system: str, user: str, max_tokens: int = 2500, temperature: float = 0.2) -> str:
    """One call to the coding model — through the job's slot lease when it has one."""
    lease = _lease["now"]
    if lease is not None:
        return lease.chat(system, user, think=False, max_tokens=max_tokens, temperature=temperature, timeout=600)
    return _chat(_code_model(), system, user, max_tokens=max_tokens, temperature=temperature)


def _take_slot(tier: str = "code") -> None:
    """Borrow a model — "code": the coding model (qwen3-coder); "mid": the 9B (understanding a screen, writing an
    answer — loads in seconds, not a minute). One big model at a time; the 4B steps aside until the job ends."""
    try:
        from core.specialists import slot
        if slot.SLOT.busy():
            _set("waiting", "the thinking model is busy", speak="Another job is using the big model; I'll start "
                                                                "as soon as it's free.")
        if tier != "mid":
            _set("loading", "loading the coding model")
        want = os.environ.get("DEMASCAS_CODE_MODEL") or slot.role_model("code")
        if tier == "mid":
            _lease["now"] = slot.SLOT.acquire("screen_task", "mid", skill="understand", timeout=900)
        else:
            _lease["now"] = slot.SLOT.acquire("assignment", "big", skill="code", prefer=want, timeout=900)
    except Exception as e:
        print(f"[📝 ASSIGNMENT] no model slot ({e}) — calling {_code_model()} directly")
        _lease["now"] = None


def _use_coder() -> None:
    """Move a held lease to the coding model (a screen task that turned out to be code)."""
    lease = _lease["now"]
    if lease is None:
        return
    from core.specialists import slot
    want = os.environ.get("DEMASCAS_CODE_MODEL") or slot.role_model("code")
    if lease.model != want:
        try:
            _set("loading", "loading the coding model")
            lease.upgrade("big", prefer=want)
        except Exception as e:
            print(f"[📝 ASSIGNMENT] couldn't load the coder ({e}) — staying on {lease.model}")


def _give_slot_back() -> None:
    lease, _lease["now"] = _lease["now"], None
    if lease is not None:
        lease.slot.release(lease)          # unloads the coder, re-warms the everyday model


# ══════════════════════════════════════════════════════════════════════
# READ
# ══════════════════════════════════════════════════════════════════════

def _cdp_reachable() -> bool:
    try:
        return requests.get(f"{br._CDP_URL}/json/version", timeout=1.5).ok
    except requests.RequestException:
        return False


def _attach_users_browser() -> None:
    if not _cdp_reachable():
        raise _Stop("I can't see your browser. Run scripts/enable_brave_debugging.sh once, "
                    "then fully close and reopen Brave, and ask me again.")
    if br.browser_is_users_browser().get("value") is not True:
        br.browser_cleanup()  # was driving the DEMASCAS window — reattach to Brave
        if br.browser_is_users_browser().get("value") is not True:
            raise _Stop("I couldn't attach to your Brave browser.")


def _read_page(instructions: str) -> dict:
    tab = br.browser_focus_active_tab()
    if not tab["success"]:
        raise _Stop("I couldn't find your active browser tab.")
    page = br.browser_read_assignment()
    if not page["success"]:
        raise _Stop("I couldn't read anything on the current tab.")
    page["extra"] = ""
    text = page["text"]
    if len(text) < 400 or (page["has_images"] and _FIGURE_WORDS.search(text)):
        _set("reading", "little text or figures on the page — reading screenshots too")
        from sensors.vision import vision_query
        shots = br.browser_capture_scroll_screenshots(max_shots=4).get("shots", [])
        for i, shot in enumerate(shots, 1):
            _check_cancel()
            desc = vision_query(
                "This is part of an assignment or programming problem. Transcribe everything that "
                "belongs to it exactly: statement, formulas, sample inputs/outputs, and describe any "
                "figure precisely. Ignore menus, ads and navigation.", shot, max_tokens=800)
            if not desc.startswith("[-]"):
                page["extra"] += f"\n[screenshot {i}]\n{desc}"
    return page


def _page_context(page: dict) -> str:
    parts = [f"Page title: {page['title']}\nURL: {page['url']}\n\nPage text:\n{page['text'][:_PAGE_CHARS]}"]
    if page["blocks"]:
        parts.append("Preformatted blocks on the page:\n" + "\n".join(
            f"[{b['label'] or 'block'}]\n{b['text']}" for b in page["blocks"][:16]))
    if page["math"]:
        parts.append("TeX source of formulas on the page:\n" + "\n".join(page["math"][:60]))
    if page.get("extra"):
        parts.append("Transcribed from screenshots:" + page["extra"])
    return "\n\n".join(parts)


# ══════════════════════════════════════════════════════════════════════
# CODING
# ══════════════════════════════════════════════════════════════════════

_LANG_ALIASES = [
    (re.compile(r"\bc\s*\+\s*\+|\bcpp\b|\bc plus plus\b", re.I), "cpp"),
    (re.compile(r"\bpython\b|\bpypy\b", re.I), "python"),
    (re.compile(r"\bjava\b(?!\s*script)", re.I), "java"),
    (re.compile(r"\bjavascript\b|\bnode\b|\bjs\b", re.I), "javascript"),
]
_LANG_NAMES = {"cpp": "C++17", "python": "Python 3", "java": "Java", "javascript": "JavaScript (Node.js)"}
_LANG_PICK = {"cpp": "c++", "python": "python", "java": "java", "javascript": "javascript"}


def _detect_language(instructions: str, current: str) -> str:
    for text in (instructions, current):
        for rx, lang in _LANG_ALIASES:
            if text and rx.search(text):
                return lang
    return "python"


def _pair_samples(blocks: list) -> list:
    ins, outs = [], []
    for b in blocks:
        label = b["label"].lower()
        if "input" in label:
            ins.append(b["text"])
        elif "output" in label:
            outs.append(b["text"])
    return [{"input": i, "output": o} for i, o in zip(ins, outs)]


def _understand_problem(page: dict, instructions: str, starter: str) -> dict:
    reply = _ask("You extract programming problems from web pages. Reply with one JSON object only.",
                 f"The user said: \"{instructions}\"\n\n{_page_context(page)}\n\n"
                 f"Starter code currently in the page's editor:\n{starter[:3000] or '(empty)'}\n\n"
                 "Return JSON with keys: title, statement, input_format, output_format, constraints, "
                 "samples (list of {\"input\": str, \"output\": str}, copied exactly), "
                 "function_only (true if the starter code requires completing a given function/class "
                  "instead of a full stdin/stdout program).",
                 max_tokens=2000, temperature=0.0)
    spec = _json_from(reply) or {}
    if not spec.get("statement"):
        spec["statement"] = page["text"][:8000]
    exact = _pair_samples(page["blocks"])
    if exact:
        spec["samples"] = exact  # exact text beats the model's copy
    spec["samples"] = [s for s in spec.get("samples") or []
                       if isinstance(s, dict) and "input" in s and "output" in s]
    spec["title"] = spec.get("title") or page["title"]
    return spec


def _write_code(spec: dict, lang: str, starter: str, prev_code: str, feedback: str) -> str:
    io_rule = ("Complete the starter code below; keep its class/function signatures exactly and do not "
               "read stdin yourself." if spec.get("function_only") else
               "Write a complete program that reads from standard input and writes to standard output "
               "exactly in the required format (no prompts, no extra text).")
    samples = "\n".join(f"Sample {i}\nInput:\n{s['input']}\nOutput:\n{s['output']}"
                        for i, s in enumerate(spec["samples"], 1))
    user = (f"Problem: {spec['title']}\n\n{spec['statement']}\n\n"
            f"Input format: {spec.get('input_format', '')}\nOutput format: {spec.get('output_format', '')}\n"
            f"Constraints: {spec.get('constraints', '')}\n\n{samples}\n\n"
            f"Language: {_LANG_NAMES[lang]}. {io_rule}\n")
    if starter.strip():
        user += f"\nStarter code:\n```\n{starter[:3000]}\n```\n"
    if feedback:
        user += (f"\nYour previous solution was wrong:\n{feedback[:2500]}\n\n"
                 f"Previous code:\n```\n{prev_code}\n```\nFind the bug and write the corrected full solution.")
    reply = _ask("You are an expert competitive programmer. Think about edge cases and the constraints, "
                 "then write a correct, efficient solution. Reply with exactly one fenced code block.",
                 user, max_tokens=2500)
    blocks = re.findall(r"```[\w+#-]*\n(.*?)```", reply, re.S)
    return (max(blocks, key=len) if blocks else reply).strip("\n") + "\n"


def _tokens_match(got: str, want: str) -> bool:
    a, b = got.split(), want.split()
    if len(a) != len(b):
        return False
    for x, y in zip(a, b):
        if x == y or x.lower() == y.lower():
            continue
        try:
            fx, fy = float(x), float(y)
        except ValueError:
            return False
        if abs(fx - fy) > 1e-6 * max(1.0, abs(fy)):
            return False
    return True


def _limits() -> None:
    resource.setrlimit(resource.RLIMIT_CPU, (5, 5))
    resource.setrlimit(resource.RLIMIT_AS, (1 << 30, 1 << 30))


def _run_samples(code: str, lang: str, samples: list):
    """(passed | None if it can't be tested locally, report)."""
    if lang not in ("python", "cpp") or not samples:
        return None, "not tested locally"
    with tempfile.TemporaryDirectory(prefix="demascas_assignment_") as d:
        if lang == "python":
            src = os.path.join(d, "main.py")
            cmd = [sys.executable, src]
        else:
            src = os.path.join(d, "main.cpp")
            cmd = [os.path.join(d, "main")]
        with open(src, "w") as f:
            f.write(code)
        if lang == "cpp":
            c = subprocess.run(["g++", "-O2", "-std=c++17", "-o", cmd[0], src],
                               capture_output=True, text=True, timeout=90)
            if c.returncode != 0:
                return False, "Compilation error:\n" + c.stderr[-2000:]
        for i, s in enumerate(samples, 1):
            try:
                r = subprocess.run(cmd, input=s["input"], capture_output=True, text=True,
                                   timeout=6, cwd=d, preexec_fn=_limits)
            except subprocess.TimeoutExpired:
                return False, f"Sample {i}: time limit exceeded (over 5 s)."
            if r.returncode in (-9, -24):  # SIGKILL / SIGXCPU from the CPU rlimit
                return False, f"Sample {i}: time limit exceeded (over 5 s of CPU) — too slow or an infinite loop."
            if r.returncode != 0:
                return False, f"Sample {i}: runtime error (exit {r.returncode}).\n{r.stderr[-1500:]}"
            if not _tokens_match(r.stdout, s["output"]):
                return False, (f"Sample {i}: wrong answer.\nInput:\n{s['input'][:800]}\n"
                               f"Expected:\n{s['output'][:800]}\nGot:\n{r.stdout[:800]}")
    return True, f"All {len(samples)} sample(s) passed locally."


_RUN_FAIL = re.compile(r"wrong answer|compil\w* error|runtime error|time limit|memory limit|"
                       r"traceback|exception|segmentation", re.I)
_RUN_SOFT_FAIL = re.compile(r"\b[1-9]\d* failed\b|\bfailed\b(?! *: *0)|incorrect", re.I)
_RUN_PASS = re.compile(r"\baccepted\b|\bpassed\b|correct answer|\bsuccess", re.I)
_RUN_BUSY = re.compile(r"running|compiling|executing|in queue|judging|pending|processing", re.I)


def _site_run(samples: list):
    """Click the page's Run button and judge its output: ('pass'|'fail'|'unknown', text)."""
    before = br.browser_read_run_output().get("value", "")
    click = br.browser_click_button_by_text(_RUN_BUTTONS)
    if not click["success"]:
        return "unknown", "no Run button"
    text, last = "", None
    for _ in range(12):  # ~24 s
        time.sleep(2)
        _check_cancel()
        text = br.browser_read_run_output().get("value", "")
        if text and text != before and text == last and not _RUN_BUSY.search(text[:200]):
            break
        last = text
    if not text or text == before:
        return "unknown", "no output appeared"
    if _RUN_FAIL.search(text):
        return "fail", text
    flat = " ".join(text.split()).lower()
    if _RUN_PASS.search(text) or (samples and all(
            " ".join(s["output"].split()).lower() in flat for s in samples)):
        if not re.search(r"\b[1-9]\d* failed\b", text, re.I):
            return "pass", text
    if _RUN_SOFT_FAIL.search(re.sub(r"\b0 failed\b", "", text, flags=re.I)):
        return "fail", text
    return "unknown", text


def _do_coding(page: dict, instructions: str, editor: dict, spec: dict | None = None) -> None:
    """`spec`: the problem already worked out elsewhere (a screen task read it from another window, e.g. a problem
    pasted into Text Editor) — then the page is only where the code goes."""
    lang_info = br.browser_get_language_options()
    lang = _detect_language(instructions, lang_info.get("current", "") if lang_info["success"] else "")
    if lang_info["success"]:
        br.browser_set_language(_LANG_PICK[lang])
        time.sleep(0.8)  # sites reload the starter template on language change
    starter = br.browser_editor_detect().get("code", "") or editor.get("code", "")

    if spec is None:
        _set("understanding", "extracting the problem")
        spec = _understand_problem(page, instructions, starter)
    else:
        spec = {**spec, "title": spec.get("title") or page.get("title") or "the problem",
                "samples": [x for x in spec.get("samples") or [] if isinstance(x, dict) and "input" in x and "output" in x]}
        spec.setdefault("statement", "")
    _check_cancel()
    with _job_lock:
        _job["title"] = spec["title"]
    _set("solving", f"{spec['title']} in {_LANG_NAMES[lang]}",
         speak=f"Got it: {spec['title']}. Writing a {_LANG_NAMES[lang]} solution.")

    code, feedback, result = "", "", None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        _check_cancel()
        code = _write_code(spec, lang, starter, code, feedback)
        _check_cancel()
        if not spec.get("function_only"):
            ok, report = _run_samples(code, lang, spec["samples"])
            print(f"[📝 ASSIGNMENT] attempt {attempt} local check: {report.splitlines()[0]}")
            if ok is False:
                feedback = report
                if attempt < MAX_ATTEMPTS:
                    _set("solving", f"attempt {attempt} failed locally",
                         speak="The sample test failed, fixing it." if attempt == 1 else None)
                continue
        _set("writing", f"attempt {attempt}: writing into the editor")
        w = br.browser_editor_set_code(code)
        if not w["success"]:
            raise _Stop("I wrote the solution but couldn't put it into the code editor.")
        if w.get("kind", "").startswith(("monaco", "ace", "codemirror", "textarea")) and not w.get("verified"):
            print("[📝 ASSIGNMENT] editor read-back differs (site may have reformatted it)")
        _set("testing", "running on the site")
        result, output = _site_run(spec["samples"])
        print(f"[📝 ASSIGNMENT] site run: {result}")
        if result == "fail":
            feedback = "The website's Run output:\n" + output[-2000:]
            continue
        break
    else:
        result = "fail"

    if result == "fail":
        if br.browser_editor_detect().get("code", "").strip() != code.strip():
            br.browser_editor_set_code(code)  # leave the last attempt where the user can see it
        _set("done", "samples still failing",
             speak=f"I couldn't get the samples to pass after {MAX_ATTEMPTS} tries. "
                   "My last attempt is in the editor for you to look at.")
        return
    verdict = "The sample tests passed." if result == "pass" else \
        "The code is in the editor, but I couldn't confirm the run result on the page."
    _set("awaiting_submit", "waiting for the user to approve submission")
    announcements.push(f"Done. {verdict} Should I submit it?", pending_tool="assignment_submit")


# ══════════════════════════════════════════════════════════════════════
# WRITTEN ANSWERS & MCQs
# ══════════════════════════════════════════════════════════════════════

def _do_quiz(page: dict, instructions: str, questions: list) -> None:
    todo = [q for q in questions
            if not (q["kind"] in ("text", "select") and _PERSONAL.search(q["prompt"]))]
    skipped = len(questions) - len(todo)
    if not todo:
        raise _Stop("The only fields on this page ask for personal details, so I left them for you.")
    _set("solving", f"{len(todo)} question(s)",
         speak=f"I found {len(todo)} question{'s' if len(todo) != 1 else ''}. Working on the answers.")
    context = _page_context(page)[:14000]
    answered = 0
    for start in range(0, len(todo), 8):
        _check_cancel()
        batch = todo[start:start + 8]
        listing = json.dumps([{k: q[k] for k in ("id", "kind", "prompt", "options")} for q in batch],
                             ensure_ascii=False, indent=1)
        reply = _ask("You complete assignments accurately. Reply with one JSON object only.",
                     f"The user said: \"{instructions}\"\n\nAssignment page:\n{context}\n\n"
                     f"Questions to answer:\n{listing}\n\n"
                     "Return {\"answers\": {\"<id>\": <answer>}}. For radio and select give the exact "
                     "option text; for checkbox a list of exact option texts; for text a short answer; "
                     "for textarea a complete, well-written answer that respects any word limit in the "
                     "question. Use null for questions the user said to skip.",
                     max_tokens=3000)
        answers = (_json_from(reply) or {}).get("answers") or {}
        for q in batch:
            a = answers.get(q["id"])
            if a in (None, "", []):
                continue
            res = br.browser_answer_question(q["id"], a)
            print(f"[📝 ASSIGNMENT] {q['id']}: {res['message']}")
            answered += res["success"]
    if not answered:
        raise _Stop("I read the questions but couldn't fill in any answers.")
    note = f" I skipped {skipped} personal-detail field{'s' if skipped != 1 else ''}." if skipped else ""
    _set("awaiting_submit", f"answered {answered}/{len(todo)}")
    announcements.push(f"I've answered {answered} of {len(todo)} questions.{note} "
                       "Please check them. Should I submit?", pending_tool="assignment_submit")


# ══════════════════════════════════════════════════════════════════════
# Job runner & tools
# ══════════════════════════════════════════════════════════════════════

def _run(instructions: str) -> None:
    try:
        _attach_users_browser()
        _set("reading", "reading the active tab")
        page = _read_page(instructions)
        _check_cancel()
        with _job_lock:
            _job["title"] = page["title"]
        editor = br.browser_editor_detect()
        questions = [] if editor["success"] else br.browser_get_questions().get("questions", [])
        if not editor["success"] and not questions:
            raise _Stop("I read the page but found no code editor or answer fields to fill in.")
        _take_slot()
        _check_cancel()
        if editor["success"]:
            with _job_lock:
                _job["kind"] = "coding"
            _do_coding(page, instructions, editor)
        else:
            with _job_lock:
                _job["kind"] = "quiz"
            _do_quiz(page, instructions, questions)
    except _Cancelled:
        _set("cancelled", "stopped by the user", speak="Assignment stopped.")
    except _Stop as e:
        _set("failed", str(e), speak=str(e))
    except requests.RequestException as e:
        model = _lease["now"].model if _lease["now"] is not None else _code_model()
        missing = getattr(e.response, "status_code", None) == 404
        _set("failed", f"LLM request failed: {e}",
             speak=f"The coding model {model} isn't installed in Ollama." if missing else
             f"I couldn't reach the language model {model}. Is Ollama running?")
    except Exception as e:
        _set("failed", f"{type(e).__name__}: {e}", speak="Something went wrong while doing the assignment.")
        import traceback
        traceback.print_exc()
    finally:
        _give_slot_back()


def do_assignment(instructions: str = "do this assignment") -> str:
    """Start working on the assignment in the user's active browser tab (runs in the background)."""
    global _thread
    if not _IS_LINUX:
        return "Assignment mode is Linux-only for now."
    if _thread is not None and _thread.is_alive():
        return "I'm already working on an assignment. Say cancel the assignment to stop it."
    _cancel.clear()
    with _job_lock:
        _job.update(state="starting", detail="", title="", kind="", started=time.time())
    _thread = threading.Thread(target=_run, args=(instructions or "",), name="assignment", daemon=True)
    _thread.start()
    return "On it. Reading the assignment now."


def assignment_status() -> str:
    """Spoken summary of the current assignment job."""
    with _job_lock:
        j = dict(_job)
    if j["state"] == "idle":
        return "I'm not working on an assignment."
    mins = int((time.time() - j["started"]) // 60)
    what = f" on {j['title']}" if j["title"] else ""
    return f"Assignment{what}: {j['state'].replace('_', ' ')}" + \
        (f", {j['detail']}" if j["detail"] else "") + f". Running {mins} minute{'s' if mins != 1 else ''}."


def cancel_assignment() -> str:
    """Stop the running assignment job (code already typed stays on the page)."""
    if _thread is None or not _thread.is_alive():
        return "No assignment is running."
    _cancel.set()
    return "Stopping the assignment."


def assignment_submit() -> str:
    """Click the page's Submit button. Only called after the user said yes."""
    if not _IS_LINUX:
        return "Assignment mode is Linux-only for now."
    res = br.browser_click_button_by_text(_SUBMIT_BUTTONS)
    if not res["success"]:
        return "[-] I couldn't find a Submit button on the page."
    _set("submitted", f"clicked {res['clicked']}")

    def report():
        before = ""
        for _ in range(15):
            time.sleep(2)
            text = br.browser_read_run_output().get("value", "")
            m = re.search(r"(accepted|wrong answer|time limit exceeded|runtime error|"
                          r"compilation error|partially accepted|submitted|response recorded)", text, re.I)
            if m and text == before:
                announcements.push(f"Result: {m.group(1)}.")
                return
            before = text

    threading.Thread(target=report, name="assignment-verdict", daemon=True).start()
    return "Submitted. I'll tell you the result."
