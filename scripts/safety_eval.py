#!/usr/bin/env python3
"""Live failsafe checks on this machine — every change is small and put back.

    ../venv/bin/python scripts/safety_eval.py [--disruptive]

  settings    gsettings change through the guard → kept → "undo that" restores it
  files       create + delete → undo brings the file back → undo again removes it
  deadman     change, then the process dies before confirming → the systemd timer reverts it
  app         quit GNOME Calculator gently → undo opens it again
  tabs        (if Brave's debugging port is up) close a tab DEMASCAS opened → undo reopens it
  --disruptive: wifi   `nmcli radio wifi off` breaks the network vital → reverted in seconds (~5 s offline)
"""

import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DEMASCAS_HOME"] = HOME = tempfile.mkdtemp(prefix="demascas-safety-eval-")

from core.safety import guard, journal, tools  # noqa: E402

results = []


def sh(cmd):
    from core.utils import system_env
    return subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, env=system_env()).stdout.strip()


def score(name, ok, detail=""):
    results.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))


KEY = "org.gnome.desktop.interface clock-show-seconds"


def settings():
    before = sh(f"gsettings get {KEY}")
    flip = "false" if before == "true" else "true"
    r = guard.apply(f"gsettings set {KEY} {flip}", why="clock seconds (test)", settle=1, watch=2, background=False)
    changed = sh(f"gsettings get {KEY}")
    kept = journal.load(r["id"])["status"] == "kept"
    msg = tools.undo_change("last")
    score("settings: guarded change kept, then undone", changed == flip and kept and sh(f"gsettings get {KEY}") == before,
          f"{before} → {changed} → {sh(f'gsettings get {KEY}')}; {msg}")


def files():
    from actuators.file_system import create_file, delete_file
    d = tempfile.mkdtemp(dir=os.path.expanduser("~/Desktop"))
    p = os.path.join(d, "demascas-safety-test.txt")
    create_file(p, "hello")
    delete_file(p)
    gone = not os.path.exists(p)
    tools.undo_change("last")
    back = os.path.exists(p) and open(p).read() == "hello"
    tools.undo_change("last")
    removed = not os.path.exists(p)
    trash = os.path.expanduser("~/.local/share/Trash")
    for f in os.listdir(os.path.join(trash, "info")):
        if f.startswith("demascas-safety-test"):
            os.remove(os.path.join(trash, "info", f))
            subprocess.run(["rm", "-f", os.path.join(trash, "files", f[:-len(".trashinfo")])])
    os.rmdir(d)
    score("files: delete → undo restores it → undo removes the created file", gone and back and removed)


def deadman():
    before = sh(f"gsettings get {KEY}")
    flip = "false" if before == "true" else "true"
    code = ("import os; from core.safety import guard; guard.TIMER = 6; "
            f"guard.apply('gsettings set {KEY} {flip}', why='crash test', settle=0.5, watch=60); os._exit(0)")
    subprocess.run([sys.executable, "-c", code], cwd=ROOT, env={**os.environ}, capture_output=True)
    during = sh(f"gsettings get {KEY}")
    time.sleep(10)
    after = sh(f"gsettings get {KEY}")
    score("deadman: DEMASCAS died mid-change → the timer reverted it", during == flip and after == before,
          f"{before} → {during} (crash) → {after}")


def app():
    if not os.path.exists("/usr/share/applications/org.gnome.Calculator.desktop"):
        return score("app: gnome-calculator not installed — skipped", True)
    from actuators import system_control_linux as scl
    subprocess.Popen(["gtk-launch", "org.gnome.Calculator"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(3)
    msg = scl.quit_application("calculator")
    time.sleep(1)
    closed = not scl._running_binaries().get("gnome-calculator")
    tools.undo_change("last")
    time.sleep(3)
    back = bool(scl._running_binaries().get("gnome-calculator"))
    if back:
        subprocess.run(["pkill", "-TERM", "-x", "gnome-calculator"])
    score("app: quit gently → undo opens it again", closed and back, msg)


def tabs():
    import requests
    try:
        requests.get("http://127.0.0.1:9222/json/version", timeout=1)
    except Exception:
        return score("tabs: Brave debugging port isn't up — skipped", True)
    from core.safety import records
    url = "https://example.org/?demascas-safety-test"
    t = requests.put(f"http://127.0.0.1:9222/json/new?{url}", timeout=5).json()
    time.sleep(1)
    records.tabs_closed([{"url": url, "title": "test"}])
    requests.get(f"http://127.0.0.1:9222/json/close/{t['id']}", timeout=5)
    time.sleep(1)
    tools.undo_change("last")
    time.sleep(2)
    reopened = [x for x in requests.get("http://127.0.0.1:9222/json/list", timeout=5).json() if x.get("url") == url]
    for x in reopened:
        requests.get(f"http://127.0.0.1:9222/json/close/{x['id']}", timeout=5)
    score("tabs: closed tab reopened by undo", bool(reopened))


def wifi():
    r = guard.apply("nmcli radio wifi off", why="Wi-Fi off (test)", settle=3, watch=0, background=False)
    time.sleep(2)
    score("wifi: losing the network is reverted at once", r["status"] == "reverted" and "enabled" in sh("nmcli radio wifi"),
          r["text"][:160])


for fn in (settings, files, deadman, app, tabs):
    fn()
if "--disruptive" in sys.argv:
    wifi()
print(f"\n{sum(ok for _, ok in results)}/{len(results)} passed")
