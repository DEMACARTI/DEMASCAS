"""
DEMASCAS — actuators/shell.py
Terminal commands, always with the user's spoken approval.

  run_command(command)            read-only commands (uname, df, git status, gsettings get…)
                                  run at once and return their output; anything else
                                  returns a confirmation request the daemon reads aloud
  run_command_confirmed(command)  runs it after the user said yes; sudo commands
                                  open a terminal with the command pre-typed so the
                                  user enters their own password

Known-destructive patterns are refused outright, even with approval.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile

_TIMEOUT = 30          # seconds before a long-running command is left running in the background

_BLOCKED = [
    (r"\brm\s+(-[a-zA-Z-]*[rf][a-zA-Z]*\s+)+(--\s+)?[\"']?(/|~/?|\$HOME/?|\$\{HOME\}/?|/\*|~/\*|\$HOME/\*|/home/?|/home/[^/\s\"']+/?|/home/[^/\s\"']+/\*)[\"']?(\s|$)",
     "it would delete your whole home folder or system"),
    (r"\bmkfs(\.\w+)?\b", "it formats a disk"),
    (r"\bdd\b.*\bof=/dev/", "it writes directly to a disk"),
    (r":\(\)\s*\{\s*:\|:&\s*\};:", "it's a fork bomb"),
    (r"\b(curl|wget)\b[^|]*\|\s*(sudo\s+)?(ba|z|da)?sh\b", "it runs a script straight from the internet"),
    (r"\bchmod\s+-R\s+0?777\s+/(\s|$)", "it opens up permissions on the whole system"),
    (r">\s*/dev/(sd|nvme|mmcblk)", "it writes directly to a disk"),
    (r"(^|[;&|]\s*)(sudo\s+)?(shutdown|reboot|poweroff|halt)\b", "it shuts down or restarts the computer"),
    (r">\s*/etc/", "it overwrites a system configuration file"),
]


# ── Read-only commands run without asking ────────────────────────────
_PLAIN_READ = {
    "uname", "whoami", "hostname", "id", "date", "uptime", "df", "du", "free", "lsblk", "lscpu", "lsusb",
    "lspci", "ps", "pgrep", "which", "whereis", "type", "ls", "cat", "head", "tail", "wc", "grep", "stat",
    "file", "echo", "pwd", "printenv", "lsb_release", "nproc", "sensors", "nvidia-smi",
    "cut", "awk", "column", "tr", "groups", "last", "w", "who",
    # hardware and drivers (the troubleshooter's hardware questions)
    "lsmod", "modinfo", "readlink", "realpath", "basename", "dirname", "lshw", "hwinfo", "inxi", "dmidecode",
}
_SUB_READ = {  # program → allowed first argument(s) (regex)
    "ip": r"(-\w+\s+)*(a|addr|address|r|route|link|neigh)(\s+show)?\b",
    "gsettings": r"(get|list-\w+|describe|range)\b",
    "dconf": r"(read|list|dump)\b",
    "systemctl": r"(--user\s+)?(status|is-active|is-enabled|is-failed|list-\w+|show)\b",
    "journalctl": r"(?!.*--(vacuum|rotate|flush))",
    "git": r"(status|log|diff|show|branch|remote|rev-parse|tag|blame|ls-files)\b",
    "apt": r"(list|show|search|policy)\b",
    "apt-cache": r"(show|search|policy|depends|rdepends)\b",
    "dpkg": r"(-l|-s|-L|--list|--status|--listfiles|--audit|-C|--verify|-V)\b",
    "snap": r"(list|info|version|refresh\s+--list)\b",
    # read-only diagnostics (the system doctor verifies its fixes with these)
    "systemd-analyze": r"(time|blame|critical-chain)?(\s+--no-pager)?\s*$",
    "ss": r"-[a-zA-Z]+\s*$",
    # looking, listing and scanning — anything that pairs, connects, removes or switches power asks first
    "bluetoothctl": r"(--timeout\s+\d+\s+)?(show|devices|info|list|paired-devices|scan\s+(on|off))\b"
                    r"(?!.*\b(pair|trust|untrust|connect|disconnect|remove|power|block|unblock|agent|discoverable|pairable)\b)",
    "upower": r"(-e|-i|--enumerate|--show-info|-d|--dump)\b",
    "powerprofilesctl": r"(get|list)?\s*$",
    "mokutil": r"--sb-state\s*$",
    "fwupdmgr": r"(get-devices|get-updates)\b",
    "coredumpctl": r"(list|info)\b",
    "rfkill": r"(list)?\s*$",
    "flatpak": r"(list|info)\b",
    "pip": r"(list|show|freeze)\b",
    "pip3": r"(list|show|freeze)\b",
    "ollama": r"(list|ps|show)\b",
    "wpctl": r"(status|inspect|get-volume)\b",
    "pactl": r"(info|list)\b",
    # anything but the verbs that connect, switch, add, change or delete
    "nmcli": r"(?!.*(--show-secrets|(^|\s)-s\b))(?!.*\b(connect|disconnect|up|down|delete|add|modify|edit|set|on|off|reload|load|import|clone|hotspot|"
             r"reapply|monitor|password|autoconnect|agent|hostname\s+\S+|logging\s+level)\b)",
    "find": r"(?!.*\s-(delete|exec|execdir|ok|fprint|fls)\b)",
    "sort": r"(?!.*(\s|^)(-o|--output)\b)",
    "timedatectl": r"(status|show|list-timezones)?\s*$",
    "hostnamectl": r"(status)?\s*$",
    "arecord": r"(-l|-L|--list-devices|--list-pcms)\s*$",
    "aplay": r"(-l|-L|--list-devices|--list-pcms)\s*$",
    "amixer": r"(-c\s*\d+\s+)?(scontents|contents|scontrols|controls|info|sget|cget)\b",
    "dkms": r"status\b",
    "udevadm": r"info\b",
    "lsinitramfs": r"",
    "v4l2-ctl": r"(--list-devices|--all|-D|--info)\s*$",
    "iw": r"(dev|list|phy|reg\s+get)\b(?!.*\b(set|del|add|connect|disconnect|scan\s+trigger)\b)",
    "ethtool": r"(-i\s+|-S\s+)?\w+\s*$",
    "efibootmgr": r"(-v)?\s*$",
    # printing the clipboard (-o) — not filling it (-i, the default without -o)
    "xclip": r"(?=.*(\s|^)-o(ut)?\b)(?!.*(\s|^)-(i|in|f|filter)\b)",
    "xsel": r"(?=.*(\s|^)(-o|--output)\b)(?!.*(\s|^)(-i|--input|-a|--append|-c|--clear|-d|--delete)\b)",
    "wl-paste": r"",
}
_UNSAFE_SYNTAX = re.compile(r">|\$\(|`|\btee\b|\bsudo\b|\bxargs\b|\bsed\s+-i|\bawk\b.*\bsystem\(")


def _read_only(command: str) -> bool:
    """True only for commands that clearly just look (they run without asking)."""
    if not command.strip():
        return False
    # quoted text isn't syntax: `grep -i 'powerpoint\|libreoffice'` has no pipe and `grep 'a>b'` no redirection
    # (that grep made a harmless lookup ask for a yes). $(…) and backticks still run inside double quotes.
    from core.safety.recipes import _mask_quotes
    masked = _mask_quotes(command)
    if _UNSAFE_SYNTAX.search(masked) or "$(" in command or "`" in command:
        return False
    cuts, i = [], 0
    while i < len(masked):
        two = masked[i:i + 2]
        if two in ("||", "&&"):
            cuts.append((i, 2))
            i += 2
        elif masked[i] in "|;":
            cuts.append((i, 1))
            i += 1
        else:
            i += 1
    segs, start = [], 0
    for at, n in cuts:
        segs.append(command[start:at])
        start = at + n
    segs.append(command[start:])
    for seg in segs:
        words = seg.strip().split()
        if not words:
            return False
        prog, rest = os.path.basename(words[0]), " ".join(words[1:])
        if rest in ("--version", "-V", "version") and len(words) == 2:
            continue
        if prog in _PLAIN_READ:
            continue
        rule = _SUB_READ.get(prog)
        if rule is None or not re.match(rule, rest):
            return False
    return True


# ── Learning from a failed command ──────────────────────────────────
# A command that fails on its arguments gets the matching part of its manual page in the result, so the model
# fixes it from the documentation instead of guessing again; a retry that then works is saved as a lesson
# (core/knowledge corrections — shown next time the same kind of request comes up).
_USAGE_ERROR = re.compile(r"not understood|unknown (option|command|argument)|unrecognized|invalid (option|argument|"
                          r"value)|usage:|try .{0,20}--help|is missing|missing (argument|operand)|expected|too few|"
                          r"no such (option|command)|requires an argument", re.I)
_failures: dict = {}       # program + first sub-command → (command, error, time)
_LESSON_WINDOW = 900


def _cmd_words(command: str) -> tuple:
    """The program and the plain sub-command words of a command's last stage that does something
    ('nmcli -t device wifi connect "X"' → ('nmcli', ['device', 'wifi', 'connect']))."""
    stage = re.split(r"\|\||&&|[|;]", command)[0].strip()
    try:
        words = shlex.split(stage)
    except ValueError:
        words = stage.split()
    if words and words[0] == "sudo":
        words = words[1:]
    if not words:
        return "", []
    subs = []
    for w in words[1:]:
        if w.startswith("-"):
            continue
        if not re.fullmatch(r"[a-z][a-z0-9-]{1,30}", w) or len(subs) == 3:
            break
        subs.append(w)
    return os.path.basename(words[0]), subs


def manual_excerpt(command: str, error: str = "", limit: int = 1400) -> str:
    """The lines of the program's manual page that are about this sub-command (and the error's words).
    `man` only reads documentation — it never runs the program."""
    prog, subs = _cmd_words(command)
    if not prog or not shutil.which("man"):
        return ""
    from core.utils import system_env
    env = dict(system_env(), MANWIDTH="110", MAN_KEEP_FORMATTING="0")
    try:
        text = subprocess.run(["man", "-P", "cat", prog], capture_output=True, text=True, timeout=6, env=env).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    lines = [re.sub(r"\x1b\[[0-9;]*m|.\x08", "", ln).rstrip() for ln in text.splitlines()]
    if len(lines) < 5:
        return ""
    err_words = {w.lower() for w in re.findall(r"[A-Za-z][\w.-]{3,}", error)} - {"error", "command", "failed", "exit"}
    chain = " ".join(subs[-2:]).lower()

    def score(i: int) -> float:
        ln = lines[i].lower()
        s = 4.0 * (chain in ln) if chain else 0.0
        s += sum(1.0 for w in subs if re.search(rf"\b{re.escape(w)}\b", ln))
        s += sum(1.5 for w in err_words if w in ln)
        return s + (0.5 if lines[i][:12].strip() and lines[i].startswith(" " * 7) else 0)

    ranked = sorted(range(len(lines)), key=lambda i: -score(i))
    picked: list = []
    for i in ranked[:12]:
        if score(i) <= 1 or any(abs(i - j) < 6 for j in picked):
            continue
        picked.append(i)
        if len(picked) == 3:
            break
    out, used = [], 0
    for i in sorted(picked):
        block = "\n".join(ln for ln in lines[max(0, i - 1): i + 7] if ln.strip())
        if used + len(block) > limit:
            break
        out.append(block)
        used += len(block)
    return ("\n…\n".join(out)) if out else ""


_SECRET_ARG = re.compile(r"(\b(password|passwd|passphrase|psk|pin|token|secret|wep-key\d?)\b[=\s]+)(\"[^\"]*\"|'[^']*'|\S+)", re.I)


def _redact(command: str) -> str:
    """Lessons never keep a password: `… password 'x'` → `… password '<password>'`."""
    return _SECRET_ARG.sub(lambda m: m.group(1) + "'<" + m.group(2).lower() + ">'", command)


def _learn(command: str, code, output: str) -> str:
    """Remember failures; when a different command for the same program then works, save the lesson.
    Returns extra text for the result (the manual excerpt for argument errors)."""
    import time
    prog, subs = _cmd_words(command)
    if not prog:
        return ""
    key = " ".join([prog] + subs[:2])
    now = time.time()
    if code not in (0, None):
        first_err = next((ln.strip() for ln in output.splitlines() if ln.strip()), "")[:200]
        _failures[key] = (command, first_err, now)
        if _USAGE_ERROR.search(output):
            man = manual_excerpt(command, output)
            if man:
                return (f"\n\n[FROM `man {prog}` — the documented syntax; fix the command from this, don't guess. If it "
                        f"needs a value only the user knows (a password, a name), ask them for it.]\n{man}")
        return ""
    old = _failures.pop(key, None)
    if code == 0 and old and old[0] != command and now - old[2] < _LESSON_WINDOW:
        try:
            from core.knowledge import save_correction
            wrong, right = _redact(old[0]), _redact(command)
            save_correction(f"ran `{wrong}` → {old[1]}", f"`{right}` worked", context=f"use {key}")
            print(f"[📘 LEARNED] `{wrong}` failed; `{right}` worked — saved for next time")
        except Exception:
            pass
    return ""


def _trim(output: str, head: int = 400, tail: int = 1100) -> str:
    """Keep the start and end of long output — that's where the useful bits are."""
    if len(output) <= head + tail:
        return output
    middle = output[head:-tail]
    return (output[:head] + f"\n[… {middle.count(chr(10)) + 1} lines omitted …]\n" + output[-tail:])


def _refusal(command: str):
    for pattern, reason in _BLOCKED:
        if re.search(pattern, command):
            return reason
    return None


def classify_command(command: str) -> str:
    """For the planner: 'read_only' (runs without asking), 'changes' (asks first) or 'refused'."""
    command = (command or "").strip()
    if _refusal(command):
        return "refused"
    first = command.split()[0] if command.split() else ""
    if first and first not in ("cd", "echo", "export", "for", "if", "test", "[", "sudo") and not shutil.which(first):
        return "not_a_program"  # e.g. a DEMASCAS tool name written as a command
    return "read_only" if _read_only(command) else "changes"


def run_command(command: str, reason: str = "", origin: str = "voice", plan_id: str = "") -> str:
    """Ask the user before running a terminal command (the daemon speaks the question)."""
    command = (command or "").strip()
    if not command:
        return "[-] No command given."
    why = _refusal(command)
    if why:
        return f"[-] I won't run '{command}' because {why}."
    if _read_only(command):  # only looks — no need to ask
        return run_command_confirmed(command)
    why_text = reason.strip().rstrip(".")
    if why_text[:1].isupper() and why_text[1:2].islower():  # "Create a file" → "create a file"
        why_text = why_text[0].lower() + why_text[1:]
    if why_text.lower().startswith("to "):
        why_text = why_text[3:]
    purpose = f"To {why_text}, I" if why_text else "I"
    print(f"[💻 SHELL] Asking to run: {command}")
    # The failsafe decides what to promise: "I can undo it", "I can't undo this one", or no
    from core.safety.guard import confirm_speech
    speech, extra = confirm_speech(command, purpose)
    if extra.pop("refused", False):
        return f"[-] {speech}"
    return json.dumps({
        "status": "pending_confirmation",
        "confirm_speech": speech,
        "pending_tool": "run_command_confirmed",
        "pending_args": {"command": command, "reason": reason, "origin": origin, "plan_id": plan_id, **extra},
    })


def _open_prefilled_terminal(command: str):
    """Open a terminal with `command` typed at the prompt but not run. Returns the terminal's name."""
    inner = f'read -e -i {shlex.quote(command)} -p "$ " c; eval "$c"; exec bash'
    for term, argv in (
        ("ptyxis", ["ptyxis", "--new-window", "-x", shlex.join(["bash", "-c", inner])]),
        ("gnome-terminal", ["gnome-terminal", "--", "bash", "-c", inner]),
        ("kgx", ["kgx", "-e", shlex.join(["bash", "-c", inner])]),
        ("konsole", ["konsole", "-e", "bash", "-c", inner]),
        ("xterm", ["xterm", "-e", "bash", "-c", inner]),
    ):
        if shutil.which(term):
            subprocess.Popen(argv, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return term
    return None


_SEARCH_TOOLS = {"grep", "egrep", "fgrep", "rg", "ag", "ack", "pgrep", "which", "whereis", "locate"}


def _is_search(command: str) -> bool:
    """The command's last stage is a search, whose exit 1 means "no matches"."""
    last = re.split(r"\|(?!\|)", command)[-1].strip()
    words = last.split()
    return bool(words) and (words[0] in _SEARCH_TOOLS or last.startswith("command -v"))


# Programs that often aren't installed, and what this system has instead
_INSTEAD = {
    "pactl": "wpctl status, wpctl inspect @DEFAULT_AUDIO_SINK@ (PipeWire)",
    "pacmd": "wpctl status, wpctl inspect @DEFAULT_AUDIO_SINK@ (PipeWire)",
    "ifconfig": "ip addr",
    "netstat": "ss -tulnp",
    "iwconfig": "nmcli device wifi",
}


def _instead_hint(code: int, output: str) -> str:
    """For 'command not found', name the installed equivalent so the model stops retrying."""
    m = re.search(r"(\S+): command not found", output) if code == 127 else None
    if not m:
        return ""
    prog = m.group(1)
    if prog in _INSTEAD:
        return f"\n'{prog}' isn't installed. Use instead: {_INSTEAD[prog]}."
    return f"\n'{prog}' isn't installed; don't retry it."


def _execute(command: str, timeout: float = _TIMEOUT) -> tuple:
    """Run as the user: (exit code, or None if still running after `timeout`; output; pid)."""
    print(f"[💻 SHELL] Running: {command}")
    with tempfile.TemporaryFile(mode="w+") as out:
        from core.utils import system_env
        proc = subprocess.Popen(["bash", "-lc", command], cwd=os.path.expanduser("~"),
                                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                start_new_session=True, env=system_env())
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            code = None
        out.seek(0)
        return code, _trim(out.read().strip()), proc.pid


def run_command_confirmed(command: str, irreversible_ok: bool = False, origin: str = "voice",
                          plan_id: str = "", reason: str = "") -> str:
    """Run a command the user approved. Read-only commands run directly; anything that changes
    something goes through the failsafe (core/safety/guard.py): undo recorded first, a revert
    timer armed, vitals checked after — and reverted if it broke something."""
    command = (command or "").strip()
    why = _refusal(command)
    if why:
        return f"[-] I won't run '{command}' because {why}."
    if not _read_only(command) or re.search(r"(^|[;&|]\s*)sudo\b", command):
        from core.safety import guard
        return guard.apply(command, origin=origin, plan_id=str(plan_id or ""), why=reason,
                           irreversible_ok=str(irreversible_ok).lower() in ("true", "1", "yes"))["text"]
    code, output, pid = _execute(command)
    return format_result(command, code, output, pid)


def format_result(command: str, code, output: str, pid: int = 0) -> str:
    lesson = _learn(command, code, output) if not (code == 1 and not output and _is_search(command)) else ""
    if code is None:
        return f"Started '{command}'; it's still running in the background (pid {pid}).\n" + output
    if code == 1 and not output and _is_search(command):
        # grep/which/pgrep exit 1 when nothing matched — that is the answer, not a failure
        return f"Ran '{command}': no matches (the search found nothing)."
    if code != 0:
        return f"[-] Command failed (exit {code}): {command}\n{output}" + _instead_hint(code, output) + lesson
    return f"Ran '{command}' (exit 0).\n{output}" if output else f"Ran '{command}' successfully (no output)."
