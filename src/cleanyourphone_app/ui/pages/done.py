"""The result screen and the single undo path.

Done always tells the truth about what happened: the applied count, the backup
path and, after a failure, the packages that are still disabled. Undo asks for
confirmation only after showing the ``restore --dry-run`` summary. If the
journal restore fails, the page offers the backup fallback explicitly, with a
warning that it reconstructs state from the backup instead of the journal, and
never retries by itself.

Below the result, three quieter actions help after a cleanup: "Algo no
funciona" opens the guided search for the change that broke something,
"Guardar mi selección" saves what this tool changed to a file (``export``) and
"Cargar una selección" reads such a file (``import``, which never applies) and
shows its rows for review; applying them goes through Backup and Apply.

On the ads path the count separates disabled from silenced apps, and the
notification steps the person did on the phone themselves (Android 8-12) are
listed apart under "You turned these off yourself", with how to turn them back
on. They are not part of undo: the app never changed them.

On the common path the count is what the phone reports disabled now (read
back after the round, so an app the phone turned back on at the restart is
not counted), apps that were already off are named apart, and a round
stopped at the test restart says why in plain words.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from cleanyourphone_app.domain.apply import (
    ApplyController,
    ApplyResult,
    ApplySummary,
    UndoResult,
)
from cleanyourphone_app.domain.models import ImportPlan
from cleanyourphone_app.domain.restore_preview import (
    RestorePreview,
    parse_restore_preview,
)
from cleanyourphone_app.services.logging import LOGGER_NAME
from cleanyourphone_app.ui.a11y import set_text
from cleanyourphone_app.ui.pages.apply import remaining_text
from cleanyourphone_app.ui.pages.base import Page
from cleanyourphone_app.ui.workers import BackgroundCall

if TYPE_CHECKING:
    from cleanyourphone_app.services.cli import CliClient
    from cleanyourphone_app.ui.app import AppContext


def _result_ok(result: object) -> bool:
    return bool(getattr(result, "ok", False))


def _snapshot_data(snapshot: object) -> dict:
    """Return the data object of a benchmark snapshot, or an empty mapping."""
    if not isinstance(snapshot, dict):
        return {}
    data = snapshot.get("data")
    return data if isinstance(data, dict) else {}


def _number_text(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return f"{value:g}"


def _dns_text(data: dict) -> str:
    mode = data.get("private_dns_mode")
    specifier = data.get("private_dns_specifier")
    parts = [
        part.strip()
        for part in (mode, specifier)
        if isinstance(part, str) and part.strip()
    ]
    return " ".join(parts)


class DonePage(Page):
    """Summary, confirmation and the explicit backup fallback."""

    # A selection file was read; the window shows its rows for review. The
    # second value is the phone's disabled list read with it (None: unread).
    import_loaded = Signal(object, object)

    def __init__(
        self,
        context: AppContext,
        cli: CliClient | None = None,
        controller: object | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(context, parent)
        self._cli = cli if cli is not None else context.cli
        # A controller injected by a test survives a new round; the default one
        # is rebuilt per round so undo never uses an older round's backup.
        self._injected_controller = controller
        self._controller = controller
        self._busy = False
        self._file_busy = False
        self._mode = ""
        self._error_key: str | None = None
        self._undo_done = False
        self._undo_status_key = "done.undone"
        self.summary: ApplySummary | None = None
        # What the last ``restore --dry-run`` said undo would turn back on.
        self._preview: RestorePreview | None = None

        self._call = BackgroundCall(self)
        self._call.succeeded.connect(self._worker_succeeded)
        self._call.failed.connect(self._worker_failed)
        self._call.finished.connect(self._worker_finished)
        self._search_note: str | None = None
        self._file_mode = ""
        self._file_path = ""
        self._file_key: str | None = None
        self._file_call = BackgroundCall(self)
        self._file_call.succeeded.connect(self._file_succeeded)
        self._file_call.failed.connect(self._file_failed)
        self._file_call.finished.connect(self._file_finished)
        self._build_ui()
        self.retranslate()
        self._update_actions()
        context.write_lock.subscribe(self._update_actions)

    @property
    def busy(self) -> bool:
        return self._busy

    @property
    def close_blocked(self) -> bool:
        return self._busy or self._call.active

    @property
    def backup(self) -> Path | None:
        path = self.context.session.backup_path
        return path if isinstance(path, Path) else None

    # ------------------------------------------------------------------ build

    def _build_ui(self) -> None:
        # The page body scrolls instead of squashing its labels, cards and
        # the undo confirmation when the window is short.
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("done_scroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.content = QWidget(self.scroll)
        self.content.setObjectName("done_content")
        layout = QVBoxLayout(self.content)
        layout.setContentsMargins(52, 44, 52, 44)
        layout.setSpacing(12)

        self.title_label = QLabel(self)
        self.title_label.setProperty("role", "title")
        self.title_label.setWordWrap(True)

        self.body_label = QLabel(self)
        self.body_label.setProperty("role", "body")
        self.body_label.setWordWrap(True)

        self.count_label = QLabel(self)
        self.count_label.setObjectName("done_count_label")
        self.count_label.setProperty("role", "brand")
        self.count_label.setWordWrap(True)

        self.status_label = QLabel(self)
        self.status_label.setObjectName("done_status_label")
        self.status_label.setProperty("role", "success")
        self.status_label.setWordWrap(True)
        self.status_label.hide()

        self.ads_label = QLabel(self)
        self.ads_label.setObjectName("done_ads_label")
        self.ads_label.setProperty("role", "success")
        self.ads_label.setWordWrap(True)
        self.ads_label.hide()

        self.ads_caveat_label = QLabel(self)
        self.ads_caveat_label.setObjectName("done_ads_caveat")
        self.ads_caveat_label.setProperty("role", "muted")
        self.ads_caveat_label.setWordWrap(True)
        self.ads_caveat_label.hide()

        self.bench_card = QFrame(self)
        self.bench_card.setObjectName("BenchResults")
        bench_layout = QVBoxLayout(self.bench_card)
        bench_layout.setContentsMargins(16, 14, 16, 14)
        bench_layout.setSpacing(4)

        self.bench_title_label = QLabel(self.bench_card)
        self.bench_title_label.setObjectName("done_bench_title")
        self.bench_title_label.setProperty("role", "brand")
        self.bench_title_label.setWordWrap(True)

        self.bench_ram_label = QLabel(self.bench_card)
        self.bench_ram_label.setObjectName("done_bench_ram")
        self.bench_ram_label.setProperty("role", "body")
        self.bench_ram_label.setWordWrap(True)

        self.bench_packages_label = QLabel(self.bench_card)
        self.bench_packages_label.setObjectName("done_bench_packages")
        self.bench_packages_label.setProperty("role", "body")
        self.bench_packages_label.setWordWrap(True)

        self.bench_processes_label = QLabel(self.bench_card)
        self.bench_processes_label.setObjectName("done_bench_processes")
        self.bench_processes_label.setProperty("role", "body")
        self.bench_processes_label.setWordWrap(True)

        self.bench_dns_label = QLabel(self.bench_card)
        self.bench_dns_label.setObjectName("done_bench_dns")
        self.bench_dns_label.setProperty("role", "body")
        self.bench_dns_label.setWordWrap(True)

        self.bench_error_label = QLabel(self.bench_card)
        self.bench_error_label.setObjectName("done_bench_error")
        self.bench_error_label.setProperty("role", "error")
        self.bench_error_label.setWordWrap(True)

        self.bench_caveat_label = QLabel(self.bench_card)
        self.bench_caveat_label.setObjectName("done_bench_caveat")
        self.bench_caveat_label.setProperty("role", "muted")
        self.bench_caveat_label.setWordWrap(True)

        bench_layout.addWidget(self.bench_title_label)
        bench_layout.addWidget(self.bench_ram_label)
        bench_layout.addWidget(self.bench_packages_label)
        bench_layout.addWidget(self.bench_processes_label)
        bench_layout.addWidget(self.bench_dns_label)
        bench_layout.addWidget(self.bench_error_label)
        bench_layout.addWidget(self.bench_caveat_label)
        self.bench_card.hide()

        self.manual_card = QFrame(self)
        self.manual_card.setObjectName("ManualStepsCard")
        manual_layout = QVBoxLayout(self.manual_card)
        manual_layout.setContentsMargins(16, 14, 16, 14)
        manual_layout.setSpacing(6)
        self.manual_title_label = QLabel(self.manual_card)
        self.manual_title_label.setObjectName("done_manual_title")
        self.manual_title_label.setProperty("role", "brand")
        self.manual_title_label.setWordWrap(True)
        self.manual_list_label = QLabel(self.manual_card)
        self.manual_list_label.setObjectName("done_manual_list")
        self.manual_list_label.setProperty("role", "body")
        self.manual_list_label.setWordWrap(True)
        self.manual_list_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.manual_how_label = QLabel(self.manual_card)
        self.manual_how_label.setObjectName("done_manual_how")
        self.manual_how_label.setProperty("role", "muted")
        self.manual_how_label.setWordWrap(True)
        manual_layout.addWidget(self.manual_title_label)
        manual_layout.addWidget(self.manual_list_label)
        manual_layout.addWidget(self.manual_how_label)
        self.manual_card.hide()

        self.summary_warning_label = QLabel(self)
        self.summary_warning_label.setObjectName("done_summary_warning")
        self.summary_warning_label.setProperty("role", "error")
        self.summary_warning_label.setWordWrap(True)
        self.summary_warning_label.hide()

        self.error_label = QLabel(self)
        self.error_label.setObjectName("done_error_label")
        self.error_label.setProperty("role", "error")
        self.error_label.setWordWrap(True)
        self.error_label.hide()

        self.remaining_caption = QLabel(self)
        self.remaining_caption.setProperty("role", "muted")
        self.remaining_caption.setWordWrap(True)
        self.remaining_caption.hide()

        self.remaining_label = QLabel(self)
        self.remaining_label.setObjectName("done_remaining_label")
        self.remaining_label.setProperty("role", "error")
        self.remaining_label.setWordWrap(True)
        self.remaining_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.remaining_label.hide()

        self.verified_label = QLabel(self)
        self.verified_label.setProperty("role", "muted")
        self.verified_label.setWordWrap(True)

        self.backup_caption = QLabel(self)
        self.backup_caption.setProperty("role", "muted")

        self.backup_label = QLabel(self)
        self.backup_label.setObjectName("done_backup_label")
        self.backup_label.setProperty("role", "package-id")
        self.backup_label.setWordWrap(True)
        self.backup_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )

        self.undo_button = QPushButton(self)
        self.undo_button.setObjectName("done_undo_button")
        self.undo_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.undo_button.clicked.connect(self._start_preview)

        self.confirm_panel = QFrame(self)
        self.confirm_panel.setObjectName("UndoConfirm")
        confirm_layout = QVBoxLayout(self.confirm_panel)
        confirm_layout.setContentsMargins(16, 14, 16, 14)
        confirm_layout.setSpacing(8)

        self.confirm_title_label = QLabel(self.confirm_panel)
        self.confirm_title_label.setProperty("role", "brand")
        self.confirm_title_label.setWordWrap(True)

        self.confirm_body_label = QLabel(self.confirm_panel)
        self.confirm_body_label.setObjectName("done_confirm_body")
        self.confirm_body_label.setProperty("role", "body")
        self.confirm_body_label.setWordWrap(True)

        self.dry_run_caption = QLabel(self.confirm_panel)
        self.dry_run_caption.setProperty("role", "muted")

        self.dry_run_output = QLabel(self.confirm_panel)
        self.dry_run_output.setObjectName("done_dry_run_output")
        self.dry_run_output.setProperty("role", "body")
        self.dry_run_output.setWordWrap(True)
        self.dry_run_output.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )

        self.confirm_button = QPushButton(self.confirm_panel)
        self.confirm_button.setObjectName("done_confirm_button")
        self.confirm_button.setProperty("primary", True)
        self.confirm_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.confirm_button.clicked.connect(self._confirm_undo)

        self.cancel_button = QPushButton(self.confirm_panel)
        self.cancel_button.setObjectName("done_cancel_button")
        self.cancel_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_button.clicked.connect(self._cancel_undo)

        confirm_actions = QHBoxLayout()
        confirm_actions.setContentsMargins(0, 0, 0, 0)
        confirm_actions.addStretch(1)
        confirm_actions.addWidget(self.cancel_button)
        confirm_actions.addWidget(self.confirm_button)

        confirm_layout.addWidget(self.confirm_title_label)
        confirm_layout.addWidget(self.confirm_body_label)
        confirm_layout.addWidget(self.dry_run_caption)
        confirm_layout.addWidget(self.dry_run_output)
        confirm_layout.addLayout(confirm_actions)
        self.confirm_panel.hide()

        self.fallback_panel = QFrame(self)
        self.fallback_panel.setObjectName("UndoFallback")
        fallback_layout = QVBoxLayout(self.fallback_panel)
        fallback_layout.setContentsMargins(16, 14, 16, 14)
        fallback_layout.setSpacing(8)

        self.fallback_warning_label = QLabel(self.fallback_panel)
        self.fallback_warning_label.setObjectName("done_fallback_warning")
        self.fallback_warning_label.setProperty("role", "error")
        self.fallback_warning_label.setWordWrap(True)

        self.fallback_button = QPushButton(self.fallback_panel)
        self.fallback_button.setObjectName("done_fallback_button")
        self.fallback_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.fallback_button.clicked.connect(self._start_fallback)

        fallback_layout.addWidget(self.fallback_warning_label)
        fallback_layout.addWidget(self.fallback_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.fallback_panel.hide()

        self.guides_button = QPushButton(self)
        self.guides_button.setObjectName("done_guides_button")
        self.guides_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.guides_button.clicked.connect(lambda checked=False: self._go("guides"))

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.addWidget(self.guides_button)
        actions.addStretch(1)
        actions.addWidget(self.undo_button)

        self.bisect_button = QPushButton(self)
        self.bisect_button.setObjectName("done_bisect_button")
        self.bisect_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.bisect_button.clicked.connect(self._open_bisect)

        self.export_button = QPushButton(self)
        self.export_button.setObjectName("done_export_button")
        self.export_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.export_button.clicked.connect(self._export)

        self.import_button = QPushButton(self)
        self.import_button.setObjectName("done_import_button")
        self.import_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.import_button.clicked.connect(self._import)

        self.file_status_label = QLabel(self)
        self.file_status_label.setObjectName("done_file_status")
        self.file_status_label.setProperty("role", "muted")
        self.file_status_label.setWordWrap(True)
        self.file_status_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.file_status_label.hide()

        self.search_note_label = QLabel(self)
        self.search_note_label.setObjectName("done_search_note")
        self.search_note_label.setProperty("role", "warning")
        self.search_note_label.setWordWrap(True)
        self.search_note_label.hide()

        self.wait_label = QLabel(self)
        self.wait_label.setObjectName("done_wait_label")
        self.wait_label.setProperty("role", "warning")
        self.wait_label.setWordWrap(True)
        self.wait_label.hide()

        more = QHBoxLayout()
        more.setContentsMargins(0, 0, 0, 0)
        more.setSpacing(10)
        more.addWidget(self.bisect_button)
        more.addWidget(self.export_button)
        more.addWidget(self.import_button)
        more.addStretch(1)

        layout.addWidget(self.title_label)
        layout.addWidget(self.body_label)
        layout.addWidget(self.count_label)
        layout.addWidget(self.status_label)
        layout.addWidget(self.ads_label)
        layout.addWidget(self.ads_caveat_label)
        layout.addWidget(self.bench_card)
        layout.addWidget(self.manual_card)
        layout.addWidget(self.summary_warning_label)
        layout.addWidget(self.error_label)
        layout.addWidget(self.remaining_caption)
        layout.addWidget(self.remaining_label)
        layout.addWidget(self.verified_label)
        layout.addWidget(self.backup_caption)
        layout.addWidget(self.backup_label)
        layout.addWidget(self.confirm_panel)
        layout.addWidget(self.fallback_panel)
        layout.addWidget(self.search_note_label)
        layout.addWidget(self.wait_label)
        layout.addLayout(actions)
        layout.addLayout(more)
        layout.addWidget(self.file_status_label)
        layout.addStretch(1)
        self.scroll.setWidget(self.content)
        outer.addWidget(self.scroll)

    # ---------------------------------------------------------------- summary

    def show_summary(self, summary: ApplySummary) -> None:
        if not isinstance(summary, ApplySummary):
            raise TypeError("summary must be an ApplySummary")
        self.summary = summary
        self.next_page = None
        # A new summary is a new round: never undo with the last round's
        # backup.
        self._controller = self._injected_controller
        self._search_note = None
        self.search_note_label.hide()
        self._undo_done = False
        self._undo_status_key = "done.undone"
        self._clear_error()
        self.confirm_panel.hide()
        self.fallback_panel.hide()
        self._preview = None
        set_text(self.dry_run_output, "")
        self._render_summary()
        self._update_actions()

    def _render_summary(self) -> None:
        summary = self.summary
        if summary is None:
            return

        result = summary.result
        ads = summary.path == "ads"
        common = summary.path == "common"
        set_text(
            self.body_label,
            self.tr("done.body_manual_only" if summary.manual_only else "done.body")
        )
        if summary.manual_only:
            # Nothing was changed by the app: only the steps on the phone.
            self._render_manual(summary)
            self._render_backup()
            for widget in (
                self.count_label,
                self.verified_label,
                self.status_label,
                self.summary_warning_label,
                self.error_label,
                self.remaining_caption,
                self.remaining_label,
            ):
                widget.hide()
            self._hide_ads()
            self._hide_bench()
            return
        if ads:
            # Silenced counts only what the journal confirms for this run;
            # when the read-back failed it is "unconfirmed", never a zero.
            key = (
                "done.count_ads_unconfirmed"
                if result.silence_unconfirmed
                else "done.count_ads"
            )
            text = self.tr(
                key,
                disabled=len(summary.disabled),
                silenced=len(summary.silenced),
            )
            # Apps the phone already had off were not changed by this run.
            already = len(result.already_disabled) + len(result.already_silenced)
            if already:
                text += " " + self.tr("done.already_off", count=already)
            set_text(self.count_label, text)
        elif common:
            set_text(self.count_label, self._common_count_text(summary))
        else:
            set_text(
                self.count_label,
                self.tr("done.count", count=len(summary.applied))
            )
        self.count_label.show()
        self._render_manual(summary)
        self.verified_label.setText(self.tr("done.verified"))
        self.verified_label.setVisible(
            isinstance(result.verify, dict)
            and bool(result.verify.get("checks"))
        )
        self._render_backup()
        self._render_ads(result)
        self._render_bench(result)

        if self._undo_done:
            # The present-tense summary no longer describes the phone: undo
            # restored it. Keep only the outcome, never a stale count or a
            # "still disabled" list.
            self.count_label.hide()
            self.verified_label.hide()
            self.summary_warning_label.hide()
            self.status_label.setText(self.tr(self._undo_status_key))
            self.status_label.show()
            self.error_label.hide()
            self.remaining_caption.hide()
            self.remaining_label.hide()
            self._hide_ads()
            self._hide_bench()
            return

        failed = result.failed_batch is not None
        if result.completed:
            self.status_label.setText(self.tr("apply.complete"))
            self.status_label.show()
            self.summary_warning_label.hide()
            self.error_label.hide()
            if ads and result.silence_unconfirmed:
                self._render_remaining(result)
            else:
                self.remaining_caption.hide()
                self.remaining_label.hide()
        elif failed:
            self.status_label.hide()
            self.summary_warning_label.setText(
                self.tr("done.failed_ads" if ads else "done.failed")
            )
            self.summary_warning_label.show()
            self.error_label.hide()
            self._render_remaining(result)
        elif common and result.restart_status not in (None, "ok"):
            # The test restart failed: the round stopped, no batch ran after.
            key = f"apply.restart_reason.{result.restart_status}"
            if not self.context.translator.has(key):
                key = "apply.restart_reason.unknown"
            self.status_label.hide()
            stopped = (
                "apply.restart_final_stopped"
                if result.final_restart
                else "apply.restart_stopped"
            )
            self.summary_warning_label.setText(f"{self.tr(key)} {self.tr(stopped)}")
            self.summary_warning_label.show()
            self.error_label.hide()
            self._render_remaining(result)
        else:
            self.status_label.hide()
            self.summary_warning_label.setText(self.tr("apply.plan_changed"))
            self.summary_warning_label.show()
            self.error_label.hide()
            self._render_remaining(result)

        if summary.stopped and common:
            self.status_label.setText(self.tr("done.stopped_common"))
            self.status_label.show()
            self.summary_warning_label.hide()
            self.error_label.hide()
            if result.disabled_unknown:
                self._render_remaining(result)
            else:
                self.remaining_caption.hide()
                self.remaining_label.hide()
        elif summary.stopped:
            self.status_label.setText(
                self.tr("done.stopped", count=len(summary.applied))
            )
            self.status_label.show()
            self.summary_warning_label.hide()
            self.error_label.hide()
            if ads and (result.silence_unconfirmed or result.disabled_unknown):
                # A stop is not a clean state when the phone could not be
                # read back: keep the unknown lines in view.
                self._render_remaining(result)
            else:
                self.remaining_caption.hide()
                self.remaining_label.hide()

    def _common_count_text(self, summary: ApplySummary) -> str:
        """Only what the phone reports off now, never what was sent."""
        result = summary.result
        if result.disabled_unknown:
            text = self.tr("done.count_common_unconfirmed")
        else:
            text = self.tr("done.count_common", count=len(summary.disabled))
        if result.already_disabled:
            text = text.rstrip(".") + ". " + self.tr(
                "done.already_off_common", count=len(result.already_disabled)
            )
        return text

    def _render_remaining(self, result: ApplyResult) -> None:
        self.remaining_caption.setText(self.tr("done.remaining_caption"))
        self.remaining_caption.show()
        ads = self.summary is not None and self.summary.path == "ads"
        self.remaining_label.setText(
            remaining_text(
                self.tr, result, ads=ads, label=self.context.package_names.label
            )
        )
        self.remaining_label.show()

    def _render_manual(self, summary: ApplySummary) -> None:
        """List the steps the person did on the phone, apart from our changes."""
        if not summary.manual:
            self.manual_card.hide()
            return
        self.manual_title_label.setText(self.tr("done.manual_title"))
        lines: list[str] = []
        for package, name, status in summary.manual:
            if status == "opened":
                lines.append(self.tr("done.manual_opened", name=name, package=package))
            elif status == "failed":
                lines.append(self.tr("done.manual_failed", name=name, package=package))
            else:
                lines.append(self.tr("done.manual_pending", name=name, package=package))
        self.manual_list_label.setText("\n".join(lines))
        self.manual_how_label.setText(self.tr("done.manual_how"))
        for label in (
            self.manual_title_label,
            self.manual_list_label,
            self.manual_how_label,
        ):
            label.setAccessibleName(label.text())
        self.manual_card.show()

    def _render_backup(self) -> None:
        path = self.backup
        if path is None:
            self.backup_caption.hide()
            self.backup_label.clear()
            self.backup_label.hide()
            return
        self.backup_caption.setText(self.tr("done.backup_path"))
        self.backup_caption.show()
        self.backup_label.setText(str(path))
        self.backup_label.show()

    def _render_ads(self, result: ApplyResult) -> None:
        """Show the optional DNS outcome without ever hiding a package result."""
        if not result.ads_provider:
            self._hide_ads()
            return

        set_text(self.ads_caveat_label, self.tr("ads.caveat"))
        self.ads_caveat_label.show()

        error = result.ads_error
        if error == "set":
            text = self.tr("done.ads_set_failed")
            role = "error"
        elif error == "check":
            text = self.tr("done.ads_check_failed")
            role = "muted"
        elif error == "offline":
            text = self.tr("done.ads_offline")
            role = "muted"
        elif error == "unconfirmed":
            text = self.tr("done.ads_unconfirmed")
            role = "muted"
        elif isinstance(result.ads_check, dict) and (
            result.ads_check.get("online") is False
        ):
            text = self.tr("done.ads_offline")
            role = "muted"
        elif isinstance(result.ads_check, dict) and (
            result.ads_check.get("ad_blocked") is True
        ):
            text = self.tr("done.ads_blocked")
            role = "success"
        else:
            text = self.tr("done.ads_unconfirmed")
            role = "muted"

        set_text(self.ads_label, text)
        self._set_ads_role(role)
        self.ads_label.show()

    def _set_ads_role(self, role: str) -> None:
        if self.ads_label.property("role") == role:
            return
        self.ads_label.setProperty("role", role)
        self.ads_label.style().unpolish(self.ads_label)
        self.ads_label.style().polish(self.ads_label)
        self.ads_label.update()

    def _hide_ads(self) -> None:
        self.ads_label.hide()
        self.ads_caveat_label.hide()

    def _render_bench(self, result: ApplyResult) -> None:
        """Show local before/after values; never turn a failed measure into data."""
        if result.bench_error:
            self.bench_card.show()
            set_text(self.bench_title_label, self.tr("done.bench_title"))
            set_text(self.bench_error_label, self.tr("done.bench_failed"))
            self.bench_error_label.show()
            for label in (
                self.bench_ram_label,
                self.bench_packages_label,
                self.bench_processes_label,
                self.bench_dns_label,
                self.bench_caveat_label,
            ):
                label.hide()
            return

        before = _snapshot_data(result.bench_before)
        after = _snapshot_data(result.bench_after)
        if not before and not after:
            self._hide_bench()
            return

        unknown = self.tr("done.bench_unknown")

        def pair(key: str) -> str:
            old = _number_text(before.get(key)) or unknown
            new = _number_text(after.get(key)) or unknown
            return f"{old} → {new}"

        before_dns = _dns_text(before) or unknown
        after_dns = _dns_text(after) or unknown
        dns_value = (
            after_dns if before_dns == after_dns else f"{before_dns} → {after_dns}"
        )

        self.bench_card.show()
        set_text(self.bench_title_label, self.tr("done.bench_title"))
        set_text(
            self.bench_ram_label,
            self.tr("done.bench_ram", value=pair("ram_available_mb"))
        )
        set_text(self.bench_packages_label, 
            self.tr("done.bench_packages", value=pair("packages_enabled"))
        )
        set_text(self.bench_processes_label, 
            self.tr("done.bench_processes", value=pair("processes"))
        )
        set_text(
            self.bench_dns_label,
            self.tr("done.bench_dns", value=dns_value)
        )
        set_text(self.bench_caveat_label, self.tr("done.bench_caveat"))
        self.bench_error_label.hide()
        for label in (
            self.bench_ram_label,
            self.bench_packages_label,
            self.bench_processes_label,
            self.bench_dns_label,
            self.bench_caveat_label,
        ):
            label.show()

    def _hide_bench(self) -> None:
        self.bench_card.hide()
        for label in (
            self.bench_title_label,
            self.bench_ram_label,
            self.bench_packages_label,
            self.bench_processes_label,
            self.bench_dns_label,
            self.bench_error_label,
            self.bench_caveat_label,
        ):
            label.hide()

    # ------------------------------------------------------------------- undo

    def start_undo(self) -> None:
        """Begin Undo from elsewhere ("Algo falla"): the dry-run preview first;
        nothing is restored before the person confirms."""
        self._start_preview()

    def start_round(self) -> None:
        """A new round began (a loaded selection): forget the old controller."""
        if self._busy or self._call.active:
            return
        self._controller = self._injected_controller

    def _current_controller(self):
        if self._controller is None:
            self._controller = ApplyController(self._cli, backup=self.backup)
        return self._controller

    def _start_preview(self) -> None:
        if self._busy:
            return
        if self.phone_busy_elsewhere():
            self._update_actions()
            return
        if self.backup is None:
            self._show_error("done.undo_unavailable")
            return
        self._mode = "preview"
        self._set_busy(True)
        controller = self._current_controller()
        if not self._call.start(controller.preview_undo):
            self._set_busy(False)

    def _confirm_undo(self) -> None:
        if self._busy:
            return
        if self.phone_busy_elsewhere():
            self._update_actions()
            return
        self.confirm_panel.hide()
        self._mode = "undo"
        self._set_busy(True)
        controller = self._current_controller()
        if not self._call.start(controller.undo):
            self._set_busy(False)

    def _cancel_undo(self) -> None:
        self.confirm_panel.hide()
        self._preview = None
        set_text(self.dry_run_output, "")
        self._clear_error()

    def _start_fallback(self) -> None:
        if self._busy:
            return
        if self.phone_busy_elsewhere():
            self._update_actions()
            return
        self._mode = "fallback"
        self.confirm_panel.hide()
        self._set_busy(True)
        controller = self._current_controller()
        if not self._call.start(controller.restore_from_backup):
            self._set_busy(False)

    def _worker_succeeded(self, payload: object) -> None:
        mode = self._mode
        if mode == "preview":
            self._preview_succeeded(payload)
        elif mode == "undo":
            self._undo_succeeded(payload)
        elif mode == "fallback":
            self._fallback_succeeded(payload)

    def _preview_succeeded(self, payload: object) -> None:
        if not _result_ok(payload):
            self._show_error("done.dry_run_failed")
            self._show_fallback()
            return
        # The CLI's English lines are read, never shown: the summary is the
        # app's own words with app names (the id when no name is known).
        self._preview = parse_restore_preview(
            str(getattr(payload, "stdout", "") or "")
        )
        self._render_preview()
        self.dry_run_output.show()
        self.confirm_panel.show()
        self._clear_error()

    def preview_text(self, preview: RestorePreview) -> str:
        """The undo summary in the current language, one line per kind."""
        names = self.context.package_names

        def listed(packages: tuple[str, ...]) -> str:
            return ", ".join(names.name_for(package) or package for package in packages)

        lines = []
        if preview.enable:
            lines.append(self.tr("done.undo_will_enable", names=listed(preview.enable)))
        if preview.unsilence:
            lines.append(
                self.tr("done.undo_will_unsilence", names=listed(preview.unsilence))
            )
        return "\n".join(lines) or self.tr("done.undo_dry_run_empty")

    def _render_preview(self) -> None:
        if self._preview is None:
            return
        set_text(self.dry_run_output, self.preview_text(self._preview))

    def _undo_succeeded(self, payload: object) -> None:
        if not isinstance(payload, UndoResult):
            self._show_error("done.undo_failed")
            self._show_fallback()
            return
        if payload.restored:
            self._undo_done = True
            self._undo_status_key = "done.undone"
            self._render_summary()
            self.confirm_panel.hide()
            self.fallback_panel.hide()
            self.undo_button.hide()
            return
        self._show_error("done.undo_failed")
        if payload.fallback_backup is not None or self.backup is not None:
            self._show_fallback()

    def _fallback_succeeded(self, payload: object) -> None:
        if isinstance(payload, UndoResult) and payload.restored:
            self._undo_done = True
            self._undo_status_key = "done.restored"
            self._render_summary()
            self.fallback_panel.hide()
            self.undo_button.hide()
            return
        self._show_error("done.restore_failed")
        self.fallback_panel.show()

    def _worker_failed(self, error: object) -> None:
        logging.getLogger(LOGGER_NAME).warning(
            "undo worker failed: %s", type(error).__name__
        )
        if self._mode == "fallback":
            self._show_error("done.restore_failed")
            self.fallback_panel.show()
        elif self._mode == "preview":
            self._show_error("done.dry_run_failed")
            self._show_fallback()
        else:
            self._show_error("done.undo_failed")
            self._show_fallback()

    def _worker_finished(self) -> None:
        self._set_busy(False)

    # ------------------------------------------------------ after a search

    def after_search(self, outcome: str, name: str = "") -> None:
        """Keep the summary true after the "Algo no funciona" wizard wrote.

        ``restored``: the wizard's "Deshacer todo" put every change back, so
        the page shows the undone state (no stale count, no undo button).
        ``found``: one app stays on now; the page says which.
        """
        if outcome == "restored":
            self._search_note = None
            self.search_note_label.hide()
            if self.summary is None:
                return
            self._undo_done = True
            self._undo_status_key = "done.restored_by_search"
            self.confirm_panel.hide()
            self.fallback_panel.hide()
            self._render_summary()
            self._update_actions()
        elif outcome == "found":
            self._search_note = name
            self._render_search_note()

    def _render_search_note(self) -> None:
        if not self._search_note:
            self.search_note_label.hide()
            return
        set_text(
            self.search_note_label,
            self.tr("done.found_by_search", name=self._search_note)
        )
        self.search_note_label.setAccessibleName(self.search_note_label.text())
        self.search_note_label.show()

    # --------------------------------------------------------- selection files

    def _open_bisect(self, checked: bool = False) -> None:
        if self._busy or self.phone_busy_elsewhere():
            self._update_actions()
            return
        self._go("bisect")

    def _export(self, checked: bool = False) -> None:
        if self._file_call.active or self._file_busy:
            return
        path, _filter = QFileDialog.getSaveFileName(
            self,
            self.tr("done.export_title"),
            str(Path.home() / "cleanyourphone-seleccion.json"),
            self.tr("done.file_filter"),
        )
        if not path:
            return
        cli = self._cli
        self._start_file("export", path, lambda: cli.export(path))

    def _import(self, checked: bool = False) -> None:
        # Never start a new round while this page's undo is running.
        if self._file_call.active or self._file_busy or self._busy:
            return
        path, _filter = QFileDialog.getOpenFileName(
            self,
            self.tr("done.import_title"),
            str(Path.home()),
            self.tr("done.file_filter"),
        )
        if not path:
            return
        cli = self._cli

        def call() -> tuple[ImportPlan, frozenset[str] | None]:
            plan = cli.import_plan(path)
            try:  # read-only: which rows are already off on this phone
                disabled: frozenset[str] | None = frozenset(cli.list_disabled())
            except Exception as error:  # noqa: BLE001 - unknown, mark nothing
                logging.getLogger(LOGGER_NAME).warning(
                    "disabled list for import failed: %s", type(error).__name__
                )
                disabled = None
            return plan, disabled

        self._start_file("import", path, call)

    def _start_file(self, mode: str, path: str, call) -> None:
        self._file_mode = mode
        self._file_path = path
        self._set_file_status(None)
        self._set_file_busy(True)
        if not self._file_call.start(call):
            self._set_file_busy(False)

    def _file_succeeded(self, result: object) -> None:
        if self._file_mode == "export":
            self._set_file_status(
                "done.export_saved" if _result_ok(result) else "done.export_failed"
            )
            return
        if (
            isinstance(result, tuple)
            and len(result) == 2
            and isinstance(result[0], ImportPlan)
        ):
            self._set_file_status(None)
            self.import_loaded.emit(result[0], result[1])
            return
        self._set_file_status("done.import_failed")

    def _file_failed(self, error: object) -> None:
        logging.getLogger(LOGGER_NAME).warning(
            "selection %s failed: %s", self._file_mode, type(error).__name__
        )
        self._set_file_status(
            "done.export_failed" if self._file_mode == "export" else "done.import_failed"
        )

    def _file_finished(self) -> None:
        self._set_file_busy(False)

    def _set_file_busy(self, busy: bool) -> None:
        self._file_busy = busy
        self._update_actions()

    def _set_file_status(self, key: str | None) -> None:
        self._file_key = key
        if key is None:
            set_text(self.file_status_label, "")
            self.file_status_label.hide()
            return
        role = "error" if key.endswith("_failed") else "success"
        if self.file_status_label.property("role") != role:
            self.file_status_label.setProperty("role", role)
            self.file_status_label.style().unpolish(self.file_status_label)
            self.file_status_label.style().polish(self.file_status_label)
        set_text(self.file_status_label, self.tr(key, path=self._file_path))
        self.file_status_label.setAccessibleName(self.file_status_label.text())
        self.file_status_label.show()

    # ------------------------------------------------------------------ state

    def _show_fallback(self) -> None:
        self.fallback_warning_label.setText(self.tr("done.fallback_warning"))
        set_text(self.fallback_button, self.tr("done.restore_from_backup"))
        self.fallback_panel.show()

    def _show_error(self, key: str) -> None:
        self._error_key = key
        self.error_label.setText(self.tr(key))
        self.error_label.show()

    def _clear_error(self) -> None:
        self._error_key = None
        self.error_label.clear()
        self.error_label.hide()

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        # Undo, its preview and the backup fallback hold the phone-write lock.
        if busy:
            self.context.write_lock.acquire(self)
        else:
            self.context.write_lock.release(self)
        elsewhere = self.phone_busy_elsewhere()
        self.confirm_button.setEnabled(not busy and not elsewhere)
        self.cancel_button.setEnabled(not busy)
        self.fallback_button.setEnabled(not busy and not elsewhere)
        if busy:
            self._clear_error()
            self.status_label.hide()
            self.undo_button.setEnabled(False)
        self._update_actions()

    def _update_actions(self) -> None:
        available = (
            self.summary is not None
            and not self.summary.manual_only
            and self.backup is not None
            and not self._undo_done
        )
        elsewhere = self.phone_busy_elsewhere()
        self.undo_button.setVisible(available)
        self.undo_button.setEnabled(available and not self._busy and not elsewhere)
        self.confirm_button.setEnabled(not self._busy and not elsewhere)
        self.fallback_button.setEnabled(not self._busy and not elsewhere)
        # Guides, the search and selection files need CLI 0.5.0 or newer.
        wave_a = self.context.wave_a
        for button in (
            self.guides_button,
            self.bisect_button,
            self.export_button,
            self.import_button,
        ):
            button.setVisible(wave_a)
        file_busy = self._file_busy or self._file_call.active
        # While this page's own undo, preview or fallback runs, neither the
        # search nor a new round from a loaded selection may start.
        self.bisect_button.setEnabled(
            not elsewhere and not file_busy and not self._busy
        )
        self.export_button.setEnabled(not file_busy)
        self.import_button.setEnabled(not file_busy and not self._busy)
        set_text(self.wait_label, self.tr("common.wait_phone"))
        self.wait_label.setAccessibleName(self.wait_label.text())
        self.wait_label.setVisible(elsewhere)

    # ----------------------------------------------------------------- reset

    def shutdown(self) -> None:
        self._call.shutdown(5000)
        self._file_call.shutdown(5000)

    def reset(self) -> None:
        self._call.shutdown(5000)
        self.context.write_lock.release(self)
        self._file_call.shutdown(5000)
        self._set_file_status(None)
        self._set_file_busy(False)
        self._search_note = None
        self.search_note_label.hide()
        self._busy = False
        self._mode = ""
        self._undo_done = False
        self._undo_status_key = "done.undone"
        self._controller = self._injected_controller
        self.summary = None
        self.next_page = None
        self._clear_error()
        self.confirm_panel.hide()
        self.fallback_panel.hide()
        self._preview = None
        set_text(self.dry_run_output, "")
        self.remaining_caption.hide()
        self.remaining_label.hide()
        self.status_label.hide()
        self.summary_warning_label.hide()
        self._hide_ads()
        self._hide_bench()
        self.manual_card.hide()
        set_text(self.body_label, self.tr("done.body"))
        self.verified_label.hide()
        self.backup_caption.hide()
        self.backup_label.clear()
        self.backup_label.hide()
        set_text(self.count_label, "")
        self.undo_button.hide()

    # ------------------------------------------------------------ translation

    def retranslate(self) -> None:
        self.title_label.setText(self.tr("done.title"))
        self.body_label.setText(self.tr("done.body"))
        self.undo_button.setText(self.tr("done.undo_all"))
        self.guides_button.setText(self.tr("done.guides_button"))
        self.guides_button.setAccessibleName(self.guides_button.text())
        self.bisect_button.setText(self.tr("done.bisect_button"))
        self.export_button.setText(self.tr("done.export_button"))
        self.import_button.setText(self.tr("done.import_button"))
        for button in (self.bisect_button, self.export_button, self.import_button):
            button.setAccessibleName(button.text())
        if self._file_key is not None:
            self._set_file_status(self._file_key)
        self._render_search_note()
        self.confirm_title_label.setText(self.tr("done.undo_title"))
        self.confirm_body_label.setText(self.tr("done.undo_body"))
        self.dry_run_caption.setText(self.tr("done.undo_dry_run"))
        self._render_preview()
        self.confirm_button.setText(self.tr("done.undo_confirm"))
        self.cancel_button.setText(self.tr("common.cancel"))
        self.fallback_warning_label.setText(self.tr("done.fallback_warning"))
        self.fallback_button.setText(self.tr("done.restore_from_backup"))
        self.remaining_caption.setText(self.tr("done.remaining_caption"))
        self.bench_title_label.setText(self.tr("done.bench_title"))
        self.bench_error_label.setText(self.tr("done.bench_failed"))
        self.bench_caveat_label.setText(self.tr("done.bench_caveat"))
        if self._error_key is not None:
            self.error_label.setText(self.tr(self._error_key))
        if self.summary is not None:
            self._render_summary()

        self.title_label.setAccessibleName(self.title_label.text())
        self.body_label.setAccessibleName(self.body_label.text())
        self.count_label.setAccessibleName(self.count_label.text())
        self.ads_label.setAccessibleName(self.ads_label.text())
        self.ads_caveat_label.setAccessibleName(self.ads_caveat_label.text())
        self.bench_title_label.setAccessibleName(self.bench_title_label.text())
        self.bench_ram_label.setAccessibleName(self.bench_ram_label.text())
        self.bench_packages_label.setAccessibleName(
            self.bench_packages_label.text()
        )
        self.bench_processes_label.setAccessibleName(
            self.bench_processes_label.text()
        )
        self.bench_dns_label.setAccessibleName(self.bench_dns_label.text())
        self.bench_error_label.setAccessibleName(
            self.bench_error_label.text()
        )
        self.bench_caveat_label.setAccessibleName(
            self.bench_caveat_label.text()
        )
        self.undo_button.setAccessibleName(self.undo_button.text())
        self.confirm_button.setAccessibleName(self.confirm_button.text())
        self.cancel_button.setAccessibleName(self.cancel_button.text())
        self.fallback_button.setAccessibleName(self.fallback_button.text())


__all__ = ["DonePage"]
