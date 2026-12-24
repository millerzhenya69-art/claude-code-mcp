"""HTTP requests: check your own APIs and sites without fiddling with curl in PowerShell."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Optional
from urllib.parse import urlparse

from core.app import mcp
from core.logging_utils import safe_tool

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


@mcp.tool(
    description=(
        "HTTP(S) request: returns status, headers, body (truncated at max_bytes) and elapsed time. "
        "Redirects are not followed (see the Location header). Modifying methods (POST/PUT/PATCH/DELETE) "
        "to external hosts require confirm=true, only after the user's consent."
    )
)
@safe_tool
def http_request(
    url: str,
    method: str = "GET",
    headers: Optional[dict] = None,
    body: Optional[str] = None,
    json_body: Optional[dict] = None,
    timeout_s: int = 30,
    max_bytes: int = 20000,
    confirm: bool = False,
) -> dict:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("A full URL with http:// or https:// is required")
    method = method.upper()
    if method not in ("GET", "HEAD", "OPTIONS") and parsed.hostname not in _LOCAL_HOSTS and not confirm:
        raise ValueError(f"{method} to external host {parsed.hostname} requires confirm=true.")

    req_headers = {"User-Agent": "claude-code-mcp", **{str(k): str(v) for k, v in (headers or {}).items()}}
    data = body.encode("utf-8") if body is not None else None
    if json_body is not None:
        data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")

    max_bytes = max(1, min(max_bytes, 200_000))
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    started = time.monotonic()
    try:
        resp = urllib.request.build_opener(_NoRedirect()).open(req, timeout=max(1, min(timeout_s, 150)))
    except urllib.error.HTTPError as e:
        resp = e  # 3xx/4xx/5xx is a response too
    except (urllib.error.URLError, TimeoutError) as e:
        raise ValueError(f"Request failed: {getattr(e, 'reason', e)}") from e
    with resp:
        raw = resp.read(max_bytes + 1)
        return {
            "status": resp.status if hasattr(resp, "status") else resp.code,
            "headers": dict(resp.headers.items()),
            "body": raw[:max_bytes].decode("utf-8", errors="replace"),
            "truncated": len(raw) > max_bytes,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
