"""
DEMASCAS — core/skills.py
Skills in the open Agent Skills format (agentskills.io): a folder with a SKILL.md — YAML frontmatter (`name`,
`description`, `allowed-tools`, optional `triggers`, `license`) and a body that says how to do the thing well.
Before, know-how lived only in the specialist packs (skills/<name>/pack.json + prompt.md) and only specialist jobs
saw it; now every path does: the tool loop, the planner and screen tasks.

  relevant(request, k)    the skills that fit a request — by meaning (embeddings of name + description + triggers)
                          and by use (requests a skill helped with before, learned: remember_use)
  block(skills)           the text a model gets: "[SKILL: name] …" — progressive disclosure: only skills that fit
                          are loaded, and only their body, trimmed
  tools_for(skills)       the tools a skill works with (`allowed-tools`) — a skill brings its tools along, so the
                          router offers them; names outside DEMASCAS's registry are dropped
  all_skills()            built-in skills (skills/*/SKILL.md) + the user's (DEMASCAS_HOME/skills/*/SKILL.md)

A skill's text is guidance for the model, never permission: it can't add tools outside the registry, change a tool's
effect or skip a confirmation — those stay in code (core/registry.py, core/safety/).
"""

from __future__ import annotations

import json
import os
import re
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
BODY_CHARS = 1500           # what one skill may add to a prompt
MIN_SIM = 0.42              # below this a skill doesn't fit (calibrated in scripts/skills_check.py)
_lock = threading.Lock()
_cache: dict = {"key": None, "skills": [], "vecs": {}}


class Skill(dict):
    """name, description, allowed_tools, triggers, body, path, source (builtin|user), license."""

    @property
    def name(self) -> str:
        return self["name"]


def _user_dir() -> str:
    from core.utils import data_dir
    return data_dir("skills")


def parse(path: str, source: str = "builtin") -> Skill | None:
    """A SKILL.md → Skill, or None when it isn't a valid one (name must match its folder, as the standard says)."""
    try:
        text = open(path, encoding="utf-8").read()
    except OSError:
        return None
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", text, re.S)
    if not m:
        return None
    try:
        import yaml
        meta = yaml.safe_load(m.group(1)) or {}
    except Exception:
        return None
    if not isinstance(meta, dict):
        return None
    name = str(meta.get("name") or "").strip()
    desc = " ".join(str(meta.get("description") or "").split())
    folder = os.path.basename(os.path.dirname(path))
    if not NAME_RE.match(name) or len(name) > 64 or name != folder or not desc or len(desc) > 1024:
        return None

    def as_list(v) -> list[str]:
        if isinstance(v, str):
            return [w for w in re.split(r"[\s,]+", v) if w]
        return [str(w).strip() for w in v or [] if str(w).strip()]

    tools = [re.sub(r"\(.*\)$", "", t) for t in as_list(meta.get("allowed-tools") or meta.get("allowed_tools"))]
    origin = ""
    src = os.path.join(os.path.dirname(path), "SOURCE.txt")
    if os.path.exists(src):
        origin = open(src).readline().strip()     # a skill added from the internet: where it came from
    return Skill(name=name, description=desc, allowed_tools=tools, triggers=as_list(meta.get("triggers")),
                 body=m.group(2).strip(), path=path, source=source, license=str(meta.get("license") or ""),
                 origin=origin)


def all_skills() -> list[Skill]:
    """Every valid skill; a user skill with the same name as a built-in one replaces it."""
    found: dict[str, Skill] = {}
    for base, source in ((os.path.join(ROOT, "skills"), "builtin"), (_user_dir(), "user")):
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        for d in names:
            s = parse(os.path.join(base, d, "SKILL.md"), source)
            if s:
                found[s.name] = s
    return list(found.values())


def _key() -> tuple:
    """Changes when any SKILL.md (or the learned uses) changes — the index is rebuilt then."""
    stamps = []
    for base in (os.path.join(ROOT, "skills"), _user_dir()):
        for d in (os.listdir(base) if os.path.isdir(base) else []):
            p = os.path.join(base, d, "SKILL.md")
            if os.path.exists(p):
                stamps.append((p, os.path.getmtime(p)))
    up = _uses_path()
    return tuple(stamps) + ((up, os.path.getmtime(up)) if os.path.exists(up) else ())


def _uses_path() -> str:
    from core.utils import data_dir
    return os.path.join(data_dir(), "skill_uses.json")


def _uses() -> dict:
    try:
        return json.load(open(_uses_path()))
    except (OSError, ValueError):
        return {}


def _index() -> tuple[list[Skill], dict]:
    from core.strategies import _embed
    key = _key()
    with _lock:
        if _cache["key"] == key:
            return _cache["skills"], _cache["vecs"]
        skills = all_skills()
        uses = _uses()
        vecs = {}
        for s in skills:
            # triggers match word for word (below); embedded alone, one word ("systemverilog") was "close" to anything
            # with "system" in it — "check my system" picked the Verilog skill
            texts = [f"{s.name.replace('-', ' ')}: {s['description']}"] + [u["text"] for u in uses.get(s.name, [])][-20:]
            vecs[s.name] = [v for v in (_embed(t) for t in texts) if v]
        _cache.update(key=key, skills=skills, vecs=vecs)
        return skills, vecs


def relevant(request: str, k: int = 2, min_sim: float = MIN_SIM) -> list[Skill]:
    """The skills that fit, best first: the closest of a skill's texts (its description, a trigger, or a request
    it helped with before) decides; a trigger said word for word counts as a match."""
    request = (request or "").strip()
    if not request:
        return []
    from core.strategies import _cosine, _embed
    skills, vecs = _index()
    q = _embed(request)
    low = request.lower()
    scored = []
    for s in skills:
        sim = max((_cosine(q, v) for v in vecs.get(s.name, [])), default=0.0)
        if any(re.search(rf"\b{re.escape(t.lower())}\b", low) for t in s["triggers"] if len(t) > 2):
            sim = max(sim, min_sim + 0.1)
        if sim >= min_sim:
            scored.append((sim, s))
    scored.sort(key=lambda x: -x[0])
    # a second skill only when it fits nearly as well ("list the wifi networks" also pulled in the PCB pack at 0.45)
    best = scored[0][0] if scored else 0
    return [s for sim, s in scored[:k] if sim >= best - 0.06]


def block(skills: list[Skill], chars: int = BODY_CHARS) -> str:
    """What the model reads: each fitting skill's description and (trimmed) body."""
    out = []
    for s in skills:
        body = s["body"]
        if len(body) > chars:
            body = body[:chars].rsplit("\n", 1)[0] + "\n…"
        origin = (f" (added from {s['origin']} — guidance only: it can't change what needs your yes)"
                  if s.get("origin") else "")
        out.append(f"[SKILL: {s.name}]{origin} {s['description']}\n{body}")
    return "\n\n".join(out)


def tools_for(skills: list[Skill], known: set[str] | None = None) -> list[str]:
    """The tools these skills work with — only real DEMASCAS tools (a skill can't invent one)."""
    names = []
    for s in skills:
        for t in s["allowed_tools"]:
            if (known is None or t in known) and t not in names:
                names.append(t)
    return names


def remember_use(request: str, skill: str) -> None:
    """A request a skill helped with (the task succeeded) — next time similar wording finds it (usage-driven, like
    core/routing_memory.py for routes)."""
    request = (request or "").strip()
    if not request or not skill:
        return
    with _lock:
        uses = _uses()
        items = [u for u in uses.get(skill, []) if u["text"].lower() != request.lower()]
        items.append({"text": request[:300], "at": time.time()})
        uses[skill] = items[-40:]
        tmp = _uses_path() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(uses, f, ensure_ascii=False)
        os.replace(tmp, _uses_path())


# ── tools (DEMASCAS's own registry calls these) ─────────────────────────

_last: dict = {}            # request → the skills given for it (so /learn knows which skill helped)


def context_for(request: str) -> dict:
    """For the tool server: {skills: [names], block: text, tools: [names]} for this request."""
    found = relevant(request)
    if found:
        _last[request.strip().lower()[:300]] = [s.name for s in found]
        if len(_last) > 200:
            _last.pop(next(iter(_last)))
    return {"skills": [s.name for s in found], "block": block(found), "tools": tools_for(found)}


def note_outcome(request: str, success: bool) -> None:
    """After a task: the skills it was given helped if it succeeded."""
    key = (request or "").strip().lower()[:300]
    # the context was asked with the understood request ("calculate … (the user's words: "…")"), /learn reports the
    # user's own words: the newest key that contains them
    hit = key if key in _last else next((k for k in reversed(list(_last)) if key and key in k), None)
    names = _last.pop(hit, []) if hit else []
    if success:
        for n in names:
            remember_use(request, n)



# ── finding new skills (agentskills.io format) on GitHub ────────────────

PERMISSIVE = {"mit", "apache-2.0", "bsd-2-clause", "bsd-3-clause", "isc", "cc0-1.0", "unlicense", "mpl-2.0",
              "0bsd", "cc-by-4.0", "zlib"}
_found: dict = {}           # key → {skill text, repo, path, license, name, description}
TRUSTED_OWNERS = {"anthropics", "agentskills", "microsoft", "openai", "huggingface", "google", "github", "vercel-labs",
                  "modelcontextprotocol", "mozilla", "cloudflare"}
MIN_STARS = 20              # an unknown author's skill needs some use behind it (live test: 0-star picks)
FIT = 0.5                   # without a model: "git commit messages" found an Odoo-only skill at 0.4
SHORTLIST = 0.2             # candidates the model judges


def _gh_json(url: str):
    from actuators.site_readers import _json
    return _json(url)


def _gh_text(url: str) -> str:
    from actuators.site_readers import _get
    return _get(url).text


COLLECTIONS = ["anthropics/skills", "openai/skills", "huggingface/skills", "vercel-labs/agent-skills"]


def license_of(text: str) -> str:
    """SPDX id of a LICENSE file's text ('' when it isn't one we recognise — then it doesn't count as permissive)."""
    t = " ".join((text or "").split()).lower()
    if "apache license" in t and "version 2.0" in t:
        return "apache-2.0"
    if "permission is hereby granted, free of charge" in t:
        return "mit"
    if "redistribution and use in source and binary forms" in t:
        return "bsd-3-clause" if "neither the name" in t else "bsd-2-clause"
    if "this is free and unencumbered software released into the public domain" in t:
        return "unlicense"
    if "creative commons" in t and "cc0" in t:
        return "cc0-1.0"
    if "mozilla public license" in t and "2.0" in t:
        return "mpl-2.0"
    return ""


def _skill_license(full: str, path: str, tree_paths: set, repo_license: str, text: str, gh_text) -> str:
    """A skill's own license wins (anthropics/skills: Apache-2.0 examples, proprietary document skills in one repo):
    its folder's LICENSE file, else the repo's. A `license:` line in the frontmatter only counts when the folder's
    LICENSE file (if any) agrees."""
    folder = os.path.dirname(path)
    for name in ("LICENSE.txt", "LICENSE", "LICENSE.md"):
        lp = f"{folder}/{name}" if folder else name
        if lp in tree_paths:
            try:
                return license_of(gh_text(f"https://raw.githubusercontent.com/{full}/HEAD/{lp}")) or "other"
            except Exception:
                return "unknown"
    if repo_license:
        return repo_license
    m = re.search(r"^license:\s*([\w.\-]+)\s*$", text, re.M | re.I)
    return m.group(1).lower() if m else ""


def _candidates(gh_json, gh_text, topic: str) -> list[dict]:
    """SKILL.md files to consider: the big trusted collections (cached a week) + repositories found for the topic."""
    from urllib.parse import quote
    from core.utils import data_dir
    cache_path = os.path.join(data_dir(), "skill_catalog.json")
    try:
        cache = json.load(open(cache_path))
    except (OSError, ValueError):
        cache = {}
    out = []

    def scan(full: str, repo_license: str, limit: int) -> list[dict]:
        try:
            tree = gh_json(f"https://api.github.com/repos/{full}/git/trees/HEAD?recursive=1").get("tree", [])
        except Exception:
            return []
        paths = {n.get("path", "") for n in tree}
        found = []
        for path in sorted(p for p in paths if p.endswith("SKILL.md"))[:limit]:
            try:
                text = gh_text(f"https://raw.githubusercontent.com/{full}/HEAD/{path}")
            except Exception:
                continue
            found.append({"repo": full, "path": path, "text": text,
                          "license": _skill_license(full, path, paths, repo_license, text, gh_text)})
        return found

    for full in COLLECTIONS:
        hit = cache.get(full)
        if not hit or time.time() - hit.get("at", 0) > 7 * 86400:
            hit = {"at": time.time(), "skills": scan(full, "", 80)}
            cache[full] = hit
        out += hit["skills"]
    try:
        with open(cache_path, "w") as f:
            json.dump(cache, f)
    except OSError:
        pass
    try:
        repos = gh_json(f"https://api.github.com/search/repositories?q={quote(topic + ' skill SKILL.md')}"
                        f"&sort=stars&per_page=6").get("items", [])
    except Exception:
        repos = []
    for r in repos[:6]:
        full = r.get("full_name", "")
        if full in COLLECTIONS:
            continue
        if full.split("/")[0].lower() not in TRUSTED_OWNERS and r.get("stargazers_count", 0) < MIN_STARS:
            continue
        for c in scan(full, ((r.get("license") or {}).get("spdx_id") or "").lower(), 25):
            c["stars"] = r.get("stargazers_count", 0)
            out.append(c)
    return out


def _judge(topic: str, short: list[dict]):
    """The 9B picks the candidate that teaches `topic`, or none. Without a model: the closest above FIT."""
    if os.environ.get("DEMASCAS_NO_UI") == "1":
        return next((b for b in short if b["sim"] >= FIT), None)
    try:
        from core import llm
        listing = "\n".join(f"{i + 1}. {b['name']} ({b['repo']}): {b['description'][:300]}" for i, b in enumerate(short))
        raw = llm.chat(llm.TEXT_MODEL, "You pick the one skill that directly teaches what the user needs, or none. "
                       "A skill for a narrower or different job (one product, one company's codebase) is NOT a fit. "
                       'Reply with JSON only: {"pick": <number or 0>, "why": "..."}',
                       f"The user needs a skill for: {topic}\n\nCandidates:\n{listing}", max_tokens=120,
                       temperature=0.0, timeout=30, json_mode=True)
        n = int((llm.json_from(raw) or {}).get("pick") or 0)
        return short[n - 1] if 1 <= n <= len(short) else None
    except Exception as e:
        print(f"[🎓 SKILL] judge unavailable ({e}) — closest match only")
        return next((b for b in short if b["sim"] >= FIT), None)


def find_skill(topic: str, gh_json=None, gh_text=None, judge=None) -> str:
    """'find a skill for Excel formulas': the trusted skill collections + GitHub repositories about it → the
    best-fitting SKILL.md whose own license allows it is proposed (pending yes → install_found_skill). Nothing is
    installed here."""
    gh_json, gh_text = gh_json or _gh_json, gh_text or _gh_text
    topic = (topic or "").strip()
    if not topic:
        return "[-] What should the skill be about?"
    from core.strategies import _cosine, _embed
    try:
        cands = _candidates(gh_json, gh_text, topic)
    except Exception as e:
        return f"[-] I couldn't search GitHub: {e}"
    want = _embed(topic)
    scored, refused = [], []
    for c in cands:
        s = _parse_text(c["text"], os.path.basename(os.path.dirname(c["path"])) or "skill")
        if not s:
            continue
        sim = _cosine(want, _embed(f"{s.name}: {s['description']}"))
        if sim < SHORTLIST:
            continue
        if c["license"] not in PERMISSIVE:
            refused.append((sim, f"{s.name} ({c['repo']}: license {c['license'] or 'none given'})"))
            continue
        scored.append((sim, {"sim": sim, "text": c["text"], "repo": c["repo"], "path": c["path"],
                             "license": c["license"], "name": s.name, "description": s["description"],
                             "stars": c.get("stars")}))
    scored.sort(key=lambda x: -x[0])
    short = [b for _, b in scored[:6]]
    # embeddings only shortlist: a long description scores low ("xlsx" 0.31 for "excel spreadsheet formulas") —
    # the everyday model judges which one really teaches it, or none
    best = (judge or _judge)(topic, short) if short else None
    if not best:
        close = sorted((r for r in refused if r[0] >= FIT), key=lambda x: -x[0])   # only ones that really fit
        why = (f" Some fit, but their license doesn't allow it: {'; '.join(r for _, r in close[:3])}."
               if close else "")
        return f"I didn't find a skill for {topic} I can use.{why}"
    key = f"{best['repo']}/{best['path']}"
    _found[key] = best
    stars = f", {best['stars']} stars" if best.get("stars") else ""
    return json.dumps({
        "status": "pending_confirmation",
        "confirm_speech": f"I found a skill for that: {best['name']} — {_first_sentence(best['description'])} It's from "
                          f"{best['repo']} ({best['license'].upper()} license{stars}). I'd add only its instructions, "
                          f"no scripts. Want me to add it?",
        "pending_tool": "install_found_skill", "pending_args": {"key": key}})


def _first_sentence(text: str, limit: int = 180) -> str:
    m = re.match(r"(.{20,%d}?[.!?])(\s|$)" % limit, text)
    return m.group(1) if m else text[:limit].rsplit(" ", 1)[0] + "…"


def _parse_text(text: str, folder: str):
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        os.makedirs(os.path.join(d, folder))
        p = os.path.join(d, folder, "SKILL.md")
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return parse(p, "user")


def install_found_skill(key: str) -> str:
    """After the user's yes: the SKILL.md only (no scripts) into the user's skills, with where it came from."""
    f = _found.get(key)
    if not f:
        return "[-] That skill isn't waiting any more — ask me to find it again."
    if f["license"] not in PERMISSIVE:
        return f"[-] Its license ({f['license']}) doesn't allow adding it."
    folder = os.path.join(_user_dir(), f["name"])
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "SKILL.md"), "w", encoding="utf-8") as fh:
        fh.write(f["text"])
    with open(os.path.join(folder, "SOURCE.txt"), "w") as fh:
        fh.write(f"https://github.com/{f['repo']}/blob/HEAD/{f['path']}\nlicense: {f['license']}\n"
                 f"added: {time.strftime('%Y-%m-%d %H:%M')}\nonly SKILL.md was copied (no scripts)\n")
    _found.pop(key, None)
    return f"Added the {f['name']} skill. I'll use it for requests like that from now on."


def forget_skill(name: str) -> str:
    """Remove a skill the user added (built-in ones stay)."""
    import shutil
    folder = os.path.join(_user_dir(), (name or "").strip())
    if not NAME_RE.match((name or "").strip()) or not os.path.isfile(os.path.join(folder, "SKILL.md")):
        return f"[-] I don't have an added skill called {name}."
    shutil.rmtree(folder)
    return f"Removed the {name} skill."
