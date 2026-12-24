"""
Diff utilities for edit_file: unified diff generation (via stdlib difflib,
no need for a custom Myers: difflib.unified_diff is reliable) and applying
a unified diff to text (for the diff= mode of edit_file).
"""

from __future__ import annotations

import difflib
import re


def split_lines(text: str) -> tuple[list[str], bool]:
    ends_with_nl = text.endswith("\n")
    lines = text.split("\n") if text else []
    if ends_with_nl:
        lines.pop()
    return lines, ends_with_nl


def join_lines(lines: list[str], ends_with_nl: bool) -> str:
    return "\n".join(lines) + ("\n" if ends_with_nl else "")


def make_unified_diff(old_text: str, new_text: str, file_label: str = "file") -> str:
    old_lines, _ = split_lines(old_text)
    new_lines, _ = split_lines(new_text)
    diff = difflib.unified_diff(
        old_lines,
        new_lines,
        fromfile=f"a/{file_label}",
        tofile=f"b/{file_label}",
        lineterm="",
    )
    out = "\n".join(diff)
    return (out + "\n") if out else ""


_HUNK_RE = re.compile(r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@")


def apply_unified_diff(original_text: str, diff_text: str) -> str:
    """
    Applies a unified diff (git diff / difflib format) to original_text.
    Ported from applyUnifiedDiff in pc-control index.js, checking the context
    line by line so that it fails loudly on a mismatch instead of silently
    corrupting the file.
    """
    orig_lines, ends_with_nl = split_lines(original_text)
    diff_lines = diff_text.split("\n")
    result_lines: list[str] = []
    orig_idx = 0
    i = 0

    while i < len(diff_lines) and (
        diff_lines[i].startswith("---") or diff_lines[i].startswith("+++")
    ):
        i += 1

    while i < len(diff_lines):
        line = diff_lines[i]
        if not line.startswith("@@"):
            i += 1
            continue
        m = _HUNK_RE.match(line)
        if not m:
            raise ValueError(f"Invalid hunk header: {line}")
        a_start = int(m.group(1))
        # "-N,0" means "insert AFTER line N", otherwise the hunk starts at line N
        keep_until = a_start if m.group(2) == "0" else a_start - 1
        if keep_until > len(orig_lines):
            raise ValueError(f"Hunk refers to line {a_start}, but the file has {len(orig_lines)}")
        while orig_idx < keep_until:
            result_lines.append(orig_lines[orig_idx])
            orig_idx += 1
        i += 1
        while i < len(diff_lines) and not diff_lines[i].startswith("@@"):
            hl = diff_lines[i]
            if hl == "":
                if i == len(diff_lines) - 1:
                    i += 1
                    continue
                hl = " "  # empty context line without the leading space
            tag, text = hl[0], hl[1:]
            if tag == " ":
                if orig_idx >= len(orig_lines) or orig_lines[orig_idx] != text:
                    got = orig_lines[orig_idx] if orig_idx < len(orig_lines) else "<EOF>"
                    raise ValueError(
                        f"Diff context mismatch at line {orig_idx + 1}: "
                        f'file has "{got}", diff has "{text}". '
                        "The file may have changed since the diff was generated; read it again."
                    )
                result_lines.append(text)
                orig_idx += 1
            elif tag == "-":
                if orig_idx >= len(orig_lines) or orig_lines[orig_idx] != text:
                    got = orig_lines[orig_idx] if orig_idx < len(orig_lines) else "<EOF>"
                    raise ValueError(
                        f"Diff removal mismatch at line {orig_idx + 1}: "
                        f'file has "{got}", but the diff says to remove "{text}".'
                    )
                orig_idx += 1
            elif tag == "+":
                result_lines.append(text)
            elif tag == "\\":
                pass  # "\ No newline at end of file" — no-op
            else:
                raise ValueError(f"Unrecognized diff line: {hl!r}")
            i += 1

    while orig_idx < len(orig_lines):
        result_lines.append(orig_lines[orig_idx])
        orig_idx += 1

    return join_lines(result_lines, ends_with_nl)


def _fuzzy_hint(text: str, needle: str, max_hints: int = 3) -> str:
    """
    When old_str is not found exactly, look for the most similar lines in the
    file (by the first line of old_str), so that the error message immediately
    shows where they differ (spaces/indentation/hidden characters)
    instead of forcing a blind re-read of the whole file.
    The recommended way to edit is now line_range (see edit_file);
    this function is a fallback for the replacements mode.
    """
    needle_first_line = needle.split("\n", 1)[0].strip()
    if not needle_first_line:
        return ""
    lines, _ = split_lines(text)
    stripped_lines = [l.strip() for l in lines]
    close = difflib.get_close_matches(needle_first_line, stripped_lines, n=max_hints, cutoff=0.6)
    if not close:
        return ""
    hints = []
    for c in close:
        for i, l in enumerate(stripped_lines):
            if l == c:
                hints.append(f"  line {i + 1}: {lines[i]!r}")
                break
    return "Similar lines in the file (possibly what you meant):\n" + "\n".join(hints)


def apply_line_range(original_text: str, start_line: int, end_line: int, new_text: str) -> str:
    """
    Replaces lines [start_line, end_line] (1-indexed, inclusive) with new_text.
    The main editing mode that does not require an exact text match. It works
    together with read_file(with_line_numbers=True): see the line numbers,
    specify the range and get the edit, just like editing by hand in an IDE.
    end_line == start_line - 1 inserts new_text BEFORE start_line without removing
    any lines (pure insertion). An empty new_text deletes the lines.
    """
    lines, ends_with_nl = split_lines(original_text)
    total = len(lines)

    if start_line < 1:
        raise ValueError(f"start_line must be >= 1, got {start_line}")
    is_pure_insert = end_line == start_line - 1
    if not is_pure_insert and (end_line < start_line or end_line > total):
        raise ValueError(
            f"line_range out of bounds: the file has {total} line(s), requested {start_line}-{end_line}. "
            "Read the file again (read_file with_line_numbers=true) to see the current range."
        )
    if start_line > total + 1:
        raise ValueError(f"start_line={start_line} is beyond the end of the file ({total} lines)")

    new_text = new_text.replace("\r\n", "\n")
    # a trailing "\n" ends the last line; it is not an extra empty line;
    # an empty new_text means deletion, while "\n" is one empty line
    if new_text.endswith("\n"):
        new_text = new_text[:-1]
        new_lines = new_text.split("\n")
    else:
        new_lines = new_text.split("\n") if new_text != "" else []
    if is_pure_insert:
        updated_lines = lines[: start_line - 1] + new_lines + lines[start_line - 1 :]
    else:
        updated_lines = lines[: start_line - 1] + new_lines + lines[end_line:]
    return join_lines(updated_lines, ends_with_nl)


def apply_replacements(original_text: str, replacements: list[dict]) -> str:
    """
    Applies a list of {old_str, new_str}. Each old_str must occur exactly
    once in the CURRENT state of the text (as in pc-control); otherwise
    fail loudly without applying anything partially.
    """
    updated = original_text
    for idx, rep in enumerate(replacements):
        old_str = rep.get("old_str")
        new_str = rep.get("new_str", "")
        if not isinstance(old_str, str):
            raise ValueError(f"replacements[{idx}].old_str must be a string")
        if not isinstance(new_str, str):
            raise ValueError(f"replacements[{idx}].new_str must be a string")
        old_str = old_str.replace("\r\n", "\n")
        new_str = new_str.replace("\r\n", "\n")
        if old_str == "":
            raise ValueError(f"replacements[{idx}].old_str must not be empty")
        count = updated.count(old_str)
        if count == 0:
            hint = _fuzzy_hint(updated, old_str)
            raise ValueError(
                f"replacements[{idx}].old_str was not found in the file. No changes applied. "
                + (f"\n{hint}\n" if hint else "")
                + "Tip: for an in-place edit, edit_file(line_range=...) after read_file(with_line_numbers=true) is easier."
            )
        if rep.get("replace_all"):
            updated = updated.replace(old_str, new_str)
            continue
        if count > 1:
            raise ValueError(
                f"replacements[{idx}].old_str occurs {count} times; it must occur "
                "exactly once. Extend old_str with more context or pass replace_all=true. "
                "No changes applied."
            )
        match_idx = updated.index(old_str)
        updated = updated[:match_idx] + new_str + updated[match_idx + len(old_str):]
    return updated
