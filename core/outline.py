"""
Brief structure of a source file: declarations with line numbers. Python is
parsed precisely with ast; other languages use per-line regular expressions
(approximate: a guide for reading by range, not a full parser).
"""

from __future__ import annotations

import ast
import re

_NOT_CALLS = r"(?!(?:if|for|while|switch|catch|return|else|new|await|throw|do|try)\b)"
_MODIFIERS = r"(?:(?:export|default|public|private|protected|internal|static|final|abstract|async|override|open|sealed|data|suspend|pub(?:\([\w:]+\))?|unsafe|external|const)\s+)*"
_TYPES = re.compile(r"^\s*" + _MODIFIERS + r"(class|interface|enum|mixin|extension|struct|trait|impl|record|object|type)\b[\s<]+\w")
_C_STYLE = [
    _TYPES,
    re.compile(r"^\s*" + _MODIFIERS + r"(?:function\*?|fn|fun|func)\b[\s<(]"),
    re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+\w+\s*(?::[^=]+)?=\s*(?:async\s+)?(?:function\b|\([^)]*\)\s*(?::[^=]+)?=>|\w+\s*=>)"),
    # methods: "[type] name(...) {" or "=>"
    re.compile(r"^\s+" + _NOT_CALLS + _MODIFIERS + _NOT_CALLS + r"(?:[\w<>\[\],.?]+\s+)?(?:get\s+|set\s+)?" + _NOT_CALLS + r"\w+\s*\([^;]*\)\s*(?::\s*[\w<>\[\]| ,.]+)?\s*(?:async\*?\s*)?(?:\{|=>)\s*$"),
]
_RULES = {
    ".ps1": [re.compile(r"^\s*(function|filter|class)\s+[\w-]+", re.IGNORECASE)],
    ".psm1": [re.compile(r"^\s*(function|filter|class)\s+[\w-]+", re.IGNORECASE)],
    ".md": [re.compile(r"^#{1,6}\s+\S")],
}
for _ext in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".dart", ".java", ".kt", ".kts", ".cs", ".go", ".rs", ".swift"):
    _RULES[_ext] = _C_STYLE


def _python(text: str) -> list[dict]:
    items: list[dict] = []

    def walk(node: ast.AST, depth: int) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                if isinstance(child, ast.ClassDef):
                    label = f"class {child.name}"
                else:
                    prefix = "async def" if isinstance(child, ast.AsyncFunctionDef) else "def"
                    label = f"{prefix} {child.name}({ast.unparse(child.args)})"
                items.append({"line": child.lineno, "end_line": child.end_lineno, "text": "  " * depth + label[:200]})
                walk(child, depth + 1)
            else:
                walk(child, depth)

    walk(ast.parse(text), 0)
    return items


def outline(suffix: str, text: str) -> tuple[list[dict], int]:
    lines = text.split("\n")
    total = len(lines) - 1 if text.endswith("\n") else len(lines)
    if suffix in (".py", ".pyi", ".pyw"):
        try:
            return _python(text), total
        except SyntaxError as e:
            raise ValueError(f"Syntax error in the Python file, line {e.lineno}: {e.msg}") from e
    rules = _RULES.get(suffix)
    if not rules:
        raise ValueError(f"Outline is not supported for extension {suffix or '(none)'}.")
    items, in_fence = [], False
    for n, line in enumerate(lines, 1):
        if suffix == ".md" and line.lstrip().startswith("```"):
            in_fence = not in_fence
        if not in_fence and any(rx.match(line) for rx in rules):
            items.append({"line": n, "text": line.rstrip()[:200]})
    return items, total
