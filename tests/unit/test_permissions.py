"""Permissions (rework/permissions.py): named tool bundles held by roles, a
gate that shows and allows only what a run holds, and who decides a grant."""

from __future__ import annotations

from typing import Any

from rework.kernel.llm.types import ToolSpec
from rework.permissions import (
    PermissionGate,
    can_use,
    held,
    mode_of,
    tools_for,
    who_decides,
)


class Inner:
    def __init__(self, names: list[str]) -> None:
        self.calls: list[str] = []
        self.names = names

    async def execute(self, name: str, args: dict[str, Any]) -> str:
        self.calls.append(name)
        return f"ran {name}"

    def specs(self, allowed: set[str] | None = None) -> list[ToolSpec]:
        return [
            ToolSpec(name=n, description=n, input_schema={"type": "object"}) for n in self.names
        ]


ALL = [
    "read_file",
    "list_dir",
    "search_code",
    "edit_file",
    "write_file",
    "run_command",
    "web_search",
    "fetch_url",
    "library_search",
    "library_read",
    "library_contribute",
    "ask_orchestrator",
    "file_complaint",
    "repo_tree",
]


def test_defaults_per_role_and_project_override() -> None:
    assert held("coder") >= {"read", "write", "web", "library-write"}
    assert held("surveyor") == {"read", "library-write"}
    assert held("unknown-role") == {"read"}
    settings = {"permissions": {"coder": ["read"]}}
    assert held("coder", (), settings) == {"read"}, "a project override REPLACES the default"
    assert held("coder", ["web", "ship", "bogus"], settings) == {"read", "web"}, (
        "grants add; ship and unknown names never do"
    )


async def test_the_gate_shows_and_allows_only_what_the_run_holds() -> None:
    inner = Inner(ALL)
    gate = PermissionGate(inner, {"read"})
    shown = {s.name for s in gate.specs()}
    assert {
        "read_file",
        "search_code",
        "library_read",
        "ask_orchestrator",
        "file_complaint",
    } <= shown
    assert not shown & {"edit_file", "run_command", "web_search", "library_contribute"}
    assert "repo_tree" in shown, "a role's own tool no permission names stays"
    refused = await gate.execute("run_command", {"command": "rm -rf /"})
    assert "needs the `write` permission" in refused and "ask_orchestrator" in refused
    assert inner.calls == [], "a refused call never reaches the executor"
    assert await gate.execute("read_file", {"path": "x"}) == "ran read_file"


def test_library_items_are_gated_by_what_they_require() -> None:
    assert can_use([], {"read"})
    assert not can_use([], set()), "even an open item needs read"
    assert can_use(["tool:l-1"], {"read", "tool:l-1"})
    assert not can_use(["tool:l-1"], {"read", "write"})
    assert tools_for({"read"}) >= {"read_file", "ask_orchestrator"}


def test_who_decides_a_grant_by_mode() -> None:
    orch = {"read", "write", "web", "library-write"}
    assert who_decides("write", granter_holds=orch, mode="manual") == "owner"
    assert who_decides("write", granter_holds=orch, mode="auto") == "grant"
    assert who_decides("tool:l-1", granter_holds=orch, mode="auto") == "grant"
    assert who_decides("tool:l-1", granter_holds=orch, mode="auto", external_tool=True) == "owner"
    assert who_decides("write", granter_holds={"read"}, mode="auto") == "owner", (
        "the orchestrator cannot grant what it does not hold"
    )
    assert who_decides("write", granter_holds=set(), mode="bypass") == "grant"
    assert who_decides("ship", granter_holds=orch, mode="bypass") == "never"
    assert who_decides("root", granter_holds=orch, mode="bypass") == "never"
    assert mode_of({}) == "auto", "owner decision: no setting means auto"
    assert mode_of({"permission_mode": "MANUAL"}) == "manual"
    assert mode_of({"permission_mode": "yolo"}) == "auto"


async def test_a_grant_to_a_live_run_takes_effect_on_its_next_turn(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Found live (rewvis, m-93f759b722e3, manual mode): a coder holding only
    `read` asked for `write`, the owner approved, and the RUNNING coder kept its
    read-only tools because grants applied only at the next start; the
    orchestrator then went through 4 more coders. The gate now re-reads the run
    row, so the next turn already has the new tools."""
    from rework.kernel.state.records import Mission, Run
    from rework.kernel.state.sqlite import open_sqlite

    store = await open_sqlite(str(tmp_path / "s.sqlite3"))
    try:
        await store.create_mission(Mission(id="m", objective="x"))
        run = await store.create_run(
            Run(id="m:code:coder:1", mission_id="m", role="coder", step="code")
        )
        gate = PermissionGate(Inner(ALL), {"read"}, store=store, run_id=run.id)
        assert "edit_file" not in {s.name for s in gate.specs()}
        assert await gate.refresh() is False, "nothing granted yet"
        await store.update_run(run.id, context={"grants": ["write", "ship"]})
        assert await gate.refresh() is True
        assert "write" in gate.permissions and "ship" not in gate.permissions
        assert "edit_file" in {s.name for s in gate.specs()}
        assert await gate.execute("edit_file", {}) == "ran edit_file"
    finally:
        await store.aclose()
