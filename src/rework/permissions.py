"""Permissions: named bundles of tools, given to roles like Discord roles
(owner design, 2026-11-30).

A PERMISSION is a name for a set of tools (`read`, `write`, `web`, ...). A role
holds a set of permissions; it sees and may call exactly the tools they cover.
Library items name the permissions a run must hold to see them (`requires`),
so the Library is gated the same way as the built-in tools.

How a run gets more than its role's defaults:
- the orchestrator grants it (it may grant any permission it holds itself);
- anything beyond that, or `ship`, is asked of the owner (an `ask_owner`
  gate, kind=permission) unless the project's MODE allows it:
    manual: every extra permission needs the owner;
    auto (default): the orchestrator grants up to its own; the owner is asked
          only for `ship` and for tools that came from the web;
    bypass: everything is granted, nothing asks.
A grant is written on the run row (`context["grants"]`), so it survives a
restart and the audit trail shows who could do what.

`ship` (push, open a PR) is never held by an agent: the engine ships, after the
gates. It exists here so the owner can see it named, not so it can be granted.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

# permission -> the tools it covers
PERMISSIONS: dict[str, frozenset[str]] = {
    "read": frozenset(
        {
            "read_file",
            "list_dir",
            "search_code",
            "repo_tree",
            "git_read",
            "library_search",
            "library_read",
        }
    ),
    "write": frozenset({"edit_file", "write_file", "run_command"}),
    "web": frozenset({"web_search", "fetch_url"}),
    "library-write": frozenset({"library_contribute"}),
    "ship": frozenset(),  # engine-only, never granted to an agent
}
# tools every run keeps whatever it holds: they ask, report or complain
ALWAYS = frozenset({"ask_orchestrator", "file_complaint"})

# the defaults, per role (a RoleSpec may override with its own `permissions`)
ROLE_DEFAULTS: dict[str, frozenset[str]] = {
    "coder": frozenset({"read", "write", "web", "library-write"}),
    "harness": frozenset({"read", "write", "web", "library-write"}),
    "investigator": frozenset({"read", "write", "web", "library-write"}),
    "auditor": frozenset({"read", "write", "library-write"}),
    "surveyor": frozenset({"read", "library-write"}),
    "orchestrator": frozenset({"read", "write", "web", "library-write"}),
}
FALLBACK = frozenset({"read"})

MODES = ("manual", "auto", "bypass")
# owner decision 2026-11-30: a project with no setting runs in `auto` (today's
# behaviour); `manual` is opt-in per project
DEFAULT_MODE = "auto"


def is_tool_permission(name: str) -> bool:
    return name.startswith("tool:")


def known(name: str) -> bool:
    return name in PERMISSIONS or is_tool_permission(name)


def defaults_for(role: str) -> frozenset[str]:
    return ROLE_DEFAULTS.get(role, FALLBACK)


def held(
    role: str, granted: Iterable[str] = (), project_settings: dict[str, Any] | None = None
) -> frozenset[str]:
    """What a run of `role` holds: its role's defaults, the project's override
    for that role (settings["permissions"][role], which REPLACES the default),
    plus what was granted to this run."""
    base = defaults_for(role)
    override = ((project_settings or {}).get("permissions") or {}).get(role)
    if isinstance(override, list):
        base = frozenset(str(p) for p in override if known(str(p)))
    return frozenset(base | {g for g in granted if known(g) and g != "ship"})


def tools_for(permissions: Iterable[str]) -> frozenset[str]:
    """The built-in tool names a set of permissions covers (plus ALWAYS).
    `tool:<id>` permissions are Library tools, resolved by the Library."""
    names: set[str] = set(ALWAYS)
    for permission in permissions:
        names |= PERMISSIONS.get(permission, frozenset())
    return frozenset(names)


def can_use(item_requires: Iterable[str], permissions: Iterable[str]) -> bool:
    """A Library item is visible/usable when the run holds every permission it
    requires (an item that requires nothing needs `read`)."""
    have = set(permissions)
    needed = set(item_requires) or {"read"}
    return needed <= have


def mode_of(project_settings: dict[str, Any] | None) -> str:
    mode = str((project_settings or {}).get("permission_mode") or DEFAULT_MODE).lower()
    return mode if mode in MODES else DEFAULT_MODE


def who_decides(
    permission: str,
    *,
    granter_holds: Iterable[str],
    mode: str,
    external_tool: bool = False,
) -> str:
    """'grant' (the orchestrator may grant it now), 'owner' (ask the owner), or
    'never' (not grantable to an agent at all)."""
    if permission == "ship":
        return "never"
    if not known(permission):
        return "never"
    if mode == "bypass":
        return "grant"
    if mode == "auto":
        if external_tool:
            return "owner"
        return (
            "grant"
            if permission in set(granter_holds) or is_tool_permission(permission)
            else "owner"
        )
    return "owner"  # manual: every extra permission is the owner's call


class PermissionGate:
    """The outermost executor wrapper: a run sees and may call only the tools
    its permissions cover. A call to anything else says which permission it
    needs and how to ask for it, instead of failing blind."""

    def __init__(
        self,
        inner: Any,
        permissions: Iterable[str],
        *,
        store: Any = None,
        run_id: str | None = None,
    ) -> None:
        self._inner = inner
        self.permissions = frozenset(permissions)
        self._allowed = tools_for(self.permissions)
        # a grant lands on the run row while the run is LIVE (found live: a
        # coder asked for write, was granted it, and kept running without it
        # because grants only applied at the next start, so the orchestrator
        # thrashed through 4 more coders). refresh() re-reads the row.
        self._store = store
        self._run_id = run_id

    async def refresh(self) -> bool:
        """Pick up grants written on the run row since the run started.
        True when the permissions changed (the caller re-lists the tools)."""
        if self._store is None or self._run_id is None:
            return False
        run = await self._store.get_run(self._run_id)
        granted = (
            {g for g in ((run.context or {}).get("grants") or []) if known(g) and g != "ship"}
            if run is not None
            else set()
        )
        merged = frozenset(self.permissions | granted)
        if merged == self.permissions:
            return False
        self.permissions = merged
        self._allowed = tools_for(merged)
        return True

    async def preload(self) -> Any:
        await self.refresh()
        return self

    def allows(self, name: str) -> bool:
        if name in self._allowed:
            return True
        if name.startswith("lib_"):  # a Library tool: the Library wrapper checks it
            return True
        # a tool no permission names (a role-specific tool, e.g. the surveyor's
        # own): the role built it, so the role may use it
        return not any(name in tools for tools in PERMISSIONS.values())

    def needed_for(self, name: str) -> str:
        return next((p for p, tools in PERMISSIONS.items() if name in tools), "?")

    async def execute(self, name: str, args: dict[str, Any]) -> str:
        if not self.allows(name):
            need = self.needed_for(name)
            return (
                f"error: {name} needs the `{need}` permission, which this run does not hold"
                f" (it holds: {', '.join(sorted(self.permissions)) or 'none'}). Ask for it"
                f" with ask_orchestrator (kind=permission, say which and why)."
            )
        return str(await self._inner.execute(name, args))

    def specs(self, allowed: set[str] | None = None) -> list[Any]:
        return [s for s in self._inner.specs(allowed) if self.allows(s.name)]

    def __getattr__(self, attr: str) -> Any:
        return getattr(self._inner, attr)
