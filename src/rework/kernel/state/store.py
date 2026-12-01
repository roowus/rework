"""StateStore: the seam everything else in rework is written against.

Two implementations (sqlite: demo/test-grade; postgres: deployment-grade) must both
pass tests/conformance/test_store.py. The store is the single source of truth:
in-process queues and caches are latency optimizations only (CLAUDE.md rule 3).
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from rework.kernel.state.records import (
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
    GateStatus,
    Mission,
    MissionStatus,
    Project,
    Run,
    RunStatus,
)


@runtime_checkable
class StateStore(Protocol):
    """Async persistence for missions, runs, gates, events, charges, leader lock.
    runtime_checkable so pydantic can validate RoleBuildCtx.store by instance."""

    async def aclose(self) -> None: ...

    # -- missions ---------------------------------------------------------
    async def create_mission(self, mission: Mission) -> Mission: ...

    async def get_mission(self, mission_id: str) -> Mission | None: ...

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
    ) -> Mission | None: ...

    async def transition_mission(
        self,
        mission_id: str,
        to: MissionStatus,
        *,
        from_: frozenset[MissionStatus] | set[MissionStatus] | None = None,
        result: dict[str, Any] | None = None,
    ) -> Mission | None:
        """Compare-and-set the mission's status (kernel/state/transitions.py).

        One statement: the row moves to `to` ONLY while its status is still in
        `from_` (default: every status the transition table allows to reach
        `to`). Returns the updated row, or None when the mission is missing or
        in another status, which callers treat as "someone else moved it
        first" (an owner cancel, the daemon, another TUI). `result`, when
        given, is written in the same statement. A move to a TERMINAL status
        also closes the mission's still-open gates (rejected, "closed: the
        mission ended") in the same transaction."""
        ...

    # -- agent loop transcript (ADR 0020) ---------------------------------------
    async def save_loop_state(
        self, run_id: str, turns: int, messages: list[dict[str, Any]]
    ) -> None:
        """Upsert a role's agent-loop transcript after a turn. The loop is ONE
        graph node, so this is what lets a resumed run continue at its last
        turn instead of paying for every earlier one again, on any host."""
        ...

    async def load_loop_state(self, run_id: str) -> tuple[int, list[dict[str, Any]]] | None:
        """(turns, messages) saved for the run, or None."""
        ...

    async def clear_loop_state(self, run_id: str) -> None:
        """Drop the transcript once the loop finished (the artifact carries on)."""
        ...

    async def increment_transient_crash_count(self, mission_id: str) -> int:
        """Bump and return the mission's transient crash count (0 if no row)."""
        ...

    async def reset_transient_crash_count(self, mission_id: str) -> None:
        """Zero the mission's transient crash count (fresh dispatch, terminal)."""
        ...

    async def list_missions(
        self,
        status: MissionStatus | None = None,
        limit: int = 50,
        chat_id: str | None = None,
    ) -> list[Mission]: ...

    async def list_missions_light(
        self,
        status: MissionStatus | None = None,
        limit: int = 200,
        chat_id: str | None = None,
    ) -> list[Mission]:
        """list_missions without the heavy columns, for the TUI poll: plan and
        result are NOT selected (None, `light=True`) and objective is clipped to
        LIGHT_OBJECTIVE_CHARS. Same filters, order and limit as list_missions.
        Use get_mission for the full row."""
        ...

    async def next_pending_missions(self, limit: int = 100) -> list[Mission]:
        """Pending missions in PICKUP order: priority high first, then oldest
        first within a level. Not the browse order of list_missions (created_at
        DESC): an old pending mission must not starve behind newer ones."""

    # -- projects (ADR 0005) ------------------------------------------------
    async def create_project(self, project: Project) -> Project: ...

    async def get_project(self, project_id: str) -> Project | None: ...

    async def update_project(
        self, project_id: str, *, name: str | None = None, settings: dict[str, Any] | None = None
    ) -> Project | None: ...

    async def list_projects(self, limit: int = 100) -> list[Project]: ...

    # -- runs ---------------------------------------------------------------
    async def create_run(self, run: Run) -> Run:
        """Idempotent on run.id (deterministic ids make crash recovery safe)."""
        ...

    async def get_run(self, run_id: str) -> Run | None: ...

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
    ) -> Run | None: ...

    async def list_runs(self, mission_id: str) -> list[Run]: ...

    async def list_runs_by_status(self, status: RunStatus) -> list[Run]: ...

    # -- gates --------------------------------------------------------------
    async def create_gate(
        self, gate: Gate, *, event: EventRecord | None = None, park_mission: bool = False
    ) -> Gate:
        """Insert a gate. With `event`, its GATE_OPENED event is written in the
        SAME transaction; with `park_mission`, the mission moves RUNNING ->
        AWAITING_GATE in it too (compare-and-set: any other status is left).
        The row/event/status triple used to be three commits, and a reader (or
        a crash) could see one without the others."""
        ...

    async def get_gate(self, gate_id: str) -> Gate | None: ...

    async def decide_gate(
        self,
        gate_id: str,
        approved: bool,
        note: str | None = None,
        decision: dict[str, Any] | None = None,
        send_back: bool = False,
        event: EventRecord | None = None,
    ) -> Gate | None:
        """Resolve an open gate. `event` (GATE_DECIDED) is written in the same
        transaction, and only when this call is the one that decided it.
        `note` is for humans; `decision` is the TYPED answer handed to the
        paused role (None = the role receives a plain bool, as before). `send_back` marks the gate
        `sent_back` instead of approved/rejected (the third final-gate verdict:
        the mission returns to `running` with the owner's feedback)."""
        ...

    async def set_gate_question(self, gate_id: str, question: str) -> Gate | None:
        """Re-word an OPEN gate's question in place and hand the row back.

        Only a gate that is still OPEN may be re-worded: what a DECIDED gate
        says is the record of what the owner actually answered, so a refused
        write leaves that row untouched (and still returns it). The final
        gates use this to keep "audit verdict: ... (round N of M)" in step with
        the audit the mission really finished on, instead of the round that
        first opened the row."""
        ...

    async def list_open_gates(self, mission_id: str | None = None) -> list[Gate]: ...

    async def list_gates(self, mission_id: str | None = None) -> list[Gate]: ...

    # -- events ---------------------------------------------------------------
    async def append_event(self, event: EventRecord) -> EventRecord:
        """Assigns seq and persists; seq order is the attach/replay cursor."""
        ...

    async def events_since(
        self,
        seq: int = 0,
        mission_id: str | None = None,
        limit: int = 500,
        *,
        newest_first: bool = False,
    ) -> list[EventRecord]:
        """Events after `seq` (exclusive), oldest first.

        `newest_first` reads backwards instead: it returns the NEWEST `limit`
        matching events, still ordered oldest-first inside that window. A
        forward read stops at the oldest `limit` events, so on a mission with
        more events than one page it never reaches the end of the stream
        (finding #37: the finished card's tail was rebuilt from that stale
        window)."""
        ...

    # -- ledger -----------------------------------------------------------------
    async def charge(self, charge: Charge) -> None: ...

    async def mission_spend(self, mission_id: str) -> BudgetState: ...

    async def spend_by_model(self, mission_id: str | None = None) -> list[dict[str, Any]]:
        """Ledger grouped by model: tokens and cost, one row per model.

        The Cost tab's whole point is "what is this thing costing me", which the
        per-mission total cannot answer once more than one model is in play.
        Grouped in SQL rather than in the TUI so the tab never loads every
        charge row into the client."""
        ...

    async def run_charges(self, run_id: str) -> list[Charge]:
        """Per-run charge rows, oldest first: feeds the mechanical run_stats
        section stamped onto every report artifact."""
        ...

    async def spend_history(
        self,
        *,
        bucket: str = "day",
        since: float | None = None,
        until: float | None = None,
        mission_id: str | None = None,
        group_by: str = "none",
    ) -> list[dict[str, Any]]:
        """The ledger as a TIME SERIES — the one question a single total cannot
        answer: "am I spending faster this week than last?", or "which project
        or role is eating the budget?".

        bucket:   "day" | "hour" | "week" | "total"
        group_by: "none" | "project" | "role" | "model"
        Returns rows of {bucket_start (epoch float), bucket_label (str),
        group_key (str), calls, input_tokens, output_tokens, cost_usd},
        ordered oldest bucket first then group_key.

        `project` and `role` are not columns on `charges`; they are joined from
        missions (project_id) and runs (role) via charge.run_id. A charge with
        no run (the orchestrator chat, which is billed to a session before any
        mission exists) groups under "" — callers should label that "unattributed"
        rather than dropping it, or the totals silently fail to reconcile.
        """
        ...

    # -- chats (the orchestrator conversation; how missions get created) ------
    async def create_chat(self, chat: Chat) -> Chat:
        """Insert a chat. Returns the stored row."""
        ...

    async def get_chat(self, chat_id: str) -> Chat | None: ...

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
        """Patch a chat row; `updated_at` always moves."""
        ...

    async def list_chats(self, limit: int = 50, include_missions: bool = True) -> list[Chat]:
        """Chats newest-first. `include_missions=False` hides chats that already
        launched a mission (they are done as conversations); the default keeps
        everything so a chat can always be reopened."""
        ...

    async def delete_chat(self, chat_id: str) -> None:
        """Delete a chat and its messages."""
        ...

    async def append_chat_message(self, message: ChatMessage) -> ChatMessage: ...

    async def chat_messages(self, chat_id: str) -> list[ChatMessage]:
        """Full transcript, oldest first."""
        ...

    async def chat_messages_max_id(self, chat_id: str) -> int:
        """Highest message id in a chat (0 when empty). The table is append-only
        and indexed on (chat_id, id), so this is an O(log n) staleness check."""
        ...

    async def chat_messages_since(self, chat_id: str, after_id: int) -> list[ChatMessage]:
        """Transcript rows newer than `after_id`, oldest first."""
        ...

    async def chat_ids_with_messages(self, chat_ids: list[str]) -> set[str]:
        """The subset of `chat_ids` that has at least one message row.

        Batched on purpose: the Work list hides auto-created chats that never got
        a message, and asking per chat would be an N+1 over the whole list."""
        ...

    async def chat_ids_with_conversation(self, chat_ids: list[str]) -> set[str]:
        """The subset of `chat_ids` holding at least one `user` or `assistant`
        message. `note` (launch/owner notes) and `tool` rows do not count: a chat
        with only those is not a conversation. Batched like the probe above."""
        ...

    # -- leader lock (one daemon per database; atomic-upsert hardened in M3) --
    async def acquire_lock(self, owner: str, stale_after_s: float = 60.0) -> bool: ...

    async def heartbeat_lock(self, owner: str) -> bool: ...

    async def release_lock(self, owner: str) -> None: ...

    # -- delivery lock (ADR 0013): serialize merge+push+PR across processes --
    async def acquire_delivery_lock(self, owner: str, stale_after_s: float = 120.0) -> bool: ...

    async def heartbeat_delivery_lock(self, owner: str) -> bool: ...

    async def release_delivery_lock(self, owner: str) -> None: ...

    # -- complaints inbox (ADR 0004; table + tool landed early, clustering at M5) --
    async def file_complaint(self, complaint: Complaint) -> Complaint: ...

    async def list_complaints(
        self,
        status: ComplaintStatus | None = None,
        kind: ComplaintKind | None = None,
        limit: int = 100,
    ) -> list[Complaint]: ...

    async def update_complaint(
        self,
        complaint_id: str,
        *,
        status: ComplaintStatus | None = None,
        resolution: str | None = None,
        issue_url: str | None = None,
        duplicate_of: str | None = None,
    ) -> Complaint | None: ...

    async def get_complaint(self, complaint_id: str) -> Complaint | None: ...

    async def add_complaint_report(
        self, complaint_id: str, evidence: list[str], *, max_evidence: int = 40
    ) -> Complaint | None:
        """Another filing of the same problem: +1 report, its evidence appended
        (deduplicated, capped), last_seen_at moved. None when the row is gone."""
        ...


def gate_is_open(gate: Gate) -> bool:
    return gate.status == GateStatus.OPEN


def event(type_: EventType, **payload: Any) -> EventRecord:
    """Convenience constructor: `event(EventType.DONE, run_id=...)`."""
    return EventRecord(type=type_, payload=payload)
