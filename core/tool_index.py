"""
DEMASCAS — core/tool_index.py
Tool retrieval by meaning, and by use — next to the keyword router (server/tool_router.py), which only knows the
words someone wrote down ("what windows are open right now" matched "open" → apps and websites, never
list_open_windows).

  top(query, k, available)   the tools whose description — or a request they handled before — is closest
  remember(query, tool)      a request a tool handled well (the daemon's /learn, success) → found next time;
                             usage-driven, like Tool2Vec: users ask differently from how tools are described

Vectors come from the same local embedder as strategies and routing memory (core/strategies.py::_embed) and are
cached on disk per tool description, so a restart doesn't re-embed 155 tools.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time

MIN_SIM = 0.5               # below this a tool isn't close enough to add: description-only matches are noisy
                            # ("pause the music" → pause_learning 0.48); right ones scored 0.51–0.72
_lock = threading.Lock()
_mem: dict = {"key": None, "vecs": {}}


def _path(name: str) -> str:
    from core.utils import data_dir
    return os.path.join(data_dir(), name)


def _load(name: str) -> dict:
    try:
        return json.load(open(_path(name)))
    except (OSError, ValueError):
        return {}


def _save(name: str, data: dict) -> None:
    tmp = _path(name) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, _path(name))


def describe(schema: dict) -> str:
    """What a tool is, in words: its name, description and what its parameters are."""
    f = schema.get("function", schema)
    props = (f.get("parameters") or {}).get("properties") or {}
    params = "; ".join(f"{p}: {(d or {}).get('description', '')}" for p, d in props.items())
    return f"{f.get('name', '').replace('_', ' ')}: {f.get('description', '')} {params}".strip()


def _vectors(schemas: list[dict]) -> dict[str, list[list[float]]]:
    """name → [description vector, vectors of requests it handled]. Rebuilt only for changed descriptions."""
    from core.strategies import _embed
    uses = _load("tool_uses.json")
    key = (len(schemas), hashlib.md5("".join(describe(s) for s in schemas).encode()).hexdigest(),
           os.path.getmtime(_path("tool_uses.json")) if os.path.exists(_path("tool_uses.json")) else 0)
    with _lock:
        if _mem["key"] == key:
            return _mem["vecs"]
        cache = _load("tool_vectors.json")        # description hash → vector
        changed = False
        vecs: dict[str, list[list[float]]] = {}
        for s in schemas:
            name = s.get("function", s).get("name", "")
            text = describe(s)
            h = hashlib.md5(text.encode()).hexdigest()
            if h not in cache:
                v = _embed(text)
                if not v:
                    continue
                cache[h] = v
                changed = True
            vecs[name] = [cache[h]] + [u["vec"] for u in uses.get(name, []) if u.get("vec")]
        if changed:
            _save("tool_vectors.json", cache)
        _mem.update(key=key, vecs=vecs)
        return vecs


def top(query: str, schemas: list[dict], k: int = 3, min_sim: float = MIN_SIM) -> list[tuple[float, str]]:
    """The k closest tools above min_sim, best first."""
    from core.strategies import _cosine, _embed
    q = _embed(query or "")
    if not q:
        return []
    scored = []
    for name, vs in _vectors(schemas).items():
        sim = max((_cosine(q, v) for v in vs), default=0.0)
        if sim >= min_sim:
            scored.append((round(sim, 3), name))
    scored.sort(key=lambda x: -x[0])
    return scored[:k]


def remember(query: str, tool: str) -> None:
    """A request this tool handled well — similar wording finds it next time (≤ 30 per tool)."""
    from core.strategies import _embed
    query = (query or "").strip()
    if not query or not tool:
        return
    v = _embed(query)
    if not v:
        return
    with _lock:
        uses = _load("tool_uses.json")
        items = [u for u in uses.get(tool, []) if u.get("text", "").lower() != query.lower()]
        items.append({"text": query[:300], "vec": v, "at": time.time()})
        uses[tool] = items[-30:]
        _save("tool_uses.json", uses)
