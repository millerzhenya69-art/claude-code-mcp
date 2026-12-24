"""
Path validation: everything must be inside allowed_roots.

ONLY the real path is compared (after resolving `..`, symlinks and junctions).
There is deliberately no comparison of the path "as written": that is what allowed
escaping the roots via `C:\\allowed\\..\\..\\Windows`.

In addition:
- resolve_for_write: the server config, its log and claude_desktop_config.json
  can only be modified with an explicit allow_protected=true;
- ensure_removable: a root, its parent or the server's own folder
  cannot be deleted or moved.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

from .config import CONFIG

SERVER_DIR = Path(__file__).resolve().parent.parent
# Sub-agent API keys. No file tool can access this file (no reading, writing or copying):
# otherwise its contents would end up in the conversation with Claude. Only core/llm.py reads it.
SECRETS_PATH = SERVER_DIR / "secrets.json"


class PathNotAllowedError(Exception):
    pass


def is_under(child: Path, root: Path) -> bool:
    """child == root or lies inside it (case-insensitive on Windows)."""
    try:
        child.relative_to(root)
        return True
    except ValueError:
        return False


def resolve_within_allowed(raw_path: str, must_exist: bool = False) -> Path:
    """Returns the real absolute path or raises PathNotAllowedError."""
    if not str(raw_path).strip():
        raise PathNotAllowedError("Empty path")
    p = Path(raw_path)
    # "file.txt::$DATA" and other NTFS streams would bypass file-name checks
    if os.name == "nt" and any(":" in part for part in p.parts[1 if p.anchor else 0:]):
        raise PathNotAllowedError(f"A colon in a name (NTFS streams) is not supported: {raw_path}")
    if not p.is_absolute():
        p = Path.cwd() / p
    try:
        resolved = p.resolve()
    except (OSError, RuntimeError) as e:
        raise PathNotAllowedError(f"Failed to resolve path {p}: {e}") from e

    if not any(is_under(resolved, root) for root in CONFIG.allowed_roots):
        roots_str = ", ".join(str(r) for r in CONFIG.allowed_roots)
        raise PathNotAllowedError(
            f"Path is outside the allowed directories: {resolved}\nAllowed: {roots_str}"
        )
    if str(resolved).lower() == str(SECRETS_PATH).lower():
        raise PathNotAllowedError("secrets.json (API keys) is not accessible to file tools.")
    if must_exist and not resolved.exists():
        raise FileNotFoundError(f"Path does not exist: {resolved}")
    return resolved


_SERVER_PROTECTED_NAMES = {"config.json", "requirements.txt"}


def is_protected(p: Path) -> bool:
    if p.name.lower() == "claude_desktop_config.json":
        return True
    # the server's own code and config: otherwise an agent could weaken its own checks
    if is_under(p, SERVER_DIR) and (p.suffix.lower() == ".py" or p.name.lower() in _SERVER_PROTECTED_NAMES):
        return True
    for special in (CONFIG.config_path, CONFIG.log_file):
        try:
            target = Path(special).resolve()
            # samefile catches 8.3 short names, hard links and other "alternative names"
            if p == target or (p.exists() and target.exists() and os.path.samefile(p, target)):
                return True
        except OSError:
            continue
    return False


def ensure_writable(p: Path, allow_protected: bool = False) -> None:
    if not allow_protected and is_protected(p):
        raise PathNotAllowedError(
            f"{p} is a protected file (access settings or server log). Modify it only "
            "after the user's explicit consent, passing allow_protected=true."
        )


def resolve_for_write(raw_path: str, allow_protected: bool = False, must_exist: bool = False) -> Path:
    p = resolve_within_allowed(raw_path, must_exist=must_exist)
    ensure_writable(p, allow_protected)
    return p


def ensure_removable(p: Path) -> None:
    """Protects whole roots and the server itself from being deleted or moved."""
    for root in CONFIG.allowed_roots:
        if is_under(root, p):
            raise PathNotAllowedError(
                f"{p} is an allowed root (or contains one); it cannot be deleted or moved."
            )
    if is_under(SERVER_DIR, p):
        raise PathNotAllowedError(f"{p} contains the MCP server itself; it cannot be deleted or moved.")
    ensure_writable(p)
    if p.is_dir():
        for special in (CONFIG.config_path, CONFIG.log_file):
            if is_under(Path(special).resolve(), p):
                raise PathNotAllowedError(f"{p} contains the protected file {special}; use allow_protected.")
        for n, (dirpath, dirnames, filenames) in enumerate(os.walk(p)):
            if "claude_desktop_config.json" in (f.lower() for f in filenames):
                raise PathNotAllowedError(f"{p} contains claude_desktop_config.json, which is a protected file.")
            if n > 5000:
                raise PathNotAllowedError(f"{p}: too many nested folders to check safely.")


def is_link(path) -> bool:
    """symlink or junction."""
    isjunction = getattr(os.path, "isjunction", None)
    return os.path.islink(path) or bool(isjunction and isjunction(path))


def stat_safe(p: Path) -> dict | None:
    try:
        st = p.stat()
    except OSError:
        return None
    if p.is_dir():
        kind = "directory"
    elif p.is_file():
        kind = "file"
    else:
        kind = "other"
    return {
        "path": str(p),
        "type": kind,
        "size": st.st_size,
        "modified": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
    }
