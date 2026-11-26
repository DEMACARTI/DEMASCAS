#!/usr/bin/env python3
"""Live check of core/research.py: real engines (Google in your Brave + DuckDuckGo), real pages, the everyday
model writing checked answers. Scratch cache — every question is answered fresh.

    ../venv/bin/python scripts/research_eval.py [--deep]

Scored on: the expected fact appears in the answer, the answer was checked against its sources (no unsupported
sentences kept), how often two sources agreed, and seconds per answer.
"""

import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DEMASCAS_HOME"] = tempfile.mkdtemp(prefix="demascas-research-eval-", dir=os.environ.get("TMPDIR"))

from core import research  # noqa: E402

QUESTIONS = [
    ("What is the capital of Australia?", ["canberra"]),
    ("Who wrote Pride and Prejudice?", ["austen"]),
    ("In what year did the Berlin Wall fall?", ["1989"]),
    ("What is the chemical symbol for gold?", ["au"]),
    ("Who created the Linux kernel?", ["torvalds"]),
    ("What is the default port for SSH?", ["22"]),
    ("Which Linux command lists block devices like disks and partitions?", ["lsblk"]),
    ("What does the W taint flag mean in the Linux kernel?", ["warn"]),
    ("How do I list the kernel modules currently loaded in Linux?", ["lsmod"]),
    ("What is the boiling point of water at sea level in Fahrenheit?", ["212"]),
    ("Which planet is the largest in the solar system?", ["jupiter"]),
    ("What file sets kernel module options in Ubuntu, such as disabling a driver's power saving?", ["modprobe.d"]),
]


def main():
    depth = "deep" if "--deep" in sys.argv else "quick"
    rows = []
    for q, want in QUESTIONS:
        t = time.time()
        a = research.answer(q, depth=depth, use_cache=False)
        secs = time.time() - t
        hit = a["answered"] and any(w in a["text"].lower() for w in want)   # a checked answer, not a page list
        rows.append((q, hit, a["answered"], a["confirmed"], a.get("dropped", 0), secs))
        print(f"{'✓' if hit else '✗'} {secs:5.1f}s  {'checked' if a['answered'] else 'no answer':9} "
              f"{'2+ sources' if a['confirmed'] else '1 source ':10} dropped={a.get('dropped', 0)}  {q}\n"
              f"      → {a['text'][:220]}")
    n = len(rows)
    print(f"\ncorrect {sum(r[1] for r in rows)}/{n} · answered {sum(r[2] for r in rows)}/{n} · "
          f"confirmed by 2+ sources {sum(r[3] for r in rows)}/{n} · invented sentences dropped {sum(r[4] for r in rows)} · "
          f"median {sorted(r[5] for r in rows)[n // 2]:.1f}s, max {max(r[5] for r in rows):.1f}s")


if __name__ == "__main__":
    main()
