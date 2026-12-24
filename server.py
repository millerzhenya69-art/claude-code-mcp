#!/usr/bin/env python
"""
claude_code_mcp — a unified MCP server for Claude agents on this PC.
It merges and replaces pc-control-mcp (JS) and veyra-project (Python),
porting all functionality to a single reliable Python codebase with shared
security/logging modules instead of duplicating logic across two servers.

Launch (as specified in claude_desktop_config.json):
    python.exe C:\\path\\to\\claude-code-mcp\\server.py

Configuration lives in config.json next to this file (allowed_roots, projects,
limits, etc.). See README.md.
"""

from __future__ import annotations

import sys
from pathlib import Path

# The Windows console/stdio may default to a legacy code page (such as cp1251)
# rather than UTF-8. Without an explicit reconfigure, any tool returning
# emoji or rare Unicode characters (e.g. project_tree) would fail with
# UnicodeEncodeError when writing to stdout/stderr. Fix it in one place,
# before any other imports.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 — must never break startup
            pass

# Allows running `python server.py` from any directory and still
# finding the core/ and tools/ packages next to this file.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.app import mcp  # noqa: E402

# Importing the tool modules registers their @mcp.tool() functions on the shared `mcp`.
# Import order does not matter: the decorators simply accumulate tools.
import tools.fs_tools  # noqa: E402,F401
import tools.git_tools  # noqa: E402,F401
import tools.system_tools  # noqa: E402,F401
import tools.project_tools  # noqa: E402,F401
import tools.job_tools  # noqa: E402,F401
import tools.batch_tools  # noqa: E402,F401
import tools.net_tools  # noqa: E402,F401
import tools.agent_tools  # noqa: E402,F401


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
