"""
Shared file tree traversal for search, glob and reference analysis.

- by default skips service and generated folders (SKIP_DIRS and any
  virtualenv with pyvenv.cfg);
- inside a git repository respects .gitignore (via `git ls-files`);
- does not follow symlinks/junctions, to stay within allowed_roots and avoid loops;
- honestly reports that a limit was hit (truncated=True).
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from .security import SECRETS_PATH, PathNotAllowedError, is_link as _is_link, resolve_within_allowed
from .shell_utils import run_git

SKIP_DIRS = {
    ".git", "node_modules", "build", ".gradle", "__pycache__", ".venv", "venv", "dist", "out",
    ".idea", ".next", ".nuxt", ".dart_tool", "target", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", "site-packages", "coverage", ".turbo", ".vercel",
}


def is_noise_dir(path: Path) -> bool:
    return path.name in SKIP_DIRS or (path / "pyvenv.cfg").is_file()


def _allowed_file(p: Path) -> bool:
    if not p.is_file():
        return False
    if p.name.lower() == "secrets.json" and str(p.resolve()).lower() == str(SECRETS_PATH).lower():
        return False
    if p.is_symlink():
        try:
            resolve_within_allowed(str(p))
        except PathNotAllowedError:
            return False
    return True


def _git_files(root: Path) -> list[str] | None:
    try:
        res = run_git(["-c", "core.quotepath=false", "ls-files", "-z", "-co", "--exclude-standard"], root, 30)
    except (OSError, TimeoutError):
        return None
    if res["exit_code"] != 0:
        return None
    # empty: the folder is entirely in the parent repository's .gitignore, so walk it the ordinary way
    return [e for e in res["stdout"].split("\0") if e] or None


def walk_files(
    root: Path, limit: int = 20000, *, respect_gitignore: bool = True, include_ignored: bool = False
) -> tuple[list[Path], bool]:
    """Files under root (sorted) and a flag saying the list was cut off by the limit."""
    if root.is_file():
        return [root], False

    listed = _git_files(root) if respect_gitignore and not include_ignored else None
    out: list[Path] = []

    if listed is not None:
        skip: dict[Path, bool] = {}  # a service folder or a link (git on Windows follows junctions)
        for rel in sorted(listed):
            p = root / rel
            parents = [root.joinpath(*Path(rel).parts[: i + 1]) for i in range(len(Path(rel).parts) - 1)]
            for d in parents:
                if d not in skip:
                    skip[d] = is_noise_dir(d) or _is_link(d)
            if any(skip[d] for d in parents):
                continue
            if p.is_dir():  # nested repository or submodule
                if not _is_link(str(p)) and not is_noise_dir(p):
                    sub, cut = walk_files(p, limit - len(out), respect_gitignore=True)
                    out.extend(sub)
                    if cut:
                        return out, True
                continue
            if _allowed_file(p):
                if len(out) >= limit:
                    return out, True
                out.append(p)
        return out, False

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        d = Path(dirpath)
        dirnames[:] = sorted(
            n for n in dirnames
            if not _is_link(os.path.join(dirpath, n))
            and (n != ".git" if include_ignored else not is_noise_dir(d / n))
        )
        for name in sorted(filenames):
            p = d / name
            if _allowed_file(p):
                if len(out) >= limit:
                    return out, True
                out.append(p)
    return out, False


def expand_braces(pattern: str) -> list[str]:
    m = re.search(r"\{([^{}]*)\}", pattern)
    if not m:
        return [pattern]
    out: list[str] = []
    for alt in m.group(1).split(","):
        out.extend(expand_braces(pattern[: m.start()] + alt + pattern[m.end():]))
    return out


def _translate(pattern: str) -> str:
    """glob -> regex where * and ? do not cross '/', and **/ means "zero or more folders"."""
    out, i, n = [], 0, len(pattern)
    while i < n:
        c = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:[^/]*/)*")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[" and (j := pattern.find("]", i + 2)) > 0:
            body = pattern[i + 1: j].replace("\\", "\\\\")
            out.append("[" + ("^" + body[1:] if body.startswith("!") else body) + "]")
            i = j + 1
        else:
            out.append(re.escape(c))
            i += 1
    return "".join(out) + r"\Z"


def glob_matcher(pattern: str):
    """A function (relative_posix_path) -> bool. A pattern without '/' is matched against the file name."""
    compiled = []
    for p in expand_braces(pattern.replace("\\", "/")):
        compiled.append((re.compile(_translate(p), re.IGNORECASE), "/" not in p))

    def match(rel: str) -> bool:
        name = rel.rsplit("/", 1)[-1]
        return any(rx.match(name if by_name else rel) for rx, by_name in compiled)

    return match
