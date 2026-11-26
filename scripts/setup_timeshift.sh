#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
# One-time setup: Timeshift system snapshots for DEMASCAS (run with sudo)
#
#   sudo ./scripts/setup_timeshift.sh
#
# Before a big system change (package upgrades, kernels, drivers, boot files)
# DEMASCAS takes a snapshot, so "undo that" can put the whole system back.
#
#   - rsync mode on the disk that holds /  (your ext4 root)
#   - your home folders and the Ollama models (18 GB) are NOT included — a restore leaves them as they are
#   - no automatic schedules — only DEMASCAS's snapshots, the last 3 kept
#   - the first snapshot copies the system: ~20-40 GB, 5-15 minutes
# ═══════════════════════════════════════════════════════════════════
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "Run it with sudo:  sudo $0"
    exit 1
fi
command -v timeshift >/dev/null || { echo "Installing Timeshift…"; apt-get install -y timeshift; }

DEV=$(findmnt -no SOURCE /)
UUID=$(findmnt -no UUID /)
FREE_GB=$(( $(df --output=avail / | tail -1) / 1024 / 1024 ))
echo "Root filesystem: $DEV ($(findmnt -no FSTYPE /)), $FREE_GB GB free"
if [ "$FREE_GB" -lt 40 ]; then
    echo "[!] Less than 40 GB free — the first snapshot may not fit. Free some space first."
    exit 1
fi

mkdir -p /etc/timeshift
cat > /etc/timeshift/timeshift.json <<EOF
{
  "backup_device_uuid" : "$UUID",
  "parent_device_uuid" : "",
  "do_first_run" : "false",
  "btrfs_mode" : "false",
  "include_btrfs_home_for_backup" : "false",
  "include_btrfs_home_for_restore" : "false",
  "stop_cron_emails" : "true",
  "schedule_monthly" : "false",
  "schedule_weekly" : "false",
  "schedule_daily" : "false",
  "schedule_hourly" : "false",
  "schedule_boot" : "false",
  "count_monthly" : "2",
  "count_weekly" : "3",
  "count_daily" : "5",
  "count_hourly" : "6",
  "count_boot" : "5",
  "date_format" : "%Y-%m-%d %H:%M:%S",
  "exclude" : [
    "/home/***",
    "/root/***",
    "/var/lib/ollama/***",
    "/usr/share/ollama/.ollama/***",
    "/var/cache/apt/archives/***",
    "/var/lib/snapd/cache/***",
    "/swap.img"
  ],
  "exclude-apps" : []
}
EOF
chmod 644 /etc/timeshift/timeshift.json
echo "[✓] Timeshift configured (rsync, $DEV, home folders excluded, no schedules)."

echo "[*] Taking the first snapshot — this copies the system and takes a while…"
timeshift --create --scripted --tags O --comments "DEMASCAS: baseline"
echo "[✓] Done. DEMASCAS will snapshot before big system changes and keep the last 3."
