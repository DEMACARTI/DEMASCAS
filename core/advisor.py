"""
DEMASCAS — core/advisor.py
Guidance like a knowledgeable friend: "guide Kabir in what to start with in data science", "go deeper into time
series for him", "that's too vague — be explicit".

Not a plan of tool steps (the planner once answered this by reading the USER's activity log and a web search, and
said "focus on Python fundamentals" — vague, and about the wrong person). One good answer instead:

  - the 9B through the slot, with some thinking; the earlier turns go with it, so a follow-up ("more explicit",
    "deeper into time series") builds on what was already said and keeps who it's for;
  - concrete: an ordered roadmap with what to learn, why, how long, which free resources (named), and projects to
    prove it — then the next step to take today;
  - spoken as a short summary; the full guide saved in Documents/DEMASCAS/Answers (undo trashes it), offered to open.

Runs in the background (the answer is announced); "what are you busy with" names it while it thinks.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time

from core import announcements

_thread: threading.Thread | None = None
_last = {"question": "", "answer": "", "at": 0.0}

SYSTEM = """You are DEMASCAS, the user's companion — a knowledgeable, warm friend and mentor. The user talks to you by
voice; requests can be cut off or refer to earlier turns, so use the earlier turns to recover exactly what is asked and
FOR WHOM (if it's for a friend, address the guidance to that friend by name).

Give guidance that is concrete and usable, never generic:
- an ordered path (stages), each with: what to learn, why it matters, roughly how long, and 1–2 specific, well-known
  FREE resources by name (courses, books, docs, channels) — only ones you are sure exist;
- a small project per stage that proves the skill;
- for a specialised area (e.g. time series), its core concepts and methods in learning order, the libraries used in
  practice, typical datasets to practise on, and common mistakes;
- end with "Start today:" and the one first concrete step.
If the previous answer was called vague, go clearly deeper and more specific than it.

Format: the FIRST paragraph is 2–3 spoken sentences (no lists, no markdown) that give the gist. Then a blank line, then
the full guide in markdown."""


def _answers_dir() -> str:
    d = os.path.join(os.environ.get("DEMASCAS_SPECIALIST_OUT") or os.path.expanduser("~/Documents/DEMASCAS"), "Answers")
    os.makedirs(d, exist_ok=True)
    return d


def _history(context) -> list:
    if isinstance(context, str):
        try:
            context = json.loads(context) if context.strip() else []
        except ValueError:
            context = [[context, ""]]
    out = []
    for c in context or []:
        if isinstance(c, (list, tuple)) and len(c) == 2:
            out.append((str(c[0]), str(c[1])))
    return out


def _spoken(text: str) -> str:
    first = re.split(r"\n\s*\n", text.strip(), maxsplit=1)[0]
    first = re.sub(r"[#*_`>|]", "", first).replace("\n", " ").strip()
    if len(first) > 450:
        first = first[:450].rsplit(". ", 1)[0] + "."
    return first


def compose(question: str, history: list, ask) -> str:
    earlier = "\n".join(f"- user: {u}\n  you: {r[:600]}" for u, r in history[-3:]) or "(none)"
    prev = ""
    if _last["answer"] and time.time() - _last["at"] < 3600:
        prev = f"\nYour last guidance (for \"{_last['question'][:120]}\") began:\n{_last['answer'][:1500]}\n"
    user = f"Earlier turns:\n{earlier}\n{prev}\nThe user now says: \"{question}\"\n\nWrite the guidance."
    return ask(SYSTEM, user)


def run(question: str, history: list, ask=None, say=None) -> dict:
    say = say or announcements.push
    lease = None
    try:
        if ask is None:
            from core.specialists.slot import SLOT
            lease = SLOT.acquire("advisor", "mid", skill="advice", timeout=600)
            lease.progress = f"preparing guidance: {question[:70]}"

            def ask(system, user):
                return lease.chat(system, user, think=1500, max_tokens=4000, temperature=0.4, timeout=600)
        text = compose(question, history, ask).strip()
        if not text:
            say("I couldn't put the guidance together — ask me again?")
            return {"ok": False}
        slug = re.sub(r"[^a-z0-9]+", "-", question.lower())[:50].strip("-") or "guidance"
        path = os.path.join(_answers_dir(), f"{slug}-{time.strftime('%Y%m%d-%H%M')}.md")
        with open(path, "w") as f:
            f.write(f"# {question}\n\n{text}\n")
        try:
            from core.safety import records
            records.file_created(path, origin="advisor")
        except Exception:
            pass
        _last.update(question=question, answer=text, at=time.time())
        say(f"{_spoken(text)} I've saved the full guide — want me to open it?",
            pending_tool="open_file", pending_args={"file_path": path})
        return {"ok": True, "file": path, "text": text}
    except Exception as e:
        print(f"[🧑‍🏫 ADVICE] failed: {type(e).__name__}: {e}")
        say("Something went wrong while I was putting that guidance together.")
        return {"ok": False, "error": str(e)}
    finally:
        if lease is not None:
            lease.release()


def advise(question: str, context=None) -> str:
    """Guidance like a mentor (learning paths, how to start, what to study next) — background; the answer is spoken."""
    global _thread
    if _thread is not None and _thread.is_alive():
        return "I'm still putting the last guidance together — give me a moment."
    _thread = threading.Thread(target=run, args=(question, _history(context)), name="advisor", daemon=True)
    _thread.start()
    try:
        from core.specialists import busy_speech
        from core.specialists.slot import SLOT
        if SLOT.busy():
            return "I'll think that through as soon as my thinking model is free — " + \
                busy_speech().split("—", 1)[0].replace("My thinking model is busy", "it's busy").strip() + "."
    except Exception:
        pass
    return "Let me think that through properly — I'll tell you in a minute."
