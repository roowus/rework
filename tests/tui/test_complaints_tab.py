"""The Complaints tab (ADR 0025): one row per problem, loudest first; the
owner reads the evidence and resolves, won't-fixes or launches the fix."""

from __future__ import annotations

from pathlib import Path

import pytest

from rework.kernel.state.records import Complaint, ComplaintKind, ComplaintStatus
from rework.kernel.state.sqlite import open_sqlite
from rework.tui.app import ReworkApp
from rework.tui.widgets.base import Btn, RowList

SIZE = (150, 45)


@pytest.fixture
async def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db = tmp_path / "state.sqlite3"
    monkeypatch.setenv("REWORK_DB", str(db))
    monkeypatch.delenv("REWORK_DAEMON_URL", raising=False)
    monkeypatch.setenv("REWORK_TUI_SETTINGS", str(tmp_path / "tui.json"))
    store = await open_sqlite(str(db))
    try:
        loud = Complaint(
            id="c-loud",
            kind=ComplaintKind.TOOL_MISSING,
            summary="No edit tool",
            detail="coders rewrite files with printf",
            evidence=["e1"],
            created_at=1,
        )
        await store.file_complaint(loud)
        for i in range(3):
            await store.add_complaint_report("c-loud", [f"report {i}"])
        await store.file_complaint(
            Complaint(
                id="c-quiet",
                kind=ComplaintKind.PROMPT_ISSUE,
                summary="Auditor prompt too long",
                created_at=2,
            )
        )
        await store.file_complaint(
            Complaint(
                id="c-dup",
                kind=ComplaintKind.TOOL_MISSING,
                summary="no editor",
                duplicate_of="c-loud",
                status=ComplaintStatus.RESOLVED,
                created_at=3,
            )
        )
        await store.file_complaint(
            Complaint(
                id="c-done",
                kind=ComplaintKind.BUG_VERIFIED,
                summary="red-green prose",
                resolution="#130",
                status=ComplaintStatus.RESOLVED,
                created_at=4,
            )
        )
    finally:
        await store.aclose()
    return db


async def test_the_tab_lists_problems_loudest_first_and_resolves_one(env: Path) -> None:
    app = ReworkApp(poll_seconds=0.5)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause(0.8)
        await pilot.press("alt+6")
        await pilot.pause(1.0)
        assert app.active_tab == "complaints"
        rows = app.query_one("#cmp-list", RowList)
        keys = [row.key for row in rows.query("Row")]  # type: ignore[attr-defined]
        assert keys == ["c-loud", "c-quiet"], "open only, duplicate folded, loudest first"
        assert "×4" in str(next(iter(rows.query("Row"))).render())

        rows.activate("c-loud", via_mouse=True)
        await pilot.pause(0.3)
        md = str(app.query_one("#cmp-md").source)  # type: ignore[attr-defined]
        assert "coders rewrite files with printf" in md and "report 2" in md

        resolve = next(b for b in app.query(Btn) if b.action == "resolve")
        await pilot.click(resolve)
        await pilot.pause(0.3)
        from textual.widgets import Input

        app.screen.query_one(Input).value = "edit_file landed in #132"
        await pilot.press("ctrl+s")
        await pilot.pause(1.0)

    store = await open_sqlite(str(env))
    try:
        row = await store.get_complaint("c-loud")
        assert row is not None and row.status == ComplaintStatus.RESOLVED
        assert row.resolution == "edit_file landed in #132" and row.reports == 4
    finally:
        await store.aclose()


async def test_the_resolved_filter_shows_what_was_closed(env: Path) -> None:
    app = ReworkApp(poll_seconds=0.5)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause(0.8)
        await pilot.press("alt+6")
        await pilot.pause(1.0)
        from rework.tui.widgets.base import Chip

        chip = next(c for c in app.query_one("#cmp-status").query(Chip) if c.value == "resolved")
        await pilot.click(chip)
        await pilot.pause(0.5)
        keys = [r.key for r in app.query_one("#cmp-list", RowList).query("Row")]  # type: ignore[attr-defined]
        assert keys == ["c-done"], "the duplicate is never listed on its own"
