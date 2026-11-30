"""Review the common preinstalled apps on this phone before any write.

This is the common path ("Limpiar apps comunes (riesgo bajo)", CLI 0.6.0 and
newer). It works on any supported phone, with or without a profile. The rows
come from ``common --json``: catalog apps that are installed and enabled here,
already filtered by the CLI (protected, role holders, the keyboard and apps
already changed are never listed). Without ``--all`` the CLI lists only
``low`` rows; the page shows only those, whatever it receives.

Each row shows the name, what the app does and what stops working, in the
language of the app (the CLI sends both), and its risk word. Nothing is
ticked: the person ticks each app. The page records the selection with
``set_selection`` and leaves the session in ``REVIEW``; Apply owns the
``start_apply()`` transition and the test restart.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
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

from cleanyourphone_app.domain.models import CommonData, CommonRow
from cleanyourphone_app.domain.session import SessionError, Transport
from cleanyourphone_app.services.cli import CliRefused
from cleanyourphone_app.services.logging import LOGGER_NAME
from cleanyourphone_app.ui.a11y import set_text
from cleanyourphone_app.ui.pages.base import Page
from cleanyourphone_app.ui.workers import BackgroundCall

if TYPE_CHECKING:
    from cleanyourphone_app.services.cli import CliClient
    from cleanyourphone_app.ui.app import AppContext

_TARGET_HEIGHT = 40

# The only rows the app offers (spec: the app shows only ``low``).
OFFERED_RISKS: tuple[str, ...] = ("low",)


def _clear_layout(layout: QLayout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.setParent(None)
            widget.deleteLater()


def _text(texts: dict | None, language: str) -> str:
    """The ``{en, es}`` text in ``language``, English when it is missing."""
    if not isinstance(texts, dict):
        return ""
    value = texts.get(language) or texts.get("en") or ""
    return str(value).strip()


class CommonRowWidget(QFrame):
    """One common app: name, what it does, what stops working, risk word."""

    def __init__(
        self,
        row: CommonRow,
        *,
        tr: Callable[..., str],
        language: Callable[[], str],
        on_toggle: Callable[[], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.row = row
        self._tr = tr
        self._language = language

        self.setObjectName("PackageRow")
        self.setProperty("selectable", True)
        self.setFrameShape(QFrame.Shape.NoFrame)

        body = QVBoxLayout(self)
        body.setContentsMargins(14, 12, 14, 12)
        body.setSpacing(4)

        heading = QHBoxLayout()
        heading.setContentsMargins(0, 0, 0, 0)
        heading.setSpacing(10)
        self.checkbox = QCheckBox(self)
        self.checkbox.setObjectName("common_row_checkbox")
        self.checkbox.setProperty("role", "brand")
        self.checkbox.setMinimumHeight(_TARGET_HEIGHT)
        self.checkbox.setCursor(Qt.CursorShape.PointingHandCursor)
        # Never pre-ticked: the person ticks every app.
        self.checkbox.setChecked(False)
        self.checkbox.toggled.connect(lambda _checked: on_toggle())
        self.risk_label = QLabel(self)
        self.risk_label.setObjectName("common_row_risk")
        self.risk_label.setProperty("role", "muted")
        self.risk_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        heading.addWidget(self.checkbox, 1)
        heading.addWidget(self.risk_label, 0)
        body.addLayout(heading)

        self.what_label = QLabel(self)
        self.what_label.setObjectName("common_row_what")
        self.what_label.setProperty("role", "body")
        self.what_label.setWordWrap(True)
        self.breaks_label = QLabel(self)
        self.breaks_label.setObjectName("common_row_breaks")
        self.breaks_label.setProperty("role", "body")
        self.breaks_label.setWordWrap(True)
        self.alternative_label = QLabel(self)
        self.alternative_label.setObjectName("common_row_alternative")
        self.alternative_label.setProperty("role", "muted")
        self.alternative_label.setWordWrap(True)
        self.package_label = QLabel(self)
        self.package_label.setObjectName("common_row_id")
        self.package_label.setProperty("role", "package-id")
        self.package_label.setWordWrap(True)
        self.package_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        body.addWidget(self.what_label)
        body.addWidget(self.breaks_label)
        body.addWidget(self.alternative_label)
        body.addWidget(self.package_label)
        self.retranslate()

    @property
    def package(self) -> str:
        return self.row.package

    @property
    def checked(self) -> bool:
        return self.checkbox.isChecked()

    def name(self) -> str:
        return _text(self.row.name, self._language()) or self.row.package

    def retranslate(self) -> None:
        tr = self._tr
        language = self._language()
        name = self.name()
        risk = tr(f"risk.{self.row.risk}")
        self.checkbox.setText(name)
        self.checkbox.setAccessibleName(f"{name}: {risk}")
        self.risk_label.setText(risk)
        self.risk_label.setAccessibleName(risk)
        for label, key, texts in (
            (self.what_label, "common_review.what", self.row.what),
            (self.breaks_label, "common_review.breaks", self.row.breaks),
            (self.alternative_label, "common_review.alternative", self.row.alternative),
        ):
            text = _text(texts, language)
            label.setText(tr(key, text=text) if text else "")
            label.setVisible(bool(text))
            label.setAccessibleName(label.text())
        self.package_label.setText(self.row.package)


class CommonReviewPage(Page):
    """A checklist of the common, low-risk apps found on this phone."""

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
        self._error_detail = ""
        self.data: CommonData | None = None
        self.row_widgets: dict[str, CommonRowWidget] = {}
        self._call = BackgroundCall(self)
        self._call.succeeded.connect(self._load_succeeded)
        self._call.failed.connect(self._load_failed)
        self._call.finished.connect(self._load_finished)
        self._build_ui()
        self.retranslate()

    # ------------------------------------------------------------------ state

    @property
    def busy(self) -> bool:
        return self._busy

    def selected_packages(self) -> tuple[str, ...]:
        """The ticked apps, in display order."""
        return tuple(w.package for w in self.row_widgets.values() if w.checked)

    def _language(self) -> str:
        return "es" if self.context.translator.language == "es" else "en"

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

        self.restart_note_label = QLabel(self)
        self.restart_note_label.setObjectName("common_review_restart_note")
        self.restart_note_label.setProperty("role", "brand")
        self.restart_note_label.setWordWrap(True)

        self.untested_label = QLabel(self)
        self.untested_label.setObjectName("common_review_untested")
        self.untested_label.setProperty("role", "warning")
        self.untested_label.setWordWrap(True)
        self.untested_label.hide()

        self.busy_label = QLabel(self)
        self.busy_label.setProperty("role", "muted")
        self.busy_label.setWordWrap(True)
        self.busy_label.hide()

        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("common_review_scroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        content = QWidget(self.scroll)
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 8, 0)
        content_layout.setSpacing(8)
        self.rows_layout = QVBoxLayout()
        self.rows_layout.setContentsMargins(0, 0, 0, 0)
        self.rows_layout.setSpacing(8)
        content_layout.addLayout(self.rows_layout)
        content_layout.addStretch(1)
        self.scroll.setWidget(content)
        self.scroll.hide()

        self.empty_label = QLabel(self)
        self.empty_label.setObjectName("common_review_empty")
        self.empty_label.setProperty("role", "muted")
        self.empty_label.setWordWrap(True)
        self.empty_label.hide()

        self.nothing_selected_label = QLabel(self)
        self.nothing_selected_label.setProperty("role", "muted")
        self.nothing_selected_label.setWordWrap(True)
        self.nothing_selected_label.hide()

        self.error_label = QLabel(self)
        self.error_label.setObjectName("common_review_error")
        self.error_label.setProperty("role", "error")
        self.error_label.setWordWrap(True)
        self.error_label.hide()

        self.retry_button = QPushButton(self)
        self.retry_button.setObjectName("common_review_retry_button")
        self.retry_button.setMinimumHeight(_TARGET_HEIGHT)
        self.retry_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.retry_button.clicked.connect(lambda checked=False: self.run())
        self.retry_button.hide()

        self.apply_button = QPushButton(self)
        self.apply_button.setObjectName("common_review_apply_button")
        self.apply_button.setProperty("primary", True)
        self.apply_button.setMinimumHeight(_TARGET_HEIGHT)
        self.apply_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.apply_button.clicked.connect(self._continue_to_apply)

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(10)
        actions.addWidget(self.retry_button)
        actions.addStretch(1)
        actions.addWidget(self.apply_button)

        layout.addWidget(self.title_label)
        layout.addWidget(self.body_label)
        layout.addWidget(self.restart_note_label)
        layout.addWidget(self.untested_label)
        layout.addWidget(self.busy_label)
        layout.addWidget(self.scroll, 1)
        layout.addWidget(self.empty_label)
        layout.addWidget(self.nothing_selected_label)
        layout.addWidget(self.error_label)
        layout.addLayout(actions)

        self._update_selection_state()

    # ---------------------------------------------------------------- actions

    def run(self) -> None:
        """Read ``common --json`` on the worker thread (read-only)."""
        if self._busy or self._call.active:
            return
        self._has_run = True
        cli = self._cli
        self._set_busy(True)
        if not self._call.start(lambda: cli.common()):
            self._set_busy(False)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._render_restart_note()
        if not self._has_run:
            self.run()

    def shutdown(self) -> None:
        self._call.shutdown(5000)

    def reset(self) -> None:
        self._call.shutdown(5000)
        self._busy = False
        self._has_run = False
        self.data = None
        self.next_page = None
        self._clear_rows()
        self._clear_error()
        self.busy_label.hide()
        self.empty_label.hide()
        self.untested_label.hide()
        self.scroll.hide()
        self._update_selection_state()

    def _continue_to_apply(self, checked: bool = False) -> None:
        if self._busy or self.data is None:
            return
        packages = self.selected_packages()
        if not packages:
            self._update_selection_state()
            return
        try:
            self.context.session.set_selection(packages)
        except (SessionError, ValueError, TypeError):
            # Nothing has been sent to the phone yet.
            self._show_error("common_review.not_ready", retry=False)
            return
        self._clear_error()
        # ApplyPage owns the REVIEW -> APPLYING transition.
        self._go("apply")

    # --------------------------------------------------------------- workers

    def _load_succeeded(self, result: object) -> None:
        if not isinstance(result, CommonData):
            self._show_error("common_review.load_failed")
            return
        self.data = result
        names = self.context.package_names
        language = self._language()
        for row in result.rows:
            names.remember(row.package, _text(row.name, language))
        self._rebuild_rows()
        self._clear_error()
        self.untested_label.setVisible(not result.tested_android)
        self._update_selection_state()

    def _load_failed(self, error: object) -> None:
        logging.getLogger(LOGGER_NAME).warning(
            "common list failed: %s", type(error).__name__
        )
        if isinstance(error, CliRefused):
            # The CLI said why (roles unreadable, Android 5): show its words.
            self._error_detail = error.detail
            self._show_error("common_review.refused")
            return
        self._show_error("common_review.load_failed")

    def _load_finished(self) -> None:
        self._set_busy(False)

    # ----------------------------------------------------------------- rows

    def _rebuild_rows(self) -> None:
        self._clear_rows()
        data = self.data
        if data is None:
            return
        for row in data.rows:
            if row.risk not in OFFERED_RISKS or row.package in self.row_widgets:
                continue
            widget = CommonRowWidget(
                row,
                tr=self.tr,
                language=self._language,
                on_toggle=self._update_selection_state,
                parent=self,
            )
            self.rows_layout.addWidget(widget)
            self.row_widgets[row.package] = widget
        self.empty_label.setVisible(not self.row_widgets)
        self.scroll.setVisible(bool(self.row_widgets))

    def _clear_rows(self) -> None:
        self.row_widgets.clear()
        _clear_layout(self.rows_layout)

    # ---------------------------------------------------------------- state

    def _update_selection_state(self) -> None:
        count = len(self.selected_packages())
        key = "common_review.apply_one" if count == 1 else "common_review.apply_n"
        set_text(self.apply_button, self.tr(key, count=count))
        self.apply_button.setAccessibleName(self.apply_button.text())
        self.apply_button.setEnabled(
            self.data is not None and count > 0 and not self._busy
        )
        self.nothing_selected_label.setVisible(
            self.data is not None
            and bool(self.row_widgets)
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
        self._render_error()
        self.error_label.show()
        self.retry_button.setVisible(retry)
        self.retry_button.setEnabled(not self._busy)

    def _render_error(self) -> None:
        if self._error_key is None:
            return
        text = self.tr(self._error_key)
        # The CLI's reason is English: only the English copy shows it.
        if (
            self._error_key == "common_review.refused"
            and self._error_detail
            and self._language() == "en"
        ):
            text = f"{text}\n{self._error_detail}"
        self.error_label.setText(text)
        self.error_label.setAccessibleName(text)

    def _clear_error(self) -> None:
        self._error_key = None
        self._error_detail = ""
        self.error_label.clear()
        self.error_label.hide()
        self.retry_button.hide()

    def _render_restart_note(self) -> None:
        """The restart note; on Wi-Fi, also that the app will ask to reconnect."""
        text = self.tr("common_review.restart_note")
        if self.context.session.transport is Transport.WIFI:
            text = f"{text} {self.tr('common_review.wifi_note')}"
        self.restart_note_label.setText(text)
        self.restart_note_label.setAccessibleName(text)

    # ------------------------------------------------------------ translation

    def retranslate(self) -> None:
        self.title_label.setText(self.tr("common_review.title"))
        self.body_label.setText(self.tr("common_review.body"))
        self._render_restart_note()
        self.untested_label.setText(self.tr("check.untested_android"))
        self.busy_label.setText(self.tr("common_review.loading"))
        self.empty_label.setText(self.tr("common_review.empty"))
        self.nothing_selected_label.setText(
            self.tr("common_review.nothing_selected")
        )
        self.retry_button.setText(self.tr("common_review.retry"))
        self._render_error()
        names = self.context.package_names
        language = self._language()
        for widget in self.row_widgets.values():
            names.remember(widget.package, _text(widget.row.name, language))
            widget.retranslate()
        self._update_selection_state()
        for label in (
            self.title_label,
            self.body_label,
            self.restart_note_label,
            self.untested_label,
            self.busy_label,
            self.empty_label,
            self.nothing_selected_label,
        ):
            label.setAccessibleName(label.text())
        self.retry_button.setAccessibleName(self.retry_button.text())


__all__ = ["OFFERED_RISKS", "CommonReviewPage", "CommonRowWidget"]
