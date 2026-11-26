"""
DEMASCAS — core/specialists/sandbox.py
Run code a model wrote without letting it touch anything else.

bubblewrap (`bwrap`, unprivileged): the whole system read-only, an empty /home with only the job
folder (and Python's own install) mounted back, empty /tmp and /run (no X11, Wayland, D-Bus or
systemd sockets), no network, its own PID namespace, killed with its parent; plus the CPU and
memory rlimits from assignment mode. The job folder is the only place it can write.
"""

import os
import resource
import shutil
import subprocess
import sys


def available() -> bool:
    return bool(shutil.which("bwrap"))


def _limits(cpu: int, mem: int):
    def apply():
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
        resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
        resource.setrlimit(resource.RLIMIT_FSIZE, (512 << 20, 512 << 20))
    return apply


def wrap(argv: list, workdir: str, extra_ro: list | None = None) -> list:
    """The bwrap command line that runs `argv` inside `workdir`."""
    workdir = os.path.realpath(workdir)
    ro = [sys.prefix, sys.base_prefix] + list(extra_ro or [])
    cmd = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
           "--tmpfs", "/tmp", "--tmpfs", "/run", "--tmpfs", "/home", "--tmpfs", "/root",
           "--tmpfs", "/media", "--tmpfs", "/mnt"]
    for p in dict.fromkeys(os.path.realpath(p) for p in ro if p):
        if os.path.exists(p):
            cmd += ["--ro-bind", p, p]
    cmd += ["--bind", workdir, workdir, "--chdir", workdir,
            "--unshare-net", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
            "--die-with-parent", "--new-session",
            "--setenv", "HOME", os.path.join(workdir, ".home"),
            "--setenv", "TMPDIR", os.path.join(workdir, ".tmp"),
            "--setenv", "MPLBACKEND", "Agg", "--setenv", "PY", python_exe(), "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
            "--unsetenv", "DISPLAY", "--unsetenv", "WAYLAND_DISPLAY", "--unsetenv", "DBUS_SESSION_BUS_ADDRESS",
            "--"]
    return cmd + list(argv)


def run(argv: list, workdir: str, timeout: float = 60, cpu: int = 60, mem: int = 2 << 30,
        stdin: str | None = None, extra_ro: list | None = None) -> dict:
    """{ok, code, stdout, stderr, timeout} — never raises for the program's own failures."""
    if not available():
        return {"ok": False, "code": None, "stdout": "", "timeout": False,
                "stderr": "The sandbox (bubblewrap) isn't installed: sudo apt install bubblewrap"}
    for d in (".home", ".tmp"):
        os.makedirs(os.path.join(workdir, d), exist_ok=True)
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"}
    try:
        r = subprocess.run(wrap(argv, workdir, extra_ro), input=stdin, capture_output=True, text=True,
                           timeout=timeout, env=env, preexec_fn=_limits(cpu, mem))
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return {"ok": False, "code": None, "stdout": out[-4000:], "timeout": True,
                "stderr": f"Stopped after {timeout:.0f} s (too slow or an endless loop)."}
    killed = r.returncode in (-9, -24, 137, 152)
    err = r.stderr[-4000:]
    if killed:
        err += f"\n(killed: over {cpu} s of CPU or {mem >> 20} MB of memory)"
    return {"ok": r.returncode == 0, "code": r.returncode, "stdout": r.stdout[-8000:], "stderr": err,
            "timeout": False}


def python_exe() -> str:
    # normalised: sys.executable can be "…/DEMASCAS/../venv/bin/python", and DEMASCAS isn't mounted inside
    return os.path.normpath(os.path.abspath(sys.executable))


def python(script_path: str, workdir: str, timeout: float = 60, **kw) -> dict:
    return run([python_exe(), script_path], workdir, timeout=timeout, **kw)
