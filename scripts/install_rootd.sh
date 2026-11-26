#!/bin/bash
# Install (or remove) demascas-rootd: lets DEMASCAS make a small, fixed set of root changes (a udev rule,
# a module option, a sysctl, restarting a service…) without a password prompt — each one validated,
# backed up, and undone automatically unless DEMASCAS confirms everything still works.
#
#   sudo ./scripts/install_rootd.sh            install / update (re-run after updating DEMASCAS)
#   sudo ./scripts/install_rootd.sh --remove   undo pending changes, stop and remove it
#
# The daemon runs from a root-owned COPY (/usr/local/lib/demascas/rootd.py), never from this folder,
# so nothing running as your user can change what runs as root.
set -euo pipefail

if [ "$(id -u)" != 0 ]; then
    echo "Run it with sudo: sudo $0 $*" >&2
    exit 1
fi
USER_ID="${SUDO_UID:-}"
if [ -z "$USER_ID" ] || [ "$USER_ID" = 0 ]; then
    echo "Run it with sudo from your own account (so I know which user may use it)." >&2
    exit 1
fi
HERE="$(cd "$(dirname "$0")" && pwd)"
LIB=/usr/local/lib/demascas
UNIT=/etc/systemd/system/demascas-rootd.service

if [ "${1:-}" = "--remove" ]; then
    if systemctl is-active --quiet demascas-rootd; then
        echo "[*] Undoing changes that were still being watched…"
        for f in /var/lib/demascas/rootd/*/change.json; do
            [ -e "$f" ] || continue
            if grep -q '"status": "watching"' "$f"; then
                id="$(basename "$(dirname "$f")")"
                /usr/bin/python3 "$LIB/rootd_cli.py" undo "$id" >/dev/null || true
            fi
        done
    fi
    systemctl disable --now demascas-rootd 2>/dev/null || true
    rm -f "$UNIT" /run/demascas-rootd.sock
    rm -rf "$LIB"
    systemctl daemon-reload
    echo "[✓] Removed. Kept changes stay in place; their records are in /var/lib/demascas/rootd/."
    exit 0
fi

install -d -m 0755 -o root -g root "$LIB"
install -m 0755 -o root -g root "$HERE/rootd/demascas_rootd.py" "$LIB/rootd.py"
install -m 0755 -o root -g root "$HERE/rootd/rootd_cli.py" "$LIB/rootd_cli.py"
install -d -m 0700 -o root -g root /var/lib/demascas/rootd

cat > "$UNIT" <<EOF
[Unit]
Description=DEMASCAS root helper (validated, undoable system changes)
After=local-fs.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 $LIB/rootd.py --uid $USER_ID
Restart=on-failure
RestartSec=3
ProtectHome=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable demascas-rootd >/dev/null
systemctl restart demascas-rootd
sleep 1
if /usr/bin/python3 "$LIB/rootd_cli.py" ping >/dev/null 2>&1 || sudo -u "#$USER_ID" /usr/bin/python3 "$LIB/rootd_cli.py" ping >/dev/null 2>&1; then
    echo "[✓] demascas-rootd is running (only uid $USER_ID may use it)."
else
    echo "[!] Installed, but it didn't answer yet — check: journalctl -u demascas-rootd" >&2
fi
