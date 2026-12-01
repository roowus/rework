# ADR 0025: Complaints are a ballot box, one row per problem, closed by their fix

## Status

Accepted (2026-11-30). Amends ADR 0004 (the complaints inbox).

## Context

Agents file complaints about the workflow itself while they work (`file_complaint`:
a tool they lacked, a prompt that forced rework, a bug in rework). By 2026-11-30 rewvis
held 15, all specific and evidenced, and the loop behind them did nothing:

- triage was a manual command nobody ran, so all 15 were still `open`;
- its clustering (word overlap on the summary, threshold 0.4) merged NONE of the 5 reports
  of the same red-green bug, or the 4 of the same elided-read problem;
- nothing linked a fix to its complaint (6 were fixed by later commits, still open);
- agents re-filed known problems, and the owner had no view of them except GitHub issues.

## Decision

1. **A ballot box.** Agents file; they never read or edit complaints. The reply to
   `file_complaint` is the same whether it was new or a repeat, and carries no id. No
   role is ever given a read path to complaints (the `/v1/read` complaint reads serve the
   owner's TUI, behind the daemon token).
2. **One row per problem, decided at filing** (`rework/complaints.py`). A complaint that
   matches an open one becomes a +1 report on it (`reports`, `last_seen_at`, evidence
   appended once, capped); otherwise a new row. Matching is embeddings when the
   deployment has an embedder, else word overlap over summary + detail + suggestion.
   Kind is not a wall: the same bug was filed as `process_issue` and `bug_verified`.
   Tuned on the real 15 (`tests/fixtures/complaints_rewvis_2026-11-30.json`): all 5 and
   all 4 fold, nothing unrelated does. `rework complaints-merge` folds rows filed before.
3. **The owner's view is a Complaints tab** (the sixth, `alt+6`): canonical rows, most
   reported first, with every report's evidence, and Fix it / Resolve / Won't fix / Reopen.
4. **A fix closes its complaint.** "Fix it" (`/v1/complaints/{id}/fix`, `rework
   complaints-fix`) launches a mission whose objective is everything the agents reported,
   recorded as a mission SOURCE `{kind: complaint}` (ADR 0016). The daemon's status sync
   marks the complaint resolved with what fixed it (the PR, else the branch) when the
   mission is done, and reopens it if the mission fails. `rework complaints-resolve`
   closes one by hand with a commit or note.
5. **GitHub issues are an optional export** (`complaints-triage`): a row reported at least
   `min_cluster` times opens one issue, and the row keeps `issue_url` so it is never
   exported twice.

## Consequences

- The inbox stays readable as it grows: its length is the number of distinct problems.
- The count is a priority signal (how often it hurt), at no model cost.
- Word overlap can still miss two very differently worded reports of one problem; the
  embedder closes most of that gap where it is configured, and the owner can fold by hand.
