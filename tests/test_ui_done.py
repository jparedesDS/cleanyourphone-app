"""Done: find what broke, save and load a selection; the launch banner."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtWidgets import QFileDialog, QMessageBox
from test_ui_ads import BACKUP, SERIAL, FakeAdsCli, probe

from cleanyourphone_app.domain.apply import ApplyResult, ApplySummary
from cleanyourphone_app.domain.models import BisectState, ImportPlan, RecheckData
from cleanyourphone_app.domain.session import InvalidTransition, SessionState, Transport
from cleanyourphone_app.i18n.translator import Translator
from cleanyourphone_app.services.cli import CliProtocolError, CliResult
from cleanyourphone_app.ui.app import AppContext
from cleanyourphone_app.ui.main_window import MainWindow
from cleanyourphone_app.ui.pages.apply import ApplyPage
from cleanyourphone_app.ui.pages.backup import BackupPage
from cleanyourphone_app.ui.pages.done import DonePage
from cleanyourphone_app.ui.pages.import_review import ImportReviewPage

PLAN = ImportPlan.from_dict(
    {
        "rows": [
            {"package": "com.ads.one", "kind": "disabled", "why": "Anuncios",
             "installed": True, "blocked": None},
            {"package": "com.ads.two", "kind": "silenced", "why": "",
             "installed": True, "blocked": None},
            {"package": "com.android.updater", "kind": "disabled", "why": "",
             "installed": True, "blocked": "system updates"},
            {"package": "com.gone", "kind": "disabled", "why": "",
             "installed": False, "blocked": None},
            {"package": "com.future", "kind": "frozen", "why": "",
             "installed": True, "blocked": None},
        ]
    }
)


class FakeDoneCli(FakeAdsCli):
    """The ads apply fake plus export, import, recheck and its follow-ups."""

    def __init__(self) -> None:
        super().__init__()
        self.export_paths: list[str] = []
        self.import_paths: list[str] = []
        self.export_code = 0
        self.import_error: Exception | None = None
        self.recheck_data = RecheckData()
        self.backup_code = 0
        self.reapply_code = 0
        self.enabled: list[str] = []

    def export(self, path) -> CliResult:
        self.export_paths.append(str(path))
        self.calls.append("export")
        return CliResult(("export",), self.export_code, "", "")

    def import_plan(self, path) -> ImportPlan:
        self.import_paths.append(str(path))
        self.calls.append("import")
        if self.import_error is not None:
            raise self.import_error
        return PLAN

    def recheck(self) -> RecheckData:
        self.calls.append("recheck")
        return self.recheck_data

    def backup(self) -> CliResult:
        self.calls.append("backup")
        return CliResult(("backup",), self.backup_code, "", "")

    def reapply(self) -> CliResult:
        self.calls.append("reapply")
        return CliResult(("reapply", "--yes"), self.reapply_code, "", "")

    def enable(self, package: str) -> CliResult:
        self.calls.append("enable")
        self.enabled.append(package)
        return CliResult(("enable", package), 0, "", "")

    def bisect(self, sub: str, last_session: bool = False) -> BisectState:
        self.calls.append(f"bisect {sub}")
        return BisectState.from_dict(
            {"state": "testing", "testing": [{"kind": "disabled", "package": "com.a"}],
             "remaining": 2, "steps_left": 2, "culprit": None, "pending": "fixed",
             "together": []}
        )


def done_context(cli: FakeDoneCli, language: str = "es", sdk: int = 34) -> AppContext:
    """A session that finished one ads round on this phone."""
    context = AppContext.fake(translator=Translator(language), cli=cli)
    session = context.session
    session.attach(SERIAL, Transport.USB)
    session.connected(SERIAL, Transport.USB, probe(sdk), path="ads")
    session.checked()
    session.backup_done(BACKUP)
    session.set_ads_selection([("com.old", "disable")])
    session.start_apply()
    session.batch_done()
    session.finish()
    return context


def done_page(qtbot, cli: FakeDoneCli, language: str = "es") -> DonePage:
    page = DonePage(done_context(cli, language), cli)
    qtbot.addWidget(page)
    page.show_summary(
        ApplySummary(result=ApplyResult(completed=True), applied=("com.old",),
                     selected=("com.old",), path="ads")
    )
    return page


# ---------------------------------------------------------------------------
# Done buttons
# ---------------------------------------------------------------------------


def test_done_offers_bisect_save_and_load_with_accessible_names(qtbot):
    page = done_page(qtbot, FakeDoneCli())
    assert page.bisect_button.text() == "Algo no funciona"
    assert page.export_button.text() == "Guardar mi selección"
    assert page.import_button.text() == "Cargar una selección"
    assert page.import_button.accessibleName() == "Cargar una selección"
    # Undo stays the only primary action on Done.
    for button in (page.bisect_button, page.export_button, page.import_button):
        assert button.property("primary") is not True

    page.bisect_button.click()
    assert page.next_page == "bisect"


def test_save_selection_uses_the_save_dialog_and_export(qtbot, monkeypatch, tmp_path):
    cli = FakeDoneCli()
    page = done_page(qtbot, cli)
    target = str(tmp_path / "mi.json")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (target, ""))

    page.export_button.click()
    qtbot.waitUntil(lambda: page.file_status_label.isVisibleTo(page), timeout=3000)

    assert cli.export_paths == [target]
    assert page.file_status_label.text() == f"Selección guardada en {target}"


def test_cancelled_save_dialog_does_nothing(qtbot, monkeypatch):
    cli = FakeDoneCli()
    page = done_page(qtbot, cli)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: ("", ""))
    page.export_button.click()
    assert cli.export_paths == []


def test_failed_export_says_so(qtbot, monkeypatch, tmp_path):
    cli = FakeDoneCli()
    cli.export_code = 2
    page = done_page(qtbot, cli)
    monkeypatch.setattr(
        QFileDialog, "getSaveFileName", lambda *a, **k: (str(tmp_path / "x.json"), "")
    )
    page.export_button.click()
    qtbot.waitUntil(lambda: page.file_status_label.isVisibleTo(page), timeout=3000)
    assert page.file_status_label.text().startswith("No se pudo guardar")


def test_load_selection_uses_the_open_dialog_and_emits_the_plan(qtbot, monkeypatch):
    cli = FakeDoneCli()
    page = done_page(qtbot, cli)
    monkeypatch.setattr(
        QFileDialog, "getOpenFileName", lambda *a, **k: ("C:/sel.json", "")
    )
    with qtbot.waitSignal(page.import_loaded, timeout=3000) as blocker:
        page.import_button.click()
    assert blocker.args == [PLAN]
    assert cli.import_paths == ["C:/sel.json"]
    # import never applies anything.
    assert cli.disable_calls == [] and cli.silence_calls == []


def test_unreadable_selection_file_says_nothing_changed(qtbot, monkeypatch):
    cli = FakeDoneCli()
    cli.import_error = CliProtocolError("exited with 2")
    page = done_page(qtbot, cli)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: ("x.json", ""))
    page.import_button.click()
    qtbot.waitUntil(lambda: page.file_status_label.isVisibleTo(page), timeout=3000)
    assert "No se cambió nada" in page.file_status_label.text()


# ---------------------------------------------------------------------------
# Import review
# ---------------------------------------------------------------------------


def import_page(qtbot, context: AppContext) -> ImportReviewPage:
    page = ImportReviewPage(context)
    qtbot.addWidget(page)
    page.show_plan(PLAN)
    return page


def test_import_rows_mark_installed_blocked_and_unsupported(qtbot):
    page = import_page(qtbot, done_context(FakeDoneCli()))
    rows = page.row_widgets

    assert rows["com.ads.one"].checkbox.isEnabled() and rows["com.ads.one"].checked
    assert rows["com.ads.one"].mark_label.text() == "Está en este teléfono"
    assert rows["com.ads.two"].action_label.text() == "Silenciar"

    blocked = rows["com.android.updater"]
    assert blocked.checkbox.isEnabled() is False and blocked.checked is False
    assert blocked.mark_label.text() == (
        "Protegida: system updates. Se deja como está."
    )
    gone = rows["com.gone"]
    assert gone.checkbox.isEnabled() is False
    assert gone.mark_label.text() == "No está en este teléfono. Se deja como está."
    unsupported = rows["com.future"]
    assert unsupported.checkbox.isEnabled() is False
    assert unsupported.action_label.text() == "No disponible"

    # A disabled checkbox cannot be forced into the selection.
    blocked.checkbox.setChecked(True)
    unsupported.checkbox.setChecked(True)
    assert page.selected_changes() == (
        ("com.ads.one", "disable"),
        ("com.ads.two", "silence"),
    )
    assert page.apply_button.text() == "Hacer copia y aplicar 2 cambios"
    assert page.apply_button.property("primary") is True
    assert "Protegida" in blocked.checkbox.accessibleName()


def test_silenced_rows_cannot_be_ticked_on_android_12(qtbot):
    page = import_page(qtbot, done_context(FakeDoneCli(), sdk=31))
    row = page.row_widgets["com.ads.two"]
    assert row.checkbox.isEnabled() is False
    assert page.selected_changes() == (("com.ads.one", "disable"),)


def test_applying_an_import_goes_through_backup_then_apply(qtbot):
    cli = FakeDoneCli()
    context = done_context(cli)
    page = import_page(qtbot, context)
    page.row_widgets["com.ads.two"].checkbox.setChecked(False)

    with qtbot.waitSignal(page.round_started, timeout=1000):
        page.apply_button.click()

    session = context.session
    assert page.next_page == "backup"
    assert session.state is SessionState.BACKUP
    assert session.backup_path is None  # a fresh backup is required
    assert session.can_apply() is False
    assert session.ads_actions == (("com.ads.one", "disable"),)
    assert cli.disable_calls == []  # nothing applied by the review itself

    backup = BackupPage(context, cli)
    qtbot.addWidget(backup)
    new_backup = Path("C:/backup/20260202_120000")
    backup._backup_succeeded((CliResult(("backup",), 0, "", ""), new_backup, True))
    assert backup.next_page == "apply"
    assert session.backup_path == new_backup

    apply = ApplyPage(context, cli)
    qtbot.addWidget(apply)
    apply.show()
    apply.apply()
    qtbot.waitUntil(lambda: not apply.busy and apply.result is not None, timeout=5000)
    assert cli.disable_calls == [("com.ads.one",)]
    assert apply.result.completed is True


def test_another_round_needs_a_finished_or_reviewed_session():
    context = AppContext.fake()
    context.session.attach(SERIAL, Transport.USB)
    context.session.connected(SERIAL, Transport.USB, probe(), path="ads")
    with pytest.raises(InvalidTransition):
        context.session.another_round()


def test_window_routes_a_loaded_selection_to_review_then_a_fresh_backup(
    qtbot, monkeypatch
):
    cli = FakeDoneCli()
    context = done_context(cli)
    window = MainWindow(context)
    qtbot.addWidget(window)
    window._ensure_real_pages()
    runs: list[str] = []
    monkeypatch.setattr(window.backup_page, "run", lambda: runs.append("backup"))
    window.backup_page._completed = True  # the first round's backup
    window.apply_page._started = True  # the first round's apply
    window.show()
    window.show_page("done")

    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: ("s.json", ""))
    window.done_page.import_button.click()
    qtbot.waitUntil(lambda: window.current_page_name == "import_review", timeout=3000)
    assert window.current_step == "review"

    window.import_review_page.apply_button.click()
    assert window.current_page_name == "backup"
    assert window.backup_page._completed is False
    assert window.apply_page._started is False
    assert runs == ["backup"]


# ---------------------------------------------------------------------------
# Launch banner
# ---------------------------------------------------------------------------


def banner_window(qtbot, cli: FakeDoneCli, language: str = "es") -> MainWindow:
    context = AppContext.fake(translator=Translator(language), cli=cli)
    window = MainWindow(context)
    qtbot.addWidget(window)
    window._ensure_real_pages()
    with qtbot.waitSignal(window._recheck_call.finished, timeout=3000):
        window.check_page.identified.emit(probe())
    assert cli.calls == ["recheck"]
    return window


def test_no_banner_when_nothing_changed(qtbot):
    window = banner_window(qtbot, FakeDoneCli())
    assert window.recheck_banner.isVisibleTo(window) is False


def test_reenabled_apps_banner_backs_up_then_reapplies(qtbot):
    cli = FakeDoneCli()
    cli.recheck_data = RecheckData(reenabled=("com.a", "com.b"), unsilenced=("com.c",))
    window = banner_window(qtbot, cli)

    assert window.recheck_banner.isVisibleTo(window)
    assert window.recheck_label.text().startswith("El sistema volvió a activar 3 apps")
    assert window.recheck_button.text() == "Hacer copia y volver a desactivarlas"
    assert window.recheck_button.accessibleName() == window.recheck_button.text()

    with qtbot.waitSignal(window._recheck_call.finished, timeout=3000):
        window.recheck_button.click()
    assert cli.calls == ["recheck", "backup", "reapply"]
    assert window.recheck_label.text() == "Listo: se volvieron a desactivar."
    assert window.recheck_button.isVisibleTo(window) is False


def test_reapply_is_not_run_when_the_backup_fails(qtbot):
    cli = FakeDoneCli()
    cli.backup_code = 2
    cli.recheck_data = RecheckData(reenabled=("com.a",))
    window = banner_window(qtbot, cli)
    assert window.recheck_label.text().startswith("El sistema volvió a activar 1 app ")
    window.recheck_button.click()
    qtbot.waitUntil(lambda: "copia" in window.recheck_label.text(), timeout=3000)
    assert "reapply" not in cli.calls
    assert "no se cambió nada" in window.recheck_label.text()


def test_protected_now_banner_enables_each_app_after_confirming(qtbot, monkeypatch):
    cli = FakeDoneCli()
    cli.recheck_data = RecheckData.from_dict(
        {"reenabled": [], "unsilenced": [],
         "protected_now": [{"package": "com.android.updater", "reason": "system updates"},
                           {"package": "com.x.finddevice", "reason": "find my device"}],
         "fingerprint_changed": False, "bisect_in_progress": False}
    )
    window = banner_window(qtbot, cli)
    assert window.recheck_label.text().startswith("2 apps no deberían estar desactivadas")

    asked: list[str] = []
    answers = [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]

    def question(*args, **kwargs):
        asked.append(args[2])
        return answers.pop(0)

    monkeypatch.setattr(QMessageBox, "question", question)
    window.recheck_button.click()  # declined: nothing runs
    assert cli.enabled == []
    window.recheck_button.click()
    qtbot.waitUntil(lambda: "Listo" in window.recheck_label.text(), timeout=3000)

    assert "com.android.updater — system updates" in asked[0]
    assert cli.enabled == ["com.android.updater", "com.x.finddevice"]
    assert window.recheck_label.text() == "Listo: se volvieron a activar."


def test_search_in_progress_banner_opens_the_wizard_and_never_offers_reapply(qtbot):
    cli = FakeDoneCli()
    cli.recheck_data = RecheckData(reenabled=("com.a",), bisect_in_progress=True)
    window = banner_window(qtbot, cli)

    assert window.recheck_label.text() == "Hay una búsqueda de fallos a medias."
    assert window.recheck_button.text() == "Continuar la búsqueda"
    window.show()  # on Welcome
    window.recheck_button.click()

    assert window.current_page_name == "bisect"
    qtbot.waitUntil(lambda: window.bisect_page.screen == "resume", timeout=3000)
    assert "bisect status" in cli.calls
    assert "reapply" not in cli.calls
    # Nothing else is queued: reapply is refused during a search.
    assert window.recheck_banner.isVisibleTo(window) is False

    window.bisect_page.closed.emit()
    assert window.current_page_name == "welcome"


def test_banner_later_hides_it(qtbot):
    cli = FakeDoneCli()
    cli.recheck_data = RecheckData(reenabled=("com.a",))
    window = banner_window(qtbot, cli)
    assert window.recheck_dismiss_button.text() == "Ahora no"
    window.recheck_dismiss_button.click()
    assert window.recheck_banner.isVisibleTo(window) is False
    assert cli.calls == ["recheck"]


def test_banner_english_copy(qtbot):
    cli = FakeDoneCli()
    cli.recheck_data = RecheckData(reenabled=("com.a", "com.b"))
    window = banner_window(qtbot, cli, "en")
    assert window.recheck_label.text().startswith(
        "The system turned 2 apps you had turned off back on"
    )
