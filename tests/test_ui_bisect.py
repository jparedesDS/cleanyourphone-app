"""The "Algo no funciona" wizard: one question per screen over `bisect`."""

from __future__ import annotations

from PySide6.QtWidgets import QMessageBox

from cleanyourphone_app.domain.models import BisectState
from cleanyourphone_app.i18n.translator import Translator
from cleanyourphone_app.services.cli import CliError, CliRefused, CliResult
from cleanyourphone_app.ui.app import AppContext
from cleanyourphone_app.ui.pages.bisect import BisectPage


def state(name: str, **fields) -> BisectState:
    payload = {
        "state": name,
        "testing": [],
        "remaining": 0,
        "steps_left": 0,
        "culprit": None,
        "pending": None,
        "together": [],
    }
    payload.update(fields)
    return BisectState.from_dict(payload)


def in_test(*packages: str, steps_left: int, pending: str | None = None) -> BisectState:
    return state(
        "testing",
        testing=[
            {"kind": "silenced" if package.endswith(".s") else "disabled", "package": package}
            for package in packages
        ],
        remaining=len(packages) * 2,
        steps_left=steps_left,
        pending=pending,
    )


IDLE = state("idle")


class FakeBisectCli:
    """Answers each bisect step from a script; raises scripted errors."""

    def __init__(self, script: dict[str, list[object]]) -> None:
        self.script = {key: list(value) for key, value in script.items()}
        self.calls: list[str] = []
        self.restore_code = 0

    def bisect(self, sub: str, last_session: bool = False) -> BisectState:
        self.calls.append(sub)
        result = self.script[sub].pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def restore(self) -> CliResult:
        self.calls.append("restore")
        return CliResult(("restore",), self.restore_code, "Restore complete.", "")


def open_page(qtbot, cli: FakeBisectCli, language: str = "es") -> BisectPage:
    context = AppContext.fake(translator=Translator(language))
    page = BisectPage(context, cli)
    qtbot.addWidget(page)
    page.show()
    settle(qtbot, page)
    return page


def settle(qtbot, page: BisectPage) -> None:
    qtbot.waitUntil(lambda: not page.busy and page.screen != "loading", timeout=3000)


def visible(widget) -> bool:
    return widget.isVisibleTo(widget.parentWidget())


def test_search_start_still_broken_fixed_finds_the_app(qtbot):
    found = state(
        "found",
        culprit={"kind": "disabled", "package": "com.b", "name": "Galería"},
        remaining=1,
    )
    cli = FakeBisectCli(
        {
            "status": [IDLE],
            "start": [in_test("com.a", "com.b.s", steps_left=3)],
            "still-broken": [in_test("com.b", steps_left=2)],
            "fixed": [found],
        }
    )
    page = open_page(qtbot, cli)

    assert page.screen == "intro"
    assert page.title_label.text() == "Algo no funciona"
    assert page.start_button.text() == "Empezar la búsqueda"
    assert page.start_button.property("primary") is True
    assert visible(page.start_button)

    page.start_button.click()
    settle(qtbot, page)
    assert page.screen == "step"
    assert page.count_label.text() == "La búsqueda tomará hasta 3 pruebas."
    assert page.list_label.text() == (
        "• com.a: está activada otra vez\n"
        "• com.b.s: sus notificaciones están activas otra vez"
    )
    assert page.question_label.text() == (
        "Prueba otra vez lo que fallaba. ¿Sigue fallando?"
    )
    assert page.still_broken_button.text() == "Sí, sigue fallando"
    assert page.fixed_button.text() == "No, ya funciona"
    assert page.still_broken_button.accessibleName() == "Sí, sigue fallando"
    assert visible(page.abort_button)
    assert page.abort_button.text() == "Abandonar la búsqueda"
    assert not visible(page.start_button)

    page.still_broken_button.click()
    settle(qtbot, page)
    assert page.screen == "step"
    assert page.count_label.text() == "Quedan hasta 2 pruebas, contando esta."
    assert visible(page.abort_button)

    page.fixed_button.click()
    settle(qtbot, page)
    assert page.screen == "found"
    assert "Galería (com.b)" in page.body_label.text()
    assert "se queda activada" in page.body_label.text()
    assert visible(page.done_button)
    assert not visible(page.abort_button)
    assert cli.calls == ["status", "start", "still-broken", "fixed"]


def test_one_test_left_is_singular(qtbot):
    cli = FakeBisectCli({"status": [IDLE], "start": [in_test("com.a", steps_left=1)]})
    page = open_page(qtbot, cli)
    page.start_button.click()
    settle(qtbot, page)
    assert page.count_label.text() == "La búsqueda tomará hasta 1 prueba."


def test_pending_step_resumes_by_sending_the_same_answer(qtbot):
    cli = FakeBisectCli(
        {
            "status": [in_test("com.a", steps_left=2, pending="fixed")],
            "fixed": [
                state(
                    "found",
                    culprit={"kind": "disabled", "package": "com.a", "name": ""},
                )
            ],
        }
    )
    page = open_page(qtbot, cli)

    assert page.screen == "resume"
    assert "La última prueba no terminó; vamos a repetirla" in page.body_label.text()
    assert page.resume_button.text() == "Repetir la prueba"
    assert visible(page.abort_button)
    assert not visible(page.still_broken_button)

    page.resume_button.click()
    settle(qtbot, page)
    assert cli.calls == ["status", "fixed"]
    assert page.screen == "found"
    assert "com.a" in page.body_label.text()


def test_search_in_progress_without_pending_shows_the_current_test(qtbot):
    cli = FakeBisectCli({"status": [in_test("com.a", steps_left=2)]})
    page = open_page(qtbot, cli)
    assert page.screen == "step"
    assert page.count_label.text() == "Quedan hasta 2 pruebas, contando esta."


def test_not_caused_with_together_lists_the_apps(qtbot):
    cli = FakeBisectCli(
        {
            "status": [in_test("com.a", "com.b", steps_left=2)],
            "still-broken": [
                state(
                    "not_caused",
                    together=[
                        {"kind": "disabled", "package": "com.a"},
                        {"kind": "silenced", "package": "com.b"},
                    ],
                )
            ],
        }
    )
    page = open_page(qtbot, cli)
    page.still_broken_button.click()
    settle(qtbot, page)

    assert page.screen == "not_caused"
    assert page.body_label.text() == (
        "Funcionó al reactivar estas apps juntas, no una sola:"
    )
    assert page.list_label.text() == "• com.a\n• com.b"
    assert "No parece causado" not in page.title_label.text()


def test_not_caused_without_together_says_so(qtbot):
    cli = FakeBisectCli(
        {
            "status": [in_test("com.a", steps_left=1)],
            "still-broken": [state("not_caused")],
        }
    )
    page = open_page(qtbot, cli)
    page.still_broken_button.click()
    settle(qtbot, page)
    assert page.title_label.text() == "No parece causado por CleanYourPhone"
    assert not visible(page.list_label)


def test_abort_puts_everything_back(qtbot):
    cli = FakeBisectCli(
        {"status": [in_test("com.a", steps_left=2)], "abort": [state("aborted")]}
    )
    page = open_page(qtbot, cli)
    page.abort_button.click()
    settle(qtbot, page)

    assert cli.calls == ["status", "abort"]
    assert page.screen == "aborted"
    assert page.title_label.text() == "Búsqueda abandonada"
    assert visible(page.done_button)


def test_refused_step_shows_the_cli_message_and_a_way_out(qtbot, monkeypatch):
    message = "the last step did not finish; run `cleanyourphone bisect fixed` again"
    cli = FakeBisectCli(
        {
            "status": [in_test("com.a", steps_left=2)],
            "still-broken": [CliRefused("exit 2", message), in_test("com.c", steps_left=1)],
        }
    )
    page = open_page(qtbot, cli)
    page.still_broken_button.click()
    settle(qtbot, page)

    assert page.screen == "error"
    assert page.detail_label.text() == message
    assert visible(page.detail_label)
    # Never a dead end: retry, abandon or undo everything.
    assert visible(page.retry_button) and page.retry_button.property("primary") is True
    assert visible(page.abort_button)
    assert visible(page.restore_button)
    assert page.restore_button.text() == "Deshacer todo"

    # Retry sends the same answer again.
    page.retry_button.click()
    settle(qtbot, page)
    assert cli.calls == ["status", "still-broken", "still-broken"]
    assert page.screen == "step"


def test_restore_from_a_refused_step_undoes_everything(qtbot, monkeypatch):
    cli = FakeBisectCli(
        {
            "status": [in_test("com.a", steps_left=2)],
            "fixed": [CliRefused("exit 2", "verify failed")],
        }
    )
    asked: list[str] = []

    def answer(*args, **kwargs):
        asked.append(args[2])
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", answer)
    page = open_page(qtbot, cli)
    page.fixed_button.click()
    settle(qtbot, page)
    page.restore_button.click()
    settle(qtbot, page)

    assert len(asked) == 1
    assert cli.calls == ["status", "fixed", "restore"]
    assert page.screen == "restored"
    assert visible(page.done_button)


def test_restore_is_not_run_when_the_person_says_no(qtbot, monkeypatch):
    cli = FakeBisectCli(
        {"status": [in_test("com.a", steps_left=2)], "fixed": [CliError("boom")]}
    )
    monkeypatch.setattr(
        QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No
    )
    page = open_page(qtbot, cli)
    page.fixed_button.click()
    settle(qtbot, page)
    assert page.screen == "error"
    assert page.body_label.text().startswith("No se pudo hablar con el teléfono")
    page.restore_button.click()
    assert "restore" not in cli.calls


def test_failed_restore_offers_restore_again(qtbot, monkeypatch):
    cli = FakeBisectCli(
        {"status": [in_test("com.a", steps_left=2)], "fixed": [CliRefused("x", "no")]}
    )
    cli.restore_code = 2
    monkeypatch.setattr(
        QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes
    )
    page = open_page(qtbot, cli)
    page.fixed_button.click()
    settle(qtbot, page)
    page.restore_button.click()
    settle(qtbot, page)

    assert page.screen == "error"
    assert page.retry_button.text() == "Deshacer todo"
    page.retry_button.click()
    settle(qtbot, page)
    assert cli.calls.count("restore") == 2


def test_english_copy(qtbot):
    cli = FakeBisectCli({"status": [in_test("com.a", steps_left=2)]})
    page = open_page(qtbot, cli, "en")
    assert page.question_label.text() == (
        "Try again what was not working. Does it still fail?"
    )
    assert page.still_broken_button.text() == "Yes, it still fails"
    assert page.fixed_button.text() == "No, it works now"
