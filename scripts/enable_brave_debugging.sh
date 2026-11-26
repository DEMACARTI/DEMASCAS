#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
# DEMASCAS — let assignment mode see your Brave browser
#
# Installs a per-user copy of Brave's launcher that starts Brave with
# remote debugging on 127.0.0.1:9222, so DEMASCAS (Playwright over CDP)
# can read the tab you're on and type into it. The system launcher is
# left untouched; delete ~/.local/share/applications/brave-browser.desktop
# to undo.
#
# Note: while Brave runs this way, any program on this computer can
# control the browser through that port (it is not reachable from the
# network).
# ═══════════════════════════════════════════════════════════════════
set -euo pipefail

SRC=""
for f in /usr/share/applications/brave-browser.desktop \
         /var/lib/flatpak/exports/share/applications/com.brave.Browser.desktop; do
    [ -f "$f" ] && { SRC="$f"; break; }
done
if [ -z "$SRC" ]; then
    echo "❌  Brave's launcher (brave-browser.desktop) not found. Start Brave yourself with:"
    echo "    brave-browser --remote-debugging-port=9222 --remote-debugging-address=127.0.0.1"
    exit 1
fi

DEST_DIR="$HOME/.local/share/applications"
DEST="$DEST_DIR/$(basename "$SRC")"
FLAGS="--remote-debugging-port=9222 --remote-debugging-address=127.0.0.1"
mkdir -p "$DEST_DIR"

# Add the flags right after the executable on every Exec= line (idempotent)
sed -E "/remote-debugging-port/! s|^(Exec=[^ ]+)|\\1 $FLAGS|" "$SRC" > "$DEST"
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$DEST_DIR" || true

echo "✅  Installed $DEST"
grep '^Exec=' "$DEST" | sed 's/^/    /'
echo ""
echo "Now fully quit Brave (all windows) and open it again from your launcher."
echo "Check:  curl -s http://127.0.0.1:9222/json/version"
