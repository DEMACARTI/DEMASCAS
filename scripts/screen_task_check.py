#!/usr/bin/env python3
"""Offline checks for screen tasks (actuators/screen_task.py): a fake desktop, a fake browser, a scripted model.
Nothing on the real screen is read or touched.

    ../venv/bin/python scripts/screen_task_check.py
"""

import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
SCRATCH = tempfile.mkdtemp(prefix="demascas-screen-task-check-")
os.environ["DEMASCAS_HOME"] = SCRATCH
os.environ["DEMASCAS_NO_UI"] = "1"
os.environ["DEMASCAS_SPECIALIST_OUT"] = os.path.join(SCRATCH, "out")

from actuators import screen_task as stk  # noqa: E402
from actuators import assignment_agent as aa  # noqa: E402

failures, total = 0, 0


def check(name, cond, detail=""):
    global failures, total
    total += 1
    failures += not cond
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {detail}" if detail and not cond else ""))


said_aloud = []
stk.announcements.push = lambda speech, **kw: said_aloud.append((speech, kw))


class FakeDesk:
    """A desktop: windows with text, a focused one with a caret, a screen that scrolls, a clipboard."""

    def __init__(self, front=None, windows=None, texts=None, caret=None, screens=None, page=None, editor=None,
                 insert_ok=True):
        self._front = front or {"app": "gnome-text-editor", "window": "Untitled 1"}
        self._windows = windows or [{"app": "gnome-text-editor", "windows": ["Untitled 1"]}]
        self.texts = texts or {}                 # app (None = front) → text
        self.caret = caret                       # {"role", "editable", "before", "after"}
        self.screens = screens or []             # what successive screenshots show
        self.view = 0
        self.scrolled = 0
        self.page, self.editor = page, editor
        self.insert_ok = insert_ok
        self.clip = "user's clipboard"
        self.keys_pressed = []
        self.inserted = ""
        self.cancel_after_shots = None

    def front(self):
        return self._front

    def windows(self):
        return self._windows

    def read_window(self, app=None):
        text = self.texts.get(app if app else None, "")
        if app is None and self.inserted:
            text += self.inserted
        return {"found": True, "window": "w", "parts": [{"role": "text", "text": text, "editable": True,
                                                          "focused": app is None}] if text else []}

    def focus(self):
        if not self.caret:
            return {"found": False}
        return {"found": True, **self.caret, "after": self.inserted + self.caret.get("after", "")}

    def insert(self, text):
        if not self.insert_ok:
            return {"ok": False, "why": "not editable through accessibility"}
        self.inserted += text
        return {"ok": True}

    def keys(self, combo):
        self.keys_pressed.append(combo)
        if combo == "ctrl+v":
            self.inserted += self.clip

    def screenshot(self):
        if self.cancel_after_shots is not None and self.view >= self.cancel_after_shots:
            stk._cancel.set()
        return f"shot:{self.screens[min(self.view, len(self.screens) - 1)]}" if self.screens else "[-] no screen"

    def scroll(self, direction, clicks):
        if direction == "down":
            self.view += 1
            self.scrolled += clicks
        else:
            self.scrolled -= clicks

    def vlm(self, prompt, shot):
        return shot.split(":", 1)[1]

    def clipboard_get(self):
        return self.clip

    def clipboard_set(self, text):
        self.clip = text
        return True

    def browser_page(self):
        return self.page

    def browser_tabs(self):
        return getattr(self, "tabs", [])

    def browser_scrolled(self):
        return getattr(self, "rows", {})

    def browser_switch(self, index):
        self.switched = index
        return getattr(self, "other_pages", {}).get(index)

    def browser_shots(self, n):
        return [f"shot:{s}" for s in self.screens[:n]]

    def browser_editor(self):
        return self.editor or {"success": False}

    def browser_questions(self):
        return []


class Model:
    """Scripted answers per kind of call; records every prompt."""

    def __init__(self, specs, outputs=(), judge=(True,)):
        self.specs, self.outputs, self.judges = list(specs), list(outputs), list(judge)
        self.prompts = []

    def __call__(self, system, user, max_tokens=0, temperature=0):
        self.prompts.append((system, user))
        if system.startswith("You turn a spoken request"):
            return json.dumps(self.specs.pop(0) if len(self.specs) > 1 else self.specs[0])
        if system.startswith("You check work"):
            ok = self.judges.pop(0) if len(self.judges) > 1 else self.judges[0]
            return json.dumps({"ok": ok, "missing": "" if ok else "it ignores the second requirement"})
        return self.outputs.pop(0) if len(self.outputs) > 1 else (self.outputs[0] if self.outputs else "ok")


def reset():
    said_aloud.clear()
    stk._cancel.clear()


# ── 1. reading: the whole thing, scrolled, then back ──
reset()
d = FakeDesk(screens=["Problem: add two numbers.", "Input: two integers a b.", "Note: a and b can be negative.",
                      "Note: a and b can be negative."])
text, n = stk.visual_pass(d)
check("visual pass reads every screen until nothing new comes into view", n == 3 and "negative" in text, (n, text))
check("…and scrolls back to where the user was", d.scrolled == 0, d.scrolled)
check("overlapping screens are merged without repeats", text.count("negative") == 1, text)

# ── 2. which places are read ──
reset()
d = FakeDesk(front={"app": "ptyxis", "window": "./scripts/run.sh"},
             windows=[{"app": "ptyxis", "windows": ["run.sh"]}, {"app": "gnome-text-editor", "windows": ["Untitled 1"]}],
             texts={None: "[🟢 LISTENING]  (timeout 15 s)\n[🗣️  YOU SAID]: hi", "gnome-text-editor": "Gas Station: ..."},
             page={"title": "Gas Station | Interviewbit", "url": "https://x", "text": "Gas station problem " * 40,
                   "blocks": [], "math": [], "has_images": False},
             editor={"success": True, "kind": "monaco", "code": "int canCompleteCircuit(...)"})
places = stk.read_context(d, "I have pasted the problem into the textbox, now write the code for it")
ids = [p["id"] for p in places]
check("DEMASCAS's own console isn't taken for the task", "focused" not in ids, ids)
check("the browser tab (with its code editor) and the text editor the user pasted into are read",
      ids[0] == "browser" and places[0]["editor"] and any(p["app"] == "gnome-text-editor" for p in places), ids)

# ── 3. the pasted-problem case: source text editor, target Brave's editor, goal from the earlier turn ──
reset()
calls = {}
aa._do_coding = lambda page, goal, editor, spec=None: calls.update(page=page, goal=goal, editor=editor, spec=spec) \
    or aa._job.update(state="awaiting_submit", title="Gas Station", detail="samples passed")
spec = {"goal": "Write a C++ solution for the Gas Station problem into the InterviewBit code editor",
        "source": ["window1"], "asks": "return the start index or -1", "deliverable": "code",
        "target": {"place": "browser", "where": "editor"}, "language": "C++",
        "problem": {"title": "Gas Station", "statement": "N stations…", "samples": [{"input": "1 2", "output": "1"}]}}
m = Model([spec])
st = stk.run_task("I have pasted the problem into the textbox, now write the code for it",
                  [("write the code where my cursor is blinking in interviewbit", "On it.")], desk=d, ask=m)
check("the problem read from another window goes to the page's editor through the assignment coder",
      calls.get("spec", {}).get("statement") == "N stations…" and calls.get("editor", {}).get("kind") == "monaco",
      calls)
check("the earlier turn reaches the model (the goal isn't lost between utterances)",
      "write the code where my cursor is blinking" in m.prompts[0][1])
check("the task waits for 'submit' and the goal is kept in current_task.json",
      st["state"] == "awaiting_submit" and stk.load_state()["goal"].startswith("Write a C++"), st.get("state"))

# ── 4. validation: made-up place ids, unclear target ──
v = stk.validate({"deliverable": "code", "source": ["nope"], "target": {"place": "mars"}},
                 [{"id": "browser", "editor": {"kind": "ace"}}, {"id": "focused", "focused": True}], "solve it")
check("unknown ids are dropped; code with no clear target goes to the page's code editor",
      v["source"] == ["browser"] and v["target"]["place"] == "browser" and v["goal"] == "solve it", v)

# ── 5. text at the caret of a desktop app, checked by reading it back ──
reset()
d = FakeDesk(texts={None: "Dear team, please send the report.\n"},
             caret={"role": "text", "editable": True, "before": "Reply:\n", "after": ""})
m = Model([{"goal": "Write a reply to the email", "source": ["focused"], "deliverable": "text",
            "target": {"place": "focused", "where": "cursor"}}],
          outputs=["Hi,\nI'll send the report by Friday.\nThanks"])
st = stk.run_task("read this email and write a reply where my cursor is", [], desk=d, ask=m)
check("the text is inserted at the caret and found there when read back",
      "I'll send the report by Friday." in d.inserted and st["state"] == "done", (st.get("state"), d.inserted))

# ── 6. no accessibility insert → clipboard paste, the user's clipboard put back ──
reset()
d = FakeDesk(texts={None: "notes"}, caret={"role": "text", "editable": True, "before": "", "after": ""},
             insert_ok=False)
m = Model([{"goal": "Write a haiku here", "deliverable": "text", "target": {"place": "focused", "where": "cursor"}}],
          outputs=["Silent morning code\ncompiles on the first attempt\nsurely a mistake"])
st = stk.run_task("write a haiku where my cursor is", [], desk=d, ask=m)
check("falls back to pasting, and restores the user's clipboard",
      "ctrl+v" in d.keys_pressed and d.clip == "user's clipboard" and st["state"] == "done", (d.keys_pressed, d.clip))

# ── 7. never type into a terminal ──
reset()
d = FakeDesk(front={"app": "ptyxis", "window": "bash"}, texts={None: "$ make\nerror: x undeclared"},
             caret={"role": "terminal", "editable": False, "before": "$ ", "after": ""})
m = Model([{"goal": "Write the fixed code", "deliverable": "code", "target": {"place": "focused", "where": "cursor"}}],
          outputs=["```c\nint x = 0;\n```"])
st = stk.run_task("look at this error and write the fix where my cursor is", [], desk=d, ask=m)
check("code meant for a terminal prompt is saved, not typed (it would run)",
      not d.inserted and st["state"] == "draft" and st["result"].get("file"), (st.get("state"), d.inserted))

# ── 8. an explanation: spoken + saved; facts not on the screen → "not fully sure", never plain done ──
reset()
d = FakeDesk(texts={None: "Traceback: KeyError: 'id'"})
m = Model([{"goal": "Explain the error in the terminal", "deliverable": "explanation"}],
          outputs=["The dictionary has no 'id' key at line 42. Check the JSON you load."])
st = stk.run_task("look at this error and tell me what's wrong", [], desk=d, ask=m)
speech = said_aloud[-1][0] if said_aloud else ""
check("an explanation is spoken short, saved in full, and offered to open",
      "no 'id' key" in speech and said_aloud[-1][1].get("pending_tool") == "open_file"
      and os.path.exists(st["result"]["file"]), said_aloud[-1:])
check("an answer naming things that aren't on the screen ('line 42') is checked by code, rewritten once, then "
      "left as a draft that says why",
      st["state"] == "draft" and "42" in speech and "couldn't find" in speech and "check that part" in speech
      and len([p for p in m.prompts if p[0].startswith("You answer")]) == 2, (st.get("state"), speech))
check("grounded answers pass the code check",
      stk.grounded("You have 2 unread chats: Neel The Great (1) and Zed (3).", "Neel The Great [1 unread] Zed [3 unread] 2 rows")[0])

# ── 9. something missing from what was read → look again before solving ──
reset()
d = FakeDesk(texts={None: "Solve the problem in the figure below."}, screens=["Figure: a triangle with sides 3, 4, 5."])
m = Model([{"goal": "Find the area", "deliverable": "explanation", "incomplete": "the figure isn't described"},
           {"goal": "Find the area", "deliverable": "explanation", "incomplete": ""}],
          outputs=["The area is 6."])
st = stk.run_task("read the screen and solve it", [], desk=d, ask=m)
understand_calls = [p for p in m.prompts if p[0].startswith("You turn")]
check("an incomplete read triggers one more (visual) look, then the model sees what it found",
      len(understand_calls) == 2 and "triangle with sides 3, 4, 5" in understand_calls[1][1], len(understand_calls))

# ── 10. a follow-up keeps the task's goal ──
reset()
d = FakeDesk(texts={None: "problem text"}, caret={"role": "text", "editable": True, "before": "", "after": ""})
m = Model([{"goal": "Write the solution in Python at the cursor", "deliverable": "code",
            "target": {"place": "focused", "where": "cursor"}}], outputs=["```python\nprint(1)\n```"])
stk.run_task("use python instead", [], desk=d, ask=m,
             prior={"goal": "Write the solution in C++ at the cursor", "result": {"summary": "C++ code inserted"}})
check("a follow-up is understood as a change to the task in progress",
      "The task in progress: Write the solution in C++ at the cursor" in m.prompts[0][1])

# ── 11. actions: one yes, steps that carry the goal ──
reset()
d = FakeDesk(texts={None: "Form: name, email"})
m = Model([{"goal": "Fill in the sign-up form", "deliverable": "actions",
            "steps": [{"title": "Type the name", "how": "", "kind": "ui"}, {"title": "Type the email", "kind": "ui"}]}])
st = stk.run_task("read this form and fill it in", [], desk=d, ask=m)
steps = json.loads(stk.screen_task_steps(st["id"]))
check("actions are read out once ('Shall I go ahead?') and each step carries the goal",
      said_aloud[-1][1].get("pending_tool") == "screen_task_steps" and "Shall I go ahead" in said_aloud[-1][0]
      and all("Fill in the sign-up form" in s["how"] for s in steps["steps"]), said_aloud[-1:])

# ── 12. status and stopping ──
check("the status names the goal", "Fill in the sign-up form" in stk.screen_task_status(), stk.screen_task_status())
reset()
d = FakeDesk(texts={None: ""}, screens=["a", "b", "c", "d", "e"])
d.cancel_after_shots = 2
st = stk.run_task("read the screen and summarise it", [], desk=d, ask=Model([{"deliverable": "explanation"}]))
check("stopping mid-read ends the task as cancelled", st["state"] == "cancelled", st.get("state"))
reset()

# ── 13. a real sample test for code at the cursor ──
reset()
d = FakeDesk(texts={None: "Read n, print 2n.  Sample: 3 → 6"},
             caret={"role": "text", "editable": True, "before": "", "after": ""})
m = Model([{"goal": "Write Python that doubles n at the cursor", "deliverable": "code", "language": "python",
            "target": {"place": "focused", "where": "cursor"},
            "problem": {"samples": [{"input": "3", "output": "6"}]}}],
          outputs=["```python\nprint(int(input())+1)\n```", "```python\nprint(int(input())*2)\n```"])
st = stk.run_task("write the solution where my cursor is", [], desk=d, ask=m)
check("a wrong program fails the sample locally and is rewritten before it's inserted",
      "*2" in d.inserted and "+1" not in d.inserted and st["state"] == "done", (d.inserted, st.get("state")))

# ── 14. the task is in another tab than the active one (live run: a song was playing in the active tab) ──
reset()
calls.clear()
d = FakeDesk(front={"app": "ptyxis", "window": "run.sh"}, texts={None: "[🟢 LISTENING]"},
             page={"title": "Tujhe Main Pyar Karu • YouTube Music", "url": "https://music.youtube.com/watch",
                   "text": "Up next … " * 60, "blocks": [], "math": [], "has_images": True},
             editor={"success": True, "kind": "monaco", "code": ""})
d.tabs = [{"index": 5, "title": "YouTube Music", "url": "https://music.youtube.com/", "active": True},
          {"index": 7, "title": "Gas Station | Interviewbit", "url": "https://www.interviewbit.com/problems/gas-station/",
           "active": False}]
d.other_pages = {7: {"title": "Gas Station | Interviewbit", "url": "https://www.interviewbit.com/problems/gas-station/",
                     "text": "Given two integer arrays A and B … " * 20, "blocks": [], "math": [], "has_images": False}}
m = Model([{"goal": "Solve the coding problem", "source": ["tab:7"], "deliverable": "code",
            "target": {"place": "tab:7", "where": "editor"}, "incomplete": ""},
           {"goal": "Write the Gas Station solution into the editor", "source": ["browser"], "deliverable": "code",
            "target": {"place": "browser", "where": "editor"}}])
st = stk.run_task("read the screen, understand the coding problem and write the solution", [], desk=d, ask=m)
check("other tabs are shown to the model, and the one with the task is switched to and read",
      "[tab:7] Gas Station" in m.prompts[0][1] and getattr(d, "switched", None) == 7
      and calls.get("page", {}).get("title", "").startswith("Gas Station"), (getattr(d, "switched", None), calls.keys()))
check("a page that only mentions images doesn't set off screenshot transcriptions",
      not stk._FIGURES.search("Image of the artist. Play the picture-in-picture video") and
      stk._FIGURES.search("Find the area of the triangle shown in the figure below."))

v = stk.validate({"deliverable": "code", "source": ["tab:7"], "target": {"place": "focused", "where": "cursor"}},
                 [{"id": "browser", "editor": None, "tabs": [{"index": 7}]},
                  {"id": "focused", "focused": True, "caret": {"role": "terminal", "editable": False}}], "solve it")
check("code is never aimed at a terminal prompt: the problem's tab takes it (live run picked the terminal)",
      v["target"]["place"] == "tab:7", v["target"])

# ── 15. "check my whatsapp" reads the WhatsApp tab, not the active one ──
tabs = [{"index": 7, "title": "(21) WhatsApp", "url": "https://web.whatsapp.com/", "active": False},
        {"index": 8, "title": "Gas Station | Interviewbit", "url": "https://www.interviewbit.com/problems/gas-station/",
         "active": True}]
check("the tab the user names is picked (title/address), the active one isn't re-picked",
      stk.named_tab("check for unread messages on my whatsapp which is open in Brave browser", tabs)["index"] == 7
      and stk.named_tab("solve the interviewbit problem", tabs) is None
      and stk.named_tab("read the screen and explain it", tabs) is None)
reset()
d = FakeDesk(front={"app": "ptyxis", "window": "run.sh"}, texts={None: "[🟢 LISTENING]"},
             page={"title": "Gas Station", "url": "https://www.interviewbit.com/p", "text": "x " * 300, "blocks": [],
                   "math": [], "has_images": False})
d.tabs = tabs
d.other_pages = {7: {"title": "(21) WhatsApp", "url": "https://web.whatsapp.com/", "blocks": [], "math": [],
                     "has_images": False, "text": "Chats\nFailed Abortions\n7:19 am\nAkabir: Sticker\n1\n\n"
                     "[status labels]\nFailed Abortions: 1 unread message"}}
places = stk.read_context(d, "check for unread messages on my whatsapp which is open in Brave browser")
check("…switched to and read, including the badges only screen readers see",
      getattr(d, "switched", None) == 7 and "1 unread message" in places[0]["text"], places[0]["text"][:80])

two = [{"index": 4, "title": "WhatsApp", "url": "https://web.whatsapp.com/", "active": False}] + tabs
check("of two WhatsApp tabs the live one (with the count) is read, not the idle copy",
      stk.named_tab("check my whatsapp messages", two)["index"] == 7)
v = stk.validate({"deliverable": "actions", "steps": [{"title": "Read the unread count"}]}, [{"id": "browser"}],
                 "check for unread messages on my whatsapp")
check("'which is open in Brave' describes the place, it isn't a command",
      stk.validate({"deliverable": "actions"}, [{"id": "browser"}],
                   "check for unread messages on my whatsapp which is open in Brave browser")["deliverable"] == "explanation"
      and stk.validate({"deliverable": "actions"}, [{"id": "browser"}], "open the first unread chat")["deliverable"] == "actions")
check("checking/counting something is answered, not turned into steps to approve (live run asked 'Shall I go ahead?')",
      v["deliverable"] == "explanation" and v["target"]["where"] == "speak", v["deliverable"])

idle_active = [{"index": 4, "title": "WhatsApp", "url": "https://web.whatsapp.com/", "active": True},
               {"index": 7, "title": "(21) WhatsApp", "url": "https://web.whatsapp.com/", "active": False}]
check("…even when the idle copy is the active tab", (stk.named_tab("check my whatsapp", idle_active) or {}).get("index") == 7)

check("the spoken summary is whole sentences from the first paragraph",
      stk._spoken("There are 3 unread chats. Aman called.\n\nDetails:\n- a long list") == "There are 3 unread chats. Aman called.")
reset()
m = Model([{"goal": "Write a reply", "deliverable": "text", "target": {"place": "focused", "where": "cursor"}}],
          outputs=["Thanks Aman, will do."])
stk.run_task("read this message and write a reply where my cursor is", [],
             desk=FakeDesk(texts={None: "Neel The Great: send the file"},
                           caret={"role": "text", "editable": True, "before": "", "after": ""}), ask=m)
judge_prompt = next(p[1] for p in m.prompts if p[0].startswith("You check"))
check("the model checker sees the material it checks against", "Neel The Great" in judge_prompt)

reset()
d = FakeDesk(front={"app": "ptyxis", "window": "x"}, texts={None: "[🟢 LISTENING]"},
             page={"title": "(19) WhatsApp", "url": "https://web.whatsapp.com/", "text": "Chats " * 100, "blocks": [],
                   "math": [], "has_images": False})
d.rows = {"value": "Neel The Great · Yesterday · Voice call  [1 unread message]\nZed · 9:00 · hi  [3 unread messages]",
          "views": 4, "complete": True}
m = Model([{"goal": "Count unread chats", "deliverable": "explanation"}], outputs=["2 chats: Aman (1), Zed (3)."])
stk.run_task("check my whatsapp unread messages", [], desk=d, ask=m)
check("a list that only renders what's on screen is scrolled through and every row reaches the model",
      "Zed · 9:00 · hi  [3 unread messages]" in m.prompts[0][1] and "4 views" in m.prompts[0][1])

c = stk.counted("Neel The Great · Yesterday · Voice call  [1 unread message]\nZed · 9:00 · hi  [3 unread messages]\n"
                "Mia · 8:00 · ok\nArchived · 6  [6 unread messages]")
check("code counts the marked rows (3 rows, 10 unread) and lists them",
      "3 rows are marked (10 unread in all)" in c and "Zed (3 unread)" in c, c)

# 2026-11-25: a question about a chat was "writing the text (round 1–3)" and then typed at the terminal
q = stk.validate({"deliverable": "text"}, [{"id": "browser"}], "I wanted to look for what message has Ishaan sent me")
w = stk.validate({"deliverable": "text"}, [{"id": "browser"}], "write a reply to Ishaan saying I'll be late")
check("a question about the screen is answered; text is written only when asked for",
      q["deliverable"] == "explanation" and w["deliverable"] == "text", (q["deliverable"], w["deliverable"]))

# 2026-11-25: "click on the run button" was answered with "I'll do 1 step: Click Run. Shall I go ahead?"
check("steps the user asked for in so many words, and harmless, need no second yes",
      stk.asked_for([{"title": "Click Run", "kind": "ui"}], "I just wanted to simply click on the run button")
      and not stk.asked_for([{"title": "Click Submit", "kind": "ui"}], "click submit")
      and not stk.asked_for([{"title": "Click Run", "kind": "ui"}], "what does the run button do")
      and not stk.asked_for([{"title": "Open the chat"}, {"title": "Send hi"}], "open the chat and send hi"))

print(f"\n{total - failures}/{total} passed  (scratch: {SCRATCH})")
sys.exit(1 if failures else 0)
