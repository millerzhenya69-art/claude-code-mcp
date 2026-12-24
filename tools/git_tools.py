"""
Git tools. Ported from pc-control (git_status/diff/log/add/commit/init),
plus a small addition, git_branch (branch list), since it was naturally
missing and is often needed before add_changelog_entry/commit when several
agents work in parallel.

Destructive operations (push, reset --hard, clean -f) are deliberately NOT
included here: as in pc-control, they should go either through run_command with
danger=true (a conscious step) or be done by the user manually.
"""

from __future__ import annotations

import re
from typing import Optional

from core.app import mcp
from core.logging_utils import safe_tool
from core.security import resolve_within_allowed
from core.shell_utils import GIT_EXE, run_git

_SECRET_NAME = re.compile(r"(^|/)(\.env(\.(?!example|sample)[\w.]+)?|id_rsa|id_ed25519|credentials\.json|secrets?\.\w+)$|\.(pem|key|pfx|keystore|jks)$", re.IGNORECASE)


@mcp.tool(
    description=(
        "Runs `git status --porcelain=v1 -b` in the repository directory. Returns the branch and file statuses. "
        "Uses --no-optional-locks so it does not hang waiting for index.lock while another "
        "agent/process is doing git add/commit in the same repository."
    )
)
@safe_tool
def git_status(cwd: str) -> dict:
    repo = resolve_within_allowed(cwd, must_exist=True)
    res = run_git(["--no-optional-locks", "-c", "core.quotepath=false", "status", "--porcelain=v1", "-b"], repo)
    if res["exit_code"] != 0:
        raise RuntimeError(f"git status failed (exit {res['exit_code']}): {res['stderr'] or res['stdout']}")
    lines = [l for l in res["stdout"].split("\n") if l]
    branch_line = next((l for l in lines if l.startswith("##")), None)
    files = [{"status": l[:2], "path": l[3:]} for l in lines if not l.startswith("##")]
    return {"branch": branch_line[3:] if branch_line else None, "files": files, "git_exe": GIT_EXE}


def _check_ref(ref: str) -> str:
    """A revision must not turn into a git option (for example --output=path writes to any file)."""
    if not ref or ref.startswith("-"):
        raise ValueError(f"Invalid revision: {ref!r}")
    return ref


def _git(repo, args: list[str]) -> str:
    res = run_git(["--no-optional-locks", "-c", "core.quotepath=false", *args], repo)
    if res["exit_code"] != 0:
        raise RuntimeError(f"git {args[0]} failed (exit {res['exit_code']}): {res['stderr'] or res['stdout']}")
    return res["stdout"]


def _clip(text: str, limit: int = 60000) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n\n[TRUNCATED: showing {limit} of {len(text)} characters; narrow the request with the file parameter]"


@mcp.tool(
    description=(
        "`git diff`: by default the working copy against the index; staged=true shows the index; ref compares against a revision; "
        "ref and ref2 compare two revisions; stat=true gives only a per-file summary; file limits to one path."
    )
)
@safe_tool
def git_diff(
    cwd: str,
    staged: bool = False,
    file: Optional[str] = None,
    ref: Optional[str] = None,
    ref2: Optional[str] = None,
    stat: bool = False,
) -> str:
    repo = resolve_within_allowed(cwd, must_exist=True)
    args = ["diff", "--no-ext-diff"]
    if staged:
        args.append("--staged")
    if stat:
        args.append("--stat")
    args += [_check_ref(r) for r in (ref, ref2) if r]
    args.append("--")
    if file:
        args.append(file)
    return _clip(_git(repo, args)) or "(no changes)"


@mcp.tool(
    description=(
        "`git show`: a commit with summary and diff (HEAD by default). With the file parameter, the contents of "
        "that file (path from the repository root) at revision ref, without changing the working copy."
    )
)
@safe_tool
def git_show(cwd: str, ref: str = "HEAD", file: Optional[str] = None, stat_only: bool = False) -> str:
    repo = resolve_within_allowed(cwd, must_exist=True)
    _check_ref(ref)
    if file:
        return _clip(_git(repo, ["show", "--no-ext-diff", f"{ref}:{file.replace(chr(92), '/')}"]))
    args = ["show", "--no-ext-diff", "--stat", *([] if stat_only else ["--patch"]), ref, "--"]
    return _clip(_git(repo, args))


@mcp.tool(description="Runs `git log` in the repository directory. Returns the latest commits (hash, author, date, subject).")
@safe_tool
def git_log(cwd: str, max_count: int = 20, file: Optional[str] = None) -> list[dict]:
    repo = resolve_within_allowed(cwd, must_exist=True)
    max_count = min(max_count, 200)
    args = ["--no-optional-locks", "log", f"-n{max_count}", "--pretty=format:%H%x09%an%x09%ad%x09%s", "--date=iso-strict"]
    if file:
        args += ["--", file]
    res = run_git(args, repo)
    if res["exit_code"] != 0:
        raise RuntimeError(f"git log failed (exit {res['exit_code']}): {res['stderr'] or res['stdout']}")
    commits = []
    for line in res["stdout"].split("\n"):
        if not line:
            continue
        parts = line.split("\t")
        h, author, date = parts[0], parts[1], parts[2]
        subject = "\t".join(parts[3:])
        commits.append({"hash": h, "author": author, "date": date, "subject": subject})
    return commits


@mcp.tool(description="Runs `git add` for the given paths (or all changes) in the repository directory.")
@safe_tool
def git_add(cwd: str, paths: Optional[list[str]] = None) -> dict:
    repo = resolve_within_allowed(cwd, must_exist=True)
    args = ["add", "--", *paths] if paths else ["add", "-A"]
    res = run_git(args, repo)
    if res["exit_code"] != 0:
        raise RuntimeError(f"git add failed (exit {res['exit_code']}): {res['stderr'] or res['stdout']}")
    staged = [f for f in _git(repo, ["diff", "--staged", "--name-only", "-z"]).split("\0") if f]
    result = {"staged": paths or "all changes", "files_in_index": staged[:200], "count": len(staged)}
    suspicious = [f for f in staged if _SECRET_NAME.search(f)]
    if suspicious:
        result["warning"] = f"The index contains files that look like secrets: {', '.join(suspicious)}. Check before committing."
    return result


@mcp.tool(description="Runs `git commit -m <message>` in the repository directory. Fails explicitly if there is nothing to commit.")
@safe_tool
def git_commit(cwd: str, message: str) -> dict:
    repo = resolve_within_allowed(cwd, must_exist=True)
    res = run_git(["commit", "-m", message], repo)
    if res["exit_code"] != 0:
        raise RuntimeError(f"git commit failed (exit {res['exit_code']}): {res['stderr'] or res['stdout']}")
    return {"commit": res["stdout"].strip()}


@mcp.tool(
    description=(
        "Runs `git init` in a directory and (by default) creates a sensible "
        ".gitignore if there is none yet. Idempotent: safe to call on an already "
        "initialized repository."
    )
)
@safe_tool
def git_init(cwd: str, create_gitignore: bool = True) -> dict:
    repo = resolve_within_allowed(cwd, must_exist=True)
    res = run_git(["init"], repo)
    if res["exit_code"] != 0:
        raise RuntimeError(f"git init failed (exit {res['exit_code']}): {res['stderr'] or res['stdout']}")

    gitignore_created = False
    gitignore_path = repo / ".gitignore"
    if create_gitignore and not gitignore_path.exists():
        default_gitignore = "\n".join(
            [
                "node_modules/", ".env", ".env.local", ".env.*.local",
                "dist/", "build/", ".next/", "out/",
                "__pycache__/", "*.pyc", ".venv/", "venv/",
                ".DS_Store", "Thumbs.db", "*.log", "*.bak", "*.bak_*",
                ".idea/", ".vscode/*", "!.vscode/extensions.json",
                ".gradle/",
            ]
        ) + "\n"
        gitignore_path.write_text(default_gitignore, encoding="utf-8")
        gitignore_created = True
    return {"initialized": True, "cwd": str(repo), "gitignore_created": gitignore_created}


@mcp.tool(description="Shows the list of repository branches (local, with the current one marked).")
@safe_tool
def git_branch(cwd: str) -> dict:
    repo = resolve_within_allowed(cwd, must_exist=True)
    res = run_git(["--no-optional-locks", "branch"], repo)
    if res["exit_code"] != 0:
        raise RuntimeError(f"git branch failed (exit {res['exit_code']}): {res['stderr'] or res['stdout']}")
    branches = []
    current = None
    for line in res["stdout"].split("\n"):
        if not line.strip():
            continue
        is_current = line.startswith("*")
        name = line[1:].strip() if is_current else line.strip()
        if is_current:
            current = name
        branches.append(name)
    return {"current": current, "branches": branches}
