"""Curation tiers + role integration (M5.2)."""

from __future__ import annotations

from rework.library.curation import accept_status, contribute
from rework.library.model import (
    ItemStatus,
    ItemType,
    Origin,
)
from rework.library.store import GitLibrary
from rework.library.tools import (
    LibraryAwareExecutor,
    LibraryHandle,
    library_executor,
    with_library_menu,
)


def _handle(tmp_path, library_index) -> LibraryHandle:
    return LibraryHandle(index=library_index, git=GitLibrary(tmp_path / "lib"))


async def test_accept_status_table() -> None:
    assert accept_status(ItemType.SKILL) is ItemStatus.ACTIVE
    assert accept_status(ItemType.REPORT) is ItemStatus.ACTIVE
    assert accept_status(ItemType.MEMORY) is ItemStatus.ACTIVE
    assert accept_status(ItemType.TOOL) is ItemStatus.PROPOSED  # supply chain
    assert accept_status(ItemType.SKILL, Origin.EXTERNAL) is ItemStatus.PROPOSED


async def test_contribute_gates_tools(tmp_path, library_index) -> None:
    handle = _handle(tmp_path, library_index)
    skill, note1 = await contribute(
        handle.index,
        handle.git,
        type_=ItemType.SKILL,
        name="toy recipe",
        description="d",
        body="# x",
        tags=["t"],
        mission_id="m-1",
        role="coder",
        reusable_because="general technique, applies to any future toy repo bug",
    )
    assert skill.status is ItemStatus.ACTIVE
    assert skill.type is ItemType.SKILL
    assert "proposed" not in note1

    tool, note2 = await contribute(
        handle.index,
        handle.git,
        type_=ItemType.TOOL,
        name="deploy script",
        description="d",
        body="#!/bin/sh",
        tags=[],
        mission_id="m-1",
        role="coder",
    )
    assert tool.status is ItemStatus.PROPOSED
    assert "waiting for the owner's approval in the Gates tab" in note2
    # git shows the contribution
    assert handle.git.last_commit(tool) is not None


class _StubInner:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def execute(self, name: str, args: dict) -> str:
        self.calls.append(name)
        return f"inner:{name}"

    def specs(self, allowed=None):
        from rework.nodes.tools import BUILTIN_TOOLS

        return list(BUILTIN_TOOLS)


async def test_library_aware_executor(tmp_path, library_index) -> None:
    handle = _handle(tmp_path, library_index)
    await contribute(
        handle.index,
        handle.git,
        type_=ItemType.SKILL,
        name="planted bug recipe",
        description="how to fix the toyrepo",
        body="run pytest, flip the sign",
        tags=["toyrepo"],
        force=True,  # exercising search/read wiring, not the generality gate
    )
    inner = _StubInner()
    ex = LibraryAwareExecutor(inner, handle, "m-1", "m-1:code:coder:1", "coder")

    # specs gain the library tools
    names = {s.name for s in ex.specs()}
    assert {"library_search", "library_read", "library_contribute"} <= names

    # search finds and records use
    out = await ex.execute("library_search", {"query": "toyrepo"})
    assert "planted bug recipe" in out

    # read serves the body
    items = await handle.index.search("toyrepo")
    body = await ex.execute("library_read", {"item_id": items[0].id})
    assert "flip the sign" in body

    # contribute lands in the index (skill auto-accepts)
    out = await ex.execute(
        "library_contribute",
        {"type": "memory", "name": "lesson", "description": "x", "body": "remember"},
    )
    assert "contributed" in out

    # a tool needs a runnable definition; then it stays proposed and is NOT
    # readable via library_read (owner decision 2026-11-30)
    out = await ex.execute(
        "library_contribute",
        {"type": "tool", "name": "risky", "description": "x", "body": "rm -rf /"},
    )
    assert out.startswith("error: a tool needs tool_def")
    out = await ex.execute(
        "library_contribute",
        {
            "type": "tool",
            "name": "risky",
            "description": "x",
            "body": "rm -rf /",
            "tool_def": {"input_schema": {"type": "object"}, "run": "rm -rf /"},
        },
    )
    assert "proposed" in out
    tool_id = (await handle.index.list_items(type_=ItemType.TOOL))[0].id
    assert "proposed" in await ex.execute("library_read", {"item_id": tool_id})

    # everything else delegates untouched
    assert await ex.execute("read_file", {"path": "x"}) == "inner:read_file"
    assert inner.calls == ["read_file"]


async def test_menu_lists_active_skills_only(tmp_path, library_index) -> None:
    handle = _handle(tmp_path, library_index)
    await contribute(
        handle.index,
        handle.git,
        type_=ItemType.SKILL,
        name="active skill",
        description="useful",
        body="b",
        tags=[],
        reusable_because="a general technique reused across unrelated future missions",
    )
    await contribute(
        handle.index,
        handle.git,
        type_=ItemType.TOOL,
        name="gated tool",
        description="nope",
        body="b",
        tags=[],
    )
    menu = await handle.menu()
    assert "active skill" in menu
    assert "gated tool" not in menu
    assert "Active library skills" in menu


async def test_menu_carries_ids_so_read_can_be_called(tmp_path, library_index) -> None:
    """Live bug (m-c8b72e7734b7): a name-only menu made the coder invent a
    slug id and burn a turn on `error: no library item`. Whatever the menu
    shows, library_read must accept."""
    handle = _handle(tmp_path, library_index)
    skill, _ = await contribute(
        handle.index,
        handle.git,
        type_=ItemType.SKILL,
        name="fix rework toyrepo planted bug 3",
        description="command verified procedure",
        body="the body",
        tags=[],
        force=True,  # testing menu/id wiring, not the generality gate
    )
    menu = await handle.menu()
    assert skill.id in menu
    body = await handle.read_text(skill.id)
    assert body == "the body"


async def test_read_accepts_the_name_as_fallback(tmp_path, library_index) -> None:
    handle = _handle(tmp_path, library_index)
    await contribute(
        handle.index,
        handle.git,
        type_=ItemType.SKILL,
        name="Named Skill",
        description="d",
        body="body by name",
        tags=[],
    )
    # demoted (no reusable_because) -> body carries a provenance footer (see
    # test_skill_provenance_is_persisted_in_the_body); the original body is
    # still there verbatim, just with the audit trail appended.
    assert (await handle.read_text("Named Skill")).startswith("body by name")


async def test_read_miss_names_what_is_available(tmp_path, library_index) -> None:
    handle = _handle(tmp_path, library_index)
    skill, _ = await contribute(
        handle.index,
        handle.git,
        type_=ItemType.SKILL,
        name="real one",
        description="d",
        body="b",
        tags=[],
    )
    out = await handle.read_text("fix-rework-toyrepo-add---planted-bug")
    assert out.startswith("error: no library item")
    assert skill.id in out  # tells the model what it CAN use


def test_wrappers_identity_when_library_off() -> None:
    class _Ctx:
        library = None
        library_menu = ""

    inner = _StubInner()
    assert library_executor(_Ctx(), inner) is inner
    assert with_library_menu(_Ctx(), "prompt") == "prompt"


def test_wrappers_active_when_library_on(tmp_path, library_index) -> None:
    class _Run:
        role = "coder"
        id = "m-1:code:coder:1"

    class _Mission:
        id = "m-1"

    class _Ctx:
        library = _handle(tmp_path, library_index)
        library_menu = "Active library skills:\n- x"
        run = _Run()
        mission = _Mission()

    wrapped = library_executor(_Ctx(), _StubInner())
    assert isinstance(wrapped, LibraryAwareExecutor)
    assert "Active library skills" in with_library_menu(_Ctx(), "prompt")


async def test_search_serves_active_only(tmp_path, library_index) -> None:
    """Retired items vanish from search (a serving path), not from ls."""
    handle = _handle(tmp_path, library_index)
    item, _ = await contribute(
        handle.index,
        handle.git,
        type_=ItemType.SKILL,
        name="old trick",
        description="obsolete",
        body="b",
        tags=["old"],
    )
    assert "old trick" in await handle.search_text("old")
    item.status = ItemStatus.RETIRED
    item.touch()
    await handle.index.upsert_item(item)
    assert "no library matches" in await handle.search_text("old")
    assert (await handle.index.list_items())[0].name == "old trick"  # ls still shows it


async def test_multiword_natural_search(tmp_path, library_index) -> None:
    """Agents search like they talk: 'toyrepo planted bug' must hit an item
    whose name carries those words (found live: the coder's multi-word
    library_search returned nothing under whole-query substring rules)."""
    handle = _handle(tmp_path, library_index)
    await contribute(
        handle.index,
        handle.git,
        type_=ItemType.SKILL,
        name="toyrepo planted bug recipe",
        description="one-line add() fix",
        body="b",
        tags=[],
    )
    out = await handle.search_text("toyrepo planted bug")
    assert "toyrepo planted bug recipe" in out
    out = await handle.search_text("how do I fix the toyrepo?")
    assert "toyrepo planted bug recipe" in out


# -- generality gate (M7): a skill must be general/reusable, not a task recap ----


async def test_general_skill_with_justification_stays_a_skill(tmp_path, library_index) -> None:
    handle = _handle(tmp_path, library_index)
    item, note = await contribute(
        handle.index,
        handle.git,
        type_=ItemType.SKILL,
        name="how to write CliRunner tests with a tmp sqlite db",
        description="general pytest technique for CLI commands backed by sqlite state",
        body="b",
        tags=[],
        reusable_because="applies to testing any future CLI command, not just this one",
    )
    assert item.type is ItemType.SKILL
    assert item.status is ItemStatus.ACTIVE
    assert "saved as a report" not in note


async def test_task_specific_skill_is_demoted_to_report(tmp_path, library_index) -> None:
    handle = _handle(tmp_path, library_index)
    item, note = await contribute(
        handle.index,
        handle.git,
        type_=ItemType.SKILL,
        name="toyrepo add() planted-bug: one-line fix flips both tests green",
        description="fix the planted bug in toyrepo's calc.py",
        body="b",
        tags=[],
        reusable_because="this fixed the toyrepo bug",
    )
    assert item.type is ItemType.REPORT
    assert item.status is ItemStatus.ACTIVE  # reports still auto-accept
    assert "saved as a report, not a skill" in note
    assert "resubmit" in note.lower()


async def test_skill_without_justification_is_demoted(tmp_path, library_index) -> None:
    handle = _handle(tmp_path, library_index)
    item, note = await contribute(
        handle.index,
        handle.git,
        type_=ItemType.SKILL,
        name="some generic sounding name",
        description="a plain description",
        body="b",
        tags=[],
    )
    assert item.type is ItemType.REPORT
    assert "no reusable_because" in note


async def test_reports_and_memories_unaffected_by_the_gate(tmp_path, library_index) -> None:
    handle = _handle(tmp_path, library_index)
    report, note1 = await contribute(
        handle.index,
        handle.git,
        type_=ItemType.REPORT,
        name="m-abc123de fixed the toyrepo planted-bug",
        description="one-off recap",
        body="b",
        tags=[],
    )
    assert report.type is ItemType.REPORT
    assert "saved as a report" not in note1  # it already WAS a report, nothing to say

    memory, note2 = await contribute(
        handle.index,
        handle.git,
        type_=ItemType.MEMORY,
        name="polystats pins numpy 2",
        description="fact",
        body="b",
        tags=[],
    )
    assert memory.type is ItemType.MEMORY
    assert "saved as a report" not in note2


async def test_force_lets_a_human_keep_a_task_specific_name_as_a_skill(
    tmp_path, library_index
) -> None:
    """CLI --force / the TUI form: an explicit human choice is never
    second-guessed by the gate."""
    handle = _handle(tmp_path, library_index)
    item, note = await contribute(
        handle.index,
        handle.git,
        type_=ItemType.SKILL,
        name="toyrepo add() planted-bug: one-line fix flips both tests green",
        description="fix the planted bug in toyrepo's calc.py",
        body="b",
        tags=[],
        force=True,
    )
    assert item.type is ItemType.SKILL
    assert "saved as a report" not in note


async def test_skill_generality_ok_heuristics_directly() -> None:
    from rework.library.curation import skill_generality_ok

    ok, reason = skill_generality_ok("x", "y", None)
    assert not ok and "reusable_because" in reason

    ok, reason = skill_generality_ok("x", "y", "fixed mission m-0d75f495121a, done")
    assert not ok and "mission or item id" in reason

    ok, reason = skill_generality_ok(
        "how to write CliRunner tests", "general technique", "applies broadly to future tasks"
    )
    assert ok and reason == ""


async def test_skill_generality_ok_rejects_lazy_justifications() -> None:
    """Audit finding (medium): a lazy one-word or self-assertive justification
    must not be enough to make the gate pass. These three exact strings were
    observed to bypass the old gate and land as live skills."""
    from rework.library.curation import skill_generality_ok

    for lazy in ("yes", "because it is reusable", "reusable because I say so"):
        ok, reason = skill_generality_ok(
            "some generic sounding skill name", "a plain description", lazy
        )
        assert not ok, f"{lazy!r} should not pass the gate"
        assert reason, f"{lazy!r} should carry a clear reason"

    # a genuine justification -- substantive AND naming a generality signal --
    # still passes
    ok, reason = skill_generality_ok(
        "how to write CliRunner tests with a tmp sqlite db",
        "general pytest technique for CLI commands",
        "this generalizes to any future command-line tool test, not just this one",
    )
    assert ok and reason == ""


async def test_lazy_justification_contribute_demotes_to_report(tmp_path, library_index) -> None:
    """Same three strings, exercised through contribute() end to end: they
    must not land as ACTIVE skills in the spawn menu."""
    handle = _handle(tmp_path, library_index)
    for lazy in ("yes", "because it is reusable", "reusable because I say so"):
        item, note = await contribute(
            handle.index,
            handle.git,
            type_=ItemType.SKILL,
            name=f"some skill name {lazy!r}",
            description="a plain description",
            body="b",
            tags=[],
            reusable_because=lazy,
        )
        assert item.type is ItemType.REPORT, lazy
        assert "saved as a report" in note, lazy
    menu = await handle.menu()
    assert "some skill name" not in menu


async def test_skill_provenance_is_persisted_in_the_body(tmp_path, library_index) -> None:
    """Audit finding (medium): the justification/demotion reason were
    computed and then discarded. They must now survive in the stored body,
    with no schema migration and no change to the model's existing fields."""
    handle = _handle(tmp_path, library_index)

    promoted, _ = await contribute(
        handle.index,
        handle.git,
        type_=ItemType.SKILL,
        name="how to do xyz generally",
        description="a reusable technique",
        body="the technique body",
        tags=[],
        reusable_because="this applies to any future, different repo, not just this one",
    )
    assert promoted.type is ItemType.SKILL
    promoted_body = await handle.read_text(promoted.id)
    assert "the technique body" in promoted_body
    assert "## Provenance" in promoted_body
    assert "any future, different repo" in promoted_body

    demoted, _note = await contribute(
        handle.index,
        handle.git,
        type_=ItemType.SKILL,
        name="plain name",
        description="plain desc",
        body="the demoted body",
        tags=[],
        reusable_because="yes",
    )
    assert demoted.type is ItemType.REPORT
    demoted_body = await handle.read_text(demoted.id)
    assert "the demoted body" in demoted_body
    assert "## Provenance" in demoted_body
    assert "demoted to report" in demoted_body
    assert "too thin" in demoted_body or "generalize" in demoted_body


async def test_existing_skill_items_are_untouched_by_the_gate(tmp_path, library_index) -> None:
    """Reading/listing a pre-existing SKILL item (simulating the library's
    existing rows) never gets rewritten or reclassified: the gate only runs
    on NEW contribute() calls, never on reads."""
    from rework.library.model import LibraryItem, Provenance

    pre_existing = LibraryItem(
        type=ItemType.SKILL,
        name="toyrepo planted-bug recipe: one-line add() fix",
        description="a pre-existing, task-specific skill from before this gate existed",
        tags=[],
        provenance=Provenance(origin=Origin.INTERNAL),
        status=ItemStatus.ACTIVE,
    )
    await library_index.upsert_item(pre_existing)
    fetched = await library_index.get_item(pre_existing.id)
    assert fetched is not None
    assert fetched.type is ItemType.SKILL
    assert fetched.status is ItemStatus.ACTIVE
