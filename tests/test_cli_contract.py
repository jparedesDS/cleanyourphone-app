import os
import threading

import pytest

from cleanyourphone_app.domain.models import ConnectEvent
from cleanyourphone_app.services.cli import CliClient

CLI = os.environ.get("CLEANYOURPHONE_CLI")


@pytest.mark.skipif(
    not CLI,
    reason="set CLEANYOURPHONE_CLI to the frozen cleanyourphone sidecar",
)
def test_frozen_sidecar_reports_the_pinned_version():
    client = CliClient([CLI])
    assert client.version() == "CleanYourPhone 0.3.4"


def _sidecar_has_connect() -> bool:
    if not CLI:
        return False
    try:
        return CliClient([CLI]).version() >= "CleanYourPhone 0.4"
    except Exception:
        return False


@pytest.mark.skipif(
    not _sidecar_has_connect(),
    reason="needs a frozen cleanyourphone sidecar of 0.4.0 or newer (has `connect`)",
)
def test_connect_json_without_adb_emits_a_parsable_adb_missing_and_exits_2(tmp_path):
    client = CliClient([CLI], env={"ADB": str(tmp_path / "no-adb-here")})
    events: list[ConnectEvent] = []
    code = client.connect("usb", events.append, threading.Event(), timeout=60)
    assert code == 2
    assert [event.event for event in events] == ["adb_missing"]
