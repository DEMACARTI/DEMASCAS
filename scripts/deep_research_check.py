#!/usr/bin/env python3
"""Offline checks for the deep web research: actuators/site_readers.py (every answer/comment/patch via the sites'
own APIs), the scraper (answers in "comment" blocks kept), core/research.py passages (the relevant part of a long
page, not its first N characters) and core/research_deep.py (multi-hop, grounded findings, the ledger ranked by
how well each lead applies to THIS machine). Fake HTTP, fake engines, a scripted model — nothing goes online.

    ../venv/bin/python scripts/deep_research_check.py
"""

import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
SCRATCH = tempfile.mkdtemp(prefix="demascas-deep-research-check-", dir=os.environ.get("TMPDIR"))
os.environ["DEMASCAS_HOME"] = os.path.join(SCRATCH, "home")
os.environ["DEMASCAS_NO_UI"] = "1"

from actuators import site_readers as S, web_scraper as W  # noqa: E402
from core import research as R, research_deep as D  # noqa: E402

results = []


def ok(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {str(detail)[:400]}" if detail and not cond else ""))


class Resp:
    def __init__(self, body, status=200, ctype="application/json"):
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.status_code, self.headers, self.ok = status, {"Content-Type": ctype}, status < 400

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"{self.status_code}")


def fake_http(routes, log):
    def get(url, timeout=None, headers=None, **kw):
        log.append((url, (headers or {}).get("User-Agent", "")))
        for prefix, body in routes.items():
            if url.startswith(prefix):
                return body if isinstance(body, Resp) else Resp(body)
        return Resp("not found", 404, "text/plain")
    return get


MACHINE = {"ids": ["1022:15e2"], "revisions": ["0x62"], "names": ["Multimedia controller: Advanced Micro Devices, Inc. [AMD] Audio Coprocessor (rev 62)"],
           "board": "8E35", "model": "OMEN Gaming Laptop 16-ap0xxx", "vendor": "HP",
           "modules": ["snd_rpl_pci_acp6x", "snd_pci_acp6x"], "kernel": "7.0"}


def main():
    log = []
    real_get = S._s.get
    # ── site readers ──
    S._s.get = fake_http({
        "https://api.stackexchange.com/2.3/questions/42/answers": {"items": [
            {"answer_id": 7, "is_accepted": False, "score": 1, "owner": {"display_name": "b"}, "creation_date": 1,
             "body": "<p>Reboot.</p>"},
            {"answer_id": 8, "is_accepted": True, "score": 15, "owner": {"display_name": "c"}, "creation_date": 2,
             "body": "<p>The mic is on the ACP. Run:</p><pre><code>sudo modprobe snd_pci_acp6x</code></pre>"}]},
        "https://api.stackexchange.com/2.3/questions/42": {"items": [
            {"question_id": 42, "title": "Mic &amp; ACP", "body": "<p>No internal mic on rev 62</p>", "score": 3,
             "owner": {"display_name": "a"}, "creation_date": 0}]},
        "https://api.stackexchange.com/2.3/posts/": {"items": [{"post_id": 8, "score": 4, "body": "worked on board 8E35"}]},
        "https://api.github.com/repos/o/r/issues/5/comments": [
            {"user": {"login": "maint"}, "author_association": "MEMBER", "created_at": "2026", "body": "Fixed by commit abc in v7.3"}],
        "https://api.github.com/repos/o/r/issues/5": {"title": "No DMIC", "state": "closed", "user": {"login": "u"},
                                                      "body": "rev 62 not probed", "created_at": "2026"},
        "https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/patch/": Resp(
            "From abc Mon Sep 17 00:00:00 2001\nFrom: Dev <d@x>\nSubject: [PATCH] ASoC: amd: yc: accept rev 0x62\n\n"
            "Body\n---\ndiff --git a/sound/soc/amd/yc/pci-acp6x.c b/sound/soc/amd/yc/pci-acp6x.c\n+\tcase 0x62:\n", 200, "text/plain"),
        "https://bugzilla.kernel.org/rest/bug/99/comment": {"bugs": {"99": {"comments": [
            {"creator": "r", "time": "2025", "text": "mic dead"}, {"creator": "dev", "time": "2026", "text": "quirk added"}]}}},
        "https://bugzilla.kernel.org/rest/bug/99": {"bugs": [{"summary": "DMIC quirk", "status": "RESOLVED", "resolution": "CODE_FIX"}]},
    }, log)
    q = S.read("https://askubuntu.com/questions/42/mic-acp")
    ok("StackExchange: the question, EVERY answer (accepted first, with scores) and comments",
       q and q["kind"] == "qa" and q["title"] == "Mic & ACP" and len(q["posts"]) == 3 and q["posts"][1]["accepted"]
       and "sudo modprobe snd_pci_acp6x" in q["text"] and "worked on board 8E35" in q["text"]
       and q["text"].index("ACCEPTED") < q["text"].index("Reboot"), q and q["text"])
    g = S.read("https://github.com/o/r/issues/5")
    ok("GitHub issue: body + all comments, maintainers marked", g and g["kind"] == "issue" and "[closed]" in g["title"]
       and "maintainer comment" in g["text"] and "Fixed by commit abc" in g["text"], g and g["text"])
    log.clear()
    k = S.read("https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=abcdef123456")
    ok("git.kernel.org commit: the whole patch, fetched with an honest tool name (kernel.org's bot wall)",
       k and k["kind"] == "patch" and "case 0x62" in k["text"] and "accept rev 0x62" in k["title"]
       and log and log[0][1] == S.KERNEL_UA, (k, log))
    b = S.read("https://bugzilla.kernel.org/show_bug.cgi?id=99")
    ok("kernel bugzilla: status + every comment", b and "RESOLVED CODE_FIX" in b["title"] and "quirk added" in b["text"])
    ok("official commits are told apart from community ones",
       S.official_commit("https://github.com/torvalds/linux/commit/abc") and
       S.official_commit("https://lore.kernel.org/linux-sound/x@y/") and
       not S.official_commit("https://github.com/someone/acp6x-dkms/commit/abc"))
    S._s.get = real_get

    # ── scraper: forum answers in "comment" blocks survive ──
    html = ("<html><body><nav>menu</nav><main><h1>Q</h1><p>My microphone does not work at all on this laptop.</p>"
            "<div class='comment-body answer'><p>Accepted fix: blacklist snd_rpl_pci_acp6x and load the yc driver; "
            "this worked for me on the OMEN 16 after a reboot, with the internal microphone showing up in settings.</p></div>"
            "<div class='cookie-banner'>We use cookies</div></main></body></html>")
    _, text = W._bs4_extract(html)
    ok("scraper: an answer in a 'comment' block is kept, the cookie banner dropped",
       "blacklist snd_rpl_pci_acp6x" in text and "We use cookies" not in text, text)

    # ── passages: the relevant part of a long page ──
    filler = "\n\n".join(f"Paragraph {i} about unrelated laptop keyboards and screen brightness settings." for i in range(120))
    page = ("### question · by a\nMy built-in mic is dead.\n\n" + filler +
            "\n\n### answer · ACCEPTED · score 12 · by b\nThe coprocessor 1022:15e2 rev 0x62 needs snd_pci_acp6x. Run:\n\n"
            "```\nsudo modprobe snd_pci_acp6x\n```\n\n" + filler)
    terms = R.query_terms("snd_pci_acp6x 1022:15e2 rev 0x62 microphone")
    psg = R.passages(page, terms, 1500)
    ok("passages: the accepted answer and its command from the middle of a long page, not the first N characters",
       "1022:15e2 rev 0x62" in psg and "sudo modprobe snd_pci_acp6x" in psg and "ACCEPTED" in psg and len(psg) < 2000
       and "My built-in mic is dead" in psg, psg[:600])

    # ── applicability ──
    same = D.applicability("HP OMEN board 8E35, Audio Coprocessor 1022:15e2 (rev 62) on snd_rpl_pci_acp6x", MACHINE)
    other = D.applicability("ASoC: amd: yc: Add DMI quirk for HP 255R G10 (board 8D22)", MACHINE)
    loose = D.applicability("lspci: Ethernet controller (rev 62) and keyboard", MACHINE)
    ok("applicability: same device/revision/board named; another board flagged; a revision alone means nothing",
       {"device 1022:15e2", "revision 0x62", "board 8E35"} <= set(same["matched"]) and other["other_hardware"]
       and not loose["matched"], (same, other, loose))

    # ── multi-hop research with fakes ──
    PAGES = {
        "https://askubuntu.com/questions/1/acp": {"title": "Internal mic on ACP rev 62", "kind": "qa", "text":
            "### answer · ACCEPTED · score 9\nOn the HP OMEN board 8E35 the coprocessor 1022:15e2 rev 62 is taken by "
            "snd_rpl_pci_acp6x, which has no microphone support. The Yellow Carp driver snd_pci_acp6x rejects revision "
            "0x62. See https://github.com/torvalds/linux/commit/abc123 for the quirk.",
            "links": ["https://github.com/torvalds/linux/commit/abc123", "https://askubuntu.com/users/5/x"]},
        "https://forum.example.org/t/9": {"title": "Same here", "kind": "forum", "text":
            "### reply\nOn my board 8E35 laptop the snd_rpl_pci_acp6x driver has no microphone support either.", "links": []},
        "https://github.com/torvalds/linux/commit/abc123": {"title": "ASoC: amd: yc: accept revision 0x62", "kind": "patch",
            "text": "Subject: ASoC: amd: yc: accept revision 0x62\nThe revision 0x62 parts carry a DMIC; this is "
                    "fixed in v7.3 and later.\n+\tcase 0x62:", "links": []},
    }
    searched, read_batches = [], []

    def search_fn(q, k=10, kind="general", context=""):
        searched.append(q)
        if len(searched) == 1:
            return {"results": [{"url": "https://askubuntu.com/questions/1/acp", "title": "a", "snippet": "rev 62", "engine": "x"},
                                {"url": "https://forum.example.org/t/9", "title": "b", "snippet": "", "engine": "x"}],
                    "engines": {"x": 2}}
        return {"results": [], "engines": {"x": 0}}

    def read_fn(urls):
        read_batches.append(list(urls))
        return [{"url": u, **PAGES[u], "full": PAGES[u]["text"]} for u in urls if u in PAGES]

    def llm(system, user):
        out = []
        if "Internal mic on ACP rev 62" in user:
            out += [{"page": "P1", "type": "cause", "claim": "snd_rpl_pci_acp6x has no microphone support",
                     "quote": "is taken by snd_rpl_pci_acp6x, which has no microphone support", "follow":
                     ["https://github.com/torvalds/linux/commit/abc123", "https://evil.example/not-on-page"]},
                    {"page": "P1", "type": "fix", "claim": "Install the proprietary HP audio stack 9.9",
                     "quote": "download the HP audio stack version 9.9 for Linux", "fix": "hp-audio 9.9"}]
        if "Same here" in user:
            out.append({"page": "P2", "type": "cause", "claim": "snd_rpl_pci_acp6x has no microphone support",
                        "quote": "the snd_rpl_pci_acp6x driver has no microphone support either"})
        if "accept revision 0x62" in user:
            out.append({"page": "P1", "type": "fix", "claim": "The official commit makes the Yellow Carp driver accept revision 0x62",
                        "fix": "ASoC: amd: yc: accept revision 0x62", "quote": "ASoC: amd: yc: accept revision 0x62"})
        return {"findings": out, "new_queries": ["acp6x revision 0x62 DMIC"]}

    res = D.investigate("built-in microphone missing", machine=MACHINE, budget="deep", llm=llm, search_fn=search_fn,
                        read_fn=read_fn, save=False, queries=["Audio Coprocessor 1022:15e2 rev 62"])
    claims = [L["claim"] for L in res["leads"]]
    ok("multi-hop: the commit linked from an answer is read in the next hop", len(read_batches) >= 2
       and "https://github.com/torvalds/linux/commit/abc123" in read_batches[1], read_batches)
    ok("multi-hop: the model's follow-up searches are run", "acp6x revision 0x62 DMIC" in searched, searched)
    ok("a link the page doesn't contain isn't followed", not any("evil.example" in u for b in read_batches for u in b))
    ok("an invented finding (quote not in the page) is dropped", not any("HP audio stack" in c for c in claims), claims)
    cause = next((L for L in res["leads"] if "no microphone support" in L["claim"]), None)
    ok("the same finding from two sites becomes one lead with 2 independent domains",
       cause and cause["domains"] == 2 and len(cause["sources"]) == 2, cause)
    off = next((L for L in res["leads"] if L.get("official")), None)
    ok("the official commit is marked, with 'fixed in' newer than this kernel", off and off["newer_kernel"] == ["7.3"], off)
    ok("leads name this machine's facts and are ranked", cause and "board 8E35" in cause["matched"]
       and res["leads"][0]["score"] >= res["leads"][-1]["score"])
    ok("patches are handed on for the fix stage", any(p["official"] and "case 0x62" in p["text"] for p in res["patches"]))
    ok("the ledger text is compact and cites sources", "OFFICIAL kernel commit" in res["text"] and "https://" in res["text"]
       and len(res["text"]) < 5000, res["text"])

    n = sum(1 for _, c in results if c)
    print(f"\n{n}/{len(results)} passed  (scratch: {SCRATCH})")
    sys.exit(0 if n == len(results) else 1)


if __name__ == "__main__":
    main()
