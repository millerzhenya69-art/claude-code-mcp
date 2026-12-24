"""
LLM clients for sub-agents: Gemini (Google AI Studio) and any OpenAI-compatible API.

Keys are stored in secrets.json next to the server ({"provider-name": "key"}); the file is closed to all file
tools (see core/security.py). The provider list, models and limits are in config.json, section "subagents".
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from urllib.parse import urlparse

from .config import CONFIG
from .logging_utils import redact, register_secret
from .security import SECRETS_PATH

GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class LLMError(Exception):
    def __init__(self, message: str, retryable: bool = False, retry_after: float = 0) -> None:
        super().__init__(redact(message))
        self.retryable = retryable
        self.retry_after = retry_after  # how many seconds the server asks us to wait


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # the key in the header must not be sent to another host
        return None


@dataclass
class Provider:
    name: str
    type: str  # "gemini" | "openai"
    model: str
    key: str = field(repr=False)
    base_url: str = ""
    gate: threading.Semaphore = field(default_factory=lambda: threading.Semaphore(2), repr=False)


_cache: dict = {"mtime": None, "providers": []}
_lock = threading.Lock()


def _read_keys() -> dict:
    try:
        data = json.loads(SECRETS_PATH.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as e:
        raise LLMError(f"cannot read secrets.json: {e}") from e
    return {str(k): str(v) for k, v in data.items() if isinstance(v, str)} if isinstance(data, dict) else {}


def providers() -> list[Provider]:
    """Providers from config.json + keys from secrets.json (re-read when the file changes)."""
    cfg = CONFIG.subagents
    try:
        mtime = SECRETS_PATH.stat().st_mtime
    except OSError:
        mtime = None
    with _lock:
        if _cache["mtime"] == mtime and _cache["providers"]:
            return _cache["providers"]
        keys = _read_keys()
        per_provider = max(1, int(cfg.get("max_parallel_per_provider", 2)))
        result: list[Provider] = []
        for item in cfg.get("providers") or []:
            name = str(item.get("name") or "").strip()
            ptype = str(item.get("type") or "").lower()
            key = keys.get(str(item.get("key_from") or name), "")  # key_from: the same key with another model
            if not name or ptype not in ("gemini", "openai") or not key:
                continue  # a provider without a key or with an invalid description is simply skipped
            model = str(item.get("model") or ("gemini-4-hydrogen" if ptype == "gemini" else ""))
            base = str(item.get("base_url") or (GEMINI_BASE if ptype == "gemini" else "")).rstrip("/")
            if not model or not base:
                continue
            host = urlparse(base)
            if host.scheme != "https" and host.hostname not in _LOCAL_HOSTS:
                continue  # never send a key over plain http (except to local models)
            register_secret(key)
            result.append(Provider(name, ptype, model, key, base, threading.Semaphore(per_provider)))
        _cache.update(mtime=mtime, providers=result)
        return result


def provider_status() -> list[dict]:
    keys = _read_keys()
    out = []
    for item in CONFIG.subagents.get("providers") or []:
        name = str(item.get("name") or "")
        out.append({
            "name": name, "type": item.get("type"), "model": item.get("model"),
            "has_key": bool(keys.get(str(item.get("key_from") or name))),
        })
    return out


def _short(body: str) -> str:
    """Take only the text from a JSON error: the full response wastes the agent's tokens."""
    try:
        body = str(json.loads(body)["error"]["message"])
    except (ValueError, KeyError, TypeError):
        pass
    body = redact(" ".join(body.split()))  # mask before truncating, so no fragment of a key is left
    return body[:300]


def _post(url: str, headers: dict, payload: dict, timeout: float) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "claude-code-mcp", **headers})
    try:
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=timeout) as resp:
            return json.loads(resp.read(8 * 1024 * 1024).decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        body = e.read(8000).decode("utf-8", errors="replace")
        m = re.search(r'"retryDelay"\s*:\s*"([\d.]+)s"', body)
        header = str((e.headers or {}).get("Retry-After") or "")
        wait = float(m.group(1)) if m else float(header) if header.isdigit() else 0
        raise LLMError(f"HTTP {e.code}: {_short(body)}", retryable=e.code in (408, 429) or e.code >= 500,
                       retry_after=wait) from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        # do not retry a hung key: move straight to the next one before the task deadline expires
        hung = isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError)
        raise LLMError(f"network: {e}", retryable=not hung) from None
    except json.JSONDecodeError:
        raise LLMError("response is not JSON", retryable=True) from None


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict


@dataclass
class Turn:
    text: str
    calls: list[ToolCall]
    tokens: int


class Chat:
    """One conversation with one provider; works the same for Gemini and OpenAI-compatible APIs."""

    def __init__(self, provider: Provider, system: str, tools: list[dict] | None, timeout: float, max_tokens: int) -> None:
        self.p, self.tools, self.timeout, self.max_tokens, self.system = provider, tools or [], timeout, max_tokens, system
        self.messages: list = []

    def user(self, text: str) -> None:
        if self.p.type == "gemini":
            self.messages.append({"role": "user", "parts": [{"text": text}]})
        else:
            self.messages.append({"role": "user", "content": text})

    def tool_results(self, calls: list[ToolCall], results: list[str]) -> None:
        if self.p.type == "gemini":
            self.messages.append({"role": "user", "parts": [
                {"functionResponse": {"name": c.name, "response": {"result": r}}} for c, r in zip(calls, results)
            ]})
        else:
            for c, r in zip(calls, results):
                self.messages.append({"role": "tool", "tool_call_id": c.id, "content": r})

    def step(self) -> Turn:
        return self._gemini() if self.p.type == "gemini" else self._openai()

    def _gemini(self) -> Turn:
        payload: dict = {
            "contents": self.messages,
            "generationConfig": {"maxOutputTokens": self.max_tokens, "temperature": 0.3},
        }
        if self.system:
            payload["systemInstruction"] = {"parts": [{"text": self.system}]}
        if self.tools:
            payload["tools"] = [{"functionDeclarations": self.tools}]
        url = f"{self.p.base_url}/models/{self.p.model}:generateContent"
        data = _post(url, {"x-goog-api-key": self.p.key}, payload, self.timeout)
        cands = data.get("candidates") or []
        if not cands or "content" not in cands[0]:
            reason = (cands[0].get("finishReason") if cands else None) or (data.get("promptFeedback") or {}).get("blockReason")
            raise LLMError(f"empty model response ({reason or 'no reason given'})")
        content = cands[0]["content"]
        self.messages.append(content)  # keep it whole, as received: Gemini 3 requires thoughtSignature to be sent back
        text, calls = [], []
        for i, part in enumerate(content.get("parts") or []):
            if part.get("thought"):
                continue
            if "text" in part:
                text.append(part["text"])
            if "functionCall" in part:
                fc = part["functionCall"]
                calls.append(ToolCall(f"c{i}", fc.get("name", ""), fc.get("args") or {}))
        tokens = int((data.get("usageMetadata") or {}).get("totalTokenCount") or 0)
        return Turn("".join(text), calls, tokens)

    def _openai(self) -> Turn:
        msgs = ([{"role": "system", "content": self.system}] if self.system else []) + self.messages
        payload: dict = {"model": self.p.model, "messages": msgs, "max_tokens": self.max_tokens, "temperature": 0.3}
        if self.tools:
            payload["tools"] = [{"type": "function", "function": t} for t in self.tools]
        data = _post(f"{self.p.base_url}/chat/completions", {"Authorization": f"Bearer {self.p.key}"}, payload, self.timeout)
        choices = data.get("choices") or []
        if not choices:
            raise LLMError("empty model response")
        msg = choices[0].get("message") or {}
        self.messages.append({k: v for k, v in msg.items() if k in ("role", "content", "tool_calls") and v is not None} or
                             {"role": "assistant", "content": ""})
        calls = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            calls.append(ToolCall(tc.get("id") or f"c{len(calls)}", fn.get("name", ""), args if isinstance(args, dict) else {}))
        return Turn(msg.get("content") or "", calls, int((data.get("usage") or {}).get("total_tokens") or 0))


def now() -> float:
    return time.monotonic()
