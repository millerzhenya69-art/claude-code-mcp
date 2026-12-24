"""
Subagents: parallel requests to other LLMs (Gemini, OpenAI-compatible APIs) from a single call.

Modes: 
simple - each task = prompt + list of files, one request to the model (cheap, for simple things); 
agent - the model itself searches for and reads read-only files using tools in the directory folder (several steps).

Subagents do not write or launch anything. The contents of the files go to the provider’s servers - therefore
files with secrets are not sent by name, and tokens found in the text are masked.
"""

from __future__ import annotations

import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Optional

from core import llm
from core.app import mcp
from core.config import CONFIG
from core.logging_utils import redact, safe_tool
from core.security import is_link, is_under, resolve_within_allowed
from core.textio import decode_bytes
from core.walk import is_noise_dir
from tools.fs_tools import _glob_files_impl, read_slice, search_content

_BLOCKED_NAME = re.compile(
    r"(^\.env|\.pem$|\.key$|\.pfx$|\.p12$|\.kdbx$|\.keystore$|\.jks$|id_rsa|id_ed25519|id_ecdsa|credentials|secret|\.netrc$)", re.I
)
_BLOCKED_DIRS = {".ssh", ".aws", ".gnupg", ".azure", ".kube"}
_TOOL_RESULT_LIMIT = 30000
_TEXT_LIMIT = 30000
_KEEP_BATCHES = 30
_RETRY_DELAYS = (3, 8)


def _cfg(name: str, default: int) -> int:
    try:
        return int(CONFIG.subagents.get(name, default))
    except (TypeError, ValueError):
        return default


def check_sendable(p: Path) -> None:
    if _BLOCKED_NAME.search(p.name) or any(part.lower() in _BLOCKED_DIRS for part in p.parts):
        raise ValueError(f"file {p.name} resembles a secret (name/folder) — is not sent to sub-agents.")


def load_text(p: Path, limit: int) -> str:
    check_sendable(p)
    if not p.is_file():
        raise ValueError(f"Not a file: {p}")
    if p.stat().st_size > 20 * 1024 * 1024:
        raise ValueError(f"File is too large: {p.name}")
    text = decode_bytes(p.read_bytes()).text
    cut = len(text) > limit
    text = redact(text[:limit])
    return text + (f"\n[... truncated, showing {limit} characters ...]" if cut else "")


# ----- agent mode tools (read-only, strictly inside directory) -----

def _tool_decls() -> list[dict]:
    path = {"type": "string", "description": "path relative to the root (default '.')"}
    return [
        {"name": "list_dir", "description": "List of files and folders.",
         "parameters": {"type": "object", "properties": {"path": path}}},
        {"name": "read_file", "description": "Reads a file with line numbers. start_line/end_line set the range.",
         "parameters": {"type": "object", "properties": {
             "path": path, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}}, "required": ["path"]}},
        {"name": "grep", "description": "Regex search in file contents (case-insensitive). glob filters files, e.g. '**/*.py'.",
         "parameters": {"type": "object", "properties": {
             "pattern": {"type": "string"}, "path": path, "glob": {"type": "string"}}, "required": ["pattern"]}},
        {"name": "find_files", "description": "Finds files by glob pattern, e.g. 'src/**/*.ts'.",
         "parameters": {"type": "object", "properties": {"pattern": {"type": "string"}, "path": path}, "required": ["pattern"]}},
    ]


class _Sandbox:
    def __init__(self, root: Path) -> None:
        self.root = root

    def inside(self, raw: str | None) -> Path:
        raw = (raw or ".").strip() or "."
        p = Path(raw)
        if not p.is_absolute():
            p = self.root / p
        resolved = resolve_within_allowed(str(p), must_exist=True)
        if not is_under(resolved, self.root):
            raise ValueError(f"Path is outside the working folder: {raw}")
        return resolved

    def rel(self, p: Path | str) -> str:
        try:
            return Path(p).relative_to(self.root).as_posix()
        except ValueError:
            return str(p)

    def call(self, name: str, a: dict) -> str:
        try:
            out = self._call(name, a)
        except (ValueError, OSError, re.error, FileNotFoundError) as e:
            out = f"Error: {e}"
        except Exception as e:  # noqa: BLE001 — a tool error must not crash the sub-agent
            out = f"Error: {type(e).__name__}: {e}"
        out = redact(out)
        return out if len(out) <= _TOOL_RESULT_LIMIT else out[:_TOOL_RESULT_LIMIT] + "\n[... result truncated ...]"

    def _call(self, name: str, a: dict) -> str:
        if name == "list_dir":
            d = self.inside(a.get("path"))
            rows = []
            for e in sorted(d.iterdir(), key=lambda e: (e.is_file(), e.name.lower()))[:300]:
                if is_link(e) or _BLOCKED_NAME.search(e.name):
                    continue
                rows.append(e.name + ("/" + ("  (service folder)" if is_noise_dir(e) else "") if e.is_dir() else ""))
            return "\n".join(rows) or "(empty)"
        if name == "read_file":
            p = self.inside(a.get("path"))
            check_sendable(p)
            start, end = a.get("start_line"), a.get("end_line")
            return redact(read_slice(p, 0, 60000, True, int(start) if start else None, int(end) if end else None))
        if name == "grep":
            base = self.inside(a.get("path"))
            res = search_content(base, re.compile(str(a.get("pattern") or ""), re.I), glob=a.get("glob") or None,
                                 max_matches=80, max_file_bytes=500_000)
            lines = [f"{self.rel(m['file'])}:{m['line']}: {m['text']}" for m in res["matches"]
                     if not _BLOCKED_NAME.search(Path(m["file"]).name)]
            return "\n".join(lines) + ("\n[... there are more matches ...]" if res["truncated"] else "") if lines else "No matches."
        if name == "find_files":
            base = self.inside(a.get("path"))
            res = _glob_files_impl(str(base), str(a.get("pattern") or "*"), 200)
            names = [self.rel(f) for f in res["matches"] if not _BLOCKED_NAME.search(Path(f).name)]
            return "\n".join(names) or "No files."
        return f"Unknown tool {name}"


_AGENT_SYSTEM = (
    "You are a research sub-agent inside a developer tool. Your job is to carry out the assignment by studying the project "
    "files with the list_dir, read_file, grep and find_files tools (read-only). Do not make things up: rely on what you "
    "have read and cite file:line. Be economical and do not read more than needed. Final answer: brief, to the point, "
    "in the language of the assignment."
)
_SIMPLE_SYSTEM = "You are a sub-agent in a developer tool. Answer briefly, to the point, in the language of the request. Do not make up anything that is not in the input."


# ----- running a batch -----

class Batch:
    def __init__(self, total: int, mode: str) -> None:
        self.id = uuid.uuid4().hex[:8]
        self.mode, self.total = mode, total
        self.results: dict[int, dict] = {}
        self.cancel = threading.Event()
        self.started = time.time()
        self.finished: float | None = None
        self.done_event = threading.Event()

    @property
    def status(self) -> str:
        if self.done_event.is_set():
            return "cancelled" if self.cancel.is_set() else "finished"
        return "cancelling" if self.cancel.is_set() else "running"

    def report(self) -> dict:
        done = [self.results[i] for i in sorted(self.results)]
        out = {
            "batch_id": self.id, "status": self.status, "mode": self.mode,
            "done": len(done), "total": self.total,
            "pending": [i for i in range(self.total) if i not in self.results],
            "results": done,
        }
        if not self.done_event.is_set():
            out["hint"] = "Still running: call subagents_status(batch_id, wait_seconds) for the rest."
        return out


_BATCHES: dict[str, Batch] = {}
_BLOCK = threading.Lock()
_RR = [0]


def _run_task(idx: int, task: dict, mode: str, sandbox: Optional[_Sandbox], batch: Batch, start_offset: int) -> dict:
    started = time.monotonic()
    name = str(task.get("name") or f"task{idx + 1}")
    res = {"index": idx, "name": name, "status": "error", "provider": None, "model": None, "text": "", "steps": 0,
           "tokens": 0, "errors": []}
    try:
        provs = llm.providers()
        n = len(provs)
        provs = [provs[(start_offset + idx + k) % n] for k in range(n)]  # round-robin, the rest are fallbacks
        if task.get("provider"):
            wanted = [p for p in provs if p.name == task["provider"]]
            if not wanted:
                raise ValueError(f"Provider {task['provider']!r} not found or has no key.")
            # the preferred one goes first; strict=true means only it, no fallbacks
            provs = wanted if task.get("strict") else wanted + [p for p in provs if p is not wanted[0]]
        timeout_s = _cfg("timeout_s", 120)
        max_steps = max(1, min(int(task.get("max_steps") or _cfg("max_steps", 8)), 20))
        max_tokens = _cfg("max_output_tokens", 8192)
        deadline = started + timeout_s
        prompt = _build_prompt(task, mode)
        for p in provs:
            if batch.cancel.is_set():
                res["status"] = "cancelled"
                break
            if time.monotonic() > deadline:
                res["errors"].append(f"task deadline of {timeout_s} s exhausted, the remaining providers were not tried")
                break
            with p.gate:
                try:
                    chat = llm.Chat(p, str(task.get("system") or (_AGENT_SYSTEM if mode == "agent" else _SIMPLE_SYSTEM)),
                                    _tool_decls() if mode == "agent" else None, min(60, timeout_s), max_tokens)
                    chat.user(prompt)
                    steps = tokens = 0
                    while True:
                        if batch.cancel.is_set():
                            raise llm.LLMError("cancelled")
                        if time.monotonic() > deadline:
                            raise llm.LLMError(f"timeout {timeout_s} s")
                        last = mode != "agent" or steps >= max_steps - 1
                        if last:
                            chat.tools = []
                            if mode == "agent" and steps:
                                chat.user("The step limit is exhausted. Give your final answer based on what you have already read.")
                        # a request must not outlive the overall task deadline
                        chat.timeout = max(1.0, min(60, timeout_s, deadline - time.monotonic()))
                        turn = _step_with_retry(chat, batch, deadline)
                        steps += 1
                        tokens += turn.tokens
                        if not turn.calls or last:
                            res.update(status="ok", provider=p.name, model=p.model, text=redact(turn.text)[:_TEXT_LIMIT],
                                       steps=steps, tokens=tokens)
                            break
                        chat.tool_results(turn.calls, [sandbox.call(c.name, c.args) for c in turn.calls])
                    break
                except llm.LLMError as e:
                    res["errors"].append(f"{p.name}: {e}")
                    if batch.cancel.is_set():
                        res["status"] = "cancelled"
                        break
        else:
            res["errors"].append("all providers failed")
    except Exception as e:  # noqa: BLE001
        res["errors"].append(redact(f"{type(e).__name__}: {e}"))
    if res["status"] != "ok" and not res["errors"]:
        res["errors"].append("no answer")
    res["elapsed_s"] = round(time.monotonic() - started, 1)
    return res


def _step_with_retry(chat: "llm.Chat", batch: Batch, deadline: float) -> "llm.Turn":
    """Temporary failures (429/5xx/network) are retried on the same key after a pause; if that does not help, the error propagates and the task moves to the next key."""
    delays = _RETRY_DELAYS
    for attempt in range(len(delays) + 1):
        try:
            return chat.step()
        except llm.LLMError as e:
            pause = max(delays[attempt], e.retry_after) if attempt < len(delays) else None
            # do not sit out a long pause: switching to another key is faster
            if not e.retryable or pause is None or pause > 15 or batch.cancel.is_set() or time.monotonic() + pause > deadline:
                raise
            time.sleep(pause)
    raise llm.LLMError("unreachable")


def _build_prompt(task: dict, mode: str) -> str:
    parts = [str(task.get("prompt") or "").strip()]
    if mode == "simple":
        budget = _cfg("max_context_bytes", 400_000)
        per_file = _cfg("max_file_chars", 120_000)
        for raw in task.get("files") or []:
            p = resolve_within_allowed(str(raw), must_exist=True)
            chunk = load_text(p, min(per_file, max(budget, 0)))
            budget -= len(chunk)
            if budget <= 0:
                parts.append(f"\n=== {p} ===\n[context exhausted, file skipped]")
                continue
            parts.append(f"\n=== FILE {p} ===\n{chunk}")
    return "\n".join(parts)


def _execute(batch: Batch, tasks: list[dict], mode: str, sandbox: Optional[_Sandbox]) -> None:
    with _BLOCK:
        offset = _RR[0]
        _RR[0] += len(tasks)
    try:
        workers = max(1, min(len(tasks), _cfg("max_parallel", 6), 16))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_run_task, i, t, mode, sandbox, batch, offset): i for i, t in enumerate(tasks)}
            for fut in as_completed(futs):  # finished results are visible immediately, without waiting for slow neighbors
                i = futs[fut]
                try:
                    batch.results[i] = fut.result()
                except Exception as e:  # noqa: BLE001
                    batch.results[i] = {"index": i, "status": "error", "errors": [redact(str(e))], "text": ""}
    finally:
        batch.finished = time.time()
        batch.done_event.set()


@mcp.tool(
    description=(
        "Runs sub-agents: parallel requests to other LLMs (Gemini/OpenAI-compatible, keys round-robin, on "
        "error/limit automatically switching to another key). The contents of the passed files are sent to the provider's servers "
        "(files with secret-like names are not sent, tokens are masked). tasks: a list of {prompt, files?, name?, system?, "
        "provider? (preferred; strict=true means only it)}. mode='simple': one request per task: prompt + files, cheap, for easy work (file review, "
        "summary, ideas, tests). mode='agent': the sub-agent searches and reads files itself (read-only: list_dir/read_file/grep/"
        "find_files) in the directory folder over several steps, for hard work (analyzing a module, root cause search, code review); "
        "files in tasks are not needed. Sub-agents write and run nothing: verify the result yourself. Waits wait_seconds "
        "(up to max_call_seconds); if they are not done in time, returns a batch_id, get the rest via subagents_status."
    )
)
@safe_tool
def call_subagents(
    tasks: list[dict], mode: str = "simple", directory: Optional[str] = None, wait_seconds: int = 40,
) -> dict:
    if mode not in ("simple", "agent"):
        raise ValueError("mode: 'simple' or 'agent'")
    if not llm.providers():
        raise ValueError(
            "No providers are configured. Describe them in config.json (section subagents.providers) and put the keys in "
            "secrets.json next to the server: {\"name\": \"key\"}. Status: subagents_status()."
        )
    if not tasks or not all(isinstance(t, dict) and str(t.get("prompt") or "").strip() for t in tasks):
        raise ValueError("tasks: a non-empty list of objects with a prompt field")
    max_agents = max(1, min(_cfg("max_agents", 8), 32))
    if len(tasks) > max_agents:
        raise ValueError(f"No more than {max_agents} sub-agents per call (subagents.max_agents).")
    sandbox = None
    if mode == "agent":
        if not directory:
            raise ValueError("mode='agent' requires directory, the root folder within which sub-agents read files.")
        sandbox = _Sandbox(resolve_within_allowed(directory, must_exist=True))
        if not sandbox.root.is_dir():
            raise ValueError("directory must be a folder")
    else:
        for t in tasks:  # check paths up front so the error arrives immediately, not from a background thread
            for raw in t.get("files") or []:
                check_sendable(resolve_within_allowed(str(raw), must_exist=True))
    batch = Batch(len(tasks), mode)
    with _BLOCK:
        for old in sorted(_BATCHES.values(), key=lambda b: b.started)[: max(0, len(_BATCHES) - _KEEP_BATCHES)]:
            if old.done_event.is_set():
                _BATCHES.pop(old.id, None)
        _BATCHES[batch.id] = batch
    threading.Thread(target=_execute, args=(batch, tasks, mode, sandbox), daemon=True).start()
    batch.done_event.wait(max(0, min(wait_seconds, CONFIG.max_call_seconds)))
    return batch.report()


@mcp.tool(
    description=(
        "Sub-agent status. Without batch_id: the list of configured providers (whether there is a key) and recent batches. "
        "With batch_id: the batch results; wait_seconds waits for completion (up to max_call_seconds); "
        "cancel=true cancels."
    )
)
@safe_tool
def subagents_status(batch_id: Optional[str] = None, wait_seconds: int = 0, cancel: bool = False) -> dict:
    if not batch_id:
        return {
            "providers": llm.provider_status(),
            "active_providers": [p.name for p in llm.providers()],
            "batches": [{"batch_id": b.id, "status": b.status, "mode": b.mode, "done": len(b.results), "total": b.total}
                        for b in sorted(_BATCHES.values(), key=lambda b: b.started)],
        }
    batch = _BATCHES.get(batch_id)
    if not batch:
        raise ValueError(f"Batch {batch_id!r} not found (the list is empty after a server restart).")
    if cancel:
        batch.cancel.set()
    batch.done_event.wait(max(0, min(wait_seconds, CONFIG.max_call_seconds)))
    return batch.report()
