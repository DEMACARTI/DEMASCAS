"""
DEMASCAS — core/specialists/verify.py
The checks that decide whether a specialist's work is done. Code decides — never the model.

Each check is `fn(ctx, opts) -> {"name", "ok", "problems": [str], "soft": [str], "info"}`:
  problems  hard failures: the job isn't done while any remain
  soft      advice fed into the next repair round (layout taste, a vision review) — never blocks

`ctx` is the job (runner.Job): .work (folder with the model's files and the build output),
.inputs, .pack, .lease (the loaded model, for vision), .images (rendered pages, filled by renders).
"""

import glob
import os
import re
import subprocess

from core.specialists import sandbox


def _res(name, problems=(), soft=(), info=""):
    problems = [p for p in problems if p]
    return {"name": name, "ok": not problems, "problems": list(problems)[:12], "soft": list(soft)[:8], "info": info}


def _produced(ctx, pattern):
    return sorted(glob.glob(os.path.join(ctx.work, pattern)))


def _fmt(s: str, ctx) -> str:
    return s.replace("{py}", sandbox.python_exe())


# ── generic: run a checker command in the sandbox ────────────────
def check_command(ctx, o):
    """{"run": [argv], "pass_if": regex, "fail_if": regex, "explain": "…", "timeout": s}"""
    argv = [_fmt(a, ctx) for a in o["run"]]
    r = sandbox.run(argv, ctx.work, timeout=o.get("timeout", 120), cpu=o.get("cpu", 120), mem=o.get("mem", 4 << 30))
    out = (r["stdout"] + "\n" + r["stderr"]).strip().replace(ctx.work + "/", "")
    name = o.get("name") or os.path.basename(argv[0])
    tail = out[-1500:]
    if r["timeout"]:
        return _res(name, [f"{name} took too long: {r['stderr']}"])
    if r["code"] is None and not r["ok"]:
        return _res(name, [r["stderr"]])
    if o.get("fail_if") and re.search(o["fail_if"], out, re.I | re.M):
        return _res(name, [f"{o.get('explain', name + ' reported a problem')}:\n{tail}"])
    if r["code"] != 0:
        return _res(name, [f"{name} failed (exit {r['code']}):\n{tail}"])
    if o.get("pass_if") and not re.search(o["pass_if"], out, re.I | re.M):
        return _res(name, [f"{o.get('explain', name)}: expected output matching /{o['pass_if']}/, got:\n{tail}"])
    return _res(name, info=tail[-300:])


def check_log(ctx, o):
    """The build's own output: {"pass_if": regex, "fail_if": regex, "explain": "…"}"""
    path = os.path.join(ctx.work, ".build.log")
    out = open(path, errors="replace").read() if os.path.exists(path) else ""
    name = o.get("name", "build output")
    if o.get("fail_if") and re.search(o["fail_if"], out, re.I | re.M):
        return _res(name, [f"{o.get('explain', 'the build reported a problem')}:\n{out[-1500:]}"])
    if o.get("pass_if") and not re.search(o["pass_if"], out, re.I | re.M):
        return _res(name, [f"{o.get('explain', 'the build')}: expected /{o['pass_if']}/ in its output, got:\n{out[-1500:]}"])
    return _res(name)


# ── documents rendered to PDF ────────────────────────────────────
def _pdf_pages_to_png(pdf, out_dir, limit=8, dpi=60):
    import pymupdf
    os.makedirs(out_dir, exist_ok=True)
    paths = []
    with pymupdf.open(pdf) as doc:
        for i, page in enumerate(doc):
            if i >= limit:
                break
            p = os.path.join(out_dir, f"page-{i + 1:02d}.png")
            page.get_pixmap(dpi=dpi).save(p)
            paths.append(p)
    return paths


def check_office_render(ctx, o):
    """Render every produced office file to PDF (LibreOffice, sandboxed) and pages to PNG."""
    files = []
    for pat in o.get("files", ["*.pptx", "*.docx", "*.odp", "*.odt", "*.xlsx"]):
        files += _produced(ctx, pat)
    if not files:
        return _res("render", ["nothing to render — the build made no document"])
    probs, ctx.pdfs = [], []
    for f in files:
        r = sandbox.run(["soffice", "--headless", "--norestore", "--convert-to", "pdf", "--outdir", "render", f],
                        ctx.work, timeout=180, cpu=180, mem=4 << 30)
        pdf = os.path.join(ctx.work, "render", os.path.splitext(os.path.basename(f))[0] + ".pdf")
        if not os.path.exists(pdf):
            probs.append(f"LibreOffice couldn't open {os.path.basename(f)} (it may be corrupt): {r['stderr'][-300:]}")
            continue
        ctx.pdfs.append(pdf)
        ctx.images += _pdf_pages_to_png(pdf, os.path.join(ctx.work, "render", "pages"))
    return _res("render", probs, info=f"{len(ctx.pdfs)} PDF(s)")


def _overlap(a, b):
    x0, y0, x1, y1 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    if x1 <= x0 or y1 <= y0:
        return 0.0
    inter = (x1 - x0) * (y1 - y0)
    small = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1])) or 1
    return inter / small


def pdf_text_problems(pdf, label="page", margin=2.0) -> list[str]:
    """What the render really shows: text running off the page, and lines of text on top of each other."""
    import pymupdf
    probs = []
    with pymupdf.open(pdf) as doc:
        for n, page in enumerate(doc, 1):
            W, H = page.rect.width, page.rect.height
            lines, off = [], {}
            for bi, b in enumerate(page.get_text("dict")["blocks"]):
                for ln in b.get("lines", []):
                    text = "".join(s["text"] for s in ln["spans"]).strip()
                    if not text:
                        continue
                    x0, y0, x1, y1 = ln["bbox"]
                    edge = ("bottom" if y1 > H + margin else "right" if x1 > W + margin else
                            "left" if x0 < -margin else "top" if y0 < -margin else None)
                    if edge:
                        off.setdefault(edge, []).append(text)
                    else:
                        lines.append((bi, (x0, y0, x1, y1), text))
            # one sentence per edge, anchored on the last line that still fits (clipped lines come out
            # of the PDF as letter fragments, useless on their own)
            for edge, frags in off.items():
                inside = sorted(lines, key=lambda l: (l[1][3], l[1][0]))
                anchor = inside[-1][2][:50] if inside and edge == "bottom" else ""
                probs.append(f"{label} {n}: text runs off the {edge} edge" +
                             (f", after \"{anchor}\"" if anchor else "") +
                             f" ({len(frags)} line(s) cut) — make the box bigger, the text shorter or smaller, "
                             "or move it onto another " + label)
            seen = 0
            for i in range(len(lines)):
                for j in range(i + 1, len(lines)):
                    if lines[i][0] != lines[j][0] and _overlap(lines[i][1], lines[j][1]) > 0.3:
                        probs.append(f"{label} {n}: text overlaps: \"{lines[i][2][:40]}\" and \"{lines[j][2][:40]}\"")
                        seen += 1
                        if seen >= 3:
                            break
                if seen >= 3:
                    break
    return probs


def check_slide_layout(ctx, o):
    """python-pptx facts + what the PDF render shows."""
    from pptx import Presentation
    from pptx.util import Emu
    decks = _produced(ctx, "*.pptx")
    if not decks:
        return _res("slides", ["no .pptx was produced"])
    probs, soft = [], []
    min_pt = o.get("min_font_pt", 14)
    for deck in decks:
        prs = Presentation(deck)
        W, H = prs.slide_width, prs.slide_height
        n = len(prs.slides)
        want = ctx.inputs.get("slides")
        if n == 0:
            probs.append("the deck has no slides")
        elif isinstance(want, int) and abs(n - want) > max(2, want // 4):
            probs.append(f"the deck has {n} slides but {want} were asked for")
        for k, slide in enumerate(prs.slides, 1):
            words, has_content = 0, False
            for sh in slide.shapes:
                if sh.left is not None and sh.width is not None:
                    if sh.left < -Emu(12700 * 2) or sh.top < -Emu(12700 * 2) or \
                            sh.left + sh.width > W + 25400 or sh.top + sh.height > H + 25400:
                        inch = lambda e: f"{e / 914400:.2f} in"
                        what = (sh.text_frame.text.strip()[:30] if sh.has_text_frame else "") or sh.name
                        probs.append(f"slide {k}: '{what}' sticks out past the slide edge — it spans "
                                     f"{inch(sh.left)}–{inch(sh.left + sh.width)} across and {inch(sh.top)}–"
                                     f"{inch(sh.top + sh.height)} down, the slide is {inch(W)} × {inch(H)}")
                if sh.shape_type == 13 or getattr(sh, "image", None) is not None:
                    has_content = True
                if not sh.has_text_frame:
                    if getattr(sh, "has_chart", False) or getattr(sh, "has_table", False):
                        has_content = True
                    continue
                text = sh.text_frame.text.strip()
                if text:
                    has_content = True
                    words += len(text.split())
                    # python-pptx text boxes default to wrap="none": PowerPoint then draws one long line past the
                    # box (LibreOffice's render may wrap it, so the PDF alone can't catch this)
                    if sh.text_frame.word_wrap is not True and sh.width:
                        sizes = [r.font.size.pt for p_ in sh.text_frame.paragraphs for r in p_.runs if r.font.size]
                        pt = max(sizes) if sizes else 18
                        longest = max(len(p_.text) for p_ in sh.text_frame.paragraphs)
                        if longest * 0.5 * pt > sh.width / 12700 * 1.05:
                            probs.append(f"slide {k}: text box \"{text[:40]}\" doesn't wrap and its text is wider than "
                                         "the box — set text_frame.word_wrap = True")
                for para in sh.text_frame.paragraphs:
                    for run in para.runs:
                        if run.font.size is not None and run.font.size.pt < min_pt and run.text.strip():
                            probs.append(f"slide {k}: text \"{run.text.strip()[:40]}\" is {run.font.size.pt:.0f} pt "
                                         f"(at least {min_pt} pt so it can be read from the back)")
                            break
            if not has_content:
                probs.append(f"slide {k} is empty")
            if words > o.get("max_words", 90):
                soft.append(f"slide {k} has {words} words — too much to read; split it or cut it down")
    for pdf in getattr(ctx, "pdfs", []):
        if pdf.endswith(".pdf") and os.path.splitext(os.path.basename(pdf))[0] in \
                {os.path.splitext(os.path.basename(d))[0] for d in decks}:
            probs += pdf_text_problems(pdf, "slide")
    return _res("slides", probs, soft)


def check_document(ctx, o):
    """Rendered document: pages, headings, length, nothing off the page."""
    pdfs = getattr(ctx, "pdfs", []) or _produced(ctx, "*.pdf")
    if not pdfs:
        return _res("document", ["no PDF was produced"])
    import pymupdf
    probs, soft = [], []
    with pymupdf.open(pdfs[0]) as doc:
        text = "\n".join(p.get_text() for p in doc)
    words = len(text.split())
    want = ctx.inputs.get("words")
    if isinstance(want, int) and want > 0 and not (0.6 * want <= words <= 1.6 * want):
        probs.append(f"the document has about {words} words but about {want} were asked for")
    html = _produced(ctx, "*.html")
    if html:
        heads = len(re.findall(r"<h[1-3][\s>]", open(html[0], errors="replace").read(), re.I))
        if heads < o.get("min_headings", 2):
            soft.append(f"only {heads} headings — structure it into sections")
    probs += pdf_text_problems(pdfs[0], "page")
    return _res("document", probs, soft, info=f"{words} words")


# ── web pages (posters) rendered by Chromium ─────────────────────
PAPER = {"a4": (210, 297), "a3": (297, 420), "a2": (420, 594), "a1": (594, 841), "letter": (216, 279),
         "tabloid": (279, 432), "square": (250, 250)}


def poster_size(ctx) -> tuple[int, int]:
    """CSS pixels (96 dpi) for the asked size, portrait unless 'landscape'."""
    s = str(ctx.inputs.get("size") or "a3").lower()
    m = re.match(r"(\d+)\s*[x×]\s*(\d+)\s*(px|mm)?", s)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
        return (w, h) if m.group(3) == "px" else (round(w * 96 / 25.4), round(h * 96 / 25.4))
    w, h = PAPER.get(re.sub(r"[^a-z0-9]", "", s.replace("landscape", "")), PAPER["a3"])
    if "landscape" in s:
        w, h = h, w
    return round(w * 96 / 25.4), round(h * 96 / 25.4)


_LAYOUT_JS = r"""
([W, H]) => {
  const out = {offpage: [], clipped: [], tiny: [], overlap: [], contrast: [], scroll: [
      document.documentElement.scrollWidth, document.documentElement.scrollHeight]};
  const leaves = [];
  for (const el of document.body.querySelectorAll('*')) {
    const own = [...el.childNodes].filter(n => n.nodeType === 3 && n.textContent.trim()).map(n => n.textContent.trim()).join(' ');
    if (!own) continue;
    const st = getComputedStyle(el);
    if (st.visibility === 'hidden' || st.display === 'none' || +st.opacity === 0) continue;
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;
    const t = own.slice(0, 50);
    if (r.left < -2 || r.top < -2 || r.right > W + 2 || r.bottom > H + 2) out.offpage.push(t);
    if ((el.scrollHeight > el.clientHeight + 3 || el.scrollWidth > el.clientWidth + 3) &&
        /hidden|clip/.test(st.overflow + st.overflowX + st.overflowY)) out.clipped.push(t);
    if (parseFloat(st.fontSize) < 12) out.tiny.push(t + ' (' + st.fontSize + ')');
    leaves.push([el, r, t]);
    // contrast against the nearest painted background
    const rgb = s => (s.match(/[\d.]+/g) || []).map(Number);
    let bg = null, p = el;
    while (p && !bg) { const c = rgb(getComputedStyle(p).backgroundColor);
      if (c.length >= 3 && (c.length < 4 || c[3] > 0.5) && getComputedStyle(p).backgroundImage === 'none') bg = c;
      else if (getComputedStyle(p).backgroundImage !== 'none') break;
      p = p.parentElement; }
    if (bg) {
      const L = c => { const v = c.slice(0, 3).map(x => { x /= 255; return x <= 0.03928 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4; });
                       return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2]; };
      const a = L(rgb(st.color)), b = L(bg);
      const ratio = (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
      if (ratio < 3) out.contrast.push(t + ' (' + ratio.toFixed(1) + ':1)');
    }
  }
  for (let i = 0; i < leaves.length; i++) for (let j = i + 1; j < leaves.length; j++) {
    const [ea, a] = leaves[i], [eb, b] = leaves[j];
    if (ea.contains(eb) || eb.contains(ea)) continue;
    const x = Math.max(0, Math.min(a.right, b.right) - Math.max(a.left, b.left));
    const y = Math.max(0, Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top));
    const small = Math.min(a.width * a.height, b.width * b.height) || 1;
    if (x * y / small > 0.25 && out.overlap.length < 4) out.overlap.push(leaves[i][2] + ' / ' + leaves[j][2]);
  }
  return out;
}
"""


def render_html(html_path: str, out_png: str, out_pdf: str | None, size: tuple[int, int]) -> dict:
    """Chromium render with scripts stripped and every non-local request blocked."""
    from playwright.sync_api import sync_playwright
    W, H = size
    src = open(html_path, errors="replace").read()
    src = re.sub(r"<script\b.*?</script\s*>", "", src, flags=re.I | re.S)
    clean = html_path + ".clean.html"
    open(clean, "w").write(src)
    with sync_playwright() as p:
        b = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = b.new_page(viewport={"width": W, "height": H})
            page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(("file:", "data:"))
                       else r.abort())
            page.goto("file://" + os.path.abspath(clean), wait_until="load", timeout=30000)
            facts = page.evaluate(_LAYOUT_JS, [W, H])
            page.screenshot(path=out_png, clip={"x": 0, "y": 0, "width": W, "height": H})
            if out_pdf:
                page.pdf(path=out_pdf, width=f"{W}px", height=f"{H}px", print_background=True,
                         page_ranges="1")
        finally:
            b.close()
    return facts


def check_html_render(ctx, o):
    pages = _produced(ctx, o.get("file", "poster.html"))
    if not pages:
        return _res("render", [f"{o.get('file', 'poster.html')} wasn't written"])
    size = poster_size(ctx)
    out_png = os.path.join(ctx.work, o.get("png", "poster.png"))
    out_pdf = os.path.join(ctx.work, o.get("pdf", "poster.pdf")) if o.get("pdf", True) else None
    try:
        facts = render_html(pages[0], out_png, out_pdf, size)
    except Exception as e:
        return _res("render", [f"the page couldn't be rendered: {type(e).__name__}: {str(e)[:300]}"])
    ctx.images.append(out_png)
    W, H = size
    probs, soft = [], []
    sw, shh = facts["scroll"]
    if sw > W * 1.01 or shh > H * 1.01:
        probs.append(f"the content is {sw}×{shh} px but the poster is {W}×{H} px — it spills past the edge")
    probs += [f"text past the poster edge: \"{t}\"" for t in facts["offpage"][:4]]
    probs += [f"text is cut off by its box: \"{t}\"" for t in facts["clipped"][:4]]
    probs += [f"text overlaps: {t}" for t in facts["overlap"][:3]]
    probs += [f"text too small to read: {t}" for t in facts["tiny"][:3]]
    soft += [f"low contrast (hard to read): {t}" for t in facts["contrast"][:3]]
    return _res("poster", probs, soft, info=f"{W}×{H}px")


def check_html_document(ctx, o):
    """A report/essay written as HTML → A4 PDF (Chromium) + an editable .docx (LibreOffice)."""
    from playwright.sync_api import sync_playwright
    pages = _produced(ctx, o.get("file", "document.html"))
    if not pages:
        return _res("render", [f"{o.get('file', 'document.html')} wasn't written"])
    src = re.sub(r"<script\b.*?</script\s*>", "", open(pages[0], errors="replace").read(), flags=re.I | re.S)
    open(pages[0], "w").write(src)
    base = os.path.splitext(pages[0])[0]
    pdf = base + ".pdf"
    try:
        with sync_playwright() as p:
            b = p.chromium.launch(args=["--disable-gpu"])
            try:
                page = b.new_page()
                page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(("file:", "data:"))
                           else r.abort())
                page.goto("file://" + os.path.abspath(pages[0]), wait_until="load", timeout=30000)
                page.pdf(path=pdf, format="A4", print_background=True,
                         margin={"top": "18mm", "bottom": "18mm", "left": "18mm", "right": "18mm"})
            finally:
                b.close()
    except Exception as e:
        return _res("render", [f"the document couldn't be rendered: {type(e).__name__}: {str(e)[:300]}"])
    ctx.pdfs = [pdf]
    ctx.images += _pdf_pages_to_png(pdf, os.path.join(ctx.work, "render", "pages"), limit=4)
    if o.get("docx", True):
        sandbox.run(["soffice", "--headless", "--norestore", "--convert-to", "docx:MS Word 2007 XML",
                     os.path.basename(pages[0])], ctx.work, timeout=180, cpu=180, mem=4 << 30)
    return _res("render", info="PDF" + (" + DOCX" if os.path.exists(base + ".docx") else ""))


# ── rendered pictures of other outputs ───────────────────────────
def check_images(ctx, o):
    """Pictures the build made (charts, diagrams) exist and aren't blank."""
    probs = []
    found = []
    for pat in o.get("files", ["*.png"]):
        found += _produced(ctx, pat)
    if len(found) < o.get("min", 1):
        probs.append(f"expected at least {o.get('min', 1)} picture(s) matching {o.get('files')}, found {len(found)}")
    try:
        import pymupdf
        for f in found[:6]:
            pix = pymupdf.Pixmap(f)
            if pix.width < 50 or pix.height < 50:
                probs.append(f"{os.path.basename(f)} is only {pix.width}×{pix.height} px")
    except Exception:
        pass
    ctx.images += found[:4]
    return _res("pictures", probs)


def check_svg_to_png(ctx, o):
    """Render an SVG (diagrams) to PNG so it can be reviewed."""
    svgs = _produced(ctx, o.get("file", "*.svg"))
    if not svgs:
        return _res("render", ["no SVG was produced"])
    try:
        import pymupdf
        for s in svgs[:2]:
            with pymupdf.open(s) as d:
                p = os.path.splitext(s)[0] + ".preview.png"
                d[0].get_pixmap(dpi=96).save(p)
                ctx.images.append(p)
    except Exception as e:
        return _res("render", [f"the SVG couldn't be drawn: {e}"])
    return _res("render")


def check_text_output(ctx, o):
    """A produced text file (report.md) exists and has substance."""
    files = _produced(ctx, o.get("file", "report.md"))
    if not files:
        return _res("report", [f"{o.get('file', 'report.md')} wasn't written"])
    words = len(open(files[0], errors="replace").read().split())
    if words < o.get("min_words", 60):
        return _res("report", [f"{os.path.basename(files[0])} has only {words} words"])
    return _res("report", info=f"{words} words")


# ── a second opinion from the model's eyes (soft) ────────────────
def check_vision_review(ctx, o):
    lease = getattr(ctx, "lease", None)
    imgs = ctx.images[: o.get("max_images", 4)]
    if not lease or not imgs or not model_sees(lease.model):
        return _res("review", info="skipped (no pictures, or the model can't see)")
    from core.llm import json_from
    ask = o.get("ask", "Review this design as a demanding professional designer.")
    try:
        text = lease.chat("You review rendered designs. Answer only JSON.",
                          f"{ask}\nWhat was asked: {ctx.task}\n"
                          'Reply {"problems": ["specific, fixable problem with where it is", …]} — at most 5, '
                          "only real problems (cut-off or overlapping text, unreadable colours, empty or cluttered "
                          "areas, misalignment, wrong content). Empty list if it looks professional.",
                          json_mode=True, max_tokens=800, images=imgs, think=False)
    except Exception as e:
        return _res("review", info=f"skipped: {e}")
    data = json_from(text) or {}
    found = [str(p) for p in data.get("problems", []) if str(p).strip()][:5]
    return _res("review", soft=[f"design review: {p}" for p in found])


_SEES: dict = {}


def model_sees(model: str) -> bool:
    if model not in _SEES:
        try:
            import requests
            from core.llm import LLM_ENDPOINT
            caps = requests.post(f"{LLM_ENDPOINT.rstrip('/')}/api/show", json={"model": model}, timeout=10).json()
            _SEES[model] = "vision" in (caps.get("capabilities") or [])
        except Exception:
            _SEES[model] = False
    return _SEES[model]


CHECKS = {
    "command": check_command,
    "log": check_log,
    "office_render": check_office_render,
    "slide_layout": check_slide_layout,
    "document": check_document,
    "html_render": check_html_render,
    "html_document": check_html_document,
    "images": check_images,
    "svg_render": check_svg_to_png,
    "text_output": check_text_output,
    "vision_review": check_vision_review,
}


def run_all(ctx, checks: list) -> list[dict]:
    out = []
    for c in checks:
        fn = CHECKS[c["check"]]
        try:
            out.append(fn(ctx, c))
        except Exception as e:
            out.append(_res(c["check"], [f"the {c['check']} check crashed: {type(e).__name__}: {e}"]))
    return out


def module_present(mod: str) -> bool:
    r = subprocess.run([sandbox.python_exe(), "-c", f"import {mod}"], capture_output=True)
    return r.returncode == 0
