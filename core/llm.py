"""
DEMASCAS — core/llm.py
Small helpers for Python-side LLM calls (assignment mode, web how-tos).

Talks to Ollama's native /api/chat so the context window can be raised —
scraped pages and problem statements don't fit Ollama's default window.
Every call (here and in the Rust daemon) asks for the same NUM_CTX: Ollama
reloads the model (2.5–4 s) whenever a request asks for a different size.
Other OpenAI-compatible servers (LM Studio, llama.cpp's server) get /v1/chat/completions.
"""

import json
import os
import re

import requests

LLM_ENDPOINT = os.environ.get("DEMASCAS_LLM_ENDPOINT", "http://127.0.0.1:11434")
TEXT_MODEL = os.environ.get("DEMASCAS_LLM_MODEL", "qwen3.5:9b")
CODE_MODEL = os.environ.get("DEMASCAS_CODE_MODEL", "qwen3-coder:30b")   # = the slot's `code` role
# The troubleshooter's model: bigger and slower, loaded only while an investigation runs
TROUBLE_MODEL = os.environ.get("DEMASCAS_TROUBLE_MODEL", "qwen3.5:9b")
# Keep in step with daemon-rs/src/config.rs (LLM_CTX, LLM_KEEP_ALIVE).
# One window for every call to the everyday 9B. Screen tasks used to borrow it at 32k — Ollama reloaded it ~25 times in
# 20 minutes (2–3 s each, plus the prompt cache lost) and the next understand call took 6–7 s instead of 1. 14k keeps
# the whole model on the 8 GB GPU both with one Ollama slot (16k 33/33 layers, 20k 32/33, 32k 29/33) and with two
# slots + flash attention + q8 KV cache (2 × 14k 33/33 at 45 tok/s; a quick call while a long one runs: 0.9 s instead
# of 8.4 s; routing 79/81 either way) — measured 2026-11-25. Longer prompts are trimmed in the middle (slot.fit_prompt).
NUM_CTX = int(os.environ.get("DEMASCAS_LLM_CTX", "14336"))
KEEP_ALIVE = "30m"


_kind: dict = {}
_parallel = {"n": 1, "at": 0.0}


def parallel_slots() -> int:
    """How many requests Ollama runs at once (OLLAMA_NUM_PARALLEL of its systemd service; readable without root).
    With 2, a quick request is answered while a background job's call generates."""
    import subprocess
    import time
    if time.time() - _parallel["at"] > 60:
        _parallel["at"] = time.time()
        try:
            env = subprocess.run(["systemctl", "show", "ollama", "--property=Environment"], capture_output=True,
                                 text=True, timeout=3).stdout
            m = re.search(r"OLLAMA_NUM_PARALLEL=(\d+)", env)
            _parallel["n"] = int(m.group(1)) if m else 1
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return _parallel["n"]


def is_ollama(endpoint: str = LLM_ENDPOINT) -> bool:
    """Ollama on any port (it answers /api/version); other OpenAI-compatible servers don't."""
    base = endpoint.rstrip("/")
    if ":11434" in base:
        return True
    if base not in _kind:
        try:
            _kind[base] = requests.get(f"{base}/api/version", timeout=2).ok
        except requests.RequestException:
            return False          # not reachable now: ask again next time
    return _kind[base]


def ollama_options(max_tokens: int, temperature: float) -> dict:
    return {"num_ctx": NUM_CTX, "num_predict": max_tokens, "temperature": temperature}


def chat(model: str, system: str, user: str, max_tokens: int = 1500, temperature: float = 0.2,
         timeout: float = 300, think=False, json_mode: bool = False, keep_alive: str = KEEP_ALIVE) -> str:
    """One non-streaming chat call; raises requests.RequestException on failure.
    `think`: False, True or "low"/"medium"/"high" (Ollama thinking models; the reasoning
    is dropped, only the answer is returned)."""
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    base = LLM_ENDPOINT.rstrip("/")
    if not is_ollama(base):
        r = requests.post(f"{base}/v1/chat/completions", json={
            "model": model, "messages": messages, "stream": False,
            "max_tokens": max_tokens, "temperature": temperature,
        }, timeout=timeout)
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"]
    body = {"model": model, "messages": messages, "stream": False, "keep_alive": keep_alive, "think": think,
            "options": ollama_options(max_tokens, temperature)}
    if json_mode:
        body["format"] = "json"
    r = requests.post(f"{base}/api/chat", json=body, timeout=timeout)
    r.raise_for_status()
    return r.json()["message"]["content"]


def unload(model: str, timeout: float = 30) -> bool:
    """Free a model's RAM/VRAM now (Ollama `keep_alive: 0`)."""
    if not is_ollama():
        return False
    try:
        requests.post(f"{LLM_ENDPOINT.rstrip('/')}/api/generate",
                      json={"model": model, "keep_alive": 0}, timeout=timeout).raise_for_status()
        return True
    except requests.RequestException:
        return False


def loaded_models() -> list[dict]:
    """Ollama /api/ps: [{name, size, size_vram, …}] — empty when Ollama isn't reachable."""
    try:
        return requests.get(f"{LLM_ENDPOINT.rstrip('/')}/api/ps", timeout=3).json().get("models", [])
    except Exception:
        return []


def rewarm_text_model() -> None:
    """Load the everyday model back (in the background) so the next voice command doesn't wait for it."""
    if os.environ.get("DEMASCAS_NO_UI") == "1":
        return
    import threading

    def warm():
        try:
            chat(TEXT_MODEL, "", "ok", max_tokens=1, timeout=120)
        except Exception:
            pass
    threading.Thread(target=warm, name="rewarm", daemon=True).start()


def json_from(text: str):
    """First JSON object in an LLM reply (tolerates ```json fences and chatter)."""
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S) or re.search(r"(\{.*\})", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError:
        return None
