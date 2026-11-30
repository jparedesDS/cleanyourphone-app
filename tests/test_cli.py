import dataclasses
import inspect
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from cleanyourphone_app.domain.models import ConnectEvent
from cleanyourphone_app.services import cli as cli_module
from cleanyourphone_app.services.cli import (
    CliClient,
    CliError,
    CliProtocolError,
    CliRefused,
    CliResult,
)

FAKE_CLI = Path(__file__).parent / "fakes" / "fake_cli.py"


class FakeCliLog:
    """Read the JSON-lines log written by the fake sidecar."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def entries(self) -> list[dict]:
        if not self.path.exists():
            return []
        return [
            json.loads(line)
            for line in self.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def last_record(self) -> dict:
        entries = self.entries()
        assert entries, "the fake CLI was not invoked"
        return entries[-1]

    def last_args(self) -> list[str]:
        return self.last_record()["args"]

    def last_env(self) -> dict:
        return self.last_record()["env"]


@pytest.fixture
def fake_log(tmp_path: Path) -> FakeCliLog:
    return FakeCliLog(tmp_path / "fake-cli.log")


@pytest.fixture
def base_env(fake_log: FakeCliLog, tmp_path: Path) -> dict[str, str]:
    return {
        "FAKE_CLI_LOG": str(fake_log.path),
        "ADB": str(tmp_path / "platform-tools" / "adb.exe"),
        "CLEANYOURPHONE_PROFILES": str(tmp_path / "profiles"),
    }


def make_client(base_env: dict[str, str], **overrides: str) -> CliClient:
    return CliClient(
        [sys.executable, str(FAKE_CLI)],
        env={**base_env, **overrides},
    )


@pytest.fixture
def client(base_env: dict[str, str]) -> CliClient:
    return make_client(base_env)


def test_serial_is_prepended_to_device_commands(client, fake_log):
    client.set_serial("192.0.2.20:5555")
    client.probe()
    assert fake_log.last_args() == [
        "--serial",
        "192.0.2.20:5555",
        "--json",
        "probe",
    ]


def test_serial_can_be_cleared_and_is_validated(client):
    client.set_serial("192.0.2.20:5555")
    assert client.serial == "192.0.2.20:5555"
    client.set_serial(None)
    assert client.serial is None
    with pytest.raises(ValueError):
        client.set_serial("  ")
    with pytest.raises(ValueError):
        client.set_serial("two words")


def probe_payload(**overrides):
    payload = {
        "serial": "not-stored",
        "brand": "Google",
        "manufacturer": "Google",
        "model": "Pixel 8",
        "device": "shiba",
        "android": "14",
        "sdk": 34,
        "build": "AP1A.240505.004",
        "fingerprint": "google/shiba/shiba:14/AP1A.240505.004/11228896:user/release-keys",
        "managed": False,
        "users": 1,
        "is_tv": False,
        "battery": {"level": 80},
        "profiles": ["pixel-8"],
        "documented_profiles": [],
        "auto_apply_profiles": ["pixel-8"],
        "reference_profiles": [],
    }
    payload.update(overrides)
    return payload


def plan_payload(**overrides):
    payload = {
        "profile": {"id": "pixel-8", "brand": "Google", "model": "Pixel 8"},
        "match": True,
        "verification": "device",
        "auto_apply": True,
        "rows": [
            {
                "action": "DISABLE",
                "package": "com.google.android.apps.wellbeing",
                "why": "unused",
                "breaks": "Digital Wellbeing",
                "section": "disable",
                "reason": "",
            }
        ],
    }
    payload.update(overrides)
    return payload


def dns_check_payload(**overrides):
    payload = {
        "ad_domain": "doubleclick.net",
        "ad_ip": "0.0.0.0",
        "ad_state": "blocked",
        "ad_blocked": True,
        "control_domain": "wikipedia.org",
        "control_ip": "203.0.113.7",
        "control_state": "ok",
        "online": True,
    }
    payload.update(overrides)
    return payload


def bench_data_payload(**overrides):
    payload = {
        "timestamp": "2026-11-10 10:00:00",
        "model": "Google Pixel 8",
        "android": "14",
        "build": "AP1A.240505.004",
        "ram_available_mb": 2048,
        "swap_used_mb": 512,
        "processes": 320,
        "packages_installed": 210,
        "packages_enabled": 200,
        "packages_disabled": 10,
        "packages_system": 150,
        "packages_user": 60,
        "animation_window": 1.0,
        "animation_transition": 1.0,
        "animation_duration": 1.0,
        "peak_refresh_rate": 120.0,
        "private_dns_mode": "hostname",
        "private_dns_specifier": "dns.adguard-dns.com",
        "battery_saver": False,
    }
    payload.update(overrides)
    return payload


def test_probe_uses_the_top_level_json_flag(client, fake_log):
    probe = client.probe()
    assert probe.model == "Pixel 8"
    assert fake_log.last_args() == ["--json", "probe"]


def test_probe_reads_the_typed_fields(client):
    probe = client.probe()
    assert probe.brand == "Google"
    assert probe.sdk == 34
    assert probe.managed is False
    assert probe.users == 1
    assert probe.is_tv is False
    assert probe.profiles == ("pixel-8",)
    assert probe.auto_apply_profiles == ("pixel-8",)


def test_plan_parses_rows(client, fake_log):
    plan = client.plan("pixel-8")
    assert plan.rows[0].action == "DISABLE"
    assert plan.rows[0].package == "com.google.android.apps.wellbeing"
    assert fake_log.last_args() == ["--json", "plan", "--profile", "pixel-8"]


def test_disable_refuses_more_than_five_packages(client, fake_log):
    with pytest.raises(ValueError):
        client.disable(["a", "b", "c", "d", "e", "f"])
    assert fake_log.entries() == []


def test_disable_passes_the_packages_to_the_cli(client, fake_log):
    result = client.disable(["a", "b"])
    assert result.returncode == 0
    assert fake_log.last_args() == ["disable", "a", "b"]


def test_disable_rejects_a_non_string_package(base_env, fake_log):
    client = make_client(base_env)
    with pytest.raises(ValueError):
        client.disable([None])
    assert fake_log.entries() == []


def test_non_zero_disable_returns_a_result_without_raising(base_env):
    client = make_client(base_env, FAKE_CLI_DISABLE_EXIT="1")
    result = client.disable(["a"])
    assert isinstance(result, CliResult)
    assert result.returncode == 1
    assert result.ok is False


def test_list_disabled_returns_package_ids(client, fake_log):
    assert client.list_disabled() == {"com.example.disabled", "com.example.other"}
    assert fake_log.last_args() == ["--json", "list", "--state", "disabled"]


def test_list_disabled_accepts_a_custom_disabled_set(base_env):
    client = make_client(base_env, FAKE_CLI_DISABLED="com.example.one,com.example.two")
    assert client.list_disabled() == {"com.example.one", "com.example.two"}


def test_verify_uses_the_top_level_json_flag_and_returns_checks(client, fake_log):
    verify = client.verify()
    assert fake_log.last_args() == ["--json", "verify"]
    assert verify["checks"][0]["check"] == "Device"
    assert verify["checks"][1]["status"] == "PASS"


def test_verify_rejects_an_empty_check_list(base_env):
    client = make_client(base_env, FAKE_CLI_VERIFY_JSON="[]")
    with pytest.raises(CliProtocolError, match="no checks"):
        client.verify()


def test_verify_returns_checks_when_the_sidecar_reports_a_failure(base_env):
    payload = json.dumps(
        [{"check": "Home", "status": "FAIL", "detail": "no enabled Home app"}]
    )
    client = make_client(
        base_env,
        FAKE_CLI_VERIFY_EXIT="1",
        FAKE_CLI_VERIFY_JSON=payload,
    )
    verify = client.verify()
    assert verify == {
        "checks": [
            {"check": "Home", "status": "FAIL", "detail": "no enabled Home app"}
        ]
    }


def test_verify_rejects_an_exit_code_above_one(base_env):
    client = make_client(base_env, FAKE_CLI_VERIFY_EXIT="2")
    with pytest.raises(CliProtocolError, match="exited with 2"):
        client.verify()


def test_dns_set_uses_the_preset_argument(client, fake_log):
    result = client.dns_set("adguard")
    assert isinstance(result, CliResult)
    assert result.returncode == 0
    assert fake_log.last_args() == ["dns", "set", "adguard"]


def test_dns_set_rejects_an_empty_provider(client, fake_log):
    with pytest.raises(ValueError):
        client.dns_set("   ")
    assert fake_log.entries() == []


def test_dns_off_returns_the_cli_result(client, fake_log):
    result = client.dns_off()
    assert isinstance(result, CliResult)
    assert result.returncode == 0
    assert fake_log.last_args() == ["dns", "off"]


def test_dns_providers_parses_the_presets(client, fake_log):
    providers = client.dns_providers()
    assert fake_log.last_args() == ["--json", "dns", "providers"]
    assert providers["adguard"]["host"] == "dns.adguard-dns.com"
    assert providers["adguard"]["description"]


def test_dns_providers_rejects_a_malformed_preset(base_env):
    payload = json.dumps({"adguard": "dns.adguard-dns.com"})
    client = make_client(base_env, FAKE_CLI_DNS_PROVIDERS_JSON=payload)
    with pytest.raises(CliProtocolError, match="dns providers"):
        client.dns_providers()


def test_dns_status_parses_mode_and_specifier(client, fake_log):
    status = client.dns_status()
    assert fake_log.last_args() == ["--json", "dns", "status"]
    assert status == {"mode": "hostname", "specifier": "dns.adguard-dns.com"}


def test_dns_status_rejects_a_missing_mode(base_env):
    payload = json.dumps({"specifier": "dns.adguard-dns.com"})
    client = make_client(base_env, FAKE_CLI_DNS_STATUS_JSON=payload)
    with pytest.raises(CliProtocolError, match="mode"):
        client.dns_status()


def test_dns_check_parses_json(client, fake_log):
    result = client.dns_check()
    assert fake_log.last_args() == ["--json", "dns", "check"]
    assert result["ad_blocked"] is True
    assert result["ad_state"] == "blocked"
    assert result["control_state"] == "ok"
    assert result["online"] is True


def test_dns_check_accepts_exit_one_when_ads_are_not_blocked(base_env):
    payload = json.dumps(
        dns_check_payload(ad_ip="142.250.184.14", ad_state="ok", ad_blocked=False)
    )
    client = make_client(
        base_env,
        FAKE_CLI_DNS_CHECK_EXIT="1",
        FAKE_CLI_DNS_CHECK_JSON=payload,
    )
    result = client.dns_check()
    assert result["ad_blocked"] is False
    assert result["online"] is True


def test_dns_check_rejects_an_exit_code_above_one(base_env):
    client = make_client(base_env, FAKE_CLI_DNS_CHECK_EXIT="2")
    with pytest.raises(CliProtocolError, match="exited with 2"):
        client.dns_check()


def test_dns_check_rejects_a_malformed_payload(base_env):
    payload = json.dumps(dns_check_payload(ad_blocked="yes"))
    client = make_client(base_env, FAKE_CLI_DNS_CHECK_JSON=payload)
    with pytest.raises(CliProtocolError, match="ad_blocked"):
        client.dns_check()


def test_dns_check_keeps_an_explicit_null_blocked_state(base_env):
    payload = json.dumps(
        dns_check_payload(ad_ip="", ad_state="unknown", ad_blocked=None)
    )
    client = make_client(
        base_env,
        FAKE_CLI_DNS_CHECK_EXIT="1",
        FAKE_CLI_DNS_CHECK_JSON=payload,
    )
    result = client.dns_check()
    assert result["ad_blocked"] is None
    assert result["online"] is True


def test_dns_check_rejects_a_missing_blocked_key(base_env):
    incomplete = dns_check_payload()
    incomplete.pop("ad_blocked")
    client = make_client(
        base_env,
        FAKE_CLI_DNS_CHECK_JSON=json.dumps(incomplete),
    )
    with pytest.raises(CliProtocolError, match="ad_blocked"):
        client.dns_check()


def test_bench_snapshot_returns_path_and_data(client, fake_log):
    result = client.bench_snapshot("before")
    assert fake_log.last_args() == [
        "--json",
        "bench",
        "snapshot",
        "--label",
        "before",
    ]
    assert result["path"].endswith(".json")
    assert result["data"]["ram_available_mb"] == 2048


def test_bench_snapshot_rejects_a_missing_data_object(base_env):
    payload = json.dumps({"path": "C:/fake/bench/before.json"})
    client = make_client(base_env, FAKE_CLI_BENCH_SNAPSHOT_JSON=payload)
    with pytest.raises(CliProtocolError, match="data"):
        client.bench_snapshot("before")


def test_bench_snapshot_rejects_an_incomplete_snapshot(base_env):
    data = bench_data_payload()
    data.pop("packages_enabled")
    payload = json.dumps({"path": "C:/fake/bench/before.json", "data": data})
    client = make_client(base_env, FAKE_CLI_BENCH_SNAPSHOT_JSON=payload)
    with pytest.raises(CliProtocolError, match="packages_enabled"):
        client.bench_snapshot("before")


def test_bench_snapshot_rejects_an_empty_label(client, fake_log):
    with pytest.raises(ValueError):
        client.bench_snapshot("   ")
    assert fake_log.entries() == []


def test_bench_compare_returns_path_and_rows(client, fake_log, tmp_path):
    before = tmp_path / "before.json"
    after = tmp_path / "after.json"

    result = client.bench_compare(before, after)

    assert fake_log.last_args() == [
        "--json",
        "bench",
        "compare",
        str(before),
        str(after),
    ]
    assert result["path"].endswith(".md")
    assert result["rows"][0]["metric"] == "ram_available_mb"
    assert result["rows"][0]["delta"] == 200


def test_bench_compare_rejects_rows_that_are_not_a_list(base_env):
    payload = json.dumps({"path": "C:/fake/bench/compare.md", "rows": {}})
    client = make_client(base_env, FAKE_CLI_BENCH_COMPARE_JSON=payload)
    with pytest.raises(CliProtocolError, match="rows"):
        client.bench_compare("before.json", "after.json")


def test_bench_list_returns_the_saved_paths(client, fake_log):
    paths = client.bench_list()
    assert fake_log.last_args() == ["--json", "bench", "list"]
    assert paths[0].endswith("_after.json")


def test_bench_list_rejects_a_non_string_entry(base_env):
    payload = json.dumps(["C:/fake/bench/before.json", 3])
    client = make_client(base_env, FAKE_CLI_BENCH_LIST_JSON=payload)
    with pytest.raises(CliProtocolError, match="bench list"):
        client.bench_list()


def test_backup_returns_the_cli_result(client, fake_log):
    result = client.backup()
    assert result.returncode == 0
    assert "Backup written" in result.stdout
    assert fake_log.last_args() == ["backup"]


def test_restore_dry_run(client, fake_log):
    result = client.restore_dry_run()
    assert result.returncode == 0
    assert fake_log.last_args() == ["restore", "--dry-run"]


def test_restore(client, fake_log):
    result = client.restore()
    assert result.returncode == 0
    assert fake_log.last_args() == ["restore"]


def test_restore_from_backup_uses_yes(client, fake_log):
    client.restore_from_backup(Path("C:/backup/session"))
    assert fake_log.last_args()[-1] == "--yes"
    assert fake_log.last_args() == [
        "restore",
        "--from-backup",
        str(Path("C:/backup/session")),
        "--yes",
    ]


def test_restore_from_backup_omits_yes_when_not_confirmed(client, fake_log):
    client.restore_from_backup(Path("C:/backup/session"), yes=False)
    assert fake_log.last_args() == [
        "restore",
        "--from-backup",
        str(Path("C:/backup/session")),
    ]


def test_version_returns_the_sidecar_banner(client, fake_log):
    assert client.version() == "CleanYourPhone 0.3.4"
    assert fake_log.last_args() == ["--version"]


def test_invalid_json_raises_cli_protocol_error(base_env):
    client = make_client(base_env, FAKE_CLI_INVALID_JSON="1")
    with pytest.raises(CliProtocolError) as error:
        client.probe()
    message = str(error.value)
    assert "--json probe" in message
    assert "invalid JSON" in message
    assert "stderr" in message


def test_non_zero_probe_raises_cli_protocol_error_with_the_stderr_tail(base_env):
    client = make_client(
        base_env,
        FAKE_CLI_PROBE_EXIT="2",
        FAKE_CLI_STDERR="adb: no devices/emulators found",
    )
    with pytest.raises(CliProtocolError) as error:
        client.probe()
    message = str(error.value)
    assert "--json probe" in message
    assert "exited with 2" in message
    assert "adb: no devices/emulators found" in message


def test_invalid_probe_shape_raises_cli_protocol_error(base_env):
    payload = json.dumps(probe_payload(profiles="pixel-8"))
    client = make_client(base_env, FAKE_CLI_PROBE_JSON=payload)
    with pytest.raises(CliProtocolError) as error:
        client.probe()
    message = str(error.value)
    assert "--json probe" in message
    assert "profiles" in message


def test_invalid_plan_shape_raises_cli_protocol_error(base_env):
    payload = json.dumps(plan_payload(match="yes"))
    client = make_client(base_env, FAKE_CLI_PLAN_JSON=payload)
    with pytest.raises(CliProtocolError) as error:
        client.plan("pixel-8")
    message = str(error.value)
    assert "--json plan" in message
    assert "match" in message


def test_null_managed_stays_unknown(base_env):
    payload = json.dumps(probe_payload(managed=None))
    client = make_client(base_env, FAKE_CLI_PROBE_JSON=payload)
    assert client.probe().managed is None


def test_empty_managed_becomes_unknown(base_env):
    payload = json.dumps(probe_payload(managed=""))
    client = make_client(base_env, FAKE_CLI_PROBE_JSON=payload)
    assert client.probe().managed is None


def test_environment_points_backup_and_state_at_home(client, fake_log, tmp_path):
    client.probe()
    env = fake_log.last_env()
    home = Path.home() / ".cleanyourphone"
    assert env["CLEANYOURPHONE_BACKUP"] == str(home / "backup")
    assert env["CLEANYOURPHONE_STATE"] == str(home)
    assert env["CLEANYOURPHONE_PROFILES"] == str(tmp_path / "profiles")
    assert env["ADB"] == str(tmp_path / "platform-tools" / "adb.exe")
    assert env["PYTHONIOENCODING"] == "utf-8"


def test_set_adb_path_changes_the_next_probe_environment(client, fake_log, tmp_path):
    verified = tmp_path / "downloaded-platform-tools" / "adb.exe"
    verified.parent.mkdir()
    verified.write_bytes(b"")

    client.set_adb_path(verified)
    client.probe()

    assert fake_log.last_env()["ADB"] == str(verified)


def test_set_adb_path_accepts_a_path_object(client, fake_log, tmp_path):
    verified = tmp_path / "other" / "adb.exe"
    verified.parent.mkdir()
    verified.write_bytes(b"")

    client.set_adb_path(Path(verified))
    client.probe()

    assert fake_log.last_env()["ADB"] == str(verified)


def test_set_adb_path_rejects_an_empty_value(client):
    with pytest.raises(ValueError):
        client.set_adb_path("   ")


def test_missing_executable_raises_cli_error(tmp_path):
    client = CliClient([str(tmp_path / "does-not-exist.exe")])
    with pytest.raises(CliError):
        client.run(["probe"])


def test_sidecar_subprocess_uses_create_no_window(monkeypatch):
    calls: list[tuple[tuple, dict]] = []

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(
            args=args[0], returncode=0, stdout="", stderr=""
        )

    monkeypatch.setattr(cli_module.subprocess, "run", fake_run)
    client = CliClient(["cleanyourphone"])

    result = client.run(["probe"])

    assert result.ok
    assert len(calls) == 1
    expected = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    assert calls[0][1]["creationflags"] == expected


def test_empty_command_is_rejected():
    with pytest.raises(ValueError):
        CliClient([])


# --- streaming: `connect` and the generic `stream` ---------------------------------

PAIRING_PASSWORD = "s3cretPwd9"
PAIRING_PAYLOAD = f"WIFI:T:ADB;S:cyp-AbCd1234;P:{PAIRING_PASSWORD};;"
CONNECT_ARGS_QR = ["--json", "connect", "--qr", "--no-browser", "--timeout", "90"]


def connect_event(code, message="A message.", next_step="", **extra):
    return {"event": code, "message": message, "next": next_step, **extra}


def qr_event(size=21):
    modules = [[(x * y) % 2 for x in range(size)] for y in range(size)]
    return connect_event(
        "qr",
        "On the phone, scan the QR code shown on the page.",
        "Open Settings.",
        payload=PAIRING_PAYLOAD,
        modules=modules,
        page=None,
    )


def ndjson(*lines):
    return "\n".join(
        line if isinstance(line, str) else json.dumps(line) for line in lines
    )


def happy_script():
    return ndjson(
        qr_event(),
        connect_event("waiting_scan"),
        connect_event("paired"),
        connect_event(
            "connected",
            "The phone is connected and ready.",
            serial="192.0.2.20:41234",
            transport="wifi",
            model="Pixel_8",
        ),
    )


@pytest.fixture
def spawned(monkeypatch):
    """Every Popen the client starts, so a test can prove it was reaped."""
    processes: list[subprocess.Popen] = []
    real_popen = subprocess.Popen

    class RecordingPopen(real_popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            processes.append(self)

    monkeypatch.setattr(cli_module.subprocess, "Popen", RecordingPopen)
    return processes


def collect_connect(client, method="qr", **kwargs):
    events: list[ConnectEvent] = []
    code = client.connect(method, events.append, threading.Event(), **kwargs)
    return code, events


def test_connect_delivers_the_events_in_the_order_emitted(base_env):
    client = make_client(base_env, FAKE_CLI_CONNECT_SCRIPT=happy_script())
    code, events = collect_connect(client)
    assert code == 0
    assert [event.event for event in events] == [
        "qr",
        "waiting_scan",
        "paired",
        "connected",
    ]
    assert all(isinstance(event, ConnectEvent) for event in events)
    connected = events[-1]
    assert connected.serial == "192.0.2.20:41234"
    assert connected.transport == "wifi"
    assert connected.model == "Pixel_8"


def test_connect_delivers_each_event_while_the_sidecar_is_still_running(base_env):
    # Streaming, not buffering: the first event must arrive long before the
    # process (held open for 30 s after its last line) could possibly exit.
    client = make_client(
        base_env,
        FAKE_CLI_CONNECT_SCRIPT=ndjson(connect_event("usb_waiting")),
        FAKE_CLI_CONNECT_HOLD="30",
    )
    cancel = threading.Event()
    arrived_after: list[float] = []
    started = time.monotonic()

    def on_event(event):
        arrived_after.append(time.monotonic() - started)
        cancel.set()

    assert client.connect("usb", on_event, cancel) == -1
    assert len(arrived_after) == 1
    assert arrived_after[0] < 10


def test_connect_never_keeps_the_pairing_payload(base_env):
    client = make_client(base_env, FAKE_CLI_CONNECT_SCRIPT=happy_script())
    _, events = collect_connect(client)
    qr = events[0]
    assert qr.event == "qr"
    assert qr.modules is not None and len(qr.modules) == 21
    assert not hasattr(qr, "payload")
    for event in events:
        assert PAIRING_PASSWORD not in repr(event)
        assert PAIRING_PASSWORD not in repr(dataclasses.asdict(event))


def test_connect_never_logs_the_pairing_payload(base_env, caplog):
    client = make_client(base_env, FAKE_CLI_CONNECT_SCRIPT=happy_script())
    with caplog.at_level(logging.DEBUG):
        collect_connect(client)
    assert PAIRING_PASSWORD not in caplog.text
    assert "WIFI:T:ADB" not in caplog.text


def test_connect_runs_the_documented_command(base_env, fake_log):
    client = make_client(base_env, FAKE_CLI_CONNECT_SCRIPT=happy_script())
    collect_connect(client, "qr")
    assert fake_log.last_args() == CONNECT_ARGS_QR
    client = make_client(
        base_env, FAKE_CLI_CONNECT_SCRIPT=ndjson(connect_event("usb_waiting"))
    )
    collect_connect(client, "usb")
    assert fake_log.last_args() == [
        "--json",
        "connect",
        "--usb",
        "--no-browser",
        "--timeout",
        "90",
    ]


def test_connect_prepends_the_serial_like_run(base_env, fake_log):
    client = make_client(base_env, FAKE_CLI_CONNECT_SCRIPT=happy_script())
    client.set_serial("192.0.2.20:5555")
    collect_connect(client)
    assert fake_log.last_args() == ["--serial", "192.0.2.20:5555", *CONNECT_ARGS_QR]


def test_connect_gives_the_sidecar_the_app_environment(base_env, fake_log):
    client = make_client(base_env, FAKE_CLI_CONNECT_SCRIPT=happy_script())
    collect_connect(client)
    assert fake_log.last_env()["ADB"] == base_env["ADB"]
    assert fake_log.last_env()["PYTHONIOENCODING"] == "utf-8"
    assert fake_log.last_env()["CLEANYOURPHONE_STATE"] == str(
        Path.home() / ".cleanyourphone"
    )


def test_connect_default_timeout_covers_the_cli_worst_case():
    # `--timeout 90` can run to about 120 s (grace for a late pairing) plus
    # one 1.5 s poll, so the app must wait longer than the CLI does.
    assert inspect.signature(CliClient.connect).parameters["timeout"].default == 135


def test_connect_rejects_an_unknown_method(client, fake_log):
    with pytest.raises(ValueError):
        client.connect("code", lambda event: None, threading.Event())
    assert fake_log.entries() == []


def test_connect_returns_the_cli_exit_code_when_the_person_must_act(base_env):
    client = make_client(
        base_env,
        FAKE_CLI_CONNECT_SCRIPT=ndjson(connect_event("usb_unauthorized")),
        FAKE_CLI_CONNECT_EXIT="2",
    )
    code, events = collect_connect(client, "usb")
    assert code == 2
    assert [event.event for event in events] == ["usb_unauthorized"]


def test_connect_returns_130_when_the_cli_was_interrupted(base_env):
    client = make_client(
        base_env,
        FAKE_CLI_CONNECT_SCRIPT=ndjson(connect_event("interrupted")),
        FAKE_CLI_CONNECT_EXIT="130",
    )
    code, events = collect_connect(client)
    assert code == 130
    assert [event.event for event in events] == ["interrupted"]


def test_connect_skips_blank_lines(base_env):
    client = make_client(
        base_env,
        FAKE_CLI_CONNECT_SCRIPT=ndjson(
            connect_event("usb_waiting"), "", "   ", connect_event("usb_offline")
        ),
    )
    code, events = collect_connect(client, "usb")
    assert code == 0
    assert [event.event for event in events] == ["usb_waiting", "usb_offline"]


@pytest.mark.parametrize(
    "bad_line",
    [
        f"this is not json P:{PAIRING_PASSWORD}",
        f'{{"event": "qr", "payload": "{PAIRING_PAYLOAD}"',  # truncated object
        json.dumps([connect_event("paired")]),  # JSON, but not an object
        json.dumps(connect_event("pairing_party", payload=PAIRING_PAYLOAD)),
        json.dumps(
            connect_event("qr", payload=PAIRING_PAYLOAD, modules=[[0, 1], [1]])
        ),
        json.dumps({"event": "paired", "payload": PAIRING_PAYLOAD}),  # no message
    ],
)
def test_connect_malformed_line_raises_a_protocol_error_without_echoing_it(
    base_env, bad_line, spawned
):
    client = make_client(
        base_env,
        FAKE_CLI_CONNECT_SCRIPT=ndjson(
            connect_event("usb_waiting"), bad_line, connect_event("usb_offline")
        ),
        FAKE_CLI_CONNECT_HOLD="30",
    )
    events: list[ConnectEvent] = []
    with pytest.raises(CliProtocolError) as error:
        client.connect("usb", events.append, threading.Event())

    message = str(error.value)
    assert "line 2" in message
    assert PAIRING_PASSWORD not in message
    assert "WIFI:T:ADB" not in message
    assert "this is not json" not in message
    assert PAIRING_PASSWORD not in repr(error.value.__cause__)
    assert PAIRING_PASSWORD not in repr(error.value.__context__)
    # Events before the bad line were delivered; none after it.
    assert [event.event for event in events] == ["usb_waiting"]
    # The sidecar is not left running after a protocol error.
    assert len(spawned) == 1 and spawned[0].poll() is not None


def test_connect_cancel_mid_stream_returns_minus_one_and_kills_the_sidecar(
    base_env, spawned
):
    client = make_client(
        base_env,
        FAKE_CLI_CONNECT_SCRIPT=ndjson(
            connect_event("usb_waiting"), connect_event("usb_offline")
        ),
        FAKE_CLI_CONNECT_HOLD="60",
    )
    cancel = threading.Event()
    events: list[ConnectEvent] = []

    def on_event(event):
        events.append(event)
        if event.event == "usb_waiting":
            cancel.set()

    started = time.monotonic()
    code = client.connect("usb", on_event, cancel)

    assert code == -1
    assert time.monotonic() - started < 20
    assert events and events[0].event == "usb_waiting"
    assert len(spawned) == 1
    assert spawned[0].poll() is not None, "the sidecar was left running"


def test_connect_cancel_from_another_thread_while_the_sidecar_is_silent(
    base_env, spawned
):
    # No output at all: the client must still notice the cancel promptly.
    client = make_client(
        base_env, FAKE_CLI_CONNECT_SCRIPT="", FAKE_CLI_CONNECT_HOLD="60"
    )
    cancel = threading.Event()
    threading.Timer(0.5, cancel.set).start()

    started = time.monotonic()
    code = client.connect("qr", lambda event: None, cancel)

    assert code == -1
    assert time.monotonic() - started < 20
    assert spawned[0].poll() is not None


def test_connect_already_cancelled_never_starts_the_sidecar(base_env, fake_log):
    client = make_client(base_env, FAKE_CLI_CONNECT_SCRIPT=happy_script())
    cancel = threading.Event()
    cancel.set()
    assert client.connect("qr", lambda event: None, cancel) == -1
    assert fake_log.entries() == []


def test_connect_timeout_kills_the_sidecar_and_raises(base_env, spawned):
    client = make_client(
        base_env,
        FAKE_CLI_CONNECT_SCRIPT=ndjson(connect_event("usb_waiting")),
        FAKE_CLI_CONNECT_HOLD="60",
        FAKE_CLI_STDERR="adb: server is slow",
    )
    started = time.monotonic()
    with pytest.raises(CliError) as error:
        client.connect("usb", lambda event: None, threading.Event(), timeout=1.5)
    assert time.monotonic() - started < 20
    message = str(error.value)
    assert "--json connect --usb" in message
    assert "timed out" in message
    assert spawned[0].poll() is not None


def test_connect_callback_error_kills_the_sidecar_and_propagates(base_env, spawned):
    client = make_client(
        base_env,
        FAKE_CLI_CONNECT_SCRIPT=happy_script(),
        FAKE_CLI_CONNECT_HOLD="60",
    )

    def on_event(event):
        raise RuntimeError("the UI went away")

    with pytest.raises(RuntimeError, match="the UI went away"):
        client.connect("qr", on_event, threading.Event())
    assert spawned[0].poll() is not None


def test_connect_drains_a_flooded_stderr_so_the_pipe_cannot_fill(base_env):
    client = make_client(
        base_env,
        FAKE_CLI_CONNECT_SCRIPT=happy_script(),
        FAKE_CLI_CONNECT_STDERR_BYTES="400000",
    )
    code, events = collect_connect(client, timeout=60)
    assert code == 0
    assert events[-1].event == "connected"


def test_connect_unexpected_exit_code_raises_with_a_short_stderr_tail(base_env):
    client = make_client(
        base_env,
        FAKE_CLI_CONNECT_SCRIPT="",
        FAKE_CLI_CONNECT_EXIT="1",
        FAKE_CLI_STDERR="Traceback: something broke",
    )
    with pytest.raises(CliProtocolError) as error:
        client.connect("qr", lambda event: None, threading.Event())
    message = str(error.value)
    assert "--json connect --qr" in message
    assert "exited with 1" in message
    assert "something broke" in message


def test_connect_stderr_tail_in_errors_is_bounded(base_env):
    client = make_client(
        base_env,
        FAKE_CLI_CONNECT_SCRIPT="",
        FAKE_CLI_CONNECT_EXIT="1",
        FAKE_CLI_CONNECT_STDERR_BYTES="100000",
    )
    with pytest.raises(CliProtocolError) as error:
        client.connect("qr", lambda event: None, threading.Event())
    assert len(str(error.value)) < 2000


def test_connect_stops_waiting_for_a_pipe_an_orphaned_child_holds_open(base_env):
    # The sidecar exits, but a process it started keeps stdout open for 8 s.
    # The result must not wait for that child: only a short grace for the
    # last lines.
    client = make_client(
        base_env,
        FAKE_CLI_CONNECT_SCRIPT=ndjson(connect_event("usb_waiting")),
        FAKE_CLI_CONNECT_ORPHAN="8",
    )
    started = time.monotonic()
    code, events = collect_connect(client, "usb", timeout=60)
    assert code == 0
    assert [event.event for event in events] == ["usb_waiting"]
    assert time.monotonic() - started < 6


def test_connect_missing_executable_raises_cli_error(tmp_path):
    client = CliClient([str(tmp_path / "does-not-exist.exe")])
    with pytest.raises(CliError):
        client.connect("qr", lambda event: None, threading.Event())


def test_stream_delivers_raw_lines_and_returns_the_exit_code(base_env, fake_log):
    client = make_client(
        base_env,
        FAKE_CLI_CONNECT_SCRIPT=ndjson("one", "", "two words"),
        FAKE_CLI_CONNECT_EXIT="2",
    )
    client.set_serial("R5CT1")
    lines: list[str] = []
    code = client.stream(
        ["--json", "connect"], lines.append, threading.Event(), timeout=30
    )
    assert code == 2
    assert lines == ["one", "", "two words"]
    assert fake_log.last_args() == ["--serial", "R5CT1", "--json", "connect"]


def test_stream_calls_back_on_the_calling_thread(base_env):
    client = make_client(base_env, FAKE_CLI_CONNECT_SCRIPT=ndjson("one", "two"))
    threads: set[int] = set()
    client.stream(
        ["connect"],
        lambda line: threads.add(threading.get_ident()),
        threading.Event(),
        timeout=30,
    )
    assert threads == {threading.get_ident()}


def test_stream_subprocess_uses_create_no_window_and_closed_stdin(monkeypatch):
    seen: dict = {}
    real_popen = subprocess.Popen

    class SpyPopen(real_popen):
        def __init__(self, *args, **kwargs):
            seen.update(kwargs)
            super().__init__([sys.executable, "-c", "pass"], **kwargs)

    monkeypatch.setattr(cli_module.subprocess, "Popen", SpyPopen)
    client = CliClient(["cleanyourphone"])
    assert client.stream(["connect"], lambda line: None, threading.Event(), 30) == 0
    expected = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    assert seen["creationflags"] == expected
    # `connect --code` reads stdin; a GUI process must hand it a closed one.
    assert seen["stdin"] == subprocess.DEVNULL


def test_connect_timeout_error_does_not_name_the_serial(base_env, spawned):
    client = make_client(
        base_env,
        FAKE_CLI_CONNECT_SCRIPT=ndjson(connect_event("usb_waiting")),
        FAKE_CLI_CONNECT_HOLD="60",
    )
    client.set_serial("SERIAL123")
    with pytest.raises(CliError) as error:
        client.connect("usb", lambda event: None, threading.Event(), timeout=1.5)
    assert "SERIAL123" not in str(error.value)
    assert "--serial" not in str(error.value)
    assert "timed out" in str(error.value)


# --- wave A commands ---------------------------------------------------------


def test_ads_reads_rows_and_guides(client, fake_log):
    data = client.ads("es")
    assert fake_log.last_args() == ["--json", "ads", "--lang", "es"]
    assert data.silence_supported is True
    assert [row.action for row in data.rows] == ["disable", "silence"]
    assert data.guides[0].open[0].screen == "app"


def test_ads_rejects_an_unknown_language(client, fake_log):
    with pytest.raises(ValueError):
        client.ads("fr")
    assert fake_log.entries() == []


def test_ads_rejects_bad_json(base_env):
    with pytest.raises(CliProtocolError):
        make_client(base_env, FAKE_CLI_INVALID_JSON="1").ads()


def test_ads_rejects_a_malformed_row(base_env):
    bad = json.dumps(
        {
            "brand": "x",
            "sdk": 34,
            "silence_supported": True,
            "rows": [{"package": "a", "action": 3, "name": "n"}],
        }
    )
    with pytest.raises(CliProtocolError):
        make_client(base_env, FAKE_CLI_ADS_JSON=bad).ads()


def test_ads_open_argv(client, fake_log):
    assert client.ads_open("com.miui.msa.global", notifications=True).ok
    assert fake_log.last_args() == [
        "ads", "open", "com.miui.msa.global", "--notifications"
    ]
    client.ads_open("com.miui.msa.global", notifications=False)
    assert fake_log.last_args() == ["ads", "open", "com.miui.msa.global"]


def test_ads_open_returns_exit_two_without_raising(base_env):
    result = make_client(base_env, FAKE_CLI_ADS_OPEN_EXIT="2").ads_open("a.b")
    assert result.returncode == 2


def test_ads_open_rejects_an_empty_package(client, fake_log):
    with pytest.raises(ValueError):
        client.ads_open(" ")
    assert fake_log.entries() == []


@pytest.mark.parametrize("method", ["silence", "unsilence"])
def test_silence_and_unsilence_pass_packages(client, fake_log, method):
    assert getattr(client, method)(["a.b", "c.d"]).ok
    assert fake_log.last_args() == [method, "a.b", "c.d"]


@pytest.mark.parametrize("method", ["silence", "unsilence"])
def test_silence_guards_the_batch(client, fake_log, method):
    with pytest.raises(ValueError):
        getattr(client, method)([f"a.p{i}" for i in range(6)])
    with pytest.raises(ValueError):
        getattr(client, method)([])
    with pytest.raises(ValueError):
        getattr(client, method)(["a.b", 3])
    assert fake_log.entries() == []


def test_silence_exit_two_is_a_result_not_an_error(base_env):
    result = make_client(base_env, FAKE_CLI_SILENCE_EXIT="2").silence(["a.b"])
    assert result.returncode == 2 and not result.ok


def test_bisect_argv_and_parsing(client, fake_log):
    state = client.bisect("start", last_session=True)
    assert fake_log.last_args() == ["--json", "bisect", "start", "--last-session"]
    assert state.state == "testing" and state.steps_left == 3
    assert state.testing[0].package == "com.miui.msa.global"
    client.bisect("still-broken")
    assert fake_log.last_args() == ["--json", "bisect", "still-broken"]


def test_bisect_rejects_unknown_step_and_misplaced_flag(client, fake_log):
    with pytest.raises(ValueError):
        client.bisect("nuke")
    with pytest.raises(ValueError):
        client.bisect("status", last_session=True)
    assert fake_log.entries() == []


def test_bisect_rejects_bad_json_and_exit_code(base_env):
    with pytest.raises(CliProtocolError):
        make_client(base_env, FAKE_CLI_INVALID_JSON="1").bisect("status")
    with pytest.raises(CliProtocolError):
        make_client(base_env, FAKE_CLI_BISECT_EXIT="2").bisect("status")


def test_bisect_refusal_carries_the_plain_cli_message(base_env):
    with pytest.raises(CliRefused) as caught:
        make_client(base_env, FAKE_CLI_BISECT_EXIT="2").bisect("still-broken")
    # Only the `error:` line, without the prefix or the progress lines.
    assert caught.value.detail == (
        "the last step did not finish; run `cleanyourphone bisect fixed` again"
    )


def test_refusal_detail_falls_back_to_the_last_line():
    assert cli_module._refusal_detail("SKIP a\nsomething odd\n") == "something odd"
    assert cli_module._refusal_detail("") == ""


def test_enable_argv_and_rejects_empty_package(client, fake_log):
    assert client.enable("com.android.updater").ok
    assert fake_log.last_args() == ["enable", "com.android.updater"]
    with pytest.raises(ValueError):
        client.enable("")


def test_recheck_parses(client, fake_log):
    data = client.recheck()
    assert fake_log.last_args() == ["--json", "recheck"]
    assert data.reenabled == ("com.miui.msa.global",)
    assert data.protected_now[0].package == "com.android.updater"
    assert data.fingerprint_changed and not data.bisect_in_progress


def test_reapply_always_confirms(client, fake_log):
    assert client.reapply().ok
    assert fake_log.last_args() == ["reapply", "--yes"]


def test_export_and_import_plan(client, fake_log, tmp_path):
    target = tmp_path / "sel.json"
    assert client.export(target).ok
    assert fake_log.last_args() == ["export", "--out", str(target)]
    plan = client.import_plan(target)
    assert fake_log.last_args() == ["--json", "import", str(target)]
    assert plan.rows[1].blocked == "system updates"
    with pytest.raises(ValueError):
        client.export("")


def test_import_plan_exit_two_raises(base_env):
    with pytest.raises(CliProtocolError):
        make_client(base_env, FAKE_CLI_IMPORT_EXIT="2").import_plan("x.json")


def test_reboot_wait_argv_timeout_and_result(client, fake_log, monkeypatch):
    seen = {}
    real = CliClient.run

    def spy(self, args, timeout=120):
        seen["timeout"] = timeout
        return real(self, args, timeout=timeout)

    monkeypatch.setattr(CliClient, "run", spy)
    result = client.reboot_wait(timeout=100)
    assert fake_log.last_args() == ["--json", "reboot", "--wait", "--timeout", "100"]
    assert seen["timeout"] == 175
    assert result.status == "ok" and result.next is None and result.checks


@pytest.mark.parametrize("code", ["1", "2"])
def test_reboot_wait_accepts_exit_one_and_two(base_env, code):
    payload = json.dumps(
        {"status": "offline", "message": "m", "next": "n", "checks": []}
    )
    result = make_client(
        base_env, FAKE_CLI_REBOOT_JSON=payload, FAKE_CLI_REBOOT_EXIT=code
    ).reboot_wait()
    assert result.status == "offline"


def test_reboot_wait_rejects_other_exit_and_bad_timeout(base_env):
    with pytest.raises(CliProtocolError):
        make_client(base_env, FAKE_CLI_REBOOT_EXIT="3").reboot_wait()
    with pytest.raises(ValueError):
        make_client(base_env).reboot_wait(timeout=0)


def test_serial_prefix_applies_to_wave_a_commands(client, fake_log):
    client.set_serial("abc123")
    client.recheck()
    assert fake_log.last_args()[:3] == ["--serial", "abc123", "--json"]


def test_report_json_reads_the_journal_after_the_written_line(client, fake_log):
    journal = client.report_json()
    assert fake_log.last_args() == ["--json", "report"]
    assert journal.identified is True
    assert journal.packages == ("com.miui.msa.global",)
    assert journal.silenced == ("com.facebook.system",)


def test_report_json_accepts_a_failed_verify_exit(base_env):
    journal = make_client(base_env, FAKE_CLI_REPORT_EXIT="1").report_json()
    assert journal.silenced == ("com.facebook.system",)


def test_report_json_rejects_exit_two_and_bad_payloads(base_env):
    with pytest.raises(CliProtocolError):
        make_client(base_env, FAKE_CLI_REPORT_EXIT="2").report_json()
    with pytest.raises(CliProtocolError):
        make_client(base_env, FAKE_CLI_REPORT_JSON='{"silenced": {}}').report_json()
    with pytest.raises(CliProtocolError):
        make_client(base_env, FAKE_CLI_INVALID_JSON="1").report_json()


def test_report_json_unidentified_phone_has_unknown_sections(base_env):
    payload = '{"identified": false, "packages": {}, "silenced": {}}'
    journal = make_client(base_env, FAKE_CLI_REPORT_JSON=payload).report_json()
    assert journal.identified is False


def test_bisect_steps_get_five_minutes(monkeypatch):
    seen: list[int] = []
    client = CliClient(("cleanyourphone",))

    def run(args, timeout=120):
        seen.append(timeout)
        return CliResult(tuple(args), 0, json.dumps(
            {"state": "idle", "testing": [], "remaining": 0, "steps_left": 0,
             "culprit": None, "pending": None, "together": []}), "")

    monkeypatch.setattr(client, "run", run)
    client.bisect("still-broken")
    client.bisect("status")
    assert seen == [300, 300]


def test_common_parses_rows(client, fake_log):
    data = client.common()
    assert fake_log.last_args() == ["--json", "common"]
    assert data.brand == "xiaomi" and data.sdk == 34 and data.tested_android is True
    assert len(data.rows) == 2
    row = data.rows[0]
    assert row.package == "com.google.android.apps.youtube.music"
    assert row.name == {"en": "YouTube Music", "es": "YouTube Music"}
    assert row.risk == "low"
    assert row.alternative["es"] == "Cualquier app de musica."
    assert data.rows[1].alternative is None
    client.common(include_all=True)
    assert fake_log.last_args() == ["--json", "common", "--all"]


def test_common_rejects_unknown_risk(base_env):
    bad = json.dumps(
        {
            "brand": "x",
            "sdk": 34,
            "tested_android": True,
            "rows": [
                {
                    "package": "a.b",
                    "name": {"en": "A", "es": "A"},
                    "what": {"en": "w", "es": "w"},
                    "breaks": {"en": "b", "es": "b"},
                    "risk": "yolo",
                    "alternative": None,
                }
            ],
        }
    )
    with pytest.raises(CliError):
        make_client(base_env, FAKE_CLI_COMMON_JSON=bad).common()


def test_common_exit_two_is_a_refusal_with_the_cli_message(base_env):
    with pytest.raises(CliRefused) as info:
        make_client(base_env, FAKE_CLI_COMMON_EXIT="2").common()
    assert "Android 5" in info.value.detail


def test_bisect_unsure_parses(base_env, fake_log):
    unsure = json.dumps(
        {
            "state": "unsure",
            "testing": [],
            "remaining": 2,
            "steps_left": 0,
            "culprit": None,
            "pending": None,
            "together": [],
            "dropped": {"kind": "disabled", "package": "a.b", "name": "Name"},
        }
    )
    client = make_client(base_env, FAKE_CLI_BISECT_JSON=unsure)
    state = client.bisect("status")
    assert state.state == "unsure" and state.culprit is None
    assert [d.package for d in state.dropped] == ["a.b"]
    assert state.dropped[0].name == "Name"
    client.bisect("restart")
    assert fake_log.last_args() == ["--json", "bisect", "restart"]
