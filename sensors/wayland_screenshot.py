#!/usr/bin/env python3
"""
DEMASCAS — Wayland screenshot helper

Captures the full screen through xdg-desktop-portal
(org.freedesktop.portal.Screenshot), which is the only supported
non-interactive capture path on GNOME Wayland.

Runs under the *system* python3 because it needs PyGObject (gi),
which the project venv does not ship.  Called by sensors/vision.py:

    /usr/bin/python3 sensors/wayland_screenshot.py /tmp/out.png

Exit code 0 and the PNG at the given path on success; non-zero with
an error message on stderr otherwise.  The first call may show a
one-time GNOME permission prompt.
"""

import shutil
import sys
from urllib.parse import unquote, urlparse

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

_TIMEOUT_S = 15


def capture(dest: str) -> int:
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    loop = GLib.MainLoop()
    result = {"code": 2, "uri": None}

    token = f"demascas{GLib.get_monotonic_time()}"
    sender = bus.get_unique_name()[1:].replace(".", "_")
    handle = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"

    def on_response(_conn, _sender, _path, _iface, _signal, params):
        code, results = params.unpack()
        result["code"] = code
        result["uri"] = results.get("uri")
        loop.quit()

    sub = bus.signal_subscribe(
        "org.freedesktop.portal.Desktop", "org.freedesktop.portal.Request",
        "Response", handle, None, Gio.DBusSignalFlags.NO_MATCH_RULE,
        on_response,
    )

    bus.call_sync(
        "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
        "org.freedesktop.portal.Screenshot", "Screenshot",
        GLib.Variant("(sa{sv})", ("", {
            "handle_token": GLib.Variant("s", token),
            "interactive": GLib.Variant("b", False),
        })),
        None, Gio.DBusCallFlags.NONE, -1, None,
    )

    GLib.timeout_add_seconds(_TIMEOUT_S, loop.quit)
    loop.run()
    bus.signal_unsubscribe(sub)

    if result["code"] != 0 or not result["uri"]:
        print(f"portal screenshot failed (response={result['code']})", file=sys.stderr)
        return 1

    src = unquote(urlparse(result["uri"]).path)
    shutil.move(src, dest)
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("usage: wayland_screenshot.py OUT.png", file=sys.stderr)
        sys.exit(2)
    sys.exit(capture(sys.argv[1]))
