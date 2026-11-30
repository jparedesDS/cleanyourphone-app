"""Review a loaded selection file before anything is changed.

``import FILE --json`` never applies anything: it lists the file's rows, marks
the ones not installed on this phone and the ones now blocked (protected or a
role holder). This page shows those rows in the ads review style. Only a row
that this app can apply on this phone can be ticked:

- ``kind`` ``disabled`` or ``silenced`` (an ``unsupported`` row is shown but
  never actionable),
- installed and not blocked,
- not already off: a ``disabled`` row whose app the phone already has disabled
  (read with ``list --state disabled`` when the file was loaded) is marked
  "ya desactivada" and is not tickable,
- a ``silenced`` row only on Android 13 or newer.

Continue starts a new ads-path round on the same phone with the ticked rows
and goes to Backup; after the backup Apply runs them through the normal
batches and verify. The page itself never writes to the phone.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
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

from cleanyourphone_app.domain.models import ImportPlan, ImportRow
from cleanyourphone_app.domain.session import SessionError
from cleanyourphone_app.ui.a11y import set_text
from cleanyourphone_app.ui.pages.base import Page

if TYPE_CHECKING:
    from cleanyourphone_app.ui.app import AppContext

_TARGET_HEIGHT = 40
_ACTIONS = {"disabled": "disable", "silenced": "silence"}


def _clear_layout(layout: QLayout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.setParent(None)
            widget.deleteLater()


def row_block(
    row: ImportRow, sdk: int, disabled: Iterable[str] | None = None
) -> str | None:
    """Why a row cannot be ticked (an i18n key), or ``None`` when it can.

    ``disabled`` is the phone's disabled list read with the plan; ``None``
    when it could not be read (then no row is marked as already off).
    """
    if row.kind not in _ACTIONS:
        return "import_review.mark_unsupported"
    if not row.installed:
        return "import_review.mark_not_installed"
    if row.blocked:
        return "import_review.mark_blocked"
    if row.kind == "disabled" and disabled is not None and row.package in disabled:
        return "import_review.mark_already_off"
    if row.kind == "silenced" and sdk < 33:
        return "import_review.mark_silence_old"
    return None


class ImportRowWidget(QFrame):
    """One row of a loaded selection: package, why, action and its mark."""

    toggled = Signal(str, bool)

    def __init__(
        self,
        row: ImportRow,
        *,
        block: str | None,
        tr: Callable[..., str],
        name: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.row = row
        self.name = name
        self.block = block
        self._tr = tr
        self.setObjectName("PackageRow")
        self.setProperty("selectable", block is None)
        self.setFrameShape(QFrame.Shape.NoFrame)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(4)

        heading = QHBoxLayout()
        heading.setContentsMargins(0, 0, 0, 0)
        heading.setSpacing(10)
        self.checkbox = QCheckBox(self)
        self.checkbox.setObjectName("import_row_checkbox")
        self.checkbox.setProperty("role", "brand")
        self.checkbox.setMinimumHeight(_TARGET_HEIGHT)
        # Blocked, missing and unsupported rows can never reach the CLI.
        self.checkbox.setChecked(block is None)
        self.checkbox.setEnabled(block is None)
        if block is None:
            self.checkbox.setCursor(Qt.CursorShape.PointingHandCursor)
        self.checkbox.toggled.connect(
            lambda checked: self.toggled.emit(self.row.package, self.checked)
        )
        self.action_label = QLabel(self)
        self.action_label.setObjectName("import_row_action")
        self.action_label.setProperty("role", "muted")
        self.action_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        heading.addWidget(self.checkbox, 1)
        heading.addWidget(self.action_label, 0)
        outer.addLayout(heading)

        # The package id in small text under the name (hidden when unknown).
        self.package_label = QLabel(self)
        self.package_label.setObjectName("import_row_id")
        self.package_label.setProperty("role", "package-id")
        self.package_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.package_label.setVisible(bool(name))
        outer.addWidget(self.package_label)

        self.why_label = QLabel(self)
        self.why_label.setObjectName("import_row_why")
        self.why_label.setProperty("role", "body")
        self.why_label.setWordWrap(True)
        outer.addWidget(self.why_label)

        self.mark_label = QLabel(self)
        self.mark_label.setObjectName("import_row_mark")
        self.mark_label.setProperty("role", "warning" if block else "success")
        self.mark_label.setWordWrap(True)
        outer.addWidget(self.mark_label)
        self.retranslate()

    @property
    def package(self) -> str:
        return self.row.package

    @property
    def checked(self) -> bool:
        return self.block is None and self.checkbox.isChecked()

    @property
    def action(self) -> str | None:
        return _ACTIONS.get(self.row.kind)

    def retranslate(self) -> None:
        tr = self._tr
        self.checkbox.setText(self.name or self.row.package)
        self.package_label.setText(self.row.package)
        if self.row.kind == "silenced":
            action = tr("ads_review.action_silence")
        elif self.row.kind == "disabled":
            action = tr("ads_review.action_disable")
        else:
            action = tr("import_review.action_unsupported")
        self.action_label.setText(action)
        mark = (
            tr(self.block, reason=self.row.blocked or "")
            if self.block
            else tr("import_review.mark_ready")
        )
        self.mark_label.setText(mark)
        why = self.row.why.strip()
        self.why_label.setText(tr("import_review.why", text=why) if why else "")
        self.why_label.setVisible(bool(why))
        label = f"{self.name} ({self.row.package})" if self.name else self.row.package
        self.checkbox.setAccessibleName(f"{label}: {action}. {mark}")
        self.action_label.setAccessibleName(action)
        self.mark_label.setAccessibleName(mark)
        self.why_label.setAccessibleName(self.why_label.text())


class ImportReviewPage(Page):
    """The rows of a loaded selection file, with what can be applied here."""

    # Emitted right before Backup is shown for the new round, so the window
    # can give Backup and Apply a fresh start.
    round_started = Signal()
    back_requested = Signal()

    def __init__(self, context: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(context, parent)
        self.plan: ImportPlan | None = None
        self.row_widgets: dict[str, ImportRowWidget] = {}
        self._error_key: str | None = None
        self._build_ui()
        self.retranslate()

    # ------------------------------------------------------------------ state

    def selected_changes(self) -> tuple[tuple[str, str], ...]:
        return tuple(
            (widget.package, widget.action)
            for widget in self.row_widgets.values()
            if widget.checked and widget.action is not None
        )

    @property
    def selected_count(self) -> int:
        return len(self.selected_changes())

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

        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("import_review_scroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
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

        self.empty_label = QLabel(self)
        self.empty_label.setObjectName("import_review_empty")
        self.empty_label.setProperty("role", "muted")
        self.empty_label.setWordWrap(True)
        self.empty_label.hide()

        self.error_label = QLabel(self)
        self.error_label.setObjectName("import_review_error")
        self.error_label.setProperty("role", "error")
        self.error_label.setWordWrap(True)
        self.error_label.hide()

        self.back_button = QPushButton(self)
        self.back_button.setObjectName("import_review_back_button")
        self.back_button.setMinimumHeight(_TARGET_HEIGHT)
        self.back_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.back_button.clicked.connect(lambda checked=False: self.back_requested.emit())

        self.apply_button = QPushButton(self)
        self.apply_button.setObjectName("import_review_apply_button")
        self.apply_button.setProperty("primary", True)
        self.apply_button.setMinimumHeight(_TARGET_HEIGHT)
        self.apply_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.apply_button.clicked.connect(self._continue)

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(10)
        actions.addWidget(self.back_button)
        actions.addStretch(1)
        actions.addWidget(self.apply_button)

        layout.addWidget(self.title_label)
        layout.addWidget(self.body_label)
        layout.addWidget(self.scroll, 1)
        layout.addWidget(self.empty_label)
        layout.addWidget(self.error_label)
        layout.addLayout(actions)

    # ---------------------------------------------------------------- actions

    def show_plan(
        self, plan: ImportPlan, disabled: Iterable[str] | None = None
    ) -> None:
        if not isinstance(plan, ImportPlan):
            raise TypeError("plan must be an ImportPlan")
        off = None if disabled is None else frozenset(disabled)
        self.plan = plan
        self.next_page = None
        self._clear_error()
        self.row_widgets.clear()
        _clear_layout(self.rows_layout)
        probe = self.context.session.probe
        sdk = int(getattr(probe, "sdk", 0) or 0)
        names = self.context.package_names
        names.remember_why(plan.rows)
        for row in plan.rows:
            if row.package in self.row_widgets:
                continue
            widget = ImportRowWidget(
                row,
                block=row_block(row, sdk, off),
                tr=self.tr,
                name=names.name_for(row.package),
                parent=self,
            )
            widget.toggled.connect(lambda _package, _checked: self._update_state())
            self.rows_layout.addWidget(widget)
            self.row_widgets[row.package] = widget
        self.empty_label.setVisible(not self.row_widgets)
        self.scroll.setVisible(bool(self.row_widgets))
        self._update_state()

    def _continue(self, checked: bool = False) -> None:
        changes = self.selected_changes()
        if not changes:
            self._update_state()
            return
        session = self.context.session
        try:
            session.another_round()
            session.set_ads_selection(changes)
        except (SessionError, ValueError, TypeError):
            self._show_error("import_review.not_ready")
            return
        self._clear_error()
        self.round_started.emit()
        # The normal path: a backup for this round first, then Apply.
        self._go("backup")

    def reset(self) -> None:
        self.plan = None
        self.next_page = None
        self.row_widgets.clear()
        _clear_layout(self.rows_layout)
        self._clear_error()
        self._update_state()

    # ---------------------------------------------------------------- state

    def _update_state(self) -> None:
        count = self.selected_count
        key = "import_review.apply_one" if count == 1 else "import_review.apply_n"
        set_text(self.apply_button, self.tr(key, count=count))
        self.apply_button.setAccessibleName(self.apply_button.text())
        self.apply_button.setEnabled(count > 0)

    def _show_error(self, key: str) -> None:
        self._error_key = key
        set_text(self.error_label, self.tr(key))
        self.error_label.setAccessibleName(self.error_label.text())
        self.error_label.show()

    def _clear_error(self) -> None:
        self._error_key = None
        set_text(self.error_label, "")
        self.error_label.hide()

    # ------------------------------------------------------------ translation

    def retranslate(self) -> None:
        self.title_label.setText(self.tr("import_review.title"))
        self.body_label.setText(self.tr("import_review.body"))
        self.empty_label.setText(self.tr("import_review.empty"))
        self.back_button.setText(self.tr("common.back"))
        if self._error_key is not None:
            self.error_label.setText(self.tr(self._error_key))
        for widget in self.row_widgets.values():
            widget.retranslate()
        self._update_state()
        for label in (self.title_label, self.body_label, self.empty_label, self.error_label):
            label.setAccessibleName(label.text())
        self.back_button.setAccessibleName(self.back_button.text())


__all__ = ["ImportReviewPage", "ImportRowWidget", "row_block"]
