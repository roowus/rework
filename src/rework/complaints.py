"""The complaints ballot box (ADR 0025).

Agents file complaints about the WORKFLOW (a tool they lacked, a prompt that
forced rework, a bug in rework itself). Like a ballot box: an agent puts its
complaint in and never sees or edits what is inside. The owner reads them, in
the Complaints tab.

What this module decides, once, for every path that files or folds one:
- a new complaint that describes a problem already on file is a +1 REPORT on
  that row (its evidence appended), never a new row. The agent is told nothing
  about it either way.
- similarity is mechanical: embeddings when the deployment has an embedder,
  otherwise word overlap over the summary, detail and suggestion.

Tuned on the 15 real complaints on rewvis (tests/fixtures/complaints_rewvis_
2026-11-30.json): the old summary-only rule at 0.4 merged nothing; this rule
merges all 5 red-green reports and all 4 elided-read reports with no false
merge. Kinds are NOT a wall: the same bug was filed as process_issue and as
bug_verified by different agents.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from rework.kernel.state.records import Complaint, ComplaintStatus
from rework.kernel.state.store import StateStore

log = logging.getLogger("rework.complaints")

# word-overlap (Jaccard) at or above this is the same problem (see module doc)
WORD_THRESHOLD = 0.15
# cosine at or above this, when an embedder is configured
EMBED_THRESHOLD = 0.82
# open complaints compared against on each filing (newest first)
COMPARE_LIMIT = 300

_STOP = frozenset(
    "the a an and or to of in on for with is it its was be by as at that this from not no"
    " but so my i me we our are were has have had any all into out only than then when"
    " which who what can cannot could would should one two three each".split()
)
_WORD = re.compile(r"[a-z][a-z0-9_-]{2,}")

OPENISH = (ComplaintStatus.OPEN, ComplaintStatus.TRIAGED, ComplaintStatus.ISSUE_OPEN)


def _stem(word: str) -> str:
    for suffix in ("ing", "ed", "es", "s"):
        if len(word) > 4 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


def text_of(complaint: Complaint) -> str:
    return " ".join(
        part for part in (complaint.summary, complaint.detail[:600], complaint.suggestion) if part
    )


def tokens(complaint: Complaint) -> set[str]:
    words = _WORD.findall(text_of(complaint).lower())
    return {_stem(w) for w in words if w not in _STOP}


def word_similarity(a: Complaint, b: Complaint) -> float:
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


async def find_duplicate(
    new: Complaint,
    candidates: list[Complaint],
    *,
    embedder: Any | None = None,
) -> Complaint | None:
    """The best on-file complaint `new` repeats, or None. Single-linkage: the
    closest candidate wins if it clears the threshold. A candidate that is
    itself a duplicate points at its canonical row instead."""
    pool = [c for c in candidates if c.id != new.id and c.duplicate_of is None]
    if not pool:
        return None
    if embedder:
        try:
            from rework.library.embeddings import cosine

            vectors = await embedder.embed([text_of(new), *(text_of(c) for c in pool)])
            scored = [(cosine(vectors[0], v), c) for v, c in zip(vectors[1:], pool, strict=False)]
            best_score, best = max(scored, key=lambda pair: pair[0])
            return best if best_score >= EMBED_THRESHOLD else None
        except Exception as exc:  # an embedder outage falls back, never blocks filing
            log.warning("complaint embedding failed, using word overlap: %s", exc)
    best_score, best = max(((word_similarity(new, c), c) for c in pool), key=lambda p: p[0])
    return best if best_score >= WORD_THRESHOLD else None


async def file(store: StateStore, complaint: Complaint, *, embedder: Any | None = None) -> str:
    """File one complaint: a +1 on a matching open row, else a new row.
    Returns the id of the row that now carries it (the caller does NOT tell
    the agent: ballot box)."""
    if embedder is None:
        from rework.library.embeddings import embeddings_from_env

        embedder = embeddings_from_env()
    elif embedder is False:  # explicit "no embedder" (tests, offline merges)
        embedder = None
    candidates: list[Complaint] = []
    for status in OPENISH:
        candidates += await store.list_complaints(status=status, limit=COMPARE_LIMIT)
    match = await find_duplicate(complaint, candidates, embedder=embedder)
    if match is not None:
        evidence = [complaint.summary, *complaint.evidence]
        if complaint.source_mission_id:
            evidence.append(
                f"reported again by {complaint.source_role or '?'} in {complaint.source_mission_id}"
            )
        await store.add_complaint_report(match.id, evidence)
        return match.id
    await store.file_complaint(complaint)
    return complaint.id


async def merge_existing(
    store: StateStore, *, embedder: Any | None = None
) -> list[tuple[str, str]]:
    """Fold duplicates already on file (rows filed before matching existed):
    oldest first, each later row that matches an earlier canonical one becomes
    `duplicate_of` it and adds a report there. Returns (duplicate, canonical)."""
    rows: list[Complaint] = []
    for status in OPENISH:
        rows += await store.list_complaints(status=status, limit=1000)
    rows.sort(key=lambda c: c.created_at)
    canonical: list[Complaint] = []
    folded: list[tuple[str, str]] = []
    for row in rows:
        if row.duplicate_of is not None:
            continue
        match = await find_duplicate(row, canonical, embedder=embedder)
        if match is None:
            canonical.append(row)
            continue
        await store.add_complaint_report(match.id, [row.summary, *row.evidence])
        await store.update_complaint(
            row.id,
            status=ComplaintStatus.RESOLVED,
            duplicate_of=match.id,
            resolution=f"duplicate of {match.id}",
        )
        folded.append((row.id, match.id))
    return folded


def ranked(rows: list[Complaint]) -> list[Complaint]:
    """The owner's list: canonical rows only, most-reported first, then newest."""
    live = [c for c in rows if c.duplicate_of is None]
    return sorted(live, key=lambda c: (-c.reports, -(c.last_seen_at or c.created_at)))


def fix_objective(complaint: Complaint) -> str:
    """The brief a fix mission starts from: everything the agents reported."""
    lines = [
        f"Fix a problem in rework's own workflow, reported {complaint.reports} time(s) by its"
        f" agents ({complaint.kind.value}).",
        "",
        f"Problem: {complaint.summary}",
    ]
    if complaint.detail:
        lines += ["", f"Detail: {complaint.detail}"]
    if complaint.suggestion:
        lines += ["", f"Suggested fix: {complaint.suggestion}"]
    if complaint.evidence:
        lines += ["", "Evidence:", *(f"- {e}" for e in complaint.evidence[:20])]
    return "\n".join(lines)


async def launch_fix(
    store: StateStore,
    complaint_id: str,
    *,
    repo: str | None = None,
    project_id: str | None = None,
    plan: str = "fix-pr",
    orchestrator_model: str | None = None,
) -> Any:
    """Create the mission that fixes a complaint. It is a mission SOURCE
    (ADR 0016): the daemon's status sync closes the complaint when it is done."""
    from rework.missions import create_mission

    complaint = await store.get_complaint(complaint_id)
    if complaint is None:
        raise KeyError(complaint_id)
    if complaint.duplicate_of:
        raise ValueError(f"{complaint_id} is a duplicate of {complaint.duplicate_of}: fix that one")
    if complaint.status == ComplaintStatus.RESOLVED:
        raise ValueError(f"{complaint_id} is already resolved: {complaint.resolution}")
    if orchestrator_model is None:
        from rework.config import default_model_id, load_catalog

        orchestrator_model = default_model_id(load_catalog())
    mission = await create_mission(
        fix_objective(complaint),
        repo=repo,
        project_id=project_id,
        plan=plan,
        store=store,
        orchestrator_model=orchestrator_model,
        title=f"Complaint: {complaint.summary[:60]}",
    )
    result = {**(mission.result or {}), "source": {"kind": "complaint", "item_id": complaint.id}}
    updated = await store.update_mission(mission.id, result=result)
    await store.update_complaint(complaint.id, status=ComplaintStatus.TRIAGED)
    return updated or mission
