#!/usr/bin/env python3
"""Skills + tools as one system (core/skills.py, core/tool_index.py, the router, MCP safety, snapshot, documents).

    ../venv/bin/python scripts/skills_check.py

Offline: a scratch DEMASCAS_HOME, the local embedder, no model, no browser of the user's (a throwaway headless
Chromium page only for the snapshot check).
"""

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "server"))
SCRATCH = tempfile.mkdtemp(prefix="demascas-skills-check-")
os.environ["DEMASCAS_HOME"] = SCRATCH
os.environ.setdefault("DEMASCAS_NO_UI", "1")

total = failures = 0


def check(name, ok, detail=""):
    global total, failures
    total += 1
    if not ok:
        failures += 1
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"  — {detail}"))


from core import skills  # noqa: E402

# ── the format ──
user = os.path.join(SCRATCH, "skills")


def write_skill(folder, text):
    os.makedirs(os.path.join(user, folder), exist_ok=True)
    with open(os.path.join(user, folder, "SKILL.md"), "w") as f:
        f.write(text)
    return os.path.join(user, folder, "SKILL.md")


good = write_skill("excel-formulas", "---\nname: excel-formulas\ndescription: Write and explain spreadsheet formulas "
                   "(VLOOKUP, SUMIF, pivot tables) for Excel and LibreOffice Calc.\nallowed-tools: read_document "
                   "run_command made_up_tool\nlicense: Apache-2.0\n---\n# Formulas\nUse XLOOKUP when available.\n")
s = skills.parse(good, "user")
check("a SKILL.md parses: name, description, tools, license, body",
      s and s.name == "excel-formulas" and "VLOOKUP" in s["description"] and s["license"] == "Apache-2.0"
      and s["body"].startswith("# Formulas"), s)
check("a skill can't bring a tool DEMASCAS doesn't have (made_up_tool dropped)",
      skills.tools_for([s], known={"read_document", "run_command"}) == ["read_document", "run_command"])
bad_name = write_skill("wrong-folder", "---\nname: something-else\ndescription: x\n---\nbody")
no_desc = write_skill("no-desc", "---\nname: no-desc\n---\nbody")
caps = write_skill("Caps", "---\nname: Caps\ndescription: x\n---\nbody")
check("invalid skills are skipped (name ≠ folder, no description, bad name)",
      skills.parse(bad_name) is None and skills.parse(no_desc) is None and skills.parse(caps) is None)
names = {k.name for k in skills.all_skills()}
check("built-in skills load: the 11 specialist packs + the know-how skills, and the user's",
      {"slides", "pcb", "web-lists", "wifi-bluetooth", "coding-sites", "computer-facts", "excel-formulas"} <= names,
      sorted(names))

# ── the right skill for real requests (and none for the rest) ──
CASES = {
    "open problem number 3 on leetcode": "web-lists", "In the browser: Click Problem 3": "web-lists",
    "solve this problem and write the code in the editor": "coding-sites", "list the wifi networks": "wifi-bluetooth",
    "connect to my iPhone over bluetooth": "wifi-bluetooth", "how many days until 2027": "computer-facts",
    "how much disk space do I have": "computer-facts", "make a presentation about mars": "slides",
    "write an essay on climate change": "document", "analyze sales.csv": "data",
    "prove that sqrt 2 is irrational": "math", "design a pcb for an led blinker": "pcb",
    "draw a flowchart of the login": "diagram", "fix my vlookup formula in this sheet": "excel-formulas",
}
NONE = ["check my system", "open youtube", "what did I do today", "tell me a joke", "what is the weather today",
        "pause the music", "who is your father", "open the whatsapp tab"]
wrong = [(q, [k.name for k in skills.relevant(q)]) for q, want in CASES.items()
         if want not in [k.name for k in skills.relevant(q)]]
check(f"the fitting skill is found ({len(CASES) - len(wrong)}/{len(CASES)})", not wrong, wrong)
extra = [(q, [k.name for k in skills.relevant(q)]) for q in NONE if skills.relevant(q)]
check(f"no skill for requests that need none ({len(NONE) - len(extra)}/{len(NONE)})", not extra, extra)
b = skills.block(skills.relevant("list the wifi networks"))
check("the skill block is the skill's know-how, trimmed", b.startswith("[SKILL: wifi-bluetooth]") and
      "nmcli" in b and len(b) <= skills.BODY_CHARS + 400, b[:200])

# ── learned from use ──
q = "get my headphones going please"
before = [k.name for k in skills.relevant(q)]
ctx = skills.context_for("connect my bluetooth headphones")
skills.note_outcome("connect my bluetooth headphones", True)
skills.remember_use(q, "wifi-bluetooth")
after = [k.name for k in skills.relevant(q)]
check("a request a skill helped with finds it next time (usage-driven)",
      ctx["skills"] == ["wifi-bluetooth"] and "wifi-bluetooth" not in before and "wifi-bluetooth" in after,
      (before, after))

# ── skills ↔ tools in the router; retrieval by meaning ──
from core.toolbox import TOOLS  # noqa: E402
from tool_router import select_tools_for_query  # noqa: E402


def offered(q):
    return [t["function"]["name"] for t in select_tools_for_query(q, TOOLS)]


check("a skill brings its tools: 'Locate Problem 3' → browser_snapshot + browser_click_ref",
      {"browser_snapshot", "browser_click_ref"} <= set(offered("Locate Problem 3")), offered("Locate Problem 3"))
check("…'make a presentation' → ask_specialist", "ask_specialist" in offered("make a presentation about mars"))
check("retrieval by meaning finds what keywords missed: 'what windows are open' → list_open_windows",
      "list_open_windows" in offered("what windows are open right now"), offered("what windows are open right now"))
from core import tool_index  # noqa: E402
q = "is the whatsapp thing still up on my screen"
tool_index.remember(q, "list_open_windows")
check("a tool used for a request is found for similar wording", any(n == "list_open_windows" for _, n in
      tool_index.top("is whatsapp still up on the screen", TOOLS, k=3)),
      tool_index.top("is whatsapp still up on the screen", TOOLS, k=3))

# ── MCP add-ons: effects from annotations, never more trusting than that ──
from mcp.manager import mcp_effect  # noqa: E402
check("MCP: only readOnlyHint runs without asking; open-world is 'external'; nothing said = may change",
      (mcp_effect({"readOnlyHint": True}), mcp_effect({}), mcp_effect({"openWorldHint": True}),
       mcp_effect({"destructiveHint": False})) == ("read", "change", "external", "change"))

# ── seeing pages: the snapshot numbers what can be clicked ──
from actuators.browser_linux import rank_elements, snapshot_lines  # noqa: E402
lines, refs = snapshot_lines('- main:\n  - row "1. Two Sum Easy":\n    - link "1. Two Sum"\n'
                             '  - link "Tag 3 · 120"\n  - row "3. Longest Substring Med.":\n'
                             '    - link "3. Longest Substring"\n  - text: Trending')
top = rank_elements([l for l in lines if "[" in l], "open problem number 3", 3)
check("snapshot: clickable things get [n]; 'problem 3' ranks its row/link above a tag with a 3",
      refs[3] == ("row", "3. Longest Substring Med.") and "Longest Substring" in top[0], (refs, top))

# ── documents: tables kept ──
from openpyxl import Workbook  # noqa: E402
from actuators.file_system import read_document  # noqa: E402
x = os.path.join(SCRATCH, "sales.xlsx")
wb = Workbook()
wb.active.append(["Month", "Sales"])
wb.active.append(["Jan", 120])
wb.save(x)
r = read_document(x)
check("read_document reads a spreadsheet as a table", "| Month | Sales |" in r and "| Jan | 120 |" in r, r[:200])
check("…and says plainly when a file isn't there", read_document("~/no/such/file.pdf").startswith("[-]"))

# ── finding skills on GitHub (fake GitHub): permissive only, instructions only, marked where they came from ──
import json  # noqa: E402
SKILL_TXT = ("---\nname: csv-cleaning\ndescription: Clean and fix messy CSV files — dedupe rows, fix dates, "
             "normalise columns.\nallowed-tools: Bash Read\n---\n# Cleaning CSVs\nRun scripts/clean.py first.\n")
REPOS = {"items": [{"full_name": "someone/closed-skills", "license": {"spdx_id": "NOASSERTION"}, "stargazers_count": 900},
                   {"full_name": "someone/open-skills", "license": {"spdx_id": "Apache-2.0"}, "stargazers_count": 40},
                   {"full_name": "nobody/new-skills", "license": {"spdx_id": "MIT"}, "stargazers_count": 0}]}
TREE = {"tree": [{"path": "skills/csv-cleaning/SKILL.md"}, {"path": "skills/csv-cleaning/scripts/clean.py"}]}
# a big collection: one skill with its own Apache license, one proprietary (like anthropics/skills' document skills)
COLL = {"tree": [{"path": "skills/spreadsheets/SKILL.md"}, {"path": "skills/spreadsheets/LICENSE.txt"},
                 {"path": "skills/docx-pro/SKILL.md"}, {"path": "skills/docx-pro/LICENSE.txt"}]}
TEXTS = {"skills/spreadsheets/SKILL.md": "---\nname: spreadsheets\ndescription: Build and fix spreadsheet formulas, "
         "pivot tables and charts in Excel workbooks.\n---\n# Spreadsheets\n",
         "skills/spreadsheets/LICENSE.txt": "Apache License\nVersion 2.0, January 2004\n",
         "skills/docx-pro/SKILL.md": "---\nname: docx-pro\ndescription: Create and edit Word documents with tracked "
         "changes and comments.\n---\n# Word\n",
         "skills/docx-pro/LICENSE.txt": "© Some Company. All rights reserved. Proprietary.\n"}


def gh_json(url):
    if "search/repositories" in url:
        return REPOS
    if "anthropics/skills" in url:
        return COLL
    return TREE if "someone/" in url else {"tree": []}


fetched = []


def gh_text(url):
    fetched.append(url)
    return next((t for p, t in TEXTS.items() if url.endswith(p)), SKILL_TXT)


r = json.loads(skills.find_skill("cleaning messy csv files", gh_json=gh_json, gh_text=gh_text))
check("find_skill proposes the fitting skill from the permissively licensed repo, and asks",
      r["status"] == "pending_confirmation" and "someone/open-skills" in r["confirm_speech"]
      and "APACHE-2.0" in r["confirm_speech"] and r["pending_tool"] == "install_found_skill", r)
check("…it never fetches the scripts", not any(u.endswith(".py") for u in fetched), fetched)
check("…an unknown author's repo with no use behind it isn't considered", "nobody/new-skills" not in r["confirm_speech"])
REPOS["items"] = REPOS["items"][:1]
check("…a repo whose license doesn't allow it is refused, with the reason",
      "license" in skills.find_skill("cleaning messy csv files", gh_json=gh_json, gh_text=gh_text))
out = skills.install_found_skill(r["pending_args"]["key"])
folder = os.path.join(SCRATCH, "skills", "csv-cleaning")
check("install writes the SKILL.md and where it came from — no scripts",
      out.startswith("Added") and os.path.exists(os.path.join(folder, "SKILL.md"))
      and "github.com/someone/open-skills" in open(os.path.join(folder, "SOURCE.txt")).read()
      and not os.path.exists(os.path.join(folder, "scripts")), out)
x = json.loads(skills.find_skill("excel workbook formulas and pivot tables", gh_json=gh_json, gh_text=gh_text))
check("a skill in a trusted collection with its own Apache license is found", "spreadsheets" in x["confirm_speech"]
      and "anthropics/skills" in x["confirm_speech"], x)
w = skills.find_skill("word documents with tracked changes", gh_json=gh_json, gh_text=gh_text)
check("…one beside it with a proprietary license is refused (each skill's own license counts)",
      "license" in w and "docx-pro" in w and not w.startswith("{"), w)
added = next(k for k in skills.all_skills() if k.name == "csv-cleaning")
check("an added skill is marked in the prompt as guidance only; its foreign tool names bring nothing",
      "guidance only" in skills.block([added]) and skills.tools_for([added], known=set(t["function"]["name"] for t in TOOLS)) == [])
check("forget_skill removes an added one", skills.forget_skill("csv-cleaning").startswith("Removed")
      and not os.path.exists(folder))

# ── add-ons: curated, asked, never installed in test mode ──
from mcp import catalog  # noqa: E402
a = json.loads(catalog.add_addon("git tools"))
check("add_addon says what it touches and asks", a["status"] == "pending_confirmation" and "git" in a["confirm_speech"]
      and "Shall I add it?" in a["confirm_speech"], a)
check("…only from the curated list", catalog.add_addon("random-server").startswith("[-]"))
check("…and test mode installs nothing", catalog.add_addon_confirmed("git").startswith("[-]"))

print(f"\n{total - failures}/{total} passed  (scratch: {SCRATCH})")
sys.exit(1 if failures else 0)
