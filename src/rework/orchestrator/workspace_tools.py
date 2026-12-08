"""The orchestrator's own hands (owner decision 2026-11-30).

The orchestrator is a manager: real work is a role it spawns. But it runs on a
strong model, and spawning a whole role to check "does calc.py line 5 really
say that?" or to fix a typo a coder left is slow and expensive. So it gets the
same tools a role has (read, search, list, run_command, edit/write) in its OWN
git worktree of the mission repo, and its prompt tells it to use them only for
short checks and steering.

The rail that keeps this honest: an edit by the orchestrator is a CHANGE, and
every shipped change is audited. When its worktree has changes, `commit_edits`
records them as a normal code handoff (`coder_handoff` artifact) on a Run row
of role ORCHESTRATOR_EDIT_ROLE, which is a writing role (rails.WRITING_ROLES).
So the audit rail refuses `finish(done)` until an auditor reviews that commit,
the auditor's auto-wiring receives its diff, `rails.deliverable` can name it,
and the next coder continues its branch, all with no special case.

The worktree always starts from the newest code handoff's branch (a coder's,
or its own last edit), so the orchestrator looks at and edits exactly what
would ship.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from rework.kernel.state.records import EventRecord, EventType, Run, RunStatus
from rework.kernel.state.records import run_id as make_run_id

log = logging.getLogger("rework.orchestrator")

ORCHESTRATOR_EDIT_ROLE = "orchestrator-edit"
EDIT_STEP = "orchestrator-edit"

# what the orchestrator may call itself; everything else stays role work
OWN_TOOL_NAMES = frozenset(
    {"read_file", "list_dir", "search_code", "run_command", "edit_file", "write_file"}
)
WRITE_TOOL_NAMES = frozenset({"edit_file", "write_file", "run_command"})


class OrchestratorWorkspace:
    """A lazily created worktree + executor for one mission's orchestrator."""

    def __init__(self, runner: Any, mission: Any) -> None:
        self.r = runner
        self.mission = mission
        self._root = Path(runner._workroot) / f"{mission.id}_orchestrator"
        self._executor: Any | None = None
        self._worktree: Path | None = None
        self._base_sha: str | None = None
        self._on_branch: str | None = None
        self._start_head: str | None = None
        self.dirty = False  # it may have changed files since the last commit

    @property
    def available(self) -> bool:
        return bool(self.mission.repo_path)

    async def _source_branch(self) -> tuple[str | None, str | None]:
        """(branch, base_sha) of the newest code handoff, or (None, None)."""
        from rework.orchestrator.rails import latest_handoff

        handoff = latest_handoff(await self.r._store.list_runs(self.mission.id))
        if handoff is None:
            return None, None
        art = handoff.artifact or {}
        return str(art.get("branch") or "") or None, art.get("base_sha")

    async def _ensure(self) -> Any:
        """The executor, on a worktree at the newest handoff (re-pointed when a
        role has handed off since: the orchestrator must see what would ship)."""
        from rework.nodes.git_ops import ensure_worktree, head_sha
        from rework.nodes.tools import ComplaintAwareExecutor, LocalExecutor

        source, source_base = await self._source_branch()
        # a SCRATCH working branch: re-pointing resets only this one, never a
        # branch an edit handoff names (each commit gets its own, below)
        branch = f"rework/{self.mission.id}-orchestrator-wip"
        if self._executor is not None and source == self._on_branch:
            return self._executor
        if self._worktree is not None and self.dirty:
            # never throw away uncommitted orchestrator edits by re-pointing
            return self._executor
        repo = Path(str(self.mission.repo_path))
        worktree = self._root / "worktree"
        if worktree.exists():
            from rework.nodes.git_ops import _run

            await _run(repo, "worktree", "remove", "--force", str(worktree))
        worktree, base = await ensure_worktree(repo, worktree, branch, start_point=source)
        self._worktree = worktree
        self._on_branch = source
        # the diff base is the ORIGINAL base of the work (like a revision)
        self._base_sha = str(source_base or base or await head_sha(worktree) or "")
        # where the worktree started: a later head equal to this is not an edit
        self._start_head = await head_sha(worktree)
        from rework.roles.builtin.coding import _exclude_junk

        await _exclude_junk(worktree)
        factory = getattr(self.r, "executor_factory", None)
        inner = (
            factory(worktree)
            if factory is not None
            else LocalExecutor(worktree, mission_id=self.mission.id)
        )
        self._executor = ComplaintAwareExecutor(
            inner, self.r._store, self.mission.id, self._edit_run_id(), "orchestrator"
        )
        return self._executor

    def _edit_run_id(self, attempt: int | None = None) -> str:
        return make_run_id(self.mission.id, EDIT_STEP, ORCHESTRATOR_EDIT_ROLE, attempt or 1)

    def specs(self) -> list[Any]:
        from rework.nodes.tools import BUILTIN_TOOLS

        return [s for s in BUILTIN_TOOLS if s.name in OWN_TOOL_NAMES]

    async def execute(self, name: str, args: dict[str, Any]) -> str:
        if not self.available:
            return "error: this mission has no repo, so there is nothing to read or edit"
        executor = await self._ensure()
        out = str(await executor.execute(name, args))
        if name in WRITE_TOOL_NAMES and not out.startswith("error"):
            self.dirty = True
        return out

    async def commit_edits(self, note: str = "") -> Run | None:
        """Turn uncommitted orchestrator edits into an auditable handoff (a Run
        row of the orchestrator-edit role). None when nothing changed."""
        if not self.dirty or self._worktree is None:
            return None
        from rework.nodes.git_ops import (
            commit as git_commit,
        )
        from rework.nodes.git_ops import (
            diff_base,
            head_sha,
            stage_all,
            unstage_nested_repos,
        )
        from rework.nodes.testing import changed_files
        from rework.roles.builtin.coding import commit_message

        wt = self._worktree
        await stage_all(wt)
        await unstage_nested_repos(wt)
        runs = await self.r._store.list_runs(self.mission.id)
        attempt = 1 + sum(1 for r in runs if r.role == ORCHESTRATOR_EDIT_ROLE)
        rid = self._edit_run_id(attempt)
        branch = "rework/" + rid.replace(":", "-")
        from rework.nodes.git_ops import _run

        # this edit's own branch, from the working tree as it is (changes kept)
        code, out = await _run(wt, "checkout", "-B", branch)
        if code != 0:
            raise RuntimeError(f"could not branch the orchestrator edit: {out[:300]}")
        sha = await git_commit(
            wt,
            commit_message(self.mission.title, self.mission.objective, EDIT_STEP, rid),
            author=self.r._git_author,
        )
        if sha is None:
            # nothing to commit. Only a commit the orchestrator made ITSELF with
            # its shell counts: the head it started from is the previous
            # handoff's, not an edit (found live, m-6e185666cff0: running pytest
            # marked the tree dirty and the head fallback re-recorded the coder's
            # commit as an "orchestrator edit", so the rail asked for another audit)
            head = await head_sha(wt)
            sha = head if head and head not in (self._base_sha, self._start_head) else None
        self.dirty = False
        if sha is None:
            return None
        self._start_head = sha
        diff = await diff_base(wt, base=self._base_sha)
        artifact = {
            "kind": "coder_handoff",
            "branch": branch,
            "commit": sha,
            "base_sha": self._base_sha,
            "summary": note or "edits made by the orchestrator itself",
            "worktree": str(wt),
            "changed_files": changed_files(diff),
            "diff": diff[:100_000],
            "author": "orchestrator",
        }
        run = Run(
            id=rid,
            mission_id=self.mission.id,
            role=ORCHESTRATOR_EDIT_ROLE,
            step=EDIT_STEP,
            attempt=attempt,
            status=RunStatus.COMPLETED,
            artifact=artifact,
            context={"by": "orchestrator"},
        )
        await self.r._store.create_run(run)
        await self.r._store.update_run(rid, status=RunStatus.COMPLETED, artifact=artifact)
        # this commit is now the newest handoff: the next look starts from it
        self._on_branch = branch
        await self.r._bus.publish(
            EventRecord(
                mission_id=self.mission.id,
                run_id=rid,
                type=EventType.INFO,
                payload={
                    "note": f"orchestrator edit committed {sha[:10]}: it must be audited "
                    "before the mission can finish",
                    "actor": "orchestrator",
                },
            )
        )
        return await self.r._store.get_run(rid)
