"""
File tools: a merge and refinement of pc-control (list_directory,
read_file, write_file, edit_file, create_directory, delete_path, glob_files,
search_files) and veyra-project (find_file, search_in_code, generalized here
through glob_files/search_files with an extension filter).
"""

from __future__ import annotations

import codecs
import os
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Optional

from core.app import mcp
from core.config import CONFIG
from core.diff_utils import apply_line_range, apply_replacements, apply_unified_diff, make_unified_diff, split_lines
from core.logging_utils import safe_tool
from core.security import (
    ensure_removable, ensure_writable, is_link, resolve_for_write, resolve_within_allowed, stat_safe,
)
from core.textio import (
    MAX_EDIT_BYTES, TextFile, atomic_write_bytes, decode_bytes, detect_encoding, encode_text, normalize_newlines,
    read_text_file, sniff_format, write_text_file,
)
from core.walk import glob_matcher, is_noise_dir, walk_files

@mcp.tool(description="Shows the allowed directories, limits and log paths of this MCP server.")
@safe_tool
def list_allowed_roots() -> dict:
    return {
        "allowed_roots": [str(r) for r in CONFIG.allowed_roots],
        "max_read_bytes": CONFIG.max_read_bytes,
        "max_download_bytes": CONFIG.max_download_bytes,
        "allowed_download_hosts": CONFIG.allowed_download_hosts,
        "log_file": str(CONFIG.log_file),
        "config_path": str(CONFIG.config_path),
        "projects": list(CONFIG.projects.keys()),
    }


@mcp.tool(
    description=(
        "List of files/directories. With recursive=true does not enter service folders "
        "(node_modules, .git, venv, etc.) unless include_ignored=true is given. "
        "truncated=true means max_entries was hit (2000 at most)."
    )
)
@safe_tool
def list_directory(
    directory: str, recursive: bool = False, max_entries: int = 200, include_ignored: bool = False
) -> dict:
    root = resolve_within_allowed(directory, must_exist=True)
    max_entries = max(1, min(max_entries, 2000))
    out: list[dict] = []
    truncated = False
    queue = [root]
    while queue and not truncated:
        current = queue.pop(0)  # breadth-first: upper levels are not lost when truncating
        try:
            entries = sorted(current.iterdir(), key=lambda e: (e.is_file(), e.name.lower()))
        except OSError:
            continue
        for entry in entries:
            info = stat_safe(entry)
            if not info:
                continue
            if len(out) >= max_entries:
                truncated = True
                break
            out.append(info)
            if recursive and entry.is_dir() and not is_link(entry):
                if include_ignored or not is_noise_dir(entry):
                    queue.append(entry)
    return {"entries": out, "truncated": truncated}


_DEFAULT_READ_BYTES = 65536
_MAX_FULL_LOAD = 20 * 1024 * 1024


def _iter_lines(p: Path):
    """(number, line without the line break, byte offset after the line), without loading the whole file."""
    size = p.stat().st_size
    with p.open("rb") as fh:
        sample = size if size <= _MAX_FULL_LOAD else 65536
        head = fh.read(sample)
        encoding, bom = detect_encoding(head, complete=size <= sample)
        old_mac = b"\r" in head and b"\n" not in head  # "\r"-only line endings
        if encoding.startswith("utf-16") or old_mac:
            if size > _MAX_FULL_LOAD:
                raise ValueError("A UTF-16 file or a file with \\r line endings over 20 MB cannot be read in parts.")
            for n, line in enumerate(split_lines(read_text_file(p).text)[0], 1):
                yield n, line, None
            return
        fh.seek(len(bom))
        pos, n = len(bom), 0
        for raw in fh:
            pos += len(raw)
            n += 1
            yield n, raw.decode(encoding.removesuffix("-mixed"), errors="replace").rstrip("\r\n"), pos


def _read_from_offset(p: Path, offset: int, limit: int, with_line_numbers: bool) -> str:
    """Reading from a byte offset in the file's encoding (the offset may fall inside a line)."""
    size = p.stat().st_size
    with p.open("rb") as fh:
        encoding, bom = detect_encoding(fh.read(65536), complete=size <= 65536)
        if encoding.startswith("utf-16") and (offset - len(bom)) % 2:
            raise ValueError("For UTF-16 the offset must be even (counting the BOM).")
        offset = max(offset, len(bom))
        limit = max(limit, 8)  # reading less than one character is impossible: the offset would not move
        fh.seek(offset)
        data = fh.read(limit)
    enc = encoding.removesuffix("-mixed")
    dec = codecs.getincrementaldecoder(enc)(errors="replace")
    text = dec.decode(data, final=False)
    cut = offset + len(data) < size
    used = len(data)
    if cut:
        used -= len(dec.getstate()[0])  # an incomplete character goes into the next chunk
        if text.endswith("\r"):  # and \r too: otherwise a \r\n pair would give two empty lines
            text = text[:-1]
            used -= len("\r".encode("utf-16-le" if enc.startswith("utf-16") else "ascii"))
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if with_line_numbers:
        text = "\n".join(f"{i}\t{l}" for i, l in enumerate(text.split("\n"), 1))
    note = f"\n\n[TRUNCATED: showing {used} bytes from offset {offset}; continue with: offset={offset + used}]" if cut else ""
    return text + note


def read_slice(
    p: Path,
    offset: int = 0,
    max_bytes: Optional[int] = None,
    with_line_numbers: bool = False,
    start_line: Optional[int] = None,
    end_line: Optional[int] = None,
) -> str:
    limit = max(1, min(max_bytes or _DEFAULT_READ_BYTES, CONFIG.max_read_bytes))
    if offset:
        return _read_from_offset(p, offset, limit, with_line_numbers)
    first = max(1, start_line or 1)
    out: list[str] = []
    used = 0
    note = ""
    for n, line, _ in _iter_lines(p):
        if n < first:
            continue
        if end_line and n > end_line:
            break
        cost = len(line.encode("utf-8")) + 1
        if used + cost > limit:
            if not out:
                head = line.encode("utf-8")[:limit].decode("utf-8", errors="ignore")
                out.append(f"{n}\t{head}" if with_line_numbers else head)
                note = f"line {n} is longer than the {limit} byte limit and was cut; increase max_bytes"
            else:
                note = f"showing lines up to {n - 1}; continue with: start_line={n}"
            break
        used += cost
        out.append(f"{n}\t{line}" if with_line_numbers else line)
    text = "\n".join(out)
    if note:
        return f"{text}\n\n[TRUNCATED: {note}. File size is {p.stat().st_size} bytes]"
    if not (start_line or end_line or with_line_numbers):
        with p.open("rb") as fh:
            fh.seek(max(0, p.stat().st_size - 2))
            if fh.read().endswith((b"\n", b"\n\x00")):
                text += "\n"
    return text


@mcp.tool(
    description=(
        "Reads a text file (UTF-8/UTF-16/cp1251), line endings normalized to LF. "
        "with_line_numbers=true gives the form 'N<tab>text'. start_line/end_line set the line range. "
        "offset is a byte offset (start_line/end_line are ignored with it). At most 64 KB by default (max_bytes raises the limit); if the file is not shown in full, "
        "a [TRUNCATED ...] note with the line number to continue from is added at the end."
    )
)
@safe_tool
def read_file(
    file: str,
    offset: int = 0,
    max_bytes: Optional[int] = None,
    with_line_numbers: bool = False,
    start_line: Optional[int] = None,
    end_line: Optional[int] = None,
) -> str:
    p = resolve_within_allowed(file, must_exist=True)
    return read_slice(p, offset, max_bytes, with_line_numbers, start_line, end_line)


@mcp.tool(
    description=(
        "Creates/overwrites a whole text file. For targeted edits use edit_file. "
        "An existing file keeps its encoding, BOM and line ending style (CRLF/LF); "
        "encoding and newline ('keep'|'lf'|'crlf') let you set them explicitly. "
        "backup=true saves a copy as <name>.bak_YYYYMMDD_HHMMSS."
    )
)
@safe_tool
def write_file(
    file: str,
    content: str,
    create_parents: bool = False,
    backup: bool = False,
    encoding: Optional[str] = None,
    newline: str = "keep",
    allow_protected: bool = False,
) -> dict:
    p = resolve_for_write(file, allow_protected)
    if newline not in ("keep", "lf", "crlf"):
        raise ValueError("newline must be 'keep', 'lf' or 'crlf'")
    if encoding:
        codecs.lookup(encoding)

    old = None
    if p.is_file():
        try:
            if p.stat().st_size <= MAX_EDIT_BYTES:
                old = decode_bytes(p.read_bytes())  # broken bytes do not prevent taking the line ending style and BOM
            else:
                old = sniff_format(p)
        except ValueError:
            old = None  # binary: write it as a new file

    tf = TextFile(content, encoding or (old.encoding if old else "utf-8"))
    if old and not encoding:
        tf.bom = old.bom
    if newline != "keep":
        tf.text, tf.newline = normalize_newlines(content), "\r\n" if newline == "crlf" else "\n"
    elif old:
        tf.text, tf.newline = normalize_newlines(content), old.newline
    data = encode_text(tf)

    if create_parents:
        p.parent.mkdir(parents=True, exist_ok=True)
    backup_path = _make_backup(p) if backup and p.exists() else None
    atomic_write_bytes(p, data)

    info = stat_safe(p)
    info["encoding"] = tf.encoding
    if old and old.mixed_newlines and newline == "keep":
        info["note"] = f"The file had mixed line endings; they were normalized to {tf.newline!r}."
    if backup_path:
        info["backup"] = str(backup_path)
    return info


def _make_backup(p: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    candidate = p.with_name(f"{p.name}.bak_{stamp}")
    n = 1
    while candidate.exists():
        n += 1
        candidate = p.with_name(f"{p.name}.bak_{stamp}_{n}")
    shutil.copy2(p, candidate)
    return candidate


def _as_line_number(value, name: str) -> int:
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    raise ValueError(f"line_range.{name} must be an integer, got {value!r}")


def _apply_edit(original: str, line_range, replacements, diff) -> str:
    modes_given = sum(x is not None and x != "" and x != [] and x != {} for x in (line_range, replacements, diff))
    if modes_given != 1:
        raise ValueError(
            'Specify EXACTLY ONE of the parameters: "line_range", "replacements" or "diff". '
            f"Modes passed: {modes_given}."
        )
    if line_range:
        return apply_line_range(
            original,
            _as_line_number(line_range.get("start_line"), "start_line"),
            _as_line_number(line_range.get("end_line"), "end_line"),
            line_range.get("new_text", ""),
        )
    if replacements:
        return apply_replacements(original, replacements)
    return apply_unified_diff(original, normalize_newlines(diff))


@mcp.tool(
    description=(
        "A targeted edit of an existing text file without resending the whole file. "
        "Encoding (UTF-8/UTF-16/cp1251), BOM and line endings are preserved. "
        "Exactly ONE mode per call:\n"
        "(1) line_range={start_line, end_line, new_text}: replace lines by number (see "
        "read_file(with_line_numbers=true)). end_line=start_line-1 inserts before start_line; "
        "an empty new_text deletes the lines.\n"
        "(2) replacements=[{old_str, new_str, replace_all?}]: old_str must occur exactly "
        "once, or use replace_all=true. All or nothing.\n"
        "(3) diff — unified diff.\n"
        "dry_run=true only shows the diff. For several files at once use edit_many."
    )
)
@safe_tool
def edit_file(
    file: str,
    line_range: Optional[dict] = None,
    replacements: Optional[list[dict]] = None,
    diff: Optional[str] = None,
    dry_run: bool = False,
    allow_protected: bool = False,
) -> dict:
    p = resolve_for_write(file, allow_protected, must_exist=True)
    tf = read_text_file(p)
    original = tf.text
    updated = _apply_edit(original, line_range, replacements, diff)

    result = {"file": str(p), "changed": updated != original, "diff": make_unified_diff(original, updated, p.name)}
    if tf.encoding != "utf-8":
        result["encoding"] = tf.encoding
    if dry_run:
        result["dry_run"] = True
        return result
    if not result["changed"]:
        result["note"] = "No changes: the result is identical to the original."
        return result
    tf.text = updated
    write_text_file(p, tf)
    if tf.mixed_newlines:
        result["note"] = f"The file had mixed line endings; they were normalized to {tf.newline!r}."
    result["stat"] = stat_safe(p)
    return result


@mcp.tool(description="Creates a directory (recursively if needed) inside an allowed root.")
@safe_tool
def create_directory(directory: str) -> dict:
    p = resolve_for_write(directory)
    p.mkdir(parents=True, exist_ok=True)
    return stat_safe(p)


def _force_remove(func, path, exc) -> None:
    """rmtree error handler: clears read-only (.git objects on Windows) and retries."""
    err = exc[1] if isinstance(exc, tuple) else exc
    try:
        os.chmod(path, 0o700)
        func(path)
    except OSError:
        raise err


def _rmtree_force(path: Path) -> None:
    try:
        shutil.rmtree(path, onexc=_force_remove)  # Python 3.12+
    except TypeError:
        shutil.rmtree(path, onerror=_force_remove)


@mcp.tool(
    description=(
        "Deletes a file or directory. Requires confirm=true; call it only "
        "after explicit confirmation by the user. For directories pass recursive=true."
    )
)
@safe_tool
def delete_path(target: str, recursive: bool = False, confirm: bool = False) -> dict:
    if not confirm:
        raise ValueError("Deletion rejected: confirm=true is required. Ask the user for confirmation.")
    # a symlink/junction is removed as a link (even a broken one or one pointing outside the roots),
    # not what it points to; the link itself must be inside the roots
    raw = Path(target)
    if not raw.is_absolute():
        raw = Path.cwd() / raw
    if is_link(raw):
        link = resolve_within_allowed(str(raw.parent)) / raw.name
        ensure_writable(link)
        try:
            raw.unlink()
        except OSError:
            os.rmdir(raw)  # junction
        return {"deleted": str(link), "kind": "link"}
    p = resolve_within_allowed(target, must_exist=True)
    ensure_removable(p)
    if p.is_dir():
        if recursive:
            _rmtree_force(p)
        else:
            p.rmdir()
    else:
        try:
            p.unlink()
        except PermissionError:
            os.chmod(p, 0o700)  # read-only attribute
            p.unlink()
    return {"deleted": str(p)}


def _glob_files_impl(directory: str, pattern: str, max_results: int = 500, include_ignored: bool = False) -> dict:
    root = resolve_within_allowed(directory, must_exist=True)
    max_results = max(1, min(max_results, 5000))
    match = glob_matcher(pattern)
    files, walk_cut = walk_files(root, 50000, respect_gitignore=False, include_ignored=include_ignored)
    out: list[str] = []
    for f in files:
        if match(f.relative_to(root).as_posix()):
            if len(out) >= max_results:
                return {"matches": out, "truncated": True}
            out.append(str(f))
    return {"matches": out, "truncated": walk_cut}


@mcp.tool(
    description=(
        'Finds files by glob (e.g. "**/*.py", "src/**/*.{ts,tsx}", "*.md"). * does not cross "/", '
        "a pattern without '/' is matched against the file name. Service folders are skipped unless include_ignored=true."
    )
)
@safe_tool
def glob_files(directory: str, pattern: str, max_results: int = 500, include_ignored: bool = False) -> dict:
    return _glob_files_impl(directory, pattern, max_results, include_ignored)


def search_content(
    root: Path,
    regex: re.Pattern,
    *,
    glob: Optional[str] = None,
    max_matches: int = 200,
    context_lines: int = 0,
    max_file_bytes: Optional[int] = None,
    include_ignored: bool = False,
) -> dict:
    """Shared content search for search_files, search_in_code and find_references."""
    match = glob_matcher(glob) if glob else None
    limit_bytes = min(max_file_bytes or CONFIG.max_read_bytes, _MAX_FULL_LOAD)
    files, walk_cut = walk_files(root, 20000, include_ignored=include_ignored)
    base = root if root.is_dir() else root.parent
    matches: list[dict] = []
    skipped_large: list[str] = []
    result = lambda more: {
        "matches": matches,
        "truncated": more,
        "files_list_truncated": walk_cut,
        "skipped_large_files": skipped_large[:20],
        "skipped_large_count": len(skipped_large),
    }
    for f in files:
        if match and not match(f.relative_to(base).as_posix()):
            continue
        try:
            if f.stat().st_size > limit_bytes:
                skipped_large.append(str(f))
                continue
            content = decode_bytes(f.read_bytes()).text
        except (OSError, ValueError):
            continue  # binary or unreadable
        lines = content.split("\n")
        for i, line in enumerate(lines):
            if not regex.search(line):
                continue
            if len(matches) >= max_matches:
                return result(True)
            ctx = None
            if context_lines > 0:
                ctx = "\n".join(lines[max(0, i - context_lines): i + context_lines + 1])
            matches.append({"file": str(f), "line": i + 1, "text": line[:500], "context": ctx})
    return result(False)


@mcp.tool(
    description=(
        "Regex search in file CONTENTS. flags: 'i' is case-insensitive. glob filters files. "
        "Respects .gitignore and skips service folders (include_ignored=true searches everywhere). "
        "Files larger than max_file_bytes are skipped and listed in skipped_large_files."
    )
)
@safe_tool
def search_files(
    directory: str,
    pattern: str,
    flags: str = "i",
    glob: Optional[str] = None,
    max_matches: int = 200,
    context_lines: int = 0,
    max_file_bytes: Optional[int] = None,
    include_ignored: bool = False,
) -> dict:
    root = resolve_within_allowed(directory, must_exist=True)
    regex = re.compile(pattern, re.IGNORECASE if "i" in (flags or "") else 0)
    return search_content(
        root,
        regex,
        glob=glob,
        max_matches=max(1, min(max_matches, 2000)),
        context_lines=max(0, min(context_lines, 10)),
        max_file_bytes=max_file_bytes,
        include_ignored=include_ignored,
    )


@mcp.tool(
    description='Finds files by part of the name (e.g. find_file(directory, "payment")). A wrapper around glob_files.'
)
@safe_tool
def find_file(directory: str, name: str, max_results: int = 200) -> dict:
    return _glob_files_impl(directory, f"*{name}*", max_results)
