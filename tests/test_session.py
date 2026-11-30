from pathlib import Path

import pytest

from cleanyourphone_app.domain.models import ProbeData
from cleanyourphone_app.domain.session import (
    InvalidTransition,
    SessionController,
    SessionState,
    Transport,
    TransportLocked,
)
from cleanyourphone_app.domain.support import (
    SKILL_URL,
    SupportedDecision,
    decide_support,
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


def test_cannot_switch_transport_mid_session():
    s = SessionController()
    s.start()
    s.connected("usb-1", Transport.USB, probe(), profile_id="pixel-8")
    with pytest.raises(TransportLocked):
        s.set_transport(Transport.WIFI)


def test_can_apply_only_after_backup_and_selection():
    s = SessionController()
    s.start()
    s.connected("usb-1", Transport.USB, probe(), profile_id="pixel-8")
    assert s.can_apply() is False
    s.backup_done(Path("C:/backup/one"))
    assert s.can_apply() is False
    s.set_selection(["com.google.android.apps.wellbeing"])
    assert s.can_apply() is True


def test_can_undo_with_a_backup_and_serial():
    s = SessionController()
    s.start()
    s.connected("usb-1", Transport.USB, probe(), profile_id="pixel-8")
    assert s.can_undo() is False
    s.backup_done(Path("C:/backup/one"))
    assert s.can_undo() is True


def test_new_session_starts_on_welcome():
    s = SessionController()

    assert s.state is SessionState.WELCOME
    assert s.serial is None
    assert s.transport is None
    assert s.probe is None
    assert s.profile_id is None
    assert s.backup_path is None
    assert s.selected_packages == ()
    assert s.completed_batches == 0
    assert s.can_apply() is False
    assert s.can_undo() is False


def test_start_moves_to_connecting():
    s = SessionController()

    s.start()

    assert s.state is SessionState.CONNECTING


def test_cannot_start_twice():
    s = SessionController()
    s.start()

    with pytest.raises(InvalidTransition):
        s.start()


def test_transport_can_be_picked_before_connecting():
    s = SessionController()
    s.start()

    s.set_transport(Transport.WIFI)
    s.connected("wifi-1", Transport.WIFI, probe(), profile_id="pixel-8")

    assert s.transport is Transport.WIFI
    assert s.state is SessionState.CHECKING


def test_transport_can_change_before_a_device_connects():
    s = SessionController()
    s.start()
    s.set_transport(Transport.WIFI)

    s.set_transport(Transport.USB)
    s.connected("usb-1", Transport.USB, probe(), profile_id="pixel-8")

    assert s.transport is Transport.USB


def test_same_transport_is_not_a_switch():
    s = SessionController()
    s.start()
    s.connected("usb-1", Transport.USB, probe(), profile_id="pixel-8")

    s.set_transport(Transport.USB)

    assert s.transport is Transport.USB


def test_connected_stores_the_exact_serial_and_probe():
    phone = probe()

    s = SessionController()
    s.start()
    s.connected("usb-1", Transport.USB, phone, profile_id="pixel-8")

    assert s.serial == "usb-1"
    assert s.transport is Transport.USB
    assert s.probe is phone
    assert s.profile_id == "pixel-8"
    assert s.verification == "device"


def test_connected_records_a_documented_profile_explicitly():
    s = SessionController()
    s.start()
    s.connected(
        "usb-1",
        Transport.USB,
        probe(auto_apply_profiles=(), documented_profiles=("pixel-8-doc",)),
        profile_id="pixel-8-doc",
        verification="documented",
    )

    assert s.profile_id == "pixel-8-doc"
    assert s.verification == "documented"


def test_connected_rejects_an_unknown_verification_level():
    s = SessionController()
    s.start()

    with pytest.raises(ValueError):
        s.connected(
            "usb-1",
            Transport.USB,
            probe(),
            profile_id="pixel-8",
            verification="reference",
        )

    assert s.serial is None
    assert s.verification == "device"


def test_failed_connected_leaves_the_session_unchanged():
    s = SessionController()
    s.start()

    with pytest.raises(ValueError):
        s.connected("usb-1", Transport.USB, probe(), profile_id="   ")

    assert s.state is SessionState.CONNECTING
    assert s.serial is None
    assert s.transport is None
    assert s.probe is None
    assert s.profile_id is None


@pytest.mark.parametrize("invalid_probe", [None, object(), {"brand": "Google"}])
def test_connected_rejects_a_missing_or_invalid_probe(invalid_probe):
    s = SessionController()
    s.start()

    with pytest.raises(TypeError):
        s.connected("usb-1", Transport.USB, invalid_probe, profile_id="pixel-8")

    assert s.state is SessionState.CONNECTING
    assert s.serial is None
    assert s.transport is None
    assert s.probe is None
    assert s.profile_id is None


def test_blocked_stores_the_reason_and_link():
    decision = SupportedDecision(
        allowed=False, reason="no_device_profile", link=SKILL_URL
    )

    s = SessionController()
    s.start()
    s.connected("usb-1", Transport.USB, probe(), profile_id="pixel-8")
    s.blocked(decision)

    assert s.state is SessionState.BLOCKED
    assert s.blocked_reason == "no_device_profile"
    assert s.blocked_link == SKILL_URL
    assert s.can_apply() is False
    assert s.can_undo() is False


def test_blocked_rejects_an_allowed_decision():
    s = SessionController()
    s.start()

    with pytest.raises(ValueError):
        s.blocked(decide_support(probe(auto_apply_profiles=("pixel-8",))))


def test_reset_after_a_block_returns_to_welcome_and_clears_everything():
    decision = decide_support(probe(is_tv=True))

    s = SessionController()
    s.start()
    s.attach("usb-1", Transport.USB)
    # A blocked session normally has no probe/backup yet. Populate the fields
    # directly to prove reset clears every recorded fact, not only the device.
    s.probe = probe()
    s.profile_id = "pixel-8"
    s.verification = "documented"
    s.backup_path = Path("C:/backup/one")
    s.selected_packages = ("com.example.one",)
    s.completed_batches = 2
    s.blocked(decision)

    s.reset()

    assert s.state is SessionState.WELCOME
    assert s.serial is None
    assert s.transport is None
    assert s.probe is None
    assert s.profile_id is None
    assert s.verification == "device"
    assert s.backup_path is None
    assert s.selected_packages == ()
    assert s.completed_batches == 0
    assert s.blocked_reason is None
    assert s.blocked_link is None
    assert s.error_message is None
    assert s.can_apply() is False
    assert s.can_undo() is False


def test_reset_is_only_allowed_from_a_blocked_session():
    s = SessionController()
    s.start()

    with pytest.raises(InvalidTransition):
        s.reset()


def test_checked_stores_the_profile_and_moves_to_backup():
    phone = probe()

    s = SessionController()
    s.start()
    s.connected("usb-1", Transport.USB, phone)
    s.checked(phone, "pixel-8")

    assert s.state is SessionState.BACKUP
    assert s.profile_id == "pixel-8"
    assert s.probe is phone


def test_failed_checked_leaves_the_session_unchanged():
    phone = probe()

    s = SessionController()
    s.start()
    s.connected("usb-1", Transport.USB, phone, profile_id="pixel-8")

    with pytest.raises(ValueError):
        s.checked(probe(device="other"), profile_id="   ")

    assert s.state is SessionState.CHECKING
    assert s.probe is phone
    assert s.profile_id == "pixel-8"


def test_checked_rejects_a_non_probe_without_moving_on():
    phone = probe()

    s = SessionController()
    s.start()
    s.connected("usb-1", Transport.USB, phone, profile_id="pixel-8")

    with pytest.raises(TypeError):
        s.checked(object(), "pixel-8")

    assert s.state is SessionState.CHECKING
    assert s.probe is phone


def test_checked_without_a_probe_is_rejected():
    s = SessionController()
    s.start()
    s.connected("usb-1", Transport.USB, probe(), profile_id="pixel-8")
    s.probe = None

    with pytest.raises(InvalidTransition):
        s.checked()

    assert s.state is SessionState.CHECKING


def test_selection_is_unique_and_keeps_order():
    s = SessionController()
    s.start()
    s.connected("usb-1", Transport.USB, probe(), profile_id="pixel-8")
    s.backup_done(Path("C:/backup/one"))

    s.set_selection(["b.pkg", "a.pkg", "b.pkg"])

    assert s.selected_packages == ("b.pkg", "a.pkg")


def test_blank_package_is_rejected():
    s = SessionController()
    s.start()
    s.connected("usb-1", Transport.USB, probe(), profile_id="pixel-8")
    s.backup_done(Path("C:/backup/one"))

    with pytest.raises(ValueError):
        s.set_selection(["ok.pkg", "  "])


def test_selection_before_backup_is_rejected():
    s = SessionController()
    s.start()
    s.connected("usb-1", Transport.USB, probe(), profile_id="pixel-8")

    with pytest.raises(InvalidTransition):
        s.set_selection(["com.google.android.apps.wellbeing"])


def test_can_apply_needs_a_profile_id():
    s = SessionController()
    s.start()
    s.connected("usb-1", Transport.USB, probe())
    s.backup_done(Path("C:/backup/one"))
    s.set_selection(["com.google.android.apps.wellbeing"])

    assert s.state is SessionState.REVIEW
    assert s.can_apply() is False


def test_can_apply_needs_a_non_empty_selection():
    s = SessionController()
    s.start()
    s.connected("usb-1", Transport.USB, probe(), profile_id="pixel-8")
    s.backup_done(Path("C:/backup/one"))
    s.set_selection([])

    assert s.can_apply() is False


def test_backup_done_cannot_skip_the_probe():
    s = SessionController()
    s.start()
    s.state = SessionState.CHECKING
    s.serial = "usb-1"
    s.transport = Transport.USB

    with pytest.raises(InvalidTransition):
        s.backup_done(Path("C:/backup/one"))

    assert s.state is SessionState.CHECKING
    assert s.backup_path is None


def test_can_apply_needs_a_probe():
    s = SessionController()
    s.start()
    s.connected("usb-1", Transport.USB, probe(), profile_id="pixel-8")
    s.backup_done(Path("C:/backup/one"))
    s.set_selection(["com.google.android.apps.wellbeing"])
    assert s.can_apply() is True

    s.probe = None

    assert s.can_apply() is False


def test_start_apply_requires_a_complete_review():
    s = SessionController()
    s.start()
    s.connected("usb-1", Transport.USB, probe(), profile_id="pixel-8")
    s.backup_done(Path("C:/backup/one"))
    s.set_selection(["com.google.android.apps.wellbeing"])

    with pytest.raises(InvalidTransition):
        s.batch_done()

    s.start_apply()

    assert s.state is SessionState.APPLYING


def test_batch_done_increments_progress():
    s = SessionController()
    s.start()
    s.connected("usb-1", Transport.USB, probe(), profile_id="pixel-8")
    s.backup_done(Path("C:/backup/one"))
    s.set_selection(["a.pkg", "b.pkg"])
    s.start_apply()

    s.batch_done()
    s.batch_done()

    assert s.completed_batches == 2
    assert s.state is SessionState.APPLYING


def test_finish_reaches_done():
    s = SessionController()
    s.start()
    s.connected("usb-1", Transport.USB, probe(), profile_id="pixel-8")
    s.backup_done(Path("C:/backup/one"))
    s.set_selection(["com.google.android.apps.wellbeing"])
    s.start_apply()
    s.batch_done()

    s.finish()

    assert s.state is SessionState.DONE


def test_finish_before_applying_is_rejected():
    s = SessionController()
    s.start()
    s.connected("usb-1", Transport.USB, probe(), profile_id="pixel-8")
    s.backup_done(Path("C:/backup/one"))
    s.set_selection(["com.google.android.apps.wellbeing"])

    with pytest.raises(InvalidTransition):
        s.finish()


def test_fail_records_the_error():
    s = SessionController()
    s.start()
    s.connected("usb-1", Transport.USB, probe(), profile_id="pixel-8")

    s.fail("backup failed")

    assert s.state is SessionState.ERROR
    assert s.error_message == "backup failed"
    assert s.can_apply() is False


def test_can_undo_survives_a_failed_apply():
    s = SessionController()
    s.start()
    s.connected("usb-1", Transport.USB, probe(), profile_id="pixel-8")
    s.backup_done(Path("C:/backup/one"))
    s.set_selection(["com.google.android.apps.wellbeing"])
    s.start_apply()
    s.fail("batch failed")

    assert s.state is SessionState.ERROR
    assert s.can_undo() is True


def test_states_cover_the_guided_flow():
    assert [state.value for state in SessionState] == [
        "welcome",
        "connecting",
        "checking",
        "blocked",
        "backup",
        "review",
        "applying",
        "done",
        "error",
    ]


def test_attach_pins_the_device_before_the_probe():
    s = SessionController()
    s.attach("usb-1", Transport.USB)

    assert s.serial == "usb-1"
    assert s.transport is Transport.USB
    assert s.probe is None
    assert s.state is SessionState.CONNECTING

    s.connected("usb-1", Transport.USB, probe(), profile_id="pixel-8")
    assert s.state is SessionState.CHECKING
    assert s.probe is not None


def test_attach_cannot_switch_a_pinned_transport():
    s = SessionController()
    s.attach("usb-1", Transport.USB)

    with pytest.raises(TransportLocked):
        s.attach("wifi-1", Transport.WIFI)

    assert s.serial == "usb-1"
    assert s.transport is Transport.USB


def test_attach_rejects_an_empty_serial():
    s = SessionController()

    with pytest.raises(ValueError):
        s.attach("   ", Transport.USB)

    assert s.serial is None
    assert s.state is SessionState.WELCOME


def ads_session() -> SessionController:
    s = SessionController()
    s.start()
    s.attach("usb-1", Transport.USB)
    s.connected("usb-1", Transport.USB, probe(auto_apply_profiles=()), path="ads")
    s.checked()
    s.backup_done(Path("C:/backup/ads"))
    return s


def test_ads_path_needs_no_profile_but_a_backup_and_changes():
    s = ads_session()
    assert s.path == "ads"
    assert s.profile_id is None
    assert s.can_apply() is False

    s.set_ads_selection(
        [("com.ads.a", "disable"), ("com.ads.b", "silence")],
        manual=[("com.ads.c", "Promo app", "opened")],
    )

    assert s.ads_actions == (("com.ads.a", "disable"), ("com.ads.b", "silence"))
    assert s.selected_packages == ("com.ads.a", "com.ads.b")
    assert s.manual_steps == (("com.ads.c", "Promo app", "opened"),)
    assert s.can_apply() is True


def test_ads_path_without_a_backup_cannot_apply():
    s = SessionController()
    s.start()
    s.attach("usb-1", Transport.USB)
    s.connected("usb-1", Transport.USB, probe(), path="ads")
    s.checked()
    s.set_ads_selection([("com.ads.a", "disable")])
    assert s.can_apply() is False


def test_ads_path_refuses_an_unknown_action():
    s = ads_session()
    with pytest.raises(ValueError):
        s.set_ads_selection([("com.ads.a", "uninstall")])
    assert s.ads_actions == ()
    assert s.can_apply() is False


def test_ads_path_refuses_a_manual_step_that_is_also_applied():
    s = ads_session()
    with pytest.raises(ValueError):
        s.set_ads_selection(
            [("com.ads.a", "silence")], manual=[("com.ads.a", "Promo", "opened")]
        )


def test_ads_path_never_keeps_a_profile_and_rejects_profile_selection():
    s = SessionController()
    s.start()
    s.attach("usb-1", Transport.USB)
    s.connected("usb-1", Transport.USB, probe(), "pixel-8", path="ads")
    assert s.profile_id is None
    s.checked()
    with pytest.raises(InvalidTransition):
        s.set_selection(["com.ads.a"])


def test_profile_path_refuses_ads_changes():
    s = SessionController()
    s.start()
    s.attach("usb-1", Transport.USB)
    s.connected("usb-1", Transport.USB, probe(), "pixel-8")
    s.checked()
    with pytest.raises(InvalidTransition):
        s.set_ads_selection([("com.ads.a", "disable")])


def test_connected_rejects_an_unknown_path():
    s = SessionController()
    s.start()
    with pytest.raises(ValueError):
        s.connected("usb-1", Transport.USB, probe(), path="everything")


def test_ads_path_needs_a_change_unless_it_is_a_manual_only_finish():
    s = ads_session()
    with pytest.raises(ValueError):
        s.set_ads_selection([])
    s.set_ads_selection(
        [], manual=[("com.ads.c", "Promo", "pending")], allow_empty=True
    )
    assert s.manual_steps == (("com.ads.c", "Promo", "pending"),)
    assert s.can_apply() is False


def test_ads_path_refuses_an_unknown_manual_status():
    s = ads_session()
    with pytest.raises(ValueError):
        s.set_ads_selection(
            [("com.ads.a", "disable")], manual=[("com.ads.c", "Promo", "done")]
        )
