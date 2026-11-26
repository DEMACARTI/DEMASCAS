#!/usr/bin/env python3
"""How good is a model at writing code? Medium-to-hard problems with hidden tests, per model.

    ../venv/bin/python scripts/specialist_codebench.py [--models qwen3.6:35b-a3b,qwen3.5:9b] [--only 1,4] [--max-tokens 16000]
        [--mode think | nothink | budget:3000 | nothink,budget:3000,think] [--repair 2]
    ../venv/bin/python scripts/specialist_codebench.py --selftest     # the tests against known-good / known-bad code

The model sees only the problem statement and writes one Python function or class. The code then runs in
the sandbox (no network, rlimits) against hidden tests: hundreds of random inputs compared with a slow but
obviously-correct reference, edge cases, and — where the problem needs a fast algorithm — a timed large
input. Scored on problems fully passed, the share of tests passed, time and tokens.

--mode is the thinking per round (a comma list: round 1, round 2, … — the last one repeats); --repair R
lets a failed solution be fixed up to R times from the first failing tests, like the real code skill does.
"""

import argparse
import json
import os
import re
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core.specialists import sandbox  # noqa: E402

# Every test file starts with this: run checks, count, print "RESULT passed/total".
HARNESS = r'''
import random, sys, time, math
random.seed(12345)
from solution import *
P = T = 0
FAIL = []
def check(name, got, want):
    global P, T
    T += 1
    ok = (abs(got - want) < 1e-6) if isinstance(want, float) and isinstance(got, (int, float)) else got == want
    if ok:
        P += 1
    elif len(FAIL) < 3:
        FAIL.append(f"{name}: got {str(got)[:80]} want {str(want)[:80]}")
def run(name, fn):
    global T
    try:
        fn()
    except Exception as e:
        T += 1
        if len(FAIL) < 3:
            FAIL.append(f"{name}: {type(e).__name__}: {str(e)[:120]}")
import signal
class TooSlow(Exception):
    pass
def _alarm(*_):
    raise TooSlow()
signal.signal(signal.SIGALRM, _alarm)
def timed(name, fn, limit):
    global P, T
    t = time.time()
    signal.setitimer(signal.ITIMER_REAL, limit * 3)   # a hopeless solution fails this test, not the whole run
    try:
        fn()
        T += 1
        if time.time() - t <= limit:
            P += 1
        elif len(FAIL) < 3:
            FAIL.append(f"{name}: too slow ({time.time() - t:.1f}s > {limit}s)")
    except TooSlow:
        T += 1
        if len(FAIL) < 3:
            FAIL.append(f"{name}: too slow (stopped after {limit * 3}s)")
    except Exception as e:
        T += 1
        if len(FAIL) < 3:
            FAIL.append(f"{name}: {type(e).__name__}: {str(e)[:120]}")
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
'''
FOOTER = r'''
for f in FAIL:
    print("FAIL", f)
print(f"RESULT {P}/{T}")
'''

TASKS = [
    {
        "name": "longest_valid_parentheses",
        "prompt": "Write `longest_valid_parentheses(s: str) -> int`: the length of the longest substring of s "
                  "(made only of '(' and ')') that is a well-formed parentheses string. Must handle len(s) up to 200000 fast.",
        "tests": r'''
def ref(s):
    best = 0
    for i in range(len(s)):
        bal = 0
        for j in range(i, len(s)):
            bal += 1 if s[j] == "(" else -1
            if bal < 0: break
            if bal == 0: best = max(best, j - i + 1)
    return best
for case in ["", "(", ")", "()", "(()", ")()())", "()(()", "()(())", "((()))())("]:
    run(case, lambda: check(repr(case), longest_valid_parentheses(case), ref(case)))
for _ in range(300):
    s = "".join(random.choice("()") for _ in range(random.randint(0, 30)))
    run(s, lambda: check(s, longest_valid_parentheses(s), ref(s)))
big = "".join(random.choice("()") for _ in range(200000))
timed("200k chars", lambda: longest_valid_parentheses(big), 2.0)
''',
    },
    {
        "name": "count_inversions",
        "prompt": "Write `count_inversions(a: list[int]) -> int`: the number of pairs i < j with a[i] > a[j]. "
                  "Must handle 200000 elements in about a second.",
        "tests": r'''
def ref(a):
    return sum(1 for i in range(len(a)) for j in range(i + 1, len(a)) if a[i] > a[j])
for _ in range(300):
    a = [random.randint(-5, 5) for _ in range(random.randint(0, 25))]
    run(str(a), lambda: check(str(a), count_inversions(list(a)), ref(a)))
big = [random.randint(-10**9, 10**9) for _ in range(200000)]
timed("200k ints", lambda: count_inversions(big), 3.0)
''',
    },
    {
        "name": "sliding_median",
        "prompt": "Write `sliding_median(nums: list[int], k: int) -> list[float]`: the median of every window of k "
                  "consecutive numbers, left to right (for even k the mean of the two middle values). 1 <= k <= len(nums). "
                  "Must handle len(nums) = 100000, k = 5000 in a few seconds.",
        "tests": r'''
def ref(nums, k):
    out = []
    for i in range(len(nums) - k + 1):
        w = sorted(nums[i:i + k])
        out.append(float(w[k // 2]) if k % 2 else (w[k // 2 - 1] + w[k // 2]) / 2)
    return out
for _ in range(250):
    n = random.randint(1, 25); k = random.randint(1, n)
    nums = [random.randint(-6, 6) for _ in range(n)]
    def one():
        got = sliding_median(list(nums), k)
        want = ref(nums, k)
        check(f"{nums} k={k}", len(got) == len(want) and all(abs(x - y) < 1e-9 for x, y in zip(got, want)), True)
    run("random", one)
big = [random.randint(-10**6, 10**6) for _ in range(100000)]
timed("100k, k=5000", lambda: sliding_median(big, 5000), 6.0)
''',
    },
    {
        "name": "LRUCache",
        "prompt": "Write a class `LRUCache` with `__init__(self, capacity: int)`, `get(self, key: int) -> int` "
                  "(the value, or -1 if absent; counts as a use) and `put(self, key: int, value: int) -> None` "
                  "(insert or update; counts as a use; when over capacity, evict the least recently used key). "
                  "Both operations O(1).",
        "tests": r'''
from collections import OrderedDict
class Ref:
    def __init__(self, c): self.c, self.d = c, OrderedDict()
    def get(self, k):
        if k not in self.d: return -1
        self.d.move_to_end(k); return self.d[k]
    def put(self, k, v):
        self.d[k] = v; self.d.move_to_end(k)
        if len(self.d) > self.c: self.d.popitem(last=False)
for _ in range(200):
    cap = random.randint(1, 5)
    def one():
        a, b = LRUCache(cap), Ref(cap)
        for _ in range(60):
            k = random.randint(0, 8)
            if random.random() < 0.5:
                check("get", a.get(k), b.get(k))
            else:
                v = random.randint(0, 99); a.put(k, v); b.put(k, v)
    run("ops", one)
def many():
    c = LRUCache(1000)
    for i in range(300000):
        c.put(i % 5000, i); c.get((i * 7) % 5000)
timed("300k ops", many, 3.0)
''',
    },
    {
        "name": "eval_expr",
        "prompt": "Write `eval_expr(s: str) -> float`: evaluate an arithmetic expression with non-negative integer "
                  "literals, + - * /, parentheses, unary minus (e.g. '-(2+3)*-4') and arbitrary spaces. "
                  "Usual precedence, left-associative, '/' is true division. Do NOT use eval/exec/compile or ast.",
        "tests": r'''
import re
src = open("solution.py").read()
check("no eval/exec/ast", bool(re.search(r"\b(eval|exec|compile)\s*\(|import ast|from ast", src)), False)
def gen(d=0):
    r = random.random()
    if d > 3 or r < 0.3:
        return str(random.randint(0, 20))
    if r < 0.45:
        return "-" + gen(d + 1)
    if r < 0.6:
        return "(" + gen(d + 1) + ")"
    op = random.choice(["+", "-", "*", "/", " + ", " * "])
    return gen(d + 1) + op + gen(d + 1)
for case in ["1+2*3", "(1+2)*3", "10/4", "2*-3", "-(2+3)*-4", " 7 - 2 - 1 ", "2/2/2", "--3", "1 - -1"]:
    run(case, lambda: check(case, float(eval_expr(case)), float(eval(case))))
n = 0
while n < 300:
    e = gen()
    try:
        want = float(eval(e))
    except ZeroDivisionError:
        continue
    n += 1
    run(e, lambda: check(e, float(eval_expr(e)), want))
''',
    },
    {
        "name": "shortest_path_with_eliminations",
        "prompt": "Write `shortest_path(grid: list[list[int]], k: int) -> int`: grid cells are 0 (empty) or 1 (wall). "
                  "Move up/down/left/right from the top-left to the bottom-right corner; you may walk through at most k "
                  "walls. Return the minimum number of steps, or -1 if impossible. Grids up to 40x40, k up to 1600.",
        "tests": r'''
from collections import deque
def ref(g, k):
    R, C = len(g), len(g[0])
    best = {}
    q = deque([(0, 0, g[0][0], 0)])
    if g[0][0] > k: return -1
    seen = {(0, 0, g[0][0])}
    while q:
        r, c, used, d = q.popleft()
        if (r, c) == (R - 1, C - 1): return d
        for dr, dc in ((1,0),(-1,0),(0,1),(0,-1)):
            nr, nc = r + dr, c + dc
            if 0 <= nr < R and 0 <= nc < C:
                u = used + g[nr][nc]
                if u <= k and (nr, nc, u) not in seen:
                    seen.add((nr, nc, u)); q.append((nr, nc, u, d + 1))
    return -1
for _ in range(250):
    R, C = random.randint(1, 7), random.randint(1, 7)
    g = [[1 if random.random() < 0.4 else 0 for _ in range(C)] for _ in range(R)]
    g[0][0] = 0
    k = random.randint(0, 4)
    run("grid", lambda: check(f"{g} k={k}", shortest_path([row[:] for row in g], k), ref(g, k)))
G = [[1 if random.random() < 0.5 else 0 for _ in range(40)] for _ in range(40)]; G[0][0] = 0
timed("40x40 k=30", lambda: shortest_path(G, 30), 4.0)
''',
    },
    {
        "name": "word_break_all",
        "prompt": "Write `word_break_all(s: str, words: list[str]) -> list[str]`: every way to split s into a sequence "
                  "of dictionary words (words may repeat), each returned as the words joined by single spaces, the "
                  "list sorted alphabetically. Return [] if there is none.",
        "tests": r'''
def ref(s, words):
    ws = set(words); out = []
    def go(i, acc):
        if i == len(s): out.append(" ".join(acc)); return
        for j in range(i + 1, len(s) + 1):
            if s[i:j] in ws: go(j, acc + [s[i:j]])
    go(0, [])
    return sorted(out)
run("catsanddog", lambda: check("catsanddog", word_break_all("catsanddog", ["cat","cats","and","sand","dog"]), ["cat sand dog", "cats and dog"]))
for _ in range(250):
    words = list({"".join(random.choice("ab") for _ in range(random.randint(1, 3))) for _ in range(random.randint(1, 6))})
    s = "".join(random.choice(words) for _ in range(random.randint(0, 5))) if random.random() < 0.8 else "".join(random.choice("ab") for _ in range(random.randint(1, 8)))
    run(s, lambda: check(f"{s} {words}", word_break_all(s, list(words)), ref(s, words)))
''',
    },
    {
        "name": "max_points_on_line",
        "prompt": "Write `max_points(points: list[list[int]]) -> int`: the largest number of the given points (integer "
                  "coordinates, duplicates possible — duplicates count separately) that lie on one straight line.",
        "tests": r'''
def ref(p):
    n = len(p)
    if n <= 2: return n
    best = 0
    for i in range(n):
        for j in range(n):
            if i == j: continue
            (x1, y1), (x2, y2) = p[i], p[j]
            if (x1, y1) == (x2, y2):
                cnt = sum(1 for q in p if q[0] == x1 and q[1] == y1)
            else:
                cnt = sum(1 for (x, y) in p if (x2 - x1) * (y - y1) == (y2 - y1) * (x - x1))
            best = max(best, cnt)
    return best
for _ in range(300):
    pts = [[random.randint(-4, 4), random.randint(-4, 4)] for _ in range(random.randint(0, 10))]
    run(str(pts), lambda: check(str(pts), max_points([q[:] for q in pts]), ref(pts)))
big = [[random.randint(-10**4, 10**4), random.randint(-10**4, 10**4)] for _ in range(600)]
timed("600 points", lambda: max_points(big), 4.0)
''',
    },
    {
        "name": "trap_rain_water_2d",
        "prompt": "Write `trap_rain_water(height: list[list[int]]) -> int`: given a 2D elevation map (non-negative "
                  "heights), how much water stays trapped after rain? Water escapes off the edges of the map. "
                  "Maps up to 200x200.",
        "tests": r'''
def ref(h):
    R = len(h); C = len(h[0]) if R else 0
    if R < 3 or C < 3: return 0
    INF = float("inf")
    lvl = [[h[r][c] if r in (0, R - 1) or c in (0, C - 1) else INF for c in range(C)] for r in range(R)]
    changed = True
    while changed:
        changed = False
        for r in range(1, R - 1):
            for c in range(1, C - 1):
                m = min(lvl[r-1][c], lvl[r+1][c], lvl[r][c-1], lvl[r][c+1])
                v = max(h[r][c], m)
                if v < lvl[r][c]:
                    lvl[r][c] = v; changed = True
    return sum(lvl[r][c] - h[r][c] for r in range(R) for c in range(C))
run("example", lambda: check("example", trap_rain_water([[1,4,3,1,3,2],[3,2,1,3,2,4],[2,3,3,2,3,1]]), 4))
for _ in range(250):
    R, C = random.randint(1, 7), random.randint(1, 7)
    h = [[random.randint(0, 6) for _ in range(C)] for _ in range(R)]
    run("map", lambda: check(str(h), trap_rain_water([row[:] for row in h]), ref(h)))
H = [[random.randint(0, 10**4) for _ in range(200)] for _ in range(200)]
timed("200x200", lambda: trap_rain_water(H), 4.0)
''',
    },
    {
        "name": "min_window_substring",
        "prompt": "Write `min_window(s: str, t: str) -> str`: the shortest substring of s containing every character "
                  "of t with at least its multiplicity in t. If several have the minimum length, return the leftmost; "
                  "if none, return ''. t is non-empty. Must handle len(s) = 200000 fast.",
        "tests": r'''
from collections import Counter
def ref(s, t):
    need = Counter(t)
    for L in range(len(t), len(s) + 1):
        for i in range(len(s) - L + 1):
            w = Counter(s[i:i + L])
            if all(w[c] >= n for c, n in need.items()):
                return s[i:i + L]
    return ""
run("ADOBECODEBANC", lambda: check("ADOBECODEBANC", min_window("ADOBECODEBANC", "ABC"), "BANC"))
for _ in range(300):
    s = "".join(random.choice("abc") for _ in range(random.randint(0, 14)))
    t = "".join(random.choice("abc") for _ in range(random.randint(1, 4)))
    run(f"{s}/{t}", lambda: check(f"{s}/{t}", min_window(s, t), ref(s, t)))
big = "".join(random.choice("abcdefghij") for _ in range(200000))
timed("200k chars", lambda: min_window(big, "aabbccddj"), 2.0)
''',
    },
]

SYSTEM = ("You are an expert Python programmer. Solve the task with correct, efficient code. Standard library only. "
          "Reply with exactly one ```python code block containing the complete solution (no tests, no input reading).")


def code_of(text: str) -> str:
    blocks = re.findall(r"```(?:python|py)?\s*\n(.*?)```", text or "", re.S)
    return max(blocks, key=len) if blocks else ""


def grade(task: dict, code: str, workdir: str) -> dict:
    os.makedirs(workdir, exist_ok=True)
    open(os.path.join(workdir, "solution.py"), "w").write(code)
    open(os.path.join(workdir, "test.py"), "w").write(HARNESS + task["tests"] + FOOTER)
    r = sandbox.run([sandbox.python_exe(), "test.py"], workdir, timeout=120, cpu=120, mem=3 << 30)
    m = re.search(r"RESULT (\d+)/(\d+)", r["stdout"])
    passed, total = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
    why = [l[5:] for l in r["stdout"].splitlines() if l.startswith("FAIL ")]
    if not m:
        why = ["timed out" if r["timeout"] else (r["stderr"].strip().splitlines() or ["no output"])[-1][:160]]
    return {"passed": passed, "total": total, "ok": bool(m) and total > 0 and passed == total, "why": why}


def think_of(mode: str):
    mode = mode.strip()
    if mode.startswith("budget:"):
        return int(mode.split(":", 1)[1])
    return {"think": True, "nothink": False}[mode]


REPAIR = ("{prompt}\n\nYour solution:\n```python\n{code}\n```\n\nIt failed these hidden tests:\n{fails}\n\n"
          "Fix it. Reply with exactly one ```python block with the complete corrected solution.")


def bench(model: str, tasks, max_tokens: int, out_dir: str, modes=("think",), repair: int = 0) -> dict:
    from core.specialists import slot as S
    s = S.Slot(tiers_fn=lambda: {"big": [model], "mid": [model]})
    s.fit = lambda m, sizes=None: (True, "bench")
    lease = s.acquire("codebench", "big", skill=model)
    rows = []
    try:
        t0 = time.time()
        lease.chat("", "ok", max_tokens=1)
        load = time.time() - t0
        for i, task in enumerate(tasks):
            t, toks, prompt, code, g, rnd = time.time(), 0, task["prompt"], "", None, 0
            for rnd in range(1 + repair):
                think = think_of(modes[min(rnd, len(modes) - 1)])
                try:
                    text = lease.chat(SYSTEM, prompt, think=think, max_tokens=max_tokens, temperature=0.2, timeout=900)
                except Exception as e:
                    text = f"(error: {e})"
                toks += int((re.findall(r"\d+", lease.progress) or [0])[0])
                code = code_of(text) or code
                g = grade(task, code, os.path.join(out_dir, model.replace(":", "_"), task["name"], str(rnd + 1))) \
                    if code else {"passed": 0, "total": 0, "ok": False, "why": ["no code (ran out of thinking room?)"]}
                if g["ok"] or not code:
                    break
                prompt = REPAIR.format(prompt=task["prompt"], code=code,
                                       fails="\n".join(f"- {w}" for w in g["why"][:3]) or "- (no details)")
            secs = time.time() - t
            rows.append({"task": task["name"], "s": round(secs, 1), "tokens": toks, "rounds": rnd + 1, **g})
            share = f"{g['passed']}/{g['total']}" if g["total"] else "-"
            print(f"  {'✓' if g['ok'] else '✗'} {secs:6.1f}s {toks:6} tok  r{rnd + 1}  {task['name']:32} tests {share:9} "
                  f"{'; '.join(g['why'])[:150]}", flush=True)
    finally:
        lease.release()
    return {"model": model, "mode": ",".join(modes) + (f" +repair{repair}" if repair else ""),
            "solved": sum(r["ok"] for r in rows), "n": len(rows), "load_s": round(load, 1),
            "test_share": round(sum(r["passed"] for r in rows) / max(1, sum(r["total"] for r in rows)), 3),
            "avg_s": round(sum(r["s"] for r in rows) / max(1, len(rows)), 1),
            "avg_tokens": round(sum(r["tokens"] for r in rows) / max(1, len(rows))), "rows": rows}


GOOD = {
    "longest_valid_parentheses": "def longest_valid_parentheses(s):\n    st=[-1];b=0\n    for i,ch in enumerate(s):\n        if ch=='(':\n            st.append(i)\n        else:\n            st.pop()\n            if not st: st.append(i)\n            else: b=max(b,i-st[-1])\n    return b\n",
    "count_inversions": "def count_inversions(a):\n    def go(x):\n        if len(x)<2: return x,0\n        m=len(x)//2;l,a1=go(x[:m]);r,a2=go(x[m:]);o=[];i=j=0;c=a1+a2\n        while i<len(l) and j<len(r):\n            if l[i]<=r[j]: o.append(l[i]);i+=1\n            else: o.append(r[j]);j+=1;c+=len(l)-i\n        o+=l[i:];o+=r[j:];return o,c\n    return go(list(a))[1]\n",
    "eval_expr": "def eval_expr(s):\n    s=s.replace(' ','');i=0\n    def num():\n        nonlocal i\n        if s[i]=='-': i+=1; return -num()\n        if s[i]=='(':\n            i+=1;v=add();i+=1;return v\n        j=i\n        while i<len(s) and s[i].isdigit(): i+=1\n        return float(s[j:i])\n    def mul():\n        nonlocal i\n        v=num()\n        while i<len(s) and s[i] in '*/':\n            o=s[i];i+=1;w=num();v=v*w if o=='*' else v/w\n        return v\n    def add():\n        nonlocal i\n        v=mul()\n        while i<len(s) and s[i] in '+-':\n            o=s[i];i+=1;w=mul();v=v+w if o=='+' else v-w\n        return v\n    return add()\n",
    "sliding_median": "import bisect\ndef sliding_median(nums,k):\n    w=sorted(nums[:k]);o=[]\n    def med(): return float(w[k//2]) if k%2 else (w[k//2-1]+w[k//2])/2\n    o.append(med())\n    for i in range(k,len(nums)):\n        del w[bisect.bisect_left(w,nums[i-k])];bisect.insort(w,nums[i]);o.append(med())\n    return o\n",
    "LRUCache": "from collections import OrderedDict\nclass LRUCache:\n    def __init__(self,c): self.c=c;self.d=OrderedDict()\n    def get(self,k):\n        if k not in self.d: return -1\n        self.d.move_to_end(k);return self.d[k]\n    def put(self,k,v):\n        self.d[k]=v;self.d.move_to_end(k)\n        if len(self.d)>self.c: self.d.popitem(last=False)\n",
    "shortest_path_with_eliminations": "from collections import deque\ndef shortest_path(g,k):\n    R,C=len(g),len(g[0])\n    if R==1 and C==1: return 0\n    k=min(k,R+C)\n    best=[[-1]*C for _ in range(R)];best[0][0]=k\n    q=deque([(0,0,k,0)])\n    while q:\n        r,c,left,d=q.popleft()\n        for dr,dc in ((1,0),(-1,0),(0,1),(0,-1)):\n            nr,nc=r+dr,c+dc\n            if 0<=nr<R and 0<=nc<C:\n                nl=left-g[nr][nc]\n                if nl<0 or nl<=best[nr][nc]: continue\n                if (nr,nc)==(R-1,C-1): return d+1\n                best[nr][nc]=nl;q.append((nr,nc,nl,d+1))\n    return -1\n",
    "word_break_all": "from functools import lru_cache\ndef word_break_all(s,words):\n    ws=set(words)\n    @lru_cache(None)\n    def go(i):\n        if i==len(s): return ['']\n        out=[]\n        for j in range(i+1,len(s)+1):\n            if s[i:j] in ws:\n                for rest in go(j): out.append(s[i:j]+(' '+rest if rest else ''))\n        return out\n    return sorted(go(0)) if s else ['']\n",
    "max_points_on_line": "from math import gcd\nfrom collections import Counter\ndef max_points(p):\n    n=len(p)\n    if n<=2: return n\n    best=0\n    for i in range(n):\n        cnt=Counter();dup=0\n        for j in range(n):\n            if j==i: continue\n            dx=p[j][0]-p[i][0];dy=p[j][1]-p[i][1]\n            if dx==0 and dy==0: dup+=1;continue\n            g=gcd(dx,dy);dx//=g;dy//=g\n            if dx<0 or (dx==0 and dy<0): dx,dy=-dx,-dy\n            cnt[(dx,dy)]+=1\n        best=max(best,dup+1+(max(cnt.values()) if cnt else 0))\n    return best\n",
    "trap_rain_water_2d": "import heapq\ndef trap_rain_water(h):\n    R=len(h);C=len(h[0]) if R else 0\n    if R<3 or C<3: return 0\n    seen=[[False]*C for _ in range(R)];pq=[]\n    for r in range(R):\n        for c in range(C):\n            if r in (0,R-1) or c in (0,C-1): heapq.heappush(pq,(h[r][c],r,c));seen[r][c]=True\n    w=0\n    while pq:\n        v,r,c=heapq.heappop(pq)\n        for nr,nc in ((r+1,c),(r-1,c),(r,c+1),(r,c-1)):\n            if 0<=nr<R and 0<=nc<C and not seen[nr][nc]:\n                seen[nr][nc]=True;w+=max(0,v-h[nr][nc]);heapq.heappush(pq,(max(v,h[nr][nc]),nr,nc))\n    return w\n",
    "min_window_substring": "from collections import Counter\ndef min_window(s,t):\n    need=Counter(t);miss=len(t);l=0;best=(0,10**9)\n    for r,ch in enumerate(s):\n        if need[ch]>0: miss-=1\n        need[ch]-=1\n        while miss==0:\n            if r-l<best[1]-best[0]: best=(l,r)\n            need[s[l]]+=1\n            if need[s[l]]>0: miss+=1\n            l+=1\n    return '' if best[1]==10**9 else s[best[0]:best[1]+1]\n",
}
BAD = {
    "longest_valid_parentheses": "def longest_valid_parentheses(s):\n    return s.count('(')*2 if s.count('(')<=s.count(')') else s.count(')')*2\n",
    "count_inversions": "def count_inversions(a):\n    return sum(1 for i in range(len(a)) for j in range(i+1,len(a)) if a[i]>a[j])\n",
    "eval_expr": "def eval_expr(s):\n    return float(eval(s))\n",
}


def selftest():
    """Known-good code must pass everything; known-bad code must fail (wrong, too slow, or uses eval)."""
    by = {t["name"]: t for t in TASKS}
    d = tempfile.mkdtemp(prefix="codebench-selftest-", dir=os.environ.get("TMPDIR"))
    ok = True
    for name, code in GOOD.items():
        g = grade(by[name], code, os.path.join(d, "good", name))
        print(f"good {name:28} {g['passed']}/{g['total']} {'OK' if g['ok'] else 'PROBLEM ' + str(g['why'])}")
        ok &= g["ok"]
    for name, code in BAD.items():
        g = grade(by[name], code, os.path.join(d, "bad", name))
        print(f"bad  {name:28} {g['passed']}/{g['total']} {'OK (caught)' if not g['ok'] else 'PROBLEM: passed'} {g['why'][:1]}")
        ok &= not g["ok"]
    # every task's tests must at least run (reference + harness) against a stub
    for t in TASKS:
        g = grade(t, "", os.path.join(d, "stub", t["name"]))
        print(f"stub {t['name']:28} {g['passed']}/{g['total']} (must fail, not crash the harness)")
        ok &= g["total"] > 0 and not g["ok"]
    print("SELFTEST", "PASS" if ok else "FAIL")
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default="qwen3.6:35b-a3b")
    ap.add_argument("--only", default="")
    ap.add_argument("--max-tokens", type=int, default=16000)
    ap.add_argument("--mode", default="think", help="thinking per round: think | nothink | budget:N, comma list")
    ap.add_argument("--repair", type=int, default=0, help="fix rounds after a failure, from the failing tests")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        sys.exit(0 if selftest() else 1)
    tasks = [TASKS[int(i) - 1] for i in a.only.split(",")] if a.only else TASKS
    out_dir = tempfile.mkdtemp(prefix="codebench-", dir=os.environ.get("TMPDIR"))
    out = []
    for m in a.models.split(","):
        print(f"\n== {m}", flush=True)
        out.append(bench(m.strip(), tasks, a.max_tokens, out_dir, a.mode.split(","), a.repair))
    print("\nmodel                     mode                         solved   tests passed   avg s   avg tokens   load s")
    for r in out:
        print(f"{r['model']:24} {r['mode']:28} {r['solved']:3}/{r['n']:<3} {r['test_share'] * 100:10.1f} %  "
              f"{r['avg_s']:7} {r['avg_tokens']:11} {r['load_s']:8}")
    path = os.path.join(out_dir, "results.json")
    json.dump(out, open(path, "w"), indent=1)
    print(f"\nDetails and the generated code: {out_dir}")
    from core.llm import rewarm_text_model
    rewarm_text_model()
    time.sleep(10)   # the rewarm runs in a background thread


if __name__ == "__main__":
    main()
