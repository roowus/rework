"""SQLite StateStore: demo/test-grade backend.

One aiosqlite connection, WAL on, mission concurrency 1 expected (docs/design.md).
Postgres is the deployment backend; both must pass tests/conformance/test_store.py.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

import aiosqlite

from rework.kernel.state.migrations import COLUMN_MIGRATIONS, SCHEMA_VERSION, alter_sql
from rework.kernel.state.records import (
    MISSION_LIGHT_COLUMNS,
    WEEK_OFFSET_S,
    BudgetState,
    Charge,
    Chat,
    ChatMessage,
    Complaint,
    ComplaintKind,
    ComplaintStatus,
    EventRecord,
    EventType,
    Gate,
    GateKind,
    GateStatus,
    Mission,
    MissionStatus,
    Project,
    Run,
    RunStatus,
    bucket_label,
    check_priority,
    coerce_priority,
)
from rework.kernel.state.retry import retry_transient_methods
from rework.kernel.state.transitions import TERMINAL, sources

_DDL = """
CREATE TABLE IF NOT EXISTS missions (
    id TEXT PRIMARY KEY,
    objective TEXT NOT NULL,
    repo_path TEXT,
    repo_origin TEXT,
    project_id TEXT,
    chat_id TEXT,
    title TEXT,
    status TEXT NOT NULL,
    priority TEXT NOT NULL DEFAULT 'normal',
    plan TEXT,
    result TEXT,
    transient_crash_count INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    settings TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    mission_id TEXT NOT NULL,
    role TEXT NOT NULL,
    step TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    status TEXT NOT NULL,
    model_ref TEXT,
    context TEXT,
    artifact TEXT,
    escalation TEXT,
    redirect TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_mission ON runs(mission_id);
CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status);
CREATE TABLE IF NOT EXISTS loop_state (
    run_id TEXT PRIMARY KEY,
    turns INTEGER NOT NULL,
    messages TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS gates (
    id TEXT PRIMARY KEY,
    mission_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    question TEXT NOT NULL,
    status TEXT NOT NULL,
    decision_note TEXT,
    decision TEXT,
    spec TEXT,
    for_run TEXT,
    created_at REAL NOT NULL,
    decided_at REAL
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    mission_id TEXT,
    run_id TEXT,
    type TEXT NOT NULL,
    payload TEXT,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_mission ON events(mission_id, seq);
CREATE TABLE IF NOT EXISTS charges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mission_id TEXT,
    run_id TEXT,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_charges_mission ON charges(mission_id);
CREATE TABLE IF NOT EXISTS daemon_lock (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    owner TEXT NOT NULL,
    heartbeat_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS delivery_lock (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    owner TEXT NOT NULL,
    heartbeat_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS complaints (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    source_mission_id TEXT,
    source_run_id TEXT,
    source_role TEXT,
    summary TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '[]',
    suggestion TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_complaints_status ON complaints(status);
CREATE TABLE IF NOT EXISTS chats (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    project_id TEXT,
    model_id TEXT,
    effort TEXT,
    mission_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chats_updated ON chats(updated_at);
CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL,
    role TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '{}',
    display TEXT NOT NULL DEFAULT '',
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_messages_chat ON chat_messages(chat_id, id);
-- newest-message-per-chat (list_chats ordering): an index-only MAX(ts) probe
CREATE INDEX IF NOT EXISTS idx_chat_messages_chat_ts ON chat_messages(chat_id, ts);
"""


def _j(value: dict[str, Any] | None) -> str | None:
    return json.dumps(value) if value is not None else None


def _uj(value: str | None) -> dict[str, Any]:
    return json.loads(value) if value else {}


class _OpLock:
    """asyncio.Lock, reentrant within one task (same shape as the Postgres store's).

    One aiosqlite connection is shared by every task of a process, so a public
    call must not have another task's statements land in the middle of the
    transaction it opened: they would be committed or rolled back with it.
    aiossqlite serialises statements, not methods, so the method is the unit
    that needs the lock. Nested public calls (update_mission -> get_mission)
    re-enter, which is safe and keeps the outer transaction.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task[Any] | None = None

    @property
    def held(self) -> bool:
        return self._owner is asyncio.current_task()

    async def __aenter__(self) -> None:
        me = asyncio.current_task()
        if self._owner is me:
            return
        await self._lock.acquire()
        self._owner = me

    async def __aexit__(self, *exc: object) -> None:
        if self._owner is asyncio.current_task():
            self._owner = None
            self._lock.release()


def _atomic[T](method: Callable[..., Awaitable[T]]) -> Callable[..., Awaitable[T]]:
    """Run one public store call as ONE explicit transaction.

    The connection is opened in autocommit (`isolation_level=None` in
    `open_sqlite`), so without this every `execute()` commits on its own: a
    method that runs three statements has already stored two of them when the
    third or the commit fails. The retry seam replays the whole method body, so
    that half-applied work would be applied twice (a duplicate chat message,
    mission, event or charge). BEGIN before the body and commit once after it
    makes an attempt atomic: the rollback on a failed attempt discards exactly
    what that attempt wrote, and the next attempt starts from the state before
    the call. Plain BEGIN (deferred), so a read-only method still holds only a
    read lock for its short life; the write methods that need write intent take
    it up front with their existing `UPDATE chats SET id = id` statement.
    """

    @functools.wraps(method)
    async def wrapper(self: SqliteStore, *args: Any, **kwargs: Any) -> T:
        if self._op_lock.held:  # a nested public call joins the outer transaction
            return await method(self, *args, **kwargs)
        async with self._op_lock:
            if self._db.in_transaction:  # left open by an interrupted call
                await self._db.rollback()
            await self._db.execute("BEGIN")
            try:
                result: T = await method(self, *args, **kwargs)
                await self._db.commit()
            except BaseException:
                try:
                    await self._db.rollback()
                except Exception:  # never mask the caller's error: the seam retries
                    pass
                raise
            return result

    return wrapper


def _atomic_methods[T](cls: type[T]) -> type[T]:
    """Class decorator: one explicit transaction per public call (see `_atomic`).

    Applied BEFORE `retry_transient_methods`, so the retry wraps the transaction:
    each attempt gets its own clean BEGIN, and only the successful attempt is
    committed. `aclose` is skipped: committing after closing the connection
    would fail.
    """
    for name, value in list(vars(cls).items()):
        if name == "aclose" or name.startswith("_") or not inspect.iscoroutinefunction(value):
            continue
        setattr(cls, name, _atomic(value))
    return cls


@retry_transient_methods(cleanup="_rollback")
@_atomic_methods
class SqliteStore:
    """Async SQLite StateStore. Open with `open_sqlite(path)`.

    Every public method carries the shared transient-error retry (deadlock /
    serialization class in Postgres terms, `database is locked` in sqlite's):
    the class decorator is the seam, since this store has no single wrapper.
    Nested calls share the outer attempt's budget.

    Each public call is also one explicit transaction (`_atomic`), because this
    connection runs in autocommit and sqlite reports its transient error at
    COMMIT time, after the DML of that call has already been applied. The
    attempt's rollback comes from `_rollback`, the cleanup the retry seam runs
    between attempts, and from `_atomic` for any failure the retry does not
    repeat.
    """

    def __init__(self, db: aiosqlite.Connection) -> None:
        self._db = db
        self._op_lock = _OpLock()

    async def aclose(self) -> None:
        await self._db.close()

    async def _rollback(self) -> None:
        """Discard the aborted attempt's transaction (the retry seam's cleanup)."""
        await self._db.rollback()

    # -- internal helpers ---------------------------------------------------
    async def _fetch_one(self, sql: str, params: tuple[Any, ...]) -> aiosqlite.Row | None:
        async with self._db.execute(sql, params) as cur:
            return await cur.fetchone()

    async def _fetch_all(self, sql: str, params: tuple[Any, ...]) -> list[aiosqlite.Row]:
        async with self._db.execute(sql, params) as cur:
            return list(await cur.fetchall())

    @staticmethod
    def _mission(row: aiosqlite.Row) -> Mission:
        return Mission(
            id=row["id"],
            objective=row["objective"],
            repo_path=row["repo_path"],
            repo_origin=row["repo_origin"],
            project_id=row["project_id"],
            chat_id=row["chat_id"],
            title=row["title"],
            status=MissionStatus(row["status"]),
            priority=coerce_priority(row["priority"]),
            plan=_uj(row["plan"]) or None,
            result=_uj(row["result"]) or None,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _mission_light(row: aiosqlite.Row) -> Mission:
        # plan/result were not selected: None, and `light` says so
        return Mission(
            id=row["id"],
            objective=row["objective"],
            repo_path=row["repo_path"],
            project_id=row["project_id"],
            chat_id=row["chat_id"],
            title=row["title"],
            status=MissionStatus(row["status"]),
            priority=coerce_priority(row["priority"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            light=True,
        )

    @staticmethod
    def _project(row: aiosqlite.Row) -> Project:
        return Project(
            id=row["id"],
            name=row["name"],
            settings=_uj(row["settings"]),
            created_at=row["created_at"],
        )

    @staticmethod
    def _run(row: aiosqlite.Row) -> Run:
        return Run(
            id=row["id"],
            mission_id=row["mission_id"],
            role=row["role"],
            step=row["step"],
            attempt=row["attempt"],
            status=RunStatus(row["status"]),
            model_ref=_uj(row["model_ref"]),
            context=_uj(row["context"]),
            artifact=_uj(row["artifact"]) or None,
            escalation=_uj(row["escalation"]) or None,
            redirect=row["redirect"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _gate(row: aiosqlite.Row) -> Gate:
        return Gate(
            id=row["id"],
            mission_id=row["mission_id"],
            kind=GateKind(row["kind"]),
            question=row["question"],
            status=GateStatus(row["status"]),
            decision_note=row["decision_note"],
            decision=_uj(row["decision"]) or None,
            spec=_uj(row["spec"]) or None,
            for_run=row["for_run"],
            created_at=row["created_at"],
            decided_at=row["decided_at"],
        )

    # -- missions -----------------------------------------------------------
    async def create_mission(self, mission: Mission) -> Mission:
        check_priority(mission.priority)
        await self._db.execute(
            "INSERT INTO missions (id, objective, repo_path, repo_origin, project_id,"
            " chat_id, title, status, priority, plan, result, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                mission.id,
                mission.objective,
                mission.repo_path,
                mission.repo_origin,
                mission.project_id,
                mission.chat_id,
                mission.title,
                mission.status.value,
                mission.priority,
                _j(mission.plan),
                _j(mission.result),
                mission.created_at,
                mission.updated_at,
            ),
        )
        return mission

    async def get_mission(self, mission_id: str) -> Mission | None:
        row = await self._fetch_one("SELECT * FROM missions WHERE id = ?", (mission_id,))
        return self._mission(row) if row else None

    async def update_mission(
        self,
        mission_id: str,
        *,
        status: MissionStatus | None = None,
        plan: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
        repo_path: str | None = None,
        project_id: str | None = None,
        priority: str | None = None,
    ) -> Mission | None:
        sets: list[str] = []
        params: list[Any] = []
        if status is not None:
            sets.append("status = ?")
            params.append(status.value)
        if plan is not None:
            sets.append("plan = ?")
            params.append(_j(plan))
        if result is not None:
            sets.append("result = ?")
            params.append(_j(result))
        if repo_path is not None:
            sets.append("repo_path = ?")
            params.append(repo_path)
        if project_id is not None:
            sets.append("project_id = ?")
            params.append(project_id)
        if priority is not None:
            check_priority(priority)
            sets.append("priority = ?")
            params.append(priority)
        if not sets:
            return await self.get_mission(mission_id)
        sets.append("updated_at = ?")
        params.append(time.time())
        params.append(mission_id)
        await self._db.execute(f"UPDATE missions SET {', '.join(sets)} WHERE id = ?", tuple(params))
        return await self.get_mission(mission_id)

    async def _insert_status_event(self, mission_id: str, prior: str, to: MissionStatus) -> None:
        """STATUS_CHANGED, in the same transaction as the move (_atomic)."""
        if prior == to.value:
            return
        await self.append_event(
            EventRecord(
                mission_id=mission_id,
                type=EventType.STATUS_CHANGED,
                payload={"from": prior, "to": to.value},
            )
        )

    async def transition_mission(
        self,
        mission_id: str,
        to: MissionStatus,
        *,
        from_: frozenset[MissionStatus] | set[MissionStatus] | None = None,
        result: dict[str, Any] | None = None,
    ) -> Mission | None:
        allowed = sorted(s.value for s in (from_ if from_ is not None else sources(to)))
        if not allowed:
            return None
        before = await self._fetch_one("SELECT status FROM missions WHERE id = ?", (mission_id,))
        prior = str(before["status"]) if before is not None else ""
        sets = ["status = ?", "updated_at = ?"]
        params: list[Any] = [to.value, time.time()]
        if result is not None:
            sets.append("result = ?")
            params.append(_j(result))
        marks = ", ".join("?" for _ in allowed)
        row = await self._fetch_one(
            f"UPDATE missions SET {', '.join(sets)} WHERE id = ? AND status IN ({marks})"
            " RETURNING *",
            (*params, mission_id, *allowed),
        )
        if row is None:
            return None
        await self._insert_status_event(mission_id, prior, to)
        if to in TERMINAL:
            # same transaction (_atomic): a finished mission answers nothing, so
            # its open gates close with it (see the Postgres store's note)
            await self._db.execute(
                "UPDATE gates SET status = 'rejected', decided_at = ?,"
                " decision_note = COALESCE(decision_note, 'closed: the mission ended')"
                " WHERE mission_id = ? AND status = 'open'",
                (time.time(), mission_id),
            )
        return self._mission(row)

    # -- agent loop transcript (ADR 0020): durable per turn, any host resumes --
    async def save_loop_state(
        self, run_id: str, turns: int, messages: list[dict[str, Any]]
    ) -> None:
        await self._db.execute(
            "INSERT INTO loop_state (run_id, turns, messages, updated_at) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(run_id) DO UPDATE SET turns = EXCLUDED.turns,"
            " messages = EXCLUDED.messages, updated_at = EXCLUDED.updated_at",
            (run_id, turns, json.dumps(messages, default=str), time.time()),
        )

    async def load_loop_state(self, run_id: str) -> tuple[int, list[dict[str, Any]]] | None:
        row = await self._fetch_one(
            "SELECT turns, messages FROM loop_state WHERE run_id = ?", (run_id,)
        )
        if row is None:
            return None
        return int(row["turns"]), list(json.loads(row["messages"]) or [])

    async def clear_loop_state(self, run_id: str) -> None:
        await self._db.execute("DELETE FROM loop_state WHERE run_id = ?", (run_id,))

    # -- transient crash counter -------------------------------------------
    # One statement each, committed: a counter bump must survive the crash it
    # is counting. Mission does not carry the field (SELECT * is unaffected).
    async def increment_transient_crash_count(self, mission_id: str) -> int:
        """Bump and return the mission's transient crash count (0 if no row)."""
        row = await self._fetch_one(
            "UPDATE missions SET transient_crash_count = transient_crash_count + 1"
            " WHERE id = ? RETURNING transient_crash_count",
            (mission_id,),
        )
        return int(row["transient_crash_count"]) if row else 0

    async def reset_transient_crash_count(self, mission_id: str) -> None:
        """Zero the mission's transient crash count (fresh dispatch, terminal)."""
        await self._db.execute(
            "UPDATE missions SET transient_crash_count = 0 WHERE id = ?", (mission_id,)
        )

    async def list_missions(
        self,
        status: MissionStatus | None = None,
        limit: int = 50,
        chat_id: str | None = None,
    ) -> list[Mission]:
        where: list[str] = []
        params: list[Any] = []
        if status is not None:
            where.append("status = ?")
            params.append(status.value)
        if chat_id is not None:
            where.append("chat_id = ?")
            params.append(chat_id)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        params.append(limit)
        rows = await self._fetch_all(
            f"SELECT * FROM missions{clause} ORDER BY created_at DESC LIMIT ?", tuple(params)
        )
        return [self._mission(r) for r in rows]

    async def list_missions_light(
        self,
        status: MissionStatus | None = None,
        limit: int = 200,
        chat_id: str | None = None,
    ) -> list[Mission]:
        where: list[str] = []
        params: list[Any] = []
        if status is not None:
            where.append("status = ?")
            params.append(status.value)
        if chat_id is not None:
            where.append("chat_id = ?")
            params.append(chat_id)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        params.append(limit)
        rows = await self._fetch_all(
            f"SELECT {MISSION_LIGHT_COLUMNS} FROM missions{clause} "
            "ORDER BY created_at DESC LIMIT ?",
            tuple(params),
        )
        return [self._mission_light(r) for r in rows]

    async def next_pending_missions(self, limit: int = 100) -> list[Mission]:
        """Pending missions in pickup order: high priority first, oldest first
        within a level. The TUI list stays created_at DESC (newest on top, what
        people browse); this is the daemon's queue, where an old mission must
        not starve behind newer ones."""
        rows = await self._fetch_all(
            "SELECT * FROM missions WHERE status = ?"
            " ORDER BY CASE priority WHEN 'high' THEN 0 ELSE 1 END, created_at ASC, id ASC"
            " LIMIT ?",
            (MissionStatus.PENDING.value, limit),
        )
        return [self._mission(r) for r in rows]

    # -- projects (ADR 0005) --------------------------------------------------
    async def create_project(self, project: Project) -> Project:
        await self._db.execute(
            "INSERT INTO projects (id, name, settings, created_at) VALUES (?, ?, ?, ?)",
            (project.id, project.name, _j(project.settings) or "{}", project.created_at),
        )
        return project

    async def get_project(self, project_id: str) -> Project | None:
        row = await self._fetch_one("SELECT * FROM projects WHERE id = ?", (project_id,))
        return self._project(row) if row else None

    async def update_project(
        self, project_id: str, *, name: str | None = None, settings: dict[str, Any] | None = None
    ) -> Project | None:
        sets: list[str] = []
        params: list[Any] = []
        if name is not None:
            sets.append("name = ?")
            params.append(name)
        if settings is not None:
            sets.append("settings = ?")
            params.append(_j(settings) or "{}")
        if not sets:
            return await self.get_project(project_id)
        params.append(project_id)
        await self._db.execute(f"UPDATE projects SET {', '.join(sets)} WHERE id = ?", tuple(params))
        return await self.get_project(project_id)

    async def list_projects(self, limit: int = 100) -> list[Project]:
        rows = await self._fetch_all(
            "SELECT * FROM projects ORDER BY created_at DESC LIMIT ?", (limit,)
        )
        return [self._project(r) for r in rows]

    # -- runs -----------------------------------------------------------------
    async def create_run(self, run: Run) -> Run:
        """Idempotent on run.id: re-dispatch after a crash returns the stored row."""
        await self._db.execute(
            "INSERT OR IGNORE INTO runs (id, mission_id, role, step, attempt, status,"
            " model_ref, context, artifact, escalation, redirect, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run.id,
                run.mission_id,
                run.role,
                run.step,
                run.attempt,
                run.status.value,
                _j(run.model_ref),
                _j(run.context),
                _j(run.artifact),
                _j(run.escalation),
                run.redirect,
                run.created_at,
                run.updated_at,
            ),
        )
        existing = await self.get_run(run.id)
        assert existing is not None
        return existing

    async def get_run(self, run_id: str) -> Run | None:
        row = await self._fetch_one("SELECT * FROM runs WHERE id = ?", (run_id,))
        return self._run(row) if row else None

    async def update_run(
        self,
        run_id: str,
        *,
        status: RunStatus | None = None,
        model_ref: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        artifact: dict[str, Any] | None = None,
        escalation: dict[str, Any] | None = None,
        redirect: str | None = None,
    ) -> Run | None:
        sets: list[str] = []
        params: list[Any] = []
        if status is not None:
            sets.append("status = ?")
            params.append(status.value)
        if model_ref is not None:
            sets.append("model_ref = ?")
            params.append(_j(model_ref))
        if context is not None:
            sets.append("context = ?")
            params.append(_j(context))
        if artifact is not None:
            sets.append("artifact = ?")
            params.append(_j(artifact))
        if escalation is not None:
            sets.append("escalation = ?")
            params.append(_j(escalation))
        if redirect is not None:
            sets.append("redirect = ?")
            params.append(redirect)
        if not sets:
            return await self.get_run(run_id)
        sets.append("updated_at = ?")
        params.append(time.time())
        params.append(run_id)
        await self._db.execute(f"UPDATE runs SET {', '.join(sets)} WHERE id = ?", tuple(params))
        return await self.get_run(run_id)

    async def list_runs(self, mission_id: str) -> list[Run]:
        rows = await self._fetch_all(
            "SELECT * FROM runs WHERE mission_id = ? ORDER BY created_at", (mission_id,)
        )
        return [self._run(r) for r in rows]

    async def list_runs_by_status(self, status: RunStatus) -> list[Run]:
        rows = await self._fetch_all(
            "SELECT * FROM runs WHERE status = ? ORDER BY created_at", (status.value,)
        )
        return [self._run(r) for r in rows]

    # -- gates ------------------------------------------------------------------
    async def create_gate(
        self, gate: Gate, *, event: EventRecord | None = None, park_mission: bool = False
    ) -> Gate:
        # one transaction (_atomic): the row, its GATE_OPENED event and the
        # mission's RUNNING -> AWAITING_GATE move commit together or not at all
        await self._insert_gate(gate)
        if park_mission:
            await self._db.execute(
                "UPDATE missions SET status = ?, updated_at = ? WHERE id = ? AND status = ?",
                (
                    MissionStatus.AWAITING_GATE.value,
                    time.time(),
                    gate.mission_id,
                    MissionStatus.RUNNING.value,
                ),
            )
        if event is not None:
            await self.append_event(event)
        return gate

    async def _insert_gate(self, gate: Gate) -> None:
        await self._db.execute(
            "INSERT INTO gates (id, mission_id, kind, question, status, decision_note,"
            " decision, spec, for_run, created_at, decided_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                gate.id,
                gate.mission_id,
                gate.kind.value,
                gate.question,
                gate.status.value,
                gate.decision_note,
                _j(gate.decision),
                _j(gate.spec),
                gate.for_run,
                gate.created_at,
                gate.decided_at,
            ),
        )

    async def get_gate(self, gate_id: str) -> Gate | None:
        row = await self._fetch_one("SELECT * FROM gates WHERE id = ?", (gate_id,))
        return self._gate(row) if row else None

    async def decide_gate(
        self,
        gate_id: str,
        approved: bool,
        note: str | None = None,
        decision: dict[str, Any] | None = None,
        send_back: bool = False,
        event: EventRecord | None = None,
    ) -> Gate | None:
        cur = await self._db.execute(
            "UPDATE gates SET status = ?, decision_note = ?, decision = ?, decided_at = ?"
            " WHERE id = ? AND status = ?",
            (
                GateStatus.SENT_BACK.value
                if send_back
                else (GateStatus.APPROVED.value if approved else GateStatus.REJECTED.value),
                note,
                _j(decision),
                time.time(),
                gate_id,
                GateStatus.OPEN.value,
            ),
        )
        # the event only when THIS call decided it, in the same transaction
        if event is not None and cur.rowcount > 0:
            await self.append_event(event)
        return await self.get_gate(gate_id)

    async def set_gate_question(self, gate_id: str, question: str) -> Gate | None:
        """Re-word an OPEN gate in place; a decided row is left alone."""
        await self._db.execute(
            "UPDATE gates SET question = ? WHERE id = ? AND status = ?",
            (question, gate_id, GateStatus.OPEN.value),
        )
        await self._db.commit()
        return await self.get_gate(gate_id)

    async def list_open_gates(self, mission_id: str | None = None) -> list[Gate]:
        if mission_id is not None:
            rows = await self._fetch_all(
                "SELECT * FROM gates WHERE status = ? AND mission_id = ? ORDER BY created_at",
                (GateStatus.OPEN.value, mission_id),
            )
        else:
            rows = await self._fetch_all(
                "SELECT * FROM gates WHERE status = ? ORDER BY created_at",
                (GateStatus.OPEN.value,),
            )
        return [self._gate(r) for r in rows]

    async def list_gates(self, mission_id: str | None = None) -> list[Gate]:
        """Every gate for the mission, any status, oldest first."""
        if mission_id is not None:
            rows = await self._fetch_all(
                "SELECT * FROM gates WHERE mission_id = ? ORDER BY created_at",
                (mission_id,),
            )
        else:
            rows = await self._fetch_all("SELECT * FROM gates ORDER BY created_at", ())
        return [self._gate(r) for r in rows]

    # -- events ---------------------------------------------------------------------
    async def append_event(self, event: EventRecord) -> EventRecord:
        cur = await self._db.execute(
            "INSERT INTO events (mission_id, run_id, type, payload, ts) VALUES (?, ?, ?, ?, ?)",
            (
                event.mission_id,
                event.run_id,
                event.type.value,
                _j(event.payload) or "{}",
                event.ts,
            ),
        )
        event.seq = cur.lastrowid
        return event

    async def events_since(
        self,
        seq: int = 0,
        mission_id: str | None = None,
        limit: int = 500,
        *,
        newest_first: bool = False,
    ) -> list[EventRecord]:
        order = "DESC" if newest_first else "ASC"
        if mission_id is not None:
            rows = await self._fetch_all(
                f"SELECT * FROM events WHERE seq > ? AND mission_id = ? ORDER BY seq {order}"
                " LIMIT ?",
                (seq, mission_id, limit),
            )
        else:
            rows = await self._fetch_all(
                f"SELECT * FROM events WHERE seq > ? ORDER BY seq {order} LIMIT ?", (seq, limit)
            )
        if newest_first:
            rows.reverse()  # one window, still oldest-first for the caller
        return [
            EventRecord(
                seq=r["seq"],
                mission_id=r["mission_id"],
                run_id=r["run_id"],
                type=EventType(r["type"]),
                payload=_uj(r["payload"]),
                ts=r["ts"],
            )
            for r in rows
        ]

    # -- ledger ------------------------------------------------------------------------
    async def charge(self, charge: Charge) -> None:
        await self._db.execute(
            "INSERT INTO charges (mission_id, run_id, model, input_tokens, output_tokens,"
            " cached_tokens, cost_usd, ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                charge.mission_id,
                charge.run_id,
                charge.model,
                charge.input_tokens,
                charge.output_tokens,
                charge.cached_tokens,
                charge.cost_usd,
                charge.ts,
            ),
        )

    async def run_charges(self, run_id: str) -> list[Charge]:
        rows = await self._fetch_all(
            "SELECT * FROM charges WHERE run_id = ? ORDER BY ts", (run_id,)
        )
        return [
            Charge(
                mission_id=r["mission_id"],
                run_id=r["run_id"],
                model=r["model"],
                input_tokens=r["input_tokens"],
                output_tokens=r["output_tokens"],
                cached_tokens=r["cached_tokens"],
                cost_usd=r["cost_usd"],
                ts=r["ts"],
            )
            for r in rows
        ]

    async def spend_by_model(self, mission_id: str | None = None) -> list[dict[str, Any]]:
        """Ledger grouped by model (optionally scoped to one mission)."""
        sql = (
            "SELECT model, COUNT(*) AS calls,"
            " COALESCE(SUM(input_tokens), 0) AS input_tokens,"
            " COALESCE(SUM(output_tokens), 0) AS output_tokens,"
            " COALESCE(SUM(cost_usd), 0.0) AS cost_usd"
            " FROM charges"
        )
        params: tuple[Any, ...] = ()
        if mission_id is not None:
            sql += " WHERE mission_id = ?"
            params = (mission_id,)
        sql += " GROUP BY model ORDER BY cost_usd DESC"
        rows = await self._fetch_all(sql, params)
        return [dict(r) for r in rows]

    async def spend_history(
        self,
        *,
        bucket: str = "day",
        since: float | None = None,
        until: float | None = None,
        mission_id: str | None = None,
        group_by: str = "none",
    ) -> list[dict[str, Any]]:
        """Ledger as a time series (see StateStore.spend_history).

        SQLite has strftime but no date_trunc, so bucketing is done on the
        epoch column: secs/86400 for whole UTC days, /3600 for hours, and
        /604800 for weeks, shifted by WEEK_OFFSET_S so weeks start on Monday
        like Postgres' date_trunc('week').
        """
        if bucket not in ("day", "hour", "week", "total"):
            raise ValueError(f"unknown bucket {bucket!r}")
        if group_by not in ("none", "project", "role", "model"):
            raise ValueError(f"unknown group_by {group_by!r}")

        divisor = {"hour": 3600, "day": 86400, "week": 604800, "total": 0}[bucket]
        # Monday-anchored weeks, like Postgres' date_trunc (records.WEEK_OFFSET_S)
        offset = WEEK_OFFSET_S if bucket == "week" else 0.0
        group_expr = {
            "none": "''",
            "project": "COALESCE(m.project_id, '')",
            "role": "COALESCE(r.role, '')",
            "model": "c.model",
        }[group_by]

        sql = (
            "SELECT "
            + (
                "0 AS bucket"
                if divisor == 0
                else f"CAST((c.ts - {offset}) / {divisor} AS INTEGER) AS bucket"
            )
            + f", {group_expr} AS group_key,"
            " COUNT(*) AS calls,"
            " COALESCE(SUM(c.input_tokens), 0) AS input_tokens,"
            " COALESCE(SUM(c.output_tokens), 0) AS output_tokens,"
            " COALESCE(SUM(c.cost_usd), 0.0) AS cost_usd"
            " FROM charges c"
            " LEFT JOIN runs r ON r.id = c.run_id"
            " LEFT JOIN missions m ON m.id = c.mission_id"
            " WHERE 1 = 1"
        )
        params: list[Any] = []
        if since is not None:
            sql += " AND c.ts >= ?"
            params.append(since)
        if until is not None:
            sql += " AND c.ts < ?"
            params.append(until)
        if mission_id is not None:
            sql += " AND c.mission_id = ?"
            params.append(mission_id)
        sql += " GROUP BY bucket, group_key ORDER BY bucket, group_key"
        rows = await self._fetch_all(sql, tuple(params))
        return [
            {
                "bucket_start": float(r["bucket"]) * divisor + offset,
                "bucket_label": bucket_label(r["bucket"], bucket),
                "group_key": str(r["group_key"] or ""),
                "calls": int(r["calls"] or 0),
                "input_tokens": int(r["input_tokens"] or 0),
                "output_tokens": int(r["output_tokens"] or 0),
                "cost_usd": float(r["cost_usd"] or 0.0),
            }
            for r in rows
        ]

    # -- chats --------------------------------------------------------------
    @staticmethod
    def _chat(row: aiosqlite.Row) -> Chat:
        return Chat(
            id=row["id"],
            title=row["title"] or "",
            project_id=row["project_id"],
            model_id=row["model_id"],
            effort=row["effort"],
            mission_id=row["mission_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            last_message_at=row["last_message_at"] if "last_message_at" in row.keys() else None,
        )

    @staticmethod
    def _chat_message(row: aiosqlite.Row) -> ChatMessage:
        return ChatMessage(
            id=row["id"],
            chat_id=row["chat_id"],
            role=row["role"],
            body=_uj(row["body"]),
            display=row["display"] or "",
            ts=row["ts"],
        )

    async def create_chat(self, chat: Chat) -> Chat:
        await self._db.execute(
            "INSERT INTO chats (id, title, project_id, model_id, effort, mission_id,"
            " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                chat.id,
                chat.title,
                chat.project_id,
                chat.model_id,
                chat.effort,
                chat.mission_id,
                chat.created_at,
                chat.updated_at,
            ),
        )
        return chat

    async def get_chat(self, chat_id: str) -> Chat | None:
        row = await self._fetch_one("SELECT * FROM chats WHERE id = ?", (chat_id,))
        return self._chat(row) if row else None

    async def update_chat(
        self,
        chat_id: str,
        *,
        title: str | None = None,
        project_id: str | None = None,
        model_id: str | None = None,
        effort: str | None = None,
        mission_id: str | None = None,
    ) -> Chat | None:
        sets = ["updated_at = ?"]
        params: list[Any] = [time.time()]
        for column, value in (
            ("title", title),
            ("project_id", project_id),
            ("model_id", model_id),
            ("effort", effort),
            ("mission_id", mission_id),
        ):
            if value is not None:
                sets.append(f"{column} = ?")
                params.append(value)
        params.append(chat_id)
        await self._db.execute(f"UPDATE chats SET {', '.join(sets)} WHERE id = ?", tuple(params))
        return await self.get_chat(chat_id)

    async def list_chats(self, limit: int = 50, include_missions: bool = True) -> list[Chat]:
        # newest MESSAGE first (what the owner sees as "last active"), with
        # updated_at only as the tiebreaker and chats with no message last
        sql = (
            "SELECT c.*, (SELECT MAX(m.ts) FROM chat_messages m WHERE m.chat_id = c.id)"
            " AS last_message_at FROM chats c"
        )
        if not include_missions:
            sql += " WHERE c.mission_id IS NULL"
        sql += " ORDER BY last_message_at IS NULL, last_message_at DESC, c.updated_at DESC LIMIT ?"
        rows = await self._fetch_all(sql, (limit,))
        return [self._chat(r) for r in rows]

    # Lock order for chat writes: the chats row first, then chat_messages.
    # sqlite has no `SELECT ... FOR UPDATE`, so the write intent on chats is
    # taken with a no-op UPDATE on that row; on one shared file this is parity
    # with Postgres (which locks the row with FOR UPDATE), not a deadlock fix.
    async def delete_chat(self, chat_id: str) -> None:
        await self._db.execute("UPDATE chats SET id = id WHERE id = ?", (chat_id,))
        await self._db.execute("DELETE FROM chat_messages WHERE chat_id = ?", (chat_id,))
        await self._db.execute("DELETE FROM chats WHERE id = ?", (chat_id,))

    async def append_chat_message(self, message: ChatMessage) -> ChatMessage:
        await self._db.execute("UPDATE chats SET id = id WHERE id = ?", (message.chat_id,))
        cur = await self._db.execute(
            "INSERT INTO chat_messages (chat_id, role, body, display, ts) VALUES (?, ?, ?, ?, ?)",
            (message.chat_id, message.role, _j(message.body) or "{}", message.display, message.ts),
        )
        await self._db.execute(
            "UPDATE chats SET updated_at = ? WHERE id = ?", (message.ts, message.chat_id)
        )
        message_id = cur.lastrowid
        await cur.close()
        return message.model_copy(update={"id": message_id})

    async def chat_messages(self, chat_id: str) -> list[ChatMessage]:
        rows = await self._fetch_all(
            "SELECT * FROM chat_messages WHERE chat_id = ? ORDER BY id", (chat_id,)
        )
        return [self._chat_message(r) for r in rows]

    async def chat_messages_max_id(self, chat_id: str) -> int:
        # idx_chat_messages_chat(chat_id, id) makes this an index probe
        row = await self._fetch_one(
            "SELECT COALESCE(MAX(id), 0) AS max_id FROM chat_messages WHERE chat_id = ?",
            (chat_id,),
        )
        assert row is not None
        return int(row["max_id"] or 0)

    async def chat_messages_since(self, chat_id: str, after_id: int) -> list[ChatMessage]:
        rows = await self._fetch_all(
            "SELECT * FROM chat_messages WHERE chat_id = ? AND id > ? ORDER BY id",
            (chat_id, after_id),
        )
        return [self._chat_message(r) for r in rows]

    async def chat_ids_with_messages(self, chat_ids: list[str]) -> set[str]:
        """One probe for the whole list (idx_chat_messages_chat covers it)."""
        ids = list(dict.fromkeys(chat_ids))
        if not ids:
            return set()
        marks = ", ".join("?" * len(ids))
        rows = await self._fetch_all(
            f"SELECT DISTINCT chat_id FROM chat_messages WHERE chat_id IN ({marks})",
            tuple(ids),
        )
        return {str(r["chat_id"]) for r in rows}

    async def chat_ids_with_conversation(self, chat_ids: list[str]) -> set[str]:
        """The subset holding at least one user or assistant message."""
        ids = list(dict.fromkeys(chat_ids))
        if not ids:
            return set()
        marks = ", ".join("?" * len(ids))
        rows = await self._fetch_all(
            "SELECT DISTINCT chat_id FROM chat_messages"
            f" WHERE role IN ('user', 'assistant') AND chat_id IN ({marks})",
            tuple(ids),
        )
        return {str(r["chat_id"]) for r in rows}

    async def mission_spend(self, mission_id: str) -> BudgetState:
        row = await self._fetch_one(
            "SELECT COALESCE(SUM(input_tokens), 0) AS i, COALESCE(SUM(output_tokens), 0) AS o,"
            " COALESCE(SUM(cached_tokens), 0) AS ch, COALESCE(SUM(cost_usd), 0.0) AS c"
            " FROM charges WHERE mission_id = ?",
            (mission_id,),
        )
        assert row is not None
        return BudgetState(
            input_tokens=row["i"],
            output_tokens=row["o"],
            cached_tokens=row["ch"],
            spent_usd=row["c"],
        )

    # -- leader lock (atomic upsert: the read-then-write version let two daemons
    # both pass the stale check and both win; M3 hardening) ------------------------------
    async def acquire_lock(self, owner: str, stale_after_s: float = 60.0) -> bool:
        now = time.time()
        cur = await self._db.execute(
            "INSERT INTO daemon_lock (id, owner, heartbeat_at) VALUES (1, ?, ?)"
            " ON CONFLICT(id) DO UPDATE SET"
            " owner = EXCLUDED.owner, heartbeat_at = EXCLUDED.heartbeat_at"
            " WHERE daemon_lock.owner = EXCLUDED.owner"
            "    OR daemon_lock.heartbeat_at <= ?",
            (owner, now, now - stale_after_s),
        )
        return cur.rowcount > 0

    async def heartbeat_lock(self, owner: str) -> bool:
        cur = await self._db.execute(
            "UPDATE daemon_lock SET heartbeat_at = ? WHERE id = 1 AND owner = ?",
            (time.time(), owner),
        )
        return cur.rowcount > 0

    async def release_lock(self, owner: str) -> None:
        await self._db.execute("DELETE FROM daemon_lock WHERE id = 1 AND owner = ?", (owner,))

    # -- delivery lock (ADR 0013): one merge+push+PR at a time, across PROCESSES
    # (the daemon ships, and `rework retry-pr` may run from a laptop). Same
    # atomic-upsert contract as the leader lock above.
    async def acquire_delivery_lock(self, owner: str, stale_after_s: float = 120.0) -> bool:
        now = time.time()
        cur = await self._db.execute(
            "INSERT INTO delivery_lock (id, owner, heartbeat_at) VALUES (1, ?, ?)"
            " ON CONFLICT(id) DO UPDATE SET"
            " owner = EXCLUDED.owner, heartbeat_at = EXCLUDED.heartbeat_at"
            " WHERE delivery_lock.owner = EXCLUDED.owner"
            "    OR delivery_lock.heartbeat_at <= ?",
            (owner, now, now - stale_after_s),
        )
        return cur.rowcount > 0

    async def heartbeat_delivery_lock(self, owner: str) -> bool:
        cur = await self._db.execute(
            "UPDATE delivery_lock SET heartbeat_at = ? WHERE id = 1 AND owner = ?",
            (time.time(), owner),
        )
        return cur.rowcount > 0

    async def release_delivery_lock(self, owner: str) -> None:
        await self._db.execute("DELETE FROM delivery_lock WHERE id = 1 AND owner = ?", (owner,))

    # -- complaints inbox (ADR 0004) ------------------------------------------------
    async def file_complaint(self, complaint: Complaint) -> Complaint:
        await self._db.execute(
            "INSERT OR REPLACE INTO complaints"
            " (id, kind, source_mission_id, source_run_id, source_role, summary, detail,"
            "  evidence, suggestion, status, created_at, reports, last_seen_at,"
            "  duplicate_of, resolution, issue_url)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                complaint.id,
                complaint.kind.value,
                complaint.source_mission_id,
                complaint.source_run_id,
                complaint.source_role,
                complaint.summary,
                complaint.detail,
                json.dumps(complaint.evidence),
                complaint.suggestion,
                complaint.status.value,
                complaint.created_at,
                complaint.reports,
                complaint.last_seen_at,
                complaint.duplicate_of,
                complaint.resolution,
                complaint.issue_url,
            ),
        )
        return complaint

    async def list_complaints(
        self,
        status: ComplaintStatus | None = None,
        kind: ComplaintKind | None = None,
        limit: int = 100,
    ) -> list[Complaint]:
        sql = "SELECT * FROM complaints"
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind.value)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        return [self._complaint(row) for row in await self._fetch_all(sql, tuple(params))]

    async def update_complaint(
        self,
        complaint_id: str,
        *,
        status: ComplaintStatus | None = None,
        resolution: str | None = None,
        issue_url: str | None = None,
        duplicate_of: str | None = None,
    ) -> Complaint | None:
        sets: list[str] = []
        params: list[Any] = []
        for column, value in (
            ("status", status.value if status is not None else None),
            ("resolution", resolution),
            ("issue_url", issue_url),
            ("duplicate_of", duplicate_of),
        ):
            if value is not None:
                sets.append(f"{column} = ?")
                params.append(value)
        if sets:
            params.append(complaint_id)
            await self._db.execute(
                f"UPDATE complaints SET {', '.join(sets)} WHERE id = ?", tuple(params)
            )
        return await self._get_complaint(complaint_id)

    async def add_complaint_report(
        self, complaint_id: str, evidence: list[str], *, max_evidence: int = 40
    ) -> Complaint | None:
        current = await self._get_complaint(complaint_id)
        if current is None:
            return None
        merged = list(current.evidence)
        for item in evidence:
            if item and item not in merged:
                merged.append(item)
        await self._db.execute(
            "UPDATE complaints SET reports = reports + 1, last_seen_at = ?, evidence = ?"
            " WHERE id = ?",
            (time.time(), json.dumps(merged[-max_evidence:]), complaint_id),
        )
        return await self._get_complaint(complaint_id)

    async def get_complaint(self, complaint_id: str) -> Complaint | None:
        return await self._get_complaint(complaint_id)

    async def _get_complaint(self, complaint_id: str) -> Complaint | None:
        row = await self._fetch_one("SELECT * FROM complaints WHERE id = ?", (complaint_id,))
        return self._complaint(row) if row is not None else None

    @staticmethod
    def _complaint(row: aiosqlite.Row) -> Complaint:
        return Complaint(
            id=row["id"],
            kind=ComplaintKind(row["kind"]),
            source_mission_id=row["source_mission_id"],
            source_run_id=row["source_run_id"],
            source_role=row["source_role"],
            summary=row["summary"],
            detail=row["detail"],
            evidence=json.loads(row["evidence"]),
            suggestion=row["suggestion"],
            status=ComplaintStatus(row["status"]),
            created_at=row["created_at"],
            reports=int(row["reports"] or 1),
            last_seen_at=row["last_seen_at"],
            duplicate_of=row["duplicate_of"],
            resolution=row["resolution"] or "",
            issue_url=row["issue_url"] or "",
        )


async def open_sqlite(path: str) -> SqliteStore:
    db = await aiosqlite.connect(path, isolation_level=None)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA journal_mode = WAL")
    await db.execute("PRAGMA foreign_keys = ON")
    # several connections share one file (store + per-run checkpointer
    # connections + second-store gate decisions): a writer hit by another
    # writer must WAIT its turn, not raise 'database is locked' (found live
    # on the slower CI runner); 10s is far above any held-write here
    await db.execute("PRAGMA busy_timeout = 10000")
    await db.executescript(_DDL)
    # migrations for databases created before a column existed: the ONE list
    # both backends share (kernel/state/migrations.py)
    for table, column, definition in COLUMN_MIGRATIONS:
        cols = await db.execute(f"PRAGMA table_info({table})")
        if column not in {row[1] for row in await cols.fetchall()}:
            await db.execute(alter_sql(table, column, definition))
    await db.execute(
        "CREATE TABLE IF NOT EXISTS schema_version (id INTEGER PRIMARY KEY CHECK (id = 1),"
        " version INTEGER NOT NULL)"
    )
    await db.execute(
        "INSERT INTO schema_version (id, version) VALUES (1, ?)"
        " ON CONFLICT(id) DO UPDATE SET version = MAX(version, EXCLUDED.version)",
        (SCHEMA_VERSION,),
    )
    await db.commit()
    return SqliteStore(db)
