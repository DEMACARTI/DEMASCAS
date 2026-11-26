"""
DEMASCAS — core/doctor/hwmap.py
Which driver runs each piece of hardware, which other drivers could, and whether the hardware actually works
through it — the evidence a "the built-in X doesn't work" problem needs and logs never contain.

  pci_devices(classes)   PCI functions with ids, revision, subsystem, the driver in use (+ its description), every
                         driver whose alias matches (candidates), and what it produced (sound cards, network
                         interfaces, display outputs)
  usb_devices(classes)   the same for USB interfaces (Bluetooth adapters, cameras, USB audio)
  driver_gaps(area)      hardware whose driver produced nothing usable — or that has no driver although one exists
                         (e.g. an audio coprocessor held by a power-management-only driver: no microphone)
  map_text(area)         all of it as one evidence item for the troubleshooter (+ per-area extras: codec mic pins
                         and capture devices for sound, firmware-load errors, the board/model for DMI quirks)
  hardware_query(gap)    a web search that names the exact hardware (ids, revision, board) instead of a symptom
"""

from __future__ import annotations

import glob
import os
import re
import subprocess

from core.utils import system_env

AUDIO_CLASSES = ("0401", "0403", "0480")      # multimedia audio, HD audio, other multimedia (AMD ACP, Intel DSP)
PCI = "/sys/bus/pci/devices"
USB = "/sys/bus/usb/devices"

# area → (PCI class prefixes, USB interface classes, what a working device produces under its sysfs node)
AREAS = {
    "audio": (AUDIO_CLASSES, ("01",), "sound"),
    "network": (("0200", "0280"), ("e0:01:03",), "net"),      # ethernet, wireless (+ USB Wi-Fi as RNDIS-ish e0)
    "bluetooth": ((), ("e0:01:01",), "bluetooth"),
    "display": (("0300", "0302", "0380"), (), "drm"),
    "camera": ((), ("0e",), "video4linux"),
}
SUBSYSTEM_AREA = {"mic": "audio", "audio": "audio", "self:stt": "audio", "self:tts": "audio", "network": "network",
                  "bluetooth": "bluetooth", "display": "display", "device:camera": "camera", "device:audio": "audio",
                  "device:bluetooth": "bluetooth"}


def _read(p: str) -> str:
    try:
        with open(p, errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def _sh(argv, timeout=8) -> str:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=system_env(),
                              stdin=subprocess.DEVNULL, errors="replace").stdout
    except (OSError, subprocess.SubprocessError):
        return ""


_desc_cache: dict[str, str] = {}


def describe(module: str) -> str:
    if module not in _desc_cache:
        lines = _sh(["modinfo", "-F", "description", module]).strip().splitlines()
        _desc_cache[module] = lines[0] if lines else ""
    return _desc_cache[module]


def _names(addr: str) -> str:
    out = _sh(["lspci", "-s", addr])
    return out.split(" ", 1)[1].strip() if " " in out else ""


def _cards_under(devpath: str) -> list[str]:
    real = os.path.realpath(devpath)
    cards = []
    for c in glob.glob("/sys/class/sound/card*"):
        if os.path.realpath(os.path.join(c, "device")).startswith(real):
            cards.append(f"{os.path.basename(c)} ({_read(os.path.join(c, 'id'))})")
    return cards


def _produced(devpath: str, what: str) -> list[str]:
    """What a working driver creates for the device: sound cards, network interfaces, DRM outputs, hci, video."""
    if what == "sound":
        return _cards_under(devpath)
    found = []
    real = os.path.realpath(devpath)
    for d in glob.glob(os.path.join(real, what, "*")) + glob.glob(os.path.join(real, "*", what, "*")):
        found.append(os.path.basename(d))
    return sorted(set(found))


def _candidates(alias: str, drv: str) -> list[str]:
    cands = sorted(set(_sh(["modprobe", "--resolve-alias", alias]).split())) if alias else []
    return [c for c in cands if c.replace("-", "_") != drv.replace("-", "_")]


def pci_devices(classes=AUDIO_CLASSES, root: str = PCI, sh=None, produces: str = "sound") -> list[dict]:
    out = []
    for d in sorted(glob.glob(f"{root}/*")):
        cls = _read(f"{d}/class")[2:6]
        if classes and not any(cls.startswith(c) for c in classes):
            continue
        drv = os.path.basename(os.readlink(f"{d}/driver")) if os.path.islink(f"{d}/driver") else ""
        addr = os.path.basename(d)
        made = _produced(d, produces)
        out.append({"bus": "pci", "addr": addr, "class": cls, "name": _names(addr),
                    "id": f"{_read(f'{d}/vendor')[2:]}:{_read(f'{d}/device')[2:]}",
                    "subsystem": f"{_read(f'{d}/subsystem_vendor')[2:]}:{_read(f'{d}/subsystem_device')[2:]}",
                    "revision": _read(f"{d}/revision"), "driver": drv,
                    "driver_desc": describe(drv.replace("-", "_")) if drv else "",
                    "candidates": _candidates(_read(f"{d}/modalias"), drv),
                    "produces": produces, "made": made, "cards": made if produces == "sound" else []})
    return out


def usb_devices(classes=(), root: str = USB, produces: str = "sound") -> list[dict]:
    """USB interfaces of the given class[:subclass[:protocol]] (one entry per device)."""
    out, seen = [], set()
    for itf in sorted(glob.glob(f"{root}/*:*")):
        cls = ":".join(_read(f"{itf}/bInterface{k}") for k in ("Class", "SubClass", "Protocol"))
        if classes and not any(cls.startswith(c) for c in classes):
            continue
        dev = itf.rsplit(":", 1)[0]
        if dev in seen:
            continue
        seen.add(dev)
        drv = os.path.basename(os.readlink(f"{itf}/driver")) if os.path.islink(f"{itf}/driver") else ""
        made = sorted({x for i in glob.glob(f"{dev}:*") for x in _produced(i, produces)}) if produces != "sound" \
            else _cards_under(dev)
        out.append({"bus": "usb", "addr": os.path.basename(dev), "class": cls,
                    "name": f"{_read(f'{dev}/manufacturer')} {_read(f'{dev}/product')}".strip(),
                    "id": f"{_read(f'{dev}/idVendor')}:{_read(f'{dev}/idProduct')}", "subsystem": "",
                    "revision": _read(f"{dev}/bcdDevice"), "driver": drv,
                    "driver_desc": describe(drv.replace("-", "_")) if drv else "",
                    "candidates": _candidates(_read(f"{itf}/modalias"), drv), "produces": produces, "made": made,
                    "cards": made if produces == "sound" else []})
    return out


def devices(area: str = "audio") -> list[dict]:
    pci_cls, usb_cls, what = AREAS.get(area, AREAS["audio"])
    out = pci_devices(pci_cls, produces=what) if pci_cls else []
    if usb_cls:
        out += usb_devices(usb_cls, produces=what)
    return out


def driver_gaps(devs: list[dict] | None = None, area: str = "audio") -> list[dict]:
    """Hardware a driver holds that produces nothing usable (while other drivers could take it), or hardware with
    no driver although one matches its id — a dead end for the user that no log mentions."""
    devs = devices(area) if devs is None else devs
    gaps = []
    for d in devs:
        made = d.get("made", d.get("cards"))
        if d["driver"] and not made and d["candidates"]:
            gaps.append({**d, "gap": "produces nothing"})
        elif not d["driver"] and d["candidates"]:
            gaps.append({**d, "gap": "no driver bound"})
    return gaps


def dmi() -> dict:
    return {k: _read(f"/sys/class/dmi/id/{k}") for k in ("sys_vendor", "product_name", "board_vendor", "board_name")}


def codec_mic_pins() -> list[str]:
    """Microphone pins the HD-audio codecs declare (internal vs jack)."""
    out = []
    for f in glob.glob("/proc/asound/card*/codec#*"):
        text = _read(f)
        codec = re.search(r"^Codec: (.+)$", text, re.M)
        for node, pin in re.findall(r"^(Node 0x[0-9a-f]+) \[Pin Complex\].*?\n(?:.*\n)*?\s+Pin Default 0x[0-9a-f]+: (.+)$",
                                    text, re.M):
            if re.search(r"\bMic\b", pin):
                out.append(f"{codec.group(1) if codec else '?'} {node}: {pin.strip()}")
    return out


_fw_log: dict = {}


def firmware_loaded(driver: str, addr: str = "") -> str:
    """What the kernel said about this device's firmware this boot — the evidence that settles "missing firmware"
    (a troubleshooter once looked in /lib/firmware/realtek/, found nothing, and called the Wi-Fi firmware missing
    while the kernel had loaded rtw89/rtw8852bt_fw.bin at boot)."""
    if "lines" not in _fw_log:
        out = _sh(["journalctl", "-k", "-b", "--no-pager", "-q", "-o", "cat", "-g", "(?i)firmware|fw version"], timeout=10)
        _fw_log["lines"] = out.splitlines()
    keys = [k for k in (driver, addr) if k]
    mine = [l.strip() for l in _fw_log["lines"] if any(k in l for k in keys)]
    if not mine:
        return ""
    failed = [l for l in mine if re.search(r"fail|error|not found|missing|timeout", l, re.I)]
    if failed:
        return f"firmware FAILED to load: {failed[0][:160]}"
    return f"firmware loaded by the kernel this boot ({len(mine)} lines, e.g. \"{mine[0][:110]}\")"


def firmware_errors() -> list[str]:
    out = _sh(["journalctl", "-k", "-b", "--no-pager", "-q", "-o", "cat", "-g",
               r"firmware.*(fail|error|not found|missing)|Direct firmware load|failed to load firmware"], timeout=10)
    return list(dict.fromkeys(l.strip() for l in out.splitlines() if l.strip()))[:12]


_WHAT = {"sound": "sound cards", "net": "network interfaces", "drm": "display outputs", "bluetooth": "Bluetooth adapters",
         "video4linux": "camera devices"}


def map_text(area: str = "audio") -> str:
    devs = devices(area)
    lines = []
    for d in devs:
        what = _WHAT.get(d.get("produces", "sound"), "devices")
        lines.append(f"{d['bus'].upper()} {d['addr']} {d['name']} [{d['id']} rev {d['revision']}"
                     + (f", subsystem {d['subsystem']}" if d.get("subsystem") else "") + "]")
        lines.append(f"  driver in use: {d['driver'] or 'NONE'}" + (f" ({d['driver_desc']})" if d["driver_desc"] else ""))
        fw = firmware_loaded(d["driver"], d["addr"]) if d["driver"] else ""
        if fw:
            lines.append(f"  {fw}")
        if d["candidates"]:
            lines.append("  other drivers that claim this id: " +
                         ", ".join(f"{c} ({describe(c.replace('-', '_'))})" for c in d["candidates"][:8]))
        lines.append(f"  {what} it provides: {', '.join(d.get('made') or []) or 'NONE'}")
    for g in driver_gaps(devs):
        what = _WHAT.get(g.get("produces", "sound"), "devices")
        if g["gap"] == "no driver bound":
            lines.append(f"!! {g['name']} [{g['id']}] has NO driver although {', '.join(g['candidates'][:3])} "
                         f"match its id — it can't work until one takes it.")
        else:
            lines.append(f"!! {g['name']} is held by {g['driver']} but provides no {what} — whatever hardware hangs off "
                         f"it can't work with this driver (on laptops: often the built-in microphone, speakers amp or "
                         f"sensor hub).")
    if area == "audio":
        pins = codec_mic_pins()
        lines.append("codec microphone pins: " + ("; ".join(pins) if pins else "none"))
        cap = _sh(["arecord", "-l"]).strip()
        lines.append("capture devices (arecord -l): " + (" | ".join(l for l in cap.splitlines() if l.startswith("card")) or "none"))
    fw = firmware_errors()
    if fw:
        lines.append("firmware load problems this boot: " + " | ".join(fw[:6]))
    m = dmi()
    lines.append(f"machine: {m['sys_vendor']} {m['product_name']} (board {m['board_vendor']} {m['board_name']}); "
                 f"kernel {os.uname().release}")
    return "\n".join(lines)


def hardware_query(gap: dict, symptom: str = "microphone") -> str:
    """'AMD Audio Coprocessor 1022:15e2 rev 62 HP OMEN Gaming Laptop 16 internal microphone linux'."""
    name = re.sub(r"\[[0-9a-f]{4}\]|\(rev [0-9a-f]+\)|Advanced Micro Devices, Inc\. |\[AMD(/ATI)?\] ", "", gap["name"]).strip()
    name = re.sub(r"^[\w ]+?: ", "", name)
    m = dmi()
    model = re.sub(r"\s+\d+-\w+$", "", m["product_name"]) if m["product_name"] else ""
    rev = gap["revision"].replace("0x", "")
    return f"{name} {gap['id']} rev {rev} {m['sys_vendor']} {model} internal {symptom} linux driver".strip()
