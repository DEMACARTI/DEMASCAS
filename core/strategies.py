"""
DEMASCAS — core/strategies.py
Approaches that worked, reused first — so the second "check my WhatsApp" doesn't start from nothing.

A strategy is a plan that reached its goal, generalised: the app/site it was about becomes a slot ({app}), so "check
my unread WhatsApp messages" also serves "any new messages on Telegram?". Each one keeps a record:

  uses / wins / fails / a streak of fails / average seconds / last used
  → 2 fails in a row: demoted (ranked far lower); 3: dropped.

  recall(goal)   the best matches for a new goal (meaning × win rate × recency), slots filled from the goal;
                 built-in strategies for common shapes come along when they fit
  save(...)      after a plan's goal check passed (the daemon's planner calls save_strategy)
  result(...)    a recalled strategy worked / failed again

Stored in DEMASCAS_HOME/strategies.json (with the embedding of the pattern) and as a knowledge procedure
(source=strategy) so the tool loop and learn_how_to can see them too.
"""

from __future__ import annotations

import json
import functools
import math
import os
import re
import threading
import time
import uuid

from core.utils import data_dir

# The small embedding model rates "send hello to Riya on {app}" vs "send running late to Aman on {app}" ~0.4 (names
# and message text dominate) — recall is lenient; the 9B planner decides whether a recalled strategy really fits.
MIN_SIMILARITY = 0.35
_lock = threading.Lock()
_embedder = None


def _path() -> str:
    return os.path.join(data_dir(), "strategies.json")


def _load() -> list[dict]:
    try:
        with open(_path()) as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def _store(items: list[dict]) -> None:
    tmp = _path() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(items, f, indent=1, ensure_ascii=False)
    os.replace(tmp, _path())


def _embed(text: str) -> list[float]:
    """A text's vector (local ONNX model). The same request is embedded by skills, tool retrieval and routing memory
    in one turn — cached, ~140 ms each otherwise."""
    return list(_embed_cached(text or ""))


@functools.lru_cache(maxsize=512)
def _embed_cached(text: str) -> tuple:
    return tuple(_embed_raw(text))


def _embed_raw(text: str) -> list[float]:
    global _embedder
    try:
        if _embedder is None:
            from chromadb.utils.embedding_functions import DefaultEmbeddingFunction
            _embedder = DefaultEmbeddingFunction()
        return [float(x) for x in _embedder([text])[0]]
    except Exception:
        return []


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _words_sim(a: str, b: str) -> float:
    """Fallback when no embedder is available: shared words."""
    wa, wb = set(re.findall(r"[a-z{}]+", a.lower())), set(re.findall(r"[a-z{}]+", b.lower()))
    return len(wa & wb) / max(1, len(wa | wb))


# ── slots: the app or site a goal is about ──

def app_in(goal: str) -> str | None:
    """The app/site a goal names ("whatsapp", "youtube music"), longest first."""
    from core.locate import WEB_APPS, _mentions
    for name in sorted(WEB_APPS, key=len, reverse=True):
        if _mentions(name, goal):
            return name
    return None


def _generalise(value, app: str):
    if isinstance(value, str):
        return re.sub(rf"(?<![\w]){re.escape(app)}(?![\w])", "{app}", value, flags=re.I)
    if isinstance(value, list):
        return [_generalise(v, app) for v in value]
    if isinstance(value, dict):
        return {k: _generalise(v, app) for k, v in value.items()}
    return value


def _fill(value, slots: dict):
    if isinstance(value, str):
        for k, v in slots.items():
            value = value.replace("{" + k + "}", v)
        return value
    if isinstance(value, list):
        return [_fill(v, slots) for v in value]
    if isinstance(value, dict):
        return {k: _fill(v, slots) for k, v in value.items()}
    return value


# ── built-in strategies for common shapes ──

BUILTIN = [
    {"id": "builtin:check_app", "builtin": True,
     "pattern": "check / read / show what's new on {app} (unread messages, notifications, inbox)",
     "match": re.compile(r"\b(check|read|show|see|any|what|unread|new|did i get|have i got|how many)\b.*"
                         r"\b(message|messages|unread|notification|notifications|inbox|mail|emails|chats|dms)\b|"
                         r"\b(message|messages|unread|notification|inbox|mail|chats)\b.*\b(check|show|read|any|new)\b",
                         re.I),
     "steps": [
         {"title": "Open {app}", "how": "find where {app} lives (window, tab, app or website), open it, wait until "
                                       "it's ready", "kind": "tool", "tool": "ensure_open", "args": {"name": "{app}"},
          "done_when": "{app} is open and showing its content"},
         {"title": "Read {app} and answer", "how": "read the whole page (scrolled), count in code, answer",
          "kind": "tool", "tool": "answer_from_screen", "args": {"question": "{goal}", "name": "{app}"},
          "done_when": "an answer taken from what {app} shows"},
         {"title": "Tell the user", "how": "answer from the outputs", "kind": "answer", "done_when": "answered"},
     ]},
    {"id": "builtin:ask_app", "builtin": True,
     "pattern": "find something out from {app} (what's playing, what I searched, who wrote, what it says…)",
     "match": re.compile(r"\b(tell me|what|which|who|whose|when|how many|how much|find out|show me|read|check|"
                         r"summari[sz]e|list)\b", re.I),
     "steps": [
         {"title": "Open {app}", "how": "find where {app} lives and open it", "kind": "tool", "tool": "ensure_open",
          "args": {"name": "{app}"}, "done_when": "{app} is open and showing its content"},
         {"title": "Read {app} and answer", "how": "read everything {app} shows and answer the question",
          "kind": "tool", "tool": "answer_from_screen", "args": {"question": "{goal}", "name": "{app}"},
          "done_when": "an answer taken from what {app} shows"},
         {"title": "Tell the user", "how": "answer from the outputs", "kind": "answer", "done_when": "answered"},
     ]},
    {"id": "builtin:open_app", "builtin": True,
     "pattern": "open / go to / show me {app}",
     "match": re.compile(r"^\W*(please )?(open|launch|start|go to|show me|bring up|switch to)\b", re.I),
     "steps": [
         {"title": "Open {app}", "how": "find where {app} lives and open it there", "kind": "tool",
          "tool": "ensure_open", "args": {"name": "{app}"}, "done_when": "{app} is open"},
     ]},
]


# ── recall / save / result ──

def recall(goal: str, k: int = 3) -> list[dict]:
    """Strategies for a goal, best first: [{id, pattern, steps (slots filled), wins, uses, score, builtin}]."""
    app = app_in(goal)
    slots = {"goal": goal, **({"app": app} if app else {})}
    out = []
    for b in BUILTIN:
        if app and b["match"].search(goal):
            if b["id"] == "builtin:ask_app" and any(x["id"] == "builtin:check_app" for x in out):
                continue                          # the more specific one already fits
            if b["id"] == "builtin:open_app" and out:
                continue                          # "open X and tell me…" is a question, not just opening
            out.append({"id": b["id"], "pattern": b["pattern"], "steps": _fill(b["steps"], slots), "wins": 0,
                        "uses": 0, "score": 0.6, "builtin": True})
    items = _load()
    if items:
        vec = _embed(_generalise(goal, app) if app else goal)   # compared slot to slot
        now = time.time()
        for it in items:
            if "{app}" in json.dumps(it["steps"]) + it["pattern"] and not app:
                continue                           # needs an app the goal doesn't name
            pat = _fill(it["pattern"], slots)
            sim = _cosine(vec, it.get("vec") or []) if vec and it.get("vec") else _words_sim(goal, pat)
            if sim < MIN_SIMILARITY:
                continue
            rate = (it.get("wins", 0) + 1) / (it.get("uses", 0) + 2)
            recency = 0.7 + 0.3 * math.exp(-(now - it.get("last", now)) / (60 * 86400))
            demoted = 0.3 if it.get("streak_fails", 0) >= 2 else 1.0
            out.append({"id": it["id"], "pattern": pat, "steps": _fill(it["steps"], slots),
                        "wins": it.get("wins", 0), "uses": it.get("uses", 0), "avg_s": it.get("avg_s"),
                        "score": round(sim * rate * recency * demoted * 2, 3), "builtin": False})
    out.sort(key=lambda s: -s["score"])
    return out[:k]


_KEEP = ("title", "how", "kind", "command", "tool", "args", "done_when", "depends_on")


def save(goal: str, steps: list, used: str = "", seconds: float = 0.0) -> dict:
    """A plan reached its goal: count the win of the strategy it followed, or keep it as a new one."""
    if used.startswith("builtin:"):
        return {"saved": False, "why": "it followed a built-in strategy"}
    if used:
        result(used, True, seconds)
        return {"saved": False, "won": used}
    steps = [{k: s[k] for k in _KEEP if k in s} for s in steps if isinstance(s, dict) and s.get("title")]
    if not steps or all(s.get("kind") == "answer" for s in steps):
        return {"saved": False, "why": "nothing to reuse"}
    app = app_in(goal)
    pattern = _generalise(goal, app) if app else goal
    steps = _generalise(steps, app) if app else steps
    if app:   # the question itself is a slot too (answer_from_screen asks the new goal's question)
        for s in steps:
            if s.get("tool") == "answer_from_screen" and isinstance(s.get("args"), dict):
                s["args"]["question"] = "{goal}"
    with _lock:
        items = _load()
        vec = _embed(pattern)
        for it in items:
            if (_cosine(vec, it.get("vec") or []) if vec and it.get("vec") else _words_sim(pattern, it["pattern"])) > 0.92:
                it.update(steps=steps, wins=it.get("wins", 0) + 1, uses=it.get("uses", 0) + 1, streak_fails=0,
                          last=time.time())
                _store(items)
                return {"saved": True, "id": it["id"], "updated": True}
        sid = "s" + uuid.uuid4().hex[:8]
        items.append({"id": sid, "pattern": pattern, "steps": steps, "vec": vec, "uses": 1, "wins": 1, "fails": 0,
                      "streak_fails": 0, "avg_s": round(seconds, 1), "created": time.time(), "last": time.time()})
        _store(items)
    try:
        from core import knowledge
        knowledge.save_procedure(pattern, [s["title"] for s in steps], trigger_phrase=pattern,
                                 extra={"source": "strategy", "strategy_id": sid})
    except Exception:
        pass
    return {"saved": True, "id": sid}


def result(sid: str, ok: bool, seconds: float = 0.0) -> None:
    if not sid or sid.startswith("builtin:"):
        return
    with _lock:
        items = _load()
        for it in items:
            if it["id"] != sid:
                continue
            it["uses"] = it.get("uses", 0) + 1
            it["last"] = time.time()
            if ok:
                it["wins"] = it.get("wins", 0) + 1
                it["streak_fails"] = 0
                if seconds:
                    it["avg_s"] = round(((it.get("avg_s") or seconds) * 0.7 + seconds * 0.3), 1)
            else:
                it["fails"] = it.get("fails", 0) + 1
                it["streak_fails"] = it.get("streak_fails", 0) + 1
            if it.get("streak_fails", 0) >= 3:
                items.remove(it)
                print(f"[🧭 STRATEGY] dropped after 3 fails in a row: {it['pattern']}")
            break
        _store(items)


# ── tools ──────────────────────────────────────────────────────────────

def save_strategy(goal: str, steps="[]", strategy: str = "", seconds: float = 0.0) -> str:
    """Internal (the daemon's planner, after its goal check passed)."""
    if isinstance(steps, str):
        try:
            steps = json.loads(steps)
        except ValueError:
            steps = []
    r = save(goal, steps, strategy, float(seconds or 0))
    return json.dumps(r)


def strategy_result(strategy: str, ok=False, seconds: float = 0.0) -> str:
    """Internal: a recalled strategy failed (or worked) again."""
    result(strategy, str(ok).lower() in ("true", "1", "yes"), float(seconds or 0))
    return "ok"


def list_strategies() -> str:
    """The approaches DEMASCAS learned, with how often they worked."""
    items = _load()
    if not items:
        return "I haven't learned any strategies yet — I keep the ones that work when I finish a task."
    items.sort(key=lambda i: -i.get("wins", 0))
    lines = [f"{i['pattern']} — worked {i.get('wins', 0)} of {i.get('uses', 0)} times" for i in items[:10]]
    return f"I know {len(items)} strateg{'y' if len(items) == 1 else 'ies'}: " + "; ".join(lines) + "."


def forget_strategy(about: str) -> str:
    """Forget the learned strategy closest to `about`."""
    items = _load()
    if not items:
        return "There are no learned strategies."
    vec = _embed(about)
    best = max(items, key=lambda i: _cosine(vec, i.get("vec") or []) if vec else _words_sim(about, i["pattern"]))
    with _lock:
        _store([i for i in items if i["id"] != best["id"]])
    try:
        from core import knowledge
        knowledge.delete_procedure(best["pattern"], max_distance=0.15)
    except Exception:
        pass
    return f"Forgot the strategy for: {best['pattern']}."
