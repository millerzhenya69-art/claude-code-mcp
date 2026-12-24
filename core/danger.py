"""
Detection of destructive PowerShell/cmd commands.

A command is split into parts (at ; | & { } ( ) and line breaks), taking
quotes and comments into account, and the COMMAND NAME of each part is checked,
not just any word in the text. So `Format-Table` and `git log --format` are not blocked,
while `ri`, `Clear-Content`, `cmd /c "del x"`, `[IO.File]::Delete(...)` are caught.

This is a safeguard against accidental agent mistakes, NOT a sandbox: it will not
recognize a deliberately disguised command (variables, script file, python -c).
"""

from __future__ import annotations

import re

_DESTRUCTIVE = {
    "remove-item": "deletion", "ri": "deletion", "rm": "deletion", "del": "deletion",
    "erase": "deletion", "rmdir": "deletion", "rd": "deletion", "unlink": "deletion",
    "clear-content": "file wipe", "clc": "file wipe", "clear-recyclebin": "recycle bin purge",
    "remove-itemproperty": "registry edit", "rp": "registry edit",
    "set-itemproperty": "registry edit", "sp": "registry edit", "new-itemproperty": "registry edit",
    "stop-process": "process termination", "spps": "process termination", "kill": "process termination",
    "taskkill": "process termination", "pkill": "process termination",
    "stop-computer": "shutdown", "restart-computer": "restart", "shutdown": "shutdown",
    "format": "disk formatting", "format-volume": "disk formatting",
    "clear-disk": "disk wipe", "remove-partition": "partition removal", "diskpart": "disk partitioning",
    "icacls": "permission change", "takeown": "ownership change",
    "stop-service": "service stop", "remove-service": "service removal",
}

_SHELLS = {"cmd", "powershell", "pwsh", "bash", "sh", "wsl"}
_SHELL_SWITCHES = {"/c", "/k", "/r", "-c", "-command", "-commandwithargs"}


def _scan(cmd: str) -> list[list[tuple[str, bool]]]:
    """List of segments; a segment is a list of (token, was_quoted)."""
    segments: list[list[tuple[str, bool]]] = [[]]
    word: list[str] = []
    quoted = False
    i, n = 0, len(cmd)

    def end_word() -> None:
        nonlocal quoted
        if word or quoted:
            segments[-1].append(("".join(word), quoted))
        word.clear()
        quoted = False

    def end_segment() -> None:
        end_word()
        if segments[-1]:
            segments.append([])

    while i < n:
        c = cmd[i]
        here = cmd[i:i + 2]
        if here in ("@'", '@"') and cmd[i + 2:i + 3] in ("\n", "\r"):
            close = "\n" + here[1] + "@"
            j = cmd.find(close, i + 2)
            j = n if j < 0 else j
            word.append(cmd[i + 2:j])
            quoted = True
            i = j + len(close)
        elif c in "'\"":
            i += 1
            quoted = True
            while i < n:
                if cmd[i] == c:
                    if cmd[i + 1:i + 2] == c:
                        word.append(c)
                        i += 2
                        continue
                    break
                if c == '"' and cmd[i] == "`" and i + 1 < n:
                    word.append(cmd[i + 1])
                    i += 2
                    continue
                word.append(cmd[i])
                i += 1
            i += 1
        elif c == "`":
            if cmd[i + 1:i + 2] not in ("\n", "\r", ""):
                word.append(cmd[i + 1])
            i += 2
        elif here == "<#":
            j = cmd.find("#>", i + 2)
            i = n if j < 0 else j + 2
        elif c == "#" and not word:
            j = cmd.find("\n", i)
            i = n if j < 0 else j
        elif c in ";|&{}()\n\r":
            end_segment()
            i += 1
        elif c in " \t,":
            end_word()
            i += 1
        else:
            word.append(c)
            i += 1
    end_segment()
    return [s for s in segments if s]


def _name(token: str) -> str:
    base = re.split(r"[\\/]", token.strip())[-1].lower()
    return re.sub(r"\.(exe|com)$", "", base)


def _git_reason(args: list[str]) -> str | None:
    i = 0
    while i < len(args):
        if args[i] in ("-C", "-c"):
            i += 2
        elif args[i].startswith("-"):
            i += 1
        else:
            break
    if i >= len(args):
        return None
    sub, rest = args[i].lower(), args[i + 1:]
    low = [a.lower() for a in rest]
    short = "".join(a[1:] for a in rest if a.startswith("-") and not a.startswith("--"))
    if sub == "push":
        return "git push"
    if sub == "reset" and "--hard" in low:
        return "git reset --hard"
    if sub == "clean" and ("f" in short or "--force" in low):
        return "git clean -f"
    if sub == "branch" and ("D" in short or ("--delete" in low and "--force" in low)):
        return "git branch -D"
    if sub == "stash" and low[:1] in (["drop"], ["clear"]):
        return "git stash drop/clear"
    if sub == "rm":
        return "git rm"
    if sub == "restore" and ("--staged" not in low or "--worktree" in low or "-w" in rest):
        return "git restore (discards changes)"
    if sub == "checkout" and ("--" in rest or "." in rest or "f" in short):
        return "git checkout (discards changes)"
    return None


def _segment_reason(tokens: list[tuple[str, bool]], depth: int) -> str | None:
    # skip the assignment `$x = command`
    while len(tokens) >= 2 and tokens[0][0].startswith("$") and tokens[1][0] in ("=", "+="):
        tokens = tokens[2:]
    if not tokens:
        return None
    head_raw, head_quoted = tokens[0]
    args = [t for t, _ in tokens[1:]]
    head = _name(head_raw)

    # `format = 'json'` is a hashtable key or an assignment, not a command call
    if len(tokens) >= 2 and tokens[1][0] in ("=", "+=") and not head_quoted:
        return None

    # a string at the start of a segment is data unless it is a program path (& "C:\...\x.exe")
    if head_quoted and not re.search(r"\.(exe|com|cmd|bat)$", head_raw, re.IGNORECASE) and " " in head_raw:
        return None

    if head in _DESTRUCTIVE:
        return f"{head}: {_DESTRUCTIVE[head]}"
    low = [a.lower() for a in args]
    if head == "git":
        return _git_reason(args)
    if head == "robocopy" and any(a in ("/mir", "/purge", "/move", "/mov") for a in low):
        return "robocopy /MIR|/PURGE|/MOVE: deletes files in the destination or source"
    if head == "reg" and low[:1] and low[0] in ("add", "delete", "import", "restore"):
        return "reg: registry edit"
    if head == "net" and low[:1] and low[0] in ("user", "localgroup", "stop"):
        return f"net {low[0]}"
    if head == "sc" and low[:1] and low[0] in ("delete", "stop", "config"):
        return f"sc {low[0]}"
    if head in ("invoke-expression", "iex"):
        return _check(" ".join(args), depth + 1)
    if head in ("start-process", "saps", "start"):
        rest = [a for a in args if a.lower() not in ("-filepath", "-argumentlist", "-wait", "-nonewwindow", "-passthru")]
        return _check(" ".join(rest), depth + 1)
    if head in _SHELLS:
        for i, a in enumerate(low):
            if head in ("powershell", "pwsh") and (a.startswith(("-enc", "-ec")) or a == "-e"):
                return "encoded command (-EncodedCommand): contents cannot be checked"
            if a in _SHELL_SWITCHES or (head in ("bash", "sh") and re.fullmatch(r"-[a-z]*c[a-z]*", a)):
                return _check(" ".join(args[i + 1:]), depth + 1)
    if head == "xargs":
        return _check(" ".join(args), depth + 1)
    return None


def _check(cmd: str, depth: int = 0) -> str | None:
    if depth > 4:
        return "commands nested too deeply"
    segments = _scan(cmd)
    for seg in segments:
        reason = _segment_reason(seg, depth)
        if reason:
            return reason
    # .NET calls and redirection: only outside quotes and comments
    bare = " ".join(t for seg in segments for t, q in seg if not q)
    # look for a .Delete( call in the text without strings and here-strings: the scanner treats parentheses as separators
    code = re.sub(r"@(['\"])\r?\n.*?\r?\n\1@", "", cmd, flags=re.DOTALL)
    code = re.sub(r"'[^']*'|\"[^\"]*\"", "''", code)
    if re.search(r"(::|\.)delete(subkeytree)?\s*\(", code, re.IGNORECASE):
        return "deletion via .NET (.Delete)"
    if re.search(r">\s*[A-Za-z]:\\", bare):
        return "output redirection to a file by absolute path"
    # subexpressions inside double quotes are executed: "$(rm x)"
    for inner in re.findall(r"\$\(([^()]*(?:\([^()]*\)[^()]*)*)\)", cmd):
        if inner != cmd:
            reason = _check(inner, depth + 1)
            if reason:
                return reason
    return None


def danger_reason(command: str) -> str | None:
    """None if the command looks safe, otherwise a short reason for blocking it."""
    return _check(command or "")


def require_safe(command: str, danger: bool) -> None:
    if "secrets.json" in command.lower():
        raise ValueError("Commands that access secrets.json (API keys) are forbidden, even with danger=true.")
    if danger:
        return
    reason = danger_reason(command)
    if reason:
        raise ValueError(
            f"Command blocked as destructive ({reason}). If this is intentional, "
            f"repeat the call with danger=true. Command: {command}"
        )
