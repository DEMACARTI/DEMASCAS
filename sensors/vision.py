"""
DEMASCAS — sensors/vision.py
The Eyes: screenshots, the vision model (describe / locate / act on what's on screen), and the accessibility
tree from AT-SPI (get_active_window_tree / list_open_windows come from actuators/system_control_linux.py).
"""

import re
import subprocess
import time
import os

def compress_tree(tree_text: str) -> str:
    """
    Compress the raw accessibility tree output to reduce token usage.
    Keeps only actionable elements (buttons, text fields, links, menus)
    and removes pure containers (groups, scroll areas, etc.).

    Args:
        tree_text: Raw output from get_active_window_tree()

    Returns:
        Compressed tree text with only actionable elements.
    """
    if not tree_text or tree_text.startswith("[-]"):
        return tree_text

    # Actionable element types to keep
    KEEP_TYPES = {
        'button', 'text field', 'static text', 'link',
        'menu item', 'menu button', 'pop up button',
        'check box', 'radio button', 'combo box',
        'tab', 'tab group', 'toolbar',
        'search field', 'text area', 'slider',
    }

    lines = tree_text.split('\n')
    result = []

    for line in lines:
        # Keep header lines (ACTIVE APP, UI TREE MAP, STATUS)
        if not line.startswith("- ["):
            result.append(line)
            continue

        # Extract element type: "- [button] : 'Submit'"
        bracket_start = line.find('[')
        bracket_end = line.find(']')
        if bracket_start < 0 or bracket_end < 0:
            continue

        elem_type = line[bracket_start + 1:bracket_end].lower().strip()

        if elem_type in KEEP_TYPES:
            result.append(line)

    return '\n'.join(result)


# ---------------------------------------------------------------------------
# Screenshot capture — base64 encoded for VLM input
# ---------------------------------------------------------------------------

# Linux screenshots are downscaled to this width before going to the VLM.
_LINUX_MAX_WIDTH = 1280


def _get_screen_size() -> tuple[int, int]:
    """Main display size in logical points (width, height)."""
    try:
        from sensors.desktop_bridge import bridge
        w, h = bridge("screen_size")
        return int(w), int(h)
    except Exception:
        return 1920, 1080


# Size of the last screenshot sent to the VLM, and the logical screen it
# shows — used to map VLM pixel coordinates back to pointer coordinates.
_last_shot = {"width": 0, "height": 0, "logical": (0, 0)}


def _linux_screenshot(path: str) -> None:
    """
    Capture the screen to *path* on Linux, downscaled for the VLM.

    GNOME: Mutter ScreenCast via sensors/gnome_bridge.py (no prompt, works
    on Wayland where GNOME blocks ordinary screenshot tools).
    Fallbacks: xdg-desktop-portal (sensors/wayland_screenshot.py), then mss on X11.
    """
    try:
        from sensors.desktop_bridge import bridge
        shot = bridge("screenshot", path=path, width=_LINUX_MAX_WIDTH)
        _last_shot.update(width=shot["width"], height=shot["height"],
                          logical=tuple(shot["logical_size"]))
        return
    except Exception as e:
        print(f"[VISION] Bridge screenshot failed ({e}); trying fallbacks")

    if os.environ.get("XDG_SESSION_TYPE") == "wayland" or os.environ.get("WAYLAND_DISPLAY"):
        helper = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wayland_screenshot.py")
        r = subprocess.run(['/usr/bin/python3', helper, path],
                           capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            raise RuntimeError(
                (r.stderr.strip() or "portal error")
                + " — GNOME is blocking screenshots for non-sandboxed apps")
    else:
        import mss
        import mss.tools
        with mss.mss() as sct:
            shot = sct.grab(sct.monitors[0])
            mss.tools.to_png(shot.rgb, shot.size, output=path)

    try:
        from PIL import Image
        with Image.open(path) as img:
            if img.width > _LINUX_MAX_WIDTH:
                h = round(img.height * _LINUX_MAX_WIDTH / img.width)
                img.resize((_LINUX_MAX_WIDTH, h)).save(path)
    except ImportError:
        pass
    with open(path, "rb") as f:
        head = f.read(24)
    w, h = int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
    _last_shot.update(width=w, height=h, logical=_get_screen_size())


def take_screenshot_base64() -> str:
    """
    Capture the entire screen and return as base64-encoded PNG string.
    See _linux_screenshot() (Mutter ScreenCast, no prompt).

    Downscaled to _LINUX_MAX_WIDTH to keep VLM payloads small.

    Returns:
        Base64-encoded PNG string, or error message.
    """
    import tempfile
    import base64
    import os

    with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as f:
        tmp_path = f.name

    try:
        _linux_screenshot(tmp_path)
        with open(tmp_path, 'rb') as f:
            return base64.b64encode(f.read()).decode('utf-8')
    except Exception as e:
        return f"[-] Screenshot failed: {e}"
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


# ---------------------------------------------------------------------------
# Vision-language model query (Ollama)
# ---------------------------------------------------------------------------

_VLM_BASE = os.environ.get("DEMASCAS_VLM_ENDPOINT", "http://127.0.0.1:11434")   # Ollama
_VLM_MODEL = os.environ.get("DEMASCAS_VLM_MODEL", "qwen3.5:9b")


def vision_query(prompt: str, screenshot_b64: str | None = None, max_tokens: int = 200) -> str:
    """Ask the vision model (Ollama's native API) about a screenshot; one is captured when none is given.
    Same context size and keep-alive as every other call, so asking about the screen doesn't reload the model."""
    import requests
    from core import llm
    if screenshot_b64 is None:
        screenshot_b64 = take_screenshot_base64()
        if screenshot_b64.startswith("[-]"):
            return screenshot_b64
    try:
        resp = requests.post(
            f"{_VLM_BASE.rstrip('/')}/api/chat",
            json={"model": _VLM_MODEL, "stream": False, "keep_alive": llm.KEEP_ALIVE, "think": False,
                  "messages": [{"role": "user", "content": prompt, "images": [screenshot_b64]}],
                  "options": llm.ollama_options(max_tokens, 0.1)},
            timeout=90,  # first call loads the model into memory
        )
        resp.raise_for_status()
        return resp.json()["message"]["content"]
    except requests.exceptions.ConnectionError:
        return f"[-] Ollama isn't running at {_VLM_BASE}. Start it with: ollama serve"
    except Exception as e:
        return f"[-] VLM query failed: {e}"


def describe_screen(question: str = "") -> str:
    """Describe what is currently on screen, optionally answering a question about it."""
    prompt = question.strip() or "Describe what is on this screen: the open apps, windows and main content."
    desktop = "a Linux (GNOME) desktop"
    prompt += f" This screenshot is of {desktop}. Answer in 2-3 short spoken sentences."
    return vision_query(prompt)


def vision_execute(action: str) -> str:
    """
    High-level vision tool: takes a screenshot, sends to VLM with the
    requested action, and executes the VLM's response (click, type, scroll).

    The VLM is asked to return structured JSON with pixel coordinates.

    Args:
        action: Natural language description of what to do.
                e.g. "Click the search bar" or "Find the submit button"

    Returns:
        Result of the executed action, or error message.
    """

    # Capture screenshot
    screenshot_b64 = take_screenshot_base64()
    if screenshot_b64.startswith("[-]"):
        return screenshot_b64

    return _linux_vision_execute(action, screenshot_b64)


# How the VLM reports positions.  Qwen2-VL grounds on a 0-1000 grid
# ("(x1,y1),(x2,y2)"); Qwen2.5-VL and most others use image pixels.
_VLM_COORDS = os.environ.get(
    "DEMASCAS_VLM_COORDS",
    "norm1000" if re.search(r"qwen2-vl", _VLM_MODEL, re.I) else "pixels")

_BOX_RE = re.compile(r"\(\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*\)\s*,?\s*"
                     r"\(\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*\)")
_PAIR_RE = re.compile(r"\(\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*\)")
_LIST_RE = re.compile(r"\[\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*,\s*"
                      r"(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*\]")


def _ground(target: str, screenshot_b64: str) -> tuple[int, int] | None:
    """Screen point (logical) of *target*, using the VLM's native grounding."""
    resp = vision_query(f"Locate {target}. Output its bounding box.", screenshot_b64)
    if resp.startswith("[-]"):
        return None
    m = _BOX_RE.search(resp) or _LIST_RE.search(resp)
    pairs = _PAIR_RE.findall(resp)
    if m:
        x1, y1, x2, y2 = (float(v) for v in m.groups())
    elif len(pairs) >= 2:      # "Top-left: (x, y) … Bottom-right: (x, y)"
        (x1, y1), (x2, y2) = [(float(a), float(b)) for a, b in pairs[:2]]
    elif len(pairs) == 1:      # a single point
        x1, y1 = x2, y2 = (float(v) for v in pairs[0])
    else:
        print(f"[VISION] No bounding box in VLM reply: {resp[:120]!r}")
        return None
    cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
    if _VLM_COORDS == "norm1000":
        cx, cy = cx / 1000 * _last_shot["width"], cy / 1000 * _last_shot["height"]
    return _shot_to_screen(cx, cy)


def _shot_to_screen(px: float, py: float) -> tuple[int, int]:
    """Pixel in the last screenshot → logical screen point."""
    lw, lh = _last_shot["logical"] or _get_screen_size()
    iw, ih = _last_shot["width"] or lw, _last_shot["height"] or lh
    x = int(float(px) * lw / iw)
    y = int(float(py) * lh / ih)
    return max(0, min(x, lw - 1)), max(0, min(y, lh - 1))


def _linux_vision_execute(action: str, screenshot_b64: str) -> str:
    """vision_execute on Linux: plan the action, ground its target, act via the bridge."""
    import json as json_mod
    from sensors.desktop_bridge import bridge, BridgeError

    plan_reply = vision_query(
        f"Look at this screenshot. Task: {action}\n"
        "Respond with ONLY one JSON object:\n"
        '{"action":"click","target":"<2-5 word name of the element, e.g. the \'9\' key>"}\n'
        '{"action":"type","target":"<2-5 word name of the field>","text":"<text>"}\n'
        '{"action":"scroll","direction":"down","amount":3}\n'
        '{"action":"not_found","reason":"<why>"}', screenshot_b64)
    if plan_reply.startswith("[-]"):
        return plan_reply
    try:
        plan = json_mod.loads(plan_reply[plan_reply.find("{"):plan_reply.rfind("}") + 1])
    except ValueError:
        plan = {"action": "click", "target": action}  # model ignored the format; ground the task text
    act = str(plan.get("action", "click")).lower()

    try:
        if act == "not_found":
            return f"[-] Element not found: {plan.get('reason', 'unknown')}"
        if act == "scroll":
            direction = plan.get("direction", "down")
            amount = int(plan.get("amount", 3))
            bridge("scroll", direction=direction, clicks=amount)
            return f"Scrolled {direction} by {amount}."
        if act in ("click", "type"):
            target = plan.get("target") or action
            point = _ground(target, screenshot_b64)
            if not point:
                return f"[-] Could not locate '{target}' on screen"
            x, y = point
            print(f"[VISION] {act} '{target}' at screen ({x},{y})")
            bridge("pointer_click", x=x, y=y)
            if act == "type":
                time.sleep(0.15)
                bridge("type", text=str(plan.get("text", "")))
                return f"Typed '{plan.get('text', '')}' into {target} at ({x}, {y})."
            return f"Clicked {target} at ({x}, {y})."
    except (BridgeError, ValueError) as e:
        return f"[-] Vision action failed: {e}"
    return f"[-] Unknown VLM action: {act}"


def locate_on_screen(description: str) -> tuple[int, int] | None:
    """Logical screen point of *description*, found by the VLM, or None."""
    shot = take_screenshot_base64()
    if shot.startswith("[-]"):
        return None
    return _ground(description, shot)


# The accessibility tree comes from AT-SPI (imported last: system_control_linux imports this module)
from actuators.system_control_linux import (  # noqa: E402,F401
    get_active_window_tree, list_open_windows,
)
