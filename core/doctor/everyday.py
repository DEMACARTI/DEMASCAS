"""
DEMASCAS — core/doctor/everyday.py
Everyday things with connected devices: import phone photos, scan a USB drive, find other computers
nearby, send a file to one. Copies only — nothing is ever deleted from a phone or a drive.
"""

from __future__ import annotations

import glob
import http.server
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse

from core.utils import system_env

PHOTO_EXT = re.compile(r"\.(jpe?g|png|heic|heif|dng|mp4|mov|webp|gif)$", re.I)


def _sh(argv, timeout=20):
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=system_env(),
                           stdin=subprocess.DEVNULL, errors="replace")
        return p.returncode, p.stdout + p.stderr
    except (OSError, subprocess.SubprocessError) as e:
        return 127, str(e)


def _gvfs_roots() -> list[str]:
    run = f"/run/user/{os.getuid()}/gvfs"
    return sorted(glob.glob(f"{run}/mtp:*") + glob.glob(f"{run}/gphoto2:*") + glob.glob(f"{run}/afc:*"))


def phone_folders(sh=_sh) -> list[str]:
    """Camera folders on a connected phone (Android MTP/PTP via gvfs; iPhone via gvfs afc or ifuse)."""
    roots = _gvfs_roots()
    if not roots:
        # ask gvfs to mount whatever phone is there (Android: needs 'File transfer' chosen on the phone)
        code, out = sh(["gio", "mount", "-li"])
        for m in re.finditer(r"activation_root=((?:mtp|gphoto2|afc)://\S+)", out):
            sh(["gio", "mount", m.group(1)], timeout=30)
        roots = _gvfs_roots()
    out = []
    for r in roots:
        out += glob.glob(f"{r}/*/DCIM") + glob.glob(f"{r}/DCIM")
    return out


def phone_import_photos(device: str = "", dest: str = "", sh=_sh, since_days: int = 0) -> str:
    """Copy new photos/videos from the phone into ~/Pictures/Phone/<date>/. Never deletes anything."""
    folders = phone_folders(sh)
    if not folders:
        return ("I can't see the phone's photos. On an Android phone, tap the USB notification and choose "
                "'File transfer'; on an iPhone, unlock it and tap 'Trust'. Then ask me again.")
    dest = dest or os.path.expanduser(f"~/Pictures/Phone/{time.strftime('%Y-%m-%d')}")
    os.makedirs(dest, exist_ok=True)
    known = {os.path.basename(p) for p in glob.glob(os.path.expanduser("~/Pictures/Phone/*/*"))}
    copied, skipped, size = 0, 0, 0
    cutoff = time.time() - since_days * 86400 if since_days else 0
    for f in folders:
        for root, _dirs, files in os.walk(f):
            for name in files:
                if not PHOTO_EXT.search(name):
                    continue
                if name in known:
                    skipped += 1
                    continue
                src = os.path.join(root, name)
                try:
                    if cutoff and os.path.getmtime(src) < cutoff:
                        continue
                    shutil.copy2(src, os.path.join(dest, name))
                    copied += 1
                    size += os.path.getsize(src)
                except OSError:
                    continue
    if not copied:
        return f"No new photos — the {skipped} on the phone are already copied."
    try:
        from core.safety import records
        records.file_created(dest, origin="devices")
    except Exception:
        pass
    return (f"Copied {copied} new photos and videos ({size / 1e9:.1f} GB) to {dest}. "
            f"Nothing was deleted from the phone.")


def scan_usb_drive(device: str = "", sh=_sh) -> str:
    """Virus-scan the newest mounted removable drive (ClamAV), read-only."""
    mounts = []
    code, out = sh(["lsblk", "-rno", "MOUNTPOINT,RM,TRAN"])
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].startswith("/") and (parts[1] == "1" or "usb" in line):
            mounts.append(parts[0].replace("\\x20", " "))
    if not mounts:
        return "Open the drive in Files first (so it's mounted), then I'll scan it."
    if not shutil.which("clamscan"):
        return "The virus scanner isn't installed yet: run sudo ./scripts/install_security_tools.sh once."
    code, out = sh(["clamscan", "-r", "-i", "--no-summary", mounts[-1]], timeout=1800)
    hits = [l for l in out.splitlines() if l.endswith("FOUND")]
    if hits:
        return f"Found {len(hits)} infected file(s) on the drive: {'; '.join(h[:80] for h in hits[:3])}. Don't open them."
    return f"Scanned {mounts[-1]}: nothing infected."


# ── other computers ─────────────────────────────────────────────────

def discover_peers(sh=_sh) -> list[dict]:
    """Computers nearby: mDNS (avahi) services, plus anything on a direct ethernet/USB/Thunderbolt link."""
    peers: dict[str, dict] = {}
    if shutil.which("avahi-browse"):
        code, out = sh(["avahi-browse", "-atrpk"], timeout=8)
        for line in out.splitlines():
            f = line.split(";")
            if len(f) >= 9 and f[0] == "=" and f[2] in ("IPv4",):
                p = peers.setdefault(f[6], {"name": f[3], "host": f[6], "address": f[7], "services": set()})
                p["services"].add(f[4])
    code, out = sh(["ip", "-4", "neigh", "show"])
    code2, links = sh(["ip", "-o", "link", "show"])
    direct = {m.group(1) for m in re.finditer(r"\d+: (en\w+|usb\d|thunderbolt\d|enx\w+)[@:]", links)}
    for m in re.finditer(r"([\d.]+) dev (\S+) lladdr \S+ (REACHABLE|STALE|DELAY)", out):
        if m.group(2) in direct:
            peers.setdefault(m.group(1), {"name": f"computer on {m.group(2)}", "host": m.group(1),
                                          "address": m.group(1), "services": set()})
    for p in peers.values():
        p["services"] = sorted(p["services"])
    return list(peers.values())


def nearby_computers(sh=_sh) -> str:
    peers = discover_peers(sh)
    if not peers:
        return ("I don't see any other computer nearby. Put both on the same Wi-Fi, or connect a cable — "
                "then ask again." + ("" if shutil.which("avahi-browse") else
                                     " (For better discovery: sudo apt install avahi-utils.)"))
    def kind(s):
        s = " ".join(s)
        return "file sharing" if "_smb" in s else "SSH" if "_ssh" in s else "remote desktop" if "_rdp" in s else ""
    return "Nearby: " + "; ".join(f"{p['name']} ({p['address']}{', ' + kind(p['services']) if kind(p['services']) else ''})"
                                  for p in peers[:6]) + "."


class _OneFile(http.server.BaseHTTPRequestHandler):
    path_token = ""
    file_path = ""
    served = 0

    def do_GET(self):
        if urllib.parse.urlparse(self.path).path != f"/{self.path_token}/{os.path.basename(self.file_path)}":
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(os.path.getsize(self.file_path)))
        self.send_header("Content-Disposition", f'attachment; filename="{os.path.basename(self.file_path)}"')
        self.end_headers()
        with open(self.file_path, "rb") as f:
            shutil.copyfileobj(f, self.wfile)
        type(self).served += 1

    def log_message(self, *a):
        pass


def _lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def send_to_device(path: str, minutes: int = 10) -> str:
    """Share one file to another computer or phone on the same network: a private link that works for
    `minutes`, then stops. Nothing else on this computer is reachable through it."""
    path = os.path.expanduser(path or "")
    if not os.path.isfile(path):
        return "Tell me which file to send (I can only share a single file this way)."
    token = secrets.token_urlsafe(12)
    handler = type("H", (_OneFile,), {"path_token": token, "file_path": path, "served": 0})
    srv = http.server.ThreadingHTTPServer(("0.0.0.0", 0), handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Timer(minutes * 60, srv.shutdown).start()
    url = f"http://{_lan_ip()}:{port}/{token}/{urllib.parse.quote(os.path.basename(path))}"
    fw = ""
    code, out = _sh(["ufw", "status"])
    if "Status: active" in out:
        fw = (f" Your firewall is on, so the other device may not reach it; if so, I can open port {port} "
              f"for {minutes} minutes.")
    return f"Open this on the other device within {minutes} minutes: {url}{fw}"
