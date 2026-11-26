"""
DEMASCAS — core/registry.py
Every tool in one place: its function, its schema (core/toolbox.py), its router category, and what calling it
does to the world — so any part of DEMASCAS can use any tool, safely.

  effect   read      only looks (search, status, device health, reading files/pages)
           change    changes something on this computer (UI actions, files, settings, apps)
           root      can change the system as root (always through the failsafe's own approval)
           external  reaches people or the outside (email, submitting forms, sharing a file)

  call(name, **args)      for internal callers (the troubleshooter's tests, specialists, the planner's tool steps):
                          read tools run; anything else is refused unless the caller passes allow_change=True —
                          which only the tool server does, for actions the user/daemon already approved
  palette(effects)        the schemas an agent may use (read-only by default)
  check()                 drift: a schema without a function, a function without a schema (unless internal),
                          a router category or alias naming a tool that doesn't exist — tested in registry_check.py

The tool server installs it at import (server/tool_server.py → install()). Outside the server, `ensure()`
imports the server module to build it.
"""

from __future__ import annotations

import inspect
import re
import time
from dataclasses import dataclass, field

# Called by the daemon / announcements only (yes/no answers, plan bookkeeping) — no schema for the model.
INTERNAL = {"device_said_no", "doctor_case_result", "doctor_snooze", "keep_change", "plan_changes",
            "remove_big_model", "routine_feedback", "specialist_next_steps", "tool_effect", "screen_task_steps",
            "save_strategy", "strategy_result", "plan_risks", "understand", "routing_feedback",
            "mcp_call_confirmed", "install_found_skill", "add_addon_confirmed"}

# Have a schema but are deliberately never offered by the router: run only after an approval, or internal helpers
UNROUTED = {"run_command_confirmed", "classify_command", "save_learned_howto", "confirm_and_execute",
            "browser_execute_js"}

ROOT = {"run_command_confirmed", "install_skill", "remove_skill", "remove_big_model"}
EXTERNAL = {"compose_email", "smart_reply", "confirm_and_execute", "assignment_submit", "send_to_device",
            "gmail_compose_draft", "gmail_send", "browser_submit_form"}
READ_EXACT = {"run_command", "classify_command", "smart_search", "research", "search_web", "read_webpage", "get_weather",
              "get_news", "whats_connected", "device_status", "watch_report", "readiness_report", "nearby_computers",
              "troubleshoot_status", "doctor_status", "doctor_report", "doctor_fix", "specialist_status",
              "specialist_result", "list_skills", "skills_disk_usage", "activity_summary", "list_routines",
              "list_changes", "plan_changes", "retrieve_memories", "summarize_latest_pdf", "find_file",
              "list_files_in_folder", "web_analyze_page", "web_scan_for_obstacles", "get_active_window_tree",
              "assignment_status", "browser_tab_summary", "browser_element_exists", "tool_effect",
              "browser_list_tabs", "gmail_read_email", "extract_contact", "wait_for_app_ready", "wait_for_element",
              "browser_wait_for_element", "browser_wait_for_page_load", "scan_usb_drive",
              # bringing a tab to the front changes nothing (asking "Shall I switch to the WhatsApp tab?" twice did)
              "browser_switch_to_tab", "browser_focus_active_tab", "screen_task_status",
              # finding / opening / reading something changes no data (it only brings it up)
              "ensure_open", "locate", "answer_from_screen", "list_strategies", "plan_risks", "updates_check",
              "last_understanding", "understand", "calculate", "read_document", "browser_snapshot",
              # finding a skill or describing an add-on only reads and asks (installing happens after the yes)
              "find_skill", "add_addon"}
READ_PATTERN = re.compile(r"^(get_|read_|list_|browser_get_|describe_|vision_describe|screen_|what)")


@dataclass
class Tool:
    name: str
    fn: object
    schema: dict | None
    categories: list = field(default_factory=list)
    effect: str = "change"


@dataclass
class Result:
    ok: bool
    text: str
    effect: str = "read"
    ms: int = 0
    refused: bool = False


class Registry:
    def __init__(self, tool_map: dict, schemas: list, categories: dict, aliases: dict | None = None,
                 normalize=None, mutating: set | frozenset = frozenset(), internal: set = INTERNAL):
        self.aliases = dict(aliases or {})
        self.normalize = normalize
        self.internal = set(internal)
        by_schema = {s["function"]["name"]: s for s in schemas}
        cats: dict[str, list] = {}
        for c, names in categories.items():
            for n in names:
                cats.setdefault(n, []).append(c)
        self.schemas = by_schema
        self.category_names = {n for names in categories.values() for n in names}
        self.tools = {name: Tool(name, fn, by_schema.get(name), cats.get(name, []),
                                 effect_of(name, mutating)) for name, fn in tool_map.items()}

    # ── lookup ──
    def resolve(self, name: str, args: dict) -> tuple[str, dict]:
        if self.normalize:
            return self.normalize(name, dict(args or {}))
        return self.aliases.get(name, name), dict(args or {})

    def effect(self, name: str) -> str:
        name, _ = self.resolve(name, {})
        t = self.tools.get(name)
        return t.effect if t else "unknown"

    def palette(self, effects=("read",), names: list | None = None) -> list[dict]:
        out = []
        for t in self.tools.values():
            if t.schema and t.effect in effects and (names is None or t.name in names):
                out.append(t.schema)
        return out

    # ── calling ──
    def invoke(self, name: str, args: dict | None = None, *, allow_change: bool = False) -> Result:
        t0 = time.time()
        name, args = self.resolve(name, args or {})
        t = self.tools.get(name)
        if not t:
            return Result(False, f"[-] Unknown tool: {name}", "unknown", refused=True)
        if t.effect != "read" and not allow_change:
            return Result(False, f"[-] {name} changes things ({t.effect}); it needs the user's approval, not an "
                                 f"internal call.", t.effect, refused=True)
        try:
            text = str(t.fn(**coerce_args(t.fn, args)))
        except TypeError as e:
            return Result(False, f"[-] Bad arguments for {name}: {e}", t.effect, int((time.time() - t0) * 1000))
        except Exception as e:
            return Result(False, f"[-] Tool error ({name}): {e}", t.effect, int((time.time() - t0) * 1000))
        return Result(not text.lstrip().startswith("[-]"), text, t.effect, int((time.time() - t0) * 1000))

    # ── consistency ──
    def check(self) -> list[str]:
        probs = []
        for n in self.schemas:
            if n not in self.tools:
                probs.append(f"schema without a function: {n}")
        for n, t in self.tools.items():
            if not t.schema and n not in self.internal:
                probs.append(f"function without a schema (add one, or mark it internal): {n}")
        for n in self.category_names:
            if n not in self.tools:
                probs.append(f"router category names an unknown tool: {n}")
        for n, t in self.tools.items():
            if t.schema and n not in self.category_names and n not in UNROUTED:
                probs.append(f"unreachable: {n} has a schema but no router category offers it")
        for a, target in self.aliases.items():
            if target not in self.tools:
                probs.append(f"alias {a} → unknown tool {target}")
        return probs


def effect_of(name: str, mutating=frozenset()) -> str:
    if name in mutating:
        return "change"
    if name in ROOT:
        return "root"
    if name in EXTERNAL or name.startswith("gmail_send"):
        return "external"
    if name in READ_EXACT or READ_PATTERN.match(name):
        return "read"
    return "change"


def coerce_args(fn, raw: dict) -> dict:
    """The function's own parameters from the call's arguments ("true"/"false" strings → bool for bool params)."""
    sig = inspect.signature(fn)
    out = {}
    for pname, p in sig.parameters.items():
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            continue
        if pname in raw:
            v = raw[pname]
            if (p.annotation is bool or (p.default is not p.empty and isinstance(p.default, bool))) and isinstance(v, str):
                v = v.lower() in ("true", "1", "yes")
            out[pname] = v
        elif p.default is p.empty:
            out[pname] = raw.get(pname)
    return out


REGISTRY: Registry | None = None


def install(reg: Registry) -> Registry:
    global REGISTRY
    REGISTRY = reg
    return reg


def ensure() -> Registry:
    if REGISTRY is None:
        import server.tool_server  # noqa: F401  (builds and installs the registry)
    return REGISTRY


def call(name: str, **args) -> Result:
    """Internal callers: read tools only (see the module doc)."""
    return ensure().invoke(name, args)


def tool_effect(name: str = "") -> str:
    """For the daemon's planner: read | change | root | external | unknown."""
    return ensure().effect(name)
