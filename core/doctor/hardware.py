"""Hardware and drivers: Bluetooth, microphone, devices without a driver, heat, battery, firmware."""

from __future__ import annotations

import glob
import json
import re

from core.doctor import ROOT, Skip, check, finding, fix, sh


@check("hardware", cost="watch")
def bluetooth_adapter() -> list[dict]:
    if not glob.glob("/sys/class/bluetooth/hci*"):
        return []  # no Bluetooth hardware, or it's switched off in the BIOS
    _, out = sh(["bluetoothctl", "show"], timeout=6)
    if "No default controller" in out:
        # same id as the journal check's finding — the runner keeps one
        return [finding("bluetooth_hung", "hardware", "critical", "Bluetooth isn't working",
                        "The chip is there but Linux can't talk to it, so headsets can't connect.",
                        evidence=out, fix=fix("Reset the Bluetooth chip", f"{ROOT}/scripts/fix_bluetooth.sh",
                                              needs_root=True, verify="bluetoothctl show",
                                              done_when="it shows 'Powered: yes'"))]
    if "Powered: no" in out:
        return [finding("bluetooth_off", "hardware", "info", "Bluetooth is switched off",
                        fix=fix("Turn Bluetooth on", "bluetoothctl power on", verify="bluetoothctl show",
                                done_when="it shows 'Powered: yes'"))]
    return []


@check("hardware", cost="watch")
def microphone() -> list[dict]:
    _, out = sh(["wpctl", "inspect", "@DEFAULT_AUDIO_SOURCE@"], timeout=5)
    m = re.search(r'media\.class = "([^"]+)"', out)
    if m and m.group(1).startswith("Audio/Source"):
        return []
    return [finding("no_microphone", "hardware", "warning", "There's no microphone, so I can't hear you",
                    "PipeWire has no input device. Connect your headset in its hands-free (headset) "
                    "profile, plug in a USB microphone, or use a headset in the audio jack.", evidence=out[:600])]


_HARMLESS_NO_DRIVER = re.compile(r"(Host bridge|PCI bridge|ISA bridge|SMBus|Signal processing|System peripheral|"
                                 r"Non-Essential|Encryption controller|RAM memory|IOMMU|Performance counters)", re.I)


def parse_lspci_k(text: str) -> list[str]:
    """Devices with no kernel driver in use (ignoring bridges and other plumbing)."""
    missing, dev, has_driver = [], None, False
    for line in text.splitlines() + ["END"]:  # the sentinel flushes the last device
        if line and not line[0].isspace():
            if dev and not has_driver and not _HARMLESS_NO_DRIVER.search(dev):
                missing.append(dev)
            dev, has_driver = line.strip(), False
        elif "Kernel driver in use" in line:
            has_driver = True
    return missing


@check("hardware")
def devices_without_driver() -> list[dict]:
    _, out = sh(["lspci", "-k"])
    return [finding(f"no_driver:{d[:7]}", "hardware", "warning", f"No driver for: {d.split(': ', 1)[-1][:70]}",
                    "Linux found this device but nothing is driving it, so it won't work. "
                    "Look it up, or install the vendor's driver.", evidence=d) for d in parse_lspci_k(out)]


def hottest(sensors_json: dict) -> tuple[float, str]:
    best, where = 0.0, ""
    for chip, data in sensors_json.items():
        if not isinstance(data, dict):
            continue
        for label, vals in data.items():
            if not isinstance(vals, dict):
                continue
            for k, v in vals.items():
                if k.startswith("temp") and k.endswith("_input") and isinstance(v, (int, float)) and v < 150 and v > best:
                    best, where = float(v), f"{chip} {label}"
    return best, where


@check("hardware", cost="watch")
def temperatures() -> list[dict]:
    out = []
    try:
        _, text = sh(["sensors", "-j"])
        t, where = hottest(json.loads(text or "{}"))
        if t >= 90:
            out.append(finding("hot_cpu", "hardware", "warning", f"Your computer is running hot: {t:.0f} °C",
                               f"Hottest sensor: {where}. Check the vents and fans, and what's using the CPU."))
    except (Skip, ValueError):
        pass
    try:
        _, text = sh(["nvidia-smi", "--query-gpu=temperature.gpu", "--format=csv,noheader,nounits"])
        g = max((int(x) for x in re.findall(r"\d+", text)), default=0)
        if g >= 85:
            out.append(finding("hot_gpu", "hardware", "warning", f"Your graphics card is at {g} °C"))
    except Skip:
        pass
    return out


@check("hardware")
def battery_health() -> list[dict]:
    _, devices = sh(["upower", "-e"])
    bat = next((d for d in devices.split() if "battery_BAT" in d), None)
    if not bat:
        return []
    _, info = sh(["upower", "-i", bat])
    full = re.search(r"energy-full:\s+([\d.]+)", info)
    design = re.search(r"energy-full-design:\s+([\d.]+)", info)
    if not (full and design) or float(design.group(1)) == 0:
        return []
    health = 100 * float(full.group(1)) / float(design.group(1))
    if health >= 80:
        return []
    return [finding("battery_wear", "hardware", "warning" if health < 60 else "info",
                    f"Your battery holds {health:.0f}% of its original charge",
                    "Batteries wear out; below about 60% it's worth replacing.")]


@check("hardware")
def firmware_updates() -> list[dict]:
    code, out = sh(["fwupdmgr", "get-updates", "--json"], timeout=20)
    try:
        devices = json.loads(out).get("Devices", [])
    except ValueError:
        return []
    names = [d.get("Name", "?") for d in devices if d.get("Releases")]
    if not names:
        return []
    return [finding("firmware_updates", "updates", "info",
                    f"Firmware updates are available for {', '.join(names[:3])}",
                    fix=fix("Install firmware updates", "fwupdmgr update", needs_root=True, risk="moderate",
                            verify="fwupdmgr get-updates", done_when="no updates are listed"))]
