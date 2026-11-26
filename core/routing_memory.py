"""
DEMASCAS — core/routing_memory.py
How past requests were understood — and corrected — so the same kind of sentence is routed right next time.

  remember(text, route, args, corrected)   after a route the user didn't complain about, or after a correction
                                           ("no, I meant only the updates" → the first sentence's right route)
  similar(text, k)                         the closest past examples, corrected ones first — few-shot examples for
                                           core/understand.py

Stored in DEMASCAS_HOME/routing_memory.json (≤ 400 examples; successes are sampled, corrections always kept).
"""

from __future__ import annotations

import json
import os
import random
import threading
import time

from core.utils import data_dir

MAX = 400
_lock = threading.Lock()


def _path() -> str:
    return os.path.join(data_dir(), "routing_memory.json")


def _load() -> list[dict]:
    try:
        with open(_path()) as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def _store(items: list[dict]) -> None:
    tmp = _path() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(items, f, ensure_ascii=False)
    os.replace(tmp, _path())


def remember(text: str, route: str, args: dict | None = None, corrected: bool = False) -> None:
    text = (text or "").strip()
    if not text or not route or route in ("ignore",):
        return
    if not corrected and random.random() > 0.35:
        return                                   # successes are sampled — corrections are what matter most
    from core.strategies import _embed
    with _lock:
        items = [i for i in _load() if i["text"].lower() != text.lower()]
        items.append({"text": text[:300], "route": route, "args": args or {}, "corrected": corrected,
                      "at": time.time(), "vec": _embed(text)})
        if len(items) > MAX:
            keep = [i for i in items if i["corrected"]]
            rest = [i for i in items if not i["corrected"]]
            items = keep + rest[-(MAX - len(keep)):]
        _store(items)


def similar(text: str, k: int = 4, min_sim: float = 0.55) -> list[dict]:
    items = _load()
    if not items:
        return []
    from core.strategies import _cosine, _embed
    vec = _embed(text)
    scored = []
    for i in items:
        sim = _cosine(vec, i.get("vec") or [])
        if sim >= min_sim:
            scored.append((sim + (0.15 if i.get("corrected") else 0.0), i))
    scored.sort(key=lambda s: -s[0])
    return [{"text": i["text"], "route": i["route"], "args": i["args"], "corrected": i["corrected"]}
            for _, i in scored[:k]]
