"""Guides page and the brand hints shown on Check."""

from __future__ import annotations

import threading

from PySide6.QtGui import QColor, QImage
from test_ui_check import USB_DEVICE, run_check
from test_ui_check import FakeCli as CheckCli

from cleanyourphone_app.domain.models import AdsData, ConnectEvent, Hint
from cleanyourphone_app.domain.session import Transport
from cleanyourphone_app.i18n.translator import Translator
from cleanyourphone_app.services.cli import CliResult
from cleanyourphone_app.ui.app import AppContext
from cleanyourphone_app.ui.pages import guides as guides_module
from cleanyourphone_app.ui.pages.ads_review import AdsReviewPage
from cleanyourphone_app.ui.pages.check import CheckPage
from cleanyourphone_app.ui.pages.done import DonePage
from cleanyourphone_app.ui.pages.guides import GuidesPage

PAYLOAD = {
    "brand": "xiaomi",
    "sdk": 34,
    "silence_supported": True,
    "rows": [],
    "guides": [
        {
            "brand": "xiaomi",
            "title": "Xiaomi: recomendaciones",
            "steps": ["Abre Ajustes.", "Apaga Recomendaciones personalizadas."],
            "open": [
                {"package": "com.miui.msa.global", "screen": "app"},
                {"package": "com.miui.analytics", "screen": "notifications"},
            ],
        }
    ],
}


class GuidesCli:
    def __init__(self, payload=PAYLOAD, returncode=0):
        self.payload = payload
        self.returncode = returncode
        self.ads_calls: list[str] = []
        self.open_calls: list[tuple[str, bool]] = []
        self.open_threads: list[int] = []
        self.release: threading.Event | None = None

    def ads(self, lang: str = "en") -> AdsData:
        self.ads_calls.append(lang)
        return AdsData.from_dict(self.payload)

    def ads_open(self, package: str, notifications: bool = False) -> CliResult:
        self.open_calls.append((package, notifications))
        self.open_threads.append(threading.get_ident())
        if self.release is not None:
            self.release.wait(3)
        return CliResult(("ads", "open", package), self.returncode, "", "")


def load(qtbot, page: GuidesPage) -> None:
    page.run()
    qtbot.waitUntil(lambda: not page._busy and bool(page.sections), timeout=3000)


# ------------------------------------------------------------------- hints


def test_connected_event_hints_reach_the_session_through_connect(qtbot, tmp_path):
    from test_ui_connect import FakeCli as ConnectFakeCli
    from test_ui_connect import qr_page, settle

    hint = {
        "code": "xiaomi_security_settings",
        "message": "USB debugging (Security settings)",
        "next": "",
    }
    cli = ConnectFakeCli(
        [
            ConnectEvent.from_dict(
                {
                    "event": "connected",
                    "message": "m",
                    "next": "",
                    "serial": "adb-X",
                    "transport": "wifi",
                    "hints": [hint],
                }
            )
        ]
    )
    page, context = qr_page(qtbot, tmp_path, cli)
    page.qr_start_button.click()
    qtbot.waitUntil(lambda: page.next_page == "check", timeout=3000)
    settle(qtbot, page)
    assert [h.code for h in context.session.hints] == ["xiaomi_security_settings"]
    assert context.session.hints_known is True


def make_check(qtbot, language, hints):
    context = AppContext.fake(translator=Translator(language))
    context.session.attach(USB_DEVICE.serial, Transport.USB)
    context.session.set_hints(hints)
    page = CheckPage(context, CheckCli())
    qtbot.addWidget(page)
    run_check(qtbot, page)
    return page


def test_known_hint_is_shown_in_spanish_under_antes_de_seguir(qtbot):
    page = make_check(
        qtbot,
        "es",
        (Hint("xiaomi_security_settings", "USB debugging (Security settings)", ""),),
    )
    assert page.hints_card.isHidden() is False
    assert page.hints_title_label.text() == "Antes de seguir"
    text = page.hint_labels[0].text()
    assert "Depuración USB (ajustes de seguridad)" in text
    assert "Opciones para desarrolladores" in text


def test_oplus_hint_uses_the_spanish_menu_name(qtbot):
    page = make_check(
        qtbot, "es", (Hint("oplus_permission_monitoring", "Disable permission monitoring", ""),)
    )
    text = page.hint_labels[0].text()
    assert "activa la opción «Desactivar la supervisión de permisos»" in text


def test_oplus_hint_in_english_says_turn_on_the_option(qtbot):
    page = make_check(
        qtbot, "en", (Hint("oplus_permission_monitoring", "x", ""),)
    )
    assert (
        'turn on the option "Disable permission monitoring"'
        in page.hint_labels[0].text()
    )


def test_unknown_hint_code_falls_back_to_the_cli_text(qtbot):
    page = make_check(qtbot, "es", (Hint("brand_new", "Turn on the thing.", ""),))
    assert page.hint_labels[0].text().endswith("Turn on the thing.")


def test_no_hints_means_no_card(qtbot):
    page = make_check(qtbot, "es", ())
    assert page.hints_card.isHidden() is True


def test_hints_follow_the_language_switch(qtbot):
    page = make_check(
        qtbot, "en", (Hint("xiaomi_security_settings", "x", ""),)
    )
    assert page.hints_title_label.text() == "Before you continue"
    page.context.translator.set_language("es")
    page.retranslate()
    assert page.hints_title_label.text() == "Antes de seguir"


# ------------------------------------------------------------------ guides


def make_page(qtbot, cli=None, language="es"):
    cli = cli or GuidesCli()
    page = GuidesPage(AppContext.fake(translator=Translator(language)), cli)
    qtbot.addWidget(page)
    return page, cli


def test_guides_page_renders_numbered_steps_and_open_buttons(qtbot):
    page, cli = make_page(qtbot)
    load(qtbot, page)

    assert cli.ads_calls == ["es"]
    section = page.sections[0]
    assert section.title_label.text() == "Xiaomi: recomendaciones"
    assert [s.text() for s in section.step_labels] == [
        "1. Abre Ajustes.",
        "2. Apaga Recomendaciones personalizadas.",
    ]
    assert [e.button.text() for e in section.entries] == ["Abrir en el móvil"] * 2
    names = [e.button.accessibleName() for e in section.entries]
    assert all(names) and len(set(names)) == 2
    assert page.back_button.property("primary") is True
    assert section.screenshots == []


def test_open_button_calls_ads_open_off_the_ui_thread(qtbot):
    page, cli = make_page(qtbot)
    load(qtbot, page)
    app_entry, notif_entry = page.sections[0].entries
    cli.release = threading.Event()

    app_entry.button.click()
    qtbot.waitUntil(lambda: cli.open_calls == [("com.miui.msa.global", False)])
    # Still blocked in the worker: the UI thread is free and the button is off.
    assert app_entry.button.isEnabled() is False
    assert app_entry.status_label.text() == "Abriendo en el móvil..."
    cli.release.set()
    qtbot.waitUntil(lambda: app_entry.button.isEnabled(), timeout=3000)
    assert app_entry.status_label.text() == "Abierto en el móvil"
    assert cli.open_threads[0] != threading.get_ident()

    notif_entry.button.click()
    qtbot.waitUntil(lambda: len(cli.open_calls) == 2, timeout=3000)
    assert cli.open_calls[1] == ("com.miui.analytics", True)


def test_open_failure_says_to_follow_the_steps_by_hand(qtbot):
    page, _cli = make_page(qtbot, GuidesCli(returncode=2))
    load(qtbot, page)
    entry = page.sections[0].entries[0]

    entry.button.click()
    qtbot.waitUntil(
        lambda: entry.status_label.text() == "No se pudo abrir; sigue los pasos a mano",
        timeout=3000,
    )
    assert entry.button.isEnabled() is True


def test_guides_text_is_fetched_in_the_chosen_language(qtbot):
    page, cli = make_page(qtbot, language="en")
    load(qtbot, page)
    assert cli.ads_calls == ["en"]
    assert page.sections[0].entries[0].button.text() == "Open on the phone"


def test_screenshot_is_shown_only_when_the_file_exists(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr(guides_module, "_ADS_DIR", tmp_path)
    page, _ = make_page(qtbot)
    load(qtbot, page)
    assert page.sections[0].screenshots == []

    image = QImage(40, 80, QImage.Format.Format_RGB32)
    image.fill(QColor("white"))
    assert image.save(str(tmp_path / "xiaomi-2.png"))
    page.run()
    qtbot.waitUntil(lambda: not page._busy, timeout=3000)
    shots = page.sections[0].screenshots
    assert len(shots) == 1
    assert shots[0].objectName() == "guide_screenshot_2"
    assert guides_module.screenshot_path("xiaomi", 1) is None


def test_empty_guides_say_so(qtbot):
    page, _ = make_page(qtbot, GuidesCli({**PAYLOAD, "guides": []}))
    page.run()
    qtbot.waitUntil(lambda: not page._busy and page.ads is not None, timeout=3000)
    assert page.empty_label.isHidden() is False


# --------------------------------------------------------------- reachable


def test_ads_review_and_done_lead_to_the_guides(qtbot):
    context = AppContext.fake(translator=Translator("es"))
    review = AdsReviewPage(context, GuidesCli())
    qtbot.addWidget(review)
    assert review.guides_button.text() == (
        "Ver cómo apagar anuncios en los ajustes del móvil"
    )
    with qtbot.waitSignal(review.navigate) as blocker:
        review.guides_button.click()
    assert blocker.args == ["guides"]

    done = DonePage(context)
    qtbot.addWidget(done)
    with qtbot.waitSignal(done.navigate) as blocker:
        done.guides_button.click()
    assert blocker.args == ["guides"]


def test_main_window_returns_from_guides_to_the_caller(qtbot):
    from cleanyourphone_app.ui.main_window import MainWindow

    window = MainWindow(AppContext.fake(translator=Translator("es")))
    qtbot.addWidget(window)
    window._ensure_real_pages()
    window.show_page("ads_review")
    window.show_page("guides")
    window.guides_page.back_requested.emit()
    assert window.stack.currentWidget() is window.ads_review_page
    window.show_page("done")
    window.show_page("guides")
    window.guides_page.back_requested.emit()
    assert window.stack.currentWidget() is window.done_page


# ------------------------------------------- hints without a connected event


class HintCli(CheckCli):
    """Check-page CLI whose `connect --usb` reports the brand hints."""

    def __init__(self, hints=(), error=None):
        super().__init__()
        self.hints = hints
        self.connect_error = error
        self.connect_calls: list[tuple[str, float]] = []

    def connect(self, method, on_event, cancel, timeout=135) -> int:
        self.connect_calls.append((method, timeout))
        if self.connect_error is not None:
            raise self.connect_error
        on_event(
            ConnectEvent.from_dict(
                {
                    "event": "connected",
                    "message": "m",
                    "next": "",
                    "serial": USB_DEVICE.serial,
                    "transport": "usb",
                    "hints": list(self.hints),
                }
            )
        )
        return 0


def check_without_connect_event(qtbot, cli):
    context = AppContext.fake(translator=Translator("es"))
    # Startup auto-skip, code pairing and the chooser only attach the phone.
    context.session.attach(USB_DEVICE.serial, Transport.USB)
    assert context.session.hints_known is False
    page = CheckPage(context, cli)
    qtbot.addWidget(page)
    run_check(qtbot, page)
    qtbot.waitUntil(lambda: not page._hints_call.active, timeout=3000)
    return page


XIAOMI = {"code": "xiaomi_security_settings", "message": "x", "next": ""}


def test_auto_skip_path_fetches_hints_off_the_ui_thread(qtbot):
    cli = HintCli([XIAOMI])
    page = check_without_connect_event(qtbot, cli)
    qtbot.waitUntil(lambda: page.hints_card.isHidden() is False, timeout=3000)
    assert cli.connect_calls and cli.connect_calls[0][0] == "usb"
    assert cli.connect_calls[0][1] <= 15
    assert "Depuración USB" in page.hint_labels[0].text()


def test_pairing_path_does_not_refetch_when_hints_are_known(qtbot):
    cli = HintCli([XIAOMI])
    context = AppContext.fake(translator=Translator("es"))
    context.session.attach(USB_DEVICE.serial, Transport.USB)
    context.session.set_hints(())
    page = CheckPage(context, cli)
    qtbot.addWidget(page)
    run_check(qtbot, page)
    assert cli.connect_calls == []
    assert page.hints_card.isHidden() is True


def test_hint_fetch_failure_leaves_hints_empty_and_never_blocks(qtbot):
    from cleanyourphone_app.services.cli import CliError

    page = check_without_connect_event(qtbot, HintCli(error=CliError("boom")))
    assert page.hints_card.isHidden() is True
    assert page.context.session.hints == ()
    assert page.ads_button.isEnabled() is True


def test_stepper_keeps_review_highlighted_when_guides_open_from_ads_review(qtbot):
    from cleanyourphone_app.ui.main_window import MainWindow

    window = MainWindow(AppContext.fake(translator=Translator("es")))
    qtbot.addWidget(window)
    window._ensure_real_pages()
    window.show_page("ads_review")
    window.show_page("guides")
    assert window.current_step == "review"
    window.guides_page.back_requested.emit()
    window.show_page("done")
    window.show_page("guides")
    assert window.current_step == "done"
