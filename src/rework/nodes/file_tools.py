"""The file tools every role shares: read ranges, exact edits, new files, and the
ONE rule for cutting long output.

Found live in four complaints (rewvis, 2026-11): `read_file` kept 2000 lines
and `run_command` silently cut the middle of anything past 8000 characters,
so coders re-read the same file again and again and spent whole round budgets
before making an edit; and with no edit tool, coders rewrote files with
printf and heredocs. The rules here:

- nothing is ever cut silently: every cut says what was cut and how to get the
  rest (an offset to read from, or a narrower command);
- reads have line numbers, and can start anywhere (offset/limit), so a big
  file is read in pages instead of re-read whole;
- an edit replaces EXACT text that must appear exactly once (or every time,
  when asked), and a miss shows the closest lines instead of failing blind.

Pure functions over paths already jailed by the caller (nodes.tools.jail_path).
"""

from __future__ import annotations

import difflib
from pathlib import Path
from typing import Any

from rework.kernel.llm.types import ToolSpec

# a read returns at most this many lines, and at most this many characters
READ_MAX_LINES = 400
READ_MAX_CHARS = 40_000
LINE_MAX_CHARS = 2_000  # one absurdly long line (minified JS) cannot fill the window
# command output kept in full up to this; past it, head and tail with a note
OUTPUT_MAX_CHARS = 16_000
LIST_MAX_ENTRIES = 500

FILE_TOOL_SPECS: list[ToolSpec] = [
    ToolSpec(
        name="read_file",
        description=(
            "Read a text file in your workspace, with line numbers. Big files come back"
            " a page at a time: the reply says which lines you got and the offset to read"
            " on from. Args: {path, offset? (first line, 1-based), limit? (lines)}"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "offset": {"type": "integer", "description": "first line to read (1-based)"},
                "limit": {"type": "integer", "description": f"lines (max {READ_MAX_LINES})"},
            },
            "required": ["path"],
        },
    ),
    ToolSpec(
        name="list_dir",
        description="List a directory in your workspace. Args: {path}",
        input_schema={
            "type": "object",
            "properties": {"path": {"type": "string", "default": "."}},
        },
    ),
    ToolSpec(
        name="edit_file",
        description=(
            "Replace EXACT text in a file. `old` must match the file byte for byte"
            " (whitespace included) and appear exactly once, unless replace_all is true."
            " Read the lines first. Prefer this to rewriting a file with the shell."
            " Args: {path, old, new, replace_all?}"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old": {"type": "string", "description": "the exact text to replace"},
                "new": {"type": "string", "description": "the replacement"},
                "replace_all": {"type": "boolean", "default": False},
            },
            "required": ["path", "old", "new"],
        },
    ),
    ToolSpec(
        name="write_file",
        description=(
            "Create a file, or replace a whole file, with `content`. For changes to an"
            " existing file use edit_file. Args: {path, content}"
        ),
        input_schema={
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
    ),
]

# one search_code for every role: read-only roles answer it in nodes/readonly,
# writing roles through nodes/tools.search_code (same argv, same line cap)
SEARCH_SPEC = ToolSpec(
    name="search_code",
    description=(
        "Search file contents in the workspace (ripgrep, or grep when rg is not"
        " installed). Returns path:line:text. Read-only. Args: {pattern, path?,"
        " glob?, fixed?, max_results?}"
    ),
    input_schema={
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "text or regex to find"},
            "path": {"type": "string", "description": "relative file or directory"},
            "glob": {
                "type": "string",
                "description": "file-name pattern, e.g. *.py (no ** ! {} or /)",
            },
            "fixed": {"type": "boolean", "description": "literal text, not a regex"},
            "max_results": {"type": "integer", "description": "max lines returned"},
        },
        "required": ["pattern"],
    },
)


# the tools answered on the host, by these functions, for every executor
FILE_TOOLS = frozenset(spec.name for spec in FILE_TOOL_SPECS)
WRITE_TOOLS = frozenset({"edit_file", "write_file"})


def _int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value) if value is not None else default
    except (TypeError, ValueError):
        raise ValueError(f"expected an integer, got {value!r}") from None
    return max(low, min(high, number))


def read_text_file(path: Path) -> str:
    if path.is_dir():
        raise ValueError(f"{path.name} is a directory: use list_dir")
    data = path.read_bytes()
    if b"\0" in data[:8192]:
        raise ValueError(f"{path.name} looks binary ({len(data)} bytes): not shown")
    return data.decode("utf-8", errors="replace")


def read_numbered(path: Path, offset: Any = None, limit: Any = None) -> str:
    """Lines [offset, offset+limit) with `N\\t` prefixes. Cut by lines or by
    characters, whichever comes first, and the reply always names the next
    offset when there is more."""
    lines = read_text_file(path).splitlines()
    total = len(lines)
    if total == 0:
        return "(empty file)"
    start = _int(offset, 1, 1, max(total, 1))
    count = _int(limit, READ_MAX_LINES, 1, READ_MAX_LINES)
    out: list[str] = []
    used = 0
    end = start - 1
    for number in range(start, min(total, start + count - 1) + 1):
        line = lines[number - 1]
        if len(line) > LINE_MAX_CHARS:
            line = (
                line[:LINE_MAX_CHARS] + f" … [{len(line) - LINE_MAX_CHARS} chars of this line cut]"
            )
        rendered = f"{number}\t{line}"
        if out and used + len(rendered) > READ_MAX_CHARS:
            break
        out.append(rendered)
        used += len(rendered) + 1
        end = number
    note = ""
    if end < total:
        note = f"\n[lines {start}-{end} of {total}; more below: read_file with offset={end + 1}]"
    elif start > 1:
        note = f"\n[lines {start}-{end} of {total}: end of file]"
    return "\n".join(out) + note


def list_entries(path: Path) -> str:
    entries = sorted(path.iterdir())
    rendered = []
    for entry in entries[:LIST_MAX_ENTRIES]:
        kind = "d" if entry.is_dir() else "f"
        size = entry.stat().st_size if entry.is_file() else ""
        rendered.append(f"{kind} {entry.name} {size}".rstrip())
    if len(entries) > LIST_MAX_ENTRIES:
        rendered.append(
            f"[{len(entries) - LIST_MAX_ENTRIES} more entries not shown; list a"
            " subdirectory or use search_code]"
        )
    return "\n".join(rendered) or "(empty)"


def _line_of(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


def _snippet(text: str, first_line: int, last_line: int, around: int = 3) -> str:
    lines = text.splitlines()
    lo = max(1, first_line - around)
    hi = min(len(lines), last_line + around)
    return "\n".join(f"{n}\t{lines[n - 1]}" for n in range(lo, hi + 1))


def _closest(text: str, old: str) -> str:
    """The file lines most like the first line of `old`, for a missed edit."""
    target = next((line for line in old.splitlines() if line.strip()), old).strip()
    lines = text.splitlines()
    scored = sorted(
        (
            (difflib.SequenceMatcher(None, target, line.strip()).ratio(), n)
            for n, line in enumerate(lines, 1)
            if line.strip()
        ),
        reverse=True,
    )[:3]
    if not scored or scored[0][0] < 0.5:
        return "nothing in the file looks like it"
    return "closest lines:\n" + "\n".join(f"{n}\t{lines[n - 1]}" for _ratio, n in scored)


def edit(path: Path, old: str, new: str, replace_all: bool = False) -> str:
    if not old:
        raise ValueError("old is empty: to create a file use write_file")
    if old == new:
        raise ValueError("old and new are the same: nothing to change")
    text = read_text_file(path)
    count = text.count(old)
    if count == 0:
        return f"error: `old` was not found in {path.name}; {_closest(text, old)}"
    if count > 1 and not replace_all:
        lines = []
        start = 0
        while (index := text.find(old, start)) != -1:
            lines.append(str(_line_of(text, index)))
            start = index + len(old)
        return (
            f"error: `old` appears {count} times in {path.name} (lines {', '.join(lines)}):"
            " add surrounding lines to make it unique, or pass replace_all=true"
        )
    first = _line_of(text, text.find(old))
    updated = text.replace(old, new) if replace_all else text.replace(old, new, 1)
    path.write_text(updated, encoding="utf-8")
    last = first + new.count("\n")
    what = f"{count} replacements" if replace_all and count > 1 else "1 replacement"
    return f"edited {path.name} ({what}); now:\n" + _snippet(updated, first, last)


def write(path: Path, content: str) -> str:
    existed = path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    lines = content.count("\n") + (0 if content.endswith("\n") or not content else 1)
    return f"{'replaced' if existed else 'created'} {path.name} ({lines} lines)"


def cap_output(text: str, *, limit: int = OUTPUT_MAX_CHARS) -> str:
    """Keep command output whole up to `limit`; past it, the head and the tail
    with an explicit note (the tail carries the error, the head the context)."""
    if len(text) <= limit:
        return text
    half = limit // 2
    cut = len(text) - 2 * half
    return (
        f"{text[:half]}\n[... {cut} chars cut from the middle of {len(text)}; re-run with"
        " a narrower command (grep, head, tail, sed -n 'A,Bp') to see them ...]\n"
        f"{text[-half:]}"
    )
