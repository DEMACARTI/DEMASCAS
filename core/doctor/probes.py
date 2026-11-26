"""
The troubleshooter's eyes: which part of the system a complaint is about, the
read-only probes that gather evidence for it, and the reproducer — a check that
shows the problem now and must pass once it's fixed.

Every probe goes through `run_probe`, which only runs commands
`actuators.shell.classify_command` calls read-only and never reads private files.
"""

from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import time
from configparser import ConfigParser
from typing import Callable

from actuators.shell import _instead_hint, _trim, classify_command
from core.doctor import ROOT
from core.doctor import selfcheck
from core.utils import system_env

PROBE_TIMEOUT = 15
MAX_ITEM = 1800  # characters of output kept per evidence item

# Files a probe must never read, even with a read-only command
_PRIVATE = re.compile(
    r"\.ssh\b|\.gnupg|\.password-store|keyrings?\b|Cookies|Login Data|Web Data|\.netrc|\.aws\b|"
    r"\.config/gh\b|id_(rsa|ed25519|ecdsa)|\.pem\b|\.key\b|/etc/(shadow|gshadow|sudoers)|browser_profile|"
    r"\.mozilla|BraveSoftware|google-chrome|\.local/share/keyrings|\.git-credentials|\.pgpass|\.docker/config", re.I)


def redact(text: str) -> str:
    from core.observer import redact as _r
    return _r(text)


def probe_refusal(command: str) -> str:
    """Why a probe can't run ('' = it can)."""
    command = (command or "").strip()
    if not command:
        return "empty command"
    if _PRIVATE.search(command):
        return "it would read private files (keys, passwords or browser data)"
    kind = classify_command(command)
    if kind == "not_a_program":
        prog = command.split()[0]
        return f"'{prog}' isn't installed" + _instead_hint(127, f"{prog}: command not found").replace("\n", ". ")
    if kind != "read_only":
        return "it isn't a read-only command (investigating never changes anything)"
    return ""


def run_probe(command: str, timeout: float = PROBE_TIMEOUT) -> tuple[int, str]:
    """Run a read-only command; (exit code, trimmed + redacted output). Raises ValueError if refused."""
    why = probe_refusal(command)
    if why:
        raise ValueError(why)
    try:
        p = subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, errors="replace", cwd=os.path.expanduser("~"),
                           env=system_env({"LC_ALL": "C", "SYSTEMD_PAGER": "", "PAGER": "cat"}))
        code, out = p.returncode, (p.stdout + p.stderr).strip()
    except subprocess.TimeoutExpired:
        return 124, f"(still running after {timeout:.0f} s — stopped)"
    if code == 127:
        out += _instead_hint(code, out)
    return code, redact(_trim(out, head=500, tail=MAX_ITEM - 500))


# ══════════════════════════════════════════════════════════════════════
# Subsystems
# ══════════════════════════════════════════════════════════════════════

# Order matters: DEMASCAS's own parts first ("I can't hear you" is its voice,
# not the speakers), then the most specific hardware words.
_SELF = r"(you|your|yourself|demascas|jarvis)"
SUBSYSTEMS: list[tuple[str, re.Pattern]] = [
    ("self:stt", re.compile(rf"\b(you|demascas)\b.*\b(can'?t|cannot|don'?t|doesn'?t|isn'?t|aren'?t|not|never)\b.*\b(hear|hearing|listen|listening|understand|taking my voice|pick(ing)? up)\b.*\b(me|my)\b|"
                            rf"\b(wake ?word|speech recognition|stt|transcri\w+)\b|\bnot taking my voice\b", re.I)),
    ("self:tts", re.compile(rf"\b(tts|text to speech|your voice|you('re| are) not (speaking|talking|saying)|"
                            rf"(can'?t|cannot|don'?t) hear (you|demascas|your)|you (stopped|stop|don'?t|aren'?t|never) (speak|speaking|talk|talking|say)|"
                            rf"you('re| are)? (silent|mute|muted|quiet)|no (sound|voice) from (you|demascas))\b", re.I)),
    ("self:llm", re.compile(rf"\b{_SELF}\b.*\b(slow|lag|lagging|taking (so|too) long|delay|thinking forever)\b|\b(ollama|llm|language model)\b", re.I)),
    ("self:tools", re.compile(rf"\b(tool server|your tools|{_SELF} (can'?t|cannot|couldn'?t|won'?t|doesn'?t|don'?t|failed to|keeps? failing to) "
                              rf"(open|click|type|close|control|do|find|search|use))\b", re.I)),
    ("self:browser", re.compile(rf"\b{_SELF}\b.*\b(can'?t|cannot|doesn'?t|won'?t)\b.*\b(see|control|reach|connect|use)\b.*\b(browser|brave|tabs?)\b", re.I)),
    ("mic", re.compile(r"\b(mic|mics|microphone|recording|input device)\b", re.I)),
    ("bluetooth", re.compile(r"\b(bluetooth|headset|earbuds|earphones|airpods|buds|bt)\b", re.I)),
    ("audio", re.compile(r"\b(sounds?|audio|speakers?|volume|headphones?|no sound|crackl\w*|hdmi audio|beeps?|notification sounds?)\b", re.I)),
    ("network", re.compile(r"\b(wi-?fi|wireless|internet|network|ethernet|dns|vpn|offline|connection drops?|disconnect\w*)\b", re.I)),
    ("display", re.compile(r"\b(display|monitor|screen|brightness|resolution|flicker\w*|external screen|projector)\b", re.I)),
    ("power", re.compile(r"\b(battery|charging|charger|power|suspend|sleep|hibernate|lid|drain\w*)\b", re.I)),
    ("packages", re.compile(r"\b(apt|install(ing|ed)?|update|upgrade|package|dpkg|snap|flatpak|broken packages?)\b", re.I)),
    ("disk", re.compile(r"\b(disk|storage|space|drive|ssd|nvme|partition|usb (stick|drive)|mount\w*)\b", re.I)),
    ("boot", re.compile(r"\b(boot\w*|start ?up|login screen|log in|grub)\b", re.I)),
    ("performance", re.compile(r"\b(slow|lag\w*|freez\w*|hang\w*|stutter\w*|hot|overheat\w*|fan|cpu|ram|memory|sluggish)\b", re.I)),
]

_APP = re.compile(r"\b(?:my\s+|the\s+)?([a-z][\w+.-]{1,30}(?:\s[a-z][\w+.-]{1,20})?)\s+(?:app\s+)?"
                  r"(?:isn'?t|is not|won'?t|doesn'?t|does not|keeps?|stopped|crash\w*|is (?:broken|slow|frozen|stuck|not))", re.I)
_NOT_APPS = {"it", "this", "that", "something", "everything", "nothing", "the system", "my system", "my laptop",
             "my computer", "laptop", "computer", "system", "the computer", "the laptop", "my pc", "pc"}


def desktop_apps() -> dict[str, str]:
    """Installed apps: lowercase name → executable (from .desktop files)."""
    apps: dict[str, str] = {}
    dirs = ["/usr/share/applications", os.path.expanduser("~/.local/share/applications"),
            "/var/lib/snapd/desktop/applications", "/var/lib/flatpak/exports/share/applications",
            os.path.expanduser("~/.local/share/flatpak/exports/share/applications")]
    for d in dirs:
        for path in glob.glob(os.path.join(d, "*.desktop")):
            cp = ConfigParser(interpolation=None, strict=False)
            try:
                cp.read(path, encoding="utf-8")
                entry = cp["Desktop Entry"]
            except Exception:
                continue
            exe = (entry.get("Exec") or "").split()
            if not exe:
                continue
            binary = os.path.basename(exe[0] if exe[0] != "env" or len(exe) < 2 else exe[-1])
            name = entry.get("Name", "")
            for key in {name, name.split()[0] if name else "", os.path.basename(path)[:-8], binary}:
                if key:
                    apps.setdefault(key.lower(), binary)
    return apps


def classify(symptom: str, apps: dict[str, str] | None = None) -> str:
    """The part of the system a complaint is about: 'self:tts', 'audio', 'app:<binary>', or 'general'."""
    s = symptom.strip()
    m = re.match(r"^(self:\w+|app:[\w+.-]+|device:[\w-]+|[a-z]+)\b", s)
    if m and (m.group(1).startswith(("self:", "app:", "device:")) or m.group(1) in {n for n, _ in SUBSYSTEMS}):
        return m.group(1)  # already tagged (the daemon's own failure reports)
    for name, pattern in SUBSYSTEMS[:5]:
        if pattern.search(s):
            return name
    am = _APP.search(s)
    # "sound isn't working" is the audio subsystem even though a "Sound" settings app exists
    if am and am.group(1).lower() not in _NOT_APPS and not any(p.search(am.group(1)) for _, p in SUBSYSTEMS[5:]):
        apps = desktop_apps() if apps is None else apps
        word = am.group(1).lower()
        for candidate in (word, word.split()[-1], word.split()[0]):
            if candidate in apps:
                return f"app:{apps[candidate]}"
    for name, pattern in SUBSYSTEMS[5:]:
        if pattern.search(s):
            return name
    return "general"


# ══════════════════════════════════════════════════════════════════════
# Evidence packs
# ══════════════════════════════════════════════════════════════════════

def journal_groups(args: str, limit: int = 3000) -> str:
    """journalctl (warnings and worse) grouped by message signature."""
    from core.doctor.errors import group_journal
    cmd = f"journalctl {args} -p warning -o json -n {limit} --no-pager -q"
    try:
        p = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=PROBE_TIMEOUT, errors="replace",
                           env=system_env())
        lines = p.stdout.splitlines()
    except subprocess.TimeoutExpired:
        return "(journal read timed out)"
    groups = group_journal(lines)
    if not groups:
        return "(no warnings or errors)"
    out = []
    for g in sorted(groups, key=lambda g: -g["last"])[:30]:
        out.append(f"{g['count']}× [{time.strftime('%H:%M:%S', time.localtime(g['first']))}–"
                   f"{time.strftime('%H:%M:%S', time.localtime(g['last']))}] {g['source']}: {g['example'][:220]}")
    return redact("\n".join(out))


def _since(minutes: int) -> str:
    return f"--since '-{minutes}min'"


# A probe is a shell command (string) or (label, callable → text)
Probe = "str | tuple[str, Callable[[], str]]"


def flatten(d, prefix: str = "") -> list[str]:
    """{"tts": {"ok": false}} → ["tts.ok = false"] — easy to read and to quote exactly."""
    out = []
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out += flatten(v, key + ".")
        else:
            out.append(f"{key} = {json.dumps(v)}")
    return out


def _state_text() -> str:
    st = selfcheck.daemon_state()
    if not st.get("age") and not st.get("running"):
        return ""  # no state file (started without run.sh, or a test): nothing to show — not a clue
    st.pop("at", None)
    return "\n".join(flatten(st))[:MAX_ITEM]


def _log(name: str, minutes: int) -> Callable[[], str]:
    def read():
        entries = selfcheck.read_log(name, minutes)
        if not entries:
            return ""  # no log (started without run.sh): leave it out rather than mislead
        return redact(selfcheck.summarize_log(entries))
    return read


def pack(subsystem: str, minutes: int = 60) -> list:
    """The probes for a subsystem (curated, read-only)."""
    since = _since(minutes)
    common = [(f"system journal warnings, last {minutes} min", lambda: journal_groups(since)),
              ("what changed recently (packages, DEMASCAS's own changes)", recent_changes),
              ("failed services", lambda: _cmd_text("systemctl list-units --failed --no-legend --no-pager; systemctl --user list-units --failed --no-legend --no-pager"))]
    demascas = [("DEMASCAS daemon state", _state_text),
                (f"daemon.log, last {min(minutes, 30)} min", _log("daemon", min(minutes, 30))),
                (f"tools.log, last {min(minutes, 30)} min", _log("tools", min(minutes, 30)))]
    kokoro = os.path.join(ROOT, "daemon-rs", "models", "kokoro-multi-lang-v1_0")
    packs = {
        "self:tts": demascas + [
            "wpctl status", "wpctl inspect @DEFAULT_AUDIO_SINK@", "wpctl get-volume @DEFAULT_AUDIO_SINK@",
            f"ls -la {kokoro}",
            (f"pipewire/wireplumber journal, last {minutes} min", lambda: journal_groups(f"--user -u pipewire -u wireplumber {since}"))],
        "self:stt": demascas + [
            "wpctl status", "wpctl inspect @DEFAULT_AUDIO_SOURCE@", "bluetoothctl show", "bluetoothctl devices Connected",
            (f"pipewire/wireplumber journal, last {minutes} min", lambda: journal_groups(f"--user -u pipewire -u wireplumber {since}")),
            (f"kernel bluetooth/sound messages, last {minutes} min", lambda: journal_groups(f"-k {since}"))],
        "self:llm": demascas + ["ollama ps", "ollama list", "nvidia-smi", "free -h",
                                (f"ollama service journal, last {minutes} min", lambda: _cmd_text(f"journalctl -u ollama {since} -n 60 --no-pager -q"))],
        "self:tools": demascas + ["ps -eo pid,etimes,rss,args --sort=-rss | grep -i tool_server | head -5"],
        "self:browser": demascas + ["pgrep -a -f remote-debugging-port",
                                    ("browser debugging endpoint", _cdp_text)],
        "mic": ["wpctl status", "wpctl inspect @DEFAULT_AUDIO_SOURCE@", "bluetoothctl devices Connected",
                (f"kernel sound messages, last {minutes} min", lambda: journal_groups(f"-k {since}")),
                (f"pipewire/wireplumber journal, last {minutes} min", lambda: journal_groups(f"--user -u pipewire -u wireplumber {since}"))],
        "audio": ["wpctl status", "wpctl inspect @DEFAULT_AUDIO_SINK@", "wpctl get-volume @DEFAULT_AUDIO_SINK@",
                  "gsettings list-recursively org.gnome.desktop.sound",
                  (f"pipewire/wireplumber journal, last {minutes} min", lambda: journal_groups(f"--user -u pipewire -u wireplumber {since}")),
                  (f"kernel sound messages, last {minutes} min", lambda: journal_groups(f"-k {since}"))],
        "bluetooth": ["bluetoothctl show", "bluetoothctl devices Connected", "rfkill list", "systemctl status bluetooth --no-pager -n 0",
                      (f"kernel bluetooth messages, last {minutes} min", lambda: journal_groups(f"-k {since}")),
                      (f"bluetooth service journal, last {minutes} min", lambda: journal_groups(f"-u bluetooth {since}"))],
        "network": ["nmcli -t general", "nmcli device status", "nmcli -t connection show --active", "ip addr", "ip route",
                    "rfkill list", "cat /etc/resolv.conf",
                    (f"NetworkManager journal, last {minutes} min", lambda: journal_groups(f"-u NetworkManager -u wpa_supplicant {since}")),
                    (f"kernel messages, last {minutes} min", lambda: journal_groups(f"-k {since}"))],
        "display": ["printenv XDG_SESSION_TYPE", "nvidia-smi", "lspci -k | grep -A3 -i -e vga -e 3d -e display",
                    (f"gnome-shell journal, last {minutes} min", lambda: journal_groups(f"--user -t gnome-shell {since}")),
                    (f"kernel messages, last {minutes} min", lambda: journal_groups(f"-k {since}"))],
        "power": ["upower -d", "powerprofilesctl get", "cat /sys/power/mem_sleep",
                  (f"suspend/power journal, last {minutes} min", lambda: journal_groups(f"-u systemd-suspend -u systemd-logind -u upower {since}"))],
        "packages": ["dpkg --audit", "apt list --upgradable", "ls -la /var/lib/dpkg/lock-frontend",
                     "pgrep -a apt; pgrep -a dpkg; pgrep -a -f unattended",
                     "tail -n 40 /var/log/apt/term.log", "tail -n 40 /var/log/dpkg.log"],
        "disk": ["df -h", "lsblk -f", "du -sh ~/.cache ~/.local/share/Trash",
                 (f"kernel disk messages, last {minutes} min", lambda: journal_groups(f"-k {since}"))],
        "boot": ["systemd-analyze time", "systemd-analyze blame --no-pager",
                 ("this boot's errors", lambda: journal_groups("-b 0", 5000))],
        "performance": ["uptime", "free -h", "ps -eo pid,pcpu,pmem,rss,etimes,comm --sort=-pcpu | head -15",
                        "ps -eo pid,pcpu,pmem,rss,comm --sort=-rss | head -10", "sensors", "nvidia-smi", "powerprofilesctl get"],
        "general": ["uptime", "free -h", "df -h",
                    "ps -eo pid,pcpu,pmem,comm --sort=-pcpu | head -10",
                    (f"kernel messages, last {minutes} min", lambda: journal_groups(f"-k {since}")),
                    (f"your session's journal, last {minutes} min", lambda: journal_groups(f"--user {since}"))],
    }
    if subsystem.startswith("app:"):
        app = subsystem[4:]
        while re.search(r"[-_](stable|browser|bin|desktop|beta)$", app):  # brave-browser-stable → brave
            app = re.sub(r"[-_](stable|browser|bin|desktop|beta)$", "", app)
        q = re.escape(app)
        probes = [f"pgrep -a -f {app} | head -5", f"coredumpctl list {app} --no-pager -q",
                  f"which {subsystem[4:]}",
                  (f"{app} in your session's journal, last {minutes} min",
                   lambda: _cmd_text(f"journalctl --user {since} --no-pager -q -n 80 -g {q}")),
                  (f"{app} in the system journal, last {minutes} min",
                   lambda: _cmd_text(f"journalctl {since} --no-pager -q -n 60 -g {q}")),
                  "free -h", "df -h ~"]
        if subprocess.run(["bash", "-c", f"snap list {app}"], capture_output=True).returncode == 0:
            probes.append(f"snap info {app}")
        return probes + common
    return packs.get(subsystem, packs["general"]) + common


def recent_changes(apt_path: str = "/var/log/apt/history.log", n: int = 6) -> str:
    """The last package installs/upgrades/removals (a problem that started after one is a strong lead) and the
    changes DEMASCAS itself made today."""
    out = []
    try:
        text = open(apt_path, errors="replace").read()[-60000:]
        for block in text.strip().split("\n\n")[-n:]:
            when = re.search(r"Start-Date: (.+)", block)
            what = [f"{k.lower()}: {re.sub(r':amd64|:all', '', v)[:220]}" for k, v in
                    re.findall(r"^(Install|Upgrade|Remove|Purge|Downgrade): (.+)$", block, re.M)]
            if when and what:
                out.append(f"{when.group(1).strip()}  " + " | ".join(what))
    except OSError:
        pass
    try:
        from core.safety.tools import list_changes
        mine = list_changes("today")
        if mine and not mine.startswith("[-]"):
            out.append("DEMASCAS changed today: " + mine[:600])
    except Exception:
        pass
    return "\n".join(out) or "(no recent package or DEMASCAS changes)"


def _cmd_text(command: str) -> str:
    try:
        code, out = run_probe(command)
    except ValueError as e:
        return f"(not run: {e})"
    return out or f"(no output, exit {code})"


def _cdp_text() -> str:
    try:
        import requests
        r = requests.get("http://127.0.0.1:9222/json/version", timeout=2)
        return r.text[:400]
    except Exception as e:
        return f"(not reachable: {type(e).__name__})"


# ══════════════════════════════════════════════════════════════════════
# Reproducers: what "fixed" means
# ══════════════════════════════════════════════════════════════════════
# {"kind": "command", "command": read-only, "ok_if": {"contains" | "absent" | "regex": str, "exit": int}}
# {"kind": "state", "path": "tts.ok", "equals": true}    (the daemon's state file)

REPRODUCERS = {
    "self:tts": {"kind": "state", "path": "tts.ok", "equals": True, "says": "my voice output is working"},
    "self:stt": {"kind": "command", "command": "wpctl inspect @DEFAULT_AUDIO_SOURCE@",
                 "ok_if": {"contains": 'media.class = "Audio/Source"'}, "says": "a real microphone is the default input"},
    "mic": {"kind": "command", "command": "wpctl inspect @DEFAULT_AUDIO_SOURCE@",
            "ok_if": {"contains": 'media.class = "Audio/Source"'}, "says": "a real microphone is the default input"},
    "audio": {"kind": "command", "command": "wpctl get-volume @DEFAULT_AUDIO_SINK@",
              "ok_if": {"absent": "MUTED", "regex": r"Volume: (0\.0*[1-9]|[1-9])"}, "says": "the speakers are on and not muted"},
    "bluetooth": {"kind": "command", "command": "bluetoothctl show", "ok_if": {"contains": "Powered: yes"},
                  "says": "the Bluetooth adapter is on"},
    "network": {"kind": "command", "command": "nmcli -t general", "ok_if": {"regex": r"^connected:full"},
                "says": "you're online"},
}


def check_reproducer(rep: dict | None, runner: Callable[[str], tuple[int, str]] = run_probe,
                     state: Callable[[], dict] = selfcheck.daemon_state) -> tuple[bool | None, str]:
    """(ok, what was seen). ok=None when there's no reproducer or it can't run."""
    if not rep:
        return None, "no automatic check for this"
    if rep.get("kind") == "state":
        st = state()
        if not st.get("running"):
            return False, "DEMASCAS's daemon isn't running (no fresh state file)"
        val = selfcheck.state_value(st, rep["path"])
        return val == rep.get("equals"), f"{rep['path']} = {json.dumps(val)}"
    try:
        code, out = runner(rep["command"])
    except ValueError as e:
        return None, f"check not run: {e}"
    cond = rep.get("ok_if") or {}
    ok = True
    if "exit" in cond:
        ok &= code == cond["exit"]
    if "contains" in cond:
        ok &= cond["contains"] in out
    if "absent" in cond:
        ok &= cond["absent"] not in out
    if "regex" in cond:
        ok &= bool(re.search(cond["regex"], out, re.M))
    return ok, f"$ {rep['command']}\n{out[:600]}"


def valid_reproducer(rep) -> str:
    """'' if a model-proposed reproducer is usable, else why not."""
    if not isinstance(rep, dict) or rep.get("kind", "command") != "command":
        return "not a command check"
    cmd = str(rep.get("command") or "")
    why = probe_refusal(cmd)
    if why:
        return why
    cond = rep.get("ok_if")
    if not isinstance(cond, dict) or not set(cond) & {"contains", "absent", "regex", "exit"}:
        return "no ok_if condition"
    if "regex" in cond:
        try:
            re.compile(cond["regex"])
        except re.error:
            return "bad regex"
    return ""
