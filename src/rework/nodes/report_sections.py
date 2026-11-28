"""Modular report sections: the building blocks reports are assembled from
(ADR 0003 decision 4). Each section is one component: a prompt fragment telling
the model what to produce, a JSON-schema slice it must satisfy, and a renderer.
The caller's requested_sections picks them like checkboxes; an assembly is just
a list of keys. The truss audit format is the auditor's default assembly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ReportSection:
    key: str
    title: str
    prompt_fragment: str  # instructions for the model producing this section
    schema_slice: dict[str, Any]  # json-schema properties this section requires
    required_fields: tuple[str, ...] = field(default_factory=tuple)
    # safe values for fields the writer may omit: a forgotten field degrades to
    # these instead of discarding an otherwise valid report
    defaults: dict[str, Any] = field(default_factory=dict)


# kinds of test-quality finding the auditor files under `coverage`
COVERAGE_KINDS = ("untested_behavior", "vacuous_test")

FINDINGS = ReportSection(
    key="findings",
    title="Findings",
    prompt_fragment=(
        "List every finding with concrete evidence. Each finding needs: title,"
        " detail (what and why), evidence (file:line references you actually"
        " read, never invented), severity (critical|high|medium|low), verdict"
        " (CONFIRMED = you traced the consequence; PLAUSIBLE = suspicion),"
        " confidence 0.0-1.0. Group by severity. If nothing is wrong, say so"
        " explicitly rather than inventing findings. Do not nitpick."
    ),
    schema_slice={
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["title", "detail", "evidence", "severity", "verdict", "confidence"],
                "properties": {
                    "title": {"type": "string"},
                    "detail": {"type": "string"},
                    "evidence": {"type": "array", "items": {"type": "string"}},
                    "severity": {"enum": ["critical", "high", "medium", "low"]},
                    "verdict": {"enum": ["CONFIRMED", "PLAUSIBLE"]},
                    "confidence": {"type": "number"},
                },
            },
        }
    },
    required_fields=("findings",),
)

BLOCKERS = ReportSection(
    key="blockers",
    title="Blockers",
    prompt_fragment=(
        "List every question you could NOT answer from evidence, as a blocker:"
        " question (one sentence), options (2+ real options so the answer can"
        " be one word), recommendation (which option and why),"
        " why_cannot_answer (what evidence was missing). An explicit blocker"
        " is always better than a guess."
    ),
    schema_slice={
        "blockers": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["question", "options", "recommendation", "why_cannot_answer"],
                "properties": {
                    "question": {"type": "string"},
                    "options": {"type": "array", "minItems": 2, "items": {"type": "string"}},
                    "recommendation": {"type": "string"},
                    "why_cannot_answer": {"type": "string"},
                },
            },
        }
    },
    required_fields=("blockers",),
)

SUMMARY = ReportSection(
    key="summary",
    title="Summary",
    prompt_fragment="One paragraph: what was examined and the bottom line.",
    schema_slice={"summary": {"type": "string"}},
    required_fields=("summary",),
)

SUGGESTED_FIX = ReportSection(
    key="suggested_fix",
    title="Suggested fix",
    prompt_fragment=(
        "A concrete fix approach per actionable finding (approach, not the"
        " fix itself; name files and functions, note risks)."
    ),
    schema_slice={
        "suggested_fix": {"type": "string"},
    },
    required_fields=("suggested_fix",),
)

TESTS = ReportSection(
    key="tests",
    title="Tests that would catch the bug",
    prompt_fragment=(
        "The SMALLEST test that would CATCH THE BUG, not a suite. For each:"
        " name, what_it_pins (the behaviour), where (the file to add it to or"
        " the existing test file), should_fail_because (why it fails on the"
        " CURRENT code: the behaviour is missing, not a typo or an import"
        " error), command (the exact command that runs it). An empty list is"
        " legitimate only with a non-empty no_tests_reason (why no test can"
        " catch this); otherwise set no_tests_reason to an empty string."
    ),
    schema_slice={
        "tests": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["name", "what_it_pins", "where", "should_fail_because", "command"],
                "properties": {
                    "name": {"type": "string"},
                    "what_it_pins": {"type": "string"},
                    "where": {"type": "string"},
                    "should_fail_because": {"type": "string"},
                    "command": {"type": "string"},
                },
            },
        },
        "no_tests_reason": {"type": "string"},
    },
    required_fields=("tests", "no_tests_reason"),
    defaults={"tests": [], "no_tests_reason": ""},
)

RULED_OUT = ReportSection(
    key="ruled_out",
    title="Ruled out",
    prompt_fragment=(
        "Areas examined and found clean, with the evidence that rules them"
        " out, so downstream roles do not re-investigate the same ground."
    ),
    schema_slice={
        "ruled_out": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["area", "evidence"],
                "properties": {"area": {"type": "string"}, "evidence": {"type": "string"}},
            },
        }
    },
    required_fields=("ruled_out",),
)

CLASSIFICATION = ReportSection(
    key="classification",
    title="Classification",
    prompt_fragment=(
        "Judge the work itself: complexity (trivial|low|medium|high) and"
        " priority (critical|high|medium|low) with one-line justifications"
        " anchored in what you actually saw."
    ),
    schema_slice={
        "classification": {
            "type": "object",
            "required": ["complexity", "priority"],
            "properties": {
                "complexity": {"enum": ["trivial", "low", "medium", "high"]},
                "priority": {"enum": ["critical", "high", "medium", "low"]},
                "why": {"type": "string"},
            },
        }
    },
    required_fields=("classification",),
)

STANDING_ASSESSMENTS = ReportSection(
    key="standing_assessments",
    title="Standing assessments",
    prompt_fragment=(
        "The considered-and-OK pass, present even on a clean audit. One"
        " verdict line each: proportionality (is investment proportionate to"
        " value; name the largest accessory considered or 'no accessory'),"
        " complexity (is the task's apparent size right for what shipped),"
        " priority (does the actual consequence match the ask), coverage (are"
        " changed paths tested; business-critical gaps named; regression pins"
        " for touched shared behavior), business-logic risk (could existing"
        " flows change behavior; none|low|medium|high with justification)."
        " Whenever an assessment concludes badly, also raise it as a severity-"
        "ranked finding above."
    ),
    schema_slice={
        "standing_assessments": {
            "type": "object",
            "required": [
                "proportionality",
                "complexity",
                "priority",
                "coverage",
                "business_logic_risk",
            ],
            "properties": {
                "proportionality": {"type": "string"},
                "complexity": {"type": "string"},
                "priority": {"type": "string"},
                "coverage": {"type": "string"},
                "business_logic_risk": {"type": "string"},
            },
        }
    },
    required_fields=("standing_assessments",),
)

DISPOSITIONS = ReportSection(
    key="dispositions",
    title="Dispositions",
    prompt_fragment=(
        "One disposition per finding from the review, no silence: fixed"
        " (changed the code; name the commit), refuted (read the code, the"
        " claim is wrong; give ground truth), out-of-scope (real, predates"
        " this work), accepted (agreed, choosing not to act; the tradeoff),"
        " deferred (valid but parked; name where it is tracked)."
    ),
    schema_slice={
        "dispositions": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "required": ["finding_id", "action", "reason"],
                "properties": {
                    "finding_id": {"type": "string"},
                    "action": {
                        "enum": ["fixed", "refuted", "out-of-scope", "accepted", "deferred"]
                    },
                    "reason": {"type": "string"},
                    "commit": {"type": "string"},
                },
            },
        }
    },
    required_fields=("dispositions",),
)


WARNINGS = ReportSection(
    key="warnings",
    title="Warnings",
    prompt_fragment=(
        "List what this review could NOT cover, as short strings: unchecked"
        " paths, runtime that was unavailable, probes skipped. Empty list"
        " only when coverage was genuinely complete. This is the honesty"
        " valve: a reader must know what was traced versus assumed."
    ),
    schema_slice={
        "warnings": {
            "type": "array",
            "items": {"type": "string"},
        }
    },
    required_fields=("warnings",),
)


COVERAGE = ReportSection(
    key="coverage",
    title="Test coverage",
    prompt_fragment=(
        "Ask of every test the change relies on: can it actually fail? List"
        " coverage findings, each with kind (untested_behavior = changed"
        " behaviour no test pins; vacuous_test = a test that passes with the"
        " fix reverted or cannot fail), title, detail, evidence (command"
        " output you actually saw), severity (critical|high|medium|low). If"
        " the handoff claims red_green_verified, verify it yourself for at"
        " most 3 named tests: revert the fix hunk in your worktree, re-run the"
        " named command, and if it still passes report vacuous_test with the"
        " output as evidence; then restore the worktree. Empty list only when"
        " every changed behaviour is pinned by a test that can fail."
    ),
    schema_slice={
        "coverage": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["kind", "title", "detail", "evidence", "severity"],
                "properties": {
                    "kind": {"enum": list(COVERAGE_KINDS)},
                    "title": {"type": "string"},
                    "detail": {"type": "string"},
                    "evidence": {"type": "array", "items": {"type": "string"}},
                    "severity": {"enum": ["critical", "high", "medium", "low"]},
                },
            },
        }
    },
    required_fields=("coverage",),
    defaults={"coverage": []},
)


# ---- surveyor sections: a cited map of a codebase, read cold --------------

_WHERE = (
    " Every `where` / path value carries the file path AND line numbers"
    " (path/to/file.py:12-40) of code you actually read; never invent them."
)
_ITEMS = {"type": "array", "items": {"type": "object"}}

SURVEY_TITLE = ReportSection(
    key="title",
    title="Title",
    prompt_fragment="A short title for the survey (the project name and what it is).",
    schema_slice={"title": {"type": "string"}},
    required_fields=("title",),
)

SURVEY_LAYOUT = ReportSection(
    key="layout",
    title="Layout",
    prompt_fragment=(
        "The directory and module layout: one entry per meaningful top-level"
        " directory or module with {path, purpose}." + _WHERE
    ),
    schema_slice={"layout": _ITEMS},
    required_fields=("layout",),
)

SURVEY_ENTRY_POINTS = ReportSection(
    key="entry_points",
    title="Entry points",
    prompt_fragment=(
        "How the program starts or is used: CLIs, servers, workers, public"
        " APIs, as {name, where, purpose}." + _WHERE
    ),
    schema_slice={"entry_points": _ITEMS},
    required_fields=("entry_points",),
)

SURVEY_DEPENDENCIES = ReportSection(
    key="dependencies",
    title="Dependencies",
    prompt_fragment=(
        "Runtime and development dependencies that shape the design, as"
        " {name, kind (runtime|dev|service|tool), purpose, where}." + _WHERE
    ),
    schema_slice={"dependencies": _ITEMS},
    required_fields=("dependencies",),
)

SURVEY_CONFIG = ReportSection(
    key="config",
    title="Configuration",
    prompt_fragment=(
        "Configuration surfaces: env vars, config files, flags, as {name, where, purpose}." + _WHERE
    ),
    schema_slice={"config": _ITEMS},
    required_fields=("config",),
)

SURVEY_TESTS = ReportSection(
    # NOT "tests": that key is the REPORT's "tests that would catch the bug"
    # (#69). The surveyor's key says what it means: how this repo is tested.
    key="survey_tests",
    title="Tests",
    prompt_fragment=(
        "How the project is tested: an object with framework, command (the"
        " exact command), where (test directories, with paths), and notes"
        " (coverage gaps, slow or networked tests)."
    ),
    schema_slice={"survey_tests": {"type": "object"}},
    required_fields=("survey_tests",),
)

SURVEY_CI = ReportSection(
    key="ci",
    title="CI",
    prompt_fragment=(
        "What CI runs: an object with system, where (workflow file paths with"
        " line numbers) and checks (list of what is run: tests, lint, types)."
        " Say plainly when there is no CI."
    ),
    schema_slice={"ci": {"type": "object"}},
    required_fields=("ci",),
)

SURVEY_RISKS = ReportSection(
    key="risks",
    title="Risks",
    prompt_fragment=(
        "Concrete risks you saw, as {severity (critical|high|medium|low), area,"
        " detail, where}." + _WHERE + " Evidence over suspicion; no nitpicks."
        " Risks and gaps together are capped at 40: lead with the worst."
    ),
    schema_slice={
        "risks": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["severity", "area", "detail", "where"],
                "properties": {
                    "severity": {"enum": ["critical", "high", "medium", "low"]},
                    "area": {"type": "string"},
                    "detail": {"type": "string"},
                    "where": {"type": "string"},
                },
            },
        }
    },
    required_fields=("risks",),
)

SURVEY_GAPS = ReportSection(
    key="gaps",
    title="Gaps",
    prompt_fragment=(
        "What you could NOT establish or did not cover (unread areas, missing"
        " docs or tests, things only runtime would show), as short strings."
    ),
    schema_slice={"gaps": {"type": "array", "items": {"type": "string"}}},
    required_fields=("gaps",),
)

SURVEY_NEXT_STEPS = ReportSection(
    key="next_steps",
    title="Next steps",
    prompt_fragment=(
        "What a reader should do or look at next, as short strings, most"
        " valuable first. Describe; never implement."
    ),
    schema_slice={"next_steps": {"type": "array", "items": {"type": "string"}}},
    required_fields=("next_steps",),
)

SURVEY_REPORT = ReportSection(
    key="report",
    title="Report",
    prompt_fragment=(
        "The survey as a trimmed markdown body (under 120 lines) rendered from"
        " the fields above: headings, short bullets, file:line citations kept."
    ),
    schema_slice={"report": {"type": "string"}},
    required_fields=("report",),
)

SECTION_REGISTRY: dict[str, ReportSection] = {
    s.key: s
    for s in (
        SUMMARY,
        FINDINGS,
        BLOCKERS,
        SUGGESTED_FIX,
        TESTS,
        RULED_OUT,
        CLASSIFICATION,
        STANDING_ASSESSMENTS,
        COVERAGE,
        WARNINGS,
        DISPOSITIONS,
        SURVEY_TITLE,
        SURVEY_LAYOUT,
        SURVEY_ENTRY_POINTS,
        SURVEY_DEPENDENCIES,
        SURVEY_CONFIG,
        SURVEY_TESTS,
        SURVEY_CI,
        SURVEY_RISKS,
        SURVEY_GAPS,
        SURVEY_NEXT_STEPS,
        SURVEY_REPORT,
    )
}

# named assemblies: the default checkbox sets (ADR 0003: truss format is the
# auditor's default; investigator has its own)
ASSEMBLY_SURVEYOR = (
    "title",
    "summary",
    "layout",
    "entry_points",
    "dependencies",
    "config",
    "survey_tests",
    "ci",
    "risks",
    "gaps",
    "next_steps",
    "report",
)

ASSEMBLY_INVESTIGATOR = ("summary", "findings", "tests", "blockers")
ASSEMBLY_AUDIT = (
    "summary",
    "findings",
    "standing_assessments",
    "coverage",
    "warnings",
    "blockers",
)


def resolve_sections(requested: list[str] | None) -> list[ReportSection]:
    """Requested keys in registry order; unknown keys raise (caller bugs should
    be loud). None means the investigator default."""
    if requested is None:
        requested = list(ASSEMBLY_INVESTIGATOR)
    unknown = [k for k in requested if k not in SECTION_REGISTRY]
    if unknown:
        raise KeyError(f"unknown report sections: {unknown}")
    return [SECTION_REGISTRY[k] for k in SECTION_REGISTRY if k in set(requested)]


ORDER_KEY = "sections_order"

_ORDER_PROMPT = (
    f'You also choose the PRESENTATION ORDER: set "{ORDER_KEY}" to the keys'
    " above, ordered the way a reader should meet them. Lead with what answers"
    " 'what happened and what should I do'; put reference material (ruled-out"
    " ground, classifications, coverage warnings) last. Use exactly the keys"
    " you produced, each once."
)


def build_report_prompt(sections: list[ReportSection]) -> str:
    parts = [f"## {s.title}\n{s.prompt_fragment}" for s in sections]
    return "\n\n".join(parts) + "\n\n## " + "Presentation order\n" + _ORDER_PROMPT


def build_report_schema(sections: list[ReportSection]) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    required: list[str] = []
    for s in sections:
        properties.update(s.schema_slice)
        required.extend(s.required_fields)
    properties[ORDER_KEY] = {
        "type": "array",
        "items": {"type": "string", "enum": [s.key for s in sections]},
    }
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def apply_defaults(artifact: dict[str, Any], sections: list[ReportSection]) -> list[str]:
    """Fill omitted fields that have a safe default; returns the keys filled.
    When the artifact has a `warnings` list, each fill is noted there so a
    reader knows the section was defaulted, not judged empty."""
    filled: list[str] = []
    for s in sections:
        for key, value in s.defaults.items():
            if key not in artifact:
                artifact[key] = list(value) if isinstance(value, list) else value
                filled.append(key)
    if filled and isinstance(artifact.get("warnings"), list):
        artifact["warnings"].append(
            f"the report omitted {', '.join(filled)}; treated as empty, not as a clean result"
        )
    if _flag_untested(artifact, sections):
        filled.append("no_tests_reason")
    return filled


NO_TESTS_NO_REASON = "not provided: the investigator named no test and gave no reason"


def _flag_untested(artifact: dict[str, Any], sections: list[ReportSection]) -> bool:
    """An empty `tests` with a blank `no_tests_reason` is an omission, not a judgement.
    Make it self-describing (a marker reason plus a warning row when there is a
    `warnings` list) instead of passing silently; a real reason is left alone."""
    if not any(s.key == "tests" for s in sections):
        return False
    if artifact.get("tests") or str(artifact.get("no_tests_reason") or "").strip():
        return False
    artifact["no_tests_reason"] = NO_TESTS_NO_REASON
    if isinstance(artifact.get("warnings"), list):
        artifact["warnings"].append(NO_TESTS_NO_REASON)
    return True


def resolve_order(artifact: dict[str, Any], sections: list[ReportSection]) -> list[str]:
    """The artifact's presentation order: the model's sections_order when it
    lists produced sections, else the assembly order. Mechanical sanitizer:
    unknown keys dropped, duplicates collapsed, missing-but-present sections
    appended, run_stats never ordered (it is stamped, not authored)."""
    produced = [s.key for s in sections if artifact.get(s.key) is not None]
    order = artifact.get(ORDER_KEY)
    if isinstance(order, list):
        seen: set[str] = set()
        clean: list[str] = []
        for key in order:
            if isinstance(key, str) and key in produced and key not in seen:
                clean.append(key)
                seen.add(key)
        clean += [k for k in produced if k not in seen]
        return clean
    return produced


NOT_AUDITED = "not audited"  # fail-closed: no audit artifact is NOT an approval

# severities that block "done" on their own (the orchestrator must accept them
# explicitly with a reason, or revise; see the finish tool's accepted_findings)
BLOCKING_SEVERITIES = ("critical", "high", "medium")


def open_blockers(audit_artifact: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The artifact's unanswered blockers: questions the auditor could not settle
    from evidence. A blocker is open work, so it counts toward the verdict just
    like a finding."""
    blockers = (audit_artifact or {}).get("blockers") or []
    return [b for b in blockers if isinstance(b, dict)]


_COVER_MIN_CHARS = 20  # a containment match needs a real title, not a fragment


def covers(accepted_key: str, open_item: str) -> bool:
    """Does an accepted_findings entry name this open finding/blocker? Exact
    match first, then a containment match either way so a long title quoted
    slightly differently still counts (a model quotes titles imperfectly).

    Containment is deliberately strict: the excerpt must be at least
    _COVER_MIN_CHARS long, so one vague entry ("tests", "the caller may crash")
    cannot silently cover several unrelated findings. This is a soft matching
    heuristic for the judgment-call path, never a bypass of `audit_problem`,
    which is mechanical and exact."""
    if not accepted_key:
        return False
    item = open_item.strip().lower()
    if accepted_key == item:
        return True
    if len(accepted_key) < _COVER_MIN_CHARS:
        return False
    return accepted_key in item or item in accepted_key


def unanswered_blockers(
    audit_artifact: dict[str, Any] | None, accepted: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    """Open blockers that no accepted_findings entry answers (same matching rule
    as the finish rail, rails.covers)."""
    keys = {
        str(a.get("finding") or "").strip().lower()
        for a in accepted or []
        if isinstance(a, dict) and str(a.get("reason") or "").strip()
    }
    keys.discard("")
    return [
        b
        for b in open_blockers(audit_artifact)
        if not any(covers(key, str(b.get("question") or "")) for key in keys)
    ]


def _all_findings(audit_artifact: dict[str, Any] | None) -> list[Any]:
    """Findings plus coverage findings: a vacuous test blocks like any other."""
    art = audit_artifact or {}
    return [*(art.get("findings") or []), *(art.get("coverage") or [])]


def blocking_findings(audit_artifact: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Findings at medium severity or above: the ones a ship decision must
    account for (accepted with a reason, or fixed and re-audited)."""
    findings = _all_findings(audit_artifact)
    return [
        f
        for f in findings
        if isinstance(f, dict) and str(f.get("severity", "")).lower() in BLOCKING_SEVERITIES
    ]


ACCEPTED_FINDINGS_TITLE = "Accepted findings (shipped knowingly)"


def accepted_findings_section(accepted: list[dict[str, Any]] | None, level: int = 3) -> list[str]:
    """The one rendering of `accepted_findings` (what the mission shipped with
    open, and why): the PR body and the markdown report both build it from
    here so the two can never drift. Returns [] when nothing was accepted."""
    entries = [a for a in (accepted or []) if isinstance(a, dict) and str(a.get("finding") or "")]
    if not entries:
        return []
    out = [f"{'#' * level} {ACCEPTED_FINDINGS_TITLE}", ""]
    for a in entries:
        reason = str(a.get("reason") or "").strip() or "no reason recorded"
        out.append(f"- **{a.get('finding')}** — {reason}")
    return out


def mechanical_verdict(
    audit_artifact: dict[str, Any] | None,
    accepted: list[dict[str, Any]] | None = None,
) -> str:
    """The truss verdict mapping, applied mechanically and FAIL-CLOSED: no
    artifact (or an empty one) is 'not audited', never 'approve'; any critical
    finding or unanswered blocker -> request changes; any high -> approve with
    fixes; else approve.

    A blocker is a QUESTION the auditor could not settle. It stops counting
    once `accepted` (the mission's accepted_findings: each names an item and
    gives a reason) answers it. Found live (sandbox PR #1): a clean audit whose
    only blocker was "should the audit check the PR was opened?", answered with
    a reason, headlined the PR "request changes" above "No findings". A
    critical FINDING is a defect, not a question: accepting it never clears it."""
    if not audit_artifact:
        return NOT_AUDITED
    findings = [f for f in _all_findings(audit_artifact) if isinstance(f, dict)]
    severities = {str(f.get("severity", "")).lower() for f in findings}
    if "critical" in severities or unanswered_blockers(audit_artifact, accepted):
        return "request changes"
    if "high" in severities:
        return "approve with fixes"
    return "approve"
