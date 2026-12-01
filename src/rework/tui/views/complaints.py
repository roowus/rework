"""Complaints: what rework's own agents say is wrong with the workflow (ADR 0025).

A ballot box. Agents file; only the owner reads. One row per PROBLEM: repeat
filings are folded in as reports, so the list is sorted by how often it hurt.
Click a row to read every report's evidence, then Fix it (launches the mission
that fixes it; it closes itself when that mission is done), Resolve with a
note, or Won't fix."""

from __future__ import annotations

from typing import Any

from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Markdown, Static

from rework.tui.hub import Snapshot
from rework.tui.theme import FAINT, MUTED, OK, WARN, ago, clip, esc
from rework.tui.views.base import View
from rework.tui.widgets.base import Btn, ChipGroup, Empty, RowData, RowList
from rework.tui.widgets.modals import Field, Form

KIND_LABEL = {
    "workflow_gripe": "workflow",
    "needed_info": "missing info",
    "tool_missing": "missing tool",
    "prompt_issue": "prompt",
    "bug_verified": "bug",
    "process_issue": "process",
}
STATUS_COLOUR = {
    "open": WARN,
    "triaged": WARN,
    "issue_open": WARN,
    "resolved": OK,
    "wontfix": FAINT,
}
FILTERS = [("Open", "open"), ("Being fixed", "triaged"), ("Resolved", "resolved"), ("All", "all")]


def _v(x: Any) -> str:
    return str(getattr(x, "value", x) or "")


def visible(rows: list[Any], status_filter: str) -> list[Any]:
    """Canonical rows for the filter, loudest first (duplicates live inside)."""
    from rework.complaints import ranked

    live = ranked(rows)
    if status_filter == "all":
        return live
    if status_filter == "open":
        return [c for c in live if _v(c.status) in ("open", "issue_open")]
    return [c for c in live if _v(c.status) == status_filter]


def detail_markdown(c: Any) -> str:
    parts = [f"**{c.summary}**", ""]
    meta = [
        KIND_LABEL.get(_v(c.kind), _v(c.kind)),
        f"{c.reports} report(s)",
        f"first {ago(c.created_at)}",
    ]
    if c.last_seen_at:
        meta.append(f"last {ago(c.last_seen_at)}")
    if c.source_role:
        meta.append(f"first from {c.source_role}")
    parts += [" · ".join(meta), ""]
    if c.detail:
        parts += ["### What happened", "", c.detail, ""]
    if c.suggestion:
        parts += ["### Suggested fix", "", c.suggestion, ""]
    if c.evidence:
        parts += ["### Evidence", "", *(f"- {clip(str(e), 400)}" for e in c.evidence[:40]), ""]
    if c.resolution:
        parts += ["### Resolution", "", c.resolution, ""]
    if c.issue_url:
        parts += [f"Issue: {c.issue_url}", ""]
    return "\n".join(parts)


class ComplaintsView(View):
    TAB = "complaints"
    LABEL = "Complaints"

    def __init__(self) -> None:
        super().__init__()
        self.status_filter = "open"
        self.rows: list[Any] = []
        self.selected: Any = None
        self._fingerprint: tuple[Any, ...] | None = None

    def compose(self) -> ComposeResult:
        # two rows, like the Library's head: found live, one row pushed the
        # filter chips past the right edge of a 150-column terminal
        with Vertical(classes="pane-head lib-head"):
            with Horizontal(classes="lib-search-row"):
                yield Static("[b]Complaints[/b]", classes="pane-head-title")
                yield Static(f"  [{MUTED}]what rework's agents say is wrong with the workflow[/]")
            with Horizontal(classes="lib-filters"):
                yield ChipGroup(FILTERS, "open", id="cmp-status")
        with Horizontal():
            with Vertical(classes="sidebar wide", id="cmp-side"):
                yield Static("", id="cmp-count", classes="label")
                yield RowList(id="cmp-list", empty=f"[{FAINT}]No complaints here.[/]")
            with Vertical(classes="main"):
                yield Empty(
                    "[b]Complaints[/b]\n\n"
                    f"[{MUTED}]Agents file these while they work: a missing tool, a prompt\n"
                    "that forced rework, a bug in rework itself. Repeat reports of the\n"
                    "same problem are folded together, so the top of the list hurts most.[/]",
                    id="cmp-empty",
                )
                with Vertical(id="cmp-reader"):
                    with Horizontal(classes="pane-head"):
                        yield Static("", id="cmp-title", classes="pane-head-title")
                        yield Static("", classes="spacer")
                        yield Btn(
                            "Fix it",
                            "fix",
                            variant="primary",
                            tooltip="Launch a mission that fixes this; it closes when done",
                        )
                        yield Btn("Resolve", "resolve", variant="ghost")
                        yield Btn("Won't fix", "wontfix", variant="ghost")
                        yield Btn("Reopen", "reopen", variant="ghost")
                    with VerticalScroll(id="cmp-body", classes="doc"):
                        yield Markdown("", id="cmp-md")

    def on_mount(self) -> None:
        self._paint_reader()

    def hints(self) -> list[tuple[str, str]]:
        return [("click", "read"), ("ctrl+r", "refresh")]

    def shown(self) -> None:
        self._load()

    def on_snapshot(self, snap: Snapshot) -> None:
        if self.rw.active_tab == "complaints":
            self._load()

    def on_chip_group_changed(self, event: ChipGroup.Changed) -> None:
        event.stop()
        self.status_filter = event.value
        self._paint_list()

    # -- data --------------------------------------------------------------

    @work(exclusive=True, group="cmp-load")
    async def _load(self) -> None:
        rows = await self.hub.guard(lambda: self.hub.data.complaints(), [])
        fingerprint = tuple((c.id, c.reports, _v(c.status), c.resolution) for c in rows)
        if fingerprint == self._fingerprint:
            return
        self._fingerprint = fingerprint
        self.rows = rows
        if self.selected is not None:
            self.selected = next((c for c in rows if c.id == self.selected.id), None)
        with self.painting():
            self._paint_list()
            self._paint_reader()

    # -- paint -------------------------------------------------------------

    def _paint_list(self) -> None:
        shown = visible(self.rows, self.status_filter)
        open_count = len(visible(self.rows, "open"))
        self.query_one("#cmp-count", Static).update(
            f"[{MUTED}]{len(shown)} shown · {open_count} open[/]"
        )
        data = []
        for c in shown:
            colour = STATUS_COLOUR.get(_v(c.status), MUTED)
            count = f"[b]×{c.reports}[/b]  " if c.reports > 1 else ""
            data.append(
                RowData(
                    key=c.id,
                    markup=(
                        f"{count}{esc(clip(c.summary, 90))}\n"
                        f"[{FAINT}]{KIND_LABEL.get(_v(c.kind), _v(c.kind))} · "
                        f"[{colour}]{_v(c.status).replace('_', ' ')}[/] · "
                        f"{ago(c.last_seen_at or c.created_at)}[/]"
                    ),
                )
            )
        self.query_one("#cmp-list", RowList).set_rows(data)

    def _paint_reader(self) -> None:
        c = self.selected
        self.query_one("#cmp-empty").display = c is None
        self.query_one("#cmp-reader").display = c is not None
        if c is None:
            return
        self.query_one("#cmp-title", Static).update(f"[b]{esc(c.id)}[/b]")
        self.query_one("#cmp-md", Markdown).update(detail_markdown(c))
        closed = _v(c.status) in ("resolved", "wontfix")
        for btn in self.query(Btn):
            if btn.action in ("fix", "resolve", "wontfix"):
                btn.display = not closed
            elif btn.action == "reopen":
                btn.display = closed

    # -- actions -----------------------------------------------------------

    def on_row_list_activated(self, event: RowList.Activated) -> None:
        event.stop()
        self.selected = next((c for c in self.rows if c.id == event.key), None)
        self._paint_reader()

    def on_btn_pressed(self, event: Btn.Pressed) -> None:
        if self.selected is None or event.action not in ("fix", "resolve", "wontfix", "reopen"):
            return
        event.stop()
        cid = self.selected.id
        if event.action == "fix":
            self._ask_fix(cid)
        elif event.action == "reopen":
            self._set(cid, "open", None)
        else:
            self._ask_note(cid, "resolved" if event.action == "resolve" else "wontfix")

    def _ask_note(self, cid: str, status: str) -> None:
        verb = "Resolve" if status == "resolved" else "Won't fix"

        def done(values: dict[str, str] | None) -> None:
            if values is not None:
                self._set(cid, status, values.get("note", "").strip() or None)

        self.app.push_screen(
            Form(
                f"{verb} {cid}",
                [Field("note", "What fixed it, or why not (a commit, a PR, a sentence)")],
                submit=verb,
            ),
            done,
        )

    def _ask_fix(self, cid: str) -> None:
        def done(values: dict[str, str] | None) -> None:
            if values is not None:
                self._fix(cid, values.get("repo", "").strip() or None)

        self.app.push_screen(
            Form(
                f"Fix {cid}",
                [
                    Field(
                        "repo",
                        "Repo to fix (URL, or a path on the daemon host)",
                        value="https://github.com/roowus/rework.git",
                    )
                ],
                submit="Launch fix mission",
            ),
            done,
        )

    @work(group="cmp-write")
    async def _set(self, cid: str, status: str, note: str | None) -> None:
        try:
            await self.hub.data.set_complaint_status(cid, status, note)
        except Exception as exc:
            self.toast(f"Could not update: {clip(str(exc), 200)}", severity="error")
            return
        self.toast(f"{cid}: {status.replace('_', ' ')}")
        self._fingerprint = None
        self._load()

    @work(group="cmp-write")
    async def _fix(self, cid: str, repo: str | None) -> None:
        try:
            mission = await self.hub.data.fix_complaint(cid, repo=repo)
        except Exception as exc:
            self.toast(f"Could not launch: {clip(str(exc), 200)}", severity="error")
            return
        self.toast(f"Fix mission {mission.id} launched; the complaint closes when it is done")
        self._fingerprint = None
        self._load()
