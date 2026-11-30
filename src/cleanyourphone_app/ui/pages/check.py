"""Probe the attached phone and decide whether the guided flow may continue.

The probe is the only source of the support decision. It runs on the existing
background worker so the window keeps painting during ADB calls, and every
session mutation happens back on the UI thread. A denied decision is recorded
with :meth:`SessionController.blocked` before the stop screen is shown; an
allowed phone records the exact serial, transport, probe and selected profile
with ``connected`` and then ``checked`` so Backup can never start from a
half-recorded session.

Every allowed phone is offered the ads path ("only ads and spam") as the
primary choice, when the sidecar is CLI 0.5.0 or newer (with an
older one the page behaves exactly as in app 0.3.0: a single device profile
advances by itself, documented ones ask). A phone with a device or documented profile also
sees the profile review as a second choice; nothing auto-advances, so the
person always picks the path.

With a CLI 0.6.0 or newer sidecar (wave B) every allowed phone also gets a
third choice, "Clean common apps (low risk)" (the ``common`` path), and a
phone without a profile (``no_profile``) is offered both the ads path and the
common path. Android 6-7 is allowed with the label "Android 6–7: not yet
tested on a real phone". With an older sidecar nothing of this is shown.
"""

from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from cleanyourphone_app.domain.models import Hint, ProbeData
from cleanyourphone_app.domain.session import SessionError, Transport
from cleanyourphone_app.domain.support import SupportedDecision, decide_support
from cleanyourphone_app.services.logging import LOGGER_NAME
from cleanyourphone_app.ui.a11y import set_text
from cleanyourphone_app.ui.pages.base import Page
from cleanyourphone_app.ui.pages.blocked import SAFETY_DOCS_URL
from cleanyourphone_app.ui.workers import BackgroundCall

if TYPE_CHECKING:
    from cleanyourphone_app.services.cli import CliClient
    from cleanyourphone_app.ui.app import AppContext


class CheckPage(Page):
    """Run ``probe`` and route the phone to Backup or the Blocked screen."""

    # A supported phone was identified; the window runs ``recheck`` for it.
    identified = Signal(object)

    def __init__(
        self,
        context: AppContext,
        cli: CliClient | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(context, parent)
        self._cli = cli if cli is not None else context.cli
        self._busy = False
        self._error_key: str | None = None
        self._probe: ProbeData | None = None
        self._verification = "device"
        self._completed = False
        self._has_run = False
        self.blocked_reason: str | None = None
        self.blocked_link: str | None = None
        self.blocked_decision: SupportedDecision | None = None
        self._call = BackgroundCall(self)
        self._call.succeeded.connect(self._probe_succeeded)
        self._call.failed.connect(self._probe_failed)
        self._call.finished.connect(self._probe_finished)
        self._hints_cancel = threading.Event()
        self._hints_call = BackgroundCall(self)
        self._hints_call.succeeded.connect(self._hints_succeeded)
        self._build_ui()
        self.retranslate()

    @property
    def busy(self) -> bool:
        return self._busy

    # ------------------------------------------------------------------ build

    def _build_ui(self) -> None:
        # The page body scrolls instead of squashing its labels and cards
        # when the window is short (Spanish text, display scaling).
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("check_scroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.content = QWidget(self.scroll)
        self.content.setObjectName("check_content")
        layout = QVBoxLayout(self.content)
        layout.setContentsMargins(52, 44, 52, 44)
        layout.setSpacing(14)

        self.title_label = QLabel(self)
        self.title_label.setProperty("role", "title")
        self.title_label.setWordWrap(True)

        self.body_label = QLabel(self)
        self.body_label.setProperty("role", "body")
        self.body_label.setWordWrap(True)

        self.documented_label = QLabel(self)
        self.documented_label.setObjectName("check_documented_warning")
        self.documented_label.setProperty("role", "warning")
        self.documented_label.setWordWrap(True)
        self.documented_label.hide()

        self.untested_label = QLabel(self)
        self.untested_label.setObjectName("check_untested_android")
        self.untested_label.setProperty("role", "warning")
        self.untested_label.setWordWrap(True)
        self.untested_label.hide()

        # Android 6-7 only: one explicit acknowledgement (per visit to this
        # page, so per session) before any path that can change the phone.
        self.ack_box = QCheckBox(self)
        self.ack_box.setObjectName("check_untested_ack")
        self.ack_box.hide()
        self.ack_box.toggled.connect(self._ack_toggled)

        self.hints_card = QFrame(self)
        self.hints_card.setObjectName("check_hints_card")
        self.hints_layout = QVBoxLayout(self.hints_card)
        self.hints_layout.setContentsMargins(16, 12, 16, 12)
        self.hints_layout.setSpacing(6)
        self.hints_title_label = QLabel(self.hints_card)
        self.hints_title_label.setObjectName("check_hints_title")
        self.hints_title_label.setProperty("role", "warning")
        self.hints_title_label.setWordWrap(True)
        self.hints_layout.addWidget(self.hints_title_label)
        self.hint_labels: list[QLabel] = []
        self.hints_card.hide()

        details = QWidget(self)
        self.details = details
        form = QFormLayout(details)
        form.setContentsMargins(0, 6, 0, 6)
        form.setHorizontalSpacing(18)
        form.setVerticalSpacing(8)

        self.model_caption = QLabel(details)
        self.model_caption.setProperty("role", "muted")
        self.model_label = QLabel(details)
        self.model_label.setWordWrap(True)
        self.android_caption = QLabel(details)
        self.android_caption.setProperty("role", "muted")
        self.android_label = QLabel(details)
        self.android_label.setWordWrap(True)
        self.build_caption = QLabel(details)
        self.build_caption.setProperty("role", "muted")
        self.build_label = QLabel(details)
        self.build_label.setWordWrap(True)
        self.battery_caption = QLabel(details)
        self.battery_caption.setProperty("role", "muted")
        self.battery_label = QLabel(details)
        self.connection_caption = QLabel(details)
        self.connection_caption.setProperty("role", "muted")
        self.connection_label = QLabel(details)

        form.addRow(self.model_caption, self.model_label)
        form.addRow(self.android_caption, self.android_label)
        form.addRow(self.build_caption, self.build_label)
        form.addRow(self.battery_caption, self.battery_label)
        form.addRow(self.connection_caption, self.connection_label)

        self.ads_card = QFrame(self)
        self.ads_card.setObjectName("AdsChoiceCard")
        ads_layout = QVBoxLayout(self.ads_card)
        ads_layout.setContentsMargins(16, 14, 16, 14)
        ads_layout.setSpacing(8)
        self.ads_title_label = QLabel(self.ads_card)
        self.ads_title_label.setObjectName("check_ads_title")
        self.ads_title_label.setProperty("role", "brand")
        self.ads_title_label.setWordWrap(True)
        self.ads_body_label = QLabel(self.ads_card)
        self.ads_body_label.setObjectName("check_ads_body")
        self.ads_body_label.setProperty("role", "body")
        self.ads_body_label.setWordWrap(True)
        self.ads_button = QPushButton(self.ads_card)
        self.ads_button.setObjectName("check_ads_button")
        self.ads_button.setProperty("primary", True)
        self.ads_button.setMinimumHeight(40)
        self.ads_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ads_button.clicked.connect(self._continue_with_ads)
        ads_actions = QHBoxLayout()
        ads_actions.setContentsMargins(0, 0, 0, 0)
        ads_actions.addWidget(self.ads_button)
        ads_actions.addStretch(1)
        ads_layout.addWidget(self.ads_title_label)
        ads_layout.addWidget(self.ads_body_label)
        ads_layout.addLayout(ads_actions)
        self.ads_card.hide()

        self.common_card = QFrame(self)
        self.common_card.setObjectName("CommonChoiceCard")
        common_layout = QVBoxLayout(self.common_card)
        common_layout.setContentsMargins(16, 14, 16, 14)
        common_layout.setSpacing(8)
        self.common_title_label = QLabel(self.common_card)
        self.common_title_label.setObjectName("check_common_title")
        self.common_title_label.setProperty("role", "brand")
        self.common_title_label.setWordWrap(True)
        self.common_body_label = QLabel(self.common_card)
        self.common_body_label.setObjectName("check_common_body")
        self.common_body_label.setProperty("role", "body")
        self.common_body_label.setWordWrap(True)
        self.common_button = QPushButton(self.common_card)
        self.common_button.setObjectName("check_common_button")
        self.common_button.setMinimumHeight(40)
        self.common_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.common_button.clicked.connect(self._continue_with_common)
        common_actions = QHBoxLayout()
        common_actions.setContentsMargins(0, 0, 0, 0)
        common_actions.addWidget(self.common_button)
        common_actions.addStretch(1)
        common_layout.addWidget(self.common_title_label)
        common_layout.addWidget(self.common_body_label)
        common_layout.addLayout(common_actions)
        self.common_card.hide()

        self.or_profile_label = QLabel(self)
        self.or_profile_label.setObjectName("check_or_profile")
        self.or_profile_label.setProperty("role", "muted")
        self.or_profile_label.setWordWrap(True)
        self.or_profile_label.hide()

        self.profile_label = QLabel(self)
        self.profile_label.setProperty("role", "body")
        self.profile_label.hide()

        self.profile_combo = QComboBox(self)
        self.profile_combo.setObjectName("check_profile_combo")
        self.profile_combo.hide()
        self.profile_combo.currentIndexChanged.connect(self._profile_changed)

        self.continue_button = QPushButton(self)
        self.continue_button.setObjectName("check_continue_button")
        # The ads path is the one primary action; the profile review is the
        # second choice.
        self.continue_button.setProperty("primary", False)
        self.continue_button.setMinimumHeight(40)
        self.continue_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.continue_button.clicked.connect(self._continue_with_profile)
        self.continue_button.hide()

        selection = QHBoxLayout()
        selection.setContentsMargins(0, 0, 0, 0)
        selection.setSpacing(10)
        selection.addWidget(self.profile_label)
        selection.addWidget(self.profile_combo)
        selection.addWidget(self.continue_button)
        selection.addStretch(1)

        self.busy_label = QLabel(self)
        self.busy_label.setProperty("role", "muted")
        self.busy_label.setWordWrap(True)
        self.busy_label.hide()

        self.error_label = QLabel(self)
        self.error_label.setProperty("role", "error")
        self.error_label.setWordWrap(True)
        self.error_label.hide()

        self.retry_button = QPushButton(self)
        self.retry_button.setObjectName("check_retry_button")
        self.retry_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.retry_button.clicked.connect(lambda checked=False: self.run())
        self.retry_button.hide()

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(10)
        actions.addWidget(self.retry_button)
        actions.addStretch(1)

        layout.addWidget(self.title_label)
        layout.addWidget(self.body_label)
        layout.addWidget(self.documented_label)
        layout.addWidget(self.untested_label)
        layout.addWidget(self.ack_box)
        layout.addWidget(self.hints_card)
        layout.addWidget(details)
        layout.addWidget(self.ads_card)
        layout.addWidget(self.common_card)
        layout.addWidget(self.or_profile_label)
        layout.addLayout(selection)
        layout.addWidget(self.busy_label)
        layout.addWidget(self.error_label)
        layout.addLayout(actions)
        layout.addStretch(1)
        self.scroll.setWidget(self.content)
        outer.addWidget(self.scroll)

        self._update_continue_enabled()

    # ---------------------------------------------------------------- actions

    def run(self) -> None:
        """Start one probe on the worker thread, unless one is already running."""
        if self._completed or self._busy or self._call.active:
            return

        self._has_run = True
        self._probe = None
        self._set_busy(True)
        cli = self._cli
        context = self.context

        def call() -> ProbeData:
            # The support decision depends on the sidecar version; it is read
            # once (at startup, or here if that read has not finished).
            context.read_cli_version()
            return cli.probe()

        if not self._call.start(call):
            self._set_busy(False)

    def _fetch_hints(self) -> None:
        """Best effort: ask the CLI for the brand hints when Connect had none.

        Startup auto-skip, code pairing and the device chooser reach this page
        without a ``connected`` event. ``connect --usb`` reports ``connected``
        at once for a phone that is already online, with its ``hints``. Any
        failure leaves the hints empty and never blocks the page.
        """
        # An older sidecar behaves exactly like app 0.3.0: no hints call.
        if not self.context.wave_a:
            return
        if self.context.session.hints_known or self._hints_call.active:
            return
        cli = self._cli
        cancel = self._hints_cancel
        found: list[Hint] = []

        def on_event(event) -> None:
            if getattr(event, "event", None) == "connected":
                found.extend(getattr(event, "hints", ()) or ())

        def call() -> tuple[threading.Event, tuple[Hint, ...]]:
            cli.connect("usb", on_event, cancel, timeout=12)
            return cancel, tuple(found)

        self._hints_call.start(call)

    def _hints_succeeded(self, result: object) -> None:
        if not isinstance(result, tuple) or len(result) != 2:
            return
        cancel, hints = result
        # A cancelled call belongs to a phone the person already left.
        if cancel.is_set() or self.context.session.hints_known:
            return
        try:
            self.context.session.set_hints(hints)
        except (TypeError, ValueError):
            return
        self._render_hints()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._has_run:
            self.run()

    def shutdown(self) -> None:
        """Wait briefly for the probe worker when the window is closing."""
        self._hints_cancel.set()
        self._call.shutdown(5000)
        self._hints_call.shutdown(2000)

    def reset(self) -> None:
        """Return to a pristine page so a new phone can be probed again."""
        self._hints_cancel.set()
        self._hints_cancel = threading.Event()
        self._hints_call.shutdown(2000)
        self._call.shutdown(5000)
        self._busy = False
        self._completed = False
        self._has_run = False
        self._probe = None
        self._verification = "device"
        self.blocked_reason = None
        self.blocked_link = None
        self.blocked_decision = None
        self.next_page = None
        self._clear_error()
        self.retry_button.hide()
        self.busy_label.hide()
        self.profile_combo.blockSignals(True)
        self.profile_combo.clear()
        self.profile_combo.blockSignals(False)
        self.profile_label.hide()
        self.continue_button.hide()
        self.continue_button.setEnabled(False)
        self.documented_label.hide()
        self.untested_label.hide()
        self._reset_ack()
        self.ads_card.hide()
        self.common_card.hide()
        self.or_profile_label.hide()
        self.hints_card.hide()
        set_text(self.continue_button, self.tr("check.continue"))
        for label in (
            self.model_label,
            self.android_label,
            self.build_label,
            self.battery_label,
            self.connection_label,
        ):
            label.setText(self.tr("common.not_available"))

    def _probe_succeeded(self, result: object) -> None:
        if not isinstance(result, ProbeData):
            self._show_error("check.failed")
            return

        self._probe = result
        self.context.last_probe = result
        self._show_probe_details(result)
        self._render_hints()
        # The version is known now (read by the probe worker): only then may
        # the hints call start.
        self._fetch_hints()
        # An older sidecar has no ads path: no ads choice, and a phone without
        # a profile gets the old stop screen with the skill link. The common
        # path and Android 6-7 need CLI 0.6.0 (wave B).
        wave_a = self.context.wave_a
        wave_b = wave_a and self.context.wave_b
        decision = decide_support(result, wave_a=wave_a, wave_b=wave_b)
        if not decision.allowed:
            self._block(decision)
            return

        self.identified.emit(result)
        self.untested_label.setVisible(decision.untested_android)
        self._reset_ack()
        self.ack_box.setVisible(decision.untested_android)
        if wave_a:
            self._show_ads_choice()
        if wave_b:
            self._show_common_choice()
        # No profile: the ads path (and, with wave B, the common path) only.
        if decision.reason in ("ads_only", "no_profile"):
            return

        profile_ids = decision.profile_ids
        if not profile_ids:
            self._show_error("check.failed")
            return
        if decision.verification == "documented":
            self._show_profile_choice(profile_ids, documented=True)
            return
        if not wave_a and len(profile_ids) == 1:
            # Pre-wave-A (0.3.0): a single device profile advances by itself.
            self._advance(result, profile_ids[0])
            return
        self._show_profile_choice(profile_ids)

    def _probe_failed(self, error: object) -> None:
        logging.getLogger(LOGGER_NAME).warning(
            "device probe failed: %s", type(error).__name__
        )
        self._fetch_hints()
        self._show_error("check.failed")

    def _probe_finished(self) -> None:
        self._set_busy(False)

    def _advance(
        self, probe: ProbeData, profile_id: str, verification: str | None = None
    ) -> None:
        session = self.context.session
        serial = session.serial
        transport = session.transport
        if not isinstance(serial, str) or not serial.strip() or transport is None:
            self._show_error("check.failed")
            return

        mode = verification or self._verification
        try:
            # Keep the transport and serial pinned by Connect, then complete the
            # exact device record before the backup step can be reached.
            session.connected(serial, transport, probe, profile_id, mode)
            session.checked(probe, profile_id)
        except (SessionError, ValueError, TypeError):
            self._show_error("check.failed")
            return

        self._completed = True
        self._clear_error()
        self._go("backup")

    def _advance_ads(self, probe: ProbeData) -> None:
        session = self.context.session
        serial = session.serial
        transport = session.transport
        if not isinstance(serial, str) or not serial.strip() or transport is None:
            self._show_error("check.failed")
            return
        try:
            session.connected(serial, transport, probe, None, "device", path="ads")
            session.checked(probe)
        except (SessionError, ValueError, TypeError):
            self._show_error("check.failed")
            return

        self._completed = True
        self._clear_error()
        self._go("backup")

    def _advance_common(self, probe: ProbeData) -> None:
        session = self.context.session
        serial = session.serial
        transport = session.transport
        if not isinstance(serial, str) or not serial.strip() or transport is None:
            self._show_error("check.failed")
            return
        try:
            session.connected(serial, transport, probe, None, "device", path="common")
            session.checked(probe)
        except (SessionError, ValueError, TypeError):
            self._show_error("check.failed")
            return

        self._completed = True
        self._clear_error()
        self._go("backup")

    def _reset_ack(self) -> None:
        self.ack_box.blockSignals(True)
        self.ack_box.setChecked(False)
        self.ack_box.blockSignals(False)
        self.ack_box.hide()

    @property
    def _ack_missing(self) -> bool:
        """True on Android 6-7 until the person ticks the acknowledgement."""
        return not self.ack_box.isHidden() and not self.ack_box.isChecked()

    def _ack_toggled(self, checked: bool) -> None:
        self._update_choice_enabled()
        self._update_continue_enabled()

    def _update_choice_enabled(self) -> None:
        allowed = not self._ack_missing
        self.ads_button.setEnabled(allowed)
        self.common_button.setEnabled(allowed)

    def _show_ads_choice(self) -> None:
        self.ads_card.show()
        self._update_choice_enabled()

    def _show_common_choice(self) -> None:
        self.common_card.show()
        self._update_choice_enabled()

    def _continue_with_ads(self, checked: bool = False) -> None:
        if self._busy or self._ack_missing or not isinstance(self._probe, ProbeData):
            return
        self._advance_ads(self._probe)

    def _continue_with_common(self, checked: bool = False) -> None:
        if self._busy or self._ack_missing or not isinstance(self._probe, ProbeData):
            return
        self._advance_common(self._probe)

    def _block(self, decision: SupportedDecision) -> None:
        self.blocked_reason = decision.reason
        self.blocked_decision = decision
        self.blocked_link = decision.link or SAFETY_DOCS_URL
        try:
            self.context.session.blocked(decision)
        except (SessionError, ValueError, TypeError):
            self._show_error("check.failed")
            return

        self._completed = True
        self._clear_error()
        self._go("blocked")

    def _show_profile_choice(
        self, profile_ids: tuple[str, ...], *, documented: bool = False
    ) -> None:
        self._verification = "documented" if documented else "device"
        self.documented_label.setVisible(documented)
        set_text(
            self.continue_button,
            self.tr(
                "check.continue_documented" if documented else "check.continue"
            )
        )

        self.profile_combo.blockSignals(True)
        self.profile_combo.clear()
        self.profile_combo.addItem(self.tr("check.choose_profile"), None)
        placeholder = self.profile_combo.model().item(0)
        if placeholder is not None:
            placeholder.setEnabled(False)
        for profile_id in profile_ids:
            self.profile_combo.addItem(profile_id, profile_id)
        # Nothing auto-advances: the person picks the ads path or the profile
        # review. A single match is preselected so the second choice is one
        # click away.
        self.profile_combo.setCurrentIndex(1 if len(profile_ids) == 1 else 0)
        self.profile_combo.blockSignals(False)

        wave_a = self.context.wave_a
        self.or_profile_label.setVisible(wave_a)
        self.continue_button.setProperty("primary", not wave_a)
        style = self.continue_button.style()
        style.unpolish(self.continue_button)
        style.polish(self.continue_button)
        self.profile_label.show()
        self.profile_combo.show()
        self.continue_button.show()
        self._update_continue_enabled()

    def _profile_changed(self, index: int) -> None:
        self._update_continue_enabled()

    def _update_continue_enabled(self) -> None:
        profile_id = self.profile_combo.currentData()
        self.continue_button.setEnabled(
            not self._busy
            and not self._ack_missing
            and isinstance(profile_id, str)
            and bool(profile_id.strip())
            and self._probe is not None
        )

    def _continue_with_profile(self, checked: bool = False) -> None:
        profile_id = self.profile_combo.currentData()
        if not isinstance(profile_id, str) or not profile_id.strip():
            return
        if self._ack_missing:
            return
        if not isinstance(self._probe, ProbeData):
            self._show_error("check.failed")
            return
        self._advance(self._probe, profile_id, self._verification)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        if busy:
            self._clear_error()
            self.busy_label.setText(self.tr("check.running"))
            self.busy_label.show()
            self.retry_button.hide()
            self.profile_label.hide()
            self.profile_combo.hide()
            self.continue_button.hide()
            self.documented_label.hide()
            self.untested_label.hide()
            self._reset_ack()
            self.ads_card.hide()
            self.common_card.hide()
            self.or_profile_label.hide()
            self.hints_card.hide()
        else:
            self.busy_label.hide()
        self._update_continue_enabled()

    def _show_error(self, key: str) -> None:
        self._error_key = key
        self.error_label.setText(self.tr(key))
        self.error_label.show()
        self.retry_button.show()

    def _clear_error(self) -> None:
        self._error_key = None
        self.error_label.clear()
        self.error_label.hide()

    def hint_text(self, hint: Hint) -> str:
        """The app's own words for a known hint code, the CLI text otherwise."""
        key = f"hint.{hint.code}"
        if self.context.translator.has(key):
            return self.tr(key)
        return hint.message

    def _render_hints(self) -> None:
        """Show the brand hints the connect step reported, in plain words."""
        for label in self.hint_labels:
            self.hints_layout.removeWidget(label)
            label.setParent(None)
            label.deleteLater()
        self.hint_labels = []
        hints = tuple(self.context.session.hints)
        set_text(self.hints_title_label, self.tr("check.hints_title"))
        self.hints_title_label.setAccessibleName(self.hints_title_label.text())
        for index, hint in enumerate(hints):
            label = QLabel(f"• {self.hint_text(hint)}", self.hints_card)
            label.setObjectName(f"check_hint_{index}")
            label.setProperty("role", "body")
            label.setWordWrap(True)
            label.setAccessibleName(label.text())
            self.hints_layout.addWidget(label)
            self.hint_labels.append(label)
        self.hints_card.setVisible(bool(hints) and self._probe is not None)

    def _show_probe_details(self, probe: ProbeData) -> None:
        model = " ".join(part for part in (probe.brand, probe.model) if part)
        self.model_label.setText(
            f"{model} ({probe.device})" if probe.device else model
        )
        self.android_label.setText(
            f"{probe.android} (SDK {probe.sdk})" if probe.android else ""
        )
        self.build_label.setText(probe.build)
        level = probe.battery.get("level")
        if isinstance(level, (int, float)) and not isinstance(level, bool):
            self.battery_label.setText(f"{int(level)}%")
        else:
            self.battery_label.setText(self.tr("common.not_available"))
        transport = self.context.session.transport
        if transport is Transport.USB:
            self.connection_label.setText(self.tr("check.transport_usb"))
        elif transport is Transport.WIFI:
            self.connection_label.setText(self.tr("check.transport_wifi"))
        else:
            self.connection_label.setText(self.tr("common.not_available"))

    # ------------------------------------------------------------ translation

    def retranslate(self) -> None:
        self.title_label.setText(self.tr("check.title"))
        self.body_label.setText(self.tr("check.body"))
        self.model_caption.setText(self.tr("check.model"))
        self.android_caption.setText(self.tr("check.android"))
        self.build_caption.setText(self.tr("check.build"))
        self.battery_caption.setText(self.tr("check.battery"))
        self.connection_caption.setText(self.tr("check.connection"))
        self.profile_label.setText(self.tr("check.profile"))
        self.ads_title_label.setText(self.tr("check.ads_title"))
        self.ads_body_label.setText(self.tr("check.ads_body"))
        self.ads_button.setText(self.tr("check.ads_button"))
        self.common_title_label.setText(self.tr("check.common_title"))
        self.common_body_label.setText(self.tr("check.common_body"))
        self.common_button.setText(self.tr("check.common_button"))
        self.untested_label.setText(self.tr("check.untested_android"))
        self.ack_box.setText(self.tr("check.untested_ack"))
        self.ack_box.setAccessibleName(self.ack_box.text())
        self.or_profile_label.setText(self.tr("check.or_profile"))
        self.continue_button.setText(
            self.tr(
                "check.continue_documented"
                if self._verification == "documented"
                else "check.continue"
            )
        )
        self.documented_label.setText(self.tr("check.documented_warning"))
        self.retry_button.setText(self.tr("check.retry"))
        self.busy_label.setText(self.tr("check.running"))
        if self.profile_combo.count():
            self.profile_combo.setItemText(0, self.tr("check.choose_profile"))
        if self._error_key is not None:
            self.error_label.setText(self.tr(self._error_key))
        if isinstance(self._probe, ProbeData):
            self._show_probe_details(self._probe)
        self._render_hints()

        self.title_label.setAccessibleName(self.title_label.text())
        self.body_label.setAccessibleName(self.body_label.text())
        self.profile_label.setAccessibleName(self.profile_label.text())
        self.profile_combo.setAccessibleName(self.profile_label.text())
        self.continue_button.setAccessibleName(self.continue_button.text())
        self.ads_title_label.setAccessibleName(self.ads_title_label.text())
        self.ads_body_label.setAccessibleName(self.ads_body_label.text())
        self.ads_button.setAccessibleName(self.ads_button.text())
        self.common_title_label.setAccessibleName(self.common_title_label.text())
        self.common_body_label.setAccessibleName(self.common_body_label.text())
        self.common_button.setAccessibleName(self.common_button.text())
        self.untested_label.setAccessibleName(self.untested_label.text())
        self.or_profile_label.setAccessibleName(self.or_profile_label.text())
        self.retry_button.setAccessibleName(self.retry_button.text())


__all__ = ["CheckPage"]
