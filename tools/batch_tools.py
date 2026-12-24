"""Batch and file operations: reading/editing several files, moving, copying, outline."""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path
from typing import Optional, Union

from core.app import mcp
from core.diff_utils import make_unified_diff
from core.logging_utils import safe_tool
from core.outline import outline
from core.security import (
    ensure_removable, is_link, is_under, resolve_for_write, resolve_within_allowed, stat_safe,
)
from core.textio import TextFile, atomic_write_bytes, encode_text, read_text_file
from tools.fs_tools import _apply_edit, read_slice

_MAX_BATCH = 50


@mcp.tool(
    description=(
        "Reads several files in one call. files is a list of paths or objects "
        "{file, start_line?, end_line?}. An error on one file does not cancel the others."
    )
)
@safe_tool
def read_many_files(
    files: list[Union[str, dict]], with_line_numbers: bool = False, max_bytes_per_file: int = 32768
) -> list[dict]:
    if not files or len(files) > _MAX_BATCH:
        raise ValueError(f"Pass from 1 to {_MAX_BATCH} files.")
    out, budget = [], 300_000
    for item in files:
        spec = {"file": item} if isinstance(item, str) else dict(item)
        name = spec.get("file", "")
        if budget <= 0:
            out.append({"file": name, "error": "skipped: the total response limit is exhausted"})
            continue
        try:
            p = resolve_within_allowed(name, must_exist=True)
            text = read_slice(
                p, max_bytes=min(max_bytes_per_file, budget), with_line_numbers=with_line_numbers,
                start_line=spec.get("start_line"), end_line=spec.get("end_line"),
            )
        except Exception as e:  # noqa: BLE001
            out.append({"file": name, "error": str(e)})
            continue
        budget -= len(text.encode("utf-8"))
        out.append({"file": str(p), "content": text})
    return out


@mcp.tool(
    description=(
        "Edits several files in one call, all or nothing. edits is a list of "
        "{file, line_range | replacements | diff} (same format as edit_file). If even one edit "
        "does not apply, no file is changed. dry_run=true only shows the diff."
    )
)
@safe_tool
def edit_many(edits: list[dict], dry_run: bool = False, allow_protected: bool = False) -> dict:
    if not edits or len(edits) > _MAX_BATCH:
        raise ValueError(f"Pass from 1 to {_MAX_BATCH} edits.")
    pending: dict[Path, tuple[TextFile, str, str]] = {}  # path -> (file, original, new)
    for i, edit in enumerate(edits):
        try:
            p = resolve_for_write(edit.get("file", ""), allow_protected, must_exist=True)
            if p in pending:
                tf, original, current = pending[p]
            else:
                tf = read_text_file(p)
                original = current = tf.text
            current = _apply_edit(current, edit.get("line_range"), edit.get("replacements"), edit.get("diff"))
            pending[p] = (tf, original, current)
        except Exception as e:
            raise ValueError(f"edits[{i}] ({edit.get('file')}): {e}. No files were changed.") from e

    results, writes = [], []
    for p, (tf, original, updated) in pending.items():
        item = {"file": str(p), "changed": updated != original,
                "diff": make_unified_diff(original, updated, p.name)}
        if tf.mixed_newlines and updated != original:
            item["note"] = f"Mixed line endings were normalized to {tf.newline!r}."
        results.append(item)
        if updated != original:
            tf.text = updated
            writes.append((p, encode_text(tf)))  # encode everything before the first write
    if dry_run:
        return {"dry_run": True, "files": results}

    backups: list[tuple[Path, bytes]] = []
    try:
        for p, data in writes:
            backups.append((p, p.read_bytes()))
            atomic_write_bytes(p, data)
    except OSError as e:
        for p, data in backups:
            try:
                atomic_write_bytes(p, data)
            except OSError:
                pass
        raise ValueError(f"Write error, changes rolled back: {e}") from e
    return {"files": results}


def _prepare_transfer(source: str, destination: str, overwrite: bool) -> tuple[Path, Path]:
    if is_link(source):
        raise ValueError("The source is a symlink: moving and copying links is not supported.")
    src = resolve_within_allowed(source, must_exist=True)
    dst = resolve_for_write(destination)
    if dst.is_dir():
        dst = resolve_for_write(str(dst / src.name))
    if src == dst:
        wanted = Path(destination).name
        if wanted != src.name and wanted.lower() == src.name.lower():
            # a case-only rename on a case-insensitive FS goes through a temporary name
            tmp = src.with_name(f".{uuid.uuid4().hex[:8]}.rename")
            src.rename(tmp)
            tmp.rename(src.with_name(wanted))
            return src, src.with_name(wanted)
        raise ValueError("Source and destination are the same.")
    if src.is_dir() and is_under(dst, src):
        raise ValueError("Cannot move or copy a folder into itself.")
    if dst.exists():
        if dst.is_dir() or src.is_dir():
            raise ValueError(f"Already exists: {dst}. Folders are not merged or replaced.")
        if not overwrite:
            raise ValueError(f"Already exists: {dst}. Pass overwrite=true to replace the file.")
    dst.parent.mkdir(parents=True, exist_ok=True)
    return src, dst


@mcp.tool(description="Moves/renames a file or folder. Replacing a file requires overwrite=true.")
@safe_tool
def move_path(source: str, destination: str, overwrite: bool = False) -> dict:
    ensure_removable(resolve_within_allowed(source, must_exist=True))
    src, dst = _prepare_transfer(source, destination, overwrite)
    if src.parent == dst.parent and src.name.lower() == dst.name.lower() and dst.exists():
        return {"moved_from": str(src), "stat": stat_safe(dst), "note": "renamed by letter case only"}
    shutil.move(str(src), str(dst))
    return {"moved_from": str(src), "stat": stat_safe(dst)}


@mcp.tool(description="Copies a file or folder. Replacing a file requires overwrite=true.")
@safe_tool
def copy_path(source: str, destination: str, overwrite: bool = False) -> dict:
    src, dst = _prepare_transfer(source, destination, overwrite)
    if src.is_dir():
        skipped: list[str] = []

        def skip_links(folder: str, names: list[str]) -> list[str]:
            links = [n for n in names if is_link(Path(folder) / n)]
            skipped.extend(str(Path(folder) / n) for n in links)
            return links

        shutil.copytree(src, dst, ignore=skip_links)
        if skipped:
            return {"copied_from": str(src), "stat": stat_safe(dst), "skipped_links": skipped[:50]}
    else:
        shutil.copy2(src, dst)
    return {"copied_from": str(src), "stat": stat_safe(dst)}


@mcp.tool(
    description=(
        "File structure without reading the whole file: classes, functions, methods with line numbers "
        "(Python, JS/TS, Dart, Java, Kotlin, C#, Go, Rust, PowerShell, Markdown)."
    )
)
@safe_tool
def outline_file(file: str, name_contains: Optional[str] = None) -> dict:
    p = resolve_within_allowed(file, must_exist=True)
    items, total = outline(p.suffix.lower(), read_text_file(p, 2 * 1024 * 1024).text)
    if name_contains:
        items = [i for i in items if name_contains.lower() in i["text"].lower()]
    return {"file": str(p), "total_lines": total, "items": items[:500], "truncated": len(items) > 500}
