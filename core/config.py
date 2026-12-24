"""
Configuration loading for claude_code_mcp.

Priority:
1. The path from the CLAUDE_MCP_CONFIG environment variable (if set).
2. config.json next to this package.
3. Built-in defaults (if the file is missing, the server must not crash).

The CLAUDE_MCP_ALLOWED_ROOTS environment variable (';'-separated) adds
allowed directories on top of those in config.json,
which lets you extend access from claude_desktop_config.json
without editing config.json itself.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

_PACKAGE_DIR = Path(__file__).resolve().parent.parent

_DEFAULTS: dict[str, Any] = {
    "allowed_roots": [str(Path.home())],
    "allowed_download_hosts": ["github.com", "raw.githubusercontent.com"],
    "max_read_bytes": 1024 * 1024,
    "max_download_bytes": 100 * 1024 * 1024,
    "log_file": str(_PACKAGE_DIR / "actions.log"),
    "command_timeout_ms": 120000,
    "max_call_seconds": 50,
    "default_project": None,
    "projects": {},
    "log_max_bytes": 5 * 1024 * 1024,
    "log_backups": 3,
}


def _config_path() -> Path:
    env_path = os.environ.get("CLAUDE_MCP_CONFIG")
    if env_path:
        return Path(env_path)
    return _PACKAGE_DIR / "config.json"


def _load_raw() -> dict[str, Any]:
    path = _config_path()
    if not path.exists():
        return dict(_DEFAULTS)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001 — config must never crash the server
        raise RuntimeError(f"claude_code_mcp: failed to read config.json ({path}): {e}") from e
    merged = dict(_DEFAULTS)
    merged.update(data)
    return merged


class Config:
    """Immutable configuration snapshot, loaded once at startup."""

    def __init__(self) -> None:
        raw = _load_raw()

        extra_roots = [
            r for r in os.environ.get("CLAUDE_MCP_ALLOWED_ROOTS", "").split(";") if r.strip()
        ]
        roots = list(raw.get("allowed_roots") or [])
        roots.extend(extra_roots)
        # resolve + dedupe, preserving order
        seen: set[str] = set()
        self.allowed_roots: list[Path] = []
        for r in roots:
            p = Path(r).resolve()
            key = str(p).lower()
            if key not in seen:
                seen.add(key)
                self.allowed_roots.append(p)

        self.allowed_download_hosts: list[str] = [
            h.lower() for h in (raw.get("allowed_download_hosts") or [])
        ]
        self.max_read_bytes: int = int(raw.get("max_read_bytes", _DEFAULTS["max_read_bytes"]))
        self.max_download_bytes: int = int(
            raw.get("max_download_bytes", _DEFAULTS["max_download_bytes"])
        )
        self.log_file: Path = Path(
            os.environ.get("CLAUDE_MCP_LOG_FILE", raw.get("log_file", _DEFAULTS["log_file"]))
        )
        self.command_timeout_ms: int = int(
            raw.get("command_timeout_ms", _DEFAULTS["command_timeout_ms"])
        )
        # cap on synchronous waiting in one call: by default the MCP client drops a request after about 60 s
        self.max_call_seconds: int = max(5, min(int(raw.get("max_call_seconds", _DEFAULTS["max_call_seconds"])), 55))
        self.log_max_bytes: int = int(raw.get("log_max_bytes", _DEFAULTS["log_max_bytes"]))
        self.log_backups: int = int(raw.get("log_backups", _DEFAULTS["log_backups"]))
        self.subagents: dict[str, Any] = raw.get("subagents") or {}
        self.default_project: str | None = raw.get("default_project")
        self.projects: dict[str, dict[str, Any]] = raw.get("projects") or {}
        self.config_path = _config_path()

    def project(self, name: str | None) -> dict[str, Any]:
        key = name or self.default_project
        if not key:
            raise ValueError(
                "No project specified and no default_project in config.json. "
                f"Available projects: {', '.join(self.projects) or '(none)'}"
            )
        if key not in self.projects:
            raise ValueError(
                f"Unknown project '{key}'. Available: {', '.join(self.projects) or '(none)'}. "
                "Add it to config.json -> projects."
            )
        return self.projects[key]

    def project_root(self, name: str | None) -> Path:
        return Path(self.project(name)["root"])


CONFIG = Config()
