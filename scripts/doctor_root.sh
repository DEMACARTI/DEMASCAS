#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
# DEMASCAS deep system check — the part that needs administrator rights.
#
#   sudo ./scripts/doctor_root.sh <output dir>
#
# DEMASCAS opens a terminal with this command typed in; you press Enter and
# type your password. It only LOOKS — nothing on the system is changed
# (except updating the virus signatures) — and writes each check's output as
# a text file into <output dir> for DEMASCAS to read, then exits.
# ═══════════════════════════════════════════════════════════════════
set -uo pipefail

OUT=${1:?usage: sudo $0 <output dir>}
if [ "$(id -u)" -ne 0 ]; then
    echo "Run it with sudo:  sudo $0 $OUT"
    exit 1
fi
USER_NAME=${SUDO_USER:-root}
USER_HOME=$(getent passwd "$USER_NAME" | cut -d: -f6)
mkdir -p "$OUT"
touch "$OUT/started"
step() { echo; echo "[$(date +%H:%M:%S)] $*"; }

step "Disk health"
for disk in $(lsblk -dno NAME,TYPE | awk '$2 == "disk" {print $1}'); do
    {
        command -v smartctl >/dev/null && smartctl -H -A "/dev/$disk"
        [[ $disk == nvme* ]] && command -v nvme >/dev/null && nvme smart-log "/dev/$disk"
    } > "$OUT/smart_$disk.txt" 2>&1
done
command -v smartctl >/dev/null || echo "    (smartmontools isn't installed — skipped)"

step "Firewall"
command -v ufw >/dev/null && ufw status verbose > "$OUT/ufw.txt" 2>&1

step "Package files (1–2 minutes)"
nice -n 19 dpkg --verify > "$OUT/dpkg_verify.txt" 2>&1

if command -v rkhunter >/dev/null; then
    step "Rootkit check (a few minutes)"
    rkhunter --check --sk --rwo --nocolors > "$OUT/rkhunter.txt" 2>&1
else
    echo "    (rkhunter isn't installed — skipped)"
fi

if command -v clamscan >/dev/null; then
    step "Updating virus signatures"
    freshclam --quiet 2>/dev/null || echo "    (signature update skipped — the updater service may be running)"
    SCOPE=()
    for d in "$USER_HOME/Downloads" "$USER_HOME/Desktop" "$USER_HOME/Documents" /tmp; do
        [ -d "$d" ] && SCOPE+=("$d")
    done
    step "Virus scan of ${SCOPE[*]} (this is the slow part)"
    nice -n 19 ionice -c3 clamscan -r -i --no-summary \
        --max-filesize=200M --max-scansize=400M \
        --exclude-dir='/(venv|\.venv|node_modules|\.git|target|vendor|site-packages|models)$' \
        "${SCOPE[@]}" > "$OUT/clamscan.txt" 2>/dev/null
    printf '%s, ' "${SCOPE[@]}" | sed 's/, $//' > "$OUT/clamscan_scope.txt"
else
    echo "    (ClamAV isn't installed — skipped the virus scan)"
fi

chown -R "${SUDO_UID:-0}:${SUDO_GID:-0}" "$OUT"
touch "$OUT/done" && chown "${SUDO_UID:-0}:${SUDO_GID:-0}" "$OUT/done"
step "Done — DEMASCAS is reading the results. You can close this window."
