"""The FINAL verdict counts what the mission answered.

Found live (roowus/rework-e2e-sandbox PR #1): a clean audit whose only blocker
was a question ("should the audit verify the PR was opened?"), answered in
accepted_findings with a reason, headlined the PR 'request changes' directly
above 'No findings (clean audit)'."""

from __future__ import annotations

from rework.nodes.report_sections import mechanical_verdict, unanswered_blockers

QUESTION = (
    "Should this audit verify that a pull request was actually opened, "
    "or is PR creation owned by the engine?"
)
CLEAN_WITH_BLOCKER = {"findings": [], "blockers": [{"question": QUESTION}]}


def test_an_answered_blocker_no_longer_forces_request_changes() -> None:
    assert mechanical_verdict(CLEAN_WITH_BLOCKER) == "request changes"
    answered = [{"finding": QUESTION, "reason": "the engine opens the PR after the audit"}]
    assert mechanical_verdict(CLEAN_WITH_BLOCKER, answered) == "approve"
    assert unanswered_blockers(CLEAN_WITH_BLOCKER, answered) == []


def test_an_entry_without_a_reason_answers_nothing() -> None:
    no_reason = [{"finding": QUESTION, "reason": "  "}]
    assert mechanical_verdict(CLEAN_WITH_BLOCKER, no_reason) == "request changes"


def test_an_answer_to_a_different_question_does_not_clear_this_one() -> None:
    other = [{"finding": "Should the README be rewritten in this PR?", "reason": "later"}]
    assert mechanical_verdict(CLEAN_WITH_BLOCKER, other) == "request changes"


def test_accepting_a_critical_finding_never_clears_it() -> None:
    critical = {"findings": [{"severity": "critical", "title": "deletes user data on retry"}]}
    accepted = [{"finding": "deletes user data on retry", "reason": "we accept it"}]
    assert mechanical_verdict(critical, accepted) == "request changes"


def test_high_findings_still_mean_approve_with_fixes() -> None:
    high = {
        "findings": [{"severity": "high", "title": "no error handling"}],
        "blockers": [{"question": QUESTION}],
    }
    answered = [{"finding": QUESTION, "reason": "engine-owned"}]
    assert mechanical_verdict(high, answered) == "approve with fixes"


def test_the_pr_body_headline_uses_the_answered_verdict() -> None:
    from types import SimpleNamespace

    from rework.kernel.state.records import Mission
    from rework.orchestrator.engine import MissionRunner

    body = MissionRunner._pr_body(
        SimpleNamespace(),  # type: ignore[arg-type]
        Mission(id="m-x", objective="fix add"),
        {"summary": "fixed"},
        SimpleNamespace(artifact=CLEAN_WITH_BLOCKER),  # type: ignore[arg-type]
        "fixed add()",
        [{"finding": QUESTION, "reason": "the engine opens the PR after the audit"}],
    )
    assert "Verdict: **approve**" in body
    assert "request changes" not in body
