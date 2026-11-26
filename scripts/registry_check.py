#!/usr/bin/env python3
"""The tool registry stays consistent and safe.

    ../venv/bin/python scripts/registry_check.py

Loads the real tool server module (DEMASCAS_NO_UI=1, scratch home — nothing is clicked or changed) and checks:
no drift between functions, schemas, router categories and aliases; every tool has the right effect; internal
callers can run read tools but never a tool that changes things.
"""

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DEMASCAS_HOME"] = tempfile.mkdtemp(prefix="demascas-registry-check-", dir=os.environ.get("TMPDIR"))
os.environ["DEMASCAS_NO_UI"] = "1"

results = []


def ok(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {str(detail)[:400]}" if detail and not cond else ""))


def main():
    from core import registry as R
    reg = R.ensure()
    probs = reg.check()
    ok(f"no drift across {len(reg.tools)} tools (functions ↔ schemas ↔ router ↔ aliases)", not probs, probs)

    must = {"read": ["smart_search", "research", "search_web", "read_webpage", "whats_connected", "device_status",
                     "list_changes", "troubleshoot_status", "doctor_fix", "run_command", "browser_get_url", "find_file"],
            "change": ["click_ui_element", "type_text", "open_application", "delete_file", "browser_click",
                       "find_and_click", "browser_check_checkbox", "troubleshoot", "phone_import_photos"],
            "root": ["run_command_confirmed", "install_skill", "remove_skill"],
            "external": ["compose_email", "send_to_device", "assignment_submit"]}
    wrong = [(n, reg.effect(n), want) for want, names in must.items() for n in names
             if n in reg.tools and reg.effect(n) != want]
    ok("effects: reading tools read; clicking/typing/deleting change; commands are root; email/sharing external",
       not wrong, wrong)
    missing = [n for names in must.values() for n in names if n not in reg.tools]
    ok("every tool named above exists", not missing, missing)

    r = reg.invoke("classify_command", {"command": "uname -r"})
    ok("internal call: a read tool runs", r.ok and r.effect == "read" and "read_only" in r.text, r)
    r = reg.invoke("delete_file", {"path": "/tmp/x"})
    ok("internal call: a changing tool is refused (needs the user's approval)", r.refused and not r.ok, r)
    r = reg.invoke("run_command_confirmed", {"command": "touch /tmp/demascas-registry-x"})
    ok("internal call: a root-capable tool is refused", r.refused and not os.path.exists("/tmp/demascas-registry-x"), r)
    r = reg.invoke("google", {"query": "x"})
    ok("aliases resolve (google → search_web)", reg.resolve("google", {})[0] == "search_web")
    ok("tool_effect answers for the planner", R.tool_effect("device_status") == "read"
       and R.tool_effect("delete_file") == "change" and R.tool_effect("nope") == "unknown")
    pal = {s["function"]["name"] for s in reg.palette()}
    ok("the default agent palette is read-only", pal and not (pal & {"delete_file", "click_ui_element", "run_command_confirmed"})
       and {"device_status", "smart_search"} <= pal, sorted(pal)[:10])

    n = sum(1 for _, c in results if c)
    print(f"\n{n}/{len(results)} passed")
    sys.exit(0 if n == len(results) else 1)


if __name__ == "__main__":
    main()
