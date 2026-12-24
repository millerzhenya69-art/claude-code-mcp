"""
Wrappers around subprocess: running PowerShell/git with an extended PATH and
looking up executables on disk (instead of trusting shell resolution, which
was one of the main sources of instability in pc-control on the original
machine). The destructive command check lives in core/danger.py.

IMPORTANT DIAGNOSTIC (observed live during development):
PowerShell started as a child process without a real console (which is how
both pc-control and this server start it) RELIABLY returns the output of
its own cmdlets (Write-Output, Get-Date, ConvertTo-Json...), but
LOSES the output of external native programs (git.exe, python.exe, etc.)
invoked via `&`/bare invocation. This was reproduced many times
(exit code correct, stdout/stderr empty). Automatic display of the
"last expression" without an explicit Write-Output is unreliable too.
That is why run_powershell below ALWAYS runs the script through
Start-Process -RedirectStandardOutput/-RedirectStandardError into files
(the only approach that gave a 100% reproducible, reliable result
in tests) and explicitly Write-Outputs the final exit code. This is the main
architectural difference from pc-control, and it fixes complaint #1 ("failed
to call tool" out of nowhere).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

IS_WINDOWS = os.name == "nt"

# Directories often missing from the PATH of the Claude Desktop process
# on Windows (Electron-like hosts frequently trim PATH).
_WIN_EXTRA_PATH_DIRS = [
    r"C:\Program Files\Git\cmd",
    r"C:\Program Files\Git\bin",
    r"C:\Program Files\nodejs",
    r"C:\Windows\System32",
    r"C:\Windows",
]

_GIT_CANDIDATES = [
    r"C:\Program Files\Git\cmd\git.exe",
    r"C:\Program Files\Git\bin\git.exe",
    r"C:\Program Files (x86)\Git\cmd\git.exe",
    r"C:\Program Files (x86)\Git\bin\git.exe",
]

def _extended_env() -> dict:
    env = dict(os.environ)
    if not IS_WINDOWS:
        return env
    # env var names on Windows are case-insensitive but os.environ keys keep
    # their original casing (often "Path") — find the real key first.
    path_key = next((k for k in env if k.lower() == "path"), "PATH")
    base = env.get(path_key, "")
    extra = ";".join(_WIN_EXTRA_PATH_DIRS)
    sep = "" if base.endswith(";") or not base else ";"
    env[path_key] = f"{base}{sep}{extra}"
    # The same for PATHEXT: otherwise any child powershell.exe/cmd.exe
    # (and everything it launches, including flutter.BAT/`WHERE`) would inherit
    # the truncated ".CPL" and fail to resolve bare command names (python, node,
    # where, flutter, etc.) without an explicit extension. _WIN_PATHEXT is defined below in
    # this same module, which is fine: the name is resolved when the function is CALLED,
    # not when it is declared, and by then the module is fully loaded.
    pathext_key = next((k for k in env if k.lower() == "pathext"), "PATHEXT")
    env[pathext_key] = ";".join(_WIN_PATHEXT)
    return env


def find_git_exe() -> str:
    override = os.environ.get("CLAUDE_MCP_GIT_EXE")
    if override:
        return override
    if IS_WINDOWS:
        for candidate in _GIT_CANDIDATES:
            if Path(candidate).exists():
                return candidate
    found = shutil.which("git")
    return found or "git"


GIT_EXE = find_git_exe()


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kills a process TOGETHER with its children. On Windows proc.kill() only touches powershell.exe itself, while its children
    (the inner powershell from Start-Process, curl, git...) stay alive and hold the pipes, so communicate() after
    a timeout hung forever (incident 2026-12-05: the whole server crashed after the client cancelled a request)."""
    if IS_WINDOWS:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=10,
                stdin=subprocess.DEVNULL,
            )
        except (subprocess.SubprocessError, OSError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _run_capture(argv: list[str], *, cwd, timeout_s: float, env: dict) -> dict:
    """subprocess.run with a hard timeout: kills the process tree when it expires. Output goes to temp files, not pipes:
    a background process that inherited a pipe keeps it open, and the wait hangs after the command has finished.
    Raises subprocess.TimeoutExpired, like subprocess.run."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd) if cwd else None,
            stdout=out,
            stderr=err,
            stdin=subprocess.DEVNULL,
            env=env,
        )
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            raise
        texts = []
        for fh in (out, err):
            fh.seek(0)
            texts.append(fh.read().decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n"))
    return {"stdout": texts[0], "stderr": texts[1], "exit_code": proc.returncode}


def run_git(args: list[str], cwd: str | Path, timeout_s: float = 30.0) -> dict:
    try:
        return _run_capture([GIT_EXE, *args], cwd=cwd, timeout_s=timeout_s, env=_extended_env())
    except subprocess.TimeoutExpired as e:
        raise TimeoutError(f"git {' '.join(args)} did not finish within {timeout_s}s") from e


def _run_powershell_direct(command_args: list[str], cwd: str | Path | None = None, timeout_s: float = 120.0) -> dict:
    """
    A low-level, direct subprocess.run over powershell.exe. Reliable only for
    pure PowerShell expressions/cmdlets (for example, to launch an outer
    Start-Process with redirection into files). Not used directly to execute
    arbitrary agent scripts; run_powershell() below is for that.
    """
    try:
        return _run_capture(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", *command_args],
            cwd=cwd,
            timeout_s=timeout_s,
            env=_extended_env(),
        )
    except subprocess.TimeoutExpired as e:
        raise TimeoutError(f"The command did not finish within {timeout_s}s and was forcibly terminated (with its child processes)") from e


def _ps_quote(value: str) -> str:
    """Escapes a string into PowerShell single quotes (no interpolation)."""
    # PowerShell 5.1 also treats typographic single quotes as closing quotes
    return "'" + re.sub("(['\u2018\u2019\u201a\u201b])", r"\1\1", str(value)) + "'"


def build_ps_invocation(script: str, cwd: str | Path | None = None, tmp_dir: Path | None = None) -> dict:
    """
    Prepares the launch of an arbitrary script: writes it to a temporary .ps1 (no
    escaping hassle) and builds an outer command that runs it via
    Start-Process with stdout/stderr redirected to files, the only reliable way
    to get the output of external programs (see the top of this file).
    Returns outer_script and the script/stdout/stderr paths.
    """
    utf8_prelude = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "$OutputEncoding = [System.Text.Encoding]::UTF8; "
    )
    tmp = tmp_dir or Path(tempfile.gettempdir())
    stamp = uuid.uuid4().hex
    paths = {
        "script": tmp / f"claude-mcp-script-{stamp}.ps1",
        "stdout": tmp / f"claude-mcp-stdout-{stamp}.txt",
        "stderr": tmp / f"claude-mcp-stderr-{stamp}.txt",
    }
    paths["script"].write_text(
        utf8_prelude + script + "\nif ($LASTEXITCODE -ne $null) { exit $LASTEXITCODE }\n",
        encoding="utf-8-sig",
    )
    cwd_clause = f"-WorkingDirectory {_ps_quote(cwd)} " if cwd else ""
    # Start-Process joins arguments with spaces and no quotes, so quote the path ourselves
    quoted_script = _ps_quote('"' + str(paths["script"]) + '"')
    outer_script = (
        f"$p = Start-Process -FilePath 'powershell.exe' "
        f"-ArgumentList '-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass','-File',{quoted_script} "
        f"-RedirectStandardOutput {_ps_quote(paths['stdout'])} -RedirectStandardError {_ps_quote(paths['stderr'])} "
        f"{cwd_clause}-NoNewWindow -PassThru; "
        # no -Wait: it also waits for all descendants. Touching Handle is required, otherwise ExitCode is empty
        f"$null = $p.Handle; $p.WaitForExit(); "
        f'Write-Output "CLAUDE_MCP_EXITCODE:$($p.ExitCode)"'
    )
    return {"outer_script": outer_script, **paths}


def powershell_argv(command_args: list[str]) -> list[str]:
    return ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", *command_args]


_MAX_CAPTURE_BYTES = 16 * 1024 * 1024


def _read_if_exists(path: Path) -> str:
    """Reads command output, but at most 16 MB from the end: gigabytes of output must not eat the server's memory."""
    try:
        size = path.stat().st_size
        if size <= _MAX_CAPTURE_BYTES:
            return path.read_text(encoding="utf-8-sig", errors="replace")
        with path.open("rb") as fh:
            fh.seek(size - _MAX_CAPTURE_BYTES)
            tail = fh.read().decode("utf-8", errors="replace")
        return f"[output is {size} bytes, showing the last {_MAX_CAPTURE_BYTES}]\n" + tail
    except OSError:
        return ""


def run_powershell(script: str, cwd: str | Path | None = None, timeout_s: float = 120.0) -> dict:
    """Runs a script and waits. On timeout the error text keeps whatever was printed."""
    inv = build_ps_invocation(script, cwd)
    try:
        try:
            outer = _run_powershell_direct(["-Command", inv["outer_script"]], timeout_s=timeout_s)
        except TimeoutError as e:
            partial = _read_if_exists(inv["stdout"])[-4000:]
            errors = _read_if_exists(inv["stderr"])[-1500:]
            raise TimeoutError(
                f"{e}. Run long commands via job_start."
                + (f"\n--- stdout before the cutoff ---\n{partial}" if partial else "")
                + (f"\n--- stderr before the cutoff ---\n{errors}" if errors else "")
            ) from e
        m = re.search(r"CLAUDE_MCP_EXITCODE:(-?\d+)", outer["stdout"] or "")
        # No marker: the outer Start-Process itself failed before reaching Write-Output.
        # This is always an error, even if the outer powershell returned 0 (otherwise a "silent success").
        exit_code = int(m.group(1)) if m else (outer["exit_code"] or 1)
        stdout_text = _read_if_exists(inv["stdout"])
        stderr_text = _read_if_exists(inv["stderr"])
        if m is None:
            stderr_text = stderr_text or outer["stderr"]
        return {"stdout": stdout_text, "stderr": stderr_text, "exit_code": exit_code}
    finally:
        for key in ("script", "stdout", "stderr"):
            try:
                inv[key].unlink(missing_ok=True)
            except OSError:
                pass


# IMPORTANT: PATHEXT in the environment of Claude Desktop child processes
# has been observed truncated to literally ".CPL" (instead of the standard
# ".COM;.EXE;.BAT;.CMD;..."), apparently because the Electron host passes a trimmed
# set of environment variables. So NEVER trust PATHEXT from os.environ
# as the only source: always merge it with a safe default
# set, otherwise find_executable would silently "not find" .exe/.cmd/.bat
# files that really exist.
_SAFE_DEFAULT_PATHEXT = [".EXE", ".CMD", ".BAT", ".COM", ".PS1"]
_env_pathext = [e for e in os.environ.get("PATHEXT", "").split(";") if e]
_WIN_PATHEXT = list(dict.fromkeys([*_SAFE_DEFAULT_PATHEXT, *_env_pathext]))  # dedupe, keep order


def find_executable(name: str, extra_paths: list[str] | None = None) -> dict:
    """
    Looks for an executable directly on disk (not via shell resolution),
    which is what was unreliable in pc-control.
    """
    has_ext = Path(name).suffix != ""
    path_key = next((k for k in os.environ if k.lower() == "path"), "PATH")
    path_dirs = [d for d in os.environ.get(path_key, "").split(os.pathsep) if d]
    search_dirs = [*(extra_paths or []), *path_dirs, *_WIN_EXTRA_PATH_DIRS]
    exts = [""] if (has_ext or not IS_WINDOWS) else _WIN_PATHEXT

    checked: list[str] = []
    for d in search_dirs:
        for ext in exts:
            candidate = str(Path(d) / f"{name}{ext}")
            checked.append(candidate)
            if Path(candidate).exists():
                return {"name": name, "found": True, "path": candidate, "checked_count": len(checked)}
    return {
        "name": name,
        "found": False,
        "path": None,
        "checked_count": len(checked),
        "checked_paths_sample": checked[:40],
    }


def run_shell(command: str, cwd: str | Path | None = None, timeout_s: float = 120.0) -> dict:
    """PowerShell on Windows; bash on other OSes (needed for tests)."""
    if IS_WINDOWS:
        return run_powershell(command, cwd=cwd, timeout_s=timeout_s)
    try:
        return _run_capture(["bash", "-c", command], cwd=cwd, timeout_s=timeout_s, env=_extended_env())
    except subprocess.TimeoutExpired as e:
        raise TimeoutError(f"The command did not finish within {timeout_s}s. Run long commands via job_start.") from e
