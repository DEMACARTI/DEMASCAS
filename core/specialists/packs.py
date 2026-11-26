"""
DEMASCAS — core/specialists/packs.py
Skill packs: `skills/<name>/pack.json` + `prompt.md`. Adding a skill is a folder — no code, as long
as it uses the shared checks in verify.py.

pack.json
  name, title, description   who the specialist is ("presentation designer")
  kind        "files" (the model writes files, `build` turns them into the result)
              | "answer" (reasoning/math: independent solutions + a check script)
  tier        "big" | "mid"            think   false | true | "low" | "medium" | "high"
  triggers    words that pick this pack ("presentation", "slide deck")
  inputs      {name: {"default": …, "about": "…"}} — filled from the request by the everyday model
  files       files the model must write ("build.py")
  build       argv run in the sandbox inside the work folder ("{py}" = DEMASCAS's Python)
  produces    globs that must exist after the build ("*.pptx")
  verify      [{"check": name, …options}] — see verify.CHECKS
  max_rounds  generate → check → repair rounds
  requires    {"pip": [...], "apt": [...], "bin": [...], "py": [...modules], "disk_mb": n}
  deliver     {"folder": "Slides", "open": "*.pptx"}   (~/Documents/DEMASCAS/<folder>/)
  samples     (answer packs) independent solutions that must agree, default 2
  error_hints [[regex, tip]] — added to the feedback when a build's output matches (known API mistakes)
  think_plan  thinking per design round, e.g. [false, 3000, true]: write straight away, think (at most
              3000 tokens) only if the checks failed, then fully. The last entry repeats. Default: `think`
  repair      "edit" → failing checks are fixed with find/replace edits instead of rewriting every file
  model       a preferred model for this skill (used when installed and it fits; else the tier's models)
  role        the kind of work ("code", "reason") → slot.role_model picks the model (config can override)
  escalate_role  when the checks still fail after `escalate_after` design rounds (default 2), this role's model
              takes over (code → reason: the coder is fast, qwen3.6 is stronger)
  start_tier  start on a smaller tier ("mid") and move up to `tier` when the checks fail
  research    true → the brief gets checked facts with sources from core/research.py (content skills)
"""

import glob
import json
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SKILLS_DIR = os.environ.get("DEMASCAS_SKILLS_DIR", os.path.join(ROOT, "skills"))

KINDS = ("files", "answer")
TIERS = ("big", "mid")


class Pack(dict):
    @property
    def name(self) -> str:
        return self["name"]

    @property
    def prompt(self) -> str:
        p = os.path.join(self["dir"], "prompt.md")
        return open(p).read() if os.path.exists(p) else ""


def validate(p: dict) -> list[str]:
    """Problems with a pack.json (empty = fine)."""
    from core.specialists import verify
    probs = []
    for k in ("name", "title", "kind", "triggers"):
        if not p.get(k):
            probs.append(f"missing '{k}'")
    if p.get("kind") not in KINDS:
        probs.append(f"kind must be one of {KINDS}")
    if p.get("tier", "big") not in TIERS:
        probs.append(f"tier must be one of {TIERS}")
    if p.get("start_tier") not in (None,) + TIERS:
        probs.append(f"start_tier must be one of {TIERS}")
    if "think_plan" in p and (not isinstance(p["think_plan"], list) or not p["think_plan"]):
        probs.append("think_plan must be a non-empty list")
    if p.get("repair") not in (None, "edit", "rewrite"):
        probs.append("repair must be 'edit' or 'rewrite'")
    if p.get("kind") == "files":
        if not p.get("files"):
            probs.append("a files pack needs 'files'")
        if not p.get("build"):
            probs.append("a files pack needs 'build'")
    for v in p.get("verify", []):
        if v.get("check") not in verify.CHECKS:
            probs.append(f"unknown check '{v.get('check')}'")
    if not os.path.exists(os.path.join(p.get("dir", ""), "prompt.md")):
        probs.append("missing prompt.md")
    return probs


def load_all(skills_dir: str = None) -> dict[str, Pack]:
    out = {}
    for f in sorted(glob.glob(os.path.join(skills_dir or SKILLS_DIR, "*", "pack.json"))):
        try:
            p = Pack(json.load(open(f)))
        except (OSError, json.JSONDecodeError) as e:
            print(f"[🧠 SKILLS] {f}: {e}")
            continue
        p["dir"] = os.path.dirname(f)
        p.setdefault("tier", "big")
        p.setdefault("think", "medium")
        p.setdefault("max_rounds", 3)
        p.setdefault("verify", [])
        p.setdefault("inputs", {})
        p.setdefault("requires", {})
        p.setdefault("deliver", {})
        probs = validate(p)
        if probs:
            print(f"[🧠 SKILLS] skipping {f}: {'; '.join(probs)}")
            continue
        out[p.name] = p
    return out


def get(name: str) -> Pack | None:
    return load_all().get((name or "").strip().lower())


def _words(t: str) -> str:
    return " " + re.sub(r"[^a-z0-9+#]+", " ", t.lower()) + " "


def match(text: str, packs: dict | None = None) -> tuple[Pack | None, int]:
    """The pack whose triggers best match the request (longest trigger wins), and its score."""
    packs = packs if packs is not None else load_all()
    t = _words(text)
    best, score = None, 0
    for p in packs.values():
        for trig in p["triggers"]:
            if _words(trig) in t:
                s = len(trig)
                if s > score:
                    best, score = p, s
    return best, score
