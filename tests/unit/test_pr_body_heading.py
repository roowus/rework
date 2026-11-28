"""The PR body prints 'What changed' once. Found live (sandbox PR #1): the
orchestrator's summary opened with its own '## What changed', glued to the
prose on one line, under the body's own heading."""

from __future__ import annotations

from types import SimpleNamespace

from rework.kernel.state.records import Mission
from rework.orchestrator.engine import MissionRunner, _without_leading_heading


def test_a_repeated_heading_is_dropped_in_every_shape() -> None:
    assert _without_leading_heading("## What changed\n\nFixed add().", "what changed") == (
        "Fixed add()."
    )
    assert _without_leading_heading("## What changed **Bug:** add()", "what changed") == (
        "**Bug:** add()"
    )
    assert _without_leading_heading("### what changed:\nx", "what changed") == "x"


def test_other_headings_and_plain_text_are_left_alone() -> None:
    assert _without_leading_heading("## Root cause\nx", "what changed") == "## Root cause\nx"
    assert _without_leading_heading("Fixed add().", "what changed") == "Fixed add()."
    assert _without_leading_heading("", "what changed") == ""


def test_the_live_summary_yields_one_heading_in_the_pr_body() -> None:
    live = "## What changed **Bug:** `calc.py:add()` computed `a - b` instead of `a + b`."
    body = MissionRunner._pr_body(
        SimpleNamespace(),  # type: ignore[arg-type]
        Mission(id="m-x", objective="fix add"),
        {"summary": ""},
        None,
        live,
        [],
    )
    assert body.count("What changed") == 1
    assert "## What changed\n\n**Bug:** `calc.py:add()`" in body
