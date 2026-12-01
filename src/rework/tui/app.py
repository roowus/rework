"""ReworkApp: the shell. Menu bar, tab bar, one view per tab, hint bar.

The app owns cross-cutting behaviour only: the hub heartbeat, gate
notifications, copy, quit, and the never-crash exception policy. Everything
about a section lives in its view (src/rework/tui/views/)."""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from typing import Any, ClassVar

from textual import events
from textual.app import App, ComposeResult, ScreenStackError
from textual.binding import Binding, BindingType
from textual.css.query import NoMatches
from textual.notifications import SeverityLevel
from textual.screen import ModalScreen
from textual.widgets import ContentSwitcher
from textual.worker import WorkerFailed

from rework import update as update_mod
from rework.kernel.state.records import ORCHESTRATOR_CHAT_PREFIX
from rework.runtime import CODE_CHANGED_IDLE, CodeChangeWatcher
from rework.tui import reload as reload_mod
from rework.tui import spinner
from rework.tui.hub import Hub, Snapshot
from rework.tui.settings import Settings
from rework.tui.theme import THEME, WARN, clip
from rework.tui.views.base import View
from rework.tui.widgets.chrome import SEPARATOR, HintBar, MenuBar, MenuItem, TabBar
from rework.tui.widgets.modals import Field, Form, Help
from rework.tui.widgets.prompt import Prompt

log = logging.getLogger("rework.tui")

TABS = ["work", "dashboard", "gates", "library", "cost", "complaints"]

# Identical errors inside this window are counted, not re-toasted (see
# _swallow). Found live: a MarkupError storm toasted itself thousands of times.
ERROR_STORM_WINDOW = 5.0

# How often the shell asks whether the code on disk changed (finding 28: the
# owner's TUI ran code older than its checkout and the traceback lied). A stat
# walk of the package is cheap but not free, and a merge is rare, so this stays
# off the 2s heartbeat: its own slow interval.
CODE_CHECK_SECONDS = 60.0

# The hub poll interval while the owner is active (the settings value, tui.json
# `poll_seconds`, overrides it), and the slower one once they have been away for
# reload.IDLE_SECONDS: nobody is looking at a screen that sat untouched for 30s,
# and a left-open TUI over a tailnet is the expensive case. Any key goes back to
# the fast rate (App.poll_interval).
POLL_SECONDS = 2.0
IDLE_POLL_SECONDS = 10.0
# the fastest a daemon event may trigger a refresh
EVENT_REFRESH_GAP_S = 0.5
# Timer ticks land a few ms either side of their schedule: a poll counts as due
# this fraction of one timer period early (0.1 x 2 s = 0.2 s), far more than the
# jitter and far less than a tick, so idle polls are 10 s apart, not 10 or 12.
POLL_JITTER_FRACTION = 0.1

# How often the shell asks origin whether main moved (finding 28: the
# checkout can be behind the code the owner expects). A `git fetch` is
# slower than the stat walk above, so it gets its own slow interval and
# runs off the UI thread; offline is silent.
UPDATE_CHECK_SECONDS = 900.0

# The ONE animation interval (spinner). This is the only timer in the app whose
# job is to repaint, and it is the only place a 10fps tick may be registered:
# `test_one_animation_timer` fails if a second one appears. 0.1s matches
# spinner.SECONDS_PER_FRAME, so the visible frame advances every tick.
ANIMATION_SECONDS = 0.1

# Found live: alt+N worked under Pilot and NEVER in a real macOS terminal.
# Option+digit reaches Textual as a character (¡ ™ £ ¢ ∞; Textual even maps
# ESC+digit to those), and while a text input has focus Textual deliberately
# drops bindings for printable characters so typing works. The Work prompt is
# focused nearly always, so these are intercepted in on_event instead.
OPTION_KEYS = {
    "inverted_exclamation_mark": "work",
    "trade_mark_sign": "dashboard",
    "pound_sign": "gates",
    "cent_sign": "library",
    "infinity": "cost",
    "section_sign": "complaints",
}
# Option+a / Option+x type å / ≈ on macOS; they approve / reject on the Gates tab
GATE_KEYS = {"å": True, "almost_equal_to": False}


def _menus() -> dict[str, list[MenuItem]]:
    return {
        "rework": [
            MenuItem("About rework", "app.about"),
            MenuItem("Keyboard shortcuts", "app.help", "f1"),
            SEPARATOR,
            MenuItem("Settings…", "app.settings"),
            SEPARATOR,
            MenuItem("Quit", "app.quit", "esc esc"),
        ],
        "File": [
            MenuItem("New chat", "app.new_chat", "ctrl+n"),
            MenuItem("New project…", "app.new_project"),
            MenuItem("Add project files…", "app.project_files"),
            MenuItem("New library item…", "app.new_library_item"),
            SEPARATOR,
            MenuItem("Refresh", "app.refresh", "ctrl+r"),
            MenuItem("Settings…", "app.settings"),
            SEPARATOR,
            MenuItem("Quit", "app.quit", "esc esc"),
        ],
        "Edit": [
            MenuItem("Copy", "app.copy", "ctrl+c"),
            MenuItem("Focus prompt", "app.focus_prompt", "ctrl+l"),
        ],
        "View": [
            MenuItem("Work", "app.tab('work')", "alt+1"),
            MenuItem("Dashboard", "app.tab('dashboard')", "alt+2"),
            MenuItem("Gates", "app.tab('gates')", "alt+3"),
            MenuItem("Library", "app.tab('library')", "alt+4"),
            MenuItem("Cost", "app.tab('cost')", "alt+5"),
            MenuItem("Complaints", "app.tab('complaints')", "alt+6"),
            SEPARATOR,
            MenuItem("Toggle sidebar", "app.toggle_sidebar", "ctrl+b"),
        ],
        "Mission": [
            MenuItem("Open in dashboard", "app.mission('open')"),
            SEPARATOR,
            MenuItem("Pause", "app.mission('pause')"),
            MenuItem("Resume", "app.mission('resume')"),
            MenuItem("Cancel", "app.mission('cancel')"),
            SEPARATOR,
            MenuItem("Fetch result", "app.mission('fetch')"),
            # not action_mission(): previewing a PR must work with NO mission
            # focused (action_mission refuses early when there is none)
            MenuItem("Preview a PR…", "app.preview_pr"),
        ],
        "Help": [
            MenuItem("Update rework…", "app.action_update_rework"),
            MenuItem("Reload rework", "app.action_reload_rework"),
            SEPARATOR,
            MenuItem("Keyboard shortcuts", "app.help", "f1"),
            MenuItem("About rework", "app.about"),
        ],
    }


class ReworkApp(App[None]):
    CSS_PATH = "app.tcss"
    TITLE = "rework"
    ENABLE_COMMAND_PALETTE = True
    ESCAPE_TO_MINIMIZE = False

    BINDINGS: ClassVar[list[BindingType]] = [
        # meta-mode terminals send real alt+N; the macOS spellings (¡ ™ £ ¢ ∞)
        # are handled in on_event, see OPTION_KEYS
        Binding("alt+1", "tab('work')", show=False, priority=True),
        Binding("alt+2", "tab('dashboard')", show=False, priority=True),
        Binding("alt+3", "tab('gates')", show=False, priority=True),
        Binding("alt+4", "tab('library')", show=False, priority=True),
        Binding("alt+5", "tab('cost')", show=False, priority=True),
        Binding("alt+6", "tab('complaints')", show=False, priority=True),
        Binding("ctrl+n", "new_chat", show=False, priority=True),
        Binding("ctrl+r", "refresh", show=False, priority=True),
        Binding("ctrl+b", "toggle_sidebar", show=False, priority=True),
        Binding("ctrl+l", "focus_prompt", show=False),
        Binding("f1", "help", show=False),
        Binding("escape", "go_back", show=False),
        Binding("ctrl+c", "copy", show=False),
        Binding("ctrl+q", "quit", show=False),
    ]

    def __init__(self, *, poll_seconds: float | None = None, hub: Hub | None = None) -> None:
        super().__init__()
        self.register_theme(THEME)
        self.theme = "rework"
        self.settings = Settings.load()
        self.hub = hub or Hub()
        self.poll_seconds = poll_seconds or float(self.settings.poll_seconds or POLL_SECONDS)
        # monotonic time of the last kick that polled; -inf so the first is due
        self._last_poll = float("-inf")
        self._closing = False  # set first thing in teardown (the Hub's shape)
        self.active_tab = "work"
        self._esc_armed_at = 0.0
        self._seen_gates: set[str] | None = None  # None until the first load
        self.swallowed: list[BaseException] = []  # surprises turned into toasts
        self.notifications_sent: list[tuple[str, str]] = []  # (channel, text), for tests
        # error-storm guard: (type name, message) of the last toast plus when it
        # was shown, and how many identical repeats were collapsed into it
        self._last_error: tuple[str, str] | None = None
        self._last_error_at = 0.0
        self._suppressed_errors = 0
        # toast-log guard: the (severity, title, message) of the last toast
        # written to tui.log plus when, so a burst of identical toasts cannot
        # flood the log (the same shape as the storm guard above)
        self._last_toast: tuple[str, str, str] | None = None
        self._last_toast_at = 0.0
        self._suppressed_toasts = 0
        # "the code on disk moved under us": recorded here, said once (see
        # _check_code); None until the shell is mounted and can paint a note
        self._code_watcher: CodeChangeWatcher | None = None
        self._code_changed = False
        # self-reload: when the owner last pressed a key (the idle predicate's
        # clock), whether a reload is armed, and why. `reloaded` is what
        # `run_tui` inspects after `app.run()` returns to decide on the exec:
        # the app itself NEVER execs, it only saves state and exits.
        self._last_input = time.monotonic()
        self.reload_pending = False
        self.reload_reason = ""
        self.reloaded = False
        # an update worker is mid `uv sync`: re-execing now would kill it
        self._updating = False
        # state read from disk at mount, applied once the first snapshot lands
        self._restore: reload_mod.ReloadState | None = None
        # commits origin/main is ahead by; None = not known (yet/offline)
        self._update_commits_behind: int | None = None

    # -- layout ------------------------------------------------------------

    def compose(self) -> ComposeResult:
        from rework.tui.views.complaints import ComplaintsView
        from rework.tui.views.cost import CostView
        from rework.tui.views.dashboard import DashboardView
        from rework.tui.views.gates import GatesView
        from rework.tui.views.library import LibraryView
        from rework.tui.views.work import WorkView

        yield MenuBar(_menus())
        yield TabBar(
            [
                ("work", "Work"),
                ("dashboard", "Dashboard"),
                ("gates", "Gates"),
                ("library", "Library"),
                ("cost", "Cost"),
                ("complaints", "Complaints"),
            ]
        )
        with ContentSwitcher(initial="view-work", id="views"):
            yield WorkView()
            yield DashboardView()
            yield GatesView()
            yield LibraryView()
            yield CostView()
            yield ComplaintsView()
        yield HintBar()

    def on_mount(self) -> None:
        from rework.logs import asyncio_exception_handler

        self.query_one(MenuBar).target = target_label()

        asyncio.get_running_loop().set_exception_handler(asyncio_exception_handler)
        self.hub.subscribe(self._on_snapshot)
        self.hub.subscribe_tick(self._on_tick)
        self.query_one(TabBar).set_active("work")
        self.query_one(MenuBar).set_status(online=True, gates=0, spend_today=0.0, connecting=True)
        self._paint_hints()
        self._kick()
        self.set_interval(self.poll_seconds, self._kick)
        # with a daemon configured, its event stream wakes a refresh the moment
        # something happens (ADR 0021 phase 3); the timer above stays the
        # fallback and the source of truth stays the store
        self.run_worker(self._follow_daemon_events(), group="events", exclusive=True)
        self._code_watcher = CodeChangeWatcher()
        self.set_interval(CODE_CHECK_SECONDS, self._check_code)
        self.set_interval(UPDATE_CHECK_SECONDS, self._check_update)
        self.set_interval(reload_mod.RELOAD_CHECK_SECONDS, self._check_reload)
        # the ONLY animation timer: 10fps, feeding one frame from the shared
        # clock to the active view. It does no I/O, no DB access and mounts
        # nothing; a view with nothing running returns immediately.
        self.set_interval(ANIMATION_SECONDS, self._tick_frames)
        self._restore_ui_state()

    def get_theme_variable_defaults(self) -> dict[str, str]:
        # the stylesheet references $bg/$fg/… before any theme switch happens
        return {**super().get_theme_variable_defaults(), **THEME.variables}

    def views(self) -> list[View]:
        return list(self.query(View))

    def view(self, tab: str) -> Any:
        return self.query_one(f"#view-{tab}", View)

    @property
    def current(self) -> View:
        return self.view(self.active_tab)

    def _tick_frames(self) -> None:
        """One spinner frame to the ACTIVE view only.

        The frame value comes from a monotonic clock read HERE, at paint time,
        so no widget stores an incrementing counter that a store poll could
        reset. `app_focus` is the only cheap focus guard Textual 8.2.8 offers
        (it goes False when the terminal loses focus); `screen.is_active` stays
        True under a pushed ModalScreen, so "do not animate behind an overlay"
        is not available without tracking screens ourselves."""
        if not self.app_focus:
            return
        try:
            view = self.current
        except NoMatches:
            # the app is closing: the timer can outlive the mounted views
            return
        view.tick(spinner.frame_for(time.monotonic()), time.time())

    async def on_event(self, event: events.Event) -> None:
        if isinstance(event, events.Key) and not event.is_forwarded:
            # ONE place records "the owner is here": every reload decision
            # reads this stamp, so a reload can never land mid-sentence
            was_idle = self.poll_interval() > self.poll_seconds
            self._last_input = time.monotonic()
            if was_idle:  # the owner is back: refresh now, then poll at full rate
                self._kick(force=True)
            tab = OPTION_KEYS.get(event.key)
            if tab is not None:
                self.action_tab(tab)
                return
            if event.key in GATE_KEYS and self.active_tab == "gates":
                self.view("gates").action_decide(GATE_KEYS[event.key])
                return
        await super().on_event(event)

    # -- heartbeat -----------------------------------------------------------

    def _kick(self, *, force: bool = False, now: float | None = None) -> None:
        """Start a refresh in a WORKER. Found live: the refresh used to be
        awaited on the App's own message queue, so a slow or unreachable
        database froze every key and click until it returned (rewvis offline =
        a dead TUI). Single-flight is the Hub's job; exclusive=False keeps a
        hung refresh from being cancelled mid-query by the next tick.

        The timer fires every `poll_seconds`; a tick polls only when
        `poll_due(now)`. `force` (a key after idle, ctrl+r) polls regardless.
        `_last_poll` moves ONLY here, in the branch that polls, so a skipped
        tick can never push the next poll back. `now` is injectable for tests."""
        if self._closing or not self.is_running:
            return  # teardown has begun: the screens may already be gone
        if now is None:
            now = time.monotonic()
        if not force:
            try:
                due = self.poll_due(now)
            except ScreenStackError:
                log.debug("poll skipped: no screens on the stack (teardown)")
                return
            if not due:
                return
        self._last_poll = now
        self.run_worker(self._tick(), group="hub", exclusive=False)

    async def _follow_daemon_events(self) -> None:
        from rework.api.client import stream_events

        last = [0.0]

        async def wake(_event: dict[str, Any]) -> None:
            # a role turn publishes several events at once: one refresh per
            # EVENT_REFRESH_GAP_S is enough, the hub is single-flight anyway
            now = time.monotonic()
            if now - last[0] >= EVENT_REFRESH_GAP_S:
                last[0] = now
                self._kick(force=True)

        await stream_events(wake, stop=lambda: self._closing)

    def poll_due(self, now: float) -> bool:
        """Is a poll due at monotonic time `now`? True once `poll_interval()`
        seconds have passed since `_last_poll`, less POLL_JITTER_FRACTION of the
        timer period: ticks land a few ms either side of their schedule, and
        without that slack a tick 5 ms early would wait a whole extra tick
        (idle polls every 12 s instead of 10)."""
        slack = self.poll_seconds * POLL_JITTER_FRACTION
        return now - self._last_poll >= self.poll_interval() - slack

    def poll_interval(self) -> float:
        """Seconds between refreshes right now: poll_seconds while the owner is
        active, IDLE_POLL_SECONDS once they have been away (same idle test as the
        reload: no input for reload.IDLE_SECONDS, no modal, no chat turn). Never
        shorter than poll_seconds. Any key stamps `_last_input` and drops this
        back to poll_seconds."""
        if self.idle_for_reload():
            return max(self.poll_seconds, IDLE_POLL_SECONDS)
        return self.poll_seconds

    async def _tick(self) -> None:
        try:
            await self.hub.refresh()
        except Exception as exc:  # belt and braces: refresh already guards
            log.warning("tick failed: %s", exc)

    def _on_tick(self, snap: Snapshot) -> None:
        """A refresh found nothing new: no repaint, only the live detail polls."""
        for view in self.views():
            try:
                view.on_tick(snap)
            except Exception as exc:
                self._swallow(exc)

    def _on_snapshot(self, snap: Snapshot) -> None:
        try:
            self.query_one(MenuBar).set_status(
                online=snap.online,
                gates=len(snap.gates),
                spend_today=snap.spend_today,
                error=snap.error,
            )
            self.query_one(TabBar).set_badge("gates", len(snap.gates))
        except NoMatches:
            # the DOM is gone: this app instance is shutting down, so there is
            # nothing to paint and nothing to report. Any OTHER listener error
            # still reaches Hub._broadcast, which logs it with a traceback.
            return
        self._notify_new_gates(snap)
        self._notify_budget_raises(snap)
        for view in self.views():
            try:
                view.on_snapshot(snap)
            except Exception as exc:
                self._swallow(exc)
        if self._restore is not None and snap.loaded:
            # after the views have painted, so a restored chat/gate finds its rows
            self._apply_restore(snap)

    def _notify_new_gates(self, snap: Snapshot) -> None:
        if not snap.loaded:
            return
        ids = {g.id for g in snap.gates}
        if self._seen_gates is None:  # first load: existing gates are not news
            self._seen_gates = ids
            return
        fresh = [g for g in snap.gates if g.id not in self._seen_gates]
        self._seen_gates = ids
        for gate in fresh:
            mission = snap.mission(gate.mission_id)
            where = clip(mission.objective, 60) if mission else gate.mission_id
            self.announce(f"{clip(gate.question, 120)}", title=f"Gate · {where}")

    def _notify_budget_raises(self, snap: Snapshot) -> None:
        """A budget raise the policy took (or the owner approved) is worth a
        toast: money moved without anybody watching. History lives in
        `raises` on the plan and in the gate list."""
        for event in getattr(snap, "budget_raises", []):
            mission = snap.mission(event.mission_id)
            where = clip(mission.objective, 60) if mission else (event.mission_id or "")
            payload = event.payload or {}
            tag = "auto" if payload.get("auto") else "approved"
            self.notify(
                f"Budget ${float(payload.get('old') or 0):.2f} -> "
                f"${float(payload.get('new') or 0):.2f} ({tag})",
                title=f"Budget · {where}",
                severity="information",
                timeout=8,
            )

    def notify(
        self,
        message: str,
        *,
        title: str = "",
        severity: SeverityLevel = "information",
        timeout: float | None = None,
        markup: bool = False,
        _logged: bool = False,
    ) -> None:
        """Every toast the owner would actually see is recorded here, so tests
        can assert on notifications (refusals included). Channels follow
        `settings.notify`, exactly like `announce`.

        Every toast also writes ONE line to tui.log (visible in `rework logs
        tui`): once a toast fades it is gone, and only errors that went through
        `_swallow` used to reach the log. Severity picks the level — warning,
        error, and information for anything else — and the line carries both
        title and message. Identical toasts inside ERROR_STORM_WINDOW collapse
        to debug, the way `_swallow` collapses its toasts.

        `_logged` marks a toast whose error `_swallow` already logged with a
        traceback: that one is logged at debug, never twice at error level. It
        is private and is NOT forwarded to Textual.

        `markup` defaults to False ON PURPOSE: nearly every toast here embeds
        runtime text (an exception message, a model name, mission text). A
        message containing `[` used to be parsed as markup, raising a
        MarkupError inside the toast, which `_handle_exception` swallowed and
        toasted again — an unbounded storm that took the TUI down. Callers who
        really want markup must ask for it, and must escape what they
        interpolate."""
        if "toast" in self.settings.notify:
            self.notifications_sent.append(("toast", message))
        self._log_toast(severity, title, message, logged=_logged)
        super().notify(message, title=title, severity=severity, timeout=timeout, markup=markup)

    def _log_toast(
        self, severity: SeverityLevel, title: str, message: str, *, logged: bool
    ) -> None:
        """One log record per toast, a burst of identical ones counted not
        repeated (see notify). `logged` toasts are debug-only: `_swallow`
        already wrote the traceback at error level."""
        text = f"{title}: {message}" if title else message
        key = (severity, title or "", message)
        now = time.monotonic()
        same = key == self._last_toast
        if same and now - self._last_toast_at < ERROR_STORM_WINDOW:
            self._last_toast_at = now  # sliding window, as _swallow
            self._suppressed_toasts += 1
            return
        # a different message is its own burst: the count belongs to the last one
        suppressed = self._suppressed_toasts if same else 0
        self._suppressed_toasts = 0
        self._last_toast = key
        self._last_toast_at = now
        more = f" ({suppressed} more identical, suppressed)" if suppressed else ""
        if logged:
            log.debug("%s%s", text, more)
        elif severity == "error":
            log.error("%s%s", text, more)
        elif severity == "warning":
            log.warning("%s%s", text, more)
        else:
            log.info("%s%s", text, more)

    def announce(self, text: str, *, title: str = "") -> None:
        """A human is needed. Channels per settings: toast, bell, os."""
        channels = self.settings.notify
        if "toast" in channels:
            self.notify(text, title=title, severity="warning", timeout=8, markup=False)
        if "bell" in channels:
            self.bell()
            self.notifications_sent.append(("bell", text))
        if "os" in channels:
            self.notifications_sent.append(("os", text))
            self.run_worker(self._os_notify(title or "rework", text), group="notify")

    async def _os_notify(self, title: str, text: str) -> None:
        if sys.platform != "darwin":
            return
        script = f"display notification {_osa(text)} with title {_osa(title)}"
        try:
            proc = await asyncio.create_subprocess_exec(
                "osascript",
                "-e",
                script,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await proc.wait()
        except Exception:
            log.debug("osascript failed", exc_info=True)

    # -- code on disk ----------------------------------------------------------

    def _check_code(self) -> None:
        """A merge landed in the checkout this process was started from, so the
        modules in memory are the OLD ones. Say so once in tui.log and the
        status bar, and ARM a reload: the shell re-execs itself as soon as the
        owner is idle (finding 15, was "restart to load"). A running chat turn
        is never dropped for it — the idle predicate waits."""
        if self._code_watcher is None or not self._code_watcher.poll():
            return
        log.warning("%s", CODE_CHANGED_IDLE)
        self._code_changed = True
        self.request_reload(reason="code changed")

    async def _check_update(self) -> None:
        """Every UPDATE_CHECK_SECONDS: is origin/main ahead of this checkout?
        Off the UI thread, silent when offline, and it never touches the working
        tree (fetch only). Records the count and repaints the note."""
        try:
            check = await asyncio.to_thread(update_mod.check_remote)
        except Exception:
            return  # unknown is not news
        behind = check.ahead if check is not None else None
        if behind == self._update_commits_behind:
            return
        self._update_commits_behind = behind
        self._refresh_note()

    def _refresh_note(self) -> None:
        """The ONE place the status-bar note is composed, so two facts (the
        code on disk moved, origin is ahead) coexist instead of clobbering."""
        parts = []
        if self._code_changed:
            parts.append(f"[{WARN}]{CODE_CHANGED_IDLE}[/]")
        if self._update_commits_behind:
            parts.append(f"[{WARN}]update available: {self._update_commits_behind} commits[/]")
        if self.reload_pending:
            parts.append(f"[{WARN}]{reload_mod.RELOADING}[/]")
        try:
            self.set_note(" | ".join(parts))
        except Exception:  # a missing widget must not kill the tick
            log.debug("note update failed", exc_info=True)

    # -- self-reload -----------------------------------------------------------

    def chat_busy(self) -> bool:
        """Is a chat turn (or a chat load) in flight? Read off the WorkView's
        own flags rather than the worker list: those are exactly the states
        that make the prompt show "thinking…", so they are also the states a
        reload must never interrupt."""
        work = self.view("work")
        return bool(
            getattr(work, "_sending", False)
            or getattr(work, "_thinking", None) is not None
            or getattr(work, "_loading_chat", None) is not None
        )

    def idle_for_reload(self) -> bool:
        """The idle predicate with the app's own facts plugged in (the pure
        decision is `rework.tui.reload.is_idle`, which is what the tests pin)."""
        return reload_mod.is_idle(
            now=time.monotonic(),
            last_input=self._last_input,
            modal_open=isinstance(self.screen, ModalScreen),
            chat_busy=self.chat_busy(),
            updating=self._updating,
        )

    def request_reload(self, *, reason: str = "") -> None:
        """Arm the reload. It happens on the next RELOAD_CHECK_SECONDS tick
        where the owner is idle — never immediately, so typing and turns win."""
        if self.reloaded:
            return
        if not self.reload_pending:
            log.info("reload armed (%s)", reason or "requested")
        self.reload_pending = True
        if reason:
            self.reload_reason = reason
        self._refresh_note()

    def action_reload_rework(self) -> None:
        """Help ▸ Reload rework: on demand, i.e. now — unless a turn is running,
        in which case the turn wins and the owner is told why."""
        if self._updating:
            self.notify("can't reload while an update is running", severity="warning", timeout=4)
            return
        if self.chat_busy():
            self.notify("can't reload while a turn is running", severity="warning", timeout=4)
            return
        self.request_reload(reason="reload requested")
        self._exit_for_reload()

    def _check_reload(self) -> None:
        """The periodic "may I reload now?" — four booleans, so it is cheap
        enough for its own interval."""
        if not self.reload_pending or self.reloaded:
            return
        if not self.idle_for_reload():
            return
        self._exit_for_reload()

    def _exit_for_reload(self) -> None:
        """Save the UI state and exit; `run_tui` re-execs once `run()` returns.
        The app never execs itself (a test could never catch that)."""
        try:
            self._save_ui_state(toast=self.reload_toast())
        except Exception:
            # a state-save failure must not strand the running OLD process
            log.exception("could not save the reload state")
        self.reloaded = True
        log.info("reloading: %s", self.reload_reason or "requested")
        self.exit()

    def reload_toast(self) -> str:
        return reload_mod.toast_for(reload_mod.current_commit(), reason=self.reload_reason)

    def _save_ui_state(self, *, toast: str = "") -> reload_mod.ReloadState:
        """What the next process puts back. Only things that are cheap and safe:
        the tab, the open chat / mission / gate id, the unsent draft, and the two
        transcripts' scroll offsets. NOT saved: the messages themselves (the
        store is the source of truth), the prompt's image attachments (silently
        re-attached on the next send would be a surprise), and any filter/
        picker text outside the gate selection."""
        work = self.view("work")
        dash = self.view("dashboard")
        gates = self.view("gates")
        state = reload_mod.ReloadState(
            tab=self.active_tab,
            chat_id=str(getattr(getattr(work, "convo", None), "id", "") or ""),
            mission_id=str(getattr(dash, "mission_id", None) or ""),
            gate_id=str(getattr(getattr(gates, "selected", None), "id", "") or ""),
            draft=self._draft_text(),
            scroll=self._scroll_positions(),
            pending_toast=toast,
            commit=reload_mod.current_commit(),
            at=time.time(),
        )
        reload_mod.save_state(state)
        return state

    def _draft_text(self) -> str:
        try:
            return str(self.query_one("#prompt", Prompt).text)
        except NoMatches:  # a teardown race: the draft is simply unknown
            return ""

    def _scroll_positions(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for selector in ("#chat-log", "#m-traj"):
            try:
                y = float(self.query_one(selector).scroll_y or 0.0)
            except Exception:  # a teardown race or a missing widget: skip it
                continue
            if y > 0:
                out[selector] = y
        return out

    def _restore_ui_state(self) -> None:
        """Read the file left by the previous process (once: it is deleted
        here), show its toast, and stash the rest for `_apply_restore`, which
        runs on the first LOADED snapshot so an unknown chat/mission/gate id
        can be ignored instead of toasted about."""
        state = reload_mod.load_state()
        if state is None:
            return
        reload_mod.clear_state()
        self._restore = state
        if state.pending_toast:
            self.notify(state.pending_toast, timeout=6, markup=False)

    def _apply_restore(self, snap: Snapshot) -> None:
        """Put the saved UI back, field by field, ignoring anything that is not
        there any more. Anything unexpected is swallowed into a toast: a stale
        restore is never a crash."""
        state, self._restore = self._restore, None
        if state is None:
            return
        try:
            if state.tab in TABS:
                self.action_tab(state.tab)
            work = self.view("work")
            # an orch- chat is hidden from the snapshot by design (one per
            # mission); a saved session that was looking at a mission's
            # transcript must still come back to it
            saved_is_transcript = bool(
                state.chat_id and str(state.chat_id).startswith(ORCHESTRATOR_CHAT_PREFIX)
            )
            # an empty list only means "gone" when it was read successfully: a
            # transient read failure (snap.chats_failed) must not drop the chat
            if state.chat_id and (
                saved_is_transcript
                or snap.chats_failed
                or any(c.id == state.chat_id for c in snap.chats)
            ):
                if saved_is_transcript:
                    work.open_transcript(str(state.chat_id)[len(ORCHESTRATOR_CHAT_PREFIX) :])
                else:
                    work.open_chat(state.chat_id)
            elif state.mission_id and snap.mission(state.mission_id) is not None:
                self.open_mission(state.mission_id)
            # a gate's selection only exists on the Gates tab, and selecting one
            # focuses its answer box: restore it only where it was visible
            if state.tab == "gates" and any(g.id == state.gate_id for g in snap.gates):
                self.view("gates").select_gate(state.gate_id)
            if state.draft:
                self.query_one("#prompt", Prompt).text = state.draft
                if state.tab == "work":
                    work.focus_prompt()
            self._restore_scroll(state.scroll)
        except Exception as exc:
            self._swallow(exc)

    def _restore_scroll(self, scroll: dict[str, float]) -> None:
        """Scrolling needs laid-out content, which lands after the first paint
        (and after a chat load scrolls itself to the end), so it is applied
        once, a beat later. Best effort: a selector that no longer exists is
        skipped."""
        if not scroll:
            return

        def apply() -> None:
            for selector, y in scroll.items():
                try:
                    self.query_one(selector).scroll_to(y=y, animate=False)
                except Exception:
                    continue

        self.set_timer(1.0, apply)

    # -- chrome helpers --------------------------------------------------------

    def set_note(self, markup: str) -> None:
        self.query_one(TabBar).set_note(markup)

    def _paint_hints(self) -> None:
        base = [("alt+1-6", "tabs"), ("f1", "keys"), ("esc esc", "quit")]
        try:
            hints = self.current.hints()
        except Exception:
            hints = []
        self.query_one(HintBar).set_hints([*hints, *base])

    def refresh_hints(self) -> None:
        self._paint_hints()

    # -- actions -----------------------------------------------------------------

    def action_tab(self, name: str) -> None:
        if name not in TABS:
            return
        if isinstance(self.screen, ModalScreen):
            self.pop_screen()
        self.active_tab = name
        self.query_one("#views", ContentSwitcher).current = f"view-{name}"
        self.query_one(TabBar).set_active(name)
        self._esc_armed_at = 0.0
        try:
            self.current.shown()
        except Exception as exc:
            self._swallow(exc)
        self._paint_hints()

    def on_tab_bar_changed(self, event: TabBar.Changed) -> None:
        self.action_tab(event.name)

    def action_refresh(self) -> None:
        self._kick(force=True)

    def action_go_back(self) -> None:
        if isinstance(self.screen, ModalScreen):
            self.screen.dismiss(None)
            return
        try:
            if self.current.back():
                self._esc_armed_at = 0.0
                return
        except Exception as exc:
            self._swallow(exc)
        now = time.monotonic()
        if now - self._esc_armed_at < 1.0:
            self.exit()
            return
        self._esc_armed_at = now
        self.notify("Press esc again to quit", timeout=1.5)

    def action_copy(self) -> None:
        text = None
        try:
            text = self.screen.get_selected_text()
        except Exception:
            text = None
        focused = self.focused
        if not text and focused is not None and hasattr(focused, "selected_text"):
            text = str(focused.selected_text or "")
        if not text and focused is not None and hasattr(focused, "copy_value"):
            text = focused.copy_value()
        if text:
            self.copy_to_clipboard(text)
            self.notify(f"Copied {len(text)} chars", timeout=1.5, markup=False)
        else:
            self.notify("Select text with the mouse, then ctrl+c", timeout=2)

    def copy_to_clipboard(self, text: str) -> None:
        super().copy_to_clipboard(text)  # OSC 52 (most terminals)
        if sys.platform == "darwin" and self.is_running and not self.is_headless:
            self.run_worker(_pbcopy(text), group="clipboard")

    def action_new_chat(self) -> None:
        self.action_tab("work")
        self.view("work").new_chat()

    def action_focus_prompt(self) -> None:
        self.action_tab("work")
        self.view("work").focus_prompt()

    def action_toggle_sidebar(self) -> None:
        for sidebar in self.current.query(".sidebar"):
            sidebar.toggle_class("-hidden")

    def action_help(self) -> None:
        self.push_screen(Help())

    def action_about(self) -> None:
        from rework import __version__

        self.notify(
            f"rework {__version__}. Talk to the orchestrator; it runs the roles.",
            title="About",
            timeout=5,
            markup=False,
        )

    def action_update_rework(self) -> None:
        """Pull origin/main into THIS checkout and `uv sync`, then ARM a reload
        (finding 15: it used to stop at "restart to load"). Unlike the remote
        `rework update --target NAME` path, this is local and report-only."""
        if self._updating:
            self.notify("already updating…", timeout=3)
            return
        self._updating = True  # a reload must not land inside `uv sync`
        self.run_worker(self._update_rework(), group="update")

    async def _update_rework(self) -> None:
        try:
            await self._run_update()
        finally:
            self._updating = False

    async def _run_update(self) -> None:
        repo_root = update_mod.find_repo_root()
        if repo_root is None:
            self.notify("cannot find this checkout's git root", severity="error", timeout=6)
            return
        self.notify("updating rework…", timeout=3)
        try:
            result = await asyncio.to_thread(update_mod.run_update, repo_root)
        except Exception as exc:
            self._swallow(exc)
            return
        if not result.ok:
            self.notify(f"update refused: {result.reason}", severity="error", timeout=8)
            return
        if not result.changed:
            self.notify(update_mod.describe_update(result), timeout=5)
            return
        self._update_commits_behind = 0
        self._code_changed = False  # the tree is what this process will load next
        self._refresh_note()
        self.notify(
            update_mod.describe_update(result, self_reload=True),
            title="rework updated",
            timeout=10,
        )
        self.request_reload(reason=f"updated to {reload_mod.current_commit()}")

    def action_mission(self, verb: str) -> None:
        dash = self.view("dashboard")
        mission_id = dash.focus_mission_id()
        if not mission_id and self.active_tab == "work":
            mission_id = self.view("work").last_mission_id()
        if not mission_id:
            self.notify("Open a mission first (Dashboard)", timeout=3)
            return
        if verb == "open":
            self.open_mission(mission_id)
        else:
            self.run_worker(dash.control(mission_id, verb), group="control")

    def preview_repo_default(self) -> str:
        """What to prefill the repo-path field with: the newest mission (any
        status) in the project selected in the Work tab, else the newest
        mission overall. Missions are the only place the TUI records a LOCAL
        repo path (ADR 0008: never the process cwd, and a project's settings
        hold repo *references*, not paths)."""
        project_id = getattr(self.view("work"), "project_id", None)
        missions = list(self.hub.snapshot.missions)
        if project_id:
            for mission in missions:
                if mission.project_id == project_id and getattr(mission, "repo_path", None):
                    return str(mission.repo_path)
        for mission in missions:
            if getattr(mission, "repo_path", None):
                return str(mission.repo_path)
        return ""

    def action_preview_pr(self) -> None:
        """Preview ANY PR, focused mission or not. The card's Preview button
        only covers PRs a mission opened; this asks for the two things only the
        owner knows: which PR, and which local repo to fetch it into."""
        from rework.tui import actions

        def done(values: dict[str, str] | None) -> None:
            if not values:
                return
            pr = values.get("pr", "").strip()
            if not pr.isdigit():
                self.notify("PR number must be digits only", severity="error", timeout=4)
                return
            self.run_worker(actions.run_preview(self, pr, values.get("repo", "")), group="preview")

        self.push_screen(
            Form(
                "Preview a PR",
                [
                    Field("pr", "PR number", placeholder="e.g. 128"),
                    Field(
                        "repo",
                        "Repo path",
                        value=self.preview_repo_default(),
                        placeholder="/path/to/a/local/git/repo",
                    ),
                ],
                submit="Preview",
            ),
            done,
        )

    def open_mission(self, mission_id: str, run_id: str | None = None) -> None:
        self.action_tab("dashboard")
        self.view("dashboard").open_mission(mission_id, run_id)

    def action_new_project(self) -> None:
        def done(values: dict[str, str] | None) -> None:
            if values and values.get("name", "").strip():
                self.run_worker(self._create_project(values), group="write")

        self.push_screen(
            Form(
                "New project",
                [
                    Field("name", "Name", placeholder="e.g. polystats"),
                    Field(
                        "repo",
                        "Repo URL (optional). Leave empty and rework keeps this project's "
                        "files itself, on the daemon host: results are fetched, not pushed",
                        placeholder="https://github.com/you/repo.git  (empty = upload project)",
                    ),
                ],
                submit="Create",
            ),
            done,
        )

    async def _create_project(self, values: dict[str, str]) -> None:
        try:
            repo = values.get("repo", "").strip()
            repos: list[dict[str, str]] = []
            if repo:
                name = repo.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git") or "repo"
                repos.append({"name": name, "kind": "git", "url": repo})
            # transport/results are derived from the repos inside create_project
            project = await self.hub.data.create_project(values["name"].strip(), repos)
            self.notify(f"Project {project.name} created", timeout=3, markup=False)
            await self.hub.refresh()
        except Exception as exc:
            self.notify(f"Could not create project: {exc}", severity="error", markup=False)

    def action_project_files(self) -> None:
        """Add local files to the selected repo-less project's files area."""
        self.action_tab("dashboard")
        self.view("dashboard").add_project_files()

    def action_new_library_item(self) -> None:
        self.action_tab("library")
        self.view("library").new_item()

    def action_settings(self) -> None:
        current = ",".join(self.settings.notify) or "none"

        def done(values: dict[str, str] | None) -> None:
            if not values:
                return
            from rework.tui.settings import parse_notify

            self.settings.notify = parse_notify(values.get("notify", ""))
            self.settings.save()
            self.notify("Settings saved", timeout=2)

        self.push_screen(
            Form(
                "Settings",
                [
                    Field(
                        "notify",
                        "When a gate opens, notify by",
                        kind="choice",
                        value=current,
                        choices=[
                            ("toast + bell", "toast,bell"),
                            ("toast", "toast"),
                            ("toast + bell + macOS", "toast,bell,os"),
                            ("macOS only", "os"),
                            ("none", "none"),
                        ],
                    )
                ],
            ),
            done,
        )

    # -- resilience ------------------------------------------------------------------

    def _swallow(self, exc: BaseException) -> None:
        """Never crash, never storm. Found live: a MarkupError whose own text
        was "auto closing tag ([/]) has nothing to close" was toasted with
        markup ON, the toast raised a second MarkupError, that was swallowed
        and toasted again — 1000+ toasts until the app fell apart. So: the
        toast is plain text, and an identical error repeating inside
        ERROR_STORM_WINDOW is counted, not re-toasted."""
        self.swallowed.append(exc)
        # WorkerFailed wraps the real exception; log the inner one with its traceback
        if isinstance(exc, WorkerFailed):
            inner = exc.error
            log.error("worker failed: %s", inner, exc_info=inner)
        else:
            log.exception("swallowed UI error", exc_info=exc)
        key = (type(exc).__name__, str(exc))
        now = time.monotonic()
        if key == self._last_error and now - self._last_error_at < ERROR_STORM_WINDOW:
            self._last_error_at = now
            self._suppressed_errors += 1
            return
        suppressed, self._suppressed_errors = self._suppressed_errors, 0
        self._last_error = key
        self._last_error_at = now
        more = f" ({suppressed} more identical, suppressed)" if suppressed else ""
        try:
            self.notify(
                f"{type(exc).__name__}: {clip(str(exc), 160)}{more}",
                severity="error",
                timeout=6,
                markup=False,  # exception text is untrusted, never parse it
                _logged=True,  # the traceback is already in tui.log, above
            )
        except Exception:
            pass

    def _handle_exception(self, error: Exception) -> None:
        """Turn surprises into a toast instead of Textual's full-screen
        traceback + exit (handoff §7 trap #1). Startup errors still exit: an app
        that never mounted has nothing to show a toast on.

        If the app is going to exit, the traceback goes to
        ~/.rework/logs/tui.log FIRST: the owner cannot copy a traceback off a
        dead full-screen terminal, and the toast (plain text, see notify) may
        not even fit. A swallowed error is logged once, by _swallow."""
        if not self.is_running or not self._exit_renderables_ok():
            log.error("fatal UI error: %s: %s", type(error).__name__, error, exc_info=error)
            super()._handle_exception(error)
            return
        self._swallow(error)

    def _exit_renderables_ok(self) -> bool:
        try:
            self.query_one(MenuBar)
            return True
        except Exception:
            return False

    async def on_unmount(self) -> None:
        self._closing = True  # before the first await: a timer tick now polls nothing
        await self.hub.aclose()


_KNOWN_HOSTS = {"100.107.125.118": "rewvis"}


def target_label() -> str:
    """What this TUI is connected to, for the status bar (found live: the
    owner's TUI pointed at production while they meant local).
    REWORK_TARGET_NAME overrides. With a daemon configured that is the DAEMON
    (ADR 0021: every read and write goes there, REWORK_DB is not used; found
    live, a DB-less remote TUI showed the dead REWORK_DB's host). Otherwise
    SQLite is 'local' and Postgres shows its host."""
    import os
    from urllib.parse import urlparse

    named = os.environ.get("REWORK_TARGET_NAME")
    if named:
        return named
    daemon = os.environ.get("REWORK_DAEMON_URL", "")
    if daemon:
        host = urlparse(daemon).hostname or "daemon"
        return _KNOWN_HOSTS.get(host, host)
    db = os.environ.get("REWORK_DB", "")
    if not db.startswith(("postgres://", "postgresql://")):
        return "local"
    host = urlparse(db).hostname or "postgres"
    return _KNOWN_HOSTS.get(host, host)


def _osa(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


async def _pbcopy(text: str) -> None:
    try:
        proc = await asyncio.create_subprocess_exec(
            "pbcopy",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.communicate(text.encode())
    except Exception:
        log.debug("pbcopy failed", exc_info=True)


def run_tui() -> None:
    from rework.logs import setup_logging

    setup_logging("tui")  # file only: the TUI owns the terminal
    log.info("tui start")
    app = ReworkApp()
    try:
        app.run()
    except BaseException:
        log.exception("tui crashed")  # traceback in tui.log before it escapes
        raise
    if app.return_code:
        log.error("tui exit with code %s", app.return_code)
    else:
        log.info("tui exit")
    if getattr(app, "reloaded", False):
        # the app saved its UI state and exited for a reload: come back as a
        # fresh process running the NEW code, same argv (`--target` still
        # applies), same environment. Only a failed exec returns here.
        reload_mod.reexec()
