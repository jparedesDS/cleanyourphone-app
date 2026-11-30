"""Welcome and connection pages: Wi-Fi pairing, USB fallback and auto-skip."""

import logging
import threading
from pathlib import Path

import pytest

from PySide6.QtCore import Qt

from cleanyourphone_app.domain.models import CONNECT_EVENTS, ConnectEvent
from cleanyourphone_app.domain.session import SessionState, Transport
from cleanyourphone_app.domain.support import CONNECT_GUIDE_URL
from cleanyourphone_app.i18n.translator import Translator
from cleanyourphone_app.services.cli import CliClient, CliError
from cleanyourphone_app.services.adb import AdbError, AdbInfo, DeviceEntry
from cleanyourphone_app.services.adb_wifi import MdnsService, MdnsServices, WifiError
from cleanyourphone_app.ui.app import AppContext
from cleanyourphone_app.ui.main_window import MainWindow
from cleanyourphone_app.ui.pages.connect import ConnectPage, dedupe_online_devices
from cleanyourphone_app.ui.pages.welcome import WelcomePage

PAIRING = MdnsService("192.168.1.42", 37123)
CONNECT = MdnsService("192.168.1.42", 37099)
WIFI_SERIAL = "adb-ABC._adb-tls-connect._tcp."
USB_DEVICE = DeviceEntry(
    serial="usb-1", state="device", model="Pixel_8", transport="usb"
)


class FakeLocator:
    def __init__(self, *, info=None, accepted=None, cache_dir="C:/cache"):
        self.info = info
        self.accepted = dict(accepted or {})
        self.cache_dir = cache_dir
        self.find_calls = 0
        self.accept_calls = []

    def find(self):
        self.find_calls += 1
        return self.info

    def accept(self, path):
        candidate = Path(path)
        self.accept_calls.append(candidate)
        return self.accepted.get(candidate)


class DeviceLister:
    def __init__(self, entries=(), error=None, *, started=None, release=None):
        self.entries = list(entries)
        self.error = error
        self.calls = []
        self.started = started
        self.release = release

    def __call__(self, info):
        self.calls.append(info)
        if self.started is not None:
            self.started.set()
        if self.release is not None:
            self.release.wait(2)
        if self.error is not None:
            raise self.error
        return list(self.entries)


class FakeWifi:
    """Duck-typed WifiConnector that records the pair request."""

    def __init__(
        self,
        *,
        services=None,
        serial=WIFI_SERIAL,
        error=None,
        discover_started=None,
        discover_release=None,
        pair_started=None,
        pair_release=None,
    ):
        self.services = services or MdnsServices(pairing=PAIRING, connect=CONNECT)
        self.serial = serial
        self.error = error
        self.discover_calls = 0
        self.pair_calls = []
        self._discover_started = discover_started
        self._discover_release = discover_release
        self._pair_started = pair_started
        self._pair_release = pair_release

    def discover(self):
        self.discover_calls += 1
        if self._discover_started is not None:
            self._discover_started.set()
        if self._discover_release is not None:
            self._discover_release.wait(2)
        return self.services

    def pair_and_connect(self, code, pairing, connect):
        self.pair_calls.append((code, pairing, connect))
        if self._pair_started is not None:
            self._pair_started.set()
        if self._pair_release is not None:
            self._pair_release.wait(2)
        if self.error is not None:
            raise self.error
        return self.serial


class FakeCli(CliClient):
    """CliClient whose ``connect`` replays scripted events (no process)."""

    def __init__(self, script=(), *, returncode=0, started=None, release=None):
        super().__init__(("cleanyourphone",))
        self.script = list(script)
        self.returncode = returncode
        self.started = started
        self.release = release
        self.calls = []
        self.cancels = []

    def connect(self, method, on_event, cancel, timeout=135):
        self.calls.append(method)
        self.cancels.append(cancel)
        if self.started is not None:
            self.started.set()
        for event in self.script:
            on_event(event)
        if self.release is not None:
            self.release.wait(3)
        if cancel.is_set():
            return -1
        return self.returncode


class ListerCli(FakeCli):
    """USB connect backed by a DeviceLister, as the real CLI would report it."""

    def __init__(self, lister, info):
        super().__init__()
        self.lister = lister
        self.info = info

    def connect(self, method, on_event, cancel, timeout=135):
        self.calls.append(method)
        self.cancels.append(cancel)
        online = dedupe_online_devices(list(self.lister(self.info)))
        if not online:
            # The real CLI keeps polling: progress updates, then `timeout`.
            on_event(ConnectEvent("usb_waiting", "m", ""))
            on_event(ConnectEvent("usb_not_seen", "m", ""))
            on_event(ConnectEvent("timeout", "m", ""))
            return 2
        if len(online) == 1:
            e = online[0]
            on_event(
                ConnectEvent(
                    "connected", "m", "", serial=e.serial,
                    transport=e.transport, model=e.model,
                )
            )
            return 0
        on_event(
            ConnectEvent(
                "multiple_devices", "m", "",
                devices=tuple(
                    {"serial": e.serial, "model": e.model, "transport": e.transport}
                    for e in online
                ),
            )
        )
        return 2


def make_info(path="C:/tools/adb.exe"):
    return AdbInfo(
        path=Path(path), version=(37, 0, 1), version_text="Version 37.0.1"
    )


def make_context(tmp_path, *, wifi=None, lister=None, info=None, **overrides):
    info = info if info is not None else make_info()
    lister = lister if lister is not None else DeviceLister()
    cli = overrides.pop("cli", None) or ListerCli(lister, info.path)
    values = {
        "cli": cli,
        "translator": Translator("es"),
        "adb_locator": FakeLocator(info=info, cache_dir=tmp_path),
        "wifi": wifi,
        "device_lister": lister,
        "adb_path": None,
        "adb_info": None,
    }
    values.update(overrides)
    context = AppContext.fake(**values)
    return context, lister


def settle(qtbot, page):
    """Wait until the page's worker thread has fully stopped."""
    qtbot.waitUntil(lambda: page.busy is False, timeout=3000)


def make_window(qtbot, tmp_path, *, wifi=None, lister=None, info=None):
    context, lister = make_context(
        tmp_path, wifi=wifi, lister=lister, info=info
    )
    window = MainWindow(context)
    qtbot.addWidget(window)
    window.start_flow()
    return window, context, lister


# ---------------------------------------------------------------------------
# Welcome
# ---------------------------------------------------------------------------


def test_welcome_shows_wifi_and_usb(qtbot, tmp_path):
    context, _ = make_context(tmp_path)
    page = WelcomePage(context)
    qtbot.addWidget(page)

    assert page.wifi_button.text() == "Wi-Fi"
    assert page.wifi_button.text() == context.translator.tr("welcome.wifi")
    assert page.usb_button.text() == "USB"
    assert page.usb_button.text() == context.translator.tr("welcome.usb")
    assert page.title_label.text() == context.translator.tr("welcome.title")


def test_wifi_choice_opens_the_pairing_form(qtbot, tmp_path):
    window, context, _ = make_window(qtbot, tmp_path, wifi=FakeWifi())
    assert window.current_page_name == "welcome"

    window.welcome_page.wifi_button.click()

    page = window.connect_page
    assert window.current_page_name == "connect"
    assert page.tabs.currentIndex() == 0
    assert page.ip_field is not None
    assert page.code_field is not None
    assert page.code_field.maxLength() == 6
    assert page.discover_button.text() == "Buscar automáticamente"
    assert page.discover_button.text() == context.translator.tr("connect.discover")
    assert CONNECT_GUIDE_URL in page.help_label.text()
    assert context.translator.tr("connect.help") in page.help_label.text()
    assert page.help_label.openExternalLinks() is True


def test_usb_choice_opens_the_usb_instructions(qtbot, tmp_path):
    window, context, _ = make_window(qtbot, tmp_path, wifi=FakeWifi())

    window.welcome_page.usb_button.click()

    page = window.connect_page
    assert window.current_page_name == "connect"
    assert page.tabs.currentIndex() == 2
    assert page.usb_steps_label.text() == context.translator.tr("connect.usb_steps")
    assert page.usb_steps_label.text().count("USB") >= 1


# ---------------------------------------------------------------------------
# Wi-Fi discovery and pairing
# ---------------------------------------------------------------------------


def test_discovery_fills_the_pairing_address(qtbot, tmp_path):
    wifi = FakeWifi()
    context, _ = make_context(tmp_path, wifi=wifi)
    page = ConnectPage(context)
    qtbot.addWidget(page)

    page.discover_button.click()
    qtbot.waitUntil(lambda: page.ip_field.text() != "", timeout=3000)
    settle(qtbot, page)

    assert wifi.discover_calls == 1
    assert page.ip_field.text() == "192.168.1.42:37123"
    assert page.code_field.text() == ""


def test_discovery_runs_in_a_worker_and_disables_actions(qtbot, tmp_path):
    started = threading.Event()
    release = threading.Event()
    wifi = FakeWifi(discover_started=started, discover_release=release)
    context, _ = make_context(tmp_path, wifi=wifi)
    page = ConnectPage(context)
    qtbot.addWidget(page)

    page.discover_button.click()
    qtbot.waitUntil(started.is_set, timeout=3000)

    assert page.busy is True
    assert page.busy_label.isVisibleTo(page) is True
    assert page.discover_button.isEnabled() is False
    assert page.connect_button.isEnabled() is False
    assert page.ip_field.isEnabled() is False

    release.set()
    qtbot.waitUntil(lambda: page.busy is False, timeout=3000)

    assert page.ip_field.text() == "192.168.1.42:37123"


def test_pairing_runs_in_a_worker_and_clears_the_code_at_handoff(qtbot, tmp_path):
    started = threading.Event()
    release = threading.Event()
    wifi = FakeWifi(pair_started=started, pair_release=release)
    context, _ = make_context(tmp_path, wifi=wifi)
    page = ConnectPage(context)
    qtbot.addWidget(page)

    page.ip_field.setText("192.168.1.42:37123")
    page.code_field.setText("482913")
    page.connect_button.click()
    qtbot.waitUntil(started.is_set, timeout=3000)
    assert page.busy is True
    assert page.code_field.text() == ""
    assert page.connect_button.isEnabled() is False
    assert page.discover_button.isEnabled() is False
    assert context.session.serial is None

    release.set()
    qtbot.waitUntil(lambda: page.next_page == "check", timeout=3000)
    settle(qtbot, page)

    assert context.session.serial == WIFI_SERIAL
    assert context.session.transport is Transport.WIFI


def test_successful_pairing_records_the_device_and_opens_check(qtbot, tmp_path, caplog):
    code = "482913"
    wifi = FakeWifi()
    context, _ = make_context(tmp_path, wifi=wifi)
    page = ConnectPage(context)
    qtbot.addWidget(page)
    targets = []
    page.navigate.connect(targets.append)

    page.ip_field.setText("192.168.1.42:37123")
    page.code_field.setText(code)
    with caplog.at_level(logging.INFO):
        page.connect_button.click()
    qtbot.waitUntil(lambda: page.next_page == "check", timeout=3000)
    settle(qtbot, page)

    assert wifi.pair_calls == [(code, PAIRING, CONNECT)]
    assert context.session.serial == WIFI_SERIAL
    assert context.session.transport is Transport.WIFI
    assert context.session.state is SessionState.CONNECTING
    assert page.code_field.text() == ""
    assert page.next_page == "check"
    assert targets == ["check"]
    assert code not in caplog.text
    assert code not in repr(vars(page))


def test_pairing_failure_shows_retry_copy_and_usb_fallback(qtbot, tmp_path, caplog):
    code = "731604"
    wifi = FakeWifi(error=WifiError("Pairing failed. Check the code and try again."))
    context, _ = make_context(tmp_path, wifi=wifi)
    page = ConnectPage(context)
    qtbot.addWidget(page)
    targets = []
    page.navigate.connect(targets.append)

    page.ip_field.setText("192.168.1.42:37123")
    page.code_field.setText(code)
    with caplog.at_level(logging.INFO):
        page.connect_button.click()
    qtbot.waitUntil(lambda: page.error_label.text() != "", timeout=3000)
    settle(qtbot, page)

    assert page.next_page is None
    assert targets == []
    assert page.error_label.text() == context.translator.tr("connect.pairing_failed")
    assert page.error_label.isVisibleTo(page) is True
    assert page.retry_button.isVisibleTo(page) is True
    assert page.retry_button.text() == context.translator.tr("connect.retry")
    assert page.usb_fallback_button.isVisibleTo(page) is True
    assert page.usb_fallback_button.text() == context.translator.tr("connect.use_usb")
    assert page.code_field.text() == ""
    assert context.session.serial is None
    assert code not in caplog.text

    page.usb_fallback_button.click()
    assert page.tabs.currentIndex() == 2


def test_a_short_pairing_code_never_calls_pairing(qtbot, tmp_path):
    wifi = FakeWifi()
    context, _ = make_context(tmp_path, wifi=wifi)
    page = ConnectPage(context)
    qtbot.addWidget(page)

    page.ip_field.setText("192.168.1.42:37123")
    page.code_field.setText("123")
    page.connect_button.click()

    assert wifi.pair_calls == []
    assert page.error_label.text() == context.translator.tr("connect.invalid_code")
    assert page.next_page is None


def test_an_invalid_address_never_calls_pairing(qtbot, tmp_path):
    wifi = FakeWifi()
    context, _ = make_context(tmp_path, wifi=wifi)
    page = ConnectPage(context)
    qtbot.addWidget(page)

    page.ip_field.setText("not-an-address")
    page.code_field.setText("123456")
    page.connect_button.click()

    assert wifi.pair_calls == []
    assert page.error_label.text() == context.translator.tr("connect.invalid_address")
    assert page.next_page is None


# ---------------------------------------------------------------------------
# USB connection
# ---------------------------------------------------------------------------


def test_usb_connect_attaches_the_single_online_device(qtbot, tmp_path):
    lister = DeviceLister([USB_DEVICE])
    context, _ = make_context(tmp_path, lister=lister)
    page = ConnectPage(context)
    qtbot.addWidget(page)

    page.select_tab("usb")
    page.usb_connect_button.click()
    qtbot.waitUntil(lambda: page.next_page == "check", timeout=3000)
    settle(qtbot, page)

    assert context.session.serial == "usb-1"
    assert context.session.transport is Transport.USB
    assert context.session.state is SessionState.CONNECTING
    assert context.cli.serial == "usb-1"
    assert page.next_page == "check"
    assert len(lister.calls) == 1


def test_the_ip_and_mdns_rows_for_one_phone_collapse_to_one_choice(qtbot, tmp_path):
    mdns = DeviceEntry(
        serial="adb-ABC._adb-tls-connect._tcp.",
        state="device",
        model="ONEPLUS_A6013",
        transport="wifi",
    )
    address = DeviceEntry(
        serial="192.0.2.10:5555",
        state="device",
        model="ONEPLUS_A6013",
        transport="wifi",
    )
    context, _ = make_context(tmp_path, lister=DeviceLister([mdns, address]))
    page = ConnectPage(context)
    qtbot.addWidget(page)

    page.select_tab("usb")
    page.usb_connect_button.click()
    qtbot.waitUntil(lambda: page.next_page == "check", timeout=3000)
    settle(qtbot, page)

    assert page.device_combo.isVisibleTo(page) is False
    assert context.session.serial == "192.0.2.10:5555"
    assert context.session.transport is Transport.WIFI
    assert context.cli.serial == "192.0.2.10:5555"


def test_usb_listing_runs_in_a_worker_and_disables_actions(qtbot, tmp_path):
    started = threading.Event()
    release = threading.Event()
    lister = DeviceLister([USB_DEVICE], started=started, release=release)
    context, _ = make_context(tmp_path, lister=lister)
    page = ConnectPage(context)
    qtbot.addWidget(page)

    page.select_tab("usb")
    page.usb_connect_button.click()
    qtbot.waitUntil(started.is_set, timeout=3000)

    assert page.busy is True
    assert page.usb_connect_button.isEnabled() is False
    assert context.session.serial is None

    release.set()
    qtbot.waitUntil(lambda: page.next_page == "check", timeout=3000)
    settle(qtbot, page)

    assert context.session.serial == "usb-1"


def test_usb_connect_requires_a_deliberate_choice_with_two_devices(qtbot, tmp_path):
    second = DeviceEntry(
        serial="usb-2", state="device", model="Other", transport="usb"
    )
    context, _ = make_context(
        tmp_path, lister=DeviceLister([USB_DEVICE, second])
    )
    page = ConnectPage(context)
    qtbot.addWidget(page)

    page.select_tab("usb")
    page.usb_connect_button.click()
    qtbot.waitUntil(lambda: page.device_combo.count() == 3, timeout=3000)
    qtbot.waitUntil(lambda: page.busy is False, timeout=3000)

    assert page.device_combo.isVisibleTo(page) is True
    assert page.device_combo.currentData() is None
    assert page.device_combo.model().item(0).isEnabled() is False
    assert page.error_label.text() == context.translator.tr(
        "connect.multiple_devices"
    )
    assert context.session.serial is None

    page.device_combo.setCurrentIndex(page.device_combo.findData("usb-2"))
    page.usb_connect_button.click()
    qtbot.waitUntil(lambda: page.next_page == "check", timeout=3000)
    settle(qtbot, page)

    assert context.session.serial == "usb-2"
    assert page.next_page == "check"


def test_usb_choice_uses_the_serial_when_the_listing_reorders(qtbot, tmp_path):
    second = DeviceEntry(
        serial="usb-2", state="device", model="Other", transport="usb"
    )
    lister = DeviceLister([USB_DEVICE, second])
    context, _ = make_context(tmp_path, lister=lister)
    page = ConnectPage(context)
    qtbot.addWidget(page)

    page.select_tab("usb")
    page.usb_connect_button.click()
    qtbot.waitUntil(lambda: page.device_combo.count() == 3, timeout=3000)
    page.device_combo.setCurrentIndex(page.device_combo.findData("usb-2"))

    lister.entries.reverse()
    page.usb_connect_button.click()
    qtbot.waitUntil(lambda: page.next_page == "check", timeout=3000)
    settle(qtbot, page)

    assert context.session.serial == "usb-2"


def test_usb_choice_is_refreshed_when_the_selected_phone_disappears(
    qtbot, tmp_path
):
    second = DeviceEntry(
        serial="usb-2", state="device", model="Other", transport="usb"
    )
    third = DeviceEntry(
        serial="usb-3", state="device", model="Third", transport="usb"
    )
    lister = DeviceLister([USB_DEVICE, second])
    context, _ = make_context(tmp_path, lister=lister)
    page = ConnectPage(context)
    qtbot.addWidget(page)

    page.select_tab("usb")
    page.usb_connect_button.click()
    qtbot.waitUntil(lambda: page.device_combo.count() == 3, timeout=3000)
    page.device_combo.setCurrentIndex(page.device_combo.findData("usb-2"))

    lister.entries = [USB_DEVICE, third]
    page.usb_connect_button.click()
    qtbot.waitUntil(lambda: page.busy is False, timeout=3000)

    assert context.session.serial is None
    assert page.device_combo.currentData() is None
    assert page.error_label.text() == context.translator.tr(
        "connect.multiple_devices"
    )


def test_usb_connect_without_a_device_shows_the_empty_copy(qtbot, tmp_path):
    context, _ = make_context(tmp_path, lister=DeviceLister())
    page = ConnectPage(context)
    qtbot.addWidget(page)

    page.select_tab("usb")
    page.usb_connect_button.click()
    qtbot.waitUntil(lambda: page.error_label.text() != "", timeout=3000)
    settle(qtbot, page)

    assert page.error_label.text() == context.translator.tr(
        "connect.event.usb_not_seen"
    )
    assert page.next_page is None
    assert context.session.serial is None


# ---------------------------------------------------------------------------
# Startup routing after ADB setup
# ---------------------------------------------------------------------------


def test_startup_skips_welcome_when_exactly_one_device_is_online(qtbot, tmp_path):
    lister = DeviceLister([USB_DEVICE])
    window, context, _ = make_window(qtbot, tmp_path, lister=lister)

    assert window.current_page_name == "check"
    assert window.current_step == "check"
    assert context.session.serial == "usb-1"
    assert context.session.transport is Transport.USB
    assert context.cli.serial == "usb-1"
    assert context.session.state is SessionState.CONNECTING
    assert len(lister.calls) == 1


def test_startup_skips_welcome_for_one_online_device_among_offline_rows(
    qtbot, tmp_path
):
    unauthorized = DeviceEntry(
        serial="usb-2", state="unauthorized", model="Other", transport="usb"
    )
    window, context, _ = make_window(
        qtbot, tmp_path, lister=DeviceLister([unauthorized, USB_DEVICE])
    )

    assert window.current_page_name == "check"
    assert context.session.serial == "usb-1"


def test_startup_shows_welcome_without_devices(qtbot, tmp_path):
    window, context, _ = make_window(qtbot, tmp_path, lister=DeviceLister())

    assert window.current_page_name == "welcome"
    assert context.session.serial is None


def test_startup_shows_welcome_with_multiple_online_devices(qtbot, tmp_path):
    second = DeviceEntry(
        serial="usb-2", state="device", model="Other", transport="usb"
    )
    window, context, _ = make_window(
        qtbot, tmp_path, lister=DeviceLister([USB_DEVICE, second])
    )

    assert window.current_page_name == "welcome"
    assert context.session.serial is None


def test_startup_survives_a_device_listing_failure(qtbot, tmp_path):
    lister = DeviceLister(error=AdbError("adb devices failed"))
    window, context, _ = make_window(qtbot, tmp_path, lister=lister)

    assert window.current_page_name == "welcome"
    assert context.session.serial is None


# ---------------------------------------------------------------------------
# QR pairing and plain-language USB problems
# ---------------------------------------------------------------------------

import json as _json

CATALOG_KEYS = _json.loads(
    (Path(__file__).resolve().parents[1] / 'src/cleanyourphone_app/i18n/es.json').read_text(encoding='utf-8')
)

MODULES = tuple(tuple((x + y) % 2 for x in range(21)) for y in range(21))


def qr_page(qtbot, tmp_path, cli, lang="es"):
    context, _ = make_context(tmp_path, cli=cli, translator=Translator(lang))
    page = ConnectPage(context)
    qtbot.addWidget(page)
    return page, context


def test_tabs_are_qr_code_and_usb(qtbot, tmp_path):
    page, context = qr_page(qtbot, tmp_path, FakeCli())
    assert page.tabs.count() == 3
    assert page.tabs.tabText(0) == context.translator.tr("connect.qr_title")
    assert page.tabs.tabText(1) == context.translator.tr("connect.code_title")
    page.select_tab("usb")
    assert page.tabs.currentIndex() == 2
    page.select_tab("wifi")
    assert page.tabs.currentIndex() == 0


def test_qr_event_fills_the_view_and_connected_moves_on(qtbot, tmp_path):
    cli = FakeCli(
        [
            ConnectEvent("qr", "m", "", modules=MODULES),
            ConnectEvent("connected", "m", "", serial="adb-X", transport="wifi"),
        ]
    )
    page, context = qr_page(qtbot, tmp_path, cli)
    seen = []
    original = page.qr_view.set_modules

    def spy(modules):
        seen.append(modules)
        original(modules)

    page.qr_view.set_modules = spy

    page.qr_start_button.click()
    qtbot.waitUntil(lambda: page.next_page == "check", timeout=3000)
    settle(qtbot, page)

    assert cli.calls == ["qr"]
    assert MODULES in seen
    assert context.session.serial == "adb-X"
    assert context.session.transport is Transport.WIFI
    assert context.cli.serial == "adb-X"
    assert page.qr_view.modules is None


def test_qr_view_paints_black_on_white_with_quiet_zone(qtbot):
    from cleanyourphone_app.ui.widgets.qr_view import QrView

    view = QrView()
    qtbot.addWidget(view)
    assert view.minimumWidth() >= 280 and view.minimumHeight() >= 280
    view.resize(300, 300)
    view.set_modules(((1, 0), (0, 1)))
    image = view.grab().toImage()
    white = 0xFFFFFFFF
    black = 0xFF000000
    scale, span, left, top = QrView.layout_for(
        2, 300, 300, image.devicePixelRatio()
    )
    half = scale // 2

    def at(x, y):
        return image.pixel(x, y)

    assert at(left + 1, top + 1) == white
    assert at(left + 4 * scale + half, top + 4 * scale + half) == black
    assert at(left + 5 * scale + half, top + 4 * scale + half) == white
    assert at(left + 5 * scale + half, top + 5 * scale + half) == black
    view.set_modules(None)
    assert view.modules is None


def test_timeout_shows_retry_and_retry_restarts(qtbot, tmp_path):
    cli = FakeCli([ConnectEvent("timeout", "m", "")], returncode=2)
    page, context = qr_page(qtbot, tmp_path, cli)
    page.qr_start_button.click()
    qtbot.waitUntil(lambda: page.error_label.text() != "", timeout=3000)
    settle(qtbot, page)
    assert page.error_label.text() == context.translator.tr("connect.event.timeout")
    assert page.retry_button.isVisibleTo(page) is True
    assert page.qr_view.modules is None
    page.retry_button.click()
    qtbot.waitUntil(lambda: len(cli.calls) == 2, timeout=3000)
    settle(qtbot, page)


def test_usb_timeout_does_not_suggest_a_cable(qtbot, tmp_path):
    cli = FakeCli([ConnectEvent("timeout", "m", "")], returncode=2)
    page, context = qr_page(qtbot, tmp_path, cli, "es")
    page.show()
    page.select_tab("usb")
    page.usb_connect_button.click()
    qtbot.waitUntil(lambda: page.error_label.text() != "", timeout=3000)
    settle(qtbot, page)
    text = page.error_label.text()
    assert text == context.translator.tr("connect.event.timeout_usb")
    assert "cable USB" not in text
    assert "depuración USB" in text


def test_pair_failed_offers_usb(qtbot, tmp_path):
    cli = FakeCli([ConnectEvent("pair_failed", "m", "")], returncode=2)
    page, _ = qr_page(qtbot, tmp_path, cli)
    page.qr_start_button.click()
    qtbot.waitUntil(lambda: page.error_label.text() != "", timeout=3000)
    settle(qtbot, page)
    assert page.usb_fallback_button.isVisibleTo(page) is True
    page.usb_fallback_button.click()
    assert page.tabs.currentIndex() == 2


def test_exit_two_without_a_terminal_event_is_a_failure(qtbot, tmp_path):
    cli = FakeCli([ConnectEvent("qr", "m", "", modules=MODULES)], returncode=2)
    page, context = qr_page(qtbot, tmp_path, cli)
    page.qr_start_button.click()
    qtbot.waitUntil(lambda: page.error_label.text() != "", timeout=3000)
    settle(qtbot, page)
    assert page.error_label.text() == context.translator.tr("connect.failed")
    assert page.retry_button.isVisibleTo(page) is True
    assert page.qr_view.modules is None


def test_adb_too_old_event_points_back_to_setup(qtbot, tmp_path):
    cli = FakeCli([ConnectEvent("adb_too_old", "m", "")], returncode=2)
    page, context = qr_page(qtbot, tmp_path, cli)
    page.qr_start_button.click()
    qtbot.waitUntil(lambda: page.error_label.text() != "", timeout=3000)
    settle(qtbot, page)
    assert page.error_label.text() == context.translator.tr(
        "connect.event.adb_too_old"
    )


def test_leaving_the_page_cancels_the_run(qtbot, tmp_path):
    started = threading.Event()
    release = threading.Event()
    cli = FakeCli(
        [ConnectEvent("qr", "m", "", modules=MODULES)],
        started=started,
        release=release,
    )
    page, _ = qr_page(qtbot, tmp_path, cli)
    page.show()
    page.qr_start_button.click()
    qtbot.waitUntil(started.is_set, timeout=3000)
    qtbot.waitUntil(lambda: page.qr_view.modules is not None, timeout=3000)
    page.hide()
    assert cli.cancels[0].is_set()
    assert page.qr_view.modules is None
    release.set()
    settle(qtbot, page)
    assert page.next_page is None


def test_shutdown_cancels_the_run(qtbot, tmp_path):
    started = threading.Event()
    release = threading.Event()
    cli = FakeCli(started=started, release=release)
    page, _ = qr_page(qtbot, tmp_path, cli)
    page.qr_start_button.click()
    qtbot.waitUntil(started.is_set, timeout=3000)
    release.set()
    page.shutdown()
    assert cli.cancels[0].is_set()


def test_usb_problem_is_shown_in_spanish(qtbot, tmp_path):
    cli = FakeCli([ConnectEvent("usb_debugging_off", "m", "")], returncode=2)
    page, context = qr_page(qtbot, tmp_path, cli, "es")
    page.select_tab("usb")
    page.usb_connect_button.click()
    qtbot.waitUntil(lambda: page.error_label.text() != "", timeout=3000)
    settle(qtbot, page)
    assert cli.calls == ["usb"]
    text = page.error_label.text()
    assert text == context.translator.tr("connect.event.usb_debugging_off")
    assert "Opciones para desarrolladores" in text
    assert page.retry_button.isVisibleTo(page) is True


def test_accessible_names_on_new_controls(qtbot, tmp_path):
    page, _ = qr_page(qtbot, tmp_path, FakeCli())
    assert page.qr_start_button.accessibleName() == page.qr_start_button.text()
    assert page.qr_view.accessibleName() != ""
    assert page.qr_start_button.focusPolicy() != Qt.FocusPolicy.NoFocus


def test_every_connect_event_has_a_text_in_both_languages():
    for lang in ("en", "es"):
        tr = Translator(lang).tr
        for code in CONNECT_EVENTS:
            key = f"connect.event.{code}"
            assert tr(key) != key, key


def test_qr_layout_uses_whole_device_pixels():
    from cleanyourphone_app.ui.widgets.qr_view import QrView

    for ratio in (1.0, 1.25, 1.5, 2.0):
        scale, span, left, top = QrView.layout_for(29, 300, 300, ratio)
        assert isinstance(scale, int) and scale >= 1
        assert span == scale * (29 + 8)
        assert left >= 0 and top >= 0
        assert left + span <= int(300 * ratio)


def test_qr_view_has_a_visible_focus_ring(qtbot):
    from cleanyourphone_app.ui.widgets.qr_view import QrView

    view = QrView()
    qtbot.addWidget(view)
    view.resize(300, 300)
    view.show()
    view.set_modules(((1, 0), (0, 1)))
    assert view.focusPolicy() != Qt.FocusPolicy.NoFocus
    view.setFocus()
    qtbot.waitUntil(view.hasFocus, timeout=2000)
    image = view.grab().toImage()
    edge = image.pixelColor(1, image.height() // 2)
    assert edge != image.pixelColor(image.width() // 2, 2) or edge.rgb() != 0xFFFFFFFF
    assert edge.rgb() != 0xFFFFFFFF


def test_late_events_after_leaving_are_ignored(qtbot, tmp_path):
    started = threading.Event()
    release = threading.Event()
    cli = FakeCli(started=started, release=release)
    page, context = qr_page(qtbot, tmp_path, cli)
    page.show()
    page.qr_start_button.click()
    qtbot.waitUntil(started.is_set, timeout=3000)
    page.hide()
    page._on_connect_event(ConnectEvent("qr", "m", "", modules=MODULES))
    page._on_connect_event(
        ConnectEvent("connected", "m", "", serial="adb-X", transport="wifi")
    )
    assert page.qr_view.modules is None
    assert page.next_page is None
    assert context.session.serial is None
    release.set()
    settle(qtbot, page)


def test_stop_button_cancels_and_offers_usb(qtbot, tmp_path):
    started = threading.Event()
    release = threading.Event()
    cli = FakeCli(
        [ConnectEvent("qr", "m", "", modules=MODULES)],
        started=started,
        release=release,
    )
    page, context = qr_page(qtbot, tmp_path, cli)
    page.show()
    assert page.stop_button.isVisibleTo(page) is False
    assert page.stop_button.text() == context.translator.tr("connect.stop")
    assert page.stop_button.accessibleName() == page.stop_button.text()
    page.qr_start_button.click()
    qtbot.waitUntil(started.is_set, timeout=3000)
    assert page.stop_button.isVisibleTo(page) is True
    page.stop_button.click()
    assert cli.cancels[0].is_set()
    release.set()
    settle(qtbot, page)
    assert page.stop_button.isVisibleTo(page) is False
    assert page.qr_start_button.isEnabled() is True
    assert page.qr_view.modules is None
    assert page.usb_fallback_button.isVisibleTo(page) is True
    assert page.next_page is None


def test_usb_connect_during_a_qr_run_cancels_it_first(qtbot, tmp_path):
    started = threading.Event()
    release = threading.Event()
    cli = FakeCli(started=started, release=release)
    page, _ = qr_page(qtbot, tmp_path, cli)
    page.show()
    page.qr_start_button.click()
    qtbot.waitUntil(started.is_set, timeout=3000)
    assert page.usb_connect_button.isEnabled() is True
    page.usb_connect_button.click()
    assert cli.cancels[0].is_set()
    release.set()
    qtbot.waitUntil(lambda: cli.calls == ["qr", "usb"], timeout=3000)
    settle(qtbot, page)


def test_multiple_devices_switches_to_the_usb_tab(qtbot, tmp_path):
    cli = FakeCli(
        [
            ConnectEvent(
                "multiple_devices", "m", "",
                devices=(
                    {"serial": "a", "model": "A", "transport": "usb"},
                    {"serial": "b", "model": "B", "transport": "usb"},
                ),
            )
        ],
        returncode=2,
    )
    page, _ = qr_page(qtbot, tmp_path, cli)
    page.show()
    page.qr_start_button.click()
    qtbot.waitUntil(lambda: page.device_combo.count() == 3, timeout=3000)
    settle(qtbot, page)
    assert page.tabs.currentIndex() == 2


def test_spanish_connect_copy_is_consistent(qtbot):
    es = Translator("es")
    keys = [k for k in (CATALOG_KEYS) if k.startswith("connect.")]
    for key in keys:
        text = es.tr(key)
        assert "teléfono" not in text, key
        assert "ordenador" not in text, key
        assert "“" not in text, key
        assert "Emparejar" not in text, key
        assert "Opciones de desarrollador" not in text, key


def _qr_then_usb(qtbot, tmp_path):
    started = threading.Event()
    release = threading.Event()
    cli = FakeCli(started=started, release=release)
    page, _ = qr_page(qtbot, tmp_path, cli)
    page.show()
    page.qr_start_button.click()
    qtbot.waitUntil(started.is_set, timeout=3000)
    page.usb_connect_button.click()
    return page, cli, release


def test_stop_after_usb_press_starts_no_second_run(qtbot, tmp_path):
    page, cli, release = _qr_then_usb(qtbot, tmp_path)
    page.stop_button.click()
    release.set()
    settle(qtbot, page)
    assert cli.calls == ["qr"]


def test_hide_after_usb_press_starts_no_second_run(qtbot, tmp_path):
    page, cli, release = _qr_then_usb(qtbot, tmp_path)
    page.hide()
    release.set()
    settle(qtbot, page)
    assert cli.calls == ["qr"]
    assert page.retry_button.isVisibleTo(page) is False


def test_shutdown_after_usb_press_starts_no_second_run(qtbot, tmp_path):
    page, cli, release = _qr_then_usb(qtbot, tmp_path)
    release.set()
    page.shutdown()
    settle(qtbot, page)
    assert cli.calls == ["qr"]


class SteppedCli(FakeCli):
    """Emits one event per ``step`` release, like a CLI that keeps polling."""

    def __init__(self, script, returncode=0):
        super().__init__(returncode=returncode)
        self.steps = list(script)
        self.gates = [threading.Event() for _ in self.steps]
        self.delivered = 0

    def connect(self, method, on_event, cancel, timeout=135):
        self.calls.append(method)
        self.cancels.append(cancel)
        for event, gate in zip(self.steps, self.gates):
            gate.wait(5)
            if cancel.is_set():
                return -1
            on_event(event)
            self.delivered += 1
        return self.returncode


def test_usb_diagnosis_while_waiting_is_not_an_error(qtbot, tmp_path):
    cli = SteppedCli(
        [
            ConnectEvent("usb_waiting", "m", ""),
            ConnectEvent("usb_unauthorized", "m", ""),
            ConnectEvent("connected", "m", "", serial="SER1", transport="usb"),
        ]
    )
    page, context = qr_page(qtbot, tmp_path, cli, "en")
    page.show()
    page.select_tab("usb")
    page.usb_connect_button.click()
    cli.gates[0].set()
    cli.gates[1].set()
    qtbot.waitUntil(lambda: cli.delivered == 2, timeout=3000)
    qtbot.waitUntil(
        lambda: page.status_label.text()
        == context.translator.tr("connect.event.usb_unauthorized"),
        timeout=3000,
    )
    assert page.error_label.isVisibleTo(page) is False
    assert page.retry_button.isVisibleTo(page) is False
    assert page.stop_button.isVisibleTo(page) is True
    cli.gates[2].set()
    settle(qtbot, page)
    assert page.error_label.isVisibleTo(page) is False
    assert page.retry_button.isVisibleTo(page) is False


@pytest.mark.parametrize("code", ["usb_not_seen", "usb_offline", "waiting_scan"])
def test_progress_codes_stay_a_status_until_the_run_ends(qtbot, tmp_path, code):
    cli = SteppedCli([ConnectEvent(code, "m", ""), ConnectEvent("timeout", "m", "")], 2)
    page, context = qr_page(qtbot, tmp_path, cli, "en")
    page.show()
    page.select_tab("usb")
    page.usb_connect_button.click()
    cli.gates[0].set()
    qtbot.waitUntil(lambda: cli.delivered == 1, timeout=3000)
    qtbot.waitUntil(lambda: page.status_label.isVisibleTo(page), timeout=3000)
    assert page.error_label.isVisibleTo(page) is False
    assert page.retry_button.isVisibleTo(page) is False
    cli.gates[1].set()
    settle(qtbot, page)
    # A USB run that ends without a diagnosis gets the USB copy (no "try a cable").
    final = code if code.startswith("usb_") else "timeout_usb"
    assert page.error_label.text() == context.translator.tr(f"connect.event.{final}")
    assert page.retry_button.isVisibleTo(page) is True


def test_stop_shows_the_interrupted_message(qtbot, tmp_path):
    started = threading.Event()
    release = threading.Event()
    cli = FakeCli(started=started, release=release)
    page, context = qr_page(qtbot, tmp_path, cli, "en")
    page.show()
    page.qr_start_button.click()
    qtbot.waitUntil(started.is_set, timeout=3000)
    page.stop_button.click()
    release.set()
    settle(qtbot, page)
    assert page.status_label.text() == context.translator.tr(
        "connect.event.interrupted"
    )


def test_a_failed_qr_run_offers_the_usb_fallback(qtbot, tmp_path):
    class Boom(FakeCli):
        def connect(self, method, on_event, cancel, timeout=135):
            raise CliError("sidecar blew up")

    page, _ = qr_page(qtbot, tmp_path, Boom(), "en")
    page.show()
    page.qr_start_button.click()
    qtbot.waitUntil(lambda: page.error_label.text() != "", timeout=3000)
    settle(qtbot, page)
    assert page.usb_fallback_button.isVisibleTo(page) is True


def test_qr_tab_hidden_below_android_11_and_usb_is_default(qtbot):
    from cleanyourphone_app.domain.models import ProbeData

    def old_probe(sdk):
        return ProbeData(
            brand="Samsung", model="J5", device="j5", android="7.0", sdk=sdk,
            build="B", fingerprint="f", managed=False, users=1, is_tv=False,
            battery={"level": 50}, profiles=(), auto_apply_profiles=(),
        )

    context = AppContext.fake(
        translator=Translator("en"), cli_version="CleanYourPhone 0.6.0"
    )
    context.last_probe = old_probe(24)
    page = ConnectPage(context)
    qtbot.addWidget(page)
    page.show()
    assert page.tabs.isTabVisible(0) is False
    assert page.tabs.currentIndex() == 2

    # Android 11 (SDK 30) keeps the QR tab; so does an unknown phone.
    context.last_probe = old_probe(30)
    page.hide()
    page.show()
    assert page.tabs.isTabVisible(0) is True
    context.last_probe = None
    assert ConnectPage(context).tabs.isTabVisible(0) is True
