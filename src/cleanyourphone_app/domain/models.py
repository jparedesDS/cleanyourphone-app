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


def _device_key(value: Any) -> str:
    """The optional ``device_key``; anything but a non-empty string means unknown."""
    return value.strip() if isinstance(value, str) else ""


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
    # Hash of the phone's identity from newer CLIs; empty when not reported.
    device_key: str = ""
    # Owner storage open since the last restart; None when the CLI cannot say.
    unlocked: bool | None = None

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
            device_key=_device_key(payload.get("device_key")),
            unlocked=_optional_bool(payload, "unlocked", "probe.unlocked"),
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


@dataclass(frozen=True)
class Hint:
    """A brand-specific tip from `doctor` or `connect`."""

    code: str
    message: str
    next: str

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any], label: str = "hint") -> Hint:
        payload = _mapping(payload, label)
        return cls(
            code=_text(payload, "code", f"{label} code", required=True),
            message=_text(payload, "message", f"{label} message", required=True),
            next=_text(payload, "next", f"{label} next"),
        )


def _hint_items(value: Any) -> list:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ValueError("connect event hints must be a list")
    return list(value)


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
    hints: tuple[Hint, ...] = ()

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
            hints=tuple(
                Hint.from_dict(item, f"connect event hints[{index}]")
                for index, item in enumerate(_hint_items(payload.get("hints")))
            ),
        )


# ---------------------------------------------------------------------------
# Wave A: ads, silence, bisect, recheck, import, reboot
# ---------------------------------------------------------------------------


def _list(value: Any, label: str) -> list:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{label} must be a list")
    return list(value)


def _int(payload: Mapping[str, Any], key: str, label: str) -> int:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be an integer")
    if value < 0:
        raise ValueError(f"{label} must not be negative")
    return value


def _choice(
    payload: Mapping[str, Any], key: str, label: str, allowed: tuple[str, ...]
) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"{label} is not a known value")
    return value


def _known_or(
    payload: Mapping[str, Any],
    key: str,
    label: str,
    allowed: tuple[str, ...],
    fallback: str,
) -> str:
    """A string from ``allowed``, else ``fallback`` for a newer CLI's value."""
    value = payload.get(key)
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    return value if value in allowed else fallback


def _texts(value: Any, label: str) -> tuple[str, ...]:
    items = _list(value, label)
    for index, item in enumerate(items):
        if not isinstance(item, str):
            raise ValueError(f"{label}[{index}] must be a string")
    return tuple(items)


def _package_list(value: Any, label: str) -> tuple[str, ...]:
    items = _texts(value, label)
    for index, item in enumerate(items):
        if not item.strip():
            raise ValueError(f"{label}[{index}] must be a non-empty string")
    return items


@dataclass(frozen=True)
class AdsRow:
    package: str
    kind: str
    action: str
    name: str
    what: str = ""
    breaks: str = ""

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> AdsRow:
        payload = _mapping(payload, "ads row")
        return cls(
            package=_text(payload, "package", "ads row package", required=True),
            kind=_text(payload, "kind", "ads row kind"),
            action=_choice(payload, "action", "ads row action", ("disable", "silence")),
            name=_text(payload, "name", "ads row name", required=True),
            what=_text(payload, "what", "ads row what"),
            breaks=_text(payload, "breaks", "ads row breaks"),
        )


@dataclass(frozen=True)
class AdsOpen:
    package: str
    screen: str

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any], label: str) -> AdsOpen:
        payload = _mapping(payload, label)
        return cls(
            package=_text(payload, "package", f"{label} package", required=True),
            screen=_choice(payload, "screen", f"{label} screen", ("app", "notifications")),
        )


@dataclass(frozen=True)
class AdsGuide:
    brand: str
    title: str
    steps: tuple[str, ...] = ()
    open: tuple[AdsOpen, ...] = ()
    dropped_open: int = 0

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> AdsGuide:
        payload = _mapping(payload, "ads guide")
        opens: list[AdsOpen] = []
        dropped = 0
        for index, item in enumerate(_list(payload.get("open"), "ads guide open")):
            label = f"ads guide open[{index}]"
            screen = _mapping(item, label).get("screen")
            if isinstance(screen, str) and screen not in ("app", "notifications"):
                dropped += 1  # a screen this app cannot open: never guess
                continue
            opens.append(AdsOpen.from_dict(item, label))
        return cls(
            brand=_text(payload, "brand", "ads guide brand"),
            title=_text(payload, "title", "ads guide title", required=True),
            steps=_texts(payload.get("steps"), "ads guide steps"),
            open=tuple(opens),
            dropped_open=dropped,
        )


@dataclass(frozen=True)
class AdsData:
    brand: str
    sdk: int
    silence_supported: bool
    rows: tuple[AdsRow, ...] = ()
    guides: tuple[AdsGuide, ...] = ()
    dropped_rows: int = 0

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> AdsData:
        payload = _mapping(payload, "ads")
        rows: list[AdsRow] = []
        dropped = 0
        for item in _list(payload.get("rows"), "ads rows"):
            action = _mapping(item, "ads row").get("action")
            if isinstance(action, str) and action not in ("disable", "silence"):
                dropped += 1  # an action this app does not know is never offered
                continue
            rows.append(AdsRow.from_dict(item))
        return cls(
            brand=_text(payload, "brand", "ads brand"),
            sdk=_int(payload, "sdk", "ads sdk"),
            silence_supported=_required_bool(
                payload, "silence_supported", "ads silence_supported"
            ),
            rows=tuple(rows),
            guides=tuple(
                AdsGuide.from_dict(g) for g in _list(payload.get("guides"), "ads guides")
            ),
            dropped_rows=dropped,
        )


_CHANGE_KINDS = ("disabled", "silenced")
# A change kind a newer CLI may report that this app does not know. The item
# is still shown, as a change the app cannot describe or act on.
UNKNOWN_CHANGE_KIND = "unknown"


def _change_kind(payload: Mapping[str, Any]) -> str:
    value = payload.get("kind")
    return value if value in _CHANGE_KINDS else UNKNOWN_CHANGE_KIND


@dataclass(frozen=True)
class BisectItem:
    kind: str
    package: str

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any], label: str) -> BisectItem:
        payload = _mapping(payload, label)
        return cls(
            kind=_change_kind(payload),
            package=_text(payload, "package", f"{label} package", required=True),
        )


@dataclass(frozen=True)
class BisectCulprit:
    kind: str
    package: str
    name: str

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> BisectCulprit:
        payload = _mapping(payload, "bisect culprit")
        return cls(
            kind=_change_kind(payload),
            package=_text(payload, "package", "bisect culprit package", required=True),
            name=_text(payload, "name", "bisect culprit name"),
        )


BISECT_STATES = ("idle", "testing", "found", "not_caused", "aborted", "unsure")


def _dropped(value: Any) -> tuple[BisectCulprit, ...]:
    if value is None:
        return ()
    items = value if isinstance(value, (list, tuple)) else [value]
    return tuple(BisectCulprit.from_dict(item) for item in items)


@dataclass(frozen=True)
class BisectState:
    state: str
    testing: tuple[BisectItem, ...] = ()
    remaining: int = 0
    steps_left: int = 0
    culprit: BisectCulprit | None = None
    pending: str | None = None
    together: tuple[BisectItem, ...] = ()
    # Wave B "unsure": suspects that can no longer be changed. The CLI sends
    # one object or null; a list is accepted too. Absent on an old sidecar.
    dropped: tuple[BisectCulprit, ...] = ()

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> BisectState:
        payload = _mapping(payload, "bisect")
        culprit = payload.get("culprit")
        return cls(
            state=_choice(payload, "state", "bisect state", BISECT_STATES),
            testing=tuple(
                BisectItem.from_dict(item, f"bisect testing[{index}]")
                for index, item in enumerate(_list(payload.get("testing"), "bisect testing"))
            ),
            remaining=_int(payload, "remaining", "bisect remaining"),
            steps_left=_int(payload, "steps_left", "bisect steps_left"),
            culprit=None if culprit is None else BisectCulprit.from_dict(culprit),
            pending=_optional_text(payload, "pending", "bisect pending"),
            together=tuple(
                BisectItem.from_dict(item, f"bisect together[{index}]")
                for index, item in enumerate(_list(payload.get("together"), "bisect together"))
            ),
            dropped=_dropped(payload.get("dropped")),
        )


@dataclass(frozen=True)
class ProtectedNow:
    package: str
    reason: str

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any], label: str) -> ProtectedNow:
        payload = _mapping(payload, label)
        return cls(
            package=_text(payload, "package", f"{label} package", required=True),
            reason=_text(payload, "reason", f"{label} reason"),
        )


@dataclass(frozen=True)
class RecheckData:
    reenabled: tuple[str, ...] = ()
    unsilenced: tuple[str, ...] = ()
    protected_now: tuple[ProtectedNow, ...] = ()
    fingerprint_changed: bool = False
    bisect_in_progress: bool = False

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> RecheckData:
        payload = _mapping(payload, "recheck")
        return cls(
            reenabled=_package_list(payload.get("reenabled"), "recheck reenabled"),
            unsilenced=_package_list(payload.get("unsilenced"), "recheck unsilenced"),
            protected_now=tuple(
                ProtectedNow.from_dict(item, f"recheck protected_now[{index}]")
                for index, item in enumerate(
                    _list(payload.get("protected_now"), "recheck protected_now")
                )
            ),
            fingerprint_changed=_required_bool(
                payload, "fingerprint_changed", "recheck fingerprint_changed"
            ),
            bisect_in_progress=_required_bool(
                payload, "bisect_in_progress", "recheck bisect_in_progress"
            ),
        )


@dataclass(frozen=True)
class ReportJournal:
    """The journal sections of ``report --json``: what this tool changed.

    ``packages`` are the packages the tool disabled and ``silenced`` the ones
    whose notification permission it revoked. ``identified`` is false when the
    CLI could not identify the phone; then both sections are unknown, not
    empty.
    """

    identified: bool
    packages: tuple[str, ...] = ()
    silenced: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ReportJournal:
        payload = _mapping(payload, "report")
        sections: dict[str, tuple[str, ...]] = {}
        for key in ("packages", "silenced"):
            value = payload.get(key)
            if value is None:
                sections[key] = ()
                continue
            section = _mapping(value, f"report {key}")
            for package in section:
                if not isinstance(package, str) or not package.strip():
                    raise ValueError(f"report {key} has an invalid package id")
            sections[key] = tuple(sorted(section))
        return cls(
            identified=_required_bool(payload, "identified", "report identified"),
            packages=sections["packages"],
            silenced=sections["silenced"],
        )


@dataclass(frozen=True)
class ImportRow:
    package: str
    kind: str
    why: str
    installed: bool
    blocked: str | None = None

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ImportRow:
        payload = _mapping(payload, "import row")
        return cls(
            package=_text(payload, "package", "import row package", required=True),
            # "unsupported" rows are shown but never actionable.
            kind=_known_or(
                payload, "kind", "import row kind", _CHANGE_KINDS, "unsupported"
            ),
            why=_text(payload, "why", "import row why"),
            installed=_required_bool(payload, "installed", "import row installed"),
            blocked=_optional_text(payload, "blocked", "import row blocked"),
        )


@dataclass(frozen=True)
class ImportPlan:
    rows: tuple[ImportRow, ...] = ()

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ImportPlan:
        payload = _mapping(payload, "import plan")
        return cls(
            rows=tuple(ImportRow.from_dict(r) for r in _list(payload.get("rows"), "import rows"))
        )


REBOOT_STATUSES = (
    "ok",
    "verify_failed",
    "offline",
    "unauthorized",
    "wifi_dropped",
    "timeout",
    "different_phone",  # CLI 0.6.0: another adb.device_key came back
    "locked",  # CLI 0.6.0: restarted, but not unlocked within --unlock-timeout
    "disconnected",  # CLI 0.6.0: restarted, then dropped off USB (not a lock)
)


@dataclass(frozen=True)
class RebootCheck:
    check: str
    status: str
    detail: str

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any], label: str) -> RebootCheck:
        payload = _mapping(payload, label)
        return cls(
            check=_text(payload, "check", f"{label} check", required=True),
            status=_text(payload, "status", f"{label} status", required=True),
            detail=_text(payload, "detail", f"{label} detail"),
        )


@dataclass(frozen=True)
class RebootResult:
    status: str
    message: str
    next: str | None = None
    checks: tuple[RebootCheck, ...] = ()

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> RebootResult:
        payload = _mapping(payload, "reboot")
        return cls(
            status=_known_or(
                payload, "status", "reboot status", REBOOT_STATUSES, "unknown"
            ),
            message=_text(payload, "message", "reboot message"),
            next=_optional_text(payload, "next", "reboot next"),
            checks=tuple(
                RebootCheck.from_dict(item, f"reboot checks[{index}]")
                for index, item in enumerate(_list(payload.get("checks"), "reboot checks"))
            ),
        )


# ---------------------------------------------------------------------------
# Wave B: common apps
# ---------------------------------------------------------------------------

COMMON_RISKS = ("low", "care", "expert")


def _localized(payload: Mapping[str, Any], key: str, label: str) -> dict[str, str]:
    """An {en, es} text dict; both languages must be non-empty strings."""
    value = _mapping(payload.get(key), label)
    out: dict[str, str] = {}
    for lang in ("en", "es"):
        text = value.get(lang)
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"{label}.{lang} must be a non-empty string")
        out[lang] = text
    return out


@dataclass(frozen=True)
class CommonRow:
    package: str
    name: dict
    what: dict
    breaks: dict
    risk: str
    alternative: dict | None = None

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> CommonRow:
        payload = _mapping(payload, "common row")
        alternative = payload.get("alternative")
        return cls(
            package=_text(payload, "package", "common row package", required=True),
            name=_localized(payload, "name", "common row name"),
            what=_localized(payload, "what", "common row what"),
            breaks=_localized(payload, "breaks", "common row breaks"),
            risk=_choice(payload, "risk", "common row risk", COMMON_RISKS),
            alternative=None
            if alternative is None
            else _localized(payload, "alternative", "common row alternative"),
        )


@dataclass(frozen=True)
class CommonData:
    brand: str
    sdk: int
    tested_android: bool
    rows: tuple[CommonRow, ...] = ()

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> CommonData:
        payload = _mapping(payload, "common")
        return cls(
            brand=_text(payload, "brand", "common brand"),
            sdk=_int(payload, "sdk", "common sdk"),
            tested_android=_required_bool(
                payload, "tested_android", "common tested_android"
            ),
            rows=tuple(
                CommonRow.from_dict(item)
                for item in _list(payload.get("rows"), "common rows")
            ),
        )
