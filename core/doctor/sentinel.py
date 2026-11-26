"""
DEMASCAS — core/doctor/sentinel.py
Notice things when they happen, not every 10 minutes.

Streams (one thread each, restarted if they exit; no extra Python packages):
  udev      `udevadm monitor --udev --property` — devices plugged in, removed, bound to a driver
  journal   `journalctl -f -o json -p warning` — system + kernel warnings and errors, crashes (systemd-coredump)
  network   `nmcli monitor` — connectivity changes
  bluetooth `gdbus monitor --system --dest org.bluez` — devices connecting / disconnecting
  power     `upower --monitor-detail` — on battery, battery low

Every event becomes {at, source, subsystem, signature, severity, title, evidence} in
~/.demascas/doctor/events.db (SQLite, 30 days). Repeats of the same signature are counted, not re-stored.
Listeners (devices.py) get device events; `triage` decides whether a new error is worth a background
investigation (rate-limited, one at a time, only when the model slot is free). `correlate` answers
"what happened just before this broke?" from the change journal, apt's history and the device events.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass, field

from core.utils import data_dir, system_env

KEEP_DAYS = 30
REPEAT_WINDOW = 6 * 3600          # the same signature within this is a repeat (counted, not re-triaged)
TRIAGE_GAP_SUBSYSTEM = 30 * 60    # at most one automatic investigation per subsystem per half hour
TRIAGE_PER_DAY = 6
UDEV_SUBSYSTEMS = ["usb", "sound", "net", "input", "block", "bluetooth", "tty", "drm", "thunderbolt",
                   "video4linux", "hidraw", "printer", "usbmisc", "power_supply", "typec"]


@dataclass
class Event:
    at: float
    source: str
    subsystem: str
    signature: str
    severity: str             # info | warning | error | critical
    title: str
    evidence: dict = field(default_factory=dict)
    count: int = 1


# ══════════════════════════════════════════════════════════════════════
# Parsing — pure functions, tested on recorded streams
# ══════════════════════════════════════════════════════════════════════

def signature(msg: str) -> str:
    from core.doctor.errors import _signature
    return _signature(msg)


def parse_udev(lines: list[str]) -> dict | None:
    """One `udevadm monitor --udev --property` block → {action, devpath, subsystem, props}."""
    head = None
    props = {}
    for line in lines:
        line = line.rstrip("\n")
        m = re.match(r"UDEV\s+\[[\d.]+\]\s+(\w+)\s+(\S+)\s+\((\S+)\)", line)
        if m:
            head = m.groups()
            continue
        if "=" in line and head:
            k, v = line.split("=", 1)
            props[k.strip()] = v.strip()
    if not head:
        return None
    return {"action": head[0], "devpath": head[1], "subsystem": head[2], "props": props}


_UDEV_SUB = {"sound": "audio", "net": "network", "bluetooth": "bluetooth", "input": "device:input", "block": "disk",
             "drm": "display", "tty": "device:serial", "printer": "device:printer", "usbmisc": "device:printer",
             "video4linux": "device:camera", "thunderbolt": "device:dock", "hidraw": "device:input",
             "power_supply": "power", "typec": "device:usb", "usb": "device:usb"}


def udev_event(u: dict, now: float | None = None) -> Event | None:
    """Only the interesting udev events: whole devices added/removed/bound, monitors hot-plugged, power."""
    p = u["props"]
    sub = u["subsystem"]
    act = u["action"]
    if sub == "usb" and p.get("DEVTYPE") not in ("usb_device",) and act in ("add", "remove"):
        return None   # interfaces of a device come with it; one event per device is enough
    if sub == "drm" and act != "change":
        return None
    if sub == "power_supply" and act != "change":
        return None
    if act not in ("add", "remove", "bind", "unbind", "change"):
        return None
    if act == "change" and sub not in ("drm", "power_supply", "block"):
        return None
    name = " ".join(x for x in (p.get("ID_VENDOR_FROM_DATABASE") or p.get("ID_VENDOR", ""),
                                p.get("ID_MODEL_FROM_DATABASE") or p.get("ID_MODEL", "")) if x).replace("_", " ")
    title = f"{name or p.get('NAME', '').strip(chr(34)) or u['devpath'].rsplit('/', 1)[-1]} {act}"
    return Event(at=now or time.time(), source="udev", subsystem=_UDEV_SUB.get(sub, f"device:{sub}"),
                 signature=f"udev:{sub}:{act}:{p.get('ID_VENDOR_ID', '')}:{p.get('ID_MODEL_ID', '')}",
                 severity="info", title=title.strip(), evidence={"action": act, **u})


# journal message → (subsystem, severity bump)
_KERNEL_CRITICAL = re.compile(r"NVRM: Xid|I/O error|EXT4-fs error|BTRFS (error|critical)|Hardware Error|mce:|"
                              r"Out of memory: Killed|oom-kill|Kernel panic|BUG:|general protection fault|"
                              r"nvme.*(timeout|reset)|thermal.*(critical|shutdown)", re.I)
# a kernel WARNING/BUG header — the frames that follow it are one event, not thirty
_KERNEL_HEADER = re.compile(r"^(WARNING: (?:CPU: \d+ PID: \d+ at )?(\S+?\.[ch])(?::\d+)?\b|BUG: .*|Oops: .*)")
_TRACE_FRAME = re.compile(r"^(\?\s*)?[\w.]+\+0x[0-9a-f]+/0x[0-9a-f]+( \[[\w]+\])?$|^</?(TASK|IRQ|NMI)>$|"
                          r"^---\[ end trace|^(RIP|RSP|RAX|RDX|RBP|R1[0-5]|R\d|FS|CS|CR2|Code|Modules linked in|"
                          r"Hardware name|Call Trace|Workqueue|Tainted):?", re.I)
_SUBSYSTEM_BY_TEXT = [
    ("network", re.compile(r"NetworkManager|wpa_supplicant|iwlwifi|rtw\d*|mt7921|ath1\dk|wlan\d|wlp\w+|wlo\d|"
                           r"enp\w+|dhcp|resolved|drivers/net/", re.I)),
    ("bluetooth", re.compile(r"bluetoothd|Bluetooth:|\bbluetooth\b|btusb|hci\d", re.I)),
    ("audio", re.compile(r"pipewire|wireplumber|pulseaudio|snd_|ALSA|sof-audio|hda|default (source|sink)", re.I)),
    ("display", re.compile(r"gnome-shell|mutter|Xwayland|drm|NVRM|nvidia|amdgpu|i915|edid", re.I)),
    ("disk", re.compile(r"nvme|ata\d|sd[a-z]\b|EXT4-fs|BTRFS|I/O error|udisks|mount", re.I)),
    ("power", re.compile(r"upower|battery|ACPI|thermal|suspend|resume|PM:", re.I)),
    ("device:usb", re.compile(r"\busb \d+-[\d.]+:|xhci|usbhid|thunderbolt|typec", re.I)),
    ("performance", re.compile(r"Out of memory|oom|hung task|soft lockup|rcu.*stall|throttl", re.I)),
    ("packages", re.compile(r"dpkg|apt|snapd|flatpak|packagekit", re.I)),
]
_BENIGN = [re.compile(p, re.I) for p in (
    r"gkr-pam: unable to locate daemon control file",
    r"Gtk-WARNING|GLib-GObject-CRITICAL|Gtk-CRITICAL",   # app chatter, not system faults
    r"failed to get a valid DMI|ACPI BIOS Error \(bug\): Could not resolve symbol",
    r"ignoring duplicate|Unknown key name .* in section",
    r"\[DEMASCAS-TEST\]",
    r"^\[UFW (BLOCK|AUDIT|ALLOW)\]",                    # the firewall doing its job
    r"Theme parser error|callbacks suppressed|Could not ask extractor",
    r"NVRM: nv\w*(Check|Assert)\w*Failed\w*:.*NV_ERR_NO_MEMORY",  # VRAM full while a big model loads — expected
    r"assertion .* failed$",                            # GLib assertion chatter from the shell
    r"already registered$",
    r"^-+\[ cut here \]-+$",
)]


def journal_event(j: dict, now: float | None = None) -> Event | None:
    msg = j.get("MESSAGE")
    if isinstance(msg, list):
        msg = bytes(msg).decode(errors="replace")
    msg = str(msg or "").strip()
    if not msg or any(b.search(msg) for b in _BENIGN) or _TRACE_FRAME.search(msg):
        return None
    ident = j.get("SYSLOG_IDENTIFIER") or j.get("_COMM") or ("kernel" if j.get("_TRANSPORT") == "kernel" else "?")
    try:
        prio = int(j.get("PRIORITY", 4))
    except ValueError:
        prio = 4
    sev = "critical" if prio <= 2 else "error" if prio == 3 else "warning"
    if _KERNEL_CRITICAL.search(msg):
        sev = "critical"
    kh = _KERNEL_HEADER.search(msg)
    if kh:
        sev = "error"     # a kernel WARNING: a driver hit a bug — worth a look, its frames are skipped
        if kh.group(2):   # "at drivers/net/wireless/realtek/rtw89/core.c:1234 func+0x…" → which driver
            j = dict(j, _driver_path=kh.group(2))
    text = f"{ident} {j.get('_SYSTEMD_UNIT', '')} {msg} {j.get('_driver_path', '')}"
    sub = "general"
    if ident == "systemd-coredump" or "dumped core" in msg:
        m = re.search(r"\(([\w.+-]+)\) of user", msg)
        sub, sev = (f"app:{m.group(1)}" if m else "general"), "error"
    elif re.search(r"\.service: Failed with result|Failed to start", msg):
        unit = re.search(r"([\w@.-]+\.service)", msg)
        sub = "general"
        for name, rx in _SUBSYSTEM_BY_TEXT:
            if rx.search(text):
                sub = name
                break
        sev = "error"
        if unit:
            text += f" unit={unit.group(1)}"
    else:
        for name, rx in _SUBSYSTEM_BY_TEXT:
            if rx.search(text):
                sub = name
                break
    ts = int(j.get("__REALTIME_TIMESTAMP", 0) or 0) / 1e6 or (now or time.time())
    return Event(at=ts, source="journal", subsystem=sub, signature=f"{ident}:{signature(msg)}", severity=sev,
                 title=msg[:160], evidence={"identifier": ident, "unit": j.get("_SYSTEMD_UNIT", ""),
                                            "message": msg[:600], "priority": prio, "boot": j.get("_BOOT_ID", "")})


def nmcli_event(line: str, now: float | None = None) -> Event | None:
    line = line.strip()
    m = re.match(r"Connectivity is now '(\w+)'", line) or re.match(r"Networkmanager is now in the '(\w+)' state", line)
    if not m:
        m2 = re.match(r"(\S+): (disconnected|unavailable|connection failed.*|deactivating)", line)
        if not m2:
            return None
        return Event(at=now or time.time(), source="nmcli", subsystem="network", signature=f"nm:{m2.group(2)[:30]}",
                     severity="warning", title=f"{m2.group(1)} {m2.group(2)}", evidence={"line": line})
    state = m.group(1)
    sev = "warning" if state in ("none", "limited", "portal", "disconnected", "asleep") else "info"
    return Event(at=now or time.time(), source="nmcli", subsystem="network", signature=f"nm:connectivity:{state}",
                 severity=sev, title=f"network connectivity is now {state}", evidence={"line": line})


def bluez_event(line: str, now: float | None = None) -> Event | None:
    m = re.search(r"(/org/bluez/hci\d+/dev_([0-9A-F_]{17})).*'Connected': <(true|false)>", line)
    if not m:
        return None
    mac = m.group(2).replace("_", ":")
    on = m.group(3) == "true"
    return Event(at=now or time.time(), source="bluez", subsystem="bluetooth",
                 signature=f"bt:{'connected' if on else 'disconnected'}:{mac}", severity="info",
                 title=f"Bluetooth device {mac} {'connected' if on else 'disconnected'}",
                 evidence={"mac": mac, "connected": on})


def upower_event(block: str, now: float | None = None) -> Event | None:
    if "battery" not in block:
        return None
    pct = re.search(r"percentage:\s+([\d.]+)%", block)
    state = re.search(r"state:\s+([\w-]+)", block)
    if not pct or not state:
        return None
    p = float(pct.group(1))
    if state.group(1) == "discharging" and p <= 10:
        return Event(at=now or time.time(), source="upower", subsystem="power", signature="power:battery_low",
                     severity="warning", title=f"battery at {p:.0f}% and discharging",
                     evidence={"percentage": p, "state": state.group(1)})
    return None


# ══════════════════════════════════════════════════════════════════════
# The event store
# ══════════════════════════════════════════════════════════════════════

class Store:
    def __init__(self, path: str | None = None):
        self.path = path or os.path.join(data_dir("doctor"), "events.db")
        self.lock = threading.Lock()
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, at REAL, last_at REAL,
                          source TEXT, subsystem TEXT, signature TEXT, severity TEXT, title TEXT, evidence TEXT,
                          count INTEGER DEFAULT 1, handled TEXT DEFAULT '')""")
            db.execute("CREATE INDEX IF NOT EXISTS ev_sig ON events(signature, last_at)")
            db.execute("CREATE INDEX IF NOT EXISTS ev_at ON events(at)")

    def _db(self):
        return sqlite3.connect(self.path, timeout=10)

    def add(self, ev: Event) -> tuple[int, bool]:
        """(row id, new) — a repeat of a recent signature bumps its count instead."""
        with self.lock, self._db() as db:
            row = db.execute("SELECT id FROM events WHERE signature=? AND last_at>? ORDER BY id DESC LIMIT 1",
                             (ev.signature, ev.at - REPEAT_WINDOW)).fetchone()
            if row and ev.source not in ("udev", "bluez"):   # device plugs are each their own event
                db.execute("UPDATE events SET count=count+1, last_at=? WHERE id=?", (ev.at, row[0]))
                return row[0], False
            cur = db.execute("INSERT INTO events (at,last_at,source,subsystem,signature,severity,title,evidence) "
                             "VALUES (?,?,?,?,?,?,?,?)", (ev.at, ev.at, ev.source, ev.subsystem, ev.signature,
                                                          ev.severity, ev.title, json.dumps(ev.evidence)[:20000]))
            return cur.lastrowid, True

    def mark(self, rid: int, handled: str) -> None:
        with self.lock, self._db() as db:
            db.execute("UPDATE events SET handled=? WHERE id=?", (handled[:200], rid))

    def recent(self, since: float, subsystem: str | None = None, source: str | None = None,
               min_severity: str | None = None, limit: int = 200) -> list[dict]:
        q = "SELECT id,at,last_at,source,subsystem,signature,severity,title,evidence,count,handled FROM events WHERE last_at>=?"
        args: list = [since]
        if subsystem:
            q += " AND subsystem LIKE ?"
            args.append(subsystem.rstrip("*") + "%")
        if source:
            q += " AND source=?"
            args.append(source)
        if min_severity:
            levels = ["critical", "error", "warning", "info"]
            q += f" AND severity IN ({','.join('?' * (levels.index(min_severity) + 1))})"
            args += levels[:levels.index(min_severity) + 1]
        q += " ORDER BY last_at DESC LIMIT ?"
        args.append(limit)
        with self._db() as db:
            rows = db.execute(q, args).fetchall()
        keys = ["id", "at", "last_at", "source", "subsystem", "signature", "severity", "title", "evidence", "count", "handled"]
        out = []
        for r in rows:
            d = dict(zip(keys, r))
            try:
                d["evidence"] = json.loads(d["evidence"] or "{}")
            except ValueError:
                d["evidence"] = {}
            out.append(d)
        return out

    def prune(self, now: float | None = None) -> int:
        with self.lock, self._db() as db:
            return db.execute("DELETE FROM events WHERE last_at<?", ((now or time.time()) - KEEP_DAYS * 86400,)).rowcount


# ══════════════════════════════════════════════════════════════════════
# What happened just before?
# ══════════════════════════════════════════════════════════════════════

def apt_history(since: float, path: str = "/var/log/apt/history.log") -> list[dict]:
    """Package runs from apt's history log since a time: [{at, command, packages}]."""
    out = []
    try:
        text = open(path, errors="replace").read()
    except OSError:
        return out
    for block in text.split("\n\n"):
        m = re.search(r"Start-Date: (\d{4}-\d\d-\d\d\s+\d\d:\d\d:\d\d)", block)
        if not m:
            continue
        at = time.mktime(time.strptime(re.sub(r"\s+", " ", m.group(1)), "%Y-%m-%d %H:%M:%S"))
        if at < since:
            continue
        cmd = re.search(r"Commandline: (.*)", block)
        pk = re.findall(r"^(Install|Upgrade|Remove|Purge): (.*)$", block, re.M)
        names = []
        for _, lst in pk:
            names += re.findall(r"([\w.+-]+):\w+ \(", lst)
        out.append({"at": at, "command": cmd.group(1) if cmd else "", "packages": names[:30],
                    "kernel": any(n.startswith(("linux-image", "linux-modules", "nvidia")) for n in names)})
    return out


def correlate(ev: dict | Event, store: Store, window: float = 1800, apt_path: str = "/var/log/apt/history.log",
              changes=None) -> list[str]:
    """Plain sentences about what changed in the `window` before this event."""
    at = ev.at if isinstance(ev, Event) else ev["at"]
    since = at - window
    lines = []
    for a in apt_history(since, apt_path):
        if a["at"] <= at:
            what = ", ".join(a["packages"][:5]) or a["command"][:80]
            lines.append(f"{int((at - a['at']) / 60)} min before: packages changed ({what})"
                         + (" — including the kernel/driver" if a["kernel"] else ""))
    if changes is None:
        try:
            from core.safety import journal
            changes = journal.all_entries(since)
        except Exception:
            changes = []
    for c in changes:
        if c.get("at", 0) <= at:
            lines.append(f"{int((at - c['at']) / 60)} min before: DEMASCAS changed something ({c.get('title', '')[:80]}, "
                         f"{c.get('status')})")
    for d in store.recent(since, source="udev", limit=20):
        if d["at"] <= at and d["evidence"].get("action") in ("add", "remove"):
            lines.append(f"{int((at - d['at']) / 60)} min before: {d['title']}")
    return lines[:12]


# ══════════════════════════════════════════════════════════════════════
# Triage: is a new error worth a background investigation?
# ══════════════════════════════════════════════════════════════════════

SAME_SIGNATURE_GAP = 7 * 86400   # one automatic investigation per message per week (it remembers across restarts)


class Triage:
    def __init__(self, start=None, slot_busy=None, clock=time.time, memory_path: str | None = None):
        self.start, self.slot_busy, self.clock = start, slot_busy, clock
        self.last_by_sub: dict[str, float] = {}
        self.today: list[float] = []
        self.memory_path = memory_path
        self.by_sig: dict[str, float] = {}
        if memory_path:
            try:
                with open(memory_path) as f:
                    self.by_sig = json.load(f)
            except (OSError, ValueError):
                self.by_sig = {}

    def _remember(self, sig: str) -> None:
        self.by_sig[sig] = self.clock()
        if self.memory_path:
            try:
                cut = self.clock() - SAME_SIGNATURE_GAP
                self.by_sig = {k: v for k, v in self.by_sig.items() if v > cut}
                with open(self.memory_path, "w") as f:
                    json.dump(self.by_sig, f)
            except OSError:
                pass

    def decide(self, ev: Event, new: bool) -> str:
        """'investigate' | a reason it doesn't."""
        if ev.severity not in ("error", "critical"):
            return "not an error"
        if not new:
            return "a repeat"
        if ev.subsystem in ("general",) and ev.severity != "critical":
            return "too vague on its own"
        now = self.clock()
        # the same kernel warning comes back every boot: one investigation of it a week is enough (each one used the
        # 35B for minutes and concluded the same)
        if ev.signature in self.by_sig and now - self.by_sig[ev.signature] < SAME_SIGNATURE_GAP:
            return "investigated this same message this week"
        last = self.last_by_sub.get(ev.subsystem)
        if last is not None and now - last < TRIAGE_GAP_SUBSYSTEM:
            return "looked at this part recently"
        self.today = [t for t in self.today if now - t < 86400]
        if len(self.today) >= TRIAGE_PER_DAY:
            return "enough automatic investigations today"
        if self.slot_busy and self.slot_busy():
            return "the thinking slot is busy"
        return "investigate"

    def handle(self, ev: Event, new: bool) -> str:
        verdict = self.decide(ev, new)
        if verdict == "investigate" and self.start:
            if ev.signature:
                self._remember(ev.signature)
            self.last_by_sub[ev.subsystem] = self.clock()
            self.today.append(self.clock())
            sub = ev.subsystem if ev.subsystem != "general" else ""
            symptom = (f"{sub}: " if sub else "") + f"{ev.title} (noticed in the {ev.source} log)"
            res = self.start(symptom)
            if isinstance(res, str) and res.startswith("I'm still investigating"):
                return "another investigation is running"
        return verdict


# ══════════════════════════════════════════════════════════════════════
# The streams
# ══════════════════════════════════════════════════════════════════════

def _spawn(argv: list[str]):
    return subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1,
                            env=system_env(), errors="replace")


class Sentinel:
    def __init__(self, store: Store | None = None, triage: Triage | None = None, spawn=_spawn, clock=time.time):
        self.store = store or Store()
        self.triage = triage or Triage()
        self.spawn, self.clock = spawn, clock
        self.listeners: list = []        # fn(event, new) — devices.py subscribes
        self.last_seen: dict[str, float] = {}
        self.stop = threading.Event()

    def emit(self, ev: Event | None) -> None:
        if not ev:
            return
        self.last_seen[ev.source] = self.clock()
        rid, new = self.store.add(ev)
        for fn in list(self.listeners):
            try:
                fn(ev, new)
            except Exception as e:
                print(f"[🩺 SENTINEL] listener: {type(e).__name__}: {e}")
        if ev.source != "udev":
            verdict = self.triage.handle(ev, new)
            if verdict == "investigate":
                self.store.mark(rid, "investigating")
                print(f"[🩺 SENTINEL] investigating: {ev.title[:100]}")

    # each stream: argv + a feeder that turns its output into events
    def _udev(self, out):
        block: list[str] = []
        for line in out:
            if line.strip():
                block.append(line)
                continue
            u = parse_udev(block)
            block = []
            if u:
                self.emit(udev_event(u, self.clock()))

    def _journal(self, out):
        for line in out:
            try:
                self.emit(journal_event(json.loads(line), self.clock()))
            except ValueError:
                continue

    def _lines(self, fn):
        def feed(out):
            for line in out:
                self.emit(fn(line, self.clock()))
        return feed

    def _upower(self, out):
        block = []
        for line in out:
            if line.strip():
                block.append(line)
                continue
            self.emit(upower_event("".join(block), self.clock()))
            block = []

    def streams(self) -> dict:
        sub = sum((["--subsystem-match", s] for s in UDEV_SUBSYSTEMS), [])
        return {
            "udev": (["udevadm", "monitor", "--udev", "--property"] + sub, self._udev),
            "journal": (["journalctl", "-f", "-o", "json", "-p", "warning", "-n", "0", "-q"], self._journal),
            "network": (["nmcli", "monitor"], self._lines(nmcli_event)),
            "bluetooth": (["gdbus", "monitor", "--system", "--dest", "org.bluez"], self._lines(bluez_event)),
            "power": (["upower", "--monitor-detail"], self._upower),
        }

    def _run(self, name: str, argv: list[str], feed) -> None:
        backoff = 2
        while not self.stop.is_set():
            try:
                p = self.spawn(argv)
            except OSError as e:
                print(f"[🩺 SENTINEL] {name}: can't start ({e}) — not watching it")
                return
            started = self.clock()
            try:
                feed(p.stdout)
            except Exception as e:
                print(f"[🩺 SENTINEL] {name}: {type(e).__name__}: {e}")
            finally:
                try:
                    p.kill()
                except Exception:
                    pass
            if self.stop.wait(backoff):
                return
            backoff = 2 if self.clock() - started > 60 else min(backoff * 2, 300)

    def start(self) -> None:
        for name, (argv, feed) in self.streams().items():
            threading.Thread(target=self._run, args=(name, argv, feed), name=f"sentinel-{name}", daemon=True).start()

    def coverage(self) -> list[dict]:
        """What is watched and when it last said something."""
        now = self.clock()
        return [{"stream": n, "command": " ".join(a[:3]),
                 "last_event": (f"{int(now - self.last_seen[n])} s ago" if n in self.last_seen else "nothing yet")}
                for n, (a, _) in self.streams().items()]


SENTINEL: Sentinel | None = None


def start() -> Sentinel | None:
    """Started by the tool server (not under DEMASCAS_NO_UI or DEMASCAS_SENTINEL=0)."""
    global SENTINEL
    if os.environ.get("DEMASCAS_NO_UI") == "1" or os.environ.get("DEMASCAS_SENTINEL") == "0" or SENTINEL:
        return SENTINEL
    from core.doctor import investigate
    from core.specialists import slot

    def begin(symptom):
        return investigate.troubleshoot(symptom, origin="sentinel")
    SENTINEL = Sentinel(triage=Triage(start=begin, slot_busy=slot.SLOT.busy,
                                      memory_path=os.path.join(data_dir("doctor"), "triaged.json")))
    SENTINEL.store.prune()
    SENTINEL.start()
    try:
        from core.doctor import devices
        devices.attach(SENTINEL)
    except Exception as e:
        print(f"[🩺 SENTINEL] devices: {e}")
    return SENTINEL


def watch_report() -> str:
    """'What are you watching?'"""
    from core.doctor import _CHECKS, _load_checks
    _load_checks()
    s = SENTINEL
    live = ", ".join(f"{c['stream']} ({c['last_event']})" for c in s.coverage()) if s else "not running"
    checks = sorted({c["area"] for c in _CHECKS})
    recent = s.store.recent(time.time() - 86400, min_severity="error", limit=5) if s else []
    tail = ("; today's notable: " + "; ".join(r["title"][:60] for r in recent)) if recent else ""
    return (f"Live streams: {live}. Plus {len(_CHECKS)} checks across {', '.join(checks)} "
            f"(the important ones every 10 minutes){tail}.")
