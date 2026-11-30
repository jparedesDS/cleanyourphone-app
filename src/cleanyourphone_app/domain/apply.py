"""Apply a reviewed selection in verified batches, and keep undo honest.

The CLI owns every write. This controller only sequences the calls: it re-runs
the plan before each batch so a package that stopped being actionable is never
sent to ``disable``, verifies the phone after every successful batch, and on a
failure reports the packages that are still disabled instead of claiming the
phone is unchanged. After every package batch succeeds it can optionally set a
private DNS preset; a DNS failure is reported on its own and never undoes a
disabled package. It also takes a local benchmark snapshot before the first
batch and another one after the last batch and the optional DNS step, then
compares them; a benchmark failure is reported on its own and never changes the
package outcome. Undo always previews with ``restore --dry-run`` first and never
retries a failed restore on its own.

The ads path ("only ads and spam") has its own entry point, :meth:`run_ads`.
It takes ``(package, action)`` pairs, sends ``disable`` rows to ``disable`` and
``silence`` rows to ``silence`` in batches of at most five, verifies after each
batch and stops on the first failure, re-reading the phone the same way.

The common path ("common apps, low risk", wave B) is a :class:`CommonRound`:
the first batch of at most five, verified, then one test restart through
``reboot --wait``. The round waits for the person to check calls, SMS, the
camera and the home screen; only then do the remaining batches run. Any
restart status other than ``ok`` (the CLI reports another phone as
``different_phone``) stops the round for good. Its results count only what the
phone says is disabled now.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from .batches import split_batches
from .review import SELECTABLE_ACTIONS

LOGGER_NAME = "cleanyourphone_app"


@dataclass(frozen=True)
class ApplyResult:
    """The outcome of one apply run, including the phone's real state."""

    completed: bool
    failed_batch: tuple[str, ...] | None = None
    remaining_disabled: tuple[str, ...] = ()
    # Ads path only. ``silenced``: packages this run really silenced (journal
    # minus re-granted). ``regranted``: packages of a failed silence batch
    # whose notifications are on again. ``silence_unconfirmed``: silence
    # packages whose state could not be read back. ``disabled_unknown``: the
    # disabled list could not be read after a failure or stop.
    silenced: tuple[str, ...] = ()
    regranted: tuple[str, ...] = ()
    silence_unconfirmed: tuple[str, ...] = ()
    disabled_unknown: bool = False
    # Ads path only: selected packages the phone already had off before the
    # run (read once before the first batch). They are never sent and never
    # counted as changed by this run.
    already_disabled: tuple[str, ...] = ()
    already_silenced: tuple[str, ...] = ()
    failed_action: str | None = None
    rollback_verified: bool = False
    verify: dict = field(default_factory=dict)
    fallback_backup: Path | None = None
    ads_provider: str | None = None
    ads_check: dict | None = None
    ads_error: str | None = None
    bench_before: dict | None = None
    bench_after: dict | None = None
    bench_rows: tuple[dict, ...] = ()
    bench_error: str | None = None
    # Common path only. ``restart_status``: the ``reboot --wait`` status after
    # the first batch (``unknown`` when the call itself failed);
    # ``awaiting_restart_check``: the restart was ok and the round waits for
    # the person's answer; ``disabled_now``: selected apps the phone reports
    # disabled now that this round turned off (read back, never assumed).
    restart_status: str | None = None
    restart_message: str = ""
    awaiting_restart_check: bool = False
    disabled_now: tuple[str, ...] = ()
    # ``restart_status`` comes from the final restart (after the last batch).
    final_restart: bool = False


@dataclass(frozen=True)
class ApplyProgress:
    """One progress event, emitted from the apply worker thread."""

    batch_index: int
    total_batches: int
    batch: tuple[str, ...]
    completed: tuple[str, ...]
    phase: str
    action: str = "disable"


@dataclass(frozen=True)
class ApplySummary:
    """What the Done page needs: the result and the packages really touched."""

    result: ApplyResult
    applied: tuple[str, ...]
    selected: tuple[str, ...]
    stopped: bool = False
    # Ads path only: the applied disables, the packages really silenced, and
    # the (package, name, status) steps done on the phone itself, where status
    # is "opened", "failed" (the screen could not be opened) or "pending".
    # ``manual_only`` means the app changed nothing: only manual steps.
    # On the common path ``disabled`` is what the phone reports off now.
    path: str = "profile"
    disabled: tuple[str, ...] = ()
    silenced: tuple[str, ...] = ()
    manual: tuple[tuple[str, str, str], ...] = ()
    manual_only: bool = False


@dataclass(frozen=True)
class UndoResult:
    """The outcome of an undo or an explicit restore-from-backup fallback."""

    restored: bool
    dry_run: str = ""
    fallback_backup: Path | None = None
    dry_run_failed: bool = False
    used_backup: bool = False


def _selection(selected: Iterable[str]) -> tuple[str, ...]:
    if isinstance(selected, (str, bytes)):
        raise TypeError("selection must be a collection of package ids")
    packages: list[str] = []
    seen: set[str] = set()
    for package in selected:
        if not isinstance(package, str) or not package.strip():
            raise ValueError("package ids must be non-empty strings")
        if package in seen:
            continue
        seen.add(package)
        packages.append(package)
    if not packages:
        raise ValueError("selection must contain at least one package")
    return tuple(packages)


ADS_ACTIONS: tuple[str, ...] = ("disable", "silence")


def _ads_changes(changes: Iterable[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    """Validate ``(package, action)`` pairs; an unknown action never passes."""
    if isinstance(changes, (str, bytes)):
        raise TypeError("changes must be a collection of (package, action)")
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in changes:
        package, action = item
        if not isinstance(package, str) or not package.strip():
            raise ValueError("package ids must be non-empty strings")
        if action not in ADS_ACTIONS:
            raise ValueError(f"unknown ads action {action!r}")
        if package in seen:
            continue
        seen.add(package)
        pairs.append((package, action))
    if not pairs:
        raise ValueError("changes must contain at least one package")
    return tuple(pairs)


def ads_batches(
    changes: Iterable[tuple[str, str]], size: int = 5
) -> list[tuple[str, tuple[str, ...]]]:
    """Split ads changes into ``(action, batch)``: disables first, then silences.

    Each batch holds at most ``size`` packages and only one action, so every
    CLI call is either ``disable`` or ``silence``.
    """
    pairs = _ads_changes(changes)
    batches: list[tuple[str, tuple[str, ...]]] = []
    for action in ADS_ACTIONS:
        packages = [package for package, kind in pairs if kind == action]
        batches.extend(
            (action, tuple(batch)) for batch in split_batches(packages, size)
        )
    return batches


def _ads_provider(provider: str | None) -> str | None:
    """Validate the optional ads provider before any package is written."""
    if provider is None:
        return None
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError("ads provider must be a non-empty string or None")
    return provider.strip()


def _action(row: object) -> str:
    return str(getattr(row, "action", "")).strip().upper()


def _package(row: object) -> str:
    return str(getattr(row, "package", ""))


def _checks_pass(verify: dict) -> bool:
    checks = verify.get("checks") if isinstance(verify, dict) else None
    if not isinstance(checks, list) or not checks:
        return False
    return all(
        isinstance(check, dict)
        and str(check.get("status", "")).strip().upper() == "PASS"
        for check in checks
    )


def _result_ok(result: object) -> bool:
    return bool(getattr(result, "ok", False))


class ApplyController:
    """Sequence CLI apply batches and the two-step undo path."""

    def __init__(
        self,
        cli,
        backup: Path | None = None,
        *,
        batch_size: int = 5,
    ) -> None:
        if batch_size < 1:
            raise ValueError("batch size must be at least 1")
        self._cli = cli
        self._backup = Path(backup) if backup is not None else None
        self._batch_size = batch_size

    @property
    def backup(self) -> Path | None:
        return self._backup

    @property
    def batch_size(self) -> int:
        return self._batch_size

    # ------------------------------------------------------------------ apply

    def run(
        self,
        selected: Sequence[str],
        profile_id: str,
        on_progress: Callable[[ApplyProgress], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        ads_provider: str | None = None,
    ) -> ApplyResult:
        """Disable *selected* in batches, re-planning and verifying each one.

        ``ads_provider`` is optional. When set, the private DNS is configured
        only after every package batch has succeeded. A DNS failure never
        rolls back a disabled package: the result keeps ``completed=True`` and
        records ``ads_error`` instead.
        """
        packages = _selection(selected)
        if not isinstance(profile_id, str) or not profile_id.strip():
            raise ValueError("profile_id must be a non-empty string")
        requested_ads = _ads_provider(ads_provider)

        bench_before: dict | None = None
        bench_error: str | None = None
        try:
            bench_before = self._bench_snapshot("before")
        except Exception as error:  # noqa: BLE001 - a measurement is not a write
            logging.getLogger(LOGGER_NAME).warning(
                "apply bench before failed: %s", type(error).__name__
            )
            bench_error = "before"

        batches = split_batches(packages, self._batch_size)
        total = len(batches)
        applied: list[str] = []
        last_verify: dict = {}
        skipped_any = False

        for index, original in enumerate(batches, start=1):
            if should_stop is not None and should_stop():
                self._emit(
                    on_progress,
                    ApplyProgress(
                        index, total, tuple(original), tuple(applied), "stopped"
                    ),
                )
                return self._partial_result(
                    packages, last_verify, failed_batch=None
                )

            try:
                new_plan = self._cli.plan(profile_id)
            except Exception as error:  # noqa: BLE001 - the batch must stop
                logging.getLogger(LOGGER_NAME).warning(
                    "apply plan refresh failed: %s", type(error).__name__
                )
                return self._failure_result(packages, original, attempted=False)

            actionable = {
                _package(row)
                for row in getattr(new_plan, "rows", ())
                if _action(row) in SELECTABLE_ACTIONS
            }
            batch = tuple(package for package in original if package in actionable)
            if len(batch) != len(original):
                # A package stopped being actionable. The subset can still be
                # sent, but the run is partial: it must never report every
                # selected package as applied.
                skipped_any = True
            if not batch:
                self._emit(
                    on_progress,
                    ApplyProgress(
                        index, total, tuple(original), tuple(applied), "skipped"
                    ),
                )
                continue

            self._emit(
                on_progress,
                ApplyProgress(index, total, batch, tuple(applied), "started"),
            )

            try:
                disable_result = self._cli.disable(batch)
            except Exception as error:  # noqa: BLE001 - inspect the phone first
                logging.getLogger(LOGGER_NAME).warning(
                    "apply disable failed: %s", type(error).__name__
                )
                return self._failure_result(packages, batch, attempted=True)

            if not _result_ok(disable_result):
                return self._failure_result(packages, batch, attempted=True)

            try:
                verify = self._verify()
            except Exception as error:  # noqa: BLE001 - unverified is not success
                logging.getLogger(LOGGER_NAME).warning(
                    "apply verify failed: %s", type(error).__name__
                )
                return self._failure_result(packages, batch, attempted=True)

            if not _checks_pass(verify):
                return ApplyResult(
                    completed=False,
                    failed_batch=batch,
                    remaining_disabled=self._remaining(packages),
                    rollback_verified=False,
                    verify=verify,
                )

            applied.extend(batch)
            last_verify = verify
            self._emit(
                on_progress,
                ApplyProgress(index, total, batch, tuple(applied), "done"),
            )

        if skipped_any:
            return self._partial_result(
                packages, last_verify, failed_batch=None
            )

        if not last_verify:
            last_verify = self._safe_verify()

        ads_provider, ads_check, ads_error = self._configure_ads(requested_ads)

        bench_after, bench_rows, measure_error = self._measure_after(bench_before)
        if bench_error is None:
            bench_error = measure_error

        return ApplyResult(
            completed=True,
            failed_batch=None,
            remaining_disabled=(),
            rollback_verified=False,
            verify=last_verify,
            ads_provider=ads_provider,
            ads_check=ads_check,
            ads_error=ads_error,
            bench_before=bench_before,
            bench_after=bench_after,
            bench_rows=bench_rows,
            bench_error=bench_error,
        )

    def run_ads(
        self,
        changes: Iterable[tuple[str, str]],
        on_progress: Callable[[ApplyProgress], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> ApplyResult:
        """Apply the ads path: ``disable`` and ``silence`` batches, verified.

        There is no profile to re-plan against; the CLI's own guards (the
        protected list, roles, the alarm-app check) refuse anything unsafe and
        a refusal is a failed batch. The run stops on the first failed batch
        and reports what the phone still has changed.

        Whatever the outcome, when a silence batch was sent the result says
        only what is true: the packages silenced by this run are the ones the
        journal (``report --json``) lists as silenced, minus any that
        ``recheck`` finds granted again. ``silence`` may skip a package (its
        permission was not granted), and a failed batch is rolled back by the
        CLI, so a sent package is never counted as silenced by itself.
        """
        pairs = _ads_changes(changes)
        # Read the phone once before the first batch: an app that is already
        # off (an imported selection on the same phone, say) needs no change
        # and must never be counted as one this run made.
        already_disabled, already_silenced = self._already_off(pairs)
        skip = set(already_disabled) | set(already_silenced)
        pairs = tuple(pair for pair in pairs if pair[0] not in skip)
        batches = ads_batches(pairs, self._batch_size) if pairs else []
        disable_packages = tuple(p for p, action in pairs if action == "disable")
        total = len(batches)
        applied: list[str] = []
        attempted_silence: list[str] = []
        last_verify: dict = {}

        for index, (action, batch) in enumerate(batches, start=1):
            if should_stop is not None and should_stop():
                self._emit(
                    on_progress,
                    ApplyProgress(
                        index, total, batch, tuple(applied), "stopped", action
                    ),
                )
                disabled = self._read_disabled()
                return replace(
                    self._ads_result(
                        completed=False,
                        attempted_silence=attempted_silence,
                        failed_batch=None,
                        failed_action=None,
                        disabled=disabled,
                        disable_packages=disable_packages,
                        verify=last_verify or self._safe_verify(),
                    ),
                    already_disabled=already_disabled,
                    already_silenced=already_silenced,
                )

            self._emit(
                on_progress,
                ApplyProgress(index, total, batch, tuple(applied), "started", action),
            )
            if action == "silence":
                attempted_silence.extend(batch)
            send = self._cli.disable if action == "disable" else self._cli.silence
            failed = False
            verify: dict | None = None
            try:
                result = send(batch)
                failed = not _result_ok(result)
            except Exception as error:  # noqa: BLE001 - inspect the phone first
                logging.getLogger(LOGGER_NAME).warning(
                    "ads %s failed: %s", action, type(error).__name__
                )
                failed = True
            if not failed:
                try:
                    verify = self._verify()
                except Exception as error:  # noqa: BLE001 - unverified is not success
                    logging.getLogger(LOGGER_NAME).warning(
                        "ads verify failed: %s", type(error).__name__
                    )
                    failed = True
                else:
                    failed = not _checks_pass(verify)
            if failed:
                return replace(
                    self._ads_failure(
                        disable_packages,
                        batch,
                        action,
                        attempted_silence,
                        verify=verify,
                    ),
                    already_disabled=already_disabled,
                    already_silenced=already_silenced,
                )

            applied.extend(batch)
            last_verify = verify or {}
            self._emit(
                on_progress,
                ApplyProgress(index, total, batch, tuple(applied), "done", action),
            )

        return replace(
            self._ads_result(
                completed=True,
                attempted_silence=attempted_silence,
                failed_batch=None,
                failed_action=None,
                disabled=None,
                disable_packages=(),
                verify=last_verify or self._safe_verify(),
            ),
            already_disabled=already_disabled,
            already_silenced=already_silenced,
        )

    def _already_off(
        self, pairs: tuple[tuple[str, str], ...]
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Return (already disabled, already silenced) among ``pairs``.

        Disabled comes from ``list --state disabled``. Silenced means in the
        journal and not granted again (``recheck``), the same truth the run
        uses afterwards. When a read fails nothing is skipped: the CLI's own
        guards then decide, and the read-back after the run stays honest.
        """
        disable = [p for p, action in pairs if action == "disable"]
        silence = [p for p, action in pairs if action == "silence"]
        already_disabled: tuple[str, ...] = ()
        already_silenced: tuple[str, ...] = ()
        if disable:
            disabled = self._read_disabled()
            if disabled is not None:
                already_disabled = tuple(p for p in disable if p in disabled)
        if silence:
            try:
                journal = self._cli.report_json()
                if getattr(journal, "identified", False):
                    journaled = set(journal.silenced)
                    granted = set(self._cli.recheck().unsilenced)
                    already_silenced = tuple(
                        p for p in silence if p in journaled and p not in granted
                    )
            except Exception as error:  # noqa: BLE001 - unknown: skip nothing
                logging.getLogger(LOGGER_NAME).warning(
                    "ads pre-read of silenced apps failed: %s", type(error).__name__
                )
        return already_disabled, already_silenced

    def _ads_failure(
        self,
        disable_packages: tuple[str, ...],
        batch: Sequence[str],
        action: str,
        attempted_silence: Sequence[str],
        *,
        verify: dict | None = None,
    ) -> ApplyResult:
        disabled = self._read_disabled()
        checked = verify if verify is not None else self._safe_verify()
        result = self._ads_result(
            completed=False,
            attempted_silence=attempted_silence,
            failed_batch=tuple(batch),
            failed_action=action,
            disabled=disabled,
            disable_packages=disable_packages,
            verify=checked,
        )
        # A failed batch is confirmed clean only when the phone was read, no
        # selected package is still disabled or silenced, nothing is unknown,
        # and verify passed after the CLI rolled the batch back.
        clean = (
            verify is None
            and disabled is not None
            and not result.remaining_disabled
            and not result.silenced
            and not result.silence_unconfirmed
            and _checks_pass(checked)
        )
        if clean:
            return replace(result, rollback_verified=True)
        return result

    def _ads_result(
        self,
        *,
        completed: bool,
        attempted_silence: Sequence[str],
        failed_batch: tuple[str, ...] | None,
        failed_action: str | None,
        disabled: set[str] | None,
        disable_packages: tuple[str, ...],
        verify: dict,
    ) -> ApplyResult:
        failed_silence = failed_batch if failed_action == "silence" else ()
        silenced, regranted, unconfirmed = self._silence_truth(
            tuple(attempted_silence), failed_silence or ()
        )
        if completed:
            remaining: tuple[str, ...] = ()
            disabled_unknown = False
        else:
            remaining = (
                tuple(sorted(set(disable_packages) & disabled))
                if disabled is not None
                else ()
            )
            disabled_unknown = disabled is None and bool(disable_packages)
        return ApplyResult(
            completed=completed,
            failed_batch=failed_batch,
            remaining_disabled=remaining,
            rollback_verified=False,
            verify=verify,
            silenced=silenced,
            regranted=regranted,
            silence_unconfirmed=unconfirmed,
            disabled_unknown=disabled_unknown,
            failed_action=failed_action,
        )

    def _silence_truth(
        self, attempted: tuple[str, ...], failed_batch: tuple[str, ...]
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        """Return (silenced, re-granted, unconfirmed) for this run's packages.

        Reads the journal and ``recheck``; when either read fails the packages
        are reported as unconfirmed, never as silenced.
        """
        if not attempted:
            return (), (), ()
        try:
            journal = self._cli.report_json()
            if not getattr(journal, "identified", False):
                raise ValueError("the CLI could not identify this phone")
            journaled = set(journal.silenced)
            unsilenced = set(self._cli.recheck().unsilenced)
        except Exception as error:  # noqa: BLE001 - unknown is not "silenced"
            logging.getLogger(LOGGER_NAME).warning(
                "ads silence read-back failed: %s", type(error).__name__
            )
            return (), (), attempted
        silenced = tuple(
            p for p in attempted if p in journaled and p not in unsilenced
        )
        regranted = tuple(p for p in failed_batch if p not in silenced)
        return silenced, regranted, ()

    # ------------------------------------------------------------------- undo

    def preview_undo(self):
        """Run the non-destructive ``restore --dry-run`` step."""
        return self._cli.restore_dry_run()

    def undo(self) -> UndoResult:
        """Preview, then restore; a failed restore is reported, never retried."""
        dry_run = self._cli.restore_dry_run()
        if not _result_ok(dry_run):
            return UndoResult(
                restored=False,
                dry_run=str(getattr(dry_run, "stdout", "") or ""),
                fallback_backup=self._backup,
                dry_run_failed=True,
            )

        restored = self._cli.restore()
        if not _result_ok(restored):
            return UndoResult(
                restored=False,
                dry_run=str(getattr(dry_run, "stdout", "") or ""),
                fallback_backup=self._backup,
            )

        return UndoResult(
            restored=True,
            dry_run=str(getattr(dry_run, "stdout", "") or ""),
        )

    def restore_from_backup(self) -> UndoResult:
        """Explicit fallback: rebuild the phone from the session backup."""
        if self._backup is None:
            raise ValueError("no backup path is available for this session")
        result = self._cli.restore_from_backup(self._backup, yes=True)
        if not _result_ok(result):
            return UndoResult(
                restored=False,
                fallback_backup=self._backup,
                used_backup=True,
            )
        return UndoResult(restored=True, used_backup=True)

    # ---------------------------------------------------------------- helpers

    def _bench_snapshot(self, label: str) -> dict:
        """Take one local snapshot and validate the shape the UI relies on."""
        snapshot = self._cli.bench_snapshot(label)
        if not isinstance(snapshot, dict):
            raise TypeError("bench snapshot must be a dict")
        path = snapshot.get("path")
        if not isinstance(path, str) or not path.strip():
            raise ValueError("bench snapshot path must be a non-empty string")
        if not isinstance(snapshot.get("data"), dict):
            raise TypeError("bench snapshot data must be a dict")
        return snapshot

    def _measure_after(
        self, bench_before: dict | None
    ) -> tuple[dict | None, tuple[dict, ...], str | None]:
        """Take the after snapshot, then compare it when a before exists.

        Every failure is returned as a stage code. The caller keeps the package
        result intact and only records ``bench_error``.
        """
        try:
            bench_after = self._bench_snapshot("after")
        except Exception as error:  # noqa: BLE001 - a measurement is not a write
            logging.getLogger(LOGGER_NAME).warning(
                "apply bench after failed: %s", type(error).__name__
            )
            return None, (), "after"

        if bench_before is None:
            return bench_after, (), None

        try:
            comparison = self._cli.bench_compare(
                bench_before["path"], bench_after["path"]
            )
            if not isinstance(comparison, dict):
                raise TypeError("bench comparison must be a dict")
            rows = comparison.get("rows")
            if not isinstance(rows, list):
                raise TypeError("bench comparison rows must be a list")
            if not all(isinstance(row, dict) for row in rows):
                raise TypeError("bench comparison rows must be dicts")
        except Exception as error:  # noqa: BLE001 - a measurement is not a write
            logging.getLogger(LOGGER_NAME).warning(
                "apply bench compare failed: %s", type(error).__name__
            )
            return bench_after, (), "compare"

        return bench_after, tuple(rows), None

    def _configure_ads(
        self, provider: str | None
    ) -> tuple[str | None, dict | None, str | None]:
        """Set the private DNS and confirm it without touching the packages.

        The packages have already been disabled and verified at this point.
        Every failure is reported as an ads outcome only; it never turns a
        package success into a failed apply and never triggers a restore.
        """
        if provider is None:
            return None, None, None

        try:
            configured = self._cli.dns_set(provider)
        except Exception as error:  # noqa: BLE001 - packages stay disabled
            logging.getLogger(LOGGER_NAME).warning(
                "ads dns set failed: %s", type(error).__name__
            )
            return provider, None, "set"
        if not _result_ok(configured):
            return provider, None, "set"

        try:
            check = self._cli.dns_check()
        except Exception as error:  # noqa: BLE001 - ads are not package state
            logging.getLogger(LOGGER_NAME).warning(
                "ads dns check failed: %s", type(error).__name__
            )
            return provider, None, "check"
        if not isinstance(check, dict):
            return provider, None, "check"
        if check.get("online") is False:
            return provider, check, "offline"
        if check.get("ad_blocked") is not True:
            return provider, check, "unconfirmed"
        return provider, check, None

    def _verify(self) -> dict:
        payload = self._cli.verify()
        if not isinstance(payload, dict):
            raise TypeError("verify must return a dict")
        checks = payload.get("checks")
        if not isinstance(checks, list) or not checks:
            raise ValueError("verify returned no checks")
        return payload

    def _safe_verify(self) -> dict:
        try:
            return self._verify()
        except Exception:  # noqa: BLE001 - failure copy must stay honest
            return {}

    def _read_disabled(self) -> set[str] | None:
        try:
            return set(self._cli.list_disabled())
        except Exception:  # noqa: BLE001 - unknown is not "nothing disabled"
            return None

    def _remaining(self, selected: tuple[str, ...]) -> tuple[str, ...]:
        disabled = self._read_disabled()
        if disabled is None:
            return ()
        return tuple(sorted(set(selected) & disabled))

    def _failure_result(
        self,
        selected: tuple[str, ...],
        batch: Sequence[str],
        *,
        attempted: bool,
    ) -> ApplyResult:
        disabled = self._read_disabled()
        remaining = (
            tuple(sorted(set(selected) & disabled)) if disabled is not None else ()
        )
        verify = self._safe_verify()
        rollback_verified = (
            attempted
            and disabled is not None
            and not remaining
            and _checks_pass(verify)
        )
        return ApplyResult(
            completed=False,
            failed_batch=tuple(batch),
            remaining_disabled=remaining,
            rollback_verified=rollback_verified,
            verify=verify,
        )

    def _partial_result(
        self,
        selected: tuple[str, ...],
        last_verify: dict,
        *,
        failed_batch: tuple[str, ...] | None,
    ) -> ApplyResult:
        verify = last_verify or self._safe_verify()
        return ApplyResult(
            completed=False,
            failed_batch=failed_batch,
            remaining_disabled=self._remaining(selected),
            rollback_verified=False,
            verify=verify,
        )

    @staticmethod
    def _emit(
        callback: Callable[[ApplyProgress], None] | None,
        progress: ApplyProgress,
    ) -> None:
        if callback is None:
            return
        try:
            callback(progress)
        except Exception:  # noqa: BLE001 - progress must never abort a write
            logging.getLogger(LOGGER_NAME).warning(
                "apply progress callback failed: %s", "callback error"
            )


# Restart statuses after which the phone cannot be read (or is another
# phone): the round reports its state as unknown instead of waiting on adb.
UNREACHABLE_RESTART: tuple[str, ...] = (
    "timeout",
    "offline",
    "wifi_dropped",
    "unauthorized",
    "different_phone",
    "disconnected",
)

# Restart statuses that only lost the connection (Wi-Fi rarely comes back by
# itself; the phone took longer than the wait) or found the phone still
# locked or dropped off USB (``disconnected``). Once the same phone is attached
# again (and, for ``locked`` and ``disconnected``, answers unlocked), the restart counts as done and the round goes on.
RESUMABLE_RESTART: tuple[str, ...] = (
    "wifi_dropped",
    "timeout",
    "locked",
    "disconnected",
)


def phone_unlocked(verify: dict) -> bool:
    """Read-only verify says the phone is open: no FAIL, and SMS (if listed) PASS.

    The SMS app cannot be read until the first unlock, so it is the check that
    tells a locked phone apart; other WARNs do not keep the round stopped.
    """
    checks = verify.get("checks") if isinstance(verify, dict) else None
    if not isinstance(checks, list) or not checks:
        return False
    for check in checks:
        if not isinstance(check, dict):
            return False
        status = str(check.get("status", "")).strip().upper()
        if status == "FAIL":
            return False
        if str(check.get("check", "")).strip() == "SMS" and status != "PASS":
            return False
    return True


class CommonRound:
    """One round of the common path: first batch, test restart, the rest.

    :meth:`first` reads the disabled list once (apps already off are never
    sent nor counted), sends the first batch of at most five, verifies it and
    restarts the phone with ``reboot --wait``. Only an ``ok`` restart lets
    :meth:`rest` run, once, after the person said everything works. The rest
    ends with one final restart (when there was a rest to send); its status
    decides the outcome the same way. Every result carries ``disabled_now``,
    read back from the phone, unless the restart left it unreachable.

    The two calls run on worker threads one after the other, never at once.
    """

    def __init__(self, controller: ApplyController, selected: Sequence[str]) -> None:
        self._controller = controller
        self.selected = _selection(selected)
        self.already_disabled: tuple[str, ...] = ()
        self.batches: list[tuple[str, ...]] = [
            tuple(batch)
            for batch in split_batches(self.selected, controller.batch_size)
        ]
        self.applied: list[str] = []
        self._stage = "new"  # new -> checking -> finished
        # "test" or "final": the restart that lost the phone, when resumable.
        self._lost_at: str | None = None
        self._lost_status = ""
        self._lost_message = ""

    @property
    def total_batches(self) -> int:
        return len(self.batches)

    @property
    def can_continue(self) -> bool:
        """The test restart was ok and the rest has not run yet."""
        return self._stage == "checking"

    @property
    def can_resume(self) -> bool:
        """A restart lost the connection (``wifi_dropped``/``timeout``)."""
        return self._lost_at is not None

    def resume(self, unlocked: bool | None = None) -> ApplyResult:
        """The same phone is attached again after a restart that lost it.

        The caller has confirmed it is the round's phone. The restart counts
        as done: after the test restart the round waits for the restart check
        again (as on ``ok``); after the final restart the round is complete.
        The phone is read back either way. After ``locked`` or ``disconnected``, ``unlocked`` is
        the CLI's own signal from the same-phone probe: only ``True`` goes on;
        ``None`` (older CLI, old Android) falls back to a read-only verify.
        """
        lost = self._lost_at
        if lost is None:
            raise RuntimeError("no restart of this round lost the phone")
        if self._lost_status in ("locked", "disconnected"):
            # Read-only: the phone must answer unlocked before the round goes on.
            verify: dict = {}
            if unlocked is None:
                verify = self._controller._safe_verify()
            if not (unlocked if unlocked is not None else phone_unlocked(verify)):
                return replace(
                    self._result(
                        completed=False,
                        verify=verify,
                        restart_status=self._lost_status,
                        restart_message=self._lost_message,
                    ),
                    final_restart=lost == "final",
                )
        self._lost_at = None
        if lost == "test":
            self._stage = "checking"
            return replace(
                self._result(completed=False, restart_status="ok"),
                awaiting_restart_check=True,
            )
        return replace(
            self._result(completed=True, restart_status="ok"),
            final_restart=True,
        )

    def first(
        self, on_progress: Callable[[ApplyProgress], None] | None = None
    ) -> ApplyResult:
        if self._stage != "new":
            raise RuntimeError("the first batch of this round already ran")
        self._stage = "finished"
        controller = self._controller
        disabled = controller._read_disabled()
        if disabled is not None:
            self.already_disabled = tuple(
                p for p in self.selected if p in disabled
            )
        todo = [p for p in self.selected if p not in self.already_disabled]
        self.batches = [
            tuple(batch) for batch in split_batches(todo, controller.batch_size)
        ]
        if not self.batches:
            return self._result(completed=True)

        failed = self._run_batch(0, on_progress)
        if failed is not None:
            return failed

        status, message = self._restart(0, on_progress)
        if status != "ok":
            # Not back, not authorized, Wi-Fi gone or another phone: stop the
            # round; no further batch may run unless :meth:`resume` is called
            # for the same phone after a lost connection.
            if status in RESUMABLE_RESTART:
                self._lost_at = "test"
                self._lost_status, self._lost_message = status, message
            return self._result(
                completed=False, restart_status=status, restart_message=message
            )
        self._stage = "checking"
        return replace(
            self._result(
                completed=False, restart_status="ok", restart_message=message
            ),
            awaiting_restart_check=True,
        )

    def rest(
        self,
        on_progress: Callable[[ApplyProgress], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> ApplyResult:
        if self._stage != "checking":
            raise RuntimeError("the rest runs only after an ok test restart")
        self._stage = "finished"
        for index in range(1, self.total_batches):
            if should_stop is not None and should_stop():
                ApplyController._emit(
                    on_progress,
                    ApplyProgress(
                        index + 1,
                        self.total_batches,
                        self.batches[index],
                        tuple(self.applied),
                        "stopped",
                    ),
                )
                return self._result(completed=False, restart_status="ok")
            failed = self._run_batch(index, on_progress)
            if failed is not None:
                return replace(failed, restart_status="ok")
        if self.total_batches < 2:
            # Nothing was sent after the test restart: it was the last one.
            return self._result(completed=True, restart_status="ok")
        # One final restart, so the later batches are tested across a reboot
        # too. A non-ok status is the same stop as after the first batch.
        status, message = self._restart(self.total_batches - 1, on_progress)
        if status != "ok":
            if status in RESUMABLE_RESTART:
                self._lost_at = "final"
                self._lost_status, self._lost_message = status, message
            return replace(
                self._result(
                    completed=False, restart_status=status, restart_message=message
                ),
                final_restart=True,
            )
        return replace(
            self._result(
                completed=True, restart_status="ok", restart_message=message
            ),
            final_restart=True,
        )

    def _restart(
        self,
        index: int,
        on_progress: Callable[[ApplyProgress], None] | None,
    ) -> tuple[str, str]:
        """Restart once with ``reboot --wait``; ``(status, message)``."""
        ApplyController._emit(
            on_progress,
            ApplyProgress(
                index + 1,
                self.total_batches,
                self.batches[index],
                tuple(self.applied),
                "restarting",
            ),
        )
        try:
            reboot = self._controller._cli.reboot_wait()
            status = str(getattr(reboot, "status", "") or "unknown")
            message = str(getattr(reboot, "message", "") or "")
        except Exception as error:  # noqa: BLE001 - not confirmed is a stop
            logging.getLogger(LOGGER_NAME).warning(
                "common restart failed: %s", type(error).__name__
            )
            status, message = "unknown", ""
        return status, message

    def _run_batch(
        self,
        index: int,
        on_progress: Callable[[ApplyProgress], None] | None,
    ) -> ApplyResult | None:
        """Send and verify one batch; a failure result, or ``None`` when ok."""
        controller = self._controller
        batch = self.batches[index]
        total = self.total_batches
        ApplyController._emit(
            on_progress,
            ApplyProgress(index + 1, total, batch, tuple(self.applied), "started"),
        )
        verify: dict | None = None
        try:
            failed = not _result_ok(controller._cli.disable(batch))
        except Exception as error:  # noqa: BLE001 - inspect the phone first
            logging.getLogger(LOGGER_NAME).warning(
                "common disable failed: %s", type(error).__name__
            )
            failed = True
        if not failed:
            try:
                verify = controller._verify()
            except Exception as error:  # noqa: BLE001 - unverified is not success
                logging.getLogger(LOGGER_NAME).warning(
                    "common verify failed: %s", type(error).__name__
                )
                failed = True
            else:
                failed = not _checks_pass(verify)
        if failed:
            result = self._result(completed=False, failed_batch=batch, verify=verify)
            # Clean only when the CLI refused (and rolled back), the phone was
            # read, nothing of this round is still off and verify passes.
            clean = (
                verify is None
                and not result.disabled_unknown
                and not result.remaining_disabled
                and _checks_pass(result.verify)
            )
            return replace(result, rollback_verified=clean)
        self.applied.extend(batch)
        ApplyController._emit(
            on_progress,
            ApplyProgress(index + 1, total, batch, tuple(self.applied), "done"),
        )
        return None

    def _result(
        self,
        *,
        completed: bool,
        failed_batch: tuple[str, ...] | None = None,
        verify: dict | None = None,
        restart_status: str | None = None,
        restart_message: str = "",
    ) -> ApplyResult:
        """Read the phone back: only what it reports off now is counted.

        After a restart that left the phone unreachable, or brought back
        another phone, nothing is read (it would only wait on timeouts, or
        read the wrong phone): the state is reported as unknown.
        """
        controller = self._controller
        if restart_status in UNREACHABLE_RESTART:
            disabled: set[str] | None = None
            checked: dict = verify or {}
        else:
            disabled = controller._read_disabled()
            checked = verify if verify is not None else controller._safe_verify()
        already = set(self.already_disabled)
        if disabled is None:
            now: tuple[str, ...] = ()
        else:
            now = tuple(p for p in self.selected if p in disabled and p not in already)
        return ApplyResult(
            completed=completed,
            failed_batch=failed_batch,
            remaining_disabled=() if completed else now,
            disabled_unknown=disabled is None,
            already_disabled=self.already_disabled,
            rollback_verified=False,
            verify=checked,
            restart_status=restart_status,
            restart_message=restart_message,
            disabled_now=now,
        )

__all__ = [
    "ApplyController",
    "ApplyProgress",
    "ApplyResult",
    "ApplySummary",
    "CommonRound",
    "RESUMABLE_RESTART",
    "phone_unlocked",
    "UndoResult",
    "ads_batches",
]
