"""
DEMASCAS — core/specialists/budget.py
Specialists must leave room for the user's own projects.

config.json → "specialists": {"disk_budget_gb": 30, "keep_free_gb": 50}
  - everything the specialists use (the big model, the packs' tools, job folders, delivered files)
    stays under the budget, and
  - nothing is installed if it would leave less than `keep_free_gb` free on /.
A pack's tools install on first use, only after a yes; apt installs go through the failsafe root
wrapper (journaled, undoable), pip installs into DEMASCAS's venv through guard.apply.
"""

import json
import os
import shutil
import subprocess

from core.specialists import packs as packs_mod
from core.specialists import sandbox, slot, verify

GB = 1 << 30
MB = 1 << 20


def settings() -> dict:
    s = {"disk_budget_gb": 45, "keep_free_gb": 50}   # 45: qwen3.6 (22.6 GB) + qwen3-coder (18.6 GB) + tools
    try:
        from core.utils import data_dir
        s.update(json.load(open(os.path.join(data_dir(), "config.json"))).get("specialists", {}))
    except Exception:
        pass
    return s


def _du(path: str) -> int:
    total = 0
    for root, _, files in os.walk(os.path.expanduser(path)):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def _apt_size(pkg: str) -> int:
    r = subprocess.run(["dpkg-query", "-W", "-f", "${Status} ${Installed-Size}", pkg], capture_output=True, text=True)
    parts = r.stdout.split()
    return int(parts[-1]) * 1024 if r.returncode == 0 and "installed" in r.stdout and parts[-1].isdigit() else 0


def _apt_installed(pkg: str) -> bool:
    r = subprocess.run(["dpkg-query", "-W", "-f", "${Status}", pkg], capture_output=True, text=True)
    return r.returncode == 0 and "install ok installed" in r.stdout


def _pip_size(dist: str) -> int:
    try:
        from importlib import metadata
        d = metadata.distribution(dist)
        return sum(os.path.getsize(d.locate_file(f)) for f in (d.files or []) if os.path.exists(d.locate_file(f)))
    except Exception:
        return 0


def out_root() -> str:
    return os.path.expanduser(os.environ.get("DEMASCAS_SPECIALIST_OUT", "~/Documents/DEMASCAS"))


def usage(all_packs: dict | None = None, installed=None) -> dict:
    """Bytes the specialists use, by part."""
    from core.utils import data_dir
    all_packs = all_packs if all_packs is not None else packs_mod.load_all()
    installed = installed if installed is not None else slot._installed()
    wanted = slot.configured_big() + [p["model"] for p in all_packs.values() if p.get("model")]
    big = {m: installed[m] for m in dict.fromkeys(wanted) if m in installed}
    tools, seen = {}, set()
    for p in all_packs.values():   # a library several skills share (pymupdf) is counted once
        req = p["requires"]
        size = sum(_apt_size(a) for a in req.get("apt", []) if ("apt", a) not in seen) + \
            sum(_pip_size(d) for d in req.get("pip", []) if ("pip", d) not in seen)
        seen.update(("apt", a) for a in req.get("apt", []))
        seen.update(("pip", d) for d in req.get("pip", []))
        if size:
            tools[p.name] = size
    jobs = _du(os.path.join(data_dir(), "specialists"))
    out = _du(out_root())
    total = sum(big.values()) + sum(tools.values()) + jobs + out
    return {"models": big, "tools": tools, "jobs": jobs, "outputs": out, "total": total}


def can_add(nbytes: int, used: int | None = None, free: int | None = None) -> tuple[bool, str]:
    s = settings()
    used = usage()["total"] if used is None else used
    free = shutil.disk_usage("/").free if free is None else free
    budget, keep = s["disk_budget_gb"] * GB, s["keep_free_gb"] * GB
    if free - nbytes < keep:
        return False, (f"that would leave {max(0, free - nbytes) / GB:.0f} GB free, and I keep at least "
                       f"{s['keep_free_gb']} GB free for your projects")
    if used + nbytes > budget:
        return False, (f"my skills already use {used / GB:.1f} GB of their {s['disk_budget_gb']} GB budget "
                       f"and this needs {nbytes / GB:.1f} GB more")
    return True, ""


def missing(p) -> dict:
    """What a pack still needs: {"apt": [...], "pip": [...], "bin": [...]} (empty lists = ready)."""
    req = p["requires"]
    apt = [a for a in req.get("apt", []) if not _apt_installed(a)]
    pip = [d for d, mod in zip(req.get("pip", []), req.get("py", req.get("pip", [])))
           if not verify.module_present(mod.replace("-", "_"))]
    bins = [b for b in req.get("bin", []) if not shutil.which(b)]
    if not sandbox.available():
        apt.append("bubblewrap")
    return {"apt": list(dict.fromkeys(apt)), "pip": pip, "bin": bins}


def ready(p) -> bool:
    m = missing(p)
    return not (m["apt"] or m["pip"] or m["bin"])


def pip_exe() -> str:
    return os.path.join(os.path.dirname(sandbox.python_exe()), "pip")


def describe_missing(p, m: dict) -> str:
    parts = m["apt"] + m["pip"] + ([] if m["apt"] else m["bin"])
    return ", ".join(parts)
