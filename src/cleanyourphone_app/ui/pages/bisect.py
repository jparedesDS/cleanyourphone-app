"""Algo no funciona: find which change broke something, one question per screen.

The wizard drives the CLI's ``bisect`` command. Each test turns some of the
apps CleanYourPhone changed back on and asks one question: does the problem
still happen? Two equal buttons answer it ("Sí, sigue fallando" sends
``still-broken``, "No, ya funciona" sends ``fixed``). "Abandonar la búsqueda"
(``abort``) is on every screen of a search in progress.

Rules this page keeps:

- Every CLI call runs on a worker thread; the page only renders results.
- Opening the page reads ``bisect status``. A step that did not finish
  (``pending``) gets its own screen that re-sends exactly the same answer; the
  CLI refuses any other one.
- A refused step (CLI exit 2) shows the CLI's own message with three ways on,
  in this order: try the same step again, abandon the search (only when a
  search is known), or undo every change (``restore``). The page never leaves
  the person without a way out.
- Any other failure (a timeout, a crash) may have reached the phone: "Retry"
  then reads ``bisect status`` again instead of re-sending the answer, so it
  never answers a question the person has not seen.
- A search the CLI could not decide (``unsure``: an app it was testing can
  no longer be changed) gets its own screen, from the status read or from an
  answer. It names that app and offers "Empezar de nuevo" (``restart``) and
  "Abandonar la búsqueda" (``abort``); no answer is ever sent to it.
- A change kind this app does not know is listed as such and never acted on.
- Every step that changes the phone holds the window's phone-write lock; while
  another page writes, the answers wait with a short note.
- Apps are named (``Name (package)``) from what the app learnt this session,
  plus a read-only ``ads`` read on the worker when the wizard opens.
"""

from __future__ import annotations

import html
import logging
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from cleanyourphone_app.domain.models import AdsData, BisectItem, BisectState
from cleanyourphone_app.services.cli import CliRefused
from cleanyourphone_app.services.logging import LOGGER_NAME
from cleanyourphone_app.ui.a11y import set_text
from cleanyourphone_app.ui.pages.base import Page
from cleanyourphone_app.ui.workers import BackgroundCall

if TYPE_CHECKING:
    from cleanyourphone_app.services.cli import CliClient
    from cleanyourphone_app.ui.app import AppContext

_TARGET_HEIGHT = 40
_ANSWER_HEIGHT = 64

# Screens of the wizard; each shows exactly one primary action (or two equal
# answers on a test).
SCREENS = (
    "loading",
    "intro",
    "step",
    "resume",
    "found",
    "not_caused",
    "aborted",
    "error",
    "restored",
    "unsure",
)
_IN_SEARCH = ("step", "resume", "error", "unsure")
# Searches that are not over: abort is always offered for them.
_SEARCH_OPEN = ("testing", "unsure")


class BisectPage(Page):
    """The guided search for the change that broke something."""

    # The person is done here; the window returns to the page that opened it.
    closed = Signal()
    # A new search started: the window drops its "turn them off again" offer.
    search_started = Signal()

    def __init__(
        self,
        context: AppContext,
        cli: CliClient | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(context, parent)
        self._cli = cli if cli is not None else context.cli
        self._busy = False
        self._mode = ""
        self._last_step: str | None = None
        self._error_detail = ""
        self._error_key = "bisect.error_generic"
        self._restore_failed = False
        # Retry re-sends the last step only after a refusal (nothing changed).
        self._resend_on_retry = False
        self.screen = "loading"
        self.state: BisectState | None = None
        self._first_test = False
        # What the last write left on the phone: "found" or "restored".
        self.outcome: str | None = None
        self.outcome_name = ""

        self._call = BackgroundCall(self)
        self._call.succeeded.connect(self._worker_succeeded)
        self._call.failed.connect(self._worker_failed)
        self._call.finished.connect(self._worker_finished)
        self._build_ui()
        self.retranslate()
        context.write_lock.subscribe(self._render)

    # ------------------------------------------------------------------ state

    @property
    def busy(self) -> bool:
        return self._busy

    @property
    def close_blocked(self) -> bool:
        return self._busy or self._call.active

    # ------------------------------------------------------------------ build

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(52, 44, 52, 44)
        layout.setSpacing(14)

        self.title_label = QLabel(self)
        self.title_label.setObjectName("bisect_title")
        self.title_label.setProperty("role", "title")
        self.title_label.setWordWrap(True)

        self.body_label = QLabel(self)
        self.body_label.setObjectName("bisect_body")
        self.body_label.setProperty("role", "body")
        self.body_label.setWordWrap(True)

        self.count_label = QLabel(self)
        self.count_label.setObjectName("bisect_count")
        self.count_label.setProperty("role", "brand")
        self.count_label.setWordWrap(True)

        self.list_label = QLabel(self)
        self.list_label.setObjectName("bisect_list")
        self.list_label.setProperty("role", "body")
        self.list_label.setWordWrap(True)
        # Names with the package id in small text after them.
        self.list_label.setTextFormat(Qt.TextFormat.RichText)
        self.list_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )

        self.question_label = QLabel(self)
        self.question_label.setObjectName("bisect_question")
        self.question_label.setProperty("role", "brand")
        self.question_label.setWordWrap(True)

        self.detail_label = QLabel(self)
        self.detail_label.setObjectName("bisect_detail")
        self.detail_label.setProperty("role", "error")
        self.detail_label.setWordWrap(True)
        self.detail_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )

        self.busy_label = QLabel(self)
        self.busy_label.setObjectName("bisect_busy")
        self.busy_label.setProperty("role", "muted")
        self.busy_label.setWordWrap(True)

        self.wait_label = QLabel(self)
        self.wait_label.setObjectName("bisect_wait")
        self.wait_label.setProperty("role", "warning")
        self.wait_label.setWordWrap(True)

        def button(name: str, *, primary: bool = False, height: int = _TARGET_HEIGHT):
            widget = QPushButton(self)
            widget.setObjectName(name)
            widget.setMinimumHeight(height)
            widget.setCursor(Qt.CursorShape.PointingHandCursor)
            widget.setAutoDefault(False)
            if primary:
                widget.setProperty("primary", True)
            return widget

        self.start_button = button("bisect_start_button", primary=True)
        self.start_button.clicked.connect(lambda checked=False: self._send("start"))

        # The two answers weigh the same: neither is the "default".
        self.still_broken_button = button("bisect_still_broken_button", height=_ANSWER_HEIGHT)
        self.still_broken_button.setProperty("role", "answer")
        self.still_broken_button.clicked.connect(
            lambda checked=False: self._send("still-broken")
        )
        self.fixed_button = button("bisect_fixed_button", height=_ANSWER_HEIGHT)
        self.fixed_button.setProperty("role", "answer")
        self.fixed_button.clicked.connect(lambda checked=False: self._send("fixed"))

        self.resume_button = button("bisect_resume_button", primary=True)
        self.resume_button.clicked.connect(self._resume)

        self.retry_button = button("bisect_retry_button", primary=True)
        self.retry_button.clicked.connect(self._retry)

        self.restore_button = button("bisect_restore_button")
        self.restore_button.clicked.connect(self._confirm_restore)

        self.restart_button = button("bisect_restart_button", primary=True)
        self.restart_button.clicked.connect(lambda checked=False: self._send("restart"))

        self.abort_button = button("bisect_abort_button")
        self.abort_button.clicked.connect(lambda checked=False: self._send("abort"))

        self.back_button = button("bisect_back_button")
        self.back_button.clicked.connect(lambda checked=False: self.closed.emit())

        self.done_button = button("bisect_done_button", primary=True)
        self.done_button.clicked.connect(lambda checked=False: self.closed.emit())

        answers = QHBoxLayout()
        answers.setContentsMargins(0, 0, 0, 0)
        answers.setSpacing(14)
        answers.addWidget(self.still_broken_button, 1)
        answers.addWidget(self.fixed_button, 1)

        # The ways on, in reading order: retry first, undo everything last.
        ways = QHBoxLayout()
        ways.setContentsMargins(0, 0, 0, 0)
        ways.setSpacing(10)
        ways.addWidget(self.retry_button)
        ways.addWidget(self.abort_button)
        ways.addWidget(self.restore_button)
        ways.addStretch(1)
        self.ways_layout = ways

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(10)
        actions.addWidget(self.back_button)
        actions.addStretch(1)
        actions.addWidget(self.start_button)
        actions.addWidget(self.restart_button)
        actions.addWidget(self.resume_button)
        actions.addWidget(self.done_button)

        layout.addWidget(self.title_label)
        layout.addWidget(self.body_label)
        layout.addWidget(self.count_label)
        layout.addWidget(self.list_label)
        layout.addWidget(self.detail_label)
        layout.addWidget(self.question_label)
        layout.addLayout(answers)
        layout.addWidget(self.busy_label)
        layout.addWidget(self.wait_label)
        layout.addLayout(ways)
        layout.addStretch(1)
        layout.addLayout(actions)

        self._render()

    # ---------------------------------------------------------------- actions

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._busy and self.screen not in _IN_SEARCH:
            self.load()

    def load(self) -> None:
        """Read where the search stands (``bisect status``)."""
        if self._busy or self._call.active:
            return
        self.screen = "loading"
        cli = self._cli
        names = self.context.package_names
        lang = "es" if self.context.translator.language == "es" else "en"
        fetch = not names.ads_loaded

        def call() -> tuple[AdsData | None, BisectState]:
            ads = None
            if fetch:
                try:  # read-only; only for app names
                    ads = cli.ads(lang)
                except Exception:  # noqa: BLE001 - names are optional
                    ads = None
            return ads, cli.bisect("status")

        self._start("status", call)

    def _send(self, step: str) -> None:
        if self._busy or self._call.active:
            return
        if self.phone_busy_elsewhere():
            self._render()
            return
        self._last_step = step
        self._first_test = step in ("start", "restart")
        cli = self._cli
        self._start(step, lambda: cli.bisect(step))

    def _resume(self, checked: bool = False) -> None:
        pending = self.state.pending if self.state is not None else None
        if pending in ("start", "fixed", "still-broken", "abort"):
            self._send(pending)

    def _retry(self, checked: bool = False) -> None:
        if self._restore_failed:
            self._restore()
            return
        if self._last_step is not None and self._resend_on_retry:
            self._send(self._last_step)
        else:
            # The last answer may have reached the CLI: ask where it stands.
            self.load()

    def _confirm_restore(self, checked: bool = False) -> None:
        if self._busy:
            return
        answer = QMessageBox.question(
            self,
            self.tr("bisect.restore_title"),
            self.tr("bisect.restore_confirm"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._restore()

    def _restore(self) -> None:
        if self._busy or self._call.active or self.phone_busy_elsewhere():
            return
        cli = self._cli
        self._start("restore", cli.restore)

    def _start(self, mode: str, call) -> None:
        self._mode = mode
        # Reading the status is not a write; every other step is.
        if mode != "status" and not self.context.write_lock.acquire(self):
            self._render()
            return
        self._busy = True
        self._render()
        if not self._call.start(call):
            self._busy = False
            self.context.write_lock.release(self)
            self._render()

    # --------------------------------------------------------------- workers

    def _worker_succeeded(self, result: object) -> None:
        mode = self._mode
        if mode == "restore":
            if bool(getattr(result, "ok", False)):
                self._restore_failed = False
                self.state = None
                self.outcome = "restored"
                self.screen = "restored"
            else:
                self._restore_failed = True
                self._error_key = "bisect.restore_failed"
                self._error_detail = str(getattr(result, "stderr", "") or "").strip()
                self.screen = "error"
            return
        if mode == "status" and isinstance(result, tuple) and len(result) == 2:
            ads, result = result
            if isinstance(ads, AdsData):
                self.context.package_names.remember_ads(ads)
        if not isinstance(result, BisectState):
            self._show_error("bisect.error_generic", "")
            return
        self._restore_failed = False
        self.state = result
        if result.culprit is not None:
            self.context.package_names.remember(result.culprit.package, result.culprit.name)
        if mode in ("start", "restart") and result.state == "testing":
            self.search_started.emit()
        if result.state == "found" and mode != "status":
            self.outcome = "found"
            self.outcome_name = self._culprit_label()
        if result.state == "testing":
            self.screen = "resume" if result.pending else "step"
            if mode == "status":
                self._first_test = False
            return
        if result.state == "unsure":
            # Not over and not answerable: restart or abort, never "start".
            self.screen = "unsure"
            return
        if mode == "status":
            # A finished or never-started search: offer a new one.
            self.screen = "intro"
            return
        self.screen = result.state if result.state in SCREENS else "intro"
        if result.state == "idle":
            self.screen = "intro"

    def _worker_failed(self, error: object) -> None:
        logging.getLogger(LOGGER_NAME).warning(
            "bisect %s failed: %s", self._mode or "step", type(error).__name__
        )
        if self._mode == "restore":
            self._restore_failed = True
            self._show_error("bisect.restore_failed", "")
            return
        if isinstance(error, CliRefused) and self._refused_as_unsure(error):
            # The CLI's own words name its commands (and are English): say it
            # plainly; "Retry" reads the status, which shows the unsure screen.
            self._show_error("bisect.error_unsure", "")
        elif isinstance(error, CliRefused):
            self._show_error("bisect.error_refused", error.detail)
            self._resend_on_retry = True
        else:
            self._show_error("bisect.error_generic", "")

    def _refused_as_unsure(self, error: CliRefused) -> bool:
        if self._mode == "restart":
            return True
        if self.state is not None and self.state.state == "unsure":
            return True
        # A search that became unsure elsewhere (another window, the skill).
        return "is unsure" in str(error.detail or "")

    def _worker_finished(self) -> None:
        self._busy = False
        self.context.write_lock.release(self)
        self._render()

    def _show_error(self, key: str, detail: str) -> None:
        self._error_key = key
        self._error_detail = detail
        self._resend_on_retry = False
        self.screen = "error"

    # ---------------------------------------------------------------- render

    def _item_line(self, item: BisectItem) -> str:
        key = {
            "silenced": "bisect.item_silenced",
            "disabled": "bisect.item_disabled",
        }.get(item.kind, "bisect.item_unknown")
        name = self.context.package_names.label_html(item.package)
        return "• " + self.tr(key, name=name)

    def _culprit_label(self) -> str:
        culprit = self.state.culprit if self.state is not None else None
        if culprit is None:
            return ""
        return self.context.package_names.label(culprit.package)

    def _dropped_label(self) -> str:
        """The apps the search can no longer change, named in the UI language."""
        state = self.state
        if state is None:
            return ""
        names = self.context.package_names
        labels = []
        for item in state.dropped:
            name = names.name_for(item.package)
            if not name and item.name.strip() and item.name.strip() != item.package:
                name = item.name.strip()
            labels.append(f"{name} ({item.package})" if name else item.package)
        return ", ".join(labels)

    @property
    def search_known(self) -> bool:
        return self.state is not None and self.state.state in _SEARCH_OPEN

    def _tests_text(self, count: int) -> str:
        key = "bisect.tests_one" if count == 1 else "bisect.tests_n"
        return self.tr(key, count=count)

    def _render(self) -> None:
        screen = self.screen
        state = self.state
        busy = self._busy
        title = body = count = listing = question = detail = ""

        if screen == "loading":
            title = self.tr("bisect.title")
            body = self.tr("bisect.loading")
        elif screen == "intro":
            title = self.tr("bisect.title")
            body = self.tr("bisect.intro")
        elif screen == "step" and state is not None:
            title = self.tr("bisect.step_title")
            body = self.tr("bisect.step_body")
            tests = self._tests_text(state.steps_left)
            count = (
                self.tr("bisect.first_count", tests=tests)
                if self._first_test
                else self.tr("bisect.left_count", tests=tests)
            )
            listing = "<br>".join(self._item_line(item) for item in state.testing)
            question = self.tr("bisect.question")
        elif screen == "resume":
            title = self.tr("bisect.resume_title")
            body = self.tr("bisect.resume_body")
        elif screen == "found" and state is not None:
            culprit = state.culprit
            name = self._culprit_label()
            title = self.tr("bisect.found_title")
            if culprit is not None and culprit.kind == "silenced":
                key = "bisect.found_body_silenced"
            elif culprit is not None and culprit.kind != "disabled":
                key = "bisect.found_body_unknown"
            else:
                key = "bisect.found_body"
            body = self.tr(key, name=name)
        elif screen == "not_caused" and state is not None:
            if state.together:
                title = self.tr("bisect.together_title")
                body = self.tr("bisect.together_body")
                names = self.context.package_names
                listing = "<br>".join(
                    f"• {names.label_html(item.package)}" for item in state.together
                )
                count = self.tr("bisect.together_next")
            else:
                title = self.tr("bisect.not_caused_title")
                body = self.tr("bisect.not_caused_body")
        elif screen == "unsure":
            title = self.tr("bisect.unsure_title")
            name = self._dropped_label()
            body = (
                self.tr("bisect.unsure_body", name=name)
                if name
                else self.tr("bisect.unsure_body_unnamed")
            )
            count = self.tr("bisect.unsure_next")
        elif screen == "aborted":
            title = self.tr("bisect.aborted_title")
            body = self.tr("bisect.aborted_body")
        elif screen == "restored":
            title = self.tr("bisect.restored_title")
            body = self.tr("bisect.restored_body")
        elif screen == "error":
            title = self.tr("bisect.error_title")
            body = self.tr(self._error_key)
            detail = self._error_detail
            count = self.tr("bisect.error_next")

        for label, text in (
            (self.title_label, title),
            (self.body_label, body),
            (self.count_label, count),
            (self.list_label, listing),
            (self.question_label, question),
            (self.detail_label, detail),
        ):
            label.setText(text)
            label.setVisible(bool(text))
        self.list_label.setText(listing)
        # Screen readers get plain words, not markup.
        plain = listing.replace("<br>", "\n").replace("<small>", "").replace("</small>", "")
        self.list_label.setAccessibleName(html.unescape(plain))
        for label in (
            self.title_label,
            self.body_label,
            self.count_label,
            self.question_label,
            self.detail_label,
        ):
            label.setAccessibleName(label.text())

        set_text(

            self.retry_button,
            self.tr("bisect.restore" if self._restore_failed else "common.retry")
        )
        self.retry_button.setAccessibleName(self.retry_button.text())
        set_text(self.busy_label, self.tr("bisect.busy"))
        self.busy_label.setAccessibleName(self.busy_label.text())
        self.busy_label.setVisible(busy)
        elsewhere = self.phone_busy_elsewhere()
        set_text(self.wait_label, self.tr("common.wait_phone"))
        self.wait_label.setAccessibleName(self.wait_label.text())
        self.wait_label.setVisible(elsewhere and screen not in ("loading",))
        writes = not busy and not elsewhere
        known = self.search_known

        visible = {
            self.start_button: screen == "intro",
            self.restart_button: screen == "unsure" and not self._restore_failed,
            self.still_broken_button: screen == "step",
            self.fixed_button: screen == "step",
            self.resume_button: screen == "resume",
            self.retry_button: screen == "error",
            # A search in progress: the way out is always on screen.
            self.abort_button: (
                screen in ("step", "resume", "unsure") or (screen == "error" and known)
            ) and not self._restore_failed,
            self.restore_button: (
                screen == "error"
                or (screen == "not_caused" and state is not None and bool(state.together))
            )
            and not self._restore_failed,
            self.back_button: screen in ("intro", "loading")
            or (screen == "error" and not known),
            self.done_button: screen in ("found", "not_caused", "aborted", "restored"),
        }
        for widget, show in visible.items():
            widget.setVisible(show)
            widget.setEnabled(show and writes)
        # Leaving is always possible while nothing runs here.
        self.back_button.setEnabled(not busy)
        self.done_button.setEnabled(not busy)

    # ----------------------------------------------------------------- reset

    def shutdown(self) -> None:
        self._call.shutdown(5000)

    def reset(self) -> None:
        self._call.shutdown(5000)
        self.context.write_lock.release(self)
        self.outcome = None
        self.outcome_name = ""
        self._busy = False
        self._mode = ""
        self._last_step = None
        self._resend_on_retry = False
        self._restore_failed = False
        self._error_detail = ""
        self.state = None
        self.screen = "loading"
        self._render()

    # ------------------------------------------------------------ translation

    def retranslate(self) -> None:
        self.start_button.setText(self.tr("bisect.start"))
        self.still_broken_button.setText(self.tr("bisect.still_broken"))
        self.fixed_button.setText(self.tr("bisect.fixed"))
        self.resume_button.setText(self.tr("bisect.resume"))
        self.restore_button.setText(self.tr("bisect.restore"))
        self.restart_button.setText(self.tr("bisect.restart"))
        self.abort_button.setText(self.tr("bisect.abort"))
        self.back_button.setText(self.tr("common.back"))
        self.done_button.setText(self.tr("bisect.done"))
        for widget in (
            self.start_button,
            self.restart_button,
            self.still_broken_button,
            self.fixed_button,
            self.resume_button,
            self.retry_button,
            self.restore_button,
            self.abort_button,
            self.back_button,
            self.done_button,
        ):
            widget.setAccessibleName(widget.text())
        self._render()


__all__ = ["SCREENS", "BisectPage"]
