"""
Timeshift system snapshots before big root changes (upgrades, kernels, drivers, boot files).

Set up once with `sudo ./scripts/setup_timeshift.sh` (rsync mode, /home excluded, no schedules).
Only the last KEEP snapshots tagged "DEMASCAS:" are kept; the user's own are never touched.
"""

from __future__ import annotations

import json
import os
import shlex

KEEP = 3
MIN_FREE_GB = 30
CONFIG = "/etc/timeshift/timeshift.json"


def ready() -> tuple[bool, str]:
    """(can a snapshot be taken, why not)."""
    if not os.path.exists("/usr/bin/timeshift"):
        return False, "Timeshift isn't installed"
    try:
        with open(CONFIG) as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        return False, "Timeshift isn't set up yet — run scripts/setup_timeshift.sh once"
    if not cfg.get("backup_device_uuid"):
        return False, "Timeshift has no snapshot disk set — run scripts/setup_timeshift.sh once"
    st = os.statvfs("/")
    free = st.f_bavail * st.f_frsize / (1 << 30)
    if free < MIN_FREE_GB:
        return False, f"only {free:.0f} GB is free, and a snapshot needs about {MIN_FREE_GB}"
    return True, ""


def create_lines(title: str, required: bool = True) -> str:
    """Bash for the root wrapper: take a snapshot, remember its name, keep only the last KEEP."""
    comment = shlex.quote(f"DEMASCAS: before {title[:60]}")
    fail = ('echo "[!] The snapshot failed — not changing anything."; result 91; exit 91' if required
            else 'echo "[!] The snapshot failed — going ahead without one, as you said."')
    return "\n".join([
        'echo "Taking a system snapshot first…"',
        f'if timeshift --create --scripted --tags O --comments {comment} > "$RDIR/snapshot.log" 2>&1; then',
        '  name=$(grep -oE "[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2}" "$RDIR/snapshot.log" | tail -1)',
        '  echo "$name" > "$RDIR/snapshot"; echo "Snapshot $name taken."',
        # keep only the newest DEMASCAS snapshots
        f'  timeshift --list --scripted 2>/dev/null | grep "DEMASCAS:" | grep -oE "[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}_[0-9]{{2}}-[0-9]{{2}}-[0-9]{{2}}" '
        f'| sort | head -n -{KEEP} | while read -r old; do timeshift --delete --snapshot "$old" --scripted >/dev/null 2>&1; done',
        'else',
        f'  {fail}',
        'fi'])
