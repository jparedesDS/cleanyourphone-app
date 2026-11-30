"""Review the ad and spam apps found on this phone before any write.

This is the ads path ("only ads and spam"): it works on any supported phone,
with or without a device profile. The rows come from the CLI's ``ads`` command,
which already drops rows with an action this app does not know. ``disable``
rows start ticked; ``silence`` rows start ticked with a "Silence" label when the
phone can be silenced from the computer (Android 13+).

On Android 8-12 (``silence_supported`` false) a silence row is a step the
person does on the phone: it is shown unticked and cannot be ticked, with an
"Open on the phone" button that opens that app's notification screen through
``ads open --notifications``. Those rows are never sent to the CLI and never
counted as undoable changes; Done lists the ones the person opened (or could
not open) under "Steps you did on the phone".

A phone where every row is such a manual step has nothing for the app to
change: the page says so and offers Finish, which shows Done without applying.

The page records the selection with ``set_ads_selection`` and leaves the
session in ``REVIEW``; Apply owns the ``start_apply()`` transition.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from cleanyourphone_app.domain.apply import ApplyResult, ApplySummary
from cleanyourphone_app.domain.models import AdsData, AdsRow
from cleanyourphone_app.domain.session import SessionError
from cleanyourphone_app.services.logging import LOGGER_NAME
from cleanyourphone_app.ui.a11y import set_text
from cleanyourphone_app.ui.pages.base import Page
from cleanyourphone_app.ui.workers import BackgroundCall

if TYPE_CHECKING:
    from cleanyourphone_app.services.cli import CliClient
    from cleanyourphone_app.ui.app import AppContext

_TARGET_HEIGHT = 40


def _clear_layout(layout: QLayout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.setParent(None)
            widget.deleteLater()


def _result_ok(result: object) -> bool:
    return bool(getattr(result, "ok", False))


class AdsRowWidget(QFrame):
    """One ads row: name, what it is, what stops working and the action."""

    toggled = Signal(str, bool)
    open_requested = Signal(str)

    def __init__(
        self,
        row: AdsRow,
        *,
        manual: bool,
        checked: bool,
        tr: Callable[..., str],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.row = row
        self.manual = manual
        self._tr = tr
        self._open_key: str | None = None
        self._open_kwargs: dict[str, object] = {}

        self.setObjectName("PackageRow")
        self.setProperty("selectable", not manual)
        self.setFrameShape(QFrame.Shape.NoFrame)

        outer = QHBoxLayout(self)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(12)

        body = QVBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(4)

        heading = QHBoxLayout()
        heading.setContentsMargins(0, 0, 0, 0)
        heading.setSpacing(10)

        self.checkbox = QCheckBox(self)
        self.checkbox.setObjectName("ads_row_checkbox")
        self.checkbox.setProperty("role", "brand")
        self.checkbox.setMinimumHeight(_TARGET_HEIGHT)
        # A manual step is done on the phone, never by the app: it can never be
        # ticked, so it can never reach the CLI.
        self.checkbox.setChecked(checked and not manual)
        self.checkbox.setEnabled(not manual)
        if not manual:
            self.checkbox.setCursor(Qt.CursorShape.PointingHandCursor)
        self.checkbox.toggled.connect(self._checkbox_toggled)

        self.action_label = QLabel(self)
        self.action_label.setObjectName("ads_row_action")
        self.action_label.setProperty("role", "muted")
        self.action_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )

        heading.addWidget(self.checkbox, 1)
        heading.addWidget(self.action_label, 0)
        body.addLayout(heading)

        self.what_label = QLabel(self)
        self.what_label.setObjectName("ads_row_what")
        self.what_label.setProperty("role", "body")
        self.what_label.setWordWrap(True)

        self.breaks_label = QLabel(self)
        self.breaks_label.setObjectName("ads_row_breaks")
        self.breaks_label.setProperty("role", "body")
        self.breaks_label.setWordWrap(True)

        self.package_label = QLabel(self)
        self.package_label.setObjectName("ads_row_id")
        self.package_label.setProperty("role", "package-id")
        self.package_label.setWordWrap(True)
        self.package_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )

        body.addWidget(self.what_label)
        body.addWidget(self.breaks_label)
        body.addWidget(self.package_label)

        self.open_button: QPushButton | None = None
        self.open_status_label: QLabel | None = None
        if manual:
            open_row = QHBoxLayout()
            open_row.setContentsMargins(0, 4, 0, 0)
            open_row.setSpacing(10)
            self.open_button = QPushButton(self)
            self.open_button.setObjectName("ads_row_open_button")
            self.open_button.setMinimumHeight(_TARGET_HEIGHT)
            self.open_button.setCursor(Qt.CursorShape.PointingHandCursor)
            self.open_button.setAutoDefault(False)
            self.open_button.clicked.connect(
                lambda checked=False: self.open_requested.emit(self.row.package)
            )
            self.open_status_label = QLabel(self)
            self.open_status_label.setObjectName("ads_row_open_status")
            self.open_status_label.setProperty("role", "muted")
            self.open_status_label.setWordWrap(True)
            self.open_status_label.hide()
            open_row.addWidget(self.open_button)
            open_row.addWidget(self.open_status_label, 1)
            body.addLayout(open_row)

        outer.addLayout(body, 1)
        self.retranslate()

    @property
    def package(self) -> str:
        return self.row.package

    @property
    def checked(self) -> bool:
        return not self.manual and self.checkbox.isChecked()

    def _checkbox_toggled(self, checked: bool) -> None:
        self.toggled.emit(self.row.package, checked and not self.manual)

    def set_open_status(self, key: str | None, **kwargs: object) -> None:
        if self.open_status_label is None:
            return
        self._open_key = key
        self._open_kwargs = kwargs
        if key is None:
            self.open_status_label.clear()
            self.open_status_label.hide()
            return
        self.open_status_label.setProperty(
            "role", "error" if key == "ads_review.open_failed" else "muted"
        )
        self.open_status_label.style().unpolish(self.open_status_label)
        self.open_status_label.style().polish(self.open_status_label)
        self.open_status_label.setText(self._tr(key, **kwargs))
        self.open_status_label.show()

    def set_open_busy(self, busy: bool) -> None:
        if self.open_button is not None:
            self.open_button.setEnabled(not busy)

    def action_key(self) -> str:
        if self.manual:
            return "ads_review.action_manual"
        if self.row.action == "silence":
            return "ads_review.action_silence"
        return "ads_review.action_disable"

    def retranslate(self) -> None:
        tr = self._tr
        self.checkbox.setText(self.row.name)
        self.checkbox.setAccessibleName(
            f"{self.row.name}: {tr(self.action_key())}"
        )
        self.action_label.setText(tr(self.action_key()))
        self.action_label.setAccessibleName(self.action_label.text())
        what = self.row.what.strip()
        breaks = self.row.breaks.strip()
        self.what_label.setText(tr("ads_review.what", text=what) if what else "")
        self.what_label.setVisible(bool(what))
        self.breaks_label.setText(
            tr("ads_review.breaks", text=breaks) if breaks else ""
        )
        self.breaks_label.setVisible(bool(breaks))
        self.what_label.setAccessibleName(self.what_label.text())
        self.breaks_label.setAccessibleName(self.breaks_label.text())
        self.package_label.setText(self.row.package)
        if self.open_button is not None:
            self.open_button.setText(tr("ads_review.open"))
            self.open_button.setAccessibleName(
                f"{tr('ads_review.open')}: {self.row.name}"
            )
        if self._open_key is not None:
            self.set_open_status(self._open_key, **self._open_kwargs)


class AdsReviewPage(Page):
    """A checklist of the ad and spam apps found on this phone."""

    # Emitted with a non-applying ApplySummary when a manual-only phone
    # finishes; the window shows it on Done.
    finished_manual = Signal(object)

    def __init__(
        self,
        context: AppContext,
        cli: CliClient | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(context, parent)
        self._cli = cli if cli is not None else context.cli
        self._busy = False
        self._has_run = False
        self._error_key: str | None = None
        self._opening: str | None = None
        self._opened: list[str] = []
        self._open_status: dict[str, str] = {}
        self.ads: AdsData | None = None
        self.row_widgets: dict[str, AdsRowWidget] = {}
        self._call = BackgroundCall(self)
        self._call.succeeded.connect(self._ads_succeeded)
        self._call.failed.connect(self._ads_failed)
        self._call.finished.connect(self._ads_finished)
        self._open_call = BackgroundCall(self)
        self._open_call.succeeded.connect(self._open_succeeded)
        self._open_call.failed.connect(self._open_failed)
        self._open_call.finished.connect(self._open_finished)
        self._build_ui()
        self.retranslate()

    # ------------------------------------------------------------------ state

    @property
    def busy(self) -> bool:
        return self._busy

    @property
    def silence_supported(self) -> bool:
        return bool(self.ads is not None and self.ads.silence_supported)

    def selected_changes(self) -> tuple[tuple[str, str], ...]:
        """The ticked rows as ``(package, action)``, in display order."""
        return tuple(
            (widget.package, widget.row.action)
            for widget in self.row_widgets.values()
            if widget.checked and not widget.manual
        )

    @property
    def selected_count(self) -> int:
        return len(self.selected_changes())

    def manual_rows(self) -> tuple[AdsRowWidget, ...]:
        return tuple(w for w in self.row_widgets.values() if w.manual)

    @property
    def manual_only(self) -> bool:
        """Every row is a step on the phone: nothing for the app to change."""
        return (
            self.ads is not None
            and bool(self.row_widgets)
            and all(w.manual for w in self.row_widgets.values())
        )

    def opened_manual_steps(self) -> tuple[tuple[str, str, str], ...]:
        """``(package, name, status)`` for the manual steps the person tried.

        ``status`` is ``opened`` or ``failed`` (the screen could not be opened;
        Done gives the path to do it by hand). Untouched rows are left out.
        """
        names = {w.package: w.row.name for w in self.manual_rows()}
        return tuple(
            (pkg, names[pkg], self._open_status[pkg])
            for pkg in self._opened
            if pkg in names and pkg in self._open_status
        )

    def all_manual_steps(self) -> tuple[tuple[str, str, str], ...]:
        """Every manual row, untouched ones as ``pending``, in display order."""
        return tuple(
            (w.package, w.row.name, self._open_status.get(w.package, "pending"))
            for w in self.manual_rows()
        )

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

        self.unsure_label = QLabel(self)
        self.unsure_label.setObjectName("ads_review_unsure")
        self.unsure_label.setProperty("role", "brand")
        self.unsure_label.setWordWrap(True)

        self.manual_note_label = QLabel(self)
        self.manual_note_label.setObjectName("ads_review_manual_note")
        self.manual_note_label.setProperty("role", "warning")
        self.manual_note_label.setWordWrap(True)
        self.manual_note_label.hide()

        self.busy_label = QLabel(self)
        self.busy_label.setProperty("role", "muted")
        self.busy_label.setWordWrap(True)
        self.busy_label.hide()

        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("ads_review_scroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        content = QWidget(self.scroll)
        content.setObjectName("ads_review_content")
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 8, 0)
        content_layout.setSpacing(8)
        self.rows_layout = QVBoxLayout()
        self.rows_layout.setContentsMargins(0, 0, 0, 0)
        self.rows_layout.setSpacing(8)
        content_layout.addLayout(self.rows_layout)
        content_layout.addStretch(1)
        self.scroll.setWidget(content)

        self.empty_label = QLabel(self)
        self.empty_label.setObjectName("ads_review_empty")
        self.empty_label.setProperty("role", "muted")
        self.empty_label.setWordWrap(True)
        self.empty_label.hide()

        self.nothing_selected_label = QLabel(self)
        self.nothing_selected_label.setProperty("role", "muted")
        self.nothing_selected_label.setWordWrap(True)
        self.nothing_selected_label.hide()

        self.error_label = QLabel(self)
        self.error_label.setObjectName("ads_review_error")
        self.error_label.setProperty("role", "error")
        self.error_label.setWordWrap(True)
        self.error_label.hide()

        self.retry_button = QPushButton(self)
        self.retry_button.setObjectName("ads_review_retry_button")
        self.retry_button.setMinimumHeight(_TARGET_HEIGHT)
        self.retry_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.retry_button.clicked.connect(lambda checked=False: self.run())
        self.retry_button.hide()

        self.apply_button = QPushButton(self)
        self.apply_button.setObjectName("ads_review_apply_button")
        self.apply_button.setProperty("primary", True)
        self.apply_button.setMinimumHeight(_TARGET_HEIGHT)
        self.apply_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.apply_button.clicked.connect(self._continue_to_apply)
        self.primary_button = self.apply_button

        self.manual_only_label = QLabel(self)
        self.manual_only_label.setObjectName("ads_review_manual_only")
        self.manual_only_label.setProperty("role", "brand")
        self.manual_only_label.setWordWrap(True)
        self.manual_only_label.hide()

        self.finish_button = QPushButton(self)
        self.finish_button.setObjectName("ads_review_finish_button")
        self.finish_button.setProperty("primary", True)
        self.finish_button.setMinimumHeight(_TARGET_HEIGHT)
        self.finish_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.finish_button.clicked.connect(self._finish_manual_only)
        self.finish_button.hide()

        self.guides_button = QPushButton(self)
        self.guides_button.setObjectName("ads_review_guides_button")
        self.guides_button.setFlat(True)
        self.guides_button.setMinimumHeight(_TARGET_HEIGHT)
        self.guides_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.guides_button.clicked.connect(lambda checked=False: self._go("guides"))

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(10)
        actions.addWidget(self.retry_button)
        actions.addWidget(self.guides_button)
        actions.addStretch(1)
        actions.addWidget(self.apply_button)
        actions.addWidget(self.finish_button)

        layout.addWidget(self.title_label)
        layout.addWidget(self.body_label)
        layout.addWidget(self.unsure_label)
        layout.addWidget(self.manual_note_label)
        layout.addWidget(self.busy_label)
        layout.addWidget(self.scroll, 1)
        layout.addWidget(self.empty_label)
        layout.addWidget(self.nothing_selected_label)
        layout.addWidget(self.manual_only_label)
        layout.addWidget(self.error_label)
        layout.addLayout(actions)

        self._update_selection_state()

    # ---------------------------------------------------------------- actions

    def run(self) -> None:
        """Read the ads list from the CLI on the worker thread."""
        if self._busy or self._call.active:
            return
        self._has_run = True
        lang = "es" if self.context.translator.language == "es" else "en"
        cli = self._cli
        self._set_busy(True)
        if not self._call.start(lambda: cli.ads(lang)):
            self._set_busy(False)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._has_run:
            self.run()

    def shutdown(self) -> None:
        self._call.shutdown(5000)
        self._open_call.shutdown(5000)

    def reset(self) -> None:
        self._call.shutdown(5000)
        self._open_call.shutdown(5000)
        self._busy = False
        self._has_run = False
        self._opening = None
        self._opened = []
        self._open_status = {}
        self.ads = None
        self.next_page = None
        self._clear_rows()
        self._clear_error()
        self.busy_label.hide()
        self.empty_label.hide()
        self.manual_note_label.hide()
        self._update_selection_state()

    def _continue_to_apply(self, checked: bool = False) -> None:
        # Wait for an in-flight "Open on the phone" so its step is recorded.
        if self._busy or self.ads is None or self._open_call.active:
            return
        changes = self.selected_changes()
        if not changes:
            self._update_selection_state()
            return
        try:
            self.context.session.set_ads_selection(
                changes, manual=self.opened_manual_steps()
            )
        except (SessionError, ValueError, TypeError):
            # Nothing has been sent to the phone yet.
            self._show_error("ads_review.not_ready", retry=False)
            return
        self._clear_error()
        # ApplyPage owns the REVIEW -> APPLYING transition.
        self._go("apply")

    def _finish_manual_only(self, checked: bool = False) -> None:
        """Nothing to apply: record the steps and show Done without writing."""
        if self._busy or not self.manual_only or self._open_call.active:
            return
        steps = self.all_manual_steps()
        try:
            self.context.session.set_ads_selection((), manual=steps, allow_empty=True)
        except (SessionError, ValueError, TypeError):
            self._show_error("ads_review.not_ready", retry=False)
            return
        self._clear_error()
        summary = ApplySummary(
            result=ApplyResult(completed=True),
            applied=(),
            selected=(),
            path="ads",
            manual=steps,
            manual_only=True,
        )
        self.finished_manual.emit(summary)
        self._go("done")

    def _open_on_phone(self, package: str) -> None:
        widget = self.row_widgets.get(package)
        if widget is None or not widget.manual or self._open_call.active:
            return
        self._opening = package
        widget.set_open_busy(True)
        widget.set_open_status("ads_review.opening")
        cli = self._cli
        if not self._open_call.start(
            lambda: cli.ads_open(package, notifications=True)
        ):
            self._opening = None
            widget.set_open_busy(False)
            widget.set_open_status(None)
        # Apply and Finish wait while the open is in flight.
        self._update_selection_state()

    # --------------------------------------------------------------- workers

    def _ads_succeeded(self, result: object) -> None:
        if not isinstance(result, AdsData):
            self._show_error("ads_review.load_failed")
            return
        self.ads = result
        self.context.package_names.remember_ads(result)
        self._rebuild_rows()
        self._clear_error()
        self._update_selection_state()

    def _ads_failed(self, error: object) -> None:
        logging.getLogger(LOGGER_NAME).warning(
            "ads list failed: %s", type(error).__name__
        )
        self._show_error("ads_review.load_failed")

    def _ads_finished(self) -> None:
        self._set_busy(False)

    def _open_succeeded(self, result: object) -> None:
        package = self._opening
        widget = self.row_widgets.get(package or "")
        if widget is None:
            return
        if package not in self._opened:
            self._opened.append(package)
        if _result_ok(result):
            self._open_status[package] = "opened"
            widget.set_open_status("ads_review.opened")
        else:
            # A failed open is listed on Done with the path to do it by hand,
            # unless the person later opens it successfully.
            if self._open_status.get(package) != "opened":
                self._open_status[package] = "failed"
            widget.set_open_status("ads_review.open_failed", name=widget.row.name)

    def _open_failed(self, error: object) -> None:
        logging.getLogger(LOGGER_NAME).warning(
            "ads open failed: %s", type(error).__name__
        )
        package = self._opening or ""
        widget = self.row_widgets.get(package)
        if widget is not None:
            if package not in self._opened:
                self._opened.append(package)
            if self._open_status.get(package) != "opened":
                self._open_status[package] = "failed"
            widget.set_open_status("ads_review.open_failed", name=widget.row.name)

    def _open_finished(self) -> None:
        widget = self.row_widgets.get(self._opening or "")
        if widget is not None:
            widget.set_open_busy(False)
        self._opening = None
        self._update_selection_state()

    # ----------------------------------------------------------------- rows

    def _rebuild_rows(self) -> None:
        self._clear_rows()
        ads = self.ads
        if ads is None:
            return
        for row in ads.rows:
            if row.action not in ("disable", "silence"):
                continue  # never offer an action this app does not know
            if row.package in self.row_widgets:
                continue
            manual = row.action == "silence" and not ads.silence_supported
            widget = AdsRowWidget(
                row,
                manual=manual,
                checked=not manual,
                tr=self.tr,
                parent=self,
            )
            widget.toggled.connect(self._row_toggled)
            widget.open_requested.connect(self._open_on_phone)
            self.rows_layout.addWidget(widget)
            self.row_widgets[row.package] = widget
        self.manual_note_label.setVisible(bool(self.manual_rows()))
        self.empty_label.setVisible(not self.row_widgets)
        self.scroll.setVisible(bool(self.row_widgets))

    def _clear_rows(self) -> None:
        self.row_widgets.clear()
        _clear_layout(self.rows_layout)

    def _row_toggled(self, package: str, checked: bool) -> None:
        self._update_selection_state()

    # ---------------------------------------------------------------- state

    def _update_selection_state(self) -> None:
        count = self.selected_count
        key = "ads_review.apply_one" if count == 1 else "ads_review.apply_n"
        set_text(self.apply_button, self.tr(key, count=count))
        self.apply_button.setAccessibleName(self.apply_button.text())
        opening = self._open_call.active
        manual_only = self.manual_only and not self._busy
        # One primary action: Apply, or Finish when nothing can be applied.
        self.apply_button.setVisible(not manual_only)
        self.finish_button.setVisible(manual_only)
        self.manual_only_label.setVisible(manual_only)
        self.apply_button.setEnabled(
            self.ads is not None and count > 0 and not self._busy and not opening
        )
        self.finish_button.setEnabled(manual_only and not opening)
        self.nothing_selected_label.setVisible(
            self.ads is not None
            and bool(self.row_widgets)
            and not manual_only
            and count == 0
            and not self._busy
        )

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        if busy:
            self._clear_error()
            self.busy_label.show()
        else:
            self.busy_label.hide()
        self.retry_button.setEnabled(not busy)
        self._update_selection_state()

    def _show_error(self, key: str, *, retry: bool = True) -> None:
        self._error_key = key
        self.error_label.setText(self.tr(key))
        self.error_label.show()
        self.retry_button.setVisible(retry)
        self.retry_button.setEnabled(not self._busy)

    def _clear_error(self) -> None:
        self._error_key = None
        self.error_label.clear()
        self.error_label.hide()
        self.retry_button.hide()

    # ------------------------------------------------------------ translation

    def retranslate(self) -> None:
        self.title_label.setText(self.tr("ads_review.title"))
        self.body_label.setText(self.tr("ads_review.body"))
        self.unsure_label.setText(self.tr("ads_review.unsure"))
        self.manual_note_label.setText(self.tr("ads_review.manual_note"))
        self.busy_label.setText(self.tr("ads_review.loading"))
        self.empty_label.setText(self.tr("ads_review.empty"))
        self.nothing_selected_label.setText(self.tr("ads_review.nothing_selected"))
        self.retry_button.setText(self.tr("ads_review.retry"))
        self.manual_only_label.setText(self.tr("ads_review.manual_only"))
        self.finish_button.setText(self.tr("ads_review.finish"))
        self.guides_button.setText(self.tr("ads_review.guides_button"))
        self.guides_button.setAccessibleName(self.guides_button.text())
        if self._error_key is not None:
            self.error_label.setText(self.tr(self._error_key))
        for widget in self.row_widgets.values():
            widget.retranslate()
        self._update_selection_state()

        for label in (
            self.title_label,
            self.body_label,
            self.unsure_label,
            self.manual_note_label,
            self.busy_label,
            self.empty_label,
            self.nothing_selected_label,
            self.manual_only_label,
        ):
            label.setAccessibleName(label.text())
        self.finish_button.setAccessibleName(self.finish_button.text())
        self.retry_button.setAccessibleName(self.retry_button.text())
        self.apply_button.setAccessibleName(self.apply_button.text())


__all__ = ["AdsReviewPage", "AdsRowWidget"]
