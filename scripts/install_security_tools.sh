#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
# DEMASCAS — install the scanners the deep system check uses (run with sudo)
#
#   sudo ./scripts/install_security_tools.sh
#
#   clamav        virus scanner (on demand only — the clamd daemon is NOT enabled)
#   rkhunter      rootkit checker
#   smartmontools disk health (SMART)
#   nvme-cli      NVMe drive health
# ═══════════════════════════════════════════════════════════════════
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "Run it with sudo:  sudo $0"
    exit 1
fi

apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y clamav rkhunter smartmontools nvme-cli

# On demand only: no always-running scanner eating RAM
systemctl disable --now clamav-daemon 2>/dev/null || true

echo "[*] Downloading virus signatures (~300 MB the first time)..."
systemctl stop clamav-freshclam 2>/dev/null || true
freshclam || echo "[!] Signature download failed — the deep scan will retry it."
systemctl start clamav-freshclam 2>/dev/null || true   # keeps signatures fresh, uses little RAM

echo "[*] Recording the current system files as rkhunter's baseline..."
rkhunter --propupd --nocolors >/dev/null 2>&1 || true

echo "[✓] Done. Say 'scan for viruses' to run a deep check."
