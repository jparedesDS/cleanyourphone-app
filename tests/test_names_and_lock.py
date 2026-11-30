"""App names from what the CLI said, and the one-writer phone lock."""

from __future__ import annotations

from cleanyourphone_app.domain.models import AdsData, ImportRow
from cleanyourphone_app.domain.names import PackageNames, name_from_why
from cleanyourphone_app.ui.write_lock import PhoneWriteLock


def test_name_from_why_takes_the_text_before_the_colon():
    assert name_from_why("Mi Browser: news pushes") == "Mi Browser"
    assert name_from_why("unused") is None
    assert name_from_why(": nothing") is None
    assert name_from_why("x" * 60 + ": a sentence, not a name") is None


def test_names_prefer_ads_rows_then_why_and_fall_back_to_the_id():
    names = PackageNames()
    names.remember_why(
        [ImportRow(package="com.a", kind="disabled", why="Old name: x", installed=True)]
    )
    assert names.label("com.a") == "Old name (com.a)"
    names.remember_ads(
        AdsData.from_dict(
            {"brand": "x", "sdk": 34, "silence_supported": True, "guides": [],
             "rows": [{"package": "com.a", "kind": "ads", "action": "disable",
                       "name": "Galería", "what": "", "breaks": ""}]}
        )
    )
    assert names.ads_loaded is True
    assert names.label("com.a") == "Galería (com.a)"
    assert names.label_html("com.a") == "Galería <small>(com.a)</small>"
    assert names.label("com.unknown") == "com.unknown"
    assert names.label_html("com.<b>") == "com.&lt;b&gt;"


def test_lock_has_one_owner_and_tells_listeners():
    lock = PhoneWriteLock()
    seen: list[bool] = []

    class Listener:
        def changed(self) -> None:
            seen.append(lock.busy)

    listener = Listener()
    lock.subscribe(listener.changed)
    a, b = object(), object()
    assert lock.acquire(a) is True
    assert lock.acquire(b) is False
    assert lock.held_by_other(b) and not lock.held_by_other(a)
    lock.release(b)  # not the owner: nothing changes
    assert lock.held_by(a)
    lock.release(a)
    assert lock.busy is False
    assert seen == [True, False]

    del listener  # held weakly: a deleted page is simply dropped
    lock.acquire(a)
    assert seen == [True, False]
