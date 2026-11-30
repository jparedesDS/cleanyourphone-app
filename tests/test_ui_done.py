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
        # What ``recheck`` finds after a successful reapply (None: unchanged).
        self.recheck_after: RecheckData | None = RecheckData()
        self.recheck_error: Exception | None = None
        self.enable_codes: dict[str, int] = {}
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
        if self.recheck_error is not None and "reapply" in self.calls:
            raise self.recheck_error
        return self.recheck_data

    def backup(self) -> CliResult:
        self.calls.append("backup")
        return CliResult(("backup",), self.backup_code, "", "")

    def reapply(self) -> CliResult:
        self.calls.append("reapply")
        if self.reapply_code == 0 and self.recheck_after is not None:
            self.recheck_data = self.recheck_after
        return CliResult(("reapply", "--yes"), self.reapply_code, "", "")

    def enable(self, package: str) -> CliResult:
        self.calls.append("enable")
        self.enabled.append(package)
        code = self.enable_codes.get(package, 0)
        return CliResult(("enable", package), code, "", "")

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
    # The phone's disabled list is read with the plan (nothing off here).
    assert blocker.args == [PLAN, frozenset()]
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
    assert rows["com.ads.one"].mark_label.text() == "Está en este móvil"
    assert rows["com.ads.two"].action_label.text() == "Silenciar"

    blocked = rows["com.android.updater"]
    assert blocked.checkbox.isEnabled() is False and blocked.checked is False
    assert blocked.mark_label.text() == (
        "Protegida: system updates. Se deja como está."
    )
    gone = rows["com.gone"]
    assert gone.checkbox.isEnabled() is False
    assert gone.mark_label.text() == "No está en este móvil. Se deja como está."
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
    # Disabled and silenced apps are both "changes" in the copy.
    assert window.recheck_label.text().startswith("Volvieron a activarse 3 cambios")
    assert window.recheck_button.text() == "Hacer copia y volver a aplicarlos"
    assert window.recheck_button.accessibleName() == window.recheck_button.text()

    with qtbot.waitSignal(window._recheck_call.finished, timeout=3000):
        window.recheck_button.click()
    # "Listo" only after recheck confirms nothing is on again.
    assert cli.calls == ["recheck", "backup", "reapply", "recheck"]
    assert window.recheck_label.text() == "Listo: los cambios vuelven a estar aplicados."
    assert window.recheck_button.isVisibleTo(window) is False


def test_reapply_is_not_run_when_the_backup_fails(qtbot):
    cli = FakeDoneCli()
    cli.backup_code = 2
    cli.recheck_data = RecheckData(reenabled=("com.a",))
    window = banner_window(qtbot, cli)
    assert window.recheck_label.text().startswith("Volvió a activarse 1 cambio ")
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

    # The CLI's English reason never shows in the Spanish confirm.
    assert "• com.android.updater\n• com.x.finddevice" in asked[0]
    assert "system updates" not in asked[0]
    assert "Ahora el sistema las necesita" in asked[0]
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
        "2 changes you had made were turned back on"
    )
    assert window.recheck_button.text() == "Back up and apply them again"


# ---------------------------------------------------------------------------
# Fix round 1: names, the phone-write lock, Done after the wizard
# ---------------------------------------------------------------------------


def test_import_rows_show_the_name_from_why_with_the_id_small(qtbot):
    plan = ImportPlan.from_dict(
        {"rows": [{"package": "com.mi.globalbrowser", "kind": "disabled",
                   "why": "Mi Browser: news pushes", "installed": True, "blocked": None},
                  {"package": "com.plain", "kind": "disabled", "why": "unused",
                   "installed": True, "blocked": None}]}
    )
    page = ImportReviewPage(done_context(FakeDoneCli()))
    qtbot.addWidget(page)
    page.show_plan(plan)

    named = page.row_widgets["com.mi.globalbrowser"]
    assert named.checkbox.text() == "Mi Browser"
    assert named.package_label.text() == "com.mi.globalbrowser"
    assert named.package_label.isVisibleTo(named)
    assert named.checkbox.accessibleName().startswith("Mi Browser (com.mi.globalbrowser)")
    plain = page.row_widgets["com.plain"]
    assert plain.checkbox.text() == "com.plain"
    assert plain.package_label.isVisibleTo(plain) is False


def test_protected_confirm_names_the_apps_read_from_ads(qtbot, monkeypatch):
    cli = FakeDoneCli()  # its ads list names com.miui.msa.global "MSA"
    cli.recheck_data = RecheckData.from_dict(
        {"reenabled": [], "unsilenced": [],
         "protected_now": [{"package": "com.miui.msa.global", "reason": "system"}],
         "fingerprint_changed": False, "bisect_in_progress": False}
    )
    window = banner_window(qtbot, cli)
    assert cli.ads_calls == ["es"]  # read-only, on the worker, for names
    asked: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "question",
        lambda *a, **k: asked.append(a[2]) or QMessageBox.StandardButton.No,
    )
    window.recheck_button.click()
    assert "• MSA (com.miui.msa.global)" in asked[0]


def test_banner_waits_while_apply_writes(qtbot):
    cli = FakeDoneCli()
    cli.recheck_data = RecheckData(reenabled=("com.a",))
    window = banner_window(qtbot, cli)
    assert window.recheck_button.isEnabled() is True

    window.context.write_lock.acquire(window.apply_page)
    assert window.recheck_button.isEnabled() is False
    assert "Espera a que termine" in window.recheck_label.text()
    window._recheck_action()
    assert cli.calls == ["recheck"]  # no backup, no reapply

    window.context.write_lock.release(window.apply_page)
    assert window.recheck_button.isEnabled() is True
    assert "Espera" not in window.recheck_label.text()


def test_search_banner_opens_an_unsure_search_on_its_own_screen(qtbot):
    cli = FakeDoneCli()
    cli.recheck_data = RecheckData(bisect_in_progress=True)

    def bisect(sub: str, last_session: bool = False) -> BisectState:
        cli.calls.append(f"bisect {sub}")
        return BisectState.from_dict(
            {"state": "unsure", "testing": [], "remaining": 0, "steps_left": 0,
             "culprit": None, "pending": None, "together": [],
             "dropped": {"kind": "disabled", "package": "com.a", "name": ""}}
        )

    cli.bisect = bisect
    window = banner_window(qtbot, cli)
    window.show()
    window.recheck_button.click()

    page = window.bisect_page
    assert window.current_page_name == "bisect"
    qtbot.waitUntil(lambda: page.screen == "unsure", timeout=3000)
    assert page.title_label.text() == "La búsqueda no pudo decidir"
    assert page.restart_button.isVisibleTo(page)
    assert page.abort_button.isVisibleTo(page)
    assert not page.start_button.isVisibleTo(page)
    assert "bisect start" not in cli.calls


def test_bisect_banner_action_waits_while_another_write_runs(qtbot):
    cli = FakeDoneCli()
    cli.recheck_data = RecheckData(bisect_in_progress=True)
    window = banner_window(qtbot, cli)
    window.context.write_lock.acquire(window.backup_page)
    window._recheck_action()
    assert window.current_page_name != "bisect"


def test_apply_and_backup_wait_while_the_banner_writes(qtbot, tmp_path):
    import threading

    release = threading.Event()
    cli = FakeDoneCli()
    cli.recheck_data = RecheckData(reenabled=("com.a",))
    original_backup = cli.backup

    def slow_backup():
        first = cli.calls.count("backup") == 0
        result = original_backup()
        if first:  # the banner's backup: hold the lock until released
            release.wait(3)
        return result

    cli.backup = slow_backup
    window = banner_window(qtbot, cli)
    context = window.context
    window.recheck_button.click()
    assert context.write_lock.held_by(window)
    qtbot.waitUntil(lambda: cli.calls.count("backup") == 1, timeout=3000)

    # Apply cannot start while the banner writes.
    ready = done_context(cli)
    ready.write_lock = context.write_lock
    session = ready.session
    session.another_round()
    session.set_ads_selection([("com.ads.one", "disable")])
    session.backup_done(BACKUP)
    apply = ApplyPage(ready, cli)
    qtbot.addWidget(apply)
    apply.show()
    assert apply.apply_button.isEnabled() is False
    assert apply.wait_label.isVisibleTo(apply)
    apply.apply()
    assert cli.disable_calls == []

    # Backup waits too, then starts by itself once the lock is free.
    backup_context = done_context(cli)
    backup_context.write_lock = context.write_lock
    backup_context.session.another_round()
    backup = BackupPage(backup_context, cli, root=tmp_path)
    qtbot.addWidget(backup)
    backup.show()
    assert backup.wait_label.isVisibleTo(backup)
    assert cli.calls.count("backup") == 1  # only the banner's

    with qtbot.waitSignal(window._recheck_call.finished, timeout=3000):
        release.set()
    qtbot.waitUntil(lambda: cli.calls.count("backup") == 2, timeout=3000)
    assert cli.calls[:4] == ["recheck", "backup", "reapply", "recheck"]
    qtbot.waitUntil(lambda: not backup.busy, timeout=3000)
    assert apply.apply_button.isEnabled() is True


def test_done_undo_waits_while_another_write_runs(qtbot):
    page = done_page(qtbot, FakeDoneCli())
    assert page.undo_button.isEnabled() is True
    other = object()
    page.context.write_lock.acquire(other)
    assert page.undo_button.isEnabled() is False
    assert page.bisect_button.isEnabled() is False
    assert page.wait_label.isVisibleTo(page)
    page.context.write_lock.release(other)
    assert page.undo_button.isEnabled() is True


def test_done_summary_is_refreshed_after_the_wizard_restored_everything(qtbot):
    cli = FakeDoneCli()
    context = done_context(cli)
    window = MainWindow(context)
    qtbot.addWidget(window)
    window._ensure_real_pages()
    window.done_page.show_summary(
        ApplySummary(result=ApplyResult(completed=True), applied=("com.old",),
                     selected=("com.old",), path="ads")
    )
    window.show_page("done")
    window.show_page("bisect")
    window.bisect_page.outcome = "restored"
    window.bisect_page.closed.emit()

    done = window.done_page
    assert window.current_page_name == "done"
    assert done.status_label.text().startswith("Todo volvió a quedar como antes")
    assert done.undo_button.isVisibleTo(done) is False
    assert done.count_label.isVisibleTo(done) is False


def test_done_says_which_app_the_wizard_left_on(qtbot):
    page = done_page(qtbot, FakeDoneCli())
    page.after_search("found", "Galería (com.a)")
    assert page.search_note_label.text() == (
        "«Algo no funciona» dejó activada Galería (com.a); "
        "el resto de cambios sigue como estaba."
    )


def test_reapply_offer_is_dropped_when_a_search_starts(qtbot):
    cli = FakeDoneCli()
    cli.recheck_data = RecheckData(reenabled=("com.a",))
    window = banner_window(qtbot, cli)
    assert window.recheck_banner.isVisibleTo(window)
    window.bisect_page.search_started.emit()
    assert window.recheck_banner.isVisibleTo(window) is False


# ---------------------------------------------------------------------------
# Final review fix wave
# ---------------------------------------------------------------------------


def test_reapply_that_leaves_apps_on_names_them_and_never_says_listo(qtbot):
    cli = FakeDoneCli()
    cli.recheck_data = RecheckData(
        reenabled=("com.a", "com.miui.msa.global"), unsilenced=("com.c",)
    )
    # reapply exits 0 but the phone still has two of them on.
    cli.recheck_after = RecheckData(
        reenabled=("com.miui.msa.global",), unsilenced=("com.c",)
    )
    window = banner_window(qtbot, cli)
    with qtbot.waitSignal(window._recheck_call.finished, timeout=3000):
        window.recheck_button.click()

    assert cli.calls == ["recheck", "backup", "reapply", "recheck"]
    text = window.recheck_label.text()
    assert "Listo" not in text
    assert text.startswith("2 siguen activadas: MSA (com.miui.msa.global), com.c.")


def test_reapply_leaving_one_app_on_uses_the_singular(qtbot):
    cli = FakeDoneCli()
    cli.recheck_data = RecheckData(reenabled=("com.a",))
    cli.recheck_after = RecheckData(reenabled=("com.a",))
    window = banner_window(qtbot, cli, "en")
    with qtbot.waitSignal(window._recheck_call.finished, timeout=3000):
        window.recheck_button.click()
    assert window.recheck_label.text().startswith("1 is still on: com.a.")


def test_reapply_with_an_unreadable_recheck_is_not_listo(qtbot):
    cli = FakeDoneCli()
    cli.recheck_data = RecheckData(reenabled=("com.a",))
    cli.recheck_error = RuntimeError("adb gone")
    window = banner_window(qtbot, cli)
    with qtbot.waitSignal(window._recheck_call.finished, timeout=3000):
        window.recheck_button.click()
    assert "Listo" not in window.recheck_label.text()
    assert "no se pudo comprobar" in window.recheck_label.text()


def test_enable_failed_names_the_apps(qtbot, monkeypatch):
    cli = FakeDoneCli()
    cli.enable_codes = {"com.miui.msa.global": 1}
    cli.recheck_data = RecheckData.from_dict(
        {"reenabled": [], "unsilenced": [],
         "protected_now": [{"package": "com.miui.msa.global", "reason": "system"},
                           {"package": "com.ok", "reason": "system"}],
         "fingerprint_changed": False, "bisect_in_progress": False}
    )
    window = banner_window(qtbot, cli)
    monkeypatch.setattr(
        QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes
    )
    with qtbot.waitSignal(window._recheck_call.finished, timeout=3000):
        window.recheck_button.click()
    assert window.recheck_label.text().startswith(
        "No se pudieron activar todas: MSA (com.miui.msa.global)."
    )


def test_enable_worker_crash_has_no_empty_list(qtbot):
    window = banner_window(qtbot, FakeDoneCli())
    window._recheck_mode = "enable"
    window._recheck_failed(RuntimeError("boom"))
    text = window.recheck_label.text()
    assert text == (
        "No se pudieron activar todas. Vuelve a conectar el móvil para "
        "intentarlo otra vez."
    )
    assert ": ." not in text


def old_sidecar(context: AppContext) -> AppContext:
    context.cli_version = "CleanYourPhone 0.4.0"
    return context


def test_old_sidecar_has_no_banner(qtbot):
    cli = FakeDoneCli()
    cli.recheck_data = RecheckData(reenabled=("com.a",))
    context = old_sidecar(AppContext.fake(translator=Translator("es"), cli=cli))
    window = MainWindow(context)
    qtbot.addWidget(window)
    window._ensure_real_pages()
    window.check_page.identified.emit(probe())
    assert window._recheck_call.active is False
    assert cli.calls == []
    assert window.recheck_banner.isVisibleTo(window) is False


def test_old_sidecar_done_hides_guides_search_and_selection_files(qtbot):
    cli = FakeDoneCli()
    page = DonePage(old_sidecar(done_context(cli)), cli)
    qtbot.addWidget(page)
    page.show_summary(
        ApplySummary(result=ApplyResult(completed=True), applied=("com.old",),
                     selected=("com.old",))
    )
    page.show()
    for button in (page.guides_button, page.bisect_button,
                   page.export_button, page.import_button):
        assert button.isVisibleTo(page) is False
    # Undo works as before.
    assert page.undo_button.isVisibleTo(page) is True


def test_new_sidecar_done_shows_them(qtbot):
    page = done_page(qtbot, FakeDoneCli())
    page.show()
    for button in (page.guides_button, page.bisect_button,
                   page.export_button, page.import_button):
        assert button.isVisibleTo(page) is True


def test_done_disables_load_and_search_while_its_own_undo_runs(qtbot, monkeypatch):
    import threading

    release = threading.Event()

    class SlowUndo:
        def preview_undo(self):
            release.wait()
            return CliResult(("restore", "--dry-run"), 0, "WOULD ENABLE x", "")

    cli = FakeDoneCli()
    context = done_context(cli)
    page = DonePage(context, cli, controller=SlowUndo())
    qtbot.addWidget(page)
    page.show_summary(
        ApplySummary(result=ApplyResult(completed=True), applied=("com.old",),
                     selected=("com.old",), path="ads")
    )
    opened: list[str] = []
    monkeypatch.setattr(
        QFileDialog, "getOpenFileName",
        lambda *a, **k: opened.append("dialog") or ("s.json", ""),
    )
    try:
        page.undo_button.click()
        assert page.busy is True
        assert page.import_button.isEnabled() is False
        assert page.bisect_button.isEnabled() is False
        page._import()
        page._open_bisect()
        assert opened == [] and cli.import_paths == []
        assert page.next_page is None
    finally:
        release.set()
    qtbot.waitUntil(lambda: not page.busy, timeout=3000)
    assert page.import_button.isEnabled() is True
    assert page.bisect_button.isEnabled() is True


def test_done_undo_after_an_import_round_uses_the_new_backup(qtbot):
    from cleanyourphone_app.domain.apply import ApplyController

    cli = FakeDoneCli()
    context = done_context(cli)
    page = DonePage(context, cli)
    qtbot.addWidget(page)
    page.show_summary(
        ApplySummary(result=ApplyResult(completed=True), applied=("com.old",),
                     selected=("com.old",), path="ads")
    )
    first = page._current_controller()
    assert isinstance(first, ApplyController) and first.backup == BACKUP

    # A loaded selection starts a new round with its own backup.
    session = context.session
    session.another_round()
    page.start_round()
    assert page._controller is None
    session.set_ads_selection([("com.ads.one", "disable")])
    new_backup = Path("C:/backup/20260303_090000")
    session.backup_done(new_backup)
    session.start_apply()
    session.batch_done()
    session.finish()
    page.show_summary(
        ApplySummary(result=ApplyResult(completed=True), applied=("com.ads.one",),
                     selected=("com.ads.one",), path="ads")
    )
    second = page._current_controller()
    assert second is not first
    assert second.backup == new_backup


def test_window_import_round_forgets_dones_controller(qtbot, monkeypatch):
    cli = FakeDoneCli()
    context = done_context(cli)
    window = MainWindow(context)
    qtbot.addWidget(window)
    window._ensure_real_pages()
    monkeypatch.setattr(window.backup_page, "run", lambda: None)
    done = window.done_page
    done.show_summary(
        ApplySummary(result=ApplyResult(completed=True), applied=("com.old",),
                     selected=("com.old",), path="ads")
    )
    stale = done._current_controller()
    window.import_review_page.show_plan(PLAN)
    window.import_review_page.apply_button.click()
    assert done._controller is None
    assert stale.backup == BACKUP


def test_import_marks_apps_already_off_on_this_phone_as_not_tickable(qtbot, monkeypatch):
    cli = FakeDoneCli()
    cli.list_disabled_result = {"com.ads.one"}
    context = done_context(cli)
    window = MainWindow(context)
    qtbot.addWidget(window)
    window._ensure_real_pages()
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: ("s.json", ""))
    window.done_page.import_button.click()
    qtbot.waitUntil(lambda: window.current_page_name == "import_review", timeout=3000)

    row = window.import_review_page.row_widgets["com.ads.one"]
    assert row.checkbox.isEnabled() is False and row.checked is False
    assert row.mark_label.text() == "Ya desactivada en este móvil. Se deja como está."
    assert window.import_review_page.selected_changes() == (("com.ads.two", "silence"),)


def test_import_with_an_unreadable_disabled_list_marks_nothing_off(qtbot):
    page = ImportReviewPage(done_context(FakeDoneCli()))
    qtbot.addWidget(page)
    page.show_plan(PLAN, None)
    assert page.row_widgets["com.ads.one"].checked is True


def test_own_selection_on_the_same_phone_counts_zero(qtbot):
    from test_ui_ads import ready_context, wait_done

    cli = FakeDoneCli()
    cli.list_disabled_result = {"com.ads.one"}
    cli.journal_silenced = {"com.ads.two"}
    context = ready_context([("com.ads.one", "disable"), ("com.ads.two", "silence")])
    apply = ApplyPage(context, cli)
    qtbot.addWidget(apply)
    apply.show()
    apply.apply()
    wait_done(qtbot, apply)

    assert cli.disable_calls == [] and cli.silence_calls == []
    summary = apply.last_summary
    assert summary.disabled == () and summary.silenced == ()
    done = DonePage(context, cli)
    qtbot.addWidget(done)
    done.show_summary(summary)
    assert done.count_label.text() == (
        "Apps desactivadas: 0. Apps silenciadas: 0. "
        "2 ya estaban así en este móvil: no hacía falta cambiarlas."
    )


def test_apply_list_and_done_remaining_show_app_names(qtbot):
    from test_ui_ads import ready_context

    cli = FakeDoneCli()
    cli.disable_results = [1]
    context = ready_context([("com.ads.d0", "disable"), ("com.ads.s0", "silence")])
    context.package_names.remember("com.ads.d0", "Anuncios Cero")
    cli.list_disabled_result = set()
    apply = ApplyPage(context, cli)
    qtbot.addWidget(apply)
    apply.show()
    texts = [apply.package_list.item(i).text() for i in range(apply.package_list.count())]
    assert texts[0] == "Anuncios Cero (com.ads.d0) \u2014 Desactivar"
    assert apply.package_list.item(0).toolTip() == "com.ads.d0"

    # A failed run whose package stays off is named on Done too.
    done = DonePage(context, cli)
    qtbot.addWidget(done)
    result = ApplyResult(completed=False, failed_batch=("com.ads.s0",),
                         failed_action="silence",
                         remaining_disabled=("com.ads.d0",))
    done.show_summary(ApplySummary(result=result, applied=("com.ads.d0",),
                                   selected=("com.ads.d0",), path="ads"))
    assert "Anuncios Cero (com.ads.d0)" in done.remaining_label.text()


# ---------------------------------------------------------------------------
# Undo confirmation: scrolls instead of clipping, summary in the app's words
# ---------------------------------------------------------------------------

DRY_RUN = (
    "SKIP com.on: not disabled\n"
    "WOULD UNSILENCE com.news.app\n"
    "WOULD ENABLE com.amazon.mShop.android.shopping\n"
    "WOULD ENABLE com.example.unknown\n"
    "Dry run. Nothing changed.\n"
)


def undo_preview_page(qtbot, language: str = "es", stdout: str = DRY_RUN, size=None):
    from PySide6.QtWidgets import QWidget
    from test_ui_apply import FakeUndoController, make_summary, review_context

    context = review_context(translator=Translator(language))
    context.package_names.remember("com.amazon.mShop.android.shopping", "Amazon Compras")
    context.package_names.remember("com.news.app", "Noticias")
    controller = FakeUndoController(
        preview_result=CliResult(("restore", "--dry-run"), 0, stdout, "")
    )
    page = DonePage(context, controller=controller)
    page.show_summary(make_summary())
    if size is None:
        qtbot.addWidget(page)
        page.show()
    else:
        # Like the window's page stack: the page gets the space there is.
        host = QWidget()
        qtbot.addWidget(host)
        host.resize(*size)
        page.setParent(host)
        page.setGeometry(0, 0, *size)
        page.host = host
        host.show()
    page.undo_button.click()
    qtbot.waitUntil(
        lambda: page.confirm_panel.isVisibleTo(page) and not page.busy, timeout=3000
    )
    return page, controller


def test_undo_summary_names_the_apps_in_spanish_never_the_cli_text(qtbot):
    page, controller = undo_preview_page(qtbot)

    text = page.dry_run_output.text()
    assert text == (
        "Se volverán a activar estas apps: Amazon Compras, com.example.unknown.\n"
        "Estas apps volverán a mostrar notificaciones: Noticias."
    )
    for english in ("WOULD", "SKIP", "Dry run", "Nothing changed"):
        assert english not in text
    assert page.dry_run_output.accessibleName() == text
    # Showing the summary changed nothing; only the confirm button undoes.
    assert controller.undo_calls == 0


def test_undo_summary_in_english_and_after_a_language_switch(qtbot):
    page, _ = undo_preview_page(qtbot, "en")
    assert page.dry_run_output.text() == (
        "These apps will be turned back on: Amazon Compras, com.example.unknown.\n"
        "These apps will get their notifications back: Noticias."
    )

    page.context.translator.set_language("es")
    page.retranslate()
    assert page.dry_run_output.text().startswith("Se volverán a activar estas apps:")


def test_undo_summary_with_nothing_to_turn_back_on(qtbot):
    page, _ = undo_preview_page(
        qtbot, stdout="Nothing to restore: no package was disabled by this tool.\n"
    )
    assert page.dry_run_output.text() == "No hay ninguna app que volver a activar."


def test_done_page_scrolls_and_the_undo_card_is_never_clipped(qtbot):
    from PySide6.QtWidgets import QScrollArea
    from test_ui_check import assert_natural_heights

    page, _ = undo_preview_page(qtbot, size=(980, 480))
    qtbot.wait(50)

    assert isinstance(page.scroll, QScrollArea)
    assert page.scroll.widget() is page.content
    assert page.content.isAncestorOf(page.confirm_panel)
    assert page.scroll.verticalScrollBar().maximum() > 0
    assert_natural_heights(page)
