"""
DEMASCAS — core/specialists/slot.py
One big model at a time, never at the cost of the desktop.

The everyday 4B model and a specialist (or the troubleshooter's 9B) don't fit in 8 GB of VRAM
together, and a 20+ GB model only fits at all by spilling into RAM. The slot:
  - picks the best model for a tier that fits in memory *right now* (big → mid),
  - unloads the everyday model first, and unloads the specialist again when done,
  - streams every call and aborts it when RAM runs low (MemAvailable < 1.5 GB or heavy swap-in),
  - exposes what it's doing (`status()` → GET /model_slot) so the daemon doesn't send LLM requests
    that Ollama would queue behind a multi-minute job,
  - lets an urgent job (the troubleshooter repairing DEMASCAS's own voice) go first.
"""

import base64
import json
import os
import threading
import time

import requests

from core import llm

GB = 1 << 30
RESERVE_RAM = 3 * GB        # always left for the user's apps
PRESSURE_RAM = int(1.5 * GB)  # below this while a specialist runs → abort
SWAP_RAM = 4 * GB             # heavy swap-in only counts when RAM is also below this
OVERHEAD = int(1.5 * GB)    # KV cache + runtime buffers on top of the weights
CTX = int(os.environ.get("DEMASCAS_SPECIALIST_CTX", "32768"))
# qwen3.6 picked by scripts/specialist_bench.py on 2026-11-23: same accuracy as qwen3.5:35b-a3b (15/15 hard
# problems with room to think), ~1.5x faster generation (~20 vs ~13 tok/s); gemma4:26b scored lower.
BIG_CANDIDATES = ["qwen3.6:35b-a3b", "qwen3.5:35b-a3b", "gpt-oss:20b"]


class MemoryPressure(RuntimeError):
    pass


class Cancelled(RuntimeError):
    pass


class Preempted(RuntimeError):
    """An urgent job (DEMASCAS repairing its own voice) needs the model now."""


def _meminfo() -> dict:
    out = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, v = line.split(":", 1)
            out[k] = int(v.split()[0]) * 1024
    return out


def _swap_in_pages() -> int:
    try:
        with open("/proc/vmstat") as f:
            for line in f:
                if line.startswith("pswpin "):
                    return int(line.split()[1])
    except OSError:
        pass
    return 0


def _vram_free() -> int:
    import subprocess
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=5)
        return int(r.stdout.split()[0]) * (1 << 20)
    except Exception:
        return 0


def _installed() -> dict:
    """{model name: size on disk} from Ollama."""
    try:
        r = requests.get(f"{llm.LLM_ENDPOINT.rstrip('/')}/api/tags", timeout=5)
        return {m["name"]: m.get("size", 0) for m in r.json().get("models", [])}
    except Exception:
        return {}


def _physical_threads() -> int:
    return max(4, (os.cpu_count() or 8) // 2 - 2)


_CAPS: dict[str, set] = {}


def supports_thinking(model: str) -> bool:
    """Ollama's /api/show capabilities (cached). Asking a non-thinking model to think is an error."""
    if model not in _CAPS:
        try:
            r = requests.post(f"{llm.LLM_ENDPOINT.rstrip('/')}/api/show", json={"model": model}, timeout=5)
            _CAPS[model] = set(r.json().get("capabilities") or [])
        except Exception:
            return True   # unknown: let Ollama decide
    return "thinking" in _CAPS[model]


def configured_big() -> list[str]:
    """The big tier's candidates: DEMASCAS_BIG_MODEL, the benchmark's pick, then the defaults."""
    picks = []
    if os.environ.get("DEMASCAS_BIG_MODEL"):
        picks.append(os.environ["DEMASCAS_BIG_MODEL"])
    try:
        from core.utils import data_dir
        cfg = json.load(open(os.path.join(data_dir(), "config.json")))
        if cfg.get("specialists", {}).get("big_model"):
            picks.append(cfg["specialists"]["big_model"])
    except Exception:
        pass
    return list(dict.fromkeys(picks + BIG_CANDIDATES))


def tiers() -> dict:
    return {"big": configured_big(), "mid": [llm.TROUBLE_MODEL]}


# Roles: which model does what. Any caller that needs that kind of work asks for the role — the troubleshooter
# writing a fix, a kernel patch, the code skill — not only one skill. `config.json → specialists.roles` overrides.
ROLE_TIER = {"triage": "mid", "reason": "big", "code": "big", "vision": "big"}
# code: qwen3-coder writes first (35 s/problem, 7/10 on specialist_codebench.py); when its code still fails the
# tests the `reason` model (qwen3.6, 8/10 at ~2.4 min) takes over — packs say so with "escalate_role".
DEFAULT_ROLES = {"code": "qwen3-coder:30b", "reason": None, "vision": None, "triage": None}   # None → tier's first fit


def role_model(role: str) -> str | None:
    """The preferred model for a role (installed or not — Slot.pick skips what isn't), or None."""
    try:
        from core.utils import data_dir
        cfg = json.load(open(os.path.join(data_dir(), "config.json")))
        m = cfg.get("specialists", {}).get("roles", {}).get(role)
        if m:
            return m
    except Exception:
        pass
    return DEFAULT_ROLES.get(role)


def _stream_chat(model, messages, *, think, json_mode, max_tokens, temperature, timeout, on_chunk, holder,
                 think_budget=None, ctx=None):
    """Ollama /api/chat streamed. `on_chunk(n_tokens)` may raise to stop; `holder["resp"]` lets the
    watchdog close the connection (Ollama stops generating when the client goes away).
    With `think_budget`, thinking stops after that many tokens: the stream is closed and the thinking so
    far is left in `holder["thinking_cut"]` for `Slot.call` to hand over to a no-thinking answer."""
    body = {"model": model, "messages": messages, "stream": True, "keep_alive": "10m", "think": think,
            "options": {"num_ctx": ctx or CTX, "num_predict": max_tokens, "temperature": temperature,
                        "num_thread": _physical_threads()}}
    if ctx == llm.NUM_CTX:
        # the everyday model: exactly the daemon's load options. A different num_thread made Ollama reload it after
        # every borrowed call (2 reloads in a 4-call test, and the next understand call took 5 s)
        body["keep_alive"] = llm.KEEP_ALIVE
        del body["options"]["num_thread"]
    if json_mode:
        body["format"] = "json"
    parts, n = [], 0
    thinking, tn = [], 0
    with requests.post(f"{llm.LLM_ENDPOINT.rstrip('/')}/api/chat", json=body, stream=True, timeout=timeout) as r:
        holder["resp"] = r
        r.raise_for_status()
        for line in r.iter_lines():
            if not line:
                continue
            j = json.loads(line)
            if j.get("error"):
                raise RuntimeError(j["error"])
            msg = j.get("message") or {}
            if msg.get("content"):
                parts.append(msg["content"])
            if msg.get("content") or msg.get("thinking"):
                n += 1
                holder["n"] = n
                on_chunk(n)
            if msg.get("thinking") and think_budget:
                thinking.append(msg["thinking"])
                tn += 1
                if tn > think_budget and not parts:
                    holder["thinking_cut"] = "".join(thinking)
                    break             # leaving the `with` closes the stream → Ollama stops thinking
            if j.get("done"):
                break
    return "".join(parts)


def fit_prompt(system: str, user: str, ctx: int, reserve: int) -> str:
    """Keep the prompt inside the window: Ollama silently drops the START of an over-long prompt (the instructions
    and the question). ~3.2 characters a token; the middle of the material goes first, with a marker."""
    room = int((ctx - reserve - 200) * 3.2) - len(system)
    if room <= 2000 or len(user) <= room:
        return user
    head, tail = int(room * 0.6), int(room * 0.4) - 60
    return user[:head] + "\n[… part of the material left out to fit …]\n" + user[-tail:]


class Lease:
    """What a job holds while it owns the slot."""

    def __init__(self, slot, owner, skill, model, tier, note):
        self.slot, self.owner, self.skill, self.model, self.tier, self.note = slot, owner, skill, model, tier, note
        self.started = slot.clock()
        self.eta = None           # seconds left, set by the job
        self.progress = ""
        self.tokens = 0
        self.cancelled = threading.Event()
        self.released = False
        self.urgent = False
        self.shared = False       # the everyday model itself (the 9B): nothing to load, unload or re-warm
        self.calling = False      # a call is generating right now
        self.ctx = CTX            # set once, before the first call (a different num_ctx reloads the model)

    def chat(self, system: str, user: str, *, think=False, json_mode=False, max_tokens=4000,
             temperature=0.3, timeout=900, images: list | None = None) -> str:
        """One call to the specialist. Raises MemoryPressure / Cancelled.
        `think`: False | True | "low"/"medium"/"high" | an int = think, but at most that many tokens,
        then answer from the notes so far (see `Slot.call`)."""
        budget = think if isinstance(think, int) and not isinstance(think, bool) else (2000 if think else 0)
        msg = {"role": "user", "content": fit_prompt(system or "", user, self.ctx, max_tokens + budget)}
        if images:
            msg["images"] = [base64.b64encode(open(p, "rb").read()).decode() for p in images]
        messages = ([{"role": "system", "content": system}] if system else []) + [msg]
        while True:
            try:
                kw = {}
                if think and self.slot.thinks(self.model) is False:
                    think = False          # e.g. qwen3-coder: no thinking mode — it just writes
                if isinstance(think, int) and not isinstance(think, bool):
                    think, kw["think_budget"] = True, think
                if self.ctx != CTX:
                    kw["ctx"] = self.ctx
                return self.slot.call(self, messages, think=think, json_mode=json_mode, max_tokens=max_tokens,
                                      temperature=temperature, timeout=timeout, **kw)
            except Preempted:
                # step aside for the urgent job, then run this same call again
                print(f"[🧠 SLOT] {self.owner} pauses for an urgent job")
                self.yield_slot()

    def preempted(self) -> bool:
        """An urgent job is waiting — the caller should `yield_slot()` between rounds."""
        return self.slot.urgent_waiting()

    def yield_slot(self) -> None:
        """Let an urgent job run, then take the slot back (same model)."""
        self.slot.release(self, rewarm=False)
        again = self.slot.acquire(self.owner, self.tier, skill=self.skill, prefer=self.model)
        self.__dict__.update({k: getattr(again, k) for k in ("model", "started", "released", "shared", "ctx")})
        self.slot._holder = self
        self.released = False

    def upgrade(self, tier: str, prefer: str | None = None) -> bool:
        """Swap to a bigger tier mid-job (start small, escalate when the checks keep failing).
        True when the model changed."""
        before = self.model
        self.slot.release(self, rewarm=False)
        again = self.slot.acquire(self.owner, tier, skill=self.skill, prefer=prefer)
        self.__dict__.update({k: getattr(again, k) for k in ("model", "tier", "note", "started", "released", "shared", "ctx")})
        self.slot._holder = self
        self.released = False
        return self.model != before

    def release(self) -> None:
        self.slot.release(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


class Slot:
    def __init__(self, meminfo=_meminfo, vram_free=_vram_free, installed=_installed, chat=_stream_chat,
                 unload=llm.unload, loaded=llm.loaded_models, rewarm=llm.rewarm_text_model,
                 swap_in=_swap_in_pages, clock=time.time, tiers_fn=tiers, watch_every: float = 2.0):
        self.meminfo, self.vram_free, self.installed, self._chat = meminfo, vram_free, installed, chat
        self.unload, self.loaded, self.rewarm, self.swap_in = unload, loaded, rewarm, swap_in
        self.clock, self.tiers_fn, self.watch_every = clock, tiers_fn, watch_every
        self._cv = threading.Condition()
        self._holder: Lease | None = None
        self.thinks = lambda m: supports_thinking(m) if chat is _stream_chat else None   # fakes: don't ask Ollama
        self._waiting: list[tuple[str, bool]] = []   # (owner, urgent)
        self.everyday = lambda: llm.TEXT_MODEL           # the model the daemon talks with

    # ── choosing a model ──────────────────────────────────────────
    def fit(self, model: str, sizes: dict | None = None) -> tuple[bool, str]:
        """(fits, why).

        Measured on this machine (qwen3.5:35b-a3b, 22 GB; qwen3.6:35b-a3b behaves the same): Ollama puts ~6 GB on the GPU and
        memory-maps the rest of the weights. Mapped weights live in the page cache — the kernel hands
        that back to the user's apps under pressure (the model slows down, the desktop doesn't), so
        MemAvailable even went *up*. So: the anonymous part (KV cache, buffers) must leave
        RESERVE_RAM free, and the mapped part should mostly fit in what's available, or it would
        crawl reading from disk."""
        sizes = sizes if sizes is not None else self.installed()
        if model not in sizes:
            return False, f"{model} isn't downloaded"
        # what's in VRAM now gets unloaded before we load (the everyday model, an old specialist)
        vram = self.vram_free() + sum(m.get("size_vram", 0) for m in self.loaded())
        vram = max(0, vram - 2 * GB)    # compute buffers and the KV cache take part of the GPU
        mapped = max(0, sizes[model] - vram)
        avail = self.meminfo().get("MemAvailable", 0)
        if avail - OVERHEAD < RESERVE_RAM:
            return False, f"only {avail / GB:.1f} GB of RAM is free"
        if avail - OVERHEAD < 0.8 * mapped:
            return False, (f"{model} needs about {mapped / GB:.0f} GB of free RAM to run at speed and only "
                           f"{avail / GB:.1f} GB is free")
        return True, f"fits (~{mapped / GB:.0f} GB mapped from disk, the rest on the GPU)"

    def pick(self, tier: str, prefer: str | None = None) -> tuple[str | None, str, str]:
        """(model, tier it came from, note). Falls back big → mid; None when nothing fits."""
        order = ["big", "mid"] if tier == "big" else ["mid"]
        sizes = self.installed()
        notes = []
        for t in order:
            cands = self.tiers_fn().get(t, [])
            if prefer and (prefer in cands or (t == order[0] and prefer in sizes)):
                cands = [prefer] + [c for c in cands if c != prefer]
            for m in cands:
                ok, why = self.fit(m, sizes)
                if ok:
                    if t == tier:
                        note = ""
                    elif notes:
                        note = f"Using my smaller thinker: {notes[0]}. Close some apps if you want the big one."
                    else:
                        note = "Using my smaller thinker: the big one isn't downloaded."
                    return m, t, note
                if m in sizes:
                    notes.append(why)
        return None, "", "; ".join(notes) or "no thinking model is downloaded"

    # ── owning the slot ───────────────────────────────────────────
    def acquire(self, owner: str, tier: str = "big", skill: str = "", urgent: bool = False,
                prefer: str | None = None, timeout: float | None = None) -> Lease:
        """Wait for the slot (urgent jobs go first), then load the best model that fits.
        Raises MemoryPressure when nothing fits."""
        me = (owner, urgent)
        deadline = None if timeout is None else self.clock() + timeout
        with self._cv:
            self._waiting.append(me)
            try:
                while self._holder is not None or (not urgent and any(u for _, u in self._waiting)):
                    if deadline is not None and self.clock() > deadline:
                        raise TimeoutError("the thinking slot stayed busy")
                    self._cv.wait(timeout=1.0)
                everyday = self.everyday()
                # the mid tier IS the everyday model (the 9B since 2026-11-25): it's loaded already and stays loaded —
                # borrowing it costs nothing (the 4B ⇄ 9B swap used to cost 3–6 s each way)
                shared = (tier == "mid" and prefer in (None, everyday) and everyday in self.tiers_fn().get("mid", [])
                          and everyday in self.installed())
                if shared:
                    model, got, note = everyday, "mid", "the everyday model"
                else:
                    self._free_memory()
                    model, got, note = self.pick(tier, prefer)
                if not model:
                    raise MemoryPressure(note)
                # escalating to "big" can come back with the everyday model itself (the 35B didn't fit): that is
                # still the shared everyday model — counted as a big one, the busy gate blocked every request
                shared = shared or (model == everyday)
                lease = Lease(self, owner, skill, model, got, note)
                lease.urgent = urgent
                lease.shared = shared
                if shared:      # the everyday model keeps the everyday window: another size reloads it
                    from core.llm import NUM_CTX
                    lease.ctx = NUM_CTX
                self._holder = lease
            finally:
                self._waiting.remove(me)
        for m in self.loaded():
            if m.get("name") != model:
                self.unload(m.get("name"))
        # say what really happens: borrowing the loaded everyday model loads nothing ("→ qwen3.5:9b" / "released" read
        # like a load and an unload each time, 2026-11-26 — Ollama's journal had ONE load that session)
        job = f"{owner}{'/' + skill if skill else ''}"
        if lease.shared:
            print(f"[🧠 MODEL] {job} is using {model} (already loaded)")
        else:
            print(f"[🧠 MODEL] loading {model} for {job} (the job needs it: {note or got})")
        return lease

    def _free_memory(self, wait: float = 10.0) -> None:
        """Unload whatever is loaded and wait until Ollama has really let go of it — the fit check right after
        must see the memory that will be free (escalation once measured while the 9B was still unloading)."""
        names = [m.get("name") for m in self.loaded()]
        for n in names:
            self.unload(n)
        end = time.time() + wait
        while names and self.loaded() and time.time() < end:
            time.sleep(0.5)

    def release(self, lease: Lease, rewarm: bool = True) -> None:
        with self._cv:
            if lease.released:
                return
            lease.released = True
            if self._holder is lease:
                self._holder = None
            waiting = bool(self._waiting)
            self._cv.notify_all()
        if lease.shared:
            print(f"[🧠 MODEL] {lease.owner} is done with {lease.model}")
            return
        self.unload(lease.model)
        if rewarm and not waiting:
            self.rewarm()
        print(f"[🧠 MODEL] unloaded {lease.model}" + (f" — back to {self.everyday()}" if rewarm and not waiting else ""))

    def urgent_waiting(self) -> bool:
        with self._cv:
            return any(u for _, u in self._waiting)

    def busy(self) -> bool:
        return self._holder is not None

    def status(self) -> dict:
        h = self._holder
        if not h:
            return {"busy": False, "waiting": len(self._waiting)}
        return {"busy": True, "shared": h.shared, "calling": h.calling, "owner": h.owner, "skill": h.skill, "model": h.model, "tier": h.tier,
                "started": h.started, "elapsed": round(self.clock() - h.started), "eta": h.eta,
                "progress": h.progress, "tokens": getattr(h, "tokens", 0), "waiting": len(self._waiting)}

    # ── calling the model, with the memory watchdog ───────────────
    def call(self, lease: Lease, messages, **kw) -> str:
        """One model call, flagged while it generates: on the shared everyday model that's the only time chat
        has to wait (Ollama answers one request at a time — two 12k contexts don't fit the 8 GB GPU)."""
        lease.calling = True
        try:
            return self._call(lease, messages, **kw)
        finally:
            lease.calling = False

    def _call(self, lease: Lease, messages, **kw) -> str:
        if lease.released:
            raise RuntimeError("this lease was released")
        holder, stop = {}, {"why": None}
        done = threading.Event()
        swap0 = [self.swap_in()]

        def pressure() -> str | None:
            avail = self.meminfo().get("MemAvailable", 1 << 40)
            if avail < PRESSURE_RAM:
                return f"RAM ran low ({avail / GB:.1f} GB free)"
            s = self.swap_in()
            # ~100 MB swapped back in within one check while RAM is also short = thrashing.
            # (With plenty free, swap-in is just old pages coming back once — harmless.)
            if s - swap0[0] > 25_000 and avail < SWAP_RAM:
                return "the system started swapping heavily"
            swap0[0] = s
            return None

        def watch():
            while not done.wait(self.watch_every):
                if lease.cancelled.is_set():
                    stop["why"] = "cancelled"
                elif not lease.urgent and self.urgent_waiting():
                    stop["why"] = "preempted"
                else:
                    stop["why"] = pressure()
                if stop["why"]:
                    r = holder.get("resp")
                    if r is not None:
                        try:
                            r.close()
                        except Exception:
                            pass
                    return

        base = [0]                # tokens before a thinking-budget handoff, so progress keeps counting

        def on_chunk(n):
            lease.tokens = base[0] + n      # progress stays what the job is ("reading your screen for: …")
            if stop["why"]:
                raise RuntimeError(stop["why"])

        w = threading.Thread(target=watch, name="slot-watch", daemon=True)
        w.start()
        try:
            text = self._chat(lease.model, messages, on_chunk=on_chunk, holder=holder, **kw)
            notes = holder.pop("thinking_cut", None)
            if notes is None:
                return text
            # out of thinking budget: answer now from the notes, without thinking again
            print(f"[🧠 SLOT] thinking budget reached ({kw.get('think_budget')} tokens) — answering from the notes")
            base[0] = holder.get("n", 0)
            more = messages + [{"role": "user", "content":
                                "Time is up for thinking. Your notes so far (they may stop mid-thought):\n"
                                f"<notes>\n{notes[-6000:]}\n</notes>\n"
                                "Now give your final answer in exactly the format asked for above. "
                                "Don't deliberate further."}]
            kw2 = {k: v for k, v in kw.items() if k != "think_budget"}
            kw2["think"] = False
            return self._chat(lease.model, more, on_chunk=on_chunk, holder=holder, **kw2)
        except Exception as e:
            why = stop["why"]
            if why == "cancelled":
                raise Cancelled("cancelled") from e
            if why == "preempted":
                raise Preempted("preempted") from e
            if why:
                self.unload(lease.model)
                raise MemoryPressure(why) from e
            raise
        finally:
            done.set()


SLOT = Slot()


def status() -> dict:
    return SLOT.status()
