"""The supported-device decision, kept in one place so every screen agrees."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .models import ProbeData

SKILL_URL = "https://cleanyourphone.org/"
CONNECT_GUIDE_URL = (
    "https://github.com/jparedesDS/cleanyourphone/blob/main/docs/CONNECT.md"
)

MIN_SDK = 26

# The first CLI release with ``ads``, ``silence``, ``bisect``, ``recheck``,
# ``reapply``, ``export`` and ``import``. An older sidecar gets none of the
# wave A features: the app behaves as it did before them.
WAVE_A_MIN_CLI: tuple[int, int, int] = (0, 5, 0)

# The first CLI release with ``common``, Android 6-7 support and the ``unsure``
# bisect state. An older sidecar keeps the 0.4.0 behaviour.
WAVE_B_MIN_CLI: tuple[int, int, int] = (0, 6, 0)

# Lowest SDK the CLI changes at all (Android 6); below it the phone is read-only.
WAVE_B_MIN_SDK = 23

_VERSION_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")


def parse_cli_version(text: object) -> tuple[int, int, int] | None:
    """Return ``(major, minor, patch)`` from ``cleanyourphone --version``.

    The output looks like ``CleanYourPhone 0.5.0``; a missing patch counts as
    0 and a pre-release suffix (``0.5.0rc1``) is ignored. ``None`` when no
    version can be read.
    """
    if not isinstance(text, str):
        return None
    match = _VERSION_RE.search(text)
    if match is None:
        return None
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch or 0)


def cli_supports_wave_a(text: object) -> bool:
    """Whether this sidecar has the wave A commands (numeric compare).

    An unreadable version is treated as an old sidecar: the safe default is
    to offer only what every supported CLI has.
    """
    version = parse_cli_version(text)
    return version is not None and version >= WAVE_A_MIN_CLI


def cli_supports_wave_b(text: object) -> bool:
    """Whether this sidecar has the wave B features (numeric compare)."""
    version = parse_cli_version(text)
    return version is not None and version >= WAVE_B_MIN_CLI


@dataclass(frozen=True)
class SupportedDecision:
    allowed: bool
    reason: str
    profile_ids: tuple[str, ...] = ()
    link: str | None = None
    verification: str = "device"
    # Android 6-7 (wave B): allowed, but not yet tested on a real phone.
    untested_android: bool = False


def decide_support(
    probe: ProbeData, *, wave_a: bool = True, wave_b: bool = False
) -> SupportedDecision:
    """Return whether the app may change packages on this phone.

    ``reason`` is a stable token for the UI: ``tv``, ``managed_unknown``,
    ``managed``, ``users_unknown``, ``multi_user`` and ``android_too_old``
    block the phone (safety rules the skill cannot bypass either);
    ``supported``, ``documented`` and ``ads_only`` allow it.

    Every allowed phone can take the ads path ("only ads and spam"): a
    checklist of the ad and spam apps the CLI finds on that phone, applied
    through the same guarded ``disable``/``silence`` commands. ``ads_only``
    means there is no device or documented profile, so the ads path is the only
    one offered. A phone with a profile keeps its reason and the UI offers both
    paths.

    A documented profile is allowed into the manual review, never auto-apply.
    The UI must show its warning and require an explicit acknowledgement.

    ``wave_a`` is False when the sidecar is older than :data:`WAVE_A_MIN_CLI`.
    It has no ads path, so a phone without a profile gets the old
    ``no_device_profile`` stop with the link to the skill site; profile phones
    are decided as before.

    ``wave_b`` is True when the sidecar is at least :data:`WAVE_B_MIN_CLI`:
    Android 6-7 (SDK 23-25) is allowed with ``untested_android=True``, SDK
    below 23 gives ``android_read_only`` and a phone without a profile gives
    ``no_profile`` (the ads and common paths) instead of ``ads_only``. With
    ``wave_b`` False everything is as in app 0.4.0.
    """
    if probe.is_tv:
        return SupportedDecision(allowed=False, reason="tv")
    if probe.managed is None:
        return SupportedDecision(allowed=False, reason="managed_unknown")
    if probe.managed:
        return SupportedDecision(allowed=False, reason="managed")
    if probe.users is None:
        return SupportedDecision(allowed=False, reason="users_unknown")
    if probe.users != 1:
        return SupportedDecision(allowed=False, reason="multi_user")
    untested = False
    if wave_b:
        if probe.sdk < WAVE_B_MIN_SDK:
            return SupportedDecision(allowed=False, reason="android_read_only")
        untested = probe.sdk < MIN_SDK
    elif probe.sdk < MIN_SDK:
        return SupportedDecision(allowed=False, reason="android_too_old")
    if probe.auto_apply_profiles:
        return SupportedDecision(
            allowed=True,
            reason="supported",
            profile_ids=tuple(probe.auto_apply_profiles),
            verification="device",
            untested_android=untested,
        )
    if probe.documented_profiles:
        return SupportedDecision(
            allowed=True,
            reason="documented",
            profile_ids=tuple(probe.documented_profiles),
            verification="documented",
            untested_android=untested,
        )
    if not wave_a:
        return SupportedDecision(
            allowed=False, reason="no_device_profile", link=SKILL_URL
        )
    return SupportedDecision(
        allowed=True,
        reason="no_profile" if wave_b else "ads_only",
        untested_android=untested,
    )
