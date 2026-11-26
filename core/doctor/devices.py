"""
DEMASCAS — core/doctor/devices.py
What is this thing I just plugged in, and does it work?

  identify(sysfs device dir | udev props) → {cls, name, vendor_id, product_id, interfaces[{cls, driver, wants}]}
  health(info)  → {ok, problems[], details[]} per class: the driver is bound AND the device shows up
                  where it should (a PipeWire node, a NetworkManager device, a mount, /dev/ttyACM* you can
                  open, a v4l2 node, a CUPS queue…)
  whats_connected() → a short spoken list; device_status(name) → one device's health

A plugged-in device that doesn't work starts an investigation tagged `device:<class>` with this evidence.
Each device seen is remembered in ~/.demascas/devices.json (name, class, last good, fixes that worked,
what you said yes/no to). Phones (Android/iPhone) and other computers get everyday offers through the
announcements ("import the new photos?"), muted after two no's like every other suggestion.
"""

from __future__ import annotations

import glob
import grp
import json
import os
import re
import subprocess
import threading
import time

from core.utils import data_dir, system_env

SYS_USB = "/sys/bus/usb/devices"
SETTLE = 3.0          # seconds after a plug for drivers to bind before judging
APPLE = "05ac"
# USB interface classes
IFACE = {"01": "audio", "02": "comm", "03": "hid", "05": "physical", "06": "image", "07": "printer", "08": "storage",
         "09": "hub", "0a": "cdc-data", "0b": "smartcard", "0e": "video", "0f": "health", "10": "av", "e0": "wireless",
         "ef": "misc", "fe": "app-specific", "ff": "vendor"}
SERIAL_DRIVERS = {"cdc_acm", "ch341", "cp210x", "ftdi_sio", "pl2303", "usbserial"}
TETHER_DRIVERS = {"rndis_host", "cdc_ether", "cdc_ncm", "ipheth", "cdc_mbim"}


def _sh(argv: list[str], timeout: float = 8) -> tuple[int, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=system_env(),
                           stdin=subprocess.DEVNULL, errors="replace")
        return p.returncode, (p.stdout + p.stderr)
    except (OSError, subprocess.SubprocessError) as e:
        return 127, str(e)


def _read(path: str) -> str:
    try:
        with open(path, errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def resolve_alias(modalias: str, sh=_sh) -> list[str]:
    if not modalias:
        return []
    code, out = sh(["modprobe", "--resolve-alias", modalias])
    return sorted({m for m in out.split() if re.fullmatch(r"[\w-]+", m)}) if code == 0 else []


# ══════════════════════════════════════════════════════════════════════
# Identify
# ══════════════════════════════════════════════════════════════════════

def identify_usb(devdir: str, sh=_sh) -> dict:
    """A USB device's sysfs folder → what it is and which drivers took (or should take) each interface."""
    base = os.path.basename(devdir)
    vid, pid = _read(f"{devdir}/idVendor"), _read(f"{devdir}/idProduct")
    name = " ".join(x for x in (_read(f"{devdir}/manufacturer"), _read(f"{devdir}/product")) if x)
    ifaces = []
    for i in sorted(glob.glob(f"{devdir}/{base}:*")):
        drv = os.path.basename(os.readlink(f"{i}/driver")) if os.path.islink(f"{i}/driver") else ""
        alias = _read(f"{i}/modalias")
        ifaces.append({"id": os.path.basename(i), "cls": IFACE.get(_read(f"{i}/bInterfaceClass").lower(), "?"),
                       "driver": drv, "wants": [] if drv else resolve_alias(alias, sh), "modalias": alias})
    info = {"bus": "usb", "path": devdir, "id": f"{vid}:{pid}", "vendor_id": vid, "product_id": pid,
            "name": name or f"USB device {vid}:{pid}", "serial": _read(f"{devdir}/serial"),
            "speed": _read(f"{devdir}/speed"), "power": _read(f"{devdir}/power/control"), "interfaces": ifaces}
    info["cls"] = classify(info)
    return info


def classify(info: dict) -> str:
    drivers = {i["driver"] for i in info["interfaces"]} | {w for i in info["interfaces"] for w in i["wants"]}
    classes = {i["cls"] for i in info["interfaces"]}
    name = info["name"].lower()
    if info["vendor_id"] == APPLE and re.search(r"iphone|ipad|ipod", name) or "ipheth" in drivers:
        return "iphone"
    if "hub" in classes and len(classes) == 1:
        return "hub"
    if re.search(r"\b(android|pixel|galaxy|oneplus|xiaomi|redmi|poco|oppo|vivo|realme|motorola|nokia|nothing phone)\b",
                 name) or ({"vendor", "app-specific"} & classes and "image" in classes):
        return "android"
    if drivers & SERIAL_DRIVERS:
        return "serial"
    if drivers & TETHER_DRIVERS:
        return "tether"
    if "storage" in classes or "uas" in drivers or "usb-storage" in drivers:
        return "storage"
    if "audio" in classes:
        return "audio"
    if "video" in classes:
        return "camera"
    if "printer" in classes:
        return "printer"
    if "wireless" in classes or "btusb" in drivers:
        return "bluetooth"
    if "hid" in classes:
        return "input"
    if "comm" in classes or "cdc-data" in classes:
        return "serial"
    return "other"


def usb_devices(sh=_sh, root: str = SYS_USB) -> list[dict]:
    out = []
    for d in sorted(glob.glob(f"{root}/*")):
        b = os.path.basename(d)
        if ":" in b or b.startswith("usb") or not os.path.exists(f"{d}/idVendor"):
            continue
        out.append(identify_usb(d, sh))
    return out


# ══════════════════════════════════════════════════════════════════════
# Health: the driver is bound and the device shows up where it should
# ══════════════════════════════════════════════════════════════════════

def _children(devdir: str, pattern: str, depth: int = 8) -> list[str]:
    """Names matching `parent/name*` below a device folder. sysfs is full of symlink loops, so this walks
    real directories only, a few levels deep (never glob '**' in /sys)."""
    import fnmatch
    parent, _, leaf = pattern.rpartition("/")
    out = []
    base_depth = devdir.rstrip("/").count("/")
    for here, dirs, _files in os.walk(devdir, followlinks=False):
        if here.count("/") - base_depth >= depth:
            dirs[:] = []
        if parent and os.path.basename(here) != parent:
            continue
        out += [d for d in dirs if fnmatch.fnmatch(d, leaf)]
    return sorted(out)


def health(info: dict, sh=_sh, kernel_lines: list[str] | None = None) -> dict:
    probs, details = [], []
    for i in info["interfaces"]:
        if not i["driver"] and i["wants"]:
            probs.append(f"interface {i['id']} ({i['cls']}) has no driver, but the {', '.join(i['wants'])} "
                         f"driver should take it (not loaded?)")
    cls, d = info["cls"], info["path"]
    if cls == "storage":
        blocks = _children(d, "block/sd*") + _children(d, "block/nvme*")
        if not blocks:
            probs.append("no disk appeared for it")
        else:
            code, out = sh(["lsblk", "-no", "NAME,FSTYPE,MOUNTPOINT", f"/dev/{blocks[0]}"])
            details.append(out.strip()[:300])
            if code == 0 and not re.search(r"\S+\s+\S+\s+/", out) and "crypto" not in out:
                details.append("not mounted yet (that's normal until you open it)")
    elif cls == "serial":
        ttys = _children(d, "tty/tty*")
        if not ttys:
            probs.append("no serial port (/dev/ttyACM* or ttyUSB*) appeared")
        else:
            dev = f"/dev/{ttys[0]}"
            details.append(dev)
            if os.path.exists(dev) and not os.access(dev, os.R_OK | os.W_OK):
                try:
                    group = grp.getgrgid(os.stat(dev).st_gid).gr_name
                except (KeyError, OSError):
                    group = "?"
                probs.append(f"{dev} belongs to the '{group}' group and you can't open it "
                             f"(add yourself to '{group}', or a udev rule for this board)")
    elif cls == "camera":
        if not _children(d, "video4linux/video*"):
            probs.append("no camera device (/dev/video*) appeared")
    elif cls == "audio":
        code, out = sh(["wpctl", "status"])
        words = [w for w in re.findall(r"[A-Za-z]{3,}", info["name"]) if w.lower() not in ("usb", "audio", "inc", "ltd")]
        if code == 0 and words and not any(w.lower() in out.lower() for w in words[:3]):
            probs.append("it isn't listed as a sound device in PipeWire")
    elif cls == "tether":
        code, out = sh(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "device"])
        nets = _children(d, "net/*")
        if not nets:
            probs.append("no network interface appeared (USB tethering may be off on the phone)")
        elif nets[0] not in out:
            probs.append(f"{nets[0]} isn't managed by NetworkManager")
        else:
            details.append(next((l for l in out.splitlines() if l.startswith(nets[0])), ""))
    elif cls == "printer":
        code, out = sh(["lpstat", "-v"])
        if code == 0 and "usb://" not in out:
            probs.append("no printer queue exists for it yet (it may need adding in Settings → Printers)")
    elif cls == "iphone":
        code, out = sh(["systemctl", "is-active", "usbmuxd"])
        if "active" not in out:
            probs.append("usbmuxd (the iPhone connection service) isn't running")
        if not glob.glob("/usr/bin/idevicepair"):
            details.append("iPhone tools (libimobiledevice-utils, ifuse) aren't installed — I can install them")
    elif cls == "android":
        code, out = sh(["gio", "mount", "-li"])
        if "mtp" not in out.lower() and "gphoto2" not in out.lower():
            details.append("no file access yet — on the phone, choose 'File transfer' in the USB notification")
    elif cls == "input":
        if not _children(d, "input/input*"):
            probs.append("no input device appeared")
    for line in kernel_lines or []:
        if re.search(r"firmware|fw.*(fail|error)|descriptor read|device not accepting address|over-current|"
                     r"unable to enumerate|disabled by hub", line, re.I):
            probs.append(f"kernel: {line.strip()[:160]}")
    return {"ok": not probs, "problems": probs, "details": [x for x in details if x]}


# ══════════════════════════════════════════════════════════════════════
# Memory of devices
# ══════════════════════════════════════════════════════════════════════

def _db_path() -> str:
    return os.path.join(data_dir(), "devices.json")


def load_db() -> dict:
    try:
        with open(_db_path()) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_db(db: dict) -> None:
    tmp = _db_path() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(db, f, indent=1)
    os.replace(tmp, _db_path())


def key_of(info: dict) -> str:
    return f"{info['id']}:{info.get('serial') or ''}"


def remember(info: dict, h: dict, now: float | None = None) -> dict:
    db = load_db()
    k = key_of(info)
    e = db.setdefault(k, {"name": info["name"], "cls": info["cls"], "first_seen": now or time.time(), "seen": 0,
                          "fixes": [], "said_no": 0})
    e.update(name=info["name"], cls=info["cls"], last_seen=now or time.time(), seen=e.get("seen", 0) + 1)
    if h["ok"]:
        e["last_good"] = now or time.time()
    save_db(db)
    return e


# ══════════════════════════════════════════════════════════════════════
# Plug events (from the sentinel)
# ══════════════════════════════════════════════════════════════════════

OFFERS = {
    "android": ("Your phone is connected. Want me to copy the new photos to your Pictures folder?", "phone_import_photos"),
    "iphone": ("Your iPhone is connected. Want me to copy the new photos to your Pictures folder?", "phone_import_photos"),
    "storage": ("A USB drive was plugged in. Want me to scan it for viruses?", "scan_usb_drive"),
}


class Watcher:
    def __init__(self, sh=_sh, start_investigation=None, announce=None, kernel_since=None, clock=time.time,
                 settle: float = SETTLE, sys_root: str = "/sys"):
        self.sh, self.start, self.announce, self.clock, self.settle = sh, start_investigation, announce, clock, settle
        self.kernel_since = kernel_since or self._kernel_since
        self.sys_root = sys_root
        self.last: dict | None = None

    def _kernel_since(self, since: float) -> list[str]:
        code, out = self.sh(["journalctl", "-k", "--since", f"@{int(since)}", "-o", "cat", "--no-pager", "-q"])
        return out.splitlines()[-40:] if code == 0 else []

    def on_event(self, ev, new: bool) -> None:
        if ev.source != "udev" or ev.evidence.get("subsystem") != "usb" or ev.evidence.get("action") != "add":
            return
        threading.Thread(target=self.check_plug, args=(ev,), daemon=True).start()

    def check_plug(self, ev) -> dict | None:
        time.sleep(self.settle)
        devdir = self.sys_root + ev.evidence.get("devpath", "")
        if not os.path.exists(f"{devdir}/idVendor"):
            return None
        info = identify_usb(devdir, self.sh)
        if info["cls"] == "hub":
            return None
        h = health(info, self.sh, self.kernel_since(ev.at - 5))
        entry = remember(info, h, self.clock())
        self.last = {"info": info, "health": h}
        print(f"[🔌 DEVICES] {info['name']} ({info['cls']}): {'ok' if h['ok'] else '; '.join(h['problems'])}")
        if not h["ok"] and self.start:
            self.start(f"device:{info['cls']}: {info['name']} ({info['id']}) was plugged in but "
                       f"{h['problems'][0]}")
        elif h["ok"] and self.announce and info["cls"] in OFFERS and entry.get("said_no", 0) < 2 \
                and entry["seen"] > 0:
            text, tool = OFFERS[info["cls"]]
            self.announce(text, pending_tool=tool, pending_args={"device": key_of(info)},
                          decline_tool="device_said_no", decline_args={"device": key_of(info)})
        return {"info": info, "health": h}


def said_no(device: str) -> str:
    db = load_db()
    if device in db:
        db[device]["said_no"] = db[device].get("said_no", 0) + 1
        save_db(db)
    return "Okay."


_watcher: Watcher | None = None


def attach(sentinel) -> None:
    global _watcher
    from core import announcements
    from core.doctor import investigate
    _watcher = Watcher(start_investigation=lambda s: investigate.troubleshoot(s, origin="sentinel"),
                       announce=announcements.push)
    sentinel.listeners.append(_watcher.on_event)


# ══════════════════════════════════════════════════════════════════════
# Voice tools
# ══════════════════════════════════════════════════════════════════════

def _bt_connected(sh=_sh) -> list[str]:
    code, out = sh(["bluetoothctl", "devices", "Connected"])
    return [m.group(1) for m in re.finditer(r"Device \S+ (.+)", out)] if code == 0 else []


def _monitors(root: str = "/sys/class/drm") -> list[str]:
    out = []
    for st in glob.glob(f"{root}/card*-*/status"):
        if _read(st) == "connected":
            out.append(os.path.basename(os.path.dirname(st)).split("-", 1)[1])
    return out


def whats_connected(sh=_sh) -> str:
    devs = [d for d in usb_devices(sh) if d["cls"] not in ("hub",)]
    internal = re.compile(r"bluetooth radio|true vision|integrated|fingerprint|webcam", re.I)
    ext = [d for d in devs if not internal.search(d["name"])]
    parts = []
    if ext:
        parts.append("USB: " + ", ".join(f"{d['name']} ({d['cls']})" for d in ext))
    bt = _bt_connected(sh)
    if bt:
        parts.append("Bluetooth: " + ", ".join(bt))
    mons = [m for m in _monitors() if not m.startswith("eDP")]
    if mons:
        parts.append("external screens: " + ", ".join(mons))
    if not parts:
        return "Nothing external is connected — just the built-in camera, Bluetooth and screen."
    return "Connected right now — " + "; ".join(parts) + "."


def device_status(name: str = "", sh=_sh) -> str:
    """'Is my phone working?' / 'why isn't my Arduino showing up?'"""
    devs = [d for d in usb_devices(sh) if d["cls"] != "hub"]
    words = [w for w in re.findall(r"\w+", (name or "").lower()) if w not in ("my", "the", "is", "working", "why")]
    pick = [d for d in devs if any(w in (d["name"] + " " + d["cls"]).lower() for w in words)] if words else devs
    if not pick:
        known = [v for v in load_db().values() if any(w in (v["name"] + " " + v["cls"]).lower() for w in words)]
        if known:
            return (f"I don't see {known[0]['name']} connected right now. Plug it in and I'll check it "
                    f"(if it is plugged in, try another cable or port — some cables only charge).")
        return "I don't see that connected. Plug it in and I'll check it as soon as it appears."
    out = []
    for d in pick[:3]:
        h = health(d, sh)
        out.append(f"{d['name']}: " + ("working" + (f" ({h['details'][0]})" if h["details"] else "")
                                       if h["ok"] else "problem — " + "; ".join(h["problems"][:2])))
    return " ".join(out)
