"""
Lossless reading and writing of text files.

Path.read_text/write_text are not used here: they silently translate line
endings (on Windows LF became CRLF) and, with errors="replace", irreversibly
corrupt non-UTF-8 files. Everything here goes through bytes: encoding, BOM and
line ending style are remembered on read and restored on write.
"""

from __future__ import annotations

import codecs
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

MAX_EDIT_BYTES = 20 * 1024 * 1024

_BOMS = (
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)


@dataclass
class TextFile:
    text: str               # line endings normalized to "\n"
    encoding: str = "utf-8"
    bom: bytes = b""
    newline: str = "\n"
    mixed_newlines: bool = False
    lossy: bool = False     # there are broken bytes: readable, but must not be written back


def detect_encoding(data: bytes, complete: bool = True) -> tuple[str, bytes]:
    """(encoding, bom). complete=False means data is only the beginning of the file."""
    for bom, enc in _BOMS:
        if data.startswith(bom):
            return enc, bom
    if b"\x00" in data:
        raise ValueError("The file looks binary (contains null bytes); it is not processed as text.")
    try:
        codecs.getincrementaldecoder("utf-8")().decode(data, final=complete)
        return "utf-8", b""
    except UnicodeDecodeError:
        pass
    # mostly UTF-8 with a few broken bytes: treating it as cp1251 would mean
    # writing Cyrillic in a different encoding into the middle of UTF-8
    loose = data.decode("utf-8", errors="replace")
    bad = loose.count("\ufffd")
    if sum(c > "\x7f" for c in loose) - bad > bad:
        return "utf-8-mixed", b""
    try:
        data.decode("cp1251")
        return "cp1251", b""
    except UnicodeDecodeError as e:
        raise ValueError("Could not detect the encoding (not UTF-8, UTF-16 or cp1251).") from e


def decode_bytes(data: bytes) -> TextFile:
    encoding, bom = detect_encoding(data)
    lossy = encoding == "utf-8-mixed"
    encoding = encoding.removesuffix("-mixed")
    raw = data[len(bom):].decode(encoding, errors="replace" if lossy else "strict")
    crlf = raw.count("\r\n")
    lf = raw.count("\n") - crlf
    cr = raw.count("\r") - crlf
    if not crlf and not lf and cr:
        return TextFile(raw.replace("\r", "\n"), encoding, bom, "\r", lossy=lossy)
    newline = "\r\n" if crlf > lf else "\n"
    # lone "\r" inside lines is left alone: it is content, not a line break
    return TextFile(raw.replace("\r\n", "\n"), encoding, bom, newline, bool(crlf and lf), lossy)


def sniff_format(path: Path) -> TextFile:
    """Encoding, BOM and line endings of a large file from its first 64 KB (text is empty)."""
    with path.open("rb") as fh:
        head = fh.read(65536)
    encoding, bom = detect_encoding(head, complete=False)
    encoding = encoding.removesuffix("-mixed")
    raw = codecs.getincrementaldecoder(encoding)(errors="replace").decode(head[len(bom):])
    crlf = raw.count("\r\n")
    lf = raw.count("\n") - crlf
    newline = "\r\n" if crlf > lf else "\n"
    if not crlf and not lf and "\r" in raw:
        newline = "\r"
    return TextFile("", encoding, bom, newline)


def read_text_file(path: Path, max_bytes: int = MAX_EDIT_BYTES) -> TextFile:
    size = path.stat().st_size
    if size > max_bytes:
        raise ValueError(f"File is too large for this operation: {size} bytes (limit {max_bytes}).")
    tf = decode_bytes(path.read_bytes())
    if tf.lossy:
        raise ValueError(
            "The UTF-8 file contains broken bytes (mixed encodings); a targeted edit would corrupt them. "
            "Nothing was changed. If that is acceptable, rewrite the whole file with write_file."
        )
    return tf


def normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n")


def encode_text(tf: TextFile) -> bytes:
    text = tf.text if tf.newline == "\n" else tf.text.replace("\n", tf.newline)
    try:
        body = text.encode(tf.encoding)
    except UnicodeEncodeError as e:
        bad = text[e.start:e.end]
        raise ValueError(
            f"Character {bad!r} cannot be written in the file's encoding {tf.encoding}. Nothing was written. "
            "Replace the character or rewrite the file with write_file(encoding='utf-8')."
        ) from e
    return tf.bom + body


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Writes to a temporary file alongside and replaces the original in one operation."""
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if path.exists():
            shutil.copymode(path, tmp)
        else:
            mask = os.umask(0)
            os.umask(mask)
            os.chmod(tmp, 0o666 & ~mask)
        try:
            os.replace(tmp, path)
        except PermissionError:
            # Windows: the file is open without permission to replace it, so write directly
            path.write_bytes(data)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass  # do not mask the original error


def write_text_file(path: Path, tf: TextFile) -> None:
    atomic_write_bytes(path, encode_text(tf))
