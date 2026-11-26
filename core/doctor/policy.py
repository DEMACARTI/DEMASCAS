"""
DEMASCAS — core/doctor/policy.py
One table that decides what a fix may do without asking. Used by the troubleshooter, the Doctor and the
device checks; the model's opinion never enters into it.

  noop        only looks (read-only) — nothing to run as a fix
  refused     never: destructive, protected, a template the model didn't fill in, a made-up unit
  auto        reversible, user-level (restart a user service, select an audio device, a gsettings value…)
  auto_root   a root change demascas-rootd can make, validate and undo (a module option, a udev rule,
              a sysctl, restarting a system service…) — only with rootd running, a Timeshift snapshot from
              the last 7 days, and `config.json → doctor.autonomy` = "auto_root" (the default)
  ask         everything else that changes the system (packages, files, firmware…): one approval
  ask_reboot  needs a reboot to take effect (kernel command line, initramfs, a new kernel, MOK, firmware
              flashing) — prepared fully, then a one-boot test (core/doctor/kernel.py)
  manual      something only a person can do
"""

from __future__ import annotations

import json
import os
import re
import shlex
import time
from dataclasses import dataclass, field

from actuators.shell import _refusal, classify_command
from core.doctor import selfcheck

KINDS = ("noop", "refused", "auto", "auto_root", "ask", "ask_reboot", "manual")
SNAPSHOT_MAX_DAYS = 7

# reversible, user-level, single commands (moved here from investigate.py)
AUTO = [
    re.compile(r"systemctl --user (restart|start|reload) [\w@.\-]+(\.service)?"),
    re.compile(r"wpctl set-default \d+"),
    re.compile(r"wpctl set-profile \d+ \d+"),
    re.compile(r"wpctl set-volume (@DEFAULT_AUDIO_(SINK|SOURCE)@|\d+) (0?\.\d+|1(\.0)?|\d{1,3}%)"),
    re.compile(r"wpctl set-mute (@DEFAULT_AUDIO_(SINK|SOURCE)@|\d+) 0"),
    re.compile(r"bluetoothctl (connect|disconnect) ([0-9A-F]{2}:){5}[0-9A-F]{2}", re.I),
    re.compile(r"bluetoothctl power on"),
    re.compile(r"gsettings set [\w.\-]+(:[\w/\-]+)? [\w\-]+ \S.*"),
    re.compile(r"nmcli (connection up (id )?\S+|radio wifi on|device connect \S+)"),
    re.compile(r"demascas:(" + "|".join(selfcheck.ACTIONS) + r")"),
]
DAEMON_ACTION = re.compile(r"^demascas:(\w+)$")

REBOOT = re.compile(r"\b(update-grub|grub-mkconfig|grub-reboot|grub-set-default|update-initramfs|mkinitramfs|dracut|"
                    r"kernelstub|mokutil|efibootmgr|fwupdmgr (update|install)|"
                    r"apt(-get)? (-y )?install .*\blinux-(image|headers|modules|generic|lowlatency|oem)\S*)\b")


@dataclass
class Decision:
    kind: str
    op: dict | None = None
    why: str = ""
    extra: dict = field(default_factory=dict)


# ── turning a root command into a rootd operation ─────────────────────

_SUDO = r"(?:sudo\s+(?:-n\s+)?)?"


def to_op(cmd: str) -> dict | None:
    """The rootd operation a (sudo) command amounts to, or None when it isn't one rootd does."""
    c = " ".join(cmd.strip().split())
    m = re.fullmatch(_SUDO + r"modprobe -r ([\w-]+)", c)
    if m:
        return {"op": "module", "action": "unload", "name": m.group(1)}
    m = re.fullmatch(_SUDO + r"modprobe ([\w-]+)((?: [a-z0-9_]+=[\w.,:-]+)*)", c)
    if m:
        return {"op": "module", "action": "load", "name": m.group(1), "options": m.group(2).strip()}
    m = re.fullmatch(_SUDO + r"systemctl restart ([\w@.\-]+)", c)
    if m:
        return {"op": "restart_unit", "unit": m.group(1)}
    m = re.fullmatch(_SUDO + r"rfkill (block|unblock) (\w+)", c)
    if m:
        return {"op": "rfkill", "action": m.group(1), "target": m.group(2)}
    m = re.fullmatch(_SUDO + r"sysctl -w ([a-z0-9_.]+)=(\S+)", c)
    if m:
        return {"op": "sysctl", "key": m.group(1), "value": m.group(2)}
    m = re.fullmatch(r"echo (?:-n )?['\"]?([\w.,:+-]+)['\"]? \| " + _SUDO + r"tee (/sys/\S+)(?: >/dev/null)?", c)
    if m:
        return {"op": "write_sysfs", "path": m.group(2), "value": m.group(1)}
    m = re.fullmatch(_SUDO + r"(?:sh|bash) -c ['\"]echo (?:-n )?([\w.,:+-]+) > (/sys/\S+?)['\"]", c)
    if m:
        return {"op": "write_sysfs", "path": m.group(2), "value": m.group(1)}
    m = re.fullmatch(_SUDO + r"udevadm trigger(?: --action=\w+)? --subsystem-match=([\w-]+)", c)
    if m:
        return {"op": "udev_trigger", "subsystem": m.group(1)}
    return None


# ── is safe-root autonomy available right now? ────────────────────────

_ready = {"at": 0.0, "ok": False, "why": ""}


def autonomy() -> str:
    """config.json → doctor.autonomy: "auto_root" (default, your choice) | "auto" | "ask"."""
    try:
        from core.utils import data_dir
        with open(os.path.join(data_dir(), "config.json")) as f:
            v = json.load(f).get("doctor", {}).get("autonomy")
        if v in ("auto_root", "auto", "ask"):
            return v
    except (OSError, ValueError):
        pass
    return "auto_root"


def root_ready(now: float | None = None, status_fn=None) -> tuple[bool, str]:
    """rootd answers and Timeshift has a snapshot from the last week (cached for a minute)."""
    now = now or time.time()
    if status_fn is None and now - _ready["at"] < 60:
        return _ready["ok"], _ready["why"]
    if status_fn is None:
        from core.safety import rootd_client
        status_fn = rootd_client.status
    st = status_fn()
    if not st.get("ok"):
        res = (False, "the root helper isn't installed (sudo ./scripts/install_rootd.sh)")
    elif st.get("snapshot_age_days") is None:
        res = (False, "there's no Timeshift snapshot yet (sudo ./scripts/setup_timeshift.sh)")
    elif st["snapshot_age_days"] > SNAPSHOT_MAX_DAYS:
        res = (False, f"the newest Timeshift snapshot is {st['snapshot_age_days']:.0f} days old")
    else:
        res = (True, "")
    _ready.update(at=now, ok=res[0], why=res[1])
    return res


# ── the decision ──────────────────────────────────────────────────────

def _user_unit_exists(unit: str) -> bool:
    import subprocess
    try:
        return subprocess.run(["systemctl", "--user", "cat", unit], capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def decide(command: str, *, ready=None, unit_exists=_user_unit_exists) -> Decision:
    """What may happen with this fix command. `ready` → (bool, why) overrides the rootd check (tests)."""
    command = (command or "").strip()
    if not command:
        return Decision("noop")
    if re.search(r"<[^<>]{1,40}>", command):
        return Decision("refused", why="a template the model didn't fill in")
    m = DAEMON_ACTION.match(command)
    if m:
        return Decision("auto" if m.group(1) in selfcheck.ACTIONS else "refused")
    if _refusal(command):
        return Decision("refused", why="destructive or protected")
    if REBOOT.search(command):
        return Decision("ask_reboot", why="it needs a reboot to take effect")
    kind = classify_command(command)
    if kind == "read_only":
        return Decision("noop")
    if kind == "not_a_program":
        return Decision("refused", why="not a real program")
    if not re.search(r"[;&|<>`$]", command) and any(p.fullmatch(command) for p in AUTO):
        m = re.fullmatch(r"systemctl --user \w+ ([\w@.\-]+)", command)
        if m and not unit_exists(m.group(1)):
            return Decision("refused", why="a user service that doesn't exist")
        return Decision("auto")
    op = to_op(command)
    if op:
        return decide_op(op, ready=ready, command=command)
    return Decision("ask")


def decide_op(op: dict, *, ready=None, command: str = "", check=None) -> Decision:
    """A typed rootd operation (from to_op, or written by the fix writer)."""
    if check is None:
        from core.safety import rootd_client
        check = rootd_client.check
    level = autonomy()
    ok_root, why = ready() if ready else root_ready()
    if level == "auto_root" and ok_root:
        valid, err = check(op)
        if valid:
            return Decision("auto_root", op=op)
        return Decision("ask", op=op, why=f"the root helper won't do it on its own: {err}")
    return Decision("ask", op=op, why=why if level == "auto_root" else f"autonomy is set to {level}")


def validate_op(op: dict) -> tuple[bool, str]:
    """The root helper's own validators, run here too (so a fix is checked even when rootd isn't
    installed and the change goes through the password path). udev rules also go through `udevadm verify`."""
    import sys
    import tempfile
    here = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "scripts", "rootd")
    if here not in sys.path:
        sys.path.insert(0, here)
    import demascas_rootd as R
    try:
        op = R.validate(op, R.Env())
    except R.Refused as e:
        return False, str(e)
    if op.get("op") == "write_conf" and op.get("kind") == "udev":
        import subprocess
        with tempfile.NamedTemporaryFile("w", suffix=".rules", delete=False) as f:
            f.write(op["content"] + "\n")
        try:
            p = subprocess.run(["udevadm", "verify", "--no-style", f.name], capture_output=True, text=True, timeout=10)
            if p.returncode != 0:
                return False, "udevadm verify: " + (p.stdout + p.stderr).strip()[-300:]
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            os.unlink(f.name)
    return True, ""


def op_as_command(op: dict) -> str:
    """The same change as a sudo command line — for the ask path (rootwrap terminal) when rootd can't."""
    k = op.get("op")
    if k == "write_conf":
        body = op["content"] if op["content"].endswith("\n") else op["content"] + "\n"
        return f"printf %s {shlex.quote(body)} | sudo tee {shlex.quote(op['path'])} >/dev/null"
    if k == "remove_conf":
        return f"sudo rm {shlex.quote(op['path'])}"
    if k == "sysctl":
        return f"sudo sysctl -w {op['key']}={op['value']}"
    if k == "module":
        return {"load": f"sudo modprobe {op['name']} {op.get('options', '')}".strip(),
                "unload": f"sudo modprobe -r {op['name']}",
                "reload": f"sudo modprobe -r {op['name']} && sudo modprobe {op['name']}"}[op["action"]]
    if k == "rfkill":
        return f"sudo rfkill {op['action']} {op['target']}"
    if k == "restart_unit":
        return f"sudo systemctl restart {op['unit']}"
    if k == "write_sysfs":
        return f"echo {shlex.quote(op['value'])} | sudo tee {op['path']}"
    if k == "udev_trigger":
        return f"sudo udevadm trigger --action=change --subsystem-match={op['subsystem']}"
    raise ValueError(f"unknown op {k}")
