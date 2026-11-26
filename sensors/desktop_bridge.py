"""
DEMASCAS — sensors/desktop_bridge.py
Client for sensors/gnome_bridge.py (GNOME/Wayland input, screenshots and
AT-SPI).  The bridge runs under the system python3 because the venv has
no PyGObject; this module starts it on first use and restarts it if it dies.

    from sensors.desktop_bridge import bridge, BridgeError
    bridge("key", keys=["ctrl", "s"])
"""

from __future__ import annotations

import json
import os
import subprocess
import threading

_HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gnome_bridge.py")
_SYSTEM_PYTHON = os.environ.get("DEMASCAS_SYSTEM_PYTHON", "/usr/bin/python3")

_lock = threading.Lock()
_proc: subprocess.Popen | None = None
_next_id = 0


class BridgeError(RuntimeError):
    pass


def _clean_env() -> dict:
    """Environment without the venv/conda overrides (the bridge is system python)."""
    env = dict(os.environ)
    for k in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "LD_LIBRARY_PATH", "GI_TYPELIB_PATH"):
        env.pop(k, None)
    for k in [k for k in env if k.startswith("CONDA")]:
        env.pop(k)
    env["PATH"] = ":".join(p for p in env.get("PATH", "").split(":")
                           if p and "venv" not in p and "conda" not in p) or "/usr/bin:/bin"
    return env


def _start() -> subprocess.Popen:
    proc = subprocess.Popen(
        [_SYSTEM_PYTHON, _HELPER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, bufsize=1, env=_clean_env())
    first = proc.stdout.readline()
    if not first:
        proc.kill()
        raise BridgeError(
            f"desktop bridge failed to start ({_SYSTEM_PYTHON} needs python3-gi, "
            "gir1.2-atspi-2.0 and python3-dbus)")
    return proc


def available() -> bool:
    """True when the bridge can run (GNOME session with the system packages)."""
    try:
        return bridge("ping") == "pong"
    except BridgeError:
        return False


def bridge(cmd: str, timeout: float = 30.0, **args):
    """Run one bridge command and return its result (raises BridgeError)."""
    global _proc, _next_id
    with _lock:
        for attempt in (1, 2):
            if _proc is None or _proc.poll() is not None:
                _proc = _start()
            _next_id += 1
            req = {"id": _next_id, "cmd": cmd, "args": args}
            try:
                _proc.stdin.write(json.dumps(req) + "\n")
                _proc.stdin.flush()
                reply = _read_reply(_proc, _next_id, timeout)
            except (BrokenPipeError, OSError, BridgeError) as e:
                _proc.kill()
                _proc = None
                if attempt == 2:
                    raise BridgeError(str(e) or "desktop bridge died") from None
                continue
            if not reply.get("ok"):
                raise BridgeError(reply.get("error", "bridge error"))
            return reply.get("result")


def _read_reply(proc: subprocess.Popen, req_id: int, timeout: float) -> dict:
    box: dict = {}

    def _reader():
        while True:
            line = proc.stdout.readline()
            if not line:
                return
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == req_id:
                box["msg"] = msg
                return

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    t.join(timeout)
    if "msg" not in box:
        raise BridgeError(f"desktop bridge timed out after {timeout:.0f}s")
    return box["msg"]
