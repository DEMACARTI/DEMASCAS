#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
# DEMASCAS — Desktop launcher
#
# Entry point for the app-menu shortcut (see install_desktop_entry.sh).
# Runs scripts/run.sh inside a terminal window and keeps the window
# open afterwards so errors stay readable.
#
# Usage:
#   ./scripts/demascas_app.sh          # open in a new terminal window
#   ./scripts/demascas_app.sh --inner  # run in the current terminal
# ═══════════════════════════════════════════════════════════════════
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

if [ "${1:-}" = "--inner" ]; then
    if pgrep -x demascas_daemon > /dev/null; then
        echo "[!] DEMASCAS is already running (PID $(pgrep -x demascas_daemon | tr '\n' ' '))."
        echo "    Stop it first with:  pkill demascas_daemon"
    else
        "$SCRIPT_DIR/run.sh"
        echo ""
        echo "[*] DEMASCAS exited (code $?)."
    fi
    echo ""
    read -rp "Press Enter to close this window..." _
    exit 0
fi

SELF="$SCRIPT_DIR/demascas_app.sh"
for term in ptyxis gnome-terminal kgx konsole x-terminal-emulator xterm; do
    command -v "$term" > /dev/null || continue
    case "$term" in
        ptyxis)         exec ptyxis -d "$SCRIPT_DIR/.." -x "\"$SELF\" --inner" ;;
        gnome-terminal) exec gnome-terminal --title=DEMASCAS -- "$SELF" --inner ;;
        kgx)            exec kgx -- "$SELF" --inner ;;
        *)              exec "$term" -e "$SELF" --inner ;;
    esac
done

notify-send "DEMASCAS" "No terminal emulator found." 2>/dev/null || true
exit 1
