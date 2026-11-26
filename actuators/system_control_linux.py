"""
DEMASCAS — actuators/system_control_linux.py
The hands: keyboard, mouse, apps, windows and UI elements. Results are "Success: …" or "[-] …".

GNOME (Wayland or X11) goes through sensors/gnome_bridge.py:
  - keyboard / mouse      Mutter RemoteDesktop
  - UI tree / clicking    AT-SPI2 actions
  - app activation        GNOME Shell overview
Other X11 desktops fall back to xdotool + xclip/xsel.

Wayland does not reveal window positions, so UI elements are clicked
through their accessibility actions rather than at screen coordinates.
Shortcuts are written macOS-style everywhere (⌘W…) and translated here to GNOME keys (_MAC_TO_GNOME).
"""

import difflib
import glob
import os
import re
import shlex
import shutil
import subprocess
import time
from typing import Optional, List, Dict, Any

from sensors.desktop_bridge import bridge, BridgeError

# Timeout in seconds for command execution
_ACTION_TIMEOUT = 10

_IS_WAYLAND = os.environ.get("XDG_SESSION_TYPE") == "wayland" or bool(os.environ.get("WAYLAND_DISPLAY"))

# ── Element Name Aliases ──────────────────────────────────────────────
ELEMENT_NAME_ALIASES: dict[str, list[str]] = {
    # Gmail
    "compose_button": ["Compose", "Compose email", "New message"],
    "compose": ["Compose", "Compose email", "New message"],
    "send_button": ["Send"],
    "send": ["Send"],
    "to_field": ["To", "To recipients", "Recipients"],
    "subject_field": ["Subject", "Subject field"],
    "body_field": ["Message Body", "Message body", "Body"],
    # General UI
    "ok_button": ["OK", "Ok"],
    "cancel_button": ["Cancel"],
    "close_button": ["Close", "close"],
    "save_button": ["Save"],
    "submit_button": ["Submit", "Go", "Done"],
}


def normalize_element_name(name: str) -> list[str]:
    """Return ordered list of candidate names to try."""
    candidates = [name]
    key = name.strip().lower().replace(" ", "_").replace("-", "_")

    if key in ELEMENT_NAME_ALIASES:
        for alias in ELEMENT_NAME_ALIASES[key]:
            if alias not in candidates:
                candidates.append(alias)

    if "_" in name:
        words = name.split("_")
        title = " ".join(w.capitalize() for w in words)
        if title not in candidates:
            candidates.append(title)
        if words[0].capitalize() not in candidates:
            candidates.append(words[0].capitalize())

    return candidates


# ── Helpers ──────────────────────────────────────────────────────────

def _run_cmd(cmd: List[str], timeout: float = _ACTION_TIMEOUT, stdin: Optional[str] = None) -> tuple[int, str, str]:
    """Run a command and return (returncode, stdout, stderr)."""
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=stdin)
        return result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return -1, "", "Command timed out"
    except Exception as e:
        return -1, "", str(e)


_bridge_ok: Optional[bool] = None


def _has_bridge() -> bool:
    """True when the GNOME desktop bridge works (checked once)."""
    global _bridge_ok
    if _bridge_ok is None:
        try:
            _bridge_ok = bridge("ping", timeout=10) == "pong"
        except BridgeError as e:
            print(f"[!] Desktop bridge unavailable ({e}); using xdotool")
            _bridge_ok = False
    return _bridge_ok


def _xdotool() -> Optional[str]:
    return shutil.which("xdotool") if not _IS_WAYLAND else None


_NO_INPUT = ("[-] No input backend: needs GNOME (Mutter RemoteDesktop) or, on X11, "
             "xdotool (sudo apt install xdotool)")
_NO_A11Y = ("[-] Accessibility tree unavailable: needs the GNOME desktop bridge "
            "(python3-gi, gir1.2-atspi-2.0, python3-dbus)")

# macOS / spoken modifier names → key names understood by the bridge
_MODIFIERS = {
    "command": "ctrl", "cmd": "ctrl", "⌘": "ctrl", "control": "ctrl", "ctrl": "ctrl", "⌃": "ctrl",
    "option": "alt", "opt": "alt", "alt": "alt", "⌥": "alt", "shift": "shift", "⇧": "shift",
    "super": "super", "win": "super", "windows": "super", "meta": "super",
}

_XDOTOOL_KEYS = {
    "return": "Return", "enter": "Return", "escape": "Escape", "esc": "Escape",
    "tab": "Tab", "backspace": "BackSpace", "delete": "Delete", "space": "space",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "home": "Home", "end": "End", "pageup": "Page_Up", "pagedown": "Page_Down",
}


def _parse_keys(keys: str) -> List[str]:
    """'cmd+shift+T' / '⌘W' / 'ctrl s' → ['ctrl', 'shift', 't']."""
    text = keys.strip()
    for sym in ("⌘", "⌥", "⌃", "⇧"):
        text = text.replace(sym, sym + "+")
    parts = [p for p in re.split(r"\s*\+\s*|\s+", text) if p]
    out = []
    for p in parts:
        low = p.lower()
        if low in _MODIFIERS:
            out.append(_MODIFIERS[low])
        elif len(p) == 1:
            out.append(low if len(parts) > 1 else p)
        else:
            out.append(low)
    return out


# macOS system shortcuts whose GNOME equivalent is not simply ⌘→Ctrl
# (the daemon's shortcut map and the prompts speak macOS).  None = no
# GNOME equivalent.  Everything else maps cmd→ctrl, option→alt.
_MAC_TO_GNOME: Dict[tuple, Optional[List[str]]] = {
    ("ctrl", "tab"): ["alt", "tab"],                       # ⌘Tab app switcher
    ("ctrl", "`"): ["alt", "grave"],                       # ⌘` windows of this app
    ("ctrl", "space"): ["super"],                          # Spotlight → overview search
    ("ctrl", "m"): ["super", "h"],                         # minimize
    ("ctrl", "h"): ["super", "h"],                         # hide app
    ("ctrl", "alt", "m"): ["super", "d"],                  # minimize all
    ("ctrl", "f3"): ["super", "d"],                        # show desktop
    ("ctrl", "ctrl", "f"): ["f11"],                        # ⌘⌃F full screen
    ("ctrl", "ctrl", "q"): ["super", "l"],                 # ⌘⌃Q lock screen
    ("ctrl", "shift", "q"): ["ctrl", "alt", "delete"],     # log out dialog
    ("ctrl", "alt", "escape"): None,                       # force quit
    ("ctrl", "alt", "h"): None,                            # hide others
    ("ctrl", "shift", "3"): ["shift", "print"],            # full-screen screenshot
    ("ctrl", "shift", "4"): ["print"],                     # screenshot UI (region)
    ("ctrl", "shift", "4", "space"): ["alt", "print"],     # window screenshot
    ("ctrl", "shift", "5"): ["ctrl", "shift", "alt", "r"], # screen recording
    ("ctrl", "ctrl", "space"): ["ctrl", "period"],         # emoji picker
    ("ctrl", "["): ["alt", "left"],                        # back
    ("ctrl", "]"): ["alt", "right"],                       # forward
    ("ctrl", "alt", "l"): ["ctrl", "j"],                   # browser downloads
    ("ctrl", "alt", "f"): ["ctrl", "h"],                   # find & replace
    ("ctrl", "delete"): ["delete"],                        # move to Trash (Files)
    ("ctrl", "backspace"): ["delete"],
    ("ctrl", "shift", "delete"): None,                     # empty Trash
}


def _gnome_keys(keys: str) -> Optional[List[str]]:
    """Parse a (possibly macOS-style) combo into the GNOME keys to press."""
    raw = keys.strip().lower()
    # ⌘⌃ combos collapse to ctrl+ctrl after parsing; keep that signature for lookup
    parts = _parse_keys(keys)
    sig = tuple(parts)
    if sig in _MAC_TO_GNOME and re.search(r"cmd|command|⌘", raw):
        return _MAC_TO_GNOME[sig]
    out: List[str] = []
    for p in parts:
        if p not in out:
            out.append(p)
    return out


def _press(parts: List[str]) -> bool:
    if _has_bridge():
        bridge("key", keys=parts)
        return True
    xdo = _xdotool()
    if xdo:
        combo = "+".join(_XDOTOOL_KEYS.get(p, p) for p in parts)
        return _run_cmd([xdo, "key", "--clearmodifiers", combo])[0] == 0
    return False


def _type(text: str) -> bool:
    if _has_bridge():
        bridge("type", text=text, timeout=max(30, len(text) * 0.05))
        return True
    xdo = _xdotool()
    if xdo:
        return _run_cmd([xdo, "type", "--delay", "8", "--", text], timeout=max(10, len(text) * 0.05))[0] == 0
    return False


# ── Application Management ───────────────────────────────────────────

# Spoken generic names → freedesktop category of the app to open
_CATEGORY_ALIASES = {
    "terminal": "TerminalEmulator",
    "browser": "WebBrowser",
    "web browser": "WebBrowser",
    "files": "FileManager",
    "file manager": "FileManager",
    "finder": "FileManager",
    "text editor": "TextEditor",
    "textedit": "TextEditor",
    "calculator": "Calculator",
}

# Field codes (%U, %f, …) are stripped from Exec lines before use
_EXEC_FIELD_CODE = re.compile(r"%[a-zA-Z%]")


def _desktop_dirs() -> List[str]:
    data_home = os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share"))
    data_dirs = os.environ.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share").split(":")
    extra = ["/var/lib/flatpak/exports/share", os.path.expanduser("~/.local/share/flatpak/exports/share"),
             "/var/lib/snapd/desktop"]
    dirs = []
    for d in [data_home] + data_dirs + extra:
        path = os.path.join(d, "applications")
        if d and path not in dirs and os.path.isdir(path):
            dirs.append(path)
    return dirs


def _installed_apps() -> List[Dict[str, Any]]:
    """Parse visible .desktop entries (user entries shadow system ones)."""
    apps: Dict[str, Dict[str, Any]] = {}
    for d in _desktop_dirs():
        for path in glob.glob(os.path.join(d, "**", "*.desktop"), recursive=True):
            desktop_id = os.path.relpath(path, d).replace(os.sep, "-")
            if desktop_id in apps:
                continue
            entry: Dict[str, str] = {}
            in_main = False
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    for line in f:
                        line = line.strip()
                        if line.startswith("["):
                            in_main = line == "[Desktop Entry]"
                        elif in_main and "=" in line:
                            k, v = line.split("=", 1)
                            entry.setdefault(k.strip(), v.strip())
            except OSError:
                continue
            apps[desktop_id] = entry
            if (entry.get("Type") != "Application" or entry.get("NoDisplay") == "true"
                    or entry.get("Hidden") == "true" or not entry.get("Name")):
                apps[desktop_id] = {}  # keep the id so lower-priority dirs stay shadowed
                continue
            try:
                argv = shlex.split(_EXEC_FIELD_CODE.sub("", entry.get("Exec", "")))
            except ValueError:
                argv = []
            if argv and argv[0] == "env":  # Exec=env VAR=x prog …
                argv = [a for a in argv[1:] if "=" not in a] or argv
            entry["_id"] = desktop_id
            entry["_path"] = path
            entry["_bin"] = os.path.basename(argv[0]) if argv else ""
    return [e for e in apps.values() if e]


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _match_app(app_name: str, apps: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Best installed app for a spoken name, or None if nothing is close."""
    query = app_name.strip().lower()
    category = _CATEGORY_ALIASES.get(query)
    if category:
        for app in apps:
            if category in app.get("Categories", "").split(";"):
                return app

    q = _norm(query)
    if not q:
        return None
    best, best_score = None, 0.0
    for app in apps:
        keys = [app["Name"], app.get("GenericName", ""), app["_bin"], app["_id"][:-len(".desktop")]]
        for key in filter(None, map(_norm, keys)):
            if q == key:
                score = 1.0
            elif key.startswith(q) or q.startswith(key) and len(key) >= 4:
                score = 0.9
            elif len(q) >= 4 and q in key:
                score = 0.8
            else:
                score = difflib.SequenceMatcher(None, q, key).ratio()
            if score > best_score:
                best, best_score = app, score
    return best if best_score >= 0.75 else None


def _clean_env() -> Dict[str, str]:
    """Environment for launched apps, without DEMASCAS's venv/library overrides."""
    env = dict(os.environ)
    for k in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "ALSA_PLUGIN_DIR", "PYTHONPATH",
              "PYTHONHOME", "VIRTUAL_ENV"):
        env.pop(k, None)
    for k in [k for k in env if k.startswith("CONDA")]:
        env.pop(k)
    env["PATH"] = ":".join(p for p in env.get("PATH", "").split(":")
                           if p and "venv" not in p and "conda" not in p and "local_portaudio" not in p)
    return env


def _spawn(argv: List[str]) -> bool:
    """Start a GUI program detached from the tool server; True if it didn't fail at once."""
    try:
        proc = subprocess.Popen(argv, env=_clean_env(), stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
    except OSError:
        return False
    try:
        return proc.wait(timeout=1.5) == 0  # launcher exited cleanly
    except subprocess.TimeoutExpired:
        return True  # still running → the app itself is up


def _running_binaries() -> Dict[str, List[int]]:
    """Map executable basename → pids for the current user's processes."""
    uid = os.getuid()
    running: Dict[str, List[int]] = {}
    for proc_dir in glob.glob("/proc/[0-9]*"):
        try:
            if os.stat(proc_dir).st_uid != uid:
                continue
            with open(os.path.join(proc_dir, "cmdline"), "rb") as f:
                argv0 = f.read().split(b"\0", 1)[0].decode(errors="replace")
        except OSError:
            continue
        if argv0:
            running.setdefault(os.path.basename(argv0.split(" ")[0]), []).append(int(os.path.basename(proc_dir)))
    # Launchers are often wrapper scripts: Brave's desktop entry runs brave-browser-stable,
    # whose processes are called "brave". File those pids under the launcher name too,
    # so "is Brave running" doesn't say no and launch it again.
    for app in _installed_apps():
        launcher = app["_bin"]
        if launcher and launcher not in running:
            for name in _process_names(app):
                if name in running:
                    running[launcher] = running[name]
                    break
    return running


def _process_names(app: Dict[str, Any]) -> List[str]:
    """Names an app's processes may have when its launcher is a wrapper (most likely first)."""
    names, stem = [], app["_bin"]
    while True:  # brave-browser-stable → brave-browser → brave
        for suffix in ("-stable", "-beta", "-nightly", "-browser", "-bin", ".sh"):
            if stem.endswith(suffix) and len(stem) > len(suffix):
                stem = stem[: -len(suffix)]
                names.append(stem)
                break
        else:
            break
    wm_class = app.get("StartupWMClass", "").lower()
    desktop = app["_id"][: -len(".desktop")] if app["_id"].endswith(".desktop") else app["_id"]
    for name in (wm_class, desktop):
        if name and name not in names:
            names.append(name)
    return [n for n in names if n != app["_bin"]]


def _target(app_name: Optional[str]) -> Dict[str, Any]:
    """Bridge arguments selecting an app: its spoken name + pids of its binary."""
    if not app_name:
        return {}
    args: Dict[str, Any] = {"app": app_name}
    app = _match_app(app_name, _installed_apps())
    if app and app["_bin"]:
        pids = _running_binaries().get(app["_bin"], [])
        if pids:
            args["pids"] = pids
    return args


def _front() -> Dict[str, Any]:
    try:
        return bridge("front") or {}
    except BridgeError:
        return {}


def _is_front(app: Optional[Dict[str, Any]], app_name: str) -> bool:
    front = _front()
    if not front.get("app"):
        return False
    pids = set(_running_binaries().get(app["_bin"], [])) if app and app["_bin"] else set()
    if front.get("pid") in pids:
        return True
    q = _norm(app["Name"] if app else app_name)
    return bool(q) and (q in _norm(front.get("app") or "") or q in _norm(front.get("window") or ""))


def _wait_front(app, app_name: str, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _is_front(app, app_name):
            return True
        time.sleep(0.25)
    return False


def open_application(app_name: str) -> str:
    """Open an application, or bring it to the front if it is already running."""
    print(f"[*] DEMASCAS is opening '{app_name}'...")
    apps = _installed_apps()
    app = _match_app(app_name, apps)

    if _has_bridge() and app:
        running = bool(_running_binaries().get(app["_bin"]))
        if running and _is_front(app, app_name):
            return f"Success: '{app['Name']}' is already in front."
        if not running:
            # Launch through the desktop entry; the overview below then
            # focuses it (Wayland refuses focus to apps we start directly).
            if not (shutil.which("gtk-launch") and _spawn(["gtk-launch", app["_id"]])):
                _spawn(["gio", "launch", app["_path"]])
            if _wait_front(app, app_name, 4.0):
                return f"Success: Opened '{app['Name']}'."
        try:
            res = bridge("activate", name=app["Name"], timeout=15)
        except BridgeError as e:
            res = {"ok": False, "reason": str(e)}
        if _wait_front(app, app_name, 3.0):
            return f"Success: {'Activated' if running else 'Opened'} '{app['Name']}'."
        if bool(_running_binaries().get(app["_bin"])):
            return f"Success: Opened '{app['Name']}' (it may be behind other windows)."
        return f"[-] Could not open '{app['Name']}': {res.get('reason', 'unknown error')}"

    if app:
        xdo = _xdotool()
        if xdo and _running_binaries().get(app["_bin"]):
            ret, out, _ = _run_cmd([xdo, "search", "--onlyvisible", "--class", app["_bin"]])
            if ret == 0 and out.strip():
                _run_cmd([xdo, "windowactivate", out.split()[0]])
                return f"Success: Activated '{app['Name']}'."
        if shutil.which("gtk-launch") and _spawn(["gtk-launch", app["_id"]]):
            return f"Success: Opened '{app['Name']}'."
        if shutil.which("gio") and _spawn(["gio", "launch", app["_path"]]):
            return f"Success: Opened '{app['Name']}'."

    cmd = app_name.strip().lower().replace(" ", "-")
    if shutil.which(cmd, path=_clean_env()["PATH"]) and _spawn([cmd]):
        return f"Success: Launched '{app_name}'."

    names = [a["Name"] for a in apps]
    close = difflib.get_close_matches(app_name, names, n=3, cutoff=0.4)
    hint = f" Closest installed apps: {', '.join(close)}." if close else ""
    return f"[-] Could not find an installed app called '{app_name}'.{hint}"


def focus_default_app(path: str) -> Optional[str]:
    """After opening *path*, bring its default app to the front (Wayland won't).

    Returns the app's name, or None if it could not be determined/focused.
    """
    mime = _run_cmd(["xdg-mime", "query", "filetype", path])[1].strip()
    desktop_id = _run_cmd(["xdg-mime", "query", "default", mime])[1].strip() if mime else ""
    app = next((a for a in _installed_apps() if a["_id"] == desktop_id), None)
    if not app or not _has_bridge():
        return None
    deadline = time.time() + 6
    while not _running_binaries().get(app["_bin"]) and time.time() < deadline:
        time.sleep(0.25)
    if _wait_front(app, app["Name"], 1.5):
        return app["Name"]
    try:
        bridge("activate", name=app["Name"], timeout=15)
    except BridgeError:
        return None
    return app["Name"] if _wait_front(app, app["Name"], 3.0) else None


def activate_application(app_name: str) -> str:
    """Bring an application to the foreground (opens it if needed)."""
    return open_application(app_name)


def list_installed_applications() -> str:
    """List the applications shown in the app menu."""
    names = sorted({a["Name"] for a in _installed_apps()}, key=str.lower)
    if not names:
        return "[-] No installed applications found"
    return f"{len(names)} installed applications:\n" + ", ".join(names)


_NEVER_QUIT = {"gnome-shell", "Xwayland", "pipewire", "wireplumber", "dbus-daemon", "systemd", "gdm3",
               "NetworkManager", "ollama", "demascas_daemon", "gnome-session-binary"}


def _app_windows(app) -> int:
    try:
        return sum(len(w["windows"]) for w in bridge("windows") if _norm(w["app"]) in (_norm(app["Name"]), _norm(app["_bin"])))
    except BridgeError:
        return -1


def quit_application(app_name: str) -> str:
    """Quit an application gently: ask it to close (Ctrl+Q, so it can offer to save), and only
    if it ignores that, SIGTERM. Never SIGKILL. "Undo that" opens it again."""
    print(f"[*] DEMASCAS is quitting '{app_name}'...")
    app = _match_app(app_name, _installed_apps())
    binary = app["_bin"] if app else app_name.strip().lower()
    if binary in _NEVER_QUIT:
        return f"[-] I won't quit {binary}: your desktop (or I) need it."
    pids = _running_binaries().get(binary, []) if binary else []
    if not pids:
        return f"[-] Application '{app_name}' is not running"
    name = app["Name"] if app else app_name

    def gone(seconds):
        for _ in range(int(seconds * 10)):
            if not _running_binaries().get(binary):
                return True
            time.sleep(0.1)
        return False
    asked = False
    if app and _has_bridge():
        before = _app_windows(app)
        try:
            bridge("activate", name=app["Name"], timeout=10)
            time.sleep(0.4)
            bridge("key", keys=["ctrl", "q"])
            asked = True
        except BridgeError:
            pass
        if asked and not gone(5):
            after = _app_windows(app)
            if after > before or after == -1:
                return (f"{name} is still open — it's probably asking whether to save something. "
                        f"Answer it there; I didn't force it closed.")
    if not asked or _running_binaries().get(binary):
        _run_cmd(["pkill", "-TERM", "-u", str(os.getuid()), "-x", binary[:15]])
        gone(3)
    if _running_binaries().get(binary):
        return f"[-] {name} didn't close. I didn't force it, so nothing unsaved was lost."
    try:
        from core.safety import records
        records.app_quit(name, app.get("_id", "") if app else "")
    except Exception:
        pass
    return f"Success: Quit '{name}'. Say 'undo that' to open it again."


def _pretty_app_names() -> Dict[int, str]:
    """pid → app menu name for running GUI apps."""
    by_bin = {a["_bin"]: a["Name"] for a in _installed_apps() if a["_bin"]}
    out = {}
    for binary, pids in _running_binaries().items():
        if binary in by_bin:
            for pid in pids:
                out[pid] = by_bin[binary]
    return out


def list_running_applications() -> str:
    """List all running applications."""
    running = _running_binaries()
    apps = {a["Name"] for a in _installed_apps() if a["_bin"] and a["_bin"] in running}
    if _has_bridge():
        try:
            names = _pretty_app_names()
            for w in bridge("windows"):
                if w["app"] not in ("gnome-shell", "gjs"):
                    apps.add(names.get(w["pid"], w["app"]))
        except BridgeError:
            pass
    if not apps:
        return "[-] No applications found"
    return "Running applications:\n" + "\n".join(sorted(apps, key=str.lower))


def list_open_windows() -> str:
    """List visible windows grouped by app (same layout as macOS)."""
    if _has_bridge():
        try:
            names = _pretty_app_names()
            out = []
            for w in bridge("windows"):
                if w["app"] in ("gnome-shell", "gjs"):  # shell stage, desktop icons
                    continue
                out.append(f"{names.get(w['pid'], w['app'])}:")
                out += [f"  - {t.strip() or '(untitled window)'}" for t in w["windows"]]
            return "Open windows:\n" + "\n".join(out) if out else "No visible windows found."
        except BridgeError as e:
            return f"[-] Error listing windows: {e}"
    xdo = _xdotool()
    if not xdo:
        return _NO_A11Y
    ret, stdout, _ = _run_cmd([xdo, "search", "--onlyvisible", "--name", ""])
    names = [_run_cmd([xdo, "getwindowname", w])[1].strip() for w in stdout.split()] if ret == 0 else []
    return "Open windows:\n" + "\n".join(f"  - {n}" for n in names if n) if names else "No visible windows found."


# ── Accessibility tree ───────────────────────────────────────────────

def get_active_window_tree(app_name: Optional[str] = None) -> str:
    """
    Map of the front window's UI elements (or *app_name*'s windows), in the
    macOS format:  ACTIVE APP: … / UI TREE MAP: / - [button] : 'Save'
    """
    if not _has_bridge():
        return _NO_A11Y
    try:
        return bridge("tree", **_target(app_name))
    except BridgeError as e:
        return f"[-] Accessibility Error: {e}"


def get_active_window() -> Optional[Dict[str, Any]]:
    """Info about the focused window: {'app', 'pid', 'window'}."""
    front = _front()
    return front if front.get("app") else None


# ── UI Interaction ───────────────────────────────────────────────────

def _bridge_click(name: str, app_name: Optional[str] = None) -> Optional[str]:
    """Click via AT-SPI; returns a result string, or None if not found."""
    for candidate in normalize_element_name(name):
        res = bridge("click", name=candidate, **_target(app_name))
        if not res.get("found"):
            continue
        action = res.get("action")
        if action == "focus":
            _press(["return"])  # no click action exposed: activate the focused widget
            return f"Success: Clicked '{res['label']}' (focus + Enter)."
        if action:
            return f"Success: Clicked '{res['label']}'."
        return f"[-] Found '{res['label']}' but it cannot be clicked"
    return None


def click_ui_element(element_name: str) -> str:
    """Click a named UI element in the frontmost app."""
    print(f"[*] DEMASCAS is clicking: '{element_name}'...")
    if not _has_bridge():
        return _NO_A11Y
    try:
        result = _bridge_click(element_name)
    except BridgeError as e:
        return f"[-] Click failed: {e}"
    return result or f"[-] Element '{element_name}' not found in the front window"


def find_and_click(search_text: str) -> str:
    """Click the element whose label best matches *search_text* (partial match)."""
    return click_ui_element(search_text)


def right_click_element(element_name: str) -> str:
    """Open the context menu of a named UI element."""
    print(f"[*] DEMASCAS is right-clicking: '{element_name}'...")
    if not _has_bridge():
        return _NO_A11Y
    try:
        for candidate in normalize_element_name(element_name):
            res = bridge("context_menu", name=candidate)
            if not res.get("found"):
                continue
            if res.get("action") == "focus":
                _press(["shift", "f10"])  # context-menu key for the focused widget
            elif not res.get("action"):
                return f"[-] '{res['label']}' has no context menu"
            return f"Success: Right-clicked '{res['label']}'."
    except BridgeError as e:
        return f"[-] Right-click failed: {e}"
    return f"[-] Element '{element_name}' not found in the front window"


def type_text(text: str, app_name: str = "", press_enter: bool = False,
              focus_shortcut: Optional[str] = None) -> str:
    """
    Type text into the focused field (of *app_name*, brought to the front
    first if given). *focus_shortcut* (e.g. 'cmd+l') is pressed before typing.
    """
    if app_name:
        res = activate_application(app_name)
        if res.startswith("[-]"):
            return res
        # Never type into the wrong window: on Wayland an app can open
        # without getting focus.
        if _has_bridge() and not _wait_front(_match_app(app_name, _installed_apps()), app_name, 2.0):
            return f"[-] Could not bring '{app_name}' to the front, so nothing was typed."
        time.sleep(0.3)
    try:
        if focus_shortcut:
            if not _press(_gnome_keys(focus_shortcut) or []):
                return _NO_INPUT
            time.sleep(0.25)
        if not _type(text):
            return _NO_INPUT
        if press_enter:
            time.sleep(0.05)
            _press(["return"])
    except BridgeError as e:
        return f"[-] Typing failed: {e}"
    shown = f"{text[:50]}{'...' if len(text) > 50 else ''}"
    return f"Success: Typed '{shown}'{' and pressed Enter' if press_enter else ''}."


def type_text_into_element(element_name: str, text_input: str) -> str:
    """Put text into a named field (sets it directly when the field allows)."""
    print(f"[*] DEMASCAS is typing into: '{element_name}'...")
    if not _has_bridge():
        return _NO_A11Y
    try:
        for candidate in normalize_element_name(element_name):
            res = bridge("set_text", name=candidate, text=text_input)
            if not res.get("found"):
                continue
            if res.get("method") == "editable_text":
                return f"Success: Typed into '{res['label'] or candidate}'."
            if res.get("method") == "focus":
                _type(text_input)
                return f"Success: Typed into '{res['label'] or candidate}'."
            return f"[-] '{res['label'] or candidate}' is not a text field"
    except BridgeError as e:
        return f"[-] Typing failed: {e}"
    return f"[-] Element '{element_name}' not found in the front window"


def type_and_submit(text: str, app_name: str = "",
                    focus_shortcut: Optional[str] = None) -> str:
    """Type text and press Enter."""
    return type_text(text, app_name, press_enter=True, focus_shortcut=focus_shortcut)


# ── Keyboard Shortcuts ───────────────────────────────────────────────

def press_keyboard_shortcut(keys: str) -> str:
    """
    Press a keyboard shortcut. macOS names are translated:
    command/cmd/⌘ → Ctrl, option/⌥ → Alt.
    """
    parts = _gnome_keys(keys)
    if parts is None:
        return f"[-] {keys} has no GNOME equivalent"
    if not parts:
        return "[-] No keys given"
    closing_tab = [p.lower() for p in parts] in (["ctrl", "w"], ["ctrl", "f4"])
    tab = None
    if closing_tab:
        try:
            from core.safety import records
            if "brave" in str(_front().get("app", "")).lower():
                tab = records.active_tab()  # remember it: "undo that" reopens it
        except Exception:
            tab = None
    try:
        if not _press(parts):
            return _NO_INPUT
    except (BridgeError, ValueError) as e:
        return f"[-] Failed to press {keys}: {e}"
    if tab:
        records.tabs_closed([tab])
    return f"Success: Pressed {'+'.join(parts)}."


def switch_tab(direction: str = "next") -> str:
    """Next / previous tab (Ctrl+Tab / Ctrl+Shift+Tab)."""
    direction = (direction or "next").strip().lower()
    if direction in ("previous", "prev", "back", "left"):
        return press_keyboard_shortcut("ctrl+shift+tab")
    return press_keyboard_shortcut("ctrl+tab")


# ── URLs ─────────────────────────────────────────────────────────────

def open_url(url: str, browser: str = "") -> str:
    """Open a URL in the named browser, else the default browser."""
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", url.strip()):
        url = "https://" + url.strip()
    if browser:
        app = _match_app(browser, _installed_apps())
        if app and _spawn(["gtk-launch", app["_id"], url]):
            return f"Success: Opened {url} in {app['Name']}."
    if _spawn(["xdg-open", url]):
        return f"Success: Opened {url}."
    return f"[-] Could not open URL: {url}"


def open_url_and_wait(url: str, browser: str = "", wait_seconds: float = 3.0) -> str:
    """Open a URL and wait briefly for the page to load."""
    result = open_url(url, browser=browser)
    if result.startswith("[-]"):
        return result
    time.sleep(max(0.0, float(wait_seconds)))
    return f"{result[:-1]} (waited {float(wait_seconds):.1f}s)."


# ── Scrolling ────────────────────────────────────────────────────────

# ── Whole-window text, the caret, typing at it (screen tasks: actuators/screen_task.py) ──

def read_window_text(app_name: Optional[str] = None, max_chars: int = 200000) -> Dict[str, Any]:
    """All the text the front window (or *app_name*'s) holds — whole documents, not just the visible part:
    {found, app, window, parts: [{role, name, chars, text, editable, focused}], truncated}."""
    if not _has_bridge():
        return {"found": False, "why": "no accessibility bridge"}
    try:
        return bridge("read_text", max_chars=int(max_chars), **_target(app_name), timeout=20)
    except BridgeError as e:
        return {"found": False, "why": str(e)}


def focused_element() -> Dict[str, Any]:
    """The focused element and the text around its caret: {found, app, window, role, editable, caret, before, after}."""
    if not _has_bridge():
        return {"found": False, "why": "no accessibility bridge"}
    try:
        return bridge("focus", timeout=10)
    except BridgeError as e:
        return {"found": False, "why": str(e)}


def insert_at_caret(text: str) -> Dict[str, Any]:
    """Insert text at the caret of the focused editable element (AT-SPI): {ok, offset, role} or {ok: False, why}."""
    if not _has_bridge():
        return {"ok": False, "why": "no accessibility bridge"}
    try:
        return bridge("insert_at_caret", text=text, timeout=15)
    except BridgeError as e:
        return {"ok": False, "why": str(e)}


def scroll_direction(direction: str, clicks: int = 5) -> str:
    """Scroll (mouse wheel) where the pointer is, like macOS."""
    direction = direction.strip().lower()
    clicks = max(1, min(int(clicks), 20))
    if direction not in ("up", "down", "left", "right"):
        return f"[-] Invalid direction: '{direction}'. Use: up, down, left, right."
    try:
        if _has_bridge():
            bridge("scroll", direction=direction, clicks=clicks)
        elif _xdotool():
            button = {"up": "4", "down": "5", "left": "6", "right": "7"}[direction]
            _run_cmd([_xdotool(), "click", "--repeat", str(clicks), button])
        else:
            return _NO_INPUT
    except BridgeError as e:
        return f"[-] Scroll {direction} failed: {e}"
    return f"Success: Scrolled {direction} ({clicks} clicks)."


def scroll_to_element(element_name: str, max_scrolls: int = 10) -> str:
    """Scroll until a named element is on screen."""
    if not _has_bridge():
        return _NO_A11Y
    try:
        for i in range(max(1, int(max_scrolls)) + 1):
            res = bridge("find", name=element_name)
            if res.get("found"):
                return f"Success: '{res['label']}' is visible (after {i} scrolls)."
            if i < max_scrolls:
                bridge("scroll", direction="down", clicks=3)
                time.sleep(0.3)
    except BridgeError as e:
        return f"[-] Scroll to element failed: {e}"
    return f"[-] Element '{element_name}' not found after {max_scrolls} scrolls"


# ── Drag and Drop ────────────────────────────────────────────────────

def _screen_point(name: str) -> Optional[tuple]:
    """Screen position of a named element.

    Wayland hides window positions, so AT-SPI coordinates are window-relative;
    they are exact for maximized/fullscreen windows.  Otherwise the vision
    model locates the element on a screenshot.
    """
    geo = bridge("geometry", name=name)
    if geo.get("found"):
        sw, sh = bridge("screen_size")
        if geo["frame_w"] >= sw - 2:  # maximized/fullscreen: window spans the work area
            return geo["x"], geo["y"] + (sh - geo["frame_h"])
    from sensors.vision import locate_on_screen
    return locate_on_screen(f"the UI element labelled '{name}'")


def drag_element(from_element: str, to_element: str) -> str:
    """Drag one element onto another."""
    print(f"[*] DEMASCAS is dragging '{from_element}' → '{to_element}'...")
    if not _has_bridge():
        return _NO_A11Y
    try:
        src = _screen_point(from_element)
        if not src:
            return f"[-] Could not find '{from_element}' on screen"
        dst = _screen_point(to_element)
        if not dst:
            return f"[-] Could not find '{to_element}' on screen"
        bridge("drag", x1=src[0], y1=src[1], x2=dst[0], y2=dst[1])
    except BridgeError as e:
        return f"[-] Drag failed: {e}"
    return f"Success: Dragged '{from_element}' to '{to_element}'."


# ── Wait Helpers ─────────────────────────────────────────────────────

def wait_for_element(element_name: str, timeout: int = 10) -> str:
    """Wait until a named element appears in the front window."""
    if not _has_bridge():
        return _NO_A11Y
    deadline = time.time() + float(timeout)
    while True:
        try:
            res = bridge("find", name=element_name)
        except BridgeError as e:
            return f"[-] {e}"
        if res.get("found"):
            return f"Success: Found '{res['label']}'."
        if time.time() >= deadline:
            return f"[-] Element '{element_name}' not found within {timeout}s"
        time.sleep(0.4)


def wait_for_app_ready(app_name: str, timeout: int = 10) -> str:
    """Wait until an app is running and has a window."""
    app = _match_app(app_name, _installed_apps())
    deadline = time.time() + float(timeout)
    while True:
        pids = set(_running_binaries().get(app["_bin"], [])) if app else set()
        if _has_bridge():
            try:
                for w in bridge("windows"):
                    if w["pid"] in pids or _norm(app_name) in _norm(w["app"] or ""):
                        return f"Success: '{app['Name'] if app else app_name}' is ready."
            except BridgeError:
                pass
        elif pids:
            return f"Success: '{app['Name']}' is running."
        if time.time() >= deadline:
            return f"[-] Application '{app_name}' not ready within {timeout}s"
        time.sleep(0.4)


# ── Clipboard ────────────────────────────────────────────────────────

def _clipboard_tools() -> List[tuple]:
    """(read argv, write argv) pairs, best first."""
    tools = []
    if _IS_WAYLAND and shutil.which("wl-paste") and shutil.which("wl-copy"):
        tools.append((["wl-paste", "--no-newline"], ["wl-copy"]))
    if shutil.which("xclip"):
        tools.append((["xclip", "-selection", "clipboard", "-o"], ["xclip", "-selection", "clipboard"]))
    if shutil.which("xsel"):
        tools.append((["xsel", "--clipboard", "--output"], ["xsel", "--clipboard", "--input"]))
    return tools


def get_clipboard() -> str:
    """Get clipboard contents."""
    for read, _ in _clipboard_tools():
        ret, out, _ = _run_cmd(read, timeout=3)
        if ret == 0:
            return f"Clipboard contents: {out}" if out else "Clipboard is empty."
    return "[-] No clipboard tool (sudo apt install wl-clipboard)"


def set_clipboard(text: str) -> str:
    """Set clipboard contents."""
    for _, write in _clipboard_tools():
        try:
            # These tools fork a daemon that owns the selection, so don't wait on its pipes
            proc = subprocess.Popen(write, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, text=True, start_new_session=True)
            proc.communicate(text, timeout=3)
            if proc.returncode == 0:
                return f"Success: Copied {len(text)} characters to the clipboard."
        except (OSError, subprocess.TimeoutExpired):
            continue
    return "[-] No clipboard tool (sudo apt install wl-clipboard)"


# ── URL/App Detection Helpers (for run.sh integration) ───────────────


