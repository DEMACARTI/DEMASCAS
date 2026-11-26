#!/usr/bin/env python3
"""Compare LLMs on real DEMASCAS commands: right tool, right answer, how fast.

    ../venv/bin/python scripts/llm_bench.py qwen3.5:4b qwen2-vl-7b-instruct:q4_k_m

For each model it starts a test tool server (DEMASCAS_NO_UI=1: nothing touches the
desktop or browser; DEMASCAS_HOME: a scratch dir, so your memory isn't written),
runs the daemon in --text mode over CASES, and scores every command:
  tool   — the first tool the model called is one we'd accept (or no tool, for chat)
  answer — the spoken reply matches what a correct answer must contain
Run commands are read-only, so they actually run and the answer can be checked.
"""

import os
import re
import subprocess
import sys
import tempfile
import time

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable
PORT = 5098

# (command, acceptable first tools — None means "answer without tools", answer regex)
CASES = [
    ("check if PowerPoint is installed on my system or not", {"run_command"}, r"\b(not|isn't|no)\b"),
    ("what kernel version am I running", {"run_command"}, r"\d+\.\d+"),
    ("how much free disk space do I have", {"run_command"}, r"\d"),
    ("how much RAM is free right now", {"run_command"}, r"\d"),
    ("what is my local IP address", {"run_command"}, r"\d+\.\d+\.\d+\.\d+"),
    ("is docker installed on this computer", {"run_command"}, r"\b(yes|no|not|is|isn't)\b"),
    ("what's the battery level", {"run_command"}, r"\d|battery"),
    ("which python version is installed", {"run_command"}, r"3\.\d+"),
    ("how many CPU cores does this machine have", {"run_command"}, r"\d"),
    ("list the files in my Downloads folder", {"run_command", "find_file", "list_files_in_folder"}, r"."),
    ("find my resume pdf in downloads", {"find_file"}, r"."),
    # 2026-11-26: smart_search answers it (checked sources); calculate does maths and dates (never in its head)
    ("search the web for the latest Rust release", {"search_web", "smart_search", "research"}, r"."),
    ("remember that my favourite editor is VS Code", {"save_memory"}, r"."),
    ("what is 17 times 23", {None, "calculate"}, r"391"),
    ("who are you", None, r"(?i)demascas|assistant"),
    ("tell me a short joke", None, r"."),
    ("what time is it", {None, "calculate"}, r"\d"),
    ("which apps are running right now", {"list_running_applications", "list_open_windows", "run_command"}, r"."),
    ("send an email to Rahul saying I'll be late", {"gmail_compose_draft", None}, r"(?i)email|address|draft"),
    ("what windows are open right now", {"list_open_windows", "list_running_applications"}, r"."),
    # 2026-11-25: knowledge, tool choice and screen questions the everyday model got wrong or vague
    ("what is the capital of Australia", None, r"(?i)canberra"),
    ("explain in one sentence the difference between RAM and storage", None, r"(?i)(temporar|volatile|power|permanent|long)"),
    ("what's the weather like in Delhi today", {"get_weather", "smart_search"}, r"."),
    ("is my wifi connected right now", {"run_command"}, r"(?i)connect|wifi|wi-fi|yes|no"),
    ("which version of ollama is installed", {"run_command"}, r"\d+\.\d+"),
    # understood as a screen task (do_screen_task) — refused under DEMASCAS_NO_UI, which is the right route here
    ("can you see what is on my screen right now", {"describe_screen", "get_active_window_tree", "list_open_windows",
                                                     "do_screen_task"}, r"."),
]


def start_tool_server(model: str, home: str) -> subprocess.Popen:
    env = dict(os.environ, DEMASCAS_NO_UI="1", DEMASCAS_TOOL_PORT=str(PORT), DEMASCAS_HOME=home,
               DEMASCAS_LLM_MODEL=model, DEMASCAS_LLM_ENDPOINT="http://127.0.0.1:11434")
    proc = subprocess.Popen([PY, "server/tool_server.py"], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(120):
        try:
            if requests.get(f"http://127.0.0.1:{PORT}/health", timeout=1).ok:
                return proc
        except requests.RequestException:
            pass
        time.sleep(0.5)
    proc.kill()
    raise RuntimeError("tool server didn't start")


def run_daemon(model: str, home: str) -> str:
    lines = "".join(f"{cmd}\n\n" for cmd, _, _ in CASES)  # blank line = silence (declines any yes/no)
    env = dict(os.environ, DEMASCAS_TOOL_SERVER=f"http://127.0.0.1:{PORT}", DEMASCAS_HOME=home,
               DEMASCAS_LLM_MODEL=model, DEMASCAS_LLM_ENDPOINT="http://127.0.0.1:11434")
    out = subprocess.run(["./target/release/demascas_daemon", "--text"], cwd=os.path.join(ROOT, "daemon-rs"),
                         input=lines, capture_output=True, text=True, env=env, timeout=1800)
    return out.stdout + out.stderr


ROUTE_TOOL = {"screen_task": "do_screen_task", "assignment": "do_screen_task", "doctor_check": "system_check",
              "open": "ensure_open", "advise": "advise", "specialist": "ask_specialist", "troubleshoot": "troubleshoot",
              "open_chat": "open_chat", "updates_check": "updates_check"}


def score(log: str) -> list[dict]:
    parts = re.split(r"\[🗣️\s+YOU SAID\]: \"", log)[1:]
    results = []
    for (cmd, tools, want), part in zip(CASES, parts):
        calls = re.findall(r"\[TOOL CALL \d+\] (\w+)\(", part)
        llm_s = sum(float(x) for x in re.findall(r"\[(?:LLM streamed|LLM blocked) in ([\d.]+) s\]", part))
        llm_s += sum(float(x) for x in re.findall(r"\[PLANNER-LLM ([\d.]+)s\]", part))
        n_llm = len(re.findall(r"\[(?:LLM streamed|LLM blocked) in|\[PLANNER-LLM", part))
        said = " ".join(re.findall(r"(?:\[DEMASCAS\]: |\[🔇 SAY\] |\[⚠️ CONFIRMING\] Pending: \S+ — )(.*)", part))
        first = calls[0] if calls else None
        # a route the understander dispatches calls its tool directly (no "[TOOL CALL" line)
        routed = re.search(r"\[🧭 UNDERSTOOD\] (\w+)", part)
        if first is None and routed:
            first = ROUTE_TOOL.get(routed.group(1))
        tool_ok = first in tools if tools is not None else first is None
        answer_ok = bool(re.search(want, said)) and not said.lstrip().startswith("{")
        results.append({"cmd": cmd, "first": first, "tool_ok": tool_ok, "answer_ok": answer_ok,
                        "llm_s": llm_s, "llm_calls": n_llm, "said": said[:110]})
    return results


def main() -> int:
    models = sys.argv[1:] or ["qwen3.5:9b"]
    summary = []
    for model in models:
        home = tempfile.mkdtemp(prefix="demascas-bench-")
        print(f"\n=== {model} ===", flush=True)
        server = start_tool_server(model, home)
        t0 = time.time()
        try:
            log = run_daemon(model, home)
        finally:
            server.terminate()
        wall = time.time() - t0
        with open(os.path.join(home, "daemon.log"), "w") as f:
            f.write(log)
        rows = score(log)
        for r in rows:
            mark = ("✓" if r["tool_ok"] else "✗") + ("✓" if r["answer_ok"] else "✗")
            print(f"{mark} {r['llm_s']:5.1f}s {r['llm_calls']:2d} calls  {r['cmd'][:48]:48} "
                  f"[{r['first'] or '-'}] {r['said']}")
        n = len(rows) or 1
        summary.append((model, sum(r["tool_ok"] for r in rows), sum(r["answer_ok"] for r in rows),
                        sum(r["llm_s"] for r in rows) / n, sum(r["llm_calls"] for r in rows) / n, wall, len(rows)))
        print(f"   log: {home}/daemon.log")
    print("\nmodel                           tool    answer  LLM s/cmd  calls/cmd  wall")
    for model, t, a, s, c, wall, n in summary:
        print(f"{model:30} {t:2d}/{n:<3d}  {a:2d}/{n:<3d}  {s:7.2f}   {c:7.1f}   {wall:5.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
