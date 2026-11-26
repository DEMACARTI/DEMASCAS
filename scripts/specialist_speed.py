#!/usr/bin/env python3
"""Raw speed of the specialist models with the slot's settings — to compare runtime tweaks with numbers.

    ../venv/bin/python scripts/specialist_speed.py [--models qwen3.6:35b-a3b,qwen3.5:9b] [--threads 12,14,16] [--no-long]

Per model (and per thread count): load time, prompt processing tok/s, generation tok/s with a short context,
and generation tok/s after ~16k tokens of context (long thinking slowed down to ~10 tok/s there), GPU memory
used and RAM left. Run it before and after a change (Ollama's flash attention / KV cache type, num_thread),
with nothing else using Ollama. The everyday model is reloaded at the end.
"""

import argparse
import json
import os
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core import llm  # noqa: E402
from core.specialists import slot as S  # noqa: E402

URL = llm.LLM_ENDPOINT.rstrip("/")


def post(path, body, timeout=1800):
    req = urllib.request.Request(URL + path, json.dumps(body).encode(), {"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=timeout))


def avail_gb() -> float:
    return S._meminfo()["MemAvailable"] / 1e9


def vram_gb(model: str) -> float:
    ps = json.load(urllib.request.urlopen(URL + "/api/ps"))
    return sum(m.get("size_vram", 0) for m in ps["models"] if m["name"] == model) / 1e9


SHORT = "Explain in about 300 words how a lithium-ion battery charges and discharges, and why it wears out."
# ~16k tokens of filler that a model must attend over, then a short question
LONG = ("Background notes (ignore unless asked):\n" +
        "\n".join(f"Note {i}: sensor {i % 97} read {i * 37 % 1000} units at step {i}." for i in range(1400)) +
        "\n\nNow, ignoring the notes, write about 200 words on how a heat pump works.")


def gen(model, prompt, threads, keep="5m", predict=400):
    d = post("/api/chat", {"model": model, "messages": [{"role": "user", "content": prompt}], "stream": False,
                           "think": False, "keep_alive": keep,
                           "options": {"num_ctx": S.CTX, "num_thread": threads, "temperature": 0.2,
                                       "num_predict": predict}})
    return d


def rate(n, ns):
    return n / (ns / 1e9) if ns else 0.0


def probe(model: str, threads: int, long: bool) -> dict:
    llm.unload(model)
    for m in llm.loaded_models():
        llm.unload(m.get("name"))
    time.sleep(3)
    before = avail_gb()
    d = gen(model, "Say ok.", threads, predict=5)
    load = d.get("load_duration", 0) / 1e9
    d = gen(model, SHORT, threads)
    row = {"model": model, "threads": threads, "load_s": round(load, 1),
           "prompt_tok_s": round(rate(d.get("prompt_eval_count", 0), d.get("prompt_eval_duration", 0))),
           "gen_tok_s": round(rate(d.get("eval_count", 0), d.get("eval_duration", 0)), 1),
           "vram_gb": round(vram_gb(model), 1), "ram_avail_gb": f"{before:.1f}->{avail_gb():.1f}"}
    if long:
        d = gen(model, LONG, threads, predict=300)
        row["long_ctx_tokens"] = d.get("prompt_eval_count", 0)
        row["long_prompt_tok_s"] = round(rate(d.get("prompt_eval_count", 0), d.get("prompt_eval_duration", 0)))
        row["long_gen_tok_s"] = round(rate(d.get("eval_count", 0), d.get("eval_duration", 0)), 1)
    llm.unload(model)
    print("  " + "  ".join(f"{k}={v}" for k, v in row.items()), flush=True)
    return row


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default=",".join(S.configured_big()[:1] + [llm.TROUBLE_MODEL]))
    ap.add_argument("--threads", default=str(S._physical_threads()))
    ap.add_argument("--no-long", action="store_true")
    ap.add_argument("--save", default="", help="also write the rows to this JSON file")
    a = ap.parse_args()
    rows = []
    for m in a.models.split(","):
        for t in a.threads.split(","):
            print(f"== {m}  num_thread={t}", flush=True)
            try:
                rows.append(probe(m.strip(), int(t), not a.no_long))
            except Exception as e:
                print(f"  failed: {e}")
    print("\nmodel                    thr  load s  prompt t/s  gen t/s  long gen t/s  GPU GB")
    for r in rows:
        print(f"{r['model']:24} {r['threads']:3} {r['load_s']:7} {r['prompt_tok_s']:11} {r['gen_tok_s']:8} "
              f"{r.get('long_gen_tok_s', '-'):13} {r['vram_gb']:7}")
    if a.save:
        json.dump(rows, open(a.save, "w"), indent=1)
    llm.rewarm_text_model()
    time.sleep(15)   # the rewarm runs in a background thread


if __name__ == "__main__":
    main()
