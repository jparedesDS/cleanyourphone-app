import pytest

from cleanyourphone_app.domain.models import ProbeData
from cleanyourphone_app.domain.support import (
    SKILL_URL,
    WAVE_A_MIN_CLI,
    WAVE_B_MIN_CLI,
    cli_supports_wave_a,
    cli_supports_wave_b,
    decide_support,
    parse_cli_version,
)


def probe(**overrides) -> ProbeData:
    fields = {
        "brand": "Google",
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
        "profiles": ("pixel-8",),
        "auto_apply_profiles": ("pixel-8",),
    }
    fields.update(overrides)
    return ProbeData(**fields)


def test_managed_phone_is_blocked():
    decision = decide_support(probe(managed=True, auto_apply_profiles=("pixel-8",)))
    assert decision.allowed is False
    assert decision.reason == "managed"
    assert decision.link is None


def test_unknown_managed_state_is_blocked():
    decision = decide_support(probe(managed=None))
    assert decision.allowed is False
    assert decision.reason == "managed_unknown"


def test_unknown_user_count_is_blocked():
    decision = decide_support(probe(users=None))
    assert decision.allowed is False
    assert decision.reason == "users_unknown"


def test_multiple_users_are_blocked():
    decision = decide_support(probe(users=2))
    assert decision.allowed is False
    assert decision.reason == "multi_user"


def test_android_older_than_sdk_26_is_blocked():
    decision = decide_support(probe(sdk=25))
    assert decision.allowed is False
    assert decision.reason == "android_too_old"


def test_android_tv_is_blocked():
    decision = decide_support(probe(is_tv=True))
    assert decision.allowed is False
    assert decision.reason == "tv"


def test_no_device_profile_gets_the_ads_path():
    decision = decide_support(probe(auto_apply_profiles=()))
    assert decision.allowed is True
    assert decision.reason == "ads_only"
    assert decision.profile_ids == ()
    assert decision.link is None


def test_skill_url_is_the_public_site():
    assert SKILL_URL == "https://cleanyourphone.org/"


def test_documented_profile_is_allowed_for_manual_review():
    decision = decide_support(
        probe(auto_apply_profiles=(), documented_profiles=("pixel-8-documented",))
    )
    assert decision.allowed is True
    assert decision.reason == "documented"
    assert decision.profile_ids == ("pixel-8-documented",)
    assert decision.verification == "documented"
    assert decision.link is None


def test_one_exact_profile_is_allowed():
    decision = decide_support(probe(auto_apply_profiles=("pixel-8",)))
    assert decision.allowed is True
    assert decision.profile_ids == ("pixel-8",)
    assert decision.verification == "device"


def test_multiple_exact_profiles_are_allowed_for_selection():
    decision = decide_support(probe(auto_apply_profiles=("a", "b")))
    assert decision.allowed is True
    assert decision.profile_ids == ("a", "b")
    assert decision.verification == "device"


def test_sdk_26_is_new_enough():
    decision = decide_support(probe(sdk=26))
    assert decision.allowed is True


def test_tv_wins_over_other_blockers():
    decision = decide_support(
        probe(is_tv=True, managed=True, users=2, sdk=25, auto_apply_profiles=())
    )
    assert decision.reason == "tv"


def test_unknown_managed_state_wins_over_multi_user():
    decision = decide_support(
        probe(managed=None, users=2, sdk=25, auto_apply_profiles=())
    )
    assert decision.reason == "managed_unknown"


def test_old_android_wins_over_missing_profile():
    decision = decide_support(probe(sdk=25, auto_apply_profiles=()))
    assert decision.reason == "android_too_old"
    assert decision.link is None


@pytest.mark.parametrize(
    ("overrides", "allowed", "reason"),
    [
        ({"is_tv": True}, False, "tv"),
        ({"managed": None}, False, "managed_unknown"),
        ({"managed": True}, False, "managed"),
        ({"users": None}, False, "users_unknown"),
        ({"users": 2}, False, "multi_user"),
        ({"sdk": 25}, False, "android_too_old"),
        # A blocker always wins, even with no profile at all.
        ({"sdk": 25, "auto_apply_profiles": ()}, False, "android_too_old"),
        ({"is_tv": True, "auto_apply_profiles": ()}, False, "tv"),
        ({"users": 2, "auto_apply_profiles": ()}, False, "multi_user"),
        ({"managed": True, "auto_apply_profiles": ()}, False, "managed"),
        ({}, True, "supported"),
        (
            {"auto_apply_profiles": (), "documented_profiles": ("doc",)},
            True,
            "documented",
        ),
        ({"auto_apply_profiles": ()}, True, "ads_only"),
        ({"auto_apply_profiles": (), "profiles": (), "sdk": 26}, True, "ads_only"),
    ],
)
def test_support_decision_table(overrides, allowed, reason):
    decision = decide_support(probe(**overrides))
    assert decision.allowed is allowed
    assert decision.reason == reason
    if reason == "ads_only":
        assert decision.profile_ids == ()


# ---------------------------------------------------------------------------
# Sidecar version guard: wave A features need CLI 0.5.0 or newer.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("CleanYourPhone 0.5.0", (0, 5, 0)),
        ("cleanyourphone 0.3.4\n", (0, 3, 4)),
        ("0.10.1", (0, 10, 1)),
        ("CleanYourPhone 1.2", (1, 2, 0)),
        ("CleanYourPhone 0.5.0rc1", (0, 5, 0)),
        ("CleanYourPhone", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_cli_version(text, expected):
    assert parse_cli_version(text) == expected


@pytest.mark.parametrize(
    ("text", "supported"),
    [
        ("CleanYourPhone 0.5.0", True),
        ("CleanYourPhone 0.5.1", True),
        ("CleanYourPhone 0.10.0", True),  # numeric, not string, compare
        ("CleanYourPhone 1.0.0", True),
        ("CleanYourPhone 0.4.9", False),
        ("CleanYourPhone 0.3.4", False),
        ("not a version", False),
        (None, False),
    ],
)
def test_cli_supports_wave_a_compares_numerically(text, supported):
    assert WAVE_A_MIN_CLI == (0, 5, 0)
    assert cli_supports_wave_a(text) is supported


def test_old_sidecar_blocks_a_phone_without_profile_with_the_skill_link():
    decision = decide_support(probe(auto_apply_profiles=()), wave_a=False)
    assert decision.allowed is False
    assert decision.reason == "no_device_profile"
    assert decision.link == SKILL_URL


def test_old_sidecar_keeps_the_profile_paths():
    decision = decide_support(probe(), wave_a=False)
    assert decision.allowed is True and decision.reason == "supported"
    documented = decide_support(
        probe(auto_apply_profiles=(), documented_profiles=("pixel-8-doc",)),
        wave_a=False,
    )
    assert documented.allowed is True and documented.reason == "documented"
    # Safety blockers do not depend on the sidecar.
    assert decide_support(probe(managed=True), wave_a=False).reason == "managed"


def test_new_sidecar_is_the_default():
    assert decide_support(probe(auto_apply_profiles=())).reason == "ads_only"


@pytest.mark.parametrize(
    ("text", "supported"),
    [
        ("CleanYourPhone 0.6.0", True),
        ("CleanYourPhone 0.10.0", True),
        ("CleanYourPhone 1.0.0", True),
        ("CleanYourPhone 0.6", True),
        ("CleanYourPhone 0.5.9", False),
        ("CleanYourPhone 0.4.0", False),
        ("garbage", False),
        (None, False),
    ],
)
def test_wave_b_version_gate_numeric(text, supported):
    assert WAVE_B_MIN_CLI == (0, 6, 0)
    assert cli_supports_wave_b(text) is supported


def test_decide_support_sdk_24_untested_with_wave_b():
    decision = decide_support(probe(sdk=24), wave_b=True)
    assert decision.allowed is True and decision.untested_android is True
    assert decision.reason == "supported"
    edge = decide_support(probe(sdk=25, auto_apply_profiles=()), wave_b=True)
    assert edge.allowed is True and edge.untested_android is True
    assert edge.reason == "no_profile"
    assert decide_support(probe(sdk=26), wave_b=True).untested_android is False


def test_decide_support_sdk_22_read_only():
    decision = decide_support(probe(sdk=22), wave_b=True)
    assert decision.allowed is False and decision.reason == "android_read_only"
    assert decide_support(probe(sdk=23), wave_b=True).allowed is True


def test_decide_support_no_profile_with_wave_b():
    decision = decide_support(probe(auto_apply_profiles=()), wave_b=True)
    assert decision.allowed is True and decision.reason == "no_profile"


def test_decide_support_old_sidecar_is_0_4_0():
    # wave_b=False: Android 6-7 stays blocked, ads_only keeps its name.
    assert decide_support(probe(sdk=24)).reason == "android_too_old"
    assert decide_support(probe(sdk=24)).untested_android is False
    assert decide_support(probe(sdk=22), wave_a=False).reason == "android_too_old"
    assert decide_support(probe(auto_apply_profiles=())).reason == "ads_only"
    old = decide_support(probe(auto_apply_profiles=()), wave_a=False)
    assert old.reason == "no_device_profile" and old.link == SKILL_URL
