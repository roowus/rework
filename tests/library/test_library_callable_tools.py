"""Callable Library tools and admission through the Gates tab (owner decision
2026-11-30): an agent contributes a real tool, can use it in its own run at
once, others wait for the owner's library gate, approval sets who may use it,
and a call runs inside the CALLER's sandbox."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from rework.kernel.events.bus import InProcessEventBus
from rework.kernel.gates import GateManager
from rework.kernel.state.records import GateKind, Mission
from rework.kernel.state.sqlite import open_sqlite
from rework.library.admission import apply_decided
from rework.library.model import ItemStatus
from rework.library.store import GitLibrary
from rework.library.tools import LibraryAwareExecutor, LibraryHandle
from rework.nodes.tools import LocalExecutor

TOOL_DEF = {
    "input_schema": {
        "type": "object",
        "properties": {"word": {"type": "string"}},
        "required": ["word"],
    },
    # reads its JSON args on stdin, proves it ran in the caller's worktree
    "run": 'python3 -c "import json,sys,os; a=json.load(sys.stdin); '
    "print(a['word'].upper(), os.environ.get('REWORK_ARG_WORD'), os.path.basename(os.getcwd()))\"",
}


async def _world(tmp_path: Path, library_index: Any) -> dict[str, Any]:
    store = await open_sqlite(str(tmp_path / "s.sqlite3"))
    await store.create_mission(Mission(id="m-1", objective="x"))
    handle = LibraryHandle(index=library_index, git=GitLibrary(tmp_path / "lib"))
    work = tmp_path / "wt-of-m-1"
    work.mkdir()
    return {"store": store, "handle": handle, "work": work, "bus": InProcessEventBus(store)}


def _ex(w: dict[str, Any], run: str, perms: set[str] | None, mode: str = "manual") -> Any:
    return LibraryAwareExecutor(
        LocalExecutor(w["work"]),
        w["handle"],
        "m-1",
        run,
        "coder",
        perms,
        store=w["store"],
        bus=w["bus"],
        mode=mode,
    )


async def test_a_contributed_tool_is_usable_at_once_by_its_author_only(
    tmp_path: Path, library_index: Any
) -> None:
    w = await _world(tmp_path, library_index)
    try:
        author = await _ex(w, "m-1:code:coder:1", {"read", "write"}).preload()
        note = await author.execute(
            "library_contribute",
            {
                "type": "tool",
                "name": "Shout",
                "description": "upper-case a word",
                "body": "Upper-cases its argument.",
                "tool_def": TOOL_DEF,
            },
        )
        assert "waiting for the owner's approval" in note and "use it in this run" in note
        assert "lib_shout" in {s.name for s in author.specs()}
        out = await author.execute("lib_shout", {"word": "hello"})
        assert "HELLO hello wt-of-m-1" in out, "ran with stdin + env, in the caller's worktree"

        other = await _ex(w, "m-1:audit:auditor:1", {"read", "write"}).preload()
        assert "lib_shout" not in {s.name for s in other.specs()}, "proposed: not served yet"

        # the library gate is open on the mission, unparked
        [gate] = [g for g in await w["store"].list_gates("m-1") if g.kind == GateKind.LIBRARY]
        assert "callable tool 'Shout'" in gate.question
        assert gate.spec["run"].startswith("python3") and gate.spec["requires"]
        assert (await w["store"].get_mission("m-1")).status.value == "pending"
    finally:
        await w["store"].aclose()


async def test_the_owners_approval_sets_access_and_a_rejection_retires(
    tmp_path: Path, library_index: Any
) -> None:
    w = await _world(tmp_path, library_index)
    try:
        author = await _ex(w, "m-1:code:coder:1", {"read"}).preload()
        await author.execute(
            "library_contribute",
            {
                "type": "tool",
                "name": "Shout",
                "description": "d",
                "body": "b",
                "tool_def": TOOL_DEF,
            },
        )
        await author.execute(
            "library_contribute",
            {"type": "memory", "name": "a fact", "description": "d", "body": "the build is slow"},
        )
        gates = [g for g in await w["store"].list_gates("m-1") if g.kind == GateKind.LIBRARY]
        assert len(gates) == 2, "manual mode: every contribution waits"
        tool_gate = next(g for g in gates if "Shout" in g.question)
        memory_gate = next(g for g in gates if "a fact" in g.question)
        decide = GateManager(w["store"], w["bus"]).decide
        # the owner widens access: any role with `read` may use the tool
        await decide(tool_gate.id, True, None, {"requires": ["read"]})
        await decide(memory_gate.id, False)
        changed = await apply_decided(w["store"], w["handle"].index)
        assert len(changed) == 2
        assert await apply_decided(w["store"], w["handle"].index) == [], "applied once"

        tool = next(i for i in await w["handle"].index.list_items(limit=50) if i.name == "Shout")
        assert tool.status == ItemStatus.ACTIVE and tool.requires == ["read"]
        fact = next(i for i in await w["handle"].index.list_items(limit=50) if i.name == "a fact")
        assert fact.status == ItemStatus.RETIRED

        reader = await _ex(w, "m-1:inv:investigator:1", {"read"}).preload()
        assert "lib_shout" in {s.name for s in reader.specs()}
        assert "SUN sun" in await reader.execute("lib_shout", {"word": "sun"})
        nobody = await _ex(w, "m-1:x:surveyor:1", set()).preload()
        assert "lib_shout" not in {s.name for s in nobody.specs()}
    finally:
        await w["store"].aclose()


async def test_auto_mode_lets_knowledge_in_but_not_tools(
    tmp_path: Path, library_index: Any
) -> None:
    w = await _world(tmp_path, library_index)
    try:
        ex = await _ex(w, "m-1:code:coder:1", {"read"}, mode="auto").preload()
        note = await ex.execute(
            "library_contribute",
            {"type": "memory", "name": "fact", "description": "d", "body": "x"},
        )
        assert "/active]" in note
        note = await ex.execute(
            "library_contribute",
            {"type": "tool", "name": "T", "description": "d", "body": "b", "tool_def": TOOL_DEF},
        )
        assert "/proposed]" in note
        gates = [g for g in await w["store"].list_gates("m-1") if g.kind == GateKind.LIBRARY]
        assert len(gates) == 1 and "'T'" in gates[0].question
    finally:
        await w["store"].aclose()


async def test_a_tool_without_a_runnable_definition_is_refused(
    tmp_path: Path, library_index: Any
) -> None:
    w = await _world(tmp_path, library_index)
    try:
        ex = await _ex(w, "m-1:code:coder:1", {"read"}).preload()
        no_def = await ex.execute(
            "library_contribute", {"type": "tool", "name": "T", "description": "d", "body": "b"}
        )
        assert no_def.startswith("error: a tool needs tool_def")
        bad = await ex.execute(
            "library_contribute",
            {
                "type": "tool",
                "name": "T",
                "description": "d",
                "body": "b",
                "tool_def": {"run": "", "input_schema": {"type": "object"}},
            },
        )
        assert bad.startswith("error: tool_def.run")
    finally:
        await w["store"].aclose()
