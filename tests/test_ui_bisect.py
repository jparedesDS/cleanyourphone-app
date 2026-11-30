"""The "Algo no funciona" wizard: one question per screen over `bisect`."""

from __future__ import annotations

from PySide6.QtWidgets import QMessageBox

from cleanyourphone_app.domain.models import AdsData, BisectState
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
    assert page.list_label.accessibleName() == (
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


def test_unknown_culprit_kind_uses_neutral_copy(qtbot):
    found = state(
        "found", culprit={"kind": "mystery", "package": "com.b", "name": "Galería"}
    )
    cli = FakeBisectCli({"status": [in_test("com.b", steps_left=1)], "fixed": [found]})
    page = open_page(qtbot, cli)
    page.fixed_button.click()
    settle(qtbot, page)

    assert page.screen == "found"
    body = page.body_label.text()
    assert "El problema venía de este cambio: Galería (com.b)." in body
    assert "Se queda como está ahora." in body
    assert "desactivar" not in body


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
    assert page.body_label.text() == "La última acción no terminó; vamos a repetirla."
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
    assert page.list_label.accessibleName() == "• com.a\n• com.b"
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
    assert page.body_label.text().startswith("No se pudo hablar con el móvil")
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


# ---------------------------------------------------------------------------
# Names, the phone-write lock and the error screen without a search
# ---------------------------------------------------------------------------


def ads_with_names() -> AdsData:
    return AdsData.from_dict(
        {"brand": "xiaomi", "sdk": 34, "silence_supported": True, "guides": [],
         "rows": [
             {"package": "com.a", "kind": "ads", "action": "disable",
              "name": "Galería", "what": "", "breaks": ""},
             {"package": "com.b", "kind": "spam", "action": "silence",
              "name": "Mi Browser", "what": "", "breaks": ""},
         ]}
    )


class NamedBisectCli(FakeBisectCli):
    def __init__(self, script) -> None:
        super().__init__(script)
        self.ads_calls = 0

    def ads(self, lang: str = "en") -> AdsData:
        self.ads_calls += 1
        return ads_with_names()


def test_opening_the_wizard_reads_names_and_shows_them_with_the_id(qtbot):
    cli = NamedBisectCli(
        {
            "status": [in_test("com.a", "com.zzz", steps_left=2), in_test("com.a", steps_left=2)],
            "still-broken": [
                state("not_caused", together=[{"kind": "disabled", "package": "com.a"},
                                              {"kind": "silenced", "package": "com.b"}])
            ],
        }
    )
    page = open_page(qtbot, cli)

    assert cli.ads_calls == 1
    assert "Galería <small>(com.a)</small>" in page.list_label.text()
    assert page.list_label.accessibleName() == (
        "• Galería (com.a): está activada otra vez\n"
        "• com.zzz: está activada otra vez"
    )
    page.still_broken_button.click()
    settle(qtbot, page)
    assert page.list_label.accessibleName() == (
        "• Galería (com.a)\n• Mi Browser (com.b)"
    )
    # Names are read once per window, not on every visit.
    page.hide()
    page.show()
    settle(qtbot, page)
    assert cli.ads_calls == 1


def test_found_uses_the_learnt_name_when_the_cli_gives_none(qtbot):
    cli = NamedBisectCli(
        {
            "status": [in_test("com.a", steps_left=1)],
            "fixed": [state("found", culprit={"kind": "disabled", "package": "com.a", "name": ""})],
        }
    )
    page = open_page(qtbot, cli)
    page.fixed_button.click()
    settle(qtbot, page)
    assert "Galería (com.a)" in page.body_label.text()
    assert page.outcome == "found"
    assert page.outcome_name == "Galería (com.a)"


def test_answers_wait_while_another_page_writes(qtbot):
    cli = FakeBisectCli(
        {"status": [in_test("com.a", steps_left=2)], "fixed": [state("aborted")]}
    )
    page = open_page(qtbot, cli)
    apply_page = object()
    page.context.write_lock.acquire(apply_page)

    assert page.fixed_button.isEnabled() is False
    assert page.abort_button.isEnabled() is False
    assert visible(page.wait_label)
    assert page.wait_label.text() == (
        "Espera a que termine lo que se está haciendo en el móvil."
    )
    page._send("fixed")
    assert cli.calls == ["status"]

    page.context.write_lock.release(apply_page)
    assert page.fixed_button.isEnabled() is True
    assert not visible(page.wait_label)


def test_a_step_holds_the_lock_until_it_finishes(qtbot):
    cli = FakeBisectCli(
        {"status": [in_test("com.a", steps_left=2)], "fixed": [state("aborted")]}
    )
    page = open_page(qtbot, cli)
    seen: list[bool] = []
    original = cli.bisect

    def bisect(sub, last_session=False):
        seen.append(page.context.write_lock.held_by(page))
        return original(sub, last_session)

    cli.bisect = bisect
    page.fixed_button.click()
    settle(qtbot, page)
    assert seen == [True]
    assert page.context.write_lock.busy is False


def test_error_without_a_search_offers_retry_first_and_a_way_back(qtbot):
    cli = FakeBisectCli(
        {"status": [IDLE], "start": [CliRefused("x", "there is nothing to check")]}
    )
    page = open_page(qtbot, cli)
    page.start_button.click()
    settle(qtbot, page)

    assert page.screen == "error"
    assert visible(page.retry_button)
    assert not visible(page.abort_button)  # no search is known
    assert visible(page.back_button)
    ways = page.ways_layout
    assert ways.indexOf(page.retry_button) < ways.indexOf(page.restore_button)


# ---------------------------------------------------------------------------
# Final review fix wave
# ---------------------------------------------------------------------------


def test_retry_after_a_lost_answer_reads_the_status_instead_of_resending(qtbot):
    # The answer may have reached the CLI (a timeout, a crash): resending it
    # could answer a question the person never saw. Retry reads the status.
    cli = FakeBisectCli(
        {
            "status": [
                in_test("com.a", "com.b", steps_left=2),
                in_test("com.b", steps_left=1),
            ],
            "still-broken": [CliError("timed out")],
        }
    )
    page = open_page(qtbot, cli)
    page.still_broken_button.click()
    settle(qtbot, page)
    assert page.screen == "error"

    page.retry_button.click()
    settle(qtbot, page)
    assert cli.calls == ["status", "still-broken", "status"]
    assert page.screen == "step"
    assert page.list_label.accessibleName() == "• com.b: está activada otra vez"


def test_retry_after_a_lost_answer_resumes_a_pending_step(qtbot):
    cli = FakeBisectCli(
        {
            "status": [
                in_test("com.a", steps_left=2),
                in_test("com.a", steps_left=2, pending="fixed"),
            ],
            "fixed": [CliError("crashed"), in_test("com.c", steps_left=1)],
        }
    )
    page = open_page(qtbot, cli)
    page.fixed_button.click()
    settle(qtbot, page)
    page.retry_button.click()
    settle(qtbot, page)
    assert cli.calls == ["status", "fixed", "status"]
    assert page.screen == "resume"


def test_unknown_change_kind_is_listed_without_an_action(qtbot):
    unknown = BisectState.from_dict(
        {"state": "testing", "testing": [{"kind": "frozen", "package": "com.x"}],
         "remaining": 1, "steps_left": 1, "culprit": None, "pending": None,
         "together": []}
    )
    cli = FakeBisectCli({"status": [unknown]})
    page = open_page(qtbot, cli)
    assert page.screen == "step"
    assert page.list_label.accessibleName() == (
        "• com.x: un cambio que esta versión de la app no reconoce"
    )


def test_together_says_what_to_do(qtbot):
    cli = FakeBisectCli(
        {
            "status": [in_test("com.a", "com.b", steps_left=1)],
            "still-broken": [
                state("not_caused", together=[
                    {"kind": "disabled", "package": "com.a"},
                    {"kind": "silenced", "package": "com.b"},
                ])
            ],
        }
    )
    page = open_page(qtbot, cli)
    page.still_broken_button.click()
    settle(qtbot, page)
    # Every change is back in place, so the problem may come back: the screen
    # says how to act and offers "Deshacer todo" right there.
    assert page.count_label.text() == (
        "Todos los cambios volvieron a su lugar, así que el fallo puede volver. "
        "Puede que estas apps funcionen juntas: si las necesitas, usa "
        "Deshacer todo para volver a activarlo todo, o deja los cambios como están."
    )
    assert visible(page.restore_button) and visible(page.done_button)
    assert page.restore_button.property("primary") is not True


# ---------------------------------------------------------------------------
# Unsure: the search could not decide (wave B)
# ---------------------------------------------------------------------------


def unsure(package: str = "com.a", name: str = "Gallery app") -> BisectState:
    return state("unsure", dropped={"kind": "disabled", "package": package, "name": name})


ENGLISH_CLI = (
    "the search on this phone is unsure. See it with `cleanyourphone bisect status`; "
    "search again without the app that can no longer be changed with `bisect restart`, "
    "or stop it with `bisect abort`."
)


def test_status_unsure_shows_its_own_screen_and_names_the_app(qtbot):
    cli = NamedBisectCli({"status": [unsure("com.a", "Gallery app")]})
    page = open_page(qtbot, cli)

    assert page.screen == "unsure"
    assert page.title_label.text() == "La búsqueda no pudo decidir"
    # The name in the UI language (learnt this session), not the CLI's.
    assert page.body_label.text().startswith("Galería (com.a) ya no se puede cambiar")
    assert "No vamos a culpar a ninguna app" in page.body_label.text()
    assert "Puedes empezar de nuevo sin esa app" in page.count_label.text()
    assert visible(page.restart_button)
    assert page.restart_button.text() == "Empezar de nuevo"
    assert page.restart_button.accessibleName() == "Empezar de nuevo"
    assert visible(page.abort_button)
    assert page.abort_button.isEnabled() is True
    # Never the intro's Start, never an answer, never the CLI's words.
    for widget in (page.start_button, page.still_broken_button, page.fixed_button,
                   page.restore_button, page.detail_label):
        assert not visible(widget)
    assert page.search_known is True
    assert cli.calls == ["status"]


def test_unsure_uses_the_cli_name_when_the_app_knows_none(qtbot):
    cli = FakeBisectCli({"status": [unsure("com.zzz", "Weather")]})
    page = open_page(qtbot, cli)
    assert page.body_label.text().startswith("Weather (com.zzz) ya no se puede cambiar")


def test_unsure_without_a_dropped_app_still_explains(qtbot):
    cli = FakeBisectCli({"status": [state("unsure")]})
    page = open_page(qtbot, cli)
    assert page.screen == "unsure"
    assert page.body_label.text().startswith("Una de las apps ya no se puede cambiar")


def test_answer_that_turns_unsure_shows_the_screen_then_restart_starts_over(qtbot):
    cli = FakeBisectCli(
        {
            "status": [in_test("com.a", "com.b", steps_left=2)],
            "still-broken": [unsure("com.b", "")],
            "restart": [in_test("com.a", steps_left=1)],
        }
    )
    page = open_page(qtbot, cli)
    started: list[bool] = []
    page.search_started.connect(lambda: started.append(True))
    held: list[bool] = []
    original = cli.bisect

    def bisect(sub, last_session=False):
        held.append(page.context.write_lock.held_by(page))
        return original(sub, last_session)

    cli.bisect = bisect
    page.still_broken_button.click()
    settle(qtbot, page)
    assert page.screen == "unsure"
    assert page.body_label.text().startswith("com.b ya no se puede cambiar")

    page.restart_button.click()
    settle(qtbot, page)
    assert cli.calls == ["status", "still-broken", "restart"]
    # Every step that changes the phone held the write lock.
    assert held == [True, True]
    assert page.context.write_lock.busy is False
    assert page.screen == "step"
    assert page.count_label.text() == "La búsqueda tomará hasta 1 prueba."
    assert started == [True]


def test_abort_from_unsure_puts_everything_back(qtbot):
    cli = FakeBisectCli({"status": [unsure()], "abort": [state("aborted")]})
    page = open_page(qtbot, cli)
    page.abort_button.click()
    settle(qtbot, page)
    assert cli.calls == ["status", "abort"]
    assert page.screen == "aborted"


def test_unsure_waits_while_another_page_writes(qtbot):
    cli = FakeBisectCli({"status": [unsure()]})
    page = open_page(qtbot, cli)
    page.context.write_lock.acquire(object())
    assert page.restart_button.isEnabled() is False
    assert page.abort_button.isEnabled() is False
    page._send("restart")
    assert cli.calls == ["status"]


def test_refused_because_unsure_never_shows_the_cli_text(qtbot):
    # The search turned unsure elsewhere; this window still shows a test.
    cli = FakeBisectCli(
        {
            "status": [in_test("com.a", steps_left=2), unsure("com.a", "")],
            "fixed": [CliRefused("exit 2", ENGLISH_CLI)],
        }
    )
    page = open_page(qtbot, cli)
    page.fixed_button.click()
    settle(qtbot, page)

    assert page.screen == "error"
    assert page.body_label.text() == (
        "La búsqueda no pudo decidir, así que no admite respuestas. "
        "Vuelve a intentarlo para ver cómo quedó."
    )
    assert not visible(page.detail_label)
    assert "bisect" not in page.detail_label.text()
    assert visible(page.abort_button)

    # Retry reads the status (it never re-sends the answer): the unsure screen.
    page.retry_button.click()
    settle(qtbot, page)
    assert cli.calls == ["status", "fixed", "status"]
    assert page.screen == "unsure"


def test_refused_restart_reads_the_status_on_retry(qtbot):
    cli = FakeBisectCli(
        {
            "status": [unsure(), unsure()],
            "restart": [CliRefused("exit 2", "there is nothing to restart")],
        }
    )
    page = open_page(qtbot, cli)
    page.restart_button.click()
    settle(qtbot, page)
    assert page.screen == "error"
    assert not visible(page.detail_label)
    assert visible(page.abort_button)
    page.retry_button.click()
    settle(qtbot, page)
    assert cli.calls == ["status", "restart", "status"]
    assert page.screen == "unsure"


def test_unsure_english_copy(qtbot):
    cli = FakeBisectCli({"status": [unsure("com.a", "Gallery app")]})
    page = open_page(qtbot, cli, "en")
    assert page.title_label.text() == "The search could not decide"
    assert page.body_label.text().startswith("Gallery app (com.a) can no longer be changed")
    assert page.restart_button.text() == "Start again"
