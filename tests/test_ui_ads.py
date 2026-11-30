"""The ads path: review the ad and spam apps, apply them, list manual steps."""

from __future__ import annotations

import threading
from pathlib import Path

from cleanyourphone_app.domain.apply import ApplyResult, ApplySummary
from cleanyourphone_app.domain.models import (
    AdsData,
    ProbeData,
    RecheckData,
    ReportJournal,
)
from cleanyourphone_app.domain.session import SessionState, Transport
from cleanyourphone_app.i18n.translator import Translator
from cleanyourphone_app.services.cli import CliResult
from cleanyourphone_app.ui.app import AppContext
from cleanyourphone_app.ui.pages.ads_review import AdsReviewPage
from cleanyourphone_app.ui.pages.apply import ApplyPage
from cleanyourphone_app.ui.pages.backup import BackupPage
from cleanyourphone_app.ui.pages.done import DonePage

SERIAL = "usb-1"
BACKUP = Path("C:/backup/20260101_120000")
PASS_CHECKS = [{"check": "Device", "status": "PASS", "detail": "Phone"}]


def probe(sdk: int = 34) -> ProbeData:
    return ProbeData(
        brand="Xiaomi",
        model="Redmi 9",
        device="lancelot",
        android="13" if sdk >= 33 else "11",
        sdk=sdk,
        build="TP1A",
        fingerprint="xiaomi/lancelot/lancelot:13/TP1A/1:user/release-keys",
        managed=False,
        users=1,
        is_tv=False,
        battery={"level": 80},
        profiles=(),
        auto_apply_profiles=(),
    )


def ads_payload(*, silence_supported: bool = True, extra_rows=()) -> dict:
    rows = [
        {
            "package": "com.miui.msa.global",
            "kind": "ads",
            "action": "disable",
            "name": "MSA",
            "what": "Muestra anuncios dentro de las apps del sistema.",
            "breaks": "Nada que vayas a notar.",
        },
        {
            "package": "com.miui.analytics",
            "kind": "ads",
            "action": "disable",
            "name": "Analytics",
            "what": "Envía datos de uso para publicidad.",
            "breaks": "Nada.",
        },
        {
            "package": "com.mi.globalbrowser",
            "kind": "spam",
            "action": "silence",
            "name": "Mi Browser",
            "what": "Navegador que manda notificaciones de noticias.",
            "breaks": "Dejas de recibir sus notificaciones.",
        },
    ]
    rows.extend(extra_rows)
    return {
        "brand": "xiaomi",
        "sdk": 34 if silence_supported else 30,
        "silence_supported": silence_supported,
        "rows": rows,
        "guides": [],
    }


class FakeAdsCli:
    def __init__(self, payload: dict | None = None) -> None:
        self.payload = payload or ads_payload()
        self.ads_calls: list[str] = []
        self.open_calls: list[tuple[str, bool]] = []
        self.open_returncode = 0
        self.disable_calls: list[tuple[str, ...]] = []
        self.silence_calls: list[tuple[str, ...]] = []
        self.disable_results: list[int] = []
        self.silence_results: list[int] = []
        self.list_disabled_result: set[str] = set()
        self.list_disabled_calls = 0
        self.verify_calls = 0
        self.calls: list[str] = []
        self.journal_silenced: set[str] = set()
        self.skip: set[str] = set()
        self.unsilenced: tuple[str, ...] = ()
        self.open_release: threading.Event | None = None

    def ads(self, lang: str = "en") -> AdsData:
        self.ads_calls.append(lang)
        return AdsData.from_dict(self.payload)

    def ads_open(self, package: str, notifications: bool = False) -> CliResult:
        self.open_calls.append((package, notifications))
        if self.open_release is not None:
            self.open_release.wait(3)
        args = ("ads", "open", package) + (("--notifications",) if notifications else ())
        return CliResult(args, self.open_returncode, "Opened.", "")

    def disable(self, packages) -> CliResult:
        batch = tuple(packages)
        self.disable_calls.append(batch)
        self.calls.append("disable")
        code = self.disable_results.pop(0) if self.disable_results else 0
        if code == 0:  # the phone now has them off
            self.list_disabled_result.update(batch)
        return CliResult(("disable", *batch), code, "", "")

    def silence(self, packages) -> CliResult:
        batch = tuple(packages)
        self.silence_calls.append(batch)
        self.calls.append("silence")
        code = self.silence_results.pop(0) if self.silence_results else 0
        if code == 0:  # the CLI journals what it silenced; a failure rolls back
            self.journal_silenced.update(p for p in batch if p not in self.skip)
        return CliResult(("silence", *batch), code, "", "")

    def report_json(self) -> ReportJournal:
        return ReportJournal(
            identified=True, silenced=tuple(sorted(self.journal_silenced))
        )

    def recheck(self) -> RecheckData:
        return RecheckData(unsilenced=self.unsilenced)

    def verify(self) -> dict:
        self.verify_calls += 1
        self.calls.append("verify")
        return {"checks": [dict(check) for check in PASS_CHECKS]}

    def list_disabled(self) -> set[str]:
        self.list_disabled_calls += 1
        return set(self.list_disabled_result)

    def plan(self, profile_id):  # pragma: no cover - must never be called
        raise AssertionError("the ads path never plans a profile")


def ads_context(language: str = "es", *, sdk: int = 34, backup: bool = True):
    context = AppContext.fake(translator=Translator(language))
    context.session.attach(SERIAL, Transport.USB)
    context.session.connected(SERIAL, Transport.USB, probe(sdk), path="ads")
    context.session.checked()
    if backup:
        context.session.backup_done(BACKUP)
    return context


def load(qtbot, page: AdsReviewPage) -> None:
    page.run()
    qtbot.waitUntil(lambda: page.busy is False and page.ads is not None, timeout=3000)


# ---------------------------------------------------------------------------
# Review
# ---------------------------------------------------------------------------


def test_ads_review_renders_name_what_breaks_and_action(qtbot):
    cli = FakeAdsCli()
    context = ads_context("es")
    page = AdsReviewPage(context, cli)
    qtbot.addWidget(page)

    load(qtbot, page)

    assert cli.ads_calls == ["es"]
    assert list(page.row_widgets) == [
        "com.miui.msa.global",
        "com.miui.analytics",
        "com.mi.globalbrowser",
    ]
    msa = page.row_widgets["com.miui.msa.global"]
    assert msa.checkbox.text() == "MSA"
    assert msa.what_label.text() == (
        "Qué es: Muestra anuncios dentro de las apps del sistema."
    )
    assert msa.breaks_label.text() == "Qué deja de funcionar: Nada que vayas a notar."
    assert msa.action_label.text() == "Desactivar"
    browser = page.row_widgets["com.mi.globalbrowser"]
    assert browser.action_label.text() == "Silenciar"
    assert browser.open_button is None
    assert page.unsure_label.text() == (
        "Si no estás seguro de alguna, desmárcala: lo que no sabemos "
        "se queda como está."
    )
    assert msa.checkbox.accessibleName() == "MSA: Desactivar"
    assert page.apply_button.accessibleName() == "Aplicar 3 cambios"


def test_ads_review_ticks_disable_and_silence_rows_and_counts_changes(qtbot):
    page = AdsReviewPage(ads_context("es"), FakeAdsCli())
    qtbot.addWidget(page)
    load(qtbot, page)

    assert all(w.checkbox.isChecked() for w in page.row_widgets.values())
    assert page.apply_button.text() == "Aplicar 3 cambios"
    assert page.apply_button.isEnabled() is True
    assert page.apply_button.property("primary") is True

    page.row_widgets["com.miui.analytics"].checkbox.setChecked(False)
    assert page.apply_button.text() == "Aplicar 2 cambios"

    page.row_widgets["com.mi.globalbrowser"].checkbox.setChecked(False)
    assert page.apply_button.text() == "Aplicar 1 cambio"

    page.row_widgets["com.miui.msa.global"].checkbox.setChecked(False)
    assert page.apply_button.text() == "Aplicar 0 cambios"
    assert page.apply_button.isEnabled() is False
    assert page.nothing_selected_label.isHidden() is False


def test_ads_review_button_says_how_many_changes_in_english(qtbot):
    page = AdsReviewPage(ads_context("en"), FakeAdsCli())
    qtbot.addWidget(page)
    load(qtbot, page)

    assert page.apply_button.text() == "Apply 3 changes"
    assert page.row_widgets["com.mi.globalbrowser"].action_label.text() == "Silence"


def test_ads_review_continue_records_pairs_and_goes_to_apply(qtbot):
    context = ads_context("es")
    page = AdsReviewPage(context, FakeAdsCli())
    qtbot.addWidget(page)
    load(qtbot, page)
    page.row_widgets["com.miui.analytics"].checkbox.setChecked(False)

    page.apply_button.click()

    assert page.next_page == "apply"
    assert context.session.ads_actions == (
        ("com.miui.msa.global", "disable"),
        ("com.mi.globalbrowser", "silence"),
    )
    assert context.session.state is SessionState.REVIEW
    assert context.session.can_apply() is True


def test_android_8_to_12_silence_rows_are_manual_steps_never_applied(qtbot):
    cli = FakeAdsCli(ads_payload(silence_supported=False))
    context = ads_context("es", sdk=30)
    page = AdsReviewPage(context, cli)
    qtbot.addWidget(page)
    load(qtbot, page)

    browser = page.row_widgets["com.mi.globalbrowser"]
    assert browser.manual is True
    assert browser.checkbox.isChecked() is False
    assert browser.checkbox.isEnabled() is False
    assert browser.action_label.text() == "Lo haces tú en el móvil"
    assert browser.open_button is not None
    assert browser.open_button.text() == "Abrir en el móvil"
    assert page.manual_note_label.isHidden() is False

    # Even if something forces the box, a manual row never becomes a change.
    browser.checkbox.setChecked(True)
    assert page.selected_changes() == (
        ("com.miui.msa.global", "disable"),
        ("com.miui.analytics", "disable"),
    )
    assert page.apply_button.text() == "Aplicar 2 cambios"

    page.apply_button.click()

    assert all(action == "disable" for _p, action in context.session.ads_actions)
    assert "com.mi.globalbrowser" not in context.session.selected_packages


def test_open_on_the_phone_calls_ads_open_with_notifications(qtbot):
    cli = FakeAdsCli(ads_payload(silence_supported=False))
    context = ads_context("es", sdk=30)
    page = AdsReviewPage(context, cli)
    qtbot.addWidget(page)
    load(qtbot, page)
    browser = page.row_widgets["com.mi.globalbrowser"]

    browser.open_button.click()
    qtbot.waitUntil(lambda: not page._open_call.active, timeout=3000)
    qtbot.waitUntil(lambda: browser.open_button.isEnabled(), timeout=3000)

    assert cli.open_calls == [("com.mi.globalbrowser", True)]
    assert browser.open_status_label.text() == (
        "Abierto en el móvil. Apaga ahí el interruptor de notificaciones."
    )
    assert cli.disable_calls == [] and cli.silence_calls == []

    page.apply_button.click()

    assert context.session.manual_steps == (
        ("com.mi.globalbrowser", "Mi Browser", "opened"),
    )
    assert "com.mi.globalbrowser" not in context.session.selected_packages


def test_open_on_the_phone_failure_says_how_to_do_it_by_hand(qtbot):
    cli = FakeAdsCli(ads_payload(silence_supported=False))
    cli.open_returncode = 2
    context = ads_context("es", sdk=30)
    page = AdsReviewPage(context, cli)
    qtbot.addWidget(page)
    load(qtbot, page)
    browser = page.row_widgets["com.mi.globalbrowser"]

    browser.open_button.click()
    qtbot.waitUntil(lambda: browser.open_button.isEnabled(), timeout=3000)

    assert "Ajustes > Aplicaciones > Mi Browser > Notificaciones" in (
        browser.open_status_label.text()
    )
    # A failed open is still listed on Done, with the path to do it by hand.
    assert page.opened_manual_steps() == (
        ("com.mi.globalbrowser", "Mi Browser", "failed"),
    )


def test_ads_review_load_failure_says_nothing_changed_and_retries(qtbot):
    class FailingCli(FakeAdsCli):
        def __init__(self) -> None:
            super().__init__()
            self.fail = True

        def ads(self, lang="en"):
            self.ads_calls.append(lang)
            if self.fail:
                raise RuntimeError("no phone")
            return super().ads(lang)

    cli = FailingCli()
    page = AdsReviewPage(ads_context("es"), cli)
    qtbot.addWidget(page)
    page.run()
    qtbot.waitUntil(lambda: page.busy is False, timeout=3000)

    assert "No se ha cambiado nada" in page.error_label.text()
    assert page.retry_button.isHidden() is False
    assert page.apply_button.isEnabled() is False

    cli.fail = False
    page.retry_button.click()
    qtbot.waitUntil(lambda: page.ads is not None, timeout=3000)
    assert page.apply_button.isEnabled() is True


def test_ads_review_with_no_rows_says_the_phone_stays_as_it_is(qtbot):
    payload = ads_payload()
    payload["rows"] = []
    page = AdsReviewPage(ads_context("es"), FakeAdsCli(payload))
    qtbot.addWidget(page)
    load(qtbot, page)

    assert page.empty_label.isHidden() is False
    assert "No se ha cambiado nada" in page.empty_label.text()
    assert page.apply_button.isEnabled() is False


def test_unknown_actions_never_appear_or_apply(qtbot):
    payload = ads_payload(
        extra_rows=[
            {
                "package": "com.future.thing",
                "kind": "ads",
                "action": "uninstall",
                "name": "Future",
            }
        ]
    )
    page = AdsReviewPage(ads_context("es"), FakeAdsCli(payload))
    qtbot.addWidget(page)
    load(qtbot, page)

    assert "com.future.thing" not in page.row_widgets
    assert all(a in ("disable", "silence") for _p, a in page.selected_changes())


# ---------------------------------------------------------------------------
# Backup routes to the ads review
# ---------------------------------------------------------------------------


def test_backup_is_still_required_and_leads_to_the_ads_review(qtbot):
    context = ads_context("es", backup=False)
    page = BackupPage(context)
    qtbot.addWidget(page)

    assert context.session.can_apply() is False
    page._backup_succeeded(
        (CliResult(("backup",), 0, "", ""), BACKUP, True)
    )

    assert page.next_page == "ads_review"
    assert context.session.backup_path == BACKUP


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------


def ready_context(changes, manual=(), language="es"):
    context = ads_context(language)
    context.session.set_ads_selection(changes, manual=manual)
    return context


def wait_done(qtbot, page: ApplyPage) -> None:
    qtbot.waitUntil(lambda: page.busy is False and page.result is not None, timeout=5000)


def test_apply_splits_by_action_and_batch_size(qtbot):
    changes = [(f"com.ads.d{i}", "disable") for i in range(6)] + [
        (f"com.ads.s{i}", "silence") for i in range(6)
    ]
    cli = FakeAdsCli()
    context = ready_context(changes)
    page = ApplyPage(context, cli)
    qtbot.addWidget(page)
    page.show()

    assert page.batch_label.text().endswith("4")
    page.apply()
    wait_done(qtbot, page)

    assert cli.disable_calls == [
        tuple(f"com.ads.d{i}" for i in range(5)),
        ("com.ads.d5",),
    ]
    assert cli.silence_calls == [
        tuple(f"com.ads.s{i}" for i in range(5)),
        ("com.ads.s5",),
    ]
    assert cli.verify_calls == 4
    assert cli.calls == [
        "disable", "verify", "disable", "verify",
        "silence", "verify", "silence", "verify",
    ]
    assert page.result.completed is True
    assert page.last_summary.path == "ads"
    assert page.last_summary.silenced == tuple(f"com.ads.s{i}" for i in range(6))
    assert context.session.state is SessionState.DONE
    assert page.next_page == "done"


def test_apply_stops_on_the_first_failed_batch_and_shows_what_remains(qtbot):
    changes = [(f"com.ads.d{i}", "disable") for i in range(3)] + [
        (f"com.ads.s{i}", "silence") for i in range(7)
    ]
    cli = FakeAdsCli()
    cli.silence_results = [0, 1]
    page = ApplyPage(ready_context(changes), cli)
    qtbot.addWidget(page)
    page.show()

    page.apply()
    wait_done(qtbot, page)

    assert len(cli.silence_calls) == 2
    # Read once before the first batch, and again after the failure.
    assert cli.list_disabled_calls == 2
    assert page.result.completed is False
    text = page.remaining_label.text()
    assert "com.ads.d0, com.ads.d1, com.ads.d2" in text
    assert (
        "Siguen silenciadas: com.ads.s0, com.ads.s1, com.ads.s2, com.ads.s3, "
        "com.ads.s4 (Deshacer todo las incluye)."
    ) in text
    assert (
        "La app no dejó silenciadas estas apps; sus notificaciones quedan como "
        "estaban: com.ads.s5, com.ads.s6."
    ) in text
    assert "No se pudo confirmar" not in text
    assert page.error_label.text().startswith("Un lote falló.")
    assert page.undo_button.isVisibleTo(page) is True
    assert page.next_page is None


def test_apply_page_lists_each_change_with_its_action(qtbot):
    context = ready_context(
        [("com.ads.a", "disable"), ("com.ads.b", "silence")], language="en"
    )
    page = ApplyPage(context, FakeAdsCli())
    qtbot.addWidget(page)
    page.show()

    texts = [page.package_list.item(i).text() for i in range(page.package_list.count())]
    assert texts == ["com.ads.a \u2014 Disable", "com.ads.b \u2014 Silence"]
    assert page.body_label.text().startswith("Apps are disabled or silenced")
    assert page.apply_button.isEnabled() is True


def test_apply_waits_for_the_click_and_runs_off_the_ui_thread(qtbot):
    class BlockingCli(FakeAdsCli):
        def __init__(self) -> None:
            super().__init__()
            self.started = threading.Event()
            self.release = threading.Event()

        def disable(self, packages):
            self.started.set()
            self.release.wait(3)
            return super().disable(packages)

    cli = BlockingCli()
    page = ApplyPage(ready_context([("com.ads.a", "disable")]), cli)
    qtbot.addWidget(page)
    page.show()
    assert cli.disable_calls == []

    page.apply()
    qtbot.waitUntil(cli.started.is_set, timeout=3000)
    assert page.close_blocked is True
    cli.release.set()
    wait_done(qtbot, page)
    assert page.close_blocked is False


# ---------------------------------------------------------------------------
# Done
# ---------------------------------------------------------------------------


class FakeUndo:
    backup = BACKUP

    def preview_undo(self):
        return CliResult(("restore", "--dry-run"), 0, "WOULD ENABLE x", "")


def test_done_lists_manual_steps_apart_with_how_to_turn_them_back_on(qtbot):
    context = ready_context(
        [("com.ads.a", "disable"), ("com.ads.b", "silence")],
        manual=[
            ("com.mi.globalbrowser", "Mi Browser", "opened"),
            ("com.miui.player", "Música", "failed"),
        ],
    )
    page = DonePage(context, controller=FakeUndo())
    qtbot.addWidget(page)
    summary = ApplySummary(
        result=ApplyResult(completed=True, verify={"checks": PASS_CHECKS}),
        applied=("com.ads.a", "com.ads.b"),
        selected=("com.ads.a", "com.ads.b"),
        path="ads",
        disabled=("com.ads.a",),
        silenced=("com.ads.b",),
        manual=(
            ("com.mi.globalbrowser", "Mi Browser", "opened"),
            ("com.miui.player", "Música", "failed"),
        ),
    )

    page.show_summary(summary)
    page.show()

    assert page.count_label.text() == "Apps desactivadas: 1. Apps silenciadas: 1."
    assert page.manual_card.isVisibleTo(page) is True
    assert page.manual_card.objectName() == "ManualStepsCard"
    assert page.manual_title_label.text() == "Pasos que hiciste en el móvil"
    listed = page.manual_list_label.text()
    assert "Mi Browser (com.mi.globalbrowser): pantalla abierta en el móvil." in listed
    assert (
        "Música (com.miui.player): no se pudo abrir. Hazlo tú: "
        "Ajustes > Aplicaciones > Música > Notificaciones."
    ) in listed
    how = page.manual_how_label.text()
    assert how.startswith(
        "Estos son los pasos en el móvil. Si apagaste ahí sus notificaciones, "
        "la app no las cambió y Deshacer todo no las incluye. Para volver a activarlas:"
    )
    assert "Notificaciones" in page.manual_how_label.text()
    # The manual step is never presented as one of the app's changes.
    assert "com.mi.globalbrowser" not in page.count_label.text()


def test_done_hides_the_manual_card_without_manual_steps(qtbot):
    context = ready_context([("com.ads.a", "disable")])
    page = DonePage(context, controller=FakeUndo())
    qtbot.addWidget(page)
    page.show_summary(
        ApplySummary(
            result=ApplyResult(completed=True),
            applied=("com.ads.a",),
            selected=("com.ads.a",),
            path="ads",
        )
    )
    page.show()

    assert page.manual_card.isVisibleTo(page) is False


def test_full_ads_flow_from_review_to_done_on_android_11(qtbot):
    cli = FakeAdsCli(ads_payload(silence_supported=False))
    context = ads_context("es", sdk=30)
    review = AdsReviewPage(context, cli)
    apply_page = ApplyPage(context, cli)
    done = DonePage(context, controller=FakeUndo())
    for widget in (review, apply_page, done):
        qtbot.addWidget(widget)
    apply_page.completed.connect(done.show_summary)

    load(qtbot, review)
    review.row_widgets["com.mi.globalbrowser"].open_button.click()
    qtbot.waitUntil(lambda: review.opened_manual_steps() != (), timeout=3000)
    review.apply_button.click()

    apply_page.show()
    apply_page.apply()
    wait_done(qtbot, apply_page)

    assert cli.silence_calls == []
    assert cli.disable_calls == [("com.miui.msa.global", "com.miui.analytics")]
    assert done.summary is not None
    assert done.summary.manual == (
        ("com.mi.globalbrowser", "Mi Browser", "opened"),
    )
    assert done.count_label.text() == "Apps desactivadas: 2. Apps silenciadas: 0."


# ---------------------------------------------------------------------------
# Fix round 1: tell the truth about silence and finish manual-only phones
# ---------------------------------------------------------------------------


def test_skip_only_silence_counts_zero_silenced_on_done(qtbot):
    cli = FakeAdsCli()
    cli.skip = {"com.ads.s0"}  # permission was not granted: the CLI skips it
    context = ready_context([("com.ads.d0", "disable"), ("com.ads.s0", "silence")])
    page = ApplyPage(context, cli)
    done = DonePage(context, controller=FakeUndo())
    for widget in (page, done):
        qtbot.addWidget(widget)
    page.completed.connect(done.show_summary)
    page.show()

    page.apply()
    wait_done(qtbot, page)

    assert cli.silence_calls == [("com.ads.s0",)]
    assert page.last_summary.silenced == ()
    assert done.count_label.text() == "Apps desactivadas: 1. Apps silenciadas: 0."


def test_recheck_unsilenced_is_never_counted_as_silenced(qtbot):
    cli = FakeAdsCli()
    cli.unsilenced = ("com.ads.s1",)
    context = ready_context([("com.ads.s0", "silence"), ("com.ads.s1", "silence")])
    page = ApplyPage(context, cli)
    qtbot.addWidget(page)
    page.show()

    page.apply()
    wait_done(qtbot, page)

    assert page.last_summary.silenced == ("com.ads.s0",)


def test_unreadable_disabled_list_is_always_said_even_with_silence_lines(qtbot):
    class NoListCli(FakeAdsCli):
        def list_disabled(self):
            raise RuntimeError("adb gone")

    cli = NoListCli()
    cli.silence_results = [0, 1]
    changes = [("com.ads.d0", "disable")] + [
        (f"com.ads.s{i}", "silence") for i in range(7)
    ]
    page = ApplyPage(ready_context(changes), cli)
    qtbot.addWidget(page)
    page.show()

    page.apply()
    wait_done(qtbot, page)

    text = page.remaining_label.text()
    assert "No se pudo leer qué apps siguen desactivadas." in text
    assert "Siguen silenciadas: com.ads.s0" in text
    assert "La app no dejó silenciadas estas apps" in text


def test_silence_read_back_failure_keeps_a_state_unknown_line_on_done(qtbot):
    class NoReportCli(FakeAdsCli):
        def report_json(self):
            raise RuntimeError("report failed")

    cli = NoReportCli()
    context = ready_context([("com.ads.s0", "silence")])
    page = ApplyPage(context, cli)
    done = DonePage(context, controller=FakeUndo())
    for widget in (page, done):
        qtbot.addWidget(widget)
    page.completed.connect(done.show_summary)
    page.show()
    done.show()

    page.apply()
    wait_done(qtbot, page)

    assert done.count_label.text() == (
        "Apps desactivadas: 0. Apps silenciadas: sin confirmar."
    )
    assert done.remaining_label.isVisibleTo(done) is True
    assert "No se pudo confirmar si estas apps quedaron silenciadas: com.ads.s0" in (
        done.remaining_label.text()
    )


def manual_only_payload() -> dict:
    payload = ads_payload(silence_supported=False)
    payload["rows"] = [row for row in payload["rows"] if row["action"] == "silence"]
    payload["rows"].append(
        {
            "package": "com.miui.player",
            "kind": "spam",
            "action": "silence",
            "name": "Música",
            "what": "Reproductor que manda promociones.",
            "breaks": "Dejas de recibir sus notificaciones.",
        }
    )
    return payload


def test_manual_only_phone_offers_finish_and_shows_a_non_applying_done(qtbot):
    cli = FakeAdsCli(manual_only_payload())
    context = ads_context("es", sdk=30)
    page = AdsReviewPage(context, cli)
    done = DonePage(context, controller=FakeUndo())
    for widget in (page, done):
        qtbot.addWidget(widget)
    page.finished_manual.connect(done.show_summary)
    page.show()
    load(qtbot, page)

    assert page.manual_only is True
    assert page.manual_only_label.text().startswith(
        "Aquí no hay nada que la app cambie; haz los pasos en el móvil"
    )
    assert page.manual_only_label.isVisibleTo(page) is True
    assert page.finish_button.text() == "Terminar"
    assert page.finish_button.isVisibleTo(page) is True
    assert page.finish_button.property("primary") is True
    assert page.apply_button.isVisibleTo(page) is False

    page.row_widgets["com.mi.globalbrowser"].open_button.click()
    qtbot.waitUntil(lambda: page.finish_button.isEnabled(), timeout=3000)
    qtbot.waitUntil(lambda: page.opened_manual_steps() != (), timeout=3000)
    page.finish_button.click()

    assert page.next_page == "done"
    assert cli.disable_calls == [] and cli.silence_calls == []
    assert context.session.can_apply() is False
    assert done.summary.manual_only is True
    assert done.summary.manual == (
        ("com.mi.globalbrowser", "Mi Browser", "opened"),
        ("com.miui.player", "Música", "pending"),
    )
    done.show()
    assert done.body_label.text().startswith("La app no cambió nada en el móvil.")
    assert done.count_label.isVisibleTo(done) is False
    assert done.undo_button.isVisibleTo(done) is False
    assert done.manual_card.isVisibleTo(done) is True
    assert "Música (com.miui.player): hazlo tú" in done.manual_list_label.text()


def test_apply_waits_while_an_open_on_the_phone_is_in_flight(qtbot):
    cli = FakeAdsCli(ads_payload(silence_supported=False))
    cli.open_release = threading.Event()
    context = ads_context("es", sdk=30)
    page = AdsReviewPage(context, cli)
    qtbot.addWidget(page)
    load(qtbot, page)
    assert page.apply_button.isEnabled() is True

    page.row_widgets["com.mi.globalbrowser"].open_button.click()
    qtbot.waitUntil(lambda: cli.open_calls != [], timeout=3000)

    assert page.apply_button.isEnabled() is False
    page._continue_to_apply()
    assert page.next_page is None

    cli.open_release.set()
    qtbot.waitUntil(lambda: page.apply_button.isEnabled(), timeout=3000)
    page.apply_button.click()

    assert page.next_page == "apply"
    assert context.session.manual_steps == (
        ("com.mi.globalbrowser", "Mi Browser", "opened"),
    )


def test_ads_and_manual_cards_have_their_own_style(qtbot):
    from cleanyourphone_app.ui.pages.check import CheckPage

    check = CheckPage(ads_context("es"))
    done = DonePage(ads_context("es"), controller=FakeUndo())
    for widget in (check, done):
        qtbot.addWidget(widget)
    assert check.ads_card.objectName() == "AdsChoiceCard"
    assert done.manual_card.objectName() == "ManualStepsCard"
    assert check.ads_button.text() == "Revisar anuncios y spam"
    assert check.ads_body_label.text().endswith(
        "Lo que cambie la app se puede volver a activar con Deshacer todo."
    )


def test_window_shows_a_manual_only_finish_on_done(qtbot):
    from cleanyourphone_app.ui.main_window import MainWindow

    window = MainWindow(ads_context("es", sdk=30))
    qtbot.addWidget(window)
    window._ensure_real_pages()
    summary = ApplySummary(
        result=ApplyResult(completed=True),
        applied=(),
        selected=(),
        path="ads",
        manual=(("com.miui.player", "Música", "pending"),),
        manual_only=True,
    )

    window.ads_review_page.finished_manual.emit(summary)
    window.ads_review_page._go("done")

    assert window.done_page.summary is summary
    assert window.current_page_name == "done"
    assert window.current_step == "done"


def test_stopped_ads_run_keeps_unknowns_visible_and_never_a_confirmed_zero(qtbot):
    context = ready_context(
        [("com.ads.d0", "disable"), ("com.ads.s0", "silence")]
    )
    done = DonePage(context, controller=FakeUndo())
    qtbot.addWidget(done)
    result = ApplyResult(
        completed=False,
        failed_batch=None,
        disabled_unknown=True,
        silence_unconfirmed=("com.ads.s0",),
    )

    done.show_summary(
        ApplySummary(
            result=result,
            applied=("com.ads.d0",),
            selected=("com.ads.d0", "com.ads.s0"),
            stopped=True,
            path="ads",
            disabled=("com.ads.d0",),
        )
    )
    done.show()

    assert done.status_label.text().startswith("Te detuviste")
    assert done.remaining_caption.isVisibleTo(done) is True
    assert done.remaining_label.isVisibleTo(done) is True
    text = done.remaining_label.text()
    assert "No se pudo leer qué apps siguen desactivadas." in text
    assert "No se pudo confirmar si estas apps quedaron silenciadas: com.ads.s0" in text
    assert done.count_label.text() == (
        "Apps desactivadas: 1. Apps silenciadas: sin confirmar."
    )


def test_stopped_ads_run_without_unknowns_hides_the_remaining_block(qtbot):
    context = ready_context([("com.ads.d0", "disable")])
    done = DonePage(context, controller=FakeUndo())
    qtbot.addWidget(done)
    done.show_summary(
        ApplySummary(
            result=ApplyResult(completed=False, failed_batch=None),
            applied=("com.ads.d0",),
            selected=("com.ads.d0",),
            stopped=True,
            path="ads",
            disabled=("com.ads.d0",),
        )
    )
    done.show()

    assert done.remaining_label.isVisibleTo(done) is False
    assert done.count_label.text() == "Apps desactivadas: 1. Apps silenciadas: 0."


def test_regranted_wording_is_true_for_every_case_in_english(qtbot):
    from cleanyourphone_app.ui.pages.apply import remaining_text

    tr = Translator("en").tr
    text = remaining_text(
        tr,
        ApplyResult(completed=False, failed_batch=("a",), regranted=("a",)),
        ads=True,
    )
    assert text == (
        "The app did not leave these apps silenced; their notifications are "
        "as they were: a."
    )
