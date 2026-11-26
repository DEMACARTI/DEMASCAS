"""
DEMASCAS — core/doctor/prepare.py
Ready for the rare bad day: no internet, a GPU driver broken by an update, a laptop that won't boot.

  hardware_profile()   what this laptop is made of (lspci/lsusb/DMI/NVMe) → doctor/hardware.json, plus the
                       watch items and documentation topics that follow from it
  build_rescue_kit()   ≤ 5 GB in ~/.demascas/rescue/: the .debs of the WORKING kernel + NVIDIA driver (so they
                       can be reinstalled offline from a text console), this hardware's firmware files, offline
                       docs (Arch/Ubuntu wiki pages for each component, GRUB/Timeshift recovery), backups of key
                       configs, and a recovery guide page that works even when DEMASCAS can't run
  readiness()          the weekly drill: snapshot age, root helper, rescue kit vs the running kernel, probe tools,
                       a GRUB test entry that validates, safe to reboot after updates, disk floor → readiness.md
  startup()            playbooks at start: a test boot to judge, an unclean shutdown to investigate, a kernel
                       update that isn't safe to reboot into yet
"""

from __future__ import annotations

import glob
import html
import json
import os
import re
import shutil
import subprocess
import tarfile
import time

from core.utils import data_dir, system_env

KIT_BUDGET_GB = 5.0
FLOOR_GB = 50
DRILL_EVERY = 7 * 86400
CONFIGS = ["/etc/fstab", "/etc/default/grub", "/etc/default/grub.d", "/etc/modprobe.d", "/etc/udev/rules.d",
           "/etc/apt/sources.list.d", "/etc/crypttab", "/etc/hostname", "/etc/sysctl.d"]
BASE_DOCS = {
    "GRUB recovery": "https://help.ubuntu.com/community/Grub2/Troubleshooting",
    "Recovery mode": "https://wiki.ubuntu.com/RecoveryMode",
    "Timeshift": "https://github.com/linuxmint/timeshift",
    "NVIDIA": "https://wiki.archlinux.org/title/NVIDIA",
    "NVIDIA troubleshooting": "https://wiki.archlinux.org/title/NVIDIA/Troubleshooting",
    "Wireless": "https://wiki.archlinux.org/title/Network_configuration/Wireless",
    "Bluetooth": "https://wiki.archlinux.org/title/Bluetooth",
    "PipeWire": "https://wiki.archlinux.org/title/PipeWire",
    "Kernel parameters": "https://wiki.archlinux.org/title/Kernel_parameters",
    "dm-crypt (encrypted disk)": "https://wiki.archlinux.org/title/Dm-crypt/Encrypting_an_entire_system",
}
HW_DOCS = [  # (pattern in the hardware profile, title, url)
    (r"rtw89|RTL8852", "Realtek rtw89 Wi-Fi", "https://wiki.archlinux.org/title/Network_configuration/Wireless#rtw89"),
    (r"NVIDIA", "Hybrid graphics (PRIME)", "https://wiki.archlinux.org/title/PRIME"),
    (r"Audio Coprocessor|acp", "AMD ACP audio (SOF)", "https://thesofproject.github.io/latest/getting_started/intel_debug/suggestions.html"),
    (r"NVMe|Non-Volatile", "NVMe SSD", "https://wiki.archlinux.org/title/Solid_state_drive/NVMe"),
    (r"HP|OMEN", "HP laptops", "https://wiki.archlinux.org/title/HP_Omen"),
]


def _sh(argv, timeout=60, cwd=None):
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=system_env(), cwd=cwd,
                           stdin=subprocess.DEVNULL, errors="replace")
        return p.returncode, p.stdout + p.stderr
    except (OSError, subprocess.SubprocessError) as e:
        return 127, str(e)


def _doc_dir() -> str:
    d = data_dir("doctor")
    os.makedirs(d, exist_ok=True)
    return d


def kit_dir() -> str:
    d = os.path.join(data_dir(), "rescue")
    os.makedirs(d, exist_ok=True)
    return d


def _du(path: str) -> int:
    total = 0
    for root, _d, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


# ── the hardware profile ──────────────────────────────────────────────

def hardware_profile(sh=_sh) -> dict:
    dmi = {k: open(f"/sys/class/dmi/id/{k}").read().strip() if os.path.exists(f"/sys/class/dmi/id/{k}") else ""
           for k in ("sys_vendor", "product_name", "bios_version", "bios_date")}
    _, pci = sh(["lspci", "-nnk"])
    _, usb = sh(["lsusb"])
    loaded = [l.split()[0] for l in open("/proc/modules")] if os.path.exists("/proc/modules") else []
    prof = {"at": time.time(), "machine": f"{dmi['sys_vendor']} {dmi['product_name']}".strip(), "bios": dmi,
            "kernel": os.uname().release, "pci": pci.strip().splitlines()[:80], "usb": usb.strip().splitlines()[:40],
            "drivers_in_use": sorted({m.group(1) for m in re.finditer(r"Kernel driver in use: (\S+)", pci)}),
            "modules": loaded[:400]}
    text = "\n".join(prof["pci"] + prof["usb"]) + " " + " ".join(loaded)
    prof["docs"] = [(t, u) for rx, t, u in HW_DOCS if re.search(rx, text, re.I)]
    watches = []
    if "nvidia" in loaded:
        watches.append("NVIDIA driver must be rebuilt (DKMS) for every new kernel before rebooting")
    if re.search(r"rtw89", text):
        watches.append("Realtek rtw89 Wi-Fi: watch for firmware/driver warnings and power-save drops")
    if re.search(r"0bda:", usb or ""):
        watches.append("Realtek Bluetooth: the chip can hang ('tx timeout') — scripts/fix_bluetooth.sh resets it")
    if re.search(r"Audio Coprocessor", pci or ""):
        watches.append("AMD ACP digital mic has no Linux driver on this model — use a headset/USB mic")
    prof["watches"] = watches
    with open(os.path.join(_doc_dir(), "hardware.json"), "w") as f:
        json.dump(prof, f, indent=1)
    return prof


# ── the rescue kit ────────────────────────────────────────────────────

def working_packages(sh=_sh, kver: str | None = None) -> list[str]:
    """name=version of the kernel and NVIDIA packages this system runs on right now."""
    kver = kver or os.uname().release
    code, out = sh(["dpkg-query", "-W", "-f", "${Package}=${Version} ${Status}\n"])
    pkgs = []
    for line in out.splitlines():
        if "install ok installed" not in line:
            continue
        name = line.split("=", 1)[0]
        if re.fullmatch(rf"linux-(image|modules|modules-extra|headers)-{re.escape(kver)}", name) or \
                re.fullmatch(rf"linux-headers-{re.escape(kver.rsplit('-', 1)[0])}", name) or \
                re.match(r"(nvidia-(dkms|driver|kernel-common|kernel-source|firmware|utils|compute-utils)|"
                         r"libnvidia-(cfg1|common|compute|gl|decode|encode|extra|fbc1))-\d+", name):
            pkgs.append(line.split()[0].split(":")[0] if ":" not in line.split()[0].split("=")[0] else line.split()[0])
    return sorted(set(pkgs))


def firmware_files(root: str = "/lib/firmware") -> list[str]:
    """Firmware files the loaded modules ask for, that exist here (not all of linux-firmware)."""
    loaded = [l.split()[0] for l in open("/proc/modules")] if os.path.exists("/proc/modules") else []
    want = set()
    for m in loaded:
        code, out = _sh(["modinfo", "-F", "firmware", m], timeout=10)
        want.update(out.split())
    found = []
    for pattern in want:
        for p in glob.glob(os.path.join(root, pattern)) + glob.glob(os.path.join(root, pattern + ".zst")):
            if os.path.isfile(p):
                found.append(p)
    return sorted(set(found))


def recovery_guide(prof: dict, kit: str) -> str:
    k = prof.get("kernel", os.uname().release)
    machine = html.escape(prof.get("machine") or "this laptop")
    steps = [
        ("The screen stays black or the desktop doesn't start",
         ["Restart. As soon as the HP logo appears, press <b>Esc</b> repeatedly to show the boot menu "
          "(it's hidden normally).", "Choose <b>Advanced options for Ubuntu</b> → an older kernel (the second line).",
          "If that works, tell DEMASCAS \"the newest kernel doesn't start\" — it will investigate."]),
        ("Only a text screen / the graphics driver is broken",
         ["Press <b>Ctrl+Alt+F3</b> and log in.", f"Reinstall the working driver from the rescue kit: "
          f"<code>sudo dpkg -i {html.escape(kit)}/packages/*.deb</code>", "Then <code>sudo reboot</code>."]),
        ("Nothing works after a change",
         ["Boot an Ubuntu USB stick → open <b>Timeshift</b> → choose the newest DEMASCAS snapshot → Restore.",
          "Your disk is encrypted: you'll type its password when the USB stick asks to open it."]),
        ("No internet",
         [f"Offline help pages: {html.escape(kit)}/docs/ (open them in any browser).",
          "Ethernet: plug a cable into the laptop's port — it usually works even when Wi-Fi doesn't."]),
    ]
    body = "".join(f"<h2>{html.escape(t)}</h2><ol>" + "".join(f"<li>{s}</li>" for s in items) + "</ol>" for t, items in steps)
    watch = "".join(f"<li>{html.escape(w)}</li>" for w in prof.get("watches", []))
    return (f"<!doctype html><meta charset=utf-8><title>Recovery guide</title>"
            f"<style>body{{font:16px/1.5 system-ui;max-width:46em;margin:2em auto;padding:0 1em}}code{{background:#eee;"
            f"padding:0 .3em}}</style><h1>Recovery guide — {machine}</h1>"
            f"<p>Made by DEMASCAS on {time.strftime('%d %B %Y')}. Kernel that worked then: <code>{html.escape(k)}</code>.</p>"
            f"{body}<h2>Things to know about this laptop</h2><ul>{watch}</ul>")


def build_rescue_kit(sh=_sh, fetch=None, budget_gb: float = KIT_BUDGET_GB, kver: str | None = None) -> dict:
    """Refresh the kit. Downloads only what's missing; stays under the budget (oldest kernels dropped first)."""
    kit = kit_dir()
    prof = hardware_profile(sh)
    report = {"packages": 0, "firmware": 0, "docs": 0, "configs": False, "guide": "", "problems": []}
    # 1. the working kernel + driver packages
    kver = kver or os.uname().release
    pdir = os.path.join(kit, "packages", kver)
    os.makedirs(pdir, exist_ok=True)
    want = working_packages(sh, kver)
    have = {f.split("_")[0] for f in os.listdir(pdir)}
    missing = [p for p in want if p.split("=")[0] not in have]
    if missing:
        code, out = sh(["apt-get", "download"] + missing, timeout=1800, cwd=pdir)
        if code != 0:
            # one version the archive no longer has fails the whole call: fetch one at a time, and take an
            # exact version that's gone from apt's own cache (the working driver is the one installed now)
            gone = []
            for pkg in missing:
                if sh(["apt-get", "download", pkg], timeout=600, cwd=pdir)[0] == 0:
                    continue
                name, _, ver = pkg.partition("=")
                cached = glob.glob(f"/var/cache/apt/archives/{name}_{ver.replace(':', '%3a')}_*.deb") if ver else []
                if cached:
                    shutil.copy2(cached[0], pdir)
                else:
                    gone.append(pkg)
            if gone:
                report["problems"].append(f"{len(gone)} installed version(s) are no longer in the archive or apt's "
                                          f"cache: " + ", ".join(gone[:4]))
    report["packages"] = len(os.listdir(pdir))
    # keep the two newest kernels' package sets
    sets = sorted(glob.glob(os.path.join(kit, "packages", "*")), key=os.path.getmtime)
    for old in sets[:-2]:
        shutil.rmtree(old, ignore_errors=True)
    # 2. firmware this hardware uses
    fdir = os.path.join(kit, "firmware")
    for p in firmware_files():
        dest = os.path.join(fdir, os.path.relpath(p, "/lib/firmware"))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if not os.path.exists(dest):
            shutil.copy2(p, dest)
    report["firmware"] = sum(len(f) for _, _, f in os.walk(fdir))
    # 3. offline docs
    ddir = os.path.join(kit, "docs")
    os.makedirs(ddir, exist_ok=True)
    if fetch is None:
        def fetch(url):
            from actuators.web_scraper import fetch_page
            return (fetch_page(url, max_chars=60000, render_js=False) or {}).get("text", "")
    for title, url in list(BASE_DOCS.items()) + [(t, u) for t, u in prof["docs"]]:
        path = os.path.join(ddir, re.sub(r"\W+", "_", title).strip("_") + ".md")
        if os.path.exists(path) and time.time() - os.path.getmtime(path) < 30 * 86400:
            report["docs"] += 1
            continue
        try:
            text = fetch(url) or ""
        except Exception:
            text = ""
        if len(text) > 500:
            with open(path, "w") as f:
                f.write(f"# {title}\n\nSource: {url} (saved {time.strftime('%Y-%m-%d')})\n\n{text}")
            report["docs"] += 1
    # 4. key configs (readable ones; secrets like Wi-Fi passwords stay where they are)
    with tarfile.open(os.path.join(kit, "configs.tar.gz"), "w:gz") as tar:
        for c in CONFIGS:
            if os.path.exists(c) and os.access(c, os.R_OK):
                try:
                    tar.add(c, filter=lambda ti: ti if os.access("/" + ti.name, os.R_OK) else None)
                except OSError:
                    pass
    report["configs"] = True
    # 5. the recovery guide (also in Documents, where you'd look for it)
    page = recovery_guide(prof, kit)
    with open(os.path.join(kit, "Recovery guide.html"), "w") as f:
        f.write(page)
    from core.specialists.budget import out_root
    docs = out_root()          # ~/Documents/DEMASCAS (a scratch folder in tests)
    os.makedirs(docs, exist_ok=True)
    guide = os.path.join(docs, "Recovery guide.html")
    with open(guide, "w") as f:
        f.write(page)
    report["guide"] = guide
    size = _du(kit)
    report["size_gb"] = round(size / 1e9, 2)
    if size > budget_gb * 1e9:
        report["problems"].append(f"the kit is {size / 1e9:.1f} GB, over its {budget_gb:.0f} GB budget")
    with open(os.path.join(kit, "kit.json"), "w") as f:
        json.dump({**report, "at": time.time(), "kernel": kver}, f, indent=1)
    return report


_kit_running = {"on": False}


def prepare_rescue_kit() -> str:
    """'Prepare for emergencies' — builds/refreshes the kit in the background and says when it's done."""
    import threading
    if _kit_running["on"]:
        return "I'm already putting the rescue kit together."

    def job():
        _kit_running["on"] = True
        try:
            r = build_rescue_kit()
            from core import announcements
            extra = f" ({'; '.join(r['problems'])})" if r["problems"] else ""
            announcements.push(f"The rescue kit is ready: the working kernel and NVIDIA driver packages, firmware, "
                               f"{r['docs']} help pages offline, and a recovery guide in Documents — "
                               f"{r.get('size_gb', 0)} GB.{extra}")
        except Exception as e:
            print(f"[🩺 PREPARE] rescue kit failed: {e}")
        finally:
            _kit_running["on"] = False
    threading.Thread(target=job, name="rescue-kit", daemon=True).start()
    return ("Putting a rescue kit together in the background: the packages of your working kernel and graphics "
            "driver, firmware, offline help pages and a recovery guide — at most 5 GB. I'll tell you when it's done.")


def weekly(now: float | None = None) -> None:
    """From the 10-minute watch: the drill once a week; the kit after a kernel change (on AC, unmetered)."""
    if not drill_due(now):
        return
    items = readiness()
    kit_stale = any(i["item"].startswith("rescue kit") and not i["ok"] for i in items)
    if kit_stale and on_ac_and_unmetered():
        prepare_rescue_kit()


# ── the drill ─────────────────────────────────────────────────────────

PROBE_TOOLS = ["journalctl", "wpctl", "nmcli", "bluetoothctl", "udevadm", "lspci", "lsusb", "dkms", "mokutil",
               "grub-script-check", "smartctl", "upower", "gdbus"]


def readiness(sh=_sh, rootd_status=None) -> list[dict]:
    items = []

    def item(name, ok, detail=""):
        items.append({"item": name, "ok": bool(ok), "detail": detail})
    if rootd_status is None:
        try:
            from core.safety import rootd_client
            rootd_status = rootd_client.status
        except Exception:
            rootd_status = lambda: {"ok": False}
    st = rootd_status()
    item("root helper (safe automatic root fixes)", st.get("ok"), "" if st.get("ok") else "not installed: sudo ./scripts/install_rootd.sh")
    age = st.get("snapshot_age_days")
    item("a Timeshift snapshot from the last 7 days", age is not None and age <= 7,
         f"newest is {age:.1f} days old" if age is not None else "none yet (sudo ./scripts/setup_timeshift.sh)")
    kit = os.path.join(data_dir(), "rescue")
    try:
        meta = json.load(open(os.path.join(kit, "kit.json")))
    except (OSError, ValueError):
        meta = {}
    item("rescue kit matches the running kernel", meta.get("kernel") == os.uname().release and meta.get("packages", 0) > 0,
         f"built for {meta.get('kernel', 'nothing yet')}, {meta.get('size_gb', 0)} GB")
    missing = [t for t in PROBE_TOOLS if not shutil.which(t)]
    item("tools the Doctor uses are installed", not missing, ", ".join(missing))
    from core.doctor import kernel
    probs = kernel.new_kernel_ready(sh)
    item("safe to reboot (drivers built, initramfs present)", not probs, "; ".join(probs))
    free = shutil.disk_usage("/").free / 1e9
    item(f"free disk above {FLOOR_GB} GB", free >= FLOOR_GB, f"{free:.0f} GB free")
    from core.specialists.budget import out_root
    item("recovery guide in Documents", os.path.exists(os.path.join(out_root(), "Recovery guide.html")))
    lines = [f"# Readiness — {time.strftime('%Y-%m-%d %H:%M')}", ""] + \
            [f"- {'✅' if i['ok'] else '❌'} {i['item']}" + (f" — {i['detail']}" if i["detail"] else "") for i in items]
    with open(os.path.join(_doc_dir(), "readiness.md"), "w") as f:
        f.write("\n".join(lines) + "\n")
    return items


def readiness_report() -> str:
    """'How prepared are you?'"""
    items = readiness()
    bad = [i for i in items if not i["ok"]]
    if not bad:
        return f"Ready: all {len(items)} checks pass — snapshot, root helper, rescue kit, drivers, disk space."
    return (f"{len(items) - len(bad)} of {len(items)} are ready. Missing: " +
            "; ".join(f"{i['item']} ({i['detail']})" if i["detail"] else i["item"] for i in bad) + ".")


def drill_due(now: float | None = None) -> bool:
    path = os.path.join(_doc_dir(), "readiness.md")
    return not os.path.exists(path) or (now or time.time()) - os.path.getmtime(path) > DRILL_EVERY


def on_ac_and_unmetered(sh=_sh) -> bool:
    ac = any(open(p).read().strip() == "1" for p in glob.glob("/sys/class/power_supply/A*/online"))
    code, out = sh(["nmcli", "-t", "-f", "GENERAL.METERED", "dev", "show"])
    return ac and "yes" not in out.lower().replace("(guessed)", "")


# ── playbooks at start ────────────────────────────────────────────────

def startup(announce=None, start_investigation=None, sh=_sh) -> list[str]:
    said = []
    say = announce or (lambda text, **kw: said.append(text))
    from core.doctor import kernel
    try:
        msg = kernel.after_boot(vitals_fn=lambda: [])
        if msg:
            kw = {}
            st = kernel.load_state()
            if st.get("status") == "booted_ok":
                kw = {"pending_tool": "doctor_fix", "pending_args": {"which": "kernel_keep"}}
            elif st.get("status") in ("failed_or_skipped", "booted_bad"):
                kw = {"pending_tool": "doctor_fix", "pending_args": {"which": "kernel_remove"}}
            say(msg, **kw)
            said.append(msg)
    except Exception as e:
        print(f"[🩺 PREPARE] after-boot check: {e}")
    try:
        probs = kernel.new_kernel_ready(sh)
        if probs:
            m = "Don't restart yet: " + "; ".join(probs[:2]) + ". Say 'check my system' and I'll fix it first."
            say(m)
            said.append(m)
    except Exception as e:
        print(f"[🩺 PREPARE] reboot-safety check: {e}")
    try:
        from core.doctor.deep import last_shutdown_unclean
        if last_shutdown_unclean() and start_investigation:
            start_investigation("boot: the last session ended without a clean shutdown (a freeze, crash or power "
                                "loss) — find out why from the previous boot's log")
    except Exception as e:
        print(f"[🩺 PREPARE] unclean-shutdown check: {e}")
    return said
