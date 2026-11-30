"""Wave B: the common-apps path, its test restart and the failure path."""

from __future__ import annotations

import threading
from dataclasses import replace
from pathlib import Path

import pytest

from cleanyourphone_app.domain.models import (
    CommonData,
    CommonRow,
    ProbeData,
    RebootResult,
)
from cleanyourphone_app.domain.apply import ApplyProgress
from cleanyourphone_app.domain.session import SessionState, Transport
from cleanyourphone_app.i18n.translator import Translator
from cleanyourphone_app.services.adb import AdbInfo
from cleanyourphone_app.services.cli import CliError, CliRefused, CliResult
from cleanyourphone_app.ui.app import AppContext
from cleanyourphone_app.ui.main_window import MainWindow
from cleanyourphone_app.ui.pages.check import CheckPage
from cleanyourphone_app.ui.pages.common_review import CommonReviewPage

SERIAL = "usb-1"
BACKUP = Path("C:/backup/20261130_120000")
PASS_CHECKS = [{"check": "Device", "status": "PASS", "detail": "Moto"}]
WAVE_A = "CleanYourPhone 0.5.0"
WAVE_B = "CleanYourPhone 0.6.0"


def probe(**overrides) -> ProbeData:
    fields = {
        "brand": "motorola",
        "model": "moto g24",
        "device": "fogorow",
        "android": "14",
        "sdk": 34,
        "build": "U1TFS34.100-35",
        "fingerprint": "motorola/fogorow/fogorow:14/U1TFS34.100-35:user/release-keys",
        "managed": False,
        "users": 1,
        "is_tv": False,
        "battery": {"level": 80},
        "profiles": (),
        "auto_apply_profiles": (),
    }
    fields.update(overrides)
    return ProbeData(**fields)


def common_row(index: int, risk: str = "low") -> CommonRow:
    return CommonRow(
        package=f"com.common.p{index}",
        name={"en": f"App {index}", "es": f"Aplicación {index}"},
        what={"en": f"Shows offers {index}", "es": f"Muestra ofertas {index}"},
        breaks={"en": "Nothing you use", "es": "Nada que uses"},
        risk=risk,
        alternative=None,
    )


def common_data(count: int = 3, tested: bool = True) -> CommonData:
    return CommonData(
        brand="motorola",
        sdk=34,
        tested_android=tested,
        rows=tuple(common_row(index) for index in range(1, count + 1)),
    )


class FakeCommonCli:
    """A sidecar stand-in for the whole common round (thread safe enough)."""

    def __init__(self, status: str = "ok") -> None:
        self.status = status
        self.probe_result = probe()
        self.common_result = common_data()
        self.disabled: set[str] = set()
        self.reenabled_at_restart: set[str] = set()
        self.disable_calls: list[tuple[str, ...]] = []
        self.reboot_calls = 0
        self.dry_run_calls = 0
        self.bisect_calls: list[str] = []
        self.probe_calls = 0
        # Addresses that no longer answer (an old Wi-Fi debugging port).
        self.dead_serials: set[str] = set()
        # Statuses for later restarts (the final one); ``status`` otherwise.
        self.later_statuses: list[str] = []
        self.serial: str | None = None
        # A restarted phone that is not unlocked yet: its SMS app cannot be read.
        self.phone_locked = False
        # What the probe's unlocked field says; None: older CLI, fall back to verify.
        self.report_unlocked: bool | None = None
        self._lock = threading.Lock()

    def set_serial(self, serial: str | None) -> None:
        self.serial = serial

    def version(self) -> str:
        return WAVE_B

    def probe(self) -> ProbeData:
        with self._lock:
            self.probe_calls += 1
        if self.serial in self.dead_serials:
            raise CliError("device not found")
        if self.report_unlocked is None:
            return self.probe_result
        return replace(self.probe_result, unlocked=self.report_unlocked)

    def connect(self, method, on_event, cancel, timeout=135) -> int:
        return 0

    def common(self, include_all: bool = False) -> CommonData:
        return self.common_result

    def list_disabled(self) -> set[str]:
        return set(self.disabled)

    def disable(self, packages) -> CliResult:
        batch = tuple(packages)
        assert len(batch) <= 5
        self.disable_calls.append(batch)
        self.disabled.update(batch)
        return CliResult(("disable", *batch), 0, "", "")

    def verify(self) -> dict:
        if self.phone_locked:
            return {"checks": [{"check": "SMS", "status": "WARN", "detail": "cannot read"}]}
        return {"checks": [dict(check) for check in PASS_CHECKS]}

    def reboot_wait(self, timeout: int = 180) -> RebootResult:
        self.reboot_calls += 1
        self.disabled -= self.reenabled_at_restart
        status = self.status
        if self.reboot_calls > 1 and self.later_statuses:
            status = self.later_statuses.pop(0)
        self.phone_locked = status == "locked"
        return RebootResult(status=status, message="cli text")

    def restore_dry_run(self) -> CliResult:
        self.dry_run_calls += 1
        return CliResult(("restore", "--dry-run"), 0, "WOULD ENABLE x", "")

    def restore(self) -> CliResult:
        return CliResult(("restore",), 0, "", "")

    def ads(self, lang: str = "en"):
        raise CliError("no ads in this test")

    def bisect(self, sub: str, last_session: bool = False):
        self.bisect_calls.append(sub)
        raise CliError("no search in this test")

    def recheck(self):
        raise CliError("no recheck in this test")


def make_info() -> AdbInfo:
    return AdbInfo(
        path=Path("C:/tools/adb.exe"),
        version=(37, 0, 1),
        version_text="Version 37.0.1",
    )


def common_window(
    qtbot,
    cli: FakeCommonCli,
    count: int = 7,
    transport: Transport = Transport.USB,
    serial: str = SERIAL,
) -> MainWindow:
    """A window on the common path, backed up, with ``count`` apps ticked."""
    context = AppContext.fake(
        translator=Translator("es"),
        cli=cli,
        cli_version=WAVE_B,
        adb_info=make_info(),
        device_lister=lambda _info: [],
    )
    window = MainWindow(context)
    qtbot.addWidget(window)
    window.show()
    window.start_flow()
    session = context.session
    session.attach(serial, transport)
    cli.set_serial(serial)
    session.connected(serial, transport, probe(), None, "device", path="common")
    session.checked(probe())
    session.backup_done(BACKUP)
    session.set_selection(tuple(f"com.common.p{i}" for i in range(1, count + 1)))
    window.show_page("apply")
    return window


def start_round(qtbot, window: MainWindow) -> None:
    window.apply_page.apply_button.click()
    qtbot.waitUntil(lambda: not window.apply_page.busy, timeout=5000)


# ---------------------------------------------------------------------------
# Check: the third choice
# ---------------------------------------------------------------------------


def run_check(qtbot, version: str, result: ProbeData) -> CheckPage:
    cli = FakeCommonCli()
    cli.probe_result = result
    context = AppContext.fake(translator=Translator("es"), cli=cli, cli_version=version)
    context.session.attach(SERIAL, Transport.USB)
    page = CheckPage(context, cli)
    qtbot.addWidget(page)
    page.run()
    qtbot.waitUntil(lambda: page.busy is False, timeout=3000)
    return page


def test_common_choice_only_with_wave_b(qtbot):
    old = run_check(qtbot, WAVE_A, probe())
    # 0.5.0 sidecar: exactly the wave A behaviour, the ads path only.
    assert old.ads_card.isHidden() is False
    assert old.common_card.isHidden() is True
    assert old.untested_label.isHidden() is True

    new = run_check(qtbot, WAVE_B, probe())
    # No profile: both the ads path and the common path.
    assert new.ads_card.isHidden() is False
    assert new.common_card.isHidden() is False
    assert new.common_button.text() == "Limpiar apps comunes (riesgo bajo)"
    assert new.next_page is None

    profiled = run_check(
        qtbot,
        WAVE_B,
        probe(profiles=("moto-g24",), auto_apply_profiles=("moto-g24",)),
    )
    assert profiled.common_card.isHidden() is False
    assert profiled.continue_button.isHidden() is False


def test_android_6_7_shows_the_untested_label(qtbot):
    page = run_check(qtbot, WAVE_B, probe(sdk=24, android="7.0"))
    assert page.untested_label.isHidden() is False
    assert page.untested_label.text() == (
        "Android 6–7: aún no probado en un móvil real"
    )
    assert page.common_card.isHidden() is False


def test_common_choice_goes_to_backup_on_the_common_path(qtbot):
    page = run_check(qtbot, WAVE_B, probe())
    page.common_button.click()
    assert page.next_page == "backup"
    assert page.context.session.path == "common"
    assert page.context.session.profile_id is None


# ---------------------------------------------------------------------------
# The checklist
# ---------------------------------------------------------------------------


def review_page(
    qtbot,
    cli: FakeCommonCli,
    language: str = "es",
    transport: Transport = Transport.USB,
) -> CommonReviewPage:
    context = AppContext.fake(
        translator=Translator(language), cli=cli, cli_version=WAVE_B
    )
    session = context.session
    session.attach(SERIAL, transport)
    session.connected(SERIAL, transport, probe(), None, "device", path="common")
    session.checked(probe())
    session.backup_done(BACKUP)
    page = CommonReviewPage(context, cli)
    qtbot.addWidget(page)
    page.run()
    qtbot.waitUntil(lambda: page.busy is False, timeout=3000)
    return page


def test_nothing_pre_ticked(qtbot):
    cli = FakeCommonCli()
    page = review_page(qtbot, cli)

    assert len(page.row_widgets) == 3
    assert all(not w.checkbox.isChecked() for w in page.row_widgets.values())
    assert page.selected_packages() == ()
    assert page.apply_button.isEnabled() is False

    widget = page.row_widgets["com.common.p1"]
    assert widget.checkbox.text() == "Aplicación 1"
    assert widget.what_label.text() == "Qué hace: Muestra ofertas 1"
    assert widget.breaks_label.text() == "Qué deja de funcionar: Nada que uses"
    assert widget.risk_label.text() == "Riesgo: bajo"

    page.context.translator.set_language("en")
    page.retranslate()
    assert widget.checkbox.text() == "App 1"
    assert widget.risk_label.text() == "Risk: low"

    widget.checkbox.setChecked(True)
    assert page.selected_packages() == ("com.common.p1",)
    assert page.apply_button.isEnabled() is True
    page.apply_button.click()
    assert page.next_page == "apply"
    assert page.context.session.selected_packages == ("com.common.p1",)


def test_review_on_wifi_says_the_app_will_ask_to_reconnect(qtbot):
    wifi_line = (
        "Tu móvil está conectado por Wi-Fi: cuando se reinicie, la conexión se "
        "cortará y la app te pedirá que vuelvas a conectarlo."
    )
    usb = review_page(qtbot, FakeCommonCli())
    assert wifi_line not in usb.restart_note_label.text()

    wifi = review_page(qtbot, FakeCommonCli(), transport=Transport.WIFI)
    wifi.show()
    assert wifi.restart_note_label.text().endswith(wifi_line)
    assert wifi.restart_note_label.text().startswith("La app desactiva primero 5")
    assert wifi.restart_note_label.accessibleName() == wifi.restart_note_label.text()

    wifi.context.translator.set_language("en")
    wifi.retranslate()
    assert wifi.restart_note_label.text().endswith(
        "Your phone is connected over Wi-Fi: when it restarts, the connection "
        "drops and the app will ask you to connect it again."
    )


def test_review_never_says_recommended_and_shows_only_low_rows(qtbot):
    cli = FakeCommonCli()
    cli.common_result = CommonData(
        brand="motorola",
        sdk=34,
        tested_android=True,
        rows=(common_row(1), common_row(2, risk="care"), common_row(3, "expert")),
    )
    page = review_page(qtbot, cli)
    assert list(page.row_widgets) == ["com.common.p1"]
    texts = [page.title_label.text(), page.body_label.text()]
    texts += [w.risk_label.text() for w in page.row_widgets.values()]
    assert not any("ecomend" in text for text in texts)


def test_review_empty_list_says_so(qtbot):
    cli = FakeCommonCli()
    cli.common_result = common_data(count=0)
    page = review_page(qtbot, cli)
    assert page.empty_label.isHidden() is False
    assert page.apply_button.isEnabled() is False


def test_review_refusal_changes_nothing_and_offers_retry(qtbot):
    cli = FakeCommonCli()

    def refuse(include_all: bool = False):
        raise CliRefused("exited with 2", "Refusing to suggest changes.")

    cli.common = refuse  # type: ignore[method-assign]
    page = review_page(qtbot, cli)
    assert page.error_label.text() == (
        "CleanYourPhone no va a sugerir cambios en este móvil ahora mismo. "
        "No se ha cambiado nada."
    )
    assert page.retry_button.isHidden() is False
    assert page.apply_button.isEnabled() is False
    assert cli.disable_calls == []


def test_review_untested_android_shows_the_label(qtbot):
    cli = FakeCommonCli()
    cli.common_result = common_data(tested=False)
    page = review_page(qtbot, cli)
    assert page.untested_label.isHidden() is False


# ---------------------------------------------------------------------------
# The round: first batch, test restart, then the rest
# ---------------------------------------------------------------------------


def test_restart_check_after_first_batch(qtbot):
    cli = FakeCommonCli()
    window = common_window(qtbot, cli, count=7)

    start_round(qtbot, window)
    qtbot.waitUntil(lambda: window.current_page_name == "restart_check", timeout=5000)

    assert cli.disable_calls == [tuple(f"com.common.p{i}" for i in range(1, 6))]
    assert cli.reboot_calls == 1
    page = window.restart_check_page
    assert page.title_label.text() == (
        "Comprueba llamadas, SMS, cámara y pantalla de inicio"
    )
    assert page.all_good_button.text() == "Todo bien"
    assert page.something_wrong_button.text() == "Algo falla"
    assert page.undo_button.isHidden() is True
    assert page.search_button.isHidden() is True
    # The apply worker is finished: no write holds the phone while waiting.
    assert window.context.write_lock.busy is False
    assert window.context.session.state is SessionState.APPLYING


def test_all_good_runs_the_rest(qtbot):
    cli = FakeCommonCli()
    window = common_window(qtbot, cli, count=7)
    start_round(qtbot, window)
    qtbot.waitUntil(lambda: window.current_page_name == "restart_check", timeout=5000)

    window.restart_check_page.all_good_button.click()
    qtbot.waitUntil(lambda: window.current_page_name == "done", timeout=5000)

    assert cli.disable_calls == [
        tuple(f"com.common.p{i}" for i in range(1, 6)),
        ("com.common.p6", "com.common.p7"),
    ]
    # The test restart, then one final restart after the rest.
    assert cli.reboot_calls == 2
    assert window.context.session.state is SessionState.DONE
    assert window.done_page.count_label.text() == "Apps desactivadas ahora: 7"


def test_something_broke_offers_undo_and_bisect(qtbot):
    cli = FakeCommonCli()
    window = common_window(qtbot, cli, count=7)
    start_round(qtbot, window)
    qtbot.waitUntil(lambda: window.current_page_name == "restart_check", timeout=5000)

    page = window.restart_check_page
    page.something_wrong_button.click()
    assert page.undo_button.isHidden() is False
    assert page.search_button.isHidden() is False
    assert page.undo_button.text() == "Deshacer todo"
    assert page.all_good_button.isHidden() is True

    page.undo_button.click()
    qtbot.waitUntil(lambda: window.current_page_name == "done", timeout=5000)
    # Undo starts with the dry-run preview and asks before restoring.
    qtbot.waitUntil(lambda: cli.dry_run_calls == 1, timeout=5000)
    qtbot.waitUntil(
        lambda: window.done_page.confirm_panel.isHidden() is False, timeout=5000
    )
    # No further batch ran.
    assert len(cli.disable_calls) == 1
    assert window.done_page.count_label.text() == "Apps desactivadas ahora: 5"


def test_something_broke_search_opens_the_wizard(qtbot):
    cli = FakeCommonCli()
    window = common_window(qtbot, cli, count=7)
    start_round(qtbot, window)
    qtbot.waitUntil(lambda: window.current_page_name == "restart_check", timeout=5000)

    page = window.restart_check_page
    page.something_wrong_button.click()
    page.search_button.click()

    assert window.current_page_name == "bisect"
    qtbot.waitUntil(lambda: cli.bisect_calls == ["status"], timeout=5000)
    assert len(cli.disable_calls) == 1
    assert window.context.session.state is SessionState.DONE


def test_something_broke_search_shows_an_unsure_search(qtbot):
    from cleanyourphone_app.domain.models import BisectState

    cli = FakeCommonCli()
    window = common_window(qtbot, cli, count=7)
    start_round(qtbot, window)
    qtbot.waitUntil(lambda: window.current_page_name == "restart_check", timeout=5000)

    def bisect(sub: str, last_session: bool = False) -> BisectState:
        cli.bisect_calls.append(sub)
        return BisectState.from_dict(
            {"state": "unsure", "testing": [], "remaining": 0, "steps_left": 0,
             "culprit": None, "pending": None, "together": [],
             "dropped": {"kind": "disabled", "package": "com.common.p2", "name": ""}}
        )

    cli.bisect = bisect
    page = window.restart_check_page
    page.something_wrong_button.click()
    page.search_button.click()

    wizard = window.bisect_page
    qtbot.waitUntil(lambda: wizard.screen == "unsure", timeout=5000)
    assert cli.bisect_calls == ["status"]
    assert "com.common.p2" in wizard.body_label.text()
    assert wizard.restart_button.isVisibleTo(wizard)
    assert wizard.abort_button.isVisibleTo(wizard)
    assert not wizard.start_button.isVisibleTo(wizard)


REASONS = {
    "timeout": "El móvil no volvió a tiempo después del reinicio.",
    "unauthorized": "El móvil volvió, pero no está autorizado.",
    "wifi_dropped": "La conexión Wi-Fi se cortó con el reinicio, como suele pasar.",
    "different_phone": "Este no es el mismo móvil.",
}
# Statuses that only lost the connection: the same phone back resumes.
RESUMABLE = ("timeout", "wifi_dropped")


@pytest.mark.parametrize("status", ["different_phone", "unauthorized"])
def test_restart_failure_stops_the_round(qtbot, status):
    cli = FakeCommonCli(status=status)
    window = common_window(qtbot, cli, count=7)
    start_round(qtbot, window)

    page = window.apply_page
    assert window.current_page_name == "apply"
    assert REASONS[status] in page.error_label.text()
    assert "No se desactivará ninguna app más." in page.error_label.text()
    assert page.reconnect_button.isHidden() is False
    assert page.reconnect_button.text() == "Reconectar"
    # Undo comes once the phone is connected again.
    assert page.undo_button.isHidden() is True
    assert len(cli.disable_calls) == 1
    assert window.restart_check_page.all_good_button.isEnabled() is False

    page.reconnect_button.click()
    qtbot.waitUntil(lambda: page.undo_button.isHidden() is False, timeout=5000)
    assert len(cli.disable_calls) == 1
    assert window.current_page_name == "apply"


@pytest.mark.parametrize("status", RESUMABLE)
def test_lost_test_restart_then_same_phone_goes_to_the_restart_check(qtbot, status):
    cli = FakeCommonCli(status=status)
    cli.later_statuses = ["ok"]
    window = common_window(qtbot, cli, count=7)
    start_round(qtbot, window)

    page = window.apply_page
    assert window.current_page_name == "apply"
    assert REASONS[status] in page.error_label.text()
    # Not "no more apps": the round goes on once this phone is back.
    assert "No se desactivará ninguna app más." not in page.error_label.text()
    assert (
        "Cuando vuelvas a conectar este mismo móvil, la app seguirá con la ronda."
        in page.error_label.text()
    )
    assert page.undo_button.isHidden() is True

    page.reconnect_button.click()
    qtbot.waitUntil(lambda: window.current_page_name == "restart_check", timeout=5000)
    assert len(cli.disable_calls) == 1
    assert window.context.write_lock.busy is False
    assert window.restart_check_page.all_good_button.isEnabled() is True

    window.restart_check_page.all_good_button.click()
    qtbot.waitUntil(lambda: window.current_page_name == "done", timeout=5000)
    assert len(cli.disable_calls) == 2
    assert cli.reboot_calls == 2
    assert window.done_page.count_label.text() == "Apps desactivadas ahora: 7"


def test_changed_device_key_stops_the_round(qtbot):
    cli = FakeCommonCli(status="different_phone")
    window = common_window(qtbot, cli, count=7)
    start_round(qtbot, window)

    page = window.apply_page
    assert "Conecta el móvil que estabas limpiando." in page.error_label.text()
    assert window.current_page_name == "apply"

    # Another phone is still attached: no undo on it.
    cli.probe_result = probe(model="Galaxy A15", build="UP1A.231005.007")
    page.reconnect_button.click()
    qtbot.waitUntil(lambda: cli.probe_calls == 1, timeout=5000)
    qtbot.waitUntil(lambda: not page.reconnect_busy, timeout=5000)
    assert page.undo_button.isHidden() is True
    assert "sigue sin ser el móvil" in page.status_label.text()

    # The original phone is back: undo is offered, and still no batch ran.
    cli.probe_result = probe()
    page.reconnect_button.click()
    qtbot.waitUntil(lambda: page.undo_button.isHidden() is False, timeout=5000)
    assert len(cli.disable_calls) == 1


def test_done_counts_true(qtbot):
    cli = FakeCommonCli()
    cli.disabled = {"com.common.p7"}  # already off before the round
    cli.reenabled_at_restart = {"com.common.p2"}  # the phone turned it back on
    window = common_window(qtbot, cli, count=7)
    start_round(qtbot, window)
    qtbot.waitUntil(lambda: window.current_page_name == "restart_check", timeout=5000)
    window.restart_check_page.all_good_button.click()
    qtbot.waitUntil(lambda: window.current_page_name == "done", timeout=5000)

    # Sent: p1-p6 (p7 was already off). Off now and changed by this round:
    # p1, p3, p4, p5, p6.
    assert window.done_page.count_label.text() == (
        "Apps desactivadas ahora: 5. Ya estaban desactivadas: 1."
    )


def test_final_restart_failure_stops_with_the_reason(qtbot):
    cli = FakeCommonCli()
    cli.later_statuses = ["timeout"]
    window = common_window(qtbot, cli, count=7)
    start_round(qtbot, window)
    qtbot.waitUntil(lambda: window.current_page_name == "restart_check", timeout=5000)
    window.restart_check_page.all_good_button.click()
    qtbot.waitUntil(lambda: window.apply_page.restart_failed, timeout=5000)
    qtbot.waitUntil(lambda: not window.apply_page.busy, timeout=5000)

    page = window.apply_page
    assert window.current_page_name == "apply"
    assert cli.reboot_calls == 2
    assert len(cli.disable_calls) == 2
    assert REASONS["timeout"] in page.error_label.text()
    assert "ya estaban desactivadas antes de este reinicio" in page.error_label.text()
    assert page.reconnect_button.isHidden() is False
    assert page.connect_again_button.isHidden() is False
    assert page.undo_later_label.isHidden() is False
    assert page.undo_button.isHidden() is True
    assert (
        "Cuando vuelvas a conectar este mismo móvil, la app terminará la ronda."
        in page.error_label.text()
    )

    # The same phone answers again: the final restart counts as done.
    page.reconnect_button.click()
    qtbot.waitUntil(lambda: window.current_page_name == "done", timeout=5000)
    assert len(cli.disable_calls) == 2
    assert cli.reboot_calls == 2
    assert window.context.session.state is SessionState.DONE
    assert window.done_page.count_label.text() == "Apps desactivadas ahora: 7"


def test_final_restart_failure_with_another_phone_never_ends_the_round(qtbot):
    cli = FakeCommonCli()
    cli.later_statuses = ["wifi_dropped"]
    window = common_window(qtbot, cli, count=7)
    start_round(qtbot, window)
    qtbot.waitUntil(lambda: window.current_page_name == "restart_check", timeout=5000)
    window.restart_check_page.all_good_button.click()
    qtbot.waitUntil(lambda: window.apply_page.restart_failed, timeout=5000)
    qtbot.waitUntil(lambda: not window.apply_page.busy, timeout=5000)

    page = window.apply_page
    cli.probe_result = probe(model="Galaxy A15", build="UP1A.231005.007")
    page.reconnect_button.click()
    qtbot.waitUntil(lambda: cli.probe_calls == 1, timeout=5000)
    qtbot.waitUntil(lambda: not page.reconnect_busy, timeout=5000)
    assert window.current_page_name == "apply"
    assert page.restart_failed is True
    assert "sigue sin ser el móvil" in page.status_label.text()
    assert page.undo_button.isHidden() is True


OLD_WIFI = "192.168.1.20:37001"
NEW_WIFI = "192.168.1.20:41555"


def test_wifi_drop_old_address_dead_connect_again_then_the_round_goes_on(qtbot):
    cli = FakeCommonCli(status="wifi_dropped")
    cli.later_statuses = ["ok"]
    window = common_window(
        qtbot, cli, count=7, transport=Transport.WIFI, serial=OLD_WIFI
    )
    session = window.context.session
    start_round(qtbot, window)

    page = window.apply_page
    # The plain line about undoing later is always there after a stop.
    assert page.undo_later_label.isHidden() is False
    assert "No se pierde nada" in page.undo_later_label.text()

    # The old Wi-Fi port never answers again.
    cli.dead_serials = {OLD_WIFI}
    page.reconnect_button.click()
    qtbot.waitUntil(lambda: cli.probe_calls == 1, timeout=5000)
    qtbot.waitUntil(lambda: not page.reconnect_busy, timeout=5000)
    assert page.undo_button.isHidden() is True
    assert "Conectar de nuevo" in page.status_label.text()
    assert page.connect_again_button.isHidden() is False

    # Connect again: Connect, in reattach mode, finds the phone at a new
    # address; nothing is recorded before Apply checks it is the same phone.
    page.connect_again_button.click()
    assert window.current_page_name == "connect"
    assert window.connect_page.reattach_back_button.isHidden() is False
    window.connect_page._finish_connected(NEW_WIFI, Transport.WIFI)
    # The same phone: the test restart counts as done; the restart check opens.
    qtbot.waitUntil(lambda: window.current_page_name == "restart_check", timeout=5000)

    assert session.serial == NEW_WIFI
    assert cli.serial == NEW_WIFI
    assert session.state is SessionState.APPLYING
    assert page.restart_failed is False
    assert len(cli.disable_calls) == 1
    assert window.context.write_lock.busy is False

    # "Todo bien": the remaining batches run on the new address, then the
    # final restart, then Done.
    window.restart_check_page.all_good_button.click()
    qtbot.waitUntil(lambda: window.current_page_name == "done", timeout=5000)
    assert cli.disable_calls[1] == ("com.common.p6", "com.common.p7")
    assert cli.reboot_calls == 2
    assert window.done_page.count_label.text() == "Apps desactivadas ahora: 7"


def test_connect_again_finds_another_phone_keeps_the_old_address(qtbot):
    cli = FakeCommonCli(status="wifi_dropped")
    window = common_window(
        qtbot, cli, count=7, transport=Transport.WIFI, serial=OLD_WIFI
    )
    start_round(qtbot, window)
    page = window.apply_page

    page.connect_again_button.click()
    cli.probe_result = probe(model="Galaxy A15", build="UP1A.231005.007")
    window.connect_page._finish_connected("usb-other", Transport.USB)
    qtbot.waitUntil(lambda: cli.probe_calls == 1, timeout=5000)
    qtbot.waitUntil(lambda: not page.reconnect_busy, timeout=5000)

    assert page.undo_button.isHidden() is True
    assert "sigue sin ser el móvil" in page.status_label.text()
    assert window.context.session.serial == OLD_WIFI
    assert cli.serial == OLD_WIFI
    # Another phone never continues the round: still stopped, no restart check.
    assert window.current_page_name == "apply"
    assert page.restart_failed is True
    assert window.restart_check_page.all_good_button.isEnabled() is False
    assert len(cli.disable_calls) == 1
    assert cli.reboot_calls == 1


def test_connect_again_back_returns_to_the_round(qtbot):
    cli = FakeCommonCli(status="wifi_dropped")
    window = common_window(qtbot, cli, count=7)
    start_round(qtbot, window)
    window.apply_page.connect_again_button.click()
    assert window.current_page_name == "connect"

    window.connect_page.reattach_back_button.click()

    assert window.current_page_name == "apply"
    assert window.connect_page.reattach_back_button.isHidden() is True
    assert window.apply_page.connect_again_button.isHidden() is False


def test_refused_answer_asks_again(qtbot, monkeypatch):
    cli = FakeCommonCli()
    window = common_window(qtbot, cli, count=7)
    start_round(qtbot, window)
    qtbot.waitUntil(lambda: window.current_page_name == "restart_check", timeout=5000)
    page = window.restart_check_page

    monkeypatch.setattr(window.apply_page, "continue_common", lambda: False)
    page.all_good_button.click()
    assert window.current_page_name == "restart_check"
    assert page.all_good_button.isEnabled() is True
    assert page.something_wrong_button.isEnabled() is True

    monkeypatch.setattr(window.apply_page, "stop_common", lambda: False)
    page.something_wrong_button.click()
    page.undo_button.click()
    assert page.undo_button.isHidden() is False
    assert page.undo_button.isEnabled() is True
    page.search_button.click()
    assert page.search_button.isEnabled() is True
    assert len(cli.disable_calls) == 1


def test_stop_is_not_offered_during_the_first_batch_and_test_restart(qtbot):
    cli = FakeCommonCli()
    window = common_window(qtbot, cli, count=7)
    page = window.apply_page
    page.apply_button.click()
    # The first batch and the test restart always run to the end.
    assert page.busy is True
    assert page.stop_button.isHidden() is True
    qtbot.waitUntil(lambda: window.current_page_name == "restart_check", timeout=5000)

    window.restart_check_page.all_good_button.click()
    # The remaining batches can still be stopped after the current one.
    assert page.busy is True
    assert page.stop_button.isHidden() is False
    qtbot.waitUntil(lambda: window.current_page_name == "done", timeout=5000)


# ---------------------------------------------------------------------------
# A phone that restarted but is still locked
# ---------------------------------------------------------------------------


def test_unlock_line_is_shown_while_the_phone_restarts(qtbot):
    cli = FakeCommonCli()
    window = common_window(qtbot, cli, count=7)
    page = window.apply_page
    page._on_progress(ApplyProgress(1, 2, ("com.common.p1",), (), "restarting"))
    assert page.unlock_label.isHidden() is False
    assert page.unlock_label.text() == "Desbloquea el móvil con tu PIN, patrón o contraseña."
    assert Translator("en").tr("apply.restarting_unlock") == (
        "Unlock the phone with your PIN, pattern or password."
    )


def test_locked_test_restart_then_unlocked_goes_to_the_restart_check(qtbot):
    cli = FakeCommonCli(status="locked")
    window = common_window(qtbot, cli, count=7)
    start_round(qtbot, window)

    page = window.apply_page
    assert window.current_page_name == "apply"
    assert page.unlock_label.isHidden() is True
    assert "sigue bloqueado" in page.error_label.text()
    assert "No se desactivará ninguna app más." not in page.error_label.text()
    assert page.reconnect_button.isHidden() is False
    assert page.reconnect_button.text() == "Ya lo he desbloqueado"
    assert page.connect_again_button.isHidden() is True
    assert page.undo_button.isHidden() is False  # the stop path keeps Undo
    assert len(cli.disable_calls) == 1

    # Still locked: the read-only check fails and the round stays stopped.
    page.reconnect_button.click()
    qtbot.waitUntil(lambda: cli.probe_calls == 1, timeout=5000)
    qtbot.waitUntil(lambda: not page.busy and not page.reconnect_busy, timeout=5000)
    assert window.current_page_name == "apply"
    assert "sigue bloqueado" in page.error_label.text()
    assert page.undo_button.isHidden() is False
    assert cli.reboot_calls == 1

    cli.phone_locked = False
    page.reconnect_button.click()
    qtbot.waitUntil(lambda: window.current_page_name == "restart_check", timeout=5000)
    assert len(cli.disable_calls) == 1
    assert cli.reboot_calls == 1  # never restarted again
    assert window.context.write_lock.busy is False

    cli.status = "ok"
    window.restart_check_page.all_good_button.click()
    qtbot.waitUntil(lambda: window.current_page_name == "done", timeout=5000)
    assert len(cli.disable_calls) == 2
    assert window.done_page.count_label.text() == "Apps desactivadas ahora: 7"


def test_locked_final_restart_then_unlocked_is_done(qtbot):
    cli = FakeCommonCli()
    cli.later_statuses = ["locked"]
    window = common_window(qtbot, cli, count=7)
    start_round(qtbot, window)
    qtbot.waitUntil(lambda: window.current_page_name == "restart_check", timeout=5000)
    window.restart_check_page.all_good_button.click()
    qtbot.waitUntil(lambda: window.apply_page.restart_failed, timeout=5000)
    qtbot.waitUntil(lambda: not window.apply_page.busy, timeout=5000)

    page = window.apply_page
    assert "sigue bloqueado" in page.error_label.text()
    assert "la app termina la ronda" in page.error_label.text()
    cli.phone_locked = False
    page.reconnect_button.click()
    qtbot.waitUntil(lambda: window.current_page_name == "done", timeout=5000)
    assert cli.reboot_calls == 2
    assert window.context.session.state is SessionState.DONE


def test_locked_with_another_phone_never_continues(qtbot):
    cli = FakeCommonCli(status="locked")
    window = common_window(qtbot, cli, count=7)
    start_round(qtbot, window)
    page = window.apply_page
    cli.phone_locked = False
    cli.probe_result = probe(model="Galaxy A15", build="UP1A.231005.007")
    page.reconnect_button.click()
    qtbot.waitUntil(lambda: cli.probe_calls == 1, timeout=5000)
    qtbot.waitUntil(lambda: not page.reconnect_busy, timeout=5000)
    assert window.current_page_name == "apply"
    assert page.restart_failed is True
    assert "sigue sin ser el móvil" in page.status_label.text()
    assert cli.reboot_calls == 1
    assert len(cli.disable_calls) == 1


def test_locked_uses_the_cli_unlocked_signal_over_verify(qtbot):
    cli = FakeCommonCli(status="locked")
    cli.report_unlocked = False
    window = common_window(qtbot, cli, count=7)
    start_round(qtbot, window)
    page = window.apply_page

    # verify would pass, but the CLI says the phone is still locked.
    cli.phone_locked = False
    page.reconnect_button.click()
    qtbot.waitUntil(lambda: cli.probe_calls == 1, timeout=5000)
    qtbot.waitUntil(lambda: not page.busy and not page.reconnect_busy, timeout=5000)
    assert window.current_page_name == "apply"
    assert "sigue bloqueado" in page.error_label.text()
    assert cli.reboot_calls == 1

    # The CLI says unlocked, although verify still shows an SMS WARN.
    cli.report_unlocked = True
    cli.phone_locked = True
    page.reconnect_button.click()
    qtbot.waitUntil(lambda: window.current_page_name == "restart_check", timeout=5000)
    assert cli.reboot_calls == 1


def test_apply_body_accessible_name_follows_the_common_text(qtbot):
    window = common_window(qtbot, FakeCommonCli(), count=3)
    page = window.apply_page
    assert "se reinicia" in page.body_label.text()
    assert page.body_label.accessibleName() == page.body_label.text()


# ---------------------------------------------------------------------------
# A phone that dropped off USB after the restart is not "locked"
# ---------------------------------------------------------------------------


def test_disconnected_restart_says_not_connected_and_resumes_once_same_phone_unlocked(qtbot):
    cli = FakeCommonCli(status="disconnected")
    cli.report_unlocked = False
    window = common_window(qtbot, cli, count=7)
    start_round(qtbot, window)

    page = window.apply_page
    assert window.current_page_name == "apply"
    text = page.error_label.text()
    assert "no aparece conectado" in text
    assert "Permitir depuración USB" in text
    assert "bloqueado" not in text
    assert page.reconnect_button.isHidden() is False
    assert page.reconnect_button.text() == "Ya está conectado"
    assert page.connect_again_button.isHidden() is False
    assert page.connect_again_button.text() == "Conectar de nuevo"
    assert len(cli.disable_calls) == 1

    # Answers, but is still locked: the same check as for `locked` keeps the round stopped.
    page.reconnect_button.click()
    qtbot.waitUntil(lambda: cli.probe_calls == 1, timeout=5000)
    qtbot.waitUntil(lambda: not page.busy and not page.reconnect_busy, timeout=5000)
    assert window.current_page_name == "apply"
    assert cli.reboot_calls == 1

    cli.report_unlocked = True
    page.reconnect_button.click()
    qtbot.waitUntil(lambda: window.current_page_name == "restart_check", timeout=5000)
    assert cli.reboot_calls == 1  # never restarted again
    assert len(cli.disable_calls) == 1


def test_disconnected_texts_exist_in_both_languages():
    en, es = Translator("en"), Translator("es")
    assert es.tr("apply.connected") == "Ya está conectado"
    assert en.tr("apply.connected") == "It's connected"
    assert es.tr("apply.restart_reason.disconnected") == (
        "El móvil no aparece conectado. Revisa el cable, desbloquéalo y acepta "
        "«Permitir depuración USB» si te lo pide."
    )
    assert "Allow USB debugging" in en.tr("apply.restart_reason.disconnected")
