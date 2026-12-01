"""Role integration (M5.2): the Library at spawn and mid-run.

LibraryHandle rides RoleBuildCtx (the daemon builds it; tests and
library-less deployments pass None and roles run exactly as before).
LibraryAwareExecutor wraps a role's executor (same pattern as
ComplaintAwareExecutor) and answers three tools: search, read, contribute.
The spawn menu lists ACTIVE skills by name + description only; bodies are
pulled on demand via library_read, never preloaded.
"""

from __future__ import annotations

import asyncio
from typing import Any

from pydantic import BaseModel, ConfigDict

from rework.kernel.llm.types import ToolSpec
from rework.library.curation import contribute
from rework.library.model import ItemStatus, ItemType
from rework.library.store import GitLibrary, LibraryStore, read_item_body


class LibraryHandle(BaseModel):
    """Everything a role needs to touch the library; None = library off."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    index: LibraryStore
    git: GitLibrary
    hybrid: Any | None = None  # HybridSearch when the semantic layer is on

    async def search_items(self, query: str, type_name: str | None = None):
        """Hybrid when configured, keyword-only otherwise."""
        if self.hybrid is not None:
            return await self.hybrid.search(
                query, type_=ItemType(type_name) if type_name else None, limit=10
            )
        return await self.index.search(
            query, type_=ItemType(type_name) if type_name else None, limit=10
        )

    async def menu(self, permissions: Any = None) -> str:
        """The spawn menu: ACTIVE skills, id + name + description.

        The id is REQUIRED here, not decoration: found live (prod mission
        m-c8b72e7734b7), a coder with a name-only menu invented
        `fix-<slug>-<procedure>` and ate an `error: no library item` turn. The
        model can only pass back what it was shown."""
        from rework.permissions import can_use

        skills = [
            s
            for s in await self.index.list_items(
                type_=ItemType.SKILL, status=ItemStatus.ACTIVE, limit=50
            )
            if permissions is None or can_use(s.requires, permissions)
        ]
        if not skills:
            return ""
        lines = ["Active library skills (library_read takes the id shown here):"]
        for s in skills:
            line = f"- {s.id}  {s.name}"
            lines.append(f"{line}: {s.description}" if s.description else line)
        return "\n".join(lines)

    async def search_text(
        self, query: str, type_name: str | None = None, permissions: Any = None
    ) -> str:
        from rework.permissions import can_use

        items = [
            i
            for i in await self.search_items(query, type_name)
            if permissions is None or can_use(i.requires, permissions)
        ]
        if not items:
            return "(no library matches)"
        await asyncio.gather(*(self.index.record_use(i.id) for i in items))
        return "\n".join(f"{i.id}  [{i.type.value}] {i.name}: {i.description}" for i in items)

    async def resolve(self, ref: str) -> Any:
        """An id, or failing that a name. Models pass back whatever they were
        shown; a slugified name used to become an opaque miss."""
        item = await self.index.get_item(ref)
        if item is not None:
            return item
        wanted = ref.strip().lower()
        for candidate in await self.index.list_items(limit=500):
            if candidate.id == ref or candidate.name.strip().lower() == wanted:
                return candidate
        return None

    async def read_text(self, item_id: str, permissions: Any = None) -> str:
        from rework.permissions import can_use

        item = await self.resolve(item_id)
        if item is not None and permissions is not None and not can_use(item.requires, permissions):
            return (
                f"error: {item.name} needs the permission(s) {', '.join(item.requires)},"
                " which this run does not hold. Ask with ask_orchestrator (kind=permission)."
            )
        if item is None:
            known = await self.index.list_items(limit=5)
            available = ", ".join(f"{i.id} ({i.name})" for i in known) or "none"
            return (
                f"error: no library item {item_id!r}. Use an id from the library"
                f" menu or library_search; available now: {available}"
            )
        if item.status is not ItemStatus.ACTIVE:
            return f"error: {item.name} is {item.status.value}; only active items are served"
        if item.tool_def:
            return (
                f"{item.name} is a callable tool: call lib_{tool_name(item)} with its"
                f" arguments instead of reading it.\n\n{item.description}"
            )
        # DB row first: the body travels with the index, so a role on another
        # machine reads items whose files live elsewhere (git = fallback only)
        body = await asyncio.to_thread(read_item_body, item, self.git)
        await self.index.record_use(item.id)
        return body or f"(item {item.id} has no body file)"

    async def contribute_text(self, **args: Any) -> str:
        try:
            type_ = ItemType(str(args.get("type") or ""))
        except ValueError:
            return "error: type must be skill|tool|report|memory"
        name = str(args.get("name") or "").strip()
        body = str(args.get("body") or "")
        if not name or not body.strip():
            return "error: name and body are required"
        tool_def = args.get("tool_def")
        if type_ is ItemType.TOOL and tool_def is None:
            return (
                "error: a tool needs tool_def {input_schema, run}: `run` is the shell"
                " script it executes (arguments arrive as JSON on stdin and as"
                " REWORK_ARG_<NAME>); without one, contribute it as a skill"
            )
        try:
            _item, note = await contribute(
                self.index,
                self.git,
                type_=type_,
                name=name,
                description=str(args.get("description") or ""),
                body=body,
                tags=[str(t) for t in (args.get("tags") or [])][:10],
                mission_id=str(args.get("mission_id") or "") or None,
                role=str(args.get("role") or "") or None,
                requested_status=ItemStatus.ACTIVE,
                reusable_because=str(args.get("reusable_because") or "") or None,
                tool_def=tool_def if isinstance(tool_def, dict) else None,
                mode=str(args.get("_mode") or "auto"),
            )
        except ValueError as exc:
            return f"error: {exc}"
        _ = _item  # the note carries the id/status text the agent sees
        return note


LIBRARY_SPECS: list[ToolSpec] = [
    ToolSpec(
        name="library_search",
        description=(
            "Search the Library (cross-project skills/reports/memories)."
            " Args: {query, type?} - type: skill|tool|report|memory"
        ),
        input_schema={
            "type": "object",
            "properties": {"query": {"type": "string"}, "type": {"type": "string"}},
            "required": ["query"],
        },
    ),
    ToolSpec(
        name="library_read",
        description="Read a Library item's full body. Args: {item_id}",
        input_schema={
            "type": "object",
            "properties": {"item_id": {"type": "string"}},
            "required": ["item_id"],
        },
    ),
    ToolSpec(
        name="library_contribute",
        description=(
            "Contribute to the Library. Pick the type carefully:\n"
            " - skill: a GENERAL, REUSABLE technique/procedure you would apply again on"
            " a DIFFERENT task -- e.g. 'how to make a TUI look good', 'how to write"
            " CliRunner tests with a tmp sqlite db'. Name it by the technique, write it"
            " in task-independent terms, and pass reusable_because: a real sentence"
            " explaining WHY it generalizes (not just asserting that it does), naming"
            " the kind of future/different task it also applies to. A skill with a"
            " missing, too-short, or merely-asserted justification ('yes', 'because it"
            " is reusable'), or whose name/description reads as a recap of this one"
            " task (e.g. 'toyrepo add() planted-bug: one-line fix flips both tests"
            " green', naming a specific mission/item id), is saved as a report instead,"
            " not dropped.\n"
            " - report: a finished artifact / one-off task summary or outcome.\n"
            " - memory: a single fact worth remembering.\n"
            "Tools are owner-gated (always start proposed)."
            " Args: {type, name, description, body, tags?, role?, reusable_because?}"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "type": {"type": "string"},
                "name": {"type": "string"},
                "description": {"type": "string"},
                "body": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "role": {"type": "string"},
                "tool_def": {
                    "type": "object",
                    "description": (
                        "type=tool only: {input_schema: JSON schema object, run: shell"
                        " script}. The tool becomes callable as lib_<name>; args arrive"
                        " as JSON on stdin and as REWORK_ARG_<NAME>."
                    ),
                },
                "reusable_because": {
                    "type": "string",
                    "description": (
                        "Required for type=skill: one sentence on why this applies to a"
                        " future, different task (not this one)."
                    ),
                },
            },
            "required": ["type", "name", "body"],
        },
    ),
]


def library_executor(ctx: Any, executor: Any) -> Any:
    """Wrap a role's executor with library tools when the ctx carries a
    LibraryHandle; identity when off (tests, library-less deployments)."""
    if ctx.library is None:
        return executor
    return LibraryAwareExecutor(
        executor,
        ctx.library,
        ctx.mission.id,
        ctx.run.id,
        str(ctx.run.role),
        getattr(ctx, "permissions", None) or None,
        store=getattr(ctx, "store", None),
        bus=getattr(ctx, "bus", None),
        mode=getattr(ctx, "permission_mode", "auto"),
    )


def with_library_menu(ctx: Any, system_prompt: str) -> str:
    """Append the ACTIVE-skills spawn menu to a role prompt when present."""
    if ctx.library_menu:
        return f"{system_prompt}\n\n{ctx.library_menu}"
    return system_prompt


class LibraryAwareExecutor:
    """Wraps any executor; answers the three library tools, delegates the rest
    (the inner jail/sandbox keeps isolating). Order with other wrappers does
    not matter: disjoint tool names."""

    def __init__(
        self,
        inner: Any,
        handle: LibraryHandle,
        mission_id: str,
        run_id: str,
        role: str,
        permissions: Any = None,
        store: Any = None,
        bus: Any = None,
        mode: str = "auto",
    ) -> None:
        self._inner = inner
        self._handle = handle
        self._mission_id = mission_id
        self._run_id = run_id
        self._role = role
        self._permissions = permissions
        self._store = store
        self._bus = bus
        self._mode = mode
        # callable Library tools this run may use: name -> item. Loaded on the
        # first specs()/execute (the menu of tools is fixed per run), plus any
        # tool THIS run contributes, which it may use at once (owner decision).
        self._tools: dict[str, Any] | None = None

    async def _load_tools(self) -> dict[str, Any]:
        if self._tools is None:
            from rework.permissions import can_use

            items = await self._handle.index.list_items(
                type_=ItemType.TOOL, status=ItemStatus.ACTIVE, limit=200
            )
            self._tools = {
                f"lib_{tool_name(i)}": i
                for i in items
                if i.tool_def
                and (self._permissions is None or can_use(i.requires, self._permissions))
            }
        return self._tools

    async def execute(self, name: str, args: dict[str, Any]) -> str:
        if name.startswith("lib_"):
            item = (await self._load_tools()).get(name)
            if item is None:
                return f"error: no Library tool {name} is available to this run"
            await self._handle.index.record_use(item.id)
            return await run_tool(item, args, self._inner)
        if name == "library_search":
            try:
                return await self._handle.search_text(
                    str(args.get("query") or ""), args.get("type"), self._permissions
                )
            except ValueError:
                return "error: type must be skill|tool|report|memory"
        if name == "library_read":
            return await self._handle.read_text(str(args.get("item_id") or ""), self._permissions)
        if name == "library_contribute":
            note = await self._handle.contribute_text(
                **{**args, "mission_id": self._mission_id, "role": self._role, "_mode": self._mode}
            )
            await self._adopt_own_tool(note)
            await self._open_admission_gate(note)
            return note
        return await self._inner.execute(name, args)

    async def _open_admission_gate(self, note: str) -> None:
        """A contribution that waits for the owner opens a library gate (the
        mission is not parked: only the item waits)."""
        import re

        found = re.search(r"\b(l-[0-9a-f]{12})\b", note)
        if not found or self._store is None or self._bus is None:
            return
        item = await self._handle.index.get_item(found.group(1))
        if item is None or item.status is not ItemStatus.PROPOSED:
            return
        from rework.library.admission import open_gate

        try:
            await open_gate(self._store, self._bus, self._mission_id, item)
        except Exception as exc:  # the gate is a convenience; the item is safe
            import logging

            logging.getLogger("rework.library").warning("library gate not opened: %s", exc)

    async def _adopt_own_tool(self, note: str) -> None:
        """A tool this run just contributed is usable by THIS run right away,
        whatever its status (others wait for the owner's library gate)."""
        import re

        found = re.search(r"\b(l-[0-9a-f]{12})\b", note)
        if not found:
            return
        item = await self._handle.index.get_item(found.group(1))
        if item is not None and item.type is ItemType.TOOL and item.tool_def:
            tools = await self._load_tools()
            tools[f"lib_{tool_name(item)}"] = item

    def specs(self, allowed: set[str] | None = None) -> list[ToolSpec]:
        base = self._inner.specs(allowed)
        own = [tool_spec(i) for i in (self._tools or {}).values()]
        if allowed is not None and not any(
            s.name.startswith("library_") for s in LIBRARY_SPECS if s.name in allowed
        ):
            return [*base, *own]
        return [*base, *LIBRARY_SPECS, *own]

    async def preload(self) -> LibraryAwareExecutor:
        """Load the callable tools now, so the FIRST specs() a loop asks for
        lists them (specs() is synchronous)."""
        try:
            await self._load_tools()
        except Exception:  # a Library outage never stops a role from running
            self._tools = {}
        return self


# -- callable Library tools (owner decision 2026-11-30) ----------------------


def tool_name(item: Any) -> str:
    """The function name a Library tool is called by (lib_<this>)."""
    import re

    return re.sub(r"[^a-z0-9_]+", "_", item.name.lower()).strip("_")[:48] or item.id


def tool_spec(item: Any) -> ToolSpec:
    schema = dict((item.tool_def or {}).get("input_schema") or {"type": "object"})
    return ToolSpec(
        name=f"lib_{tool_name(item)}",
        description=f"[Library tool {item.id}] {item.description}",
        input_schema=schema,
    )


def validate_tool_def(tool_def: Any) -> str | None:
    """Why a contributed tool cannot be called, or None when it can."""
    if not isinstance(tool_def, dict):
        return "tool_def must be an object {input_schema, run}"
    run = tool_def.get("run")
    if not isinstance(run, str) or not run.strip():
        return "tool_def.run must be a non-empty shell script"
    schema = tool_def.get("input_schema", {"type": "object"})
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return "tool_def.input_schema must be a JSON schema object ({type: object, ...})"
    return None


async def run_tool(item: Any, args: dict[str, Any], executor: Any) -> str:
    """Run a Library tool THROUGH the calling role's executor: same sandbox,
    worktree, environment allowlist and timeouts as the role's own shell. The
    arguments arrive as JSON on stdin and as REWORK_ARG_<NAME> variables."""
    import json
    import shlex

    script = str((item.tool_def or {}).get("run") or "")
    payload = json.dumps(args)
    exports = " ".join(
        f"REWORK_ARG_{k.upper()}={shlex.quote(str(v))}"
        for k, v in args.items()
        if k.replace("_", "").isalnum()
    )
    command = f"printf %s {shlex.quote(payload)} | env {exports} bash -c {shlex.quote(script)}"
    timeout = int((item.tool_def or {}).get("timeout_seconds") or 120)
    return str(
        await executor.execute("run_command", {"command": command, "timeout_seconds": timeout})
    )
