"""
Tools for the projects in config.json -> projects. Everywhere, instead of a project name
you can pass directory, any folder inside the allowed roots.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

from core import jobs
from core.app import mcp
from core.config import CONFIG
from core.logging_utils import safe_tool
from core.security import is_link, resolve_for_write, resolve_within_allowed
from core.shell_utils import IS_WINDOWS
from core.textio import TextFile, read_text_file, write_text_file
from core.walk import is_noise_dir
from tools.fs_tools import search_content
from tools.job_tools import job_report


def _project_root(project: Optional[str], directory: Optional[str] = None) -> Path:
    raw = directory or str(CONFIG.project_root(project))
    return resolve_within_allowed(raw, must_exist=True)


def _project_cfg(project: Optional[str], directory: Optional[str]) -> dict:
    return {} if directory else CONFIG.project(project)


@mcp.tool(description="List of registered projects and their root directories (from config.json).")
@safe_tool
def list_projects() -> dict:
    return {
        "default_project": CONFIG.default_project,
        "projects": {name: cfg.get("root") for name, cfg in CONFIG.projects.items()},
    }


@mcp.tool(
    description=(
        "Project file tree (project is a key from config.json, or use directory). Service folders "
        "are skipped. Call it before making changes to see where things are."
    )
)
@safe_tool
def project_tree(
    project: Optional[str] = None, depth: int = 4, directory: Optional[str] = None, max_entries: int = 800
) -> str:
    root = _project_root(project, directory)
    lines = [f"📁 {root.name}/"]
    cut = False

    def walk(p: Path, prefix: str, level: int) -> None:
        nonlocal cut
        if level > depth or cut:
            return
        try:
            entries = sorted(p.iterdir(), key=lambda e: (e.is_file(), e.name.lower()))
        except OSError:
            return
        entries = [e for e in entries if not (e.is_dir() and is_noise_dir(e))]
        for i, entry in enumerate(entries):
            if len(lines) > max_entries:
                cut = True
                return
            last = i == len(entries) - 1
            is_dir = entry.is_dir()
            lines.append(f"{prefix}{'└── ' if last else '├── '}{entry.name}{'/' if is_dir else ''}")
            if is_dir and not is_link(entry):
                walk(entry, prefix + ("    " if last else "│   "), level + 1)

    walk(root, "", 1)
    if cut:
        lines.append(f"[TRUNCATED at {max_entries} lines; reduce depth or specify a subdirectory]")
    return "\n".join(lines)


@mcp.tool(
    description=(
        "Search for a string (not a regex) in all text files of a project in any language, respecting .gitignore. "
        "glob narrows the search, e.g. '*.dart'. For regex use search_files."
    )
)
@safe_tool
def search_in_code(
    query: str, project: Optional[str] = None, max_matches: int = 50,
    directory: Optional[str] = None, glob: Optional[str] = None,
) -> dict:
    if not query:
        raise ValueError("query must not be empty")
    root = _project_root(project, directory)
    res = search_content(root, re.compile(re.escape(query), re.IGNORECASE), glob=glob,
                         max_matches=max(1, min(max_matches, 1000)))
    res["matches"] = [
        f"{Path(m['file']).relative_to(root).as_posix()}:{m['line']}  {m['text'].strip()}" for m in res["matches"]
    ]
    return res


@mcp.tool(
    description=(
        "Who else references a symbol (class/function/variable) besides the defining file: a check "
        "before deleting. Searches all text files in any language. defining_file is a path "
        "relative to the project root."
    )
)
@safe_tool
def find_references(
    symbol: str, project: Optional[str] = None, defining_file: Optional[str] = None,
    directory: Optional[str] = None,
) -> dict:
    if not symbol.strip():
        raise ValueError("symbol must not be empty")
    root = _project_root(project, directory)
    defining = None
    if defining_file:
        defining = (root / defining_file).resolve()
        if not defining.is_file():
            raise ValueError(f"defining_file not found: {defining_file}")

    # word boundaries that also work for names like $scope or _private
    pattern = re.compile(r"(?<![\w$])" + re.escape(symbol) + r"(?![\w$])")
    res = search_content(root, pattern, max_matches=2000)
    external, self_refs = [], 0
    for m in res["matches"]:
        if defining and Path(m["file"]).resolve() == defining:
            self_refs += 1
        else:
            external.append({"file": Path(m["file"]).relative_to(root).as_posix(),
                             "line": m["line"], "text": m["text"].strip()})

    incomplete = res["truncated"] or res["files_list_truncated"] or res["skipped_large_count"]
    if external:
        verdict = f"FOUND {len(external)} external references; deleting will probably break something."
    elif incomplete:
        verdict = "No references found, but the search was INCOMPLETE (limits or skipped large files); no conclusion can be drawn."
    else:
        verdict = ("No external references found. The search is textual and does not see dynamic access "
                   "or files from .gitignore.")
    return {
        "symbol": symbol,
        "external_references": external[:200],
        "external_reference_count": len(external),
        "self_references_in_defining_file": self_refs,
        "search_incomplete": bool(incomplete),
        "verdict": verdict,
    }


def _changelog_path(project: Optional[str], directory: Optional[str]) -> Path:
    root = _project_root(project, directory)
    return resolve_within_allowed(str(root / _project_cfg(project, directory).get("changelog", "CHANGELOG.md")))


@mcp.tool(description="Adds an entry to the end of the project's CHANGELOG.md (or the file from the 'changelog' field in config).")
@safe_tool
def add_changelog_entry(
    summary: str, changes: list[str], project: Optional[str] = None, directory: Optional[str] = None
) -> str:
    changelog = resolve_for_write(str(_changelog_path(project, directory)))
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    entry = "\n".join([f"\n## [{timestamp}]", f"**{summary}**\n", *(f"- {c}" for c in changes), ""])
    if changelog.exists():
        tf = read_text_file(changelog)
        tf.text += entry
    else:
        changelog.parent.mkdir(parents=True, exist_ok=True)
        tf = TextFile(f"# Changelog\n{entry}")
    write_text_file(changelog, tf)
    return f"✅ Changelog updated: {changelog}\n{entry}"


@mcp.tool(description="Reads the project's CHANGELOG.md; tail_lines>0 returns only the last lines.")
@safe_tool
def read_changelog(project: Optional[str] = None, directory: Optional[str] = None, tail_lines: int = 200) -> str:
    changelog = _changelog_path(project, directory)
    if not changelog.exists():
        return "📋 Changelog is empty (not created yet)"
    lines = read_text_file(changelog).text.split("\n")
    if 0 < tail_lines < len(lines):
        return f"[showing the last {tail_lines} of {len(lines)} lines]\n" + "\n".join(lines[-tail_lines:])
    return "\n".join(lines)


# --- project type detection and running checks ---

def _text(path: Path) -> str:
    try:
        return read_text_file(path, 1024 * 1024).text
    except (OSError, ValueError):
        return ""


def _python_cmd(root: Path) -> str:
    for venv in (".venv", "venv"):
        rel = f"{venv}/Scripts/python.exe" if IS_WINDOWS else f"{venv}/bin/python"
        if (root / rel).is_file():
            return f"& '.\\{rel.replace('/', chr(92))}'" if IS_WINDOWS else f"./{rel}"
    return "python" if IS_WINDOWS else "python3"


def detect(root: Path, overrides: Optional[dict] = None) -> dict:
    types: list[str] = []
    commands: dict[str, list[str]] = {"test": [], "lint": []}

    if (root / "package.json").is_file():
        types.append("node")
        try:
            scripts = json.loads(_text(root / "package.json") or "{}").get("scripts", {})
        except (json.JSONDecodeError, AttributeError):
            scripts = {}
        pm = "pnpm" if (root / "pnpm-lock.yaml").exists() else "yarn" if (root / "yarn.lock").exists() else "npm"
        if "test" in scripts and "no test specified" not in str(scripts["test"]):
            commands["test"].append(f"{pm} run test")
        if "lint" in scripts:
            commands["lint"].append(f"{pm} run lint")

    if (root / "pubspec.yaml").is_file():
        flutter = "sdk: flutter" in _text(root / "pubspec.yaml")
        types.append("flutter" if flutter else "dart")
        tool = "flutter" if flutter else "dart"
        if (root / "test").is_dir():
            commands["test"].append(f"{tool} test")
        commands["lint"].append(f"{tool} analyze")

    markers = ("pyproject.toml", "requirements.txt", "setup.py")
    if any((root / m).is_file() for m in markers) or any(root.glob("*.py")):
        types.append("python")
        py = _python_cmd(root)
        config_text = "".join(_text(root / f) for f in ("pyproject.toml", "requirements.txt", "requirements-dev.txt"))
        if (root / "pytest.ini").exists() or (root / "conftest.py").exists() or "pytest" in config_text:
            commands["test"].append(f"{py} -m pytest -q")
        elif (root / "tests").is_dir():
            commands["test"].append(f"{py} -m unittest discover -s tests")
        if (root / "ruff.toml").exists() or "[tool.ruff" in config_text:
            commands["lint"].append(f"{py} -m ruff check .")

    if (root / "go.mod").is_file():
        types.append("go")
        commands["test"].append("go test ./...")
        commands["lint"].append("go vet ./...")
    if (root / "Cargo.toml").is_file():
        types.append("rust")
        commands["test"].append("cargo test")
        commands["lint"].append("cargo clippy")
    if (root / "build.gradle").is_file() or (root / "build.gradle.kts").is_file():
        types.append("gradle (Gradle builds and tests are run by the user)")

    for kind, value in (overrides or {}).items():
        commands[kind] = [value] if isinstance(value, str) else list(value)
    return {"types": types, "commands": commands}


@mcp.tool(
    description=(
        "Detects the project type (Node, Flutter/Dart, Python, Go, Rust) and the test and lint commands. "
        "Custom commands are set in config.json: projects.<name>.commands = {\"test\": ..., \"lint\": ...}."
    )
)
@safe_tool
def detect_project(project: Optional[str] = None, directory: Optional[str] = None) -> dict:
    root = _project_root(project, directory)
    return {"root": str(root), **detect(root, _project_cfg(project, directory).get("commands"))}


@mcp.tool(
    description=(
        "Runs the project's tests (kind='test') or linter (kind='lint') as a background job and waits up to "
        "wait_seconds. If it has not finished, continue with job_status(job_id). Does not run builds."
    )
)
@safe_tool
def run_check(
    kind: str = "test", project: Optional[str] = None, directory: Optional[str] = None, wait_seconds: int = 120
) -> list[dict]:
    if kind not in ("test", "lint"):
        raise ValueError("kind must be 'test' or 'lint'")
    root = _project_root(project, directory)
    commands = detect(root, _project_cfg(project, directory).get("commands"))["commands"].get(kind) or []
    if not commands:
        raise ValueError(f"No {kind} command is defined for {root}. Set projects.<name>.commands in config.json.")
    reports = []
    for command in commands:
        job = jobs.start(command, root, f"{kind}: {root.name}")
        job.wait(max(0, min(wait_seconds, 150)) / len(commands))
        reports.append({"command": command, **job_report(job, 60)})
    return reports
