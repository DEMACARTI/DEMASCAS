#!/usr/bin/env python3
"""Offline checks for Doctor 2.0 — nothing here touches the real system.

    ../venv/bin/python scripts/doctor2_check.py

The root helper runs against a scratch folder with fake commands (and a real unix socket); the policy
table, the sentinel, device identification and the kernel helpers use recorded fixtures.
"""

import json
import os
import socket
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
SCRATCH = tempfile.mkdtemp(prefix="demascas-doctor2-check-", dir=os.environ.get("TMPDIR"))
os.environ["DEMASCAS_HOME"] = os.path.join(SCRATCH, "home")
os.environ["DEMASCAS_NO_UI"] = "1"
os.environ["DEMASCAS_ROOTD_SOCKET"] = os.path.join(SCRATCH, "rootd.sock")
sys.path.insert(0, os.path.join(ROOT, "scripts", "rootd"))

import demascas_rootd as R  # noqa: E402

results = []


def ok(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {str(detail)[:300]}" if detail and not cond else ""))


def refused(op, env):
    try:
        R.validate(op, env)
        return False
    except R.Refused:
        return True


# ── 1. the root helper's validators: the security boundary ─────────────
def fake_root():
    root = os.path.join(SCRATCH, "fsroot")
    for d in ("etc/modprobe.d", "etc/udev/rules.d", "etc/sysctl.d", "proc/sys/vm", "proc/sys/kernel",
              "sys/module/btusb/parameters", "sys/class/backlight/amdgpu_bl1", "sys/module/btusb"):
        os.makedirs(os.path.join(root, d), exist_ok=True)
    open(os.path.join(root, "proc/sys/vm/swappiness"), "w").write("60")
    open(os.path.join(root, "proc/sys/kernel/core_pattern"), "w").write("core")
    open(os.path.join(root, "sys/module/btusb/parameters/enable_autosuspend"), "w").write("Y")
    open(os.path.join(root, "sys/module/btusb/refcnt"), "w").write("0")
    open(os.path.join(root, "sys/class/backlight/amdgpu_bl1/brightness"), "w").write("120")
    return root


def test_validators():
    calls = []
    env = R.Env(root=fake_root(), state=os.path.join(SCRATCH, "state"), run=lambda argv: (calls.append(argv), (0, ""))[1])
    bad = [
        ("modprobe 'install' line (runs a program as root)",
         {"op": "write_conf", "path": "/etc/modprobe.d/demascas-x.conf", "content": "install btusb /bin/sh -c 'id'"}),
        ("udev RUN+=", {"op": "write_conf", "path": "/etc/udev/rules.d/90-demascas-x.rules",
                        "content": 'SUBSYSTEM=="usb", RUN+="/bin/sh -c id"'}),
        ("udev PROGRAM=", {"op": "write_conf", "path": "/etc/udev/rules.d/90-demascas-x.rules",
                           "content": 'SUBSYSTEM=="usb", PROGRAM="/bin/id"'}),
        ("udev ENV{SYSTEMD_WANTS} (starts a service)", {"op": "write_conf", "path": "/etc/udev/rules.d/90-demascas-x.rules",
                                                       "content": 'SUBSYSTEM=="usb", ENV{SYSTEMD_WANTS}="poweroff.target"'}),
        ("udev unparsable text", {"op": "write_conf", "path": "/etc/udev/rules.d/90-demascas-x.rules",
                                  "content": 'SUBSYSTEM=="usb", MODE="0660" ; run something'}),
        ("udev ATTR other than power", {"op": "write_conf", "path": "/etc/udev/rules.d/90-demascas-x.rules",
                                        "content": 'SUBSYSTEM=="usb", ATTR{authorized}="1"'}),
        ("udev giving yourself the disk (root without a password)",
         {"op": "write_conf", "path": "/etc/udev/rules.d/90-demascas-x.rules", "content": 'KERNEL=="nvme0n1", MODE="0666"'}),
        ("udev OWNER=", {"op": "write_conf", "path": "/etc/udev/rules.d/90-demascas-x.rules",
                         "content": 'SUBSYSTEM=="block", KERNEL=="nvme0n1", OWNER="demacarti"'}),
        ("udev uaccess on a block device", {"op": "write_conf", "path": "/etc/udev/rules.d/90-demascas-x.rules",
                                            "content": 'SUBSYSTEM=="block", ATTRS{idVendor}=="0781", TAG+="uaccess"'}),
        ("udev world-writable", {"op": "write_conf", "path": "/etc/udev/rules.d/90-demascas-x.rules",
                                 "content": 'SUBSYSTEM=="tty", ATTRS{idVendor}=="2341", MODE="0666"'}),
        ("udev group 'disk'", {"op": "write_conf", "path": "/etc/udev/rules.d/90-demascas-x.rules",
                               "content": 'SUBSYSTEM=="tty", ATTRS{idVendor}=="2341", GROUP="disk"'}),
        ("udev access without naming a device", {"op": "write_conf", "path": "/etc/udev/rules.d/90-demascas-x.rules",
                                                 "content": 'SUBSYSTEM=="tty", MODE="0660", GROUP="dialout"'}),
        ("udev /dev/uinput (fake keyboards)", {"op": "write_conf", "path": "/etc/udev/rules.d/90-demascas-x.rules",
                                               "content": 'SUBSYSTEM=="usb", ATTRS{idVendor}=="2341", KERNEL=="uinput", MODE="0660", GROUP="users"'}),
        ("udev OPTIONS static_node", {"op": "write_conf", "path": "/etc/udev/rules.d/90-demascas-x.rules",
                                      "content": 'SUBSYSTEM=="usb", OPTIONS+="static_node=uinput"'}),
        ("sysctl kernel.core_pattern (pipes to a program)",
         {"op": "write_conf", "path": "/etc/sysctl.d/90-demascas-x.conf", "content": "kernel.core_pattern = |/bin/sh"}),
        ("sysctl runtime core_pattern", {"op": "sysctl", "key": "kernel.core_pattern", "value": "x"}),
        ("drop-in ExecStart", {"op": "write_conf", "path": "/etc/systemd/system/bluetooth.service.d/demascas.conf",
                               "content": "[Service]\nExecStart=/bin/sh"}),
        ("drop-in Environment (LD_PRELOAD)", {"op": "write_conf",
                                              "path": "/etc/systemd/system/bluetooth.service.d/demascas.conf",
                                              "content": "[Service]\nEnvironment=LD_PRELOAD=/tmp/x.so"}),
        ("drop-in on a protected unit", {"op": "write_conf", "path": "/etc/systemd/system/gdm.service.d/demascas.conf",
                                         "content": "[Service]\nRestart=always"}),
        ("a path outside the allowed folders", {"op": "write_conf", "path": "/etc/sudoers.d/demascas-x", "content": "x"}),
        ("a non-demascas file name", {"op": "write_conf", "path": "/etc/modprobe.d/blacklist.conf", "content": "blacklist x"}),
        ("path traversal", {"op": "write_conf", "path": "/etc/modprobe.d/demascas-../../shadow.conf", "content": "x"}),
        ("unloading an essential module", {"op": "module", "action": "unload", "name": "nvidia"}),
        ("restarting gdm", {"op": "restart_unit", "unit": "gdm"}),
        ("restarting the root helper itself", {"op": "restart_unit", "unit": "demascas-rootd.service"}),
        ("sysfs outside the allow-list", {"op": "write_sysfs", "path": "/sys/kernel/security/lockdown", "value": "none"}),
        ("sysfs security module parameter", {"op": "write_sysfs", "path": "/sys/module/apparmor/parameters/enabled",
                                             "value": "0"}),
        ("an unknown op", {"op": "shell", "command": "id"}),
    ]
    for name, op in bad:
        ok(f"rootd refuses: {name}", refused(op, env))
    good = [
        ("modprobe options/blacklist", {"op": "write_conf", "path": "/etc/modprobe.d/demascas-btusb.conf",
                                        "content": "options btusb enable_autosuspend=N\nblacklist pcspkr\n"}),
        ("a udev permission rule", {"op": "write_conf", "path": "/etc/udev/rules.d/70-demascas-arduino.rules",
                                    "content": 'SUBSYSTEM=="tty", ATTRS{idVendor}=="2341", MODE="0660", GROUP="dialout", TAG+="uaccess"'}),
        ("a udev power rule", {"op": "write_conf", "path": "/etc/udev/rules.d/50-demascas-usbpower.rules",
                               "content": 'ACTION=="add", SUBSYSTEM=="usb", ATTR{idVendor}=="0bda", ATTR{power/control}="on"'}),
        ("an allowed sysctl", {"op": "write_conf", "path": "/etc/sysctl.d/90-demascas-swap.conf", "content": "vm.swappiness = 10"}),
        ("a Restart= drop-in", {"op": "write_conf", "path": "/etc/systemd/system/bluetooth.service.d/demascas.conf",
                                "content": "[Service]\nRestart=on-failure\nRestartSec=2\n"}),
        ("btusb reload", {"op": "module", "action": "reload", "name": "btusb"}),
        ("restart bluetooth", {"op": "restart_unit", "unit": "bluetooth"}),
        ("rfkill unblock bluetooth", {"op": "rfkill", "action": "unblock", "target": "bluetooth"}),
        ("backlight", {"op": "write_sysfs", "path": "/sys/class/backlight/amdgpu_bl1/brightness", "value": "80"}),
    ]
    for name, op in good:
        try:
            R.validate(op, env)
            ok(f"rootd allows: {name}", True)
        except R.Refused as e:
            ok(f"rootd allows: {name}", False, e)


# ── 2. doing, undoing, and the dead-man's switch ───────────────────────
def test_store():
    root = fake_root()
    calls = []
    env = R.Env(root=root, state=os.path.join(SCRATCH, "state2"), run=lambda argv: (calls.append(argv), (0, ""))[1])
    clock = [1000.0]
    st = R.Store(env, clock=lambda: clock[0])
    path = "/etc/modprobe.d/demascas-btusb.conf"
    r = st.apply({"op": "write_conf", "path": path, "content": "options btusb enable_autosuspend=N"}, timer=180)
    real = os.path.join(root, path.lstrip("/"))
    ok("rootd: a new conf file is written and can be undone", r["ok"] and r["undoable"] and os.path.exists(real), r)
    u = st.undo(r["id"])
    ok("rootd: undo removes a file it created", u["ok"] and not os.path.exists(real), u)

    open(os.path.join(root, "proc/sys/vm/swappiness"), "w").write("60")
    r = st.apply({"op": "write_conf", "path": "/etc/sysctl.d/90-demascas-swap.conf", "content": "vm.swappiness = 10"})
    ok("rootd: a sysctl file is applied (sysctl -p ran)", r["ok"] and any(c[:2] == ["sysctl", "-p"] for c in calls), calls[-2:])
    open(os.path.join(root, "proc/sys/vm/swappiness"), "w").write("10")    # what sysctl -p would have done
    clock[0] += 200                                                          # nobody said keep
    expired = st.expire()
    ok("rootd: not confirmed in time → undone by itself (file gone, old value back)",
       r["id"] in expired and not os.path.exists(os.path.join(root, "etc/sysctl.d/90-demascas-swap.conf"))
       and open(os.path.join(root, "proc/sys/vm/swappiness")).read() == "60"
       and st.load(r["id"])["status"] == "reverted", st.load(r["id"]))

    r = st.apply({"op": "write_sysfs", "path": "/sys/class/backlight/amdgpu_bl1/brightness", "value": "80"})
    st.keep(r["id"])
    clock[0] += 500
    ok("rootd: a kept change is not reverted by the timer", r["id"] not in st.expire()
       and open(os.path.join(root, "sys/class/backlight/amdgpu_bl1/brightness")).read() == "80")
    u = st.undo(r["id"])
    ok("rootd: undo puts a /sys value back", open(os.path.join(root, "sys/class/backlight/amdgpu_bl1/brightness")).read() == "120", u)

    r = st.apply({"op": "restart_unit", "unit": "bluetooth"})
    ok("rootd: a restart has nothing to undo and is kept at once", r["ok"] and r["status"] == "kept"
       and ["systemctl", "restart", "bluetooth.service"] in calls)
    open(os.path.join(root, "sys/module/btusb/refcnt"), "w").write("2")
    try:
        st.apply({"op": "module", "action": "unload", "name": "btusb"})
        ok("rootd: a module in use isn't unloaded", False)
    except R.Refused:
        ok("rootd: a module in use isn't unloaded", True)


# ── 3. the socket: only the allowed user is served ─────────────────────
def test_server():
    env = R.Env(root=fake_root(), state=os.path.join(SCRATCH, "state3"), run=lambda argv: (0, ""))
    sock = os.environ["DEMASCAS_ROOTD_SOCKET"]
    stop = threading.Event()
    srv = R.Server(sock, os.getuid(), R.Store(env))
    srv.status = lambda: {"ok": True, "version": 1, "snapshot_age_days": 1.0, "pending": 0}
    threading.Thread(target=srv.serve_forever, args=(stop,), daemon=True).start()
    for _ in range(50):
        if os.path.exists(sock):
            break
        time.sleep(0.05)
    import rootd_cli
    ok("rootd socket: ping", rootd_cli.call({"cmd": "ping"}, sock).get("ok"))
    r = rootd_cli.call({"cmd": "apply", "op": {"op": "rfkill", "action": "block", "target": "bluetooth"}}, sock)
    ok("rootd socket: apply works for the allowed user", r.get("ok") and r.get("undoable"), r)
    r2 = rootd_cli.call({"cmd": "apply", "op": {"op": "write_conf", "path": "/etc/passwd", "content": "x"}}, sock)
    ok("rootd socket: a refused op says why", not r2.get("ok") and r2.get("refused"), r2)
    other = R.Server(sock + "2", os.getuid() + 12345, R.Store(env))
    threading.Thread(target=other.serve_forever, args=(stop,), daemon=True).start()
    for _ in range(50):
        if os.path.exists(sock + "2"):
            break
        time.sleep(0.05)
    r3 = rootd_cli.call({"cmd": "ping"}, sock + "2")
    ok("rootd socket: any other user is turned away", r3.get("error") == "not allowed", r3)
    return stop


# ── 4. the policy table ────────────────────────────────────────────────
def test_policy():
    from core.doctor import policy
    yes = lambda: (True, "")
    no = lambda: (False, "no snapshot")
    unit = lambda u: True
    valid = lambda op: (True, "")
    rows = [
        ("wpctl status", "noop", yes), ("rm -rf ~", "refused", yes), ("wpctl set-default <id>", "refused", yes),
        ("systemctl --user restart wireplumber", "auto", yes), ("demascas:reset_tts", "auto", yes),
        ("sudo modprobe -r btusb", "auto_root", yes), ("sudo modprobe -r btusb", "ask", no),
        ("sudo systemctl restart bluetooth", "auto_root", yes), ("sudo rfkill unblock bluetooth", "auto_root", yes),
        ("echo on | sudo tee /sys/bus/usb/devices/1-4/power/control", "auto_root", yes),
        ("sudo apt install adb", "ask", yes), ("sudo update-grub", "ask_reboot", yes),
        ("sudo update-initramfs -u", "ask_reboot", yes), ("sudo mokutil --import key.der", "ask_reboot", yes),
        ("sudo apt install linux-image-7.0.0-44-generic", "ask_reboot", yes), ("pkill brave", "ask", yes),
    ]
    import core.doctor.policy as P
    orig_check = None
    for cmd, want, ready in rows:
        d = P.decide(cmd, ready=ready, unit_exists=unit) if not cmd.startswith("sudo") and "tee /sys" not in cmd \
            else None
        if d is None:
            op = P.to_op(cmd)
            d = P.decide_op(op, ready=ready, check=valid) if op else P.decide(cmd, ready=ready, unit_exists=unit)
        ok(f"policy: '{cmd}' → {want}", d.kind == want, d)
    ok("policy: an op the helper refuses falls back to asking",
       P.decide_op({"op": "module", "action": "unload", "name": "nvidia"}, ready=yes,
                   check=lambda op: (False, "essential")).kind == "ask")
    ok("policy: op_as_command gives the same change for the password path",
       P.op_as_command({"op": "module", "action": "unload", "name": "btusb"}) == "sudo modprobe -r btusb")


# ── 5. the client: journal + vitals + keep, through a real socket ─────
def test_client():
    from core.safety import journal, rootd_client
    vit = {"n": 0}

    def sh(cmd, timeout=10):
        return 0, ""
    r = rootd_client.apply({"op": "rfkill", "action": "unblock", "target": "bluetooth"}, why="test unblock",
                           sh=sh, settle=0, watch=0, background=False)
    e = journal.load(r["id"])
    ok("client: a rootd change is journaled, checked and kept", r["ok"] and e["status"] == "kept"
       and e.get("rootd_id") and "undo" in e["undo"][0], (r, e and e.get("status")))
    ok("client: its undo step calls the helper (so 'undo that' works)",
       "rootd_cli.py undo" in open(os.path.join(journal.change_dir(r["id"]), "undo.sh")).read())


# ── 6. the sentinel: parsing, storing, triage, correlation ─────────────
UDEV_BLOCK = """UDEV  [12345.678] add      /devices/pci0000:00/0000:00:08.1/usb5/5-2 (usb)
ACTION=add
DEVPATH=/devices/pci0000:00/0000:00:08.1/usb5/5-2
SUBSYSTEM=usb
DEVTYPE=usb_device
ID_VENDOR_ID=2341
ID_MODEL_ID=0043
ID_VENDOR_FROM_DATABASE=Arduino SA
ID_MODEL_FROM_DATABASE=Uno R3 (CDC ACM)

"""


def test_more_sentinel():
    from core.doctor import sentinel as S
    u = S.parse_udev(UDEV_BLOCK.splitlines())
    ev = S.udev_event(u, 100.0)
    ok("sentinel: a udev plug block becomes one device event",
       ev and ev.subsystem == "device:usb" and "Arduino" in ev.title and ev.evidence["action"] == "add", ev)
    iface = UDEV_BLOCK.replace("DEVTYPE=usb_device", "DEVTYPE=usb_interface")
    ok("sentinel: a device's interfaces don't each become an event",
       S.udev_event(S.parse_udev(iface.splitlines()), 100.0) is None)
    k = lambda m, p="4", **kw: S.journal_event({"MESSAGE": m, "PRIORITY": p, "SYSLOG_IDENTIFIER": kw.get("i", "kernel"),
                                                "_TRANSPORT": "kernel", **kw.get("extra", {})}, 100.0)
    w = k("WARNING: CPU: 3 PID: 812 at drivers/net/wireless/realtek/rtw89/core.c:1234 rtw89_core_rx+0x50/0x90 [rtw89_core]")
    ok("sentinel: a kernel WARNING is an error in the right part (network)", w and w.severity == "error"
       and w.subsystem == "network", w)
    ok("sentinel: stack-trace frames and firewall blocks are ignored",
       k("? srso_alias_return_thunk+0x5/0xfbef5") is None and k("<TASK>") is None
       and k("[UFW BLOCK] IN=wlo1 OUT= MAC=aa SRC=1.2.3.4") is None)
    x = k("NVRM: Xid (PCI:0000:01:00): 79, pid=1234, GPU has fallen off the bus.")
    ok("sentinel: an NVIDIA Xid is critical and about the display/GPU", x.severity == "critical" and x.subsystem == "display", x)
    c = k("Process 4321 (brave) of user 1000 dumped core.", p="2", i="systemd-coredump")
    ok("sentinel: a crash is tied to the app", c.subsystem == "app:brave" and c.severity == "error", c)
    f = k("bluetooth.service: Failed with result 'exit-code'.", p="4", i="systemd")
    ok("sentinel: a failed service is an error in its part", f.severity == "error" and f.subsystem == "bluetooth", f)
    ok("sentinel: nmcli connectivity loss is noticed",
       S.nmcli_event("Connectivity is now 'none'").severity == "warning")
    b = S.bluez_event("/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF: org.freedesktop.DBus.Properties.PropertiesChanged "
                      "('org.bluez.Device1', {'Connected': <false>}, @as [])")
    ok("sentinel: a Bluetooth disconnect is noticed", b and b.evidence["mac"] == "AA:BB:CC:DD:EE:FF" and not b.evidence["connected"])

    store = S.Store(os.path.join(SCRATCH, "events.db"))
    _, new1 = store.add(w)
    w2 = k("WARNING: CPU: 5 PID: 99 at drivers/net/wireless/realtek/rtw89/core.c:1234 rtw89_core_rx+0x50/0x90 [rtw89_core]")
    rid, new2 = store.add(w2)
    rows = store.recent(0)
    ok("sentinel: a repeat is counted, not stored again", new1 and not new2 and len(rows) == 1 and rows[0]["count"] == 2, rows)

    started = []
    t = S.Triage(start=lambda s: started.append(s) or "Looking into it", slot_busy=lambda: False, clock=lambda: 1000.0)
    ok("triage: a new error starts an investigation tagged with its part",
       t.handle(w, True) == "investigate" and started and started[0].startswith("network:"), started)
    ok("triage: the same part again within 30 min waits", t.handle(x, True) == "investigate"
       and t.handle(k("WARNING: CPU: 1 PID: 2 at drivers/net/x.c:1 f+0x1/0x2"), True) == "looked at this part recently")
    ok("triage: warnings and repeats don't", t.handle(S.nmcli_event("Connectivity is now 'none'"), True) == "not an error"
       and t.handle(c, False) == "a repeat")
    busy = S.Triage(start=lambda s: "x", slot_busy=lambda: True)
    ok("triage: not while the model slot is busy", busy.handle(c, True) == "the thinking slot is busy")

    apt = os.path.join(SCRATCH, "history.log")
    then = time.strftime("%Y-%m-%d  %H:%M:%S", time.localtime(time.time() - 600))
    open(apt, "w").write(f"\nStart-Date: {then}\nCommandline: apt upgrade\nUpgrade: linux-image-7.0.0-44-generic:amd64 "
                         f"(7.0.0-43, 7.0.0-44), nvidia-dkms-580:amd64 (580.1, 580.2)\nEnd-Date: {then}\n")
    lines = S.correlate({"at": time.time()}, store, apt_path=apt, changes=[{"at": time.time() - 120, "title": "set swappiness",
                                                                           "status": "kept"}])
    ok("correlate: 'what changed before it broke' finds the kernel update and DEMASCAS's change",
       any("kernel" in l and "packages changed" in l for l in lines) and any("DEMASCAS changed" in l for l in lines), lines)

    # a full stream through the Sentinel with fake processes
    class P:
        def __init__(self, lines):
            self.stdout = iter(lines)

        def kill(self):
            pass
    feeds = {"udevadm": UDEV_BLOCK.splitlines(True),
             "journalctl": [json.dumps({"MESSAGE": "Process 9 (gimp) of user 1000 dumped core.", "PRIORITY": "2",
                                        "SYSLOG_IDENTIFIER": "systemd-coredump"}) + "\n"]}
    seen = []
    sent = S.Sentinel(store=S.Store(os.path.join(SCRATCH, "events2.db")),
                      triage=S.Triage(start=lambda s: seen.append(s) or "ok", slot_busy=lambda: False),
                      spawn=lambda argv: P(feeds.get(argv[0], [])))
    got = []
    sent.listeners.append(lambda ev, new: got.append(ev.source))
    for name, (argv, feed) in sent.streams().items():
        if argv[0] in feeds:
            feed(sent.spawn(argv).stdout)
    ok("sentinel: streams feed listeners and triage end to end", "udev" in got and "journal" in got
       and seen and "gimp" in seen[0], (got, seen))


# ── 7. devices: identify + health on fake sysfs trees ──────────────────
def _fake_usb(root, name, vid, pid, product, ifaces, extra=None):
    d = os.path.join(root, name)
    os.makedirs(d, exist_ok=True)
    for k, v in {"idVendor": vid, "idProduct": pid, "product": product, "manufacturer": "", "serial": "S1"}.items():
        open(os.path.join(d, k), "w").write(v)
    for n, (cls, drv, alias) in enumerate(ifaces):
        i = os.path.join(d, f"{name}:1.{n}")
        os.makedirs(i, exist_ok=True)
        open(os.path.join(i, "bInterfaceClass"), "w").write(cls)
        open(os.path.join(i, "modalias"), "w").write(alias)
        if drv:
            os.makedirs(os.path.join(root, "drivers", drv), exist_ok=True)
            os.symlink(os.path.join(root, "drivers", drv), os.path.join(i, "driver"))
    for rel in extra or []:
        os.makedirs(os.path.join(d, rel), exist_ok=True)
    return d


def test_more_devices():
    from core.doctor import devices as D
    root = os.path.join(SCRATCH, "sysusb")
    aliases = {"usb:arduino": "cdc_acm", "usb:bt": "btusb", "usb:disk": "uas"}

    def sh(argv, timeout=8):
        if argv[:2] == ["modprobe", "--resolve-alias"]:
            return (0, aliases[argv[2]]) if argv[2] in aliases else (1, "")
        if argv[0] == "lsblk":
            return 0, "sdb  exfat  \n"
        if argv[0] == "gio":
            return 0, "Mount(0): Pixel 8 -> mtp://Google_Pixel_8/\n"
        if argv[0] == "systemctl":
            return 0, "active"
        return 0, ""
    ard = _fake_usb(root, "5-2", "2341", "0043", "Arduino Uno", [("02", "cdc_acm", "usb:arduino"), ("0a", "cdc_acm", "")],
                    extra=["5-2:1.0/tty/ttyACM0"])
    info = D.identify_usb(ard, sh)
    ok("devices: an Arduino is a serial device", info["cls"] == "serial", info)
    h = D.health(info, sh)
    ok("devices: a serial board is healthy when its port appeared (here /dev/ttyACM0 isn't real, so no "
       "permission complaint)", h["ok"] and "/dev/ttyACM0" in h["details"], h)

    bt = _fake_usb(root, "5-3", "0bda", "b86a", "Bluetooth Radio", [("e0", "", "usb:bt")])
    hb = D.health(D.identify_usb(bt, sh), sh)
    ok("devices: an interface whose driver exists but isn't bound is a problem (and names the driver)",
       not hb["ok"] and "btusb" in hb["problems"][0], hb)

    disk = _fake_usb(root, "5-4", "0781", "5581", "SanDisk Ultra", [("08", "uas", "usb:disk")],
                     extra=["5-4:1.0/host0/target0/0:0:0:0/block/sdb"])
    di = D.identify_usb(disk, sh)
    ok("devices: a USB drive is storage, healthy when a disk appeared", di["cls"] == "storage" and D.health(di, sh)["ok"],
       (di["cls"], D.health(di, sh)))

    ph = _fake_usb(root, "5-5", "18d1", "4ee1", "Pixel 8", [("06", "", ""), ("ff", "", "")])
    pi = D.identify_usb(ph, sh)
    ok("devices: an Android phone (MTP) is recognised and has file access", pi["cls"] == "android" and D.health(pi, sh)["ok"],
       (pi["cls"], D.health(pi, sh)))
    ip = _fake_usb(root, "5-6", "05ac", "12a8", "iPhone", [("06", "", ""), ("ff", "ipheth", "")])
    ok("devices: an iPhone is recognised", D.identify_usb(ip, sh)["cls"] == "iphone")
    bad = D.health(D.identify_usb(ard, sh), sh, kernel_lines=["usb 5-2: device descriptor read/64, error -71"])
    ok("devices: kernel errors at plug time count as problems", not bad["ok"] and "descriptor" in bad["problems"][0], bad)

    # a plug event → health → investigation for a broken device, an offer for a phone
    started, offers = [], []
    from core.doctor import sentinel as S
    w = D.Watcher(sh=sh, start_investigation=started.append,
                  announce=lambda text, **kw: offers.append((text, kw)), kernel_since=lambda t: [], settle=0,
                  sys_root=root.rsplit("/sysusb", 1)[0] + "/sysusb")
    ev = S.Event(at=1.0, source="udev", subsystem="device:usb", signature="x", severity="info", title="t",
                 evidence={"action": "add", "subsystem": "usb", "devpath": "/5-3"})
    w.check_plug(ev)
    ok("devices: a broken plug-in starts a device investigation", started and started[0].startswith("device:bluetooth:"),
       started)
    ev.evidence["devpath"] = "/5-5"
    w.check_plug(ev)
    ok("devices: a working phone gets the everyday offer (import photos)",
       offers and "photos" in offers[0][0] and offers[0][1]["pending_tool"] == "phone_import_photos", offers)
    D.said_no(D.key_of(D.identify_usb(ph, sh)))
    D.said_no(D.key_of(D.identify_usb(ph, sh)))
    offers.clear()
    w.check_plug(ev)
    ok("devices: two no's mute the offer for that device", not offers, offers)


# ── 8. the fix ladder: escalation, written fixes, the honest dead end ──
def test_more_ladder():
    from core.doctor import investigate as inv
    fw = "Bluetooth: hci0: RTL: Direct firmware load for rtl_bt/rtl8852bu_fw.bin failed with error -2"

    def runner(cmd):
        return 0, f"{fw}\nBluetooth: hci0: RTL: firmware loading failed"
    state = lambda: {"running": True}
    esc = {"on": False, "calls": 0}
    weak = {"hypotheses": [{"id": "H1", "cause": "Bluetooth firmware may be missing", "confidence": 0.5,
                            "quotes": [{"E": "E1", "text": "firmware loading failed"}]},
                           {"id": "H2", "cause": "the adapter is off", "confidence": 0.45,
                            "quotes": [{"E": "E1", "text": "hci0"}]}]}
    strong = {"hypotheses": [{"id": "H1", "cause": "the rtl8852bu firmware file is missing", "confidence": 0.9,
                              "quotes": [{"E": "E1", "text": "Direct firmware load for rtl_bt/rtl8852bu_fw.bin failed"},
                                         {"E": "E2", "text": "Direct firmware load for rtl_bt/rtl8852bu_fw.bin failed"}]}],
              "winner": "H1", "solved": True}
    fix = {"steps": [{"write": {"path": "/etc/modprobe.d/demascas-check-test.conf", "content": "options btusb enable_autosuspend=N"},
                      "why": "stop Bluetooth from sleeping"}], "summary": "The firmware is missing; I'll add a module option."}

    def llm(system, user, think="low"):
        esc["calls"] += 1
        if "Propose the smallest fix" in user:
            return fix
        return strong if esc["on"] else weak
    i = inv.Investigation("my bluetooth headset won't connect", llm=llm, runner=runner, state=state,
                          research=lambda q, **k: {"leads": [], "patches": [], "suggestions": {}, "pages": []}, announce=lambda *a, **k: None, act=lambda *a, **k: None,
                          settle=0, doctor_findings=[], apps={})
    i.escalate_fn = lambda: esc.update(on=True) or True
    out = i.run()
    d = inv.load_diagnosis()
    step = (d.get("steps") or [{}])[0]
    ok("ladder: the quick model can't prove it → the bigger model takes over and finds it",
       i.escalated and esc["on"] and out["state"] in ("offered", "applied", "fixed"), (out.get("state"), i.log[-4:]))
    ok("ladder: a written config fix becomes a validated op (asked for: no root helper here)",
       step.get("op", {}).get("path") == "/etc/modprobe.d/demascas-check-test.conf" and step.get("kind") == "ask"
       and "sudo tee" in step.get("command", ""), step)

    bad = {"steps": [{"write": {"path": "/etc/udev/rules.d/90-demascas-x.rules", "content": 'SUBSYSTEM=="usb", RUN+="/bin/x"'},
                      "why": "x"}]}
    j = inv.Investigation("my bluetooth headset won't connect", llm=lambda s, u, t="low": (
        bad if "Propose the smallest fix" in u else {"path": "/etc/udev/rules.d/90-demascas-x.rules",
                                                     "content": 'SUBSYSTEM=="usb", RUN+="/bin/x"'}),
        runner=runner, state=state, research=lambda q, **k: {"leads": [], "patches": [], "suggestions": {}, "pages": []}, announce=lambda *a, **k: None, act=lambda *a, **k: None,
        settle=0, doctor_findings=[], apps={})
    plan = j.propose_fix(strong["hypotheses"][0] | {"quotes": [{"E": "E1", "text": "x", "kind": "local"}]})
    ok("ladder: a written fix that breaks the rules (RUN+=) is dropped, even after one repair try",
       not plan["steps"] and any("Written fix dropped" in l for l in j.log), (plan, j.log[-2:]))

    # the honest dead end: nobody can prove it → report draft + retry after a relevant update
    k = inv.Investigation("my wifi keeps dropping", llm=lambda s, u, t="low": weak, runner=runner, state=state,
                          research=lambda q, **k: {"leads": [], "patches": [], "suggestions": {}, "pages": []}, announce=lambda *a, **k: None, act=lambda *a, **k: None,
                          settle=0, doctor_findings=[], apps={})
    k.escalate_fn = lambda: False
    o = k.run()
    ok("ladder: unsolved → a bug-report draft for the developers and a promise to look again",
       o["state"] == "unsolved" and o.get("upstream_draft") and os.path.exists(o["upstream_draft"])
       and "look again" in o["speech"], o)
    apt = os.path.join(SCRATCH, "history2.log")
    later = time.strftime("%Y-%m-%d  %H:%M:%S", time.localtime(time.time() + 5))
    open(apt, "w").write(f"\nStart-Date: {later}\nCommandline: apt upgrade\nUpgrade: linux-firmware:amd64 (1, 2)\n"
                         f"End-Date: {later}\n")
    again = []
    inv.retry_due(apt_path=apt, start=again.append)
    ok("ladder: after a firmware update, the unsolved problem is investigated again (once)",
       again == ["my wifi keeps dropping"] and inv.retry_due(apt_path=apt, start=again.append) == [], again)


# ── 9. kernel work ─────────────────────────────────────────────────────
HELLO_C = r'''#include <linux/module.h>
#include <linux/init.h>
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("DEMASCAS build check");
static int __init hello_init(void) { pr_info("demascas hello\n"); return 0; }
static void __exit hello_exit(void) { }
module_init(hello_init);
module_exit(hello_exit);
'''


def test_more_kernel():
    import shutil as _sh
    import subprocess as sp
    from core.doctor import kernel as K
    ok("kernel: parameters that change how the system boots at its core are refused",
       K.check_params("init=/bin/sh")[1] and K.check_params("root=/dev/sda1")[1] and K.check_params("a;b")[1])
    ok("kernel: ordinary parameters are accepted", K.check_params("rtw89_pci.disable_aspm_l1=y pcie_aspm=off")[0]
       == ["rtw89_pci.disable_aspm_l1=y", "pcie_aspm=off"])
    cmd = "BOOT_IMAGE=/vmlinuz-7.0.0-43-generic root=UUID=abc ro quiet splash"
    plan = K.kernel_param_test("pcie_aspm=off", proc_cmdline=cmd, kver="7.0.0-43-generic")
    ok("kernel: a one-boot test is a plan (entry, check, grub-reboot once, manual restart) — nothing ran",
       plan["ok"] and any("grub-reboot demascas-test" in s.get("command", "") for s in plan["steps"])
       and plan["steps"][-1]["kind"] == "manual" and K.load_state()["status"] == "prepared", plan)
    # run the generated /etc/grub.d script against a fake grub-mkconfig_lib and check GRUB accepts its output
    lib = os.path.join(SCRATCH, "grublib")
    os.makedirs(lib, exist_ok=True)
    open(os.path.join(lib, "grub-mkconfig_lib"), "w").write(
        'grub_probe=echo\nprepare_grub_to_access_device() { echo "insmod ext2"; echo "search --no-floppy --fs-uuid --set=root 1234-abcd"; }\n'
        'make_system_path_relative_to_its_root() { echo "${1#/boot}"; }\n')
    script = K.grub_test_script("7.0.0-43-generic", K.base_cmdline(cmd), ["pcie_aspm=off"])
    sp_path = os.path.join(SCRATCH, "41_test")
    open(sp_path, "w").write(script.replace('[ -e "/boot/vmlinuz-$KVER" ] || exit 0', ""))
    out = sp.run(["sh", sp_path], capture_output=True, text=True, env={"pkgdatadir": lib, "PATH": "/usr/bin:/bin"})
    cfg = os.path.join(SCRATCH, "test.cfg")
    open(cfg, "w").write(out.stdout)
    gsc = _sh.which("grub-script-check")
    valid = sp.run([gsc, cfg], capture_output=True, text=True).returncode == 0 if gsc else True
    ok("kernel: the test GRUB entry is valid GRUB syntax, has the params, keeps root/ro and drops BOOT_IMAGE",
       valid and "--id demascas-test" in out.stdout and "pcie_aspm=off" in out.stdout and "root=UUID=abc ro" in out.stdout
       and "BOOT_IMAGE" not in out.stdout and "initrd /initrd.img-7.0.0-43-generic" in out.stdout, out.stdout + out.stderr)

    st = K.load_state()
    st["boot_id"] = "another-boot"
    K.save_state(st)
    ok("kernel: after a good test boot, it offers to make it permanent",
       "make it permanent" in K.after_boot(proc_cmdline=cmd + " pcie_aspm=off", vitals_fn=lambda: []))
    st["status"] = "prepared"
    K.save_state(st)
    ok("kernel: if the test boot didn't happen, it says so and offers to remove the entry",
       "didn't come up" in K.after_boot(proc_cmdline=cmd))
    ok("kernel: making it permanent writes grub.d/demascas.cfg and removes the test entry",
       "demascas.cfg" in K.make_permanent_steps()[0]["command"] and "rm -f /etc/grub.d/41_demascas_test" in K.make_permanent_steps()[0]["command"])

    no_room = K.kernel_build_plan("/tmp/x.patch", free_gb=60)
    ok("kernel: a kernel build that would cut into your 50 GB is refused with how much to free",
       not no_room["ok"] and "Free 15 GB" in no_room["speech"], no_room["speech"])
    patch = os.path.join(SCRATCH, "fix.patch")
    open(patch, "w").write("--- a/x\n+++ b/x\n")
    kb = K.kernel_build_plan(patch, free_gb=120, kver="7.0.0-43-generic")
    ok("kernel: a kernel build plan installs an EXTRA kernel, signs it, and tests one boot",
       kb["ok"] and any("sbsign" in s.get("command", "") for s in kb["steps"])
       and any("grub-reboot" in s.get("command", "") for s in kb["steps"]) and "stays the default" in kb["steps"][5]["title"])
    steps = K.dkms_plan("demascas_hello", "1.0", "/tmp/src", sb={"secure_boot": True, "mok_enrolled": False, "mok_cert": True})
    ok("kernel: DKMS plan asks to enrol the MOK key only when it isn't enrolled",
       steps[0]["kind"] == "manual" and "mokutil --import" in steps[0]["how"]
       and K.dkms_plan("demascas_hello", "1.0", "/tmp/src", sb={"secure_boot": True, "mok_enrolled": True, "mok_cert": True})[0]["kind"] == "command")

    boot = os.path.join(SCRATCH, "boot")
    os.makedirs(boot, exist_ok=True)
    for k in ("7.0.0-43-generic", "7.0.0-44-generic"):
        open(os.path.join(boot, f"vmlinuz-{k}"), "w").write("x")
    open(os.path.join(boot, "initrd.img-7.0.0-43-generic"), "w").write("x")
    probs = K.new_kernel_ready(sh=lambda argv, timeout=30: (0, "nvidia/580.1, 7.0.0-43-generic, x86_64: installed\n"), boot=boot)
    ok("kernel: after an update, 'don't reboot yet' catches a missing initramfs and an unbuilt NVIDIA module",
       any("no initramfs" in p for p in probs) and any("nvidia isn't built for kernel 7.0.0-44" in p for p in probs), probs)

    src = os.path.join(SCRATCH, "hello_mod")
    os.makedirs(src, exist_ok=True)
    open(os.path.join(src, "demascas_hello.c"), "w").write(HELLO_C)
    open(os.path.join(src, "Makefile"), "w").write("obj-m += demascas_hello.o\n")
    t = time.time()
    r = K.build_module(src)
    ok(f"kernel: a real out-of-tree module builds against the installed headers, in the sandbox "
       f"({time.time() - t:.0f} s; not loaded)", r["ok"] and r["modules"][0].endswith("demascas_hello.ko"), r["text"][-600:])


# ── 10. the troubleshooter uses DEMASCAS's own read-only tools as tests ─
def test_more_tool_tests():
    from core import registry as Rg
    from core.doctor import investigate as inv
    calls = []
    fake_tools = {"device_status": lambda name="": calls.append(name) or "Sony WH-1000: problem — no driver bound",
                  "delete_file": lambda path="": calls.append(path) or "deleted"}
    reg = Rg.Registry(fake_tools, [], {}, mutating=frozenset())
    i = inv.Investigation("my headset doesn't work", llm=lambda *a, **k: None, runner=lambda c: (0, ""),
                          state=lambda: {}, research=lambda q, **k: {"leads": [], "patches": [], "suggestions": {}, "pages": []}, announce=lambda *a, **k: None,
                          act=lambda *a, **k: None, settle=0, doctor_findings=[], apps={})
    i.tool_call = lambda name, args: reg.invoke(name, args)
    ran = i.run_tests([{"id": "H1", "cause": "no driver", "test": 'tool:device_status {"name": "headset"}'},
                       {"id": "H2", "cause": "x", "test": 'tool:delete_file {"path": "/home/x"}'}])
    ok("troubleshooter: a test can be a read-only DEMASCAS tool; one that changes things is refused",
       ran == 1 and calls == ["headset"] and any("no driver bound" in e["text"] for e in i.evidence)
       and any("refused" in f and "delete_file" in f for f in i.feedback), (ran, calls, i.feedback))


# ── 11. a GPU power limit stuck after resume is noticed and reset ──────
def test_more_gpu_cap():
    from core.doctor import deep
    state = {"limit": 25.0}
    power = lambda: (0, f"        Current Power Limit : {state['limit']:.2f} W\n        Default Power Limit : 80.00 W\n")
    orig = deep.sh
    deep.sh = lambda argv, timeout=10: power() if argv[0] == "nvidia-smi" else (0, "balanced")
    ran = []
    try:
        f = deep.gpu_power_capped()
        ok("gpu: a power limit stuck far below the default is a finding with a reset fix",
           f and f[0]["id"] == "gpu_power_capped" and "powerprofilesctl" in f[0]["fix"]["command"], f)
        said = deep.reset_gpu_power_cap(sh_fn=lambda cmd: ran.append(cmd) or state.update(limit=80.0))
        ok("gpu: the watch resets it (profile toggled back to where it was) and says so",
           ran and 'set "$p"' in ran[0] and said and "80 watts" in said, (ran, said))
        ok("gpu: a healthy limit is left alone", deep.reset_gpu_power_cap(sh_fn=lambda c: ran.append(c)) is None
           and len(ran) == 1)
    finally:
        deep.sh = orig


# ── 12. a fresh ~/.demascas: the folders features write into are created on demand ──
def test_more_fresh_home():
    old = os.environ["DEMASCAS_HOME"]
    os.environ["DEMASCAS_HOME"] = os.path.join(SCRATCH, "brand-new-home")
    try:
        from core.doctor import sentinel as S
        from core.utils import data_dir
        st = S.Store()          # the default path (doctor/events.db) — crashed the tool server on 2026-11-24
        ok("fresh home: the sentinel's event store opens without a doctor/ folder existing",
           os.path.exists(st.path) and st.path.endswith("doctor/events.db"))
        p = data_dir("doctor", "retry.json")
        ok("fresh home: data_dir makes the parent of a file, not a folder named like the file",
           os.path.isdir(os.path.dirname(p)) and not os.path.exists(p))
    finally:
        os.environ["DEMASCAS_HOME"] = old


def test_more_driver_fixes():
    """Reading a driver's source for THIS device, applying an official patch, and the driver install's exact undo."""
    from actuators import site_readers
    from core.doctor import kernel
    from core.safety import recipes
    print("\n── driver source / official patch / undo ──")
    src = {"Makefile": "snd-pci-acp6x-y := pci-acp6x.o\nsnd-soc-acp6x-mach-y := acp6x-mach.o\n"
                       "obj-$(CONFIG_SND_SOC_AMD_ACP6x) += snd-pci-acp6x.o\nobj-$(CONFIG_SND_SOC_AMD_YC_MACH) += snd-soc-acp6x-mach.o\n",
           "pci-acp6x.c": ('#include "acp6x.h"\nstatic int probe(struct pci_dev *pci)\n{\n'
                           '\t/* Yellow Carp device check */\n\tswitch (pci->revision) {\n\tcase 0x60:\n\tcase 0x6f:\n'
                           '\t\tbreak;\n\tdefault:\n\t\treturn -ENODEV;\n\t}\n\treturn 0;\n}\n'),
           "acp6x.h": "#define ACP_DEVICE_ID 0x15E2\n",
           "acp6x-mach.c": ('static const struct dmi_system_id q[] = {\n\t{ .matches = {\n'
                            '\t\tDMI_MATCH(DMI_BOARD_VENDOR, "HP"),\n\t\tDMI_MATCH(DMI_BOARD_NAME, "8A42"),\n\t} },\n'
                            '\t{ .matches = {\n\t\tDMI_MATCH(DMI_PRODUCT_NAME, "OMEN by HP Gaming Laptop 16z-n000"),\n\t} },\n};\n')}
    sh = lambda argv, timeout=30: (0, "/lib/modules/7.0.0-43-generic/kernel/sound/soc/amd/yc/snd-pci-acp6x.ko.zst")
    real_log = site_readers.driver_log
    site_readers.driver_log = lambda path, url="": None
    gap = {"id": "1022:15e2", "revision": "0x62"}
    try:
        t = kernel.driver_accepts("snd_pci_acp6x", gap, sh=sh, kver="7.0.0-43-generic", board="8E35",
                                  model="OMEN Gaming Laptop 16-ap0xxx", src=src)
    finally:
        site_readers.driver_log = real_log
    ok("driver source: the id is found, revision 0x62 NOT listed (with file:line), this board NOT in the DMI table",
       "acp6x.h:1" in t and "pci-acp6x.c:5" in t and "0x60, 0x6f" in t and "revision 0x62: NOT listed" in t
       and "8E35, OMEN Gaming Laptop 16-ap0xxx): NOT listed" in t, t)
    t2 = kernel.driver_accepts("snd_pci_acp6x", gap, sh=sh, kver="7.0.0-43-generic", board="8A42", model="x", src=src)
    ok("…and a board that IS in the table is found (the kernel's substring rule, not a loose word match)",
       "LISTED at acp6x-mach.c" in t2, t2)
    v_yc, v_rpl = {}, {}
    kernel.driver_accepts("snd_pci_acp6x", gap, sh=sh, kver="7.0.0-43-generic", board="8E35", model="OMEN 16-ap0xxx",
                          src=src, verdict=v_yc)
    v_rpl.update(module="snd_rpl_pci_acp6x", rel="sound/soc/amd/rpl", id_listed=True, rev_check="rpl.c:111",
                 rev_listed=True, dmi_file=None, dmi_listed=None)
    sug = kernel.suggest_driver_fix({**gap, "addr": "0000:06:00.5", "driver": "snd_rpl_pci_acp6x"}, [v_rpl, v_yc],
                                    "8E35", "OMEN 16-ap0xxx")
    ok("code derives the driver change from the source: accept rev 0x62 at its check + add this board to the DMI table,"
       " block the driver holding it", sug and sug["module"] == "snd_pci_acp6x" and "revision 0x62" in sug["goal"]
       and "pci-acp6x.c:5" in sug["goal"] and '"8E35"' in sug["goal"] and sug["blacklist"] == ["snd_rpl_pci_acp6x"], sug)

    patch = ("From abc Mon Sep 17 00:00:00 2001\nSubject: [PATCH] ASoC: amd: yc: accept 0x62\n\n---\n"
             "diff --git a/sound/soc/amd/yc/pci-acp6x.c b/sound/soc/amd/yc/pci-acp6x.c\n"
             "--- a/sound/soc/amd/yc/pci-acp6x.c\n+++ b/sound/soc/amd/yc/pci-acp6x.c\n"
             "@@ -5,6 +5,7 @@ static int probe(struct pci_dev *pci)\n"
             " \tswitch (pci->revision) {\n \tcase 0x60:\n+\tcase 0x62:\n \tcase 0x6f:\n \t\tbreak;\n \tdefault:\n")
    built = []
    old_home = os.environ["DEMASCAS_HOME"]
    os.environ["DEMASCAS_HOME"] = os.path.join(SCRATCH, "driver-home")
    try:
        r = kernel.upstream_patch("snd_pci_acp6x", patch, "https://git.kernel.org/x", ["snd_rpl_pci_acp6x"], "0000:06:00.5",
                                  get=lambda url, timeout=30: src.get(url.split("/")[-1].split("?")[0]), sh=sh,
                                  build=lambda d: built.append(d) or {"ok": True, "text": ""}, kver="7.0.0-43-generic")
        bad = kernel.upstream_patch("snd_pci_acp6x", patch.replace("sound/soc/amd/yc", "drivers/usb/x"), "u", [], "",
                                    get=lambda url, timeout=30: None, sh=sh, kver="7.0.0-43-generic")
    finally:
        os.environ["DEMASCAS_HOME"] = old_home
    ok("official patch: applied to this kernel's source with patch(1), built in the sandbox, packaged for DKMS",
       r.get("ok") and built and "case 0x62" in open(os.path.join(r["pkg"], "pci-acp6x.c")).read()
       and os.path.exists(os.path.join(r["pkg"], "dkms.conf")) and "dkms install -m demascas-snd-pci-acp6x" in r["steps"][0]["command"],
       r)
    ok("…a patch touching files outside the driver is refused", not bad["ok"] and "outside" in bad["why"], bad)
    rec = recipes.prepare(r["steps"][0]["command"])
    ok("the driver install is one journaled change with an exact undo (DKMS module out, stock driver back)",
       rec.root and rec.reversible and rec.undo and "dkms remove -m demascas-snd-pci-acp6x" in rec.undo[0]
       and "modprobe snd_rpl_pci_acp6x" in rec.undo[0], rec)
    from actuators.shell import classify_command
    ok("the verify step only looks (runs without asking)", classify_command(r["steps"][1]["command"]) == "read_only",
       r["steps"][1]["command"])

    # the patch writer: slips repaired, half-done patches sent back, newer official fixes carried over
    files = {"pci-acp6x.c": src["pci-acp6x.c"], "acp6x-mach.c": src["acp6x-mach.c"]}
    slip = ("<<<EDIT file.c>>>\n<<<FIND>>>\nswitch (pci->revision) {\n  case 0x60:\n<<<END>>>\n<<<REPLACE>>>\n"
            "\tswitch (pci->revision) {\n\tcase 0x60:\n\tcase 0x62:\n<<<END>>>")
    fixed = kernel._fix_edit_names(slip, files)
    ok("edit slips repaired: placeholder file name, stray END, different indentation (unique match only)",
       "<<<EDIT pci-acp6x.c>>>" in fixed and "<<<FIND>>>\n\tswitch (pci->revision) {\n\tcase 0x60:\n<<<REPLACE>>>" in fixed, fixed)
    req = {"revision": "0x62", "board": "8E35", "product": "OMEN 16-ap0xxx", "device": gap}
    unmet = kernel.goal_unmet({**src, "pci-acp6x.c": src["pci-acp6x.c"].replace("case 0x60:", "case 0x60:\n\tcase 0x62:")},
                              req, "sound/soc/amd/yc")
    ok("a patch that compiles but leaves the board out of the DMI table is NOT done", len(unmet) == 1 and "8E35" in unmet[0], unmet)
    commits = [{"title": "ASoC: amd: yc: Fall back to DMI quirk table when _WOV returns 0"},
               {"title": "ASoC: amd: yc: Add DMI quirk for Acer Nitro"}, {"title": "ASoC: Address PCM constraint issues"}]
    ok("newer official commits about what the goal changes are picked for carrying over",
       [c["title"] for c in kernel.relevant_backports(commits, "add this machine to the DMI quirk table")] ==
       ["ASoC: amd: yc: Fall back to DMI quirk table when _WOV returns 0", "ASoC: amd: yc: Add DMI quirk for Acer Nitro"])
    calls = []

    def half_then_full(system, user):
        calls.append(user)
        rev = ("<<<EDIT pci-acp6x.c>>>\n<<<FIND>>>\n\tcase 0x60:\n<<<REPLACE>>>\n\tcase 0x60:\n\tcase 0x62:\n<<<END>>>")
        if len(calls) == 1:
            return rev + "\nacp6x-mach.c"
        return rev + ('\n<<<EDIT acp6x-mach.c>>>\n<<<FIND>>>\n\t\tDMI_MATCH(DMI_BOARD_NAME, "8A42"),\n<<<REPLACE>>>\n'
                      '\t\tDMI_MATCH(DMI_BOARD_NAME, "8A42"),\n\t} },\n\t{ .matches = {\n\t\tDMI_MATCH(DMI_BOARD_VENDOR, "HP"),\n'
                      '\t\tDMI_MATCH(DMI_BOARD_NAME, "8E35"),\n<<<END>>>')
    os.environ["DEMASCAS_HOME"] = os.path.join(SCRATCH, "driver-home2")
    try:
        dp = kernel.driver_patch("snd_pci_acp6x", "accept revision 0x62 in pci-acp6x.c and add board 8E35 to acp6x-mach.c",
                                 llm=half_then_full, get=lambda url, timeout=30: src.get(url.split("/")[-1].split("?")[0]),
                                 sh=sh, build=lambda d: {"ok": True, "text": ""}, kver="7.0.0-43-generic", require=req)
    finally:
        os.environ["DEMASCAS_HOME"] = old_home
    ok("…the half-done attempt is sent back with what's missing, the full one is packaged",
       dp.get("ok") and len(calls) == 2 and "isn't in the DMI quirk table" in calls[1] and '"8E35"' in dp["diff"], dp)


def main():
    test_validators()
    test_store()
    stop = test_server()
    test_policy()
    test_client()
    stop.set()
    for name in [n for n in dir(sys.modules[__name__]) if n.startswith("test_more_")]:
        getattr(sys.modules[__name__], name)()
    n_ok = sum(1 for _, c in results if c)
    print(f"\n{n_ok}/{len(results)} passed  (scratch: {SCRATCH})")
    sys.exit(0 if n_ok == len(results) else 1)


if __name__ == "__main__":
    main()
