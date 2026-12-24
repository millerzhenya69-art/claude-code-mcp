"""
Append-only action log (who called what, with which result), so that you
can see what agents actually did without re-reading the whole chat
transcript. Plus the @safe_tool decorator, which:

1) guarantees that no tool can bring down the whole server process:
   an error always becomes readable text returned to Claude instead of
   an unhandled exception that kills the stdio loop;
2) CRITICAL: runs the tool body in a separate thread (anyio.to_thread
   .run_sync) rather than directly in the server's event loop.

Why item 2 is mandatory: the MCP SDK itself (mcp.server.fastmcp) calls
SYNCHRONOUS tool functions directly inside the async handler:
`FuncMetadata.call_fn_with_arg_validation` does literally `return
fn(**args)` without moving to a thread. So any blocking call
(subprocess.run, PowerShell, git, etc.) would freeze the WHOLE server event
loop for as long as it runs, including the handling of ANY other concurrent
requests, even from other agents/clients. That is exactly what was
observed in a live test: `git_status` hung because several agents competed
for git index.lock, and this froze claude-code-mcp entirely, while
pc-control (a separate Node process) kept responding.
Wrapping with to_thread.run_sync solves this architecturally for ALL tools
at once, rather than with one-off patches for each.
"""

from __future__ import annotations

import functools
import json
import os
import re
import threading
import time
import traceback
from datetime import datetime, timezone

import anyio

from .config import CONFIG


_SECRET_KEY = re.compile(r"pass(word|wd)?$|secret|token|api[_-]?key|authorization|cookie", re.IGNORECASE)
_SECRET_PATTERNS = (
    (re.compile(r"\b(sk|rk|pk)-[A-Za-z0-9_-]{16,}"), "***"),
    (re.compile(r"\b(gh[pousr]_|github_pat_|hf_|xox[abpr]-|AIza)[A-Za-z0-9_-]{16,}"), "***"),
    (re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"), "***"),  # Telegram bot token
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1***"),
    (re.compile(r"(?i)((?:password|passwd|secret|token|api[_-]?key)[\w-]*['\"]?\s*[=:]\s*['\"]?)(?!(?<!['\"])[A-Za-z_][\w.]*[(\[])[^\s'\",;&}]{4,}"), r"\1***"),
)
# file contents are not written to the log, only their size
_BULKY_KEYS = {"content", "new_text", "new_str", "old_str", "diff", "body", "json_body"}


_LITERAL_SECRETS: set[str] = set()


def register_secret(value: str) -> None:
    """Exact key values: masked in logs and errors regardless of their format."""
    if value and len(value) >= 8:
        _LITERAL_SECRETS.add(value)


def redact(text: str) -> str:
    for secret in _LITERAL_SECRETS:
        text = text.replace(secret, "***")
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def _summarize(value, max_len: int = 200):
    if isinstance(value, str):
        value = redact(value)
        return f"{value[:max_len]}...({len(value)} chars)" if len(value) > max_len else value
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if v and _SECRET_KEY.search(str(k)):
                out[k] = "***"
            elif v and str(k) in _BULKY_KEYS:
                out[k] = f"<{len(str(v))} chars>"
            else:
                out[k] = _summarize(v, max_len)
        return out
    if isinstance(value, (list, tuple)):
        return [_summarize(v, max_len) for v in value[:20]]
    return value


def _rotate(path) -> None:
    if CONFIG.log_max_bytes <= 0 or not path.exists() or path.stat().st_size < CONFIG.log_max_bytes:
        return
    if CONFIG.log_backups <= 0:
        path.unlink()
        return
    for i in range(CONFIG.log_backups, 0, -1):
        src = path if i == 1 else path.with_name(f"{path.name}.{i - 1}")
        if src.exists():
            os.replace(src, path.with_name(f"{path.name}.{i}"))


_LOG_LOCK = threading.Lock()


def log_action(line: str) -> None:
    entry = f"[{datetime.now(timezone.utc).isoformat()}] {line}\n"
    try:
        with _LOG_LOCK:
            CONFIG.log_file.parent.mkdir(parents=True, exist_ok=True)
            try:
                _rotate(CONFIG.log_file)
            except OSError:
                pass  # the file is busy (editor, antivirus): keep writing to the current one
            with CONFIG.log_file.open("a", encoding="utf-8") as f:
                f.write(entry)
    except OSError:
        # logging must never break a tool call
        pass


def _args_str(args, kwargs) -> str:
    summary = _summarize(kwargs) if kwargs else _summarize(args)
    try:
        return json.dumps(summary, ensure_ascii=False)
    except TypeError:
        return str(summary)


# errors whose message says it all, so a traceback would only waste tokens
_EXPECTED_ERRORS = (ValueError, OSError, RuntimeError)


def safe_tool(func):
    """
    Decorator for tool functions. A function registered with @mcp.tool()
    becomes an async wrapper that:
    - runs the original (synchronous) function in a worker thread via
      anyio.to_thread.run_sync, WITHOUT blocking the server event loop, so
      parallel calls (including long git/PowerShell operations)
      do not freeze each other or any other concurrent requests;
    - logs OK/FAILED with the arguments;
    - turns any exception into a RuntimeError with a readable message
      (the MCP SDK returns it as an ordinary text tool-error result
      instead of dropping the connection).
    """

    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        call = functools.partial(func, *args, **kwargs)
        started = time.monotonic()
        try:
            # abandon_on_cancel=True: if the client cancels a request (notifications/cancelled, e.g. on its own
            # timeout), the waiting task is cancelled IMMEDIATELY and the worker thread finishes on its own. Without this
            # run_sync is not cancellable: the thread finished later, the server tried to answer an already cancelled
            # request and crashed with AssertionError "Request already responded to" (the whole MCP process).
            result = await anyio.to_thread.run_sync(call, abandon_on_cancel=True)
        except Exception as e:  # noqa: BLE001 — deliberately broad catch
            log_action(
                f"{func.__name__} FAILED ({time.monotonic() - started:.2f}s) "
                f"{_args_str(args, kwargs)} :: {redact(str(e))[:1000]}"
            )
            tail = "" if isinstance(e, _EXPECTED_ERRORS) or type(e).__name__ == "PathNotAllowedError" else (
                f"\n---\n{traceback.format_exc(limit=3)}"
            )
            raise RuntimeError(f"{func.__name__} failed: {e}{tail}") from e
        log_action(f"{func.__name__} OK ({time.monotonic() - started:.2f}s) {_args_str(args, kwargs)}")
        return result

    return wrapper
