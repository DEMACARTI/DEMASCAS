#!/usr/bin/python3
"""Talk to demascas-rootd from a shell (undo scripts use it).  Standard library only.

    python3 rootd_cli.py ping | status | list | keep <id> | undo <id> | apply '<op json>'
"""
import json
import os
import socket
import sys

SOCK = os.environ.get("DEMASCAS_ROOTD_SOCKET", "/run/demascas-rootd.sock")


def call(req: dict, sock: str = SOCK, timeout: float = 120) -> dict:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(sock)
        s.sendall((json.dumps(req) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        return json.loads(buf.split(b"\n", 1)[0] or b"{}")
    finally:
        s.close()


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    cmd = argv[0]
    req = {"cmd": cmd}
    if cmd in ("keep", "undo"):
        req["id"] = argv[1]
    elif cmd == "apply":
        req["op"] = json.loads(argv[1])
    try:
        r = call(req)
    except OSError as e:
        print(f"rootd isn't reachable ({e})", file=sys.stderr)
        return 1
    print(json.dumps(r, indent=1))
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
