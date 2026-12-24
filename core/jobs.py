"""
Background jobs: long commands (builds, installs, renders, dev servers) that
do not fit into the timeout of a single call. Output is written to files, and the job
lives independently of the client request.

The job registry is kept in memory: after a server restart the list is empty, although
the processes themselves and their logs in TEMP/claude-mcp-jobs may remain.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

from .shell_utils import IS_WINDOWS, _extended_env, _kill_tree, build_ps_invocation, powershell_argv

JOBS_DIR = Path(tempfile.gettempdir()) / "claude-mcp-jobs"
MAX_RUNNING = 10
MAX_OUTPUT_BYTES = 512 * 1024 * 1024  # stdout+stderr combined; above this the job is stopped
_LOW_PRIORITY = 0x00004000 | 0x08000000  # BELOW_NORMAL_PRIORITY_CLASS | CREATE_NO_WINDOW
_KEEP_SECONDS = 3 * 86400
_TAIL_LINE_MAX = 300  # long lines in the status tail are cut: read the full output via job_output


class Job:
    def __init__(self, command: str, cwd: Path | None, name: str | None) -> None:
        self.id = uuid.uuid4().hex[:8]
        self.command = command
        self.cwd = str(cwd) if cwd else None
        self.name = name or command.strip().split("\n")[0][:60]
        self.started = time.time()
        self.finished: float | None = None
        self.stopped = False
        self.overflow = False
        self.dir = JOBS_DIR / self.id
        self.dir.mkdir(parents=True, exist_ok=True)
        env = _extended_env()
        env["PYTHONUNBUFFERED"] = "1"
        env.setdefault("PYTHONIOENCODING", "utf-8")

        if IS_WINDOWS:
            # the same Start-Process path as in run_command (see shell_utils)
            inv = build_ps_invocation(command, cwd, tmp_dir=self.dir)
            self.stdout_path, self.stderr_path = inv["stdout"], inv["stderr"]
            self._marker = self.dir / "exit.txt"
            with self._marker.open("wb") as out:
                self.proc = subprocess.Popen(
                    powershell_argv(["-Command", inv["outer_script"]]),
                    cwd=self.cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, env=env,
                    creationflags=_LOW_PRIORITY,  # background load must not take CPU away from Claude Desktop
                )
        else:
            self.stdout_path, self.stderr_path = self.dir / "stdout.txt", self.dir / "stderr.txt"
            with self.stdout_path.open("wb") as out, self.stderr_path.open("wb") as err:
                self.proc = subprocess.Popen(
                    ["bash", "-c", command],
                    cwd=self.cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=err, env=env,
                    start_new_session=True,
                    preexec_fn=lambda: os.nice(10),
                )
        threading.Thread(target=self._watch, daemon=True).start()

    def _watch(self) -> None:
        """Waits for completion and watches the output size: endless spam must not fill up the disk."""
        while True:
            try:
                self.proc.wait(timeout=2)
                break
            except subprocess.TimeoutExpired:
                if self._output_size() > MAX_OUTPUT_BYTES:
                    self.overflow = True
                    self.stop()
                    break
        self.finished = time.time()

    def _output_size(self) -> int:
        total = 0
        for path in (self.stdout_path, self.stderr_path):
            try:
                total += path.stat().st_size
            except OSError:
                pass
        return total

    @property
    def running(self) -> bool:
        return self.proc.poll() is None

    def exit_code(self) -> int | None:
        if self.running:
            return None
        if not IS_WINDOWS:
            return self.proc.returncode
        m = re.search(rb"CLAUDE_MCP_EXITCODE:(-?\d+)", _read_tail(self._marker, 4000))
        return int(m.group(1)) if m else (self.proc.returncode or 1)

    def wait(self, seconds: float) -> None:
        try:
            self.proc.wait(timeout=max(0.0, seconds))
        except subprocess.TimeoutExpired:
            pass

    def stop(self) -> None:
        if not self.running:
            return
        self.stopped = True
        if IS_WINDOWS:
            _kill_tree(self.proc)
        else:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except OSError:
                pass
        self.wait(10)

    def info(self) -> dict:
        code = self.exit_code()
        if self.running:
            status = "running"
        elif self.stopped:
            status = "stopped"
        else:
            status = "finished" if code == 0 else "failed"
        info = {
            "job_id": self.id,
            "name": self.name,
            "status": status,
            "exit_code": code,
            "pid": self.proc.pid,
            "cwd": self.cwd,
            "duration_s": round((self.finished or time.time()) - self.started, 1),
        }
        if self.overflow:
            info["note"] = f"stopped automatically: output exceeded {MAX_OUTPUT_BYTES // 1024 // 1024} MB"
        return info


_JOBS: dict[str, Job] = {}
_LOCK = threading.Lock()


def _cleanup_old() -> None:
    deadline = time.time() - _KEEP_SECONDS
    for d in JOBS_DIR.glob("*"):
        if d.name not in _JOBS:
            try:
                if d.stat().st_mtime < deadline:
                    shutil.rmtree(d, ignore_errors=True)
            except OSError:
                pass


def start(command: str, cwd: Path | None = None, name: str | None = None) -> Job:
    with _LOCK:
        if sum(j.running for j in _JOBS.values()) >= MAX_RUNNING:
            raise ValueError(f"{MAX_RUNNING} jobs are already running; stop the ones you do not need (job_stop).")
        _cleanup_old()
        job = Job(command, cwd, name)
        _JOBS[job.id] = job
        return job


def get(job_id: str) -> Job:
    if job_id not in _JOBS:
        raise ValueError(f"Job {job_id!r} not found (the list is empty after a server restart). See job_list.")
    return _JOBS[job_id]


def all_jobs() -> list[Job]:
    return list(_JOBS.values())


def _read_tail(path: Path, max_bytes: int) -> bytes:
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - max_bytes))
            return fh.read()
    except OSError:
        return b""


def tail_lines(path: Path, lines: int, max_bytes: int = 20000) -> str:
    text = _read_tail(path, max_bytes).decode("utf-8", errors="replace").replace("\r\n", "\n")
    if lines <= 0:
        return ""
    rows = text.lstrip("\ufeff").rstrip("\n").split("\n")[-lines:]
    return "\n".join(r if len(r) <= _TAIL_LINE_MAX else r[:_TAIL_LINE_MAX] + f"... (+{len(r) - _TAIL_LINE_MAX} chars)" for r in rows)


def read_chunk(path: Path, offset: int, max_bytes: int) -> tuple[str, int, int]:
    """(text, next offset, file size)."""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            fh.seek(offset)
            data = fh.read(max_bytes)
    except OSError:
        return "", offset, 0
    # do not split a multibyte character: the tail goes into the next chunk
    for cut in range(0, min(4, len(data) + 1)):
        try:
            text = data[: len(data) - cut].decode("utf-8")
            data = data[: len(data) - cut]
            break
        except UnicodeDecodeError:
            continue
    else:
        text = data.decode("utf-8", errors="replace")
    if offset == 0:
        text = text.lstrip("\ufeff")  # BOM from PowerShell 5.1
    return text.replace("\r\n", "\n"), offset + len(data), size
