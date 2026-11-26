#!/usr/bin/env python3
"""Offline checks for core/research.py — fake engines, pages and model; nothing goes online.

    ../venv/bin/python scripts/research_check.py
"""

import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
SCRATCH = tempfile.mkdtemp(prefix="demascas-research-check-", dir=os.environ.get("TMPDIR"))
os.environ["DEMASCAS_HOME"] = os.path.join(SCRATCH, "home")
os.environ["DEMASCAS_NO_UI"] = "1"

from core import research as R  # noqa: E402

results = []


def ok(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {str(detail)[:300]}" if detail and not cond else ""))


ARCH = "https://wiki.archlinux.org/title/Network_configuration/Wireless"
FARM = "https://www.linuxhint.com/fix-wifi"
ASK = "https://askubuntu.com/questions/1/rtw89"
LORE = "https://lore.kernel.org/linux-wireless/2026-rtw89-fix/"


def fake_engine(results_by_query):
    def fn(q, n=8):
        return {"results": results_by_query.get(q, results_by_query.get("*", [])), "ai_overview": ""}
    return fn


def main():
    # ── queries ──
    q = R.queries("kernel: rtw89_8852be 0000:05:00.0: failed to download firmware at /home/demacarti/x", "error")
    ok("error queries: exact phrase + platform, private bits stripped",
       q[0].startswith('"') and "demacarti" not in " ".join(q) and "kernel" in q[1].lower(), q)

    # ── ranking ──
    hits = [{"title": "Fix WiFi", "url": FARM, "snippet": "rtw89", "engine": "duckduckgo", "pos": 0},
            {"title": "Wireless - ArchWiki", "url": ARCH, "snippet": "rtw89 power saving", "engine": "duckduckgo", "pos": 2},
            {"title": "Wireless - ArchWiki", "url": ARCH + "/", "snippet": "", "engine": "google", "pos": 1},
            {"title": "rtw89 firmware", "url": ASK, "snippet": "failed to download firmware rtw89", "engine": "google", "pos": 3},
            {"title": "video", "url": "https://youtube.com/watch?v=1", "snippet": "", "engine": "google", "pos": 0}]
    r = R.rank(hits, "error", ["rtw89", "firmware"])
    urls = [x["url"] for x in r]
    ok("rank: duplicates merged (both engines count), authority beats a content farm, videos skipped",
       urls[0].startswith(ARCH) and r[0]["engines"] == ["duckduckgo", "google"] and urls.index(FARM) == len(urls) - 1
       and not any("youtube" in u for u in urls), [(x["domain"], round(x["score"], 2)) for x in r])

    # ── parallel engines, one slow ──
    def slow(q, n=8):
        time.sleep(5)
        return {"results": [], "ai_overview": ""}
    t = time.time()
    found = R.search("what is the capital of australia", kind="general", timeout=1.0,
                     engine_list=[("slow", slow), ("fast", fake_engine({"*": [{"title": "Canberra", "url": "https://en.wikipedia.org/wiki/Canberra", "snippet": "capital"}]}))])
    ok("search: a slow engine times out without holding up the others", time.time() - t < 3 and found["results"]
       and found["engines"]["slow"] == "timed out", (round(time.time() - t, 1), found["engines"]))

    # ── grounded answer ──
    pages = [{"url": "https://en.wikipedia.org/wiki/Canberra", "title": "Canberra",
              "text": "Canberra is the capital city of Australia. Founded following the federation of the colonies, it was "
                      "selected in 1908 as the seat of government."},
             {"url": "https://www.britannica.com/place/Canberra", "title": "Canberra | Britannica",
              "text": "Canberra, federal capital of the Commonwealth of Australia. It occupies part of the Australian "
                      "Capital Territory."},
             {"url": "https://blog.example.com/x", "title": "blog", "text": "Sydney is lovely in spring."}]
    fs = lambda q, k=8, kind="general", context="": {"results": [{"url": p["url"], "title": p["title"], "domain": R._domain(p["url"])}
                                                                  for p in pages], "ai_overview": "", "engines": {"fake": 3},
                                                     "queries": [q]}
    reply = {"answered": True, "sentences": [
        {"text": "The capital of Australia is Canberra.", "cites": [
            {"n": 1, "quote": "Canberra is the capital city of Australia"},
            {"n": 2, "quote": "federal capital of the Commonwealth of Australia"}]},
        {"text": "It was chosen in 1908.", "cites": [{"n": 1, "quote": "it was selected in 1908 as the seat of government"}]},
        {"text": "Its population is 12 million.", "cites": [{"n": 3, "quote": "population of twelve million people"}]}]}
    a = R.answer("what is the capital of australia", llm=lambda s, u: json.dumps(reply), search_fn=fs,
                 read_fn=lambda urls, max_chars=3000: pages, use_cache=False)
    ok("answer: an invented sentence (quote not in its source) is dropped",
       a["dropped"] == 1 and "12 million" not in a["text"] and "Canberra" in a["text"], a)
    ok("answer: two independent sources agreeing = confirmed; one source isn't",
       a["sentences"][0]["confirmed"] and not a["sentences"][1]["confirmed"], a["sentences"])
    ok("answer: names its sources", "wikipedia.org" in a["text"] and "britannica.com" in a["text"], a["text"])
    ok("grounding: a paraphrased quote is fine when every fact is in the source",
       R.supported("The Berlin Wall came down in 1989.", "The Berlin Wall came down in 1989",
                   "The fall of the Berlin Wall on 9 November 1989 was a pivotal event."))
    ok("grounding: a paraphrase that changes a fact is not",
       not R.supported("The Berlin Wall fell in 1991.", "The Berlin Wall fell in 1991",
                       "The fall of the Berlin Wall on 9 November 1989 was a pivotal event.")
       and not R.supported("Sydney is the capital of Australia.", "Sydney is the capital",
                           "Canberra is the capital city of Australia."))
    bad = R.answer("what is the capital of australia",
                   llm=lambda s, u: json.dumps({"answered": True, "sentences": [{"text": "It's Sydney.", "cites": [{"n": 1, "quote": "Sydney is the capital"}]}]}),
                   search_fn=fs, read_fn=lambda urls, max_chars=3000: pages, use_cache=False)
    ok("answer: when nothing survives the check it says so (no made-up answer)",
       not bad["answered"] and "couldn't find a clear answer" in bad["text"] and "Sydney" not in bad["text"], bad["text"])

    # ── cache ──
    a1 = R.answer("what is the capital of australia", llm=lambda s, u: json.dumps(reply), search_fn=fs,
                  read_fn=lambda urls, max_chars=3000: pages)
    calls = []
    a2 = R.answer("What is the capital of Australia?", llm=lambda s, u: calls.append(1) or "{}", search_fn=fs,
                  read_fn=lambda urls, max_chars=3000: pages)
    ok("cache: the same question again is answered from the cache (no model call)", a2.get("cached") and not calls
       and a2["text"] == a1["text"])

    # ── for_error: suggestions pulled from pages ──
    err_pages = [{"url": ASK, "title": "rtw89", "text": "Try this:\n```\nsudo modprobe -r rtw89_8852be\n```\n"
                                                       "Add `options rtw89_pci disable_aspm_l1=y disable_aspm_l1ss=y` to "
                                                       "/etc/modprobe.d/rtw89.conf, or boot with rtw89_pci.disable_aspm_l1=y "
                                                       "pcie_aspm=off. Patch: https://lore.kernel.org/linux-wireless/abc123/"},
                 {"url": LORE, "title": "patch", "text": "the value=3 in prose is not a parameter"}]
    fe = R.for_error("rtw89_pci: timed out to flush pci txch", context="network",
                     search_fn=lambda q, k=8, kind="error", context="": {"results": [{"url": p["url"]} for p in err_pages],
                                                                         "ai_overview": "", "engines": {}, "queries": [q]},
                     read_fn=lambda urls, max_chars=4000: err_pages)
    s = fe["suggestions"]
    ok("for_error: finds the commands, kernel parameters, modprobe options and patch links people reported",
       "sudo modprobe -r rtw89_8852be" in s["commands"] and "rtw89_pci.disable_aspm_l1=y" in s["kernel_params"]
       and "pcie_aspm=off" in s["kernel_params"] and "value=3" not in s["kernel_params"]
       and any("rtw89_pci disable_aspm_l1=y" in m for m in s["module_options"]) and s["patches"], s)

    # ── offline ──
    docs = os.path.join(SCRATCH, "docs")
    os.makedirs(docs)
    open(os.path.join(docs, "GRUB_recovery.md"), "w").write("# GRUB\n\nTo pick an older kernel, press Esc during boot and "
                                                          "choose Advanced options.\n\nOther text.")
    off = R.offline_answer("how do I boot an older kernel from grub", docs_dir=docs)
    ok("offline: answers from the rescue kit's saved docs and says it's offline",
       off["offline"] and "older kernel" in off["text"] and "offline" in off["text"].lower(), off["text"])

    n = sum(1 for _, c in results if c)
    print(f"\n{n}/{len(results)} passed  (scratch: {SCRATCH})")
    sys.exit(0 if n == len(results) else 1)


if __name__ == "__main__":
    main()
