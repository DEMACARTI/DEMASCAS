"""
DEMASCAS — core/utils.py
Shared utility functions used across actuators and server modules.
"""

import os
import pathlib
import re


def data_dir(*parts: str) -> str:
    """DEMASCAS's learned data: ~/.demascas, or $DEMASCAS_HOME when set
    (test servers point it at a scratch directory so they can't touch real memory)."""
    base = os.environ.get("DEMASCAS_HOME") or os.path.expanduser("~/.demascas")
    path = os.path.join(base, *parts)
    # the folders it points into always exist (a fresh ~/.demascas has no doctor/, specialists/, rescue/ …);
    # a last part with an extension ("events.db") is a file, so only its parent is created
    folder = os.path.dirname(path) if parts and os.path.splitext(parts[-1])[1] else path
    os.makedirs(folder, exist_ok=True)
    return path


_SYSTEM_PATH = ["/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin", "/snap/bin"]
_FOREIGN = re.compile(r"(anaconda|miniconda|mambaforge|miniforge|conda|/ros2?[_/-]|/opt/ros)", re.I)


def system_env(extra: dict | None = None) -> dict:
    """The environment for system commands DEMASCAS runs (gsettings, wpctl, systemctl, apt…).

    A conda or ROS setup in the terminal that started DEMASCAS puts its own `gsettings`
    (and GLib, and libraries) first: Anaconda's gsettings has no dconf backend and silently
    writes to ~/.config/glib-2.0/settings/keyfile, so desktop settings "change" but don't.
    System folders go first, conda/ROS library and schema overrides are dropped.
    """
    env = dict(os.environ)
    rest = [p for p in env.get("PATH", "").split(":") if p and p not in _SYSTEM_PATH and not _FOREIGN.search(p)]
    env["PATH"] = ":".join(_SYSTEM_PATH + rest)
    for key in ("LD_LIBRARY_PATH", "GSETTINGS_SCHEMA_DIR", "GIO_MODULE_DIR", "GIO_EXTRA_MODULES", "PYTHONHOME",
                "PYTHONPATH", "CONDA_PREFIX", "GI_TYPELIB_PATH"):
        env.pop(key, None)
    env.setdefault("HOME", os.path.expanduser("~"))
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{os.getuid()}/bus")
    env["LC_ALL"] = env.get("LC_ALL") or "C.UTF-8"
    if extra:
        env.update(extra)
    return env


def resolve_safe_path(path_str: str) -> pathlib.Path:
    """
    Safely resolves any path to an absolute path, replacing hallucinated usernames.

    Whisper often transcribes the user's name incorrectly, producing paths like
    /Users/Duk Shradh Hall/Downloads instead of the real home directory.
    This function replaces the entire /Users/<anything>/ prefix with the actual
    home directory, making file paths immune to username hallucination.

    Transformations:
        /Users/<anything>/X  → home/X
        ~/X                  → home/X
        relative path        → returned as-is (pathlib.Path)

    Always returns a real pathlib.Path using the actual current user's home directory.
    """
    if not path_str or not isinstance(path_str, str):
        return pathlib.Path.home()

    path_str = path_str.strip()

    home = pathlib.Path.home()

    # Handle tilde
    if path_str.startswith("~"):
        return pathlib.Path(path_str.replace("~", str(home), 1))

    # Handle /Users/<anything>/... — replace hallucinated username with real home
    if path_str.startswith("/Users/"):
        parts = pathlib.Path(path_str).parts  # ('/', 'Users', '<name>', 'Downloads', ...)
        if len(parts) >= 4:
            # Skip '/', 'Users', '<hallucinated_name>' and rejoin the rest
            return home / pathlib.Path(*parts[3:])
        elif len(parts) == 3:
            # /Users/<name> with nothing after → just return home
            return home

    # Linux equivalent: /home/<wrong name>/... → real home (only when that
    # user's home doesn't exist, so other real users' paths are untouched)
    if path_str.startswith("/home/"):
        parts = pathlib.Path(path_str).parts  # ('/', 'home', '<name>', ...)
        if len(parts) >= 3 and parts[2] != home.name \
                and not pathlib.Path("/home", parts[2]).is_dir():
            return home.joinpath(*parts[3:])

    return pathlib.Path(path_str)
