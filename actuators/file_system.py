"""
DEMASCAS — actuators/file_system.py
The Librarian: finding, opening, creating and deleting files and folders (journaled, undoable), and PDF
summaries.
"""

import glob
import os
import re
import subprocess
import time

import ollama
import PyPDF2

from core import llm
from core.utils import resolve_safe_path

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
OLLAMA_MODEL = os.environ.get("DEMASCAS_LLM_MODEL", "qwen3.5:9b")


# ---------------------------------------------------------------------------
# PDF summarization
# ---------------------------------------------------------------------------

_DOC_CHARS = 12000


def document_text(path: str) -> str:
    """A document's text as Markdown — headings, lists and TABLES kept (Microsoft's MarkItDown: PDF, DOCX, PPTX,
    XLSX, HTML, CSV, JSON…). PyPDF2 for PDFs when MarkItDown isn't installed. '' if nothing readable."""
    try:
        from markitdown import MarkItDown
        return (MarkItDown().convert(path).text_content or "").strip()
    except ImportError:
        pass
    except Exception as e:
        print(f"[📄 DOC] MarkItDown couldn't read {os.path.basename(path)}: {e}")
    if path.lower().endswith(".pdf"):
        try:
            with open(path, "rb") as f:
                return "\n".join(p.extract_text() or "" for p in PyPDF2.PdfReader(f).pages).strip()
        except Exception:
            return ""
    return ""


def read_document(path: str, question: str = "") -> str:
    """Read a document (PDF, Word, PowerPoint, Excel, HTML, CSV…) as text. With `question`, the parts about it come
    first. Long documents are cut; ask a question to get the part you need."""
    full = os.path.expanduser((path or "").strip())
    if not full:
        return "[-] No file given."
    if not os.path.isabs(full):
        full = os.path.join(os.path.expanduser("~"), full)
    if not os.path.isfile(full):
        return f"[-] There's no file at {path}. Use find_file to locate it first."
    text = document_text(full)
    if not text:
        return f"[-] I couldn't read any text in {os.path.basename(full)} (it may be scanned images)."
    head = f"{os.path.basename(full)} ({len(text)} characters):\n"
    if question and len(text) > _DOC_CHARS:
        words = {w for w in re.findall(r"[a-z0-9]{3,}", question.lower())}
        parts = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
        ranked = sorted(range(len(parts)), key=lambda i: -sum(w in parts[i].lower() for w in words))
        keep, used = set(), 0
        for i in ranked:
            if used + len(parts[i]) > _DOC_CHARS:
                break
            keep.add(i)
            used += len(parts[i])
        text = "\n\n".join(parts[i] for i in sorted(keep)) + "\n\n[… only the parts about the question]"
    elif len(text) > _DOC_CHARS:
        text = text[:_DOC_CHARS] + f"\n\n[… cut at {_DOC_CHARS} characters — ask with a question for a later part]"
    return head + text


def summarize_latest_pdf() -> str:
    """
    Finds the newest PDF in ~/Downloads, reads the first 3 pages,
    and asks the local LLM for a concise summary.

    Returns:
        A bullet-point summary string, or a failure message.
    """
    print("[*] DEMASCAS is scanning ~/Downloads for the latest PDF...")

    downloads_path = os.path.expanduser("~/Downloads")
    pdf_files = glob.glob(os.path.join(downloads_path, "*.pdf"))

    if not pdf_files:
        return "Failed: No PDF files found in the Downloads folder."

    latest_pdf = max(pdf_files, key=os.path.getctime)
    file_name = os.path.basename(latest_pdf)
    print(f"[*] Found target: '{file_name}'. Extracting text...")

    text_content = document_text(latest_pdf)        # all pages, tables kept (it used to read only the first 3)
    if not text_content.strip():
        return f"Failed: '{file_name}' appears to be empty or contains only images."

    print("[*] Text extracted. Routing to LLM for summarization...")

    summary_prompt = (
        f"Summarize the following document in 3 concise bullet points:\n\n"
        f"{text_content[:10000]}"
    )

    response = ollama.chat(
        model=OLLAMA_MODEL,
        messages=[{'role': 'user', 'content': summary_prompt}],
        options=llm.ollama_options(300, 0),
        keep_alive=llm.KEEP_ALIVE,
    )

    return f"Summary of {file_name}:\n" + response['message']['content']


def list_files_in_folder(folder_path: str = "~/Downloads") -> str:
    """
    Lists files in a given folder, sorted by modification time (newest first).
    Returns up to 20 file names with sizes.

    Args:
        folder_path: Path to the folder (default: ~/Downloads).
                     Supports ~ for home directory.

    Returns:
        A formatted list of file names, or a failure message.
    """
    expanded = os.path.expanduser(folder_path)
    print(f"[*] DEMASCAS is listing files in: {expanded}")

    if not os.path.isdir(expanded):
        return f"Failed: '{folder_path}' is not a valid folder."

    try:
        entries = []
        for name in os.listdir(expanded):
            full = os.path.join(expanded, name)
            if os.path.isfile(full):
                size_mb = os.path.getsize(full) / (1024 * 1024)
                mtime = os.path.getmtime(full)
                entries.append((name, size_mb, mtime))

        if not entries:
            return f"The folder '{folder_path}' is empty."

        # Sort newest first
        entries.sort(key=lambda x: x[2], reverse=True)
        lines = []
        for name, size_mb, _ in entries[:20]:
            if size_mb >= 1.0:
                lines.append(f"  {name} ({size_mb:.1f} MB)")
            else:
                lines.append(f"  {name} ({size_mb*1024:.0f} KB)")

        header = f"Files in {folder_path} ({len(entries)} total, showing newest 20):"
        return header + "\n" + "\n".join(lines)
    except Exception as e:
        return f"Failed to list files: {e}"
# ---------------------------------------------------------------------------
# File creation & deletion (with confirmation enforced by the LLM prompt)
# ---------------------------------------------------------------------------

def create_file(file_path: str, content: str = "") -> str:
    """
    Creates a new file at the given path with optional content.
    Parent directories are created automatically if they don't exist.

    SAFETY: The system prompt instructs the LLM to always ask the user
    for verbal confirmation before calling this tool.

    Args:
        file_path: Absolute or ~-relative path (e.g. '~/Desktop/notes.txt').
        content:   Text to write into the file (default: empty).

    Returns:
        A success/failure message string.
    """
    expanded = os.path.expanduser(file_path)
    print(f"[*] DEMASCAS is creating file: {expanded}")

    try:
        parent = os.path.dirname(expanded)
        if parent:
            os.makedirs(parent, exist_ok=True)

        if os.path.exists(expanded):
            return (f"Refused: '{file_path}' already exists. "
                    "Tell the user and ask if they want to overwrite it.")

        with open(expanded, 'w', encoding='utf-8') as f:
            f.write(content)
        try:
            from core.safety import records
            records.file_created(expanded)  # "undo that" moves it to the Trash
        except Exception:
            pass

        size = os.path.getsize(expanded)
        return f"Success: Created '{file_path}' ({size} bytes)."
    except PermissionError:
        return f"Failed: Permission denied for '{file_path}'."
    except Exception as e:
        return f"Failed to create file: {e}"


def create_folder(folder_path: str) -> str:
    """
    Creates a new folder (directory) at the given path.
    Parent directories are created automatically if they don't exist.

    SAFETY: The system prompt instructs the LLM to always ask the user
    for verbal confirmation before calling this tool.

    Args:
        folder_path: Absolute or ~-relative path (e.g. '~/Downloads/test').

    Returns:
        A success/failure message string.
    """
    expanded = str(resolve_safe_path(folder_path))
    print(f"[*] DEMASCAS is creating folder: {expanded}")

    try:
        if os.path.isdir(expanded):
            return f"Refused: folder '{folder_path}' already exists."
        if os.path.exists(expanded):
            return (f"Refused: '{folder_path}' already exists as a file. "
                    "Tell the user and ask for a different name.")

        os.makedirs(expanded)
        try:
            from core.safety import records
            records.file_created(expanded)
        except Exception:
            pass
        return f"Success: Created folder '{folder_path}'."
    except PermissionError:
        return f"Failed: Permission denied for '{folder_path}'."
    except Exception as e:
        return f"Failed to create folder: {e}"


def delete_file(file_path: str) -> str:
    """
    Deletes a file (or empty directory) at the given path.
    Moves it to the Trash (`gio trash`) so the user can recover it; without gio it's moved into the change folder
    (core/safety) — never deleted outright.

    SAFETY: The system prompt instructs the LLM to always ask the user
    for verbal confirmation before calling this tool.

    Args:
        file_path: Absolute or ~-relative path (e.g. '~/Desktop/notes.txt').

    Returns:
        A success/failure message string.
    """
    expanded = os.path.expanduser(file_path)
    print(f"[*] DEMASCAS is deleting: {expanded}")

    if not os.path.exists(expanded):
        return f"Failed: '{file_path}' does not exist."

    # the Trash, journaled (undo moves it back)
    from core.safety import records
    from core.safety.recipes import path_protected
    if path_protected(expanded):
        return f"Refused: '{file_path}' is part of DEMASCAS or a system folder."
    if os.path.isdir(expanded) and os.listdir(expanded):
        return (f"Refused: '{file_path}' is a non-empty directory. "
                "DEMASCAS won't delete directories with contents.")
    if os.path.exists("/usr/bin/gio"):
        # freedesktop Trash (recoverable from Files → Trash, and by "undo that")
        started = time.time()
        result = subprocess.run(['/usr/bin/gio', 'trash', '--', expanded],
                                capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            records.file_trashed(expanded, started)
            return f"Success: Moved '{file_path}' to Trash. Say 'undo that' to bring it back."
    # No Trash: never a hard delete — it moves into DEMASCAS's undo area
    try:
        records.file_moved_away(expanded)
        return f"Success: Removed '{file_path}' (kept a copy — say 'undo that' to bring it back)."
    except PermissionError:
        return f"Failed: Permission denied for '{file_path}'."
    except Exception as e:
        return f"Failed to delete: {e}"


# ---------------------------------------------------------------------------
# File search & open
# ---------------------------------------------------------------------------

_HOME = os.path.expanduser("~")
_HOME_SEARCH_DEPTH = 4
# Never descend into these — huge and never what the user means by "my file"
_SKIP_DIRS = {"venv", "node_modules", "__pycache__", "site-packages", "snap"}


def _norm_name(name: str) -> str:
    """Lowercase and drop separators so 'lab_briefing' matches 'Lab Briefing'."""
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def _walk_matches(top: str, partial_norm: str, ext_lower: str | None,
                  is_generic: bool, max_depth: int | None = None,
                  limit: int = 50) -> list[dict]:
    """Walk `top` collecting files that match the (normalized) name/extension."""
    matches = []
    top_depth = top.rstrip(os.sep).count(os.sep)
    for root, dirs, files in os.walk(top):
        # Prune hidden and junk directories below the search root (the root
        # itself may be inside one, e.g. ~/.config)
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in _SKIP_DIRS]
        if max_depth is not None and root.count(os.sep) - top_depth >= max_depth:
            dirs[:] = []
        for fname in files:
            if fname.startswith("."):
                continue
            name_lower = fname.lower()
            if ext_lower and not name_lower.endswith("." + ext_lower):
                continue
            if not is_generic and partial_norm not in _norm_name(fname):
                continue

            full_path = os.path.join(root, fname)
            try:
                size_bytes = os.path.getsize(full_path)
            except OSError:
                size_bytes = 0
            matches.append({
                "name": fname,
                "path": full_path,
                "size_mb": round(size_bytes / (1024 * 1024), 2),
            })
            if len(matches) >= limit:
                return matches
    return matches


def find_file(folder: str, partial_name: str, extension: str = None) -> dict:
    """
    Recursively searches `folder` for files whose name contains `partial_name`.
    If `extension` is provided (e.g. "pdf", "pptx"), filter to that type only.
    Returns: {"found": True/False, "matches": [...], "count": int, "first_match_path": str|None}

    Path resolution: Uses resolve_safe_path() to fix hallucinated usernames.
    Generic name handling: If partial_name is generic (empty, "file", "a", etc.),
    lists all files of the given extension instead of searching for a literal name.
    """
    # ── Generic/blocklist names — trigger "list all" mode ────────
    GENERIC_NAME_BLOCKLIST = {
        "file", "a", "the", "my", "this", "that", "it",
        "pdf", "ppt", "doc", "docx", "pptx", "xls", "xlsx",
        "mp4", "mp3", "zip", "txt", "jpg", "png", "csv",
        "document", "presentation", "spreadsheet", "image",
    }

    try:
        real_folder = resolve_safe_path(folder)
        expanded = str(real_folder)
        print(f"[*] find_file: resolved '{folder}' → '{expanded}'")

        if not os.path.isdir(expanded):
            return {
                "success": False, "found": False, "matches": [], "count": 0,
                "first_match_path": None,
                "error_type": "folder_not_found",
                "message": f"Folder not found: '{folder}'. Use folder='~/Downloads' not a full path with username.",
                "suggestion": "Retry with folder='~/Downloads'",
            }

        # ── Determine search mode ────────────────────────────────
        clean_name = (partial_name or "").strip()
        is_generic = not clean_name or clean_name.lower() in GENERIC_NAME_BLOCKLIST
        partial_lower = "" if is_generic else clean_name.lower()
        ext_lower = extension.lower().lstrip(".") if extension else None

        partial_norm = _norm_name(partial_lower)
        if not partial_norm:
            is_generic = True
        matches = _walk_matches(expanded, partial_norm, ext_lower, is_generic)
        searched = folder

        # Nothing in the requested folder — widen to the whole home folder
        # (the model often guesses the wrong folder, e.g. ~/Documents for a
        # file that sits in ~).
        if not matches and not is_generic \
                and os.path.realpath(expanded) != os.path.realpath(_HOME):
            matches = _walk_matches(_HOME, partial_norm, ext_lower, is_generic,
                                    max_depth=_HOME_SEARCH_DEPTH)
            if matches:
                searched = "~ (home folder)"
                print(f"[*] find_file: not in '{folder}', found in home folder")

        # Sort by relevance: exact name match first, then by size descending
        if not is_generic and partial_lower:
            matches.sort(key=lambda m: (
                0 if partial_norm == _norm_name(m["name"].rsplit(".", 1)[0]) else 1,
                -m["size_mb"]
            ))
        else:
            # In generic mode, sort newest-first by modification time
            matches.sort(key=lambda m: os.path.getmtime(m["path"]) if os.path.exists(m["path"]) else 0, reverse=True)

        top = matches[:5]
        first_path = top[0]["path"] if top else None

        if is_generic:
            ext_label = f".{ext_lower}" if ext_lower else "all types"
            if top:
                names = [m["name"] for m in top]
                msg = (f"No specific filename given. Found {len(matches)} file(s) "
                       f"({ext_label}) in {folder}: {', '.join(names)}. Which one?")
            else:
                msg = f"No files of type {ext_label} found in {folder}."
        else:
            if top:
                msg = (f"Found {len(matches)} file(s) matching '{partial_name}'"
                       + (f" with extension .{ext_lower}" if ext_lower else "")
                       + f" in {searched}.")
            else:
                msg = (f"No files matching '{partial_name}' found in {folder} "
                       "or anywhere in the home folder. Tell the user — do NOT guess a path.")

        return {
            "success": True,
            "found": len(top) > 0,
            "matches": top,
            "count": len(matches),
            "first_match_path": first_path,
            "message": msg,
        }
    except Exception as e:
        return {
            "success": False, "found": False, "matches": [], "count": 0,
            "first_match_path": None,
            "error_type": "exception",
            "message": f"Error searching files: {e}",
        }


def open_file(file_path: str) -> dict:
    """
    Opens any file with the default application for its type
    (`gio open`) and brings that application forward.
    Uses resolve_safe_path() to fix hallucinated usernames.
    Returns: {"success": True/False, "message": str}
    """
    try:
        resolved = resolve_safe_path(file_path)
        expanded = str(resolved)
        print(f"[*] open_file: resolved '{file_path}' → '{expanded}'")

        if not os.path.exists(expanded):
            # The model often invents a path for a real file — look for the
            # same filename anywhere in the home folder before giving up.
            base = os.path.basename(expanded)
            stem, ext = os.path.splitext(base)
            ext_lower = ext.lower().lstrip(".") or None
            hits = _walk_matches(_HOME, _norm_name(stem), ext_lower, False,
                                 max_depth=_HOME_SEARCH_DEPTH, limit=5) if _norm_name(stem) else []
            exact = [h for h in hits if h["name"].lower() == base.lower()]
            if len(exact) == 1:
                expanded = exact[0]["path"]
                print(f"[*] open_file: '{file_path}' not found, using '{expanded}'")
            else:
                # Offer the newest real files of the same type instead
                candidates = hits or (_walk_matches(_HOME, "", ext_lower, True,
                                                    max_depth=_HOME_SEARCH_DEPTH)
                                      if ext_lower else [])
                candidates.sort(key=lambda m: os.path.getmtime(m["path"]), reverse=True)
                msg = f"File not found: '{file_path}'. Do NOT guess another path."
                if candidates:
                    msg += (" Real files that may be what the user meant: "
                            + "; ".join(c["path"] for c in candidates[:5])
                            + ". Ask the user which one, or open it if one clearly matches their request.")
                else:
                    msg += " Use find_file with part of the name the user said."
                return {"success": False, "message": msg}

        cmd = ["/usr/bin/gio", "open", expanded] if os.path.exists("/usr/bin/gio") else ["xdg-open", expanded]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            fname = os.path.basename(expanded)
            # Wayland doesn't bring the opened app forward by itself
            from actuators.system_control_linux import focus_default_app
            app_name = focus_default_app(expanded)
            if app_name:
                return {"success": True, "message": f"Opened '{fname}' in {app_name}."}
            return {"success": True,
                    "message": f"Opened '{fname}' with its default application."}
        else:
            return {"success": False,
                    "message": f"Failed to open '{file_path}': {result.stderr.strip()}"}
    except subprocess.TimeoutExpired:
        return {"success": False,
                "message": f"Timed out opening '{file_path}'."}
    except Exception as e:
        return {"success": False,
                "message": f"Error opening file: {e}"}


# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# File-watcher daemon (Observer pattern)
# ---------------------------------------------------------------------------


