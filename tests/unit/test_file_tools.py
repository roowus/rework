"""The file tools every role shares (nodes/file_tools.py), through the real
LocalExecutor. Each regression is named after the complaint it answers."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from rework.nodes.file_tools import OUTPUT_MAX_CHARS, READ_MAX_LINES, cap_output
from rework.nodes.tools import LocalExecutor


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    (tmp_path / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n\n\ndef sub(a, b):\n    return a - b\n"
    )
    (tmp_path / "big.py").write_text("".join(f"line {n}\n" for n in range(1, 1201)))
    return tmp_path


async def test_reads_are_numbered_and_page_with_an_offset(ws: Path) -> None:
    """c-6be53e1db919 / c-b42bb4f748ef: big reads were silently elided and re-read
    until the round budget ran out. Now: numbered pages, the next offset named."""
    ex = LocalExecutor(ws)
    first = await ex.execute("read_file", {"path": "big.py"})
    assert first.startswith("1\tline 1\n")
    assert f"[lines 1-{READ_MAX_LINES} of 1200; more below: read_file with offset=" in first
    page = await ex.execute("read_file", {"path": "big.py", "offset": 1101, "limit": 50})
    assert page.startswith("1101\tline 1101") and "1150\tline 1150" in page
    assert "offset=1151" in page
    last = await ex.execute("read_file", {"path": "big.py", "offset": 1190})
    assert "1200\tline 1200" in last and "end of file" in last
    small = await ex.execute("read_file", {"path": "calc.py"})
    assert "[lines" not in small, "a small file comes back whole with no note"


async def test_reads_refuse_binary_and_directories_with_a_reason(ws: Path) -> None:
    (ws / "blob.bin").write_bytes(b"\x00\x01\x02" * 100)
    ex = LocalExecutor(ws)
    assert "looks binary" in await ex.execute("read_file", {"path": "blob.bin"})
    assert "use list_dir" in await ex.execute("read_file", {"path": "."})


async def test_edit_replaces_exact_text_once_and_shows_the_result(ws: Path) -> None:
    ex = LocalExecutor(ws)
    out = await ex.execute(
        "edit_file",
        {
            "path": "calc.py",
            "old": "def add(a, b):\n    return a - b",
            "new": "def add(a, b):\n    return a + b",
        },
    )
    assert out.startswith("edited calc.py (1 replacement)") and "2\t    return a + b" in out
    text = (ws / "calc.py").read_text()
    assert "return a + b" in text and text.count("return a - b") == 1, "sub() untouched"


async def test_an_ambiguous_edit_names_every_match_and_changes_nothing(ws: Path) -> None:
    ex = LocalExecutor(ws)
    before = (ws / "calc.py").read_text()
    out = await ex.execute("edit_file", {"path": "calc.py", "old": "return a - b", "new": "x"})
    assert "appears 2 times" in out and "lines 2, 6" in out
    assert (ws / "calc.py").read_text() == before
    out = await ex.execute(
        "edit_file",
        {"path": "calc.py", "old": "return a - b", "new": "return 0", "replace_all": True},
    )
    assert "2 replacements" in out and (ws / "calc.py").read_text().count("return 0") == 2


async def test_a_missed_edit_shows_the_closest_lines(ws: Path) -> None:
    ex = LocalExecutor(ws)
    out = await ex.execute(
        "edit_file", {"path": "calc.py", "old": "def add(a,b):", "new": "def add(x, y):"}
    )
    assert out.startswith("error: `old` was not found") and "1\tdef add(a, b):" in out


async def test_write_creates_files_and_dirs_inside_the_jail_only(ws: Path) -> None:
    ex = LocalExecutor(ws)
    out = await ex.execute("write_file", {"path": "pkg/new.py", "content": "x = 1\ny = 2\n"})
    assert (
        out == "created new.py (2 lines)"
        and (ws / "pkg" / "new.py").read_text() == "x = 1\ny = 2\n"
    )
    escaped = await ex.execute("write_file", {"path": "../outside.py", "content": "x"})
    assert escaped.startswith("error:") and not (ws.parent / "outside.py").exists()
    escaped = await ex.execute("edit_file", {"path": "/etc/hosts", "old": "localhost", "new": "x"})
    assert escaped.startswith("error:")


async def test_command_output_is_never_cut_silently(ws: Path) -> None:
    """c-9b2dadcc4209: run_command output was silently elided. Now the head and
    the tail are kept, and the cut says how much and how to see it."""
    ex = LocalExecutor(ws)
    out = await ex.execute(
        "run_command", {"command": "python3 -c \"print('A' * 30000); print('THE END')\""}
    )
    assert "chars cut from the middle" in out and "re-run with a narrower command" in out
    assert out.rstrip().endswith("THE END"), "the tail (where errors are) survives"
    short = "x" * (OUTPUT_MAX_CHARS - 10)
    assert cap_output(short) == short


async def test_a_timeout_keeps_its_partial_output_with_a_note(ws: Path) -> None:
    ex = LocalExecutor(ws)
    out = await ex.execute(
        "run_command", {"command": "echo started; sleep 30", "timeout_seconds": 1}
    )
    assert out.startswith("(timeout after 1s") and "started" in out


async def test_long_listings_say_what_they_left_out(ws: Path) -> None:
    many = ws / "many"
    many.mkdir()
    for n in range(520):
        (many / f"f{n:03}").write_text("")
    out = await LocalExecutor(ws).execute("list_dir", {"path": "many"})
    assert "[20 more entries not shown" in out


@pytest.mark.skipif(shutil.which("rg") is None and shutil.which("grep") is None, reason="no rg")
async def test_every_role_can_search_code(ws: Path) -> None:
    out = await LocalExecutor(ws).execute("search_code", {"pattern": "return a - b"})
    assert "calc.py:2:" in out and "calc.py:6:" in out


async def test_an_unknown_tool_says_so(ws: Path) -> None:
    out = await LocalExecutor(ws).execute("frobnicate", {})
    assert out == "error: unknown tool 'frobnicate'"
