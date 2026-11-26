"""
DEMASCAS failsafes: every change it makes is recorded with its undo, guarded by
vital checks and a revert timer outside DEMASCAS, and can be undone later
("undo that", or scripts/demascas_undo.sh when DEMASCAS is down).

  journal.py    the change records (~/.demascas/changes/<id>/)
  recipes.py    how to undo a command, worked out before running it
  vitals.py     network, sound, display, session, … before and after
  guard.py      assess → back up → arm timer → run → check → keep or revert; undo; aftercare
  rootwrap.py   root changes through one observable, undoable sudo script
  snapshots.py  Timeshift snapshots before big root changes
  tools.py      the voice tools (undo_change, list_changes, undo_since, undo_plan, keep_change)
"""
