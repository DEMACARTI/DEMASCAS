"""
Problems the troubleshooter solved and proved fixed, so the next time it starts
from what worked. A recalled case is only a lead: the investigation still has to
confirm it with this machine's evidence before the fix is applied.

~/.demascas/doctor/cases.json  [{id, subsystem, symptom, signatures, cause, steps, reproducer, fingerprint, driver,
                                 kernel, sources, at, uses}]
fingerprint: the hardware it was about ("1022:15e2 rev 0x62", "board 8E35") — a case for the same device matches
             even when the complaint is worded differently; driver: the patched driver package + its exact undo.
A proven case is also written to knowledge as a procedure, so the tool loop and learn_how_to find it.
"""

from __future__ import annotations

import json
import os
import re
import time

from core.utils import data_dir

MAX_CASES = 200


def _path() -> str:
    return data_dir("doctor", "cases.json")


def load() -> list[dict]:
    try:
        with open(_path()) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return []


def _write(cases: list[dict]) -> None:
    os.makedirs(os.path.dirname(_path()), exist_ok=True)
    tmp = _path() + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(cases[-MAX_CASES:], fh, indent=1)
    os.replace(tmp, _path())


def _words(text: str) -> set[str]:
    stop = {"the", "a", "an", "is", "my", "it", "not", "and", "to", "of", "on", "in", "you", "your", "i", "me",
            "can", "can't", "cant", "isn't", "isnt", "working", "work", "keeps", "why", "what", "with", "look", "into"}
    return {w for w in re.findall(r"[a-z0-9']+", text.lower()) if w not in stop and len(w) > 1}


def save(case: dict) -> None:
    cases = [c for c in load() if c.get("id") != case.get("id")]
    case = {**case, "at": time.time(), "uses": case.get("uses", 0)}
    cases.append(case)
    _write(cases)
    print(f"[🩺 CASES] Remembered: {case['cause'][:80]}")
    try:
        from core import knowledge
        steps = [s.get("command") or s.get("manual") or "" for s in case.get("steps") or []]
        knowledge.save_procedure(f"fix: {case.get('symptom', '')[:100]}", steps, trigger_phrase=case.get("symptom", ""),
                                 extra={"source": "troubleshooter", "cause": case.get("cause", "")[:300],
                                        "fingerprint": ", ".join(case.get("fingerprint") or []),
                                        "sources": ", ".join((case.get("sources") or [])[:4])})
    except Exception as e:
        print(f"[🩺 CASES] couldn't add it to knowledge: {e}")


def match(subsystem: str, symptom: str, evidence_text: str, fingerprint=()) -> dict | None:
    """The best saved case for this problem: same part of the system, and one of its error signatures is in
    today's evidence, the same hardware (fingerprint) is involved, or the complaint is worded much the same."""
    best, best_score = None, 0.0
    fp = {f.lower() for f in fingerprint or []}
    words = _words(symptom)
    evidence = " ".join(re.findall(r"[a-z0-9]+", evidence_text.lower()))  # as signatures are stored
    for c in load():
        if c.get("subsystem") != subsystem:
            continue
        sig_hit = any(s and s in evidence for s in c.get("signatures", []))
        cfp = {f.lower() for f in c.get("fingerprint") or []}
        hw_hit = bool(fp and cfp and {f for f in fp if not f.startswith("board")} & cfp)
        cw = _words(c.get("symptom", ""))
        overlap = len(words & cw) / max(1, len(words | cw))
        score = (1.0 if sig_hit else 0.0) + (1.5 if hw_hit else 0.0) + overlap
        if (sig_hit or hw_hit or overlap >= 0.5) and score > best_score:
            best, best_score = c, score
    return best


def forget(query: str = "") -> str:
    """Forget the case that best matches `query` (or the most recent one)."""
    cases = load()
    if not cases:
        return "[-] I haven't remembered any fixes yet."
    if not query.strip() or re.fullmatch(r"(that|the last|last|this)( one| fix)?", query.strip().lower()):
        gone = max(cases, key=lambda c: c.get("at", 0))
    else:
        qw = _words(query)
        gone = max(cases, key=lambda c: len(qw & _words(c.get("symptom", "") + " " + c.get("cause", ""))))
        if not qw & _words(gone.get("symptom", "") + " " + gone.get("cause", "")):
            return f"[-] I don't have a remembered fix matching '{query}'."
    _write([c for c in cases if c is not gone])
    return f"Forgot the fix for: {gone.get('symptom', '')[:80]}."


def recheck_after_kernel_change(release: str | None = None, check=None) -> list[dict]:
    """After booting a different kernel: re-run the check of every remembered DRIVER fix once for that kernel
    (DKMS rebuilds the module, but a kernel that changed the driver can still break it).
    → the cases whose check now fails (the caller offers to look again)."""
    release = release or os.uname().release
    if check is None:
        from core.doctor import probes
        check = lambda rep: probes.check_reproducer(rep)[0]
    all_cases, broken, changed = load(), [], False
    for c in all_cases:
        if not c.get("driver") or not c.get("reproducer") or release in (c.get("verified_kernels") or [c.get("kernel")]):
            continue
        ok = check(c["reproducer"])
        if ok is None:
            continue
        c.setdefault("verified_kernels", [c.get("kernel")])
        if ok:
            c["verified_kernels"].append(release)
        else:
            broken.append(c)
            c["verified_kernels"].append(release)   # ask once per kernel
        changed = True
    if changed:
        _write(all_cases)
    return broken
