"""Check page support decisions and the unsupported-device screen."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from cleanyourphone_app.domain.models import ConnectEvent, ProbeData
from cleanyourphone_app.domain.session import (
    SessionController,
    SessionState,
    Transport,
)
from cleanyourphone_app.domain.support import SKILL_URL
from cleanyourphone_app.i18n.translator import Translator
from cleanyourphone_app.services.adb import AdbInfo, DeviceEntry
from cleanyourphone_app.services.cli import CliError
from cleanyourphone_app.ui.app import AppContext
from cleanyourphone_app.ui.main_window import MainWindow
from cleanyourphone_app.ui.pages import blocked as blocked_module
from cleanyourphone_app.ui.pages.blocked import SAFETY_DOCS_URL, BlockedPage
from cleanyourphone_app.ui.pages.check import CheckPage

USB_DEVICE = DeviceEntry(
    serial="usb-1", state="device", model="Pixel_8", transport="usb"
)


def probe(**overrides) -> ProbeData:
    fields = {
        "brand": "Google",
        "model": "Pixel 8",
        "device": "shiba",
        "android": "14",
        "sdk": 34,
        "build": "AP1A.240505.004",
        "fingerprint": (
            "google/shiba/shiba:14/AP1A.240505.004/11228896:user/release-keys"
        ),
        "managed": False,
        "users": 1,
        "is_tv": False,
        "battery": {"level": 80},
        "profiles": ("pixel-8",),
        "auto_apply_profiles": ("pixel-8",),
    }
    fields.update(overrides)
    return ProbeData(**fields)


class FakeCli:
    """Minimal sidecar stand-in that can block like a real probe call."""

    def __init__(self, result: ProbeData | None = None, error: Exception | None = None):
        self.probe_result = result if result is not None else probe()
        self.probe_error = error
        self.probe_calls = 0
        self.serial: str | None = None
        self._lock = threading.Lock()

    def set_serial(self, serial: str | None) -> None:
        self.serial = serial

    def connect(self, method, on_event, cancel, timeout=135) -> int:
        on_event(
            ConnectEvent(
                "connected", "m", "", serial=USB_DEVICE.serial, transport="usb"
            )
        )
        return 0

    def probe(self) -> ProbeData:
        with self._lock:
            self.probe_calls += 1
        if self.probe_error is not None:
            raise self.probe_error
        return self.probe_result


@pytest.fixture
def fake_cli() -> FakeCli:
    return FakeCli()


@pytest.fixture
def fake_context() -> AppContext:
    context = AppContext.fake(translator=Translator("en"))
    context.session.attach(USB_DEVICE.serial, Transport.USB)
    return context


def make_info() -> AdbInfo:
    return AdbInfo(
        path=Path("C:/tools/adb.exe"),
        version=(37, 0, 1),
        version_text="Version 37.0.1",
    )


def run_check(qtbot, page: CheckPage) -> None:
    """Start the worker and wait for it to finish, like the real page."""
    page.run()
    qtbot.waitUntil(lambda: page.busy is False, timeout=3000)


def patch_desktop_services(monkeypatch) -> list[str]:
    opened: list[str] = []

    class FakeDesktopServices:
        @staticmethod
        def openUrl(url) -> bool:
            opened.append(url.toString())
            return True

    monkeypatch.setattr(blocked_module, "QDesktopServices", FakeDesktopServices)
    return opened


# ---------------------------------------------------------------------------
# Check page
# ---------------------------------------------------------------------------


def test_supported_phone_offers_both_paths_ads_first(qtbot, fake_cli, fake_context):
    fake_cli.probe_result = probe(auto_apply_profiles=("pixel-8",))
    page = CheckPage(fake_context, fake_cli)
    qtbot.addWidget(page)

    run_check(qtbot, page)

    # Nothing auto-advances: the ads path is the primary choice and the
    # profile review is the second one, preselected.
    assert page.next_page is None
    assert page.ads_card.isHidden() is False
    assert page.ads_button.property("primary") is True
    assert page.continue_button.property("primary") is False
    assert page.ads_button.text() == "Review ads and spam"
    assert page.profile_combo.currentData() == "pixel-8"
    assert page.continue_button.isEnabled() is True
    assert fake_context.session.state is SessionState.CONNECTING

    page.continue_button.click()

    assert fake_context.session.profile_id == "pixel-8"
    assert fake_context.session.path == "profile"
    assert fake_context.session.state is SessionState.BACKUP
    assert fake_context.session.serial == USB_DEVICE.serial
    assert fake_context.session.transport is Transport.USB
    assert fake_context.session.probe is fake_cli.probe_result
    assert fake_context.last_probe is fake_cli.probe_result
    assert fake_context.session.verification == "device"
    assert page.next_page == "backup"


def test_documented_profile_shows_warning_and_requires_continue(
    qtbot, fake_cli, fake_context
):
    fake_cli.probe_result = probe(
        auto_apply_profiles=(),
        documented_profiles=("pixel-8-documented",),
    )
    page = CheckPage(fake_context, fake_cli)
    qtbot.addWidget(page)

    run_check(qtbot, page)

    assert page.next_page is None
    assert page.profile_combo.count() == 2
    assert page.profile_combo.currentData() == "pixel-8-documented"
    assert page.documented_label.isHidden() is False
    assert page.continue_button.text() == "Review documented profile"
    assert fake_context.session.profile_id is None
    assert fake_context.session.verification == "device"

    page.continue_button.click()
    qtbot.waitUntil(lambda: page.next_page == "backup", timeout=3000)

    assert fake_context.session.profile_id == "pixel-8-documented"
    assert fake_context.session.verification == "documented"
    assert fake_context.session.state is SessionState.BACKUP


def test_no_profile_offers_only_the_ads_path(qtbot, fake_cli, fake_context):
    fake_cli.probe_result = probe(auto_apply_profiles=(), profiles=())
    page = CheckPage(fake_context, fake_cli)
    qtbot.addWidget(page)

    run_check(qtbot, page)

    assert page.next_page is None
    assert page.blocked_reason is None
    assert page.ads_card.isHidden() is False
    assert page.profile_combo.isHidden() is True
    assert page.continue_button.isHidden() is True
    assert page.or_profile_label.isHidden() is True
    assert fake_context.session.state is SessionState.CONNECTING

    page.ads_button.click()

    assert page.next_page == "backup"
    assert fake_context.session.state is SessionState.BACKUP
    assert fake_context.session.path == "ads"
    assert fake_context.session.profile_id is None
    assert fake_context.session.probe is fake_cli.probe_result


def test_documented_phone_can_take_the_ads_path(qtbot, fake_cli, fake_context):
    fake_cli.probe_result = probe(
        auto_apply_profiles=(), documented_profiles=("pixel-8-documented",)
    )
    page = CheckPage(fake_context, fake_cli)
    qtbot.addWidget(page)

    run_check(qtbot, page)

    assert page.ads_card.isHidden() is False
    assert page.profile_combo.isHidden() is False

    page.ads_button.click()

    assert fake_context.session.path == "ads"
    assert fake_context.session.profile_id is None
    assert fake_context.session.verification == "device"
    assert fake_context.session.state is SessionState.BACKUP


class VersionCli(FakeCli):
    def __init__(self, version: str) -> None:
        super().__init__()
        self.version_text = version
        self.version_calls = 0

    def version(self) -> str:
        self.version_calls += 1
        return self.version_text


def old_sidecar_context(version: str = "CleanYourPhone 0.4.0") -> AppContext:
    cli = VersionCli(version)
    context = AppContext.fake(translator=Translator("en"), cli=cli, cli_version=None)
    context.session.attach(USB_DEVICE.serial, Transport.USB)
    return context


def test_old_sidecar_blocks_a_phone_without_profile_with_the_skill_link(
    qtbot, fake_cli
):
    context = old_sidecar_context()
    fake_cli.probe_result = probe(auto_apply_profiles=(), profiles=())
    page = CheckPage(context, fake_cli)
    qtbot.addWidget(page)

    run_check(qtbot, page)

    assert context.cli.version_calls == 1  # read before the decision
    assert context.wave_a is False
    assert page.blocked_reason == "no_device_profile"
    assert page.blocked_link == SKILL_URL
    assert page.next_page == "blocked"
    assert page.ads_card.isHidden() is True
    assert context.session.state is SessionState.BLOCKED


def test_old_sidecar_keeps_the_profile_path_without_the_ads_choice(
    qtbot, fake_cli
):
    context = old_sidecar_context("CleanYourPhone 0.3.4")
    fake_cli.probe_result = probe(auto_apply_profiles=("pixel-8",))
    page = CheckPage(context, fake_cli)
    qtbot.addWidget(page)

    run_check(qtbot, page)

    # 0.3.0 behaviour: one device profile advances by itself.
    assert page.ads_card.isHidden() is True
    assert page.or_profile_label.isHidden() is True
    assert context.session.path == "profile"
    assert page.next_page == "backup"


def test_old_sidecar_documented_profile_never_auto_advances(qtbot, fake_cli):
    context = old_sidecar_context("CleanYourPhone 0.3.4")
    fake_cli.probe_result = probe(auto_apply_profiles=(), documented_profiles=("doc-1",))
    page = CheckPage(context, fake_cli)
    qtbot.addWidget(page)

    run_check(qtbot, page)

    assert page.next_page is None
    assert page.or_profile_label.isHidden() is True
    assert page.continue_button.property("primary") is True


def test_old_sidecar_does_not_fetch_hints(qtbot, fake_cli):
    calls = []
    original = fake_cli.connect

    def spy(*args, **kwargs):
        calls.append(args)
        return original(*args, **kwargs)

    fake_cli.connect = spy
    context = old_sidecar_context("CleanYourPhone 0.3.4")
    page = CheckPage(context, fake_cli)
    qtbot.addWidget(page)

    run_check(qtbot, page)

    assert calls == []


def test_new_sidecar_version_is_read_once_and_offers_the_ads_path(qtbot, fake_cli):
    context = old_sidecar_context("CleanYourPhone 0.10.0")
    fake_cli.probe_result = probe(auto_apply_profiles=(), profiles=())
    page = CheckPage(context, fake_cli)
    qtbot.addWidget(page)

    run_check(qtbot, page)
    context.read_cli_version()

    assert context.cli.version_calls == 1
    assert context.wave_a is True
    assert page.blocked_reason is None
    assert page.ads_card.isHidden() is False


def test_unreadable_sidecar_version_is_treated_as_old_and_retried(qtbot, fake_cli):
    class BrokenVersionCli(VersionCli):
        def version(self) -> str:
            self.version_calls += 1
            raise CliError("--version failed")

    cli = BrokenVersionCli("")
    context = AppContext.fake(translator=Translator("en"), cli=cli, cli_version=None)
    assert context.read_cli_version() is None
    assert context.wave_a is False
    assert context.read_cli_version() is None
    assert cli.version_calls == 2  # a failure is not cached


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"managed": True}, "managed"),
        ({"managed": None}, "managed_unknown"),
        ({"users": None}, "users_unknown"),
        ({"users": 2}, "multi_user"),
        ({"sdk": 25}, "android_too_old"),
        ({"is_tv": True}, "tv"),
    ],
)
def test_safety_blockers_link_to_docs_not_the_skill(
    qtbot, fake_cli, fake_context, overrides, reason
):
    fake_cli.probe_result = probe(**overrides)
    page = CheckPage(fake_context, fake_cli)
    qtbot.addWidget(page)

    run_check(qtbot, page)

    assert page.next_page == "blocked"
    assert page.blocked_reason == reason
    assert page.blocked_link == SAFETY_DOCS_URL
    assert page.blocked_link != SKILL_URL
    assert fake_context.session.state is SessionState.BLOCKED
    assert fake_context.session.blocked_reason == reason
    assert fake_context.session.probe is None
    assert fake_context.session.profile_id is None


def test_multiple_profiles_require_a_choice(qtbot, fake_cli, fake_context):
    fake_cli.probe_result = probe(
        auto_apply_profiles=("pixel-8", "pixel-8-alt")
    )
    page = CheckPage(fake_context, fake_cli)
    qtbot.addWidget(page)

    run_check(qtbot, page)

    assert page.next_page is None
    assert page.profile_combo.count() == 3
    assert page.profile_combo.itemData(0) is None
    assert page.profile_combo.isHidden() is False
    assert page.continue_button.isHidden() is False
    assert page.continue_button.isEnabled() is False
    assert fake_context.session.profile_id is None
    assert fake_context.session.probe is None
    assert fake_context.session.state is SessionState.CONNECTING

    index = page.profile_combo.findData("pixel-8-alt")
    page.profile_combo.setCurrentIndex(index)

    assert page.continue_button.isEnabled() is True

    page.continue_button.click()

    assert page.next_page == "backup"
    assert fake_context.session.profile_id == "pixel-8-alt"
    assert fake_context.session.state is SessionState.BACKUP


def test_connected_is_recorded_before_checked(qtbot, fake_cli):
    events: list[str] = []

    class RecordingSession(SessionController):
        def connected(self, *args, **kwargs):
            events.append("connected")
            super().connected(*args, **kwargs)

        def checked(self, *args, **kwargs):
            events.append("checked")
            super().checked(*args, **kwargs)

    session = RecordingSession()
    session.attach(USB_DEVICE.serial, Transport.USB)
    context = AppContext.fake(translator=Translator("en"), session=session)
    page = CheckPage(context, fake_cli)
    qtbot.addWidget(page)

    run_check(qtbot, page)
    page.continue_button.click()

    assert events == ["connected", "checked"]
    assert session.serial == USB_DEVICE.serial
    assert session.transport is Transport.USB
    assert session.profile_id == "pixel-8"
    assert session.state is SessionState.BACKUP


def test_check_does_not_invent_a_device_without_attach(qtbot, fake_cli):
    context = AppContext.fake(translator=Translator("en"))
    page = CheckPage(context, fake_cli)
    qtbot.addWidget(page)

    run_check(qtbot, page)
    page.continue_button.click()

    assert page.next_page is None
    assert page.error_label.text() == context.translator.tr("check.failed")
    assert context.session.serial is None
    assert context.session.transport is None
    assert context.session.profile_id is None
    assert context.session.probe is None
    assert context.session.state is SessionState.WELCOME


def test_probe_runs_off_the_ui_thread(qtbot, fake_context):
    class BlockingCli:
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()
            self.thread_name = ""

        def probe(self) -> ProbeData:
            self.thread_name = threading.current_thread().name
            self.started.set()
            self.release.wait(2)
            return probe()

    cli = BlockingCli()
    page = CheckPage(fake_context, cli)
    qtbot.addWidget(page)

    page.run()
    qtbot.waitUntil(cli.started.is_set, timeout=3000)

    assert page.busy is True
    assert cli.thread_name != threading.current_thread().name

    cli.release.set()
    qtbot.waitUntil(lambda: page.busy is False, timeout=3000)
    qtbot.waitUntil(lambda: page.continue_button.isEnabled(), timeout=3000)


def test_probe_failure_shows_retry_and_changes_nothing(qtbot, fake_cli, fake_context):
    fake_cli.probe_error = CliError("probe failed")
    page = CheckPage(fake_context, fake_cli)
    qtbot.addWidget(page)

    run_check(qtbot, page)

    assert page.next_page is None
    assert page.error_label.text() == fake_context.translator.tr("check.failed")
    assert page.error_label.isVisibleTo(page) is True
    assert page.retry_button.isVisibleTo(page) is True
    assert fake_context.session.state is SessionState.CONNECTING
    assert fake_context.session.probe is None
    assert fake_context.session.profile_id is None

    fake_cli.probe_error = None
    page.retry_button.click()
    qtbot.waitUntil(lambda: page.busy is False, timeout=3000)
    page.continue_button.click()

    assert fake_cli.probe_calls == 2
    assert page.next_page == "backup"
    assert fake_context.session.state is SessionState.BACKUP


# ---------------------------------------------------------------------------
# Blocked page
# ---------------------------------------------------------------------------


BLOCKED_COPY = [
    ("managed", "blocked.managed"),
    ("managed_unknown", "blocked.managed_unknown"),
    ("users_unknown", "blocked.users_unknown"),
    ("multi_user", "blocked.multi_user"),
    ("android_too_old", "blocked.old_android"),
    ("tv", "blocked.tv"),
]


def test_blocked_page_skill_button_opens_the_skill_site(
    qtbot, fake_context, monkeypatch
):
    opened = patch_desktop_services(monkeypatch)
    page = BlockedPage(fake_context)
    qtbot.addWidget(page)

    page.show_blocked("untested_build", SKILL_URL)

    assert page.reason == "untested_build"
    assert page.link == SKILL_URL
    # A phone without a profile is blocked only with a pre-0.5.0 sidecar.
    assert blocked_module.REASON_KEYS["no_device_profile"] == "blocked.no_profile"
    assert page.skill_button.text() == fake_context.translator.tr("blocked.skill")
    assert page.skill_button.property("primary") is True
    assert page.skill_button.isVisibleTo(page) is True
    assert page.docs_button.isVisibleTo(page) is False

    page.skill_button.click()

    assert opened == [SKILL_URL]


def test_blocked_page_untested_build_offers_the_skill(
    qtbot, fake_context, monkeypatch
):
    opened = patch_desktop_services(monkeypatch)
    page = BlockedPage(fake_context)
    qtbot.addWidget(page)

    page.show_blocked("untested_build", SKILL_URL)

    assert page.reason_label.text() == fake_context.translator.tr(
        "blocked.untested_build"
    )
    assert page.skill_button.isVisibleTo(page) is True
    assert page.docs_button.isVisibleTo(page) is False

    page.skill_button.click()

    assert opened == [SKILL_URL]


@pytest.mark.parametrize(("reason", "key"), BLOCKED_COPY)
def test_blocked_page_offers_docs_and_never_the_skill(
    qtbot, fake_context, monkeypatch, reason, key
):
    opened = patch_desktop_services(monkeypatch)
    page = BlockedPage(fake_context)
    qtbot.addWidget(page)

    page.show_blocked(reason, SAFETY_DOCS_URL)

    assert page.reason_label.text() == fake_context.translator.tr(key)
    assert page.skill_button.isVisibleTo(page) is False
    assert page.docs_button.isVisibleTo(page) is True
    assert page.docs_button.text() == fake_context.translator.tr("blocked.docs")

    page.docs_button.click()

    assert opened == [SAFETY_DOCS_URL]


def test_blocked_page_back_returns_to_welcome(qtbot, fake_context):
    page = BlockedPage(fake_context)
    qtbot.addWidget(page)
    targets: list[str] = []
    restarts: list[bool] = []
    page.navigate.connect(targets.append)
    page.restart_requested.connect(lambda: restarts.append(True))

    page.show_blocked("managed", SAFETY_DOCS_URL)
    page.back_button.click()

    assert page.back_button.text() == fake_context.translator.tr("blocked.back")
    assert page.next_page == "welcome"
    assert targets == ["welcome"]
    assert restarts == [True]


def test_blocked_page_hides_external_actions_without_a_link(qtbot, fake_context):
    page = BlockedPage(fake_context)
    qtbot.addWidget(page)

    page.show_blocked("managed", None)

    assert page.skill_button.isVisibleTo(page) is False
    assert page.docs_button.isVisibleTo(page) is False


# ---------------------------------------------------------------------------
# Shell integration
# ---------------------------------------------------------------------------


def test_connect_then_check_reaches_backup_with_the_real_session(qtbot):
    fake_cli = FakeCli()
    devices: list[DeviceEntry] = []
    context = AppContext.fake(
        translator=Translator("en"),
        cli=fake_cli,
        adb_info=make_info(),
        device_lister=lambda _info: list(devices),
    )
    window = MainWindow(context)
    qtbot.addWidget(window)
    window.show()
    window.start_flow()

    assert window.current_page_name == "welcome"

    window.welcome_page.usb_button.click()
    devices.append(USB_DEVICE)
    window.connect_page.usb_connect_button.click()

    qtbot.waitUntil(
        lambda: window.check_page.continue_button.isEnabled(), timeout=5000
    )
    qtbot.waitUntil(lambda: window.check_page.busy is False, timeout=3000)
    window.check_page.continue_button.click()

    assert context.session.state is SessionState.BACKUP
    assert window.current_page_name == "backup"
    assert context.session.serial == USB_DEVICE.serial
    assert context.session.transport is Transport.USB
    assert context.session.probe is fake_cli.probe_result
    assert context.session.profile_id == "pixel-8"
    assert fake_cli.probe_calls == 1


def test_window_routes_a_blocked_probe_to_the_blocked_page(qtbot):
    fake_cli = FakeCli(result=probe(is_tv=True))
    context = AppContext.fake(
        translator=Translator("en"),
        cli=fake_cli,
        adb_info=make_info(),
        device_lister=lambda _info: [USB_DEVICE],
    )
    window = MainWindow(context)
    qtbot.addWidget(window)
    window.show()
    window.start_flow()

    qtbot.waitUntil(
        lambda: context.session.state is SessionState.BLOCKED, timeout=5000
    )
    qtbot.waitUntil(lambda: window.check_page.busy is False, timeout=3000)

    assert window.current_page_name == "blocked"
    assert window.blocked_page.reason == "tv"
    assert window.blocked_page.link == SAFETY_DOCS_URL
    assert window.blocked_page.skill_button.isVisibleTo(window.blocked_page) is False
    assert window.check_page.blocked_link == SAFETY_DOCS_URL


def test_window_takes_an_unprofiled_phone_to_backup_on_the_ads_path(qtbot):
    fake_cli = FakeCli(result=probe(auto_apply_profiles=(), profiles=()))
    context = AppContext.fake(
        translator=Translator("es"),
        cli=fake_cli,
        adb_info=make_info(),
        device_lister=lambda _info: [USB_DEVICE],
    )
    window = MainWindow(context)
    qtbot.addWidget(window)
    window.show()
    window.start_flow()

    qtbot.waitUntil(
        lambda: window.check_page.ads_card.isVisibleTo(window.check_page),
        timeout=5000,
    )
    assert window.current_page_name == "check"
    assert window.check_page.ads_button.text() == "Revisar anuncios y spam"

    window.check_page.ads_button.click()

    assert window.current_page_name == "backup"
    assert context.session.path == "ads"


def test_blocked_phone_can_start_a_new_session_after_volver(qtbot):
    fake_cli = FakeCli(result=probe(is_tv=True))
    context = AppContext.fake(
        translator=Translator("en"),
        cli=fake_cli,
        adb_info=make_info(),
        device_lister=lambda _info: [USB_DEVICE],
    )
    window = MainWindow(context)
    qtbot.addWidget(window)
    window.show()
    window.start_flow()

    qtbot.waitUntil(
        lambda: context.session.state is SessionState.BLOCKED, timeout=5000
    )
    qtbot.waitUntil(lambda: window.check_page.busy is False, timeout=3000)
    assert fake_cli.probe_calls == 1

    window.blocked_page.back_button.click()

    assert window.current_page_name == "welcome"
    assert context.session.state is SessionState.WELCOME
    assert context.session.serial is None
    assert context.session.transport is None
    assert context.session.blocked_reason is None
    assert context.session.blocked_link is None
    assert window.check_page.next_page is None
    assert window.check_page.blocked_reason is None
    assert window.check_page.blocked_link is None
    assert window.check_page.profile_combo.count() == 0
    assert window.check_page.error_label.text() == ""

    fake_cli.probe_result = probe()
    window.welcome_page.usb_button.click()
    window.connect_page.usb_connect_button.click()

    qtbot.waitUntil(
        lambda: window.check_page.continue_button.isEnabled(), timeout=5000
    )
    qtbot.waitUntil(lambda: window.check_page.busy is False, timeout=3000)
    window.check_page.continue_button.click()
    assert context.session.state is SessionState.BACKUP

    assert window.current_page_name == "backup"
    assert context.session.serial == USB_DEVICE.serial
    assert context.session.transport is Transport.USB
    assert context.session.profile_id == "pixel-8"
    assert fake_cli.probe_calls == 2


# ---------------------------------------------------------------------------
# Android 6-7 acknowledgement and Android 5 read-only report (wave B)
# ---------------------------------------------------------------------------

WAVE_B = "CleanYourPhone 0.6.0"


def wave_b_context(cli, language: str = "en") -> AppContext:
    context = AppContext.fake(
        translator=Translator(language), cli=cli, cli_version=WAVE_B
    )
    context.session.attach(USB_DEVICE.serial, Transport.USB)
    return context


def test_android_6_7_needs_acknowledgement(qtbot, fake_cli):
    fake_cli.probe_result = probe(sdk=24, android="7.0")
    context = wave_b_context(fake_cli)
    page = CheckPage(context, fake_cli)
    qtbot.addWidget(page)

    run_check(qtbot, page)

    assert page.untested_label.text() == "Android 6–7: not yet tested on a real phone"
    assert page.ack_box.isHidden() is False
    assert page.ack_box.isChecked() is False
    # No write path can start before the box is ticked.
    assert page.ads_button.isEnabled() is False
    assert page.common_button.isEnabled() is False
    page.ads_button.click()
    page.common_button.click()
    assert page.next_page is None

    page.ack_box.setChecked(True)
    assert page.ads_button.isEnabled() is True
    assert page.common_button.isEnabled() is True
    page.common_button.click()
    assert page.next_page == "backup"
    assert context.session.path == "common"

    # A phone from Android 8 up never asks.
    fake_cli.probe_result = probe()
    other = CheckPage(wave_b_context(fake_cli), fake_cli)
    qtbot.addWidget(other)
    run_check(qtbot, other)
    assert other.ack_box.isHidden() is True
    assert other.ads_button.isEnabled() is True


def test_android_6_7_acknowledgement_is_in_spanish(qtbot, fake_cli):
    fake_cli.probe_result = probe(sdk=23, android="6.0")
    page = CheckPage(wave_b_context(fake_cli, "es"), fake_cli)
    qtbot.addWidget(page)
    run_check(qtbot, page)
    assert page.untested_label.text() == "Android 6–7: aún no probado en un móvil real"
    assert page.ack_box.text() == page.tr("check.untested_ack")
    assert "Recomendado" not in page.ack_box.text()


class ReportCli(FakeCli):
    def __init__(self, sdk: int, stdout: str = "Report written to nowhere.md\n"):
        super().__init__(probe(sdk=sdk, android="5.1"))
        self.run_calls: list[tuple] = []
        self.stdout = stdout

    def run(self, args, timeout=120):
        from cleanyourphone_app.services.cli import CliResult

        self.run_calls.append(tuple(args))
        return CliResult(args=tuple(args), returncode=0, stdout=self.stdout, stderr="")


def test_android_5_shows_read_only_and_report(qtbot):
    cli = ReportCli(sdk=22)
    context = wave_b_context(cli)
    page = CheckPage(context, cli)
    qtbot.addWidget(page)
    run_check(qtbot, page)
    assert page.blocked_reason == "android_read_only"
    assert page.ads_card.isHidden() is True

    blocked = BlockedPage(context)
    qtbot.addWidget(blocked)
    blocked.show_blocked("android_read_only", page.blocked_link)

    assert blocked.reason_label.text() == (
        "Android 5: CleanYourPhone can only show a report on this phone; "
        "it cannot turn apps off without root."
    )
    assert blocked.report_button.isVisibleTo(blocked) is True
    assert blocked.report_button.text() == "View report"
    assert cli.run_calls == []

    blocked.report_button.click()
    qtbot.waitUntil(lambda: blocked.report_output.toPlainText() != "", timeout=3000)
    # Only the read-only report command runs; nothing writes to the phone.
    assert cli.run_calls == [("report",)]
    assert "Report written" in blocked.report_output.toPlainText()

    other = BlockedPage(context)
    qtbot.addWidget(other)
    other.show_blocked("managed", SAFETY_DOCS_URL)
    assert other.report_button.isVisibleTo(other) is False


def test_android_5_text_in_spanish(qtbot):
    context = AppContext.fake(translator=Translator("es"))
    page = BlockedPage(context)
    qtbot.addWidget(page)
    page.show_blocked("android_read_only", SAFETY_DOCS_URL)
    assert page.reason_label.text().startswith("Android 5: ")
    assert "informe" in page.reason_label.text()
    assert page.report_button.text() == "Ver informe"


# ---------------------------------------------------------------------------
# Layout: a short window scrolls, it never squashes
# ---------------------------------------------------------------------------

QWIDGETSIZE_MAX = 16777215


def assert_natural_heights(page) -> None:
    """Every visible label, card and button is at least as tall as it needs."""
    from PySide6.QtWidgets import QAbstractButton, QFrame, QLabel

    for label in page.findChildren(QLabel):
        if not label.isVisibleTo(page):
            continue
        assert label.maximumHeight() == QWIDGETSIZE_MAX, label.objectName()
        needed = (
            label.heightForWidth(label.width())
            if label.wordWrap()
            else label.sizeHint().height()
        )
        assert label.height() >= needed, (label.objectName(), label.text())
    for widget in page.findChildren(QAbstractButton) + page.findChildren(QFrame):
        if isinstance(widget, QLabel) or not widget.isVisibleTo(page):
            continue
        if widget.layout() is not None and widget.layout().hasHeightForWidth():
            needed = widget.layout().totalHeightForWidth(widget.width())
        else:
            needed = widget.minimumSizeHint().height()
        assert widget.height() >= needed, widget.objectName()


def short_check_page(qtbot, fake_cli) -> CheckPage:
    from PySide6.QtWidgets import QWidget

    fake_cli.probe_result = probe(sdk=24, android="7.0")
    page = CheckPage(wave_b_context(fake_cli, "es"), fake_cli)
    # Like the window's page stack: the page gets the space there is, even
    # below its layout's minimum (a top-level page would grow instead).
    host = QWidget()
    qtbot.addWidget(host)
    host.resize(980, 480)
    page.setParent(host)
    page.setGeometry(0, 0, 980, 480)
    page.host = host  # keep the host alive as long as the page
    host.show()
    run_check(qtbot, page)
    qtbot.waitUntil(lambda: page.common_card.isVisibleTo(page), timeout=3000)
    qtbot.wait(50)
    return page


def test_check_page_body_scrolls_in_a_short_window(qtbot, fake_cli):
    from PySide6.QtWidgets import QScrollArea

    page = short_check_page(qtbot, fake_cli)

    assert isinstance(page.scroll, QScrollArea)
    assert page.scroll.widgetResizable() is True
    assert page.scroll.widget() is page.content
    for widget in (
        page.title_label,
        page.details,
        page.untested_label,
        page.ack_box,
        page.ads_card,
        page.common_card,
        page.continue_button,
        page.retry_button,
    ):
        assert page.content.isAncestorOf(widget)
    qtbot.waitUntil(lambda: page.scroll.verticalScrollBar().maximum() > 0, timeout=3000)


def test_check_page_never_squashes_labels_or_cards(qtbot, fake_cli):
    page = short_check_page(qtbot, fake_cli)
    assert_natural_heights(page)
