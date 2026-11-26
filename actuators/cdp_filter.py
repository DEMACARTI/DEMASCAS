"""
DEMASCAS — actuators/cdp_filter.py
A filtering relay between Playwright and the user's browser (CDP).

Playwright's connect_over_cdp waits until EVERY open tab and worker answers its
setup commands. One hung tab (a busy web app, a frozen background tab) makes
attaching to the user's Brave hang forever. This relay sits in between and
only lets Playwright see:
  • tabs that answered a quick probe when the relay started,
  • tabs created afterwards (the ones DEMASCAS opens),
  • frames inside those tabs.
Workers, service workers, extension pages and unresponsive tabs are released
(resumed if paused, then detached) without Playwright ever hearing about them.
"""

import asyncio
import concurrent.futures
import itertools
import json
import threading

import requests
import websocket                      # websocket-client: quick sync probes
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

_PROBE_TIMEOUT = 1.5
_KEEP_TYPES = ("page", "tab", "iframe", "browser")
_ids = itertools.count(2_000_000_000)   # our own command ids, far above Playwright's


def _responsive(ws_url: str) -> bool:
    try:
        ws = websocket.create_connection(ws_url, timeout=_PROBE_TIMEOUT, suppress_origin=True)
        try:
            ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {"expression": "1"}}))
            while True:
                if json.loads(ws.recv()).get("id") == 1:
                    return True
        finally:
            ws.close()
    except Exception:
        return False


class _Relay:
    def __init__(self, cdp_http: str):
        version = requests.get(f"{cdp_http}/json/version", timeout=2).json()
        self.upstream = version["webSocketDebuggerUrl"]
        pages = [t for t in requests.get(f"{cdp_http}/json/list", timeout=3).json() if t.get("type") == "page"]
        self.known = {t["id"] for t in pages}
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            ok = list(ex.map(lambda t: _responsive(t["webSocketDebuggerUrl"]), pages))
        self.allowed = {t["id"] for t, good in zip(pages, ok) if good}
        hung = [t["url"][:60] for t, good in zip(pages, ok) if not good]
        if hung:
            print(f"[BROWSER] Ignoring {len(hung)} unresponsive tab(s): {', '.join(hung)}")
        self.loop = asyncio.new_event_loop()
        self.port = None
        ready = threading.Event()
        threading.Thread(target=self._run, args=(ready,), name="cdp-relay", daemon=True).start()
        ready.wait(5)

    def _keep(self, info: dict) -> bool:
        kind, tid = info.get("type"), info.get("targetId")
        if kind not in _KEEP_TYPES:
            return False
        if kind in ("page", "tab"):
            return tid in self.allowed or tid not in self.known
        return True

    def _run(self, ready: threading.Event) -> None:
        asyncio.set_event_loop(self.loop)

        async def main():
            server = await serve(self._handle, "127.0.0.1", 0, max_size=None, ping_interval=None)
            self.port = server.sockets[0].getsockname()[1]
            ready.set()
            await server.serve_forever()

        self.loop.run_until_complete(main())

    async def _handle(self, client):
        dropped, ours = set(), set()
        async with connect(self.upstream, max_size=None, ping_interval=None) as up:

            async def release(params: dict, parent):
                sid = params["sessionId"]
                dropped.add(sid)
                cmds = []
                if params.get("waitingForDebugger"):
                    cmds.append({"method": "Runtime.runIfWaitingForDebugger", "sessionId": sid})
                detach = {"method": "Target.detachFromTarget", "params": {"sessionId": sid}}
                if parent:
                    detach["sessionId"] = parent
                cmds.append(detach)
                for c in cmds:
                    c["id"] = next(_ids)
                    ours.add(c["id"])
                    await up.send(json.dumps(c))

            async def down():
                async for raw in up:
                    msg = json.loads(raw)
                    if msg.get("id") in ours:
                        ours.discard(msg["id"])
                        continue
                    if msg.get("sessionId") in dropped:
                        continue
                    method = msg.get("method")
                    if method == "Target.attachedToTarget" and not self._keep(msg["params"]["targetInfo"]):
                        await release(msg["params"], msg.get("sessionId"))
                        continue
                    if method == "Target.detachedFromTarget" and msg["params"].get("sessionId") in dropped:
                        continue
                    await client.send(raw)

            async def up_pump():
                async for raw in client:
                    await up.send(raw)

            tasks = [asyncio.ensure_future(down()), asyncio.ensure_future(up_pump())]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in tasks:
                t.cancel()


def filtered_endpoint(cdp_http: str) -> str:
    """Start a relay to the browser at `cdp_http` (http://host:port); returns its ws:// URL."""
    relay = _Relay(cdp_http)
    if relay.port is None:
        raise RuntimeError("CDP relay failed to start")
    return f"ws://127.0.0.1:{relay.port}/devtools/browser"
