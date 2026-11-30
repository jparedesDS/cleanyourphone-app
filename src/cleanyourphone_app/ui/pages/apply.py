"""Apply the reviewed selection in visible, verified batches.

The page never starts a write by itself. It calls ``session.start_apply()``
exactly once when the user clicks Apply, runs the :class:`ApplyController` on a
``BackgroundCall`` worker, and keeps every widget update on the UI thread by
receiving progress through a queued signal. Window close stays blocked while a
batch is in flight, and a failure shows the packages that are actually still
disabled instead of claiming the phone is unchanged. The controller also takes
local before/after measurements; they are part of the summary and never gate or
undo a package write.

On the ads path the page sends the reviewed ``(package, action)`` pairs to
:meth:`ApplyController.run_ads`: ``disable`` and ``silence`` batches of at most
five, with the same verification, stop flag and failure report.

On the common path (wave B) the page runs a :class:`CommonRound`: the first
batch, then the test restart (``reboot --wait``). An ``ok`` restart hands over
to the restart-check page (``restart_check_needed``); only its "Todo bien"
(:meth:`continue_common`) runs the remaining batches. "Algo falla" stops the
round (:meth:`stop_common`). After the remaining batches the phone restarts
once more. Any restart status other than ``ok``, including another phone
(``different_phone``), stops the round here with the plain reason, says that
the changes can still be undone, and offers "Reconnect" (the old address) and
"Connect again" (the Connect page, for a new Wi-Fi address or the cable,
:meth:`check_reattached`). Undo appears once the same phone answers again.
A restart that only lost the connection (``wifi_dropped`` or ``timeout``) is
the exception: once the same phone answers again, the restart counts as done.
After the test restart the restart check opens (as on ``ok``); after the final
restart the round ends on Done. Any other stop is final: no further batch runs.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from cleanyourphone_app.domain.apply import (
    ApplyController,
    ApplyProgress,
    ApplyResult,
    ApplySummary,
    CommonRound,
    ads_batches,
)
from cleanyourphone_app.domain.batches import split_batches
from cleanyourphone_app.domain.models import ProbeData
from cleanyourphone_app.domain.session import SessionError
from cleanyourphone_app.services.logging import LOGGER_NAME
from cleanyourphone_app.ui.a11y import set_text
from cleanyourphone_app.ui.pages.base import Page
from cleanyourphone_app.ui.workers import BackgroundCall

if TYPE_CHECKING:
    from cleanyourphone_app.services.cli import CliClient
    from cleanyourphone_app.ui.app import AppContext


class ApplyPage(Page):
    """Progress, a batch list and a stop-after-this-batch flag."""

    progress_ready = Signal(object)
    completed = Signal(object)
    # Common path: the test restart was ok; the int is how many apps are left.
    restart_check_needed = Signal(int)
    # Common path: the old address does not answer; open Connect to find the
    # phone again (a new Wi-Fi address, or the USB cable).
    reconnect_requested = Signal()

    def __init__(
        self,
        context: AppContext,
        cli: CliClient | None = None,
        controller: object | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(context, parent)
        self._cli = cli if cli is not None else context.cli
        self._controller = controller
        self._busy = False
        self._started = False
        self._stop_requested = False
        self._selected: tuple[str, ...] = ()
        self._applied: tuple[str, ...] = ()
        self._result: ApplyResult | None = None
        self._ads_provider: str | None = None
        self._batch_index = 1
        self._total_batches = 0
        self._batch_size = 5
        self._documented = False
        self._ads_path = False
        self._changes: tuple[tuple[str, str], ...] = ()
        self._manual: tuple[tuple[str, str], ...] = ()
        self._status_key: str | None = None
        self._status_kwargs: dict[str, object] = {}
        self._error_key: str | None = None
        self.last_summary: ApplySummary | None = None
        # Common path (wave B): the round, and its stop after the restart.
        self._common_path = False
        self._round: CommonRound | None = None
        self._restart_check_pending = False
        self._restart_reason: str | None = None
        self._reconnected = False
        self._reconnecting = False
        self._restart_final = False
        # The CLI's `unlocked` from the latest same-phone probe (None: unknown).
        self._probe_unlocked: bool | None = None
        # (serial, transport) Connect found; checked before it is adopted.
        self._pending_address: tuple[str, object] | None = None

        self._call = BackgroundCall(self)
        self._call.succeeded.connect(self._apply_succeeded)
        self._call.failed.connect(self._apply_failed)
        self._call.finished.connect(self._apply_finished)
        self._reconnect_call = BackgroundCall(self)
        self._reconnect_call.succeeded.connect(self._reconnect_succeeded)
        self._reconnect_call.failed.connect(self._reconnect_failed)
        self._reconnect_call.finished.connect(self._reconnect_finished)
        self.progress_ready.connect(self._on_progress)
        self._build_ui()
        self.retranslate()
        context.write_lock.subscribe(self._update_actions)

    # ------------------------------------------------------------------ state

    @property
    def busy(self) -> bool:
        return self._busy

    @property
    def close_blocked(self) -> bool:
        return self._busy or self._call.active

    @property
    def result(self) -> ApplyResult | None:
        return self._result

    @property
    def applied_packages(self) -> tuple[str, ...]:
        return self._applied

    @property
    def ads_provider(self) -> str | None:
        return self._ads_provider

    @property
    def reconnect_busy(self) -> bool:
        return self._reconnecting

    @property
    def awaiting_restart_check(self) -> bool:
        """The common round waits for the answer to the restart check."""
        return self._round is not None and self._round.can_continue

    def set_ads_provider(self, provider: str | None) -> None:
        """Record the optional DNS preset chosen on Review."""
        if provider is None:
            self._ads_provider = None
            return
        if not isinstance(provider, str) or not provider.strip():
            raise ValueError("ads provider must be a non-empty string or None")
        self._ads_provider = provider.strip()

    # ------------------------------------------------------------------ build

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(52, 44, 52, 44)
        layout.setSpacing(12)

        self.title_label = QLabel(self)
        self.title_label.setProperty("role", "title")
        self.title_label.setWordWrap(True)

        self.body_label = QLabel(self)
        self.body_label.setProperty("role", "body")
        self.body_label.setWordWrap(True)

        self.do_not_close_label = QLabel(self)
        self.do_not_close_label.setProperty("role", "muted")
        self.do_not_close_label.setWordWrap(True)

        self.batch_label = QLabel(self)
        self.batch_label.setObjectName("apply_batch_label")
        self.batch_label.setProperty("role", "brand")
        self.batch_label.setWordWrap(True)

        self.progress_bar = QProgressBar(self)
        self.progress_bar.setObjectName("apply_progress")
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(True)

        self.status_label = QLabel(self)
        self.status_label.setProperty("role", "muted")
        self.status_label.setWordWrap(True)

        # Shown while the CLI waits for the first unlock (its own request goes
        # to stderr under --json, so the app says it itself).
        self.unlock_label = QLabel(self)
        self.unlock_label.setObjectName("apply_unlock_label")
        self.unlock_label.setProperty("role", "warning")
        self.unlock_label.setWordWrap(True)
        self.unlock_label.hide()

        self.packages_caption = QLabel(self)
        self.packages_caption.setProperty("role", "muted")

        self.package_list = QListWidget(self)
        self.package_list.setObjectName("apply_package_list")
        self.package_list.setSelectionMode(
            QListWidget.SelectionMode.NoSelection
        )
        self.package_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self.remaining_label = QLabel(self)
        self.remaining_label.setObjectName("apply_remaining_label")
        self.remaining_label.setProperty("role", "error")
        self.remaining_label.setWordWrap(True)
        self.remaining_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.remaining_label.hide()

        self.stopping_label = QLabel(self)
        self.stopping_label.setProperty("role", "muted")
        self.stopping_label.setWordWrap(True)
        self.stopping_label.hide()

        self.error_label = QLabel(self)
        self.error_label.setProperty("role", "error")
        self.error_label.setWordWrap(True)
        self.error_label.hide()

        self.empty_label = QLabel(self)
        self.empty_label.setProperty("role", "muted")
        self.empty_label.setWordWrap(True)
        self.empty_label.hide()

        self.apply_button = QPushButton(self)
        self.apply_button.setObjectName("apply_button")
        self.apply_button.setProperty("primary", True)
        self.apply_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.apply_button.clicked.connect(lambda checked=False: self.apply())

        self.stop_button = QPushButton(self)
        self.stop_button.setObjectName("apply_stop_button")
        self.stop_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stop_button.clicked.connect(self._request_stop)
        self.stop_button.hide()

        self.undo_button = QPushButton(self)
        self.undo_button.setObjectName("apply_undo_button")
        self.undo_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.undo_button.clicked.connect(self._undo_partial)
        self.undo_button.hide()

        self.reconnect_button = QPushButton(self)
        self.reconnect_button.setObjectName("apply_reconnect_button")
        self.reconnect_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reconnect_button.clicked.connect(self._reconnect)
        self.reconnect_button.hide()

        self.connect_again_button = QPushButton(self)
        self.connect_again_button.setObjectName("apply_connect_again_button")
        self.connect_again_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.connect_again_button.clicked.connect(self._connect_again)
        self.connect_again_button.hide()

        self.undo_later_label = QLabel(self)
        self.undo_later_label.setObjectName("apply_undo_later_label")
        self.undo_later_label.setProperty("role", "muted")
        self.undo_later_label.setWordWrap(True)
        self.undo_later_label.hide()

        self.wait_label = QLabel(self)
        self.wait_label.setObjectName("apply_wait_label")
        self.wait_label.setProperty("role", "warning")
        self.wait_label.setWordWrap(True)
        self.wait_label.hide()

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(10)
        actions.addWidget(self.reconnect_button)
        actions.addWidget(self.connect_again_button)
        actions.addWidget(self.undo_button)
        actions.addStretch(1)
        actions.addWidget(self.stop_button)
        actions.addWidget(self.apply_button)

        layout.addWidget(self.title_label)
        layout.addWidget(self.body_label)
        layout.addWidget(self.do_not_close_label)
        layout.addWidget(self.batch_label)
        layout.addWidget(self.progress_bar)
        layout.addWidget(self.status_label)
        layout.addWidget(self.unlock_label)
        layout.addWidget(self.packages_caption)
        layout.addWidget(self.package_list, 1)
        layout.addWidget(self.empty_label)
        layout.addWidget(self.remaining_label)
        layout.addWidget(self.stopping_label)
        layout.addWidget(self.error_label)
        layout.addWidget(self.undo_later_label)
        layout.addWidget(self.wait_label)
        layout.addLayout(actions)

    # ---------------------------------------------------------------- actions

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._started and not self._busy:
            self._sync_from_session()

    def apply(self) -> None:
        """Start applying, exactly once, for the reviewed selection."""
        if self._busy or self._started or self._call.active:
            return
        if self.phone_busy_elsewhere():
            self._update_actions()
            return
        session = self.context.session
        if not session.can_apply():
            self._show_error("apply.not_ready")
            self._sync_from_session()
            return

        selected = session.selected_packages
        ads_path = session.path == "ads"
        common_path = session.path == "common"
        changes = tuple(session.ads_actions) if ads_path else ()
        profile_id = session.profile_id
        if ads_path:
            if not changes:
                self._show_error("apply.not_ready")
                return
        elif common_path:
            if not selected:
                self._show_error("apply.not_ready")
                return
        elif not isinstance(profile_id, str) or not profile_id.strip():
            self._show_error("apply.not_ready")
            return

        try:
            session.start_apply()
        except SessionError:
            self._show_error("apply.not_ready")
            self._sync_from_session()
            return

        self._started = True
        self._stop_requested = False
        self._selected = tuple(selected)
        self._applied = ()
        self._result = None
        self.last_summary = None
        self._ads_path = ads_path
        self._common_path = common_path
        self._restart_check_pending = False
        self._restart_reason = None
        self._reconnected = False
        self._changes = changes
        self._manual = tuple(session.manual_steps) if ads_path else ()
        self._documented = (
            not ads_path
            and not common_path
            and session.verification == "documented"
        )
        self._batch_size = 1 if self._documented else 5
        set_text(self.body_label, self.tr(self._body_key()))
        self._total_batches = self._count_batches()
        self._batch_index = 1
        self._fill_packages()
        self._render_batch()
        self._set_busy(True)

        controller = self._controller
        if controller is None:
            controller = ApplyController(
                self._cli,
                backup=session.backup_path,
                batch_size=self._batch_size,
            )
            self._controller = controller

        ads_provider = self._ads_provider

        if common_path:
            common_round = CommonRound(controller, self._selected)
            self._round = common_round
            # The first batch and the test restart always run to the end.
            self.stop_button.hide()

            def call() -> ApplyResult:
                return common_round.first(on_progress=self.progress_ready.emit)

            if not self._call.start(call):
                self._set_busy(False)
                self._show_error("apply.not_ready")
            return

        if ads_path:

            def call() -> ApplyResult:
                return controller.run_ads(
                    changes,
                    on_progress=self.progress_ready.emit,
                    should_stop=lambda: self._stop_requested,
                )

            if not self._call.start(call):
                self._set_busy(False)
                self._show_error("apply.not_ready")
            return

        def call() -> ApplyResult:
            return controller.run(
                self._selected,
                profile_id,
                on_progress=self.progress_ready.emit,
                should_stop=lambda: self._stop_requested,
                ads_provider=ads_provider,
            )

        if not self._call.start(call):
            self._set_busy(False)
            self._show_error("apply.not_ready")

    def continue_common(self) -> bool:
        """"Todo bien": run the remaining batches of the common round."""
        common_round = self._round
        if (
            common_round is None
            or not common_round.can_continue
            or self._busy
            or self._call.active
        ):
            return False
        if self.phone_busy_elsewhere():
            self._update_actions()
            return False
        self._stop_requested = False
        self._set_busy(True)

        def call() -> ApplyResult:
            return common_round.rest(
                on_progress=self.progress_ready.emit,
                should_stop=lambda: self._stop_requested,
            )

        if not self._call.start(call):
            self._set_busy(False)
            return False
        return True

    def stop_common(self) -> bool:
        """"Algo falla": end the round now; no further batch will run."""
        common_round = self._round
        if (
            common_round is None
            or not common_round.can_continue
            or self._busy
            or self._result is None
        ):
            return False
        self._round = None
        self._result = replace(self._result, awaiting_restart_check=False)
        self._finish_session()
        self._finish_done(stopped=True)
        return True

    def _request_stop(self) -> None:
        if not self._busy or self._stop_requested:
            return
        self._stop_requested = True
        self.stop_button.setEnabled(False)
        self.stopping_label.setText(self.tr("apply.stopping"))
        self.stopping_label.show()

    def _undo_partial(self) -> None:
        if self._result is None or self._busy:
            return
        self._finish_done(stopped=False)

    def _finish_done(self, *, stopped: bool) -> None:
        if self._result is None:
            return
        disable = {pkg for pkg, action in self._changes if action == "disable"}
        if self._common_path:
            path = "common"
            # Only what the phone reports off now, never what was sent.
            disabled = tuple(self._result.disabled_now)
        else:
            path = "ads" if self._ads_path else "profile"
            disabled = tuple(p for p in self._applied if p in disable)
        summary = ApplySummary(
            result=self._result,
            applied=tuple(self._applied),
            selected=tuple(self._selected),
            stopped=stopped,
            path=path,
            disabled=disabled,
            # Only what the journal confirms, never what was merely sent.
            silenced=tuple(self._result.silenced) if self._ads_path else (),
            manual=self._manual,
        )
        self.last_summary = summary
        self.completed.emit(summary)
        self._go("done")

    # --------------------------------------------------------------- workers

    def _apply_succeeded(self, result: object) -> None:
        if not isinstance(result, ApplyResult):
            self._apply_failed(RuntimeError("invalid apply result"))
            return

        self._result = result
        if self._common_path and result.awaiting_restart_check:
            # Ask after the worker has finished (and the lock is released).
            self._restart_check_pending = True
            return
        if self._common_path and result.restart_status not in (None, "ok"):
            if self._round is not None and not self._round.can_resume:
                self._round = None
            self._show_restart_failure(result)
            return
        if result.completed:
            self._finish_session()
            self._finish_done(stopped=False)
            return

        if result.failed_batch is not None:
            self._show_failure(result, plan_changed=False)
            return

        if self._stop_requested:
            self._finish_session()
            self._finish_done(stopped=True)
            return

        self._show_failure(result, plan_changed=True)

    def _apply_failed(self, error: object) -> None:
        logging.getLogger(LOGGER_NAME).warning(
            "apply worker failed: %s", type(error).__name__
        )
        synthetic = ApplyResult(
            completed=False,
            failed_batch=(),
            remaining_disabled=(),
            rollback_verified=False,
            verify={},
        )
        self._result = synthetic
        self._show_failure(synthetic, plan_changed=False)

    def _apply_finished(self) -> None:
        self._set_busy(False)
        if self._restart_check_pending:
            self._restart_check_pending = False
            remaining = 0
            if self._round is not None:
                remaining = sum(len(batch) for batch in self._round.batches[1:])
            self.restart_check_needed.emit(remaining)
            self._go("restart_check")

    # ----------------------------------------------------- restart failure

    def _show_restart_failure(self, result: ApplyResult) -> None:
        """The test restart did not end ``ok``: the round stops for good."""
        self._restart_reason = result.restart_status or "unknown"
        self._restart_final = result.final_restart
        self._reconnected = False
        self._error_key = None
        self._render_restart_failure()
        self.error_label.show()
        self.remaining_label.setText(
            remaining_text(
                self.tr, result, label=self.context.package_names.label
            )
        )
        self.remaining_label.show()
        self.stopping_label.hide()
        self.status_label.clear()
        self._status_key = None
        self._update_actions()

    def _render_restart_failure(self) -> None:
        reason = self._restart_reason
        if reason is None:
            return
        key = f"apply.restart_reason.{reason}"
        if not self.context.translator.has(key):
            key = "apply.restart_reason.unknown"
        stopped = (
            "apply.restart_final_stopped"
            if self._restart_final
            else "apply.restart_stopped"
        )
        text = f"{self.tr(key)} {self.tr(stopped)}"
        if self._can_resume and reason == "locked":
            text = f"{self.tr(key)} " + self.tr(
                "apply.restart_locked_final_resume"
                if self._restart_final
                else "apply.restart_locked_resume"
            )
        elif self._can_resume:
            if self._restart_final:
                text = f"{text} {self.tr('apply.restart_final_resume')}"
            else:
                # The round goes on once this phone is back: not "no more".
                text = f"{self.tr(key)} {self.tr('apply.restart_resume')}"
        set_text(self.error_label, text)
        self.error_label.setAccessibleName(self.error_label.text())

    @property
    def _can_resume(self) -> bool:
        return self._round is not None and self._round.can_resume

    @property
    def restart_failed(self) -> bool:
        """The common round stopped at a restart that did not end ``ok``."""
        return self._restart_reason is not None

    def _reconnect(self, checked: bool = False) -> None:
        """Read-only: is the phone answering again at its old address?"""
        if self._restart_reason is None or self._reconnecting:
            return
        self._start_reconnect_probe()

    def _connect_again(self, checked: bool = False) -> None:
        """The old address is gone: find the phone again on Connect."""
        if self._restart_reason is None or self._reconnecting:
            return
        self.reconnect_requested.emit()

    def check_reattached(self, serial: str, transport: object) -> bool:
        """Connect found a phone at ``serial``: is it the one being cleaned?

        The CLI is pointed at the new address only for this read-only probe;
        the session adopts it only when the probe matches the phone of this
        round. Otherwise the CLI goes back to the session's address.
        """
        if self._restart_reason is None or self._reconnecting:
            return False
        if not isinstance(serial, str) or not serial.strip():
            return False
        self._pending_address = (serial, transport)
        self._cli.set_serial(serial)
        self._start_reconnect_probe()
        return True

    def _start_reconnect_probe(self) -> None:
        self._set_status("apply.reconnecting")
        self._reconnecting = True
        if not self._reconnect_call.start(self._cli.probe):
            self._reconnecting = False
            self._drop_pending_address()
        self._update_actions()

    def _drop_pending_address(self) -> None:
        if self._pending_address is not None:
            self._pending_address = None
            self._cli.set_serial(self.context.session.serial)

    def _reconnect_finished(self) -> None:
        self._reconnecting = False
        self._update_actions()

    def _reconnect_succeeded(self, result: object) -> None:
        if not isinstance(result, ProbeData):
            self._drop_pending_address()
            self._set_status("apply.reconnect_failed")
            return
        if not _same_phone(self.context.session.probe, result):
            self._drop_pending_address()
            self._reconnected = False
            self._set_status("apply.reconnect_other")
            return
        pending = self._pending_address
        self._pending_address = None
        if pending is not None:
            try:
                self.context.session.reattach(*pending)
            except (SessionError, ValueError, TypeError):
                self._cli.set_serial(self.context.session.serial)
                self._set_status("apply.reconnect_failed")
                return
        self._reconnected = True
        self._probe_unlocked = result.unlocked
        if self._can_resume:
            self._resume_round()
            return
        self._set_status("apply.reconnect_ok")

    def _resume_round(self) -> None:
        """The same phone is back after a lost restart: the round goes on."""
        common_round = self._round
        if common_round is None or self._busy or self._call.active:
            return
        reason, final = self._restart_reason, self._restart_final
        self._restart_reason = None
        self._restart_final = False
        self._reconnected = False
        self.remaining_label.hide()
        self.undo_later_label.hide()
        self._set_status("apply.reconnect_resume")
        self._set_busy(True)
        # Reading the phone back cannot be stopped half way.
        self.stop_button.hide()
        unlocked = self._probe_unlocked
        if not self._call.start(lambda: common_round.resume(unlocked)):
            self._set_busy(False)
            # Could not start: keep the stop, with Undo for the same phone.
            self._round = None
            self._restart_reason, self._restart_final = reason, final
            self._reconnected = True
            self._render_restart_failure()
            self.error_label.show()
            self._set_status("apply.reconnect_ok")
            self._update_actions()

    def _reconnect_failed(self, error: object) -> None:
        logging.getLogger(LOGGER_NAME).warning(
            "reconnect probe failed: %s", type(error).__name__
        )
        self._drop_pending_address()
        self._set_status("apply.reconnect_failed")

    def _record_batch(self) -> None:
        try:
            self.context.session.batch_done()
        except SessionError:
            logging.getLogger(LOGGER_NAME).warning(
                "could not record a completed apply batch"
            )

    def _finish_session(self) -> None:
        try:
            self.context.session.finish()
        except SessionError:
            logging.getLogger(LOGGER_NAME).warning(
                "could not mark the apply session as finished"
            )

    # ----------------------------------------------------------------- events

    def _on_progress(self, progress: object) -> None:
        if not isinstance(progress, ApplyProgress):
            return
        self._applied = tuple(progress.completed)
        self._batch_index = progress.batch_index
        self._total_batches = progress.total_batches
        self._render_batch()

        if progress.phase == "started":
            self._set_status(
                "apply.running_batch",
                current=progress.batch_index,
                total=progress.total_batches,
            )
            self.progress_bar.setValue(max(0, progress.batch_index - 1))
        elif progress.phase == "done":
            self._set_status(
                "apply.batch_done",
                current=progress.batch_index,
                total=progress.total_batches,
            )
            self.progress_bar.setValue(progress.batch_index)
            self._record_batch()
        elif progress.phase == "skipped":
            self._set_status("apply.plan_changed")
        elif progress.phase == "stopped":
            self._set_status("apply.stopping")
        elif progress.phase == "restarting":
            self._set_status("apply.restarting")
            set_text(self.unlock_label, self.tr("apply.restarting_unlock"))
            self.unlock_label.setAccessibleName(self.unlock_label.text())
            self.unlock_label.show()

    # ------------------------------------------------------------------ state

    def _body_key(self) -> str:
        if self._ads_path:
            return "apply.body_ads"
        if self._common_path:
            return "apply.body_common"
        return "apply.body_documented" if self._documented else "apply.body"

    def _count_batches(self) -> int:
        if self._ads_path:
            return len(ads_batches(self._changes, 5)) if self._changes else 0
        if self._round is not None:
            return self._round.total_batches
        return len(split_batches(self._selected, self._batch_size))

    def _sync_from_session(self) -> None:
        session = self.context.session
        selected = tuple(session.selected_packages)
        self._selected = selected
        self._ads_path = session.path == "ads"
        self._common_path = session.path == "common"
        self._changes = tuple(session.ads_actions) if self._ads_path else ()
        self._manual = tuple(session.manual_steps) if self._ads_path else ()
        self._documented = (
            not self._ads_path
            and not self._common_path
            and session.verification == "documented"
        )
        self._batch_size = 1 if self._documented else 5
        set_text(self.body_label, self.tr(self._body_key()))
        self._total_batches = self._count_batches()
        self._batch_index = 1
        self._fill_packages()
        self._render_batch()
        if self.context.session.can_apply():
            self._clear_error()
        self._update_actions()

    def _fill_packages(self) -> None:
        self.package_list.clear()
        actions = dict(self._changes)
        names = self.context.package_names
        for package in self._selected:
            text = names.label(package)
            action = actions.get(package)
            if action is not None:
                key = (
                    "ads_review.action_silence"
                    if action == "silence"
                    else "ads_review.action_disable"
                )
                text = f"{text} \u2014 {self.tr(key)}"
            item = QListWidgetItem(text, self.package_list)
            item.setToolTip(package)
        self.package_list.setVisible(bool(self._selected))
        self.packages_caption.setVisible(bool(self._selected))

    def _render_batch(self) -> None:
        if self._total_batches < 1:
            self.batch_label.hide()
            self.progress_bar.hide()
            return
        total = self._total_batches
        index = min(max(1, self._batch_index), total)
        set_text(
            self.batch_label,
            self.tr("apply.batch_of", current=index, total=total)
        )
        self.batch_label.show()
        self.progress_bar.setMaximum(total)
        self.progress_bar.show()

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        # Every apply run holds the window's one phone-write lock.
        if busy:
            self.context.write_lock.acquire(self)
        else:
            self.context.write_lock.release(self)
        if not busy:
            self.unlock_label.hide()
        if busy:
            self._clear_error()
            self.remaining_label.hide()
            self.undo_button.hide()
            self.stop_button.setEnabled(not self._stop_requested)
            set_text(self.stop_button, self.tr("apply.stop_after_batch"))
            self.stop_button.show()
            self.status_label.show()
        else:
            self.stop_button.hide()
            if self._undo_offered():
                self.undo_button.show()
        set_text(
            self.apply_button,
            self.tr("apply.applying" if busy else "apply.start")
        )
        self._update_actions()

    def _undo_offered(self) -> bool:
        """Undo after a failed or stopped run; after a failed test restart
        only once the same phone answers again."""
        result = self._result
        if result is None or result.completed or result.awaiting_restart_check:
            return False
        if self._restart_reason is not None:
            # A locked phone is the same phone (the CLI checked its key).
            return self._reconnected or self._restart_reason == "locked"
        return True

    def _reconnect_label_key(self) -> str:
        return {
            "locked": "apply.unlocked",
            "disconnected": "apply.connected",
        }.get(self._restart_reason or "", "apply.reconnect")

    def _update_actions(self) -> None:
        restart_failed = self._restart_reason is not None
        locked = self._restart_reason == "locked"
        lost = restart_failed and not self._reconnected and not locked
        set_text(self.reconnect_button, self.tr(self._reconnect_label_key()))
        self.reconnect_button.setVisible((lost or locked) and not self._busy)
        self.reconnect_button.setEnabled(not self._reconnecting)
        self.connect_again_button.setVisible(lost and not self._busy)
        self.connect_again_button.setEnabled(not self._reconnecting)
        self.undo_later_label.setVisible(
            restart_failed and not locked and not self._busy
        )
        if restart_failed:
            self.undo_button.setVisible(self._undo_offered() and not self._busy)
        can_start = (
            not self._busy
            and not self._started
            and self.context.session.can_apply()
        )
        elsewhere = self.phone_busy_elsewhere()
        self.apply_button.setEnabled(can_start and not elsewhere)
        set_text(self.wait_label, self.tr("common.wait_phone"))
        self.wait_label.setAccessibleName(self.wait_label.text())
        self.wait_label.setVisible(elsewhere and not self._started)
        self.stop_button.setEnabled(self._busy and not self._stop_requested)
        self.empty_label.setVisible(
            not self._busy and not self._selected and not self._started
        )

    def _show_failure(self, result: ApplyResult, *, plan_changed: bool) -> None:
        key = (
            "apply.plan_changed"
            if plan_changed
            else ("apply.failed_ads" if self._ads_path else "apply.failed")
        )
        self._error_key = key
        set_text(self.error_label, self.tr(key))
        self.error_label.show()

        self.remaining_label.setText(
            remaining_text(
                self.tr,
                result,
                ads=self._ads_path,
                label=self.context.package_names.label,
            )
        )
        self.remaining_label.show()
        if self._undo_offered():
            self.undo_button.show()
        self.stopping_label.hide()
        self._update_actions()

    def _set_status(self, key: str, **kwargs: object) -> None:
        self._status_key = key
        self._status_kwargs = dict(kwargs)
        self.status_label.setText(self.tr(key, **kwargs))
        self.status_label.show()

    def _show_error(self, key: str) -> None:
        self._error_key = key
        set_text(self.error_label, self.tr(key))
        self.error_label.show()

    def _clear_error(self) -> None:
        self._error_key = None
        set_text(self.error_label, "")
        self.error_label.hide()

    # ----------------------------------------------------------------- reset

    def shutdown(self) -> None:
        self._call.shutdown(5000)
        self._reconnect_call.shutdown(2000)

    def reset(self) -> None:
        self._call.shutdown(5000)
        self._reconnect_call.shutdown(2000)
        self.context.write_lock.release(self)
        self._common_path = False
        self._round = None
        self._restart_check_pending = False
        self._restart_reason = None
        self._restart_final = False
        self._pending_address = None
        self._reconnected = False
        self._reconnecting = False
        self._busy = False
        self._started = False
        self._stop_requested = False
        self._selected = ()
        self._applied = ()
        self._result = None
        self._ads_provider = None
        self._ads_path = False
        self._changes = ()
        self._manual = ()
        self._controller = None
        self.last_summary = None
        self._batch_index = 1
        self._total_batches = 0
        self._status_key = None
        self._status_kwargs = {}
        self.next_page = None
        self._clear_error()
        self.remaining_label.hide()
        self.stopping_label.hide()
        self.undo_button.hide()
        self.reconnect_button.hide()
        self.connect_again_button.hide()
        self.undo_later_label.hide()
        self.unlock_label.hide()
        self.stop_button.hide()
        self.status_label.clear()
        self.package_list.clear()
        self.package_list.hide()
        self.packages_caption.hide()
        set_text(self.apply_button, self.tr("apply.start"))
        self._render_batch()
        self._update_actions()

    # ------------------------------------------------------------ translation

    def retranslate(self) -> None:
        self.title_label.setText(self.tr("apply.title"))
        self.body_label.setText(self.tr(self._body_key()))
        self.do_not_close_label.setText(self.tr("apply.do_not_close"))
        self.packages_caption.setText(self.tr("apply.packages"))
        self.empty_label.setText(self.tr("apply.empty_selection"))
        self.apply_button.setText(
            self.tr("apply.applying" if self._busy else "apply.start")
        )
        self.stop_button.setText(self.tr("apply.stop_after_batch"))
        self.undo_button.setText(self.tr("apply.undo_all"))
        self.reconnect_button.setText(self.tr(self._reconnect_label_key()))
        if self.unlock_label.isVisibleTo(self):
            self.unlock_label.setText(self.tr("apply.restarting_unlock"))
        self.connect_again_button.setText(self.tr("apply.connect_again"))
        self.undo_later_label.setText(self.tr("apply.undo_later"))
        self.stopping_label.setText(self.tr("apply.stopping"))
        self._render_batch()
        if self._status_key is not None:
            self.status_label.setText(
                self.tr(self._status_key, **self._status_kwargs)
            )
        if self._error_key is not None:
            self.error_label.setText(self.tr(self._error_key))
        self._render_restart_failure()

        self.title_label.setAccessibleName(self.title_label.text())
        self.body_label.setAccessibleName(self.body_label.text())
        self.do_not_close_label.setAccessibleName(self.do_not_close_label.text())
        self.batch_label.setAccessibleName(self.batch_label.text())
        self.progress_bar.setAccessibleName(self.batch_label.text())
        self.packages_caption.setAccessibleName(self.packages_caption.text())
        self.apply_button.setAccessibleName(self.apply_button.text())
        self.stop_button.setAccessibleName(self.stop_button.text())
        self.undo_button.setAccessibleName(self.undo_button.text())
        self.reconnect_button.setAccessibleName(self.reconnect_button.text())
        self.connect_again_button.setAccessibleName(self.connect_again_button.text())
        self.undo_later_label.setAccessibleName(self.undo_later_label.text())


def _same_phone(before: object, after: ProbeData) -> bool:
    """The phone that answers is the one the session was cleaning.

    The CLI's journal is keyed by ``adb.device_key``. When both probes carry
    that key it must match; an older CLI does not report it, and then model
    and build are all that is compared, so Undo is never offered while
    another phone is attached.
    """
    if not isinstance(before, ProbeData):
        return False
    fields = ("brand", "model", "device", "build", "fingerprint")
    if not all(getattr(before, f) == getattr(after, f) for f in fields):
        return False
    if before.device_key and after.device_key:
        return before.device_key == after.device_key
    return True


def remaining_text(
    tr,
    result: ApplyResult,
    *,
    ads: bool = False,
    label: Callable[[str], str] | None = None,
) -> str:
    """What the phone still has changed after a failed or stopped run.

    Disabled packages come from re-reading the phone; when that read fails the
    disabled state is always reported as unknown. On the ads path, silenced
    packages come from the journal and ``recheck``: re-granted ones are said
    to be on again, the rest are still silenced (and part of Undo all). A
    silence line is only "unknown" when those reads failed. ``label`` names
    each package (``Name (package)``); without it the ids are shown.
    """
    name = label if label is not None else str

    def listed(packages) -> str:
        return ", ".join(name(package) for package in packages)

    lines: list[str] = []
    if result.remaining_disabled:
        lines.append(
            tr(
                "apply.remaining_disabled",
                packages=listed(result.remaining_disabled),
            )
        )
    if result.disabled_unknown:
        lines.append(tr("apply.disabled_unknown"))
    if result.regranted:
        lines.append(
            tr("apply.silence_regranted", packages=listed(result.regranted))
        )
    if result.silenced and not result.completed:
        lines.append(
            tr("apply.remaining_silenced", packages=listed(result.silenced))
        )
    if result.silence_unconfirmed:
        lines.append(
            tr(
                "apply.silence_unknown",
                packages=listed(result.silence_unconfirmed),
            )
        )
    if lines:
        return "\n".join(lines)
    if result.rollback_verified:
        return tr("apply.rollback_verified_ads" if ads else "apply.rollback_verified")
    return tr("apply.state_unknown_ads" if ads else "apply.state_unknown")


__all__ = ["ApplyPage", "remaining_text"]
