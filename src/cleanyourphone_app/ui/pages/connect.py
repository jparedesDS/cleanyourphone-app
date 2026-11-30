"""Connect a phone over Wi-Fi (Android 11+) with a USB fallback.

The pairing code is read from the phone, handed to ``adb pair`` once and then
cleared from the field. It is never written to a page attribute, the session or
a log. Wi-Fi is the primary path for Android 11 and newer; USB works on every
supported version and stays available when pairing fails.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtCore import QRegularExpression, Qt, Signal
from PySide6.QtGui import QHideEvent, QRegularExpressionValidator
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from cleanyourphone_app.domain.models import ConnectEvent
from cleanyourphone_app.domain.session import SessionError, Transport
from cleanyourphone_app.domain.support import CONNECT_GUIDE_URL
from cleanyourphone_app.services.adb import AdbInfo, DeviceEntry
from cleanyourphone_app.services.adb_wifi import (
    MdnsService,
    MdnsServices,
    WifiConnector,
    WifiError,
)
from cleanyourphone_app.ui.pages.base import Page
from cleanyourphone_app.ui.widgets.qr_view import QrView
from cleanyourphone_app.ui.workers import BackgroundCall

if TYPE_CHECKING:
    from cleanyourphone_app.ui.app import AppContext

_CODE_PATTERN = re.compile(r"[0-9]{6}\Z")

_TAB_QR, _TAB_CODE, _TAB_USB = 0, 1, 2
# Wireless debugging (QR pairing) needs Android 11.
WIRELESS_DEBUGGING_SDK = 30
# USB diagnoses the CLI reports while it keeps polling. They are "do this on the
# phone" prompts, not failures: the run only ends on connected / timeout / etc.
_USB_DIAGNOSIS_EVENTS = frozenset(
    {
        "usb_unauthorized",
        "usb_offline",
        "usb_no_permission",
        "usb_debugging_off",
        "usb_driver_missing",
        "usb_not_seen",
    }
)
# Events that only report progress; anything else ends the run.
_PROGRESS_EVENTS = frozenset(
    {"qr", "waiting_scan", "paired", "usb_waiting", "code_waiting", "choose_method"}
) | _USB_DIAGNOSIS_EVENTS
# Events shown with the dedicated copy the app already had or that say "go back to setup".
_EVENT_KEYS = {
    "adb_missing": "connect.adb_missing",
    "adb_too_old": "connect.event.adb_too_old",
    "multiple_devices": "connect.multiple_devices",
}
_USB_OFFER_EVENTS = frozenset({"mdns_unavailable", "pair_failed"})


def parse_endpoint(text: str) -> MdnsService | None:
    """Parse ``host:port`` from a pairing field, rejecting vague input."""
    if not isinstance(text, str):
        return None
    host, separator, port_text = text.strip().rpartition(":")
    if not separator or not host.strip() or not port_text.isdigit():
        return None
    port = int(port_text)
    if not 1 <= port <= 65535:
        return None
    return MdnsService(host=host.strip(), port=port)


def transport_for(device: DeviceEntry) -> Transport:
    """Map a parsed device row to the session transport."""
    try:
        return Transport(device.transport)
    except ValueError:
        if device.serial.startswith("adb-") or ":" in device.serial:
            return Transport.WIFI
        return Transport.USB


def _is_mdns_serial(serial: str) -> bool:
    return "._adb-tls-connect._tcp" in serial


def dedupe_online_devices(entries: list[DeviceEntry]) -> list[DeviceEntry]:
    """Collapse the IP and mDNS rows that ADB lists for the same phone.

    Wireless debugging commonly appears twice, once as ``host:port`` and once
    as an ``adb-..._adb-tls-connect._tcp`` name. Showing both makes the model
    list ambiguous. Keep the explicit host:port row because the mDNS name can
    change, but leave different models or transports as separate choices.
    """
    online: list[DeviceEntry] = []
    for entry in entries:
        if not isinstance(entry, DeviceEntry) or entry.state != "device":
            continue
        index = next(
            (
                position
                for position, seen in enumerate(online)
                if seen.model == entry.model and seen.transport == entry.transport
            ),
            None,
        )
        if index is None:
            online.append(entry)
        elif _is_mdns_serial(online[index].serial) and not _is_mdns_serial(
            entry.serial
        ):
            online[index] = entry
    return online


class ConnectPage(Page):
    """Pair by QR or code, or use USB, then hand the phone to the check page."""

    _connect_event = Signal(object)
    # Reattach mode (a stopped common round): the phone found, and "Back".
    reattached = Signal(str, object)
    reattach_cancelled = Signal()

    def __init__(self, context: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(context, parent)
        self._reattach = False
        self._services: MdnsServices | None = None
        self._error_key: str | None = None
        self._success_key: str | None = None
        self._busy = False
        self._task: str | None = None
        self._cancel = threading.Event()
        self._pending_method: str | None = None
        self._terminal_seen = False
        self._last_progress_key: str | None = None
        self._status_key: str | None = None
        self._method: str | None = None
        self._call = BackgroundCall(self)
        self._connect_event.connect(self._on_connect_event)
        self._call.succeeded.connect(self._task_succeeded)
        self._call.failed.connect(self._task_failed)
        self._call.finished.connect(self._task_finished)
        self._build_ui()
        self.retranslate()

    @property
    def busy(self) -> bool:
        return self._busy

    # ------------------------------------------------------------------ build

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("connect_scroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )

        content = QWidget(self.scroll)
        content.setObjectName("connect_content")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(52, 26, 52, 26)
        layout.setSpacing(10)

        self.title_label = QLabel(self)
        self.title_label.setProperty("role", "title")
        self.title_label.setWordWrap(True)

        self.body_label = QLabel(self)
        self.body_label.setProperty("role", "body")
        self.body_label.setWordWrap(True)

        self.help_label = QLabel(self)
        self.help_label.setProperty("role", "muted")
        self.help_label.setWordWrap(True)
        self.help_label.setTextFormat(Qt.TextFormat.RichText)
        self.help_label.setOpenExternalLinks(True)
        self.help_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextBrowserInteraction
        )

        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("ConnectTabs")
        self.tabs.addTab(self._build_qr_tab(), "")
        self.tabs.addTab(self._build_wifi_tab(), "")
        self.tabs.addTab(self._build_usb_tab(), "")
        self._apply_android_version()

        self.status_label = QLabel(self)
        self.status_label.setProperty("role", "body")
        self.status_label.setWordWrap(True)
        self.status_label.hide()

        self.busy_label = QLabel(self)
        self.busy_label.setProperty("role", "muted")
        self.busy_label.setWordWrap(True)
        self.busy_label.hide()

        self.error_label = QLabel(self)
        self.error_label.setProperty("role", "error")
        self.error_label.setWordWrap(True)
        self.error_label.hide()

        self.success_label = QLabel(self)
        self.success_label.setProperty("role", "success")
        self.success_label.setWordWrap(True)
        self.success_label.hide()

        self.stop_button = QPushButton(self)
        self.stop_button.setObjectName("stop_button")
        self.stop_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stop_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.stop_button.clicked.connect(self._stop)
        self.stop_button.hide()

        self.retry_button = QPushButton(self)
        self.retry_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.retry_button.clicked.connect(self._retry)
        self.retry_button.hide()

        self.usb_fallback_button = QPushButton(self)
        self.usb_fallback_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.usb_fallback_button.clicked.connect(
            lambda checked=False: self.select_tab("usb")
        )
        self.usb_fallback_button.hide()

        failure_row = QHBoxLayout()
        failure_row.setContentsMargins(0, 0, 0, 0)
        failure_row.setSpacing(10)
        failure_row.addWidget(self.stop_button)
        failure_row.addWidget(self.retry_button)
        failure_row.addWidget(self.usb_fallback_button)
        failure_row.addStretch(1)

        for label in (
            self.body_label,
            self.help_label,
            self.wifi_steps_label,
            self.usb_steps_label,
            self.busy_label,
            self.status_label,
            self.qr_steps_label,
            self.error_label,
            self.success_label,
        ):
            label.setMinimumWidth(0)
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        layout.addWidget(self.title_label)
        layout.addWidget(self.body_label)
        layout.addWidget(self.help_label)
        layout.addWidget(self.tabs, 1)
        layout.addWidget(self.busy_label)
        layout.addWidget(self.status_label)
        layout.addWidget(self.error_label)
        layout.addWidget(self.success_label)
        layout.addLayout(failure_row)

        self.reattach_back_button = QPushButton(content)
        self.reattach_back_button.setObjectName("connect_reattach_back_button")
        self.reattach_back_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reattach_back_button.clicked.connect(self._cancel_reattach)
        self.reattach_back_button.hide()
        layout.addWidget(self.reattach_back_button)

        self.scroll.setWidget(content)
        outer.addWidget(self.scroll)

    def _build_qr_tab(self) -> QWidget:
        tab = QWidget(self)
        tab.setObjectName("ConnectQrTab")
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        self.qr_steps_label = QLabel(tab)
        self.qr_steps_label.setProperty("role", "body")
        self.qr_steps_label.setWordWrap(True)

        self.qr_view = QrView(tab)
        self.qr_view.setObjectName("qr_view")
        self.qr_view.hide()

        self.qr_start_button = QPushButton(tab)
        self.qr_start_button.setObjectName("qr_start_button")
        self.qr_start_button.setProperty("primary", True)
        self.qr_start_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.qr_start_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.qr_start_button.clicked.connect(self._start_qr)

        layout.addWidget(self.qr_steps_label)
        layout.addWidget(self.qr_view, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(self.qr_start_button, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addStretch(1)
        return tab

    def _build_wifi_tab(self) -> QWidget:
        tab = QWidget(self)
        tab.setObjectName("ConnectWifiTab")
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        self.wifi_steps_label = QLabel(tab)
        self.wifi_steps_label.setProperty("role", "body")
        self.wifi_steps_label.setWordWrap(True)

        self.ip_label = QLabel(tab)
        self.ip_field = QLineEdit(tab)
        self.ip_field.setObjectName("pairing_ip")

        self.code_label = QLabel(tab)
        self.code_field = QLineEdit(tab)
        self.code_field.setObjectName("pairing_code")
        self.code_field.setMaxLength(6)
        self.code_field.setEchoMode(QLineEdit.EchoMode.Password)
        self.code_field.setValidator(
            QRegularExpressionValidator(QRegularExpression(r"[0-9]{0,6}"), self)
        )

        self.discover_button = QPushButton(tab)
        self.discover_button.setObjectName("discover_button")
        self.discover_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.discover_button.clicked.connect(self.discover)

        self.connect_button = QPushButton(tab)
        self.connect_button.setObjectName("connect_button")
        self.connect_button.setProperty("primary", True)
        self.connect_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.connect_button.clicked.connect(self._connect_wifi)

        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(10)
        buttons.addWidget(self.discover_button)
        buttons.addWidget(self.connect_button)
        buttons.addStretch(1)

        layout.addWidget(self.wifi_steps_label)
        layout.addWidget(self.ip_label)
        layout.addWidget(self.ip_field)
        layout.addWidget(self.code_label)
        layout.addWidget(self.code_field)
        layout.addLayout(buttons)
        layout.addStretch(1)
        return tab

    def _build_usb_tab(self) -> QWidget:
        tab = QWidget(self)
        tab.setObjectName("ConnectUsbTab")
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        self.usb_steps_label = QLabel(tab)
        self.usb_steps_label.setProperty("role", "body")
        self.usb_steps_label.setWordWrap(True)

        self.device_label = QLabel(tab)
        self.device_label.hide()

        self.device_combo = QComboBox(tab)
        self.device_combo.setObjectName("device_combo")
        self.device_combo.hide()

        self.usb_connect_button = QPushButton(tab)
        self.usb_connect_button.setObjectName("usb_connect_button")
        self.usb_connect_button.setProperty("primary", True)
        self.usb_connect_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.usb_connect_button.clicked.connect(self._connect_usb)

        layout.addWidget(self.usb_steps_label)
        layout.addWidget(self.device_label)
        layout.addWidget(self.device_combo)
        layout.addWidget(self.usb_connect_button)
        layout.addStretch(1)
        return tab

    # ---------------------------------------------------------------- helpers

    def start_reattach(self) -> None:
        """Find the phone of a stopped round again (after a restart).

        The next phone Connect finds is reported with ``reattached`` instead
        of being recorded in the session and sent to Check: the round's page
        first checks that it is the same phone.
        """
        self._reattach = True
        self.next_page = None
        self.reattach_back_button.show()

    def _cancel_reattach(self, checked: bool = False) -> None:
        """Back to the stopped round without a phone."""
        if not self._reattach:
            return
        self._cancel_connect()
        self._reattach = False
        self.reattach_back_button.hide()
        self.reattach_cancelled.emit()

    def select_tab(self, mode: str) -> None:
        """Show the Wi-Fi QR (0), Wi-Fi code (1) or USB (2) tab."""
        if mode == "usb":
            self.tabs.setCurrentIndex(_TAB_USB)
        elif mode == "wifi":
            self.tabs.setCurrentIndex(_TAB_QR)
        elif mode == "code":
            self.tabs.setCurrentIndex(_TAB_CODE)

    def _connector(self) -> WifiConnector | None:
        if self.context.wifi is not None:
            return self.context.wifi
        info = self.context.locate_adb()
        if info is None:
            return None
        connector = WifiConnector(info)
        self.context.wifi = connector
        return connector

    def _adb_info(self) -> AdbInfo | None:
        return self.context.adb_info or self.context.locate_adb()

    def _record(
        self, serial: str, transport: Transport, hints: tuple | None = None
    ) -> bool:
        if self._reattach:
            # Nothing is recorded yet: the round checks the phone first.
            return True
        try:
            self.context.session.attach(serial, transport)
            self.context.cli.set_serial(serial)
            if hints is not None:
                # Without a `connected` event the Check page asks the CLI.
                self.context.session.set_hints(hints)
        except (SessionError, ValueError, TypeError):
            self._show_error("connect.failed")
            return False
        return True

    def _show_error(self, key: str) -> None:
        self._error_key = key
        self._success_key = None
        self.error_label.setText(self.tr(key))
        self.error_label.show()
        self.success_label.hide()

    def _show_success(self, key: str) -> None:
        self._success_key = key
        self._error_key = None
        self.error_label.hide()
        self.success_label.setText(self.tr(key))
        self.success_label.show()

    def _show_failure_controls(self, *, usb_fallback: bool = True) -> None:
        self.retry_button.show()
        self.usb_fallback_button.setVisible(usb_fallback)

    def _hide_failure_controls(self) -> None:
        self.retry_button.hide()
        self.usb_fallback_button.hide()

    def _set_busy(self, task: str | None, busy: bool) -> None:
        self._busy = busy
        self._task = task if busy else None
        for widget in (
            self.ip_field,
            self.code_field,
            self.discover_button,
            self.connect_button,
            self.usb_connect_button,
            self.qr_start_button,
            self.device_combo,
        ):
            widget.setEnabled(not busy)
        # A QR run can be replaced by USB: that button stays live and cancels it first.
        if busy and task == "connect_qr":
            self.usb_connect_button.setEnabled(True)
        self.stop_button.setVisible(busy and (task or "").startswith("connect"))
        if busy:
            self._error_key = None
            self._success_key = None
            self.error_label.hide()
            self.success_label.hide()
            self.status_label.hide()
            self.busy_label.setText(self.tr("common.loading"))
            self.busy_label.setVisible(not (task or "").startswith("connect"))
        else:
            self.busy_label.hide()

    def _start_task(self, task: str, call: Callable[[], object]) -> None:
        if self._busy or self._call.active:
            return

        self._set_busy(task, True)
        if not self._call.start(call):
            self._set_busy(None, False)

    def _task_finished(self) -> None:
        self._set_busy(None, False)
        pending, self._pending_method = self._pending_method, None
        if pending is not None:
            self._start_connect(pending)

    def _task_succeeded(self, result: object) -> None:
        if self._task == "discover":
            self._discovery_succeeded(result)
        elif self._task == "wifi_pair":
            self._pairing_succeeded(result)
        elif self._task in ("connect_qr", "connect_usb"):
            self._connect_finished(result)

    def _task_failed(self, error: object) -> None:
        if self._task in ("connect_qr", "connect_usb"):
            self._clear_qr()
            self._show_error("connect.failed")
            self._show_failure_controls(usb_fallback=self._task == "connect_qr")
        elif self._task == "wifi_pair":
            self._show_error("connect.pairing_failed")
            self._show_failure_controls()
        else:
            self._show_error("connect.failed")
            self._show_failure_controls()

    # ---------------------------------------------------------------- actions

    def discover(self) -> None:
        """Ask ADB for the pairing and connect endpoints near this PC."""
        if self._busy:
            return
        connector = self._connector()
        if connector is None:
            self._show_error("connect.adb_missing")
            self._show_failure_controls()
            return

        self._start_task("discover", connector.discover)

    def _discovery_succeeded(self, services: object) -> None:
        if not isinstance(services, MdnsServices):
            self._show_error("connect.failed")
            self._show_failure_controls()
            return

        self._services = services
        endpoint = services.pairing or services.connect
        if endpoint is None:
            self._show_error("connect.no_devices")
            self._show_failure_controls()
            return

        self.ip_field.setText(str(endpoint))
        self._hide_failure_controls()
        self._show_success("connect.waiting")

    def _retry(self) -> None:
        index = self.tabs.currentIndex()
        if index == _TAB_USB:
            self._hide_failure_controls()
            self._connect_usb()
        elif index == _TAB_QR:
            self._hide_failure_controls()
            self._start_qr()
        else:
            self._retry_pairing()

    def _retry_pairing(self) -> None:
        self.select_tab("code")
        self._hide_failure_controls()
        self.code_field.setFocus()

    def _connect_wifi(self) -> None:
        if self._busy:
            return
        code = self.code_field.text().strip()
        if _CODE_PATTERN.fullmatch(code) is None:
            self._show_error("connect.invalid_code")
            self._show_failure_controls()
            return

        address = self.ip_field.text().strip()
        pairing = parse_endpoint(address) if address else None
        if address and pairing is None:
            self._show_error("connect.invalid_address")
            self._show_failure_controls()
            return

        connector = self._connector()
        if connector is None:
            self._show_error("connect.adb_missing")
            self._show_failure_controls()
            return

        services = self._services
        handoff_code = code

        def call():
            found = services
            if found is None or found.connect is None:
                found = connector.discover()
            endpoint = pairing or found.pairing
            if endpoint is None or found.connect is None:
                raise WifiError("the pairing or connect endpoint was not found")
            serial = connector.pair_and_connect(
                handoff_code, endpoint, found.connect
            )
            return found, serial

        # The field is cleared at the handoff; only the worker closure holds the
        # code until adb pair returns, and the page never keeps or logs it.
        self.code_field.clear()
        self._start_task("wifi_pair", call)

    def _pairing_succeeded(self, result: object) -> None:
        if not isinstance(result, tuple) or len(result) != 2:
            self._show_error("connect.pairing_failed")
            self._show_failure_controls()
            return
        services, serial = result
        if (
            not isinstance(services, MdnsServices)
            or not isinstance(serial, str)
            or not serial.strip()
        ):
            self._show_error("connect.pairing_failed")
            self._show_failure_controls()
            return

        self._services = services
        if not self._record(serial, Transport.WIFI):
            self._show_failure_controls()
            return
        self._hide_failure_controls()
        self._show_success("connect.connected")
        if self._finish_reattach(serial, Transport.WIFI):
            return
        self._go("check")

    def _finish_reattach(self, serial: str, transport: Transport) -> bool:
        if not self._reattach:
            return False
        self._reattach = False
        self.reattach_back_button.hide()
        self.reattached.emit(serial, transport)
        return True

    def _connect_usb(self) -> None:
        if self._busy and self._task == "connect_qr":
            self._cancel_connect()
            self._pending_method = "usb"
            return
        self._start_connect("usb")

    def _stop(self) -> None:
        self._cancel_connect()

    def _start_qr(self) -> None:
        self._start_connect("qr")

    def _start_connect(self, method: str) -> None:
        if self._busy or self._call.active:
            return
        self._cancel = threading.Event()
        cancel = self._cancel
        self._terminal_seen = False
        self._last_progress_key = None
        self._method = method
        self._hide_failure_controls()
        self._clear_qr()
        emit = self._connect_event.emit

        def call() -> int:
            return self.context.cli.connect(method, emit, cancel)

        self._start_task(f"connect_{method}", call)
        if self._task is not None:
            key = "connect.qr_waiting" if method == "qr" else "connect.usb_check"
            self._set_status(key)

    def _set_status(self, key: str | None) -> None:
        self._status_key = key
        if key is None:
            self.status_label.hide()
            return
        self.status_label.setText(self.tr(key))
        self.status_label.show()

    def _clear_qr(self) -> None:
        self.qr_view.set_modules(None)
        self.qr_view.hide()

    def _cancel_connect(self) -> None:
        self._pending_method = None
        self._cancel.set()
        self._clear_qr()

    def _on_connect_event(self, event: object) -> None:
        if (
            not isinstance(event, ConnectEvent)
            or self._task is None
            or self._cancel.is_set()
        ):
            return
        code = event.event
        key = _EVENT_KEYS.get(code, f"connect.event.{code}")
        if code == "timeout":
            # Ending after a USB diagnosis: that diagnosis is the useful answer.
            last = self._last_progress_key or ""
            if last.removeprefix("connect.event.") in _USB_DIAGNOSIS_EVENTS:
                key = last
            elif self._method == "usb":
                # The cable is already in: do not suggest one.
                key = "connect.event.timeout_usb"
        if code not in _PROGRESS_EVENTS:
            self._terminal_seen = True
        if code == "qr":
            self.qr_view.set_modules(event.modules)
            self.qr_view.setVisible(self.qr_view.modules is not None)
            self._set_status(key)
        elif code in _PROGRESS_EVENTS:
            if code == "paired":
                self._clear_qr()
            self._last_progress_key = key
            self._set_status(key)
        elif code == "connected":
            self._clear_qr()
            self._set_status(None)
            self._connected(event)
        elif code == "multiple_devices":
            self._clear_qr()
            self._set_status(None)
            self._choose_device(event)
        else:
            self._clear_qr()
            self._set_status(None)
            self._show_error(key)
            self._show_failure_controls(
                usb_fallback=self._method == "qr" and code in _USB_OFFER_EVENTS
            )

    def _connected(self, event: ConnectEvent) -> None:
        serial = (event.serial or "").strip()
        if not serial:
            self._show_error("connect.failed")
            self._show_failure_controls(usb_fallback=False)
            return
        try:
            transport = Transport(event.transport or "")
        except ValueError:
            transport = Transport.WIFI if self._method == "qr" else Transport.USB
        self._finish_connected(serial, transport, event.hints)

    def _finish_connected(
        self, serial: str, transport: Transport, hints: tuple | None = None
    ) -> None:
        if not self._record(serial, transport, hints):
            self._show_failure_controls(usb_fallback=False)
            return
        self.device_label.hide()
        self.device_combo.hide()
        self._hide_failure_controls()
        self._show_success("connect.connected")
        if self._finish_reattach(serial, transport):
            return
        self._go("check")

    def _choose_device(self, event: ConnectEvent) -> None:
        entries = [
            DeviceEntry(
                serial=str(item.get("serial", "")),
                state="device",
                model=item.get("model") or None,
                transport=str(item.get("transport") or "usb"),
            )
            for item in event.devices
            if isinstance(item, dict) and item.get("serial")
        ]
        online = dedupe_online_devices(entries)
        if len(online) == 1:
            self._finish_connected(online[0].serial, transport_for(online[0]))
            return
        selected = self.device_combo.currentData()
        chosen = next(
            (e for e in online if selected is not None and e.serial == selected),
            None,
        )
        if chosen is not None:
            self._finish_connected(chosen.serial, transport_for(chosen))
            return
        self._populate_devices(online)
        self.select_tab("usb")
        self.device_label.show()
        self.device_combo.show()
        self._show_error("connect.multiple_devices")

    def _connect_finished(self, result: object) -> None:
        self._clear_qr()
        self._set_status(None)
        if result == -1:
            if self._pending_method is None and self.isVisible():
                self._set_status("connect.event.interrupted")
                self._show_failure_controls(usb_fallback=self._method == "qr")
            return
        if self._terminal_seen or self.next_page == "check":
            return
        if result == 130:
            self._set_status("connect.event.interrupted")
            return
        # The run ended while still waiting: the last "do this" prompt is now the
        # answer. Otherwise exit 2 with no event, or anything unexpected.
        last = self._last_progress_key
        if last is not None and last.removeprefix("connect.event.") in _USB_DIAGNOSIS_EVENTS:
            self._show_error(last)
            self._show_failure_controls(usb_fallback=False)
            return
        self._show_error("connect.failed")
        self._show_failure_controls(usb_fallback=False)

    def _populate_devices(self, online: list[DeviceEntry]) -> None:
        previous = self.device_combo.currentData()
        self.device_combo.blockSignals(True)
        self.device_combo.clear()
        self.device_combo.addItem(self.tr("connect.choose_device"), None)
        placeholder = self.device_combo.model().item(0)
        if placeholder is not None:
            placeholder.setEnabled(False)
        for entry in online:
            label = entry.model or entry.serial
            self.device_combo.addItem(
                f"{label} · {entry.transport.upper()}", entry.serial
            )
        self.device_combo.setCurrentIndex(0)
        if previous is not None:
            index = self.device_combo.findData(previous)
            if index > 0:
                self.device_combo.setCurrentIndex(index)
        self.device_combo.blockSignals(False)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        self._apply_android_version()

    def _apply_android_version(self) -> None:
        """Hide the QR tab on a phone below Android 11; USB is the default.

        Wireless debugging pairing needs Android 11 (SDK 30). Only a wave B
        sidecar (Android 6-7 support) and a known probe change anything.
        """
        probe = self.context.last_probe
        old = (
            self.context.wave_b
            and probe is not None
            and 0 < probe.sdk < WIRELESS_DEBUGGING_SDK
        )
        was_visible = self.tabs.isTabVisible(_TAB_QR)
        self.tabs.setTabVisible(_TAB_QR, not old)
        if old and was_visible:
            # Qt would move to the Wi-Fi code tab; USB is the default here.
            self.tabs.setCurrentIndex(_TAB_USB)

    def hideEvent(self, event: QHideEvent) -> None:  # noqa: N802 - Qt API
        # Leaving the page (not minimising the window) stops pairing and drops the QR.
        if not event.spontaneous():
            self._cancel_connect()
        super().hideEvent(event)

    def shutdown(self) -> None:
        """Cancel a pairing run and wait briefly for an active service call."""
        self._cancel_connect()
        self._call.shutdown(5000)

    # ------------------------------------------------------------ translation

    def retranslate(self) -> None:
        self.reattach_back_button.setText(self.tr("common.back"))
        self.reattach_back_button.setAccessibleName(self.tr("common.back"))
        self.title_label.setText(self.tr("connect.title"))
        self.body_label.setText(self.tr("connect.body"))
        self.help_label.setText(
            f'<a href="{CONNECT_GUIDE_URL}" style="color:#A78BFA;">'
            f"{self.tr('connect.help')}</a>"
        )
        self.tabs.setTabText(_TAB_QR, self.tr("connect.qr_title"))
        self.tabs.setTabText(_TAB_CODE, self.tr("connect.code_title"))
        self.tabs.setTabText(_TAB_USB, self.tr("connect.usb_title"))

        self.qr_steps_label.setText(self.tr("connect.qr_steps"))
        self.qr_start_button.setText(self.tr("connect.qr_start"))
        self.qr_view.setAccessibleName(self.tr("connect.qr_alt"))
        self.qr_view.setAccessibleDescription(self.tr("connect.event.qr"))
        if self._status_key is not None:
            self.status_label.setText(self.tr(self._status_key))

        self.wifi_steps_label.setText(self.tr("connect.wifi_steps"))
        self.ip_label.setText(self.tr("connect.pairing_ip"))
        self.ip_field.setPlaceholderText(self.tr("connect.pairing_ip_placeholder"))
        self.code_label.setText(self.tr("connect.pairing_code"))
        self.discover_button.setText(self.tr("connect.discover"))
        self.connect_button.setText(self.tr("connect.connect"))

        self.usb_steps_label.setText(self.tr("connect.usb_steps"))
        self.device_label.setText(self.tr("connect.choose_device"))
        self.usb_connect_button.setText(self.tr("connect.connect"))

        self.retry_button.setText(self.tr("connect.retry"))
        self.usb_fallback_button.setText(self.tr("connect.use_usb"))
        self.busy_label.setText(self.tr("common.loading"))
        if self._error_key is not None:
            self.error_label.setText(self.tr(self._error_key))
        if self._success_key is not None:
            self.success_label.setText(self.tr(self._success_key))
        if self.device_combo.count():
            self.device_combo.setItemText(0, self.tr("connect.choose_device"))

        self.title_label.setAccessibleName(self.title_label.text())
        self.body_label.setAccessibleName(self.body_label.text())
        self.ip_field.setAccessibleName(self.ip_label.text())
        self.code_field.setAccessibleName(self.code_label.text())
        self.discover_button.setAccessibleName(self.discover_button.text())
        self.connect_button.setAccessibleName(self.connect_button.text())
        self.usb_connect_button.setAccessibleName(self.usb_connect_button.text())
        self.stop_button.setText(self.tr("connect.stop"))
        self.stop_button.setAccessibleName(self.stop_button.text())
        self.qr_start_button.setAccessibleName(self.qr_start_button.text())
        self.retry_button.setAccessibleName(self.retry_button.text())
        self.usb_fallback_button.setAccessibleName(self.usb_fallback_button.text())


__all__ = ["ConnectPage", "parse_endpoint", "transport_for"]
