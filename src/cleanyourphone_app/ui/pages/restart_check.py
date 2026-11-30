"""The check after the common round's test restart.

After the first batch the phone restarted once (``reboot --wait`` said
``ok``). This page asks the person to check calls, SMS, the camera and the
home screen, with two equal answers: "Todo bien" lets Apply run the remaining
batches; "Algo falla" stops the round (no further batch runs) and offers Undo
(the dry-run preview on Done) and the "Algo no funciona" search wizard.

The page never writes to the phone itself: the window wires its signals to
Apply, Done and the wizard, which hold the phone-write lock for their writes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from cleanyourphone_app.ui.pages.base import Page

if TYPE_CHECKING:
    from cleanyourphone_app.ui.app import AppContext

_ANSWER_HEIGHT = 56


class RestartCheckPage(Page):
    """"Comprueba llamadas, SMS, cámara y pantalla de inicio"."""

    all_good = Signal()
    undo_requested = Signal()
    search_requested = Signal()

    def __init__(self, context: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(context, parent)
        self._remaining = 0
        self._waiting = False
        self._something_wrong = False
        self._last_answer: str | None = None
        self._build_ui()
        self.retranslate()
        context.write_lock.subscribe(self._update_actions)

    @property
    def waiting(self) -> bool:
        """The round waits for an answer to the restart check."""
        return self._waiting

    # ------------------------------------------------------------------ build

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(52, 44, 52, 44)
        layout.setSpacing(14)

        self.title_label = QLabel(self)
        self.title_label.setProperty("role", "title")
        self.title_label.setWordWrap(True)

        self.body_label = QLabel(self)
        self.body_label.setProperty("role", "body")
        self.body_label.setWordWrap(True)

        self.remaining_label = QLabel(self)
        self.remaining_label.setObjectName("restart_check_remaining")
        self.remaining_label.setProperty("role", "muted")
        self.remaining_label.setWordWrap(True)

        def button(name: str, *, primary: bool = False) -> QPushButton:
            widget = QPushButton(self)
            widget.setObjectName(name)
            widget.setProperty("primary", primary)
            widget.setMinimumHeight(_ANSWER_HEIGHT)
            widget.setCursor(Qt.CursorShape.PointingHandCursor)
            widget.setAutoDefault(False)
            return widget

        # Two equal answers: neither is the "safe" default.
        self.all_good_button = button("restart_check_all_good")
        self.all_good_button.clicked.connect(self._answer_all_good)
        self.something_wrong_button = button("restart_check_something_wrong")
        self.something_wrong_button.clicked.connect(self._answer_something_wrong)

        answers = QHBoxLayout()
        answers.setContentsMargins(0, 0, 0, 0)
        answers.setSpacing(12)
        answers.addWidget(self.all_good_button, 1)
        answers.addWidget(self.something_wrong_button, 1)

        self.wrong_label = QLabel(self)
        self.wrong_label.setObjectName("restart_check_wrong")
        self.wrong_label.setProperty("role", "warning")
        self.wrong_label.setWordWrap(True)
        self.wrong_label.hide()

        self.undo_button = button("restart_check_undo", primary=True)
        self.undo_button.clicked.connect(self._undo)
        self.undo_button.hide()
        self.search_button = button("restart_check_search")
        self.search_button.clicked.connect(self._search)
        self.search_button.hide()

        ways = QHBoxLayout()
        ways.setContentsMargins(0, 0, 0, 0)
        ways.setSpacing(12)
        ways.addWidget(self.undo_button, 1)
        ways.addWidget(self.search_button, 1)

        self.wait_label = QLabel(self)
        self.wait_label.setObjectName("restart_check_wait")
        self.wait_label.setProperty("role", "warning")
        self.wait_label.setWordWrap(True)
        self.wait_label.hide()

        layout.addWidget(self.title_label)
        layout.addWidget(self.body_label)
        layout.addWidget(self.remaining_label)
        layout.addLayout(answers)
        layout.addWidget(self.wrong_label)
        layout.addLayout(ways)
        layout.addWidget(self.wait_label)
        layout.addStretch(1)

    # ---------------------------------------------------------------- actions

    def begin(self, remaining: int) -> None:
        """The test restart was ok: ask, with ``remaining`` apps still to go."""
        self._remaining = max(0, int(remaining))
        self._waiting = True
        self._something_wrong = False
        self._last_answer = None
        self.next_page = None
        self.retranslate()
        self._update_actions()

    def _answer_all_good(self, checked: bool = False) -> None:
        if not self._waiting or self.phone_busy_elsewhere():
            self._update_actions()
            return
        self._waiting = False
        self._last_answer = "all_good"
        self._update_actions()
        self.all_good.emit()

    def _answer_something_wrong(self, checked: bool = False) -> None:
        if not self._waiting:
            return
        # The round stops here: no further batch may run.
        self._waiting = False
        self._something_wrong = True
        self._update_actions()

    def _undo(self, checked: bool = False) -> None:
        if not self._something_wrong or self.phone_busy_elsewhere():
            self._update_actions()
            return
        self._something_wrong = False
        self._last_answer = "something_wrong"
        self._update_actions()
        self.undo_requested.emit()

    def _search(self, checked: bool = False) -> None:
        if not self._something_wrong or self.phone_busy_elsewhere():
            self._update_actions()
            return
        self._something_wrong = False
        self._last_answer = "something_wrong"
        self._update_actions()
        self.search_requested.emit()

    def answer_refused(self) -> None:
        """The window could not act on the last answer: ask it again."""
        if self._last_answer == "all_good":
            self._waiting = True
        elif self._last_answer == "something_wrong":
            self._something_wrong = True
        self._last_answer = None
        self._update_actions()

    def reset(self) -> None:
        self._remaining = 0
        self._waiting = False
        self._something_wrong = False
        self._last_answer = None
        self.next_page = None
        self._update_actions()

    # ---------------------------------------------------------------- render

    def _update_actions(self) -> None:
        elsewhere = self.phone_busy_elsewhere()
        asking = self._waiting
        wrong = self._something_wrong
        self.all_good_button.setVisible(not wrong)
        self.something_wrong_button.setVisible(not wrong)
        self.all_good_button.setEnabled(asking and not elsewhere)
        self.something_wrong_button.setEnabled(asking)
        self.remaining_label.setVisible(not wrong)
        self.wrong_label.setVisible(wrong)
        self.undo_button.setVisible(wrong)
        self.search_button.setVisible(wrong)
        self.undo_button.setEnabled(wrong and not elsewhere)
        self.search_button.setEnabled(wrong and not elsewhere)
        self.wait_label.setVisible(elsewhere and (asking or wrong))

    def retranslate(self) -> None:
        self.title_label.setText(self.tr("restart_check.title"))
        self.body_label.setText(self.tr("restart_check.body"))
        if self._remaining == 0:
            remaining = self.tr("restart_check.remaining_none")
        elif self._remaining == 1:
            remaining = self.tr("restart_check.remaining_one")
        else:
            remaining = self.tr("restart_check.remaining_n", count=self._remaining)
        self.remaining_label.setText(remaining)
        self.all_good_button.setText(self.tr("restart_check.all_good"))
        self.something_wrong_button.setText(self.tr("restart_check.something_wrong"))
        self.wrong_label.setText(self.tr("restart_check.wrong_body"))
        self.undo_button.setText(self.tr("restart_check.undo"))
        self.search_button.setText(self.tr("restart_check.search"))
        self.wait_label.setText(self.tr("common.wait_phone"))
        for widget in (
            self.title_label,
            self.body_label,
            self.remaining_label,
            self.all_good_button,
            self.something_wrong_button,
            self.wrong_label,
            self.undo_button,
            self.search_button,
            self.wait_label,
        ):
            widget.setAccessibleName(widget.text())


__all__ = ["RestartCheckPage"]
