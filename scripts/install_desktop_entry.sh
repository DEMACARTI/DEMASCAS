#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
# DEMASCAS — Install app-menu entry (Linux)
#
# Creates ~/.local/share/applications/demascas.desktop so DEMASCAS
# shows up in the application menu / launcher search.
#
# Usage:
#   ./scripts/install_desktop_entry.sh             # install
#   ./scripts/install_desktop_entry.sh --uninstall # remove
# ═══════════════════════════════════════════════════════════════════
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
APPS_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
ENTRY="$APPS_DIR/demascas.desktop"

if [ "${1:-}" = "--uninstall" ]; then
    rm -f "$ENTRY"
    update-desktop-database "$APPS_DIR" 2>/dev/null || true
    echo "[✓] Removed $ENTRY"
    exit 0
fi

chmod +x "$SCRIPT_DIR/demascas_app.sh" "$SCRIPT_DIR/run.sh"
mkdir -p "$APPS_DIR"

cat > "$ENTRY" <<EOF
[Desktop Entry]
Type=Application
Name=DEMASCAS
GenericName=Voice Assistant
Comment=Local voice-controlled agent for your computer
Exec="$SCRIPT_DIR/demascas_app.sh"
Path=$PROJECT_ROOT
Icon=$PROJECT_ROOT/assets/demascas.svg
Terminal=false
Categories=Utility;Accessibility;
Keywords=voice;assistant;jarvis;ai;agent;
StartupNotify=true
EOF

chmod +x "$ENTRY"
desktop-file-validate "$ENTRY" 2>/dev/null || true
update-desktop-database "$APPS_DIR" 2>/dev/null || true
echo "[✓] Installed $ENTRY"
echo "    Open the app menu and search for \"DEMASCAS\"."
