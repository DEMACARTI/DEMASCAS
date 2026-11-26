#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
# Undo what DEMASCAS changed — works even when DEMASCAS isn't running.
#
#   ./scripts/demascas_undo.sh list              what it changed (newest first)
#   ./scripts/demascas_undo.sh last              undo the newest change
#   ./scripts/demascas_undo.sh <id>              undo one change
#   ./scripts/demascas_undo.sh since 15:00       undo everything since a time (today)
#
# Each change folder (~/.demascas/changes/<id>/) has an undo.sh; root changes keep
# theirs in /var/lib/demascas/changes/<id>/ and are run with sudo.
# ═══════════════════════════════════════════════════════════════════
set -uo pipefail

BASE="${DEMASCAS_HOME:-$HOME/.demascas}/changes"
ROOT_BASE="${DEMASCAS_SAFETY_ROOT:-/var/lib/demascas/changes}"
[ -d "$BASE" ] || { echo "DEMASCAS hasn't changed anything yet."; exit 0; }

field() {  # field <change.json> <key>
    python3 -c 'import json,sys; v=json.load(open(sys.argv[1])).get(sys.argv[2], ""); print(v if not isinstance(v, bool) else str(v).lower())' "$1" "$2" 2>/dev/null
}

undo_one() {
    local id=$1 dir="$BASE/$1"
    [ -f "$dir/change.json" ] || { echo "No change $id."; return 1; }
    local title status root
    title=$(field "$dir/change.json" title); status=$(field "$dir/change.json" status); root=$(field "$dir/change.json" root)
    if [ -e "$dir/undone" ] || [ "$status" = undone ] || [ "$status" = reverted ]; then
        echo "Already undone: $title"; return 0
    fi
    echo "Undoing: $title  ($id)"
    rm -f "$dir/keep"
    if [ "$root" = true ]; then
        sudo bash "$ROOT_BASE/$id/undo.sh" manual
    else
        bash "$dir/undo.sh" manual
    fi
}

undoable() {  # ids, newest first, that can still be undone
    for d in $(ls -1r "$BASE"); do
        [ -f "$BASE/$d/change.json" ] || continue
        [ -e "$BASE/$d/undone" ] && continue
        case "$(field "$BASE/$d/change.json" status)" in kept|watching|applying) echo "$d";; esac
    done
}

case "${1:-list}" in
    list)
        for d in $(ls -1r "$BASE" | head -30); do
            [ -f "$BASE/$d/change.json" ] || continue
            st=$(field "$BASE/$d/change.json" status); [ -e "$BASE/$d/undone" ] && st="undone"
            printf '%s  %-9s %s\n' "$d" "$st" "$(field "$BASE/$d/change.json" title)"
        done ;;
    last)
        id=$(undoable | head -1)
        [ -n "$id" ] && undo_one "$id" || echo "Nothing left to undo." ;;
    since)
        when=${2:?usage: $0 since HH:MM}
        cutoff=$(date -d "today $when" +%Y%m%d-%H%M%S 2>/dev/null) || { echo "Can't read the time '$when'."; exit 1; }
        n=0
        for id in $(undoable); do
            [[ "${id:0:15}" < "$cutoff" ]] && continue
            undo_one "$id"; n=$((n + 1))
        done
        echo "Undid $n change(s) since $when." ;;
    *)
        undo_one "$1" ;;
esac
