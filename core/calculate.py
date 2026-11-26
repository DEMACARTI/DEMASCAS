"""
DEMASCAS — core/calculate.py
Exact answers for numbers and dates — the language model guesses arithmetic ("about two and a half months" from
25 November to New Year), so it writes the expression and this computes it.

  calculate(expression)   a Python expression over numbers, math and dates, e.g.
                            (date(2027, 1, 1) - today()).days
                            months_between(today(), date(2027, 1, 1))   → '1 month and 7 days'
                            sqrt(2) * 15 / 100,  round(1250 * 1.18, 2),  weekday(date(2026, 12, 25))

The expression is checked node by node (no imports, no attribute starting with "_", only the functions below) and
runs in a separate process with CPU and memory limits, so a huge power or an endless loop can't hang the server.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys

_FUNCS = {
    # numbers
    "abs", "round", "min", "max", "sum", "len", "int", "float", "divmod", "pow", "range", "sorted", "list", "str",
    "sqrt", "log", "log10", "log2", "exp", "sin", "cos", "tan", "asin", "acos", "atan", "atan2", "degrees",
    "radians", "floor", "ceil", "factorial", "comb", "perm", "gcd", "lcm", "hypot", "isqrt", "fsum", "prod",
    "mean", "median", "stdev",
    # dates
    "date", "datetime", "timedelta", "time", "today", "now", "days_between", "months_between", "weekday",
    "add_days", "add_months",
}
_NAMES = _FUNCS | {"pi", "e", "tau", "inf", "True", "False", "None"}
_NODES = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.IfExp, ast.Call, ast.Name,
          ast.Load, ast.Constant, ast.Attribute, ast.Tuple, ast.List, ast.keyword, ast.Subscript, ast.Slice,
          ast.operator, ast.unaryop, ast.cmpop, ast.boolop, ast.GeneratorExp, ast.ListComp, ast.comprehension,
          ast.Store)

_RUNNER = r'''
import json, math, statistics, sys, resource
from datetime import date, datetime, time, timedelta
resource.setrlimit(resource.RLIMIT_CPU, (2, 2))
resource.setrlimit(resource.RLIMIT_AS, (512 << 20, 512 << 20))
sys.set_int_max_str_digits(5000)
def today(): return date.today()
def now(): return datetime.now()
def _d(x): return x.date() if isinstance(x, datetime) else x
def days_between(a, b): return (_d(b) - _d(a)).days
def add_days(a, n): return a + timedelta(days=n)
def add_months(a, n):
    import calendar
    m = a.month - 1 + n
    y, m = a.year + m // 12, m % 12 + 1
    return a.replace(year=y, month=m, day=min(a.day, calendar.monthrange(y, m)[1]))
def months_between(a, b):
    """Whole months and the days left over: '1 month and 7 days' for 25 Nov → 1 Jan."""
    a, b = _d(a), _d(b)
    sign = 1
    if b < a: a, b, sign = b, a, -1
    m = (b.year - a.year) * 12 + b.month - a.month
    if add_months(a, m) > b: m -= 1
    d = (b - add_months(a, m)).days
    s = f"{m} month{'s' * (m != 1)} and {d} day{'s' * (d != 1)}"
    return s if sign > 0 else "minus " + s
def weekday(a): return a.strftime("%A")
ns = {k: getattr(math, k) for k in dir(math) if not k.startswith("_")}
ns.update(mean=statistics.mean, median=statistics.median, stdev=statistics.stdev, date=date, datetime=datetime,
          time=time, timedelta=timedelta, today=today, now=now, days_between=days_between, add_days=add_days,
          add_months=add_months, months_between=months_between, weekday=weekday, abs=abs, round=round, min=min,
          max=max, sum=sum, len=len, int=int, float=float, divmod=divmod, pow=pow, range=range, sorted=sorted,
          list=list, str=str, inf=float("inf"))
v = eval(compile(sys.argv[1], "<calc>", "eval"), {"__builtins__": {"__import__": __import__}}, ns)
if isinstance(v, float) and v.is_integer() and abs(v) < 1e15: v = int(v)
print(json.dumps({"value": str(v) if not isinstance(v, (int, float, str, list, tuple)) else v}, default=str))
'''


def check(expression: str) -> str:
    """'' if the expression only uses allowed things, else why not."""
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as e:
        return f"not a valid expression ({e.msg})"
    for node in ast.walk(tree):
        if not isinstance(node, _NODES):
            return f"{type(node).__name__} isn't allowed"
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            return "private attributes aren't allowed"
        if isinstance(node, ast.Name) and node.id not in _NAMES and not isinstance(node.ctx, ast.Store):
            # comprehension variables are fine
            if not any(isinstance(c, ast.comprehension) and isinstance(c.target, ast.Name) and c.target.id == node.id
                       for c in ast.walk(tree)):
                return f"unknown name '{node.id}'"
    return ""


def calculate(expression: str) -> str:
    """Compute a maths or date expression exactly. Returns the value, or why it couldn't."""
    expression = (expression or "").strip()
    if not expression:
        return "[-] No expression given."
    if len(expression) > 500:
        return "[-] That expression is too long."
    why = check(expression)
    if why:
        return f"[-] Can't compute that: {why}. Use numbers, + - * / ** %, math functions and date(...), today(), " \
               f"days_between(a, b), months_between(a, b), add_days, add_months, weekday."
    try:
        p = subprocess.run([sys.executable, "-I", "-c", _RUNNER, expression], capture_output=True, text=True,
                           timeout=5)
    except subprocess.TimeoutExpired:
        return "[-] That took too long to compute."
    if p.returncode != 0:
        err = (p.stderr.strip().splitlines() or ["the number got too big"])[-1]
        return f"[-] Can't compute {expression}: {err[:200]}"
    try:
        value = json.loads(p.stdout)["value"]
    except (ValueError, KeyError):
        return f"[-] Can't compute {expression}."
    return f"{expression} = {value}"
