"""The complaints ballot box (ADR 0025), tuned and checked on the 15 real
complaints filed on rewvis by 2026-11-30."""

from __future__ import annotations

import json
from pathlib import Path

from rework import complaints
from rework.kernel.state.records import Complaint, ComplaintKind, ComplaintStatus

FIXTURE = Path(__file__).parents[1] / "fixtures" / "complaints_rewvis_2026-11-30.json"
ROWS = json.loads(FIXTURE.read_text())
# the ground truth, read by hand: these describe ONE problem each
RED_GREEN = {
    "c-d995bb3c564a",
    "c-f0925cc7d910",
    "c-4e65083e4414",
    "c-80d44b0feb2f",
    "c-7411196e5507",
}
ELIDED_READS = {"c-6be53e1db919", "c-b42bb4f748ef", "c-e61082716fae", "c-9b2dadcc4209"}


def _complaint(row: dict, t: float) -> Complaint:
    return Complaint(
        id=row["id"],
        kind=ComplaintKind(row["kind"]),
        source_role=row["role"],
        summary=row["summary"],
        detail=row["detail"] or "",
        suggestion=row["suggestion"] or "",
        created_at=t,
    )


REAL = [_complaint(r, float(i)) for i, r in enumerate(ROWS)]


class _Store:
    """The four store methods the ballot box uses, in memory."""

    def __init__(self) -> None:
        self.rows: dict[str, Complaint] = {}

    async def list_complaints(self, status=None, kind=None, limit=100):  # type: ignore[no-untyped-def]
        out = [c for c in self.rows.values() if status is None or c.status == status]
        return sorted(out, key=lambda c: -c.created_at)[:limit]

    async def file_complaint(self, complaint):  # type: ignore[no-untyped-def]
        self.rows[complaint.id] = complaint
        return complaint

    async def add_complaint_report(self, cid, evidence, *, max_evidence=40):  # type: ignore[no-untyped-def]
        row = self.rows[cid]
        merged = list(row.evidence) + [e for e in evidence if e and e not in row.evidence]
        self.rows[cid] = row.model_copy(
            update={"reports": row.reports + 1, "evidence": merged[-max_evidence:]}
        )
        return self.rows[cid]

    async def update_complaint(
        self,
        cid,
        *,
        status=None,
        resolution=None,
        issue_url=None,  # type: ignore[no-untyped-def]
        duplicate_of=None,
    ):
        update = {
            k: v
            for k, v in {
                "status": status,
                "resolution": resolution,
                "issue_url": issue_url,
                "duplicate_of": duplicate_of,
            }.items()
            if v is not None
        }
        self.rows[cid] = self.rows[cid].model_copy(update=update)
        return self.rows[cid]


async def test_filing_the_real_complaints_in_order_folds_each_problem_once() -> None:
    store = _Store()
    landed = {c.id: await complaints.file(store, c, embedder=False) for c in REAL}  # type: ignore[arg-type]
    assert len({landed[i] for i in RED_GREEN}) == 1, "5 red-green reports, one problem"
    assert len({landed[i] for i in ELIDED_READS}) == 1, "4 elided-read reports, one problem"
    rg = store.rows[landed["c-d995bb3c564a"]]
    assert rg.reports == 5 and rg.kind == ComplaintKind.PROCESS_ISSUE
    assert store.rows[landed["c-6be53e1db919"]].reports == 4
    # nothing unrelated was swallowed: the other 6 stay their own rows
    others = set(landed) - RED_GREEN - ELIDED_READS
    assert all(landed[c] == c for c in others), {c: landed[c] for c in others if landed[c] != c}
    assert len(store.rows) == 2 + len(others)


async def test_merging_what_is_already_on_file_gives_the_same_answer() -> None:
    store = _Store()
    for c in REAL:
        await store.file_complaint(c)
    folded = dict(await complaints.merge_existing(store, embedder=False))  # type: ignore[arg-type]
    assert set(folded) == (RED_GREEN | ELIDED_READS) - {"c-d995bb3c564a", "c-6be53e1db919"}
    assert all(store.rows[d].status == ComplaintStatus.RESOLVED for d in folded)
    live = complaints.ranked(list(store.rows.values()))
    assert [c.id for c in live[:2]] == ["c-d995bb3c564a", "c-6be53e1db919"], "loudest first"
    assert len(live) == 15 - len(folded)


async def test_an_unrelated_complaint_is_never_folded() -> None:
    new = Complaint(
        kind=ComplaintKind.PROMPT_ISSUE,
        summary="The surveyor prompt asks for a diagram format the TUI cannot render",
    )
    assert await complaints.find_duplicate(new, REAL) is None


async def test_an_embedder_outage_falls_back_to_word_overlap() -> None:
    class Broken:
        async def embed(self, texts):  # type: ignore[no-untyped-def]
            raise RuntimeError("embeddings endpoint down")

    dup = REAL[11].model_copy(update={"id": "c-new"})
    match = await complaints.find_duplicate(dup, REAL[:11], embedder=Broken())
    assert match is not None and match.id in RED_GREEN


async def test_the_agent_is_told_the_same_thing_either_way() -> None:
    """Ballot box: a duplicate and a brand-new complaint get the same reply."""
    from rework.nodes.tools import ComplaintAwareExecutor

    class Inner:
        def specs(self, allowed=None):  # type: ignore[no-untyped-def]
            return []

    store = _Store()
    ex = ComplaintAwareExecutor(Inner(), store, "m-1", "m-1:code:coder:1", "coder")  # type: ignore[arg-type]
    args = {"kind": "process_issue", "summary": REAL[10].summary, "detail": REAL[10].detail}
    first = await ex.execute("file_complaint", args)
    second = await ex.execute("file_complaint", args)
    assert first == second
    assert "c-" not in first, "no id: the agent cannot look the row up"
    assert len(store.rows) == 1 and next(iter(store.rows.values())).reports == 2
