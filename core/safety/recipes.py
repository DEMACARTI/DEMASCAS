"""
How to undo a command, worked out BEFORE it runs — by code, never by the model.

prepare(command, sh) → Recipe:
  undo        bash lines that restore today's state (run newest first)
  run         the command to actually run (`rm` becomes a move into the change folder)
  backups     [(path, needs_root)] copied before running; restored by undo
  scope       which vitals to watch (network, audio, display, …)
  reversible  False → "I can't undo this one"
  snapshot    True → a Timeshift snapshot first (big root changes)
  root        any part needs sudo
  why_not     why it isn't reversible

`sh(cmd) → (code, output)` runs read-only commands to capture the current state
(injected so the checks can use recorded output).
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from dataclasses import dataclass, field

EVERYTHING = {"network", "dns", "audio_out", "audio_in", "bluetooth", "display", "session", "input",
              "disk", "units", "ollama", "demascas"}
BASE_SCOPE = {"session", "units", "disk"}


@dataclass
class Recipe:
    run: str
    undo: list[str] = field(default_factory=list)
    backups: list[tuple[str, bool]] = field(default_factory=list)
    created: list[tuple[str, bool]] = field(default_factory=list)  # paths that didn't exist (undo moves them away)
    moves: list[tuple[str, str, bool]] = field(default_factory=list)  # rm → (src, dest, root)
    scope: set[str] = field(default_factory=lambda: set(BASE_SCOPE))
    reversible: bool = True
    snapshot: bool = False
    root: bool = False
    why_not: str = ""
    protected: str = ""
    packages: dict = field(default_factory=dict)
    note: str = ""


def default_sh(cmd: str, timeout: float = 10) -> tuple[int, str]:
    try:
        from core.utils import system_env
        p = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, errors="replace", env=system_env({"LC_ALL": "C"}))
        return p.returncode, (p.stdout + p.stderr).strip()
    except subprocess.TimeoutExpired:
        return 124, ""


q = shlex.quote


def split_segments(command: str) -> list[str]:
    """'a && b; c' → ['a', 'b', 'c'] (pipes stay inside a segment)."""
    parts, cur, quote = [], "", ""
    i = 0
    while i < len(command):
        ch = command[i]
        if quote:
            cur += ch
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
            cur += ch
        elif command.startswith("&&", i) or command.startswith("||", i):
            parts.append(cur)
            cur = ""
            i += 1
        elif ch == ";":
            parts.append(cur)
            cur = ""
        else:
            cur += ch
        i += 1
    parts.append(cur)
    return [p.strip() for p in parts if p.strip()]


def _words(seg: str) -> list[str]:
    try:
        return shlex.split(seg)
    except ValueError:
        return seg.split()


# ══════════════════════════════════════════════════════════════════════
# Protected things — refused even with approval
# ══════════════════════════════════════════════════════════════════════

PROTECTED_UNITS = {"NetworkManager", "gdm", "gdm3", "gnome-shell", "dbus", "dbus-broker", "systemd-logind",
                   "pipewire", "pipewire-pulse", "wireplumber", "ollama", "systemd-journald", "polkit",
                   "user@1000", "display-manager", "accounts-daemon", "systemd-resolved"}
PROTECTED_PROCS = {"gnome-shell", "Xwayland", "pipewire", "wireplumber", "dbus-daemon", "dbus-broker", "systemd",
                   "gdm", "gdm3", "NetworkManager", "ollama", "demascas_daemon", "gnome-session-binary", "init"}
PROTECTED_PACKAGES = {"ubuntu-desktop", "ubuntu-desktop-minimal", "gnome-shell", "gdm3", "network-manager",
                      "pipewire", "pipewire-bin", "pipewire-pulse", "wireplumber", "sudo", "systemd", "systemd-sysv",
                      "libc6", "bash", "coreutils", "dpkg", "apt", "login", "passwd", "mutter", "gnome-session",
                      "python3", "init", "ollama"}
_PROTECTED_PATHS = re.compile(r"^/etc/(sudoers(\.d)?|pam\.d)(/|$)")


def _protected_paths() -> list[str]:
    from core.doctor import ROOT
    home = os.path.expanduser("~")
    return [os.path.realpath(p) for p in (ROOT, os.path.join(home, ".demascas"),
                                          os.path.join(os.path.dirname(ROOT), "venv"))]


def path_protected(path: str) -> str:
    p = os.path.realpath(os.path.expanduser(path))
    if _PROTECTED_PATHS.match(p):
        return f"{p} controls who can use sudo and log in"
    for prot in _protected_paths():
        if p == prot or p.startswith(prot + os.sep):
            return f"{p} is part of DEMASCAS itself"
    if p in ("/", os.path.expanduser("~"), "/home", "/etc", "/usr", "/boot", "/var"):
        return f"{p} is a whole system folder"
    return ""


# ══════════════════════════════════════════════════════════════════════
# Recipes
# ══════════════════════════════════════════════════════════════════════

def _display_schema(schema: str) -> bool:
    return bool(re.match(r"org\.gnome\.(desktop\.(interface|peripherals|wm|a11y|input-sources|screensaver|session)|"
                         r"mutter|settings-daemon\.plugins\.(power|color|xsettings|media-keys))", schema))


def _gsettings(w, r: Recipe, sh) -> None:
    # gsettings set SCHEMA[:PATH] KEY VALUE
    if len(w) < 5:
        r.reversible, r.why_not = False, "incomplete gsettings command"
        return
    schema, key = w[2], w[3]
    code, old = sh(f"gsettings get {q(schema)} {q(key)}")
    if code != 0:
        r.reversible, r.why_not = False, f"couldn't read the current value of {schema} {key}"
        return
    r.undo.append(f"gsettings set {q(schema)} {q(key)} {q(old.strip())}")
    r.scope |= {"display", "input"} if _display_schema(schema) else set()
    if "sound" in schema:
        r.scope |= {"audio_out"}


def _dconf(w, r: Recipe, sh) -> None:
    if len(w) < 4:
        r.reversible, r.why_not = False, "incomplete dconf command"
        return
    key = w[2]
    code, old = sh(f"dconf read {q(key)}")
    r.undo.append(f"dconf write {q(key)} {q(old.strip())}" if old.strip() else f"dconf reset {q(key)}")
    r.scope |= {"display", "input"}


def _node_id(sh, target: str) -> str:
    code, out = sh(f"wpctl inspect {q(target)}")
    m = re.search(r"^id (\d+)", out, re.M)
    return m.group(1) if m else ""


def _wpctl(w, r: Recipe, sh) -> None:
    sub = w[1] if len(w) > 1 else ""
    r.scope |= {"audio_out", "audio_in"}
    if sub == "set-default" and len(w) >= 3:
        code, out = sh(f"wpctl inspect {q(w[2])}")
        kind = "SOURCE" if 'media.class = "Audio/Source' in out else "SINK"
        old = _node_id(sh, f"@DEFAULT_AUDIO_{kind}@")
        if not old:
            r.reversible, r.why_not = False, "couldn't read the current default audio device"
            return
        r.undo.append(f"wpctl set-default {old}")
    elif sub in ("set-volume", "set-mute") and len(w) >= 3:
        target = w[2]
        code, out = sh(f"wpctl get-volume {q(target)}")
        m = re.search(r"Volume: ([\d.]+)", out)
        if not m:
            r.reversible, r.why_not = False, f"couldn't read the volume of {target}"
            return
        muted = "MUTED" in out
        if sub == "set-volume":
            r.undo.append(f"wpctl set-volume {q(target)} {m.group(1)}")
        r.undo.append(f"wpctl set-mute {q(target)} {1 if muted else 0}")
    elif sub == "set-profile" and len(w) >= 4:
        code, out = sh(f"pw-dump {q(w[2])}")
        m = re.search(r'"Profile"\s*:\s*\[\s*\{[^}]*?"index"\s*:\s*(\d+)', out, re.S)
        if not m:
            r.reversible, r.why_not = False, "couldn't read the current audio profile"
            return
        r.undo.append(f"wpctl set-profile {q(w[2])} {m.group(1)}")
    elif sub in ("status", "inspect", "get-volume"):
        pass
    else:
        r.reversible, r.why_not = False, f"I don't know how to undo wpctl {sub}"


def _systemctl(w, r: Recipe, sh, root: bool) -> None:
    user = "--user" in w
    args = [a for a in w[1:] if not a.startswith("-")]
    if not args:
        return
    verb, units = args[0], args[1:]
    flag = "--user " if user else ""
    pre = "" if user else "sudo "
    r.scope |= EVERYTHING
    for u in units:
        base = re.sub(r"\.(service|socket|timer|target)$", "", u)
        if base in PROTECTED_UNITS and verb in ("stop", "disable", "mask", "kill"):
            r.protected = f"stopping {u} would take down part of your desktop (sound, network, login or DEMASCAS)"
            return
    if verb in ("restart", "reload", "try-restart", "reload-or-restart", "daemon-reload", "reset-failed", "status",
                "is-active", "is-enabled", "show", "cat", "list-units"):
        return  # nothing to put back; the vitals catch a restart that broke something
    for u in units:
        _, active = sh(f"systemctl {flag}is-active {q(u)}")
        _, enabled = sh(f"systemctl {flag}is-enabled {q(u)}")
        active, enabled = active.strip(), enabled.strip()
        if verb == "start" and active != "active":
            r.undo.append(f"{pre}systemctl {flag}stop {q(u)}")
        elif verb == "stop" and active == "active":
            r.undo.append(f"{pre}systemctl {flag}start {q(u)}")
        elif verb == "enable":
            if enabled not in ("enabled", "static", "alias"):
                r.undo.append(f"{pre}systemctl {flag}disable {q(u)}")
            if "--now" in w and active != "active":
                r.undo.append(f"{pre}systemctl {flag}stop {q(u)}")
        elif verb == "disable":
            if enabled == "enabled":
                r.undo.append(f"{pre}systemctl {flag}enable {q(u)}")
            if "--now" in w and active == "active":
                r.undo.append(f"{pre}systemctl {flag}start {q(u)}")
        elif verb == "mask" and enabled != "masked":
            r.undo.append(f"{pre}systemctl {flag}unmask {q(u)}")
        elif verb == "unmask" and enabled == "masked":
            r.undo.append(f"{pre}systemctl {flag}mask {q(u)}")
        elif verb not in ("start", "stop", "enable", "disable", "mask", "unmask"):
            r.reversible, r.why_not = False, f"I don't know how to undo systemctl {verb}"


def _nmcli(w, r: Recipe, sh, root: bool) -> None:
    r.scope |= {"network", "dns"}
    args = [a for a in w[1:] if not a.startswith("-")]
    if args[:2] == ["radio", "wifi"] or args[:2] == ["radio", "all"]:
        _, old = sh("nmcli radio wifi")
        r.undo.append(f"nmcli radio {args[1]} {'on' if 'enabled' in old else 'off'}")
        return
    obj = args[0] if args else ""
    if obj in ("connection", "con", "c") and len(args) >= 3:
        verb, name = args[1], args[-1] if args[1] in ("up", "down") else args[2]
        if args[1] in ("up", "down") and len(args) >= 3 and args[2] == "id":
            name = args[3] if len(args) > 3 else name
        _, active = sh("nmcli -t -f NAME connection show --active")
        actives = [a for a in active.splitlines() if a]
        if verb == "up":
            if name not in actives:
                r.undo.append(f"nmcli connection down {q(name)}")
            r.undo += [f"nmcli connection up {q(a)}" for a in actives if a != name and a != "lo"]
        elif verb == "down":
            if name in actives:
                r.undo.append(f"nmcli connection up {q(name)}")
        elif verb in ("modify", "mod", "m"):
            props = args[3:]
            pairs = [(props[i].lstrip("+-"), props[i + 1]) for i in range(0, len(props) - 1, 2)]
            if not pairs:
                r.reversible, r.why_not = False, "no properties in nmcli connection modify"
                return
            keys = ",".join(p for p, _ in pairs)
            code, out = sh(f"nmcli -g {q(keys)} connection show {q(name)}")
            olds = out.splitlines()
            if code != 0 or len(olds) != len(pairs):
                r.reversible, r.why_not = False, f"couldn't read the current settings of {name}"
                return
            restore = " ".join(f"{q(p)} {q(o.replace(chr(92) + ':', ':'))}" for (p, _), o in zip(pairs, olds))
            r.undo.append(f"{'sudo ' if root else ''}nmcli connection modify {q(name)} {restore}")
        else:
            r.reversible, r.why_not = False, f"I don't know how to undo nmcli connection {verb}"
    elif obj in ("device", "dev", "d") and len(args) >= 3 and args[1] in ("connect", "disconnect"):
        r.undo.append(f"nmcli device {'disconnect' if args[1] == 'connect' else 'connect'} {q(args[2])}")
    elif obj in ("general", "g") or (args[:1] == ["radio"] and len(args) == 1):
        pass
    else:
        r.reversible, r.why_not = False, f"I don't know how to undo nmcli {' '.join(args[:2])}"


def _bluetoothctl(w, r: Recipe, sh) -> None:
    r.scope |= {"bluetooth", "audio_out", "audio_in"}
    args = w[1:]
    if args[:1] == ["power"] and len(args) >= 2:
        _, show = sh("bluetoothctl show")
        r.undo.append(f"bluetoothctl power {'on' if 'Powered: yes' in show else 'off'}")
    elif args[:1] in (["connect"], ["disconnect"]) and len(args) >= 2:
        _, info = sh(f"bluetoothctl info {q(args[1])}")
        was = "Connected: yes" in info
        if args[0] == "connect" and not was:
            r.undo.append(f"bluetoothctl disconnect {q(args[1])}")
        elif args[0] == "disconnect" and was:
            r.undo.append(f"bluetoothctl connect {q(args[1])}")
    elif args[:1] in (["show"], ["devices"], ["info"], ["list"]):
        pass
    else:
        r.reversible, r.why_not = False, f"I don't know how to undo bluetoothctl {' '.join(args[:1])}"


# ── Files ──

def _mask_quotes(seg: str) -> str:
    """The command with its quoted parts blanked out (same length) — a `|` or `>` inside a quoted sed script
    (`sed -i 's|old|new|g' FILE`) is not a pipe or a redirection."""
    return re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", lambda m: "_" * len(m.group(0)), seg)


def _pipe_stages(seg: str) -> list[str]:
    masked = _mask_quotes(seg)
    cuts = [i for i, c in enumerate(masked) if c == "|"]
    out, start = [], 0
    for i in cuts:
        out.append(seg[start:i])
        start = i + 1
    out.append(seg[start:])
    return out


def _file_targets(seg: str, w: list[str]) -> list[str]:
    """Paths a command writes to (redirections, and `… | tee FILE` in a pipeline)."""
    out = []
    masked = _mask_quotes(seg)
    for m in re.finditer(r"(?<![0-9&])>>?\s*([^\s|;&<>]+)", masked):
        out.append(seg[m.start(1):m.end(1)])
    stages = _pipe_stages(seg)
    for stage in stages[1:]:
        sw = _words(stage)
        while sw and sw[0] == "sudo":
            sw = sw[1:]
        if sw and os.path.basename(sw[0]) == "tee":
            out += [a for a in sw[1:] if not a.startswith("-")]
    w = _words(stages[0]) if len(stages) > 1 else w
    while w and w[0] == "sudo":
        w = w[1:]
    prog = os.path.basename(w[0]) if w else ""
    plain = [a for a in w[1:] if not a.startswith("-")]
    if prog == "sed" and any(a.startswith("-i") or a == "--in-place" for a in w):
        # sed -i 's/a/b/' FILE… : everything after the script
        rest = [a for a in w[1:] if not a.startswith("-")]
        out += rest[1:] if not any(a in ("-e", "-f") for a in w) else rest
    elif prog == "tee":
        out += plain
    elif prog in ("cp", "install", "rsync") and len(plain) >= 2:
        dest = plain[-1]
        if os.path.isdir(os.path.expanduser(dest)):
            out += [os.path.join(dest, os.path.basename(s.rstrip("/"))) for s in plain[:-1]]
        else:
            out.append(dest)
    elif prog == "mv" and len(plain) >= 2:
        dest = plain[-1]
        out += plain[:-1]
        out += [os.path.join(dest, os.path.basename(s.rstrip("/"))) for s in plain[:-1]] \
            if os.path.isdir(os.path.expanduser(dest)) else [dest]
    elif prog in ("chmod", "chown", "chgrp") and len(plain) >= 2:
        out += plain[1:]
    elif prog == "ln" and len(plain) >= 2:
        out.append(plain[-1])
    elif prog in ("touch", "truncate"):
        out += [a for a in plain if not re.fullmatch(r"\d+[KMG]?", a)]
    elif prog == "mkdir":
        out += plain
    return [os.path.expanduser(p) for p in out if p and not p.startswith("/dev/")]


MAX_BACKUP = 300 << 20


def _du(path: str) -> int:
    total = 0
    if os.path.isfile(path):
        return os.path.getsize(path)
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
            if total > MAX_BACKUP:
                return total
    return total


def _files(seg: str, w: list[str], r: Recipe, root: bool) -> bool:
    targets = _file_targets(seg, w)
    if not targets:
        return False
    ww = list(w)
    while ww and ww[0] == "sudo":
        ww = ww[1:]
    prog = os.path.basename(ww[0]) if ww else ""
    for t in targets:
        why = path_protected(t)
        if why:
            r.protected = f"it would change {why}"
            return True
        if prog in ("chmod", "chown", "chgrp") and os.path.lexists(t):
            # only the permission bits / owner change: the undo puts them back — no copy of the file needed
            # (copying a 1 GB AppImage first made `chmod +x` "can't be undone")
            try:
                st = os.lstat(t)
                r.undo.append(f"chmod {st.st_mode & 0o7777:o} {q(t)}" if prog == "chmod"
                              else f"chown {st.st_uid}:{st.st_gid} {q(t)}")
                if t.startswith(("/etc/", "/boot", "/usr")) or root:
                    r.scope |= EVERYTHING
                    r.root = r.root or root
                continue
            except OSError:
                pass
        if t.startswith("/etc/") or t.startswith("/boot") or t.startswith("/usr") or root:
            r.scope |= EVERYTHING
            r.root = r.root or root
        if t.startswith("/boot") or re.match(r"/etc/(default/grub|fstab|modprobe\.d|crypttab|initramfs)", t):
            r.snapshot = True
        if os.path.lexists(t):
            if _du(t) > MAX_BACKUP:
                r.reversible, r.why_not = False, f"{t} is too big to back up first"
            r.backups.append((t, root))
        else:
            r.created.append((t, root))
    return True


def _rm(seg: str, w: list[str], r: Recipe, root: bool, change_files: str) -> str:
    """rm never deletes: the paths move into the change folder, and undo moves them back."""
    paths = [os.path.expanduser(a) for a in w[1:] if not a.startswith("-")]
    if not paths:
        return seg
    moves = []
    for i, p in enumerate(paths):
        why = path_protected(p)
        if why:
            r.protected = f"it would remove {why}"
            return seg
        if not os.path.lexists(p) and not root:
            continue
        dest = os.path.join(change_files, "removed", f"{i}_{os.path.basename(p.rstrip('/')) or 'root'}")
        moves.append((p, dest, root))
        if p.startswith(("/etc", "/usr", "/boot", "/var")):
            r.scope |= EVERYTHING
    r.moves += moves
    r.root = r.root or root
    if not moves:
        return "true"
    return " && ".join(f"mkdir -p {q(os.path.dirname(d))} && mv -- {q(s)} {q(d)}" for s, d, _ in moves)


# ── Packages ──

def apt_simulation(out: str) -> dict:
    """apt-get -s output → {"install": {pkg: ver}, "remove": {pkg: ver}, "upgrade": {pkg: (old, new)}}."""
    res = {"install": {}, "remove": {}, "upgrade": {}}
    for line in out.splitlines():
        m = re.match(r"Inst (\S+) \[([^\]]+)\] \(([^ )]+)", line)
        if m:
            res["upgrade"][m.group(1)] = (m.group(2), m.group(3))
            continue
        m = re.match(r"Inst (\S+) \(([^ )]+)", line)
        if m:
            res["install"][m.group(1)] = m.group(2)
            continue
        m = re.match(r"(?:Remv|Purg) (\S+)(?: \[([^\]]+)\])?", line)
        if m:
            res["remove"][m.group(1)] = m.group(2) or ""
    return res


def _apt(w: list[str], r: Recipe, sh) -> None:
    prog_i = next((i for i, a in enumerate(w) if os.path.basename(a) in ("apt", "apt-get", "aptitude")), 0)
    args = [a for a in w[prog_i + 1:] if not a.startswith("-")]
    if not args:
        return
    verb, pkgs = args[0], args[1:]
    r.root = True
    r.scope |= EVERYTHING
    if verb in ("update", "list", "show", "search", "policy", "clean", "autoclean"):
        return
    if verb in ("upgrade", "full-upgrade", "dist-upgrade"):
        r.snapshot = True
    sim_verb = {"autoremove": "autoremove", "upgrade": "upgrade", "full-upgrade": "dist-upgrade",
                "dist-upgrade": "dist-upgrade", "install": "install", "reinstall": "install --reinstall",
                "remove": "remove", "purge": "purge"}.get(verb)
    if not sim_verb:
        r.reversible, r.why_not, r.snapshot = False, f"I don't know how to undo apt {verb}", True
        return
    code, out = sh(f"apt-get -s {sim_verb} {' '.join(q(p) for p in pkgs)}")
    sim = apt_simulation(out)
    r.packages = sim
    kernel = sh("uname -r")[1].strip()
    hit = [p for p in sim["remove"] if p.split(":")[0] in PROTECTED_PACKAGES or p == f"linux-image-{kernel}"]
    if hit:
        r.protected = f"it would remove {', '.join(hit[:3])}, which your desktop or system needs"
        return
    if any(p.startswith(("linux-image", "linux-headers", "linux-modules", "nvidia-", "grub", "shim", "firmware"))
           for p in list(sim["install"]) + list(sim["remove"]) + list(sim["upgrade"])):
        r.snapshot = True
    if verb == "purge" or sim["upgrade"] and verb in ("install",) and len(sim["upgrade"]) > 5:
        r.snapshot = True
    if sim["install"]:
        r.undo.append("sudo apt-get remove -y " + " ".join(q(p) for p in sim["install"]))
    if sim["remove"]:
        olds = " ".join(q(f"{p}={v}") if v else q(p) for p, v in sim["remove"].items())
        r.undo.append(f"sudo apt-get install -y --allow-downgrades {olds}")
    if sim["upgrade"] and not r.snapshot:
        downs = " ".join(q(f"{p}={old}") for p, (old, _) in sim["upgrade"].items())
        r.undo.append(f"sudo apt-get install -y --allow-downgrades {downs}")
    if r.snapshot:
        r.note = "a Timeshift snapshot is the way back"


def _snap(w, r: Recipe, sh) -> None:
    args = [a for a in w[1:] if not a.startswith("-")]
    if not args:
        return
    r.root = True
    verb, pkgs = args[0], args[1:]
    if verb == "install":
        for p in pkgs:
            if sh(f"snap list {q(p)}")[0] != 0:
                r.undo.append(f"sudo snap remove {q(p)}")
    elif verb == "refresh":
        r.undo += [f"sudo snap revert {q(p)}" for p in pkgs] or []
        if not pkgs:
            r.snapshot = True
    elif verb == "remove":
        r.undo += [f"sudo snap install {q(p)}" for p in pkgs]
        r.note = "the app comes back; snap keeps its data in an automatic snapshot (snap saved)"
    elif verb not in ("list", "info", "find", "version"):
        r.reversible, r.why_not = False, f"I don't know how to undo snap {verb}"


def _flatpak(w, r: Recipe, sh) -> None:
    args = [a for a in w[1:] if not a.startswith("-")]
    if not args:
        return
    verb, pkgs = args[0], args[1:]
    if verb == "install":
        r.undo += [f"flatpak uninstall -y {q(p)}" for p in pkgs if sh(f"flatpak info {q(p)}")[0] != 0]
    elif verb in ("uninstall", "remove"):
        r.undo += [f"flatpak install -y {q(p)}" for p in pkgs]
    elif verb == "update":
        r.reversible, r.why_not = False, "flatpak updates can't be rolled back one by one"
    elif verb not in ("list", "info", "search"):
        r.reversible, r.why_not = False, f"I don't know how to undo flatpak {verb}"


def _pip(w, r: Recipe, sh) -> None:
    args = [a for a in w[1:] if not a.startswith("-")]
    if not args or args[0] not in ("install", "uninstall"):
        if args and args[0] not in ("list", "show", "freeze"):
            r.reversible, r.why_not = False, f"I don't know how to undo pip {args[0]}"
        return
    _, freeze = sh(f"{q(w[0])} freeze")
    before = dict(l.split("==", 1) for l in freeze.splitlines() if "==" in l)
    if args[0] == "install":
        news = [p for p in args[1:] if re.split(r"[=<>!~\[]", p)[0] not in before]
        olds = [f"{p}=={before[re.split(r'[=<>!~[]', p)[0]]}" for p in args[1:] if re.split(r"[=<>!~\[]", p)[0] in before]
        if news:
            r.undo.append(f"{q(w[0])} uninstall -y " + " ".join(q(re.split(r'[=<>!~[]', p)[0]) for p in news))
        if olds:
            r.undo.append(f"{q(w[0])} install " + " ".join(q(o) for o in olds))
    else:
        r.undo.append(f"{q(w[0])} install " + " ".join(q(f"{p}=={before[p]}") for p in args[1:] if p in before))


def _kill(w, r: Recipe) -> None:
    names = [a for a in w[1:] if not a.startswith("-")]
    for n in names:
        if n in PROTECTED_PROCS:
            r.protected = f"killing {n} would take down part of your desktop or DEMASCAS"
            return
    r.reversible, r.why_not = False, "a stopped program's unsaved work can't be brought back"


_BIG_ROOT = re.compile(r"^(update-grub|grub-install|update-initramfs|dpkg-reconfigure|ubuntu-drivers|"
                       r"dkms|mkinitramfs|efibootmgr|fwupdmgr)$")


def prepare(command: str, sh=default_sh, change_files: str = "/tmp/demascas-change") -> Recipe:
    """The undo plan for a changing command (call before running it)."""
    r = Recipe(run=command)
    try:   # a driver DEMASCAS patched and built itself: its install has an exact undo (core/doctor/kernel.py)
        from core.doctor.kernel import driver_undo_for
        undo = driver_undo_for(command)
    except Exception:
        undo = None
    if undo:
        r.root, r.undo, r.note = True, [undo], "a patched driver (DKMS); undo removes it and restores the stock driver"
        r.scope |= EVERYTHING
        return r
    run_parts = []
    for seg in split_segments(command):
        w = _words(seg)
        root = False
        while w and w[0] in ("sudo", "env", "nice", "ionice", "command") or (w and "=" in w[0] and not w[0].startswith("-")):
            if w[0] == "sudo":
                root = True
                w = w[1:]
                while w and w[0].startswith("-"):
                    w = w[1:]
            else:
                w = w[1:]
        if re.search(r"\|\s*sudo\b", seg):
            root = True  # cat x | sudo tee /etc/…
        r.root = r.root or root
        prog = os.path.basename(w[0]) if w else ""
        out_seg = seg
        if prog == "demascas" or seg.startswith("demascas:"):
            r.scope |= {"demascas", "audio_out"}
        elif prog == "gsettings" and len(w) > 1 and w[1] in ("set", "reset"):
            if w[1] == "reset" and len(w) >= 4:
                code, old = sh(f"gsettings get {q(w[2])} {q(w[3])}")
                r.undo.append(f"gsettings set {q(w[2])} {q(w[3])} {q(old.strip())}")
            else:
                _gsettings(w, r, sh)
        elif prog == "dconf" and len(w) > 1 and w[1] in ("write", "reset"):
            _dconf(w, r, sh)
        elif prog == "wpctl":
            _wpctl(w, r, sh)
        elif prog == "postconf" and len(w) > 2 and w[1] == "-e":
            # postconf -e key=value …: the undo sets each key back to the value it has now
            for kv in w[2:]:
                key = kv.split("=", 1)[0].strip()
                if not re.fullmatch(r"[a-z_0-9]+", key):
                    r.reversible, r.why_not = False, f"unusual postconf setting {kv!r}"
                    break
                code, old = sh(f"postconf -h {q(key)}")
                if code != 0:
                    r.reversible, r.why_not = False, f"couldn't read postfix's {key}"
                    break
                r.undo.append(f"postconf -e {q(key + '=' + old.strip())}")
            if r.reversible:
                r.undo.append("systemctl restart postfix")   # e.g. inet_interfaces only applies on a restart
            r.root = True
        elif prog == "systemctl":
            _systemctl(w, r, sh, root)
        elif prog == "nmcli":
            _nmcli(w, r, sh, root)
        elif prog == "bluetoothctl":
            _bluetoothctl(w, r, sh)
        elif prog in ("apt", "apt-get", "aptitude"):
            _apt(w, r, sh)
        elif prog == "dpkg" and any(a in ("-i", "--install", "-r", "-P", "--remove", "--purge") for a in w):
            r.root, r.snapshot = True, True
            r.scope |= EVERYTHING
        elif prog == "snap":
            _snap(w, r, sh)
        elif prog == "flatpak":
            _flatpak(w, r, sh)
        elif prog in ("pip", "pip3") or re.fullmatch(r".*/pip3?", w[0] if w else ""):
            _pip(w, r, sh)
        elif prog in ("kill", "pkill", "killall"):
            _kill(w, r)
        elif prog in ("rm", "rmdir", "unlink"):
            out_seg = ("sudo " if root else "") + _rm(seg, w, r, root, change_files) if prog != "rmdir" else seg
            if prog == "rmdir":
                r.undo += [f"mkdir -p {q(os.path.expanduser(p))}" for p in w[1:] if not p.startswith("-")]
        elif _BIG_ROOT.match(prog):
            r.root, r.snapshot = True, True
            r.scope |= EVERYTHING
        elif _files(seg, w, r, root):
            pass
        elif prog in ("echo", "true", "false", "test", "[", "printf", "sleep", "cd", "export", ":", "cat", "grep",
                      "head", "tail", "ls"):
            pass  # only look (or print); a redirection/tee in them was handled by _files above
        else:
            r.reversible = False
            r.why_not = r.why_not or f"I don't know what '{prog}' changes, so I can't undo it"
        if r.protected:
            return r
        run_parts.append(out_seg)
    # redirections/files written by any segment were collected above; keep the original joiners
    if any(p != s for p, s in zip(run_parts, split_segments(command))):
        r.run = " && ".join(run_parts)
    if r.snapshot and not r.root:
        r.root = True
    return r
