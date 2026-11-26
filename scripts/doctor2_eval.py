#!/usr/bin/env python3
"""Live checks for Doctor 2.0 on this laptop — each step says what it does; device steps wait for you.

    ../venv/bin/python scripts/doctor2_eval.py [journal usb phone bluetooth rootd udev]

  journal    writes one harmless line to the system log → the sentinel must notice it within seconds
  usb        plug in a USB drive when asked → identified as storage, healthy
  phone      plug in your phone (Android: choose 'File transfer') → recognised, photos folder visible
  bluetooth  switch your headset off and on → the disconnect/connect is noticed
  rootd      (needs sudo ./scripts/install_rootd.sh) set vm.swappiness through the root helper, check the
             journal entry, then undo → the old value is back
  udev       (needs rootd) add a harmless udev rule for a device that doesn't exist, then undo

Nothing here runs an investigation or changes anything permanent; scratch DEMASCAS_HOME.
"""

import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
SCRATCH = tempfile.mkdtemp(prefix="demascas-doctor2-eval-", dir=os.environ.get("TMPDIR"))
os.environ["DEMASCAS_HOME"] = os.path.join(SCRATCH, "home")
os.environ["DEMASCAS_SPECIALIST_OUT"] = os.path.join(SCRATCH, "out")

from core.doctor import devices, sentinel as S  # noqa: E402

rows = []


def report(name, ok, detail=""):
    rows.append((name, ok, detail))
    print(f"{'PASS' if ok else ('SKIP' if ok is None else 'FAIL')}  {name}  {detail}")


def live_sentinel():
    started = []
    s = S.Sentinel(store=S.Store(os.path.join(SCRATCH, "ev.db")),
                   triage=S.Triage(start=lambda x: started.append(x) or "ok", slot_busy=lambda: False))
    s.start()
    time.sleep(3)
    return s, started


def wait_for(s, pred, seconds):
    t = time.time()
    while time.time() - t < seconds:
        rows_ = s.store.recent(t - 2)
        hit = [r for r in rows_ if pred(r)]
        if hit:
            return hit[0], time.time() - t
        time.sleep(0.25)
    return None, seconds


def step_journal(s, started):
    t = time.time()
    subprocess.run(["logger", "-p", "user.err", "-t", "demascas-eval", "Doctor eval: simulated error in bluetooth.service"])
    hit, lat = wait_for(s, lambda r: "Doctor eval" in r["title"], 10)
    report("journal error noticed within seconds", bool(hit) and lat < 5, f"{lat:.1f} s, part={hit and hit['subsystem']}")


def step_usb(s, _):
    input("\nPlug in a USB drive now, then press Enter (or Enter to skip)… ")
    hit, lat = wait_for(s, lambda r: r["source"] == "udev" and r["evidence"].get("action") == "add"
                        and r["subsystem"] == "device:usb", 30)
    if not hit:
        report("USB drive noticed", None, "nothing plugged in")
        return
    time.sleep(3)
    info = devices.identify_usb("/sys" + hit["evidence"]["devpath"])
    h = devices.health(info)
    report("USB drive identified as storage and healthy", info["cls"] == "storage" and h["ok"],
           f"{info['name']} → {info['cls']}, {h}")


def step_phone(s, _):
    input("\nPlug in your phone (Android: tap the USB notification → 'File transfer'; iPhone: unlock → Trust), "
          "then press Enter (or Enter to skip)… ")
    devs = [d for d in devices.usb_devices() if d["cls"] in ("android", "iphone")]
    if not devs:
        report("phone recognised", None, "no phone found")
        return
    from core.doctor import everyday
    folders = everyday.phone_folders()
    report("phone recognised", True, f"{devs[0]['name']} ({devs[0]['cls']})")
    report("phone photos folder visible", bool(folders), folders[:1] or "no DCIM folder (file transfer not allowed?)")


def step_bluetooth(s, _):
    input("\nSwitch your Bluetooth headset OFF now, then press Enter (or Enter to skip)… ")
    hit, _lat = wait_for(s, lambda r: r["source"] == "bluez" and not r["evidence"].get("connected"), 20)
    report("Bluetooth disconnect noticed", bool(hit) if hit else None, hit["title"] if hit else "nothing seen")


def step_rootd(s, _):
    from core.safety import journal, rootd_client
    if not rootd_client.available():
        report("root helper round trip", None, "not installed (sudo ./scripts/install_rootd.sh)")
        return
    before = open("/proc/sys/vm/swappiness").read().strip()
    new = "59" if before != "59" else "58"
    r = rootd_client.apply({"op": "sysctl", "key": "vm.swappiness", "value": new}, origin="eval",
                           why="eval: swappiness test", background=False, watch=1)
    now = open("/proc/sys/vm/swappiness").read().strip()
    e = journal.load(r["id"]) if r.get("id") else None
    report("root helper applied a sysctl without a password and journaled it", r["ok"] and now == new and e,
           f"{before} → {now}, {r['status']}")
    from core.safety import guard
    guard.undo(e, speak=False)
    back = open("/proc/sys/vm/swappiness").read().strip()
    report("…and 'undo' put it back", back == before, f"now {back}")


def step_udev(s, _):
    from core.safety import guard, journal, rootd_client
    if not rootd_client.available():
        report("udev rule through the root helper", None, "not installed")
        return
    path = "/etc/udev/rules.d/99-demascas-eval.rules"
    op = {"op": "write_conf", "path": path,
          "content": 'SUBSYSTEM=="usb", ATTRS{idVendor}=="ffff", ATTRS{idProduct}=="fffe", MODE="0660", TAG+="uaccess"'}
    r = rootd_client.apply(op, origin="eval", why="eval: dummy udev rule", background=False, watch=1)
    report("a validated udev rule was written (rules reloaded)", r["ok"] and os.path.exists(path), r["text"])
    guard.undo(journal.load(r["id"]), speak=False)
    report("…and undo removed it", not os.path.exists(path))


STEPS = {"journal": step_journal, "usb": step_usb, "phone": step_phone, "bluetooth": step_bluetooth,
         "rootd": step_rootd, "udev": step_udev}


def main():
    which = sys.argv[1:] or list(STEPS)
    s, started = live_sentinel()
    for w in which:
        print(f"\n== {w}")
        STEPS[w](s, started)
    s.stop.set()
    print("\n" + "\n".join(f"{'PASS' if ok else 'SKIP' if ok is None else 'FAIL':5} {n}" for n, ok, _ in rows))
    print(f"scratch: {SCRATCH}")


if __name__ == "__main__":
    main()
