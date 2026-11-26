#!/usr/bin/env python3
"""How well DEMASCAS understands what was asked: the understander (core/understand.py, the everyday 9B) on labelled
real utterances (scripts/fixtures/routes.json — every one from the logs; add each new mistake as a case).

    ../venv/bin/python scripts/route_eval.py            # the understander, live (Ollama)
    ../venv/bin/python scripts/route_eval.py --memory   # also with routing memory (corrections taught first)

Scores: route right (one of the accepted ones), answer/args/constraints right where labelled, time per call.
The old keyword cascade's score is in `cargo test --release routing_baseline -- --nocapture`.
"""

import json
import os
import statistics
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("DEMASCAS_HOME", tempfile.mkdtemp(prefix="demascas-route-eval-"))

from core import understand  # noqa: E402


def check(case: dict, res: dict) -> tuple[bool, str]:
    route = res.get("route")
    if route not in case["route"]:
        return False, f"route {route}"
    args = res.get("args") or {}
    if "answer" in case and route == "answer_pending" and args.get("answer") != case["answer"]:
        return False, f"answer {args.get('answer')}"
    if "exclude" in case:
        ex = args.get("exclude") if route == "doctor_fix" else (args.get("changes") or {}).get("exclude")
        if case["exclude"] not in (ex or []):
            return False, f"exclude {ex}"
    if "deep" in case and bool(args.get("deep")) != case["deep"]:
        return False, f"deep {args.get('deep')}"
    if "arg" in case:
        key, want = case["arg"]
        if want not in str(args.get(key, "")).lower():
            return False, f"{key}={args.get(key)}"
    return True, ""


def main() -> int:
    cases = json.load(open(os.path.join(ROOT, "scripts", "fixtures", "routes.json")))
    if "--memory" in sys.argv:
        from core import routing_memory
        for c in cases[::3]:               # teach a third of them as corrections; the rest test generalisation
            routing_memory.remember(c["text"], c["route"][0], {}, corrected=True)
    ok, times, misses = 0, [], []
    for c in cases:
        res = understand.understand(c["text"], c.get("context"), c.get("pending", ""))
        good, why = check(c, res)
        ok += good
        times.append(res.get("ms", 0))
        if not good:
            misses.append((c["text"][:70], why, c["route"]))
    print(f"\nunderstood {ok}/{len(cases)} ({100 * ok / len(cases):.0f}%) · median {statistics.median(times):.0f} ms · "
          f"p90 {sorted(times)[int(len(times) * 0.9)]:.0f} ms")
    for text, why, want in misses:
        print(f"  ✗ {text} — got {why}, want {want}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
