"""Background job tools (see core/jobs.py)."""

from __future__ import annotations

from typing import Optional

from core import jobs
from core.app import mcp
from core.config import CONFIG
from core.danger import require_safe
from core.logging_utils import safe_tool
from core.security import resolve_within_allowed

_MAX_WAIT = CONFIG.max_call_seconds


def job_report(job: jobs.Job, tail: int = 40) -> dict:
    info = job.info()
    info["stdout_tail"] = jobs.tail_lines(job.stdout_path, tail, 12000)
    info["stderr_tail"] = jobs.tail_lines(job.stderr_path, min(tail, 20), 6000)
    return info


@mcp.tool(
    description=(
        "Starts a long PowerShell command in the background (install, render, tests, dev server) and immediately "
        "returns a job_id. wait_seconds>0 waits (up to max_call_seconds, 50 s by default) before answering. Destructive "
        "commands require danger=true."
    )
)
@safe_tool
def job_start(
    command: str, cwd: Optional[str] = None, name: Optional[str] = None,
    wait_seconds: int = 0, danger: bool = False,
) -> dict:
    require_safe(command, danger)
    resolved = resolve_within_allowed(cwd, must_exist=True) if cwd else None
    job = jobs.start(command, resolved, name)
    job.wait(min(wait_seconds, _MAX_WAIT))
    return job_report(job)


@mcp.tool(
    description=(
        "Background job status and output tail. wait_seconds waits for completion (up to max_call_seconds, 50 s by default), "
        "so that you do not have to poll it many times."
    )
)
@safe_tool
def job_status(job_id: str, wait_seconds: int = 0, tail_lines: int = 40) -> dict:
    job = jobs.get(job_id)
    job.wait(min(wait_seconds, _MAX_WAIT))
    return job_report(job, max(0, min(tail_lines, 500)))


@mcp.tool(
    description="Reads background job output in chunks: stream='stdout'|'stderr', then continue from next_offset."
)
@safe_tool
def job_output(job_id: str, stream: str = "stdout", offset: int = 0, max_bytes: int = 20000) -> dict:
    if stream not in ("stdout", "stderr"):
        raise ValueError("stream must be 'stdout' or 'stderr'")
    job = jobs.get(job_id)
    path = job.stdout_path if stream == "stdout" else job.stderr_path
    text, next_offset, size = jobs.read_chunk(path, max(0, offset), max(1, min(max_bytes, 100000)))
    return {"text": text, "next_offset": next_offset, "size": size, "status": job.info()["status"]}


@mcp.tool(description="List of background jobs of this server run.")
@safe_tool
def job_list() -> list[dict]:
    return [j.info() for j in jobs.all_jobs()]


@mcp.tool(description="Stops a background job together with all its child processes.")
@safe_tool
def job_stop(job_id: str) -> dict:
    job = jobs.get(job_id)
    job.stop()
    return job_report(job, 15)
