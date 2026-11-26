"""
DEMASCAS — mcp/catalog.py
Add-on tools (MCP servers) DEMASCAS may add — only from this curated list of maintained, permissively licensed
servers that run on Python (Node servers are blocked by the manager), and only after the user's yes.

  list_addons()            what can be added, what's on
  add_addon(name)          reads out what it does and what it can touch → "Shall I add it?"
  add_addon_confirmed(name)  pip-installs it into DEMASCAS's venv through the failsafe (journaled, "undo that"
                           uninstalls it) and enables it in mcp_servers.json (≤ 3 add-ons on at once)
  remove_addon(name)       turns it off

Once on, its tools are offered like DEMASCAS's own (retrieval by meaning, core/tool_index.py) and anything its server
doesn't mark read-only asks first (server/tool_server.py, mcp/manager.py::mcp_effect).
"""

from __future__ import annotations

import json
import os
import sys

CATALOG = {
    "git": {"package": "mcp-server-git", "module": "mcp_server_git", "args": ["--repository", "~"],
            "license": "MIT", "source": "github.com/modelcontextprotocol/servers",
            "what": "reads and works with git repositories: status, diffs, logs, commits, branches",
            "touches": "the git repositories in your home folder (commits and branch changes ask you first)"},
    "fetch": {"package": "mcp-server-fetch", "module": "mcp_server_fetch", "args": [],
              "license": "MIT", "source": "github.com/modelcontextprotocol/servers",
              "what": "fetches a web page as Markdown (DEMASCAS's own research already reads the web; this is a "
                      "second, simpler reader)",
              "touches": "the internet (it only reads)"},
    "time": {"package": "mcp-server-time", "module": "mcp_server_time", "args": [],
             "license": "MIT", "source": "github.com/modelcontextprotocol/servers",
             "what": "time zones and conversions ('what time is it in Tokyo', 'convert 3 pm IST to PST')",
             "touches": "nothing — it only calculates"},
    "sqlite": {"package": "mcp-server-sqlite", "module": "mcp_server_sqlite", "args": ["--db-path", "~/Documents/data.db"],
               "license": "MIT", "source": "github.com/modelcontextprotocol/servers (archived reference server)",
               "what": "query and change a SQLite database",
               "touches": "~/Documents/data.db (changes ask you first)"},
}


def _configs() -> list[dict]:
    from mcp.config import _CONFIG_FILE
    try:
        data = json.load(open(_CONFIG_FILE))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _write(configs: list[dict]) -> None:
    from mcp.config import _CONFIG_DIR, _CONFIG_FILE
    os.makedirs(_CONFIG_DIR, exist_ok=True)
    tmp = _CONFIG_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(configs, f, indent=2)
    os.replace(tmp, _CONFIG_FILE)


def _on() -> list[str]:
    return [c.get("name") for c in _configs() if c.get("enabled", True)]


def list_addons() -> str:
    on = _on()
    lines = [f"- {n}{' (on)' if n in on else ''}: {a['what']}" for n, a in CATALOG.items()]
    return "Add-on tools I can add (each needs your yes):\n" + "\n".join(lines)


def add_addon(name: str) -> str:
    """Describe the add-on and ask (the daemon speaks it; yes → add_addon_confirmed)."""
    key = (name or "").strip().lower().replace(" tools", "").replace(" tool", "")
    a = CATALOG.get(key)
    if not a:
        return f"[-] I can only add these: {', '.join(CATALOG)}."
    if key in _on():
        return f"The {key} add-on is already on."
    if len(_on()) >= 3:
        return f"[-] Three add-ons are on already ({', '.join(_on())}) — turn one off first."
    return json.dumps({
        "status": "pending_confirmation",
        "confirm_speech": f"The {key} add-on {a['what']}. It can touch {a['touches']}. It's {a['license']} licensed, "
                          f"from {a['source']}, and installs into my own Python. Shall I add it?",
        "pending_tool": "add_addon_confirmed", "pending_args": {"name": key}})


def add_addon_confirmed(name: str) -> str:
    a = CATALOG.get(name)
    if not a:
        return f"[-] There's no add-on called {name}."
    if os.environ.get("DEMASCAS_NO_UI") == "1":
        return "[-] Not installing anything in test mode."
    from core.safety import guard
    pip = os.path.join(os.path.dirname(sys.executable), "pip")
    r = guard.apply(f"{pip} install {a['package']}", origin="voice", why=f"add the {name} add-on")
    if not r.get("ok"):
        return f"[-] Installing {a['package']} failed: {r.get('text', '')[-300:]}"
    configs = [c for c in _configs() if c.get("name") != name]
    configs.append({"name": name, "command": sys.executable, "args": ["-m", a["module"]] +
                    [os.path.expanduser(x) if x.startswith("~") else x for x in a["args"]],
                    "env": {}, "enabled": True, "max_rss_mb": 120, "timeout": 20,
                    "description": a["what"], "license": a["license"], "source": a["source"]})
    _write(configs)
    return f"Added the {name} add-on. Restart me (or the tool server) and its tools are ready."


def remove_addon(name: str) -> str:
    configs = _configs()
    hit = [c for c in configs if c.get("name") == (name or "").strip().lower()]
    if not hit:
        return f"[-] No add-on called {name} is set up."
    for c in hit:
        c["enabled"] = False
    _write(configs)
    return f"Turned the {name} add-on off. It stops after a restart; 'undo' the install to remove it completely."
