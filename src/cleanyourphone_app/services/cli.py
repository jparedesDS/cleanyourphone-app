"""Typed client for the frozen CleanYourPhone CLI sidecar.

The CLI is the only path that writes to the phone. This module only starts the
sidecar and reads its machine-readable output; it never talks to ADB directly.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Literal, TypeVar

from cleanyourphone_app.domain.models import (
    AdsData,
    BisectState,
    CommonData,
    ConnectEvent,
    ImportPlan,
    PlanData,
    ProbeData,
    RebootResult,
    RecheckData,
    ReportJournal,
)

_T = TypeVar("_T")
_STDERR_TAIL = 500
# The app is a windowed executable, so a console-subsystem sidecar would spawn
# a fresh console window for every call without this flag.
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

# Streaming calls (`connect`) poll `cancel` this often while the sidecar is quiet.
_POLL_SECONDS = 0.05
# After the process exits, how long to wait for its stdout to close.
_PIPE_GRACE = 2.0
_REAP_SECONDS = 5.0
_JOIN_SECONDS = 2.0
_READ_CHUNK = 4096
_STDERR_KEEP = 4 * _STDERR_TAIL
_END = object()
# `connect` exits 0 connected, 2 needs the person, 130 interrupted; nothing else is expected.
_CONNECT_EXIT_CODES = (0, 2, 130)


BISECT_TIMEOUT = 300


@dataclass(frozen=True)
class CliResult:
    """The completed process result of one sidecar invocation."""

    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


class CliError(RuntimeError):
    """The sidecar could not be started or did not finish."""


class CliProtocolError(CliError):
    """The sidecar returned an unexpected exit code or JSON shape."""


class CliRefused(CliProtocolError):
    """The sidecar refused a step (exit 2) and said why in plain words.

    ``detail`` is the CLI's own ``error:`` message without the prefix, ready
    to show; it is empty when the CLI printed none.
    """

    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail


def _refusal_detail(stderr: str) -> str:
    """The CLI's ``error:`` lines, or its last line when it printed none."""
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    errors = [line[len("error:"):].strip() for line in lines if line.startswith("error:")]
    if errors:
        return " ".join(errors)
    return lines[-1] if lines else ""


def _tail(text: str, limit: int = _STDERR_TAIL) -> str:
    text = text.strip()
    if not text:
        return "(empty)"
    if len(text) <= limit:
        return text
    return "..." + text[-limit:]


def _command_text(args: Sequence[str]) -> str:
    return " ".join(args) if args else "(no arguments)"


def _message(args: Sequence[str], reason: str, stderr: str) -> str:
    return f"`{_command_text(args)}` {reason}; stderr: {_tail(stderr)}"


def _verify_payload(payload: Any) -> dict[str, Any]:
    """Normalize the CLI verify JSON to the dict promised by ``verify``.

    The v0.2.2 sidecar prints a JSON array of ``{check, status, detail}``
    objects. The app interface is a dict, so the array is exposed under
    ``checks`` and every check is validated before it reaches the UI.
    """
    if isinstance(payload, Mapping):
        checks = payload.get("checks")
        if checks is None:
            raise ValueError("verify object must contain a 'checks' list")
    else:
        checks = payload
    if not isinstance(checks, list):
        raise ValueError("verify checks must be a list")
    if not checks:
        raise ValueError("verify returned no checks")

    normalized: list[dict[str, str]] = []
    for index, check in enumerate(checks):
        if not isinstance(check, Mapping):
            raise ValueError(f"verify check {index} must be a JSON object")
        row: dict[str, str] = {}
        for key in ("check", "status", "detail"):
            value = check.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(
                    f"verify check {index} field {key!r} must be a non-empty string"
                )
            row[key] = value
        normalized.append(row)
    return {"checks": normalized}


def _disabled_packages(payload: Any) -> set[str]:
    if not isinstance(payload, list):
        raise ValueError("list payload must be a list")
    packages: set[str] = set()
    for index, row in enumerate(payload):
        if not isinstance(row, Mapping):
            raise ValueError(f"list row {index} must be a JSON object")
        package = row.get("package")
        if not isinstance(package, str) or not package.strip():
            raise ValueError(f"list row {index} package must be a non-empty string")
        packages.add(package)
    return packages


_DNS_CHECK_TEXT_FIELDS = (
    "ad_domain",
    "ad_ip",
    "ad_state",
    "control_domain",
    "control_ip",
    "control_state",
)
_BENCH_REQUIRED_KEYS = (
    "timestamp",
    "model",
    "android",
    "build",
    "ram_available_mb",
    "packages_enabled",
)


def _mapping(payload: Any, subject: str) -> Mapping[str, Any]:
    if not isinstance(payload, Mapping):
        raise ValueError(f"{subject} must be a JSON object")
    return payload


def _text(payload: Mapping[str, Any], key: str, subject: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        raise ValueError(f"{subject} field {key!r} must be a string")
    return value


def _non_empty_text(payload: Mapping[str, Any], key: str, subject: str) -> str:
    value = _text(payload, key, subject)
    if not value.strip():
        raise ValueError(f"{subject} field {key!r} must be a non-empty string")
    return value


def _path_argument(name: str, value: str | os.PathLike[str]) -> str:
    try:
        path = os.fspath(value)
    except TypeError as exc:
        raise ValueError(f"{name} must be a filesystem path") from exc
    if not isinstance(path, str) or not path.strip():
        raise ValueError(f"{name} must be a non-empty path")
    return path


def _package_id(package: Any) -> str:
    if not isinstance(package, str) or not package.strip():
        raise ValueError("package ids must be non-empty strings")
    return package


def _batch(name: str, packages: Sequence[str]) -> tuple[str, ...]:
    batch = tuple(packages)
    if not batch:
        raise ValueError(f"{name} needs at least one package")
    if len(batch) > 5:
        raise ValueError(f"{name} accepts at most five packages per call")
    for package in batch:
        _package_id(package)
    return batch


def _dns_providers_payload(payload: Any) -> dict[str, dict[str, str]]:
    providers = _mapping(payload, "dns providers payload")
    if not providers:
        raise ValueError("dns providers returned no presets")

    normalized: dict[str, dict[str, str]] = {}
    for name, item in providers.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError("dns providers preset names must be non-empty strings")
        subject = f"dns providers preset {name!r}"
        preset = _mapping(item, subject)
        normalized[name] = {
            "host": _non_empty_text(preset, "host", subject),
            "description": _non_empty_text(preset, "description", subject),
        }
    return normalized


def _dns_status_payload(payload: Any) -> dict[str, str]:
    status = _mapping(payload, "dns status payload")
    return {
        "mode": _non_empty_text(status, "mode", "dns status"),
        "specifier": _text(status, "specifier", "dns status"),
    }


def _dns_check_payload(payload: Any) -> dict[str, Any]:
    check = _mapping(payload, "dns check payload")
    normalized: dict[str, Any] = {}
    for key in _DNS_CHECK_TEXT_FIELDS:
        normalized[key] = _text(check, key, "dns check")
    for key in ("ad_domain", "control_domain"):
        if not normalized[key].strip():
            raise ValueError(f"dns check field {key!r} must be a non-empty string")

    if "ad_blocked" not in check:
        raise ValueError("dns check field 'ad_blocked' is missing")
    blocked = check["ad_blocked"]
    if blocked is not None and not isinstance(blocked, bool):
        raise ValueError("dns check field 'ad_blocked' must be true, false or null")
    online = check.get("online")
    if not isinstance(online, bool):
        raise ValueError("dns check field 'online' must be true or false")

    normalized["ad_blocked"] = blocked
    normalized["online"] = online
    return normalized


def _bench_snapshot_payload(payload: Any) -> dict[str, Any]:
    snapshot = _mapping(payload, "bench snapshot payload")
    path = _non_empty_text(snapshot, "path", "bench snapshot")
    data = _mapping(snapshot.get("data"), "bench snapshot data")

    missing = [key for key in _BENCH_REQUIRED_KEYS if key not in data]
    if missing:
        raise ValueError(f"bench snapshot data is missing: {', '.join(missing)}")
    for key in ("timestamp", "model", "android", "build"):
        _text(data, key, "bench snapshot data")
    for key in ("ram_available_mb", "packages_enabled"):
        value = data.get(key)
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, (int, float))
        ):
            raise ValueError(
                f"bench snapshot data field {key!r} must be a number or null"
            )
    return {"path": path, "data": dict(data)}


def _bench_compare_payload(payload: Any) -> dict[str, Any]:
    comparison = _mapping(payload, "bench compare payload")
    path = _non_empty_text(comparison, "path", "bench compare")
    rows = comparison.get("rows")
    if not isinstance(rows, list):
        raise ValueError("bench compare field 'rows' must be a list")

    normalized: list[dict[str, Any]] = []
    for index, item in enumerate(rows):
        subject = f"bench compare row {index}"
        row = _mapping(item, subject)
        result: dict[str, Any] = {
            "metric": _non_empty_text(row, "metric", subject),
            "label": _non_empty_text(row, "label", subject),
        }
        for key in ("before", "after", "delta"):
            value = row.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{subject} field {key!r} must be a number")
            result[key] = value
        pct = row.get("pct")
        if pct is not None and (
            isinstance(pct, bool) or not isinstance(pct, (int, float))
        ):
            raise ValueError(f"{subject} field 'pct' must be a number or null")
        result["pct"] = pct
        normalized.append(result)
    return {"path": path, "rows": normalized}


def _bench_list_payload(payload: Any) -> list[str]:
    if not isinstance(payload, list):
        raise ValueError("bench list payload must be a list")
    paths: list[str] = []
    for index, path in enumerate(payload):
        if not isinstance(path, str) or not path.strip():
            raise ValueError(f"bench list entry {index} must be a non-empty string")
        paths.append(path)
    return paths


@dataclass(frozen=True)
class _StreamEnd:
    """How one streamed sidecar run ended."""

    returncode: int
    stderr: str
    cancelled: bool = False


class _StderrTail:
    """Drains a pipe to its end, keeping only the last few kilobytes.

    A sidecar that writes more than the OS pipe buffer to stderr would block
    forever if nobody read it, so this runs on its own thread for the whole
    life of the process.
    """

    def __init__(self) -> None:
        self._text = ""

    @property
    def text(self) -> str:
        return self._text

    def pump(self, stream: IO[str]) -> None:
        try:
            for chunk in iter(lambda: stream.readline(_READ_CHUNK), ""):
                self._text = (self._text + chunk)[-_STDERR_KEEP:]
        except (OSError, ValueError):  # the pipe was closed under us
            pass


def _pump_lines(stream: IO[str], lines: queue.Queue) -> None:
    """Move stdout lines onto a queue so the caller can keep checking `cancel`."""
    try:
        for line in stream:
            lines.put(line)
    except (OSError, ValueError):  # the pipe was closed under us
        pass
    finally:
        lines.put(_END)


def _kill(process: subprocess.Popen) -> None:
    """Stop the sidecar for good: kill, then wait so it is reaped."""
    try:
        process.kill()
    except OSError:  # already gone
        pass
    try:
        process.wait(timeout=_REAP_SECONDS)
    except subprocess.TimeoutExpired:
        pass


def _drain(
    process: subprocess.Popen,
    lines: queue.Queue,
    on_line: Callable[[str], None],
    cancel: threading.Event,
    deadline: float,
) -> str:
    """Deliver stdout lines until the process ends: ``exited``, ``cancelled`` or ``timeout``."""
    eof = False
    exited_at: float | None = None
    while True:
        if cancel.is_set():
            return "cancelled"
        now = time.monotonic()
        if now >= deadline:
            return "timeout"
        if eof:
            if process.poll() is not None:
                return "exited"
            cancel.wait(_POLL_SECONDS)
            continue
        try:
            line = lines.get(timeout=_POLL_SECONDS)
        except queue.Empty:
            line = None
        if line is _END:
            eof = True
        elif line is not None:
            on_line(line.rstrip("\r\n"))
            continue
        if process.poll() is not None:
            # Exited, but stdout is still open: something it started holds the
            # pipe. Give the last lines a moment, then stop waiting for it.
            if exited_at is None:
                exited_at = now
            elif now - exited_at >= _PIPE_GRACE:
                return "exited"


def _connect_event(line: str, number: int, args: Sequence[str]) -> ConnectEvent:
    """Parse one `connect` line. Errors name the line number, never its content:
    the `qr` line carries the pairing password."""
    problem = ""
    event: ConnectEvent | None = None
    try:
        event = ConnectEvent.from_dict(json.loads(line))
    except json.JSONDecodeError:
        problem = "it is not valid JSON"
    except RecursionError:
        problem = "it is nested too deeply"
    except (TypeError, ValueError, KeyError, IndexError) as exc:
        problem = str(exc)
    # Raised outside the handlers so the error carries no traceback context
    # (a JSONDecodeError keeps the whole line in `.doc`).
    if event is None:
        raise CliProtocolError(
            f"`{_command_text(args)}` sent an invalid event on line {number}: {problem}"
        )
    return event


class CliClient:
    """Starts the CLI with a fixed, app-owned environment.

    Callers supply ``ADB`` and ``CLEANYOURPHONE_PROFILES`` through ``env``. The
    backup and state directories are always pinned under the user's home so a
    frozen sidecar can never write inside its install directory.
    """

    def __init__(
        self,
        command: Sequence[str],
        env: Mapping[str, str] | None = None,
    ) -> None:
        if isinstance(command, str) or not command:
            raise ValueError("command must be a non-empty sequence of strings")
        self._command = tuple(str(part) for part in command)
        self._serial: str | None = None

        merged = dict(os.environ)
        if env is not None:
            merged.update({str(key): str(value) for key, value in env.items()})

        home = Path.home() / ".cleanyourphone"
        merged["CLEANYOURPHONE_BACKUP"] = str(home / "backup")
        merged["CLEANYOURPHONE_STATE"] = str(home)
        merged["PYTHONIOENCODING"] = "utf-8"
        self._env = merged

    @property
    def serial(self) -> str | None:
        """The device serial prepended to every sidecar command."""
        return self._serial

    def set_serial(self, serial: str | None) -> None:
        """Pin the exact ADB serial for this session.

        Wireless debugging can list the same phone twice (IP:port and mDNS);
        the CLI must receive the serial the user chose instead of guessing.
        """
        if serial is None:
            self._serial = None
            return
        if not isinstance(serial, str):
            raise TypeError("serial must be a string or None")
        value = serial.strip()
        if not value:
            raise ValueError("serial must not be empty")
        if any(character.isspace() for character in value):
            raise ValueError("serial must not contain whitespace")
        self._serial = value

    def set_adb_path(self, path: str | os.PathLike[str] | None) -> None:
        """Point the next sidecar call at a verified ADB binary.

        The app verifies the binary before calling this; passing ``None`` clears
        the override and falls back to the environment the client was built
        with.
        """
        if path is None:
            self._env.pop("ADB", None)
            return
        value = os.fspath(path)
        if not isinstance(value, str) or not value.strip():
            raise ValueError("ADB path must be a non-empty string")
        self._env["ADB"] = value

    def run(self, args: Sequence[str], timeout: int = 120) -> CliResult:
        """Run one sidecar command and capture its text output.

        A non-zero exit code is returned to the caller, not raised: write
        commands such as ``disable`` fail in ways the UI has to inspect.
        """
        argv = self._argv(args)
        try:
            completed = subprocess.run(
                [*self._command, *argv],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=self._env,
                timeout=timeout,
                check=False,
                creationflags=_NO_WINDOW,
            )
        except subprocess.TimeoutExpired as exc:
            raise CliError(
                f"`{_command_text(argv)}` timed out after {timeout} seconds"
            ) from exc
        except OSError as exc:
            raise CliError(f"could not run `{_command_text(argv)}`: {exc}") from exc

        return CliResult(
            args=argv,
            returncode=completed.returncode,
            stdout=completed.stdout or "",
            stderr=completed.stderr or "",
        )

    def _argv(self, args: Sequence[str]) -> tuple[str, ...]:
        """The exact argv for one call: the pinned serial goes first."""
        argv = tuple(str(arg) for arg in args)
        if self._serial is not None and argv[:1] != ("--version",):
            argv = ("--serial", self._serial, *argv)
        return argv

    def _run_stream(
        self,
        argv: tuple[str, ...],
        on_line: Callable[[str], None],
        cancel: threading.Event,
        timeout: float,
        label: Sequence[str] | None = None,
    ) -> _StreamEnd:
        # `label` is the unprefixed command shown in errors (no `--serial ...`).
        if cancel.is_set():
            return _StreamEnd(returncode=-1, stderr="", cancelled=True)
        try:
            process = subprocess.Popen(
                [*self._command, *argv],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=self._env,
                creationflags=_NO_WINDOW,
            )
        except OSError as exc:
            raise CliError(f"could not run `{_command_text(argv)}`: {exc}") from exc

        lines: queue.Queue = queue.Queue()
        tail = _StderrTail()
        readers = (
            threading.Thread(
                target=_pump_lines, args=(process.stdout, lines), daemon=True
            ),
            threading.Thread(target=tail.pump, args=(process.stderr,), daemon=True),
        )
        for reader in readers:
            reader.start()

        state = "failed"
        try:
            state = _drain(process, lines, on_line, cancel, time.monotonic() + timeout)
        finally:
            # Anything but a clean exit (cancel, timeout, an error raised by
            # `on_line`, Ctrl+C) must not leave the sidecar running.
            if state != "exited":
                _kill(process)
            join_until = time.monotonic() + _JOIN_SECONDS
            for reader in readers:
                reader.join(timeout=max(0.0, join_until - time.monotonic()))
            # Closing a pipe a thread is still blocked on can deadlock; only
            # close the ones whose reader finished.
            for pipe, reader in ((process.stdout, readers[0]), (process.stderr, readers[1])):
                if pipe is not None and not reader.is_alive():
                    pipe.close()

        if state == "cancelled":
            return _StreamEnd(returncode=-1, stderr=tail.text, cancelled=True)
        if state == "timeout":
            raise CliError(
                f"`{_command_text(argv if label is None else label)}` timed out after {timeout:g} seconds; "
                f"stderr: {_tail(tail.text)}"
            )
        return _StreamEnd(returncode=process.returncode, stderr=tail.text)

    def stream(
        self,
        args: Sequence[str],
        on_line: Callable[[str], None],
        cancel: threading.Event,
        timeout: float,
    ) -> int:
        """Run one sidecar command and hand each stdout line to ``on_line``.

        Blocks until the process ends, so run it on a worker thread; ``on_line``
        is called on the calling thread, line by line, as the lines arrive.
        Setting ``cancel`` (from any thread) kills the sidecar and returns
        ``-1``. Exceeding ``timeout`` seconds kills it and raises ``CliError``.
        Otherwise the process exit code is returned, never raised.
        """
        argv = self._argv(args)
        return self._run_stream(argv, on_line, cancel, timeout).returncode

    def connect(
        self,
        method: Literal["qr", "usb"],
        on_event: Callable[[ConnectEvent], None],
        cancel: threading.Event,
        timeout: float = 135,
    ) -> int:
        """Pair or diagnose a phone, delivering each ``ConnectEvent`` as it happens.

        Runs ``--json connect --<method> --no-browser --timeout 90``. The CLI's
        own deadline is 90 s but a pairing that lands at the deadline gets a
        15 s grace to connect plus up to one 1.5 s poll, about 120 s in all, so
        the default ``timeout`` of 135 s is the app's backstop, not the limit.

        Returns the CLI exit code (``0`` connected, ``2`` needs the person,
        ``130`` interrupted) or ``-1`` when ``cancel`` was set. Any other exit
        code, a malformed line or a timeout raises ``CliError``. The pairing
        password in the ``qr`` line is never kept, logged or put in an error.
        """
        if method not in ("qr", "usb"):
            raise ValueError("method must be 'qr' or 'usb'")
        args = ("--json", "connect", f"--{method}", "--no-browser", "--timeout", "90")
        line_number = 0

        def on_line(line: str) -> None:
            nonlocal line_number
            line_number += 1
            if line.strip():
                on_event(_connect_event(line, line_number, args))

        end = self._run_stream(self._argv(args), on_line, cancel, timeout, args)
        if end.cancelled or end.returncode in _CONNECT_EXIT_CODES:
            return end.returncode
        raise CliProtocolError(
            _message(args, f"exited with {end.returncode}", end.stderr)
        )

    def _read_json(
        self,
        args: Sequence[str],
        parser: Callable[[Any], _T],
        timeout: int = 120,
        *,
        accepted_returncodes: tuple[int, ...] = (0,),
    ) -> _T:
        result = self.run(args, timeout=timeout)
        if result.returncode not in accepted_returncodes:
            raise CliProtocolError(
                _message(args, f"exited with {result.returncode}", result.stderr)
            )
        return self._parse_json(args, result, parser)

    @staticmethod
    def _parse_json(
        args: Sequence[str], result: CliResult, parser: Callable[[Any], _T]
    ) -> _T:
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise CliProtocolError(
                _message(
                    args,
                    f"returned invalid JSON: {exc.msg} "
                    f"at line {exc.lineno} column {exc.colno}",
                    result.stderr,
                )
            ) from exc
        try:
            return parser(payload)
        except (TypeError, ValueError, KeyError, IndexError) as exc:
            raise CliProtocolError(
                _message(args, f"returned an invalid payload: {exc}", result.stderr)
            ) from exc

    def probe(self) -> ProbeData:
        return self._read_json(("--json", "probe"), ProbeData.from_dict)

    def plan(self, profile_id: str) -> PlanData:
        if not isinstance(profile_id, str) or not profile_id.strip():
            raise ValueError("profile_id must be a non-empty string")
        return self._read_json(
            ("--json", "plan", "--profile", profile_id),
            PlanData.from_dict,
        )

    def verify(self) -> dict:
        # `verify` exits 1 when a check fails. The JSON payload is still valid
        # and is exactly what the failure path in the UI needs to display.
        return self._read_json(
            ("--json", "verify"),
            _verify_payload,
            accepted_returncodes=(0, 1),
        )

    def list_disabled(self) -> set[str]:
        return self._read_json(
            ("--json", "list", "--state", "disabled"),
            _disabled_packages,
        )

    def dns_providers(self) -> dict[str, dict[str, str]]:
        """Return the CLI's ad-blocking presets: ``{name: {host, description}}``."""
        return self._read_json(
            ("--json", "dns", "providers"),
            _dns_providers_payload,
        )

    def dns_status(self) -> dict[str, str]:
        """Return the current Private DNS ``{mode, specifier}``."""
        return self._read_json(
            ("--json", "dns", "status"),
            _dns_status_payload,
        )

    def dns_set(self, provider: str) -> CliResult:
        """Set a preset alias or a raw Private DNS hostname (journaled)."""
        if not isinstance(provider, str) or not provider.strip():
            raise ValueError("provider must be a non-empty string")
        return self.run(("dns", "set", provider))

    def dns_off(self) -> CliResult:
        """Return Private DNS to the Android default (journaled)."""
        return self.run(("dns", "off"))

    def dns_check(self) -> dict[str, Any]:
        # `dns check` exits 1 when ads are not confirmed blocked or the phone
        # cannot be tested. That payload is exactly what the UI has to show.
        return self._read_json(
            ("--json", "dns", "check"),
            _dns_check_payload,
            accepted_returncodes=(0, 1),
        )

    def bench_snapshot(self, label: str) -> dict[str, Any]:
        """Save a local measurement and return its ``{path, data}``."""
        if not isinstance(label, str) or not label.strip():
            raise ValueError("label must be a non-empty string")
        return self._read_json(
            ("--json", "bench", "snapshot", "--label", label),
            _bench_snapshot_payload,
        )

    def bench_compare(
        self,
        before: str | os.PathLike[str],
        after: str | os.PathLike[str],
    ) -> dict[str, Any]:
        """Compare two saved snapshots and return the report ``{path, rows}``."""
        before_path = _path_argument("before", before)
        after_path = _path_argument("after", after)
        return self._read_json(
            ("--json", "bench", "compare", before_path, after_path),
            _bench_compare_payload,
        )

    def bench_list(self) -> list[str]:
        """Return the saved snapshot paths, newest first."""
        return self._read_json(
            ("--json", "bench", "list"),
            _bench_list_payload,
        )

    def ads(self, lang: str = "en") -> AdsData:
        """Ad and spam sources on this phone, texts in ``lang`` (en or es)."""
        if lang not in ("en", "es"):
            raise ValueError("lang must be 'en' or 'es'")
        return self._read_json(("--json", "ads", "--lang", lang), AdsData.from_dict)

    def ads_open(self, package: str, notifications: bool = False) -> CliResult:
        """Open an app's info (or notification) screen on the phone."""
        _package_id(package)
        args = ["ads", "open", package]
        if notifications:
            args.append("--notifications")
        return self.run(tuple(args))

    def silence(self, packages: Sequence[str]) -> CliResult:
        return self.run(("silence", *_batch("silence", packages)))

    def unsilence(self, packages: Sequence[str]) -> CliResult:
        return self.run(("unsilence", *_batch("unsilence", packages)))

    def bisect(
        self,
        sub: Literal["start", "fixed", "still-broken", "status", "abort", "restart"],
        last_session: bool = False,
    ) -> BisectState:
        if sub not in ("start", "fixed", "still-broken", "status", "abort", "restart"):
            raise ValueError("unknown bisect step")
        args = ["--json", "bisect", sub]
        if last_session:
            if sub != "start":
                raise ValueError("last_session only applies to 'start'")
            args.append("--last-session")
        argv = tuple(args)
        # A step re-enables and re-applies up to half the changes and verifies
        # the phone: give it five minutes, not the two-minute default.
        result = self.run(argv, timeout=BISECT_TIMEOUT)
        if result.returncode == 2:
            # A refused step (verify failed, a different answer is pending,
            # nothing to check): the wizard shows this message and a way out.
            raise CliRefused(
                _message(argv, "exited with 2", result.stderr),
                _refusal_detail(result.stderr),
            )
        return self._parse_json(argv, result, BisectState.from_dict)

    def common(self, include_all: bool = False) -> CommonData:
        """Common apps on this phone (read-only); texts come as {en, es}.

        Exit 2 (roles unreadable, Android 5 and older) is a refusal whose
        message the UI can show.
        """
        args = ["--json", "common"]
        if include_all:
            args.append("--all")
        argv = tuple(args)
        result = self.run(argv)
        if result.returncode == 2:
            raise CliRefused(
                _message(argv, "exited with 2", result.stderr),
                _refusal_detail(result.stderr),
            )
        if result.returncode != 0:
            raise CliProtocolError(
                _message(argv, f"exited with {result.returncode}", result.stderr)
            )
        return self._parse_json(argv, result, CommonData.from_dict)

    def recheck(self) -> RecheckData:
        return self._read_json(("--json", "recheck"), RecheckData.from_dict)

    def report_json(self) -> ReportJournal:
        """Read the undo journal sections through ``report --json``.

        The CLI also writes ``report.md`` next to the backup on this computer
        and prints a line before the JSON object, so the object is read from
        its first line. Exit 1 only means a verify check failed; the journal
        sections are still valid.
        """
        args = ("--json", "report")
        result = self.run(args)
        if result.returncode not in (0, 1):
            raise CliProtocolError(
                _message(args, f"exited with {result.returncode}", result.stderr)
            )
        stdout = result.stdout
        if stdout.startswith("{"):
            start = 0
        else:
            start = stdout.find("\n{") + 1
            if start == 0:
                raise CliProtocolError(
                    _message(args, "returned no JSON", result.stderr)
                )
        try:
            payload = json.loads(stdout[start:])
            return ReportJournal.from_dict(payload)
        except (json.JSONDecodeError, TypeError, ValueError, KeyError) as exc:
            raise CliProtocolError(
                _message(args, f"returned an invalid payload: {exc}", result.stderr)
            ) from exc

    def reapply(self) -> CliResult:
        return self.run(("reapply", "--yes"), timeout=600)

    def export(self, path: str | os.PathLike[str]) -> CliResult:
        return self.run(("export", "--out", _path_argument("path", path)))

    def import_plan(self, path: str | os.PathLike[str]) -> ImportPlan:
        return self._read_json(
            ("--json", "import", _path_argument("path", path)), ImportPlan.from_dict
        )

    def reboot_wait(self, timeout: int = 180) -> RebootResult:
        """Restart the phone once, wait for it, then verify.

        Exit 0 (ok), 1 (verify_failed) and 2 (the other outcomes) all carry the
        same JSON; its ``status`` decides what the UI says.
        """
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
            raise ValueError("timeout must be a positive integer")
        # +15 s: the CLI lets the phone settle before it restarts; +180 s: its own default
        # wait for the first unlock (--unlock-timeout); +60 s margin.
        return self._read_json(
            ("--json", "reboot", "--wait", "--timeout", str(timeout)),
            RebootResult.from_dict,
            timeout=timeout + 15 + 180 + 60,
            accepted_returncodes=(0, 1, 2),
        )

    def backup(self) -> CliResult:
        return self.run(("backup",))

    def disable(self, packages: Sequence[str]) -> CliResult:
        batch = tuple(packages)
        if len(batch) > 5:
            raise ValueError("disable accepts at most five packages per call")
        if any(not isinstance(package, str) or not package.strip() for package in batch):
            raise ValueError("package ids must be non-empty strings")
        return self.run(("disable", *batch))

    def enable(self, package: str) -> CliResult:
        """Turn one app back on (``enable <pkg>``), e.g. one now protected."""
        _package_id(package)
        return self.run(("enable", package))

    def restore_dry_run(self) -> CliResult:
        return self.run(("restore", "--dry-run"))

    def restore(self) -> CliResult:
        return self.run(("restore",))

    def restore_from_backup(self, backup: Path, yes: bool = True) -> CliResult:
        args = ["restore", "--from-backup", str(Path(backup))]
        if yes:
            args.append("--yes")
        return self.run(tuple(args))

    def version(self) -> str:
        result = self.run(("--version",))
        if result.returncode != 0:
            raise CliError(
                _message(
                    ("--version",),
                    f"exited with {result.returncode}",
                    result.stderr,
                )
            )
        version = result.stdout.strip()
        if not version:
            raise CliProtocolError(
                _message(("--version",), "returned no version", result.stderr)
            )
        return version
