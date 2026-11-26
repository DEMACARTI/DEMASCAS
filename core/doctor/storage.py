"""Space and speed: full disks, caches and logs that can go, old snaps and models, slow boot, RAM pressure."""

from __future__ import annotations

import os
import re
import shlex

from core.doctor import Skip, check, finding, fix, human, sh

# Caches that only hold downloads/derived data and refill themselves when needed.
# Never: ms-playwright (DEMASCAS's test browser), chroma (embedding model), huggingface (models).
SAFE_CACHES = {
    "pip": "Python package downloads",
    "uv": "Python package downloads (uv)",
    "thumbnails": "picture thumbnails",
    "go-build": "Go build cache",
    "yarn": "JavaScript package downloads",
    "electron": "Electron downloads",
    "mesa_shader_cache": "graphics shader cache",
    "vscode-cpptools": "VS Code C++ IntelliSense cache",
}
REVIEW_CACHES = {
    "BraveSoftware": "Brave's web cache (close Brave first)",
    "tracker3": "the desktop search index (it rebuilds itself)",
}


def du_bytes(path: str, timeout: float = 20) -> int:
    try:
        _, out = sh(["du", "-sb", path], timeout=timeout)
    except Skip:
        return 0
    m = re.match(r"(\d+)", out.strip())
    return int(m.group(1)) if m else 0


def parse_df(text: str) -> list[tuple[str, int, int]]:
    """`df -B1 --output=target,size,used` → [(mount, size, used)]"""
    rows = []
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 3 and parts[1].isdigit():
            rows.append((parts[0], int(parts[1]), int(parts[2])))
    return rows


@check("storage", cost="watch")
def disk_space() -> list[dict]:
    _, out = sh(["df", "-B1", "--output=target,size,used", "-x", "tmpfs", "-x", "devtmpfs",
                 "-x", "squashfs", "-x", "overlay", "-x", "efivarfs"])
    found = []
    for mount, size, used in parse_df(out):
        if size < 1 << 30:
            continue  # /boot/efi and other small partitions
        pct = 100 * used / size
        if pct >= 90:
            found.append(finding(f"disk_full:{mount}", "storage", "critical" if pct >= 95 else "warning",
                                 f"{mount} is {pct:.0f}% full ({human(size - used)} left)",
                                 "Programs start failing when a disk fills up. See below for what can be cleared."))
    return found


@check("storage")
def reclaimable_caches() -> list[dict]:
    cache = os.path.expanduser("~/.cache")
    out = []
    safe = [(name, du_bytes(os.path.join(cache, name))) for name in SAFE_CACHES if os.path.isdir(os.path.join(cache, name))]
    safe = [(n, b) for n, b in safe if b > 100 << 20]
    if safe:
        total = sum(b for _, b in safe)
        what = ", ".join(f"{SAFE_CACHES[n]} ({human(b)})" for n, b in sorted(safe, key=lambda x: -x[1]))
        f = finding("caches", "storage", "warning" if total > 5 << 30 else "info",
                    f"{human(total)} of caches can be cleared", what + ". They refill only if needed.",
                    fix=fix(f"Clear {human(total)} of caches",
                            "rm -rf " + " ".join(shlex.quote(f"{cache}/{n}") for n, _ in safe), risk="safe",
                            verify="du -sh ~/.cache", done_when=f"it is about {human(total)} smaller"))
        f["bytes"] = total
        out.append(f)
    for name, why in REVIEW_CACHES.items():
        b = du_bytes(os.path.join(cache, name))
        if b > 1 << 30:
            f = finding(f"cache:{name}", "storage", "info", f"{human(b)} in {why}",
                        fix=fix(f"Clear {why}", f"rm -rf {shlex.quote(f'{cache}/{name}')}", risk="moderate"))
            f["bytes"] = b
            out.append(f)
    return out


@check("storage")
def trash_and_logs() -> list[dict]:
    out = []
    trash = du_bytes(os.path.expanduser("~/.local/share/Trash"))
    if trash > 1 << 30:
        f = finding("trash", "storage", "info", f"The Trash holds {human(trash)}",
                    fix=fix("Empty the Trash", "gio trash --empty", risk="moderate",
                            verify="du -sh ~/.local/share/Trash", done_when="it's nearly empty"))
        f["bytes"] = trash
        out.append(f)
    _, text = sh(["journalctl", "--disk-usage"])
    m = re.search(r"take up ([\d.]+)([KMGT])", text)
    if m:
        size = float(m.group(1)) * {"K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}[m.group(2)]
        if size > 1 << 30:
            f = finding("journal_size", "storage", "info", f"System logs use {human(size)}",
                        "Old log entries nobody reads. Keeping the last 500 MB is plenty.",
                        fix=fix("Trim system logs to 500 MB", "journalctl --vacuum-size=500M", needs_root=True,
                                verify="journalctl --disk-usage", done_when="it's about 500M"))
            f["bytes"] = size - (500 << 20)
            out.append(f)
    return out


def parse_disabled_snaps(text: str) -> list[tuple[str, str]]:
    out = []
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 3 and "disabled" in line:
            out.append((parts[0], parts[2]))
    return out


@check("storage")
def old_snaps() -> list[dict]:
    _, text = sh(["snap", "list", "--all"])
    old = parse_disabled_snaps(text)
    if not old:
        return []
    size = sum(os.path.getsize(p) for name, rev in old
               for p in [f"/var/lib/snapd/snaps/{name}_{rev}.snap"] if os.path.exists(p))
    cmd = " && ".join(f"snap remove {shlex.quote(n)} --revision={shlex.quote(r)}" for n, r in old)
    f = finding("old_snaps", "storage", "info", f"{len(old)} old snap versions are kept around ({human(size)})",
                "Snap keeps the previous version of each app; they're safe to remove.",
                fix=fix("Remove old snap versions", cmd, needs_root=True,
                        verify="snap list --all", done_when="no line says 'disabled'"))
    f["bytes"] = size
    return [f]


def models_in_use() -> set[str]:
    """Every model DEMASCAS may load: the everyday one, the coder, the troubleshooter, the big slot's tiers and roles.
    (Only checking the everyday + coder names once offered to delete the troubleshooter and the 35B.)"""
    from core import llm
    keep = {llm.TEXT_MODEL, llm.CODE_MODEL, llm.TROUBLE_MODEL, os.environ.get("DEMASCAS_VLM_MODEL", "")}
    try:
        from core.specialists import slot
        for models in slot.tiers().values():
            keep.update(models)
        keep.update(m for r in slot.DEFAULT_ROLES for m in [slot.role_model(r)] if m)
    except Exception:
        pass
    return {m for m in keep if m} | {m.split(":")[0] + ":latest" for m in keep if m and ":" not in m}


@check("storage")
def unused_models() -> list[dict]:
    _, text = sh(["ollama", "list"])
    keep = models_in_use()
    unused, size = [], 0.0
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 4 and parts[0] not in keep:
            m = re.match(r"([\d.]+)", parts[2])
            gb = float(m.group(1)) * (1 if parts[3].upper().startswith("G") else 1 / 1024) if m else 0
            unused.append(parts[0])
            size += gb * (1 << 30)
    if not unused or size < 1 << 30:
        return []
    f = finding("unused_models", "storage", "info", f"{len(unused)} AI models DEMASCAS doesn't use take {human(size)}",
                ", ".join(unused) + ". Remove them if you don't use them elsewhere.",
                fix=fix("Remove the unused models", " && ".join(f"ollama rm {shlex.quote(m)}" for m in unused),
                        risk="moderate", verify="ollama list", done_when="only the models in use are listed"))
    f["bytes"] = size
    return [f]


# Units that commonly slow boot and are safe to turn off on a desktop
_SLOW_UNIT_FIXES = {
    "NetworkManager-wait-online.service": "systemctl disable NetworkManager-wait-online.service",
    "systemd-networkd-wait-online.service": "systemctl disable systemd-networkd-wait-online.service",
    "plymouth-quit-wait.service": None,
}


def parse_blame(text: str) -> list[tuple[float, str]]:
    out = []
    for line in text.splitlines():
        m = re.match(r"\s*(?:(\d+)min )?([\d.]+)(ms|s) (\S+)", line)
        if m:
            secs = float(m.group(2)) / (1000 if m.group(3) == "ms" else 1) + 60 * int(m.group(1) or 0)
            out.append((secs, m.group(4)))
    return out


@check("storage")
def slow_boot() -> list[dict]:
    _, total = sh(["systemd-analyze"])
    m = re.search(r"\+ (?:(\d+)min )?([\d.]+)s \(userspace\)", total)
    if not m:
        return []
    userspace = float(m.group(2)) + 60 * int(m.group(1) or 0)
    if userspace < 20:
        return []
    _, blame = sh(["systemd-analyze", "blame", "--no-pager"])
    slow = parse_blame(blame)[:5]
    fixable = [(s, u) for s, u in slow if _SLOW_UNIT_FIXES.get(u)]
    detail = "Slowest: " + ", ".join(f"{u} ({s:.0f} s)" for s, u in slow[:3]) + "."
    fx = None
    if fixable:
        s, u = fixable[0]
        fx = fix(f"Stop {u} delaying startup (saves ~{s:.0f} s)", _SLOW_UNIT_FIXES[u], needs_root=True,
                 risk="moderate", verify=f"systemctl is-enabled {u}", done_when="it prints 'disabled'")
    return [finding("slow_boot", "performance", "info", f"Startup takes {userspace:.0f} s after login screen services start",
                    detail, evidence=blame[:800], fix=fx)]


@check("storage", cost="watch")
def memory_pressure() -> list[dict]:
    meminfo = {}
    with open("/proc/meminfo") as fh:
        for line in fh:
            k, v = line.split(":", 1)
            meminfo[k] = int(v.split()[0]) * 1024
    avail = meminfo.get("MemAvailable", 0) / max(1, meminfo.get("MemTotal", 1))
    if avail > 0.12:
        return []  # swap holding old pages while RAM is free is normal
    _, ps = sh(["ps", "-eo", "rss,comm", "--sort=-rss", "--no-headers"])
    top = [f"{l.split(None, 1)[1]} ({human(int(l.split()[0]) * 1024)})" for l in ps.splitlines()[:4] if len(l.split()) > 1]
    return [finding("memory_pressure", "performance", "warning", f"Memory is nearly full ({avail:.0%} free)",
                    "Biggest users: " + ", ".join(top) + ". Closing one of them will speed things up.")]
