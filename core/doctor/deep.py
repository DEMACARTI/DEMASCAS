"""Deeper watch items: drivers built for every kernel, kernel taint, unclean shutdowns, GPU throttling, I/O pressure."""

from __future__ import annotations

import glob
import os
import re

from core.doctor import Skip, check, finding, fix, sh

# taint bits that mean something happened (not the usual 'P' proprietary / 'O' out-of-tree / 'E' unsigned)
TAINT = {4: ("M", "the CPU reported a hardware error (machine check)", "critical"),
         5: ("B", "the kernel found bad memory pages", "critical"),
         7: ("D", "the kernel crashed in part of itself (an oops)", "critical"),
         9: ("W", "the kernel hit a warning (a driver ran into a bug)", "warning"),
         14: ("L", "a soft lockup happened (a CPU got stuck for a while)", "warning")}


def kernels_installed(boot: str = "/boot") -> list[str]:
    return sorted(os.path.basename(p)[len("vmlinuz-"):] for p in glob.glob(f"{boot}/vmlinuz-*")
                  if not p.endswith((".old", ".bak")))


def parse_dkms(text: str) -> dict[str, dict[str, str]]:
    """`dkms status` → {module/version: {kernel: state}}."""
    out: dict[str, dict[str, str]] = {}
    for line in text.splitlines():
        m = re.match(r"([\w.+-]+/[\w.+-]+), ([\w.+-]+), [\w]+: (\w+)", line.strip())
        if m:
            out.setdefault(m.group(1), {})[m.group(2)] = m.group(3)
    return out


def missing_dkms(status: dict, kernels: list[str]) -> list[tuple[str, str]]:
    """(module, kernel) pairs where a DKMS module isn't installed for an installed kernel."""
    return [(mod, k) for mod, per in status.items() for k in kernels if per.get(k) != "installed"]


@check("drivers", cost="watch")
def dkms_for_every_kernel() -> list[dict]:
    """The classic trap: a new kernel arrives, the NVIDIA module didn't build for it, the next reboot has no GPU."""
    code, out = sh(["dkms", "status"], timeout=20)
    if code != 0:
        raise Skip("dkms status failed")
    miss = missing_dkms(parse_dkms(out), kernels_installed())
    found = []
    for mod, k in miss:
        name = mod.split("/")[0]
        # a missing graphics/filesystem module can leave no desktop; any other one just loses its device
        vital = bool(re.match(r"(nvidia|zfs|amdgpu|evdi)", name))
        found.append(finding(f"dkms_missing:{name}:{k}", "drivers", "critical" if vital else "warning",
                             f"The {name} driver isn't built for kernel {k}"
                             + (" — don't reboot into it yet" if vital else ""),
                             "When the laptop next starts with that kernel, the hardware this driver runs "
                             + ("(your graphics card) won't work." if name.startswith("nvidia") else
                                "falls back to the stock driver (for a DEMASCAS driver fix: the problem it fixed "
                                "comes back) until it's built."), evidence=out,
                             fix=fix(f"Build {name} for {k}", f"dkms autoinstall -k {k}", needs_root=True,
                                     risk="moderate", verify="dkms status", done_when=f"{k} shows installed")))
    return found


@check("kernel", cost="watch")
def kernel_taint() -> list[dict]:
    try:
        v = int(open("/proc/sys/kernel/tainted").read().strip() or 0)
    except (OSError, ValueError):
        raise Skip("can't read the kernel taint flags")
    out = []
    for bit, (letter, what, sev) in TAINT.items():
        if v & (1 << bit):
            code, log = sh(["journalctl", "-k", "-b", "-o", "cat", "--no-pager", "-q", "-g",
                            r"WARNING:|BUG:|Oops|mce:|soft lockup|Hardware Error"], timeout=10)
            first = next((l for l in log.splitlines() if l.strip()), "")
            out.append(finding(f"kernel_taint:{letter}", "kernel", sev, f"Since this boot, {what}",
                               "It's recorded by the kernel itself. The first line of it is in the evidence; "
                               "I can investigate which driver it was.", evidence=first or str(v)))
    return out


@check("kernel", cost="watch")
def last_shutdown_unclean() -> list[dict]:
    code, out = sh(["journalctl", "-b", "-1", "-n", "60", "-o", "cat", "--no-pager", "-q"], timeout=10)
    if code != 0 or not out.strip():
        return []   # no previous boot in the journal
    if re.search(r"(Reached target .*(Shutdown|Power-Off|Reboot|System Halt))|systemd-shutdown|"
                 r"(Power key pressed|Shutting down)|reboot: (Power down|Restarting)|PM: suspend entry", out, re.I):
        return []
    return [finding("unclean_shutdown", "kernel", "warning",
                    "Last time, the laptop didn't shut down cleanly (a freeze, crash or power loss)",
                    "If it froze, the end of that session's log usually says why. I can look into it.",
                    evidence="\n".join(out.splitlines()[-8:]))]


@check("hardware", cost="watch")
def gpu_throttling() -> list[dict]:
    code, out = sh(["nvidia-smi", "--query-gpu=temperature.gpu,clocks_throttle_reasons.hw_slowdown,"
                    "clocks_throttle_reasons.hw_thermal_slowdown,clocks_throttle_reasons.sw_thermal_slowdown",
                    "--format=csv,noheader"], timeout=10)
    if code != 0:
        raise Skip("nvidia-smi didn't answer")
    parts = [p.strip() for p in out.strip().split(",")]
    if len(parts) >= 4 and "Active" in parts[1:]:
        return [finding("gpu_throttling", "hardware", "warning", f"The graphics card is slowing itself down "
                        f"(at {parts[0]}°C) to stay cool", "Clean the vents, raise the back of the laptop, or "
                        "use a cooling pad; it protects the GPU but makes things slower.", evidence=out)]
    return []


@check("performance", cost="watch")
def io_pressure() -> list[dict]:
    try:
        text = open("/proc/pressure/io").read()
    except OSError:
        raise Skip("no pressure stall information")
    m = re.search(r"full avg10=([\d.]+) avg60=([\d.]+)", text)
    if m and float(m.group(2)) > 25:
        return [finding("io_pressure", "performance", "warning",
                        f"Programs are waiting on the disk {float(m.group(2)):.0f}% of the time",
                        "Something is reading or writing heavily (an update, indexing, swap). It makes everything "
                        "feel slow; I can find out what.", evidence=text)]
    return []


def parse_power_limits(text: str) -> tuple[float | None, float | None]:
    """`nvidia-smi -q -d POWER` → (current limit W, default limit W) of the first GPU."""
    cur = re.search(r"Current Power Limit\s*:\s*([\d.]+) W", text)
    dflt = re.search(r"Default Power Limit\s*:\s*([\d.]+) W", text)
    return (float(cur.group(1)) if cur else None), (float(dflt.group(1)) if dflt else None)


@check("performance", cost="watch")
def gpu_power_capped() -> list[dict]:
    """The graphics card's power limit can get stuck far below its default after a suspend/resume (seen here:
    25 W of 80 W) — every model on the GPU then runs ~6x slower (the everyday 4B: 12 vs 76 tokens/s). Switching
    the power profile away and back resets it."""
    code, out = sh(["nvidia-smi", "-q", "-d", "POWER"], timeout=10)
    if code != 0:
        raise Skip("nvidia-smi didn't answer")
    cur, dflt = parse_power_limits(out)
    if not cur or not dflt or cur >= 0.5 * dflt:
        return []
    code, prof = sh(["powerprofilesctl", "get"], timeout=5)
    prof = prof.strip() or "?"
    return [finding("gpu_power_capped", "performance", "warning",
                    f"The graphics card is stuck at {cur:.0f} W of its {dflt:.0f} W (power mode: {prof})",
                    "Everything on the GPU — DEMASCAS's voice replies, the bigger models — runs several times slower. "
                    "It usually happens after waking from sleep; switching the power mode away and back resets it.",
                    evidence=out[-600:],
                    fix=fix("Reset the graphics card's power limit", RESET_GPU_CAP,
                            verify="nvidia-smi -q -d POWER", done_when="the current power limit is back at the default"))]


RESET_GPU_CAP = "p=$(powerprofilesctl get); powerprofilesctl set performance; sleep 2; powerprofilesctl set \"$p\""


def reset_gpu_power_cap(sh_fn=None) -> str | None:
    """Self-heal (user-level, reversible — the profile ends where it started). Returns speech, or None."""
    import subprocess
    run = sh_fn or (lambda cmd: subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=30))
    code, before = sh(["nvidia-smi", "-q", "-d", "POWER"], timeout=10)
    cur, dflt = parse_power_limits(before)
    if not cur or not dflt or cur >= 0.5 * dflt:
        return None
    run(RESET_GPU_CAP)
    code, after = sh(["nvidia-smi", "-q", "-d", "POWER"], timeout=10)
    new, _ = parse_power_limits(after)
    if new and new >= 0.9 * dflt:
        return (f"Your graphics card was stuck at {cur:.0f} watts after sleep, which made me about six times slower. "
                f"I reset it to {new:.0f} watts.")
    return None
