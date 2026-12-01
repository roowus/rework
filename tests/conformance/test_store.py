"""StateStore conformance — every backend must pass this suite unchanged.

This is the contract that lets SQLite (demo/test) and Postgres (deployment)
swap freely behind the seam (docs/adr/0001).
"""

from __future__ import annotations

import asyncio
import os

import pytest

from rework.kernel.state.records import (
    BudgetState,
    Charge,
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
    new_id,
    run_id,
)
from rework.kernel.state.store import StateStore


async def test_mission_roundtrip(store: StateStore) -> None:
    m = Mission(id=new_id("m"), objective="fix the login bug", repo_path="/tmp/repo")
    created = await store.create_mission(m)
    assert created.id == m.id

    got = await store.get_mission(m.id)
    assert got is not None
    assert got.objective == "fix the login bug"
    assert got.status == MissionStatus.PENDING

    updated = await store.update_mission(
        m.id,
        status=MissionStatus.RUNNING,
        plan={"steps": [{"role": "investigator"}]},
        repo_path="/staged/on/daemon",
    )
    assert updated is not None
    assert updated.status == MissionStatus.RUNNING
    assert updated.plan == {"steps": [{"role": "investigator"}]}
    # the daemon records where IT staged/cloned the repo (ADR 0005)
    assert updated.repo_path == "/staged/on/daemon"

    assert await store.get_mission("missing") is None


async def test_list_missions_by_status(store: StateStore) -> None:
    a = await store.create_mission(Mission(id=new_id("m"), objective="a"))
    b = await store.create_mission(Mission(id=new_id("m"), objective="b"))
    await store.update_mission(b.id, status=MissionStatus.DONE)

    pending = await store.list_missions(status=MissionStatus.PENDING)
    assert [m.id for m in pending] == [a.id]
    everything = await store.list_missions()
    assert len(everything) == 2


async def test_pickup_is_oldest_first_with_an_id_tiebreak(store: StateStore) -> None:
    """Pickup must never hide an old mission behind newer ones: the daemon's
    window is oldest-first, so `limit` only trims the newest end. create_mission
    persists the record's created_at, so the timestamps are set explicitly
    (time.time() ties would otherwise decide the order)."""
    # two same-timestamp missions pin the id tiebreak down: created_at is not
    # unique, so the secondary `id ASC` key must decide. "tie-b" is inserted
    # BEFORE "tie-a" (i.e. earlier in rowid/insertion order) so a backend that
    # happens to return ties in insertion order still fails without the tiebreak.
    seeds = {
        "m-oldest": 1_000.0,
        "tie-b": 2_000.0,
        "tie-a": 2_000.0,
        "m-newest": 3_000.0,
    }
    # insert out of order so insertion order cannot be mistaken for created order
    for mid in ["tie-b", "m-newest", "m-oldest", "tie-a"]:
        created = seeds[mid]
        await store.create_mission(
            Mission(id=mid, objective=f"mission {mid}", created_at=created, updated_at=created)
        )
    await store.create_mission(
        Mission(id="m-done", objective="already done", status=MissionStatus.DONE, created_at=0.0)
    )

    # the query the daemon really picks up with (list_missions_for_pickup was
    # an unused duplicate; its ordering guarantees are pinned here instead)
    picked = await store.next_pending_missions(limit=10)
    assert [m.id for m in picked] == ["m-oldest", "tie-a", "tie-b", "m-newest"]

    # other statuses are never candidates, even when they are the oldest rows
    assert "m-done" not in {m.id for m in picked}

    # the limit trims the NEWEST end: the oldest stays visible with limit 2
    oldest_two = await store.next_pending_missions(limit=2)
    assert [m.id for m in oldest_two] == ["m-oldest", "tie-a"]


async def test_run_create_is_idempotent(store: StateStore) -> None:
    m = await store.create_mission(Mission(id=new_id("m"), objective="o"))
    rid = run_id(m.id, "investigate", "investigator", 1)
    run = Run(id=rid, mission_id=m.id, role="investigator", step="investigate")

    first = await store.create_run(run)
    # crash-recovery re-dispatch: same deterministic id must not duplicate
    second = await store.create_run(run)
    assert first.id == second.id == rid
    runs = await store.list_runs(m.id)
    assert len(runs) == 1


async def test_run_updates(store: StateStore) -> None:
    m = await store.create_mission(Mission(id=new_id("m"), objective="o"))
    rid = run_id(m.id, "code", "coder", 1)
    await store.create_run(Run(id=rid, mission_id=m.id, role="coder", step="code"))

    updated = await store.update_run(
        rid,
        status=RunStatus.RUNNING,
        model_ref={"model": "test-model", "tier": 1},
        context={"branch": "fix/x"},
    )
    assert updated is not None
    assert updated.status == RunStatus.RUNNING
    assert updated.model_ref == {"model": "test-model", "tier": 1}

    done = await store.update_run(
        rid, status=RunStatus.COMPLETED, artifact={"kind": "diff", "path": "d.diff"}
    )
    assert done is not None
    assert done.artifact == {"kind": "diff", "path": "d.diff"}

    running = await store.list_runs_by_status(RunStatus.COMPLETED)
    assert [r.id for r in running] == [rid]


async def test_gate_lifecycle(store: StateStore) -> None:
    m = await store.create_mission(Mission(id=new_id("m"), objective="o"))
    gate = Gate(id=new_id("gate"), mission_id=m.id, kind=GateKind.SHIP, question="ship it?")
    await store.create_gate(gate)

    open_gates = await store.list_open_gates(m.id)
    assert [g.id for g in open_gates] == [gate.id]

    decided = await store.decide_gate(gate.id, approved=True, note="lgtm")
    assert decided is not None
    assert decided.decision_note == "lgtm"
    assert decided.decided_at is not None
    assert await store.list_open_gates(m.id) == []

    # deciding again is a no-op that must not resurrect the gate
    again = await store.decide_gate(gate.id, approved=False)
    assert again is not None
    assert again.decision_note == "lgtm"  # first decision stands


async def test_set_gate_question_rewords_an_open_gate_only(store: StateStore) -> None:
    """A final gate is reused across audit rounds, so its question has to be
    re-wordable while it is open. A decided gate is the record of what the
    owner answered: its text never changes."""
    m = await store.create_mission(Mission(id=new_id("m"), objective="o"))
    gate = Gate(id=new_id("gate"), mission_id=m.id, kind=GateKind.SHIP, question="ship? r1")
    await store.create_gate(gate)

    refreshed = await store.set_gate_question(gate.id, "ship? r2")
    assert refreshed is not None and refreshed.question == "ship? r2"
    assert refreshed.status == GateStatus.OPEN
    stored = await store.get_gate(gate.id)
    assert stored is not None and stored.question == "ship? r2"

    await store.decide_gate(gate.id, approved=True, note="lgtm")
    refused = await store.set_gate_question(gate.id, "ship? r3")
    assert refused is not None and refused.question == "ship? r2", "a decided gate is frozen"
    assert refused.status == GateStatus.APPROVED
    assert await store.set_gate_question("missing", "whatever") is None


async def test_events_seq_cursor(store: StateStore) -> None:
    m = await store.create_mission(Mission(id=new_id("m"), objective="o"))
    other = await store.create_mission(Mission(id=new_id("m"), objective="p"))

    e1 = await store.append_event(EventRecord(mission_id=m.id, type=EventType.MISSION_CREATED))
    e2 = await store.append_event(EventRecord(mission_id=other.id, type=EventType.INFO))
    e3 = await store.append_event(EventRecord(mission_id=m.id, type=EventType.ROLE_SPAWNED))

    assert e1.seq is not None and e2.seq is not None and e3.seq is not None
    assert e1.seq < e2.seq < e3.seq

    mine = await store.events_since(0, mission_id=m.id)
    assert [e.type for e in mine] == [EventType.MISSION_CREATED, EventType.ROLE_SPAWNED]

    after_e1 = await store.events_since(e1.seq)  # e1.seq is e1's own seq; since is exclusive
    assert all(e.seq is not None and e.seq > e1.seq for e in after_e1)


async def test_events_newest_first_reads_backwards(store: StateStore) -> None:
    """Finding #37: a forward read with a LIMIT stops at the OLDEST events, so
    a caller that wants the tail of a long mission must ask for the NEWEST
    ones. The window is still handed back oldest-first."""
    m = await store.create_mission(Mission(id=new_id("m"), objective="o"))
    other = await store.create_mission(Mission(id=new_id("m"), objective="p"))
    for i in range(6):
        await store.append_event(
            EventRecord(mission_id=m.id, type=EventType.INFO, payload={"i": i})
        )
    await store.append_event(
        EventRecord(mission_id=other.id, type=EventType.INFO, payload={"i": 99})
    )

    oldest = await store.events_since(0, mission_id=m.id, limit=2)
    assert [e.payload["i"] for e in oldest] == [0, 1]

    newest = await store.events_since(0, mission_id=m.id, limit=2, newest_first=True)
    assert [e.payload["i"] for e in newest] == [4, 5]

    everything = await store.events_since(0, mission_id=m.id, limit=100, newest_first=True)
    assert [e.payload["i"] for e in everything] == [0, 1, 2, 3, 4, 5]
    assert all(e.mission_id == m.id for e in everything)  # still mission-scoped


async def test_ledger_sums(store: StateStore) -> None:
    m = await store.create_mission(Mission(id=new_id("m"), objective="o"))
    await store.charge(
        Charge(mission_id=m.id, model="a", input_tokens=100, output_tokens=50, cost_usd=0.01)
    )
    await store.charge(
        Charge(mission_id=m.id, model="b", input_tokens=10, output_tokens=5, cost_usd=0.02)
    )

    spend = await store.mission_spend(m.id)
    assert spend == BudgetState(input_tokens=110, output_tokens=55, spent_usd=0.03)


async def test_spend_by_model(store: StateStore) -> None:
    """The Cost tab's query: grouped by model, most expensive first, and
    optionally scoped to one mission. Both backends must agree."""
    m1 = await store.create_mission(Mission(id=new_id("m"), objective="one"))
    m2 = await store.create_mission(Mission(id=new_id("m"), objective="two"))
    await store.charge(
        Charge(mission_id=m1.id, model="flash", input_tokens=100, output_tokens=10, cost_usd=0.01)
    )
    await store.charge(
        Charge(mission_id=m2.id, model="pro", input_tokens=900, output_tokens=90, cost_usd=0.50)
    )
    await store.charge(
        Charge(mission_id=m2.id, model="flash", input_tokens=200, output_tokens=20, cost_usd=0.02)
    )

    rows = await store.spend_by_model()
    assert [r["model"] for r in rows] == ["pro", "flash"]
    assert rows[0]["calls"] == 1
    assert rows[0]["cost_usd"] == 0.50
    assert rows[1]["calls"] == 2
    assert rows[1]["input_tokens"] == 300  # summed across missions

    scoped = await store.spend_by_model(m1.id)
    assert len(scoped) == 1
    assert scoped[0]["model"] == "flash"
    assert scoped[0]["cost_usd"] == 0.01


async def test_transition_mission_is_compare_and_set(store: StateStore) -> None:
    """kernel/state/transitions.py: the row moves only from an allowed status,
    in one statement; a refusal returns None and writes nothing."""
    from rework.kernel.state.transitions import sources

    m = await store.create_mission(Mission(id="m-cas", objective="cas"))
    moved = await store.transition_mission(m.id, MissionStatus.RUNNING)
    assert moved is not None and moved.status == MissionStatus.RUNNING
    # explicit from_ that no longer matches: refused, untouched
    assert (
        await store.transition_mission(m.id, MissionStatus.ON_HOLD, from_={MissionStatus.PENDING})
        is None
    )
    # result rides in the same write
    done = await store.transition_mission(m.id, MissionStatus.DONE, result={"summary": "ok"})
    assert done is not None and done.result == {"summary": "ok"}
    # terminal is final: the default sources for RUNNING exclude DONE
    assert MissionStatus.DONE not in sources(MissionStatus.RUNNING)
    assert await store.transition_mission(m.id, MissionStatus.RUNNING) is None
    row = await store.get_mission(m.id)
    assert row is not None and row.status == MissionStatus.DONE
    assert await store.transition_mission("m-missing", MissionStatus.RUNNING) is None


async def test_loop_state_round_trip(store: StateStore) -> None:
    """ADR 0020: the agent loop transcript is upserted per turn, read back
    exactly (tool calls included), and cleared when the loop ends."""
    assert await store.load_loop_state("m:s:r:1") is None
    msgs = [
        {"role": "user", "content": "brief"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "name": "x"}]},
    ]
    await store.save_loop_state("m:s:r:1", 1, msgs[:1])
    await store.save_loop_state("m:s:r:1", 2, msgs)
    assert await store.load_loop_state("m:s:r:1") == (2, msgs)
    await store.clear_loop_state("m:s:r:1")
    assert await store.load_loop_state("m:s:r:1") is None


async def test_gate_row_event_and_park_commit_together(store: StateStore) -> None:
    """Audit 2026-11-25 (2.1): the gate row, its GATE_OPENED event and the
    mission's move to AWAITING_GATE were three commits; a reader or a crash
    could see one without the others. create_gate writes all three at once."""
    m = await store.create_mission(
        Mission(id="m-gate-tx", objective="x", status=MissionStatus.RUNNING)
    )
    opened = EventRecord(mission_id=m.id, type=EventType.GATE_OPENED, payload={"gate_id": "g1"})
    gate = Gate(id="g1", mission_id=m.id, kind=GateKind.SHIP, question="ship?")
    await store.create_gate(gate, event=opened, park_mission=True)
    assert opened.seq is not None
    row = await store.get_mission(m.id)
    assert row is not None and row.status == MissionStatus.AWAITING_GATE
    types = [e.type for e in await store.events_since(0, mission_id=m.id)]
    assert types == [EventType.GATE_OPENED]

    decided = EventRecord(mission_id=m.id, type=EventType.GATE_DECIDED, payload={"gate_id": "g1"})
    got = await store.decide_gate("g1", True, event=decided)
    assert got is not None and got.status == GateStatus.APPROVED and decided.seq is not None
    # a second (racing) decide changes nothing and writes NO event
    again = EventRecord(mission_id=m.id, type=EventType.GATE_DECIDED, payload={"gate_id": "g1"})
    await store.decide_gate("g1", False, event=again)
    assert again.seq is None
    types = [e.type for e in await store.events_since(0, mission_id=m.id)]
    assert types == [EventType.GATE_OPENED, EventType.GATE_DECIDED]


async def test_park_mission_never_overrides_an_owner_status(store: StateStore) -> None:
    m = await store.create_mission(
        Mission(id="m-gate-held", objective="x", status=MissionStatus.ON_HOLD)
    )
    await store.create_gate(
        Gate(id="g2", mission_id=m.id, kind=GateKind.SHIP, question="?"), park_mission=True
    )
    row = await store.get_mission(m.id)
    assert row is not None and row.status == MissionStatus.ON_HOLD


async def test_a_finished_mission_closes_its_open_gates(store: StateStore) -> None:
    """Found by the live TUI e2e: a cancelled mission's owner question stayed
    open in every Gates list. A terminal transition closes the mission's open
    gates in the same transaction; a decided gate keeps its decision, and
    another mission's gates are untouched."""
    m = await store.create_mission(
        Mission(id="m-end", objective="x", status=MissionStatus.AWAITING_GATE)
    )
    other = await store.create_mission(
        Mission(id="m-other", objective="y", status=MissionStatus.AWAITING_GATE)
    )
    await store.create_gate(
        Gate(id="g-open", mission_id=m.id, kind=GateKind.QUESTION, question="?")
    )
    await store.create_gate(
        Gate(id="g-done", mission_id=m.id, kind=GateKind.SHIP, question="ship?")
    )
    await store.decide_gate("g-done", True)
    await store.create_gate(
        Gate(id="g-other", mission_id=other.id, kind=GateKind.QUESTION, question="?")
    )
    assert await store.transition_mission(m.id, MissionStatus.CANCELLED) is not None
    assert await store.list_open_gates(m.id) == []
    closed = await store.get_gate("g-open")
    assert closed is not None and closed.status == GateStatus.REJECTED
    assert "mission ended" in (closed.decision_note or "")
    kept = await store.get_gate("g-done")
    assert kept is not None and kept.status == GateStatus.APPROVED
    assert [g.id for g in await store.list_open_gates(other.id)] == ["g-other"]


async def test_a_status_move_records_a_status_changed_event(store: StateStore) -> None:
    """ADR 0021 phase 3: every transition writes STATUS_CHANGED in the same
    transaction, so a live view learns of a pause made by ANY process. A refused
    move or a same-status write records nothing."""
    m = await store.create_mission(Mission(id="m-sc", objective="x", status=MissionStatus.RUNNING))
    await store.transition_mission(m.id, MissionStatus.ON_HOLD)
    await store.transition_mission(m.id, MissionStatus.ON_HOLD)  # same status
    await store.transition_mission(
        m.id, MissionStatus.DONE, from_={MissionStatus.RUNNING}
    )  # refused
    events = [
        e
        for e in await store.events_since(0, mission_id=m.id)
        if e.type == EventType.STATUS_CHANGED
    ]
    assert [(e.payload["from"], e.payload["to"]) for e in events] == [("running", "on_hold")]


async def test_leader_lock(store: StateStore) -> None:
    assert await store.acquire_lock("daemon-1") is True
    assert await store.acquire_lock("daemon-2") is False  # live foreign lock refused
    assert await store.heartbeat_lock("daemon-2") is False
    assert await store.heartbeat_lock("daemon-1") is True
    await store.release_lock("daemon-1")
    assert await store.acquire_lock("daemon-2") is True


async def test_leader_lock_stale_takeover(store: StateStore) -> None:
    """A SIGKILLed daemon cannot clean up; its lock must go stale quickly so a
    restart can take over (daemon passes a small stale_after_s, ADR 0002)."""
    assert await store.acquire_lock("dead-daemon", stale_after_s=0.05) is True
    await asyncio.sleep(0.15)  # heartbeat would have kept it alive; it didn't
    assert await store.acquire_lock("fresh-daemon", stale_after_s=0.05) is True
    assert await store.heartbeat_lock("dead-daemon") is False


async def test_leader_lock_stale_window_is_relative_to_the_last_beat(store: StateStore) -> None:
    """A live heartbeat keeps the lock for the whole window; only silence for
    longer than the window lets a contender in. Both backends must measure
    this the same way (Postgres measures it on the DATABASE clock, so a client
    whose clock runs ahead cannot steal a live lock)."""
    # a 2 s window: wide enough for a Postgres round trip over a tailnet (a
    # 0.4 s window flaked there), still far from the production 30 s
    assert await store.acquire_lock("holder", stale_after_s=2.0) is True
    for _ in range(3):
        await asyncio.sleep(0.5)
        assert await store.heartbeat_lock("holder") is True
        assert await store.acquire_lock("contender", stale_after_s=2.0) is False
    await asyncio.sleep(2.5)
    assert await store.acquire_lock("contender", stale_after_s=2.0) is True
    assert await store.heartbeat_lock("holder") is False
    await store.release_lock("contender")


async def test_leader_lock_concurrent_acquire(store: StateStore) -> None:
    """The old acquire was read-then-write: two daemons could both pass the
    stale check and both win. The atomic upsert admits exactly one."""
    results = await asyncio.gather(
        *[store.acquire_lock(f"daemon-{i}", stale_after_s=60.0) for i in range(8)]
    )
    assert sum(results) == 1
    # and the winner keeps it against further contenders
    assert await store.acquire_lock("latecomer", stale_after_s=60.0) is False


async def test_delivery_lock(store: StateStore) -> None:
    """ADR 0013: one merge+push+PR at a time, across processes."""
    assert await store.acquire_delivery_lock("deliver-1") is True
    assert await store.acquire_delivery_lock("deliver-2") is False  # live foreign lock
    assert await store.heartbeat_delivery_lock("deliver-2") is False
    assert await store.heartbeat_delivery_lock("deliver-1") is True
    # re-acquiring as the OWNER is idempotent (a retry loop must not deadlock)
    assert await store.acquire_delivery_lock("deliver-1") is True
    await store.release_delivery_lock("deliver-1")
    assert await store.acquire_delivery_lock("deliver-2") is True
    await store.release_delivery_lock("deliver-2")


async def test_delivery_lock_stale_takeover(store: StateStore) -> None:
    """A machine that dies mid-push must not block every future delivery."""
    assert await store.acquire_delivery_lock("dead", stale_after_s=0.05) is True
    await asyncio.sleep(0.15)
    assert await store.acquire_delivery_lock("fresh", stale_after_s=0.05) is True
    assert await store.heartbeat_delivery_lock("dead") is False


async def test_delivery_lock_concurrent_acquire(store: StateStore) -> None:
    results = await asyncio.gather(
        *[store.acquire_delivery_lock(f"d-{i}", stale_after_s=60.0) for i in range(8)]
    )
    assert sum(results) == 1, "exactly one delivery may win"


async def test_a_complaint_collects_reports_and_closes_with_its_resolution(
    store: StateStore,
) -> None:
    """ADR 0025: a repeat filing is a +1 report on the same row (evidence
    appended once, capped), and a row closes with what fixed it."""
    c = Complaint(kind=ComplaintKind.TOOL_MISSING, summary="no edit tool", evidence=["e1"])
    await store.file_complaint(c)
    got = await store.get_complaint(c.id)
    assert got is not None and got.reports == 1 and got.last_seen_at is None
    assert got.resolution == "" and got.issue_url == "" and got.duplicate_of is None

    bumped = await store.add_complaint_report(c.id, ["e1", "e2", ""])
    assert bumped is not None and bumped.reports == 2
    assert bumped.evidence == ["e1", "e2"], "deduplicated, blanks dropped"
    assert bumped.last_seen_at is not None
    capped = await store.add_complaint_report(c.id, [f"x{i}" for i in range(10)], max_evidence=5)
    assert capped is not None and capped.reports == 3 and len(capped.evidence) == 5
    assert await store.add_complaint_report("c-missing", ["x"]) is None

    other = Complaint(kind=ComplaintKind.TOOL_MISSING, summary="no edit tool (again)")
    await store.file_complaint(other)
    folded = await store.update_complaint(
        other.id, status=ComplaintStatus.RESOLVED, duplicate_of=c.id, resolution="dup"
    )
    assert folded is not None and folded.duplicate_of == c.id and folded.resolution == "dup"
    done = await store.update_complaint(
        c.id,
        status=ComplaintStatus.RESOLVED,
        resolution="https://github.com/o/r/pull/9",
        issue_url="https://github.com/o/r/issues/3",
    )
    assert done is not None and done.status == ComplaintStatus.RESOLVED
    assert done.resolution.endswith("/pull/9") and done.issue_url.endswith("/issues/3")
    assert done.reports == 3, "closing keeps the count"
    unchanged = await store.update_complaint(c.id)
    assert unchanged is not None and unchanged.resolution == done.resolution


async def test_complaints_roundtrip(store: StateStore) -> None:
    """ADR 0004: complaints are typed, fire-and-forget feedback in the store."""
    c = Complaint(
        kind=ComplaintKind.NEEDED_INFO,
        source_mission_id="m1",
        source_run_id="m1:audit:auditor:1",
        source_role="auditor",
        summary="audit lacked the test output",
        detail="could not judge coverage without the pytest run",
        evidence=["handoff diff had no test log"],
        suggestion="attach run_stats + test output to the coder handoff",
    )
    filed = await store.file_complaint(c)
    assert filed.id == c.id

    got = await store.get_complaint(c.id)
    assert got is not None
    assert got.kind == ComplaintKind.NEEDED_INFO
    assert got.evidence == ["handoff diff had no test log"]
    assert got.status == ComplaintStatus.OPEN

    # filters
    assert len(await store.list_complaints(status=ComplaintStatus.OPEN)) == 1
    assert len(await store.list_complaints(kind=ComplaintKind.TOOL_MISSING)) == 0

    # lifecycle: open -> triaged -> resolved with the fixing commit noted
    await store.update_complaint(c.id, status=ComplaintStatus.TRIAGED)
    assert len(await store.list_complaints(status=ComplaintStatus.OPEN)) == 0
    resolved = await store.update_complaint(c.id, status=ComplaintStatus.RESOLVED)
    assert resolved is not None and resolved.status == ComplaintStatus.RESOLVED


async def test_project_roundtrip(store: StateStore) -> None:
    """ADR 0005: projects are labels with settings and repo references."""
    p = Project(
        name="capstone",
        settings={
            "transport": "git",
            "results": "push_branch",
            "repos": [{"name": "firmware", "kind": "github", "url": "github.com/x/y"}],
        },
    )
    created = await store.create_project(p)
    assert created.id == p.id

    got = await store.get_project(p.id)
    assert got is not None
    assert got.name == "capstone"
    assert got.settings["transport"] == "git"
    assert got.settings["repos"][0]["name"] == "firmware"

    updated = await store.update_project(p.id, settings={**p.settings, "transport": "upload"})
    assert updated is not None
    assert updated.settings["transport"] == "upload"
    assert updated.name == "capstone"  # untouched

    assert await store.get_project("p-missing") is None
    listed = await store.list_projects()
    assert [x.id for x in listed] == [p.id]


async def test_mission_carries_project_and_origin(store: StateStore) -> None:
    """ADR 0005: missions reference projects + git origins instead of only
    creating-machine paths."""
    p = await store.create_project(Project(name="capstone"))
    m = Mission(
        id=new_id("m"),
        objective="build the air gun adapter",
        project_id=p.id,
        repo_origin="https://github.com/roowus/rework.git",
    )
    await store.create_mission(m)
    got = await store.get_mission(m.id)
    assert got is not None
    assert got.project_id == p.id
    assert got.repo_origin == "https://github.com/roowus/rework.git"
    assert got.repo_path is None  # daemon resolves the path itself


async def test_gate_spec_roundtrips(store: StateStore) -> None:
    """Orchestrator gates carry how to answer them (options for a choice)."""
    m = await store.create_mission(Mission(id=new_id("m"), objective="x"))
    g = await store.create_gate(
        Gate(
            id=new_id("gate"),
            mission_id=m.id,
            kind=GateKind.CHOICE,
            question="which parser?",
            spec={"options": ["old", "new"], "detail": "new is faster"},
        )
    )
    got = await store.get_gate(g.id)
    assert got is not None and got.kind == GateKind.CHOICE
    assert got.spec == {"options": ["old", "new"], "detail": "new is faster"}
    plain = await store.create_gate(
        Gate(id=new_id("gate"), mission_id=m.id, kind=GateKind.SHIP, question="ship?")
    )
    assert (await store.get_gate(plain.id)).spec is None  # type: ignore[union-attr]


async def test_mission_can_be_relabeled_with_a_project(store: StateStore) -> None:
    p = await store.create_project(Project(name="toyrepo"))
    m = await store.create_mission(Mission(id=new_id("m"), objective="x"))
    updated = await store.update_mission(m.id, project_id=p.id)
    assert updated is not None and updated.project_id == p.id


async def test_mission_title_roundtrips(store: StateStore) -> None:
    m = await store.create_mission(
        Mission(id=new_id("m"), objective="make the menus have borders", title="Dropdown border")
    )
    got = await store.get_mission(m.id)
    assert got is not None and got.title == "Dropdown border"
    plain = await store.create_mission(Mission(id=new_id("m"), objective="x"))
    assert (await store.get_mission(plain.id)).title is None  # type: ignore[union-attr]


async def test_one_chat_owns_many_missions(store: StateStore) -> None:
    """Missions remember the chat that launched them, and a chat lists its
    missions (one conversation can launch several)."""
    a = Mission(id=new_id("m"), objective="first", chat_id="chat-1", created_at=1.0)
    b = Mission(id=new_id("m"), objective="second", chat_id="chat-1", created_at=2.0)
    other = Mission(id=new_id("m"), objective="elsewhere", chat_id="chat-2")
    loose = Mission(id=new_id("m"), objective="cli")
    for m in (a, b, other, loose):
        await store.create_mission(m)
    got = await store.get_mission(a.id)
    assert got is not None and got.chat_id == "chat-1"
    assert (await store.get_mission(loose.id)).chat_id is None  # type: ignore[union-attr]
    mine = await store.list_missions(chat_id="chat-1")
    assert [m.id for m in mine] == [b.id, a.id]
    running = await store.list_missions(status=MissionStatus.PENDING, chat_id="chat-2")
    assert [m.id for m in running] == [other.id]


async def test_spend_history_weeks_start_on_monday_on_every_backend(store: StateStore) -> None:
    """SQLite bucketed weeks as epoch weeks (Thursday to Wednesday: 1970-01-01
    was a Thursday) while Postgres' date_trunc('week') starts on Monday, so one
    charge landed in different weeks per backend. Both are Monday-based now."""
    import datetime as dt

    sunday = dt.datetime(2026, 11, 22, 12, tzinfo=dt.UTC).timestamp()  # a Sunday
    monday = dt.datetime(2026, 11, 23, 12, tzinfo=dt.UTC).timestamp()  # the next Monday
    m = await store.create_mission(Mission(id=new_id("m"), objective="weeks"))
    for ts in (sunday, monday):
        await store.charge(Charge(mission_id=m.id, model="x", cost_usd=1.0, ts=ts))
    rows = await store.spend_history(bucket="week", mission_id=m.id)
    assert [r["bucket_label"] for r in rows] == ["week of 2026-11-16", "week of 2026-11-23"]
    starts = [dt.datetime.fromtimestamp(r["bucket_start"], tz=dt.UTC) for r in rows]
    assert all(d.weekday() == 0 and d.hour == 0 for d in starts), starts


async def test_spend_history_buckets_and_groups(store: StateStore) -> None:
    """Cost history: a time series, plus grouping by project / role / model.

    Fixed timestamps, so both backends must return identical labels — that is
    the point of deriving the label from the bucket number rather than from
    each backend's own timestamp formatting."""
    import time as _t

    day = 86400
    # three fixed days, deliberately mid-day so bucketing cannot straddle
    base = float(int(_t.time() // day) * day) - 2 * day + day // 2
    proj = await store.create_project(Project(name="proj-a"))
    other = await store.create_project(Project(name="proj-b"))
    m1 = await store.create_mission(Mission(id=new_id("m"), objective="one", project_id=proj.id))
    m2 = await store.create_mission(Mission(id=new_id("m"), objective="two", project_id=other.id))
    run1 = await store.create_run(Run(id="r1", mission_id=m1.id, role="coder", step="code"))
    run2 = await store.create_run(Run(id="r2", mission_id=m2.id, role="auditor", step="audit"))

    await store.charge(
        Charge(
            mission_id=m1.id,
            run_id=run1.id,
            model="flash",
            input_tokens=10,
            output_tokens=1,
            cost_usd=0.10,
            ts=base,
        )
    )
    await store.charge(
        Charge(
            mission_id=m1.id,
            run_id=run1.id,
            model="flash",
            input_tokens=10,
            output_tokens=1,
            cost_usd=0.10,
            ts=base + 60,
        )
    )
    await store.charge(
        Charge(
            mission_id=m2.id,
            run_id=run2.id,
            model="pro",
            input_tokens=20,
            output_tokens=2,
            cost_usd=0.50,
            ts=base + day,
        )
    )

    rows = await store.spend_history(bucket="day")
    assert [r["bucket_label"] for r in rows] == sorted(r["bucket_label"] for r in rows)
    assert len(rows) == 2, rows
    assert round(rows[0]["cost_usd"], 6) == 0.20
    assert rows[0]["calls"] == 2
    assert round(rows[1]["cost_usd"], 6) == 0.50
    assert len({r["bucket_label"] for r in rows}) == 2  # distinct days

    by_project = await store.spend_history(bucket="total", group_by="project")
    got = {r["group_key"]: round(r["cost_usd"], 6) for r in by_project}
    assert got == {proj.id: 0.20, other.id: 0.50}, got

    by_role = await store.spend_history(bucket="total", group_by="role")
    got = {r["group_key"]: round(r["cost_usd"], 6) for r in by_role}
    assert got == {"coder": 0.20, "auditor": 0.50}, got

    by_model = await store.spend_history(bucket="total", group_by="model")
    got = {r["group_key"]: round(r["cost_usd"], 6) for r in by_model}
    assert got == {"flash": 0.20, "pro": 0.50}, got

    # windowing: only the first day
    windowed = await store.spend_history(bucket="day", since=base, until=base + day)
    assert len(windowed) == 1
    assert round(windowed[0]["cost_usd"], 6) == 0.20

    # mission filter
    scoped = await store.spend_history(bucket="total", mission_id=m2.id)
    assert len(scoped) == 1 and round(scoped[0]["cost_usd"], 6) == 0.50

    # a charge with NO run (orchestrator chat) groups under "", never dropped
    await store.charge(Charge(model="flash", input_tokens=1, output_tokens=1, cost_usd=0.01))
    unattributed = await store.spend_history(bucket="total", group_by="role")
    assert any(r["group_key"] == "" for r in unattributed), unattributed


async def test_chat_roundtrip(store: StateStore) -> None:
    """A chat and its transcript survive a reload: open, append, reopen, list."""
    from rework.kernel.state.records import Chat, ChatMessage

    chat = await store.create_chat(Chat(title="audit rework", project_id="p-1"))
    assert await store.get_chat(chat.id) == chat
    assert (await store.get_chat("nope")) is None

    first = await store.append_chat_message(
        ChatMessage(
            chat_id=chat.id,
            role="user",
            body={"role": "user", "content": "hi"},
            display="hi",
            ts=100.0,
        )
    )
    assert first.id is not None
    second = await store.append_chat_message(
        ChatMessage(
            chat_id=chat.id,
            role="assistant",
            body={"role": "assistant", "content": "yo"},
            display="yo",
            ts=101.0,
        )
    )
    assert second.id != first.id

    loaded = await store.chat_messages(chat.id)
    assert [m.role for m in loaded] == ["user", "assistant"]
    assert loaded[0].body == {"role": "user", "content": "hi"}
    assert loaded[1].display == "yo"

    # update patches only what it is given and bumps updated_at
    before = await store.get_chat(chat.id)
    assert before is not None
    await asyncio.sleep(0.01)
    updated = await store.update_chat(chat.id, title="renamed", mission_id="m-9")
    assert updated is not None
    assert updated.title == "renamed"
    assert updated.mission_id == "m-9"
    assert updated.project_id == "p-1"  # untouched
    assert updated.updated_at > before.updated_at  # append/update moved it

    # listing: newest first, and the launched-only filter
    older = await store.create_chat(Chat(title="older"))
    await store.update_chat(older.id, project_id="x")  # bump it? no: newest wins by ts
    chats = await store.list_chats()
    assert chat.id in [c.id for c in chats]
    assert older.id in [c.id for c in chats]
    unlaunched = await store.list_chats(include_missions=False)
    assert chat.id not in [c.id for c in unlaunched]  # has a mission
    assert older.id in [c.id for c in unlaunched]

    # delete cascades to messages
    await store.delete_chat(chat.id)
    assert await store.get_chat(chat.id) is None
    assert await store.chat_messages(chat.id) == []


async def test_chat_ids_with_messages_reports_only_chats_that_hold_a_message(
    store: StateStore,
) -> None:
    """The emptiness probe answers for exactly the chats asked about.

    The Work list hides chats that never got a message (`create_mission` mints
    one per mission and never writes to it), so a wrong answer here is invisible:
    returning every id silently restores the blank rows, returning none hides
    real transcripts. A missing id is simply absent, never an error."""
    from rework.kernel.state.records import Chat, ChatMessage

    filled = await store.create_chat(Chat(title="has a transcript"))
    blank = await store.create_chat(Chat(title="never written to"))
    await store.append_chat_message(
        ChatMessage(
            chat_id=filled.id,
            role="user",
            body={"role": "user", "content": "hi"},
            display="hi",
            ts=100.0,
        )
    )

    got = await store.chat_ids_with_messages([filled.id, blank.id])
    assert got == {filled.id}, got

    # asked for alone, the empty chat still answers empty
    assert await store.chat_ids_with_messages([blank.id]) == set()
    # no ids at all: no query, no rows
    assert await store.chat_ids_with_messages([]) == set()
    # an id that is not in the db is absent, not an error
    assert await store.chat_ids_with_messages([filled.id, "chat-does-not-exist"]) == {filled.id}
    # duplicates are harmless (the probe de-dupes)
    assert await store.chat_ids_with_messages([filled.id, filled.id]) == {filled.id}


async def test_chat_ids_with_conversation_skips_empty_and_note_only_chats(
    store: StateStore,
) -> None:
    """The Work list's conversation probe, held to one contract on every backend
    (Postgres has no server in CI here, so parity is pinned at this level).

    A chat counts only if it holds a `user` or `assistant` row. A mission shell
    is empty or holds only `note` rows (owner pings), and counting those is how
    shells impersonated conversations. Missing ids are absent, never an error."""
    from rework.kernel.state.records import Chat, ChatMessage

    async def put(chat_id: str, role: str, ts: float) -> None:
        await store.append_chat_message(
            ChatMessage(
                chat_id=chat_id,
                role=role,
                body={"role": role, "content": "x"},
                display="x",
                ts=ts,
            )
        )

    user_only = await store.create_chat(Chat(title="user only"))
    assistant_only = await store.create_chat(Chat(title="assistant only"))
    note_only = await store.create_chat(Chat(title="note only"))
    empty = await store.create_chat(Chat(title="empty"))
    mixed = await store.create_chat(Chat(title="notes then a reply"))
    await put(user_only.id, "user", 100.0)
    await put(assistant_only.id, "assistant", 100.0)
    await put(note_only.id, "note", 100.0)
    await put(note_only.id, "note", 101.0)
    await put(mixed.id, "note", 100.0)
    await put(mixed.id, "assistant", 101.0)

    ids = [user_only.id, assistant_only.id, note_only.id, empty.id, mixed.id]
    got = await store.chat_ids_with_conversation(ids)
    assert got == {user_only.id, assistant_only.id, mixed.id}, got
    assert await store.chat_ids_with_conversation([note_only.id, empty.id]) == set()
    assert await store.chat_ids_with_conversation([]) == set()
    assert await store.chat_ids_with_conversation([user_only.id, "chat-nope"]) == {user_only.id}
    assert await store.chat_ids_with_conversation([user_only.id, user_only.id]) == {user_only.id}


async def test_list_chats_orders_by_newest_message_not_updated_at(store: StateStore) -> None:
    """`list_chats` sorts by the newest MESSAGE time, `updated_at` only breaks
    ties, and a chat with no message sorts last: the same on both backends.

    The two timestamps are set to disagree. Appending to `newer_msg` first and
    to `newer_stamp` second leaves `newer_stamp` with the later `updated_at`
    (an append bumps it) but the earlier message `ts`, so a sort on `updated_at`
    would put it first. Each chat also reports its `last_message_at`."""
    from rework.kernel.state.records import Chat, ChatMessage

    async def put(chat_id: str, ts: float) -> None:
        await store.append_chat_message(
            ChatMessage(
                chat_id=chat_id,
                role="user",
                body={"role": "user", "content": "x"},
                display="x",
                ts=ts,
            )
        )

    newer_stamp = await store.create_chat(Chat(title="newer updated_at, older message"))
    newer_msg = await store.create_chat(Chat(title="older updated_at, newer message"))
    empty = await store.create_chat(Chat(title="no messages"))
    await put(newer_msg.id, 2000.0)
    await asyncio.sleep(0.01)
    await put(newer_stamp.id, 1000.0)

    chats = await store.list_chats()
    assert [c.id for c in chats] == [newer_msg.id, newer_stamp.id, empty.id], [
        (c.title, c.last_message_at, c.updated_at) for c in chats
    ]
    by_id = {c.id: c for c in chats}
    assert by_id[newer_msg.id].last_message_at == 2000.0
    assert by_id[newer_stamp.id].last_message_at == 1000.0
    assert by_id[empty.id].last_message_at is None
    # the same order under the launched-only filter
    unlaunched = await store.list_chats(include_missions=False)
    assert [c.id for c in unlaunched] == [newer_msg.id, newer_stamp.id, empty.id]


async def test_gate_typed_decision_roundtrip(store: StateStore) -> None:
    """A gate can carry a typed answer, and it survives a reload.

    `note` is human-facing; `decision` is what the paused role receives. Both
    backends must persist the dict unchanged (JSON round-trip, no coercion)."""
    m = await store.create_mission(Mission(id=new_id("m"), objective="typed"))
    gate = await store.create_gate(
        Gate(id=new_id("gate"), mission_id=m.id, kind=GateKind.GENERIC, question="q?")
    )
    typed = {"feedback": "don't touch the parser", "changes": ["a", "b"], "n": 3}
    decided = await store.decide_gate(gate.id, approved=False, note="needs work", decision=typed)
    assert decided is not None
    assert decided.decision == typed
    assert decided.decision_note == "needs work"
    assert decided.status == GateStatus.REJECTED

    reread = await store.get_gate(gate.id)
    assert reread is not None and reread.decision == typed

    # a plain decision leaves decision None (old behaviour intact)
    plain = await store.create_gate(
        Gate(id=new_id("gate"), mission_id=m.id, kind=GateKind.SHIP, question="ship?")
    )
    done = await store.decide_gate(plain.id, approved=True)
    assert done is not None and done.decision is None


async def test_transient_crash_count_increments_then_resets(store: StateStore) -> None:
    """The daemon's requeue budget: one atomic bump returning the new value,
    and a reset that really zeroes the stored one (fresh dispatch / terminal).
    The counter is NOT on Mission: it is read only through these two methods.
    """
    m = await store.create_mission(Mission(id=new_id("m"), objective="flaky runner"))
    assert await store.increment_transient_crash_count(m.id) == 1
    assert await store.increment_transient_crash_count(m.id) == 2
    # a row that does not exist reports 0 instead of raising
    assert await store.increment_transient_crash_count("missing") == 0
    await store.reset_transient_crash_count(m.id)
    # 1, not 3: the reset hit the stored value and the bump read it back
    assert await store.increment_transient_crash_count(m.id) == 1


async def test_a_schema_change_does_not_break_a_live_connection(
    store: StateStore, tmp_path
) -> None:  # type: ignore[no-untyped-def]
    """Another process adds a column while this connection is live and has
    run the same SELECT * many times (found live: a client's migration crashed
    the daemon with 'cached plan must not change result type')."""
    from rework.kernel.state.postgres import PostgresStore, open_postgres

    if not isinstance(store, PostgresStore):
        pytest.skip("prepared-statement caching is a Postgres concern")
    m = await store.create_mission(Mission(id=new_id("m"), objective="x"))
    await store.create_gate(
        Gate(id=new_id("gate"), mission_id=m.id, kind=GateKind.SHIP, question="q")
    )
    for _ in range(8):  # past psycopg's auto-prepare threshold
        await store.list_gates(m.id)
    other = await open_postgres(os.environ["REWORK_TEST_POSTGRES"])
    try:
        await other._conn.execute("ALTER TABLE gates ADD COLUMN IF NOT EXISTS zz_probe TEXT")
        await other._conn.commit()
        assert len(await store.list_gates(m.id)) == 1
    finally:
        await other._conn.execute("ALTER TABLE gates DROP COLUMN IF EXISTS zz_probe")
        await other._conn.commit()
        await other.aclose()


async def test_mission_priority_defaults_to_normal_and_persists(store: StateStore) -> None:
    """(c) priority defaults to normal and survives a reload; high sticks."""
    m = await store.create_mission(Mission(id=new_id("m"), objective="plain"))
    assert m.priority == "normal"
    got = await store.get_mission(m.id)
    assert got is not None and got.priority == "normal"

    high = await store.create_mission(Mission(id=new_id("m"), objective="urgent", priority="high"))
    reloaded = await store.get_mission(high.id)
    assert reloaded is not None and reloaded.priority == "high"

    flipped = await store.update_mission(m.id, priority="high")
    assert flipped is not None and flipped.priority == "high"
    again = await store.get_mission(m.id)
    assert again is not None and again.priority == "high"


async def _force_priority(store: StateStore, mission_id: str, value: str) -> None:
    """Write a priority straight into the row, bypassing the store's write
    validation (a hand-edited row, or a value stored before the check existed)."""
    from rework.kernel.state.postgres import PostgresStore
    from rework.kernel.state.sqlite import SqliteStore

    if isinstance(store, PostgresStore):
        await store._conn.execute(
            "UPDATE missions SET priority = %s WHERE id = %s", (value, mission_id)
        )
        await store._conn.commit()
    else:
        assert isinstance(store, SqliteStore)
        await store._db.execute(
            "UPDATE missions SET priority = ? WHERE id = ?", (value, mission_id)
        )
        await store._db.commit()


async def test_unknown_priority_is_rejected_on_write_and_coerced_on_read(
    store: StateStore,
) -> None:
    """The stores constrain priority: an unknown level is a write error, and an
    unknown/empty value already in the row decodes as normal (never raises, so
    listing can't break on a hand-edited row)."""
    m = await store.create_mission(Mission(id=new_id("m"), objective="plan"))
    with pytest.raises(ValueError, match="urgent"):
        await store.create_mission(Mission(id=new_id("m"), objective="bad", priority="urgent"))
    with pytest.raises(ValueError, match="urgent"):
        await store.update_mission(m.id, priority="urgent")

    # a rejected write changed nothing
    unchanged = await store.get_mission(m.id)
    assert unchanged is not None and unchanged.priority == "normal"

    for raw in ("urgent", "", "HIGH "):
        await _force_priority(store, m.id, raw)
        coerced = await store.get_mission(m.id)
        assert coerced is not None
        expected = "high" if raw.strip().lower() == "high" else "normal"
        assert coerced.priority == expected
        # listing keeps working on such a row
        assert m.id in [x.id for x in await store.list_missions(limit=10)]


async def test_next_pending_missions_orders_high_then_oldest(store: StateStore) -> None:
    """(a) + (b) pickup order: every high before any normal, oldest first within
    a level — and an old pending mission is never hidden behind newer ones."""
    # created newest-first so insertion order cannot mask a wrong ORDER BY
    newest_normal = await store.create_mission(
        Mission(id=new_id("m"), objective="newest normal", created_at=400.0)
    )
    old_normal = await store.create_mission(
        Mission(id=new_id("m"), objective="old normal", created_at=100.0)
    )
    new_high = await store.create_mission(
        Mission(id=new_id("m"), objective="new high", priority="high", created_at=300.0)
    )
    old_high = await store.create_mission(
        Mission(id=new_id("m"), objective="old high", priority="high", created_at=200.0)
    )
    await store.create_mission(
        Mission(
            id=new_id("m"),
            objective="high but already done",
            priority="high",
            status=MissionStatus.DONE,
            created_at=50.0,
        )
    )

    pickup = [m.id for m in await store.next_pending_missions()]
    assert pickup == [old_high.id, new_high.id, old_normal.id, newest_normal.id]

    # the browse order the TUI uses is untouched: newest first
    browse = [m.id for m in await store.list_missions(limit=10)]
    assert browse[0] == newest_normal.id


# -- the slim mission list (TUI poll) ---------------------------------------


async def _seed_light(store: StateStore) -> list[Mission]:
    """Five missions with distinct created_at, mixed status/chat; one carries a
    huge plan and result (what the TUI used to pull on every poll)."""
    big = {"summary": "x" * 200_000, "log": ["line " * 40] * 200}
    made: list[Mission] = []
    for i in range(5):
        m = Mission(
            id=new_id("m"),
            objective=("long objective " * 40) if i == 0 else f"objective {i}",
            repo_path=f"/repo/{i}",
            project_id="proj-a" if i % 2 else None,
            chat_id="chat-1" if i < 2 else None,
            title=f"title {i}",
            priority="high" if i == 1 else "normal",
            created_at=1000.0 + i,
        )
        await store.create_mission(m)
        made.append(m)
    await store.update_mission(
        made[0].id,
        status=MissionStatus.DONE,
        plan={"kind": "fix", "orchestrator": {"model": "pro"}, "steps": ["s"] * 50},
        result=big,
    )
    await store.update_mission(made[1].id, status=MissionStatus.RUNNING, plan={"kind": "fix"})
    return made


async def test_list_missions_light_drops_plan_and_result(store: StateStore) -> None:
    made = await _seed_light(store)
    rows = await store.list_missions_light(limit=10)
    assert len(rows) == 5
    for row in rows:
        assert row.light is True
        assert row.plan is None and row.result is None  # never a silent {}
        # the marker is not part of the record's serialized form
        assert "light" not in row.model_dump() and '"light"' not in row.model_dump_json()
    # the full reads are untouched
    full = await store.get_mission(made[0].id)
    assert full is not None and full.light is False
    assert full.plan is not None and full.plan["orchestrator"] == {"model": "pro"}
    assert full.result is not None and len(full.result["summary"]) == 200_000
    assert all(not m.light for m in await store.list_missions(limit=10))


async def test_list_missions_light_keeps_what_the_dashboard_reads(store: StateStore) -> None:
    made = await _seed_light(store)
    by_id = {m.id: m for m in await store.list_missions_light(limit=10)}
    for src in made:
        row = by_id[src.id]
        assert row.title == src.title
        assert row.project_id == src.project_id
        assert row.chat_id == src.chat_id
        assert row.priority == src.priority
        assert row.repo_path == src.repo_path  # the PR preview default reads it
        assert row.created_at == src.created_at
    assert by_id[made[0].id].status == MissionStatus.DONE
    assert by_id[made[1].id].status == MissionStatus.RUNNING
    assert by_id[made[1].id].updated_at > by_id[made[1].id].created_at
    # objective is clipped for the list, whole on the full row
    assert len(by_id[made[0].id].objective) == 200
    assert by_id[made[0].id].objective == made[0].objective[:200]
    assert by_id[made[2].id].objective == "objective 2"
    full = await store.get_mission(made[0].id)
    assert full is not None and full.objective == made[0].objective


async def test_list_missions_light_orders_filters_and_limits_like_list_missions(
    store: StateStore,
) -> None:
    await _seed_light(store)
    for kwargs in (
        {"limit": 10},
        {"limit": 3},
        {"limit": 10, "status": MissionStatus.PENDING},
        {"limit": 10, "status": MissionStatus.DONE},
        {"limit": 10, "chat_id": "chat-1"},
        {"limit": 10, "status": MissionStatus.RUNNING, "chat_id": "chat-1"},
        {"limit": 10, "chat_id": "nope"},
    ):
        full = [m.id for m in await store.list_missions(**kwargs)]  # type: ignore[arg-type]
        light = [m.id for m in await store.list_missions_light(**kwargs)]  # type: ignore[arg-type]
        assert light == full, kwargs
    newest_first = [m.created_at for m in await store.list_missions_light(limit=10)]
    assert newest_first == sorted(newest_first, reverse=True)
    assert len(await store.list_missions_light(limit=3)) == 3


async def test_list_missions_light_payload_is_dramatically_smaller(store: StateStore) -> None:
    await _seed_light(store)
    full_bytes = sum(len(m.model_dump_json()) for m in await store.list_missions(limit=200))
    light_bytes = sum(len(m.model_dump_json()) for m in await store.list_missions_light(limit=200))
    ratio = full_bytes / light_bytes
    print(f"poll payload: full {full_bytes} B, light {light_bytes} B, {ratio:.0f}x smaller")
    assert full_bytes > 200_000  # the big result really is in the full payload
    assert light_bytes < 5_000
    assert ratio > 50


async def test_list_missions_light_objective_clip_bounds_what_search_can_see(
    store: StateStore,
) -> None:
    """The list clips the objective at 200 chars, and the TUI searches the clipped
    text: a token inside the first 200 chars is found, one at char 201 is not
    (documented in docs/design.md; the full row still has it)."""
    from rework.tui.search import search_missions

    objective = "nearqq " + "a" * 193 + "zzfarzz"  # nearqq at char 1, zzfarzz at char 201
    assert objective.index("zzfarzz") == 200
    m = Mission(id=new_id("m"), objective=objective)
    await store.create_mission(m)
    rows = await store.list_missions_light(limit=10)
    assert [r.objective for r in rows] == [objective[:200]]
    assert [r.id for r in search_missions(rows, "nearqq")] == [m.id]
    assert search_missions(rows, "zzfarzz") == []
    full = await store.list_missions(limit=10)  # the unclipped read does find it
    assert [r.id for r in search_missions(full, "zzfarzz")] == [m.id]
