"""Library admission through the Gates tab (owner decision 2026-11-30).

An agent's contribution that lands PROPOSED (by the project's permission mode:
manual = everything, auto = tools and web items, bypass = nothing) opens a
`library` gate on the contributing mission. The gate shows the item, its
body or script, and who may use it. The mission is NOT parked: the work goes
on; only the item waits.

The owner decides in the Gates tab:
- approve: the item goes ACTIVE; a decision {"requires": [...]} replaces who
  may use it (the permissions a run must hold);
- reject: the item is RETIRED (kept for history, never served).

`apply_decided` runs on the daemon's loop: it finds decided library gates whose
item is still PROPOSED and applies them, so the decision lands no matter which
TUI made it, and a restart in between loses nothing (the gate row is the truth).
"""

from __future__ import annotations

import logging
from typing import Any

from rework.kernel.state.records import GateKind, GateStatus
from rework.library.model import ItemStatus, LibraryItem

log = logging.getLogger("rework.library")


def gate_question(item: LibraryItem) -> str:
    who = ", ".join(item.requires) or "every role (read)"
    kind = "callable tool" if item.tool_def else item.type.value
    return (
        f"Add {kind} '{item.name}' ({item.id}) to the Library? Who may use it: {who}."
        f" {item.description}"[:1900]
    )


def gate_spec(item: LibraryItem) -> dict[str, Any]:
    return {
        "library_item": item.id,
        "type": item.type.value,
        "requires": list(item.requires),
        "preview": (item.body or "")[:4000],
        "run": str((item.tool_def or {}).get("run") or "")[:4000],
    }


async def open_gate(store: Any, bus: Any, mission_id: str, item: LibraryItem) -> Any:
    """One library gate per proposed item (idempotent by item id)."""
    from rework.kernel.gates import GateManager

    for gate in await store.list_gates(mission_id):
        if gate.kind == GateKind.LIBRARY and (gate.spec or {}).get("library_item") == item.id:
            return gate
    return await GateManager(store, bus).request(
        mission_id, kind=GateKind.LIBRARY, question=gate_question(item), spec=gate_spec(item)
    )


async def apply_decided(store: Any, index: Any) -> list[str]:
    """Apply every decided library gate whose item is still PROPOSED. Returns
    the item ids changed. Safe to call every tick: a decided item is no longer
    PROPOSED, so it is never applied twice."""
    from rework.permissions import known

    changed: list[str] = []
    for item in await index.list_items(status=ItemStatus.PROPOSED, limit=200):
        mission_id = item.provenance.mission_id
        if not mission_id:
            continue
        gate = next(
            (
                g
                for g in await store.list_gates(mission_id)
                if g.kind == GateKind.LIBRARY
                and (g.spec or {}).get("library_item") == item.id
                and g.status != GateStatus.OPEN
            ),
            None,
        )
        if gate is None:
            continue
        if gate.status == GateStatus.APPROVED:
            requires = (gate.decision or {}).get("requires")
            if isinstance(requires, list):
                item.requires = [str(p) for p in requires if known(str(p))]
            item.status = ItemStatus.ACTIVE
        else:
            item.status = ItemStatus.RETIRED
        await index.upsert_item(item)
        changed.append(item.id)
        log.info("library gate %s: %s is now %s", gate.id, item.id, item.status.value)
    return changed
