# ADR 0026: Permissions, modes, and callable Library tools

## Status

Accepted (2026-11-30). Supersedes the "tools are supply chain: owner activates each one"
rule of ADR 0001/M5.2.

## Context

The owner found per-tool approval too much friction ("like Claude Code in manual mode
with no other mode"), wanted Discord-style roles for agents, and pointed out that a
Library "tool" was never a tool: nothing executed one, it was text a role could read.

## Decision

1. **A permission is a named bundle of tools** (`rework/permissions.py`): `read`,
   `write`, `web`, `library-write`, `tool:<library id>`, and `ship` (engine-only, never
   granted to an agent). A run sees and may call only what its permissions cover:
   one outermost `PermissionGate` wraps every role's executor. A refused call says which
   permission it needs and how to ask.
2. **Roles hold default permissions**; a project can replace a role's set
   (`settings["permissions"][role]`), and a run can be granted more. Grants live on the
   run row (`context["grants"]`) and apply from the run's next start.
3. **Granting.** The orchestrator has a `grant` tool. Who decides depends on the
   project's **mode** (`settings["permission_mode"]`):
   - `manual`: every extra permission goes to the owner as a permission gate;
   - `auto` (default, owner decision): the orchestrator grants what it holds itself (and
     Library tools); the owner is asked only for tools that came from the web;
   - `bypass`: everything is granted.
   A project with no setting runs `auto`, which is the pre-permissions behaviour.
   `rework project permissions <id> --mode ... --role ... --grant ...` sets both.
4. **Library items carry `requires`**: the permissions a run must hold to see or use
   them (empty = `read`). The menu, search and reads filter by the run's permissions.
5. **Library tools are callable.** A tool item carries `tool_def {input_schema, run}`;
   every active tool a run may use is in its tool list as `lib_<name>`, and a call runs
   the script THROUGH THE CALLER'S executor (its sandbox, worktree, environment
   allowlist, timeouts), arguments as JSON on stdin and `REWORK_ARG_<NAME>`. A tool can
   do nothing its caller's shell could not. Contributing a tool requires a valid
   `tool_def`; a new tool gets `requires = [tool:<id>]`.
6. **Admission through the Gates tab.** By mode, a contribution lands PROPOSED (manual:
   all; auto: tools and web items; bypass: none) and opens a `library` gate (the mission
   is not parked). The contributing run may use its own new tool at once. The owner
   approves (optionally typing who may use it, as permissions) or rejects (retired); the
   daemon applies decided gates every tick, from whichever TUI decided them.

## Consequences

- Existing projects keep working as before (`auto`); a project opts into `manual`.
- The audit trail names who could do what (run rows) and who allowed it (gates).
- Library tools are only as powerful as their caller; the risk is a bad script, which
  the owner reads in the gate before anyone else can call it.
