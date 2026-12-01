"""The mission orchestrator (ADR 0007): an LLM that runs a mission by
delegating every piece of work to roles.

It never does mission work itself. Its tools spawn roles, wait for them, read
their handoffs, look in on running ones, cancel, talk to the owner and finish.
The engine keeps the rails: budget (burn gate), a runaway turn cap, owner
pause/cancel, escalation policies, and the plan's fixed final gates.

Recovery (CLAUDE.md rule 3): the conversation is persisted turn by turn (a chat
row with id `orch-<mission>`), every turn's system prompt carries a digest
rebuilt from store rows, and spawns are idempotent (deterministic run ids plus
the tool-call id recorded on the run), so a restarted daemon reloads the
conversation and carries on.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING, Any

from rework.budget_policy import (
    budget_policy,
    ensure_original,
    finite_usd,
    raises_summary,
    record_raise,
    try_auto_raise,
)
from rework.kernel.llm.adapters.retry import _is_transient
from rework.kernel.llm.types import ChatRequest, ToolSpec
from rework.kernel.state.records import (
    Charge,
    Chat,
    ChatMessage,
    EventRecord,
    EventType,
    GateStatus,
    Mission,
    MissionStatus,
    Run,
    RunStatus,
    orchestrator_chat_id,
)
from rework.kernel.state.records import run_id as make_run_id
from rework.logs import bind
from rework.orchestrator.engine import MAX_SEND_BACKS
from rework.orchestrator.rails import (
    CODER_HANDOFF,
    latest_handoff,
    reads_like_status_note,
    summary_is_substantive,
    writes_code,
)
from rework.orchestrator.rails import (
    accepted_findings as _accepted_findings,
)
from rework.orchestrator.rails import (
    audit_problem as _audit_problem,
)
from rework.orchestrator.rails import (
    findings_problem as _findings_problem,
)

log = logging.getLogger("rework.orchestrator")

if TYPE_CHECKING:
    from rework.orchestrator.engine import MissionRunner

MARKER = "You are the MISSION ORCHESTRATOR"
MAX_TURNS = 80  # runaway protection only; the budget is the real rail
TURN_EXTENSION = 40  # per owner approval at the cap
PREFERRED_FAILURE_LIMIT = 3  # failed turns in a row before leaving the chosen model
# waits when EVERY model fails transiently (an outage), about 7.5 minutes in all
OUTAGE_WAITS_S = (15.0, 30.0, 60.0, 120.0, 240.0)
MAX_IDLE_NUDGES = 3
# a reply cut off at max_tokens (typically all thinking) is not idleness: retry the
# turn once with a bigger budget, then once more at a lower effort
MAX_CUT_OFFS = 2
EFFORT_FLOOR_TOKENS = 16_384  # turn budget floor when thinking effort is set
MAX_TURN_TOKENS = 65_536  # ceiling for the bumped budget
_LOWER_EFFORT = {"high": "medium", "medium": "low"}
PROVIDER_FAILURE_LIMIT = 2  # failed runs on one model before spawn_role refuses it

STRICTNESS_LEVELS = ("light", "standard", "strict")
DEFAULT_STRICTNESS = "standard"

# The ONLY reasons a PR gate may be asked for (issue #36, owner decision
# 2026-11-14: most fixes -- especially ones the owner asked for -- ship with no
# gate). Single source of truth: the finish tool's schema enum, its validation
# and the prompt text all read this.
GATE_CATEGORIES: dict[str, str] = {
    "data_loss": "data loss or a destructive data migration",
    "security": "security, credentials, auth or permissions",
    "money": "money (billing, payments, paid resources)",
    "production_infrastructure": (
        "irreversible or production infrastructure (deploys, DNS, cloud resources, "
        "deleting user files)"
    ),
}
GATE_CATEGORY_NAMES = ", ".join(GATE_CATEGORIES)


def model_policy() -> tuple[str, str]:
    """(default model id, escalation model id) from config, read at RUNTIME so
    changing REWORK_DEFAULT_MODEL / REWORK_ESCALATION_MODEL changes the prompt
    text (and every role default) with no code change."""
    from rework.config import default_model_id, escalation_model_id

    return default_model_id(), escalation_model_id()


def render(text: str) -> str:
    """Fill the model-policy and gate-category placeholders in prompt/tool text."""
    default, escalation = model_policy()
    return (
        text.replace("$DEFAULT_MODEL", default)
        .replace("$ESCALATION_MODEL", escalation)
        .replace("$GATE_CATEGORIES", GATE_CATEGORY_NAMES)
    )


def _render_schema(node: Any) -> Any:
    """Every string inside a tool's JSON schema, placeholders filled. The
    policy text lives in the spawn_role `model` field's description, so
    rendering only the tool's top-level description would ship a literal
    `$DEFAULT_MODEL` to the model."""
    if isinstance(node, str):
        return render(node)
    if isinstance(node, dict):
        return {key: _render_schema(value) for key, value in node.items()}
    if isinstance(node, list):
        return [_render_schema(item) for item in node]
    return node


def render_tool(tool: ToolSpec) -> ToolSpec:
    """One tool with the configured model policy rendered into its description
    AND its input_schema (spawn_role's `model` field carries the policy)."""
    return tool.model_copy(
        update={
            "description": render(tool.description),
            "input_schema": _render_schema(tool.input_schema),
        }
    )


PLAYBOOKS: dict[str, str] = {
    "audit": (
        "Understanding work, no code changes: optionally spawn an investigator to scope "
        "the question, then spawn a `surveyor` (read-only) with the objective as its "
        "brief and read its map. Do NOT spawn a coder: there is no branch push and no "
        "PR. Finish with the survey's bottom line and the gaps and risks it cites."
    ),
    "echo": (
        "Plumbing check: spawn the `echo` role once with the objective as its brief, "
        "wait for it, then finish."
    ),
    "fix": (
        "Usual shape: an investigator finds out what is going on (cheap model, quick "
        "depth unless the problem is unclear); a coder implements the change in its "
        "own worktree and runs the tests; an auditor reviews the coder's diff. Every "
        "audit gets a `strictness` (light | standard | strict): pick it from RISK, not "
        "habit: change size, blast radius (auth, money, migrations, core control flow "
        "=> high), and what the last round found. Re-decide it EVERY round from the "
        "latest report: a first round that turned up real problems earns a stricter "
        "second round. Then LOOP: while the audit requests changes or reports a "
        "medium-or-higher finding that you are not willing to ship with, spawn the "
        "coder again with those findings in its brief (it continues on the previous "
        "coder's branch automatically) and audit again. Severity is the auditor's "
        "call, not a mechanical trigger: low notes alone do not need a revision, and "
        "shipping with a medium finding still open is YOUR judgment to make and to "
        "record in finish(accepted_findings=[...]) with a reason. If three rounds have "
        "not converged, ask_owner whether to continue. Skip the investigator when the "
        "change is small and obvious. Tests are a deliverable: spawn the auditor with a "
        "coverage mandate (can the coder's test actually fail?), and do not finish "
        "on a coder handoff that says tests.red_green_verified is false with no "
        "not_testable_reason (the finish rail refuses it). After you finish, the "
        "owner decides whether to ship."
    ),
    "fix-pr": (
        "Same shape and same revise-until-clean loop as fix: investigate (optional for "
        "small changes), code, audit, revise while the audit requests changes or has "
        "medium-or-higher findings you are not willing to ship (ask_owner after three "
        "rounds). Pick each audit's `strictness` from risk (size, blast radius, prior "
        "findings) and re-decide it every round from the latest report, never once for "
        "the whole mission.\n\n"
        "After a clean audited done, the ENGINE pushes the last coder's branch and opens "
        "the pull request itself, with no gate. Asking for a gate is the exception, and it "
        "is strict: pass ask_before_pr=true ONLY when the change falls in one of these four "
        "high-stakes categories ("
        + GATE_CATEGORY_NAMES
        + "), and set `gate_category` to that category: the `reason` must name it. A change "
        "the owner asked for is NEVER gated for being large, unusual, touching many files, "
        "or because the audit had findings you accepted: put those in the finish `summary`, "
        "which becomes the PR body the owner reads before merging. Agents never merge."
    ),
    "draft": (
        "Document work, not code: the deliverable is WRITING. Usual shape: (1) "
        "RESEARCH: spawn an investigator whose brief is to gather the facts with "
        "`web_search` and `fetch_url`, and to RECORD the source url of every claim it "
        "makes; (2) DRAFT: spawn a coder to write the report itself, citing those "
        "sources. For a draft mission the deliverable is a written report in the "
        "mission's Report tab, not a change to the repository, so the brief has to say "
        "so: do not write files into the target repo to carry the report; "
        "(3) REVIEW: spawn an auditor to check the draft claim by claim against the "
        "cited sources, to check any constraint the objective states (length, format, "
        "tone, audience), and to check that nothing about the OWNER is invented, "
        "assumed or guessed -- an unsupported personal detail is a high finding; "
        "(4) REVISE: while the audit requests changes, respawn the coder with the audit "
        "findings in its brief and review again (pick each audit's `strictness` from "
        "risk and re-decide it every round, as with fix). Use `ask_owner` for facts "
        "only the owner knows (their own details, preferences, commitments) BEFORE "
        "finalising: never guess them. THERE IS NO BRANCH PUSH AND NO PR: never push a "
        "branch and never open a pull request for a draft mission; it finishes with no "
        "gate because its deliverable is the report in its Report tab. If a draft "
        "mission discovers that code has to change, it says so in the Report tab and "
        "does not change code: the recovery is the owner relaunching on the fix plan."
    ),
}

RULES = """\
How you work:
- You are the manager: delegate. Every investigation, code change and review of
  real size is a role you spawn; roles are where the work is done, audited and
  paid for. You also have your own hands, in a worktree of the mission repo that
  always holds the newest handoff: read_file, search_code, list_dir, run_command,
  edit_file, write_file. Use them ONLY for short checks and steering: confirm or
  refute a role's claim before you rely on it, reproduce a reported failure,
  look up the one fact a brief needs, fix a trivial slip a coder left (a typo, a
  missed import). If a fix would take more than a few edits, spawn a coder.
- Your own edits are a change like any other: they are committed as a handoff
  the moment you call another tool, and an auditor must review them before you
  can finish (the engine refuses finish until it has).
- A role's question (an escalation) that needs research is work: you may spawn an
  investigator to find the answer, then answer_escalation with it.
- Roles run asynchronously and report back when they finish. Call `wait` to block
  until something happens. Check in on a running role (`check_in`) only when the
  work is hard or failure-prone; for easy work just wait for the handoff.
- You may run roles in parallel (several spawn_role calls in one turn), but be
  conservative: parallelism costs money and most missions are sequential.
- MODEL POLICY: run every role on the default model ($DEFAULT_MODEL). Escalate a
  role ONLY to the escalation model ($ESCALATION_MODEL), and only when (i) a run
  on the default model failed on the WORK (the change itself was wrong or
  incomplete), or (ii) it is a strict audit of a high-risk change (auth, money,
  migrations, core control flow). When you escalate, say WHY in the brief.
- Provider errors (timeouts, 5xx, rate limits) are NOT an escalation reason: they
  mean the endpoint is struggling, not that the model is too weak. Retry, or
  respawn that role on a model from a DIFFERENT provider at the same level
  (another model on the same provider hits the same endpoint); never move to
  a pricier tier just to retry. Do not pick a stronger tier for any other reason.
- Write every brief so the role can act without asking: what to do, why, what
  done looks like, and anything earlier roles found that it needs.
- Scope briefs to the objective. Pass findings along as context, but do not turn
  speculative side concerns into extra work items unless they block the goal: a
  one-line change deserves a one-line-sized mission.
- Read handoffs (`read_artifact`) before deciding what comes next.
- Spawn `surveyor` for understanding work (audit, map, survey or assess a codebase):
  it is read-only and returns a cited map. Spawn `auditor` only to check work
  another role just did (a coder's diff).
- Keep the owner informed with `message_owner` at meaningful moments only.
- Roles may ask you questions (`ask_orchestrator`); answer with `answer_escalation`
  when you can, or forward to the owner with `ask_owner(run_id=...)` when only they
  can decide. Never leave a role waiting.
- The owner may message you mid-mission; treat it as the latest word on intent.
- Steer a role that is drifting with `redirect` instead of cancelling it.
- Money: when the mission will need more than its budget, call request_budget
  (approval raises the cap); never ask about money with ask_owner.
- Cost: give every role a turn budget (`max_turns`) sized to the work, prefer quick
  investigations, and keep briefs tight. But money is the owner's call: never skip
  a needed revision or audit to save budget. The budget gate asks the owner before
  the cap is passed.
- Call `finish` when the mission's goal is met, or when it cannot be met (say why).
  You never open PRs and never merge. After a clean audited `done` the engine
  pushes the last coder's branch and opens the PR itself, with no gate. Asking
  for a gate is the strict exception: pass `ask_before_pr=true` plus a `reason`
  ONLY when the change falls in one of the four high-stakes categories
  ($GATE_CATEGORIES), and set `gate_category` to it. A change the owner asked for
  is NEVER gated for being large, unusual, touching many files, or because the
  audit had findings you accepted: those go in the finish `summary`, which
  becomes the PR body. A project setting can force that gate always or never.
  Merging is always the owner's decision. Never spawn a role to push, commit, or
  open PRs (each coder run also creates a new branch, so a "push" coder only adds
  noise).
- Respond with tool calls. Text without a tool call wastes a turn."""


def orchestrator_tools() -> list[ToolSpec]:
    """The orchestrator's tools. UNRENDERED templates: the descriptions and the
    spawn_role `model` schema still carry the $DEFAULT_MODEL / $ESCALATION_MODEL
    placeholders, so every caller must pass them through render_tool()."""
    return _TOOLS


_TOOLS: list[ToolSpec] = [
    ToolSpec(
        name="spawn_role",
        description=(
            "Start a role on a piece of work. Returns its run id. The run starts at once; "
            "call wait to hear back. Several calls in one turn run in parallel."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "role": {"type": "string", "description": "A role name from ROLES."},
                "step": {
                    "type": "string",
                    "description": "Short step name, e.g. investigate / code / audit. "
                    "Reusing a step name after it finished starts a new attempt.",
                },
                "brief": {"type": "string", "description": "What the role must do."},
                "inputs": {
                    "type": "object",
                    "description": "Optional context keys from the role's INPUTS, each set "
                    "to a run id or step name, optionally with .field (e.g. "
                    '{"diff": "code.diff"}). Usual wiring is automatic.',
                },
                "model": {
                    "type": "string",
                    "description": "Catalog id. Leave it OUT to run the role on the"
                    " default model ($DEFAULT_MODEL). The only other value you may"
                    " pass is the escalation model ($ESCALATION_MODEL), and only for"
                    " a run that already failed on the WORK or for a strict audit of"
                    " a high-risk change; provider errors (timeouts, 5xx, rate"
                    " limits) are never a reason to escalate.",
                },
                "effort": {"type": "string", "enum": ["low", "medium", "high"]},
                "max_turns": {
                    "type": "integer",
                    "description": "Tool-round budget for this role (cost control). "
                    "Defaults: investigator 20 (deep 45), surveyor 25, coder 40, auditor 25.",
                },
                "fresh": {
                    "type": "boolean",
                    "description": "Coders only: start from the original base instead of "
                    "continuing the previous coder's branch.",
                },
                "depth": {
                    "type": "string",
                    "enum": ["quick", "deep"],
                    "description": "Investigators only: quick (default) answers the brief and "
                    "stops; deep chases hypotheses to ground truth (costs more).",
                },
                "strictness": {
                    "type": "string",
                    "enum": list(STRICTNESS_LEVELS),
                    "description": "Auditors only: how hard the review looks. light = does it"
                    " do what the brief says, do tests and CI pass. standard (default) = light"
                    " + edge cases, scope, regressions. strict = standard + adversarial: hunt"
                    " failure modes, run the feature as the owner would, verify every claim in"
                    " the coder's summary. Pick it from risk and re-decide it EVERY round:"
                    " a fix that touched auth or core control flow after a round of findings"
                    " deserves strict even if round one was standard.",
                },
            },
            "required": ["role", "brief"],
        },
    ),
    ToolSpec(
        name="wait",
        description=(
            "Block until a role finishes, fails or escalates, or `minutes` pass. "
            "Returns what happened."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "minutes": {
                    "type": "number",
                    "description": "Wake up after this long even if nothing finished "
                    "(for check-ins). Omit to wait for the next report.",
                }
            },
        },
    ),
    ToolSpec(
        name="read_artifact",
        description="A finished role's handoff: summary, findings, verdict, diff excerpt.",
        input_schema={
            "type": "object",
            "properties": {"run_id": {"type": "string"}},
            "required": ["run_id"],
        },
    ),
    ToolSpec(
        name="check_in",
        description="A running role's recent steps (turns, tool calls, results).",
        input_schema={
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "last": {"type": "integer", "description": "How many steps (default 12)."},
            },
            "required": ["run_id"],
        },
    ),
    ToolSpec(
        name="cancel_run",
        description="Stop a role that is going nowhere. Say why.",
        input_schema={
            "type": "object",
            "properties": {"run_id": {"type": "string"}, "reason": {"type": "string"}},
            "required": ["run_id", "reason"],
        },
    ),
    ToolSpec(
        name="grant",
        description=(
            "Give a role run a permission it lacks (rework permissions: read, write, web,"
            " library-write, or tool:<library id>), when it asked for one with a reason."
            " You may grant what you hold yourself; anything more, and everything in the"
            " project's manual mode, goes to the owner automatically and this call waits"
            " for their answer. A RUNNING role gets the new tools on its next turn: do not"
            " spawn a replacement, and answer its question (answer_escalation) after the"
            " grant so it carries on."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "permission": {"type": "string"},
                "reason": {"type": "string", "description": "why this run needs it"},
            },
            "required": ["run_id", "permission", "reason"],
        },
    ),
    ToolSpec(
        name="answer_escalation",
        description="Answer a role that asked you something (see its question in wait/state).",
        input_schema={
            "type": "object",
            "properties": {"run_id": {"type": "string"}, "answer": {"type": "string"}},
            "required": ["run_id", "answer"],
        },
    ),
    ToolSpec(
        name="ask_owner",
        description=(
            "Ask the owner and wait for the answer. Use for decisions only they can make "
            "(intent, scope, risk, access). Pass run_id when a role's question is being "
            "forwarded: the role then receives the owner's answer directly."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "kind": {
                    "type": "string",
                    "enum": ["question", "choice", "permission", "task"],
                    "description": "question = free text; choice = pick one of options; "
                    "permission = allow/deny; task = the owner does something by hand.",
                },
                "options": {"type": "array", "items": {"type": "string"}},
                "run_id": {"type": "string"},
            },
            "required": ["question"],
        },
    ),
    ToolSpec(
        name="request_budget",
        description=(
            "Re-estimate this mission's budget once you have investigated, and raise the "
            "cap before it runs out (use this, never ask_owner, for money). The first "
            "raises are AUTOMATIC while the new cap stays within 2x the original "
            "budget, so a small increase costs nobody a wake-up; past that (or once the "
            "automatic raises are used) the owner is asked. Call it once with a "
            "reasoned number instead of topping up in small steps."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "max_usd": {"type": "number", "description": "The new cap you need."},
                "reason": {"type": "string", "description": "What is left and why."},
            },
            "required": ["max_usd", "reason"],
        },
    ),
    ToolSpec(
        name="redirect",
        description="Steer a running role: the instruction reaches it at its next turn.",
        input_schema={
            "type": "object",
            "properties": {"run_id": {"type": "string"}, "instruction": {"type": "string"}},
            "required": ["run_id", "instruction"],
        },
    ),
    ToolSpec(
        name="message_owner",
        description="A short progress note shown to the owner in their chat.",
        input_schema={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    ),
    ToolSpec(
        name="finish",
        description=(
            "End the mission. outcome done = goal met; failed = it cannot be met. "
            "Refused when no auditor has run, or a coder ran after the last audit: "
            "ship only what a fresh audit has seen, and only a coder handoff whose `tests` "
            "block is complete (red-green verified, or a not_testable_reason). When the "
            "latest audit still has open medium-or-higher findings or blockers, `done` "
            "needs accepted_findings with one reasoned entry per open finding."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "outcome": {"type": "string", "enum": ["done", "failed"]},
                "summary": {
                    "type": "string",
                    "description": "What happened, for the owner: what changed, why, and what "
                    "the audit found. This becomes the PR body ('## What changed') that a "
                    "reviewer reads, so write it for them; a status note such as 'finished', "
                    "'done' or 'all good' is rejected.",
                },
                "ask_before_pr": {
                    "type": "boolean",
                    "description": "Ask the owner to review before the PR opens. Default "
                    "false: after a clean audited `done` the engine opens the PR itself. "
                    "Reserved for the high-stakes categories below; a change the owner "
                    "asked for is never gated for size, unusualness or accepted findings "
                    "(say those in `summary`, which becomes the PR body).",
                },
                "gate_category": {
                    "type": "string",
                    "enum": list(GATE_CATEGORIES),
                    "description": "Only set when ask_before_pr is true; it names which "
                    "high-stakes category the change falls in: "
                    + "; ".join(f"{k} = {v}" for k, v in GATE_CATEGORIES.items())
                    + ". Anything else belongs in `summary`.",
                },
                "reason": {
                    "type": "string",
                    "description": "Required with ask_before_pr: one sentence naming the "
                    "high-stakes category and why this change is in it. Ignored unless "
                    "ask_before_pr is true.",
                },
                "accepted_findings": {
                    "type": "array",
                    "description": "Judgment, not a bypass: for every open medium-or-higher "
                    "finding or blocker in the latest audit that you are shipping anyway, "
                    "say which one and why it is acceptable. Missing coverage is refused.",
                    "items": {
                        "type": "object",
                        "required": ["finding", "reason"],
                        "properties": {
                            "finding": {
                                "type": "string",
                                "description": "The finding's title or id, as the audit wrote it.",
                            },
                            "reason": {
                                "type": "string",
                                "description": "Why shipping with this open is the right call.",
                            },
                        },
                    },
                },
            },
            "required": ["outcome", "summary"],
        },
    ),
]

# usual wiring: context a role gets automatically from the latest finished run
# of the producing role (explicit `inputs` override it)
# consumer role -> context key -> (producer, field). A producer is a role name,
# or CODER_HANDOFF for "the latest code-writing handoff", whichever role left
# it (the coder or a harness, ADR 0015). Keyed by role name for code-writing
# producers was the bug: an auditor after a harness run got no diff at all.
AUTO_WIRING: dict[str, dict[str, tuple[str, str | None]]] = {
    "coder": {"investigation": ("investigator", None)},
    "harness": {"investigation": ("investigator", None)},
    "auditor": {
        "diff": (CODER_HANDOFF, "diff"),
        "worktree_path": (CODER_HANDOFF, "worktree"),
        "coder_tests": (CODER_HANDOFF, "tests"),
        "base_sha": (CODER_HANDOFF, "base_sha"),
        "changed_files": (CODER_HANDOFF, "changed_files"),
        "investigation": ("investigator", None),
    },
}

TERMINAL = {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.ABORTED}


class ToolError(Exception):
    """A tool call the orchestrator got wrong: returned to it as text."""


GATE_ASK_REFUSED = (
    "ask_before_pr is refused: a PR gate is only for the four high-stakes "
    f"categories ({GATE_CATEGORY_NAMES}). The engine requires BOTH a non-empty "
    "`reason` (meant to name the category; the owner sees it in the gate question, "
    "next to the category) AND a `gate_category` from that list. Call finish again "
    "with both set, or with ask_before_pr unset or false and the engine opens the PR "
    "without a gate; anything else that makes the owner look twice (a large diff, "
    "many files, an unusual-looking change, audit findings you accepted) belongs in "
    "the `summary`, which becomes the PR body."
)


def _gate_ask(args: dict[str, Any]) -> tuple[bool, str, str]:
    """Read and STRICTLY validate finish's PR-gate request (issue #36): the owner
    decided most fixes -- especially ones the owner asked for -- ship ungated, so
    a gate is only for the four high-stakes categories. The mechanical rule is a
    non-empty `reason` plus a `gate_category` in the enum (the reason is meant to
    name it, and is shown to the owner beside it). Returns (ask, reason, category);
    raises ToolError when the ask is invalid."""
    if not bool(args.get("ask_before_pr")):
        return False, "", ""
    reason = str(args.get("reason") or "").strip()
    category = str(args.get("gate_category") or "").strip().lower()
    if not reason or category not in GATE_CATEGORIES:
        raise ToolError(GATE_ASK_REFUSED)
    return True, reason, category


def orchestrator_run_id(mission_id: str) -> str:
    """Pseudo run id for the orchestrator's own events and charges (no Run row:
    the supervisor must never try to build it as a role)."""
    return make_run_id(mission_id, "orchestrate", "orchestrator", 1)


def _short(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= limit else text[: limit - 1] + "…"


# a finish summary leads the PR body ("## What changed"), so a status note like
# "FINISHED ALREADY." (PR #34) is refused. The rule itself lives in rails.py so
# both drivers share one implementation.
_substantive_summary = summary_is_substantive
_reads_like_status_note = reads_like_status_note

# where an entry's calls go when it leaves base_url unset (the adapters'
# defaults; see kernel/llm/adapters)
_DEFAULT_ENDPOINTS = {
    "anthropic": "https://api.anthropic.com",
    "openai": "https://api.openai.com/v1",
}


def endpoint_of(entry: Any) -> str:
    """The URL this catalog entry's calls actually reach: its base_url, or the
    adapter's default. Found live (m-b928ea6d51bc): after an Anthropic timeout
    the orchestrator promised a retry "on a different model" and picked
    claude-opus-4-5 -- the same api.anthropic.com endpoint that had just failed,
    and the priciest tier -- because the catalog it was shown named model ids
    only. Provider + endpoint is what makes "different endpoint" checkable."""
    if entry.base_url:
        return str(entry.base_url)
    return _DEFAULT_ENDPOINTS.get(str(entry.provider), "provider default")


def artifact_summary(artifact: dict[str, Any] | None) -> str:
    """One line a model can scan: summary, verdict, counts."""
    if not artifact:
        return "no artifact"
    bits = []
    if artifact.get("verdict"):
        bits.append(f"verdict={artifact['verdict']}")
    if artifact.get("summary"):
        bits.append(_short(str(artifact["summary"]), 220))
    if artifact.get("findings"):
        bits.append(f"{len(artifact['findings'])} findings")
    if artifact.get("diff"):
        lines = str(artifact["diff"]).splitlines()
        adds = sum(1 for x in lines if x.startswith("+") and not x.startswith("+++"))
        dels = sum(1 for x in lines if x.startswith("-") and not x.startswith("---"))
        bits.append(f"diff +{adds}/-{dels}")
    if artifact.get("blockers"):
        bits.append(f"{len(artifact['blockers'])} blockers")
    return "; ".join(bits) or _short(artifact, 200)


class MissionOrchestrator:
    def __init__(self, runner: MissionRunner, mission: Mission) -> None:
        self.r = runner
        self.mission = mission
        self.store = runner._store
        self.bus = runner._bus
        self.mid = mission.id
        self.chat_id = orchestrator_chat_id(mission.id)
        self.run_id = orchestrator_run_id(mission.id)
        plan = mission.plan or {}
        orch = plan.get("orchestrator") or {}
        self.playbook = str(plan.get("playbook") or "fix")
        catalog = runner._catalog
        wanted = str(orch.get("model") or "")
        try:
            self.entry = catalog.resolve(wanted) if wanted else self._default_entry()
        except Exception:
            self.entry = self._default_entry()
        self.effort = orch.get("effort") or None
        self.history: list[dict[str, Any]] = []
        self.seen: dict[str, str] = {}  # run id -> status already reported
        self.questions_seen: set[str] = set()  # escalation ids already reported
        self._preferred_failures = 0  # consecutive turns the chosen model failed
        self.owner_seq = 0  # last owner message delivered
        # every event of the mission, read forward with a seq cursor (found
        # live: events_since(0, limit=N) returns the OLDEST N events, so on a
        # 9000-event mission owner messages and check-ins were invisible)
        self._events: list[Any] = []
        self._event_cursor = 0
        self.finished: tuple[str, str] | None = None
        # the finish this mission had ALREADY recorded when this run loaded, if
        # its summary would lead a PR body. The status-note rail reuses ONLY
        # this: a finish accepted earlier in THIS run is an intermediate note,
        # not a restart boundary (see _load and the finish branch of _dispatch)
        self._resumed_finish_summary: str | None = None
        # findings the orchestrator shipped with, and its reason for each: the
        # one mechanical rail that blocks finish(done) requires them (see
        # _enforce_findings_accepted), and they lead the mission report/PR body
        self.accepted_findings: list[dict[str, str]] = []
        # the orchestrator's optional request for a human look before the PR
        # opens (engine opens the PR directly after a clean audited `done`)
        self.ask_before_pr = False
        self.pr_reason = ""
        self.pr_gate_category = ""
        self._providers: dict[str, Any] = {}
        # built once per orchestrator: the model-policy text is rendered from
        # config and the system prompt stays byte-stable for prompt caching
        from rework.orchestrator.workspace_tools import OrchestratorWorkspace

        # its own hands (owner decision 2026-11-30): read/search/run/edit in its
        # own worktree, for short checks and steering; edits are audited
        self.workspace = OrchestratorWorkspace(runner, mission)
        own = self.workspace.specs() if self.workspace.available else []
        self.tools = [render_tool(t) for t in orchestrator_tools()] + own

    def _usable(self) -> list[Any]:
        """Catalog entries this daemon can actually call (real ones first)."""
        return self.r._catalog.usable()

    def _default_entry(self) -> Any:
        """The orchestrator's OWN model when the plan names none: the configured
        default (REWORK_DEFAULT_MODEL), resolved against this catalog. Cost
        control starts with the orchestrator; a stronger tier is never an
        automatic choice."""
        from rework.config import default_model_id

        catalog = self.r._catalog
        try:
            return catalog.resolve(default_model_id(catalog))
        except Exception:
            return catalog.strongest_usable() or catalog.all()[0]

    # -- provider ------------------------------------------------------------

    def provider(self, entry: Any = None) -> Any:
        """One provider per catalog entry. Timeouts are NOT retried on the same
        model: _think answers that turn with the next model instead."""
        entry = entry or self.entry
        if self.r._provider is not None:
            return self.r._provider  # tests inject a scripted one
        if entry.id not in self._providers:
            from rework.kernel.llm.adapters import build_provider
            from rework.kernel.llm.adapters.retry import with_retries

            self._providers[entry.id] = with_retries(build_provider(entry), retry_timeouts=False)
        return self._providers[entry.id]

    # -- persistence -------------------------------------------------------

    async def _load(self) -> None:
        chat = await self.store.get_chat(self.chat_id)
        if chat is None:
            await self.store.create_chat(
                Chat(
                    id=self.chat_id,
                    title=f"orchestrator {self.mid}",
                    project_id=self.mission.project_id,
                    model_id=self.entry.id,
                    effort=self.effort,
                    mission_id=self.mid,
                )
            )
            return
        self.history = [m.body for m in await self.store.chat_messages(self.chat_id) if m.body]
        self.owner_seq = max(
            [int(m.get("owner_seq") or 0) for m in self.history if m.get("role") == "user"] + [0]
        )
        # what this mission had recorded BEFORE this run started: the only
        # summary a status-note finish may reuse (PR #34). Captured here, from
        # the freshly loaded history, so a finish accepted later in THIS run
        # cannot masquerade as a pre-restart one.
        recorded = self._recorded_finish()
        self._resumed_finish_summary = (
            " ".join(recorded[1].split())
            if recorded is not None and _substantive_summary(recorded[1])
            else None
        )

    async def _append(self, message: dict[str, Any], display: str = "") -> None:
        self.history.append(message)
        await self.store.append_chat_message(
            ChatMessage(chat_id=self.chat_id, role=message["role"], body=message, display=display)
        )

    async def _emit(self, kind: str, **payload: Any) -> None:
        await self.bus.publish(
            EventRecord(
                mission_id=self.mid,
                run_id=self.run_id,
                type=EventType.PROGRESS,
                payload={"trajectory": kind, "actor": "orchestrator", **payload},
            )
        )

    async def _note(self, text: str, **extra: Any) -> None:
        await self.bus.publish(
            EventRecord(
                mission_id=self.mid,
                run_id=self.run_id,
                type=EventType.INFO,
                payload={"note": text, "actor": "orchestrator", **extra},
            )
        )

    # -- main loop ---------------------------------------------------------

    async def run(self) -> None:
        bind(mission=self.mid, run=self.run_id, role="orchestrator")
        log.info("orchestrator start: model=%s playbook=%s", self.entry.id, self.playbook)
        await self._load()
        # A PAUSED mission comes back after a daemon restart (so a resume from
        # any machine is honoured) but must not touch anything until resumed:
        # found live on rewvis, recovery restarted the paused mission's coder
        # and re-ran the orchestrator's interrupted tool call, and the hold
        # check before the next turn stopped them only seconds later.
        if await self.r._owner_signal() == "paused":
            if await self.r._pause_until_resumed() == "cancelled":
                return
        await self._recover_runs()
        if not self.history:
            await self._append(
                {
                    "role": "user",
                    "content": f"Mission objective: {self.mission.objective}\n\nBegin.",
                },
                display=self.mission.objective,
            )
        else:
            self.finished = self._recorded_finish()
            if self.finished is None:
                await self._finish_interrupted_turn()
        send_backs = 0
        while True:
            if self.finished is None:
                await self._loop()
            if self.finished is None:
                return  # cancelled by the owner or the burn gate
            outcome, summary = self.finished
            results = await self._results_by_role()
            audit = results.get("audit")
            ship, pr_url = (None, None)
            if outcome == "done":
                # Persist the orchestrator's finish summary and accepted_findings
                # into mission.result BEFORE _final_gates runs, so _create_pr /
                # _pr_body reads the real summary instead of falling back to the
                # coder's handoff text. (Fix: PR #21 — _synthesize was called after
                # _final_gates, so result["summary"] was empty when _pr_body ran.)
                _current = await self.r._store.get_mission(self.mid)
                _pre = dict((_current.result if _current else None) or {})
                if summary:
                    _pre["summary"] = summary
                if self.accepted_findings:
                    _pre["accepted_findings"] = self.accepted_findings
                await self.r._store.update_mission(self.mid, result=_pre)
                ship, pr_url, sent_back = await self.r._final_gates(
                    self.mission,
                    results,
                    audit.artifact if audit else None,
                    ask_before_pr=self.ask_before_pr,
                    reason=self.pr_reason,
                    gate_category=self.pr_gate_category,
                )
                if sent_back:
                    # the owner sent the work back: the engine already queued their
                    # feedback as an owner message and flipped the mission to
                    # RUNNING. Un-finish and re-enter the turn loop so the
                    # orchestrator revises, re-audits and reaches a FRESH gate.
                    send_backs += 1
                    if send_backs > MAX_SEND_BACKS:
                        await self.r._synthesize(
                            self.mid,
                            None,
                            outcome="failed",
                            summary=f"owner sent the mission back more than {MAX_SEND_BACKS} "
                            "times; giving up",
                        )
                        return
                    await self._note(f"owner sent the mission back (#{send_backs}); resuming")
                    self.finished = None
                    continue
            self.r._pr_url = pr_url
            await self.r._synthesize(
                self.mid,
                ship,
                outcome=outcome,
                summary=summary,
                accepted_findings=self.accepted_findings,
            )
            return

    def _output_budget(self, entry: Any, effort: str | None) -> int:
        """Output tokens for one turn: the entry's max_output; thinking shares it,
        so with an effort set it is never below EFFORT_FLOOR_TOKENS."""
        budget = int(getattr(entry, "max_output", 0) or 4096)
        return max(budget, EFFORT_FLOOR_TOKENS) if effort else budget

    async def _loop(self) -> None:
        idle = 0
        cut_offs = 0
        budget: int | None = None  # per-turn overrides, set only by a cut-off retry
        effort: str | None = None
        turns = sum(1 for m in self.history if m.get("role") == "assistant")
        while self.finished is None:
            signal = await self._owner_gate()
            if signal == "cancelled":
                await self.r._synthesize(self.mid, None)
                return
            if turns >= await self._turn_cap():
                # ask, don't fail: found live, the cap killed a large mission one
                # step before its PR, with every role's work committed
                if not await self._ask_more_turns(turns):
                    await self._note(f"turn cap reached at {turns}; owner declined more")
                    self.finished = ("failed", f"orchestrator hit its turn cap ({turns} turns)")
                    return
                continue
            turns += 1
            await self._deliver_owner_messages()
            result = await self._think(max_tokens=budget, effort=effort)
            if result is None:
                return
            if (
                not result.tool_calls
                and result.stop_reason == "max_tokens"
                and cut_offs < MAX_CUT_OFFS
            ):
                # cut off mid-thought, not idle: retry with more room, then less effort
                cut_offs += 1
                used_effort = effort or self.effort
                used_budget = budget or self._output_budget(self.entry, used_effort)
                if cut_offs == 1:
                    new_budget = min(max(used_budget * 2, used_budget), MAX_TURN_TOKENS)
                    new_effort = used_effort
                else:
                    new_budget = used_budget
                    new_effort = _LOWER_EFFORT.get(used_effort or "", used_effort and "low")
                await self._note(
                    f"orchestrator reply cut off at the output limit (retry {cut_offs}/"
                    f"{MAX_CUT_OFFS}): effort {used_effort or 'none'} -> {new_effort or 'none'}, "
                    f"budget {used_budget} -> {new_budget} tokens"
                )
                budget, effort = new_budget, new_effort
                await self._append(
                    {
                        "role": "user",
                        "content": "[Your reply hit the output limit and was cut off before "
                        "you made a tool call. Think briefly, then respond with a tool call.]",
                    }
                )
                continue
            if not result.tool_calls:
                idle += 1
                if idle >= MAX_IDLE_NUDGES:
                    self.finished = ("failed", "orchestrator stopped calling tools")
                    return
                await self._append(
                    {
                        "role": "user",
                        "content": "Respond with tool calls only (spawn_role, wait, "
                        "read_artifact, check_in, redirect, answer_escalation, ask_owner, "
                        "cancel_run, message_owner or finish).",
                    }
                )
                continue
            idle = 0
            cut_offs = 0
            budget = effort = None
            await self._execute_calls(result.tool_calls)

    async def _owner_gate(self) -> str:
        """Owner pause/cancel and the burn gate, before every turn."""
        signal = await self.r._owner_signal()
        if signal == "cancelled":
            return "cancelled"
        if signal == "paused":
            if await self.r._pause_until_resumed() == "cancelled":
                return "cancelled"
            await self._restart_live_runs()
        if self.r._supervisor is not None:
            # A transient database error that escaped a role run has to leave
            # this loop too: the run row never goes terminal, so waiting on it
            # strands the mission instead of requeueing it.
            await self.r._supervisor.check_fatal()
        if await self.r._burn_gate_hit() == "cancelled":
            return "cancelled"
        return "ok"

    async def _think(self, max_tokens: int | None = None, effort: str | None = None) -> Any:
        # the system prompt is STATIC for the whole mission (prompt caching
        # works on exact prefixes); the live state rides in a trailing message
        # that is never persisted
        state = f"CURRENT STATE (rebuilt from the database for this turn):\n{await self._state()}"
        self._compact_history()
        messages = [*self.history, {"role": "user", "content": state}]
        system = await self._system_prompt()
        entry = self.entry
        tried: set[str] = set()
        outage = list(OUTAGE_WAITS_S)
        while True:
            request = ChatRequest(
                model=entry.model,
                system=system,
                messages=messages,
                tools=self.tools,
                max_tokens=max_tokens or self._output_budget(entry, effort or self.effort),
                effort=effort or self.effort,
                session_id=self.run_id,
            )
            try:
                result = await self.provider(entry).complete(request)
                break
            except Exception as exc:
                log.exception("orchestrator model call failed")
                await self.bus.publish(
                    EventRecord(
                        mission_id=self.mid,
                        run_id=self.run_id,
                        type=EventType.INFO,
                        payload={"error": f"orchestrator model call failed: {exc}"[:400]},
                    )
                )
                # never fail the mission while another model can answer. Found
                # live: kimi-k3 stalls on ~6% of calls and a stalled request
                # stalls again when re-sent; the mission (work done, one step
                # from its PR) was failed while flash was healthy
                tried.add(entry.id)
                preferred = entry.id == self.entry.id
                if preferred:
                    self._preferred_failures += 1
                fallback = next(
                    (
                        e
                        for e in sorted(self._usable(), key=lambda e: (-e.tier, e.cost_in_per_mtok))
                        if e.id not in tried
                    ),
                    None,
                )
                if fallback is None and outage and _is_transient(exc):
                    # every model failed on a transient error: the network or
                    # the provider is down, not the mission. Found live: a
                    # connection drop failed a mission mid-way (all catalog
                    # models share one provider). Wait, then start over.
                    pause = outage.pop(0)
                    await self._note(
                        f"every model failed ({type(exc).__name__}); provider or network "
                        f"down? retrying in {pause:.0f}s"
                    )
                    await asyncio.sleep(pause)
                    tried.clear()
                    entry = self.entry
                    continue
                if fallback is None:
                    self.finished = ("failed", f"orchestrator model call failed: {exc}"[:300])
                    return None
                if preferred and self._preferred_failures >= PREFERRED_FAILURE_LIMIT:
                    await self._note(
                        f"orchestrator model {entry.id} failed {self._preferred_failures} "
                        f"turns in a row; switching to {fallback.id} for the rest"
                    )
                    self.entry = fallback
                    self._preferred_failures = 0
                else:
                    await self._note(
                        f"orchestrator model {entry.id} failed ({type(exc).__name__}); "
                        f"{fallback.id} answers this turn"
                    )
                entry = fallback
        if entry.id == self.entry.id:
            self._preferred_failures = 0
        usage = result.usage
        await self.store.charge(
            Charge(
                mission_id=self.mid,
                run_id=self.run_id,
                model=entry.model,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cached_tokens=usage.cached_tokens,
                cost_usd=entry.estimate_cost(
                    usage.input_tokens, usage.output_tokens, usage.cached_tokens
                ),
            )
        )
        message: dict[str, Any] = {"role": "assistant", "content": result.text or ""}
        if result.thinking_blocks:
            message["thinking_blocks"] = result.thinking_blocks
        if result.tool_calls:
            message["tool_calls"] = [
                {"id": tc.id, "name": tc.name, "arguments": dict(tc.arguments or {})}
                for tc in result.tool_calls
            ]
        await self._append(message, display=result.text or "")
        turn = sum(1 for m in self.history if m.get("role") == "assistant")
        await self._emit(
            "turn",
            turn=turn,
            text=(result.text or "")[:400],
            tools=[tc.name for tc in result.tool_calls],
            tokens=usage.input_tokens + usage.output_tokens,
        )
        return result

    async def _execute_calls(self, calls: list[Any]) -> None:
        # non-blocking tools first, so a spawn and a wait in one turn work
        ordered = sorted(calls, key=lambda c: c.name in ("wait", "finish"))
        for call in ordered:
            args = dict(call.arguments or {})
            log.info(
                "orchestrator %s %s",
                call.name,
                _short(_args_line(args), 200),
                extra={"tool": call.name},
            )
            await self._emit("tool_call", name=call.name, arguments=_short(_args_line(args), 300))
            try:
                output = await self._dispatch(call.id, call.name, args)
                error = ""
            except ToolError as exc:
                output, error = f"error: {exc}", str(exc)
                log.info("orchestrator tool error: %s", exc)
            except Exception as exc:  # a tool bug must not kill the mission
                log.exception("orchestrator tool %s crashed", call.name)
                output = f"error: {type(exc).__name__}: {exc}"
                error = output
            await self._emit(
                "tool_result", name=call.name, result=_short(output, 400), error=error[:200]
            )
            await self._append(
                {"role": "tool", "tool_call_id": call.id, "name": call.name, "content": output}
            )
            if self.finished is not None:
                return

    def _recorded_finish(self) -> tuple[str, str] | None:
        """A `finish` already executed before a restart (its tool result is in
        the history). Found live: a daemon restart while the mission waited at
        its final gate re-entered the loop and spent a model call re-deciding
        what it had already decided."""
        answered = {
            m.get("tool_call_id"): m.get("content") for m in self.history if m.get("role") == "tool"
        }
        for message in reversed(self.history):
            if message.get("role") == "user" and message.get("owner_seq"):
                return None  # the owner spoke after any finish (send-back): not finished
            for call in message.get("tool_calls") or []:
                if call.get("name") == "finish" and answered.get(call.get("id")) == "finished":
                    args = call.get("arguments") or {}
                    self.accepted_findings = _accepted_findings(args.get("accepted_findings"))
                    # a replay of a pre-strictness record must not resurrect a
                    # gate the live rule would have refused: downgrade to no ask
                    try:
                        ask, reason, category = _gate_ask(args)
                    except ToolError:
                        ask, reason, category = False, "", ""
                    self.ask_before_pr = ask
                    self.pr_reason = reason
                    self.pr_gate_category = category
                    return (str(args.get("outcome") or "done"), str(args.get("summary") or ""))
        return None

    async def _finish_interrupted_turn(self) -> None:
        """A crash between recording an assistant turn and its tool results
        leaves calls unanswered; providers reject that history. Re-execute them
        (spawn is idempotent by call id)."""
        last = next((m for m in reversed(self.history) if m.get("role") == "assistant"), None)
        if last is None or not last.get("tool_calls"):
            return
        idx = max(i for i, m in enumerate(self.history) if m is last)
        answered = {m.get("tool_call_id") for m in self.history[idx + 1 :]}
        from rework.kernel.llm.types import ToolCall

        pending = [
            ToolCall(id=c["id"], name=c["name"], arguments=c.get("arguments") or {})
            for c in last["tool_calls"]
            if c["id"] not in answered
        ]
        if pending:
            await self._note(f"resuming after restart: re-running {len(pending)} tool call(s)")
            await self._execute_calls(pending)

    # -- tools ---------------------------------------------------------------

    async def _dispatch(self, call_id: str, name: str, args: dict[str, Any]) -> str:
        from rework.orchestrator.workspace_tools import OWN_TOOL_NAMES

        if name in OWN_TOOL_NAMES:
            return await self.workspace.execute(name, args)
        if name != "wait" and self.workspace.dirty:
            # its edits become a handoff BEFORE anything else looks at the runs:
            # a spawned auditor then gets their diff, and finish sees them
            committed = await self.workspace.commit_edits()
            if committed is not None:
                # its own commit is not news to wait for: never wake on it
                self.seen[committed.id] = committed.status.value
                note = (
                    f"[your edits were committed as {committed.id} "
                    f"({str((committed.artifact or {}).get('commit'))[:10]}); an auditor "
                    "must review them before you can finish]"
                )
                try:
                    result = await self._dispatch_role_tool(call_id, name, args)
                except ToolError as exc:  # a refusal must still carry the note
                    raise ToolError(f"{note} {exc}") from exc
                return f"{note}\n{result}"
        return await self._dispatch_role_tool(call_id, name, args)

    async def _dispatch_role_tool(self, call_id: str, name: str, args: dict[str, Any]) -> str:
        if name == "spawn_role":
            return await self._spawn(call_id, args)
        if name == "grant":
            return await self._grant(call_id, args)
        if name == "wait":
            return await self._wait(args.get("minutes"))
        if name == "read_artifact":
            return await self._read_artifact(str(args.get("run_id") or ""))
        if name == "check_in":
            return await self._check_in(str(args.get("run_id") or ""), int(args.get("last") or 12))
        if name == "cancel_run":
            return await self._cancel(str(args.get("run_id") or ""), str(args.get("reason") or ""))
        if name == "message_owner":
            return await self._message_owner(str(args.get("text") or ""))
        if name == "answer_escalation":
            return await self._answer(str(args.get("run_id") or ""), str(args.get("answer") or ""))
        if name == "ask_owner":
            return await self._ask_owner(call_id, args)
        if name == "request_budget":
            return await self._request_budget(call_id, args)
        if name == "redirect":
            return await self._redirect(
                str(args.get("run_id") or ""), str(args.get("instruction") or "")
            )
        if name == "finish":
            outcome = str(args.get("outcome") or "done")
            if outcome not in ("done", "failed"):
                raise ToolError("outcome must be done or failed")
            live = [r for r in await self.store.list_runs(self.mid) if r.status not in TERMINAL]
            if live and outcome == "done":
                raise ToolError(
                    "roles are still running: "
                    + ", ".join(r.id for r in live)
                    + ". Wait for them or cancel them first."
                )
            accepted: list[dict[str, str]] = []
            # the PR gate is strict (issue #36): validated BEFORE self.finished
            # is set, so a refused ask leaves the mission unfinished and the
            # orchestrator can retry.
            ask, reason, category = _gate_ask(args)
            if outcome == "done":
                accepted = _accepted_findings(args.get("accepted_findings"))
                await self._enforce_audit_fresh()
                await self._enforce_findings_accepted(accepted)
            summary = " ".join(str(args.get("summary") or "").split())
            if not _substantive_summary(summary):
                # a restart must not degrade the PR body to "finished": reuse
                # the summary this mission had recorded BEFORE this run loaded
                # (_load captured it and only kept a substantive one). A thin
                # finish accepted earlier in THIS run is an intermediate note,
                # not the mission's story, so it is never promoted here.
                previous = self._resumed_finish_summary
                if previous is None:
                    raise ToolError(
                        "summary must say what changed for the owner: it becomes the PR body "
                        "('## What changed'), so name the change and why it was made. A status "
                        "note such as 'finished', 'done' or 'all good' is refused."
                    )
                await self._note("finish summary was a status note; reusing the earlier one")
                summary = previous
            self.finished = (outcome, summary)
            self.accepted_findings = accepted
            self.ask_before_pr = ask
            self.pr_reason = reason
            self.pr_gate_category = category
            await self._note(f"finished ({outcome}): {self.finished[1]}"[:400], to_owner=True)
            return "finished"
        raise ToolError(f"unknown tool {name!r}")

    async def _completed_runs(self, role: str) -> list[Run]:
        return [
            r
            for r in await self.store.list_runs(self.mid)
            if r.role == role and r.status == RunStatus.COMPLETED
        ]

    async def _enforce_audit_fresh(self) -> None:
        """finish(done) needs a fresh audit. The rule is `rails.audit_problem`,
        shared with the template runner so neither driver can ship unchecked."""
        problem = _audit_problem(await self.store.list_runs(self.mid), await self._fresh_plan())
        if problem:
            raise ToolError(
                problem + ". Spawn an auditor on the current branch and wait for it, "
                "then finish (a coder whose handoff is missing its tests block needs "
                "the coder spawned again with that named in its brief)."
            )

    async def _enforce_findings_accepted(self, accepted: list[dict[str, str]]) -> None:
        """Shipping with open medium-or-higher findings is the orchestrator's
        JUDGMENT, allowed only when every one is named with a reason."""
        problem = _findings_problem(await self.store.list_runs(self.mid), accepted)
        if problem:
            raise ToolError(
                problem + ". Either spawn the coder again with these in its brief and re-audit, "
                "or call finish again with accepted_findings listing each one and why "
                "you are shipping with it open."
            )

    async def _spawn(self, call_id: str, args: dict[str, Any]) -> str:
        role = str(args.get("role") or "").strip()
        registry = self.r._registry
        if role not in registry.names():
            raise ToolError(f"no role {role!r}; roles: {', '.join(registry.names())}")
        brief = str(args.get("brief") or "").strip()
        if not brief:
            raise ToolError("a brief is required")
        step = str(args.get("step") or role).strip() or role
        runs = await self.store.list_runs(self.mid)
        for run in runs:  # re-executed call after a restart
            if (run.context or {}).get("_call") == call_id:
                return f"spawned {run.id} (already running)"
        prior = [r for r in runs if r.step == step and r.role == role]
        live = [r for r in prior if r.status not in TERMINAL]
        if live:
            raise ToolError(f"step {step!r} already has a live run {live[-1].id}")
        if prior and prior[-1].status in (RunStatus.ABORTED, RunStatus.COMPLETED):
            rejected = await self._owner_rejection(prior[-1])
            previous = str((prior[-1].context or {}).get("brief") or "")
            if rejected is not None and " ".join(brief.split()) == " ".join(previous.split()):
                # mechanical rail: the same brief would ask the owner the same
                # question they just answered no to
                raise ToolError(
                    f"the owner rejected {prior[-1].id}'s gate; spawning {role!r} again "
                    "with the same brief would ask them the same question. Change the "
                    "brief to address why it was rejected, or finish."
                )
        if writes_code(role) and not self.mission.repo_path:
            raise ToolError(f"this mission has no repo; a {role} cannot run")
        model = str(args.get("model") or "").strip() or None
        if model:
            try:
                entry = self.r._catalog.resolve(model)
            except Exception as exc:
                raise ToolError(f"unknown model {model!r}") from exc
            if not entry.has_credentials():
                usable = ", ".join(e.id for e in self._usable())
                raise ToolError(f"model {model!r} has no API key here; usable: {usable}")
            failures = await self._provider_failures(model, runs)
            if failures >= PROVIDER_FAILURE_LIMIT:
                # mechanical rail (found live: a prompt rule alone did not stop
                # the orchestrator re-picking a model whose endpoint kept failing)
                others = ", ".join(e.id for e in self._usable() if e.id != model)
                raise ToolError(
                    f"model {model!r} already failed {failures} runs in this mission on "
                    f"provider errors (timeouts/5xx/rate limits); choose another: {others}"
                )
        else:
            model = (self.mission.plan or {}).get("model") or None
        context = await self._wire(role, runs)
        for key, ref in (args.get("inputs") or {}).items():
            context[str(key)] = await self._resolve_ref(str(ref), runs)
        context["brief"] = brief
        if args.get("depth") in ("quick", "deep"):
            context["depth"] = args["depth"]
        context["max_turns"] = _turn_budget(role, args)
        if role == "auditor":
            # the strictness is the orchestrator's per-round judgment (light /
            # standard / strict); it reaches the auditor's prompt as a mode
            level = str(args.get("strictness") or DEFAULT_STRICTNESS).strip().lower()
            if level not in STRICTNESS_LEVELS:
                raise ToolError(
                    f"strictness must be one of {', '.join(STRICTNESS_LEVELS)}; got {level!r}"
                )
            context["strictness"] = level
        if writes_code(role) and not args.get("fresh"):
            # a revision continues the last finished coder's branch; the diff
            # base stays the original, so the auditor still sees the whole change
            done = [
                r
                for r in runs
                if writes_code(r.role)
                and r.status == RunStatus.COMPLETED
                and (r.artifact or {}).get("branch")
            ]
            if done:
                prev = done[-1].artifact or {}
                context["continue_branch"] = prev["branch"]
                if prev.get("base_sha"):
                    context["base_sha"] = prev["base_sha"]
                if prev.get("summary"):
                    # what the last attempt learned, so this one does not
                    # re-read the same files (dogfood #2)
                    context["previous_attempt"] = str(prev["summary"])[:6000]
        context["_call"] = call_id
        model_ref: dict[str, Any] = {}
        if model:
            model_ref["id"] = model
        effort = args.get("effort") or (self.mission.plan or {}).get("effort")
        if effort:
            model_ref["effort"] = str(effort)
        run = Run(
            id=make_run_id(self.mid, step, role, len(prior) + 1),
            mission_id=self.mid,
            role=role,
            step=step,
            attempt=len(prior) + 1,
            context=context,
            model_ref=model_ref,
        )
        created = await self.store.create_run(run)
        assert self.r._supervisor is not None
        await self.r._supervisor.ensure_started(created)
        return f"spawned {created.id} ({role}, model {model or 'role default'})"

    async def _all_events(self) -> list[Any]:
        """All mission events, oldest first; only new ones are fetched."""
        while True:
            batch = await self.store.events_since(
                self._event_cursor, mission_id=self.mid, limit=500
            )
            if not batch:
                return self._events
            self._events.extend(batch)
            self._event_cursor = max(int(e.seq or 0) for e in batch)
            if len(batch) < 500:
                return self._events

    async def _provider_failures(self, model: str, runs: list[Run]) -> int:
        """Failed runs on `model` whose error looks like the provider's fault."""
        failed = [
            r
            for r in runs
            if r.status == RunStatus.FAILED and (r.model_ref or {}).get("id") == model
        ]
        if not failed:
            return 0
        events = await self._all_events()
        errors: dict[str, str] = {}
        for ev in events:
            if ev.run_id and (ev.payload or {}).get("error"):
                errors[ev.run_id] = str(ev.payload["error"]).lower()
        markers = ("timeout", "timed out", "500", "502", "503", "504", "429", "connection")
        return sum(1 for r in failed if any(m in errors.get(r.id, "") for m in markers))

    async def _wire(self, role: str, runs: list[Run]) -> dict[str, Any]:
        context: dict[str, Any] = {}
        for key, (producer, field) in AUTO_WIRING.get(role, {}).items():
            if producer == CODER_HANDOFF:
                handoff = latest_handoff(runs)
                done = [handoff] if handoff is not None else []
            else:
                done = [r for r in runs if r.role == producer and r.status == RunStatus.COMPLETED]
            if not done or not done[-1].artifact:
                continue
            artifact = done[-1].artifact or {}
            value = artifact.get(field) if field else artifact
            if value:
                context[key] = value
        return context

    async def _resolve_ref(self, ref: str, runs: list[Run]) -> Any:
        """'<run id>[.field]' or '<step>[.field]' -> that run's artifact (field)."""
        target, field = ref, None
        by_id = {r.id: r for r in runs}
        if ref not in by_id and "." in ref:
            target, field = ref.rsplit(".", 1)
        run = by_id.get(target)
        if run is None:
            done = [r for r in runs if r.step == target and r.artifact]
            run = done[-1] if done else None
        if run is None or not run.artifact:
            raise ToolError(f"input {ref!r}: no finished run with an artifact")
        if field is None:
            return run.artifact
        if field not in run.artifact:
            raise ToolError(f"input {ref!r}: artifact has no field {field!r}")
        return run.artifact[field]

    async def _wait(self, minutes: Any) -> str:
        deadline = time.monotonic() + float(minutes) * 60 if minutes else None
        while True:
            if await self._owner_gate() == "cancelled":
                self.finished = None
                return "the owner cancelled the mission"
            runs = await self.store.list_runs(self.mid)
            if await self._pending_owner_messages():
                return "the owner sent you a message (it is in the conversation now)"
            asking = [r for r in runs if _open_question(r) and r.status not in TERMINAL]
            # needs_model is a POLICY, not a question (ADR 0019): promote on the
            # row and answer the ask mechanically; only an exhausted catalog
            # reaches the orchestrator. This path used to exist only for the
            # interrupt() pause, which no real role uses, so it never fired.
            promoted_any = False
            for r in [r for r in asking if (r.escalation or {}).get("kind") == "needs_model"]:
                if await self.r.promote_asking_run(r):
                    promoted_any = True
            if promoted_any:
                continue
            fresh_q = [
                r for r in asking if (r.escalation or {}).get("id") not in self.questions_seen
            ]
            if fresh_q:
                lines = []
                for r in fresh_q:
                    esc = r.escalation or {}
                    self.questions_seen.add(str(esc.get("id")))
                    lines.append(
                        f"{r.id} ({r.role}) asks [{esc.get('kind', 'question')}]: "
                        f"{esc.get('question')}\nIt is blocked until you answer_escalation or "
                        "ask_owner(run_id=...)."
                    )
                return "\n".join(lines)
            others = [r for r in runs if r.status not in TERMINAL and not _open_question(r)]
            if asking and not others:
                return "still waiting on you: " + ", ".join(
                    f"{r.id} asked {_short((r.escalation or {}).get('question') or '', 120)!r}"
                    for r in asking
                )
            changed = [r for r in runs if r.status in TERMINAL and self.seen.get(r.id) != r.status]
            if changed:
                lines = []
                for r in changed:
                    self.seen[r.id] = r.status.value
                    lines.append(await self._report(r))
                live = [self._live_label(r) for r in runs if r.status not in TERMINAL]
                tail = f"\nstill running: {', '.join(live)}" if live else ""
                return "\n".join(lines) + tail
            live_runs = [r for r in runs if r.status not in TERMINAL]
            if not live_runs:
                return "no roles are running. spawn a role or finish."
            if deadline is not None and time.monotonic() >= deadline:
                return "timeout; still running: " + ", ".join(
                    self._live_label(r) for r in live_runs
                )
            await asyncio.sleep(self.r._poll)

    def _queued_note(self, run_id: str) -> str | None:
        """How the orchestrator sees a run that is waiting for a role slot
        (REWORK_MAX_ROLES). Roles beyond the cap are QUEUED, not refused, and a
        silent queue looks like a hung role; say it out loud."""
        supervisor = self.r._supervisor
        if supervisor is None:
            return None
        limiter = getattr(supervisor, "limiter", None)
        if limiter is None:
            return None
        note: str | None = limiter.queue_note(run_id)
        return note

    def _live_label(self, run: Run) -> str:
        note = self._queued_note(run.id)
        return f"{run.id} (queued)" if note else run.id

    async def _owner_rejection(self, run: Run) -> Any:
        """The decided, REJECTED gate that ended this run, if one did."""
        for gate in reversed(await self.store.list_gates(self.mid)):
            if gate.for_run == run.id and gate.status == GateStatus.REJECTED:
                return gate
        return None

    async def _report(self, run: Run) -> str:
        # an owner rejection is news whatever status the run ended in: with one
        # pause primitive (ADR 0023) the role RECEIVES the "no" and completes,
        # where the old interrupt path aborted it
        if run.status in (RunStatus.COMPLETED, RunStatus.ABORTED):
            rejected = await self._owner_rejection(run)
            if rejected is not None:
                # found live: a bare "aborted" read as a failure, and the model
                # re-spawned the step, which asked the owner the SAME question
                # again and parked the mission at a fresh gate
                note = f": {rejected.decision_note}" if rejected.decision_note else ""
                return (
                    f"{run.id} ({run.role}) {run.status.value}: the OWNER REJECTED its gate "
                    f"({rejected.question[:120]!r}){note}. Do not run it again as is; "
                    "finish, or change the approach and say why."
                )
        if run.status == RunStatus.COMPLETED:
            return f"{run.id} ({run.role}) completed: {artifact_summary(run.artifact)}"
        reason = ""
        events = await self._all_events()
        for ev in reversed(events):
            if ev.run_id == run.id and (ev.payload or {}).get("error"):
                reason = str(ev.payload["error"])[:300]
                break
        return f"{run.id} ({run.role}) {run.status.value}" + (f": {reason}" if reason else "")

    async def _read_artifact(self, run_id: str) -> str:
        run = await self.store.get_run(run_id)
        if run is None or run.mission_id != self.mid:
            raise ToolError(f"no run {run_id!r} in this mission")
        if not run.artifact:
            return f"{run_id} has no artifact yet (status {run.status.value})"
        artifact = dict(run.artifact)
        diff = artifact.pop("diff", None)
        artifact.pop("run_stats", None)
        out = json.dumps(artifact, default=str, indent=1)
        if len(out) > 7000:
            out = out[:7000] + "\n… (truncated)"
        if diff:
            lines = str(diff).splitlines()
            excerpt = "\n".join(lines[:150])
            more = f"\n… ({len(lines) - 150} more lines)" if len(lines) > 150 else ""
            out += f"\n\ndiff:\n{excerpt}{more}"
        return out

    async def _check_in(self, run_id: str, last: int) -> str:
        run = await self.store.get_run(run_id)
        if run is None or run.mission_id != self.mid:
            raise ToolError(f"no run {run_id!r} in this mission")
        events = [e for e in await self._all_events() if e.run_id == run_id]
        lines = []
        for ev in events[-max(1, min(last, 40)) :]:
            p = ev.payload or {}
            kind = p.get("trajectory")
            if kind == "turn":
                lines.append(f"turn {p.get('turn')}: {_short(p.get('text') or '', 200)}")
            elif kind == "tool_call":
                lines.append(f"  call {p.get('name')} {_short(p.get('arguments') or '', 150)}")
            elif kind == "tool_result":
                body = p.get("error") or p.get("result") or ""
                lines.append(f"  -> {_short(body, 200)}")
            elif p.get("note") or p.get("error"):
                lines.append(f"  ({_short(p.get('note') or p.get('error'), 200)})")
        queued = self._queued_note(run_id)
        if queued:
            status = f"{run_id} is {queued}"  # not started: waiting for a role slot
        else:
            status = f"{run_id} is {run.status.value}"
        return status + ("\n" + "\n".join(lines) if lines else "; no steps yet")

    async def _cancel(self, run_id: str, reason: str) -> str:
        run = await self.store.get_run(run_id)
        if run is None or run.mission_id != self.mid:
            raise ToolError(f"no run {run_id!r} in this mission")
        if run.status in TERMINAL:
            return f"{run_id} already {run.status.value}"
        assert self.r._supervisor is not None
        task = self.r._supervisor.tasks.get(run_id)
        if task is not None and not task.done():
            task.cancel()
        await self.store.update_run(run_id, status=RunStatus.ABORTED)
        self.seen[run_id] = RunStatus.ABORTED.value
        await self.bus.publish(
            EventRecord(
                mission_id=self.mid,
                run_id=run_id,
                type=EventType.CANCELLED,
                payload={"reason": f"orchestrator: {reason}"[:300]},
            )
        )
        return f"cancelled {run_id}"

    async def _message_owner(self, text: str) -> str:
        if not text.strip():
            raise ToolError("empty message")
        await self._note(text[:1000], to_owner=True)
        if self.mission.chat_id:
            await self.store.append_chat_message(
                ChatMessage(
                    chat_id=self.mission.chat_id,
                    role="note",
                    body={},
                    display=f"{self.mid}: {text[:1000]}",
                )
            )
        return "sent"

    async def _grant(self, call_id: str, args: dict[str, Any]) -> str:
        """Grant a permission to a run (rework/permissions.py): directly when the
        project's mode lets the orchestrator, else through an owner gate."""
        from rework.permissions import held, known, mode_of, who_decides

        run_id = str(args.get("run_id") or "")
        permission = str(args.get("permission") or "").strip()
        reason = str(args.get("reason") or "").strip()
        run = await self.store.get_run(run_id)
        if run is None or run.mission_id != self.mid:
            raise ToolError(f"no run {run_id!r} in this mission")
        if not known(permission):
            raise ToolError(f"unknown permission {permission!r}")
        if not reason:
            raise ToolError("a reason is required (the owner may see it)")
        settings = await self._project_budget_settings()
        current = held(run.role, (run.context or {}).get("grants") or [], settings)
        if permission in current:
            return f"{run_id} already holds {permission}"
        external = False
        if permission.startswith("tool:") and self.r._library is not None:
            item = await self.r._library.index.get_item(permission.split(":", 1)[1])
            external = item is not None and item.provenance.origin.value == "external"
        decision = who_decides(
            permission,
            granter_holds=held("orchestrator", (), settings),
            mode=mode_of(settings),
            external_tool=external,
        )
        if decision == "never":
            raise ToolError(f"{permission} is never granted to an agent (the engine ships)")
        if decision == "owner":
            answer = await self._ask_owner(
                call_id,
                {
                    "kind": "permission",
                    "question": f"Grant `{permission}` to {run.role} run {run_id}? {reason}",
                },
            )
            # answer_text renders a permission gate as "approved[: note]" or
            # "rejected[: note]"; nothing else counts as yes
            if not answer.startswith("owner: approved"):
                return f"the owner did not grant {permission} to {run_id} ({answer})"
        context = dict(run.context or {})
        context["grants"] = sorted({*context.get("grants", []), permission})
        await self.store.update_run(run_id, context=context)
        await self._note(f"granted {permission} to {run_id}: {reason}")
        return f"granted {permission} to {run_id}"

    async def _answer(self, run_id: str, answer: str) -> str:
        run = await self.store.get_run(run_id)
        if run is None or run.mission_id != self.mid:
            raise ToolError(f"no run {run_id!r} in this mission")
        if not _open_question(run):
            raise ToolError(f"{run_id} has no open question")
        if not answer.strip():
            raise ToolError("empty answer")
        await self.store.update_run(run_id, escalation={**(run.escalation or {}), "answer": answer})
        return f"answered {run_id}"

    async def _ask_owner(self, call_id: str, args: dict[str, Any]) -> str:
        from rework.kernel.state.records import GateKind
        from rework.nodes.escalate import answer_text

        question = str(args.get("question") or "").strip()
        if not question:
            raise ToolError("a question is required")
        kind_name = str(args.get("kind") or "question")
        try:
            kind = GateKind(kind_name)
        except ValueError as exc:
            raise ToolError(f"unknown kind {kind_name!r}") from exc
        options = [str(o) for o in (args.get("options") or []) if str(o).strip()]
        if kind == GateKind.CHOICE and len(options) < 2:
            raise ToolError("a choice needs at least two options")
        run_id = str(args.get("run_id") or "") or None
        if run_id is not None:
            run = await self.store.get_run(run_id)
            if run is None or run.mission_id != self.mid:
                raise ToolError(f"no run {run_id!r} in this mission")
        gate = next(
            (
                g
                for g in await self.store.list_gates(self.mid)
                if (g.spec or {}).get("_call") == call_id
            ),
            None,
        )  # re-executed after a restart: reuse, never duplicate
        if gate is None:
            spec: dict[str, Any] = {"_call": call_id, "asked_by": "orchestrator"}
            if options:
                spec["options"] = options
            gate = await self.r._gates.request(
                self.mid,
                kind=kind,
                question=question,
                for_run=run_id,
                spec=spec,
                park_mission=True,
            )
        await self.store.transition_mission(
            self.mid, MissionStatus.AWAITING_GATE, from_={MissionStatus.RUNNING}
        )
        # waiting for the OWNER: hold no daemon mission slot meanwhile
        async with self.r._waiting():
            while True:
                row = await self.store.get_gate(gate.id)
                if row is not None and row.status != GateStatus.OPEN:
                    break
                mission = await self.store.get_mission(self.mid)
                if mission is not None and mission.status == MissionStatus.CANCELLED:
                    return "the owner cancelled the mission"
                await asyncio.sleep(self.r._poll)
        # only a mission still parked here goes back to RUNNING: an owner
        # pause or cancel that landed during the wait must not be overwritten
        await self.store.transition_mission(
            self.mid, MissionStatus.RUNNING, from_={MissionStatus.AWAITING_GATE}
        )
        text = answer_text(row)
        if run_id is not None:
            run = await self.store.get_run(run_id)
            if run is not None and _open_question(run):
                await self.store.update_run(
                    run_id, escalation={**(run.escalation or {}), "answer": f"owner: {text}"}
                )
                return f"owner: {text} (passed to {run_id})"
        return f"owner: {text}"

    def _compact_history(self) -> int:
        """Elide old tool results in the in-memory history, the roles' rule
        (toolloop._compact: past 160k chars, all but the last 12, in one step
        so the cached prefix stays stable). The stored chat keeps everything.
        Found live: an 80-turn orchestrator sent 335k chars per turn; with a
        cold prompt cache kimi-k3 timed out on every call."""
        from rework.nodes.toolloop import _compact

        elided = _compact(self.history)
        if elided:
            log.info("orchestrator history compacted: %d old tool results elided", elided)
        return elided

    async def _turn_cap(self) -> int:
        """MAX_TURNS plus TURN_EXTENSION per approved extension (gate rows, so
        the allowance survives a restart)."""
        granted = sum(
            1
            for g in await self.store.list_gates(self.mid)
            if (g.spec or {}).get("turn_cap") and g.status == GateStatus.APPROVED
        )
        return MAX_TURNS + TURN_EXTENSION * granted

    async def _ask_more_turns(self, turns: int) -> bool:
        from rework.kernel.state.records import GateKind

        gate = next(
            (
                g
                for g in await self.store.list_gates(self.mid)
                if (g.spec or {}).get("turn_cap") and g.status == GateStatus.OPEN
            ),
            None,
        )
        if gate is None:
            spend = await self.store.mission_spend(self.mid)
            gate = await self.r._gates.request(
                self.mid,
                kind=GateKind.PERMISSION,
                question=(
                    f"The orchestrator has taken {turns} turns (its runaway cap; "
                    f"${spend.spent_usd:.2f} spent). Allow {TURN_EXTENSION} more?"
                ),
                spec={"turn_cap": True, "asked_by": "engine"},
                park_mission=True,
            )
        await self.store.transition_mission(
            self.mid, MissionStatus.AWAITING_GATE, from_={MissionStatus.RUNNING}
        )
        async with self.r._waiting():  # no daemon slot while the owner decides
            while True:
                row = await self.store.get_gate(gate.id)
                if row is not None and row.status != GateStatus.OPEN:
                    break
                await asyncio.sleep(self.r._poll)
        # only a mission still parked here goes back to RUNNING: an owner
        # pause or cancel that landed during the wait must not be overwritten
        await self.store.transition_mission(
            self.mid, MissionStatus.RUNNING, from_={MissionStatus.AWAITING_GATE}
        )
        return row.status == GateStatus.APPROVED

    async def _request_budget(self, call_id: str, args: dict[str, Any]) -> str:
        """One question about money, and the answer moves the real cap. Found
        live: a permission gate approved 'up to $5' while the engine's burn gate
        kept the old $2 cap and would have asked the owner again."""
        from rework.kernel.state.records import GateKind

        # NaN/inf used to get through this: `NaN <= cap` is False (so it read
        # as a raise) and `NaN > original*factor` is False (so the ceiling let
        # it through), and a NaN cap then makes `spent > max_usd` False for
        # ever — a mission with no cap. Reject anything not a finite number.
        wanted = finite_usd(args.get("max_usd"))
        if wanted is None or wanted <= 0:
            raise ToolError("max_usd must be a finite number greater than 0")
        mission = await self.store.get_mission(self.mid) or self.mission
        plan = dict(mission.plan or {})
        budget = ensure_original(plan)
        cap = float(budget.get("max_usd") or 0)
        if wanted <= cap:
            raise ToolError(f"the cap is already ${cap:.2f}")
        reason = str(args.get("reason") or "").strip()
        settings = await self._project_budget_settings()
        max_auto_raises, factor = budget_policy(settings)
        if await try_auto_raise(
            self.store,
            self.bus,
            mission,
            wanted,
            reason,
            max_auto_raises=max_auto_raises,
            ceiling_factor=factor,
        ):
            # no gate, no parking: the first raises inside the ceiling are the
            # point of the policy (see budget_policy)
            await self._refresh_plan_cap()
            raised = await self.store.get_mission(self.mid) or mission
            count = int(((raised.plan or {}).get("budget") or {}).get("auto_raises") or 0)
            await self._note(f"budget auto-raised to ${wanted:.2f} ({reason})")
            return (
                f"auto-approved: cap now ${wanted:.2f} (auto raise {count} of "
                f"{max_auto_raises}, ceiling ${float(budget['original_max_usd']) * factor:.2f})"
            )
        spend = await self.store.mission_spend(self.mid)
        question = (
            f"Raise this mission's budget from ${cap:.2f} to ${wanted:.2f}? "
            f"(${spend.spent_usd:.2f} spent) {reason}"
        )
        # the owner must see the history AND the rail the ask is measured
        # against: 'Earlier raises: ... Original budget $2.00.' once there is
        # one, plain 'Original budget $2.00.' on the first
        earlier = raises_summary(await self._fresh_plan()) or (
            f"Original budget ${float(budget['original_max_usd']):.2f}."
        )
        question = f"{question} {earlier}"
        gate = next(
            (
                g
                for g in await self.store.list_gates(self.mid)
                if (g.spec or {}).get("_call") == call_id
            ),
            None,
        )
        if gate is None:
            gate = await self.r._gates.request(
                self.mid,
                kind=GateKind.PERMISSION,
                question=question,
                spec={"_call": call_id, "asked_by": "orchestrator", "budget_to": wanted},
                park_mission=True,
            )
        await self.store.transition_mission(
            self.mid, MissionStatus.AWAITING_GATE, from_={MissionStatus.RUNNING}
        )
        async with self.r._waiting():  # no daemon slot while the owner decides
            while True:
                row = await self.store.get_gate(gate.id)
                if row is not None and row.status != GateStatus.OPEN:
                    break
                await asyncio.sleep(self.r._poll)
        # only a mission still parked here goes back to RUNNING: an owner
        # pause or cancel that landed during the wait must not be overwritten
        await self.store.transition_mission(
            self.mid, MissionStatus.RUNNING, from_={MissionStatus.AWAITING_GATE}
        )
        if row.status != GateStatus.APPROVED:
            return (
                f"owner declined the budget raise (cap stays ${cap:.2f}): {row.decision_note or ''}"
            )
        await record_raise(self.store, mission, cap, wanted, reason, auto=False)
        await self._refresh_plan_cap()
        await self._note(f"budget raised to ${wanted:.2f} by the owner")
        return f"budget raised to ${wanted:.2f}"

    async def _fresh_plan(self) -> dict[str, Any]:
        mission = await self.store.get_mission(self.mid) or self.mission
        return dict(mission.plan or {})

    async def _refresh_plan_cap(self) -> None:
        """Keep the runner's plan copy in step: the burn gate reads THAT copy,
        and a raise it does not see asks the owner again for money already
        approved (found live)."""
        self.r._plan = await self._fresh_plan()
        if isinstance(self.r._plan, dict):
            await self.store.update_mission(self.mid, plan=self.r._plan)

    async def _project_budget_settings(self) -> dict[str, Any]:
        """This mission's Project.settings, for budget_policy()."""
        project_id = self.mission.project_id
        if not project_id:
            return {}
        project = await self.store.get_project(project_id)
        return dict(project.settings or {}) if project is not None else {}

    async def _redirect(self, run_id: str, instruction: str) -> str:
        run = await self.store.get_run(run_id)
        if run is None or run.mission_id != self.mid:
            raise ToolError(f"no run {run_id!r} in this mission")
        if run.status in TERMINAL:
            raise ToolError(f"{run_id} already {run.status.value}")
        if not instruction.strip():
            raise ToolError("empty instruction")
        await self.store.update_run(run_id, redirect=instruction[:2000])
        return f"{run_id} will see it at its next turn"

    async def _owner_messages(self) -> list[Any]:
        return [
            e
            for e in await self._all_events()
            if e.type == EventType.OWNER_MESSAGE and int(e.seq or 0) > self.owner_seq
        ]

    async def _pending_owner_messages(self) -> bool:
        return bool(await self._owner_messages())

    async def _deliver_owner_messages(self) -> None:
        for ev in await self._owner_messages():
            text = str((ev.payload or {}).get("text") or "")
            seq = int(ev.seq or 0)
            self.owner_seq = max(self.owner_seq, seq)
            await self._append(
                {"role": "user", "content": f"Message from the owner: {text}", "owner_seq": seq},
                display=text,
            )
            log.info("owner message delivered", extra={"tool": "owner_message"})

    # -- recovery & state ------------------------------------------------------

    async def _recover_runs(self) -> None:
        for run in await self.store.list_runs(self.mid):
            if run.status in TERMINAL:
                self.seen[run.id] = run.status.value
            else:
                await self.r._recover_run(run)

    async def _restart_live_runs(self) -> None:
        assert self.r._supervisor is not None
        for run in await self.store.list_runs(self.mid):
            if run.status not in TERMINAL and run.status != RunStatus.HALTED_ESCALATED:
                await self.r._supervisor.ensure_started(run)

    async def _results_by_role(self) -> dict[str, Run]:
        """Final gates and the PR read the latest completed coder / auditor."""
        out: dict[str, Run] = {}
        for run in await self.store.list_runs(self.mid):
            if run.status != RunStatus.COMPLETED:
                continue
            if writes_code(run.role):
                out["code"] = run
            elif run.role == "auditor":
                out["audit"] = run
        return out

    async def _system_prompt(self) -> str:
        mission = await self.store.get_mission(self.mid) or self.mission
        plan = mission.plan or {}
        registry = self.r._registry
        default, _ = model_policy()
        roles = []
        for name in registry.sorted_by_name():
            spec = registry.get(name)
            if name == "echo" and self.playbook != "echo":
                continue
            inputs = sorted(getattr(spec, "context_manifest", set()) or [])
            roles.append(
                f"- {name}: {spec.description} Goal: {spec.goal or '-'} "
                f"Default model: {spec.default_model or default}. "
                f"INPUTS: {', '.join(inputs) or 'brief'}"
            )
        catalog = [
            f"- {e.id}: {e.provider} ({endpoint_of(e)}), tier {e.tier}, "
            f"${e.cost_in_per_mtok}/${e.cost_out_per_mtok} per Mtok"
            + (f", {', '.join(sorted(e.capabilities))}" if e.capabilities else "")
            for e in self._usable()
        ]
        budget = plan.get("budget") or {}
        cap = budget.get("max_usd")
        repo = mission.repo_origin or mission.repo_path or "none (no code changes possible)"
        gates = plan.get("gates") or []
        return "\n\n".join(
            [
                f"{MARKER} for rework, a multi-agent workflow engine. You run one "
                "mission by delegating work to roles.",
                render(RULES),
                f"PLAYBOOK ({self.playbook}): "
                f"{render(PLAYBOOKS.get(self.playbook, PLAYBOOKS['fix']))}",
                "ROLES:\n" + "\n".join(roles),
                "Automatic wiring: a coder receives the latest investigator handoff; an "
                "auditor receives the latest coder's diff and worktree plus the latest "
                "investigation. Put revision feedback in the brief.",
                "CATALOG (provider and endpoint per model; two models on the same "
                "endpoint share its health):\n" + "\n".join(catalog),
                "MISSION:\n"
                f"- id: {mission.id}\n- objective: {mission.objective}\n- repo: {repo}\n"
                f"- final gates after you finish: {', '.join(gates) or 'none'}\n"
                + (
                    f"- budget: ${float(cap):.2f} (the owner is asked before it is exceeded)"
                    if cap
                    else "- budget: none"
                ),
                "The CURRENT STATE message at the end of the conversation is rebuilt from "
                "the database every turn; trust it over your memory.",
            ]
        )

    async def _state(self) -> str:
        spend = await self.store.mission_spend(self.mid)
        return f"- spend so far: ${spend.spent_usd:.3f}\n" + await self._digest()

    async def _digest(self) -> str:
        runs = await self.store.list_runs(self.mid)
        if not runs:
            lines = ["no roles spawned yet"]
        else:
            lines = []
            for r in runs:
                model = (r.model_ref or {}).get("id") or "default"
                line = f"- {r.id} [{r.status.value}] role={r.role} model={model}"
                if r.status == RunStatus.COMPLETED:
                    line += f" :: {artifact_summary(r.artifact)}"
                elif r.status == RunStatus.HALTED_ESCALATED:
                    line += f" :: escalated {_short(r.escalation or {}, 160)}"
                elif _open_question(r):
                    q = (r.escalation or {}).get("question") or ""
                    line += f" :: ASKS YOU: {_short(q, 200)}"
                lines.append(line)
        gates = await self.store.list_gates(self.mid)
        for g in gates:
            if g.status == GateStatus.OPEN:
                lines.append(f"- open gate {g.id} ({g.kind.value}): {_short(g.question, 160)}")
        mission = await self.store.get_mission(self.mid)
        if mission is not None and mission.status != MissionStatus.RUNNING:
            lines.append(f"- mission status: {mission.status.value}")
        return "\n".join(lines)


DEFAULT_TURNS = {"investigator": 20, "surveyor": 25, "coder": 40, "auditor": 25}


def _turn_budget(role: str, args: dict[str, Any]) -> int:
    asked = args.get("max_turns")
    if isinstance(asked, int | float) and asked > 0:
        return max(3, min(int(asked), 64))
    if role == "investigator" and args.get("depth") == "deep":
        return 45
    return DEFAULT_TURNS.get(role, 40)


def _open_question(run: Run) -> bool:
    """A role's ask_orchestrator call that has not been answered yet."""
    esc = run.escalation or {}
    return bool(esc.get("id")) and esc.get("answer") is None and bool(esc.get("question"))


def _args_line(args: dict[str, Any]) -> str:
    parts = []
    for key, value in args.items():
        text = value if isinstance(value, str) else json.dumps(value, default=str)
        parts.append(f"{key}={text}")
    return ", ".join(parts)
