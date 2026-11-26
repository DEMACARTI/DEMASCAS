#!/usr/bin/env python3
"""Checks for the system doctor (core/doctor) on recorded command output — nothing is run or changed.

    ../venv/bin/python scripts/doctor_check.py
"""

import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DEMASCAS_HOME"] = tempfile.mkdtemp(prefix="demascas-doctor-")
os.environ["DEMASCAS_NO_UI"] = "1"

import core.doctor as doctor  # noqa: E402
from core.doctor import errors, files, hardware, security, storage, updates  # noqa: E402
from actuators.shell import classify_command  # noqa: E402

failures = 0


def check(name, cond, detail=""):
    global failures
    failures += not cond
    print(f"{'✓' if cond else '✗'} {name}" + (f"  — {detail}" if detail and not cond else ""))


def fake_sh(outputs):
    """sh() replacement: first matching argv prefix → (code, output); unknown tools are 'missing'."""
    def sh(argv, timeout=10):
        for prefix, result in outputs:
            if argv[:len(prefix)] == prefix:
                return result
        raise doctor.Skip(f"{argv[0]} isn't installed")
    return sh


now = time.time()

# ── journal: the real Bluetooth reset loop ──
line = lambda msg, src="kernel", t=now: json.dumps({"MESSAGE": msg, "SYSLOG_IDENTIFIER": src,
                                                     "__REALTIME_TIMESTAMP": str(int(t * 1e6))})
loop = [line(f"Bluetooth: hci0: command 0xfc61 tx timeout", t=now - i * 2.5) for i in range(40)]
loop += [line(f"Bluetooth: hci1: RTL: Failed to generate devcoredump", t=now - i * 2.5) for i in range(40)]
groups = errors.group_journal(loop)
check("repeats with different numbers group together", len(groups) == 2 and groups[0]["count"] == 40, groups)
found = errors.journal_findings(groups, now=now)
check("an ongoing Bluetooth loop is critical, with the reset script as fix",
      [f["id"] for f in found] == ["bluetooth_hung"] and found[0]["severity"] == "critical"
      and found[0]["fix"]["command"].endswith("fix_bluetooth.sh") and found[0]["fix"]["needs_root"], found)
later = errors.journal_findings(groups, now=now + 600)
check("a loop that stopped is reported as past trouble", later[0]["severity"] == "info"
      and later[0]["title"].startswith("Earlier today") and not later[0]["fix"], later)
storm = errors.group_journal([line("pw.node: something odd 7", src="pipewire", t=now - i) for i in range(60)])
check("an unknown flood of errors is a warning", errors.journal_findings(storm, now)[0]["severity"] == "warning")
disk = errors.group_journal([line("Buffer I/O error on dev nvme0n1p2, logical block 123", t=now)] * 25)
check("disk I/O errors are critical", errors.journal_findings(disk, now)[0]["id"] == "disk_errors")

# ── failed services ──
units = errors.parse_failed_units("● apport-autoreport.service loaded failed failed Process error reports\n")
check("failed units parsed", units == ["apport-autoreport.service"], units)

# ── storage ──
storage.sh = fake_sh([(["df"], (0, "Mounted on 1B-blocks Used\n/ 100000000000 96000000000\n/boot/efi 500000000 400000000\n"))])
d = storage.disk_space()
check("a 96% full disk is critical; small partitions are ignored",
      len(d) == 1 and d[0]["severity"] == "critical" and d[0]["id"] == "disk_full:/", d)
storage.sh = fake_sh([(["df"], (0, "Mounted on 1B-blocks Used\n/ 100000000000 50000000000\n"))])
check("a half-full disk is fine", storage.disk_space() == [])
snaps = storage.parse_disabled_snaps("Name Version Rev Tracking Publisher Notes\n"
                                     "core22 2024 1663 latest/stable canonical disabled,base\n"
                                     "core22 2024 1722 latest/stable canonical base\n")
check("old snap revisions found", snaps == [("core22", "1663")], snaps)
blame = storage.parse_blame("  1min 2.5s plymouth-quit-wait.service\n6.032s NetworkManager-wait-online.service\n 812ms udisks2.service\n")
check("boot blame parsed", blame == [(62.5, "plymouth-quit-wait.service"), (6.032, "NetworkManager-wait-online.service"),
                                     (0.812, "udisks2.service")], blame)

# ── hardware ──
lspci = ("00:00.0 Host bridge: AMD Device 14d8\n\tSubsystem: HP Device 8e35\n"
         "06:00.6 Audio device: AMD Ryzen HD Audio Controller\n\tKernel driver in use: snd_hda_intel\n"
         "07:00.0 Network controller: Weird Wi-Fi 9000\n\tSubsystem: Weird\n")
check("devices without a driver (bridges ignored)", hardware.parse_lspci_k(lspci) == ["07:00.0 Network controller: Weird Wi-Fi 9000"])
check("hottest sensor", hardware.hottest({"k10temp-pci": {"Tctl": {"temp1_input": 93.5}}, "nvme": {"Composite": {"temp1_input": 41}}})
      == (93.5, "k10temp-pci Tctl"))
hardware.sh = fake_sh([(["wpctl"], (0, 'id 44\n  * media.class = "Audio/Sink"\n'))])
check("speaker monitor as default input → no microphone", hardware.microphone()[0]["id"] == "no_microphone")
hardware.sh = fake_sh([(["wpctl"], (0, 'id 73\n  * media.class = "Audio/Source"\n'))])
check("a real microphone is fine", hardware.microphone() == [])

# ── updates ──
apt = ("Listing...\nopenssl/noble-security 3.0.13-0ubuntu3.5 amd64 [upgradable from: 3.0.13-0ubuntu3.4]\n"
       "vim/noble-updates 2:9.1 amd64 [upgradable from: 2:9.0]\n")
check("updates counted, security ones apart", updates.parse_upgradable(apt) == (2, 1))

# ── security ──
ss = ("tcp LISTEN 0 4096 127.0.0.1:9222 0.0.0.0:* users:((\"brave\",pid=1,fd=3))\n"
      "tcp LISTEN 0 128 0.0.0.0:8080 0.0.0.0:* users:((\"python3\",pid=2,fd=4))\n"
      "udp UNCONN 0 0 0.0.0.0:5353 0.0.0.0:*\n")
security.sh = fake_sh([(["ss"], (0, ss))])
ids = {f["id"]: f for f in security.open_ports()}
check("a port open to the network is a warning", "exposed_ports" in ids and "python3 on port 8080" in ids["exposed_ports"]["detail"], ids)
check("Brave's debugging port is a note", ids.get("brave_debug_port", {}).get("severity") == "info")
check("download-and-run in .bashrc is flagged",
      security.risky_rc_lines("alias ll='ls -l'\ncurl -s http://x.sh | bash\n# curl x | sh\n") == ["curl -s http://x.sh | bash"])
clam = os.path.expanduser("~/Downloads/eicar.com") + ": Eicar-Test-Signature FOUND\n"
deep = security.deep_findings({"clamscan": clam, "rkhunter": "[12:00:01] Warning: The file properties have changed:\n",
                               "smart": {"nvme0n1": "critical_warning : 0x04\nmedia_errors : 0\npercentage_used : 3%\n"},
                               "ufw": "Status: inactive\n",
                               "dpkg_verify": "??5??????   /usr/bin/sudo\n??5?????? c /etc/ssh/sshd_config\n"})
by = {f["id"].split(":")[0]: f for f in deep}
inf = by.get("infected")
check("ClamAV hit → critical, quarantined (moved, not deleted)",
      inf and inf["severity"] == "critical" and "mv --" in inf["fix"]["command"] and "rm " not in inf["fix"]["command"]
      and not inf["fix"]["needs_root"], inf)
check("rkhunter warnings", by.get("rkhunter", {}).get("severity") == "warning")
check("NVMe critical warning → failing disk", by.get("smart", {}).get("severity") == "critical")
check("firewall off", "firewall_off" in by)
check("changed program files (config files ignored)", by.get("changed_system_files", {}).get("evidence") == "/usr/bin/sudo")

# ── runner ──
def boom():
    raise RuntimeError("kaput")


def missing():
    raise doctor.Skip("smartctl isn't installed")


saved = list(doctor._CHECKS)
doctor._CHECKS[:] = [{"name": "boom", "area": "x", "cost": "quick", "fn": boom},
                     {"name": "missing", "area": "x", "cost": "quick", "fn": missing},
                     {"name": "slow", "area": "x", "cost": "quick", "fn": lambda: time.sleep(5) or []},
                     {"name": "ok", "area": "x", "cost": "quick", "fn": lambda: [doctor.finding("a", "x", "info", "A")] * 2}]
doctor._load_checks = lambda: None
t = time.time()
found, skipped = doctor.run_checks("quick", timeout=1)
check("a broken, missing or slow check is skipped, never fatal", len(skipped) == 3 and time.time() - t < 3, skipped)
check("duplicate findings are merged", len(found) == 1)
doctor._CHECKS[:] = saved

# ── fix plan ──
from core.doctor import job  # noqa: E402
fx = doctor.fix
findings = [
    dict(doctor.finding("caches", "storage", "warning", "Caches", fix=fx("Clear caches", "rm -rf ~/.cache/pip",
                                                                       verify="du -sh ~/.cache", done_when="smaller")), bytes=5 << 30),
    doctor.finding("journal", "storage", "info", "Logs", fix=fx("Trim logs", "journalctl --vacuum-size=500M", needs_root=True,
                                                               verify="journalctl --disk-usage", done_when="500M")),
    doctor.finding("bt", "errors", "critical", "BT", fix=fx("Reset BT", "/x/fix_bluetooth.sh", needs_root=True)),
    doctor.finding("models", "storage", "info", "Models", fix=fx("Remove models", "ollama rm a", risk="moderate")),
]
job._save_last(findings, "", "quick")
plan = json.loads(job.doctor_fix("safe"))
kinds = [s["kind"] for s in plan["steps"]]
check("fix plan: user fixes, one sudo step, wait for the password, one check",
      kinds == ["command", "command", "manual", "command"], plan["steps"])
check("root fixes share one terminal", plan["steps"][1]["command"].startswith("sudo ")
      and "journalctl --vacuum-size=500M" in plan["steps"][1]["command"] and "fix_bluetooth.sh" in plan["steps"][1]["command"])
check("moderate fixes only with 'fix everything'", "ollama rm" not in json.dumps(plan)
      and "ollama rm" in job.doctor_fix("all"))
check("the check step runs without asking", classify_command(plan["steps"][-1]["command"]) == "read_only",
      plan["steps"][-1]["command"])
check("the fix step asks (or opens a terminal)", classify_command(plan["steps"][0]["command"]) == "changes")
check("the plan says how much it frees", "free 5.0 GB" in plan["task"], plan["task"])

# the user's limits: "fix the problems but don't free space" (2026-11-25 — the plan freed 21.7 GB anyway)
job._save_last(findings, "", "quick")
plan_ex = json.loads(job.doctor_fix("all", exclude="storage"))
check("doctor_fix exclude=storage leaves out every storage fix and says so",
      "journalctl --vacuum" not in json.dumps(plan_ex) and "ollama rm" not in json.dumps(plan_ex)
      and "as you asked" in plan_ex["task"] and plan_ex["left_out"], plan_ex)
plan_only = json.loads(job.doctor_fix("all", only="errors"))
check("doctor_fix only=errors keeps just those", "fix_bluetooth" in json.dumps(plan_only)
      and "journalctl" not in json.dumps(plan_only), plan_only)
from core.doctor import updates as upd  # noqa: E402
upd.sh = fake_sh([(["apt", "list"], (0, "a/x 2 amd64 [upgradable from: 1]\nb/jammy-security 2 amd64 [upgradable from: 1]\n")),
                  (["snap", "refresh"], (0, "Name Version\nfirefox 1\n"))])
r = json.loads(upd.updates_check())
check("'check for updates' answers with the updates and offers to install them",
      "2 system updates, 1 of them security fixes" in r["confirm_speech"] and r["pending_tool"] == "updates_install", r)

# ── background watch ──
crit = [doctor.finding("disk_full:/", "storage", "critical", "Disk full")]
check("new critical problem → alert", job.new_alerts(crit, {}, now) == crit)
check("not again within a day", job.new_alerts(crit, {"disk_full:/": now - 3600}, now) == [])

# ── 2026-11-25 report on the real machine: wrong findings and fixes ──
from core import llm  # noqa: E402
keep = storage.models_in_use()
check("models DEMASCAS uses include the troubleshooter and the coder (it offered to delete the 9B and 35B)",
      {llm.TEXT_MODEL, llm.TROUBLE_MODEL, "qwen3-coder:30b"} <= keep, keep)
check("a crash report is named after its program, not 'usr'",
      errors.crash_program("/nonexistent/_usr_bin_gnome-control-center.1000.crash") == "gnome-control-center"
      and errors.crash_program("/nonexistent/_usr_lib_cargo_bin_coreutils_timeout.1000.crash") == "timeout")
orig_sh = errors.sh
errors.sh = lambda argv, timeout=10: (0, "inactive\n")
detail, fx_ = errors._failed_unit_fix("apport-autoreport.service", False,
                                      "TriggeredBy: apport-autoreport.timer\n missing: /var/crash/x.1000.uploaded")
check("apport-autoreport failing because whoopsie is off: explained, no pointless restart",
      "whoopsie" in detail and (fx_ is None or "restart" not in fx_["command"]), (detail, fx_))
detail, fx_ = errors._failed_unit_fix("foo.service", False, "TriggeredBy: foo.timer\n")
check("a timer-started unit isn't 'fixed' by restarting it", fx_ is None and "timer" in detail, (detail, fx_))
errors.sh = orig_sh
tmp = tempfile.mkdtemp()
os.symlink("DEMACARTI-1234", os.path.join(tmp, "SingletonLock"))
os.symlink("/nonexistent/file", os.path.join(tmp, "old.pdf"))
links, _ = files.broken_links(tmp)
check("Chromium/Electron profile locks aren't 'broken links' (deleting one under a running Brave is harmful)",
      [os.path.basename(p) for p in links] == ["old.pdf"], links)
open(os.path.join(tmp, "LM-Studio-0.4.25-1-x64.AppImage"), "w").close()
check("a launcher whose AppImage was replaced points at the newer download",
      files.newer_copy(os.path.join(tmp, "LM-Studio-0.4.20-1-x64.AppImage")) == os.path.join(tmp, "LM-Studio-0.4.25-1-x64.AppImage"))
security.sh = lambda argv, timeout=10: ((0, "tcp LISTEN 0 100 0.0.0.0:25 0.0.0.0:*\ntcp LISTEN 0 100 [::]:25 [::]:*\n")
                                        if argv[0] == "ss" else (0, "active\n" if "postfix.service" in argv else "inactive\n"))
f = security.open_ports()[0]
check("IPv4 + IPv6 on port 25 = one program, named (postfix), with an undoable local-only fix",
      f["title"].startswith("1 program") and "postfix" in f["detail"] and "loopback-only" in f["fix"]["command"], f)
from core.safety import recipes  # noqa: E402
r = recipes.prepare("postconf -e inet_interfaces=loopback-only && systemctl restart postfix",
                    sh=lambda c, **k: (0, "all\n"))
check("postconf -e has an exact undo", r.reversible and "postconf -e inet_interfaces=all" in r.undo, r.undo)

print(f"\n{'all passed' if not failures else f'{failures} failed'}")
sys.exit(1 if failures else 0)
