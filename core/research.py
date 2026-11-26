"""
DEMASCAS — core/research.py
The ONE place that searches and reads the web. Voice search, how-to lookups, the troubleshooter, the
kernel/driver work and the specialists all call it — nothing else talks to a search engine.

  search(query, kind)        engines in parallel — Google in your Brave (with its AI Overview), Google CSE when a
                             key exists, DuckDuckGo → Bing — merged, de-duplicated and ranked (consensus across
                             engines, authoritative sources per kind, exact error/module terms, freshness)
  read(urls)                 the pages' main text (actuators/web_scraper.py: concurrent, cached, browser for JS)
  answer(question, depth)    search → read → an answer where EVERY sentence cites a source and quotes it; code
                             checks each quote is really in that source and drops sentences that aren't
                             supported. Two independent sources = confirmed. Quick = the everyday model; deep =
                             the big model through the slot.
  for_error(error, context)  exact-error research for the Doctor and kernel work: bug trackers, mailing lists,
                             forums; pulls out the commands / kernel parameters / module options / patches people
                             report — as untrusted suggestions for the policy table and validators to judge
                             (deep=True: the multi-hop research of core/research_deep.py)
  passages(text, terms)      the parts of a long page that matter for a question (BM25 + accepted answers, code,
                             exact phrases) — used instead of "the first N characters" everywhere a page is read
Direct sources next to the web search engines: StackExchange, GitHub issues + official kernel commits, lore.kernel.org,
kernel bugzilla (each through its own API); pages are read by actuators/site_readers.py (every answer and comment).
Offline, answers come from the rescue kit's saved docs and say so.
"""

from __future__ import annotations

import glob
import json
import os
import re
import socket
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime
from urllib.parse import urlparse

KINDS = ("general", "error", "docs", "news", "hardware")
SEARCH_TIMEOUT = 12.0
GRACE = 1.5            # once one engine has a full answer, the others get this long to add to it
ENOUGH = 5
CACHE_TTL_H = {"general": 24, "news": 2, "docs": 24 * 30, "error": 24 * 7, "hardware": 24 * 7}

# authority per kind (domain suffix → boost); content farms pushed down everywhere
AUTHORITY = {
    "error": {"kernel.org": 3, "lore.kernel.org": 4, "bugzilla.kernel.org": 4, "launchpad.net": 3, "askubuntu.com": 3,
              "wiki.archlinux.org": 4, "bbs.archlinux.org": 3, "github.com": 3, "gitlab.freedesktop.org": 4,
              "unix.stackexchange.com": 3, "superuser.com": 2, "discourse.ubuntu.com": 3, "bugs.launchpad.net": 4,
              "forums.developer.nvidia.com": 3, "patchwork.kernel.org": 4},
    "hardware": {"kernel.org": 3, "lore.kernel.org": 4, "patchwork.kernel.org": 4, "git.kernel.org": 4,
                 "bugzilla.kernel.org": 4, "github.com": 3, "wiki.archlinux.org": 4, "bbs.archlinux.org": 3,
                 "askubuntu.com": 3, "unix.stackexchange.com": 3, "bugs.launchpad.net": 3, "linux-hardware.org": 3,
                 "gitlab.freedesktop.org": 4, "discourse.ubuntu.com": 3, "forum.manjaro.org": 2,
                 "community.frame.work": 2, "reddit.com": 1},
    "docs": {"wiki.archlinux.org": 4, "help.ubuntu.com": 3, "docs.kernel.org": 4, "kernel.org": 3, "man7.org": 3,
             "freedesktop.org": 3, "gnome.org": 2, "docs.python.org": 3, "developer.mozilla.org": 3, "github.com": 2},
    "general": {"wikipedia.org": 2, "britannica.com": 2, "gov": 2, "edu": 1, "reuters.com": 2, "apnews.com": 2,
                "bbc.co.uk": 1, "bbc.com": 1, "who.int": 2, "nasa.gov": 2},
    "news": {"reuters.com": 3, "apnews.com": 3, "bbc.com": 2, "bbc.co.uk": 2, "theguardian.com": 2,
             "thehindu.com": 2, "indianexpress.com": 2, "ndtv.com": 1, "aljazeera.com": 2},
}
FARMS = re.compile(r"(pinterest|quora|facebook|instagram|tiktok|answers\.com|ehow|wikihow|softonic|"
                   r"techjunkie|linuxhint|geeksforgeeks)\.", re.I)
_SKIP = re.compile(r"(youtube\.com|youtu\.be|\.pdf$|/video/)", re.I)


# ══════════════════════════════════════════════════════════════════════
# Engines
# ══════════════════════════════════════════════════════════════════════

def _config() -> dict:
    try:
        from core.utils import data_dir
        cfg = json.load(open(os.path.join(data_dir(), "config.json")))
    except (OSError, ValueError):
        cfg = {}
    cfg.setdefault("google_api_key", os.environ.get("GOOGLE_API_KEY", ""))
    cfg.setdefault("google_cse_id", os.environ.get("GOOGLE_CSE_ID", ""))
    return cfg


def _browser_available() -> bool:
    if os.environ.get("DEMASCAS_NO_UI") == "1" or os.environ.get("DEMASCAS_SEARCH_BROWSER") == "0":
        return False
    try:
        import requests
        from actuators import browser_linux as br
        return br._mode is not None or requests.get(f"{br._CDP_URL}/json/version", timeout=1).ok
    except Exception:
        return False


def engine_google_browser(query: str, n: int = 8) -> dict:
    from actuators import browser_linux as br
    g = br.browser_google_search(query, max_results=n)
    if not g.get("success"):
        return {"results": [], "ai_overview": "", "error": g.get("message", "")}
    return {"results": g.get("results") or [], "ai_overview": g.get("ai_overview") or ""}


def engine_google_cse(query: str, n: int = 8) -> dict:
    cfg = _config()
    if not (cfg.get("google_api_key") and cfg.get("google_cse_id")):
        return {"results": [], "ai_overview": "", "error": "no key"}
    import requests
    r = requests.get("https://www.googleapis.com/customsearch/v1",
                     params={"key": cfg["google_api_key"], "cx": cfg["google_cse_id"], "q": query, "num": min(n, 10)},
                     timeout=10)
    r.raise_for_status()
    return {"results": [{"title": i.get("title", ""), "url": i.get("link", ""), "snippet": i.get("snippet", "")}
                        for i in r.json().get("items", [])], "ai_overview": ""}


def engine_ddg(query: str, n: int = 8, news: bool = False) -> dict:
    from ddgs import DDGS
    raw, err = [], ""
    for backend in ("auto", "bing"):     # ddgs' engines fail intermittently ("No results found")
        try:
            with DDGS() as d:
                raw = list(d.news(query, max_results=n) if news else d.text(query, max_results=n, backend=backend))
            if raw:
                break
        except Exception as e:
            err = str(e)[:120]
        if news:
            break
    return {"results": [{"title": r.get("title", ""), "url": r.get("href") or r.get("url") or r.get("link", ""),
                         "snippet": r.get("body") or r.get("snippet", ""), "date": r.get("date", "")} for r in raw],
            "ai_overview": "", "error": "" if raw else err}


# ── direct sources: the places fixes are written down, searched through their own APIs (no browser needed) ──

_KW_STOP = set("the a an and or of in on for to with is are was not no my it this that how why what when does do "
               "doesn't don't can't cannot linux ubuntu error working work".split())


def keywords(query: str, n: int = 6, plain: bool = False) -> str:
    """The distinctive words of a query (module names, ids, models first; bare numbers last) — API searches match
    ALL words, so fewer and sharper is better. plain: no field syntax (lore/bugzilla read 'a:b' as a field)."""
    words = [w.strip('"').strip(".,") for w in re.findall(r'[\w.:+-]+', query)]
    if plain:
        words = [p for w in words for p in w.split(":")]
    words = [w for w in dict.fromkeys(words) if w.lower() not in _KW_STOP and len(w) > 1 and not w.startswith("site")]

    def rank(w: str) -> int:
        if re.search(r"[a-z]", w, re.I) and re.search(r"\d", w) or "_" in w:
            return 0                                   # acp6x, snd_pci_acp6x, 8E35, rtw89
        if ":" in w:
            return 1                                   # 1022:15e2
        if w[:1].isupper() or w.isupper():
            return 2                                   # AMD, OMEN, DMIC
        if w.isdigit():
            return 4
        return 3
    words.sort(key=rank)
    return " ".join(words[:n])


def _narrowing(query: str, fn, sizes=(5, 3, 2), plain: bool = False) -> list:
    """Run an all-words API search with fewer words until something comes back."""
    for k in sizes:
        res = fn(keywords(query, k, plain))
        if res:
            return res
    return []


def _get_json(url: str, **kw):
    from actuators.site_readers import _json
    return _json(url, **kw)


def engine_stackexchange(query: str, n: int = 8) -> dict:
    from actuators.site_readers import _se_params, se_blocked
    if se_blocked():
        return {"results": [], "ai_overview": "", "error": "StackExchange API paused (daily limit)"}
    out, err = [], ""
    from urllib.parse import quote_plus
    import html as _h
    for site in ("askubuntu", "unix"):
        try:
            items = _narrowing(query, lambda kw: _get_json(
                f"https://api.stackexchange.com/2.3/search/advanced?order=desc&sort=relevance&q={quote_plus(kw)}"
                f"&pagesize={n}&{_se_params(site).replace('&filter=withbody', '')}").get("items"), sizes=(4, 2))
            out += [{"title": _h.unescape(i.get("title", "")), "url": i.get("link", ""),
                     "snippet": f"{i.get('answer_count', 0)} answers, score {i.get('score', 0)}"
                                + (", answered" if i.get("is_answered") else "")} for i in items]
        except Exception as e:
            err = str(e)[:80]
    return {"results": out, "ai_overview": "", "error": "" if out else err}


def engine_github(query: str, n: int = 8) -> dict:
    """GitHub issues/PRs everywhere + commits in the official kernel tree (torvalds/linux)."""
    from urllib.parse import quote_plus
    out, err = [], ""
    try:
        items = _narrowing(query, lambda kw: _get_json(
            f"https://api.github.com/search/issues?q={quote_plus(kw)}&per_page={n}").get("items"), sizes=(5, 3))
        out += [{"title": i.get("title", ""), "url": i.get("html_url", ""),
                 "snippet": f"{i.get('state', '')} · {i.get('comments', 0)} comments · {(i.get('body') or '')[:200]}"}
                for i in items]
    except Exception as e:
        err = str(e)[:80]
    try:
        items = _narrowing(query, lambda kw: _get_json(
            f"https://api.github.com/search/commits?q=repo:torvalds/linux+{quote_plus(kw)}&per_page={n}").get("items"),
            sizes=(4, 2), plain=True)
        out += [{"title": i["commit"]["message"].splitlines()[0], "url": i.get("html_url", ""),
                 "snippet": "official kernel commit · " + i["commit"]["message"][:300].replace("\n", " ")}
                for i in items]
    except Exception as e:
        err = err or str(e)[:80]
    return {"results": out, "ai_overview": "", "error": "" if out else err}


def engine_lore(query: str, n: int = 8) -> dict:
    """lore.kernel.org — every kernel mailing list (patches, reviews, regressions, "applied, thanks")."""
    from urllib.parse import quote_plus
    from actuators.site_readers import _get
    import html as _h
    entries = _narrowing(query, lambda kw: re.findall(r"<entry>(.*?)</entry>", _get(
        f"https://lore.kernel.org/all/?q={quote_plus(kw)}&x=A").text, re.S), plain=True)
    out = []
    for e in entries[:n]:
        t = re.search(r"<title>(.*?)</title>", e, re.S)
        link = re.search(r'<link href="([^"]+)"', e)
        when = re.search(r"<updated>([^<]+)</updated>", e)
        if t and link and not re.match(r"(Re: )?Linux \d+\.\d+(\.\d+)?(-rc\d+)?$", _h.unescape(t.group(1)).strip()):
            out.append({"title": _h.unescape(t.group(1)).strip(), "url": link.group(1),
                        "snippet": f"kernel mailing list · {when.group(1)[:10] if when else ''}"})
    return {"results": out, "ai_overview": ""}


def engine_bugzilla(query: str, n: int = 8) -> dict:
    from urllib.parse import quote_plus
    bugs = _narrowing(query, lambda kw: _get_json(
        f"https://bugzilla.kernel.org/rest/bug?quicksearch={quote_plus(kw)}&limit={n}"
        f"&include_fields=id,summary,status,resolution,last_change_time").get("bugs"), sizes=(4, 3, 2), plain=True)
    return {"results": [{"title": b.get("summary", ""), "url": f"https://bugzilla.kernel.org/show_bug.cgi?id={b['id']}",
                         "snippet": f"kernel bug · {b.get('status', '')} {b.get('resolution', '')} · "
                                    f"{str(b.get('last_change_time', ''))[:10]}"} for b in bugs or []],
            "ai_overview": ""}


DIRECT = {"stackexchange": engine_stackexchange, "github": engine_github, "lore": engine_lore,
          "bugzilla": engine_bugzilla}
ONE_QUERY = {"google", "stackexchange", "github", "lore", "bugzilla"}   # rate-limited: the main query only


def engines(kind: str = "general") -> list[tuple[str, object]]:
    out = []
    if _browser_available():
        out.append(("google", engine_google_browser))
    cfg = _config()
    if cfg.get("google_api_key") and cfg.get("google_cse_id"):
        out.append(("google-cse", engine_google_cse))
    out.append(("duckduckgo", (lambda q, n=8: engine_ddg(q, n, news=True)) if kind == "news" else engine_ddg))
    if kind in ("error", "hardware"):
        out += list(DIRECT.items())
    return out


def online(timeout: float = 1.5) -> bool:
    try:
        socket.create_connection(("1.1.1.1", 53), timeout=timeout).close()
        return True
    except OSError:
        return False


# ══════════════════════════════════════════════════════════════════════
# Queries
# ══════════════════════════════════════════════════════════════════════

def sanitize(text: str) -> str:
    """A query that says what went wrong but nothing about who you are (paths, user, IPs, MACs, long ids)."""
    home, user = os.path.expanduser("~"), os.environ.get("USER", "")
    q = text.replace(home, "~")
    if user and len(user) > 2:
        q = re.sub(re.escape(user), "user", q, flags=re.I)
    q = re.sub(r"\b([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}\b", "", q)
    q = re.sub(r"\b\d{1,3}(\.\d{1,3}){3}\b", "", q)
    q = re.sub(r"(~|/home)/\S+", "", q)
    q = re.sub(r"\b0x[0-9a-fA-F]+\b|\b\d{5,}\b", "", q)
    q = re.sub(r"[\"'`<>{}\[\]]", " ", q)
    return re.sub(r"\s+", " ", q).strip()[:160]


def platform_terms() -> str:
    """'Ubuntu 26.04 kernel 7.0' — added to OS/error queries so answers fit this system."""
    distro = ""
    try:
        for line in open("/etc/os-release"):
            if line.startswith("PRETTY_NAME="):
                distro = re.sub(r"\s+LTS\b|\(.*\)", "", line.split("=", 1)[1].strip().strip('"')).strip()
    except OSError:
        pass
    k = ".".join(os.uname().release.split(".")[:2])
    return f"{distro} kernel {k}".strip()


def queries(text: str, kind: str = "general", context: str = "") -> list[str]:
    """2–3 variants: the question as asked, an exact-phrase version (errors), and one with platform terms."""
    text = text.strip()
    if kind == "error":
        err = sanitize(text)
        core_msg = re.sub(r"^\S+:\s*", "", err)    # drop the "kernel:" / "bluetoothd[12]:" prefix
        out = [f'"{core_msg[:110]}"', f"{core_msg[:120]} {platform_terms()}"]
        if context:
            out.append(f"{sanitize(context)[:60]} {core_msg[:80]}")
        return list(dict.fromkeys(q for q in out if q.strip('" ')))
    if kind == "hardware":
        out = [text, f"{text} site:github.com OR site:lore.kernel.org OR site:bugzilla.kernel.org"]
        if context:
            out.append(f"{sanitize(context)[:80]} {text[:80]}")
        return list(dict.fromkeys(out))
    out = [text]
    if kind == "docs" or re.search(r"\b(ubuntu|linux|gnome|kernel|driver|terminal|install|command|sudo|apt)\b", text, re.I):
        out.append(f"{text} {platform_terms()}")
    return list(dict.fromkeys(out))


# ══════════════════════════════════════════════════════════════════════
# Search: parallel engines, merged and ranked
# ══════════════════════════════════════════════════════════════════════

def _domain(url: str) -> str:
    try:
        return urlparse(url).netloc.lower().removeprefix("www.")
    except ValueError:
        return ""


def _norm_url(url: str) -> str:
    u = urlparse(url)
    return f"{u.netloc.lower().removeprefix('www.')}{u.path.rstrip('/')}"


def authority(domain: str, kind: str) -> float:
    best = 0
    for suffix, boost in AUTHORITY.get(kind, {}).items():
        if domain == suffix or domain.endswith("." + suffix) or (suffix in ("gov", "edu") and domain.endswith("." + suffix)):
            best = max(best, boost)
    return best - (3 if FARMS.search(domain + ".") else 0)


def rank(hits: list[dict], kind: str, terms: list[str] = (), k: int = 8) -> list[dict]:
    """hits: [{title, url, snippet, engine, pos}] from all engines/queries → merged, scored, ≤2 per domain."""
    merged: dict[str, dict] = {}
    for h in hits:
        if not h.get("url") or _SKIP.search(h["url"]):
            continue
        key = _norm_url(h["url"])
        m = merged.setdefault(key, {**h, "engines": set(), "score": 0.0})
        m["engines"].add(h["engine"])
        m["score"] += 1.0 / (1 + h.get("pos", 0))          # each engine/query that found it adds weight
        if len(h.get("snippet", "")) > len(m.get("snippet", "")):
            m["snippet"] = h["snippet"]
    terms = [t.lower() for t in terms if len(t) >= 4]
    for m in merged.values():
        dom = _domain(m["url"])
        m["domain"] = dom
        m["score"] += 0.6 * authority(dom, kind)
        text = (m.get("title", "") + " " + m.get("snippet", "")).lower()
        m["score"] += 0.4 * sum(t in text for t in terms)
        if kind == "news" and m.get("date"):
            m["score"] += 0.5
        m["engines"] = sorted(m["engines"])
    out, per = [], {}
    for m in sorted(merged.values(), key=lambda x: -x["score"]):
        if per.get(m["domain"], 0) >= 2:
            continue
        per[m["domain"]] = per.get(m["domain"], 0) + 1
        out.append(m)
        if len(out) >= k:
            break
    return out


def search(query: str, k: int = 8, kind: str = "general", context: str = "", engine_list=None,
           timeout: float = SEARCH_TIMEOUT) -> dict:
    """{results: [...ranked], ai_overview, engines: {name: n|error}, queries, offline}."""
    kind = kind if kind in KINDS else "general"
    qs = queries(query, kind, context)
    engine_list = engine_list if engine_list is not None else engines(kind)
    hits, overview, status = [], "", {}
    jobs = []
    ex = ThreadPoolExecutor(max_workers=6)
    try:
        for name, fn in engine_list:
            # the browser engine is one tab at a time: only the main query; the APIs get every variant
            for q in (qs[:1] if name in ONE_QUERY else qs):
                jobs.append((name, q, ex.submit(fn, q, k)))
        t0, pending, done = time.time(), {j[2] for j in jobs}, set()
        deadline = t0 + timeout
        while pending and time.time() < deadline:
            fin, pending = wait(pending, timeout=deadline - time.time(), return_when=FIRST_COMPLETED)
            done |= fin
            full = any(not f.exception() and len((f.result() or {}).get("results") or []) >= ENOUGH for f in fin)
            if full:   # the fastest engine answered well: the rest get a short grace, not the full timeout
                deadline = min(deadline, time.time() + GRACE)
    finally:
        ex.shutdown(wait=False, cancel_futures=True)   # a slow engine doesn't hold up the answer
    for name, q, fut in jobs:
        if fut not in done:
            status.setdefault(name, "timed out")
            continue
        try:
            r = fut.result()
        except Exception as e:
            status.setdefault(name, f"failed: {str(e)[:80]}")
            continue
        for pos, h in enumerate(r.get("results") or []):
            hits.append({**h, "engine": name, "pos": pos})
        if r.get("ai_overview") and not overview:
            overview = r["ai_overview"]
        status[name] = len(r.get("results") or []) if not r.get("error") else (status.get(name) or r["error"][:80])
    terms = re.findall(r"[A-Za-z0-9_][\w.:-]{3,}", query) if kind in ("error", "hardware") else []
    ranked = rank(hits, kind, terms, k)
    return {"results": ranked, "ai_overview": overview, "engines": status, "queries": qs,
            "offline": not ranked and not overview and not online()}


def read(urls: list[str], max_chars: int = 4000, render: bool = True, query: str = "") -> list[dict]:
    """Pages (render=False skips the browser for JS-only pages — quick answers don't wait for it). With `query`,
    each page's text is the passages most relevant to it (≤ max_chars) instead of its first max_chars, and
    `full` keeps the whole text for checking quotes."""
    from actuators.web_scraper import fetch_pages
    terms = query_terms(query) if query else []
    pages = [p for p in fetch_pages(urls, max_chars=max_chars, render_js=render, terms=terms, full=bool(query))
             if p["ok"] and p["text"]]
    if query:
        for p in pages:
            p["full"] = p["text"]
            p["text"] = passages(p["full"], terms, max_chars, exact=exact_phrases(query))
    return pages


# ══════════════════════════════════════════════════════════════════════
# Passages: the parts of a page that matter for THIS question
# ══════════════════════════════════════════════════════════════════════

_HEX_ID = re.compile(r"\b(?:0x)?[0-9a-f]{4}:[0-9a-f]{4}\b|\b0x[0-9a-f]{2,8}\b", re.I)


def query_terms(query: str) -> list[str]:
    """Words worth matching: ids, module names, models and the content words of the question."""
    words = re.findall(r"[A-Za-z0-9][\w.:+-]*[A-Za-z0-9]|\d", query or "")
    out = []
    for w in words:
        lw = w.lower()
        if lw in STOP or lw in _KW_STOP or len(lw) < 2:
            continue
        out.append(lw)
        if ":" in lw and _HEX_ID.fullmatch(lw):        # 1022:15e2 → also 15e2
            out.append(lw.split(":")[1])
        if lw.startswith("0x"):                         # 0x62 → also "rev 62"-style mentions
            out.append(lw[2:])
        if "_" in lw or "-" in lw:                      # snd_pci_acp6x ≡ snd-pci-acp6x
            out.append(lw.replace("_", "-") if "_" in lw else lw.replace("-", "_"))
    return list(dict.fromkeys(out))


def exact_phrases(query: str) -> list[str]:
    return [q.lower() for q in re.findall(r'"([^"]{8,})"', query or "")]


def split_units(text: str, max_unit: int = 1200) -> list[tuple[str, str]]:
    """[(post header, unit)] — code blocks kept whole (up to a limit), paragraphs, long ones cut at lines."""
    units, header = [], ""
    for block in re.split(r"(```.*?```)", text or "", flags=re.S):
        if block.startswith("```"):
            units.append((header, block[:4000]))
            continue
        for para in re.split(r"\n\s*\n", block):
            para = para.strip()
            if not para:
                continue
            if para.startswith("### "):
                header, _, para = para.partition("\n")
                header = header[4:]
                para = para.strip()
                if not para:
                    continue
            while len(para) > max_unit:
                cut = para.rfind("\n", 0, max_unit)
                cut = cut if cut > max_unit // 3 else max_unit
                units.append((header, para[:cut]))
                para = para[cut:].strip()
            units.append((header, para))
    return units


def passages(text: str, terms: list[str], budget: int = 4000, exact=()) -> str:
    """BM25 over the page's own units + bonuses (exact phrases, accepted/high-score answers, code with commands or
    diffs) → the best units, in page order, within `budget` characters. The page's opening is always kept."""
    import math
    units = split_units(text)
    if not units or sum(len(u) for _, u in units) <= budget:
        return text[:budget]
    terms = [t for t in terms if t]
    toks = [_words(u) for _, u in units]
    avg = sum(len(t) for t in toks) / len(toks) or 1
    df = {t: sum(1 for tk in toks if t in tk or any(t in w for w in tk if len(t) >= 4)) for t in terms}
    n = len(units)
    scores = []
    for i, ((head, u), tk) in enumerate(zip(units, toks)):
        sc, low = 0.0, u.lower()
        for t in terms:
            f = low.count(t)
            if not f:
                continue
            idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
            sc += idf * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * len(tk) / avg))
        sc += sum(3.0 for e in exact if e in " ".join(_words(u)) or e in low)
        if sc:
            if "ACCEPTED" in head:
                sc += 1.5
            m = re.search(r"score (\d+)", head)
            if m and int(m.group(1)) >= 5:
                sc += 0.5
            if u.startswith("```") or re.search(r"^(\$ |sudo |[+-]\s|diff --git|options |blacklist )", u, re.M):
                sc += 0.7
            if "maintainer" in head:
                sc += 0.5
        scores.append(sc)
    keep, used = {0}, len(units[0][1][:600])
    for i in sorted(range(n), key=lambda i: -scores[i]):
        if scores[i] <= 0 or used >= budget:
            break
        if i in keep:
            continue
        keep.add(i)
        used += len(units[i][1]) + len(units[i][0]) + 8
        if i + 1 < n and units[i][1].rstrip().endswith(":") and used < budget:   # "run this:" → keep the command
            keep.add(i + 1)
            used += len(units[i + 1][1])
    out, last, shown = [], -2, None
    for i in sorted(keep):
        head, u = units[i]
        if i != last + 1:
            out.append("…")
        if head and head != shown:
            out.append(f"### {head}")
            shown = head
        out.append(u[:600] if i == 0 and scores[0] <= 0 else u)
        last = i
    return "\n\n".join(out)[:budget + 400]


# ══════════════════════════════════════════════════════════════════════
# Grounded answers
# ══════════════════════════════════════════════════════════════════════

def _words(t: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (t or "").lower())


def quote_in(quote: str, source: str) -> bool:
    """The quote's words appear in order in the source (case, punctuation and spacing ignored)."""
    q = " ".join(_words(quote))
    return len(q) >= 12 and q in " ".join(_words(source))


STOP = set("the a an of in on at to for and or but is are was were be been it its this that with by from as "
           "which who what when where how than then there their they he she his her you your we our".split())


def key_facts(sentence: str) -> set[str]:
    """What a sentence must not invent: numbers, names (capitalised words), technical tokens."""
    words = [w.rstrip(".,;:") for w in re.findall(r"[A-Za-z0-9][\w./+-]*", sentence)]
    facts = {w.lower() for w in words if re.search(r"\d", w) or re.search(r"[_/.]\w", w)}
    facts |= {w.lower() for w in words if w[:1].isupper() and w.lower() not in STOP and len(w) > 1}
    return {f for f in facts if f}


def supported(sentence: str, quote: str, source: str) -> bool:
    """Does the source back this sentence? An exact quote does; otherwise (models paraphrase) every hard fact of
    the sentence must be in the source and most of the quote's content words must come from it."""
    if quote_in(quote, source):
        return True
    src = " " + " ".join(_words(source)) + " "
    facts = key_facts(sentence)
    if any(f" {' '.join(_words(f))} " not in src for f in facts):
        return False      # a number, name or term the source doesn't contain = invented
    qw = [w for w in _words(quote) if w not in STOP and len(w) > 2]
    if len(qw) < 3:
        return bool(facts)
    overlap = sum(f" {w} " in src for w in qw) / len(qw)
    return overlap >= (0.5 if facts else 0.8)   # facts checked → a paraphrase is fine; no facts → mostly verbatim


ANSWER_PROMPT = """Today is {today}. Answer the question using ONLY the numbered sources below.

QUESTION: {question}

{sources}

Rules:
- Each sentence states one fact and cites the source(s) it comes from, with a short quote (6-25 words, copied
  word for word as far as possible) from EACH cited source that supports it. Every number, name and term in your
  sentence must appear in a cited source — the code checking your answer deletes sentences that don't.
- If the sources don't answer the question, say so in one sentence with no citation and set "answered": false.
- If sources disagree, give both versions with their citations.
- Plain spoken English, at most {max_sentences} sentences. No URLs, no markdown.
Reply with JSON only:
{{"answered": true, "sentences": [{{"text": "...", "cites": [{{"n": 1, "quote": "..."}}]}}]}}"""


def _sources_block(pages: list[dict], overview: str, per: int) -> tuple[str, dict]:
    texts, parts = {}, []
    n = 1
    if overview:
        texts[n] = overview
        parts.append(f"[{n}] Google AI Overview (a summary, may be wrong)\n{overview[:per]}")
        n += 1
    for p in pages:
        texts[n] = p.get("full") or p["text"]     # quotes are checked against the whole page
        parts.append(f"[{n}] {p.get('title') or _domain(p['url'])} ({_domain(p['url'])})\n{p['text'][:per]}")
        n += 1
    return "\n\n".join(parts), texts


def check_answer(reply: dict, texts: dict, domains: dict) -> dict:
    """Keep only sentences whose quotes are really in the sources they cite."""
    kept, dropped = [], 0
    for s in (reply.get("sentences") or [])[:8]:
        if not isinstance(s, dict) or not str(s.get("text", "")).strip():
            continue
        good = [c for c in (s.get("cites") or []) if isinstance(c, dict) and isinstance(c.get("n"), int)
                and c["n"] in texts and supported(str(s["text"]), str(c.get("quote", "")), texts[c["n"]])]
        if not good:
            dropped += 1
            continue
        independent = {domains.get(c["n"], c["n"]) for c in good}
        kept.append({"text": str(s["text"]).strip(), "sources": sorted({c["n"] for c in good}),
                     "confirmed": len(independent) >= 2})
    return {"sentences": kept, "dropped": dropped, "answered": bool(reply.get("answered", True)) and bool(kept)}


def _llm(depth: str):
    """quick → the everyday model; deep → the big model through the slot (falls back to quick if it's busy)."""
    from core.llm import TEXT_MODEL, chat

    def quick(system, user):
        return chat(TEXT_MODEL, system, user, max_tokens=900, temperature=0.1, timeout=90, json_mode=True)
    if depth != "deep":
        return quick

    def deep(system, user):
        # The 9B, not the 35B: reading 5 sources and writing a cited answer doesn't need the biggest model, and the
        # 35B (load + 3000 thinking tokens) held the slot ~5 min for one plan step — every other request got "my
        # thinking model is busy". Shares a lease the caller already holds (a plan's brain).
        try:
            from core.specialists.slot import SLOT
            from core import task_brain
            shared = task_brain.shared_ask()
            if shared is not None:
                return shared(system, user, max_tokens=3000, temperature=0.1)
            if SLOT.busy():
                return quick(system, user)
            lease = SLOT.acquire("research", "mid", skill="research", timeout=5)
            lease.progress = f"researching: {_topic[0][:80]}" if _topic[0] else "researching"
            try:
                return lease.chat(system, user, think=1200, json_mode=True, max_tokens=3000, temperature=0.1)
            finally:
                lease.release()
        except Exception as e:
            print(f"[🔎 RESEARCH] deep model unavailable ({e}) — quick model")
            return quick(system, user)
    return deep


def answer(question: str, kind: str = "general", depth: str = "quick", llm=None, search_fn=None, read_fn=None,
           use_cache: bool = True) -> dict:
    """{text, sentences, sources:[{n,title,url}], confirmed, answered, engines, seconds, cached}."""
    t0 = time.time()
    if use_cache:
        hit = cache_get(question, kind)
        if hit:
            hit["cached"] = True
            return hit
    found = (search_fn or search)(question, k=8, kind=kind)
    if found.get("offline"):
        return offline_answer(question) | {"seconds": round(time.time() - t0, 1)}
    deep = depth == "deep"
    n_pages = 5 if deep else (2 if found["ai_overview"] else 3)
    urls = [r["url"] for r in found["results"][:n_pages + 2]]
    pages = (read_fn(urls, max_chars=6000 if deep else 3000) if read_fn else
             read(urls, max_chars=5000 if deep else 1800, render=deep, query=question))[:n_pages]
    if not pages and not found["ai_overview"]:
        return {"text": f"I searched but couldn't read any page about that.", "answered": False, "sentences": [],
                "sources": [], "confirmed": False, "engines": found["engines"], "seconds": round(time.time() - t0, 1)}
    block, texts = _sources_block(pages, found["ai_overview"], 5000 if deep else 1800)
    srcs = ([{"n": 1, "title": "Google AI Overview", "url": "google"}] if found["ai_overview"] else []) + \
        [{"n": i + (2 if found["ai_overview"] else 1), "title": p.get("title") or _domain(p["url"]), "url": p["url"]}
         for i, p in enumerate(pages)]
    domains = {s["n"]: _domain(s["url"]) or s["url"] for s in srcs}
    from core.llm import json_from
    call = llm or _llm(depth)
    prompt = ANSWER_PROMPT.format(today=datetime.now().strftime("%d %B %Y"), question=question, sources=block,
                                  max_sentences=6 if depth == "deep" else 3)
    try:
        reply = json_from(call("You answer questions from sources, precisely and honestly. JSON only.", prompt)) or {}
    except Exception as e:
        reply = {}
        print(f"[🔎 RESEARCH] answer model failed: {e}")
    checked = check_answer(reply, texts, domains)
    if not checked["answered"]:
        top = found["results"][:3]
        text = ("I couldn't find a clear answer I could check. The most relevant pages: " +
                "; ".join(f"{r['title'][:70]} ({r['domain']})" for r in top) + ".") if top else \
            "I couldn't find an answer."
    else:
        text = " ".join(s["text"] for s in checked["sentences"])
        used = sorted({n for s in checked["sentences"] for n in s["sources"]})
        names = [domains[n] if domains[n] != "google" else "Google's summary" for n in used]
        text += f" (Sources: {', '.join(dict.fromkeys(names))}.)"
    out = {"text": text, "sentences": checked["sentences"], "dropped": checked["dropped"],
           "sources": [s for s in srcs if any(s["n"] in x["sources"] for x in checked["sentences"])] or srcs,
           "confirmed": bool(checked["sentences"]) and all(s["confirmed"] for s in checked["sentences"]),
           "answered": checked["answered"], "engines": found["engines"], "seconds": round(time.time() - t0, 1),
           "cached": False}
    if checked["answered"] and use_cache:
        cache_put(question, kind, out)
    return out


# ══════════════════════════════════════════════════════════════════════
# For the Doctor and kernel work
# ══════════════════════════════════════════════════════════════════════

CMD_LINE = re.compile(r"^\s*(?:\$\s*|#\s*)?((?:sudo\s+)?(?:gsettings|dconf|apt|apt-get|flatpak|snap|systemctl|nmcli|"
                      r"xdg-\w+|gnome-extensions|timedatectl|hostnamectl|localectl|pactl|wpctl|modprobe|rmmod|"
                      r"bluetoothctl|ufw|update-alternatives|xrandr|gnome-\w+|dkms|update-grub|update-initramfs|"
                      r"echo\s.+\|\s*(?:sudo\s+)?tee|sysctl|rfkill|iw|ethtool|fwupdmgr|mokutil)\s[^\n`]{2,200})$", re.M)
KERNEL_PARAM = re.compile(r"(?<![\w=.-])((?:[a-z][a-z0-9_]*\.)?[a-z][a-z0-9_]{2,40}=[A-Za-z0-9_.,:-]{0,29}[A-Za-z0-9_])(?![\w=])")
MODPROBE_OPT = re.compile(r"\boptions\s+([a-z0-9_]+)\s+((?:[a-z0-9_]+=[\w.,:-]+\s*)+)")
PATCH_URL = re.compile(r"https?://(?:lore\.kernel\.org|patchwork\.kernel\.org|git\.kernel\.org|github\.com/[^\s]+/commit|"
                       r"gitlab\.freedesktop\.org/[^\s]+/merge_requests)/\S+")


def commands_in(texts: list[str]) -> list[str]:
    """Shell commands quoted in web material (code blocks, AI Overview lines), first-seen order."""
    found = []
    for t in texts:
        for chunk in [t] + re.findall(r"`([^`\n]+)`", t or ""):
            for m in CMD_LINE.finditer(chunk or ""):
                c = m.group(1).strip()
                if c not in found:
                    found.append(c)
    return found[:10]


def suggestions_in(texts: list[str]) -> dict:
    joined = "\n".join(t or "" for t in texts)
    params = []
    for m in KERNEL_PARAM.finditer(joined):
        p = m.group(1)
        # kernel parameters look like module.param=value or known boot words; skip ordinary key=value prose
        if "." in p.split("=")[0] or re.match(r"(pcie_aspm|pci|acpi|iommu|amd_iommu|intel_iommu|nvme_core|mem_sleep_default|"
                                              r"nomodeset|nvidia-drm|snd_hda_intel|i915|amdgpu|usbcore|btusb|rtw89\w*)", p):
            if p not in params:
                params.append(p)
    return {"commands": commands_in(texts), "kernel_params": params[:8],
            "module_options": [f"options {m.group(1)} {m.group(2).strip()}" for m in MODPROBE_OPT.finditer(joined)][:6],
            "patches": list(dict.fromkeys(PATCH_URL.findall(joined)))[:5]}


def for_error(error_text: str, context: str = "", search_fn=None, read_fn=None, deep: bool = False, llm=None) -> dict:
    """{pages:[{url,title,text}], ai_overview, suggestions{commands,kernel_params,module_options,patches}, queries}.
    deep=True: multi-hop research (core/research_deep.py) — adds `leads` (checked, ranked findings) and `patches`."""
    if deep:
        from core import research_deep
        res = research_deep.investigate(sanitize(error_text), context=context, budget="deep", kind="error", llm=llm)
        return {"pages": [], "ai_overview": "", "suggestions": res["suggestions"], "queries": res["queries"],
                "engines": res["engines"], "offline": False, "leads": res["leads"], "patches": res["patches"],
                "text": res["text"]}
    found = (search_fn or search)(error_text, k=8, kind="error", context=context)
    pages = (read_fn or read)([r["url"] for r in found["results"][:6]], max_chars=4000, query=error_text)[:4] \
        if not read_fn else read_fn([r["url"] for r in found["results"][:6]], max_chars=4000)[:4]
    sug = suggestions_in([found["ai_overview"]] + [p["text"] for p in pages])
    return {"pages": pages, "ai_overview": found["ai_overview"], "suggestions": sug, "queries": found["queries"],
            "engines": found["engines"], "offline": found.get("offline", False)}


# ══════════════════════════════════════════════════════════════════════
# Cache + offline
# ══════════════════════════════════════════════════════════════════════

def _cache_dir() -> str:
    from core.utils import data_dir
    d = os.path.join(data_dir(), "research_cache")
    os.makedirs(d, exist_ok=True)
    return d


def _key(question: str, kind: str) -> str:
    import hashlib
    return hashlib.sha1(f"{kind}:{' '.join(_words(question))}".encode()).hexdigest()[:20]


def cache_get(question: str, kind: str) -> dict | None:
    p = os.path.join(_cache_dir(), _key(question, kind) + ".json")
    try:
        d = json.load(open(p))
    except (OSError, ValueError):
        return None
    if time.time() - d.get("at", 0) > CACHE_TTL_H.get(kind, 24) * 3600:
        return None
    return d["answer"]


def cache_put(question: str, kind: str, ans: dict) -> None:
    try:
        with open(os.path.join(_cache_dir(), _key(question, kind) + ".json"), "w") as f:
            json.dump({"at": time.time(), "question": question, "answer": ans}, f)
    except OSError:
        pass


def offline_answer(question: str, docs_dir: str | None = None) -> dict:
    """No internet: the best paragraphs from the rescue kit's saved docs."""
    from core.utils import data_dir
    docs_dir = docs_dir or os.path.join(data_dir(), "rescue", "docs")
    words = {w for w in _words(question) if len(w) > 3}
    best = []
    for path in glob.glob(os.path.join(docs_dir, "*.md")):
        text = open(path, errors="replace").read()
        for para in re.split(r"\n\s*\n", text):
            score = sum(w in para.lower() for w in words)
            if score:
                best.append((score, os.path.basename(path)[:-3].replace("_", " "), para.strip()[:500]))
    best.sort(key=lambda x: -x[0])
    if not best:
        return {"text": "I'm offline and my saved help pages don't cover that.", "answered": False, "sentences": [],
                "sources": [], "confirmed": False, "offline": True}
    top = best[:2]
    return {"text": "I'm offline, but my saved help pages say: " + " … ".join(p for _, _, p in top) +
                    f" (From: {', '.join(dict.fromkeys(t for _, t, _ in top))}.)",
            "answered": True, "sentences": [], "sources": [{"n": i + 1, "title": t, "url": "offline"} for i, (_, t, _) in
                                                           enumerate(top)], "confirmed": False, "offline": True}


# ══════════════════════════════════════════════════════════════════════
# Tool-facing wrappers (what the 4B and the voice paths call)
# ══════════════════════════════════════════════════════════════════════

def search_text(query: str, max_results: int = 5) -> str:
    """Ranked results as text (titles, URLs, snippets) — for callers that want links, not an answer."""
    found = search(query, k=max_results)
    if not found["results"]:
        return "[-] I'm offline right now." if found.get("offline") else f"[-] No search results found for '{query}'."
    lines = [f"Search results for '{query}':\n"]
    for i, r in enumerate(found["results"][:max_results], 1):
        lines += [f"{i}. {r.get('title', '')}", f"   URL: {r['url']}"] + ([f"   {r['snippet']}"] if r.get("snippet") else []) + [""]
    if found["ai_overview"]:
        lines.insert(1, f"Google's summary: {found['ai_overview'][:600]}\n")
    return "\n".join(lines).strip()


_topic = [""]               # what the deep model is researching (said by "what are you busy with")
_inflight: dict = {}        # question → (event, result holder): the same question asked again waits for the first
_inflight_lock = __import__("threading").Lock()


def research(question: str, depth: str = "deep") -> str:
    """'Research X thoroughly' — the deep answer, with sources. Asked again while it's still running (a caller that
    timed out and retried), it waits for the running one instead of starting a second."""
    import threading
    key = re.sub(r"\W+", " ", question.lower()).strip()
    with _inflight_lock:
        running = _inflight.get(key)
        if running is None:
            _inflight[key] = running = (threading.Event(), {})
            mine = True
        else:
            mine = False
    ev, holder = running
    if not mine:
        print(f"[🔎 RESEARCH] already researching that — waiting for it")
        ev.wait(timeout=600)
        return holder.get("text") or "I'm still researching that; ask me again in a minute."
    try:
        _topic[0] = question
        a = answer(question, depth=depth if depth in ("quick", "deep") else "deep")
        holder["text"] = a["text"]
        return a["text"]
    finally:
        _topic[0] = ""
        ev.set()
        with _inflight_lock:
            _inflight.pop(key, None)
