"""
DEMASCAS — core/routines.py
Finds the user's routines in what the observer recorded (core/observer.py),
runs them on request, and suggests them at the usual time.

  habit     — something started at about the same time on most weekdays
              (or weekends): "around 9:30 you open Gmail and VS Code"
  workflow  — things used together in order, on several days:
              "after opening the DEMASCAS repo you open Brave on localhost and a terminal"
  process   — the same run of terminal commands on several days
  taught    — "watch me, this is my study setup" … "done"

Mining is plain statistics (no LLM); the LLM only gives a found routine a name.
Routines live in ~/.demascas/routines.json; each step is an ordinary tool call
(open_application, open_url, open_file, run_command), so running one is just
running those tools. Terminal commands open in a terminal, typed in, for you
to start — a routine never runs a command on its own.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import statistics
import threading
import time
from collections import defaultdict
from datetime import datetime
from typing import Callable

from core.utils import data_dir

MIN_DAYS = 3            # a pattern must show up on at least this many days
HABIT_SHARE = 0.6       # …and on this share of the active days of that kind
HABIT_WINDOW = 45       # minutes: how tightly the start times must cluster
SESSION_GAP = 10 * 60   # seconds of nothing that split a day into sessions
MINE_DAYS = 28
TRIVIAL_COMMANDS = re.compile(r"^(ls|ll|la|clear|pwd|history|exit|cd|cd \.\.|cd ~|nano|vim?|top|htop)\b\s*$")

_lock = threading.Lock()


def _path() -> str:
    return data_dir("routines.json")


def load() -> dict:
    try:
        with open(_path()) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"routines": [], "mined_at": 0}


def save(data: dict) -> None:
    os.makedirs(os.path.dirname(_path()), exist_ok=True)
    tmp = _path() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, _path())


# ══════════════════════════════════════════════════════════════════════
# Mining (pure functions over observer events)
# ══════════════════════════════════════════════════════════════════════

def _label(app: str) -> str:
    from core.observer import _app_label
    return _app_label(app)


def _items(e: dict) -> list[tuple[str, str]]:
    """What an event shows the user using: ("app", "VS Code"), ("site", "github.com"), ("file", path)."""
    if e["kind"] == "focus":
        out = [("app", _label(e["app"]))] if e["app"] else []
        if e.get("detail"):
            out.append(("site", e["detail"]))
        return out
    if e["kind"] == "file":
        return [("file", e["detail"])]
    return []


def _day_kind(day: str) -> str:
    return "weekend" if datetime.strptime(day, "%Y-%m-%d").weekday() >= 5 else "weekday"


def _minute(ts: float) -> int:
    t = datetime.fromtimestamp(ts)
    return t.hour * 60 + t.minute


def _clock(minute: int) -> str:
    h, m = divmod(int(minute) % 1440, 60)
    return datetime(2000, 1, 1, h, m).strftime("%-I:%M %p")


def _part_of_day(minute: int) -> str:
    return ("morning" if minute < 12 * 60 else "afternoon" if minute < 17 * 60
            else "evening" if minute < 21 * 60 else "night")


def _rid(*parts) -> str:
    return hashlib.sha1(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:10]


def find_habits(days: dict[str, list[dict]]) -> list[dict]:
    """Things first used at about the same time on most days of a kind (weekday/weekend).
    Items whose times overlap are grouped into one routine."""
    found = []
    for kind in ("weekday", "weekend"):
        kind_days = {d: ev for d, ev in days.items() if _day_kind(d) == kind}
        if len(kind_days) < MIN_DAYS:
            continue
        first_use: dict[tuple, list[int]] = defaultdict(list)
        for ev in kind_days.values():
            seen: dict[tuple, int] = {}
            for e in ev:
                if e["kind"] == "focus" and e["end"] - e["start"] < 60:
                    continue  # passing through a window isn't using it
                for item in _items(e):
                    seen.setdefault(item, _minute(e["start"]))
            for item, minute in seen.items():
                first_use[item].append(minute)
        need = max(MIN_DAYS, HABIT_SHARE * len(kind_days))
        hits = []
        for item, minutes in first_use.items():
            minutes.sort()
            # densest HABIT_WINDOW-minute cluster of first-use times
            best = max((sum(1 for m in minutes[i:] if m - minutes[i] <= HABIT_WINDOW), i)
                       for i in range(len(minutes)))
            count, i = best
            if count >= need:
                cluster = [m for m in minutes[i:] if m - minutes[i] <= HABIT_WINDOW]
                hits.append({"item": list(item), "at": int(statistics.median(cluster)),
                             "days": count, "share": round(count / len(kind_days), 2)})
        # group items whose usual times are within the window of each other
        hits.sort(key=lambda h: h["at"])
        group: list[dict] = []
        for h in hits + [None]:
            if h and (not group or h["at"] - group[0]["at"] <= HABIT_WINDOW):
                group.append(h)
                continue
            if group:
                at = group[0]["at"]
                items = [g["item"] for g in group]
                found.append({
                    "id": _rid("habit", kind, sorted(map(tuple, items))),
                    "kind": "habit",
                    "trigger": {"days": kind, "at": at, "window": [at - 10, at + 30]},
                    "items": items,
                    "support": min(g["days"] for g in group),
                    "confidence": round(min(g["share"] for g in group), 2),
                    "summary": f"{kind}s around {_clock(at)}: " + ", ".join(_describe(i) for i in items),
                })
            group = [h] if h else []
    return found


def _sessions(ev: list[dict]) -> list[list[dict]]:
    out, cur, last_end = [], [], None
    for e in ev:
        if last_end is not None and e["start"] - last_end > SESSION_GAP:
            out.append(cur)
            cur = []
        cur.append(e)
        last_end = max(last_end or 0, e["end"])
    if cur:
        out.append(cur)
    return out


def find_workflows(days: dict[str, list[dict]], max_len: int = 4) -> list[dict]:
    """Ordered runs of 2–4 things used together (each the first use in its session) on ≥ MIN_DAYS days."""
    seen_on: dict[tuple, set] = defaultdict(set)
    for day, ev in days.items():
        for session in _sessions([e for e in ev if e["kind"] in ("focus", "file")]):
            order: list[tuple] = []
            for e in session:
                if e["kind"] == "focus" and e["end"] - e["start"] < 60:
                    continue
                for item in _items(e):
                    if item not in order:
                        order.append(item)
            for n in range(2, max_len + 1):
                for i in range(len(order) - n + 1):
                    seen_on[tuple(order[i:i + n])].add(day)
    frequent = {seq: d for seq, d in seen_on.items() if len(d) >= MIN_DAYS}
    # keep a run only if no longer run happened on (nearly) as many days
    keep = []
    for seq, d in frequent.items():
        longer = [s for s in frequent if len(s) > len(seq) and _contains(s, seq) and len(frequent[s]) >= len(d) - 1]
        if not longer and not _is_app_and_its_site(seq):
            keep.append((seq, d))
    keep.sort(key=lambda sd: (-len(sd[1]), -len(sd[0])))
    return [{
        "id": _rid("workflow", [list(i) for i in seq]),
        "kind": "workflow",
        "trigger": {"after": list(seq[0])},
        "items": [list(i) for i in seq],
        "support": len(d),
        "confidence": round(len(d) / max(1, len(days)), 2),
        "summary": " then ".join(_describe(i) for i in seq),
    } for seq, d in keep[:10]]


def _contains(longer: tuple, shorter: tuple) -> bool:
    return any(longer[i:i + len(shorter)] == shorter for i in range(len(longer) - len(shorter) + 1))


def _is_app_and_its_site(seq: tuple) -> bool:
    """("app","Brave") then ("site","github.com") is one thing — not a workflow."""
    return len(seq) == 2 and seq[0][0] == "app" and seq[1][0] == "site"


def _norm_command(cmd: str) -> str:
    return re.sub(r"\s+", " ", cmd.strip())


# Never offered as part of a routine
RISKY_COMMANDS = re.compile(r"(^|[;&|]\s*)(sudo\s+)?(reboot|shutdown|poweroff|halt|rm|mkfs|dd|kill|pkill|killall)\b")


def _cd(cwd: str, cmd: str) -> str | None:
    """The directory after `cmd` if it's a plain `cd` (else None). Paths are kept ~-relative."""
    m = re.match(r"^cd(?:\s+(.+))?$", cmd)
    if not m:
        return None
    target = (m.group(1) or "~").strip().strip("'\"").replace("\\ ", " ")
    if target in ("~", ""):
        return "~"
    if target == "-":
        return cwd
    base = "" if target.startswith(("/", "~")) else cwd + "/"
    parts = []
    for p in (base + target).split("/"):
        if p in ("", "."):
            continue
        if p == ".." and parts and parts[-1] != "~":
            parts.pop()
        elif p != "..":
            parts.append(p)
    path = "/".join(parts)
    return "/" + path if (base + target).startswith("/") else path


def _cd_command(path: str) -> str:
    if path.startswith("~/"):
        rest = path[2:]
        return f"cd ~/{shlex.quote(rest) if ' ' in rest else rest}"
    return f"cd {shlex.quote(path)}"


def find_processes(days: dict[str, list[dict]], max_len: int = 4) -> list[dict]:
    """Terminal work repeated on ≥ MIN_DAYS days: the same command (or run of 2–4 commands)
    in the same directory. Directories come from replaying each session's `cd`s from ~."""
    seen_on: dict[tuple, set] = defaultdict(set)
    for day, ev in days.items():
        runs, cur, last, cwd = [], [], None, "~"
        for e in (e for e in ev if e["kind"] == "shell"):
            c = _norm_command(e["detail"])
            if last is not None and e["start"] - last > 5 * 60:
                runs.append(cur)
                cur = []
            if last is not None and e["start"] - last > 30 * 60:
                cwd = "~"  # long enough that it's probably a new terminal
            last = e["start"]
            new_dir = _cd(cwd, c)
            if new_dir is not None:
                cwd = new_dir
                continue
            if not c or TRIVIAL_COMMANDS.match(c) or "<redacted>" in c or RISKY_COMMANDS.search(c):
                continue
            step = (cwd, c)
            if not cur or cur[-1] != step:
                cur.append(step)
        if cur:
            runs.append(cur)
        for run in runs:
            for n in range(1, max_len + 1):
                for i in range(len(run) - n + 1):
                    seq = tuple(run[i:i + n])
                    if len({d for d, _ in seq}) == 1:  # one directory per process
                        seen_on[seq].add(day)
    frequent = {seq: d for seq, d in seen_on.items() if len(d) >= MIN_DAYS}
    keep = [(seq, d) for seq, d in frequent.items()
            if not any(len(s) > len(seq) and _contains(s, seq) and len(frequent[s]) >= len(d) - 1 for s in frequent)]
    keep.sort(key=lambda sd: (-len(sd[1]), -len(sd[0])))
    out = []
    for seq, d in keep[:10]:
        cwd = seq[0][0]
        cmds = ([_cd_command(cwd)] if cwd != "~" else []) + [c for _, c in seq]
        out.append({
            "id": _rid("process", cmds),
            "kind": "process",
            "trigger": {},
            "items": [["command", c] for c in cmds],
            "support": len(d),
            "confidence": round(len(d) / max(1, len(days)), 2),
            "summary": " && ".join(cmds),
        })
    return out


def _describe(item) -> str:
    kind, value = item
    if kind == "file":
        return os.path.basename(value)
    if kind == "command":
        return f"`{value}`"
    return value


def steps_for(items: list) -> list[dict]:
    """Tool calls that recreate a routine. Terminal commands go into one terminal, typed in."""
    steps, commands = [], []
    for kind, value in items:
        if kind == "app":
            steps.append({"tool": "open_application", "args": {"app_name": value}})
        elif kind == "site":
            steps.append({"tool": "open_url", "args": {"url": f"https://{value}"}})
        elif kind == "file":
            steps.append({"tool": "open_file", "args": {"file_path": value}})
        elif kind == "command":
            commands.append(value)
    if commands:
        steps.append({"tool": "open_terminal_with", "args": {"command": " && ".join(commands)}})
    # an app already opened by its site's step needn't be opened again
    sites = any(s["tool"] == "open_url" for s in steps)
    return [s for s in steps if not (sites and s["tool"] == "open_application"
                                     and s["args"]["app_name"].lower() in ("brave", "brave browser"))]


def _needed(items: list) -> list:
    """The items a routine actually opens: a site implies its browser (see steps_for)."""
    has_site = any(i[0] == "site" for i in items)
    return [i for i in items if not (has_site and i[0] == "app" and str(i[1]).lower() in ("brave", "brave browser"))]


def heuristic_name(r: dict) -> str:
    if r["kind"] == "habit":
        when = r["trigger"]["days"]
        return f"{when} {_part_of_day(r['trigger']['at'])} setup"
    if r["kind"] == "process":
        cmd = re.sub(r"^sudo\s+", "", r["items"][-1][1])
        prog = os.path.basename(cmd.split()[1] if cmd.split()[0] in ("python", "python3", "bash", "sh") and len(cmd.split()) > 1 else cmd.split()[0])
        place = next((os.path.basename(i[1].split(" ", 1)[1].strip("'")) for i in r["items"] if i[1].startswith("cd ")), "")
        return f"{prog} in {place}" if place else prog
    return f"{_describe(r['items'][0])} workflow"


def mine(events: list[dict], name_with: Callable[[dict], str] | None = None) -> list[dict]:
    """All routines in a list of observer events (oldest first)."""
    from core.observer import iter_days
    days = dict(iter_days(events))
    found = find_habits(days) + find_workflows(days) + find_processes(days)
    for r in found:
        r["steps"] = steps_for(r["items"])
        r["name"] = (name_with(r) if name_with else "") or heuristic_name(r)
    return found


def merge(old: list[dict], new: list[dict]) -> list[dict]:
    """New mining results, keeping what the user said about routines found before
    (approved / muted, yes/no counts) and everything they taught."""
    by_id = {r["id"]: r for r in old}
    out = []
    for r in new:
        prev = by_id.pop(r["id"], None)
        if prev:
            for k in ("status", "yes", "no", "no_streak", "name", "last_suggested", "last_run"):
                if k in prev:
                    r[k] = prev[k]
        r.setdefault("status", "candidate")
        out.append(r)
    # taught and muted routines stay even when the data no longer shows them
    out += [r for r in by_id.values() if r["kind"] == "taught" or r.get("status") == "muted"]
    return out


# ══════════════════════════════════════════════════════════════════════
# Naming (LLM, optional)
# ══════════════════════════════════════════════════════════════════════

def llm_name(r: dict) -> str:
    try:
        from core import llm
        reply = llm.chat(llm.TEXT_MODEL,
                         "You name a user's computer routines. Reply with JSON only: {\"name\": \"…\"} — "
                         "2 to 4 plain words a person would say, like \"morning email check\" or "
                         "\"start the robot sim\". No quotes inside, no emoji.",
                         f"Routine ({r['kind']}): {r['summary']}", max_tokens=30, temperature=0.2, timeout=30)
        name = (llm.json_from(reply) or {}).get("name", "")
        name = re.sub(r"[^\w\s'-]", "", str(name)).strip().lower()
        return name if 0 < len(name.split()) <= 5 else ""
    except Exception:
        return ""


# ══════════════════════════════════════════════════════════════════════
# Tools
# ══════════════════════════════════════════════════════════════════════

def refresh(force: bool = False) -> list[dict]:
    """Re-mine the last MINE_DAYS days (at most twice a day unless forced)."""
    from core.observer import observer
    with _lock:
        data = load()
        if not force and time.time() - data.get("mined_at", 0) < 12 * 3600:
            return data["routines"]
        events = observer().store.events(time.time() - MINE_DAYS * 86400)
        known = {r["id"]: r.get("name") for r in data["routines"]}
        found = mine(events, name_with=lambda r: known.get(r["id"]) or llm_name(r))
        data = {"routines": merge(data["routines"], found), "mined_at": time.time()}
        save(data)
        print(f"[🔁 ROUTINES] {len(found)} found in {len(events)} events")
        return data["routines"]


def _find(name_or_id: str) -> dict | None:
    q = (name_or_id or "").lower().strip()
    rs = [r for r in load()["routines"] if r.get("status") != "muted"]
    for r in rs:
        if q and (q == r["id"] or q == r.get("name", "").lower()):
            return r
    words = set(re.findall(r"\w+", q)) - {"my", "the", "routine", "do", "run", "start", "usual", "a"}
    scored = [(len(words & set(re.findall(r"\w+", (r.get("name", "") + " " + r["summary"]).lower()))), r) for r in rs]
    scored = [s for s in scored if s[0] > 0]
    return max(scored, key=lambda s: s[0])[1] if scored else None


def list_routines() -> dict:
    """What DEMASCAS has learned about how the user works."""
    rs = [r for r in refresh() if r.get("status") != "muted"]
    if not rs:
        from core.observer import observer
        n = len(observer().store.events(time.time() - MINE_DAYS * 86400))
        return {"success": True, "message": (
            "I haven't found any routines yet. " + ("I need a few more days of watching how you work."
                                                    if n else "I haven't recorded any activity yet."))}
    rs.sort(key=lambda r: ({"taught": 0, "habit": 1, "process": 2, "workflow": 3}[r["kind"]], -r["support"]))
    lines = [f"{r['name']}: {r['summary']}" for r in rs[:5]]
    more = f" And {len(rs) - 5} more." if len(rs) > 5 else ""
    return {"success": True, "message": f"I've learned {len(rs)} routine{'s' if len(rs) != 1 else ''}. "
                                        + "; ".join(lines) + "." + more,
            "routines": [{k: r[k] for k in ("id", "name", "kind", "summary")} for r in rs]}


_tools: dict = {}


def use_tools(tool_map: dict) -> None:
    """The tool server hands over its TOOL_MAP, so routine steps call the same functions the LLM does."""
    _tools.update(tool_map)


def _run_step(step: dict) -> str:
    if step["tool"] == "open_terminal_with":
        from actuators.shell import _open_prefilled_terminal
        term = _open_prefilled_terminal(step["args"]["command"])
        return f"Success: typed the commands into {term}" if term else "[-] couldn't open a terminal"
    if step["tool"] not in _tools:
        return f"[-] {step['tool']} isn't available"
    return str(_tools[step["tool"]](**step["args"]))


def _step_label(step: dict) -> str:
    a = step["args"]
    if step["tool"] == "open_url":
        return a["url"].split("//", 1)[-1].rstrip("/")
    if step["tool"] == "open_file":
        return os.path.basename(a["file_path"])
    if step["tool"] == "open_terminal_with":
        return "the terminal"
    return a.get("app_name", step["tool"])


def run_routine(name: str) -> dict:
    """Run a learned routine by name ('do my morning setup')."""
    r = _find(name)
    if not r:
        return {"success": False, "message": f"[-] I don't know a routine called {name}. "
                                             "Say 'what routines have you learned' to hear them."}
    done, failed = [], []
    for step in r["steps"]:
        result = _run_step(step)
        # plain strings fail with "[-] …"; dict results with 'success': False
        failed_step = result.startswith("[-]") or "'success': False" in result
        (failed if failed_step else done).append(_step_label(step))
    _note(r["id"], yes=True, run=True)
    msg = f"Started {r['name']}"
    if r["steps"] and r["steps"][-1]["tool"] == "open_terminal_with":
        msg += " — the commands are typed into a terminal; press Enter to run them"
    if failed:
        msg += f". I couldn't open {', '.join(failed)}"
    return {"success": not failed or bool(done), "message": msg + "."}


def _note(rid: str, yes: bool = False, no: bool = False, run: bool = False, never: bool = False) -> None:
    with _lock:
        data = load()
        for r in data["routines"]:
            if r["id"] != rid:
                continue
            if yes:
                r["yes"] = r.get("yes", 0) + 1
                r["no_streak"] = 0
                if r["yes"] >= 2 and r.get("status") == "candidate":
                    r["status"] = "approved"
            if no:
                r["no"] = r.get("no", 0) + 1
                r["no_streak"] = r.get("no_streak", 0) + 1
                if r["no_streak"] >= 2:
                    r["status"] = "muted"
            if never:
                r["status"] = "muted"
            if run:
                r["last_run"] = time.time()
        save(data)


def routine_feedback(id: str, answer: str = "no") -> dict:
    """The user's answer to a suggestion: 'no' (twice in a row mutes it) or 'never'."""
    never = answer.lower() in ("never", "don't ask again", "stop")
    _note(id, no=not never, never=never)
    return {"success": True, "message": "Okay, I won't suggest that again." if never else "Okay."}


def forget_routine(name: str) -> dict:
    """Stop suggesting a routine and drop it ('forget my evening routine')."""
    r = _find(name)
    if not r:
        return {"success": False, "message": f"[-] I don't know a routine called {name}."}
    _note(r["id"], never=True)
    return {"success": True, "message": f"Okay, I've forgotten {r['name']}."}


def teach_routine(action: str = "start", name: str = "") -> dict:
    """'watch me, this is my study setup' (start) … 'done, save it' (stop):
    whatever the user opens in between becomes a routine."""
    from core.observer import observer
    store = observer().store
    if action.lower().startswith("start"):
        store.put("teach_start", time.time())
        store.put("teach_name", name or "my routine")
        return {"success": True, "message": "Okay, I'm watching. Do it the way you normally would, "
                                            "then tell me when you're done."}
    start = float(store.get("teach_start", "0") or 0)
    if not start:
        return {"success": False, "message": "[-] I wasn't watching — say 'watch me' first."}
    for seg in observer().segmenter.flush():  # include the window still open
        observer()._save_segment(seg)
    name = name or store.get("teach_name", "my routine")
    store.put("teach_start", 0)
    items, seen = [], set()
    for e in store.events(start):
        found = _items(e) + ([("command", _norm_command(e["detail"]))] if e["kind"] == "shell" else [])
        for item in found:
            if item not in seen and item[0] and item[1] and "DEMASCAS" not in str(item[1]):
                seen.add(item)
                items.append(list(item))
    if not items:
        return {"success": False, "message": "[-] I didn't see you open anything, so there's nothing to save."}
    r = {"id": _rid("taught", name), "kind": "taught", "name": name.lower(), "status": "approved",
         "trigger": {}, "items": items, "support": 1, "confidence": 1.0,
         "summary": ", ".join(_describe(i) for i in items)}
    r["steps"] = steps_for(items)
    with _lock:
        data = load()
        data["routines"] = [x for x in data["routines"] if x["id"] != r["id"]] + [r]
        save(data)
    return {"success": True, "message": f"Saved {r['name']}: {r['summary']}. Say 'do {r['name']}' to run it."}


def now_context(now: datetime | None = None) -> str:
    """'[NOW] Usually around this time: …' for the LLM's context."""
    now = now or datetime.now()
    minute = now.hour * 60 + now.minute
    kind = "weekend" if now.weekday() >= 5 else "weekday"
    usual = [r for r in load()["routines"] if r["kind"] == "habit" and r.get("status") != "muted"
             and r["trigger"]["days"] == kind and r["trigger"]["window"][0] - 30 <= minute <= r["trigger"]["window"][1] + 60]
    if not usual:
        return ""
    return "[NOW] Around this time the user usually: " + "; ".join(r["summary"] for r in usual)


# ══════════════════════════════════════════════════════════════════════
# Suggestions — "You usually … around now. Want me to?"
# ══════════════════════════════════════════════════════════════════════

SUGGEST_GAP = 30 * 60  # at most one suggestion per half hour


def due_suggestion(routines: list[dict], now: datetime, idle: float, already_open: set[str],
                   last_any: float) -> dict | None:
    """The habit to suggest right now, if any (pure — tested with a fake clock)."""
    if idle > 120 or now.timestamp() - last_any < SUGGEST_GAP:
        return None
    minute = now.hour * 60 + now.minute
    kind = "weekend" if now.weekday() >= 5 else "weekday"
    today = now.strftime("%Y-%m-%d")
    for r in sorted(routines, key=lambda r: -r.get("confidence", 0)):
        if r["kind"] != "habit" or r.get("status") == "muted" or r["trigger"]["days"] != kind:
            continue
        start = r["trigger"]["window"][0]
        if not start <= minute <= start + 20:
            continue
        if datetime.fromtimestamp(r.get("last_suggested", 0)).strftime("%Y-%m-%d") == today:
            continue
        if datetime.fromtimestamp(r.get("last_run", 0)).strftime("%Y-%m-%d") == today:
            continue
        missing = [i for i in _needed(r["items"]) if str(i[1]).lower() not in already_open]
        if not missing:
            continue  # it's all open already — nothing to offer
        return r
    return None


def _open_now() -> set[str]:
    """Lower-case names of apps with a window and sites with a tab, right now."""
    names: set[str] = set()
    try:
        from actuators.system_control_linux import _running_binaries, _installed_apps
        running = _running_binaries()
        names |= {a["Name"].lower() for a in _installed_apps() if a["_bin"] in running}
        names |= {_label(b).lower() for b in running}
    except Exception:
        pass
    try:
        from actuators.browser_tabs import list_tabs
        from urllib.parse import urlsplit
        for t in list_tabs() or []:
            host = urlsplit(t["url"]).netloc.lower()
            names.add(host[4:] if host.startswith("www.") else host)
    except Exception:
        pass
    return names


def _suggest_loop(stop: threading.Event) -> None:
    from core import announcements
    from core.observer import _idle_seconds
    while not stop.wait(60):
        try:
            routines = refresh()
            data = load()
            r = due_suggestion(routines, datetime.now(), _idle_seconds(), _open_now(),
                               data.get("last_suggestion", 0))
            if not r:
                continue
            with _lock:
                data = load()
                data["last_suggestion"] = time.time()
                for x in data["routines"]:
                    if x["id"] == r["id"]:
                        x["last_suggested"] = time.time()
                save(data)
            what = ", ".join(_describe(i) for i in r["items"][:4])
            announcements.push(f"You usually open {what} around now. Want me to?",
                               pending_tool="run_routine", pending_args={"name": r["id"]},
                               decline_tool="routine_feedback", decline_args={"id": r["id"], "answer": "no"})
        except Exception as e:
            print(f"[🔁 ROUTINES] {type(e).__name__}: {e}")


_stop = threading.Event()


def start_suggestions() -> None:
    """Background thread that offers routines at their usual time (with the observer)."""
    if os.environ.get("DEMASCAS_NO_UI") == "1" or os.environ.get("DEMASCAS_SUGGEST") == "0":
        return
    threading.Thread(target=_suggest_loop, args=(_stop,), name="routines", daemon=True).start()
