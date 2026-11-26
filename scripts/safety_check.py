#!/usr/bin/env python3
"""Checks for the failsafes (core/safety) — recorded command output and scratch folders;
nothing on the system is changed and no timers are armed.

    ../venv/bin/python scripts/safety_check.py
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DEMASCAS_HOME"] = HOME = tempfile.mkdtemp(prefix="demascas-safety-")
os.environ["DEMASCAS_SAFETY_ROOT"] = RBASE = tempfile.mkdtemp(prefix="demascas-safety-root-")
os.environ["DEMASCAS_SAFETY_NO_TIMER"] = "1"
os.environ["DEMASCAS_NO_UI"] = "1"

from core.safety import guard, journal, recipes, rootwrap, tools, vitals  # noqa: E402

failures = 0


def check(name, cond, detail=""):
    global failures
    failures += not cond
    print(f"{'✓' if cond else '✗'} {name}" + (f"  — {detail}" if detail and not cond else ""))


def fake(outputs):
    def sh(cmd, timeout=10):
        for prefix, out in outputs.items():
            if cmd.startswith(prefix):
                return out() if callable(out) else out
        return 0, ""
    return sh


# ── recipes: the undo is worked out before running ──
sh = fake({"gsettings get org.gnome.desktop.interface color-scheme": (0, "'default'"),
           "wpctl inspect 73": (0, 'id 73\n  * media.class = "Audio/Source"'),
           "wpctl inspect @DEFAULT_AUDIO_SOURCE@": (0, 'id 44, type PipeWire:Interface:Node\n  * media.class = "Audio/Sink"'),
           "wpctl get-volume @DEFAULT_AUDIO_SINK@": (0, "Volume: 0.94 [MUTED]"),
           "systemctl --user is-active syncthing": (0, "inactive"), "systemctl --user is-enabled syncthing": (0, "disabled"),
           "nmcli radio wifi": (0, "enabled"),
           "nmcli -t -f NAME connection show --active": (0, "Home WiFi\nlo"),
           "nmcli -g ipv4.dns,ipv4.ignore-auto-dns connection show": (0, "\nno"),
           "bluetoothctl info": (0, "Connected: no"), "uname -r": (0, "7.0.0-43-generic"),
           "apt-get -s install": (0, "Inst libfoo1 (1.2 Ubuntu:26.04/noble [amd64])\nInst foo (1.2 Ubuntu:26.04/noble [amd64])\n"),
           "apt-get -s remove gnome-shell-extension": (0, "Remv gnome-shell-extension-x [3]\nRemv gnome-shell [48.1]\n"),
           "apt-get -s remove": (0, "Remv cowsay [3.04]\n"),
           "apt-get -s dist-upgrade": (0, "Inst linux-image-7.1 (7.1 Ubuntu)\nInst vim [2:9.0] (2:9.1 Ubuntu)\n"),
           })
cases = [
    ("gsettings set org.gnome.desktop.interface color-scheme prefer-dark",
     ["gsettings set org.gnome.desktop.interface color-scheme ''\"'\"'default'\"'\"''"], {"display"}),
    ("wpctl set-default 73", ["wpctl set-default 44"], {"audio_in"}),
    ("wpctl set-volume @DEFAULT_AUDIO_SINK@ 0.6", ["wpctl set-volume @DEFAULT_AUDIO_SINK@ 0.94", "wpctl set-mute @DEFAULT_AUDIO_SINK@ 1"], {"audio_out"}),
    ("systemctl --user enable --now syncthing", ["systemctl --user disable syncthing", "systemctl --user stop syncthing"], {"network"}),
    ("nmcli radio wifi off", ["nmcli radio wifi on"], {"network"}),
    ("nmcli connection up 'Cafe WiFi'", ["nmcli connection down 'Cafe WiFi'", "nmcli connection up 'Home WiFi'"], {"network"}),
    ("bluetoothctl connect AA:BB:CC:DD:EE:FF", ["bluetoothctl disconnect AA:BB:CC:DD:EE:FF"], {"bluetooth"}),
    ("sudo apt install foo", ["sudo apt-get remove -y libfoo1 foo"], {"units"}),
    ("sudo apt remove cowsay", ["sudo apt-get install -y --allow-downgrades cowsay=3.04"], set()),
]
for cmd, undo, scope in cases:
    r = recipes.prepare(cmd, sh)
    check(f"undo for '{cmd}'", r.reversible and r.undo == undo and scope <= r.scope, (r.undo, r.scope, r.why_not))
r = recipes.prepare("sudo apt full-upgrade", sh)
check("a full upgrade with a new kernel needs a snapshot", r.snapshot and r.root, r)
r = recipes.prepare("frobnicate --everything", sh)
check("an unknown command is irreversible", not r.reversible and "frobnicate" in r.why_not)
r = recipes.prepare("sudo cp ~/new.conf /etc/default/grub", sh)
check("editing GRUB settings: snapshot + backup, as root", r.snapshot and r.root and r.backups[0][0] == "/etc/default/grub", r)

# rm never deletes
scratch = tempfile.mkdtemp()
victim = os.path.join(scratch, "notes.txt")
open(victim, "w").write("keep me")
r = recipes.prepare(f"rm -f {victim}", sh, change_files=os.path.join(scratch, "change"))
check("rm becomes a move into the change folder", "mv --" in r.run and "rm" not in r.run.split("&&")[-1] and r.moves, r.run)

# protected
for cmd in ["systemctl stop NetworkManager", "sudo systemctl mask gdm", "pkill gnome-shell", "killall pipewire",
            "sudo apt remove gnome-shell-extension", f"rm -rf {ROOT}", "echo x | sudo tee /etc/sudoers.d/demascas",
            f"rm -rf {os.path.expanduser('~')}/.demascas"]:
    a = guard.assess(cmd, sh)
    check(f"protected: {cmd}", a["tier"] == "protected", a)
check("restarting pipewire is allowed (guarded)", guard.assess("systemctl --user restart pipewire", sh)["tier"] == "reversible")
check("read-only commands aren't changes", guard.assess("wpctl status", sh)["tier"] == "read_only")
speech, extra = guard.confirm_speech("frobnicate --all", "I", sh)
check("the question warns when it can't be undone", "can't undo" in speech and extra.get("irreversible_ok"), speech)

# ── vitals ──
before = {"network": {"ok": True, "detail": "full"}, "audio_in": {"ok": False, "detail": "Audio/Sink"},
          "units": {"ok": True, "detail": "apport.service"}, "display": {"ok": True, "detail": "2 monitor(s)"}}
after = {"network": {"ok": False, "detail": "none"}, "audio_in": {"ok": False, "detail": "Audio/Sink"},
         "units": {"ok": True, "detail": "apport.service,bluetooth.service"}, "display": {"ok": True, "detail": "1 monitor(s)"}}
bad = vitals.regressions(before, after)
check("regressions: network lost, a newly failed service, a monitor went dark", set(bad) == {"network", "units", "display"}, bad)
check("something broken before (no mic) never counts", "audio_in" not in bad)

# ── guard: a change that breaks a vital is undone at once ──
conf = os.path.join(scratch, "app.conf")
open(conf, "w").write("good=1\n")
state = {"broken": False}
vsh = fake({"nmcli -t -f CONNECTIVITY general": lambda: (0, "none" if state["broken"] else "full")})


def run(cmd):
    out = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True)
    state["broken"] = "bad" in cmd
    return out.returncode, out.stdout


# a file edit through the guard, scope forced to include the network check
orig_prepare = recipes.prepare


def prepare_with_network(cmd, sh=recipes.default_sh, change_files="/tmp/x"):
    r = orig_prepare(cmd, sh, change_files)
    r.scope |= {"network"}
    return r
recipes.prepare = prepare_with_network
res = guard.apply(f"echo bad=1 > {conf}", sh=vsh, run=run, settle=0, watch=0, background=False)
check("a change that broke the network was reverted right away", res["status"] == "reverted" and res["regressions"] == ["network"]
      and open(conf).read() == "good=1\n", (res, open(conf).read()))
state["broken"] = False
res = guard.apply(f"echo fine=1 > {conf}", sh=vsh, run=run, settle=0, watch=0, background=False)
e = journal.load(res["id"])
check("a change that broke nothing is kept", res["status"] == "watching" and e["status"] == "kept" and open(conf).read() == "fine=1\n",
      (res, e["status"]))
check("…and 'undo that' restores the file", "undid" in tools.undo_change("last") and open(conf).read() == "good=1\n", open(conf).read())
res = guard.apply(f"echo x > {conf} && false", sh=vsh, run=run, settle=0, watch=0, background=False)
check("a command that fails part-way is put back", res["status"] == "failed" and open(conf).read() == "good=1\n", (res, open(conf).read()))
res = guard.apply("frobnicate --all", origin="troubleshooter", sh=vsh, run=run)
check("automatic fixes may never be irreversible", res["status"] == "refused")
res = guard.apply("frobnicate --all", sh=vsh, run=run)
check("an irreversible command needs a yes to 'I can't undo this'", res["status"] == "needs_confirmation"
      and json.loads(res["text"])["pending_args"]["irreversible_ok"])
recipes.prepare = orig_prepare

# ── root changes: the wrapper backs up, runs, writes its result; undo restores ──
target = os.path.join(scratch, "system.conf")
open(target, "w").write("old\n")
entry = journal.new("test root change", f"echo new | sudo tee {target}", root=True)
r = recipes.prepare(f"echo new | sudo tee {target}", sh, change_files=os.path.join(RBASE, entry["id"], "files"))
apply_sh, undo_sh = rootwrap.wrapper_script(entry, r, snapshot_required=True)
ok_syntax = all(subprocess.run(["bash", "-n"], input=t, text=True).returncode == 0 for t in (apply_sh, undo_sh))
check("the root wrapper and its undo script are valid bash", ok_syntax)
runnable = (apply_sh.replace('if [ "$(id -u)" -ne 0 ]; then echo "Run it with sudo"; exit 1; fi', "")
            .replace('read -r -p "Press Enter to go ahead (Ctrl+C to cancel) " _', "")
            .replace("systemd-run", "true"))
path = os.path.join(scratch, "apply.sh")
open(path, "w").write(runnable)
p = subprocess.run(["bash", path], capture_output=True, text=True)
code = open(os.path.join(journal.change_dir(entry["id"]), "result", "exit_code")).read().strip()
check("root wrapper ran the change and reported its exit code", code == "0" and open(target).read() == "new\n", (code, p.stdout[-300:], p.stderr[-300:]))
undo_path = os.path.join(RBASE, entry["id"], "undo.sh")
undo_text = open(undo_path).read().replace('if [ "$(id -u)" -ne 0 ]; then echo "Run it with sudo"; exit 1; fi', "")
open(undo_path, "w").write(undo_text)
subprocess.run(["bash", undo_path, "manual"], capture_output=True)
check("its undo restores the backed-up file", open(target).read() == "old\n", open(target).read())
check("the timer mode does nothing once kept", "--timer" in undo_sh and 'keep" ]' in undo_sh)
check("'sudo a ; sudo b' runs as 'a ; b' inside the wrapper", rootwrap._strip_sudo("sudo a ; sudo -E b && c | sudo tee x") == "a ; b && c | tee x",
      rootwrap._strip_sudo("sudo a ; sudo -E b && c | sudo tee x"))
big = recipes.prepare("sudo apt full-upgrade", sh)
apply_big, _ = rootwrap.wrapper_script(journal.new("upgrade", "sudo apt full-upgrade", root=True), big, snapshot_required=True)
check("a big change takes a snapshot first and stops if it fails", "timeshift --create" in apply_big and "exit 91" in apply_big)

# ── crash recovery, ordering, plans, "undo that" vs Ctrl+Z ──
f2 = os.path.join(scratch, "half.conf")
open(f2, "w").write("before\n")
e = journal.new("half-done change", f"echo after > {f2}")
backup = os.path.join(journal.change_dir(e["id"]), "files", "b")
subprocess.run(["cp", "-a", f2, backup])
e.update(undo=[f"cp -a {backup} {f2}"], scope=["network"], vitals_before={"network": {"ok": True, "detail": "full"}})
journal.save(e)
open(f2, "w").write("after\n")
guard.recover(sh=vsh)
check("a change left 'applying' by a crash is undone at startup", open(f2).read() == "before\n" and journal.load(e["id"])["status"] == "reverted",
      (open(f2).read(), journal.load(e["id"])["status"]))

order = []
log = os.path.join(scratch, "order.log")
for n in (1, 2, 3):
    x = journal.new(f"plan step {n}", f"step{n}", plan_id="777")
    x.update(undo=[f"echo {n} >> {log}"], status="kept")
    journal.save(x)
    time.sleep(0.01)
tools.undo_plan("777")
check("'undo the plan' undoes its changes newest first", open(log).read().split() == ["3", "2", "1"], open(log).read())
old = journal.new("an old change", "x")
old.update(undo=["true"], status="kept", at=time.time() - 3600)
journal.save(old)
for x in journal.all_entries():
    if x["id"] != old["id"] and journal.undoable(x):
        x["status"] = "undone"
        journal.save(x)
check("'undo that' with nothing of ours in the last 10 min → the app's Ctrl+Z", tools.undo_change("last", recent_only=True) == tools.NOTHING_RECENT)
check("'what did you change today' lists it", "change" in tools.list_changes("today"))

# ── aftercare: kept, then a vital breaks → ask; no answer + critical → undo ──
f3 = os.path.join(scratch, "after.conf")
open(f3, "w").write("orig\n")
k = journal.new("change watched by aftercare", f"echo later > {f3}")
bk = os.path.join(journal.change_dir(k["id"]), "files", "b3")
subprocess.run(["cp", "-a", f3, bk])
k.update(undo=[f"cp -a {bk} {f3}"], status="kept", scope=["network"],
         vitals_before={"network": {"ok": True, "detail": "full"}})
journal.save(k)
open(f3, "w").write("later\n")
asked = []
broken = fake({"nmcli -t -f CONNECTIVITY general": (0, "none")})
guard.aftercare_once(now=time.time(), sh=broken, announce=lambda s, **kw: asked.append((s, kw)))
check("aftercare asks when a vital breaks after a kept change", asked and asked[0][1].get("pending_tool") == "undo_change", asked)
guard.aftercare_once(now=time.time() + guard.ANSWER_WAIT + 1, sh=broken, announce=lambda s, **kw: None)
check("…and undoes it when nobody answers and it's critical", open(f3).read() == "orig\n", open(f3).read())

# ── housekeeping ──
gone = journal.prune(now=time.time() + 31 * 86400)
left = journal.all_entries()
check("changes older than 30 days are forgotten (unless still in progress)", gone >= 1
      and all(x["status"] in ("applying", "watching") for x in left), [(x["title"], x["status"]) for x in left])

print(f"\n{'all passed' if not failures else f'{failures} failed'}")
sys.exit(1 if failures else 0)
