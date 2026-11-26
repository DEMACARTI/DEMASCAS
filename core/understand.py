"""
DEMASCAS — core/understand.py
Read the request first, then choose the path — with the user's constraints.

The daemon used to route with ~20 keyword rules in a fixed order; the first match won before any model read the
sentence ("check for updates for my system" → a whole system check; "fix the problems but don't free space" → a plan
that frees 21.7 GB). Now every non-trivial request comes here: one short JSON call to the everyday model (the 9B,
already loaded, think off) decides the route, fills its arguments and keeps the constraints. Code checks the answer;
if anything fails the daemon falls back to the keyword rules.

  understand(text, context, pending, front, hints) → {route, args, constraints, say, confidence, clarify, ms}

`pending` is what DEMASCAS is waiting for ("Want me to fix these?") — answers like "yes but don't free space",
"Damascus" (just the wake word) or a new request are understood against it. `hints` are what the old keyword rules
would have done; the model may follow or overrule them. Similar past routings (core/routing_memory.py), corrected
ones first, are shown as examples.
"""

from __future__ import annotations

import json
import re
import time

ROUTES = {
    "chat": "conversation, opinions, jokes, greetings, general knowledge you can answer yourself — put the reply in "
            "\"say\" (1-3 spoken sentences, warm; decline crude requests kindly)",
    "tool": "ONE action or lookup with DEMASCAS's tools: facts about this computer (kernel, disk, RAM, IP, battery, "
            "installed apps), the weather, news, web search, files, settings, typing/clicking, remembering a fact. "
            "args: {request}",
    "plan": "a task that needs several steps or tools in order. args: {goal}",
    "open": "open/launch/switch to an app, a website or a browser tab ('open the LeetCode tab', 'switch to "
            "WhatsApp') by its name. Something INSIDE a page or app (a problem in a list, a link, a video) is "
            "screen_task. args: {target} — the name as the user means it",
    "doctor_check": "a check-up of the whole computer for problems ('check my system', 'any problems on my laptop'); "
                    "deep: virus/malware/security scan. args: {deep: bool}",
    "doctor_fix": "fix the problems the last system check found. args: {all: bool, exclude: [areas], only: [areas]} — "
                  "areas: storage (freeing space, caches, logs, snaps), updates, security, errors, files, drivers",
    "doctor_report": "show/read the last system check's report",
    "updates_check": "look for software/OS updates ('check for updates', 'is my Ubuntu up to date')",
    "updates_install": "install the waiting updates. args: {security_only: bool}",
    "troubleshoot": "something isn't working and should be investigated and fixed ('my wifi keeps dropping', "
                    "'Brave keeps crashing', 'you stopped talking'). args: {symptom}",
    "screen_task": "read what's on the screen / in an open app or tab and answer or do something with it ('read my "
                   "screen and…', 'any unread messages on WhatsApp', 'explain this error'). args: {instructions}",
    "assignment": "solve the coding problem / assignment / quiz open in the browser and write the answer into its "
                  "editor or fields. args: {instructions}",
    "open_chat": "open a conversation with a person/group in a messaging app. args: {name, app} — name '' for 'that "
                 "chat' (the one just mentioned)",
    "advise": "guidance, a roadmap, how to start learning something, what to study, career/study advice (also for a "
              "friend). args: {question}",
    "specialist": "make something that needs a big model and real tools: slides, a poster, a document/essay/report, "
                  "a diagram, a circuit/PCB, verilog, a 3D model, analysing a data file, or 'think hard' about a hard "
                  "problem/proof. args: {task}",
    "howto": "the user explicitly asks to look up how to do something online (and then do it). args: {task}",
    "media": "pause/resume/next/previous of music or video, or play a song. args: {action, song}",
    "undo": "undo what DEMASCAS changed. args: {what}",
    "answer_pending": "the user is answering the question DEMASCAS just asked. args: {answer: yes|no, "
                      "changes: {exclude: [areas], only: [areas], ...}} — 'yes but don't free space' = yes with "
                      "changes {exclude: [storage]}",
    "standby": "the user is done for now / says bye / wants DEMASCAS to stand by",
    "ignore": "nothing to do: just the wake word ('Demascus', 'Damascus'), a filler ('hmm'), a sentence cut off "
              "before it says anything",
}

SYSTEM = (
    "You are the part of DEMASCAS (a voice assistant on the user's Ubuntu laptop) that understands each request "
    "before anything happens. Speech-to-text mishears words; earlier turns explain 'that', 'it', 'the above'. Decide "
    "what the user wants and choose ONE route:\n"
    + "\n".join(f"- {k}: {v}" for k, v in ROUTES.items())
    + "\n\nRules:\n"
    "- Keep every limit the user puts on the request in \"constraints\" AND in the args (exclude/only, 'don't', "
    "'only', 'except', 'leave X alone').\n"
    "- A request is about what it ASKS, not its keywords: 'check for updates for my system' is updates_check, not "
    "doctor_check; 'check my system' is doctor_check.\n"
    "- If DEMASCAS is waiting for an answer, decide whether this IS the answer (answer_pending), just the wake word "
    "(ignore — the question will be asked again), or a new request (its own route).\n"
    "- A short follow-up ('go on', 'do it', 'continue with the solution', 'more detail') continues the earlier "
    "turn's route.\n"
    "- Prefer the most specific route (troubleshoot for something broken, open_chat, screen_task, doctor_*, "
    "answer_pending…). Among chat vs tool: chat only answers from general knowledge and the conversation; a "
    "calculation (dates, days left, sums), facts about this computer's devices/networks/files, or doing something on "
    "it ('connect to my iPhone over Bluetooth', even said as 'I wanted to…') is tool, with args.request saying exactly "
    "what to find or do ('it'/'that' spelled out from earlier turns).\n"
    "- 'yes'/'sure' to an offer in DEMASCAS's last reply ('Would you like me to calculate…?') = the route that does "
    "what was offered; disputing a number it gave ('isn't that…?') = tool to compute it.\n"
    "- Questions TO DEMASCAS about itself, its abilities or what it's doing ('why can't you…', 'what are you busy "
    "with') are chat — unless it reports DEMASCAS broken ('you stopped talking' → troubleshoot).\n"
    "- ignore only when nothing was said; a sentence cut off mid-way that already says what it's about is its route "
    "with confidence 0.5 and a clarify question about the missing part.\n"
    "- Anything to be read from or found in the user's own apps/sites (WhatsApp, Spotify, a tab, a window) is "
    "screen_task — never a web search; finding/opening a chat or conversation is open_chat; telling DEMASCAS "
    "about a friend is chat.\n"
    "- 'keyword rules suggest' is what simple rules would do — follow it only when it fits.\n"
    "- confidence: how sure you are (0-1). If below 0.6, put ONE short question in \"clarify\".\n"
    "Reply with compact JSON only, leaving out empty keys: {\"route\":\"...\",\"args\":{...},"
    "\"constraints\":[...],\"say\":\"(chat only)\",\"confidence\":0.9,\"clarify\":\"(only if unsure)\"}"
)

AREAS = {"storage", "updates", "security", "errors", "files", "drivers", "hardware", "kernel", "network"}


def _ask_model(system: str, user: str) -> str:
    from core import llm
    return llm.chat(llm.TEXT_MODEL, system, user, max_tokens=260, temperature=0.0, timeout=20, json_mode=True)


def validate(out: dict, text: str) -> dict:
    """Code checks the model's choice: a known route, args of the right shape, constraints kept."""
    route = out.get("route") if out.get("route") in ROUTES else None
    args = out.get("args") if isinstance(out.get("args"), dict) else {}
    try:
        conf = max(0.0, min(1.0, float(out.get("confidence", 0.5))))
    except (TypeError, ValueError):
        conf = 0.5
    cons = [str(c) for c in out.get("constraints") or [] if str(c).strip()][:5]
    for key in ("exclude", "only"):
        src = args if route == "doctor_fix" else (args.get("changes") if isinstance(args.get("changes"), dict) else {})
        vals = src.get(key)
        if isinstance(vals, str):
            vals = [vals]
        if vals is not None:
            src[key] = [v.lower() for v in vals if isinstance(v, str) and v.lower() in AREAS]
    if route == "answer_pending":
        ans = str(args.get("answer", "")).lower()
        args["answer"] = "yes" if ans.startswith("y") else "no" if ans.startswith("n") else ""
        if not args["answer"]:
            route = None
    if route == "doctor_fix":
        # a stated limit about space that the model didn't turn into an argument: code keeps it
        if re.search(r"(don'?t|do not|leave|skip|without|no)\b.{0,40}\b(space|cache|storage|clean)", text, re.I) and \
                "storage" not in args.get("exclude", []):
            args.setdefault("exclude", []).append("storage")
    say = str(out.get("say") or "").strip() if route == "chat" else ""
    clarify = str(out.get("clarify") or "").strip()
    # ignore is for nothing said. A long sentence that got cut off ("… so I want you to connect the system to") said
    # what it's about — ask for the rest instead of dropping it silently (the model kept choosing ignore)
    # (distinct words: "I am Damascus, I am Damascus, …" ×5 is the wake word on repeat, not a cut-off request)
    distinct = {w.lower() for w in re.findall(r"[A-Za-z']+", text)} - {"demascas", "damascus", "demascus", "damascas"}
    if route == "ignore" and len(re.findall(r"[A-Za-z']+", text)) >= 8 and len(distinct) >= 6:
        route, conf = "chat", min(conf, 0.5)
        clarify = clarify or "Sorry, I think you got cut off. Could you say the rest?"
    return {"route": route, "args": args, "constraints": cons, "say": say, "confidence": conf,
            "clarify": clarify if conf < 0.6 else ""}


def understand(text: str, context=None, pending: str = "", front: str = "", hints=None, ask=None) -> dict:
    t0 = time.time()
    if isinstance(context, str):
        try:
            context = json.loads(context) if context.strip() else []
        except ValueError:
            context = []
    if isinstance(hints, str):
        hints = [h for h in hints.split(",") if h.strip()]
    parts = []
    if context:
        parts.append("Earlier turns:\n" + "\n".join(f"- user: {u}\n  DEMASCAS: {str(r)[:220]}"
                                                    for u, r in [tuple(c) for c in context if len(c) == 2][-3:]))
    if pending:
        parts.append(f"DEMASCAS is waiting for an answer to: \"{pending[:300]}\"")
    if front:
        parts.append(f"In front: {front[:120]}")
    if hints:
        parts.append("Keyword rules suggest: " + ", ".join(hints))
    try:
        from core import routing_memory
        ex = routing_memory.similar(text)
        if ex:
            parts.append("How similar requests were understood before (corrected ones are certain):\n" + "\n".join(
                f"- \"{e['text']}\" → {e['route']} {json.dumps(e['args'])}" + (" (corrected by the user)" if e["corrected"] else "")
                for e in ex))
    except Exception:
        pass
    parts.append(f"The user just said: \"{text}\"")
    try:
        from core.llm import json_from
        raw = (ask or _ask_model)(SYSTEM, "\n\n".join(parts))
        out = json_from(raw) or {}
    except Exception as e:
        return {"route": None, "error": f"{type(e).__name__}: {e}", "ms": int((time.time() - t0) * 1000)}
    res = validate(out, text)
    res["ms"] = int((time.time() - t0) * 1000)
    _last.update(text=text, **{k: res.get(k) for k in ("route", "args", "constraints")})
    print(f"[🧭 UNDERSTAND] {res['route']} {json.dumps(res['args'])[:120]} ({res['confidence']:.2f}, {res['ms']} ms)")
    return res


_last: dict = {}


def understand_tool(text: str, context="", pending: str = "", front: str = "", hints="") -> str:
    """Internal (the daemon, before routing): what the user wants — JSON."""
    return json.dumps(understand(text, context, pending, front, hints))


def routing_feedback(text: str, route: str, args="{}", corrected=False) -> str:
    """Internal: a route that worked (or the one a correction asked for) — remembered for next time."""
    from core import routing_memory
    if isinstance(args, str):
        try:
            args = json.loads(args) if args.strip() else {}
        except ValueError:
            args = {}
    routing_memory.remember(text, route, args, str(corrected).lower() in ("true", "1", "yes"))
    return "ok"


def last_understanding() -> str:
    """'What did you understand?' — the last request's route and the limits kept."""
    if not _last:
        return "I haven't worked anything out yet."
    cons = f" keeping to: {'; '.join(_last['constraints'])}" if _last.get("constraints") else ""
    return f"I took \"{_last['text']}\" as {_last.get('route')} {json.dumps(_last.get('args') or {})}{cons}."
