"""
DEMASCAS — actuators/web_scraper.py
Fast, structure-preserving web page reading.

  • Fetches several pages concurrently over one keep-alive session.
  • Extracts the main content with trafilatura as markdown, so numbered
    steps, headings and code blocks survive (they're what how-tos are made of);
    falls back to a BeautifulSoup heuristic.
  • Sites where fixes live (StackExchange, GitHub, kernel.org, bug trackers, Discourse, Arch wiki) are read
    through their own APIs/raw formats by actuators/site_readers.py: every answer, comment and reply, patches
    whole, repos' important files — not one "main text" block.
  • Pages that are empty without JavaScript are rendered in the browser
    (only when a browser is already attached — never pops up a window).
  • 24 h on-disk cache (DEMASCAS_HOME/web_cache) of the FULL text; max_chars only limits what a caller gets.
"""

import concurrent.futures
import hashlib
import json
import os
import re
import sys
import time
import warnings

import requests

warnings.filterwarnings("ignore", message="Unverified HTTPS request")

_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
_TIMEOUT = 8
_WORKERS = 8
_MIN_TEXT = 300            # below this a page probably needs JavaScript
_CACHE_TTL = 24 * 3600
_CACHE_MAX = 400
_FULL_MAX = 200_000        # characters kept per page (callers pick passages from it)
_SKIP = re.compile(r"(youtube\.com|youtu\.be|tiktok\.com|instagram\.com|facebook\.com|twitter\.com|//x\.com/)"
                   r"|\.(pdf|zip|exe|dmg|deb|rpm|appimage|mp4|mp3|png|jpe?g|gif|webp)(\?|#|$)", re.I)

_session = requests.Session()
_session.headers.update(_HEADERS)


# ── cache ────────────────────────────────────────────────────────────

def _cache_dir() -> str:
    from core.utils import data_dir
    return data_dir("web_cache")


def _cache_path(url: str) -> str:
    return os.path.join(_cache_dir(), hashlib.sha1(url.encode()).hexdigest() + ".json")


def _cache_get(url: str):
    try:
        path = _cache_path(url)
        if time.time() - os.path.getmtime(path) > _CACHE_TTL:
            return None
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _cache_put(page: dict) -> None:
    try:
        with open(_cache_path(page["url"]), "w") as f:
            json.dump({k: page.get(k) for k in ("url", "title", "text", "via", "kind", "posts", "links")}, f)
        d = _cache_dir()
        files = sorted((os.path.join(d, n) for n in os.listdir(d)), key=os.path.getmtime)
        for old in files[:max(0, len(files) - _CACHE_MAX)]:
            os.remove(old)
    except OSError:
        pass


# ── extraction ───────────────────────────────────────────────────────

# "comment" is NOT junk: on forums and bug trackers the answers live in comment/reply blocks
_JUNK = re.compile(r"cookie|consent|banner|subscribe|newsletter|sidebar|social|related|"
                   r"advert|promo|popup|modal|breadcrumb|share-?(button|bar|link)", re.I)
_KEEP = re.compile(r"answer|comment|reply|post|message|content|body|thread|solution", re.I)


def _bs4_extract(html: str) -> tuple:
    """Heuristic main-content extraction that keeps lists, headings and code as markdown."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "lxml")
    title = soup.title.get_text(strip=True) if soup.title else ""
    for tag in soup(["script", "style", "noscript", "nav", "header", "footer", "aside", "form",
                     "iframe", "svg", "button"]):
        tag.decompose()
    for tag in soup.find_all(True):
        if tag.attrs is None:
            continue
        names = " ".join(tag.get("class", [])) + " " + (tag.get("id") or "")
        if _JUNK.search(names) and not _KEEP.search(names):
            tag.decompose()
    root = soup.find("main") or soup.find("article")
    if root is None:  # densest block of paragraphs
        blocks = soup.find_all(["div", "section"])
        root = max(blocks, key=lambda b: sum(len(p.get_text()) for p in b.find_all("p", recursive=False)),
                   default=soup.body or soup)
    lines = []

    def walk(node):
        for el in node.children:
            name = getattr(el, "name", None)
            if name is None:
                continue
            if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
                lines.append("\n" + "#" * int(name[1]) + " " + el.get_text(" ", strip=True))
            elif name in ("ol", "ul"):
                for i, li in enumerate(el.find_all("li", recursive=False), 1):
                    mark = f"{i}." if name == "ol" else "-"
                    lines.append(f"{mark} {li.get_text(' ', strip=True)}")
            elif name == "pre":
                lines.append("```\n" + el.get_text().strip("\n") + "\n```")
            elif name == "table":
                for tr in el.find_all("tr"):
                    lines.append(" | ".join(c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])))
            elif name in ("p", "blockquote"):
                t = el.get_text(" ", strip=True)
                if t:
                    lines.append(t)
            else:
                walk(el)

    walk(root)
    return title, re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def extract_main_text(html: str, url: str = "") -> tuple:
    """(title, markdown text) of a page's main content."""
    try:
        import trafilatura
        text = trafilatura.extract(html, url=url or None, output_format="markdown", include_formatting=True,
                                   include_links=False, include_tables=True, include_comments=True,
                                   favor_recall=True) or ""
        meta = trafilatura.extract_metadata(html)
        title = (meta.title if meta and meta.title else "") or ""
        if len(text) >= _MIN_TEXT:
            return title, text
    except Exception:
        pass
    return _bs4_extract(html)


# ── fetching ─────────────────────────────────────────────────────────

_LINK = re.compile(r'href="(https?://[^"#]+)"')


def _fetch(url: str, max_chars: int, terms=()) -> dict:
    page = {"url": url, "title": "", "text": "", "ok": False, "error": "", "cached": False, "via": "http",
            "kind": "page", "posts": [], "links": []}
    if _SKIP.search(url):
        page["error"] = "skipped (video, social or binary)"
        return page
    hit = _cache_get(url)
    if hit:
        page.update({k: v for k, v in hit.items() if v is not None}, ok=True, cached=True)
        return page
    from actuators import site_readers
    sp = site_readers.read(url, terms)
    if sp:
        page.update(sp, ok=True)
        page["text"] = page["text"][:_FULL_MAX]
        return page
    try:
        r = _session.get(url, timeout=_TIMEOUT, verify=False)
        r.raise_for_status()
        if "html" not in r.headers.get("Content-Type", "html"):
            if r.headers.get("Content-Type", "").startswith("text/plain"):   # raw patches, mboxes, logs
                page.update(title=url.rsplit("/", 1)[-1], text=r.text[:_FULL_MAX], ok=True, kind="text")
                return page
            page["error"] = f"not a web page ({r.headers.get('Content-Type')})"
            return page
        page["title"], text = extract_main_text(r.text, url)
        page["text"] = text[:_FULL_MAX]
        page["links"] = list(dict.fromkeys(_LINK.findall(r.text)))[:150]
        page["ok"] = True
    except requests.RequestException as e:
        page["error"] = str(e).splitlines()[0][:200]
    return page


def _browser_ready() -> bool:
    """A browser is already attached (or the user's Brave is reachable) — rendering won't pop up a window."""
    if not sys.platform.startswith("linux") or os.environ.get("DEMASCAS_NO_UI") == "1":
        return False
    try:
        from actuators import browser_linux as br
        if br._mode is not None:
            return True
        return requests.get(f"{br._CDP_URL}/json/version", timeout=1).ok
    except Exception:
        return False


def fetch_pages(urls: list, max_chars: int = 6000, render_js: bool = True, terms=(), full: bool = False) -> list:
    """
    Fetch and extract several pages concurrently.
    Returns [{"url", "title", "text", "ok", "error", "cached", "via", "kind", "posts", "links"}] in input order.
    `full`: the whole text (≤ 200k) — research picks the relevant passages itself; otherwise cut to max_chars.
    `terms`: what the reader is looking for (a repo reader reads the files that name them first).
    """
    urls = [u for u in dict.fromkeys(u.strip() for u in urls if u and u.strip())]
    if not urls:
        return []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(_WORKERS, len(urls))) as ex:
        pages = list(ex.map(lambda u: _fetch(u, max_chars, terms), urls))
    thin = [p for p in pages if not p["cached"] and len(p["text"]) < _MIN_TEXT and not p["error"].startswith(("skipped", "not a web"))]
    if thin and render_js and _browser_ready():
        from actuators import browser_linux as br
        for p in thin:  # the browser is single-threaded anyway
            r = br.browser_render_text(p["url"], _FULL_MAX)
            if r["success"] and len(r["value"]) > len(p["text"]):
                p.update(title=r.get("title") or p["title"], text=r["value"], ok=True, error="", via="browser")
    for p in pages:
        if p["ok"] and not p["cached"] and len(p["text"]) >= _MIN_TEXT:
            _cache_put(p)
        if not full:
            p["text"] = p["text"][:max_chars]
    return pages


def fetch_page(url: str, max_chars: int = 6000, render_js: bool = True) -> dict:
    return fetch_pages([url], max_chars, render_js)[0]
