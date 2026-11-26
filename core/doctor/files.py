"""Broken files: dangling links, app launchers whose program is gone, and DEMASCAS's own parts."""

from __future__ import annotations

import glob
import re
import os
import shlex
import shutil
import time

import requests

from core.doctor import ROOT, check, finding, fix

_SKIP_DIRS = {".cache", "Trash", "node_modules", ".git", "venv", ".venv", "site-packages", ".steam", "snap",
              ".var", ".local/share/Steam", ".mozilla", ".config/BraveSoftware", ".rustup", ".cargo", "target",
              ".npm", ".ollama", "proc",
              # toolchains and package managers keep their own links (a conda package cache has dangling ones by
              # design) — repairing them is the tool's job, deleting them can break it
              "anaconda3", "miniconda3", "miniforge3", "mambaforge", ".conda", ".pyenv", ".nvm", ".sdkman", ".gradle",
              ".m2", ".arduino15", ".platformio", "Android", "go", ".julia", ".local/lib", ".local/share/pnpm",
              ".vscode", ".vscode-server", ".wine", "ros2_ws", "catkin_ws"}


# Links that point nowhere on purpose: Chromium/Electron apps' "this profile is in use" locks. Deleting one while
# the app runs lets a second copy open the same profile.
_BY_DESIGN = {"SingletonLock", "SingletonCookie", "SingletonSocket", "lock", ".lock", "parent.lock"}


def broken_links(top: str, budget_s: float = 4.0, max_depth: int = 6) -> tuple[list[str], bool]:
    """Symlinks under `top` whose target is gone. (links, finished) — stops after budget_s."""
    found, deadline = [], time.monotonic() + budget_s
    base = top.rstrip("/").count("/")
    for root, dirs, files in os.walk(top, followlinks=False):
        if time.monotonic() > deadline:
            return found, False
        rel = os.path.relpath(root, top)
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and f"{rel}/{d}".lstrip("./") not in _SKIP_DIRS]
        if root.count("/") - base >= max_depth:
            dirs[:] = []
        for name in files + [d for d in dirs]:
            p = os.path.join(root, name)
            if os.path.islink(p) and not os.path.exists(p) and name not in _BY_DESIGN:
                found.append(p)
    return found, True


@check("files")
def dangling_links() -> list[dict]:
    links, finished = broken_links(os.path.expanduser("~"))
    extra, _ = broken_links("/usr/local/bin", budget_s=1)
    links += extra
    if not links:
        return []
    shown = "\n".join(f"{p} -> {os.readlink(p)}" for p in links[:30])
    user_links = [p for p in links if p.startswith(os.path.expanduser("~"))]
    return [finding("broken_links", "files", "info",
                    f"{len(links)} broken shortcut{'s' if len(links) != 1 else ''} (links to missing files)",
                    "They point at files that were moved or deleted." + ("" if finished else " (Home folder partly scanned.)"),
                    evidence=shown,
                    fix=fix("Remove the broken links in your home folder",
                            "rm -- " + " ".join(shlex.quote(p) for p in user_links[:50]), risk="moderate",
                            verify="find ~ -maxdepth 6 -xtype l -not -path '*/.cache/*' -print -quit",
                            done_when="nothing is printed") if user_links else None)]


def _exec_program(desktop_file: str) -> str | None:
    """The program a .desktop entry runs (None for entries without Exec)."""
    try:
        with open(desktop_file, errors="replace") as fh:
            for line in fh:
                if line.startswith("[") and line.strip() != "[Desktop Entry]":
                    break
                if line.startswith("Exec="):
                    try:
                        argv = shlex.split(line[5:].strip())
                    except ValueError:
                        return None
                    while argv and (argv[0] == "env" or "=" in argv[0]):
                        argv = argv[1:]
                    return argv[0] if argv else None
    except OSError:
        return None
    return None


def missing_launchers(paths: list[str]) -> list[tuple[str, str]]:
    out = []
    for p in paths:
        prog = _exec_program(p)
        if not prog or prog.startswith("%"):
            continue
        ok = os.path.exists(prog) if os.path.isabs(prog) else bool(shutil.which(prog))
        if not ok:
            out.append((p, prog))
    return out


def newer_copy(prog: str) -> str | None:
    """LM-Studio-0.4.20-1-x64.AppImage is gone but LM-Studio-0.4.25-1-x64.AppImage sits next to it → that one."""
    d, base = os.path.split(prog)
    stem = re.split(r"[-_. ]v?\d", base, maxsplit=1)[0]
    ext = os.path.splitext(base)[1]
    if len(stem) < 3 or not os.path.isdir(d):
        return None
    cands = [os.path.join(d, f) for f in os.listdir(d) if f.startswith(stem) and f.endswith(ext) and f != base]
    cands = [c for c in cands if os.path.isfile(c) and (os.access(c, os.X_OK) or c.endswith(".AppImage"))]
    return max(cands, key=os.path.getmtime) if cands else None


@check("files")
def broken_launchers() -> list[dict]:
    user = missing_launchers(glob.glob(os.path.expanduser("~/.local/share/applications/*.desktop")))
    if not user:
        return []
    moved = [(p, prog, newer_copy(prog)) for p, prog in user]
    if all(new for _, _, new in moved):
        names = ", ".join(os.path.basename(p)[:-8] for p, _, _ in moved[:5])
        cmd = " && ".join(f"sed -i {shlex.quote('s|' + prog + '|' + new + '|g')} -- {shlex.quote(p)}"
                          + (f" && chmod +x -- {shlex.quote(new)}" if not os.access(new, os.X_OK) else "")
                          for p, prog, new in moved)
        return [finding("broken_launchers", "files", "warning",
                        f"App shortcut{'s' if len(moved) != 1 else ''} still start{'' if len(moved) != 1 else 's'} "
                        f"a version you replaced: {names}",
                        "The program was updated (a newer download sits next to the old name), but the menu entry "
                        "still points at the old file, so it does nothing when clicked.",
                        evidence="\n".join(f"{p}: runs {prog} (gone) — newer: {new}" for p, prog, new in moved),
                        fix=fix("Point the shortcuts at the new version", cmd, risk="safe",
                                verify="grep -h ^Exec= " + " ".join(shlex.quote(p) for p, _, _ in moved),
                                done_when="the Exec lines name the new files"))]
    names = ", ".join(os.path.basename(p)[:-8] for p, _ in user[:5])
    return [finding("broken_launchers", "files", "warning",
                    (f"{len(user)} app shortcuts start programs that no longer exist" if len(user) != 1
                     else "An app shortcut starts a program that no longer exists"),
                    f"In your app menu: {names}. They do nothing when clicked.",
                    evidence="\n".join(f"{p}: runs {prog}" for p, prog in user),
                    fix=fix("Move the broken app shortcuts out of the menu",
                            "mkdir -p ~/.local/share/applications/broken && mv -- "
                            + " ".join(shlex.quote(p) for p, _ in user) + " ~/.local/share/applications/broken/",
                            risk="safe", verify="ls ~/.local/share/applications/broken",
                            done_when="the moved shortcuts are listed"))]


@check("files")
def demascas_parts() -> list[dict]:
    """DEMASCAS's own models and services."""
    out = []
    models = os.path.join(ROOT, "daemon-rs", "models")
    for name, path in (("speech recognition", "ggml-small-q5_1.bin"), ("voice", "kokoro-multi-lang-v1_0/model.onnx"),
                       ("wake word", "sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01/tokens.txt")):
        if not os.path.exists(os.path.join(models, path)):
            out.append(finding(f"demascas_model:{path}", "files", "warning", f"DEMASCAS's {name} model is missing",
                               fix=fix("Download the models again", f"cd {ROOT} && ./scripts/build.sh", risk="safe")))
    try:
        r = requests.get("http://127.0.0.1:11434/api/tags", timeout=2)
        have = {m["name"] for m in r.json().get("models", [])}
        want = os.environ.get("DEMASCAS_LLM_MODEL", "qwen3.5:9b")
        if want not in have:
            out.append(finding("demascas_llm_missing", "files", "warning", f"DEMASCAS's language model {want} isn't installed",
                               fix=fix(f"Download {want}", f"ollama pull {want}", risk="safe",
                                       verify="ollama list", done_when=f"{want} is listed")))
    except (requests.RequestException, ValueError):
        out.append(finding("ollama_down", "files", "warning", "Ollama isn't running, so DEMASCAS can't think",
                           fix=fix("Start Ollama", "systemctl start ollama", needs_root=True,
                                   verify="systemctl is-active ollama", done_when="it prints 'active'")))
    return out
