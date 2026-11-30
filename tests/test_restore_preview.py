"""Reading ``restore --dry-run`` into what undo would turn back on."""

from __future__ import annotations

from cleanyourphone_app.domain.restore_preview import (
    RestorePreview,
    parse_restore_preview,
)


def test_would_enable_and_unsilence_lines_are_collected_in_order():
    text = (
        "SKIP com.gone: not installed\n"
        "WOULD UNSILENCE com.news\n"
        "NOTE com.odd: its notification permission is not listed; keeping its record\n"
        "SKIP com.on: not disabled\n"
        "WOULD ENABLE com.amazon.mShop.android.shopping\n"
        "WOULD ENABLE com.linkedin.android\n"
        "Dry run. Nothing changed.\n"
    )
    preview = parse_restore_preview(text)
    assert preview == RestorePreview(
        enable=("com.amazon.mShop.android.shopping", "com.linkedin.android"),
        unsilence=("com.news",),
    )
    assert preview.empty is False


def test_nothing_to_restore_is_empty():
    text = (
        "Nothing to restore: no package was disabled by this tool.\n"
        "If you made changes in an older session or over another connection, run "
        "`cleanyourphone restore --from-backup <backup-folder>`.\n"
        "No DNS change recorded; leaving Private DNS alone.\n"
    )
    assert parse_restore_preview(text).empty is True
    assert parse_restore_preview("").empty is True
    assert parse_restore_preview(None).empty is True  # type: ignore[arg-type]


def test_repeated_packages_crlf_and_padding_are_tolerated():
    text = "  WOULD ENABLE com.a\r\nWOULD ENABLE com.a\r\nWOULD ENABLE com.b  \r\n"
    assert parse_restore_preview(text).enable == ("com.a", "com.b")


def test_lines_that_only_look_alike_are_ignored():
    text = (
        "WOULD DISABLE com.x\n"
        "WOULD ENABLE\n"
        "WOULD ENABLE com.y extra words\n"
        "would enable com.z\n"
    )
    assert parse_restore_preview(text).empty is True
