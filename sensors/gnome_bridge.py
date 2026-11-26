#!/usr/bin/python3
"""
DEMASCAS — sensors/gnome_bridge.py
Desktop bridge for GNOME on Wayland: the Linux counterpart of macOS
System Events + screencapture.

Runs under the *system* python3 (it needs PyGObject + dbus-python, which
the venv does not have) as a long-lived child of the tool server, speaking
one JSON object per line on stdin/stdout:

    → {"id": 1, "cmd": "tree", "args": {"app": null}}
    ← {"id": 1, "ok": true, "result": ...}

Backends (all ship with GNOME, no root, no extra packages):
  input        org.gnome.Mutter.RemoteDesktop  (keyboard, pointer, scroll)
  screenshot   org.gnome.Mutter.ScreenCast + PipeWire (gst pipewiresrc)
  UI tree      AT-SPI2 (gi.repository.Atspi) — read, click, set text

Wayland never tells clients where their windows are, so AT-SPI screen
coordinates are always (0, 0).  Elements are therefore driven through
their AT-SPI actions / editable-text interfaces rather than by pointer
position, and the frontmost window is tracked from window:activate events.
"""

import json
import os
import subprocess
import sys
import tempfile
import time

import gi
gi.require_version("Atspi", "2.0")
from gi.repository import Atspi, GLib  # noqa: E402

import dbus  # noqa: E402
from dbus.mainloop.glib import DBusGMainLoop  # noqa: E402

DBusGMainLoop(set_as_default=True)

RD = "org.gnome.Mutter.RemoteDesktop"
SC = "org.gnome.Mutter.ScreenCast"
PROPS = "org.freedesktop.DBus.Properties"

# Input session is closed after this many idle seconds, so GNOME's
# screen-sharing indicator is only shown while DEMASCAS is acting.
_SESSION_IDLE_S = 8

# Linux evdev button codes
BTN = {"left": 0x110, "right": 0x111, "middle": 0x112}

# ── keysyms ────────────────────────────────────────────────────────────

_KEYSYMS = {
    "ctrl": 0xFFE3, "control": 0xFFE3, "shift": 0xFFE1, "alt": 0xFFE9,
    "super": 0xFFEB, "meta": 0xFFEB, "win": 0xFFEB,
    "return": 0xFF0D, "enter": 0xFF0D, "escape": 0xFF1B, "esc": 0xFF1B,
    "tab": 0xFF09, "backspace": 0xFF08, "delete": 0xFFFF, "del": 0xFFFF,
    "insert": 0xFF63, "space": 0x20,
    "up": 0xFF52, "down": 0xFF54, "left": 0xFF51, "right": 0xFF53,
    "home": 0xFF50, "end": 0xFF57, "pageup": 0xFF55, "page_up": 0xFF55,
    "pagedown": 0xFF56, "page_down": 0xFF56, "menu": 0xFF67,
    "print": 0xFF61, "capslock": 0xFFE5, "plus": 0x2B, "minus": 0x2D,
    "comma": 0x2C, "period": 0x2E, "slash": 0x2F, "backslash": 0x5C, "grave": 0x60,
    **{f"f{i}": 0xFFBE + i - 1 for i in range(1, 13)},
}


def keysym_for(name: str) -> int:
    """Keysym for a key name ('ctrl', 'F5', 'a', '/')."""
    low = name.strip().lower()
    if low in _KEYSYMS:
        return _KEYSYMS[low]
    if len(name) == 1:
        return char_keysym(name)
    raise ValueError(f"unknown key '{name}'")


def char_keysym(ch: str) -> int:
    cp = ord(ch)
    if ch == "\n":
        return 0xFF0D
    if ch == "\t":
        return 0xFF09
    if 0x20 <= cp <= 0x7E or 0xA0 <= cp <= 0xFF:
        return cp  # Latin-1 keysyms equal their code points
    return 0x01000000 | cp


# ── Mutter RemoteDesktop + ScreenCast ──────────────────────────────────

class Remote:
    """One RemoteDesktop session with a screencast of the primary monitor.

    The screencast stream is what makes absolute pointer motion possible,
    and it doubles as the screenshot source.
    """

    def __init__(self):
        self.bus = dbus.SessionBus()
        self.rd = None          # session interface
        self.stream_path = None
        self.node = None
        self.size = (0, 0)      # logical size of the primary monitor
        self.last_used = 0.0

    def ensure(self):
        self.last_used = time.time()
        if self.rd is not None:
            return
        bus = self.bus
        rd_path = dbus.Interface(bus.get_object(RD, "/org/gnome/Mutter/RemoteDesktop"), RD).CreateSession()
        rd_obj = bus.get_object(RD, rd_path)
        session_id = rd_obj.Get(RD + ".Session", "SessionId", dbus_interface=PROPS)
        sc_path = dbus.Interface(bus.get_object(SC, "/org/gnome/Mutter/ScreenCast"), SC).CreateSession(
            {"remote-desktop-session-id": session_id})
        sc = dbus.Interface(bus.get_object(SC, sc_path), SC + ".Session")
        stream_path = sc.RecordMonitor("", {"cursor-mode": dbus.UInt32(0)})
        stream = bus.get_object(SC, stream_path)

        got = {}
        loop = GLib.MainLoop()

        def added(node_id):
            got["node"] = int(node_id)
            loop.quit()

        match = stream.connect_to_signal("PipeWireStreamAdded", added, dbus_interface=SC + ".Stream")
        rd = dbus.Interface(rd_obj, RD + ".Session")
        rd.Start()
        GLib.timeout_add_seconds(5, loop.quit)
        loop.run()
        match.remove()
        if "node" not in got:
            rd.Stop()
            raise RuntimeError("screencast stream did not start")
        params = stream.Get(SC + ".Stream", "Parameters", dbus_interface=PROPS)
        w, h = params.get("size", (0, 0))
        self.rd, self.stream_path, self.node, self.size = rd, stream_path, got["node"], (int(w), int(h))

    def close(self):
        if self.rd is not None:
            try:
                self.rd.Stop()
            except Exception:
                pass
        self.rd = self.stream_path = self.node = None

    def close_if_idle(self):
        if self.rd is not None and time.time() - self.last_used > _SESSION_IDLE_S:
            self.close()
        return True  # keep the GLib timer

    # input
    def key(self, keysym: int, down: bool):
        self.ensure()
        self.rd.NotifyKeyboardKeysym(dbus.UInt32(keysym), down)

    def combo(self, names: list[str]):
        syms = [keysym_for(n) for n in names]
        for s in syms:
            self.key(s, True)
            time.sleep(0.01)
        for s in reversed(syms):
            self.key(s, False)
            time.sleep(0.01)

    def type(self, text: str, delay: float = 0.008):
        for ch in text:
            s = char_keysym(ch)
            self.key(s, True)
            self.key(s, False)
            time.sleep(delay)

    def move(self, x: float, y: float):
        self.ensure()
        x = max(0.0, min(float(x), self.size[0] - 1))
        y = max(0.0, min(float(y), self.size[1] - 1))
        self.rd.NotifyPointerMotionAbsolute(self.stream_path, dbus.Double(x), dbus.Double(y))

    def button(self, which: str, down: bool):
        self.ensure()
        self.rd.NotifyPointerButton(dbus.Int32(BTN[which]), down)

    def click(self, x, y, which="left", count=1):
        self.move(x, y)
        time.sleep(0.05)
        for _ in range(count):
            self.button(which, True)
            self.button(which, False)
            time.sleep(0.05)

    def drag(self, x1, y1, x2, y2):
        self.move(x1, y1)
        time.sleep(0.1)
        self.button("left", True)
        steps = 12
        for i in range(1, steps + 1):
            self.move(x1 + (x2 - x1) * i / steps, y1 + (y2 - y1) * i / steps)
            time.sleep(0.03)
        self.button("left", False)

    def scroll(self, direction: str, clicks: int):
        self.ensure()
        axis = 0 if direction in ("up", "down") else 1
        steps = clicks if direction in ("down", "right") else -clicks
        self.rd.NotifyPointerAxisDiscrete(dbus.UInt32(axis), dbus.Int32(steps))

    def screenshot(self, path: str, width: int | None = None):
        """One frame of the primary monitor as PNG, optionally scaled to *width*."""
        self.ensure()
        env = {"PATH": "/usr/bin:/bin", "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", "")}
        scale = []
        if width and self.size[0]:
            height = round(width * self.size[1] / self.size[0])
            scale = ["!", "videoscale", "!", f"video/x-raw,width={int(width)},height={height}"]
        r = subprocess.run(
            ["/usr/bin/gst-launch-1.0", "-q", "pipewiresrc", f"path={self.node}", "num-buffers=1",
             "!", "videoconvert", *scale, "!", "pngenc", "!", "filesink", f"location={path}"],
            capture_output=True, text=True, timeout=15, env=env)
        if r.returncode != 0 or not os.path.exists(path) or not os.path.getsize(path):
            raise RuntimeError(f"pipewire capture failed: {r.stderr.strip()[-200:]}")
        with open(path, "rb") as f:
            head = f.read(24)
        img_w, img_h = int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
        return {"path": path, "width": img_w, "height": img_h, "logical_size": list(self.size)}


# ── AT-SPI ─────────────────────────────────────────────────────────────

# AT-SPI role → the macOS-style element class used in the tree text, so
# sensors/vision.compress_tree and the prompts work unchanged.
ROLE_NAMES = {
    "push button": "button", "button": "button", "toggle button": "button",
    "entry": "text field", "text": "text field", "password text": "text field",
    "editbar": "text field", "spin button": "text field",
    "label": "static text", "static": "static text",
    "link": "link", "menu item": "menu item", "check menu item": "menu item",
    "radio menu item": "menu item", "menu": "menu button",
    "combo box": "combo box", "check box": "check box", "radio button": "radio button",
    "page tab": "tab", "page tab list": "tab group", "tool bar": "toolbar",
    "slider": "slider", "list item": "row", "table cell": "cell",
    "heading": "static text", "document web": "web area", "image": "image",
}

# Actions that mean "activate / click this", in preference order
CLICK_ACTIONS = ("click", "press", "activate", "default.activate", "dodefault", "jump",
                 "toggle", "open", "select", "expand or contract")
MENU_ACTIONS = ("showcontextmenu", "menu.popup", "showmenu", "popup")

_active = {"app": None, "frame": None}   # updated from window:activate events


def _on_window_event(event):
    try:
        if event.type.startswith("window:activate"):
            _active["frame"] = event.source
            _active["app"] = event.source.get_application()
        elif event.type.startswith("window:deactivate") and _active["frame"] == event.source:
            _active["frame"] = _active["app"] = None
    except Exception:
        pass


def _safe(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


def apps():
    d = Atspi.get_desktop(0)
    out = []
    for i in range(_safe(d.get_child_count, 0)):
        a = _safe(lambda: d.get_child_at_index(i))
        if a is not None and _safe(a.get_name):
            out.append(a)
    return out


def frames(app):
    out = []
    for i in range(_safe(app.get_child_count, 0)):
        f = _safe(lambda: app.get_child_at_index(i))
        if f is not None and _safe(f.get_role_name) in ("frame", "window", "dialog", "alert", "file chooser"):
            out.append(f)
    return out


def _app_matches(app, query: str) -> bool:
    q = query.lower().replace(" ", "")
    name = (_safe(app.get_name) or "").lower().replace(" ", "")
    if q in name or name in q and len(name) >= 4:
        return True
    return any(q in (_safe(f.get_name) or "").lower().replace(" ", "") for f in frames(app))


def _showing(node) -> bool:
    ss = _safe(node.get_state_set)
    return bool(ss and ss.contains(Atspi.StateType.SHOWING))


def front_frame():
    """(app, frame) of the window the user is working in."""
    f = _active["frame"]
    if f is not None and _safe(f.get_name) is not None and _showing(f):
        return _active["app"], f
    # No event seen yet: pick an ACTIVE frame, preferring non-Chromium
    # toolkits (Chromium leaves ACTIVE set on unfocused windows).
    best = None
    for a in apps():
        for fr in frames(a):
            ss = _safe(fr.get_state_set)
            if ss and ss.contains(Atspi.StateType.ACTIVE):
                if (_safe(a.get_toolkit_name) or "") != "Chromium":
                    return a, fr
                best = best or (a, fr)
    return best or (None, None)


def target_roots(app_query, pids=None):
    """Frames to search: the named app's windows, else the front window."""
    if app_query or pids:
        pids = set(pids or [])
        roots = [f for a in apps()
                 if (pids and _safe(a.get_process_id) in pids) or (app_query and _app_matches(a, app_query))
                 for f in frames(a)]
        return [r for r in roots if _showing(r)] or roots
    app, fr = front_frame()
    return [fr] if fr is not None else []


def walk(node, depth=0, max_depth=40, budget=None):
    """Depth-first over showing descendants (bounded)."""
    if budget is None:
        budget = [4000]
    if depth > max_depth or budget[0] <= 0:
        return
    budget[0] -= 1
    yield node, depth
    n = _safe(node.get_child_count, 0)
    for i in range(min(n, 400)):
        c = _safe(lambda: node.get_child_at_index(i))
        if c is None:
            continue
        if depth > 0 and not _showing(c):
            continue
        yield from walk(c, depth + 1, max_depth, budget)


def _actions(node):
    ac = _safe(node.get_action_iface)
    if not ac:
        return []
    return [(_safe(lambda: ac.get_action_name(i)) or "", i) for i in range(_safe(ac.get_n_actions, 0))]


def _label(node) -> str:
    name = (_safe(node.get_name) or "").strip()
    if name:
        return name
    desc = (_safe(node.get_description) or "").strip()
    if desc:
        return desc
    ti = _safe(node.get_text_iface)
    if ti:
        txt = _safe(lambda: Atspi.Text.get_text(ti, 0, min(Atspi.Text.get_character_count(ti), 80)), "")
        return (txt or "").strip()
    return ""


def tree_text(app_query=None, max_lines=250, pids=None) -> str:
    roots = target_roots(app_query, pids)
    if not roots:
        return (f"[-] Application '{app_query}' has no open windows" if app_query
                else "[-] No focused window found")
    app = _safe(roots[0].get_application)
    app_name = _safe(app.get_name) if app else "unknown"
    lines, seen = [], set()
    for root in roots:
        lines.append(f"WINDOW: {_safe(root.get_name) or '(untitled)'}")
        for node, depth in walk(root):
            if depth == 0:
                continue
            role = _safe(node.get_role_name) or "unknown"
            label = _label(node)
            if not label:
                continue
            if role == "label" and _label(_safe(node.get_parent) or node) == label and node.get_parent() is not None \
                    and _safe(node.get_parent().get_role_name) != "label":
                continue  # GTK repeats a button's label as a child label
            line = f"- [{ROLE_NAMES.get(role, role)}] : '{label[:80]}'"
            if line not in seen:
                seen.add(line)
                lines.append(line)
            if len(lines) >= max_lines:
                break
    if len(lines) <= len(roots):
        return f"ACTIVE APP: {app_name}\nSTATUS: Window found but no readable UI labels."
    return f"ACTIVE APP: {app_name}\nUI TREE MAP:\n" + "\n".join(lines)


def find(name: str, app_query=None, role_hint=None, pids=None):
    """Best element whose label matches *name* (exact > prefix > substring)."""
    want = name.strip().lower()
    best, best_score = None, 0
    for root in target_roots(app_query, pids):
        for node, depth in walk(root):
            if depth == 0:
                continue
            label = _label(node).lower()
            if not label:
                continue
            if label == want:
                score = 3
            elif label.startswith(want):
                score = 2
            elif want in label:
                score = 1
            else:
                continue
            if role_hint == "text" and _safe(node.get_editable_text_iface) is None:
                continue
            if _actions(node) or _safe(node.get_editable_text_iface) is not None:
                score += 0.5  # prefer things you can act on
            if score > best_score:
                best, best_score = node, score
                if score >= 3.5:
                    return best
    return best


def _do_action(node, names) -> str | None:
    acts = _actions(node)
    for want in names:
        for an, i in acts:
            if an.lower() == want:
                ac = node.get_action_iface()
                if ac.do_action(i):
                    return an
    return None


def click(name, app_query=None, pids=None):
    node = find(name, app_query, pids=pids)
    if node is None:
        return {"found": False}
    label = _label(node)
    done = _do_action(node, CLICK_ACTIONS)
    if done is None:
        # Walk up: the label is often a child of the clickable widget
        parent = _safe(node.get_parent)
        for _ in range(3):
            if parent is None:
                break
            done = _do_action(parent, CLICK_ACTIONS)
            if done:
                break
            parent = _safe(parent.get_parent)
    if done is None and _safe(lambda: node.grab_focus()):
        done = "focus"
    return {"found": True, "label": label, "action": done}


def context_menu(name, app_query=None, pids=None):
    node = find(name, app_query, pids=pids)
    if node is None:
        return {"found": False}
    done = _do_action(node, MENU_ACTIONS)
    if done is None and _safe(lambda: node.grab_focus()):
        done = "focus"  # caller then presses Shift+F10
    return {"found": True, "label": _label(node), "action": done}


def set_text(name, text, app_query=None, append=False, pids=None):
    node = find(name, app_query, role_hint="text", pids=pids) or find(name, app_query, pids=pids)
    if node is None:
        return {"found": False}
    et = _safe(node.get_editable_text_iface)
    focused = bool(_safe(lambda: node.grab_focus()))
    if et is not None:
        if append:
            ti = node.get_text_iface()
            pos = Atspi.Text.get_character_count(ti)
            ok = Atspi.EditableText.insert_text(et, pos, text, len(text.encode()))
        else:
            ok = Atspi.EditableText.set_text_contents(et, text)
        if ok:
            return {"found": True, "label": _label(node), "method": "editable_text"}
    return {"found": True, "label": _label(node), "method": "focus" if focused else None}


# ── reading a window's whole text, the caret, inserting at it (screen tasks) ──
# UI chrome whose text repeats on every window (buttons, menus, tabs) — kept only when it's long
_CHROME_ROLES = {"push button", "toggle button", "menu item", "menu", "menu bar", "label", "page tab", "icon",
                 "tool tip", "check box", "radio button", "list item", "table cell", "tool bar", "status bar",
                 "heading", "link", "combo box", "spin button", "slider", "notification"}


def _focused(node) -> bool:
    ss = _safe(node.get_state_set)
    return bool(ss and ss.contains(Atspi.StateType.FOCUSED))


def read_text(app_query=None, pids=None, max_chars=200000):
    """Every text the window holds — the WHOLE document of a text view / terminal / LibreOffice, not just what's
    scrolled into view (AT-SPI's Text interface has the full content)."""
    roots = target_roots(app_query, pids)
    if not roots:
        return {"found": False}
    app = _safe(roots[0].get_application)
    parts, total, seen = [], 0, set()
    for root in roots:
        for node, _ in walk(root, budget=[20000]):
            ti = _safe(node.get_text_iface)
            if ti is None:
                continue
            n = _safe(lambda: Atspi.Text.get_character_count(ti), 0) or 0
            role = _safe(node.get_role_name) or ""
            if n < 1 or (role in _CHROME_ROLES and n < 200):
                continue
            txt = _safe(lambda: Atspi.Text.get_text(ti, 0, min(n, max_chars - total)), "") or ""
            key = txt.strip()[:400]
            if not key or key in seen:
                continue
            seen.add(key)
            parts.append({"role": role, "name": _safe(node.get_name) or "", "chars": n, "text": txt,
                          "editable": _safe(node.get_editable_text_iface) is not None, "focused": _focused(node)})
            total += len(txt)
            if total >= max_chars:
                break
    return {"found": True, "app": _safe(app.get_name) if app else None, "window": _safe(roots[0].get_name),
            "parts": parts, "truncated": total >= max_chars}


def _focused_node(app_query=None, pids=None):
    for root in target_roots(app_query, pids):
        for node, _ in walk(root, budget=[20000]):
            if _focused(node):
                return root, node
    return None, None


def focus_info(app_query=None, pids=None):
    """The element that has the keyboard focus, and the text around its caret ("where my cursor is blinking")."""
    root, node = _focused_node(app_query, pids)
    if node is None:
        return {"found": False}
    ti = _safe(node.get_text_iface)
    out = {"found": True, "role": _safe(node.get_role_name) or "", "name": _safe(node.get_name) or "",
           "window": _safe(root.get_name) or "", "editable": _safe(node.get_editable_text_iface) is not None,
           "caret": -1, "chars": 0, "before": "", "after": ""}
    app = _safe(root.get_application)
    out["app"] = _safe(app.get_name) if app else None
    if ti is not None:
        n = _safe(lambda: Atspi.Text.get_character_count(ti), 0) or 0
        c = _safe(lambda: Atspi.Text.get_caret_offset(ti), -1)
        c = n if c is None or c < 0 else min(c, n)
        out.update(caret=c, chars=n, before=_safe(lambda: Atspi.Text.get_text(ti, max(0, c - 300), c), "") or "",
                   after=_safe(lambda: Atspi.Text.get_text(ti, c, min(n, c + 300)), "") or "")
    return out


def insert_at_caret(text, app_query=None, pids=None):
    """Insert text where the caret is in the focused editable element."""
    _, node = _focused_node(app_query, pids)
    if node is None:
        return {"ok": False, "why": "nothing has the keyboard focus"}
    et, ti = _safe(node.get_editable_text_iface), _safe(node.get_text_iface)
    if et is None or ti is None:
        return {"ok": False, "why": f"the focused {_safe(node.get_role_name) or 'element'} isn't editable text"}
    c = _safe(lambda: Atspi.Text.get_caret_offset(ti), -1)
    if c is None or c < 0:
        c = _safe(lambda: Atspi.Text.get_character_count(ti), 0) or 0
    ok = _safe(lambda: Atspi.EditableText.insert_text(et, c, text, len(text.encode())), False)
    return {"ok": bool(ok), "offset": c, "role": _safe(node.get_role_name) or "", "method": "editable_text"}


def window_offset(node):
    """Element centre in window coordinates + its frame's size."""
    e = node.get_extents(Atspi.CoordType.WINDOW)
    return {"x": e.x + e.width / 2, "y": e.y + e.height / 2, "w": e.width, "h": e.height}


def windows():
    out = []
    for a in apps():
        titles = [(_safe(f.get_name) or "(untitled window)") for f in frames(a) if _showing(f)]
        if titles:
            out.append({"app": _safe(a.get_name), "pid": _safe(a.get_process_id), "windows": titles})
    return out


def element_geometry(name, app_query=None, pids=None):
    node = find(name, app_query, pids=pids)
    if node is None:
        return {"found": False}
    fr = node
    while fr is not None and _safe(fr.get_role_name) not in ("frame", "window", "dialog"):
        fr = _safe(fr.get_parent)
    g = window_offset(node)
    fe = fr.get_extents(Atspi.CoordType.WINDOW) if fr is not None else None
    return {"found": True, "label": _label(node), **g,
            "frame_w": fe.width if fe else 0, "frame_h": fe.height if fe else 0}


# ── GNOME Shell overview (app activation) ──────────────────────────────

def _shell_props():
    shell = dbus.SessionBus().get_object("org.gnome.Shell", "/org/gnome/Shell")
    return dbus.Interface(shell, PROPS)


def overview_active() -> bool:
    return bool(_shell_props().Get("org.gnome.Shell", "OverviewActive"))


def set_overview(active: bool) -> None:
    _shell_props().Set("org.gnome.Shell", "OverviewActive", dbus.Boolean(active))


def activate_via_overview(name: str) -> dict:
    """Open the overview, search *name*, press Enter — exactly what a user
    does.  Raises the app's window if running, launches it otherwise, and
    (unlike gtk-launch) gets past Wayland's focus-stealing prevention.

    Text is only typed once the overview is confirmed open, so nothing can
    leak into the focused window.
    """
    set_overview(True)
    deadline = time.time() + 2.0
    while not overview_active():
        if time.time() > deadline:
            return {"ok": False, "reason": "overview did not open"}
        time.sleep(0.05)
    time.sleep(0.35)          # opening animation; search box takes keys after it
    REMOTE.type(name)
    time.sleep(0.9)           # search results
    if not overview_active():  # user closed it meanwhile — don't press Enter elsewhere
        return {"ok": False, "reason": "overview closed before Enter"}
    REMOTE.combo(["return"])
    time.sleep(0.6)
    if overview_active():
        set_overview(False)
        return {"ok": False, "reason": "no search result to open"}
    return {"ok": True}


# ── request loop ───────────────────────────────────────────────────────

REMOTE = Remote()


def handle(cmd, a):
    if cmd == "ping":
        return "pong"
    pids = a.get("pids")
    if cmd == "tree":
        return tree_text(a.get("app"), pids=pids)
    if cmd == "windows":
        return windows()
    if cmd == "front":
        app, fr = front_frame()
        return {"app": _safe(app.get_name) if app else None,
                "pid": _safe(app.get_process_id) if app else None,
                "window": _safe(fr.get_name) if fr else None}
    if cmd == "find":
        node = find(a["name"], a.get("app"), pids=pids)
        return {"found": node is not None, "label": _label(node) if node else None}
    if cmd == "click":
        return click(a["name"], a.get("app"), pids)
    if cmd == "context_menu":
        return context_menu(a["name"], a.get("app"), pids)
    if cmd == "set_text":
        return set_text(a["name"], a["text"], a.get("app"), a.get("append", False), pids)
    if cmd == "read_text":
        return read_text(a.get("app"), pids=pids, max_chars=int(a.get("max_chars", 200000)))
    if cmd == "focus":
        return focus_info(a.get("app"), pids=pids)
    if cmd == "insert_at_caret":
        return insert_at_caret(a["text"], a.get("app"), pids=pids)
    if cmd == "geometry":
        return element_geometry(a["name"], a.get("app"), pids)
    if cmd == "activate":
        return activate_via_overview(a["name"])
    if cmd == "overview":
        if "active" in a:
            set_overview(bool(a["active"]))
        return overview_active()
    if cmd == "key":
        REMOTE.combo(a["keys"])
        return True
    if cmd == "type":
        REMOTE.type(a["text"])
        return True
    if cmd == "pointer_click":
        REMOTE.click(a["x"], a["y"], a.get("button", "left"), a.get("count", 1))
        return True
    if cmd == "drag":
        REMOTE.drag(a["x1"], a["y1"], a["x2"], a["y2"])
        return True
    if cmd == "scroll":
        REMOTE.scroll(a["direction"], int(a.get("clicks", 5)))
        return True
    if cmd == "screenshot":
        path = a.get("path") or tempfile.mktemp(suffix=".png")
        return REMOTE.screenshot(path, a.get("width"))
    if cmd == "screen_size":
        REMOTE.ensure()
        return list(REMOTE.size)
    raise ValueError(f"unknown command '{cmd}'")


def _reply(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def _on_stdin(source, condition):
    line = sys.stdin.readline()
    if not line:
        REMOTE.close()
        loop.quit()
        return False
    try:
        req = json.loads(line)
    except ValueError:
        return True
    try:
        _reply({"id": req.get("id"), "ok": True, "result": handle(req.get("cmd"), req.get("args") or {})})
    except Exception as e:
        _reply({"id": req.get("id"), "ok": False, "error": f"{type(e).__name__}: {e}"})
    return True


if __name__ == "__main__":
    Atspi.init()
    listener = Atspi.EventListener.new(_on_window_event)
    listener.register("window:activate")
    listener.register("window:deactivate")
    loop = GLib.MainLoop()
    GLib.io_add_watch(GLib.IOChannel.unix_new(sys.stdin.fileno()), GLib.PRIORITY_DEFAULT,
                      GLib.IOCondition.IN | GLib.IOCondition.HUP, _on_stdin)
    GLib.timeout_add_seconds(2, REMOTE.close_if_idle)
    _reply({"id": None, "ok": True, "result": "ready"})
    loop.run()
