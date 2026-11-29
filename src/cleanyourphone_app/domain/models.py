"""Immutable models for the JSON returned by the CleanYourPhone CLI.

The CLI is treated as a typed external process. ``from_dict`` is deliberately
strict about the fields the app makes decisions with, so a malformed or
unexpected sidecar response fails closed instead of producing plausible data.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

_MISSING = object()


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be a JSON object")
    return value


def _text(
    payload: Mapping[str, Any],
    key: str,
    label: str,
    *,
    required: bool = False,
) -> str:
    value = payload.get(key, _MISSING)
    if value is _MISSING or value is None:
        if required:
            raise ValueError(f"{label} must be a non-empty string")
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    if required and not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _required_bool(payload: Mapping[str, Any], key: str, label: str) -> bool:
    if key not in payload:
        raise ValueError(f"{label} is required")
    value = payload[key]
    if not isinstance(value, bool):
        raise ValueError(f"{label} must be a boolean")
    return value


def _optional_bool(payload: Mapping[str, Any], key: str, label: str) -> bool | None:
    value = payload.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, bool):
        raise ValueError(f"{label} must be true, false or null")
    return value


def _sdk(payload: Mapping[str, Any]) -> int:
    if "sdk" not in payload:
        return 0
    value = payload["sdk"]
    if value is None or value == "":
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("probe.sdk must be an integer")
    if value < 0:
        raise ValueError("probe.sdk must not be negative")
    return value


def _optional_int(payload: Mapping[str, Any], key: str, label: str) -> int | None:
    value = payload.get(key)
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be an integer or null")
    if value < 0:
        raise ValueError(f"{label} must not be negative")
    return value


def _profile_ids(value: Any, label: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError(f"{label} must be a list of profile ids")
    profile_ids: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{label}[{index}] must be a non-empty string")
        profile_ids.append(item)
    return tuple(profile_ids)


def _battery(value: Any) -> dict:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("probe.battery must be a JSON object")
    return dict(value)


@dataclass(frozen=True)
class ProbeData:
    brand: str
    model: str
    device: str
    android: str
    sdk: int
    build: str
    fingerprint: str
    managed: bool | None
    users: int | None
    is_tv: bool
    battery: dict
    profiles: tuple[str, ...] = ()
    documented_profiles: tuple[str, ...] = ()
    auto_apply_profiles: tuple[str, ...] = ()
    reference_profiles: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ProbeData:
        """Build a probe from the CLI payload, ignoring fields the app does not use."""
        payload = _mapping(payload, "probe")
        return cls(
            brand=_text(payload, "brand", "probe.brand"),
            model=_text(payload, "model", "probe.model"),
            device=_text(payload, "device", "probe.device"),
            android=_text(payload, "android", "probe.android"),
            sdk=_sdk(payload),
            build=_text(payload, "build", "probe.build"),
            fingerprint=_text(payload, "fingerprint", "probe.fingerprint"),
            managed=_optional_bool(payload, "managed", "probe.managed"),
            users=_optional_int(payload, "users", "probe.users"),
            is_tv=_required_bool(payload, "is_tv", "probe.is_tv"),
            battery=_battery(payload.get("battery")),
            profiles=_profile_ids(payload.get("profiles"), "probe.profiles"),
            documented_profiles=_profile_ids(
                payload.get("documented_profiles"), "probe.documented_profiles"
            ),
            auto_apply_profiles=_profile_ids(
                payload.get("auto_apply_profiles"), "probe.auto_apply_profiles"
            ),
            reference_profiles=_profile_ids(
                payload.get("reference_profiles"), "probe.reference_profiles"
            ),
        )


@dataclass(frozen=True)
class PlanRow:
    action: str
    package: str
    why: str = ""
    breaks: str = ""
    reason: str = ""

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> PlanRow:
        payload = _mapping(payload, "plan row")
        return cls(
            action=_text(payload, "action", "plan row action", required=True),
            package=_text(payload, "package", "plan row package", required=True),
            why=_text(payload, "why", "plan row why"),
            breaks=_text(payload, "breaks", "plan row breaks"),
            reason=_text(payload, "reason", "plan row reason"),
        )


@dataclass(frozen=True)
class PlanData:
    profile_id: str
    match: bool
    verification: str
    auto_apply: bool
    rows: tuple[PlanRow, ...] = ()

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> PlanData:
        payload = _mapping(payload, "plan")
        profile = _mapping(payload.get("profile"), "plan.profile")
        profile_id = _text(profile, "id", "plan.profile.id", required=True)

        rows_value = payload.get("rows")
        if rows_value is None:
            rows_value = []
        if not isinstance(rows_value, (list, tuple)):
            raise ValueError("plan.rows must be a list")

        return cls(
            profile_id=profile_id,
            match=_required_bool(payload, "match", "plan.match"),
            verification=_text(payload, "verification", "plan.verification"),
            auto_apply=_required_bool(payload, "auto_apply", "plan.auto_apply"),
            rows=tuple(PlanRow.from_dict(row) for row in rows_value),
        )


# The event codes `cleanyourphone --json connect` can emit. This list is the
# contract shared by the CLI, the skill and the app: an unknown code means the
# sidecar and the app disagree, so it is rejected instead of guessed at.
CONNECT_EVENTS: frozenset[str] = frozenset(
    {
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
)


def _optional_text(payload: Mapping[str, Any], key: str, label: str) -> str | None:
    value = payload.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string or null")
    return value


def _qr_modules(value: Any) -> tuple[tuple[int, ...], ...] | None:
    """Validate the QR matrix: a non-empty square grid of 0/1 integers."""
    if value is None:
        return None
    if not isinstance(value, (list, tuple)) or not value:
        raise ValueError("connect event modules must be a non-empty list of rows")
    size = len(value)
    rows: list[tuple[int, ...]] = []
    for row in value:
        if not isinstance(row, (list, tuple)) or len(row) != size:
            raise ValueError("connect event modules must be a square grid")
        for cell in row:
            if isinstance(cell, bool) or not isinstance(cell, int) or cell not in (0, 1):
                raise ValueError("connect event modules may only contain 0 and 1")
        rows.append(tuple(row))
    return tuple(rows)


def _connect_devices(value: Any) -> tuple[dict, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise ValueError("connect event devices must be a list")
    devices: list[dict] = []
    for index, item in enumerate(value):
        device = _mapping(item, f"connect event devices[{index}]")
        _text(device, "serial", f"connect event devices[{index}].serial", required=True)
        devices.append(dict(device))
    return tuple(devices)


@dataclass(frozen=True)
class ConnectEvent:
    """One state change reported by `cleanyourphone --json connect`.

    The `qr` event on the wire also carries ``payload``, which holds the
    one-time pairing password. It is deliberately not a field here: this object
    is passed around, logged and shown, so the secret is dropped at the door.
    The QR is drawn from ``modules`` instead. Note that the module matrix
    itself encodes the password, so ``modules`` (like ``serial`` and
    ``devices``) is kept out of ``repr``.
    """

    event: str
    message: str
    next: str
    serial: str | None = field(default=None, repr=False)
    transport: str | None = None
    model: str | None = None
    modules: tuple[tuple[int, ...], ...] | None = field(default=None, repr=False)
    devices: tuple[dict, ...] = field(default=(), repr=False)

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ConnectEvent:
        """Build an event from one NDJSON object.

        Error messages name the offending field but never echo its value, so a
        rejected line cannot leak the pairing password into a log or a dialog.
        """
        payload = _mapping(payload, "connect event")
        event = _text(payload, "event", "connect event 'event'", required=True)
        if event not in CONNECT_EVENTS:
            raise ValueError("connect event 'event' is not a known event code")
        return cls(
            event=event,
            message=_text(payload, "message", "connect event 'message'", required=True),
            next=_text(payload, "next", "connect event 'next'"),
            serial=_optional_text(payload, "serial", "connect event 'serial'"),
            transport=_optional_text(payload, "transport", "connect event 'transport'"),
            model=_optional_text(payload, "model", "connect event 'model'"),
            modules=_qr_modules(payload.get("modules")),
            devices=_connect_devices(payload.get("devices")),
        )
