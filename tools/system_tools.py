"""
System tools: running commands/applications, processes and downloads.
Ported from pc-control, with improvements:

- kill_process: pc-control did NOT have it (its list_processes was
  deliberately read-only). Here it is added AS A SEPARATE tool that requires
  confirm=true and kills strictly by PID (never by name/mask), precisely
  because "run_command cannot kill a protected PID"
  (taskkill from PowerShell) was a separate documented problem.
- run_batch_redirected: the correct pattern for running a .bat with output
  redirection on Windows (Start-Process -RedirectStandardOutput/-Error
  -NoNewWindow -Wait), since a plain `> file.log` inside run_command often
  does not behave as expected for .bat files.
- list_processes/process_details: extended to Task Manager level
  (memory, CPU time, threads, handles, command line, parent, "not responding"
  status) via Win32_Process + Get-Process.
- dump_process: takes a memory dump of a process via the built-in Windows
  mechanism (rundll32 comsvcs.dll,MiniDump), without third-party utilities such as
  procdump. For analyzing hung/crashed processes (JVM, Gradle daemon).




"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from core.app import mcp
from core.config import CONFIG
from core.logging_utils import safe_tool
from core.security import resolve_for_write, resolve_within_allowed, stat_safe
from core.danger import require_safe
from core.shell_utils import _ps_quote, run_powershell, run_shell
from core.shell_utils import find_executable as _find_executable_impl




_STDOUT_LIMIT = 10000
_STDERR_LIMIT = 3000


def clip_output(text: str, limit: int, label: str) -> str:
    """Keeps the end of the output; if it had to be cut, saves the full text to a file and says so."""
    if len(text) <= limit:
        return text
    full = Path(tempfile.gettempdir()) / f"claude-mcp-full-{label}-{uuid.uuid4().hex[:8]}.log"
    full.write_text(text, encoding="utf-8")
    return f"[TRUNCATED: showing the last {limit} of {len(text)} characters, full output: {full}]\n{text[-limit:]}"


def _cleanup_old_temp(max_age_s: int = 86400) -> None:
    deadline = time.time() - max_age_s
    for f in Path(tempfile.gettempdir()).glob("claude-mcp-*"):
        try:
            if f.is_file() and f.stat().st_mtime < deadline:
                f.unlink()
        except OSError:
            pass


@mcp.tool(
    description=(
        "Runs a PowerShell command and waits for the result (default timeout from config, capped at max_call_seconds, 50 s by default, otherwise the client drops the call; "
        "use job_start for long tasks). Destructive commands (rm/del/Remove-Item/taskkill/"
        "git push, etc.) require danger=true."
    )
)
@safe_tool
def run_command(command: str, cwd: Optional[str] = None, timeout_ms: Optional[int] = None, danger: bool = False) -> dict:
    require_safe(command, danger)
    resolved_cwd = resolve_within_allowed(cwd, must_exist=True) if cwd else None
    _cleanup_old_temp()
    # Cap of 200 s: the client cancels a call after about 4 minutes, our own timeout must fire earlier.
    timeout = min(timeout_ms or CONFIG.command_timeout_ms, CONFIG.max_call_seconds * 1000) / 1000
    res = run_shell(command, cwd=resolved_cwd, timeout_s=timeout)
    return {
        "exit_code": res["exit_code"],
        "stdout": clip_output(res["stdout"], _STDOUT_LIMIT, "stdout"),
        "stderr": clip_output(res["stderr"], _STDERR_LIMIT, "stderr"),
    }


@mcp.tool(
    description=(
        "Runs a .bat/.cmd file with CORRECT output redirection on Windows via "
        "Start-Process -RedirectStandardOutput/-RedirectStandardError -NoNewWindow -Wait "
        "(a plain `> file.log` inside run_command does not always work for .bat files "
        "as expected; this is a documented quirk). Returns the log paths "
        "and the process exit code."
    )
)
@safe_tool
def run_batch_redirected(
    batch_file: str,
    args: Optional[list[str]] = None,
    cwd: Optional[str] = None,
    timeout_ms: int = 300000,
) -> dict:
    bat = resolve_within_allowed(batch_file, must_exist=True)
    resolved_cwd = resolve_within_allowed(cwd, must_exist=True) if cwd else bat.parent

    tmp_dir = Path(tempfile.gettempdir())
    stamp = os.urandom(4).hex()
    out_log = tmp_dir / f"claude-mcp-batch-out-{stamp}.log"
    err_log = tmp_dir / f"claude-mcp-batch-err-{stamp}.log"

    arg_list = args or []
    quoted = [f'"{a}"' if (not a or " " in a) and not a.startswith('"') else a for a in arg_list]
    ps_args_literal = ", ".join(_ps_quote(a) for a in quoted)
    args_clause = f"-ArgumentList @({ps_args_literal}) " if quoted else ""
    script = (
        f"$p = Start-Process -FilePath {_ps_quote(bat)} "
        f"{args_clause}"
        f"-WorkingDirectory {_ps_quote(resolved_cwd)} "
        f"-RedirectStandardOutput {_ps_quote(out_log)} "
        f"-RedirectStandardError {_ps_quote(err_log)} "
        "-NoNewWindow -Wait -PassThru; "
        "$p.Refresh(); Start-Sleep -Milliseconds 50; $p.ExitCode"
    )
    res = run_powershell(script, timeout_s=min(timeout_ms, CONFIG.max_call_seconds * 1000) / 1000)
    exit_code_str = res["stdout"].strip().splitlines()[-1] if res["stdout"].strip() else None
    try:
        exit_code = int(exit_code_str) if exit_code_str is not None else None
    except ValueError:
        exit_code = None

    stdout_text = out_log.read_text(encoding="utf-8", errors="replace") if out_log.exists() else ""
    stderr_text = err_log.read_text(encoding="utf-8", errors="replace") if err_log.exists() else ""

    return {
        "exit_code": exit_code,
        "stdout": clip_output(stdout_text, _STDOUT_LIMIT, "stdout"),
        "stderr": clip_output(stderr_text, _STDERR_LIMIT, "stderr"),
        "stdout_log": str(out_log),
        "stderr_log": str(err_log),
        "launcher_stderr": res["stderr"][-1000:] if res["exit_code"] != 0 else None,
    }






_LIST_PROCESSES_SCRIPT = r"""
$cim = Get-CimInstance Win32_Process | Select-Object ProcessId, Name, ExecutablePath, CommandLine, ParentProcessId, CreationDate
$procs = @{}
Get-Process | ForEach-Object { $procs[$_.Id] = $_ }
$result = foreach ($c in $cim) {
    $p = $procs[[int]$c.ProcessId]
    $startTime = $null
    if ($c.CreationDate) { $startTime = $c.CreationDate.ToString('o') }
    [PSCustomObject]@{
        pid = $c.ProcessId
        name = $c.Name
        exe_path = $c.ExecutablePath
        command_line = $c.CommandLine
        parent_pid = $c.ParentProcessId
        start_time = $startTime
        mem_working_set_mb = if ($p) { [math]::Round($p.WorkingSet64/1MB,1) } else { $null }
        mem_private_mb = if ($p) { [math]::Round($p.PrivateMemorySize64/1MB,1) } else { $null }
        cpu_time_sec = if ($p) { $p.CPU } else { $null }
        threads = if ($p) { $p.Threads.Count } else { $null }
        handles = if ($p) { $p.HandleCount } else { $null }
        responding = if ($p) { $p.Responding } else { $null }
    }
}
$result | ConvertTo-Json -Compress
"""


@mcp.tool(
    description=(
        "List of processes with Task Manager style details: PID, name, exe path, "
        "command line, parent PID, start time, memory (working set/private, MB), "
        "CPU time (accumulated processor time in seconds, NOT the instantaneous %), threads, handles, "
        "'not responding' status. name_contains filters by name (case-insensitive substring). "
        "sort_by is 'mem' or 'cpu' (descending). limit is the maximum number of entries (50 by default, to "
        "avoid flooding with tokens at 200+ processes; raise it up to 500 if needed). "
        "detailed=false (default) drops command_line/exe_path/parent_pid to keep the list "
        "compact; for the full picture of one process use process_details(pid)."
    )
)
@safe_tool
def list_processes(
    name_contains: Optional[str] = None,
    sort_by: Optional[str] = None,
    limit: int = 50,
    detailed: bool = False,
) -> list[dict]:
    res = run_powershell(_LIST_PROCESSES_SCRIPT, timeout_s=30)
    if res["exit_code"] != 0:
        raise RuntimeError(f"Failed to get the process list (exit {res['exit_code']}): {res['stderr'] or res['stdout']}")
    try:
        processes = json.loads(res["stdout"] or "[]")
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Failed to parse the output: {e}. Raw: {res['stdout'][:500]}") from e
    if isinstance(processes, dict):
        processes = [processes]

    if name_contains:
        needle = name_contains.lower()
        processes = [p for p in processes if needle in (p.get("name") or "").lower()]

    if sort_by == "mem":
        processes.sort(key=lambda p: p.get("mem_working_set_mb") or 0, reverse=True)
    elif sort_by == "cpu":
        processes.sort(key=lambda p: p.get("cpu_time_sec") or 0, reverse=True)

    processes = processes[: max(1, min(limit, 500))]

    if not detailed:
        for p in processes:
            p.pop("command_line", None)
            p.pop("exe_path", None)
            p.pop("parent_pid", None)

    return processes


_PROCESS_DETAILS_TEMPLATE = r"""
$targetPid = __PID__
$c = Get-CimInstance Win32_Process -Filter "ProcessId=$targetPid"
$p = Get-Process -Id $targetPid -ErrorAction SilentlyContinue
if (-not $c -and -not $p) {
    ConvertTo-Json @{ found = $false }
} else {
    $startTime = $null
    try {
        if ($p) { $startTime = $p.StartTime.ToString('o') }
        elseif ($c -and $c.CreationDate) { $startTime = $c.CreationDate.ToString('o') }
    } catch {}
    $priority = $null
    try { if ($p) { $priority = $p.PriorityClass.ToString() } } catch {}
    $modulesCount = $null
    try { if ($p) { $modulesCount = $p.Modules.Count } } catch {}
    $obj = [ordered]@{
        found = $true
        pid = $targetPid
        name = if ($c) { $c.Name } else { $p.ProcessName }
        exe_path = if ($c) { $c.ExecutablePath } else { $p.Path }
        command_line = if ($c) { $c.CommandLine } else { $null }
        parent_pid = if ($c) { $c.ParentProcessId } else { $null }
        start_time = $startTime
        mem_working_set_mb = if ($p) { [math]::Round($p.WorkingSet64/1MB,2) } else { $null }
        mem_private_mb = if ($p) { [math]::Round($p.PrivateMemorySize64/1MB,2) } else { $null }
        mem_peak_working_set_mb = if ($p) { [math]::Round($p.PeakWorkingSet64/1MB,2) } else { $null }
        cpu_time_sec = if ($p) { $p.CPU } else { $null }
        threads = if ($p) { $p.Threads.Count } else { $null }
        handles = if ($p) { $p.HandleCount } else { $null }
        modules_count = $modulesCount
        responding = if ($p) { $p.Responding } else { $null }
        priority = $priority
    }
    ConvertTo-Json $obj -Compress
}
"""


@mcp.tool(
    description=(
        "Full information about ONE process by PID, deeper than list_processes: "
        "command line, exe path, parent, memory (working set/private/peak), "
        "CPU time, threads, handles, number of loaded modules, priority, status. "
        "Use it before dump_process to make sure the PID is the right process."
    )
)
@safe_tool
def process_details(pid: int) -> dict:
    script = _PROCESS_DETAILS_TEMPLATE.replace("__PID__", str(int(pid)))
    res = run_powershell(script, timeout_s=15)
    if res["exit_code"] != 0:
        raise RuntimeError(f"Failed to get process data (exit {res['exit_code']}): {res['stderr'] or res['stdout']}")
    try:
        data = json.loads(res["stdout"].strip() or "{}")
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Failed to parse the output: {e}. Raw: {res['stdout'][:500]}") from e
    if data.get("found") is False:
        raise ValueError(f"Process with PID {pid} not found (it may have already exited).")
    return data


@mcp.tool(
    description=(
        "Terminates ONE process strictly by PID (never by name/mask; this is a deliberate "
        "safety limitation). Requires confirm=true. Added specifically for "
        "cases where a plain taskkill from PowerShell cannot kill a protected/"
        "stuck process (for example, a hung Gradle daemon); it uses a "
        "direct Win32 call via .NET Process.Kill(), which is more reliable."
    )
)
@safe_tool
def kill_process(pid: int, confirm: bool = False) -> dict:
    if not confirm:
        raise ValueError("Process termination rejected: confirm=true is required.")
    script = (
        f"try {{ $p = Get-Process -Id {int(pid)} -ErrorAction Stop; $name = $p.ProcessName; "
        f"$p.Kill(); [void]$p.WaitForExit(5000); "
        "Write-Output (ConvertTo-Json @{ killed = $true; pid = " + str(int(pid)) + "; name = $name }) } "
        "catch { Write-Output (ConvertTo-Json @{ killed = $false; error = $_.Exception.Message }) }"
    )
    res = run_powershell(script, timeout_s=15)
    # the [void] above should suppress auto-printing of the bool from WaitForExit(), but just in
    # case we parse the last '{' line rather than the whole stdout:
    # exactly this broke before because of a stray "True" before the JSON.
    stdout = res["stdout"].strip()
    json_start = stdout.rfind("{")
    try:
        return json.loads(stdout[json_start:] if json_start != -1 else stdout)
    except json.JSONDecodeError:
        return {"killed": False, "raw_stdout": res["stdout"], "raw_stderr": res["stderr"]}


def _inherit_acl(path: Path) -> None:
    """MiniDump creates the file for SYSTEM and admins only: restore the folder permissions, otherwise the owner cannot open it."""
    subprocess.run(["icacls", str(path), "/reset"], capture_output=True, stdin=subprocess.DEVNULL, timeout=15)


@mcp.tool(
    description=(
        "Takes a memory dump of a process via the built-in Windows mechanism "
        "(rundll32 comsvcs.dll,MiniDump), the same thing the "
        "'Create dump file' button in Task Manager does, without third-party utilities such as procdump. "
        "Useful for analyzing a hung/crashed process (JVM/Gradle daemon/game client, "
        "etc.) after the fact, without having to catch it live in a debugger. "
        "Requires confirm=true. full=true (default) is a full process memory dump: "
        "it can be from hundreds of MB to several GB and contain sensitive data from "
        "process memory, so store and delete dumps carefully. Use process_details(pid) "
        "first to make sure it is the right process."
    )
)
@safe_tool
def dump_process(pid: int, destination: str, confirm: bool = False, full: bool = True) -> dict:
    if not confirm:
        raise ValueError("Process dump rejected: confirm=true is required.")
    dest = resolve_for_write(destination)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink()

    # IMPORTANT: rundll32 via Start-Process requires -ArgumentList EXACTLY AS
    # AN ARRAY of strings. When passed as one joined string (as in an ordinary
    # run_powershell via & rundll32...) PowerShell/rundll32 break argument parsing
    # (found by a live test: exit code -2147024773 / ERROR_INVALID_NAME,
    # no file is created). With an argument array it works correctly.
    # MiniDump handles neither spaces nor quotes in the path: dump to a temporary file and move it
    raw = dest
    if " " in str(dest):
        raw = Path(tempfile.gettempdir()) / f"claude-mcp-dump-{uuid.uuid4().hex}.dmp"
        if " " in str(raw):
            raise ValueError("The TEMP path contains spaces: specify a destination without spaces.")
    arg_items = ["'C:\\Windows\\System32\\comsvcs.dll,'", "'MiniDump'", f"'{int(pid)}'", _ps_quote(raw)]
    if full:
        arg_items.append("'full'")
    arg_list_literal = ", ".join(arg_items)

    script = (
        f"$p = Start-Process -FilePath 'rundll32.exe' -ArgumentList @({arg_list_literal}) "
        "-NoNewWindow -Wait -PassThru; $p.ExitCode"
    )
    res = run_powershell(script, timeout_s=CONFIG.max_call_seconds)
    if raw.exists():
        _inherit_acl(raw)
        if raw != dest:
            shutil.move(str(raw), str(dest))
            _inherit_acl(dest)

    if not dest.exists():
        raise RuntimeError(
            "The dump was not created (the process may have exited, the PID is wrong, or insufficient rights). "
            f"exit={res['exit_code']} stdout={res['stdout'][:300]!r} stderr={res['stderr'][:500]!r}"
        )
    stat = stat_safe(dest)
    return {"pid": pid, "destination": str(dest), "full": full, "stat": stat}


@mcp.tool(
    description=(
        "Finds an executable by checking the disk directly (PATH + typical "
        "Windows install locations) instead of relying on shell command resolution, "
        "which was unreliable on the original machine. Use it before run_command if you are not sure "
        "that the tool (git/node/python/npm...) resolves."
    )
)
@safe_tool
def find_executable(name: str, extra_paths: Optional[list[str]] = None) -> dict:
    return _find_executable_impl(name, extra_paths)




def _check_download_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"Only HTTPS downloads are allowed: {url}")
    if parsed.hostname is None or parsed.hostname.lower() not in CONFIG.allowed_download_hosts:
        raise ValueError(f"Host is not in the allowed list: {parsed.hostname}")


class _CheckedRedirect(urllib.request.HTTPRedirectHandler):
    """Every redirect step goes through the same check as the original URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_download_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@mcp.tool(
    description=(
        "Downloads a file over HTTPS from an allowed host (redirects are checked too). "
        "An existing file is not overwritten without overwrite=true. Optionally verifies sha256."
    )
)
@safe_tool
def download_file(url: str, destination: str, sha256: Optional[str] = None, overwrite: bool = False) -> dict:
    _check_download_url(url)
    dest = resolve_for_write(destination)
    if dest.exists() and not overwrite:
        raise ValueError(f"File already exists: {dest}. Pass overwrite=true if it should be replaced.")
    dest.parent.mkdir(parents=True, exist_ok=True)

    opener = urllib.request.build_opener(_CheckedRedirect())
    req = urllib.request.Request(url, headers={"User-Agent": "claude-code-mcp"})
    part = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.part")
    digest, total = hashlib.sha256(), 0
    try:
        with opener.open(req, timeout=60) as resp, part.open("wb") as out:
            while chunk := resp.read(1024 * 1024):
                total += len(chunk)
                if total > CONFIG.max_download_bytes:
                    raise ValueError("The file exceeds the maximum download size.")
                digest.update(chunk)
                out.write(chunk)
        if sha256 and digest.hexdigest() != sha256.lower():
            raise ValueError(f"SHA-256 mismatch: got {digest.hexdigest()}")
        os.replace(part, dest)
    finally:
        part.unlink(missing_ok=True)
    return {"destination": str(dest), "bytes": total, "sha256": digest.hexdigest()}


