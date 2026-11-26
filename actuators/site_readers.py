"""
DEMASCAS — actuators/site_readers.py
Structured reading of the sites where fixes actually live. A generic "main text" extractor loses exactly what
matters there: the answers under a question, the comments under a bug, the replies in a mailing-list thread, the
diff of a patch, the files of a repo. These readers use each site's own API or raw format instead.

  read(url, terms)   → {url, title, text, kind, posts, links, via} or None (no reader for it, or it failed —
                       the caller falls back to the generic extractor)

  kind:   qa (StackExchange) · issue (GitHub issue/PR) · patch (commit, lore/patchwork mail) · repo (GitHub repo)
          · bug (kernel bugzilla, Launchpad) · forum (Discourse) · doc (Arch wiki) · source (a file)
  posts:  [{author, date, score, accepted, role, text}] — the question/report first, then answers/comments
  text:   the posts as markdown, best answers marked, so the passage ranker and the model see who said what

Sites behind bot walls (kernel.org's Anubis) go to the GitHub mirrors of the official trees (torvalds/linux,
gregkh/linux) or, when the user's browser is attached, are rendered there.
"""

from __future__ import annotations

import json
import os
import re
import time
from urllib.parse import parse_qs, quote, urlparse

import requests

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36")
# kernel.org's bot wall (Anubis) challenges browser-like agents and lets an honest tool name through
KERNEL_UA = "DEMASCAS/1.0 (local Linux troubleshooting assistant)"
KERNEL_HOSTS = ("git.kernel.org", "lore.kernel.org", "patchwork.kernel.org", "bugzilla.kernel.org")
MAX_TARBALL = 8 << 20
TIMEOUT = 10
MAX_POSTS = 40
MAX_TEXT = 200_000
REPO_FILE_BUDGET = 60_000          # characters of a repo's files read (patches and build files first)
OFFICIAL_MIRRORS = ("torvalds/linux", "gregkh/linux")

SE_SITES = {"askubuntu.com": "askubuntu", "unix.stackexchange.com": "unix", "superuser.com": "superuser",
            "serverfault.com": "serverfault", "stackoverflow.com": "stackoverflow"}
DISCOURSE = ("discourse.ubuntu.com", "forum.manjaro.org", "discourse.gnome.org", "discussion.fedoraproject.org",
             "forum.endeavouros.com", "discuss.kde.org", "discourse.nixos.org", "forum.garudalinux.org",
             "discourse.pop-os.org", "community.frame.work")
BOT_WALL = re.compile(r"Making sure you(&#39;|')re not a bot|anubis_version|Just a moment\.\.\.|cf-chl-", re.I)

_s = requests.Session()
_s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})


# ══════════════════════════════════════════════════════════════════════
# helpers
# ══════════════════════════════════════════════════════════════════════

def _config() -> dict:
    try:
        from core.utils import data_dir
        with open(os.path.join(data_dir(), "config.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


class Throttled(RuntimeError):
    """An API said "not now" — skip it (the page is still read as plain HTML)."""


# StackExchange without a key: 300 requests a day per IP. Going over gets the IP blocked for many hours
# (HTTP 400, error_name "throttle_violation", "more requests available in 62891 seconds") — every further call
# just fails, so the block is remembered (across restarts) and the API skipped until it ends.
def _se_block_file() -> str:
    from core.utils import data_dir
    return os.path.join(data_dir("web_cache"), "stackexchange_block.json")


def se_blocked() -> float:
    """Seconds until the StackExchange API may be called again (0 = now)."""
    try:
        with open(_se_block_file()) as f:
            return max(0.0, json.load(f).get("until", 0) - time.time())
    except (OSError, ValueError):
        return 0.0


def _se_block(seconds: float, why: str) -> None:
    if seconds <= 0:
        return
    try:
        with open(_se_block_file(), "w") as f:
            json.dump({"until": time.time() + seconds, "why": why}, f)
    except OSError:
        pass
    if seconds > 60:
        print(f"[🌐 READ] StackExchange API paused for {seconds / 3600:.1f} h ({why}) — reading its pages as HTML")


def _se_check(r) -> None:
    """Remember throttles / backoffs from a StackExchange API response; raise Throttled on a throttle."""
    try:
        j = r.json()
    except ValueError:
        return
    if j.get("error_name") == "throttle_violation" or j.get("error_id") == 502:
        m = re.search(r"available in (\d+) seconds", j.get("error_message", ""))
        _se_block(float(m.group(1)) if m else 3600, "daily quota used up")
        raise Throttled("StackExchange's daily limit without a key is used up")
    if j.get("backoff"):
        _se_block(float(j["backoff"]), "asked to back off")
    if j.get("quota_remaining") == 0:
        _se_block(86400 - time.time() % 86400, "daily quota used up")   # it resets at midnight UTC


def _get(url: str, *, api: bool = False, timeout: float = TIMEOUT, headers: dict | None = None):
    se = "api.stackexchange.com" in url
    if se and se_blocked():
        raise Throttled(f"StackExchange API paused for {se_blocked() / 60:.0f} more min")
    h = dict(headers or {})
    if urlparse(url).netloc in KERNEL_HOSTS:
        h.setdefault("User-Agent", KERNEL_UA)
    if api and "api.github.com" in url:
        h.setdefault("Accept", "application/vnd.github+json")
        tok = _config().get("github_token") or os.environ.get("GITHUB_TOKEN", "")
        if tok:
            h["Authorization"] = f"Bearer {tok}"
    r = _s.get(url, timeout=timeout, headers=h)
    if se:
        _se_check(r)
    if r.status_code == 403 and "api.github.com" in url and r.headers.get("X-RateLimit-Remaining") == "0":
        raise RuntimeError("GitHub's hourly limit for searches without a token is used up")
    r.raise_for_status()
    return r


def _json(url: str, **kw):
    return _get(url, api=True, **kw).json()


def html_text(html: str) -> str:
    """Post HTML (StackExchange, Discourse, GitHub bodies) → markdown-ish text that keeps code and lists."""
    if not html:
        return ""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "lxml")
    for pre in soup.find_all("pre"):
        pre.replace_with(soup.new_string("\n```\n" + pre.get_text().strip("\n") + "\n```\n"))
    for code in soup.find_all("code"):
        code.replace_with(soup.new_string("`" + code.get_text() + "`"))
    for li in soup.find_all("li"):
        li.insert_before(soup.new_string("\n- "))
    for a in soup.find_all("a", href=True):
        if a["href"].startswith("http") and a.get_text(strip=True) not in a["href"]:
            a.append(soup.new_string(f" <{a['href']}>"))
    for br in soup.find_all(["br", "p", "div", "h1", "h2", "h3", "h4", "blockquote"]):
        br.insert_before(soup.new_string("\n"))
    text = soup.get_text()
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+\n", "\n", text)).strip()


URL_RE = re.compile(r"https?://[^\s<>\"')\]`]+")


def links_in(text: str) -> list[str]:
    out = []
    for u in URL_RE.findall(text or ""):
        u = u.rstrip(".,;:")
        if u not in out:
            out.append(u)
    return out[:80]


def _render(posts: list[dict]) -> str:
    parts = []
    for p in posts:
        tags = [p.get("role") or "post"]
        if p.get("accepted"):
            tags.append("ACCEPTED")
        if p.get("score") not in (None, ""):
            tags.append(f"score {p['score']}")
        if p.get("author"):
            tags.append(f"by {p['author']}")
        if p.get("date"):
            tags.append(str(p["date"])[:10])
        parts.append(f"### {' · '.join(tags)}\n{p['text'].strip()}")
    return "\n\n".join(parts)[:MAX_TEXT]


def _page(url, title, kind, posts=None, text="", via="api") -> dict:
    posts = posts or []
    text = text or _render(posts)
    return {"url": url, "title": title or "", "text": text[:MAX_TEXT], "kind": kind, "posts": posts,
            "links": links_in(text), "via": via}


def _date(ts) -> str:
    try:
        return time.strftime("%Y-%m-%d", time.gmtime(int(ts)))
    except (TypeError, ValueError):
        return str(ts or "")[:10]


# ══════════════════════════════════════════════════════════════════════
# StackExchange (askubuntu, unix.SE, superuser, serverfault, SO)
# ══════════════════════════════════════════════════════════════════════

def _se_site(host: str) -> str | None:
    if host in SE_SITES:
        return SE_SITES[host]
    m = re.match(r"([\w-]+)\.stackexchange\.com$", host)
    return m.group(1) if m else None


def _se_params(site: str) -> str:
    key = _config().get("stackexchange_key", "")
    return f"site={site}&filter=withbody" + (f"&key={key}" if key else "")


def read_stackexchange(url: str, terms=()) -> dict | None:
    u = urlparse(url)
    site = _se_site(u.netloc.lower().removeprefix("www."))
    m = re.search(r"/(?:questions|q|a)/(\d+)", u.path)
    if not site or not m:
        return None
    qid = m.group(1)
    if "/a/" in u.path:   # an answer link → its question
        a = _json(f"https://api.stackexchange.com/2.3/answers/{qid}?site={site}").get("items") or []
        if not a:
            return None
        qid = str(a[0]["question_id"])
    base = f"https://api.stackexchange.com/2.3/questions/{qid}"
    q = (_json(f"{base}?{_se_params(site)}").get("items") or [None])[0]
    if not q:
        return None
    ans = _json(f"{base}/answers?{_se_params(site)}&sort=votes&pagesize=30").get("items") or []
    ids = ";".join([qid] + [str(a["answer_id"]) for a in ans[:20]])
    comments = {}
    try:
        for c in _json(f"https://api.stackexchange.com/2.3/posts/{ids}/comments?{_se_params(site)}&sort=votes&pagesize=60").get("items") or []:
            comments.setdefault(c["post_id"], []).append(f"> comment (score {c.get('score', 0)}): {html_text(c.get('body', ''))}")
    except Exception:
        pass   # comments are a bonus; the quota is small without a key
    posts = [{"role": "question", "author": q.get("owner", {}).get("display_name", ""), "date": _date(q.get("creation_date")),
              "score": q.get("score"), "text": html_text(q.get("body", "")) + "\n" + "\n".join(comments.get(q["question_id"], []))}]
    for a in sorted(ans, key=lambda a: (not a.get("is_accepted"), -a.get("score", 0))):
        posts.append({"role": "answer", "accepted": bool(a.get("is_accepted")), "score": a.get("score"),
                      "author": a.get("owner", {}).get("display_name", ""), "date": _date(a.get("creation_date")),
                      "text": html_text(a.get("body", "")) + "\n" + "\n".join(comments.get(a["answer_id"], []))})
    import html as _h
    return _page(url, _h.unescape(q.get("title", "")), "qa", posts[:MAX_POSTS])


# ══════════════════════════════════════════════════════════════════════
# GitHub: issues/PRs (+ every comment), commits (.patch), repos (README + the files that matter), files
# ══════════════════════════════════════════════════════════════════════

def official_commit(url: str) -> bool:
    """A commit in an official kernel tree (kernel.org or its GitHub mirrors)."""
    u = urlparse(url)
    host, path = u.netloc.lower(), u.path
    if host in ("git.kernel.org", "lore.kernel.org", "patchwork.kernel.org"):
        return True
    return host == "github.com" and any(path.startswith(f"/{m}/commit/") for m in OFFICIAL_MIRRORS)


def _gh_issue(owner, repo, num, url) -> dict:
    api = f"https://api.github.com/repos/{owner}/{repo}/issues/{num}"
    it = _json(api)
    posts = [{"role": "pull request" if it.get("pull_request") else "issue", "author": (it.get("user") or {}).get("login", ""),
              "date": it.get("created_at", ""), "text": it.get("body") or ""}]
    for c in _json(f"{api}/comments?per_page=100")[:MAX_POSTS]:
        assoc = c.get("author_association", "")
        posts.append({"role": "maintainer comment" if assoc in ("OWNER", "MEMBER", "COLLABORATOR") else "comment",
                      "author": (c.get("user") or {}).get("login", ""), "date": c.get("created_at", ""),
                      "score": (c.get("reactions") or {}).get("+1") or None, "text": c.get("body") or ""})
    state = it.get("state", "")
    if it.get("pull_request"):
        try:
            diff = _get(f"https://github.com/{owner}/{repo}/pull/{num}.diff").text
            posts.append({"role": "the pull request's diff", "text": "```diff\n" + diff[:30000] + "\n```"})
        except Exception:
            pass
        state = "merged" if (it.get("pull_request") or {}).get("merged_at") else state
    title = f"{it.get('title', '')} [{state}] · {owner}/{repo}#{num}"
    return _page(url, title, "issue", posts)


def _gh_commit(owner, repo, sha, url) -> dict:
    try:
        patch = _get(f"https://github.com/{owner}/{repo}/commit/{sha}.patch").text
    except Exception:
        if f"{owner}/{repo}" not in OFFICIAL_MIRRORS:
            raise
        # GitHub rate-limits anonymous readers; the official tree has the same commit
        tree = "torvalds/linux.git" if owner == "torvalds" else "stable/linux.git"
        patch = _get(f"https://git.kernel.org/pub/scm/linux/kernel/git/{tree}/patch/?id={sha}").text
    subj = re.search(r"^Subject: (?:\[PATCH[^\]]*\] )?(.+(?:\n [^\n]+)*)", patch, re.M)
    title = re.sub(r"\s*\n\s*", " ", subj.group(1)) if subj else sha
    return _page(url, f"{title} · {owner}/{repo}", "patch", text=patch)


def _gh_repo(owner, repo, url, terms=(), ref: str = "HEAD") -> dict:
    """README + the files that matter (patches, build files, install scripts, then sources naming the terms), from
    the repo's tarball — no API quota, one download."""
    import io
    import tarfile
    r = _s.get(f"https://codeload.github.com/{owner}/{repo}/tar.gz/{ref}", timeout=20, stream=True)
    r.raise_for_status()
    data = r.raw.read(MAX_TARBALL + 1, decode_content=True)
    if len(data) > MAX_TARBALL:
        raise RuntimeError("repository too big to read whole")
    tar = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
    members = {m.name.split("/", 1)[1]: m for m in tar.getmembers() if m.isfile() and "/" in m.name and m.size < 400_000}
    terms = [t.lower() for t in terms if len(t) >= 3]

    def prio(p: str) -> tuple:
        low = p.lower()
        name = os.path.basename(low)
        if re.match(r"readme(\.md|\.txt|\.rst)?$", name) and "/" not in p:
            return (0, p)
        if low.endswith((".patch", ".diff")):
            return (1, p)
        if name in ("dkms.conf", "makefile", "kbuild", "pkgbuild") or low.endswith((".conf", ".rules", "install.sh", "setup.sh")):
            return (2, p)
        if low.endswith((".c", ".h", ".sh", ".py", ".md")):
            return (3 - min(sum(t in low for t in terms), 1), p)
        return (9, p)

    files = sorted(members)
    posts = [{"role": "repository", "author": owner, "text": "files: " + ", ".join(files[:200])}]
    used = 0
    for p in sorted(files, key=prio):
        if prio(p)[0] >= 9 or used >= REPO_FILE_BUDGET:
            break
        try:
            body = tar.extractfile(members[p]).read().decode("utf-8", "replace")
        except Exception:
            continue
        body = body[:max(0, REPO_FILE_BUDGET - used)]
        used += len(body)
        lang = "diff" if p.endswith((".patch", ".diff")) else ""
        posts.append({"role": f"file {p}", "text": body if p.lower().endswith(".md") else f"```{lang}\n{body}\n```"})
    readme = next((p["text"] for p in posts if p["role"].lower().startswith("file readme")), "")
    first = next((l.strip("# ").strip() for l in readme.splitlines() if l.strip()), "")
    return _page(url, f"{owner}/{repo}: {first}"[:160], "repo", posts, via="tarball")


def read_github(url: str, terms=()) -> dict | None:
    u = urlparse(url)
    parts = [p for p in u.path.split("/") if p]
    if len(parts) < 2:
        return None
    owner, repo = parts[0], parts[1].removesuffix(".git")
    rest = parts[2:]
    if rest[:1] in (["issues"], ["pull"]) and len(rest) >= 2 and rest[1].isdigit():
        return _gh_issue(owner, repo, rest[1], url)
    if rest[:1] == ["commit"] and len(rest) >= 2:
        return _gh_commit(owner, repo, rest[1].removesuffix(".patch"), url)
    if rest[:1] == ["blob"] and len(rest) >= 3:
        body = _get(f"https://raw.githubusercontent.com/{owner}/{repo}/{'/'.join(rest[1:])}").text
        return _page(url, f"{'/'.join(rest[2:])} · {owner}/{repo}", "source", text=body)
    if not rest or rest[:1] == ["tree"]:
        return _gh_repo(owner, repo, url, terms, ref=rest[1] if len(rest) >= 2 else "HEAD")
    return None


# ══════════════════════════════════════════════════════════════════════
# Kernel: git.kernel.org (→ GitHub mirrors), lore (raw / browser), patchwork (mbox), bugzilla (REST)
# ══════════════════════════════════════════════════════════════════════

def read_git_kernel(url: str, terms=()) -> dict | None:
    u = urlparse(url)
    q = parse_qs(u.query)
    sha = (q.get("id") or [""])[0]
    if not sha:
        m = re.search(r"/(?:commit|patch)/[^?]*?([0-9a-f]{12,40})", u.path)
        sha = m.group(1) if m else ""
    if sha:
        try:
            text = _get(f"https://git.kernel.org{re.sub(r'/(commit|patch)/', '/patch/', u.path)}?id={sha}").text
            if text.startswith("From "):
                return _mail_page(url, text, "git.kernel.org")
        except Exception:
            pass
        for mirror in OFFICIAL_MIRRORS:
            try:
                o, r = mirror.split("/")
                page = _gh_commit(o, r, sha, url)
                page["via"] = f"github mirror {mirror}"
                return page
            except Exception:
                continue
        return None
    m = re.search(r"/(?:plain|tree)/(.+)$", u.path)
    if m:   # a source file
        ref = (q.get("h") or q.get("id") or ["master"])[0]
        path = m.group(1)
        try:
            return _page(url, f"{path} ({ref})", "source", text=_get(url.replace("/tree/", "/plain/")).text,
                         via="git.kernel.org")
        except Exception:
            pass
        for mirror in OFFICIAL_MIRRORS:
            try:
                body = _get(f"https://raw.githubusercontent.com/{mirror}/{ref}/{path}").text
                return _page(url, f"{path} ({ref})", "source", text=body, via=f"github mirror {mirror}")
            except Exception:
                continue
    m = re.search(r"/log/(.+)$", u.path)
    if m:
        return driver_log(m.group(1).rstrip("/"), url=url)
    return None


def driver_log(path: str, url: str = "") -> dict | None:
    """Recent commits touching a kernel path in the official tree (GitHub mirror's Atom feed: no API quota) —
    'was this fixed upstream, and when?'."""
    try:
        feed = _get(f"https://github.com/torvalds/linux/commits/master/{path}.atom").text
    except Exception:
        return None
    lines = []
    for e in re.findall(r"<entry>(.*?)</entry>", feed, re.S):
        link = re.search(r'href="(https://github.com/[^"]+/commit/[0-9a-f]+)"', e)
        when = re.search(r"<updated>([^<]+)</updated>", e)
        title = re.search(r"<title>\s*(.*?)\s*</title>", e, re.S)
        if link and title:
            import html as _h
            lines.append(f"- {when.group(1)[:10] if when else ''} {_h.unescape(title.group(1)).strip()}  <{link.group(1)}>")
    if not lines:
        return None
    return _page(url or f"https://github.com/torvalds/linux/commits/master/{path}", f"commits to {path}", "log",
                 text=f"Recent commits to {path} in the official kernel (newest first):\n" + "\n".join(lines))


def _browser_text(url: str) -> str:
    """Render through the user's attached browser (passes JavaScript bot walls); '' if no browser."""
    try:
        from actuators.web_scraper import _browser_ready
        if not _browser_ready():
            return ""
        from actuators import browser_linux as br
        for _ in range(2):   # the first visit solves the wall and sets its cookie; the second reads the page
            r = br.browser_render_text(url, MAX_TEXT)
            if r.get("success") and not BOT_WALL.search(r.get("value", "")[:3000]):
                return r["value"]
            time.sleep(2)
    except Exception:
        pass
    return ""


def _mail_page(url: str, mbox: str, via: str) -> dict:
    subj = re.search(r"^Subject: (.+(?:\n[ \t][^\n]+)*)", mbox, re.M)
    frm = re.search(r"^From: (.+)$", mbox, re.M)
    date = re.search(r"^Date: (.+)$", mbox, re.M)
    body = re.split(r"\n\n", mbox, 1)[-1] if re.match(r"(From |[\w-]+: )", mbox) else mbox
    title = re.sub(r"\s*\n\s*", " ", subj.group(1)) if subj else url
    kind = "patch" if re.search(r"^diff --git|^\+\+\+ b/", body, re.M) else "mail"
    return _page(url, title, kind, [{"role": "mail", "author": frm.group(1) if frm else "",
                                     "date": date.group(1) if date else "", "text": body}], via=via)


def read_lore(url: str, terms=()) -> dict | None:
    u = urlparse(url)
    m = re.match(r"/([^/]+)/([^/]+@[^/]+)", u.path)
    if not m:
        return None
    base = f"https://lore.kernel.org/{m.group(1)}/{m.group(2)}"
    try:
        r = _get(f"{base}/raw")
        if not BOT_WALL.search(r.text[:3000]):
            return _mail_page(url, r.text, "raw")
    except Exception:
        pass
    text = _browser_text(f"{base}/T/#u")   # the whole thread (replies: "Applied, thanks", reviews, regressions)
    if text:
        return _page(url, text.splitlines()[0][:200] if text else url, "thread", text=text, via="browser")
    return None


def read_patchwork(url: str, terms=()) -> dict | None:
    m = re.match(r"(https://patchwork\.kernel\.org/project/[^/]+/(?:patch|cover)/[^/]+)", url)
    if not m:
        return None
    return _mail_page(url, _get(m.group(1) + "/mbox/").text, "mbox")


def read_bugzilla(url: str, terms=()) -> dict | None:
    u = urlparse(url)
    bid = (parse_qs(u.query).get("id") or [""])[0]
    if not bid.isdigit():
        return None
    base = f"https://{u.netloc}/rest/bug/{bid}"
    bug = (_json(base).get("bugs") or [{}])[0]
    comments = (_json(f"{base}/comment").get("bugs") or {}).get(bid, {}).get("comments") or []
    posts = [{"role": "report" if i == 0 else "comment", "author": c.get("creator", ""), "date": c.get("time", ""),
              "text": c.get("text", "")} for i, c in enumerate(comments[:MAX_POSTS])]
    title = f"{bug.get('summary', '')} [{bug.get('status', '')} {bug.get('resolution', '')}]".strip()
    return _page(url, title, "bug", posts)


def read_launchpad(url: str, terms=()) -> dict | None:
    m = re.search(r"(?:\+bug|/bugs)/(\d+)", url)
    if not m:
        return None
    base = f"https://api.launchpad.net/1.0/bugs/{m.group(1)}"
    bug = _json(base)
    msgs = _json(f"{base}/messages").get("entries") or []
    posts = [{"role": "report" if i == 0 else "comment", "author": (x.get("owner_link") or "").rsplit("~", 1)[-1],
              "date": x.get("date_created", ""), "text": x.get("content", "")} for i, x in enumerate(msgs[:MAX_POSTS])]
    return _page(url, bug.get("title", ""), "bug", posts)


# ══════════════════════════════════════════════════════════════════════
# Forums and wikis
# ══════════════════════════════════════════════════════════════════════

def read_discourse(url: str, terms=()) -> dict | None:
    u = urlparse(url)
    m = re.search(r"/t/(?:[^/]+/)?(\d+)", u.path)
    if not m:
        return None
    t = _json(f"https://{u.netloc}/t/{m.group(1)}.json?print=true")
    accepted = (t.get("accepted_answer") or {}).get("post_number")
    posts = []
    for p in (t.get("post_stream") or {}).get("posts", [])[:MAX_POSTS]:
        posts.append({"role": "question" if p.get("post_number") == 1 else "reply",
                      "accepted": p.get("accept_solution_answer") or p.get("post_number") == accepted,
                      "author": p.get("username", ""), "date": p.get("created_at", ""),
                      "score": p.get("like_count") or None, "text": html_text(p.get("cooked", ""))})
    return _page(url, t.get("title", ""), "forum", posts)


def read_archwiki(url: str, terms=()) -> dict | None:
    u = urlparse(url)
    m = re.match(r"/title/([^#?]+)", u.path)
    if not m:
        return None
    raw = _get(f"https://wiki.archlinux.org/index.php?title={m.group(1)}&action=raw").text
    raw = re.sub(r"\{\{(Note|Tip|Warning)\|", r"\1: ", raw)
    raw = re.sub(r"^\[\[(Category:|[a-z]{2}(-[a-z]+)?:)[^\]]*\]\]\n?", "", raw, flags=re.M)
    return _page(url, m.group(1).replace("_", " ") + " — ArchWiki", "doc", text=raw)


# ══════════════════════════════════════════════════════════════════════

def reader_for(url: str):
    host = urlparse(url).netloc.lower().removeprefix("www.")
    if _se_site(host):
        return read_stackexchange
    if host == "github.com":
        return read_github
    if host == "git.kernel.org":
        return read_git_kernel
    if host == "lore.kernel.org":
        return read_lore
    if host == "patchwork.kernel.org":
        return read_patchwork
    if host == "bugzilla.kernel.org":
        return read_bugzilla
    if host in ("bugs.launchpad.net", "launchpad.net"):
        return read_launchpad
    if host == "wiki.archlinux.org":
        return read_archwiki
    if host in DISCOURSE:
        return read_discourse
    return None


def read(url: str, terms=()) -> dict | None:
    fn = reader_for(url)
    if not fn:
        return None
    try:
        page = fn(url, terms)
    except Throttled:
        return None        # said once when the pause starts; the page is read as HTML instead
    except Exception as e:
        print(f"[🌐 READ] {fn.__name__} failed for {url[:80]}: {str(e)[:120]}")
        return None
    if page and page.get("text", "").strip():
        return page
    return None
