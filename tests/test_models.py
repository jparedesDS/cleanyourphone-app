import dataclasses

import pytest

from cleanyourphone_app.domain.models import (
    CONNECT_EVENTS,
    AdsData,
    BisectState,
    ConnectEvent,
    Hint,
    ImportPlan,
    PlanData,
    PlanRow,
    ProbeData,
    RebootResult,
    RecheckData,
)


def test_probe_from_dict_reads_the_cli_shape():
    probe = ProbeData.from_dict(
        {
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
            "documented_profiles": ["pixel-8-documented"],
            "auto_apply_profiles": ["pixel-8"],
            "reference_profiles": ["generic"],
        }
    )
    assert probe.brand == "Google"
    assert probe.model == "Pixel 8"
    assert probe.sdk == 34
    assert probe.managed is False
    assert probe.users == 1
    assert probe.battery == {"level": 80}
    assert probe.profiles == ("pixel-8",)
    assert probe.documented_profiles == ("pixel-8-documented",)
    assert probe.auto_apply_profiles == ("pixel-8",)
    assert probe.reference_profiles == ("generic",)


def test_probe_from_dict_treats_missing_profile_lists_as_empty():
    probe = ProbeData.from_dict(
        {
            "brand": "Google",
            "model": "Pixel 8",
            "device": "shiba",
            "android": "14",
            "sdk": 34,
            "build": "AP1A.240505.004",
            "fingerprint": "fp",
            "managed": None,
            "users": None,
            "is_tv": False,
            "battery": {},
        }
    )
    assert probe.profiles == ()
    assert probe.auto_apply_profiles == ()
    assert probe.managed is None
    assert probe.users is None


def test_plan_from_dict_reads_profile_and_rows():
    plan = PlanData.from_dict(
        {
            "profile": {"id": "pixel-8", "brand": "Google"},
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
    )
    assert plan.profile_id == "pixel-8"
    assert plan.match is True
    assert plan.verification == "device"
    assert plan.auto_apply is True
    assert plan.rows == (
        PlanRow(
            action="DISABLE",
            package="com.google.android.apps.wellbeing",
            why="unused",
            breaks="Digital Wellbeing",
            reason="",
        ),
    )


def test_plan_row_defaults_missing_text_fields():
    row = PlanRow.from_dict({"action": "KEEP", "package": "com.example.keep"})
    assert row.why == ""
    assert row.breaks == ""
    assert row.reason == ""


def test_probe_device_key_is_optional_and_lenient():
    assert ProbeData.from_dict(probe_payload()).device_key == ""
    assert ProbeData.from_dict(probe_payload(device_key=None)).device_key == ""
    assert ProbeData.from_dict(probe_payload(device_key=7)).device_key == ""
    assert ProbeData.from_dict(probe_payload(device_key="abc123")).device_key == "abc123"


def probe_payload(**overrides):
    payload = {
        "brand": "Google",
        "model": "Pixel 8",
        "device": "shiba",
        "android": "14",
        "sdk": 34,
        "build": "AP1A.240505.004",
        "fingerprint": "fp",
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
        "profile": {"id": "pixel-8"},
        "match": True,
        "verification": "device",
        "auto_apply": True,
        "rows": [],
    }
    payload.update(overrides)
    return payload


def test_probe_rejects_a_scalar_string_where_a_profile_list_is_expected():
    with pytest.raises(ValueError, match="profiles"):
        ProbeData.from_dict(probe_payload(profiles="pixel-8"))


def test_probe_rejects_non_string_profile_ids():
    with pytest.raises(ValueError, match="profiles"):
        ProbeData.from_dict(probe_payload(profiles=["pixel-8", 3]))


def test_probe_rejects_empty_profile_ids():
    with pytest.raises(ValueError, match="profiles"):
        ProbeData.from_dict(probe_payload(auto_apply_profiles=[""]))


def test_probe_never_turns_null_text_into_the_string_none():
    probe = ProbeData.from_dict(probe_payload(brand=None, build=None))
    assert probe.brand == ""
    assert probe.build == ""


def test_probe_normalizes_empty_managed_to_unknown():
    assert ProbeData.from_dict(probe_payload(managed="")).managed is None


def test_probe_keeps_null_managed_unknown():
    assert ProbeData.from_dict(probe_payload(managed=None)).managed is None


@pytest.mark.parametrize("managed", ["false", "no", 0, 1])
def test_probe_rejects_a_non_boolean_managed_value(managed):
    with pytest.raises(ValueError, match="managed"):
        ProbeData.from_dict(probe_payload(managed=managed))


def test_probe_requires_is_tv():
    payload = probe_payload()
    payload.pop("is_tv")
    with pytest.raises(ValueError, match="is_tv"):
        ProbeData.from_dict(payload)


@pytest.mark.parametrize("is_tv", ["false", "true", 0, 1, None])
def test_probe_requires_a_boolean_is_tv(is_tv):
    with pytest.raises(ValueError, match="is_tv"):
        ProbeData.from_dict(probe_payload(is_tv=is_tv))


@pytest.mark.parametrize("sdk", ["34", 34.0, True, -1])
def test_probe_requires_an_integer_sdk(sdk):
    with pytest.raises(ValueError, match="sdk"):
        ProbeData.from_dict(probe_payload(sdk=sdk))


def test_probe_defaults_a_missing_sdk_to_zero():
    payload = probe_payload()
    payload.pop("sdk")
    assert ProbeData.from_dict(payload).sdk == 0
    assert ProbeData.from_dict(probe_payload(sdk=None)).sdk == 0
    assert ProbeData.from_dict(probe_payload(sdk="")).sdk == 0


@pytest.mark.parametrize("users", ["1", 1.0, True, -1])
def test_probe_requires_an_integer_user_count(users):
    with pytest.raises(ValueError, match="users"):
        ProbeData.from_dict(probe_payload(users=users))


def test_probe_accepts_unknown_users():
    assert ProbeData.from_dict(probe_payload(users=None)).users is None
    assert ProbeData.from_dict(probe_payload(users="")).users is None


def test_probe_rejects_a_non_object_battery():
    with pytest.raises(ValueError, match="battery"):
        ProbeData.from_dict(probe_payload(battery=[]))
    assert ProbeData.from_dict(probe_payload(battery=None)).battery == {}


def test_plan_requires_a_boolean_match():
    with pytest.raises(ValueError, match="match"):
        PlanData.from_dict(plan_payload(match="yes"))


def test_plan_requires_match_to_be_present():
    payload = plan_payload()
    payload.pop("match")
    with pytest.raises(ValueError, match="match"):
        PlanData.from_dict(payload)


def test_plan_requires_a_non_empty_profile_id():
    with pytest.raises(ValueError, match="profile"):
        PlanData.from_dict(plan_payload(profile={"id": ""}))


def test_plan_rejects_a_missing_profile_id():
    with pytest.raises(ValueError, match="profile"):
        PlanData.from_dict(plan_payload(profile={}))


def test_plan_rejects_a_non_object_profile():
    with pytest.raises(ValueError, match="profile"):
        PlanData.from_dict(plan_payload(profile="pixel-8"))


def test_plan_requires_boolean_auto_apply():
    with pytest.raises(ValueError, match="auto_apply"):
        PlanData.from_dict(plan_payload(auto_apply="yes"))


def test_plan_rejects_rows_that_are_not_a_list():
    with pytest.raises(ValueError, match="rows"):
        PlanData.from_dict(plan_payload(rows={}))


def test_plan_row_requires_an_action_and_package():
    with pytest.raises(ValueError, match="action"):
        PlanRow.from_dict({"action": "", "package": "pkg"})
    with pytest.raises(ValueError, match="package"):
        PlanRow.from_dict({"action": "DISABLE", "package": ""})


def test_plan_row_never_turns_null_text_into_the_string_none():
    row = PlanRow.from_dict(
        {"action": "DISABLE", "package": "pkg", "why": None, "breaks": None}
    )
    assert row.why == ""
    assert row.breaks == ""


PAIRING_PAYLOAD = "WIFI:T:ADB;S:cyp-AbCd1234;P:s3cretPwd9;;"


def _grid(size=21):
    return [[(x + y) % 2 for x in range(size)] for y in range(size)]


def _event(code="waiting_scan", **extra):
    return {"event": code, "message": "A message.", "next": "", **extra}


def test_connect_events_are_exactly_the_contract_codes():
    assert CONNECT_EVENTS == {
        "adb_missing",
        "adb_too_old",
        "multiple_devices",
        "choose_method",
        "connected",
        "qr",
        "waiting_scan",
        "paired",
        "mdns_unavailable",
        "pair_failed",
        "connect_failed",
        "usb_waiting",
        "usb_unauthorized",
        "usb_offline",
        "usb_no_permission",
        "usb_debugging_off",
        "usb_driver_missing",
        "usb_not_seen",
        "code_waiting",
        "code_invalid",
        "timeout",
        "interrupted",
    }


def test_connect_event_reads_a_plain_event():
    event = ConnectEvent.from_dict(
        {"event": "usb_unauthorized", "message": "Allow it.", "next": "Tap Allow."}
    )
    assert event.event == "usb_unauthorized"
    assert event.message == "Allow it."
    assert event.next == "Tap Allow."
    assert event.serial is None
    assert event.transport is None
    assert event.model is None
    assert event.modules is None
    assert event.devices == ()


def test_connect_event_reads_the_connected_fields():
    event = ConnectEvent.from_dict(
        _event(
            "connected", serial="192.0.2.20:5555", transport="wifi", model="Pixel_8"
        )
    )
    assert event.serial == "192.0.2.20:5555"
    assert event.transport == "wifi"
    assert event.model == "Pixel_8"


def test_connect_event_treats_a_missing_next_as_empty_text():
    event = ConnectEvent.from_dict({"event": "paired", "message": "Paired."})
    assert event.next == ""


def test_connect_event_keeps_the_qr_modules_as_nested_tuples():
    event = ConnectEvent.from_dict(
        _event("qr", payload=PAIRING_PAYLOAD, modules=_grid(21), page=None)
    )
    assert isinstance(event.modules, tuple)
    assert len(event.modules) == 21
    assert all(isinstance(row, tuple) and len(row) == 21 for row in event.modules)
    assert event.modules[0][:3] == (0, 1, 0)


def test_connect_event_drops_the_pairing_payload():
    event = ConnectEvent.from_dict(
        _event("qr", payload=PAIRING_PAYLOAD, modules=_grid(), page="C:/x/connect.html")
    )
    assert not hasattr(event, "payload")
    assert "payload" not in {field.name for field in dataclasses.fields(event)}
    assert "s3cretPwd9" not in repr(event)
    assert "s3cretPwd9" not in repr(dataclasses.asdict(event))


def test_connect_event_reads_the_device_choices():
    devices = [
        {"serial": "R5CT1", "model": "Pixel_8", "transport": "usb"},
        {"serial": "192.0.2.20:5555", "model": "SM_S918B", "transport": "wifi"},
    ]
    event = ConnectEvent.from_dict(_event("multiple_devices", devices=devices))
    assert event.devices == tuple(devices)
    assert all(isinstance(device, dict) for device in event.devices)


def test_connect_event_is_frozen():
    event = ConnectEvent.from_dict(_event())
    with pytest.raises(dataclasses.FrozenInstanceError):
        event.event = "paired"


@pytest.mark.parametrize("code", sorted(CONNECT_EVENTS))
def test_connect_event_accepts_every_contract_code(code):
    assert ConnectEvent.from_dict(_event(code)).event == code


@pytest.mark.parametrize("code", ["", "nope", "QR", "adb_missing ", None, 7])
def test_connect_event_rejects_an_unknown_event_code(code):
    with pytest.raises(ValueError):
        ConnectEvent.from_dict(_event(code))


def test_connect_event_rejects_a_missing_event_or_message():
    with pytest.raises(ValueError):
        ConnectEvent.from_dict({"message": "No event.", "next": ""})
    with pytest.raises(ValueError):
        ConnectEvent.from_dict({"event": "paired", "next": ""})


@pytest.mark.parametrize("payload", [None, [], "paired", 3, [_event()]])
def test_connect_event_rejects_a_non_object(payload):
    with pytest.raises(ValueError):
        ConnectEvent.from_dict(payload)


@pytest.mark.parametrize(
    "modules",
    [
        [[0, 1, 0], [1, 0, 1]],  # not square: 2 rows of 3
        [[0, 1], [1, 0], [0, 0]],  # not square: 3 rows of 2
        [[0, 1, 0], [1, 0], [0, 0, 1]],  # ragged
        [],  # empty
        [[]],  # 1 row of 0 columns
        "0101",  # not a list
        [[0, 2], [1, 0]],  # not 0/1
        [[0, "1"], [1, 0]],  # a string is not a module
        [[0, True], [1, 0]],  # a bool is not a module
        [[0, 1.0], [1, 0]],  # a float is not a module
        [[0, None], [1, 0]],
        [0, 1],  # rows must be lists
    ],
)
def test_connect_event_rejects_bad_modules(modules):
    with pytest.raises(ValueError):
        ConnectEvent.from_dict(_event("qr", payload=PAIRING_PAYLOAD, modules=modules))


@pytest.mark.parametrize(
    "extra",
    [
        {"serial": 5},
        {"transport": ["usb"]},
        {"model": 1.5},
        {"devices": "R5CT1"},
        {"devices": ["R5CT1"]},
        {"devices": [{"model": "Pixel_8", "transport": "usb"}]},
    ],
)
def test_connect_event_rejects_badly_typed_fields(extra):
    with pytest.raises(ValueError):
        ConnectEvent.from_dict(_event("connected", **extra))


def test_connect_event_errors_never_echo_the_line():
    for payload in (
        _event("qr", payload=PAIRING_PAYLOAD, modules=[[0, 1], [1]]),
        _event("qr", payload=PAIRING_PAYLOAD, modules=[[0, 7], [1, 0]]),
        _event("s3cretPwd9", payload=PAIRING_PAYLOAD),
        {"event": "paired", "message": PAIRING_PAYLOAD, "serial": 9},
    ):
        with pytest.raises(ValueError) as caught:
            ConnectEvent.from_dict(payload)
        assert "s3cretPwd9" not in str(caught.value)
        assert "WIFI" not in str(caught.value)


def test_connect_event_repr_hides_serial_modules_and_devices():
    event = ConnectEvent(
        "qr", "m", "", serial="SERIALX", modules=((1, 0), (0, 1)),
        devices=({"serial": "SERIALY"},),
    )
    text = repr(event)
    assert "SERIALX" not in text and "SERIALY" not in text
    assert "modules" not in text


# --- wave A models -----------------------------------------------------------

ADS = {
    "brand": "xiaomi",
    "sdk": 34,
    "silence_supported": False,
    "future_key": 1,
    "rows": [{"package": "a.b", "kind": "ads", "action": "silence", "name": "N", "what": "w", "breaks": "b", "extra": 1}],
    "guides": [{"brand": "xiaomi", "title": "T", "steps": ["s1"], "open": [{"package": "a.b", "screen": "notifications"}]}],
}


def test_ads_from_dict_and_unknown_keys_ignored():
    data = AdsData.from_dict(ADS)
    assert data.rows[0].action == "silence"
    assert data.guides[0].open[0].screen == "notifications"
    assert data.silence_supported is False


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(sdk="34"),
        lambda d: d.update(silence_supported="yes"),
        lambda d: d.update(rows="x"),
        lambda d: d["rows"][0].update(action=3),
        lambda d: d["guides"][0]["open"][0].update(screen=None),
        lambda d: d["guides"][0].update(steps=[1]),
    ],
)
def test_ads_rejects_bad_types(mutate):
    import copy

    payload = copy.deepcopy(ADS)
    mutate(payload)
    with pytest.raises(ValueError):
        AdsData.from_dict(payload)


def test_ads_errors_never_echo_values():
    payload = {**ADS, "sdk": "SECRET-VALUE"}
    with pytest.raises(ValueError) as info:
        AdsData.from_dict(payload)
    assert "SECRET-VALUE" not in str(info.value)


def test_bisect_state_parses_found_and_idle():
    found = BisectState.from_dict(
        {
            "state": "found",
            "testing": [],
            "remaining": 1,
            "steps_left": 1,
            "culprit": {"kind": "silenced", "package": "a.b", "name": "N"},
            "pending": None,
            "together": [{"kind": "disabled", "package": "c.d"}],
        }
    )
    assert found.culprit.kind == "silenced"
    assert found.together[0].package == "c.d"
    idle = BisectState.from_dict(
        {"state": "idle", "testing": [], "remaining": 0, "steps_left": 0, "culprit": None, "pending": None, "together": []}
    )
    assert idle.culprit is None and idle.pending is None


def test_bisect_state_keeps_pending_answer():
    state = BisectState.from_dict(
        {"state": "testing", "testing": [], "remaining": 2, "steps_left": 2, "culprit": None, "pending": "fixed", "together": []}
    )
    assert state.pending == "fixed"


@pytest.mark.parametrize(
    "patch",
    [
        {"state": "weird"},
        {"remaining": -1},
        {"steps_left": "3"},
        {"culprit": {"kind": "disabled"}},
        {"testing": [{"kind": "disabled"}]},
        {"pending": 3},
    ],
)
def test_bisect_state_rejects_bad_values(patch):
    base = {"state": "testing", "testing": [], "remaining": 1, "steps_left": 1, "culprit": None, "pending": None, "together": []}
    with pytest.raises(ValueError):
        BisectState.from_dict({**base, **patch})


def test_recheck_from_dict():
    data = RecheckData.from_dict(
        {
            "reenabled": ["a.b"],
            "unsilenced": ["c.d"],
            "protected_now": [{"package": "e.f", "reason": "r"}],
            "fingerprint_changed": True,
            "bisect_in_progress": True,
            "more": 1,
        }
    )
    assert data.unsilenced == ("c.d",) and data.bisect_in_progress
    with pytest.raises(ValueError):
        RecheckData.from_dict({"reenabled": [], "unsilenced": [], "protected_now": [], "fingerprint_changed": True})
    with pytest.raises(ValueError):
        RecheckData.from_dict({"reenabled": [3], "unsilenced": [], "protected_now": [], "fingerprint_changed": True, "bisect_in_progress": False})


def test_import_plan_from_dict():
    plan = ImportPlan.from_dict(
        {"rows": [{"package": "a.b", "kind": "silenced", "why": "w", "installed": False, "blocked": None}]}
    )
    assert plan.rows[0].installed is False and plan.rows[0].blocked is None
    with pytest.raises(ValueError):
        ImportPlan.from_dict({"rows": [{"package": "a.b", "kind": "silenced", "why": "w", "installed": "no"}]})


def test_reboot_result_from_dict():
    ok = RebootResult.from_dict(
        {"status": "ok", "message": "m", "next": None, "checks": [{"check": "Device", "status": "PASS", "detail": "d"}]}
    )
    assert ok.next is None and ok.checks[0].status == "PASS"
    off = RebootResult.from_dict({"status": "wifi_dropped", "message": "m", "next": "n", "checks": []})
    assert off.next == "n" and off.checks == ()
    with pytest.raises(ValueError):
        RebootResult.from_dict({"status": 3, "message": "m"})
    with pytest.raises(ValueError):
        RebootResult.from_dict({"status": "ok", "message": "m", "checks": [{"check": "", "status": "PASS"}]})


def test_connect_event_hints():
    base = {"event": "connected", "message": "ok", "next": ""}
    assert ConnectEvent.from_dict(base).hints == ()
    event = ConnectEvent.from_dict(
        {**base, "hints": [{"code": "xiaomi_security_settings", "message": "m", "next": "n"}]}
    )
    assert event.hints == (Hint("xiaomi_security_settings", "m", "n"),)
    with pytest.raises(ValueError):
        ConnectEvent.from_dict({**base, "hints": "x"})
    with pytest.raises(ValueError):
        ConnectEvent.from_dict({**base, "hints": [{"message": "m"}]})


def test_ads_drops_unknown_actions_and_screens_with_counts():
    import copy

    payload = copy.deepcopy(ADS)
    payload["rows"].append(
        {"package": "x.y", "kind": "ads", "action": "uninstall", "name": "Bad"}
    )
    payload["guides"][0]["open"].append({"package": "x.y", "screen": "web"})
    data = AdsData.from_dict(payload)
    assert [row.package for row in data.rows] == ["a.b"]
    assert data.dropped_rows == 1
    assert len(data.guides[0].open) == 1 and data.guides[0].dropped_open == 1


def test_import_row_unknown_kind_is_unsupported():
    plan = ImportPlan.from_dict(
        {"rows": [{"package": "a.b", "kind": "hidden", "why": "w", "installed": True}]}
    )
    assert plan.rows[0].kind == "unsupported"


def test_reboot_unknown_status_maps_to_unknown():
    result = RebootResult.from_dict({"status": "rebooting", "message": "m", "next": "n"})
    assert (result.status, result.message, result.next) == ("unknown", "m", "n")


def test_bisect_unknown_change_kind_is_a_placeholder_not_a_parse_error():
    state = BisectState.from_dict(
        {"state": "testing",
         "testing": [{"kind": "frozen", "package": "a.b"},
                     {"kind": "disabled", "package": "c.d"}],
         "remaining": 2, "steps_left": 2,
         "culprit": {"kind": "frozen", "package": "a.b", "name": ""},
         "pending": None, "together": [{"kind": 7, "package": "e.f"}]}
    )
    assert [item.kind for item in state.testing] == ["unknown", "disabled"]
    assert state.culprit.kind == "unknown"
    assert state.together[0].kind == "unknown"
