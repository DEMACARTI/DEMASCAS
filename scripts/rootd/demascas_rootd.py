#!/usr/bin/python3
"""
demascas-rootd — the few root changes DEMASCAS may make without a password prompt.

Installed as a root-owned copy (/usr/local/lib/demascas/rootd.py, by scripts/install_rootd.sh) and run by
systemd as root. It listens on a unix socket that only ONE user (the uid given at install) may talk to,
checked with SO_PEERCRED. Standard library only — it never imports DEMASCAS code from a user-writable folder.

There is no shell and no "run this command". Only typed operations, each with a validator and an undo:

  write_conf    a new or DEMASCAS-owned file:  /etc/modprobe.d/demascas-*.conf   (options / blacklist lines only)
                                                /etc/udev/rules.d/NN-demascas-*.rules (no RUN/PROGRAM/IMPORT…)
                                                /etc/sysctl.d/NN-demascas-*.conf (allow-listed keys only)
                                                /etc/systemd/system/<unit>.d/demascas*.conf (Restart/limits only)
  remove_conf   remove such a file (backed up)
  sysctl        set a runtime value of an allow-listed key (old value kept)
  module        load / unload / reload one kernel module (refused when in use or essential)
  rfkill        block / unblock a radio
  restart_unit  restart a system service (refused for the session-critical ones)
  write_sysfs   a runtime value under /sys (power management, backlight, module parameters)
  udev_trigger  re-run the udev rules for one subsystem

Every change gets an id, a backup, and a dead-man's switch: if DEMASCAS doesn't say `keep` within the
timer (default 180 s) — because it crashed, or the change broke something — rootd undoes it by itself.
Pending changes survive a rootd restart (/var/lib/demascas/rootd/).

Protocol: one JSON object per line → one JSON reply per line.
  {"cmd": "ping"} · {"cmd": "status"} · {"cmd": "check", "op": {...}} · {"cmd": "apply", "op": {...}, "timer": 180}
  {"cmd": "keep", "id": "..."} · {"cmd": "undo", "id": "..."} · {"cmd": "list"}
"""

import argparse
import glob
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
import uuid

VERSION = 1
MAX_REQUEST = 256 * 1024
MAX_FILE = 64 * 1024
DEFAULT_TIMER = 180


class Refused(Exception):
    pass


class Env:
    """Where things live and how commands run — swapped for a scratch folder and fakes in tests."""

    def __init__(self, root: str = "/", state: str = "/var/lib/demascas/rootd", run=None):
        self.root = root
        self.state = state
        self._run = run

    def path(self, p: str) -> str:
        return os.path.join(self.root, p.lstrip("/")) if self.root != "/" else p

    def run(self, argv: list, timeout: int = 60) -> tuple[int, str]:
        if self._run:
            return self._run(argv)
        env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"}
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env)
            return p.returncode, (p.stdout + p.stderr).strip()[-2000:]
        except (OSError, subprocess.SubprocessError) as e:
            return 1, str(e)


# ══════════════════════════════════════════════════════════════════════
# Validators — the security boundary
# ══════════════════════════════════════════════════════════════════════

NAME = r"[A-Za-z0-9_.@-]{1,80}"
MODULE = re.compile(r"[a-z0-9_-]{1,60}")
CONF_PATHS = [
    ("modprobe", re.compile(r"/etc/modprobe\.d/demascas-[a-z0-9_.-]{1,60}\.conf")),
    ("udev", re.compile(r"/etc/udev/rules\.d/\d\d-demascas-[a-z0-9_.-]{1,60}\.rules")),
    ("sysctl", re.compile(r"/etc/sysctl\.d/\d\d-demascas-[a-z0-9_.-]{1,60}\.conf")),
    ("dropin", re.compile(r"/etc/systemd/system/(" + NAME + r")\.(service|socket|timer|mount|path)\.d/demascas[a-z0-9_.-]{0,60}\.conf")),
]
# sysctl keys DEMASCAS may set. NOT: kernel.core_pattern / kernel.modprobe / usermodehelper / binfmt
# (they run programs as root), nor security switches (kptr_restrict, yama, unprivileged_bpf…).
SYSCTL_OK = re.compile(r"(vm\.[a-z_]+|net\.(ipv4|ipv6|core)\.[a-z0-9_.]+|fs\.inotify\.[a-z_]+|fs\.file-max|"
                       r"kernel\.(sysrq|nmi_watchdog|watchdog|panic|panic_on_oops|numa_balancing|sched_autogroup_enabled))")
SYSCTL_BAD = re.compile(r"core_pattern|modprobe|usermodehelper|binfmt|hotplug|kptr|yama|bpf|perf_event|"
                        r"randomize|dmesg_restrict|unprivileged|suid_dumpable|protected_|mmap_min_addr|userfaultfd")
UDEV_MATCH = {"ACTION", "SUBSYSTEM", "SUBSYSTEMS", "KERNEL", "KERNELS", "DRIVER", "DRIVERS", "DEVPATH", "TAG", "TAGS",
              "ENV", "ATTR", "ATTRS", "SYSCTL", "TEST", "NAME", "SYMLINK", "CONST", "LABEL", "GOTO"}
UDEV_ASSIGN = {"MODE", "GROUP", "TAG", "SYMLINK", "ENV", "ATTR", "OPTIONS", "GOTO", "LABEL"}   # never OWNER
# Granting access (MODE/GROUP/TAG uaccess) is the dangerous part: a rule aimed at the disk (/dev/nvme0n1),
# /dev/mem, /dev/uinput or /dev/kvm would hand out root. So access rules must target ONE device (vendor id)
# in a harmless subsystem, never world-writable, and only to harmless groups.
UDEV_ACCESS_SUBSYSTEMS = {"tty", "usb", "hidraw", "usbmisc", "video4linux", "sound", "bluetooth", "net", "gpio",
                          "spidev", "i2c-dev", "media"}
UDEV_GROUPS = {"dialout", "plugdev", "video", "audio", "uucp", "lp", "scanner", "bluetooth", "netdev", "users"}
UDEV_OPTIONS = re.compile(r"(last_rule|watch|nowatch|db_persist|string_escape=\w+|link_priority=-?\d+|log_level=\w+)")
UDEV_ATTR_OK = re.compile(r"power/(control|autosuspend_delay_ms|autosuspend|wakeup)|link_power_management_policy")
UDEV_FORBIDDEN = re.compile(r"\b(RUN|PROGRAM|IMPORT|SECLABEL|NAME)\b\s*(\{[^}]*\})?\s*[+:]?=(?!=)")
UDEV_TOKEN = re.compile(r'([A-Z]+)(\{[^}]*\})?\s*(==|!=|\+=|-=|:=|=)\s*"([^"]*)"')
UDEV_ENV_BAD = re.compile(r"SYSTEMD_\w*WANTS|SYSTEMD_\w*ALIAS|.*RUN.*|LD_\w+|PATH")
DROPIN_OK = {"Service": {"Restart", "RestartSec", "TimeoutStartSec", "TimeoutStopSec", "StartLimitIntervalSec",
                         "StartLimitBurst", "Nice", "CPUQuota", "MemoryHigh", "MemoryMax", "IOSchedulingClass",
                         "IOSchedulingPriority", "CPUWeight", "IOWeight"},
             "Unit": {"After", "Before", "StartLimitIntervalSec", "StartLimitBurst"}}
PROTECTED_UNITS = re.compile(r"(gdm|display-manager|systemd-[a-z-]+|dbus|dbus-broker|polkit|demascas-rootd|"
                             r"user@\d+|getty@.*|ssh|sshd|cryptsetup.*|lvm2.*|udisks2?)(\.service)?")
ESSENTIAL_MODULES = re.compile(r"(nvidia.*|amdgpu|i915|xe|nvme.*|ahci|libahci|ext4|btrfs|xfs|vfat|fat|dm_.*|"
                               r"usbcore|xhci_.*|ehci_.*|hid.*|i2c_hid.*|usbhid|evdev|crypto.*|aes.*|tpm.*|"
                               r"efivarfs|overlay|snd|soundcore|drm|drm_kms_helper|video|wmi|thinkpad_acpi|hp_wmi)")
SYSFS_OK = [re.compile(r"/sys/devices/.+/power/(control|autosuspend_delay_ms|wakeup)"),
            re.compile(r"/sys/bus/usb/devices/[^/]+/power/(control|autosuspend_delay_ms|wakeup)"),
            re.compile(r"/sys/class/backlight/[^/]+/brightness"),
            re.compile(r"/sys/module/(?!(apparmor|lockdown|integrity|ima|evm|tpm\w*|selinux|yama|loadpin|module|"
                       r"kernel|printk|sysrq)/)[a-z0-9_]+/parameters/[a-z0-9_]+"),
            re.compile(r"/sys/class/scsi_host/host\d+/link_power_management_policy"),
            re.compile(r"/sys/devices/system/cpu/cpufreq/policy\d+/(energy_performance_preference|scaling_governor)")]
VALUE = re.compile(r"[A-Za-z0-9_.,:+-]{1,64}")
RFKILL_TARGET = re.compile(r"(all|wlan|wifi|bluetooth|uwb|wimax|wwan|gps|fm|nfc|\d{1,3})")


def _check_modprobe(text: str) -> None:
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split()
        if parts[0] == "blacklist" and len(parts) == 2 and MODULE.fullmatch(parts[1]):
            continue
        if parts[0] == "options" and len(parts) >= 3 and MODULE.fullmatch(parts[1]) and \
                all(re.fullmatch(r"[a-z0-9_]{1,60}=[A-Za-z0-9_.,:-]{1,64}", p) for p in parts[2:]):
            continue
        if parts[0] == "softdep" and len(parts) >= 3 and MODULE.fullmatch(parts[1]) and \
                all(p in ("pre:", "post:") or MODULE.fullmatch(p) for p in parts[2:]):
            continue
        raise Refused(f"modprobe.d allows only 'options', 'blacklist' and 'softdep' lines, not: {s[:80]}")


def _check_udev(text: str) -> None:
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if UDEV_FORBIDDEN.search(s):
            raise Refused(f"udev rules may not run programs or rename devices: {s[:80]}")
        if not re.fullmatch(r"[\s,]*", UDEV_TOKEN.sub("", s)):
            raise Refused(f"udev rule has text I can't check (every key must be KEY==\"value\"): {s[:80]}")
        tokens = UDEV_TOKEN.findall(s)
        grants = False
        for key, attr, op, val in tokens:
            assign = op in ("=", "+=", "-=", ":=")
            if assign and key == "MODE":
                grants = True
                if not re.fullmatch(r"0?[0-7]{3}", val) or int(val, 8) & 0o002:
                    raise Refused("MODE must be octal and never writable by everyone (like 0660)")
            if assign and key == "GROUP":
                grants = True
                if val not in UDEV_GROUPS:
                    raise Refused(f"udev may only give devices to the groups {sorted(UDEV_GROUPS)}, not '{val}'")
            if assign and key == "TAG" and val == "uaccess":
                grants = True
            if assign and key == "OPTIONS" and not all(UDEV_OPTIONS.fullmatch(o.strip()) for o in val.split(",")):
                raise Refused(f"udev OPTIONS '{val}' isn't allowed")
            if assign and key == "ENV" and UDEV_ENV_BAD.fullmatch(attr.strip("{}")):
                raise Refused(f"udev may not set ENV{attr} (it would start services or programs)")
            if assign and key not in UDEV_ASSIGN:
                raise Refused(f"udev assignment {key} isn't allowed")
            if not assign and key not in UDEV_MATCH:
                raise Refused(f"udev match key {key} isn't allowed")
            if assign and key == "ATTR" and not UDEV_ATTR_OK.fullmatch(attr.strip("{}")):
                raise Refused(f"udev may only set power-management attributes, not {attr}")
        if not re.search(r"(==|!=)", s) and not s.startswith("LABEL"):
            raise Refused(f"every udev rule needs at least one match (==): {s[:80]}")
        if grants:
            subs = {v for k, _a, op, v in tokens if k in ("SUBSYSTEM", "SUBSYSTEMS") and op == "=="}
            device = any((k in ("ATTRS", "ATTR") and _a.strip("{}") in ("idVendor", "vendor")) or
                         (k == "ENV" and _a.strip("{}") in ("ID_VENDOR_ID", "ID_USB_VENDOR_ID")) for k, _a, op, v in tokens
                         if op == "==")
            if not subs or not subs <= UDEV_ACCESS_SUBSYSTEMS:
                raise Refused(f"a rule that grants access must match SUBSYSTEM== one of {sorted(UDEV_ACCESS_SUBSYSTEMS)} "
                              f"(never disks, memory or misc devices)")
            if not device:
                raise Refused("a rule that grants access must name one device (ATTRS{idVendor}==…)")
            if re.search(r'KERNEL=="(mem|kmem|port|sd|nvme|vd|hd|dm-|md|loop|mmcblk|uinput|kvm|fuse|tpm|nvram|'
                         r'cpu|msr|vhost|dri|fb)', s):
                raise Refused("that device node must never be opened up")


def _check_sysctl(text: str) -> dict:
    vals = {}
    for line in text.splitlines():
        s = line.strip()
        if not s or s[0] in "#;":
            continue
        m = re.fullmatch(r"([a-z0-9_.\-/]+)\s*=\s*([A-Za-z0-9_. \t:,-]{1,64})", s)
        if not m:
            raise Refused(f"not a sysctl line: {s[:80]}")
        key = m.group(1).replace("/", ".")
        if not SYSCTL_OK.fullmatch(key) or SYSCTL_BAD.search(key):
            raise Refused(f"sysctl key {key} isn't one DEMASCAS may change")
        vals[key] = m.group(2).strip()
    return vals


def _check_dropin(text: str) -> None:
    section = None
    for line in text.splitlines():
        s = line.strip()
        if not s or s[0] in "#;":
            continue
        m = re.fullmatch(r"\[(\w+)\]", s)
        if m:
            section = m.group(1)
            if section not in DROPIN_OK:
                raise Refused(f"drop-ins may only have {sorted(DROPIN_OK)} sections")
            continue
        m = re.fullmatch(r"(\w+)\s*=\s*(.{0,120})", s)
        if not m or section is None or m.group(1) not in DROPIN_OK[section]:
            raise Refused(f"drop-in setting not allowed: {s[:80]} (allowed: restart/timeouts/limits/ordering)")
        if re.search(r"[`$;|&<>]", m.group(2)):
            raise Refused("drop-in values may not contain shell characters")


def conf_kind(path: str) -> tuple[str, re.Match]:
    if ".." in path or "//" in path:
        raise Refused("bad path")
    for kind, rx in CONF_PATHS:
        m = rx.fullmatch(path)
        if m:
            return kind, m
    raise Refused(f"{path} isn't a place DEMASCAS may write (only demascas-* files in modprobe.d, udev rules, "
                  f"sysctl.d or a unit's drop-in folder)")


def validate(op: dict, env: Env) -> dict:
    """Raises Refused; returns the normalised op."""
    if not isinstance(op, dict):
        raise Refused("op must be an object")
    kind = op.get("op")
    if kind == "write_conf":
        path, text = str(op.get("path", "")), op.get("content")
        if not isinstance(text, str) or len(text.encode()) > MAX_FILE:
            raise Refused("content missing or too large")
        if "\x00" in text:
            raise Refused("binary content")
        ck, m = conf_kind(path)
        if ck == "modprobe":
            _check_modprobe(text)
        elif ck == "udev":
            _check_udev(text)
        elif ck == "sysctl":
            vals = _check_sysctl(text)
            for k in vals:
                if not os.path.exists(env.path("/proc/sys/" + k.replace(".", "/"))):
                    raise Refused(f"sysctl key {k} doesn't exist on this kernel")
        elif ck == "dropin":
            if PROTECTED_UNITS.fullmatch(m.group(1) + "." + m.group(2)) or PROTECTED_UNITS.fullmatch(m.group(1)):
                raise Refused(f"{m.group(1)} is a protected unit")
            _check_dropin(text)
        return {"op": kind, "path": path, "content": text, "kind": ck}
    if kind == "remove_conf":
        path = str(op.get("path", ""))
        ck, _ = conf_kind(path)
        return {"op": kind, "path": path, "kind": ck}
    if kind == "sysctl":
        key, val = str(op.get("key", "")), str(op.get("value", ""))
        _check_sysctl(f"{key} = {val}")
        if not os.path.exists(env.path("/proc/sys/" + key.replace(".", "/"))):
            raise Refused(f"sysctl key {key} doesn't exist on this kernel")
        return {"op": kind, "key": key, "value": val}
    if kind == "module":
        name, action = str(op.get("name", "")), op.get("action")
        if not MODULE.fullmatch(name) or action not in ("load", "unload", "reload"):
            raise Refused("module needs a name and action load/unload/reload")
        if action != "load" and ESSENTIAL_MODULES.fullmatch(name.replace("-", "_")):
            raise Refused(f"{name} is essential (graphics, storage, input, sound core) — not unloading it")
        opts = str(op.get("options", ""))
        if opts and not all(re.fullmatch(r"[a-z0-9_]{1,60}=[A-Za-z0-9_.,:-]{1,64}", p) for p in opts.split()):
            raise Refused("module options must be key=value")
        return {"op": kind, "name": name, "action": action, "options": opts}
    if kind == "rfkill":
        action, target = op.get("action"), str(op.get("target", ""))
        if action not in ("block", "unblock") or not RFKILL_TARGET.fullmatch(target):
            raise Refused("rfkill needs block/unblock and a radio type")
        return {"op": kind, "action": action, "target": target}
    if kind == "restart_unit":
        unit = str(op.get("unit", ""))
        if not re.fullmatch(NAME + r"(\.service)?", unit) or PROTECTED_UNITS.fullmatch(unit):
            raise Refused(f"won't restart {unit or 'that'}: it's essential to your session or to DEMASCAS")
        return {"op": kind, "unit": unit if unit.endswith(".service") else unit + ".service"}
    if kind == "write_sysfs":
        path, val = str(op.get("path", "")), str(op.get("value", ""))
        real = os.path.realpath(env.path(path)) if env.root == "/" else path
        if ".." in path or not any(rx.fullmatch(path) for rx in SYSFS_OK) or \
                (env.root == "/" and not real.startswith("/sys/")):
            raise Refused(f"{path} isn't a /sys setting DEMASCAS may change")
        if not VALUE.fullmatch(val):
            raise Refused("value must be short and plain")
        return {"op": kind, "path": path, "value": val}
    if kind == "udev_trigger":
        sub = str(op.get("subsystem", ""))
        if not re.fullmatch(r"[a-z0-9_-]{1,40}", sub):
            raise Refused("udev_trigger needs a subsystem")
        return {"op": kind, "subsystem": sub}
    raise Refused(f"unknown operation {kind!r}")


# ══════════════════════════════════════════════════════════════════════
# Doing and undoing
# ══════════════════════════════════════════════════════════════════════

def _reload_for(kind: str, env: Env, path: str = "") -> list:
    if kind == "udev":
        return [env.run(["udevadm", "control", "--reload"])]
    if kind == "sysctl" and path and os.path.exists(env.path(path)):
        return [env.run(["sysctl", "-p", env.path(path)])]
    if kind == "dropin":
        return [env.run(["systemctl", "daemon-reload"])]
    return []


def _sysctl_get(key: str, env: Env) -> str | None:
    try:
        with open(env.path("/proc/sys/" + key.replace(".", "/"))) as f:
            return f.read().strip()
    except OSError:
        return None


def _sysctl_set(key: str, val: str, env: Env) -> tuple[int, str]:
    if env.root != "/":   # scratch: write the fake /proc/sys file
        with open(env.path("/proc/sys/" + key.replace(".", "/")), "w") as f:
            f.write(val)
        return 0, ""
    return env.run(["sysctl", "-w", f"{key}={val}"])


def _module_loaded(name: str, env: Env) -> bool:
    return os.path.isdir(env.path(f"/sys/module/{name.replace('-', '_')}"))


def _module_in_use(name: str, env: Env) -> bool:
    try:
        with open(env.path(f"/sys/module/{name.replace('-', '_')}/refcnt")) as f:
            return int(f.read().strip() or 0) > 0
    except (OSError, ValueError):
        return False


def do(op: dict, change_dir: str, env: Env) -> dict:
    """Make the change; returns {ok, text, undo: [inverse ops]}. Backups go into change_dir."""
    kind = op["op"]
    os.makedirs(change_dir, exist_ok=True)
    if kind == "write_conf":
        real = env.path(op["path"])
        undo = []
        if os.path.exists(real):
            bak = os.path.join(change_dir, "backup")
            shutil.copy2(real, bak)
            undo.append({"op": "_restore", "path": op["path"], "backup": bak, "kind": op["kind"]})
        else:
            undo.append({"op": "_delete", "path": op["path"], "kind": op["kind"]})
        old_vals = {}
        if op["kind"] == "sysctl":
            for k in _check_sysctl(op["content"]):
                old_vals[k] = _sysctl_get(k, env)
            undo.append({"op": "_sysctl_restore", "values": old_vals})
        os.makedirs(os.path.dirname(real), exist_ok=True)
        tmp = real + ".demascas-tmp"
        with open(tmp, "w") as f:
            f.write(op["content"] if op["content"].endswith("\n") else op["content"] + "\n")
        os.chmod(tmp, 0o644)
        if op["kind"] == "udev" and env.root == "/":
            code, out = env.run(["udevadm", "verify", "--no-style", tmp])
            if code != 0:
                os.remove(tmp)
                raise Refused(f"udevadm verify rejected the rule: {out[-300:]}")
        os.replace(tmp, real)
        res = _reload_for(op["kind"], env, op["path"])
        bad = [o for c, o in res if c != 0]
        if bad:
            undo_ops(undo, env)
            return {"ok": False, "text": f"reloading failed, put it back: {bad[0][-300:]}", "undo": []}
        return {"ok": True, "text": f"wrote {op['path']}", "undo": undo}
    if kind == "remove_conf":
        real = env.path(op["path"])
        if not os.path.exists(real):
            return {"ok": True, "text": "already gone", "undo": []}
        bak = os.path.join(change_dir, "backup")
        shutil.copy2(real, bak)
        os.remove(real)
        _reload_for(op["kind"], env, op["path"])
        return {"ok": True, "text": f"removed {op['path']}",
                "undo": [{"op": "_restore", "path": op["path"], "backup": bak, "kind": op["kind"]}]}
    if kind == "sysctl":
        old = _sysctl_get(op["key"], env)
        code, out = _sysctl_set(op["key"], op["value"], env)
        if code != 0:
            return {"ok": False, "text": out, "undo": []}
        return {"ok": True, "text": f"{op['key']} = {op['value']} (was {old})",
                "undo": [{"op": "_sysctl_restore", "values": {op["key"]: old}}]}
    if kind == "module":
        name, action = op["name"], op["action"]
        loaded = _module_loaded(name, env)
        if action in ("unload", "reload") and loaded and _module_in_use(name, env):
            raise Refused(f"{name} is in use right now")
        if action == "load":
            code, out = env.run(["modprobe", name] + op["options"].split())
            undo = [] if loaded else [{"op": "module", "name": name, "action": "unload", "options": ""}]
        elif action == "unload":
            code, out = env.run(["modprobe", "-r", name])
            undo = [{"op": "module", "name": name, "action": "load", "options": ""}] if loaded else []
        else:
            code, out = env.run(["modprobe", "-r", name])
            if code == 0:
                code, out = env.run(["modprobe", name] + op["options"].split())
            undo = []
        return {"ok": code == 0, "text": out or f"{action}ed {name}", "undo": undo if code == 0 else []}
    if kind == "rfkill":
        code, out = env.run(["rfkill", op["action"], op["target"]])
        inverse = "unblock" if op["action"] == "block" else "block"
        return {"ok": code == 0, "text": out or f"{op['action']}ed {op['target']}",
                "undo": [{"op": "rfkill", "action": inverse, "target": op["target"]}] if code == 0 else []}
    if kind == "restart_unit":
        code, out = env.run(["systemctl", "restart", op["unit"]], timeout=90)
        return {"ok": code == 0, "text": out or f"restarted {op['unit']}", "undo": []}
    if kind == "write_sysfs":
        real = env.path(op["path"])
        try:
            with open(real) as f:
                old = f.read().strip()
            # some files show the choices like "[s2idle] deep" — keep the selected one
            sel = re.search(r"\[([^\]]+)\]", old)
            old = sel.group(1) if sel else old
            with open(real, "w") as f:
                f.write(op["value"])
        except OSError as e:
            return {"ok": False, "text": str(e), "undo": []}
        return {"ok": True, "text": f"{op['path']} = {op['value']} (was {old})",
                "undo": [{"op": "_sysfs_restore", "path": op["path"], "value": old}]}
    if kind == "udev_trigger":
        code, out = env.run(["udevadm", "trigger", "--action=change", f"--subsystem-match={op['subsystem']}"])
        return {"ok": code == 0, "text": out or f"re-ran udev rules for {op['subsystem']}", "undo": []}
    raise Refused(f"unknown operation {kind}")


def undo_ops(undo: list, env: Env) -> list[str]:
    """Run inverse ops, newest first. Returns problems."""
    probs = []
    for u in reversed(undo):
        try:
            k = u["op"]
            if k == "_restore":
                shutil.copy2(u["backup"], env.path(u["path"]))
                _reload_for(u["kind"], env, u["path"])
            elif k == "_delete":
                if os.path.exists(env.path(u["path"])):
                    os.remove(env.path(u["path"]))
                _reload_for(u["kind"], env)
            elif k == "_sysctl_restore":
                for key, val in u["values"].items():
                    if val is not None:
                        _sysctl_set(key, val.split()[0] if "\t" not in val else val, env)
            elif k == "_sysfs_restore":
                with open(env.path(u["path"]), "w") as f:
                    f.write(u["value"])
            else:
                r = do(validate(u, env), os.path.join(env.state, "undo-scratch"), env)
                if not r["ok"]:
                    probs.append(r["text"])
        except (OSError, Refused, KeyError) as e:
            probs.append(f"{u.get('op')}: {e}")
    return probs


# ══════════════════════════════════════════════════════════════════════
# Change records + the dead-man's switch
# ══════════════════════════════════════════════════════════════════════

class Store:
    def __init__(self, env: Env, clock=time.time):
        self.env, self.clock = env, clock
        self.lock = threading.Lock()
        os.makedirs(env.state, exist_ok=True)
        os.chmod(env.state, 0o700)

    def _file(self, cid):
        if not re.fullmatch(r"[0-9a-f-]{8,40}", cid or ""):
            raise Refused("bad id")
        return os.path.join(self.env.state, cid, "change.json")

    def save(self, rec):
        d = os.path.join(self.env.state, rec["id"])
        os.makedirs(d, exist_ok=True)
        tmp = os.path.join(d, "change.json.tmp")
        with open(tmp, "w") as f:
            json.dump(rec, f, indent=1)
        os.replace(tmp, os.path.join(d, "change.json"))

    def load(self, cid):
        try:
            with open(self._file(cid)) as f:
                return json.load(f)
        except OSError:
            return None

    def all(self):
        out = []
        for p in sorted(glob.glob(os.path.join(self.env.state, "*", "change.json"))):
            try:
                with open(p) as f:
                    out.append(json.load(f))
            except (OSError, ValueError):
                pass
        return out

    def apply(self, op, timer=DEFAULT_TIMER):
        op = validate(op, self.env)
        cid = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        d = os.path.join(self.env.state, cid)
        rec = {"id": cid, "at": self.clock(), "op": op, "status": "applying", "undo": [], "text": "",
               "deadline": self.clock() + max(10, min(int(timer or DEFAULT_TIMER), 3600))}
        with self.lock:
            self.save(rec)
            try:
                res = do(op, d, self.env)
            except Refused:
                rec["status"] = "refused"
                self.save(rec)
                raise
            rec.update(text=res["text"], undo=res["undo"], status="watching" if res["ok"] else "failed")
            if not res["undo"] and res["ok"]:
                rec["status"] = "kept"   # nothing to undo (a restart, a trigger) — no timer needed
            self.save(rec)
        return {"ok": res["ok"], "id": cid, "text": res["text"], "undoable": bool(res["undo"]),
                "status": rec["status"]}

    def keep(self, cid):
        with self.lock:
            rec = self.load(cid)
            if not rec:
                raise Refused("no such change")
            if rec["status"] == "watching":
                rec["status"] = "kept"
                self.save(rec)
            return {"ok": True, "id": cid, "status": rec["status"]}

    def undo(self, cid, reason="asked"):
        with self.lock:
            rec = self.load(cid)
            if not rec:
                raise Refused("no such change")
            if rec["status"] in ("undone", "reverted", "refused", "failed"):
                return {"ok": True, "id": cid, "status": rec["status"], "text": "already undone"}
            probs = undo_ops(rec["undo"], self.env)
            rec["status"] = "undone" if reason == "asked" else "reverted"
            rec["undo_problems"] = probs
            rec["undo_reason"] = reason
            self.save(rec)
            return {"ok": not probs, "id": cid, "status": rec["status"],
                    "text": "undone" if not probs else "undone with problems: " + "; ".join(probs)}

    def expire(self):
        """The dead-man's switch: changes not kept by their deadline are undone."""
        done = []
        for rec in self.all():
            if rec.get("status") in ("watching", "applying") and self.clock() > rec.get("deadline", 0):
                self.undo(rec["id"], reason="not confirmed in time")
                done.append(rec["id"])
        return done


# ══════════════════════════════════════════════════════════════════════
# Server
# ══════════════════════════════════════════════════════════════════════

def snapshot_age_days(env: Env) -> float | None:
    """Days since the newest Timeshift snapshot (None: none / Timeshift not set up)."""
    code, out = env.run(["timeshift", "--list"], timeout=60)
    newest = None
    for m in re.finditer(r"(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})", out or ""):
        t = time.mktime(time.strptime("{} {}:{}:{}".format(*m.groups()), "%Y-%m-%d %H:%M:%S"))
        newest = max(newest or 0, t)
    return None if not newest else round((time.time() - newest) / 86400, 2)


class Server:
    def __init__(self, sock_path: str, uid: int, store: Store):
        self.sock_path, self.uid, self.store = sock_path, uid, store
        self._snap = (0.0, None)

    def status(self):
        if time.time() - self._snap[0] > 600:
            self._snap = (time.time(), snapshot_age_days(self.store.env))
        return {"ok": True, "version": VERSION, "snapshot_age_days": self._snap[1],
                "pending": sum(1 for r in self.store.all() if r.get("status") == "watching")}

    def handle(self, req: dict) -> dict:
        cmd = req.get("cmd")
        try:
            if cmd == "ping":
                return {"ok": True, "version": VERSION}
            if cmd == "status":
                return self.status()
            if cmd == "check":
                return {"ok": True, "op": validate(req.get("op"), self.store.env)}
            if cmd == "apply":
                return self.store.apply(req.get("op"), req.get("timer", DEFAULT_TIMER))
            if cmd == "keep":
                return self.store.keep(str(req.get("id")))
            if cmd == "undo":
                return self.store.undo(str(req.get("id")), reason=str(req.get("reason") or "asked")[:100])
            if cmd == "list":
                return {"ok": True, "changes": [{k: r.get(k) for k in ("id", "at", "status", "text")}
                                                for r in self.store.all()[-50:]]}
            return {"ok": False, "error": f"unknown cmd {cmd!r}"}
        except Refused as e:
            return {"ok": False, "refused": True, "error": str(e)}
        except Exception as e:   # never take the daemon down
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    def _peer_uid(self, conn) -> int:
        creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        return struct.unpack("3i", creds)[1]

    def _serve(self, conn):
        with conn:
            conn.settimeout(30)
            if self._peer_uid(conn) != self.uid:
                conn.sendall(b'{"ok": false, "error": "not allowed"}\n')
                return
            buf = b""
            while len(buf) < MAX_REQUEST:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    try:
                        req = json.loads(line)
                    except ValueError:
                        resp = {"ok": False, "error": "bad json"}
                    else:
                        resp = self.handle(req if isinstance(req, dict) else {})
                    conn.sendall((json.dumps(resp) + "\n").encode())

    def serve_forever(self, stop: threading.Event | None = None):
        try:
            os.unlink(self.sock_path)
        except FileNotFoundError:
            pass
        os.makedirs(os.path.dirname(self.sock_path), exist_ok=True)
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(self.sock_path)
        os.chmod(self.sock_path, 0o666)   # anyone may connect; only the allowed uid is served (SO_PEERCRED)
        s.listen(8)
        s.settimeout(1.0)

        def reaper():
            while not (stop and stop.is_set()):
                try:
                    for cid in self.store.expire():
                        print(f"rootd: reverted {cid} (not confirmed in time)", flush=True)
                except Exception as e:
                    print(f"rootd: reaper: {e}", flush=True)
                time.sleep(5)
        threading.Thread(target=reaper, daemon=True).start()
        while not (stop and stop.is_set()):
            try:
                conn, _ = s.accept()
            except socket.timeout:
                continue
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()
        s.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--uid", type=int, required=True, help="the only user allowed to ask")
    ap.add_argument("--socket", default="/run/demascas-rootd.sock")
    ap.add_argument("--state", default="/var/lib/demascas/rootd")
    a = ap.parse_args()
    store = Store(Env(state=a.state))
    for cid in store.expire():     # changes left pending by a crash or reboot
        print(f"rootd: reverted {cid} left over from before", flush=True)
    print(f"rootd {VERSION}: serving uid {a.uid} on {a.socket}", flush=True)
    Server(a.socket, a.uid, store).serve_forever()


if __name__ == "__main__":
    main()
