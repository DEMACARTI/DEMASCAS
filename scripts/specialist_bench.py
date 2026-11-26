#!/usr/bin/env python3
"""Which model should be the big thinker? Hard questions with known answers, per model.

    ../venv/bin/python scripts/specialist_bench.py [--models qwen3.5:9b,qwen3.6:35b-a3b] [--set easy|hard|all] [--n 15] [--only 1,9] [--max-tokens 24000]

Each model gets each question once (one plain solve, no check script, so this measures the model,
not the pipeline). Scored on correct answers, time, and the desktop's responsiveness while it runs
(the worst latency of a tiny probe command). Models are loaded through the slot, one at a time.
--save writes the winner to config.json → "specialists": {"big_model": …}.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core.specialists import runner, slot as S  # noqa: E402

PROBLEMS = [
    ("How many trailing zeros does 100! (100 factorial) have?", "24"),
    ("A bat and a ball cost $1.10 in total. The bat costs $1.00 more than the ball. How much does the ball cost, in dollars?", "0.05"),
    ("Compute the integral of x*e^x from x=0 to x=1.", "1"),
    ("What is the probability of getting at least one six in four rolls of a fair die? Give a decimal to 4 places.", "0.5177"),
    ("What is the smallest positive integer divisible by every integer from 1 to 10?", "2520"),
    ("If 5 machines take 5 minutes to make 5 widgets, how many minutes do 100 machines take to make 100 widgets?", "5"),
    ("What is the derivative of x^x evaluated at x = 1?", "1"),
    ("How many prime numbers are less than 100?", "25"),
    ("A snail climbs 3 m up a 10 m well each day and slides back 2 m each night. On which day does it get out?", "8"),
    ("What is the remainder when 7^100 is divided by 5?", "1"),
    ("What is the expected number of rolls of a fair six-sided die until the first 6 appears?", "6"),
    ("How many positive divisors does 360 have?", "24"),
    ("In the Monty Hall problem (3 doors, host always opens a goat door), what is the probability of winning if you always switch? Give a decimal to 4 places.", "0.6667"),
    ("Compute the sum of 1/(n(n+1)) for n = 1 to 99.", "0.99"),
    ("A 150 m train passes a pole in 15 seconds. How many seconds does it take to pass completely through a 300 m platform?", "45"),
    ("What is the sum of the interior angles of a hexagon, in degrees?", "720"),
    ("Solve for x: 2^(x+1) = 64.", "5"),
    ("How many ways can 8 rooks be placed on a chessboard so that no two attack each other?", "40320"),
    ("A clock shows 3:15. What is the smaller angle between the hour and minute hands, in degrees?", "7.5"),
    ("What is the 10th Fibonacci number if F1 = 1 and F2 = 1?", "55"),
]

# Harder: multi-step counting/number theory/probability where a slip gives a wrong number. Answers
# computed by brute force in Python, not taken from memory.
HARD = [
    ("How many positive integers n <= 1000 make 15n a perfect square?", "8"),
    ("What are the last three digits of 3^2026?", "329"),
    ("How many trailing zeros does 2026! have?", "505"),
    ("What is the smallest n such that n! ends in at least 100 zeros?", "405"),
    ("What is the sum of the decimal digits of 2^100?", "115"),
    ("How many permutations of 8 items leave no item in its original position?", "14833"),
    ("How many ordered triples of integers (x, y, z) with 0 <= x, y, z <= 10 satisfy x + y + z = 20?", "66"),
    ("8 points on a circle are joined by all chords, no three chords meeting at one interior point. Into how many regions is the disk divided?", "99"),
    ("How many ways can you make change for 100 cents using coins of 1, 5, 10, 25 and 50 cents?", "292"),
    ("41 people stand in a circle numbered 1 to 41; counting from person 1, every 3rd person is removed until one remains. Which number survives?", "31"),
    ("What is the probability that a random 5-card poker hand is a full house? Give a decimal to 6 places.", "0.001441"),
    ("What is the expected value of the maximum of two fair six-sided dice? Give a decimal to 4 places.", "4.4722"),
    ("What is the expected number of fair coin flips until the sequence H, T, H first appears?", "10"),
    ("How many positive integers below 10000 have digits summing to 9?", "220"),
    ("How many ordered pairs of positive integers (a, b) have lcm(a, b) = 360?", "105"),
    ("How many subsets of {1, 2, ..., 15} (including the empty set) contain no two consecutive integers?", "1597"),
    ("What is the sum of all 4-digit palindromes?", "495000"),
    ("A fair coin is flipped 6 times and at least one head appears. What is the probability of exactly 2 heads? Give a decimal to 4 places.", "0.2381"),
    ("In how many ways can you climb 12 stairs taking 1, 2 or 3 steps at a time?", "927"),
    ("How many integers n with 1 <= n <= 2026 are coprime to 2026?", "1012"),
    ("What is the remainder when 2026^2026 is divided by 7?", "4"),
    ("How many positive integers n <= 2026 make n^2 + 1 divisible by 5?", "810"),
    ("How many 10-character binary strings contain no three consecutive 1s?", "504"),
    ("How many integer points (x, y) satisfy x^2 + y^2 <= 100?", "317"),
    ("What is the probability that 10 fair coin flips contain a run of at least 4 heads in a row? Give a decimal to 4 places.", "0.2451"),
    ("How many points with integer coordinates lie strictly inside the triangle with vertices (0,0), (20,0) and (0,15)?", "131"),
    ("How many three-digit numbers have digits whose product is 24?", "21"),
    ("6 people sit at a round table; rotations count as the same seating. In how many seatings are Ann and Bob not next to each other?", "72"),
    ("What is the largest prime factor of 2^20 - 1?", "41"),
    ("A die is rolled 6 times. What is the expected number of distinct faces seen? Give a decimal to 4 places.", "3.9906"),
]

SYSTEM = "Solve the problem. Think carefully. End with a final line exactly: FINAL: <answer only>"


def answer_of(text: str) -> str:
    m = re.findall(r"FINAL:\s*(.+)", text or "")
    return m[-1].strip() if m else (text or "").strip().splitlines()[-1:][0] if (text or "").strip() else ""


def correct(got: str, want: str) -> bool:
    nums = runner._nums(got.replace("$", ""))
    try:
        w = float(want)
    except ValueError:
        return want.lower() in got.lower()
    return any(abs(n - w) <= max(1e-6, 5e-4 * abs(w)) for n in nums)


def bench(model: str, problems, think, max_tokens=12000) -> dict:
    s = S.Slot(tiers_fn=lambda: {"big": [model], "mid": [model]})
    s.fit = lambda m, sizes=None: (True, "bench")
    lag, stop = [0.0], [False]

    def probe():
        while not stop[0]:
            t = time.time()
            subprocess.run(["ls", "/usr/bin"], capture_output=True)
            lag[0] = max(lag[0], time.time() - t)
            time.sleep(0.5)
    threading.Thread(target=probe, daemon=True).start()
    t_load = time.time()
    lease = s.acquire("bench", "big", skill=model)
    rows, right = [], 0
    try:
        lease.chat("", "ok", max_tokens=1)   # load
        load = time.time() - t_load
        for q, want in problems:
            t = time.time()
            try:
                text = lease.chat(SYSTEM, q, think=think, max_tokens=max_tokens, temperature=0.2, timeout=900)
            except Exception as e:
                text = f"(error: {e})"
            got = answer_of(text)
            ok = correct(got, want)
            right += ok
            toks = int((re.findall(r"\d+", lease.progress) or [0])[0])   # tokens streamed, thinking included
            rows.append({"q": q[:60], "want": want, "got": got[:60], "ok": ok, "s": round(time.time() - t, 1),
                         "tokens": toks})
            print(f"  {'✓' if ok else '✗'} {time.time() - t:5.1f}s {toks:6} tok  want {want:>8}  got {got[:50]}")
    finally:
        stop[0] = True
        lease.release()
    return {"model": model, "right": right, "n": len(problems), "load_s": round(load, 1),
            "avg_s": round(sum(r["s"] for r in rows) / max(1, len(rows)), 1), "worst_probe_ms": round(lag[0] * 1000),
            "avg_tokens": round(sum(r["tokens"] for r in rows) / max(1, len(rows))),
            "tok_s": round(sum(r["tokens"] for r in rows) / max(1, sum(r["s"] for r in rows)), 1),
            "rows": rows}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default="qwen3.5:9b,qwen3.6:35b-a3b")
    ap.add_argument("--set", choices=("easy", "hard", "all"), default="all")
    ap.add_argument("--n", type=int, default=0, help="only the first n problems")
    ap.add_argument("--only", default="", help="problem numbers in the chosen set, e.g. 1,9,10 (1-based)")
    ap.add_argument("--max-tokens", type=int, default=12000, help="thinking + answer budget per problem")
    ap.add_argument("--no-think", action="store_true")
    ap.add_argument("--save", action="store_true")
    a = ap.parse_args()
    probs = {"easy": PROBLEMS, "hard": HARD, "all": PROBLEMS + HARD}[a.set]
    probs = probs[:a.n] if a.n else probs
    if a.only:
        probs = [probs[int(i) - 1] for i in a.only.split(",")]
    out = []
    for m in a.models.split(","):
        print(f"\n== {m}")
        out.append(bench(m.strip(), probs, think=not a.no_think, max_tokens=a.max_tokens))
    print("\nmodel                     right   avg s  avg tokens  tok/s   load s   worst desktop lag")
    for r in out:
        print(f"{r['model']:24} {r['right']:3}/{r['n']:<3} {r['avg_s']:7} {r['avg_tokens']:11} {r['tok_s']:6}"
              f" {r['load_s']:8} {r['worst_probe_ms']:8} ms")
    path = os.path.join(os.environ.get("TMPDIR", "/tmp"), f"specialist_bench_{time.strftime('%Y%m%d-%H%M')}.json")
    json.dump(out, open(path, "w"), indent=1)
    print(f"\nDetails: {path}")
    if a.save:
        best = max(out, key=lambda r: (r["right"], -r["avg_s"]))
        from core.utils import data_dir
        cfg_path = os.path.join(data_dir(), "config.json")
        cfg = json.load(open(cfg_path)) if os.path.exists(cfg_path) else {}
        cfg.setdefault("specialists", {})["big_model"] = best["model"]
        json.dump(cfg, open(cfg_path, "w"), indent=2)
        print(f"Saved big_model = {best['model']} in {cfg_path}")
    from core.llm import rewarm_text_model
    rewarm_text_model()


if __name__ == "__main__":
    main()
