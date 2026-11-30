"""ApplyController: batches, re-plans, partial state and the undo path."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from cleanyourphone_app.domain.apply import (
    ApplyController,
    ApplyProgress,
    ApplyResult,
    CommonRound,
    RESUMABLE_RESTART,
    ads_batches,
    phone_unlocked,
)
from cleanyourphone_app.domain.models import (
    PlanData,
    PlanRow,
    ProbeData,
    RebootResult,
    RecheckData,
    ReportJournal,
)
from cleanyourphone_app.services.cli import CliResult

BACKUP = Path("C:/backup/20260101_120000")
PASS_CHECKS = [{"check": "Device", "status": "PASS", "detail": "Pixel 8"}]
BENCH_ROWS = [
    {
        "metric": "ram_available_mb",
        "label": "RAM available (MB)",
        "before": 1001,
        "after": 1407,
        "delta": 406,
        "pct": 40.6,
    },
    {
        "metric": "packages_enabled",
        "label": "Packages enabled",
        "before": 211,
        "after": 197,
        "delta": -14,
        "pct": -6.6,
    },
]


def row(action: str, package: str) -> PlanRow:
    return PlanRow(action=action, package=package)


def plan(*packages: str, action: str = "DISABLE") -> PlanData:
    return PlanData(
        profile_id="pixel-8",
        match=True,
        verification="device",
        auto_apply=True,
        rows=tuple(row(action, package) for package in packages),
    )


class FakeApplyCli:
    """Records every call in the exact argv shape the real client uses."""

    def __init__(
        self,
        *,
        plans: list[PlanData | Exception] | None = None,
        verify_checks: list[dict[str, str]] | None = None,
    ) -> None:
        self.plans = (
            list(plans)
            if plans is not None
            else [plan("a", "b", "c", "d", "e", "f")]
        )
        self.calls: list[CliResult] = []
        self.plan_calls: list[str] = []
        self.disable_calls: list[tuple[str, ...]] = []
        self.disable_results: list[int] = []
        self.list_disabled_result: set[str] = set()
        self.list_disabled_error: Exception | None = None
        self.verify_calls = 0
        self.verify_checks = list(verify_checks or PASS_CHECKS)
        self.verify_queue: list[list[dict[str, str]]] = []
        self.verify_error: Exception | None = None
        self.restore_dry_run_result = CliResult(
            ("restore", "--dry-run"),
            0,
            "WOULD ENABLE com.example.disabled\nDry run. Nothing changed.",
            "",
        )
        self.restore_result = CliResult(("restore",), 0, "Restore complete.", "")
        self.restore_from_backup_calls: list[tuple[Path, bool]] = []
        self.restore_from_backup_result = CliResult(
            ("restore", "--from-backup", str(BACKUP), "--yes"),
            0,
            "Restore from backup complete.",
            "",
        )
        self.dns_set_calls: list[str] = []
        self.dns_set_result = CliResult(("dns", "set", "adguard"), 0, "", "")
        self.dns_set_error: Exception | None = None
        self.dns_check_calls = 0
        self.dns_check_result = {
            "ad_domain": "doubleclick.net",
            "ad_ip": "0.0.0.0",
            "ad_state": "blocked",
            "ad_blocked": True,
            "control_domain": "wikipedia.org",
            "control_ip": "203.0.113.7",
            "control_state": "ok",
            "online": True,
        }
        self.dns_check_error: Exception | None = None
        self.bench_snapshot_calls: list[str] = []
        self.bench_snapshot_errors: dict[str, Exception] = {}
        self.bench_compare_calls: list[tuple[str, str]] = []
        self.bench_compare_error: Exception | None = None
        self.bench_rows = [dict(row) for row in BENCH_ROWS]

    def plan(self, profile_id: str) -> PlanData:
        self.plan_calls.append(profile_id)
        self.calls.append(
            CliResult(("--json", "plan", "--profile", profile_id), 0, "", "")
        )
        result = self.plans.pop(0) if len(self.plans) > 1 else self.plans[0]
        if isinstance(result, Exception):
            self.plans = [result]
            raise result
        return result

    def disable(self, packages) -> CliResult:
        batch = tuple(packages)
        self.disable_calls.append(batch)
        returncode = self.disable_results.pop(0) if self.disable_results else 0
        result = CliResult(("disable", *batch), returncode, "", "")
        self.calls.append(result)
        return result

    def list_disabled(self) -> set[str]:
        self.calls.append(
            CliResult(("--json", "list", "--state", "disabled"), 0, "", "")
        )
        if self.list_disabled_error is not None:
            raise self.list_disabled_error
        return set(self.list_disabled_result)

    def verify(self) -> dict:
        self.verify_calls += 1
        self.calls.append(CliResult(("--json", "verify"), 0, "", ""))
        if self.verify_error is not None:
            raise self.verify_error
        checks = self.verify_queue.pop(0) if self.verify_queue else self.verify_checks
        return {"checks": [dict(check) for check in checks]}

    def restore_dry_run(self) -> CliResult:
        self.calls.append(self.restore_dry_run_result)
        return self.restore_dry_run_result

    def restore(self) -> CliResult:
        self.calls.append(self.restore_result)
        return self.restore_result

    def restore_from_backup(self, backup: Path, yes: bool = True) -> CliResult:
        self.restore_from_backup_calls.append((Path(backup), yes))
        self.calls.append(self.restore_from_backup_result)
        return self.restore_from_backup_result

    def dns_set(self, provider: str) -> CliResult:
        self.dns_set_calls.append(provider)
        self.calls.append(self.dns_set_result)
        if self.dns_set_error is not None:
            raise self.dns_set_error
        return self.dns_set_result

    def dns_check(self) -> dict:
        self.dns_check_calls += 1
        self.calls.append(CliResult(("--json", "dns", "check"), 0, "", ""))
        if self.dns_check_error is not None:
            raise self.dns_check_error
        return dict(self.dns_check_result)

    def bench_snapshot(self, label: str) -> dict:
        self.bench_snapshot_calls.append(label)
        self.calls.append(
            CliResult(
                ("--json", "bench", "snapshot", "--label", label), 0, "", ""
            )
        )
        error = self.bench_snapshot_errors.get(label)
        if error is not None:
            raise error
        before = label == "before"
        return {
            "path": f"C:/bench/{label}.json",
            "data": {
                "timestamp": "2026-11-10 10:00:00",
                "model": "Google Pixel 8",
                "android": "14",
                "build": "AP1A.240505.004",
                "ram_available_mb": 1001 if before else 1407,
                "packages_enabled": 211 if before else 197,
                "processes": 333 if before else 321,
                "private_dns_mode": "opportunistic" if before else "hostname",
                "private_dns_specifier": "" if before else "dns.adguard-dns.com",
            },
        }

    def bench_compare(self, before, after) -> dict:
        self.bench_compare_calls.append((str(before), str(after)))
        self.calls.append(
            CliResult(
                ("--json", "bench", "compare", str(before), str(after)),
                0,
                "",
                "",
            )
        )
        if self.bench_compare_error is not None:
            raise self.bench_compare_error
        return {
            "path": "C:/bench/compare-20260101_000000.md",
            "rows": [dict(row) for row in self.bench_rows],
        }


def test_success_runs_plan_before_each_batch_and_verifies_once_per_batch():
    cli = FakeApplyCli()
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run(
        selected=("a", "b", "c", "d", "e", "f"), profile_id="pixel-8"
    )

    assert result.completed is True
    first_plan = next(
        call for call in cli.calls if call.args[:2] == ("--json", "plan")
    )
    assert first_plan.args[:4] == ("--json", "plan", "--profile", "pixel-8")
    assert cli.disable_calls == [("a", "b", "c", "d", "e"), ("f",)]
    assert cli.plan_calls == ["pixel-8", "pixel-8"]
    assert cli.verify_calls == 2
    assert result.failed_batch is None
    assert result.remaining_disabled == ()
    assert result.verify["checks"][0]["status"] == "PASS"


def test_failed_batch_reports_remaining_disabled_packages():
    cli = FakeApplyCli()
    cli.disable_results = [0, 1]
    cli.list_disabled_result = {"a", "b"}
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run(("a", "b", "c", "d", "e", "f"), "pixel-8")

    assert result.completed is False
    assert result.failed_batch == ("f",)
    assert set(result.remaining_disabled) == {"a", "b"}
    assert result.rollback_verified is False
    assert result.verify["checks"][0]["status"] == "PASS"


def test_undo_uses_dry_run_then_restore():
    cli = FakeApplyCli()
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.undo()

    assert result.restored is True
    assert cli.calls[-2].args == ("restore", "--dry-run")
    assert cli.calls[-1].args == ("restore",)


def test_replan_removing_a_selected_package_prevents_it_from_being_disabled():
    first = plan("a", "b", "c", "d", "e", "f")
    second = plan("a", "b", "c", "d", "e", "f", action="BLOCKED")
    cli = FakeApplyCli(plans=[first, second])
    cli.list_disabled_result = {"a"}
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run(("a", "b", "c", "d", "e", "f"), "pixel-8")

    assert cli.disable_calls == [("a", "b", "c", "d", "e")]
    assert "f" not in {package for batch in cli.disable_calls for package in batch}
    assert result.completed is False
    assert result.failed_batch is None
    assert result.remaining_disabled == ("a",)
    assert cli.plan_calls == ["pixel-8", "pixel-8"]


def test_a_replan_dropping_one_package_from_a_non_empty_batch_is_partial():
    dropped = PlanData(
        profile_id="pixel-8",
        match=True,
        verification="device",
        auto_apply=True,
        rows=(
            row("DISABLE", "a"),
            row("BLOCKED", "b"),
            row("DISABLE", "c"),
            row("DISABLE", "d"),
            row("DISABLE", "e"),
            row("DISABLE", "f"),
        ),
    )
    cli = FakeApplyCli(plans=[dropped, plan("a", "b", "c", "d", "e", "f")])
    cli.list_disabled_result = {"a"}
    events: list[ApplyProgress] = []
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run(
        ("a", "b", "c", "d", "e", "f"),
        "pixel-8",
        on_progress=events.append,
    )

    assert cli.disable_calls == [("a", "c", "d", "e"), ("f",)]
    assert "b" not in {package for batch in cli.disable_calls for package in batch}
    assert result.completed is False
    assert result.failed_batch is None
    assert events[1].completed == ("a", "c", "d", "e")
    assert events[3].completed == ("a", "c", "d", "e", "f")


def test_restore_failure_offers_the_backup_without_silently_retrying():
    cli = FakeApplyCli()
    cli.restore_result = CliResult(("restore",), 1, "", "serial does not match")
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.undo()

    assert result.restored is False
    assert result.fallback_backup == BACKUP
    restore_calls = [call.args for call in cli.calls if call.args and call.args[0] == "restore"]
    assert restore_calls == [("restore", "--dry-run"), ("restore",)]
    assert cli.restore_from_backup_calls == []

    fallback = controller.restore_from_backup()

    assert fallback.restored is True
    assert cli.restore_from_backup_calls == [(BACKUP, True)]


def test_dry_run_failure_does_not_start_restore():
    cli = FakeApplyCli()
    cli.restore_dry_run_result = CliResult(
        ("restore", "--dry-run"), 1, "", "journal unavailable"
    )
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.undo()

    assert result.restored is False
    assert result.dry_run_failed is True
    assert result.fallback_backup == BACKUP
    assert [call.args for call in cli.calls] == [("restore", "--dry-run")]


def test_a_failed_verify_stops_before_the_next_batch():
    cli = FakeApplyCli()
    cli.verify_queue = [
        [{"check": "Home", "status": "FAIL", "detail": "no Home app"}],
    ]
    cli.list_disabled_result = {"a"}
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run(("a", "b", "c", "d", "e", "f"), "pixel-8")

    assert result.completed is False
    assert result.failed_batch == ("a", "b", "c", "d", "e")
    assert result.remaining_disabled == ("a",)
    assert cli.disable_calls == [("a", "b", "c", "d", "e")]
    assert cli.verify_calls == 1


def test_a_failed_batch_that_rolled_back_cleanly_is_reported_verified():
    cli = FakeApplyCli()
    cli.disable_results = [1]
    cli.list_disabled_result = set()
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run(("a", "b"), "pixel-8")

    assert result.completed is False
    assert result.failed_batch == ("a", "b")
    assert result.remaining_disabled == ()
    assert result.rollback_verified is True


def test_stop_requested_between_batches_sends_nothing_more():
    cli = FakeApplyCli()
    checks = iter([False, True])
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run(
        ("a", "b", "c", "d", "e", "f"),
        "pixel-8",
        should_stop=lambda: next(checks, True),
    )

    assert cli.disable_calls == [("a", "b", "c", "d", "e")]
    assert result.completed is False
    assert result.failed_batch is None
    assert result.remaining_disabled == ()


def test_progress_reports_each_batch_and_its_completed_packages():
    cli = FakeApplyCli(plans=[plan(*[f"p{index}" for index in range(1, 8)])])
    events: list[ApplyProgress] = []
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run(
        tuple(f"p{index}" for index in range(1, 8)),
        "pixel-8",
        on_progress=events.append,
    )

    assert result.completed is True
    assert [event.phase for event in events] == [
        "started",
        "done",
        "started",
        "done",
    ]
    assert [event.batch_index for event in events] == [1, 1, 2, 2]
    assert [event.total_batches for event in events] == [2, 2, 2, 2]
    assert events[1].completed == ("p1", "p2", "p3", "p4", "p5")
    assert events[3].completed == tuple(f"p{index}" for index in range(1, 8))


def test_plan_failure_stops_without_sending_the_batch():
    cli = FakeApplyCli(plans=[RuntimeError("plan crashed")])
    cli.list_disabled_result = set()
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run(("a", "b"), "pixel-8")

    assert result.completed is False
    assert result.failed_batch == ("a", "b")
    assert result.rollback_verified is False
    assert cli.disable_calls == []


def test_run_rejects_an_empty_selection_or_profile():
    cli = FakeApplyCli()
    controller = ApplyController(cli, backup=BACKUP)

    with pytest.raises(ValueError):
        controller.run((), "pixel-8")
    with pytest.raises(ValueError):
        controller.run(("a",), "")

    assert cli.calls == []


def test_ads_are_off_by_default_and_make_no_dns_calls():
    cli = FakeApplyCli()
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run(("a", "b"), "pixel-8")

    assert result.completed is True
    assert result.ads_provider is None
    assert result.ads_check is None
    assert result.ads_error is None
    assert cli.dns_set_calls == []
    assert cli.dns_check_calls == 0


def test_ads_provider_sets_dns_after_the_last_package_batch():
    cli = FakeApplyCli()
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run(("a", "b"), "pixel-8", ads_provider="adguard")

    assert result.completed is True
    assert cli.disable_calls == [("a", "b")]
    assert cli.dns_set_calls == ["adguard"]
    assert cli.dns_check_calls == 1
    assert result.ads_provider == "adguard"
    assert result.ads_check["ad_blocked"] is True
    assert result.ads_error is None

    disable_index = max(
        index
        for index, call in enumerate(cli.calls)
        if call.args and call.args[0] == "disable"
    )
    dns_set_index = next(
        index
        for index, call in enumerate(cli.calls)
        if call.args[:2] == ("dns", "set")
    )
    assert disable_index < dns_set_index
    dns_check_index = _call_index(cli, ("--json", "dns", "check"))
    assert dns_set_index < dns_check_index


def test_dns_set_failure_keeps_the_package_success_and_reports_ads_error():
    cli = FakeApplyCli()
    cli.dns_set_result = CliResult(("dns", "set", "adguard"), 1, "", "no dns")
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run(("a", "b"), "pixel-8", ads_provider="adguard")

    assert result.completed is True
    assert result.failed_batch is None
    assert result.remaining_disabled == ()
    assert result.ads_provider == "adguard"
    assert result.ads_check is None
    assert result.ads_error == "set"
    assert cli.disable_calls == [("a", "b")]
    assert cli.dns_check_calls == 0
    assert all(
        not call.args or call.args[0] != "restore" for call in cli.calls
    )


def test_dns_set_exception_keeps_the_package_success():
    cli = FakeApplyCli()
    cli.dns_set_error = RuntimeError("dns crashed")
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run(("a", "b"), "pixel-8", ads_provider="adguard")

    assert result.completed is True
    assert result.ads_error == "set"
    assert cli.disable_calls == [("a", "b")]
    assert cli.dns_check_calls == 0


def test_dns_check_offline_is_reported_with_the_payload():
    cli = FakeApplyCli()
    cli.dns_check_result = {
        "ad_domain": "doubleclick.net",
        "ad_ip": "",
        "ad_state": "unknown",
        "ad_blocked": None,
        "control_domain": "wikipedia.org",
        "control_ip": "",
        "control_state": "unknown",
        "online": False,
    }
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run(("a", "b"), "pixel-8", ads_provider="adguard")

    assert result.completed is True
    assert result.ads_error == "offline"
    assert result.ads_check["online"] is False
    assert cli.dns_check_calls == 1


def test_dns_check_without_confirmed_blocking_is_not_reported_as_success():
    cli = FakeApplyCli()
    cli.dns_check_result = {
        "ad_domain": "doubleclick.net",
        "ad_ip": "142.250.184.14",
        "ad_state": "ok",
        "ad_blocked": False,
        "control_domain": "wikipedia.org",
        "control_ip": "203.0.113.7",
        "control_state": "ok",
        "online": True,
    }
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run(("a", "b"), "pixel-8", ads_provider="adguard")

    assert result.completed is True
    assert result.ads_error == "unconfirmed"
    assert result.ads_check["ad_blocked"] is False


def test_a_failed_batch_never_starts_the_ads_step():
    cli = FakeApplyCli()
    cli.disable_results = [1]
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run(("a", "b"), "pixel-8", ads_provider="adguard")

    assert result.completed is False
    assert result.ads_provider is None
    assert result.ads_error is None
    assert cli.dns_set_calls == []
    assert cli.dns_check_calls == 0


def test_run_rejects_an_invalid_ads_provider_before_any_write():
    cli = FakeApplyCli()
    controller = ApplyController(cli, backup=BACKUP)

    with pytest.raises(ValueError):
        controller.run(("a",), "pixel-8", ads_provider="   ")

    assert cli.calls == []


def _call_index(cli: FakeApplyCli, args: tuple[str, ...]) -> int:
    return [call.args for call in cli.calls].index(args)


def test_apply_takes_the_before_snapshot_before_the_first_batch():
    cli = FakeApplyCli()
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run(("a", "b"), "pixel-8")

    assert result.completed is True
    assert cli.bench_snapshot_calls == ["before", "after"]
    assert result.bench_before["path"] == "C:/bench/before.json"
    assert result.bench_after["path"] == "C:/bench/after.json"
    assert result.bench_rows == tuple(dict(row) for row in BENCH_ROWS)
    assert result.bench_error is None

    assert cli.calls[0].args == (
        "--json",
        "bench",
        "snapshot",
        "--label",
        "before",
    )
    before_index = _call_index(
        cli, ("--json", "bench", "snapshot", "--label", "before")
    )
    first_plan = _call_index(cli, ("--json", "plan", "--profile", "pixel-8"))
    first_disable = next(
        index
        for index, call in enumerate(cli.calls)
        if call.args and call.args[0] == "disable"
    )
    compare_index = _call_index(
        cli,
        (
            "--json",
            "bench",
            "compare",
            "C:/bench/before.json",
            "C:/bench/after.json",
        ),
    )
    assert before_index < first_plan < first_disable < compare_index


def test_apply_takes_the_after_snapshot_and_compares_after_the_ads_step():
    cli = FakeApplyCli()
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run(("a", "b"), "pixel-8", ads_provider="adguard")

    assert result.completed is True
    assert cli.bench_snapshot_calls == ["before", "after"]
    assert cli.bench_compare_calls == [
        ("C:/bench/before.json", "C:/bench/after.json")
    ]

    dns_set_index = _call_index(cli, ("dns", "set", "adguard"))
    dns_check_index = _call_index(cli, ("--json", "dns", "check"))
    after_index = _call_index(
        cli, ("--json", "bench", "snapshot", "--label", "after")
    )
    compare_index = _call_index(
        cli,
        (
            "--json",
            "bench",
            "compare",
            "C:/bench/before.json",
            "C:/bench/after.json",
        ),
    )
    assert dns_set_index < dns_check_index < after_index < compare_index


def test_a_bench_snapshot_failure_keeps_the_packages_completed():
    cli = FakeApplyCli()
    cli.bench_snapshot_errors["before"] = RuntimeError("bench crashed")
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run(("a", "b"), "pixel-8")

    assert result.completed is True
    assert result.failed_batch is None
    assert result.bench_error == "before"
    assert result.bench_before is None
    assert result.bench_after is not None
    assert cli.bench_snapshot_calls == ["before", "after"]
    assert cli.bench_compare_calls == []
    assert cli.disable_calls == [("a", "b")]
    assert all(
        not call.args or call.args[0] != "restore" for call in cli.calls
    )


def test_a_bench_after_failure_keeps_the_packages_completed():
    cli = FakeApplyCli()
    cli.bench_snapshot_errors["after"] = RuntimeError("bench crashed")
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run(("a", "b"), "pixel-8")

    assert result.completed is True
    assert result.bench_error == "after"
    assert result.bench_before is not None
    assert result.bench_after is None
    assert result.bench_rows == ()
    assert cli.bench_compare_calls == []
    assert cli.disable_calls == [("a", "b")]
    assert all(
        not call.args or call.args[0] != "restore" for call in cli.calls
    )


def test_a_bench_compare_failure_keeps_the_snapshots_and_the_packages():
    cli = FakeApplyCli()
    cli.bench_compare_error = RuntimeError("compare crashed")
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run(("a", "b"), "pixel-8")

    assert result.completed is True
    assert result.bench_error == "compare"
    assert result.bench_before is not None
    assert result.bench_after is not None
    assert result.bench_rows == ()
    assert cli.disable_calls == [("a", "b")]


def test_a_failed_batch_never_takes_an_after_snapshot():
    cli = FakeApplyCli()
    cli.disable_results = [1]
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run(("a", "b"), "pixel-8")

    assert result.completed is False
    assert cli.bench_snapshot_calls == ["before"]
    assert cli.bench_compare_calls == []


def test_apply_result_is_frozen():
    result = ApplyResult(completed=True, verify={"checks": []})

    with pytest.raises(FrozenInstanceError):
        result.completed = False  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Ads path: disable and silence batches, no profile
# ---------------------------------------------------------------------------


class FakeAdsApplyCli(FakeApplyCli):
    """Adds ``silence`` and the two read-backs: the journal and ``recheck``.

    By default the journal records every package a successful ``silence``
    call was given, like the real CLI when each permission was granted.
    ``skip`` lists packages the CLI skips (permission already denied), and a
    failed silence call is rolled back, so it records nothing.
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.silence_calls: list[tuple[str, ...]] = []
        self.silence_results: list[int] = []
        self.journal_silenced: set[str] = set()
        self.skip: set[str] = set()
        self.unsilenced: tuple[str, ...] = ()
        self.report_error: Exception | None = None
        self.recheck_error: Exception | None = None
        self.identified = True
        self.report_calls = 0
        self.recheck_calls = 0

    def disable(self, packages) -> CliResult:
        result = super().disable(packages)
        if result.returncode == 0:
            self.list_disabled_result.update(result.args[1:])
        return result

    def silence(self, packages) -> CliResult:
        batch = tuple(packages)
        self.silence_calls.append(batch)
        returncode = self.silence_results.pop(0) if self.silence_results else 0
        if returncode == 0:
            self.journal_silenced.update(p for p in batch if p not in self.skip)
        result = CliResult(("silence", *batch), returncode, "", "")
        self.calls.append(result)
        return result

    def report_json(self) -> ReportJournal:
        self.report_calls += 1
        if self.report_error is not None:
            raise self.report_error
        return ReportJournal(
            identified=self.identified,
            silenced=tuple(sorted(self.journal_silenced)),
        )

    def recheck(self) -> RecheckData:
        self.recheck_calls += 1
        if self.recheck_error is not None:
            raise self.recheck_error
        return RecheckData(unsilenced=self.unsilenced)


def ads_changes(disable: int, silence: int) -> list[tuple[str, str]]:
    return [(f"d{i}", "disable") for i in range(disable)] + [
        (f"s{i}", "silence") for i in range(silence)
    ]


def test_ads_batches_split_by_action_and_size():
    changes = [("s0", "silence"), *ads_changes(7, 0), ("s1", "silence")]
    assert ads_batches(changes) == [
        ("disable", ("d0", "d1", "d2", "d3", "d4")),
        ("disable", ("d5", "d6")),
        ("silence", ("s0", "s1")),
    ]


def test_ads_batches_never_accept_an_unknown_action():
    with pytest.raises(ValueError):
        ads_batches([("a", "disable"), ("b", "uninstall")])


def test_run_ads_sends_disable_and_silence_in_batches_of_five_and_verifies_each():
    cli = FakeAdsApplyCli()
    controller = ApplyController(cli, backup=BACKUP)
    progress: list[ApplyProgress] = []

    result = controller.run_ads(ads_changes(6, 7), on_progress=progress.append)

    assert result.completed is True
    assert cli.disable_calls == [("d0", "d1", "d2", "d3", "d4"), ("d5",)]
    assert cli.silence_calls == [("s0", "s1", "s2", "s3", "s4"), ("s5", "s6")]
    assert all(len(batch) <= 5 for batch in cli.disable_calls + cli.silence_calls)
    assert cli.verify_calls == 4
    assert cli.plan_calls == []  # no profile on the ads path
    assert cli.bench_snapshot_calls == []
    assert [p.action for p in progress if p.phase == "done"] == [
        "disable",
        "disable",
        "silence",
        "silence",
    ]
    assert progress[-1].completed == tuple(p for p, _a in ads_changes(6, 7))
    assert result.silenced == tuple(f"s{i}" for i in range(7))
    # Once before the first batch (already silenced?), once to read back.
    assert cli.report_calls == 2 and cli.recheck_calls == 2


def test_run_ads_without_silence_rows_never_reads_the_journal():
    cli = FakeAdsApplyCli()
    result = ApplyController(cli, backup=BACKUP).run_ads(ads_changes(3, 0))
    assert result.completed is True
    assert result.silenced == ()
    assert cli.report_calls == 0 and cli.recheck_calls == 0


def test_run_ads_skip_only_silence_counts_zero_silenced():
    cli = FakeAdsApplyCli()
    cli.skip = {"s0", "s1"}  # permission already denied: the CLI skips them
    result = ApplyController(cli, backup=BACKUP).run_ads(ads_changes(1, 2))

    assert result.completed is True
    assert result.silenced == ()
    assert result.silence_unconfirmed == ()


def test_run_ads_does_not_count_a_package_recheck_finds_granted_again():
    cli = FakeAdsApplyCli()
    cli.unsilenced = ("s1",)
    result = ApplyController(cli, backup=BACKUP).run_ads(ads_changes(0, 3))
    assert result.silenced == ("s0", "s2")


def test_run_ads_never_counts_a_package_from_an_earlier_run_it_did_not_send():
    cli = FakeAdsApplyCli()
    cli.journal_silenced = {"old.app"}
    result = ApplyController(cli, backup=BACKUP).run_ads(ads_changes(0, 1))
    assert result.silenced == ("s0",)


def test_run_ads_read_back_failure_reports_unconfirmed_never_silenced():
    cli = FakeAdsApplyCli()
    cli.report_error = RuntimeError("report failed")
    result = ApplyController(cli, backup=BACKUP).run_ads(ads_changes(0, 2))
    assert result.completed is True
    assert result.silenced == ()
    assert result.silence_unconfirmed == ("s0", "s1")

    cli = FakeAdsApplyCli()
    cli.recheck_error = RuntimeError("recheck failed")
    result = ApplyController(cli, backup=BACKUP).run_ads(ads_changes(0, 1))
    assert result.silence_unconfirmed == ("s0",)

    cli = FakeAdsApplyCli()
    cli.identified = False
    result = ApplyController(cli, backup=BACKUP).run_ads(ads_changes(0, 1))
    assert result.silence_unconfirmed == ("s0",)


def test_run_ads_stops_on_the_first_failed_batch_and_rereads_the_phone():
    cli = FakeAdsApplyCli()
    cli.disable_results = [0, 1]
    cli.list_disabled_result = {"other"}
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run_ads(ads_changes(7, 3))

    assert result.completed is False
    assert result.failed_batch == ("d5", "d6")
    assert result.failed_action == "disable"
    assert result.remaining_disabled == ("d0", "d1", "d2", "d3", "d4")
    assert result.disabled_unknown is False
    assert result.silenced == ()
    assert result.rollback_verified is False
    assert cli.silence_calls == []  # nothing after the failure
    assert cli.report_calls == 1  # the pre-read only: no silence batch sent


def test_run_ads_failed_silence_batch_reports_regranted_and_still_silenced():
    cli = FakeAdsApplyCli()
    cli.silence_results = [0, 1]
    cli.list_disabled_result = set()
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run_ads(ads_changes(1, 7))

    assert result.completed is False
    assert result.failed_action == "silence"
    assert result.failed_batch == ("s5", "s6")
    assert result.remaining_disabled == ("d0",)
    # The CLI rolled the failed batch back: those are on again.
    assert result.regranted == ("s5", "s6")
    assert result.silenced == ("s0", "s1", "s2", "s3", "s4")
    assert result.silence_unconfirmed == ()
    assert result.rollback_verified is False


def test_run_ads_failed_silence_batch_with_a_clean_rollback_is_verified():
    cli = FakeAdsApplyCli()
    cli.silence_results = [1]
    result = ApplyController(cli, backup=BACKUP).run_ads(ads_changes(0, 2))
    assert result.regranted == ("s0", "s1")
    assert result.silenced == ()
    assert result.rollback_verified is True


def test_run_ads_unreadable_disabled_list_after_a_failed_silence_batch():
    cli = FakeAdsApplyCli()
    cli.silence_results = [0, 1]
    cli.list_disabled_error = RuntimeError("adb gone")
    result = ApplyController(cli, backup=BACKUP).run_ads(ads_changes(2, 7))

    assert result.completed is False
    assert result.disabled_unknown is True
    assert result.remaining_disabled == ()
    assert result.silenced == ("s0", "s1", "s2", "s3", "s4")
    assert result.rollback_verified is False


def test_run_ads_a_failed_verify_stops_before_the_next_batch():
    cli = FakeAdsApplyCli()
    cli.verify_queue = [[{"check": "Device", "status": "FAIL", "detail": "x"}]]
    controller = ApplyController(cli, backup=BACKUP)

    result = controller.run_ads(ads_changes(2, 2))

    assert result.completed is False
    assert result.failed_batch == ("d0", "d1")
    assert cli.silence_calls == []


def test_run_ads_stop_between_batches_sends_nothing_more():
    cli = FakeAdsApplyCli()
    controller = ApplyController(cli, backup=BACKUP)
    calls = {"n": 0}

    def should_stop() -> bool:
        calls["n"] += 1
        return calls["n"] > 1

    result = controller.run_ads(ads_changes(5, 2), should_stop=should_stop)

    assert result.completed is False
    assert result.failed_batch is None
    assert cli.disable_calls == [("d0", "d1", "d2", "d3", "d4")]
    assert cli.silence_calls == []


def test_run_ads_rejects_an_empty_or_unknown_selection_before_any_write():
    cli = FakeAdsApplyCli()
    controller = ApplyController(cli, backup=BACKUP)
    with pytest.raises(ValueError):
        controller.run_ads([])
    with pytest.raises(ValueError):
        controller.run_ads([("a", "hide")])
    assert cli.calls == []


# ---------------------------------------------------------------------------
# Final review: apps already off are never counted as changed by this run
# ---------------------------------------------------------------------------


def test_run_ads_reads_the_disabled_list_once_before_the_first_batch():
    cli = FakeAdsApplyCli()
    cli.list_disabled_result = {"d1", "unrelated"}
    result = ApplyController(cli, backup=BACKUP).run_ads(ads_changes(3, 0))

    reads = [c for c in cli.calls if c.args[-2:] == ("--state", "disabled")]
    assert len(reads) == 1
    assert cli.calls[0].args[-2:] == ("--state", "disabled")  # before any write
    assert cli.disable_calls == [("d0", "d2")]  # d1 was already off
    assert result.completed is True
    assert result.already_disabled == ("d1",)


def test_run_ads_own_selection_on_the_same_phone_changes_and_counts_nothing():
    cli = FakeAdsApplyCli()
    cli.list_disabled_result = {"d0", "d1"}
    cli.journal_silenced = {"s0"}
    progress: list[ApplyProgress] = []
    result = ApplyController(cli, backup=BACKUP).run_ads(
        ads_changes(2, 1), on_progress=progress.append
    )

    assert cli.disable_calls == [] and cli.silence_calls == []
    assert result.completed is True
    assert result.already_disabled == ("d0", "d1")
    assert result.already_silenced == ("s0",)
    assert result.silenced == ()
    assert progress == []  # no batch at all


def test_run_ads_resilences_an_app_an_update_turned_back_on():
    cli = FakeAdsApplyCli()
    cli.journal_silenced = {"s0"}
    cli.unsilenced = ("s0",)  # in the journal, but granted again
    result = ApplyController(cli, backup=BACKUP).run_ads(ads_changes(0, 1))
    assert cli.silence_calls == [("s0",)]
    assert result.already_silenced == ()


def test_run_ads_unreadable_disabled_list_before_the_run_sends_everything():
    cli = FakeAdsApplyCli()
    cli.list_disabled_error = RuntimeError("adb gone")
    result = ApplyController(cli, backup=BACKUP).run_ads(ads_changes(2, 0))
    assert cli.disable_calls == [("d0", "d1")]
    assert result.already_disabled == ()


# ---------------------------------------------------------------------------
# Wave B: the common round (first batch, test restart, then the rest)
# ---------------------------------------------------------------------------


class FakeCommonCli(FakeApplyCli):
    """``disable`` really turns apps off; ``reboot_wait`` returns a status.

    ``reenabled_at_restart`` lists apps the phone turns back on by itself at
    the restart, so the true count can differ from what was sent.
    """

    def __init__(self, status: str = "ok", **kwargs) -> None:
        super().__init__(**kwargs)
        self.status = status
        self.reboot_calls = 0
        self.reboot_error: Exception | None = None
        self.reenabled_at_restart: set[str] = set()

    def disable(self, packages) -> CliResult:
        result = super().disable(packages)
        if result.returncode == 0:
            self.list_disabled_result.update(result.args[1:])
        return result

    def reboot_wait(self, timeout: int = 180) -> RebootResult:
        self.reboot_calls += 1
        self.calls.append(CliResult(("--json", "reboot", "--wait"), 0, "", ""))
        if self.reboot_error is not None:
            raise self.reboot_error
        self.list_disabled_result -= self.reenabled_at_restart
        return RebootResult(status=self.status, message=f"cli says {self.status}")


def common_selection(count: int) -> tuple[str, ...]:
    return tuple(f"com.common.p{index}" for index in range(1, count + 1))


def test_restart_check_after_first_batch():
    cli = FakeCommonCli()
    round_ = CommonRound(ApplyController(cli, backup=BACKUP), common_selection(12))
    progress: list[ApplyProgress] = []

    result = round_.first(on_progress=progress.append)

    # Only the first batch (at most five) is sent, verified, then the phone
    # restarts once and the round waits for the person's answer.
    assert cli.disable_calls == [common_selection(5)]
    assert cli.reboot_calls == 1
    names = [call.args[:2] for call in cli.calls]
    assert names.index(("--json", "verify")) < names.index(("--json", "reboot"))
    assert result.awaiting_restart_check is True
    assert result.restart_status == "ok"
    assert result.completed is False
    assert result.disabled_now == common_selection(5)
    assert round_.total_batches == 3
    assert [p.phase for p in progress] == ["started", "done", "restarting"]
    assert all(len(batch) <= 5 for batch in cli.disable_calls)


def test_all_good_runs_the_rest():
    cli = FakeCommonCli()
    round_ = CommonRound(ApplyController(cli, backup=BACKUP), common_selection(12))
    round_.first()
    progress: list[ApplyProgress] = []

    result = round_.rest(on_progress=progress.append)

    assert cli.disable_calls == [
        common_selection(12)[0:5],
        common_selection(12)[5:10],
        common_selection(12)[10:12],
    ]
    # The test restart after batch 1, and one final restart after the rest.
    assert cli.reboot_calls == 2
    names = [call.args[:2] for call in cli.calls]
    assert names[-1] != ("--json", "reboot")  # read back after the restart
    assert result.completed is True
    assert result.final_restart is True
    assert result.restart_status == "ok"
    assert result.disabled_now == common_selection(12)
    assert [p.batch_index for p in progress if p.phase == "done"] == [2, 3]
    assert [p.phase for p in progress][-1] == "restarting"
    assert {p.total_batches for p in progress} == {3}


def test_one_batch_round_has_only_the_test_restart():
    cli = FakeCommonCli()
    round_ = CommonRound(ApplyController(cli, backup=BACKUP), common_selection(4))
    round_.first()

    result = round_.rest()

    assert cli.reboot_calls == 1
    assert result.completed is True
    assert result.final_restart is False


@pytest.mark.parametrize(
    "status", ["timeout", "unauthorized", "wifi_dropped", "different_phone"]
)
def test_final_restart_failure_stops_with_the_reason(status):
    cli = FakeCommonCli()
    round_ = CommonRound(ApplyController(cli, backup=BACKUP), common_selection(8))
    round_.first()
    cli.status = status

    result = round_.rest()

    assert cli.reboot_calls == 2
    assert len(cli.disable_calls) == 2
    assert result.completed is False
    assert result.final_restart is True
    assert result.restart_status == status
    assert result.disabled_unknown is True
    assert round_.can_continue is False


@pytest.mark.parametrize(
    "status",
    ["timeout", "offline", "wifi_dropped", "unauthorized", "different_phone"],
)
def test_unreachable_restart_skips_the_read_back(status):
    cli = FakeCommonCli(status=status)
    round_ = CommonRound(ApplyController(cli, backup=BACKUP), common_selection(8))

    result = round_.first()

    names = [call.args[:2] for call in cli.calls]
    after = names[names.index(("--json", "reboot")) + 1 :]
    # No adb read on a phone that is gone (or is another phone).
    assert after == []
    assert result.disabled_unknown is True
    assert result.disabled_now == ()


def test_verify_failed_restart_still_reads_the_phone():
    cli = FakeCommonCli(status="verify_failed")
    round_ = CommonRound(ApplyController(cli, backup=BACKUP), common_selection(8))

    result = round_.first()

    assert result.disabled_unknown is False
    assert result.disabled_now == common_selection(5)


def test_rest_needs_an_ok_restart_first():
    cli = FakeCommonCli(status="timeout")
    round_ = CommonRound(ApplyController(cli, backup=BACKUP), common_selection(7))
    round_.first()
    with pytest.raises(RuntimeError):
        round_.rest()
    assert len(cli.disable_calls) == 1


@pytest.mark.parametrize(
    "status",
    ["timeout", "unauthorized", "wifi_dropped", "different_phone", "verify_failed"],
)
def test_restart_failure_stops_the_round(status):
    cli = FakeCommonCli(status=status)
    round_ = CommonRound(ApplyController(cli, backup=BACKUP), common_selection(8))

    result = round_.first()

    assert result.awaiting_restart_check is False
    assert result.completed is False
    assert result.restart_status == status
    assert result.restart_message == f"cli says {status}"
    assert cli.disable_calls == [common_selection(5)]
    assert round_.can_continue is False


@pytest.mark.parametrize("status", ["wifi_dropped", "timeout"])
def test_lost_test_restart_resumes_for_the_same_phone(status):
    cli = FakeCommonCli(status=status)
    round_ = CommonRound(ApplyController(cli, backup=BACKUP), common_selection(12))
    round_.first()
    assert round_.can_resume is True
    assert round_.can_continue is False

    # The caller confirmed the same phone is attached again.
    result = round_.resume()

    assert result.awaiting_restart_check is True
    assert result.restart_status == "ok"
    assert result.disabled_unknown is False
    assert result.disabled_now == common_selection(5)
    assert round_.can_resume is False
    assert round_.can_continue is True
    assert cli.reboot_calls == 1

    cli.status = "ok"
    rest = round_.rest()
    assert len(cli.disable_calls) == 3
    assert rest.completed is True
    assert rest.disabled_now == common_selection(12)


@pytest.mark.parametrize("status", ["wifi_dropped", "timeout"])
def test_lost_final_restart_resumes_as_complete(status):
    cli = FakeCommonCli()
    round_ = CommonRound(ApplyController(cli, backup=BACKUP), common_selection(8))
    round_.first()
    cli.status = status
    stopped = round_.rest()
    assert stopped.completed is False
    assert round_.can_resume is True

    result = round_.resume()

    assert result.completed is True
    assert result.final_restart is True
    assert result.restart_status == "ok"
    assert result.disabled_now == common_selection(8)
    assert round_.can_continue is False
    assert cli.reboot_calls == 2
    with pytest.raises(RuntimeError):
        round_.resume()


@pytest.mark.parametrize(
    "status", ["unauthorized", "offline", "different_phone", "verify_failed"]
)
def test_other_restart_stops_cannot_resume(status):
    cli = FakeCommonCli(status=status)
    round_ = CommonRound(ApplyController(cli, backup=BACKUP), common_selection(8))
    round_.first()
    assert round_.can_resume is False
    with pytest.raises(RuntimeError):
        round_.resume()
    assert len(cli.disable_calls) == 1


def test_restart_that_raises_stops_the_round():
    cli = FakeCommonCli()
    cli.reboot_error = RuntimeError("sidecar died")
    round_ = CommonRound(ApplyController(cli, backup=BACKUP), common_selection(8))

    result = round_.first()

    assert result.restart_status == "unknown"
    assert result.awaiting_restart_check is False
    assert round_.can_resume is False
    assert len(cli.disable_calls) == 1


def test_changed_device_key_stops_the_round():
    # The CLI compares adb.device_key before and after the restart and says
    # ``different_phone``: nothing more may be sent to this phone.
    cli = FakeCommonCli(status="different_phone")
    round_ = CommonRound(ApplyController(cli, backup=BACKUP), common_selection(10))

    result = round_.first()

    assert result.restart_status == "different_phone"
    assert result.awaiting_restart_check is False
    assert cli.disable_calls == [common_selection(5)]
    with pytest.raises(RuntimeError):
        round_.rest()
    assert cli.disable_calls == [common_selection(5)]


def test_done_counts_true():
    cli = FakeCommonCli()
    # One app was already off before the round; one comes back on by itself
    # at the restart. Neither counts as turned off by this round.
    cli.list_disabled_result = {"com.common.p2"}
    cli.reenabled_at_restart = {"com.common.p3"}
    round_ = CommonRound(ApplyController(cli, backup=BACKUP), common_selection(7))

    first = round_.first()
    assert first.already_disabled == ("com.common.p2",)
    assert "com.common.p2" not in cli.disable_calls[0]
    assert first.disabled_now == (
        "com.common.p1",
        "com.common.p4",
        "com.common.p5",
        "com.common.p6",
    )

    result = round_.rest()
    assert cli.disable_calls[1] == ("com.common.p7",)
    assert result.completed is True
    assert result.disabled_now == (
        "com.common.p1",
        "com.common.p4",
        "com.common.p5",
        "com.common.p6",
        "com.common.p7",
    )


def test_done_count_is_unknown_when_the_phone_cannot_be_read():
    cli = FakeCommonCli()
    round_ = CommonRound(ApplyController(cli, backup=BACKUP), common_selection(3))
    round_.first()
    cli.list_disabled_error = RuntimeError("adb gone")

    result = round_.rest()

    assert result.disabled_now == ()
    assert result.disabled_unknown is True


def test_common_failed_first_batch_never_restarts():
    cli = FakeCommonCli()
    cli.disable_results = [1]
    round_ = CommonRound(ApplyController(cli, backup=BACKUP), common_selection(7))

    result = round_.first()

    assert cli.reboot_calls == 0
    assert result.failed_batch == common_selection(5)
    assert result.awaiting_restart_check is False
    assert round_.can_continue is False


def test_common_stop_between_batches_sends_nothing_more():
    cli = FakeCommonCli()
    round_ = CommonRound(ApplyController(cli, backup=BACKUP), common_selection(12))
    round_.first()

    result = round_.rest(should_stop=lambda: True)

    assert len(cli.disable_calls) == 1
    assert result.completed is False
    assert result.failed_batch is None
    assert result.disabled_now == common_selection(5)


class LockedCli(FakeCommonCli):
    """The phone stays locked after a ``locked`` restart until ``locked`` is cleared."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.locked = False

    def reboot_wait(self, timeout: int = 180) -> RebootResult:
        result = super().reboot_wait(timeout)
        self.locked = result.status == "locked"
        return result

    def verify(self) -> dict:
        if self.locked:
            return {"checks": [{"check": "SMS", "status": "WARN", "detail": "cannot read"}]}
        return super().verify()


def test_locked_status_is_known_and_resumable():
    assert RebootResult.from_dict({"status": "locked", "message": "m"}).status == "locked"
    assert "locked" in RESUMABLE_RESTART
    cli = LockedCli(status="locked")
    round_ = CommonRound(ApplyController(cli, backup=BACKUP), common_selection(8))

    result = round_.first()

    assert result.restart_status == "locked"
    assert result.restart_message == "cli says locked"
    assert result.disabled_unknown is False  # a locked phone is still read over adb
    assert result.disabled_now == common_selection(5)
    assert cli.disable_calls == [common_selection(5)]
    assert round_.can_resume is True and round_.can_continue is False


def test_locked_test_restart_stays_stopped_until_unlocked():
    cli = LockedCli(status="locked")
    round_ = CommonRound(ApplyController(cli, backup=BACKUP), common_selection(12))
    round_.first()

    again = round_.resume()  # still locked: nothing continues

    assert again.restart_status == "locked"
    assert again.awaiting_restart_check is False
    assert round_.can_resume is True and round_.can_continue is False
    assert cli.reboot_calls == 1

    cli.locked = False
    result = round_.resume()

    assert result.awaiting_restart_check is True
    assert result.restart_status == "ok"
    assert round_.can_resume is False and round_.can_continue is True
    assert cli.reboot_calls == 1  # the restart is not repeated
    cli.status = "ok"
    assert round_.rest().completed is True


def test_locked_final_restart_resumes_as_complete_once_unlocked():
    cli = LockedCli()
    round_ = CommonRound(ApplyController(cli, backup=BACKUP), common_selection(8))
    round_.first()
    cli.status = "locked"
    stopped = round_.rest()
    assert stopped.restart_status == "locked" and stopped.final_restart is True

    still = round_.resume()
    assert still.completed is False and still.final_restart is True
    assert still.restart_status == "locked"

    cli.locked = False
    done = round_.resume()
    assert done.completed is True and done.final_restart is True
    assert done.restart_status == "ok"
    assert cli.reboot_calls == 2


def test_phone_unlocked_rule():
    def sms(status):
        return {"checks": [{"check": "SMS", "status": status, "detail": ""}]}

    assert phone_unlocked(sms("PASS")) is True
    assert phone_unlocked(sms("WARN")) is False
    assert phone_unlocked({"checks": [{"check": "Emergency role", "status": "WARN"}]}) is True
    assert phone_unlocked({"checks": [{"check": "Home", "status": "FAIL"}]}) is False
    assert phone_unlocked({}) is False


def test_locked_resume_follows_the_cli_unlocked_signal():
    cli = LockedCli(status="locked")
    round_ = CommonRound(ApplyController(cli, backup=BACKUP), common_selection(12))
    round_.first()

    cli.locked = False  # verify would pass; the signal wins
    assert round_.resume(unlocked=False).restart_status == "locked"
    assert round_.can_resume is True

    cli.locked = True  # verify would warn; the signal wins
    result = round_.resume(unlocked=True)
    assert result.awaiting_restart_check is True
    assert result.restart_status == "ok"


def test_probe_unlocked_is_optional():
    base = {
        "brand": "b", "model": "m", "device": "d", "android": "11", "sdk": 30,
        "build": "x", "fingerprint": "f", "is_tv": False, "battery": {},
    }
    assert ProbeData.from_dict(base).unlocked is None
    assert ProbeData.from_dict({**base, "unlocked": None}).unlocked is None
    assert ProbeData.from_dict({**base, "unlocked": True}).unlocked is True
    assert ProbeData.from_dict({**base, "unlocked": False}).unlocked is False
    with pytest.raises(ValueError):
        ProbeData.from_dict({**base, "unlocked": "yes"})


def test_disconnected_status_is_known_resumable_and_needs_the_unlocked_signal():
    assert RebootResult.from_dict({"status": "disconnected", "message": "m"}).status == "disconnected"
    assert "disconnected" in RESUMABLE_RESTART
    cli = LockedCli(status="disconnected")
    round_ = CommonRound(ApplyController(cli, backup=BACKUP), common_selection(8))

    result = round_.first()

    assert result.restart_status == "disconnected"
    assert round_.can_resume is True and round_.can_continue is False
    again = round_.resume(unlocked=False)
    assert again.restart_status == "disconnected"
    assert round_.can_resume is True
    done = round_.resume(unlocked=True)
    assert done.awaiting_restart_check is True and done.restart_status == "ok"
    assert round_.can_resume is False and round_.can_continue is True
    assert cli.reboot_calls == 1
