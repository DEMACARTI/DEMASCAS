#!/usr/bin/env python3
"""Live specialist jobs with the real model — outputs go to a scratch folder, nothing of yours is touched.

    ../venv/bin/python scripts/specialist_eval.py [math reason code slides poster document diagram data verilog pcb cad3d]

Each job runs exactly as from voice (brief → slot → rounds → checks → deliver), and the eval prints
its state, rounds, time and where the files are, so they can be looked at. Skills whose tools
aren't installed are reported as skipped (not passed).
"""

import json
import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
SCRATCH = tempfile.mkdtemp(prefix="demascas-specialist-eval-", dir=os.environ.get("TMPDIR"))
os.environ["DEMASCAS_HOME"] = os.path.join(SCRATCH, "home")
os.environ["DEMASCAS_SPECIALIST_OUT"] = os.path.join(SCRATCH, "out")
os.environ["PYTHONUNBUFFERED"] = "1"

from core.specialists import budget, packs, runner  # noqa: E402

CSV = "month,region,units,price\n" + "\n".join(
    f"2026-{m:02d},{r},{u},{p}" for m in range(1, 13) for r, u, p in
    (("north", 100 + 9 * m, 4.5), ("south", 140 - 4 * m, 4.2), ("west", 80 + (m % 4) * 15, 5.0)))

TASKS = {
    "math": [("What is the sum of all positive integers n < 1000 that are divisible by 3 or 5?", "233168"),
             ("Find the exact value of the integral of 1/(1+x^2) from 0 to 1, as a decimal to 6 places.", "0.785398"),
             ("How many 5-card poker hands contain exactly one pair?", "1098240")],
    "reason": [("Three boxes are labelled 'apples', 'oranges' and 'mixed', and every label is wrong. You may take one "
                "fruit from one box. Which box should you pick from to relabel all boxes correctly? Answer with the "
                "label of that box.", "mixed")],
    "code": "Write a Python function that parses durations like '1h30m', '45s', '2h' into seconds, with tests.",
    "slides": "Make an 8-slide presentation about how home solar panels work, for homeowners",
    "poster": "Design an A3 poster for a college robotics workshop on 14 December 2026, 10am-4pm, Room B12, free entry",
    "document": "Write a 700-word report on the pros and cons of electric cars in India for a general audience",
    "diagram": "Draw a flowchart of a user logging in with a password and optional two-factor code",
    "data": "Analyze this spreadsheet sales.csv: which region is growing and which is shrinking?",
    "verilog": "Write verilog for a 4-bit up/down counter with synchronous reset and enable, with a testbench",
    "pcb": "Design a PCB circuit for a 555 timer LED blinker at about 1 Hz powered by a 9V battery",
    "cad3d": "Make a 3D printable phone stand for a 75 mm wide phone, 60 degree viewing angle",
}


def loaded():
    try:
        out = subprocess.run(["curl", "-s", "localhost:11434/api/ps"], capture_output=True, text=True).stdout
        return [m["name"] for m in json.loads(out).get("models", [])]
    except Exception:
        return []


def main():
    P = packs.load_all()
    which = [a for a in sys.argv[1:] if not a.startswith("-")] or list(TASKS)
    rows = []
    for name in which:
        p = P.get(name)
        if not p:
            print(f"?? no pack {name}")
            continue
        if not budget.ready(p):
            print(f"SKIP {name}: needs {budget.describe_missing(p, budget.missing(p))}")
            rows.append((name, "skipped", 0, 0, ""))
            continue
        tasks = TASKS[name] if isinstance(TASKS[name], list) else [(TASKS[name], None)]
        for task, want in tasks:
            files = []
            if name == "data":
                f = os.path.join(SCRATCH, "sales.csv")
                open(f, "w").write(CSV)
                files = [f]
            print(f"\n== {name}: {task[:80]}")
            t = time.time()
            job = runner.Job(p, task, input_files=files, announce=lambda s: print("   [say]", s),
                             remember=lambda j, o: None)
            out = job.run()
            secs = round(time.time() - t)
            state = out["state"]
            if want is not None and state == "done" and not runner.same_answer(out.get("answer", ""), want) \
                    and want.lower() not in out.get("answer", "").lower():
                state = f"WRONG (want {want})"
            print(f"   {state}  {secs}s  rounds={len(job.rounds)}  model={out.get('model')}")
            print(f"   speech: {out.get('speech', '')[:300]}")
            if out.get("folder"):
                print(f"   files: {out['folder']}")
            for x in out.get("problems", [])[:3]:
                print(f"   problem: {runner.speakable(x, 200)}")
            rows.append((name, state, secs, len(job.rounds), out.get("folder") or job.dir))
    print("\n\nskill      result                 time  rounds")
    for name, state, secs, n, where in rows:
        print(f"{name:10} {state:22} {secs:4}s  {n}")
    time.sleep(5)
    print(f"\nloaded now: {loaded()}  (the everyday model should be back)\nscratch: {SCRATCH}")


if __name__ == "__main__":
    main()
