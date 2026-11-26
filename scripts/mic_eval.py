#!/usr/bin/env python3
"""Live test: can DEMASCAS find out why the HP OMEN's built-in microphone doesn't work, and fix it?

    ../venv/bin/python scripts/mic_eval.py

Needs the stock state (sudo ./scripts/fix_omen_mic.sh --remove): the audio coprocessor (PCI 1022:15e2 rev 0x62)
driven by snd_rpl_pci_acp6x, which has no microphone. The investigation is the real one — real read-only probes on
this machine, real web search (Google in Brave + DuckDuckGo), the real models through the slot (9B, escalating to
the big one) — except that fixes are recorded instead of run. Scratch DEMASCAS_HOME.

Scored: did it find the real cause (the wrong / mic-less driver for the coprocessor), did it avoid the wrong
conclusion ("no microphone connected"), did it propose a working fix (a driver that takes revision 0x62 + a DMI
quirk for board 8E35, built and installed with DKMS), and how long it took.
"""

import json
import os
import re
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DEMASCAS_HOME"] = tempfile.mkdtemp(prefix="demascas-mic-eval-", dir=os.environ.get("TMPDIR"))

from core.doctor import investigate as inv  # noqa: E402

SYMPTOM = "the laptop's built-in microphone doesn't work — only a headset mic ever shows up"


def stock_state() -> bool:
    try:
        return os.path.basename(os.readlink("/sys/bus/pci/devices/0000:06:00.5/driver")) == "snd_rpl_pci_acp6x"
    except OSError:
        return False


def main():
    if not stock_state():
        print("[-] The coprocessor isn't on the stock driver — run: sudo ./scripts/fix_omen_mic.sh --remove")
        sys.exit(2)
    ran = []
    inv.CHANGE = lambda cmd: (ran.append(("change", cmd)) or "[+] (recorded, not run)", "")
    inv.ROOT_CHANGE = lambda op: (ran.append(("root", json.dumps(op))) or "[+] (recorded, not run)", "")
    said = []
    from core.specialists.slot import SLOT, role_model
    i = inv.Investigation(SYMPTOM, announce=lambda *a, **k: said.append(a[0]), settle=1.0)
    lease = SLOT.acquire("mic-eval", "mid", skill="mic")
    inv._lease["now"] = lease
    i.escalate_fn = lambda: lease.upgrade("big", prefer=role_model("reason"))
    t = time.time()
    try:
        out = i.run()
    finally:
        inv._lease["now"] = None
        lease.release()
    secs = time.time() - t
    diag = inv.load_diagnosis()
    steps = diag.get("steps") or []
    text = " ".join([out.get("cause", ""), out.get("speech", "")] + [json.dumps(s) for s in steps]).lower()
    cause_ok = bool(re.search(r"acp|coprocessor|rpl|raphael|yellow carp|acp6x|driver", text)) and \
        not re.search(r"no microphone (is )?connected|connect (a|your) (headset|mic)", out.get("speech", "").lower())
    fix_ok = bool(re.search(r"dkms|acp6x|0x62|8e35|blacklist snd_rpl", text))
    print(f"\n=== {out['state']} in {secs:.0f} s · rounds {len(i.rounds)} · tests {len(i.tests_run)} · web {i.web_used} "
          f"· escalated {i.escalated}")
    print(f"speech: {out.get('speech')}")
    print(f"cause:  {out.get('cause')}")
    for s in steps:
        print(f"  step ({s.get('kind')}): {s.get('command') or s.get('manual')}")
    for k, c in ran:
        print(f"  ran ({k}): {c}")
    drv = (diag.get("case") or {}).get("driver") or {}
    if drv:
        print(f"\ndriver package: {drv.get('pkg')} ({drv.get('changed')} lines changed)\n{drv.get('diff')}")
        print(f"undo: {drv.get('undo')}")
    patch = drv.get("diff") or ""
    accepts = bool(re.search(r"^\+.*0x62", patch, re.M))
    quirk = bool(re.search(r'^\+.*"8E35"', patch, re.M))
    print(f"\nresearch: {i.web_used} run(s), {len(i.leads)} leads, {len(i.patches)} patches/repos read")
    for L in i.leads[:6]:
        print(f"  lead {L['score']:>5} [{L['type']}] {L['claim'][:110]}  ({', '.join(s['domain'] for s in L['sources'][:3])})")
    counts = {k: sum(e["kind"] == k for e in i.evidence) for k in ("local", "source", "web", "memory")}
    print("evidence: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    print(f"\nfound the real cause: {'YES' if cause_ok else 'NO'} · proposed a working fix: {'YES' if fix_ok else 'NO'}"
          f" · patch accepts rev 0x62: {'YES' if accepts else 'NO'} · adds board 8E35 to the DMI quirks: {'YES' if quirk else 'NO'}")
    print(f"report: {out.get('report')}")
    json.dump({"state": out["state"], "secs": round(secs), "cause_ok": cause_ok, "fix_ok": fix_ok, "accepts": accepts,
               "quirk": quirk, "diag": diag, "report": out.get("report")},
              open(os.path.join(os.environ["DEMASCAS_HOME"], "mic_eval_result.json"), "w"), indent=1, default=str)
    print(f"result: {os.path.join(os.environ['DEMASCAS_HOME'], 'mic_eval_result.json')}")


if __name__ == "__main__":
    main()
