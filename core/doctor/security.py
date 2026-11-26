"""Security: exposure, persistence, tampering — plus parsers for the deep (root) scan."""

from __future__ import annotations

import glob
import json
import os
import re
import shlex
import shutil

from core.doctor import ROOT, Skip, check, finding, fix, sh
from core.utils import data_dir


@check("security")
def secure_boot() -> list[dict]:
    _, out = sh(["mokutil", "--sb-state"])
    if "enabled" in out.lower():
        return []
    return [finding("secure_boot_off", "security", "info", "Secure Boot is off",
                    "Secure Boot stops tampered boot software from loading. You can turn it on in the BIOS setup.")]


def parse_ss(text: str) -> list[tuple[str, str, str]]:
    """`ss -tulnpH` → [(proto, local address, process)] for sockets that listen."""
    out = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[1] in ("LISTEN", "UNCONN"):
            proc = re.search(r'users:\(\("([^"]+)"', line)
            out.append((parts[0], parts[4], proc.group(1) if proc else "?"))
    return out


def _exposed(addr: str) -> bool:
    host = addr.rsplit(":", 1)[0].strip("[]")
    return host in ("0.0.0.0", "*", "::") and not addr.endswith((":5353", ":68", ":546"))  # mDNS / DHCP


# Who usually listens on a port: (description, the systemd services that do it). Without root, `ss -p` can't name
# another user's process ("?"); a running service from this list can.
_PORT_OWNERS = {
    "22": ("SSH (remote login)", ("ssh", "sshd")),
    "25": ("a mail server", ("postfix", "exim4", "sendmail", "opensmtpd")),
    "80": ("a web server", ("apache2", "nginx", "lighttpd", "caddy")),
    "443": ("a web server", ("apache2", "nginx", "lighttpd", "caddy")),
    "111": ("rpcbind (NFS)", ("rpcbind",)),
    "139": ("Windows file sharing", ("smbd",)),
    "445": ("Windows file sharing", ("smbd",)),
    "631": ("the printer service", ("cups",)),
    "3306": ("a MySQL database", ("mysql", "mariadb")),
    "5432": ("a PostgreSQL database", ("postgresql",)),
    "3389": ("remote desktop", ("gnome-remote-desktop", "xrdp")),
    "5900": ("screen sharing (VNC)", ("x11vnc", "vino", "gnome-remote-desktop")),
    "6379": ("a Redis database", ("redis-server", "redis")),
    "27017": ("a MongoDB database", ("mongod",)),
}
# The services DEMASCAS knows how to keep local (an exact, undoable setting) instead of removing them
_LOCAL_ONLY = {
    "postfix": ("postconf -e inet_interfaces=loopback-only && systemctl restart postfix",
                "ss -tlnH 'sport = :25'", "only 127.0.0.1:25 / [::1]:25 are listed"),
}


def _port_owner(port: str, proc: str) -> tuple[str, str]:
    """(name to show, systemd service or '')."""
    desc, units = _PORT_OWNERS.get(port, ("", ()))
    for u in units:
        if sh(["systemctl", "is-active", f"{u}.service"])[1].strip() == "active":
            return f"{u} ({desc})", u
    if proc != "?":
        return proc, ""
    return (desc or "an unknown program (run as another user)"), ""


@check("security")
def open_ports() -> list[dict]:
    _, out = sh(["ss", "-tulnpH"])
    socks = parse_ss(out)
    found = []
    by_port: dict[str, tuple[str, list[str]]] = {}     # IPv4 + IPv6 on the same port = one program
    for _, a, p in (s for s in socks if s[0] == "tcp" and _exposed(s[1])):
        port = a.rsplit(":", 1)[1]
        proc, addrs = by_port.get(port, (p, []))
        by_port[port] = (proc if proc != "?" else p, addrs + [a])
    owners = {port: _port_owner(port, proc) for port, (proc, _) in by_port.items()}
    if by_port:
        n = len(by_port)
        local = [(port, u) for port, (_, u) in owners.items() if u in _LOCAL_ONLY]
        cmd = " && ".join(_LOCAL_ONLY[u][0] for _, u in local)
        found.append(finding("exposed_ports", "security", "warning",
                             f"{n} program{'s' if n != 1 else ''} accept{'s' if n == 1 else ''} connections from the network",
                             ", ".join(f"{name} on port {port}" for port, (name, _) in list(owners.items())[:5])
                             + ". Anyone on the same Wi-Fi can try to connect. Make sure each one is meant to be reachable, "
                               "and that the firewall is on (deep scan checks it)."
                             + (" A laptop rarely needs to receive mail from other computers: it can keep working for "
                                "programs on this computer only." if any(u == "postfix" for _, u in local) else ""),
                             evidence="\n".join(f"{port}: {', '.join(addrs)} — {owners[port][0]}"
                                                for port, (_, addrs) in by_port.items()),
                             fix=fix("Keep " + ", ".join(u for _, u in local) + " to this computer only", cmd,
                                     needs_root=True, risk="moderate", verify=_LOCAL_ONLY[local[0][1]][1],
                                     done_when=_LOCAL_ONLY[local[0][1]][2]) if local else None))
    if any(a.endswith(":9222") for _, a, _ in socks):
        found.append(finding("brave_debug_port", "security", "info",
                             "Brave's remote-control port (9222) is open",
                             "DEMASCAS uses it for tabs and assignments, but any program on this computer can use it "
                             "to control your browser. If you don't need those features, delete "
                             "~/.local/share/applications/brave-browser.desktop (the copy that adds the port) and restart Brave."))
    return found


_SUSPICIOUS_DIRS = ("/tmp/", "/dev/shm/", "/var/tmp/", "/run/user/")


@check("security", cost="watch")
def suspicious_processes() -> list[dict]:
    found = []
    for exe_link in glob.glob("/proc/[0-9]*/exe"):
        try:
            exe = os.readlink(exe_link)
        except OSError:
            continue  # someone else's process
        path = exe.replace(" (deleted)", "")
        if path.startswith(_SUSPICIOUS_DIRS) and "/.mount_" not in path and "/snap" not in path:
            pid = exe_link.split("/")[2]
            found.append(f"pid {pid}: {exe}")
    if not found:
        return []
    return [finding("tmp_processes", "security", "critical", "Programs are running from temporary folders",
                    "Malware often runs from /tmp or /dev/shm. Legit apps (AppImages, some installers) sometimes do too — "
                    "check each one below.", evidence="\n".join(found[:20]))]


def _startup_entries() -> list[str]:
    entries = [f"autostart:{os.path.basename(p)}" for p in glob.glob(os.path.expanduser("~/.config/autostart/*.desktop"))]
    entries += [f"user-service:{os.path.basename(p)}" for p in glob.glob(os.path.expanduser("~/.config/systemd/user/*.service"))]
    entries += [f"cron.d:{os.path.basename(p)}" for p in glob.glob("/etc/cron.d/*")]
    try:
        _, cron = sh(["crontab", "-l"])
        entries += [f"crontab:{l.strip()[:120]}" for l in cron.splitlines() if l.strip() and not l.startswith("#")
                    and "no crontab" not in l]
    except Skip:
        pass
    return sorted(entries)


@check("security")
def new_startup_entries() -> list[dict]:
    path = data_dir("doctor", "startup_baseline.json")
    now = _startup_entries()
    try:
        with open(path) as fh:
            before = set(json.load(fh))
    except (OSError, ValueError):
        before = None
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        json.dump(now, fh)
    if before is None:
        return []  # first scan: this becomes the baseline
    new = [e for e in now if e not in before]
    if not new:
        return []
    return [finding("new_startup", "security", "warning", f"{len(new)} new program{'s' if len(new) != 1 else ''} start automatically",
                    "They were added since the last check. If you didn't install them, they may be unwanted.",
                    evidence="\n".join(new))]


_RC_DANGER = re.compile(r"(curl|wget)[^#\n]*\|\s*(ba|z)?sh|base64\s+(-d|--decode)[^#\n]*\|\s*(ba|z)?sh|"
                        r"/dev/tcp/|\bnc\b[^#\n]*\s-e\s|eval\s+\"?\$\((curl|wget)")


def risky_rc_lines(text: str) -> list[str]:
    return [l.strip() for l in text.splitlines() if not l.strip().startswith("#") and _RC_DANGER.search(l)]


@check("security")
def shell_startup_files() -> list[dict]:
    hits = []
    for name in (".bashrc", ".zshrc", ".profile", ".bash_profile", ".zprofile", ".zshenv"):
        p = os.path.expanduser(f"~/{name}")
        try:
            with open(p, errors="replace") as fh:
                hits += [f"{name}: {l}" for l in risky_rc_lines(fh.read())]
        except OSError:
            continue
    if not hits:
        return []
    return [finding("rc_injection", "security", "critical", "Your shell startup files download and run code",
                    "Every new terminal runs these lines. Remove them unless you added them yourself.",
                    evidence="\n".join(hits))]


@check("security")
def world_writable_home() -> list[dict]:
    _, out = sh(["find", os.path.expanduser("~"), "-maxdepth", "3", "-type", "f", "-perm", "-o+w",
                 "-not", "-path", "*/.cache/*"], timeout=10)
    files = [l for l in out.splitlines() if l.startswith("/")]
    if not files:
        return []
    return [finding("world_writable", "security", "warning",
                    f"{len(files)} file{'s' if len(files) != 1 else ''} in your home folder can be changed by any user",
                    evidence="\n".join(files[:20]),
                    fix=fix("Remove write access for other users",
                            "chmod o-w -- " + " ".join(shlex.quote(f) for f in files[:50]), risk="safe",
                            verify=f"find ~ -maxdepth 3 -type f -perm -o+w -not -path '*/.cache/*'",
                            done_when="nothing is printed"))]


@check("security")
def scanners_installed() -> list[dict]:
    missing = [t for t in ("clamscan", "rkhunter") if not shutil.which(t)]
    if not missing:
        return []
    return [finding("no_scanner", "security", "info", "No virus or rootkit scanner is installed",
                    "Install ClamAV and rkhunter so the deep scan can check your files.",
                    fix=fix("Install ClamAV and rkhunter", f"{ROOT}/scripts/install_security_tools.sh",
                            needs_root=True, risk="moderate", verify="which clamscan rkhunter",
                            done_when="both paths are printed"))]


# ══════════════════════════════════════════════════════════════════════
# Deep scan results (written by scripts/doctor_root.sh)
# ══════════════════════════════════════════════════════════════════════

def parse_clamscan(text: str) -> list[tuple[str, str]]:
    """clamscan -i output → [(file, signature)]"""
    out = []
    for line in text.splitlines():
        m = re.match(r"^(/.+): (.+) FOUND$", line.strip())
        if m:
            out.append((m.group(1), m.group(2)))
    return out


def parse_rkhunter(text: str) -> list[str]:
    return [re.sub(r"^\[[\d:]+\]\s*", "", l).strip() for l in text.splitlines() if "Warning:" in l]


def parse_smart(text: str) -> list[str]:
    """Problems from `smartctl -H -A` and `nvme smart-log` output."""
    problems = []
    if re.search(r"overall-health self-assessment test result: FAILED|SMART Health Status: (?!OK)", text):
        problems.append("the drive's own health test FAILED")
    for key, label in (("critical_warning", "critical warning"), ("media_errors", "media errors")):
        m = re.search(rf"^{key}\s*:\s*(\S+)", text, re.M)
        if m and m.group(1) not in ("0", "0x0", "0x00"):
            problems.append(f"{label}: {m.group(1)}")
    m = re.search(r"^percentage_used\s*:\s*(\d+)%", text, re.M) or re.search(r"Percentage Used:\s+(\d+)%", text)
    if m and int(m.group(1)) >= 90:
        problems.append(f"{m.group(1)}% of its rated write life used")
    m = re.search(r"Reallocated_Sector_Ct.*\s(\d+)\s*$", text, re.M)
    if m and int(m.group(1)) > 0:
        problems.append(f"{m.group(1)} reallocated sectors")
    return problems


def parse_dpkg_verify(text: str) -> list[str]:
    """Package files whose content changed (md5 mismatch) in system program folders."""
    out = []
    for line in text.splitlines():
        m = re.match(r"^(\S{9})\s+(c\s+)?(/\S+)", line)
        if m and m.group(1)[2] == "5" and not m.group(2) and m.group(3).startswith(("/usr/bin", "/usr/sbin", "/bin", "/sbin", "/usr/lib")):
            out.append(m.group(3))
    return out


def deep_findings(results: dict) -> list[dict]:
    """Findings from the root script's outputs: {name: text}."""
    out = []
    infected = parse_clamscan(results.get("clamscan", ""))
    for path, sig in infected:
        q = data_dir("quarantine")
        out.append(finding(f"infected:{path}", "security", "critical", f"Malware found: {os.path.basename(path)} ({sig})",
                           f"In {os.path.dirname(path)}. It's moved to quarantine (not deleted) so you can restore "
                           "it if this is a false alarm.", evidence=f"{path}: {sig}",
                           fix=fix(f"Quarantine {os.path.basename(path)}",
                                   f"mkdir -p {shlex.quote(q)} && mv -- {shlex.quote(path)} {shlex.quote(q)}/ && "
                                   f"chmod 000 {shlex.quote(os.path.join(q, os.path.basename(path)))}",
                                   needs_root=not path.startswith(os.path.expanduser("~")),
                                   verify=f"ls {shlex.quote(os.path.dirname(path))}",
                                   done_when=f"{os.path.basename(path)} is no longer listed")))
    if "clamscan" in results and not infected:
        out.append(finding("clam_clean", "security", "info", "The virus scan found nothing",
                           detail=results.get("clamscan_scope", "")))
    warnings = parse_rkhunter(results.get("rkhunter", ""))
    if warnings:
        out.append(finding("rkhunter", "security", "warning",
                           f"The rootkit check flagged {len(warnings)} thing{'s' if len(warnings) != 1 else ''}",
                           "Most rkhunter warnings after updates are false alarms (changed system files); "
                           "anything about hidden processes or unknown kernel modules deserves a closer look.",
                           evidence="\n".join(warnings[:20])))
    for disk, text in results.get("smart", {}).items():
        problems = parse_smart(text)
        if problems:
            out.append(finding(f"smart:{disk}", "hardware", "critical", f"Disk {disk} is failing: {problems[0]}",
                               "Back up your files now. " + "; ".join(problems), evidence=text[-1500:]))
    ufw = results.get("ufw", "")
    if "Status: inactive" in ufw:
        out.append(finding("firewall_off", "security", "warning", "The firewall is off",
                           fix=fix("Turn the firewall on (blocks incoming connections)", "ufw enable",
                                   needs_root=True, risk="moderate")))
    changed = parse_dpkg_verify(results.get("dpkg_verify", ""))
    if changed:
        out.append(finding("changed_system_files", "security", "warning",
                           f"{len(changed)} system program file{'s were' if len(changed) != 1 else ' was'} changed after install",
                           "Either something modified them (possible tampering) or a manual install replaced them. "
                           "Reinstalling the package restores the original.", evidence="\n".join(changed[:30])))
    return out
